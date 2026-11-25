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

from director.deck import BLOCK_KINDS, MAX_OPTIONS, DeckError, deck_page, load_deck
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
