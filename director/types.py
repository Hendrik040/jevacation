"""Shared types for the director.

Everything that crosses a module boundary is defined here, so that each module
can be built and tested on its own. Nothing in this file talks to the network,
reads a clock or touches the file system.

The design in one paragraph: the browser sends a live transcript. On every tick
the director builds a small JSON state from a rolling window of that transcript
and asks Jev a set of typed questions in ONE request (speculative fan-out).
Jev returns probabilities and never acts. The rules engine, plain code, reads
those numbers and decides whether the slide changes. Staying is the default.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Mapping, Protocol, Sequence

Mode = Literal["talk", "qa"]
"""`talk`: follow the script. `qa`: questions from the room; any slide may answer, and slides may be composed."""

Action = Literal["stay", "advance", "jump", "offer_composed"]
"""What the rules decided on one tick. `offer_composed` puts a composed slide in the tray; it never shows it."""

ShowCause = Literal["rule", "key", "composed", "sync"]
"""Why a slide is on screen: a rule fired, the presenter pressed a key, a composed slide was accepted, or the page synced."""


# --------------------------------------------------------------------------- deck


@dataclass(frozen=True)
class TalkingPoint:
    """One thing the presenter means to get across on a slide."""

    id: str
    """Unique in the deck, written `<slide id>.<short name>`, for example `ex-guardrails.threshold`."""
    text: str
    """One plain sentence. It is shown to Jev inside a question, so it must stand on its own."""
    must: bool = True
    """Must-say (True) or nice-to-have (False). Only must-say points decide whether a slide is finished."""


@dataclass(frozen=True)
class Slide:
    """One slide of the deck, as the director sees it. The HTML lives in deck/project/slides/<id>.html."""

    id: str
    index: int
    """Position in the script, from 0."""
    title: str
    section: str
    topic: str
    """A noun phrase that completes "the presenter is explaining ...". Jev judges speech against it."""
    points: tuple[TalkingPoint, ...] = ()
    listen: bool = True
    """False keeps the slide out of the fan-out: Jev is never asked about it, so rules never move to it."""


@dataclass(frozen=True)
class Block:
    """A small, sourced piece of content that a composed slide can be built from. Blocks are never written by a model."""

    id: str
    kind: str
    """`stat`, `fact`, `caveat`, `step` or `code`. Each layout accepts certain kinds."""
    topic: str
    """A noun phrase for Jev: what a question would be about for this block to be the answer."""
    label: str
    """Short label shown above the text, a few words."""
    text: str
    """The words as they appear on a slide. For a `stat` this is the big number."""
    detail: str = ""
    """Optional supporting line."""
    source: str = ""
    """Where the content comes from, printed in the slide footer."""
    flag: str = ""
    """For example `vendor claim`. A flag follows its block onto every composed slide."""


@dataclass(frozen=True)
class Headline:
    """A prepared headline for composed slides. Jev picks one; it cannot write one."""

    id: str
    text: str
    when: str
    """When this headline fits, in plain words. This is the Choice criterion Jev sees."""


@dataclass(frozen=True)
class Layout:
    """A template for composed slides."""

    id: str
    when: str
    """When this layout fits, in plain words. This is the Choice criterion Jev sees."""
    kinds: tuple[str, ...]
    """Block kinds it accepts. Empty means any kind."""
    min_blocks: int
    max_blocks: int


@dataclass(frozen=True)
class Deck:
    """Everything the director knows about the talk. Loaded once by `director.deck.load_deck`."""

    slides: tuple[Slide, ...]
    blocks: tuple[Block, ...] = ()
    headlines: tuple[Headline, ...] = ()
    layouts: tuple[Layout, ...] = ()
    vocabulary: tuple[str, ...] = ()
    """Names and jargon the speech-to-text engine should favour, for example "Jev", "Noul", "TypeSafe"."""
    fixes: Mapping[str, str] = field(default_factory=dict)
    """Misheard word or phrase (lower case) to its correction, for example {"jeff": "Jev"}."""

    def slide(self, slide_id: str) -> Slide:
        for s in self.slides:
            if s.id == slide_id:
                return s
        raise KeyError(slide_id)

    def has_slide(self, slide_id: str) -> bool:
        return any(s.id == slide_id for s in self.slides)

    def next_of(self, slide_id: str) -> Slide | None:
        """The next slide in the script, or None on the last slide."""
        i = self.slide(slide_id).index
        return self.slides[i + 1] if i + 1 < len(self.slides) else None

    def prev_of(self, slide_id: str) -> Slide | None:
        i = self.slide(slide_id).index
        return self.slides[i - 1] if i > 0 else None

    def block(self, block_id: str) -> Block:
        for b in self.blocks:
            if b.id == block_id:
                return b
        raise KeyError(block_id)


# --------------------------------------------------------------------- transcript


@dataclass(frozen=True)
class TranscriptEvent:
    """One update from a speech-to-text engine.

    Engines revise their guess while a person is still speaking. An interim event
    carries the whole text of the current utterance so far and REPLACES the previous
    interim text of the same utterance. A final event freezes that utterance.
    """

    text: str
    final: bool
    t: float
    """Director clock time, in seconds, when the event arrived."""
    utterance: int = 0
    """Counter from the source. Events with the same number belong to the same utterance."""
    source: str = "chrome"
    """`chrome`, `whisper`, `typed` or `replay`."""
    page: int = 0
    """Which connection of a page the event came over. The server numbers its connections from 1,
    and 0 stands for events that came another way, such as a rehearsal. An utterance number only
    means something within one connection: a page that is loaded again counts from 1 again."""


# ------------------------------------------------------------------------ jev


Question = Mapping[str, Any]
"""A question as a plain dictionary in the TypeSafe wire format, for example
`{"type": "noul", "instructions": "..."}`. The SDK accepts these as they are, and
plain dictionaries can be recorded and replayed without the SDK."""

Questions = Mapping[str, Question]
"""Questions keyed by the names that identify their answers."""

RawAnswer = Mapping[str, Any]
"""An answer as a plain dictionary in the TypeSafe wire format:
`{"type": "noul", "noul": 0.93}`,
`{"type": "score", "score": 1.7, "confidence": 0.9, "probabilities": {"0": 0.1, ...}}` or
`{"type": "choice", "choice": "rows", "confidence": 0.8, "probabilities": {"rows": 0.8, ...}}`."""


@dataclass(frozen=True)
class JevResult:
    """What one request to Jev returned."""

    answers: Mapping[str, RawAnswer]
    latency_ms: float
    input_tokens: int | None = None
    model: str = ""
    simulated: bool = False
    """True when the answers did not come from Jev. The stage page must say so on screen."""


class JevError(Exception):
    """A request to Jev failed or timed out. The loop treats the tick as "no answer" and stays put.

    `kind` says what went wrong: `timeout`, `rate_limit`, `overloaded`, `auth`, `http`,
    `connection` or `bad_response`. `backoff_s` is how long the loop should wait before it
    asks again, on top of its usual pace: above zero for `rate_limit` and `overloaded`.
    """

    def __init__(self, message: str, *, kind: str = "error", backoff_s: float = 0.0) -> None:
        super().__init__(message)
        self.kind = kind
        self.backoff_s = backoff_s


class JevClient(Protocol):
    """Anything that can answer a set of questions about a state. One call is one tick."""

    simulated: bool

    async def ask(self, state: Mapping[str, Any], questions: Questions, *, timeout: float) -> JevResult:
        """Answer every question about `state`. Raises `JevError` on failure or when `timeout` seconds pass."""
        ...

    async def aclose(self) -> None: ...


# -------------------------------------------------------------------- answers


@dataclass(frozen=True)
class ChoiceRead:
    """A Choice answer together with its companion Noul ("does any option fit?")."""

    choice: str
    probability: float
    """Probability of the chosen option. Use this, not the answer's `confidence`."""
    fits: float | None
    """The companion Noul. A Choice always picks something, so read it only when this is high."""


@dataclass(frozen=True)
class TickAnswers:
    """Jev's answers for one tick, reduced to plain numbers. `None` or a missing key means "not asked or not answered"."""

    still_on_topic: float | None = None
    handing_off: float | None = None
    asks_next: float | None = None
    """Is the presenter asking for the next slide? Talk mode only."""
    only_previewing: float | None = None
    started: Mapping[str, float] = field(default_factory=dict)
    """Slide id to the probability that the presenter has started on that slide's topic."""
    covered: Mapping[str, float] = field(default_factory=dict)
    """Talking point id to coverage from 0 to 1 (the expected score divided by the top level)."""
    not_mentioned: Mapping[str, float] = field(default_factory=dict)
    """Talking point id to the probability of the lowest level, "Not mentioned at all". A point is
    missing when its Score came without probabilities that could be read."""
    blocks: Mapping[str, float] = field(default_factory=dict)
    """Block id to the probability that the last thing said is about that block. Asked in Q&A mode only."""
    layout: ChoiceRead | None = None
    headline: ChoiceRead | None = None


# ---------------------------------------------------------------------- rules


@dataclass(frozen=True)
class ComposedOffer:
    """A slide composed from blocks, waiting in the tray. It is shown only when the presenter accepts it."""

    blocks: tuple[str, ...]
    layout: str
    headline: str
    """Headline id, or "" when no prepared headline fits and the layout's plain default is used."""
    made_at: float


@dataclass(frozen=True)
class Decision:
    """What the rules decided on one tick, and why. The `reason` is shown to the audience."""

    action: Action
    rule: str
    """Stable id of the rule that fired, for example `next_started`. Listed in `director.rules.RULES`."""
    reason: str
    """One plain sentence, for the overlay."""
    target: str | None = None
    """Slide id for `advance` and `jump`."""
    evidence: Mapping[str, float] = field(default_factory=dict)
    """The numbers the rule read, by name."""
    offer: ComposedOffer | None = None


@dataclass(frozen=True)
class TrayItem:
    """One ready option shown in the tray."""

    slot: Literal["current", "next", "other", "composed"]
    slide: str
    """Slide id, or "composed" for a composed slide."""
    title: str
    score: float | None


# ----------------------------------------------------------------------- tick


@dataclass(frozen=True)
class TickRecord:
    """Everything about one tick. Recorded as one JSON line, sent to the stage page, and replayable."""

    n: int
    t: float
    mode: Mode
    on_screen: str
    state: Mapping[str, Any]
    """The JSON state sent to Jev."""
    question_keys: tuple[str, ...]
    answers: Mapping[str, RawAnswer]
    """Raw answers by question key. Empty when the request failed."""
    decision: Decision
    tray: tuple[TrayItem, ...]
    latency_ms: float | None = None
    input_tokens: int | None = None
    simulated: bool = False
    error: str = ""
    model: str = ""
    """The model that gave the answers, as the response named it. Empty when the request failed, when
    the client did not say, and in recordings made before this was kept. It can differ from the
    name that was asked for: `jev-latest` is an alias."""
    settled: bool = False
    """True for the Q&A tick asked after the words stopped coming (`tick.qa_settle_s`), on which one
    answer at the bar is enough. False in recordings made before this was kept."""


# ---------------------------------------------------------------------- clock


class Clock(Protocol):
    """Time, as the director sees it. The real clock is monotonic; tests and replays use a virtual one."""

    def now(self) -> float: ...

    async def sleep(self, seconds: float) -> None: ...


def as_seq(value: Sequence[str] | None) -> tuple[str, ...]:
    """Small helper: a tuple from an optional sequence."""
    return tuple(value or ())
