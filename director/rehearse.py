"""The rehearsal: a written run-through of the talk, played to the real Director at speaking pace.

`deck/rehearsal.json` holds the talk as the presenter would say it, slide by slide, and a few
questions from the audience. `run_rehearsal` plays that text to a real `director.loop.Director`
on a virtual clock and reports how well the deck followed: which slides a rule reached, how
late, which ones needed the key, and every change to a slide that was not being talked about.

It has three uses. It tests the whole director on the real deck without a microphone. It is how
the presenter tunes the thresholds against the real Jev before the talk. And it shows what a
change to the questions, the rules or `deck/talk.json` did to the result.

The script file
---------------
    {"wpm": 150,
     "parts": [{"slide": "<slide id>", "say": ["One spoken sentence.", "Another."], "pause_s": 1.0}],
     "qa": [{"ask": "A question, as it is spoken.", "expect_slide": "<slide id or null>",
             "expect_blocks": ["<block id>"]}]}

`pause_s` may be left out (1.0). `wpm` (150), `qa` (none) and `expect_blocks` (none) may be
left out too. Any other key is an error, and so is a part on the same slide as the part before
it, and a question that expects a slide which does not listen (no rule can ever show it).

The timing model
----------------
Everything happens on a `director.clock.VirtualClock` that starts at zero, so a fifteen minute
talk takes seconds and the same run always gives the same report.

Speech. Every word takes `60 / wpm` seconds, so N words at 150 words a minute take N / 2.5
seconds. Sentences of one part follow each other without a gap, and `pause_s` of silence
follows the part. A part starts when its first word begins. Each sentence is one utterance.
Every `interim_every_s` seconds after the sentence began, an interim event carries the words
that have been spoken in full by then (an interim that would add no word is left out). When
the last word ends, a final event carries the whole sentence. Events go in through
`Director.on_transcript` with the source "replay", and utterance numbers go up from 1.

Ticks. The rehearsal calls `Director.tick_once` itself, at the moments `Director.run` would:
when the transcript has changed since the last request, never while a request is out, and
never less than `tick.floor_s` after the last request started. A back-off that a failed
request asked for is kept as well.

Latency. While Jev answers, the clock moves on by the latency of the request. The latency is
`latency_s` when that is given. Otherwise, for a simulated client it is the `latency_ms` the
client reported (zero for the default `SimulatedJev`), and for a live client it is the wall
time measured around the call, or the reported `latency_ms` when that is longer. A request
that fails took the measured wall time (live), or the timeout when it timed out (simulated).
A `latency_s` above `tick.timeout_s` makes every request time out, as it would in the room,
and so does a reported or measured latency above it.
The state of a request is built before the clock moves, so the words that are spoken while
Jev answers are not in it. They reach the director with their true arrival time while the
request is out, exactly as on the real server, and the next tick is the first to ask about them.

Following. A part's slide counts as reached when the deck shows it at any moment between the
part's first word and the part's deadline, which is the end of its pause plus `grace_s`. When
the deadline passes without it, the rehearsal presses the key for that slide, as a presenter
would, and the part counts as missed. One exception: when the deck has by then moved to the
slide of the part being spoken, going back would be wrong, so no key is pressed and the part
is marked "skipped". It still counts as missed.

The rules never move the deck back in talk mode, and never more than `thresholds.other_reach`
slides ahead. So a recap of an earlier slide leaves the deck where it is, and an opening that
names a far slide does not jump there. In the report neither shows up at all: no change, no
wrong change.

Wrong changes. A change by a rule is wrong when it goes to a slide that is neither the slide of
the part being spoken nor the slide of the part after it. A late change to the slide of the part
just before, inside that part's grace time, is the deck catching up: it counts for that part
and is not wrong. "wrong" in the table is the time during a part with a slide on screen that is
neither the part's own nor the one before it, whoever put it there.

Q&A. With `qa=True` the director is switched to Q&A mode after the talk. Before each question
there is silence. Then the question is spoken at the same pace, and `qa_wait_s` more seconds
pass. What happened in that time (a slide shown by a rule, a composed slide offered) is
compared with the expectation. After a question the rehearsal dismisses a composed slide that
is waiting in the tray and goes back to the slide the Q&A started on.

That dismissal has a consequence. The rules keep a dismissed composed slide out of the tray for
`compose.dismiss_quiet_s` (60 s), and with it every composed slide that takes half or more of
its blocks from it. Without care, a question that expects blocks much like the question before
would get nothing, and the report would blame Jev or the rules for what the rehearsal itself
did. So the silence before a question (with `qa_gap_s` left at None) is long enough for three
things: the earlier words leave `just_said`, every hold and cooldown ends, and the quiet time of
the rehearsal's own last dismissal is over. Silence sends no request, because nothing new is
said, so the longer wait costs no money and no requests: only virtual time. Every question is
then judged on its own, as in a room where the presenter showed the slide that fitted (showing
one does not start a quiet time) and then took the next question.

`qa_gap_s` set to a number gives exactly that much silence instead, as in a room where the
questions come quickly. Then a question can find a dismissal still remembered. The rehearsal
notices it: while the rules remember a dismissal, it asks them what they would have done on
each tick without it. When they would have offered a composed slide and did not, the report
says that the slide was held back, with its blocks and how long after the dismissal, and the
question counts as not ok. It never reports such a question as "nothing".

One difference from `Director.run`: a composed slide that nobody accepts leaves the tray on
the next tick after `compose.offer_ttl_s`, not on the half second in between. A slide that ran
out counts as dismissed from that tick, and the rehearsal treats it as it treats its own
dismissals: it waits out that quiet time too before the next question, and names it when a
slide is held back.

Real time
---------
The virtual clock decides what the director hears and when. Real time only matters for a live
client: there the rehearsal never sends two requests closer together than `tick.floor_s` of
real time, and after a rate limit or an overload it waits the back-off TypeSafe asked for in
real time too. Without that, a live rehearsal would send a request the moment the previous
answer arrived, several times faster than the director in the room, and could run into a rate
limit the talk itself never meets. So a live rehearsal takes about as long as the talk. A
simulated run does not wait at all and takes seconds.

When Jev stops answering
------------------------
A failed request never ends the run with a traceback: the Director counts it and stays, the
rehearsal moves the clock on by the time it took, and the report lists the failures by kind.
The run stops early in two cases, because going on would only send requests that fail: when
TypeSafe refuses the API key, and when Jev has not answered for `GIVE_UP_S` seconds after at
least `tick.errors_before_manual` failures in a row. The report then says why, holds the parts
that had begun, and the command exits with 1.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import logging
import math
import statistics
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import protocol
from .clock import VirtualClock
from .config import Settings
from .deck import json_mistake
from .loop import Director
from .questions import build_questions, build_state, read_answers
from .recorder import Recorder
from .rules import STALE, Rules
from .types import Deck, JevClient, JevError, JevResult, Questions, TickRecord

__all__ = [
    "Estimate",
    "PartResult",
    "QaResult",
    "RehearsalReport",
    "SIMULATED_LINE",
    "ScriptError",
    "Shown",
    "WrongChange",
    "check_script",
    "cmd_rehearse",
    "estimate",
    "format_report",
    "load_script",
    "register",
    "run_rehearsal",
    "script_duration_s",
]

SIMULATED_LINE = (
    "SIMULATED answers (word matching), not Jev. This checks the plumbing and the rules, not Jev's judgment."
)
"""The first line of every report made with a simulated client."""

DEFAULT_WPM = 150.0
DEFAULT_PAUSE_S = 1.0
QA_WAIT_S = 4.0
"""How long the rehearsal waits after a question from the audience before it reads what happened."""
GIVE_UP_S = 60.0
"""A run stops when Jev has not answered for this long, after at least `tick.errors_before_manual` failures
in a row. One rate limit asks for a pause of at most 30 s, so a short one never ends a run."""
_RETRY_S = 0.05
"""The least time before a failed request is tried again when the settings have no floor."""

_TOP_KEYS = ("wpm", "parts", "qa")
_PART_KEYS = ("slide", "say", "pause_s")
_QA_KEYS = ("ask", "expect_slide", "expect_blocks")


# ----------------------------------------------------------------------------- the script


class ScriptError(ValueError):
    """The rehearsal script is missing, is not valid JSON or does not have the documented shape.

    The message is one or more plain sentences, one per line, each naming the part it is about.
    """


def _kind(value: Any) -> str:
    """What a JSON value is, in plain words, for an error message."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true or false"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "text"
    if isinstance(value, list):
        return "a list"
    if isinstance(value, dict):
        return "an object"
    return type(value).__name__


def _is_number(value: Any) -> bool:
    """True for a finite JSON number. A whole number too large for a float is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _shown(value: Any) -> str:
    """A JSON value as it would be written in the script, shortened, for an error message."""
    try:
        text = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        text = _kind(value)
    return text if len(text) <= 40 else text[:37] + "..."


def _unknown_keys(obj: Mapping[str, Any], allowed: Sequence[str], who: str, problems: list[str]) -> None:
    for key in obj:
        if key not in allowed:
            problems.append(f'{who} has the unknown key "{key}". The keys it may have are {", ".join(allowed)}.')


def check_script(data: Any, deck: Deck | None = None) -> dict[str, Any]:
    """Validate a parsed rehearsal script and return it with every default filled in.

    With a `deck`, every slide id and block id has to exist in it. Raises `ScriptError` with
    every problem found, one sentence per line.
    """
    problems: list[str] = []
    if not isinstance(data, Mapping):
        raise ScriptError(f"The script must be a JSON object with the keys wpm, parts and qa, but it is {_kind(data)}.")
    _unknown_keys(data, _TOP_KEYS, "The script", problems)

    wpm = data.get("wpm", DEFAULT_WPM)
    if not _is_number(wpm) or wpm <= 0:
        problems.append(f'"wpm" must be a number above 0 (words spoken per minute), but it is {_shown(wpm)}.')
        wpm = DEFAULT_WPM

    parts: list[dict[str, Any]] = []
    raw_parts = data.get("parts")
    if "parts" not in data:
        problems.append('The script has no "parts". It needs a list with one part for each slide that is spoken.')
    elif not isinstance(raw_parts, list):
        problems.append(f'"parts" must be a list, but it is {_kind(raw_parts)}.')
    elif not raw_parts:
        problems.append('"parts" is empty. The rehearsal needs at least one part.')
    else:
        for number, raw in enumerate(raw_parts, start=1):
            part = _check_part(raw, number, deck, problems)
            if part is not None:
                if parts and parts[-1]["slide"] == part["slide"] and parts[-1]["number"] == number - 1:
                    # The report judges each part by when its slide came up. A second part on the
                    # same slide would be judged on a slide that is already there.
                    problems.append(
                        f'Part {number} (slide "{part["slide"]}") is on the same slide as the part before it. '
                        "Put the sentences of both into one part."
                    )
                parts.append(part)

    questions: list[dict[str, Any]] = []
    raw_qa = data.get("qa", [])
    if not isinstance(raw_qa, list):
        problems.append(f'"qa" must be a list, but it is {_kind(raw_qa)}.')
    else:
        for number, raw in enumerate(raw_qa, start=1):
            question = _check_question(raw, number, deck, problems)
            if question is not None:
                questions.append(question)

    if problems:
        raise ScriptError("\n".join(problems))
    for part in parts:
        del part["number"]
    return {"wpm": float(wpm), "parts": parts, "qa": questions}


def _check_spoken(value: Any, who: str, problems: list[str]) -> bool:
    """One spoken text: a string with at least one word that the page could send in one message."""
    if not isinstance(value, str):
        problems.append(f"{who} must be text, but it is {_kind(value)}.")
        return False
    if not value.split():
        problems.append(f"{who} is empty. Write the words as they are spoken.")
        return False
    if len(value) > protocol.MAX_TEXT_CHARS:
        problems.append(
            f"{who} is {len(value)} characters long. One spoken sentence may have at most "
            f"{protocol.MAX_TEXT_CHARS} characters, so split it."
        )
        return False
    return True


def _check_part(raw: Any, number: int, deck: Deck | None, problems: list[str]) -> dict[str, Any] | None:
    before = len(problems)
    who = f"Part {number}"
    if not isinstance(raw, Mapping):
        problems.append(f"{who} must be an object with the keys slide and say, but it is {_kind(raw)}.")
        return None
    slide = raw.get("slide")
    if isinstance(slide, str) and slide:
        who = f'Part {number} (slide "{slide}")'
    _unknown_keys(raw, _PART_KEYS, who, problems)
    if "slide" not in raw:
        problems.append(f'{who} has no "slide". Name the slide this part is spoken on.')
    elif not isinstance(slide, str) or not slide:
        problems.append(f'{who}: "slide" must be a slide id, but it is {_kind(slide) if slide != "" else "empty"}.')
    elif deck is not None and not deck.has_slide(slide):
        problems.append(f'{who} names the slide "{slide}", which is not in the deck.')

    say = raw.get("say")
    if "say" not in raw:
        problems.append(f'{who} has no "say". It needs a list of spoken sentences.')
    elif not isinstance(say, list):
        problems.append(f'{who}: "say" must be a list of spoken sentences, but it is {_kind(say)}.')
    elif not say:
        problems.append(f'{who}: "say" is empty. A part needs at least one spoken sentence.')
    else:
        for index, sentence in enumerate(say, start=1):
            _check_spoken(sentence, f"{who}: sentence {index}", problems)

    pause = raw.get("pause_s", DEFAULT_PAUSE_S)
    if not _is_number(pause) or pause < 0:
        problems.append(f'{who}: "pause_s" must be a number of seconds, zero or more, but it is {_shown(pause)}.')
    if len(problems) > before:
        return None
    return {
        "slide": slide,
        "say": [str(sentence) for sentence in say],  # type: ignore[union-attr]
        "pause_s": float(pause),
        "number": number,
    }


def _check_question(raw: Any, number: int, deck: Deck | None, problems: list[str]) -> dict[str, Any] | None:
    before = len(problems)
    who = f"Question {number}"
    if not isinstance(raw, Mapping):
        problems.append(
            f"{who} must be an object with the keys ask, expect_slide and expect_blocks, but it is {_kind(raw)}."
        )
        return None
    _unknown_keys(raw, _QA_KEYS, who, problems)
    if "ask" not in raw:
        problems.append(f'{who} has no "ask". Write the question as it is spoken.')
    else:
        _check_spoken(raw["ask"], f'{who}: "ask"', problems)

    slide = raw.get("expect_slide")
    if slide is not None:
        if not isinstance(slide, str) or not slide:
            shown = _kind(slide) if slide != "" else "empty"
            problems.append(f'{who}: "expect_slide" must be a slide id or null, but it is {shown}.')
        elif deck is not None and not deck.has_slide(slide):
            problems.append(f'{who} expects the slide "{slide}", which is not in the deck.')
        elif deck is not None and not deck.slide(slide).listen:
            problems.append(
                f'{who} expects the slide "{slide}", but that slide does not listen, so no rule can ever show it.'
            )

    blocks = raw.get("expect_blocks", [])
    if not isinstance(blocks, list):
        problems.append(f'{who}: "expect_blocks" must be a list of block ids, but it is {_kind(blocks)}.')
        blocks = []
    known = {block.id for block in deck.blocks} if deck is not None else None
    seen: set[str] = set()
    for block in blocks:
        if not isinstance(block, str) or not block:
            shown = _kind(block) if block != "" else "empty"
            problems.append(f'{who}: "expect_blocks" must hold block ids, but one entry is {shown}.')
        elif block in seen:
            problems.append(f'{who} lists the block "{block}" twice.')
        elif known is not None and block not in known:
            problems.append(f'{who} expects the block "{block}", which is not in the block library.')
        if isinstance(block, str):
            seen.add(block)
    if len(problems) > before:
        return None
    return {"ask": raw["ask"], "expect_slide": slide, "expect_blocks": list(blocks)}


def load_script(path: str | Path, deck: Deck | None = None) -> dict[str, Any]:
    """Read a rehearsal script and validate it, against `deck` when one is given.

    Returns `{"wpm": float, "parts": [{"slide", "say", "pause_s"}], "qa": [{"ask", "expect_slide",
    "expect_blocks"}]}` with every default filled in. Raises `ScriptError` in plain words when
    the file is missing, is not JSON, has an unknown key, a wrong type, an empty "say", or names
    a slide or a block the deck does not have.
    """
    file = Path(path)
    try:
        text = file.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ScriptError(f"The rehearsal script {file} does not exist.") from None
    except IsADirectoryError:
        raise ScriptError(f"The rehearsal script {file} is a folder, not a file.") from None
    except PermissionError:
        raise ScriptError(
            f"The rehearsal script {file} cannot be opened, because this user has no permission for it."
        ) from None
    except UnicodeDecodeError:
        raise ScriptError(f"The rehearsal script {file} is not UTF-8 text. Save it as UTF-8 and try again.") from None
    except OSError as error:
        reason = (error.strerror or type(error).__name__).rstrip(".").lower()
        raise ScriptError(f"The rehearsal script {file} cannot be read ({reason}).") from None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise ScriptError(
            f"The rehearsal script {file} is not valid JSON. {json_mistake(error)}."
        ) from None
    except ValueError as error:  # for example a number with thousands of digits
        raise ScriptError(f"The rehearsal script {file} is not valid JSON: {error}.") from None
    except RecursionError:
        raise ScriptError(f"The rehearsal script {file} is nested too deeply to be a rehearsal script.") from None
    try:
        return check_script(data, deck)
    except ScriptError as error:
        raise ScriptError(f"The rehearsal script {file} has problems:\n{error}") from None


def script_duration_s(script: Mapping[str, Any], wpm: float | None = None) -> float:
    """How long the talk part of a checked script takes: every word at the pace, plus every pause."""
    pace = float(wpm) if wpm is not None else float(script["wpm"])
    words = sum(len(sentence.split()) for part in script["parts"] for sentence in part["say"])
    return words * 60.0 / pace + sum(float(part["pause_s"]) for part in script["parts"])


# ---------------------------------------------------------------------------- the results


@dataclass(frozen=True)
class Shown:
    """One time the page was told to put another slide on screen."""

    t: float
    slide: str
    cause: str
    """`start`, `rule`, `key`, `composed` or `sync`."""
    rule: str = ""
    """The rule that fired, when the cause is `rule`."""


@dataclass(frozen=True)
class WrongChange:
    """A change by rule to a slide that was neither being spoken nor next."""

    t: float
    from_slide: str
    to_slide: str
    rule: str
    speaking: str
    """The slide of the part that was being spoken."""
    said: str
    """The last words spoken before the change, as the director had heard them."""


@dataclass(frozen=True)
class PartResult:
    """How the deck followed one part of the script."""

    slide: str
    started_at: float
    """When the first word of the part began."""
    shown_at: float | None
    """When the deck put this slide on screen without the rehearsal's help: before the part began
    when the deck was early. None when it never did, so the part was missed."""
    lag_s: float | None
    """`shown_at - started_at`: negative when the deck was early, None when the part was missed."""
    cause: str
    """`rule:<rule id>`, `key` when the rehearsal had to press the key, `start` for the slide the deck
    starts on, `skipped` when the deck never showed the slide and had moved past it by the deadline, or
    `stopped` when the rehearsal stopped early during this part before its slide came up."""
    ticks: int
    """Requests sent while this part was being spoken, pause included, that Jev answered."""
    wrong_s: float
    """Seconds of this part in which the deck showed a slide that was neither this part's nor the previous part's."""


@dataclass(frozen=True)
class QaResult:
    """What happened after one question from the audience, against what the script expects."""

    ask: str
    expect_slide: str | None
    expect_blocks: tuple[str, ...]
    shown_slide: str | None
    """The slide a rule put on screen, or None."""
    shown_rule: str
    offered_blocks: tuple[str, ...]
    """The blocks of the composed slide that was offered in the tray, or empty."""
    ticks: int
    ok: bool
    """True when what happened is what the script expects. With both a slide and blocks expected, either is enough.
    A held-back composed slide is never ok: the rules wanted to offer it, and the presenter saw nothing."""
    held_back: tuple[str, ...] = ()
    """The blocks of a composed slide the rules would have offered, but kept out of the tray because a composed
    slide with half or more of the same blocks was dismissed less than `compose.dismiss_quiet_s` before. Empty
    when nothing was held back, and always empty when a composed slide was offered."""
    held_after_s: float | None = None
    """How long before the held-back slide the rehearsal had dismissed the composed slide it was like, or None."""


@dataclass(frozen=True)
class RehearsalReport:
    """The result of one rehearsal. `format_report` turns it into text."""

    parts: tuple[PartResult, ...]
    followed: int
    """How many parts' slides a rule put on screen."""
    missed: tuple[str, ...]
    """The slides the deck did not reach in time. The key was pressed for each, unless its part says `skipped`."""
    wrong_changes: tuple[WrongChange, ...]
    ticks: int
    """Requests that Jev answered, in the talk and in the Q&A."""
    failed: int
    """Requests that failed or timed out."""
    questions_per_tick: float | None
    """The median number of questions in one request. None when no request was sent."""
    input_tokens: int | None
    """Input tokens as the client reported them, or None when it reported none."""
    cost_usd: float | None
    """`input_tokens` at the price in the settings, or None."""
    median_lag_s: float | None
    """The median lag of the parts a rule reached. None when there is none."""
    worst_lag_s: float | None
    duration_s: float
    """How long the talk took on the virtual clock, from the first word to the end of the last pause."""
    simulated: bool
    """True when the answers did not come from Jev."""
    model: str
    """The model that was asked for, or "simulated". It can be an alias, such as `jev-latest`."""
    qa: tuple[QaResult, ...] = ()
    """The results of the Q&A leg, empty when it was not run."""
    shows: tuple[Shown, ...] = ()
    """Every slide change of the run in order, the starting slide first."""
    wpm: float = DEFAULT_WPM
    """The pace the script was spoken at."""
    failures: tuple[tuple[str, int], ...] = ()
    """Failed requests by kind (`timeout`, `rate_limit`, `auth` and so on, see `director.types.JevError`),
    the most frequent first."""
    stopped: str = ""
    """Why the rehearsal stopped before the end of the script, in plain words. Empty when it ran to the end.
    The report then holds only the parts that had begun."""
    dismiss_quiet_s: float = 60.0
    """`compose.dismiss_quiet_s` of the run, for the explanation of a held-back composed slide."""
    answered_by: tuple[str, ...] = ()
    """The models that answered, as the responses named them, in the order they first did. Empty for
    simulated answers and when no answer named its model. This is the name to pin before the talk."""

    @property
    def transitions(self) -> int:
        """Slide changes the script asks for: every part except one on the slide the deck starts on."""
        return sum(1 for part in self.parts if part.cause != "start")

    @property
    def passed(self) -> bool:
        """True when the run went to the end, every transition was followed by rule, and no rule went to a
        wrong slide."""
        return not self.stopped and self.followed == self.transitions and not self.wrong_changes


# ------------------------------------------------------------------------------- the run


@dataclass
class _Part:
    """One part of the script on the timeline, and what is known about it so far."""

    slide: str
    start: float
    end: float
    """The end of the pause after the part, which is the start of the next part."""
    deadline: float
    reached: bool = False
    shown_at: float | None = None
    cause: str = ""
    closed: bool = False
    """True once the deadline has passed: a later show of this slide no longer counts for this part."""
    ticks: int = 0


@dataclass(order=True)
class _Event:
    """Something that happens at a fixed time on the virtual clock."""

    t: float
    order: int
    kind: str = field(compare=False)
    """`interim`, `final`, `part`, `deadline` or `mark`."""
    text: str = field(compare=False, default="")
    utterance: int = field(compare=False, default=0)
    index: int = field(compare=False, default=-1)


def _reported_s(latency_ms: Any) -> float:
    """The latency a client reported, in seconds. Nothing usable counts as zero."""
    if isinstance(latency_ms, bool) or not isinstance(latency_ms, (int, float)) or not math.isfinite(latency_ms):
        return 0.0
    return max(0.0, float(latency_ms)) / 1000.0


class _Timed:
    """Wraps the Jev client so that a request takes time on the virtual clock.

    The answer is fetched first. Then the clock moves on by the latency, and everything that
    is due in that time (speech, a key press) is delivered while the request is still out.

    In real time, requests are never closer together than `wall_floor_s`, and a back-off that a
    failed request asked for is waited out, so that a live rehearsal sends no faster than the
    director does in the room.
    """

    def __init__(self, inner: JevClient, run: _Run, latency_s: float | None, wall_floor_s: float) -> None:
        self.inner = inner
        self.simulated = bool(inner.simulated)
        self._run = run
        self._latency_s = latency_s
        self._wall_floor_s = wall_floor_s
        self._wall_next = -math.inf
        """The monotonic wall time before which no request is sent."""

    async def _pace(self) -> None:
        """Wait in real time until the next request may go out."""
        wait = self._wall_next - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._wall_next = time.monotonic() + self._wall_floor_s

    def _back_off(self, failure: JevError) -> None:
        """Keep the next request back in real time for as long as a failed request asked for."""
        if failure.backoff_s > 0 and self._wall_floor_s > 0:
            self._wall_next = max(self._wall_next, time.monotonic() + failure.backoff_s)

    async def ask(self, state: Mapping[str, Any], questions: Questions, *, timeout: float) -> JevResult:
        """Ask the wrapped client, then let the latency pass on the virtual clock."""
        run = self._run
        started = run.clock.now()
        fixed = self._latency_s
        if fixed is not None and fixed > timeout:
            # In the room this request would be sent and then given up on. It is not sent here:
            # the answer would be thrown away, and against the real API it would only cost money.
            await run.advance_to(started + timeout)
            raise JevError(
                f"The rehearsal models a latency of {fixed:g} s, which is longer than the {timeout:g} s allowed.",
                kind="timeout",
            )
        await self._pace()
        wall = time.perf_counter()
        try:
            result = await self.inner.ask(state, questions, timeout=timeout)
        except JevError as failure:
            self._back_off(failure)
            waited = time.perf_counter() - wall
            if fixed is not None:
                took = fixed
            elif not self.simulated:
                took = waited
            else:
                took = timeout if failure.kind == "timeout" else 0.0
            await run.advance_to(started + min(took, timeout))
            if failure.backoff_s > 0:
                run.backoff_until = run.clock.now() + failure.backoff_s
            raise
        except Exception:
            # A client that breaks its promise and raises something else: the Director turns it
            # into a failed tick. The time it took still passes, as it would in the room.
            waited = time.perf_counter() - wall
            took = fixed if fixed is not None else (0.0 if self.simulated else waited)
            await run.advance_to(started + min(took, timeout))
            raise
        waited = time.perf_counter() - wall
        reported = _reported_s(result.latency_ms)
        if fixed is not None:
            took = fixed
        elif self.simulated:
            took = reported
        else:
            took = max(reported, waited)
        if took > timeout:
            # The Director would have stopped waiting at the timeout, so this answer never arrives.
            await run.advance_to(started + timeout)
            raise JevError(f"Jev's answer took {took:.2f} s, longer than the {timeout:g} s allowed.", kind="timeout")
        await run.advance_to(started + took)
        run.before_rules()
        return result

    async def aclose(self) -> None:
        """Nothing to do: whoever made the wrapped client closes it."""
        return None


class _Run:
    """One rehearsal in progress: the timeline, the director and the notes for the report."""

    def __init__(
        self,
        deck: Deck,
        settings: Settings,
        jev: JevClient,
        script: Mapping[str, Any],
        *,
        wpm: float,
        interim_every_s: float,
        latency_s: float | None,
        grace_s: float,
        recorder: Recorder | None,
        progress: Callable[[str], None] | None = None,
        wall_floor_s: float = 0.0,
    ) -> None:
        self.progress = progress
        self.deck = deck
        self.settings = settings
        self.script = script
        self.wpm = wpm
        self.word_s = 60.0 / wpm
        self.interim_every_s = interim_every_s
        self.grace_s = grace_s
        self.clock = VirtualClock()
        self.director = Director(
            deck,
            settings,
            _Timed(jev, self, latency_s, wall_floor_s),
            clock=self.clock,
            recorder=recorder,
            send=self._on_message,
        )
        self.messages: list[tuple[float, dict[str, Any]]] = []
        """Every message the Director would have sent to the page, with the clock time it was sent at."""
        self.shows: list[Shown] = [Shown(self.clock.now(), self.director.rules.on_screen, "start")]
        self.offers: list[tuple[float, tuple[str, ...]]] = []
        self.records: list[TickRecord] = []
        self.wrong: list[WrongChange] = []
        self.parts: list[_Part] = []
        self.events: list[_Event] = []
        self._next = 0
        self._order = 0
        self._utterance = 0
        self._last_request_at = -math.inf
        self.backoff_until = -math.inf
        self._spoken: list[tuple[float, str]] = []
        """Every word of the script with the time it was spoken in full, for the report."""
        self.talk_ended_at: float | None = None
        self._in_qa = False
        self.stop_reason = ""
        """Why the run stopped before the end of the script, or "" while it goes on."""
        self.failures: dict[str, int] = {}
        self._failing_since: float | None = None
        """When the current run of failed requests began, or None after an answer."""
        self._errors_in_row = 0
        self._before: Rules | None = None
        """A copy of the rules as they were just before the current Q&A tick, taken only while a dismissal
        is remembered."""
        self.held: list[tuple[float, tuple[str, ...]]] = []
        """Composed slides the rules kept out of the tray because one much like them had been dismissed:
        the time and the blocks."""
        self.last_dismissed_at: float | None = None

    # ------------------------------------------------------------ what the page gets

    @property
    def on_screen(self) -> str:
        return self.shows[-1].slide

    async def _on_message(self, message: dict[str, Any]) -> None:
        now = self.clock.now()
        self.messages.append((now, message))
        kind = message.get("type")
        if kind == "show":
            slide = str(message.get("slide", ""))
            if slide == self.on_screen:
                return  # a key press on the slide that is already up changes nothing on screen
            before = self.on_screen
            shown = Shown(now, slide, str(message.get("cause", "")), str(message.get("rule", "")))
            self.shows.append(shown)
            self._note_show(shown, before)
        elif kind == "composed":
            offer = message.get("offer")
            if isinstance(offer, Mapping):
                self.offers.append((now, tuple(str(block) for block in offer.get("blocks", ()))))

    def _speaking(self, now: float) -> int:
        """The index of the part being spoken at `now` (its pause included), or -1 when there are no parts."""
        index = -1
        for i, part in enumerate(self.parts):
            if part.start <= now:
                index = i
        return index

    def _note_show(self, shown: Shown, before: str) -> None:
        reaches_a_part = False
        for part in self.parts:
            if not part.closed and not part.reached and part.start <= shown.t and part.slide == shown.slide:
                part.reached = True
                part.shown_at = shown.t
                part.cause = f"rule:{shown.rule}" if shown.cause == "rule" else shown.cause
                reaches_a_part = True
        if shown.cause != "rule" or self._in_qa:
            return
        index = self._speaking(shown.t)
        if index < 0:
            return
        allowed = {self.parts[index].slide}
        if index + 1 < len(self.parts):
            allowed.add(self.parts[index + 1].slide)
        # A late change to the slide of the part just before, inside its grace time, is the deck
        # catching up. It counts for that part, so it is not a wrong change.
        if shown.slide not in allowed and not reaches_a_part:
            self.wrong.append(
                WrongChange(shown.t, before, shown.slide, shown.rule, self.parts[index].slide, self._said(shown.t))
            )

    def _said(self, now: float, words: int = 16) -> str:
        """The last words spoken in full by `now`."""
        heard = [word for t, word in self._spoken if t <= now + 1e-9]
        return " ".join(heard[-words:])

    # ------------------------------------------------------------------ the timeline

    def _add(self, t: float, kind: str, *, text: str = "", utterance: int = 0, index: int = -1) -> None:
        self.events.append(_Event(t, self._order, kind, text, utterance, index))
        self._order += 1

    def _speak(self, sentence: str, start: float) -> float:
        """Put one sentence on the timeline as one utterance. Returns the time its last word ends."""
        words = sentence.split()
        self._utterance += 1
        end = start + len(words) * self.word_s
        for i, word in enumerate(words):
            self._spoken.append((start + (i + 1) * self.word_s, word))
        if self.interim_every_s > 0:
            sent = 0
            step = 1
            while True:
                t = start + step * self.interim_every_s
                if t >= end - 1e-9:
                    break
                done = min(len(words), int((t - start) / self.word_s + 1e-9))
                if done > sent:
                    self._add(t, "interim", text=" ".join(words[:done]), utterance=self._utterance)
                    sent = done
                step += 1
        self._add(end, "final", text=sentence, utterance=self._utterance)
        return end

    def schedule_talk(self) -> None:
        """Lay out every part of the script from the current time on."""
        t = self.clock.now()
        for index, raw in enumerate(self.script["parts"]):
            start = t
            self._add(start, "part", index=index)
            words_before = 0
            for sentence in raw["say"]:
                # Each sentence starts from the part's start and a word count, so rounding never adds up.
                self._speak(sentence, start + words_before * self.word_s)
                words_before += len(sentence.split())
            t = start + words_before * self.word_s + float(raw["pause_s"])
            self.parts.append(_Part(raw["slide"], start, t, t + self.grace_s))
            self._add(t + self.grace_s, "deadline", index=index)
        self._add(t, "mark", text="talk_end")
        self.events.sort()

    async def _deliver(self, event: _Event) -> None:
        if event.kind in ("interim", "final"):
            await self.director.on_transcript(event.text, event.kind == "final", event.utterance, "replay")
        elif event.kind == "part":
            part = self.parts[event.index]
            if self.progress is not None:
                self.progress(
                    f"Part {event.index + 1} of {len(self.parts)} ({part.slide}), "
                    f"at {_clock(part.start)} of {_clock(self.parts[-1].end)}."
                )
            if self.on_screen == part.slide:
                # The deck is already there: it was early, or this is the slide it started on.
                stretch = self.shows[-1]
                part.reached = True
                part.shown_at = stretch.t
                part.cause = f"rule:{stretch.rule}" if stretch.cause == "rule" else stretch.cause
        elif event.kind == "deadline":
            await self._deadline(event.index)
        elif event.kind == "mark" and event.text == "talk_end":
            self.talk_ended_at = self.clock.now()

    async def _deadline(self, index: int) -> None:
        part = self.parts[index]
        part.closed = True
        if part.reached:
            return
        speaking = self._speaking(self.clock.now())
        if self.on_screen in {later.slide for later in self.parts[index + 1 : speaking + 1]}:
            # The deck went straight to a slide that has come up since. A presenter would not go back.
            part.cause = "skipped"
            return
        part.cause = "key"
        nxt = self.deck.next_of(self.on_screen) if self.deck.has_slide(self.on_screen) else None
        await self.director.on_key("next" if nxt is not None and nxt.id == part.slide else "goto", part.slide)

    async def advance_to(self, t: float) -> None:
        """Move the clock to `t`, delivering everything that is due on the way at its own time."""
        while self._next < len(self.events) and self.events[self._next].t <= t + 1e-12:
            event = self.events[self._next]
            self._next += 1
            if event.t > self.clock.now():
                self.clock.set(event.t)
            await self._deliver(event)
        if t > self.clock.now():
            self.clock.set(t)

    async def play(self, until: float | None = None) -> None:
        """Run the tick loop until every scheduled event has happened, and until `until` when given.

        This is `Director.run` without the sleeping: a request goes out as soon as the transcript
        has changed, the floor has passed and no request is out. `tick_once` itself says whether
        there is anything new to ask about.
        """
        floor = self.settings.tick.floor_s
        while not self.stop_reason:
            now = self.clock.now()
            ready_at = max(self._last_request_at + floor, self.backoff_until)
            if now < ready_at:
                # Wait out the floor, as the loop does. Speech that arrives in the meantime is heard.
                await self.advance_to(ready_at)
                continue
            record = await self.director.tick_once()
            if record is not None:
                self._last_request_at = now
                self._note_tick(record, now)
                if record.error and self.clock.now() <= now and floor <= 0:
                    # A request that fails in no time, with no floor, would be asked again at the
                    # same instant for ever. On a real clock some time always passes.
                    self.backoff_until = max(self.backoff_until, now + _RETRY_S)
                continue
            if self._next < len(self.events):
                await self.advance_to(self.events[self._next].t)
            elif until is not None and now < until:
                await self.advance_to(until)
            else:
                return

    def before_rules(self) -> None:
        """Called when an answer arrives, just before the rules read it.

        While the rules remember a dismissed composed slide in Q&A mode, keep a copy of them as
        they are now, so that `_note_tick` can ask what they would have done without the dismissal.
        """
        rules = self.director.rules
        if not self._in_qa or not rules.dismissed():
            self._before = None
            return
        # The deck and the settings never change, so the copy shares them.
        self._before = copy.deepcopy(rules, {id(rules.deck): rules.deck, id(rules.settings): rules.settings})

    def _held_back(self, record: TickRecord) -> tuple[str, ...]:
        """The blocks of the composed slide the rules would have offered on this tick without the last dismissal."""
        before, self._before = self._before, None
        decision = record.decision
        if before is None or record.error or decision.action == "offer_composed" or decision.rule == STALE.id:
            return ()
        # The same rules, the same answers, but a dismissal that is already forgotten.
        compose = replace(self.settings.compose, dismiss_quiet_s=-1.0)
        before.settings = replace(self.settings, compose=compose)
        without = before.tick(read_answers(record.answers), record.t)
        if without.action == "offer_composed" and without.offer is not None:
            return tuple(without.offer.blocks)
        return ()

    def _note_tick(self, record: TickRecord, asked_at: float) -> None:
        self.records.append(record)
        if record.error:
            kind = record.error.split(":", 1)[0].strip() or "error"
            self.failures[kind] = self.failures.get(kind, 0) + 1
            self._errors_in_row += 1
            if self._failing_since is None:
                self._failing_since = asked_at
            self._check_give_up(kind, record.error, asked_at)
            return
        self._errors_in_row = 0
        self._failing_since = None
        if self._in_qa:
            # A slide that ran out on this tick started a quiet time that the rehearsal did not start itself.
            since = self.director.rules.quiet_since()
            if since is not None and (self.last_dismissed_at is None or since > self.last_dismissed_at):
                self.last_dismissed_at = since
            held = self._held_back(record)
            if held:
                self.held.append((record.t, held))
            return
        index = self._speaking(asked_at)
        if index >= 0:
            self.parts[index].ticks += 1

    def _check_give_up(self, kind: str, error: str, now: float) -> None:
        """Stop the run when going on can only send requests that fail."""
        message = error.split(":", 1)[1].strip() if ":" in error else error
        if kind == "auth":
            self.stop_reason = f"TypeSafe refused the API key, so every further request would fail too. {message}"
        elif (
            self._failing_since is not None
            and self._errors_in_row >= self.settings.tick.errors_before_manual
            and now - self._failing_since >= GIVE_UP_S
        ):
            self.stop_reason = (
                f"Jev has not answered for {now - self._failing_since:.0f} s, {self._errors_in_row} requests in a row. "
                f"The last failure: {message}"
            )

    # --------------------------------------------------------------------- the Q&A

    async def questions(self, wait_s: float, gap_s: float | None) -> list[QaResult]:
        """The Q&A leg: every question with silence before it. See "Q&A" in the module docstring."""
        results: list[QaResult] = []
        self._in_qa = True
        await self.director.set_mode("qa")
        home = self.on_screen if self.deck.has_slide(self.on_screen) else self.deck.slides[-1].id
        timers = self.settings.timers
        # Long enough for the earlier words to leave `just_said` and for every hold and cooldown to end.
        settle = 1.0 + max(
            self.settings.window.just_said_s, timers.manual_hold_s, timers.min_on_screen_s, timers.cooldown_s
        )
        quiet = self.settings.compose.dismiss_quiet_s
        for raw in self.script["qa"]:
            if self.stop_reason:
                break
            now = self.clock.now()
            silence = settle if gap_s is None else gap_s
            if gap_s is None and self.last_dismissed_at is not None:
                # The rehearsal's own dismissal must not decide the next question: wait until the
                # rules have forgotten it. Silence sends no request, so this costs nothing.
                silence = max(silence, self.last_dismissed_at + quiet + 1.0 - now)
            await self.play(until=now + silence)
            if self.stop_reason:
                break
            start = self.clock.now()
            first_show, first_offer, first_tick = len(self.shows), len(self.offers), len(self.records)
            first_held = len(self.held)
            end = self._speak(raw["ask"], start)
            self.events.sort()
            await self.play(until=end + wait_s)

            by_rule = [shown for shown in self.shows[first_show:] if shown.cause == "rule"]
            offered = self.offers[first_offer:]
            shown_slide = by_rule[0].slide if by_rule else None
            blocks = offered[-1][1] if offered else ()
            held = self.held[first_held:]
            held_blocks = held[-1][1] if held and not blocks and shown_slide is None else ()
            held_after = None
            if held_blocks and self.last_dismissed_at is not None:
                held_after = held[-1][0] - self.last_dismissed_at
            expect_slide = raw["expect_slide"]
            expect_blocks = tuple(raw["expect_blocks"])
            slide_ok = expect_slide is not None and shown_slide == expect_slide
            blocks_ok = bool(expect_blocks) and shown_slide is None and set(expect_blocks) <= set(blocks)
            nothing_ok = (
                expect_slide is None and not expect_blocks and shown_slide is None and not blocks and not held_blocks
            )
            results.append(
                QaResult(
                    ask=raw["ask"],
                    expect_slide=expect_slide,
                    expect_blocks=expect_blocks,
                    shown_slide=shown_slide,
                    shown_rule=by_rule[0].rule if by_rule else "",
                    offered_blocks=blocks,
                    ticks=sum(1 for record in self.records[first_tick:] if not record.error),
                    ok=slide_ok or blocks_ok or nothing_ok,
                    held_back=held_blocks,
                    held_after_s=held_after,
                )
            )
            # Start the next question from the same place, as a presenter goes back to the closing slide.
            if self.director.rules.offer is not None:
                await self.director.dismiss_composed()
                self.last_dismissed_at = self.clock.now()
            if self.on_screen != home:
                await self.director.on_key("goto", home)
        return results

    # ------------------------------------------------------------------ the report

    def _wrong_seconds(self, index: int) -> float:
        part = self.parts[index]
        fine = {part.slide}
        if index > 0:
            fine.add(self.parts[index - 1].slide)
        total = 0.0
        end = min(part.end, self.clock.now())  # a run that stopped early has not reached the end of every part
        for i, shown in enumerate(self.shows):
            until = self.shows[i + 1].t if i + 1 < len(self.shows) else math.inf
            if shown.slide in fine:
                continue
            total += max(0.0, min(until, end) - max(shown.t, part.start))
        return total

    def report(self, qa: Sequence[QaResult]) -> RehearsalReport:
        parts: list[PartResult] = []
        now = self.clock.now()
        for index, part in enumerate(self.parts):
            if self.stop_reason and part.start > now:
                break  # the run stopped before this part began
            followed = part.reached
            shown_at = part.shown_at if followed else None
            cause = part.cause or ("stopped" if self.stop_reason and not part.closed else "key")
            parts.append(
                PartResult(
                    slide=part.slide,
                    started_at=part.start,
                    shown_at=shown_at,
                    lag_s=None if shown_at is None else shown_at - part.start,
                    cause=cause,
                    ticks=part.ticks,
                    wrong_s=self._wrong_seconds(index),
                )
            )
        lags = [p.lag_s for p in parts if p.cause.startswith("rule:") and p.lag_s is not None]
        tokens = [record.input_tokens for record in self.records if record.input_tokens is not None]
        input_tokens = sum(tokens) if tokens else None
        price = self.settings.jev.price_per_million_input_tokens_usd
        sizes = [len(record.question_keys) for record in self.records]
        start = self.parts[0].start if self.parts else 0.0
        ended = self.talk_ended_at if self.talk_ended_at is not None else self.clock.now()
        return RehearsalReport(
            parts=tuple(parts),
            followed=sum(1 for p in parts if p.cause.startswith("rule:")),
            missed=tuple(p.slide for p in parts if p.cause in ("key", "skipped") and p.shown_at is None),
            wrong_changes=tuple(self.wrong),
            ticks=self.director.ticks,
            failed=self.director.failed,
            questions_per_tick=float(statistics.median(sizes)) if sizes else None,
            input_tokens=input_tokens,
            cost_usd=None if input_tokens is None else input_tokens * price / 1_000_000,
            median_lag_s=float(statistics.median(lags)) if lags else None,
            worst_lag_s=max(lags) if lags else None,
            duration_s=ended - start,
            simulated=bool(self.director.jev.simulated),
            model=self.director.model,
            qa=tuple(qa),
            shows=tuple(self.shows),
            wpm=self.wpm,
            failures=tuple(sorted(self.failures.items(), key=lambda item: (-item[1], item[0]))),
            stopped=self.stop_reason,
            dismiss_quiet_s=self.settings.compose.dismiss_quiet_s,
            answered_by=tuple(self.director.answered_by),
        )


async def run_rehearsal(
    deck: Deck,
    settings: Settings,
    jev: JevClient,
    script: Mapping[str, Any],
    *,
    wpm: float | None = None,
    interim_every_s: float = 0.3,
    latency_s: float | None = None,
    grace_s: float = 6.0,
    qa: bool = False,
    recorder: Recorder | None = None,
    qa_wait_s: float = QA_WAIT_S,
    qa_gap_s: float | None = None,
    progress: Callable[[str], None] | None = None,
    wall_floor_s: float | None = None,
) -> RehearsalReport:
    """Play `script` to a real Director on a virtual clock and report how well the deck followed.

    `script` is what `load_script` returns. `wpm` replaces the pace in the script.
    `interim_every_s` is how often an interim transcript arrives (zero or less: finals only).
    `latency_s` fixes how long every request takes; None takes it from the client (see the
    module docstring). `grace_s` is how long after a part the deck may still reach its slide
    before the key is pressed. `qa=True` adds the Q&A leg: `qa_wait_s` is how long the
    rehearsal waits after each question before it reads what happened, and `qa_gap_s` the
    silence before each question (None: long enough for each question to stand on its own,
    see the module docstring). A `recorder` gets a meta line and then everything the Director
    records; hand it a fresh one. `progress`, when given, is called with one line of plain
    text as each part begins. `wall_floor_s` is the least real time between two requests: None
    gives `tick.floor_s` for a live client and zero for a simulated one (see "Real time" in the
    module docstring). The Jev client is not closed.
    """
    checked = check_script(script, deck)
    pace = float(wpm) if wpm is not None else float(checked["wpm"])
    if not math.isfinite(pace) or pace <= 0:
        raise ValueError(f"wpm must be a number above 0, got {wpm!r}")
    if latency_s is not None and (not math.isfinite(latency_s) or latency_s < 0):
        raise ValueError(f"latency_s must be zero or more, got {latency_s!r}")
    if not math.isfinite(grace_s) or grace_s < 0:
        raise ValueError(f"grace_s must be zero or more, got {grace_s!r}")
    if not math.isfinite(qa_wait_s) or qa_wait_s < 0:
        raise ValueError(f"qa_wait_s must be zero or more, got {qa_wait_s!r}")
    if not math.isfinite(interim_every_s):
        raise ValueError(f"interim_every_s must be a number, got {interim_every_s!r}")
    if qa_gap_s is not None and (not math.isfinite(qa_gap_s) or qa_gap_s < 0):
        raise ValueError(f"qa_gap_s must be zero or more, got {qa_gap_s!r}")
    if wall_floor_s is None:
        wall_floor_s = 0.0 if jev.simulated else settings.tick.floor_s
    if not math.isfinite(wall_floor_s) or wall_floor_s < 0:
        raise ValueError(f"wall_floor_s must be zero or more, got {wall_floor_s!r}")

    run = _Run(
        deck,
        settings,
        jev,
        checked,
        wpm=pace,
        interim_every_s=interim_every_s,
        latency_s=latency_s,
        grace_s=grace_s,
        recorder=recorder,
        progress=progress,
        wall_floor_s=wall_floor_s,
    )
    if recorder is not None:
        recorder.meta(settings=settings, deck=deck, simulated=bool(jev.simulated), model=run.director.model)
    run.schedule_talk()
    await run.play()
    results = await run.questions(qa_wait_s, qa_gap_s) if qa and checked["qa"] and not run.stop_reason else []
    return run.report(results)


# ---------------------------------------------------------------------------- the report


def _clock(seconds: float) -> str:
    """A time on the virtual clock as minutes and seconds, for example 3:07."""
    whole = int(seconds)
    return f"{whole // 60}:{whole % 60:02d}"


def _long(seconds: float) -> str:
    whole = int(round(seconds))
    return f"{whole // 60} min {whole % 60} s" if whole >= 60 else f"{seconds:.1f} s"


def _plural(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


_FAILURE_WORDS = {
    "timeout": "no answer in time",
    "rate_limit": "rate limit",
    "overloaded": "TypeSafe overloaded",
    "auth": "API key refused",
    "http": "error status from TypeSafe",
    "connection": "connection failed",
    "bad_response": "answer could not be read",
}


def _qa_line(result: QaResult, quiet_s: float) -> str:
    """One question from the audience: the question, then what was expected and what happened."""
    if result.expect_slide is not None and result.expect_blocks:
        expected = f'slide "{result.expect_slide}" or blocks {", ".join(result.expect_blocks)}'
    elif result.expect_slide is not None:
        expected = f'slide "{result.expect_slide}"'
    elif result.expect_blocks:
        expected = f"blocks {', '.join(result.expect_blocks)}"
    else:
        expected = "nothing"
    happened: list[str] = []
    if result.shown_slide is not None:
        happened.append(f'slide "{result.shown_slide}" shown by rule {result.shown_rule}')
    if result.offered_blocks:
        happened.append(f"composed slide offered with blocks {', '.join(result.offered_blocks)}")
    mark = "ok    " if result.ok else "NOT ok"
    ticks = _plural(result.ticks, "tick", "ticks")
    if not happened and result.held_back:
        when = f"{result.held_after_s:.0f} s before" if result.held_after_s is not None else "shortly before"
        return (
            f"  {mark}  {result.ask}\n          expected {expected}; "
            "got no composed slide, because the rules held one back "
            f"(blocks {', '.join(result.held_back)}). The rehearsal had dismissed a composed slide with half or more "
            f"of the same blocks {when}, or had let it run out, and such a slide stays out of the tray for {quiet_s:g} s "
            f"(compose.dismiss_quiet_s) ({ticks})."
        )
    got = " and ".join(happened) if happened else "nothing"
    return f"  {mark}  {result.ask}\n          expected {expected}; got {got} ({ticks})."


def _model_sentence(report: RehearsalReport) -> str:
    """Which model answered, for the first line of the report.

    The name that was asked for can be an alias. A rehearsal is only worth something for the talk
    if the talk asks the same model, so the report names the model that answered.
    """
    if report.simulated:
        return f"Model: {report.model}."
    answered = report.answered_by
    if not answered:
        if report.ticks == 0:
            return f"Model: {report.model}. No request was answered, so it is not known which model that is."
        return f"Model: {report.model}. No answer named the model that gave it."
    if len(answered) == 1:
        if answered[0] == report.model:
            return f"Model: {report.model}."
        return f"Model: {answered[0]}, asked for as {report.model}."
    names = f"{', '.join(answered[:-1])} and {answered[-1]}"
    return f"Models: {names} answered, asked for as {report.model}. The model changed during this run."


def _pin_lines(report: RehearsalReport) -> list[str]:
    """How to give the talk the model that this rehearsal ran on, when the settings ask for another name."""
    answered = report.answered_by
    if report.simulated or not answered or answered == (report.model,):
        return []
    if len(answered) == 1:
        return [
            f'To give the talk this same model, put model = "{answered[0]}" under [jev] in settings.toml. '
            f"{report.model} can point to a newer model by then."
        ]
    return [
        f"So this report mixes answers of {len(answered)} models. To rehearse and to give the talk on one model, "
        f'put its name under [jev] in settings.toml, for example model = "{answered[-1]}", and rehearse again.'
    ]


def format_report(report: RehearsalReport) -> str:
    """The report as plain text: one line per part, then the summary and the Q&A results.

    When the answers were simulated, the first line says so.
    """
    lines: list[str] = []
    if report.simulated:
        lines += [SIMULATED_LINE, ""]
    lines.append(
        f"Rehearsal: {_plural(len(report.parts), 'part', 'parts')}, {_long(report.duration_s)} of talk "
        f"at {report.wpm:g} words a minute. {_model_sentence(report)}"
    )
    lines += _pin_lines(report)
    if report.stopped:
        lines.append(
            f"The rehearsal stopped early, at {_clock(report.duration_s)}, so the table ends there. {report.stopped}"
        )
    lines.append("")

    width = max([len("slide")] + [len(part.slide) for part in report.parts])
    cause_width = max([len("cause")] + [len(part.cause) for part in report.parts])
    lines.append(
        f"  {'#':>3}  {'start':>6}  {'slide':<{width}}  {'lag':>8}  "
        f"{'cause':<{cause_width}}  {'ticks':>5}  {'wrong':>7}"
    )
    for number, part in enumerate(report.parts, start=1):
        lag = "missed" if part.lag_s is None else f"{part.lag_s:+.1f} s"
        lines.append(
            f"  {number:>3}  {_clock(part.started_at):>6}  {part.slide:<{width}}  {lag:>8}  "
            f"{part.cause:<{cause_width}}  {part.ticks:>5}  {part.wrong_s:>5.1f} s"
        )
    lines.append("")
    lines.append("lag: how long after the first word of the part its slide came up (minus: before it).")
    lines.append("wrong: seconds of the part with a slide on screen that was neither this part's nor the one before.")
    lines.append(
        "cause: the rule that brought the slide up; key when the rehearsal had to press the key; skipped when the "
        "deck had already moved past it; start for the slide the deck starts on."
    )
    lines.append("")

    before_stop = " before the rehearsal stopped" if report.stopped else ""
    lines.append(
        f"Followed by rule: {report.followed} of "
        f"{_plural(report.transitions, 'transition', 'transitions')}{before_stop}."
    )
    if report.missed:
        skipped = [part.slide for part in report.parts if part.cause == "skipped"]
        pressed = [part.slide for part in report.parts if part.cause == "key" and part.shown_at is None]
        if pressed:
            lines.append(f"Missed, so the key was pressed: {', '.join(pressed)}.")
        if skipped:
            lines.append(f"Never shown, because the deck had already moved past: {', '.join(skipped)}.")
    else:
        lines.append("No slide was missed.")
    if report.wrong_changes:
        lines.append(f"Changes by rule to a slide that was neither being spoken nor next: {len(report.wrong_changes)}.")
        for change in report.wrong_changes:
            lines.append(
                f'  at {_clock(change.t)}, from "{change.from_slide}" to "{change.to_slide}" by rule {change.rule}, '
                f'while "{change.speaking}" was being spoken, after the words: "{change.said}"'
            )
    else:
        lines.append("No change by rule went to a slide that was neither being spoken nor next.")
    if report.median_lag_s is not None and report.worst_lag_s is not None:
        lines.append(
            f"Lag of the slides a rule reached: median {report.median_lag_s:+.1f} s, worst {report.worst_lag_s:+.1f} s."
        )
    else:
        lines.append("Lag: no slide was reached by a rule, so there is nothing to measure.")
    per_tick = (
        "no request was sent"
        if report.questions_per_tick is None
        else f"{report.questions_per_tick:g} questions in a typical request"
    )
    lines.append(f"Requests: {report.ticks} answered, {report.failed} failed, {per_tick}.")
    if report.failures:
        reasons = ", ".join(f"{_FAILURE_WORDS.get(kind, kind)} {count}" for kind, count in report.failures)
        lines.append(
            f"Failed requests by reason: {reasons}. While Jev did not answer, the deck stayed where it was, "
            "so a slide missed near those failures says more about the connection than about Jev."
        )
    if report.input_tokens is None:
        lines.append("Input tokens: this client reported none, so there is no cost to show.")
    else:
        cost = f", about ${report.cost_usd:.4f}" if report.cost_usd is not None else ""
        lines.append(f"Input tokens: {report.input_tokens:,}{cost}.")

    if report.qa:
        good = sum(1 for result in report.qa if result.ok)
        held = sum(1 for result in report.qa if result.held_back)
        lines.append("")
        summary = f"Questions from the audience: {good} of {len(report.qa)} went as the script expects."
        if held:
            summary += (
                f" {_plural(held, 'question', 'questions')} got no composed slide because the rehearsal had just "
                "dismissed one much like it, or let it run out (see below)."
            )
        lines.append(summary)
        for result in report.qa:
            lines.append(_qa_line(result, report.dismiss_quiet_s))
    return "\n".join(lines)


# --------------------------------------------------------------------------- the command


@dataclass(frozen=True)
class Estimate:
    """What a live rehearsal is about to send, worked out before anything is sent."""

    requests: int
    input_tokens: int
    cost_usd: float


def estimate(
    deck: Deck, settings: Settings, script: Mapping[str, Any], *, wpm: float | None = None, qa: bool = False
) -> Estimate:
    """About how many requests a rehearsal sends, and about how many input tokens they hold.

    Requests: one for every `tick.floor_s` of speech, or one for every word when words come
    slower than that. Tokens: the size of a typical request for each part's slide, at four
    characters a token. Both are rough and on the high side; the API reports the real numbers.
    """
    pace = float(wpm) if wpm is not None else float(script["wpm"])
    word_s = 60.0 / pace
    every = max(settings.tick.floor_s, word_s, 0.05)
    heard = min(settings.window.just_said_max_words, int(settings.window.just_said_s / word_s) + 1)
    requests = 0
    tokens = 0.0

    def add(words: int, slide_id: str, mode: str) -> None:
        nonlocal requests, tokens
        count = max(1, math.ceil(words * word_s / every))
        slide = deck.slide(slide_id)
        questions = build_questions(
            deck=deck, on_screen=slide_id, mode=mode, covered=(), tick=0  # type: ignore[arg-type]
        )
        state = build_state(
            just_said=" ".join(["word"] * heard),
            on_this_slide=" ".join(["word"] * min(settings.window.on_this_slide_max_words, max(heard, words // 2))),
            title=slide.title,
            topic=slide.topic,
            questions=questions,
        )
        requests += count
        tokens += count * len(json.dumps({"state": state, "questions": questions})) / 4

    for part in script["parts"]:
        add(sum(len(sentence.split()) for sentence in part["say"]), part["slide"], "talk")
    if qa:
        for question in script["qa"]:
            add(len(question["ask"].split()), script["parts"][-1]["slide"], "qa")
    whole = int(math.ceil(tokens))
    return Estimate(requests, whole, whole * settings.jev.price_per_million_input_tokens_usd / 1_000_000)


TYPICAL_LATENCY_S = 0.15
"""A typical time for one answer from Jev, only for the estimate of how long a live rehearsal takes."""


def _announce(est: Estimate, settings: Settings, script: Mapping[str, Any], qa: bool) -> str:
    """What a live rehearsal is about to send, in plain words, for the person who has to say yes."""
    lines = [
        f"This rehearsal is about to send about {est.requests:,} requests to the TypeSafe API "
        f"(model {settings.jev.model}).",
        "Each request holds the last seconds of the rehearsal text, and this deck's slide topics and talking points.",
    ]
    if qa and script["qa"]:
        lines.append("The Q&A leg also sends the questions from the script and the topics of the prepared blocks.")
    lines.append(
        f"Estimated input: about {est.input_tokens:,} tokens, about ${est.cost_usd:.2f} "
        f"at ${settings.jev.price_per_million_input_tokens_usd:g} per million input tokens. Output tokens are free."
    )
    each = max(settings.tick.floor_s, TYPICAL_LATENCY_S)
    minutes = max(1, round(est.requests * each / 60))
    lines.append(
        f"It sends no faster than the director does in the room, one request every {settings.tick.floor_s:g} s "
        f"at most, so it takes about {_plural(minutes, 'minute', 'minutes')}. "
        "Ctrl+C stops it, and nothing more is sent after that."
    )
    return "\n".join(lines)


def _is_terminal(stream: Any) -> bool:
    """True when `stream` is a terminal. A missing, closed or detached stream is not."""
    try:
        return stream is not None and bool(stream.isatty())
    except (OSError, ValueError, AttributeError):
        return False


def _has_terminal() -> bool:
    """True when someone can answer a question typed on the keyboard."""
    return _is_terminal(sys.stdin)


def _ask(prompt: str) -> str:
    """Ask on the terminal and return the answer. The question goes where the person sees it, also when
    the output is written to a file. Raises EOFError when the input has ended."""
    out = sys.stdout if _is_terminal(sys.stdout) else sys.stderr
    out.write(prompt)
    out.flush()
    line = sys.stdin.readline()
    if not line:
        raise EOFError
    return line


QUIET_LOGGERS = ("httpx", "httpx2", "httpcore", "typesafe_sdk")
"""Loggers that report every request at the INFO level. A live rehearsal sends thousands, which would drown
the report and the progress lines, so they are held at WARNING unless --verbose was given."""


def cmd_rehearse(
    args: argparse.Namespace,
    *,
    make: Callable[..., JevClient] | None = None,
    ask: Callable[[str], str] | None = None,
    interactive: bool | None = None,
    wall_floor_s: float | None = None,
) -> int:
    """Run `python -m director rehearse`. Returns the exit code.

    0 when the run went to the end, every transition was followed by rule and no rule went to a
    slide that was neither being spoken nor next. 1 otherwise: a slide was missed, a rule went
    to a wrong slide, or the run stopped early (Jev refused the key, did not answer for a minute,
    or Ctrl+C was pressed). 2 when the script, the deck or the settings are not valid, or when
    nothing was sent because nobody said yes. `make`, `ask` and `interactive` stand in for the
    client factory, the prompt and the terminal check in tests, and `wall_floor_s` lets a test
    with a stand-in for the live client run without real-time pacing (see `run_rehearsal`).

    A live run (an API key and no --simulate) first prints what it is about to send and asks
    "Send these requests? [y/N]". --yes skips the question. Without a terminal and without
    --yes nothing is sent. A failed request in the middle of the run never ends it with a
    traceback: the report counts it, and says why when the run had to stop.
    """
    if getattr(args, "verbose", False):
        return _rehearse(args, make=make, ask=ask, interactive=interactive, wall_floor_s=wall_floor_s)
    loggers = [logging.getLogger(name) for name in QUIET_LOGGERS]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        if logger.getEffectiveLevel() < logging.WARNING:
            logger.setLevel(logging.WARNING)
    try:
        return _rehearse(args, make=make, ask=ask, interactive=interactive, wall_floor_s=wall_floor_s)
    finally:
        # Other commands, and tests in the same process, keep the levels they had.
        for logger, level in zip(loggers, levels):
            logger.setLevel(level)


def _rehearse(
    args: argparse.Namespace,
    *,
    make: Callable[..., JevClient] | None,
    ask: Callable[[str], str] | None,
    interactive: bool | None,
    wall_floor_s: float | None,
) -> int:
    """The body of `cmd_rehearse`, with the request loggers already quieted."""
    from .__main__ import _fail, _plain, _settings, load_env_file, missing_key_reason
    from .config import SettingsError
    from .deck import DeckError, load_deck
    from .jev import make_client

    try:
        if not args.simulate:
            # The key is only needed for a live run. Its value is never printed.
            load_env_file(Path(".env"))
        settings = _settings(args.settings)
        deck = load_deck(args.deck)
        script_path = Path(args.script) if args.script else Path(args.deck) / "rehearsal.json"
        script = load_script(script_path, deck)
    except (SettingsError, DeckError, ScriptError, OSError) as error:
        return _fail(f"Cannot rehearse: {_plain(error)}")
    if args.wpm is not None and (not math.isfinite(args.wpm) or args.wpm <= 0):
        return _fail(f"Cannot rehearse: --wpm must be a number above 0, but it is {args.wpm:g}.")

    try:
        client = (make or make_client)(deck, settings, simulate=bool(args.simulate))
    except JevError as error:
        return _fail(f"Cannot rehearse: {error}")

    async def close() -> None:
        await client.aclose()

    progress: Callable[[str], None] | None = None
    if client.simulated and not args.simulate:
        # Someone who left out --simulate may expect Jev. The reason never quotes the .env file.
        print(
            f"No API key was found, so the answers of this rehearsal are simulated and nothing is sent. {missing_key_reason()}",
            file=sys.stderr,
        )
    if not client.simulated:
        sizes = estimate(deck, settings, script, wpm=args.wpm, qa=bool(args.qa))
        plan = _announce(sizes, settings, script, bool(args.qa))
        print(plan)
        if not args.yes and not _is_terminal(sys.stdout) and _has_terminal():
            # The report goes to a file, but the person at the keyboard has to see what they say yes to.
            print(plan, file=sys.stderr)
        if not args.yes:
            has_terminal = _has_terminal() if interactive is None else interactive
            if not has_terminal:
                asyncio.run(close())
                return _fail(
                    "Nothing was sent: there is no terminal to ask on. "
                    "Run the command again with --yes to send without asking."
                )
            try:
                reply = (ask or _ask)("Send these requests? [y/N] ")
            except (EOFError, KeyboardInterrupt):
                print()
                reply = ""
            if reply.strip().lower() not in ("y", "yes"):
                asyncio.run(close())
                return _fail("Nothing was sent.")

        def progress(line: str) -> None:
            # A live run takes minutes. One line per part shows that it is still going.
            print(line, file=sys.stderr, flush=True)

    try:
        recorder = Recorder(args.record) if args.record else None
    except OSError as error:
        asyncio.run(close())
        return _fail(f"Cannot rehearse: the recording cannot be written ({_plain(error)}).")

    async def go() -> RehearsalReport:
        try:
            return await run_rehearsal(
                deck,
                settings,
                client,
                script,
                wpm=args.wpm,
                qa=bool(args.qa),
                recorder=recorder,
                progress=progress,
                wall_floor_s=wall_floor_s,
            )
        finally:
            await client.aclose()

    try:
        report = asyncio.run(go())
    except KeyboardInterrupt:
        print(
            "The rehearsal was stopped with Ctrl+C before the end, so there is no report. Nothing more is sent.",
            file=sys.stderr,
        )
        return 1
    finally:
        if recorder is not None:
            recorder.close()
    print(format_report(report))
    if recorder is not None and recorder.path is not None:
        print(f"\nRecording: {recorder.path}")
    return 0 if report.passed else 1


def register(sub: Any, common: Callable[[argparse.ArgumentParser], None]) -> None:
    """Add the `rehearse` command to the director's command line.

    `sub` is the argparse subparsers object of `python -m director`, and `common(parser)` adds
    the options every command has (--deck and --settings).
    """
    parser = sub.add_parser(
        "rehearse",
        help="play the written run-through of the talk to the director and report how well the deck followed",
    )
    common(parser)
    parser.add_argument(
        "--script", default=None, help="the rehearsal script (default: rehearsal.json in the deck folder)"
    )
    parser.add_argument(
        "--simulate", action="store_true", help="never call Jev; use the simulated client (word matching)"
    )
    parser.add_argument(
        "--wpm", type=float, default=None, help="words spoken per minute (default: the pace in the script)"
    )
    parser.add_argument("--qa", action="store_true", help="also ask the questions from the audience in the script")
    parser.add_argument("--record", default=None, metavar="PATH", help="write a recording that `replay` can read")
    parser.add_argument("--yes", action="store_true", help="send requests to the TypeSafe API without asking first")
    parser.set_defaults(run=cmd_rehearse)
