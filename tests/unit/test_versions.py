"""Versions of the deck: version 1 is the whole deck, every later version is the whole deck minus its cuts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from director.versions import VersionError, apply, empty, kept, load, save, validate

IDS = ["cover", "why", "map", "chain", "end"]


def with_v2(*cut: str) -> dict:
    doc, _ = apply(empty(), {"op": "new", "from": 1}, IDS)
    for slide in cut:
        doc, _ = apply(doc, {"op": "cut", "version": 2, "slide": slide, "cut": True}, IDS)
    return doc


def test_version_one_is_the_whole_deck_and_there_is_nothing_else_at_first() -> None:
    assert empty() == {"versions": []}
    assert kept(IDS, empty(), 1) == IDS


def test_a_new_version_keeps_every_slide_and_takes_the_next_number() -> None:
    doc, number = apply(empty(), {"op": "new", "from": 1}, IDS)
    assert number == 2
    assert kept(IDS, doc, 2) == IDS
    doc, number = apply(doc, {"op": "new", "from": 1}, IDS)
    assert number == 3


def test_a_cut_slide_leaves_only_that_version() -> None:
    doc = with_v2("why", "chain")
    assert kept(IDS, doc, 2) == ["cover", "map", "end"]
    assert kept(IDS, doc, 1) == IDS


def test_a_cut_slide_can_be_put_back() -> None:
    doc = with_v2("why")
    doc, _ = apply(doc, {"op": "cut", "version": 2, "slide": "why", "cut": False}, IDS)
    assert kept(IDS, doc, 2) == IDS


def test_a_new_version_starts_as_a_copy_of_the_one_it_comes_from() -> None:
    doc = with_v2("why")
    doc, number = apply(doc, {"op": "new", "from": 2}, IDS)
    doc, _ = apply(doc, {"op": "cut", "version": number, "slide": "map", "cut": True}, IDS)
    assert kept(IDS, doc, 3) == ["cover", "chain", "end"]
    assert kept(IDS, doc, 2) == ["cover", "map", "chain", "end"]


def test_version_one_cannot_be_cut_or_deleted() -> None:
    with pytest.raises(VersionError, match="whole deck"):
        apply(empty(), {"op": "cut", "version": 1, "slide": "why", "cut": True}, IDS)
    with pytest.raises(VersionError, match="whole deck"):
        apply(empty(), {"op": "delete", "version": 1}, IDS)


def test_a_version_keeps_at_least_one_slide() -> None:
    doc = with_v2("cover", "why", "map", "chain")
    with pytest.raises(VersionError, match="at least one"):
        apply(doc, {"op": "cut", "version": 2, "slide": "end", "cut": True}, IDS)


def test_unknown_slides_versions_and_ops_are_refused() -> None:
    doc = with_v2()
    with pytest.raises(VersionError, match="no slide"):
        apply(doc, {"op": "cut", "version": 2, "slide": "nope", "cut": True}, IDS)
    with pytest.raises(VersionError, match="no version 7"):
        apply(doc, {"op": "cut", "version": 7, "slide": "why", "cut": True}, IDS)
    with pytest.raises(VersionError, match="no version 7"):
        kept(IDS, doc, 7)
    with pytest.raises(VersionError):
        apply(doc, {"op": "rename", "version": 2}, IDS)
    with pytest.raises(VersionError):
        apply(doc, {"op": "cut", "version": 2, "slide": "why", "cut": "yes"}, IDS)


def test_a_deleted_version_is_gone_and_its_number_is_not_given_out_again_while_a_higher_one_exists() -> None:
    doc = with_v2()
    doc, _ = apply(doc, {"op": "new", "from": 1}, IDS)
    doc, _ = apply(doc, {"op": "delete", "version": 2}, IDS)
    assert [v["number"] for v in doc["versions"]] == [3]
    doc, number = apply(doc, {"op": "new", "from": 1}, IDS)
    assert number == 4


def test_a_slide_that_left_the_deck_is_ignored_where_it_was_cut() -> None:
    doc = with_v2("why")
    assert kept(["cover", "map", "chain", "end"], doc, 2) == ["cover", "map", "chain", "end"]


def test_the_document_passed_in_is_not_changed() -> None:
    doc = with_v2()
    before = json.dumps(doc)
    apply(doc, {"op": "cut", "version": 2, "slide": "why", "cut": True}, IDS)
    assert json.dumps(doc) == before


def test_the_file_round_trips_and_a_missing_file_is_empty(tmp_path: Path) -> None:
    path = tmp_path / "versions.json"
    assert load(path) == empty()
    doc = with_v2("map")
    save(path, doc)
    assert load(path) == doc
    assert path.read_text(encoding="utf-8").endswith("\n")


def test_a_broken_file_names_itself(tmp_path: Path) -> None:
    path = tmp_path / "versions.json"
    path.write_text('{"versions": [{"number": 1, "cut": []}]}', encoding="utf-8")
    with pytest.raises(VersionError, match="versions.json"):
        load(path)


@pytest.mark.parametrize(
    "doc",
    [
        [],
        {"versions": [{"number": 2}]},
        {"versions": [{"number": 2, "cut": [3]}]},
        {"versions": [{"number": 2, "cut": []}, {"number": 2, "cut": []}]},
        {"versions": [{"number": True, "cut": []}]},
    ],
)
def test_validate_refuses_bad_documents(doc: object) -> None:
    with pytest.raises(VersionError):
        validate(doc)
