"""Helpers for the command line tests: run the director as a real process, and stand in for TypeSafe.

Everything here talks to this computer only. The director is started exactly as a presenter
starts it (`python -m director ...`), its output goes to two files so that a full pipe can never
stall it, and `Serve.stop` always ends the process, also when a test fails half way.

The fake TypeSafe server runs on a thread of its own with its own event loop. That keeps it
answering while a test waits for a process, and it lets plain (not async) tests use it too.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from aiohttp import web

from tests.helpers import sent_json

REPO = Path(__file__).resolve().parents[2]
"""The repository root: the folder a presenter runs the command from."""

PYTHON = sys.executable
"""The interpreter that runs the tests. The tests run in the virtualenv, so this is its Python."""

DUMMY_KEY = "test-key-7f3a91c2-not-a-real-key"
"""A made-up API key. It is long and unusual so that finding it in any output is never a coincidence."""

START_TIMEOUT_S = 20.0
STOP_TIMEOUT_S = 5.0
RUN_TIMEOUT_S = 60.0

# Variables that would change what the director does, or send its requests through a proxy.
_DROPPED = (
    "TYPESAFE_API_KEY",
    "TYPESAFE_BASE_URL",
    "TYPESAFE_DEFAULT_MODEL",
    "TYPESAFE_LOG_LEVEL",
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
)


def free_port() -> int:
    """A TCP port on this computer that nothing is listening on right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def clean_env(**extra: str) -> dict[str, str]:
    """The environment for a director process: ours without any TypeSafe or proxy variable, plus `extra`.

    A developer's real key must never reach a test, so the TypeSafe variables are removed first.
    """
    env = {name: value for name, value in os.environ.items() if name not in _DROPPED}
    env["PYTHONUNBUFFERED"] = "1"  # the banner has to reach the output file while the process still runs
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    env.update(extra)
    return env


@dataclass(frozen=True)
class Finished:
    """What a command that ran to its end left behind."""

    code: int
    out: str
    err: str

    @property
    def text(self) -> str:
        """Everything the command printed, standard output first."""
        return self.out + self.err


def run_cli(
    args: Sequence[str],
    *,
    cwd: Path | str = REPO,
    env: Mapping[str, str] | None = None,
    timeout: float = RUN_TIMEOUT_S,
) -> Finished:
    """Run `python -m director <args>` to its end and return its exit code and output."""
    done = subprocess.run(
        [PYTHON, "-m", "director", *args],
        cwd=str(cwd),
        env=_with_repo_on_path(dict(env) if env is not None else clean_env()),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )
    return Finished(code=done.returncode, out=done.stdout, err=done.stderr)


def _with_repo_on_path(env: dict[str, str]) -> dict[str, str]:
    """Make `director` importable when the process runs in another folder than the repository."""
    old = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO) + (os.pathsep + old if old else "")
    return env


def http_get(url: str, *, timeout: float = 5.0) -> tuple[int, str, dict[str, str]]:
    """GET `url` without any proxy. Returns the status, the body as text and the headers."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace"), dict(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace"), dict(error.headers)


def wait_until(condition: Callable[[], Any], *, timeout: float, what: str, every: float = 0.05) -> Any:
    """Poll `condition` until it returns something true, and return that. Fails after `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        value = condition()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out after {timeout:g} seconds waiting for {what}.")
        time.sleep(every)


async def wait_until_async(condition: Callable[[], Any], *, timeout: float, what: str, every: float = 0.05) -> Any:
    """The same as `wait_until`, for an async test: other tasks keep running between the looks."""
    deadline = time.monotonic() + timeout
    while True:
        value = condition()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out after {timeout:g} seconds waiting for {what}.")
        await asyncio.sleep(every)


class Serve:
    """A running `python -m director serve ...` process.

    Use it as a context manager: leaving the block always ends the process. `out` and `err`
    read what it has printed so far.
    """

    def __init__(
        self,
        args: Sequence[str],
        *,
        port: int,
        work_dir: Path,
        cwd: Path | str = REPO,
        env: Mapping[str, str] | None = None,
        before: Sequence[str] = (),
    ) -> None:
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.ws_url = f"ws://127.0.0.1:{port}/ws"
        work_dir.mkdir(parents=True, exist_ok=True)
        self._out_path = work_dir / f"serve-{port}.out"
        self._err_path = work_dir / f"serve-{port}.err"
        self._out_file = self._out_path.open("wb")
        self._err_file = self._err_path.open("wb")
        self.process = subprocess.Popen(
            [PYTHON, "-m", "director", *before, "serve", "--port", str(port), *args],
            cwd=str(cwd),
            env=_with_repo_on_path(dict(env) if env is not None else clean_env()),
            stdout=self._out_file,
            stderr=self._err_file,
            stdin=subprocess.DEVNULL,
        )

    def __enter__(self) -> Serve:
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    @property
    def out(self) -> str:
        """What the process has written to standard output so far."""
        return self._out_path.read_text(encoding="utf-8", errors="replace")

    @property
    def err(self) -> str:
        """What the process has written to standard error so far."""
        return self._err_path.read_text(encoding="utf-8", errors="replace")

    @property
    def text(self) -> str:
        """Everything the process has printed so far."""
        return self.out + self.err

    def health(self) -> dict[str, Any] | None:
        """The answer of GET /api/health, or None when the server does not answer."""
        try:
            status, body, _ = http_get(f"{self.base}/api/health", timeout=2.0)
        except (OSError, urllib.error.URLError):
            return None
        return json.loads(body) if status == 200 else None

    def wait_ready(self, timeout: float = START_TIMEOUT_S) -> dict[str, Any]:
        """Wait until the server answers, and return its first health report. Fails when the process ends first."""

        def look() -> dict[str, Any] | None:
            if self.process.poll() is not None:
                raise AssertionError(
                    f"The director ended with exit code {self.process.returncode} before it answered.\n"
                    f"--- output ---\n{self.out}\n--- errors ---\n{self.err}"
                )
            return self.health()

        return wait_until(look, timeout=timeout, what="the director to answer GET /api/health")

    def interrupt(self, timeout: float = STOP_TIMEOUT_S) -> tuple[int, float]:
        """Send the interrupt signal (Ctrl+C) and wait for the end. Returns the exit code and the seconds it took."""
        started = time.monotonic()
        self.process.send_signal(signal.SIGINT)
        try:
            code = self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.stop()
            raise AssertionError(
                f"The director was still running {timeout:g} seconds after the interrupt signal.\n"
                f"--- output ---\n{self.out}\n--- errors ---\n{self.err}"
            ) from None
        return code, time.monotonic() - started

    def wait_end(self, timeout: float) -> int:
        """Wait for a process that should end by itself, and return its exit code."""
        try:
            return self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.stop()
            raise AssertionError(
                f"The director was still running after {timeout:g} seconds, but it should have ended by itself.\n"
                f"--- output ---\n{self.out}\n--- errors ---\n{self.err}"
            ) from None

    def stop(self) -> None:
        """End the process whatever state it is in, and close the output files."""
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=STOP_TIMEOUT_S)
        for handle in (self._out_file, self._err_file):
            if not handle.closed:
                handle.close()


# ------------------------------------------------------------------ the fake TypeSafe server


@dataclass(frozen=True)
class Received:
    """One request the fake TypeSafe server got."""

    path: str
    headers: dict[str, str]
    body: Any
    """The JSON body, or None when the body was not JSON."""
    raw: bytes
    mode: str
    """How the fake was set to answer when the request arrived."""
    answers: int = 0
    """How many answers the fake gave back, 0 when it answered with an error or not at all."""
    input_tokens: int = 0
    """The input tokens the fake reported for this request."""


def fake_answer(question: Mapping[str, Any], p: float = 0.1) -> dict[str, Any]:
    """A well-formed answer in TypeSafe's wire format for one question. `p` is the yes probability of a Noul."""
    kind = question.get("type")
    if kind == "noul":
        return {"type": "noul", "noul": p}
    if kind == "choice":
        names = list(question.get("criteria") or {"none": None})
        share = round(0.4 / max(1, len(names) - 1), 6) if len(names) > 1 else 0.0
        probabilities = {name: share for name in names}
        probabilities[names[0]] = 0.6 if len(names) > 1 else 1.0
        return {"type": "choice", "choice": names[0], "confidence": probabilities[names[0]], "probabilities": probabilities}
    if kind == "score":
        levels = list(question.get("criteria") or ["none"])
        legend = {str(index): level if isinstance(level, str) else json.dumps(level) for index, level in enumerate(levels)}
        probabilities = {str(index): 0.0 for index in range(len(levels))}
        probabilities["0"] = 1.0
        return {"type": "score", "score": 0.0, "confidence": 1.0, "legend": legend, "probabilities": probabilities}
    raise ValueError(f"The fake TypeSafe server does not know the question type {kind!r}.")


@dataclass
class FakeTypeSafe:
    """A stand-in for api.typesafe.ai on this computer: POST /v1/systemone answers every question it is asked.

    `mode` decides what the next request gets: "ok" (a well-formed answer after `delay_s`), an HTTP
    status such as "429", "500" or "401" (an error answer with that status), or "hang" (no answer at
    all until the fake is told otherwise or stopped). The fake
    counts the requests, keeps their headers and bodies, and remembers how many it was answering at
    the same moment, so a test can tell that the director never sends two at once.
    """

    mode: str = "ok"
    delay_s: float = 0.05
    """How long an "ok" answer takes. Above zero, so that two overlapping requests would be seen."""
    yes: float = 0.1
    """The probability every Noul is answered with."""
    received: list[Received] = field(default_factory=list)
    most_at_once: int = 0
    port: int = 0
    _at_once: int = 0
    _loop: asyncio.AbstractEventLoop | None = None
    _thread: threading.Thread | None = None
    _release: asyncio.Event | None = None

    @property
    def base_url(self) -> str:
        """The address to put into TYPESAFE_BASE_URL: no path, the SDK adds /v1/systemone itself."""
        return f"http://127.0.0.1:{self.port}"

    def count(self, mode: str | None = None) -> int:
        """How many requests arrived, in all or while the fake was in `mode`."""
        return sum(1 for request in list(self.received) if mode is None or request.mode == mode)

    def set_mode(self, mode: str) -> None:
        """Change how the following requests are answered. Requests that hang are let go with a 503."""
        self.mode = mode
        if mode != "hang" and self._loop is not None and self._release is not None:
            self._loop.call_soon_threadsafe(self._release.set)

    async def _system_one(self, request: web.Request) -> web.StreamResponse:
        raw = await request.read()
        try:
            body = sent_json(raw, request.headers.get("Content-Encoding"))
        except ValueError:
            body = None
        mode = self.mode
        headers = {k: v for k, v in request.headers.items()}
        if mode != "ok":
            self.received.append(Received(path=request.path, headers=headers, body=body, raw=raw, mode=mode))
        if mode == "hang":
            assert self._release is not None
            self._release.clear()
            await self._release.wait()
            return web.json_response({"detail": "the fake let a hanging request go"}, status=503)
        if mode != "ok":
            # A short wait is asked for, so that a test of the rate limit does not take seconds per request.
            extra = {"retry-after-ms": "100"} if mode == "429" else {}
            return web.json_response({"detail": f"the fake answers {mode}"}, status=int(mode), headers=extra)
        if not isinstance(body, dict) or not isinstance(body.get("questions"), dict) or not body["questions"]:
            self.received.append(Received(path=request.path, headers=headers, body=body, raw=raw, mode="invalid"))
            return web.json_response({"detail": "questions must be an object with at least one question"}, status=400)
        tokens = max(1, len(raw) // 4)
        self.received.append(
            Received(
                path=request.path,
                headers=headers,
                body=body,
                raw=raw,
                mode=mode,
                answers=len(body["questions"]),
                input_tokens=tokens,
            )
        )
        self._at_once += 1
        self.most_at_once = max(self.most_at_once, self._at_once)
        try:
            await asyncio.sleep(self.delay_s)
            answers = {name: fake_answer(question, self.yes) for name, question in body["questions"].items()}
        finally:
            self._at_once -= 1
        return web.json_response(
            {
                "model": "jev-fake-1.0.0",
                "answers": answers,
                "usage": {"input_tokens": tokens, "output_tokens": len(answers)},
            }
        )

    async def _anything_else(self, request: web.Request) -> web.StreamResponse:
        raw = await request.read()
        self.received.append(
            Received(path=request.path, headers={k: v for k, v in request.headers.items()}, body=None, raw=raw, mode="other")
        )
        return web.json_response({"detail": "the fake only knows POST /v1/systemone"}, status=404)

    def start(self) -> FakeTypeSafe:
        """Start listening on a free port of this computer. Returns self when the server is up."""
        ready = threading.Event()
        problems: list[BaseException] = []

        def run() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            self._release = asyncio.Event()
            app = web.Application(client_max_size=64 * 1024 * 1024)
            app.router.add_post("/v1/systemone", self._system_one)
            app.router.add_route("*", "/{tail:.*}", self._anything_else)
            runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.2)
            try:
                loop.run_until_complete(runner.setup())
                site = web.TCPSite(runner, "127.0.0.1", 0)
                loop.run_until_complete(site.start())
                self.port = int(runner.addresses[0][1])
            except BaseException as error:  # noqa: BLE001 - handed to the test thread below
                problems.append(error)
                ready.set()
                return
            ready.set()
            try:
                loop.run_forever()
            finally:
                self._release.set()
                loop.run_until_complete(runner.cleanup())
                loop.close()

        self._thread = threading.Thread(target=run, name="fake-typesafe", daemon=True)
        self._thread.start()
        if not ready.wait(10.0):
            raise AssertionError("The fake TypeSafe server did not start within 10 seconds.")
        if problems:
            raise AssertionError(f"The fake TypeSafe server could not start: {problems[0]!r}")
        return self

    def stop(self) -> None:
        """Stop listening and end the thread."""
        if self._loop is not None and self._thread is not None and self._thread.is_alive():
            if self._release is not None:
                self._loop.call_soon_threadsafe(self._release.set)
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(10.0)

    def __enter__(self) -> FakeTypeSafe:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


# ------------------------------------------------------------------------- a stage page


class Page:
    """A stand-in for the stage page: a WebSocket to the director, made with aiohttp's client.

    It sends hello on entry and keeps every message the director sends in `messages`, in the
    order they arrived. Use it with `async with`.
    """

    def __init__(self, serve: Serve, *, hello: bool = True) -> None:
        self._url = serve.ws_url
        self._hello = hello
        self.messages: list[dict[str, Any]] = []
        self.closed_by_director = False
        self._session: Any = None
        self._ws: Any = None
        self._reader: asyncio.Task[None] | None = None
        self._utterance = 0

    async def __aenter__(self) -> Page:
        import aiohttp

        self._session = aiohttp.ClientSession(trust_env=False)
        try:
            self._ws = await asyncio.wait_for(self._session.ws_connect(self._url), 10.0)
        except BaseException:
            await self._session.close()
            raise
        self._reader = asyncio.create_task(self._read(), name="page-reader")
        if self._hello:
            await self.send({"type": "hello", "page": "stage"})
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def _read(self) -> None:
        import aiohttp

        async for frame in self._ws:
            if frame.type == aiohttp.WSMsgType.TEXT:
                self.messages.append(json.loads(frame.data))
        self.closed_by_director = True

    async def close(self) -> None:
        """Close the connection from the page's side."""
        if self._ws is not None and not self._ws.closed:
            await asyncio.wait_for(self._ws.close(), 5.0)
        if self._reader is not None:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
        if self._session is not None:
            await self._session.close()

    async def send(self, message: Mapping[str, Any]) -> None:
        """Send one message as the page would."""
        await asyncio.wait_for(self._ws.send_str(json.dumps(message)), 5.0)

    async def send_raw(self, text: str) -> None:
        """Send a text frame exactly as given, for frames that are not valid messages."""
        await asyncio.wait_for(self._ws.send_str(text), 5.0)

    async def say(self, text: str, *, final: bool = True, source: str = "typed") -> None:
        """Send a transcript message with the next utterance number."""
        self._utterance += 1
        await self.send(
            {"type": "transcript", "text": text, "final": final, "utterance": self._utterance, "source": source}
        )

    def of(self, kind: str) -> list[dict[str, Any]]:
        """Every message of one type received so far."""
        return [message for message in list(self.messages) if message.get("type") == kind]

    async def wait_for(self, condition: Callable[[list[dict[str, Any]]], Any], *, timeout: float, what: str) -> Any:
        """Wait until `condition(messages)` is true and return what it returned."""
        return await wait_until_async(lambda: condition(list(self.messages)), timeout=timeout, what=what)

    async def keep_talking(self, sentences: Sequence[str], *, every: float = 0.2) -> None:
        """Say the sentences over and over until the task is cancelled. Run it with `asyncio.create_task`.

        Every message is a new final utterance, so the transcript keeps changing and the director
        keeps having something new to ask about.
        """
        index = 0
        while True:
            await self.say(f"{sentences[index % len(sentences)]} number {index}")
            index += 1
            await asyncio.sleep(every)
