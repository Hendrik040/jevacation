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
    "ok", "instance", "jev", "model", "answered_by", "on_screen", "mode", "paused", "manual", "ticks", "failed",
    "input_tokens", "pages", "version",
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


async def test_api_deck_returns_the_payload_and_the_version(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await rig.get("/api/deck")
        assert response.status == 200
        assert response.headers["Content-Type"].startswith("application/json")
        assert json.loads(await response.text()) == {**DECK_PAYLOAD, "version": 1}


async def test_api_deck_with_an_empty_payload(tmp_path: Path) -> None:
    async with running(tmp_path, deck_payload={}) as rig:
        response = await rig.get("/api/deck")
        assert response.status == 200
        assert json.loads(await response.text()) == {"version": 1}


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
            "instance": rig.director.instance,
            "jev": "simulated",
            "model": "simulated",
            "answered_by": [],
            "on_screen": "intro",
            "mode": "talk",
            "paused": False,
            "manual": False,
            "ticks": 0,
            "failed": 0,
            "input_tokens": 0,
            "pages": 0,
            "version": 1,
        }


async def test_health_and_every_hello_name_the_same_run_of_the_director(tmp_path: Path) -> None:
    """A page that connects again reads the same name, so it knows the director was not started again."""
    async with running(tmp_path / "first") as rig:
        _, first = await hello_page(rig)
        _, again = await hello_page(rig)
        name = rig.director.instance
        assert isinstance(name, str) and len(name) >= 8
        assert first[0]["instance"] == again[0]["instance"] == name
        assert (await rig.health())["instance"] == name
    async with running(tmp_path / "again") as restarted:
        assert restarted.director.instance != name, "a director that is started again gives itself another name"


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
        assert after_one["answered_by"] == [], "simulated answers are never listed as a model that answered"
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


# ------------------------------------------------- the WebSocket conversation


async def test_hello_is_answered_with_hello_show_composed_status_in_that_order(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        ws, first = await hello_page(rig)
        assert [message["type"] for message in first] == ["hello", "show", "composed", "status"]
        hello, show, composed, status = first
        assert hello["version"] == 1
        assert hello["jev"] == "simulated" and hello["model"] == "simulated"
        assert hello["on_screen"] == "intro" and hello["mode"] == "talk" and hello["paused"] is False
        assert [slide["id"] for slide in hello["slides"]] == ["intro", "price", "types", "limits", "end"]
        assert show == {"type": "show", "slide": "intro", "cause": "sync", "rule": "", "reason": "", "t": show["t"]}
        assert composed == {"type": "composed", "offer": None}
        assert status == {"type": "status", "state": "ok", "mode": "talk", "paused": False, "detail": "", "errors": 0}
        # Nothing else follows a hello before the first tick.
        assert await drain(ws) == []


async def test_hello_reflects_what_happened_before_the_page_connected(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        early = await rig.page()
        await early.send_json({"type": "key", "action": "goto", "slide": "types"})
        await early.send_json({"type": "mode", "mode": "qa"})
        await early.send_json({"type": "pause", "paused": True})
        await read_until(early, "status", paused=True)
        await early.send_json({"type": "pause", "paused": False})
        await early.send_json({"type": "transcript", "text": ENOUGH_WORDS, "final": True, "utterance": 1})
        tick = await read_until(early, "tick")

        late, first = await hello_page(rig)
        assert [message["type"] for message in first] == ["hello", "show", "composed", "status"]
        assert first[0]["on_screen"] == "types" and first[0]["mode"] == "qa"
        assert first[1]["slide"] == "types" and first[1]["cause"] == "sync"
        assert first[3]["mode"] == "qa" and first[3]["paused"] is False
        # A page that connects after a tick also gets that tick, so its overlay is not empty.
        fifth = await next_json(late)
        assert fifth == tick


async def test_every_hello_is_answered_and_only_to_the_page_that_sent_it(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        quiet = await rig.page()
        ws, first = await hello_page(rig)
        await ws.send_json({"type": "hello", "page": "monitor"})
        again = [await next_json(ws) for _ in range(4)]
        assert [message["type"] for message in again] == ["hello", "show", "composed", "status"]
        for a, b in zip(first, again):
            assert {**a, "t": 0} == {**b, "t": 0}
        await ws.send_json({"type": "hello"})  # the page name is optional
        assert (await next_json(ws))["type"] == "hello"
        assert await drain(quiet) == []


async def test_hello_with_an_unknown_page_name_is_ignored(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        ws = await rig.page()
        await ws.send_json({"type": "hello", "page": "intruder"})
        await ws.send_json({"type": "hello", "page": 7})
        assert await drain(ws) == []
        await ws.send_json({"type": "hello", "page": "bench"})
        assert (await next_json(ws))["type"] == "hello"


async def test_transcript_with_enough_words_leads_to_a_tick(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        await ws.send_json({"type": "transcript", "text": ENOUGH_WORDS, "final": True, "utterance": 1, "source": "typed"})
        tick = await read_until(ws, "tick")
        assert tick["n"] == 1
        assert tick["on_screen"] == "intro" and tick["mode"] == "talk"
        assert tick["just_said"] == ENOUGH_WORDS
        assert tick["simulated"] is True
        assert tick["error"] == ""
        assert tick["questions"] > 0
        assert tick["input_tokens"] is None
        assert tick["totals"] == {"ticks": 1, "failed": 0, "input_tokens": 0, "cost_usd": 0.0}
        assert tick["decision"]["action"] in ("stay", "advance", "jump")


async def test_five_words_are_not_enough_and_six_are(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        await ws.send_json({"type": "transcript", "text": "one two three four five", "final": False, "utterance": 1})
        assert await drain(ws, quiet_s=0.3) == []
        assert (await rig.health())["ticks"] == 0
        await ws.send_json({"type": "transcript", "text": "one two three four five six", "final": False, "utterance": 1})
        tick = await read_until(ws, "tick")
        assert tick["just_said"] == "one two three four five six"


async def test_a_page_that_was_loaded_again_is_heard_as_it_speaks(tmp_path: Path) -> None:
    """A reloaded page counts its utterances from 1 again. The director must not take its words for late repeats."""
    async with running(tmp_path) as rig:
        first, _ = await hello_page(rig)
        await first.send_json({"type": "transcript", "text": ENOUGH_WORDS, "final": True, "utterance": 1})
        await read_until(first, "tick", n=1)
        await first.close()

        async def no_page_left() -> bool:
            return (await rig.health())["pages"] == 0

        await until(no_page_left, what="the first page to be gone")
        second, _ = await hello_page(rig)
        after = "and a language model call costs far more than that"
        await second.send_json({"type": "transcript", "text": after, "final": False, "utterance": 1})
        tick = await read_until(second, "tick", n=2)
        assert tick["just_said"] == f"{ENOUGH_WORDS} {after}"


async def gone(rig: kit.Rig, pages: int = 0) -> None:
    """Wait until the server has noticed that a page closed its connection."""

    async def left() -> bool:
        return (await rig.health())["pages"] == pages

    await until(left, what=f"{pages} pages to be connected")


async def test_a_page_that_connects_again_goes_on_with_its_sentence(tmp_path: Path) -> None:
    """The page lost its connection in the middle of a sentence. The sentence must not be heard twice."""
    async with running(tmp_path) as rig:
        first, _ = await hello_page(rig, load="load-one")
        await first.send_json({"type": "transcript", "text": "the price is quoted per million", "final": False, "utterance": 4})
        await read_until(first, "tick", n=1)
        await first.close()
        await gone(rig)

        # The engine kept running, and every interim carries the whole sentence so far.
        again, _ = await hello_page(rig, load="load-one")
        sentence = "the price is quoted per million input tokens"
        await again.send_json({"type": "transcript", "text": sentence, "final": False, "utterance": 4})
        tick = await read_until(again, "tick", n=2)
        assert tick["just_said"] == sentence
        await again.send_json({"type": "transcript", "text": sentence + " and output is free", "final": True, "utterance": 4})
        tick = await read_until(again, "tick", n=3)
        assert tick["just_said"] == sentence + " and output is free"
        assert rig.director.window.on_this_slide() == sentence + " and output is free"


async def test_a_page_that_was_loaded_again_with_a_new_id_is_a_new_speaker(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        first, _ = await hello_page(rig, load="load-one")
        await first.send_json({"type": "transcript", "text": ENOUGH_WORDS, "final": False, "utterance": 1})
        await read_until(first, "tick", n=1)
        await first.close()
        await gone(rig)

        second, _ = await hello_page(rig, load="load-two")
        after = "and a language model call costs far more than that"
        await second.send_json({"type": "transcript", "text": after, "final": False, "utterance": 1})
        tick = await read_until(second, "tick", n=2)
        assert tick["just_said"] == f"{ENOUGH_WORDS} {after}", "utterance 1 of the new load is not utterance 1 of the old one"


async def test_two_pages_open_at_once_with_their_own_ids_are_both_heard(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        left, _ = await hello_page(rig, load="left-page")
        right, _ = await hello_page(rig, load="right-page")
        say = {"type": "transcript", "final": False, "utterance": 1}
        await left.send_json({**say, "text": "the left page says six words"})
        await read_until(left, "tick", n=1)
        await right.send_json({**say, "text": "and the right page adds its own"})
        tick = await read_until(left, "tick", n=2)
        assert tick["just_said"] == "the left page says six words and the right page adds its own"


async def test_a_hello_with_an_id_that_is_not_one_is_ignored_like_any_wrong_message(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        ws = await rig.page()
        for wrong in ("has spaces", "x" * 65, 7, None, ["a"], "né"):
            await ws.send_json({"type": "hello", "page": "stage", "load": wrong})
        assert await drain(ws, quiet_s=0.3) == []
        await ws.send_json({"type": "hello", "page": "stage", "load": "x" * 64})
        assert (await next_json(ws))["type"] == "hello"


async def test_the_server_remembers_only_so_many_page_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A page whose id was pushed out is a new speaker when it comes back. Nothing grows without bound."""
    monkeypatch.setattr(server_module, "REMEMBERED_PAGES", 2)
    async with running(tmp_path) as rig:
        first, _ = await hello_page(rig, load="one")
        await first.send_json({"type": "transcript", "text": "one two three four five six", "final": False, "utterance": 1})
        await read_until(first, "tick", n=1)
        for other in ("two", "three"):
            await hello_page(rig, load=other)
        await first.close()
        again, _ = await hello_page(rig, load="one")
        await again.send_json({"type": "transcript", "text": "one two three four five six seven", "final": False, "utterance": 1})
        tick = await read_until(again, "tick", n=2)
        assert tick["just_said"] == "one two three four five six one two three four five six seven"


async def test_two_pages_speaking_with_the_same_numbers_are_both_heard(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        left, _ = await hello_page(rig)
        right, _ = await hello_page(rig)
        say = {"type": "transcript", "final": False, "utterance": 1}
        await left.send_json({**say, "text": "the left page says six words"})
        await read_until(left, "tick", n=1)
        await right.send_json({**say, "text": "and the right page adds its own"})
        tick = await read_until(left, "tick", n=2)
        assert tick["just_said"] == "the left page says six words and the right page adds its own"
        await left.send_json({**say, "text": "the left page says six words here", "final": True})
        tick = await read_until(left, "tick", n=3)
        assert tick["just_said"] == "the left page says six words and the right page adds its own here"


@pytest.mark.parametrize("text", ["", "   ", "\n\t", "​"])
async def test_empty_transcript_text_leads_to_nothing(tmp_path: Path, text: str) -> None:
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        for final in (False, True):
            await ws.send_json({"type": "transcript", "text": text, "final": final, "utterance": 1})
        assert await drain(ws, quiet_s=0.3) == []
        health = await rig.health()
        assert health["ticks"] == 0 and health["failed"] == 0 and health["pages"] == 1


async def test_speech_moves_the_slide_and_health_follows(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        await ws.send_json({"type": "key", "action": "next", "slide": "price"})
        await read_until(ws, "show", slide="price", cause="key")
        sentences = [
            "there are three answer types yes or no a choice and a score",
            "the three types of answer the model returns are yes or no a choice and a score",
            "so again three answer types a yes or no answer a choice and a score",
            "those three answer types yes or no a choice and a score are all the model returns",
        ]
        seen: list[dict[str, Any]] = []
        for number, sentence in enumerate(sentences, start=1):
            await ws.send_json({"type": "transcript", "text": sentence, "final": True, "utterance": number})
            await read_until(ws, "tick", n=number, seen=seen)
            if any(m["type"] == "show" and m["cause"] == "rule" for m in seen):
                break
        shows = [m for m in seen if m["type"] == "show" and m["cause"] == "rule"]
        assert [m["slide"] for m in shows] == ["types"], f"the simulated Jev never moved the slide: {seen}"
        assert shows[0]["rule"] and shows[0]["reason"]
        assert (await rig.health())["on_screen"] == "types"


async def test_key_reaches_the_director(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        await ws.send_json({"type": "key", "action": "next", "slide": "price"})
        show = await read_until(ws, "show")
        assert (show["slide"], show["cause"]) == ("price", "key")
        assert (await rig.health())["on_screen"] == "price"

        await ws.send_json({"type": "key", "action": "goto", "slide": "end"})
        assert (await read_until(ws, "show"))["slide"] == "end"
        assert (await rig.health())["on_screen"] == "end"

        # The same slide again is still answered, so the page knows it was heard.
        await ws.send_json({"type": "key", "action": "last", "slide": "end"})
        assert (await read_until(ws, "show"))["cause"] == "key"
        assert (await rig.health())["on_screen"] == "end"


@pytest.mark.parametrize("slide", ["no-such-slide", "composed", "INTRO", "intro ", "../intro", "日本", "x" * 3000])
async def test_key_for_an_unknown_slide_brings_the_page_back_in_line(tmp_path: Path, slide: str) -> None:
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        await ws.send_json({"type": "key", "action": "goto", "slide": "price"})
        await read_until(ws, "show", slide="price")
        await ws.send_json({"type": "key", "action": "goto", "slide": slide})
        show = await read_until(ws, "show")
        assert (show["slide"], show["cause"]) == ("price", "sync")
        assert (await rig.health())["on_screen"] == "price"


async def test_mode_reaches_the_director(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        await ws.send_json({"type": "mode", "mode": "qa"})
        status = await read_until(ws, "status")
        assert status["mode"] == "qa" and status["state"] == "ok"
        assert (await rig.health())["mode"] == "qa"
        await ws.send_json({"type": "mode", "mode": "qa"})  # no change, so no second status
        await ws.send_json({"type": "mode", "mode": "party"})  # not a mode
        await ws.send_json({"type": "mode", "mode": True})
        assert await drain(ws) == []
        assert (await rig.health())["mode"] == "qa"
        await ws.send_json({"type": "mode", "mode": "talk"})
        assert (await read_until(ws, "status"))["mode"] == "talk"
        assert (await rig.health())["mode"] == "talk"


async def test_pause_reaches_the_director_and_stops_the_ticks(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        await ws.send_json({"type": "pause", "paused": True})
        assert (await read_until(ws, "status"))["paused"] is True
        assert (await rig.health())["paused"] is True

        await ws.send_json({"type": "transcript", "text": ENOUGH_WORDS, "final": True, "utterance": 1})
        for wrong in (1, "true", None, "yes"):
            await ws.send_json({"type": "pause", "paused": wrong})  # not booleans: ignored, still paused
        assert await drain(ws, quiet_s=0.3) == []
        health = await rig.health()
        assert health["paused"] is True and health["ticks"] == 0

        await ws.send_json({"type": "pause", "paused": False})
        assert (await read_until(ws, "status"))["paused"] is False
        # What was said during the pause is not asked about after it. The next words are.
        assert await drain(ws, quiet_s=0.3) == []
        assert (await rig.health())["ticks"] == 0
        after = "so back to the slide and to what a call costs"
        await ws.send_json({"type": "transcript", "text": after, "final": True, "utterance": 2})
        tick = await read_until(ws, "tick")
        assert tick["just_said"] == after
        health = await rig.health()
        assert health["paused"] is False and health["ticks"] == 1


def waiting_offer(rig: kit.Rig) -> ComposedOffer:
    """Put a composed slide in the tray the way the rules would, and return it."""
    offer = ComposedOffer(
        blocks=("b-price", "b-speed"), layout="numbers", headline="h-numbers", made_at=rig.director.clock.now()
    )
    rig.director.rules.offer = offer
    return offer


async def test_accept_composed_reaches_the_director(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        await ws.send_json({"type": "key", "action": "goto", "slide": "price"})
        await ws.send_json({"type": "mode", "mode": "qa"})
        await read_until(ws, "status", mode="qa")

        # Nothing is waiting: accepting changes nothing here. The page, which draws a composed slide the
        # moment Enter is pressed, is told which slide is on screen.
        await ws.send_json({"type": "accept_composed"})
        back = await drain(ws)
        assert [(m["type"], m["slide"], m["cause"]) for m in back] == [("show", "price", "sync")]
        assert "html" not in back[0]
        assert (await rig.health())["on_screen"] == "price"

        waiting_offer(rig)
        await ws.send_json({"type": "accept_composed"})
        show = await read_until(ws, "show")
        assert (show["slide"], show["cause"]) == ("composed", "composed")
        assert 'id="composed"' in show["html"]
        assert "$0.04" in show["html"] and "100 ms" in show["html"]
        assert await read_until(ws, "composed") == {"type": "composed", "offer": None}
        assert (await rig.health())["on_screen"] == "composed"

        # A page that connects now is told to draw the composed slide.
        _, first = await hello_page(rig)
        assert first[0]["on_screen"] == "composed"
        assert first[1]["slide"] == "composed" and first[1]["html"] == show["html"]

        # Leaving Q&A mode goes back to the last deck slide.
        await ws.send_json({"type": "mode", "mode": "talk"})
        back = await read_until(ws, "show")
        assert (back["slide"], back["cause"]) == ("price", "sync")
        health = await rig.health()
        assert health["on_screen"] == "price" and health["mode"] == "talk"


async def test_dismiss_composed_reaches_the_director(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        await ws.send_json({"type": "mode", "mode": "qa"})
        await read_until(ws, "status", mode="qa")
        waiting_offer(rig)

        _, first = await hello_page(rig)
        offer = first[2]["offer"]
        assert offer is not None and offer["blocks"] == ["b-price", "b-speed"] and offer["slide"] == "composed"
        assert 0 < offer["expires_in_s"] <= 45.0

        await ws.send_json({"type": "dismiss_composed"})
        await until(lambda: rig.director.rules.offer is None, what="the composed slide to be dismissed")
        _, after = await hello_page(rig)
        assert after[2] == {"type": "composed", "offer": None}
        # Dismissing shows nothing new. An accept afterwards finds nothing to accept, so the page is
        # sent back to the slide on screen, and a second dismissal says nothing.
        await ws.send_json({"type": "dismiss_composed"})
        assert [m for m in await drain(ws) if m["type"] == "show"] == []
        await ws.send_json({"type": "accept_composed"})
        shows = [m for m in await drain(ws) if m["type"] == "show"]
        assert [(m["slide"], m["cause"]) for m in shows] == [("intro", "sync")]
        health = await rig.health()
        assert health["on_screen"] == "intro" and health["mode"] == "qa"


# ------------------------------------------------- messages that are not valid

BROKEN_TEXT = [
    "",
    " ",
    "{",
    "{]",
    "not json",
    "nul\x00l",
    "null",
    "true",
    "42",
    '"hello"',
    "[]",
    '[{"type":"key","action":"next","slide":"end"}]',
    "{}",
    '{"type":null}',
    '{"type":7}',
    '{"type":["key"]}',
    '{"type":"KEY","action":"next","slide":"end"}',
    '{"type":"key "}',
    '{"type":"shutdown"}',
    '{"type":"show","slide":"end","cause":"key"}',
    '{"type":"tick"}',
    '{"type":"status","state":"manual"}',
    '{"type":"key"}',
    '{"type":"key","action":"next"}',
    '{"type":"key","action":"jump","slide":"end"}',
    '{"type":"key","action":"next","slide":""}',
    '{"type":"key","action":"next","slide":3}',
    '{"type":"key","action":"next","slide":["end"]}',
    '{"type":"key","action":"next","slide":null}',
    '{"type":"mode"}',
    '{"type":"mode","mode":"QA"}',
    '{"type":"pause"}',
    '{"type":"pause","paused":"true"}',
    '{"type":"pause","paused":1}',
    '{"type":"transcript"}',
    '{"type":"transcript","text":"' + ENOUGH_WORDS + '"}',
    '{"type":"transcript","text":"' + ENOUGH_WORDS + '","final":"yes"}',
    '{"type":"transcript","text":"' + ENOUGH_WORDS + '","final":1}',
    '{"type":"transcript","text":["' + ENOUGH_WORDS + '"],"final":true}',
    '{"type":"transcript","text":"' + ENOUGH_WORDS + '","final":true,"utterance":-1}',
    '{"type":"transcript","text":"' + ENOUGH_WORDS + '","final":true,"utterance":1.5}',
    '{"type":"transcript","text":"' + ENOUGH_WORDS + '","final":true,"utterance":true}',
    '{"type":"transcript","text":"' + ENOUGH_WORDS + '","final":true,"source":"telepathy"}',
    '{"type":"transcript","text":"' + "word " * 801 + '","final":true}',  # 4005 characters
    '{"type":"transcript","text":"a","final":true,"utterance":1e400}',
    '{"type":"key","action":"next","slide":"end"',
    '{"type":"key","action":"next","slide":"end"}{"type":"pause","paused":true}',
    '{"type":"key","type":"nonsense","action":"next","slide":"end"}',
    "{" * 5000,
    "[" * 20000,
    "﻿" + '{"type":"pause","paused":true}',
    "😀" * 100,
]


async def test_broken_messages_change_nothing_and_break_nothing(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        bad, _ = await hello_page(rig)
        other, _ = await hello_page(rig)
        before = await rig.health()
        for text in BROKEN_TEXT:
            await bad.send_str(text)
        # A valid message after the broken ones is the marker: everything before it has been handled.
        await bad.send_json({"type": "key", "action": "goto", "slide": "types"})
        seen_bad: list[dict[str, Any]] = []
        seen_other: list[dict[str, Any]] = []
        await read_until(bad, "show", slide="types", seen=seen_bad)
        await read_until(other, "show", slide="types", seen=seen_other)
        # Not one of the broken messages caused anything to be sent to either page.
        assert len(seen_bad) == 1 and len(seen_other) == 1
        after = await rig.health()
        assert after == {**before, "on_screen": "types"}
        assert not rig.loop_task.done()


async def test_binary_frames_are_ignored(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        bad, _ = await hello_page(rig)
        other, _ = await hello_page(rig)
        await bad.send_bytes(b"")
        await bad.send_bytes(b"\x00\xff\xfe binary")
        await bad.send_bytes(json.dumps({"type": "key", "action": "goto", "slide": "end"}).encode())
        await bad.send_bytes(json.dumps({"type": "pause", "paused": True}).encode())
        await bad.ping(b"are you there")
        assert await drain(bad) == [] and await drain(other) == []
        health = await rig.health()
        # A command inside a binary frame is not a command.
        assert health["on_screen"] == "intro" and health["paused"] is False and health["pages"] == 2
        await bad.send_json({"type": "key", "action": "goto", "slide": "price"})
        assert (await read_until(other, "show"))["slide"] == "price"


async def test_odd_but_valid_transcripts_do_not_break_the_loop(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        odd: list[dict[str, Any]] = [
            {"type": "transcript", "text": "x" * 4000, "final": True, "utterance": 1},
            {"type": "transcript", "text": "\x00 nul \x00 bytes \x00 in the middle of some words here", "final": True, "utterance": 2},
            {"type": "transcript", "text": "مرحبا שלום 日本語 \U0001f600 café naïve   words", "final": True,
             "utterance": 3},
            {"type": "transcript", "text": ENOUGH_WORDS, "final": True, "utterance": 10**30},
            {"type": "transcript", "text": ENOUGH_WORDS, "final": True, "utterance": 2},  # an earlier number again
            {"type": "transcript", "text": "interim after the final for the same utterance number", "final": False, "utterance": 2},
            {"type": "transcript", "text": ENOUGH_WORDS, "final": True},  # no utterance, no source
            {"type": "transcript", "text": ENOUGH_WORDS, "final": True, "utterance": 0, "source": "replay", "extra": {"deep": [1, 2]}},
            {"type": "transcript", "text": "<script>alert(1)</script> \" ' & < > \\ / these are words too", "final": True, "utterance": 11},
        ]
        for message in odd:
            await ws.send_json(message)
        # A lone half of a surrogate pair cannot be sent as UTF-8, so it travels as a JSON escape.
        await ws.send_str('{"type":"transcript","text":"\\ud83d the price is quoted per million input tokens","final":true,"utterance":12}')
        await ws.send_json({"type": "key", "action": "goto", "slide": "limits"})
        seen: list[dict[str, Any]] = []
        await read_until(ws, "show", slide="limits", seen=seen)
        await ws.send_json({"type": "transcript", "text": "and one more sentence with enough words in it", "final": True, "utterance": 13})
        tick = await read_until(ws, "tick", on_screen="limits", seen=seen)
        assert tick["just_said"] == "and one more sentence with enough words in it"
        health = await rig.health()
        assert health["failed"] == 0 and health["manual"] is False and health["pages"] == 1
        assert health["ticks"] >= 2
        assert not rig.loop_task.done()


async def test_longest_allowed_transcript_is_accepted_and_capped(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        text = ("\U0001f600 " * 2000)[:4000]  # 4000 characters, about 10 000 bytes of UTF-8
        assert len(text) == 4000
        await ws.send_json({"type": "transcript", "text": text + "x", "final": True, "utterance": 1})  # one too many
        assert await drain(ws, quiet_s=0.3) == []
        await ws.send_json({"type": "transcript", "text": ("word " * 800), "final": True, "utterance": 2})  # exactly 4000
        tick = await read_until(ws, "tick")
        assert tick["just_said"].split() == ["word"] * 60  # window.just_said_max_words
        assert (await rig.health())["pages"] == 1


async def test_message_at_the_size_limit(tmp_path: Path) -> None:
    """What happens around MAX_MESSAGE_BYTES, measured: one byte below the limit is read and ignored;
    at the limit and above it the server closes that page's connection with code 1009."""
    assert server_module.MAX_MESSAGE_BYTES == 64 * 1024
    async with running(tmp_path) as rig:
        other, _ = await hello_page(rig)
        bad = await rig.page()
        await until(lambda: len(rig.hub) == 2, what="both pages to be connected")

        await bad.send_str("x" * (server_module.MAX_MESSAGE_BYTES - 1))
        await bad.send_json({"type": "key", "action": "goto", "slide": "price"})
        assert (await read_until(bad, "show"))["slide"] == "price"  # still connected, still heard
        assert (await read_until(other, "show"))["slide"] == "price"

        await bad.send_str("x" * (server_module.MAX_MESSAGE_BYTES + 1))
        closing = await asyncio.wait_for(bad.receive(), WAIT_S)
        assert closing.type == aiohttp.WSMsgType.CLOSE
        assert closing.data == 1009  # "message too big"
        await until(lambda: len(rig.hub) == 1, what="the page that sent too much to be forgotten")

        # The other page is untouched, and the director carries on.
        assert await drain(other) == []
        health = await rig.health()
        assert health["pages"] == 1 and health["on_screen"] == "price" and health["ok"] is True

        # The page can recover by connecting again: nothing is held against it.
        again, first = await hello_page(rig)
        assert [message["type"] for message in first] == ["hello", "show", "composed", "status"]
        assert first[0]["on_screen"] == "price"
        await again.send_json({"type": "key", "action": "goto", "slide": "end"})
        assert (await read_until(other, "show"))["slide"] == "end"


async def test_a_far_too_large_message_closes_only_that_page(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        other, _ = await hello_page(rig)
        bad = await rig.page()
        await until(lambda: len(rig.hub) == 2, what="both pages to be connected")
        huge = json.dumps({"type": "transcript", "text": "word " * 400_000, "final": True})  # 2 MB
        with pytest.raises((ConnectionError, aiohttp.ClientError, asyncio.TimeoutError)):
            await asyncio.wait_for(bad.send_str(huge), WAIT_S)
            closing = await asyncio.wait_for(bad.receive(), WAIT_S)
            assert closing.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR)
            raise ConnectionError("the server closed the connection, as expected")
        await until(lambda: len(rig.hub) == 1, what="the page that sent too much to be forgotten")
        health = await rig.health()
        assert health["ticks"] == 0 and health["pages"] == 1
        await other.send_json({"type": "key", "action": "goto", "slide": "types"})
        assert (await read_until(other, "show"))["slide"] == "types"


async def test_burst_of_200_keys_arrives_in_order_on_both_pages(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        sender = await rig.page()
        other = await rig.page()
        await until(lambda: len(rig.hub) == 2, what="both pages to be connected")
        slides = ["price", "types", "limits", "end", "intro"]
        wanted = [slides[index % len(slides)] for index in range(200)]
        for slide in wanted:
            await sender.send_json({"type": "key", "action": "goto", "slide": slide})
        got_sender = [await next_json(sender) for _ in range(200)]
        got_other = [await next_json(other) for _ in range(200)]
        assert [m["slide"] for m in got_sender] == wanted
        assert got_sender == got_other
        assert all(m["type"] == "show" and m["cause"] == "key" for m in got_sender)
        health = await rig.health()
        assert health["on_screen"] == wanted[-1] and health["pages"] == 2


async def test_burst_of_200_mixed_messages_leaves_the_server_running(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        sender = await rig.page()
        other = await rig.page()
        await until(lambda: len(rig.hub) == 2, what="both pages to be connected")
        words = ENOUGH_WORDS.split()
        for index in range(200):
            kind = index % 5
            if kind == 0:
                text = " ".join(words[: 1 + index % len(words)]) + f" number {index}"
                await sender.send_json({"type": "transcript", "text": text, "final": index % 10 == 0, "utterance": index // 10})
            elif kind == 1:
                await sender.send_str("{broken")
            elif kind == 2:
                await sender.send_json({"type": "pause", "paused": index % 2 == 0})
            elif kind == 3:
                await sender.send_bytes(b"\x00" * 10)
            else:
                await sender.send_json({"type": "mode", "mode": "qa" if index % 2 else "talk"})
        await sender.send_json({"type": "pause", "paused": False})
        await sender.send_json({"type": "mode", "mode": "talk"})
        await sender.send_json({"type": "key", "action": "goto", "slide": "end"})
        seen_sender: list[dict[str, Any]] = []
        seen_other: list[dict[str, Any]] = []
        await read_until(sender, "show", slide="end", seen=seen_sender)
        await read_until(other, "show", slide="end", seen=seen_other)
        assert seen_sender == seen_other
        assert {m["type"] for m in seen_sender} <= {"status", "tick", "show", "composed"}
        health = await rig.health()
        assert (health["on_screen"], health["mode"], health["paused"], health["pages"]) == ("end", "talk", False, 2)
        assert health["failed"] == 0 and not rig.loop_task.done()


# ------------------------------------------------------------- two pages


async def test_two_pages_receive_every_broadcast_in_the_same_order(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        one = await rig.page()
        two = await rig.page()
        await until(lambda: len(rig.hub) == 2, what="both pages to be connected")
        await one.send_json({"type": "key", "action": "next", "slide": "price"})
        await two.send_json({"type": "mode", "mode": "qa"})
        await one.send_json({"type": "pause", "paused": True})
        await two.send_json({"type": "pause", "paused": False})
        await one.send_json({"type": "transcript", "text": ENOUGH_WORDS, "final": True, "utterance": 1})
        seen_one: list[dict[str, Any]] = []
        seen_two: list[dict[str, Any]] = []
        await read_until(one, "tick", seen=seen_one)
        await two.send_json({"type": "mode", "mode": "talk"})
        await two.send_json({"type": "key", "action": "goto", "slide": "end"})
        await read_until(one, "show", slide="end", seen=seen_one)
        await read_until(two, "show", slide="end", seen=seen_two)
        assert seen_one == seen_two
        kinds = [m["type"] for m in seen_one]
        assert kinds.count("show") == 2 and kinds.count("tick") >= 1
        assert kinds.count("status") == 4  # qa, paused, resumed, talk
        assert kinds[0] == "show" and kinds[-1] == "show"


async def test_a_page_that_closes_is_forgotten_and_the_rest_carry_on(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        stays = await rig.page()
        leaves = await rig.page()
        await until(lambda: len(rig.hub) == 2, what="both pages to be connected")
        await leaves.close()
        await until(lambda: len(rig.hub) == 0 or len(rig.hub) == 1, what="the closed page to be forgotten")
        await until(lambda: len(rig.hub) == 1, what="the closed page to be forgotten")
        await stays.send_json({"type": "key", "action": "goto", "slide": "types"})
        assert (await read_until(stays, "show"))["slide"] == "types"
        assert (await rig.health())["pages"] == 1


async def test_a_page_that_vanishes_without_goodbye_is_forgotten(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        stays = await rig.page()
        vanishing = await DeafPage.connect(rig.port)
        await until(lambda: len(rig.hub) == 2, what="both pages to be connected")
        vanishing.close()  # no closing handshake: the socket is simply gone
        await until(lambda: len(rig.hub) == 1, what="the vanished page to be forgotten")
        await stays.send_json({"type": "key", "action": "goto", "slide": "types"})
        assert (await read_until(stays, "show"))["slide"] == "types"
        assert (await rig.health())["pages"] == 1


async def test_many_pages_connect_and_leave(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        pages = [await rig.page() for _ in range(25)]
        await until(lambda: len(rig.hub) == 25, what="25 pages to be connected")
        await pages[0].send_json({"type": "key", "action": "goto", "slide": "limits"})
        shows = await asyncio.wait_for(asyncio.gather(*(read_until(page, "show") for page in pages)), WAIT_S)
        assert all(show["slide"] == "limits" for show in shows)
        await asyncio.gather(*(page.close() for page in pages))
        await until(lambda: len(rig.hub) == 0, what="every page to be forgotten")
        assert (await rig.health())["pages"] == 0


async def stall(rig: kit.Rig, good: aiohttp.ClientWebSocketResponse, *, rounds: int = 120) -> tuple[list[float], list[int]]:
    """Broadcast large messages until the hub has forgotten the page that does not read.

    Returns how long each broadcast took and the numbers the good page received.
    """
    received: list[int] = []

    async def reader() -> None:
        async for frame in good:
            received.append(json.loads(frame.data)["n"])

    task = asyncio.create_task(reader())
    took: list[float] = []
    try:
        for number in range(rounds):
            started = time.monotonic()
            await asyncio.wait_for(rig.hub.broadcast({"type": "test", "n": number, "pad": "x" * 200_000}), WAIT_S)
            took.append(time.monotonic() - started)
            if len(rig.hub) == 1:
                break
        # A few more after the stuck page is gone: these must be fast again.
        for number in range(len(took), len(took) + 5):
            started = time.monotonic()
            await asyncio.wait_for(rig.hub.broadcast({"type": "test", "n": number, "pad": "x" * 200_000}), WAIT_S)
            took.append(time.monotonic() - started)
        await until(lambda: len(received) == len(took), what="the good page to receive every broadcast")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return took, received


async def test_a_page_that_stops_reading_is_dropped_and_delays_the_other_only_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server_module, "SEND_TIMEOUT_S", 0.3)
    async with running(tmp_path) as rig:
        good = await rig.page(max_msg_size=0)
        deaf = await DeafPage.connect(rig.port)
        try:
            await until(lambda: len(rig.hub) == 2, what="both pages to be connected")
            took, received = await stall(rig, good)
            assert len(rig.hub) == 1, "the page that never reads was not dropped"
            assert (await rig.health())["pages"] == 1
            # The good page got everything, in order.
            assert received == list(range(len(took)))
            # No broadcast waited longer than the timeout (plus a margin for a busy test machine) ...
            assert max(took) < 0.3 + 0.5, f"a broadcast took {max(took):.2f} s"
            # ... exactly one broadcast waited for the stuck page at all, and it did wait the full time.
            slow = [seconds for seconds in took if seconds >= 0.25]
            assert len(slow) == 1, f"broadcasts that waited: {slow}"
            assert all(seconds < 0.25 for seconds in took[-5:])
        finally:
            deaf.close()


async def test_a_dropped_page_is_disconnected_so_that_it_can_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page the hub gave up on must not stay half connected: still able to drive the slides, never told anything.

    The page shows a frozen overlay and has no reason to reconnect unless the server closes its connection.
    """
    monkeypatch.setattr(server_module, "SEND_TIMEOUT_S", 0.3)
    async with running(tmp_path) as rig:
        good = await rig.page(max_msg_size=0)
        deaf = await DeafPage.connect(rig.port)
        try:
            await until(lambda: len(rig.hub) == 2, what="both pages to be connected")
            await stall(rig, good)
            assert len(rig.hub) == 1
            # The page wakes up and reads what piled up. The server should have closed the connection.
            loop = asyncio.get_running_loop()
            closed = False
            deadline = loop.time() + 3.0
            while loop.time() < deadline:
                try:
                    chunk = await asyncio.wait_for(loop.sock_recv(deaf.sock, 1 << 20), 1.0)
                except (asyncio.TimeoutError, ConnectionError):
                    break
                if not chunk:
                    closed = True
                    break
            if not closed:
                # Still connected: what it sends is still obeyed, although it will never hear the answer.
                await deaf.send_text(json.dumps({"type": "key", "action": "goto", "slide": "end"}))
                await asyncio.sleep(0.2)
                on_screen = (await rig.health())["on_screen"]
                pytest.fail(
                    "The page the hub dropped is still connected. /api/health counts 1 page while 2 connections "
                    f"are open, and a key from the dropped page still moved the slide (on_screen is {on_screen!r})."
                )
        finally:
            deaf.close()


# ---------------------------------------------------------------- shutdown


class CountingJev(SimulatedJev):
    """The simulated Jev, counting how often it was closed."""

    closed = 0

    async def aclose(self) -> None:
        self.closed += 1
        await super().aclose()


async def watch(ws: aiohttp.ClientWebSocketResponse, log: list[Any]) -> None:
    """Read a page the way a browser does, answering the closing handshake, and note how it ended."""
    while True:
        frame = await ws.receive()
        if frame.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED,
                          aiohttp.WSMsgType.ERROR):
            log.append(frame.type)
            return


async def test_shutdown_ends_the_loop_closes_pages_and_the_jev_client(tmp_path: Path) -> None:
    loop = asyncio.get_running_loop()
    before = set(asyncio.all_tasks())
    problems: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _loop, context: problems.append(context))
    try:
        deck = make_deck()
        jev = CountingJev(deck)
        rig = await kit.start_rig(tmp_path, jev=jev, deck=deck, shutdown_timeout=0.2)
        pages = [await rig.page(hello=True) for _ in range(2)]
        ends: list[Any] = []
        watchers = [asyncio.create_task(watch(page, ends)) for page in pages]
        await pages[0].send_json({"type": "transcript", "text": ENOUGH_WORDS, "final": True, "utterance": 1})
        await until(lambda: rig.director.ticks == 1, what="the first tick")
        assert not rig.loop_task.done() and jev.closed == 0

        await asyncio.wait_for(rig.server.close(), 10.0)

        assert rig.loop_task.done()
        assert not rig.loop_task.cancelled() and rig.loop_task.exception() is None
        assert jev.closed == 1
        assert len(rig.hub) == 0
        await asyncio.wait_for(asyncio.gather(*watchers), WAIT_S)
        assert len(ends) == 2 and all(page.closed for page in pages)
        # The server is gone: a new request cannot connect.
        with pytest.raises(aiohttp.ClientError):
            await rig.session.get(rig.url("/api/health"))
        await rig.close()

        await asyncio.sleep(0.05)
        left = [task for task in asyncio.all_tasks() - before if task is not asyncio.current_task() and not task.done()]
        assert left == [], f"tasks still running after shutdown: {left}"
        gc.collect()
        await asyncio.sleep(0)
        assert problems == [], f"the event loop reported: {problems}"
    finally:
        loop.set_exception_handler(None)


async def test_shutdown_without_pages_or_ticks(tmp_path: Path) -> None:
    deck = make_deck()
    jev = CountingJev(deck)
    rig = await kit.start_rig(tmp_path, jev=jev, deck=deck)
    started = time.monotonic()
    await rig.close()
    assert time.monotonic() - started < 2.0
    assert rig.loop_task.done() and rig.loop_task.exception() is None
    assert jev.closed == 1


async def test_shutdown_during_a_slow_request_to_jev(tmp_path: Path) -> None:
    deck = make_deck()
    jev = CountingJev(deck, latency_ms=600.0)
    rig = await kit.start_rig(tmp_path, jev=jev, deck=deck, settings=fast_settings(tick={"timeout_s": 2.0}))
    ws = await rig.page()
    await ws.send_json({"type": "transcript", "text": ENOUGH_WORDS, "final": True, "utterance": 1})
    await until(lambda: rig.director._n == 1, what="the request to Jev to start")  # noqa: SLF001
    await ws.close()
    started = time.monotonic()
    await rig.close()
    assert time.monotonic() - started < 3.0
    assert rig.loop_task.done() and rig.loop_task.exception() is None
    assert jev.closed == 1


async def test_shutdown_does_not_wait_for_connected_pages(tmp_path: Path) -> None:
    """Ctrl+C with the stage page open has to stop the director at once.

    aiohttp waits `shutdown_timeout` (60 seconds by default in `web.run_app`) for open requests
    to finish before it runs the cleanup step. A WebSocket never finishes by itself, so the
    server has to close its pages before that wait, in `on_shutdown`.
    """
    rig = await kit.start_rig(tmp_path, shutdown_timeout=3.0)
    page = await rig.page(hello=True)
    ends: list[Any] = []
    watcher = asyncio.create_task(watch(page, ends))
    await until(lambda: len(rig.hub) == 1, what="the page to be connected")
    started = time.monotonic()
    await asyncio.wait_for(rig.server.close(), 30.0)
    took = time.monotonic() - started
    await asyncio.wait_for(watcher, WAIT_S)
    code = page.close_code
    await rig.close()
    assert took < 1.5, f"shutdown took {took:.1f} s with one page connected and shutdown_timeout=3.0"
    # 1000 and 1001 are an orderly goodbye; 1006 means the connection was cut without one.
    assert code in (1000, 1001), f"the page saw close code {code}"


# ------------------------------------------------------ the key stays here

MARKER = "sk-MARKER-7f3a9c-do-not-leak"


def free_port() -> int:
    """A port on this computer that nothing listens on."""
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def everything_the_server_says(rig: kit.Rig) -> list[bytes]:
    """Every answer on every route, and every WebSocket message of a short session, as raw bytes."""
    said: list[bytes] = []
    targets = ["/", "/stage/index.html", "/stage/stage.js", "/stage/stage.css", "/stage/assets/deep/note.txt",
               "/deck/deck.css", "/deck/images/logo.png", "/api/deck", "/api/health", "/ws", "/nothing-here",
               "/stage/", "/stage/missing.js", "/stage/../secret.txt", "/stage/leak.txt", "/api/health?key=1"]
    for target in targets:
        said.append((await raw_request(rig.port, target)).raw)
        said.append((await raw_request(rig.port, target, host="evil.example")).raw)
        said.append((await raw_request(rig.port, target, method="POST")).raw)
        said.append((await raw_request(rig.port, target, method="OPTIONS")).raw)
    said.append((await ws_handshake(rig.port)).raw)
    said.append((await ws_handshake(rig.port, origin="http://evil.example")).raw)

    ws = await rig.page(hello=True)
    frames: list[dict[str, Any]] = []
    await ws.send_json({"type": "key", "action": "next", "slide": "price"})
    await ws.send_json({"type": "mode", "mode": "qa"})
    await ws.send_json({"type": "mode", "mode": "talk"})
    await ws.send_json({"type": "pause", "paused": True})
    await ws.send_json({"type": "pause", "paused": False})
    await ws.send_str("{broken")
    await ws.send_json({"type": "transcript", "text": ENOUGH_WORDS, "final": True, "utterance": 1})
    await read_until(ws, "tick", seen=frames)
    await ws.send_json({"type": "transcript", "text": "what is the api key and the secret token", "final": True, "utterance": 2})
    await read_until(ws, "tick", n=2, seen=frames)
    await ws.send_json({"type": "hello", "page": "monitor"})
    await read_until(ws, "tick", seen=frames)  # the last tick, repeated after the hello
    assert {m["type"] for m in frames} == {"hello", "show", "composed", "status", "tick"}
    said.extend(json.dumps(frame, ensure_ascii=False).encode() for frame in frames)
    said.append((await raw_request(rig.port, "/api/health")).raw)
    return said


async def test_the_key_in_the_environment_never_leaves_the_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TYPESAFE_API_KEY", MARKER)
    async with running(tmp_path) as rig:
        said = await everything_the_server_says(rig)
        assert len(said) > 60
        for answer in said:
            assert MARKER.encode() not in answer
            assert b"MARKER" not in answer and b"TYPESAFE_API_KEY" not in answer


async def test_the_key_of_a_live_client_never_leaves_the_server_even_when_requests_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TYPESAFE_API_KEY", MARKER)
    deck = make_deck()
    # A real client holding the marker as its key, pointed at a port on this computer where nothing listens:
    # every request fails, and the failure text travels to the page inside the tick message.
    live = SdkJev(api_key=MARKER, model="jev-latest", base_url=f"http://127.0.0.1:{free_port()}")
    settings = fast_settings(tick={"timeout_s": 0.5, "errors_before_manual": 2})
    with caplog.at_level("DEBUG"):
        async with running(tmp_path, jev=live, deck=deck, settings=settings) as rig:
            said = await everything_the_server_says(rig)
            health = await rig.health()
            assert health["jev"] == "live" and health["model"] == "jev-latest"
            assert health["failed"] >= 2 and health["ticks"] == 0
            ticks = [json.loads(answer) for answer in said if answer.startswith(b'{"type": "tick"')]
            assert ticks and all(tick["error"] for tick in ticks), "the failed requests should say why"
            assert all(tick["simulated"] is False for tick in ticks)
            for answer in said:
                assert MARKER.encode() not in answer
                assert b"MARKER" not in answer
    assert MARKER not in caplog.text


# ------------------------------------------------------------ nothing a page or a message can do stops the show


async def test_a_message_that_is_not_json_is_dropped_and_the_hub_carries_on(tmp_path: Path) -> None:
    """The builders never return NaN, but if one ever did, the hub must log and drop that message, not fail."""
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        await asyncio.wait_for(rig.hub.broadcast({"type": "tick", "t": float("nan")}), WAIT_S)
        page = next(iter(rig.hub._pages))  # noqa: SLF001
        assert await rig.hub.send_to(page, {"type": "tick", "t": float("inf")}) is False
        assert len(rig.hub) == 1, "a message that cannot be sent is not the page's fault"
        assert await drain(ws) == []
        await ws.send_json({"type": "key", "action": "goto", "slide": "price"})
        assert (await read_until(ws, "show"))["slide"] == "price"


async def test_a_failure_while_handling_one_message_does_not_end_the_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        real = rig.director.handle
        secret = "the words of the talk that must not be logged in full " * 20

        async def handle_once_badly(message: Any, page: int = 0) -> None:
            if getattr(message, "text", "") == secret:
                raise RuntimeError("a bug in the director")
            await real(message, page)

        monkeypatch.setattr(rig.director, "handle", handle_once_badly)
        await ws.send_json({"type": "transcript", "text": secret, "final": True, "utterance": 1})
        await ws.send_json({"type": "key", "action": "goto", "slide": "types"})
        assert (await read_until(ws, "show"))["slide"] == "types"
        assert (await rig.health())["pages"] == 1 and not rig.loop_task.done()
        logged = [record for record in caplog.records if record.name == "director.server"]
        assert logged, "the failure was not logged"
        assert all(secret not in record.getMessage() for record in logged)


async def test_a_flood_from_one_page_does_not_starve_the_tick_loop(tmp_path: Path) -> None:
    """A burst of frames is read without waiting; the handler has to let the loop run in between."""
    async with running(tmp_path) as rig:
        ws, _ = await hello_page(rig)
        await ws.send_json({"type": "transcript", "text": ENOUGH_WORDS, "final": True, "utterance": 1})
        for _ in range(299):
            await ws.send_json({"type": "pause", "paused": False})  # no change: the director is not paused
        # Once this last frame is handled no tick can start, so the tick must have started in between.
        await ws.send_json({"type": "pause", "paused": True})
        tick = await read_until(ws, "tick", timeout=WAIT_S)
        assert tick["just_said"] == ENOUGH_WORDS
        assert (await rig.health())["pages"] == 1


async def test_shutdown_closes_a_page_that_does_not_answer_the_goodbye(tmp_path: Path) -> None:
    """A page that never reads cannot hold up Ctrl+C: its connection is cut."""
    rig = await kit.start_rig(tmp_path, shutdown_timeout=3.0)
    deaf = await DeafPage.connect(rig.port)
    try:
        await until(lambda: len(rig.hub) == 1, what="the page to be connected")
        started = time.monotonic()
        await asyncio.wait_for(rig.server.close(), 30.0)
        took = time.monotonic() - started
        assert took < server_module.CLOSE_TIMEOUT_S + 1.0, f"shutdown took {took:.1f} s"
        assert rig.loop_task.done() and rig.loop_task.exception() is None
    finally:
        deaf.close()
        await rig.close()
