"""Present mode and edit-and-review mode are one app: the review page picks the version, and
POST /api/present/version makes the running server present it (director/server.py)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import aiohttp

from director.jev import SimulatedJev
from director.loop import Director

from .server_kit import DECK_PAYLOAD, fast_settings, make_deck, running, until

V2_PAYLOAD: dict[str, Any] = {**DECK_PAYLOAD, "slides": DECK_PAYLOAD["slides"][:1]}


def switcher(calls: list[int]) -> Any:
    def switch(number: int) -> tuple[Director, dict[str, Any]]:
        calls.append(number)
        deck = make_deck()
        return Director(deck, fast_settings(), SimulatedJev(deck)), V2_PAYLOAD

    return switch


async def post(rig: Any, body: Any, **headers: str) -> aiohttp.ClientResponse:
    response = await rig.session.post(rig.url("/api/present/version"), data=json.dumps(body),
                                      headers={"Content-Type": "application/json", **headers})
    await response.read()
    return response


async def test_present_and_root_are_the_same_page(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        root, present = await rig.get("/"), await rig.get("/present")
        assert root.status == present.status == 200
        assert await root.read() == await present.read()


async def test_a_server_without_a_switch_refuses_another_version(tmp_path: Path) -> None:
    async with running(tmp_path) as rig:
        response = await post(rig, {"version": 2})
        assert response.status == 409


async def test_switching_presents_the_new_version(tmp_path: Path) -> None:
    calls: list[int] = []
    async with running(tmp_path, switch=switcher(calls)) as rig:
        before = await rig.health()
        assert before["version"] == 1
        response = await post(rig, {"version": 2})
        assert response.status == 200
        assert json.loads(await response.text()) == {"version": 2, "slides": 1}
        assert calls == [2]
        deck = json.loads(await (await rig.get("/api/deck")).text())
        assert deck == {**V2_PAYLOAD, "version": 2}
        after = await rig.health()
        assert after["version"] == 2 and after["instance"] != before["instance"]


async def test_switching_to_the_version_already_presented_does_nothing(tmp_path: Path) -> None:
    calls: list[int] = []
    async with running(tmp_path, switch=switcher(calls)) as rig:
        response = await post(rig, {"version": 1})
        assert response.status == 200 and calls == []


async def test_a_switch_closes_open_pages_so_they_greet_the_new_director(tmp_path: Path) -> None:
    async with running(tmp_path, switch=switcher([])) as rig:
        page = await rig.page(hello=True)
        await until(lambda: len(rig.hub) == 1, what="the page to be connected")
        assert (await post(rig, {"version": 2})).status == 200
        frame = await page.receive()
        while frame.type == aiohttp.WSMsgType.TEXT:
            frame = await page.receive()
        assert frame.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED)


async def test_a_bad_body_and_a_foreign_page_are_refused(tmp_path: Path) -> None:
    async with running(tmp_path, switch=switcher([])) as rig:
        assert (await post(rig, {"nope": 1})).status == 400
        assert (await post(rig, {"version": 2}, Origin="http://evil.example")).status == 403


def edit_deck(root: Path) -> None:
    """What a rebuild does: one of the deck's slide files changes on disk."""
    slides = root / "deck" / "project" / "slides"
    slides.mkdir(parents=True, exist_ok=True)
    (slides / "edited.html").write_text("<section></section>", encoding="utf-8")


async def test_loading_the_page_again_reads_an_edited_deck(tmp_path: Path) -> None:
    calls: list[int] = []
    async with running(tmp_path, switch=switcher(calls)) as rig:
        await rig.get("/api/deck")
        assert calls == []  # nothing changed, so the running director stays
        before = await rig.health()
        edit_deck(tmp_path)
        deck = json.loads(await (await rig.get("/api/deck")).text())
        assert calls == [1] and deck == {**V2_PAYLOAD, "version": 1}
        assert (await rig.health())["instance"] != before["instance"]
        await rig.get("/api/deck")
        assert calls == [1]


async def test_an_edited_deck_that_cannot_be_loaded_keeps_the_old_one(tmp_path: Path) -> None:
    def broken(number: int):
        raise OSError("half written")

    async with running(tmp_path, switch=broken) as rig:
        before = json.loads(await (await rig.get("/api/deck")).text())
        edit_deck(tmp_path)
        response = await rig.get("/api/deck")
        assert response.status == 200 and json.loads(await response.text()) == before
