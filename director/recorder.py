"""The recorder: every session is written to a file, one JSON object per line.

A recording is the director's flight recorder. It holds what was heard, what Jev was asked
and what it answered on every tick, what the rules decided and why, and what the presenter
did with the keys. `director.replay` reads a recording back to try other settings on a
rehearsal, and `read_recording` hands the lines to any other tool.

The file is JSON Lines in UTF-8. Every line is one object with a `kind` and a time `t` in
director clock seconds, and the lines are in the order things happened:

    meta         the first line: format version, live or simulated, model, settings, slide ids
    transcript   one update from the speech-to-text engine
    tick         everything about one tick: state, question names, raw answers, decision, tray
    show         a slide went on screen, with the cause and, for a rule, the rule and its reason
    key          the presenter pressed a slide key
    mode         talk mode or Q&A mode was chosen
    pause        the presenter paused or resumed
    composed     a composed slide was offered, accepted, dismissed or expired

What the recorder promises:

- Nothing is lost in a crash. A line is handed to the operating system as soon as it is
  written, in one piece, so the most a crash can cost is the line that was being written.
  `read_recording` skips such a cut-off last line.
- A recording never stops a talk. Opening the file can fail, and it fails loudly, because
  that happens at start-up when someone can still fix it. After that no method raises: a
  line that cannot be written is left out and logged, and when the disk fails the recording
  stops and the talk goes on.
- An earlier recording is never overwritten. When there is one at the same path it is moved
  aside first.
- The JSON is strict. A number that JSON cannot carry (NaN or an infinity) is written as
  null, and `read_recording` refuses a file that holds one.
- The recorder writes what it is handed and nothing else. It never sees the API key, it
  does not read the environment, and `meta` has no free-form fields.
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import threading
from pathlib import Path
from types import TracebackType
from typing import Any, Callable, Mapping, get_args, get_type_hints

from .config import Settings, settings_to_dict
from .types import Action, ComposedOffer, Decision, Deck, Mode, TickRecord, TranscriptEvent, TrayItem

log = logging.getLogger("director.recorder")

VERSION = 1
"""The format of a recording, written into the meta line. A reader refuses a version it does not know."""

KINDS: tuple[str, ...] = ("meta", "transcript", "tick", "show", "key", "mode", "pause", "composed")
"""Every kind of line a recording can hold."""

_MODES: tuple[str, ...] = get_args(Mode)
_ACTIONS: tuple[str, ...] = get_args(Action)
_SLOTS: tuple[str, ...] = get_args(get_type_hints(TrayItem)["slot"])

_REQUIRED: Any = object()
"""Marks a field without a default: it has to be in the recorded object."""


class RecordingError(ValueError):
    """A recording, or one object in it, is not what the recorder writes.

    `line` is the line number in the file, counted from 1, when the error is about one line.
    """

    def __init__(self, message: str, *, line: int | None = None) -> None:
        super().__init__(message)
        self.line = line


class _NotPlain(TypeError):
    """Something that is not plain JSON was handed to the recorder. The message names its type, never its value."""


# ------------------------------------------------------------------ to plain JSON


def _plain(value: Any) -> Any:
    """`value` exactly as JSON will carry it, so that what is written is what is read back.

    Mappings become dictionaries with text keys and tuples become lists. A number that JSON
    cannot carry (NaN or an infinity) becomes None: the rules never take a missing answer
    for evidence, so "no number" is the honest way to write a number that is not one.
    """
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {_key(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    raise _NotPlain(f"a value of the type {type(value).__name__} is not plain JSON")


def _key(key: Any) -> str:
    """A dictionary key as JSON writes it. JSON only has text keys, so a whole number becomes its digits."""
    if isinstance(key, str):
        return key
    if isinstance(key, int) and not isinstance(key, bool):
        return int.__repr__(key)
    raise _NotPlain(f"a key of the type {type(key).__name__} is not plain JSON")


def _offer_to_dict(offer: ComposedOffer) -> dict[str, Any]:
    return {"blocks": offer.blocks, "layout": offer.layout, "headline": offer.headline, "made_at": offer.made_at}


def tick_to_dict(record: TickRecord) -> dict[str, Any]:
    """One tick as its recorded line: plain JSON, with the decision, its offer and the tray as nested objects.

    `tick_from_dict` turns the result back into an equal `TickRecord`. The state and the answers
    are JSON already and are copied as they are, except that a tuple inside them becomes a list.
    Raises `TypeError` when the record holds something that is not plain JSON.
    """
    decision = record.decision
    return _plain(
        {
            "kind": "tick",
            "n": record.n,
            "t": record.t,
            "mode": record.mode,
            "on_screen": record.on_screen,
            "state": record.state,
            "question_keys": record.question_keys,
            "answers": record.answers,
            "decision": {
                "action": decision.action,
                "rule": decision.rule,
                "reason": decision.reason,
                "target": decision.target,
                "evidence": decision.evidence,
                "offer": None if decision.offer is None else _offer_to_dict(decision.offer),
            },
            "tray": [
                {"slot": item.slot, "slide": item.slide, "title": item.title, "score": item.score}
                for item in record.tray
            ],
            "latency_ms": record.latency_ms,
            "input_tokens": record.input_tokens,
            "simulated": record.simulated,
            "error": record.error,
            "model": record.model,
            "settled": record.settled,
        }
    )


def event_to_dict(event: TranscriptEvent) -> dict[str, Any]:
    """One transcript event as its recorded line. `event_from_dict` turns it back into an equal event."""
    return _plain(
        {
            "kind": "transcript",
            "t": event.t,
            "text": event.text,
            "final": event.final,
            "utterance": event.utterance,
            "source": event.source,
            "page": event.page,
        }
    )


# ---------------------------------------------------------------- from plain JSON


def _json_name(value: Any) -> str:
    """What a value is, in the words of JSON, for an error message. The value itself is never shown."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true or false"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "text"
    if isinstance(value, Mapping):
        return "an object"
    if isinstance(value, (list, tuple)):
        return "a list"
    return f"a {type(value).__name__}"


def _is_number(value: Any) -> bool:
    # A JSON true must never pass as a number: in Python, bool is a kind of int.
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class _Object:
    """One recorded object being read back. Every getter checks the type and says plainly what is wrong."""

    def __init__(self, data: Any, what: str) -> None:
        if not isinstance(data, Mapping):
            raise RecordingError(f"A recorded {what} must be an object, but it is {_json_name(data)}.")
        self.data = data
        self.what = what

    def _get(self, name: str, wanted: str, fits: Callable[[Any], bool], default: Any, nullable: bool) -> Any:
        if name not in self.data:
            if default is _REQUIRED:
                raise RecordingError(f'A recorded {self.what} needs {wanted} in "{name}", but that field is missing.')
            return default
        value = self.data[name]
        if value is None and nullable:
            return None
        if not fits(value):
            raise RecordingError(
                f'A recorded {self.what} needs {wanted} in "{name}", but it holds {_json_name(value)}.'
            )
        return value

    def text(self, name: str, default: Any = _REQUIRED, *, nullable: bool = False) -> Any:
        return self._get(name, "text", lambda value: isinstance(value, str), default, nullable)

    def number(self, name: str, default: Any = _REQUIRED, *, nullable: bool = False) -> Any:
        value = self._get(name, "a number", _is_number, default, nullable)
        return float(value) if _is_number(value) else value

    def whole(self, name: str, default: Any = _REQUIRED, *, nullable: bool = False) -> Any:
        return self._get(name, "a whole number", _is_whole, default, nullable)

    def flag(self, name: str, default: Any = _REQUIRED) -> Any:
        return self._get(name, "true or false", lambda value: isinstance(value, bool), default, False)

    def one_of(self, name: str, allowed: tuple[str, ...]) -> Any:
        wanted = "one of " + ", ".join(allowed)
        value = self._get(name, wanted, lambda value: isinstance(value, str), _REQUIRED, False)
        if value not in allowed:
            raise RecordingError(f'A recorded {self.what} needs {wanted} in "{name}", but it holds "{value[:40]}".')
        return value

    def table(self, name: str, default: Any = _REQUIRED, *, nullable: bool = False) -> Any:
        return self._get(name, "an object", lambda value: isinstance(value, Mapping), default, nullable)

    def items(self, name: str) -> Any:
        return self._get(name, "a list", lambda value: isinstance(value, (list, tuple)), _REQUIRED, False)

    def texts(self, name: str) -> tuple[str, ...]:
        values = self.items(name)
        if not all(isinstance(value, str) for value in values):
            raise RecordingError(f'A recorded {self.what} needs a list of text in "{name}".')
        return tuple(values)


def _check_kind(data: Any, kind: str, what: str) -> None:
    """A line of another kind handed to the wrong reader is a mistake worth a clear message."""
    found = data.get("kind", kind) if isinstance(data, Mapping) else kind
    if found != kind:
        raise RecordingError(f'This is not a recorded {what}: its "kind" is not "{kind}".')


def _offer_from_dict(data: Any) -> ComposedOffer:
    offer = _Object(data, "composed slide")
    return ComposedOffer(
        blocks=offer.texts("blocks"),
        layout=offer.text("layout"),
        headline=offer.text("headline"),
        made_at=offer.number("made_at"),
    )


def _decision_from_dict(data: Any) -> Decision:
    decision = _Object(data, "decision")
    evidence = decision.table("evidence", {})
    for name, value in evidence.items():
        if value is not None and not _is_number(value):
            raise RecordingError(
                f'A recorded decision needs numbers in "evidence", but "{name}" holds {_json_name(value)}.'
            )
    offer = decision.table("offer", None, nullable=True)
    return Decision(
        action=decision.one_of("action", _ACTIONS),
        rule=decision.text("rule"),
        reason=decision.text("reason", ""),
        target=decision.text("target", None, nullable=True),
        # A null stands for a number that JSON could not carry. It is left out: it was never evidence.
        evidence={str(name): float(value) for name, value in evidence.items() if value is not None},
        offer=None if offer is None else _offer_from_dict(offer),
    )


def _tray_item_from_dict(data: Any) -> TrayItem:
    item = _Object(data, "tray item")
    return TrayItem(
        slot=item.one_of("slot", _SLOTS),
        slide=item.text("slide"),
        title=item.text("title"),
        score=item.number("score", None, nullable=True),
    )


def tick_from_dict(data: Mapping[str, Any]) -> TickRecord:
    """The `TickRecord` that `tick_to_dict` was given, from its dictionary or from a recorded tick line.

    Tuples come back as tuples, and the decision, its offer and the tray come back as their
    own types. Raises `RecordingError`, a `ValueError`, when a field is missing or holds the
    wrong type. A field this version does not know is ignored.
    """
    _check_kind(data, "tick", "tick")
    tick = _Object(data, "tick")
    return TickRecord(
        n=tick.whole("n"),
        t=tick.number("t"),
        mode=tick.one_of("mode", _MODES),
        on_screen=tick.text("on_screen"),
        state=dict(tick.table("state")),
        question_keys=tick.texts("question_keys"),
        answers=dict(tick.table("answers")),
        decision=_decision_from_dict(tick.table("decision")),
        tray=tuple(_tray_item_from_dict(item) for item in tick.items("tray")),
        latency_ms=tick.number("latency_ms", None, nullable=True),
        input_tokens=tick.whole("input_tokens", None, nullable=True),
        simulated=tick.flag("simulated", False),
        error=tick.text("error", ""),
        # Recordings made before the answering model was kept have no such field.
        model=tick.text("model", ""),
        # Recordings made before settled ticks existed have no such field.
        settled=tick.flag("settled", False),
    )


def event_from_dict(data: Mapping[str, Any]) -> TranscriptEvent:
    """The `TranscriptEvent` that `event_to_dict` was given, from its dictionary or from a recorded transcript line.

    `utterance`, `source` and `page` may be left out, as in a transcript written by hand or
    recorded before connections were numbered: they then take the defaults of `TranscriptEvent`.
    Raises `RecordingError`, a `ValueError`, when a field is missing or holds the wrong type.
    """
    _check_kind(data, "transcript", "transcript line")
    event = _Object(data, "transcript line")
    return TranscriptEvent(
        text=event.text("text"),
        final=event.flag("final"),
        t=event.number("t"),
        utterance=event.whole("utterance", 0),
        source=event.text("source", "chrome"),
        page=event.whole("page", 0),
    )


# ------------------------------------------------------------------- the recorder


def _set_aside(path: Path) -> Path | None:
    """Move a recording that is already at `path` out of the way. Returns where it went, or None when there was none.

    `talk.jsonl` becomes `talk.1.jsonl`, or the first number that is free. An empty file holds
    no recording and is simply reused.
    """
    try:
        occupied = path.is_file() and path.stat().st_size > 0
    except OSError:
        occupied = False
    if not occupied:
        return None
    number = 1
    while True:
        spare = path.with_name(f"{path.stem}.{number}{path.suffix}")
        if not os.path.lexists(spare):
            path.rename(spare)
            return spare
        number += 1


def _encode(line: Mapping[str, Any]) -> bytes:
    """One plain line as UTF-8 JSON with its line end."""
    text = json.dumps(line, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    try:
        return (text + "\n").encode("utf-8")
    except UnicodeEncodeError:
        # Half of a surrogate pair, which a browser can send when it cuts an emoji in two, cannot
        # be written as UTF-8. Escaped as \udXXX it can, and it reads back as the same text.
        return (json.dumps(line, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n").encode("ascii")


def _append(handle: io.FileIO, data: bytes) -> None:
    """Hand all of `data` to the operating system. For a file on disk that is one write: a whole line or nothing."""
    view = memoryview(data)
    while view:
        written = handle.write(view)
        if not written:
            raise OSError("the operating system did not take the line")
        view = view[written:]


class Recorder:
    """Writes one session to a file, one JSON object per line.

    `Recorder(None)` records nothing: every method returns at once, so the director can call
    its recorder without asking whether there is one.

    With a path, the parent folder is created and the file is opened straight away. That is
    the only moment a recorder raises (`OSError`), because it is the moment someone can still
    fix the problem. A recording that is already at the path is moved aside, never overwritten;
    `previous` says where it went. After `close`, every method is a no-op again.
    """

    def __init__(self, path: str | Path | None) -> None:
        self.path: Path | None = None
        """Where this recorder writes, or None when it records nothing."""
        self.previous: Path | None = None
        """Where the recording that was already at `path` was moved to, or None when there was none."""
        self.lines = 0
        """Lines written so far."""
        self.dropped = 0
        """Lines that were left out because they could not be written as JSON."""
        self.error = ""
        """One plain sentence when the recording had to stop, for example because the disk is full. Else ""."""
        self._file: io.FileIO | None = None
        # The director runs on one thread, but a speech-to-text engine may not. Two lines must never mix.
        self._lock = threading.Lock()
        self._complained: set[str] = set()
        if path is None:
            return
        target = Path(path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        self.previous = _set_aside(target)
        # Unbuffered: a line reaches the operating system in the same call that writes it.
        self._file = open(target, "wb", buffering=0)
        self.path = target

    # ----------------------------------------------------------------- the lines

    def meta(self, *, settings: Settings, deck: Deck, simulated: bool, model: str, started_wall: str = "") -> None:
        """Record what the session runs with. Call it once, before anything else, so that it is the first line.

        `started_wall` is the wall-clock time the session started, as text. It is only for people:
        every other time in a recording is in director clock seconds.
        """
        if self._file is None:
            return
        self._record(
            "meta",
            lambda: _plain(
                {
                    "kind": "meta",
                    "t": 0.0,
                    "version": VERSION,
                    "started": started_wall,
                    "jev": "simulated" if simulated else "live",
                    "model": model,
                    "settings": settings_to_dict(settings),
                    "slides": [slide.id for slide in deck.slides],
                    "first": deck.slides[0].id if deck.slides else "",
                }
            ),
        )

    def transcript(self, event: TranscriptEvent) -> None:
        """Record one update from the speech-to-text engine."""
        if self._file is None:
            return
        self._record("transcript", lambda: event_to_dict(event))

    def tick(self, record: TickRecord) -> None:
        """Record everything about one tick."""
        if self._file is None:
            return
        self._record("tick", lambda: tick_to_dict(record))

    def show(self, *, t: float, slide: str, cause: str, rule: str = "", reason: str = "") -> None:
        """Record that `slide` went on screen. `cause` is rule, key, composed or sync; a rule comes with its reason."""
        if self._file is None:
            return
        self._record(
            "show",
            lambda: _plain({"kind": "show", "t": t, "slide": slide, "cause": cause, "rule": rule, "reason": reason}),
        )

    def key(self, *, t: float, action: str, slide: str) -> None:
        """Record a slide key. `slide` is the slide the page shows after the key press."""
        if self._file is None:
            return
        self._record("key", lambda: _plain({"kind": "key", "t": t, "action": action, "slide": slide}))

    def mode(self, *, t: float, mode: str) -> None:
        """Record that talk mode or Q&A mode was chosen."""
        if self._file is None:
            return
        self._record("mode", lambda: _plain({"kind": "mode", "t": t, "mode": mode}))

    def pause(self, *, t: float, paused: bool) -> None:
        """Record that the presenter paused (True) or resumed (False)."""
        if self._file is None:
            return
        self._record("pause", lambda: _plain({"kind": "pause", "t": t, "paused": paused}))

    def composed(self, *, t: float, event: str, offer: ComposedOffer | None = None) -> None:
        """Record what happened to a composed slide. `event` is offered, accepted, dismissed or expired."""
        if self._file is None:
            return
        self._record(
            "composed",
            lambda: _plain(
                {
                    "kind": "composed",
                    "t": t,
                    "event": event,
                    "offer": None if offer is None else _offer_to_dict(offer),
                }
            ),
        )

    # ------------------------------------------------------------------- closing

    def close(self) -> None:
        """Close the file. Safe to call twice, and safe when nothing was ever recorded."""
        with self._lock:
            handle, self._file = self._file, None
        if handle is None:
            return
        try:
            # Every line is with the operating system already. This asks it to put them on the
            # disk, so that a finished recording also survives a power cut.
            os.fsync(handle.fileno())
        except OSError:
            pass  # not every file can do this (a pipe, /dev/null), and the lines are written either way
        try:
            handle.close()
        except OSError as error:
            log.error("the recording %s did not close cleanly (%s)", self.path, error.strerror or type(error).__name__)

    def __enter__(self) -> Recorder:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    # ----------------------------------------------------------------- internals

    def _record(self, kind: str, make: Callable[[], dict[str, Any]]) -> None:
        """Build one line and write it. This never raises: the talk matters more than its recording."""
        try:
            data = _encode(make())
        except Exception as error:  # noqa: BLE001 - whatever is wrong with one line, the talk goes on
            with self._lock:
                self.dropped += 1
                self._complain(kind, error)
            return
        with self._lock:
            handle = self._file
            if handle is None:
                return
            try:
                _append(handle, data)
            except (OSError, ValueError) as error:
                # Stop for good. The file then ends in at most one cut-off line, which
                # `read_recording` skips, so everything recorded up to here stays readable.
                self._file = None
                reason = (error.strerror if isinstance(error, OSError) else None) or type(error).__name__
                self.error = (
                    f"The recording stopped at line {self.lines + 1}: {self.path} could not be written ({reason})."
                )
                log.error("%s The talk is not affected.", self.error)
                try:
                    handle.close()
                except (OSError, ValueError):
                    pass
                return
            self.lines += 1

    def _complain(self, kind: str, error: Exception) -> None:
        """Log a line that was left out, once for each kind of problem, and never with the line's contents."""
        reason = str(error) if isinstance(error, _NotPlain) else type(error).__name__
        note = f"{kind}: {reason}"
        if note not in self._complained:
            self._complained.add(note)
            log.error("a %s line was left out of the recording: %s", kind, reason)


# -------------------------------------------------------------------- reading back


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a JSON number")


def _finite(text: str) -> float:
    # Python reads a number such as 1e999 as infinity. Strict JSON has no infinity.
    number = float(text)
    if not math.isfinite(number):
        raise ValueError(f"{text[:24]} is too large to be a JSON number")
    return number


def _parse_line(raw: bytes, *, first: bool) -> dict[str, Any]:
    """One line of a recording as a dictionary. Raises `ValueError` for anything else."""
    # An editor may have put a byte order mark in front of the first line. It is not part of the JSON.
    text = raw.decode("utf-8-sig" if first else "utf-8")
    line = json.loads(text, parse_constant=_refuse_constant, parse_float=_finite)
    if not isinstance(line, dict):
        raise ValueError("the line is JSON, but not an object")
    return line


def read_recording(path: str | Path) -> list[dict[str, Any]]:
    """Every line of a recording as a dictionary, in the order it was written.

    A last line that is not a complete JSON object is skipped: the process died while it was
    writing it. A line like that anywhere else means the file is damaged, and raises
    `RecordingError`, a `ValueError`, that names the line number. Empty lines are ignored.
    A missing file raises `OSError`.
    """
    lines: list[dict[str, Any]] = []
    broken: RecordingError | None = None
    with open(path, "rb") as handle:
        for number, raw in enumerate(handle, start=1):
            if not raw.strip():
                continue
            if broken is not None:
                # A line follows the broken one, so it was not cut off at the end of the file.
                raise broken
            try:
                lines.append(_parse_line(raw, first=number == 1))
            except ValueError as error:
                reason = "it is not UTF-8 text" if isinstance(error, UnicodeDecodeError) else str(error)
                broken = RecordingError(
                    f"{path}: line {number} is not a complete JSON object ({reason}). "
                    "Only the last line of a recording may be cut off.",
                    line=number,
                )
                broken.__cause__ = error
    if broken is not None:
        log.warning("%s: line %d, the last one, was cut off and was skipped", path, broken.line)
    return lines
