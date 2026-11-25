"""Tests for the cuts of the transcript window, made through the director as a presenter makes them.

The director cuts its window when the talk resumes after a pause and when the mode changes
(`director.loop.Director`). What the speech adapters send around such a moment is copied from
stage/stt/chrome.js and stage/stt/core.js: when the recogniser makes the steady first part of
its guess final, the adapter sends the final with that part only and the rest as the interim
of the next utterance number. These tests check the state that would be sent to Jev.

Nothing here talks to Jev. The answers come from `ScriptedJev` in `loop_kit.py`, and time is a
`VirtualClock`.
"""

from __future__ import annotations

from pathlib import Path
from typing import AsyncIterator, Callable

import pytest

from director.recorder import event_from_dict
from director.window import Window
from tests.integration.loop_kit import QUIET, Kit

ASIDE = "sorry let me check one thing the limits slide has the rate limit"
"""Said during the pause. The recogniser is sure of the first six words and unsure of the rest."""
STEADY = "Sorry, let me check one thing."
SHAKY = "the limits slide has the rate limit"
BACK = "okay so back to the price it is quoted per million"
"""Said after the resume. Long enough for the director to ask about it."""


@pytest.fixture
async def make(tmp_path: Path) -> AsyncIterator[Callable[..., Kit]]:
    """Builds kits, each with its own recording under `tmp_path`, and closes them after the test."""
    made: list[Kit] = []

    def factory(**options: object) -> Kit:
        kit = Kit(tmp_path / f"kit{len(made)}", default=QUIET, **options)  # type: ignore[arg-type]
        made.append(kit)
        return kit

    yield factory
    for kit in made:
        await kit.finish()


async def speak(kit: Kit, text: str, final: bool, utterance: int, source: str) -> None:
    """One transcript event from the speech adapter of the first page."""
    await kit.director.on_transcript(text, final, utterance, source, 1)


@pytest.mark.parametrize("source", ["chrome", "whisper"])
async def test_an_aside_that_the_adapter_splits_does_not_come_back_after_the_resume(
    make: Callable[..., Kit], source: str
) -> None:
    kit = make()
    # A slide with talking points, so that the state sent to Jev carries `on_this_slide` too.
    await kit.director.on_key("goto", "price")
    await kit.director.set_paused(True)
    await kit.clock.advance(1.0)
    await speak(kit, ASIDE, False, 7, source)
    await kit.clock.advance(2.0)
    await kit.director.set_paused(False)
    assert kit.director.window.on_this_slide() == ""

    # The first words after the resume arrive together with the final of the aside's steady part.
    await kit.clock.advance(0.5)
    await speak(kit, STEADY, True, 7, source)
    await speak(kit, f"{SHAKY} {BACK}", False, 8, source)
    record = await kit.tick()
    assert record is not None
    assert record.state["just_said"] == BACK
    assert record.state["on_this_slide"] == BACK

    await kit.clock.advance(0.5)
    await speak(kit, f"The limits slide has the rate limit. {BACK} input tokens.", True, 8, source)
    record = await kit.tick()
    assert record is not None
    assert record.state["just_said"] == f"{BACK} input tokens."
    assert kit.jev.calls[-1].state["on_this_slide"] == f"{BACK} input tokens."


async def test_talk_that_the_adapter_splits_does_not_reach_the_first_question_after_a_switch_to_qa(
    make: Callable[..., Kit],
) -> None:
    kit = make()
    await kit.clock.advance(1.0)
    await speak(kit, "and that is the whole talk thank you so much for listening", False, 3, "chrome")
    await kit.clock.advance(1.0)
    await kit.director.set_mode("qa")

    question = "how much does a call cost per million tokens"
    await kit.clock.advance(0.5)
    await speak(kit, "And that is the whole talk.", True, 3, "chrome")
    await speak(kit, f"thank you so much for listening {question}", False, 4, "chrome")
    record = await kit.tick()
    assert record is not None and record.mode == "qa"
    assert record.state["just_said"] == question
    assert kit.director.window.on_this_slide() == question


async def test_the_recorded_events_give_the_same_window_again(make: Callable[..., Kit]) -> None:
    """A recording holds the transcript events and the moments of the cuts. Fed to a new window, they give the same texts."""
    kit = make()
    await kit.director.set_paused(True)
    await kit.clock.advance(1.0)
    await speak(kit, ASIDE, False, 7, "chrome")
    await kit.clock.advance(2.0)
    await kit.director.set_paused(False)
    await kit.clock.advance(0.5)
    await speak(kit, STEADY, True, 7, "chrome")
    await speak(kit, f"{SHAKY} {BACK}", False, 8, "chrome")
    await kit.clock.advance(1.0)
    await kit.director.set_mode("qa")
    await speak(kit, f"The limits slide has the rate limit. {BACK}", True, 8, "chrome")
    await speak(kit, "next question please", False, 9, "chrome")
    live = kit.director.window

    again = Window(kit.settings.window, kit.deck.fixes)
    for line in kit.lines("transcript", "pause", "mode"):
        if line["kind"] == "transcript":
            again.add(event_from_dict(line))
        elif line["kind"] == "mode" or not line["paused"]:
            again.cut(line["t"])
    now = kit.clock.now()
    assert again.on_this_slide() == live.on_this_slide() == "next question please"
    assert again.snapshot(now) == live.snapshot(now)
