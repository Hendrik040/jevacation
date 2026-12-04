"""GET and POST /api/review/edits: the review page saves text typed onto a slide, the stage reads it."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import aiohttp

from .server_kit import running

SET = {"op": "set", "slide": "one", "path": "section > h1", "before": "Old", "html": "New"}


async def post(rig: Any, body: Any, *, content_type: str = "application/json", **headers: str) -> aiohttp.ClientResponse:
    data = body if isinstance(body, (bytes, str)) else json.dumps(body)
    response = await rig.session.post(rig.url("/api/review/edits"), data=data, headers={"Content-Type": content_type, **headers})
    await response.read()
    return response


async def test_there_are_no_edits_before_the_first_one(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await rig.get("/api/review/edits")
        assert response.status == 200 and await response.json() == {"edits": []}
        assert not (rig.site.deck_dir / "edits.json").exists()


async def test_an_edit_is_saved_next_to_the_deck_and_read_back(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await post(rig, SET)
        body = await response.json()
        assert response.status == 200 and body["edit"]["id"] == "e1" and body["edit"]["html"] == "New"
        on_disk = json.loads((rig.site.deck_dir / "edits.json").read_text(encoding="utf-8"))
        assert on_disk["edits"] == body["edits"] == [body["edit"]]
        assert (await (await rig.get("/api/review/edits")).json()) == on_disk


async def test_putting_an_element_back_removes_its_edit(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        await post(rig, SET)
        response = await post(rig, {"op": "delete", "id": "e1"})
        assert response.status == 200 and (await response.json()) == {"edit": None, "edits": []}


async def test_bad_operations_are_refused_and_nothing_is_written(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        for body in ({"op": "set", "slide": "one"}, {**SET, "html": "<script>x</script>"}, {"op": "delete", "id": "e7"}):
            response = await post(rig, body)
            assert response.status == 400 and "error" in await response.json(), body
        assert (await post(rig, "not json")).status == 400
        assert (await post(rig, SET, content_type="text/plain")).status == 415
        assert (await post(rig, SET, Origin="https://elsewhere.example")).status == 403
        assert not (rig.site.deck_dir / "edits.json").exists()


async def test_a_broken_edits_file_is_reported_and_kept(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        path = rig.site.deck_dir / "edits.json"
        path.write_text("{broken", encoding="utf-8")
        assert (await rig.get("/api/review/edits")).status == 500
        assert (await post(rig, SET)).status == 500
        assert path.read_text(encoding="utf-8") == "{broken"
