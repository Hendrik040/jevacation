"""Tests for director/server.py: the routes, the static files, the guards and the WebSocket hub.

Every test starts a real aiohttp server on a free port of this computer, around a real
`Director` with `SimulatedJev` on the small test deck. Nothing here talks to the network.
"""

from __future__ import annotations

import asyncio
import gc
import json
import time
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from director import server as server_module
from director.jev import SdkJev, SimulatedJev
from director.types import ComposedOffer
from tests.helpers import make_deck
from tests.integration import server_kit as kit
from tests.integration.server_kit import (
    DECK_PAYLOAD,
    ENOUGH_WORDS,
    SECRET_TEXT,
    WAIT_S,
    DeafPage,
    drain,
    fast_settings,
    hello_page,
    next_json,
    raw_request,
    read_until,
    running,
    until,
    ws_handshake,
)

HEALTH_FIELDS = {
    "ok", "jev", "model", "on_screen", "mode", "paused", "manual", "ticks", "failed", "input_tokens", "pages",
}

GOOD_HOSTS = [
    "localhost",
    "localhost:8000",
    "LOCALHOST:8000",
    "127.0.0.1",
    "127.0.0.1:8000",
    "[::1]",
    "[::1]:8000",
]
BAD_HOSTS = [
    "evil.example",
    "evil.example:8000",
    "127.0.0.1.evil.example",
    "127.0.0.1.evil.example:8000",
    "localhost.evil.example",
    "localhost.evil.example:8000",
    "evil.example.localhost",
    "notlocalhost",
    "127.0.0.2",
    "192.168.1.20:8000",
    "localhost:8000@evil.example",
    "[::2]:8000",
]
ROUTES = ["/", "/stage/stage.js", "/deck/deck.css", "/api/deck", "/api/health", "/ws", "/nothing-here"]


# ------------------------------------------------------------------ routes


async def test_index_is_the_stage_page(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await rig.get("/")
        assert response.status == 200
        assert await response.text() == kit.INDEX_HTML
        assert response.headers["Content-Type"].startswith("text/html")


@pytest.mark.parametrize(
    ("path", "body", "content_type"),
    [
        ("/stage/index.html", kit.INDEX_HTML.encode(), "text/html"),
        ("/stage/stage.js", kit.STAGE_JS.encode(), "javascript"),
        ("/stage/stage.css", kit.STAGE_CSS.encode(), "text/css"),
        ("/stage/assets/deep/note.txt", kit.NESTED_TEXT.encode(), "text/plain"),
        ("/deck/deck.css", kit.DECK_CSS.encode(), "text/css"),
        ("/deck/images/logo.png", kit.DECK_IMAGE, "image/png"),
    ],
)
async def test_static_files_are_served_with_their_type(tmp_path: Path, path: str, body: bytes, content_type: str) -> None:
    async with running(tmp_path) as rig:
        response = await rig.get(path)
        assert response.status == 200
        assert await response.read() == body
        assert content_type in response.headers["Content-Type"]


async def test_api_deck_returns_the_payload_unchanged(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await rig.get("/api/deck")
        assert response.status == 200
        assert response.headers["Content-Type"].startswith("application/json")
        assert json.loads(await response.text()) == DECK_PAYLOAD


async def test_api_deck_with_an_empty_payload(tmp_path: Path) -> None:
    async with running(tmp_path, deck_payload={}) as rig:
        response = await rig.get("/api/deck")
        assert response.status == 200
        assert json.loads(await response.text()) == {}


@pytest.mark.parametrize(
    "path",
    ["/nothing-here", "/api", "/api/", "/api/deck/extra", "/api/health/", "/ws/", "/index.html", "/stagex", "/decks/deck.css",
     "/API/health", "/favicon.ico"],
)
async def test_unknown_route_is_not_found(tmp_path: Path, path: str) -> None:
    async with running(tmp_path) as rig:
        response = await rig.get(path)
        assert response.status == 404
        assert kit.INDEX_HTML not in await response.text()


@pytest.mark.parametrize("path", ["/", "/api/deck", "/api/health", "/ws", "/stage/stage.js"])
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
async def test_only_reading_is_allowed(tmp_path: Path, path: str, method: str) -> None:
    async with running(tmp_path) as rig:
        response = await rig.session.request(method, rig.url(path), data=b"{}")
        assert response.status == 405
        assert response.headers.get("Cache-Control") == "no-cache"
        health = await rig.health()
        assert health["on_screen"] == "intro" and health["mode"] == "talk" and health["paused"] is False


async def test_plain_get_on_the_websocket_route_is_refused_without_harm(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await rig.get("/ws")
        assert response.status in (400, 426)
        assert (await rig.health())["pages"] == 0


# ------------------------------------------------------------ cache headers


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/", 200),
        ("/stage/stage.js", 200),
        ("/stage/assets/deep/note.txt", 200),
        ("/deck/deck.css", 200),
        ("/deck/images/logo.png", 200),
        ("/api/deck", 200),
        ("/api/health", 200),
        ("/nothing-here", 404),
        ("/stage/missing.js", 404),
        ("/deck/missing.css", 404),
        ("/stage/", 403),
        ("/stage/assets/", 403),
    ],
)
async def test_every_answer_says_no_cache(tmp_path: Path, path: str, status: int) -> None:
    async with running(tmp_path) as rig:
        response = await raw_request(rig.port, path)
        assert response.status == status
        assert response.headers.get("cache-control") == "no-cache"


async def test_not_modified_answer_says_no_cache(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        first = await raw_request(rig.port, "/stage/stage.js")
        assert first.status == 200
        validators = {}
        if "etag" in first.headers:
            validators["If-None-Match"] = first.headers["etag"]
        if "last-modified" in first.headers:
            validators["If-Modified-Since"] = first.headers["last-modified"]
        assert validators, "a static file should carry an ETag or Last-Modified so the browser can revalidate it"
        second = await raw_request(rig.port, "/stage/stage.js", headers=validators)
        assert second.status == 304
        assert second.body == b""
        assert second.headers.get("cache-control") == "no-cache"


async def test_a_changed_file_is_served_fresh(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        assert (await raw_request(rig.port, "/stage/stage.js")).body == kit.STAGE_JS.encode()
        (rig.site.stage_dir / "stage.js").write_text("console.log('second version, and longer');", encoding="utf-8")
        assert (await raw_request(rig.port, "/stage/stage.js")).body == b"console.log('second version, and longer');"
        (rig.site.stage_dir / "index.html").write_text("<p>new index</p>", encoding="utf-8")
        assert (await raw_request(rig.port, "/")).body == b"<p>new index</p>"


async def test_refused_host_answer_says_no_cache(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await raw_request(rig.port, "/", host="evil.example")
        assert response.status == 403
        assert response.headers.get("cache-control") == "no-cache"


async def test_refused_websocket_origin_answer_says_no_cache(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await ws_handshake(rig.port, origin="http://evil.example")
        assert response.status == 403
        assert response.headers.get("cache-control") == "no-cache"


async def test_method_not_allowed_answer_says_no_cache(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await raw_request(rig.port, "/api/health", method="DELETE")
        assert response.status == 405
        assert response.headers.get("cache-control") == "no-cache"


async def test_missing_index_is_a_plain_404_with_no_cache(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        (rig.site.stage_dir / "index.html").unlink()
        response = await raw_request(rig.port, "/")
        assert response.status == 404
        assert response.headers.get("cache-control") == "no-cache"
        assert str(rig.site.stage_dir) not in response.text


# ------------------------------------------------------------- static files


@pytest.mark.parametrize("path", ["/stage/missing.js", "/stage/assets/deep/missing.txt", "/deck/images/none.png",
                                  "/stage/stage.js/extra", "/stage/stage.js%00", "/stage/index.html.bak"])
async def test_missing_static_file_is_not_found(tmp_path: Path, path: str) -> None:
    async with running(tmp_path) as rig:
        response = await raw_request(rig.port, path)
        assert response.status == 404
        assert str(rig.site.root) not in response.text


ESCAPES = [
    "/stage/../secret.txt",
    "/stage/../../secret.txt",
    "/stage/assets/../../secret.txt",
    "/stage/assets/deep/../../../secret.txt",
    "/stage/%2e%2e/secret.txt",
    "/stage/%2E%2E/secret.txt",
    "/stage/.%2e/secret.txt",
    "/stage/%2e./secret.txt",
    "/stage/..%2fsecret.txt",
    "/stage/..%2Fsecret.txt",
    "/stage/%2e%2e%2fsecret.txt",
    "/stage/%252e%252e/secret.txt",
    "/stage/%252e%252e%252fsecret.txt",
    "/stage/..%5csecret.txt",
    "/stage/..\\secret.txt",
    "/stage/....//secret.txt",
    "/stage/..;/secret.txt",
    "/stage/./../secret.txt",
    "/stage//../secret.txt",
    "/deck/../secret.txt",
    "/deck/%2e%2e/secret.txt",
    "/deck/..%2fsecret.txt",
    "/deck/images/../../secret.txt",
    "/deck/../stage/../secret.txt",
    "/../secret.txt",
    "/%2e%2e/secret.txt",
    "/stage/leak.txt",
    "/deck/leak.txt",
    "/stage/up/secret.txt",
    "/stage/up/stage/up/secret.txt",
    "/stage/assets/../leak.txt",
]


@pytest.mark.parametrize("target", ESCAPES)
async def test_nothing_outside_the_folders_is_served(tmp_path: Path, target: str) -> None:
    async with running(tmp_path) as rig:
        response = await raw_request(rig.port, target)
        assert response.status in (400, 403, 404), f"{target} was answered with {response.status}"
        assert SECRET_TEXT.encode() not in response.raw
        assert response.headers.get("cache-control") == "no-cache"


async def test_absolute_path_does_not_leave_the_folder(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        secret = str(rig.site.secret)
        assert secret.startswith("/")
        encoded = secret.replace("/", "%2F")
        for target in (f"/stage/{secret}", f"/stage{secret}", f"/stage/{encoded}", f"/deck/{secret}", f"/deck/{encoded}",
                       "/stage//etc/passwd", "/stage/%2Fetc%2Fpasswd", "/deck//etc/hostname"):
            response = await raw_request(rig.port, target)
            assert response.status in (400, 403, 404), f"{target} was answered with {response.status}"
            assert SECRET_TEXT.encode() not in response.raw
            assert b"root:" not in response.body


async def test_the_escape_tests_would_notice_a_leak(tmp_path: Path) -> None:
    # A control: the secret file exists and the symbolic links do point at it, so the tests above mean something.
    site = kit.make_site(tmp_path)
    assert site.secret.read_text(encoding="utf-8") == SECRET_TEXT
    assert (site.stage_dir / "leak.txt").read_text(encoding="utf-8") == SECRET_TEXT
    assert (site.stage_dir / "up" / "secret.txt").read_text(encoding="utf-8") == SECRET_TEXT


@pytest.mark.parametrize("path", ["/stage/", "/stage/assets/", "/stage/assets", "/stage/assets/deep/", "/deck/",
                                  "/deck/images/", "/deck/images", "/stage/.", "/stage/assets/deep/.."])
async def test_no_directory_listing(tmp_path: Path, path: str) -> None:
    async with running(tmp_path) as rig:
        response = await raw_request(rig.port, path)
        assert response.status in (403, 404)
        for name in ("stage.js", "stage.css", "note.txt", "logo.png", "deck.css", "leak.txt", "deep"):
            assert name not in response.text


async def test_unicode_and_spaces_in_a_file_name(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        (rig.site.deck_dir / "images" / "bild ü 日本.txt").write_text("unicode-name", encoding="utf-8")
        response = await raw_request(rig.port, "/deck/images/bild%20%C3%BC%20%E6%97%A5%E6%9C%AC.txt")
        assert response.status == 200
        assert response.body == b"unicode-name"


async def test_a_very_long_path_is_refused_and_the_server_goes_on(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await raw_request(rig.port, "/stage/" + "a" * 20000)
        assert response.status in (400, 404, 414)
        assert (await rig.health())["ok"] is True


# ------------------------------------------------------------------- health


async def test_health_before_any_tick(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await rig.get("/api/health")
        assert response.status == 200
        assert response.headers["Content-Type"].startswith("application/json")
        assert json.loads(await response.text()) == {
            "ok": True,
            "jev": "simulated",
            "model": "simulated",
            "on_screen": "intro",
            "mode": "talk",
            "paused": False,
            "manual": False,
            "ticks": 0,
            "failed": 0,
            "input_tokens": 0,
            "pages": 0,
        }


async def test_health_after_ticks(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        await ws.send_json({"type": "transcript", "text": ENOUGH_WORDS, "final": True, "utterance": 1})
        await read_until(ws, "tick")
        after_one = await rig.health()
        assert set(after_one) == HEALTH_FIELDS
        assert after_one["ticks"] == 1
        assert after_one["failed"] == 0
        assert after_one["pages"] == 1
        # Simulated answers cost nothing, and the report must not invent a token count for them.
        assert after_one["input_tokens"] == 0
        assert after_one["jev"] == "simulated" and after_one["model"] == "simulated"
        assert after_one["ok"] is True and after_one["manual"] is False

        await ws.send_json({"type": "transcript", "text": "and a language model call costs far more", "final": True, "utterance": 2})
        await read_until(ws, "tick", n=2)
        assert (await rig.health())["ticks"] == 2


async def test_health_does_not_tick_when_the_same_words_repeat(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        await ws.send_json({"type": "transcript", "text": ENOUGH_WORDS, "final": False, "utterance": 1})
        await read_until(ws, "tick")
        for _ in range(5):
            await ws.send_json({"type": "transcript", "text": ENOUGH_WORDS, "final": False, "utterance": 1})
        await asyncio.sleep(0.3)
        # The interim text did not change, so there was nothing new to ask Jev about.
        assert (await rig.health())["ticks"] == 1


async def test_health_counts_connected_pages(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        assert (await rig.health())["pages"] == 0
        first = await rig.page()
        await until(lambda: len(rig.hub) == 1, what="the first page to be counted")
        assert (await rig.health())["pages"] == 1
        second = await rig.page()
        third = await rig.page()
        await until(lambda: len(rig.hub) == 3, what="three pages to be counted")
        assert (await rig.health())["pages"] == 3
        await second.close()
        await until(lambda: len(rig.hub) == 2, what="the closed page to be forgotten")
        assert (await rig.health())["pages"] == 2
        await first.close()
        await third.close()
        await until(lambda: len(rig.hub) == 0, what="every page to be forgotten")
        assert (await rig.health())["pages"] == 0


async def test_health_reports_failures_and_manual_mode(tmp_path: Path) -> None:
    deck = make_deck()
    # A stand-in that always answers too late: every request fails with a timeout.
    slow = SimulatedJev(deck, latency_ms=5000.0)
    settings = fast_settings(tick={"timeout_s": 0.05, "errors_before_manual": 2})
    async with running(tmp_path, jev=slow, deck=deck, settings=settings) as rig:
        ws, first = await hello_page(rig)
        assert first[3]["state"] == "ok"
        await ws.send_json({"type": "transcript", "text": ENOUGH_WORDS, "final": True, "utterance": 1})
        status = await read_until(ws, "status", state="manual")
        assert status["errors"] >= 2
        assert "arrow keys" in status["detail"]
        health = await rig.health()
        assert health["manual"] is True
        assert health["failed"] >= 2
        assert health["ticks"] == 0
        assert health["on_screen"] == "intro"
        # The server still reports ok: it is running, and the slide keys work without Jev.
        assert health["ok"] is True


async def test_health_says_live_for_the_real_client_without_calling_it(tmp_path: Path) -> None:
    deck = make_deck()
    live = SdkJev(api_key="test-key", model="jev-latest", base_url="http://127.0.0.1:9")
    async with running(tmp_path, jev=live, deck=deck) as rig:
        health = await rig.health()
        assert health["jev"] == "live"
        assert health["model"] == "jev-latest"
        assert "test-key" not in json.dumps(health)


# --------------------------------------------------------------- Host check


@pytest.mark.parametrize("host", GOOD_HOSTS)
async def test_local_names_pass_the_host_check(tmp_path: Path, host: str) -> None:
    async with running(tmp_path) as rig:
        for path, status in (("/", 200), ("/stage/stage.js", 200), ("/deck/deck.css", 200), ("/api/deck", 200),
                             ("/api/health", 200), ("/nothing-here", 404)):
            response = await raw_request(rig.port, path, host=host)
            assert response.status == status, f"{path} with Host {host!r}"
        accepted = await ws_handshake(rig.port, host=host)
        assert accepted.status == 101


@pytest.mark.parametrize("host", BAD_HOSTS)
async def test_other_names_are_refused_on_every_route(tmp_path: Path, host: str) -> None:
    async with running(tmp_path) as rig:
        for path in ROUTES:
            response = await raw_request(rig.port, path, host=host)
            assert response.status == 403, f"{path} with Host {host!r} was answered with {response.status}"
            assert kit.INDEX_HTML.encode() not in response.raw
            assert b"marker-" not in response.raw
        refused = await ws_handshake(rig.port, host=host)
        assert refused.status == 403
        # Also when the page's Origin matches the forged Host, as it does in a DNS rebinding attack.
        rebound = await ws_handshake(rig.port, host=host, origin=f"http://{host}")
        assert rebound.status == 403
        assert len(rig.hub) == 0


@pytest.mark.parametrize("method", ["POST", "HEAD", "OPTIONS", "DELETE"])
async def test_refused_host_is_refused_whatever_the_method(tmp_path: Path, method: str) -> None:
    async with running(tmp_path) as rig:
        response = await raw_request(rig.port, "/api/health", host="evil.example", method=method)
        assert response.status == 403


async def test_refused_host_says_why_in_plain_words(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await raw_request(rig.port, "/api/health", host="evil.example")
        assert response.status == 403
        assert response.text == "This server only answers requests addressed to this computer."


@pytest.mark.parametrize("host", ["[", "[::1", "]", "[::1]x", "::1", "a b", "", "localhost:notaport", "localhost:99999",
                                  "localéhost", "x" * 5000])
async def test_a_malformed_host_never_gets_content_or_a_server_error(tmp_path: Path, host: str) -> None:
    async with running(tmp_path) as rig:
        response = await raw_request(rig.port, "/api/health", host=host.encode("utf-8").decode("latin-1"))
        # 400 is aiohttp refusing the request line or header itself; 403 is the guard. A 200 is acceptable
        # only when the name still reads as this computer.
        local = host in ("localhost:notaport", "localhost:99999")
        assert response.status in ((200, 400, 403) if local else (400, 403)), f"Host {host!r} gave {response.status}"
        assert (await rig.health())["ok"] is True


async def test_no_host_header_is_refused(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await raw_request(rig.port, "/api/health", host=None)
        assert response.status in (400, 403)


@pytest.mark.parametrize("listen_host", ["localhost", "::1"])
async def test_other_loopback_listen_addresses_also_check_the_host(tmp_path: Path, listen_host: str) -> None:
    async with running(tmp_path, host=listen_host) as rig:
        assert (await raw_request(rig.port, "/api/health", host="localhost:8000")).status == 200
        assert (await raw_request(rig.port, "/api/health", host="evil.example")).status == 403


@pytest.mark.parametrize("host", ["evil.example", "192.168.1.20:8000", "laptop.local:8000", "localhost", "127.0.0.1.evil.example"])
async def test_listening_on_every_address_accepts_any_host(tmp_path: Path, host: str) -> None:
    async with running(tmp_path, host="0.0.0.0") as rig:
        for path, status in (("/", 200), ("/stage/stage.js", 200), ("/deck/deck.css", 200), ("/api/deck", 200),
                             ("/api/health", 200), ("/nothing-here", 404)):
            response = await raw_request(rig.port, path, host=host)
            assert response.status == status, f"{path} with Host {host!r}"
            assert response.headers.get("cache-control") == "no-cache"
        assert (await ws_handshake(rig.port, host=host)).status == 101
        # The Origin check still applies when the Host check is off.
        assert (await ws_handshake(rig.port, host=host, origin="http://other.example")).status == 403


# ------------------------------------------------------------- Origin check


async def test_websocket_without_origin_is_accepted(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        assert (await ws_handshake(rig.port)).status == 101


@pytest.mark.parametrize("template", ["http://127.0.0.1:{port}", "http://localhost:{port}", "http://[::1]:{port}",
                                      "HTTP://LOCALHOST:{port}"])
async def test_websocket_from_the_pages_own_origin_is_accepted(tmp_path: Path, template: str) -> None:
    async with running(tmp_path) as rig:
        origin = template.format(port=rig.port)
        host = origin.split("//", 1)[1]
        assert (await ws_handshake(rig.port, host=host, origin=origin)).status == 101


def other_origins(port: int) -> list[str]:
    """Origins that are not the page served at 127.0.0.1 on `port`."""
    return [
        "http://evil.example",
        f"http://evil.example:{port}",  # another site that happens to use the same port number
        f"https://evil.example:{port}",
        f"http://127.0.0.1:{port + 1}",  # another program on this computer
        "http://127.0.0.1",
        f"http://localhost:{port}",  # same computer, but not the name the page was loaded under
        f"http://127.0.0.1.evil.example:{port}",
        f"http://127.0.0.1:{port}.evil.example",
        f"http://127.0.0.1:{port}@evil.example",
        f"http://evil.example/127.0.0.1:{port}",
        f"http://evil.example#127.0.0.1:{port}",
        f"http://evil.example?127.0.0.1:{port}",
        "null",
        "",
        " ",
        "garbage",
        f"127.0.0.1:{port}",
        f"//127.0.0.1:{port}x",
        "file://",
        "chrome-extension://abcdefghijklmnop",
        "http://",
        "http://[",
        "http://[::1",
        "\x7f\x01",
        "x" * 5000,
    ]


async def test_websocket_from_another_origin_is_refused(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        wrong: dict[str, int] = {}
        for origin in other_origins(rig.port):
            response = await ws_handshake(rig.port, origin=origin)
            if response.status not in (400, 403):
                wrong[origin] = response.status
        assert wrong == {}, f"These Origin values were not refused with 400 or 403: {wrong}"
        assert len(rig.hub) == 0
        assert (await rig.health())["ok"] is True


async def test_refused_origin_says_why_in_plain_words(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await ws_handshake(rig.port, origin="http://evil.example")
        assert response.status == 403
        assert response.text == "This WebSocket only accepts the director's own pages."


async def test_refused_origin_cannot_drive_the_slides(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
            await rig.session.ws_connect(rig.url("/ws"), origin="http://evil.example")
        assert refused.value.status == 403
        health = await rig.health()
        assert health["pages"] == 0 and health["on_screen"] == "intro"


async def test_other_routes_do_not_need_an_origin(tmp_path: Path) -> None:
    # Reading the deck from another origin is stopped by the browser (no CORS header is sent), not by a 403.
    async with running(tmp_path) as rig:
        for path in ("/api/deck", "/api/health", "/"):
            response = await raw_request(rig.port, path, headers={"Origin": "http://evil.example"})
            assert response.status == 200
            assert "access-control-allow-origin" not in response.headers
