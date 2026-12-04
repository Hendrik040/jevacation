"""Helpers for the server tests: a small site on disk, a running server, and two raw socket clients.

The raw clients exist because a well-behaved HTTP library tidies up exactly the requests these
tests need to send: paths with `..` in them, a forged Host header, a WebSocket that connects
and then never reads.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import socket
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Mapping

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from director.config import Settings
from director.jev import SimulatedJev
from director.loop import Director
from director.server import HUB, LOOP_TASK, Hub, build_app
from director.types import Deck, JevClient
from tests.helpers import make_deck, make_settings

WAIT_S = 5.0
"""The longest any single wait in these tests may take."""

SECRET_TEXT = "TOP-SECRET-OUTSIDE-THE-FOLDER"
"""The content of a file that sits next to the served folders and must never be served."""

INDEX_HTML = "<!doctype html><title>stage</title><p id=marker-index>stage page</p>"
STAGE_JS = "console.log('marker-script');"
STAGE_CSS = "body { color: #010203; } /* marker-style */"
NESTED_TEXT = "marker-nested-asset"
DECK_CSS = ".slide { color: #040506; } /* marker-deck-style */"
DECK_IMAGE = b"\x89PNG\r\n\x1a\n marker-deck-image"

DECK_PAYLOAD: dict[str, Any] = {
    "title": "A test deck, with ünïcödé and 日本語",
    "slides": [{"id": "intro", "html": "<section>Welcome</section>"}, {"id": "price", "html": "<section>Cost</section>"}],
    "stylesheet": "/deck/deck.css",
}

ENOUGH_WORDS = "the price is quoted per million input tokens and output tokens are free"
"""A sentence with more words than `window.just_said_min_words`, so it leads to a tick."""


@dataclass(frozen=True)
class Site:
    """The folders a test server serves, and a secret file that sits outside them."""

    root: Path
    stage_dir: Path
    deck_dir: Path
    secret: Path


def make_site(root: Path) -> Site:
    """Create a stage folder and a deck folder under `root`, with a secret file beside them.

    stage/ holds index.html, stage.js, stage.css, a nested asset, and a symbolic link that
    points at the secret file. deck/ holds a stylesheet and a nested image.
    """
    stage = root / "stage"
    deck = root / "deck"
    (stage / "assets" / "deep").mkdir(parents=True)
    (deck / "images").mkdir(parents=True)
    (stage / "index.html").write_text(INDEX_HTML, encoding="utf-8")
    (stage / "stage.js").write_text(STAGE_JS, encoding="utf-8")
    (stage / "stage.css").write_text(STAGE_CSS, encoding="utf-8")
    (stage / "assets" / "deep" / "note.txt").write_text(NESTED_TEXT, encoding="utf-8")
    (deck / "deck.css").write_text(DECK_CSS, encoding="utf-8")
    (deck / "images" / "logo.png").write_bytes(DECK_IMAGE)
    secret = root / "secret.txt"
    secret.write_text(SECRET_TEXT, encoding="utf-8")
    os.symlink(secret, stage / "leak.txt")
    os.symlink(root, stage / "up")
    os.symlink(secret, deck / "leak.txt")
    return Site(root=root, stage_dir=stage, deck_dir=deck, secret=secret)


def fast_settings(**sections: Mapping[str, Any]) -> Settings:
    """Settings for the real clock: a short tick floor and no waiting timers, unless a test says otherwise."""
    merged: dict[str, dict[str, Any]] = {
        "tick": {"floor_s": 0.02, "timeout_s": 1.0},
        "timers": {"min_on_screen_s": 0.0, "cooldown_s": 0.0, "manual_hold_s": 0.0},
    }
    for name, values in sections.items():
        merged.setdefault(name, {}).update(values)
    return make_settings(**merged)


@dataclass
class Rig:
    """One running test server with its director, and the session that talks to it."""

    director: Director
    app: web.Application
    server: TestServer
    session: aiohttp.ClientSession
    site: Site
    sockets: list[Any] = field(default_factory=list)
    started_port: int | None = None
    """The port the server was started on. TestServer forgets its port when it closes, and a test may
    still need the address then, to show that nothing answers there any more."""

    @property
    def port(self) -> int:
        """The port the test server listens on, or listened on before it was closed."""
        port = self.server.port if self.server.port is not None else self.started_port
        assert port is not None
        return port

    @property
    def authority(self) -> str:
        """`host:port` as a browser on this computer would put it in the Host header."""
        return f"127.0.0.1:{self.port}"

    @property
    def hub(self) -> Hub:
        """The server's set of connected pages."""
        return self.app[HUB]

    @property
    def loop_task(self) -> asyncio.Task[Any]:
        """The task that runs the director's tick loop."""
        return self.app[LOOP_TASK]

    def url(self, path: str) -> str:
        """The full address of `path` on the test server."""
        return f"http://{self.authority}{path}"

    async def get(self, path: str, **kwargs: Any) -> aiohttp.ClientResponse:
        """GET `path` with the well-behaved client. The body is read before this returns."""
        response = await self.session.get(self.url(path), allow_redirects=False, **kwargs)
        await response.read()
        return response

    async def health(self) -> dict[str, Any]:
        """The parsed answer of /api/health."""
        response = await self.get("/api/health")
        assert response.status == 200
        return json.loads(await response.text())

    async def page(self, *, hello: bool = False, load: str = "", **kwargs: Any) -> aiohttp.ClientWebSocketResponse:
        """Open a WebSocket as a program would (no Origin header). With `hello`, send the hello message.

        `load` is the id a page gives itself when it is loaded. A page that connects again sends the same one.
        """
        ws = await asyncio.wait_for(self.session.ws_connect(self.url("/ws"), **kwargs), WAIT_S)
        self.sockets.append(ws)
        if hello:
            await ws.send_json({"type": "hello", "page": "stage", **({"load": load} if load else {})})
        return ws

    async def close(self) -> None:
        """Close the pages, the session and the server. Safe to call twice."""
        for ws in self.sockets:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.close(), WAIT_S)
        self.sockets.clear()
        await self.session.close()
        await asyncio.wait_for(self.server.close(), 30.0)


async def start_rig(
    root: Path,
    *,
    host: str = "127.0.0.1",
    settings: Settings | None = None,
    jev: JevClient | None = None,
    deck: Deck | None = None,
    deck_payload: dict[str, Any] | None = None,
    shutdown_timeout: float = 2.0,
    notes_path: Path | None = None,
    switch: Any = None,
) -> Rig:
    """Build the app with `director.server.build_app` and start it on a free port of this computer.

    `host` is what the app is told it listens on (it decides whether the Host check is on).
    The socket itself is always bound to 127.0.0.1, so no test opens a port to the network.
    """
    site = make_site(root)
    the_deck = deck if deck is not None else make_deck()
    client = jev if jev is not None else SimulatedJev(the_deck)
    director = Director(the_deck, settings if settings is not None else fast_settings(), client)
    app = build_app(
        director,
        stage_dir=site.stage_dir,
        deck_dir=site.deck_dir,
        deck_payload=DECK_PAYLOAD if deck_payload is None else deck_payload,
        host=host,
        notes_path=notes_path if notes_path is not None else root / "review" / "notes.json",
        switch=switch,
    )
    server = TestServer(app, host="127.0.0.1", port=0)
    await server.start_server(shutdown_timeout=shutdown_timeout)
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=WAIT_S))
    return Rig(director=director, app=app, server=server, session=session, site=site, started_port=server.port)


@contextlib.asynccontextmanager
async def running(root: Path, **kwargs: Any) -> AsyncIterator[Rig]:
    """`start_rig` as a context manager that always closes the server."""
    rig = await start_rig(root, **kwargs)
    try:
        yield rig
    finally:
        await rig.close()


# ------------------------------------------------------------------ waiting


async def until(condition: Any, *, timeout: float = WAIT_S, what: str = "the condition") -> Any:
    """Poll `condition` (a plain or async callable) until it returns something true. Fails after `timeout`."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        value = condition()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return value
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError(f"Timed out after {timeout} seconds waiting for {what}.")
        await asyncio.sleep(0.01)


async def next_json(ws: aiohttp.ClientWebSocketResponse, *, timeout: float = WAIT_S) -> dict[str, Any]:
    """The next text message from the server, parsed. Fails when the connection closes or nothing arrives."""
    frame = await asyncio.wait_for(ws.receive(), timeout)
    assert frame.type == aiohttp.WSMsgType.TEXT, f"expected a text message, got {frame.type!r} ({frame.data!r})"
    message = json.loads(frame.data)
    assert isinstance(message, dict)
    return message


async def read_until(
    ws: aiohttp.ClientWebSocketResponse,
    kind: str,
    *,
    timeout: float = WAIT_S,
    seen: list[dict[str, Any]] | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Read messages until one has the type `kind` and the given field values. The others go to `seen`."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        left = deadline - asyncio.get_running_loop().time()
        if left <= 0:
            raise AssertionError(f"Timed out after {timeout} seconds waiting for a {kind!r} message with {fields!r}.")
        try:
            message = await next_json(ws, timeout=left)
        except asyncio.TimeoutError:
            raise AssertionError(
                f"Timed out after {timeout} seconds waiting for a {kind!r} message with {fields!r}."
            ) from None
        if seen is not None:
            seen.append(message)
        if message.get("type") == kind and all(message.get(name) == value for name, value in fields.items()):
            return message


async def drain(ws: aiohttp.ClientWebSocketResponse, *, quiet_s: float = 0.15) -> list[dict[str, Any]]:
    """Every message that arrives until the connection has been quiet for `quiet_s` seconds."""
    messages: list[dict[str, Any]] = []
    while True:
        try:
            messages.append(await next_json(ws, timeout=quiet_s))
        except asyncio.TimeoutError:
            return messages


async def hello_page(rig: Rig, **kwargs: Any) -> tuple[aiohttp.ClientWebSocketResponse, list[dict[str, Any]]]:
    """Open a page, say hello, and return it with the four messages every hello is answered with."""
    ws = await rig.page(hello=True, **kwargs)
    first = [await next_json(ws) for _ in range(4)]
    return ws, first


# ------------------------------------------------------------- raw HTTP


OWN_HOST = "<the server's own address>"
"""Stands for `127.0.0.1:<port>` in the raw clients, so that an empty Host header can still be sent."""


@dataclass(frozen=True)
class RawResponse:
    """One HTTP answer exactly as it came off the socket."""

    status: int
    headers: dict[str, str]
    body: bytes
    raw: bytes

    @property
    def text(self) -> str:
        """The body as text, with undecodable bytes replaced."""
        return self.body.decode("utf-8", "replace")


async def raw_request(
    port: int,
    target: str,
    *,
    host: str | None = OWN_HOST,
    headers: Mapping[str, str] | None = None,
    method: str = "GET",
    timeout: float = WAIT_S,
) -> RawResponse:
    """Send one request with the request line and the headers exactly as given, and read the whole answer.

    `host` is the Host header: `OWN_HOST` means the server's own address, None sends no Host header.
    Nothing is normalised, so `target` may hold `..`, percent-encoded bytes or anything else.
    """
    lines = [f"{method} {target} HTTP/1.1"]
    if host is not None:
        lines.append(f"Host: {f'127.0.0.1:{port}' if host == OWN_HOST else host}")
    for name, value in (headers or {}).items():
        lines.append(f"{name}: {value}")
    lines.append("Connection: close")
    payload = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")

    async def exchange() -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(payload)
            await writer.drain()
            head = await reader.readuntil(b"\r\n\r\n")
            status = int(head.split(b" ", 2)[1])
            if status == 101:
                return head  # an accepted WebSocket never ends by itself
            return head + await reader.read()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    data = await asyncio.wait_for(exchange(), timeout)
    head, _, body = data.partition(b"\r\n\r\n")
    head_lines = head.decode("latin-1").split("\r\n")
    status = int(head_lines[0].split(" ", 2)[1])
    parsed: dict[str, str] = {}
    for line in head_lines[1:]:
        name, _, value = line.partition(":")
        parsed[name.strip().lower()] = value.strip()
    if parsed.get("transfer-encoding", "").lower() == "chunked":
        body = _dechunk(body)
    return RawResponse(status=status, headers=parsed, body=body, raw=data)


def _dechunk(body: bytes) -> bytes:
    """Undo HTTP chunked encoding."""
    out = bytearray()
    rest = body
    while rest:
        size_line, _, rest = rest.partition(b"\r\n")
        size = int(size_line.split(b";")[0] or b"0", 16)
        if size == 0:
            break
        out += rest[:size]
        rest = rest[size + 2 :]
    return bytes(out)


WS_HEADERS = {
    "Upgrade": "websocket",
    "Connection": "Upgrade",
    "Sec-WebSocket-Version": "13",
    "Sec-WebSocket-Key": base64.b64encode(b"0123456789abcdef").decode("ascii"),
}
"""What a client sends to ask for a WebSocket."""


async def ws_handshake(
    port: int, *, host: str = OWN_HOST, origin: str | None = None, target: str = "/ws"
) -> RawResponse:
    """Ask for the WebSocket with a chosen Host and Origin, and return the server's answer (101 when accepted)."""
    headers = dict(WS_HEADERS)
    if origin is not None:
        headers["Origin"] = origin
    lines = {name: value for name, value in headers.items() if name != "Connection"}
    # `raw_request` adds "Connection: close" last; a WebSocket needs "Connection: Upgrade" instead.
    request = [f"GET {target} HTTP/1.1", f"Host: {f'127.0.0.1:{port}' if host == OWN_HOST else host}", "Connection: Upgrade"]
    request += [f"{name}: {value}" for name, value in lines.items()]
    payload = ("\r\n".join(request) + "\r\n\r\n").encode("latin-1")

    async def exchange() -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(payload)
            await writer.drain()
            head = await reader.readuntil(b"\r\n\r\n")
            status = int(head.split(b" ", 2)[1])
            if status == 101:
                return head
            length = 0
            for line in head.decode("latin-1").split("\r\n"):
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":", 1)[1])
            return head + (await reader.readexactly(length) if length else b"")
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    data = await asyncio.wait_for(exchange(), WAIT_S)
    head, _, body = data.partition(b"\r\n\r\n")
    head_lines = head.decode("latin-1").split("\r\n")
    parsed: dict[str, str] = {}
    for line in head_lines[1:]:
        name, _, value = line.partition(":")
        parsed[name.strip().lower()] = value.strip()
    return RawResponse(status=int(head_lines[0].split(" ", 2)[1]), headers=parsed, body=body, raw=data)


# ------------------------------------------------------- a raw WebSocket


class DeafPage:
    """A WebSocket client on a plain socket that connects and then never reads again.

    It stands in for a page whose computer went to sleep or whose network stalled: the
    connection stays open, and everything the server sends piles up until nothing more fits.
    """

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock

    @classmethod
    async def connect(cls, port: int, *, receive_buffer: int = 4096) -> "DeafPage":
        """Open the WebSocket and read only the handshake answer."""
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # A small receive buffer, set before connecting, so the server's sends back up quickly.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, receive_buffer)
        sock.setblocking(False)
        await asyncio.wait_for(loop.sock_connect(sock, ("127.0.0.1", port)), WAIT_S)
        request = [f"GET /ws HTTP/1.1", f"Host: 127.0.0.1:{port}"]
        request += [f"{name}: {value}" for name, value in WS_HEADERS.items()]
        await loop.sock_sendall(sock, ("\r\n".join(request) + "\r\n\r\n").encode("ascii"))
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = await asyncio.wait_for(loop.sock_recv(sock, 1), WAIT_S)
            if not chunk:
                raise AssertionError("The server closed the connection during the WebSocket handshake.")
            head += chunk
        assert head.startswith(b"HTTP/1.1 101"), head
        return cls(sock)

    async def send_text(self, text: str) -> None:
        """Send one masked text frame, as a browser would."""
        await asyncio.get_running_loop().sock_sendall(self.sock, frame(text.encode("utf-8"), opcode=0x1))

    def close(self) -> None:
        """Drop the connection without a closing handshake."""
        with contextlib.suppress(OSError):
            self.sock.close()


def frame(payload: bytes, *, opcode: int) -> bytes:
    """One masked WebSocket frame from a client. Opcode 1 is text, 2 is binary."""
    mask = b"\x11\x22\x33\x44"
    head = bytes([0x80 | opcode])
    size = len(payload)
    if size < 126:
        head += bytes([0x80 | size])
    elif size < 65536:
        head += bytes([0x80 | 126]) + struct.pack("!H", size)
    else:
        head += bytes([0x80 | 127]) + struct.pack("!Q", size)
    masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    return head + mask + masked
