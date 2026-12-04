"""Text typed onto the slides on the review page is kept in deck/edits.json (director/edits.py)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from director import edits
from director.edits import EditError, apply, empty, load, save

H1 = "section > div > h1"
NOW = "2026-12-04T08:00:00Z"


def put(doc: dict, path: str = H1, before: str = "Old Title", html: str = "New Title", slide: str = "wrap") -> tuple[dict, dict | None]:
    return apply(doc, {"op": "set", "slide": slide, "path": path, "before": before, "html": html}, NOW)


def test_an_edit_is_kept_with_what_the_element_read_before() -> None:
    doc, edit = put(empty())
    assert edit == {"id": "e1", "slide": "wrap", "path": H1, "before": "Old Title", "html": "New Title", "changed": NOW}
    assert doc["edits"] == [edit]


def test_editing_an_element_again_keeps_its_first_before() -> None:
    doc, _ = put(empty())
    doc, edit = put(doc, before="New Title", html="Newer Title")
    assert len(doc["edits"]) == 1
    assert edit is not None and edit["id"] == "e1" and edit["before"] == "Old Title" and edit["html"] == "Newer Title"


def test_typing_the_old_text_back_removes_the_edit() -> None:
    doc, _ = put(empty())
    doc, edit = put(doc, before="New Title", html="Old Title")
    assert edit is None and doc["edits"] == []


def test_an_edit_that_changes_nothing_is_not_kept() -> None:
    doc, edit = put(empty(), html="Old Title")
    assert edit is None and doc["edits"] == []


def test_an_edit_of_an_element_replaces_the_edits_inside_it() -> None:
    doc, _ = put(empty(), path="section > div > p > b", before="42", html="43")
    doc, _ = put(doc, path="section > div > p", before="<b>42</b> bugs", html="<b>43</b> real bugs")
    assert [edit["path"] for edit in doc["edits"]] == ["section > div > p"]


def test_an_element_inside_an_edited_one_cannot_get_its_own_edit() -> None:
    doc, _ = put(empty(), path="section > div > p", before="<b>42</b> bugs", html="<b>43</b> bugs")
    with pytest.raises(EditError):
        put(doc, path="section > div > p > b", before="43", html="44")


def test_the_same_path_on_another_slide_is_another_edit() -> None:
    doc, _ = put(empty())
    doc, edit = put(doc, slide="cover")
    assert edit is not None and edit["id"] == "e2" and len(doc["edits"]) == 2


def test_delete_puts_one_element_back_and_clear_a_whole_slide() -> None:
    doc, _ = put(empty())
    doc, _ = put(doc, path="section > p", before="a", html="b")
    doc, _ = put(doc, slide="cover")
    doc, _ = apply(doc, {"op": "delete", "id": "e1"}, NOW)
    assert [edit["id"] for edit in doc["edits"]] == ["e2", "e3"]
    doc, _ = apply(doc, {"op": "clear", "slide": "wrap"}, NOW)
    assert [edit["slide"] for edit in doc["edits"]] == ["cover"]
    with pytest.raises(EditError):
        apply(doc, {"op": "delete", "id": "e9"}, NOW)


@pytest.mark.parametrize("html", [
    "<script>alert(1)</script>", '<img src=x onerror="alert(1)">', "<style>p{}</style>", '<a href="javascript:alert(1)">x</a>',
    '<iframe src="https://example.com"></iframe>', "x" * (edits.MAX_HTML + 1),
])
def test_markup_that_could_run_or_is_too_long_is_refused(html: str) -> None:
    with pytest.raises(EditError):
        put(empty(), html=html)


@pytest.mark.parametrize("path", ["", "div > h1", "section", "section > h1; drop", "section > div:nth-of-type(0)", "section > #id"])
def test_a_path_must_lead_from_the_section_to_an_element(path: str) -> None:
    with pytest.raises(EditError):
        put(empty(), path=path)


def test_inline_markup_that_was_on_the_slide_is_kept() -> None:
    _, edit = put(empty(), before="<b>42</b> bugs", html='<b>43</b> bugs<br><span class="chip">new</span>')
    assert edit is not None and edit["html"] == '<b>43</b> bugs<br><span class="chip">new</span>'


@pytest.mark.parametrize("op", [None, {}, {"op": "set"}, {"op": "set", "slide": "a", "path": H1, "before": "a", "html": "b", "extra": 1},
                                {"op": "rename"}, {"op": "delete"}, {"op": "clear", "slide": "a", "x": 1}])
def test_operations_that_are_not_whole_are_refused(op: object) -> None:
    with pytest.raises(EditError):
        apply(empty(), op, NOW)


def test_apply_never_changes_the_document_it_was_given() -> None:
    doc, _ = put(empty())
    kept = json.dumps(doc)
    put(doc, before="New Title", html="Newest")
    apply(doc, {"op": "clear", "slide": "wrap"}, NOW)
    assert json.dumps(doc) == kept


def test_the_file_round_trips_and_a_missing_file_is_no_edits(tmp_path: Path) -> None:
    path = tmp_path / "deck" / "edits.json"
    assert load(path) == empty()
    doc, _ = put(empty(), html="Größer &amp; besser")
    save(path, doc)
    assert load(path) == doc
    assert "Größer" in path.read_text(encoding="utf-8")
    assert not list(path.parent.glob(".edits-*"))


def test_a_broken_file_is_reported_not_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "edits.json"
    path.write_text('{"edits": [{"id": "e1"}]}', encoding="utf-8")
    with pytest.raises(EditError) as error:
        load(path)
    assert "not a valid edits file" in str(error.value)
    path.write_text("not json", encoding="utf-8")
    with pytest.raises(EditError):
        load(path)
