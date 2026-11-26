"""Tests for the rules replay: recorded answers run through the rules again, with the same and with other settings.

The recordings here are written by hand, line by line, in the format the recorder writes and
with answers in the TypeSafe wire format. The decisions in them are the ones the rules take
with the default settings, so a replay with those settings has to reproduce every one.
"""

from __future__ import annotations

import copy
import json
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, Mapping

import pytest

from director.config import Settings, settings_to_dict
from director.recorder import Recorder, read_recording
from director.replay import ReplayError, ReplayResult, Shown, format_report, replay_rules
from director.rules import RULE_IDS, Rules
from director.types import Deck, JevError, JevResult, Slide, TalkingPoint, TickAnswers
from tests.helpers import SLIDE_IDS, make_deck, make_settings

pytest.importorskip("director.questions", reason="the replay reads recorded answers with director.questions")

Line = dict[str, Any]

ASK_AGAIN = "the questions have to be asked again"
"""What a report must say when a replay diverges: a full what-if is not what this replay does."""


# ------------------------------------------------------------- building a recording


def noul(p: float) -> dict[str, Any]:
    """A yes/no answer in the wire format."""
    return {"type": "noul", "noul": p}


def score(level: float) -> dict[str, Any]:
    """A Score answer in the wire format. `level` runs from 0 to 4."""
    return {"type": "score", "score": level, "confidence": 0.9, "probabilities": {str(i): 0.2 for i in range(5)}}


def choice(name: str, p: float, other: str) -> dict[str, Any]:
    """A Choice answer in the wire format."""
    return {"type": "choice", "choice": name, "confidence": p, "probabilities": {name: p, other: round(1 - p, 6)}}


def meta(settings: Settings | None = None, *, first: str | None = "intro", simulated: bool = False) -> Line:
    line: Line = {
        "kind": "meta",
        "t": 0.0,
        "version": 1,
        "started": "2026-11-25T10:00:00",
        "jev": "simulated" if simulated else "live",
        "model": "jev-latest",
        "settings": settings_to_dict(settings if settings is not None else make_settings()),
        "slides": list(SLIDE_IDS),
    }
    if first is not None:
        line["first"] = first
    return line


def tick(
    n: int,
    t: float,
    on_screen: str,
    answers: Mapping[str, Any],
    action: str,
    rule: str,
    target: str | None = None,
    *,
    mode: str = "talk",
    error: str = "",
    offer: Mapping[str, Any] | None = None,
) -> Line:
    """A tick line with the decision that was recorded for it."""
    return {
        "kind": "tick",
        "n": n,
        "t": t,
        "mode": mode,
        "on_screen": on_screen,
        "state": {"just_said": "words", "on_this_slide": "words"},
        "question_keys": list(answers),
        "answers": dict(answers),
        "decision": {
            "action": action,
            "rule": rule,
            "reason": "A recorded reason.",
            "target": target,
            "evidence": {},
            "offer": None if offer is None else dict(offer),
        },
        "tray": [],
        "latency_ms": 80.0,
        "input_tokens": 1000,
        "simulated": False,
        "error": error,
    }


def show(t: float, slide: str, cause: str, rule: str = "") -> Line:
    return {"kind": "show", "t": t, "slide": slide, "cause": cause, "rule": rule, "reason": ""}


def key(t: float, slide: str, action: str = "next") -> Line:
    return {"kind": "key", "t": t, "action": action, "slide": slide}


def mode(t: float, value: str) -> Line:
    return {"kind": "mode", "t": t, "mode": value}


def pause(t: float, paused: bool) -> Line:
    return {"kind": "pause", "t": t, "paused": paused}


def composed(t: float, event: str, offer: Mapping[str, Any] | None = None) -> Line:
    return {"kind": "composed", "t": t, "event": event, "offer": None if offer is None else dict(offer)}


def talk() -> list[Line]:
    """A short talk: two automatic slide changes, a failed request and a few ticks that stay."""
    leaving = {"started__price": noul(0.8), "still_on_topic": noul(0.1)}
    return [
        meta(),
        {"kind": "transcript", "t": 0.5, "text": "so let us talk about price", "final": True, "utterance": 1},
        tick(1, 1.0, "intro", {"started__price": noul(0.9), "still_on_topic": noul(0.2)}, "stay", "min_on_screen"),
        tick(2, 7.0, "intro", leaving, "advance", "next_started", "price"),
        show(7.0, "price", "rule", "next_started"),
        tick(3, 8.0, "price", {"started__types": noul(0.9)}, "stay", "cooldown"),
        tick(4, 12.0, "price", {"started__types": noul(0.75), "handing_off": noul(0.8)}, "advance", "handoff", "types"),
        show(12.0, "types", "rule", "handoff"),
        tick(5, 20.0, "types", {"still_on_topic": noul(0.9)}, "stay", "still_on_topic"),
        tick(6, 21.0, "types", {}, "stay", "no_answer", error="timeout: Jev did not answer in time."),
        tick(7, 22.0, "types", {"started__limits": noul(0.4), "still_on_topic": noul(0.3)}, "stay", "stay"),
    ]


TALK_SHOWN = (Shown(7.0, "price", "rule", "next_started"), Shown(12.0, "types", "rule", "handoff"))


def replay(lines: list[Line], **sections: Mapping[str, Any]) -> ReplayResult:
    return replay_rules(lines, make_deck(), make_settings(**sections))


def without(lines: list[Line], kind: str) -> list[Line]:
    return [line for line in lines if line["kind"] != kind]


def watch_rules(monkeypatch: pytest.MonkeyPatch) -> tuple[list[float], list[float]]:
    """Note the time of every call to `Rules.tick` and to `Rules.no_answer`, and let the calls through."""
    ticked: list[float] = []
    failed: list[float] = []
    real_tick, real_no_answer = Rules.tick, Rules.no_answer

    def tick_spy(self: Rules, answers: TickAnswers, now: float, *, settled: bool = False) -> Any:
        ticked.append(now)
        return real_tick(self, answers, now, settled=settled)

    def no_answer_spy(self: Rules, now: float) -> Any:
        failed.append(now)
        return real_no_answer(self, now)

    monkeypatch.setattr(Rules, "tick", tick_spy)
    monkeypatch.setattr(Rules, "no_answer", no_answer_spy)
    return ticked, failed


# ------------------------------------------------------------------ same settings


def test_the_same_settings_reproduce_the_recording() -> None:
    result = replay(talk())
    assert result.ticks == 7
    assert result.decisions_changed == 0
    assert result.diverged_at is None
    assert result.divergence == ""
    assert result.recorded == TALK_SHOWN
    assert result.replayed == TALK_SHOWN
    assert result.recorded_rules == result.replayed_rules
    assert result.recorded_rules == {
        "cooldown": 1,
        "handoff": 1,
        "min_on_screen": 1,
        "still_on_topic": 1,
        "next_started": 1,
        "stay": 1,
        "no_answer": 1,
    }
    assert sum(result.replayed_rules.values()) == result.ticks
    assert result.settings_changed == {}
    assert result.simulated is False


def test_rule_counts_come_in_the_order_the_rules_are_tried() -> None:
    result = replay(talk())
    order = [RULE_IDS.index(rule) for rule in result.recorded_rules]
    assert order == sorted(order)
    assert list(result.recorded_rules) == list(result.replayed_rules)


def test_a_replay_gives_the_same_result_every_time_and_leaves_the_lines_alone() -> None:
    lines = talk()
    before = copy.deepcopy(lines)
    first = replay(lines, thresholds={"next_started": 0.85})
    second = replay(lines, thresholds={"next_started": 0.85})
    assert first == second
    assert lines == before
    assert replay_rules(tuple(lines), make_deck(), make_settings()) == replay(lines)


def test_a_recording_written_by_the_recorder_replays_from_its_file(tmp_path: Path) -> None:
    path = tmp_path / "rehearsal.jsonl"
    path.write_text("".join(json.dumps(line) + "\n" for line in talk()), encoding="utf-8")
    result = replay_rules(read_recording(path), make_deck(), make_settings())
    assert (result.ticks, result.decisions_changed, result.diverged_at) == (7, 0, None)
    assert result.replayed == TALK_SHOWN


def test_the_result_cannot_be_changed() -> None:
    result = replay(talk())
    with pytest.raises(FrozenInstanceError):
        result.ticks = 99  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        result.replayed[0].slide = "end"  # type: ignore[misc]
    assert isinstance(result.recorded, tuple) and isinstance(result.replayed, tuple)


# ----------------------------------------------------------------- other settings


def test_a_higher_threshold_moves_the_first_decision_and_the_replay_says_so() -> None:
    result = replay(talk(), thresholds={"next_started": 0.85})
    assert result.diverged_at == 7.0
    assert result.divergence == (
        'At 7.0 s the recording advanced to "price" (rule "next_started"), '
        'but the replay stayed on "intro" (rule "stay").'
    )
    assert result.ticks == 2, "the tick at which the replay stopped counts, and nothing after it is replayed"
    assert result.decisions_changed == 1
    assert result.replayed == ()
    assert result.recorded == TALK_SHOWN, "the recorded changes cover the whole recording"
    assert result.recorded_rules == {"min_on_screen": 1, "next_started": 1}
    assert result.replayed_rules == {"min_on_screen": 1, "stay": 1}
    assert result.settings_changed == {"thresholds.next_started": (0.7, 0.85)}


def test_the_threshold_boundary_is_exact() -> None:
    # The recorded answer on the deciding tick is 0.8. At or above the bar counts.
    at_the_bar = replay(talk(), thresholds={"next_started": 0.8})
    assert at_the_bar.diverged_at is None
    assert at_the_bar.decisions_changed == 0
    assert at_the_bar.replayed == TALK_SHOWN
    just_above = replay(talk(), thresholds={"next_started": 0.8000001})
    assert just_above.diverged_at == 7.0
    assert just_above.decisions_changed == 1


def test_settings_that_move_sooner_stop_at_the_earlier_tick() -> None:
    result = replay(talk(), thresholds={"next_ticks": 1}, timers={"min_on_screen_s": 0.5})
    assert result.diverged_at == 1.0
    assert result.divergence == (
        'At 1.0 s the recording stayed on "intro" (rule "min_on_screen"), '
        'but the replay advanced to "price" (rule "next_started").'
    )
    assert result.ticks == 1
    assert result.decisions_changed == 1
    assert result.replayed == (Shown(1.0, "price", "rule", "next_started"),)
    assert result.settings_changed == {"thresholds.next_ticks": (2, 1), "timers.min_on_screen_s": (6.0, 0.5)}


def test_a_decision_that_changes_without_changing_the_slide_does_not_stop_the_replay() -> None:
    result = replay(talk(), thresholds={"still_on_topic": 0.95})
    assert result.diverged_at is None
    assert result.divergence == ""
    assert result.ticks == 7
    assert result.decisions_changed == 1
    assert result.replayed == TALK_SHOWN
    assert result.recorded_rules["still_on_topic"] == 1
    assert "still_on_topic" not in result.replayed_rules
    assert result.replayed_rules["stay"] == 2


def test_another_rule_that_shows_the_same_slide_is_a_changed_decision_not_a_divergence() -> None:
    leaving = {"started__price": noul(0.8), "handing_off": noul(0.65)}
    lines = [
        meta(),
        tick(1, 5.0, "intro", {"started__price": noul(0.9)}, "stay", "min_on_screen"),
        tick(2, 7.0, "intro", leaving, "advance", "next_started", "price"),
        show(7.0, "price", "rule", "next_started"),
    ]
    assert replay(lines).decisions_changed == 0
    result = replay(lines, thresholds={"handoff": 0.65})
    assert result.diverged_at is None
    assert result.decisions_changed == 1
    assert result.recorded == (Shown(7.0, "price", "rule", "next_started"),)
    assert result.replayed == (Shown(7.0, "price", "rule", "handoff"),)


def test_a_jump_that_comes_sooner_is_reported_as_a_jump() -> None:
    far = {"started__limits": noul(0.95)}
    lines = [
        meta(first="price"),
        tick(1, 7.0, "price", far, "stay", "stay"),
        tick(2, 8.0, "price", far, "stay", "stay"),
        tick(3, 9.0, "price", far, "jump", "other_started", "limits"),
        show(9.0, "limits", "rule", "other_started"),
    ]
    same = replay(lines)
    assert (same.decisions_changed, same.diverged_at) == (0, None)
    assert same.replayed == (Shown(9.0, "limits", "rule", "other_started"),)
    sooner = replay(lines, thresholds={"other_ticks": 2})
    assert sooner.diverged_at == 8.0
    assert sooner.divergence == (
        'At 8.0 s the recording stayed on "price" (rule "stay"), '
        'but the replay jumped to "limits" (rule "other_started").'
    )
    assert sooner.replayed == (Shown(8.0, "limits", "rule", "other_started"),)


def test_a_time_past_one_minute_is_also_given_in_minutes() -> None:
    lines = [
        meta(),
        tick(1, 74.0, "intro", {"started__price": noul(0.9)}, "stay", "stay"),
        tick(2, 75.5, "intro", {"started__price": noul(0.9)}, "advance", "next_started", "price"),
        show(75.5, "price", "rule", "next_started"),
    ]
    assert replay(lines).diverged_at is None
    result = replay(lines, thresholds={"next_ticks": 3})
    assert result.diverged_at == 75.5
    assert result.divergence.startswith("At 75.5 s (1:15) the recording advanced")


# ---------------------------------------------------------------- what the presenter did


def key_recording() -> list[Line]:
    far = {"started__limits": noul(0.9)}
    return [
        meta(),
        key(3.0, "types"),
        show(3.0, "types", "key"),
        tick(1, 5.0, "types", far, "stay", "manual_hold"),
        tick(2, 12.999, "types", far, "stay", "manual_hold"),
        # The hold ends exactly ten seconds after the key press: at 13.0 it is over.
        tick(3, 13.0, "types", far, "advance", "next_started", "limits"),
        show(13.0, "limits", "rule", "next_started"),
    ]


def test_a_key_press_is_applied_at_its_time() -> None:
    result = replay(key_recording())
    assert (result.ticks, result.decisions_changed, result.diverged_at) == (3, 0, None)
    assert result.replayed == (Shown(3.0, "types", "key", ""), Shown(13.0, "limits", "rule", "next_started"))
    assert result.recorded == result.replayed
    assert result.replayed_rules == {"manual_hold": 2, "next_started": 1}


def test_a_shorter_hold_after_a_key_changes_the_first_decision() -> None:
    result = replay(key_recording(), timers={"manual_hold_s": 2.0})
    # The hold is over at 5.0, but the slide has been up for only two seconds.
    assert result.diverged_at is None or result.diverged_at > 5.0
    assert result.replayed[0] == Shown(3.0, "types", "key", "")
    assert result.decisions_changed >= 1
    assert result.replayed_rules.get("manual_hold", 0) == 0


def test_a_recording_without_its_key_line_cannot_be_explained() -> None:
    lines = without(key_recording(), "key")
    result = replay(lines)
    assert result.diverged_at == 3.0
    assert result.divergence == (
        'At 3.0 s the recording had "types" on screen and the replay had "intro", '
        "and no line in the recording explains the difference."
    )
    assert result.ticks == 0
    assert result.replayed == ()


def test_answers_about_a_slide_the_replay_does_not_show_are_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    seen, _failed = watch_rules(monkeypatch)
    # No key line and no show line: the first sign of trouble is a tick that was asked about another slide.
    lines = [line for line in key_recording() if line["kind"] not in ("key", "show")]
    result = replay(lines)
    assert result.diverged_at == 5.0
    assert '"types"' in result.divergence and '"intro"' in result.divergence
    assert seen == [], "answers about another slide must not reach the rules"
    assert result.ticks == 0


def test_lines_are_applied_in_file_order_not_sorted_by_time() -> None:
    lines = key_recording()
    moved = [lines[0], lines[3], lines[1], lines[2], *lines[4:]]  # the first tick now comes before the key press
    result = replay(moved)
    assert result.diverged_at == 5.0, "the tick was asked about a slide the key press had not shown yet"
    assert result.replayed == ()


def test_a_key_that_stays_on_the_same_slide_still_holds() -> None:
    near = {"started__price": noul(0.9)}
    lines = [
        meta(),
        key(1.0, "intro", "prev"),
        tick(1, 7.0, "intro", near, "stay", "manual_hold"),
        tick(2, 8.0, "intro", near, "stay", "manual_hold"),
        tick(3, 11.0, "intro", near, "advance", "next_started", "price"),
        show(11.0, "price", "rule", "next_started"),
    ]
    result = replay(lines)
    assert (result.decisions_changed, result.diverged_at) == (0, None)
    assert result.replayed == (Shown(11.0, "price", "rule", "next_started"),), "no slide change for the key itself"
    # Without the key line there is no hold, and the slide changes at 8.0.
    lost = replay(without(lines, "key"))
    assert lost.diverged_at == 8.0
    assert lost.decisions_changed == 2


def mode_recording() -> list[Line]:
    near = {"started__price": noul(0.9)}
    return [
        meta(),
        mode(1.0, "qa"),
        # In Q&A mode there is no "next slide", so two ticks in a row are not enough to move.
        tick(1, 7.0, "intro", near, "stay", "stay", mode="qa"),
        tick(2, 8.0, "intro", near, "stay", "stay", mode="qa"),
        mode(9.0, "talk"),
        # Changing the mode starts the counting again.
        tick(3, 10.0, "intro", near, "stay", "stay"),
        tick(4, 11.0, "intro", near, "advance", "next_started", "price"),
        show(11.0, "price", "rule", "next_started"),
    ]


def test_mode_lines_are_applied_in_order() -> None:
    result = replay(mode_recording())
    assert (result.ticks, result.decisions_changed, result.diverged_at) == (4, 0, None)
    assert result.replayed == (Shown(11.0, "price", "rule", "next_started"),)


def test_without_the_mode_lines_the_same_answers_move_the_slide_sooner() -> None:
    result = replay(without(mode_recording(), "mode"))
    assert result.diverged_at == 8.0
    assert '(rule "next_started")' in result.divergence
    assert result.ticks == 2


def test_a_mode_line_in_the_wrong_place_changes_the_outcome() -> None:
    lines = mode_recording()
    late = [lines[0], lines[2], lines[3], lines[1], *lines[4:]]  # Q&A mode chosen after the first two ticks
    assert replay(late).diverged_at == 8.0


def pause_recording() -> list[Line]:
    near = {"started__price": noul(0.9)}
    return [
        meta(),
        tick(1, 7.0, "intro", near, "stay", "stay"),
        pause(7.5, True),
        tick(2, 8.0, "intro", near, "stay", "paused"),
        pause(8.5, False),
        # Resuming starts the counting again, so this is the first tick in a row, not the third.
        tick(3, 9.0, "intro", near, "stay", "stay"),
        tick(4, 10.0, "intro", near, "advance", "next_started", "price"),
        show(10.0, "price", "rule", "next_started"),
    ]


def test_pause_lines_are_applied_in_order() -> None:
    result = replay(pause_recording())
    assert (result.ticks, result.decisions_changed, result.diverged_at) == (4, 0, None)
    assert result.replayed_rules == {"paused": 1, "next_started": 1, "stay": 2}
    assert result.replayed == (Shown(10.0, "price", "rule", "next_started"),)


def test_without_the_pause_lines_the_slide_changes_while_it_was_paused() -> None:
    result = replay(without(pause_recording(), "pause"))
    assert result.diverged_at == 8.0
    assert result.divergence == (
        'At 8.0 s the recording stayed on "intro" (rule "paused"), '
        'but the replay advanced to "price" (rule "next_started").'
    )


def test_a_pause_that_is_never_lifted_keeps_every_later_tick_paused() -> None:
    lines = [line for line in pause_recording() if line != pause(8.5, False)]
    result = replay(lines)
    assert result.diverged_at == 10.0
    assert result.replayed_rules == {"paused": 3, "stay": 1}
    assert result.decisions_changed == 2


OFFER = {"blocks": ["b-price", "b-speed"], "layout": "numbers", "headline": "", "made_at": 72.0}

ASKED_ABOUT_BLOCKS = {"about__b-price": noul(0.9), "about__b-speed": noul(0.8), "about__b-maths": noul(0.1)}


def composed_recording() -> list[Line]:
    asked = ASKED_ABOUT_BLOCKS
    first_offer = {**OFFER, "made_at": 9.0}
    return [
        meta(),
        mode(1.0, "qa"),
        tick(1, 7.0, "intro", asked, "stay", "stay", mode="qa"),
        tick(2, 8.0, "intro", asked, "stay", "stay", mode="qa"),
        tick(3, 9.0, "intro", asked, "offer_composed", "compose", mode="qa", offer=first_offer),
        composed(9.0, "offered", first_offer),
        # The same slide is not offered twice while it waits in the tray.
        tick(4, 10.0, "intro", asked, "stay", "stay", mode="qa"),
        composed(11.0, "dismissed", first_offer),
        # The presenter said no, so the same answers do not bring the slide back for a minute.
        tick(5, 12.0, "intro", asked, "stay", "stay", mode="qa"),
        # Exactly 60 seconds after the dismissal it still stays away. One second later it is offered again.
        tick(6, 71.0, "intro", asked, "stay", "stay", mode="qa"),
        tick(7, 72.0, "intro", asked, "offer_composed", "compose", mode="qa", offer=OFFER),
        composed(72.0, "offered", OFFER),
        composed(73.0, "accepted", OFFER),
        show(73.0, "composed", "composed"),
        tick(8, 74.0, "composed", asked, "stay", "manual_hold", mode="qa"),
        # Leaving Q&A mode while a composed slide is up goes back to the last deck slide.
        mode(90.0, "talk"),
        show(90.0, "intro", "sync"),
    ]


def test_composed_lines_are_applied_in_order() -> None:
    result = replay(composed_recording())
    assert (result.ticks, result.decisions_changed, result.diverged_at) == (8, 0, None)
    assert result.replayed == (Shown(73.0, "composed", "composed", ""), Shown(90.0, "intro", "sync", ""))
    assert result.recorded == result.replayed
    assert result.replayed_rules == {"manual_hold": 1, "compose": 2, "stay": 5}


def test_without_the_dismissal_the_slide_runs_out_and_then_stays_out_of_the_tray() -> None:
    lines = [line for line in composed_recording() if line.get("event") != "dismissed"]
    result = replay(lines)
    # Nobody said no, so the slide waits out its 45 seconds. The tick at 71 s finds it too old, and a slide
    # that ran out counts as dismissed from that moment, so the tick at 72 s does not offer it either.
    assert result.decisions_changed == 1
    assert result.diverged_at == 73.0
    assert result.divergence == (
        "At 73.0 s (1:13) the recording showed a composed slide that the presenter accepted, but in the replay that "
        "slide or one much like it had run out in the tray (compose.offer_ttl_s had passed), and a slide that ran "
        'out stays out of the tray like a dismissed one (compose.dismiss_quiet_s had not passed), so the replay stayed on "intro".'
    )
    assert result.replayed == ()


def ran_out_recording(expired_at: float | None) -> list[Line]:
    """A slide nobody accepted. The director dropped it between two ticks, half a second after its 45 seconds."""
    asked = ASKED_ABOUT_BLOCKS
    first_offer, second_offer = {**OFFER, "made_at": 9.0}, {**OFFER, "made_at": 114.75}
    lines = [
        meta(),
        mode(1.0, "qa"),
        tick(1, 7.0, "intro", asked, "stay", "stay", mode="qa"),
        tick(2, 8.0, "intro", asked, "stay", "stay", mode="qa"),
        tick(3, 9.0, "intro", asked, "offer_composed", "compose", mode="qa", offer=first_offer),
        composed(9.0, "offered", first_offer),
        composed(54.5, "expired", first_offer),
        # Exactly 60 seconds after the slide ran out it still stays away. A quarter of a second later it is offered again.
        tick(4, 114.5, "intro", asked, "stay", "stay", mode="qa"),
        tick(5, 114.75, "intro", asked, "offer_composed", "compose", mode="qa", offer=second_offer),
        composed(114.75, "offered", second_offer),
        composed(115.5, "accepted", second_offer),
        show(115.5, "composed", "composed"),
    ]
    if expired_at is None:
        return [line for line in lines if line.get("event") != "expired"]
    next(line for line in lines if line.get("event") == "expired")["t"] = expired_at
    return lines


def test_a_slide_that_ran_out_between_two_ticks_is_quiet_from_the_recorded_moment() -> None:
    """The director drops a slide that is too old without waiting for a tick, and the quiet time runs from then."""
    result = replay(ran_out_recording(54.5))
    assert (result.ticks, result.decisions_changed, result.diverged_at) == (5, 0, None)
    assert result.replayed == result.recorded == (Shown(115.5, "composed", "composed", ""),)


def test_without_its_expired_note_the_same_recording_is_quiet_from_the_next_tick_instead() -> None:
    """The control for the test above: the note is what carries the moment the slide ran out."""
    result = replay(ran_out_recording(None))
    # The tick at 114.5 s is the first to find the slide too old, so the quiet time starts there
    # and the tick at 114.75 s offers nothing.
    assert result.decisions_changed == 1
    assert result.diverged_at == 115.5 and "had run out in the tray" in result.divergence


def test_an_expired_note_drops_nothing_while_the_replayed_setting_keeps_the_slide() -> None:
    """With a longer `offer_ttl_s` the slide is still waiting at the recorded moment, so it stays and can be accepted."""
    lines = ran_out_recording(54.5)[:7] + [composed(60.0, "accepted", {**OFFER, "made_at": 9.0}), show(60.0, "composed", "composed")]
    as_recorded = replay(lines)
    assert as_recorded.diverged_at == 60.0 and "had run out in the tray" in as_recorded.divergence
    longer = replay(lines, compose={"offer_ttl_s": 90.0})
    assert longer.diverged_at is None
    assert longer.replayed == (Shown(60.0, "composed", "composed", ""),)


def test_an_expired_note_without_a_time_cannot_be_replayed() -> None:
    lines = ran_out_recording(54.5)
    del next(line for line in lines if line.get("event") == "expired")["t"]
    with pytest.raises(ReplayError, match="Line 7"):
        replay(lines)


def test_the_quiet_time_after_a_dismissal_is_a_setting_the_replay_can_try() -> None:
    longer = replay(composed_recording(), compose={"dismiss_quiet_s": 90.0})
    assert longer.diverged_at == 73.0
    assert longer.divergence == (
        "At 73.0 s (1:13) the recording showed a composed slide that the presenter accepted, but in the replay that "
        "slide was held out of the tray, because the presenter had dismissed it or one much like it "
        '(compose.dismiss_quiet_s had not passed), so the replay stayed on "intro".'
    )
    assert longer.decisions_changed == 1 and longer.replayed == ()

    none = replay(composed_recording(), compose={"dismiss_quiet_s": 0.0})
    # With no quiet time the slide is back on the first tick after the dismissal, as it was before
    # the setting existed. It is then 59 seconds old at 71 s and runs out there. A quiet time of
    # zero still holds on that same tick, so the slide is offered again at 72 s, as in the recording.
    assert none.decisions_changed == 1
    assert none.replayed_rules == {"manual_hold": 1, "compose": 3, "stay": 4}
    assert none.diverged_at is None


def old_composed_recording() -> list[Line]:
    """A recording from before the quiet time existed: the dismissed slide was offered again on the next tick."""
    asked = ASKED_ABOUT_BLOCKS
    first_offer, second_offer = {**OFFER, "made_at": 9.0}, {**OFFER, "made_at": 12.0}
    return [
        meta(),
        mode(1.0, "qa"),
        tick(1, 7.0, "intro", asked, "stay", "stay", mode="qa"),
        tick(2, 8.0, "intro", asked, "stay", "stay", mode="qa"),
        tick(3, 9.0, "intro", asked, "offer_composed", "compose", mode="qa", offer=first_offer),
        composed(9.0, "offered", first_offer),
        tick(4, 10.0, "intro", asked, "stay", "stay", mode="qa"),
        composed(11.0, "dismissed", first_offer),
        tick(5, 12.0, "intro", asked, "offer_composed", "compose", mode="qa", offer=second_offer),
        composed(12.0, "offered", second_offer),
        composed(13.0, "accepted", second_offer),
        show(13.0, "composed", "composed"),
    ]


def test_an_old_recording_shows_what_the_quiet_time_changes() -> None:
    result = replay(old_composed_recording())
    assert result.diverged_at == 13.0
    assert "compose.dismiss_quiet_s had not passed" in result.divergence
    assert result.decisions_changed == 1 and result.ticks == 5

    as_it_was = replay(old_composed_recording(), compose={"dismiss_quiet_s": 0.0})
    assert (as_it_was.ticks, as_it_was.decisions_changed, as_it_was.diverged_at) == (5, 0, None)
    assert as_it_was.replayed == as_it_was.recorded == (Shown(13.0, "composed", "composed", ""),)


def test_a_dismissal_without_a_time_cannot_be_replayed() -> None:
    lines = composed_recording()
    dismissed = next(line for line in lines if line.get("event") == "dismissed")
    del dismissed["t"]
    with pytest.raises(ReplayError, match="no usable time"):
        replay(lines)


def test_offered_and_expired_notes_change_nothing() -> None:
    lines = composed_recording()
    quiet = [line for line in lines if line.get("event") != "offered"]
    noisy = lines[:6] + [composed(9.5, "expired", OFFER), composed(9.6, "offered", OFFER)] + lines[6:]
    assert replay(quiet) == replay(lines)
    assert replay(noisy) == replay(lines)


def test_accepting_a_slide_the_replay_never_offered_is_a_divergence() -> None:
    result = replay(composed_recording(), thresholds={"block_about": 0.95})
    assert result.diverged_at == 73.0
    assert result.divergence == (
        "At 73.0 s (1:13) the recording showed a composed slide that the presenter accepted, but in the replay no "
        'composed slide was waiting in the tray (rule "compose" had not offered one), so the replay stayed on "intro".'
    )
    assert result.ticks == 7
    assert result.decisions_changed == 2
    assert result.replayed == ()
    assert "compose" not in result.replayed_rules


def test_accepting_a_slide_that_has_left_the_tray_is_a_divergence() -> None:
    result = replay(composed_recording(), compose={"offer_ttl_s": 0.5})
    assert result.diverged_at == 73.0
    assert "compose.offer_ttl_s" in result.divergence
    assert 'stayed on "intro"' in result.divergence
    assert result.replayed == ()


def test_accepting_a_slide_that_was_built_differently_is_a_divergence() -> None:
    lines = composed_recording()
    accepted = next(line for line in lines if line.get("event") == "accepted")
    accepted["offer"] = {**OFFER, "layout": "rows", "headline": "h-numbers"}
    result = replay(lines)
    assert result.diverged_at == 73.0
    assert result.divergence == (
        "At 73.0 s (1:13) the presenter accepted a composed slide: the recording showed b-price and b-speed in the "
        'layout "rows" with the headline "h-numbers", but the replay showed b-price and b-speed in the layout '
        '"numbers" with no prepared headline (rule "compose" built it differently).'
    )
    assert result.replayed == (Shown(73.0, "composed", "composed", ""),)


def test_choice_answers_in_the_wire_format_pick_the_layout_and_the_headline() -> None:
    asked = {
        "about__b-price": noul(0.9),
        "about__b-speed": noul(0.8),
        "layout": choice("rows", 0.9, "numbers"),
        "layout_fits": noul(0.95),
        "headline": choice("h-numbers", 0.85, "h-careful"),
        "headline_fits": noul(0.9),
    }
    picked = {"blocks": ["b-price", "b-speed"], "layout": "rows", "headline": "h-numbers", "made_at": 9.0}
    lines = [
        meta(),
        mode(1.0, "qa"),
        tick(1, 7.0, "intro", asked, "stay", "stay", mode="qa"),
        tick(2, 8.0, "intro", asked, "stay", "stay", mode="qa"),
        tick(3, 9.0, "intro", asked, "offer_composed", "compose", mode="qa", offer=picked),
        composed(10.0, "accepted", picked),
        show(10.0, "composed", "composed"),
    ]
    result = replay(lines)
    assert (result.ticks, result.decisions_changed, result.diverged_at) == (3, 0, None)
    # A Choice is read only when it is sure enough. With a higher bar the replay builds the plain slide instead.
    unsure = replay(lines, thresholds={"fits": 0.99})
    assert unsure.diverged_at == 10.0
    assert 'the layout "rows" with the headline "h-numbers"' in unsure.divergence
    assert 'the layout "numbers" with no prepared headline' in unsure.divergence


# -------------------------------------------------------------- ticks without evidence


def error_recording(answers_on_the_error_tick: Mapping[str, Any]) -> list[Line]:
    near = {"started__price": noul(0.9)}
    return [
        meta(),
        tick(1, 7.0, "intro", near, "stay", "stay"),
        tick(2, 8.0, "intro", answers_on_the_error_tick, "stay", "no_answer", error="timeout: Jev did not answer."),
        # A failed request breaks "in a row": this is the first tick again.
        tick(3, 9.0, "intro", near, "stay", "stay"),
        tick(4, 10.0, "intro", near, "advance", "next_started", "price"),
        show(10.0, "price", "rule", "next_started"),
    ]


@pytest.mark.parametrize(
    "left_over", [{}, {"started__price": noul(0.95)}], ids=["no-answers", "answers-left-in-the-line"]
)
def test_an_error_tick_is_a_tick_without_an_answer(left_over: Mapping[str, Any]) -> None:
    result = replay(error_recording(left_over))
    assert (result.ticks, result.decisions_changed, result.diverged_at) == (4, 0, None)
    assert result.replayed_rules == {"next_started": 1, "stay": 2, "no_answer": 1}
    assert result.replayed == (Shown(10.0, "price", "rule", "next_started"),)


def test_an_error_tick_never_reaches_the_rules_as_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    ticked, failed = watch_rules(monkeypatch)
    replay(error_recording({"started__price": noul(0.95)}))
    assert ticked == [7.0, 9.0, 10.0]
    assert failed == [8.0]


def test_a_tick_recorded_as_no_answer_counts_as_one_even_without_an_error_text() -> None:
    lines = error_recording({})
    lines[2]["error"] = ""
    result = replay(lines)
    assert (result.decisions_changed, result.diverged_at) == (0, None)
    assert result.replayed_rules["no_answer"] == 1


def stale_recording() -> list[Line]:
    both_covered = {"covered__price.per_million": score(4), "covered__price.output_free": score(4)}
    return [
        meta(first="price"),
        tick(1, 7.0, "price", {"covered__price.per_million": score(0.4), "started__types": noul(0.6)}, "stay", "stay"),
        # The presenter paused and resumed while Jev was answering, so the director dropped the answer.
        pause(7.2, True),
        pause(7.4, False),
        tick(2, 7.5, "price", {**both_covered, "started__types": noul(0.9)}, "stay", "stale"),
        # Had the dropped answer been read, both must-say points would count as covered and this tick would advance.
        tick(3, 9.0, "price", {"started__types": noul(0.6)}, "stay", "stay"),
        tick(4, 10.0, "price", {**both_covered, "started__types": noul(0.6)}, "advance", "finished", "types"),
        show(10.0, "types", "rule", "finished"),
    ]


def torn_recording() -> list[Line]:
    """A must-say point whose score is past covered_at while "Not mentioned at all" is its most likely level."""
    torn = {"type": "score", "score": 1.6, "confidence": 0.5, "probabilities": {"0": 0.6, "1": 0.0, "2": 0.0, "3": 0.0, "4": 0.4}}
    first = {"covered__price.per_million": torn, "covered__price.output_free": score(4), "started__types": noul(0.6)}
    return [
        meta(first="price"),
        tick(1, 7.0, "price", first, "stay", "stay"),
        tick(2, 8.0, "price", {"covered__price.per_million": score(4), "started__types": noul(0.6)}, "advance", "finished", "types"),
        show(8.0, "types", "rule", "finished"),
    ]


def test_a_point_the_recording_calls_not_mentioned_is_held_back_in_the_replay_too() -> None:
    result = replay(torn_recording())
    assert (result.decisions_changed, result.diverged_at) == (0, None)
    assert result.replayed == (Shown(8.0, "types", "rule", "finished"),)


def test_without_its_probabilities_the_same_score_finishes_the_slide_one_tick_sooner() -> None:
    lines = torn_recording()
    del lines[1]["answers"]["covered__price.per_million"]["probabilities"]
    result = replay(lines)
    assert result.diverged_at == 7.0
    assert result.divergence == (
        'At 7.0 s the recording stayed on "price" (rule "stay"), '
        'but the replay advanced to "types" (rule "finished").'
    )


def test_a_stale_tick_is_passed_over_and_still_counted() -> None:
    result = replay(stale_recording())
    assert result.ticks == 4, "the stale tick is a tick"
    assert result.decisions_changed == 0
    assert result.diverged_at is None
    assert result.recorded_rules == {"finished": 1, "stay": 2, "stale": 1}
    assert result.replayed_rules == {"finished": 1, "stay": 2, "stale": 1}
    assert result.replayed == (Shown(10.0, "types", "rule", "finished"),)


def test_the_answers_of_a_stale_tick_never_reach_the_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    ticked, failed = watch_rules(monkeypatch)
    replay(stale_recording())
    assert ticked == [7.0, 9.0, 10.0]
    assert failed == [], "a stale tick is not a failed request either: Jev did answer"


def test_reading_a_stale_tick_would_have_changed_the_talk() -> None:
    # The same lines with the stale tick relabelled as an ordinary one: now its answers are evidence,
    # and the slide changes on that very tick. This is what passing over a stale tick prevents.
    lines = stale_recording()
    stale = next(line for line in lines if line["kind"] == "tick" and line["decision"]["rule"] == "stale")
    stale["decision"]["rule"] = "stay"
    result = replay(lines)
    assert result.diverged_at == 7.5
    assert result.divergence == (
        'At 7.5 s the recording stayed on "price" (rule "stay"), '
        'but the replay advanced to "types" (rule "finished").'
    )


def test_a_stale_tick_stays_stale_with_other_settings() -> None:
    stricter = {"next_started": 0.9, "other_started": 0.9}
    result = replay(stale_recording(), thresholds=stricter, timers={"cooldown_s": 0.0})
    assert result.recorded_rules["stale"] == 1
    assert result.replayed_rules["stale"] == 1
    assert result.ticks == 4


def test_a_stale_tick_asked_about_the_slide_before_a_key_press_is_not_a_divergence() -> None:
    lines = [
        meta(),
        # The request went out while "intro" was up. The key press came before the answer.
        key(6.5, "types"),
        show(6.5, "types", "key"),
        tick(1, 7.0, "intro", {"started__price": noul(0.9), "started__limits": noul(0.9)}, "stay", "stale"),
        tick(2, 8.0, "types", {"started__limits": noul(0.9)}, "stay", "manual_hold"),
        tick(3, 16.5, "types", {"started__limits": noul(0.9)}, "advance", "next_started", "limits"),
        show(16.5, "limits", "rule", "next_started"),
    ]
    result = replay(lines)
    assert result.diverged_at is None
    assert result.ticks == 3
    assert result.decisions_changed == 0
    assert result.replayed == (Shown(6.5, "types", "key", ""), Shown(16.5, "limits", "rule", "next_started"))
    assert result.replayed_rules == {"manual_hold": 1, "next_started": 1, "stale": 1}


# ------------------------------------------------------------ empty and odd recordings


def test_an_empty_recording() -> None:
    result = replay([])
    assert result == ReplayResult(
        recorded=(),
        replayed=(),
        ticks=0,
        decisions_changed=0,
        diverged_at=None,
        divergence="",
        recorded_rules={},
        replayed_rules={},
    )
    assert result.settings_changed is None
    assert "no ticks" in format_report(result)


def test_a_recording_with_only_a_meta_line() -> None:
    result = replay([meta()])
    assert (result.ticks, result.recorded, result.replayed, result.diverged_at) == (0, (), (), None)
    assert result.settings_changed == {}


def test_a_recording_without_a_meta_line_starts_on_the_first_slide() -> None:
    result = replay(talk()[1:])
    assert (result.ticks, result.decisions_changed, result.diverged_at) == (7, 0, None)
    assert result.replayed == TALK_SHOWN
    assert result.settings_changed is None, "without a meta line nobody knows which settings were recorded"
    assert "does not say which settings" in format_report(result)


def test_a_meta_line_without_a_first_slide_starts_on_the_first_slide_of_the_deck() -> None:
    lines = talk()
    lines[0] = meta(first=None)
    result = replay(lines)
    assert (result.decisions_changed, result.diverged_at) == (0, None)


def test_the_meta_line_says_where_the_session_began() -> None:
    lines = [
        meta(first="types"),
        tick(1, 7.0, "types", {"started__limits": noul(0.9)}, "stay", "stay"),
        tick(2, 8.0, "types", {"started__limits": noul(0.9)}, "advance", "next_started", "limits"),
        show(8.0, "limits", "rule", "next_started"),
    ]
    result = replay(lines)
    assert (result.ticks, result.decisions_changed, result.diverged_at) == (2, 0, None)
    # Without the meta line the replay starts on "intro", and these answers are about another slide.
    lost = replay(lines[1:])
    assert lost.diverged_at == 7.0
    assert '"types"' in lost.divergence and '"intro"' in lost.divergence


def test_transcript_lines_and_unknown_kinds_are_skipped() -> None:
    lines = talk()
    extra = [
        {"kind": "transcript", "t": 6.0, "text": "more words", "final": False, "utterance": 2, "source": "chrome"},
        {"kind": "note", "t": 6.5, "text": "a kind from a later version"},
        {"t": 6.6},
        {"kind": 7, "t": 6.7},
    ]
    assert replay(lines[:3] + extra + lines[3:]) == replay(lines)


def test_the_same_tick_twice_is_replayed_twice() -> None:
    near = {"started__price": noul(0.9)}
    once = tick(1, 7.0, "intro", near, "stay", "stay")
    result = replay([meta(), once, dict(once)])
    # The second copy is the second tick in a row, so the replay advances where the recording stayed.
    assert result.ticks == 2
    assert result.diverged_at == 7.0
    assert result.replayed == (Shown(7.0, "price", "rule", "next_started"),)


def test_a_very_long_recording() -> None:
    quiet = {"still_on_topic": noul(0.9), "started__price": noul(0.1)}
    lines = [meta()] + [tick(n, 6.0 + n * 0.5, "intro", quiet, "stay", "still_on_topic") for n in range(1, 3001)]
    result = replay(lines)
    assert result.ticks == 3000
    assert result.decisions_changed == 0
    assert result.replayed_rules == {"still_on_topic": 3000}


def test_slide_ids_and_titles_in_any_script() -> None:
    deck = Deck(
        slides=(
            Slide("début", 0, "Début 🎤", "Ouverture", "le titre de la présentation"),
            Slide("größe", 1, "Größe", "Zahlen", "wie groß das Modell ist", (TalkingPoint("größe.eins", "Klein."),)),
        )
    )
    near = {"started__größe": noul(0.9)}
    lines: list[Line] = [
        {"kind": "meta", "t": 0.0, "version": 1, "slides": ["début", "größe"], "first": "début"},
        tick(1, 7.0, "début", near, "stay", "stay"),
        tick(2, 8.0, "début", near, "advance", "next_started", "größe"),
        show(8.0, "größe", "rule", "next_started"),
    ]
    lines = json.loads(json.dumps(lines, ensure_ascii=False))
    same = replay_rules(lines, deck, make_settings())
    assert (same.decisions_changed, same.diverged_at) == (0, None)
    assert same.replayed == (Shown(8.0, "größe", "rule", "next_started"),)
    other = replay_rules(lines, deck, make_settings(thresholds={"next_ticks": 3}))
    assert other.diverged_at == 8.0
    assert 'advanced to "größe"' in other.divergence and 'stayed on "début"' in other.divergence
    assert "größe" in format_report(other)


def test_a_show_line_the_replay_cannot_explain_stops_it() -> None:
    lines = [
        meta(),
        tick(1, 7.0, "intro", {"still_on_topic": noul(0.9)}, "stay", "still_on_topic"),
        show(8.0, "end", "sync"),
        tick(2, 9.0, "end", {"still_on_topic": noul(0.9)}, "stay", "still_on_topic"),
    ]
    result = replay(lines)
    assert result.diverged_at == 8.0
    assert result.divergence == (
        'At 8.0 s the recording had "end" on screen and the replay had "intro", '
        "and no line in the recording explains the difference."
    )
    assert result.ticks == 1
    assert result.recorded == (Shown(8.0, "end", "sync", ""),)


def test_simulated_answers_are_never_passed_off_as_jevs() -> None:
    lines = talk()
    lines[0] = meta(simulated=True)
    result = replay(lines)
    assert result.simulated is True
    report = format_report(result)
    assert "simulated" in report
    assert "not Jev's answers" in report
    # Without a meta line, the ticks themselves still say so.
    marked = talk()[1:]
    for line in marked:
        if line["kind"] == "tick":
            line["simulated"] = True
    assert replay(marked).simulated is True
    assert "not Jev's answers" not in format_report(replay(talk()))


# ------------------------------------------------------------------ refused recordings


def test_a_recording_made_with_another_deck_is_refused() -> None:
    lines = talk()
    lines[0]["slides"] = ["intro", "price", "types", "limits", "end", "bonus"]
    with pytest.raises(ValueError) as caught:
        replay(lines)
    assert isinstance(caught.value, ReplayError)
    assert "another deck" in str(caught.value) and "bonus" in str(caught.value)
    lines[0]["slides"] = ["intro", "price", "types", "limits"]
    with pytest.raises(ReplayError, match="end"):
        replay(lines)
    lines[0]["slides"] = ["price", "intro", "types", "limits", "end"]
    with pytest.raises(ReplayError, match="another order"):
        replay(lines)


def test_a_first_slide_that_is_not_in_the_deck_is_refused() -> None:
    lines = talk()
    lines[0]["first"] = "prologue"
    del lines[0]["slides"]
    with pytest.raises(ReplayError, match="prologue"):
        replay(lines)


def test_an_unknown_format_version_is_refused() -> None:
    lines = talk()
    lines[0]["version"] = 2
    with pytest.raises(ReplayError, match="version 2"):
        replay(lines)


def test_two_sessions_in_one_file_are_refused() -> None:
    with pytest.raises(ReplayError, match="Line 12"):
        replay(talk() + talk())


@pytest.mark.parametrize(
    ("line", "number"),
    [
        ({"kind": "tick", "t": 7.0, "on_screen": "intro", "answers": {}}, "decision"),
        ({"kind": "tick", "t": 7.0, "on_screen": "intro", "answers": {}, "decision": {"action": "stay"}}, "decision"),
        ({**tick(1, 7.0, "intro", {}, "stay", "stay"), "t": "seven"}, "time"),
        ({**tick(1, 7.0, "intro", {}, "stay", "stay"), "t": True}, "time"),
        ({**tick(1, 7.0, "intro", {}, "stay", "stay"), "t": None}, "time"),
        ({**tick(1, 7.0, "intro", {}, "stay", "stay"), "answers": ["not", "by", "name"]}, "answers"),
        ({"kind": "key", "t": 3.0, "action": "next", "slide": "bonus"}, "bonus"),
        ({"kind": "key", "t": 3.0, "action": "next"}, "key press"),
        ({"kind": "mode", "t": 3.0, "mode": "karaoke"}, "mode"),
        ({"kind": "pause", "t": 3.0, "paused": "yes"}, "paused"),
        ({"kind": "show", "t": 3.0, "cause": "key"}, "slide"),
    ],
)
def test_a_damaged_line_is_refused_with_its_line_number(line: Line, number: str) -> None:
    with pytest.raises(ValueError) as caught:
        replay([meta(), line])
    assert isinstance(caught.value, ReplayError)
    message = str(caught.value)
    assert "Line 2" in message
    assert number in message
    assert "—" not in message


def test_a_line_that_is_not_an_object_is_refused() -> None:
    with pytest.raises(ReplayError, match="Line 2"):
        replay([meta(), "not an object"])  # type: ignore[list-item]


def test_answers_that_cannot_be_read_do_not_count_as_evidence() -> None:
    broken = {
        "started__price": {"type": "noul", "noul": None},
        "started__types": "yes",
        "started__limits": {"type": "score", "score": 4},
        "still_on_topic": {"type": "noul", "noul": 7},
        "not_ours": {"type": "noul", "noul": 1.0},
    }
    lines = [
        meta(),
        tick(1, 7.0, "intro", broken, "stay", "stay"),
        tick(2, 8.0, "intro", broken, "stay", "stay"),
        tick(3, 9.0, "intro", broken, "stay", "stay"),
    ]
    result = replay(lines)
    assert (result.ticks, result.decisions_changed, result.diverged_at) == (3, 0, None)
    assert result.replayed == ()


def test_a_tick_without_answers_is_a_tick_with_nothing_asked() -> None:
    line = tick(1, 7.0, "intro", {}, "stay", "stay")
    del line["answers"]
    result = replay([meta(), line])
    assert (result.ticks, result.decisions_changed) == (1, 0)


# ------------------------------------------------------------------------ the report


def test_the_report_of_an_identical_replay() -> None:
    report = format_report(replay(talk()))
    assert report.startswith("Rules replay")
    assert "7 ticks were replayed. Every decision came out the same as in the recording." in report
    assert "The settings are the same as the ones the recording was made with." in report
    assert "The replay showed the same slides as the recording" in report
    assert ASK_AGAIN not in report
    assert "price (rule next_started)" in report and "types (rule handoff)" in report
    assert report.count("same") >= 2
    for rule in ("cooldown", "handoff", "min_on_screen", "still_on_topic", "next_started", "stay", "no_answer"):
        assert rule in report


def test_the_report_of_a_diverged_replay_says_what_happened_and_what_it_cannot_tell() -> None:
    result = replay(talk(), thresholds={"next_started": 0.85})
    report = format_report(result)
    flat = " ".join(report.split())
    assert "2 ticks were replayed. 1 decision came out differently from the recording." in flat
    assert "The replay stopped at 7.0 s" in flat
    assert result.divergence in flat
    assert ASK_AGAIN in flat
    assert "The rest of the recording was not replayed." in flat
    assert "thresholds.next_started" in flat and "0.7 -> 0.85" in flat
    assert "not replayed" in flat, "the recorded change after the stop is listed as not replayed"


def test_the_report_of_changed_decisions_without_a_divergence() -> None:
    report = format_report(replay(talk(), thresholds={"still_on_topic": 0.95}))
    flat = " ".join(report.split())
    assert "7 ticks were replayed. 1 decision came out differently from the recording." in flat
    assert "The slides on screen stayed the same as in the recording" in flat
    assert ASK_AGAIN not in flat


def test_the_report_warns_when_the_same_settings_give_another_result() -> None:
    lines = talk()
    lines[2]["decision"]["rule"] = "stay"  # the recording claims a rule the rules do not give
    report = " ".join(format_report(replay(lines)).split())
    assert "1 decision came out differently" in report
    assert "With the same settings every decision should come out the same." in report


@pytest.mark.parametrize(
    "sections",
    [
        {},
        {"thresholds": {"next_started": 0.85}},
        {"thresholds": {"next_ticks": 1}, "timers": {"min_on_screen_s": 0.5}},
        {"thresholds": {"still_on_topic": 0.95}},
    ],
)
def test_the_report_is_plain_text_for_a_terminal(sections: dict[str, Mapping[str, Any]]) -> None:
    for lines in (talk(), composed_recording(), stale_recording(), key_recording(), []):
        result = replay(lines, **sections)
        report = format_report(result)
        assert report == report.strip()
        assert "—" not in report and "–" not in report, "no dashes used as punctuation"
        assert "\t" not in report and "\x1b" not in report
        assert all(line == line.rstrip() for line in report.splitlines())
        assert max(len(line) for line in report.splitlines()) <= 110
        assert "—" not in result.divergence
        if result.diverged_at is None:
            assert result.divergence == ""
            assert ASK_AGAIN not in " ".join(report.split())
        else:
            assert result.divergence.startswith("At ") and result.divergence.endswith(".")
            assert result.divergence.count(". ") == 0, "the divergence is one sentence"
            assert ASK_AGAIN in " ".join(report.split())


# ------------------------------------------------- a recording made by the real loop


class ScriptedJev:
    """Stands in for Jev in a test: it hands out the answers it was given, in order, and never calls anything."""

    simulated = False

    def __init__(self) -> None:
        self.script: list[tuple[Mapping[str, Any] | None, Any]] = []

    def then(self, answers: Mapping[str, Any] | None, during: Any = None) -> None:
        """Queue the answers for the next request. `None` fails it. `during` runs while the request is out."""
        self.script.append((answers, during))

    async def ask(self, state: Mapping[str, Any], questions: Mapping[str, Any], *, timeout: float) -> JevResult:
        answers, during = self.script.pop(0)
        if during is not None:
            await during()
        if answers is None:
            raise JevError("Jev did not answer in time.", kind="timeout")
        return JevResult(answers=answers, latency_ms=80.0, input_tokens=1000, model="jev-latest")

    async def aclose(self) -> None:
        return None


async def test_a_session_recorded_by_the_loop_replays_identically(tmp_path: Path) -> None:
    loop = pytest.importorskip("director.loop", reason="the tick loop is needed to record a real session")
    from director.clock import VirtualClock

    deck, settings = make_deck(), make_settings()
    path = tmp_path / "session.jsonl"
    clock = VirtualClock()
    jev = ScriptedJev()
    recorder = Recorder(path)
    director = loop.Director(deck, settings, jev, clock=clock, recorder=recorder)
    recorder.meta(settings=settings, deck=deck, simulated=False, model="jev-latest")

    async def pause_and_resume() -> None:
        await director.set_paused(True)
        await director.set_paused(False)

    async def press_next() -> None:
        await director.on_key("next", "limits")

    both_covered = {"covered__price.per_million": score(4), "covered__price.output_free": score(4)}
    steps: list[tuple[float, Mapping[str, Any] | None, Any]] = [
        (7.0, {"started__price": noul(0.9), "still_on_topic": noul(0.2)}, None),
        (8.0, {"started__price": noul(0.9), "still_on_topic": noul(0.1)}, None),  # advances to price
        (9.0, {"started__types": noul(0.6)}, None),  # cooldown
        (15.0, None, None),  # a failed request
        (16.0, {**both_covered, "started__types": noul(0.9)}, pause_and_resume),  # stale: dropped
        (17.0, {"started__types": noul(0.6)}, None),  # stays: the dropped answer covered nothing
        (18.0, {**both_covered, "started__types": noul(0.6)}, None),  # finished: advances to types
        (25.0, {"started__limits": noul(0.9)}, press_next),  # stale again: a key press during the request
        (26.0, {"started__end": noul(0.9)}, None),  # held after the key press
    ]
    for number, (t, answers, during) in enumerate(steps, start=1):
        clock.set(t)
        words = f"this is sentence number {number} and it is long enough to ask about"
        await director.on_transcript(words, True, number)
        jev.then(answers, during)
        record = await director.tick_once()
        assert record is not None, f"the tick at {t} s was not asked"
    await director.aclose()

    lines = read_recording(path)
    ticks = [line for line in lines if line["kind"] == "tick"]
    assert [line["decision"]["rule"] for line in ticks] == [
        "stay",
        "next_started",
        "cooldown",
        "no_answer",
        "stale",
        "stay",
        "finished",
        "stale",
        "manual_hold",
    ]
    assert ticks[4]["answers"], "the raw answers of a stale tick are in the recording"

    result = replay_rules(lines, deck, settings)
    assert result.ticks == len(steps)
    assert result.decisions_changed == 0
    assert result.diverged_at is None
    assert result.recorded == result.replayed
    assert [(shown.slide, shown.cause, shown.rule) for shown in result.replayed] == [
        ("price", "rule", "next_started"),
        ("types", "rule", "finished"),
        ("limits", "key", ""),
    ]
    assert result.recorded_rules == result.replayed_rules
    assert result.replayed_rules["stale"] == 2
    assert result.settings_changed == {}

    stricter = replay_rules(lines, deck, make_settings(thresholds={"next_started": 0.95, "other_started": 0.95}))
    assert stricter.diverged_at == 8.0
    assert stricter.divergence == (
        'At 8.0 s the recording advanced to "price" (rule "next_started"), '
        'but the replay stayed on "intro" (rule "stay").'
    )
    assert ASK_AGAIN in " ".join(format_report(stricter).split())
