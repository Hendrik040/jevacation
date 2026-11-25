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
        for option in ("--port", "--host", "--simulate", "--record", "--no-record", "--stage"):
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
    assert len(slides) == 1 and slides[0].split()[1] == "29", done.out
    points = [line for line in lines if line.startswith("Talking points:")]
    assert len(points) == 1 and points[0].split()[2] == "88", done.out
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
        assert "SIMULATED" in out
        assert "not Jev's answers" in out
        assert "29 slides" in out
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
