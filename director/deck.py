"""The deck loader: reads a deck folder, checks all of it and builds what the director and the stage page use.

A deck folder holds these files:

    slides.json                 the outline, written by tools/build_slides.py: one entry per slide in script
                                order, and the place on disk of every image the slides use
    talk.json                   written by hand: a topic and the talking points for every slide, the vocabulary
                                for the speech-to-text engine and the fixes for words it mishears
    blocks.json                 written by hand, optional: the blocks, headlines and layouts of composed slides
    project/deck.json           the index of the published deck: its title and its fonts
    project/deck.css            the stylesheet of the deck
    project/slides/<id>.html    one file per slide

`load_deck` reads the three files at the top and returns the `Deck` the director runs on.
`deck_page` reads slides.json and the files under project/ and returns what the stage page
needs to draw the slides.

Both check everything before they return anything, because a deck that is wrong has to fail
when the director starts and not in front of an audience. A check that fails does not stop
the others: every problem of one call is collected, and one `DeckError` lists them all, one
per line, so the author can fix them in one pass. Each line names the file, the slide, point
or block involved, and what to change.
"""

from __future__ import annotations

import difflib
import json
import re
import shlex
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .rules import COMPOSED
from .types import Block, Deck, Headline, Layout, Slide, TalkingPoint

__all__ = [
    "ASSET_URL",
    "BLOCK_KINDS",
    "CSS_URL",
    "MAX_OPTIONS",
    "DeckError",
    "deck_page",
    "json_mistake",
    "load_deck",
    "without_notes",
]

BLOCK_KINDS: tuple[str, ...] = ("stat", "fact", "caveat", "step", "code")
"""The kinds a block can have. A layout names the kinds it accepts."""

MAX_OPTIONS = 255
"""The most options one Choice question may offer, which is TypeSafe's limit. Jev picks the headline
in one Choice and the layout in another, so a deck may not hold more headlines or layouts than this."""

ASSET_URL = "/deck/"
"""Where the server publishes the deck folder. An image path from slides.json is appended to it."""

CSS_URL = "/deck/project/deck.css"
"""The address of the deck's stylesheet, as the stage page loads it."""

_ID = re.compile(r"[a-z0-9][a-z0-9-]*")
_POINT_ID = re.compile(r"[a-z0-9][a-z0-9-]*\.[a-z0-9][a-z0-9_-]*")
# Ids become part of question names, URLs and file names. The patterns are always used with
# `fullmatch`: with `match` and a `$`, an id that ends in a line break would slip through.

_BLOB = re.compile(r"/_blob/([A-Za-z0-9_-]*)")
_ASSET_KEY = re.compile(r"/_blob/[A-Za-z0-9_-]+")
_ASSET_PATH = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")
# An image path is put into HTML as it is. This alphabet needs no escaping in an attribute or in a
# CSS url(), and a path made of it cannot leave the deck folder once "." and ".." are refused.

_TALK_KEYS = ("vocabulary", "fixes", "slides")
_TALK_SLIDE_KEYS = ("topic", "listen", "points")
_POINT_KEYS = ("id", "text", "must")
_LIBRARY_KEYS = ("blocks", "headlines", "layouts")
_BLOCK_KEYS = ("id", "kind", "topic", "label", "text", "detail", "source", "flag")
_HEADLINE_KEYS = ("id", "text", "when")
_LAYOUT_KEYS = ("id", "when", "kinds", "min_blocks", "max_blocks")

_INVISIBLE = frozenset({"Cc", "Cf", "Cs", "Zs", "Zl", "Zp"})
"""Unicode categories of characters that show nothing: controls, formatting marks, spaces and line breaks."""

_UNPRINTABLE = re.compile(r"[\x00-\x1f\x7f\x85\N{LINE SEPARATOR}\N{PARAGRAPH SEPARATOR}\ud800-\udfff]")
"""Characters that would break a message into lines, or that cannot be printed at all."""

_SHORT_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t", '"': '\\"', "\\": "\\\\"}

_MAX_HINTS = 25
_HINT_OPTIONS = 200
_HINT_LENGTH = 64
# "Did you mean" compares the word with every known word. These limits keep a huge, broken file
# from turning that into minutes of work.

_PATH_LIMIT = 4096
"""How much of a folder path a message shows. No real path is longer, so a path is never cut short."""

_NOTHING: Any = object()
"""Returned in place of a parsed file when there is nothing to use: the file is absent or broken."""

_PARSER_WORDS = {
    "Expecting value": "a value is missing here, or there is one comma too many just before",
    "Expecting ',' delimiter": "a comma or a closing bracket is missing just before",
    "Expecting ':' delimiter": "a colon is missing after a key",
    "Expecting property name enclosed in double quotes": "a key in double quotes is expected here",
    "Illegal trailing comma before end of object": "there is a comma after the last entry of an object",
    "Illegal trailing comma before end of array": "there is a comma after the last item of a list",
    "Extra data": "there is more text after the end of the JSON",
    "Unterminated string starting at": "a text in double quotes is never closed",
    "Invalid control character at": "a text in double quotes holds a line break or a tab, written \\n and \\t in JSON",
    "Invalid \\escape": "a backslash is followed by a character it cannot go with (a plain backslash is written \\\\)",
}
"""The JSON reader's own words, in plainer ones. A message that is not listed is quoted as it is."""


class DeckError(ValueError):
    """The deck folder cannot be used.

    The message lists every problem that was found, one per line, and `problems` holds the same
    lines as a tuple. Each line names the file, the slide, point or block involved, and what to change.
    """

    def __init__(self, problems: str | Iterable[str]) -> None:
        lines = problems.split("\n") if isinstance(problems, str) else list(problems)
        super().__init__("\n".join(lines))
        self.problems: tuple[str, ...] = tuple(lines)


class _Problems:
    """The problems found during one call, in the order they were found."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self._hints_left = _MAX_HINTS

    def __len__(self) -> int:
        return len(self.lines)

    def add(self, line: str) -> None:
        """Note one problem. Whatever it quotes, it ends up as exactly one line that can be printed."""
        self.lines.append(_UNPRINTABLE.sub(lambda match: _code(match.group()), line))

    def hint(self, word: str, known: Iterable[str]) -> str:
        """` Did you mean "x"?` when a known word is nearly `word`, or the only one that starts like it. Else nothing.

        A wrong guess is worse than none, so the bar is high: "topik" suggests "topic", "extra" suggests nothing.
        """
        if self._hints_left <= 0 or len(word) < 3 or len(word) > _HINT_LENGTH:
            return ""
        self._hints_left -= 1
        options = [option for option in known if 3 <= len(option) <= _HINT_LENGTH][:_HINT_OPTIONS]
        close = difflib.get_close_matches(word, options, n=1, cutoff=0.75)
        if not close:
            alike = [option for option in options if option.startswith(word) or word.startswith(option)]
            close = alike if len(alike) == 1 else []
        return f" Did you mean {_quote(close[0])}?" if close else ""

    def raise_if_any(self) -> None:
        """Raise one `DeckError` that lists everything noted so far. Does nothing when all is well."""
        if self.lines:
            raise DeckError(self.lines)


# ------------------------------------------------------------------ words for messages


def _code(ch: str) -> str:
    """A character as the \\u code that JSON and Python use for it."""
    number = ord(ch)
    return f"\\u{number:04x}" if number <= 0xFFFF else f"\\U{number:08x}"


def _quote(text: str, limit: int = 60) -> str:
    """Text in double quotes, for a message. Characters that show nothing are written as codes, long text is cut."""
    shown = []
    for ch in text[:limit]:
        if ch in _SHORT_ESCAPES:
            shown.append(_SHORT_ESCAPES[ch])
        elif ch.isprintable():
            shown.append(ch)
        else:
            shown.append(_code(ch))
    quoted = '"' + "".join(shown) + '"'
    if len(text) > limit:
        quoted += f" (cut short here, it is {len(text)} characters long)"
    return quoted


def _kind(value: Any) -> str:
    """What a JSON value is, in plain words, to finish a sentence such as "but it is ..."."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        digits = repr(value)
        return f"the number {digits}" if len(digits) <= 24 else "a very long number"
    if isinstance(value, str):
        return f"the text {_quote(value)}" if value else "an empty text"
    if isinstance(value, list):
        return "a list"
    return "an object"


def _blank(text: str) -> bool:
    """True when the text shows nothing: it is empty, or holds only spaces and characters that cannot be seen."""
    return all(unicodedata.category(ch) in _INVISIBLE for ch in text)


def _listed(words: Sequence[str]) -> str:
    """Words as a list inside a sentence: `a, b and c`."""
    if len(words) < 2:
        return "".join(words)
    return ", ".join(words[:-1]) + " and " + words[-1]


def _keys(names: Sequence[str]) -> str:
    """Key names as a list inside a sentence, each in double quotes."""
    return _listed([f'"{name}"' for name in names])


def _label(noun: str, position: int, entry: Any) -> str:
    """What a list entry is called in a message: its place in the list and, when it has one, its id."""
    ident = entry.get("id") if isinstance(entry, dict) else None
    if isinstance(ident, str) and not _blank(ident):
        return f"{noun} {position + 1} ({_quote(ident)})"
    return f"{noun} {position + 1}"


def _build_command(folder: Path) -> str:
    """The command that writes slides.json and the slide files of this deck folder, ready to paste."""
    return f"`python3 tools/build_slides.py {shlex.quote(str(folder))}`"


# ----------------------------------------------------------------------- reading files


class _Object(dict[str, Any]):
    """A JSON object that also remembers which of its keys were written more than once.

    Python's JSON reader keeps the last value of a repeated key and drops the others without a
    word. In talk.json that would silently lose a slide's whole entry.
    """

    repeated: tuple[str, ...] = ()


def _object(pairs: list[tuple[str, Any]]) -> _Object:
    """Build one JSON object from its key and value pairs, noting the keys that come twice."""
    built = _Object()
    repeated: dict[str, None] = {}
    for key, value in pairs:
        if key in built:
            repeated[key] = None
        built[key] = value
    built.repeated = tuple(repeated)
    return built


class _NotANumber(ValueError):
    """The file holds NaN or Infinity, which Python's JSON reader would let through."""


def _refuse_constant(name: str) -> Any:
    raise _NotANumber(name)


def _read_text(file: Path, problems: _Problems, *, missing: str | None) -> str | None:
    """The text of a file, or None after noting why there is none.

    `missing` is the problem to note when the file does not exist. None means the file is optional.
    """
    try:
        raw = file.read_bytes()
    except FileNotFoundError:
        if missing is not None:
            problems.add(missing)
        return None
    except OSError as error:
        reason = error.strerror or type(error).__name__
        problems.add(f"{file} could not be read ({reason}). Check that it is a file and that it may be opened.")
        return None
    try:
        # "utf-8-sig" also accepts the byte order mark that some editors put at the start of a file.
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        line = raw.count(b"\n", 0, error.start) + 1
        problems.add(
            f"{file} is not saved as UTF-8 text. The first byte that does not fit is on line {line}. "
            "Save the file again as UTF-8."
        )
        return None


def _load_json(file: Path, problems: _Problems, *, how: str, optional: bool = False) -> Any:
    """Read and parse one JSON file. Returns `_NOTHING` when there is nothing to use.

    `how` says how the file is made. It follows "is missing." and "is empty." in the message.
    An optional file that does not exist is not a problem.
    """
    text = _read_text(file, problems, missing=None if optional else f"{file} is missing. {how}")
    if text is None:
        return _NOTHING
    if not text.strip():
        problems.add(f"{file} is empty. {how}")
        return _NOTHING
    try:
        data = json.loads(text, object_pairs_hook=_object, parse_constant=_refuse_constant)
    except json.JSONDecodeError as error:
        problems.add(f"{file} is not valid JSON. {json_mistake(error)}.")
        return _NOTHING
    except _NotANumber as error:
        problems.add(f"{file} is not valid JSON. It holds {error}, which is not a number JSON allows.")
        return _NOTHING
    except RecursionError:
        problems.add(f"{file} has brackets nested too deeply to be read. A deck file needs only a few levels.")
        return _NOTHING
    except ValueError:
        # The reader refuses whole numbers with thousands of digits.
        problems.add(f"{file} holds a number with too many digits to be read. Write a shorter number.")
        return _NOTHING
    _scan(file, data, problems)
    return data


def json_mistake(error: json.JSONDecodeError) -> str:
    """Where the JSON reader tripped and over what, in plain words: "Line 3, column 14: ...", without a full stop.

    A comma after the last entry is the most common slip of all, and the reader reports it
    differently from one Python version to the next: since 3.13 by name and at the comma,
    before that as a missing key or value at the bracket that follows. It is recognised here
    instead, so the message and the place are the same on every version.
    """
    comma = _trailing_comma(error.doc, error.pos)
    if comma is None:
        return f"Line {error.lineno}, column {error.colno}: {_parser_words(error)}"
    line = error.doc.count("\n", 0, comma) + 1
    column = comma - error.doc.rfind("\n", 0, comma)
    closing = error.doc[comma + 1 :].lstrip()[:1]
    what = _PARSER_WORDS[
        "Illegal trailing comma before end of object" if closing == "}" else "Illegal trailing comma before end of array"
    ]
    return f"Line {line}, column {column}: {what}"


def _trailing_comma(doc: str, pos: int) -> int | None:
    """The place of a comma that stands between the last entry and the closing bracket, or None.

    `pos` is where the reader gave up: at that comma, or at the bracket right after it.
    """
    if doc[pos : pos + 1] in ("}", "]"):
        pos = len(doc[:pos].rstrip()) - 1
    if pos < 0 or doc[pos : pos + 1] != "," or doc[pos + 1 :].lstrip()[:1] not in ("}", "]"):
        return None
    if doc[:pos].rstrip()[-1:] in ("", "{", "[", ","):
        return None  # a comma with no entry before it is another mistake, and the reader names that one
    return pos


def _parser_words(error: json.JSONDecodeError) -> str:
    """What the JSON reader tripped over, in plain words. The habits of other languages are named as such."""
    here = error.doc[error.pos : error.pos + 5]
    if here.startswith("'"):
        return "single quotes are used here, and JSON needs double quotes"
    if here.startswith(("//", "/*", "#")):
        return "a comment starts here, and JSON cannot hold comments"
    if here.startswith(("True", "False", "None")):
        return "JSON writes true, false and null, in lower case"
    return _PARSER_WORDS.get(error.msg, f'the JSON reader reports "{error.msg}"')


def _scan(file: Path, data: Any, problems: _Problems) -> None:
    """Note what is wrong in a parsed file whatever its meaning: repeated keys and characters that cannot be stored.

    The walk keeps its own stack instead of calling itself, because the JSON reader accepts
    files nested far deeper than Python functions may call each other.
    """
    stack: list[tuple[Any, Any]] = [(None, data)]
    while stack:
        trail, value = stack.pop()
        if isinstance(value, str):
            _check_characters(file, value, f"the text at {_place(trail)}", problems)
        elif isinstance(value, list):
            for position in range(len(value) - 1, -1, -1):
                stack.append(((trail, f"item {position + 1}"), value[position]))
        elif isinstance(value, dict):
            where = _place(trail)
            for key in getattr(value, "repeated", ()):
                problems.add(
                    f"{file}: the key {_quote(key)} is written more than once in {where}. "
                    "Only the last one counts and the others are lost without a word, so keep one."
                )
            for key in value:
                _check_characters(file, key, f"a key in {where}", problems)
            for key in reversed(value):
                stack.append(((trail, _quote(key)), value[key]))


def _place(trail: Any) -> str:
    """Where a value sits in a file, from the outside in: `"slides" > "why" > "topic"`."""
    steps: list[str] = []
    while trail is not None:
        trail, step = trail
        steps.append(step)
    return " > ".join(reversed(steps)) if steps else "the top level of the file"


def _check_characters(file: Path, text: str, what: str, problems: _Problems) -> None:
    """Note text that holds half of a two-part character.

    JSON can spell such a half with a \\u code and Python keeps it, but it cannot be sent to Jev
    or to the stage page: the first message that carries it would fail in the middle of the talk.
    """
    if text.isascii():
        return
    for ch in text:
        if "\ud800" <= ch <= "\udfff":
            problems.add(
                f"{file}: {what} holds half of a two-part character, written {_code(ch)}. It cannot be saved or sent. "
                "Type the character itself, for example the emoji, instead of its code."
            )
            return


# ---------------------------------------------------------------------- shared checks


def _no_unknown_keys(obj: Mapping[str, Any], allowed: Sequence[str], who: str, problems: _Problems) -> None:
    """Note every key that is not one of `allowed`, so that a misspelt key is never ignored in silence."""
    for key in obj:
        if key not in allowed:
            hint = problems.hint(key, allowed)
            problems.add(f"{who} has an unknown key {_quote(key)}.{hint} The keys it can have are {_keys(allowed)}.")


def _need_text(obj: Mapping[str, Any], key: str, who: str, advice: str, problems: _Problems) -> str | None:
    """The text under `key`, which must be there and must show something. None after noting what is wrong."""
    if key not in obj:
        problems.add(f'{who} has no "{key}". {advice}')
        return None
    value = obj[key]
    if not isinstance(value, str):
        problems.add(f'{who}: "{key}" must be text, but it is {_kind(value)}. {advice}')
        return None
    if _blank(value):
        problems.add(f'{who} has an empty "{key}". {advice}')
        return None
    return value


def _optional_text(obj: Mapping[str, Any], key: str, who: str, problems: _Problems) -> str | None:
    """The text under `key`, or "" when the key is left out. None after noting that it is not text."""
    if key not in obj:
        return ""
    value = obj[key]
    if not isinstance(value, str):
        problems.add(
            f'{who}: "{key}" must be text, but it is {_kind(value)}. Leave the key out when there is nothing to say.'
        )
        return None
    return value


def _flag(obj: Mapping[str, Any], key: str, who: str, default: bool, problems: _Problems) -> bool | None:
    """The true or false under `key`, or `default` when the key is left out. None after noting anything else."""
    if key not in obj:
        return default
    value = obj[key]
    if not isinstance(value, bool):
        problems.add(f'{who}: "{key}" must be true or false, without quotes, but it is {_kind(value)}.')
        return None
    return value


def _entries(data: Mapping[str, Any], key: str, name: str, what: str, problems: _Problems) -> list[Any]:
    """The list under `key`, or an empty one when the key is left out or, after noting it, is not a list."""
    if key not in data:
        return []
    value = data[key]
    if not isinstance(value, list):
        problems.add(f'{name}: "{key}" must be a list of {what}, but it is {_kind(value)}.')
        return []
    return value


def _read_id(
    entry: Mapping[str, Any],
    name: str,
    noun: str,
    position: int,
    seen: dict[str, int],
    problems: _Problems,
    *,
    strict: bool,
) -> str | None:
    """The id of one list entry, or None after noting what is wrong with it.

    `seen` maps every id met so far to the place of its first entry. A strict id is written in
    lower case letters, digits and dashes. Any other id only has to show something.
    """
    who = f"{name}: {noun} {position + 1}"
    rule = (
        f"A {noun} id uses lower case letters, digits and dashes, and starts with a letter or a digit."
        if strict
        else f"Give the {noun} a short id of its own."
    )
    if "id" not in entry:
        problems.add(f'{who} has no "id". {rule}')
        return None
    ident = entry["id"]
    if not isinstance(ident, str):
        problems.add(f'{who}: "id" must be text, but it is {_kind(ident)}. {rule}')
        return None
    if ident in seen:
        problems.add(
            f"{who} has the id {_quote(ident)}, which {noun} {seen[ident] + 1} already uses. "
            f"Give every {noun} its own id."
        )
        return None
    seen[ident] = position
    if strict and not _ID.fullmatch(ident):
        problems.add(f"{who}: the id {_quote(ident)} is not allowed. {rule}")
        return None
    if _blank(ident):
        problems.add(f'{who} has an empty "id". {rule}')
        return None
    return ident


# ------------------------------------------------------------------------- slides.json


@dataclass(frozen=True)
class _OutlineSlide:
    """One slide as slides.json describes it."""

    id: str
    title: str
    section: str


@dataclass(frozen=True)
class _Outline:
    """What slides.json holds."""

    file: Path
    slides: tuple[_OutlineSlide, ...]
    """The slides that passed every check, in script order. All of them, when nothing was noted."""
    ids: tuple[str, ...]
    """The ids that are allowed and belong to one slide only, in script order. talk.json needs an entry for each."""
    complete: bool
    """True when every slide has such an id. Only then can an entry in talk.json be called unknown."""
    data: Mapping[str, Any]
    """The whole file, for the parts only `deck_page` reads."""


def _read_outline(folder: Path, problems: _Problems) -> _Outline | None:
    """Read and check slides.json. Returns None when the file gives no list of slides to work with."""
    file = folder / "slides.json"
    build = _build_command(folder)
    again = f"Run {build} to write the file again."
    data = _load_json(file, problems, how=f"Run {build} to make it.")
    if data is _NOTHING:
        return None
    if not isinstance(data, dict):
        problems.add(f'{file} must hold one object with "slides" and "assets", but it holds {_kind(data)}. {again}')
        return None
    if "slides" not in data:
        problems.add(f'{file} has no "slides" list. {again}')
        return None
    raw = data["slides"]
    if not isinstance(raw, list):
        problems.add(f'{file}: "slides" must be a list with one entry per slide, but it is {_kind(raw)}. {again}')
        return None
    if not raw:
        problems.add(f"{file} has no slides, and a deck needs at least one. {again}")
        return None

    slides: list[_OutlineSlide] = []
    ids: list[str] = []
    seen: dict[str, int] = {}
    for position, entry in enumerate(raw):
        who = f"{file}: {_label('slide', position, entry)}"
        if not isinstance(entry, dict):
            problems.add(f'{who} must be an object with "id", "title" and "section", but it is {_kind(entry)}. {again}')
            continue
        before = len(problems)
        ident = _read_id(entry, str(file), "slide", position, seen, problems, strict=True)
        if ident == COMPOSED:
            problems.add(
                f'{file}: slide {position + 1} has the id "{COMPOSED}". That name stands for a slide composed '
                "during questions, so give this slide another id."
            )
            ident = None
        if ident is not None:
            ids.append(ident)
        title = _need_text(entry, "title", who, "Give the slide a title.", problems)
        section: Any = entry.get("section")
        if "section" not in entry:
            problems.add(f'{who} has no "section". Name the part of the talk it belongs to.')
        elif not isinstance(section, str):
            problems.add(f'{who}: "section" must be text, but it is {_kind(section)}.')
        if "index" in entry:
            index = entry["index"]
            # The order of the list is the order of the script. An index that says otherwise means the
            # file was edited by hand, and nobody can tell which of the two the author meant.
            if isinstance(index, bool) or not isinstance(index, int) or index != position:
                problems.add(
                    f'{who}: "index" is {_kind(index)}, but this is slide {position + 1} in the list, so its "index" '
                    f"must be {position}. The order of the list is the order of the talk. {again}"
                )
        if ident is not None and title is not None and isinstance(section, str) and len(problems) == before:
            slides.append(_OutlineSlide(id=ident, title=title, section=section))
    return _Outline(file=file, slides=tuple(slides), ids=tuple(ids), complete=len(ids) == len(raw), data=data)


# --------------------------------------------------------------------------- talk.json


@dataclass(frozen=True)
class _TalkSlide:
    """What talk.json says about one slide."""

    topic: str
    listen: bool
    points: tuple[TalkingPoint, ...]


@dataclass(frozen=True)
class _Talk:
    """What talk.json holds. Only the slides that passed every check are in `slides`."""

    vocabulary: tuple[str, ...]
    fixes: dict[str, str]
    slides: dict[str, _TalkSlide]


def _read_talk(folder: Path, outline: _Outline | None, problems: _Problems) -> _Talk | None:
    """Read and check talk.json. `outline` is None when slides.json could not be used to check the slide ids."""
    file = folder / "talk.json"
    name = str(file)
    data = _load_json(
        file,
        problems,
        how=(
            f'It is written by hand: under "slides" it gives every slide of {folder / "slides.json"} a "topic" '
            'and its talking points, and it lists the "vocabulary" and the "fixes" for misheard words.'
        ),
    )
    if data is _NOTHING:
        return None
    if not isinstance(data, dict):
        problems.add(f"{name} must hold one object with {_keys(_TALK_KEYS)}, but it holds {_kind(data)}.")
        return None
    _no_unknown_keys(data, _TALK_KEYS, name, problems)
    return _Talk(
        vocabulary=_read_vocabulary(data, name, problems),
        fixes=_read_fixes(data, name, problems),
        slides=_read_talk_slides(data, name, outline, problems),
    )


def _read_vocabulary(data: Mapping[str, Any], name: str, problems: _Problems) -> tuple[str, ...]:
    """The words the speech-to-text engine should favour: text that shows something, each word once."""
    words: list[str] = []
    seen: dict[str, int] = {}
    for position, word in enumerate(_entries(data, "vocabulary", name, "words and names", problems)):
        who = f'{name}: "vocabulary" item {position + 1}'
        if not isinstance(word, str):
            problems.add(f"{who} must be a word or a name in double quotes, but it is {_kind(word)}.")
        elif _blank(word):
            problems.add(f"{who} is empty. Write the word, or remove the item.")
        else:
            # The same word in another case, another spacing or another way of writing an accent is still
            # the same word to a speech-to-text engine.
            same = unicodedata.normalize("NFC", " ".join(word.split())).casefold()
            if same in seen:
                problems.add(
                    f"{who}, {_quote(word)}, repeats item {seen[same] + 1}. Upper and lower case do not make "
                    "it a different word, so remove one of the two."
                )
            else:
                seen[same] = position
                words.append(word)
    return tuple(words)


def _read_fixes(data: Mapping[str, Any], name: str, problems: _Problems) -> dict[str, str]:
    """The misheard words and what they stand for. A key is in lower case with single spaces between its words."""
    if "fixes" not in data:
        return {}
    raw = data["fixes"]
    if not isinstance(raw, dict):
        problems.add(
            f'{name}: "fixes" must be an object that gives the correct word for each misheard one, '
            f'such as {{"jeff": "Jev"}}, but it is {_kind(raw)}.'
        )
        return {}
    fixes: dict[str, str] = {}
    for heard, meant in raw.items():
        before = len(problems)
        if _blank(heard):
            problems.add(
                f'{name}: "fixes" has an empty key. A key is the word or phrase as it is misheard, such as "jeff".'
            )
        else:
            wanted = " ".join(heard.split()).lower()
            if heard != wanted:
                problems.add(
                    f'{name}: the "fixes" key {_quote(heard)} must be written {_quote(wanted)}. A key is in lower '
                    "case, with one space between words and none at the start or the end."
                )
        if not isinstance(meant, str):
            problems.add(
                f"{name}: the fix for {_quote(heard)} must be the correct word or phrase in double quotes, "
                f"but it is {_kind(meant)}."
            )
        elif _blank(meant):
            problems.add(
                f"{name}: the fix for {_quote(heard)} is empty. Write the correct word or phrase, or remove the fix."
            )
        elif len(problems) == before:
            fixes[heard] = meant
    return fixes


def _read_talk_slides(
    data: Mapping[str, Any], name: str, outline: _Outline | None, problems: _Problems
) -> dict[str, _TalkSlide]:
    """The entries under "slides": one for every slide of the outline, and none for a slide that is not in it."""
    if "slides" not in data:
        problems.add(f'{name} has no "slides". Add "slides" with one entry for every slide id, each with a "topic".')
        return {}
    raw = data["slides"]
    if not isinstance(raw, dict):
        problems.add(
            f'{name}: "slides" must be an object with one entry for every slide id, '
            f'such as {{"why": {{"topic": "..."}}}}, but it is {_kind(raw)}.'
        )
        return {}

    slides: dict[str, _TalkSlide] = {}
    owners: dict[str, str] = {}

    def read(slide_id: str) -> None:
        entry = _read_talk_slide(slide_id, raw[slide_id], name, owners, problems)
        if entry is not None:
            slides[slide_id] = entry

    ids = outline.ids if outline is not None else ()
    for slide_id in ids:
        if slide_id in raw:
            read(slide_id)
        else:
            problems.add(
                f'{name} has no entry for slide {_quote(slide_id)}. Add it under "slides", with at least a "topic".'
            )
    known = set(ids)
    for slide_id in raw:
        if slide_id in known:
            continue
        if outline is not None and outline.complete:
            hint = problems.hint(slide_id, ids)
            problems.add(
                f"{name} has an entry for slide {_quote(slide_id)}, but {outline.file} has no slide with that id."
                f"{hint} Rename the entry or remove it."
            )
        elif not _ID.fullmatch(slide_id) or slide_id == COMPOSED:
            # slides.json could not be read, or one of its ids has to change first. Until then nobody
            # can say which slide this entry is meant for, but this name can never be the id of one.
            problems.add(
                f"{name} has an entry for slide {_quote(slide_id)}, which cannot be the id of a slide. "
                "Rename the entry or remove it."
            )
        read(slide_id)
    return slides


def _read_talk_slide(
    slide_id: str, entry: Any, name: str, owners: dict[str, str], problems: _Problems
) -> _TalkSlide | None:
    """What talk.json says about one slide, or None after noting what is wrong with it."""
    who = f"{name}: slide {_quote(slide_id)}"
    if not isinstance(entry, dict):
        problems.add(f'{who} must be an object with a "topic", but it is {_kind(entry)}.')
        return None
    before = len(problems)
    _no_unknown_keys(entry, _TALK_SLIDE_KEYS, who, problems)
    topic = _need_text(
        entry,
        "topic",
        who,
        'Write a noun phrase that says what the slide is about, such as "what a call costs".',
        problems,
    )
    listen = _flag(entry, "listen", who, True, problems)
    points = _read_points(slide_id, entry, who, owners, problems)
    if topic is None or listen is None or len(problems) != before:
        return None
    return _TalkSlide(topic=topic, listen=listen, points=points)


def _read_points(
    slide_id: str, entry: Mapping[str, Any], who: str, owners: dict[str, str], problems: _Problems
) -> tuple[TalkingPoint, ...]:
    """The talking points of one slide. `owners` maps every point id met so far in the deck to where it was met."""
    if "points" not in entry:
        return ()
    raw = entry["points"]
    if not isinstance(raw, list):
        problems.add(
            f'{who}: "points" must be a list of talking points, but it is {_kind(raw)}. '
            "Leave the key out when the slide has none."
        )
        return ()
    points: list[TalkingPoint] = []
    for position, item in enumerate(raw):
        here = f"{who}, point {position + 1}"
        if not isinstance(item, dict):
            problems.add(f'{here} must be an object with an "id" and a "text", but it is {_kind(item)}.')
            continue
        before = len(problems)
        _no_unknown_keys(item, _POINT_KEYS, here, problems)
        place = f"point {position + 1} of slide {_quote(slide_id)}"
        ident = _read_point_id(slide_id, item, here, place, owners, problems)
        text = _need_text(
            item, "text", here, "Write one plain sentence that says what the presenter means to get across.", problems
        )
        must = _flag(item, "must", here, True, problems)
        if ident is not None and text is not None and must is not None and len(problems) == before:
            points.append(TalkingPoint(id=ident, text=text, must=must))
    return tuple(points)


def _read_point_id(
    slide_id: str, item: Mapping[str, Any], here: str, place: str, owners: dict[str, str], problems: _Problems
) -> str | None:
    """The id of one talking point: `<slide id>.<short name>`, and the only one of its name in the deck."""
    real_slide = _ID.fullmatch(slide_id) is not None
    example = f'"{slide_id}.short-name"' if real_slide else '"why.short-name"'
    if "id" not in item:
        problems.add(f'{here} has no "id". Give it an id such as {example}.')
        return None
    ident = item["id"]
    if not isinstance(ident, str):
        problems.add(f'{here}: "id" must be text such as {example}, but it is {_kind(ident)}.')
        return None
    if ident in owners:
        problems.add(
            f"{here} has the id {_quote(ident)}, which {owners[ident]} already uses. "
            "Give every talking point its own id."
        )
        return None
    owners[ident] = place
    if not _POINT_ID.fullmatch(ident):
        problems.add(
            f"{here}: the id {_quote(ident)} is not allowed. A point id is the slide id, a dot and a short name, "
            f"such as {example}. The short name uses lower case letters, digits, dashes and underscores, "
            "and starts with a letter or a digit."
        )
        return None
    # When the slide id itself is not allowed, that is the problem to fix, and it is reported where it is.
    if real_slide and not ident.startswith(slide_id + "."):
        short = ident.split(".", 1)[1]
        problems.add(
            f"{here} has the id {_quote(ident)}, but a point id starts with the id of its slide. "
            f"Write {_quote(slide_id + '.' + short)}."
        )
        return None
    return ident


# ------------------------------------------------------------------------- blocks.json


@dataclass(frozen=True)
class _Library:
    """What blocks.json holds: everything a composed slide can be built from."""

    blocks: tuple[Block, ...] = ()
    headlines: tuple[Headline, ...] = ()
    layouts: tuple[Layout, ...] = ()


def _read_library(folder: Path, problems: _Problems) -> _Library:
    """Read and check blocks.json. A deck without the file has no blocks, headlines or layouts."""
    file = folder / "blocks.json"
    name = str(file)
    data = _load_json(
        file,
        problems,
        how=f"Give it {_keys(_LIBRARY_KEYS)}, or remove the file when the deck has no blocks.",
        optional=True,
    )
    if data is _NOTHING:
        return _Library()
    if not isinstance(data, dict):
        problems.add(f"{name} must hold one object with {_keys(_LIBRARY_KEYS)}, but it holds {_kind(data)}.")
        return _Library()
    _no_unknown_keys(data, _LIBRARY_KEYS, name, problems)
    for key in ("headlines", "layouts"):
        count = len(data[key]) if isinstance(data.get(key), list) else 0
        if count > MAX_OPTIONS:
            problems.add(
                f"{name} has {count} {key}. Jev picks one of them in a single question, and one question can offer "
                f"at most {MAX_OPTIONS} options. Remove {count - MAX_OPTIONS}."
            )
    return _Library(
        blocks=_read_blocks(_entries(data, "blocks", name, "blocks", problems), name, problems),
        headlines=_read_headlines(_entries(data, "headlines", name, "headlines", problems), name, problems),
        layouts=_read_layouts(_entries(data, "layouts", name, "layouts", problems), name, problems),
    )


def _read_blocks(raw: list[Any], name: str, problems: _Problems) -> tuple[Block, ...]:
    """The blocks: small, sourced pieces of content, each of one of the five kinds."""
    blocks: list[Block] = []
    seen: dict[str, int] = {}
    for position, entry in enumerate(raw):
        who = f"{name}: {_label('block', position, entry)}"
        if not isinstance(entry, dict):
            problems.add(
                f'{who} must be an object with "id", "kind", "topic", "label" and "text", but it is {_kind(entry)}.'
            )
            continue
        before = len(problems)
        _no_unknown_keys(entry, _BLOCK_KEYS, who, problems)
        ident = _read_id(entry, name, "block", position, seen, problems, strict=True)
        kind = _read_kind(entry, who, problems)
        topic = _need_text(
            entry,
            "topic",
            who,
            "Write a noun phrase that says what a question would be about for this block to answer it.",
            problems,
        )
        label = _need_text(entry, "label", who, "Write the few words shown above the text.", problems)
        text = _need_text(entry, "text", who, "Write the words as they appear on the slide.", problems)
        detail = _optional_text(entry, "detail", who, problems)
        source = _optional_text(entry, "source", who, problems)
        flag = _optional_text(entry, "flag", who, problems)
        if (
            ident is not None
            and kind is not None
            and topic is not None
            and label is not None
            and text is not None
            and detail is not None
            and source is not None
            and flag is not None
            and len(problems) == before
        ):
            blocks.append(
                Block(id=ident, kind=kind, topic=topic, label=label, text=text, detail=detail, source=source, flag=flag)
            )
    return tuple(blocks)


def _read_kind(entry: Mapping[str, Any], who: str, problems: _Problems) -> str | None:
    """The kind of one block, or None after noting that it is missing or not one of the five."""
    kinds = f"The kinds are {_listed(BLOCK_KINDS)}."
    if "kind" not in entry:
        problems.add(f'{who} has no "kind". {kinds}')
        return None
    kind = entry["kind"]
    if isinstance(kind, str) and kind in BLOCK_KINDS:
        return kind
    hint = problems.hint(kind, BLOCK_KINDS) if isinstance(kind, str) else ""
    problems.add(f'{who}: "kind" is {_kind(kind)}, which is not a kind of block.{hint} {kinds}')
    return None


def _read_headlines(raw: list[Any], name: str, problems: _Problems) -> tuple[Headline, ...]:
    """The prepared headlines Jev can pick from for a composed slide."""
    headlines: list[Headline] = []
    seen: dict[str, int] = {}
    for position, entry in enumerate(raw):
        who = f"{name}: {_label('headline', position, entry)}"
        if not isinstance(entry, dict):
            problems.add(f'{who} must be an object with "id", "text" and "when", but it is {_kind(entry)}.')
            continue
        before = len(problems)
        _no_unknown_keys(entry, _HEADLINE_KEYS, who, problems)
        ident = _read_id(entry, name, "headline", position, seen, problems, strict=False)
        text = _need_text(entry, "text", who, "Write the headline as it appears on the slide.", problems)
        when = _need_text(entry, "when", who, "Say in plain words when this headline fits.", problems)
        if ident is not None and text is not None and when is not None and len(problems) == before:
            headlines.append(Headline(id=ident, text=text, when=when))
    return tuple(headlines)


def _read_layouts(raw: list[Any], name: str, problems: _Problems) -> tuple[Layout, ...]:
    """The layouts of composed slides: which kinds of block each one takes, and how many."""
    layouts: list[Layout] = []
    seen: dict[str, int] = {}
    for position, entry in enumerate(raw):
        who = f"{name}: {_label('layout', position, entry)}"
        if not isinstance(entry, dict):
            problems.add(
                f'{who} must be an object with "id", "when", "kinds", "min_blocks" and "max_blocks", '
                f"but it is {_kind(entry)}."
            )
            continue
        before = len(problems)
        _no_unknown_keys(entry, _LAYOUT_KEYS, who, problems)
        ident = _read_id(entry, name, "layout", position, seen, problems, strict=False)
        when = _need_text(entry, "when", who, "Say in plain words when this layout fits.", problems)
        kinds = _read_kinds(entry, who, problems)
        least = _read_count(entry, "min_blocks", who, problems)
        most = _read_count(entry, "max_blocks", who, problems)
        if least is not None and most is not None and most < least:
            problems.add(
                f'{who}: "max_blocks" is {most}, which is below "min_blocks", {least}. '
                f'Make "max_blocks" {least} or more.'
            )
        if (
            ident is not None
            and when is not None
            and kinds is not None
            and least is not None
            and most is not None
            and len(problems) == before
        ):
            layouts.append(Layout(id=ident, when=when, kinds=kinds, min_blocks=least, max_blocks=most))
    return tuple(layouts)


def _read_kinds(entry: Mapping[str, Any], who: str, problems: _Problems) -> tuple[str, ...] | None:
    """The block kinds a layout accepts. An empty list means any kind."""
    if "kinds" not in entry:
        problems.add(
            f'{who} has no "kinds". List the kinds of block the layout accepts, or write [] to accept any kind.'
        )
        return None
    raw = entry["kinds"]
    if not isinstance(raw, list):
        problems.add(
            f'{who}: "kinds" must be a list of kinds of block, but it is {_kind(raw)}. Write [] to accept any kind.'
        )
        return None
    good = True
    for kind in raw:
        if not isinstance(kind, str) or kind not in BLOCK_KINDS:
            hint = problems.hint(kind, BLOCK_KINDS) if isinstance(kind, str) else ""
            problems.add(
                f'{who}: "kinds" holds {_kind(kind)}, which is not a kind of block.{hint} '
                f"The kinds are {_listed(BLOCK_KINDS)}."
            )
            good = False
    return tuple(raw) if good else None


def _read_count(entry: Mapping[str, Any], key: str, who: str, problems: _Problems) -> int | None:
    """A number of blocks: a whole number, 1 or more. None after noting anything else."""
    if key not in entry:
        problems.add(f'{who} has no "{key}". Write a whole number, 1 or more.')
        return None
    value = entry[key]
    # bool is a subclass of int in Python, and a JSON true must never pass as a number.
    if isinstance(value, bool) or not isinstance(value, int):
        problems.add(f'{who}: "{key}" must be a whole number such as 2, but it is {_kind(value)}.')
        return None
    if value < 1:
        problems.add(f'{who}: "{key}" must be 1 or more, but it is {_kind(value)}.')
        return None
    return value


# --------------------------------------------------------------------- the stage page


@dataclass(frozen=True)
class _Assets:
    """Where the images of the published deck live in the deck folder."""

    paths: dict[str, str]
    """`/_blob/<id>` to a path inside the deck folder, for every entry that passed its checks."""
    broken: frozenset[str]
    """Keys whose entry was noted as a problem. A slide that uses one is not reported a second time."""
    usable: bool
    """False when "assets" as a whole could not be read, so nothing can be said about a single image."""


def _read_assets(outline: _Outline, problems: _Problems) -> _Assets:
    """Read and check "assets" in slides.json."""
    name = str(outline.file)
    raw = outline.data.get("assets", {})
    if not isinstance(raw, dict):
        problems.add(
            f'{name}: "assets" must be an object that gives a file path for every "/_blob/<id>", '
            f"but it is {_kind(raw)}."
        )
        return _Assets(paths={}, broken=frozenset(), usable=False)
    paths: dict[str, str] = {}
    broken: set[str] = set()
    for key, path in raw.items():
        before = len(problems)
        if not _ASSET_KEY.fullmatch(key):
            problems.add(
                f'{name}: the asset key {_quote(key)} is not allowed. A key is written "/_blob/<id>", '
                "and the id uses letters, digits, dashes and underscores."
            )
        if not isinstance(path, str):
            problems.add(
                f'{name}: the asset {_quote(key)} must give a file path such as "assets/sky.jpg", '
                f"but it is {_kind(path)}."
            )
        elif not _ASSET_PATH.fullmatch(path) or any(part in (".", "..") for part in path.split("/")):
            problems.add(
                f"{name}: the asset {_quote(key)} points to {_quote(path)}, which is not allowed. Give a path inside "
                'the deck folder such as "assets/sky.jpg". It uses letters, digits, dots, dashes and underscores, '
                "with / between folders."
            )
        elif "/_blob/" in ASSET_URL + path:
            problems.add(
                f'{name}: the asset {_quote(key)} points to {_quote(path)}, but a folder may not be called "_blob". '
                "That name marks an image that still has to be found. Rename the folder."
            )
        if len(problems) == before:
            paths[key] = path
        else:
            broken.add(key)
    return _Assets(paths=paths, broken=frozenset(broken), usable=True)


def _read_index(file: Path, problems: _Problems) -> tuple[str, list[str]]:
    """The title of the deck and the addresses of its fonts, from project/deck.json."""
    data = _load_json(
        file,
        problems,
        how=(
            "It is the index of the published deck and holds its title and its fonts. "
            "Put the file back, for example from git."
        ),
    )
    if data is _NOTHING:
        return "", []
    if not isinstance(data, dict):
        problems.add(f'{file} must hold one object with "title" and "faces", but it holds {_kind(data)}.')
        return "", []
    title = _need_text(data, "title", str(file), "Give the deck its title.", problems)

    fonts: dict[str, None] = {}
    faces = data.get("faces", {})
    if not isinstance(faces, dict):
        problems.add(f'{file}: "faces" must be an object with one entry per font, but it is {_kind(faces)}.')
        faces = {}
    for face_id, face in faces.items():
        if not isinstance(face, dict):
            problems.add(
                f'{file}: the face {_quote(face_id)} must be an object with a "family" and an "href", '
                f"but it is {_kind(face)}."
            )
            continue
        # A face without an address is a font the computer already has. There is nothing to load for it.
        href = face.get("href", "")
        if not isinstance(href, str):
            problems.add(
                f'{file}: the face {_quote(face_id)} has an "href" that is {_kind(href)}. '
                "It must be the address of a font stylesheet, in double quotes."
            )
        elif not _blank(href):
            fonts.setdefault(href)
    return title or "", list(fonts)


def _check_stylesheet(file: Path, problems: _Problems) -> None:
    """Check that the deck's stylesheet is there and that the stage page can use it as it is."""
    try:
        raw = file.read_bytes()
    except FileNotFoundError:
        problems.add(
            f"{file} is missing. It is the stylesheet of the deck, and without it the slides have no layout. "
            "Put the file back, for example from git."
        )
        return
    except OSError as error:
        reason = error.strerror or type(error).__name__
        problems.add(f"{file} could not be read ({reason}). Check that it is a file and that it may be opened.")
        return
    # The page loads the stylesheet straight from disk, so an image id in it is never replaced.
    if b"/_blob/" in raw:
        problems.add(
            f'{file} uses a "/_blob/" image. The stage page loads this file as it is and cannot find such an image. '
            "Use the image in the HTML of the slide instead."
        )


def _read_pages(folder: Path, outline: _Outline, assets: _Assets, problems: _Problems) -> list[dict[str, str]]:
    """The slides as the stage page draws them: the HTML of each one, with every image id replaced by its address."""
    slides_dir = folder / "project" / "slides"
    build = _build_command(folder)
    if not slides_dir.is_dir():
        problems.add(
            f"{slides_dir} is missing. It holds one HTML file per slide. Run {build} to write the slide files."
        )
        return []
    pages: list[dict[str, str]] = []
    used: dict[str, str] = {}
    for slide in outline.slides:
        file = slides_dir / f"{slide.id}.html"
        text = _read_text(
            file,
            problems,
            missing=(
                f"{file} is missing. Slide {_quote(slide.id)} is listed in {outline.file}, so it needs this file. "
                f"Run {build} to write the slide files again."
            ),
        )
        if text is None:
            continue
        if _blank(text):
            problems.add(
                f"{file} is empty, so slide {_quote(slide.id)} would show nothing. "
                f"Run {build} to write the slide files again."
            )
            continue
        html = _place_images(text, file, slide.id, outline.file, assets, used, problems)
        pages.append({"id": slide.id, "title": slide.title, "section": slide.section, "html": html})
    # A path that leads nowhere would show as a missing picture on stage, so every image in use is looked for.
    for key, slide_id in used.items():
        path = assets.paths[key]
        if not (folder / path).is_file():
            problems.add(
                f"{outline.file}: the asset {_quote(key)} points to {_quote(path)}, but {folder / path} does not "
                f"exist. Slide {_quote(slide_id)} uses this image, so put the file there or correct the path."
            )
    return pages


def _place_images(
    text: str, file: Path, slide_id: str, outline_file: Path, assets: _Assets, used: dict[str, str], problems: _Problems
) -> str:
    """Replace every `/_blob/<id>` in one slide's HTML by the address of its image.

    An id is the longest run of letters, digits, dashes and underscores after `/_blob/`, and it is
    looked up whole, so one id that begins like another is never replaced in its place. `used`
    collects every image that some slide needs, with the first slide that needs it.
    """
    unknown: dict[str, None] = {}

    def swap(match: re.Match[str]) -> str:
        reference = match.group(0)
        if reference in assets.paths:
            used.setdefault(reference, slide_id)
            return ASSET_URL + assets.paths[reference]
        unknown.setdefault(reference)
        return reference

    html = _BLOB.sub(swap, text)
    if assets.usable:
        for reference in unknown:
            if reference in assets.broken:
                continue
            if reference == "/_blob/":
                problems.add(
                    f'{file} has "/_blob/" with no image id after it. Write the id of the image, or remove it.'
                )
            else:
                problems.add(
                    f'{file} uses the image {_quote(reference)}, but "assets" in {outline_file} has no entry for it. '
                    "Add the entry with the path of the image file, or correct the id in the slide."
                )
    return html


# ------------------------------------------------------------------------ public


def _need_folder(folder: Path, problems: _Problems) -> None:
    """Stop at once when the deck folder itself is not there: nothing else can be checked without it."""
    # The path is shown whole. A path that is cut short cannot be checked against what was typed.
    shown = _quote(str(folder), limit=_PATH_LIMIT)
    if not folder.exists():
        problems.add(
            f"The deck folder {shown} does not exist, so there is no slides.json or talk.json to read. Check the path."
        )
    elif not folder.is_dir():
        problems.add(f"{shown} is not a folder. Give the folder that holds slides.json and talk.json.")
    problems.raise_if_any()


def load_deck(root: str | Path = "deck") -> Deck:
    """Read the deck folder `root` and build the `Deck` the director runs on.

    Slides come from slides.json, in script order, with their index, title and section. Each
    slide's topic, talking points and whether Jev listens for it come from talk.json, as do the
    vocabulary and the fixes. Blocks, headlines and layouts come from blocks.json, and a deck
    without that file has none.

    Everything is checked first. Raises `DeckError` with every problem found, one per line.
    """
    folder = Path(root)
    problems = _Problems()
    _need_folder(folder, problems)
    outline = _read_outline(folder, problems)
    talk = _read_talk(folder, outline, problems)
    library = _read_library(folder, problems)
    if problems.lines or outline is None or talk is None:
        # The second half of the test cannot be true on its own: a file that gives nothing notes why.
        raise DeckError(
            problems.lines or [f"The deck folder {_quote(str(folder), limit=_PATH_LIMIT)} could not be loaded."]
        )

    slides = []
    for index, entry in enumerate(outline.slides):
        said = talk.slides[entry.id]
        slides.append(
            Slide(
                id=entry.id,
                index=index,
                title=entry.title,
                section=entry.section,
                topic=said.topic,
                points=said.points,
                listen=said.listen,
            )
        )
    return Deck(
        slides=tuple(slides),
        blocks=library.blocks,
        headlines=library.headlines,
        layouts=library.layouts,
        vocabulary=talk.vocabulary,
        fixes=talk.fixes,
    )


def deck_page(root: str | Path = "deck") -> dict[str, Any]:
    """Read the deck folder `root` and return what the stage page needs to draw the slides.

    The result is plain JSON:

        {"title": the title of the deck, from project/deck.json,
         "css": "/deck/project/deck.css",
         "fonts": [the addresses of the font stylesheets, each one once, in the order of project/deck.json],
         "slides": [{"id", "title", "section", "html"}, ... in script order]}

    `html` is the text of project/slides/<id>.html with every `/_blob/<id>` replaced by `/deck/` and
    the path "assets" in slides.json gives for it. It still holds the speaker notes in `<aside>`.

    talk.json and blocks.json are not read. Raises `DeckError` with every problem found, one per line.
    """
    folder = Path(root)
    problems = _Problems()
    _need_folder(folder, problems)
    outline = _read_outline(folder, problems)
    assets = _read_assets(outline, problems) if outline is not None else None
    title = ""
    fonts: list[str] = []
    pages: list[dict[str, str]] = []
    project = folder / "project"
    if not project.is_dir():
        problems.add(
            f"{project} is missing. It holds the published deck: deck.json, deck.css and one HTML file per slide "
            "under slides. Put the folder back, for example from git."
        )
    else:
        title, fonts = _read_index(project / "deck.json", problems)
        _check_stylesheet(project / "deck.css", problems)
        if outline is not None and assets is not None:
            pages = _read_pages(folder, outline, assets, problems)
    problems.raise_if_any()
    return {"title": title, "css": CSS_URL, "fonts": fonts, "slides": pages}


_NOTES = re.compile(r"<aside\b[^>]*>.*?</aside\s*>", re.IGNORECASE | re.DOTALL)
"""One speaker-notes element of a slide file. The generator writes notes as a single `<aside>` without children."""


def without_notes(page: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of what `deck_page` returns with the speaker notes cut out of every slide.

    The stage page is what the room sees, and notes are the presenter's script, with remarks
    that are not meant for the room. The page hides them with a style rule, but a rule can fail
    to load. Notes that never reach the page cannot show.

    Raises `DeckError` when a slide still holds the start of an `<aside>` afterwards, which means
    its notes have no end and could not be cut out safely.
    """
    problems = _Problems()
    slides: list[dict[str, Any]] = []
    for slide in page.get("slides", ()):
        html = _NOTES.sub("", str(slide.get("html", "")))
        if re.search(r"<aside\b", html, re.IGNORECASE):
            problems.add(
                f"The slide {slide.get('id', '')!r} has speaker notes that do not end: an <aside> without </aside>. "
                "Close it in tools/build_slides.py and build the slides again."
            )
        slides.append({**slide, "html": html})
    problems.raise_if_any()
    return {**page, "slides": slides}
