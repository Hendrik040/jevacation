"""The local web server: serves the stage page and the deck, and carries the WebSocket.

    GET /            the stage page (stage/index.html): present mode
    GET /present     the same page
    GET /review      the review page (stage/review.html): edit and review mode
    POST /api/present/version   present another version of the deck: {"version": n}
    GET, POST /api/review/edits   text typed onto the slides on the review page (director/edits.py)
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
import itertools
import json
import logging
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from aiohttp import WSMsgType, web

from . import edits, protocol, review, versions
from .deck import DeckError, deck_page
from .loop import Director
from .types import JevError

log = logging.getLogger("director.server")

LOOPBACK = ("127.0.0.1", "localhost", "::1")
SEND_TIMEOUT_S = 2.0
"""A page that does not take a message within this time is dropped, so one stuck page cannot stall the loop."""
CLOSE_TIMEOUT_S = 1.0
"""How long a page has to answer the closing handshake before its connection is cut."""
LOOP_STOP_TIMEOUT_S = 2.0
"""How long shutdown waits for the tick in progress before it cancels the loop."""
MAX_MESSAGE_BYTES = protocol.MAX_MESSAGE_BYTES
GOING_AWAY = 1001
"""The WebSocket close code a page sees when the director shuts down."""
REMEMBERED_PAGES = 64
"""How many page loads the server remembers by the id they gave themselves, so that one of them
that connects again is heard as the same speaker. A talk has one or two."""


class Hub:
    """The pages that are connected right now.

    A page that cannot take a message (the send failed, or took longer than `SEND_TIMEOUT_S`) is
    dropped: it is forgotten here and its connection is cut, so that the page notices the loss
    and connects again instead of staying half connected, able to press keys but never told anything.
    """

    def __init__(self) -> None:
        self._pages: dict[web.WebSocketResponse, asyncio.BaseTransport | None] = {}

    def __len__(self) -> int:
        return len(self._pages)

    def add(self, page: web.WebSocketResponse, transport: asyncio.BaseTransport | None = None) -> None:
        """Remember a page. `transport` is its connection, which is cut when the page has to be dropped."""
        self._pages[page] = transport

    def discard(self, page: web.WebSocketResponse) -> None:
        """Forget a page that went away by itself."""
        self._pages.pop(page, None)

    def __contains__(self, page: object) -> bool:
        return page in self._pages

    def drop(self, page: web.WebSocketResponse) -> None:
        """Forget a page and cut its connection at once, without waiting for it to read anything."""
        if page not in self._pages:
            return
        transport = self._pages.pop(page)
        log.warning("a page did not take a message in time and was disconnected; it can connect again")
        if transport is not None:
            # abort, not close: close would wait for the backed-up data to be read, which never happens.
            transport.abort()

    @staticmethod
    def _encode(message: dict[str, Any]) -> str | None:
        """The message as strict JSON, or None (logged) when it holds something that is not JSON."""
        try:
            return protocol.encode(message)
        except (TypeError, ValueError) as error:
            # A last guard: the builders never return NaN or infinity, and one bad message must not end anything.
            log.error("a %r message could not be written as JSON and was not sent (%s)", message.get("type"), error)
            return None

    async def _send(self, page: web.WebSocketResponse, data: str) -> bool:
        try:
            await asyncio.wait_for(page.send_str(data), SEND_TIMEOUT_S)
            return True
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a closed or stuck page is not an error for the director
            self.drop(page)
            return False

    async def send_to(self, page: web.WebSocketResponse, message: dict[str, Any]) -> bool:
        """Send one message to one page. Returns False when it was not sent; a page that failed is dropped."""
        data = self._encode(message)
        if data is None:
            return False
        return await self._send(page, data)

    async def broadcast(self, message: dict[str, Any]) -> None:
        """Send one message to every connected page. Never raises for a page that fails."""
        if not self._pages:
            return
        data = self._encode(message)
        if data is None:
            return
        await asyncio.gather(*(self._send(page, data) for page in list(self._pages)))

    async def close(self) -> None:
        """Say goodbye to every page (close code 1001) and cut the connection of any page that does not answer."""
        pages = list(self._pages.items())
        self._pages.clear()

        async def one(page: web.WebSocketResponse, transport: asyncio.BaseTransport | None) -> None:
            try:
                await asyncio.wait_for(page.close(code=GOING_AWAY, message=b"The director is shutting down."),
                                       CLOSE_TIMEOUT_S)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a page that does not answer is cut below
                pass
            if transport is not None and not page.closed:
                transport.abort()

        await asyncio.gather(*(one(page, transport) for page, transport in pages))


def deck_stamp(deck_dir: Path) -> tuple[tuple[str, int, int], ...]:
    """Which deck files the director reads, and when each was last written. Typed edits (edits.json)
    are left out: the pages read those themselves."""
    seen = []
    for pattern in ("*.json", "project/*.json", "project/slides/*.html"):
        for path in sorted(deck_dir.glob(pattern)):
            if path.name == "edits.json":
                continue
            try:
                found = path.stat()
            except OSError:
                continue  # a rebuild is replacing it
            seen.append((path.relative_to(deck_dir).as_posix(), found.st_mtime_ns, found.st_size))
    return tuple(seen)


class _Live:
    """What the server presents right now: the director, its deck payload and the version number.

    Replaced as a whole when POST /api/present/version switches to another version of the deck."""

    def __init__(self, director: Director, payload: dict[str, Any], version: int) -> None:
        self.director = director
        self.payload = payload
        self.version = version
        self.task: asyncio.Task[Any] | None = None
        self.stamp: tuple[tuple[str, int, int], ...] = ()


DIRECTOR = web.AppKey("director", Director)
HUB = web.AppKey("hub", Hub)
LOOP_TASK = web.AppKey("loop_task", asyncio.Task)


def _hostname(netloc: str) -> str:
    """The host part of `host:port`, lower case, without brackets around an IPv6 address.

    "" when `netloc` cannot be read (an unclosed bracket, for example), which matches no name.
    """
    try:
        return (urlsplit("//" + netloc).hostname or "").lower()
    except ValueError:
        return ""


def same_origin(request: web.Request) -> bool:
    """True when the request comes from one of our own pages, or from a program that is not a browser.

    Browsers always send an Origin header when a page opens a WebSocket. A page from another
    site carries that site's origin and is refused, so it cannot drive the slides or read the
    transcript of a talk in progress.
    """
    origin = request.headers.get("Origin")
    if origin is None:
        return True
    try:
        netloc = urlsplit(origin).netloc
    except ValueError:
        return False  # an Origin that cannot be read is not ours
    return bool(netloc) and netloc.lower() == request.host.lower()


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
        try:
            if local_only and _hostname(request.host) not in LOOPBACK:
                raise web.HTTPForbidden(text="This server only answers requests addressed to this computer.")
            response = await handler(request)
        except web.HTTPException as error:
            error.headers.setdefault("Cache-Control", "no-cache")
            raise
        response.headers.setdefault("Cache-Control", "no-cache")
        return response

    return guard


def build_app(
    director: Director,
    *,
    stage_dir: Path,
    deck_dir: Path,
    deck_payload: dict[str, Any],
    host: str,
    notes_path: Path = Path("review/notes.json"),
    version: int = 1,
    switch: Callable[[int], tuple[Director, dict[str, Any]]] | None = None,
) -> web.Application:
    """The web application around a director. `deck_payload` is what `director.deck.deck_page` returned.

    `notes_path` is the file the review page (/review) keeps its notes in; see director/review.py.

    Present mode and edit-and-review mode are one app on this one server. `version` is the version
    of the deck the director talks on now. `switch(n)` makes a director and a deck payload for
    version n; with it, POST /api/present/version replaces the running director, so the version
    picked on the review page is the one that is presented. Without it that route answers 409.
    """
    hub = Hub()
    live = _Live(director, deck_payload, version)
    director.send = hub.broadcast
    live.stamp = deck_stamp(deck_dir)
    connections = itertools.count(1)
    # For the pages that gave themselves an id in hello: the number their words are heard under.
    speakers: OrderedDict[str, int] = OrderedDict()

    def speaker_of(load: str, number: int) -> int:
        """The number a page's words are heard under, for the page that just said hello.

        A page without an id is heard under the number of its connection, so it is a new speaker
        every time it connects. A page with an id keeps the number of the connection it first
        said hello on. When it connects again, in the middle of a sentence, the director goes on
        with that sentence instead of hearing it a second time from someone new.
        """
        if not load:
            return number
        heard_as = speakers.setdefault(load, number)
        speakers.move_to_end(load)
        while len(speakers) > REMEMBERED_PAGES:
            speakers.popitem(last=False)
        return heard_as

    async def index(request: web.Request) -> web.StreamResponse:
        return web.FileResponse(stage_dir / "index.html")

    async def api_deck(request: web.Request) -> web.Response:
        # A page that is loaded again shows the deck as it is on disk now, not as it was at start.
        await reload_edited_deck()
        return web.json_response({**live.payload, "version": live.version})

    async def api_health(request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "instance": live.director.instance,
                "jev": "simulated" if live.director.jev.simulated else "live",
                "model": live.director.model,
                "answered_by": list(live.director.answered_by),
                "on_screen": live.director.rules.on_screen,
                "mode": live.director.rules.mode,
                "paused": live.director.rules.paused,
                "manual": live.director.manual,
                "ticks": live.director.ticks,
                "failed": live.director.failed,
                "input_tokens": live.director.input_tokens,
                "pages": len(hub),
                "version": live.version,
            }
        )

    async def websocket(request: web.Request) -> web.StreamResponse:
        if not same_origin(request):
            raise web.HTTPForbidden(text="This WebSocket only accepts the director's own pages.")
        page = web.WebSocketResponse(heartbeat=20.0, max_msg_size=MAX_MESSAGE_BYTES)
        await page.prepare(request)
        hub.add(page, request.transport)
        # Utterance numbers are only unique within one load of a page: a page that is loaded again
        # counts from 1 again. The number tells the director who is speaking. It is the number of
        # this connection until the page says hello with an id it has said hello with before.
        number = next(connections)
        try:
            async for frame in page:
                if frame.type != WSMsgType.TEXT:
                    continue
                if page not in hub:
                    # The hub dropped this page; it is being disconnected and nothing it sends counts any more.
                    break
                number = await handle_frame(page, frame.data, number)
                # A burst of buffered frames is read without waiting, so give the tick loop and the
                # other pages their turn after every message.
                await asyncio.sleep(0)
        finally:
            hub.discard(page)
        return page

    async def handle_frame(page: web.WebSocketResponse, data: str, number: int) -> int:
        """Act on one text frame from a page. Nothing a page sends can end its connection or the director.

        `number` is the number the page's words are heard under. The result is that number for the
        frames that follow: the same one, or after a hello the one `speaker_of` gives.
        """
        try:
            message = protocol.parse(data)
        except protocol.ProtocolError as error:
            log.warning("ignored a message from a page: %s", error)
            return number
        try:
            if isinstance(message, protocol.Hello):
                number = speaker_of(message.load, number)
                for reply in live.director.hello_messages():
                    if not await hub.send_to(page, reply):
                        break
            else:
                await live.director.handle(message, number)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - one bad message must not end the page's connection
            # The message itself is not logged: it may hold a whole paragraph of the talk.
            log.error(
                "a %s message from a page could not be handled (%s); the director carries on",
                type(message).__name__,
                type(error).__name__,
                exc_info=True,
            )
        return number

    async def start_loop(app: web.Application) -> None:
        live.task = asyncio.create_task(live.director.run(), name="director-loop")
        app[LOOP_TASK] = live.task

    async def close_pages(app: web.Application) -> None:
        # on_shutdown runs before aiohttp waits for open requests to finish. A WebSocket never
        # finishes by itself, so without this Ctrl+C would wait the whole shutdown timeout.
        live.director.stop()
        await hub.close()

    async def stop_loop(app: web.Application) -> None:
        live.director.stop()
        await hub.close()
        task = live.task
        try:
            if task is not None and not task.done():
                done, _ = await asyncio.wait({task}, timeout=LOOP_STOP_TIMEOUT_S)
                if not done:
                    log.warning("the tick in progress did not end in time and was cancelled")
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        finally:
            await live.director.aclose()

    # ---------------------------------------------------------------- the review page

    notes_lock = asyncio.Lock()

    def now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    async def review_page(request: web.Request) -> web.StreamResponse:
        return web.FileResponse(stage_dir / "review.html")

    async def review_deck(request: web.Request) -> web.Response:
        # Read now, not at start: the review page shows the slides as they are on disk after a rebuild.
        try:
            return web.json_response(await asyncio.to_thread(deck_page, deck_dir))
        except DeckError as error:
            return web.json_response({"error": str(error)}, status=500)

    async def review_notes(request: web.Request) -> web.Response:
        try:
            return web.json_response(await asyncio.to_thread(review.load, notes_path))
        except review.ReviewError as error:
            return web.json_response({"error": str(error)}, status=500)

    versions_lock = asyncio.Lock()
    versions_path = deck_dir / "versions.json"

    async def review_versions(request: web.Request) -> web.Response:
        try:
            return web.json_response(await asyncio.to_thread(versions.load, versions_path))
        except versions.VersionError as error:
            return web.json_response({"error": str(error)}, status=500)

    async def review_version_change(request: web.Request) -> web.Response:
        if not same_origin(request):
            raise web.HTTPForbidden(text="Versions are only changed from the review page itself.")
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="Send the operation as application/json.")
        try:
            op = json.loads(await request.read())
        except (json.JSONDecodeError, UnicodeDecodeError):
            return web.json_response({"error": "The operation is not valid JSON."}, status=400)
        async with versions_lock:
            try:
                ids = [slide["id"] for slide in (await asyncio.to_thread(deck_page, deck_dir))["slides"]]
                doc = await asyncio.to_thread(versions.load, versions_path)
            except (DeckError, versions.VersionError) as error:
                return web.json_response({"error": str(error)}, status=500)
            try:
                doc, number = versions.apply(doc, op, ids)
                await asyncio.to_thread(versions.save, versions_path, doc)
            except versions.VersionError as error:
                return web.json_response({"error": str(error)}, status=400)
        return web.json_response({"version": number, "versions": doc})

    async def review_change(request: web.Request) -> web.Response:
        if not same_origin(request):
            raise web.HTTPForbidden(text="Notes are only accepted from the review page itself.")
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="Send the operation as application/json.")
        # Read with our own limit: a long stroke is bigger than the app-wide client_max_size.
        limit = review.MAX_REQUEST_BYTES
        if (request.content_length or 0) > limit:
            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=request.content_length or 0)
        body = b""
        while len(body) <= limit:
            chunk = await request.content.read(limit + 1 - len(body))
            if not chunk:
                break
            body += chunk
        if len(body) > limit:
            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(body))
        try:
            op = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return web.json_response({"error": "The operation is not valid JSON."}, status=400)
        async with notes_lock:
            try:
                doc = await asyncio.to_thread(review.load, notes_path)
            except review.ReviewError as error:
                return web.json_response({"error": str(error)}, status=500)
            try:
                doc, note = review.apply(doc, op, now())
                await asyncio.to_thread(review.save, notes_path, doc)
            except review.ReviewError as error:
                return web.json_response({"error": str(error)}, status=400)
        return web.json_response({"note": note, "notes": doc})

    # ---------------------------------------------------------------- text typed onto the slides

    edits_lock = asyncio.Lock()
    edits_path = deck_dir / "edits.json"

    async def deck_edits(request: web.Request) -> web.Response:
        """The text edits of the deck. The review page and the stage both put them onto the slides."""
        try:
            return web.json_response(await asyncio.to_thread(edits.load, edits_path))
        except edits.EditError as error:
            return web.json_response({"error": str(error)}, status=500)

    async def deck_edit_change(request: web.Request) -> web.Response:
        if not same_origin(request):
            raise web.HTTPForbidden(text="Slides are only edited from the review page itself.")
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="Send the operation as application/json.")
        limit = edits.MAX_REQUEST_BYTES
        if (request.content_length or 0) > limit:
            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=request.content_length or 0)
        body = b""
        while len(body) <= limit:
            chunk = await request.content.read(limit + 1 - len(body))
            if not chunk:
                break
            body += chunk
        if len(body) > limit:
            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(body))
        try:
            op = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return web.json_response({"error": "The operation is not valid JSON."}, status=400)
        async with edits_lock:
            try:
                doc = await asyncio.to_thread(edits.load, edits_path)
            except edits.EditError as error:
                return web.json_response({"error": str(error)}, status=500)
            try:
                doc, edit = edits.apply(doc, op, now())
                await asyncio.to_thread(edits.save, edits_path, doc)
            except edits.EditError as error:
                return web.json_response({"error": str(error)}, status=400)
        return web.json_response({"edit": edit, "edits": doc["edits"]})

    # ---------------------------------------------------------------- present another version

    switch_lock = asyncio.Lock()

    async def present_version(request: web.Request) -> web.Response:
        if not same_origin(request):
            raise web.HTTPForbidden(text="Only the director's own pages can change the version that is presented.")
        if switch is None:
            return web.json_response({"error": "This server presents one fixed version."}, status=409)
        try:
            body = await request.json()
            number = int(body["version"])
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            return web.json_response({"error": 'Send {"version": <number>}.'}, status=400)
        async with switch_lock:
            if number != live.version or await asyncio.to_thread(deck_stamp, deck_dir) != live.stamp:
                try:
                    await replace_director(number)
                except (DeckError, versions.VersionError, OSError) as error:
                    return web.json_response({"error": str(error)}, status=400)
        return web.json_response({"version": live.version, "slides": len(live.payload.get("slides", []))})

    async def reload_edited_deck() -> None:
        """Start a new director on the same version when the deck's files changed since this one."""
        if switch is None:
            return
        async with switch_lock:
            if await asyncio.to_thread(deck_stamp, deck_dir) == live.stamp:
                return
            try:
                await replace_director(live.version)
            except (DeckError, versions.VersionError, OSError, JevError) as error:
                # Mid-rebuild or broken: the old deck stays up, and the next load tries again.
                log.warning("the edited deck could not be loaded, still presenting the old one: %s", error)

    async def replace_director(number: int) -> None:
        """Put a director for version `number`, read from disk now, in place of the running one.
        Call with `switch_lock` held."""
        stamp = await asyncio.to_thread(deck_stamp, deck_dir)
        new_director, payload = await asyncio.to_thread(switch, number)
        old = live.director
        shown = old.rules.on_screen
        old.stop()
        task = live.task
        if task is not None and not task.done():
            done, _ = await asyncio.wait({task}, timeout=LOOP_STOP_TIMEOUT_S)
            if not done:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        # The recording goes on in the same file: only the Jev client of the old run is closed.
        await old.jev.aclose()
        new_director.send = hub.broadcast
        live.director, live.payload, live.version, live.stamp = new_director, payload, number, stamp
        if new_director.deck.has_slide(shown):
            await new_director.on_key("goto", shown)  # stay where the talk was
        live.task = asyncio.create_task(new_director.run(), name="director-loop")
        log.info("now presenting version %d (%d slides)", number, len(payload.get("slides", [])))
        # Every open page says hello again to the new director and loads the new deck.
        await hub.close()

    app = web.Application(middlewares=[local_guard(host)], client_max_size=MAX_MESSAGE_BYTES)
    app[DIRECTOR] = live.director
    app[HUB] = hub
    app.router.add_get("/", index)
    app.router.add_get("/present", index)
    app.router.add_post("/api/present/version", present_version)
    app.router.add_get("/api/deck", api_deck)
    app.router.add_get("/api/health", api_health)
    app.router.add_get("/ws", websocket)
    app.router.add_get("/review", review_page)
    app.router.add_get("/api/review/deck", review_deck)
    app.router.add_get("/api/review/notes", review_notes)
    app.router.add_post("/api/review/notes", review_change)
    app.router.add_get("/api/review/versions", review_versions)
    app.router.add_post("/api/review/versions", review_version_change)
    app.router.add_get("/api/review/edits", deck_edits)
    app.router.add_post("/api/review/edits", deck_edit_change)
    app.router.add_static("/stage/", stage_dir, show_index=False, follow_symlinks=False)
    app.router.add_static("/deck/", deck_dir, show_index=False, follow_symlinks=False)
    app.on_startup.append(start_loop)
    app.on_shutdown.append(close_pages)
    app.on_cleanup.append(stop_loop)
    return app
