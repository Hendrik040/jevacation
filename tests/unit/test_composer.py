"""Tests for composed slides: the renderer, the library checks, and the real block library in deck/blocks.json.

The markup is parsed with `html.parser` and checked as a tree, so a test fails when an element
is missing, misplaced or unescaped, and does not depend on spaces or line breaks in the output.
"""

from __future__ import annotations

import itertools
import json
import re
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from director.composer import (
    LAYOUTS,
    ROWS_ROOM_PX,
    ComposeError,
    check_library,
    head_height,
    render_offer,
    row_height,
)
from director.types import Block, ComposedOffer, Deck, Headline, Layout
from tests.helpers import make_deck

BLOCKS_FILE = Path(__file__).resolve().parents[2] / "deck" / "blocks.json"
STAGE_STYLE_FILE = Path(__file__).resolve().parents[2] / "stage" / "ui-style.js"
DECK_STYLE_FILE = Path(__file__).resolve().parents[2] / "deck" / "project" / "deck.css"
NOTICE = "Composed from prepared blocks"
KINDS = ("stat", "fact", "caveat", "step", "code")
VOID_TAGS = ("br",)


# ----------------------------------------------------------------------------- parsing


@dataclass
class Node:
    """One element of parsed markup: its tag, its attributes, and its children (elements and text) in order."""

    tag: str
    attrs: dict[str, str | None] = field(default_factory=dict)
    children: list["Node | str"] = field(default_factory=list)

    @property
    def classes(self) -> list[str]:
        return (self.attrs.get("class") or "").split()

    @property
    def elements(self) -> list["Node"]:
        return [child for child in self.children if isinstance(child, Node)]

    @property
    def own_text(self) -> str:
        """The text directly inside this element, without the text of elements inside it."""
        return "".join(child for child in self.children if isinstance(child, str))

    @property
    def text(self) -> str:
        """All text inside this element, in document order."""
        return "".join(child if isinstance(child, str) else child.text for child in self.children)

    def walk(self) -> list["Node"]:
        found = [self]
        for child in self.elements:
            found += child.walk()
        return found

    def all(self, name: str) -> list["Node"]:
        """Every element below this one that has the class `name`."""
        return [node for node in self.walk()[1:] if name in node.classes]

    def one(self, name: str) -> "Node":
        found = self.all(name)
        assert len(found) == 1, f"expected one .{name}, found {len(found)}"
        return found[0]

    def tags(self, tag: str) -> list["Node"]:
        return [node for node in self.walk()[1:] if node.tag == tag]


class _TreeBuilder(HTMLParser):
    """Builds `Node` trees and fails on markup that is not well nested."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#root")
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        names = [name for name, _ in attrs]
        assert len(names) == len(set(names)), f"<{tag}> repeats an attribute"
        node = Node(tag, dict(attrs))
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        assert self.stack[-1].tag == tag, f"</{tag}> closes <{self.stack[-1].tag}>"
        self.stack.pop()

    def handle_data(self, data: str) -> None:
        self.stack[-1].children.append(data)

    def handle_comment(self, data: str) -> None:  # pragma: no cover - only reached when escaping is broken
        raise AssertionError("the markup holds a comment")

    def handle_decl(self, decl: str) -> None:  # pragma: no cover - only reached when escaping is broken
        raise AssertionError("the markup holds a declaration")

    def handle_pi(self, data: str) -> None:  # pragma: no cover - only reached when escaping is broken
        raise AssertionError("the markup holds a processing instruction")


def parse(markup: str) -> Node:
    """The single `<section>` a composed slide consists of. Fails when there is anything else around it."""
    builder = _TreeBuilder()
    builder.feed(markup)
    builder.close()
    assert len(builder.stack) == 1, f"<{builder.stack[-1].tag}> is never closed"
    top = builder.root.children
    assert [child for child in top if isinstance(child, str) and child.strip()] == [], "text outside the section"
    sections = builder.root.elements
    assert len(sections) == 1 and sections[0].tag == "section", "the markup is not exactly one <section>"
    return sections[0]


def offer(blocks: tuple[str, ...], layout: str, headline: str = "") -> ComposedOffer:
    return ComposedOffer(blocks=blocks, layout=layout, headline=headline, made_at=12.5)


def foot_spans(section: Node) -> tuple[str, str]:
    """The left and the right side of the footer."""
    spans = section.one("foot").elements
    assert [span.tag for span in spans] == ["span", "span"]
    return spans[0].text, spans[1].text


def is_plain_sentence(message: str) -> bool:
    """True for the kind of message a person can read: full sentences, no em-dash, no Python noise."""
    return (
        message[:1].isupper()
        and message.endswith(".")
        and "—" not in message
        and "–" not in message
        and "Traceback" not in message
        and "\n" not in message
    )


# ------------------------------------------------------------------------ small decks


def deck_with(
    blocks: tuple[Block, ...] | None = None,
    headlines: tuple[Headline, ...] | None = None,
    layouts: tuple[Layout, ...] | None = None,
) -> Deck:
    """The small test deck with part of its block library replaced."""
    base = make_deck()
    return replace(
        base,
        blocks=base.blocks if blocks is None else blocks,
        headlines=base.headlines if headlines is None else headlines,
        layouts=base.layouts if layouts is None else layouts,
    )


NUMBERS = Layout("numbers", "the answer is two or three figures", ("stat",), 2, 3)
ROWS = Layout("rows", "the answer is a short list of facts, steps or warnings", (), 2, 4)


def stat(block_id: str, text: str = "1", **fields: str) -> Block:
    return Block(block_id, "stat", f"topic of {block_id}", fields.pop("label", "Label"), text, **fields)


def fact(block_id: str, text: str = "Text.", **fields: str) -> Block:
    return Block(block_id, "fact", f"topic of {block_id}", fields.pop("label", "Label"), text, **fields)


# --------------------------------------------------------------------------- numbers


def test_layouts_are_the_two_the_task_names() -> None:
    assert LAYOUTS == ("numbers", "rows")


def test_numbers_slide_has_the_expected_structure() -> None:
    deck = make_deck()
    markup = render_offer(offer(("b-price", "b-speed", "b-limit"), "numbers", "h-numbers"), deck)
    section = parse(markup)

    assert section.attrs == {"id": "composed", "class": "composed", "data-layout": "numbers"}
    assert [child.classes for child in section.elements] == [["head"], ["stats"], ["foot"]]

    head = section.one("head")
    assert [(child.tag, child.classes) for child in head.elements] == [("p", ["label"]), ("h2", [])]
    assert head.elements[0].text == NOTICE
    assert head.elements[1].text == "The Numbers"

    stats = section.one("stats").elements
    assert [node.classes for node in stats] == [["stat"]] * 3
    assert [node.one("num").text for node in stats] == ["$0.04", "100 ms", "64k"]
    for node, block_id in zip(stats, ("b-price", "b-speed", "b-limit")):
        block = deck.block(block_id)
        assert [(child.tag, child.classes) for child in node.elements] == [("p", ["num"]), ("p", ["what"])]
        what = node.one("what")
        assert block.label in what.text and block.detail in what.text
        assert what.text.index(block.label) < what.text.index(block.detail)
        assert block.text not in what.text

    assert section.all("rows") == [] and section.all("row") == []
    assert foot_spans(section) == ("Sources: Docs", "vendor claim")


def test_numbers_slide_with_two_blocks() -> None:
    section = parse(render_offer(offer(("b-limit", "b-price"), "numbers", "h-numbers"), make_deck()))
    assert [node.text for node in section.all("num")] == ["64k", "$0.04"]


def test_numbers_what_keeps_label_and_detail_apart() -> None:
    """The label and the detail are two lines, so "Limit" never runs into "tokens per request"."""
    section = parse(render_offer(offer(("b-limit", "b-price"), "numbers"), make_deck()))
    what = section.all("what")[0]
    assert [child.tag for child in what.elements] == ["span", "br"]
    assert what.elements[0].text == "Limit"
    assert what.own_text == "tokens per request"


def test_numbers_what_ends_with_the_flag_of_its_block() -> None:
    """A flagged number carries its flag on a third line: label, detail, flag."""
    section = parse(render_offer(offer(("b-limit", "b-price"), "numbers"), make_deck()))
    what = section.all("what")[1]
    assert [(child.tag, child.classes) for child in what.elements] == [
        ("span", ["label"]), ("br", []), ("br", []), ("span", ["label"]),
    ]
    assert what.elements[0].text == "Price" and what.elements[-1].text == "vendor claim"
    assert what.own_text == "per million input tokens"
    assert what.text == "Priceper million input tokensvendor claim", "the order on the slide: label, detail, flag"


def test_numbers_without_detail_shows_the_label_only() -> None:
    deck = deck_with(blocks=(stat("a", "7", label="Seven"), stat("b", "8", label="Eight", detail="  ")))
    section = parse(render_offer(offer(("a", "b"), "numbers"), deck))
    assert [node.text for node in section.all("what")] == ["Seven", "Eight"]
    assert section.tags("br") == []


@pytest.mark.parametrize(
    ("longest", "classes"),
    [("1234567", ["stats"]), ("12345678", ["stats", "words"]), ("123456789", ["stats", "words"])],
)
def test_long_numbers_use_the_decks_smaller_size(longest: str, classes: list[str]) -> None:
    """Up to seven characters fit at full size. Longer numbers put the whole slide in the smaller variant."""
    deck = deck_with(blocks=(stat("a", "1"), stat("b", longest)))
    section = parse(render_offer(offer(("a", "b"), "numbers"), deck))
    assert section.elements[1].classes == classes
    assert [node.text for node in section.all("num")] == ["1", longest]


# ------------------------------------------------------------------------------ rows


def test_rows_slide_has_the_expected_structure() -> None:
    deck = deck_with(
        blocks=(
            fact("a", "First text.", label="First", detail="First detail.", source="Docs"),
            Block("b", "caveat", "t", "Second", "Second text.", "", "Talk"),
            Block("c", "step", "t", "Third", "Third text.", "Third detail.", "Docs"),
            stat("d", "64k", label="Fourth", detail="Fourth detail.", source="Docs"),
        )
    )
    section = parse(render_offer(offer(("a", "b", "c", "d"), "rows", "h-careful"), deck))

    assert section.attrs == {"id": "composed", "class": "composed", "data-layout": "rows"}
    assert [child.classes for child in section.elements] == [["head"], ["rows"], ["foot"]]
    assert section.one("head").elements[0].text == NOTICE
    assert [node.text for node in section.tags("h2")] == ["Where To Be Careful"]

    rows = section.one("rows").elements
    assert [row.classes for row in rows] == [["row"]] * 4
    assert [row.one("n").text for row in rows] == ["1", "2", "3", "4"]
    assert [[node.text for node in row.tags("h3")] for row in rows] == [["First"], ["Second"], ["Third"], ["Fourth"]]
    for row in rows:
        assert [child.tag for child in row.elements] == ["p", "h3", "div"]
    bodies = [row.elements[2].elements for row in rows]
    assert [[(p.tag, p.classes, p.text) for p in body] for body in bodies] == [
        [("p", [], "First text."), ("p", ["fix"], "First detail.")],
        [("p", [], "Second text.")],
        [("p", [], "Third text."), ("p", ["fix"], "Third detail.")],
        [("p", [], "64k"), ("p", ["fix"], "Fourth detail.")],
    ]
    assert section.all("stats") == [] and section.all("num") == []
    assert foot_spans(section) == ("Sources: Docs; Talk", "")


def test_rows_are_numbered_in_the_order_of_the_offer() -> None:
    deck = make_deck()
    section = parse(render_offer(offer(("b-step", "b-maths", "b-count"), "rows"), deck))
    assert [row.one("n").text for row in section.all("row")] == ["1", "2", "3"]
    assert [node.text for node in section.tags("h3")] == ["First step", "Maths", "Counting"]
    turned = parse(render_offer(offer(("b-count", "b-maths", "b-step"), "rows"), deck))
    assert [row.one("n").text for row in turned.all("row")] == ["1", "2", "3"]
    assert [node.text for node in turned.tags("h3")] == ["Counting", "Maths", "First step"]


def test_rows_with_two_blocks() -> None:
    section = parse(render_offer(offer(("b-maths", "b-count"), "rows"), make_deck()))
    assert len(section.all("row")) == 2
    assert section.all("fix") == []


def test_no_inline_styles_and_only_deck_classes() -> None:
    """The composer adds no CSS of its own: every class is one deck.css defines (plus the marker `composed`)."""
    deck = make_deck()
    allowed = {"composed", "head", "label", "stats", "words", "stat", "num", "what", "rows", "row", "n", "fix", "foot"}
    for markup in (
        render_offer(offer(("b-price", "b-speed"), "numbers", "h-numbers"), deck),
        render_offer(offer(("b-price", "b-maths", "b-step"), "rows"), deck),
    ):
        assert "<style" not in markup
        for node in parse(markup).walk():
            assert "style" not in node.attrs
            assert set(node.classes) <= allowed


# -------------------------------------------------------------------------- headline


def test_headline_is_the_prepared_one() -> None:
    section = parse(render_offer(offer(("b-maths", "b-count"), "rows", "h-numbers"), make_deck()))
    assert [node.text for node in section.tags("h2")] == ["The Numbers"]


@pytest.mark.parametrize("headline", ["", "h-missing"])
def test_without_a_fitting_headline_the_first_blocks_label_is_used(headline: str) -> None:
    section = parse(render_offer(offer(("b-count", "b-maths"), "rows", headline), make_deck()))
    assert [node.text for node in section.tags("h2")] == ["Counting"]


def test_headline_matches_offer_title() -> None:
    from director.rules import offer_title

    deck = make_deck()
    for made in (offer(("b-price", "b-limit"), "numbers", "h-careful"), offer(("b-step", "b-price"), "rows")):
        assert parse(render_offer(made, deck)).tags("h2")[0].text == offer_title(deck, made)


def test_the_notice_is_on_every_composed_slide() -> None:
    deck = make_deck()
    for made in (offer(("b-price", "b-speed"), "numbers"), offer(("b-maths", "b-step"), "rows", "h-careful")):
        label = parse(render_offer(made, deck)).one("head").elements[0]
        assert (label.tag, label.classes, label.text) == ("p", ["label"], NOTICE)


# -------------------------------------------------------------------------- escaping

NASTY = """<script>alert("x")</script> & 'q' </section><!-- --> &amp; <b>"""


def test_rows_escape_every_text() -> None:
    blocks = (
        Block("a", "fact", "t", f"L {NASTY}", f"T {NASTY}", f"D {NASTY}", f"S {NASTY}", f"F {NASTY}"),
        fact("b"),
    )
    deck = deck_with(blocks=blocks, headlines=(Headline("h", f"H {NASTY}", "always"),))
    markup = render_offer(offer(("a", "b"), "rows", "h"), deck)

    assert "<script" not in markup and "<b>" not in markup and "<!--" not in markup
    assert markup.count("</section>") == 1
    assert "&lt;script&gt;" in markup and "&amp;amp;" in markup
    assert '"x"' not in markup and "'q'" not in markup

    section = parse(markup)
    assert section.tags("script") == [] and section.tags("b") == []
    assert section.tags("h2")[0].text == f"H {NASTY}"
    row = section.all("row")[0]
    assert row.tags("h3")[0].own_text == f"L {NASTY}"
    assert [span.text for span in row.tags("h3")[0].all("label")] == [f"F {NASTY}"]
    assert [p.text for p in row.elements[2].elements] == [f"T {NASTY}", f"D {NASTY}"]
    assert foot_spans(section) == (f"Sources: S {NASTY}", f"F {NASTY}")


def test_numbers_escape_every_text() -> None:
    blocks = (
        Block("a", "stat", "t", f"L {NASTY}", '<&">', f"D {NASTY}", "A & B", '"quoted"'),
        stat("b", "'<'"),
    )
    deck = deck_with(blocks=blocks, headlines=())
    markup = render_offer(offer(("a", "b"), "numbers"), deck)
    assert "&lt;&amp;&quot;&gt;" in markup
    assert "<script" not in markup

    section = parse(markup)
    assert [node.text for node in section.all("num")] == ['<&">', "'<'"]
    assert section.tags("h2")[0].text == f"L {NASTY}"
    what = section.all("what")[0]
    assert what.elements[0].text == f"L {NASTY}" and what.own_text == f"D {NASTY}"
    assert foot_spans(section) == ("Sources: A & B", '"quoted"')


def test_unicode_is_kept_as_it_is() -> None:
    blocks = (
        fact("a", "Größe: 42 µm, 日本語, עברית, 👩🏽‍🚀", label="Ünïcödé ✓", detail="naïve café", source="Ωmega"),
        fact("b", " non-breaking ", label="x"),
    )
    section = parse(render_offer(offer(("a", "b"), "rows"), deck_with(blocks=blocks)))
    rows = section.all("row")
    assert rows[0].tags("h3")[0].text == "Ünïcödé ✓"
    assert rows[0].elements[2].elements[0].text == "Größe: 42 µm, 日本語, עברית, 👩🏽‍🚀"
    assert rows[0].one("fix").text == "naïve café"
    assert rows[1].elements[2].elements[0].text == " non-breaking "
    assert foot_spans(section)[0] == "Sources: Ωmega"


def test_half_an_emoji_is_replaced_so_the_slide_can_be_sent() -> None:
    blocks = (fact("a", "cut \ud83d here", label="half \udc00", detail="\udfff", source="s\ud800", flag="f\udbff"), fact("b"))
    markup = render_offer(offer(("a", "b"), "rows"), deck_with(blocks=blocks))
    markup.encode("utf-8")  # raises when a lone surrogate is left
    section = parse(markup)
    assert section.all("row")[0].elements[2].elements[0].text == "cut � here"
    assert section.tags("h3")[0].own_text == "half �"
    assert [span.text for span in section.tags("h3")[0].all("label")] == ["f�"]
    assert foot_spans(section) == ("Sources: s�", "f�")


def test_very_long_text_is_rendered_whole() -> None:
    """The renderer never cuts text: `check_library` is where length is judged."""
    long_text = "word " * 4000
    blocks = (fact("a", long_text, label="L" * 500, detail="d" * 3000), fact("b"))
    section = parse(render_offer(offer(("a", "b"), "rows"), deck_with(blocks=blocks)))
    row = section.all("row")[0]
    assert row.elements[2].elements[0].text == long_text
    assert row.tags("h3")[0].text == "L" * 500
    assert row.one("fix").text == "d" * 3000


_TEXT = st.text(st.characters(blacklist_categories=("Cs",), blacklist_characters="\r"), max_size=40)


@settings(max_examples=150, deadline=None)
@given(label=_TEXT, text=_TEXT, detail=_TEXT, source=_TEXT, flag=_TEXT, title=_TEXT)
def test_any_text_comes_back_out_of_the_markup(
    label: str, text: str, detail: str, source: str, flag: str, title: str
) -> None:
    """Whatever stands in a block, the page shows those characters and no markup of its own."""
    blocks = (Block("a", "fact", "t", label, text, detail, source, flag), fact("b", "plain", label="plain"))
    deck = deck_with(blocks=blocks, headlines=(Headline("h", title, "always"),))
    section = parse(render_offer(offer(("a", "b"), "rows", "h"), deck))

    # A line break stands between a label and the flag under it, and nowhere else on a rows slide.
    assert {node.tag for node in section.walk()} <= {"section", "div", "p", "h2", "h3", "span", "br"}
    assert len(section.tags("br")) == (1 if flag.strip() else 0)
    assert section.tags("h2")[0].text == title
    row = section.all("row")[0]
    assert row.tags("h3")[0].own_text == label
    assert [span.text for span in row.tags("h3")[0].all("label")] == ([flag.strip()] if flag.strip() else [])
    assert row.elements[2].elements[0].text == text
    assert [node.text for node in row.all("fix")] == ([detail] if detail.strip() else [])
    left, right = foot_spans(section)
    assert left == (f"Sources: {source.strip()}" if source.strip() else "")
    assert right == flag.strip()


# ------------------------------------------------------------------ sources and flags


def test_sources_and_flags_are_listed_once_each_in_order() -> None:
    blocks = (
        fact("a", source="TypeSafe docs", flag="vendor claim"),
        fact("b", source="This talk", flag=""),
        fact("c", source="TypeSafe docs", flag="measured once"),
        fact("d", source="TypeSafe docs, model jaggedness", flag="vendor claim"),
    )
    section = parse(render_offer(offer(("a", "b", "c", "d"), "rows"), deck_with(blocks=blocks)))
    assert foot_spans(section) == (
        "Sources: TypeSafe docs; This talk; TypeSafe docs, model jaggedness",
        "vendor claim; measured once",
    )


def test_every_flag_of_every_block_is_visible() -> None:
    blocks = (stat("a", flag="first flag"), stat("b", flag="second flag"), stat("c", flag="third flag"))
    section = parse(render_offer(offer(("c", "a", "b"), "numbers"), deck_with(blocks=blocks)))
    right = foot_spans(section)[1]
    assert right == "third flag; first flag; second flag"


def test_a_flag_follows_its_block_onto_a_rows_slide() -> None:
    section = parse(render_offer(offer(("b-maths", "b-price"), "rows"), make_deck()))
    assert foot_spans(section) == ("Sources: Docs", "vendor claim")
    maths, price = section.all("row")
    assert [child.tag for child in maths.tags("h3")[0].elements] == [], "a block without a flag has its label alone"
    heading = price.tags("h3")[0]
    assert heading.own_text == "Price"
    assert [(child.tag, child.classes, child.text) for child in heading.elements] == [
        ("br", [], ""), ("span", ["label"], "vendor claim"),
    ], "the flag stands under the label of its own block, on a line of its own"
    assert [node.text for node in price.all("fix")] == ["per million input tokens"]
    for row in (maths, price):
        assert [child.tag for child in row.elements] == ["p", "h3", "div"], "a flag does not change the three columns"


def body_flags(section: Node) -> list[list[str]]:
    """For each block on the slide, in order, the flags that stand in the body beside it."""
    if section.all("stat"):
        # Under a big number the first caption is the block's label. A flag is a caption after it.
        return [[span.text for span in stat.one("what").all("label")[1:]] for stat in section.all("stat")]
    return [[span.text for span in row.all("label")] for row in section.all("row")]


@pytest.mark.parametrize("layout", ["numbers", "rows"])
def test_a_flag_stands_beside_its_own_block_and_not_only_in_the_footer(layout: str) -> None:
    """On the stage page the tray covers the footer line, so a flag that is only there is never seen.

    Beside the block it also says which block it is about: here the first and the third, not the second.
    """
    blocks = (
        stat("a", "1", flag="vendor claim"),
        stat("b", "2", flag="  "),
        stat("c", "3", flag=" measured once "),
    )
    section = parse(render_offer(offer(("a", "b", "c"), layout), deck_with(blocks=blocks)))
    assert body_flags(section) == [["vendor claim"], [], ["measured once"]]
    assert foot_spans(section)[1] == "vendor claim; measured once", "the footer still lists them, once each"


def test_a_flag_in_the_body_is_escaped_like_every_other_text() -> None:
    blocks = (stat("a", "1", flag='<b>"&'), stat("b", "2"))
    for layout in ("numbers", "rows"):
        markup = render_offer(offer(("a", "b"), layout), deck_with(blocks=blocks))
        assert "<b>" not in markup
        assert body_flags(parse(markup)) == [['<b>"&'], []]


def test_a_slide_without_flags_shows_none() -> None:
    section = parse(render_offer(offer(("b-maths", "b-count"), "rows"), make_deck()))
    assert foot_spans(section) == ("Sources: Docs", "")


def test_a_slide_without_sources_has_no_sources_line() -> None:
    blocks = (fact("a", source="", flag="vendor claim"), fact("b", source="   "))
    section = parse(render_offer(offer(("a", "b"), "rows"), deck_with(blocks=blocks)))
    assert foot_spans(section) == ("", "vendor claim")


def test_only_the_blocks_on_the_slide_reach_the_footer() -> None:
    section = parse(render_offer(offer(("b-limit", "b-step"), "rows"), make_deck()))
    assert foot_spans(section) == ("Sources: Docs; Talk", "")


# ---------------------------------------------------------------------------- errors


def render_error(made: ComposedOffer, deck: Deck) -> str:
    with pytest.raises(ComposeError) as caught:
        render_offer(made, deck)
    message = str(caught.value)
    assert is_plain_sentence(message), message
    return message


def test_compose_error_is_a_value_error() -> None:
    assert issubclass(ComposeError, ValueError)


def test_unknown_layout_id() -> None:
    message = render_error(offer(("b-price", "b-speed"), "grid"), make_deck())
    assert '"grid"' in message


def test_empty_layout_id() -> None:
    assert '""' in render_error(offer(("b-price", "b-speed"), ""), make_deck())


def test_layout_id_is_case_sensitive() -> None:
    assert '"Rows"' in render_error(offer(("b-maths", "b-count"), "Rows"), make_deck())


def test_a_layout_the_deck_has_but_the_composer_cannot_draw() -> None:
    deck = deck_with(layouts=(NUMBERS, ROWS, Layout("grid", "never", (), 1, 4)))
    message = render_error(offer(("b-maths", "b-count"), "grid"), deck)
    assert '"grid"' in message and "numbers" in message and "rows" in message


def test_a_layout_the_composer_knows_but_the_deck_does_not_have() -> None:
    message = render_error(offer(("b-maths", "b-count"), "rows"), deck_with(layouts=(NUMBERS,)))
    assert '"rows"' in message


def test_unknown_block_id() -> None:
    message = render_error(offer(("b-price", "b-nope"), "numbers"), make_deck())
    assert '"b-nope"' in message and "b-price" not in message


def test_empty_block_list() -> None:
    for layout in LAYOUTS:
        message = render_error(offer((), layout, "h-numbers"), make_deck())
        assert "block" in message


@pytest.mark.parametrize(
    ("blocks", "layout", "count"),
    [
        (("b-price",), "numbers", 1),
        (("b-maths",), "rows", 1),
        (("b-maths", "b-count", "b-step", "b-price", "b-speed"), "rows", 5),
    ],
)
def test_block_count_outside_the_layouts_limits(blocks: tuple[str, ...], layout: str, count: int) -> None:
    message = render_error(offer(blocks, layout), make_deck())
    assert f'"{layout}"' in message and str(count) in message


def test_four_numbers_are_one_too_many() -> None:
    deck = deck_with(blocks=(stat("a"), stat("b"), stat("c"), stat("d")))
    assert len(parse(render_offer(offer(("a", "b", "c"), "numbers"), deck)).all("stat")) == 3
    message = render_error(offer(("a", "b", "c", "d"), "numbers"), deck)
    assert "2 to 3" in message and "4" in message


def test_the_decks_own_limits_are_respected() -> None:
    """A deck may be stricter than the drawing: a layout of exactly three rows takes neither two nor four."""
    deck = deck_with(layouts=(NUMBERS, Layout("rows", "always", (), 3, 3)))
    assert len(parse(render_offer(offer(("b-maths", "b-count", "b-step"), "rows"), deck)).all("row")) == 3
    assert "exactly 3" in render_error(offer(("b-maths", "b-count"), "rows"), deck)
    assert "exactly 3" in render_error(offer(("b-maths", "b-count", "b-step", "b-price"), "rows"), deck)


def test_a_deck_cannot_stretch_a_layout_beyond_what_fits() -> None:
    """Five rows do not fit on a slide, whatever the deck's file allows."""
    deck = deck_with(layouts=(NUMBERS, Layout("rows", "always", (), 2, 6)))
    message = render_error(offer(("b-maths", "b-count", "b-step", "b-price", "b-speed"), "rows"), deck)
    assert "4 rows" in message and "5" in message


def test_a_block_of_a_kind_the_layout_does_not_take() -> None:
    message = render_error(offer(("b-price", "b-maths"), "numbers"), make_deck())
    assert '"b-maths"' in message and '"caveat"' in message and '"numbers"' in message


def test_a_rows_layout_restricted_to_some_kinds() -> None:
    deck = deck_with(layouts=(NUMBERS, Layout("rows", "always", ("caveat", "step"), 2, 4)))
    assert len(parse(render_offer(offer(("b-maths", "b-step"), "rows"), deck)).all("row")) == 2
    message = render_error(offer(("b-maths", "b-price"), "rows"), deck)
    assert '"b-price"' in message and '"stat"' in message


def test_numbers_never_takes_other_kinds_even_when_the_deck_says_so() -> None:
    """The text of a fact is a sentence. Set in 128 pixel type it would run off the slide."""
    deck = deck_with(layouts=(Layout("numbers", "always", (), 2, 3), ROWS))
    message = render_error(offer(("b-price", "b-maths"), "numbers"), deck)
    assert '"b-maths"' in message


def test_the_same_block_twice() -> None:
    message = render_error(offer(("b-price", "b-price"), "numbers"), make_deck())
    assert '"b-price"' in message and "twice" in message


def test_errors_never_leak_as_other_exceptions() -> None:
    """The tick loop catches ValueError only, so nothing else may leave `render_offer`."""
    deck = make_deck()
    odd_offers = [
        ComposedOffer(blocks=(None,), layout="rows", headline="", made_at=0.0),  # type: ignore[arg-type]
        ComposedOffer(blocks=(), layout=None, headline="", made_at=0.0),  # type: ignore[arg-type]
        ComposedOffer(blocks=None, layout="rows", headline="", made_at=0.0),  # type: ignore[arg-type]
    ]
    for made in odd_offers:
        with pytest.raises(ComposeError):
            render_offer(made, deck)


# --------------------------------------------------------------------- check_library


def test_the_small_test_deck_is_fine() -> None:
    assert check_library(make_deck()) == []


def test_a_deck_without_a_block_library_is_fine() -> None:
    assert check_library(deck_with(blocks=(), headlines=(), layouts=())) == []


def problems_for(**parts: tuple) -> list[str]:
    problems = check_library(deck_with(**parts))
    for problem in problems:
        assert is_plain_sentence(problem), problem
    return problems


def test_a_layout_id_that_cannot_be_drawn() -> None:
    problems = problems_for(layouts=(NUMBERS, ROWS, Layout("grid", "never", (), 2, 4)))
    assert len(problems) == 1
    assert '"grid"' in problems[0] and "numbers, rows" in problems[0]


@pytest.mark.parametrize(("length", "fine"), [(1, True), (9, True), (10, False), (40, False)])
def test_stat_text_limit(length: int, fine: bool) -> None:
    problems = problems_for(blocks=(stat("a", "9" * length), stat("b")))
    assert (problems == []) is fine
    if not fine:
        assert len(problems) == 1 and '"a"' in problems[0] and str(length) in problems[0] and "9" in problems[0]


@pytest.mark.parametrize(("length", "fine"), [(28, True), (29, False)])
def test_label_limit(length: int, fine: bool) -> None:
    problems = problems_for(blocks=(fact("a", label="L" * length), fact("b")))
    assert (problems == []) is fine
    if not fine:
        assert len(problems) == 1 and '"a"' in problems[0] and "label" in problems[0] and "28" in problems[0]


def test_label_limit_holds_for_stats_too() -> None:
    problems = problems_for(blocks=(stat("a", label="L" * 29), stat("b")))
    assert len(problems) == 1 and "label" in problems[0]


@pytest.mark.parametrize(("length", "fine"), [(110, True), (111, False)])
def test_text_limit(length: int, fine: bool) -> None:
    text = ("word " * 30)[: length - 1] + "."
    assert len(text) == length
    problems = problems_for(blocks=(fact("a", text), fact("b")))
    assert (problems == []) is fine
    if not fine:
        assert len(problems) == 1 and '"a"' in problems[0] and "text" in problems[0] and "110" in problems[0]


@pytest.mark.parametrize(("length", "fine"), [(90, True), (91, False)])
def test_detail_limit(length: int, fine: bool) -> None:
    detail = ("word " * 30)[: length - 1] + "."
    problems = problems_for(blocks=(fact("a", detail=detail), fact("b")))
    assert (problems == []) is fine
    if not fine:
        assert len(problems) == 1 and '"a"' in problems[0] and "detail" in problems[0] and "90" in problems[0]


@pytest.mark.parametrize(("length", "fine"), [(44, True), (45, False)])
def test_headline_limit(length: int, fine: bool) -> None:
    problems = problems_for(headlines=(Headline("h", "H" * length, "always"),))
    assert (problems == []) is fine
    if not fine:
        assert len(problems) == 1 and '"h"' in problems[0] and "44" in problems[0]


def test_limits_count_characters_not_bytes() -> None:
    assert problems_for(blocks=(stat("a", "€" * 9), fact("b", "ü" * 110, label="é" * 28, detail="日" * 90))) == []
    assert len(problems_for(blocks=(stat("a", "€" * 10), fact("b")))) == 1


def test_no_layout_that_takes_any_kind() -> None:
    problems = problems_for(layouts=(NUMBERS,))
    assert len(problems) == 1
    assert "any kind" in problems[0]

    restricted = problems_for(layouts=(NUMBERS, Layout("rows", "always", ("fact", "caveat"), 2, 4)))
    assert len(restricted) == 1 and "any kind" in restricted[0]


def test_an_any_kind_layout_that_cannot_be_drawn_does_not_count() -> None:
    problems = problems_for(layouts=(NUMBERS, Layout("grid", "never", (), 2, 4)))
    assert len(problems) == 2
    assert any('"grid"' in problem for problem in problems)
    assert any("any kind" in problem for problem in problems)


def test_several_problems_are_all_reported() -> None:
    problems = problems_for(
        blocks=(stat("a", "1234567890", label="L" * 29), fact("b", "t" * 111, detail="d" * 91)),
        headlines=(Headline("h", "H" * 45, "always"),),
        layouts=(NUMBERS, Layout("cards", "never", (), 2, 4)),
    )
    joined = " ".join(problems)
    for needle in ('"cards"', "any kind", '"a"', '"b"', '"h"', "label", "detail"):
        assert needle in joined
    assert len(problems) >= 7


def test_repeated_ids_are_reported() -> None:
    assert any('"a"' in p for p in problems_for(blocks=(fact("a"), fact("a"), fact("b"))))
    assert any('"h"' in p for p in problems_for(headlines=(Headline("h", "One", "x"), Headline("h", "Two", "y"))))
    assert any('"rows"' in p for p in problems_for(layouts=(NUMBERS, ROWS, ROWS)))


def test_missing_label_or_text_is_reported() -> None:
    problems = problems_for(blocks=(fact("a", "", label="Fine"), fact("b", "Fine.", label="  ")))
    assert len(problems) == 2
    assert '"a"' in problems[0] and "text" in problems[0]
    assert '"b"' in problems[1] and "label" in problems[1]


def test_layout_limits_beyond_the_drawing_are_reported() -> None:
    assert any("4 rows" in p for p in problems_for(layouts=(NUMBERS, Layout("rows", "always", (), 2, 5))))
    assert any("3 big numbers" in p for p in problems_for(layouts=(Layout("numbers", "x", ("stat",), 2, 4), ROWS)))
    assert any('"numbers"' in p for p in problems_for(layouts=(Layout("numbers", "x", (), 2, 3), ROWS)))
    assert any("no slide can use it" in p for p in problems_for(layouts=(NUMBERS, Layout("rows", "x", (), 4, 2))))


def test_rows_that_are_too_tall_together_are_reported() -> None:
    """Four rows that each fill two lines of text and two of detail are within every limit and still too tall."""
    text = ("word " * 30)[:109] + "."
    detail = ("word " * 30)[:89] + "."
    tall = tuple(fact(name, text, detail=detail) for name in ("a", "b", "c", "d"))
    problems = problems_for(blocks=tall)
    assert len(problems) == 1
    assert "too tall" in problems[0] and all(f'"{name}"' in problems[0] for name in ("a", "b", "c", "d"))
    assert problems_for(blocks=tall[:3]) == []


def test_rows_must_end_above_the_band_at_the_bottom_of_the_stage_page() -> None:
    """Rows that end above the footer line can still run under the tray, which begins 45 pixels higher.

    Four rows with one line of text and two of detail need about 846 pixels. The check used to allow
    856, the room down to the footer line, and on the stage page the last 35 pixels were under the band.
    """
    detail = ("word " * 30)[:89] + "."
    blocks = tuple(fact(name, "One line of text.", detail=detail) for name in ("a", "b", "c", "d"))
    needed = head_height("Label") + 48.0 + sum(row_height(block) for block in blocks)
    assert ROWS_ROOM_PX < needed <= 856.0, needed
    problems = problems_for(blocks=blocks)
    assert len(problems) == 1
    assert "too tall" in problems[0] and f"a slide has {ROWS_ROOM_PX:.0f}" in problems[0]
    assert problems_for(blocks=blocks[:3]) == []


def test_the_room_for_rows_ends_where_the_stage_pages_band_begins() -> None:
    """The number in the composer is worked out from two style sheets. If one of them moves, this fails."""
    band = re.search(r"\.bottom \{\s*position: absolute; left: 0; top: (\d+)px", STAGE_STYLE_FILE.read_text(encoding="utf-8"))
    padding = re.search(r"^section \{\s*padding: (\d+)px", DECK_STYLE_FILE.read_text(encoding="utf-8"), re.MULTILINE)
    assert band and padding, "the band of the stage page or the padding of a slide is no longer where this test looks"
    assert ROWS_ROOM_PX == int(band.group(1)) - int(padding.group(1))


def test_a_flag_under_the_label_counts_towards_the_height_of_its_row() -> None:
    """A label and a flag are two lines of 44 pixels. Without a detail that is taller than the text beside them."""
    plain = fact("a", "One line of text.")
    flagged = fact("a", "One line of text.", flag="vendor claim")
    assert row_height(plain) == pytest.approx(46.0 + 44.0)
    assert row_height(flagged) == pytest.approx(46.0 + 88.0)
    # Beside a text with a detail the flag is almost free: the two columns are nearly the same height.
    detailed = fact("a", "One line of text.", detail="One line of detail.")
    assert row_height(replace(detailed, flag="vendor claim")) - row_height(detailed) == pytest.approx(88.0 - 86.1)
    # A flag too long for one line under the label takes two. 33 capitals fit, and the flag is set in capitals.
    assert row_height(fact("a", "T.", flag="x" * 33)) == pytest.approx(46.0 + 88.0)
    assert row_height(fact("a", "T.", flag="xxxxxxxxxxxxxxxxx xxxxxxxxxxxxxxxxx")) == pytest.approx(46.0 + 132.0)
    assert row_height(fact("a", "T.", flag="   ")) == pytest.approx(46.0 + 44.0)


def test_check_library_does_not_change_the_deck() -> None:
    deck = make_deck()
    before = (deck.blocks, deck.headlines, deck.layouts)
    check_library(deck)
    assert (deck.blocks, deck.headlines, deck.layouts) == before


# --------------------------------------------------------------- the real deck/blocks.json

BLOCK_KEYS = {"id", "kind", "topic", "label", "text", "detail", "source", "flag"}
BLOCK_REQUIRED = {"id", "kind", "topic", "label", "text"}
HEADLINE_KEYS = {"id", "text", "when"}
LAYOUT_KEYS = {"id", "when", "kinds", "min_blocks", "max_blocks"}
ID_PATTERN = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
VENDOR_NUMBERS = ("100 ms", "12.2", "11.8")


@pytest.fixture(scope="module")
def library() -> dict:
    """deck/blocks.json as plain data."""
    return json.loads(BLOCKS_FILE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def real(library: dict) -> Deck:
    """A deck built by hand from deck/blocks.json, so these tests do not depend on the deck loader."""
    return Deck(
        slides=(),
        blocks=tuple(Block(**entry) for entry in library["blocks"]),
        headlines=tuple(Headline(**entry) for entry in library["headlines"]),
        layouts=tuple(
            Layout(entry["id"], entry["when"], tuple(entry["kinds"]), entry["min_blocks"], entry["max_blocks"])
            for entry in library["layouts"]
        ),
    )


def all_strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in all_strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in all_strings(item)]
    return []


def test_library_file_has_the_fixed_shape(library: dict) -> None:
    assert isinstance(library, dict)
    assert list(library) == ["blocks", "headlines", "layouts"]
    for entry in library["blocks"]:
        assert isinstance(entry, dict)
        assert BLOCK_REQUIRED <= set(entry) <= BLOCK_KEYS, entry.get("id")
        assert all(isinstance(value, str) for value in entry.values()), entry["id"]
        assert all(entry[key].strip() == entry[key] != "" for key in BLOCK_REQUIRED), entry["id"]
    for entry in library["headlines"]:
        assert set(entry) == HEADLINE_KEYS
        assert all(isinstance(value, str) and value.strip() == value != "" for value in entry.values())
    for entry in library["layouts"]:
        assert set(entry) == LAYOUT_KEYS
        assert isinstance(entry["kinds"], list) and all(isinstance(kind, str) for kind in entry["kinds"])
        assert type(entry["min_blocks"]) is int and type(entry["max_blocks"]) is int


def test_library_file_is_plain_utf8_json_without_duplicate_keys() -> None:
    def no_repeats(pairs: list[tuple[str, object]]) -> dict:
        keys = [key for key, _ in pairs]
        assert len(keys) == len(set(keys)), f"a key is repeated: {keys}"
        return dict(pairs)

    raw = BLOCKS_FILE.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    json.loads(raw.decode("utf-8"), object_pairs_hook=no_repeats)


def test_library_sizes(library: dict) -> None:
    assert 24 <= len(library["blocks"]) <= 32
    assert 6 <= len(library["headlines"]) <= 8


def test_library_layouts_are_exactly_the_two(library: dict) -> None:
    layouts = [{key: value for key, value in entry.items() if key != "when"} for entry in library["layouts"]]
    assert layouts == [
        {"id": "numbers", "kinds": ["stat"], "min_blocks": 2, "max_blocks": 3},
        {"id": "rows", "kinds": [], "min_blocks": 2, "max_blocks": 4},
    ]
    assert tuple(entry["id"] for entry in library["layouts"]) == LAYOUTS


def test_library_ids_are_unique_and_plain(library: dict) -> None:
    for part in ("blocks", "headlines", "layouts"):
        ids = [entry["id"] for entry in library[part]]
        assert len(ids) == len(set(ids)), part
        # Ids become part of a question name and of an HTML attribute, so they stay simple.
        assert all(ID_PATTERN.fullmatch(ident) for ident in ids), part


def test_library_kinds_are_valid_and_code_is_left_out(library: dict) -> None:
    kinds = {entry["kind"] for entry in library["blocks"]}
    assert kinds <= set(KINDS)
    assert "code" not in kinds
    assert {"stat", "fact", "caveat", "step"} <= kinds


def test_library_passes_check_library(real: Deck) -> None:
    assert check_library(real) == []


def test_library_respects_the_length_limits(real: Deck) -> None:
    """The same limits as `check_library`, written out here so a change to the checker cannot loosen them."""
    for block in real.blocks:
        assert len(block.label) <= 28, block.id
        assert len(block.detail) <= 90, block.id
        assert len(block.text) <= (9 if block.kind == "stat" else 110), block.id
    for headline in real.headlines:
        assert len(headline.text) <= 44, headline.id


def test_library_every_block_has_a_source(real: Deck) -> None:
    for block in real.blocks:
        assert block.source.strip(), block.id


def test_library_vendor_claims_carry_the_flag(real: Deck) -> None:
    flagged = {block.id for block in real.blocks if block.flag == "vendor claim"}
    for block in real.blocks:
        shown = f"{block.label} {block.text} {block.detail}"
        if any(number in shown for number in VENDOR_NUMBERS) or "stable across repeated" in shown:
            assert block.id in flagged, f"{block.id} shows one of TypeSafe's own claims without the flag"
    # The three claims are in the library, so the loop above checked something.
    everything = " ".join(f"{block.text} {block.detail}" for block in real.blocks)
    for needle in (*VENDOR_NUMBERS, "stable across repeated"):
        assert needle in everything
    assert {block.flag for block in real.blocks} <= {"", "vendor claim"}


def test_library_topics_are_distinct_and_fit_the_question(real: Deck) -> None:
    topics = [block.topic for block in real.blocks]
    assert len({topic.casefold() for topic in topics}) == len(topics)
    for block in real.blocks:
        topic = block.topic
        # The topic stands inside double quotes in the question, after "about this:".
        assert '"' not in topic and "\n" not in topic, block.id
        assert not topic.endswith((".", "?", "!")), block.id
        assert topic[0].islower() or topic.split()[0] in {"Jev", "TypeSafe"}, block.id
        assert 3 <= len(topic.split()) <= 16, block.id


def test_library_headlines_say_when_they_fit(library: dict) -> None:
    whens = [entry["when"] for entry in library["headlines"]]
    assert len(set(whens)) == len(whens)
    texts = [entry["text"] for entry in library["headlines"]]
    assert len(set(texts)) == len(texts)


def test_library_text_is_plain(library: dict) -> None:
    for text in all_strings(library):
        assert "—" not in text and "–" not in text, text
        assert text == text.strip() and "  " not in text and "\n" not in text, text
        assert "<" not in text and ">" not in text, text


def test_library_uses_only_the_checked_numbers(library: dict) -> None:
    """No number is on a block that is not among the facts this project already holds."""
    known = {"0", "1", "0.042", "100", "64", "32", "12.2", "11.8", "13", "255", "10", "0.7", "0.3"}
    for entry in library["blocks"]:
        shown = " ".join(entry.get(key, "") for key in ("label", "text", "detail"))
        for number in re.findall(r"\d+(?:\.\d+)?", shown):
            assert number in known, f'{entry["id"]} shows the number {number}'


def test_library_every_block_can_be_shown(real: Deck) -> None:
    """Each block, paired with the block after it, renders as rows, and its own words are on the slide."""
    blocks = real.blocks
    for position, block in enumerate(blocks):
        partner = blocks[(position + 1) % len(blocks)]
        section = parse(render_offer(offer((block.id, partner.id), "rows"), real))
        row = section.all("row")[0]
        assert row.one("n").text == "1"
        assert row.tags("h3")[0].own_text == block.label
        assert [span.text for span in row.tags("h3")[0].all("label")] == ([block.flag] if block.flag else [])
        assert row.elements[2].elements[0].text == block.text
        assert [node.text for node in row.all("fix")] == ([block.detail] if block.detail else [])
        left, right = foot_spans(section)
        assert block.source in left
        assert block.flag in right
        assert section.tags("h2")[0].text == block.label


def test_library_every_set_of_numbers_can_be_shown(real: Deck) -> None:
    stats = [block for block in real.blocks if block.kind == "stat"]
    assert len(stats) >= 3
    sets = [*itertools.permutations(stats, 2), *itertools.permutations(stats, 3)]
    for chosen in sets:
        section = parse(render_offer(offer(tuple(block.id for block in chosen), "numbers", "numbers"), real))
        assert [node.text for node in section.all("num")] == [block.text for block in chosen]
        flags = {block.flag for block in chosen if block.flag}
        assert set(filter(None, foot_spans(section)[1].split("; "))) == flags
        assert body_flags(section) == [[block.flag] if block.flag else [] for block in chosen]


def test_library_numbers_layout_refuses_every_other_kind(real: Deck) -> None:
    a_stat = next(block for block in real.blocks if block.kind == "stat")
    for block in real.blocks:
        if block.kind != "stat":
            with pytest.raises(ComposeError):
                render_offer(offer((a_stat.id, block.id), "numbers"), real)


def test_library_every_headline_can_be_shown(real: Deck) -> None:
    pair = (real.blocks[0].id, real.blocks[1].id)
    for headline in real.headlines:
        section = parse(render_offer(offer(pair, "rows", headline.id), real))
        assert [node.text for node in section.tags("h2")] == [headline.text]
        assert section.one("head").elements[0].text == NOTICE


@settings(max_examples=200, deadline=None)
@given(data=st.data())
def test_library_any_offer_the_rules_could_make_is_drawn_with_its_flags(data: st.DataObject) -> None:
    library = json.loads(BLOCKS_FILE.read_text(encoding="utf-8"))
    deck = Deck(slides=(), blocks=tuple(Block(**entry) for entry in library["blocks"]), layouts=(NUMBERS, ROWS))
    count = data.draw(st.integers(2, 4))
    chosen = data.draw(st.permutations(deck.blocks).map(lambda blocks: blocks[:count]))
    section = parse(render_offer(offer(tuple(block.id for block in chosen), "rows"), deck))

    assert [row.one("n").text for row in section.all("row")] == [str(n) for n in range(1, count + 1)]
    assert [node.own_text for node in section.tags("h3")] == [block.label for block in chosen]
    assert body_flags(section) == [[block.flag] if block.flag else [] for block in chosen]
    left, right = foot_spans(section)
    for block in chosen:
        assert block.source in left
        if block.flag:
            assert block.flag in right
    if not any(block.flag for block in chosen):
        assert right == ""


def test_library_covers_what_the_room_will_ask(real: Deck) -> None:
    """One block at least for every area the task lists. The words are looked for in topics, labels and texts."""
    areas = {
        "price": ("costs", "$0.042"),
        "speed": ("fast", "100 ms"),
        "limits": ("64k", "255"),
        "answer types": ("Noul", "Choice", "Score"),
        "thresholds": ("0.7", "0.3"),
        "the unsettled middle": ("unsettled",),
        "weak spots": ("arithmetic", "first option", "Double negatives", "unrelated"),
        "not a text generator": ("not trained to generate text",),
        "language models": ("language model",),
        "how to start": ("SDK", "Find a decision"),
        "how this deck works": ("per slide", "never acts", "two agreeing ticks", "default", "Intelliprompter"),
        "security and guardrails": ("security", "guardrail", "Adversarial"),
        "measuring": ("Measure", "correct"),
    }
    everything = " ".join(f"{block.topic} {block.label} {block.text} {block.detail}" for block in real.blocks)
    for area, needles in areas.items():
        for needle in needles:
            assert needle in everything, f'nothing in the library mentions "{needle}" ({area})'
