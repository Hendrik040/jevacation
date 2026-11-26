"""The messages between the director and the stage page: one JSON object per WebSocket text frame.

The page decides nothing. It sends what it hears and what the presenter pressed, and it
shows what the director tells it to show. Slide keys act in the page first and are then
reported, so they keep working when the director or the network is down.

Page to director (`parse` turns each into one of the classes below)
    {"type": "hello", "page": "stage", "load": "6f1c..."}   load = an id the page made when it was loaded (optional)
    {"type": "transcript", "text": "...", "final": true, "utterance": 3, "source": "chrome"}
    {"type": "key", "action": "next", "slide": "why"}      slide = the deck slide the page shows NOW
    {"type": "mode", "mode": "qa"}
    {"type": "pause", "paused": true}
    {"type": "accept_composed"}
    {"type": "dismiss_composed"}

Director to page (built by the functions below)
    hello      once per connection: the deck outline, the settings, whether Jev is live or simulated,
               and `instance`, the name of this run of the director
    show       put this slide on screen, with the cause and, for a rule, the reason
    tick       everything about one tick, for the overlay, the tray and the live windows
    composed   a composed slide is waiting in the tray, or the tray slot is empty again
    status     mode, paused, manual mode and errors, sent whenever one of them changes

An interim transcript message carries the whole text of the current utterance so far and
replaces the previous interim text with the same `utterance` number. A final one freezes it.
An utterance number only has to be unique within one load of a page and one source: the director
keeps the pages apart, so a page that is loaded again may count from 1 again. A page that only
lost its connection says hello with the same `load` id again, and the director goes on hearing
its utterance in progress where it was, instead of hearing the same words from a new speaker.
A page that sends no `load` id is a new speaker on every connection.

The director's `hello` carries `instance`, a name the director gives itself when it starts.
A page that connects again and reads another name than before knows that the director was
started again. Its `on_screen` is then only where a new director begins, not where the talk
is, so the page keeps its slide and reports it with a `goto` key.

What `parse` guarantees
    It raises `ProtocolError` and nothing else, whatever it is given: a message longer than
    `MAX_MESSAGE_BYTES`, nesting too deep to read, numbers too long to read, or a wrong field.
    Every text it returns can be written as UTF-8: half of a surrogate pair (valid in JSON, not
    in UTF-8) becomes U+FFFD, the replacement character, and a whole pair stays the character
    it encodes, so the words around it survive on their way to Jev, the recording and the pages.

What the builders guarantee
    Every message they return can be written as strict JSON: no builder returns NaN or an
    infinity, which `JSON.parse` in the page would refuse. A number that is not finite becomes:
      - null for a probability (`p`, `coverage`, `fits`, `score`, `still_on_topic` and the other
        answers, and every number in `evidence`); its verdict is null too. The page shows a dash.
      - null for `latency_ms`. The page shows "no answer".
      - null for `t`, the director's clock time of a show or a tick. The page does not read it.
      - 0 for `hold_s` and `expires_in_s`. The page reads null and 0 alike: no hold, and an
        offer whose countdown has run out (the director still takes it back itself).
      - 0 for `cost_usd`.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Collection, Literal, Mapping, Union

from .config import Settings, settings_to_dict
from .rules import COMPOSED, NO_ANSWER, RULES, STALE
from .types import ChoiceRead, ComposedOffer, Deck, Mode, ShowCause, TickAnswers, TickRecord

VERSION = 1
"""Sent in `hello`. The page refuses to run against a director with another version."""

MAX_TEXT_CHARS = 4000
"""The longest transcript text accepted in one message."""

MAX_MESSAGE_BYTES = 64 * 1024
"""The longest message accepted from a page. The server refuses longer WebSocket frames too."""

MAX_LOAD_ID_CHARS = 64
"""The longest id a page may give itself in `hello`. Letters, digits, dashes and underscores only."""

_SHOWN_CHARS = 40
"""How much of a refused value an error message repeats, so that a log never fills with one message."""

PAGES = ("stage", "bench", "monitor")
SOURCES = ("chrome", "whisper", "typed", "replay")
KEY_ACTIONS = ("next", "prev", "first", "last", "goto")
STATES = ("ok", "manual")

Verdict = Literal["yes", "no", "unsettled"]


class ProtocolError(ValueError):
    """A message from the page is not valid JSON, has an unknown type, or has a missing or wrong field."""


# ------------------------------------------------------------ page to director


@dataclass(frozen=True)
class Hello:
    page: str
    load: str = ""
    """The id the page made for itself when it was loaded, or "" when it sent none. It stays the
    same when the page connects again, and is a new one when the page is loaded again."""


@dataclass(frozen=True)
class Transcript:
    text: str
    final: bool
    utterance: int
    source: str


@dataclass(frozen=True)
class Key:
    action: str
    slide: str
    """The deck slide the page shows after the key press."""


@dataclass(frozen=True)
class SetMode:
    mode: Mode


@dataclass(frozen=True)
class SetPaused:
    paused: bool


@dataclass(frozen=True)
class AcceptComposed:
    pass


@dataclass(frozen=True)
class DismissComposed:
    pass


ClientMessage = Union[Hello, Transcript, Key, SetMode, SetPaused, AcceptComposed, DismissComposed]


def _field(data: Mapping[str, Any], name: str, kind: type, where: str) -> Any:
    if name not in data:
        raise ProtocolError(f"{where}: missing field {name!r}")
    value = data[name]
    # bool is a subclass of int in Python, and a JSON true must never pass as a number.
    if isinstance(value, bool) and kind is not bool:
        raise ProtocolError(f"{where}: field {name!r} must be {kind.__name__}, got a boolean")
    if not isinstance(value, kind):
        raise ProtocolError(f"{where}: field {name!r} must be {kind.__name__}, got {type(value).__name__}")
    return value


def _shown(value: Any) -> str:
    """A short, printable form of a refused value for an error message."""
    text = repr(value)
    return text if len(text) <= _SHOWN_CHARS else text[: _SHOWN_CHARS - 3] + "..."


def _one_of(value: str, allowed: tuple[str, ...], name: str, where: str) -> str:
    if value not in allowed:
        raise ProtocolError(f"{where}: {name} must be one of {', '.join(allowed)}; got {_shown(value)}")
    return value


def clean_text(text: str) -> str:
    """`text` with every lone surrogate replaced by U+FFFD, so that it can be written as UTF-8.

    A surrogate pair that arrives as two separate code points is joined into the character it encodes.
    """
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _text(data: Mapping[str, Any], name: str, where: str) -> str:
    return clean_text(_field(data, name, str, where))


def _is_id(text: str) -> bool:
    """True when `text` is made of ASCII letters, digits, dashes and underscores only. The empty text is."""
    return all(char.isascii() and (char.isalnum() or char in "-_") for char in text)


def parse(raw: str | bytes | Mapping[str, Any]) -> ClientMessage:
    """Turn one message from the page into its class. Raises `ProtocolError`, and only that, on anything unexpected."""
    try:
        return _parse(raw)
    except ProtocolError:
        raise
    except (RecursionError, MemoryError) as error:
        raise ProtocolError("the message is nested too deeply or is too large to read") from error
    except Exception as error:  # noqa: BLE001 - the one documented error, whatever a page sends
        raise ProtocolError(f"the message could not be read ({type(error).__name__})") from error


def _parse(raw: str | bytes | Mapping[str, Any]) -> ClientMessage:
    if isinstance(raw, (str, bytes, bytearray)):
        # Checked before parsing, so a huge message never reaches the JSON reader.
        if len(raw) > MAX_MESSAGE_BYTES:
            raise ProtocolError(f"the message is longer than {MAX_MESSAGE_BYTES} bytes")
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as error:
            raise ProtocolError(f"not valid JSON: {error}") from error
    else:
        data = raw
    if not isinstance(data, Mapping):
        raise ProtocolError("a message must be a JSON object")
    kind = data.get("type")
    if not isinstance(kind, str):
        raise ProtocolError('a message needs a "type" string')

    if kind == "hello":
        page = data.get("page", "stage")
        if not isinstance(page, str):
            raise ProtocolError("hello: page must be a string")
        load = data.get("load", "")
        if not isinstance(load, str) or len(load) > MAX_LOAD_ID_CHARS or not _is_id(load):
            raise ProtocolError(
                f"hello: load must be at most {MAX_LOAD_ID_CHARS} letters, digits, dashes or underscores"
            )
        return Hello(page=_one_of(page, PAGES, "page", "hello"), load=load)
    if kind == "transcript":
        text = _text(data, "text", kind)
        if len(text) > MAX_TEXT_CHARS:
            raise ProtocolError(f"transcript: text is longer than {MAX_TEXT_CHARS} characters")
        final = _field(data, "final", bool, kind)
        utterance = _field(data, "utterance", int, kind) if "utterance" in data else 0
        if utterance < 0:
            raise ProtocolError("transcript: utterance must be zero or more")
        source = _text(data, "source", kind) if "source" in data else "chrome"
        return Transcript(text=text, final=final, utterance=utterance, source=_one_of(source, SOURCES, "source", kind))
    if kind == "key":
        action = _one_of(_text(data, "action", kind), KEY_ACTIONS, "action", kind)
        slide = _text(data, "slide", kind)
        if not slide:
            raise ProtocolError("key: slide must not be empty")
        return Key(action=action, slide=slide)
    if kind == "mode":
        mode = _one_of(_text(data, "mode", kind), ("talk", "qa"), "mode", kind)
        return SetMode(mode=mode)  # type: ignore[arg-type]
    if kind == "pause":
        return SetPaused(paused=_field(data, "paused", bool, kind))
    if kind == "accept_composed":
        return AcceptComposed()
    if kind == "dismiss_composed":
        return DismissComposed()
    raise ProtocolError(f"unknown message type {_shown(kind)}")


# ------------------------------------------------------------ director to page


def verdict(p: float | None, settings: Settings) -> Verdict | None:
    """Sort a yes/no probability into yes, no or unsettled, with the general 0.7 and 0.3 thresholds.

    This is for display only. Each rule reads the number against its own threshold.
    """
    if p is None or not math.isfinite(p):
        return None
    if p >= settings.thresholds.yes_above:
        return "yes"
    if p <= settings.thresholds.no_below:
        return "no"
    return "unsettled"


def _finite(x: float | None) -> float | None:
    """`x` as a float, or None when it is missing or not a finite number."""
    if x is None:
        return None
    value = float(x)
    return value if math.isfinite(value) else None


def _round(p: float | None, digits: int = 4) -> float | None:
    value = _finite(p)
    return None if value is None else round(value, digits)


def _rank(p: float) -> float:
    """The sort key of a probability: one that is not a finite number sorts after every real one."""
    value = _finite(p)
    return -1.0 if value is None else value


def _seconds(x: float) -> float:
    """A duration that is never negative: zero when it is not a finite number."""
    value = _finite(x)
    return 0.0 if value is None else max(0.0, value)


def hello(
    *,
    deck: Deck,
    settings: Settings,
    on_screen: str,
    mode: Mode,
    paused: bool,
    simulated: bool,
    model: str,
    instance: str,
    deck_slide: str | None = None,
) -> dict[str, Any]:
    """The first message on every connection.

    `instance` is the name of this run of the director (`Director.instance`). It is the same in
    every hello of one director and different after a restart, which is how a page tells the two apart.

    `deck_slide` is the last deck slide that was shown (`Rules.return_to`). It is `on_screen`, except
    while a composed slide is up: then it is the deck slide under it, which a page that connects at
    that moment needs for its slide keys. Left out, it is `on_screen` when that is a deck slide, and
    the first slide of the deck otherwise (empty for a deck without slides).
    """
    if deck_slide is None:
        deck_slide = on_screen if deck.has_slide(on_screen) else deck.slides[0].id if deck.slides else ""
    return {
        "type": "hello",
        "version": VERSION,
        "instance": instance,
        "jev": "simulated" if simulated else "live",
        "model": model,
        "mode": mode,
        "paused": paused,
        "on_screen": on_screen,
        "deck_slide": deck_slide,
        "slides": [
            {
                "id": slide.id,
                "index": slide.index,
                "title": slide.title,
                "section": slide.section,
                "listen": slide.listen,
                "points": [{"id": point.id, "text": point.text, "must": point.must} for point in slide.points],
            }
            for slide in deck.slides
        ],
        "vocabulary": list(deck.vocabulary),
        "settings": settings_to_dict(settings),
        "rules": [
            {"id": rule.id, "modes": list(rule.modes), "summary": rule.summary} for rule in (*RULES, NO_ANSWER, STALE)
        ],
    }


def show(*, slide: str, cause: ShowCause, t: float, rule: str = "", reason: str = "", html: str = "") -> dict[str, Any]:
    """Put `slide` on screen. `slide` is a deck slide id or "composed".

    For a composed slide `html` carries its one `<section id="composed">` element, so a page
    that connected after the slide was offered can still draw it.
    """
    message = {"type": "show", "slide": slide, "cause": cause, "rule": rule, "reason": reason, "t": _round(t, 3)}
    if html:
        message["html"] = html
    return message


def _choice(read: ChoiceRead | None) -> dict[str, Any] | None:
    if read is None:
        return None
    return {"choice": read.choice, "p": _round(read.probability), "fits": _round(read.fits)}


def tick(
    record: TickRecord,
    *,
    deck: Deck,
    settings: Settings,
    answers: TickAnswers | None,
    streaks: Mapping[str, int],
    covered: Collection[str],
    hold_s: float = 0.0,
    ticks: int = 0,
    failed: int = 0,
    input_tokens: int = 0,
    top: int = 6,
) -> dict[str, Any]:
    """Everything the page shows about one tick.

    `answers` is None when the request failed. `streaks` and `covered` come from the rules
    AFTER the tick was decided. `ticks`, `failed` and `input_tokens` are session totals.
    `top` is how many slides and blocks are listed by name; the rest are summarised.
    """
    next_id = ""
    on_deck = deck.has_slide(record.on_screen)
    if on_deck and record.mode == "talk":
        nxt = deck.next_of(record.on_screen)
        next_id = nxt.id if nxt is not None else ""

    started: list[dict[str, Any]] = []
    rest = {"count": 0, "max": None}
    points: list[dict[str, Any]] = []
    blocks: list[dict[str, Any]] = []
    summary: dict[str, Any] | None = None
    if answers is not None:
        ranked = sorted(
            ((p, slide) for slide in deck.slides if (p := answers.started.get(slide.id)) is not None),
            key=lambda pair: (-_rank(pair[0]), pair[1].index),
        )
        for p, slide in ranked[:top]:
            started.append(
                {
                    "slide": slide.id,
                    "title": slide.title,
                    "p": _round(p),
                    "ticks": int(streaks.get(slide.id, 0)),
                    "role": "next" if slide.id == next_id else "other",
                }
            )
        tail = ranked[top:]
        rest = {"count": len(tail), "max": _round(tail[0][0]) if tail else None}
        ranked_blocks = sorted(
            (
                (p, index, block)
                for index, block in enumerate(deck.blocks)
                if (p := answers.blocks.get(block.id)) is not None
            ),
            key=lambda item: (-_rank(item[0]), item[1]),
        )
        for p, _, block in ranked_blocks[:top]:
            blocks.append({"block": block.id, "label": block.label, "p": _round(p)})
        summary = {
            "still_on_topic": _round(answers.still_on_topic),
            "still_on_topic_verdict": verdict(answers.still_on_topic, settings),
            "handing_off": _round(answers.handing_off),
            "handing_off_verdict": verdict(answers.handing_off, settings),
            "asks_next": _round(answers.asks_next),
            "asks_next_verdict": verdict(answers.asks_next, settings),
            "only_previewing": _round(answers.only_previewing),
            "only_previewing_verdict": verdict(answers.only_previewing, settings),
            "started": started,
            "started_rest": rest,
            "blocks": blocks,
            "layout": _choice(answers.layout),
            "headline": _choice(answers.headline),
        }

    if on_deck:
        for point in deck.slide(record.on_screen).points:
            points.append(
                {
                    "id": point.id,
                    "text": point.text,
                    "must": point.must,
                    "coverage": _round(answers.covered.get(point.id)) if answers is not None else None,
                    "done": point.id in covered,
                }
            )

    decision = record.decision
    price = settings.jev.price_per_million_input_tokens_usd
    return {
        "type": "tick",
        "n": record.n,
        "t": _round(record.t, 3),
        "mode": record.mode,
        "on_screen": record.on_screen,
        "next": next_id,
        "just_said": str(record.state.get("just_said", "")),
        "questions": len(record.question_keys),
        "latency_ms": _round(record.latency_ms, 1),
        "input_tokens": record.input_tokens,
        "simulated": record.simulated,
        "error": record.error,
        "answers": summary,
        "points": points,
        "decision": {
            "action": decision.action,
            "rule": decision.rule,
            "reason": decision.reason,
            "target": decision.target,
            "evidence": {name: _round(value) for name, value in decision.evidence.items()},
        },
        "tray": [
            {"slot": item.slot, "slide": item.slide, "title": item.title, "score": _round(item.score)}
            for item in record.tray
        ],
        "hold_s": round(_seconds(hold_s), 2),
        "totals": {
            "ticks": ticks,
            "failed": failed,
            "input_tokens": input_tokens,
            "cost_usd": _round(input_tokens * price / 1_000_000, 6) or 0.0,
        },
    }


def composed(
    offer: ComposedOffer | None,
    *,
    title: str = "",
    html: str = "",
    expires_in_s: float = 0.0,
) -> dict[str, Any]:
    """A composed slide is waiting in the tray (`offer` set) or the slot is empty again (`offer` None).

    `html` is one `<section id="composed">` element, built from prepared blocks only.
    """
    if offer is None:
        return {"type": "composed", "offer": None}
    return {
        "type": "composed",
        "offer": {
            "slide": COMPOSED,
            "title": title,
            "layout": offer.layout,
            "headline": offer.headline,
            "blocks": list(offer.blocks),
            "html": html,
            "expires_in_s": round(_seconds(expires_in_s), 1),
        },
    }


def status(
    *,
    state: Literal["ok", "manual"],
    mode: Mode,
    paused: bool,
    detail: str = "",
    errors: int = 0,
) -> dict[str, Any]:
    """Sent whenever mode, paused or the health of the Jev connection changes.

    `manual` means several requests in a row failed. The page says so, the presenter uses the
    keys, and the director keeps trying in the background.
    """
    if state not in STATES:
        raise ValueError(f"unknown state {state!r}")
    return {"type": "status", "state": state, "mode": mode, "paused": paused, "detail": detail, "errors": errors}


def encode(message: Mapping[str, Any]) -> str:
    """One message as compact JSON."""
    return json.dumps(message, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
