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

from director.rules import COMPOSED, NO_ANSWER, RULE_IDS, RULES, STALE, Rules, offer_title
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


def below(x: float) -> float:
    """The nearest number below `x`."""
    return math.nextafter(x, -math.inf)


def above(x: float) -> float:
    """The nearest number above `x`."""
    return math.nextafter(x, math.inf)


def new(on: str = "price", mode: str = "talk", *, now: float = 0.0, deck: Deck | None = None, **sections: Any) -> Rules:
    """A `Rules` on the small deck, with some settings replaced, for example `thresholds={"next_ticks": 1}`."""
    return Rules(deck or make_deck(), make_settings(**sections), on_screen=on, mode=mode, now=now)  # type: ignore[arg-type]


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
    assert len(set(RULE_IDS)) == len(RULE_IDS) == 13


@pytest.mark.parametrize("rule", RULES + (NO_ANSWER, STALE), ids=lambda rule: rule.id)
def test_every_summary_is_a_plain_sentence(rule: Any) -> None:
    assert rule.summary.endswith(".")
    assert rule.summary[0].isupper() or rule.summary.split()[0] in ("handing_off", "still_on_topic")
    assert "—" not in rule.summary and "–" not in rule.summary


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
def test_the_last_slide_has_no_next_but_can_still_be_left_by_a_jump(mode: str) -> None:
    r = new("end", mode)
    assert r.next_slide() is None
    assert rule_ids(repeat(r, answers(handing_off=1.0, covered={"end.ask": 1.0}), 3)) == ["stay"] * 3
    assert r.finished("end") is True
    decisions = repeat(r, answers(started={"price": 0.9}), 3, end=T0 + 10)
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
@pytest.mark.parametrize("at, rule", [(50.0, "cooldown"), (below(54.0), "cooldown"), (54.0, "stay"), (above(54.0), "stay")])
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
    assert rule_ids([r.tick(answers(started={"types": 0.9}), t) for t in (55.5, 56.0)]) == ["min_on_screen", "next_started"]


def test_with_every_timer_at_zero_a_rule_can_fire_at_once_and_again_at_once() -> None:
    r = new("intro", now=T0, timers={"manual_hold_s": 0.0, "cooldown_s": 0.0, "min_on_screen_s": 0.0})
    r.key("price", T0)
    assert outcome(r.tick(answers(covered=PRICE_COVERED, started={"types": 0.5}), T0)) == ("advance", "finished", "types")
    assert outcome(r.tick(answers(handing_off=0.7, started={"limits": 0.7}), T0)) == ("advance", "handoff", "limits")


@pytest.mark.parametrize(
    "state, at, left",
    [("manual_hold", T0, 7.0), ("manual_hold", T0 + 6.75, 0.25), ("cooldown", T0, 1.0), ("min_on_screen", T0 + 1.5, 1.5)],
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
    r = new("price")
    started = {} if next_started is None else {"types": next_started}
    d = r.tick(answers(handing_off=handing_off, started=started), T0)
    assert outcome(d) == (("advance", "handoff", "types") if fires else ("stay", "stay", None))
    assert r.on_screen == ("types" if fires else "price")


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
def test_still_on_topic_stays_at_or_above_its_threshold(mode: str, threshold: float, value: float | None, rule: str) -> None:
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


@pytest.mark.parametrize("point_id", ["nope", "", "price", "price.", "PRICE.PER_MILLION", "price.per_million ", "ü.日本", "x" * 5000])
def test_unknown_talking_point_ids_are_ignored(point_id: str) -> None:
    r = new("price")
    d = r.tick(answers(covered={point_id: 1.0}, started={"types": 0.6}), T0)
    assert r.covered == set()
    assert d.rule == "stay" and r.finished("price") is False


@pytest.mark.parametrize("slide_id", ["intro", "limits", "nope", "", COMPOSED])
def test_a_slide_without_a_must_say_point_and_an_unknown_slide_are_never_finished(slide_id: str) -> None:
    r = new("price")
    r.tick(answers(covered={"price.per_million": 1.0, "price.output_free": 1.0, "types.three": 1.0, "end.ask": 1.0}), T0)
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
def test_other_started_counts_ticks_in_a_row_at_or_above_its_bar(ticks: list[float | None], expected: list[str]) -> None:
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
        ("talk", {"intro": 0.9, "limits": 0.9, "end": 0.9}, "intro"),
        ("qa", {"types": 0.9, "limits": 0.9}, "types"),
        ("qa", {"end": 1.0, "types": 0.9, "intro": 1.0}, "intro"),
    ],
)
def test_a_tie_goes_to_the_earlier_slide_when_no_lead_is_asked_for(mode: str, started: dict[str, float], target: str) -> None:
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


@pytest.mark.parametrize("on, mode, target", [("limits", "talk", "price"), ("limits", "qa", "intro"), ("end", "talk", "types")])
def test_a_jump_can_go_backwards(on: str, mode: str, target: str) -> None:
    r = new(on, mode)
    assert outcome(repeat(r, answers(started={target: 0.9}), 3)[-1]) == ("jump", "other_started", target)
    assert r.on_screen == target


def test_in_talk_mode_the_next_slide_is_reached_by_advance_and_never_by_jump() -> None:
    r = new("price", thresholds={"next_ticks": 5})
    decisions = repeat(r, answers(started={"types": 1.0}), 5)
    assert rule_ids(decisions) == ["stay"] * 4 + ["next_started"], "other_ticks is 3, but the next slide is no jump candidate."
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
    "still_on_topic just below its threshold": lambda r: r.tick(answers(still=below(0.7), started={"limits": 0.9, "types": 0.9}), T0),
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


# END OF PART ONE
