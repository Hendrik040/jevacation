"""Tests for the tick loop, `director.loop.Director`: when it asks Jev, what it asks, what it tells
the page, what it records, and how it behaves when the presenter or the network gets in the way.

Nothing here talks to Jev. Every answer comes from `ScriptedJev` in `loop_kit.py`, time is a
`VirtualClock`, and the messages for the page are collected in a list. Ticks are driven in the two
ways the director offers: directly with `tick_once()`, and through `run()` as a background task
that moves when the virtual clock is advanced.
"""

from __future__ import annotations

import asyncio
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
    assert len(kit.jev.calls) == 1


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
    await kit.say(words(8), final=False)
    await kit.tick()
    assert kit.jev.calls[0].state["just_said"] == words(8)
    assert kit.jev.calls[0].state["on_this_slide"] == words(8)


async def test_talk_mode_asks_the_talk_questions_about_the_slide_on_screen(make: Callable[..., Kit]) -> None:
    kit = make()
    await goto(kit, "price")
    await kit.say_words(8)
    record = await kit.tick()

    asked = kit.jev.calls[0].questions
    assert asked == build_questions(deck=kit.deck, on_screen="price", mode="talk", covered=set(), tick=0)
    assert set(asked) == {
        keys.STILL_ON_TOPIC, keys.HANDING_OFF, keys.ONLY_PREVIEWING,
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
    assert message["questions"] == len(kit.jev.calls[0].questions) == 9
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
    assert call.state["on_this_slide"] == words(8, start=10)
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
