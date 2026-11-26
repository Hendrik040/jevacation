"""Tests for director/protocol.py: the WebSocket messages between the stage page and the director.

The module docstring of protocol.py is the specification. The first half tests `parse`, the reader
of what the page sends: nothing a page can send may raise anything but `ProtocolError`, and whatever
is accepted has the documented shape. The second half tests the builders of what the director sends:
each returns a dictionary that is strict JSON and has exactly the fields the page reads.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Callable

import pytest
from hypothesis import given, settings as hypothesis_settings
from hypothesis import strategies as st

from director import protocol, rules
from director.config import Settings, settings_to_dict
from director.protocol import (
    AcceptComposed,
    DismissComposed,
    Hello,
    Key,
    ProtocolError,
    SetMode,
    SetPaused,
    Transcript,
    parse,
)
from director.types import ChoiceRead, ComposedOffer, Decision, Deck, Slide, TickAnswers, TickRecord, TrayItem
from tests.helpers import answers as make_answers
from tests.helpers import make_deck, make_settings

ROOT = Path(__file__).resolve().parents[2]

LONG = "word " * 20_000
"""A hundred thousand characters, far more than any real message."""

UNICODE = "Größe 日本語 🙂 é ‮right-to-left \u0000 \"quotes\" \\ </script>  "
"""Text that trips up careless encoders: accents, emoji, a control character, quotes and separators."""


def _strict(message: Any) -> Any:
    """The message after a trip through strict JSON, as the page receives it. Fails on NaN and infinity."""
    return json.loads(json.dumps(message, allow_nan=False))


def _refused(raw: Any) -> str:
    """The message of the ProtocolError that `raw` causes."""
    with pytest.raises(ProtocolError) as caught:
        parse(raw)
    text = str(caught.value)
    assert text.strip(), "a refusal must say why"
    assert "—" not in text, "error messages are written without em-dashes"
    return text


# ======================================================================== page to director: parse


def test_the_documented_examples_are_read_into_their_classes() -> None:
    assert parse('{"type": "hello", "page": "stage"}') == Hello(page="stage")
    assert parse('{"type": "transcript", "text": "...", "final": true, "utterance": 3, "source": "chrome"}') == Transcript(
        text="...", final=True, utterance=3, source="chrome"
    )
    assert parse('{"type": "key", "action": "next", "slide": "why"}') == Key(action="next", slide="why")
    assert parse('{"type": "mode", "mode": "qa"}') == SetMode(mode="qa")
    assert parse('{"type": "pause", "paused": true}') == SetPaused(paused=True)
    assert parse('{"type": "accept_composed"}') == AcceptComposed()
    assert parse('{"type": "dismiss_composed"}') == DismissComposed()


@pytest.mark.parametrize("page", protocol.PAGES)
def test_hello_accepts_every_documented_page(page: str) -> None:
    assert parse({"type": "hello", "page": page}) == Hello(page=page)


def test_the_documented_pages_sources_and_key_actions() -> None:
    assert protocol.PAGES == ("stage", "bench", "monitor")
    assert protocol.SOURCES == ("chrome", "whisper", "typed", "replay")
    assert protocol.KEY_ACTIONS == ("next", "prev", "first", "last", "goto")
    assert protocol.STATES == ("ok", "manual")


def test_hello_without_a_page_is_the_stage_page() -> None:
    assert parse({"type": "hello"}) == Hello(page="stage")


@pytest.mark.parametrize("source", protocol.SOURCES)
@pytest.mark.parametrize("final", [True, False])
def test_transcript_accepts_every_documented_source(source: str, final: bool) -> None:
    message = parse({"type": "transcript", "text": "hello there", "final": final, "utterance": 7, "source": source})
    assert message == Transcript(text="hello there", final=final, utterance=7, source=source)
    assert type(message.final) is bool and type(message.utterance) is int


def test_transcript_without_utterance_and_source_gets_the_documented_defaults() -> None:
    assert parse({"type": "transcript", "text": "hi", "final": False}) == Transcript("hi", False, 0, "chrome")


@pytest.mark.parametrize("action", protocol.KEY_ACTIONS)
def test_key_accepts_every_documented_action(action: str) -> None:
    assert parse({"type": "key", "action": action, "slide": "ex-guardrails"}) == Key(action=action, slide="ex-guardrails")


@pytest.mark.parametrize("mode", ["talk", "qa"])
def test_mode_accepts_both_modes(mode: str) -> None:
    assert parse({"type": "mode", "mode": mode}) == SetMode(mode=mode)  # type: ignore[arg-type]


@pytest.mark.parametrize("paused", [True, False])
def test_pause_accepts_true_and_false(paused: bool) -> None:
    message = parse({"type": "pause", "paused": paused})
    assert message == SetPaused(paused=paused)
    assert message.paused is paused


def test_the_same_message_reads_the_same_as_text_bytes_and_dictionary() -> None:
    data = {"type": "transcript", "text": "größer 日本 🙂", "final": True, "utterance": 2, "source": "whisper"}
    expected = Transcript("größer 日本 🙂", True, 2, "whisper")
    assert parse(data) == expected
    assert parse(json.dumps(data)) == expected
    assert parse(json.dumps(data, ensure_ascii=False)) == expected
    assert parse(json.dumps(data, ensure_ascii=False).encode("utf-8")) == expected
    assert parse("  \n" + json.dumps(data) + "\n ") == expected


def test_fields_the_reader_does_not_know_are_ignored() -> None:
    assert parse({"type": "pause", "paused": False, "extra": {"deep": [1, 2]}, "": None}) == SetPaused(False)
    assert parse({"type": "accept_composed", "slide": "why"}) == AcceptComposed()
    assert parse({"type": "dismiss_composed", "anything": [[], {}]}) == DismissComposed()


def test_parse_does_not_change_the_dictionary_it_is_given() -> None:
    data = {"type": "transcript", "text": "hello", "final": True}
    parse(data)
    assert data == {"type": "transcript", "text": "hello", "final": True}


def test_the_same_message_twice_reads_the_same_twice() -> None:
    raw = '{"type": "transcript", "text": "again", "final": false, "utterance": 4}'
    assert parse(raw) == parse(raw) == Transcript("again", False, 4, "chrome")


# ------------------------------------------------------------------------------------ transcript text


def test_an_empty_transcript_text_is_accepted() -> None:
    """An interim text replaces the one before it, so an empty one is how a recogniser takes words back."""
    assert parse({"type": "transcript", "text": "", "final": False, "utterance": 1}).text == ""


def test_transcript_text_keeps_unicode_exactly() -> None:
    assert parse(json.dumps({"type": "transcript", "text": UNICODE, "final": True})).text == UNICODE


def test_transcript_text_at_the_limit_is_accepted_and_one_more_character_is_refused() -> None:
    assert protocol.MAX_TEXT_CHARS == 4000
    at_limit = "a" * protocol.MAX_TEXT_CHARS
    assert parse({"type": "transcript", "text": at_limit, "final": True}).text == at_limit
    message = _refused({"type": "transcript", "text": at_limit + "a", "final": True})
    assert "text" in message and "4000" in message


def test_the_limit_counts_characters_not_bytes() -> None:
    emoji = "🙂" * protocol.MAX_TEXT_CHARS
    assert parse(json.dumps({"type": "transcript", "text": emoji, "final": True})).text == emoji
    _refused(json.dumps({"type": "transcript", "text": emoji + "🙂", "final": True}))


def test_a_very_long_transcript_text_is_refused_without_repeating_it() -> None:
    message = _refused({"type": "transcript", "text": LONG, "final": True})
    assert len(message) < 300, "the refusal must not carry the whole text into the log"


def test_a_text_that_cannot_be_sent_on_is_refused_or_cleaned() -> None:
    """Half of an emoji (a lone surrogate) is valid in JSON but cannot be written as UTF-8.

    The director echoes `just_said` to every page and sends it to Jev, so a text that cannot be
    encoded would make every tick fail for as long as it stays in the window.
    """
    raw = '{"type": "transcript", "text": "half an emoji \\ud83d", "final": true}'
    try:
        message = parse(raw)
    except ProtocolError:
        return
    assert isinstance(message, Transcript)
    message.text.encode("utf-8")  # raises UnicodeEncodeError when the text was accepted as it came


# ------------------------------------------------------------------------------------- missing fields


@pytest.mark.parametrize(
    ("data", "field"),
    [
        ({"type": "transcript", "final": True}, "text"),
        ({"type": "transcript", "text": "hi"}, "final"),
        ({"type": "transcript"}, "text"),
        ({"type": "key", "slide": "why"}, "action"),
        ({"type": "key", "action": "next"}, "slide"),
        ({"type": "key"}, "action"),
        ({"type": "mode"}, "mode"),
        ({"type": "pause"}, "paused"),
    ],
)
def test_a_missing_field_is_refused_and_the_refusal_names_the_message_and_the_field(data: dict, field: str) -> None:
    message = _refused(data)
    assert field in message
    assert data["type"] in message
    assert "missing" in message


@pytest.mark.parametrize("data", [{}, {"page": "stage"}, {"Type": "hello"}, {"type ": "hello"}, {"TYPE": "pause", "paused": True}])
def test_a_message_without_a_type_is_refused(data: dict) -> None:
    assert "type" in _refused(data)


@pytest.mark.parametrize("kind", [None, 1, 1.5, True, False, ["hello"], {"type": "hello"}, float("nan")])
def test_a_type_that_is_not_text_is_refused(kind: Any) -> None:
    assert "type" in _refused({"type": kind, "page": "stage"})


@pytest.mark.parametrize(
    "kind",
    ["", " ", "Hello", "HELLO", "hello ", " hello", "transcripts", "show", "tick", "status", "composed", "accept", "keys",
     "hello\u0000", "ｈｅｌｌｏ", "🙂", "x" * 10_000],
)
def test_an_unknown_type_is_refused(kind: str) -> None:
    message = _refused({"type": kind, "page": "stage", "text": "a", "final": True})
    assert "unknown" in message


def test_messages_the_director_sends_are_not_accepted_from_a_page() -> None:
    for kind in ("show", "tick", "composed", "status"):
        _refused({"type": kind})


# --------------------------------------------------------------------------------------- wrong types

NOT_TEXT = [None, 0, 1, 1.5, True, False, [], ["a"], {}, {"text": "a"}]
NOT_BOOL = [None, 0, 1, 0.0, 1.0, "true", "false", "", [], [True], {}, {"final": True}]
NOT_WHOLE = [None, True, False, 1.5, 3.0, -0.0, "3", "", [], [3], {}, float("nan"), float("inf"), float("-inf")]


@pytest.mark.parametrize("value", NOT_TEXT)
def test_transcript_text_must_be_text(value: Any) -> None:
    assert "text" in _refused({"type": "transcript", "text": value, "final": True})


@pytest.mark.parametrize("value", NOT_BOOL)
def test_transcript_final_must_be_true_or_false(value: Any) -> None:
    assert "final" in _refused({"type": "transcript", "text": "hi", "final": value})


@pytest.mark.parametrize("value", NOT_WHOLE)
def test_transcript_utterance_must_be_a_whole_number(value: Any) -> None:
    assert "utterance" in _refused({"type": "transcript", "text": "hi", "final": True, "utterance": value})


@pytest.mark.parametrize("value", [True, False])
def test_a_boolean_is_never_taken_for_an_utterance_number(value: bool) -> None:
    """In Python True == 1. A JSON `true` in a number field must be refused, not counted as utterance 1."""
    message = _refused(json.dumps({"type": "transcript", "text": "hi", "final": True, "utterance": value}))
    assert "utterance" in message and "boolean" in message


@pytest.mark.parametrize("value", [-1, -2, -(10**30)])
def test_a_negative_utterance_is_refused(value: int) -> None:
    assert "utterance" in _refused({"type": "transcript", "text": "hi", "final": True, "utterance": value})


@pytest.mark.parametrize("value", [0, 1, 2**31, 2**53, 10**30])
def test_utterance_zero_and_very_large_utterances_are_accepted(value: int) -> None:
    assert parse({"type": "transcript", "text": "hi", "final": True, "utterance": value}).utterance == value


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e400", "-1e400", "1.5", "1e2", "3.0"])
def test_numbers_that_are_not_whole_and_finite_are_refused_as_an_utterance(literal: str) -> None:
    raw = '{"type": "transcript", "text": "hi", "final": true, "utterance": ' + literal + "}"
    assert "utterance" in _refused(raw)


@pytest.mark.parametrize("value", [*NOT_TEXT, "", "Chrome", "chrome ", "microphone", "simulated", "jev"])
def test_transcript_source_must_be_one_of_the_documented_sources(value: Any) -> None:
    message = _refused({"type": "transcript", "text": "hi", "final": True, "source": value})
    assert "source" in message


def test_the_refusal_of_an_unknown_source_lists_the_sources_that_are_allowed() -> None:
    message = _refused({"type": "transcript", "text": "hi", "final": True, "source": "microphone"})
    for source in protocol.SOURCES:
        assert source in message


@pytest.mark.parametrize("value", [*NOT_TEXT, "", "Next", "next ", "forward", "back", "up", "previous"])
def test_key_action_must_be_one_of_the_documented_actions(value: Any) -> None:
    message = _refused({"type": "key", "action": value, "slide": "why"})
    assert "action" in message


@pytest.mark.parametrize("value", [*NOT_TEXT, ""])
def test_key_slide_must_be_text_that_is_not_empty(value: Any) -> None:
    assert "slide" in _refused({"type": "key", "action": "next", "slide": value})


def test_key_slide_keeps_unicode_and_is_not_checked_against_a_deck() -> None:
    assert parse({"type": "key", "action": "goto", "slide": "größe.日本-🙂"}) == Key("goto", "größe.日本-🙂")
    assert parse({"type": "key", "action": "goto", "slide": "no-such-slide"}).slide == "no-such-slide"


@pytest.mark.parametrize("value", [*NOT_TEXT, "", "Talk", "QA", "q&a", "questions", "talk ", "manual"])
def test_mode_must_be_talk_or_qa(value: Any) -> None:
    message = _refused({"type": "mode", "mode": value})
    assert "mode" in message


@pytest.mark.parametrize("value", NOT_BOOL)
def test_paused_must_be_true_or_false(value: Any) -> None:
    assert "paused" in _refused({"type": "pause", "paused": value})


@pytest.mark.parametrize("value", [None, 0, 1.5, True, [], {}, "", "Stage", "stage ", "audience", "presenter"])
def test_hello_page_must_be_one_of_the_documented_pages(value: Any) -> None:
    assert "page" in _refused({"type": "hello", "page": value})


@pytest.mark.parametrize(
    "load",
    ["", "a", "0", "load-1_b", "6f1c2a9e-0b7d-4c1e-9a55-3f2b1c0d9e8f", "p-lz3k9a-1x2y3z4a5b", "A" * 64],
)
def test_hello_takes_the_id_a_page_gave_itself(load: str) -> None:
    assert parse({"type": "hello", "page": "stage", "load": load}) == Hello(page="stage", load=load)


def test_hello_without_an_id_has_the_empty_one() -> None:
    assert parse({"type": "hello", "page": "stage"}).load == ""  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "load",
    [None, 0, 1.5, True, [], {}, ["a"], " ", "a b", "a.b", "a/b", "a\nb", "né", "ｘ", "🙂", "a\u0000", "A" * 65, "x" * 10_000],
)
def test_hello_refuses_an_id_that_is_not_a_short_plain_one(load: Any) -> None:
    assert "load" in _refused({"type": "hello", "page": "stage", "load": load})


# -------------------------------------------------------------------------------------- not an object


@pytest.mark.parametrize("raw", ["[]", '["hello"]', '"hello"', "1", "1.5", "true", "false", "null", "NaN", '[{"type": "hello"}]'])
def test_json_that_is_not_an_object_is_refused(raw: str) -> None:
    assert "object" in _refused(raw)


@pytest.mark.parametrize("raw", [None, 0, 1.5, True, [], ["type", "hello"], ("type", "hello"), {"type"}, object()])
def test_a_value_that_is_not_text_bytes_or_a_dictionary_is_refused(raw: Any) -> None:
    _refused(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "", " ", "\n", "hello", "{", "}", '{"type": "hello"', '{"type": hello}', "{'type': 'hello'}", '{"type": "hello"},',
        '{"type": "hello"} {"type": "hello"}', "undefined", "\x00", '{"type": "hel\nlo"}', '{"type": "hello", }',
        b"", b"\xff\xfe\xfa", b"\x80", b'{"type": "hello"\xff}', b"\x00\x00\x00",
    ],
)
def test_text_that_is_not_json_is_refused(raw: str | bytes) -> None:
    assert "JSON" in _refused(raw)


def test_the_same_key_twice_in_one_message_does_not_raise() -> None:
    """JSON allows it and Python keeps the last one. Either reading is fine, an exception is not."""
    assert parse('{"type": "nonsense", "type": "pause", "paused": true}') == SetPaused(True)


# -------------------------------------------------------------------------------------- nested garbage


@pytest.mark.parametrize(
    "garbage",
    [{"a": {"b": {"c": [1, [2, [3, {"d": None}]]]}}}, [[[[[]]]]], [{"type": "hello"}], {"type": {"type": "hello"}}],
)
def test_nested_garbage_in_any_field_is_refused(garbage: Any) -> None:
    for data in (
        {"type": "transcript", "text": garbage, "final": True},
        {"type": "transcript", "text": "hi", "final": garbage},
        {"type": "transcript", "text": "hi", "final": True, "utterance": garbage},
        {"type": "transcript", "text": "hi", "final": True, "source": garbage},
        {"type": "key", "action": garbage, "slide": "why"},
        {"type": "key", "action": "next", "slide": garbage},
        {"type": "mode", "mode": garbage},
        {"type": "pause", "paused": garbage},
        {"type": "hello", "page": garbage},
        {"type": garbage},
    ):
        _refused(data)
        _refused(json.dumps(data))


@pytest.mark.parametrize("depth", [50, 500])
def test_moderately_deep_nesting_in_an_ignored_field_is_harmless(depth: int) -> None:
    raw = '{"type": "pause", "paused": true, "junk": ' + "[" * depth + "]" * depth + "}"
    assert parse(raw) == SetPaused(True)


@pytest.mark.parametrize(
    "raw",
    [
        "[" * 30_000,
        "[" * 30_000 + "]" * 30_000,
        '{"type": "pause", "paused": true, "junk": ' + "[" * 30_000 + "]" * 30_000 + "}",
        '{"a":' * 10_000 + "1" + "}" * 10_000,
    ],
    ids=["open-brackets", "nested-lists", "junk-field", "nested-objects"],
)
def test_very_deep_nesting_is_refused_with_the_documented_error(raw: str) -> None:
    """Sixty kilobytes of brackets fit in one WebSocket frame. They must not raise RecursionError."""
    try:
        message = parse(raw)
    except ProtocolError:
        return
    assert message == SetPaused(True), "if the frame is read at all, it can only be the pause it carries"


def test_a_number_with_thousands_of_digits_is_refused_with_the_documented_error() -> None:
    raw = '{"type": "transcript", "text": "a", "final": true, "utterance": ' + "9" * 5000 + "}"
    _refused(raw)


# ------------------------------------------------------------------------------------ property tests

json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=True, allow_infinity=True) | st.text(max_size=20),
    lambda children: st.lists(children, max_size=4) | st.dictionaries(st.text(max_size=8), children, max_size=4),
    max_leaves=12,
)

KNOWN_TYPES = ("hello", "transcript", "key", "mode", "pause", "accept_composed", "dismiss_composed")
FIELD_NAMES = ("page", "text", "final", "utterance", "source", "action", "slide", "mode", "paused")

plausible_values = st.one_of(
    st.sampled_from([*protocol.PAGES, *protocol.SOURCES, *protocol.KEY_ACTIONS, "talk", "qa", "", "why"]),
    st.booleans(),
    st.integers(min_value=-3, max_value=5),
    st.sampled_from(["a" * 4000, "a" * 4001]),
    st.text(max_size=12),
    json_values,
)

shaped_messages = st.fixed_dictionaries(
    {"type": st.one_of(st.sampled_from(KNOWN_TYPES), st.text(max_size=12), json_values)},
    optional={name: plausible_values for name in FIELD_NAMES},
)


def _expected(data: dict[str, Any]) -> Any:
    """What the documentation says `data` is: a message, or None when it must be refused.

    Written by hand from the module docstring of protocol.py, without looking at how `parse` checks.
    """
    kind = data.get("type")
    if type(kind) is not str:
        return None
    if kind == "hello":
        page = data.get("page", "stage")
        return Hello(page) if type(page) is str and page in protocol.PAGES else None
    if kind == "transcript":
        text, final = data.get("text"), data.get("final")
        utterance, source = data.get("utterance", 0), data.get("source", "chrome")
        good = (
            type(text) is str
            and len(text) <= protocol.MAX_TEXT_CHARS
            and type(final) is bool
            and type(utterance) is int
            and utterance >= 0
            and type(source) is str
            and source in protocol.SOURCES
        )
        return Transcript(text, final, utterance, source) if good else None
    if kind == "key":
        action, slide = data.get("action"), data.get("slide")
        good = type(action) is str and action in protocol.KEY_ACTIONS and type(slide) is str and slide != ""
        return Key(action, slide) if good else None
    if kind == "mode":
        mode = data.get("mode")
        return SetMode(mode) if type(mode) is str and mode in ("talk", "qa") else None
    if kind == "pause":
        paused = data.get("paused")
        return SetPaused(paused) if type(paused) is bool else None
    if kind == "accept_composed":
        return AcceptComposed()
    if kind == "dismiss_composed":
        return DismissComposed()
    return None


def _assert_documented_shape(message: Any) -> None:
    """Whatever `parse` accepts is one of the seven classes, with fields of the documented types and values."""
    if isinstance(message, Hello):
        assert type(message.page) is str and message.page in protocol.PAGES
    elif isinstance(message, Transcript):
        assert type(message.text) is str and len(message.text) <= protocol.MAX_TEXT_CHARS
        assert type(message.final) is bool
        assert type(message.utterance) is int and message.utterance >= 0
        assert type(message.source) is str and message.source in protocol.SOURCES
    elif isinstance(message, Key):
        assert type(message.action) is str and message.action in protocol.KEY_ACTIONS
        assert type(message.slide) is str and message.slide
    elif isinstance(message, SetMode):
        assert message.mode in ("talk", "qa")
    elif isinstance(message, SetPaused):
        assert type(message.paused) is bool
    else:
        assert isinstance(message, (AcceptComposed, DismissComposed)), f"parse returned {message!r}"


def _parse_or_none(raw: Any) -> Any:
    """Parse, turning the one documented error into None. Anything else that is raised fails the test."""
    try:
        return parse(raw)
    except ProtocolError as error:
        assert str(error).strip()
        return None


@given(json_values)
def test_arbitrary_json_values_never_raise_anything_but_the_documented_error(value: Any) -> None:
    for raw in (value, json.dumps(value), json.dumps(value).encode("utf-8")):
        message = _parse_or_none(raw)
        if message is not None:
            _assert_documented_shape(message)


@given(shaped_messages)
@hypothesis_settings(max_examples=400)
def test_messages_that_look_almost_right_are_read_exactly_as_documented(data: dict[str, Any]) -> None:
    expected = _expected(data)
    for raw in (data, json.dumps(data)):
        message = _parse_or_none(raw)
        assert message == expected
        assert type(message) is type(expected)
        if message is not None:
            _assert_documented_shape(message)


@given(st.one_of(st.text(max_size=200), st.binary(max_size=200)))
def test_arbitrary_text_and_bytes_never_raise_anything_but_the_documented_error(raw: str | bytes) -> None:
    message = _parse_or_none(raw)
    if message is not None:
        _assert_documented_shape(message)


@given(st.text(max_size=protocol.MAX_TEXT_CHARS), st.booleans(), st.integers(min_value=0), st.sampled_from(protocol.SOURCES))
def test_any_valid_transcript_survives_the_trip_through_json(text: str, final: bool, utterance: int, source: str) -> None:
    raw = json.dumps({"type": "transcript", "text": text, "final": final, "utterance": utterance, "source": source})
    assert parse(raw) == Transcript(text, final, utterance, source)


# ================================================================= director to page: the builders


def _record(
    *,
    n: int = 7,
    t: float = 12.3456789,
    mode: str = "talk",
    on_screen: str = "price",
    just_said: Any = "and each call costs a few cents",
    decision: Decision | None = None,
    tray: tuple[TrayItem, ...] = (),
    latency_ms: float | None = 87.654,
    input_tokens: int | None = 512,
    simulated: bool = False,
    error: str = "",
    question_keys: tuple[str, ...] = ("still_on_topic", "started__types", "started__limits"),
) -> TickRecord:
    """A tick record with sensible values, any of which a test can replace."""
    return TickRecord(
        n=n,
        t=t,
        mode=mode,  # type: ignore[arg-type]
        on_screen=on_screen,
        state={"just_said": just_said, "on_this_slide": "earlier words"},
        question_keys=question_keys,
        answers={},
        decision=decision or Decision(action="stay", rule="stay", reason="Nothing is clear enough to change the slide."),
        tray=tray,
        latency_ms=latency_ms,
        input_tokens=input_tokens,
        simulated=simulated,
        error=error,
    )


def _tick(record: TickRecord | None = None, **overrides: Any) -> dict[str, Any]:
    """`protocol.tick` on the small test deck with default settings, any argument replaceable."""
    arguments: dict[str, Any] = {
        "deck": make_deck(),
        "settings": Settings(),
        "answers": make_answers(still=0.9, started={"types": 0.8, "limits": 0.4, "end": 0.1}),
        "streaks": {},
        "covered": (),
    }
    arguments.update(overrides)
    return protocol.tick(record or _record(), **arguments)


def _hello(**overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "deck": make_deck(),
        "settings": Settings(),
        "on_screen": "intro",
        "mode": "talk",
        "paused": False,
        "simulated": False,
        "model": "jev-latest",
        "instance": "run-one",
    }
    arguments.update(overrides)
    return protocol.hello(**arguments)


# --------------------------------------------------------------------------------------------- hello


def test_hello_has_exactly_the_documented_fields() -> None:
    message = _hello()
    assert set(message) == {
        "type", "version", "instance", "jev", "model", "mode", "paused", "on_screen", "deck_slide", "slides",
        "vocabulary", "settings", "rules",
    }
    assert message["type"] == "hello"
    assert message["version"] == protocol.VERSION == 1
    assert _strict(message) == message, "hello must hold only plain JSON values"


def test_hello_names_the_deck_slide_also_while_a_composed_slide_is_up() -> None:
    """A page that connects while a composed slide is up needs the deck slide under it for its slide keys."""
    assert _hello(on_screen="limits")["deck_slide"] == "limits"
    assert _hello(on_screen="composed", deck_slide="types")["deck_slide"] == "types"
    assert _hello(on_screen="limits", deck_slide="limits")["deck_slide"] == "limits"
    # Left out while a composed slide is up, it is the first slide of the deck: always a slide the page has.
    message = _hello(on_screen="composed")
    assert (message["on_screen"], message["deck_slide"]) == ("composed", "intro")


def test_hello_names_the_run_of_the_director_as_given() -> None:
    """A page compares this name with the one from its last connection to tell a restart from a dropped connection."""
    assert _hello()["instance"] == "run-one"
    assert _hello(instance="a1b2c3d4e5f60718")["instance"] == "a1b2c3d4e5f60718"


def test_hello_says_whether_jev_is_live_or_simulated() -> None:
    assert _hello(simulated=False)["jev"] == "live"
    assert _hello(simulated=True)["jev"] == "simulated"
    assert _hello(simulated=True, model="simulated")["model"] == "simulated"


def test_hello_carries_mode_paused_slide_and_model_as_given() -> None:
    message = _hello(mode="qa", paused=True, on_screen="limits", model="jev-größer-🙂")
    assert (message["mode"], message["paused"], message["on_screen"], message["model"]) == ("qa", True, "limits", "jev-größer-🙂")
    assert message["paused"] is True


def test_hello_lists_every_rule_id_of_the_rules_in_order() -> None:
    listed = [rule["id"] for rule in _hello()["rules"]]
    assert tuple(listed) == rules.RULE_IDS
    assert len(set(listed)) == len(listed)
    assert set(listed) == {rule.id for rule in rules.RULES} | {rules.NO_ANSWER.id, rules.STALE.id}


def test_hello_gives_every_rule_its_modes_and_its_summary() -> None:
    by_id = {rule.id: rule for rule in (*rules.RULES, rules.NO_ANSWER, rules.STALE)}
    for listed in _hello()["rules"]:
        assert set(listed) == {"id", "modes", "summary"}
        assert listed["modes"] == list(by_id[listed["id"]].modes)
        assert listed["summary"] == by_id[listed["id"]].summary
        assert listed["summary"].strip() and set(listed["modes"]) <= {"talk", "qa"} and listed["modes"]


def test_hello_outlines_every_slide_in_script_order() -> None:
    deck = make_deck()
    slides = _hello(deck=deck)["slides"]
    assert [slide["id"] for slide in slides] == [slide.id for slide in deck.slides]
    assert [slide["index"] for slide in slides] == list(range(len(deck.slides)))
    for listed, slide in zip(slides, deck.slides):
        assert set(listed) == {"id", "index", "title", "section", "listen", "points"}
        assert (listed["title"], listed["section"], listed["listen"]) == (slide.title, slide.section, slide.listen)
        assert listed["points"] == [{"id": p.id, "text": p.text, "must": p.must} for p in slide.points]
    assert slides[0]["listen"] is False
    assert [point["must"] for point in slides[1]["points"]] == [True, True, False]


def test_hello_carries_the_vocabulary_and_the_settings() -> None:
    settings = make_settings(timers={"cooldown_s": 1.5}, jev={"model": "jev-test"})
    message = _hello(settings=settings)
    assert message["vocabulary"] == ["Jev", "Noul"]
    assert message["settings"] == settings_to_dict(settings)
    assert message["settings"]["timers"]["cooldown_s"] == 1.5


def test_hello_for_a_deck_without_slides_or_vocabulary_is_still_a_message() -> None:
    message = _hello(deck=Deck(slides=()), on_screen="")
    assert message["slides"] == [] and message["vocabulary"] == []
    assert _strict(message) == message


def test_hello_carries_unicode_and_very_long_text_unchanged() -> None:
    deck = Deck(slides=(Slide("größe", 0, UNICODE, LONG, "topic"),), vocabulary=(UNICODE, ""))
    message = _hello(deck=deck, on_screen="größe")
    assert message["slides"][0]["title"] == UNICODE and message["slides"][0]["section"] == LONG
    assert json.loads(protocol.encode(message)) == message


def test_hello_holds_nothing_that_looks_like_an_api_key() -> None:
    text = protocol.encode(_hello(simulated=True)).lower()
    for word in ("api_key", "apikey", "authorization", "secret", "token\":"):
        assert word not in text


# ---------------------------------------------------------------------------------------------- show


def test_show_has_exactly_the_documented_fields() -> None:
    message = protocol.show(slide="types", cause="rule", t=3.0, rule="next_started", reason="The next slide has started.")
    assert message == {
        "type": "show", "slide": "types", "cause": "rule", "rule": "next_started",
        "reason": "The next slide has started.", "t": 3.0,
    }
    assert _strict(message) == message


@pytest.mark.parametrize("cause", ["rule", "key", "composed", "sync"])
def test_show_carries_every_documented_cause(cause: str) -> None:
    message = protocol.show(slide="types", cause=cause, t=1.0)  # type: ignore[arg-type]
    assert message["cause"] == cause
    assert (message["rule"], message["reason"]) == ("", "")
    assert "html" not in message


def test_show_carries_html_only_when_there_is_some() -> None:
    html = '<section id="composed"><h1>Größe 🙂</h1></section>'
    message = protocol.show(slide=rules.COMPOSED, cause="composed", t=5.0, html=html)
    assert message["slide"] == "composed" and message["html"] == html
    assert set(message) == {"type", "slide", "cause", "rule", "reason", "t", "html"}
    assert "html" not in protocol.show(slide="types", cause="key", t=5.0, html="")


@pytest.mark.parametrize(("t", "expected"), [(0, 0), (0.0004, 0.0), (0.0006, 0.001), (12.3456789, 12.346), (1500.0, 1500.0), (-0.5, -0.5)])
def test_show_rounds_the_time_to_milliseconds(t: float, expected: float) -> None:
    assert protocol.show(slide="types", cause="rule", t=t)["t"] == expected


def test_show_carries_empty_unicode_and_very_long_text_unchanged() -> None:
    message = protocol.show(slide="", cause="sync", t=0.0, rule="", reason="")
    assert (message["slide"], message["rule"], message["reason"]) == ("", "", "")
    message = protocol.show(slide="größe", cause="rule", t=1.0, rule="stay", reason=UNICODE + LONG, html=LONG)
    assert message["reason"] == UNICODE + LONG and message["html"] == LONG
    assert json.loads(protocol.encode(message)) == message


# ------------------------------------------------------------------------------------------- verdict


def test_verdict_sorts_a_probability_with_the_general_thresholds() -> None:
    settings = Settings()
    assert protocol.verdict(None, settings) is None
    assert protocol.verdict(1.0, settings) == "yes"
    assert protocol.verdict(0.7, settings) == "yes", "exactly at yes_above counts as yes"
    assert protocol.verdict(math.nextafter(0.7, 0.0), settings) == "unsettled"
    assert protocol.verdict(0.5, settings) == "unsettled"
    assert protocol.verdict(math.nextafter(0.3, 1.0), settings) == "unsettled"
    assert protocol.verdict(0.3, settings) == "no", "exactly at no_below counts as no"
    assert protocol.verdict(0.0, settings) == "no"


def test_verdict_follows_the_settings_it_is_given() -> None:
    settings = make_settings(thresholds={"yes_above": 0.9, "no_below": 0.1})
    assert protocol.verdict(0.8, settings) == "unsettled"
    assert protocol.verdict(0.9, settings) == "yes"
    assert protocol.verdict(0.1, settings) == "no"
    assert protocol.verdict(0.2, settings) == "unsettled"


# ---------------------------------------------------------------------------------------------- tick

TICK_FIELDS = {
    "type", "n", "t", "mode", "on_screen", "next", "just_said", "questions", "latency_ms", "input_tokens",
    "simulated", "error", "answers", "points", "decision", "tray", "hold_s", "totals",
}
ANSWER_FIELDS = {
    "still_on_topic", "still_on_topic_verdict", "handing_off", "handing_off_verdict", "asks_next",
    "asks_next_verdict", "only_previewing", "only_previewing_verdict", "started", "started_rest", "blocks", "layout", "headline",
}


def test_tick_has_exactly_the_documented_fields() -> None:
    message = _tick()
    assert set(message) == TICK_FIELDS
    assert set(message["answers"]) == ANSWER_FIELDS
    assert set(message["decision"]) == {"action", "rule", "reason", "target", "evidence"}
    assert set(message["totals"]) == {"ticks", "failed", "input_tokens", "cost_usd"}
    assert set(message["answers"]["started_rest"]) == {"count", "max"}
    assert message["type"] == "tick"
    assert _strict(message) == message, "tick must hold only plain JSON values"


def test_tick_carries_the_record_and_rounds_its_numbers() -> None:
    message = _tick(_record(n=41, t=12.3456789, latency_ms=87.654, input_tokens=512))
    assert (message["n"], message["t"], message["mode"], message["on_screen"]) == (41, 12.346, "talk", "price")
    assert message["just_said"] == "and each call costs a few cents"
    assert message["questions"] == 3
    assert message["latency_ms"] == 87.7
    assert message["input_tokens"] == 512
    assert message["error"] == ""


def test_tick_says_when_the_answers_are_simulated() -> None:
    assert _tick(_record(simulated=True))["simulated"] is True
    assert _tick(_record(simulated=False))["simulated"] is False


def test_tick_names_the_next_slide_in_talk_mode_only() -> None:
    assert _tick(_record(on_screen="price"))["next"] == "types"
    assert _tick(_record(on_screen="end"))["next"] == "", "the last slide has no next slide"
    assert _tick(_record(on_screen="price", mode="qa"))["next"] == ""
    assert _tick(_record(on_screen=rules.COMPOSED))["next"] == ""
    assert _tick(_record(on_screen="not-in-the-deck"))["next"] == ""


def test_tick_lists_started_slides_from_the_most_likely_down() -> None:
    message = _tick(
        answers=make_answers(started={"end": 0.1, "types": 0.8, "limits": 0.4}),
        streaks={"types": 2, "limits": 1},
    )
    assert message["answers"]["started"] == [
        {"slide": "types", "title": "Three Answer Types", "p": 0.8, "ticks": 2, "role": "next"},
        {"slide": "limits", "title": "Where It Fails", "p": 0.4, "ticks": 1, "role": "other"},
        {"slide": "end", "title": "Thank You", "p": 0.1, "ticks": 0, "role": "other"},
    ]
    assert message["answers"]["started_rest"] == {"count": 0, "max": None}


def test_tick_lists_equally_likely_slides_in_script_order() -> None:
    message = _tick(answers=make_answers(started={"end": 0.5, "limits": 0.5, "types": 0.5}))
    assert [entry["slide"] for entry in message["answers"]["started"]] == ["types", "limits", "end"]


def test_tick_names_only_the_top_slides_and_summarises_the_rest() -> None:
    started = {"types": 0.8, "limits": 0.4, "end": 0.12345678, "intro": 0.05}
    message = _tick(answers=make_answers(started=started), top=2)
    assert [entry["slide"] for entry in message["answers"]["started"]] == ["types", "limits"]
    assert message["answers"]["started_rest"] == {"count": 2, "max": 0.1235}
    everything = _tick(answers=make_answers(started=started), top=4)
    assert len(everything["answers"]["started"]) == 4
    assert everything["answers"]["started_rest"] == {"count": 0, "max": None}
    nothing = _tick(answers=make_answers(started=started), top=0)
    assert nothing["answers"]["started"] == []
    assert nothing["answers"]["started_rest"] == {"count": 4, "max": 0.8}


def test_tick_lists_six_slides_and_blocks_by_default() -> None:
    slides = tuple(Slide(f"s{i}", i, f"Slide {i}", "Section", "topic") for i in range(10))
    deck = Deck(slides=slides)
    started = {f"s{i}": i / 10 for i in range(1, 10)}
    message = _tick(_record(on_screen="s0"), deck=deck, answers=make_answers(started=started))
    assert [entry["slide"] for entry in message["answers"]["started"]] == ["s9", "s8", "s7", "s6", "s5", "s4"]
    assert message["answers"]["started_rest"] == {"count": 3, "max": 0.3}


def test_tick_ignores_answers_about_slides_and_blocks_that_are_not_in_the_deck() -> None:
    message = _tick(answers=make_answers(started={"ghost": 0.99, "types": 0.2}, blocks={"b-ghost": 0.99, "b-price": 0.3}))
    assert [entry["slide"] for entry in message["answers"]["started"]] == ["types"]
    assert [entry["block"] for entry in message["answers"]["blocks"]] == ["b-price"]


def test_tick_marks_no_slide_as_next_in_question_mode() -> None:
    message = _tick(_record(mode="qa"), answers=make_answers(started={"types": 0.8, "limits": 0.4}))
    assert {entry["role"] for entry in message["answers"]["started"]} == {"other"}


def test_tick_carries_the_three_single_answers_with_their_verdicts() -> None:
    message = _tick(answers=make_answers(still=0.91234567, handing_off=0.3, previewing=0.5))
    summary = message["answers"]
    assert (summary["still_on_topic"], summary["still_on_topic_verdict"]) == (0.9123, "yes")
    assert (summary["handing_off"], summary["handing_off_verdict"]) == (0.3, "no")
    assert (summary["only_previewing"], summary["only_previewing_verdict"]) == (0.5, "unsettled")


def test_tick_shows_an_answer_that_was_not_asked_as_nothing() -> None:
    summary = _tick(answers=TickAnswers())["answers"]
    assert summary == {
        "still_on_topic": None, "still_on_topic_verdict": None, "handing_off": None, "handing_off_verdict": None,
        "asks_next": None, "asks_next_verdict": None, "only_previewing": None, "only_previewing_verdict": None, "started": [], "started_rest": {"count": 0, "max": None},
        "blocks": [], "layout": None, "headline": None,
    }


def test_tick_lists_blocks_from_the_most_likely_down_with_ties_in_deck_order() -> None:
    blocks = {"b-step": 0.9, "b-price": 0.7, "b-maths": 0.7, "b-speed": 0.7, "b-count": 0.05}
    message = _tick(_record(mode="qa"), answers=make_answers(blocks=blocks), top=4)
    assert message["answers"]["blocks"] == [
        {"block": "b-step", "label": "First step", "p": 0.9},
        {"block": "b-price", "label": "Price", "p": 0.7},
        {"block": "b-speed", "label": "Speed", "p": 0.7},
        {"block": "b-maths", "label": "Maths", "p": 0.7},
    ]


def test_tick_carries_the_layout_and_headline_choices_with_their_companions() -> None:
    message = _tick(
        _record(mode="qa"),
        answers=make_answers(layout=ChoiceRead("numbers", 0.81234567, 0.9), headline=ChoiceRead("h-numbers", 0.6, None)),
    )
    assert message["answers"]["layout"] == {"choice": "numbers", "p": 0.8123, "fits": 0.9}
    assert message["answers"]["headline"] == {"choice": "h-numbers", "p": 0.6, "fits": None}


def test_tick_lists_the_talking_points_of_the_slide_on_screen() -> None:
    message = _tick(
        answers=make_answers(covered={"price.per_million": 0.61234567, "types.three": 0.9}),
        covered={"price.per_million", "types.three"},
    )
    assert message["points"] == [
        {"id": "price.per_million", "text": "The price is quoted per million input tokens.", "must": True,
         "coverage": 0.6123, "done": True},
        {"id": "price.output_free", "text": "Output tokens are free.", "must": True, "coverage": None, "done": False},
        {"id": "price.compare", "text": "A language model call costs far more.", "must": False, "coverage": None,
         "done": False},
    ]


def test_tick_has_no_talking_points_for_a_slide_without_any_or_a_composed_slide() -> None:
    assert _tick(_record(on_screen="limits"))["points"] == []
    assert _tick(_record(on_screen=rules.COMPOSED))["points"] == []
    assert _tick(_record(on_screen="not-in-the-deck"))["points"] == []


def test_tick_for_a_failed_request_has_no_answers_but_still_lists_the_points() -> None:
    record = _record(
        latency_ms=None,
        input_tokens=None,
        error="Jev did not answer within 2 seconds.",
        decision=Decision(action="stay", rule="no_answer", reason="The request to Jev failed or timed out."),
    )
    message = _tick(record, answers=None, covered=("price.output_free",), failed=3, ticks=10)
    assert message["answers"] is None
    assert message["latency_ms"] is None and message["input_tokens"] is None
    assert message["error"] == "Jev did not answer within 2 seconds."
    assert [(point["id"], point["coverage"], point["done"]) for point in message["points"]] == [
        ("price.per_million", None, False), ("price.output_free", None, True), ("price.compare", None, False),
    ]
    assert message["decision"]["rule"] == "no_answer"
    assert message["totals"]["failed"] == 3
    assert _strict(message) == message


def test_tick_carries_the_decision_with_rounded_evidence() -> None:
    decision = Decision(
        action="advance",
        rule="next_started",
        reason="The next slide has started.",
        target="types",
        evidence={"started": 0.81234567, "ticks": 2, "needed": 0.7},
    )
    message = _tick(_record(decision=decision))
    assert message["decision"] == {
        "action": "advance", "rule": "next_started", "reason": "The next slide has started.", "target": "types",
        "evidence": {"started": 0.8123, "ticks": 2.0, "needed": 0.7},
    }


def test_tick_shows_a_decision_without_a_target_as_nothing() -> None:
    assert _tick()["decision"]["target"] is None
    assert _tick()["decision"]["evidence"] == {}


def test_tick_carries_the_tray_in_order() -> None:
    tray = (
        TrayItem("current", "price", "What It Costs", None),
        TrayItem("next", "types", "Three Answer Types", 0.81234567),
        TrayItem("composed", "composed", "The Numbers", 0.9),
    )
    assert _tick(_record(tray=tray))["tray"] == [
        {"slot": "current", "slide": "price", "title": "What It Costs", "score": None},
        {"slot": "next", "slide": "types", "title": "Three Answer Types", "score": 0.8123},
        {"slot": "composed", "slide": "composed", "title": "The Numbers", "score": 0.9},
    ]
    assert _tick()["tray"] == []


@pytest.mark.parametrize(("hold", "expected"), [(0.0, 0.0), (-3.0, 0.0), (-0.0, 0.0), (4.567, 4.57), (10, 10.0), (0.004, 0.0)])
def test_tick_never_shows_a_negative_hold(hold: float, expected: float) -> None:
    assert _tick(hold_s=hold)["hold_s"] == expected


def test_tick_totals_carry_the_counts_and_the_estimated_cost() -> None:
    message = _tick(ticks=1200, failed=3, input_tokens=2_500_000)
    assert message["totals"] == {"ticks": 1200, "failed": 3, "input_tokens": 2_500_000, "cost_usd": 0.105}
    assert _tick()["totals"] == {"ticks": 0, "failed": 0, "input_tokens": 0, "cost_usd": 0.0}
    cheap = _tick(input_tokens=1_000_000, settings=make_settings(jev={"price_per_million_input_tokens_usd": 0.0}))
    assert cheap["totals"]["cost_usd"] == 0.0


def test_tick_counts_the_questions_that_were_asked() -> None:
    assert _tick(_record(question_keys=()))["questions"] == 0
    assert _tick(_record(question_keys=tuple(f"started__s{i}" for i in range(40))))["questions"] == 40


@pytest.mark.parametrize("just_said", ["", UNICODE, LONG])
def test_tick_carries_what_was_just_said_unchanged(just_said: str) -> None:
    message = _tick(_record(just_said=just_said))
    assert message["just_said"] == just_said
    assert json.loads(protocol.encode(message))["just_said"] == just_said


def test_tick_shows_a_state_without_just_said_as_empty_text() -> None:
    record = _record()
    bare = TickRecord(
        n=1, t=0.0, mode="talk", on_screen="price", state={}, question_keys=(), answers={}, decision=record.decision, tray=()
    )
    assert _tick(bare)["just_said"] == ""


def test_tick_rounds_probabilities_to_four_places() -> None:
    message = _tick(answers=make_answers(still=0.123456789, started={"types": 0.99995, "limits": 0.00004}))
    assert message["answers"]["still_on_topic"] == 0.1235
    assert [entry["p"] for entry in message["answers"]["started"]] == [1.0, 0.0]


def test_tick_does_not_change_what_it_is_given() -> None:
    answers = make_answers(still=0.9, started={"types": 0.8})
    streaks = {"types": 2}
    covered = {"price.per_million"}
    _tick(answers=answers, streaks=streaks, covered=covered)
    assert answers == make_answers(still=0.9, started={"types": 0.8})
    assert streaks == {"types": 2} and covered == {"price.per_million"}


# ------------------------------------------------------------------------------------------ composed


def test_composed_with_no_offer_says_the_tray_slot_is_empty() -> None:
    assert protocol.composed(None) == {"type": "composed", "offer": None}
    assert protocol.composed(None, title="ignored", html="<section></section>", expires_in_s=9.0) == {
        "type": "composed", "offer": None,
    }


def test_composed_with_an_offer_has_exactly_the_documented_fields() -> None:
    offer = ComposedOffer(blocks=("b-price", "b-speed"), layout="numbers", headline="h-numbers", made_at=31.0)
    html = '<section id="composed"><h1>The Numbers</h1></section>'
    message = protocol.composed(offer, title="The Numbers", html=html, expires_in_s=44.96)
    assert message == {
        "type": "composed",
        "offer": {
            "slide": "composed", "title": "The Numbers", "layout": "numbers", "headline": "h-numbers",
            "blocks": ["b-price", "b-speed"], "html": html, "expires_in_s": 45.0,
        },
    }
    assert _strict(message) == message


def test_composed_uses_the_id_the_rules_reserve_for_a_composed_slide() -> None:
    offer = ComposedOffer(blocks=("b-price",), layout="rows", headline="", made_at=0.0)
    assert protocol.composed(offer)["offer"]["slide"] == rules.COMPOSED


def test_composed_without_a_headline_or_blocks_is_still_a_message() -> None:
    message = protocol.composed(ComposedOffer(blocks=(), layout="rows", headline="", made_at=0.0))
    assert message["offer"] == {
        "slide": "composed", "title": "", "layout": "rows", "headline": "", "blocks": [], "html": "", "expires_in_s": 0.0,
    }


@pytest.mark.parametrize(("left", "expected"), [(-5.0, 0.0), (0.0, 0.0), (0.04, 0.0), (0.06, 0.1), (45, 45.0), (12.34, 12.3)])
def test_composed_never_shows_a_negative_time_left(left: float, expected: float) -> None:
    offer = ComposedOffer(blocks=("b-price",), layout="rows", headline="", made_at=0.0)
    assert protocol.composed(offer, expires_in_s=left)["offer"]["expires_in_s"] == expected


def test_composed_carries_unicode_and_very_long_text_unchanged() -> None:
    offer = ComposedOffer(blocks=("größe", "日本"), layout="rows", headline="h-🙂", made_at=0.0)
    message = protocol.composed(offer, title=UNICODE, html=LONG)
    assert message["offer"]["title"] == UNICODE and message["offer"]["html"] == LONG
    assert message["offer"]["blocks"] == ["größe", "日本"]
    assert json.loads(protocol.encode(message)) == message


# -------------------------------------------------------------------------------------------- status


@pytest.mark.parametrize("state", protocol.STATES)
@pytest.mark.parametrize("mode", ["talk", "qa"])
@pytest.mark.parametrize("paused", [True, False])
def test_status_has_exactly_the_documented_fields(state: str, mode: str, paused: bool) -> None:
    message = protocol.status(state=state, mode=mode, paused=paused)  # type: ignore[arg-type]
    assert message == {"type": "status", "state": state, "mode": mode, "paused": paused, "detail": "", "errors": 0}
    assert _strict(message) == message


def test_status_carries_the_detail_and_the_error_count() -> None:
    message = protocol.status(state="manual", mode="talk", paused=False, detail=UNICODE + LONG, errors=5)
    assert message["detail"] == UNICODE + LONG and message["errors"] == 5
    assert json.loads(protocol.encode(message)) == message


@pytest.mark.parametrize("state", ["", "OK", "Manual", "error", "paused", "simulated", None, 1, True])
def test_status_refuses_a_state_it_does_not_know(state: Any) -> None:
    with pytest.raises(ValueError) as caught:
        protocol.status(state=state, mode="talk", paused=False)
    assert "state" in str(caught.value)
    assert not isinstance(caught.value, ProtocolError), "ProtocolError is for what the page sends"


# -------------------------------------------------------------------------------------------- encode


def test_encode_writes_compact_json_and_keeps_unicode_readable() -> None:
    assert protocol.encode({"type": "status", "detail": "Größe 🙂", "errors": 0}) == '{"type":"status","detail":"Größe 🙂","errors":0}'


def test_encode_can_be_read_back_by_any_json_reader() -> None:
    for message in (
        _hello(simulated=True),
        _tick(),
        protocol.show(slide="types", cause="rule", t=3.0, reason=UNICODE),
        protocol.composed(ComposedOffer(("b-price",), "rows", "", 0.0), title=UNICODE),
        protocol.composed(None),
        protocol.status(state="manual", mode="qa", paused=True, detail=UNICODE, errors=5),
    ):
        text = protocol.encode(message)
        assert isinstance(text, str) and "\n" not in text
        assert json.loads(text) == message
        text.encode("utf-8")


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_encode_refuses_numbers_a_browser_cannot_read(value: float) -> None:
    """`NaN` and `Infinity` are not JSON. `JSON.parse` in the page would throw on them."""
    with pytest.raises(ValueError):
        protocol.encode({"type": "show", "t": value})


NON_FINITE_SITES: dict[str, Callable[[float], dict[str, Any]]] = {
    "show: t": lambda x: protocol.show(slide="types", cause="rule", t=x),
    "tick: the record's t": lambda x: _tick(_record(t=x)),
    "tick: the record's latency_ms": lambda x: _tick(_record(latency_ms=x)),
    "tick: still_on_topic": lambda x: _tick(answers=make_answers(still=x)),
    "tick: handing_off": lambda x: _tick(answers=make_answers(handing_off=x)),
    "tick: a slide's started": lambda x: _tick(answers=make_answers(started={"types": x, "limits": 0.4})),
    "tick: a point's coverage": lambda x: _tick(answers=make_answers(covered={"price.per_million": x})),
    "tick: a block's probability": lambda x: _tick(answers=make_answers(blocks={"b-price": x})),
    "tick: a choice's probability": lambda x: _tick(answers=make_answers(layout=ChoiceRead("rows", x, 0.9))),
    "tick: a choice's companion": lambda x: _tick(answers=make_answers(layout=ChoiceRead("rows", 0.9, x))),
    "tick: a number in the evidence": lambda x: _tick(
        _record(decision=Decision(action="stay", rule="stay", reason="Stay.", evidence={"started": x}))
    ),
    "tick: a tray score": lambda x: _tick(_record(tray=(TrayItem("next", "types", "Three Answer Types", x),))),
    "tick: hold_s": lambda x: _tick(hold_s=x),
    "composed: expires_in_s": lambda x: protocol.composed(ComposedOffer(("b-price",), "rows", "", 0.0), expires_in_s=x),
}


def test_no_builder_lets_nan_or_infinity_into_a_message() -> None:
    """A number that is not finite must be refused by the builder or shown as nothing (null).

    Today such a number passes through and `encode` then refuses the whole message, so one bad
    number from any source would silence every tick message to the page.
    """
    leaks: list[str] = []
    for site, build in NON_FINITE_SITES.items():
        for value in (float("nan"), float("inf"), float("-inf")):
            try:
                message = build(value)
            except ValueError:
                continue  # the builder itself said no, which is a clear answer
            try:
                protocol.encode(message)
            except ValueError:
                leaks.append(f"{site} = {value}")
    assert leaks == [], "these inputs give a message that cannot be sent: " + "; ".join(leaks)


# ------------------------------------------------------------------- the page and the director agree


def _constant_in_page(file: str, name: str) -> int:
    """The whole number a script of the stage page declares as `export const <name> = <number>;`."""
    source = (ROOT / "stage" / file).read_text(encoding="utf-8")
    found = re.search(rf"export const {name} = (\d+);", source)
    assert found, f"stage/{file} does not declare {name}"
    return int(found.group(1))


def test_the_page_speaks_the_same_protocol_version_as_the_director() -> None:
    assert _constant_in_page("stage.js", "PROTOCOL_VERSION") == protocol.VERSION


def test_the_page_clips_transcript_text_at_the_limit_the_director_enforces() -> None:
    assert _constant_in_page("ui-format.js", "MAX_TEXT_CHARS") == protocol.MAX_TEXT_CHARS


# ------------------------------------------------------------ what a page sends, at the edges


def test_a_message_longer_than_the_limit_is_refused_before_it_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """A huge message is refused by its length, so the JSON reader never builds it (and never runs out of memory)."""
    raw = '{"type": "pause", "paused": true, "junk": "' + "x" * protocol.MAX_MESSAGE_BYTES + '"}'

    def must_not_be_called(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the JSON reader was called for a message over the limit")

    monkeypatch.setattr(protocol.json, "loads", must_not_be_called)
    for message in (raw, raw.encode("utf-8")):
        text = _refused(message)
        assert len(text) < 300 and str(protocol.MAX_MESSAGE_BYTES) in text


def test_a_message_just_under_the_limit_is_read() -> None:
    head = '{"type": "pause", "paused": true, "junk": "'
    raw = head + "x" * (protocol.MAX_MESSAGE_BYTES - len(head) - 2) + '"}'
    assert len(raw) == protocol.MAX_MESSAGE_BYTES
    assert parse(raw) == SetPaused(True)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"type": "transcript", "text": "a \\ude42 b", "final": true}', "a � b"),
        ('{"type": "transcript", "text": "\\ud83d\\ude42 ok", "final": true}', "\U0001f642 ok"),
        ('{"type": "transcript", "text": "\\ude42\\ud83d", "final": true}', "��"),
    ],
)
def test_lone_surrogates_become_the_replacement_character_and_pairs_stay_whole(raw: str, expected: str) -> None:
    message = parse(raw)
    assert isinstance(message, Transcript) and message.text == expected
    message.text.encode("utf-8")


def test_a_surrogate_pair_handed_over_as_two_code_points_is_joined() -> None:
    message = parse({"type": "transcript", "text": "🙂", "final": True})
    assert isinstance(message, Transcript) and message.text == "\U0001f642"


def test_every_text_a_page_sends_can_be_written_as_utf8() -> None:
    key = parse('{"type": "key", "action": "goto", "slide": "why\\ud83d"}')
    assert isinstance(key, Key) and key.slide == "why�"
    key.slide.encode("utf-8")
    # A value that must be one of a few words is refused, and the refusal itself can be logged.
    for raw in (
        '{"type": "transcript", "text": "a", "final": true, "source": "chrome\\ud83d"}',
        '{"type": "mode", "mode": "qa\\ud83d"}',
        '{"type": "key", "action": "next\\ud83d", "slide": "why"}',
        '{"type": "hello", "page": "stage\\ud83d"}',
    ):
        _refused(raw).encode("utf-8")


@pytest.mark.parametrize(
    "data",
    [
        {"type": "x" * 50_000},
        {"type": "mode", "mode": "x" * 50_000},
        {"type": "transcript", "text": "a", "final": True, "source": "x" * 50_000},
        {"type": "key", "action": "x" * 50_000, "slide": "why"},
    ],
)
def test_a_refusal_never_repeats_a_long_value_in_full(data: dict[str, Any]) -> None:
    assert len(_refused(data)) < 300


def test_parse_raises_only_the_documented_error_when_reading_the_mapping_fails() -> None:
    class Broken(dict):  # type: ignore[type-arg]
        def get(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("a mapping that cannot be read")

    _refused(Broken(type="pause", paused=True))


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_verdict_of_a_number_that_is_not_finite_is_none(value: float) -> None:
    assert protocol.verdict(value, make_settings()) is None


def test_a_slide_whose_started_is_not_a_number_ranks_last_and_shows_as_null() -> None:
    message = _tick(answers=make_answers(started={"types": float("nan"), "limits": 0.4}))
    started = message["answers"]["started"]
    assert [row["slide"] for row in started][:2] == ["limits", "types"]
    assert started[1]["p"] is None
    assert _strict(message) == message
