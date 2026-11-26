"""Tests for the tick loop, `director.loop.Director`: when it asks Jev, what it asks, what it tells
the page, what it records, and how it behaves when the presenter or the network gets in the way.

Nothing here talks to Jev. Every answer comes from `ScriptedJev` in `loop_kit.py`, time is a
`VirtualClock`, and the messages for the page are collected in a list. Ticks are driven in the two
ways the director offers: directly with `tick_once()`, and through `run()` as a background task
that moves when the virtual clock is advanced.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import OrderedDict, deque
from dataclasses import replace
from pathlib import Path
from typing import Any, AsyncIterator, Callable

import pytest
from hypothesis import HealthCheck, given, settings as hypothesis_settings, strategies as st

from director import keys, protocol
from director.questions import build_questions
from director.recorder import tick_from_dict
from director.replay import replay_rules
from director.rules import COMPOSED
from director.types import JevError, Layout
from tests.helpers import SLIDE_IDS, make_deck, make_settings
from tests.integration.loop_kit import (
    QUIET,
    STILL,
    WAIT_S,
    Boom,
    Fail,
    Kit,
    RandomReply,
    Reply,
    about,
    fast_settings,
    handoff,
    started,
    words,
)

JEV_ERROR_KINDS = ("timeout", "rate_limit", "overloaded", "auth", "http", "connection", "bad_response")
"""Every kind `director.types.JevError` documents."""

TICK_FIELDS = {
    "type", "n", "t", "mode", "on_screen", "next", "just_said", "questions", "latency_ms", "input_tokens",
    "simulated", "error", "answers", "points", "decision", "tray", "hold_s", "totals",
}
"""The fields of a `tick` message, as `director.protocol.tick` builds it."""


@pytest.fixture
async def make(tmp_path: Path) -> AsyncIterator[Callable[..., Kit]]:
    """Builds kits, each with its own recording under `tmp_path`, and closes them after the test."""
    made: list[Kit] = []

    def factory(**options: Any) -> Kit:
        kit = Kit(tmp_path / f"kit{len(made)}", **options)
        made.append(kit)
        return kit

    yield factory
    for kit in made:
        await kit.finish()


async def goto(kit: Kit, slide: str) -> None:
    """Put `slide` on screen with a key press, and forget the messages that caused."""
    await kit.director.on_key("goto", slide)
    kit.outbox.clear()


async def offer_numbers(kit: Kit) -> None:
    """In Q&A mode, tick until the rules put the two-figure composed slide in the tray."""
    reply = about("b-price", "b-speed", layout="numbers", headline="h-numbers")
    for _ in range(kit.settings.thresholds.block_ticks):
        await kit.spoken_tick(reply)
    assert kit.director.rules.offer is not None, "the rules did not offer a composed slide"


# =========================================================================== 1. when a tick happens


@pytest.mark.parametrize("least", [1, 3, 6])
async def test_no_request_below_the_minimum_number_of_words(make: Callable[..., Kit], least: int) -> None:
    kit = make(settings=make_settings(window={"just_said_min_words": least}))
    if least > 1:
        await kit.say(words(least - 1))
        assert await kit.tick() is None
        assert kit.jev.calls == []
        assert kit.outbox.messages == []
    await kit.say(words(1, start=20))
    record = await kit.tick()
    assert record is not None
    assert len(kit.jev.calls) == 1
    assert len(kit.jev.calls[0].state["just_said"].split()) == least


async def test_no_request_without_any_transcript(make: Callable[..., Kit]) -> None:
    kit = make()
    assert await kit.tick() is None
    await kit.say("")
    await kit.say("   \n\t ")
    assert await kit.tick() is None
    assert kit.jev.calls == []


async def test_one_request_for_a_changed_transcript_and_none_for_the_same_one(make: Callable[..., Kit]) -> None:
    kit = make()
    await kit.say_words(8)
    assert await kit.tick() is not None
    assert await kit.tick() is None
    assert await kit.tick() is None
    assert len(kit.jev.calls) == 1
    assert len(kit.outbox.of("tick")) == 1

    # The engine repeating an interim text it already sent is not a change.
    number = await kit.say(words(3, start=10), final=False)
    assert await kit.tick() is not None
    await kit.say(words(3, start=10), final=False, utterance=number)
    assert await kit.tick() is None
    assert len(kit.jev.calls) == 2

    await kit.say(words(4, start=10), final=False, utterance=number)
    assert await kit.tick() is not None
    assert len(kit.jev.calls) == 3


async def test_a_late_interim_for_a_finished_utterance_does_not_cause_a_request(make: Callable[..., Kit]) -> None:
    kit = make()
    number = await kit.say(words(8))
    assert await kit.tick() is not None
    await kit.say(words(5), final=False, utterance=number)
    assert await kit.tick() is None
    assert len(kit.jev.calls) == 1


async def test_words_older_than_the_window_are_not_asked_about(make: Callable[..., Kit]) -> None:
    kit = make()
    await kit.say_words(8)
    await kit.clock.advance(kit.settings.window.just_said_s)
    record = await kit.tick()
    assert record is not None, "a word heard exactly just_said_s ago still counts as just said"

    other = make()
    await other.say_words(8)
    await other.clock.advance(other.settings.window.just_said_s + 0.01)
    assert await other.tick() is None
    assert other.jev.calls == []


async def test_run_asks_once_for_each_change_of_the_transcript(make: Callable[..., Kit]) -> None:
    kit = make()
    task = kit.start()
    await kit.advance(3.0)
    assert kit.jev.calls == [], "nothing was said, so nothing may be asked"

    await kit.say_words(8)
    await kit.advance(5.0)
    assert len(kit.jev.calls) == 1

    await kit.say_words(4, start=10)
    await kit.advance(5.0)
    assert len(kit.jev.calls) == 2
    assert len(kit.outbox.of("tick")) == 2
    assert not task.done()


async def test_run_starts_no_request_while_one_is_in_progress(make: Callable[..., Kit]) -> None:
    kit = make()
    kit.start()
    kit.jev.hold()
    await kit.say_words(8)
    await kit.advance(1.0)
    await kit.jev.wait_for_request()

    for start in (8, 12, 16):
        await kit.say_words(4, start=start)
        await kit.advance(2.0)
    assert len(kit.jev.calls) == 1, "a second request started while the first was still in progress"

    kit.jev.release()
    await kit.advance(2.0)
    assert len(kit.jev.calls) == 2, "the words heard during the first request were never asked about"
    assert kit.jev.most_in_flight == 1
    assert "sierra" in kit.jev.calls[1].state["just_said"]


async def test_direct_ticks_do_not_overlap_either(make: Callable[..., Kit]) -> None:
    kit = make()
    kit.jev.hold()
    await kit.say_words(8)
    first = kit.begin_tick()
    await kit.jev.wait_for_request()

    await kit.say_words(4, start=10)
    second = kit.begin_tick()
    await kit.clock.settle()
    in_flight = kit.jev.most_in_flight

    kit.jev.release()
    records = await asyncio.wait_for(asyncio.gather(first, second), WAIT_S)
    assert in_flight == 1, "tick_once sent a second request while the first was still in progress"
    assert records[0] is not None and records[1] is None


async def test_no_request_while_paused(make: Callable[..., Kit]) -> None:
    kit = make()
    await kit.director.set_paused(True)
    await kit.say_words(8)
    assert await kit.tick() is None

    kit.start()
    await kit.advance(5.0)
    assert kit.jev.calls == []
    assert kit.outbox.of("tick") == []

    await kit.director.set_paused(False)
    await kit.advance(1.0)
    assert kit.jev.calls == [], "what was said during the pause is not asked about after it"

    said = await kit.say_words(8, start=10)
    await kit.advance(1.0)
    assert len(kit.jev.calls) == 1
    assert kit.jev.calls[0].state["just_said"] == said


@pytest.mark.parametrize("floor_s", [0.4, 1.0])
async def test_run_keeps_requests_at_least_floor_s_apart(make: Callable[..., Kit], floor_s: float) -> None:
    kit = make(settings=make_settings(tick={"floor_s": floor_s}))
    kit.start()
    seconds = 6.0
    for step in range(int(seconds / 0.1)):
        # A new word every tenth of a second: there is always something new to ask about.
        await kit.say(words(1, start=step % 30))
        await kit.advance(0.1)

    starts = [call.at for call in kit.jev.calls]
    gaps = [later - earlier for earlier, later in zip(starts, starts[1:])]
    assert gaps, "run() sent fewer than two requests"
    assert min(gaps) >= floor_s - 1e-6, f"two requests were only {min(gaps):.3f} s apart"
    # The loop must also keep the pace: with speech all the time it asks about every floor_s.
    assert len(starts) >= int((seconds - 1.0) / (floor_s + 0.1))


async def test_a_failed_request_is_asked_again_for_the_same_words(make: Callable[..., Kit]) -> None:
    kit = make()
    kit.jev.script(Fail("timeout"), Fail("connection"))
    await kit.say_words(8)

    first = await kit.tick()
    second = await kit.tick()
    third = await kit.tick()
    assert first is not None and second is not None and third is not None
    assert (first.error != "", second.error != "", third.error) == (True, True, "")
    assert [call.state["just_said"] for call in kit.jev.calls] == [words(8)] * 3
    assert await kit.tick() is None, "after an answer the same words must not be asked about again"


async def test_run_retries_a_failed_request_after_floor_s(make: Callable[..., Kit]) -> None:
    kit = make()
    kit.jev.script(Fail("timeout"), Fail("http"))
    kit.start()
    await kit.say_words(8)
    await kit.advance(3.0)

    assert len(kit.jev.calls) == 3
    starts = [call.at for call in kit.jev.calls]
    floor_s = kit.settings.tick.floor_s
    assert starts[1] - starts[0] >= floor_s - 1e-6 and starts[2] - starts[1] >= floor_s - 1e-6
    assert starts[2] - starts[0] <= 2 * floor_s + 0.3, "the retries came later than the usual pace"
    assert [call.state["just_said"] for call in kit.jev.calls] == [words(8)] * 3
    assert [message["error"] != "" for message in kit.outbox.of("tick")] == [True, True, False]


@pytest.mark.parametrize("backoff_s", [1.5, 4.0])
async def test_backoff_delays_the_next_request(make: Callable[..., Kit], backoff_s: float) -> None:
    kit = make()
    kit.jev.script(Fail("rate_limit", backoff_s=backoff_s))
    kit.start()
    await kit.say_words(8)
    await kit.advance(0.2)
    assert len(kit.jev.calls) == 1

    await kit.advance(backoff_s - 0.3)
    assert len(kit.jev.calls) == 1, "the director asked again before the backoff was over"

    await kit.advance(1.0)
    assert len(kit.jev.calls) == 2
    waited = kit.jev.calls[1].at - kit.jev.calls[0].at
    assert backoff_s - 1e-6 <= waited <= backoff_s + 0.2


async def test_backoff_does_not_outlive_its_time(make: Callable[..., Kit]) -> None:
    """After the backoff the usual pace is back: the next change is asked about after floor_s."""
    kit = make()
    kit.jev.script(Fail("overloaded", backoff_s=2.0))
    kit.start()
    await kit.say_words(8)
    await kit.advance(3.0)
    assert len(kit.jev.calls) == 2
    await kit.say_words(4, start=10)
    await kit.advance(0.6)
    assert len(kit.jev.calls) == 3


# ====================================================================== 2. what a tick sends to Jev


@pytest.mark.parametrize("timeout_s", [2.0, 1.25])
async def test_the_state_comes_from_the_window_and_the_slide_on_screen(make: Callable[..., Kit], timeout_s: float) -> None:
    kit = make(settings=make_settings(tick={"timeout_s": timeout_s}))
    await goto(kit, "price")
    await kit.say("jeff costs four cents per million tokens")
    await kit.clock.advance(20.0)
    await kit.say("and the output tokens are free of charge")
    await kit.tick()

    call = kit.jev.calls[0]
    assert call.state == {
        # "jeff" is one of the deck's fixes for misheard words.
        "just_said": "and the output tokens are free of charge",
        "on_this_slide": "Jev costs four cents per million tokens and the output tokens are free of charge",
        "on_screen": {"title": "What It Costs", "topic": "what a call to the model costs"},
    }
    assert call.timeout == timeout_s


async def test_the_state_includes_the_utterance_in_progress(make: Callable[..., Kit]) -> None:
    kit = make()
    await goto(kit, "price")
    await kit.say(words(8), final=False)
    await kit.tick()
    assert kit.jev.calls[0].state["just_said"] == words(8)
    assert kit.jev.calls[0].state["on_this_slide"] == words(8)


async def test_the_words_said_on_the_slide_are_sent_only_when_a_question_reads_them(make: Callable[..., Kit]) -> None:
    """Only the coverage questions read `on_this_slide`, so the other requests go out without it."""
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    await kit.spoken_tick()
    assert "on_this_slide" in kit.jev.calls[-1].state, "talk mode on a slide with talking points to cover"

    await goto(kit, "limits")
    await kit.spoken_tick()
    assert any(name.startswith("covered__") for name in kit.jev.calls[-1].questions) is False
    assert "on_this_slide" not in kit.jev.calls[-1].state, "this slide has no talking points"

    await goto(kit, "price")
    await kit.director.set_mode("qa")
    record = await kit.spoken_tick()
    assert list(record.state) == ["just_said", "on_screen"], "no Q&A question reads the words said on the slide"
    assert kit.jev.calls[-1].state == record.state
    assert kit.lines("tick")[-1]["state"] == record.state, "the recording holds the state exactly as it was sent"


async def test_talk_mode_asks_the_talk_questions_about_the_slide_on_screen(make: Callable[..., Kit]) -> None:
    kit = make()
    await goto(kit, "price")
    await kit.say_words(8)
    record = await kit.tick()

    asked = kit.jev.calls[0].questions
    assert asked == build_questions(deck=kit.deck, on_screen="price", mode="talk", covered=set(), tick=0)
    assert set(asked) == {
        keys.STILL_ON_TOPIC, keys.HANDING_OFF, keys.ASKS_NEXT, keys.ONLY_PREVIEWING,
        "covered__price.per_million", "covered__price.output_free", "covered__price.compare",
        "started__types", "started__limits", "started__end",
    }
    assert record is not None and record.question_keys == tuple(asked)


async def test_qa_mode_asks_the_qa_questions(make: Callable[..., Kit]) -> None:
    kit = make()
    await goto(kit, "price")
    await kit.director.set_mode("qa")
    await kit.say_words(8)
    await kit.tick()
    await kit.say_words(4, start=10)
    await kit.tick()

    first, second = kit.jev.calls
    assert first.questions == build_questions(deck=kit.deck, on_screen="price", mode="qa", covered=set(), tick=0)
    assert second.questions == build_questions(deck=kit.deck, on_screen="price", mode="qa", covered=set(), tick=1)
    assert keys.HANDING_OFF not in first.questions and "covered__price.per_million" not in first.questions
    assert {"about__b-price", "about__b-count", keys.LAYOUT, keys.LAYOUT_FITS, keys.HEADLINE, keys.HEADLINE_FITS} <= set(
        first.questions
    )
    # Jev leans toward the first option, so the loop has to hand a new tick number to every request.
    assert list(first.questions[keys.LAYOUT]["criteria"]) != list(second.questions[keys.LAYOUT]["criteria"])


@pytest.mark.parametrize(("coverage", "is_covered"), [(0.375, True), (0.37, False), (1.0, True), (0.0, False)])
async def test_a_covered_talking_point_is_not_asked_about_again(
    make: Callable[..., Kit], coverage: float, is_covered: bool
) -> None:
    kit = make()
    await goto(kit, "price")
    await kit.spoken_tick(Reply(still=0.95, covered={"price.per_million": coverage}))
    await kit.spoken_tick(STILL)

    first, second = kit.jev.calls
    assert "covered__price.per_million" in first.questions
    assert ("covered__price.per_million" not in second.questions) == is_covered
    assert "covered__price.output_free" in second.questions and "covered__price.compare" in second.questions
    point = next(p for p in kit.outbox.of("tick")[0]["points"] if p["id"] == "price.per_million")
    assert point["done"] == is_covered
    assert point["coverage"] == pytest.approx(coverage)


@pytest.mark.parametrize(("lowest", "is_covered"), [(0.6, False), (0.5, False), (0.49, True), (0.0, True)])
async def test_a_point_jev_calls_not_mentioned_is_not_ticked_off_and_is_asked_about_again(
    make: Callable[..., Kit], lowest: float, is_covered: bool
) -> None:
    """A coverage of 0.4 is past covered_at. It does not count while the lowest level has half the probability."""
    kit = make()
    await goto(kit, "price")
    torn = Reply(still=0.95, covered={"price.per_million": 0.4}, not_mentioned={"price.per_million": lowest})
    await kit.spoken_tick(torn)
    await kit.spoken_tick(STILL)

    first, second = kit.jev.calls
    assert "covered__price.per_million" in first.questions
    assert ("covered__price.per_million" not in second.questions) == is_covered
    point = next(p for p in kit.outbox.of("tick")[0]["points"] if p["id"] == "price.per_million")
    assert point["done"] == is_covered
    assert point["coverage"] == pytest.approx(0.4)
    assert ("price.per_million" in kit.director.rules.covered) == is_covered


async def test_a_slide_is_not_finished_on_points_jev_calls_not_mentioned(make: Callable[..., Kit]) -> None:
    kit = make()
    await goto(kit, "price")
    both = {"price.per_million": 1.0, "price.output_free": 1.0}
    await kit.advance(20.0)  # past the hold that follows the key press

    held = await kit.spoken_tick(Reply(started={"types": 0.6}, covered=both, not_mentioned={"price.per_million": 0.6}))
    assert (held.decision.action, held.decision.rule) == ("stay", "stay")

    moved = await kit.spoken_tick(Reply(started={"types": 0.6}, covered=both, not_mentioned={"price.per_million": 0.1}))
    assert (moved.decision.action, moved.decision.rule, moved.decision.target) == ("advance", "finished", "types")


async def test_a_covered_point_stays_covered_after_leaving_and_returning(make: Callable[..., Kit]) -> None:
    kit = make()
    await goto(kit, "price")
    await kit.spoken_tick(Reply(still=0.95, covered={"price.per_million": 0.9, "price.output_free": 0.9}))
    await goto(kit, "types")
    await goto(kit, "price")
    await kit.clock.advance(kit.settings.timers.manual_hold_s + 1)
    await kit.spoken_tick(STILL)
    asked = set(kit.jev.calls[-1].questions)
    assert "covered__price.per_million" not in asked and "covered__price.output_free" not in asked
    assert "covered__price.compare" in asked


# ============================================================ 3. what a tick sends to the page and records


async def test_every_tick_sends_one_tick_message_with_the_documented_fields(make: Callable[..., Kit]) -> None:
    kit = make()
    await goto(kit, "price")
    kit.jev.script(Reply(still=0.9, handing_off=0.2, previewing=0.5, started={"types": 0.4}, covered={"price.compare": 0.5}))
    text = await kit.say_words(8)
    record = await kit.tick()
    assert record is not None

    assert kit.outbox.kinds() == ["tick"]
    message = kit.outbox.messages[0]
    assert set(message) == TICK_FIELDS
    assert message["n"] == 1 == record.n
    assert message["t"] == pytest.approx(kit.clock.now())
    assert (message["mode"], message["on_screen"], message["next"]) == ("talk", "price", "types")
    assert message["just_said"] == text
    assert message["questions"] == len(kit.jev.calls[0].questions) == 10
    assert (message["latency_ms"], message["input_tokens"], message["simulated"], message["error"]) == (80.0, 1000, False, "")

    answers = message["answers"]
    assert (answers["still_on_topic"], answers["still_on_topic_verdict"]) == (0.9, "yes")
    assert (answers["handing_off"], answers["handing_off_verdict"]) == (0.2, "no")
    assert (answers["only_previewing"], answers["only_previewing_verdict"]) == (0.5, "unsettled")
    assert answers["started"][0] == {"slide": "types", "title": "Three Answer Types", "p": 0.4, "ticks": 0, "role": "next"}
    assert {entry["slide"] for entry in answers["started"]} == {"types", "limits", "end"}

    points = {point["id"]: point for point in message["points"]}
    assert set(points) == {"price.per_million", "price.output_free", "price.compare"}
    assert points["price.compare"] == {
        "id": "price.compare", "text": "A language model call costs far more.", "must": False, "coverage": 0.5, "done": True,
    }
    assert points["price.per_million"]["done"] is False

    assert message["decision"] == {
        "action": "stay", "rule": "manual_hold", "reason": record.decision.reason, "target": None,
        "evidence": {"seconds_left": 10.0},
    }
    assert [item["slot"] for item in message["tray"]] == ["current", "next", "other"]
    assert message["tray"][0] == {"slot": "current", "slide": "price", "title": "What It Costs", "score": 0.9}
    assert message["hold_s"] == 10.0
    assert message["totals"] == {"ticks": 1, "failed": 0, "input_tokens": 1000, "cost_usd": pytest.approx(1000 * 0.042 / 1e6)}


async def test_every_tick_keeps_the_model_that_answered_and_the_director_lists_them_in_order(
    make: Callable[..., Kit],
) -> None:
    """The settings ask for an alias. Which model answers is only known from the answers."""
    kit = make()
    assert kit.director.answered_by == []
    kit.jev.model = "jev-1.13.0"
    await kit.say_words(6)
    first = await kit.tick()
    kit.jev.script(Fail("timeout"))
    await kit.say_words(6, start=6)
    failed = await kit.tick()
    again = await kit.tick()
    kit.jev.model = "jev-1.14.0"
    await kit.say_words(6, start=12)
    moved = await kit.tick()
    kit.jev.model = "jev-1.13.0"
    await kit.say_words(6, start=18)
    back = await kit.tick()
    records = [first, failed, again, moved, back]
    assert all(record is not None for record in records)
    assert [record.model for record in records if record is not None] == [
        "jev-1.13.0", "", "jev-1.13.0", "jev-1.14.0", "jev-1.13.0",
    ]
    assert failed is not None and failed.error != ""
    assert kit.director.answered_by == ["jev-1.13.0", "jev-1.14.0"]
    assert kit.director.model == kit.settings.jev.model, "the name that is asked for does not change"
    await kit.finish()
    assert kit.path is not None
    ticks = [json.loads(line) for line in kit.path.read_text(encoding="utf-8").splitlines()]
    assert [line["model"] for line in ticks if line["kind"] == "tick"] == [
        "jev-1.13.0", "", "jev-1.13.0", "jev-1.14.0", "jev-1.13.0",
    ]


async def test_a_reply_that_names_no_model_and_a_simulated_one_are_not_listed_as_models_that_answered(
    make: Callable[..., Kit],
) -> None:
    kit = make()
    kit.jev.model = ""
    await kit.say_words(8)
    record = await kit.tick()
    assert record is not None and record.error == "" and record.model == ""
    assert kit.director.answered_by == []

    simulated = make(simulated=True)
    simulated.jev.model = "simulated"
    await simulated.say_words(8)
    record = await simulated.tick()
    assert record is not None and record.simulated and record.model == "simulated"
    assert simulated.director.answered_by == [], "what a stand-in calls itself is not a model of TypeSafe's"


async def test_tick_numbers_count_up_by_one(make: Callable[..., Kit]) -> None:
    kit = make()
    kit.jev.script(STILL, Fail("timeout"), STILL)
    for _ in range(3):
        await kit.spoken_tick()
    assert [message["n"] for message in kit.outbox.of("tick")] == [1, 2, 3]


async def test_a_slide_change_by_rule_sends_show_before_that_ticks_message(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    record = await kit.spoken_tick(started("types"))

    assert kit.outbox.kinds() == ["show", "tick"]
    show, tick = kit.outbox.messages
    assert show == {
        "type": "show", "slide": "types", "cause": "rule", "rule": "next_started",
        "reason": record.decision.reason, "t": pytest.approx(kit.clock.now()),
    }
    assert show["reason"].strip() and show["reason"].endswith(".")
    assert tick["decision"]["action"] == "advance" and tick["decision"]["target"] == "types"
    assert tick["decision"]["rule"] == "next_started"
    assert tick["on_screen"] == "price", "a tick reports the slide it asked about"
    assert kit.director.rules.on_screen == "types"
    # The tray of that tick already describes the new slide.
    assert tick["tray"][0]["slide"] == "types"
    assert tick["tray"][0]["score"] == pytest.approx(0.95)


async def test_a_hand_off_changes_the_slide_with_the_default_settings(make: Callable[..., Kit]) -> None:
    kit = make()
    await goto(kit, "price")
    await kit.clock.advance(kit.settings.timers.manual_hold_s)
    record = await kit.spoken_tick(handoff("types"))
    assert (record.decision.action, record.decision.rule, record.decision.target) == ("advance", "handoff", "types")
    assert [(m["slide"], m["cause"], m["rule"]) for m in kit.outbox.of("show")] == [("types", "rule", "handoff")]


async def test_a_jump_by_rule_names_its_rule(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    record = await kit.spoken_tick(started("end"))
    assert (record.decision.action, record.decision.rule, record.decision.target) == ("jump", "other_started", "end")
    assert kit.outbox.kinds() == ["show", "tick"]
    assert kit.outbox.messages[0]["slide"] == "end" and kit.outbox.messages[0]["rule"] == "other_started"
    assert kit.director.rules.on_screen == "end"


async def test_a_tick_that_stays_sends_no_show(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    for reply in (STILL, QUIET, Reply(still=0.2, started={"types": 0.69})):
        record = await kit.spoken_tick(reply)
        assert record.decision.action == "stay"
    assert kit.outbox.kinds() == ["tick", "tick", "tick"]
    assert kit.director.rules.on_screen == "price"


async def test_the_recording_has_the_transcript_the_tick_and_the_show_in_order(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await kit.director.on_key("goto", "price")
    await kit.say("first words", final=False, utterance=1)
    await kit.say(words(8), final=True, utterance=1)
    kit.jev.script(started("types"))
    record = await kit.tick()
    assert record is not None

    lines = kit.lines()
    assert [line["kind"] for line in lines] == ["key", "show", "transcript", "transcript", "tick", "show"]
    key, key_show, interim, final, tick, show = lines
    assert (key["action"], key["slide"]) == ("goto", "price")
    assert (key_show["slide"], key_show["cause"]) == ("price", "key")
    assert (interim["text"], interim["final"], final["text"], final["final"]) == ("first words", False, words(8), True)
    assert interim["source"] == "typed" and interim["utterance"] == 1
    assert tick_from_dict(tick) == record
    assert tick["state"] == kit.jev.calls[0].state and tick["answers"]["started__types"] == {"type": "noul", "noul": 0.95}
    assert show == {
        "kind": "show", "t": pytest.approx(kit.clock.now()), "slide": "types", "cause": "rule",
        "rule": "next_started", "reason": record.decision.reason,
    }
    times = [line["t"] for line in lines]
    assert times == sorted(times)


async def test_a_page_that_was_loaded_again_is_heard_as_it_speaks(make: Callable[..., Kit]) -> None:
    """A reloaded page counts its utterances from 1 again. Its words are new words, not late repeats."""
    kit = make(settings=fast_settings())
    before = {"type": "transcript", "text": words(8), "final": True, "utterance": 1, "source": "chrome"}
    await kit.director.handle(protocol.parse(before), 1)
    assert await kit.tick() is not None
    await kit.clock.advance(1.0)
    # The page is loaded again: the server gives its new connection the next number.
    after = {"type": "transcript", "text": words(8, start=8), "final": False, "utterance": 1, "source": "chrome"}
    await kit.director.handle(protocol.parse(after), 2)
    record = await kit.tick()
    assert record is not None, "the words of the page that was loaded again were taken for a late repeat"
    assert record.state["just_said"] == f"{words(8)} {words(8, start=8)}"
    assert [(line["page"], line["utterance"]) for line in kit.lines("transcript")] == [(1, 1), (2, 1)]


async def test_unusual_speech_reaches_jev_the_page_and_the_recording(make: Callable[..., Kit]) -> None:
    kit = make()
    odd = "café 中文 \U0001f600 naïve \ud83d half \u0000 zero ‮ right-to-left"
    await kit.say(odd)
    record = await kit.tick()
    assert record is not None
    state = kit.jev.calls[0].state
    assert "中文" in state["just_said"] and "\U0001f600" in state["just_said"]
    assert "\ud83d" not in state["just_said"], "half a surrogate pair cannot be sent as UTF-8"
    assert kit.outbox.last("tick")["just_said"] == state["just_said"]
    assert [line["kind"] for line in kit.lines()] == ["transcript", "tick"]


async def test_very_long_speech_gives_a_small_state(make: Callable[..., Kit]) -> None:
    kit = make()
    await goto(kit, "price")
    await kit.say(" ".join(f"word{i}" for i in range(5000)))
    await kit.say("x" * 20000 + " tail")
    await kit.tick()
    state = kit.jev.calls[0].state
    window = kit.settings.window
    assert len(state["just_said"].split()) == window.just_said_max_words
    assert len(state["on_this_slide"].split()) == window.on_this_slide_max_words
    assert state["just_said"].endswith(" tail")


# ============================================================================ 4. cutting the window


@pytest.mark.parametrize(("age_s", "kept"), [(3.0, True), (3.5, False), (0.5, True), (30.0, False)])
async def test_a_change_by_rule_keeps_only_the_words_of_the_last_carry_s(
    make: Callable[..., Kit], age_s: float, kept: bool
) -> None:
    kit = make(settings=fast_settings(window={"carry_s": 3.0, "just_said_s": 60.0}))
    await goto(kit, "price")
    await kit.say("old words about the price")
    await kit.clock.advance(age_s)
    await kit.say("now on to the three answer types")
    kit.jev.script(started("types"))
    record = await kit.tick()
    assert record is not None and record.decision.target == "types"

    expected = ("old words about the price " if kept else "") + "now on to the three answer types"
    assert kit.director.window.on_this_slide() == expected

    await kit.say("there is yes or no")
    await kit.tick()
    later = kit.jev.calls[-1].state
    assert later["on_this_slide"] == expected + " there is yes or no"
    assert later["on_screen"] == {"title": "Three Answer Types", "topic": "the three types of answer the model returns"}
    assert ("old" in later["just_said"].split()) == kept


@pytest.mark.parametrize("answer_takes_s", [0.1, 1.5])
async def test_the_carried_words_are_counted_back_from_the_question_not_from_the_answer(
    make: Callable[..., Kit], answer_takes_s: float
) -> None:
    """A slow answer must not eat into the opening words of the new slide."""
    kit = make(settings=fast_settings(window={"carry_s": 3.0, "just_said_s": 60.0}))
    await goto(kit, "price")
    await kit.say("old words about the price")
    await kit.clock.advance(10.0)
    await kit.say("so there are three answer types")
    await kit.clock.advance(2.0)
    await kit.say("yes or no a choice and a score")
    kit.jev.script(started("types"))
    kit.jev.hold()
    task = kit.begin_tick()
    await kit.jev.wait_for_request()
    await kit.clock.advance(answer_takes_s)
    kit.jev.release()
    record = await asyncio.wait_for(task, WAIT_S)

    assert record is not None and record.decision.target == "types"
    assert record.t == pytest.approx(kit.clock.now()), "the change itself is timed at the answer"
    assert kit.director.window.on_this_slide() == "so there are three answer types yes or no a choice and a score"


async def test_after_a_cut_the_carried_words_are_asked_about_for_the_new_slide(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    await kit.say("old words about the price")
    await kit.clock.advance(5.0)
    await kit.say("now on to the three answer types")
    kit.jev.script(started("types"))
    await kit.tick()

    record = await kit.tick()
    assert record is not None, "the window changed with the cut, so the new slide is asked about"
    assert record.on_screen == "types"
    assert kit.jev.calls[-1].state["on_this_slide"] == "now on to the three answer types"
    assert "started__types" not in kit.jev.calls[-1].questions and "started__price" in kit.jev.calls[-1].questions
    assert "covered__types.three" in kit.jev.calls[-1].questions


async def test_a_key_press_cuts_everything(make: Callable[..., Kit]) -> None:
    kit = make()
    await kit.say(words(8))
    number = await kit.say("these words are still being revised", final=False)
    await kit.clock.advance(0.2)
    await kit.director.on_key("next", "price")

    assert kit.director.window.on_this_slide() == ""
    assert kit.director.window.just_said(kit.clock.now()) == ""
    assert await kit.tick() is None
    assert kit.jev.calls == []

    # The engine goes on revising the utterance that was in progress: only its new words count.
    await kit.clock.advance(1.0)
    await kit.say("these words are still being revised and here come six brand new words", final=True, utterance=number)
    await kit.tick()
    state = kit.jev.calls[0].state
    assert state["on_this_slide"] == "and here come six brand new words"
    assert state["just_said"] == "and here come six brand new words"
    assert state["on_screen"]["title"] == "What It Costs"


# ========================================================================================= 5. keys


@pytest.mark.parametrize("action", protocol.KEY_ACTIONS)
async def test_every_key_action_moves_the_director(make: Callable[..., Kit], action: str) -> None:
    kit = make()
    target = "end" if action == "last" else "limits"
    await kit.director.handle(protocol.parse({"type": "key", "action": action, "slide": target}))

    assert kit.director.rules.on_screen == target
    assert kit.outbox.messages == [
        {"type": "show", "slide": target, "cause": "key", "rule": "", "reason": "", "t": pytest.approx(kit.clock.now())}
    ]
    assert kit.director.rules.hold_left(kit.clock.now()) == kit.settings.timers.manual_hold_s
    lines = kit.lines()
    assert [(line["kind"], line["slide"]) for line in lines] == [("key", target), ("show", target)]
    assert lines[0]["action"] == action and lines[1]["cause"] == "key"


async def test_a_key_for_the_slide_on_screen_holds_and_is_acknowledged(make: Callable[..., Kit]) -> None:
    kit = make()
    await goto(kit, "price")
    await kit.clock.advance(60.0)
    assert kit.director.rules.hold_left(kit.clock.now()) == 0.0
    text = await kit.say_words(8)

    await kit.director.on_key("next", "price")
    assert kit.director.rules.on_screen == "price"
    assert kit.outbox.messages == [
        {"type": "show", "slide": "price", "cause": "key", "rule": "", "reason": "", "t": pytest.approx(kit.clock.now())}
    ]
    assert kit.director.rules.hold_left(kit.clock.now()) == kit.settings.timers.manual_hold_s
    assert kit.director.window.on_this_slide() == text, "the slide did not change, so its words stay"
    assert [line["kind"] for line in kit.lines()][-2:] == ["transcript", "key"], "no slide went on screen"

    # Automatic changes are held: an explicit hand-off, which would otherwise advance at once, stays.
    record = await kit.spoken_tick(handoff("types"))
    assert (record.decision.action, record.decision.rule) == ("stay", "manual_hold")
    assert kit.director.rules.on_screen == "price"
    assert kit.outbox.last("tick")["hold_s"] == pytest.approx(kit.settings.timers.manual_hold_s - 1.0)

    await kit.clock.advance(kit.settings.timers.manual_hold_s)
    record = await kit.spoken_tick(handoff("types"))
    assert (record.decision.action, record.decision.target) == ("advance", "types")


@pytest.mark.parametrize("slide", ["nope", "composed", "PRICE", " price", "price\u0000", "x" * 5000])
async def test_a_key_for_an_unknown_slide_brings_the_page_back(make: Callable[..., Kit], slide: str) -> None:
    kit = make()
    await goto(kit, "price")
    await kit.clock.advance(60.0)
    text = await kit.say_words(8)
    lines_before = kit.lines()

    await kit.director.on_key("goto", slide)
    assert kit.outbox.messages == [
        {"type": "show", "slide": "price", "cause": "sync", "rule": "", "reason": "", "t": pytest.approx(kit.clock.now())}
    ]
    assert kit.director.rules.on_screen == "price"
    assert kit.director.rules.hold_left(kit.clock.now()) == 0.0
    assert kit.director.window.on_this_slide() == text
    assert kit.lines() == lines_before

    record = await kit.tick()
    assert record is not None and record.decision.rule == "still_on_topic"


async def test_a_key_for_an_unknown_slide_does_not_make_an_answer_stale(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    kit.jev.script(started("types"))
    kit.jev.hold()
    await kit.say_words(8)
    task = kit.begin_tick()
    await kit.jev.wait_for_request()
    await kit.director.on_key("goto", "nope")
    kit.jev.release()
    record = await asyncio.wait_for(task, WAIT_S)
    assert record is not None and record.decision.rule == "next_started"
    assert kit.director.rules.on_screen == "types"


async def test_a_key_press_during_a_request_makes_the_answer_stale(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    # Without the key press this answer would advance to "types" and cover a talking point.
    kit.jev.script(Reply(still=0.05, started={"types": 0.95, "end": 0.9}, covered={"price.per_million": 1.0}))
    kit.jev.hold()
    await kit.say_words(8)
    task = kit.begin_tick()
    await kit.jev.wait_for_request()

    await kit.clock.advance(0.2)
    await kit.director.on_key("goto", "limits")
    kit.jev.release()
    record = await asyncio.wait_for(task, WAIT_S)

    assert record is not None
    assert (record.decision.action, record.decision.rule, record.decision.target) == ("stay", "stale", None)
    assert kit.director.rules.on_screen == "limits"
    assert kit.director.rules.streaks() == {} and kit.director.rules.covered == set(), "a stale answer is not evidence"
    assert [(m["type"], m.get("slide"), m.get("cause")) for m in kit.outbox.messages] == [
        ("show", "limits", "key"),
        ("tick", None, None),
    ]
    tick = kit.outbox.last("tick")
    assert tick["decision"]["rule"] == "stale" and tick["answers"] is None and tick["error"] == ""
    assert all(point["done"] is False for point in tick["points"])
    assert (kit.director.ticks, kit.director.failed) == (1, 0)

    # The next tick is about the slide the key chose.
    assert await kit.tick() is None, "the key press cut the window, so there is nothing to ask yet"
    await kit.clock.advance(1.0)
    await kit.say_words(8, start=10)
    record = await kit.tick()
    assert record is not None and record.on_screen == "limits"
    call = kit.jev.calls[-1]
    assert call.state["on_screen"]["title"] == "Where It Fails"
    assert call.state["just_said"] == words(8, start=10)
    assert kit.director.window.on_this_slide() == words(8, start=10)
    assert "started__limits" not in call.questions and "started__price" in call.questions


async def test_a_key_press_during_a_failing_request_keeps_the_keys_slide(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    kit.jev.script(Fail("timeout"))
    kit.jev.hold()
    await kit.say_words(8)
    task = kit.begin_tick()
    await kit.jev.wait_for_request()
    await kit.director.on_key("prev", "intro")
    kit.jev.release()
    record = await asyncio.wait_for(task, WAIT_S)
    assert record is not None and record.decision.rule == "no_answer"
    assert kit.director.rules.on_screen == "intro"
    assert kit.outbox.of("show") == [
        {"type": "show", "slide": "intro", "cause": "key", "rule": "", "reason": "", "t": pytest.approx(kit.clock.now())}
    ]


async def test_run_follows_a_key_press_during_a_request(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    kit.jev.script(started("types"))
    kit.jev.hold()
    kit.start()
    await kit.say_words(8)
    await kit.advance(0.5)
    await kit.jev.wait_for_request()
    await kit.director.on_key("goto", "end")
    kit.jev.release()
    await kit.advance(1.0)

    assert kit.director.rules.on_screen == "end"
    assert kit.outbox.last("tick")["decision"]["rule"] == "stale"
    assert kit.outbox.last("show")["slide"] == "end"

    await kit.say_words(8, start=10)
    await kit.advance(1.0)
    assert len(kit.jev.calls) == 2
    assert kit.jev.calls[1].state["on_screen"]["title"] == "Thank You"


# ===================================================================== 6. pause, resume and the modes


def status_message(**changes: Any) -> dict[str, Any]:
    """A `status` message as the director sends it when all is well, with some fields replaced."""
    return {"type": "status", "state": "ok", "mode": "talk", "paused": False, "detail": "", "errors": 0, **changes}


async def test_pause_and_resume_tell_the_page_and_the_recording(make: Callable[..., Kit]) -> None:
    kit = make()
    await kit.say_words(8)
    await kit.director.handle(protocol.parse({"type": "pause", "paused": True}))
    assert kit.director.rules.paused is True
    assert kit.outbox.messages == [status_message(paused=True)]

    await kit.director.set_paused(True)
    assert len(kit.outbox.messages) == 1, "pausing twice is one pause"
    assert await kit.tick() is None

    await kit.clock.advance(2.0)
    await kit.director.handle(protocol.parse({"type": "pause", "paused": False}))
    assert kit.director.rules.paused is False
    assert kit.outbox.messages == [status_message(paused=True), status_message(paused=False)]
    assert await kit.tick() is None, "nothing said before the talk resumed is asked about"
    await kit.clock.advance(1.0)
    await kit.say_words(8, start=10)
    assert await kit.tick() is not None
    assert [(line["kind"], line["paused"]) for line in kit.lines("pause")] == [("pause", True), ("pause", False)]


async def test_what_was_said_during_a_pause_does_not_move_the_deck_after_it(make: Callable[..., Kit]) -> None:
    """A pause is for an aside. An aside about the next slide must not bring that slide up after the pause."""
    # Whenever this Jev is asked without a script, it says the presenter started on the next slide.
    kit = make(settings=fast_settings(), default=started("types"))
    await goto(kit, "price")
    await kit.clock.advance(20.0)
    await kit.say("the price is quoted per million input tokens")
    kit.jev.script(Reply(still=0.95))
    assert await kit.tick() is not None

    await kit.clock.advance(1.0)
    await kit.director.set_paused(True)
    await kit.clock.advance(1.0)
    await kit.say("we get to the three answer types in a minute they are yes no choice and score")
    await kit.clock.advance(2.0)
    kit.outbox.clear()
    await kit.director.set_paused(False)

    assert await kit.tick() is None, "the aside is not asked about"
    assert kit.director.rules.on_screen == "price" and kit.outbox.of("show") == []
    assert kit.director.window.just_said(kit.clock.now()) == ""
    assert kit.director.window.on_this_slide() == "", "the window starts again when the talk resumes"

    await kit.clock.advance(1.0)
    back = "so back to the price it is quoted per million"
    await kit.say(back)
    kit.jev.script(Reply(still=0.95))
    record = await kit.tick()
    assert record is not None and record.state["just_said"] == back and record.state["on_this_slide"] == back
    assert kit.director.rules.on_screen == "price"


async def test_an_utterance_that_runs_through_the_end_of_a_pause_keeps_only_its_later_words(
    make: Callable[..., Kit],
) -> None:
    """The engine sends the whole utterance every time. The part said during the pause stays out."""
    kit = make()
    await kit.director.set_paused(True)
    await kit.clock.advance(1.0)
    aside = "one moment please i need a sip of water"
    await kit.say(aside, final=False, utterance=7)
    await kit.clock.advance(2.0)
    await kit.director.set_paused(False)
    await kit.clock.advance(1.0)
    await kit.say(aside + " right so the price is quoted per million", final=False, utterance=7)
    assert kit.director.window.just_said(kit.clock.now()) == "right so the price is quoted per million"
    await kit.clock.advance(1.0)
    await kit.say(aside + " right so the price is quoted per million input tokens", final=True, utterance=7)
    assert kit.director.window.on_this_slide() == "right so the price is quoted per million input tokens"


@pytest.mark.parametrize(("before", "after"), [("talk", "qa"), ("qa", "talk")])
async def test_a_mode_switch_starts_the_window_again(make: Callable[..., Kit], before: str, after: str) -> None:
    """The end of the talk is not a question from the audience, and a question is not the next part of the talk."""
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    await kit.director.set_mode(before)  # type: ignore[arg-type]
    await kit.clock.advance(20.0)
    await kit.say_words(8)
    kit.jev.script(Reply(still=0.95))
    assert await kit.tick() is not None

    await kit.clock.advance(1.0)
    await kit.say("these words about the answer types were said just before the switch")
    await kit.clock.advance(1.0)
    kit.jev.script(Reply(still=0.05, started={"types": 0.95}))
    await kit.director.set_mode(after)  # type: ignore[arg-type]

    assert await kit.tick() is None, "nothing said before the switch is asked about in the new mode"
    assert kit.director.window.on_this_slide() == ""
    assert kit.director.rules.on_screen == "price"

    await kit.clock.advance(1.0)
    said = await kit.say_words(8, start=10)
    kit.jev.script(Reply(still=0.95))
    record = await kit.tick()
    assert record is not None and record.mode == after and record.state["just_said"] == said


async def test_resuming_when_not_paused_changes_nothing(make: Callable[..., Kit]) -> None:
    kit = make()
    await kit.director.set_paused(False)
    assert kit.outbox.messages == [] and kit.lines() == []


@pytest.mark.parametrize("resume_before_the_answer", [False, True])
async def test_pausing_during_a_request_makes_the_answer_stale(
    make: Callable[..., Kit], resume_before_the_answer: bool
) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    kit.jev.script(started("types"))
    kit.jev.hold()
    await kit.say_words(8)
    task = kit.begin_tick()
    await kit.jev.wait_for_request()
    await kit.director.set_paused(True)
    if resume_before_the_answer:
        await kit.director.set_paused(False)
    kit.jev.release()
    record = await asyncio.wait_for(task, WAIT_S)

    assert record is not None and record.decision.rule == "stale"
    assert kit.director.rules.on_screen == "price" and kit.outbox.of("show") == []
    assert kit.director.rules.streaks() == {}


async def test_a_mode_switch_tells_the_page_and_changes_the_questions(make: Callable[..., Kit]) -> None:
    kit = make()
    await goto(kit, "price")
    await kit.spoken_tick()
    kit.outbox.clear()

    await kit.director.handle(protocol.parse({"type": "mode", "mode": "qa"}))
    assert kit.director.rules.mode == "qa"
    assert kit.outbox.messages == [status_message(mode="qa")], "a mode switch on a deck slide shows no other slide"
    await kit.director.set_mode("qa")
    assert len(kit.outbox.messages) == 1, "choosing the mode that is on already changes nothing"

    await kit.spoken_tick()
    await kit.director.set_mode("talk")
    await kit.spoken_tick()
    talk, qa, talk_again = (set(call.questions) for call in kit.jev.calls)
    assert keys.HANDING_OFF in talk and keys.LAYOUT not in talk
    assert keys.HANDING_OFF not in qa and keys.LAYOUT in qa and "about__b-maths" in qa
    assert talk_again == talk
    assert [message["mode"] for message in kit.outbox.of("tick")] == ["qa", "talk"]
    assert [(line["kind"], line["mode"]) for line in kit.lines("mode")] == [("mode", "qa"), ("mode", "talk")]


@pytest.mark.parametrize(("before", "after"), [("talk", "qa"), ("qa", "talk")])
async def test_a_mode_switch_during_a_request_makes_the_answer_stale(
    make: Callable[..., Kit], before: str, after: str
) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    await kit.director.set_mode(before)  # type: ignore[arg-type]
    kit.outbox.clear()
    kit.jev.script(Reply(still=0.05, started={"end": 0.95}, blocks={"b-price": 0.95, "b-speed": 0.95}))
    kit.jev.hold()
    await kit.say_words(8)
    task = kit.begin_tick()
    await kit.jev.wait_for_request()
    await kit.director.set_mode(after)  # type: ignore[arg-type]
    kit.jev.release()
    record = await asyncio.wait_for(task, WAIT_S)

    assert record is not None and record.decision.rule == "stale" and record.mode == before
    assert kit.director.rules.on_screen == "price" and kit.director.rules.offer is None
    assert kit.outbox.kinds() == ["status", "tick"]

    # The next words are asked about with the questions of the new mode.
    await kit.clock.advance(1.0)
    await kit.say_words(8, start=10)
    record = await kit.tick()
    assert record is not None and record.mode == after
    assert (keys.LAYOUT in kit.jev.calls[-1].questions) == (after == "qa")


async def test_leaving_qa_mode_on_a_composed_slide_returns_to_the_slide_before_it(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "types")
    await kit.director.set_mode("qa")
    await offer_numbers(kit)
    await kit.director.accept_composed()
    assert kit.director.rules.on_screen == COMPOSED
    await kit.say_words(8)
    await kit.clock.advance(0.5)
    kit.outbox.clear()

    await kit.director.set_mode("talk")
    assert kit.director.rules.on_screen == "types" and kit.director.rules.mode == "talk"
    assert kit.outbox.messages == [
        {"type": "show", "slide": "types", "cause": "sync", "rule": "", "reason": "", "t": pytest.approx(kit.clock.now())},
        status_message(mode="talk"),
    ]
    assert kit.director.window.on_this_slide() == "", "what was said on the composed slide is not said on this one"
    last_two = kit.lines()[-2:]
    assert [(line["kind"]) for line in last_two] == ["mode", "show"]
    assert (last_two[1]["slide"], last_two[1]["cause"]) == ("types", "sync")

    await kit.clock.advance(1.0)
    await kit.say_words(8, start=10)
    record = await kit.tick()
    assert record is not None and record.on_screen == "types" and record.mode == "talk"


async def test_a_mode_switch_empties_the_tray_slot(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    await kit.director.set_mode("qa")
    await offer_numbers(kit)
    kit.outbox.clear()
    await kit.director.set_mode("talk")
    assert kit.director.rules.offer is None
    assert kit.outbox.messages == [{"type": "composed", "offer": None}, status_message(mode="talk")]
    assert kit.director.rules.on_screen == "price"


# ====================================================================== 7. composed slides in Q&A mode


async def test_qa_answers_that_fit_blocks_lead_to_a_composed_message(make: Callable[..., Kit]) -> None:
    kit = make()
    await goto(kit, "price")
    await kit.clock.advance(30.0)
    await kit.director.set_mode("qa")
    kit.outbox.clear()
    reply = about("b-price", "b-speed", layout="numbers", headline="h-numbers")

    for _ in range(kit.settings.thresholds.block_ticks - 1):
        record = await kit.spoken_tick(reply)
        assert record.decision.action == "stay"
    assert kit.outbox.of("composed") == [], "the blocks have to fit on block_ticks ticks in a row"

    record = await kit.spoken_tick(reply)
    assert (record.decision.action, record.decision.rule) == ("offer_composed", "compose")
    assert kit.outbox.kinds()[-2:] == ["composed", "tick"]
    offer = kit.outbox.last("composed")["offer"]
    assert set(offer) == {"slide", "title", "layout", "headline", "blocks", "html", "expires_in_s"}
    assert (offer["slide"], offer["title"], offer["layout"], offer["headline"]) == (
        "composed", "The Numbers", "numbers", "h-numbers",
    )
    assert offer["blocks"] == ["b-price", "b-speed"]
    assert offer["html"].startswith('<section id="composed"') and offer["html"].endswith("</section>")
    assert "$0.04" in offer["html"] and "100 ms" in offer["html"] and "vendor claim" in offer["html"]
    assert offer["expires_in_s"] == kit.settings.compose.offer_ttl_s
    tick = kit.outbox.last("tick")
    assert tick["tray"][-1] == {"slot": "composed", "slide": "composed", "title": "The Numbers", "score": None}
    assert kit.director.rules.on_screen == "price", "an offer is never shown without the presenter"
    offered = kit.lines("composed")
    assert [(line["event"], line["offer"]["blocks"]) for line in offered] == [("offered", ["b-price", "b-speed"])]

    # The same offer is not announced a second time.
    record = await kit.spoken_tick(reply)
    assert record.decision.action == "stay"
    assert len(kit.outbox.of("composed")) == 1


async def test_a_different_offer_replaces_the_one_in_the_tray(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    await kit.director.set_mode("qa")
    await offer_numbers(kit)
    await kit.spoken_tick(about("b-maths", "b-count", layout="rows", headline="h-careful"))
    offers = [message["offer"] for message in kit.outbox.of("composed")]
    assert [(offer["layout"], offer["blocks"]) for offer in offers] == [
        ("numbers", ["b-price", "b-speed"]),
        ("rows", ["b-maths", "b-count"]),
    ]
    assert offers[1]["title"] == "Where To Be Careful"


async def test_accepting_shows_the_composed_slide_and_empties_the_tray_slot(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    await kit.director.set_mode("qa")
    await offer_numbers(kit)
    html = kit.outbox.last("composed")["offer"]["html"]
    await kit.clock.advance(0.5)
    kit.outbox.clear()

    await kit.director.handle(protocol.parse({"type": "accept_composed"}))
    assert kit.director.rules.on_screen == COMPOSED and kit.director.rules.offer is None
    assert kit.outbox.messages == [
        {"type": "show", "slide": "composed", "cause": "composed", "rule": "", "reason": "", "html": html,
         "t": pytest.approx(kit.clock.now())},
        {"type": "composed", "offer": None},
    ]
    lines = kit.lines()[-2:]
    assert [(line["kind"]) for line in lines] == ["composed", "show"]
    assert lines[0]["event"] == "accepted" and (lines[1]["slide"], lines[1]["cause"]) == ("composed", "composed")
    assert kit.director.window.on_this_slide() == "", "accepting is the presenter's change: nothing is carried over"

    # Accepting again finds nothing waiting. The page is told what is on screen, which is this slide still.
    kit.outbox.clear()
    await kit.director.accept_composed()
    assert kit.outbox.messages == [
        {"type": "show", "slide": "composed", "cause": "sync", "rule": "", "reason": "", "html": html,
         "t": pytest.approx(kit.clock.now())},
    ]
    assert kit.director.rules.on_screen == COMPOSED

    # The next tick tells Jev what is on screen: the headline, and the topics of the blocks.
    await kit.clock.advance(1.0)
    await kit.say_words(8)
    record = await kit.tick()
    assert record is not None and record.on_screen == COMPOSED
    call = kit.jev.calls[-1]
    assert call.state["on_screen"] == {"title": "The Numbers", "topic": "the price of a call; how fast a call is"}
    assert call.questions == build_questions(
        deck=kit.deck, on_screen=COMPOSED, mode="qa", covered=set(), tick=len(kit.jev.calls) - 1
    )
    assert "started__price" in call.questions, "the slide before the composed one can be returned to"
    tick = kit.outbox.last("tick")
    assert (tick["on_screen"], tick["next"], tick["points"]) == ("composed", "", [])
    assert tick["tray"][0] == {"slot": "current", "slide": "composed", "title": "The Numbers", "score": 0.95}


async def test_a_rule_can_leave_a_composed_slide_for_a_deck_slide(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    await kit.director.set_mode("qa")
    await offer_numbers(kit)
    await kit.director.accept_composed()
    kit.outbox.clear()
    record = await kit.spoken_tick(started("limits"))
    assert (record.decision.action, record.decision.target) == ("jump", "limits")
    assert kit.director.rules.on_screen == "limits"
    assert [(m["slide"], m["cause"]) for m in kit.outbox.of("show")] == [("limits", "rule")]
    assert "html" not in kit.outbox.last("show")


def sync_show(kit: Kit, slide: str) -> dict[str, Any]:
    """The message that brings a page back to the deck slide the director has on screen."""
    return {"type": "show", "slide": slide, "cause": "sync", "rule": "", "reason": "", "t": pytest.approx(kit.clock.now())}


async def test_accepting_with_nothing_in_the_tray_brings_the_page_back_to_the_slide_on_screen(
    make: Callable[..., Kit],
) -> None:
    """The page draws a composed slide the moment Enter is pressed. When the director has none, the page must leave it."""
    kit = make()
    await goto(kit, "price")
    for mode in ("talk", "qa"):
        await kit.director.set_mode(mode)  # type: ignore[arg-type]
        kit.outbox.clear()
        lines = kit.lines()
        await kit.director.accept_composed()
        assert kit.outbox.messages == [sync_show(kit, "price")]
        kit.outbox.clear()
        await kit.director.dismiss_composed()
        assert kit.outbox.messages == []
        assert kit.director.rules.on_screen == "price"
        assert kit.lines() == lines, "nothing happened, so nothing is recorded"


async def test_dismissing_empties_the_tray_slot(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    await kit.director.set_mode("qa")
    await offer_numbers(kit)
    kit.outbox.clear()

    await kit.director.handle(protocol.parse({"type": "dismiss_composed"}))
    assert kit.director.rules.offer is None and kit.director.rules.on_screen == "price"
    assert kit.outbox.messages == [{"type": "composed", "offer": None}]
    assert [line["event"] for line in kit.lines("composed")] == ["offered", "dismissed"]

    await kit.director.dismiss_composed()
    assert len(kit.outbox.messages) == 1, "dismissing twice is one dismissal"
    await kit.director.accept_composed()
    assert kit.outbox.messages[1:] == [sync_show(kit, "price")] and kit.director.rules.on_screen == "price"


async def test_a_dismissed_slide_stays_out_of_the_tray_until_the_quiet_time_is_over(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings(compose={"dismiss_quiet_s": 20.0}))
    await goto(kit, "price")
    await kit.director.set_mode("qa")
    await offer_numbers(kit)
    await kit.director.dismiss_composed()
    dismissed_at = kit.clock.now()
    kit.outbox.clear()
    same_blocks = about("b-price", "b-speed", layout="numbers", headline="h-numbers")

    # One second later the same blocks still match, and the slide stays away. The page is told why.
    record = await kit.spoken_tick(same_blocks)
    assert (record.decision.action, record.decision.rule) == ("stay", "stay")
    assert "you dismissed that composed slide" in record.decision.reason
    assert kit.outbox.last("tick")["decision"]["reason"] == record.decision.reason
    assert kit.director.rules.offer is None and kit.outbox.of("composed") == []

    # Exactly at the end of the quiet time it is still away. Half a second later it is offered again.
    record = await kit.spoken_tick(same_blocks, step=19.0)
    assert kit.clock.now() - dismissed_at == 20.0
    assert record.decision.action == "stay" and kit.outbox.of("composed") == []
    record = await kit.spoken_tick(same_blocks, step=0.5)
    assert record.decision.action == "offer_composed"
    assert kit.outbox.last("composed")["offer"] is not None

    recorded = kit.lines("composed")
    assert [line["event"] for line in recorded] == ["offered", "dismissed", "offered"]
    assert recorded[1]["t"] == dismissed_at, "the replay needs the time of the dismissal for the quiet time"


async def test_after_a_dismissal_a_different_composed_slide_is_offered_at_once(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    await kit.director.set_mode("qa")
    await offer_numbers(kit)
    await kit.director.dismiss_composed()
    kit.outbox.clear()

    # A slide that takes half of its blocks from the dismissed one is too much like it.
    record = await kit.spoken_tick(about("b-price", "b-limit"))
    assert (record.decision.action, record.decision.rule) == ("stay", "stay")
    assert kit.director.rules.offer is None

    # A slide built from other blocks is a new answer, and goes into the tray.
    record = await kit.spoken_tick(about("b-maths", "b-count"))
    assert record.decision.action == "offer_composed"
    offer = kit.director.rules.offer
    assert offer is not None and set(offer.blocks) == {"b-maths", "b-count"}
    assert kit.outbox.last("composed")["offer"] is not None


async def test_a_recording_with_a_dismissal_replays_without_a_difference(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings(compose={"dismiss_quiet_s": 20.0}))
    await goto(kit, "price")
    await kit.director.set_mode("qa")
    await offer_numbers(kit)
    await kit.director.dismiss_composed()
    same_blocks = about("b-price", "b-speed", layout="numbers", headline="h-numbers")
    await kit.spoken_tick(same_blocks)
    await kit.spoken_tick(same_blocks, step=19.0)
    await kit.spoken_tick(same_blocks, step=0.5)
    await kit.director.accept_composed()

    result = replay_rules(kit.lines(), kit.deck, kit.settings)
    assert (result.diverged_at, result.decisions_changed) == (None, 0)
    assert result.replayed == result.recorded and result.replayed[-1].slide == "composed"
    # With a longer quiet time the slide the presenter accepted would not have been in the tray.
    longer = replay_rules(kit.lines(), kit.deck, fast_settings(compose={"dismiss_quiet_s": 60.0}))
    assert longer.diverged_at is not None and "compose.dismiss_quiet_s" in longer.divergence


async def test_in_talk_mode_the_deck_does_not_go_back_or_far_ahead_by_itself(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "limits")
    # A recap: the words of an earlier slide, tick after tick.
    for _ in range(4):
        record = await kit.spoken_tick(started("price"))
        assert (record.decision.action, record.decision.rule) == ("stay", "stay")
    assert kit.director.rules.on_screen == "limits" and kit.outbox.of("show") == []
    assert kit.lines("show")[-1]["cause"] == "key", "the only slide change so far was the presenter's key"

    # The presenter's own key still goes back. From the first slide the last one is four slides ahead,
    # which is out of reach, and the one before it is in reach.
    await kit.director.on_key("goto", "intro")
    kit.outbox.clear()
    for _ in range(4):
        record = await kit.spoken_tick(started("end"))
        assert (record.decision.action, record.decision.rule) == ("stay", "stay")
    assert kit.director.rules.on_screen == "intro" and kit.outbox.of("show") == []
    record = await kit.spoken_tick(started("limits"))
    assert (record.decision.action, record.decision.rule, record.decision.target) == ("jump", "other_started", "limits")
    assert [(m["slide"], m["cause"]) for m in kit.outbox.of("show")] == [("limits", "rule")]

    # In Q&A mode a question about an earlier slide does bring it back.
    await kit.director.set_mode("qa")
    kit.outbox.clear()
    record = await kit.spoken_tick(started("price"))
    assert (record.decision.action, record.decision.target) == ("jump", "price")
    assert [(m["slide"], m["cause"]) for m in kit.outbox.of("show")] == [("price", "rule")]


async def test_an_offer_expires_under_run_and_a_new_page_sees_it_meanwhile(make: Callable[..., Kit]) -> None:
    ttl_s = 10.0
    kit = make(settings=fast_settings(compose={"offer_ttl_s": ttl_s}))
    await goto(kit, "price")
    await kit.director.set_mode("qa")
    await offer_numbers(kit)
    made_at = kit.clock.now()
    assert kit.outbox.last("composed")["offer"]["expires_in_s"] == ttl_s
    kit.start()

    await kit.advance(4.0)
    hello = kit.director.hello_messages()
    waiting = hello[2]
    assert waiting["type"] == "composed" and waiting["offer"]["blocks"] == ["b-price", "b-speed"]
    assert waiting["offer"]["html"] == kit.outbox.last("composed")["offer"]["html"]
    assert waiting["offer"]["expires_in_s"] == pytest.approx(ttl_s - (kit.clock.now() - made_at), abs=0.06)

    await kit.advance(ttl_s - 4.0 - 0.2)
    assert kit.outbox.last("composed")["offer"] is not None, "the offer left the tray before offer_ttl_s"

    await kit.advance(1.0)
    assert kit.outbox.last("composed") == {"type": "composed", "offer": None}
    assert kit.director.rules.offer is None
    assert kit.director.hello_messages()[2] == {"type": "composed", "offer": None}
    assert [line["event"] for line in kit.lines("composed")] == ["offered", "expired"]
    assert kit.director.rules.on_screen == "price"


async def test_a_slide_that_ran_out_is_not_put_back_while_the_presenter_keeps_talking_about_it(
    make: Callable[..., Kit],
) -> None:
    """The same blocks still match on every tick. Without a quiet time the tray would empty and fill
    again with the same slide and a fresh countdown, for as long as the presenter talks."""
    ttl_s, quiet_s = 10.0, 20.0
    kit = make(settings=fast_settings(compose={"offer_ttl_s": ttl_s, "dismiss_quiet_s": quiet_s}))
    await goto(kit, "price")
    await kit.director.set_mode("qa")
    await offer_numbers(kit)
    made_at = kit.clock.now()
    kit.jev.default = about("b-price", "b-speed", layout="numbers", headline="h-numbers")
    kit.outbox.clear()
    kit.start()
    said = 0

    async def talk(seconds: float) -> None:
        """A new sentence about the same figures every half second."""
        nonlocal said
        for _ in range(round(seconds / 0.5)):
            said += 1
            await kit.say_words(8, start=(said * 8) % 16)
            await kit.advance(0.5)

    await talk(ttl_s - 0.5)
    assert kit.outbox.of("composed") == [], "the waiting slide was taken back or offered again before its time"

    await talk(1.5)
    assert kit.outbox.of("composed") == [{"type": "composed", "offer": None}]
    ran_out = kit.lines("composed")[-1]
    assert ran_out["event"] == "expired" and ran_out["t"] > made_at + ttl_s
    assert kit.director.rules.dismissed() == frozenset({"b-price", "b-speed"})
    assert kit.director.rules.quiet_since() == ran_out["t"]

    await talk(quiet_s - 2.0)
    assert kit.outbox.of("composed") == [{"type": "composed", "offer": None}], "the slide came back during its quiet time"
    held = kit.outbox.last("tick")["decision"]
    assert held["action"] == "stay" and "ran out in the tray" in held["reason"]

    await talk(3.0)
    again = kit.outbox.last("composed")["offer"]
    assert again is not None and again["blocks"] == ["b-price", "b-speed"], "after the quiet time the slide may be offered again"
    events = kit.lines("composed")
    assert [line["event"] for line in events] == ["offered", "expired", "offered"]
    assert events[2]["t"] > ran_out["t"] + quiet_s

    # The recording carries the moment the slide ran out, so a replay with the same settings decides the same.
    same = replay_rules(kit.lines(), kit.deck, kit.settings)
    assert (same.decisions_changed, same.diverged_at) == (0, None)


async def test_accepting_an_offer_that_has_expired_brings_the_page_back_to_the_slide_on_screen(
    make: Callable[..., Kit],
) -> None:
    """The page still had the offer in its tray and drew it on Enter. The director had dropped it."""
    kit = make(settings=fast_settings(compose={"offer_ttl_s": 10.0}))
    await goto(kit, "price")
    await kit.director.set_mode("qa")
    await offer_numbers(kit)
    await kit.clock.advance(10.5)
    kit.outbox.clear()
    lines = kit.lines()
    await kit.director.accept_composed()
    assert kit.director.rules.on_screen == "price"
    assert kit.outbox.messages == [{"type": "composed", "offer": None}, sync_show(kit, "price")]
    assert kit.director.rules.hold_left(kit.clock.now()) == 0.0, "nothing was accepted, so nothing is held"
    assert kit.lines() == lines


def undrawable_deck() -> Any:
    """The small deck with one layout the composer cannot draw, so every offer the rules make fails to render."""
    return replace(make_deck(), layouts=(Layout("mosaic", "the answer is a wall of tiles", (), 2, 4),))


async def test_a_block_library_that_cannot_be_drawn_does_not_stop_direct_ticks(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings(), deck=undrawable_deck())
    await goto(kit, "price")
    await kit.director.set_mode("qa")
    kit.outbox.clear()
    for _ in range(3):
        record = await kit.spoken_tick(about("b-price", "b-speed"))
        assert record.error == ""
    assert len(kit.outbox.of("tick")) == 3
    assert all(message["offer"] is None for message in kit.outbox.of("composed")), "a slide that cannot be drawn was offered"
    assert kit.director.rules.offer is None
    hello = kit.director.hello_messages()
    assert hello[2] == {"type": "composed", "offer": None}
    await kit.director.accept_composed()
    assert kit.director.rules.on_screen == "price"

    # The rest of the deck still works.
    record = await kit.spoken_tick(started("limits"))
    assert kit.director.rules.on_screen == "limits" and record.decision.action == "jump"


async def test_a_block_library_that_cannot_be_drawn_does_not_stop_run(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings(), deck=undrawable_deck(), default=about("b-price", "b-speed"))
    await goto(kit, "price")
    await kit.director.set_mode("qa")
    task = kit.start()
    for start in (0, 8, 16):
        await kit.say_words(8, start=start)
        await kit.advance(1.0)
    assert not task.done()
    assert (kit.director.ticks, kit.director.failed, kit.director.manual) == (3, 0, False)
    assert len(kit.outbox.of("tick")) == 3
    assert all(message["offer"] is None for message in kit.outbox.of("composed"))


# ===================================================================================== 8. failures


@pytest.mark.parametrize("kind", JEV_ERROR_KINDS)
async def test_every_kind_of_jev_error_gives_a_tick_with_an_error_and_no_answer(make: Callable[..., Kit], kind: str) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    await kit.spoken_tick(started("types", p=0.6))
    record = await kit.spoken_tick(Fail(kind, backoff_s=2.0 if kind in ("rate_limit", "overloaded") else 0.0))

    assert record.error.startswith(kind), f"the error {record.error!r} does not name its kind"
    assert (record.decision.action, record.decision.rule, record.decision.target) == ("stay", "no_answer", None)
    assert record.answers == {} and record.latency_ms is None and record.input_tokens is None
    tick = kit.outbox.last("tick")
    assert tick["error"] == record.error and tick["answers"] is None
    assert tick["decision"]["rule"] == "no_answer" and tick["decision"]["reason"].endswith(".")
    assert (tick["latency_ms"], tick["input_tokens"]) == (None, None)
    assert tick["totals"] == {"ticks": 1, "failed": 1, "input_tokens": 1000, "cost_usd": pytest.approx(0.000042)}
    assert kit.director.rules.on_screen == "price" and kit.outbox.of("show") == []
    assert kit.lines("tick")[-1]["error"] == record.error


async def test_a_failed_request_starts_the_count_of_ticks_in_a_row_again(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings(thresholds={"next_ticks": 2}))
    await goto(kit, "price")
    rules = [(await kit.spoken_tick(reply)).decision.rule for reply in (started("types"), Fail("timeout"), started("types"))]
    assert rules == ["stay", "no_answer", "stay"], "two answers with a failure between them are not two in a row"
    assert kit.director.rules.on_screen == "price"
    assert (await kit.spoken_tick(started("types"))).decision.rule == "next_started"
    assert kit.director.rules.on_screen == "types"


async def test_the_counters_follow_answers_failures_and_tokens(make: Callable[..., Kit]) -> None:
    kit = make()
    script = [
        Reply(still=0.9, input_tokens=1200),
        Fail("timeout"),
        Reply(still=0.9, input_tokens=None),
        Boom(),
        Reply(still=0.9, input_tokens=800),
        Fail("auth"),
    ]
    for behaviour in script:
        await kit.spoken_tick(behaviour)
    assert (kit.director.ticks, kit.director.failed, kit.director.input_tokens) == (3, 3, 2000)
    assert [message["totals"]["ticks"] for message in kit.outbox.of("tick")] == [1, 1, 2, 2, 3, 3]
    assert [message["totals"]["failed"] for message in kit.outbox.of("tick")] == [0, 1, 1, 2, 2, 3]
    assert [message["totals"]["input_tokens"] for message in kit.outbox.of("tick")] == [1200, 1200, 1200, 1200, 2000, 2000]
    assert kit.outbox.last("tick")["totals"]["cost_usd"] == pytest.approx(2000 * 0.042 / 1e6)
    assert [message["input_tokens"] for message in kit.outbox.of("tick")] == [1200, None, None, None, 800, None]


@pytest.mark.parametrize("limit", [1, 3])
async def test_failures_in_a_row_switch_the_page_to_manual_and_a_success_switches_back(
    make: Callable[..., Kit], limit: int
) -> None:
    kit = make(settings=make_settings(tick={"errors_before_manual": limit}))
    for _ in range(limit - 1):
        await kit.spoken_tick(Fail("timeout"))
    assert kit.outbox.of("status") == [] and kit.director.manual is False

    await kit.spoken_tick(Fail("connection"))
    assert kit.director.manual is True
    assert kit.outbox.kinds()[-2:] == ["tick", "status"]
    status = kit.outbox.last("status")
    assert (status["state"], status["errors"], status["mode"], status["paused"]) == ("manual", limit, "talk", False)
    detail = status["detail"]
    assert detail.strip() and detail.endswith(".") and "—" not in detail and "Traceback" not in detail
    assert str(limit) in detail

    await kit.spoken_tick(Fail("timeout"))
    assert len(kit.outbox.of("status")) == 1, "manual mode is announced once, not on every failure"
    assert kit.director.hello_messages()[3]["state"] == "manual"

    await kit.spoken_tick(STILL)
    assert kit.director.manual is False
    assert kit.outbox.kinds()[-2:] == ["tick", "status"]
    assert kit.outbox.last("status") == status_message()
    assert kit.director.hello_messages()[3] == status_message()


async def test_a_success_between_failures_keeps_the_page_out_of_manual(make: Callable[..., Kit]) -> None:
    kit = make(settings=make_settings(tick={"errors_before_manual": 3}))
    for behaviour in (Fail("timeout"), Fail("timeout"), STILL, Fail("timeout"), Fail("timeout")):
        await kit.spoken_tick(behaviour)
    assert kit.director.manual is False and kit.outbox.of("status") == []


async def test_run_reaches_manual_on_one_sentence_that_keeps_failing_and_recovers(make: Callable[..., Kit]) -> None:
    kit = make(default=Fail("connection"))
    kit.start()
    await kit.say_words(8)
    await kit.advance(5.0)
    assert kit.director.manual is True
    assert kit.outbox.last("status")["state"] == "manual"
    assert len(kit.jev.calls) >= kit.settings.tick.errors_before_manual

    kit.jev.default = STILL
    await kit.advance(1.0)
    assert kit.director.manual is False and kit.outbox.last("status") == status_message()
    calls = len(kit.jev.calls)
    await kit.advance(3.0)
    assert len(kit.jev.calls) == calls, "after an answer the same words are not asked about again"


@pytest.mark.parametrize(
    "error", [RuntimeError("the client broke"), ValueError("bad"), KeyError("answers"), TimeoutError(), OSError("network")]
)
async def test_an_unexpected_exception_from_the_client_is_a_failed_tick(make: Callable[..., Kit], error: Exception) -> None:
    kit = make()
    record = await kit.spoken_tick(Boom(error))
    assert record.error != "" and record.decision.rule == "no_answer"
    assert (kit.director.ticks, kit.director.failed) == (0, 1)
    assert kit.outbox.last("tick")["error"] == record.error


async def test_an_unexpected_exception_from_the_client_does_not_stop_run(make: Callable[..., Kit]) -> None:
    kit = make()
    kit.jev.script(Boom(RuntimeError("the client broke")), Boom(ZeroDivisionError()))
    task = kit.start()
    await kit.say_words(8)
    await kit.advance(3.0)

    assert not task.done()
    assert [message["error"] != "" for message in kit.outbox.of("tick")] == [True, True, False]
    assert (kit.director.ticks, kit.director.failed) == (1, 2)
    await kit.say_words(4, start=10)
    await kit.advance(1.0)
    assert kit.director.ticks == 2


async def test_an_exception_from_send_does_not_stop_run(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    kit.jev.script(started("types"))
    task = kit.start()
    kit.outbox.fail_next = 2  # the show and the tick message of the first tick are both lost
    await kit.say_words(8)
    await kit.advance(1.0)

    assert not task.done()
    assert kit.outbox.failures == 2 and kit.outbox.messages == []
    assert kit.director.rules.on_screen == "types"
    assert (kit.director.ticks, kit.director.failed, kit.director.manual) == (1, 0, False)

    await kit.say_words(8, start=10)
    await kit.advance(1.0)
    assert kit.outbox.kinds() == ["tick"]
    # A page that reconnects is told where the director is.
    assert kit.director.hello_messages()[1]["slide"] == "types"


async def test_an_exception_from_send_does_not_reach_the_page_handlers(make: Callable[..., Kit]) -> None:
    kit = make()
    kit.outbox.fail_next = 100
    await kit.director.on_key("goto", "price")
    await kit.director.on_key("goto", "nope")
    await kit.director.set_mode("qa")
    await kit.director.set_paused(True)
    await kit.director.set_paused(False)
    await kit.director.accept_composed()
    await kit.director.dismiss_composed()
    record = await kit.spoken_tick(STILL)
    assert record.error == ""
    assert (kit.director.rules.on_screen, kit.director.rules.mode) == ("price", "qa")
    assert kit.outbox.messages == [] and kit.outbox.failures >= 5


async def test_a_cancelled_run_stops_at_once(make: Callable[..., Kit]) -> None:
    kit = make()
    kit.jev.hold()
    task = kit.start()
    await kit.say_words(8)
    await kit.advance(0.5)
    await kit.jev.wait_for_request()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, WAIT_S)
    assert kit.director.failed == 0


# =============================================================================== 9. hello_messages


async def test_hello_messages_for_a_fresh_director(make: Callable[..., Kit]) -> None:
    kit = make()
    messages = kit.director.hello_messages()
    assert [message["type"] for message in messages] == ["hello", "show", "composed", "status"]
    hello, show, composed, status = messages
    assert (hello["version"], hello["jev"], hello["model"]) == (protocol.VERSION, "live", kit.settings.jev.model)
    assert (hello["on_screen"], hello["mode"], hello["paused"]) == ("intro", "talk", False)
    assert hello["deck_slide"] == "intro"
    assert [slide["id"] for slide in hello["slides"]] == list(SLIDE_IDS)
    assert show == {"type": "show", "slide": "intro", "cause": "sync", "rule": "", "reason": "", "t": kit.clock.now()}
    assert composed == {"type": "composed", "offer": None}
    assert status == status_message()
    for message in messages:
        protocol.encode(message)
    assert kit.director.hello_messages() == messages, "asking twice gives the same answer"
    assert kit.outbox.messages == [], "hello_messages only builds the messages; the server sends them to one page"


async def test_every_hello_of_one_director_carries_its_name_and_another_director_has_another(
    make: Callable[..., Kit],
) -> None:
    """A page reads `instance` to tell a director that was started again from a connection that only dropped."""
    kit, other = make(), make()
    name = kit.director.instance
    assert isinstance(name, str) and len(name) >= 8
    assert kit.director.hello_messages()[0]["instance"] == name
    await kit.spoken_tick(STILL)
    assert kit.director.hello_messages()[0]["instance"] == name, "the name does not change while the director runs"
    assert other.director.instance != name


async def test_hello_messages_end_with_the_last_tick(make: Callable[..., Kit]) -> None:
    kit = make()
    await kit.spoken_tick(STILL)
    await kit.spoken_tick(Fail("timeout"))
    messages = kit.director.hello_messages()
    assert [message["type"] for message in messages] == ["hello", "show", "composed", "status", "tick"]
    assert messages[4] == kit.outbox.last("tick") and messages[4]["n"] == 2


async def test_hello_messages_reflect_keys_mode_and_pause(make: Callable[..., Kit]) -> None:
    kit = make()
    await kit.director.on_key("goto", "limits")
    await kit.director.on_key("prev", "types")
    await kit.director.set_mode("qa")
    await kit.director.set_paused(True)
    hello, show, composed, status = kit.director.hello_messages()
    assert (hello["on_screen"], hello["mode"], hello["paused"]) == ("types", "qa", True)
    assert hello["deck_slide"] == "types"
    assert (show["slide"], show["cause"]) == ("types", "sync") and "html" not in show
    assert composed == {"type": "composed", "offer": None}
    assert status == status_message(mode="qa", paused=True)


async def test_hello_messages_on_a_composed_slide_carry_its_markup(make: Callable[..., Kit]) -> None:
    kit = make(settings=fast_settings())
    await goto(kit, "price")
    await kit.director.set_mode("qa")
    await offer_numbers(kit)
    html = kit.outbox.last("composed")["offer"]["html"]

    waiting = kit.director.hello_messages()
    assert [message["type"] for message in waiting] == ["hello", "show", "composed", "status", "tick"]
    assert waiting[1]["slide"] == "price" and waiting[2]["offer"]["html"] == html

    await kit.director.accept_composed()
    hello, show, composed, status, tick = kit.director.hello_messages()
    assert hello["on_screen"] == "composed" and hello["mode"] == "qa"
    assert hello["deck_slide"] == "price", "the deck slide under the composed one, for the keys of a page that connects now"
    assert (show["slide"], show["cause"], show["html"]) == ("composed", "sync", html)
    assert composed == {"type": "composed", "offer": None}
    assert status == status_message(mode="qa")
    assert tick == kit.outbox.last("tick")


async def test_hello_messages_in_manual_mode(make: Callable[..., Kit]) -> None:
    kit = make(settings=make_settings(tick={"errors_before_manual": 2}))
    await kit.spoken_tick(Fail("timeout"))
    await kit.spoken_tick(Fail("timeout"))
    messages = kit.director.hello_messages()
    assert [message["type"] for message in messages] == ["hello", "show", "composed", "status", "tick"]
    status = messages[3]
    assert status["state"] == "manual" and status["errors"] == 2 and status["detail"].strip()
    assert messages[4]["error"] != ""


async def test_a_simulated_client_is_called_simulated_everywhere(make: Callable[..., Kit]) -> None:
    kit = make(simulated=True)
    record = await kit.spoken_tick(STILL)
    hello = kit.director.hello_messages()[0]
    assert (hello["jev"], hello["model"]) == ("simulated", "simulated")
    assert kit.director.model == "simulated"
    assert record.simulated is True
    assert kit.outbox.last("tick")["simulated"] is True
    assert kit.lines("tick")[0]["simulated"] is True

    failed = await kit.spoken_tick(Fail("timeout"))
    assert failed.simulated is True and kit.outbox.last("tick")["simulated"] is True


# ============================================================================ 10. stop and aclose


async def test_stop_makes_run_return(make: Callable[..., Kit]) -> None:
    kit = make()
    task = kit.start()
    await kit.say_words(8)
    await kit.advance(1.0)
    kit.director.stop()
    kit.director.stop()
    await kit.advance(1.0)
    assert await asyncio.wait_for(task, WAIT_S) is None
    calls = len(kit.jev.calls)
    await kit.say_words(8, start=10)
    await kit.advance(2.0)
    assert len(kit.jev.calls) == calls == 1, "a stopped director asks nothing"


async def test_stop_lets_the_tick_in_progress_finish(make: Callable[..., Kit]) -> None:
    kit = make()
    kit.jev.hold()
    task = kit.start()
    await kit.say_words(8)
    await kit.advance(0.5)
    await kit.jev.wait_for_request()
    kit.director.stop()
    await kit.advance(1.0)
    assert not task.done()
    kit.jev.release()
    await kit.advance(1.0)
    assert await asyncio.wait_for(task, WAIT_S) is None
    assert len(kit.outbox.of("tick")) == 1 and kit.director.ticks == 1


async def test_aclose_stops_run_and_closes_the_client_and_the_recording(make: Callable[..., Kit]) -> None:
    kit = make()
    task = kit.start()
    await kit.say_words(8)
    await kit.advance(1.0)
    await asyncio.wait_for(kit.director.aclose(), WAIT_S)
    await kit.advance(1.0)
    assert await asyncio.wait_for(task, WAIT_S) is None
    assert kit.jev.closed == 1

    written = kit.recorder.lines
    assert written == 2 == len(kit.lines())
    await kit.say_words(8, start=10)
    await kit.director.on_key("goto", "price")
    assert kit.recorder.lines == written and len(kit.lines()) == written, "a closed recording takes no more lines"

    await asyncio.wait_for(kit.director.aclose(), WAIT_S)
    kit.director.stop()
    assert kit.jev.closed == 2 and kit.recorder.lines == written


async def test_aclose_without_run_is_safe(make: Callable[..., Kit]) -> None:
    kit = make()
    await asyncio.wait_for(kit.director.aclose(), WAIT_S)
    await asyncio.wait_for(kit.director.aclose(), WAIT_S)
    assert kit.jev.closed == 2


async def test_the_recording_is_closed_even_when_the_client_fails_to_close(make: Callable[..., Kit]) -> None:
    kit = make()
    await kit.say_words(8)

    async def broken() -> None:
        raise RuntimeError("the client did not close")

    original = kit.jev.aclose
    kit.jev.aclose = broken  # type: ignore[method-assign]
    try:
        try:
            await asyncio.wait_for(kit.director.aclose(), WAIT_S)
        except RuntimeError:
            pass
    finally:
        kit.jev.aclose = original  # type: ignore[method-assign]
    written = kit.recorder.lines
    await kit.say_words(8, start=10)
    assert kit.recorder.lines == written == 1


# ======================================================================== 11. a long session is bounded


def weight(value: Any, _seen: set[int] | None = None, _depth: int = 0) -> int:
    """How much a value holds: the characters of its texts plus the items of every container inside it."""
    seen = _seen if _seen is not None else set()
    if isinstance(value, (str, bytes)):
        return len(value)
    if value is None or isinstance(value, (bool, int, float)):
        return 1
    if id(value) in seen or _depth > 8:
        return 0
    seen.add(id(value))
    if isinstance(value, (dict, OrderedDict)):
        return sum(weight(k, seen, _depth + 1) + weight(v, seen, _depth + 1) for k, v in value.items())
    if isinstance(value, (list, tuple, set, frozenset, deque)):
        return sum(weight(item, seen, _depth + 1) for item in value)
    inner = getattr(value, "__dict__", None)
    if isinstance(inner, dict) and type(value).__module__.startswith("director"):
        return sum(weight(item, seen, _depth + 1) for item in inner.values())
    slots = getattr(type(value), "__slots__", ())
    if slots and type(value).__module__.startswith("director"):
        return sum(weight(getattr(value, name, None), seen, _depth + 1) for name in slots)
    return 1


def footprint(kit: Kit) -> dict[str, int]:
    """The weight of everything the Director, its Rules and its Window hold, by attribute.

    The deck and the settings never change, and the client, the clock, the recorder and `send`
    belong to the test, so they are left out.
    """
    director = kit.director
    parts = {
        "director": (director, {"deck", "settings", "jev", "clock", "recorder", "send", "window", "rules"}),
        "rules": (director.rules, {"deck", "settings"}),
        "window": (director.window, {"settings"}),
    }
    sizes: dict[str, int] = {}
    for name, (owner, skipped) in parts.items():
        for attribute, value in vars(owner).items():
            if attribute not in skipped:
                sizes[f"{name}.{attribute}"] = weight(value)
    return sizes


async def test_a_long_session_stays_bounded() -> None:
    kit = Kit(None, settings=fast_settings(compose={"offer_ttl_s": 20.0}))
    replies = [
        STILL, started("types"), QUIET, Fail("timeout"), started("limits"), handoff("end"), STILL,
        Reply(still=0.9, covered={"price.per_million": 1.0, "price.output_free": 1.0, "types.three": 1.0, "end.ask": 1.0}),
        started("price"), Boom(), RandomReply(7), about("b-price", "b-speed"), about("b-maths", "b-count", "b-step"),
    ]
    samples: dict[int, dict[str, int]] = {}
    total = 2000
    try:
        for i in range(total):
            kit.clock.set(kit.clock.now() + 0.7)
            if i % 97 == 0:
                await kit.director.on_key("goto", SLIDE_IDS[(i // 97) % len(SLIDE_IDS)])
            if i % 131 == 0:
                await kit.director.on_key("goto", f"no-such-slide-{i}")
            if i % 150 == 0:
                await kit.director.set_mode("qa" if kit.director.rules.mode == "talk" else "talk")
            if i % 41 == 0:
                await kit.director.accept_composed()
            if i % 59 == 0:
                await kit.director.dismiss_composed()
            if i % 211 == 0:
                await kit.director.set_paused(True)
                await kit.director.set_paused(False)
            text = f"sentence {i} says unique-{i} " + words(7, start=i % 20)
            await kit.director.on_transcript(text[: len(text) // 2], False, i, "typed")
            await kit.director.on_transcript(text, True, i, "typed")
            kit.jev.script(replies[i % len(replies)])
            record = await kit.tick()
            assert record is not None and record.n == i + 1
            kit.outbox.clear()
            if (i + 1) % 250 == 0:
                samples[i + 1] = footprint(kit)
                # Every message a new page would get stays small as well.
                assert sum(len(protocol.encode(message)) for message in kit.director.hello_messages()) < 60_000
    finally:
        await kit.finish()

    assert kit.director.ticks + kit.director.failed == total == len(kit.jev.calls)
    early = [samples[n] for n in (250, 500, 750, 1000)]
    late = [samples[n] for n in (1250, 1500, 1750, 2000)]
    grew = {
        name: (max(sample[name] for sample in early), max(sample[name] for sample in late))
        for name in late[0]
        if max(sample[name] for sample in late) > 1.5 * max(sample.get(name, 0) for sample in early) + 64
    }
    assert grew == {}, f"these grew between tick 1000 and tick 2000 (before, after): {grew}"

    window = kit.settings.window
    assert len(kit.director.window.on_this_slide().split()) <= window.on_this_slide_max_words
    assert len(kit.director.rules.covered) <= sum(len(slide.points) for slide in kit.deck.slides)
    assert set(kit.director.rules.streaks()) <= set(SLIDE_IDS)
    state = kit.jev.calls[-1].state
    assert len(state["just_said"].split()) <= window.just_said_max_words
    assert all(
        len(call.state.get("on_this_slide", "").split()) <= window.on_this_slide_max_words for call in kit.jev.calls
    )
    assert any("on_this_slide" in call.state for call in kit.jev.calls), "the session never asked about coverage"
    assert all(len(call.questions) <= 20 for call in kit.jev.calls[-200:])


# ================================================================================ 12. random sequences


PHRASES = (
    "",
    "one two three",
    words(8),
    words(12, start=10),
    "jeff said the price is four cents per million tokens",
    "café 中文 \U0001f600 \ud83d and six more words to judge here",
    " ".join(["again"] * 80),
)

BEHAVIOURS = st.one_of(
    st.sampled_from(
        [
            STILL,
            QUIET,
            *(started(slide) for slide in SLIDE_IDS),
            *(handoff(slide) for slide in SLIDE_IDS),
            about("b-price", "b-speed"),
            about("b-price", "b-speed", "b-limit", layout="numbers", headline="h-numbers"),
            about("b-maths", "b-count", "b-step", "b-price", "b-speed", layout="rows", headline="h-careful"),
            Reply(still=0.9, covered={"price.per_million": 1.0, "price.output_free": 1.0}),
            *(Fail(kind) for kind in JEV_ERROR_KINDS),
            Fail("rate_limit", backoff_s=2.0),
            Boom(),
        ]
    ),
    st.builds(RandomReply, st.integers(0, 10_000)),
)

OPERATIONS = st.one_of(
    st.tuples(st.just("say"), st.sampled_from(PHRASES), st.booleans(), st.integers(0, 3)),
    st.tuples(st.just("key"), st.sampled_from(protocol.KEY_ACTIONS), st.sampled_from([*SLIDE_IDS, "nope", "composed"])),
    st.tuples(st.just("pause"), st.booleans()),
    st.tuples(st.just("mode"), st.sampled_from(["talk", "qa"])),
    st.tuples(st.just("accept")),
    st.tuples(st.just("dismiss")),
    st.tuples(st.just("advance"), st.sampled_from([0.0, 0.1, 0.4, 0.5, 1.0, 3.0, 8.0])),
    st.tuples(st.just("answer"), BEHAVIOURS),
    st.tuples(st.just("tick")),
    st.tuples(st.just("hold")),
    st.tuples(st.just("release")),
)


def check_invariants(kit: Kit) -> None:
    """What must be true of a director at every moment the test can look at it."""
    rules = kit.director.rules
    assert rules.on_screen in SLIDE_IDS or rules.on_screen == COMPOSED, f"{rules.on_screen!r} is not in the deck"
    if rules.on_screen == COMPOSED:
        assert rules.mode == "qa", "a composed slide is on screen outside Q&A mode"
        assert rules.showing is not None
    if rules.mode == "talk":
        assert rules.offer is None, "a composed slide is waiting outside Q&A mode"
    assert rules.return_to in SLIDE_IDS
    shows = kit.outbox.of("show")
    if shows:
        assert shows[-1]["slide"] == rules.on_screen, "the page was last told to show another slide"
    else:
        assert rules.on_screen == SLIDE_IDS[0]
    announced = kit.outbox.of("composed")
    waiting = bool(announced) and announced[-1]["offer"] is not None
    assert waiting == (rules.offer is not None), "the page and the director disagree about the tray slot"
    statuses = kit.outbox.of("status")
    if statuses:
        assert (statuses[-1]["mode"], statuses[-1]["paused"]) == (rules.mode, rules.paused)
        assert (statuses[-1]["state"] == "manual") == kit.director.manual
    else:
        assert (rules.mode, rules.paused, kit.director.manual) == ("talk", False, False)


async def play(operations: list[tuple[Any, ...]], *, under_run: bool) -> None:
    """Apply a sequence of operations to a fresh director, checking the invariants after each one."""
    kit = Kit(
        None,
        settings=fast_settings(timers={"manual_hold_s": 0.5}, compose={"offer_ttl_s": 4.0}, tick={"errors_before_manual": 2}),
    )
    direct: list[asyncio.Task[Any]] = []
    try:
        if under_run:
            kit.start()
        for operation in operations:
            name, arguments = operation[0], operation[1:]
            if name == "say":
                text, final, utterance = arguments
                await kit.director.on_transcript(text, final, utterance, "typed")
            elif name == "key":
                await kit.director.handle(protocol.Key(*arguments))
            elif name == "pause":
                await kit.director.handle(protocol.SetPaused(*arguments))
            elif name == "mode":
                await kit.director.handle(protocol.SetMode(*arguments))
            elif name == "accept":
                await kit.director.handle(protocol.AcceptComposed())
            elif name == "dismiss":
                await kit.director.handle(protocol.DismissComposed())
            elif name == "advance":
                await kit.clock.advance(arguments[0])
            elif name == "answer":
                kit.jev.script(arguments[0])
            elif name == "hold":
                kit.jev.hold()
            elif name == "release":
                kit.jev.release()
                await kit.clock.settle()
            elif name == "tick" and not under_run:
                # run() never starts a request while one is in progress, and neither does this test.
                if not direct or direct[-1].done():
                    direct.append(kit.begin_tick())
                    if not kit.jev.holding:
                        await asyncio.wait_for(direct[-1], WAIT_S)
            await kit.clock.settle()
            check_invariants(kit)

        kit.jev.release()
        if under_run:
            kit.director.stop()
            for _ in range(100):
                if kit._task is not None and kit._task.done():
                    break
                await kit.clock.advance(0.5)
            assert kit._task is not None and kit._task.done(), "run() did not return after stop()"
            assert kit._task.exception() is None
        else:
            await asyncio.wait_for(asyncio.gather(*direct), WAIT_S)
        check_invariants(kit)

        director = kit.director
        assert kit.jev.in_flight == 0 and kit.jev.most_in_flight <= 1
        assert director.ticks + director.failed == len(kit.jev.calls) == len(kit.outbox.of("tick"))
        hello = director.hello_messages()
        assert [message["type"] for message in hello][:4] == ["hello", "show", "composed", "status"]
        assert hello[0]["on_screen"] == hello[1]["slide"] == director.rules.on_screen
        shows = kit.outbox.of("show")
        assert (shows[-1]["slide"] if shows else SLIDE_IDS[0]) == director.rules.on_screen
        for message in hello:
            protocol.encode(message).encode("utf-8")
    finally:
        await kit.finish()


@pytest.fixture
def quiet_logs() -> Any:
    """The director logs every scripted failure with a traceback. Thousands of them only slow the test."""
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


@hypothesis_settings(max_examples=120, deadline=None, suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture])
@given(operations=st.lists(OPERATIONS, max_size=60))
def test_random_sequences_with_direct_ticks_keep_the_director_consistent(
    quiet_logs: Any, operations: list[tuple[Any, ...]]
) -> None:
    asyncio.run(play(operations, under_run=False))


@hypothesis_settings(max_examples=120, deadline=None, suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture])
@given(operations=st.lists(OPERATIONS, max_size=60))
def test_random_sequences_under_run_keep_the_director_consistent(
    quiet_logs: Any, operations: list[tuple[Any, ...]]
) -> None:
    asyncio.run(play(operations, under_run=True))


# ------------------------------------------------------------------- stop ends run, whenever it comes


async def test_stop_before_run_starts_makes_run_return_at_once(make: Callable[..., Kit]) -> None:
    """A stop that comes before `run` has taken its first step is not lost: run() returns without asking."""
    kit = make()
    await kit.say_words(8)
    kit.director.stop()
    await asyncio.wait_for(kit.director.run(), WAIT_S)
    assert kit.jev.calls == []


async def test_stop_wakes_run_from_the_wait_for_the_tick_floor(make: Callable[..., Kit]) -> None:
    """With a long floor, run() sleeps between requests. A stop must end that sleep, not wait for the clock."""
    kit = make(settings=make_settings(tick={"floor_s": 30.0}))
    task = kit.start()
    await kit.say_words(8)
    await kit.advance(0.5)
    assert len(kit.jev.calls) == 1
    await kit.say_words(8, start=8)  # something new, so run() now waits for the floor
    await kit.clock.settle()
    kit.director.stop()
    # The clock does not move: only the stop can wake run().
    await asyncio.wait_for(asyncio.shield(task), WAIT_S)
    assert task.exception() is None and len(kit.jev.calls) == 1


async def test_stop_during_a_request_ends_run_after_that_tick(make: Callable[..., Kit]) -> None:
    kit = make()
    kit.jev.hold()
    task = kit.start()
    await kit.say_words(8)
    await kit.advance(0.5)
    await kit.jev.wait_for_request()
    kit.director.stop()
    await kit.clock.settle()
    assert not task.done(), "run() returned while its request was still out"
    await kit.say_words(8, start=8)
    kit.jev.release()
    await asyncio.wait_for(asyncio.shield(task), WAIT_S)
    assert task.exception() is None
    assert len(kit.jev.calls) == 1, "run() asked again after stop()"
    assert len(kit.outbox.of("tick")) == 1, "the tick in progress was not finished and reported"


async def test_a_long_unknown_slide_id_is_not_logged_in_full(
    make: Callable[..., Kit], caplog: pytest.LogCaptureFixture
) -> None:
    """A key from a page with another deck is logged, but a page must not be able to fill the log."""
    kit = make()
    with caplog.at_level(logging.WARNING, logger="director"):
        await kit.director.on_key("goto", "x" * 50_000)
    assert kit.outbox.last("show")["slide"] == SLIDE_IDS[0]
    assert caplog.records and all(len(record.getMessage()) < 300 for record in caplog.records)


async def test_run_waits_instead_of_spinning_while_a_direct_tick_is_in_progress(make: Callable[..., Kit]) -> None:
    """run() must not loop without pause while another caller's tick holds the one request slot."""
    kit = make()
    kit.jev.hold()
    await kit.say_words(8)
    direct = kit.begin_tick()
    await kit.jev.wait_for_request()
    await kit.say_words(4, start=10)
    # Checked before run() starts: a run() that spun would starve the event loop, and the test would hang.
    asks = kit.director._should_ask(kit.clock.now())  # noqa: SLF001
    assert not asks, "run() would try to tick while a tick is in progress"
    task = kit.start()
    await asyncio.wait_for(asyncio.sleep(0.05), WAIT_S)
    assert kit.jev.most_in_flight == 1 and not task.done()
    kit.jev.release()
    assert await asyncio.wait_for(direct, WAIT_S) is not None
    await kit.advance(1.0)
    assert len(kit.jev.calls) == 2, "run() did not ask about the new words after the direct tick ended"


# ====================================================== the settled tick after a question in Q&A mode


async def test_qa_asks_once_more_about_a_finished_question_and_jumps_on_that_answer(make: Callable[..., Kit]) -> None:
    kit = make()
    await goto(kit, "price")
    await kit.director.set_mode("qa")
    await kit.clock.advance(30)
    await kit.say_words(8)
    kit.jev.script(started("limits"))
    first = await kit.tick()
    assert first is not None and not first.settled and first.decision.rule == "stay"
    assert await kit.tick() is None  # the same words, too soon after them

    await kit.clock.advance(kit.settings.tick.qa_settle_s)
    kit.jev.script(started("limits"))
    settled = await kit.tick()
    assert settled is not None and settled.settled
    assert (settled.decision.action, settled.decision.target) == ("jump", "limits")
    assert kit.jev.calls[0].state["just_said"] == kit.jev.calls[1].state["just_said"]
    assert [line.get("settled") for line in kit.lines("tick")] == [False, True]


async def test_a_finished_question_is_settled_only_once(make: Callable[..., Kit]) -> None:
    kit = make()
    await kit.director.set_mode("qa")
    await kit.say_words(8)
    assert await kit.tick() is not None
    await kit.clock.advance(5)
    assert (await kit.tick()).settled  # type: ignore[union-attr]
    await kit.clock.advance(5)
    assert await kit.tick() is None
    assert len(kit.jev.calls) == 2


async def test_talk_mode_never_asks_again_about_the_same_words(make: Callable[..., Kit]) -> None:
    kit = make()
    await kit.say_words(8)
    assert await kit.tick() is not None
    await kit.clock.advance(5)
    assert await kit.tick() is None
    assert len(kit.jev.calls) == 1


async def test_qa_settle_s_zero_turns_the_settled_tick_off(make: Callable[..., Kit]) -> None:
    kit = make(settings=make_settings(tick={"qa_settle_s": 0.0}))
    await kit.director.set_mode("qa")
    await kit.say_words(8)
    assert await kit.tick() is not None
    await kit.clock.advance(5)
    assert await kit.tick() is None
