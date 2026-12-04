"""The notes of the review page, kept in one JSON file (review/notes.json by default).

The review page (stage/review.html) lets the presenter pin comments on a slide, draw on it, ask
for a text change or comment on a slide as a whole. Each of those is a note. The server re-reads
the file for every change, applies one operation and writes it back whole, so an edit made to the
file between two changes (Claude marking a note done, say) is kept.

The file:

    {"version": 1, "notes": [{"id": "n1", "slide": "sec-middle", "kind": "pin", ...}, ...]}

Every coordinate is in the 1920 by 1080 slide frame. Nothing here touches the slides.
"""

from __future__ import annotations

import copy
import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any

MAX_REQUEST_BYTES = 256 * 1024
MAX_FILE_BYTES = 5 * 1024 * 1024
KINDS = ("pin", "stroke", "text", "slide")
STATUSES = ("open", "done")
FRAME_W = 1920
FRAME_H = 1080
MAX_POINTS = 5000
MAX_UNDER = 5
LONG_TEXT = 4000
SHORT_TEXT = 500
MAX_STEP = 100

FIELDS = {
    "id", "slide", "slide_title", "kind", "at", "points", "box", "under", "target",
    "comment", "text_wanted", "status", "reply", "created", "step",
}
SET_BY_STORE = {"id", "status", "created", "reply"}
REQUIRED = {"pin": ("at",), "stroke": ("points", "box"), "text": ("target", "text_wanted"), "slide": ("comment",)}
CHANGEABLE = {"comment", "text_wanted", "status"}


class ReviewError(ValueError):
    """A note, an operation or the notes file is not acceptable. The message is shown as it is."""


def empty() -> dict[str, Any]:
    """A notes document with no notes."""
    return {"version": 1, "notes": []}


# ------------------------------------------------------------------ checking


def _text(value: Any, name: str, limit: int, *, non_empty: bool = False) -> None:
    if not isinstance(value, str):
        raise ReviewError(f"{name} must be text.")
    if len(value) > limit:
        raise ReviewError(f"{name} is longer than {limit} characters.")
    if non_empty and not value.strip():
        raise ReviewError(f"{name} must not be empty.")


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ReviewError(f"{name} must be a number.")
    return float(value)


def _in_frame(x: Any, y: Any, name: str) -> None:
    if not 0 <= _number(x, f"{name} x") <= FRAME_W or not 0 <= _number(y, f"{name} y") <= FRAME_H:
        raise ReviewError(f"{name} lies outside the {FRAME_W} by {FRAME_H} slide.")


def _object(value: Any, name: str, keys: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise ReviewError(f"{name} must have exactly the fields {', '.join(sorted(keys))}.")
    return value


def _check_note(note: Any) -> None:
    if not isinstance(note, dict):
        raise ReviewError("A note must be an object.")
    unknown = set(note) - FIELDS
    if unknown:
        raise ReviewError(f"A note has unknown fields: {', '.join(sorted(unknown))}.")
    _text(note.get("slide"), "slide", 200, non_empty=True)
    kind = note.get("kind")
    if kind not in KINDS:
        raise ReviewError(f"kind must be one of {', '.join(KINDS)}.")
    for field in REQUIRED[kind]:
        if field not in note:
            raise ReviewError(f"A {kind} note needs {field}.")
    if "slide_title" in note:
        _text(note["slide_title"], "slide_title", SHORT_TEXT)
    for field in ("comment", "text_wanted", "reply"):
        if field in note:
            _text(note[field], field, LONG_TEXT, non_empty=(field == "comment" and kind == "slide"))
    if "status" in note and note["status"] not in STATUSES:
        raise ReviewError(f"status must be one of {', '.join(STATUSES)}.")
    if "step" in note:
        # The click-through step of the slide the note was left on: 0 is the slide as it opens.
        step = note["step"]
        if isinstance(step, bool) or not isinstance(step, int) or not 0 <= step <= MAX_STEP:
            raise ReviewError(f"step must be a whole number from 0 to {MAX_STEP}.")
    if "id" in note:
        _text(note["id"], "id", 20, non_empty=True)
    if "created" in note:
        _text(note["created"], "created", 64)
    if "at" in note:
        at = _object(note["at"], "at", {"x", "y"})
        _in_frame(at["x"], at["y"], "at")
    if "points" in note:
        points = note["points"]
        if not isinstance(points, list) or not 2 <= len(points) <= MAX_POINTS:
            raise ReviewError(f"points must be a list of 2 to {MAX_POINTS} points.")
        for point in points:
            if not isinstance(point, list) or len(point) != 2:
                raise ReviewError("Each point must be [x, y].")
            _in_frame(point[0], point[1], "A point")
    if "box" in note:
        box = _object(note["box"], "box", {"x", "y", "w", "h"})
        for key in ("x", "y"):
            _number(box[key], f"box {key}")
        if _number(box["w"], "box w") < 0 or _number(box["h"], "box h") < 0:
            raise ReviewError("box w and h must not be negative.")
    if "under" in note:
        under = note["under"]
        if not isinstance(under, list) or len(under) > MAX_UNDER:
            raise ReviewError(f"under must be a list of at most {MAX_UNDER} elements.")
        for item in under:
            item = _object(item, "Each element under a note", {"tag", "text"})
            _text(item["tag"], "tag", 40)
            _text(item["text"], "text", SHORT_TEXT)
    if "target" in note:
        target = _object(note["target"], "target", {"tag", "path", "text_now"})
        _text(target["tag"], "target tag", 40)
        _text(target["path"], "target path", SHORT_TEXT)
        _text(target["text_now"], "target text_now", LONG_TEXT)


def validate(doc: Any) -> None:
    """Raise `ReviewError` unless `doc` is a whole, valid notes document."""
    if not isinstance(doc, dict) or set(doc) != {"version", "notes"} or doc["version"] != 1:
        raise ReviewError('The notes document must be {"version": 1, "notes": [...]}.')
    if not isinstance(doc["notes"], list):
        raise ReviewError("notes must be a list.")
    seen: set[str] = set()
    for note in doc["notes"]:
        _check_note(note)
        for field in ("id", "status", "created"):
            if field not in note:
                raise ReviewError(f"A saved note needs {field}.")
        if note["id"] in seen:
            raise ReviewError(f"The id {note['id']} is used twice.")
        seen.add(note["id"])


# ------------------------------------------------------------------ changing


def _next_id(notes: list[dict[str, Any]]) -> str:
    highest = 0
    for note in notes:
        number = note["id"][1:]
        if note["id"].startswith("n") and number.isdigit():
            highest = max(highest, int(number))
    return f"n{highest + 1}"


def _find(notes: list[dict[str, Any]], note_id: Any) -> int:
    for index, note in enumerate(notes):
        if note["id"] == note_id:
            return index
    raise ReviewError(f"There is no note {note_id}.")


def apply(doc: dict[str, Any], op: Any, now: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Apply one operation to a copy of `doc`. Returns the new document and the note added or changed.

    The operations are {"op": "add", "note": {...}}, {"op": "update", "id": ..., "changes": {...}}
    and {"op": "delete", "id": ...}. `doc` itself is never changed.
    """
    if not isinstance(op, dict):
        raise ReviewError("An operation must be an object.")
    kind = op.get("op")
    shapes = {"add": {"op", "note"}, "update": {"op", "id", "changes"}, "delete": {"op", "id"}}
    if kind not in shapes:
        raise ReviewError("op must be add, update or delete.")
    if set(op) != shapes[kind]:
        raise ReviewError(f"An {kind} operation has exactly the fields {', '.join(sorted(shapes[kind]))}.")
    result = copy.deepcopy(doc)
    notes = result["notes"]
    if kind == "add":
        note = op["note"]
        if not isinstance(note, dict):
            raise ReviewError("note must be an object.")
        given = set(note) & SET_BY_STORE
        if given:
            raise ReviewError(f"A new note must not carry {', '.join(sorted(given))}.")
        note = dict(copy.deepcopy(note), id=_next_id(notes), status="open", created=now)
        _check_note(note)
        notes.append(note)
        return result, note
    index = _find(notes, op["id"])
    if kind == "delete":
        del notes[index]
        return result, None
    changes = op["changes"]
    if not isinstance(changes, dict) or not changes:
        raise ReviewError("changes must be an object with at least one field.")
    refused = set(changes) - CHANGEABLE
    if refused:
        raise ReviewError(f"Only {', '.join(sorted(CHANGEABLE))} can change, not {', '.join(sorted(refused))}.")
    note = dict(notes[index], **copy.deepcopy(changes))
    _check_note(note)
    notes[index] = note
    return result, note


# ------------------------------------------------------------------ the file


def load(path: Path) -> dict[str, Any]:
    """The notes in `path`, or an empty document when the file does not exist yet."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty()
    except OSError as error:
        raise ReviewError(f"{path} could not be read: {error.strerror or error}.") from error
    try:
        doc = json.loads(text)
        validate(doc)
    except (json.JSONDecodeError, ReviewError) as error:
        raise ReviewError(f"{path} is not a valid notes file ({error}). Fix it or move it away, then reload.") from error
    return doc


def save(path: Path, doc: dict[str, Any]) -> None:
    """Write `doc` to `path` whole: to a temporary file next to it first, then renamed over it."""
    validate(doc)
    data = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    if len(data) > MAX_FILE_BYTES:
        raise ReviewError(f"The notes file would grow past {MAX_FILE_BYTES} bytes. Delete some notes first.")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=".notes-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
