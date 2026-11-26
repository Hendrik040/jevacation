"""Tests for director.questions: the state, the questions for one tick, and the reader of Jev's answers.

Nothing here talks to the network. The TypeSafe SDK is used offline: its own validation of raw
question dictionaries, its question models and, through a transport that answers from memory,
its real request encoding and response decoding.
"""

from __future__ import annotations

import inspect
import json
import math
import random
import re
from collections import OrderedDict, UserDict
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from director import keys
from director import questions as wording
from director.questions import build_questions, build_state, read_answers, reads_slide_text
from director.rules import COMPOSED, Rules
from director.types import Block, ChoiceRead, Deck, Headline, Layout, Slide, TalkingPoint, TickAnswers
from tests.helpers import make_deck, make_settings

REPO = Path(__file__).resolve().parents[2]

LIMIT = 400
"""The most characters the sentence of one question may have on the real deck."""

NOT_A_KEY = "not-a-real-key"
"""The SDK client refuses to start without a key. No request leaves this process, so any text will do."""

STATE = build_state(
    just_said="so that is what a call costs next the three answer types",
    on_this_slide="welcome the price is quoted per million input tokens so that is what a call costs",
    title="What It Costs",
    topic="what a call to the model costs",
)

TALK_SINGLES = {"still_on_topic", "handing_off", "asks_next", "only_previewing"}
ALL_BLOCKS = {"about__b-price", "about__b-speed", "about__b-limit", "about__b-maths", "about__b-count", "about__b-step"}
CHOICES = {"layout", "layout_fits", "headline", "headline_fits"}

BACKTICKED = re.compile(r"`([^`]*)`")


# ----------------------------------------------------------------------------- helpers


def ask(
    deck: Deck | None = None,
    *,
    on_screen: str = "price",
    mode: str = "talk",
    covered: Any = (),
    tick: int = 0,
) -> dict[str, dict[str, Any]]:
    """`build_questions` on the small test deck, with short defaults."""
    return build_questions(
        deck=make_deck() if deck is None else deck,
        on_screen=on_screen,
        mode=mode,  # type: ignore[arg-type]
        covered=covered,
        tick=tick,
    )


def text_of(question: Mapping[str, Any]) -> str:
    """The sentence Jev reads: the instructions, or the question part of instructions that are an object."""
    instructions = question["instructions"]
    return instructions if isinstance(instructions, str) else instructions[wording.FITS_QUESTION]


def bare_deck() -> Deck:
    """Two slides and nothing else: no talking points, blocks, headlines or layouts."""
    return Deck(slides=(Slide("a", 0, "A", "Part", "the first topic"), Slide("b", 1, "B", "Part", "the second topic")))


def tricky_deck() -> Deck:
    """Text a real content file can hold: quotes, apostrophes, backticks, line breaks, other scripts, emoji."""
    slides = (
        Slide(
            "quotes",
            0,
            "Quotes",
            "Part",
            'the "always on" loop',
            (
                TalkingPoint("quotes.say", 'Say the line "find your one decision" twice.'),
                TalkingPoint("quotes.both", 'TypeSafe\'s "Noul" is a yes/no probability.'),
            ),
        ),
        Slide("ticks", 1, "Backticks", "Part", "how the `just_said` window is built"),
        Slide("lines", 2, "Lines", "Part", "  a topic\n written\tover   several lines  "),
        Slide("world", 3, "World", "Part", "naïve café, 日本語の話題, Ελληνικά and 🎉"),
    )
    blocks = (
        Block("b-quote", "fact", 'what "calibrated" means', "Calibrated", "The number can be trusted."),
        Block("b-world", "fact", "größe und façade 🎯", "World", "Text"),
    )
    layouts = (
        Layout("one", 'the answer is one "big" number', ("stat",), 1, 1),
        Layout("list", "the answer\nis a list", (), 2, 4),
        Layout("code", "", ("code",), 1, 1),
    )
    headlines = (
        Headline("h-one", "One", "the question asks for `one` figure"),
        Headline("h-two", "Two", "   "),
        Headline("h-three", "Three", "the question asks for three things"),
    )
    return Deck(slides=slides, blocks=blocks, headlines=headlines, layouts=layouts)


def expected_names(deck: Deck, on_screen: str, mode: str, covered: Any = ()) -> set[str]:
    """The names of the questions for one tick, worked out from the specification and not from the builder."""

    def blank(text: str) -> bool:
        return not text.strip()

    names = {"still_on_topic"}
    if mode == "talk":
        names |= {"handing_off", "asks_next", "only_previewing"}
        if on_screen != COMPOSED:
            points = deck.slide(on_screen).points
            names |= {f"covered__{p.id}" for p in points if p.id not in covered and not blank(p.text)}
    names |= {f"started__{s.id}" for s in deck.slides if s.listen and s.id != on_screen and not blank(s.topic)}
    if mode == "qa":
        names |= {f"about__{b.id}" for b in deck.blocks if not blank(b.topic)}
        if deck.layouts:
            names |= {"layout", "layout_fits"}
        if deck.headlines:
            names |= {"headline", "headline_fits"}
    return names


def expected_type(name: str) -> str:
    """The type of question each name stands for."""
    kind, _ = keys.parse_key(name)
    if kind == "covered":
        return "score"
    if kind in ("layout", "headline"):
        return "choice"
    return "noul"


def probability_for(name: str) -> float:
    """A made-up but stable probability for a question name, so a test can predict what the reader returns."""
    return (sum(name.encode()) % 101) / 100


def score_probabilities(name: str, levels: int) -> dict[str, float]:
    """Made-up but stable probabilities for the levels of a Score, by level number as text.

    The lowest level gets a share no other level has, so a reader that took the wrong level
    would be caught. The shares are exact binary fractions and add up to one.
    """
    lowest = (1 + sum(name.encode()) % 7) / 16  # 1/16 to 7/16
    rest = (1 - lowest) / (levels - 1) if levels > 1 else 0.0
    return {"0": lowest if levels > 1 else 1.0, **{str(i): rest for i in range(1, levels)}}


def wire_answers(questions: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """An answer in the TypeSafe wire format for every question: a stand-in for Jev with predictable numbers.

    A Choice picks by option name, never by position, and reports a `confidence` that differs
    from the probability of its pick, so a reader that used the wrong field would be caught.
    A Score reports `probabilities` whose lowest level differs from the others for the same reason.
    """
    answers: dict[str, dict[str, Any]] = {}
    for name, question in questions.items():
        if question["type"] == "noul":
            answers[name] = {"type": "noul", "noul": probability_for(name)}
        elif question["type"] == "score":
            levels = list(question["criteria"])
            answers[name] = {
                "type": "score",
                "score": probability_for(name) * (len(levels) - 1),
                "confidence": 0.5,
                "legend": {str(i): level for i, level in enumerate(levels)},
                "probabilities": score_probabilities(name, len(levels)),
            }
        else:
            options = sorted(question["criteria"])
            pick = options[sum(name.encode()) % len(options)]
            share = 0.25 / (len(options) - 1) if len(options) > 1 else 0.0
            answers[name] = {
                "type": "choice",
                "choice": pick,
                "confidence": 0.4,
                "probabilities": {option: (0.75 if option == pick else share) for option in question["criteria"]},
            }
    return answers


def expected_read(questions: Mapping[str, Mapping[str, Any]]) -> TickAnswers:
    """What the reader must make of `wire_answers(questions)`."""
    answers = wire_answers(questions)

    def noul(name: str) -> float | None:
        return answers[name]["noul"] if name in answers else None

    def choice(name: str, fits_name: str) -> ChoiceRead | None:
        if name not in answers:
            return None
        pick = answers[name]["choice"]
        return ChoiceRead(pick, answers[name]["probabilities"][pick], noul(fits_name))

    def by_prefix(prefix: str, field: str, scale: float = 1.0) -> dict[str, float]:
        return {n.removeprefix(prefix): a[field] / scale for n, a in answers.items() if n.startswith(prefix)}

    scores = {n.removeprefix("covered__"): a for n, a in answers.items() if n.startswith("covered__")}

    return TickAnswers(
        still_on_topic=noul("still_on_topic"),
        handing_off=noul("handing_off"),
        asks_next=noul("asks_next"),
        only_previewing=noul("only_previewing"),
        started=by_prefix("started__", "noul"),
        covered=by_prefix("covered__", "score", 4.0),
        not_mentioned={point: answer["probabilities"]["0"] for point, answer in scores.items()},
        blocks=by_prefix("about__", "noul"),
        layout=choice("layout", "layout_fits"),
        headline=choice("headline", "headline_fits"),
    )


def situations() -> list[Any]:
    """Every mode and kind of slide the director can be in, on three decks."""
    small, tricky, bare = make_deck(), tricky_deck(), bare_deck()
    none: frozenset[str] = frozenset()
    return [
        pytest.param(small, "price", "talk", none, 0, id="talk, slide with points"),
        pytest.param(small, "price", "talk", frozenset({"price.output_free"}), 5, id="talk, one point covered"),
        pytest.param(small, "intro", "talk", none, 1, id="talk, first slide"),
        pytest.param(small, "end", "talk", none, 2, id="talk, last slide"),
        pytest.param(small, COMPOSED, "talk", none, 0, id="talk, composed slide"),
        pytest.param(small, "price", "qa", none, 0, id="qa, deck slide"),
        pytest.param(small, "types", "qa", none, 7, id="qa, deck slide, later tick"),
        pytest.param(small, COMPOSED, "qa", none, 3, id="qa, composed slide"),
        pytest.param(tricky, "world", "talk", none, 0, id="talk, tricky text"),
        pytest.param(tricky, "quotes", "talk", none, 0, id="talk, tricky points"),
        pytest.param(tricky, "lines", "qa", none, 4, id="qa, tricky text"),
        pytest.param(bare, "a", "talk", none, 0, id="talk, slides only"),
        pytest.param(bare, "b", "qa", none, 0, id="qa, slides only"),
    ]


SITUATIONS = situations()
EVERYWHERE = pytest.mark.parametrize("deck, on_screen, mode, covered, tick", SITUATIONS)


@pytest.fixture(scope="module")
def sdk() -> Any:
    """The TypeSafe SDK, or a clean skip when it is not installed."""
    return pytest.importorskip("typesafe_sdk")


# ------------------------------------------------------------------------- public API


def test_the_three_functions_have_the_signatures_the_loop_calls() -> None:
    state = inspect.signature(build_state).parameters
    assert list(state) == ["just_said", "on_this_slide", "title", "topic", "questions"]
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in state.values())
    assert state["questions"].default is None

    questions = inspect.signature(build_questions).parameters
    assert list(questions) == ["deck", "on_screen", "mode", "covered", "tick"]
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in questions.values())

    assert list(inspect.signature(read_answers).parameters) == ["raw"]


def test_the_kinds_of_question_name_are_the_ones_this_module_reads() -> None:
    # read_answers relies on these three kind names from director.keys.
    assert keys.parse_key(keys.started_key("why")) == ("started", "why")
    assert keys.parse_key(keys.covered_key("why.point")) == ("covered", "why.point")
    assert keys.parse_key(keys.about_key("b-price")) == ("about", "b-price")
    assert keys.TOP_LEVEL == 4


# ------------------------------------------------------------------------------ state


def test_state_has_the_speech_and_what_is_on_screen() -> None:
    state = build_state(
        just_said="so that is the price",
        on_this_slide="welcome everyone so that is the price",
        title="What It Costs",
        topic="what a call to the model costs",
    )
    assert state == {
        "just_said": "so that is the price",
        "on_this_slide": "welcome everyone so that is the price",
        "on_screen": {"title": "What It Costs", "topic": "what a call to the model costs"},
    }


def state_for(questions: Any) -> dict[str, Any]:
    """The state for a request with these questions, with every text filled in."""
    return build_state(just_said="just said", on_this_slide="said on this slide", title="T", topic="t", questions=questions)


def test_the_slide_text_goes_along_only_when_a_question_reads_it() -> None:
    """Jev judges every question against the whole state, so text that nothing asks about stays out of it."""
    whole = {"just_said": "just said", "on_this_slide": "said on this slide", "on_screen": {"title": "T", "topic": "t"}}
    without = {"just_said": "just said", "on_screen": {"title": "T", "topic": "t"}}
    assert state_for(None) == whole, "without questions the state is complete"
    assert state_for({"covered__price.cost": {}}) == whole
    assert state_for({"still_on_topic": {}, "started__types": {}, "covered__price.cost": {}}) == whole
    assert state_for({}) == without
    assert state_for({"still_on_topic": {}, "started__types": {}, "about__b-price": {}, "layout": {}}) == without
    assert state_for({"covered__": {}, "covered": {}, "uncovered__x": {}, 7: {}}) == without, "these are not coverage questions"
    assert list(state_for(None)) == ["just_said", "on_this_slide", "on_screen"], "the order Jev reads the state in"


def test_only_the_coverage_questions_name_the_slide_text() -> None:
    """The rule in `reads_slide_text` is right only as long as no other wording mentions `on_this_slide`."""
    deck = make_deck()
    for mode in ("talk", "qa"):
        questions = build_questions(deck=deck, on_screen="price", mode=mode, covered=set(), tick=0)  # type: ignore[arg-type]
        for name, question in questions.items():
            names_it = "`on_this_slide`" in json.dumps(question)
            assert names_it == name.startswith("covered__"), name
        assert reads_slide_text(questions) == (mode == "talk")


def test_a_talk_request_for_a_slide_with_nothing_left_to_cover_carries_no_slide_text() -> None:
    deck = make_deck()
    every_point = {point.id for point in deck.slide("price").points}
    assert every_point, "the slide in this test needs talking points"
    open_points = build_questions(deck=deck, on_screen="price", mode="talk", covered=set(), tick=0)
    all_covered = build_questions(deck=deck, on_screen="price", mode="talk", covered=every_point, tick=0)
    assert "on_this_slide" in state_for(open_points) and "on_this_slide" not in state_for(all_covered)
    assert "on_this_slide" not in state_for(build_questions(deck=deck, on_screen="price", mode="qa", covered=set(), tick=0))


def test_state_keeps_empty_text() -> None:
    assert build_state(just_said="", on_this_slide="", title="", topic="") == {
        "just_said": "",
        "on_this_slide": "",
        "on_screen": {"title": "", "topic": ""},
    }


def test_state_keeps_other_scripts_emoji_quotes_and_line_breaks_as_they_are() -> None:
    said = 'Er sagte: "größer", 日本語, and 🎉\nnew line\ttab `tick`'
    state = build_state(just_said=said, on_this_slide=said * 2, title="Ünïcödé “Title”", topic="l'été")
    assert state["just_said"] == said
    assert state["on_this_slide"] == said * 2
    assert state["on_screen"] == {"title": "Ünïcödé “Title”", "topic": "l'été"}


def test_state_does_not_cut_very_long_text() -> None:
    long = " ".join(f"word{i}" for i in range(20_000))
    state = build_state(just_said=long, on_this_slide=long, title="T", topic="t")
    assert state["just_said"] == long
    assert state["on_this_slide"] == long


def test_state_replaces_half_a_surrogate_pair_so_the_request_can_be_encoded() -> None:
    half = json.loads('"\\ud83d"')  # what a browser sends when it cuts an emoji in two
    with pytest.raises(UnicodeEncodeError):
        f"well {half} then".encode("utf-8")

    state = build_state(just_said=f"well {half} then", on_this_slide=half, title=f"{half}T", topic=f"t{half}")

    assert state["just_said"] == "well \ufffd then"
    assert state["on_this_slide"] == "\ufffd"
    assert state["on_screen"] == {"title": "\ufffdT", "topic": "t\ufffd"}
    assert json.dumps(state, ensure_ascii=False).encode("utf-8")  # encodes without an error


def test_state_keeps_a_whole_emoji() -> None:
    assert build_state(just_said="done 🎉", on_this_slide="", title="", topic="")["just_said"] == "done 🎉"


def test_state_is_a_new_object_on_every_call() -> None:
    first = build_state(just_said="a", on_this_slide="b", title="c", topic="d")
    second = build_state(just_said="a", on_this_slide="b", title="c", topic="d")
    first["on_screen"]["topic"] = "changed"
    first["just_said"] = "changed"
    assert second == {"just_said": "a", "on_this_slide": "b", "on_screen": {"title": "c", "topic": "d"}}


def test_state_passes_the_sdk_request_model(sdk: Any) -> None:
    wire = pytest.importorskip("typesafe_sdk._schemas.models")
    request = wire.SystemOneRequest(model="jev-latest", state=STATE, questions=ask())
    assert request.state == STATE


# --------------------------------------------------------------------------- key sets


def test_talk_mode_asks_about_the_slide_on_screen_and_every_other_listening_slide() -> None:
    assert set(ask(on_screen="price", mode="talk")) == TALK_SINGLES | {
        "covered__price.per_million",
        "covered__price.output_free",
        "covered__price.compare",
        "started__types",
        "started__limits",
        "started__end",
    }


def test_talk_mode_on_a_slide_without_points_asks_no_coverage() -> None:
    assert set(ask(on_screen="limits", mode="talk")) == TALK_SINGLES | {
        "started__price",
        "started__types",
        "started__end",
    }


def test_talk_mode_on_a_slide_that_does_not_listen_still_asks_about_all_the_others() -> None:
    assert set(ask(on_screen="intro", mode="talk")) == TALK_SINGLES | {
        "started__price",
        "started__types",
        "started__limits",
        "started__end",
    }


def test_talk_mode_on_the_last_slide_keeps_the_hand_off_questions() -> None:
    assert set(ask(on_screen="end", mode="talk")) == TALK_SINGLES | {
        "covered__end.ask",
        "started__price",
        "started__types",
        "started__limits",
    }


def test_a_slide_that_does_not_listen_is_never_asked_about() -> None:
    deck = make_deck()
    quiet = [slide.id for slide in deck.slides if not slide.listen]
    assert quiet == ["intro"]
    for mode in ("talk", "qa"):
        for on_screen in ("price", "end", COMPOSED):
            assert "started__intro" not in ask(deck, on_screen=on_screen, mode=mode)


def test_the_slide_on_screen_is_never_asked_about_as_started() -> None:
    deck = make_deck()
    for mode in ("talk", "qa"):
        for slide in deck.slides:
            assert f"started__{slide.id}" not in ask(deck, on_screen=slide.id, mode=mode)


def test_must_say_and_nice_to_have_points_are_both_asked() -> None:
    deck = make_deck()
    nice = [point.id for point in deck.slide("price").points if not point.must]
    assert nice == ["price.compare"]
    assert "covered__price.compare" in ask(deck, on_screen="price", mode="talk")


def test_a_covered_point_is_left_out() -> None:
    questions = ask(on_screen="price", mode="talk", covered={"price.output_free"})
    assert {name for name in questions if name.startswith("covered__")} == {
        "covered__price.per_million",
        "covered__price.compare",
    }


def test_when_every_point_is_covered_no_coverage_is_asked() -> None:
    covered = {"price.per_million", "price.output_free", "price.compare"}
    assert set(ask(on_screen="price", mode="talk", covered=covered)) == TALK_SINGLES | {
        "started__types",
        "started__limits",
        "started__end",
    }


def test_covered_points_of_other_slides_and_unknown_ids_change_nothing() -> None:
    plain = ask(on_screen="price", mode="talk")
    assert ask(on_screen="price", mode="talk", covered={"types.three", "end.ask", "no.such.point", ""}) == plain


@pytest.mark.parametrize(
    "covered",
    [
        {"price.per_million", "price.compare"},
        frozenset({"price.per_million", "price.compare"}),
        ["price.compare", "price.per_million", "price.compare", "price.compare"],
        ("price.per_million", "price.compare"),
        {"price.per_million": 0.9, "price.compare": 0.5}.keys(),
        {"price.per_million": 0.9, "price.compare": 0.5},
    ],
    ids=["set", "frozenset", "list with repeats", "tuple", "keys view", "mapping"],
)
def test_covered_may_be_any_collection_in_any_order(covered: Any) -> None:
    questions = ask(on_screen="price", mode="talk", covered=covered)
    assert [name for name in questions if name.startswith("covered__")] == ["covered__price.output_free"]


def test_one_covered_id_given_as_a_bare_string_counts_as_that_id() -> None:
    questions = ask(on_screen="price", mode="talk", covered="price.per_million")
    assert "covered__price.per_million" not in questions
    assert {"covered__price.output_free", "covered__price.compare"} <= set(questions)


def test_covered_none_and_odd_members_are_tolerated() -> None:
    plain = ask(on_screen="price", mode="talk")
    assert ask(on_screen="price", mode="talk", covered=None) == plain
    assert ask(on_screen="price", mode="talk", covered=[None, 3, ["price.compare"], {"a": 1}]) == plain


def test_qa_mode_on_a_deck_slide() -> None:
    assert set(ask(on_screen="price", mode="qa")) == (
        {"still_on_topic", "started__types", "started__limits", "started__end"} | ALL_BLOCKS | CHOICES
    )


def test_qa_mode_on_a_composed_slide_asks_about_every_listening_slide() -> None:
    assert set(ask(on_screen=COMPOSED, mode="qa")) == (
        {"still_on_topic", "started__price", "started__types", "started__limits", "started__end"} | ALL_BLOCKS | CHOICES
    )


def test_qa_mode_never_asks_the_talk_only_questions() -> None:
    covered_nothing = ask(on_screen="price", mode="qa", covered=())
    assert not [name for name in covered_nothing if name.startswith("covered__")]
    assert "handing_off" not in covered_nothing
    assert "only_previewing" not in covered_nothing


def test_talk_mode_never_asks_the_qa_only_questions() -> None:
    questions = ask(on_screen="price", mode="talk")
    assert not [name for name in questions if name.startswith("about__")]
    assert not CHOICES & set(questions)


def test_qa_mode_without_layouts_asks_neither_the_choice_nor_its_companion() -> None:
    deck = replace(make_deck(), layouts=())
    questions = ask(deck, on_screen="price", mode="qa")
    assert "layout" not in questions and "layout_fits" not in questions
    assert {"headline", "headline_fits"} <= set(questions)


def test_qa_mode_without_headlines_asks_neither_the_choice_nor_its_companion() -> None:
    deck = replace(make_deck(), headlines=())
    questions = ask(deck, on_screen="price", mode="qa")
    assert "headline" not in questions and "headline_fits" not in questions
    assert {"layout", "layout_fits"} <= set(questions)


def test_qa_mode_without_blocks_asks_about_no_block() -> None:
    deck = replace(make_deck(), blocks=())
    assert set(ask(deck, on_screen="price", mode="qa")) == (
        {"still_on_topic", "started__types", "started__limits", "started__end"} | CHOICES
    )


def test_a_deck_of_slides_only() -> None:
    deck = bare_deck()
    assert set(ask(deck, on_screen="a", mode="talk")) == TALK_SINGLES | {"started__b"}
    assert set(ask(deck, on_screen="a", mode="qa")) == {"still_on_topic", "started__b"}
    assert set(ask(deck, on_screen=COMPOSED, mode="qa")) == {"still_on_topic", "started__a", "started__b"}


def test_talk_mode_on_a_composed_slide_has_no_points_and_leaves_no_slide_out() -> None:
    # The rules never get here (leaving Q&A mode goes back to a deck slide), but the builder must not fail.
    assert set(ask(on_screen=COMPOSED, mode="talk", covered={"price.compare"})) == TALK_SINGLES | {
        "started__price",
        "started__types",
        "started__limits",
        "started__end",
    }


@pytest.mark.parametrize("mode", ["talk", "qa"])
@pytest.mark.parametrize("on_screen", ["nowhere", "", "Price", "price ", "Composed", "composed ", "started__price"])
def test_an_unknown_slide_on_screen_is_a_key_error(mode: str, on_screen: str) -> None:
    with pytest.raises(KeyError) as failure:
        ask(on_screen=on_screen, mode=mode)
    message = failure.value.args[0]
    assert f'"{on_screen}"' in message
    assert message.endswith(".")


def test_composed_is_the_one_id_that_needs_no_slide() -> None:
    assert not make_deck().has_slide(COMPOSED)
    assert "still_on_topic" in ask(on_screen=COMPOSED, mode="qa")


@pytest.mark.parametrize("mode", ["", "Talk", "QA", "q&a", "pause", None, 1])
def test_an_unknown_mode_is_a_value_error(mode: Any) -> None:
    with pytest.raises(ValueError, match='"talk" or "qa"'):
        ask(on_screen="price", mode=mode)


@EVERYWHERE
def test_the_names_are_exactly_the_ones_the_specification_lists(
    deck: Deck, on_screen: str, mode: str, covered: frozenset[str], tick: int
) -> None:
    questions = ask(deck, on_screen=on_screen, mode=mode, covered=covered, tick=tick)
    assert set(questions) == expected_names(deck, on_screen, mode, covered)
    assert len(questions) >= 1


@EVERYWHERE
def test_every_name_is_one_director_keys_knows_and_has_the_right_type(
    deck: Deck, on_screen: str, mode: str, covered: frozenset[str], tick: int
) -> None:
    for name, question in ask(deck, on_screen=on_screen, mode=mode, covered=covered, tick=tick).items():
        kind, subject = keys.parse_key(name)
        assert kind in keys.SINGLE or (kind in keys.PREFIXES and subject), name
        assert question["type"] == expected_type(name), name


def test_the_same_arguments_give_the_same_questions_in_the_same_order() -> None:
    first = ask(on_screen="price", mode="qa", tick=3)
    second = ask(on_screen="price", mode="qa", tick=3)
    assert first == second
    assert list(first) == list(second)
    assert json.dumps(first) == json.dumps(second)


def test_questions_follow_the_order_of_the_deck() -> None:
    deck = make_deck()
    questions = ask(deck, on_screen=COMPOSED, mode="qa")
    assert [n for n in questions if n.startswith("started__")] == [
        f"started__{slide.id}" for slide in deck.slides if slide.listen
    ]
    assert [n for n in questions if n.startswith("about__")] == [f"about__{block.id}" for block in deck.blocks]
    points = [n for n in ask(deck, on_screen="price", mode="talk") if n.startswith("covered__")]
    assert points == [f"covered__{point.id}" for point in deck.slide("price").points]


def test_no_two_questions_share_an_object_and_nothing_leaks_between_calls() -> None:
    first = ask(on_screen="price", mode="talk")
    levels = [question["criteria"] for question in first.values() if question["type"] == "score"]
    assert len(levels) == 3 and len({id(criteria) for criteria in levels}) == 3
    yes_no = [question["criteria"] for question in first.values() if question["type"] == "noul" and "criteria" in question]
    assert len(yes_no) == 4 and len({id(criteria) for criteria in yes_no}) == 4

    # Spoil everything the first call returned. A second call must not notice.
    for question in first.values():
        question["instructions"] = "spoiled"
        if isinstance(question.get("criteria"), list):
            question["criteria"].append("spoiled")
        elif isinstance(question.get("criteria"), dict):
            question["criteria"]["true"] = "spoiled"
    second = ask(on_screen="price", mode="talk")
    assert all(question["instructions"] != "spoiled" for question in second.values())
    assert second["covered__price.compare"]["criteria"] == list(keys.SCORE_LEVELS)
    assert second["started__types"]["criteria"]["true"] == wording.STARTED_YES
    assert len(keys.SCORE_LEVELS) == 5


def test_the_deck_is_not_changed() -> None:
    deck = make_deck()
    before = repr(deck)
    ask(deck, on_screen="price", mode="talk", covered={"price.compare"}, tick=4)
    ask(deck, on_screen=COMPOSED, mode="qa", tick=9)
    assert repr(deck) == before


# ---------------------------------------------------------------------------- wording


def test_the_single_yes_no_questions_use_their_wording_and_have_no_criteria() -> None:
    questions = ask(on_screen="price", mode="talk")
    assert questions["still_on_topic"] == {"type": "noul", "instructions": wording.ASK_STILL_ON_TOPIC}
    assert questions["handing_off"] == {"type": "noul", "instructions": wording.ASK_HANDING_OFF}
    assert questions["only_previewing"] == {"type": "noul", "instructions": wording.ASK_ONLY_PREVIEWING}


def test_a_started_question_carries_the_topic_of_its_own_slide() -> None:
    assert ask(on_screen="price", mode="talk")["started__types"] == {
        "type": "noul",
        "instructions": (
            "Has the presenter started explaining this topic in `just_said`: "
            '"the three types of answer the model returns"?'
        ),
        "criteria": {
            "true": "The presenter is explaining this topic now.",
            "false": "The presenter is talking about something else, or only mentions this topic in passing.",
        },
    }


def test_every_started_question_names_a_different_topic_and_only_its_own() -> None:
    deck = make_deck()
    questions = ask(deck, on_screen=COMPOSED, mode="qa")
    for slide in deck.slides:
        if not slide.listen:
            continue
        text = questions[f"started__{slide.id}"]["instructions"]
        assert f'"{slide.topic}"' in text
        for other in deck.slides:
            if other.id != slide.id:
                assert other.topic not in text


def test_a_coverage_question_uses_the_cookbook_levels_and_the_point_itself() -> None:
    assert ask(on_screen="price", mode="talk")["covered__price.output_free"] == {
        "type": "score",
        "instructions": (
            'How completely has the presenter covered this point in `on_this_slide`: "Output tokens are free."'
        ),
        "criteria": [
            "Not mentioned at all",
            "Briefly or indirectly mentioned",
            "Mentioned directly",
            "Mostly covered",
            "Covered well and with useful detail",
        ],
    }


def test_a_block_question_carries_the_topic_of_its_own_block() -> None:
    assert ask(on_screen="price", mode="qa")["about__b-maths"] == {
        "type": "noul",
        "instructions": (
            'Is the latest question or remark in `just_said` about this: "whether the model can do arithmetic"?'
        ),
    }


def test_the_layout_choice_offers_the_deck_layouts_by_id_with_when_as_the_description() -> None:
    assert ask(on_screen="price", mode="qa", tick=0)["layout"] == {
        "type": "choice",
        "instructions": wording.ASK_LAYOUT,
        "criteria": {
            "numbers": "the answer is two or three figures",
            "rows": "the answer is a short list of facts, steps or warnings",
        },
    }


def test_the_headline_choice_offers_the_deck_headlines_by_id_with_when_as_the_description() -> None:
    assert ask(on_screen="price", mode="qa", tick=0)["headline"] == {
        "type": "choice",
        "instructions": wording.ASK_HEADLINE,
        "criteria": {
            "h-numbers": "the question asks for figures such as price, speed or limits",
            "h-careful": "the question asks about weak spots or risks",
        },
    }


def test_a_companion_asks_whether_any_option_fits_and_shows_the_same_options() -> None:
    questions = ask(on_screen="price", mode="qa", tick=0)
    assert questions["layout_fits"] == {
        "type": "noul",
        "instructions": {
            "question": "Does any of these layouts suit a slide that answers the latest question in `just_said`?",
            "layouts": {
                "numbers": "the answer is two or three figures",
                "rows": "the answer is a short list of facts, steps or warnings",
            },
        },
    }
    assert questions["headline_fits"] == {
        "type": "noul",
        "instructions": {
            "question": "Does any of these headlines suit a slide that answers the latest question in `just_said`?",
            "headlines": {
                "h-numbers": "the question asks for figures such as price, speed or limits",
                "h-careful": "the question asks about weak spots or risks",
            },
        },
    }


@pytest.mark.parametrize("tick", [0, 1, 2, 3, 17])
def test_a_companion_sees_the_options_of_its_choice_in_the_same_order_but_in_its_own_object(tick: int) -> None:
    questions = ask(tricky_deck(), on_screen="lines", mode="qa", tick=tick)
    for choice, fits, part in (("layout", "layout_fits", "layouts"), ("headline", "headline_fits", "headlines")):
        shown = questions[fits]["instructions"][part]
        assert list(shown.items()) == list(questions[choice]["criteria"].items())
        assert shown is not questions[choice]["criteria"]


def test_an_option_without_a_description_is_judged_by_its_name() -> None:
    questions = ask(tricky_deck(), on_screen="lines", mode="qa", tick=0)
    assert questions["layout"]["criteria"] == {
        "one": 'the answer is one "big" number',
        "list": "the answer is a list",
        "code": None,
    }
    assert questions["headline"]["criteria"] == {
        "h-one": "the question asks for 'one' figure",
        "h-two": None,
        "h-three": "the question asks for three things",
    }


def test_a_choice_with_one_option_is_still_asked_with_its_companion() -> None:
    deck = replace(make_deck(), layouts=(Layout("rows", "the answer is a list", (), 2, 4),))
    for tick in (0, 1, 5):
        questions = ask(deck, on_screen="price", mode="qa", tick=tick)
        assert questions["layout"]["criteria"] == {"rows": "the answer is a list"}
        assert questions["layout_fits"]["instructions"]["layouts"] == {"rows": "the answer is a list"}


def test_of_two_options_with_the_same_id_the_first_counts_as_in_the_rules() -> None:
    twice = (
        Layout("rows", "first", (), 2, 4),
        Layout("numbers", "figures", ("stat",), 2, 3),
        Layout("rows", "second", (), 1, 1),
    )
    questions = ask(replace(make_deck(), layouts=twice), on_screen="price", mode="qa", tick=0)
    assert questions["layout"]["criteria"] == {"rows": "first", "numbers": "figures"}


def test_double_quotes_in_a_topic_become_single_quotes_so_the_quotation_stays_whole() -> None:
    questions = ask(tricky_deck(), on_screen="world", mode="qa")
    assert questions["started__quotes"]["instructions"] == (
        "Does the latest question or remark in `just_said` ask about this: \"the 'always on' loop\"?"
    )
    assert questions["about__b-quote"]["instructions"] == (
        "Is the latest question or remark in `just_said` about this: \"what 'calibrated' means\"?"
    )


def test_double_quotes_and_apostrophes_in_a_talking_point_stay_readable() -> None:
    questions = ask(tricky_deck(), on_screen="quotes", mode="talk")
    assert questions["covered__quotes.say"]["instructions"] == (
        "How completely has the presenter covered this point in `on_this_slide`: "
        "\"Say the line 'find your one decision' twice.\""
    )
    assert questions["covered__quotes.both"]["instructions"] == (
        "How completely has the presenter covered this point in `on_this_slide`: "
        "\"TypeSafe's 'Noul' is a yes/no probability.\""
    )


@EVERYWHERE
def test_text_from_the_deck_is_always_inside_exactly_one_pair_of_double_quotes(
    deck: Deck, on_screen: str, mode: str, covered: frozenset[str], tick: int
) -> None:
    for name, question in ask(deck, on_screen=on_screen, mode=mode, covered=covered, tick=tick).items():
        kind, subject = keys.parse_key(name)
        text = text_of(question)
        assert "\n" not in text and "\t" not in text and "  " not in text, name
        if kind in keys.PREFIXES:
            assert text.count('"') == 2, name
            inside = text[text.index('"') + 1 : text.rindex('"')]
            assert inside and inside == inside.strip(), name
        else:
            assert '"' not in text, name


def test_a_backtick_in_a_topic_cannot_pass_for_the_name_of_a_state_field() -> None:
    questions = ask(tricky_deck(), on_screen="world", mode="talk")
    text = questions["started__ticks"]["instructions"]
    assert text == (
        "Has the presenter started explaining this topic in `just_said`: \"how the 'just_said' window is built\"?"
    )
    assert BACKTICKED.findall(text) == ["just_said"]


def test_line_breaks_and_runs_of_spaces_in_a_topic_become_single_spaces() -> None:
    text = ask(tricky_deck(), on_screen="world", mode="talk")["started__lines"]["instructions"]
    assert text == (
        'Has the presenter started explaining this topic in `just_said`: "a topic written over several lines"?'
    )


def test_other_scripts_and_emoji_in_a_topic_are_kept() -> None:
    questions = ask(tricky_deck(), on_screen="lines", mode="qa")
    assert questions["started__world"]["instructions"].endswith(': "naïve café, 日本語の話題, Ελληνικά and 🎉"?')
    assert questions["about__b-world"]["instructions"].endswith(': "größe und façade 🎯"?')


def test_a_very_long_topic_is_not_cut() -> None:
    long = " ".join(f"word{i}" for i in range(3_000))
    deck = replace(make_deck(), slides=make_deck().slides + (Slide("long", 5, "Long", "Part", long),))
    text = ask(deck, on_screen="price", mode="talk")["started__long"]["instructions"]
    assert text == wording.ASK_STARTED.replace("{topic}", long)
    assert len(text) > len(long)


def test_a_topic_that_looks_like_a_placeholder_is_plain_text() -> None:
    slides = (Slide("a", 0, "A", "Part", "{topic} and {text} and {0} and %s"), Slide("b", 1, "B", "Part", "plain"))
    text = ask(Deck(slides=slides), on_screen="b", mode="talk")["started__a"]["instructions"]
    assert text.endswith(': "{topic} and {text} and {0} and %s"?')


def test_a_slide_point_or_block_without_text_is_not_asked_about() -> None:
    points = (TalkingPoint("a.blank", " \n "), TalkingPoint("a.real", "A point."))
    slides = (
        Slide("a", 0, "A", "Part", "the first topic", points),
        Slide("blank", 1, "Blank", "Part", ""),
        Slide("spaces", 2, "Spaces", "Part", " \t\n "),
        Slide("b", 3, "B", "Part", "the second topic"),
    )
    blocks = (Block("b-blank", "fact", "  ", "Label", "Text"), Block("b-real", "fact", "a real topic", "Label", "Text"))
    deck = Deck(slides=slides, blocks=blocks)
    assert set(ask(deck, on_screen="a", mode="talk")) == TALK_SINGLES | {"covered__a.real", "started__b"}
    assert set(ask(deck, on_screen="a", mode="qa")) == {"still_on_topic", "started__b", "about__b-real"}


@EVERYWHERE
def test_every_question_names_a_state_field_that_exists(
    deck: Deck, on_screen: str, mode: str, covered: frozenset[str], tick: int
) -> None:
    for name, question in ask(deck, on_screen=on_screen, mode=mode, covered=covered, tick=tick).items():
        paths = BACKTICKED.findall(text_of(question))
        assert paths, f"{name} does not say which part of the state it is about"
        for path in paths:
            value: Any = STATE
            for part in path.split("."):
                assert isinstance(value, dict) and part in value, f"{name} names `{path}`, which is not in the state"
                value = value[part]
            assert isinstance(value, str), f"{name} names `{path}`, which is not a text"


def test_each_question_looks_at_the_right_part_of_the_state() -> None:
    def fields(template: str) -> set[str]:
        return set(BACKTICKED.findall(template))

    assert fields(wording.ASK_STILL_ON_TOPIC) == {"on_screen.topic", "just_said"}
    assert fields(wording.ASK_HANDING_OFF) == {"on_screen.topic", "just_said"}
    assert fields(wording.ASK_ONLY_PREVIEWING) == {"just_said"}
    assert fields(wording.ASK_STARTED) == {"just_said"}
    assert fields(wording.ASK_ASKS_ABOUT) == {"just_said"}
    assert fields(wording.ASK_ABOUT) == {"just_said"}
    # Coverage builds up over the whole time on the slide, so it reads the longer window.
    assert fields(wording.ASK_COVERED) == {"on_this_slide"}
    for template in (wording.ASK_LAYOUT, wording.ASK_LAYOUT_FITS, wording.ASK_HEADLINE, wording.ASK_HEADLINE_FITS):
        assert fields(template) == {"just_said"}


ALL_WORDING = {
    name: getattr(wording, name)
    for name in (
        "ASK_STILL_ON_TOPIC",
        "ASK_STARTED",
        "STARTED_YES",
        "STARTED_NO",
        "ASK_ASKS_ABOUT",
        "ASKS_ABOUT_YES",
        "ASKS_ABOUT_NO",
        "ASK_HANDING_OFF",
        "ASK_ONLY_PREVIEWING",
        "ASK_COVERED",
        "ASK_ABOUT",
        "ASK_LAYOUT",
        "ASK_LAYOUT_FITS",
        "ASK_HEADLINE",
        "ASK_HEADLINE_FITS",
    )
}


@pytest.mark.parametrize("name", sorted(ALL_WORDING))
def test_no_wording_carries_policy(name: str) -> None:
    # Thresholds and decisions live in the settings and the rules. A question only asks for a judgment.
    text = ALL_WORDING[name].lower()
    assert not any(character.isdigit() for character in text)
    for word in ("should", "threshold", "probab", "confiden", "percent", "%", "change the slide", "switch", "advance"):
        assert word not in text, f"{name} mentions {word!r}"


@pytest.mark.parametrize("name", sorted(n for n in ALL_WORDING if n.startswith("ASK_")))
def test_no_instruction_is_phrased_as_a_negative(name: str) -> None:
    # A yes must mean yes: TypeSafe says negated and doubly negated questions are answered less reliably.
    words = set(re.findall(r"[a-z']+", ALL_WORDING[name].lower()))
    negatives = {"not", "no", "never", "none", "neither", "nor", "without", "isn't", "doesn't", "hasn't", "cannot"}
    assert not words & negatives
    assert len(ALL_WORDING[name]) < 120


def test_questions_end_as_questions_and_the_score_keeps_the_cookbook_form() -> None:
    for name in ("ASK_STILL_ON_TOPIC", "ASK_STARTED", "ASK_ASKS_ABOUT", "ASK_HANDING_OFF", "ASK_ONLY_PREVIEWING", "ASK_ABOUT"):
        assert ALL_WORDING[name].endswith("?"), name
    for name in ("ASK_LAYOUT", "ASK_LAYOUT_FITS", "ASK_HEADLINE", "ASK_HEADLINE_FITS"):
        assert ALL_WORDING[name].endswith("?"), name
    # The cookbook's Score instruction ends with the quoted criterion, and so does ours.
    assert wording.ASK_COVERED.endswith('"{text}"')


def test_the_yes_and_no_of_started_describe_two_different_situations() -> None:
    assert wording.STARTED_YES != wording.STARTED_NO
    assert wording.STARTED_YES.endswith(".") and wording.STARTED_NO.endswith(".")
    assert "passing" in wording.STARTED_NO


def test_qa_mode_asks_whether_the_question_is_about_each_slide() -> None:
    talk = ask(on_screen="price", mode="talk")
    qa = ask(on_screen="price", mode="qa")
    assert [n for n in talk if n.startswith("started__")] == [n for n in qa if n.startswith("started__")]
    for name in (n for n in qa if n.startswith("started__")):
        topic = qa[name]["instructions"].split('"')[1]
        assert qa[name]["instructions"] == wording.ASK_ASKS_ABOUT.replace("{topic}", topic)
        assert qa[name]["criteria"] == {"true": wording.ASKS_ABOUT_YES, "false": wording.ASKS_ABOUT_NO}
        assert talk[name]["instructions"] == wording.ASK_STARTED.replace("{topic}", topic)


def test_changing_a_wording_constant_changes_the_question(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wording, "ASK_STILL_ON_TOPIC", "Is `just_said` about `on_screen.topic`?")
    monkeypatch.setattr(wording, "ASK_STARTED", 'Is `just_said` about "{topic}"?')
    monkeypatch.setattr(wording, "STARTED_NO", "Something else.")
    monkeypatch.setattr(wording, "ASK_COVERED", 'Did `on_this_slide` cover "{text}"?')
    monkeypatch.setattr(wording, "ASK_ABOUT", 'Is `just_said` asking about "{topic}"?')
    talk = ask(on_screen="price", mode="talk")
    assert talk["still_on_topic"]["instructions"] == "Is `just_said` about `on_screen.topic`?"
    assert talk["started__limits"]["instructions"] == 'Is `just_said` about "the tasks the model is bad at"?'
    assert talk["started__limits"]["criteria"]["false"] == "Something else."
    assert talk["covered__price.output_free"]["instructions"] == 'Did `on_this_slide` cover "Output tokens are free."?'
    qa = ask(on_screen="price", mode="qa")
    assert qa["about__b-price"]["instructions"] == 'Is `just_said` asking about "the price of a call"?'


@pytest.mark.parametrize(
    "name, broken",
    [
        ("ASK_STARTED", "Has the presenter started explaining this topic?"),
        ("ASK_STARTED", 'Is "{topic}" what "{topic}" is about?'),
        ("ASK_COVERED", "How completely has the presenter covered this point?"),
        ("ASK_ABOUT", 'Is the latest remark about "{text}"?'),
    ],
)
def test_a_template_without_exactly_one_placeholder_is_refused(
    monkeypatch: pytest.MonkeyPatch, name: str, broken: str
) -> None:
    wording._check_wording()  # the shipped wording passes
    monkeypatch.setattr(wording, name, broken)
    with pytest.raises(ValueError, match=name):
        wording._check_wording()


# --------------------------------------------------------------------------- rotation


def options(question: Mapping[str, Any]) -> list[str]:
    return list(question["criteria"])


@pytest.mark.parametrize(
    "tick, expected",
    [
        (0, ["one", "list", "code"]),
        (1, ["list", "code", "one"]),
        (2, ["code", "one", "list"]),
        (3, ["one", "list", "code"]),
        (4, ["list", "code", "one"]),
        (-1, ["code", "one", "list"]),
        (-3, ["one", "list", "code"]),
        (3_000_000_000_000, ["one", "list", "code"]),
        (3_000_000_000_002, ["code", "one", "list"]),
    ],
)
def test_choice_options_rotate_left_by_the_tick_number(tick: int, expected: list[str]) -> None:
    questions = ask(tricky_deck(), on_screen="lines", mode="qa", tick=tick)
    assert options(questions["layout"]) == expected
    assert list(questions["layout_fits"]["instructions"]["layouts"]) == expected


def test_each_choice_rotates_by_its_own_number_of_options() -> None:
    three_layouts = tricky_deck().layouts
    deck = replace(make_deck(), layouts=three_layouts)  # three layouts, two headlines
    seen = {
        tick: (options(q["layout"]), options(q["headline"]))
        for tick in range(7)
        for q in [ask(deck, on_screen="price", mode="qa", tick=tick)]
    }
    assert seen[2] == (["code", "one", "list"], ["h-numbers", "h-careful"])
    assert seen[3] == (["one", "list", "code"], ["h-careful", "h-numbers"])
    assert seen[6] == seen[0] == (["one", "list", "code"], ["h-numbers", "h-careful"])


def test_over_as_many_ticks_as_there_are_options_every_option_comes_first_once() -> None:
    deck = tricky_deck()
    first = [options(ask(deck, on_screen="lines", mode="qa", tick=tick)["layout"])[0] for tick in range(3)]
    assert sorted(first) == sorted(layout.id for layout in deck.layouts)
    first_headlines = [options(ask(deck, on_screen="lines", mode="qa", tick=tick)["headline"])[0] for tick in range(3)]
    assert sorted(first_headlines) == sorted(headline.id for headline in deck.headlines)


@pytest.mark.parametrize("tick", [0, 1, 2, 5, 11, -4])
def test_rotation_changes_the_order_and_nothing_else(tick: int) -> None:
    base = ask(tricky_deck(), on_screen="lines", mode="qa", tick=0)
    turned = ask(tricky_deck(), on_screen="lines", mode="qa", tick=tick)
    assert turned == base  # dictionaries compare without regard to order: same options, same descriptions
    assert list(turned) == list(base)  # the questions themselves do not move


def test_the_tick_number_changes_nothing_in_talk_mode() -> None:
    at_first = ask(on_screen="price", mode="talk", tick=0)
    later = ask(on_screen="price", mode="talk", tick=7)
    assert json.dumps(at_first) == json.dumps(later)
    assert len(at_first) == 10


def test_the_reader_does_not_depend_on_the_order_of_the_options() -> None:
    deck = tricky_deck()
    reads = []
    for tick in range(6):
        questions = ask(deck, on_screen="lines", mode="qa", tick=tick)
        raw = wire_answers(questions)
        # The stand-in picks by name, so the pick is the same whatever comes first.
        assert list(raw["layout"]["probabilities"]) == options(questions["layout"])
        reads.append(read_answers(raw))
    assert all(read == reads[0] for read in reads)
    assert reads[0].layout is not None and reads[0].headline is not None


# ---------------------------------------------------------------- the SDK's own checks


@EVERYWHERE
def test_every_question_passes_the_sdk_validation_of_raw_dictionaries(
    sdk: Any, deck: Deck, on_screen: str, mode: str, covered: frozenset[str], tick: int
) -> None:
    normalize = pytest.importorskip("typesafe_sdk._core.questions").normalize_questions
    questions = ask(deck, on_screen=on_screen, mode=mode, covered=covered, tick=tick)
    # This is the check the SDK client runs on raw dictionaries before it sends them. It raises on a bad one.
    assert normalize(questions) == questions
    for name, question in questions.items():
        assert type(question) is dict, f"{name}: the SDK accepts only real dictionaries as raw questions"


@EVERYWHERE
def test_every_question_builds_the_sdk_model_of_its_type_and_comes_back_unchanged(
    sdk: Any, deck: Deck, on_screen: str, mode: str, covered: frozenset[str], tick: int
) -> None:
    models = {"noul": sdk.Noul, "choice": sdk.Choice, "score": sdk.Score}
    for name, question in ask(deck, on_screen=on_screen, mode=mode, covered=covered, tick=tick).items():
        model = models[question["type"]](**question)  # refuses unknown fields and wrong shapes
        assert model.model_dump() == question, name
        assert json.loads(model.model_dump_json()) == json.loads(json.dumps(question)), name


@EVERYWHERE
def test_the_whole_request_passes_the_sdk_request_model(
    sdk: Any, deck: Deck, on_screen: str, mode: str, covered: frozenset[str], tick: int
) -> None:
    wire = pytest.importorskip("typesafe_sdk._schemas.models")
    questions = ask(deck, on_screen=on_screen, mode=mode, covered=covered, tick=tick)
    request = wire.SystemOneRequest(model="jev-latest", state=STATE, questions=questions)
    assert set(request.questions) == set(questions)
    for name, question in questions.items():
        assert request.questions[name].root.type == question["type"], name


def test_the_sdk_checks_do_refuse_a_broken_question(sdk: Any) -> None:
    # Without this, the three tests above could pass because the checks accept anything.
    normalize = pytest.importorskip("typesafe_sdk._core.questions").normalize_questions
    validation_error = pytest.importorskip("pydantic").ValidationError
    with pytest.raises(sdk.TypeSafeError):
        normalize({"layout": {"type": "choice", "instructions": wording.ASK_LAYOUT}})
    with pytest.raises(sdk.TypeSafeError):
        normalize({"layout": {"type": "choice", "instructions": wording.ASK_LAYOUT, "criteria": {}}})
    with pytest.raises(sdk.TypeSafeError):
        normalize({"covered__x": {"type": "score", "instructions": "?", "criteria": []}})
    with pytest.raises(sdk.TypeSafeError):
        normalize({"still_on_topic": MappingProxyType({"type": "noul", "instructions": "?"})})
    with pytest.raises(validation_error):
        sdk.Noul(**{"type": "noul", "instructions": "?", "criterai": {"true": "yes"}})
    with pytest.raises(validation_error):
        sdk.Noul(**{"type": "noul", "instructions": "?", "criteria": {"yes": "yes"}})
    with pytest.raises(validation_error):
        sdk.Score(**{"type": "score", "instructions": "?", "criteria": []})


def send_offline(
    sdk: Any, state: Mapping[str, Any], questions: Mapping[str, Any], answers: Mapping[str, Any]
) -> tuple[dict[str, Any], Any]:
    """Send one request through the real SDK client, with a transport that answers from memory."""
    httpx2 = pytest.importorskip("httpx2")
    seen: dict[str, Any] = {}

    def handler(request: Any) -> Any:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        body = {"model": "jev-test", "answers": answers, "usage": {"input_tokens": 321, "output_tokens": 12}}
        return httpx2.Response(200, json=body)

    client = sdk.TypeSafeClient(
        api_key=NOT_A_KEY,
        model="jev-latest",
        base_url="https://api.typesafe.ai",
        transport=httpx2.MockTransport(handler),
        compression=False,
        retry=sdk.RetryPolicy(max_retries=0),
    )
    with client:
        response = client.system_one(state, questions)
    return seen, response


@EVERYWHERE
def test_the_sdk_client_sends_the_questions_as_built_and_its_answers_read_back(
    sdk: Any, deck: Deck, on_screen: str, mode: str, covered: frozenset[str], tick: int
) -> None:
    questions = ask(deck, on_screen=on_screen, mode=mode, covered=covered, tick=tick)
    answers = wire_answers(questions)

    seen, response = send_offline(sdk, STATE, questions, answers)

    assert seen["path"] == "/v1/systemone"
    assert seen["body"]["state"] == STATE
    assert seen["body"]["questions"] == questions
    assert list(seen["body"]["questions"]) == list(questions)
    for name in ("layout", "headline"):
        if name in questions:  # the order of the options is what Jev sees, so it must survive the encoding
            assert list(seen["body"]["questions"][name]["criteria"]) == list(questions[name]["criteria"])

    # Two ways a client can hand the answers on: the JSON as it arrived, or the SDK's answer objects as dictionaries.
    as_objects = {name: answer.model_dump() for name, answer in response.answers.items()}
    assert set(as_objects) == set(questions)
    assert read_answers(answers) == expected_read(questions)
    assert read_answers(as_objects) == expected_read(questions)


# ------------------------------------------------------------------------- the reader


FULL_RAW: dict[str, dict[str, Any]] = {
    "still_on_topic": {"type": "noul", "noul": 0.12},
    "handing_off": {"type": "noul", "noul": 0.81},
    "asks_next": {"type": "noul", "noul": 0.04},
    "only_previewing": {"type": "noul", "noul": 0.07},
    "started__types": {"type": "noul", "noul": 0.93},
    "started__limits": {"type": "noul", "noul": 0.02},
    "covered__price.per_million": {
        "type": "score",
        "score": 1.7,
        "confidence": 0.9,
        "legend": {str(i): level for i, level in enumerate(keys.SCORE_LEVELS)},
        "probabilities": {"0": 0.1, "1": 0.3, "2": 0.4, "3": 0.2, "4": 0.0},
    },
    "covered__price.output_free": {"type": "score", "score": 4.0, "confidence": 1.0, "probabilities": {"4": 1.0}},
    "about__b-price": {"type": "noul", "noul": 0.88},
    "about__b-maths": {"type": "noul", "noul": 0.0},
    "layout": {"type": "choice", "choice": "rows", "confidence": 0.31, "probabilities": {"numbers": 0.2, "rows": 0.8}},
    "layout_fits": {"type": "noul", "noul": 0.75},
    "headline": {
        "type": "choice",
        "choice": "h-careful",
        "confidence": 0.99,
        "probabilities": {"h-careful": 0.95, "h-numbers": 0.05},
    },
    "headline_fits": {"type": "noul", "noul": 0.4},
}

FULL_READ = TickAnswers(
    still_on_topic=0.12,
    handing_off=0.81,
    asks_next=0.04,
    only_previewing=0.07,
    started={"types": 0.93, "limits": 0.02},
    covered={"price.per_million": 1.7 / 4, "price.output_free": 1.0},
    not_mentioned={"price.per_million": 0.1},  # the other Score names no lowest level
    blocks={"b-price": 0.88, "b-maths": 0.0},
    layout=ChoiceRead(choice="rows", probability=0.8, fits=0.75),
    headline=ChoiceRead(choice="h-careful", probability=0.95, fits=0.4),
)

GOOD_NOUL = {"type": "noul", "noul": 0.9}
GOOD_SCORE = {"type": "score", "score": 3.0, "confidence": 0.9, "probabilities": {"3": 1.0}}
GOOD_LAYOUT = {"type": "choice", "choice": "rows", "confidence": 0.5, "probabilities": {"rows": 0.8, "numbers": 0.2}}

NAN = float("nan")
INF = float("inf")


def test_wire_answers_become_plain_numbers() -> None:
    assert read_answers(FULL_RAW) == FULL_READ


def test_a_choice_is_read_with_the_probability_of_its_option_not_with_its_confidence() -> None:
    read = read_answers(FULL_RAW)
    assert read.layout is not None and read.headline is not None
    assert read.layout.probability == 0.8 != FULL_RAW["layout"]["confidence"]
    assert read.headline.probability == 0.95 != FULL_RAW["headline"]["confidence"]


def test_the_order_of_the_answers_does_not_matter() -> None:
    shuffler = random.Random(7)
    names = list(FULL_RAW)
    for _ in range(25):
        shuffler.shuffle(names)
        shuffled = {name: FULL_RAW[name] for name in names}
        assert read_answers(shuffled) == FULL_READ
    backwards = {name: FULL_RAW[name] for name in reversed(list(FULL_RAW))}
    assert list(backwards)[0] == "headline_fits"  # a companion may come before its Choice
    assert read_answers(backwards) == FULL_READ


def test_reading_twice_gives_the_same_and_does_not_change_the_input() -> None:
    before = json.dumps(FULL_RAW, sort_keys=True)
    first, second = read_answers(FULL_RAW), read_answers(FULL_RAW)
    assert first == second == FULL_READ
    assert first.started is not second.started
    assert json.dumps(FULL_RAW, sort_keys=True) == before


def test_no_answers_means_nothing_was_answered() -> None:
    empty = read_answers({})
    assert empty == TickAnswers()
    assert empty.still_on_topic is None and empty.handing_off is None and empty.only_previewing is None
    assert empty.started == {} and empty.covered == {} and empty.not_mentioned == {} and empty.blocks == {}
    assert empty.layout is None and empty.headline is None


def test_only_what_was_answered_is_filled_in() -> None:
    read = read_answers({"started__types": {"type": "noul", "noul": 0.6}})
    assert read == TickAnswers(started={"types": 0.6})


@pytest.mark.parametrize("raw", [None, [], [("still_on_topic", GOOD_NOUL)], "still_on_topic", 3, 0.5, True, set()])
def test_answers_that_are_not_a_mapping_read_as_no_answers(raw: Any) -> None:
    assert read_answers(raw) == TickAnswers()


@pytest.mark.parametrize("wrap", [dict, OrderedDict, UserDict, MappingProxyType], ids=lambda wrap: wrap.__name__)
def test_any_kind_of_mapping_is_read(wrap: Any) -> None:
    raw = wrap({name: wrap(answer) for name, answer in FULL_RAW.items()})
    assert read_answers(raw) == FULL_READ


def test_a_json_text_of_the_answers_reads_the_same_after_parsing() -> None:
    assert read_answers(json.loads(json.dumps(FULL_RAW))) == FULL_READ


def test_an_answer_without_a_type_is_read_by_its_fields() -> None:
    raw = {
        "still_on_topic": {"noul": 0.5},
        "covered__a.b": {"score": 2},
        "layout": {"choice": "rows", "probabilities": {"rows": 0.7}},
        "layout_fits": {"noul": 1},
    }
    assert read_answers(raw) == TickAnswers(
        still_on_topic=0.5, covered={"a.b": 0.5}, layout=ChoiceRead("rows", 0.7, 1.0)
    )


def test_extra_fields_in_an_answer_are_ignored() -> None:
    answer = {"type": "noul", "noul": 0.66, "confidence": 0.1, "explanation": "because", "nested": {"a": [1]}}
    assert read_answers({"handing_off": answer}) == TickAnswers(handing_off=0.66)


NOUL_NAMES = ["still_on_topic", "handing_off", "only_previewing", "started__types", "about__b-price"]

BAD_NOULS = [
    pytest.param(None, id="null instead of an answer"),
    pytest.param("0.9", id="text instead of an answer"),
    pytest.param(0.9, id="a bare number instead of an answer"),
    pytest.param(True, id="true instead of an answer"),
    pytest.param([], id="an empty list"),
    pytest.param(["noul", 0.9], id="a list"),
    pytest.param({}, id="an empty object"),
    pytest.param({"type": "noul"}, id="no noul field"),
    pytest.param({"type": "noul", "noul": None}, id="noul is null"),
    pytest.param({"type": "noul", "noul": True}, id="noul is true"),
    pytest.param({"type": "noul", "noul": False}, id="noul is false"),
    pytest.param({"type": "noul", "noul": "0.9"}, id="noul is text"),
    pytest.param({"type": "noul", "noul": ""}, id="noul is empty text"),
    pytest.param({"type": "noul", "noul": [0.9]}, id="noul is a list"),
    pytest.param({"type": "noul", "noul": {"p": 0.9}}, id="noul is an object"),
    pytest.param({"type": "noul", "noul": NAN}, id="noul is NaN"),
    pytest.param({"type": "noul", "noul": INF}, id="noul is infinity"),
    pytest.param({"type": "noul", "noul": -INF}, id="noul is minus infinity"),
    pytest.param({"type": "noul", "noul": 1.0000001}, id="noul just above one"),
    pytest.param({"type": "noul", "noul": -0.0000001}, id="noul just below zero"),
    pytest.param({"type": "noul", "noul": 1.5}, id="noul above one"),
    pytest.param({"type": "noul", "noul": 93}, id="noul as a percentage"),
    pytest.param({"type": "noul", "noul": -1}, id="noul is minus one"),
    pytest.param({"type": "noul", "noul": 2}, id="noul is two"),
    pytest.param({"type": "noul", "noul": 10**400}, id="noul too large for a float"),
    pytest.param({"type": "score", "noul": 0.9}, id="type says score"),
    pytest.param({"type": "choice", "noul": 0.9}, id="type says choice"),
    pytest.param({"type": "box", "noul": 0.9}, id="type says box"),
    pytest.param({"type": "NOUL", "noul": 0.9}, id="type in capitals"),
    pytest.param({"type": "", "noul": 0.9}, id="type is empty"),
    pytest.param({"type": 7, "noul": 0.9}, id="type is a number"),
    pytest.param({"type": ["noul"], "noul": 0.9}, id="type is a list"),
    pytest.param({"type": "noul", "score": 3.0}, id="a score where a noul was asked"),
    pytest.param({"type": "noul", "Noul": 0.9}, id="field name in capitals"),
    pytest.param({"type": "noul", "probability": 0.9}, id="another field name"),
]


@pytest.mark.parametrize("name", NOUL_NAMES)
@pytest.mark.parametrize("bad", BAD_NOULS)
def test_a_malformed_yes_no_answer_counts_as_not_answered(name: str, bad: Any) -> None:
    control = "started__limits"
    with_good = read_answers({name: GOOD_NOUL, control: GOOD_NOUL})
    with_bad = read_answers({name: bad, control: GOOD_NOUL})

    assert with_good != with_bad, "the good answer must be read, or this test proves nothing"
    assert with_bad == TickAnswers(started={"limits": 0.9}), "only the control answer may be left"


@pytest.mark.parametrize(
    "value, expected",
    [
        (0, 0.0),
        (1, 1.0),
        (0.0, 0.0),
        (1.0, 1.0),
        (-0.0, 0.0),
        (0.5, 0.5),
        (0.3, 0.3),
        (0.7, 0.7),
        (1e-300, 1e-300),
        (5e-324, 5e-324),
        (0.9999999999999999, 0.9999999999999999),
    ],
)
def test_a_yes_no_answer_at_the_edges_is_read_exactly(value: Any, expected: float) -> None:
    answer = {"type": "noul", "noul": value}
    read = read_answers({"still_on_topic": answer, "started__a": answer})
    assert read.still_on_topic == expected
    assert read.started == {"a": expected}
    assert type(read.still_on_topic) is float and type(read.started["a"]) is float
    assert math.copysign(1.0, read.still_on_topic) == 1.0, "minus zero must not reach the screen"


BAD_SCORES = [
    pytest.param(None, id="null instead of an answer"),
    pytest.param(3.0, id="a bare number instead of an answer"),
    pytest.param("3", id="text instead of an answer"),
    pytest.param([3.0], id="a list"),
    pytest.param({}, id="an empty object"),
    pytest.param({"type": "score"}, id="no score field"),
    pytest.param({"type": "score", "score": None}, id="score is null"),
    pytest.param({"type": "score", "score": True}, id="score is true"),
    pytest.param({"type": "score", "score": "3"}, id="score is text"),
    pytest.param({"type": "score", "score": [3]}, id="score is a list"),
    pytest.param({"type": "score", "score": {"0": 1.0}}, id="score is an object"),
    pytest.param({"type": "score", "score": NAN}, id="score is NaN"),
    pytest.param({"type": "score", "score": INF}, id="score is infinity"),
    pytest.param({"type": "score", "score": -INF}, id="score is minus infinity"),
    pytest.param({"type": "score", "score": 10**400}, id="score too large for a float"),
    pytest.param({"type": "noul", "score": 3.0}, id="type says noul"),
    pytest.param({"type": "choice", "score": 3.0}, id="type says choice"),
    pytest.param({"type": "score", "noul": 0.9}, id="a noul where a score was asked"),
    pytest.param({"type": "score", "Score": 3.0}, id="field name in capitals"),
    pytest.param({"type": "score", "probabilities": {"3": 1.0}, "confidence": 1.0}, id="probabilities but no score"),
    pytest.param({"type": "score", "probabilities": {"0": 0.9, "4": 0.1}}, id="the lowest level but no score"),
    pytest.param({"type": "score", "score": NAN, "probabilities": {"0": 0.9, "4": 0.1}}, id="NaN with a lowest level"),
    pytest.param({"type": "noul", "score": 3.0, "probabilities": {"0": 0.9}}, id="type says noul, with a lowest level"),
]


@pytest.mark.parametrize("bad", BAD_SCORES)
def test_a_malformed_score_counts_as_not_answered(bad: Any) -> None:
    with_good = read_answers({"covered__price.compare": GOOD_SCORE, "covered__end.ask": GOOD_SCORE})
    with_bad = read_answers({"covered__price.compare": bad, "covered__end.ask": GOOD_SCORE})

    assert with_good == TickAnswers(covered={"price.compare": 0.75, "end.ask": 0.75})
    assert with_bad == TickAnswers(covered={"end.ask": 0.75})


@pytest.mark.parametrize(
    "score, coverage",
    [
        (0, 0.0),
        (0.0, 0.0),
        (-0.0, 0.0),
        (1, 0.25),
        (1.5, 0.375),
        (1.7, 1.7 / 4),
        (2, 0.5),
        (3.999, 3.999 / 4),
        (4, 1.0),
        (4.0, 1.0),
        (4.0000001, 1.0),
        (5, 1.0),
        (93, 1.0),
        (1e308, 1.0),
        (10**30, 1.0),
        (-0.0000001, 0.0),
        (-0.5, 0.0),
        (-3, 0.0),
        (-1e308, 0.0),
    ],
)
def test_a_score_becomes_coverage_between_zero_and_one(score: Any, coverage: float) -> None:
    read = read_answers({"covered__price.compare": {"type": "score", "score": score}})
    assert read.covered == {"price.compare": coverage}
    assert type(read.covered["price.compare"]) is float
    assert math.copysign(1.0, read.covered["price.compare"]) == 1.0


def test_coverage_is_the_score_over_the_top_level() -> None:
    for level in range(keys.TOP_LEVEL + 1):
        read = read_answers({"covered__x": {"type": "score", "score": level}})
        assert read.covered["x"] == level / keys.TOP_LEVEL


def test_a_scale_with_one_level_gives_no_coverage_and_no_error(monkeypatch: pytest.MonkeyPatch) -> None:
    assert read_answers({"covered__x": GOOD_SCORE}).covered == {"x": 0.75}
    monkeypatch.setattr(keys, "TOP_LEVEL", 0)
    assert read_answers({"covered__x": GOOD_SCORE, "still_on_topic": GOOD_NOUL}) == TickAnswers(still_on_topic=0.9)


def score_with(probabilities: Any, score: float = 1.6) -> dict[str, Any]:
    """A Score answer with the given `probabilities`."""
    return {"type": "score", "score": score, "confidence": 0.5, "probabilities": probabilities}


@pytest.mark.parametrize(
    "probabilities, lowest",
    [
        pytest.param({"0": 0.6, "1": 0.0, "2": 0.0, "3": 0.0, "4": 0.4}, 0.6, id="levels as text, as on the wire"),
        pytest.param({0: 0.6, 1: 0.0, 2: 0.0, 3: 0.0, 4: 0.4}, 0.6, id="levels as whole numbers, as the SDK gives them"),
        pytest.param({"4": 0.4, "0": 0.6}, 0.6, id="in another order"),
        pytest.param({"0": 0.6}, 0.6, id="only the lowest level"),
        pytest.param({"0": 0}, 0.0, id="a whole zero"),
        pytest.param({"0": 1}, 1.0, id="a whole one"),
        pytest.param({"0": -0.0}, 0.0, id="minus zero"),
        pytest.param({"0": 0.5}, 0.5, id="one half"),
        pytest.param({"0": 5e-324}, 5e-324, id="the smallest number above zero"),
        pytest.param({"0": 0.3, 0: 0.9}, 0.3, id="both spellings: the wire's own comes first"),
        pytest.param(MappingProxyType({"0": 0.25, "4": 0.75}), 0.25, id="any kind of mapping"),
    ],
)
def test_a_score_gives_the_probability_of_its_lowest_level(probabilities: Any, lowest: float) -> None:
    read = read_answers({"covered__price.compare": score_with(probabilities)})
    assert read == TickAnswers(covered={"price.compare": 0.4}, not_mentioned={"price.compare": lowest})
    assert type(read.not_mentioned["price.compare"]) is float
    assert math.copysign(1.0, read.not_mentioned["price.compare"]) == 1.0, "minus zero must not reach the rules"


UNREADABLE_LEVELS = [
    pytest.param(None, id="null"),
    pytest.param([], id="an empty list"),
    pytest.param([0.6, 0.0, 0.0, 0.0, 0.4], id="a list by position"),
    pytest.param([["0", 0.6], ["4", 0.4]], id="pairs"),
    pytest.param("0", id="text"),
    pytest.param(0.6, id="a bare number"),
    pytest.param(True, id="true"),
    pytest.param({}, id="an empty object"),
    pytest.param({"1": 0.6, "4": 0.4}, id="no lowest level"),
    pytest.param({"Not mentioned at all": 0.6}, id="the level by its words"),
    pytest.param({"00": 0.6}, id="the level as 00"),
    pytest.param({"0.0": 0.6}, id="the level as 0.0"),
    pytest.param({" 0": 0.6}, id="the level with a space"),
    pytest.param({0.5: 0.6}, id="a level between two levels"),
    pytest.param({"0": None}, id="lowest is null"),
    pytest.param({"0": True}, id="lowest is true"),
    pytest.param({"0": False}, id="lowest is false"),
    pytest.param({"0": "0.6"}, id="lowest is text"),
    pytest.param({"0": [0.6]}, id="lowest is a list"),
    pytest.param({"0": {"p": 0.6}}, id="lowest is an object"),
    pytest.param({"0": NAN}, id="lowest is NaN"),
    pytest.param({"0": INF}, id="lowest is infinity"),
    pytest.param({"0": -0.0000001}, id="lowest just below zero"),
    pytest.param({"0": 1.0000001}, id="lowest just above one"),
    pytest.param({"0": 60}, id="lowest as a percentage"),
    pytest.param({"0": 10**400}, id="lowest too large for a float"),
    pytest.param({"0": "0.6", 0: 0.6}, id="the wire's spelling unreadable, the other one not tried"),
]


@pytest.mark.parametrize("probabilities", UNREADABLE_LEVELS)
def test_a_score_whose_lowest_level_cannot_be_read_gives_its_coverage_alone(probabilities: Any) -> None:
    control = score_with({"0": 0.25, "4": 0.75}, score=3.0)
    read = read_answers({"covered__price.compare": score_with(probabilities), "covered__end.ask": control})
    assert read == TickAnswers(covered={"price.compare": 0.4, "end.ask": 0.75}, not_mentioned={"end.ask": 0.25})


def test_a_score_without_probabilities_gives_its_coverage_alone() -> None:
    read = read_answers({"covered__price.compare": {"type": "score", "score": 1.6}})
    assert read == TickAnswers(covered={"price.compare": 0.4})


def test_the_lowest_level_is_never_guessed_from_the_other_levels() -> None:
    """Four levels that add up to 0.4 leave 0.6 for the lowest one. The reader reports what was sent, not that sum."""
    read = read_answers({"covered__x": score_with({"1": 0.1, "2": 0.1, "3": 0.1, "4": 0.1})})
    assert read.covered == {"x": 0.4} and read.not_mentioned == {}


def test_only_a_score_gives_a_lowest_level() -> None:
    raw = {
        "started__types": {"type": "noul", "noul": 0.9, "probabilities": {"0": 0.9}},
        "about__b-price": {"type": "noul", "noul": 0.9, "probabilities": {"0": 0.9}},
        "layout": {"type": "choice", "choice": "0", "probabilities": {"0": 0.9}},
        "still_on_topic": {"type": "noul", "noul": 0.9, "probabilities": {"0": 0.9}},
    }
    assert read_answers(raw).not_mentioned == {}


def test_the_lowest_level_is_read_from_the_answers_the_sdk_types_build(sdk: Any) -> None:
    """The SDK's own answer type, dumped both ways a client can dump it, gives the same reading."""
    wire = {
        "type": "score",
        "score": 1.6,
        "confidence": 0.5,
        "legend": {str(i): level for i, level in enumerate(keys.SCORE_LEVELS)},
        "probabilities": {"0": 0.6, "1": 0.0, "2": 0.0, "3": 0.0, "4": 0.4},
    }
    _, response = send_offline(sdk, STATE, {"covered__x": dict(ask(make_deck(), on_screen="price")["covered__price.compare"])}, {"covered__x": wire})
    answer = response.answers["covered__x"]
    for dumped in (answer.model_dump(), answer.model_dump(mode="json")):
        assert read_answers({"covered__x": dumped}) == TickAnswers(covered={"x": 0.4}, not_mentioned={"x": 0.6})


BAD_CHOICES = [
    pytest.param(None, id="null instead of an answer"),
    pytest.param("rows", id="text instead of an answer"),
    pytest.param(["rows", 0.8], id="a list"),
    pytest.param({}, id="an empty object"),
    pytest.param({"type": "choice"}, id="no fields"),
    pytest.param({"type": "choice", "choice": "rows"}, id="no probabilities"),
    pytest.param({"type": "choice", "choice": "rows", "confidence": 0.9}, id="confidence but no probabilities"),
    pytest.param({"type": "choice", "probabilities": {"rows": 0.8}}, id="no choice"),
    pytest.param({"type": "choice", "choice": None, "probabilities": {"rows": 0.8}}, id="choice is null"),
    pytest.param({"type": "choice", "choice": 3, "probabilities": {3: 0.8, "3": 0.8}}, id="choice is a number"),
    pytest.param({"type": "choice", "choice": True, "probabilities": {True: 0.8}}, id="choice is true"),
    pytest.param({"type": "choice", "choice": ["rows"], "probabilities": {"rows": 0.8}}, id="choice is a list"),
    pytest.param({"type": "choice", "choice": "rows", "probabilities": None}, id="probabilities is null"),
    pytest.param({"type": "choice", "choice": "rows", "probabilities": []}, id="probabilities is a list"),
    pytest.param({"type": "choice", "choice": "rows", "probabilities": [["rows", 0.8]]}, id="probabilities as pairs"),
    pytest.param({"type": "choice", "choice": "rows", "probabilities": "rows"}, id="probabilities is text"),
    pytest.param({"type": "choice", "choice": "rows", "probabilities": 0.8}, id="probabilities is a number"),
    pytest.param({"type": "choice", "choice": "rows", "probabilities": {}}, id="probabilities is empty"),
    pytest.param({"type": "choice", "choice": "rows", "probabilities": {"numbers": 0.9}}, id="no probability for the option"),
    pytest.param({"type": "choice", "choice": "rows", "probabilities": {"Rows": 0.8, "rows ": 0.8}}, id="option spelt differently"),
    pytest.param({"type": "choice", "choice": "rows", "probabilities": {"rows": None}}, id="its probability is null"),
    pytest.param({"type": "choice", "choice": "rows", "probabilities": {"rows": True}}, id="its probability is true"),
    pytest.param({"type": "choice", "choice": "rows", "probabilities": {"rows": "0.8"}}, id="its probability is text"),
    pytest.param({"type": "choice", "choice": "rows", "probabilities": {"rows": NAN}}, id="its probability is NaN"),
    pytest.param({"type": "choice", "choice": "rows", "probabilities": {"rows": INF}}, id="its probability is infinity"),
    pytest.param({"type": "choice", "choice": "rows", "probabilities": {"rows": 1.5}}, id="its probability above one"),
    pytest.param({"type": "choice", "choice": "rows", "probabilities": {"rows": 80}}, id="its probability as a percentage"),
    pytest.param({"type": "choice", "choice": "rows", "probabilities": {"rows": -0.1}}, id="its probability below zero"),
    pytest.param({"type": "noul", "choice": "rows", "probabilities": {"rows": 0.8}}, id="type says noul"),
    pytest.param({"type": "score", "choice": "rows", "probabilities": {"rows": 0.8}}, id="type says score"),
    pytest.param({"type": "choice", "noul": 0.8}, id="a noul where a choice was asked"),
]


@pytest.mark.parametrize("name, fits_name", [("layout", "layout_fits"), ("headline", "headline_fits")])
@pytest.mark.parametrize("bad", BAD_CHOICES)
def test_a_malformed_choice_counts_as_not_answered_whatever_its_companion_says(name: str, fits_name: str, bad: Any) -> None:
    with_good = read_answers({name: GOOD_LAYOUT, fits_name: GOOD_NOUL, "still_on_topic": GOOD_NOUL})
    with_bad = read_answers({name: bad, fits_name: GOOD_NOUL, "still_on_topic": GOOD_NOUL})

    assert getattr(with_good, name) == ChoiceRead("rows", 0.8, 0.9)
    assert with_bad == TickAnswers(still_on_topic=0.9)


@pytest.mark.parametrize(
    "answer, expected",
    [
        pytest.param(
            {"type": "choice", "choice": "rows", "probabilities": {"rows": 0.8}},
            ChoiceRead("rows", 0.8, None),
            id="no confidence field",
        ),
        pytest.param(
            {"type": "choice", "choice": "rows", "confidence": 0.05, "probabilities": {"numbers": 0.2, "rows": 0.8}},
            ChoiceRead("rows", 0.8, None),
            id="confidence far from the probability",
        ),
        pytest.param(
            {"type": "choice", "choice": "rows", "probabilities": {"rows": 1}},
            ChoiceRead("rows", 1.0, None),
            id="a whole number as the probability",
        ),
        pytest.param(
            {"type": "choice", "choice": "rows", "probabilities": {"rows": 0}},
            ChoiceRead("rows", 0.0, None),
            id="probability zero",
        ),
        pytest.param(
            {"type": "choice", "choice": "rows", "probabilities": {"rows": 0.8, "numbers": "junk", "x": None}},
            ChoiceRead("rows", 0.8, None),
            id="the other options are not checked",
        ),
        pytest.param(
            {"type": "choice", "choice": "mystery", "probabilities": {"mystery": 0.9}},
            ChoiceRead("mystery", 0.9, None),
            id="an option the deck does not have is left to the rules",
        ),
        pytest.param(
            {"type": "choice", "choice": "rows", "probabilities": {"rows": 0.3, "numbers": 0.7}},
            ChoiceRead("rows", 0.3, None),
            id="the stated choice is read even when another option is higher",
        ),
        pytest.param(
            {"type": "choice", "choice": "größe 🎯", "probabilities": {"größe 🎯": 0.6}},
            ChoiceRead("größe 🎯", 0.6, None),
            id="an option name in another script",
        ),
    ],
)
def test_a_choice_is_read_from_its_choice_and_that_options_probability(answer: Any, expected: ChoiceRead) -> None:
    assert read_answers({"layout": answer}) == TickAnswers(layout=expected)
    assert read_answers({"headline": answer}) == TickAnswers(headline=expected)


@pytest.mark.parametrize("bad", BAD_NOULS)
def test_a_malformed_companion_leaves_the_choice_without_a_fit(bad: Any) -> None:
    read = read_answers({"layout": GOOD_LAYOUT, "layout_fits": bad, "headline": GOOD_LAYOUT, "headline_fits": GOOD_NOUL})
    assert read.layout == ChoiceRead("rows", 0.8, None)
    assert read.headline == ChoiceRead("rows", 0.8, 0.9)


def test_a_companion_without_its_choice_is_nothing() -> None:
    assert read_answers({"layout_fits": GOOD_NOUL, "headline_fits": GOOD_NOUL}) == TickAnswers()


def test_each_companion_belongs_to_its_own_choice() -> None:
    read = read_answers({"layout": GOOD_LAYOUT, "headline": GOOD_LAYOUT, "headline_fits": {"type": "noul", "noul": 0.25}})
    assert read.layout == ChoiceRead("rows", 0.8, None)
    assert read.headline == ChoiceRead("rows", 0.8, 0.25)


@pytest.mark.parametrize(
    "name",
    [
        "",
        "foo",
        "started",
        "started_types",
        "started__",
        "covered__",
        "about__",
        "Still_on_topic",
        "STILL_ON_TOPIC",
        " still_on_topic",
        "still_on_topic ",
        "layout_fit",
        "layouts",
        "block__b-price",
        "c_0_0",
    ],
)
def test_a_name_that_is_not_ours_is_ignored(name: str) -> None:
    for answer in (GOOD_NOUL, GOOD_SCORE, GOOD_LAYOUT):
        assert read_answers({name: answer, "handing_off": GOOD_NOUL}) == TickAnswers(handing_off=0.9)


def test_names_that_are_not_text_are_ignored() -> None:
    raw: dict[Any, Any] = {1: GOOD_NOUL, None: GOOD_NOUL, ("started__a",): GOOD_NOUL, 2.5: GOOD_SCORE, True: GOOD_LAYOUT}
    raw["only_previewing"] = GOOD_NOUL
    assert read_answers(raw) == TickAnswers(only_previewing=0.9)


def test_ids_are_kept_exactly_as_they_were_asked() -> None:
    raw = {
        "started__ex-guardrails": GOOD_NOUL,
        "started__a__b": GOOD_NOUL,
        "started__日本語": GOOD_NOUL,
        "covered__ex-guardrails.threshold": GOOD_SCORE,
        "covered__with space.and.dots": GOOD_SCORE,
        "about__b-größe 🎯": GOOD_NOUL,
    }
    assert read_answers(raw) == TickAnswers(
        started={"ex-guardrails": 0.9, "a__b": 0.9, "日本語": 0.9},
        covered={"ex-guardrails.threshold": 0.75, "with space.and.dots": 0.75},
        blocks={"b-größe 🎯": 0.9},
    )


class Hostile(Mapping):  # type: ignore[type-arg]
    """A mapping that fails when it is read: the worst an answer could be."""

    def __getitem__(self, key: Any) -> Any:
        raise RuntimeError("this answer cannot be read")

    def __iter__(self) -> Any:
        return iter(("type", "noul"))

    def __len__(self) -> int:
        return 2


class Unlistable(Hostile):
    """A mapping that cannot even list what it holds."""

    def items(self) -> Any:
        raise RuntimeError("these answers cannot be listed")


def test_an_answer_that_fails_when_read_costs_only_itself() -> None:
    raw = {"still_on_topic": Hostile(), "started__types": GOOD_NOUL, "layout": Hostile(), "covered__x": Hostile()}
    assert read_answers(raw) == TickAnswers(started={"types": 0.9})


def test_answers_that_cannot_be_listed_read_as_no_answers() -> None:
    assert read_answers(Unlistable()) == TickAnswers()


# -------------------------------------------------------------- properties, by hypothesis

LABEL = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=6)
WORDS = st.text(max_size=30)


@st.composite
def decks(draw: Any) -> Deck:
    """A small deck with any text in it, blank text included."""
    slides = []
    for index, name in enumerate(draw(st.lists(LABEL, min_size=1, max_size=6, unique=True))):
        slide_id = f"s-{name}"
        points = tuple(
            TalkingPoint(f"{slide_id}.{point}", draw(WORDS), draw(st.booleans()))
            for point in draw(st.lists(LABEL, max_size=3, unique=True))
        )
        slides.append(Slide(slide_id, index, draw(WORDS), "Part", draw(WORDS), points, draw(st.booleans())))
    blocks = tuple(
        Block(f"b-{name}", "fact", draw(WORDS), "Label", "Text") for name in draw(st.lists(LABEL, max_size=4, unique=True))
    )
    layouts = tuple(Layout(f"l-{name}", draw(WORDS), (), 1, 4) for name in draw(st.lists(LABEL, max_size=4, unique=True)))
    headlines = tuple(Headline(f"h-{name}", "Text", draw(WORDS)) for name in draw(st.lists(LABEL, max_size=4, unique=True)))
    return Deck(slides=tuple(slides), blocks=blocks, headlines=headlines, layouts=layouts)


@settings(max_examples=150, deadline=None)
@given(deck=decks(), data=st.data())
def test_any_deck_gives_the_specified_questions_which_the_sdk_accepts_and_the_reader_reads_back(
    deck: Deck, data: Any
) -> None:
    normalize = pytest.importorskip("typesafe_sdk._core.questions").normalize_questions
    on_screen = data.draw(st.sampled_from([slide.id for slide in deck.slides] + [COMPOSED]))
    mode = data.draw(st.sampled_from(["talk", "qa"]))
    point_ids = [point.id for slide in deck.slides for point in slide.points]
    covered = set(data.draw(st.lists(st.sampled_from(point_ids), unique=True))) if point_ids else set()
    tick = data.draw(st.integers(min_value=-10, max_value=10**9))

    questions = build_questions(deck=deck, on_screen=on_screen, mode=mode, covered=covered, tick=tick)

    assert set(questions) == expected_names(deck, on_screen, mode, covered)
    assert json.loads(json.dumps(questions, allow_nan=False)) == questions
    assert normalize(questions) == questions
    for name, question in questions.items():
        text = text_of(question)
        assert question["type"] == expected_type(name)
        assert text.count('"') == (2 if keys.parse_key(name)[0] in keys.PREFIXES else 0)
        assert BACKTICKED.findall(text) and set(BACKTICKED.findall(text)) <= {"just_said", "on_this_slide", "on_screen.topic"}
    for name, source in (("layout", deck.layouts), ("headline", deck.headlines)):
        if source and mode == "qa":
            ids = [item.id for item in source]
            shift = tick % len(ids)
            assert list(questions[name]["criteria"]) == ids[shift:] + ids[:shift]
            fits = questions[f"{name}_fits"]["instructions"]
            assert list(fits[f"{name}s"].items()) == list(questions[name]["criteria"].items())
    assert read_answers(wire_answers(questions)) == expected_read(questions)


JSON_LEAVES = (
    st.none()
    | st.booleans()
    | st.integers(min_value=-(10**30), max_value=10**30)
    | st.just(10**400)
    | st.floats(allow_nan=True, allow_infinity=True)
    | st.text(max_size=8)
    | st.sampled_from(["noul", "score", "choice", "rows", "numbers", "h-careful"])
)
ANSWER_FIELDS = st.sampled_from(
    ["type", "noul", "score", "choice", "probabilities", "confidence", "legend", "rows", "numbers", "h-careful", "x"]
)
JSON_VALUES = st.recursive(
    JSON_LEAVES,
    lambda children: st.lists(children, max_size=4) | st.dictionaries(ANSWER_FIELDS, children, max_size=6),
    max_leaves=12,
)
ANSWER_NAMES = (
    st.sampled_from(keys.SINGLE)
    | st.builds(lambda prefix, rest: prefix + rest, st.sampled_from(sorted(keys.PREFIXES.values())), st.text(max_size=6))
    | st.text(max_size=10)
)


def numbers_in(read: TickAnswers) -> list[float]:
    """Every number a `TickAnswers` holds."""
    found = [read.still_on_topic, read.handing_off, read.only_previewing]
    found += list(read.started.values()) + list(read.covered.values()) + list(read.blocks.values())
    for choice in (read.layout, read.headline):
        if choice is not None:
            found += [choice.probability, choice.fits]
    return [number for number in found if number is not None]


@settings(max_examples=400, deadline=None)
@given(raw=st.dictionaries(ANSWER_NAMES, JSON_VALUES, max_size=12))
def test_whatever_arrives_the_reader_never_raises_and_never_invents_an_answer(raw: dict[str, Any]) -> None:
    read = read_answers(raw)

    assert isinstance(read, TickAnswers)
    for number in numbers_in(read):
        assert type(number) is float and math.isfinite(number) and 0.0 <= number <= 1.0
    # Whatever was read has an answer of the right name behind it.
    for name in ("still_on_topic", "handing_off", "asks_next", "only_previewing"):
        if getattr(read, name) is not None:
            assert isinstance(raw.get(name), dict) and getattr(read, name) == raw[name]["noul"]
    for prefix, found in (("started__", read.started), ("covered__", read.covered), ("about__", read.blocks)):
        for subject in found:
            assert subject and isinstance(raw.get(prefix + subject), dict)
    for name, choice in (("layout", read.layout), ("headline", read.headline)):
        if choice is not None:
            assert raw[name]["choice"] == choice.choice
            assert raw[name]["probabilities"][choice.choice] == choice.probability
            assert choice.fits is None or choice.fits == raw[f"{name}_fits"]["noul"]
        else:
            assert choice is None


@settings(max_examples=200, deadline=None)
@given(raw=JSON_VALUES)
def test_any_json_value_in_place_of_the_answers_is_read_without_an_error(raw: Any) -> None:
    read = read_answers(raw)
    assert isinstance(read, TickAnswers)
    if not isinstance(raw, dict):
        assert read == TickAnswers()


PROBABILITY = st.floats(min_value=0.0, max_value=1.0, allow_nan=False)
ID = st.text(min_size=1, max_size=8)


@settings(max_examples=200, deadline=None)
@given(
    singles=st.fixed_dictionaries({}, optional={name: PROBABILITY for name in ("still_on_topic", "handing_off", "asks_next", "only_previewing")}),
    started=st.dictionaries(ID, PROBABILITY, max_size=5),
    blocks=st.dictionaries(ID, PROBABILITY, max_size=5),
    scores=st.dictionaries(ID, st.floats(min_value=0.0, max_value=4.0, allow_nan=False), max_size=5),
    layout=st.none() | st.tuples(ID, PROBABILITY, st.none() | PROBABILITY),
    seed=st.integers(min_value=0, max_value=10**6),
)
def test_well_formed_answers_always_read_back_exactly(
    singles: dict[str, float],
    started: dict[str, float],
    blocks: dict[str, float],
    scores: dict[str, float],
    layout: tuple[str, float, float | None] | None,
    seed: int,
) -> None:
    raw: dict[str, dict[str, Any]] = {name: {"type": "noul", "noul": p} for name, p in singles.items()}
    raw |= {f"started__{slide}": {"type": "noul", "noul": p} for slide, p in started.items()}
    raw |= {f"about__{block}": {"type": "noul", "noul": p} for block, p in blocks.items()}
    raw |= {f"covered__{point}": {"type": "score", "score": score, "confidence": 0.5} for point, score in scores.items()}
    expected_layout = None
    if layout is not None:
        option, probability, fits = layout
        raw["layout"] = {"type": "choice", "choice": option, "confidence": 0.0, "probabilities": {option: probability}}
        if fits is not None:
            raw["layout_fits"] = {"type": "noul", "noul": fits}
        expected_layout = ChoiceRead(option, probability, fits)
    names = list(raw)
    random.Random(seed).shuffle(names)

    read = read_answers({name: raw[name] for name in names})

    assert read == TickAnswers(
        still_on_topic=singles.get("still_on_topic"),
        handing_off=singles.get("handing_off"),
        asks_next=singles.get("asks_next"),
        only_previewing=singles.get("only_previewing"),
        started=started,
        covered={point: score / 4 for point, score in scores.items()},
        blocks=blocks,
        layout=expected_layout,
    )


# ------------------------------------------------- together with the rules (frozen contract)


def quiet_answers(questions: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """A low answer to every yes/no question, so a test can raise only the ones it is about."""
    return {name: {"type": "noul", "noul": 0.05} for name, question in questions.items() if question["type"] == "noul"}


def test_read_answers_feed_the_rules_and_a_hand_off_advances() -> None:
    deck = make_deck()
    rules = Rules(deck, make_settings(), on_screen="price", now=0.0)
    questions = build_questions(deck=deck, on_screen=rules.on_screen, mode=rules.mode, covered=rules.covered, tick=0)
    raw = quiet_answers(questions)

    assert rules.tick(read_answers(raw), now=100.0).action == "stay"

    raw["handing_off"] = {"type": "noul", "noul": 0.9}
    raw["started__types"] = {"type": "noul", "noul": 0.92}
    decision = rules.tick(read_answers(raw), now=101.0)
    assert (decision.action, decision.rule, decision.target) == ("advance", "handoff", "types")
    assert rules.on_screen == "types"


def test_a_point_that_reaches_the_coverage_threshold_is_not_asked_about_again() -> None:
    deck = make_deck()
    rules = Rules(deck, make_settings(), on_screen="price", now=0.0)
    first = build_questions(deck=deck, on_screen=rules.on_screen, mode=rules.mode, covered=rules.covered, tick=0)
    assert {"covered__price.per_million", "covered__price.output_free"} <= set(first)

    raw = {
        "covered__price.per_million": {"type": "score", "score": 1.5},  # exactly covered_at: 1.5 of 4 is 0.375
        "covered__price.output_free": {"type": "score", "score": 1.49},  # just below it
    }
    rules.tick(read_answers(raw), now=1.0)
    assert rules.covered == {"price.per_million"}

    second = build_questions(deck=deck, on_screen=rules.on_screen, mode=rules.mode, covered=rules.covered, tick=1)
    assert "covered__price.per_million" not in second
    assert {"covered__price.output_free", "covered__price.compare"} <= set(second)


@pytest.mark.parametrize(
    "fits, expected_layout",
    [
        pytest.param(0.9, "rows", id="any layout fits, so the choice is read"),
        pytest.param(0.2, "numbers", id="no layout fits, so the choice is not read"),
        pytest.param(None, "numbers", id="no companion answer, so the choice is not read"),
    ],
)
def test_a_layout_choice_reaches_the_rules_only_with_its_companion(fits: float | None, expected_layout: str) -> None:
    deck = make_deck()
    rules = Rules(deck, make_settings(), on_screen="price", now=0.0, mode="qa")
    decision = None
    for tick in range(3):  # the options change order on every tick, and the pick is by name
        questions = build_questions(deck=deck, on_screen=rules.on_screen, mode=rules.mode, covered=rules.covered, tick=tick)
        raw = quiet_answers(questions)
        raw["about__b-price"] = raw["about__b-speed"] = {"type": "noul", "noul": 0.9}
        order = list(questions["layout"]["criteria"])
        raw["layout"] = {
            "type": "choice",
            "choice": "rows",
            "confidence": 0.5,
            "probabilities": {option: (0.8 if option == "rows" else 0.2) for option in order},
        }
        raw["headline"] = {
            "type": "choice",
            "choice": "h-numbers",
            "confidence": 0.7,
            "probabilities": {"h-numbers": 0.85, "h-careful": 0.15},
        }
        raw["headline_fits"] = {"type": "noul", "noul": 0.95}
        if fits is None:
            del raw["layout_fits"]
        else:
            raw["layout_fits"] = {"type": "noul", "noul": fits}
        decision = rules.tick(read_answers(raw), now=100.0 + tick)

    assert decision is not None and decision.action == "offer_composed" and decision.offer is not None
    assert decision.offer.layout == expected_layout
    assert decision.offer.headline == "h-numbers"
    assert set(decision.offer.blocks) == {"b-price", "b-speed"}


# ------------------------------------------------------------------------- size guard


def longest_sentence(deck: Deck) -> tuple[int, str, str]:
    """The longest sentence any question about this deck can have, with the question's name and the sentence."""
    longest = (0, "", "")
    for mode in ("talk", "qa"):
        for on_screen in [slide.id for slide in deck.slides] + [COMPOSED]:
            questions = build_questions(deck=deck, on_screen=on_screen, mode=mode, covered=(), tick=0)  # type: ignore[arg-type]
            for name, question in questions.items():
                sentences = [text_of(question)]
                if question["type"] == "choice":
                    sentences += [text for text in question["criteria"].values() if text is not None]
                for sentence in sentences:
                    longest = max(longest, (len(sentence), name, sentence))
    return longest


def test_the_questions_about_the_small_deck_are_short() -> None:
    length, name, sentence = longest_sentence(make_deck())
    assert 0 < length < LIMIT, f"{name} is {length} characters long: {sentence}"
    assert length < 160  # the templates themselves are short; most of a question is the deck's own text


def test_the_size_guard_notices_a_long_topic() -> None:
    long_topic = "a very long topic " * 30
    deck = replace(make_deck(), slides=make_deck().slides + (Slide("long", 5, "Long", "Part", long_topic),))
    length, name, _ = longest_sentence(deck)
    assert length >= LIMIT and name == "started__long"


def test_no_question_about_the_real_deck_is_longer_than_the_limit() -> None:
    if not (REPO / "deck" / "talk.json").exists():
        pytest.skip("deck/talk.json does not exist yet, so there is no real deck to measure.")
    load_deck = pytest.importorskip("director.deck").load_deck
    deck = load_deck(str(REPO / "deck"))

    length, name, sentence = longest_sentence(deck)

    assert length > 0, "the real deck gave no questions at all"
    assert length < LIMIT, f"{name} is {length} characters long, and the limit is {LIMIT}: {sentence}"
