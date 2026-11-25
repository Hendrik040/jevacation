"""A kit for testing the tick loop (`director.loop.Director`) without a network and without real time.

It holds four things:

- `ScriptedJev`: a Jev client whose every answer the test decides. It can answer, fail with a
  `JevError`, raise something unexpected, or block until the test lets it go, so that a test can
  make things happen while a request is in progress.
- `Outbox`: collects every message the director hands to `send`, in order, and checks that each
  one is strict JSON, as the real server needs it to be.
- `Kit`: one director wired to a `VirtualClock`, a `ScriptedJev`, an `Outbox` and a real
  `Recorder`, with short helpers to speak, to tick and to read the recording back.
- `Reply` and the ready-made replies: answers in the TypeSafe wire format, built for whatever
  questions the director asked.

Nothing here is Jev. Every answer is canned by the test that asked for it.
"""

from __future__ import annotations

import asyncio
import json
import random
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from director import keys, protocol
from director.clock import VirtualClock
from director.config import Settings
from director.loop import Director
from director.recorder import Recorder, read_recording
from director.types import Deck, JevError, JevResult, Questions, TickRecord
from tests.helpers import make_deck, make_settings

WAIT_S = 5.0
"""Real seconds any wait in a test may take before it counts as stuck."""

LOW = 0.05
"""The probability a scripted yes/no answer has when the test did not say otherwise: a clear no."""

# Thirty distinct words, so a test can ask for any number of words and tell them apart afterwards.
WORDS = (
    "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november oscar "
    "papa quebec romeo sierra tango uniform victor whiskey xray yankee zulu amber birch cedar dune"
).split()


def words(count: int, *, start: int = 0) -> str:
    """`count` distinct words as one text, starting at word number `start` of a fixed list of thirty."""
    if start + count > len(WORDS):
        raise ValueError(f"only {len(WORDS)} words are prepared")
    return " ".join(WORDS[start : start + count])


# --------------------------------------------------------------------------- replies


@dataclass(frozen=True)
class Reply:
    """What the scripted client answers to one request, in plain numbers.

    Every question the director asked gets an answer in the wire format. A yes/no question
    gets the probability named here, or `default` when none is named. A coverage question gets
    the coverage named in `covered` (0 to 1, sent as a score from 0 to 4), or 0. Its lowest level
    gets the probability named in `not_mentioned`, and without one every level gets the same. A Choice picks
    `layout` or `headline` when that is one of its options, and otherwise its first option.
    Names in `drop` are not answered at all.
    """

    still: float | None = None
    handing_off: float | None = None
    previewing: float | None = None
    started: Mapping[str, float] = field(default_factory=dict)
    covered: Mapping[str, float] = field(default_factory=dict)
    not_mentioned: Mapping[str, float] = field(default_factory=dict)
    blocks: Mapping[str, float] = field(default_factory=dict)
    layout: str = ""
    layout_p: float = 0.9
    layout_fits: float = 0.9
    headline: str = ""
    headline_p: float = 0.9
    headline_fits: float = 0.9
    default: float = LOW
    drop: tuple[str, ...] = ()
    latency_ms: float = 80.0
    input_tokens: int | None = 1000

    def build(self, questions: Questions) -> dict[str, dict[str, Any]]:
        """The wire answers for exactly the questions that were asked, in the order they were asked."""
        singles = {
            keys.STILL_ON_TOPIC: self.still,
            keys.HANDING_OFF: self.handing_off,
            keys.ONLY_PREVIEWING: self.previewing,
            keys.LAYOUT_FITS: self.layout_fits,
            keys.HEADLINE_FITS: self.headline_fits,
        }
        answers: dict[str, dict[str, Any]] = {}
        for name, question in questions.items():
            if name in self.drop:
                continue
            kind, subject = keys.parse_key(name)
            wire = question["type"]
            if wire == "noul":
                if kind == "started":
                    p = self.started.get(subject)
                elif kind == "about":
                    p = self.blocks.get(subject)
                else:
                    p = singles.get(name)
                answers[name] = {"type": "noul", "noul": self.default if p is None else p}
            elif wire == "score":
                score = self.covered.get(subject, 0.0) * keys.TOP_LEVEL
                levels = len(question["criteria"])
                lowest = self.not_mentioned.get(subject, 1.0 / levels)
                rest = (1.0 - lowest) / max(1, levels - 1)
                answers[name] = {
                    "type": "score",
                    "score": score,
                    "confidence": 0.8,
                    "probabilities": {str(level): (lowest if level == 0 else rest) for level in range(levels)},
                }
            elif wire == "choice":
                options = list(question["criteria"])
                wanted, p = (self.layout, self.layout_p) if name == keys.LAYOUT else (self.headline, self.headline_p)
                pick = wanted if wanted in options else options[0]
                rest = (1.0 - p) / max(1, len(options) - 1)
                answers[name] = {
                    "type": "choice",
                    "choice": pick,
                    "confidence": p,
                    "probabilities": {option: (p if option == pick else rest) for option in options},
                }
            else:  # pragma: no cover - the director asks only these three kinds
                raise AssertionError(f"the director asked a question of an unknown type: {wire!r}")
        return answers


@dataclass(frozen=True)
class RandomReply:
    """A reply whose numbers come from a seeded random generator: the same seed gives the same answers."""

    seed: int
    levels: tuple[float, ...] = (0.0, 0.2, 0.5, 0.75, 0.95, 1.0)
    latency_ms: float = 80.0
    input_tokens: int | None = 1000

    def build(self, questions: Questions) -> dict[str, dict[str, Any]]:
        """Random wire answers for the questions that were asked. About one answer in ten is left out."""
        rng = random.Random(self.seed)
        answers: dict[str, dict[str, Any]] = {}
        for name, question in questions.items():
            if rng.random() < 0.1:
                continue
            wire = question["type"]
            if wire == "noul":
                answers[name] = {"type": "noul", "noul": rng.choice(self.levels)}
            elif wire == "score":
                answers[name] = {"type": "score", "score": rng.choice(self.levels) * keys.TOP_LEVEL}
            else:
                options = list(question["criteria"])
                pick = rng.choice(options)
                answers[name] = {"type": "choice", "choice": pick, "probabilities": {pick: rng.choice(self.levels)}}
        return answers


@dataclass(frozen=True)
class Fail:
    """The scripted client raises a `JevError` of this kind."""

    kind: str = "timeout"
    backoff_s: float = 0.0
    message: str = "The request to Jev did not work."


@dataclass(frozen=True)
class Boom:
    """The scripted client raises this exception, which is not a `JevError`."""

    error: BaseException = field(default_factory=lambda: RuntimeError("the client broke"))


Behaviour = Reply | RandomReply | Fail | Boom

STILL = Reply(still=0.95)
"""The presenter is still on the slide on screen: every rule stays."""

QUIET = Reply()
"""Every yes/no answer is a clear no and nothing is covered: the rules stay with rule `stay`."""


def started(slide: str, p: float = 0.95, **more: Any) -> Reply:
    """A reply that says the presenter has started on `slide`, and is not on the current topic."""
    return Reply(still=LOW, started={slide: p}, **more)


def handoff(slide: str, p: float = 0.95) -> Reply:
    """A reply that says the presenter explicitly handed off to `slide`, the next one in the script."""
    return Reply(still=LOW, handing_off=p, started={slide: p})


def about(*blocks: str, p: float = 0.95, **more: Any) -> Reply:
    """A Q&A reply that says the last question is about these blocks, and about no slide."""
    return Reply(still=LOW, blocks={block: p for block in blocks}, **more)


# -------------------------------------------------------------------- scripted client


@dataclass(frozen=True)
class Call:
    """One request the director sent to the scripted client."""

    state: Mapping[str, Any]
    questions: Mapping[str, Mapping[str, Any]]
    timeout: float
    at: float | None
    """The virtual clock time when the request started, when the client was given a clock."""


class ScriptedJev:
    """A `director.types.JevClient` whose answers a test scripts.

    `script(...)` queues behaviours, used one per request in order. When the queue is empty the
    `default` behaviour answers. `hold()` makes every following request wait, after it has been
    counted, until `release()`; `wait_for_request()` tells a test that a request is in progress.
    """

    def __init__(
        self,
        *,
        simulated: bool = False,
        default: Behaviour = STILL,
        clock: VirtualClock | None = None,
        model: str = "scripted",
    ) -> None:
        self.simulated = simulated
        self.model = model
        """The model name on every result from now on. A test may change it between requests."""
        self.default: Behaviour = default
        self.calls: list[Call] = []
        self.closed = 0
        """How often `aclose` was called."""
        self.in_flight = 0
        self.most_in_flight = 0
        """The largest number of requests that were ever in progress at the same moment."""
        self._clock = clock
        self._queue: deque[Behaviour] = deque()
        self._gate: asyncio.Event | None = None
        self._entered = asyncio.Event()

    def script(self, *behaviours: Behaviour) -> None:
        """Queue behaviours for the next requests, one each, in this order."""
        self._queue.extend(behaviours)

    def hold(self) -> None:
        """Make every request from now on wait until `release` is called."""
        if self._gate is None:
            self._gate = asyncio.Event()

    def release(self) -> None:
        """Let every waiting request finish, and stop holding new ones."""
        if self._gate is not None:
            self._gate.set()
            self._gate = None

    @property
    def holding(self) -> bool:
        """True while requests are made to wait."""
        return self._gate is not None

    async def wait_for_request(self, timeout: float = WAIT_S) -> None:
        """Return once a request is in progress. Raises `TimeoutError` after `timeout` real seconds."""
        async with asyncio.timeout(timeout):
            while self.in_flight == 0:
                self._entered.clear()
                await self._entered.wait()

    async def ask(self, state: Mapping[str, Any], questions: Questions, *, timeout: float) -> JevResult:
        """Answer one request as scripted. The state and the questions are copied, so later changes do not show."""
        behaviour = self._queue.popleft() if self._queue else self.default
        at = self._clock.now() if self._clock is not None else None
        self.calls.append(Call(json.loads(json.dumps(state)), json.loads(json.dumps(questions)), timeout, at))
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        self._entered.set()
        try:
            gate = self._gate
            if gate is not None:
                await gate.wait()
            if isinstance(behaviour, Fail):
                raise JevError(behaviour.message, kind=behaviour.kind, backoff_s=behaviour.backoff_s)
            if isinstance(behaviour, Boom):
                raise behaviour.error
            return JevResult(
                answers=behaviour.build(questions),
                latency_ms=behaviour.latency_ms,
                input_tokens=behaviour.input_tokens,
                model=self.model,
                simulated=self.simulated,
            )
        finally:
            self.in_flight -= 1

    async def aclose(self) -> None:
        """Count the call. Closing twice is allowed."""
        self.closed += 1


# ----------------------------------------------------------------------------- outbox


class Outbox:
    """Collects every message the director sends to the page, in order.

    Each message goes through `protocol.encode` first, exactly as the server does it, so a
    message that is not strict JSON fails the test that produced it. `fail_next` makes the next
    that-many sends raise, to stand in for a page that went away.
    """

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.fail_next = 0
        self.failures = 0
        self.hook: Callable[[dict[str, Any]], None] | None = None
        """Called with every delivered message, for a test that wants to look at the director at that moment."""

    async def send(self, message: dict[str, Any]) -> None:
        """The `send` handed to the director."""
        encoded = protocol.encode(message)
        encoded.encode("utf-8")  # the WebSocket sends UTF-8: half a surrogate pair would fail here
        copy = json.loads(encoded)
        if self.fail_next > 0:
            self.fail_next -= 1
            self.failures += 1
            raise ConnectionResetError("the page went away")
        self.messages.append(copy)
        if self.hook is not None:
            self.hook(copy)

    def of(self, kind: str) -> list[dict[str, Any]]:
        """Every collected message of one type, in order."""
        return [message for message in self.messages if message["type"] == kind]

    def kinds(self) -> list[str]:
        """The types of the collected messages, in order."""
        return [message["type"] for message in self.messages]

    def last(self, kind: str) -> dict[str, Any]:
        """The latest message of one type. Fails the test when there is none."""
        found = self.of(kind)
        assert found, f"no {kind!r} message was sent; got {self.kinds()}"
        return found[-1]

    def clear(self) -> None:
        """Forget what was collected so far."""
        self.messages.clear()


# -------------------------------------------------------------------------------- kit


class Kit:
    """One director with everything around it under the test's control."""

    def __init__(
        self,
        tmp_path: Path | None = None,
        *,
        settings: Settings | None = None,
        deck: Deck | None = None,
        simulated: bool = False,
        default: Behaviour = STILL,
        start: float = 100.0,
    ) -> None:
        self.deck = deck if deck is not None else make_deck()
        self.settings = settings if settings is not None else make_settings()
        self.clock = VirtualClock(start)
        self.jev = ScriptedJev(simulated=simulated, default=default, clock=self.clock)
        self.outbox = Outbox()
        self.path = tmp_path / "session.jsonl" if tmp_path is not None else None
        self.recorder = Recorder(self.path)
        self.director = Director(
            self.deck,
            self.settings,
            self.jev,
            clock=self.clock,
            recorder=self.recorder,
            send=self.outbox.send,
        )
        self._utterance = 0
        self._task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------ speaking

    async def say(self, text: str, *, final: bool = True, utterance: int | None = None, source: str = "typed") -> int:
        """Hand one transcript event to the director. Without a number, every call is a new utterance."""
        if utterance is None:
            self._utterance += 1
            utterance = self._utterance
        await self.director.on_transcript(text, final, utterance, source)
        return utterance

    async def say_words(self, count: int = 8, *, start: int = 0) -> str:
        """Say `count` distinct words as one finished utterance, and return the text."""
        text = words(count, start=start)
        await self.say(text)
        return text

    # ------------------------------------------------------------------- ticking

    async def tick(self) -> TickRecord | None:
        """One direct tick, which must finish within `WAIT_S` real seconds."""
        return await asyncio.wait_for(self.director.tick_once(), WAIT_S)

    async def spoken_tick(self, behaviour: Behaviour | None = None, *, step: float = 1.0) -> TickRecord:
        """Move the clock by `step`, say eight new words and tick once. The tick must have asked Jev."""
        if behaviour is not None:
            self.jev.script(behaviour)
        await self.clock.advance(step)
        self._utterance += 1
        await self.director.on_transcript(words(8, start=(self._utterance * 8) % 16), True, self._utterance, "typed")
        record = await self.tick()
        assert record is not None, "the director did not ask Jev although the transcript changed"
        return record

    def begin_tick(self) -> asyncio.Task[TickRecord | None]:
        """Start a direct tick as a task, for a test that acts while the request is in progress."""
        return asyncio.create_task(self.director.tick_once())

    # ------------------------------------------------------------------- running

    def start(self) -> asyncio.Task[None]:
        """Start `director.run()` in the background. It moves when the virtual clock is advanced."""
        assert self._task is None, "run() was started already"
        self._task = asyncio.create_task(self.director.run())
        return self._task

    async def advance(self, seconds: float, *, step: float = 0.05) -> None:
        """Advance the virtual clock in small steps, so the loop can act between them."""
        left = seconds
        while left > 1e-9:
            now = min(step, left)
            await self.clock.advance(now)
            left -= now

    async def finish(self) -> None:
        """Stop `run()` when it was started, wait for it, and close the director."""
        task = self._task
        self.jev.release()
        self.director.stop()
        if task is not None and not task.done():
            # run() may be asleep on the virtual clock; moving the clock lets it see the stop.
            for _ in range(200):
                if task.done():
                    break
                await self.clock.advance(0.5)
            if not task.done():
                task.cancel()
            await asyncio.wait({task}, timeout=WAIT_S)
        await asyncio.wait_for(self.director.aclose(), WAIT_S)

    # ----------------------------------------------------------------- recording

    def lines(self, *kinds: str) -> list[dict[str, Any]]:
        """The recording so far as dictionaries, in order; only lines of the given kinds when any are named."""
        assert self.path is not None, "this kit records nothing"
        recorded = read_recording(self.path)
        return [line for line in recorded if not kinds or line["kind"] in kinds]


def fast_settings(**sections: Mapping[str, Any]) -> Settings:
    """Settings without waiting times and with one tick of evidence being enough.

    Slide changes then follow straight from one clear answer, which keeps a test about the loop
    from being a test about the timers. Any section may still be overridden.
    """
    merged: dict[str, dict[str, Any]] = {
        "timers": {"min_on_screen_s": 0.0, "cooldown_s": 0.0, "manual_hold_s": 0.0},
        "thresholds": {"next_ticks": 1, "other_ticks": 1, "block_ticks": 1},
    }
    for name, values in sections.items():
        merged.setdefault(name, {}).update(values)
    return make_settings(**merged)
