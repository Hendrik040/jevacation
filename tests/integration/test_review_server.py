"""Tests for the review page's routes on the deck server: /review and /api/review/*.

Each test starts the real server (simulated Jev, small test deck) on a free port of this computer.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import aiohttp

from tests.integration.server_kit import running

SMALL_DECK = Path(__file__).resolve().parents[1] / "fixtures" / "deck_small"
PIN = {"slide": "intro", "slide_title": "Intro", "kind": "pin", "at": {"x": 10, "y": 20}, "comment": "shorter?"}


def notes_file(root: Path) -> Path:
    return root / "review" / "notes.json"


async def post(rig: Any, body: Any, **kwargs: Any) -> aiohttp.ClientResponse:
    data = body if isinstance(body, (bytes, str)) else json.dumps(body)
    headers = {"Content-Type": "application/json", "Origin": f"http://{rig.authority}"}
    headers.update(kwargs.pop("headers", {}))
    response = await rig.session.post(rig.url("/api/review/notes"), data=data, headers=headers, **kwargs)
    await response.read()
    return response


async def test_review_page_is_served(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        (rig.site.stage_dir / "review.html").write_text("<p>review page</p>", encoding="utf-8")
        response = await rig.get("/review")
        assert response.status == 200
        assert "review page" in await response.text()


async def test_review_deck_is_read_fresh(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        shutil.copytree(SMALL_DECK, rig.site.deck_dir, dirs_exist_ok=True)
        first = await (await rig.get("/api/review/deck")).json()
        assert [slide["id"] for slide in first["slides"]][0] == "intro"
        slide = rig.site.deck_dir / "project" / "slides" / "intro.html"
        slide.write_text(slide.read_text(encoding="utf-8").replace("</section>", "<p>fresh words</p></section>"), encoding="utf-8")
        second = await (await rig.get("/api/review/deck")).json()
        assert "fresh words" in second["slides"][0]["html"]
        assert "fresh words" not in first["slides"][0]["html"]


async def test_a_broken_deck_is_reported(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await rig.get("/api/review/deck")
        assert response.status == 500
        assert (await response.json())["error"]


async def test_notes_start_empty(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await rig.get("/api/review/notes")
        assert response.status == 200
        assert await response.json() == {"version": 1, "notes": []}


async def test_a_note_is_added_and_saved(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await post(rig, {"op": "add", "note": PIN})
        assert response.status == 200
        body = await response.json()
        assert body["note"]["id"] == "n1"
        assert body["notes"]["notes"][0]["comment"] == "shorter?"
        on_disk = json.loads(notes_file(tmp_path).read_text(encoding="utf-8"))
        assert on_disk == body["notes"]
        assert await (await rig.get("/api/review/notes")).json() == on_disk


async def test_an_edit_to_the_file_between_two_posts_is_kept(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        await post(rig, {"op": "add", "note": PIN})
        doc = json.loads(notes_file(tmp_path).read_text(encoding="utf-8"))
        doc["notes"][0]["status"] = "done"
        doc["notes"][0]["reply"] = "fixed"
        notes_file(tmp_path).write_text(json.dumps(doc), encoding="utf-8")
        response = await post(rig, {"op": "add", "note": dict(PIN, comment="second")})
        assert response.status == 200
        notes = json.loads(notes_file(tmp_path).read_text(encoding="utf-8"))["notes"]
        assert [note["id"] for note in notes] == ["n1", "n2"]
        assert notes[0]["status"] == "done" and notes[0]["reply"] == "fixed"


async def test_post_from_another_origin_is_refused(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await post(rig, {"op": "add", "note": PIN}, headers={"Origin": "http://evil.example"})
        assert response.status == 403
        assert not notes_file(tmp_path).exists()


async def test_post_needs_json(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await post(rig, json.dumps({"op": "add", "note": PIN}), headers={"Content-Type": "text/plain"})
        assert response.status == 415
        assert not notes_file(tmp_path).exists()


async def test_post_over_the_limit_is_refused(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await post(rig, {"op": "add", "note": dict(PIN, comment="x" * 300_000)})
        assert response.status == 413
        assert not notes_file(tmp_path).exists()


async def test_a_long_stroke_under_the_limit_is_accepted(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        points = [[1000 + (i % 900) + 0.25, 1000 + (i % 80) + 0.25] for i in range(5000)]
        stroke = {"slide": "intro", "kind": "stroke", "points": points, "box": {"x": 0, "y": 0, "w": 1919, "h": 1079}}
        body = json.dumps({"op": "add", "note": stroke})
        assert len(body) > 64 * 1024  # bigger than the app-wide client_max_size
        response = await post(rig, body)
        assert response.status == 200


async def test_a_bad_operation_is_refused_with_its_reason(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await post(rig, {"op": "add", "note": {"slide": "intro", "kind": "pin"}})
        assert response.status == 400
        assert "at" in (await response.json())["error"]
        response = await post(rig, b"{not json")
        assert response.status == 400


async def test_an_invalid_notes_file_is_reported_and_kept(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        notes_file(tmp_path).parent.mkdir(parents=True)
        notes_file(tmp_path).write_text("{oops", encoding="utf-8")
        response = await rig.get("/api/review/notes")
        assert response.status == 500
        assert "notes.json" in (await response.json())["error"]
        response = await post(rig, {"op": "add", "note": PIN})
        assert response.status == 500
        assert notes_file(tmp_path).read_text(encoding="utf-8") == "{oops"


async def test_review_routes_are_no_cache(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        (rig.site.stage_dir / "review.html").write_text("<p>review</p>", encoding="utf-8")
        for path in ("/review", "/api/review/notes", "/api/review/deck"):
            response = await rig.get(path)
            assert response.headers.get("Cache-Control") == "no-cache", path
        response = await post(rig, {"op": "add", "note": PIN})
        assert response.headers.get("Cache-Control") == "no-cache"


# ------------------------------------------------------------------ versions


async def post_version(rig: Any, body: Any, **kwargs: Any) -> aiohttp.ClientResponse:
    headers = {"Content-Type": "application/json", "Origin": f"http://{rig.authority}"}
    headers.update(kwargs.pop("headers", {}))
    response = await rig.session.post(rig.url("/api/review/versions"), data=json.dumps(body), headers=headers)
    await response.read()
    return response


async def test_versions_start_with_only_the_whole_deck(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await rig.get("/api/review/versions")
        assert response.status == 200
        assert await response.json() == {"versions": []}


async def test_a_version_is_made_cut_and_saved_next_to_the_deck(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        shutil.copytree(SMALL_DECK, rig.site.deck_dir, dirs_exist_ok=True)
        made = await post_version(rig, {"op": "new", "from": 1})
        assert made.status == 200
        assert (await made.json())["version"] == 2
        first = (await (await rig.get("/api/review/deck")).json())["slides"][0]["id"]
        cut = await post_version(rig, {"op": "cut", "version": 2, "slide": first, "cut": True})
        assert cut.status == 200
        on_disk = json.loads((rig.site.deck_dir / "versions.json").read_text(encoding="utf-8"))
        assert on_disk == {"versions": [{"number": 2, "cut": [first]}]}
        assert await (await rig.get("/api/review/versions")).json() == on_disk


async def test_a_bad_version_operation_is_refused_with_its_reason(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        shutil.copytree(SMALL_DECK, rig.site.deck_dir, dirs_exist_ok=True)
        response = await post_version(rig, {"op": "cut", "version": 1, "slide": "intro", "cut": True})
        assert response.status == 400
        assert "whole deck" in (await response.json())["error"]


async def test_a_version_post_from_another_origin_is_refused(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await post_version(rig, {"op": "new", "from": 1}, headers={"Origin": "http://evil.example"})
        assert response.status == 403
        assert not (rig.site.deck_dir / "versions.json").exists()
