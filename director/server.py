"""The local web server: serves the stage page and the deck, and carries the WebSocket.

    GET /            the stage page (stage/index.html)
    GET /stage/...   the page's own files
    GET /deck/...    the deck's stylesheet, slides and images
    GET /api/deck    everything the page needs to draw the slides, as JSON
    GET /api/health  a small status report, as JSON
    GET /ws          the WebSocket (messages are described in director/protocol.py)

The server listens on this computer only unless it is told otherwise. A page from another
site is not allowed to open the WebSocket, and when the server listens on this computer only
it answers only requests that were addressed to this computer by name.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aiohttp import WSMsgType, web

from . import protocol
from .loop import Director

log = logging.getLogger("director.server")

LOOPBACK = ("127.0.0.1", "localhost", "::1")
SEND_TIMEOUT_S = 2.0
"""A page that does not take a message within this time is dropped, so one stuck page cannot stall the loop."""
MAX_MESSAGE_BYTES = 64 * 1024

class Hub:
    """The pages that are connected right now."""

    def __init__(self) -> None:
        self._pages: set[web.WebSocketResponse] = set()

    def __len__(self) -> int:
        return len(self._pages)

    def add(self, page: web.WebSocketResponse) -> None:
        self._pages.add(page)

    def discard(self, page: web.WebSocketResponse) -> None:
        self._pages.discard(page)

    async def send_to(self, page: web.WebSocketResponse, message: dict[str, Any]) -> bool:
        """Send one message to one page. Returns False, and forgets the page, when that fails."""
        try:
            await asyncio.wait_for(page.send_str(protocol.encode(message)), SEND_TIMEOUT_S)
            return True
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a closed or stuck page is not an error for the director
            self._pages.discard(page)
            return False

    async def broadcast(self, message: dict[str, Any]) -> None:
        """Send one message to every connected page."""
        if not self._pages:
            return
        data = protocol.encode(message)

        async def one(page: web.WebSocketResponse) -> None:
            try:
                await asyncio.wait_for(page.send_str(data), SEND_TIMEOUT_S)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                self._pages.discard(page)

        await asyncio.gather(*(one(page) for page in list(self._pages)))

    async def close(self) -> None:
        for page in list(self._pages):
            try:
                await page.close()
            except Exception:  # noqa: BLE001
                pass
        self._pages.clear()


DIRECTOR = web.AppKey("director", Director)
HUB = web.AppKey("hub", Hub)
LOOP_TASK = web.AppKey("loop_task", asyncio.Task)


def _hostname(netloc: str) -> str:
    """The host part of `host:port`, lower case, without brackets around an IPv6 address."""
    return (urlsplit("//" + netloc).hostname or "").lower()


def same_origin(request: web.Request) -> bool:
    """True when the request comes from one of our own pages, or from a program that is not a browser.

    Browsers always send an Origin header when a page opens a WebSocket. A page from another
    site carries that site's origin and is refused, so it cannot drive the slides or read the
    transcript of a talk in progress.
    """
    origin = request.headers.get("Origin")
    if origin is None:
        return True
    return urlsplit(origin).netloc.lower() == request.host.lower()


def local_guard(host: str) -> Any:
    """The middleware every local server here uses. `host` is the address the server listens on.

    When the server listens on this computer only, a request that arrives under another name was
    aimed there by a hostile page (DNS rebinding), and is refused. Every answer is marked
    `no-cache`: the files change while the talk is being prepared, and a stale copy is worse than
    a reload.
    """
    local_only = host in LOOPBACK

    @web.middleware
    async def guard(request: web.Request, handler: Any) -> web.StreamResponse:
        if local_only and _hostname(request.host) not in LOOPBACK:
            raise web.HTTPForbidden(text="This server only answers requests addressed to this computer.")
        try:
            response = await handler(request)
        except web.HTTPException as error:
            error.headers.setdefault("Cache-Control", "no-cache")
            raise
        response.headers.setdefault("Cache-Control", "no-cache")
        return response

    return guard


def build_app(director: Director, *, stage_dir: Path, deck_dir: Path, deck_payload: dict[str, Any], host: str) -> web.Application:
    """The web application around a director. `deck_payload` is what `director.deck.deck_page` returned."""
    hub = Hub()
    director.send = hub.broadcast

    async def index(request: web.Request) -> web.StreamResponse:
        return web.FileResponse(stage_dir / "index.html")

    async def api_deck(request: web.Request) -> web.Response:
        return web.json_response(deck_payload)

    async def api_health(request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "jev": "simulated" if director.jev.simulated else "live",
                "model": director.model,
                "on_screen": director.rules.on_screen,
                "mode": director.rules.mode,
                "paused": director.rules.paused,
                "manual": director.manual,
                "ticks": director.ticks,
                "failed": director.failed,
                "input_tokens": director.input_tokens,
                "pages": len(hub),
            }
        )

    async def websocket(request: web.Request) -> web.StreamResponse:
        if not same_origin(request):
            raise web.HTTPForbidden(text="This WebSocket only accepts the director's own pages.")
        page = web.WebSocketResponse(heartbeat=20.0, max_msg_size=MAX_MESSAGE_BYTES)
        await page.prepare(request)
        hub.add(page)
        try:
            async for frame in page:
                if frame.type != WSMsgType.TEXT:
                    continue
                try:
                    message = protocol.parse(frame.data)
                except protocol.ProtocolError as error:
                    log.warning("ignored a message from a page: %s", error)
                    continue
                if isinstance(message, protocol.Hello):
                    for reply in director.hello_messages():
                        if not await hub.send_to(page, reply):
                            break
                else:
                    await director.handle(message)
        finally:
            hub.discard(page)
        return page

    async def start_loop(app: web.Application) -> None:
        app[LOOP_TASK] = asyncio.create_task(director.run(), name="director-loop")

    async def stop_loop(app: web.Application) -> None:
        director.stop()
        task = app.get(LOOP_TASK)
        if task is not None:
            try:
                await asyncio.wait_for(task, 5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                task.cancel()
        await hub.close()
        await director.aclose()

    app = web.Application(middlewares=[local_guard(host)], client_max_size=64 * 1024)
    app[DIRECTOR] = director
    app[HUB] = hub
    app.router.add_get("/", index)
    app.router.add_get("/api/deck", api_deck)
    app.router.add_get("/api/health", api_health)
    app.router.add_get("/ws", websocket)
    app.router.add_static("/stage/", stage_dir, show_index=False, follow_symlinks=False)
    app.router.add_static("/deck/", deck_dir, show_index=False, follow_symlinks=False)
    app.on_startup.append(start_loop)
    app.on_cleanup.append(stop_loop)
    return app
