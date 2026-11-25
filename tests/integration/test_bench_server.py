"""Tests of director/bench/server.py: the benchmark page's server, against the contract.

The stage folder and the results folder live in tmp_path, so nothing here touches the real
stage/ folder (where stage/bench.html is being built by a colleague) or bench-results/.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from director.bench import results
from director.bench.server import NOT_BUILT_PAGE, RESULTS, BenchConfig, build_app

WAIT = 10.0


def result_body(**changes: Any) -> dict[str, Any]:
    """A valid body as the page posts it."""
    body: dict[str, Any] = {
        "version": 1,
        "label": "Desk run",
        "started": "2026-11-25T16:37:30.123Z",
        "user_agent": "Mozilla/5.0 Chrome/158",
        "seconds": 3.0,
        "passage": "Jev picks the slide.",
        "terms": ["Jev"],
        "engines": {
            "chrome": {
                "events": [{"t": 1.0, "text": "Jev picks the slide", "final": True, "utterance": 1}],
                "statuses": [{"t": 0.0, "state": "listening", "detail": ""}],
                "capabilities": {"supported": True},
                "error": "",
            },
            "whisper": {
                "events": [],
                "statuses": [],
                "capabilities": {},
                "error": "The Whisper server was not running.",
            },
        },
    }
    body.update(changes)
    return body


@pytest.fixture
def stage(tmp_path: Path) -> Path:
    folder = tmp_path / "stage"
    (folder / "stt").mkdir(parents=True)
    (folder / "bench.js").write_text("export const x = 1;\n", encoding="utf-8")
    (folder / "stt" / "core.js").write_text("export const y = 2;\n", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("outside", encoding="utf-8")
    return folder


async def make_client(tmp_path: Path, stage: Path, host: str = "127.0.0.1", seen: list | None = None) -> TestClient:
    config = BenchConfig(
        passage="Jev picks the slide.",
        terms=["Jev", "Noul"],
        engines=["chrome", "whisper"],
        whisper_url="ws://localhost:8000/asr",
        label="Desk run",
        results_dir=tmp_path / "work" / "bench-results",
        base_dir=tmp_path / "work",
    )
    app = build_app(
        config,
        stage_dir=stage,
        host=host,
        on_result=(lambda path, data: seen.append((path, data))) if seen is not None else None,
    )
    client = TestClient(TestServer(app, host="127.0.0.1"))
    await client.start_server()
    return client


@pytest.fixture
async def client(tmp_path: Path, stage: Path) -> Any:
    c = await make_client(tmp_path, stage)
    yield c
    await c.close()


def origin(client: TestClient) -> str:
    return f"http://127.0.0.1:{client.port}"


# ------------------------------------------------------------------- the page


async def test_the_index_says_the_page_is_not_built_yet(client: TestClient) -> None:
    response = await client.get("/")
    assert response.status == 200
    assert response.content_type == "text/html"
    text = await response.text()
    assert text == NOT_BUILT_PAGE
    assert "The benchmark page is not built yet" in text
    assert response.headers["Cache-Control"] == "no-cache"


async def test_the_index_serves_bench_html_once_it_exists(client: TestClient, stage: Path) -> None:
    (stage / "bench.html").write_text("<!doctype html><title>Bench</title>", encoding="utf-8")
    response = await client.get("/")
    assert response.status == 200
    assert await response.text() == "<!doctype html><title>Bench</title>"
    assert response.headers["Cache-Control"] == "no-cache"


async def test_stage_files_are_served(client: TestClient) -> None:
    response = await client.get("/stage/bench.js")
    assert response.status == 200 and "export const x" in await response.text()
    response = await client.get("/stage/stt/core.js")
    assert response.status == 200 and "export const y" in await response.text()
    assert response.headers["Cache-Control"] == "no-cache"


@pytest.mark.parametrize(
    "path",
    [
        "/stage/",
        "/stage/stt/",
        "/stage/missing.js",
        "/stage/../secret.txt",
        "/stage/%2e%2e/secret.txt",
        "/stage/..%2fsecret.txt",
        "/nothing",
    ],
)
async def test_no_listing_no_escape_and_unknown_routes(client: TestClient, path: str) -> None:
    response = await client.get(path)
    assert response.status in (403, 404)
    assert "outside" not in await response.text()


async def test_a_symbolic_link_out_of_the_folder_is_not_followed(
    client: TestClient, stage: Path, tmp_path: Path
) -> None:
    os.symlink(tmp_path / "secret.txt", stage / "link.txt")
    response = await client.get("/stage/link.txt")
    assert response.status in (403, 404)
    assert "outside" not in await response.text()


# ------------------------------------------------------------------- config


async def test_config_follows_the_contract(client: TestClient) -> None:
    response = await client.get("/api/bench/config")
    assert response.status == 200
    assert await response.json() == {
        "version": 1,
        "passage": "Jev picks the slide.",
        "terms": ["Jev", "Noul"],
        "engines": ["chrome", "whisper"],
        "whisper_url": "ws://localhost:8000/asr",
        "lang": "en-US",
        "label": "Desk run",
    }
    assert response.headers["Cache-Control"] == "no-cache"


# ------------------------------------------------------------------- results


async def test_a_posted_result_is_stored_with_a_server_chosen_name(tmp_path: Path, stage: Path) -> None:
    seen: list = []
    client = await make_client(tmp_path, stage, seen=seen)
    try:
        response = await client.post(
            "/api/bench/result", json=result_body(label="../../escape me"), headers={"Origin": origin(client)}
        )
        assert response.status == 200
        saved = (await response.json())["saved"]
        assert saved.startswith("bench-results" + os.sep)
        assert saved.endswith("-escape-me.json")
        path = tmp_path / "work" / saved
        stored = json.loads(path.read_text(encoding="utf-8"))
        assert stored["source"] == "page"
        assert stored["saved_at"].endswith("Z")
        assert stored["engines"]["whisper"]["error"] == "The Whisper server was not running."
        assert results.load(path)["label"] == "../../escape me"
        assert list((tmp_path / "work" / "bench-results").iterdir()) == [path]
        queued_path, queued = await asyncio.wait_for(client.app[RESULTS].get(), WAIT)
        assert queued_path == path and queued["source"] == "page"
        assert seen and seen[0][0] == path
    finally:
        await client.close()


async def test_a_post_without_an_origin_is_accepted(client: TestClient) -> None:
    response = await client.post("/api/bench/result", json=result_body())
    assert response.status == 200


@pytest.mark.parametrize("bad", ["http://evil.example", "null", "http://127.0.0.1:1", "garbage", "http://[::1"])
async def test_a_post_from_another_origin_is_refused(client: TestClient, tmp_path: Path, bad: str) -> None:
    response = await client.post("/api/bench/result", json=result_body(), headers={"Origin": bad})
    assert response.status == 403
    assert "own benchmark page" in (await response.json())["error"]
    assert not (tmp_path / "work" / "bench-results").exists()


async def test_broken_json_and_a_wrong_body_are_400_with_a_sentence(client: TestClient) -> None:
    response = await client.post("/api/bench/result", data=b"{oops", headers={"Content-Type": "application/json"})
    assert response.status == 400
    assert (await response.json()) == {"error": "The result is not valid JSON."}
    response = await client.post("/api/bench/result", json=result_body(version=7))
    assert response.status == 400
    assert (await response.json())["error"] == "The result field 'version' must be 1."
    response = await client.post("/api/bench/result", json=[1, 2])
    assert response.status == 400
    assert "must be a JSON object" in (await response.json())["error"]
    response = await client.post("/api/bench/result", data=b"\xff\xfe", headers={"Content-Type": "application/json"})
    assert response.status == 400


async def test_a_body_that_is_not_json_by_type_is_refused(client: TestClient) -> None:
    response = await client.post(
        "/api/bench/result", data=json.dumps(result_body()), headers={"Content-Type": "text/plain"}
    )
    assert response.status == 400
    assert "Content-Type application/json" in (await response.json())["error"]


async def test_a_body_over_4_mb_is_413(client: TestClient, tmp_path: Path) -> None:
    big = result_body(passage="x" * (4 * 1024 * 1024 + 10))
    response = await client.post("/api/bench/result", json=big)
    assert response.status == 413
    assert not (tmp_path / "work" / "bench-results").exists()


async def test_a_chunked_body_over_4_mb_is_413(client: TestClient) -> None:
    async def chunks() -> Any:
        for _ in range(5):
            yield b"x" * (1024 * 1024)

    response = await client.post("/api/bench/result", data=chunks(), headers={"Content-Type": "application/json"})
    assert response.status == 413


async def test_a_body_just_under_the_limit_is_stored(client: TestClient) -> None:
    body = result_body()
    size = len(json.dumps(body).encode())
    body["passage"] = "y" * (results.MAX_BODY_BYTES - size - 100)
    response = await client.post(
        "/api/bench/result", data=json.dumps(body), headers={"Content-Type": "application/json"}
    )
    assert response.status == 200


async def test_get_on_the_result_route_is_not_allowed(client: TestClient) -> None:
    response = await client.get("/api/bench/result")
    assert response.status == 405


# ------------------------------------------------------------------- the host check


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]", "localhost:8766", "127.0.0.1:9"])
async def test_local_host_names_pass(client: TestClient, host: str) -> None:
    response = await client.get("/api/bench/config", headers={"Host": host})
    assert response.status == 200


@pytest.mark.parametrize("host", ["evil.example", "127.0.0.1.evil.example", "localhost.evil.example:8766"])
async def test_foreign_host_names_are_refused_on_every_route(client: TestClient, host: str) -> None:
    for method, path in (
        ("GET", "/"),
        ("GET", "/api/bench/config"),
        ("GET", "/stage/bench.js"),
        ("POST", "/api/bench/result"),
    ):
        response = await client.request(method, path, headers={"Host": host}, json=result_body())
        assert response.status == 403, (method, path)
        assert response.headers["Cache-Control"] == "no-cache"


async def test_a_server_on_all_addresses_takes_any_host(tmp_path: Path, stage: Path) -> None:
    client = await make_client(tmp_path, stage, host="0.0.0.0")
    try:
        response = await client.get("/api/bench/config", headers={"Host": "laptop.local"})
        assert response.status == 200
    finally:
        await client.close()


async def test_a_missing_stage_folder_still_serves_the_notice(tmp_path: Path) -> None:
    client = await make_client(tmp_path, tmp_path / "no-stage")
    try:
        assert (await client.get("/")).status == 200
        assert (await client.get("/stage/bench.js")).status == 404
    finally:
        await client.close()
