"""The rehearsal end to end: the real deck, the real `deck/rehearsal.json` and the simulated client.

The tests here check what must hold for any correct build. One of them is also the regression
guard for the rules, the question set and `deck/talk.json`: the simulated run has to follow every
transition by rule, miss no slide, make no wrong change, and keep the worst lag under 15 s. The
exact lags and the number of audience questions that go as expected are printed, not asserted:
they move with every change to the questions or the talk, and they say nothing about Jev.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from director.config import Settings
from director.deck import load_deck
from director.jev import SimulatedJev
from director.recorder import Recorder, read_recording
from director.rehearse import (
    SIMULATED_LINE,
    RehearsalReport,
    format_report,
    load_script,
    run_rehearsal,
    script_duration_s,
)
from director.replay import replay_rules
from director.types import Deck

ROOT = Path(__file__).resolve().parents[2]
DECK_DIR = ROOT / "deck"
SCRIPT = DECK_DIR / "rehearsal.json"
WORST_LAG_S = 15.0
"""The worst lag the simulated run may have before the guard fails."""


@pytest.fixture(scope="module")
def deck() -> Deck:
    return load_deck(DECK_DIR)


@pytest.fixture(scope="module")
def script(deck: Deck) -> dict[str, Any]:
    return load_script(SCRIPT, deck)


@pytest.fixture(scope="module")
def run(deck: Deck, script: dict[str, Any], tmp_path_factory: pytest.TempPathFactory) -> tuple[RehearsalReport, Path]:
    """One full simulated rehearsal with the Q&A leg, recorded. About two seconds."""
    path = tmp_path_factory.mktemp("rehearsal") / "run.jsonl"
    recorder = Recorder(path)

    async def go() -> RehearsalReport:
        jev = SimulatedJev(deck)
        try:
            return await asyncio.wait_for(run_rehearsal(deck, Settings(), jev, script, qa=True, recorder=recorder), 300)
        finally:
            await jev.aclose()

    try:
        report = asyncio.run(go())
    finally:
        recorder.close()
    print()
    print(format_report(report))
    return report, path


def _guard_message(report: RehearsalReport, what: str) -> str:
    return (
        f"{what}\n\n"
        "The simulated rehearsal of the real deck no longer follows the talk as it did. If this comes from an "
        "intended change to the rules, the questions or deck/talk.json, look at the whole table below again "
        "(lags, causes, wrong changes, and the questions from the audience) before you move the numbers in "
        "this test.\n\n" + format_report(report)
    )


# -------------------------------------------------------------------------- the script


def test_the_script_covers_every_slide_once_in_deck_order(deck: Deck, script: dict[str, Any]) -> None:
    # the reference slides after the thank-you slide are not spoken: they are shown by a key press only
    assert [part["slide"] for part in script["parts"]] == [slide.id for slide in deck.slides if slide.section != "Reference slides"]
    assert len(script["parts"]) == 78


def test_the_script_has_the_shape_the_task_asks_for(deck: Deck, script: dict[str, Any]) -> None:
    raw = json.loads(SCRIPT.read_text(encoding="utf-8"))
    assert set(raw) == {"wpm", "parts", "qa"} and raw["wpm"] == 150
    minutes = script_duration_s(script) / 60
    assert 12 <= minutes <= 33.0  # the full deck (31.2 min with 79 slides; version 7 is the one to present); version 3, the one presented, is shorter. The five code-review slides added about 40 s
    for part in script["parts"]:
        assert 3 <= len(part["say"]) <= 7, part["slide"]
        assert all("[" not in sentence and "]" not in sentence for sentence in part["say"]), part["slide"]
    assert 8 <= len(script["qa"]) <= 12


def test_every_question_expects_things_that_exist(deck: Deck, script: dict[str, Any]) -> None:
    blocks = {block.id for block in deck.blocks}
    kinds = {"slide": 0, "blocks": 0, "nothing": 0}
    for question in script["qa"]:
        if question["expect_slide"] is not None:
            assert deck.has_slide(question["expect_slide"]) and deck.slide(question["expect_slide"]).listen
            kinds["slide"] += 1
        for block in question["expect_blocks"]:
            assert block in blocks, block
        if question["expect_blocks"]:
            kinds["blocks"] += 1
        if question["expect_slide"] is None and not question["expect_blocks"]:
            kinds["nothing"] += 1
    assert kinds["slide"] >= 2 and kinds["blocks"] >= 2 and 1 <= kinds["nothing"] <= 2


# ------------------------------------------------------------------------------ the run


def test_the_run_finishes_with_a_result_for_every_part(
    run: tuple[RehearsalReport, Path], script: dict[str, Any]
) -> None:
    report, _ = run
    assert report.stopped == ""
    assert [part.slide for part in report.parts] == [part["slide"] for part in script["parts"]]
    assert report.duration_s == pytest.approx(script_duration_s(script))
    assert report.parts[0].cause == "start"
    assert all(part.ticks > 0 for part in report.parts[1:])
    assert report.failed == 0 and report.ticks > 0
    assert len(report.qa) == len(script["qa"])


def test_the_report_says_simulated(run: tuple[RehearsalReport, Path]) -> None:
    report, path = run
    assert report.simulated and report.model == "simulated"
    assert format_report(report).splitlines()[0] == SIMULATED_LINE
    assert read_recording(path)[0]["jev"] == "simulated"


def test_no_rule_changes_the_slide_during_the_hold_after_a_key_press(run: tuple[RehearsalReport, Path]) -> None:
    report, _ = run
    hold = Settings().timers.manual_hold_s
    for pressed in (shown for shown in report.shows if shown.cause == "key"):
        moved = [shown for shown in report.shows if shown.cause == "rule" and pressed.t <= shown.t < pressed.t + hold]
        assert moved == [], f"a rule moved the deck during the hold after the key press at {pressed.t:.1f} s"


def test_the_recording_replays_to_the_same_decisions(run: tuple[RehearsalReport, Path], deck: Deck) -> None:
    _, path = run
    result = replay_rules(read_recording(path), deck, Settings())
    assert result.simulated
    assert result.diverged_at is None, result.divergence
    assert result.decisions_changed == 0
    assert [shown.slide for shown in result.replayed] == [shown.slide for shown in result.recorded]


def test_regression_guard_the_simulated_run_follows_the_whole_talk(run: tuple[RehearsalReport, Path]) -> None:
    report, _ = run
    print(
        f"\nMeasured: followed {report.followed} of {report.transitions}; median lag {report.median_lag_s:+.1f} s, "
        f"worst {report.worst_lag_s:+.1f} s; {report.ticks} requests; "
        f"audience questions as expected: {sum(1 for result in report.qa if result.ok)} of {len(report.qa)}."
    )
    assert report.followed == report.transitions == 77, _guard_message(
        report, "Not every transition was followed by rule."
    )
    assert report.missed == (), _guard_message(report, f"Slides were missed: {', '.join(report.missed)}.")
    assert report.wrong_changes == (), _guard_message(
        report, "A rule went to a slide that was neither being spoken nor next."
    )
    assert report.worst_lag_s is not None and report.worst_lag_s < WORST_LAG_S, _guard_message(
        report, f"The worst lag is {report.worst_lag_s} s, not under {WORST_LAG_S:g} s."
    )


# ------------------------------------------------- the live path, against a stand-in on this computer

SHORT_TALK = {
    "wpm": 150,
    "parts": [
        {
            "slide": "cover",
            "say": ["Find your one decision.", "That's the title, and the line I want you to leave with."],
        },
        {"slide": "hook", "say": ["Before anything else, these slides are being picked live by Jev."]},
    ],
    "qa": [],
}


def _live_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base_url: str) -> Any:
    from director.__main__ import build_parser

    monkeypatch.chdir(tmp_path)  # no .env and no settings.toml here
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key")
    monkeypatch.setenv("TYPESAFE_BASE_URL", base_url)
    script = tmp_path / "short.json"
    script.write_text(json.dumps(SHORT_TALK), encoding="utf-8")
    return build_parser().parse_args(["rehearse", "--deck", str(DECK_DIR), "--script", str(script), "--yes"])


def test_a_live_rehearsal_goes_through_the_sdk_one_request_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from director.rehearse import cmd_rehearse
    from tests.integration.cli_kit import FakeTypeSafe

    with FakeTypeSafe() as fake:
        args = _live_args(tmp_path, monkeypatch, fake.base_url)
        code = cmd_rehearse(args, interactive=False, wall_floor_s=0.0)
    captured = capsys.readouterr()
    assert code in (0, 1)  # whether the stand-in's flat answers follow the talk does not matter here
    assert fake.count() > 5 and fake.most_at_once == 1
    assert {request.headers.get("Authorization") for request in fake.received} == {"Bearer test-key"}
    first = fake.received[0].body
    assert set(first) >= {"model", "state", "questions"} and first["model"] == Settings().jev.model
    assert "test-key" not in captured.out + captured.err
    assert SIMULATED_LINE not in captured.out
    assert "This rehearsal is about to send about" in captured.out
    # The stand-in for TypeSafe names its model on every answer, as TypeSafe does. The report passes that on.
    assert "Rehearsal: 2 parts" in captured.out and "Model: jev-fake-1.0.0, asked for as jev-latest." in captured.out
    assert 'To give the talk this same model, put model = "jev-fake-1.0.0" under [jev] in settings.toml.' in captured.out
    assert "Input tokens: " in captured.out and "this client reported none" not in captured.out
    assert "Traceback" not in captured.out + captured.err


def test_a_refused_key_ends_a_live_rehearsal_after_one_request_with_a_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from director.rehearse import cmd_rehearse
    from tests.integration.cli_kit import FakeTypeSafe

    with FakeTypeSafe(mode="401") as fake:
        args = _live_args(tmp_path, monkeypatch, fake.base_url)
        code = cmd_rehearse(args, interactive=False, wall_floor_s=0.0)
    captured = capsys.readouterr()
    assert code == 1
    assert fake.count() == 1
    assert "The rehearsal stopped early" in captured.out and "TypeSafe refused the API key" in captured.out
    assert "Failed requests by reason: API key refused 1." in captured.out
    assert "Traceback" not in captured.out + captured.err
