"""Tests for director/review.py: the notes the review page saves in review/notes.json."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from director import review
from director.review import ReviewError, apply, empty, load, save, validate

NOW = "2026-11-29T12:00:00Z"


def pin(slide: str = "sec-middle", **extra: object) -> dict:
    note = {"slide": slide, "slide_title": "One Cut, No Middle", "kind": "pin", "at": {"x": 100, "y": 200}, "comment": "shorter?"}
    note.update(extra)
    return note


def add(doc: dict, note: dict) -> tuple[dict, dict | None]:
    return apply(doc, {"op": "add", "note": note}, NOW)


def test_missing_file_loads_empty(tmp_path: Path) -> None:
    assert load(tmp_path / "none.json") == empty() == {"version": 1, "notes": []}


def test_add_sets_id_status_and_time() -> None:
    doc, first = add(empty(), pin())
    doc, second = add(doc, pin(comment="again"))
    assert first is not None and second is not None
    assert [first["id"], second["id"]] == ["n1", "n2"]
    assert first["status"] == "open" and first["created"] == NOW
    assert [note["id"] for note in doc["notes"]] == ["n1", "n2"]


def test_ids_continue_after_the_highest() -> None:
    doc = {"version": 1, "notes": [dict(pin(), id="n7", status="open", created=NOW)]}
    _, note = add(doc, pin())
    assert note is not None and note["id"] == "n8"
    doc = {"version": 1, "notes": [dict(pin(), id="n3", status="open", created=NOW), dict(pin(), id="n7", status="open", created=NOW)]}
    doc, _ = apply(doc, {"op": "delete", "id": "n7"}, NOW)
    _, note = add(doc, pin())
    assert note is not None and note["id"] == "n4"


def test_add_does_not_change_the_document_passed_in() -> None:
    doc = empty()
    before = copy.deepcopy(doc)
    add(doc, pin())
    assert doc == before


@pytest.mark.parametrize(
    "note",
    [
        {"slide": "a", "kind": "pin", "comment": "no spot"},
        {"slide": "a", "kind": "stroke", "box": {"x": 0, "y": 0, "w": 1, "h": 1}},
        {"slide": "a", "kind": "text", "target": {"tag": "h1", "path": "section > h1", "text_now": "x"}},
        {"slide": "a", "kind": "slide"},
        {"slide": "", "kind": "slide", "comment": "no slide"},
        {"slide": "a", "kind": "circle", "comment": "unknown kind"},
    ],
)
def test_each_kind_needs_its_fields(note: dict) -> None:
    with pytest.raises(ReviewError):
        add(empty(), note)


@pytest.mark.parametrize("point", [[1921, 0], [0, -1], [5, 1081]])
def test_points_outside_the_frame_are_refused(point: list[int]) -> None:
    stroke = {"slide": "a", "kind": "stroke", "points": [[0, 0], point], "box": {"x": 0, "y": 0, "w": 1, "h": 1}}
    with pytest.raises(ReviewError):
        add(empty(), stroke)


def test_a_stroke_inside_the_frame_is_kept() -> None:
    stroke = {"slide": "a", "kind": "stroke", "points": [[0, 0], [1920, 1080]], "box": {"x": 0, "y": 0, "w": 1920, "h": 1080},
              "under": [{"tag": "td", "text": "below 0.85"}]}
    _, note = add(empty(), stroke)
    assert note is not None and note["points"] == [[0, 0], [1920, 1080]]


def test_unknown_fields_and_unknown_ops_are_refused() -> None:
    with pytest.raises(ReviewError):
        add(empty(), pin(colour="red"))
    with pytest.raises(ReviewError):
        add(empty(), pin(id="n9"))
    with pytest.raises(ReviewError):
        apply(empty(), {"op": "rename", "id": "n1"}, NOW)
    with pytest.raises(ReviewError):
        apply(empty(), {"op": "add", "note": pin(), "extra": 1}, NOW)


def test_update_changes_only_allowed_fields() -> None:
    doc, _ = add(empty(), pin())
    doc, note = apply(doc, {"op": "update", "id": "n1", "changes": {"status": "done", "comment": "ok"}}, NOW)
    assert note is not None and note["status"] == "done" and note["comment"] == "ok"
    assert doc["notes"][0]["status"] == "done"
    with pytest.raises(ReviewError):
        apply(doc, {"op": "update", "id": "n1", "changes": {"slide": "cover"}}, NOW)
    with pytest.raises(ReviewError):
        apply(doc, {"op": "update", "id": "n1", "changes": {"status": "maybe"}}, NOW)
    with pytest.raises(ReviewError):
        apply(doc, {"op": "update", "id": "n9", "changes": {"comment": "x"}}, NOW)


def test_delete_removes_the_note() -> None:
    doc, _ = add(empty(), pin())
    doc, note = apply(doc, {"op": "delete", "id": "n1"}, NOW)
    assert note is None and doc["notes"] == []


def test_delete_unknown_id_is_refused() -> None:
    with pytest.raises(ReviewError):
        apply(empty(), {"op": "delete", "id": "n1"}, NOW)


def test_validate_refuses_duplicate_ids() -> None:
    note = dict(pin(), id="n1", status="open", created=NOW)
    with pytest.raises(ReviewError):
        validate({"version": 1, "notes": [note, dict(note)]})


def test_save_writes_formatted_json_and_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "review" / "notes.json"
    doc, _ = add(empty(), pin(comment="Ünïcode"))
    save(path, doc)
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n") and "Ünïcode" in text
    assert text == json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    assert load(path) == doc


def test_save_leaves_no_temporary_file(tmp_path: Path) -> None:
    path = tmp_path / "notes.json"
    save(path, add(empty(), pin())[0])
    save(path, add(load(path), pin())[0])
    assert sorted(p.name for p in tmp_path.iterdir()) == ["notes.json"]


def test_save_refuses_a_document_over_the_file_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "notes.json"
    save(path, empty())
    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(review, "MAX_FILE_BYTES", 50)
    with pytest.raises(ReviewError):
        save(path, add(empty(), pin(comment="x" * 100))[0])
    assert path.read_text(encoding="utf-8") == before


def test_invalid_json_on_disk_names_the_file(tmp_path: Path) -> None:
    path = tmp_path / "notes.json"
    path.write_text("{oops", encoding="utf-8")
    with pytest.raises(ReviewError, match="notes.json"):
        load(path)


def test_a_valid_json_file_with_a_bad_note_names_the_file(tmp_path: Path) -> None:
    path = tmp_path / "notes.json"
    path.write_text(json.dumps({"version": 1, "notes": [{"slide": "a"}]}), encoding="utf-8")
    with pytest.raises(ReviewError, match="notes.json"):
        load(path)


def test_a_note_keeps_the_click_it_was_left_on() -> None:
    doc, _ = apply(empty(), {"op": "add", "note": {"slide": "pipeline", "kind": "slide", "comment": "Step 4 reads badly.", "step": 3}}, "now")
    assert doc["notes"][0]["step"] == 3


@pytest.mark.parametrize("step", [-1, review.MAX_STEP + 1, 1.5, True, "2"])
def test_a_note_step_must_be_a_small_whole_number(step: object) -> None:
    with pytest.raises(ReviewError):
        apply(empty(), {"op": "add", "note": {"slide": "pipeline", "kind": "slide", "comment": "x", "step": step}}, "now")
