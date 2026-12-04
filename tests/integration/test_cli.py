"""The command line, and the whole director, run as a real process: `python -m director ...`.

These tests start the director the way a presenter does and look at what a presenter would
see: the exit code, the text on the console, the page, the recording. The live path talks to
a small fake TypeSafe server on this computer (tests/integration/cli_kit.py), never to the
real one, and the API key is a made-up one.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
from pathlib import Path
from typing import Any, Iterator

import pytest

import director.__main__ as cli
from tests.integration.cli_kit import (
    DUMMY_KEY,
    REPO,
    FakeTypeSafe,
    Page,
    Serve,
    clean_env,
    free_port,
    http_get,
    run_cli,
    wait_until,
    wait_until_async,
)

DECK = str(REPO / "deck")
STAGE = str(REPO / "stage")

FAST_SETTINGS = """\
[tick]
floor_s = 0.1
timeout_s = 0.5
errors_before_manual = 3
"""
"""Short times, so that timeouts and manual mode are reached in a second or two instead of ten."""

SENTENCES = (
    "today I want to talk about one decision that every product has to take",
    "let us look at how a small model answers many typed questions in one request",
    "the price of a request and the speed of an answer are what make this possible",
    "staying on the slide is the default and a rule has to earn every change",
)

BASE_COMMANDS = ("serve", "check", "replay")
OPTIONAL_COMMANDS = ("rehearse", "measure")


def assert_no_traceback(text: str) -> None:
    """A presenter must never see a Python traceback."""
    assert "Traceback (most recent call last)" not in text, text
    assert 'File "' not in text, text


@pytest.fixture
def fast_settings(tmp_path: Path) -> str:
    """The path of a settings file with short times."""
    path = tmp_path / "fast.toml"
    path.write_text(FAST_SETTINGS, encoding="utf-8")
    return str(path)


@pytest.fixture
def fake() -> Iterator[FakeTypeSafe]:
    """A fake TypeSafe server on this computer, stopped after the test."""
    server = FakeTypeSafe().start()
    try:
        yield server
    finally:
        server.stop()


def live_env(fake: FakeTypeSafe, **extra: str) -> dict[str, str]:
    """An environment with the dummy key, pointed at the fake server."""
    return clean_env(TYPESAFE_API_KEY=DUMMY_KEY, TYPESAFE_BASE_URL=fake.base_url, **extra)


# ---------------------------------------------------------------------------------- help


def test_help_lists_the_commands() -> None:
    done = run_cli(["--help"])
    assert done.code == 0
    assert done.err == ""
    for command in BASE_COMMANDS:
        assert command in done.out
    assert "usage: python -m director" in done.out


@pytest.mark.parametrize("command", BASE_COMMANDS)
def test_help_of_each_command(command: str) -> None:
    done = run_cli([command, "--help"])
    assert done.code == 0
    assert done.err == ""
    assert f"usage: python -m director {command}" in done.out
    assert "--deck" in done.out and "--settings" in done.out
    if command == "serve":
        for option in ("--port", "--host", "--simulate", "--record", "--no-record", "--stage", "--notes"):
            assert option in done.out
    if command == "replay":
        assert "recording" in done.out


@pytest.mark.parametrize("command", OPTIONAL_COMMANDS)
def test_optional_commands_are_listed_exactly_when_their_module_is_present(command: str) -> None:
    """`rehearse` and `measure` live in their own modules. Present: listed and with help. Absent: unknown."""
    present = (REPO / "director" / f"{command}.py").is_file()
    listing = run_cli(["--help"])
    assert listing.code == 0
    done = run_cli([command, "--help"])
    assert_no_traceback(done.text)
    if present:
        assert done.code == 0, done.text
        assert f"usage: python -m director {command}" in done.out
        assert command in listing.out
    else:
        assert done.code == 2
        assert "invalid choice" in done.err


def test_an_unknown_command_exits_with_2() -> None:
    done = run_cli(["nonsense"])
    assert done.code == 2
    assert done.out == ""
    assert "nonsense" in done.err
    assert "serve" in done.err and "check" in done.err and "replay" in done.err
    assert_no_traceback(done.err)


def test_no_command_at_all_exits_with_2_and_shows_the_usage() -> None:
    done = run_cli([])
    assert done.code == 2
    assert "usage: python -m director" in done.err
    assert_no_traceback(done.err)


def test_an_unknown_option_exits_with_2() -> None:
    done = run_cli(["check", "--no-such-option"])
    assert done.code == 2
    assert "--no-such-option" in done.err
    assert_no_traceback(done.err)


@pytest.mark.parametrize("port", ["notanumber", "", "8765.5"])
def test_a_port_that_is_not_a_number_exits_with_2(port: str) -> None:
    done = run_cli(["serve", "--simulate", "--no-record", "--port", port])
    assert done.code == 2
    assert "--port" in done.err
    assert_no_traceback(done.err)


# --------------------------------------------------------------------------------- check


def test_check_on_the_real_deck() -> None:
    done = run_cli(["check"])
    assert done.code == 0, done.text
    assert_no_traceback(done.text)
    lines = done.out.splitlines()
    slides = [line for line in lines if line.startswith("Slides:")]
    assert len(slides) == 1 and slides[0].split()[1] == "65", done.out
    points = [line for line in lines if line.startswith("Talking points:")]
    assert len(points) == 1 and points[0].split()[2] == "189", done.out
    ticks = [line for line in lines if line.startswith("One tick,")]
    assert len(ticks) == 2, done.out
    assert "talk" in ticks[0] and "qa" in ticks[1]
    for line in ticks:
        words = line.split()
        count = int(words[words.index("questions,") - 1])
        assert 1 <= count <= 255, line
        assert "input tokens" in line and "(estimated)" in line
    assert "The deck and the settings are valid." in done.out


def test_check_asks_more_in_qa_mode_than_in_talk_mode() -> None:
    """Q&A mode adds a question per prepared block, so its request must be the larger one."""
    done = run_cli(["check"])
    counts = {}
    for line in done.out.splitlines():
        if line.startswith("One tick,"):
            words = line.split()
            counts[words[2]] = int(words[words.index("questions,") - 1])
    assert set(counts) == {"talk", "qa"}
    assert counts["qa"] > counts["talk"]


def _check_estimate(out: str) -> tuple[dict[str, tuple[float, float]], str]:
    """What `check` printed about cost: for each mode the input tokens and the dollars, and the pace line."""
    found: dict[str, tuple[float, float]] = {}
    for line in out.splitlines():
        if line.startswith("One tick,"):
            words = line.split()
            tokens = float(words[words.index("input") - 1].replace(",", ""))
            dollars = next(float(word[1:]) for word in words if word.startswith("$"))
            found[words[2]] = (tokens, dollars)
    (pace,) = [line for line in out.splitlines() if line.startswith("Pace:")]
    return found, pace


@pytest.mark.parametrize(
    ("floor_s", "requests", "pace"),
    [
        # The setting of the repository: 45 minutes are 2,700 seconds, and 2,700 / 0.4 is 6,750.
        (0.4, 6750, "at most one request every 0.4 s (tick.floor_s), so at most 6,750 requests in 45 minutes"),
        (1.0, 2700, "at most one request every 1 s (tick.floor_s), so at most 2,700 requests in 45 minutes"),
        # Without a floor the answers set the pace. `check` has not measured one and takes 0.15 s.
        (0.0, 18000, "about one every 0.15 s, which is what an answer typically takes (tick.floor_s is 0 s), "
                     "so about 18,000 requests in 45 minutes"),
    ],
)
def test_check_estimates_the_cost_at_the_pace_the_loop_keeps(
    tmp_path: Path, floor_s: float, requests: int, pace: str
) -> None:
    """The loop asks whenever the words changed, `tick.floor_s` after the last request at the earliest.

    An earlier estimate assumed one request a second and came out at 40 cents, where the settings
    of the repository allow two and a half requests a second.
    """
    settings = tmp_path / "pace.toml"
    settings.write_text(f"[tick]\nfloor_s = {floor_s}\n", encoding="utf-8")
    done = run_cli(["check", "--settings", str(settings)])
    assert done.code == 0, done.text
    found, line = _check_estimate(done.out)
    assert pace in line, line
    assert "Silence sends nothing" in line
    assert set(found) == {"talk", "qa"}
    for mode, (tokens, dollars) in found.items():
        # The tokens are printed without decimals, so the expected amount is known to within a cent.
        expected = tokens * requests * 0.042 / 1_000_000
        assert dollars == pytest.approx(expected, abs=0.011), f"{mode}: {dollars} printed, {expected:.4f} expected"
    assert "one tick a second" not in done.out
    assert done.out.count("of speech without a pause") == 2


def test_check_estimate_for_the_settings_of_the_repository_is_about_a_dollar() -> None:
    """The numbers the README gives: about $1.49 in talk mode and about $1.81 in Q&A mode."""
    done = run_cli(["check"])
    assert done.code == 0, done.text
    found, line = _check_estimate(done.out)
    assert "6,750 requests in 45 minutes" in line
    assert 1.37 <= found["talk"][1] <= 2.05, found  # 1.97 with the triage, learnings and context slides
    assert 1.65 <= found["qa"][1] <= 2.40, found  # 2.30 with the triage, learnings and context slides


def test_check_does_not_need_a_key_and_does_not_show_one() -> None:
    done = run_cli(["check"], env=clean_env(TYPESAFE_API_KEY=DUMMY_KEY))
    assert done.code == 0
    assert DUMMY_KEY not in done.text


def test_check_with_an_unknown_setting_names_it(tmp_path: Path) -> None:
    settings = tmp_path / "typo.toml"
    settings.write_text("[tick]\nflor_s = 0.2\n", encoding="utf-8")
    done = run_cli(["check", "--settings", str(settings)])
    assert done.code == 2
    assert done.out == ""
    assert "flor_s" in done.err
    assert "floor_s" in done.err, "the message should list the settings that do exist"
    assert_no_traceback(done.err)


def test_check_with_an_unknown_section_names_it(tmp_path: Path) -> None:
    settings = tmp_path / "typo.toml"
    settings.write_text("[tresholds]\nyes_above = 0.8\n", encoding="utf-8")
    done = run_cli(["check", "--settings", str(settings)])
    assert done.code == 2
    assert "tresholds" in done.err
    assert_no_traceback(done.err)


def test_check_with_settings_that_are_not_toml_is_a_plain_message(tmp_path: Path) -> None:
    settings = tmp_path / "broken.toml"
    settings.write_text("[tick\nfloor_s = = 3\n", encoding="utf-8")
    done = run_cli(["check", "--settings", str(settings)])
    assert done.code == 2
    assert "broken.toml" in done.err
    assert_no_traceback(done.err)


def test_check_with_a_value_out_of_range_is_a_plain_message(tmp_path: Path) -> None:
    settings = tmp_path / "range.toml"
    settings.write_text("[thresholds]\nyes_above = 7.0\n", encoding="utf-8")
    done = run_cli(["check", "--settings", str(settings)])
    assert done.code == 2
    assert "yes_above" in done.err
    assert_no_traceback(done.err)


def test_check_with_a_settings_file_that_does_not_exist_names_the_file(tmp_path: Path) -> None:
    missing = tmp_path / "not-there.toml"
    done = run_cli(["check", "--settings", str(missing)])
    assert done.code == 2
    assert "not-there.toml" in done.err
    assert_no_traceback(done.err)
    # The operating system's wording ("[Errno 2] No such file or directory") is not a sentence for a presenter.
    assert "Errno" not in done.err, done.err


def test_check_with_an_empty_deck_folder_says_what_is_missing_and_how_it_is_made(tmp_path: Path) -> None:
    empty = tmp_path / "empty-deck"
    empty.mkdir()
    done = run_cli(["check", "--deck", str(empty)])
    assert done.code == 2
    assert done.out == ""
    assert "slides.json" in done.err and "is missing" in done.err
    assert "tools/build_slides.py" in done.err, "the message should say how slides.json is made"
    assert_no_traceback(done.err)


def test_check_with_a_deck_folder_that_does_not_exist(tmp_path: Path) -> None:
    done = run_cli(["check", "--deck", str(tmp_path / "no-such-folder")])
    assert done.code == 2
    assert "slides.json" in done.err
    assert_no_traceback(done.err)


def test_check_with_a_deck_file_that_is_not_json(tmp_path: Path) -> None:
    deck = tmp_path / "deck"
    deck.mkdir()
    for name in ("slides.json", "talk.json", "blocks.json"):
        shutil.copy(REPO / "deck" / name, deck / name)
    (deck / "talk.json").write_text("{ this is not json", encoding="utf-8")
    done = run_cli(["check", "--deck", str(deck)])
    assert done.code == 2
    assert "talk.json" in done.err
    assert_no_traceback(done.err)


def test_check_reports_a_problem_in_the_block_library_with_exit_code_1(tmp_path: Path) -> None:
    """A deck that loads but would draw a bad composed slide is not valid: the list of problems, and code 1."""
    deck = tmp_path / "deck"
    deck.mkdir()
    for name in ("slides.json", "talk.json", "blocks.json"):
        shutil.copy(REPO / "deck" / name, deck / name)
    library = json.loads((deck / "blocks.json").read_text(encoding="utf-8"))
    library["headlines"][0]["text"] = "A headline that is far too long to fit on one line of a slide"
    (deck / "blocks.json").write_text(json.dumps(library), encoding="utf-8")
    done = run_cli(["check", "--deck", str(deck)])
    assert_no_traceback(done.text)
    assert done.code == 1, done.text
    assert "Problems in the block library:" in done.out
    assert library["headlines"][0]["id"] in done.out
    assert "The deck and the settings are valid." not in done.out


def test_check_uses_settings_toml_of_the_working_folder(tmp_path: Path) -> None:
    """Without --settings, a settings.toml in the folder the command runs in is read, typo and all."""
    (tmp_path / "settings.toml").write_text("[window]\nno_such_key = 1\n", encoding="utf-8")
    done = run_cli(["check", "--deck", DECK], cwd=tmp_path)
    assert done.code == 2
    assert "no_such_key" in done.err
    without = run_cli(["check", "--deck", DECK], cwd=tmp_path / "..")
    assert without.code == 0, without.text


# -------------------------------------------------------------------- serve, simulated


def test_serve_simulated_banner_health_page_and_interrupt(tmp_path: Path) -> None:
    port = free_port()
    with Serve(["--simulate", "--no-record"], port=port, work_dir=tmp_path) as serve:
        health = serve.wait_ready()
        assert health["ok"] is True
        assert health["jev"] == "simulated"
        assert health["model"] == "simulated"
        assert health["ticks"] == 0 and health["failed"] == 0 and health["manual"] is False

        out = serve.out
        assert f"http://localhost:{port}/" in out
        assert "Jev:         SIMULATED, because --simulate was given." in out
        assert "not Jev's answers" in out
        assert "65 slides" in out
        assert "Recording:   off" in out
        assert "Jev:         live" not in out, "a simulated run must not call itself live"

        status, body, headers = http_get(f"{serve.base}/")
        assert status == 200
        assert "<html" in body.lower()
        assert body == (REPO / "stage" / "index.html").read_text(encoding="utf-8")
        assert headers.get("Cache-Control") == "no-cache"

        status, body, _ = http_get(f"{serve.base}/api/deck")
        assert status == 200
        assert isinstance(json.loads(body), dict)

        status, _, _ = http_get(f"{serve.base}/no/such/page")
        assert status == 404

        code, seconds = serve.interrupt()
        assert code == 0, serve.text
        assert seconds < 5.0
        assert_no_traceback(serve.text)
        assert "KeyboardInterrupt" not in serve.text


def test_serve_ends_cleanly_on_the_terminate_signal_too(tmp_path: Path) -> None:
    """Closing the terminal window sends terminate, not interrupt. The recording must still be closed properly."""
    record = tmp_path / "session.jsonl"
    with Serve(["--simulate", "--record", str(record)], port=free_port(), work_dir=tmp_path) as serve:
        serve.wait_ready()
        serve.process.terminate()
        code = serve.wait_end(5.0)
        assert code == 0, serve.text
        assert_no_traceback(serve.text)
    first = json.loads(record.read_text(encoding="utf-8").splitlines()[0])
    assert first["kind"] == "meta"


def test_serve_answers_only_requests_addressed_to_this_computer(tmp_path: Path) -> None:
    """A request that arrives under another host name was aimed here by a hostile page, and is refused."""
    port = free_port()
    with Serve(["--simulate", "--no-record"], port=port, work_dir=tmp_path) as serve:
        serve.wait_ready()
        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
            sock.settimeout(5.0)
            sock.sendall(b"GET /api/health HTTP/1.1\r\nHost: evil.example\r\nConnection: close\r\n\r\n")
            answer = b""
            while chunk := sock.recv(4096):
                answer += chunk
        assert answer.startswith(b"HTTP/1.1 403"), answer[:200]


def test_a_port_that_is_in_use_gives_a_plain_message(tmp_path: Path) -> None:
    port = free_port()
    with Serve(["--simulate", "--no-record"], port=port, work_dir=tmp_path / "first") as first:
        first.wait_ready()
        with Serve(["--simulate", "--no-record"], port=port, work_dir=tmp_path / "second") as second:
            code = second.wait_end(15.0)
            assert code == 2, second.text
            assert_no_traceback(second.text)
            assert f"port {port}" in second.err
            assert "--port" in second.err, "the message should say how to choose another port"
        # The first director is not disturbed by the failed start of the second.
        assert first.process.poll() is None
        health = first.health()
        assert health is not None and health["ok"] is True


def test_a_port_in_use_leaves_no_recording_behind_that_looks_like_a_session(tmp_path: Path) -> None:
    """A director that never listened had no session. Its recording must not be mistaken for one later."""
    port = free_port()
    record = tmp_path / "never-ran.jsonl"
    with Serve(["--simulate", "--no-record"], port=port, work_dir=tmp_path / "first") as first:
        first.wait_ready()
        with Serve(["--simulate", "--record", str(record)], port=port, work_dir=tmp_path / "second") as second:
            assert second.wait_end(15.0) == 2
            assert_no_traceback(second.text)
    if record.exists():
        kinds = [json.loads(line)["kind"] for line in record.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert kinds in ([], ["meta"]), kinds


@pytest.mark.parametrize("port", ["65536", "-1"])
def test_a_port_out_of_range_gives_a_plain_message(port: str, tmp_path: Path) -> None:
    done = run_cli(["serve", "--simulate", "--no-record", f"--port={port}"], timeout=20.0)
    assert_no_traceback(done.text)
    assert done.code == 2, done.text
    assert "port" in done.err.lower()


def test_serve_with_a_missing_stage_folder_says_which_file_is_missing(tmp_path: Path) -> None:
    done = run_cli(["serve", "--simulate", "--no-record", "--stage", str(tmp_path / "no-stage")], timeout=20.0)
    assert done.code == 2
    assert done.out == "", "nothing may look like a start when the director cannot start"
    assert "index.html" in done.err and "missing" in done.err
    assert_no_traceback(done.err)


def test_serve_with_an_empty_deck_folder_does_not_start(tmp_path: Path) -> None:
    empty = tmp_path / "empty-deck"
    empty.mkdir()
    done = run_cli(["serve", "--simulate", "--no-record", "--deck", str(empty)], timeout=20.0)
    assert done.code == 2
    assert done.out == ""
    assert "Cannot start" in done.err and "slides.json" in done.err
    assert_no_traceback(done.err)


def test_serve_with_a_recording_path_that_cannot_be_written(tmp_path: Path) -> None:
    done = run_cli(["serve", "--simulate", "--record", str(tmp_path), "--port", str(free_port())], timeout=20.0)
    assert done.code == 2
    assert done.out == ""
    assert "recording" in done.err and "--no-record" in done.err
    assert_no_traceback(done.err)


def test_serve_with_bad_settings_does_not_start(tmp_path: Path) -> None:
    settings = tmp_path / "typo.toml"
    settings.write_text("[timers]\ncooldown = 4\n", encoding="utf-8")
    done = run_cli(["serve", "--simulate", "--no-record", "--settings", str(settings)], timeout=20.0)
    assert done.code == 2
    assert done.out == ""
    assert "cooldown" in done.err
    assert_no_traceback(done.err)


def test_the_director_listens_on_this_computer_only_unless_told_otherwise() -> None:
    args = cli.build_parser().parse_args(["serve"])
    assert args.host == "127.0.0.1"
    assert args.port == 8765
    assert args.simulate is False and args.no_record is False and args.record is None


# ----------------------------------------------------------- a session over the WebSocket


def _of(messages: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [message for message in messages if message.get("type") == kind]


async def _start(serve: Serve) -> dict[str, Any]:
    """Wait for the director without stopping this test's event loop."""
    return await asyncio.to_thread(serve.wait_ready)


async def _interrupt(serve: Serve) -> tuple[int, float]:
    return await asyncio.to_thread(serve.interrupt)


async def _stop_talking(talker: asyncio.Task[None]) -> None:
    talker.cancel()
    results = await asyncio.gather(talker, return_exceptions=True)
    # A talker that ended by itself failed to send: say so instead of hiding it.
    for result in results:
        if isinstance(result, Exception):
            raise result


async def test_serve_records_a_session_and_replay_reads_it(tmp_path: Path, fast_settings: str) -> None:
    record = tmp_path / "a folder that does not exist yet" / "session.jsonl"
    said = list(SENTENCES) + ["Ünïcödé and émojis 🎤 are words too, said the presenter at the end"]
    with Serve(
        ["--simulate", "--record", str(record), "--settings", fast_settings], port=free_port(), work_dir=tmp_path
    ) as serve:
        await _start(serve)
        assert f"Recording:   {record}" in serve.out
        async with Page(serve) as page:
            hello = await page.wait_for(lambda m: _of(m, "hello"), timeout=10.0, what="the hello message")
            assert hello[0]["jev"] == "simulated"
            assert hello[0]["model"] == "simulated"
            assert len(hello[0]["slides"]) == 65
            for sentence in said:
                await page.say(sentence)
                await asyncio.sleep(0.2)
            ticks = await page.wait_for(
                lambda m: len(_of(m, "tick")) >= 2 and _of(m, "tick"), timeout=15.0, what="two tick messages"
            )
            assert all(tick["simulated"] is True for tick in ticks), "simulated answers must be labelled"
            assert all(tick["error"] == "" for tick in ticks)
            numbers = [tick["n"] for tick in ticks]
            assert numbers == sorted(set(numbers)), "tick numbers must go up without repeats"
        code, seconds = await _interrupt(serve)
        assert code == 0, serve.text
        assert seconds < 5.0
        assert_no_traceback(serve.text)

    lines = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["kind"] == "meta"
    assert lines[0]["jev"] == "simulated"
    assert lines[0]["model"] == "simulated"
    assert len(lines[0]["slides"]) == 65
    assert lines[0]["settings"]["tick"]["floor_s"] == 0.1, "the recording must hold the settings the session ran with"
    kinds = [line["kind"] for line in lines]
    assert kinds.count("meta") == 1
    transcripts = [line for line in lines if line["kind"] == "transcript"]
    assert [line["text"] for line in transcripts] == said
    assert all(line["source"] == "typed" and line["final"] is True for line in transcripts)
    recorded_ticks = [line for line in lines if line["kind"] == "tick"]
    assert len(recorded_ticks) >= 2
    assert all(line["simulated"] is True for line in recorded_ticks)
    times = [line["t"] for line in lines]
    assert times == sorted(times), "the lines of a recording are in the order of the director's clock"

    done = run_cli(["replay", str(record)])
    assert done.code == 0, done.text
    assert_no_traceback(done.text)
    assert "Rules replay" in done.out
    assert "simulated" in done.out, "a replay of simulated answers must say that they are not Jev's"
    assert "replayed" in done.out
    assert "Every decision came out the same as in the recording." in done.out

    # With other settings the replay still runs, and says which settings differ.
    other = tmp_path / "other.toml"
    other.write_text("[thresholds]\nnext_started = 0.8\n", encoding="utf-8")
    again = run_cli(["replay", str(record), "--settings", str(other)])
    assert again.code == 0, again.text
    assert_no_traceback(again.text)
    assert "next_started" in again.out


async def test_interrupt_with_a_page_connected_ends_within_5_seconds(tmp_path: Path) -> None:
    """During a talk the page is always connected. Ctrl+C must still end the director at once."""
    with Serve(["--simulate", "--no-record"], port=free_port(), work_dir=tmp_path) as serve:
        await _start(serve)
        async with Page(serve) as page:
            await page.wait_for(lambda m: _of(m, "hello"), timeout=10.0, what="the hello message")
            code, seconds = await _interrupt(serve)
            assert code == 0, serve.text
            assert seconds < 5.0
            assert_no_traceback(serve.text)
            await wait_until_async(lambda: page.closed_by_director, timeout=5.0, what="the page to be told to close")


async def test_the_director_survives_messages_that_make_no_sense(tmp_path: Path, fast_settings: str) -> None:
    """Broken, unknown, repeated, out-of-order and very long messages are ignored, and the talk goes on."""
    with Serve(["--simulate", "--no-record", "--settings", fast_settings], port=free_port(), work_dir=tmp_path) as serve:
        await _start(serve)
        # No hello first: a page that speaks before it greets is still heard.
        async with Page(serve, hello=False) as page:
            for raw in (
                "",
                "this is not json",
                "[]",
                "null",
                '{"type": "no-such-type"}',
                '{"type": "transcript"}',
                '{"type": "transcript", "text": 5, "final": true, "utterance": 1, "source": "typed"}',
                '{"type": "transcript", "text": "x", "final": "yes", "utterance": 1, "source": "typed"}',
                '{"type": "transcript", "text": "x", "final": true, "utterance": 1, "source": "telepathy"}',
                '{"type": "key", "action": "explode", "slide": "cover"}',
                '{"type": "key", "action": "goto", "slide": "no-such-slide"}',
                '{"type": "mode", "mode": "party"}',
                '{"type": "pause", "paused": 1}',
                '{"type": "accept_composed"}',
                '{"type": "dismiss_composed"}',
                json.dumps({"type": "transcript", "text": "word " * 5000, "final": True, "utterance": 2, "source": "typed"}),
            ):
                await page.send_raw(raw)
            await page.send({"type": "hello", "page": "stage"})
            await page.send({"type": "hello", "page": "stage"})
            hellos = await page.wait_for(
                lambda m: len(_of(m, "hello")) >= 2 and _of(m, "hello"), timeout=10.0, what="an answer to each hello"
            )
            assert len(hellos) == 2
            # The same words twice, then words in a language with other letters, then plain talk.
            for _ in range(2):
                await page.send(
                    {"type": "transcript", "text": SENTENCES[0], "final": True, "utterance": 7, "source": "typed"}
                )
            await page.say("größere Entscheidungen brauchen 日本語 und مرحبا und ein paar Wörter mehr 🎤")
            await page.say(SENTENCES[1])
            ticks = await page.wait_for(lambda m: _of(m, "tick"), timeout=15.0, what="a tick after the nonsense")
            assert ticks[0]["simulated"] is True
            assert ticks[0]["error"] == ""
            assert ticks[0]["on_screen"] == "cover"
        health = serve.health()
        assert health is not None and health["ok"] is True
        assert health["failed"] == 0
        assert health["ticks"] >= 1
        assert serve.process.poll() is None
        code, _ = await _interrupt(serve)
        assert code == 0
        assert_no_traceback(serve.text)


async def test_a_key_press_reaches_every_page(tmp_path: Path) -> None:
    with Serve(["--simulate", "--no-record"], port=free_port(), work_dir=tmp_path) as serve:
        await _start(serve)
        async with Page(serve) as presenter, Page(serve) as monitor:
            hello = await presenter.wait_for(lambda m: _of(m, "hello"), timeout=10.0, what="the hello message")
            await monitor.wait_for(lambda m: _of(m, "hello"), timeout=10.0, what="the second hello message")
            second = hello[0]["slides"][1]["id"]
            await presenter.send({"type": "key", "action": "next", "slide": second})
            for page in (presenter, monitor):
                shows = await page.wait_for(
                    lambda m: [s for s in _of(m, "show") if s["cause"] == "key"], timeout=10.0, what="the show message"
                )
                assert shows[0]["slide"] == second
            health = serve.health()
            assert health is not None and health["on_screen"] == second and health["pages"] == 2
        code, _ = await _interrupt(serve)
        assert code == 0


# ------------------------------------------------------------- the live path, over real HTTP


async def test_live_requests_reach_typesafe_one_at_a_time(tmp_path: Path, fake: FakeTypeSafe, fast_settings: str) -> None:
    with Serve(["--no-record", "--settings", fast_settings], port=free_port(), work_dir=tmp_path, env=live_env(fake)) as serve:
        health = await _start(serve)
        assert health["jev"] == "live"
        assert health["model"] == "jev-latest"
        assert "Jev:         live, model jev-latest" in serve.out
        assert "SIMULATED" not in serve.text
        assert fake.count() == 0, "nothing may be sent to TypeSafe before anyone has spoken"

        async with Page(serve) as page:
            hello = await page.wait_for(lambda m: _of(m, "hello"), timeout=10.0, what="the hello message")
            assert hello[0]["jev"] == "live"
            assert hello[0]["model"] == "jev-latest"
            talker = asyncio.create_task(page.keep_talking(SENTENCES))
            try:
                await wait_until_async(lambda: fake.count("ok") >= 5, timeout=20.0, what="five requests at the fake")
                ticks = await page.wait_for(
                    lambda m: len(_of(m, "tick")) >= 4 and _of(m, "tick"), timeout=20.0, what="four tick messages"
                )
            finally:
                await _stop_talking(talker)
        after = serve.health()
        code, _ = await _interrupt(serve)
        assert code == 0, serve.text
        assert_no_traceback(serve.text)

    requests = list(fake.received)
    assert all(request.mode == "ok" for request in requests), [request.mode for request in requests]
    for request in requests:
        assert request.path == "/v1/systemone"
        assert request.headers["Authorization"] == f"Bearer {DUMMY_KEY}"
        assert request.headers["Content-Type"].startswith("application/json")
        assert isinstance(request.body, dict), "the body must be JSON"
        assert request.body["model"] == "jev-latest"
        assert isinstance(request.body["state"], dict) and request.body["state"]
        assert "number" in json.dumps(request.body["state"]), "the state must hold what was just said"
        questions = request.body["questions"]
        assert isinstance(questions, dict) and len(questions) >= 10
        assert {question["type"] for question in questions.values()} <= {"noul", "choice", "score"}
        assert all(question.get("instructions") for question in questions.values())
    assert fake.most_at_once == 1, "the director must never have two requests under way at once"

    asked = {request.answers for request in requests}
    tokens = {request.input_tokens for request in requests}
    for tick in ticks:
        assert tick["simulated"] is False
        assert tick["error"] == ""
        assert tick["questions"] in asked
        assert tick["input_tokens"] in tokens, "the token count on screen must be the one TypeSafe reported"
        assert tick["latency_ms"] >= fake.delay_s * 1000 * 0.9
        assert tick["answers"] is not None
        assert tick["decision"]["action"] == "stay", "answers of 0.1 to everything can never change the slide"
        assert tick["on_screen"] == "cover"
    assert after is not None
    assert after["ticks"] >= 4 and after["failed"] == 0 and after["manual"] is False
    assert after["input_tokens"] > 0
    assert after["on_screen"] == "cover"


async def _serve_live_and_talk(serve: Serve, fake: FakeTypeSafe) -> None:
    """Start a live director, talk until the fake has answered five requests, and stop it cleanly."""
    await _start(serve)
    async with Page(serve) as page:
        await page.wait_for(lambda m: _of(m, "hello"), timeout=10.0, what="the hello message")
        talker = asyncio.create_task(page.keep_talking(SENTENCES))
        try:
            await wait_until_async(lambda: fake.count("ok") >= 5, timeout=20.0, what="five requests at the fake")
        finally:
            await _stop_talking(talker)
    code, _ = await _interrupt(serve)
    assert code == 0, serve.text


async def test_live_requests_do_not_fill_the_terminal(tmp_path: Path, fake: FakeTypeSafe, fast_settings: str) -> None:
    """With a live key the SDK logs every request. The presenter's terminal must not get a line per tick."""
    with Serve(["--no-record", "--settings", fast_settings], port=free_port(), work_dir=tmp_path, env=live_env(fake)) as serve:
        await _serve_live_and_talk(serve, fake)
        assert fake.count("ok") >= 5
        assert "systemone" not in serve.text, serve.text
        assert "typesafe_sdk" not in serve.text, serve.text
        # The lines the presenter does need are still there.
        assert "Jev:         live, model jev-latest" in serve.out
        assert_no_traceback(serve.text)


async def test_verbose_shows_every_live_request(tmp_path: Path, fake: FakeTypeSafe, fast_settings: str) -> None:
    """--verbose is how to see the request lines again. It also proves the test above can fail."""
    with Serve(
        ["--no-record", "--settings", fast_settings],
        port=free_port(),
        work_dir=tmp_path,
        env=live_env(fake),
        before=["--verbose"],
    ) as serve:
        await _serve_live_and_talk(serve, fake)
        assert "systemone" in serve.text, serve.text
        assert DUMMY_KEY not in serve.text, "not even --verbose may print the key"


async def test_live_errors_lead_to_manual_mode_and_back(tmp_path: Path, fake: FakeTypeSafe, fast_settings: str) -> None:
    """TypeSafe answers 429, then 500, then not at all. The director stays up, says so, and recovers."""

    def errors(messages: list[dict[str, Any]], start: str) -> list[dict[str, Any]]:
        return [tick for tick in _of(messages, "tick") if tick["error"].startswith(start)]

    with Serve(["--no-record", "--settings", fast_settings], port=free_port(), work_dir=tmp_path, env=live_env(fake)) as serve:
        await _start(serve)
        async with Page(serve) as page:
            talker = asyncio.create_task(page.keep_talking(SENTENCES))
            try:
                good = await page.wait_for(lambda m: _of(m, "tick"), timeout=20.0, what="a first good tick")
                assert good[0]["error"] == "" and good[0]["simulated"] is False

                fake.set_mode("429")
                limited = await page.wait_for(lambda m: errors(m, "rate_limit"), timeout=15.0, what="a rate limit tick")
                assert "429" in limited[0]["error"]
                assert limited[0]["answers"] is None
                assert limited[0]["simulated"] is False
                assert limited[0]["decision"]["action"] == "stay"

                fake.set_mode("500")
                broken = await page.wait_for(lambda m: errors(m, "http"), timeout=15.0, what="a server error tick")
                assert "500" in broken[0]["error"]
                assert broken[0]["decision"]["action"] == "stay"

                fake.set_mode("hang")
                late = await page.wait_for(lambda m: errors(m, "timeout"), timeout=15.0, what="a timeout tick")
                assert "0.5 seconds" in late[0]["error"]
                assert late[0]["latency_ms"] is None

                manual = await page.wait_for(
                    lambda m: [s for s in _of(m, "status") if s["state"] == "manual"], timeout=15.0, what="manual mode"
                )
                assert manual[0]["errors"] >= 3
                assert "arrow keys" in manual[0]["detail"]
                during = serve.health()
                assert during is not None, "the director must keep answering while TypeSafe does not"
                assert during["manual"] is True
                assert during["failed"] >= 3
                assert serve.process.poll() is None
                failed_ticks = [tick for tick in page.of("tick") if tick["error"]]
                assert all(DUMMY_KEY not in json.dumps(tick) for tick in failed_ticks)
                assert all("the fake answers" not in tick["error"] for tick in failed_ticks), (
                    "nothing from an error reply may be shown on the page"
                )

                before = len(page.messages)
                fake.set_mode("ok")
                back = await page.wait_for(
                    lambda m: [s for s in _of(m[before:], "status") if s["state"] == "ok"], timeout=15.0, what="recovery"
                )
                assert back[0]["errors"] == 0
                recovered = await page.wait_for(
                    lambda m: [t for t in _of(m[before:], "tick") if t["error"] == ""], timeout=15.0, what="a good tick"
                )
                assert recovered[0]["answers"] is not None
                assert recovered[0]["simulated"] is False
            finally:
                await _stop_talking(talker)
        after = serve.health()
        assert after is not None
        assert after["manual"] is False
        assert after["ticks"] >= 2
        assert after["on_screen"] == "cover", "no failure may change the slide"
        code, _ = await _interrupt(serve)
        assert code == 0, serve.text
        assert_no_traceback(serve.text)

    assert fake.count("429") >= 1 and fake.count("500") >= 1 and fake.count("hang") >= 1
    assert fake.most_at_once == 1
    assert all(request.headers["Authorization"] == f"Bearer {DUMMY_KEY}" for request in fake.received)


async def test_live_with_a_key_typesafe_refuses_says_so_on_the_page(
    tmp_path: Path, fake: FakeTypeSafe, fast_settings: str
) -> None:
    """A wrong key is the likeliest failure on the day. The page must name it, not just say "error"."""
    fake.set_mode("401")
    with Serve(["--no-record", "--settings", fast_settings], port=free_port(), work_dir=tmp_path, env=live_env(fake)) as serve:
        await _start(serve)
        async with Page(serve) as page:
            talker = asyncio.create_task(page.keep_talking(SENTENCES))
            try:
                ticks = await page.wait_for(lambda m: _of(m, "tick"), timeout=20.0, what="a tick")
            finally:
                await _stop_talking(talker)
            assert ticks[0]["error"].startswith("auth")
            assert "API key" in ticks[0]["error"]
            assert DUMMY_KEY not in json.dumps(page.messages)
        code, _ = await _interrupt(serve)
        assert code == 0
        assert DUMMY_KEY not in serve.text


async def test_simulate_wins_over_a_key_and_sends_nothing(tmp_path: Path, fake: FakeTypeSafe, fast_settings: str) -> None:
    with Serve(
        ["--simulate", "--no-record", "--settings", fast_settings], port=free_port(), work_dir=tmp_path, env=live_env(fake)
    ) as serve:
        health = await _start(serve)
        assert health["jev"] == "simulated"
        assert "SIMULATED" in serve.out
        assert "Jev:         live" not in serve.out
        async with Page(serve) as page:
            hello = await page.wait_for(lambda m: _of(m, "hello"), timeout=10.0, what="the hello message")
            assert hello[0]["jev"] == "simulated"
            talker = asyncio.create_task(page.keep_talking(SENTENCES))
            try:
                ticks = await page.wait_for(
                    lambda m: len(_of(m, "tick")) >= 3 and _of(m, "tick"), timeout=20.0, what="three tick messages"
                )
            finally:
                await _stop_talking(talker)
            assert all(tick["simulated"] is True for tick in ticks)
        code, _ = await _interrupt(serve)
        assert code == 0
        assert DUMMY_KEY not in serve.text
    assert fake.count() == 0, "with --simulate nothing at all may be sent to TypeSafe"


# ------------------------------------------------------------------------------- .env


OTHER_KEY = "other-key-from-the-env-file-5d1e88"


async def test_a_key_in_the_env_file_of_the_working_folder_is_used_and_never_shown(
    tmp_path: Path, fake: FakeTypeSafe, fast_settings: str
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / ".env").write_text(
        "# the key for the talk\n"
        "\n"
        f'export TYPESAFE_API_KEY="{DUMMY_KEY}"\n'
        "   # an indented comment\n"
        f"TYPESAFE_BASE_URL='{fake.base_url}'\n"
        "a line without an equals sign\n",
        encoding="utf-8",
    )
    with Serve(
        ["--deck", DECK, "--stage", STAGE, "--settings", fast_settings],
        port=free_port(),
        work_dir=tmp_path / "logs",
        cwd=work,
        env=clean_env(),
    ) as serve:
        health = await _start(serve)
        assert health["jev"] == "live", serve.text
        assert "Jev:         live" in serve.out
        assert "Recording:   recordings" in serve.out
        async with Page(serve) as page:
            talker = asyncio.create_task(page.keep_talking(SENTENCES))
            try:
                await wait_until_async(lambda: fake.count("ok") >= 2, timeout=20.0, what="two requests at the fake")
                await page.wait_for(lambda m: _of(m, "tick"), timeout=20.0, what="a tick message")
            finally:
                await _stop_talking(talker)
            assert DUMMY_KEY not in json.dumps(page.messages)
        for path in ("/api/health", "/api/deck", "/"):
            assert DUMMY_KEY not in http_get(serve.base + path)[1]
        code, _ = await _interrupt(serve)
        assert code == 0, serve.text
        assert DUMMY_KEY not in serve.text
        assert_no_traceback(serve.text)

    assert all(request.headers["Authorization"] == f"Bearer {DUMMY_KEY}" for request in fake.received)
    recordings = list((work / "recordings").glob("*.jsonl"))
    assert len(recordings) == 1, "the default recording goes to recordings/<time>.jsonl in the working folder"
    text = recordings[0].read_text(encoding="utf-8")
    assert DUMMY_KEY not in text
    assert fake.base_url not in text
    lines = [json.loads(line) for line in text.splitlines()]
    assert lines[0]["kind"] == "meta" and lines[0]["jev"] == "live" and lines[0]["model"] == "jev-latest"
    assert any(line["kind"] == "tick" and line["simulated"] is False for line in lines)


async def test_a_variable_that_is_already_set_wins_over_the_env_file(
    tmp_path: Path, fake: FakeTypeSafe, fast_settings: str
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / ".env").write_text(f"TYPESAFE_API_KEY={OTHER_KEY}\nTYPESAFE_BASE_URL=http://127.0.0.1:9/\n", encoding="utf-8")
    with Serve(
        ["--deck", DECK, "--stage", STAGE, "--settings", fast_settings, "--no-record"],
        port=free_port(),
        work_dir=tmp_path / "logs",
        cwd=work,
        env=live_env(fake),
    ) as serve:
        await _start(serve)
        async with Page(serve) as page:
            talker = asyncio.create_task(page.keep_talking(SENTENCES))
            try:
                await wait_until_async(lambda: fake.count("ok") >= 1, timeout=20.0, what="a request at the fake")
            finally:
                await _stop_talking(talker)
        code, _ = await _interrupt(serve)
        assert code == 0
        assert OTHER_KEY not in serve.text and DUMMY_KEY not in serve.text
    assert fake.received[0].headers["Authorization"] == f"Bearer {DUMMY_KEY}"
    assert not (work / "recordings").exists(), "--no-record must not leave a recordings folder behind"


def test_an_env_file_without_a_key_means_simulated(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / ".env").write_text("# nothing here yet\n\nTYPESAFE_API_KEY=\n", encoding="utf-8")
    with Serve(
        ["--deck", DECK, "--stage", STAGE, "--no-record"], port=free_port(), work_dir=tmp_path / "logs", cwd=work
    ) as serve:
        health = serve.wait_ready()
        assert health["jev"] == "simulated"
        assert "Jev:         SIMULATED, because no API key was found. " in serve.out
        assert "Its line 3 has TYPESAFE_API_KEY= with no key after the equals sign." in serve.out
        assert "nothing here yet" not in serve.text
        code, _ = serve.interrupt()
        assert code == 0


def test_serve_says_what_is_wrong_with_an_env_file_that_holds_the_key_alone_and_shows_none_of_it(tmp_path: Path) -> None:
    """The mistake that is easiest to make: the key pasted into `.env` without the name in front."""
    work = tmp_path / "work"
    work.mkdir()
    mark = "-".join(["made", "up", "mark"] * 5)
    (work / ".env").write_text(f"{mark}\n", encoding="utf-8")
    with Serve(
        ["--deck", DECK, "--stage", STAGE, "--no-record"], port=free_port(), work_dir=tmp_path / "logs", cwd=work
    ) as serve:
        health = serve.wait_ready()
        assert health["jev"] == "simulated"
        out = serve.out
        assert "Jev:         SIMULATED, because no API key was found. The environment variable TYPESAFE_API_KEY is not set." in out
        assert "was read, and no line in it starts with TYPESAFE_API_KEY=." in out
        assert "Line 1 does not start with a name and an equals sign." in out
        assert "write TYPESAFE_API_KEY= directly in front of it, on the same line." in out
        assert "mark" not in serve.text, "no part of the file may be shown"
        code, _ = serve.interrupt()
        assert code == 0


def test_serve_without_a_key_and_without_an_env_file_says_that_there_is_none(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    with Serve(
        ["--deck", DECK, "--stage", STAGE, "--no-record"], port=free_port(), work_dir=tmp_path / "logs", cwd=work
    ) as serve:
        serve.wait_ready()
        assert "Jev:         SIMULATED, because no API key was found. The environment variable TYPESAFE_API_KEY is not set." in serve.out
        assert "There is no file named .env in this folder (" in serve.out
        code, _ = serve.interrupt()
        assert code == 0


def test_an_env_file_that_is_not_utf8_does_not_show_a_traceback(tmp_path: Path) -> None:
    """Windows tools write UTF-16. Whatever the director does with such a file, it must say it in plain words."""
    work = tmp_path / "work"
    work.mkdir()
    (work / ".env").write_bytes("TYPESAFE_API_KEY=abc\n".encode("utf-16"))
    with Serve(
        ["--deck", DECK, "--stage", STAGE, "--no-record", "--simulate"],
        port=free_port(),
        work_dir=tmp_path / "logs",
        cwd=work,
    ) as serve:
        wait_until(
            lambda: serve.process.poll() is not None or serve.health(),
            timeout=20.0,
            what="the director to start or to end",
        )
        assert_no_traceback(serve.text)
        if serve.process.poll() is not None:
            assert serve.process.returncode == 2
            assert ".env" in serve.err


@pytest.fixture
def env_names(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Names that `load_env_file` may set in a test, removed now and put back to what they were afterwards."""
    names = [f"JEVACATION_TEST_{letter}" for letter in "ABCDEFGH"]
    for name in names:
        monkeypatch.setenv(name, "placeholder")  # registers the name, so that the test's change is undone
        monkeypatch.delenv(name)
    return names


def test_load_env_file_reads_quotes_export_comments_and_blank_lines(
    tmp_path: Path, env_names: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    a, b, c, d, e, f, g, h = env_names
    path = tmp_path / ".env"
    path.write_text(
        "# a comment\n"
        "\n"
        f'{a}="double quoted"\n'
        f"{b}='single quoted'\n"
        f"export {c}=after export\n"
        f"   {d} =  spaces around  \n"
        f"{e}=a=b=c\n"
        f"{f}=\n"
        f"#{g}=commented out\n"
        "no equals sign here\n"
        f"{h}=Ünïcödé 🎤\r\n",
        encoding="utf-8",
    )
    names = cli.load_env_file(path)
    assert names == [a, b, c, d, e, f, h]
    assert os.environ[a] == "double quoted"
    assert os.environ[b] == "single quoted"
    assert os.environ[c] == "after export"
    assert os.environ[d] == "spaces around"
    assert os.environ[e] == "a=b=c"
    assert os.environ[f] == ""
    assert g not in os.environ
    assert os.environ[h] == "Ünïcödé 🎤"
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err == "", "reading the file must print nothing, least of all a value"


def test_load_env_file_keeps_a_variable_that_is_already_set(
    tmp_path: Path, env_names: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = env_names[:2]
    monkeypatch.setenv(a, "from the environment")
    path = tmp_path / ".env"
    path.write_text(f"{a}=from the file\n{b}=new\n", encoding="utf-8")
    assert cli.load_env_file(path) == [b]
    assert os.environ[a] == "from the environment"
    assert os.environ[b] == "new"
    # Reading the same file again changes nothing and sets nothing.
    assert cli.load_env_file(path) == []
    assert os.environ[b] == "new"


def test_load_env_file_edge_cases(tmp_path: Path, env_names: list[str]) -> None:
    a, b, c, d = env_names[:4]
    assert cli.load_env_file(tmp_path / "no-such-file") == []
    assert cli.load_env_file(tmp_path) == [], "a folder is not a file"
    empty = tmp_path / "empty.env"
    empty.write_text("", encoding="utf-8")
    assert cli.load_env_file(empty) == []
    path = tmp_path / ".env"
    long_value = "k" * 100_000
    path.write_text(
        f'{a}="\n'  # one quote character alone is a value, not an empty pair of quotes
        f"{b}=\"mismatched'\n"
        f"{c}={long_value}\n"
        "=no name\n"
        f"export    {d}='x'\n",
        encoding="utf-8",
    )
    assert cli.load_env_file(path) == [a, b, c, d]
    assert os.environ[a] == '"'
    assert os.environ[b] == "\"mismatched'"
    assert os.environ[c] == long_value
    assert os.environ[d] == "x"
    assert "" not in os.environ


def test_load_env_file_reads_a_file_that_starts_with_a_byte_order_mark(tmp_path: Path, env_names: list[str]) -> None:
    """Notepad and some editors put a byte order mark first. The first variable of the file must still be found."""
    a = env_names[0]
    path = tmp_path / ".env"
    path.write_bytes(b"\xef\xbb\xbf" + f"{a}=value\n".encode("utf-8"))
    assert cli.load_env_file(path) == [a]
    assert os.environ[a] == "value"


def test_a_blank_variable_in_the_environment_does_not_hide_the_value_in_the_file(
    tmp_path: Path, env_names: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty TYPESAFE_API_KEY left over in a shell must not win over the key in the file."""
    a, b, c = env_names[:3]
    monkeypatch.setenv(a, "")
    monkeypatch.setenv(b, "   ")
    monkeypatch.setenv(c, "  ")
    path = tmp_path / ".env"
    path.write_text(f"{a}=from the file\n{b}=also from the file\n{c}=\n", encoding="utf-8")
    assert cli.load_env_file(path) == [a, b], "a blank value in the file replaces nothing"
    assert os.environ[a] == "from the file" and os.environ[b] == "also from the file" and os.environ[c] == "  "
    assert cli.load_env_file(path) == []


MARK = "-".join(["made", "up", "mark"] * 5)
"""Stands for a key in a `.env` file. It is built from pieces, and no message may ever hold it."""


def test_a_line_that_is_not_a_variable_never_becomes_a_name_in_the_environment(tmp_path: Path, env_names: list[str]) -> None:
    """A key written alone on a line can hold equals signs. What stands before them is not a name."""
    a = env_names[0]
    path = tmp_path / ".env"
    path.write_text(f"{MARK}==\n{MARK}=x\n1{a}=x\n{a}.b=x\n{a} b=x\n\u200b{a}=x\n{a}=kept\n", encoding="utf-8")
    assert cli.load_env_file(path) == [a]
    assert os.environ[a] == "kept"
    assert not [name for name in os.environ if MARK in name or (a in name and name != a)]


@pytest.fixture
def key_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """No key in the environment, and whatever a test's `.env` file sets under these names is undone afterwards."""
    for name in (cli.KEY_NAME, cli.KEY_NAME.lower(), "ANOTHER_NAME_IN_A_TEST", "ONE_MORE_NAME_IN_A_TEST"):
        monkeypatch.setenv(name, "placeholder")
        monkeypatch.delenv(name)


KEY = "TYPESAFE_API_KEY"
NOT_SET = f"The environment variable {KEY} is not set. "
NO_LINE = f"was read, and no line in it starts with {KEY}=. "
IN_FRONT = f"write {KEY}= directly in front of it, on the same line. "
NOT_SHOWN = "No part of the file is shown here."

REASONS: list[tuple[str, str, list[str]]] = [
    (
        "the key alone",
        f"{MARK}\n",
        [NOT_SET, NO_LINE + "Line 1 does not start with a name and an equals sign. If that line is the key, " + IN_FRONT + NOT_SHOWN],
    ),
    (
        "the key alone, and it ends in equals signs",
        f"{MARK}==\n",
        [NO_LINE + "Line 1 does not start with a name and an equals sign. If that line is the key, " + IN_FRONT + NOT_SHOWN],
    ),
    (
        "a colon instead of the equals sign",
        f"{KEY}: {MARK}\n",
        [NO_LINE + "Line 1 starts with that name, but no equals sign follows it. " + NOT_SHOWN],
    ),
    (
        "a space instead of the equals sign, in small letters",
        f"export {KEY.lower()} {MARK}\n",
        [NO_LINE + "Line 1 starts with that name, but no equals sign follows it. " + NOT_SHOWN],
    ),
    (
        "the name on one line and the key on the next",
        f"\n# the key\n{KEY}\n{MARK}\n",
        [
            NO_LINE + "Line 3 starts with that name, but no equals sign follows it. "
            "Line 4 does not start with a name and an equals sign. If that line is the key, " + IN_FRONT + NOT_SHOWN
        ],
    ),
    (
        "another name",
        f"ANOTHER_NAME_IN_A_TEST={MARK}\n",
        [NOT_SET, NO_LINE + "Line 1 sets another name. " + NOT_SHOWN],
    ),
    (
        "two other names and a comment between them",
        f"ANOTHER_NAME_IN_A_TEST={MARK}\n# {MARK}\nONE_MORE_NAME_IN_A_TEST='{MARK}'\n",
        [NO_LINE + "Lines 1 and 3 set other names. " + NOT_SHOWN],
    ),
    (
        "the name in small letters",
        f"{KEY.lower()}={MARK}\n",
        [NO_LINE + f"Line 1 has the name, but not exactly. It has to be {KEY} in capitals, with nothing else before the equals sign. "],
    ),
    (
        "a character that cannot be seen in front of the name",
        f"\u200b{KEY}={MARK}\n",
        [NO_LINE + "Line 1 has the name, but not exactly. "],
    ),
    (
        "nothing after the equals sign",
        f"# nothing here yet\n\n{KEY}=\n",
        [f"was read. Its line 3 has {KEY}= with no key after the equals sign. The key belongs on that same line."],
    ),
    (
        "empty quotes after the equals sign",
        f'{KEY}=""\n',
        [f"was read. Its line 1 has {KEY}= with no key after the equals sign. The key belongs on that same line."],
    ),
    (
        "the key on the line below the name and the equals sign",
        f"{KEY}=\n{MARK}\n",
        [f"was read. Its line 1 has {KEY}= with no key after the equals sign. The key belongs on that same line."],
    ),
    ("only a comment", f"# {MARK}\n\n", [NOT_SET, "was read, and it holds no line with text."]),
    ("an empty file", "", [NOT_SET, "was read, and it holds no line with text."]),
    (
        "five lines without a name",
        "".join(f"{MARK}{n}\n" for n in range(5)),
        [
            NO_LINE + "Lines 1, 2 and 3 do not start with a name and an equals sign. If one of them is the key, "
            + IN_FRONT + "There are 2 more lines with text. " + NOT_SHOWN
        ],
    ),
    (
        "four lines of three kinds",
        f"{MARK}\nANOTHER_NAME_IN_A_TEST={MARK}\n{MARK}{MARK}\n{KEY}:{MARK}\n",
        [
            NO_LINE + "Lines 1 and 3 do not start with a name and an equals sign. If one of them is the key, " + IN_FRONT
            + "Line 2 sets another name. There is 1 more line with text. " + NOT_SHOWN
        ],
    ),
]


@pytest.mark.parametrize("text, expected", [case[1:] for case in REASONS], ids=[case[0] for case in REASONS])
def test_the_reason_for_a_missing_key_says_what_the_file_looks_like_and_shows_none_of_it(
    tmp_path: Path, key_names: None, capsys: pytest.CaptureFixture[str], text: str, expected: list[str]
) -> None:
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    cli.load_env_file(path)
    assert not (os.environ.get(cli.KEY_NAME) or "").strip(), "these files hold no key that the director can find"
    reason = cli.missing_key_reason(path)
    for part in expected:
        assert part in reason
    assert f"The file .env in this folder ({tmp_path}) " in reason
    # Nothing of the file is in the message: no value, no other name, no comment.
    shown = reason.replace(str(tmp_path), "")
    assert "mark" not in shown and "ANOTHER" not in shown and "ONE_MORE" not in shown and "nothing here yet" not in shown
    assert "\u200b" not in shown
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err == "", "the reason is returned, never printed by itself"


def test_the_reason_for_a_missing_key_without_a_file(
    tmp_path: Path, key_names: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / ".env"
    assert cli.missing_key_reason(path) == NOT_SET + f"There is no file named .env in this folder ({tmp_path})."
    monkeypatch.chdir(tmp_path)
    assert cli.missing_key_reason() == NOT_SET + f"There is no file named .env in this folder ({tmp_path})."
    monkeypatch.setenv(cli.KEY_NAME, "   ")
    assert cli.missing_key_reason(path) == (
        f"The environment variable {KEY} is set, but it is empty. There is no file named .env in this folder ({tmp_path})."
    )
    monkeypatch.delenv(cli.KEY_NAME)
    path.mkdir()
    assert cli.missing_key_reason(path) == NOT_SET + f"What is named .env in this folder ({tmp_path}) is a folder, not a file."


def test_the_reason_for_a_missing_key_when_the_file_is_not_text(tmp_path: Path, key_names: None) -> None:
    path = tmp_path / ".env"
    path.write_bytes(b"\xa4\xb5\xc6 " + MARK.encode("ascii"))
    reason = cli.missing_key_reason(path)
    assert reason == NOT_SET + f"The file .env in this folder ({tmp_path}) is not text in UTF-8 or UTF-16, so it cannot be read."


def test_the_reason_for_a_missing_key_follows_a_link_but_names_the_folder_the_link_is_in(tmp_path: Path, key_names: None) -> None:
    kept = tmp_path / "elsewhere"
    kept.mkdir()
    (kept / "keys.txt").write_text(f"{MARK}\n", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    link = work / ".env"
    try:
        link.symlink_to(kept / "keys.txt")
    except (OSError, NotImplementedError):
        pytest.skip("this system cannot make a link")
    reason = cli.missing_key_reason(link)
    assert f"The file .env in this folder ({work}) was read" in reason and "elsewhere" not in reason and "keys.txt" not in reason


# ----------------------------------------------------------------------- the key never leaks


async def test_the_key_appears_in_no_output_and_no_recording(tmp_path: Path, fake: FakeTypeSafe, fast_settings: str) -> None:
    """The loudest run there is: --verbose, a recording, good answers, refusals, errors and timeouts."""
    record = tmp_path / "session.jsonl"
    env = live_env(fake)
    with Serve(
        ["--record", str(record), "--settings", fast_settings],
        before=["--verbose"],
        port=free_port(),
        work_dir=tmp_path,
        env=env,
    ) as serve:
        await _start(serve)
        async with Page(serve) as page:
            talker = asyncio.create_task(page.keep_talking(SENTENCES))
            try:
                await wait_until_async(lambda: fake.count("ok") >= 2, timeout=20.0, what="two good requests")
                for mode in ("401", "429", "500", "hang"):
                    fake.set_mode(mode)
                    await wait_until_async(
                        lambda mode=mode: fake.count(mode) >= 1, timeout=15.0, what=f"a request in mode {mode}"
                    )
                seen = len([tick for tick in page.of("tick") if tick["error"].startswith("timeout")])
                await page.wait_for(
                    lambda m: len([t for t in _of(m, "tick") if t["error"].startswith("timeout")]) > seen
                    or [t for t in _of(m, "tick") if t["error"].startswith("timeout")],
                    timeout=15.0,
                    what="a timeout tick",
                )
                fake.set_mode("ok")
            finally:
                await _stop_talking(talker)
            assert DUMMY_KEY not in json.dumps(page.messages)
        for path in ("/api/health", "/api/deck"):
            assert DUMMY_KEY not in http_get(serve.base + path)[1]
        code, _ = await _interrupt(serve)
        assert code == 0, serve.text
        assert len(serve.err) > 500, "--verbose should have logged something, or this test proves nothing"
        assert DUMMY_KEY not in serve.out
        assert DUMMY_KEY not in serve.err
        assert_no_traceback(serve.out)

    assert fake.count() >= 6
    assert all(request.headers["Authorization"] == f"Bearer {DUMMY_KEY}" for request in fake.received)
    recording = record.read_text(encoding="utf-8")
    assert DUMMY_KEY not in recording
    assert "Bearer" not in recording
    assert '"kind": "tick"' in recording or '"kind":"tick"' in recording

    for args in (["--help"], ["check"], ["--verbose", "check"], ["replay", str(record)], ["--verbose", "replay", str(record)]):
        done = run_cli(args, env=env)
        assert done.code == 0, done.text
        assert DUMMY_KEY not in done.text, args


def test_a_key_that_is_only_spaces_counts_as_no_key(tmp_path: Path, fake: FakeTypeSafe) -> None:
    env = clean_env(TYPESAFE_API_KEY="   ", TYPESAFE_BASE_URL=fake.base_url)
    with Serve(["--no-record"], port=free_port(), work_dir=tmp_path, env=env) as serve:
        health = serve.wait_ready()
        assert health["jev"] == "simulated"
        assert "SIMULATED" in serve.out
        code, _ = serve.interrupt()
        assert code == 0
    assert fake.count() == 0


# ------------------------------------------------------------------------------ replay


def test_replay_of_a_file_that_does_not_exist_names_the_file(tmp_path: Path) -> None:
    done = run_cli(["replay", str(tmp_path / "not-there.jsonl")])
    assert done.code == 2
    assert done.out == ""
    assert "not-there.jsonl" in done.err
    assert_no_traceback(done.err)
    assert "Errno" not in done.err, done.err


def test_replay_without_a_recording_exits_with_2() -> None:
    done = run_cli(["replay"])
    assert done.code == 2
    assert "recording" in done.err
    assert_no_traceback(done.err)


@pytest.mark.parametrize(
    "content",
    [b"", b"this is not a recording\n", b"\xff\xfe\x00binary\x00", b'{"kind": "tick"}\n', b"[1, 2, 3]\n" * 3],
    ids=["empty", "text", "binary", "tick-without-fields", "lists"],
)
def test_replay_of_a_file_that_is_not_a_recording_does_not_show_a_traceback(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "strange.jsonl"
    path.write_bytes(content)
    done = run_cli(["replay", str(path)])
    assert_no_traceback(done.text)
    assert done.code in (0, 2), done.text
    if done.code == 0:
        assert "nothing to replay" in done.out or "No tick was replayed" in done.out, done.out
    else:
        assert "Cannot replay" in done.err


def test_serve_keeps_review_notes_where_notes_says(tmp_path: Path) -> None:
    import urllib.request

    notes = tmp_path / "elsewhere" / "notes.json"
    real = REPO / "review" / "notes.json"
    before = real.read_bytes() if real.exists() else None
    port = free_port()
    with Serve(["--simulate", "--no-record", "--notes", str(notes)], port=port, work_dir=tmp_path) as serve:
        serve.wait_ready()
        pin = {"slide": "cover", "kind": "pin", "at": {"x": 1, "y": 2}, "comment": "here"}
        request = urllib.request.Request(
            f"{serve.base}/api/review/notes",
            data=json.dumps({"op": "add", "note": pin}).encode(),
            headers={"Content-Type": "application/json", "Origin": serve.base},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=5.0) as response:
            assert response.status == 200
        out = serve.out
        assert f"Review page: http://localhost:{port}/review  (notes go to {notes})" in out
        assert f"Audience:    http://localhost:{port}/?audience" in out
        serve.interrupt()
    assert json.loads(notes.read_text(encoding="utf-8"))["notes"][0]["comment"] == "here"
    assert (real.read_bytes() if real.exists() else None) == before


SMALL_DECK = Path(__file__).resolve().parents[1] / "fixtures" / "deck_small"


def small_deck_with_v2(tmp_path: Path) -> Path:
    deck = tmp_path / "deck"
    shutil.copytree(SMALL_DECK, deck)
    (deck / "versions.json").write_text(json.dumps({"versions": [{"number": 2, "cut": ["price", "types"]}]}), encoding="utf-8")
    return deck


def test_serve_runs_the_talk_on_the_version_asked_for(tmp_path: Path) -> None:
    import urllib.request

    deck = small_deck_with_v2(tmp_path)
    port = free_port()
    with Serve(["--simulate", "--no-record", "--deck", str(deck), "--version", "2"], port=port, work_dir=tmp_path) as serve:
        serve.wait_ready()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{serve.base}/api/deck", timeout=5.0) as response:
            shown = [slide["id"] for slide in json.loads(response.read())["slides"]]
        with opener.open(f"{serve.base}/api/review/deck", timeout=5.0) as response:
            everything = [slide["id"] for slide in json.loads(response.read())["slides"]]
        assert shown == ["intro", "limits", "end"]
        assert everything == ["intro", "price", "types", "limits", "end"], "the review page still sees every slide"
        assert "Version:     2, 3 of 5 slides" in serve.out
        serve.interrupt()


def test_serve_with_a_version_that_does_not_exist_does_not_start(tmp_path: Path) -> None:
    deck = small_deck_with_v2(tmp_path)
    done = run_cli(["serve", "--simulate", "--no-record", "--deck", str(deck), "--version", "7"], timeout=20.0)
    assert done.code == 2
    assert "Cannot start" in done.err and "no version 7" in done.err
    assert_no_traceback(done.err)
