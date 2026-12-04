"""The route of the talk: one road map in the opening, and the same map at the start of every later part.

Each map lights the stop the talk is arriving at, draws the road in ink up to that stop, and greys out
the stops still ahead. The sections of the deck start on these maps.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

DECK = Path(__file__).resolve().parents[1].parent / "deck"
SLIDES = DECK / "project" / "slides"
OUTLINE = json.loads((DECK / "slides.json").read_text(encoding="utf-8"))["slides"]
ORDER = [entry["id"] for entry in OUTLINE]
INDEX = json.loads((DECK / "project" / "deck.json").read_text(encoding="utf-8"))

# slide id, the stop it lights, the slide it opens
ROUTE = [("map", 1, "hook"), ("route-3", 3, "review-why"), ("route-4", 4, "chain"),
         ("route-5", 5, "not-for"), ("route-6", 6, "coderabbit")]


def html(slide_id: str) -> str:
    return (SLIDES / f"{slide_id}.html").read_text(encoding="utf-8")


def states(slide_id: str) -> list[str]:
    return re.findall(r'class="route-stop (\w+) in"', html(slide_id))


def test_the_map_follows_the_opening_and_has_six_stops_and_a_goal() -> None:
    # The route is the agenda: right after the cover. One call (what Jev is) closes the opening.
    assert ORDER.index("map") == ORDER.index("cover") + 1
    assert ORDER.index("system-one") == ORDER.index("you") + 1  # what kind of model Jev is, then one call
    assert ORDER.index("one-call") == ORDER.index("system-one") + 1
    assert len(states("map")) == 6
    assert html("map").count('class="route-goal in"') == 1
    assert "Your one decision" in html("map")


@pytest.mark.parametrize(("slide_id", "here", "opens"), ROUTE)
def test_each_map_lights_the_stop_it_opens(slide_id: str, here: int, opens: str) -> None:
    assert ORDER.index(opens) == ORDER.index(slide_id) + 1
    assert states(slide_id) == ["passed"] * (here - 1) + ["here"] + ["ahead"] * (6 - here)
    assert html(slide_id).count("you are here") == 1


def test_the_ink_road_grows_further_on_each_map() -> None:
    reached = [int(re.search(r"stroke-dasharray:(\d+) ", html(sid)).group(1)) for sid, _, _ in ROUTE]
    assert reached == sorted(reached) and len(set(reached)) == len(reached)


def test_every_later_part_of_the_talk_starts_on_its_map() -> None:
    starts = [section["start"] for section in INDEX["sections"].values()]
    assert starts == ["cover", "paradigm", "route-3", "route-4", "route-5", "route-6"]


def test_the_map_needs_no_ids_so_five_copies_on_one_page_do_not_clash() -> None:
    for slide_id, _, _ in ROUTE:
        route = html(slide_id)[html(slide_id).index('class="route"'):]
        assert " id=" not in route and "url(#" not in route, slide_id
