"""Example tests for the rules engine: tables that follow the specification line by line.

The specification is the module docstring of `director/rules.py`, the summaries in `RULES`, the
docstrings of the public methods of `Rules` and the docstrings in `director/config.py`. The
property tests in `test_rules_properties.py` check the same engine on random sessions. This file
holds the examples a person can read: for every rule a case where it fires, the exact value at
which each threshold and timer starts to count, and which rule wins when two could both match.

How the examples are built
--------------------------
- `new()` makes a `Rules` at time zero with the small deck from `tests.helpers`. The slide on
  screen is `price` (the second of five) unless a test says otherwise. Ticks happen around
  `T0`, far past every timer, so a timer only matters in a test that sets it up.
- `below(x)` and `above(x)` are the nearest numbers on either side of `x`. "At or above" means
  `>=`, so a rule must fire at `x`, and must not fire at `below(x)`.
- The lead of a jump is a difference of two numbers. Its boundary tests use eighths (0.875,
  0.625, a lead of 0.25) so that the difference is exact.
"""

from __future__ import annotations

import json
import math
from typing import Any

import pytest

from director.rules import COMPOSED, NO_ANSWER, NOT_MENTIONED_WINS, RULE_IDS, RULES, STALE, Rules, offer_title
from director.types import (
    Block,
    ChoiceRead,
    ComposedOffer,
    Decision,
    Deck,
    Headline,
    Layout,
    Slide,
    TalkingPoint,
    TickAnswers,
    TrayItem,
)
from tests.helpers import SLIDE_IDS, answers, make_deck, make_settings

T0 = 100.0
"""A time at which a `Rules` made at time zero is past every timer."""

PRICE_COVERED = {"price.per_million": 1.0, "price.output_free": 1.0}
"""Both must-say points of the slide `price`, fully covered."""

TWO_STATS = {"b-price": 0.9, "b-speed": 0.8}
"""Two blocks of the kind `stat`, both clearly about the question."""

DASHES = (chr(0x2014), chr(0x2013))
"""The em-dash and the en-dash, which text shown to a person must not contain."""


def below(x: float) -> float:
    """The nearest number below `x`."""
    return math.nextafter(x, -math.inf)


def above(x: float) -> float:
    """The nearest number above `x`."""
    return math.nextafter(x, math.inf)


def new(on: str = "price", mode: str = "talk", *, now: float = 0.0, deck: Deck | None = None, **sections: Any) -> Rules:
    """A `Rules` on the small deck, with some settings replaced, for example `thresholds={"next_ticks": 1}`."""
    settings = make_settings(**sections)
    return Rules(deck or make_deck(), settings, on_screen=on, mode=mode, now=now)  # type: ignore[arg-type]


def repeat(rules: Rules, answer: TickAnswers, times: int, *, end: float = T0, step: float = 1.0) -> list[Decision]:
    """Tick `times` times with the same answers, `step` seconds apart, the last tick at `end`."""
    return [rules.tick(answer, end - (times - 1 - i) * step) for i in range(times)]


def rule_ids(decisions: list[Decision]) -> list[str]:
    """The rule of each decision, for short assertions."""
    return [d.rule for d in decisions]


def outcome(d: Decision) -> tuple[str, str, str | None]:
    """The three fields that say what a decision did."""
    return d.action, d.rule, d.target


def offered(rules: Rules, *, end: float = T0, **answer: Any) -> Decision:
    """Tick three times in Q&A mode with two matching blocks (or `answer`). Returns the third decision."""
    answer.setdefault("blocks", TWO_STATS)
    return repeat(rules, answers(**answer), 3, end=end)[-1]


# ----------------------------------------------------------------------------------------------
# The table of rules
# ----------------------------------------------------------------------------------------------


def test_the_rules_are_tried_in_the_documented_order() -> None:
    assert [rule.id for rule in RULES] == [
        "paused",
        "manual_hold",
        "cooldown",
        "handoff",
        "min_on_screen",
        "asked_next",
        "still_on_topic",
        "next_started",
        "finished",
        "other_started",
        "compose",
        "stay",
    ]


@pytest.mark.parametrize(
    "rule_id, modes",
    [
        ("paused", ("talk", "qa")),
        ("manual_hold", ("talk", "qa")),
        ("cooldown", ("talk", "qa")),
        ("handoff", ("talk",)),
        ("min_on_screen", ("talk", "qa")),
        ("asked_next", ("talk",)),
        ("still_on_topic", ("talk", "qa")),
        ("next_started", ("talk",)),
        ("finished", ("talk",)),
        ("other_started", ("talk", "qa")),
        ("compose", ("qa",)),
        ("stay", ("talk", "qa")),
        ("no_answer", ("talk", "qa")),
        ("stale", ("talk", "qa")),
    ],
)
def test_each_rule_names_the_modes_it_can_fire_in(rule_id: str, modes: tuple[str, ...]) -> None:
    by_id = {rule.id: rule for rule in RULES + (NO_ANSWER, STALE)}
    assert by_id[rule_id].modes == modes


def test_rule_ids_lists_every_rule_once_with_no_answer_and_stale_last() -> None:
    assert RULE_IDS == tuple(rule.id for rule in RULES) + ("no_answer", "stale")
    assert len(set(RULE_IDS)) == len(RULE_IDS) == 14


@pytest.mark.parametrize("rule", RULES + (NO_ANSWER, STALE), ids=lambda rule: rule.id)
def test_every_summary_is_a_plain_sentence(rule: Any) -> None:
    assert rule.summary.endswith(".")
    assert rule.summary[0].isupper() or rule.summary.split()[0] in ("handing_off", "asks_next", "still_on_topic")
    assert not any(dash in rule.summary for dash in DASHES)


# ----------------------------------------------------------------------------------------------
# Making a Rules
# ----------------------------------------------------------------------------------------------


def test_a_new_rules_starts_on_the_first_slide_in_talk_mode_with_nothing_remembered() -> None:
    r = Rules(make_deck(), make_settings())
    assert (r.on_screen, r.return_to, r.mode, r.paused) == ("intro", "intro", "talk", False)
    assert (r.offer, r.showing, r.covered, r.streaks()) == (None, None, set(), {})
    assert r.hold_left(0.0) == 0.0
    assert r.next_slide() is not None and r.next_slide().id == "price"


def test_a_new_rules_can_start_on_any_slide_and_in_qa_mode() -> None:
    r = Rules(make_deck(), make_settings(), on_screen="limits", now=7.5, mode="qa")
    assert (r.on_screen, r.return_to, r.mode, r.shown_at) == ("limits", "limits", "qa", 7.5)
    assert r.next_slide() is None


def test_rules_refuses_an_empty_deck() -> None:
    with pytest.raises(ValueError, match="no slides"):
        Rules(Deck(slides=()), make_settings())


def test_rules_refuses_a_deck_with_a_slide_called_composed() -> None:
    slides = (Slide("opening", 0, "Opening", "A", "the opening"), Slide(COMPOSED, 1, "Composed", "A", "something"))
    with pytest.raises(ValueError, match="composed"):
        Rules(Deck(slides=slides), make_settings())


@pytest.mark.parametrize("start", ["nope", "", "PRICE", "price ", COMPOSED, "príce", "x" * 10_000])
def test_rules_refuses_a_starting_slide_that_is_not_in_the_deck(start: str) -> None:
    with pytest.raises(KeyError):
        Rules(make_deck(), make_settings(), on_screen=start)


def test_a_deck_of_one_slide_never_changes_slide_by_a_rule() -> None:
    r = Rules(Deck(slides=(Slide("only", 0, "Only", "A", "the only topic"),)), make_settings())
    strong = answers(handing_off=1.0, started={"only": 1.0}, covered={"x": 1.0})
    assert rule_ids(repeat(r, strong, 5)) == ["stay"] * 5
    assert r.on_screen == "only" and r.next_slide() is None


# ----------------------------------------------------------------------------------------------
# Every rule fires, and the order between them
#
# `WINNING` holds, for each rule that changes something, answers that make it fire when they are
# given on `TICKS_NEEDED` ticks in a row. `prepared(state)` makes a `Rules` in which one of the
# four "stay" rules above them already applies. Evidence is counted on every tick, whatever is
# decided, so the counts are full on the last tick and only the order decides.
# ----------------------------------------------------------------------------------------------

WINNING: dict[str, dict[str, Any]] = {
    "handoff": dict(handing_off=0.9, started={"types": 0.9}),
    "next_started": dict(started={"types": 0.9}),
    "finished": dict(covered=PRICE_COVERED, started={"types": 0.6}),
    "other_started": dict(started={"limits": 0.9}),
    "compose": dict(blocks=TWO_STATS),
}
TICKS_NEEDED = {"handoff": 1, "next_started": 2, "finished": 1, "other_started": 3, "compose": 3}
OUTCOME: dict[str, tuple[str, str | None]] = {
    "handoff": ("advance", "types"),
    "next_started": ("advance", "types"),
    "finished": ("advance", "types"),
    "other_started": ("jump", "limits"),
    "compose": ("offer_composed", None),
}
CHANGING_RULES = tuple(WINNING)


def prepared(state: str | None, mode: str) -> Rules:
    """A `Rules` with `price` on screen in which `state` applies from `T0 - 3` until after `T0`."""
    if state is None:
        return new("price", mode)
    if state == "paused":
        r = new("price", mode)
        r.set_paused(True)
        return r
    if state == "manual_hold":
        r = new("price", mode)
        assert r.key("price", T0 - 3) is False  # the same slide: a hold, and no cooldown
        return r
    if state == "cooldown":
        r = new("intro", "talk")
        d = r.tick(answers(handing_off=0.9, started={"price": 0.9}), T0 - 3)
        assert outcome(d) == ("advance", "handoff", "price")
        r.set_mode(mode, T0 - 3)  # type: ignore[arg-type]
        return r
    if state == "min_on_screen":
        return new("price", mode, now=T0 - 3)
    raise AssertionError(state)


def play(rule: str, state: str | None = None, **last: Any) -> tuple[Rules, Decision]:
    """Give the winning answers of `rule` on as many ticks as it needs, ending at `T0`.

    `last` replaces or adds answers on the last tick only.
    """
    r = prepared(state, "qa" if rule == "compose" else "talk")
    n = TICKS_NEEDED[rule]
    for d in repeat(r, answers(**WINNING[rule]), n - 1, end=T0 - 1):
        assert d.action == "stay"
    return r, r.tick(answers(**{**WINNING[rule], **last}), T0)


@pytest.mark.parametrize("rule", CHANGING_RULES)
def test_each_rule_that_changes_something_fires(rule: str) -> None:
    r, d = play(rule)
    action, target = OUTCOME[rule]
    assert outcome(d) == (action, rule, target)
    if rule == "compose":
        assert r.on_screen == "price", "A composed slide is put in the tray. It is never shown by a rule."
        assert d.offer is not None and r.offer is d.offer
    else:
        assert r.on_screen == target and d.offer is None and r.offer is None


@pytest.mark.parametrize("rule", CHANGING_RULES)
def test_one_tick_short_of_the_count_nothing_changes(rule: str) -> None:
    r = prepared(None, "qa" if rule == "compose" else "talk")
    decisions = repeat(r, answers(**WINNING[rule]), TICKS_NEEDED[rule] - 1)
    assert all(outcome(d) == ("stay", "stay", None) for d in decisions)
    assert r.on_screen == "price" and r.offer is None


@pytest.mark.parametrize("mode", ["talk", "qa"])
def test_staying_is_the_default_when_nothing_was_answered(mode: str) -> None:
    r = new("price", mode)
    d = r.tick(answers(), T0)
    assert outcome(d) == ("stay", "stay", None)
    assert d.offer is None and dict(d.evidence) == {}
    assert r.on_screen == "price"


@pytest.mark.parametrize(
    "almost",
    [
        dict(handing_off=1.0),  # a hand-off with no word about the next slide
        dict(handing_off=1.0, started={"limits": below(0.85)}),  # a hand-off, but not to the next slide
        dict(started={"types": below(0.7)}),
        dict(started={"limits": below(0.85)}),
        dict(covered=PRICE_COVERED),  # finished, but no word about the next slide
        dict(covered=PRICE_COVERED, started={"types": below(0.5)}),
        dict(still=below(0.7)),
        dict(previewing=1.0),
        dict(blocks={"b-price": 1.0, "b-speed": 1.0}),  # blocks are read in Q&A mode only
        dict(layout=ChoiceRead("rows", 1.0, 1.0), headline=ChoiceRead("h-numbers", 1.0, 1.0)),
    ],
)
def test_answers_that_are_almost_enough_stay_however_often_they_come(almost: dict[str, Any]) -> None:
    r = new("price")
    assert rule_ids(repeat(r, answers(**almost), 6)) == ["stay"] * 6
    assert r.on_screen == "price" and r.offer is None


@pytest.mark.parametrize("state", ["paused", "manual_hold", "cooldown", "min_on_screen"])
@pytest.mark.parametrize("rule", CHANGING_RULES)
def test_the_four_stay_rules_at_the_top_block_the_rules_below_them(state: str, rule: str) -> None:
    r, d = play(rule, state)
    if state == "min_on_screen" and rule == "handoff":
        # The one exception in the order: an explicit hand-off does not wait for min_on_screen_s.
        assert outcome(d) == ("advance", "handoff", "types")
        return
    assert outcome(d) == ("stay", state, None)
    assert r.on_screen == "price" and r.offer is None and d.offer is None


def test_paused_beats_the_manual_hold_and_the_cooldown() -> None:
    r = new("price")
    r.key("types", T0)  # starts both the hold and the cooldown
    assert r.tick(answers(), T0 + 1).rule == "manual_hold"
    r.set_paused(True)
    assert outcome(r.tick(answers(handing_off=1.0, started={"limits": 1.0}), T0 + 1)) == ("stay", "paused", None)


def test_the_manual_hold_beats_the_cooldown() -> None:
    r = new("price")
    r.key("types", T0)
    d = r.tick(answers(), T0 + 1)  # 1 s after the change: inside the cooldown and inside the hold
    assert d.rule == "manual_hold"
    assert d.evidence["seconds_left"] == 9.0


def test_the_cooldown_beats_min_on_screen() -> None:
    r = prepared("cooldown", "talk")
    d = r.tick(answers(), T0)  # 3 s after the change: inside both
    assert d.rule == "cooldown"
    assert d.evidence["seconds_left"] == 1.0


def test_min_on_screen_beats_still_on_topic() -> None:
    r = prepared("min_on_screen", "talk")
    d = r.tick(answers(still=1.0), T0)
    assert d.rule == "min_on_screen"
    assert d.evidence["seconds_left"] == 3.0


@pytest.mark.parametrize("extra", [dict(still=1.0), dict(previewing=1.0), dict(still=1.0, previewing=1.0)])
def test_a_hand_off_is_not_stopped_by_still_on_topic_or_by_only_previewing(extra: dict[str, float]) -> None:
    r, d = play("handoff", **extra)
    assert outcome(d) == ("advance", "handoff", "types")
    assert r.on_screen == "types"


def test_a_hand_off_does_not_wait_for_min_on_screen_but_waits_for_the_cooldown() -> None:
    r = new("intro", now=T0)
    go = lambda slide: answers(handing_off=0.9, started={slide: 0.9})  # noqa: E731
    assert outcome(r.tick(go("price"), T0)) == ("advance", "handoff", "price")  # the slide was up for 0 s
    assert outcome(r.tick(go("types"), below(T0 + 4.0))) == ("stay", "cooldown", None)
    assert outcome(r.tick(go("types"), T0 + 4.0)) == ("advance", "handoff", "types")  # up for 4 s, less than 6


@pytest.mark.parametrize("rule", ["next_started", "finished", "other_started", "compose"])
def test_still_on_topic_beats_the_rules_below_it(rule: str) -> None:
    r, d = play(rule, still=0.7)
    assert outcome(d) == ("stay", "still_on_topic", None)
    assert r.on_screen == "price" and r.offer is None
    _, without = play(rule, still=below(0.7))
    assert without.rule == rule, "Just below the threshold the rule underneath decides."


@pytest.mark.parametrize("rule", ["next_started", "finished", "other_started"])
def test_only_previewing_blocks_the_three_rules_that_move_on_started(rule: str) -> None:
    r, d = play(rule, previewing=0.7)
    assert outcome(d) == ("stay", "stay", None)
    assert r.on_screen == "price"
    _, just_below = play(rule, previewing=below(0.7))
    assert just_below.rule == rule
    _, not_asked = play(rule, previewing=None)
    assert not_asked.rule == rule


def test_only_previewing_is_read_against_yes_above() -> None:
    answer = dict(started={"types": 0.9}, previewing=0.5)
    strict = new("price", thresholds={"yes_above": 0.5})
    assert rule_ids(repeat(strict, answers(**answer), 3)) == ["stay", "stay", "stay"]
    loose = new("price", thresholds={"yes_above": 0.75})
    assert rule_ids(repeat(loose, answers(**answer), 2)) == ["stay", "next_started"]


def test_only_previewing_does_not_stop_a_composed_slide_from_being_offered() -> None:
    _, d = play("compose", previewing=1.0)
    assert d.rule == "compose"


def test_next_started_beats_finished() -> None:
    r = new("price")
    both = answers(covered=PRICE_COVERED, started={"types": 0.9})
    assert r.tick(answers(started={"types": 0.9}), T0 - 1).rule == "stay"
    assert outcome(r.tick(both, T0)) == ("advance", "next_started", "types")
    fresh = new("price")
    assert fresh.tick(both, T0).rule == "finished", "With one tick of evidence only `finished` can fire."


def test_next_started_beats_other_started() -> None:
    def third_tick(second: dict[str, float]) -> Decision:
        r = new("price")
        r.tick(answers(started={"limits": 0.95}), T0 - 2)
        r.tick(answers(started=second), T0 - 1)
        return r.tick(answers(started={"limits": 0.95, "types": 0.7}), T0)

    assert outcome(third_tick({"limits": 0.95, "types": 0.7})) == ("advance", "next_started", "types")
    assert outcome(third_tick({"limits": 0.95})) == ("jump", "other_started", "limits")


def test_finished_beats_other_started() -> None:
    def third_tick(covered: dict[str, float]) -> Decision:
        r = new("price")
        repeat(r, answers(started={"limits": 0.95}), 2, end=T0 - 1)
        return r.tick(answers(started={"limits": 0.95, "types": 0.6}, covered=covered), T0)

    assert outcome(third_tick(PRICE_COVERED)) == ("advance", "finished", "types")
    assert outcome(third_tick({})) == ("jump", "other_started", "limits")


def test_a_jump_beats_a_composed_slide() -> None:
    r = new("price", "qa", thresholds={"no_slide_above": 1.0})
    decisions = repeat(r, answers(started={"limits": 0.9}, blocks=TWO_STATS), 3)
    assert outcome(decisions[-1]) == ("jump", "other_started", "limits")
    assert r.offer is None and r.block_streak("b-price") == 0


# ----------------------------------------------------------------------------------------------
# Which rules can fire in which mode
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rule, answer",
    [
        # 0.84 is enough for every rule about the next slide, and just too little for a jump.
        ("handoff", dict(handing_off=1.0, started={"types": 0.84})),
        ("next_started", dict(started={"types": 0.84})),
        ("finished", dict(covered=PRICE_COVERED, started={"types": 0.84})),
    ],
)
def test_the_three_rules_about_the_next_slide_do_not_fire_in_qa_mode(rule: str, answer: dict[str, Any]) -> None:
    talk = new("price", "talk")
    assert repeat(talk, answers(**answer), TICKS_NEEDED[rule])[-1].rule == rule
    qa = new("price", "qa")
    assert rule_ids(repeat(qa, answers(**answer), 6)) == ["stay"] * 6
    assert qa.on_screen == "price"


def test_compose_does_not_fire_in_talk_mode() -> None:
    r = new("price", "talk")
    assert rule_ids(repeat(r, answers(blocks=TWO_STATS), 5)) == ["stay"] * 5
    assert r.offer is None and r.block_streak("b-price") == 0


@pytest.mark.parametrize("mode", ["talk", "qa"])
def test_other_started_fires_in_both_modes(mode: str) -> None:
    r = new("price", mode)
    decisions = repeat(r, answers(started={"limits": 0.9}), 3)
    assert rule_ids(decisions) == ["stay", "stay", "other_started"]
    assert r.on_screen == "limits"


def test_in_qa_mode_the_next_slide_has_no_special_status() -> None:
    at_next_bar = answers(started={"types": 0.84})  # enough for the next slide in talk mode, not for a jump
    qa = new("price", "qa")
    assert rule_ids(repeat(qa, at_next_bar, 6)) == ["stay"] * 6
    assert qa.streak("types") == 0 and qa.next_slide() is None
    talk = new("price", "talk")
    assert rule_ids(repeat(talk, at_next_bar, 2)) == ["stay", "next_started"]

    qa = new("price", "qa")
    decisions = repeat(qa, answers(started={"types": 0.85}), 3)
    assert [outcome(d) for d in decisions][-1] == ("jump", "other_started", "types")
    assert rule_ids(decisions) == ["stay", "stay", "other_started"], "In Q&A mode it takes other_ticks, not next_ticks."


@pytest.mark.parametrize("mode", ["talk", "qa"])
def test_the_last_slide_has_no_next_and_only_qa_mode_leaves_it_by_a_jump(mode: str) -> None:
    """Seen from the last slide every other slide is an earlier one, and in talk mode no rule goes back."""
    r = new("end", mode)
    assert r.next_slide() is None
    assert rule_ids(repeat(r, answers(handing_off=1.0, covered={"end.ask": 1.0}), 3)) == ["stay"] * 3
    assert r.finished("end") is True
    decisions = repeat(r, answers(started={"price": 0.9}), 3, end=T0 + 10)
    if mode == "talk":
        assert outcome(decisions[-1]) == ("stay", "stay", None)
        assert r.on_screen == "end"
    else:
        assert outcome(decisions[-1]) == ("jump", "other_started", "price")


@pytest.mark.parametrize(
    "on, mode, expected",
    [
        ("intro", "talk", "price"),
        ("price", "talk", "types"),
        ("limits", "talk", "end"),
        ("end", "talk", None),
        ("intro", "qa", None),
        ("price", "qa", None),
        ("end", "qa", None),
    ],
)
def test_next_slide(on: str, mode: str, expected: str | None) -> None:
    nxt = new(on, mode).next_slide()
    assert (nxt.id if nxt is not None else None) == expected


# ----------------------------------------------------------------------------------------------
# The three timers
# ----------------------------------------------------------------------------------------------

HAND_OFF_TO_LIMITS = dict(handing_off=0.9, started={"limits": 0.9})


@pytest.mark.parametrize(
    "hold_s, at, rule",
    [
        (10.0, 50.0, "manual_hold"),
        (10.0, below(60.0), "manual_hold"),
        (10.0, 60.0, "handoff"),
        (10.0, above(60.0), "handoff"),
        (4.5, below(54.5), "manual_hold"),
        (4.5, 54.5, "handoff"),
        (0.0, 50.0, "cooldown"),  # no hold at all: the cooldown of the change is next in the order
    ],
)
def test_the_manual_hold_lasts_exactly_manual_hold_s(hold_s: float, at: float, rule: str) -> None:
    r = new("price", timers={"manual_hold_s": hold_s})
    assert r.key("types", 50.0) is True
    d = r.tick(answers(**HAND_OFF_TO_LIMITS), at)
    assert d.rule == rule
    assert r.on_screen == ("limits" if rule == "handoff" else "types")


@pytest.mark.parametrize(
    "now, left",
    [(49.0, 11.0), (50.0, 10.0), (55.0, 5.0), (59.75, 0.25), (60.0, 0.0), (60.25, 0.0), (1e9, 0.0)],
)
def test_hold_left_counts_down_to_zero_and_never_below(now: float, left: float) -> None:
    r = new("price")
    assert r.hold_left(now) == 0.0, "There is no hold before a key was pressed."
    r.key("price", 50.0)
    assert r.hold_left(now) == left


def test_every_key_press_starts_the_hold_again() -> None:
    r = new("price")
    r.key("types", 50.0)
    r.key("types", 58.0)  # the same slide: nothing changes on screen, the hold starts again
    assert r.hold_left(58.0) == 10.0
    assert r.tick(answers(**HAND_OFF_TO_LIMITS), below(68.0)).rule == "manual_hold"
    assert r.tick(answers(**HAND_OFF_TO_LIMITS), 68.0).rule == "handoff"


def changed_at_50(cause: str) -> Rules:
    """A `Rules` whose slide changed at t=50 for `cause`, with no manual hold and no minimum time on screen."""
    timers = {"manual_hold_s": 0.0, "min_on_screen_s": 0.0}
    if cause == "key":
        r = new("price", timers=timers)
        assert r.key("types", 50.0) is True
    elif cause == "handoff":
        r = new("price", timers=timers)
        assert r.tick(answers(handing_off=0.9, started={"types": 0.9}), 50.0).rule == "handoff"
    elif cause == "jump":
        r = new("price", timers=timers)
        assert repeat(r, answers(started={"limits": 0.9}), 3, end=50.0)[-1].rule == "other_started"
    elif cause == "accept":
        r = new("price", "qa", timers=timers)
        assert offered(r, end=49.0).rule == "compose"
        assert r.accept_offer(50.0) is not None
    elif cause == "back_from_composed":
        r = new("price", "qa", timers=timers)
        assert offered(r, end=39.0).rule == "compose"
        assert r.accept_offer(40.0) is not None
        assert r.set_mode("talk", 50.0) == "price"
    else:
        raise AssertionError(cause)
    return r


@pytest.mark.parametrize("cause", ["key", "handoff", "jump", "accept", "back_from_composed"])
@pytest.mark.parametrize(
    "at, rule", [(50.0, "cooldown"), (below(54.0), "cooldown"), (54.0, "stay"), (above(54.0), "stay")]
)
def test_the_cooldown_lasts_exactly_cooldown_s_after_any_slide_change(cause: str, at: float, rule: str) -> None:
    r = changed_at_50(cause)
    assert outcome(r.tick(answers(), at)) == ("stay", rule, None)


@pytest.mark.parametrize("at, rule", [(below(52.5), "cooldown"), (52.5, "handoff")])
def test_the_cooldown_reads_cooldown_s_from_the_settings(at: float, rule: str) -> None:
    r = new("intro", timers={"cooldown_s": 2.5})
    r.tick(answers(handing_off=0.9, started={"price": 0.9}), 50.0)
    assert r.tick(answers(handing_off=0.9, started={"types": 0.9}), at).rule == rule


def test_a_key_press_that_leaves_the_slide_where_it_is_starts_no_cooldown() -> None:
    r = new("price", timers={"manual_hold_s": 0.0})
    assert r.key("price", T0) is False
    assert outcome(r.tick(answers(handing_off=0.9, started={"types": 0.9}), T0)) == ("advance", "handoff", "types")


@pytest.mark.parametrize(
    "min_s, at, rule",
    [
        (6.0, below(56.0), "min_on_screen"),
        (6.0, 56.0, "next_started"),
        (6.0, above(56.0), "next_started"),
        (5.25, below(55.25), "min_on_screen"),
        (5.25, 55.25, "next_started"),
    ],
)
def test_a_slide_stays_up_for_exactly_min_on_screen_s(min_s: float, at: float, rule: str) -> None:
    r = new("price", now=50.0, timers={"min_on_screen_s": min_s})
    assert r.tick(answers(started={"types": 0.9}), 55.0).rule == "min_on_screen"
    d = r.tick(answers(started={"types": 0.9}), at)
    assert d.rule == rule
    assert r.on_screen == ("types" if rule == "next_started" else "price")


@pytest.mark.parametrize("cause", ["key", "handoff", "jump", "accept", "back_from_composed"])
def test_min_on_screen_counts_from_the_moment_the_slide_was_shown_whoever_showed_it(cause: str) -> None:
    r = changed_at_50(cause)
    assert r.shown_at == 50.0
    assert r.view(53.5)["on_screen_s"] == 3.5


def test_a_key_press_on_the_slide_already_shown_does_not_start_its_time_on_screen_again() -> None:
    r = new("price", now=50.0, timers={"manual_hold_s": 0.0})
    r.tick(answers(started={"types": 0.9}), 54.0)
    assert r.key("price", 55.0) is False  # this sets the count back, so two more ticks are needed
    assert r.shown_at == 50.0
    go = answers(started={"types": 0.9})
    assert rule_ids([r.tick(go, 55.5), r.tick(go, 56.0)]) == ["min_on_screen", "next_started"]


def test_with_every_timer_at_zero_a_rule_can_fire_at_once_and_again_at_once() -> None:
    r = new("intro", now=T0, timers={"manual_hold_s": 0.0, "cooldown_s": 0.0, "min_on_screen_s": 0.0})
    r.key("price", T0)
    done = answers(covered=PRICE_COVERED, started={"types": 0.5})
    assert outcome(r.tick(done, T0)) == ("advance", "finished", "types")
    assert outcome(r.tick(answers(handing_off=0.7, started={"limits": 0.7}), T0)) == ("advance", "handoff", "limits")


@pytest.mark.parametrize(
    "state, at, left",
    [
        ("manual_hold", T0, 7.0),
        ("manual_hold", T0 + 6.75, 0.25),
        ("cooldown", T0, 1.0),
        ("min_on_screen", T0 + 1.5, 1.5),
    ],
)
def test_the_timer_rules_report_the_seconds_left(state: str, at: float, left: float) -> None:
    r = prepared(state, "talk")
    d = r.tick(answers(), at)
    assert d.rule == state
    assert dict(d.evidence) == {"seconds_left": left}


# ----------------------------------------------------------------------------------------------
# handoff
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "handing_off, next_started, fires",
    [
        (0.7, 0.7, True),
        (1.0, 1.0, True),
        (above(0.7), 0.7, True),
        (below(0.7), 1.0, False),
        (1.0, below(0.7), False),
        (below(0.7), below(0.7), False),
        (None, 1.0, False),
        (1.0, None, False),
        (0.0, 0.0, False),
    ],
)
def test_a_hand_off_needs_both_answers_at_or_above_the_threshold(
    handing_off: float | None, next_started: float | None, fires: bool
) -> None:
    # The slide has been up for one second, so min_on_screen holds back asked_next, which a hand-off skips.
    r = new("price", now=T0 - 1.0)
    started = {} if next_started is None else {"types": next_started}
    d = r.tick(answers(handing_off=handing_off, started=started), T0)
    assert outcome(d) == (("advance", "handoff", "types") if fires else ("stay", "min_on_screen", None))
    assert r.on_screen == ("types" if fires else "price")


# ----------------------------------------------------------------------------------------------
# asked_next
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "asks_next, fires",
    [(0.7, True), (above(0.7), True), (1.0, True), (below(0.7), False), (None, False)],
)
def test_asking_to_move_on_advances_without_the_next_slide_being_started(asks_next: float | None, fires: bool) -> None:
    r = new("price")
    d = r.tick(answers(asks_next=asks_next, started={"types": 0.05}), T0)
    assert outcome(d) == (("advance", "asked_next", "types") if fires else ("stay", "stay", None))


def test_asking_to_move_on_reads_its_own_threshold() -> None:
    assert new("price", thresholds={"asked_next": 0.4}).tick(answers(asks_next=0.4, started={"types": 0.0}), T0).rule == "asked_next"
    assert new("price", thresholds={"asked_next": 0.95}).tick(answers(asks_next=0.9, started={"types": 0.0}), T0).rule == "stay"


def test_asking_to_move_on_wins_over_still_on_topic() -> None:
    d = new("price").tick(answers(asks_next=0.9, still=0.95, started={"types": 0.0}), T0)
    assert outcome(d) == ("advance", "asked_next", "types")


def test_asking_to_move_on_waits_for_the_least_time_on_screen() -> None:
    d = new("price", now=T0 - 1.0).tick(answers(asks_next=0.9, started={"types": 0.0}), T0)
    assert outcome(d) == ("stay", "min_on_screen", None)


def test_asking_to_move_on_does_nothing_while_only_previewing() -> None:
    d = new("price").tick(answers(asks_next=0.9, previewing=0.9, started={"types": 0.0}), T0)
    assert d.action == "stay"


def test_asking_to_move_on_needs_the_next_slide_to_be_asked_about() -> None:
    assert new("price").tick(answers(asks_next=0.9), T0).action == "stay"
    assert new("end").tick(answers(asks_next=0.9, started={"price": 0.0}), T0).action == "stay"


def test_a_hand_off_alone_is_not_a_request_for_the_next_slide() -> None:
    """Jev scores unrelated talk as moving to a different topic, so handing_off alone never advances."""
    assert new("price").tick(answers(handing_off=1.0, started={"types": 0.0}), T0).action == "stay"


@pytest.mark.parametrize("value, fires", [(0.5, True), (below(0.5), False)])
def test_a_hand_off_reads_its_own_threshold(value: float, fires: bool) -> None:
    r = new("price", thresholds={"handoff": 0.5})
    assert (r.tick(answers(handing_off=value, started={"types": value}), T0).rule == "handoff") is fires


def test_a_hand_off_goes_to_the_next_slide_only() -> None:
    r = new("price")
    d = r.tick(answers(handing_off=1.0, started={"limits": 1.0, "end": 1.0, "intro": 1.0, "price": 1.0}), T0)
    assert outcome(d) == ("stay", "stay", None)


def test_a_hand_off_fires_on_one_tick_and_applies_the_change() -> None:
    r = new("price")
    r.tick(answers(started={"limits": 0.9}), T0 - 1)
    d = r.tick(answers(handing_off=0.75, started={"types": 0.8, "limits": 0.9}), T0)
    assert outcome(d) == ("advance", "handoff", "types")
    assert dict(d.evidence) == {"handing_off": 0.75, "next_started": 0.8}
    assert (r.on_screen, r.return_to, r.shown_at, r.changed_at) == ("types", "types", T0, T0)
    assert r.streaks() == {}, "Every slide change sets the counts back to zero."
    assert r.hold_left(T0) == 0.0, "A change made by a rule starts no manual hold."


# ----------------------------------------------------------------------------------------------
# still_on_topic
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "threshold, value, rule",
    [
        (0.7, 0.7, "still_on_topic"),
        (0.7, 1.0, "still_on_topic"),
        (0.7, below(0.7), "stay"),
        (0.7, None, "stay"),
        (0.7, 0.0, "stay"),
        (0.25, 0.25, "still_on_topic"),
        (0.25, below(0.25), "stay"),
    ],
)
@pytest.mark.parametrize("mode", ["talk", "qa"])
def test_still_on_topic_stays_at_or_above_its_threshold(
    mode: str, threshold: float, value: float | None, rule: str
) -> None:
    r = new("price", mode, thresholds={"still_on_topic": threshold})
    d = r.tick(answers(still=value), T0)
    assert outcome(d) == ("stay", rule, None)
    assert dict(d.evidence) == ({"still_on_topic": value} if rule == "still_on_topic" else {})


# ----------------------------------------------------------------------------------------------
# next_started
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("next_ticks", [1, 2, 3, 5])
def test_next_started_fires_on_exactly_the_tick_that_completes_the_count(next_ticks: int) -> None:
    r = new("price", thresholds={"next_ticks": next_ticks})
    decisions = repeat(r, answers(started={"types": 0.7}), next_ticks)
    assert rule_ids(decisions) == ["stay"] * (next_ticks - 1) + ["next_started"]
    assert outcome(decisions[-1]) == ("advance", "next_started", "types")
    assert dict(decisions[-1].evidence) == {"next_started": 0.7, "ticks": float(next_ticks)}
    assert r.on_screen == "types" and r.streaks() == {}


@pytest.mark.parametrize(
    "ticks, expected",
    [
        ([0.7, 0.7], ["stay", "next_started"]),
        ([0.7, below(0.7), 0.7, 0.7], ["stay", "stay", "stay", "next_started"]),
        ([below(0.7)] * 4, ["stay"] * 4),
        ([0.9, None, 0.9, 0.9], ["stay", "stay", "stay", "next_started"]),  # None: the slide was not asked about
        ([0.9, 0.0, 0.9, 0.0, 0.9], ["stay"] * 5),
        ([1.0, 0.7], ["stay", "next_started"]),
    ],
)
def test_next_started_counts_ticks_in_a_row_at_or_above_its_bar(ticks: list[float | None], expected: list[str]) -> None:
    r = new("price")
    got = [r.tick(answers(started={} if p is None else {"types": p}), T0 + i).rule for i, p in enumerate(ticks)]
    assert got == expected


@pytest.mark.parametrize("value, fires", [(0.5, True), (below(0.5), False)])
def test_next_started_reads_its_own_threshold(value: float, fires: bool) -> None:
    r = new("price", thresholds={"next_started": 0.5, "finished_next_started": 0.5})
    assert (repeat(r, answers(started={"types": value}), 2)[-1].rule == "next_started") is fires


def test_a_previewing_tick_does_not_set_the_count_back() -> None:
    r = new("price")
    previewing = answers(started={"types": 0.9}, previewing=0.9)
    assert rule_ids(repeat(r, previewing, 3)) == ["stay"] * 3
    assert r.streak("types") == 3
    d = r.tick(answers(started={"types": 0.9}), T0 + 1)
    assert outcome(d) == ("advance", "next_started", "types")
    assert d.evidence["ticks"] == 4.0


# ----------------------------------------------------------------------------------------------
# finished, and coverage
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "covered, finished",
    [
        ({"price.per_million": 0.375, "price.output_free": 0.375}, True),
        ({"price.per_million": 1.0, "price.output_free": 0.375}, True),
        ({"price.per_million": below(0.375), "price.output_free": 1.0}, False),
        ({"price.per_million": 1.0, "price.output_free": below(0.375)}, False),
        ({"price.per_million": 1.0}, False),
        ({"price.output_free": 1.0, "price.compare": 1.0}, False),  # a nice-to-have point does not stand in for a must
        ({"price.compare": 1.0}, False),
        ({}, False),
        ({"price.per_million": 1.0, "price.output_free": 1.0, "price.compare": 0.0}, True),  # nice-to-have: not needed
        ({"price.per_million": 0.0, "price.output_free": 0.0}, False),
    ],
)
def test_finished_needs_every_must_say_point_at_or_above_covered_at(covered: dict[str, float], finished: bool) -> None:
    r = new("price")
    d = r.tick(answers(covered=covered, started={"types": 0.5}), T0)
    assert r.finished("price") is finished
    assert outcome(d) == (("advance", "finished", "types") if finished else ("stay", "stay", None))


@pytest.mark.parametrize("value, covered", [(0.5, True), (below(0.5), False), (above(0.5), True)])
def test_coverage_reads_covered_at_from_the_settings(value: float, covered: bool) -> None:
    r = new("price", thresholds={"covered_at": 0.5})
    r.tick(answers(covered={"price.per_million": value}), T0)
    assert ("price.per_million" in r.covered) is covered


@pytest.mark.parametrize(
    "coverage, not_mentioned, covered",
    [
        (0.4, 0.6, False),  # 0.6 on the lowest level and 0.4 on the top one: the mean is past covered_at
        (0.4, 0.5, False),  # one half is enough to hold the point back
        (0.4, above(0.5), False),
        (0.4, below(0.5), True),
        (0.4, 0.0, True),
        (0.375, below(0.5), True),
        (1.0, 1.0, False),  # an answer that contradicts itself: the careful reading wins
        (below(0.375), 0.0, False),  # the lowest level never covers a point its coverage does not
        (0.0, 0.0, False),
    ],
)
def test_a_point_is_not_covered_while_not_mentioned_has_half_the_probability_or_more(
    coverage: float, not_mentioned: float, covered: bool
) -> None:
    r = new("price")
    r.tick(answers(covered={"price.per_million": coverage}, not_mentioned={"price.per_million": not_mentioned}), T0)
    assert ("price.per_million" in r.covered) is covered


@pytest.mark.parametrize("covered_at", [0.0, 0.25, 0.375, 0.5, 0.9, 1.0])
def test_the_bar_for_not_mentioned_is_one_half_whatever_covered_at_is(covered_at: float) -> None:
    assert NOT_MENTIONED_WINS == 0.5
    r = new("price", thresholds={"covered_at": covered_at})
    r.tick(answers(covered={"price.per_million": 1.0}, not_mentioned={"price.per_million": 0.5}), T0)
    assert r.covered == set()
    r.tick(answers(covered={"price.per_million": 1.0}, not_mentioned={"price.per_million": below(0.5)}), T0 + 1)
    assert r.covered == {"price.per_million"}


def test_a_point_without_a_not_mentioned_reading_follows_its_coverage_alone() -> None:
    r = new("price")
    r.tick(answers(covered=PRICE_COVERED, not_mentioned={"price.output_free": 0.9}), T0)
    assert r.covered == {"price.per_million"}


def test_a_not_mentioned_reading_about_another_point_holds_nothing_back() -> None:
    r = new("price")
    others = {"price.output_free": 1.0, "price.compare": 1.0, "types.three": 1.0, "nope": 1.0, "": 1.0}
    r.tick(answers(covered={"price.per_million": 0.4}, not_mentioned=others), T0)
    assert r.covered == {"price.per_million"}


def test_a_not_mentioned_reading_alone_covers_nothing() -> None:
    r = new("price")
    r.tick(answers(not_mentioned={"price.per_million": 0.0, "price.output_free": 0.0, "nope": 0.0}), T0)
    assert r.covered == set()


def test_a_covered_point_stays_covered_when_a_later_answer_says_not_mentioned() -> None:
    r = new("price")
    r.tick(answers(covered=PRICE_COVERED), T0)
    never = {"price.per_million": 1.0, "price.output_free": 1.0}
    r.tick(answers(covered=PRICE_COVERED, not_mentioned=never), T0 + 1)
    r.tick(answers(covered={"price.per_million": 0.0, "price.output_free": 0.0}, not_mentioned=never), T0 + 2)
    assert r.covered == set(PRICE_COVERED) and r.finished("price") is True


def test_a_point_that_was_held_back_is_covered_by_a_later_tick_and_only_then_is_the_slide_finished() -> None:
    r = new("price")
    held = answers(covered=PRICE_COVERED, not_mentioned={"price.per_million": 0.6}, started={"types": 0.6})
    assert outcome(r.tick(held, T0)) == ("stay", "stay", None)
    assert r.covered == {"price.output_free"} and r.finished("price") is False

    clear = answers(covered=PRICE_COVERED, not_mentioned={"price.per_million": 0.2}, started={"types": 0.6})
    assert outcome(r.tick(clear, T0 + 1)) == ("advance", "finished", "types")
    assert r.covered == set(PRICE_COVERED)


@pytest.mark.parametrize("state", ["paused", "manual_hold", "cooldown", "min_on_screen"])
def test_a_point_is_held_back_on_every_tick_whatever_is_decided(state: str) -> None:
    r = prepared(state, "talk")
    never = {"price.per_million": 0.5, "price.output_free": 0.5}
    assert r.tick(answers(covered=PRICE_COVERED, not_mentioned=never), T0).rule == state
    assert r.covered == set() and r.finished("price") is False


@pytest.mark.parametrize(
    "next_started, threshold, fires",
    [
        (0.5, 0.5, True),
        (above(0.5), 0.5, True),
        (below(0.5), 0.5, False),
        (None, 0.5, False),
        (0.25, 0.25, True),
        (below(0.25), 0.25, False),
        (0.0, 0.0, True),  # asked about and answered "no": with the threshold at zero that is enough
        (None, 0.0, False),  # not asked about: a missing answer is never evidence
    ],
)
def test_finished_needs_the_next_slide_at_or_above_finished_next_started(
    next_started: float | None, threshold: float, fires: bool
) -> None:
    r = new("price", thresholds={"finished_next_started": threshold})
    started = {} if next_started is None else {"types": next_started}
    d = r.tick(answers(covered=PRICE_COVERED, started=started), T0)
    assert outcome(d) == (("advance", "finished", "types") if fires else ("stay", "stay", None))
    if fires:
        assert dict(d.evidence) == {"next_started": next_started}


def test_coverage_latches_and_never_unlatches() -> None:
    r = new("price")
    assert r.tick(answers(covered=PRICE_COVERED, still=0.9), T0).rule == "still_on_topic"
    assert r.covered == {"price.per_million", "price.output_free"}
    zero = {"price.per_million": 0.0, "price.output_free": 0.0, "price.compare": 0.0}
    assert r.tick(answers(covered=zero), T0 + 1).rule == "stay"
    assert r.covered == {"price.per_million", "price.output_free"}
    r.tick(answers(), T0 + 2)  # not asked at all
    assert r.finished("price") is True
    d = r.tick(answers(covered=zero, started={"types": 0.5}), T0 + 3)
    assert outcome(d) == ("advance", "finished", "types")


def test_points_can_be_covered_on_different_ticks() -> None:
    r = new("price")
    r.tick(answers(covered={"price.per_million": 0.9}), T0)
    assert r.finished("price") is False
    r.tick(answers(covered={"price.output_free": 0.9}), T0 + 1)
    assert r.finished("price") is True


@pytest.mark.parametrize(
    "event",
    ["no_answer", "stale", "key_same", "key_away_and_back", "pause_and_resume", "qa_and_back", "jump_and_back"],
)
def test_coverage_survives_everything_else_that_happens(event: str) -> None:
    r = new("price")
    r.tick(answers(covered=PRICE_COVERED), T0)
    if event == "no_answer":
        r.no_answer(T0 + 1)
    elif event == "stale":
        r.stale()
    elif event == "key_same":
        r.key("price", T0 + 1)
    elif event == "key_away_and_back":
        r.key("end", T0 + 1)
        r.key("price", T0 + 2)
    elif event == "pause_and_resume":
        r.set_paused(True)
        r.set_paused(False)
    elif event == "qa_and_back":
        r.set_mode("qa", T0 + 1)
        r.set_mode("talk", T0 + 2)
    elif event == "jump_and_back":
        assert repeat(r, answers(started={"limits": 0.9}), 3, end=T0 + 3)[-1].rule == "other_started"
        r.key("price", T0 + 4)
    assert r.covered == set(PRICE_COVERED)
    assert r.finished("price") is True


@pytest.mark.parametrize("state", ["paused", "manual_hold", "cooldown", "min_on_screen"])
def test_coverage_is_noted_on_every_tick_whatever_is_decided(state: str) -> None:
    r = prepared(state, "talk")
    assert r.tick(answers(covered=PRICE_COVERED), T0).rule == state
    assert r.finished("price") is True


def test_points_of_a_slide_that_is_not_on_screen_are_noted_too() -> None:
    r = new("price")
    r.tick(answers(covered={"types.three": 0.5, "end.ask": 0.375}), T0)
    assert r.covered == {"types.three", "end.ask"}
    assert (r.finished("types"), r.finished("end"), r.finished("price")) == (True, True, False)


@pytest.mark.parametrize(
    "point_id",
    ["nope", "", "price", "price.", "PRICE.PER_MILLION", "price.per_million ", "ü.日本", "x" * 5000],
)
def test_unknown_talking_point_ids_are_ignored(point_id: str) -> None:
    r = new("price")
    d = r.tick(answers(covered={point_id: 1.0}, started={"types": 0.6}), T0)
    assert r.covered == set()
    assert d.rule == "stay" and r.finished("price") is False


@pytest.mark.parametrize("slide_id", ["intro", "limits", "nope", "", COMPOSED])
def test_a_slide_without_a_must_say_point_and_an_unknown_slide_are_never_finished(slide_id: str) -> None:
    r = new("price")
    r.tick(answers(covered={**PRICE_COVERED, "types.three": 1.0, "end.ask": 1.0}), T0)
    assert r.finished(slide_id) is False


def test_a_slide_with_only_nice_to_have_points_is_never_finished() -> None:
    slides = (
        Slide("a", 0, "First", "S", "the first topic", (TalkingPoint("a.extra", "An extra remark.", must=False),)),
        Slide("b", 1, "Second", "S", "the second topic"),
    )
    r = Rules(Deck(slides=slides), make_settings())
    d = r.tick(answers(covered={"a.extra": 1.0}, started={"b": 0.6}), T0)
    assert r.covered == {"a.extra"}
    assert r.finished("a") is False
    assert d.rule == "stay"


def test_the_finished_rule_does_not_fire_on_a_slide_without_must_say_points() -> None:
    r = new("limits")
    assert rule_ids(repeat(r, answers(started={"end": 0.6}, covered={"end.ask": 1.0}), 4)) == ["stay"] * 4


def test_finished_reads_the_points_of_the_slide_on_screen_only() -> None:
    r = new("price")
    d = r.tick(answers(covered={"types.three": 1.0, "end.ask": 1.0}, started={"types": 0.6}), T0)
    assert d.rule == "stay"


# ----------------------------------------------------------------------------------------------
# other_started
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["talk", "qa"])
@pytest.mark.parametrize("other_ticks", [1, 2, 3, 4])
def test_other_started_fires_on_exactly_the_tick_that_completes_the_count(mode: str, other_ticks: int) -> None:
    r = new("price", mode, thresholds={"other_ticks": other_ticks})
    decisions = repeat(r, answers(started={"limits": 0.85}), other_ticks)
    assert rule_ids(decisions) == ["stay"] * (other_ticks - 1) + ["other_started"]
    assert outcome(decisions[-1]) == ("jump", "other_started", "limits")
    assert dict(decisions[-1].evidence) == {"started": 0.85, "ticks": float(other_ticks), "runner_up": 0.0}
    assert (r.on_screen, r.return_to, r.shown_at, r.changed_at, r.streaks()) == ("limits", "limits", T0, T0, {})


@pytest.mark.parametrize(
    "ticks, expected",
    [
        ([0.85, 0.85, 0.85], ["stay", "stay", "other_started"]),
        ([0.85, 0.85, below(0.85), 0.85, 0.85, 0.85], ["stay"] * 5 + ["other_started"]),
        ([below(0.85)] * 5, ["stay"] * 5),
        ([0.9, 0.9, None, 0.9, 0.9, 0.9], ["stay"] * 5 + ["other_started"]),  # None: the slide was not asked about
        ([1.0, 0.0, 1.0, 1.0, 0.0, 1.0], ["stay"] * 6),
    ],
)
def test_other_started_counts_ticks_in_a_row_at_or_above_its_bar(
    ticks: list[float | None], expected: list[str]
) -> None:
    r = new("price")
    got = [r.tick(answers(started={} if p is None else {"limits": p}), T0 + i).rule for i, p in enumerate(ticks)]
    assert got == expected


@pytest.mark.parametrize("value, fires", [(0.75, True), (below(0.75), False)])
def test_other_started_reads_its_own_threshold(value: float, fires: bool) -> None:
    r = new("price", thresholds={"other_started": 0.75})
    assert (repeat(r, answers(started={"limits": value}), 3)[-1].rule == "other_started") is fires


@pytest.mark.parametrize(
    "mode, runner_up, runner_up_p, jumps",
    [
        ("talk", "end", 0.625, True),
        ("talk", "end", above(0.625), False),
        ("talk", "end", below(0.625), True),
        ("talk", "types", 0.625, True),  # the next slide in the script counts as a rival too
        ("talk", "types", above(0.625), False),
        ("talk", "intro", above(0.625), False),
        ("qa", "types", 0.625, True),
        ("qa", "types", above(0.625), False),
        ("qa", "end", above(0.625), False),
    ],
)
def test_a_jump_needs_other_lead_over_the_runner_up(mode: str, runner_up: str, runner_up_p: float, jumps: bool) -> None:
    r = new("price", mode, thresholds={"other_lead": 0.25})
    repeat(r, answers(started={"limits": 0.875}), 2, end=T0 - 1)
    d = r.tick(answers(started={"limits": 0.875, runner_up: runner_up_p}), T0)  # the rival needs no count of its own
    if jumps:
        assert outcome(d) == ("jump", "other_started", "limits")
        assert dict(d.evidence) == {"started": 0.875, "ticks": 3.0, "runner_up": runner_up_p}
    else:
        assert outcome(d) == ("stay", "stay", None)
        assert r.on_screen == "price"


def test_a_slide_that_was_not_asked_about_is_no_rival_and_the_lead_is_then_over_zero() -> None:
    r = new("price", thresholds={"other_lead": 0.875})
    assert rule_ids(repeat(r, answers(started={"limits": below(0.875)}), 4)) == ["stay"] * 4
    r = new("price", thresholds={"other_lead": 0.875})
    assert rule_ids(repeat(r, answers(started={"limits": 0.875}), 3)) == ["stay", "stay", "other_started"]


def test_the_answer_about_the_slide_on_screen_is_neither_a_candidate_nor_a_rival() -> None:
    r = new("price", "qa")
    decisions = repeat(r, answers(started={"price": 1.0, "limits": 0.9}), 3)
    assert outcome(decisions[-1]) == ("jump", "other_started", "limits")
    assert decisions[-1].evidence["runner_up"] == 0.0
    r = new("price", "qa")
    assert rule_ids(repeat(r, answers(started={"price": 1.0}), 5)) == ["stay"] * 5
    assert r.streak("price") == 0


def test_two_slides_that_are_both_clear_cancel_each_other() -> None:
    r = new("price", "qa")
    assert rule_ids(repeat(r, answers(started={"limits": 0.9, "end": 0.9}), 5)) == ["stay"] * 5
    assert (r.streak("limits"), r.streak("end")) == (5, 5)


@pytest.mark.parametrize(
    "mode, started, target",
    [
        ("talk", {"limits": 0.9, "end": 0.9}, "limits"),
        ("talk", {"end": 0.9, "limits": 0.9}, "limits"),  # the order of the answers does not matter
        ("talk", {"intro": 0.9, "limits": 0.9, "end": 0.9}, "limits"),  # intro is earlier: no candidate in talk mode
        ("qa", {"types": 0.9, "limits": 0.9}, "types"),
        ("qa", {"end": 1.0, "types": 0.9, "intro": 1.0}, "intro"),
    ],
)
def test_a_tie_goes_to_the_earlier_slide_when_no_lead_is_asked_for(
    mode: str, started: dict[str, float], target: str
) -> None:
    r = new("price", mode, thresholds={"other_lead": 0.0})
    decisions = repeat(r, answers(started=started), 3)
    assert outcome(decisions[-1]) == ("jump", "other_started", target)


def test_the_higher_of_two_candidates_wins_not_the_earlier_one() -> None:
    r = new("price", "qa", thresholds={"other_lead": 0.125})
    decisions = repeat(r, answers(started={"limits": 0.875, "end": 1.0}), 3)
    assert outcome(decisions[-1]) == ("jump", "other_started", "end")
    assert dict(decisions[-1].evidence) == {"started": 1.0, "ticks": 3.0, "runner_up": 0.875}


def test_only_the_leading_slide_is_considered_even_when_it_has_no_count_yet() -> None:
    r = new("price", "qa")
    repeat(r, answers(started={"limits": 0.9}), 2, end=T0 - 1)
    d = r.tick(answers(started={"limits": 0.9, "end": 1.0}), T0)  # `end` leads but was clear on one tick only
    assert outcome(d) == ("stay", "stay", None)


@pytest.mark.parametrize("on, target", [("limits", "intro"), ("limits", "price"), ("end", "types")])
def test_in_qa_mode_a_jump_can_go_backwards(on: str, target: str) -> None:
    r = new(on, "qa")
    assert outcome(repeat(r, answers(started={target: 0.9}), 3)[-1]) == ("jump", "other_started", target)
    assert r.on_screen == target


@pytest.mark.parametrize("on, target", [("limits", "price"), ("limits", "types"), ("end", "types"), ("types", "price")])
def test_in_talk_mode_no_rule_goes_back_to_an_earlier_slide(on: str, target: str) -> None:
    """A recap says the words of earlier slides again. Going back is the presenter's key, never a rule's."""
    r = new(on, "talk")
    decisions = repeat(r, answers(started={target: 1.0}), 8)
    assert [outcome(d) for d in decisions] == [("stay", "stay", None)] * 8
    assert r.on_screen == on
    assert r.streak(target) == 8, "The evidence is still counted. It is only not acted on."


def test_in_talk_mode_the_same_answers_jump_forward_but_not_back() -> None:
    forward = new("price", "talk")
    assert outcome(repeat(forward, answers(started={"limits": 0.9}), 3)[-1]) == ("jump", "other_started", "limits")
    back = new("limits", "talk")
    assert outcome(repeat(back, answers(started={"price": 0.9}), 3)[-1]) == ("stay", "stay", None)


def test_in_talk_mode_an_earlier_slide_still_counts_as_a_rival_of_a_later_one() -> None:
    """While the presenter may be recapping an earlier slide, nothing is clear enough to jump ahead."""
    r = new("types", "talk", thresholds={"other_lead": 0.25})
    # `end` leads `price` by an eighth only. `price` is earlier and cannot be the target, but it is a rival.
    close = repeat(r, answers(started={"end": 1.0, "price": 0.875}), 4)
    assert [outcome(d) for d in close] == [("stay", "stay", None)] * 4
    clear = r.tick(answers(started={"end": 1.0, "price": 0.75}), T0 + 1)
    assert outcome(clear) == ("jump", "other_started", "end")
    assert dict(clear.evidence)["runner_up"] == 0.75


@pytest.mark.parametrize(
    "reach, target, jumps",
    [
        (3, "types", True),
        (3, "limits", True),
        (3, "end", False),
        (2, "types", True),
        (2, "limits", False),
        (1, "types", False),
        (1, "end", False),
        (4, "end", True),
        (40, "end", True),
    ],
)
def test_in_talk_mode_a_jump_reaches_at_most_other_reach_slides_ahead(reach: int, target: str, jumps: bool) -> None:
    """An opening that says what the talk will cover names later slides. A rule only skips a few slides."""
    r = new("intro", "talk", thresholds={"other_reach": reach})
    decisions = repeat(r, answers(started={target: 1.0}), 8)
    if jumps:
        assert [outcome(d) for d in decisions[:3]] == [("stay", "stay", None)] * 2 + [("jump", "other_started", target)]
        assert r.on_screen == target
    else:
        assert [outcome(d) for d in decisions] == [("stay", "stay", None)] * 8
        assert r.on_screen == "intro"
        assert r.streak(target) == 8, "The evidence is still counted. It is only not acted on."


def test_the_default_reach_is_three_slides() -> None:
    assert make_settings().thresholds.other_reach == 3
    near, far = new("intro", "talk"), new("intro", "talk")
    assert outcome(repeat(near, answers(started={"limits": 0.9}), 3)[-1]) == ("jump", "other_started", "limits")
    assert outcome(repeat(far, answers(started={"end": 0.9}), 3)[-1]) == ("stay", "stay", None)


@pytest.mark.parametrize("reach", [1, 2, 3])
def test_in_qa_mode_the_reach_does_not_limit_a_jump(reach: int) -> None:
    r = new("intro", "qa", thresholds={"other_reach": reach})
    assert outcome(repeat(r, answers(started={"end": 0.9}), 3)[-1]) == ("jump", "other_started", "end")


def test_with_a_reach_of_one_talk_mode_only_ever_advances() -> None:
    r = new("intro", "talk", thresholds={"other_reach": 1})
    everything = answers(started={"price": 0.6, "types": 1.0, "limits": 1.0, "end": 1.0})
    assert [outcome(d) for d in repeat(r, everything, 6)] == [("stay", "stay", None)] * 6
    advance = repeat(r, answers(started={"price": 0.9}), 2, end=T0 + 2)
    assert outcome(advance[-1]) == ("advance", "next_started", "price")


def test_a_slide_out_of_reach_still_counts_as_a_rival_of_one_in_reach() -> None:
    """While the words fit a far slide almost as well, nothing is clear enough to jump to a near one."""
    r = new("intro", "talk", thresholds={"other_lead": 0.25})
    # `types` leads `end` by an eighth only. `end` is four slides ahead and cannot be the target, but it is a rival.
    close = repeat(r, answers(started={"types": 1.0, "end": 0.875}), 4)
    assert [outcome(d) for d in close] == [("stay", "stay", None)] * 4
    clear = r.tick(answers(started={"types": 1.0, "end": 0.75}), T0 + 1)
    assert outcome(clear) == ("jump", "other_started", "types")
    assert dict(clear.evidence)["runner_up"] == 0.75


def test_the_tray_in_talk_mode_may_still_list_a_slide_out_of_reach() -> None:
    r = new("intro", "talk")
    repeat(r, answers(started={"end": 0.9}), 3)
    assert r.on_screen == "intro"
    assert "end" in [item.slide for item in r.tray(answers(started={"end": 0.9}))]


def test_the_tray_in_talk_mode_may_still_list_an_earlier_slide() -> None:
    """The tray shows where the talk seems to be. Pressing its key is the presenter's choice."""
    r = new("limits", "talk")
    repeat(r, answers(started={"price": 0.9}), 3)
    assert r.on_screen == "limits"
    assert "price" in [item.slide for item in r.tray(answers(started={"price": 0.9}))]


def test_in_talk_mode_the_next_slide_is_reached_by_advance_and_never_by_jump() -> None:
    r = new("price", thresholds={"next_ticks": 5})
    decisions = repeat(r, answers(started={"types": 1.0}), 5)
    # other_ticks is 3, but the next slide in the script is no candidate for a jump.
    assert rule_ids(decisions) == ["stay"] * 4 + ["next_started"]
    assert decisions[-1].action == "advance"


# ----------------------------------------------------------------------------------------------
# Evidence: the counts of ticks in a row
# ----------------------------------------------------------------------------------------------


def test_the_bar_is_next_started_for_the_next_slide_and_other_started_for_the_others() -> None:
    r = new("price")
    r.tick(answers(started={"types": 0.7, "limits": 0.7, "end": below(0.85), "intro": 0.85}), T0)
    assert r.streaks() == {"types": 1, "intro": 1}
    assert (r.streak("types"), r.streak("limits"), r.streak("end"), r.streak("intro")) == (1, 0, 0, 1)
    qa = new("price", "qa")
    qa.tick(answers(started={"types": 0.7, "limits": 0.85}), T0)
    assert qa.streaks() == {"limits": 1}


def test_streak_of_an_unknown_slide_is_zero_and_streaks_is_a_copy() -> None:
    r = new("price")
    r.tick(answers(started={"limits": 0.9, "ghost": 1.0}), T0)
    assert r.streak("ghost") == 0 and r.streak("") == 0
    copy = r.streaks()
    copy["limits"] = 99
    assert r.streak("limits") == 1


RESETS: dict[str, Any] = {
    "a tick below the bar": lambda r: r.tick(answers(started={"limits": below(0.85), "types": below(0.7)}), T0),
    "a tick that did not ask about the slide": lambda r: r.tick(answers(started={"end": 0.1}), T0),
    "a tick with no answers at all": lambda r: r.tick(answers(), T0),
    "still_on_topic at its threshold": lambda r: r.tick(answers(still=0.7, started={"limits": 0.9, "types": 0.9}), T0),
    "a key press that changes the slide": lambda r: r.key("end", T0),
    "a key press on the slide already shown": lambda r: r.key("price", T0),
    "a pause": lambda r: r.set_paused(True),
    "a mode switch": lambda r: r.set_mode("qa", T0),
    "no answer from Jev": lambda r: r.no_answer(T0),
}


@pytest.mark.parametrize("event", list(RESETS))
def test_these_events_set_every_slide_count_back_to_zero(event: str) -> None:
    r = new("price", thresholds={"next_ticks": 9, "other_ticks": 9})
    repeat(r, answers(started={"limits": 0.9, "types": 0.9}), 2, end=T0 - 1)
    assert r.streaks() == {"types": 2, "limits": 2}
    RESETS[event](r)
    assert r.streaks() == {}
    assert (r.streak("limits"), r.streak("types")) == (0, 0)


KEEPS: dict[str, Any] = {
    "a stale answer": lambda r: r.stale(),
    "still_on_topic just below its threshold": lambda r: r.tick(
        answers(still=below(0.7), started={"limits": 0.9, "types": 0.9}), T0
    ),
    "resume when nothing was paused": lambda r: r.set_paused(False),
    "a switch to the mode already on": lambda r: r.set_mode("talk", T0),
    "an only-previewing tick": lambda r: r.tick(answers(previewing=1.0, started={"limits": 0.9, "types": 0.9}), T0),
    "a dismissed offer that was not there": lambda r: r.dismiss_offer(),
    "an expiry check": lambda r: r.expire_offer(T0 + 1000),
    "reading the tray and the view": lambda r: (r.tray(answers(started={"limits": 0.0})), r.view(T0)),
}


@pytest.mark.parametrize("event", list(KEEPS))
def test_these_events_do_not_set_the_counts_back(event: str) -> None:
    r = new("price", thresholds={"next_ticks": 9, "other_ticks": 9})
    repeat(r, answers(started={"limits": 0.9, "types": 0.9}), 2, end=T0 - 1)
    KEEPS[event](r)
    assert r.streak("limits") >= 2 and r.streak("types") >= 2
    assert r.streak("limits") == r.streak("types") <= 3


def test_one_slide_falling_below_the_bar_does_not_touch_the_count_of_another() -> None:
    r = new("price", "qa", thresholds={"other_ticks": 9})
    r.tick(answers(started={"limits": 0.9, "end": 0.9}), T0)
    r.tick(answers(started={"limits": 0.9, "end": 0.1}), T0 + 1)
    r.tick(answers(started={"limits": 0.9, "end": 0.9}), T0 + 2)
    assert r.streaks() == {"limits": 3, "end": 1}


@pytest.mark.parametrize("state", ["paused", "manual_hold", "cooldown", "min_on_screen"])
def test_the_counts_grow_on_every_tick_whatever_is_decided(state: str) -> None:
    r = prepared(state, "talk")
    decisions = repeat(r, answers(started={"limits": 0.9}), 2)
    assert rule_ids(decisions) == [state, state]
    assert r.streak("limits") == 2


@pytest.mark.parametrize("breaker", ["no_answer", "pause_and_resume", "key_same", "qa_and_back"])
def test_after_the_counts_were_set_back_the_full_count_is_needed_again(breaker: str) -> None:
    r = new("price", timers={"manual_hold_s": 0.0})
    go = answers(started={"types": 0.9})
    assert r.tick(go, T0).rule == "stay"
    if breaker == "no_answer":
        assert r.no_answer(T0 + 1).rule == "no_answer"
    elif breaker == "pause_and_resume":
        r.set_paused(True)
        assert r.tick(go, T0 + 1).rule == "paused"  # counted while paused, and dropped again on resume
        r.set_paused(False)
    elif breaker == "key_same":
        r.key("price", T0 + 1)
    elif breaker == "qa_and_back":
        r.set_mode("qa", T0 + 1)
        r.set_mode("talk", T0 + 1)
    assert rule_ids([r.tick(go, T0 + 2), r.tick(go, T0 + 3)]) == ["stay", "next_started"]


# ----------------------------------------------------------------------------------------------
# no_answer and stale
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("state", [None, "paused", "manual_hold", "cooldown", "min_on_screen"])
@pytest.mark.parametrize("mode", ["talk", "qa"])
def test_no_answer_stays_and_says_so_in_every_situation(mode: str, state: str | None) -> None:
    r = prepared(state, mode)
    d = r.no_answer(T0)
    assert outcome(d) == ("stay", "no_answer", None)
    assert d.offer is None and dict(d.evidence) == {}
    assert d.reason == "No answer from Jev on this tick, so nothing changes."
    assert r.on_screen == "price"


@pytest.mark.parametrize("state", [None, "paused", "manual_hold", "cooldown", "min_on_screen"])
@pytest.mark.parametrize("mode", ["talk", "qa"])
def test_a_stale_answer_stays_and_changes_nothing_at_all(mode: str, state: str | None) -> None:
    r = prepared(state, mode)
    if mode == "qa":
        repeat(r, answers(blocks=TWO_STATS, started={"limits": 0.9}), 2, end=T0 - 1)
    else:
        repeat(r, answers(started={"limits": 0.9, "types": 0.6}, covered={"price.per_million": 1.0}), 2, end=T0 - 1)
    before = (r.view(T0), r.offer, r.showing, r.shown_at, r.changed_at, r.hold_until, r.return_to)
    d = r.stale()
    assert outcome(d) == ("stay", "stale", None)
    assert d.offer is None and dict(d.evidence) == {}
    assert d.reason == "You changed something while Jev was answering, so that answer was dropped."
    assert (r.view(T0), r.offer, r.showing, r.shown_at, r.changed_at, r.hold_until, r.return_to) == before


def test_a_stale_answer_neither_counts_as_a_tick_nor_breaks_the_row() -> None:
    r = new("price")
    go = answers(started={"types": 0.9})
    assert r.tick(go, T0).rule == "stay"
    assert [r.stale().rule for _ in range(5)] == ["stale"] * 5
    assert r.streak("types") == 1, "Five stale answers are not five ticks."
    assert r.tick(go, T0 + 1).rule == "next_started", "The row of answers is not broken by a dropped one."


def test_a_stale_answer_leaves_a_waiting_composed_slide_alone() -> None:
    r = new("price", "qa")
    offer = offered(r).offer
    assert r.stale().rule == "stale"
    assert r.offer is offer and r.block_streak("b-price") == 3


# ----------------------------------------------------------------------------------------------
# Composed slides: when one is offered
# ----------------------------------------------------------------------------------------------

ALL_SIX = {"b-price": 0.99, "b-speed": 0.95, "b-limit": 0.9, "b-maths": 0.85, "b-count": 0.8, "b-step": 0.75}
"""Every block of the small deck, best first, which is also their order in the deck."""

ROWS = ChoiceRead("rows", 0.9, 0.9)
"""A Choice that may be read, for the layout that takes any kind of block."""

ONE_STAT_TWO_CAVEATS = {"b-price": 0.9, "b-maths": 0.95, "b-count": 0.8}
"""Too few figures for the layout `numbers`, enough blocks for the layout `rows`."""

BEST_FIRST = ("b-maths", "b-speed", "b-price", "b-limit")
"""The four blocks of a question that a warning matches best and three figures match less well, best first."""


def test_a_composed_slide_is_offered_on_the_tick_that_completes_the_count_and_is_not_shown() -> None:
    r = new("price", "qa")
    decisions = repeat(r, answers(blocks=TWO_STATS), 3)
    assert rule_ids(decisions) == ["stay", "stay", "compose"]
    d = decisions[-1]
    assert outcome(d) == ("offer_composed", "compose", None)
    assert d.offer == ComposedOffer(blocks=("b-price", "b-speed"), layout="numbers", headline="", made_at=T0)
    assert dict(d.evidence) == {"blocks": 2.0, "top_slide": 0.0}
    assert r.offer is d.offer
    assert (r.on_screen, r.showing, r.changed_at) == ("price", None, -math.inf), "An offer is not a slide change."
    assert r.hold_left(T0) == 0.0


@pytest.mark.parametrize("block_ticks", [1, 2, 3, 5])
def test_compose_fires_on_exactly_the_tick_that_completes_block_ticks(block_ticks: int) -> None:
    r = new("price", "qa", thresholds={"block_ticks": block_ticks})
    decisions = repeat(r, answers(blocks=TWO_STATS), block_ticks)
    assert rule_ids(decisions) == ["stay"] * (block_ticks - 1) + ["compose"]
    counts = (r.block_streak("b-price"), r.block_streak("b-speed"), r.block_streak("b-limit"))
    assert counts == (block_ticks, block_ticks, 0)


@pytest.mark.parametrize(
    "threshold, second_block, expected",
    [
        (0.7, [0.7, 0.7, 0.7], ["stay", "stay", "compose"]),
        (0.7, [below(0.7)] * 5, ["stay"] * 5),
        (0.7, [0.7, 0.7, below(0.7), 0.7, 0.7, 0.7], ["stay"] * 5 + ["compose"]),
        (0.7, [0.9, 0.9, None, 0.9, 0.9, 0.9], ["stay"] * 5 + ["compose"]),  # None: the block was not asked about
        (0.7, [None, 0.9, 0.9, 0.9], ["stay", "stay", "stay", "compose"]),  # every block needs its own full count
        (0.5, [0.5, 0.5, 0.5], ["stay", "stay", "compose"]),
        (0.5, [0.5, 0.5, below(0.5)], ["stay", "stay", "stay"]),
    ],
)
def test_a_block_counts_on_ticks_in_a_row_at_or_above_block_about(
    threshold: float, second_block: list[float | None], expected: list[str]
) -> None:
    r = new("price", "qa", thresholds={"block_about": threshold})
    got = []
    for i, p in enumerate(second_block):
        blocks = {"b-price": 0.95} if p is None else {"b-price": 0.95, "b-speed": p}
        got.append(r.tick(answers(blocks=blocks), T0 + i).rule)
    assert got == expected


@pytest.mark.parametrize(
    "blocks_min, blocks, expected",
    [
        (2, {"b-price": 0.9}, None),
        (2, TWO_STATS, ("b-price", "b-speed")),
        (3, TWO_STATS, None),
        (3, {"b-price": 0.9, "b-speed": 0.8, "b-limit": 0.75}, ("b-price", "b-speed", "b-limit")),
        (3, {"b-price": 0.9, "b-speed": 0.8, "b-maths": 0.75}, ("b-price", "b-speed", "b-maths")),  # `rows` takes three
        (4, ALL_SIX, ("b-price", "b-speed", "b-limit", "b-maths")),  # `numbers` holds three at most, `rows` four
        (5, ALL_SIX, None),  # no layout holds five
        (1, {"b-price": 0.9}, None),  # both layouts of the small deck need two blocks
    ],
)
def test_a_composed_slide_needs_blocks_min_blocks(
    blocks_min: int, blocks: dict[str, float], expected: tuple[str, ...] | None
) -> None:
    r = new("price", "qa", thresholds={"blocks_min": blocks_min})
    d = repeat(r, answers(blocks=blocks), 3)[-1]
    if expected is None:
        assert outcome(d) == ("stay", "stay", None) and r.offer is None
    else:
        assert d.rule == "compose" and d.offer is not None and d.offer.blocks == expected
        assert d.evidence["blocks"] == float(len(expected))


def one_block_deck() -> Deck:
    """The small deck with one more layout, first in order, that shows a single block of any kind."""
    deck = make_deck()
    layouts = (Layout("single", "the answer is one fact", (), 1, 1),) + deck.layouts
    return Deck(slides=deck.slides, blocks=deck.blocks, headlines=deck.headlines, layouts=layouts)


def test_with_blocks_min_one_a_layout_for_one_block_is_offered_with_the_best_block() -> None:
    r = new("price", "qa", deck=one_block_deck(), thresholds={"blocks_min": 1})
    d = repeat(r, answers(blocks={"b-speed": 0.9}), 3)[-1]
    assert d.offer == ComposedOffer(("b-speed",), "single", "", T0)
    r = new("price", "qa", deck=one_block_deck(), thresholds={"blocks_min": 1})
    d = repeat(r, answers(blocks={"b-speed": 0.8, "b-maths": 0.9}), 3)[-1]
    assert d.offer == ComposedOffer(("b-maths",), "single", "", T0)
    r = new("price", "qa", deck=one_block_deck())  # blocks_min is 2: the first layout cannot take two, the second can
    d = repeat(r, answers(blocks=TWO_STATS), 3)[-1]
    assert d.offer == ComposedOffer(("b-price", "b-speed"), "numbers", "", T0)


@pytest.mark.parametrize(
    "threshold, started, offered_now",
    [
        (0.5, {}, True),
        (0.5, {"limits": 0.5}, True),
        (0.5, {"limits": above(0.5)}, False),
        (0.5, {"limits": 0.5, "end": 0.5, "types": 0.5, "intro": 0.5}, True),
        (0.5, {"types": 0.1, "end": above(0.5)}, False),
        (0.5, {"price": 1.0}, True),  # the slide on screen is not "another slide that fits"
        (0.25, {"limits": 0.25}, True),
        (0.25, {"limits": above(0.25)}, False),
        (0.0, {"limits": 0.0}, True),
        (0.0, {"limits": above(0.0)}, False),
    ],
)
def test_nothing_is_composed_while_a_slide_is_above_no_slide_above(
    threshold: float, started: dict[str, float], offered_now: bool
) -> None:
    r = new("price", "qa", thresholds={"no_slide_above": threshold})
    repeat(r, answers(blocks=TWO_STATS), 2, end=T0 - 1)
    d = r.tick(answers(blocks=TWO_STATS, started=started), T0)  # one tick above the bar is enough to hold it back
    assert (d.rule == "compose") is offered_now
    assert (r.offer is not None) is offered_now
    if offered_now:
        assert d.evidence["top_slide"] == max((p for s, p in started.items() if s != "price"), default=0.0)


def test_the_offer_comes_on_the_first_tick_on_which_no_slide_is_in_the_way() -> None:
    r = new("price", "qa", thresholds={"no_slide_above": 0.5})
    held_back = repeat(r, answers(blocks=TWO_STATS, started={"limits": 0.6}), 4, end=T0 - 1)
    assert rule_ids(held_back) == ["stay"] * 4
    assert r.tick(answers(blocks=TWO_STATS, started={"limits": 0.5}), T0).rule == "compose"


@pytest.mark.parametrize(
    "blocks",
    [{}, {"ghost": 1.0, "b-price": 0.9}, {"ghost": 1.0, "phantom": 1.0}, {"": 1.0, "B-PRICE": 1.0, "b-príce": 1.0}],
)
def test_missing_and_unknown_blocks_are_never_composed(blocks: dict[str, float]) -> None:
    r = new("price", "qa")
    assert rule_ids(repeat(r, answers(blocks=blocks), 5)) == ["stay"] * 5
    assert r.offer is None
    assert all(r.block_streak(block_id) == 0 for block_id in ("ghost", "phantom", "", "B-PRICE"))


def test_a_deck_without_layouts_or_without_blocks_never_composes() -> None:
    deck = make_deck()
    no_layouts = Deck(slides=deck.slides, blocks=deck.blocks, headlines=deck.headlines)
    r = new("price", "qa", deck=no_layouts)
    assert rule_ids(repeat(r, answers(blocks=ALL_SIX, layout=ROWS), 5)) == ["stay"] * 5
    assert r.block_streak("b-price") == 5 and r.offer is None
    no_blocks = Deck(slides=deck.slides, headlines=deck.headlines, layouts=deck.layouts)
    r = new("price", "qa", deck=no_blocks)
    assert rule_ids(repeat(r, answers(blocks=ALL_SIX, layout=ROWS), 5)) == ["stay"] * 5


# ----------------------------------------------------------------------------------------------
# Composed slides: the layout, the blocks and the headline
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "blocks, choice, layout, taken",
    [
        # No Choice, or one that may not be read: the first layout in deck order that takes enough blocks.
        (TWO_STATS, None, "numbers", ("b-price", "b-speed")),
        ({"b-maths": 0.9, "b-count": 0.8}, None, "rows", ("b-maths", "b-count")),
        (ONE_STAT_TWO_CAVEATS, None, "rows", ("b-maths", "b-price", "b-count")),
        (ALL_SIX, None, "numbers", ("b-price", "b-speed", "b-limit")),
        # The figures match best, and a warning matches less well: the layout for figures shows the figures.
        ({"b-price": 0.9, "b-speed": 0.8, "b-maths": 0.75}, None, "numbers", ("b-price", "b-speed")),
        # A warning matches best, or sits between two figures: only the layout that takes any block shows the best ones.
        ({"b-speed": 0.9, "b-price": 0.8, "b-maths": 0.95, "b-limit": 0.75}, None, "rows", BEST_FIRST),
        ({"b-price": 0.95, "b-maths": 0.9, "b-speed": 0.8}, None, "rows", ("b-price", "b-maths", "b-speed")),
        (TWO_STATS, ChoiceRead("rows", below(0.7), 1.0), "numbers", ("b-price", "b-speed")),
        (TWO_STATS, ChoiceRead("rows", 1.0, below(0.7)), "numbers", ("b-price", "b-speed")),
        (TWO_STATS, ChoiceRead("rows", 1.0, None), "numbers", ("b-price", "b-speed")),
        (TWO_STATS, ChoiceRead("rows", 0.0, 0.0), "numbers", ("b-price", "b-speed")),
        # A Choice that may be read: both numbers at or above `fits`.
        (TWO_STATS, ChoiceRead("rows", 0.7, 0.7), "rows", ("b-price", "b-speed")),
        (TWO_STATS, ChoiceRead("rows", 1.0, 0.7), "rows", ("b-price", "b-speed")),
        (TWO_STATS, ChoiceRead("rows", 0.7, 1.0), "rows", ("b-price", "b-speed")),
        (ALL_SIX, ROWS, "rows", ("b-price", "b-speed", "b-limit", "b-maths")),
        (ALL_SIX, ChoiceRead("numbers", 1.0, 1.0), "numbers", ("b-price", "b-speed", "b-limit")),
        # A readable Choice for a layout that is unknown, or that cannot take enough of the blocks: deck order again.
        (TWO_STATS, ChoiceRead("nope", 1.0, 1.0), "numbers", ("b-price", "b-speed")),
        (TWO_STATS, ChoiceRead("", 1.0, 1.0), "numbers", ("b-price", "b-speed")),
        ({"b-maths": 0.9, "b-count": 0.8}, ChoiceRead("numbers", 1.0, 1.0), "rows", ("b-maths", "b-count")),
        (ONE_STAT_TWO_CAVEATS, ChoiceRead("numbers", 1.0, 1.0), "rows", ("b-maths", "b-price", "b-count")),
        # A readable Choice for a layout that would leave out the best block: deck order again.
        (
            {"b-speed": 0.9, "b-price": 0.8, "b-maths": 0.95, "b-limit": 0.75},
            ChoiceRead("numbers", 1.0, 1.0),
            "rows",
            BEST_FIRST,
        ),
    ],
)
def test_the_layout_and_the_blocks_it_takes(
    blocks: dict[str, float], choice: ChoiceRead | None, layout: str, taken: tuple[str, ...]
) -> None:
    r = new("price", "qa")
    d = offered(r, blocks=blocks, layout=choice)
    assert d.rule == "compose" and d.offer is not None
    assert (d.offer.layout, d.offer.blocks) == (layout, taken)


@pytest.mark.parametrize("choice", [None, ChoiceRead("numbers", 0.75, 0.8)], ids=["no choice", "Jev picks numbers"])
def test_a_layout_never_leaves_out_a_block_that_matches_better_than_the_ones_it_shows(choice: ChoiceRead | None) -> None:
    """A question about warnings that also touches two figures is not answered with the two figures alone."""
    r = new("price", "qa")
    d = offered(r, blocks={"b-maths": 0.95, "b-count": 0.93, "b-speed": 0.75, "b-price": 0.72}, layout=choice)
    assert d.offer is not None
    assert (d.offer.layout, d.offer.blocks) == ("rows", ("b-maths", "b-count", "b-speed", "b-price"))


def test_a_deck_whose_only_layout_takes_figures_offers_nothing_when_another_block_matches_best() -> None:
    deck = make_deck()
    figures_only = Deck(slides=deck.slides, blocks=deck.blocks, headlines=deck.headlines, layouts=deck.layouts[:1])
    assert [layout.id for layout in figures_only.layouts] == ["numbers"]
    r = new("price", "qa", deck=figures_only)
    mixed = answers(blocks={"b-maths": 0.95, "b-speed": 0.9, "b-price": 0.8})
    assert rule_ids(repeat(r, mixed, 5)) == ["stay"] * 5 and r.offer is None
    r = new("price", "qa", deck=figures_only)
    assert offered(r, blocks={"b-speed": 0.9, "b-price": 0.8, "b-maths": 0.75}).offer is not None


@pytest.mark.parametrize("value, read", [(0.5, True), (below(0.5), False)])
def test_a_choice_is_read_against_fits_from_the_settings(value: float, read: bool) -> None:
    r = new("price", "qa", thresholds={"fits": 0.5})
    d = offered(r, layout=ChoiceRead("rows", value, value), headline=ChoiceRead("h-careful", value, value))
    assert d.offer is not None
    assert (d.offer.layout, d.offer.headline) == (("rows", "h-careful") if read else ("numbers", ""))


@pytest.mark.parametrize(
    "cap, choice, taken",
    [
        (4, ROWS, ("b-price", "b-speed", "b-limit", "b-maths")),
        (6, ROWS, ("b-price", "b-speed", "b-limit", "b-maths")),  # the layout holds four at most
        (3, ROWS, ("b-price", "b-speed", "b-limit")),
        (2, ROWS, ("b-price", "b-speed")),
        (4, None, ("b-price", "b-speed", "b-limit")),  # `numbers` holds three at most
        (2, None, ("b-price", "b-speed")),
        (1, None, None),  # one block is fewer than blocks_min, so nothing can be offered
        (1, ROWS, None),
    ],
)
def test_a_composed_slide_never_carries_more_than_either_cap_allows(
    cap: int, choice: ChoiceRead | None, taken: tuple[str, ...] | None
) -> None:
    r = new("price", "qa", compose={"max_blocks": cap})
    d = offered(r, blocks=ALL_SIX, layout=choice)
    if taken is None:
        assert outcome(d) == ("stay", "stay", None) and r.offer is None
    else:
        assert d.offer is not None and d.offer.blocks == taken


@pytest.mark.parametrize(
    "blocks, taken",
    [
        ({"b-speed": 0.9, "b-price": 0.9}, ("b-price", "b-speed")),  # a tie: deck order
        ({"b-price": 0.75, "b-speed": 0.9}, ("b-speed", "b-price")),  # otherwise best first
        ({"b-step": 0.9, "b-count": 0.9, "b-maths": 0.9}, ("b-maths", "b-count", "b-step")),
        ({"b-step": 1.0, "b-count": 0.9, "b-maths": 0.9}, ("b-step", "b-maths", "b-count")),
    ],
)
def test_the_blocks_are_listed_best_first_and_ties_in_deck_order(
    blocks: dict[str, float], taken: tuple[str, ...]
) -> None:
    r = new("price", "qa")
    d = offered(r, blocks=blocks)
    assert d.offer is not None and d.offer.blocks == taken


def test_a_block_is_ranked_by_this_tick_and_not_by_how_long_it_has_matched() -> None:
    r = new("price", "qa", compose={"max_blocks": 2})
    repeat(r, answers(blocks={"b-maths": 0.99, "b-count": 0.99}), 5, end=T0 - 3)
    d = repeat(r, answers(blocks={"b-maths": 0.75, "b-count": 0.99, "b-step": 0.9}), 3)[-1]
    assert d.offer is not None and d.offer.blocks == ("b-count", "b-step")


@pytest.mark.parametrize(
    "headline, expected",
    [
        (None, ""),
        (ChoiceRead("h-numbers", 0.7, 0.7), "h-numbers"),
        (ChoiceRead("h-careful", 1.0, 1.0), "h-careful"),
        (ChoiceRead("h-numbers", below(0.7), 1.0), ""),
        (ChoiceRead("h-numbers", 1.0, below(0.7)), ""),
        (ChoiceRead("h-numbers", 1.0, None), ""),
        (ChoiceRead("nope", 1.0, 1.0), ""),  # Jev cannot write a headline: an id that was not prepared is not used
        (ChoiceRead("", 1.0, 1.0), ""),
        (ChoiceRead("The Numbers", 1.0, 1.0), ""),  # the text of a headline is not its id
    ],
)
def test_the_headline_is_the_readable_choice_or_empty(headline: ChoiceRead | None, expected: str) -> None:
    r = new("price", "qa")
    d = offered(r, headline=headline)
    assert d.offer is not None and d.offer.headline == expected
    assert d.offer.layout == "numbers", "The headline does not change the layout."


@pytest.mark.parametrize(
    "offer, title",
    [
        (ComposedOffer(("b-price", "b-speed"), "numbers", "h-numbers", 0.0), "The Numbers"),
        (ComposedOffer(("b-maths",), "rows", "h-careful", 0.0), "Where To Be Careful"),
        (ComposedOffer(("b-price", "b-speed"), "numbers", "", 0.0), "Price"),
        (ComposedOffer(("b-maths", "b-price"), "rows", "", 0.0), "Maths"),
        (ComposedOffer(("b-step",), "rows", "nope", 0.0), "First step"),
        (ComposedOffer((), "rows", "h-numbers", 0.0), "The Numbers"),
        (ComposedOffer((), "rows", "", 0.0), ""),
    ],
)
def test_offer_title_is_the_prepared_headline_or_the_label_of_the_first_block(offer: ComposedOffer, title: str) -> None:
    assert offer_title(make_deck(), offer) == title


# ----------------------------------------------------------------------------------------------
# Composed slides: the one waiting in the tray
# ----------------------------------------------------------------------------------------------


def test_the_same_composed_slide_is_not_offered_twice() -> None:
    r = new("price", "qa")
    first = offered(r).offer
    again = [r.tick(answers(blocks=TWO_STATS), T0 + i) for i in (1, 2, 3)]
    assert [outcome(d) for d in again] == [("stay", "stay", None)] * 3
    assert all(d.offer is None for d in again)
    assert r.offer is first and r.offer.made_at == T0, "The waiting slide keeps the time it was made."
    closer = r.tick(answers(blocks={"b-price": 0.99, "b-speed": 0.75}), T0 + 4)  # other numbers, the same slide
    assert closer.rule == "stay" and r.offer is first


@pytest.mark.parametrize(
    "change, expected",
    [
        (
            dict(headline=ChoiceRead("h-numbers", 0.9, 0.9)),
            ComposedOffer(("b-price", "b-speed"), "numbers", "h-numbers", T0),
        ),
        (dict(layout=ROWS), ComposedOffer(("b-price", "b-speed"), "rows", "", T0)),
    ],
)
def test_the_same_blocks_under_another_headline_or_layout_replace_the_waiting_slide_and_keep_its_time(
    change: dict[str, Any], expected: ComposedOffer
) -> None:
    r = new("price", "qa")
    first = offered(r).offer
    d = r.tick(answers(blocks=TWO_STATS, **change), T0 + 1)
    assert outcome(d) == ("offer_composed", "compose", None)
    assert d.offer == expected and d.offer != first
    assert r.offer is d.offer
    assert d.offer.made_at == T0, "The blocks have been waiting since the first offer, whatever they are called now."


def test_blocks_that_change_places_do_not_make_a_new_composed_slide() -> None:
    """Two blocks that match about equally well swap rank from tick to tick. That is the slide already waiting."""
    r = new("price", "qa")
    first = offered(r).offer
    assert first is not None and first.blocks == ("b-price", "b-speed")
    swapped = answers(blocks={"b-price": 0.8, "b-speed": 0.9})
    for step in range(1, 9):
        d = r.tick(swapped if step % 2 else answers(blocks=TWO_STATS), T0 + step)
        assert d.rule == "stay" and d.offer is None
        assert r.offer is first, "The waiting slide keeps its order and the time it was made."


def test_a_slide_whose_blocks_keep_changing_places_still_leaves_the_tray_after_offer_ttl_s() -> None:
    r = new("price", "qa", compose={"offer_ttl_s": 5.0})
    first = offered(r).offer
    swapped = answers(blocks={"b-price": 0.8, "b-speed": 0.9})
    for step in range(1, 6):
        r.tick(swapped if step % 2 else answers(blocks=TWO_STATS), T0 + step)
        assert r.offer is first
    d = r.tick(answers(blocks=TWO_STATS), T0 + 5.5)
    assert r.offer is None, "After offer_ttl_s the offer is gone."
    assert outcome(d) == ("stay", "stay", None) and d.offer is None, (
        "The same blocks still match, but a slide that ran out is not put back with a fresh countdown."
    )


def test_the_same_blocks_shown_in_another_order_are_the_slide_on_screen() -> None:
    r = new("price", "qa")
    offered(r)
    assert r.accept_offer(T0 + 1) is not None and r.on_screen == COMPOSED
    later = T0 + 60
    swapped = answers(blocks={"b-price": 0.8, "b-speed": 0.9})
    assert [d.offer for d in repeat(r, swapped, 5, end=later)] == [None] * 5 and r.offer is None


def test_a_block_that_joins_later_makes_a_new_composed_slide() -> None:
    r = new("price", "qa")
    three = {"b-price": 0.9, "b-speed": 0.8, "b-limit": 0.75}
    assert r.tick(answers(blocks=TWO_STATS), T0).rule == "stay"
    assert r.tick(answers(blocks=three), T0 + 1).rule == "stay"
    d = r.tick(answers(blocks=three), T0 + 2)
    assert d.offer == ComposedOffer(("b-price", "b-speed"), "numbers", "", T0 + 2)
    d = r.tick(answers(blocks=three), T0 + 3)
    assert d.offer == ComposedOffer(("b-price", "b-speed", "b-limit"), "numbers", "", T0 + 3)
    assert r.offer is d.offer


@pytest.mark.parametrize("ttl_s", [45.0, 2.5])
@pytest.mark.parametrize("how", ["expire_offer", "tick", "no_answer", "accept_offer"])
@pytest.mark.parametrize(
    "age, gone", [("ttl", False), ("just over ttl", True), ("just under ttl", False), ("far over ttl", True)]
)
def test_a_waiting_composed_slide_leaves_only_when_it_is_older_than_offer_ttl_s(
    ttl_s: float, how: str, age: str, gone: bool
) -> None:
    r = new("price", "qa", compose={"offer_ttl_s": ttl_s})
    offer = offered(r).offer
    ends = T0 + ttl_s
    at = {"ttl": ends, "just over ttl": above(ends), "just under ttl": below(ends), "far over ttl": T0 + 1e6}[age]
    if how == "expire_offer":
        assert r.expire_offer(at) is gone
        assert r.expire_offer(at) is False, "There is nothing left to drop the second time."
    elif how == "tick":
        assert r.tick(answers(), at).rule in ("stay", "min_on_screen")
    elif how == "no_answer":
        assert r.no_answer(at).rule == "no_answer"
    elif how == "accept_offer":
        accepted = r.accept_offer(at)
        assert accepted is (None if gone else offer)
        assert r.on_screen == ("price" if gone else COMPOSED)
        assert r.hold_left(at) == (0.0 if gone else 10.0)
        return
    assert r.offer is (None if gone else offer)
    assert r.on_screen == "price"


def test_expire_offer_with_nothing_waiting_does_nothing() -> None:
    r = new("price", "qa")
    assert r.expire_offer(T0) is False and r.expire_offer(1e12) is False
    assert r.offer is None
    assert r.dismissed() == frozenset() and r.quiet_since() is None


@pytest.mark.parametrize("how", ["expire_offer", "tick", "no_answer", "accept_offer"])
def test_a_composed_slide_that_ran_out_counts_as_dismissed_from_that_moment(how: str) -> None:
    """Otherwise the same slide is back on the next tick with a fresh countdown, for as long as its blocks match."""
    r = new("price", "qa", compose={"offer_ttl_s": 10.0, "dismiss_quiet_s": 20.0})
    offered(r)
    out = T0 + 10.5
    assert r.dismissed() == frozenset() and r.quiet_since() is None, "A waiting slide is not a dismissed one."
    if how == "expire_offer":
        assert r.expire_offer(out) is True
    elif how == "tick":
        assert outcome(r.tick(answers(blocks=TWO_STATS), out)) == ("stay", "stay", None)
    elif how == "no_answer":
        r.no_answer(out)
    else:
        assert r.accept_offer(out) is None, "A slide that ran out cannot be accepted any more."
    assert r.offer is None
    assert r.dismissed() == frozenset({"b-price", "b-speed"}) and r.quiet_since() == out
    assert r.ran_out() is True

    # A failed request sets the counts back to zero, so the blocks have to match on three ticks again.
    quiet = [r.tick(answers(blocks=TWO_STATS), out + after) for after in (0.5, 1.0, 1.5, 10.0, 20.0)]
    assert [outcome(d) for d in quiet] == [("stay", "stay", None)] * 5, "The slide came back during its quiet time."
    assert r.offer is None
    again = r.tick(answers(blocks=TWO_STATS), above(out + 20.0))
    assert outcome(again) == ("offer_composed", "compose", None), "After dismiss_quiet_s the slide may be offered again."
    assert again.offer is not None and again.offer.made_at == above(out + 20.0)
    assert r.dismissed() == frozenset() and r.quiet_since() is None and r.ran_out() is False


def test_a_slide_at_exactly_offer_ttl_s_has_not_run_out_and_starts_no_quiet_time() -> None:
    r = new("price", "qa", compose={"offer_ttl_s": 10.0})
    offer = offered(r).offer
    assert r.expire_offer(T0 + 10.0) is False
    assert r.offer is offer and r.dismissed() == frozenset() and r.quiet_since() is None


def test_the_reason_says_that_the_slide_ran_out_and_not_that_it_was_dismissed() -> None:
    r = new("price", "qa", compose={"offer_ttl_s": 10.0})
    offered(r)
    assert r.expire_offer(T0 + 11) is True
    d = r.tick(answers(blocks=TWO_STATS), T0 + 12)
    assert outcome(d) == ("stay", "stay", None)
    assert "ran out in the tray" in d.reason and "dismissed" not in d.reason
    assert not any(dash in d.reason for dash in DASHES)
    assert d.evidence == {"blocks": 2.0, "top_slide": 0.0, "held_back": 1.0}


def test_a_dismissal_after_a_slide_ran_out_is_named_as_a_dismissal_again() -> None:
    """The reason always names what happened to the slide that is remembered now."""
    r = new("price", "qa", compose={"offer_ttl_s": 10.0, "dismiss_quiet_s": 30.0})
    offered(r)
    assert r.expire_offer(T0 + 11) is True
    other = {"b-maths": 0.9, "b-count": 0.8}
    assert repeat(r, answers(blocks=other), 3, end=T0 + 15)[-1].rule == "compose"
    assert r.ran_out() is True
    assert r.dismiss_offer(T0 + 16) is True
    assert r.dismissed() == frozenset({"b-maths", "b-count"}) and r.quiet_since() == T0 + 16
    assert r.ran_out() is False
    d = repeat(r, answers(blocks=other), 3, end=T0 + 20)[-1]
    assert "you dismissed" in d.reason and "ran out" not in d.reason


def test_a_slide_much_like_the_one_that_ran_out_stays_out_and_another_slide_does_not() -> None:
    r = new("price", "qa", compose={"offer_ttl_s": 10.0})
    offered(r)
    assert r.expire_offer(T0 + 11) is True
    half_old = {"b-price": 0.9, "b-limit": 0.8}
    assert [outcome(d) for d in repeat(r, answers(blocks=half_old), 3, end=T0 + 15)] == [("stay", "stay", None)] * 3
    another = {"b-maths": 0.9, "b-count": 0.8}
    assert repeat(r, answers(blocks=another), 3, end=T0 + 19)[-1].rule == "compose"


def test_leaving_qa_mode_empties_the_tray_without_starting_a_quiet_time() -> None:
    """Only a slide that ran out or was dismissed is remembered. A mode change is neither."""
    r = new("price", "qa")
    offered(r)
    r.set_mode("talk", T0 + 1)
    assert r.offer is None and r.dismissed() == frozenset() and r.quiet_since() is None


def test_accepting_shows_the_composed_slide_and_starts_the_hold() -> None:
    r = new("price", "qa")
    offer = offered(r).offer
    assert r.accept_offer(T0 + 5) is offer
    assert (r.on_screen, r.showing, r.offer, r.return_to) == (COMPOSED, offer, None, "price")
    assert (r.shown_at, r.changed_at, r.hold_left(T0 + 5)) == (T0 + 5, T0 + 5, 10.0)
    assert (r.streaks(), r.block_streak("b-price"), r.block_streak("b-speed")) == ({}, 0, 0)
    assert r.next_slide() is None and r.finished(COMPOSED) is False
    assert r.tick(answers(blocks=TWO_STATS), below(T0 + 15)).rule == "manual_hold"
    assert r.tick(answers(blocks=TWO_STATS), T0 + 15).rule == "stay"
    assert r.accept_offer(T0 + 16) is None, "Nothing is waiting any more."
    assert r.on_screen == COMPOSED and r.showing is offer


def test_accepting_with_nothing_waiting_changes_nothing() -> None:
    r = new("price", "qa")
    r.tick(answers(started={"limits": 0.9}), T0)
    assert r.accept_offer(T0 + 1) is None
    assert (r.on_screen, r.showing, r.shown_at, r.hold_left(T0 + 1), r.streak("limits")) == ("price", None, 0.0, 0.0, 1)


def test_dismissing_empties_the_tray_slot_and_changes_nothing_else() -> None:
    r = new("price", "qa")
    offered(r)
    assert r.dismiss_offer() is True
    assert r.dismiss_offer() is False
    assert (r.offer, r.showing, r.on_screen, r.hold_left(T0), r.changed_at) == (None, None, "price", 0.0, -math.inf)
    assert r.accept_offer(T0 + 1) is None


def test_a_dismissed_composed_slide_does_not_come_straight_back() -> None:
    """The presenter said no. While the same blocks keep matching, the same slide must not be offered again."""
    r = new("price", "qa")
    offered(r)
    assert r.dismiss_offer() is True
    after = [r.tick(answers(blocks=TWO_STATS), T0 + 0.5 * i) for i in (1, 2, 3)]
    assert [outcome(d) for d in after] == [("stay", "stay", None)] * 3, (
        "The slide that was dismissed half a second ago was put back in the tray."
    )
    assert r.offer is None


def test_a_dismissed_composed_slide_is_offered_again_once_the_quiet_time_is_over() -> None:
    """The quiet time runs from the dismissal. At exactly `dismiss_quiet_s` it still holds, a moment later it is over."""
    r = new("price", "qa", compose={"dismiss_quiet_s": 20.0})
    offered(r)
    assert r.dismiss_offer(T0) is True
    assert r.dismissed() == frozenset({"b-price", "b-speed"})
    quiet = [r.tick(answers(blocks=TWO_STATS), T0 + after) for after in (1.0, 10.0, 19.0, 20.0)]
    assert [outcome(d) for d in quiet] == [("stay", "stay", None)] * 4
    assert r.offer is None and r.dismissed() == frozenset({"b-price", "b-speed"})
    again = r.tick(answers(blocks=TWO_STATS), above(T0 + 20.0))
    assert outcome(again) == ("offer_composed", "compose", None)
    assert again.offer is not None and again.offer.blocks == ("b-price", "b-speed")
    assert r.dismissed() == frozenset()


def test_a_dismissal_without_a_time_starts_its_quiet_time_at_the_next_tick() -> None:
    r = new("price", "qa", compose={"dismiss_quiet_s": 20.0})
    offered(r)
    assert r.dismiss_offer() is True
    assert r.tick(answers(blocks=TWO_STATS), T0 + 5).rule == "stay"  # the quiet time starts here
    assert r.tick(answers(blocks=TWO_STATS), T0 + 25).rule == "stay"  # exactly 20 seconds later: still quiet
    assert r.tick(answers(blocks=TWO_STATS), above(T0 + 25)).rule == "compose"


def test_a_failed_request_also_starts_and_ends_the_quiet_time() -> None:
    r = new("price", "qa", compose={"dismiss_quiet_s": 20.0})
    offered(r)
    r.dismiss_offer()
    assert r.no_answer(T0 + 5).rule == "no_answer"
    assert r.dismissed() == frozenset({"b-price", "b-speed"})
    assert r.no_answer(above(T0 + 25)).rule == "no_answer"
    assert r.dismissed() == frozenset()


def test_the_reason_says_why_the_dismissed_slide_stays_out() -> None:
    r = new("price", "qa")
    offered(r)
    r.dismiss_offer(T0)
    d = r.tick(answers(blocks=TWO_STATS), T0 + 1)
    assert outcome(d) == ("stay", "stay", None)
    assert "dismissed" in d.reason
    assert not any(dash in d.reason for dash in DASHES)
    # The evidence tells it apart from a plain stay, so a report or a recording can say what was held back.
    assert d.evidence == {"blocks": 2.0, "top_slide": 0.0, "held_back": 1.0}
    assert d.offer is None
    plain = new("price", "qa").tick(answers(), T0)
    assert outcome(plain) == ("stay", "stay", None) and "held_back" not in plain.evidence


@pytest.mark.parametrize(
    "blocks, layout, comes_back",
    [
        # The same two figures in the other order: the same slide.
        ({"b-price": 0.8, "b-speed": 0.9}, None, False),
        # One more figure next to the two dismissed ones: two of its three blocks are old.
        ({"b-price": 0.9, "b-speed": 0.8, "b-limit": 0.7}, None, False),
        # One old block and one new one: half of it is old.
        ({"b-price": 0.9, "b-limit": 0.8}, None, False),
        # One old block among three: less than half is old, so this is another slide.
        ({"b-price": 0.9, "b-maths": 0.95, "b-count": 0.8}, None, True),
        # Nothing in common.
        ({"b-maths": 0.9, "b-count": 0.8}, None, True),
    ],
)
def test_a_slide_much_like_the_dismissed_one_stays_out_and_another_slide_does_not(
    blocks: dict[str, float], layout: ChoiceRead | None, comes_back: bool
) -> None:
    r = new("price", "qa")
    offered(r)
    r.dismiss_offer(T0)
    decisions = repeat(r, answers(blocks=blocks, layout=layout), 3, end=T0 + 6)
    if comes_back:
        assert outcome(decisions[-1]) == ("offer_composed", "compose", None)
        assert r.offer is not None
    else:
        assert [outcome(d) for d in decisions] == [("stay", "stay", None)] * 3
        assert r.offer is None


def test_a_later_dismissal_replaces_the_earlier_one() -> None:
    r = new("price", "qa", compose={"dismiss_quiet_s": 30.0})
    offered(r)
    r.dismiss_offer(T0)
    other = {"b-maths": 0.9, "b-count": 0.8}
    assert repeat(r, answers(blocks=other), 3, end=T0 + 6)[-1].rule == "compose"
    assert r.dismiss_offer(T0 + 7) is True
    assert r.dismissed() == frozenset({"b-maths", "b-count"})
    # The first slide is free again, the second one is quiet now.
    assert repeat(r, answers(blocks=TWO_STATS), 3, end=T0 + 12)[-1].rule == "compose"
    r.accept_offer(T0 + 13)
    assert r.on_screen == COMPOSED


def test_dismissing_nothing_does_not_start_a_quiet_time() -> None:
    r = new("price", "qa")
    assert r.dismiss_offer(T0) is False
    assert r.dismissed() == frozenset()
    assert offered(r).rule == "compose"


def test_a_slide_change_and_a_mode_switch_keep_the_quiet_time() -> None:
    """The presenter said no to that slide. Moving on by key does not make the answer a yes."""
    r = new("price", "qa", timers={"manual_hold_s": 0.0, "cooldown_s": 0.0, "min_on_screen_s": 0.0})
    offered(r)
    r.dismiss_offer(T0)
    r.key("types", T0 + 1)
    r.set_mode("talk", T0 + 2)
    r.set_mode("qa", T0 + 3)
    assert [d.rule for d in repeat(r, answers(blocks=TWO_STATS), 3, end=T0 + 9)] == ["stay"] * 3
    assert r.offer is None


def waiting_then(event: str) -> tuple[Rules, ComposedOffer]:
    """A Q&A session with a composed slide waiting in the tray, and then `event`."""
    r = new("price", "qa", timers={"manual_hold_s": 0.0})
    offer = offered(r).offer
    assert offer is not None and r.offer is offer
    if event == "key_other":
        assert r.key("limits", T0 + 1) is True
    elif event == "key_same":
        assert r.key("price", T0 + 1) is False
    elif event == "jump":
        decisions = repeat(r, answers(started={"limits": 0.9}), 3, end=T0 + 3)
        assert rule_ids(decisions) == ["stay", "stay", "other_started"]
    elif event == "two_ticks_towards_a_jump":
        repeat(r, answers(started={"limits": 0.9}), 2, end=T0 + 2)
    elif event == "talk_mode":
        assert r.set_mode("talk", T0 + 1) is None
    elif event == "qa_again":
        assert r.set_mode("qa", T0 + 1) is None
    elif event == "pause":
        r.set_paused(True)
    elif event == "no_answer":
        r.no_answer(T0 + 1)
    elif event == "still_on_topic":
        assert r.tick(answers(still=1.0), T0 + 1).rule == "still_on_topic"
    else:
        raise AssertionError(event)
    return r, offer


@pytest.mark.parametrize("event", ["key_other", "jump", "talk_mode"])
def test_every_slide_change_and_a_switch_to_talk_mode_remove_the_waiting_composed_slide(event: str) -> None:
    r, _ = waiting_then(event)
    assert r.offer is None
    assert r.accept_offer(T0 + 4) is None
    assert r.on_screen != COMPOSED


@pytest.mark.parametrize(
    "event", ["key_same", "two_ticks_towards_a_jump", "qa_again", "pause", "no_answer", "still_on_topic"]
)
def test_what_is_not_a_slide_change_leaves_the_waiting_composed_slide_in_the_tray(event: str) -> None:
    r, offer = waiting_then(event)
    assert r.offer is offer
    assert r.accept_offer(T0 + 4) is offer


def test_the_composed_slide_on_screen_is_not_offered_again_but_a_different_one_is() -> None:
    r = new("price", "qa")
    shown = offered(r).offer
    r.accept_offer(T0 + 1)
    same = repeat(r, answers(blocks=TWO_STATS), 5, end=T0 + 20)
    assert rule_ids(same) == ["stay"] * 5 and r.offer is None
    d = r.tick(answers(blocks=TWO_STATS, headline=ChoiceRead("h-numbers", 0.9, 0.9)), T0 + 21)
    assert d.rule == "compose" and d.offer is not None and d.offer.headline == "h-numbers"
    assert r.showing is shown and r.on_screen == COMPOSED
    second = r.accept_offer(T0 + 22)
    assert second is d.offer and r.showing is second and r.on_screen == COMPOSED
    assert r.return_to == "price", "Going from one composed slide to the next keeps the deck slide to go back to."


def test_from_a_composed_slide_a_rule_can_jump_to_any_deck_slide() -> None:
    r = new("price", "qa")
    offered(r)
    r.accept_offer(T0 + 1)
    decisions = repeat(r, answers(started={"price": 0.9}), 3, end=T0 + 20)  # `price` is no longer on screen
    assert outcome(decisions[-1]) == ("jump", "other_started", "price")
    assert (r.on_screen, r.showing, r.return_to) == ("price", None, "price")


def test_from_a_composed_slide_a_key_goes_to_a_deck_slide() -> None:
    r = new("price", "qa")
    offered(r)
    r.accept_offer(T0 + 1)
    assert r.key("price", T0 + 2) is True, "The slide on screen was the composed one, so this is a change."
    assert (r.on_screen, r.showing, r.return_to) == ("price", None, "price")
    r = new("price", "qa")
    offered(r)
    r.accept_offer(T0 + 1)
    assert r.key("end", T0 + 2) is True
    assert (r.on_screen, r.showing, r.return_to) == ("end", None, "end")


# ----------------------------------------------------------------------------------------------
# set_mode and set_paused
# ----------------------------------------------------------------------------------------------


def test_switching_to_qa_mode_keeps_the_slide_and_drops_the_special_status_of_the_next_slide() -> None:
    r = new("price")
    r.tick(answers(started={"types": 0.9}), T0)
    assert r.set_mode("qa", T0 + 1) is None
    assert (r.mode, r.on_screen, r.streaks(), r.changed_at) == ("qa", "price", {}, -math.inf)
    assert r.next_slide() is None
    assert r.tick(answers(started={"types": 0.84}), T0 + 2).rule == "stay"
    assert r.streak("types") == 0


def test_switching_to_talk_mode_from_a_deck_slide_shows_nothing_new() -> None:
    r = new("limits", "qa")
    assert r.set_mode("talk", T0) is None
    assert (r.mode, r.on_screen, r.shown_at, r.changed_at) == ("talk", "limits", 0.0, -math.inf)
    assert r.next_slide() is not None and r.next_slide().id == "end"


def test_switching_to_talk_mode_from_a_composed_slide_goes_back_to_the_last_deck_slide() -> None:
    r = new("price", "qa")
    assert repeat(r, answers(started={"limits": 0.9}), 3)[-1].rule == "other_started"
    offer = offered(r, end=T0 + 10).offer
    assert r.accept_offer(T0 + 11) is offer
    assert (r.on_screen, r.return_to) == (COMPOSED, "limits")
    assert r.set_mode("talk", T0 + 12) == "limits"
    assert (r.mode, r.on_screen, r.showing, r.offer, r.return_to) == ("talk", "limits", None, None, "limits")
    assert (r.shown_at, r.changed_at) == (T0 + 12, T0 + 12)
    assert r.set_mode("talk", T0 + 13) is None, "The mode is already talk, so there is nothing to show."


def test_switching_to_the_mode_already_on_changes_nothing() -> None:
    r = new("price", "qa")
    offer = offered(r).offer
    before = r.view(T0)
    assert r.set_mode("qa", T0 + 1) is None
    assert r.view(T0) == before and r.offer is offer


@pytest.mark.parametrize("mode", ["", "QA", "talk ", "q&a", "composed", None, 1])
def test_an_unknown_mode_is_refused_and_changes_nothing(mode: Any) -> None:
    r = new("price")
    r.tick(answers(started={"types": 0.9}), T0)
    with pytest.raises(ValueError):
        r.set_mode(mode, T0 + 1)
    assert (r.mode, r.streak("types")) == ("talk", 1)


def test_pausing_stops_every_rule_and_resuming_starts_the_counts_from_zero() -> None:
    r = new("price")
    go = answers(started={"types": 0.9})
    r.set_paused(True)
    assert r.paused is True
    paused = repeat(r, go, 3)
    assert [outcome(d) for d in paused] == [("stay", "paused", None)] * 3
    r.set_paused(False)
    assert r.paused is False and r.streaks() == {}
    assert rule_ids([r.tick(go, T0 + 1), r.tick(go, T0 + 2)]) == ["stay", "next_started"]


def test_pausing_twice_or_resuming_twice_is_the_same_as_once() -> None:
    r = new("price", thresholds={"next_ticks": 9})
    r.set_paused(False)
    r.tick(answers(started={"types": 0.9}), T0)
    r.set_paused(False)
    assert (r.paused, r.streak("types")) == (False, 1)
    r.set_paused(True)
    r.tick(answers(started={"types": 0.9}), T0 + 1)
    r.set_paused(True)
    assert (r.paused, r.streak("types")) == (True, 1), "The second pause is not a new pause, so nothing is set back."


def test_the_presenter_can_still_steer_while_paused() -> None:
    r = new("price", "qa")
    offer = offered(r).offer
    r.set_paused(True)
    assert r.accept_offer(T0 + 1) is offer and r.on_screen == COMPOSED
    assert r.key("end", T0 + 2) is True and r.on_screen == "end"
    assert r.set_mode("talk", T0 + 3) is None and r.mode == "talk"
    assert r.tick(answers(), T0 + 4).rule == "paused"


# ----------------------------------------------------------------------------------------------
# Block counts
# ----------------------------------------------------------------------------------------------

BLOCK_RESETS: dict[str, Any] = {
    "a tick below the bar": lambda r: r.tick(answers(blocks={"b-price": below(0.7), "b-speed": below(0.7)}), T0),
    "a tick that did not ask about the blocks": lambda r: r.tick(answers(blocks={"b-step": 0.1}), T0),
    "a tick with no answers at all": lambda r: r.tick(answers(), T0),
    "a key press that changes the slide": lambda r: r.key("end", T0),
    "a key press on the slide already shown": lambda r: r.key("price", T0),
    "a pause": lambda r: r.set_paused(True),
    "a switch to talk mode": lambda r: r.set_mode("talk", T0),
    "no answer from Jev": lambda r: r.no_answer(T0),
}


@pytest.mark.parametrize("event", list(BLOCK_RESETS))
def test_these_events_set_every_block_count_back_to_zero(event: str) -> None:
    r = new("price", "qa", thresholds={"block_ticks": 9})
    repeat(r, answers(blocks=TWO_STATS), 2, end=T0 - 1)
    assert r.view(T0)["block_streaks"] == {"b-price": 2, "b-speed": 2}
    BLOCK_RESETS[event](r)
    assert r.view(T0)["block_streaks"] == {}
    assert (r.block_streak("b-price"), r.block_streak("b-speed")) == (0, 0)


BLOCK_KEEPS: dict[str, tuple[Any, int]] = {
    "a stale answer": (lambda r: r.stale(), 2),
    # The specification sets only the slide counts back when the presenter is still on topic.
    "still_on_topic at its threshold": (lambda r: r.tick(answers(still=1.0, blocks=TWO_STATS), T0), 3),
    "a slide in the way": (lambda r: r.tick(answers(started={"limits": 0.8}, blocks=TWO_STATS), T0), 3),
    "a switch to the mode already on": (lambda r: r.set_mode("qa", T0), 2),
    "resume when nothing was paused": (lambda r: r.set_paused(False), 2),
    "an expiry check": (lambda r: r.expire_offer(T0 + 1000), 2),
}


@pytest.mark.parametrize("event", list(BLOCK_KEEPS))
def test_these_events_do_not_set_the_block_counts_back(event: str) -> None:
    r = new("price", "qa", thresholds={"block_ticks": 9})
    repeat(r, answers(blocks=TWO_STATS), 2, end=T0 - 1)
    act, count = BLOCK_KEEPS[event]
    act(r)
    assert (r.block_streak("b-price"), r.block_streak("b-speed")) == (count, count)


def test_blocks_are_not_counted_in_talk_mode() -> None:
    r = new("price", "talk")
    repeat(r, answers(blocks=ALL_SIX), 4)
    assert r.view(T0)["block_streaks"] == {}
    r.set_mode("qa", T0 + 1)
    assert rule_ids(repeat(r, answers(blocks=TWO_STATS), 3, end=T0 + 4)) == ["stay", "stay", "compose"]


# ----------------------------------------------------------------------------------------------
# key()
# ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "slide_id", ["nope", "", COMPOSED, "Price", "price ", " price", "príce", "日本語", "x" * 10_000]
)
def test_a_key_for_an_unknown_slide_raises_and_changes_nothing(slide_id: str) -> None:
    r = new("price")
    r.tick(answers(started={"types": 0.9}), T0)
    with pytest.raises(KeyError):
        r.key(slide_id, T0 + 1)
    assert (r.on_screen, r.streak("types"), r.hold_left(T0 + 1), r.shown_at) == ("price", 1, 0.0, 0.0)
    assert r.tick(answers(started={"types": 0.9}), T0 + 2).rule == "next_started", "No hold was started."


def test_a_key_for_another_slide_shows_it_and_starts_the_hold() -> None:
    r = new("price")
    r.tick(answers(started={"types": 0.9, "limits": 0.9}), T0)
    assert r.key("end", T0 + 1) is True
    assert (r.on_screen, r.return_to, r.shown_at, r.changed_at) == ("end", "end", T0 + 1, T0 + 1)
    assert r.hold_left(T0 + 1) == 10.0 and r.streaks() == {}


def test_a_key_for_the_slide_already_shown_changes_nothing_but_still_starts_the_hold() -> None:
    r = new("price", now=20.0)
    r.tick(answers(started={"types": 0.9}), T0)
    assert r.key("price", T0 + 1) is False
    assert (r.on_screen, r.return_to, r.shown_at, r.changed_at) == ("price", "price", 20.0, -math.inf)
    assert r.hold_left(T0 + 1) == 10.0
    assert r.streaks() == {}
    d = r.tick(answers(handing_off=1.0, started={"types": 1.0}), T0 + 2)
    assert outcome(d) == ("stay", "manual_hold", None), "A key press means the presenter is steering."


def test_a_key_can_show_a_slide_that_jev_is_never_asked_about() -> None:
    r = new("price")
    assert r.key("intro", T0) is True and r.on_screen == "intro"
    assert r.key("intro", T0 + 1) is False


def test_keys_walk_through_the_whole_deck_in_any_order() -> None:
    r = new("intro")
    order = ["end", "price", "price", "intro", "limits", "types", "end"]
    changed = [r.key(slide_id, T0 + i) for i, slide_id in enumerate(order)]
    assert changed == [True, True, False, True, True, True, True]
    assert (r.on_screen, r.return_to) == ("end", "end")
    assert r.hold_left(T0 + 6) == 10.0


# ----------------------------------------------------------------------------------------------
# The tray
# ----------------------------------------------------------------------------------------------

READ = dict(still=0.8, started={"types": 0.6, "limits": 0.3, "end": 0.5, "intro": 0.1, "price": 0.99})


def test_the_tray_in_talk_mode_is_the_slide_on_screen_the_next_slide_and_the_leading_other_slide() -> None:
    assert new("price").tray(answers(**READ)) == (
        TrayItem("current", "price", "What It Costs", 0.8),
        TrayItem("next", "types", "Three Answer Types", 0.6),
        TrayItem("other", "end", "Thank You", 0.5),
    )


def test_the_tray_in_qa_mode_is_the_slide_on_screen_and_the_two_leading_other_slides() -> None:
    assert new("price", "qa").tray(answers(**READ)) == (
        TrayItem("current", "price", "What It Costs", 0.8),
        TrayItem("other", "types", "Three Answer Types", 0.6),
        TrayItem("other", "end", "Thank You", 0.5),
    )


def test_the_tray_on_the_last_slide_has_no_next_and_lists_ties_in_deck_order() -> None:
    assert new("end").tray(answers(started={"price": 0.2, "limits": 0.6, "types": 0.6})) == (
        TrayItem("current", "end", "Thank You", None),
        TrayItem("other", "types", "Three Answer Types", 0.6),
        TrayItem("other", "limits", "Where It Fails", 0.6),
    )


@pytest.mark.parametrize("given", [None, TickAnswers()])
def test_the_tray_without_answers_shows_what_is_known_with_no_scores(given: TickAnswers | None) -> None:
    assert new("price").tray(given) == (
        TrayItem("current", "price", "What It Costs", None),
        TrayItem("next", "types", "Three Answer Types", None),
    )
    assert new("price", "qa").tray(given) == (TrayItem("current", "price", "What It Costs", None),)
    assert new("end").tray(given) == (TrayItem("current", "end", "Thank You", None),)


def test_the_tray_lists_only_slides_that_were_asked_about_and_never_an_unknown_one() -> None:
    tray = new("price").tray(answers(started={"limits": 0.0, "ghost": 1.0}))
    assert tray == (
        TrayItem("current", "price", "What It Costs", None),
        TrayItem("next", "types", "Three Answer Types", None),
        TrayItem("other", "limits", "Where It Fails", 0.0),
    )


def test_the_tray_shows_a_waiting_composed_slide_last() -> None:
    r = new("price", "qa")
    offered(r)
    assert r.tray(answers(still=0.2, started={"limits": 0.4, "end": 0.3, "types": 0.2}, blocks=TWO_STATS)) == (
        TrayItem("current", "price", "What It Costs", 0.2),
        TrayItem("other", "limits", "Where It Fails", 0.4),
        TrayItem("other", "end", "Thank You", 0.3),
        TrayItem("composed", COMPOSED, "Price", None),
    )
    r.tick(answers(blocks=TWO_STATS, headline=ChoiceRead("h-numbers", 0.9, 0.9)), T0 + 1)
    assert r.tray()[-1] == TrayItem("composed", COMPOSED, "The Numbers", None)
    r.dismiss_offer()
    assert r.tray() == (TrayItem("current", "price", "What It Costs", None),)


def test_the_tray_while_a_composed_slide_is_on_screen() -> None:
    r = new("price", "qa")
    offered(r, headline=ChoiceRead("h-numbers", 0.9, 0.9))
    r.accept_offer(T0 + 1)
    assert r.tray(answers(still=0.9, started={"price": 0.4, "limits": 0.3, "end": 0.35})) == (
        TrayItem("current", COMPOSED, "The Numbers", 0.9),
        TrayItem("other", "price", "What It Costs", 0.4),  # the deck slide it replaced is an option again
        TrayItem("other", "end", "Thank You", 0.35),
    )


def test_reading_the_tray_changes_nothing() -> None:
    r = new("price", "qa")
    offered(r, started={"limits": 0.4})
    before = (r.view(T0), r.offer)
    for _ in range(3):
        r.tray(answers(still=1.0, started={"limits": 1.0}, blocks=ALL_SIX, covered=PRICE_COVERED))
    assert (r.view(T0), r.offer) == before


# ----------------------------------------------------------------------------------------------
# view()
# ----------------------------------------------------------------------------------------------


def test_the_view_of_a_new_session() -> None:
    assert new("price").view(T0) == {
        "on_screen": "price",
        "mode": "talk",
        "paused": False,
        "hold_s": 0.0,
        "on_screen_s": 100.0,
        "streaks": {},
        "block_streaks": {},
        "covered": [],
        "finished": False,
        "offer": False,
    }


def test_the_view_in_the_middle_of_a_qa_session() -> None:
    r = new("price", "qa")
    offered(r, covered={"price.output_free": 1.0, "price.per_million": 1.0, "end.ask": 0.5}, started={"limits": 0.4})
    r.set_paused(True)
    assert r.tick(answers(blocks=TWO_STATS, started={"limits": 0.9}), T0 + 1).rule == "paused"
    assert r.view(T0 + 1) == {
        "on_screen": "price",
        "mode": "qa",
        "paused": True,
        "hold_s": 0.0,
        "on_screen_s": 101.0,
        "streaks": {"limits": 1},
        "block_streaks": {"b-price": 1, "b-speed": 1},
        "covered": ["end.ask", "price.output_free", "price.per_million"],
        "finished": True,
        "offer": True,
    }


def test_the_view_while_a_composed_slide_is_waiting_and_then_on_screen() -> None:
    r = new("price", "qa")
    offered(r)
    assert r.view(T0)["offer"] is True and r.view(T0)["block_streaks"] == {"b-price": 3, "b-speed": 3}
    r.accept_offer(T0 + 1)
    assert r.view(T0 + 2.5) == {
        "on_screen": COMPOSED,
        "mode": "qa",
        "paused": False,
        "hold_s": 8.5,
        "on_screen_s": 1.5,
        "streaks": {},
        "block_streaks": {},
        "covered": [],
        "finished": False,
        "offer": False,
    }


def test_the_view_is_plain_json_rounded_to_milliseconds_and_never_negative() -> None:
    r = new("price", now=50.0)
    r.key("price", 50.0)
    r.tick(answers(started={"limits": 0.9}, covered=PRICE_COVERED), 50.0 + 1 / 3)
    view = r.view(50.0 + 1 / 3)
    assert (view["hold_s"], view["on_screen_s"]) == (9.667, 0.333)
    assert json.loads(json.dumps(view)) == view
    early = r.view(40.0)  # a time before the slide was shown must not give a negative age
    assert early["on_screen_s"] == 0.0 and early["hold_s"] == 20.0
    assert r.view(1e9)["hold_s"] == 0.0


def test_the_view_is_a_copy() -> None:
    r = new("price", "qa")
    r.tick(answers(started={"limits": 0.9}, blocks=TWO_STATS, covered=PRICE_COVERED), T0)
    view = r.view(T0)
    view["streaks"]["limits"] = 99
    view["block_streaks"]["b-price"] = 99
    view["covered"].append("made.up")
    assert (r.streak("limits"), r.block_streak("b-price"), r.covered) == (1, 1, set(PRICE_COVERED))


# ----------------------------------------------------------------------------------------------
# What the audience reads
# ----------------------------------------------------------------------------------------------


def one_decision_per_rule() -> dict[str, Decision]:
    """A decision of every rule there is, each made in the plainest situation in which the rule fires."""
    decisions = {rule: play(rule)[1] for rule in CHANGING_RULES}
    for state in ("paused", "manual_hold", "cooldown", "min_on_screen"):
        decisions[state] = prepared(state, "talk").tick(answers(), T0)
    decisions["asked_next"] = new("price").tick(answers(asks_next=0.9, started={"types": 0.05}), T0)
    decisions["still_on_topic"] = new("price").tick(answers(still=0.9), T0)
    decisions["stay"] = new("price").tick(answers(), T0)
    decisions["no_answer"] = new("price").no_answer(T0)
    decisions["stale"] = new("price").stale()
    return decisions


def test_every_rule_id_is_reached_and_every_decision_names_its_rule() -> None:
    decisions = one_decision_per_rule()
    assert set(decisions) == set(RULE_IDS)
    assert all(d.rule == rule_id for rule_id, d in decisions.items())


@pytest.mark.parametrize("rule_id", RULE_IDS)
def test_every_reason_is_a_plain_sentence(rule_id: str) -> None:
    reason = one_decision_per_rule()[rule_id].reason
    assert reason and reason[0].isupper() and reason.endswith(".")
    assert not any(mark in reason for mark in DASHES + ("\n", "  ", "None", "{", "}", "_"))


@pytest.mark.parametrize(
    "rule_id, said",
    [
        ("manual_hold", "resume in 7 s"),
        ("cooldown", "another 1 s"),
        ("min_on_screen", "up for 3 s. It stays for another 3 s"),
        ("handoff", '"Three Answer Types"'),
        ("next_started", '"Three Answer Types", on 2 ticks in a row'),
        ("finished", '"Three Answer Types"'),
        ("other_started", '"Where It Fails", on 3 ticks in a row'),
        ("compose", "2 prepared blocks"),
    ],
)
def test_a_reason_names_the_slide_and_the_numbers_it_was_decided_on(rule_id: str, said: str) -> None:
    assert said in one_decision_per_rule()[rule_id].reason


@pytest.mark.parametrize(
    "rule_id", ["paused", "manual_hold", "cooldown", "min_on_screen", "still_on_topic", "stay", "no_answer", "stale"]
)
def test_a_decision_to_stay_carries_no_target_and_no_offer(rule_id: str) -> None:
    d = one_decision_per_rule()[rule_id]
    assert (d.action, d.target, d.offer) == ("stay", None, None)


def test_titles_with_unicode_quotes_and_great_length_reach_the_reason_and_the_tray_unchanged() -> None:
    title = 'Größe "und" Kosten 日本語 \U0001f600 ' + "x" * 3000
    slides = (
        Slide("a", 0, "A", "S", "the first topic"),
        Slide("größe-日本", 1, title, "S", "the second topic"),
        Slide("c", 2, "", "S", "a slide with an empty title"),
    )
    r = Rules(Deck(slides=slides), make_settings())
    d = r.tick(answers(handing_off=1.0, started={"größe-日本": 1.0}), T0)
    assert outcome(d) == ("advance", "handoff", "größe-日本")
    assert title in d.reason
    assert r.tray() == (TrayItem("current", "größe-日本", title, None), TrayItem("next", "c", "", None))
    assert r.view(T0)["on_screen"] == "größe-日本"


def test_the_small_deck_is_the_one_these_tables_were_written_for() -> None:
    deck = make_deck()
    assert tuple(slide.id for slide in deck.slides) == SLIDE_IDS == ("intro", "price", "types", "limits", "end")
    assert [block.kind for block in deck.blocks] == ["stat", "stat", "stat", "caveat", "caveat", "step"]
    assert [(layout.id, layout.kinds, layout.min_blocks, layout.max_blocks) for layout in deck.layouts] == [
        ("numbers", ("stat",), 2, 3),
        ("rows", (), 2, 4),
    ]
    assert [h.id for h in deck.headlines] == ["h-numbers", "h-careful"]
    assert isinstance(deck.blocks[0], Block) and isinstance(deck.headlines[0], Headline)


# ------------------------------------------------- the settled tick after a question (tick.qa_settle_s)


def test_on_a_settled_qa_tick_one_answer_at_the_bar_is_enough_to_jump() -> None:
    plain = new("price", "qa")
    assert plain.tick(answers(started={"limits": 0.95}), T0).rule == "stay"
    settled = new("price", "qa")
    decision = settled.tick(answers(started={"limits": 0.95}), T0, settled=True)
    assert outcome(decision) == ("jump", "other_started", "limits")
    assert "finished question" in decision.reason


@pytest.mark.parametrize(
    "started",
    [
        {"limits": 0.84},  # below other_started
        {"limits": 0.95, "types": 0.8},  # not other_lead ahead
    ],
)
def test_a_settled_tick_keeps_every_other_condition_of_a_jump(started: dict[str, float]) -> None:
    r = new("price", "qa")
    assert r.tick(answers(started=started), T0, settled=True).rule == "stay"


def test_a_settled_tick_still_stays_when_the_question_is_about_the_slide_on_screen() -> None:
    r = new("price", "qa")
    assert r.tick(answers(still=0.9, started={"limits": 0.95}), T0, settled=True).rule == "still_on_topic"


def test_a_settled_tick_waits_for_the_timers() -> None:
    r = new("price", "qa", now=T0 - 1)
    assert r.tick(answers(started={"limits": 0.95}), T0, settled=True).rule == "min_on_screen"


def test_on_a_settled_qa_tick_one_answer_is_enough_to_compose() -> None:
    plain = new("price", "qa")
    assert plain.tick(answers(blocks=TWO_STATS), T0).rule == "stay"
    settled = new("price", "qa")
    assert settled.tick(answers(blocks=TWO_STATS), T0, settled=True).rule == "compose"
    # A slide that could be jumped to still keeps the composed slide out.
    blocked = new("price", "qa")
    assert blocked.tick(answers(blocks=TWO_STATS, started={"limits": 0.9, "types": 0.88}), T0, settled=True).rule == "stay"


def test_settled_changes_nothing_in_talk_mode() -> None:
    r = new("intro", "talk")
    assert r.tick(answers(started={"limits": 0.95}), T0, settled=True).rule == "stay"
    assert r.streak("limits") == 1
