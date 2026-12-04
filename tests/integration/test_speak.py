"""Tests of `python -m director speak` against the real server, with the simulated client.

Most tests run the command with a fake clock: `sleep` only moves a number on, so a whole part is
said at once and the test asserts on the pace through the waits the command asked for. One test
speaks the real run-through on a clock ten times faster than real time, against a director whose
timers and windows are ten times shorter, and watches the deck follow. One test sends a real
SIGINT to the command in a separate process.

The command runs in a worker thread (it calls `asyncio.run` itself), and the server runs on the
test's own event loop.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from director.config import Settings
from director.deck import load_deck
from director.jev import SimulatedJev
from director.recorder import Recorder, read_recording
from director.speak import (
    INTERIM_WORDS,
    SIMULATED_FIRST,
    SIMULATED_LAST,
    SpeakError,
    base_url,
    cmd_speak,
    select_parts,
    sentence_events,
)
from director.types import TranscriptEvent
from director.window import Window
from tests.helpers import make_settings
from tests.integration.server_kit import Rig, start_rig

REPO = Path(__file__).resolve().parents[2]
DECK = REPO / "deck"
SLOW_S = 60.0
"""The longest any wait for the command may take. The machine can be busy, so this is generous."""

QUIET_SETTINGS = {"timers": {"min_on_screen_s": 3600.0}, "tick": {"floor_s": 0.05, "timeout_s": 2.0}}
"""A director that never changes the slide by rule, so the window keeps every word that was said."""


# --------------------------------------------------------------------------------- helpers


class FakeTime:
    """A clock that moves only when the command sleeps. Every wait is kept, in order.

    `at(n, action)` runs `action` (in the command's thread) just before the n-th sleep returns.
    """

    def __init__(self) -> None:
        self.t = 1000.0
        self.sleeps: list[float] = []
        self._actions: dict[int, Callable[[], None]] = {}

    def now(self) -> float:
        return self.t

    def at(self, n: int, action: Callable[[], None]) -> None:
        self._actions[n] = action

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds
        action = self._actions.pop(len(self.sleeps), None)
        if action is not None:
            action()
        await asyncio.sleep(0)


def args(url: str, **overrides: Any) -> argparse.Namespace:
    """The options `python -m director speak` would parse, with the defaults of the command line."""
    values: dict[str, Any] = {
        "url": url,
        "deck": str(DECK),
        "settings": None,
        "script": None,
        "from_slide": None,
        "to_slide": None,
        "wpm": None,
        "qa": False,
        "qa_only": False,
        "qa_wait": 12.0,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


class Run:
    """What one run of the command printed and returned."""

    def __init__(self) -> None:
        self.out: list[str] = []
        self.err: list[str] = []
        self.code: int | None = None

    @property
    def text(self) -> str:
        return "\n".join(self.out + self.err)


async def run_speak(
    namespace: argparse.Namespace, clock: FakeTime | None = None, *, sleep: Any = None, now: Any = None
) -> Run:
    """Run `cmd_speak` in a worker thread with a fake clock (or the given sleep and now)."""
    run = Run()
    clock = clock or FakeTime()

    def go() -> int:
        return cmd_speak(
            namespace,
            sleep=sleep or clock.sleep,
            now=now or clock.now,
            out=run.out.append,
            err=run.err.append,
        )

    run.code = await asyncio.wait_for(asyncio.to_thread(go), SLOW_S)
    return run


def write_script(folder: Path, parts: list[dict[str, Any]], qa: list[dict[str, Any]] | None = None,
                 wpm: float = 150) -> Path:
    path = folder / "script.json"
    data: dict[str, Any] = {"wpm": wpm, "parts": parts}
    if qa is not None:
        data["qa"] = qa
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


async def real_rig(tmp_path: Path, settings: Settings, **kwargs: Any) -> tuple[Rig, Path]:
    """A test server on the real deck with the simulated client and a recording."""
    deck = load_deck(DECK)
    rig = await start_rig(tmp_path / "site", settings=settings, deck=deck, jev=SimulatedJev(deck), **kwargs)
    path = tmp_path / "recording.jsonl"
    recorder = Recorder(path)
    recorder.meta(settings=settings, deck=deck, simulated=True, model="simulated")
    rig.director.recorder = recorder
    return rig, path


def recorded(path: Path, kind: str) -> list[dict[str, Any]]:
    return [line for line in read_recording(path) if line["kind"] == kind]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


PARTS = [
    {"slide": "cover", "say": ["one two three four five", "six seven eight"], "pause_s": 2.5},
    {"slide": "hook", "say": ["nine ten eleven twelve thirteen fourteen fifteen"], "pause_s": 0.0},
]


# ------------------------------------------------------------------------------ pure parts


def test_sentence_events_grow_by_two_words_and_end_with_the_final() -> None:
    events = sentence_events("a b c d e", 150)
    assert [text for _, text, _ in events] == ["a b", "a b c d", "a b c d e"]
    assert [final for _, _, final in events] == [False, False, True]
    assert [round(wait, 6) for wait, _, _ in events] == [0.8, 0.8, 0.4]
    assert INTERIM_WORDS == 2


def test_sentence_events_pace_follows_wpm() -> None:
    slow = sentence_events("one two three four five six", 150)
    fast = sentence_events("one two three four five six", 300)
    assert sum(wait for wait, _, _ in slow) == pytest.approx(6 * 0.4)
    assert [wait for wait, _, _ in fast] == pytest.approx([wait / 2 for wait, _, _ in slow])
    single = sentence_events("alone", 60)
    assert single == [(pytest.approx(1.0), "alone", True)]


def test_select_parts_and_its_errors() -> None:
    parts = [{"slide": s} for s in ("cover", "hook", "why", "you")]
    assert select_parts(parts, None, None) == (0, 4)
    assert select_parts(parts, "hook", "why") == (1, 3)
    assert select_parts(parts, "why", None) == (2, 4)
    with pytest.raises(SpeakError, match='"nope": no part of the script is on that slide'):
        select_parts(parts, "nope", None)
    with pytest.raises(SpeakError, match="comes before --from"):
        select_parts(parts, "why", "hook")


def test_base_url_takes_the_usual_forms_and_refuses_others() -> None:
    assert base_url("http://localhost:8765/") == "http://localhost:8765"
    assert base_url("localhost:9000") == "http://localhost:9000"
    assert base_url("http://[::1]:8765") == "http://[::1]:8765"
    for bad in ("ftp://localhost:8765", "http://", "http://localhost:99999"):
        with pytest.raises(SpeakError):
            base_url(bad)


# --------------------------------------------------------------- against the real server


async def test_transcripts_are_well_formed_and_grow_at_the_pace(tmp_path: Path) -> None:
    rig, recording = await real_rig(tmp_path, make_settings(**QUIET_SETTINGS))
    try:
        clock = FakeTime()
        script = write_script(tmp_path, PARTS)
        run = await run_speak(args(rig.url(""), script=str(script)), clock)
        assert run.code == 0, run.text
        lines = recorded(recording, "transcript")
    finally:
        await rig.close()

    assert lines and all(line["source"] == "replay" for line in lines)
    sentences = [sentence for part in PARTS for sentence in part["say"]]
    by_utterance: dict[int, list[dict[str, Any]]] = {}
    for line in lines:
        by_utterance.setdefault(line["utterance"], []).append(line)
    numbers = sorted(by_utterance)
    assert numbers == list(range(numbers[0], numbers[0] + len(sentences))), "one utterance per sentence, counting up"
    for number, sentence in zip(numbers, sentences):
        events = by_utterance[number]
        assert [e["final"] for e in events] == [False] * (len(events) - 1) + [True]
        assert events[-1]["text"] == sentence
        counts = [len(e["text"].split()) for e in events]
        interims = counts[:-1]
        assert interims == list(range(INTERIM_WORDS, INTERIM_WORDS * len(interims) + 1, INTERIM_WORDS))
        assert 1 <= counts[-1] - (interims[-1] if interims else 0) <= INTERIM_WORDS
        for earlier, later in zip(events, events[1:]):
            assert later["text"].startswith(earlier["text"]), "an interim holds the whole utterance so far"
    # What the director's window heard: every word once, in order.
    assert rig.director.window.on_this_slide() == " ".join(sentences)

    # The pace: two words take 0.8 s at 150 words a minute, and the part's pause follows its last final.
    expected = [0.8, 0.8, 0.4, 0.8, 0.4, 2.5, 0.8, 0.8, 0.8, 0.4]
    assert clock.sleeps[: len(expected)] == pytest.approx(expected)


async def test_wpm_option_decides_the_waits(tmp_path: Path) -> None:
    rig, _ = await real_rig(tmp_path, make_settings(**QUIET_SETTINGS))
    try:
        clock = FakeTime()
        script = write_script(tmp_path, PARTS)
        run = await run_speak(args(rig.url(""), script=str(script), wpm=300), clock)
    finally:
        await rig.close()
    assert run.code == 0, run.text
    assert clock.sleeps[:6] == pytest.approx([0.4, 0.4, 0.2, 0.4, 0.2, 2.5])
    assert "at 300 words a minute" in run.out[0]


async def test_two_runs_never_reuse_an_utterance_number(tmp_path: Path) -> None:
    """The window ignores an interim for an utterance it saw finalised, so a second run must not start at 1 again."""
    rig, recording = await real_rig(tmp_path, make_settings(**QUIET_SETTINGS))
    try:
        script = write_script(tmp_path, PARTS[:1])
        first = await run_speak(args(rig.url(""), script=str(script)))
        time.sleep(0.01)
        second = await run_speak(args(rig.url(""), script=str(script)))
        lines = recorded(recording, "transcript")
    finally:
        await rig.close()
    assert first.code == second.code == 0
    numbers = [line["utterance"] for line in lines]
    half = len(numbers) // 2
    assert max(numbers[:half]) < min(numbers[half:])


async def test_deck_follows_the_real_run_through_by_rule(tmp_path: Path) -> None:
    """The first parts of deck/rehearsal.json, spoken at 150 words a minute on a clock ten times faster than real
    time, to a director whose timers and windows are ten times shorter. The deck goes cover, map, hook, on to why, by rule."""
    scale = 10.0
    settings = make_settings(
        tick={"floor_s": 0.4 / scale, "timeout_s": 2.0},
        timers={"min_on_screen_s": 6.0 / scale, "cooldown_s": 4.0 / scale, "manual_hold_s": 10.0 / scale},
        window={"just_said_s": 12.0 / scale, "carry_s": 3.0 / scale},
    )
    rig, recording = await real_rig(tmp_path, settings)
    started = time.monotonic()

    async def fast_sleep(seconds: float) -> None:
        await asyncio.sleep(seconds / scale)

    def fast_now() -> float:
        return (time.monotonic() - started) * scale

    try:
        run = await run_speak(args(rig.url(""), to_slide="why"), sleep=fast_sleep, now=fast_now)
        shows = recorded(recording, "show")
        on_screen = rig.director.rules.on_screen
    finally:
        await rig.close()
    assert run.code == 0, run.text
    assert on_screen == "why", run.text
    assert [(s["slide"], s["cause"]) for s in shows] == [
        ("map", "rule"), ("hook", "rule"), ("money", "rule"), ("automation", "rule"), ("why", "rule")], run.text
    assert any(line.startswith('  >> now on "map": by rule') for line in run.out), run.text
    assert "Came up by rule: 5 of 5 slides that had to come up." in run.out
    assert any(line.startswith("Lag after the first word of the part: median +") for line in run.out)


async def test_from_and_to_press_no_key_when_the_director_is_on_the_part_before(tmp_path: Path) -> None:
    rig, recording = await real_rig(tmp_path, make_settings(**QUIET_SETTINGS))
    try:
        run = await run_speak(args(rig.url(""), from_slide="map", to_slide="map"))
        keys = recorded(recording, "key")
        texts = [line["text"] for line in recorded(recording, "transcript") if line["final"]]
    finally:
        await rig.close()
    assert run.code == 0, run.text
    assert keys == []
    script = json.loads((DECK / "rehearsal.json").read_text(encoding="utf-8"))
    spoken = next(part for part in script["parts"] if part["slide"] == "map")
    assert texts == spoken["say"]
    assert any(line.startswith("== map (part 2 of ") and "1 of 1 in this run" in line for line in run.out)


async def test_from_goes_to_the_first_slide_of_the_range_when_the_director_is_elsewhere(tmp_path: Path) -> None:
    rig, recording = await real_rig(tmp_path, make_settings(**QUIET_SETTINGS))
    try:
        run = await run_speak(args(rig.url(""), from_slide="why", to_slide="you"))
        keys = recorded(recording, "key")
        finals = [line["text"] for line in recorded(recording, "transcript") if line["final"]]
    finally:
        await rig.close()
    assert run.code == 0, run.text
    assert [(k["action"], k["slide"]) for k in keys] == [("goto", "why")]
    assert any('The director shows "cover", neither "automation" (the part before the range) nor "why"' in line
               for line in run.out)
    script = json.loads((DECK / "rehearsal.json").read_text(encoding="utf-8"))
    wanted = [s for part in script["parts"] if part["slide"] in ("why", "you") for s in part["say"]]
    assert finals == wanted
    assert sum(1 for line in run.out if line.startswith("== ")) == 2


QA = [
    {"ask": "How much does one request cost?", "expect_slide": None},
    {"ask": "What happens when the network goes down during the talk?", "expect_slide": None},
]


async def test_qa_switches_mode_asks_and_switches_back(tmp_path: Path) -> None:
    rig, recording = await real_rig(tmp_path, make_settings(**QUIET_SETTINGS))
    try:
        clock = FakeTime()
        script = write_script(tmp_path, PARTS[:1], QA)
        run = await run_speak(args(rig.url(""), script=str(script), qa=True, qa_wait=7.0), clock)
        modes = [line["mode"] for line in recorded(recording, "mode")]
        finals = [line["text"] for line in recorded(recording, "transcript") if line["final"]]
        mode = rig.director.rules.mode
    finally:
        await rig.close()
    assert run.code == 0, run.text
    assert modes == ["qa", "talk"]
    assert mode == "talk"
    assert finals[-2:] == [q["ask"] for q in QA]
    assert clock.sleeps.count(7.0) == 2, "the wait after each question"
    assert "Questions asked: 2 of 2." in " ".join(run.out)


async def test_qa_only_asks_without_the_talk(tmp_path: Path) -> None:
    rig, recording = await real_rig(tmp_path, make_settings(**QUIET_SETTINGS))
    try:
        script = write_script(tmp_path, PARTS, QA)
        run = await run_speak(args(rig.url(""), script=str(script), qa_only=True, qa_wait=1.0))
        finals = [line["text"] for line in recorded(recording, "transcript") if line["final"]]
        modes = [line["mode"] for line in recorded(recording, "mode")]
    finally:
        await rig.close()
    assert run.code == 0, run.text
    assert finals == [q["ask"] for q in QA]
    assert modes == ["qa", "talk"]


def _cancel_main_task(loop_holder: dict[str, Any]) -> Callable[[], None]:
    """What asyncio.run does on Ctrl+C: cancel the command's main task."""

    def action() -> None:
        for task in asyncio.all_tasks():
            if task.get_coro().__qualname__.endswith("cmd_speak.<locals>.go"):  # type: ignore[union-attr]
                task.cancel()
                loop_holder["cancelled"] = True

    return action


async def test_interrupt_during_qa_puts_talk_mode_back_and_sends_no_final(tmp_path: Path) -> None:
    rig, recording = await real_rig(tmp_path, make_settings(**QUIET_SETTINGS))
    try:
        clock = FakeTime()
        held: dict[str, Any] = {}
        script = write_script(tmp_path, PARTS[:1], QA)
        # Sleeps: part 1 has 5 waits and its pause, question 1 (six words) has 3 waits and the wait after
        # it. Question 2 then waits, sends its first interim, and is interrupted during its second wait.
        clock.at(6 + 3 + 1 + 2, _cancel_main_task(held))
        run = await run_speak(args(rig.url(""), script=str(script), qa=True, qa_wait=5.0), clock)
        modes = [line["mode"] for line in recorded(recording, "mode")]
        lines = recorded(recording, "transcript")
        mode = rig.director.rules.mode
        pages = len(rig.hub)
    finally:
        await rig.close()
    assert held.get("cancelled")
    assert run.code == 1, run.text
    assert modes == ["qa", "talk"]
    assert mode == "talk"
    last = max(line["utterance"] for line in lines)
    cut = [line for line in lines if line["utterance"] == last]
    assert cut and not any(line["final"] for line in cut), "no final for the sentence that was cut off"
    assert QA[1]["ask"].startswith(cut[-1]["text"])
    assert any(line.startswith("Stopped with Ctrl+C after 1 of 1 part") for line in run.out)
    assert "Questions asked: 1 of 2." in " ".join(run.out)
    assert run.out[-1] == SIMULATED_LAST
    assert pages == 0, "the connection was closed"


async def test_interrupt_during_talk_stops_at_once(tmp_path: Path) -> None:
    rig, recording = await real_rig(tmp_path, make_settings(**QUIET_SETTINGS))
    try:
        clock = FakeTime()
        held: dict[str, Any] = {}
        script = write_script(tmp_path, PARTS)
        clock.at(2, _cancel_main_task(held))
        run = await run_speak(args(rig.url(""), script=str(script)), clock)
        lines = recorded(recording, "transcript")
        modes = recorded(recording, "mode")
    finally:
        await rig.close()
    assert run.code == 1
    assert [line["final"] for line in lines] == [False], "one interim was sent, then nothing more"
    assert modes == [], "talk mode was never changed, so nothing is put back"
    assert any(line.startswith("Stopped with Ctrl+C after 0 of 2 parts") for line in run.out)


async def test_real_ctrl_c_in_a_separate_process(tmp_path: Path) -> None:
    """A real SIGINT: the command stops within a few seconds, prints the summary and exits with 1."""
    rig, recording = await real_rig(tmp_path, make_settings(**QUIET_SETTINGS))
    code = (
        "import argparse, sys\n"
        "from director import speak\n"
        "p = argparse.ArgumentParser(prog='python -m director')\n"
        "sub = p.add_subparsers(dest='command', required=True)\n"
        "def common(q):\n"
        "    q.add_argument('--deck', default='deck'); q.add_argument('--settings', default=None)\n"
        "speak.register(sub, common)\n"
        "a = p.parse_args(sys.argv[1:])\n"
        "sys.exit(a.run(a))\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-u", "-c", code, "speak", "--url", rig.url(""), "--qa", "--qa-wait", "30"],
        cwd=REPO,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + SLOW_S
        while time.monotonic() < deadline:
            lines = recorded(recording, "transcript")
            if len(lines) >= 3:
                break
            await asyncio.sleep(0.1)
        assert len(recorded(recording, "transcript")) >= 3, "the command did not start speaking"
        process.send_signal(signal.SIGINT)
        out, err = await asyncio.wait_for(asyncio.to_thread(process.communicate), SLOW_S)
        await asyncio.sleep(0.2)
        pages = len(rig.hub)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        await rig.close()
    assert process.returncode == 1, (out, err)
    assert "Traceback" not in out + err
    assert "Stopped with Ctrl+C after 0 of" in out
    assert out.strip().splitlines()[-1] == SIMULATED_LAST
    assert pages == 0


# -------------------------------------------------------------------------- ways of failing


async def test_no_director_at_the_address() -> None:
    port = free_port()
    run = await run_speak(args(f"http://127.0.0.1:{port}"))
    assert run.code == 2
    assert run.out == []
    assert len(run.err) == 1
    assert run.err[0].startswith(f"There is no director at http://127.0.0.1:{port}.")
    assert "python -m director serve" in run.err[0]


@pytest.mark.parametrize(
    ("overrides", "phrase"),
    [
        ({"wpm": 0.0}, "--wpm must be a number of words a minute above 0"),
        ({"qa_wait": -1.0}, "--qa-wait must be a number of seconds"),
        ({"from_slide": "nope"}, '--from "nope": no part of the script is on that slide'),
        ({"from_slide": "why", "to_slide": "hook"}, "comes before --from"),
        ({"qa_only": True, "from_slide": "hook"}, "cannot be combined with --from or --to"),
        ({"url": "ftp://localhost:1"}, "is not an http address"),
        ({"script": "/nonexistent/folder/script.json"}, "does not exist"),
    ],
)
async def test_bad_options_and_scripts_stop_before_anything(overrides: dict[str, Any], phrase: str) -> None:
    values = {"url": f"http://127.0.0.1:{free_port()}", **overrides}
    run = await run_speak(args(**values))
    assert run.code == 2
    assert run.out == []
    assert len(run.err) == 1 and run.err[0].startswith("Cannot speak: ") and phrase in run.err[0], run.err


async def test_script_that_is_not_json(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{ not json", encoding="utf-8")
    run = await run_speak(args(f"http://127.0.0.1:{free_port()}", script=str(bad)))
    assert run.code == 2
    assert "is not valid JSON" in run.err[0]
    assert "Traceback" not in run.text


async def test_a_slide_the_directors_deck_does_not_have(tmp_path: Path) -> None:
    rig, recording = await real_rig(tmp_path, make_settings(**QUIET_SETTINGS))
    try:
        script = write_script(tmp_path, [PARTS[0], {"slide": "no-such-slide", "say": ["hello there"]}])
        run = await run_speak(args(rig.url(""), script=str(script)))
        lines = recorded(recording, "transcript")
    finally:
        await rig.close()
    assert run.code == 2
    assert lines == [], "nothing was spoken"
    assert run.err == [
        'The director\'s deck has no slide "no-such-slide", which part 2 of the script is on. '
        "Start the director with the deck this script was written for, or pass the matching --script."
    ]


async def _tiny_server(routes: web.RouteTableDef) -> TestServer:
    app = web.Application()
    app.add_routes(routes)
    server = TestServer(app, host="127.0.0.1", port=0)
    await server.start_server()
    return server


async def test_something_that_is_not_a_director() -> None:
    routes = web.RouteTableDef()

    @routes.get("/api/health")
    async def health(request: web.Request) -> web.Response:
        return web.Response(status=404, text="no such page")

    server = await _tiny_server(routes)
    port = server.port
    try:
        run = await run_speak(args(f"http://127.0.0.1:{port}"))
    finally:
        await server.close()
    assert run.code == 2
    assert run.err == [
        f"Something answers at http://127.0.0.1:{port}, but it is not a director (status 404). "
        "Start one with `python -m director serve` (add --simulate to run without an API key), "
        "or give its address with --url."
    ]


async def test_a_director_that_refuses_the_websocket() -> None:
    routes = web.RouteTableDef()

    @routes.get("/api/health")
    async def health(request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "jev": "simulated", "model": "simulated", "on_screen": "cover",
                                  "mode": "talk", "paused": False})

    @routes.get("/ws")
    async def ws(request: web.Request) -> web.Response:
        raise web.HTTPForbidden(text="This WebSocket only accepts the director's own pages.")

    server = await _tiny_server(routes)
    port = server.port
    try:
        run = await run_speak(args(f"http://127.0.0.1:{port}"))
    finally:
        await server.close()
    assert run.code == 2
    assert len(run.out) == 1 and SIMULATED_FIRST in run.out[0]
    assert run.err == [
        f"The director at http://127.0.0.1:{port} refused the WebSocket connection (status 403). "
        "Use the address it printed when it started."
    ]


async def test_director_that_goes_away_midway(tmp_path: Path) -> None:
    rig, _ = await real_rig(tmp_path, make_settings(**QUIET_SETTINGS))
    loop = asyncio.get_running_loop()
    try:
        clock = FakeTime()
        script = write_script(tmp_path, PARTS)

        def shut_down() -> None:
            # The director closes every page, as it does when it stops.
            asyncio.run_coroutine_threadsafe(rig.hub.close(), loop).result(SLOW_S)

        clock.at(4, shut_down)
        run = await run_speak(args(rig.url(""), script=str(script)), clock)
    finally:
        await rig.close()
    assert run.code == 1
    assert run.err == [
        f"The director at {rig.url('')} went away while this command was speaking. Start one with "
        "`python -m director serve` (add --simulate to run without an API key), and run this command again."
    ]
    assert any(line.startswith("The director went away after 0 of 2 parts") for line in run.out)
    assert run.out[-1] == SIMULATED_LAST
    assert "Traceback" not in run.text


# --------------------------------------------------------------------------- honest labels


class LiveStandIn(SimulatedJev):
    """The simulated client dressed as a live one, only to see what the command says about a live director."""

    simulated = False  # type: ignore[assignment]


async def test_simulated_label_is_in_the_first_and_last_line_and_no_key_is_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Put together from pieces, so that no secret scanner takes this made-up value for a real key.
    dummy = "made-up-" + "0123456789abcdef" * 2
    monkeypatch.setenv("TYPESAFE_API_KEY", dummy)
    rig, _ = await real_rig(tmp_path, make_settings(**QUIET_SETTINGS))
    try:
        script = write_script(tmp_path, PARTS)
        run = await run_speak(args(rig.url(""), script=str(script)))
    finally:
        await rig.close()
    assert run.code == 0
    assert SIMULATED_FIRST in run.out[0]
    assert run.out[0].startswith(f"Director at {rig.url('')}: SIMULATED answers (word matching), not Jev. ")
    assert "Speaking 2 parts, about" in run.out[0]
    assert run.out[-1] == SIMULATED_LAST
    assert dummy not in run.text and "made-up" not in run.text
    assert not re.search(r"\b[A-Za-z0-9_\-]{32,}\b", run.text), "nothing that looks like a key"


async def test_live_director_is_named_live(tmp_path: Path) -> None:
    deck = load_deck(DECK)
    rig = await start_rig(tmp_path / "site", settings=make_settings(**QUIET_SETTINGS), deck=deck,
                          jev=LiveStandIn(deck))
    try:
        script = write_script(tmp_path, PARTS[:1])
        run = await run_speak(args(rig.url(""), script=str(script)))
    finally:
        await rig.close()
    assert run.code == 0
    assert "Jev is live" in run.out[0] and "SIMULATED" not in run.text
    assert run.out[-1].startswith("These answers came from Jev, live")


# ------------------------------------------------------------------------ two speakers at once


def test_two_speakers_at_once_do_not_count_words_twice() -> None:
    """The stage page's microphone and this command, interleaved. Each is heard once.

    This test found a fault in director/window.py, which kept one utterance in progress for all
    sources: each interim from one source ended the other's unfinished utterance, and that one's
    final then added its words again. Every source has its own utterance in progress now.
    """
    window = Window(Settings().window)
    window.add(TranscriptEvent(text="the price is", final=False, t=1.0, utterance=1, source="chrome"))
    window.add(TranscriptEvent(text="slides are picked", final=False, t=1.5, utterance=1, source="replay"))
    window.add(TranscriptEvent(text="the price is quoted per", final=False, t=2.0, utterance=1, source="chrome"))
    window.add(TranscriptEvent(text="slides are picked live", final=True, t=2.5, utterance=1, source="replay"))
    window.add(TranscriptEvent(text="the price is quoted per million", final=True, t=3.0, utterance=1,
                               source="chrome"))
    heard = window.on_this_slide().split()
    assert sorted(heard) == sorted("the price is quoted per million slides are picked live".split()), heard
