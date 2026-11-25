"""The result file of a speech-to-text benchmark run: checking, storing, loading and scoring it.

One run is one reading of the passage, heard by one or more engines at the same time. The
benchmark page posts it to the server (`source` "page"), and `python -m director.bench whisper`
writes the same shape for a recording streamed without a browser (`source` "wav"). The shape is
the contract between the page and the server (see director/bench/server.py):

    {"version": 1, "label": "", "started": "<ISO 8601>", "user_agent": "", "seconds": 120.0,
     "passage": "<the text read aloud>", "terms": ["Jev", ...],
     "engines": {"<name>": {"events": [{"t", "text", "final", "utterance"}],
                            "statuses": [{"t", "state", "detail"}],
                            "capabilities": {...}, "error": ""}}}

A stored file adds "saved_at" (UTC, ISO 8601) and "source". All times `t` are seconds since the
run started, on one clock shared by every engine of the run.

`validate` checks a posted body and says, in one plain sentence that names the field, what is
wrong. `save` stores it under a name the server chooses. `load` reads a stored file back.
`score_result` and `pairwise_delay` measure it with director.bench.metrics.
"""

from __future__ import annotations

import json
import math
import os
import re
import statistics
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from director.types import TranscriptEvent

from . import metrics

__all__ = [
    "MAX_BODY_BYTES",
    "PairDelay",
    "ResultError",
    "SOURCES",
    "STATES",
    "VERSION",
    "engine_events",
    "format_pair_delay",
    "load",
    "pairwise_delay",
    "relative_path",
    "result_filename",
    "save",
    "score_result",
    "validate",
]

VERSION = 1
"""The version of the result shape this module writes and reads."""

MAX_BODY_BYTES = 4 * 1024 * 1024
"""The largest result body the server takes: four megabytes, far more than two minutes of events."""

STATES = ("idle", "starting", "listening", "error", "stopped")
"""The states an adapter reports (see stage/stt/index.js)."""

SOURCES = ("page", "wav")
"""Where a stored result came from: the benchmark page in a browser, or a WAV file streamed without one."""

_POSTED_KEYS = ("version", "label", "started", "user_agent", "seconds", "passage", "terms", "engines")
_STORED_KEYS = _POSTED_KEYS + ("saved_at", "source")
_ENGINE_KEYS = ("events", "statuses", "capabilities", "error")
_EVENT_KEYS = ("t", "text", "final", "utterance")
_STATUS_KEYS = ("t", "state", "detail")
_ENGINE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")
_LABEL_LIMIT = 200


class ResultError(ValueError):
    """A result body or file does not have the agreed shape. The message names the field and says what is wrong."""


# ------------------------------------------------------------------- checking


def _is_number(value: Any) -> bool:
    """True for a finite int or float. A bool is not a number here, although Python counts it as one."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _check_keys(where: str, value: Any, allowed: Sequence[str], required: Sequence[str]) -> Mapping[str, Any]:
    """Check that `value` is an object with exactly the required keys and nothing unknown."""
    if not isinstance(value, dict):
        raise ResultError(f"{where} must be a JSON object.")
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        raise ResultError(f"{where} has a field this version does not know: {unknown[0]!r}.")
    for key in required:
        if key not in value:
            raise ResultError(f"{where} is missing the field {key!r}.")
    return value


def _text(where: str, value: Any, limit: int | None = None) -> str:
    """Check a text field."""
    if not isinstance(value, str):
        raise ResultError(f"{where} must be text.")
    if limit is not None and len(value) > limit:
        raise ResultError(f"{where} is longer than {limit} characters.")
    return value


def _time(where: str, value: Any) -> float:
    """Check a time in seconds since the run started: a finite number, not below zero."""
    if not _is_number(value) or value < 0:
        raise ResultError(f"{where} must be a number of seconds, zero or more.")
    return float(value)


def _iso_time(where: str, value: Any) -> str:
    """Check an ISO 8601 time such as 2026-11-25T16:37:30.123Z."""
    text = _text(where, value, 64)
    try:
        # Python 3.11 reads the "Z" that JavaScript's toISOString writes.
        datetime.fromisoformat(text)
    except ValueError:
        raise ResultError(f"{where} must be a time in ISO 8601 form, such as 2026-11-25T16:37:30.123Z.") from None
    return text


def _event(where: str, value: Any) -> dict[str, Any]:
    """Check one transcript event by the rules of director.types.TranscriptEvent."""
    event = _check_keys(where, value, _EVENT_KEYS, _EVENT_KEYS)
    t = _time(f"{where} field 't'", event["t"])
    text = _text(f"{where} field 'text'", event["text"])
    if not isinstance(event["final"], bool):
        raise ResultError(f"{where} field 'final' must be true or false.")
    utterance = event["utterance"]
    if not isinstance(utterance, int) or isinstance(utterance, bool) or utterance < 0:
        raise ResultError(f"{where} field 'utterance' must be a whole number, zero or more.")
    return {"t": t, "text": text, "final": event["final"], "utterance": utterance}


def _status(where: str, value: Any) -> dict[str, Any]:
    """Check one status change of an adapter."""
    status = _check_keys(where, value, _STATUS_KEYS, _STATUS_KEYS)
    t = _time(f"{where} field 't'", status["t"])
    if status["state"] not in STATES:
        raise ResultError(f"{where} field 'state' must be one of {', '.join(STATES)}.")
    return {"t": t, "state": status["state"], "detail": _text(f"{where} field 'detail'", status["detail"])}


def _in_order(where: str, items: Sequence[Mapping[str, Any]]) -> None:
    """Check that times never go back: events are stored in the order in which they arrived."""
    for index in range(1, len(items)):
        if items[index]["t"] < items[index - 1]["t"]:
            raise ResultError(
                f"{where} are not in the order in which they arrived: item {index + 1} has an earlier time "
                f"than the one before it."
            )


def _engine(name: str, value: Any) -> dict[str, Any]:
    """Check the record of one engine."""
    where = f"The engine {name!r}"
    engine = _check_keys(where, value, _ENGINE_KEYS, _ENGINE_KEYS)
    if not isinstance(engine["events"], list):
        raise ResultError(f"{where} field 'events' must be a list.")
    if not isinstance(engine["statuses"], list):
        raise ResultError(f"{where} field 'statuses' must be a list.")
    events = [_event(f"Event {i + 1} of the engine {name!r}", e) for i, e in enumerate(engine["events"])]
    statuses = [_status(f"Status {i + 1} of the engine {name!r}", s) for i, s in enumerate(engine["statuses"])]
    _in_order(f"The events of the engine {name!r}", events)
    _in_order(f"The statuses of the engine {name!r}", statuses)
    if not isinstance(engine["capabilities"], dict):
        raise ResultError(f"{where} field 'capabilities' must be a JSON object (it may be empty).")
    error = _text(f"{where} field 'error'", engine["error"], 2000)
    return {"events": events, "statuses": statuses, "capabilities": engine["capabilities"], "error": error}


def validate(body: Any, *, stored: bool = False) -> dict[str, Any]:
    """Check a result body and return a clean copy. Raises ResultError naming the first field that is wrong.

    With `stored` true the body must also carry "saved_at" and "source", as a stored file does.
    Unknown fields are refused, so that a page and a server built from different versions of the
    contract notice at once instead of losing data quietly.
    """
    keys = _STORED_KEYS if stored else _POSTED_KEYS
    result = _check_keys("The result", body, keys, keys)
    if result["version"] != VERSION or isinstance(result["version"], bool):
        raise ResultError(f"The result field 'version' must be {VERSION}.")
    terms = result["terms"]
    if not isinstance(terms, list) or not all(isinstance(term, str) for term in terms):
        raise ResultError("The result field 'terms' must be a list of texts.")
    engines = result["engines"]
    if not isinstance(engines, dict) or not engines:
        raise ResultError("The result field 'engines' must be a JSON object with at least one engine.")
    for name in engines:
        if not _ENGINE_NAME.match(name):
            raise ResultError(
                "An engine name may hold only letters, digits, dots, dashes and underscores, at most 40 of them."
            )
    seconds = result["seconds"]
    if not _is_number(seconds) or seconds < 0:
        raise ResultError("The result field 'seconds' must be a number of seconds, zero or more.")
    clean: dict[str, Any] = {
        "version": VERSION,
        "label": _text("The result field 'label'", result["label"], _LABEL_LIMIT),
        "started": _iso_time("The result field 'started'", result["started"]),
        "user_agent": _text("The result field 'user_agent'", result["user_agent"], 1000),
        "seconds": float(seconds),
        "passage": _text("The result field 'passage'", result["passage"]),
        "terms": list(terms),
        "engines": {name: _engine(name, value) for name, value in engines.items()},
    }
    if stored:
        clean["saved_at"] = _iso_time("The result field 'saved_at'", result["saved_at"])
        if result["source"] not in SOURCES:
            raise ResultError(f"The result field 'source' must be one of {', '.join(SOURCES)}.")
        clean["source"] = result["source"]
    return clean


# ------------------------------------------------------------------- storing


def _slug(text: str) -> str:
    """Lower-case letters, digits and single dashes only, at most 40 characters."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:40].rstrip("-")


def result_filename(result: Mapping[str, Any], now: datetime) -> str:
    """The name a result is stored under: <UTC time>-<label, or the engine names>.json, in safe characters only.

    Nothing of the request is used as a path: the label and the engine names are reduced to
    lower-case letters, digits and dashes.
    """
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    slug = _slug(str(result.get("label") or "")) or _slug("-".join(result.get("engines") or {})) or "result"
    return f"{stamp}-{slug}.json"


def save(body: Any, folder: str | Path, *, source: str, now: datetime | None = None) -> Path:
    """Check a posted body, add "saved_at" and "source", and store it as a new file in `folder`.

    The folder is created when it does not exist. An existing file is never replaced: when the
    name is taken, "-2", "-3" and so on is added. Returns the path of the new file.
    """
    if source not in SOURCES:
        raise ResultError(f"The source of a result must be one of {', '.join(SOURCES)}.")
    clean = validate(body)
    moment = now or datetime.now(timezone.utc)
    clean["saved_at"] = moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    clean["source"] = source
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    name = result_filename(clean, moment)
    stem = name[: -len(".json")]
    data = json.dumps(clean, ensure_ascii=False, indent=1) + "\n"
    for attempt in range(1, 1000):
        path = folder / (name if attempt == 1 else f"{stem}-{attempt}.json")
        try:
            # "x" refuses an existing file, so two results stored in the same second both survive.
            with open(path, "x", encoding="utf-8") as handle:
                handle.write(data)
            return path
        except FileExistsError:
            continue
    raise ResultError(f"No free file name was found in {folder} for this result.")


def load(path: str | Path) -> dict[str, Any]:
    """Read and check a stored result file. Raises ResultError with a plain sentence when it cannot be used."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ResultError(f"The result file {path} does not exist.") from None
    except IsADirectoryError:
        raise ResultError(f"{path} is a folder, not a result file.") from None
    except UnicodeDecodeError:
        raise ResultError(f"{path} is not a result file: it is not text.") from None
    except OSError as error:
        raise ResultError(f"The result file {path} could not be read: {error.strerror or error}.") from None
    try:
        data = json.loads(text)
    except ValueError:
        raise ResultError(f"{path} is not a result file: it does not hold JSON.") from None
    try:
        return validate(data, stored=True)
    except ResultError as error:
        raise ResultError(f"{path} is not a usable result file. {error}") from None


def engine_events(result: Mapping[str, Any], engine: str) -> list[TranscriptEvent]:
    """The stored events of one engine as TranscriptEvent objects, in the order in which they arrived."""
    return [
        TranscriptEvent(text=e["text"], final=e["final"], t=float(e["t"]), utterance=e["utterance"], source=engine)
        for e in result["engines"][engine]["events"]
    ]


# ------------------------------------------------------------------- scoring


def score_result(
    result: Mapping[str, Any],
    *,
    reference: str | None = None,
    terms: Sequence[str] | None = None,
    name_format: str = "{engine}",
) -> list[metrics.EngineReport]:
    """Score every engine of a result against the passage stored in it, or against `reference`.

    The terms are those stored in the result unless `terms` is given. `name_format` names each
    engine in the report; it may use {engine} and {label}. No delay against the speech is measured,
    because nobody knows when each word was spoken: see `pairwise_delay` for a delay between engines.
    """
    text = result["passage"] if reference is None else reference
    words = list(result["terms"] if terms is None else terms)
    return [
        metrics.score_engine(
            name_format.format(engine=engine, label=result.get("label") or ""),
            engine_events(result, engine),
            text,
            words,
        )
        for engine in result["engines"]
    ]


@dataclass(frozen=True)
class PairDelay:
    """How much later a second engine showed the words that both engines of one run recognised.

    Positive values mean the second engine was slower. Times are in seconds.
    """

    first: str
    """The engine whose times are the timeline."""
    second: str
    count: int
    """Words both engines recognised, paired by aligning their final texts."""
    first_median: float | None
    """Median of (second engine's first appearance - first engine's first appearance)."""
    first_p90: float | None
    final_count: int
    """Paired words whose utterances both engines finalised."""
    final_median: float | None
    """Median of (second engine's final - first engine's final), over the words of `final_count`."""
    final_p90: float | None


def _p90(values: Sequence[float]) -> float:
    """The 90th percentile by the nearest-rank method, as in director.bench.metrics.delay."""
    ordered = sorted(values)
    rank = max(1, math.ceil(0.9 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def pairwise_delay(
    first: Sequence[TranscriptEvent], second: Sequence[TranscriptEvent], names: tuple[str, str] = ("first", "second")
) -> PairDelay:
    """Compare when two engines of one run showed the same words.

    Each engine's events are replayed into its final words with the time each word first
    appeared and the time its utterance became final (metrics.heard_words). The two word lists
    are aligned (metrics.align), and for every word that is the same on both sides the difference
    second minus first is taken: once for the first appearance and once for the final, the latter
    only where both engines finalised the word. Median and 90th percentile (nearest rank) follow.
    """
    heard_a = metrics.heard_words(first)
    heard_b = metrics.heard_words(second)
    firsts: list[float] = []
    finals: list[float] = []
    for op in metrics.align([w.word for w in heard_a], [w.word for w in heard_b]):
        if op.kind != "ok" or op.ref_index is None or op.hyp_index is None:
            continue
        a, b = heard_a[op.ref_index], heard_b[op.hyp_index]
        firsts.append(b.first_seen - a.first_seen)
        if a.final_at is not None and b.final_at is not None:
            finals.append(b.final_at - a.final_at)
    return PairDelay(
        first=names[0],
        second=names[1],
        count=len(firsts),
        first_median=statistics.median(firsts) if firsts else None,
        first_p90=_p90(firsts) if firsts else None,
        final_count=len(finals),
        final_median=statistics.median(finals) if finals else None,
        final_p90=_p90(finals) if finals else None,
    )


def _seconds(value: float | None) -> str:
    """A signed time in seconds, or a plain note when nothing was measured."""
    return "not measured" if value is None else f"{value:+.2f} s"


def format_pair_delay(pair: PairDelay) -> str:
    """The pairwise delay as a few plain lines, with the method in one line."""
    lines = [
        f"How much later {pair.second} showed a word than {pair.first} (positive: {pair.second} was slower)",
        f"  Method: both final texts are aligned word by word, and for each word both engines got right the "
        f"time of {pair.second} minus the time of {pair.first} is taken.",
    ]
    if pair.count == 0:
        lines.append("  The two engines have no recognised word in common, so nothing could be compared.")
        return "\n".join(lines)
    lines.append(
        f"  First shown: median {_seconds(pair.first_median)}, 90th percentile {_seconds(pair.first_p90)}, "
        f"over {pair.count} words"
    )
    if pair.final_count:
        lines.append(
            f"  Final:       median {_seconds(pair.final_median)}, 90th percentile {_seconds(pair.final_p90)}, "
            f"over {pair.final_count} words"
        )
    else:
        lines.append("  Final:       not measured, because no common word was finalised by both engines.")
    return "\n".join(lines)


def relative_path(path: Path, base: Path | None = None) -> str:
    """`path` relative to `base` (the current folder by default) when it lies inside it, otherwise absolute."""
    base = (base or Path.cwd()).resolve()
    full = path.resolve()
    try:
        return str(full.relative_to(base))
    except ValueError:
        return os.fspath(full)
