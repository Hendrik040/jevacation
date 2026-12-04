"""Tests for the deck loader, `director.deck`.

Most tests copy the small fixture deck (tests/fixtures/deck_small, the same five slides as
`tests.helpers.make_deck`) into a temporary folder, break exactly one thing in it and check that
the loader reports exactly that, naming the file and the id involved. The fixture deck
tests/fixtures/deck_broken holds many mistakes at once, for the collected-errors behaviour.
The last tests load the real deck of the talk.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any, Callable

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from director.deck import BLOCK_KINDS, MAX_OPTIONS, DeckError, deck_page, load_deck, without_notes
from director.rules import COMPOSED
from director.types import Block, Deck, Headline, Layout, TalkingPoint
from tests.helpers import SLIDE_IDS, make_deck

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests" / "fixtures"
SMALL = FIXTURES / "deck_small"
BROKEN = FIXTURES / "deck_broken"
REAL = REPO / "deck"

DOT = "/_blob/0123456789abcdef0123456789abcdef"
RAMP = "/_blob/fedcba9876543210fedcba9876543210"

Change = Callable[[Any], Any]
"""A change to the parsed content of one JSON file. It edits the value in place, or returns a new one."""


# ----------------------------------------------------------------------------- helpers


@pytest.fixture
def deck_dir(tmp_path: Path) -> Path:
    """A copy of the small, valid fixture deck that a test may break."""
    target = tmp_path / "deck"
    shutil.copytree(SMALL, target)
    return target


def edit(root: Path, name: str, change: Change) -> None:
    """Apply `change` to the JSON file `name` under `root` and save it."""
    file = root / name
    data = json.loads(file.read_text(encoding="utf-8"))
    result = change(data)
    file.write_text(json.dumps(data if result is None else result, ensure_ascii=False), encoding="utf-8")


def problems_of(call: Callable[[Path], Any], root: Path) -> tuple[str, ...]:
    """The problem lines of the `DeckError` that `call(root)` raises. Fails the test when it does not raise."""
    with pytest.raises(DeckError) as caught:
        call(root)
    error = caught.value
    assert str(error) == "\n".join(error.problems)
    assert error.problems, "a DeckError must say what is wrong"
    for line in error.problems:
        assert line.strip() and "\n" not in line and "\r" not in line
        assert "\N{EM DASH}" not in line
    return error.problems


def the_problem(call: Callable[[Path], Any], root: Path, *words: str) -> str:
    """Assert that `call(root)` reports exactly one problem and that it holds every one of `words`."""
    problems = problems_of(call, root)
    assert len(problems) == 1, problems
    for word in words:
        assert word in problems[0], f"{word!r} is not in: {problems[0]}"
    return problems[0]


def slide_entry(data: dict[str, Any], slide_id: str) -> dict[str, Any]:
    """The entry of one slide in a parsed slides.json."""
    return next(entry for entry in data["slides"] if entry["id"] == slide_id)


# ---------------------------------------------------------------------- the happy path


def test_small_deck_loads_as_the_helper_deck() -> None:
    """The fixture deck on disk and the deck the other tests build by hand are the same deck."""
    assert load_deck(SMALL) == make_deck()


def test_small_deck_in_detail() -> None:
    deck = load_deck(str(SMALL))
    assert isinstance(deck, Deck)
    assert tuple(slide.id for slide in deck.slides) == SLIDE_IDS
    assert [slide.index for slide in deck.slides] == [0, 1, 2, 3, 4]
    assert deck.slide("price").title == "What It Costs"
    assert deck.slide("price").section == "Basics"
    assert deck.slide("price").topic == "what a call to the model costs"
    assert deck.slide("price").points == (
        TalkingPoint("price.per_million", "The price is quoted per million input tokens.", True),
        TalkingPoint("price.output_free", "Output tokens are free.", True),
        TalkingPoint("price.compare", "A language model call costs far more.", False),
    )
    # "listen" defaults to true, "points" to none, "must" to true.
    assert deck.slide("intro").listen is False
    assert deck.slide("limits").listen is True
    assert deck.slide("limits").points == ()
    assert deck.slide("end").points[0].must is True
    # "detail", "source" and "flag" default to "".
    assert deck.block("b-maths") == Block(
        "b-maths", "caveat", "whether the model can do arithmetic", "Maths", "Keep arithmetic in code.", "", "Docs", ""
    )
    assert deck.headlines[0] == Headline(
        "h-numbers", "The Numbers", "the question asks for figures such as price, speed or limits"
    )
    assert deck.layouts == (
        Layout("numbers", "the answer is two or three figures", ("stat",), 2, 3),
        Layout("rows", "the answer is a short list of facts, steps or warnings", (), 2, 4),
    )
    assert deck.vocabulary == ("Jev", "Noul")
    assert deck.fixes == {"jeff": "Jev"}


def test_root_can_be_text_or_a_path(deck_dir: Path) -> None:
    assert load_deck(str(deck_dir)) == load_deck(deck_dir)
    assert deck_page(str(deck_dir)) == deck_page(deck_dir)


def test_default_root_is_the_folder_called_deck(deck_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(deck_dir.parent)
    assert load_deck() == make_deck()
    assert [slide["id"] for slide in deck_page()["slides"]] == list(SLIDE_IDS)


def test_deck_without_blocks_file_has_no_blocks(deck_dir: Path) -> None:
    (deck_dir / "blocks.json").unlink()
    deck = load_deck(deck_dir)
    assert (deck.blocks, deck.headlines, deck.layouts) == ((), (), ())
    assert len(deck.slides) == 5


def test_empty_block_library_is_allowed(deck_dir: Path) -> None:
    edit(deck_dir, "blocks.json", lambda data: {})
    deck = load_deck(deck_dir)
    assert (deck.blocks, deck.headlines, deck.layouts) == ((), (), ())


def test_vocabulary_and_fixes_may_be_left_out(deck_dir: Path) -> None:
    def change(data: dict[str, Any]) -> None:
        del data["vocabulary"]
        del data["fixes"]

    edit(deck_dir, "talk.json", change)
    deck = load_deck(deck_dir)
    assert deck.vocabulary == ()
    assert deck.fixes == {}


def test_script_order_is_the_order_of_slides_json_not_of_talk_json(deck_dir: Path) -> None:
    edit(deck_dir, "talk.json", lambda data: data.update(slides=dict(reversed(data["slides"].items()))))
    assert tuple(slide.id for slide in load_deck(deck_dir).slides) == SLIDE_IDS


def test_unicode_survives_loading(deck_dir: Path) -> None:
    def talk(data: dict[str, Any]) -> None:
        data["vocabulary"].append("Zürich \N{SNOWMAN}")
        data["fixes"]["zurich straße"] = "Zürich Straße"
        data["slides"]["limits"]["topic"] = "die Grenzen \N{GRINNING FACE}"

    edit(deck_dir, "talk.json", talk)
    edit(deck_dir, "slides.json", lambda data: slide_entry(data, "limits").update(title="Où ça casse"))
    deck = load_deck(deck_dir)
    assert deck.vocabulary[-1] == "Zürich \N{SNOWMAN}"
    assert deck.fixes["zurich straße"] == "Zürich Straße"
    assert deck.slide("limits").topic == "die Grenzen \N{GRINNING FACE}"
    assert deck.slide("limits").title == "Où ça casse"


def test_very_long_text_is_kept_whole(deck_dir: Path) -> None:
    long_text = "word " * 20_000
    edit(deck_dir, "talk.json", lambda data: data["slides"]["end"]["points"][0].update(text=long_text))
    assert load_deck(deck_dir).slide("end").points[0].text == long_text


def test_loading_twice_gives_the_same_deck(deck_dir: Path) -> None:
    assert load_deck(deck_dir) == load_deck(deck_dir)
    assert deck_page(deck_dir) == deck_page(deck_dir)


def test_deck_error_is_a_value_error() -> None:
    error = DeckError(["first", "second"])
    assert isinstance(error, ValueError)
    assert str(error) == "first\nsecond"
    assert error.problems == ("first", "second")
    assert DeckError("one\ntwo").problems == ("one", "two")


# ------------------------------------------------------------------- one rule at a time


def _slide(position: int, **values: Any) -> Change:
    """A change that sets keys of one slide in slides.json."""
    return lambda data: data["slides"][position].update(values)


def _without(holder: Any, key: Any) -> None:
    """Remove one key. It returns nothing, because `edit` takes a returned value for the new content of the file."""
    del holder[key]


def _drop_slide_key(position: int, key: str) -> Change:
    return lambda data: _without(data["slides"][position], key)


def _talk_slide(slide_id: str, **values: Any) -> Change:
    """A change that sets keys of one slide's entry in talk.json."""
    return lambda data: data["slides"][slide_id].update(values)


def _point(slide_id: str, position: int, **values: Any) -> Change:
    """A change that sets keys of one talking point in talk.json."""
    return lambda data: data["slides"][slide_id]["points"][position].update(values)


def _top(**values: Any) -> Change:
    """A change that sets keys at the top level of a file."""
    return lambda data: data.update(values)


def _item(key: str, position: int, **values: Any) -> Change:
    """A change that sets keys of one block, headline or layout in blocks.json."""
    return lambda data: data[key][position].update(values)


def _drop_item_key(key: str, position: int, name: str) -> Change:
    return lambda data: _without(data[key][position], name)


def _rename_talk_slide(old: str, new: str) -> Change:
    return lambda data: data["slides"].update({new: data["slides"].pop(old)})


SLIDES_RULES = [
    pytest.param(_top(slides=[]), ("no slides", "at least one"), id="no-slides"),
    pytest.param(lambda data: _without(data, "slides"), ('no "slides"',), id="slides-key-missing"),
    pytest.param(_top(slides={"intro": {}}), ('"slides" must be a list',), id="slides-not-a-list"),
    pytest.param(lambda data: ["intro"], ("must hold one object", "a list"), id="top-level-not-an-object"),
    pytest.param(
        lambda data: data["slides"].__setitem__(1, "price"),
        ("slide 2", "must be an object"),
        id="slide-text",
    ),
    pytest.param(_slide(2, id="price"), ("slide 3", '"price"', "slide 2 already uses"), id="duplicate-id"),
    pytest.param(_slide(1, id="Price"), ("slide 2", '"Price"', "lower case"), id="id-upper-case"),
    pytest.param(
        _slide(1, id="-price"),
        ("slide 2", '"-price"', "starts with a letter or a digit"),
        id="id-dash-first",
    ),
    pytest.param(_slide(1, id="pri ce"), ("slide 2", '"pri ce"', "not allowed"), id="id-with-space"),
    pytest.param(_slide(1, id="pri_ce"), ("slide 2", '"pri_ce"', "not allowed"), id="id-with-underscore"),
    pytest.param(_slide(1, id="price.one"), ("slide 2", '"price.one"', "not allowed"), id="id-with-dot"),
    pytest.param(_slide(1, id="price\n"), ("slide 2", '"price\\n"', "not allowed"), id="id-ends-in-line-break"),
    pytest.param(_slide(1, id="prix-é"), ("slide 2", '"prix-é"', "not allowed"), id="id-with-accent"),
    pytest.param(_slide(1, id=""), ("slide 2", "not allowed"), id="id-empty"),
    pytest.param(_slide(1, id=7), ("slide 2", '"id" must be text', "the number 7"), id="id-number"),
    pytest.param(_drop_slide_key(1, "id"), ("slide 2", 'no "id"'), id="id-missing"),
    pytest.param(_slide(1, id=COMPOSED), ("slide 2", '"composed"', "another id"), id="id-composed"),
    pytest.param(_slide(1, title=""), ("slide 2", '"price"', 'empty "title"'), id="title-empty"),
    pytest.param(_slide(1, title=None), ("slide 2", '"title" must be text', "null"), id="title-null"),
    pytest.param(_drop_slide_key(1, "title"), ("slide 2", 'no "title"'), id="title-missing"),
    pytest.param(_slide(1, section=3), ("slide 2", '"section" must be text'), id="section-number"),
    pytest.param(_drop_slide_key(1, "section"), ("slide 2", 'no "section"'), id="section-missing"),
    pytest.param(_slide(1, index=3), ("slide 2", '"index"', "must be 1"), id="index-out-of-step"),
    pytest.param(_slide(1, index=True), ("slide 2", '"index"', "true"), id="index-true"),
]


@pytest.mark.parametrize(("change", "words"), SLIDES_RULES)
def test_slides_json_rule(deck_dir: Path, change: Change, words: tuple[str, ...]) -> None:
    """Each broken slides.json gives exactly one problem, and both entry points report it."""
    edit(deck_dir, "slides.json", change)
    line = the_problem(load_deck, deck_dir, str(deck_dir / "slides.json"), *words)
    # The stage page reads the same outline, so it must refuse the same file for the same reason.
    assert problems_of(deck_page, deck_dir) == (line,)


@pytest.mark.parametrize("slide_id", ["a", "0", "9-lives", "ex-guardrails", "a--b", "x" * 300])
def test_slide_ids_that_are_allowed(deck_dir: Path, slide_id: str) -> None:
    edit(deck_dir, "slides.json", _slide(3, id=slide_id))
    edit(deck_dir, "talk.json", _rename_talk_slide("limits", slide_id))
    assert load_deck(deck_dir).slides[3].id == slide_id


def test_section_may_be_empty_and_index_may_be_left_out(deck_dir: Path) -> None:
    def change(data: dict[str, Any]) -> None:
        data["slides"][1]["section"] = ""
        for entry in data["slides"]:
            del entry["index"]

    edit(deck_dir, "slides.json", change)
    deck = load_deck(deck_dir)
    assert deck.slide("price").section == ""
    assert [slide.index for slide in deck.slides] == [0, 1, 2, 3, 4]


TALK_RULES = [
    pytest.param(lambda data: ["x"], ("must hold one object", "a list"), id="top-level-not-an-object"),
    pytest.param(_top(vocab=["Jev"]), ('unknown key "vocab"', '"vocabulary"'), id="unknown-top-key"),
    pytest.param(lambda data: _without(data, "slides"), ('no "slides"',), id="slides-missing"),
    pytest.param(_top(slides=[]), ('"slides" must be an object',), id="slides-a-list"),
    pytest.param(lambda data: _without(data["slides"], "types"), ("no entry", '"types"'), id="slide-missing"),
    pytest.param(
        lambda data: data["slides"].update(extra={"topic": "something else"}),
        ('"extra"', "slides.json", "no slide with that id"),
        id="slide-unknown",
    ),
    pytest.param(_talk_slide("types", topic=""), ('slide "types"', 'empty "topic"'), id="topic-empty"),
    pytest.param(_talk_slide("types", topic="  \t "), ('slide "types"', 'empty "topic"'), id="topic-only-spaces"),
    pytest.param(_talk_slide("types", topic=12), ('slide "types"', '"topic" must be text', "12"), id="topic-number"),
    pytest.param(lambda data: _without(data["slides"]["types"], "topic"), ('"types"', 'no "topic"'), id="topic-gone"),
    pytest.param(
        lambda data: data["slides"].update(types="the types"),
        ('"types"', "must be an object"),
        id="entry-text",
    ),
    pytest.param(_talk_slide("types", listen="yes"), ('"types"', '"listen" must be true or false'), id="listen-text"),
    pytest.param(_talk_slide("types", listen=1), ('"types"', '"listen" must be true or false'), id="listen-one"),
    pytest.param(_talk_slide("types", listen=None), ('"types"', '"listen" must be true or false'), id="listen-null"),
    pytest.param(_talk_slide("types", note="hm"), ('"types"', 'unknown key "note"'), id="unknown-slide-key"),
    pytest.param(_talk_slide("types", topik="x"), ('unknown key "topik"', 'Did you mean "topic"?'), id="misspelt-key"),
    pytest.param(_talk_slide("types", points={}), ('"types"', '"points" must be a list'), id="points-object"),
    pytest.param(_talk_slide("types", points=["x"]), ('"types"', "point 1", "must be an object"), id="point-text"),
    pytest.param(
        _point("price", 1, id="price.per_million"),
        ("point 2", "price.per_million", "already"),
        id="point-twice",
    ),
    pytest.param(
        _point("end", 0, id="types.three"),
        ('slide "end", point 1', '"types.three"', 'point 1 of slide "types" already uses'),
        id="point-twice-across-slides",
    ),
    pytest.param(_point("price", 0, id="types.cost"), ('"types.cost"', 'Write "price.cost"'), id="point-other-slide"),
    pytest.param(_point("price", 0, id="per_million"), ('"per_million"', "not allowed"), id="point-without-slide"),
    pytest.param(_point("price", 0, id="price."), ('"price."', "not allowed"), id="point-short-name-empty"),
    pytest.param(_point("price", 0, id="price.Cost"), ('"price.Cost"', "not allowed"), id="point-upper-case"),
    pytest.param(_point("price", 0, id="price._cost"), ('"price._cost"', "not allowed"), id="point-underscore-first"),
    pytest.param(_point("price", 0, id="price.a.b"), ('"price.a.b"', "not allowed"), id="point-two-dots"),
    pytest.param(_point("price", 0, id="price.cost\n"), ('"price.cost\\n"', "not allowed"), id="point-line-break"),
    pytest.param(_point("price", 0, id=3), ("point 1", '"id" must be text'), id="point-id-number"),
    pytest.param(lambda data: _without(data["slides"]["price"]["points"][0], "id"), ('no "id"',), id="point-id-gone"),
    pytest.param(_point("price", 0, text=""), ('slide "price", point 1', 'empty "text"'), id="point-text-empty"),
    pytest.param(_point("price", 0, text="\n"), ('slide "price", point 1', 'empty "text"'), id="point-text-blank"),
    pytest.param(_point("price", 0, text=["a"]), ("point 1", '"text" must be text', "a list"), id="point-text-list"),
    pytest.param(
        lambda data: _without(data["slides"]["price"]["points"][0], "text"), ("point 1", 'no "text"'), id="text-gone"
    ),
    pytest.param(_point("price", 0, must="true"), ("point 1", '"must" must be true or false'), id="must-text"),
    pytest.param(_point("price", 0, must=0), ("point 1", '"must" must be true or false'), id="must-zero"),
    pytest.param(_point("price", 0, weight=2), ("point 1", 'unknown key "weight"'), id="unknown-point-key"),
    pytest.param(_top(vocabulary="Jev"), ('"vocabulary" must be a list',), id="vocabulary-text"),
    pytest.param(_top(vocabulary=["Jev", ""]), ('"vocabulary" item 2', "empty"), id="vocabulary-empty-word"),
    pytest.param(_top(vocabulary=["Jev", " "]), ('"vocabulary" item 2', "empty"), id="vocabulary-blank-word"),
    pytest.param(_top(vocabulary=["Jev", 5]), ('"vocabulary" item 2', "the number 5"), id="vocabulary-number"),
    pytest.param(_top(vocabulary=["Jev", "Noul", "Jev"]), ("item 3", '"Jev"', "repeats item 1"), id="vocabulary-twice"),
    pytest.param(_top(vocabulary=["Jev", "JEV"]), ("item 2", '"JEV"', "repeats item 1"), id="vocabulary-other-case"),
    pytest.param(_top(vocabulary=["Straße", "STRASSE"]), ("item 2", "repeats item 1"), id="vocabulary-casefold"),
    pytest.param(_top(fixes=[["jeff", "Jev"]]), ('"fixes" must be an object',), id="fixes-list"),
    pytest.param(_top(fixes={"": "Jev"}), ('"fixes"', "empty key"), id="fix-key-empty"),
    pytest.param(_top(fixes={"Jeff": "Jev"}), ('"Jeff"', 'must be written "jeff"'), id="fix-key-upper-case"),
    pytest.param(_top(fixes={"type  safe": "TypeSafe"}), ('"type  safe"', '"type safe"'), id="fix-key-two-spaces"),
    pytest.param(_top(fixes={" jeff": "Jev"}), ('" jeff"', 'must be written "jeff"'), id="fix-key-leading-space"),
    pytest.param(_top(fixes={"jeff ": "Jev"}), ('"jeff "', 'must be written "jeff"'), id="fix-key-trailing-space"),
    pytest.param(_top(fixes={"type\tsafe": "TypeSafe"}), ('"type\\tsafe"', '"type safe"'), id="fix-key-tab"),
    pytest.param(_top(fixes={"jeff": ""}), ('fix for "jeff"', "empty"), id="fix-value-empty"),
    pytest.param(_top(fixes={"jeff": "  "}), ('fix for "jeff"', "empty"), id="fix-value-blank"),
    pytest.param(_top(fixes={"jeff": None}), ('fix for "jeff"', "null"), id="fix-value-null"),
    pytest.param(_top(fixes={"jeff": ["Jev"]}), ('fix for "jeff"', "a list"), id="fix-value-list"),
]


@pytest.mark.parametrize(("change", "words"), TALK_RULES)
def test_talk_json_rule(deck_dir: Path, change: Change, words: tuple[str, ...]) -> None:
    """Each broken talk.json gives exactly one problem that names talk.json and what is wrong."""
    edit(deck_dir, "talk.json", change)
    the_problem(load_deck, deck_dir, str(deck_dir / "talk.json"), *words)
    # The stage page does not read talk.json, so it is not held up by it.
    assert len(deck_page(deck_dir)["slides"]) == 5


def test_point_id_must_start_with_its_own_slide_id_and_a_dot(deck_dir: Path) -> None:
    """A slide whose id begins like another slide's id does not lend it its points."""
    edit(deck_dir, "slides.json", _slide(3, id="price-list"))
    edit(deck_dir, "talk.json", _rename_talk_slide("limits", "price-list"))
    edit(deck_dir, "talk.json", _talk_slide("price-list", points=[{"id": "price-list.first", "text": "One."}]))
    assert load_deck(deck_dir).slide("price-list").points[0].id == "price-list.first"

    edit(deck_dir, "talk.json", _point("price", 0, id="price-list.cost"))
    the_problem(load_deck, deck_dir, '"price-list.cost"', 'Write "price.cost"')


@pytest.mark.parametrize("point_id", ["price.a", "price.0", "price.per_million", "price.a-b_c", "price." + "x" * 200])
def test_point_ids_that_are_allowed(deck_dir: Path, point_id: str) -> None:
    edit(deck_dir, "talk.json", _point("price", 0, id=point_id))
    assert load_deck(deck_dir).slide("price").points[0].id == point_id


def test_fix_keys_that_are_allowed(deck_dir: Path) -> None:
    fixes = {"jeff": "Jev", "type safe": "TypeSafe", "no l": "Noul", "straße 7": "Straße 7", "jev's": "Jev's"}
    edit(deck_dir, "talk.json", _top(fixes=fixes))
    assert load_deck(deck_dir).fixes == fixes


def test_vocabulary_keeps_its_order_and_its_spelling(deck_dir: Path) -> None:
    words = ["TypeSafe", "Jev", "Noul", "System One", "jevacation"]
    edit(deck_dir, "talk.json", _top(vocabulary=words))
    assert load_deck(deck_dir).vocabulary == tuple(words)


BLOCKS_RULES = [
    pytest.param(lambda data: [], ("must hold one object", "a list"), id="top-level-not-an-object"),
    pytest.param(_top(block=[]), ('unknown key "block"', 'Did you mean "blocks"?'), id="unknown-top-key"),
    pytest.param(_top(blocks={}), ('"blocks" must be a list',), id="blocks-object"),
    pytest.param(_top(headlines="x"), ('"headlines" must be a list',), id="headlines-text"),
    pytest.param(_top(layouts=None), ('"layouts" must be a list',), id="layouts-null"),
    pytest.param(lambda data: data["blocks"].__setitem__(0, "b"), ("block 1", "must be an object"), id="block-text"),
    pytest.param(_item("blocks", 1, id="b-price"), ("block 2", '"b-price"', "block 1 already uses"), id="block-twice"),
    pytest.param(_item("blocks", 1, id="B-speed"), ("block 2", '"B-speed"', "not allowed"), id="block-id-upper-case"),
    pytest.param(_item("blocks", 1, id="b_speed"), ("block 2", '"b_speed"', "not allowed"), id="block-id-underscore"),
    pytest.param(_item("blocks", 1, id="b-speed\n"), ("block 2", '"b-speed\\n"', "not allowed"), id="block-id-newline"),
    pytest.param(_item("blocks", 1, id=""), ("block 2", "not allowed"), id="block-id-empty"),
    pytest.param(_item("blocks", 1, id=2), ("block 2", '"id" must be text'), id="block-id-number"),
    pytest.param(_drop_item_key("blocks", 1, "id"), ("block 2", 'no "id"'), id="block-id-missing"),
    pytest.param(
        _item("blocks", 1, kind="number"),
        ('"b-speed"', '"kind"', '"number"', "stat, fact"),
        id="kind-unknown",
    ),
    pytest.param(_item("blocks", 1, kind="Stat"), ('"b-speed"', '"kind"', '"Stat"'), id="kind-upper-case"),
    pytest.param(_item("blocks", 1, kind=["stat"]), ('"b-speed"', '"kind"', "a list"), id="kind-list"),
    pytest.param(_drop_item_key("blocks", 1, "kind"), ('"b-speed"', 'no "kind"'), id="kind-missing"),
    pytest.param(_item("blocks", 1, topic=""), ('"b-speed"', 'empty "topic"'), id="block-topic-empty"),
    pytest.param(_drop_item_key("blocks", 1, "topic"), ('"b-speed"', 'no "topic"'), id="block-topic-missing"),
    pytest.param(_item("blocks", 1, label=" "), ('"b-speed"', 'empty "label"'), id="block-label-blank"),
    pytest.param(_drop_item_key("blocks", 1, "label"), ('"b-speed"', 'no "label"'), id="block-label-missing"),
    pytest.param(_item("blocks", 1, text=""), ('"b-speed"', 'empty "text"'), id="block-text-empty"),
    pytest.param(_item("blocks", 1, text=100), ('"b-speed"', '"text" must be text', "100"), id="block-text-number"),
    pytest.param(_item("blocks", 1, detail=None), ('"b-speed"', '"detail" must be text', "null"), id="detail-null"),
    pytest.param(_item("blocks", 1, source=["Docs"]), ('"b-speed"', '"source" must be text'), id="source-list"),
    pytest.param(_item("blocks", 1, flag=True), ('"b-speed"', '"flag" must be text', "true"), id="flag-true"),
    pytest.param(_item("blocks", 1, colour="red"), ('"b-speed"', 'unknown key "colour"'), id="unknown-block-key"),
    pytest.param(lambda data: data["headlines"].__setitem__(1, 4), ("headline 2", "must be an object"), id="headline"),
    pytest.param(lambda data: data["layouts"].__setitem__(1, []), ("layout 2", "must be an object"), id="layout-list"),
    pytest.param(_item("headlines", 1, id="h-numbers"), ("headline 2", "headline 1 already uses"), id="headline-twice"),
    pytest.param(_item("headlines", 1, id=""), ("headline 2", 'empty "id"'), id="headline-id-empty"),
    pytest.param(_drop_item_key("headlines", 1, "id"), ("headline 2", 'no "id"'), id="headline-id-missing"),
    pytest.param(_item("headlines", 1, text=""), ('"h-careful"', 'empty "text"'), id="headline-text-empty"),
    pytest.param(_item("headlines", 1, when=""), ('"h-careful"', 'empty "when"'), id="headline-when-empty"),
    pytest.param(_drop_item_key("headlines", 1, "when"), ('"h-careful"', 'no "when"'), id="headline-when-missing"),
    pytest.param(_item("headlines", 1, kind="x"), ('"h-careful"', 'unknown key "kind"'), id="unknown-headline-key"),
    pytest.param(_item("layouts", 1, id="numbers"), ("layout 2", "layout 1 already uses"), id="layout-twice"),
    pytest.param(_item("layouts", 1, id=None), ("layout 2", '"id" must be text'), id="layout-id-null"),
    pytest.param(_item("layouts", 1, when=""), ('"rows"', 'empty "when"'), id="layout-when-empty"),
    pytest.param(
        _item("layouts", 1, kinds=["stat", "quote"]),
        ('"rows"', '"kinds"', '"quote"'),
        id="layout-kind-unknown",
    ),
    pytest.param(_item("layouts", 1, kinds=[1]), ('"rows"', '"kinds"', "the number 1"), id="layout-kind-number"),
    pytest.param(_item("layouts", 1, kinds="stat"), ('"rows"', '"kinds" must be a list'), id="layout-kinds-text"),
    pytest.param(_drop_item_key("layouts", 1, "kinds"), ('"rows"', 'no "kinds"'), id="layout-kinds-missing"),
    pytest.param(_item("layouts", 1, min_blocks=0), ('"rows"', '"min_blocks" must be 1 or more'), id="min-zero"),
    pytest.param(_item("layouts", 1, min_blocks=-1), ('"rows"', '"min_blocks" must be 1 or more'), id="min-negative"),
    pytest.param(
        _item("layouts", 1, min_blocks=True),
        ('"rows"', '"min_blocks"', "whole number", "true"),
        id="min-true",
    ),
    pytest.param(
        _item("layouts", 1, max_blocks=True),
        ('"rows"', '"max_blocks"', "whole number", "true"),
        id="max-true",
    ),
    pytest.param(_item("layouts", 1, min_blocks=2.0), ('"rows"', '"min_blocks"', "whole number"), id="min-float"),
    pytest.param(_item("layouts", 1, max_blocks=3.5), ('"rows"', '"max_blocks"', "whole number"), id="max-float"),
    pytest.param(_item("layouts", 1, max_blocks="4"), ('"rows"', '"max_blocks"', "whole number"), id="max-text"),
    pytest.param(_item("layouts", 1, min_blocks=None), ('"rows"', '"min_blocks"', "null"), id="min-null"),
    pytest.param(_drop_item_key("layouts", 1, "min_blocks"), ('"rows"', 'no "min_blocks"'), id="min-missing"),
    pytest.param(_drop_item_key("layouts", 1, "max_blocks"), ('"rows"', 'no "max_blocks"'), id="max-missing"),
    pytest.param(
        _item("layouts", 1, min_blocks=5),
        ('"rows"', '"max_blocks" is 4', '"min_blocks", 5'),
        id="max-below-min",
    ),
    pytest.param(_item("layouts", 1, columns=2), ('"rows"', 'unknown key "columns"'), id="unknown-layout-key"),
]


@pytest.mark.parametrize(("change", "words"), BLOCKS_RULES)
def test_blocks_json_rule(deck_dir: Path, change: Change, words: tuple[str, ...]) -> None:
    """Each broken blocks.json gives exactly one problem that names blocks.json and what is wrong."""
    edit(deck_dir, "blocks.json", change)
    the_problem(load_deck, deck_dir, str(deck_dir / "blocks.json"), *words)


@pytest.mark.parametrize("kind", ["stat", "fact", "caveat", "step", "code"])
def test_every_block_kind_is_accepted(deck_dir: Path, kind: str) -> None:
    edit(deck_dir, "blocks.json", _item("blocks", 0, kind=kind))
    edit(deck_dir, "blocks.json", _item("layouts", 0, kinds=[kind]))
    deck = load_deck(deck_dir)
    assert deck.blocks[0].kind == kind
    assert deck.layouts[0].kinds == (kind,)
    assert kind in BLOCK_KINDS


@pytest.mark.parametrize(("least", "most"), [(1, 1), (1, 2), (3, 3), (2, 50)])
def test_layout_counts_at_their_limits(deck_dir: Path, least: int, most: int) -> None:
    edit(deck_dir, "blocks.json", _item("layouts", 0, min_blocks=least, max_blocks=most))
    layout = load_deck(deck_dir).layouts[0]
    assert (layout.min_blocks, layout.max_blocks) == (least, most)
    assert type(layout.min_blocks) is int and type(layout.max_blocks) is int


def test_one_more_headline_than_a_choice_can_offer_is_refused(deck_dir: Path) -> None:
    def headlines(count: int) -> Change:
        return _top(headlines=[{"id": f"h{n}", "text": f"Headline {n}", "when": f"case {n}"} for n in range(count)])

    edit(deck_dir, "blocks.json", headlines(MAX_OPTIONS))
    assert len(load_deck(deck_dir).headlines) == MAX_OPTIONS
    edit(deck_dir, "blocks.json", headlines(MAX_OPTIONS + 1))
    the_problem(load_deck, deck_dir, "blocks.json", f"{MAX_OPTIONS + 1} headlines", "Remove 1")


# ---------------------------------------------------------- files: missing, empty, broken

BROKEN_JSON = '{\n  "slides": [\n    {"id": "a" "title": "x"}\n  ]\n}'
"""A comma is missing on line 3, where column 16 is the quote that opens "title"."""


@pytest.mark.parametrize("name", ["slides.json", "talk.json", "blocks.json"])
def test_broken_json_names_the_file_and_the_position(deck_dir: Path, name: str) -> None:
    (deck_dir / name).write_text(BROKEN_JSON, encoding="utf-8")
    the_problem(load_deck, deck_dir, str(deck_dir / name), "not valid JSON", "Line 3, column 16", "comma")


def test_broken_json_in_the_deck_index_names_the_file_and_the_position(deck_dir: Path) -> None:
    (deck_dir / "project" / "deck.json").write_text('{"title": "T",\n "faces": {,}}', encoding="utf-8")
    the_problem(deck_page, deck_dir, str(deck_dir / "project" / "deck.json"), "not valid JSON", "Line 2, column 12")


@pytest.mark.parametrize(
    ("text", "position", "words"),
    [
        pytest.param('{"slides": {},}', "Line 1, column 14", "comma after the last entry of an object", id="trailing-comma"),
        pytest.param('{"slides": {}, }', "Line 1, column 14", "comma after the last entry of an object", id="trailing-comma-space"),
        pytest.param('{"slides": {},\n}', "Line 1, column 14", "comma after the last entry of an object", id="trailing-comma-line"),
        pytest.param(
            '{\n  "slides": {\n    "a": {"topic": "x"},\n  }\n}',
            "Line 3, column 24",
            "comma after the last entry of an object",
            id="trailing-comma-nested",
        ),
        pytest.param(
            '{"slides": {}, "vocabulary": ["a",]}', "Line 1, column 34", "comma after the last item of a list", id="trailing-comma-list"
        ),
        pytest.param(
            '{"slides": {}, "vocabulary": [\n  "a",\n  "b" ,\n\n]}',
            "Line 3, column 7",
            "comma after the last item of a list",
            id="trailing-comma-list-lines",
        ),
        pytest.param('{,}', "Line 1, column 2", "a key in double quotes is expected", id="only-a-comma"),
        pytest.param('{"slides": {},,}', "Line 1, column 15", "a key in double quotes is expected", id="two-commas"),
        pytest.param('{"slides": {}, "vocabulary": [1,,]}', "Line 1, column 33", "one comma too many", id="two-commas-list"),
        pytest.param('{"slides": {},', "Line 1, column 15", "a key in double quotes is expected", id="comma-then-nothing"),
        pytest.param("{'slides': {}}", "Line 1, column 2", "double quotes", id="single-quotes"),
        pytest.param('{\n// the slides\n"slides": {}}', "Line 2, column 1", "comment", id="comment"),
        pytest.param('{"slides": {}, "fixes": None}', "Line 1, column 25", "lower case", id="python-none"),
        pytest.param('{"slides": {}} extra', "Line 1, column 16", "after the end", id="text-after-the-end"),
        pytest.param('{"slides": {"a": {"topic": "x', "Line 1, column 28", "never closed", id="open-text"),
        pytest.param('{"slides": {}', "Line 1, column 14", "", id="cut-off"),
    ],
)
def test_common_json_mistakes_are_explained(deck_dir: Path, text: str, position: str, words: str) -> None:
    (deck_dir / "talk.json").write_text(text, encoding="utf-8")
    the_problem(load_deck, deck_dir, str(deck_dir / "talk.json"), "not valid JSON", position, words)


def test_nan_is_not_a_number(deck_dir: Path) -> None:
    (deck_dir / "blocks.json").write_text('{"layouts": [{"id": "a", "min_blocks": NaN}]}', encoding="utf-8")
    the_problem(load_deck, deck_dir, str(deck_dir / "blocks.json"), "not valid JSON", "NaN")


@pytest.mark.parametrize("name", ["slides.json", "talk.json", "blocks.json"])
@pytest.mark.parametrize("text", ["", "  \n\t\n"])
def test_empty_file_is_reported_as_empty(deck_dir: Path, name: str, text: str) -> None:
    (deck_dir / name).write_text(text, encoding="utf-8")
    the_problem(load_deck, deck_dir, str(deck_dir / name), "is empty")


def test_missing_slides_json_says_how_it_is_made(deck_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (deck_dir / "slides.json").unlink()
    monkeypatch.chdir(deck_dir.parent)
    for call in (load_deck, deck_page):
        line = the_problem(call, Path("deck"), "slides.json is missing")
        assert "`python3 tools/build_slides.py deck`" in line
        assert line.startswith(str(Path("deck") / "slides.json"))


def test_missing_talk_json_says_how_it_is_made(deck_dir: Path) -> None:
    (deck_dir / "talk.json").unlink()
    line = the_problem(load_deck, deck_dir, str(deck_dir / "talk.json"), "is missing", "written by hand")
    assert '"topic"' in line and '"vocabulary"' in line and '"fixes"' in line


def test_both_files_missing_are_both_reported(deck_dir: Path) -> None:
    (deck_dir / "slides.json").unlink()
    (deck_dir / "talk.json").unlink()
    problems = problems_of(load_deck, deck_dir)
    assert len(problems) == 2
    assert "slides.json is missing" in problems[0]
    assert "talk.json is missing" in problems[1]


def test_missing_folder_is_reported(tmp_path: Path) -> None:
    """The path is shown whole, however long it is, so it can be compared with what was typed."""
    missing = tmp_path / ("a-long-folder-name-" * 6) / "nowhere"
    for call in (load_deck, deck_page):
        the_problem(call, missing, f'"{missing}"', "does not exist")


def test_empty_folder_reports_both_files(tmp_path: Path) -> None:
    problems = problems_of(load_deck, tmp_path)
    assert ["slides.json is missing" in problems[0], "talk.json is missing" in problems[1]] == [True, True]
    assert len(problems) == 2


def test_root_that_is_a_file_is_reported(deck_dir: Path) -> None:
    for call in (load_deck, deck_page):
        the_problem(call, deck_dir / "talk.json", f'"{deck_dir / "talk.json"}" is not a folder')


def test_file_that_is_a_folder_is_reported(deck_dir: Path) -> None:
    (deck_dir / "blocks.json").unlink()
    (deck_dir / "blocks.json").mkdir()
    the_problem(load_deck, deck_dir, str(deck_dir / "blocks.json"), "could not be read")


def test_file_that_is_not_utf8_is_reported(deck_dir: Path) -> None:
    (deck_dir / "talk.json").write_bytes('{"vocabulary": [],\n"fixes": {"zurich": "Zürich"}}'.encode("latin-1"))
    the_problem(load_deck, deck_dir, str(deck_dir / "talk.json"), "UTF-8", "line 2")


def test_byte_order_mark_is_accepted(deck_dir: Path) -> None:
    for name in ("slides.json", "talk.json", "blocks.json"):
        (deck_dir / name).write_bytes(b"\xef\xbb\xbf" + (deck_dir / name).read_bytes())
    assert load_deck(deck_dir) == make_deck()


def test_key_written_twice_is_reported_and_not_dropped(deck_dir: Path) -> None:
    """Python keeps the last of two equal keys without a word, which would lose a slide's first entry."""
    file = deck_dir / "talk.json"
    text = file.read_text(encoding="utf-8")
    twice = text.replace('"limits": {', '"limits": {"topic": "the first entry"},\n    "limits": {', 1)
    assert twice != text
    file.write_text(twice, encoding="utf-8")
    the_problem(load_deck, deck_dir, str(file), '"limits"', "more than once", '"slides"')


def test_half_of_a_two_part_character_is_reported(deck_dir: Path) -> None:
    file = deck_dir / "talk.json"
    text = file.read_text(encoding="utf-8")
    file.write_text(text.replace("the tasks the model is bad at", "the tasks \\ud83d it is bad at"), encoding="utf-8")
    line = the_problem(load_deck, deck_dir, str(file), "\\ud83d", '"limits"', '"topic"')
    line.encode("utf-8")  # the message itself can be printed and logged


# ------------------------------------------------------------------- collected problems


def test_broken_fixture_reports_every_problem_in_one_error() -> None:
    problems = problems_of(load_deck, BROKEN)
    talk, blocks = str(BROKEN / "talk.json"), str(BROKEN / "blocks.json")
    expected = [
        (talk, '"vocabulary" item 3', '"jev"'),
        (talk, '"fixes" key "Jeff"', '"jeff"'),
        (talk, 'slide "start"', 'empty "topic"'),
        (talk, 'slide "start", point 1', '"middle.hello"'),
        (talk, "no entry", '"middle"'),
        (talk, 'slide "finish"', 'unknown key "notes"'),
        (talk, 'slide "finish"', '"listen"'),
        (talk, 'slide "finish", point 2', '"finish.thanks"'),
        (talk, '"midle"', 'Did you mean "middle"?'),
        (blocks, 'unknown key "notes"'),
        (blocks, 'block 1 ("price")', '"number"'),
        (blocks, "block 3", '"speed"', "block 2 already uses"),
        (blocks, 'headline 1 ("numbers")', 'empty "text"'),
        (blocks, 'layout 1 ("numbers")', '"max_blocks" is 2'),
        (blocks, 'layout 2 ("rows")', '"min_blocks"', "true"),
    ]
    assert len(problems) == len(expected), "\n".join(problems)
    for line, words in zip(problems, expected, strict=True):
        for word in words:
            assert word in line, f"{word!r} is not in: {line}"
    assert len(set(problems)) == len(problems)


def test_broken_fixture_page_reports_every_problem_in_one_error() -> None:
    problems = problems_of(deck_page, BROKEN)
    expected = [
        (str(BROKEN / "project" / "deck.json"), 'no "title"'),
        (str(BROKEN / "project" / "slides" / "start.html"), '"/_blob/bbbb2222"', "no entry"),
        (str(BROKEN / "project" / "slides" / "middle.html"), "is missing", '"middle"'),
        (str(BROKEN / "slides.json"), '"/_blob/aaaa1111"', '"assets/gone.png"', "does not exist", '"finish"'),
    ]
    assert len(problems) == len(expected), "\n".join(problems)
    for line, words in zip(problems, expected, strict=True):
        for word in words:
            assert word in line, f"{word!r} is not in: {line}"


def test_problems_in_three_files_come_in_one_error(deck_dir: Path) -> None:
    edit(deck_dir, "slides.json", _slide(0, id="Intro"))
    edit(deck_dir, "talk.json", _talk_slide("price", topic=""))
    edit(deck_dir, "blocks.json", _item("blocks", 0, kind="number"))
    problems = problems_of(load_deck, deck_dir)
    assert [line.split(":")[0].split(" ")[0] for line in problems] == [
        str(deck_dir / "slides.json"),
        str(deck_dir / "talk.json"),
        str(deck_dir / "blocks.json"),
    ]


def test_file_that_cannot_be_parsed_does_not_hide_problems_in_the_others(deck_dir: Path) -> None:
    (deck_dir / "talk.json").write_text("{", encoding="utf-8")
    edit(deck_dir, "blocks.json", _item("layouts", 0, min_blocks=0))
    problems = problems_of(load_deck, deck_dir)
    assert len(problems) == 2
    assert "talk.json is not valid JSON" in problems[0]
    assert '"min_blocks" must be 1 or more' in problems[1]


def test_many_problems_in_one_entry_are_all_listed(deck_dir: Path) -> None:
    edit(deck_dir, "blocks.json", lambda data: data["layouts"].__setitem__(0, {"id": "numbers", "columns": 2}))
    problems = problems_of(load_deck, deck_dir)
    assert len(problems) == 5, problems
    for word in ('unknown key "columns"', 'no "when"', 'no "kinds"', 'no "min_blocks"', 'no "max_blocks"'):
        assert sum(word in line for line in problems) == 1


def test_same_mistake_many_times_gives_one_line_each(deck_dir: Path) -> None:
    edit(deck_dir, "talk.json", lambda data: [entry.update(topic="") for entry in data["slides"].values()] and None)
    problems = problems_of(load_deck, deck_dir)
    assert len(problems) == 5
    assert [f'slide "{slide_id}"' in line for slide_id, line in zip(SLIDE_IDS, problems)] == [True] * 5


def test_message_with_odd_characters_stays_on_one_line(deck_dir: Path) -> None:
    edit(deck_dir, "talk.json", lambda data: data["slides"].update({"a\nb c\x00": {"topic": "x"}}))
    line = the_problem(load_deck, deck_dir, "talk.json", "\\n", "\\u2028", "\\u0000")
    assert line.isprintable()


def test_very_long_value_is_cut_short_in_the_message(deck_dir: Path) -> None:
    edit(deck_dir, "talk.json", _point("price", 0, id="x" * 100_000))
    line = the_problem(load_deck, deck_dir, "talk.json", "cut short", "100000 characters")
    assert len(line) < 1000


# ------------------------------------------------------------------------ the stage page


def test_page_of_the_small_deck() -> None:
    page = deck_page(SMALL)
    assert set(page) == {"title", "css", "fonts", "slides"}
    assert page["title"] == "A Small Deck For The Tests"
    assert page["css"] == "/deck/project/deck.css"
    # Five faces: one has no href and two share one. The order is the order of first appearance.
    assert page["fonts"] == [
        "https://fonts.example.test/css2?family=Inter&display=swap",
        "https://fonts.example.test/css2?family=Inter+Tight&display=swap",
        "https://fonts.example.test/css2?family=Fragment+Mono&display=swap",
    ]
    assert [set(slide) for slide in page["slides"]] == [{"id", "title", "section", "html"}] * 5
    assert [slide["id"] for slide in page["slides"]] == list(SLIDE_IDS)
    assert [slide["title"] for slide in page["slides"]] == [slide.title for slide in make_deck().slides]
    assert [slide["section"] for slide in page["slides"]] == [slide.section for slide in make_deck().slides]
    assert json.loads(json.dumps(page)) == page


def test_page_replaces_every_image_id() -> None:
    page = deck_page(SMALL)
    for slide in page["slides"]:
        raw = (SMALL / "project" / "slides" / f"{slide['id']}.html").read_text(encoding="utf-8")
        wanted = raw.replace(DOT, "/deck/assets/dot.svg").replace(RAMP, "/deck/assets/ramp.svg")
        assert slide["html"] == wanted
        assert "/_blob/" not in slide["html"]
    end = page["slides"][4]["html"]
    # end.html uses images in src, in srcset and in a style, and one of them twice.
    assert end.count("/deck/assets/dot.svg") == 2
    assert end.count("/deck/assets/ramp.svg") == 2
    assert page["slides"][0]["html"].count("/deck/assets/dot.svg") == 1
    # A slide without images is passed on exactly as it is on disk.
    assert page["slides"][1]["html"] == (SMALL / "project" / "slides" / "price.html").read_text(encoding="utf-8")


def test_page_needs_neither_talk_json_nor_blocks_json(deck_dir: Path) -> None:
    before = deck_page(deck_dir)
    (deck_dir / "talk.json").unlink()
    (deck_dir / "blocks.json").unlink()
    assert deck_page(deck_dir) == before


def test_page_follows_the_order_of_slides_json(deck_dir: Path) -> None:
    def change(data: dict[str, Any]) -> None:
        data["slides"].reverse()
        for position, entry in enumerate(data["slides"]):
            entry["index"] = position

    edit(deck_dir, "slides.json", change)
    assert [slide["id"] for slide in deck_page(deck_dir)["slides"]] == list(reversed(SLIDE_IDS))


def test_page_keeps_unicode_in_the_html(deck_dir: Path) -> None:
    html = f'<section id="types"><h2>Zürich \N{GRINNING FACE}</h2><img src="{DOT}"></section>'
    (deck_dir / "project" / "slides" / "types.html").write_text(html, encoding="utf-8")
    assert deck_page(deck_dir)["slides"][2]["html"] == html.replace(DOT, "/deck/assets/dot.svg")


def test_image_id_without_an_asset_entry_is_refused(deck_dir: Path) -> None:
    file = deck_dir / "project" / "slides" / "types.html"
    file.write_text('<section><img src="/_blob/00ff00ff"></section>', encoding="utf-8")
    the_problem(deck_page, deck_dir, str(file), '"/_blob/00ff00ff"', "slides.json", "no entry")


def test_image_id_that_only_begins_like_a_known_one_is_refused(deck_dir: Path) -> None:
    """A longer id is another image. Replacing its first half would leave a path that leads nowhere."""
    file = deck_dir / "project" / "slides" / "types.html"
    file.write_text(f'<section><img src="{DOT}ff"></section>', encoding="utf-8")
    the_problem(deck_page, deck_dir, str(file), f'"{DOT}ff"', "no entry")


def test_blob_without_an_id_is_refused(deck_dir: Path) -> None:
    file = deck_dir / "project" / "slides" / "types.html"
    file.write_text('<section><img src="/_blob/"></section>', encoding="utf-8")
    the_problem(deck_page, deck_dir, str(file), '"/_blob/"', "no image id")


def test_same_unknown_image_twice_in_a_slide_is_reported_once(deck_dir: Path) -> None:
    file = deck_dir / "project" / "slides" / "types.html"
    file.write_text('<img src="/_blob/aa"><img src="/_blob/aa"><img src="/_blob/bb">', encoding="utf-8")
    problems = problems_of(deck_page, deck_dir)
    assert len(problems) == 2
    assert '"/_blob/aa"' in problems[0] and '"/_blob/bb"' in problems[1]


def test_missing_slide_file_is_refused(deck_dir: Path) -> None:
    file = deck_dir / "project" / "slides" / "limits.html"
    file.unlink()
    the_problem(deck_page, deck_dir, str(file), "is missing", '"limits"', "tools/build_slides.py")
    # The director itself does not read the slide files.
    assert load_deck(deck_dir) == make_deck()


def test_every_missing_slide_file_is_listed(deck_dir: Path) -> None:
    for slide_id in ("intro", "end"):
        (deck_dir / "project" / "slides" / f"{slide_id}.html").unlink()
    problems = problems_of(deck_page, deck_dir)
    assert len(problems) == 2
    assert "intro.html is missing" in problems[0] and "end.html is missing" in problems[1]


def test_empty_slide_file_is_refused(deck_dir: Path) -> None:
    file = deck_dir / "project" / "slides" / "limits.html"
    file.write_text(" \n", encoding="utf-8")
    the_problem(deck_page, deck_dir, str(file), "is empty", '"limits"')


def test_slide_file_nobody_lists_is_ignored(deck_dir: Path) -> None:
    (deck_dir / "project" / "slides" / "spare.html").write_text('<img src="/_blob/zz">', encoding="utf-8")
    assert [slide["id"] for slide in deck_page(deck_dir)["slides"]] == list(SLIDE_IDS)


@pytest.mark.parametrize(
    ("victim", "words"),
    [
        ("project", ("project is missing",)),
        ("project/deck.json", ("deck.json is missing", "title")),
        ("project/deck.css", ("deck.css is missing", "stylesheet")),
        ("project/slides", ("slides is missing", "tools/build_slides.py")),
    ],
)
def test_missing_part_of_the_published_deck_is_refused(deck_dir: Path, victim: str, words: tuple[str, ...]) -> None:
    target = deck_dir / victim
    shutil.rmtree(target) if target.is_dir() else target.unlink()
    the_problem(deck_page, deck_dir, str(target), *words)


@pytest.mark.parametrize(
    ("change", "words"),
    [
        pytest.param(lambda data: _without(data, "title"), ('no "title"',), id="title-missing"),
        pytest.param(_top(title=""), ('empty "title"',), id="title-empty"),
        pytest.param(_top(title=5), ('"title" must be text',), id="title-number"),
        pytest.param(_top(faces=[]), ('"faces" must be an object',), id="faces-list"),
        pytest.param(_top(faces={"body": "Inter"}), ('"body"', "must be an object"), id="face-text"),
        pytest.param(_top(faces={"body": {"href": 7}}), ('"body"', '"href"', "the number 7"), id="href-number"),
        pytest.param(lambda data: [], ("must hold one object",), id="index-a-list"),
    ],
)
def test_deck_index_rule(deck_dir: Path, change: Change, words: tuple[str, ...]) -> None:
    edit(deck_dir, "project/deck.json", change)
    the_problem(deck_page, deck_dir, str(deck_dir / "project" / "deck.json"), *words)


def test_deck_without_faces_has_no_fonts(deck_dir: Path) -> None:
    edit(deck_dir, "project/deck.json", lambda data: _without(data, "faces"))
    assert deck_page(deck_dir)["fonts"] == []
    edit(deck_dir, "project/deck.json", _top(faces={"system": {"family": "Georgia"}, "blank": {"href": ""}}))
    assert deck_page(deck_dir)["fonts"] == []


def test_fonts_are_distinct_and_in_first_seen_order(deck_dir: Path) -> None:
    faces = {name: {"family": name, "href": href} for name, href in zip("abcde", ["u2", "u1", "u2", "u3", "u1"])}
    edit(deck_dir, "project/deck.json", _top(faces=faces))
    assert deck_page(deck_dir)["fonts"] == ["u2", "u1", "u3"]


ASSET_RULES = [
    pytest.param(_top(assets=[]), ('"assets" must be an object',), id="assets-list"),
    pytest.param(_top(assets={DOT: "assets/dot.svg", RAMP: 5}), (f'"{RAMP}"', "the number 5"), id="path-number"),
    pytest.param(_top(assets={DOT: "../dot.svg", RAMP: "assets/ramp.svg"}), (f'"{DOT}"', '"../dot.svg"'), id="path-up"),
    pytest.param(_top(assets={DOT: "/etc/x", RAMP: "assets/ramp.svg"}), (f'"{DOT}"', "not allowed"), id="path-root"),
    pytest.param(_top(assets={DOT: 'a".svg', RAMP: "assets/ramp.svg"}), (f'"{DOT}"', "not allowed"), id="path-quote"),
    pytest.param(_top(assets={DOT: "", RAMP: "assets/ramp.svg"}), (f'"{DOT}"', "not allowed"), id="path-empty"),
    pytest.param(
        _top(assets={DOT: "assets/dot.svg", RAMP: "assets/ramp.svg", "blob/x": "assets/dot.svg"}),
        ('"blob/x"', "/_blob/<id>"),
        id="key-without-blob",
    ),
    pytest.param(
        _top(assets={DOT: "_blob/dot.svg", RAMP: "assets/ramp.svg"}),
        (f'"{DOT}"', '"_blob/dot.svg"', 'may not be called "_blob"'),
        id="folder-called-blob",
    ),
    pytest.param(
        _top(assets={DOT: "assets/gone.svg", RAMP: "assets/ramp.svg"}),
        (f'"{DOT}"', '"assets/gone.svg"', "does not exist", '"intro"'),
        id="file-not-on-disk",
    ),
]


@pytest.mark.parametrize(("change", "words"), ASSET_RULES)
def test_asset_rule(deck_dir: Path, change: Change, words: tuple[str, ...]) -> None:
    """A broken asset entry is reported once, where it is written, and not again for every slide that uses it."""
    edit(deck_dir, "slides.json", change)
    the_problem(deck_page, deck_dir, str(deck_dir / "slides.json"), *words)
    # The director does not use images, so the talk can still be loaded.
    assert load_deck(deck_dir) == make_deck()


def test_asset_nobody_uses_needs_no_file(deck_dir: Path) -> None:
    edit(deck_dir, "slides.json", lambda data: data["assets"].update({"/_blob/spare": "assets/not-there.png"}))
    assert len(deck_page(deck_dir)["slides"]) == 5


def test_deck_without_assets_and_without_images_is_fine(deck_dir: Path) -> None:
    edit(deck_dir, "slides.json", lambda data: _without(data, "assets"))
    for slide_id in ("intro", "end"):
        (deck_dir / "project" / "slides" / f"{slide_id}.html").write_text(f"<section>{slide_id}</section>")
    assert [slide["html"] for slide in deck_page(deck_dir)["slides"]][0] == "<section>intro</section>"


def test_stylesheet_that_is_a_folder_is_refused(deck_dir: Path) -> None:
    file = deck_dir / "project" / "deck.css"
    file.unlink()
    file.mkdir()
    the_problem(deck_page, deck_dir, str(file), "could not be read")


def test_stylesheet_with_an_image_id_is_refused(deck_dir: Path) -> None:
    """The page loads deck.css straight from disk, so an image id in it would never be replaced."""
    file = deck_dir / "project" / "deck.css"
    file.write_text(f".sky {{ background: url({DOT}); }}", encoding="utf-8")
    the_problem(deck_page, deck_dir, str(file), "/_blob/")


# ------------------------------------------------- anything at all in the files (fuzzing)

JSON_VALUES = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(min_value=-5, max_value=300)
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=12)
    | st.sampled_from(["", " ", "price", "price.per_million", "stat", "composed", "Jev", "jev", "/_blob/x", "a\nb"]),
    lambda children: st.lists(children, max_size=3) | st.dictionaries(st.text(max_size=6), children, max_size=3),
    max_leaves=6,
)
"""Any JSON value, with a few values mixed in that mean something to the loader."""


def _places(value: Any, trail: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    """The path to every value inside a parsed JSON document, the document itself included."""
    found = [trail]
    if isinstance(value, dict):
        for key, inner in value.items():
            found += _places(inner, trail + (key,))
    elif isinstance(value, list):
        for position, inner in enumerate(value):
            found += _places(inner, trail + (position,))
    return found


def _replaced(document: Any, trail: tuple[Any, ...], new: Any) -> Any:
    """A copy of `document` with the value at `trail` replaced by `new`."""
    if not trail:
        return new
    copy = json.loads(json.dumps(document))
    holder = copy
    for step in trail[:-1]:
        holder = holder[step]
    holder[trail[-1]] = new
    return copy


@pytest.fixture(scope="module")
def fuzz_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One copy of the small deck for all examples of a fuzz test. Each example writes the file it changes."""
    target = tmp_path_factory.mktemp("fuzz") / "deck"
    shutil.copytree(SMALL, target)
    return target


@pytest.mark.parametrize("name", ["slides.json", "talk.json", "blocks.json", "project/deck.json"])
@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(data=st.data())
def test_any_value_anywhere_gives_a_deck_or_a_deck_error(fuzz_dir: Path, name: str, data: st.DataObject) -> None:
    """Whatever a file holds, the loader answers with a deck or with a `DeckError`, never with another error."""
    original = (SMALL / name).read_text(encoding="utf-8")
    document = json.loads(original)
    trail = data.draw(st.sampled_from(_places(document)))
    changed = _replaced(document, trail, data.draw(JSON_VALUES))
    file = fuzz_dir / name
    file.write_text(json.dumps(changed), encoding="utf-8")
    try:
        for call in (load_deck, deck_page):
            try:
                result = call(fuzz_dir)
            except DeckError as error:
                assert error.problems
                assert all(line.strip() and line.isprintable() for line in error.problems)
                # Compared as text, not as Python values: Python counts True as equal to 1, so a
                # file whose "index": 1 became "index": true would look unchanged, and the loader
                # is right to refuse it.
                assert json.dumps(changed, sort_keys=True) != json.dumps(document, sort_keys=True)
            else:
                if call is load_deck:
                    assert isinstance(result, Deck)
                    assert [slide.index for slide in result.slides] == list(range(len(result.slides)))
                    assert all(re.fullmatch(r"[a-z0-9][a-z0-9-]*", slide.id) for slide in result.slides)
                    assert all(slide.id != COMPOSED and slide.topic.strip() for slide in result.slides)
                    for slide in result.slides:
                        assert all(point.id.startswith(slide.id + ".") and point.text.strip() for point in slide.points)
                    assert all(block.kind in BLOCK_KINDS for block in result.blocks)
                    assert all(1 <= layout.min_blocks <= layout.max_blocks for layout in result.layouts)
                    assert all(type(layout.min_blocks) is int for layout in result.layouts)
                else:
                    assert all("/_blob/" not in slide["html"] for slide in result["slides"])
                    json.dumps(result)
    finally:
        file.write_text(original, encoding="utf-8")


@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(text=st.text(max_size=60))
def test_any_text_in_a_file_gives_a_deck_error(fuzz_dir: Path, text: str) -> None:
    """Text that is not a deck file is refused with a `DeckError`, whatever it is."""
    file = fuzz_dir / "talk.json"
    original = file.read_bytes()
    file.write_bytes(text.encode("utf-8", errors="surrogatepass"))
    try:
        with pytest.raises(DeckError) as caught:
            load_deck(fuzz_dir)
        assert str(file) in str(caught.value)
    finally:
        file.write_bytes(original)


@settings(max_examples=200, deadline=None)
@given(slide_id=st.text(alphabet="abz019-_. A\n", max_size=8))
def test_slide_id_is_accepted_exactly_when_it_fits_the_pattern(slide_id: str) -> None:
    """The loader and the pattern in the specification agree on every id."""
    import tempfile

    allowed = re.fullmatch(r"[a-z0-9][a-z0-9-]*", slide_id) is not None and slide_id not in (COMPOSED, *SLIDE_IDS[:4])
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder) / "deck"
        shutil.copytree(SMALL, root)
        edit(root, "slides.json", _slide(4, id=slide_id))
        edit(root, "talk.json", lambda data: data["slides"].update({slide_id: {"topic": "the closing line"}}))
        edit(root, "talk.json", lambda data: _without(data["slides"], "end") if slide_id != "end" else None)
        if allowed:
            assert load_deck(root).slides[4].id == slide_id
        else:
            with pytest.raises(DeckError) as caught:
                load_deck(root)
            assert any(line.startswith(f"{root / 'slides.json'}: slide 5") for line in caught.value.problems)


# ------------------------------------------------------------------------ the real deck


def test_real_deck_page_has_49_slides_and_no_image_id_left() -> None:
    page = deck_page(REAL)
    outline = json.loads((REAL / "slides.json").read_text(encoding="utf-8"))
    index = json.loads((REAL / "project" / "deck.json").read_text(encoding="utf-8"))
    assert len(page["slides"]) == 49
    assert [slide["id"] for slide in page["slides"]] == [entry["id"] for entry in outline["slides"]]
    assert [slide["title"] for slide in page["slides"]] == [entry["title"] for entry in outline["slides"]]
    assert all(slide["html"].strip() for slide in page["slides"])
    assert not [slide["id"] for slide in page["slides"] if "/_blob/" in slide["html"]]
    assert page["title"] == index["title"] and page["title"]
    assert page["css"] == "/deck/project/deck.css"
    assert page["fonts"] and len(set(page["fonts"])) == len(page["fonts"])
    assert all(font.startswith("https://") for font in page["fonts"])
    # Every image the slides now point to is a file in the deck folder.
    # (assets/siege/ holds the siege's figures, one folder down.)
    used = {path for slide in page["slides"] for path in re.findall(r"/deck/(assets/[A-Za-z0-9._/-]+)", slide["html"])}
    assert used and all((REAL / path).is_file() for path in used)
    assert used <= set(outline["assets"].values())
    json.dumps(page)


def test_real_deck_loads_with_49_slides() -> None:
    if not (REAL / "talk.json").exists():
        pytest.skip("deck/talk.json is not written yet. This test runs as soon as the file exists.")
    deck = load_deck(REAL)
    outline = json.loads((REAL / "slides.json").read_text(encoding="utf-8"))
    assert len(deck.slides) == 49
    assert [slide.id for slide in deck.slides] == [entry["id"] for entry in outline["slides"]]
    assert [slide.index for slide in deck.slides] == list(range(49))
    assert all(slide.topic.strip() and slide.title.strip() for slide in deck.slides)
    assert not deck.has_slide(COMPOSED)
    point_ids = [point.id for slide in deck.slides for point in slide.points]
    assert len(set(point_ids)) == len(point_ids)
    for slide in deck.slides:
        assert all(point.id.startswith(slide.id + ".") for point in slide.points)
    if not (REAL / "blocks.json").exists():
        assert (deck.blocks, deck.headlines, deck.layouts) == ((), (), ())
    for layout in deck.layouts:
        assert 1 <= layout.min_blocks <= layout.max_blocks
        assert set(layout.kinds) <= set(BLOCK_KINDS)


def test_brackets_nested_too_deeply_are_refused(deck_dir: Path) -> None:
    (deck_dir / "talk.json").write_text("[" * 200_000, encoding="utf-8")
    the_problem(load_deck, deck_dir, str(deck_dir / "talk.json"), "nested too deeply")


def test_number_with_thousands_of_digits_is_refused(deck_dir: Path) -> None:
    text = (deck_dir / "blocks.json").read_text(encoding="utf-8")
    changed = text.replace('"max_blocks": 3', '"max_blocks": ' + "9" * 5000)
    assert changed != text
    (deck_dir / "blocks.json").write_text(changed, encoding="utf-8")
    the_problem(load_deck, deck_dir, str(deck_dir / "blocks.json"), "too many digits")


# ------------------------------------------------------------------ speaker notes stay with the presenter


def page_of(*html: str) -> dict[str, Any]:
    """A page payload with one slide per piece of HTML, shaped like the result of `deck_page`."""
    return {
        "title": "T",
        "css": "/deck/project/deck.css",
        "fonts": ["https://fonts.example/a.css"],
        "slides": [{"id": f"s{n}", "title": f"S{n}", "section": "", "html": text} for n, text in enumerate(html)],
    }


def test_without_notes_cuts_the_notes_and_keeps_everything_else() -> None:
    page = page_of(
        '<section id="a"><h2>Title</h2>\n<aside>Say it twice. [private remark]</aside>\n</section>',
        '<section id="b"><p>No notes here.</p></section>',
    )
    clean = without_notes(page)
    assert clean["slides"][0]["html"] == '<section id="a"><h2>Title</h2>\n\n</section>'
    assert clean["slides"][1]["html"] == '<section id="b"><p>No notes here.</p></section>'
    assert {key: clean[key] for key in ("title", "css", "fonts")} == {key: page[key] for key in ("title", "css", "fonts")}
    assert [(s["id"], s["title"], s["section"]) for s in clean["slides"]] == [("s0", "S0", ""), ("s1", "S1", "")]


def test_without_notes_leaves_the_page_it_was_given_untouched() -> None:
    page = page_of("<section><aside>secret</aside></section>")
    before = json.dumps(page)
    without_notes(page)
    assert json.dumps(page) == before


@pytest.mark.parametrize(
    "notes",
    [
        "<aside>one line</aside>",
        "<aside>several\nlines\nof notes</aside>",
        '<aside class="notes" data-x="1">with attributes</aside>',
        "<ASIDE>upper case</ASIDE>",
        "<aside>first</aside><p>kept</p><aside>second</aside>",
        "<aside></aside>",
        "<aside>with a > sign and an &amp; entity</aside >",
    ],
)
def test_without_notes_handles_every_way_notes_are_written(notes: str) -> None:
    clean = without_notes(page_of(f"<section><h2>Kept</h2>{notes}</section>"))["slides"][0]["html"]
    assert "aside" not in clean.lower()
    for word in ("one line", "several", "attributes", "upper case", "first", "second", "entity"):
        assert word not in clean
    assert "<h2>Kept</h2>" in clean
    if "<p>kept</p>" in notes:
        assert "<p>kept</p>" in clean


def test_without_notes_does_not_touch_words_that_only_start_like_the_tag() -> None:
    html = '<section><p class="asides">An aside in the text, and &lt;aside&gt; written out.</p></section>'
    assert without_notes(page_of(html))["slides"][0]["html"] == html


def test_notes_without_an_end_are_refused_rather_than_shown() -> None:
    page = page_of("<section>fine</section>", "<section><h2>T</h2><aside>never closed</section>")
    with pytest.raises(DeckError) as caught:
        without_notes(page)
    message = str(caught.value)
    assert "'s1'" in message and "</aside>" in message and "s0" not in message


def test_without_notes_on_a_page_without_slides() -> None:
    assert without_notes({"title": "T", "slides": []}) == {"title": "T", "slides": []}


def test_the_real_deck_reaches_the_page_without_any_speaker_notes() -> None:
    if not (REAL / "project").is_dir():
        pytest.skip("the real deck is not there")
    raw = deck_page(REAL)
    assert any("<aside" in slide["html"] for slide in raw["slides"]), "the real slides carry notes, so this test checks something"
    clean = without_notes(raw)
    assert len(clean["slides"]) == len(raw["slides"])
    for slide in clean["slides"]:
        assert "<aside" not in slide["html"].lower(), slide["id"]
        assert slide["html"].lstrip().startswith("<section"), slide["id"]
        assert slide["html"].rstrip().endswith("</section>"), slide["id"]
