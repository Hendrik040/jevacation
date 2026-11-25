"""Composed slides: the renderer, and the checks for the block library they are made of.

In Q&A mode, when no prepared slide fits a question, the rules may offer a slide composed
from prepared blocks (rule `compose` in `director.rules`). Jev only picks: which blocks,
which layout and which headline. Every word on a composed slide was written by a person
before the talk and lives in deck/blocks.json. This module writes no text of its own and
no model does either, and the slide says so: the small label above its headline reads
"Composed from prepared blocks".

`render_offer` turns an offer into one `<section>` element. It uses only classes that
deck/project/deck.css already defines, in the same arrangement as the deck's own slides,
so a composed slide looks like the rest of the deck. It adds no inline styles and no CSS.

`check_library` lists what would make a composed slide look bad or fail, so that it shows
in `python -m director check` before the talk and not on the projector.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html import escape
from typing import Any, Sequence

from .rules import COMPOSED, offer_title
from .types import Block, ComposedOffer, Deck, Layout

LAYOUTS: tuple[str, ...] = ("numbers", "rows")
"""The layouts this module can draw. A deck layout with any other id cannot be shown."""

NOTICE = "Composed from prepared blocks"
"""The small label above the headline of every composed slide, so nobody takes it for model-written text."""

SOURCES_PREFIX = "Sources: "
"""Starts the left side of the footer, in front of the sources of the blocks on the slide."""

SEPARATOR = "; "
"""Stands between two sources and between two flags in the footer. Sources often contain a comma."""

MAX_STAT_CHARS = 9
"""The longest big number. It is set in 128 pixel type in a column 491 pixels wide."""
MAX_LABEL_CHARS = 28
"""The longest label: about one line of a row's heading."""
MAX_TEXT_CHARS = 110
"""The longest text of a block that is not a stat: about two lines of a row."""
MAX_DETAIL_CHARS = 90
"""The longest detail: about two lines of the small type under a row's text."""
MAX_HEADLINE_CHARS = 44
"""The longest headline: about one line of the slide's heading."""

FULL_SIZE_STAT_CHARS = 7
"""Big numbers up to this long are set at the full 128 pixels. Longer ones use the deck's smaller variant."""


class ComposeError(ValueError):
    """A composed slide cannot be drawn: the offer does not fit the deck's block library.

    The message is one plain sentence. The tick loop catches this as a `ValueError`,
    drops the offer and carries on with the talk.
    """


@dataclass(frozen=True)
class _Template:
    """What one layout can draw, whatever the deck's content file says about it."""

    kinds: tuple[str, ...]
    """Block kinds the drawing makes sense for. Empty means any kind."""
    max_blocks: int
    """How many blocks fit on the slide."""
    holds: str
    """What a slide holds at most, for messages: "3 big numbers"."""


_TEMPLATES: dict[str, _Template] = {
    # The deck's `.stats` grid has three columns, and `.num` only suits a short figure.
    "numbers": _Template(kinds=("stat",), max_blocks=3, holds="3 big numbers"),
    # Four rows is what the deck's own slides carry under a headline ("Where Jev Is The Wrong Tool").
    "rows": _Template(kinds=(), max_blocks=4, holds="4 rows"),
}
assert tuple(_TEMPLATES) == LAYOUTS

_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


# ------------------------------------------------------------------------- rendering


def render_offer(offer: ComposedOffer, deck: Deck) -> str:
    """The markup of a composed slide: one `<section id="composed">` element, and nothing around it.

    The section carries `class="composed"` and `data-layout`, the id of the layout. Inside are a
    head (the label "Composed from prepared blocks" and the headline from `director.rules.offer_title`),
    the blocks, and a footer with the distinct sources of the blocks on the left and their distinct
    flags on the right.

    A flag such as "vendor claim" also stands with its own block, as a small caption. The footer
    alone is not enough: on the stage page the tray covers the footer line of every slide, and a
    composed slide is only ever shown there. Beside the block the flag also says which of the
    blocks it is about.

    - `numbers` shows two or three stat blocks as big numbers: the block's text in `.num`, and its
      label, detail and flag together in `.what`.
    - `rows` shows two to four blocks of any kind as numbered rows: the label in an `h3`, with
      the flag on a line of its own under it, the text in a `p` and the detail, when there is
      one, in a `p.fix`.

    All text is HTML-escaped. Raises `ComposeError`, with a plain sentence, when the layout is not
    in the deck or cannot be drawn, when the offer has no blocks, names a block the deck does not
    have or names one twice, has more or fewer blocks than the layout takes, or has a block of a
    kind the layout does not take.
    """
    layout, blocks = _resolve(offer, deck)
    try:
        title = offer_title(deck, offer)
    except (LookupError, TypeError) as error:  # cannot happen after `_resolve`; kept so only ComposeError leaves
        raise ComposeError("The headline of this composed slide could not be found.") from error
    if not isinstance(title, str):
        raise ComposeError(f"The headline {_name(offer.headline)} has a text that is not text.")

    body = _numbers(blocks) if layout.id == "numbers" else _rows(blocks)
    sources = _distinct(block.source for block in blocks)
    flags = _distinct(block.flag for block in blocks)
    left = _html(SOURCES_PREFIX + SEPARATOR.join(sources)) if sources else ""
    right = _html(SEPARATOR.join(flags))
    return (
        f'<section id="{_html(COMPOSED)}" class="composed" data-layout="{_html(layout.id)}">\n'
        '<div class="head">\n'
        f'<p class="label">{_html(NOTICE)}</p>\n'
        f"<h2>{_html(title)}</h2>\n"
        "</div>\n"
        f"{body}\n"
        f'<p class="foot"><span>{left}</span><span>{right}</span></p>\n'
        "</section>"
    )


def _resolve(offer: ComposedOffer, deck: Deck) -> tuple[Layout, tuple[Block, ...]]:
    """The layout and the blocks an offer names, checked against the deck and against what can be drawn."""
    layout = next((candidate for candidate in deck.layouts if candidate.id == offer.layout), None)
    if layout is None:
        raise ComposeError(f"This deck has no layout called {_name(offer.layout)}.")
    template = _TEMPLATES.get(layout.id) if isinstance(layout.id, str) else None
    if template is None:
        raise ComposeError(
            f"The layout {_name(layout.id)} cannot be drawn. The composer draws these layouts: {', '.join(LAYOUTS)}."
        )

    ids = tuple(offer.blocks or ())
    if not ids:
        raise ComposeError("A composed slide needs at least one block, and this one has none.")
    blocks: list[Block] = []
    for block_id in ids:
        try:
            block = deck.block(block_id)
        except (LookupError, TypeError):
            raise ComposeError(f"This deck has no block called {_name(block_id)}.") from None
        if any(block_id == seen.id for seen in blocks):
            raise ComposeError(f"The block {_name(block_id)} is on this composed slide twice. A block is shown once.")
        blocks.append(block)

    count = len(blocks)
    if not layout.min_blocks <= count <= layout.max_blocks:
        raise ComposeError(
            f"The layout {_name(layout.id)} takes {_span(layout.min_blocks, layout.max_blocks)}, "
            f"and this composed slide has {count}."
        )
    if count > template.max_blocks:
        raise ComposeError(
            f"A slide in the layout {_name(layout.id)} holds {template.holds} at most, "
            f"and this composed slide has {count} blocks."
        )

    for block in blocks:
        for field in ("label", "text", "detail", "source", "flag"):
            if not isinstance(getattr(block, field), str):
                raise ComposeError(f"The block {_name(block.id)} has a {field} that is not text.")
        if layout.kinds and block.kind not in layout.kinds:
            raise ComposeError(
                f"The layout {_name(layout.id)} takes {_kinds(layout.kinds)}, "
                f"and the block {_name(block.id)} is of the kind {_name(block.kind)}."
            )
        if template.kinds and block.kind not in template.kinds:
            raise ComposeError(
                f"The layout {_name(layout.id)} shows the text of a block as a big number, so it takes "
                f"{_kinds(template.kinds)}, and the block {_name(block.id)} is of the kind {_name(block.kind)}."
            )
    return layout, tuple(blocks)


def _numbers(blocks: Sequence[Block]) -> str:
    """Stat blocks as big numbers, the way the deck's own "why" slide shows them."""
    # At 128 pixels a column holds a number of about seven characters. The deck already has a
    # smaller, single-line variant (`.stats.words`, 100 pixels), which holds the nine that
    # `check_library` allows. One long number puts the whole row in that variant, so the
    # numbers on a slide always share one size.
    longest = max(len(block.text.strip()) for block in blocks)
    classes = "stats" if longest <= FULL_SIZE_STAT_CHARS else "stats words"
    stats = "".join(
        f'<div class="stat"><p class="num">{_html(block.text)}</p><p class="what">{_what(block)}</p></div>'
        for block in blocks
    )
    return f'<div class="{classes}">{stats}</div>'


def _what(block: Block) -> str:
    """The lines under a big number: the block's label as a small caption, then its detail, then its flag."""
    parts = []
    if block.label.strip():
        parts.append(f'<span class="label">{_html(block.label)}</span>')
    if block.detail.strip():
        parts.append(_html(block.detail))
    if block.flag.strip():
        parts.append(_flag(block))
    return "<br>".join(parts)


def _flag(block: Block) -> str:
    """A block's flag as a small caption, to stand in the body of the slide with the block it is about."""
    return f'<span class="label">{_html(block.flag.strip())}</span>'


def _rows(blocks: Sequence[Block]) -> str:
    """Blocks of any kind as numbered rows, the way the deck's own "Where Jev Is The Wrong Tool" slide shows them."""
    rows = []
    for number, block in enumerate(blocks, start=1):
        # Code keeps its fixed-width type. Every other kind is set as plain text.
        text_class = ' class="mono"' if block.kind == "code" else ""
        detail = f'<p class="fix">{_html(block.detail)}</p>' if block.detail.strip() else ""
        # The flag goes under the label, in the column that has room: a row is as tall as its text and
        # detail, and a label is one line.
        flag = f"<br>{_flag(block)}" if block.flag.strip() else ""
        rows.append(
            f'<div class="row"><p class="n">{number}</p><h3>{_html(block.label)}{flag}</h3>'
            f"<div><p{text_class}>{_html(block.text)}</p>{detail}</div></div>"
        )
    return f'<div class="rows">{"".join(rows)}</div>'


def _distinct(values: Any) -> list[str]:
    """The values that are not blank, each one once, in the order they first appear."""
    seen: list[str] = []
    for value in values:
        value = value.strip()
        if value and value not in seen:
            seen.append(value)
    return seen


def _html(text: str) -> str:
    """Text made safe to stand in the markup, between tags or inside a quoted attribute.

    Half of a surrogate pair, which is left when an emoji is cut in two, cannot be sent to the
    page at all: the message that carries the slide could not be encoded. It is replaced by the
    replacement character U+FFFD, as `director.questions` does for the state.
    """
    return escape(_LONE_SURROGATE.sub("�", text), quote=True)


def _name(value: Any) -> str:
    """An id for a message, in double quotes. Anything that is not text is shown as Python writes it."""
    return f'"{value}"' if isinstance(value, str) else repr(value)


def _span(least: int, most: int) -> str:
    """The number of blocks a layout takes, in words: "2 to 3 blocks"."""
    if least == most:
        return "exactly 1 block" if least == 1 else f"exactly {least} blocks"
    return f"{least} to {most} blocks"


def _kinds(kinds: Sequence[str]) -> str:
    """The kinds a layout takes, in words."""
    if len(kinds) == 1:
        return f"blocks of the kind {_name(kinds[0])} only"
    return f"blocks of these kinds only: {', '.join(str(kind) for kind in kinds)}"


def _listed(names: Sequence[str]) -> str:
    """Ids in a sentence: "a", "b" and "c"."""
    quoted = [_name(name) for name in names]
    if len(quoted) <= 1:
        return "".join(quoted)
    return f"{', '.join(quoted[:-1])} and {quoted[-1]}"


# ---------------------------------------------------------------- checking the library
#
# The sizes below were measured in Chrome with the deck's own fonts and deck/project/deck.css,
# on a 1920 by 1080 slide. They are used for one check only: whether the tallest rows a
# deck could put on one slide still fit above the footer. Characters per line are on the
# careful side, so the estimate is a little tall rather than a little short.

_HEAD_LABEL_PX = 31.2  # the label line above the headline
_HEAD_GAP_PX = 20.0  # between that label and the headline
_HEADLINE_LINE_PX = 84.0
_SECTION_GAP_PX = 48.0  # between the head and the rows
_ROW_EDGES_PX = 46.0  # 22 above, 22 below, and the 2 pixel rule
_LABEL_LINE_PX = 44.0
_TEXT_LINE_PX = 40.5
_DETAIL_GAP_PX = 12.0
_DETAIL_LINE_PX = 33.6

_HEADLINE_LINE_CHARS = 44  # 1664 pixels of 84 pixel display type
_LABEL_LINE_CHARS = 28  # 520 pixels of 40 pixel display type
_FLAG_LINE_CHARS = 33  # 520 pixels of 24 pixel fixed-width capitals, spaced out by 0.04 em: exact
_TEXT_LINE_CHARS = 66  # 968 pixels of 30 pixel text type
_DETAIL_LINE_CHARS = 65  # 968 pixels of 24 pixel fixed-width type: exact, not an estimate

ROWS_ROOM_PX = 811.0
"""Height for a head and its rows: from the top padding (128) down to y 939, where the band with
the talking points and the tray begins on the stage page (`.bottom` in stage/ui-style.js). A
composed slide is only ever shown on that page, and the tray is how it is offered, so the band is
up whenever one shows. The footer line begins 45 pixels lower, at 984, and lies under the band."""


def check_library(deck: Deck) -> list[str]:
    """Problems that would make composed slides look bad or fail, as plain sentences. Empty when all is fine.

    Reported, in this order:

    - layouts: an id that is not in `LAYOUTS`; limits or kinds that reach beyond what the layout
      can draw (more than 3 big numbers or 4 rows, a least number above the most, "numbers" taking
      anything but stat blocks); an id used twice; and, when the deck has blocks, no usable layout
      that takes any kind, so some sets of blocks could never be shown;
    - blocks: an id used twice; a missing label or text; a stat whose text is longer than 9
      characters (it is set in 128 pixel type); a label over 28 characters; text over 110
      characters; detail over 90 characters; a character that cannot be sent to the page;
    - headlines: an id used twice; a missing text; a text over 44 characters; a character that
      cannot be sent to the page;
    - the block library as a whole: the tallest blocks that the "rows" layout could put on one
      slide need more height than a slide has. This one is an estimate from measured type sizes.

    The single limits do not add up to that last check: four rows that each use two lines of
    text and two lines of detail are within every limit and still do not fit on a slide.
    """
    problems: list[str] = []
    problems += _layout_problems(deck)
    problems += _block_problems(deck)
    problems += _headline_problems(deck)
    problems += _height_problems(deck)
    return problems


def _usable(layout: Layout) -> bool:
    """True when the rules can pick this layout and the composer can draw what they pick."""
    return layout.id in LAYOUTS and 1 <= layout.max_blocks and layout.min_blocks <= layout.max_blocks


def _layout_problems(deck: Deck) -> list[str]:
    problems: list[str] = []
    for layout_id in _repeated(layout.id for layout in deck.layouts):
        problems.append(f"Two layouts share the id {_name(layout_id)}. Only the first one is ever used.")
    for layout in deck.layouts:
        template = _TEMPLATES.get(layout.id) if isinstance(layout.id, str) else None
        if template is None:
            problems.append(
                f"The layout {_name(layout.id)} cannot be drawn. "
                f"The composer draws these layouts: {', '.join(LAYOUTS)}."
            )
            continue
        if layout.min_blocks > layout.max_blocks:
            problems.append(
                f"The layout {_name(layout.id)} asks for at least {layout.min_blocks} blocks and "
                f"at most {layout.max_blocks}, so no slide can use it."
            )
        if layout.max_blocks > template.max_blocks:
            problems.append(
                f"The layout {_name(layout.id)} allows up to {layout.max_blocks} blocks, "
                f"and a slide holds {template.holds} at most."
            )
        if template.kinds and tuple(layout.kinds) != template.kinds:
            problems.append(
                f"The layout {_name(layout.id)} shows the text of a block as a big number, "
                f"so it must take {_kinds(template.kinds)}."
            )
    if deck.blocks and not any(_usable(layout) and not layout.kinds for layout in deck.layouts):
        problems.append(
            "No layout takes blocks of any kind, so some sets of blocks could never be shown. "
            'Give one layout that can be drawn an empty list of kinds, as "rows" has.'
        )
    return problems


def _block_problems(deck: Deck) -> list[str]:
    problems: list[str] = []
    for block_id in _repeated(block.id for block in deck.blocks):
        problems.append(
            f"Two blocks share the id {_name(block_id)}. Only the first one can be shown, "
            "and a slide that picks both cannot be drawn."
        )
    for block in deck.blocks:
        who = f"The block {_name(block.id)}"
        if not _filled(block.label):
            problems.append(f"{who} has no label.")
        if not _filled(block.text):
            problems.append(f"{who} has no text.")
        label, text, detail = _length(block.label), _length(block.text), _length(block.detail)
        if block.kind == "stat":
            if text > MAX_STAT_CHARS:
                problems.append(
                    f"{who} is a stat, and its text is {text} characters long. "
                    f"A big number fits up to {MAX_STAT_CHARS} characters."
                )
        elif text > MAX_TEXT_CHARS:
            problems.append(
                f"{who} has a text of {text} characters. The text of a block fits up to {MAX_TEXT_CHARS} characters."
            )
        if label > MAX_LABEL_CHARS:
            problems.append(f"{who} has a label of {label} characters. A label fits up to {MAX_LABEL_CHARS} characters.")
        if detail > MAX_DETAIL_CHARS:
            problems.append(
                f"{who} has a detail of {detail} characters. A detail fits up to {MAX_DETAIL_CHARS} characters."
            )
        if any(_unsendable(value) for value in (block.label, block.text, block.detail, block.source, block.flag)):
            problems.append(f"{who} holds a character that cannot be sent to the page: half of an emoji. Type it again.")
    return problems


def _headline_problems(deck: Deck) -> list[str]:
    problems: list[str] = []
    for headline_id in _repeated(headline.id for headline in deck.headlines):
        problems.append(f"Two headlines share the id {_name(headline_id)}. Only the first one is ever shown.")
    for headline in deck.headlines:
        who = f"The headline {_name(headline.id)}"
        if not _filled(headline.text):
            problems.append(f"{who} has no text.")
        length = _length(headline.text)
        if length > MAX_HEADLINE_CHARS:
            problems.append(f"{who} is {length} characters long. A headline fits up to {MAX_HEADLINE_CHARS} characters.")
        if _unsendable(headline.text):
            problems.append(f"{who} holds a character that cannot be sent to the page: half of an emoji. Type it again.")
    return problems


def _height_problems(deck: Deck) -> list[str]:
    """The one check that looks at blocks together: do the tallest rows of the library fit on one slide?"""
    rows = next((layout for layout in deck.layouts if layout.id == "rows"), None)
    if rows is None or not _usable(rows):
        return []
    most = min(rows.max_blocks, _TEMPLATES["rows"].max_blocks)
    heights: dict[str, float] = {}
    for block in deck.blocks:
        if not rows.kinds or block.kind in rows.kinds:
            heights.setdefault(block.id, row_height(block))
    tallest = sorted(heights, key=lambda block_id: -heights[block_id])[:most]
    if len(tallest) < max(rows.min_blocks, 1):
        return []
    # Any headline can come with any blocks. Without one, the first block's label is the headline.
    titles = [headline.text for headline in deck.headlines] + [block.label for block in deck.blocks]
    head = max(head_height(title) for title in titles)
    needed = head + _SECTION_GAP_PX + sum(heights[block_id] for block_id in tallest)
    if needed <= ROWS_ROOM_PX:
        return []
    count = "blocks" if len(tallest) != 1 else "block"
    return [
        f"The {count} {_listed(tallest)} are too tall to share one slide: as rows under a headline they need "
        f"about {needed:.0f} pixels, and a slide has {ROWS_ROOM_PX:.0f}. Shorten their text or detail, "
        'or let the layout "rows" take fewer blocks.'
    ]


def row_height(block: Block) -> float:
    """About how many pixels one block takes as a row, from the measured type sizes of the deck."""
    text = _lines(block.text, _TEXT_LINE_CHARS) * _TEXT_LINE_PX
    if _filled(block.detail):
        text += _DETAIL_GAP_PX + _lines(block.detail, _DETAIL_LINE_CHARS) * _DETAIL_LINE_PX
    # A flag stands under the label, in capitals. Each of its lines is as tall as a line of the label.
    flag = _lines(block.flag.upper(), _FLAG_LINE_CHARS) if _filled(block.flag) else 0
    label = (_lines(block.label, _LABEL_LINE_CHARS) + flag) * _LABEL_LINE_PX
    return _ROW_EDGES_PX + max(label, text)


def head_height(title: str) -> float:
    """About how many pixels the head of a composed slide takes: the small label, a gap and the headline."""
    return _HEAD_LABEL_PX + _HEAD_GAP_PX + max(1, _lines(title, _HEADLINE_LINE_CHARS)) * _HEADLINE_LINE_PX


def _lines(text: Any, per_line: int) -> int:
    """How many lines a text takes in a column that holds `per_line` characters. Lines break at spaces."""
    if not isinstance(text, str):
        return 0
    lines, used = 0, 0
    for word in text.split():
        if lines == 0 or used + 1 + len(word) > per_line:
            lines += 1
            used = len(word)
        else:
            used += 1 + len(word)
    return lines


def _filled(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _length(value: Any) -> int:
    return len(value) if isinstance(value, str) else 0


def _unsendable(value: Any) -> bool:
    return isinstance(value, str) and _LONE_SURROGATE.search(value) is not None


def _repeated(ids: Any) -> list[Any]:
    """The ids that appear more than once, each one once, in the order of their second appearance."""
    seen: list[Any] = []
    twice: list[Any] = []
    for value in ids:
        if value in seen and value not in twice:
            twice.append(value)
        seen.append(value)
    return twice
