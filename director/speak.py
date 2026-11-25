"""`python -m director speak`: say the written run-through of the talk to a director that is running.

Someone who has cloned the repository starts `python -m director serve --simulate` in one
terminal, opens the stage page in a browser, runs `python -m director speak` in a second
terminal, and watches the deck follow the talk, with no microphone and no API key. The
presenter can do the same against the real Jev to watch a rehearsal on the real page.
It is the visible twin of `python -m director rehearse`, which plays the same script
in-process on a virtual clock and prints a report.

How it speaks
-------------
It connects to the director's WebSocket as a page of kind "monitor" and sends transcripts
with the source "replay", the way a speech recognizer delivers them: for every sentence, an
interim transcript that holds the whole text of the utterance so far and grows by
`INTERIM_WORDS` words at the pace of --wpm, and then the final. Whole sentences sent as one
final each would not move the deck: that is one tick per sentence, and the rules want the
same answer on several ticks in a row. Each sentence is one utterance, and the utterance
number goes up by one per sentence. The first number is taken from the wall clock, so that two
runs never use the same numbers in one recording. (The director keeps the connections of its
pages apart, so a second run that started again from 1 would be heard as well.)
After a part, its `pause_s` of silence follows.

Before it speaks it reads /api/health and says in one line where the director is, whether
Jev is live or SIMULATED there, how many parts it will speak and about how long that takes.
It then checks that the director's deck knows every slide of the script, and stops before
speaking when it does not.

Where the run starts
--------------------
--from and --to speak only a range of parts, named by slide id (the first part on that slide;
for --to, the first one at or after --from). Giving --from presses no key by itself. Only when
the director is neither on the slide of the part before the range nor on the first slide of
the range does it say so and send the protocol's key message to go to the first slide of the
range, so the run starts from a known place. Without --from the same holds for the first part.
When the director is in Q&A mode and talk parts are to be spoken, it is switched to talk mode
first, and it says so.

Q&A
---
--qa asks the script's audience questions after the talk parts: it switches the director to
Q&A mode with the protocol's mode message, says each question at the same pace, waits
--qa-wait seconds after it (12 by default, long enough to watch what happens), and switches
back to talk mode at the end, also after Ctrl+C. --qa-only skips the talk and asks only the
questions; it cannot be combined with --from or --to. (A range given with --from and --to
always holds at least one part, because --to before --from is refused.)

The terminal
------------
While it speaks, the terminal is a simple teleprompter: the slide id of the part as a
heading, each sentence as it begins, and one line whenever the director changes the slide,
with what caused it and how long after the first word of the part that belongs to that slide.
At the end comes a short summary: how many of the parts' slides came up by rule, and the lags.
With a simulated director the first and the last line say that the answers are word matching,
not Jev's.

Stopping
--------
Ctrl+C stops at once: the final transcript of a sentence that was cut off is not sent, the mode
is put back when --qa had changed it, the connection is closed, and the summary so far is
printed. Exit codes: 0 when everything was spoken, 1 when it was interrupted or the director
went away midway, 2 when it could not start (no director at the address, a bad option, a script
that cannot be read, a slide the director's deck does not have).

Two speakers at once
--------------------
The director hears every page. When the stage page's microphone is on while this command
speaks, the words of both reach Jev, mixed in the order they were heard. Each word is counted
once, but the deck then follows a mixture of the script and the room. Turn the microphone off
(key m) while this command speaks.

Time comes through an injectable `sleep` and `now`, so tests do not wait in real time.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence
from urllib.parse import urlsplit

import aiohttp

from .rehearse import ScriptError, load_script, script_duration_s

__all__ = [
    "Change",
    "DEFAULT_URL",
    "INTERIM_WORDS",
    "PartLog",
    "QA_WAIT_S",
    "QuestionLog",
    "SIMULATED_FIRST",
    "SIMULATED_LAST",
    "SpeakError",
    "Speaker",
    "base_url",
    "cmd_speak",
    "format_summary",
    "register",
    "select_parts",
    "sentence_events",
]

Sleep = Callable[[float], Awaitable[None]]
Now = Callable[[], float]
Out = Callable[[str], None]

DEFAULT_URL = "http://localhost:8765"
INTERIM_WORDS = 2
"""How many words an interim transcript grows by. At 150 words a minute that is one every 0.8 seconds."""
QA_WAIT_S = 12.0
"""How long to wait after a question from the audience, so that a person can watch what happens."""
SETTLE_S = 3.0
"""After the last part, how long to wait for its slide to come up before the summary is printed."""
POLL_S = 0.1
"""How often a wait for the director looks again."""
NETWORK_TIMEOUT_S = 5.0
"""The longest one request to the director, or the WebSocket handshake, may take."""
CLOSE_TIMEOUT_S = 2.0
"""How long closing the connection and putting the mode back may take after Ctrl+C."""

SIMULATED_FIRST = "SIMULATED answers (word matching), not Jev"
"""Part of the first line when the director runs on the simulated client."""
SIMULATED_LAST = (
    "These answers were SIMULATED (word matching), not Jev's. "
    "They show that the plumbing and the rules work, not how Jev judges a talk."
)
"""The last line when the director runs on the simulated client."""

START_HINT = "Start one with `python -m director serve` (add --simulate to run without an API key)"


class SpeakError(Exception):
    """The command cannot start or cannot go on. The message is one or two plain sentences."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


class _Gone(Exception):
    """The connection to the director was lost while speaking."""


# --------------------------------------------------------------------------- pure helpers


def base_url(text: str) -> str:
    """The director's address as `scheme://host:port`, from what was given with --url.

    A missing scheme means http. Raises `SpeakError` for an address that is not http or https.
    """
    raw = text.strip()
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        raise SpeakError(f"--url {text!r} is not an address. Give one like {DEFAULT_URL}.") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SpeakError(f"--url {text!r} is not an http address. Give one like {DEFAULT_URL}.")
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")


def _ws_url(base: str) -> str:
    return ("wss" + base[len("https"):] if base.startswith("https") else "ws" + base[len("http"):]) + "/ws"


def sentence_events(sentence: str, wpm: float, step: int = INTERIM_WORDS) -> list[tuple[float, str, bool]]:
    """How one sentence is said: a list of (wait before it, text, final).

    The interim texts grow by `step` words, each after the time those words take at `wpm`, and
    the final follows when the last word has been said. The waits add up to the sentence's
    words times `60 / wpm` seconds.
    """
    words = sentence.split()
    word_s = 60.0 / wpm
    events: list[tuple[float, str, bool]] = []
    said = 0
    for count in range(step, len(words), step):
        events.append(((count - said) * word_s, " ".join(words[:count]), False))
        said = count
    events.append(((len(words) - said) * word_s, " ".join(words), True))
    return events


def select_parts(
    parts: Sequence[Mapping[str, Any]], first: str | None, last: str | None
) -> tuple[int, int]:
    """The indices [start, end) of the parts from slide `first` to slide `last`, both included.

    `first` is the first part on that slide; `last` the first part on that slide at or after
    `first`. Raises `SpeakError` for a slide no part is on, or for --to before --from.
    """
    slides = [str(part["slide"]) for part in parts]
    shown = ", ".join(dict.fromkeys(slides))

    def find(slide: str, option: str, after: int = 0) -> int:
        for index in range(after, len(slides)):
            if slides[index] == slide:
                return index
        if slide in slides:
            raise SpeakError(
                f'--to "{slide}" comes before --from in the script. Give the earlier slide with --from.'
            )
        raise SpeakError(f'{option} "{slide}": no part of the script is on that slide. The slides are: {shown}.')

    start = find(first, "--from") if first is not None else 0
    end = find(last, "--to", start) + 1 if last is not None else len(parts)
    return start, end


def _duration(seconds: float) -> str:
    whole = int(round(seconds))
    return f"{whole // 60} min {whole % 60} s" if whole >= 60 else f"{whole} s"


def _plural(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


# ------------------------------------------------------------------------------ the record


@dataclass(frozen=True)
class Change:
    """The director put another slide on screen while this command ran."""

    t: float
    """Seconds since the run started."""
    slide: str
    cause: str
    """`rule`, `key`, `composed` or `sync`, as in the show message."""
    rule: str = ""
    part: int | None = None
    """The index of the part this slide belongs to, or None when no part near the one being spoken is on it."""
    during_qa: bool = False
    """The change came while the questions from the audience were being asked."""


@dataclass
class PartLog:
    """What happened to one part of the range."""

    slide: str
    started_at: float | None = None
    """When its first word began, in seconds since the run started. None when it was never reached."""
    finished: bool = False
    shown_at: float | None = None
    """When a rule put its slide on screen: possibly before the part began. None when no rule did."""
    rule: str = ""
    on_screen_at_start: bool = False
    """The slide was already on screen when the run started, so no change was needed."""

    @property
    def lag_s(self) -> float | None:
        """How long after the first word of the part a rule brought its slide up (negative: before it)."""
        if self.shown_at is None or self.started_at is None:
            return None
        return self.shown_at - self.started_at


@dataclass
class QuestionLog:
    """What happened after one question from the audience."""

    ask: str
    asked: bool = False
    shown: list[str] = field(default_factory=list)
    offered: list[str] = field(default_factory=list)
    """Titles of composed slides offered in the tray."""


# ------------------------------------------------------------------------------ the speaker


class Speaker:
    """Says a range of the script to a running director over its WebSocket, and keeps the record.

    `out` prints one line of the teleprompter. `sleep` and `now` are the pace of speech and the
    clock the lags are measured with; tests pass fake ones. Network waits always use real time.
    """

    def __init__(
        self,
        url: str,
        script: Mapping[str, Any],
        *,
        start: int = 0,
        end: int | None = None,
        talk: bool = True,
        qa: bool = False,
        wpm: float | None = None,
        qa_wait_s: float = QA_WAIT_S,
        settle_s: float = SETTLE_S,
        out: Out = print,
        sleep: Sleep = asyncio.sleep,
        now: Now = time.monotonic,
        first_utterance: int | None = None,
    ) -> None:
        self.url = base_url(url)
        self.script = script
        all_parts = list(script["parts"])
        self.start = start
        self.end = len(all_parts) if end is None else end
        self.parts: list[Mapping[str, Any]] = all_parts[self.start:self.end] if talk else []
        self.before: str | None = str(all_parts[self.start - 1]["slide"]) if talk and self.start > 0 else None
        self.questions: list[Mapping[str, Any]] = list(script.get("qa", [])) if qa else []
        self.qa = qa
        self.wpm = float(wpm) if wpm is not None else float(script["wpm"])
        self.qa_wait_s = qa_wait_s
        self.settle_s = settle_s
        self._out = out
        self._sleep = sleep
        self._now = now
        # A run never reuses a number of an earlier run, so the utterances of two runs stay apart in a recording.
        self.utterance = (first_utterance if first_utterance is not None else int(time.time() * 1000)) - 1

        self.simulated = False
        self.model = ""
        self.on_screen = ""
        self.mode = "talk"
        self.deck_slides: list[str] = []
        self.part_logs = [PartLog(slide=str(part["slide"])) for part in self.parts]
        self.question_logs = [QuestionLog(ask=str(q["ask"])) for q in self.questions]
        self.changes: list[Change] = []
        self.outcome = "not started"
        """`done`, `interrupted`, `gone`, or `not started` while it has not begun to speak."""
        self.started = False

        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader: asyncio.Task[None] | None = None
        self._hello = asyncio.Event()
        self._gone = asyncio.Event()
        self._closing = False
        self._t0 = 0.0
        self._speaking = -1  # the part being spoken, or -1 before the first
        self._question = -1
        self._qa_on = False
        self._own_key: str | None = None

    # ----------------------------------------------------------- what it will do

    def duration_s(self) -> float:
        """About how long the run takes: the talk parts at the pace, and each question with its wait."""
        speech = script_duration_s({"parts": self.parts}, self.wpm) if self.parts else 0.0
        asks = sum(len(str(q["ask"]).split()) for q in self.questions) * 60.0 / self.wpm
        return speech + asks + self.qa_wait_s * len(self.questions)

    def plan_line(self, health: Mapping[str, Any]) -> str:
        """The one line said before speaking: where, live or simulated, what and how long."""
        if health.get("jev") == "live":
            who = f"Jev is live (model {health.get('model', 'unknown')})"
        else:
            who = SIMULATED_FIRST
        what: list[str] = []
        if self.parts:
            what.append(_plural(len(self.parts), "part", "parts"))
        if self.questions:
            asks = _plural(len(self.questions), "question", "questions")
            what.append(f"{asks} with {self.qa_wait_s:g} s after each")
        about = " and ".join(what) if what else "nothing"
        return (
            f"Director at {self.url}: {who}. Speaking {about}, about {_duration(self.duration_s())} "
            f"at {self.wpm:g} words a minute."
        )

    # -------------------------------------------------------------------- network

    async def health(self) -> dict[str, Any]:
        """Ask /api/health. Raises `SpeakError` (code 2) when no director answers there."""
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=NETWORK_TIMEOUT_S))
        try:
            async with self._session.get(self.url + "/api/health", allow_redirects=False) as response:
                body = await response.text(errors="replace")
                status = response.status
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
            raise SpeakError(f"There is no director at {self.url}. {START_HINT}, or give its address with --url.")
        if status == 403:
            raise SpeakError(
                f"The director at {self.url} refused the request (status 403). Use the address it printed when it "
                "started, such as http://localhost:8765."
            )
        try:
            data = json.loads(body) if status == 200 else None
        except ValueError:
            data = None
        if not isinstance(data, dict) or data.get("ok") is not True:
            raise SpeakError(
                f"Something answers at {self.url}, but it is not a director (status {status}). "
                f"{START_HINT}, or give its address with --url."
            )
        self.simulated = data.get("jev") != "live"
        self.model = str(data.get("model", ""))
        self.on_screen = str(data.get("on_screen", ""))
        self.mode = str(data.get("mode", "talk"))
        return data

    async def connect(self) -> None:
        """Open the WebSocket as a monitor page and wait for the director's hello. Raises `SpeakError` (code 2)."""
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=NETWORK_TIMEOUT_S))
        try:
            self._ws = await asyncio.wait_for(
                self._session.ws_connect(_ws_url(self.url), autoping=True),
                NETWORK_TIMEOUT_S,
            )
        except aiohttp.WSServerHandshakeError as error:
            raise SpeakError(
                f"The director at {self.url} refused the WebSocket connection (status {error.status}). "
                "Use the address it printed when it started."
            ) from None
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
            raise SpeakError(
                f"The director at {self.url} did not accept a connection. {START_HINT}, and run this command again."
            ) from None
        self._reader = asyncio.create_task(self._read(), name="speak-reader")
        try:
            await self._send({"type": "hello", "page": "monitor"})
            waits = [asyncio.ensure_future(self._hello.wait()), asyncio.ensure_future(self._gone.wait())]
            try:
                await asyncio.wait(waits, timeout=NETWORK_TIMEOUT_S, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for wait in waits:
                    wait.cancel()
        except _Gone:
            pass
        if not self._hello.is_set():
            raise SpeakError(
                f"The director at {self.url} did not greet this command after it connected. {START_HINT}, "
                "and run this command again."
            )

    async def _send(self, message: Mapping[str, Any]) -> None:
        ws = self._ws
        if ws is None or ws.closed or self._gone.is_set():
            raise _Gone
        try:
            await ws.send_str(json.dumps(message, ensure_ascii=False))
        except (aiohttp.ClientError, OSError, RuntimeError):
            raise _Gone from None

    async def _read(self) -> None:
        """Read what the director sends until the connection ends."""
        assert self._ws is not None
        try:
            async for frame in self._ws:
                if frame.type != aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    message = json.loads(frame.data)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self._on_message(message)
        except (aiohttp.ClientError, OSError):
            pass
        finally:
            self._gone.set()

    def _on_message(self, message: Mapping[str, Any]) -> None:
        kind = message.get("type")
        if kind == "hello":
            self.simulated = message.get("jev") != "live"
            self.model = str(message.get("model", self.model))
            self.on_screen = str(message.get("on_screen", self.on_screen))
            self.mode = str(message.get("mode", self.mode))
            slides = message.get("slides")
            if isinstance(slides, list):
                self.deck_slides = [str(s.get("id")) for s in slides if isinstance(s, dict)]
            self._hello.set()
        elif kind == "show":
            self._on_show(str(message.get("slide", "")), str(message.get("cause", "")), str(message.get("rule", "")))
        elif kind == "status":
            self.mode = str(message.get("mode", self.mode))
        elif kind == "composed" and self.started:
            offer = message.get("offer")
            if isinstance(offer, dict):
                title = str(offer.get("title") or offer.get("headline") or "untitled")
                blocks = ", ".join(str(b) for b in offer.get("blocks", []) if isinstance(b, str))
                if 0 <= self._question < len(self.question_logs):
                    self.question_logs[self._question].offered.append(title)
                self._out(f'  >> a composed slide is waiting in the tray: "{title}" (blocks {blocks or "none"})')

    def _elapsed(self) -> float:
        return self._now() - self._t0

    def _belongs(self, slide: str) -> int | None:
        """The part near the one being spoken (the one before, itself, or the next) that is on `slide`."""
        here = self._speaking
        for index in (here, here + 1, here - 1):
            if 0 <= index < len(self.part_logs) and self.part_logs[index].slide == slide:
                return index
        return None

    def _on_show(self, slide: str, cause: str, rule: str) -> None:
        if not slide or slide == self.on_screen:
            return
        self.on_screen = slide
        if not self.started:
            return
        t = self._elapsed()
        part = self._belongs(slide)
        if self._qa_on:
            part = None
        change = Change(t=t, slide=slide, cause=cause, rule=rule, part=part, during_qa=self._qa_on)
        self.changes.append(change)
        if cause == "rule" and part is not None and self.part_logs[part].shown_at is None:
            self.part_logs[part].shown_at = t
            self.part_logs[part].rule = rule
        if 0 <= self._question < len(self.question_logs):
            self.question_logs[self._question].shown.append(slide)
        self._out(self._change_line(change))

    def _change_line(self, change: Change) -> str:
        if change.cause == "rule":
            how = f"by rule {change.rule}" if change.rule else "by a rule"
        elif change.cause == "key":
            how = "by this command's key message" if change.slide == self._own_key else "by a key on a page"
        elif change.cause == "composed":
            how = "the composed slide was accepted"
        else:
            how = "the director went back to it"
        when = ""
        if change.during_qa:
            pass
        elif change.part is not None:
            log = self.part_logs[change.part]
            if log.started_at is not None:
                when = f", {change.t - log.started_at:.1f} s after the first word of its part"
            else:
                when = ", before its part began"
        elif change.cause == "rule":
            when = ", but no part near the one being spoken is about that slide"
        return f'  >> now on "{change.slide}": {how}{when}'

    # ----------------------------------------------------------------- speaking

    async def _wait(self, seconds: float) -> None:
        """Sleep `seconds` on the speaker's clock, and stop at once when the director goes away."""
        if self._gone.is_set():
            raise _Gone
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        sleeping = asyncio.ensure_future(self._sleep(seconds))
        gone = asyncio.ensure_future(self._gone.wait())
        try:
            await asyncio.wait({sleeping, gone}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (sleeping, gone):
                if not task.done():
                    task.cancel()
        if sleeping.done() and not sleeping.cancelled() and sleeping.exception() is not None:
            raise sleeping.exception()  # type: ignore[misc]
        if not sleeping.done() or sleeping.cancelled():
            raise _Gone

    async def say(self, sentence: str) -> None:
        """Say one sentence as one utterance: growing interims at the pace, then the final."""
        self.utterance += 1
        for wait, text, final in sentence_events(sentence, self.wpm):
            await self._wait(wait)
            # A sentence that was cut off by Ctrl+C never gets here, so no final is sent for it.
            await self._send(
                {"type": "transcript", "text": text, "final": final, "utterance": self.utterance, "source": "replay"}
            )

    async def _until(self, condition: Callable[[], bool], seconds: float) -> None:
        """Wait on the speaker's clock until `condition` holds or `seconds` have passed."""
        waited = 0.0
        while not condition() and waited < seconds:
            await self._wait(POLL_S)
            waited += POLL_S

    async def _answered(self, condition: Callable[[], bool]) -> None:
        """Wait in real time for the director to answer a key or mode message, at most `NETWORK_TIMEOUT_S`.

        This is a network wait, not speech, so it does not use the speaker's clock.
        """
        deadline = time.monotonic() + NETWORK_TIMEOUT_S
        while not condition() and time.monotonic() < deadline:
            if self._gone.is_set():
                raise _Gone
            await asyncio.sleep(0.01)

    async def _prepare(self) -> None:
        """Bring the director to a known place before the first word."""
        if not self.parts:
            return
        first = self.part_logs[0].slide
        if self.mode == "qa":
            self._out("The director is in Q&A mode. Switching it to talk mode for the talk.")
            await self._send({"type": "mode", "mode": "talk"})
            await self._answered(lambda: self.mode == "talk")
        allowed = {first} if self.before is None else {first, self.before}
        if self.on_screen not in allowed:
            if self.before is None:
                where = f'not "{first}", where the script begins'
            else:
                where = f'neither "{self.before}" (the part before the range) nor "{first}"'
            self._out(
                f'The director shows "{self.on_screen}", {where}. '
                f'Asking it to go to "{first}", so the run starts from a known place.'
            )
            self._own_key = first
            await self._send({"type": "key", "action": "goto", "slide": first})
            await self._answered(lambda: self.on_screen == first)
        self.part_logs[0].on_screen_at_start = self.on_screen == first

    async def _talk(self) -> None:
        total = len(self.parts)
        whole = len(self.script["parts"])
        for index, part in enumerate(self.parts):
            log = self.part_logs[index]
            self._speaking = index
            log.started_at = self._elapsed()
            where = f"part {self.start + index + 1} of {whole}"
            if total != whole:
                where += f", {index + 1} of {total} in this run"
            if self.on_screen == log.slide:
                where += ", already on screen"
            self._out(f"== {log.slide} ({where}) ==")
            for sentence in part["say"]:
                self._out(f"  {sentence}")
                await self.say(str(sentence))
            await self._wait(float(part.get("pause_s", 0.0)))
            log.finished = True
        if self.part_logs:
            last = self.part_logs[-1]
            await self._until(lambda: self.on_screen == last.slide, self.settle_s)

    async def _ask(self) -> None:
        total = len(self.questions)
        self._out("== Q&A ==")
        if self.mode != "qa":
            self._qa_on = True
            await self._send({"type": "mode", "mode": "qa"})
            await self._answered(lambda: self.mode == "qa")
        self._qa_on = True
        for index, question in enumerate(self.questions):
            self._question = index
            qlog = self.question_logs[index]
            self._out(f"== question {index + 1} of {total} ==")
            self._out(f"  {question['ask']}")
            await self.say(str(question["ask"]))
            qlog.asked = True
            await self._wait(self.qa_wait_s)
            if not qlog.shown and not qlog.offered:
                self._out("  .. nothing changed on screen")
        self._question = -1

    async def run(self) -> str:
        """Speak, and put the director back as it was found. Returns the outcome: done, interrupted or gone.

        Call `health` and `connect` first. Ctrl+C (the task being cancelled) ends it as `interrupted`.
        """
        self.started = True
        self._t0 = self._now()
        try:
            await self._prepare()
            await self._talk()
            if self.qa:
                await self._ask()
            self.outcome = "done"
        except _Gone:
            self.outcome = "gone"
        except asyncio.CancelledError:
            self.outcome = "interrupted"
            task = asyncio.current_task()
            if task is not None and hasattr(task, "uncancel"):
                task.uncancel()  # so that the clean-up below can still wait for the network
        finally:
            await self.restore()
        return self.outcome

    async def restore(self) -> None:
        """Put talk mode back when the Q&A had switched it, and close the connection."""
        if self._qa_on and not self._gone.is_set():
            self._qa_on = False
            with contextlib.suppress(_Gone, asyncio.TimeoutError):
                await asyncio.wait_for(self._send({"type": "mode", "mode": "talk"}), CLOSE_TIMEOUT_S)
                self._out("The director is back in talk mode.")
        await self.aclose()

    async def aclose(self) -> None:
        """Close the connection and the session. Safe to call twice."""
        self._closing = True
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._ws.close(), CLOSE_TIMEOUT_S)
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(BaseException):
                await self._reader
        if self._session is not None:
            with contextlib.suppress(Exception):
                await self._session.close()
            self._session = None

    def unknown_slides(self) -> list[tuple[int, str]]:
        """Parts of the whole script (1-based number, slide) whose slide the director's deck does not have."""
        known = set(self.deck_slides)
        return [
            (number, str(part["slide"]))
            for number, part in enumerate(self.script["parts"], start=1)
            if str(part["slide"]) not in known
        ]


# ------------------------------------------------------------------------------ the summary


def format_summary(speaker: Speaker) -> list[str]:
    """The lines printed at the end: how the deck followed, and, when simulated, the honest last line."""
    lines: list[str] = []
    logs = speaker.part_logs
    spoken = sum(1 for log in logs if log.finished)
    if speaker.outcome == "interrupted":
        lines.append(f"Stopped with Ctrl+C after {spoken} of {_plural(len(logs), 'part', 'parts')}.")
    elif speaker.outcome == "gone":
        lines.append(f"The director went away after {spoken} of {_plural(len(logs), 'part', 'parts')}.")
    if logs:
        span = f"{logs[0].slide} to {logs[-1].slide}"
        lines.append(f"Spoken: {spoken} of {_plural(len(logs), 'part', 'parts')} ({span}).")
        begun = [log for log in logs if log.started_at is not None and not log.on_screen_at_start]
        reached = [log for log in begun if log.shown_at is not None]
        lines.append(
            f"Came up by rule: {len(reached)} of {_plural(len(begun), 'slide', 'slides')} that had to come up."
        )
        missed = [log.slide for log in begun if log.shown_at is None]
        if missed:
            lines.append(f"Not brought up by a rule: {', '.join(missed)}.")
        lags = [log.lag_s for log in reached if log.lag_s is not None]
        if lags:
            lines.append(
                f"Lag after the first word of the part: median {statistics.median(lags):+.1f} s, "
                f"worst {max(lags):+.1f} s."
            )
        else:
            lines.append("Lag: no slide was brought up by a rule, so there is nothing to measure.")
    talk = [change for change in speaker.changes if not change.during_qa]
    keys = sum(1 for change in talk if change.cause == "key")
    stray = sum(1 for change in talk if change.cause == "rule" and change.part is None)
    if speaker.parts:
        lines.append(
            f"Other changes: {keys} by key, {stray} by rule to a slide that no part near the one being spoken "
            "was about."
        )
    if speaker.question_logs:
        asked = [q for q in speaker.question_logs if q.asked]
        offered = sum(1 for q in asked if q.offered)
        shown = sum(1 for q in asked if q.shown)
        lines.append(
            f"Questions asked: {len(asked)} of {len(speaker.question_logs)}. "
            f"A composed slide was offered after {offered}, a slide was shown after {shown}."
        )
    if speaker.simulated:
        lines.append(SIMULATED_LAST)
    else:
        lines.append(f"These answers came from Jev, live (model {speaker.model}).")
    return lines


# ------------------------------------------------------------------------------ the command


def _say(text: str = "") -> None:
    print(text, flush=True)


def _err(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def cmd_speak(
    args: argparse.Namespace,
    *,
    sleep: Sleep = asyncio.sleep,
    now: Now = time.monotonic,
    out: Out = _say,
    err: Out = _err,
) -> int:
    """Run `python -m director speak`. Returns the exit code.

    0: everything was spoken. 1: it was interrupted with Ctrl+C, or the director went away
    midway. 2: it could not start: no director at the address, a bad option, a script that
    cannot be read, or a slide the director's deck does not have. `sleep`, `now`, `out` and
    `err` stand in for the pace, the clock and the two output streams in tests.
    """
    try:
        url = base_url(args.url)
        if args.wpm is not None and (not math.isfinite(args.wpm) or args.wpm <= 0):
            raise SpeakError(f"--wpm must be a number of words a minute above 0, but it is {args.wpm:g}.")
        if not math.isfinite(args.qa_wait) or args.qa_wait < 0:
            raise SpeakError(f"--qa-wait must be a number of seconds, zero or more, but it is {args.qa_wait:g}.")
        if args.qa_only and (args.from_slide is not None or args.to_slide is not None):
            raise SpeakError("--qa-only asks only the questions, so it cannot be combined with --from or --to.")
        script_path = Path(args.script) if args.script else Path(args.deck) / "rehearsal.json"
        script = load_script(script_path)
        start, end = select_parts(script["parts"], args.from_slide, args.to_slide)
        qa = bool(args.qa or args.qa_only)
        if qa and not script["qa"]:
            raise SpeakError(f"--qa was given, but the script {script_path} has no questions from the audience.")
    except (SpeakError, ScriptError) as error:
        err(f"Cannot speak: {error}")
        return 2

    speaker = Speaker(
        url, script, start=start, end=end, talk=not args.qa_only, qa=qa, wpm=args.wpm,
        qa_wait_s=args.qa_wait, out=out, sleep=sleep, now=now,
    )

    async def go() -> int:
        try:
            health = await speaker.health()
            out(speaker.plan_line(health))
            await speaker.connect()
            unknown = speaker.unknown_slides()
            if unknown:
                number, slide = unknown[0]
                more = f" ({len(unknown) - 1} more parts have the same problem)" if len(unknown) > 1 else ""
                raise SpeakError(
                    f'The director\'s deck has no slide "{slide}", which part {number} of the script is on{more}. '
                    "Start the director with the deck this script was written for, or pass the matching --script."
                )
            if health.get("paused"):
                out(
                    "The director is paused, so the deck will not follow until someone resumes it "
                    "(Space on the stage page)."
                )
        except SpeakError as error:
            await speaker.aclose()
            err(str(error))
            return error.code
        except asyncio.CancelledError:
            await speaker.aclose()
            raise
        await speaker.run()
        return 0 if speaker.outcome == "done" else 1

    try:
        code = asyncio.run(go())
    except KeyboardInterrupt:
        # A second Ctrl+C during the clean-up, or one before anything was spoken.
        if not speaker.started:
            err("Stopped with Ctrl+C before anything was spoken.")
            return 1
        speaker.outcome = "interrupted"
        code = 1
    if not speaker.started:
        return code
    out("")
    for line in format_summary(speaker):
        out(line)
    if speaker.outcome == "gone":
        err(
            f"The director at {speaker.url} went away while this command was speaking. "
            f"{START_HINT}, and run this command again."
        )
    return code


def register(sub: Any, common: Callable[[argparse.ArgumentParser], None]) -> None:
    """Add the `speak` command to the director's command line. Called by `director.__main__`.

    `common(parser)` adds --deck and --settings. --deck says where the default script is; the
    director that is spoken to uses its own deck and settings.
    """
    parser = sub.add_parser(
        "speak",
        help="say the written run-through of the talk to a director that is running, in real time",
        description=(
            "Say the written run-through of the talk (deck/rehearsal.json) to a director that is already "
            "running, at speaking pace, the way a speech recognizer would deliver it, and show it like a "
            "teleprompter. Start the director first with `python -m director serve --simulate` and open the "
            "stage page to watch the deck follow. Turn the stage page's microphone off (key m) while this "
            "command speaks: the director hears both, and the deck would follow a mixture of the script and "
            "the room. Ctrl+C stops at once. "
            "Exit codes: 0 when everything was spoken, 1 when it was stopped or the director went away, "
            "2 when it could not start."
        ),
    )
    common(parser)
    parser.add_argument("--url", default=DEFAULT_URL, help=f"the director's address (default: {DEFAULT_URL})")
    parser.add_argument(
        "--script", default=None, help="the rehearsal script (default: rehearsal.json in the deck folder)"
    )
    parser.add_argument(
        "--from", dest="from_slide", default=None, metavar="SLIDE",
        help="start at the first part on this slide (presses no key unless the director is somewhere else)",
    )
    parser.add_argument(
        "--to", dest="to_slide", default=None, metavar="SLIDE", help="stop after the part on this slide"
    )
    parser.add_argument(
        "--wpm", type=float, default=None, help="words spoken per minute (default: the pace in the script)"
    )
    parser.add_argument(
        "--qa", action="store_true",
        help="after the talk, switch to Q&A mode, ask the script's questions, and switch back to talk mode",
    )
    parser.add_argument("--qa-only", action="store_true", help="ask only the questions, without the talk")
    parser.add_argument(
        "--qa-wait", type=float, default=QA_WAIT_S,
        help=f"seconds to wait after each question (default: {QA_WAIT_S:g})",
    )
    parser.set_defaults(run=cmd_speak)
