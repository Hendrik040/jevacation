"""Tests of the benchmark's command line, `python -m director.bench`, run as a real process.

Every command runs in a temporary folder (so results land in tmp_path, never in the repository),
with --deck pointing at the real deck. The Whisper server and Chrome are fakes: a small aiohttp
WebSocket server that speaks WhisperLiveKit's protocol, and a Python script that stands in for
Chrome, checks the flags it was given and posts a result the way the benchmark page would.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import signal
import socket
import stat
import sys
import time
import wave
from array import array
from pathlib import Path
from typing import Any

import pytest
from aiohttp import ClientSession, WSMsgType, web
from aiohttp.test_utils import TestServer

from director.bench import results
from director.bench.metrics import normalize

REPO = Path(__file__).resolve().parents[2]
DECK = REPO / "deck"
WAIT = 60.0
"""The longest a command may take in these tests; a slow machine is still far below it."""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def env(**extra: str) -> dict[str, str]:
    data = dict(os.environ)
    data["PYTHONPATH"] = str(REPO)
    data.update(extra)
    return data


async def run_cli(
    *args: str, cwd: Path, timeout: float = WAIT, extra_env: dict[str, str] | None = None
) -> tuple[int, str, str]:
    """Run `python -m director.bench <args>` and return its exit code, standard output and standard error."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "director.bench",
        *args,
        cwd=cwd,
        env=env(**(extra_env or {})),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise
    return process.returncode or 0, out.decode(), err.decode()


def write_tone(path: Path, seconds: float, rate: int = 44100, channels: int = 2) -> Path:
    """A stereo 44.1 kHz tone, so that the commands have to convert it."""
    frames = array("h")
    for i in range(int(rate * seconds)):
        value = round(6000 * math.sin(2 * math.pi * 330 * i / rate))
        frames.extend([value] * channels)
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(frames.tobytes())
    return path


def body(label: str = "desk", engines: dict[str, Any] | None = None) -> dict[str, Any]:
    ev = lambda t, text, final, u: {"t": t, "text": text, "final": final, "utterance": u}  # noqa: E731
    return {
        "version": 1,
        "label": label,
        "started": "2026-11-25T16:37:30.123Z",
        "user_agent": "test",
        "seconds": 6.0,
        "passage": "Jev picks the slide. Noul is a yes or no.",
        "terms": ["Jev", "Noul"],
        "engines": engines
        if engines is not None
        else {
            "chrome": {
                "events": [ev(1.0, "Jev picks the slide", True, 1), ev(3.0, "Noul is a yes or no", True, 2)],
                "statuses": [],
                "capabilities": {},
                "error": "",
            },
            "whisper": {
                "events": [ev(2.0, "Jev picks the slide.", True, 1), ev(4.0, "Null is a yes or no.", True, 2)],
                "statuses": [],
                "capabilities": {},
                "error": "",
            },
        },
    }


# ------------------------------------------------------------------- help and passage


async def test_help_of_the_program_and_every_command(tmp_path: Path) -> None:
    code, out, _ = await run_cli("--help", cwd=tmp_path)
    assert code == 0
    assert "wlk --model base.en --language en --pcm-input --port 8000 --log-level INFO" in out
    for command in ("passage", "serve", "whisper", "chrome", "score"):
        code, out, _ = await run_cli(command, "--help", cwd=tmp_path)
        assert code == 0, command
        assert f"python -m director.bench {command}" in out
        if command in ("serve", "whisper", "chrome"):
            assert "wlk --model base.en --language en --pcm-input --port 8000 --log-level INFO" in out
            assert "base.en.pt (about 140 MB) from" in out and "openaipublic.azureedge.net" in out
            flat = " ".join(out.split())
            assert "jfk.wav, about 0.4 MB) from github.com" in flat, "every download is named, the small one too"
            assert "`pip install whisperlivekit`, which needs Python 3.11, 3.12 or 3.13" in flat
            assert "--retention-seconds" not in out
    code, out, _ = await run_cli("chrome", "--help", cwd=tmp_path)
    assert "could not be tested against a real Chrome" in " ".join(out.split())
    code, _, err = await run_cli("nonsense", cwd=tmp_path)
    assert code == 2 and "invalid choice" in err


async def test_passage_prints_the_file(tmp_path: Path) -> None:
    code, out, _ = await run_cli("passage", "--deck", str(DECK), cwd=tmp_path)
    assert code == 0
    assert out.strip() == (DECK / "bench_passage.txt").read_text(encoding="utf-8").strip()


def test_the_passage_has_the_agreed_length_and_every_term_twice() -> None:
    text = (DECK / "bench_passage.txt").read_text(encoding="utf-8")
    assert 280 <= len(text.split()) <= 320
    words = normalize(text)
    vocabulary = json.loads((DECK / "talk.json").read_text(encoding="utf-8"))["vocabulary"]
    for term in vocabulary:
        parts = normalize(term)
        count = sum(1 for i in range(len(words)) if words[i : i + len(parts)] == parts)
        assert count >= 2, term
    assert any(ch.isdigit() for ch in text), "numbers are among the usual trouble makers"


async def test_passage_from_a_missing_file_is_plain(tmp_path: Path) -> None:
    code, out, err = await run_cli("passage", "--passage", "nope.txt", cwd=tmp_path)
    assert code == 2 and out == ""
    assert err.strip() == "The passage file nope.txt does not exist."


# ------------------------------------------------------------------- score


async def test_score_one_file_with_two_engines(tmp_path: Path) -> None:
    path = results.save(body(), tmp_path / "bench-results", source="page")
    code, out, err = await run_cli("score", str(path), cwd=tmp_path)
    assert code == 0, err
    assert "Word error rate" in out and "chrome" in out and "whisper" in out
    assert "Noul (0 of 1)" in out  # whisper wrote "Null"
    assert "How much later whisper showed a word than chrome" in out
    # Every common word came one second later from whisper.
    assert "First shown: median +1.00 s, 90th percentile +1.00 s, over 9 words" in out
    assert "Method:" in out
    assert "an indication, not a statistic" in out


async def test_score_two_files_with_reference_and_terms(tmp_path: Path) -> None:
    first = results.save(body("one"), tmp_path, source="page")
    second = results.save(body("two"), tmp_path, source="wav")
    (tmp_path / "ref.txt").write_text("Jev picks the slide.", encoding="utf-8")
    code, out, err = await run_cli(
        "score", str(first), str(second), "--reference", "ref.txt", "--terms", "slide, picks", cwd=tmp_path
    )
    assert code == 0, err
    assert "chrome 1" in out and "whisper 2" in out
    assert "2 result files" in out
    row = next(line for line in out.splitlines() if line.startswith("Reference words"))
    assert row.split()[2:] == ["4", "4", "4", "4"]
    assert "key terms: as given with --terms" in out
    assert "How much later whisper 2 showed a word than chrome 2" in out


async def test_score_reports_an_engine_that_did_not_run(tmp_path: Path) -> None:
    engines = body()["engines"]
    engines["whisper"] = {
        "events": [],
        "statuses": [],
        "capabilities": {},
        "error": "The Whisper server was not running.",
    }
    path = results.save(body(engines=engines), tmp_path, source="page")
    code, out, _ = await run_cli("score", str(path), cwd=tmp_path)
    assert code == 0
    assert "whisper reported a problem: The Whisper server was not running." in out
    assert "How much later" not in out


async def test_score_of_a_bad_file_is_one_plain_sentence(tmp_path: Path) -> None:
    (tmp_path / "bad.json").write_text("{}", encoding="utf-8")
    code, out, err = await run_cli("score", "bad.json", cwd=tmp_path)
    assert code == 2 and out == ""
    assert err.strip() == "bad.json is not a usable result file. The result is missing the field 'version'."
    code, _, err = await run_cli("score", "missing.json", cwd=tmp_path)
    assert code == 2 and "does not exist" in err and "Traceback" not in err


# ------------------------------------------------------------------- whisper


class FakeWlk:
    """A fake WhisperLiveKit server that answers each 5th frame with a growing transcript."""

    def __init__(self) -> None:
        self.queries: list[dict[str, str]] = []
        self.frames: list[int] = []
        self.ended = False

    async def handler(self, request: web.Request) -> web.StreamResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.queries.append(dict(request.query))
        await ws.send_json(
            {
                "type": "config",
                "useAudioWorklet": True,
                "mode": "full",
                "context": {"supported": True, "maxCharacters": 1000, "backend": "faster-whisper"},
            }
        )
        words = ["Jev", "picks", "the", "slide."]
        async for message in ws:
            if message.type != WSMsgType.BINARY:
                continue
            if not message.data:
                self.ended = True
                await ws.send_json(
                    {
                        "status": "active_transcription",
                        "lines": [{"speaker": 1, "text": " ".join(words)}],
                        "buffer_transcription": "",
                    }
                )
                await ws.send_json({"type": "ready_to_stop"})
                await ws.close()
                break
            self.frames.append(len(message.data))
            n = len(self.frames)
            if n % 5 == 0:
                shown = words[: min(len(words), n // 5)]
                await ws.send_json(
                    {
                        "status": "active_transcription",
                        "lines": [{"speaker": 1, "text": " ".join(shown[:-1])}],
                        "buffer_transcription": shown[-1],
                    }
                )
        return ws


@pytest.fixture
async def fake_wlk() -> Any:
    fake = FakeWlk()
    app = web.Application()
    app.router.add_get("/asr", fake.handler)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    fake.url = f"ws://127.0.0.1:{server.port}/asr"  # type: ignore[attr-defined]
    yield fake
    await server.close()


async def test_whisper_streams_a_wav_and_stores_a_result(tmp_path: Path, fake_wlk: Any) -> None:
    wav = write_tone(tmp_path / "talk.wav", 2.0)
    code, out, err = await run_cli(
        "whisper",
        "--wav",
        str(wav),
        "--url",
        fake_wlk.url,
        "--speed",
        "4",
        "--label",
        "first try",
        "--deck",
        str(DECK),
        cwd=tmp_path,
    )
    assert code == 0, err
    assert fake_wlk.ended
    assert fake_wlk.frames == [3200] * 20
    assert fake_wlk.queries[0]["language"] == "en" and fake_wlk.queries[0]["mode"] == "full"
    assert fake_wlk.queries[0]["context"].startswith("Jev, TypeSafe, Noul")
    stored = sorted((tmp_path / "bench-results").glob("*-first-try.json"))
    assert len(stored) == 1
    result = results.load(stored[0])
    assert result["source"] == "wav" and list(result["engines"]) == ["whisper"]
    whisper = result["engines"]["whisper"]
    assert whisper["error"] == ""
    finals = [e["text"] for e in whisper["events"] if e["final"]]
    assert " ".join(finals) == "Jev picks the slide."
    assert result["passage"] == (DECK / "bench_passage.txt").read_text(encoding="utf-8").strip()
    assert "Jev" in result["terms"]
    updates = stored[0].with_name(stored[0].stem + ".updates.jsonl")
    lines = [json.loads(line) for line in updates.read_text(encoding="utf-8").splitlines()]
    assert lines[-1]["message"] == {"type": "ready_to_stop"} and all("t" in line for line in lines)
    assert "Stored: bench-results" in out
    assert "Word error rate" in out


async def test_whisper_without_a_server_says_what_to_do(tmp_path: Path) -> None:
    wav = write_tone(tmp_path / "talk.wav", 0.5)
    url = f"ws://127.0.0.1:{free_port()}/asr"
    code, out, err = await run_cli("whisper", "--wav", str(wav), "--url", url, "--deck", str(DECK), cwd=tmp_path)
    assert code == 1
    assert err.startswith(f"The Whisper server at {url} cannot be reached or refused the connection.")
    assert "wlk --model base.en --language en --pcm-input --port 8000 --log-level INFO" in err
    assert "Traceback" not in err
    assert not (tmp_path / "bench-results").exists()


async def test_whisper_with_a_file_that_is_not_a_wav(tmp_path: Path) -> None:
    (tmp_path / "talk.m4a").write_bytes(b"not audio at all")
    code, _, err = await run_cli("whisper", "--wav", "talk.m4a", "--deck", str(DECK), cwd=tmp_path)
    assert code == 2
    assert "Convert it first: ffmpeg -i in.m4a -ar 16000 -ac 1 out.wav" in err


# ------------------------------------------------------------------- serve


async def wait_for_server(port: int, process: asyncio.subprocess.Process) -> None:
    async with ClientSession() as session:
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            if process.returncode is not None:
                raise AssertionError("the server ended early")
            try:
                async with session.get(f"http://127.0.0.1:{port}/api/bench/config") as response:
                    if response.status == 200:
                        return
            except OSError:
                pass
            await asyncio.sleep(0.1)
    raise AssertionError("the server did not start")


async def test_serve_end_to_end(tmp_path: Path) -> None:
    stage = tmp_path / "stage"
    stage.mkdir()
    port = free_port()
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "director.bench",
        "serve",
        "--port",
        str(port),
        "--deck",
        str(DECK),
        "--stage",
        str(stage),
        "--label",
        "mic A",
        "--engines",
        "whisper,chrome",
        cwd=tmp_path,
        env=env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        await wait_for_server(port, process)
        async with ClientSession() as session:
            base = f"http://127.0.0.1:{port}"
            async with session.get(base + "/api/bench/config") as response:
                config = await response.json()
            assert config["engines"] == ["whisper", "chrome"] and config["label"] == "mic A"
            assert config["passage"].startswith("My name is Hendrik")
            async with session.get(base + "/") as response:
                assert "not built yet" in await response.text()
            (stage / "bench.html").write_text("<title>bench</title>", encoding="utf-8")
            async with session.get(base + "/") as response:
                assert await response.text() == "<title>bench</title>"
            async with session.post(base + "/api/bench/result", json=body(), headers={"Origin": base}) as response:
                assert response.status == 200
                saved = (await response.json())["saved"]
            assert (tmp_path / saved).is_file()
            async with session.post(
                base + "/api/bench/result", json=body(), headers={"Origin": "http://evil.example"}
            ) as r:
                assert r.status == 403
        process.send_signal(signal.SIGINT)
        out, err = await asyncio.wait_for(process.communicate(), 5)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 0, err
    text = out.decode()
    assert f"http://localhost:{port}/" in text
    assert "is not built yet" in text
    assert "wlk --model base.en --language en --pcm-input --port 8000 --log-level INFO" in text
    assert "base.en.pt (about 140 MB)" in text
    assert "jfk.wav" in text and "pip install whisperlivekit" in text
    assert "bench-results/" in text
    assert "Traceback" not in err.decode()


async def test_serve_on_a_port_in_use_is_a_plain_message(tmp_path: Path) -> None:
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        code, _, err = await run_cli("serve", "--port", str(port), "--deck", str(DECK), cwd=tmp_path)
    assert code == 1
    assert "another program is already using that port" in err
    assert "Traceback" not in err


async def test_serve_refuses_an_unknown_engine(tmp_path: Path) -> None:
    code, _, err = await run_cli("serve", "--engines", "chrome,siri", cwd=tmp_path)
    assert code == 2 and "'siri' is not an engine here" in err


# ------------------------------------------------------------------- chrome


FAKE_CHROME = '''#!{python}
"""A stand-in for Chrome: checks its flags, then does what the benchmark page would do."""
import json, os, sys, time, urllib.parse, urllib.request, wave

report = {{"argv": sys.argv[1:], "pid": os.getpid()}}
flags = [a for a in sys.argv[1:] if a.startswith("--")]
url = [a for a in sys.argv[1:] if not a.startswith("--")][-1]
profile = [a.split("=", 1)[1] for a in flags if a.startswith("--user-data-dir=")][0]
fake = [a.split("=", 1)[1] for a in flags if a.startswith("--use-file-for-fake-audio-capture=")][0]
report["profile"] = profile
report["profile_exists"] = os.path.isdir(profile) and not os.listdir(profile)
report["noloop"] = fake.endswith("%noloop")
with wave.open(fake[: -len("%noloop")]) as w:
    report["wav"] = [w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()]
report["fake_flags"] = "--use-fake-device-for-media-stream" in flags and "--use-fake-ui-for-media-stream" in flags
report["url"] = url
with open(os.environ["FAKE_CHROME_REPORT"], "w") as f:
    json.dump(report, f)
if os.environ.get("FAKE_CHROME_MODE") == "silent":
    time.sleep(600)
opener = urllib.request.build_opener(urllib.request.ProxyHandler({{}}))
parts = urllib.parse.urlsplit(url)
base = f"{{parts.scheme}}://{{parts.netloc}}"
config = json.load(opener.open(base + "/api/bench/config", timeout=10))
query = dict(urllib.parse.parse_qsl(parts.query))
body = {{
    "version": 1, "label": query.get("label", ""), "started": "2026-11-25T16:37:30.123Z",
    "user_agent": "Fake Chrome", "seconds": float(query["seconds"]), "passage": config["passage"],
    "terms": config["terms"],
    "engines": {{name: {{"events": [{{"t": 1.0 + i, "text": "My name is Hendrik", "final": True, "utterance": 1}}],
                        "statuses": [{{"t": 0.0, "state": "listening", "detail": ""}}],
                        "capabilities": {{}}, "error": ""}} for i, name in enumerate(config["engines"])}},
}}
request = urllib.request.Request(base + "/api/bench/result", data=json.dumps(body).encode(),
                                 headers={{"Content-Type": "application/json", "Origin": base}})
opener.open(request, timeout=10).read()
time.sleep(600)  # Chrome stays open until it is closed
'''


def fake_chrome(tmp_path: Path) -> Path:
    path = tmp_path / "fake-chrome"
    path.write_text(FAKE_CHROME.format(python=sys.executable), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def bench_stage(tmp_path: Path) -> Path:
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "bench.html").write_text("<title>bench</title>", encoding="utf-8")
    return stage


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def run_chrome(tmp_path: Path, *extra: str, mode: str = "post") -> tuple[int, str, str, dict[str, Any]]:
    wav = write_tone(tmp_path / "talk.wav", 1.5)
    report_path = tmp_path / "chrome-report.json"
    code, out, err = await run_cli(
        "chrome",
        "--wav",
        str(wav),
        "--chrome",
        str(fake_chrome(tmp_path)),
        "--port",
        str(free_port()),
        "--deck",
        str(DECK),
        "--stage",
        str(bench_stage(tmp_path)),
        "--label",
        "fake run",
        *extra,
        cwd=tmp_path,
        extra_env={"FAKE_CHROME_REPORT": str(report_path), "FAKE_CHROME_MODE": mode},
    )
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else {}
    return code, out, err, report


async def test_chrome_runs_the_whole_flow_with_a_fake_chrome(tmp_path: Path) -> None:
    code, out, err, report = await run_chrome(tmp_path, "--engines", "chrome")
    assert code == 0, err
    assert report["fake_flags"] and report["noloop"] and report["profile_exists"]
    assert report["wav"][:3] == [48000, 1, 2]
    assert abs(report["wav"][3] - 1.5 * 48000) <= 2
    assert "auto=1" in report["url"] and "seconds=10" in report["url"] and "label=fake%20run" in report["url"]
    assert report["url"].startswith("http://localhost:")
    # Chrome was closed and its temporary profile removed.
    deadline = time.monotonic() + 10
    while pid_alive(report["pid"]) and time.monotonic() < deadline:
        await asyncio.sleep(0.1)
    assert not pid_alive(report["pid"])
    assert not Path(report["profile"]).exists()
    assert not Path(report["profile"]).parent.exists()
    stored = list((tmp_path / "bench-results").glob("*-fake-run.json"))
    assert len(stored) == 1 and results.load(stored[0])["source"] == "page"
    assert "Word error rate" in out and "Stored: bench-results" in out


async def test_chrome_without_a_result_says_what_to_check(tmp_path: Path) -> None:
    code, out, err, report = await run_chrome(tmp_path, "--timeout", "2", mode="silent")
    assert code == 1
    assert err.startswith("No result arrived from the benchmark page within 2 seconds.")
    assert "Check that the page loaded" in err and "the server is running" in err
    assert "Traceback" not in err
    assert report, "the fake Chrome was started"
    deadline = time.monotonic() + 10
    while pid_alive(report["pid"]) and time.monotonic() < deadline:
        await asyncio.sleep(0.1)
    assert not pid_alive(report["pid"])
    assert not Path(report["profile"]).parent.exists()


async def test_chrome_needs_the_page_and_a_chrome(tmp_path: Path) -> None:
    wav = write_tone(tmp_path / "talk.wav", 0.2)
    code, _, err = await run_cli(
        "chrome", "--wav", str(wav), "--stage", str(tmp_path), "--deck", str(DECK), cwd=tmp_path
    )
    assert code == 2 and "is not built yet" in err
    stage = bench_stage(tmp_path)
    code, _, err = await run_cli(
        "chrome",
        "--wav",
        str(wav),
        "--stage",
        str(stage),
        "--deck",
        str(DECK),
        "--chrome",
        str(tmp_path / "no-chrome"),
        cwd=tmp_path,
    )
    assert code == 2
    assert err.strip() == f"No program was found at {tmp_path / 'no-chrome'}. Check the path given with --chrome."


def test_chrome_module_finds_chrome_in_the_usual_places(tmp_path: Path) -> None:
    from director.bench import chrome

    mac = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    assert chrome.find_chrome(platform="darwin", env={"HOME": "/Users/h"}, is_file=lambda p: p == mac) == mac
    win = str(Path("C:/Program Files") / "Google" / "Chrome" / "Application" / "chrome.exe")
    assert (
        chrome.find_chrome(platform="win32", env={"PROGRAMFILES": "C:/Program Files"}, is_file=lambda p: p == win)
        == win
    )
    with pytest.raises(chrome.ChromeError, match="was not found in its usual places"):
        chrome.find_chrome(platform="darwin", env={}, is_file=lambda p: False)
    flags = chrome.chrome_flags(tmp_path / "a.wav", tmp_path / "p", "http://localhost:1/?auto=1")
    assert f"--use-file-for-fake-audio-capture={tmp_path / 'a.wav'}%noloop" in flags
    assert flags[-1] == "http://localhost:1/?auto=1"
