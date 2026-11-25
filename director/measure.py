"""Phase 0: the measurements that decide how the loop is tuned. `python -m director measure`.

The command times real requests to Jev, so it needs an API key, and it asks before it sends
anything. It measures four things on the real deck, with a realistic state: the last seconds
of speech on the slide with the most talking points, taken from the practice run-through
(`deck/rehearsal.json`) when that file exists and from the speaker notes otherwise.

1. Latency against the number of questions. For each size N, one request with N questions is
   sent `repeats` times, strictly one after another. The questions are the talk-mode tick for
   that slide, cut to N or filled up to N (see `questions_of_size`).
2. Repeatability. The same request sent `repeats` times: how far each answer moves between
   repeats, and how many answers cross a threshold the rules use.
3. The real tick. The exact request the director sends for that slide in talk mode and in Q&A
   mode: latency, input tokens, the cost of one tick and of a 45 minute session.
4. Rate limits. What was seen, after how many requests and at what pace.

Measurements 2 and 3 share their requests: the request that is repeated is the real tick, so
repeatability is measured on the very questions the rules read, and nothing is sent twice.

The measuring functions (`Runner`, `run_measurements`, the summaries) take any
`director.types.JevClient`, so they can be tested offline. The command (`cmd_measure`) is a
thin layer on top: it checks the key, prints the plan, asks, runs, prints a table and writes a
JSON file. The key is never printed or stored, and neither is any request header. Error
messages are cleaned of the key before they are kept, printed or written (`_scrub`), in case a
client or an HTTP library built one from the request.

Nothing is sent before the person said yes: the plan is built and printed from the deck alone,
the client is only constructed (which opens no connection), and the first request is the first
`JevClient.ask` of `Runner.run_plan`, which runs after the question was answered or --yes given.

The plan and the table also say whether this computer compresses request bodies (the TypeSafe
SDK does so with zstd from Python 3.14 on, or earlier with the backports.zstd package), because
that changes what a latency means; `body_compression` asks the SDK rather than guessing.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import logging
import math
import os
import platform
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence
from urllib.parse import quote, quote_plus, urlsplit

from . import keys
from .config import Settings, SettingsError, load_settings, settings_to_dict
from .questions import build_questions, build_state
from .types import Deck, JevClient, JevError, Slide

__all__ = [
    "MeasureError",
    "Passage",
    "PlannedRequest",
    "Sample",
    "RateLimitEvent",
    "MeasurementResult",
    "Runner",
    "run_measurements",
    "percentile",
    "latency_summary",
    "repeatability",
    "tick_cost",
    "answer_values",
    "pick_passage",
    "questions_of_size",
    "build_plan",
    "estimate_tokens",
    "build_report",
    "format_plan",
    "format_table",
    "default_out_path",
    "write_report",
    "parse_sizes",
    "body_compression",
    "compression_sentence",
    "register",
    "cmd_measure",
]

KEY_NAME = "TYPESAFE_API_KEY"
"""The environment variable that holds the API key. Only its name is ever shown."""

DEFAULT_SIZES = "10,30,60,100"
DEFAULT_REPEATS = 8
DEFAULT_MAX_REQUESTS = 500
DEFAULT_TIMEOUT_S = 10.0
"""How long a measured request may take. It is longer than `tick.timeout_s` on purpose: the live
loop drops a slow answer, but a measurement has to see how slow it was."""

MAX_SIZE = 1000
"""The largest number of questions one measured request may hold."""
SESSION_MINUTES = 45.0
"""The length of the talk the cost projection is made for."""
DEFAULT_WPM = 150.0
"""The speaking pace assumed when the practice run-through does not give one."""
DEFAULT_BACKOFF_S = 2.0
"""The wait after a rate limit or overload answer that does not say how long to wait."""
MAX_BACKOFF_S = 60.0
"""The longest wait this command accepts from a client. Nobody watches a terminal for longer."""
FAILURES_IN_A_ROW = 3
"""After this many failed requests in a row a measurement stops: repeating a broken request teaches nothing."""
LIMIT_KINDS = ("rate_limit", "overloaded")
"""The kinds of `JevError` that mean "slow down"."""

REHEARSAL_FILE = "rehearsal.json"
SLIDES_FILE = "slides.json"

GROUP_TICK = "tick"
GROUP_OTHER_POINTS = "other_points"
GROUP_BLOCKS = "blocks"
GROUP_COPIES = "copies"
GROUP_WORDS = {
    GROUP_TICK: "from the talk-mode tick for this slide",
    GROUP_OTHER_POINTS: "coverage scores for talking points of other slides",
    GROUP_BLOCKS: "yes/no questions about the topics of prepared blocks",
    GROUP_COPIES: "copies of the questions above under new names",
}
"""Where the questions of a sized request come from, in the order they are taken."""

Sleep = Callable[[float], Awaitable[None]]
Now = Callable[[], float]


class MeasureError(ValueError):
    """The measurement cannot be planned: a bad option, or a deck without anything to say.

    The message is for a person.
    """


# ------------------------------------------------------------------------------ statistics


def percentile(values: Sequence[float], q: float) -> float:
    """The `q`-th percentile of `values`, with `q` from 0 to 100.

    The method is linear interpolation between the two nearest values: the sorted values sit
    at the positions 0 to n-1, the percentile sits at position q/100 * (n-1), and a position
    between two values gives a point on the line between them. This is the method numpy calls
    "linear" and spreadsheets call PERCENTILE.INC. With one value every percentile is that value.

    Raises `ValueError` for an empty sequence, a `q` outside 0 to 100 or a value that is not finite.
    """
    if not values:
        raise ValueError("A percentile needs at least one value.")
    if not isinstance(q, (int, float)) or isinstance(q, bool) or not 0.0 <= q <= 100.0:
        raise ValueError("A percentile is asked for with a number from 0 to 100.")
    ordered = sorted(float(v) for v in values)
    if not all(math.isfinite(v) for v in ordered):
        raise ValueError("A percentile needs finite values.")
    position = q / 100.0 * (len(ordered) - 1)
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    share = position - low
    if share == 0.0 or ordered[low] == ordered[high]:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * share


def answer_values(answers: Mapping[str, Any]) -> dict[str, float]:
    """The numbers the rules would read from raw answers, by name, for comparing repeats.

    A Noul gives its probability. A Score gives coverage from 0 to 1: its score divided by its
    top level. A Choice gives one number per option, the option's probability, under the name
    `<question>[<option>]`. An answer that cannot be read is left out, never filled in.
    """
    values: dict[str, float] = {}
    if not isinstance(answers, Mapping):
        return values
    for name, answer in answers.items():
        if not isinstance(answer, Mapping):
            continue
        kind = answer.get("type")
        if kind == "noul":
            number = _finite(answer.get("noul"))
            if number is not None:
                values[str(name)] = number
        elif kind == "score":
            number = _finite(answer.get("score"))
            levels = answer.get("probabilities")
            top = len(levels) - 1 if isinstance(levels, Mapping) and len(levels) > 1 else keys.TOP_LEVEL
            if number is not None and top > 0:
                values[str(name)] = min(1.0, max(0.0, number / top))
        elif kind == "choice":
            options = answer.get("probabilities")
            if isinstance(options, Mapping):
                for option, probability in options.items():
                    number = _finite(probability)
                    if number is not None:
                        values[f"{name}[{option}]"] = number
    return values


def _finite(value: Any) -> float | None:
    """A finite number as a float, or None. A JSON true is not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _kind_of(name: str, questions: Mapping[str, Any]) -> str:
    """The type of the question a value belongs to: "noul", "score" or "choice"."""
    question = questions.get(name)
    if question is None and name.endswith("]") and "[" in name:
        question = questions.get(name[: name.rindex("[")])
    kind = question.get("type") if isinstance(question, Mapping) else None
    return kind if isinstance(kind, str) else ""


def latency_summary(samples: Sequence["Sample"], *, tick_timeout_s: float | None = None) -> dict[str, Any]:
    """Latency and input tokens over the answered requests of one measurement.

    `sent` counts every request, `answered` the ones that came back with answers. The latency
    is the one the client measured (`JevResult.latency_ms`): `min_ms`, `median_ms`, `p90_ms`
    and `max_ms` by the method of `percentile`, and `first_ms` for the first answered request,
    which shows whether later repeats were served faster than a fresh request. The input tokens
    are the ones the API reported: `input_tokens` is their median, with the smallest and the
    largest beside it. `slower_than_tick_timeout` counts answers the live loop would have dropped.
    With no answered request every number is None.
    """
    answered = [s for s in samples if s.ok and s.latency_ms is not None]
    latencies = [float(s.latency_ms) for s in answered if s.latency_ms is not None]
    tokens = [int(s.input_tokens) for s in answered if s.input_tokens is not None]
    summary: dict[str, Any] = {
        "sent": len(samples),
        "answered": len(answered),
        "failed": len(samples) - len(answered),
        "min_ms": None,
        "median_ms": None,
        "p90_ms": None,
        "max_ms": None,
        "first_ms": None,
        "input_tokens": None,
        "input_tokens_min": None,
        "input_tokens_max": None,
        "slower_than_tick_timeout": None,
    }
    if latencies:
        summary.update(
            min_ms=_r(min(latencies)),
            median_ms=_r(percentile(latencies, 50)),
            p90_ms=_r(percentile(latencies, 90)),
            max_ms=_r(max(latencies)),
            first_ms=_r(latencies[0]),
        )
        if tick_timeout_s is not None:
            summary["slower_than_tick_timeout"] = sum(1 for v in latencies if v > tick_timeout_s * 1000.0)
    if tokens:
        summary.update(
            input_tokens=_r(percentile(tokens, 50)), input_tokens_min=min(tokens), input_tokens_max=max(tokens)
        )
    return summary


def repeatability(
    samples: Sequence["Sample"],
    questions: Mapping[str, Any],
    *,
    no_below: float = 0.3,
    yes_above: float = 0.7,
    covered_at: float = 0.375,
) -> dict[str, Any]:
    """How far the answers to one request moved between its repeats.

    For every answer the spread is its largest value minus its smallest across the answered
    repeats (see `answer_values` for what the value of an answer is). The result holds the
    largest spread and the answer it belongs to, the median spread (by `percentile`), and how
    many answers crossed a threshold between repeats:

    - `crossed_yes_above`: at least one repeat was at or above `yes_above` and one was below it;
    - `crossed_no_below`: at least one repeat was at or below `no_below` and one was above it;
    - `crossed_covered_at`: the same for coverage scores and the `covered_at` setting, which is
      the threshold the rules apply to a Score. The first two are counted for yes/no and choice
      answers only, the third for Scores only;
    - `crossed_any`: answers that crossed at least one threshold that applies to them.

    An answer needs two repeats to have a spread. `compared` counts the answers that had one.
    With fewer than two answered repeats there is nothing to compare, and the numbers are None.
    """
    series: dict[str, list[float]] = {}
    answered = [s for s in samples if s.ok]
    for sample in answered:
        for name, value in sample.values.items():
            series.setdefault(name, []).append(value)

    per_answer: dict[str, dict[str, Any]] = {}
    spreads: list[float] = []
    crossed_no = crossed_yes = crossed_cov = crossed_any = 0
    largest_name = ""
    largest = -1.0
    for name, values in series.items():
        low, high = min(values), max(values)
        kind = _kind_of(name, questions)
        entry: dict[str, Any] = {"type": kind, "repeats": len(values), "min": low, "max": high, "spread": None}
        if len(values) >= 2:
            spread = high - low
            entry["spread"] = spread
            spreads.append(spread)
            if spread > largest:
                largest, largest_name = spread, name
            if kind == "score":
                crossed = [low < covered_at <= high]
                crossed_cov += crossed[0]
            else:
                crossed = [low <= no_below < high, low < yes_above <= high]
                crossed_no += crossed[0]
                crossed_yes += crossed[1]
            entry["crossed"] = any(crossed)
            crossed_any += any(crossed)
        per_answer[name] = entry

    compared = len(spreads)
    return {
        "repeats_answered": len(answered),
        "answers": len(series),
        "compared": compared,
        "largest_spread": largest if compared else None,
        "largest_spread_answer": largest_name if compared else "",
        "median_spread": percentile(spreads, 50) if compared else None,
        "crossed_no_below": crossed_no if compared else None,
        "crossed_yes_above": crossed_yes if compared else None,
        "crossed_covered_at": crossed_cov if compared else None,
        "crossed_any": crossed_any if compared else None,
        "thresholds": {"no_below": no_below, "yes_above": yes_above, "covered_at": covered_at},
        "per_answer": per_answer,
    }


def tick_cost(
    *,
    latency_ms: float,
    input_tokens: float,
    price_per_million_usd: float,
    floor_s: float,
    minutes: float = SESSION_MINUTES,
) -> dict[str, float]:
    """The cost of one tick, and of a session at the fastest pace the loop keeps.

    `cost_per_tick_usd` is input tokens times the price per million, divided by a million:
    output tokens are free. `tick_every_s` is the larger of `floor_s` and the latency in
    seconds: the loop starts a request `floor_s` after the last one started, or when that one
    has been answered, whichever comes later (`Director.run`). `ticks_in_session` is the
    session length divided by that, not rounded, and `session_cost_usd` is the two multiplied.
    It is an upper estimate: the live loop only asks when the transcript has changed, so a
    session costs this much only when someone speaks all the time.
    """
    if latency_ms < 0 or input_tokens < 0 or price_per_million_usd < 0 or floor_s < 0 or minutes < 0:
        raise ValueError("The cost of a tick is computed from numbers that are zero or more.")
    every_s = max(latency_ms / 1000.0, floor_s)
    if every_s <= 0:
        raise ValueError("One tick must take some time: the latency and the floor cannot both be zero.")
    per_tick = input_tokens * price_per_million_usd / 1_000_000.0
    ticks = minutes * 60.0 / every_s
    return {
        "cost_per_tick_usd": per_tick,
        "tick_every_s": every_s,
        "ticks_in_session": ticks,
        "session_cost_usd": per_tick * ticks,
        "session_minutes": minutes,
    }


def _r(value: float, digits: int = 3) -> float:
    """A measured number rounded for the report. Three decimals of a millisecond are more than the clock gives."""
    return round(float(value), digits)


# --------------------------------------------------------------------------------- the plan


@dataclass(frozen=True)
class Passage:
    """The stretch of speech that is sent as the state, and the slide it belongs to."""

    slide: str
    just_said: str
    """The last seconds of speech on the slide."""
    on_this_slide: str
    """Everything said on the slide up to the end of `just_said`, within the window's limit."""
    source: str
    """Where the words come from, in plain words, for the plan and the report."""
    seconds: float
    wpm: float


@dataclass(frozen=True)
class PlannedRequest:
    """One request of the plan, and how often it is sent."""

    key: str
    """`size-<n>`, `tick-talk` or `tick-qa`."""
    kind: str
    """`size` for measurement 1, `tick` for measurements 2 and 3."""
    title: str
    state: Mapping[str, Any]
    questions: Mapping[str, Mapping[str, Any]]
    repeats: int
    mix: Mapping[str, int] = field(default_factory=dict)
    """For a sized request: how many questions came from each group of `GROUP_WORDS`."""
    mode: str = ""
    """`talk` or `qa` for a real tick."""

    @property
    def types(self) -> dict[str, int]:
        """How many questions of each type the request holds, for example {"noul": 31, "score": 5}."""
        counts: dict[str, int] = {}
        for question in self.questions.values():
            kind = str(question.get("type", "")) if isinstance(question, Mapping) else ""
            counts[kind] = counts.get(kind, 0) + 1
        return counts


def busiest_slide(deck: Deck) -> Slide:
    """The slide with the most talking points: its tick is the largest request of the talk. The first one on a tie."""
    if not deck.slides:
        raise MeasureError("The deck has no slides, so there is nothing to measure.")
    return max(deck.slides, key=lambda slide: len(slide.points))


def pick_passage(deck: Deck, deck_dir: str | Path, settings: Settings, *, slide_id: str | None = None) -> Passage:
    """A realistic state for the slide with the most talking points (or for `slide_id`).

    The words come from the practice run-through, `rehearsal.json` in the deck folder, when it
    has a part for that slide, and from the slide's speaker notes in `slides.json` otherwise.
    `just_said` is the last `window.just_said_s` seconds of that slide's speech at the
    run-through's pace (150 words a minute when it gives none), at most
    `window.just_said_max_words` words. `on_this_slide` is the slide's speech up to the same
    point, at most `window.on_this_slide_max_words` words. That is the state near the end of a
    slide, the largest the loop sends for it, so the token counts are on the high side.

    Raises `MeasureError` when neither file has anything to say for the slide.
    """
    slide = deck.slide(slide_id) if slide_id is not None else busiest_slide(deck)
    folder = Path(deck_dir)
    wpm = DEFAULT_WPM
    words: list[str] = []
    source = ""

    rehearsal = _read_json(folder / REHEARSAL_FILE)
    if isinstance(rehearsal, Mapping):
        pace = _finite(rehearsal.get("wpm"))
        if pace is not None and pace > 0:
            wpm = pace
        parts = rehearsal.get("parts")
        for part in parts if isinstance(parts, list) else ():
            if isinstance(part, Mapping) and part.get("slide") == slide.id:
                say = part.get("say")
                sentences = [say] if isinstance(say, str) else say if isinstance(say, list) else []
                words = " ".join(s for s in sentences if isinstance(s, str)).split()
                if words:
                    source = f"the practice run-through ({folder / REHEARSAL_FILE})"
                    break

    if not words:
        outline = _read_json(folder / SLIDES_FILE)
        entries = outline.get("slides") if isinstance(outline, Mapping) else None
        for entry in entries if isinstance(entries, list) else ():
            if isinstance(entry, Mapping) and entry.get("id") == slide.id and isinstance(entry.get("notes"), str):
                words = entry["notes"].split()
                source = f"the speaker notes ({folder / SLIDES_FILE})"
                break

    if not words:
        raise MeasureError(
            f'There is nothing to say for the slide "{slide.id}": {folder / REHEARSAL_FILE} has no part for it '
            f"and {folder / SLIDES_FILE} has no speaker notes for it."
        )

    seconds = settings.window.just_said_s
    count = max(1, min(round(wpm * seconds / 60.0), settings.window.just_said_max_words))
    on_slide = words[-settings.window.on_this_slide_max_words :] if settings.window.on_this_slide_max_words > 0 else []
    return Passage(
        slide=slide.id,
        just_said=" ".join(words[-count:]),
        on_this_slide=" ".join(on_slide),
        source=source,
        seconds=seconds,
        wpm=wpm,
    )


def _read_json(path: Path) -> Any:
    """The content of a JSON file, or None when the file is missing or cannot be read as JSON."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def questions_of_size(deck: Deck, slide_id: str, size: int) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """Exactly `size` questions for a latency measurement, and where they came from.

    The questions are taken in this order until there are `size` of them:

    1. the talk-mode tick for the slide, in the order `build_questions` gives them (the three
       questions about the talk, a coverage Score per talking point, a "started" Noul per other slide);
    2. coverage Scores for the talking points of the other slides, in deck order;
    3. the yes/no questions about block topics that Q&A mode asks;
    4. copies of all of the above under new names (`<name>~2`, `<name>~3`, ...), for a deck
       that is too small to give `size` different questions.

    Every question is worded by `director.questions`, so the wording is the one the talk uses.
    The second value maps each group that was used (see `GROUP_WORDS`) to its number of questions.
    """
    if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= MAX_SIZE:
        raise MeasureError(f"A request can hold from 1 to {MAX_SIZE} questions, but {size!r} were asked for.")
    pool: list[tuple[str, dict[str, Any], str]] = []
    seen: set[str] = set()

    def add(items: Mapping[str, dict[str, Any]], group: str, prefix: str = "") -> None:
        for name, question in items.items():
            if name.startswith(prefix) and name not in seen:
                seen.add(name)
                pool.append((name, question, group))

    add(build_questions(deck=deck, on_screen=slide_id, mode="talk", covered=(), tick=0), GROUP_TICK)
    for other in deck.slides:
        if len(pool) >= size:
            break
        if other.id != slide_id and other.points:
            add(
                build_questions(deck=deck, on_screen=other.id, mode="talk", covered=(), tick=0),
                GROUP_OTHER_POINTS,
                keys.COVERED,
            )
    if len(pool) < size:
        add(build_questions(deck=deck, on_screen=slide_id, mode="qa", covered=(), tick=0), GROUP_BLOCKS, keys.ABOUT)

    originals = list(pool)
    round_number = 2
    while len(pool) < size:
        for name, question, _group in originals:
            if len(pool) >= size:
                break
            pool.append((f"{name}~{round_number}", question, GROUP_COPIES))
        round_number += 1

    chosen = pool[:size]
    mix: dict[str, int] = {}
    for _name, _question, group in chosen:
        mix[group] = mix.get(group, 0) + 1
    return {name: question for name, question, _group in chosen}, mix


def build_plan(
    deck: Deck,
    settings: Settings,
    passage: Passage,
    *,
    sizes: Sequence[int],
    repeats: int,
) -> tuple[PlannedRequest, ...]:
    """Every request of the run, in the order it is sent: one per size, then the real tick in talk and Q&A mode.

    The requests of the sizes all carry the same complete state, built from `passage`, so that
    only the number of questions differs between them. The two real ticks carry the state the
    loop sends with their questions: in Q&A mode that is the state without `on_this_slide`,
    which no Q&A question reads.
    """
    if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
        raise MeasureError(f"Every request is sent at least once, but --repeats was {repeats!r}.")
    slide = deck.slide(passage.slide)
    state = build_state(
        just_said=passage.just_said, on_this_slide=passage.on_this_slide, title=slide.title, topic=slide.topic
    )
    plan: list[PlannedRequest] = []
    for size in sizes:
        questions, mix = questions_of_size(deck, slide.id, size)
        plan.append(
            PlannedRequest(
                key=f"size-{size}",
                kind="size",
                title=f"{size} questions",
                state=state,
                questions=questions,
                repeats=repeats,
                mix=mix,
            )
        )
    for mode, words in (("talk", "talk mode"), ("qa", "Q&A mode")):
        questions = build_questions(
            deck=deck, on_screen=slide.id, mode=mode, covered=(), tick=0  # type: ignore[arg-type]
        )
        plan.append(
            PlannedRequest(
                key=f"tick-{mode}",
                kind="tick",
                title=f"the real tick in {words}",
                state=build_state(
                    just_said=passage.just_said,
                    on_this_slide=passage.on_this_slide,
                    title=slide.title,
                    topic=slide.topic,
                    questions=questions,
                ),
                questions=questions,
                repeats=repeats,
                mode=mode,
            )
        )
    return tuple(plan)


def estimate_tokens(state: Mapping[str, Any], questions: Mapping[str, Any]) -> int:
    """A rough guess at the input tokens of one request: one token per four characters of its JSON.

    It is only used to show a cost before anything is sent. The API reports the real number.
    """
    return math.ceil(len(json.dumps({"state": state, "questions": questions}, ensure_ascii=False)) / 4)


def parse_sizes(text: str) -> tuple[int, ...]:
    """The sizes of `--sizes`, for example "10,30,60,100". Raises `MeasureError` with a plain message."""
    sizes: list[int] = []
    for part in str(text).split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isascii() or not part.isdigit():
            raise MeasureError(
                f'--sizes takes whole numbers separated by commas, for example 10,30,60,100, but got "{part}".'
            )
        size = int(part)
        if not 1 <= size <= MAX_SIZE:
            raise MeasureError(f"Each size in --sizes must be from 1 to {MAX_SIZE}, but got {size}.")
        if size not in sizes:
            sizes.append(size)
    if not sizes:
        raise MeasureError("--sizes needs at least one number, for example 10,30,60,100.")
    return tuple(sizes)


# ------------------------------------------------------------------------------- the runner


@dataclass(frozen=True)
class Sample:
    """One request that was sent, and what came back."""

    request: str
    """The key of the planned request."""
    repeat: int
    """Which repeat of the request this was, from 0."""
    seq: int
    """The number of this request in the whole run, from 1."""
    at_s: float
    """Seconds from the start of the run to the moment the request was sent."""
    ok: bool
    wall_ms: float
    """The time this command waited for the request, answered or not."""
    latency_ms: float | None = None
    """The latency the client measured. None when the request failed."""
    input_tokens: int | None = None
    model: str = ""
    """The model the API reported."""
    simulated: bool = False
    answered: int = 0
    """How many questions got an answer."""
    values: Mapping[str, float] = field(default_factory=dict)
    """The numbers read from the answers (see `answer_values`)."""
    error_kind: str = ""
    error: str = ""
    backoff_s: float = 0.0
    retry: bool = False
    """True for the one request that is sent again after a rate limit or overload answer."""

    def as_dict(self) -> dict[str, Any]:
        """The sample as a JSON object for the report."""
        return {
            "request": self.request,
            "repeat": self.repeat,
            "seq": self.seq,
            "at_s": _r(self.at_s),
            "ok": self.ok,
            "wall_ms": _r(self.wall_ms),
            "latency_ms": None if self.latency_ms is None else _r(self.latency_ms),
            "input_tokens": self.input_tokens,
            "model": self.model,
            "simulated": self.simulated,
            "answered": self.answered,
            "values": dict(self.values),
            "error_kind": self.error_kind,
            "error": self.error,
            "backoff_s": self.backoff_s,
            "retry": self.retry,
        }


@dataclass(frozen=True)
class RateLimitEvent:
    """One rate limit or overload answer, and what was done about it."""

    request: str
    kind: str
    """`rate_limit` or `overloaded`."""
    after_requests: int
    """How many requests of this run had been sent before the one that was turned down."""
    elapsed_s: float
    """Seconds from the first request of the run to the one that was turned down."""
    per_second: float | None
    """The pace up to then: `after_requests` divided by `elapsed_s`. None when no time had passed."""
    in_last_10s: int
    """How many requests were sent in the ten seconds before it, itself included."""
    backoff_s: float
    """How long the command waited, or would have waited, before trying again."""
    waited: bool
    """False when the measurement had already used its one wait and stopped instead."""
    retry_ok: bool | None = None
    """Whether the one retry was answered. None when there was no retry."""

    def as_dict(self) -> dict[str, Any]:
        """The event as a JSON object for the report."""
        return {
            "request": self.request,
            "kind": self.kind,
            "after_requests": self.after_requests,
            "elapsed_s": _r(self.elapsed_s),
            "per_second": None if self.per_second is None else _r(self.per_second),
            "in_last_10s": self.in_last_10s,
            "backoff_s": self.backoff_s,
            "waited": self.waited,
            "retry_ok": self.retry_ok,
        }


@dataclass
class MeasurementResult:
    """Everything one planned request produced. It fills up while the measurement runs."""

    request: PlannedRequest
    samples: list[Sample] = field(default_factory=list)
    stopped: str = ""
    """Why the measurement ended early, as one plain sentence, or "" when it ran to its end."""


class Runner:
    """Sends the planned requests one after another and keeps every result.

    It works with any `JevClient`. Requests never overlap. The rule for "slow down" answers
    (`rate_limit` and `overloaded`) is: on the first one in a measurement, note after how many
    requests and at what pace it came, wait the backoff once, and send that request once more.
    If the retry fails too, or a second such answer comes later in the same measurement, that
    measurement stops. The next measurement then starts only after one more wait of the backoff.
    An `auth` failure ends the whole run, because no later request can succeed, and
    `FAILURES_IN_A_ROW` failures of any other kind end the measurement they happen in.
    The runner never sends more than `max_requests` requests, retries included.

    `sleep` and `now` exist so tests can run without waiting. Results are kept on the runner
    (`results`, `events`) as they arrive, so an interrupted run still has what it measured.

    `secret` is the API key when the caller has one. The message of every failed request is
    cleaned of it before it is kept (see `_scrub`), so a client that put the key into an error
    message cannot carry it into the table or the file.
    """

    def __init__(
        self,
        client: JevClient,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_requests: int = DEFAULT_MAX_REQUESTS,
        sleep: Sleep = asyncio.sleep,
        now: Now = time.monotonic,
        progress: Callable[[str], None] | None = None,
        secret: str = "",
    ) -> None:
        self.client = client
        self.timeout_s = timeout_s
        self.max_requests = max_requests
        self._secret = secret
        self.results: list[MeasurementResult] = []
        self.events: list[RateLimitEvent] = []
        self.aborted = ""
        """Why the whole run ended early, or ""."""
        self.waited_s = 0.0
        """The total time spent waiting after "slow down" answers."""
        self._sleep = sleep
        self._now = now
        self._progress = progress
        self._sent_at: list[float] = []
        self._cool_s = 0.0

    @property
    def sent(self) -> int:
        """How many requests have been sent so far."""
        return len(self._sent_at)

    @property
    def elapsed_s(self) -> float:
        """Seconds from the first request to the last one sent."""
        return self._sent_at[-1] - self._sent_at[0] if self._sent_at else 0.0

    async def run_plan(self, plan: Sequence[PlannedRequest]) -> list[MeasurementResult]:
        """Run every planned request in order. Returns `results`."""
        for request in plan:
            if self.aborted:
                self.results.append(MeasurementResult(request, stopped="It was not run. " + self.aborted))
                continue
            result = await self.run(request)
            if self._progress is not None:
                answered = sum(1 for s in result.samples if s.ok)
                line = f"  {request.title}: {answered} of {request.repeats} answered."
                self._progress(line + (f" {result.stopped}" if result.stopped else ""))
        return self.results

    async def run(self, request: PlannedRequest) -> MeasurementResult:
        """Send one planned request `request.repeats` times, strictly one after another."""
        result = MeasurementResult(request)
        self.results.append(result)
        if self._cool_s > 0:
            # The measurement before this one was stopped by a "slow down" answer. Starting the
            # next one straight away would be the hammering this command promises not to do.
            await self._wait(self._cool_s)
            self._cool_s = 0.0
        waited = False
        failures = 0
        repeat = 0
        while repeat < request.repeats:
            if self.sent >= self.max_requests:
                result.stopped = f"It stopped because the limit of {self.max_requests} requests was reached."
                self.aborted = f"The limit of {self.max_requests} requests was reached."
                break
            sample = await self._send(request, repeat, retry=False)
            result.samples.append(sample)
            if sample.ok:
                failures = 0
                repeat += 1
                continue
            if sample.error_kind in LIMIT_KINDS:
                backoff = _backoff(sample.backoff_s)
                words = _limit_words(sample.error_kind)
                if waited or self.sent >= self.max_requests:
                    self._note(sample, backoff, waited=False, retry_ok=None)
                    self._cool_s = backoff
                    result.stopped = f"It stopped after request {sample.seq} because {words} for the second time."
                    break
                waited = True
                await self._wait(backoff)
                again = await self._send(request, repeat, retry=True)
                result.samples.append(again)
                self._note(sample, backoff, waited=True, retry_ok=again.ok)
                if again.ok:
                    repeat += 1
                    continue
                self._cool_s = _backoff(again.backoff_s) if again.error_kind in LIMIT_KINDS else backoff
                result.stopped = (
                    f"It stopped after request {again.seq} because {words}, and the one retry after "
                    f"waiting {backoff:g} seconds failed as well."
                )
                if again.error_kind == "auth":
                    self.aborted = "The API key was not accepted."
                break
            if sample.error_kind == "auth":
                result.stopped = f"It stopped because the API key was not accepted. {sample.error}"
                self.aborted = "The API key was not accepted."
                break
            failures += 1
            repeat += 1
            if failures >= FAILURES_IN_A_ROW:
                result.stopped = (
                    f"It stopped after {failures} failed requests in a row. The last one said: {sample.error}"
                )
                break
        return result

    async def _wait(self, seconds: float) -> None:
        self.waited_s += seconds
        if self._progress is not None:
            self._progress(f"  Waiting {seconds:g} seconds because TypeSafe asked for a slower pace.")
        await self._sleep(seconds)

    async def _send(self, request: PlannedRequest, repeat: int, *, retry: bool) -> Sample:
        """One request. Every failure becomes a failed sample: a measurement must not end in a traceback."""
        started = self._now()
        self._sent_at.append(started)
        seq = len(self._sent_at)
        at_s = started - self._sent_at[0]
        common: dict[str, Any] = {"request": request.key, "repeat": repeat, "seq": seq, "at_s": at_s, "retry": retry}
        try:
            reply = await self.client.ask(request.state, request.questions, timeout=self.timeout_s)
        except JevError as error:
            return Sample(
                ok=False,
                wall_ms=(self._now() - started) * 1000.0,
                error_kind=str(error.kind),
                error=_scrub(str(error), self._secret),
                backoff_s=float(error.backoff_s or 0.0),
                **common,
            )
        except Exception as error:  # noqa: BLE001 - a client that breaks its promise must not lose the other results
            # The message of an unknown error has not been checked for secrets, so only its type is kept.
            return Sample(
                ok=False,
                wall_ms=(self._now() - started) * 1000.0,
                error_kind="error",
                error=f"The client failed in an unexpected way ({type(error).__name__}).",
                **common,
            )
        return Sample(
            ok=True,
            wall_ms=(self._now() - started) * 1000.0,
            latency_ms=float(reply.latency_ms),
            input_tokens=reply.input_tokens,
            model=str(reply.model),
            simulated=bool(reply.simulated),
            answered=len(reply.answers),
            values=answer_values(reply.answers),
            **common,
        )

    def _note(self, sample: Sample, backoff: float, *, waited: bool, retry_ok: bool | None) -> None:
        """Record a "slow down" answer with the pace that led to it."""
        index = sample.seq - 1
        at = self._sent_at[index]
        elapsed = at - self._sent_at[0]
        self.events.append(
            RateLimitEvent(
                request=sample.request,
                kind=sample.error_kind,
                after_requests=index,
                elapsed_s=elapsed,
                per_second=index / elapsed if elapsed > 0 else None,
                in_last_10s=sum(1 for t in self._sent_at[: index + 1] if at - t <= 10.0),
                backoff_s=backoff,
                waited=waited,
                retry_ok=retry_ok,
            )
        )


def _backoff(asked_s: float) -> float:
    """The wait after a "slow down" answer: what the client asked for, within limits, or the default."""
    if not isinstance(asked_s, (int, float)) or isinstance(asked_s, bool) or not math.isfinite(asked_s) or asked_s <= 0:
        return DEFAULT_BACKOFF_S
    return min(float(asked_s), MAX_BACKOFF_S)


def _limit_words(kind: str) -> str:
    return "the rate limit was reached" if kind == "rate_limit" else "TypeSafe said it was overloaded"


async def run_measurements(
    client: JevClient,
    plan: Sequence[PlannedRequest],
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    sleep: Sleep = asyncio.sleep,
    now: Now = time.monotonic,
    progress: Callable[[str], None] | None = None,
    secret: str = "",
) -> Runner:
    """Run a whole plan against any `JevClient` and return the `Runner` that holds the results."""
    runner = Runner(
        client, timeout_s=timeout_s, max_requests=max_requests, sleep=sleep, now=now, progress=progress, secret=secret
    )
    await runner.run_plan(plan)
    return runner


# ------------------------------------------------------------------------------- the report


def build_report(
    runner: Runner,
    plan: Sequence[PlannedRequest],
    *,
    settings: Settings,
    passage: Passage,
    host: str,
    arguments: Mapping[str, Any],
    when_utc: datetime.datetime,
    interrupted: bool = False,
    compression: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Everything that was measured, as one JSON object: the summaries and every single request.

    The report holds the settings, the plan with the exact state and questions of each request,
    the model the API reported, the date, and whether this computer compressed request bodies
    (`compression`, as `body_compression` gives it; asked here when it is None). It never holds
    the API key or a request header: this module never sees a header, and the key is removed
    from error messages before they are kept.
    """
    compression = dict(body_compression() if compression is None else compression)
    t = settings.thresholds
    price = settings.jev.price_per_million_input_tokens_usd
    by_key = {result.request.key: result for result in runner.results}
    samples = [s for result in runner.results for s in result.samples]
    simulated = bool(getattr(runner.client, "simulated", False)) or any(s.simulated for s in samples)
    models = sorted({s.model for s in samples if s.ok and s.model})
    tokens_total = sum(s.input_tokens or 0 for s in samples if s.ok)

    latency_rows: list[dict[str, Any]] = []
    repeat_rows: list[dict[str, Any]] = []
    tick_rows: list[dict[str, Any]] = []
    measurements: list[dict[str, Any]] = []
    for request in plan:
        result = by_key.get(request.key) or MeasurementResult(request, stopped="It was not run.")
        summary = latency_summary(result.samples, tick_timeout_s=settings.tick.timeout_s)
        head = {"request": request.key, "questions": len(request.questions), "types": request.types}
        if request.kind == "size":
            latency_rows.append({**head, "mix": dict(request.mix), **summary, "stopped": result.stopped})
        else:
            row = {**head, "mode": request.mode, **summary, "stopped": result.stopped}
            if summary["median_ms"] is not None and summary["input_tokens"] is not None:
                row.update(
                    tick_cost(
                        latency_ms=summary["median_ms"],
                        input_tokens=summary["input_tokens"],
                        price_per_million_usd=price,
                        floor_s=settings.tick.floor_s,
                    )
                )
            tick_rows.append(row)
            repeat_rows.append(
                {
                    **head,
                    "mode": request.mode,
                    **repeatability(
                        result.samples,
                        request.questions,
                        no_below=t.no_below,
                        yes_above=t.yes_above,
                        covered_at=t.covered_at,
                    ),
                }
            )
        measurements.append(
            {
                "key": request.key,
                "kind": request.kind,
                "title": request.title,
                "repeats_planned": request.repeats,
                "stopped": result.stopped,
                "estimated_input_tokens": estimate_tokens(request.state, request.questions),
                "request": {"state": request.state, "questions": request.questions},
                "samples": [s.as_dict() for s in result.samples],
            }
        )

    slide_points = 0
    try:
        slide_points = len(_slide_of(runner, plan, passage))
    except Exception:  # noqa: BLE001 - the count is decoration, and the report must be written whatever happens
        slide_points = 0

    return {
        "what": "Measurements of requests to Jev, made by python -m director measure.",
        "date_utc": when_utc.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "simulated": simulated,
        "host": host,
        "model_asked": settings.jev.model,
        "models_reported": models,
        "request_compression": {**compression, "sentence": compression_sentence(compression)},
        "arguments": dict(arguments),
        "settings": settings_to_dict(settings),
        "passage": {
            "slide": passage.slide,
            "slide_talking_points": slide_points,
            "source": passage.source,
            "seconds": passage.seconds,
            "words_per_minute": passage.wpm,
            "just_said_words": len(passage.just_said.split()),
            "on_this_slide_words": len(passage.on_this_slide.split()),
        },
        "percentile_method": "Linear interpolation between the two nearest values, at position q/100 * (n - 1).",
        "requests_planned": sum(request.repeats for request in plan),
        "requests_sent": runner.sent,
        "requests_answered": sum(1 for s in samples if s.ok),
        "requests_failed": sum(1 for s in samples if not s.ok),
        "run_seconds": _r(runner.elapsed_s),
        "waited_seconds": _r(runner.waited_s),
        "interrupted": interrupted,
        "ended_early": runner.aborted,
        "input_tokens_total": tokens_total,
        "cost_usd": tokens_total * price / 1_000_000.0,
        "latency_by_size": latency_rows,
        "repeatability": repeat_rows,
        "real_tick": tick_rows,
        "rate_limit": {"seen": bool(runner.events), "events": [event.as_dict() for event in runner.events]},
        "measurements": measurements,
    }


def _slide_of(runner: Runner, plan: Sequence[PlannedRequest], passage: Passage) -> list[str]:
    """The names of the coverage questions of the talk-mode tick: one per talking point of the slide."""
    for request in plan:
        if request.key == "tick-talk":
            return [name for name in request.questions if name.startswith(keys.COVERED)]
    return []


def _mix_words(mix: Mapping[str, int]) -> str:
    """Where the questions of a sized request came from, as a phrase."""
    parts = [f"{count} {GROUP_WORDS[group]}" for group, count in mix.items() if group in GROUP_WORDS and count]
    return ", ".join(parts)


def _types_words(types: Mapping[str, int]) -> str:
    names = {"noul": "yes/no", "score": "score", "choice": "choice"}
    return ", ".join(f"{count} {names.get(kind, kind or 'other')}" for kind, count in types.items())


def _num(value: Any, digits: int = 0) -> str:
    """A number for a table cell, or a dash when there is none."""
    if value is None:
        return "-"
    return f"{value:,.{digits}f}"


def _usd(value: Any) -> str:
    """An amount in US dollars. Small amounts keep enough digits to be read."""
    if value is None:
        return "-"
    if value == 0:
        return "$0.00"
    if value < 0.01:
        return f"${value:.6f}"
    return f"${value:,.2f}"


def _table(header: Sequence[str], rows: Sequence[Sequence[str]], indent: str = "  ") -> list[str]:
    """A plain table: columns padded with spaces, numbers to the right."""
    widths = [max(len(str(cell)) for cell in column) for column in zip(header, *rows)]
    lines = []
    for row in (header, *rows):
        lines.append((indent + "  ".join(str(cell).rjust(width) for cell, width in zip(row, widths))).rstrip())
    return lines


def format_plan(
    plan: Sequence[PlannedRequest],
    *,
    settings: Settings,
    passage: Passage,
    host: str,
    simulated: bool = False,
    compression: Mapping[str, Any] | None = None,
) -> str:
    """What will be sent, for the person who has to say yes: how much, where to, at what cost, and which text.

    For a real client it also says whether this computer compresses request bodies
    (`compression` as `body_compression` gives it; asked here when it is None).
    """
    total = sum(request.repeats for request in plan)
    tokens = sum(estimate_tokens(request.state, request.questions) * request.repeats for request in plan)
    price = settings.jev.price_per_million_input_tokens_usd
    words = len(passage.just_said.split())
    lines = [
        f"This will send {total} requests to {host}, one after another, with the model {settings.jev.model}.",
    ]
    if simulated:
        lines.append(
            "SIMULATED: this client is not Jev. Its answers are word matching, and its timings say nothing about Jev."
        )
    for request in plan:
        detail = _mix_words(request.mix) if request.kind == "size" else _types_words(request.types)
        lines.append(f"  {request.repeats} x {request.title} ({len(request.questions)} questions: {detail})")
    lines += [
        f"Estimated size: about {tokens:,} input tokens, about {_usd(tokens * price / 1_000_000.0)} "
        f"at ${price:g} per million input tokens. The API reports the real numbers.",
        f"After a rate limit or overload answer one request per measurement is sent once more, so at most "
        f"{total + len(plan)} requests in all.",
        f"The text that is sent: a passage of {words} words ({passage.seconds:g} seconds of speech) and what was "
        f'said before it on the slide "{passage.slide}", from {passage.source}, plus this deck\'s slide titles '
        f"and topics, its talking points, and the topics and descriptions of its prepared blocks, layouts and "
        f"headlines. Nothing else is sent.",
        f'The words sent as just said: "{passage.just_said}"',
    ]
    if not simulated:
        lines.append(compression_sentence(body_compression() if compression is None else compression))
        if _unencrypted(host):
            lines.append(
                f"Warning: {host} is not an encrypted address (it starts with http://, not https://), "
                "so the API key would cross the network as plain text."
            )
    return "\n".join(lines)


def _unencrypted(host: str) -> bool:
    """True for an http:// address on another computer: the key would travel unencrypted. This computer is fine."""
    parts = urlsplit(host)
    return parts.scheme == "http" and (parts.hostname or "") not in ("localhost", "127.0.0.1", "::1")


def format_table(report: Mapping[str, Any]) -> str:
    """The report as plain text for the terminal. It is made from the same object that is written to the file."""
    lines: list[str] = []
    models = ", ".join(report["models_reported"]) or "none (no request was answered)"
    passage = report["passage"]
    lines.append(f"Measurements of Jev, {report['date_utc']}")
    if report["simulated"]:
        lines.append(
            "SIMULATED: these answers and timings come from a stand-in, not from Jev. They say nothing about Jev."
        )
    lines.append(f"Host {report['host']}. Model asked for: {report['model_asked']}. Model that answered: {models}.")
    compression = report.get("request_compression")
    if not report["simulated"] and isinstance(compression, Mapping) and compression.get("sentence"):
        lines.append(str(compression["sentence"]))
    lines.append(
        f"State: {passage['just_said_words']} words just said and {passage['on_this_slide_words']} words on the slide "
        f"\"{passage['slide']}\" ({passage['slide_talking_points']} talking points), from {passage['source']}."
    )
    lines.append(
        f"Requests: {report['requests_sent']} sent, {report['requests_answered']} answered, "
        f"{report['requests_failed']} failed, in {report['run_seconds']:.1f} seconds. "
        f"Input tokens: {report['input_tokens_total']:,}, cost {_usd(report['cost_usd'])}."
    )
    if report["interrupted"]:
        lines.append("The run was interrupted. The numbers below cover what was measured until then.")
    if report["ended_early"]:
        lines.append(f"The run ended early. {report['ended_early']}")
    timeout_s = report["settings"]["tick"]["timeout_s"]

    lines += ["", "1. Latency against the number of questions (each request sent one after another)"]
    rows = [
        [
            str(row["questions"]),
            f"{row['answered']}/{row['sent']}",
            _num(row["min_ms"]),
            _num(row["median_ms"]),
            _num(row["p90_ms"]),
            _num(row["max_ms"]),
            _num(row["first_ms"]),
            _num(row["input_tokens"]),
            _num(row["slower_than_tick_timeout"]),
        ]
        for row in report["latency_by_size"]
    ]
    header = [
        "questions",
        "answered",
        "min ms",
        "median ms",
        "p90 ms",
        "max ms",
        "first ms",
        "input tokens",
        f"over {timeout_s:g} s",
    ]
    lines += _table(header, rows) if rows else ["  No sizes were measured."]
    for row in report["latency_by_size"]:
        lines.append(f"  {row['questions']} questions were: {_mix_words(row['mix'])} ({_types_words(row['types'])}).")
        if row["stopped"]:
            lines.append(f"  {row['questions']} questions: {row['stopped']}")
    lines.append(
        f"  Median and 90th percentile: linear interpolation between the two nearest values. "
        f'"over {timeout_s:g} s" counts answers the live loop would have dropped (tick.timeout_s).'
    )

    lines += ["", "2. Repeatability (the real tick, the same request every time)"]
    thresholds = report["settings"]["thresholds"]
    rows = []
    for row in report["repeatability"]:
        rows.append(
            [
                "talk" if row["mode"] == "talk" else "Q&A",
                str(row["repeats_answered"]),
                str(row["compared"]),
                _num(row["largest_spread"], 3),
                _num(row["median_spread"], 3),
                _num(row["crossed_no_below"]),
                _num(row["crossed_yes_above"]),
                _num(row["crossed_covered_at"]),
            ]
        )
    header = [
        "mode",
        "repeats",
        "answers",
        "largest spread",
        "median spread",
        f"crossed {thresholds['no_below']:g}",
        f"crossed {thresholds['yes_above']:g}",
        f"scores crossed {thresholds['covered_at']:g}",
    ]
    lines += _table(header, rows)
    for row in report["repeatability"]:
        mode = "talk mode" if row["mode"] == "talk" else "Q&A mode"
        if row["compared"] and row["largest_spread"] == 0:
            lines.append(f"  No answer moved between repeats in {mode}.")
        elif row["compared"]:
            lines.append(f"  The answer that moved most in {mode}: {row['largest_spread_answer']}.")
        else:
            lines.append(f"  Nothing to compare in {mode}: it takes two answered repeats of the same request.")
    lines.append(
        "  The spread of an answer is its largest value minus its smallest across the repeats. A score is read as "
        "coverage from 0 to 1."
    )

    lines += ["", f"3. The real tick for the slide \"{passage['slide']}\""]
    rows = []
    for row in report["real_tick"]:
        rows.append(
            [
                "talk" if row["mode"] == "talk" else "Q&A",
                str(row["questions"]),
                f"{row['answered']}/{row['sent']}",
                _num(row["median_ms"]),
                _num(row["p90_ms"]),
                _num(row["max_ms"]),
                _num(row["input_tokens"]),
                _usd(row.get("cost_per_tick_usd")),
                "-" if row.get("tick_every_s") is None else f"{row['tick_every_s']:.2f} s",
                _num(row.get("ticks_in_session")),
                _usd(row.get("session_cost_usd")),
            ]
        )
    header = [
        "mode",
        "questions",
        "answered",
        "median ms",
        "p90 ms",
        "max ms",
        "input tokens",
        "cost per tick",
        "one tick every",
        f"ticks in {SESSION_MINUTES:g} min",
        f"cost of {SESSION_MINUTES:g} min",
    ]
    lines += _table(header, rows)
    for row in report["real_tick"]:
        if row["stopped"]:
            lines.append(f"  {'Talk mode' if row['mode'] == 'talk' else 'Q&A mode'}: {row['stopped']}")
    floor_s = report["settings"]["tick"]["floor_s"]
    price = report["settings"]["jev"]["price_per_million_input_tokens_usd"]
    lines.append(
        f"  One tick every {floor_s:g} s (tick.floor_s), or every median latency where that is longer, "
        f"at ${price:g} per million input tokens. This is the most a session can cost: "
        f"the loop only asks when the transcript has changed, so silence costs nothing."
    )

    lines += ["", "4. Rate limits"]
    events = report["rate_limit"]["events"]
    if not events:
        sent, seconds = report["requests_sent"], report["run_seconds"]
        pace = f" ({sent / seconds:.1f} requests a second)" if seconds > 0 else ""
        lines.append(
            f"  No rate limit or overload answer was seen in {_count(sent, 'request')} "
            f"over {seconds:.1f} seconds{pace}."
        )
    for number, event in enumerate(events, start=1):
        what = (
            "A rate limit answer (HTTP 429)"
            if event["kind"] == "rate_limit"
            else "An answer that TypeSafe was overloaded (HTTP 529)"
        )
        pace = "" if event["per_second"] is None else f", at {event['per_second']:.1f} requests a second"
        line = (
            f"  {number}. {what} came after {_count(event['after_requests'], 'request')} in "
            f"{event['elapsed_s']:.1f} seconds{pace} ({_count(event['in_last_10s'], 'request')} in the ten seconds "
            f"before it, itself included), during {_title_of(report, event['request'])}."
        )
        if event["waited"]:
            outcome = "was answered" if event["retry_ok"] else "failed as well, so that measurement stopped"
            line += f" The command waited {event['backoff_s']:g} seconds and tried once more. That request {outcome}."
        else:
            line += " That measurement had already waited once, so it stopped."
        lines.append(line)

    lines += ["", "Failed requests"]
    failures = _failures(report)
    if not failures:
        lines.append("  No request failed.")
    for (request, kind, error), count in failures.items():
        reason = error or f"The client gave no reason, only the kind of failure ({kind or 'unknown'})."
        lines.append(f"  {_title_of(report, request)}: {_count(count, 'request')} failed. {reason}")
    return "\n".join(lines)


def _failures(report: Mapping[str, Any]) -> dict[tuple[str, str, str], int]:
    """Every distinct failure of the run, by measurement, kind and message, with how often it happened."""
    counts: dict[tuple[str, str, str], int] = {}
    for measurement in report.get("measurements", ()):
        for sample in measurement.get("samples", ()):
            if not sample.get("ok"):
                key = (str(measurement.get("key", "")), str(sample.get("error_kind", "")), str(sample.get("error", "")))
                counts[key] = counts.get(key, 0) + 1
    return counts


def _title_of(report: Mapping[str, Any], key: str) -> str:
    """The plain title of a measurement ("60 questions", "the real tick in talk mode"), or its key when it has none."""
    for measurement in report.get("measurements", ()):
        if measurement.get("key") == key and measurement.get("title"):
            return str(measurement["title"])
    return str(key)


def _count(number: int, noun: str) -> str:
    """A count with its noun: "1 request", "3 requests"."""
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def default_out_path(when_utc: datetime.datetime) -> Path:
    """`bench-results/measure-<UTC time>.json`, for example `bench-results/measure-20261125T061500Z.json`."""
    stamp = when_utc.astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Path("bench-results") / f"measure-{stamp}.json"


def write_report(report: Mapping[str, Any], path: str | Path, *, secret: str = "") -> Path:
    """Write the report as JSON and return the path. Folders are made as needed.

    `secret` is the API key, when the caller has one. The report is built without it, so this
    is a last check and not the mechanism: if the key's text is found anywhere in the file's
    content, it is replaced before a byte is written.
    """
    target = Path(path)
    text = json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    text = _scrub(text, secret)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


REMOVED = "[the API key was removed here]"
"""What stands where the API key was found in a text."""


def _scrub(text: str, secret: str) -> str:
    """`text` without the API key. Nothing here is expected to hold it, and this makes sure.

    The key is looked for as it is and in the forms an error message or a file may hold it in:
    escaped as in Python's repr of text or of bytes, escaped as in JSON (with and without
    non-ASCII escapes), and percent-encoded as in an address. The longest form is replaced first.
    """
    secret = secret.strip() if isinstance(secret, str) else ""
    if not secret or not isinstance(text, str):
        return text
    forms = {
        secret,
        repr(secret)[1:-1],
        repr(secret.encode("utf-8"))[2:-1],
        json.dumps(secret)[1:-1],
        json.dumps(secret, ensure_ascii=False)[1:-1],
        quote(secret, safe=""),
        quote_plus(secret, safe=""),
    }
    for form in sorted((f for f in forms if f), key=len, reverse=True):
        if form in text:
            text = text.replace(form, REMOVED)
    return text


def _host_of(base_url: str | None) -> str:
    """The scheme and host of an address, for showing. A name and password inside the address are left out."""
    if not base_url:
        return "TypeSafe's own address"
    parts = urlsplit(base_url)
    if not parts.hostname:
        return "an address that could not be read"
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme or 'https'}://{parts.hostname}{port}"


def body_compression() -> dict[str, Any]:
    """Whether the TypeSafe SDK on this computer compresses request bodies, as the SDK itself decides it.

    The SDK compresses a body of `min_body_bytes` or more with zstd wherever Python has zstd:
    from Python 3.14 on, or earlier with the backports.zstd package. `SdkJev` leaves the choice
    to the SDK, so this asks the SDK's own resolver what its default is on this computer rather
    than repeating its rule here. `encoding` is "zstd" or None. `known` is False when the SDK
    could not be asked (another SDK version that moved the resolver): then nothing is claimed.
    The Python and SDK versions are kept beside it, because both decide the answer.
    """
    info: dict[str, Any] = {
        "known": False,
        "encoding": None,
        "min_body_bytes": None,
        "python": platform.python_version(),
        "sdk_version": None,
    }
    try:
        import typesafe_sdk

        info["sdk_version"] = str(getattr(typesafe_sdk, "__version__", "")) or None
    except Exception:  # noqa: BLE001 - a missing SDK shows up elsewhere; this is only a note in the report
        return info
    try:
        from typesafe_sdk._core.compression import MIN_COMPRESSED_BODY_LENGTH, resolve_compression

        encoding = resolve_compression(None)
        info.update(known=True, encoding=encoding or None, min_body_bytes=int(MIN_COMPRESSED_BODY_LENGTH))
    except Exception:  # noqa: BLE001 - see the docstring: without an answer from the SDK nothing is claimed
        pass
    return info


def compression_sentence(info: Mapping[str, Any]) -> str:
    """One plain sentence on request body compression, for the plan and the table."""
    if not info.get("known"):
        return (
            "Whether this computer compresses request bodies could not be found out from the TypeSafe SDK, "
            "so the latencies below may not compare with those of another computer."
        )
    if info.get("encoding"):
        return (
            f"This computer compresses every request body of {info['min_body_bytes']:,} bytes or more with "
            f"{info['encoding']} before sending it (Python {info['python']}), so the latencies include that."
        )
    return (
        f"This computer sends request bodies uncompressed, because this Python ({info['python']}) has no zstd. "
        "A computer with Python 3.14 or later, or with the backports.zstd package, compresses them, "
        "so its latencies may differ."
    )


# ------------------------------------------------------------------------------ the command


def register(sub: Any, common: Callable[[argparse.ArgumentParser], None]) -> None:
    """Add the `measure` command to the director's command line. Called by `director.__main__`."""
    parser = sub.add_parser(
        "measure",
        help="time real requests to Jev (needs an API key; asks before it sends anything)",
        description=(
            "Time real requests to Jev: latency against the number of questions, how repeatable the answers "
            "are, the cost of the real tick, and what the rate limit does. It needs the API key in the "
            "environment variable TYPESAFE_API_KEY or in a file named .env in the current folder, and it sends "
            "to TYPESAFE_BASE_URL when that is set. It prints what it will send and asks before it sends "
            "anything. The results are printed as a table and written to a JSON file."
        ),
    )
    common(parser)
    parser.add_argument(
        "--sizes", default=DEFAULT_SIZES, help=f"numbers of questions to time (default: {DEFAULT_SIZES})"
    )
    parser.add_argument(
        "--repeats",
        type=int,
        default=DEFAULT_REPEATS,
        help=f"how often each request is sent (default: {DEFAULT_REPEATS})",
    )
    parser.add_argument(
        "--out", default=None, help="where to write the JSON file (default: bench-results/measure-<UTC time>.json)"
    )
    parser.add_argument(
        "--max-requests",
        type=int,
        default=DEFAULT_MAX_REQUESTS,
        help=f"refuse a plan with more requests than this (default: {DEFAULT_MAX_REQUESTS})",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"seconds one measured request may take (default: {DEFAULT_TIMEOUT_S:g})",
    )
    parser.add_argument("--yes", action="store_true", help="send without asking first")
    parser.set_defaults(run=cmd_measure)


def _say(text: str = "", *, secret: str = "", error: bool = False) -> None:
    """Print for the person at the terminal. The key is removed from anything that passes through here."""
    print(_scrub(text, secret), file=sys.stderr if error else sys.stdout, flush=True)


def _load_settings(path: str | None) -> Settings:
    """Settings from the given file, else from `settings.toml` in the current folder, else the defaults."""
    if path is not None:
        return load_settings(path)
    default = Path("settings.toml")
    return load_settings(default) if default.is_file() else load_settings(None)


def _make_client(deck: Deck, settings: Settings) -> JevClient:
    """The client the command measures: the one `serve` would use with the same key. Tests replace this."""
    from .jev import make_client

    return make_client(deck, settings)


def _on_terminal() -> bool:
    """True when a person can be asked: the input is a terminal."""
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty())
    except (AttributeError, ValueError):
        return False


def _confirmed() -> bool:
    """Ask the question. Only a clear yes counts, and an input that ends counts as no."""
    try:
        reply = input("Send these requests? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return reply.strip().lower() in ("y", "yes")


QUIET_LOGGERS = ("httpx", "httpx2", "httpcore", "typesafe_sdk")
"""Loggers that report every request at the INFO level. During a measurement that drowns the
progress lines, so they are held at WARNING unless --verbose was given."""


def cmd_measure(args: argparse.Namespace) -> int:
    """Run `python -m director measure`. Returns the exit code.

    0: everything was measured. 1: the person said no, or the run ended early or had failed
    requests (the file is still written). 2: nothing was sent because the command could not
    start: no key, a bad option, a plan above the limit, or no terminal to ask on and no --yes.
    """
    if getattr(args, "verbose", False):
        return _measure(args)
    loggers = [logging.getLogger(name) for name in QUIET_LOGGERS]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        if logger.getEffectiveLevel() < logging.WARNING:
            logger.setLevel(logging.WARNING)
    try:
        return _measure(args)
    finally:
        # Other commands, and tests in the same process, keep the levels they had.
        for logger, level in zip(loggers, levels):
            logger.setLevel(level)


def _measure(args: argparse.Namespace) -> int:
    """The body of `cmd_measure`, with the request loggers already quieted."""
    from .__main__ import _plain, load_env_file, missing_key_reason
    from .deck import DeckError, load_deck

    try:
        load_env_file(Path(".env"))
    except SettingsError as error:
        # The message names the file and never quotes it, so there is no key in it to remove.
        _say(f"Cannot measure: {error}", error=True)
        return 2
    secret = (os.environ.get(KEY_NAME) or "").strip()

    def fail(message: str) -> int:
        _say(message, secret=secret, error=True)
        return 2

    try:
        sizes = parse_sizes(args.sizes)
        if args.repeats < 1:
            raise MeasureError(f"--repeats must be 1 or more, but it was {args.repeats}.")
        if args.max_requests < 1:
            raise MeasureError(f"--max-requests must be 1 or more, but it was {args.max_requests}.")
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            raise MeasureError(f"--timeout must be a number of seconds above 0, but it was {args.timeout}.")
        settings = _load_settings(args.settings)
        deck = load_deck(args.deck)
        passage = pick_passage(deck, args.deck, settings)
        plan = build_plan(deck, settings, passage, sizes=sizes, repeats=args.repeats)
    except (MeasureError, SettingsError, DeckError, OSError) as error:
        return fail(f"Cannot measure: {_plain(error)}")

    if not secret:
        # The reason describes the .env file by line numbers and never quotes it.
        return fail(
            f"Nothing was sent, because no API key was found. {missing_key_reason()}\n"
            f"The key goes into a line {KEY_NAME}=<your key> in a file named .env in this folder ({Path.cwd()}), "
            f"or into the environment variable {KEY_NAME} (for example: export {KEY_NAME}=<your key>). "
            "Then run the command again."
        )

    total = sum(request.repeats for request in plan)
    if total > args.max_requests:
        return fail(
            f"Nothing was sent. This plan needs {total} requests, and --max-requests allows {args.max_requests}. "
            f"Use fewer --sizes or --repeats, or raise --max-requests."
        )

    try:
        client = _make_client(deck, settings)
    except JevError as error:
        return fail(f"Cannot measure: {error}")
    simulated = bool(getattr(client, "simulated", False))
    host = (
        "this computer (a simulated client, nothing leaves it)"
        if simulated
        else _host_of(getattr(client, "base_url", None))
    )

    compression = body_compression()
    _say(
        format_plan(plan, settings=settings, passage=passage, host=host, simulated=simulated, compression=compression),
        secret=secret,
    )
    if not args.yes:
        if not _on_terminal():
            asyncio.run(client.aclose())
            return fail(
                "Nothing was sent. This command asks before it sends, and there is no terminal to ask on. "
                "Run it in a terminal, or add --yes."
            )
        if not _confirmed():
            asyncio.run(client.aclose())
            _say("Nothing was sent.")
            return 1

    when = datetime.datetime.now(datetime.timezone.utc)
    runner = Runner(
        client,
        timeout_s=args.timeout,
        max_requests=args.max_requests,
        progress=lambda line: _say(line, secret=secret),
        secret=secret,
    )

    async def run() -> None:
        try:
            await runner.run_plan(plan)
        finally:
            await client.aclose()

    _say("Measuring. Ctrl+C stops the run and keeps what was measured.")
    interrupted = False
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        interrupted = True

    arguments = {
        "sizes": list(sizes),
        "repeats": args.repeats,
        "max_requests": args.max_requests,
        "timeout_s": args.timeout,
        "deck": str(args.deck),
        "settings": args.settings,
    }
    report = build_report(
        runner,
        plan,
        settings=settings,
        passage=passage,
        host=host,
        arguments=arguments,
        when_utc=when,
        interrupted=interrupted,
        compression=compression,
    )
    _say()
    _say(format_table(report), secret=secret)
    out = Path(args.out) if args.out else default_out_path(when)
    try:
        written = write_report(report, out, secret=secret)
    except OSError as error:
        _say(
            f"The results could not be written to {out} ({_plain(error)}). The table above is all there is.",
            secret=secret,
            error=True,
        )
        return 1
    _say()
    _say(f"Every measurement is in {written}.", secret=secret)
    # A measurement is complete when every planned repeat was answered. A request that failed and
    # was answered on its one retry leaves the measurement complete, but the exit code still says
    # that something failed on the way.
    complete = not interrupted and not runner.aborted and all(
        not result.stopped and sum(1 for s in result.samples if s.ok) >= result.request.repeats
        for result in runner.results
    )
    failed = report["requests_failed"]
    if not complete:
        _say("Some measurements are incomplete. See the notes above.")
    elif failed:
        _say(
            f"Every measurement is complete, but {_count(failed, 'request')} failed on the way "
            f'and {"was" if failed == 1 else "were"} sent again. See "Failed requests" above.'
        )
    return 0 if complete and not failed else 1
