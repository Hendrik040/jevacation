"""Versions of the deck, kept in deck/versions.json.

Version 1 is always the whole deck and is not in the file. Every later version is the whole deck
minus the slides cut from it, so a slide that is fixed or added later is fixed or added in every
version that has not cut it. The review page makes versions and cuts slides; `serve --version N`
runs the talk on version N.

The file:

    {"versions": [{"number": 2, "cut": ["why-money", "parts-bin"]}, ...]}
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Sequence

WHOLE = 1


class VersionError(ValueError):
    """A version, an operation or the versions file is not acceptable. The message is shown as it is."""


def empty() -> dict[str, Any]:
    """A versions document with only version 1, the whole deck."""
    return {"versions": []}


def _whole_number(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise VersionError(f"{name} must be a whole number.")
    return value


def validate(doc: Any) -> None:
    """Raise `VersionError` unless `doc` is a whole, valid versions document."""
    if not isinstance(doc, dict) or set(doc) != {"versions"} or not isinstance(doc["versions"], list):
        raise VersionError('The versions document must be {"versions": [...]}.')
    seen: set[int] = set()
    for version in doc["versions"]:
        if not isinstance(version, dict) or set(version) != {"number", "cut"}:
            raise VersionError('Each version must have exactly "number" and "cut".')
        number = _whole_number(version["number"], "number")
        if number <= WHOLE:
            raise VersionError("Version 1 is the whole deck and is not written in the file; numbers start at 2.")
        if number in seen:
            raise VersionError(f"Version {number} is written twice.")
        seen.add(number)
        cut = version["cut"]
        if not isinstance(cut, list) or not all(isinstance(slide, str) and slide for slide in cut):
            raise VersionError(f"Version {number}: cut must be a list of slide ids.")


def _find(doc: dict[str, Any], number: Any) -> dict[str, Any]:
    number = _whole_number(number, "version")
    if number == WHOLE:
        raise VersionError("Version 1 is the whole deck: it cannot be cut or deleted. Make a new version to cut slides.")
    for version in doc["versions"]:
        if version["number"] == number:
            return version
    raise VersionError(f"There is no version {number}.")


def kept(slide_ids: Sequence[str], doc: dict[str, Any], number: int) -> list[str]:
    """The slides of version `number`, in deck order."""
    if number == WHOLE:
        return list(slide_ids)
    for version in doc["versions"]:
        if version["number"] == number:
            cut = set(version["cut"])
            return [slide for slide in slide_ids if slide not in cut]
    raise VersionError(f"There is no version {number}.")


def apply(doc: dict[str, Any], op: Any, slide_ids: Sequence[str]) -> tuple[dict[str, Any], int]:
    """Apply one operation to a copy of `doc`. Returns the new document and the version it touched.

    The operations are {"op": "new", "from": N}, which copies version N into a new one,
    {"op": "cut", "version": N, "slide": id, "cut": true or false} and {"op": "delete", "version": N}.
    """
    if not isinstance(op, dict):
        raise VersionError("An operation must be an object.")
    shapes = {"new": {"op", "from"}, "cut": {"op", "version", "slide", "cut"}, "delete": {"op", "version"}}
    kind = op.get("op")
    if kind not in shapes:
        raise VersionError("op must be new, cut or delete.")
    if set(op) != shapes[kind]:
        raise VersionError(f"A {kind} operation has exactly the fields {', '.join(sorted(shapes[kind]))}.")
    result = copy.deepcopy(doc)
    versions = result["versions"]
    if kind == "new":
        source = _whole_number(op["from"], "from")
        cut = [] if source == WHOLE else list(_find(result, source)["cut"])
        number = max([WHOLE, *(version["number"] for version in versions)]) + 1
        versions.append({"number": number, "cut": cut})
        return result, number
    version = _find(result, op["version"])
    if kind == "delete":
        versions.remove(version)
        return result, version["number"]
    slide, cut = op["slide"], op["cut"]
    if not isinstance(cut, bool):
        raise VersionError("cut must be true or false.")
    if slide not in slide_ids:
        raise VersionError(f"The deck has no slide {slide!r}.")
    if cut and slide not in version["cut"]:
        if len(kept(slide_ids, result, version["number"])) <= 1:
            raise VersionError(f"Version {version['number']} must keep at least one slide.")
        version["cut"].append(slide)
    elif not cut and slide in version["cut"]:
        version["cut"].remove(slide)
    order = {slide_id: index for index, slide_id in enumerate(slide_ids)}
    version["cut"].sort(key=lambda slide_id: order.get(slide_id, len(order)))
    return result, version["number"]


def load(path: Path) -> dict[str, Any]:
    """The versions in `path`, or only version 1 when the file does not exist yet."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty()
    except OSError as error:
        raise VersionError(f"{path} could not be read: {error.strerror or error}.") from error
    try:
        doc = json.loads(text)
        validate(doc)
    except (json.JSONDecodeError, VersionError) as error:
        raise VersionError(f"{path} is not a valid versions file ({error}). Fix it or move it away, then reload.") from error
    return doc


def save(path: Path, doc: dict[str, Any]) -> None:
    """Write `doc` to `path` whole: to a temporary file next to it first, then renamed over it."""
    validate(doc)
    data = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=".versions-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def narrow(deck: Any, payload: dict[str, Any], keep: Sequence[str]) -> tuple[Any, dict[str, Any]]:
    """The deck and the stage page's slides with only the slides in `keep`, numbered again from 0."""
    import dataclasses

    wanted = set(keep)
    slides = tuple(
        dataclasses.replace(slide, index=index)
        for index, slide in enumerate(slide for slide in deck.slides if slide.id in wanted)
    )
    pages = [page for page in payload["slides"] if page["id"] in wanted]
    return dataclasses.replace(deck, slides=slides), {**payload, "slides": pages}
