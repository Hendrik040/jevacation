"""What the deck states about itself matches the settings and the rules the director runs with.

The deck tells the audience how it decides: on the slide `patterns`, in the talking points the
presenter says out loud, in the practice text, and on composed slides ("two agreeing ticks", the
price of a call). Those sentences live in tools/build_slides.py, deck/talk.json,
deck/rehearsal.json and deck/blocks.json. The numbers live in settings.toml and the order of
the rules in director/rules.py, so tuning a setting or moving a rule could silently turn a
sentence on screen into a false one, in front of the people who build Jev.

The first tests compare the numbers. The second group plays each sentence against the rules
themselves, with the settings the repository ships. A test that fails names the sentence to change.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from director import keys
from director.config import load_settings
from director.questions import build_questions
from director.rules import NOT_MENTIONED_WINS, Rules
from tests.helpers import answers, make_deck

ROOT = Path(__file__).resolve().parents[2]
BLOCKS_FILE = ROOT / "deck" / "blocks.json"
SLIDES_FILE = ROOT / "deck" / "slides.json"
TALK_FILE = ROOT / "deck" / "talk.json"
REHEARSAL_FILE = ROOT / "deck" / "rehearsal.json"
SETTINGS_FILE = ROOT / "settings.toml"

T0 = 100.0
"""A time at which a `Rules` made at time zero is past every timer."""

SCREEN_CLAIM = "A yes keeps the slide. Only a spoken hand-off gets past it."
GUARD_CLAIM = 'A score is not trusted alone. At 0.5 or more on "not mentioned", a talking point stays open.'
COMPOSITE_CLAIM = "Each talking point is scored on its own. Code calls a slide finished when every must-say one is covered."
"""Three sentences of the slide `patterns`, as they stand on screen. A fourth names the bars, and
`test_the_patterns_slide_states_the_bars_the_rules_use` builds it from the settings."""

SECOND_SIGNAL_CLAIM = "One confident answer never moves a slide on its own"
SECOND_SIGNALS = "a second tick, a spoken hand-off or the checklist has to agree."
"""What the presenter says on that slide about a single answer: it is in the speaker notes, in a
talking point and in the practice text, and no longer on screen."""

PATTERN_PAGES = (
    "Speculative fan-out",
    "Screen with a Noul first",
    "Companion Noul",
    "Routing by confidence",
    "Routing by probability",
    "Composite scoring",
)
"""The titles of the six pattern pages of TypeSafe's documentation (docs.typesafe.ai/patterns/),
as read on 2026-11-25. A test cannot read them again, so this is the record of what was read."""

NUMBER_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six"}


@pytest.fixture(scope="module")
def blocks() -> dict[str, dict]:
    """The blocks of deck/blocks.json by id."""
    if not BLOCKS_FILE.is_file():
        pytest.skip("deck/blocks.json is not there")
    library = json.loads(BLOCKS_FILE.read_text(encoding="utf-8"))
    return {block["id"]: block for block in library["blocks"]}


@pytest.fixture(scope="module")
def settings():
    """The settings the repository ships with."""
    return load_settings(SETTINGS_FILE)


def shown(block: dict) -> str:
    """Everything of a block that reaches the screen, in lower case."""
    return " ".join(str(block.get(part, "")) for part in ("label", "text", "detail")).lower()


def test_the_block_about_agreeing_ticks_states_the_real_counts(blocks: dict[str, dict], settings) -> None:
    block = blocks.get("deck-ticks")
    if block is None:
        pytest.skip("the block deck-ticks is not in the library")
    text = shown(block)
    next_ticks = NUMBER_WORDS[settings.thresholds.next_ticks]
    other_ticks = NUMBER_WORDS[settings.thresholds.other_ticks]
    assert f"next slide needs {next_ticks} agreeing ticks" in text, (
        f"settings.toml asks for {settings.thresholds.next_ticks} ticks before the next slide, "
        "and the block deck-ticks in deck/blocks.json says something else"
    )
    assert f"any other slide {other_ticks}" in text, (
        f"settings.toml asks for {settings.thresholds.other_ticks} ticks before any other slide, "
        "and the block deck-ticks in deck/blocks.json says something else"
    )


def test_the_price_block_states_the_price_the_cost_estimates_use(blocks: dict[str, dict], settings) -> None:
    block = blocks.get("price")
    if block is None:
        pytest.skip("the block price is not in the library")
    price = settings.jev.price_per_million_input_tokens_usd
    assert block["text"] == f"${price:g}", (
        f"settings.toml prices a million input tokens at ${price:g}, and the block price shows {block['text']}"
    )
    assert "million input tokens" in shown(block)


# ----------------------------------------------------------------------------------------------
# The bars the deck names
# ----------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def slides() -> dict[str, dict]:
    """The slides of deck/slides.json by id: the text on screen and the speaker notes."""
    if not SLIDES_FILE.is_file():
        pytest.skip("deck/slides.json is not there")
    return {slide["id"]: slide for slide in json.loads(SLIDES_FILE.read_text(encoding="utf-8"))["slides"]}


@pytest.fixture(scope="module")
def points() -> dict[str, str]:
    """The talking points of deck/talk.json: id to text."""
    talk = json.loads(TALK_FILE.read_text(encoding="utf-8"))
    return {point["id"]: point["text"] for entry in talk["slides"].values() for point in entry.get("points", [])}


@pytest.fixture(scope="module")
def practice() -> dict[str, str]:
    """The practice text of deck/rehearsal.json: slide id to everything said on it."""
    script = json.loads(REHEARSAL_FILE.read_text(encoding="utf-8"))
    return {part["slide"]: " ".join(part["say"]) for part in script["parts"] if "slide" in part}


def test_the_patterns_slide_states_the_bars_the_rules_use(slides: dict[str, dict], settings) -> None:
    t = settings.thresholds
    bars = f"{t.finished_next_started:g} once a slide is finished, {t.next_started:g} before that, {t.other_started:g} to jump"
    assert bars in slides["patterns"]["text"], (
        f"settings.toml has finished_next_started={t.finished_next_started:g}, next_started={t.next_started:g} and "
        f"other_started={t.other_started:g}. The slide patterns (tools/build_slides.py) must say: {bars}"
    )


def test_the_talk_states_the_same_bars_wherever_it_names_them(
    slides: dict[str, dict], points: dict[str, str], practice: dict[str, str], settings
) -> None:
    t = settings.thresholds
    bars = (
        f"{t.next_started:g} for the next slide, {t.finished_next_started:g} once the slide is finished"
    )
    jump = f"{t.other_started:g} for any other slide"
    places = {
        "the speaker notes of the slide patterns (tools/build_slides.py)": slides["patterns"]["notes"],
        "the talking point patterns.probability-routing (deck/talk.json)": points["patterns.probability-routing"],
        "the practice text of the slide patterns (deck/rehearsal.json)": practice["patterns"],
    }
    for where, text in places.items():
        assert bars in text and jump in text, f"{where} must say: {bars} ... {jump}"


def test_the_windows_on_the_slides_show_the_rule_for_the_next_slide_with_its_real_numbers(
    slides: dict[str, dict], settings
) -> None:
    """Two slides show an example of the live window. The rule in it is the one for the next slide."""
    t = settings.thresholds
    rule = f"next ≥ {t.next_started:g} on {t.next_ticks} ticks"
    for slide_id, lead in (("hook", "rule fired: "), ("fanout-live", "rule: ")):
        assert lead + rule in slides[slide_id]["text"], f"The window on the slide {slide_id} must show: {lead}{rule}"


def test_the_practice_text_says_the_talking_points_about_the_rules_word_for_word(
    points: dict[str, str], practice: dict[str, str]
) -> None:
    """The simulated practice talk can only cover a point the practice text really says."""
    assert points["fanout-live.two-signals"] in practice["fanout-live"]
    assert points["patterns.second-signal"] in practice["patterns"]
    # The practice text opens this one differently ("Take routing by probability."), and says the rest as written.
    lead, claim = points["patterns.probability-routing"].split(" means ", 1)
    assert lead.lower() in practice["patterns"].lower() and claim.lower() in practice["patterns"].lower()


# ----------------------------------------------------------------------------------------------
# The sentences about the rules, played against the rules
# ----------------------------------------------------------------------------------------------


def new_rules(settings, on_screen: str = "price") -> Rules:
    """The rules on the small test deck, with the settings the repository ships, past every timer at `T0`."""
    return Rules(make_deck(), settings, on_screen=on_screen, mode="talk", now=0.0)


def moved(decision) -> bool:
    return decision.action in ("advance", "jump")


PRICE_DONE = {"price.per_million": 1.0, "price.output_free": 1.0}
"""Both must-say points of the slide `price` of the test deck, fully covered."""


def test_the_sentences_about_the_rules_are_on_the_slide(slides: dict[str, dict]) -> None:
    """The tests below are about these sentences. If the slide says something else, they must be read again."""
    text = slides["patterns"]["text"]
    for claim in (SCREEN_CLAIM, GUARD_CLAIM, COMPOSITE_CLAIM):
        assert claim in text, f"The slide patterns (tools/build_slides.py) no longer says: {claim}"


def test_the_presenter_says_that_one_answer_never_moves_a_slide(
    slides: dict[str, dict], points: dict[str, str], practice: dict[str, str]
) -> None:
    """The sentence about a single answer is spoken, not shown. The tests below play it against the rules."""
    places = {
        "the speaker notes of the slide patterns (tools/build_slides.py)": slides["patterns"]["notes"],
        "the talking point patterns.second-signal (deck/talk.json)": points["patterns.second-signal"],
        "the practice text of the slide patterns (deck/rehearsal.json)": practice["patterns"],
    }
    for where, text in places.items():
        assert SECOND_SIGNAL_CLAIM in text and SECOND_SIGNALS in text, where


def test_the_slide_names_the_six_patterns_by_the_titles_of_their_pages(slides: dict[str, dict]) -> None:
    """Each row of the slide carries the title of one pattern page, in the order of the list above.

    The slide used to call one of them "Confidence-gated routing", which is the title of a link on
    another page, and it put the sentence about the bars under it. The page with that subject is
    "Routing by probability". "Routing by confidence" is about a Score.
    """
    text = slides["patterns"]["text"]
    places = [text.find(title) for title in PATTERN_PAGES]
    assert all(place >= 0 for place in places), dict(zip(PATTERN_PAGES, places))
    assert places == sorted(places)
    assert "Confidence-gated" not in text and "confidence gating" not in slides["patterns"]["notes"].lower()
    bars = text[text.find("Routing by probability") : text.find("Composite scoring")]
    assert "The bar follows the risk" in bars, "the bars belong to the row Routing by probability"
    guard = text[text.find("Routing by confidence") : text.find("Routing by probability")]
    assert GUARD_CLAIM in guard, "the guard on a Score belongs to the row Routing by confidence"


def test_a_yes_to_still_on_topic_keeps_the_slide_whatever_else_jev_says(settings) -> None:
    """"A yes keeps the slide": the next slide and another slide at 1.0 for ten ticks, every point covered."""
    t = settings.thresholds
    r = new_rules(settings)
    everything = answers(still=t.still_on_topic, started={"types": 1.0, "limits": 1.0, "end": 1.0}, covered=PRICE_DONE)
    decisions = [r.tick(everything, T0 + i) for i in range(10)]
    assert not any(moved(d) for d in decisions)
    assert {d.rule for d in decisions} == {"still_on_topic"}


def test_only_a_spoken_hand_off_gets_past_a_yes_to_still_on_topic(settings) -> None:
    t = settings.thresholds
    r = new_rules(settings)
    d = r.tick(answers(still=1.0, handing_off=t.handoff, started={"types": t.handoff}), T0)
    assert (d.action, d.rule, d.target) == ("advance", "handoff", "types")


@pytest.mark.parametrize(
    "single",
    [
        pytest.param(dict(started={"types": 1.0}), id="the next slide has started"),
        pytest.param(dict(started={"limits": 1.0}), id="a later slide has started"),
        pytest.param(dict(started={"end": 1.0}), id="the last slide has started"),
        pytest.param(dict(handing_off=1.0), id="the presenter is handing off"),
        pytest.param(dict(previewing=1.0), id="the presenter is only previewing"),
        pytest.param(dict(still=0.0), id="the presenter has left the topic"),
        pytest.param(dict(covered={"price.per_million": 1.0}), id="one must-say point is covered"),
        pytest.param(dict(covered={"price.compare": 1.0}), id="a nice-to-have point is covered"),
    ],
)
def test_one_answer_never_moves_a_slide(settings, single: dict) -> None:
    r = new_rules(settings)
    d = r.tick(answers(**single), T0)
    assert not moved(d), f"{SECOND_SIGNAL_CLAIM!r} is said on the slide patterns, and one answer moved the slide: {d.rule}"


def test_a_second_tick_a_hand_off_or_the_checklist_is_what_agrees(settings) -> None:
    t = settings.thresholds
    assert t.next_ticks >= 2 and t.other_ticks >= 2, (
        f"{SECOND_SIGNAL_CLAIM!r} is said on the slide patterns. With next_ticks or other_ticks at 1 it is false."
    )

    # A second tick: the next slide at its bar, tick after tick.
    r = new_rules(settings)
    ticks = [r.tick(answers(started={"types": t.next_started}), T0 + i) for i in range(t.next_ticks)]
    assert [moved(d) for d in ticks] == [False] * (t.next_ticks - 1) + [True] and ticks[-1].rule == "next_started"

    # A spoken hand-off: one tick, two answers.
    r = new_rules(settings)
    d = r.tick(answers(handing_off=t.handoff, started={"types": t.handoff}), T0)
    assert moved(d) and d.rule == "handoff"

    # The checklist: every must-say point covered, and the next slide at the lower bar.
    r = new_rules(settings)
    d = r.tick(answers(covered=PRICE_DONE, started={"types": t.finished_next_started}), T0)
    assert moved(d) and d.rule == "finished"


def test_each_bar_is_where_the_slide_says_it_is(settings) -> None:
    """"0.5 once a slide is finished, 0.7 before that, 0.85 to jump", each hit exactly and missed by a hair."""
    t = settings.thresholds

    def below(x: float) -> float:
        return math.nextafter(x, -math.inf)

    def ever_moves(first: dict, n: int = 8) -> bool:
        r = new_rules(settings)
        return any(moved(r.tick(answers(**first), T0 + i)) for i in range(n))

    assert ever_moves(dict(covered=PRICE_DONE, started={"types": t.finished_next_started}))
    assert not ever_moves(dict(covered=PRICE_DONE, started={"types": below(t.finished_next_started)}))

    assert ever_moves(dict(started={"types": t.next_started}))
    assert not ever_moves(dict(started={"types": below(t.next_started)}))

    assert ever_moves(dict(started={"limits": t.other_started}))
    assert not ever_moves(dict(started={"limits": below(t.other_started)}))


def test_a_talking_point_stays_open_while_not_mentioned_has_half_the_probability(settings) -> None:
    """"At 0.5 or more on "not mentioned", a talking point stays open", hit exactly and missed by a hair."""
    assert f"At {NOT_MENTIONED_WINS:g} or more" in GUARD_CLAIM, (
        f"director.rules.NOT_MENTIONED_WINS is {NOT_MENTIONED_WINS:g}, and the slide patterns names another number"
    )
    point = "price.per_million"
    full = {point: 1.0}

    r = new_rules(settings)
    r.tick(answers(covered=full, not_mentioned={point: NOT_MENTIONED_WINS}), T0)
    assert point not in r.covered, "the highest coverage there is, and the point must still be open"
    r.tick(answers(covered=full, not_mentioned={point: 1.0}), T0 + 1)
    assert point not in r.covered
    r.tick(answers(covered=full, not_mentioned={point: math.nextafter(NOT_MENTIONED_WINS, -math.inf)}), T0 + 2)
    assert point in r.covered

    # The guard needs the probability of the lowest level. An answer without one follows its coverage.
    r = new_rules(settings)
    r.tick(answers(covered={point: settings.thresholds.covered_at}), T0)
    assert point in r.covered


def test_a_slide_is_finished_when_every_must_say_point_is_covered_and_only_then(settings) -> None:
    """"Each talking point is scored on its own. Code calls a slide finished when every must-say one is covered."""
    deck = make_deck()
    asked = build_questions(deck=deck, on_screen="price", mode="talk", covered=(), tick=0)
    scores = {name: question for name, question in asked.items() if name.startswith(keys.COVERED)}
    points_of_price = [point.id for point in deck.slide("price").points]
    assert sorted(scores) == sorted(keys.covered_key(point_id) for point_id in points_of_price)
    assert {question["type"] for question in scores.values()} == {"score"}, "every talking point is a Score of its own"

    # One must-say point and the nice-to-have point: a covered nice-to-have does not stand in for a must-say.
    r = new_rules(settings)
    r.tick(answers(covered={"price.per_million": 1.0, "price.compare": 1.0}), T0)
    assert not r.finished("price")

    # Both must-say points, and the nice-to-have point never mentioned: finished.
    r = new_rules(settings)
    r.tick(answers(covered=PRICE_DONE), T0)
    assert r.finished("price") and "price.compare" not in r.covered

    # A slide without a must-say point is never finished: there is nothing to tick off.
    assert not new_rules(settings, on_screen="limits").finished("limits")


def test_staying_put_is_the_default(settings) -> None:
    r = new_rules(settings)
    for i in range(5):
        d = r.tick(answers(), T0 + i)
        assert (d.action, d.rule) == ("stay", "stay")


def test_the_block_about_agreeing_ticks_names_the_two_cases_where_one_tick_is_enough(blocks: dict[str, dict]) -> None:
    """The block says two ticks for the next slide. Both rules that need only one are named beside it."""
    block = blocks.get("deck-ticks")
    if block is None:
        pytest.skip("the block deck-ticks is not in the library")
    assert "a spoken hand-off or a finished checklist needs only one" in shown(block)

