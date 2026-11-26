"""Tests for director/keys.py (the names of the questions) and director/types.py (the shared types).

Question names tie three modules together: the question builder, the answer reader and the
simulated client all rely on a name leading back to exactly one kind and one id. The shared
types cross every module boundary, so their defaults and their few methods are pinned here.
"""

from __future__ import annotations

import dataclasses
import inspect
import typing

import pytest
from hypothesis import given
from hypothesis import strategies as st

from director import keys, protocol, types
from director.types import (
    Block,
    ChoiceRead,
    ComposedOffer,
    Decision,
    Deck,
    Headline,
    JevError,
    JevResult,
    Layout,
    Slide,
    TalkingPoint,
    TickAnswers,
    TickRecord,
    TranscriptEvent,
    TrayItem,
    as_seq,
)
from tests.helpers import SLIDE_IDS, make_deck

BUILDERS = {"started": keys.started_key, "covered": keys.covered_key, "about": keys.about_key}

ids = st.text(min_size=1, max_size=40)
"""Any id that is not empty: dots, dashes, underscores, spaces, unicode and control characters included."""

awkward_ids = st.sampled_from(
    [
        "why", "ex-guardrails.threshold", "a.b.c", "a-b-c", "a__b", "__", "_", "__x", "x__", "started__why",
        "covered__", "about__about__", "still_on_topic", "layout", "layout_fits", "headline", "Größe", "日本語",
        "🙂", "é", " ", "a b", "a\nb", "\x00", "0", "-", ".", "x" * 5000,
    ]
)


# ------------------------------------------------------------------------------------- question names


def test_the_single_question_names_are_the_documented_ones() -> None:
    assert keys.SINGLE == (
        "still_on_topic", "handing_off", "asks_next", "only_previewing", "layout", "layout_fits", "headline", "headline_fits",
    )
    assert keys.SINGLE == (
        keys.STILL_ON_TOPIC, keys.HANDING_OFF, keys.ASKS_NEXT, keys.ONLY_PREVIEWING,
        keys.LAYOUT, keys.LAYOUT_FITS, keys.HEADLINE, keys.HEADLINE_FITS,
    )
    assert len(set(keys.SINGLE)) == len(keys.SINGLE)


def test_the_prefixes_are_the_documented_ones() -> None:
    assert keys.PREFIXES == {"started": "started__", "covered": "covered__", "about": "about__"}
    assert (keys.STARTED, keys.COVERED, keys.ABOUT) == ("started__", "covered__", "about__")
    assert set(keys.PREFIXES) == set(BUILDERS)


def test_no_prefix_can_be_mistaken_for_another_or_for_a_single_name() -> None:
    prefixes = list(keys.PREFIXES.values())
    for one in prefixes:
        for other in prefixes:
            assert one == other or not one.startswith(other)
        for single in keys.SINGLE:
            assert not single.startswith(one)
    assert not set(keys.PREFIXES) & set(keys.SINGLE), "a kind and a single question share a name"


def test_the_documented_examples_of_parse_key() -> None:
    assert keys.parse_key("started__why") == ("started", "why")
    assert keys.parse_key("still_on_topic") == ("still_on_topic", "")
    assert keys.parse_key("something else") == ("", "")


@pytest.mark.parametrize("name", keys.SINGLE)
def test_a_single_question_parses_to_itself_with_no_id(name: str) -> None:
    assert keys.parse_key(name) == (name, "")


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("started__ex-guardrails", ("started", "ex-guardrails")),
        ("covered__ex-guardrails.threshold", ("covered", "ex-guardrails.threshold")),
        ("about__b-price", ("about", "b-price")),
        ("started__a__b", ("started", "a__b")),
        ("started__started__x", ("started", "started__x")),
        ("about__covered__x", ("about", "covered__x")),
        ("started___", ("started", "_")),
        ("covered__ ", ("covered", " ")),
    ],
)
def test_a_prefixed_name_splits_at_the_first_prefix_only(key: str, expected: tuple[str, str]) -> None:
    assert keys.parse_key(key) == expected


@pytest.mark.parametrize(
    "key",
    [
        "", " ", "started__", "covered__", "about__", "started", "started_", "started_why", "Started__why",
        "STARTED__why", " started__why", "xstarted__why", "still_on_topic ", "Still_on_topic", "still_on_topic__x",
        "layout__rows", "unknown__why", "__why", "why",
    ],
)
def test_anything_that_is_not_a_question_name_parses_to_nothing(key: str) -> None:
    assert keys.parse_key(key) == ("", "")


@pytest.mark.parametrize("kind", sorted(BUILDERS))
def test_a_builder_puts_its_prefix_before_the_id(kind: str) -> None:
    assert BUILDERS[kind]("why") == f"{kind}__why"
    assert BUILDERS[kind]("why").startswith(keys.PREFIXES[kind])


@pytest.mark.parametrize("kind", sorted(BUILDERS))
def test_an_empty_id_gives_a_name_that_parses_to_nothing(kind: str) -> None:
    """An empty id is not allowed in a deck. If one slips through, its question is not read as anyone's."""
    assert keys.parse_key(BUILDERS[kind]("")) == ("", "")


@given(kind=st.sampled_from(sorted(BUILDERS)), ident=st.one_of(ids, awkward_ids))
def test_build_then_parse_gives_back_the_kind_and_the_id(kind: str, ident: str) -> None:
    key = BUILDERS[kind](ident)
    assert isinstance(key, str)
    assert keys.parse_key(key) == (kind, ident)


@given(
    one=st.sampled_from(sorted(BUILDERS)),
    other=st.sampled_from(sorted(BUILDERS)),
    a=st.one_of(ids, awkward_ids),
    b=st.one_of(ids, awkward_ids),
)
def test_names_for_different_things_never_collide(one: str, other: str, a: str, b: str) -> None:
    first, second = BUILDERS[one](a), BUILDERS[other](b)
    if (one, a) == (other, b):
        assert first == second
    else:
        assert first != second


@given(kind=st.sampled_from(sorted(BUILDERS)), ident=st.one_of(ids, awkward_ids))
def test_a_built_name_is_never_one_of_the_single_questions(kind: str, ident: str) -> None:
    assert BUILDERS[kind](ident) not in keys.SINGLE


@given(key=st.one_of(st.text(max_size=60), awkward_ids, st.sampled_from(keys.SINGLE)))
def test_parse_key_takes_any_text_and_what_it_recognises_can_be_built_again(key: str) -> None:
    kind, ident = keys.parse_key(key)
    if kind in BUILDERS:
        assert ident != ""
        assert BUILDERS[kind](ident) == key
    elif kind:
        assert kind in keys.SINGLE and kind == key and ident == ""
    else:
        assert ident == ""
        assert key not in keys.SINGLE


def test_the_five_score_levels_are_the_cookbooks_words_in_rising_order() -> None:
    assert keys.SCORE_LEVELS == (
        "Not mentioned at all",
        "Briefly or indirectly mentioned",
        "Mentioned directly",
        "Mostly covered",
        "Covered well and with useful detail",
    )
    assert isinstance(keys.SCORE_LEVELS, tuple)
    assert len(set(keys.SCORE_LEVELS)) == 5
    assert all(level == level.strip() and level for level in keys.SCORE_LEVELS)


def test_the_top_level_is_four_because_levels_count_from_zero() -> None:
    assert keys.TOP_LEVEL == 4
    assert keys.TOP_LEVEL == len(keys.SCORE_LEVELS) - 1


# ---------------------------------------------------------------------------------- frozen dataclasses


def _dataclasses_of(module: object) -> list[type]:
    return [
        member
        for _, member in inspect.getmembers(module, inspect.isclass)
        if dataclasses.is_dataclass(member) and member.__module__ == module.__name__  # type: ignore[attr-defined]
    ]


def test_every_shared_type_is_a_frozen_dataclass() -> None:
    found = _dataclasses_of(types)
    names = {kind.__name__ for kind in found}
    assert names == {
        "TalkingPoint", "Slide", "Block", "Headline", "Layout", "Deck", "TranscriptEvent", "JevResult",
        "ChoiceRead", "TickAnswers", "ComposedOffer", "Decision", "TrayItem", "TickRecord",
    }
    for kind in found:
        assert kind.__dataclass_params__.frozen, f"{kind.__name__} is not frozen"  # type: ignore[attr-defined]


def test_every_message_from_the_page_is_a_frozen_dataclass() -> None:
    found = _dataclasses_of(protocol)
    assert {kind.__name__ for kind in found} == {
        "Hello", "Transcript", "Key", "SetMode", "SetPaused", "AcceptComposed", "DismissComposed",
    }
    for kind in found:
        assert kind.__dataclass_params__.frozen, f"{kind.__name__} is not frozen"  # type: ignore[attr-defined]


def _examples() -> list[object]:
    offer = ComposedOffer(blocks=("b-price", "b-speed"), layout="numbers", headline="h-numbers", made_at=3.0)
    decision = Decision(action="stay", rule="stay", reason="Nothing is clear enough.")
    return [
        TalkingPoint("price.per_million", "The price is quoted per million input tokens."),
        Slide("price", 1, "What It Costs", "Basics", "what a call costs"),
        Block("b-price", "stat", "the price of a call", "Price", "$0.04"),
        Headline("h-numbers", "The Numbers", "the question asks for figures"),
        Layout("numbers", "two or three figures", ("stat",), 2, 3),
        make_deck(),
        TranscriptEvent("hello", True, 1.0),
        JevResult(answers={}, latency_ms=12.0),
        ChoiceRead("rows", 0.8, 0.9),
        TickAnswers(),
        offer,
        decision,
        TrayItem("current", "price", "What It Costs", None),
        TickRecord(n=1, t=0.4, mode="talk", on_screen="price", state={}, question_keys=(), answers={}, decision=decision, tray=()),
        protocol.Hello("stage"),
        protocol.Transcript("hello", True, 0, "chrome"),
        protocol.Key("next", "price"),
        protocol.SetMode("qa"),
        protocol.SetPaused(True),
    ]


@pytest.mark.parametrize("example", _examples(), ids=lambda example: type(example).__name__)
def test_no_field_of_a_frozen_type_can_be_changed_or_deleted(example: object) -> None:
    for field in dataclasses.fields(example):  # type: ignore[arg-type]
        before = getattr(example, field.name)
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(example, field.name, before)
        with pytest.raises(dataclasses.FrozenInstanceError):
            delattr(example, field.name)
        assert getattr(example, field.name) is before
    with pytest.raises(dataclasses.FrozenInstanceError):
        example.brand_new_field = 1  # type: ignore[attr-defined]


def test_equal_values_make_equal_objects() -> None:
    assert TalkingPoint("a.b", "text") == TalkingPoint("a.b", "text", True)
    assert TalkingPoint("a.b", "text") != TalkingPoint("a.b", "text", False)
    assert ComposedOffer(("a",), "rows", "", 1.0) == ComposedOffer(("a",), "rows", "", 1.0)
    assert hash(ChoiceRead("rows", 0.8, None)) == hash(ChoiceRead("rows", 0.8, None))
    assert protocol.AcceptComposed() == protocol.AcceptComposed()
    assert protocol.AcceptComposed() != protocol.DismissComposed()


# ------------------------------------------------------------------------------------------ defaults


def test_documented_defaults_of_the_deck_types() -> None:
    point = TalkingPoint("a.b", "text")
    assert point.must is True
    slide = Slide("a", 0, "Title", "Section", "topic")
    assert slide.points == () and slide.listen is True
    block = Block("b", "stat", "topic", "Label", "text")
    assert (block.detail, block.source, block.flag) == ("", "", "")
    deck = Deck(slides=(slide,))
    assert (deck.blocks, deck.headlines, deck.layouts, deck.vocabulary) == ((), (), (), ())
    assert deck.fixes == {}


def test_two_decks_do_not_share_their_fixes() -> None:
    one, two = Deck(slides=()), Deck(slides=())
    assert one.fixes is not two.fixes


def test_documented_defaults_of_a_transcript_event() -> None:
    event = TranscriptEvent("hello", False, 2.5)
    assert (event.utterance, event.source) == (0, "chrome")
    assert event.source in protocol.SOURCES


def test_documented_defaults_of_a_jev_result() -> None:
    result = JevResult(answers={"still_on_topic": {"type": "noul", "noul": 0.9}}, latency_ms=41.5)
    assert result.input_tokens is None
    assert result.model == ""
    assert result.simulated is False, "an answer is only called simulated when someone says so"


def test_tick_answers_start_as_nothing_asked_and_do_not_share_their_dictionaries() -> None:
    one, two = TickAnswers(), TickAnswers()
    assert (one.still_on_topic, one.handing_off, one.only_previewing, one.layout, one.headline) == (None,) * 5
    assert (one.started, one.covered, one.blocks) == ({}, {}, {})
    assert one.started is not two.started and one.covered is not two.covered and one.blocks is not two.blocks
    assert one.started is not one.covered


def test_documented_defaults_of_a_decision_and_a_tick_record() -> None:
    decision = Decision(action="stay", rule="stay", reason="Nothing is clear enough.")
    assert decision.target is None and decision.offer is None and decision.evidence == {}
    assert decision.evidence is not Decision(action="stay", rule="stay", reason="").evidence
    record = TickRecord(
        n=1, t=0.4, mode="talk", on_screen="price", state={}, question_keys=(), answers={}, decision=decision, tray=()
    )
    assert record.latency_ms is None and record.input_tokens is None
    assert record.simulated is False and record.error == ""


def test_the_modes_actions_and_causes_are_the_documented_words() -> None:
    assert typing.get_args(types.Mode) == ("talk", "qa")
    assert typing.get_args(types.Action) == ("stay", "advance", "jump", "offer_composed")
    assert typing.get_args(types.ShowCause) == ("rule", "key", "composed", "sync")
    hints = typing.get_type_hints(TrayItem)
    assert typing.get_args(hints["slot"]) == ("current", "next", "other", "composed")


# ---------------------------------------------------------------------------------- the deck's helpers


def test_slide_finds_a_slide_by_its_id() -> None:
    deck = make_deck()
    for index, slide_id in enumerate(SLIDE_IDS):
        assert deck.slide(slide_id).id == slide_id
        assert deck.slide(slide_id) is deck.slides[index]


@pytest.mark.parametrize("unknown", ["", "nope", "Price", "price ", "composed", "0", "b-price"])
def test_slide_raises_key_error_with_the_id_for_an_unknown_slide(unknown: str) -> None:
    with pytest.raises(KeyError) as caught:
        make_deck().slide(unknown)
    assert caught.value.args == (unknown,)


def test_has_slide_says_whether_the_id_is_a_slide() -> None:
    deck = make_deck()
    assert all(deck.has_slide(slide_id) for slide_id in SLIDE_IDS)
    for unknown in ("", "nope", "Price", "price ", "composed", "b-price", "price.per_million"):
        assert deck.has_slide(unknown) is False


def test_next_of_walks_the_script_and_ends_with_none() -> None:
    deck = make_deck()
    walked = ["intro"]
    while (following := deck.next_of(walked[-1])) is not None:
        walked.append(following.id)
        assert len(walked) <= len(SLIDE_IDS), "next_of never reached the end of the script"
    assert tuple(walked) == SLIDE_IDS
    assert deck.next_of("end") is None


def test_prev_of_walks_the_script_backwards_and_ends_with_none() -> None:
    deck = make_deck()
    walked = ["end"]
    while (before := deck.prev_of(walked[-1])) is not None:
        walked.append(before.id)
        assert len(walked) <= len(SLIDE_IDS), "prev_of never reached the start of the script"
    assert tuple(reversed(walked)) == SLIDE_IDS
    assert deck.prev_of("intro") is None


def test_next_and_prev_undo_each_other() -> None:
    deck = make_deck()
    for slide_id in SLIDE_IDS[:-1]:
        following = deck.next_of(slide_id)
        assert following is not None
        assert deck.prev_of(following.id) is deck.slide(slide_id)


def test_next_and_prev_do_not_skip_a_slide_that_does_not_listen() -> None:
    deck = make_deck()
    assert deck.slide("intro").listen is False
    assert deck.prev_of("price") is deck.slide("intro")


@pytest.mark.parametrize("method", ["next_of", "prev_of"])
def test_next_and_prev_raise_key_error_for_an_unknown_slide(method: str) -> None:
    with pytest.raises(KeyError) as caught:
        getattr(make_deck(), method)("nope")
    assert caught.value.args == ("nope",)


def test_a_deck_of_one_slide_has_no_next_and_no_previous() -> None:
    deck = Deck(slides=(Slide("only", 0, "Only", "Section", "topic"),))
    assert deck.next_of("only") is None
    assert deck.prev_of("only") is None


def test_a_deck_without_slides_knows_no_slide() -> None:
    deck = Deck(slides=())
    assert deck.has_slide("anything") is False
    with pytest.raises(KeyError):
        deck.slide("anything")


def test_block_finds_a_block_by_its_id_and_raises_key_error_otherwise() -> None:
    deck = make_deck()
    for block in deck.blocks:
        assert deck.block(block.id) is block
    for unknown in ("", "nope", "price", "B-PRICE"):
        with pytest.raises(KeyError) as caught:
            deck.block(unknown)
        assert caught.value.args == (unknown,)


def test_ids_with_unicode_are_found_exactly() -> None:
    slides = (Slide("größe", 0, "A", "S", "t"), Slide("日本.語", 1, "B", "S", "t"), Slide("é", 2, "C", "S", "t"))
    deck = Deck(slides=slides)
    assert deck.next_of("größe") is slides[1]
    assert deck.next_of("日本.語") is slides[2]
    assert deck.has_slide("é") is True
    assert deck.has_slide("é") is False, "ids are compared as written, not after unicode normalisation"


# ------------------------------------------------------------------------------------------ JevError


def test_jev_error_keeps_its_message_kind_and_backoff() -> None:
    error = JevError("TypeSafe is overloaded at the moment.", kind="overloaded", backoff_s=2.5)
    assert str(error) == "TypeSafe is overloaded at the moment."
    assert error.args == ("TypeSafe is overloaded at the moment.",)
    assert error.kind == "overloaded"
    assert error.backoff_s == 2.5


def test_jev_error_defaults_to_no_backoff() -> None:
    error = JevError("Jev did not answer in time.")
    assert error.backoff_s == 0.0
    assert isinstance(error.kind, str) and error.kind


@pytest.mark.parametrize("kind", ["timeout", "rate_limit", "overloaded", "auth", "http", "connection", "bad_response"])
def test_jev_error_carries_every_documented_kind(kind: str) -> None:
    assert JevError("message", kind=kind).kind == kind
    assert kind in (JevError.__doc__ or ""), f"the docstring of JevError no longer names {kind}"


def test_jev_error_is_an_exception_that_survives_being_raised() -> None:
    with pytest.raises(JevError) as caught:
        try:
            raise ValueError("inner")
        except ValueError as inner:
            raise JevError("The request failed.", kind="connection", backoff_s=1.0) from inner
    assert isinstance(caught.value, Exception)
    assert (caught.value.kind, caught.value.backoff_s) == ("connection", 1.0)
    assert isinstance(caught.value.__cause__, ValueError)


def test_jev_error_takes_kind_and_backoff_by_name_only() -> None:
    with pytest.raises(TypeError):
        JevError("message", "timeout")  # type: ignore[misc]
    with pytest.raises(TypeError):
        JevError()  # type: ignore[call-arg]


def test_jev_error_is_not_caught_as_a_timeout_or_a_cancellation() -> None:
    """The loop tells a failed request apart from its own cancellation, so the classes must stay apart."""
    import asyncio

    assert not issubclass(JevError, (asyncio.CancelledError, TimeoutError, OSError))
    assert issubclass(JevError, Exception)


# -------------------------------------------------------------------------------------------- as_seq


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, ()),
        ([], ()),
        ((), ()),
        (["a"], ("a",)),
        (["b", "a", "b"], ("b", "a", "b")),
        (("x", "y"), ("x", "y")),
        (["", "日本", "🙂"], ("", "日本", "🙂")),
    ],
)
def test_as_seq_makes_a_tuple_and_keeps_order_and_repeats(value: object, expected: tuple[str, ...]) -> None:
    result = as_seq(value)  # type: ignore[arg-type]
    assert result == expected
    assert type(result) is tuple


def test_as_seq_does_not_hand_back_the_list_it_was_given() -> None:
    original = ["a", "b"]
    result = as_seq(original)
    original.append("c")
    assert result == ("a", "b")


@given(st.lists(st.text(max_size=8), max_size=20))
def test_as_seq_keeps_every_item(items: list[str]) -> None:
    assert list(as_seq(items)) == items
