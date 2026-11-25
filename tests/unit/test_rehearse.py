"""Tests for `director.rehearse` on the small deck of `tests.helpers`, with a scripted fake client.

The fake answers by plain rules that the tests can work out by hand: a slide has "started" when
its cue word is among the last three words of `just_said`, and a block is "about" what was said
when its cue word is anywhere in it. Every other number is zero. With interims every 0.4 s at
150 words a minute, every word reaches the director the moment it has been spoken, so every lag
below is a count of words times 0.4 s.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path
from typing import Any, Callable, Mapping

import pytest

from director import keys
from director import rehearse as rh
from director.config import Settings
from director.recorder import Recorder, read_recording
from director.rehearse import (
    SIMULATED_LINE,
    RehearsalReport,
    ScriptError,
    check_script,
    cmd_rehearse,
    format_report,
    load_script,
    run_rehearsal,
    script_duration_s,
)
from director.types import Deck, JevError, JevResult
from tests.helpers import make_deck, make_settings

WORD_S = 0.4
"""One word at 150 words a minute."""

SLIDE_CUES = {"price": "price", "types": "types", "limits": "limits", "end": "end"}
BLOCK_CUES = {
    "b-price": "cost",
    "b-speed": "speed",
    "b-limit": "limit",
    "b-maths": "maths",
    "b-count": "counting",
    "b-step": "step",
}


def _words(text: str) -> list[str]:
    return [word.strip(".,?!;:'\"").lower() for word in text.split()]


class ScriptedJev:
    """A Jev stand-in whose answers follow from the words, so every result can be worked out by hand."""

    def __init__(
        self,
        *,
        simulated: bool = True,
        latency_ms: float = 0.0,
        tokens: int | None = None,
        fail: Callable[[int], BaseException | None] | None = None,
        model: str | Callable[[int], str] = "fake",
    ) -> None:
        self.simulated = simulated
        self.model = model
        """The model name on every result, or a function from the number of the request to that name."""
        self.latency_ms = latency_ms
        self.tokens = tokens
        self.fail = fail
        self.states: list[dict[str, Any]] = []
        self.sent_at: list[float] = []
        """The real (monotonic) time of every request."""
        self.asked = 0
        self.closed = False

    async def ask(self, state: Mapping[str, Any], questions: Mapping[str, Any], *, timeout: float) -> JevResult:
        self.asked += 1
        self.sent_at.append(time.monotonic())
        self.states.append(dict(state))
        if self.fail is not None:
            error = self.fail(self.asked)
            if error is not None:
                raise error
        words = _words(state["just_said"])
        recent, heard = set(words[-3:]), set(words)
        answers: dict[str, Any] = {}
        for key in questions:
            kind, subject = keys.parse_key(key)
            if kind in (keys.STILL_ON_TOPIC, keys.HANDING_OFF, keys.ONLY_PREVIEWING):
                answers[key] = {"type": "noul", "noul": 0.0}
            elif kind == "started":
                answers[key] = {"type": "noul", "noul": 0.95 if SLIDE_CUES.get(subject) in recent else 0.0}
            elif kind == "about":
                answers[key] = {"type": "noul", "noul": 0.95 if BLOCK_CUES.get(subject) in heard else 0.0}
        return JevResult(
            answers=answers,
            latency_ms=self.latency_ms,
            input_tokens=self.tokens,
            model=self.model if isinstance(self.model, str) else self.model(self.asked),
            simulated=self.simulated,
        )

    async def aclose(self) -> None:
        self.closed = True


def quick(**more: Mapping[str, Any]) -> Settings:
    """Settings where one tick is enough and nothing waits, so that a lag is the time to the cue word."""
    sections: dict[str, dict[str, Any]] = {
        "timers": {"min_on_screen_s": 0.0, "cooldown_s": 0.0},
        "thresholds": {"next_ticks": 1, "other_ticks": 1, "block_ticks": 1},
    }
    for name, values in more.items():
        sections.setdefault(name, {}).update(values)
    return make_settings(**sections)


INTRO = {"slide": "intro", "say": ["Hello everyone and welcome to this short talk."]}  # 8 words
PRICE = {
    "slide": "price",
    "say": ["So let us look at the price first.", "It is quoted per million input tokens today."],  # 8 and 8 words
}
TYPES = {"slide": "types", "say": ["Next come the types of answer.", "There are three of them in all."]}
LIMITS = {"slide": "limits", "say": ["Now the limits of the model.", "It is bad at counting and dates."]}
END = {"slide": "end", "say": ["That is the end of my talk.", "Thank you all."]}


def script_of(*parts: Mapping[str, Any], qa: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return check_script({"wpm": 150, "parts": [dict(part) for part in parts], "qa": qa or []}, make_deck())


async def rehearse(
    script: Mapping[str, Any],
    settings: Settings | None = None,
    jev: ScriptedJev | None = None,
    **options: Any,
) -> RehearsalReport:
    options.setdefault("interim_every_s", WORD_S)
    options.setdefault("wall_floor_s", 0.0)  # a stand-in for a live client need not wait in real time
    return await asyncio.wait_for(
        run_rehearsal(make_deck(), settings or quick(), jev or ScriptedJev(), script, **options), timeout=60
    )


def by_slide(report: RehearsalReport) -> dict[str, rh.PartResult]:
    return {part.slide: part for part in report.parts}


# ------------------------------------------------------------------------- following


async def test_a_clean_run_follows_every_transition_with_the_lags_worked_out_by_hand() -> None:
    report = await rehearse(script_of(INTRO, PRICE, TYPES, LIMITS, END))
    parts = by_slide(report)
    # Each part starts where the one before ended: its words at 0.4 s, then 1 s of pause.
    assert [part.started_at for part in report.parts] == pytest.approx([0.0, 4.2, 11.6, 17.8, 24.0])
    assert parts["intro"].cause == "start"
    assert parts["intro"].lag_s == pytest.approx(0.0)
    # The cue word is word 7 of "price", word 4 of "types", word 3 of "limits", word 4 of "end".
    assert parts["price"].lag_s == pytest.approx(7 * WORD_S)
    assert parts["types"].lag_s == pytest.approx(4 * WORD_S)
    assert parts["limits"].lag_s == pytest.approx(3 * WORD_S)
    assert parts["end"].lag_s == pytest.approx(4 * WORD_S)
    for slide in ("price", "types", "limits", "end"):
        assert parts[slide].cause == "rule:next_started"
        assert parts[slide].shown_at == pytest.approx(parts[slide].started_at + parts[slide].lag_s)
        assert parts[slide].wrong_s == 0.0
        assert parts[slide].ticks > 0
    assert report.followed == 4 and report.transitions == 4
    assert report.missed == () and report.wrong_changes == ()
    assert report.median_lag_s == pytest.approx(1.6)
    assert report.worst_lag_s == pytest.approx(2.8)
    assert report.duration_s == pytest.approx(29.0)
    assert report.passed
    assert [shown.slide for shown in report.shows] == ["intro", "price", "types", "limits", "end"]
    assert report.failed == 0 and report.failures == () and report.stopped == ""
    assert report.simulated is True and report.model == "simulated"
    assert report.input_tokens is None and report.cost_usd is None
    assert report.ticks == sum(part.ticks for part in report.parts)


async def test_the_pace_is_n_words_in_n_over_2_5_seconds_and_follows_wpm() -> None:
    script = script_of(INTRO, PRICE, TYPES, LIMITS, END)
    words = sum(len(sentence.split()) for part in script["parts"] for sentence in part["say"])
    assert words == 8 + 16 + 13 + 13 + 10
    report = await rehearse(script)
    assert report.duration_s == pytest.approx(words / 2.5 + 5 * 1.0)
    assert script_duration_s(script) == pytest.approx(report.duration_s)
    slower = await rehearse(script, wpm=75)
    assert slower.duration_s == pytest.approx(words / 1.25 + 5 * 1.0)
    assert slower.wpm == 75
    assert script_duration_s(script, wpm=75) == pytest.approx(slower.duration_s)


async def test_interims_carry_the_words_spoken_in_full_and_each_sentence_ends_with_a_final(tmp_path: Path) -> None:
    path = tmp_path / "run.jsonl"
    recorder = Recorder(path)
    try:
        await rehearse(script_of(INTRO, PRICE), recorder=recorder, interim_every_s=0.3)
    finally:
        recorder.close()
    lines = read_recording(path)
    assert lines[0]["kind"] == "meta" and lines[0]["jev"] == "simulated"
    events = [line for line in lines if line["kind"] == "transcript"]
    assert {event["source"] for event in events} == {"replay"}
    finals = [event for event in events if event["final"]]
    assert [event["text"] for event in finals] == INTRO["say"] + PRICE["say"]
    assert [event["utterance"] for event in finals] == [1, 2, 3]
    # The intro ends after 8 words, the first price sentence 1 s of pause and 8 words later.
    assert [event["t"] for event in finals] == pytest.approx([3.2, 4.2 + 3.2, 4.2 + 6.4])
    first = [event for event in events if event["utterance"] == 1 and not event["final"]]
    # Every 0.3 s an interim with the words finished by then; one that would add no word is left out.
    expected = [(0.6, 1), (0.9, 2), (1.2, 3), (1.8, 4), (2.1, 5), (2.4, 6), (3.0, 7)]
    assert [(event["t"], len(event["text"].split())) for event in first] == [
        (pytest.approx(t), n) for t, n in expected
    ]
    words = INTRO["say"][0].split()
    assert all(event["text"] == " ".join(words[: len(event["text"].split())]) for event in first)


async def test_finals_only_when_interims_are_off(tmp_path: Path) -> None:
    path = tmp_path / "run.jsonl"
    recorder = Recorder(path)
    try:
        report = await rehearse(script_of(INTRO, PRICE), recorder=recorder, interim_every_s=0)
    finally:
        recorder.close()
    events = [line for line in read_recording(path) if line["kind"] == "transcript"]
    assert events and all(event["final"] for event in events)
    # The cue "price" is in the first price sentence, which arrives whole after its 8 words.
    assert by_slide(report)["price"].lag_s == pytest.approx(8 * WORD_S)


# ----------------------------------------------------------------------------- latency

LATENCY_INTRO = {"slide": "intro", "say": ["Hello everyone and welcome to this short talk."], "pause_s": 3.0}
LATENCY_PRICE = {"slide": "price", "say": ["Price is the first thing we look at today."]}  # the cue is word 1


@pytest.mark.parametrize("latency", [0.0, 0.5, 1.5])
async def test_a_request_takes_its_latency_on_the_virtual_clock(latency: float) -> None:
    report = await rehearse(script_of(LATENCY_INTRO, LATENCY_PRICE), latency_s=latency)
    price = by_slide(report)["price"]
    # The first word arrives 0.4 s into the part; the answer about it arrives `latency` later.
    assert price.lag_s == pytest.approx(WORD_S + latency)
    assert price.cause == "rule:next_started"


async def test_words_spoken_while_jev_answers_arrive_on_time_but_wait_for_the_next_request(tmp_path: Path) -> None:
    jev = ScriptedJev()
    path = tmp_path / "run.jsonl"
    recorder = Recorder(path)
    try:
        await rehearse(script_of(LATENCY_INTRO, LATENCY_PRICE), jev=jev, latency_s=1.5, recorder=recorder)
    finally:
        recorder.close()
    lines = read_recording(path)
    # The request about "Price" goes out at 6.6 s and is answered at 8.1 s. The words "is", "the"
    # and "first" are spoken at 7.0, 7.4 and 7.8 s: they reach the director at those times ...
    arrivals = {line["text"].split()[-1]: line["t"] for line in lines if line["kind"] == "transcript"}
    assert arrivals["is"] == pytest.approx(7.0)
    assert arrivals["the"] == pytest.approx(7.4)
    assert arrivals["first"] == pytest.approx(7.8)
    # ... but the request is not about them. The answer brings up price at 8.1 s, and the window
    # then keeps only the last 3 s of words, which are too few to ask about until "thing" and "we"
    # follow at 8.2 and 8.6 s. So the next request goes out at 8.6 s with all of them.
    said = [state["just_said"] for state in jev.states]
    asked_price = next(i for i, text in enumerate(said) if text.endswith("Price"))
    assert said[asked_price + 1] == "Price is the first thing we"
    ticks = [line for line in lines if line["kind"] == "tick"]
    assert ticks[asked_price]["t"] == pytest.approx(6.6 + 1.5)
    assert ticks[asked_price + 1]["t"] == pytest.approx(8.6 + 1.5)


async def test_the_latency_a_simulated_client_reports_is_used_when_none_is_given() -> None:
    report = await rehearse(script_of(LATENCY_INTRO, LATENCY_PRICE), jev=ScriptedJev(latency_ms=500))
    assert by_slide(report)["price"].lag_s == pytest.approx(WORD_S + 0.5)


async def test_a_live_client_takes_at_least_its_reported_latency_and_its_tokens_are_counted() -> None:
    jev = ScriptedJev(simulated=False, latency_ms=1500, tokens=1000)
    report = await rehearse(script_of(LATENCY_INTRO, LATENCY_PRICE), jev=jev)
    lag = by_slide(report)["price"].lag_s
    assert lag is not None
    # A live client takes the longer of the reported and the measured time, never more than the timeout.
    assert WORD_S + 1.5 - 1e-9 <= lag <= WORD_S + 2.0
    assert report.simulated is False and report.model == Settings().jev.model
    assert report.input_tokens == 1000 * report.ticks
    price = Settings().jev.price_per_million_input_tokens_usd
    assert report.cost_usd == pytest.approx(report.input_tokens * price / 1e6)
    assert not format_report(report).startswith(SIMULATED_LINE)


async def test_a_live_client_is_paced_in_real_time_and_waits_out_a_back_off() -> None:
    def busy(n: int) -> BaseException | None:
        return JevError("TypeSafe is busy.", kind="rate_limit", backoff_s=0.3) if n == 5 else None

    jev = ScriptedJev(simulated=False, fail=busy)
    settings = quick(tick={"floor_s": 0.05})
    # wall_floor_s left at None: a live client gets the floor of the settings in real time as well.
    await rehearse(script_of(INTRO, PRICE), settings, jev, wall_floor_s=None)
    gaps = [later - earlier for earlier, later in zip(jev.sent_at, jev.sent_at[1:])]
    assert len(gaps) > 10
    # Only lower bounds: a slow machine makes the gaps longer, never shorter.
    assert min(gaps) >= 0.05 - 0.005
    assert gaps[4] >= 0.3 - 0.005  # after the rate limit on request 5


async def test_a_latency_above_the_timeout_makes_every_request_time_out() -> None:
    jev = ScriptedJev()
    report = await rehearse(script_of(LATENCY_INTRO, LATENCY_PRICE), jev=jev, latency_s=2.5)
    assert jev.asked == 0  # nothing is sent whose answer would be thrown away
    assert report.ticks == 0 and report.failed > 0
    assert report.failures == (("timeout", report.failed),)
    assert by_slide(report)["price"].cause == "key"
    assert report.missed == ("price",)
    text = format_report(report)
    assert "Failed requests by reason: no answer in time" in text


async def test_a_reported_latency_above_the_timeout_counts_as_a_timeout() -> None:
    report = await rehearse(script_of(LATENCY_INTRO, LATENCY_PRICE), jev=ScriptedJev(latency_ms=2500))
    assert report.ticks == 0 and report.failed > 0
    assert report.missed == ("price",)


async def test_the_same_run_twice_gives_the_same_report() -> None:
    script = script_of(INTRO, PRICE, TYPES, LIMITS, END, qa=[{"ask": "What about the speed and the limit?"}])
    first = await rehearse(script, jev=ScriptedJev(latency_ms=300), qa=True)
    second = await rehearse(script, jev=ScriptedJev(latency_ms=300), qa=True)
    assert first == second
    assert format_report(first) == format_report(second)


# ----------------------------------------------------------------- missed and wrong changes

SILENT_TYPES = {"slide": "types", "say": ["Next come a few kinds of answer.", "There are three of them in all."]}
LONG_LIMITS = {
    "slide": "limits",
    "say": [
        "The limits come now.",  # the cue at word 2, while the deck is still on price
        "We will take some time on this one because it matters a great deal to everyone here.",
        "There are many cases where the model is weak and you should know them well before you start.",
        "Those were the limits.",  # the cue again at word 43, after the hold of the key press
    ],
}


async def test_a_missed_slide_gets_the_key_and_no_rule_moves_during_the_hold() -> None:
    settings = quick(thresholds={"other_ticks": 50})  # no jumps: only the next slide can come up
    report = await rehearse(script_of(INTRO, PRICE, SILENT_TYPES, LONG_LIMITS, END), settings)
    parts = by_slide(report)
    assert parts["types"].cause == "key"
    assert parts["types"].shown_at is None and parts["types"].lag_s is None
    assert report.missed == ("types",)
    keyed = [shown for shown in report.shows if shown.cause == "key"]
    # types starts at 11.6 s and ends with its pause at 18.2 s; the key comes 6 s of grace later.
    assert [(shown.slide, shown.t) for shown in keyed] == [("types", pytest.approx(24.2))]
    pressed = keyed[0].t
    hold_end = pressed + settings.timers.manual_hold_s
    assert [shown for shown in report.shows if pressed <= shown.t < hold_end] == keyed
    # limits comes up by rule on its second cue, word 43 of the part, after the hold.
    assert parts["limits"].cause == "rule:next_started"
    assert parts["limits"].lag_s == pytest.approx(43 * WORD_S)
    assert report.followed == 3 and report.transitions == 4
    assert not report.passed
    text = format_report(report)
    assert "Missed, so the key was pressed: types." in text


JUMPY_PRICE = {
    "slide": "price",
    "say": ["So let us look at the price first.", "Then we jump to limits for a moment here."],  # limits: word 13
}


async def test_a_change_to_a_slide_that_is_neither_spoken_nor_next_is_a_wrong_change() -> None:
    report = await rehearse(script_of(INTRO, JUMPY_PRICE, TYPES, LIMITS, END))
    parts = by_slide(report)
    assert len(report.wrong_changes) == 1
    change = report.wrong_changes[0]
    assert (change.from_slide, change.to_slide, change.rule, change.speaking) == (
        "price",
        "limits",
        "other_started",
        "price",
    )
    assert change.t == pytest.approx(4.2 + 13 * WORD_S)
    assert change.said.endswith("Then we jump to limits")
    # price ends at 12.0 s: 17 words and a pause. limits was up for the rest of it.
    assert parts["price"].wrong_s == pytest.approx(12.0 - 9.4)
    # The deck never turns back to types, which therefore counts as skipped, and limits as early.
    assert parts["types"].cause == "skipped" and parts["types"].wrong_s == pytest.approx(5.2 + 1.0)
    assert parts["limits"].lag_s == pytest.approx(9.4 - 18.2)
    assert parts["limits"].cause == "rule:other_started"
    assert report.missed == ("types",)
    assert not report.passed
    text = format_report(report)
    assert 'from "price" to "limits" by rule other_started, while "price" was being spoken' in text
    assert "Never shown, because the deck had already moved past: types." in text


async def test_a_late_change_to_the_previous_part_inside_its_grace_is_not_a_wrong_change() -> None:
    # The types cue comes only after the part has ended: the deck catches up while limits is spoken.
    late_types = {"slide": "types", "say": ["Next come a few kinds of answer.", "There are three of them in all."]}
    catch_up = {"slide": "limits", "say": ["Those were the types.", "Now the limits of the model."]}
    report = await rehearse(script_of(INTRO, PRICE, late_types, catch_up, END), quick(thresholds={"other_ticks": 50}))
    parts = by_slide(report)
    assert parts["types"].cause == "rule:next_started"
    assert parts["types"].started_at == pytest.approx(11.6)
    assert parts["types"].lag_s == pytest.approx(18.2 + 4 * WORD_S - 11.6)  # after its own part, inside the grace
    assert report.wrong_changes == ()
    assert parts["limits"].cause == "rule:next_started"


RECAP_LIMITS = {
    "slide": "limits",
    "say": ["Now the limits of the model.", "Remember the price we saw before?", "It is bad at counting and dates."],
}


async def test_a_recap_of_an_earlier_slide_does_not_turn_the_deck_back() -> None:
    report = await rehearse(script_of(INTRO, PRICE, TYPES, RECAP_LIMITS, END))
    assert [shown.slide for shown in report.shows] == ["intro", "price", "types", "limits", "end"]
    assert report.wrong_changes == () and report.passed
    assert by_slide(report)["limits"].wrong_s == 0.0


FAR_INTRO = {"slide": "intro", "say": ["Hello everyone, today we go from the start to the end."]}


async def test_an_opening_that_names_a_far_slide_does_not_jump_to_it() -> None:
    report = await rehearse(script_of(FAR_INTRO, PRICE, TYPES, LIMITS, END))
    assert [shown.slide for shown in report.shows] == ["intro", "price", "types", "limits", "end"]
    assert report.wrong_changes == () and report.passed
    # The same words with a reach of four slides do jump: the reach is what keeps the deck in place.
    far = await rehearse(script_of(FAR_INTRO, PRICE, TYPES, LIMITS, END), quick(thresholds={"other_reach": 4}))
    assert [(change.from_slide, change.to_slide) for change in far.wrong_changes] == [("intro", "end")]


# ------------------------------------------------------------------------------ Q&A

SPEED_LIMIT = {"ask": "How about the speed and the limit of one request?", "expect_blocks": ["b-speed", "b-limit"]}
SPEED_COUNT = {"ask": "And what about speed and counting, are those fine?", "expect_blocks": ["b-speed", "b-count"]}


async def test_the_qa_leg_reports_a_slide_a_composed_slide_and_nothing() -> None:
    qa = [
        {"ask": "Could you go back to the price slide for a moment please?", "expect_slide": "price"},
        SPEED_LIMIT,
        {"ask": "Is there coffee after this session and where is it?", "expect_slide": None, "expect_blocks": []},
        {"ask": "Could you show the types slide again for us now?", "expect_slide": "limits"},
    ]
    report = await rehearse(script_of(INTRO, PRICE, TYPES, LIMITS, END, qa=qa), qa=True)
    results = report.qa
    assert [result.ok for result in results] == [True, True, True, False]
    assert results[0].shown_slide == "price" and results[0].shown_rule == "other_started"
    assert results[1].offered_blocks == ("b-speed", "b-limit") and results[1].shown_slide is None
    assert results[2].shown_slide is None and results[2].offered_blocks == () and results[2].held_back == ()
    assert results[3].shown_slide == "types"
    assert all(result.ticks > 0 for result in results)
    # The talk itself is judged as before: the Q&A changes neither the parts nor the wrong changes.
    assert report.followed == 4 and report.wrong_changes == ()
    text = format_report(report)
    assert "Questions from the audience: 3 of 4 went as the script expects." in text
    assert 'expected slide "limits"; got slide "types" shown by rule other_started' in text
    assert "expected nothing; got nothing" in text


async def test_without_qa_there_are_no_question_results() -> None:
    report = await rehearse(script_of(INTRO, PRICE, qa=[SPEED_LIMIT]))
    assert report.qa == ()
    assert "Questions from the audience" not in format_report(report)


async def test_two_questions_in_a_row_with_overlapping_blocks_are_each_judged_on_their_own() -> None:
    # By default the silence before a question outlasts the quiet time of the rehearsal's own dismissal.
    report = await rehearse(script_of(INTRO, PRICE, qa=[SPEED_LIMIT, SPEED_COUNT]), qa=True)
    first, second = report.qa
    assert first.ok and first.offered_blocks == ("b-speed", "b-limit")
    assert second.ok and second.offered_blocks == ("b-speed", "b-count")
    assert second.held_back == ()


async def test_a_composed_slide_held_back_after_a_dismissal_is_reported_as_held_back() -> None:
    # Questions that come quickly: the second one asks for half of the blocks the rehearsal just dismissed.
    report = await rehearse(script_of(INTRO, PRICE, qa=[SPEED_LIMIT, SPEED_COUNT]), qa=True, qa_gap_s=13.0)
    first, second = report.qa
    assert first.ok and first.offered_blocks == ("b-speed", "b-limit")
    assert second.offered_blocks == () and second.shown_slide is None
    assert second.held_back == ("b-speed", "b-count")
    assert second.held_after_s is not None and 13.0 < second.held_after_s < report.dismiss_quiet_s
    assert not second.ok
    text = format_report(report)
    line = text[text.index(SPEED_COUNT["ask"]) :]
    assert "got no composed slide, because the rules held one back (blocks b-speed, b-count)" in line
    assert "dismiss_quiet_s" in line and "got nothing" not in line
    assert "1 question got no composed slide because the rehearsal had just dismissed one much like it, or let it run out" in text
    assert "or had let it run out, and such a slide stays out of the tray for 60 s (compose.dismiss_quiet_s)" in line


async def test_a_slide_that_ran_out_during_a_question_does_not_decide_the_next_question() -> None:
    """The rules keep a slide that ran out away like a dismissed one, and the rehearsal waits that quiet time out too."""
    settings = quick(compose={"offer_ttl_s": 0.5})
    report = await rehearse(script_of(INTRO, PRICE, qa=[SPEED_LIMIT, SPEED_COUNT]), settings, qa=True)
    first, second = report.qa
    assert first.ok and first.offered_blocks == ("b-speed", "b-limit")
    assert second.ok and second.offered_blocks == ("b-speed", "b-count"), format_report(report)
    assert second.held_back == ()


async def test_a_slide_that_ran_out_is_named_when_a_quick_next_question_is_held_back() -> None:
    settings = quick(compose={"offer_ttl_s": 0.5})
    report = await rehearse(script_of(INTRO, PRICE, qa=[SPEED_LIMIT, SPEED_COUNT]), settings, qa=True, qa_gap_s=13.0)
    first, second = report.qa
    assert first.ok and not second.ok
    assert second.held_back == ("b-speed", "b-count")
    # The quiet time is counted from the tick on which the first slide ran out, during the first question.
    assert second.held_after_s is not None and 13.0 < second.held_after_s < report.dismiss_quiet_s
    assert "or had let it run out" in format_report(report)


async def test_with_no_quiet_time_the_quick_second_question_gets_its_slide() -> None:
    settings = quick(compose={"dismiss_quiet_s": 0.0})
    report = await rehearse(script_of(INTRO, PRICE, qa=[SPEED_LIMIT, SPEED_COUNT]), settings, qa=True, qa_gap_s=13.0)
    assert [result.ok for result in report.qa] == [True, True]
    assert report.qa[1].offered_blocks == ("b-speed", "b-count") and report.qa[1].held_back == ()


async def test_a_held_back_slide_is_not_ok_for_a_question_that_expects_nothing() -> None:
    sneaky = {"ask": "Just one remark on speed and counting, that is all.", "expect_slide": None, "expect_blocks": []}
    report = await rehearse(script_of(INTRO, PRICE, qa=[SPEED_LIMIT, sneaky]), qa=True, qa_gap_s=13.0)
    assert report.qa[1].held_back == ("b-speed", "b-count")
    assert not report.qa[1].ok


# --------------------------------------------------------------------- failing requests


async def test_a_rate_limit_and_timeouts_in_the_middle_end_in_a_report() -> None:
    def fail(n: int) -> BaseException | None:
        if n in (10, 11):
            return JevError("TypeSafe is busy.", kind="rate_limit", backoff_s=2.0)
        if 15 <= n < 18:
            return JevError("Jev did not answer within 2 s.", kind="timeout")
        if n == 20:
            return RuntimeError("a client that breaks its promise")
        return None

    report = await rehearse(script_of(INTRO, PRICE, TYPES, LIMITS, END), jev=ScriptedJev(fail=fail))
    assert report.failed == 6
    assert dict(report.failures) == {"rate_limit": 2, "timeout": 3, "error": 1}
    assert report.stopped == ""
    assert len(report.parts) == 5
    text = format_report(report)
    assert "Requests:" in text and "6 failed" in text
    assert "rate limit 2" in text and "no answer in time 3" in text


async def test_a_refused_key_stops_the_run_with_a_plain_reason() -> None:
    def fail(n: int) -> BaseException | None:
        return JevError("TypeSafe did not accept the API key (HTTP 401).", kind="auth") if n >= 12 else None

    jev = ScriptedJev(fail=fail)
    report = await rehearse(script_of(INTRO, PRICE, TYPES, LIMITS, END), jev=jev)
    assert jev.asked == 12  # nothing more is sent after the refusal
    assert "TypeSafe refused the API key" in report.stopped and "HTTP 401" in report.stopped
    assert 0 < len(report.parts) < 5
    assert report.parts[-1].cause in ("stopped", "start") or report.parts[-1].cause.startswith("rule:")
    assert not report.passed
    text = format_report(report)
    assert "The rehearsal stopped early" in text and "Traceback" not in text


async def test_a_minute_without_answers_stops_the_run() -> None:
    def fail(n: int) -> BaseException | None:
        return JevError("The connection to TypeSafe failed.", kind="connection") if n > 5 else None

    jev = ScriptedJev(fail=fail)
    # At 50 words a minute this talk takes about two minutes, so the run stops well before its end.
    report = await rehearse(script_of(INTRO, PRICE, TYPES, LONG_LIMITS, END), jev=jev, latency_s=0.5, wpm=50)
    assert "Jev has not answered for 60 s" in report.stopped
    assert "The connection to TypeSafe failed." in report.stopped
    assert report.duration_s < 100.0
    failing_since = report.duration_s - 60.0
    assert jev.asked < 5 + 60.0 / 0.5 + 5 and failing_since > 0
    assert not report.passed
    assert "The rehearsal stopped early" in format_report(report)


# -------------------------------------------------------------------------- the report


async def test_the_report_says_simulated_on_its_first_line_only_for_simulated_answers() -> None:
    simulated = await rehearse(script_of(INTRO, PRICE, TYPES, LIMITS, END))
    text = format_report(simulated)
    assert text.splitlines()[0] == SIMULATED_LINE
    assert SIMULATED_LINE == (
        "SIMULATED answers (word matching), not Jev. This checks the plumbing and the rules, not Jev's judgment."
    )
    assert "Rehearsal: 5 parts, 29.0 s of talk at 150 words a minute. Model: simulated." in text
    assert "Followed by rule: 4 of 4 transitions." in text
    assert "No slide was missed." in text
    assert "Lag of the slides a rule reached: median +1.6 s, worst +2.8 s." in text
    assert "Input tokens: this client reported none" in text
    rows = [line for line in text.splitlines() if line.strip().startswith(("1 ", "2 ", "3 ", "4 ", "5 "))]
    assert len(rows) == 5
    assert "price" in rows[1] and "+2.8 s" in rows[1] and "rule:next_started" in rows[1]

    live = await rehearse(script_of(INTRO, PRICE), jev=ScriptedJev(simulated=False, tokens=500))
    live_text = format_report(live)
    assert SIMULATED_LINE not in live_text
    assert live_text.splitlines()[0].startswith("Rehearsal: 2 parts")
    assert "Input tokens:" in live_text and "about $" in live_text


async def test_the_report_names_the_model_that_answered_and_how_to_pin_it() -> None:
    """The settings ask for the alias `jev-latest`. The talk is only rehearsed if it later asks the same model."""
    asked = Settings().jev.model
    assert asked == "jev-latest"
    report = await rehearse(script_of(INTRO, PRICE), jev=ScriptedJev(simulated=False, model="jev-1.14.0"))
    assert (report.model, report.answered_by) == (asked, ("jev-1.14.0",))
    lines = format_report(report).splitlines()
    assert lines[0].endswith("at 150 words a minute. Model: jev-1.14.0, asked for as jev-latest.")
    assert lines[1] == (
        'To give the talk this same model, put model = "jev-1.14.0" under [jev] in settings.toml. '
        "jev-latest can point to a newer model by then."
    )


async def test_the_report_has_one_plain_model_line_when_the_model_asked_for_is_the_one_that_answered() -> None:
    pinned = quick(jev={"model": "jev-1.14.0"})
    report = await rehearse(script_of(INTRO, PRICE), settings=pinned, jev=ScriptedJev(simulated=False, model="jev-1.14.0"))
    assert (report.model, report.answered_by) == ("jev-1.14.0", ("jev-1.14.0",))
    text = format_report(report)
    assert text.splitlines()[0].endswith("Model: jev-1.14.0.")
    assert "asked for as" not in text and "settings.toml" not in text


async def test_the_report_says_when_the_model_changed_during_the_run() -> None:
    def name(request: int) -> str:
        return "jev-1.13.0" if request <= 2 else "jev-1.14.0"

    report = await rehearse(script_of(INTRO, PRICE), jev=ScriptedJev(simulated=False, model=name))
    assert report.ticks > 2 and report.answered_by == ("jev-1.13.0", "jev-1.14.0")
    lines = format_report(report).splitlines()
    assert lines[0].endswith(
        "Models: jev-1.13.0 and jev-1.14.0 answered, asked for as jev-latest. The model changed during this run."
    )
    assert lines[1] == (
        "So this report mixes answers of 2 models. To rehearse and to give the talk on one model, "
        'put its name under [jev] in settings.toml, for example model = "jev-1.14.0", and rehearse again.'
    )


async def test_the_report_does_not_make_up_a_model_when_no_answer_named_one_or_none_came() -> None:
    unnamed = await rehearse(script_of(INTRO, PRICE), jev=ScriptedJev(simulated=False, model=""))
    assert unnamed.ticks > 0 and unnamed.answered_by == ()
    text = format_report(unnamed)
    assert text.splitlines()[0].endswith("Model: jev-latest. No answer named the model that gave it.")
    assert "settings.toml" not in text

    def always(request: int) -> JevError:
        return JevError("Jev did not answer within 2.0 seconds.", kind="timeout")

    silent = await rehearse(script_of(INTRO, PRICE), jev=ScriptedJev(simulated=False, fail=always))
    assert silent.ticks == 0 and silent.answered_by == ()
    assert "Model: jev-latest. No request was answered, so it is not known which model that is." in format_report(silent)


async def test_simulated_answers_are_never_reported_as_a_model_that_answered() -> None:
    report = await rehearse(script_of(INTRO, PRICE), jev=ScriptedJev(simulated=True, model="jev-1.14.0"))
    assert report.simulated and report.model == "simulated" and report.answered_by == ()
    text = format_report(report)
    assert "Model: simulated." in text and "jev-1.14.0" not in text and "settings.toml" not in text


# ---------------------------------------------------------------------- the script file


def write(tmp_path: Path, data: Any, name: str = "rehearsal.json") -> Path:
    path = tmp_path / name
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def problems(tmp_path: Path, data: Any, deck: Deck | None = None) -> str:
    with pytest.raises(ScriptError) as caught:
        load_script(write(tmp_path, data), deck if deck is not None else make_deck())
    return str(caught.value)


def test_a_valid_script_loads_with_its_defaults_filled_in(tmp_path: Path) -> None:
    data = {"parts": [{"slide": "intro", "say": ["Hello there."]}], "qa": [{"ask": "Why?", "expect_slide": "price"}]}
    script = load_script(write(tmp_path, data), make_deck())
    assert script == {
        "wpm": 150.0,
        "parts": [{"slide": "intro", "say": ["Hello there."], "pause_s": 1.0}],
        "qa": [{"ask": "Why?", "expect_slide": "price", "expect_blocks": []}],
    }


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (
            {"parts": [{"slide": "nope", "say": ["Hi."]}]},
            'Part 1 (slide "nope") names the slide "nope", which is not in the deck.',
        ),
        ({"parts": [{"slide": "intro", "say": []}]}, 'Part 1 (slide "intro"): "say" is empty.'),
        ({"parts": [{"slide": "intro", "say": ["   "]}]}, 'Part 1 (slide "intro"): sentence 1 is empty.'),
        ({"parts": [{"slide": "intro", "say": "Hi."}]}, '"say" must be a list of spoken sentences, but it is text.'),
        (
            {"parts": [{"slide": "intro", "say": ["Hi."], "pause": 1}]},
            'Part 1 (slide "intro") has the unknown key "pause".',
        ),
        ({"parts": [{"slide": "intro", "say": ["Hi."], "pause_s": "1"}]}, '"pause_s" must be a number of seconds'),
        ({"parts": [{"slide": "intro", "say": ["Hi."], "pause_s": -1}]}, 'but it is -1.'),
        (
            {"parts": [{"slide": "intro", "say": [3]}]},
            'Part 1 (slide "intro"): sentence 1 must be text, but it is a number.',
        ),
        ({"parts": [{"say": ["Hi."]}]}, 'Part 1 has no "slide".'),
        ({"parts": [{"slide": "intro", "say": ["Hi."]}], "speed": 1}, 'The script has the unknown key "speed".'),
        ({"parts": []}, '"parts" is empty.'),
        ({"qa": []}, 'The script has no "parts".'),
        ({"wpm": 0, "parts": [{"slide": "intro", "say": ["Hi."]}]}, '"wpm" must be a number above 0'),
        ({"wpm": True, "parts": [{"slide": "intro", "say": ["Hi."]}]}, "but it is true."),
        ({"wpm": 10**400, "parts": [{"slide": "intro", "say": ["Hi."]}]}, '"wpm" must be a number above 0'),
        (
            {"parts": [{"slide": "intro", "say": ["Hi."]}, {"slide": "intro", "say": ["Again."]}]},
            'Part 2 (slide "intro") is on the same slide as the part before it.',
        ),
        (
            {"parts": [{"slide": "intro", "say": ["Hi."]}], "qa": [{"ask": "Why?", "expect_slide": "nope"}]},
            'Question 1 expects the slide "nope", which is not in the deck.',
        ),
        (
            {"parts": [{"slide": "intro", "say": ["Hi."]}], "qa": [{"ask": "Why?", "expect_slide": "intro"}]},
            'Question 1 expects the slide "intro", but that slide does not listen',
        ),
        (
            {"parts": [{"slide": "intro", "say": ["Hi."]}], "qa": [{"ask": "Why?", "expect_blocks": ["b-nope"]}]},
            'Question 1 expects the block "b-nope", which is not in the block library.',
        ),
        (
            {
                "parts": [{"slide": "intro", "say": ["Hi."]}],
                "qa": [{"ask": "Why?", "expect_blocks": ["b-step", "b-step"]}],
            },
            'Question 1 lists the block "b-step" twice.',
        ),
        (
            {"parts": [{"slide": "intro", "say": ["Hi."]}], "qa": [{"ask": "", "expect_slide": None}]},
            'Question 1: "ask" is empty.',
        ),
        (
            {"parts": [{"slide": "intro", "say": ["Hi."]}], "qa": [{"ask": "Why?", "answer": "x"}]},
            'Question 1 has the unknown key "answer".',
        ),
        ([1, 2], "The script must be a JSON object with the keys wpm, parts and qa, but it is a list."),
    ],
)
def test_script_problems_are_plain_and_name_the_part(tmp_path: Path, data: Any, expected: str) -> None:
    message = problems(tmp_path, data)
    assert expected in message
    assert "Traceback" not in message and "Errno" not in message


def test_every_problem_is_reported_at_once_one_per_line(tmp_path: Path) -> None:
    data = {"parts": [{"slide": "nope", "say": ["Hi."]}, {"slide": "price", "say": []}], "extra": 1}
    lines = problems(tmp_path, data).splitlines()
    assert lines[0].startswith(f"The rehearsal script {tmp_path / 'rehearsal.json'} has problems:")
    assert len(lines) == 4


def test_a_missing_file_bad_json_and_bad_text_are_plain(tmp_path: Path) -> None:
    with pytest.raises(ScriptError, match="does not exist"):
        load_script(tmp_path / "missing.json", make_deck())
    with pytest.raises(ScriptError, match=r"is not valid JSON\. Line 1, column 2: a key in double quotes is expected here\.$"):
        load_script(write(tmp_path, "{not json"), make_deck())
    # A comma after the last entry is named as that, at the comma, whatever the Python version reports.
    trailing = '{"parts": [\n  {"slide": "intro", "say": ["Hi."]},\n]}'
    with pytest.raises(ScriptError, match=r"is not valid JSON\. Line 2, column 37: there is a comma after the last item of a list\.$"):
        load_script(write(tmp_path, trailing), make_deck())
    bad = tmp_path / "latin.json"
    bad.write_bytes(b'{"parts": [{"slide": "intro", "say": ["caf\xe9"]}]}')
    with pytest.raises(ScriptError, match="is not UTF-8 text"):
        load_script(bad, make_deck())
    with pytest.raises(ScriptError, match="is a folder, not a file"):
        load_script(tmp_path, make_deck())


def test_without_a_deck_only_the_shape_is_checked(tmp_path: Path) -> None:
    script = load_script(write(tmp_path, {"parts": [{"slide": "anything", "say": ["Hi."]}]}))
    assert script["parts"][0]["slide"] == "anything"


async def test_run_rehearsal_refuses_bad_options() -> None:
    script = script_of(INTRO, PRICE)
    for options in ({"wpm": 0}, {"latency_s": -1.0}, {"grace_s": float("nan")}, {"qa_gap_s": -1.0}):
        with pytest.raises(ValueError):
            await rehearse(script, **options)
    with pytest.raises(ScriptError):
        await rehearse({"parts": [{"slide": "nope", "say": ["Hi."]}]})


# ---------------------------------------------------------------------------- the command


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A folder to run the command in, with no .env and no settings.toml, and the small deck as "the deck"."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    import director.deck

    monkeypatch.setattr(director.deck, "load_deck", lambda path: make_deck())
    data = {"wpm": 150, "parts": [INTRO, PRICE, TYPES, LIMITS, END], "qa": [SPEED_LIMIT]}
    write(tmp_path, data)
    write(tmp_path, {"parts": [INTRO, PRICE, SILENT_TYPES, LONG_LIMITS, END]}, "missing.json")
    return tmp_path


def args_for(workspace: Path, *extra: str) -> argparse.Namespace:
    from director.__main__ import build_parser

    script = str(workspace / "rehearsal.json")
    return build_parser().parse_args(["rehearse", "--deck", str(workspace), "--script", script, *extra])


def run_cmd(args: argparse.Namespace, **options: Any) -> int:
    """The command, without real-time pacing: the stand-in for the live client answers at once."""
    return cmd_rehearse(args, wall_floor_s=0.0, **options)


class Asked:
    """Stands in for `input`: remembers the prompt and gives a fixed reply."""

    def __init__(self, reply: str | BaseException) -> None:
        self.reply = reply
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply


def live_factory(made: list[ScriptedJev], **options: Any) -> Callable[..., ScriptedJev]:
    def make(deck: Deck, settings: Settings, *, simulate: bool = False) -> ScriptedJev:
        client = ScriptedJev(simulated=simulate, tokens=None if simulate else 800, **options)
        made.append(client)
        return client

    return make


def test_the_command_is_registered_with_its_options(workspace: Path) -> None:
    args = args_for(workspace, "--simulate", "--wpm", "120", "--qa", "--record", "r.jsonl", "--yes")
    assert args.run is cmd_rehearse
    assert (args.simulate, args.wpm, args.qa, args.record, args.yes) == (True, 120.0, True, "r.jsonl", True)


def test_a_simulated_run_asks_nothing_prints_the_report_and_exits_0(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    made: list[ScriptedJev] = []
    asked = Asked(AssertionError("a simulated run must not ask"))
    code = run_cmd(args_for(workspace, "--simulate", "--qa"), make=live_factory(made), ask=asked, interactive=True)
    out = capsys.readouterr().out
    assert code == 0
    assert out.splitlines()[0] == SIMULATED_LINE
    assert "Questions from the audience: 1 of 1" in out
    assert asked.prompts == [] and made[0].closed


def test_a_run_without_simulate_and_without_a_key_says_why_its_answers_are_simulated(
    workspace: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Someone who left out --simulate may expect Jev. The key was pasted into `.env` without its name."""
    mark = "-".join(["made", "up", "mark"] * 5)
    monkeypatch.setenv("TYPESAFE_API_KEY", "placeholder")
    monkeypatch.delenv("TYPESAFE_API_KEY")
    monkeypatch.chdir(workspace)
    (workspace / ".env").write_text(f"{mark}\n", encoding="utf-8")

    def make(deck: Deck, settings: Settings, *, simulate: bool = False) -> ScriptedJev:
        return ScriptedJev(simulated=True)  # what `make_client` hands out when there is no key

    code = run_cmd(args_for(workspace, "--yes"), make=make, ask=Asked(AssertionError("must not ask")), interactive=True)
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out.splitlines()[0] == SIMULATED_LINE
    assert captured.err.startswith(
        "No API key was found, so the answers of this rehearsal are simulated and nothing is sent. "
        "The environment variable TYPESAFE_API_KEY is not set. "
    )
    assert "Line 1 does not start with a name and an equals sign." in captured.err
    assert mark not in captured.out + captured.err

    # With --simulate nobody expects Jev, so there is nothing to explain.
    code = run_cmd(args_for(workspace, "--simulate"), make=make)
    captured = capsys.readouterr()
    assert code == 0 and captured.err == ""


def test_a_live_run_prints_the_plan_and_sends_nothing_when_the_answer_is_no(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for reply in ("n", "", "nope", EOFError(), KeyboardInterrupt()):
        made: list[ScriptedJev] = []
        asked = Asked(reply)
        code = run_cmd(args_for(workspace), make=live_factory(made), ask=asked, interactive=True)
        captured = capsys.readouterr()
        assert code == 2
        assert asked.prompts == ["Send these requests? [y/N] "]
        assert made[0].asked == 0 and made[0].closed
        assert "Nothing was sent." in captured.err
        assert "requests to the TypeSafe API" in captured.out
        assert "rehearsal text, and this deck's slide topics and talking points" in captured.out
        assert "Estimated input: about" in captured.out and "per million input tokens" in captured.out


def test_a_live_run_goes_ahead_on_yes_and_reports_without_the_simulated_line(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    made: list[ScriptedJev] = []
    code = run_cmd(args_for(workspace), make=live_factory(made), ask=Asked("y"), interactive=True)
    captured = capsys.readouterr()
    assert code == 0
    assert made[0].asked > 0 and made[0].closed
    assert SIMULATED_LINE not in captured.out
    assert "Input tokens:" in captured.out
    assert "Part 1 of 5 (intro)" in captured.err  # a live run says how far it is


def test_yes_skips_the_question_and_without_a_terminal_nothing_is_sent(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    made: list[ScriptedJev] = []
    asked = Asked(AssertionError("--yes must not ask"))
    assert run_cmd(args_for(workspace, "--yes"), make=live_factory(made), ask=asked, interactive=False) == 0
    assert made[0].asked > 0 and asked.prompts == []
    capsys.readouterr()

    made.clear()
    code = run_cmd(args_for(workspace), make=live_factory(made), ask=asked, interactive=False)
    err = capsys.readouterr().err
    assert code == 2 and made[0].asked == 0 and made[0].closed
    assert "there is no terminal to ask on" in err and "--yes" in err


def test_the_exit_code_is_1_when_a_slide_is_missed_and_2_for_a_bad_script(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = args_for(workspace, "--simulate")
    args.script = str(workspace / "missing.json")
    assert cmd_rehearse(args, make=live_factory([])) == 1
    out = capsys.readouterr().out
    # With the default settings the deck jumps from price straight to limits, past the silent types.
    assert "Followed by rule: 3 of 4 transitions." in out
    assert "Never shown, because the deck had already moved past: types." in out

    write(workspace, {"parts": [{"slide": "nope", "say": ["Hi."]}]}, "bad.json")
    args.script = str(workspace / "bad.json")
    made: list[ScriptedJev] = []
    assert cmd_rehearse(args, make=live_factory(made)) == 2
    err = capsys.readouterr().err
    assert err.startswith("Cannot rehearse: The rehearsal script") and 'names the slide "nope"' in err
    assert made == []  # no client is made for a script that cannot run

    args.script = str(workspace / "absent.json")
    assert cmd_rehearse(args, make=live_factory([])) == 2
    assert "does not exist" in capsys.readouterr().err


def test_a_refused_key_in_the_middle_ends_in_a_report_and_exit_code_1(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(n: int) -> BaseException | None:
        return JevError("TypeSafe did not accept the API key (HTTP 401).", kind="auth") if n > 30 else None

    made: list[ScriptedJev] = []
    code = run_cmd(args_for(workspace, "--yes"), make=live_factory(made, fail=refuse), interactive=False)
    captured = capsys.readouterr()
    assert code == 1
    assert "The rehearsal stopped early" in captured.out and "HTTP 401" in captured.out
    assert "Traceback" not in captured.out + captured.err
    assert made[0].asked == 31 and made[0].closed


def test_ctrl_c_during_the_run_ends_with_a_plain_message(workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def interrupt(n: int) -> BaseException | None:
        if n == 10:
            raise KeyboardInterrupt
        return None

    made: list[ScriptedJev] = []
    code = run_cmd(args_for(workspace, "--yes"), make=live_factory(made, fail=interrupt), interactive=False)
    err = capsys.readouterr().err
    assert code == 1
    assert "stopped with Ctrl+C" in err
    assert made[0].asked == 10


def test_a_recording_can_be_written_and_replayed(workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = run_cmd(args_for(workspace, "--simulate", "--record", "out/run.jsonl"), make=live_factory([]))
    out = capsys.readouterr().out
    assert code == 0
    path = workspace / "out" / "run.jsonl"
    assert f"Recording: {Path('out/run.jsonl')}" in out
    lines = read_recording(path)
    assert lines[0]["kind"] == "meta" and lines[0]["jev"] == "simulated"
    assert any(line["kind"] == "tick" for line in lines)
    assert sum(1 for line in lines if line["kind"] == "show" and line["cause"] == "rule") == 4


def test_the_estimate_counts_requests_and_tokens_from_the_settings() -> None:
    deck = make_deck()
    script = script_of(INTRO, PRICE, TYPES, LIMITS, END, qa=[SPEED_LIMIT])
    talk = rh.estimate(deck, Settings(), script)
    with_qa = rh.estimate(deck, Settings(), script, qa=True)
    # One request for each word at 150 words a minute, where the floor is 0.4 s as well.
    assert talk.requests == 8 + 16 + 13 + 13 + 10
    assert with_qa.requests == talk.requests + len(SPEED_LIMIT["ask"].split())
    assert with_qa.input_tokens > talk.input_tokens > 0
    assert talk.cost_usd == pytest.approx(talk.input_tokens * Settings().jev.price_per_million_input_tokens_usd / 1e6)


def test_the_question_reaches_the_person_when_the_output_goes_to_a_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io
    import sys

    monkeypatch.setattr(sys, "stdin", io.StringIO("yes\n"))
    assert rh._ask("Send these requests? [y/N] ") == "yes\n"
    captured = capsys.readouterr()
    # Standard output is not a terminal here, as when the report is written to a file.
    assert captured.err == "Send these requests? [y/N] " and captured.out == ""
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    with pytest.raises(EOFError):
        rh._ask("Send these requests? [y/N] ")
    monkeypatch.setattr(sys, "stdin", None)
    assert rh._has_terminal() is False
