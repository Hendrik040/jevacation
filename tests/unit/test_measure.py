"""Tests for director.measure: the phase 0 measurements and the command around them.

Nothing here touches the network or reads a real API key. The statistics are checked twice:
with a scripted client for exact numbers, and end to end through the real `SdkJev` on an
`httpx2.MockTransport` that answers after a known delay. The command is run in an empty
temporary folder, so no `.env` file of the repository is ever read.
"""

from __future__ import annotations

import asyncio
import builtins
import datetime
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import httpx2
import pytest

from director import keys, measure
from director.__main__ import main
from director.deck import load_deck
from director.jev import SdkJev, SimulatedJev
from director.measure import (
    DEFAULT_BACKOFF_S,
    FAILURES_IN_A_ROW,
    MAX_BACKOFF_S,
    MAX_SIZE,
    MeasureError,
    Passage,
    PlannedRequest,
    Runner,
    Sample,
    answer_values,
    build_plan,
    build_report,
    default_out_path,
    estimate_tokens,
    format_plan,
    format_table,
    latency_summary,
    parse_sizes,
    percentile,
    pick_passage,
    questions_of_size,
    repeatability,
    run_measurements,
    tick_cost,
    write_report,
)
from director.questions import build_questions, build_state
from director.types import JevError, JevResult
from tests.helpers import make_deck, make_settings, sent_json


def _sent(request: httpx2.Request) -> Any:
    """The JSON body of a request, whether or not the SDK compressed it."""
    return sent_json(request.content, request.headers.get("content-encoding"))


REPO = Path(__file__).resolve().parents[2]
REAL_DECK = REPO / "deck"

MARKER_KEY = "tsk-marker-91f3-DO-NOT-SHOW"
"""A dummy key. It is distinctive, so a test can prove that it is nowhere in the output or in the file."""

WHEN = datetime.datetime(2026, 11, 25, 6, 15, 0, tzinfo=datetime.timezone.utc)

STATE = {"just_said": "so what does a call cost", "on_this_slide": "welcome", "on_screen": {"title": "T", "topic": "t"}}
NOUL_Q = {"type": "noul", "instructions": "Is it?"}
SCORE_Q = {"type": "score", "instructions": "How well?", "criteria": list(keys.SCORE_LEVELS)}
CHOICE_Q = {"type": "choice", "instructions": "Which?", "criteria": {"numbers": None, "rows": None}}


# ----------------------------------------------------------------------------- test doubles


class FakeClock:
    """A clock that only moves when a test moves it. `sleep` moves it and remembers every wait."""

    def __init__(self) -> None:
        self.t = 100.0
        self.waits: list[float] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.t += seconds


def ok(latency_ms: float = 100.0, tokens: int | None = 1000, model: str = "jev-1.13.0", **answers: Any) -> JevResult:
    """A scripted good answer. Bare numbers become Noul answers."""
    raw = {
        name: {"type": "noul", "noul": value} if isinstance(value, (int, float)) else value
        for name, value in (answers or {"a": 0.5}).items()
    }
    return JevResult(answers=raw, latency_ms=latency_ms, input_tokens=tokens, model=model)


def score(value: float) -> dict[str, Any]:
    """A Score answer in the wire format with five levels."""
    return {"type": "score", "score": value, "confidence": 0.5, "probabilities": {str(i): 0.2 for i in range(5)}}


def limited(kind: str = "rate_limit", backoff_s: float = 1.5) -> JevError:
    return JevError("TypeSafe turned the request down.", kind=kind, backoff_s=backoff_s)


class Scripted:
    """A client that plays a script: each call takes the next outcome, a result to return or an error to raise.

    Every call moves the fake clock by `step_s`, so the pace of a run is known exactly.
    """

    simulated = False

    def __init__(self, script: Sequence[Any], clock: FakeClock | None = None, *, step_s: float = 0.5) -> None:
        self.script = list(script)
        self.clock = clock
        self.step_s = step_s
        self.calls: list[tuple[Mapping[str, Any], Mapping[str, Any], float]] = []
        self.closed = 0

    async def ask(self, state: Mapping[str, Any], questions: Mapping[str, Any], *, timeout: float) -> JevResult:
        self.calls.append((state, questions, timeout))
        if self.clock is not None:
            self.clock.t += self.step_s
        outcome = self.script.pop(0) if self.script else ok()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def aclose(self) -> None:
        self.closed += 1


def planned(
    key: str = "tick-talk", repeats: int = 8, questions: Mapping[str, Any] | None = None, kind: str = "tick"
) -> PlannedRequest:
    return PlannedRequest(
        key=key,
        kind=kind,
        title=key,
        state=STATE,
        questions=questions if questions is not None else {"a": NOUL_Q},
        repeats=repeats,
        mode="talk" if kind == "tick" else "",
    )


async def run_script(
    script: Sequence[Any], plan: Sequence[PlannedRequest], *, max_requests: int = 500, step_s: float = 0.5
) -> tuple[Runner, Scripted, FakeClock]:
    clock = FakeClock()
    client = Scripted(script, clock, step_s=step_s)
    runner = await run_measurements(
        client, plan, timeout_s=10.0, max_requests=max_requests, sleep=clock.sleep, now=clock.now
    )
    return runner, client, clock


def sample(
    i: int, latency_ms: float | None, tokens: int | None = 1000, values: Mapping[str, float] | None = None
) -> Sample:
    return Sample(
        request="r",
        repeat=i,
        seq=i + 1,
        at_s=float(i),
        ok=latency_ms is not None,
        wall_ms=latency_ms or 1.0,
        latency_ms=latency_ms,
        input_tokens=tokens if latency_ms is not None else None,
        model="jev-1.13.0",
        values=dict(values or {}),
    )


def wire_reply(body: Mapping[str, Any], *, noul: float = 0.8, tokens: int | None = None) -> dict[str, Any]:
    """A well-formed success reply for whatever questions a request holds, in the documented wire format."""
    answers: dict[str, Any] = {}
    for name, question in body["questions"].items():
        if question["type"] == "noul":
            answers[name] = {"type": "noul", "noul": noul}
        elif question["type"] == "score":
            levels = question["criteria"]
            answers[name] = {
                "type": "score",
                "score": 2.0,
                "confidence": 0.6,
                "legend": {str(i): text for i, text in enumerate(levels)},
                "probabilities": {str(i): 1.0 / len(levels) for i in range(len(levels))},
            }
        else:
            options = list(question["criteria"])
            answers[name] = {
                "type": "choice",
                "choice": options[0],
                "confidence": 0.6,
                "probabilities": {option: 1.0 / len(options) for option in options},
            }
    count = len(body["questions"])
    return {
        "model": "jev-1.13.0",
        "answers": answers,
        "usage": {"input_tokens": tokens if tokens is not None else 100 + 10 * count, "output_tokens": count},
    }


class Wire:
    """A stand-in for TypeSafe's server.

    It answers every request well after `delay_s`, unless `status_for` says otherwise. Bodies are read
    through `tests.helpers.sent_json`, so a compressed body reads the same as a plain one.
    """

    def __init__(
        self,
        *,
        delay_s: float = 0.0,
        status_for: Callable[[int], httpx2.Response | None] | None = None,
        nouls: Sequence[float] = (0.8,),
    ) -> None:
        self.delay_s = delay_s
        self.status_for = status_for
        self.nouls = list(nouls)
        self.requests: list[httpx2.Request] = []
        self.active = 0
        self.overlapped = False

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        number = len(self.requests)
        self.active += 1
        self.overlapped = self.overlapped or self.active > 1
        try:
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
        finally:
            self.active -= 1
        special = self.status_for(number) if self.status_for is not None else None
        if special is not None:
            return special
        noul = self.nouls[(number - 1) % len(self.nouls)]
        return httpx2.Response(200, json=wire_reply(_sent(request), noul=noul))

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [_sent(request) for request in self.requests]


def sdk_client(wire: Wire, key: str = "test-key") -> SdkJev:
    """The real adapter with the network replaced by `wire`."""
    return SdkJev(api_key=key, transport=httpx2.MockTransport(wire))


def small_passage() -> Passage:
    return Passage(
        slide="price",
        just_said="the price is quoted per million input tokens and output tokens are free",
        on_this_slide="so what does it cost the price is quoted per million input tokens and output tokens are free",
        source="a test",
        seconds=12.0,
        wpm=150.0,
    )


def small_plan(sizes: Sequence[int] = (3, 12), repeats: int = 4) -> tuple[PlannedRequest, ...]:
    return build_plan(make_deck(), make_settings(), small_passage(), sizes=sizes, repeats=repeats)


def report_of(runner: Runner, plan: Sequence[PlannedRequest], **settings: Any) -> dict[str, Any]:
    return build_report(
        runner,
        plan,
        settings=make_settings(**settings),
        passage=small_passage(),
        host="https://api.example.test",
        arguments={"repeats": 4},
        when_utc=WHEN,
    )


# ============================================================================== percentiles


def test_percentile_interpolates_between_the_two_nearest_values() -> None:
    values = [100.0, 200.0, 300.0, 400.0, 500.0, 600.0, 700.0, 800.0]
    assert percentile(values, 50) == pytest.approx(450.0)
    # Position 0.9 * 7 = 6.3: three tenths of the way from the seventh value to the eighth.
    assert percentile(values, 90) == pytest.approx(730.0)
    assert percentile(values, 0) == 100.0
    assert percentile(values, 100) == 800.0
    assert percentile(values, 25) == pytest.approx(275.0)


def test_percentile_does_not_depend_on_the_order_and_keeps_repeated_values() -> None:
    assert percentile([5.0, 1.0, 3.0], 50) == 3.0
    assert percentile([3.0, 1.0, 5.0], 90) == pytest.approx(4.6)
    assert percentile([2.0, 2.0, 2.0, 2.0], 90) == 2.0
    assert percentile([1, 2], 50) == pytest.approx(1.5)


def test_percentile_of_one_value_is_that_value() -> None:
    for q in (0, 50, 90, 100):
        assert percentile([42.0], q) == 42.0


@pytest.mark.parametrize("values, q", [([], 50), ([1.0], -1), ([1.0], 100.1), ([1.0, float("nan")], 50), ([1.0], True)])
def test_percentile_refuses_what_it_cannot_compute(values: list[float], q: Any) -> None:
    with pytest.raises(ValueError):
        percentile(values, q)


# ================================================================================ summaries


def test_latency_summary_exact_numbers() -> None:
    samples = [sample(i, latency) for i, latency in enumerate([300.0, 100.0, 800.0, 200.0, 700.0, 400.0, 600.0, 500.0])]
    summary = latency_summary(samples, tick_timeout_s=0.6)
    assert summary["sent"] == 8 and summary["answered"] == 8 and summary["failed"] == 0
    assert summary["min_ms"] == 100.0
    assert summary["median_ms"] == 450.0
    assert summary["p90_ms"] == 730.0
    assert summary["max_ms"] == 800.0
    assert summary["first_ms"] == 300.0
    assert (summary["input_tokens"], summary["input_tokens_min"], summary["input_tokens_max"]) == (1000, 1000, 1000)
    # 600 ms is exactly the limit and is not over it. 700 and 800 are.
    assert summary["slower_than_tick_timeout"] == 2


def test_latency_summary_leaves_failed_requests_out_of_the_numbers() -> None:
    samples = [sample(0, None), sample(1, 100.0, tokens=900), sample(2, None), sample(3, 300.0, tokens=1100)]
    summary = latency_summary(samples)
    assert (summary["sent"], summary["answered"], summary["failed"]) == (4, 2, 2)
    numbers = (summary["min_ms"], summary["median_ms"], summary["max_ms"], summary["first_ms"])
    assert numbers == (100.0, 200.0, 300.0, 100.0)
    assert (summary["input_tokens"], summary["input_tokens_min"], summary["input_tokens_max"]) == (1000.0, 900, 1100)
    assert summary["slower_than_tick_timeout"] is None


def test_latency_summary_without_any_answer_has_no_numbers() -> None:
    for samples in ([], [sample(0, None), sample(1, None)]):
        summary = latency_summary(samples, tick_timeout_s=2.0)
        assert summary["answered"] == 0 and summary["sent"] == len(samples)
        for name in ("min_ms", "median_ms", "p90_ms", "max_ms", "first_ms", "input_tokens", "slower_than_tick_timeout"):
            assert summary[name] is None


def test_latency_summary_when_the_api_reports_no_tokens() -> None:
    summary = latency_summary([sample(0, 100.0, tokens=None), sample(1, 120.0, tokens=None)])
    assert summary["median_ms"] == 110.0
    assert summary["input_tokens"] is None


def test_answer_values_reads_each_type_and_drops_what_it_cannot_read() -> None:
    values = answer_values(
        {
            "yes": {"type": "noul", "noul": 0.93},
            "cov": score(1.5),
            "ten": {"type": "score", "score": 4.5, "probabilities": {str(i): 0.1 for i in range(10)}},
            "over": score(9.0),
            "layout": {"type": "choice", "choice": "rows", "probabilities": {"numbers": 0.2, "rows": 0.8}},
            "bool": {"type": "noul", "noul": True},
            "nan": {"type": "noul", "noul": float("nan")},
            "text": "not an answer",
            "box": {"type": "box", "box": {}},
            "empty": {"type": "noul"},
        }
    )
    assert values == {
        "yes": 0.93,
        "cov": 0.375,
        "ten": 0.5,
        "over": 1.0,
        "layout[numbers]": 0.2,
        "layout[rows]": 0.8,
    }
    assert answer_values({}) == {} and answer_values(None) == {}  # type: ignore[arg-type]


def test_repeatability_exact_spreads_and_crossings() -> None:
    questions = {name: NOUL_Q for name in ("steady", "yes_edge", "yes_same_side", "no_edge", "no_same_side", "wide")}
    questions.update({"cov_edge": SCORE_Q, "cov_low": SCORE_Q})
    repeats = [
        # steady never moves. yes_edge sits on 0.7 once: 0.7 is a yes and 0.69 is not.
        dict(steady=0.5, yes_edge=0.70, yes_same_side=0.70, no_edge=0.30, no_same_side=0.30, wide=0.1,
             cov_edge=0.375, cov_low=0.10),
        dict(steady=0.5, yes_edge=0.69, yes_same_side=0.95, no_edge=0.31, no_same_side=0.05, wide=0.9,
             cov_edge=0.350, cov_low=0.30),
        dict(steady=0.5, yes_edge=0.69, yes_same_side=0.80, no_edge=0.31, no_same_side=0.20, wide=0.5,
             cov_edge=0.360, cov_low=0.20),
    ]
    result = repeatability([sample(i, 100.0, values=values) for i, values in enumerate(repeats)], questions)

    assert result["repeats_answered"] == 3 and result["answers"] == 8 and result["compared"] == 8
    spreads = {name: entry["spread"] for name, entry in result["per_answer"].items()}
    assert spreads == pytest.approx(
        {
            "steady": 0.0,
            "yes_edge": 0.01,
            "yes_same_side": 0.25,
            "no_edge": 0.01,
            "no_same_side": 0.25,
            "wide": 0.8,
            "cov_edge": 0.025,
            "cov_low": 0.2,
        }
    )
    assert result["largest_spread"] == pytest.approx(0.8) and result["largest_spread_answer"] == "wide"
    # Sorted spreads: 0, 0.01, 0.01, 0.025, 0.2, 0.25, 0.25, 0.8. The median is halfway between 0.025 and 0.2.
    assert result["median_spread"] == pytest.approx(0.1125)
    assert result["crossed_yes_above"] == 2  # yes_edge and wide
    assert result["crossed_no_below"] == 2  # no_edge and wide
    assert result["crossed_covered_at"] == 1  # cov_edge; cov_low stays below 0.375
    assert result["crossed_any"] == 4  # yes_edge, no_edge, wide, cov_edge: wide counts once
    crossed = {name for name, entry in result["per_answer"].items() if entry["crossed"]}
    assert crossed == {"yes_edge", "no_edge", "wide", "cov_edge"}
    assert result["per_answer"]["wide"]["min"] == 0.1 and result["per_answer"]["wide"]["max"] == 0.9
    assert result["per_answer"]["cov_edge"]["type"] == "score" and result["per_answer"]["wide"]["type"] == "noul"


def test_repeatability_uses_the_thresholds_it_is_given() -> None:
    samples = [sample(0, 100.0, values={"a": 0.55}), sample(1, 100.0, values={"a": 0.65})]
    assert repeatability(samples, {"a": NOUL_Q})["crossed_any"] == 0
    moved = repeatability(samples, {"a": NOUL_Q}, yes_above=0.6)
    assert moved["crossed_yes_above"] == 1 and moved["thresholds"]["yes_above"] == 0.6


def test_repeatability_needs_two_answered_repeats() -> None:
    for samples in ([], [sample(0, 100.0, values={"a": 0.5})], [sample(0, 100.0, values={"a": 0.5}), sample(1, None)]):
        result = repeatability(samples, {"a": NOUL_Q})
        assert result["compared"] == 0
        for name in ("largest_spread", "median_spread", "crossed_no_below", "crossed_yes_above", "crossed_any"):
            assert result[name] is None
        assert result["largest_spread_answer"] == ""


def test_repeatability_compares_only_the_repeats_that_answered_a_question() -> None:
    samples = [
        sample(0, 100.0, values={"a": 0.2, "once": 0.9}),
        sample(1, 100.0, values={"a": 0.6}),
        sample(2, None, values={"a": 0.99}),  # a failed request has no answers to compare, whatever it carries
    ]
    result = repeatability(samples, {"a": NOUL_Q, "once": NOUL_Q})
    assert result["answers"] == 2 and result["compared"] == 1
    assert result["largest_spread"] == pytest.approx(0.4)
    assert result["per_answer"]["once"] == {"type": "noul", "repeats": 1, "min": 0.9, "max": 0.9, "spread": None}


def test_repeatability_reads_choice_options_as_separate_answers() -> None:
    first = answer_values(
        {"layout": {"type": "choice", "choice": "rows", "probabilities": {"numbers": 0.25, "rows": 0.75}}}
    )
    second = answer_values(
        {"layout": {"type": "choice", "choice": "numbers", "probabilities": {"numbers": 0.65, "rows": 0.35}}}
    )
    result = repeatability([sample(0, 100.0, values=first), sample(1, 100.0, values=second)], {"layout": CHOICE_Q})
    assert result["compared"] == 2
    assert result["largest_spread"] == pytest.approx(0.4)
    assert result["per_answer"]["layout[rows]"]["type"] == "choice"
    assert result["crossed_yes_above"] == 1  # rows fell from 0.75 to 0.35
    assert result["crossed_no_below"] == 1  # numbers rose from 0.25 to 0.65


def test_tick_cost_arithmetic() -> None:
    # An answer that takes longer than the floor sets the pace: the next request waits for it.
    cost = tick_cost(latency_ms=600.0, input_tokens=1000, price_per_million_usd=0.042, floor_s=0.4)
    assert cost["tick_every_s"] == pytest.approx(0.6)
    assert cost["ticks_in_session"] == pytest.approx(4500.0)
    assert cost["cost_per_tick_usd"] == pytest.approx(0.000042)
    assert cost["session_cost_usd"] == pytest.approx(0.189)
    assert cost["session_minutes"] == 45.0

    # A fast answer does not: the floor counts from the start of the last request, as in `Director.run`.
    fast = tick_cost(latency_ms=100.0, input_tokens=2500, price_per_million_usd=0.042, floor_s=0.4, minutes=30)
    assert fast["tick_every_s"] == pytest.approx(0.4)
    assert fast["ticks_in_session"] == pytest.approx(4500.0)
    assert fast["session_cost_usd"] == pytest.approx(4500 * 2500 * 0.042 / 1_000_000)

    # Exactly as long as the floor: one tick every floor.
    even = tick_cost(latency_ms=400.0, input_tokens=1000, price_per_million_usd=0.042, floor_s=0.4)
    assert even["tick_every_s"] == pytest.approx(0.4) and even["ticks_in_session"] == pytest.approx(6750.0)


def test_tick_cost_boundaries() -> None:
    free = tick_cost(latency_ms=250.0, input_tokens=0, price_per_million_usd=0.042, floor_s=0.0)
    assert free["session_cost_usd"] == 0.0 and free["tick_every_s"] == pytest.approx(0.25)
    with pytest.raises(ValueError):
        tick_cost(latency_ms=0.0, input_tokens=10, price_per_million_usd=0.042, floor_s=0.0)
    with pytest.raises(ValueError):
        tick_cost(latency_ms=-1.0, input_tokens=10, price_per_million_usd=0.042, floor_s=0.4)


# ================================================================================= the plan


def write_deck_files(folder: Path, *, rehearsal: Any = None, notes: Mapping[str, str] | None = None) -> Path:
    """A deck folder that holds only what `pick_passage` reads."""
    folder.mkdir(parents=True, exist_ok=True)
    if rehearsal is not None:
        text = rehearsal if isinstance(rehearsal, str) else json.dumps(rehearsal, ensure_ascii=False)
        (folder / "rehearsal.json").write_text(text, encoding="utf-8")
    if notes is not None:
        slides = [{"id": slide_id, "notes": text} for slide_id, text in notes.items()]
        (folder / "slides.json").write_text(json.dumps({"slides": slides}, ensure_ascii=False), encoding="utf-8")
    return folder


def numbered(count: int) -> str:
    return " ".join(f"w{i}" for i in range(1, count + 1))


def test_pick_passage_takes_twelve_seconds_from_the_practice_run_through(tmp_path: Path) -> None:
    rehearsal = {
        "wpm": 150,
        "parts": [
            {"slide": "intro", "say": ["Hello and welcome."]},
            {"slide": "price", "say": [numbered(20), numbered(45).replace("w", "x")]},
        ],
    }
    folder = write_deck_files(tmp_path / "deck", rehearsal=rehearsal, notes={"price": "notes that must not be used"})
    passage = pick_passage(make_deck(), folder, make_settings())

    # `price` has the most talking points of the small deck. 150 words a minute for 12 seconds is 30 words.
    assert passage.slide == "price"
    assert passage.just_said.split() == [f"x{i}" for i in range(16, 46)]
    assert passage.on_this_slide.split() == numbered(20).split() + [f"x{i}" for i in range(1, 46)]
    assert passage.on_this_slide.endswith(passage.just_said)
    assert "practice run-through" in passage.source and "rehearsal.json" in passage.source
    assert passage.seconds == 12.0 and passage.wpm == 150.0


@pytest.mark.parametrize("wpm, expected_words", [(100, 20), (150, 30), (300, 60), (600, 60), (1, 1)])
def test_pick_passage_follows_the_pace_within_the_window_limit(tmp_path: Path, wpm: float, expected_words: int) -> None:
    rehearsal = {"wpm": wpm, "parts": [{"slide": "price", "say": [numbered(400)]}]}
    folder = write_deck_files(tmp_path / "deck", rehearsal=rehearsal)
    passage = pick_passage(make_deck(), folder, make_settings())
    assert len(passage.just_said.split()) == expected_words
    assert passage.just_said.split()[-1] == "w400"
    # The window keeps at most 220 words of a slide, the most recent ones.
    assert passage.on_this_slide.split() == [f"w{i}" for i in range(181, 401)]
    assert passage.wpm == wpm


def test_pick_passage_falls_back_to_the_speaker_notes(tmp_path: Path) -> None:
    notes = {"intro": "Say hello.", "price": "Zwölf Wörter über den Preis: 0,042 $ pro Million Tokens 🙂 naïve café"}
    without = pick_passage(make_deck(), write_deck_files(tmp_path / "a", notes=notes), make_settings())
    assert without.just_said == notes["price"] and without.on_this_slide == notes["price"]
    assert "speaker notes" in without.source and "slides.json" in without.source
    assert without.wpm == 150.0

    for number, broken in enumerate(
        [
            "{ this is not JSON",
            "[]",
            {"parts": "nothing"},
            {"wpm": 150, "parts": [{"slide": "intro", "say": ["Only the intro."]}]},
            {"wpm": 150, "parts": [{"slide": "price", "say": []}, {"slide": "price", "say": [7, None]}, "junk"]},
        ]
    ):
        folder = write_deck_files(tmp_path / f"b{number}", rehearsal=broken, notes=notes)
        passage = pick_passage(make_deck(), folder, make_settings())
        assert passage.just_said == notes["price"], broken
        assert "speaker notes" in passage.source


def test_pick_passage_ignores_a_pace_that_is_not_a_positive_number(tmp_path: Path) -> None:
    for number, wpm in enumerate(["fast", 0, -10, True, None]):
        rehearsal = {"wpm": wpm, "parts": [{"slide": "price", "say": [numbered(90)]}]}
        folder = write_deck_files(tmp_path / f"d{number}", rehearsal=rehearsal)
        passage = pick_passage(make_deck(), folder, make_settings())
        assert passage.wpm == 150.0 and len(passage.just_said.split()) == 30


def test_pick_passage_says_plainly_when_there_is_nothing_to_say(tmp_path: Path) -> None:
    empty = write_deck_files(tmp_path / "empty", notes={"price": "   ", "intro": "Hello."})
    for folder in (tmp_path / "missing", empty):
        with pytest.raises(MeasureError) as caught:
            pick_passage(make_deck(), folder, make_settings())
        message = str(caught.value)
        assert '"price"' in message and "rehearsal.json" in message and "slides.json" in message
        assert "—" not in message


def test_pick_passage_on_the_real_deck() -> None:
    deck = load_deck(REAL_DECK)
    settings = make_settings()
    passage = pick_passage(deck, REAL_DECK, settings)
    most = max(len(slide.points) for slide in deck.slides)
    assert len(deck.slide(passage.slide).points) == most
    words = len(passage.just_said.split())
    assert settings.window.just_said_min_words <= words <= settings.window.just_said_max_words
    assert passage.on_this_slide.endswith(passage.just_said)
    assert len(passage.on_this_slide.split()) <= settings.window.on_this_slide_max_words
    assert "rehearsal.json" in passage.source or "slides.json" in passage.source


def test_questions_of_size_cuts_the_talk_mode_tick() -> None:
    deck = make_deck()
    tick = build_questions(deck=deck, on_screen="price", mode="talk", covered=(), tick=0)
    assert len(tick) == 9  # three about the talk, three talking points, three other slides that listen
    for size in (1, 3, 8, 9):
        questions, mix = questions_of_size(deck, "price", size)
        assert list(questions) == list(tick)[:size]
        assert all(questions[name] == tick[name] for name in questions)
        assert mix == {"tick": size}


def test_questions_of_size_fills_up_with_questions_of_the_same_kinds() -> None:
    deck = make_deck()
    questions, mix = questions_of_size(deck, "price", 10)
    assert len(questions) == 10 and mix == {"tick": 9, "other_points": 1}
    assert list(questions)[-1] == "covered__types.three"
    assert questions["covered__types.three"] == {
        "type": "score",
        "instructions": build_questions(deck=deck, on_screen="types", mode="talk", covered=(), tick=0)[
            "covered__types.three"
        ]["instructions"],
        "criteria": list(keys.SCORE_LEVELS),
    }

    # The small deck has 9 + 2 + 6 different questions. Beyond that, copies under new names fill the request.
    questions, mix = questions_of_size(deck, "price", 17)
    assert mix == {"tick": 9, "other_points": 2, "blocks": 6}
    assert [name for name in questions if name.startswith(keys.ABOUT)] == [f"about__{b.id}" for b in deck.blocks]

    questions, mix = questions_of_size(deck, "price", 40)
    assert len(questions) == 40 and mix == {"tick": 9, "other_points": 2, "blocks": 6, "copies": 23}
    names = list(questions)
    assert names[17] == "still_on_topic~2" and names[34] == "still_on_topic~3"
    assert questions["still_on_topic~2"] == questions["still_on_topic"]
    assert {q["type"] for q in questions.values()} == {"noul", "score"}


@pytest.mark.parametrize("size", [1, 10, 30, 34, 35, 60, 100, 118, 119, 151, MAX_SIZE])
def test_questions_of_size_gives_exactly_the_size_on_the_real_deck(size: int) -> None:
    deck = load_deck(REAL_DECK)
    slide = measure.busiest_slide(deck)
    questions, mix = questions_of_size(deck, slide.id, size)
    assert len(questions) == size
    assert sum(mix.values()) == size
    assert all(question["type"] in ("noul", "score") for question in questions.values())
    tick = build_questions(deck=deck, on_screen=slide.id, mode="talk", covered=(), tick=0)
    assert list(questions)[: len(tick)] == list(tick)[:size]
    if size <= 100:
        assert "copies" not in mix, "the real deck has enough different questions for the default sizes"


@pytest.mark.parametrize("size", [0, -1, MAX_SIZE + 1, True, 2.5, "10", None])
def test_questions_of_size_refuses_a_size_it_cannot_serve(size: Any) -> None:
    with pytest.raises(MeasureError):
        questions_of_size(make_deck(), "price", size)


def test_build_plan_holds_the_sizes_and_the_real_tick_in_both_modes() -> None:
    deck = make_deck()
    passage = small_passage()
    plan = build_plan(deck, make_settings(), passage, sizes=(3, 12), repeats=5)

    assert [request.key for request in plan] == ["size-3", "size-12", "tick-talk", "tick-qa"]
    assert [request.kind for request in plan] == ["size", "size", "tick", "tick"]
    assert all(request.repeats == 5 for request in plan)
    assert [len(request.questions) for request in plan[:2]] == [3, 12]

    state = build_state(
        just_said=passage.just_said,
        on_this_slide=passage.on_this_slide,
        title="What It Costs",
        topic="what a call to the model costs",
    )
    # The sizes share one complete state, so only the number of questions differs between them.
    assert all(request.state == state for request in plan[:3])
    # The real tick is exactly what the loop sends: nothing covered yet, tick number 0. In Q&A mode
    # no question reads the words said on the slide, so the loop leaves them out, and so does the plan.
    assert plan[3].state == {name: value for name, value in state.items() if name != "on_this_slide"}
    assert list(plan[3].state) == ["just_said", "on_screen"] and "on_this_slide" in plan[2].state
    assert plan[2].questions == build_questions(deck=deck, on_screen="price", mode="talk", covered=(), tick=0)
    assert plan[3].questions == build_questions(deck=deck, on_screen="price", mode="qa", covered=(), tick=0)
    assert plan[2].types == {"noul": 6, "score": 3}
    assert plan[3].types["choice"] == 2
    assert (plan[2].mode, plan[3].mode) == ("talk", "qa")


def test_build_plan_without_sizes_still_measures_the_tick() -> None:
    plan = build_plan(make_deck(), make_settings(), small_passage(), sizes=(), repeats=1)
    assert [request.key for request in plan] == ["tick-talk", "tick-qa"]


@pytest.mark.parametrize("repeats", [0, -3, True, 2.0])
def test_build_plan_refuses_a_number_of_repeats_below_one(repeats: Any) -> None:
    with pytest.raises(MeasureError) as caught:
        build_plan(make_deck(), make_settings(), small_passage(), sizes=(3,), repeats=repeats)
    assert "--repeats" in str(caught.value)


def test_parse_sizes() -> None:
    assert parse_sizes("10,30,60,100") == (10, 30, 60, 100)
    assert parse_sizes(" 5 , 7,,5,1 ") == (5, 7, 1)
    assert parse_sizes(str(MAX_SIZE)) == (MAX_SIZE,)
    for bad in ("", " , ", "ten", "10;30", "0", "-5", "2.5", str(MAX_SIZE + 1), "١٠"):
        with pytest.raises(MeasureError) as caught:
            parse_sizes(bad)
        assert "--sizes" in str(caught.value)


def test_estimate_tokens_is_a_quarter_of_the_characters() -> None:
    text = json.dumps({"state": STATE, "questions": {"a": NOUL_Q}}, ensure_ascii=False)
    assert estimate_tokens(STATE, {"a": NOUL_Q}) == -(-len(text) // 4)
    assert estimate_tokens({"just_said": "ü" * 400}, {}) < estimate_tokens({"just_said": "ü" * 800}, {})


# =============================================================================== the runner


async def test_runner_sends_every_repeat_one_after_another_with_the_same_request() -> None:
    plan = [planned("size-1", 3, kind="size"), planned("tick-talk", 2)]
    script = [ok(110.0), ok(120.0), ok(130.0), ok(210.0), ok(220.0)]
    runner, client, clock = await run_script(script, plan)

    assert len(client.calls) == 5 and runner.sent == 5
    assert all(state is STATE and timeout == 10.0 for state, _questions, timeout in client.calls)
    latencies = [[s.latency_ms for s in result.samples] for result in runner.results]
    assert latencies == [[110.0, 120.0, 130.0], [210.0, 220.0]]
    assert [s.seq for result in runner.results for s in result.samples] == [1, 2, 3, 4, 5]
    assert [s.repeat for s in runner.results[0].samples] == [0, 1, 2]
    assert [s.at_s for s in runner.results[0].samples] == [0.0, 0.5, 1.0]
    assert all(s.wall_ms == 500.0 for s in runner.results[0].samples)
    assert runner.events == [] and clock.waits == [] and runner.aborted == ""
    assert all(result.stopped == "" for result in runner.results)
    assert runner.elapsed_s == pytest.approx(2.0)


@pytest.mark.parametrize("kind, words", [("rate_limit", "rate limit"), ("overloaded", "overloaded")])
async def test_first_slow_down_answer_is_noted_waited_for_once_and_retried_once(kind: str, words: str) -> None:
    script = [ok(), ok(), limited(kind, 1.5), ok(), ok(), ok()]
    runner, client, clock = await run_script(script, [planned(repeats=5)])

    assert clock.waits == [1.5]
    assert len(client.calls) == 6, "five repeats and the one retry"
    result = runner.results[0]
    assert result.stopped == ""
    assert [s.ok for s in result.samples] == [True, True, False, True, True, True]
    assert [s.retry for s in result.samples] == [False, False, False, True, False, False]
    assert [s.repeat for s in result.samples] == [0, 1, 2, 2, 3, 4]
    failed = result.samples[2]
    assert failed.error_kind == kind and failed.backoff_s == 1.5 and failed.latency_ms is None

    assert len(runner.events) == 1
    event = runner.events[0]
    assert event.kind == kind and event.request == "tick-talk"
    assert event.after_requests == 2
    assert event.elapsed_s == pytest.approx(1.0)
    assert event.per_second == pytest.approx(2.0)
    assert event.in_last_10s == 3
    assert event.backoff_s == 1.5 and event.waited is True and event.retry_ok is True

    table = format_table(report_of(runner, [planned(repeats=5)]))
    assert words in table.lower()
    assert "after 2 requests in 1.0 seconds, at 2.0 requests a second" in table
    assert "waited 1.5 seconds and tried once more. That request was answered." in table


async def test_measurement_stops_when_the_retry_fails_and_nothing_is_hammered() -> None:
    plan = [planned("size-1", 8, kind="size"), planned("tick-talk", 2)]
    script = [ok(), limited("rate_limit", 3.0), limited("rate_limit", 4.0), ok(), ok()]
    runner, client, clock = await run_script(script, plan)

    first, second = runner.results
    assert [s.ok for s in first.samples] == [True, False, False]
    assert "rate limit" in first.stopped and "retry" in first.stopped and "3 seconds" in first.stopped
    # One wait before the retry. Then the next measurement starts only after the wait the last answer asked for.
    assert clock.waits == [3.0, 4.0]
    assert len(client.calls) == 5, "the stopped measurement sent three requests, not eight"
    assert [s.ok for s in second.samples] == [True, True] and second.stopped == ""
    assert len(runner.events) == 1 and runner.events[0].retry_ok is False and runner.events[0].waited is True
    assert runner.waited_s == 7.0

    table = format_table(report_of(runner, plan))
    assert "failed as well, so that measurement stopped" in table


async def test_a_second_slow_down_answer_in_the_same_measurement_stops_it_without_another_retry() -> None:
    script = [limited("overloaded", 2.0), ok(), ok(), limited("rate_limit", 5.0), ok(), ok()]
    runner, client, clock = await run_script(script, [planned("size-1", 8, kind="size"), planned("tick-talk", 1)])

    first = runner.results[0]
    assert [s.ok for s in first.samples] == [False, True, True, False]
    assert "for the second time" in first.stopped
    assert len(client.calls) == 5
    assert clock.waits == [2.0, 5.0], "one wait and retry, a pause before the next measurement, no second retry"
    seen = [(e.kind, e.waited, e.retry_ok) for e in runner.events]
    assert seen == [("overloaded", True, True), ("rate_limit", False, None)]
    assert runner.events[0].after_requests == 0 and runner.events[0].per_second is None
    assert runner.events[1].after_requests == 3


async def test_every_measurement_gets_its_own_single_wait() -> None:
    plan = [planned("size-1", 2, kind="size"), planned("tick-talk", 2)]
    script = [limited(), ok(), ok(), limited(), ok(), ok()]
    runner, client, clock = await run_script(script, plan)
    assert clock.waits == [1.5, 1.5]
    assert len(client.calls) == 6
    assert all(result.stopped == "" for result in runner.results)
    assert [sum(1 for s in result.samples if s.ok) for result in runner.results] == [2, 2]


@pytest.mark.parametrize(
    "asked, waited",
    [
        (0.0, DEFAULT_BACKOFF_S),
        (-1.0, DEFAULT_BACKOFF_S),
        (float("nan"), DEFAULT_BACKOFF_S),
        (0.25, 0.25),
        (60.0, 60.0),
        (3600.0, MAX_BACKOFF_S),
    ],
)
async def test_the_wait_is_what_was_asked_for_within_limits(asked: float, waited: float) -> None:
    runner, _client, clock = await run_script([limited("rate_limit", asked), ok()], [planned(repeats=1)])
    assert clock.waits == [waited]
    assert runner.events[0].backoff_s == waited


async def test_a_key_that_is_not_accepted_ends_the_whole_run() -> None:
    plan = [planned("size-1", 4, kind="size"), planned("tick-talk", 4)]
    script = [ok(), JevError("TypeSafe did not accept the API key (HTTP 401).", kind="auth")]
    runner, client, clock = await run_script(script, plan)
    assert len(client.calls) == 2, "no request is sent after the key was turned down"
    assert "API key was not accepted" in runner.results[0].stopped
    assert runner.results[1].samples == [] and "It was not run." in runner.results[1].stopped
    assert runner.aborted and clock.waits == []
    assert "The run ended early." in format_table(report_of(runner, plan))


async def test_three_failures_in_a_row_stop_a_measurement_but_scattered_ones_do_not() -> None:
    timeout = JevError("Jev did not answer within 10 seconds.", kind="timeout")
    scattered = [timeout, ok(), timeout, timeout, ok(), ok()]
    runner, client, _clock = await run_script(scattered, [planned(repeats=6)])
    assert len(client.calls) == 6 and runner.results[0].stopped == ""
    assert [s.ok for s in runner.results[0].samples] == [False, True, False, False, True, True]
    assert runner.events == [], "a timeout is not a rate limit"

    in_a_row = [ok(), timeout, timeout, timeout, ok(), ok()]
    runner, client, _clock = await run_script(in_a_row, [planned("size-1", 8, kind="size"), planned("tick-talk", 2)])
    assert FAILURES_IN_A_ROW == 3
    assert len(runner.results[0].samples) == 4
    assert "3 failed requests in a row" in runner.results[0].stopped and "did not answer" in runner.results[0].stopped
    assert [s.ok for s in runner.results[1].samples] == [True, True], "the next measurement still runs"
    assert len(client.calls) == 6


async def test_the_runner_never_sends_more_than_the_cap() -> None:
    plan = [planned("size-1", 4, kind="size"), planned("tick-talk", 4)]
    runner, client, _clock = await run_script([], plan, max_requests=5)
    assert len(client.calls) == 5 and runner.sent == 5
    assert len(runner.results[0].samples) == 4 and len(runner.results[1].samples) == 1
    assert "limit of 5 requests" in runner.results[1].stopped and runner.aborted

    # The retry after a rate limit counts too: with the cap used up there is no retry.
    runner, client, clock = await run_script([ok(), limited()], [planned(repeats=4)], max_requests=2)
    assert len(client.calls) == 2 and clock.waits == []
    assert runner.events[0].waited is False


async def test_a_client_that_breaks_its_promise_costs_one_sample_and_its_message_is_not_kept() -> None:
    script = [ok(), RuntimeError(f"header Authorization: Bearer {MARKER_KEY}"), ok()]
    runner, client, _clock = await run_script(script, [planned(repeats=3)])
    samples = runner.results[0].samples
    assert [s.ok for s in samples] == [True, False, True]
    assert samples[1].error_kind == "error" and "RuntimeError" in samples[1].error
    assert MARKER_KEY not in json.dumps(report_of(runner, [planned(repeats=3)]))


async def test_results_are_kept_on_the_runner_while_a_measurement_is_still_running() -> None:
    class Stop(BaseException):
        pass

    clock = FakeClock()
    runner = Runner(Scripted([ok(), ok(), Stop()], clock), sleep=clock.sleep, now=clock.now)
    with pytest.raises(Stop):
        await runner.run_plan([planned(repeats=8)])
    assert len(runner.results) == 1 and len(runner.results[0].samples) == 2
    report = build_report(
        runner,
        [planned(repeats=8)],
        settings=make_settings(),
        passage=small_passage(),
        host="h",
        arguments={},
        when_utc=WHEN,
        interrupted=True,
    )
    assert report["interrupted"] is True and report["requests_answered"] == 2
    assert "The run was interrupted." in format_table(report)


# =============================================================================== the report


async def test_report_numbers_from_a_scripted_run() -> None:
    plan = small_plan(sizes=(3,), repeats=4)
    assert [request.key for request in plan] == ["size-3", "tick-talk", "tick-qa"]
    size = [ok(100.0, 400), ok(200.0, 400), ok(300.0, 400), ok(400.0, 400)]
    talk = [
        ok(500.0, 1000, still_on_topic=0.90, handing_off=0.10, **{"covered__price.per_million": score(1.4)}),
        ok(600.0, 1000, still_on_topic=0.65, handing_off=0.10, **{"covered__price.per_million": score(1.6)}),
        ok(700.0, 1000, still_on_topic=0.90, handing_off=0.35, **{"covered__price.per_million": score(1.4)}),
        ok(600.0, 1000, still_on_topic=0.90, handing_off=0.10, **{"covered__price.per_million": score(1.4)}),
    ]
    qa = [ok(1100.0, 2000, still_on_topic=0.5)] * 4
    runner, client, _clock = await run_script(size + talk + qa, plan, step_s=0.25)
    report = report_of(runner, plan)

    assert report["requests_planned"] == 12 and report["requests_sent"] == 12
    assert report["requests_answered"] == 12 and report["requests_failed"] == 0
    assert report["input_tokens_total"] == 4 * 400 + 4 * 1000 + 4 * 2000
    assert report["cost_usd"] == pytest.approx(13600 * 0.042 / 1_000_000)
    assert report["models_reported"] == ["jev-1.13.0"] and report["model_asked"] == "jev-latest"
    assert report["simulated"] is False and report["date_utc"] == "2026-11-25T06:15:00Z"
    assert report["run_seconds"] == pytest.approx(11 * 0.25)

    (row,) = report["latency_by_size"]
    assert row["questions"] == 3 and row["mix"] == {"tick": 3} and row["types"] == {"noul": 3}
    numbers = (row["min_ms"], row["median_ms"], row["p90_ms"], row["max_ms"], row["first_ms"])
    assert numbers == (100.0, 250.0, 370.0, 400.0, 100.0)
    assert row["input_tokens"] == 400 and row["slower_than_tick_timeout"] == 0

    talk_row, qa_row = report["real_tick"]
    assert talk_row["mode"] == "talk" and talk_row["questions"] == 9
    assert talk_row["median_ms"] == 600.0 and talk_row["input_tokens"] == 1000
    assert talk_row["cost_per_tick_usd"] == pytest.approx(0.000042)
    assert talk_row["tick_every_s"] == pytest.approx(0.6)
    assert talk_row["ticks_in_session"] == pytest.approx(4500.0)
    assert talk_row["session_cost_usd"] == pytest.approx(0.189)
    assert qa_row["tick_every_s"] == pytest.approx(1.1)
    assert qa_row["session_cost_usd"] == pytest.approx(2700 / 1.1 * 2000 * 0.042 / 1_000_000)

    talk_repeat, qa_repeat = report["repeatability"]
    assert talk_repeat["compared"] == 3
    assert talk_repeat["largest_spread"] == pytest.approx(0.25)
    assert talk_repeat["largest_spread_answer"] in ("still_on_topic", "handing_off")
    assert talk_repeat["median_spread"] == pytest.approx(0.25)
    assert talk_repeat["crossed_yes_above"] == 1  # still_on_topic fell below 0.7 once
    assert talk_repeat["crossed_no_below"] == 1  # handing_off rose above 0.3 once
    assert talk_repeat["crossed_covered_at"] == 1  # coverage 0.35 and 0.4 lie on both sides of 0.375
    assert talk_repeat["crossed_any"] == 3
    assert qa_repeat["largest_spread"] == 0.0 and qa_repeat["crossed_any"] == 0

    assert [m["key"] for m in report["measurements"]] == ["size-3", "tick-talk", "tick-qa"]
    assert all(len(m["samples"]) == 4 for m in report["measurements"])
    assert report["measurements"][1]["request"]["questions"] == plan[1].questions
    assert report["measurements"][1]["request"]["state"] == plan[1].state
    assert report["measurements"][1]["samples"][1]["values"]["still_on_topic"] == 0.65
    assert report["rate_limit"] == {"seen": False, "events": []}
    assert report["settings"]["tick"]["floor_s"] == 0.4
    json.dumps(report, allow_nan=False)

    table = format_table(report)
    for expected in (
        "Model that answered: jev-1.13.0.",
        "12 sent, 12 answered, 0 failed",
        "linear interpolation between the two nearest values",
        "$0.000042",
        "$0.19",
        "4,500",
        "0.60 s",
        "One tick every 0.4 s (tick.floor_s), or every median latency where that is longer,",
        "so silence costs nothing",
        "No answer moved between repeats in Q&A mode.",
        "No rate limit or overload answer was seen in 12 requests",
        "3 questions were: 3 from the talk-mode tick for this slide (3 yes/no).",
    ):
        assert expected in table, expected
    assert "SIMULATED" not in table and "—" not in table
    lines = table.splitlines()
    header = next(line for line in lines if "median ms" in line and "first ms" in line)
    numbers = lines[lines.index(header) + 1].split()
    assert numbers == ["3", "4/4", "100", "250", "370", "400", "100", "400", "0"]


async def test_report_uses_the_thresholds_and_prices_of_the_settings() -> None:
    plan = small_plan(sizes=(), repeats=2)
    script = [ok(600.0, 1000, still_on_topic=0.55), ok(600.0, 1000, still_on_topic=0.65)] + [ok(600.0, 1000)] * 2
    runner, _client, _clock = await run_script(script, plan)
    default = report_of(runner, plan)
    assert default["repeatability"][0]["crossed_yes_above"] == 0
    tuned = report_of(
        runner,
        plan,
        thresholds={"yes_above": 0.6},
        tick={"floor_s": 1.4},
        jev={"price_per_million_input_tokens_usd": 1.0},
    )
    assert tuned["repeatability"][0]["crossed_yes_above"] == 1
    assert tuned["real_tick"][0]["tick_every_s"] == pytest.approx(1.4), "the floor of the settings, above the latency"
    assert tuned["real_tick"][0]["session_cost_usd"] == pytest.approx(2700 / 1.4 * 1000 / 1_000_000)
    assert "crossed 0.6" in format_table(tuned)


async def test_report_of_a_run_where_nothing_was_answered_has_dashes_not_numbers() -> None:
    plan = small_plan(sizes=(3,), repeats=2)
    failure = JevError("The connection to TypeSafe failed before an answer arrived.", kind="connection")
    runner, _client, _clock = await run_script([failure] * 12, plan)
    report = report_of(runner, plan)
    assert report["requests_answered"] == 0 and report["requests_failed"] == 6
    assert report["models_reported"] == [] and report["cost_usd"] == 0.0
    assert report["real_tick"][0]["median_ms"] is None and "session_cost_usd" not in report["real_tick"][0]
    table = format_table(report)
    assert "none (no request was answered)" in table
    assert "Nothing to compare in talk mode" in table
    assert "0/2" in table


async def test_simulated_answers_are_labelled_in_the_plan_the_table_and_the_report() -> None:
    deck = make_deck()
    plan = small_plan(sizes=(3,), repeats=2)
    runner = await run_measurements(SimulatedJev(deck), plan)
    report = report_of(runner, plan)
    assert report["simulated"] is True and report["models_reported"] == ["simulated"]
    assert all(s["simulated"] for m in report["measurements"] for s in m["samples"])
    table = format_table(report)
    assert table.splitlines()[1].startswith("SIMULATED")
    assert "not from Jev" in table
    announced = format_plan(
        plan, settings=make_settings(), passage=small_passage(), host="this computer", simulated=True
    )
    assert "SIMULATED" in announced and "not Jev" in announced


def test_format_plan_says_how_much_where_to_and_which_text() -> None:
    settings = make_settings()
    plan = small_plan(sizes=(3, 12), repeats=4)
    text = format_plan(plan, settings=settings, passage=small_passage(), host="https://api.example.test")
    tokens = sum(estimate_tokens(r.state, r.questions) * 4 for r in plan)
    assert text.splitlines()[0] == (
        "This will send 16 requests to https://api.example.test, one after another, with the model jev-latest."
    )
    assert f"about {tokens:,} input tokens" in text
    assert "$0.042 per million input tokens" in text
    assert measure._usd(tokens * 0.042 / 1_000_000) in text
    assert (
        "4 x 12 questions (12 questions: 9 from the talk-mode tick for this slide, 2 coverage scores for talking "
        "points of other slides, 1 yes/no questions about the topics of prepared blocks)"
    ) in text
    assert "4 x the real tick in Q&A mode" in text
    assert "at most 20 requests in all" in text
    assert 'a passage of 13 words (12 seconds of speech)' in text and 'the slide "price"' in text
    assert "talking points" in text and "Nothing else is sent." in text
    assert "SIMULATED" not in text and "—" not in text


def test_usd_keeps_small_amounts_readable() -> None:
    assert measure._usd(0) == "$0.00"
    assert measure._usd(0.000042) == "$0.000042"
    assert measure._usd(0.01) == "$0.01"
    assert measure._usd(1234.5) == "$1,234.50"
    assert measure._usd(None) == "-"


def test_host_is_shown_without_a_name_or_password() -> None:
    assert measure._host_of("https://api.typesafe.ai") == "https://api.typesafe.ai"
    assert measure._host_of("https://user:hunter2@proxy.example.test:8443/v1?x=1") == "https://proxy.example.test:8443"
    assert "hunter2" not in measure._host_of("https://user:hunter2@proxy.example.test")
    assert measure._host_of(None) == "TypeSafe's own address"
    assert measure._host_of("not an address") == "an address that could not be read"


def test_default_out_path_is_in_the_git_ignored_folder_and_carries_the_utc_time() -> None:
    assert default_out_path(WHEN) == Path("bench-results") / "measure-20261125T061500Z.json"
    berlin = datetime.datetime(2026, 11, 25, 7, 15, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=1)))
    assert default_out_path(berlin) == default_out_path(WHEN)
    assert "bench-results/" in (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()


async def test_write_report_makes_folders_writes_json_and_removes_a_key_that_got_in(tmp_path: Path) -> None:
    plan = small_plan(sizes=(3,), repeats=1)
    leak = JevError(f"The server echoed {MARKER_KEY} back.", kind="http")
    runner, _client, _clock = await run_script([leak, ok(), ok()], plan)
    report = report_of(runner, plan)
    target = tmp_path / "deep" / "er" / "out.json"
    written = write_report(report, target, secret=MARKER_KEY)
    assert written == target
    text = target.read_text(encoding="utf-8")
    assert MARKER_KEY not in text and "[the API key was removed here]" in text
    assert json.loads(text)["requests_sent"] == 3
    assert text.endswith("\n")


# ================================================================ end to end through SdkJev


async def test_statistics_end_to_end_through_the_real_client_with_a_known_delay() -> None:
    delay_s = 0.04
    wire = Wire(delay_s=delay_s)
    client = sdk_client(wire)
    plan = small_plan(sizes=(3, 12), repeats=4)
    try:
        runner = await asyncio.wait_for(run_measurements(client, plan, timeout_s=5.0), timeout=30)
    finally:
        await client.aclose()
    report = report_of(runner, plan)

    assert len(wire.requests) == 16 and report["requests_sent"] == 16 and report["requests_answered"] == 16
    assert wire.overlapped is False, "requests are sent strictly one after another"
    bodies = wire.bodies
    # The Q&A tick is whatever director.questions asks in Q&A mode for this slide: still_on_topic, a
    # "started" question per other listening slide, one per block, and the layout and headline questions.
    qa_size = len(plan[3].questions)
    assert qa_size == 1 + 3 + len(make_deck().blocks) + 4
    assert [len(body["questions"]) for body in bodies] == [3] * 4 + [12] * 4 + [9] * 4 + [qa_size] * 4
    assert all(body["model"] == "jev-latest" for body in bodies)
    for start in (0, 4, 8, 12):
        assert all(body == bodies[start] for body in bodies[start : start + 4]), "a repeat is the same request"
    assert bodies[8]["questions"] == json.loads(json.dumps(plan[2].questions))
    assert bodies[8]["state"] == json.loads(json.dumps(plan[2].state))

    for row in report["latency_by_size"] + report["real_tick"]:
        assert row["answered"] == 4
        # Only a lower bound: the stand-in waits `delay_s`, and a slow machine may add any amount to it.
        assert delay_s * 1000 <= row["min_ms"] <= row["median_ms"] <= row["p90_ms"] <= row["max_ms"]
        assert row["input_tokens"] == 100 + 10 * row["questions"], "the tokens are the ones the API reported"
        latencies = [s.latency_ms for result in runner.results if result.request.key == row["request"]
                     for s in result.samples if s.ok]
        assert row["slower_than_tick_timeout"] == sum(1 for ms in latencies if ms > 2000.0)
    talk = report["real_tick"][0]
    assert talk["cost_per_tick_usd"] == pytest.approx(190 * 0.042 / 1_000_000)
    assert talk["tick_every_s"] == pytest.approx(max(talk["median_ms"] / 1000, 0.4))
    assert talk["session_cost_usd"] == pytest.approx(talk["cost_per_tick_usd"] * 2700 / talk["tick_every_s"])
    assert report["models_reported"] == ["jev-1.13.0"], "the model is the one the API reported, not the alias"
    assert report["input_tokens_total"] == 4 * (130 + 220 + 190 + 100 + 10 * qa_size)
    assert report["simulated"] is False

    for row in report["repeatability"]:
        assert row["largest_spread"] == 0.0 and row["median_spread"] == 0.0 and row["crossed_any"] == 0
    assert report["repeatability"][0]["compared"] == 9
    # The Q&A tick has two choices with two options each: every yes/no answer and 4 option probabilities.
    assert plan[3].types == {"noul": qa_size - 2, "choice": 2}
    assert report["repeatability"][1]["compared"] == qa_size - 2 + 4


async def test_answers_that_move_between_repeats_show_up_through_the_real_client() -> None:
    wire = Wire(nouls=(0.72, 0.64, 0.72))
    client = sdk_client(wire)
    plan = small_plan(sizes=(), repeats=3)
    try:
        runner = await asyncio.wait_for(run_measurements(client, plan, timeout_s=5.0), timeout=30)
    finally:
        await client.aclose()
    talk, qa = report_of(runner, plan)["repeatability"]
    assert talk["largest_spread"] == pytest.approx(0.08)
    assert talk["crossed_yes_above"] == 6 and talk["crossed_no_below"] == 0 and talk["crossed_covered_at"] == 0
    assert talk["median_spread"] == pytest.approx(0.08)  # six of nine answers moved by 0.08, the three scores did not
    # Every yes/no answer of the Q&A tick moved across 0.7. The choices sit at one half and do not move.
    assert qa["crossed_yes_above"] == plan[1].types["noul"] == 12


@pytest.mark.parametrize(
    "status, headers, kind, backoff_s",
    [
        (429, {"retry-after-ms": "30"}, "rate_limit", 0.03),
        (429, {}, "rate_limit", 2.0),
        (429, {"retry-after": "7"}, "rate_limit", 7.0),
        (529, {}, "overloaded", 2.0),
    ],
)
async def test_http_429_and_529_through_the_real_client(
    status: int, headers: dict[str, str], kind: str, backoff_s: float
) -> None:
    refuse = httpx2.Response(status, json={"detail": "slow down"}, headers=headers)
    wire = Wire(status_for=lambda number: refuse if number == 3 else None)
    client = sdk_client(wire)
    clock_waits: list[float] = []

    async def sleep(seconds: float) -> None:
        clock_waits.append(seconds)

    plan = small_plan(sizes=(3,), repeats=4)
    try:
        runner = await asyncio.wait_for(run_measurements(client, plan, timeout_s=5.0, sleep=sleep), timeout=30)
    finally:
        await client.aclose()

    assert clock_waits == [pytest.approx(backoff_s)]
    assert len(wire.requests) == 13, "twelve planned requests and the one retry"
    (event,) = runner.events
    assert (event.kind, event.after_requests, event.waited, event.retry_ok) == (kind, 2, True, True)
    assert event.request == "size-3" and event.backoff_s == pytest.approx(backoff_s)
    report = report_of(runner, plan)
    assert report["rate_limit"]["seen"] is True and report["rate_limit"]["events"][0]["kind"] == kind
    assert report["latency_by_size"][0]["answered"] == 4 and report["latency_by_size"][0]["sent"] == 5
    assert report["requests_failed"] == 1
    assert f"HTTP {status}" in format_table(report)


async def test_http_429_that_does_not_go_away_stops_each_measurement_after_two_requests() -> None:
    refuse = httpx2.Response(429, json={"detail": "slow down"}, headers={"retry-after-ms": "500"})
    wire = Wire(status_for=lambda number: refuse)
    client = sdk_client(wire)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    plan = small_plan(sizes=(3, 12), repeats=8)
    try:
        runner = await asyncio.wait_for(run_measurements(client, plan, timeout_s=5.0, sleep=sleep), timeout=30)
    finally:
        await client.aclose()
    # Four measurements, two requests each instead of eight, and a wait before every request but the first.
    assert len(wire.requests) == 8
    assert waits == [0.5] * 7
    assert all(result.stopped and len(result.samples) == 2 for result in runner.results)
    assert len(runner.events) == 4 and all(event.retry_ok is False for event in runner.events)


# ============================================================================== the command


class Terminal:
    """A stand-in for standard input that says whether a person is there."""

    def __init__(self, interactive: bool) -> None:
        self.interactive = interactive

    def isatty(self) -> bool:
        return self.interactive

    def readline(self) -> str:
        raise AssertionError("the command must ask through input(), and only on a terminal")


class Stage:
    """Everything a command test needs: an empty working folder, a key, a wire, and what the person types."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        self.monkeypatch = monkeypatch
        self.folder = tmp_path
        self.capsys = capsys
        self.wire = Wire()
        self.made = 0
        self.prompts: list[str] = []
        self.sent_before_prompt: list[int] = []
        """How many requests had reached the wire each time the question was asked."""
        self.seen_before_prompt = ""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("TYPESAFE_API_KEY", MARKER_KEY)
        monkeypatch.delenv("TYPESAFE_BASE_URL", raising=False)
        monkeypatch.setattr(measure, "_make_client", self._make)
        self.person(None, terminal=False)

    def _make(self, deck: Any, settings: Any) -> Any:
        import os

        self.made += 1
        return SdkJev(
            api_key=os.environ["TYPESAFE_API_KEY"],
            model=settings.jev.model,
            base_url="https://api.example.test",
            transport=httpx2.MockTransport(self.wire),
        )

    def person(self, reply: str | BaseException | None, *, terminal: bool = True) -> None:
        """What the person at the keyboard does. None means that asking is a test failure."""

        def fake_input(prompt: str = "") -> str:
            self.prompts.append(prompt)
            self.sent_before_prompt.append(len(self.wire.requests))
            self.seen_before_prompt = self.capsys.readouterr().out
            if reply is None:
                raise AssertionError("the command asked although it must not")
            if isinstance(reply, BaseException):
                raise reply
            return reply

        self.monkeypatch.setattr(builtins, "input", fake_input)
        self.monkeypatch.setattr(sys, "stdin", Terminal(terminal))

    def run(self, *options: str) -> tuple[int, str, str]:
        """Run `python -m director measure` with small defaults.

        Returns the exit code, the output and the error output.
        """
        argv = ["measure", "--deck", str(REAL_DECK), "--sizes", "5", "--repeats", "2", *options]
        code = main(argv)
        captured = self.capsys.readouterr()
        return code, self.seen_before_prompt + captured.out, captured.err

    def files(self) -> list[Path]:
        return sorted(self.folder.rglob("*.json"))


@pytest.fixture
def stage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Stage:
    return Stage(monkeypatch, tmp_path, capsys)


def test_command_with_yes_measures_prints_a_table_and_writes_the_file(stage: Stage) -> None:
    code, out, err = stage.run("--yes")
    assert code == 0, err
    assert stage.prompts == [], "--yes does not ask"
    assert len(stage.wire.requests) == 6  # 2 x 5 questions, 2 x talk tick, 2 x Q&A tick
    assert [len(body["questions"]) for body in stage.wire.bodies][:2] == [5, 5]

    assert "This will send 6 requests to https://api.example.test, one after another, with the model jev-latest." in out
    assert "Nothing else is sent." in out
    headings = ("1. Latency against the number of questions", "2. Repeatability", "3. The real tick", "4. Rate limits")
    for heading in headings:
        assert heading in out
    assert "Model that answered: jev-1.13.0." in out
    assert "SIMULATED" not in out

    (path,) = stage.files()
    assert path.parent == stage.folder / "bench-results"
    assert re.fullmatch(r"measure-\d{8}T\d{6}Z\.json", path.name)
    assert f"Every measurement is in bench-results/{path.name}." in out
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["requests_sent"] == 6 and report["requests_answered"] == 6
    assert report["models_reported"] == ["jev-1.13.0"] and report["model_asked"] == "jev-latest"
    assert report["host"] == "https://api.example.test"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", report["date_utc"])
    assert report["arguments"] == {
        "sizes": [5],
        "repeats": 2,
        "max_requests": 500,
        "timeout_s": 10.0,
        "deck": str(REAL_DECK),
        "settings": None,
    }
    assert report["settings"]["jev"]["price_per_million_input_tokens_usd"] == 0.042
    assert report["settings"]["thresholds"]["yes_above"] == 0.7
    assert [m["key"] for m in report["measurements"]] == ["size-5", "tick-talk", "tick-qa"]
    samples = [s for m in report["measurements"] for s in m["samples"]]
    assert len(samples) == 6 and [s["seq"] for s in samples] == [1, 2, 3, 4, 5, 6]
    assert all(s["ok"] and s["latency_ms"] > 0 and s["input_tokens"] > 0 and s["values"] for s in samples)
    assert report["measurements"][1]["request"]["questions"] == stage.wire.bodies[2]["questions"]
    deck = load_deck(REAL_DECK)
    assert report["passage"]["slide"] == measure.busiest_slide(deck).id
    assert report["real_tick"][0]["questions"] == len(stage.wire.bodies[2]["questions"])
    assert report["real_tick"][0]["session_cost_usd"] > 0


def test_the_key_never_appears_in_the_output_or_in_the_file(stage: Stage) -> None:
    code, out, err = stage.run("--yes")
    assert code == 0
    sent = stage.wire.requests[0].headers.get("authorization", "")
    assert MARKER_KEY in sent, "the test only means something when the key really went out on the wire"
    (path,) = stage.files()
    text = path.read_text(encoding="utf-8")
    for place in (out, err, text):
        assert MARKER_KEY not in place
        assert "Bearer" not in place and "authorization" not in place.lower()


def test_a_key_in_an_error_message_is_removed_from_the_output_and_the_file(stage: Stage) -> None:
    leak = JevError(f"The server echoed {MARKER_KEY} back.", kind="timeout")
    client = Scripted([leak, leak, leak])
    stage.monkeypatch.setattr(measure, "_make_client", lambda deck, settings: client)
    code, out, err = stage.run("--yes")
    assert code == 1, "failed requests make the run incomplete"
    assert "Some measurements are incomplete." in out
    (path,) = stage.files()
    for place in (out, err, path.read_text(encoding="utf-8")):
        assert MARKER_KEY not in place
    assert "[the API key was removed here]" in out
    assert client.closed == 1


@pytest.mark.parametrize("reply", ["y", "Y", "yes", " YES "])
def test_command_asks_on_a_terminal_and_sends_after_a_yes(stage: Stage, reply: str) -> None:
    stage.person(reply)
    code, out, _err = stage.run()
    assert code == 0
    assert stage.prompts == ["Send these requests? [y/N] "]
    assert stage.sent_before_prompt == [0], "nothing reached the wire before the person said yes"
    assert len(stage.wire.requests) == 6
    # Everything a person needs to decide was on screen before the question was asked.
    before = stage.seen_before_prompt
    assert "This will send 6 requests to https://api.example.test" in before
    assert "with the model jev-latest" in before
    assert "input tokens, about $" in before and "$0.042 per million input tokens" in before
    assert "a passage of 30 words (12 seconds of speech)" in before
    assert "the practice run-through" in before or "the speaker notes" in before
    assert "talking points" in before and "Nothing else is sent." in before
    passage = json.loads(stage.files()[0].read_text(encoding="utf-8"))["measurements"][0]["request"]["state"]
    assert f'The words sent as just said: "{passage["just_said"]}"' in before
    assert measure.compression_sentence(measure.body_compression()) in before, "compression is said before the question"
    assert "Measurements of Jev" not in before and "Measurements of Jev" in out


@pytest.mark.parametrize("reply", ["", "n", "N", "no", "maybe", "yy", "ja", EOFError(), KeyboardInterrupt()])
def test_command_sends_nothing_without_a_clear_yes(stage: Stage, reply: Any) -> None:
    stage.person(reply)
    code, out, _err = stage.run()
    assert code == 1
    assert len(stage.prompts) == 1
    assert stage.wire.requests == []
    assert "Nothing was sent." in out
    assert stage.files() == []


def test_command_refuses_without_a_terminal_and_without_yes(stage: Stage) -> None:
    stage.person(None, terminal=False)
    code, out, err = stage.run()
    assert code == 2
    assert stage.prompts == [] and stage.wire.requests == [] and stage.files() == []
    assert "Nothing was sent." in err and "--yes" in err and "terminal" in err
    assert "This will send 6 requests" in out, "the plan is still shown, so the person knows what --yes would send"


def test_command_without_a_key_says_how_to_set_it_and_sends_nothing(stage: Stage) -> None:
    stage.monkeypatch.delenv("TYPESAFE_API_KEY")
    stage.person("y")
    code, out, err = stage.run("--yes")
    assert code == 2
    assert stage.made == 0 and stage.wire.requests == [] and stage.prompts == [] and stage.files() == []
    assert "TYPESAFE_API_KEY" in err and ".env" in err and "environment variable" in err
    assert str(stage.folder) in err, "the message names the folder the .env file belongs in"
    assert "Nothing was sent, because no API key was found. The environment variable TYPESAFE_API_KEY is not set." in err
    assert f"There is no file named .env in this folder ({stage.folder})." in err
    assert "The key goes into a line TYPESAFE_API_KEY=<your key> in a file named .env in this folder" in err
    assert out == ""


def test_command_with_a_key_file_that_holds_the_key_alone_says_so_and_shows_none_of_it(stage: Stage) -> None:
    """The mistake that is easiest to make: the key pasted into `.env` without the name in front."""
    stage.monkeypatch.delenv("TYPESAFE_API_KEY")
    (stage.folder / ".env").write_text(f"{MARKER_KEY}\n", encoding="utf-8")
    code, out, err = stage.run("--yes")
    assert code == 2
    assert stage.made == 0 and stage.wire.requests == [] and stage.prompts == [] and stage.files() == []
    assert "Nothing was sent, because no API key was found." in err
    assert f"The file .env in this folder ({stage.folder}) was read, and no line in it starts with TYPESAFE_API_KEY=." in err
    assert "Line 1 does not start with a name and an equals sign. If that line is the key, write TYPESAFE_API_KEY= " in err
    assert MARKER_KEY not in out + err and out == ""


def test_command_with_a_key_file_whose_line_has_no_key_names_the_line(stage: Stage) -> None:
    stage.monkeypatch.delenv("TYPESAFE_API_KEY")
    (stage.folder / ".env").write_text(f"# the key\nTYPESAFE_API_KEY=\n{MARKER_KEY}\n", encoding="utf-8")
    code, out, err = stage.run("--yes")
    assert code == 2 and stage.made == 0 and stage.wire.requests == []
    assert "Its line 2 has TYPESAFE_API_KEY= with no key after the equals sign. The key belongs on that same line." in err
    assert MARKER_KEY not in out + err


def test_an_empty_key_in_the_environment_does_not_hide_the_key_in_the_file(stage: Stage) -> None:
    stage.monkeypatch.setenv("TYPESAFE_API_KEY", "")
    (stage.folder / ".env").write_text(f"TYPESAFE_API_KEY={MARKER_KEY}\n", encoding="utf-8")
    code, out, err = stage.run("--yes")
    assert code == 0
    assert MARKER_KEY in stage.wire.requests[0].headers["authorization"]
    assert MARKER_KEY not in out + err


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_key_counts_as_no_key(stage: Stage, blank: str) -> None:
    stage.monkeypatch.setenv("TYPESAFE_API_KEY", blank)
    code, _out, err = stage.run("--yes")
    assert code == 2 and stage.made == 0 and "TYPESAFE_API_KEY" in err


def test_command_reads_the_key_from_a_env_file_in_this_folder(stage: Stage) -> None:
    # Deleting through monkeypatch first makes it restore the variable after the test, whatever the command sets.
    stage.monkeypatch.delenv("TYPESAFE_API_KEY")
    (stage.folder / ".env").write_text(f"# local\nTYPESAFE_API_KEY={MARKER_KEY}\n", encoding="utf-8")
    code, out, err = stage.run("--yes")
    assert code == 0
    assert MARKER_KEY in stage.wire.requests[0].headers["authorization"]
    (path,) = stage.files()
    for place in (out, err, path.read_text(encoding="utf-8")):
        assert MARKER_KEY not in place


def test_command_refuses_a_plan_above_the_cap(stage: Stage) -> None:
    code, out, err = stage.run("--yes", "--max-requests", "5")
    assert code == 2
    assert stage.wire.requests == [] and stage.made == 0 and stage.files() == []
    assert "6 requests" in err and "--max-requests allows 5" in err and "Nothing was sent." in err
    assert out == ""

    code, _out, _err = stage.run("--yes", "--max-requests", "6")
    assert code == 0 and len(stage.wire.requests) == 6, "a plan of exactly the cap is allowed"


def test_default_plan_fits_the_default_cap_and_is_what_the_task_describes(stage: Stage) -> None:
    code = main(["measure", "--deck", str(REAL_DECK), "--yes"])
    out = stage.capsys.readouterr().out
    assert code == 0
    # Four sizes and the real tick in two modes, eight times each.
    assert "This will send 48 requests" in out
    assert [len(body["questions"]) for body in stage.wire.bodies[:32:8]] == [10, 30, 60, 100]
    assert len(stage.wire.requests) == 48


@pytest.mark.parametrize(
    "options, word",
    [
        (("--sizes", "ten"), "--sizes"),
        (("--sizes", "0"), "--sizes"),
        (("--sizes", ","), "--sizes"),
        (("--repeats", "0"), "--repeats"),
        (("--max-requests", "0"), "--max-requests"),
        (("--timeout", "0"), "--timeout"),
        (("--timeout", "nan"), "--timeout"),
        (("--deck", "no-such-folder"), "no-such-folder"),
        (("--settings", "no-such-file.toml"), "no-such-file.toml"),
    ],
)
def test_command_refuses_options_it_cannot_use(stage: Stage, options: tuple[str, ...], word: str) -> None:
    code, _out, err = stage.run("--yes", *options)
    assert code == 2
    assert word in err and "Traceback" not in err
    assert stage.wire.requests == [] and stage.made == 0 and stage.files() == []


def test_command_writes_to_the_path_it_is_given(stage: Stage) -> None:
    target = stage.folder / "results" / "nested" / "phase0.json"
    code, out, _err = stage.run("--yes", "--out", str(target))
    assert code == 0
    assert target.is_file() and json.loads(target.read_text(encoding="utf-8"))["requests_sent"] == 6
    assert str(target) in out
    assert not (stage.folder / "bench-results").exists()


def test_command_uses_the_settings_file_it_is_given(stage: Stage) -> None:
    settings = stage.folder / "mine.toml"
    settings.write_text(
        '[jev]\nmodel = "jev-preview"\nprice_per_million_input_tokens_usd = 1.5\n[tick]\nfloor_s = 1.0\n',
        encoding="utf-8",
    )
    code, out, _err = stage.run("--yes", "--settings", str(settings))
    assert code == 0
    assert "with the model jev-preview" in out and "$1.5 per million input tokens" in out
    assert all(body["model"] == "jev-preview" for body in stage.wire.bodies)
    (path,) = stage.files()
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["settings"]["tick"]["floor_s"] == 1.0 and report["model_asked"] == "jev-preview"
    talk = report["real_tick"][0]
    assert talk["tick_every_s"] == pytest.approx(max(talk["median_ms"] / 1000, 1.0))
    assert talk["cost_per_tick_usd"] == pytest.approx(talk["input_tokens"] * 1.5 / 1_000_000)


def test_command_reports_a_rate_limit_and_keeps_the_rest(stage: Stage) -> None:
    refuse = httpx2.Response(429, json={"detail": "slow down"}, headers={"retry-after-ms": "20"})
    stage.wire.status_for = lambda number: refuse if number == 2 else None
    code, out, _err = stage.run("--yes")
    assert code == 1, "a failed request makes the run incomplete, and the exit code says so"
    assert len(stage.wire.requests) == 7
    assert "A rate limit answer (HTTP 429) came after 1 request in" in out
    assert "waited 0.02 seconds and tried once more. That request was answered." in out
    assert "Waiting 0.02 seconds because TypeSafe asked for a slower pace." in out
    assert "Every measurement is complete, but 1 request failed on the way and was sent again." in out
    assert "itself included), during 5 questions." in out, "the measurement is named in words, not by its key"
    assert "  5 questions: 1 request failed. TypeSafe turned the request down because the rate limit was reached" in out
    assert "Some measurements are incomplete." not in out
    (path,) = stage.files()
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["rate_limit"]["seen"] is True
    assert report["rate_limit"]["events"][0]["after_requests"] == 1
    assert report["requests_failed"] == 1 and report["requests_answered"] == 6
    retried = [s for m in report["measurements"] for s in m["samples"] if s["retry"]]
    assert len(retried) == 1 and retried[0]["ok"] is True


def test_command_stops_on_an_overload_that_does_not_go_away(stage: Stage) -> None:
    refuse = httpx2.Response(529, json={"detail": "busy"}, headers={"retry-after-ms": "10"})
    stage.wire.status_for = lambda number: refuse
    stage.monkeypatch.setattr(measure, "DEFAULT_BACKOFF_S", 0.01)
    stage.monkeypatch.setattr("director.jev.OVERLOADED_BACKOFF_S", 0.01)
    code, out, _err = stage.run("--yes", "--repeats", "8")
    assert code == 1
    assert len(stage.wire.requests) == 6, "three measurements, two requests each, not twenty-four"
    assert out.count("An answer that TypeSafe was overloaded (HTTP 529)") == 3
    assert "Some measurements are incomplete." in out
    (path,) = stage.files()
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["requests_answered"] == 0 and len(report["rate_limit"]["events"]) == 3


def test_command_keeps_what_was_measured_when_it_is_interrupted(stage: Stage) -> None:
    client = Scripted([ok(100.0), ok(120.0), ok(140.0), KeyboardInterrupt()])
    stage.monkeypatch.setattr(measure, "_make_client", lambda deck, settings: client)
    code, out, _err = stage.run("--yes")
    assert code == 1
    assert "The run was interrupted." in out
    (path,) = stage.files()
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["interrupted"] is True and report["requests_answered"] == 3
    assert report["latency_by_size"][0]["median_ms"] == 110.0


def test_command_labels_a_simulated_client_everywhere(stage: Stage) -> None:
    stage.monkeypatch.setattr(measure, "_make_client", lambda deck, settings: SimulatedJev(deck))
    code, out, _err = stage.run("--yes")
    assert code == 0
    assert out.count("SIMULATED") >= 2, "once in the plan and once above the table"
    assert "https://api.typesafe.ai" not in out and "this computer" in out
    (path,) = stage.files()
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["simulated"] is True and report["models_reported"] == ["simulated"]


def test_command_closes_the_client_when_the_person_says_no(stage: Stage) -> None:
    client = Scripted([])
    stage.monkeypatch.setattr(measure, "_make_client", lambda deck, settings: client)
    stage.person("n")
    code, _out, _err = stage.run()
    assert code == 1 and client.calls == [] and client.closed == 1


def test_measure_is_listed_on_the_command_line() -> None:
    from director.__main__ import build_parser

    args = build_parser().parse_args(["measure"])
    assert args.run is measure.cmd_measure
    assert (args.sizes, args.repeats, args.out, args.max_requests, args.yes) == ("10,30,60,100", 8, None, 500, False)
    assert args.deck == "deck" and args.settings is None and args.timeout == 10.0


# ======================================================================= the key in messages


def test_scrub_removes_the_key_in_every_form_a_message_or_a_file_may_hold_it() -> None:
    key = 'tsk-ünï/"code"+1=2&x'
    forms = [
        key,
        repr(key)[1:-1],
        repr(key.encode("utf-8"))[2:-1],
        json.dumps(key)[1:-1],
        json.dumps(key, ensure_ascii=False)[1:-1],
        measure.quote(key, safe=""),
        measure.quote_plus(key, safe=""),
    ]
    for form in forms:
        cleaned = measure._scrub(f"before {form} after", key)
        assert cleaned == f"before {measure.REMOVED} after", form
    assert measure._scrub("nothing here", key) == "nothing here"
    assert measure._scrub(f"x {MARKER_KEY} y", "") == f"x {MARKER_KEY} y", "without a key there is nothing to remove"
    assert measure._scrub(f"x {MARKER_KEY} y", f"  {MARKER_KEY}\n") == f"x {measure.REMOVED} y"


async def test_the_runner_removes_the_key_from_an_error_message_before_it_keeps_it() -> None:
    # The kind of message an HTTP library builds from a request: the address with a query, and the headers as bytes.
    built = (
        f"Client error for url 'https://proxy.example.test/v1/systemone?key={measure.quote(MARKER_KEY, safe='')}' "
        f"with headers {{b'authorization': b'Bearer {MARKER_KEY}'}}"
    )
    script = [JevError(built, kind="http"), ok()]
    clock = FakeClock()
    runner = await run_measurements(
        Scripted(script, clock), [planned(repeats=2)], sleep=clock.sleep, now=clock.now, secret=MARKER_KEY
    )
    failed = runner.results[0].samples[0]
    assert MARKER_KEY not in failed.error and measure.quote(MARKER_KEY, safe="") not in failed.error
    assert failed.error.count(measure.REMOVED) == 2
    report = report_of(runner, [planned(repeats=2)])
    assert MARKER_KEY not in json.dumps(report) and MARKER_KEY not in format_table(report)
    assert measure.REMOVED in format_table(report), "the failure is still reported, without the key"


def test_a_key_built_into_an_http_error_never_reaches_the_terminal_or_the_file(stage: Stage) -> None:
    escaped = measure.quote(MARKER_KEY, safe="")
    leaks = [
        JevError(f"GET https://api.example.test/?api_key={escaped} failed", kind="connection"),
        JevError(f"headers: {{'Authorization': 'Bearer {MARKER_KEY}'}}", kind="http"),
        JevError(f'{{"detail": "bad key \\"{MARKER_KEY}\\""}}', kind="auth"),
    ]
    client = Scripted(leaks)
    stage.monkeypatch.setattr(measure, "_make_client", lambda deck, settings: client)
    code, out, err = stage.run("--yes")
    assert code == 1
    (path,) = stage.files()
    text = path.read_text(encoding="utf-8")
    for place in (out, err, text):
        assert MARKER_KEY not in place and escaped not in place
    assert out.count(measure.REMOVED) >= 3, "each leaking failure is shown, with the key cut out"
    assert len(client.calls) == 3, "the third failure was an auth failure, and nothing was sent after it"


# ============================================================================ compression


def test_body_compression_is_what_the_sdk_resolves_on_this_computer(monkeypatch: pytest.MonkeyPatch) -> None:
    from typesafe_sdk._core import compression as sdk_compression

    info = measure.body_compression()
    assert info["known"] is True
    assert info["encoding"] == sdk_compression.resolve_compression(None)
    assert info["min_body_bytes"] == 1024
    assert info["python"] == ".".join(str(part) for part in sys.version_info[:3])
    import typesafe_sdk

    assert info["sdk_version"] == typesafe_sdk.__version__

    monkeypatch.setattr(sdk_compression, "COMPRESSORS", {})
    without = measure.body_compression()
    assert without["known"] is True and without["encoding"] is None
    sentence = measure.compression_sentence(without)
    assert sentence.startswith("This computer sends request bodies uncompressed")
    assert "3.14" in sentence and "backports.zstd" in sentence and "—" not in sentence

    monkeypatch.setattr(sdk_compression, "COMPRESSORS", {"zstd": lambda data: data})
    with_zstd = measure.body_compression()
    assert with_zstd["encoding"] == "zstd"
    assert measure.compression_sentence(with_zstd).startswith(
        "This computer compresses every request body of 1,024 bytes or more with zstd"
    )


def test_body_compression_claims_nothing_when_the_sdk_cannot_be_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    from typesafe_sdk._core import compression as sdk_compression

    def broken(_option: Any) -> Any:
        raise RuntimeError("moved")

    monkeypatch.setattr(sdk_compression, "resolve_compression", broken)
    info = measure.body_compression()
    assert info["known"] is False and info["encoding"] is None
    assert "could not be found out" in measure.compression_sentence(info)


def test_the_compression_sentence_is_in_the_plan_the_table_and_the_file_and_matches_the_wire(stage: Stage) -> None:
    code, out, _err = stage.run("--yes")
    assert code == 0
    info = measure.body_compression()
    sentence = measure.compression_sentence(info)
    assert out.count(sentence) == 2, "once in the plan and once above the table"
    (path,) = stage.files()
    stored = json.loads(path.read_text(encoding="utf-8"))["request_compression"]
    assert stored["encoding"] == info["encoding"] and stored["sentence"] == sentence and stored["known"] is True
    # The claim is about what really went out: every request of this run is larger than the threshold.
    encodings = {request.headers.get("content-encoding") for request in stage.wire.requests}
    assert all(len(json.dumps(body)) >= 1024 for body in stage.wire.bodies)
    assert encodings == {info["encoding"]}


def test_a_simulated_run_says_nothing_about_compression_on_screen(stage: Stage) -> None:
    stage.monkeypatch.setattr(measure, "_make_client", lambda deck, settings: SimulatedJev(deck))
    code, out, _err = stage.run("--yes")
    assert code == 0
    assert "request bod" not in out, "nothing leaves this computer, so compression does not matter"
    (path,) = stage.files()
    assert "request_compression" in json.loads(path.read_text(encoding="utf-8"))


def test_a_failed_request_is_listed_with_its_reason() -> None:
    plan = [planned(repeats=3)]
    report = report_of(asyncio.run(_run_one(plan)), plan)
    table = format_table(report)
    assert "Failed requests" in table
    assert "tick-talk: 2 requests failed. Jev did not answer within 10 seconds." in table
    clean = format_table(report_of(asyncio.run(_run_one(plan, failures=0)), plan))
    assert "No request failed." in clean


async def _run_one(plan: Sequence[PlannedRequest], failures: int = 2) -> Runner:
    timeout = JevError("Jev did not answer within 10 seconds.", kind="timeout")
    runner, _client, _clock = await run_script([timeout] * failures + [ok()] * 3, plan)
    return runner


def test_request_logs_are_held_back_during_a_measurement_unless_verbose(
    stage: Stage, caplog: pytest.LogCaptureFixture
) -> None:
    before = {name: logging.getLogger(name).level for name in measure.QUIET_LOGGERS}
    caplog.set_level(logging.INFO)
    code, out, _err = stage.run("--yes")
    assert code == 0 and "Measurements of Jev" in out
    assert not [r for r in caplog.records if r.name.split(".")[0] in measure.QUIET_LOGGERS]
    assert {name: logging.getLogger(name).level for name in measure.QUIET_LOGGERS} == before, "levels are restored"

    caplog.clear()
    assert main(["--verbose", "measure", "--deck", str(REAL_DECK), "--sizes", "5", "--repeats", "1", "--yes"]) == 0
    assert [r for r in caplog.records if r.name.split(".")[0] in measure.QUIET_LOGGERS], "--verbose shows every request"
    assert all(MARKER_KEY not in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "host, warned",
    [
        ("http://proxy.example.test:8080", True),
        ("http://127.0.0.1:8799", False),
        ("http://localhost:8799", False),
        ("https://api.typesafe.ai", False),
        ("TypeSafe's own address", False),
    ],
)
def test_the_plan_warns_when_the_key_would_travel_unencrypted(host: str, warned: bool) -> None:
    text = format_plan(small_plan(sizes=(3,), repeats=1), settings=make_settings(), passage=small_passage(), host=host)
    assert ("not an encrypted address" in text) is warned
