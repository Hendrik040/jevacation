"""The security segment says only what its two sources say, and it survives the stage page.

Four slides between `patterns` and `demo` visualize two public projects: the Jev-IDS paper
(arXiv:2610.01079v1), which is where every measured number comes from, and NetworkSentinel
(github.com/brainstormity/Jev-Network-Packet-Analyzer), which is where the three questions and
the alert rule come from. The slides are shown to the people who build Jev, so a number that
drifts between the slide, the notes, the talking points and the written run-through, or a figure
from the paper's abstract that its tables do not support, would be noticed in the room.

The slides live in tools/build_slides.py, the styles in deck/project/deck.css, the talking points
in deck/talk.json and the run-through in deck/rehearsal.json. A test that fails names the slide.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SLIDES = json.loads((ROOT / "deck" / "slides.json").read_text())["slides"]
TALK = json.loads((ROOT / "deck" / "talk.json").read_text())
SCRIPT = json.loads((ROOT / "deck" / "rehearsal.json").read_text())

SEC = ["sec-limit", "sec-stream", "sec-questions", "sec-middle"]

FORBIDDEN = ["GPT", "Luna", "4.8", "3.8 times", "15 times", "300-flow", "5,400"]
"""Figures and names from the paper's abstract. Its tables compare with Gemini 3.6 Flash and give
7.7 times and 22 times, so none of these may reach a slide, a note, a talking point or the script."""

SOURCES = {
    "sec-limit": "arXiv:2610.01079v1, Tables 2 and 4",
    "sec-stream": "NetworkSentinel",
    "sec-questions": "app/worker.py and app/config.py",
    "sec-middle": "ALERT_THRESHOLD_NOUL = 0.85",
}


def slide(sid: str) -> dict:
    """The entry of one slide in deck/slides.json: title, section, text, notes, index."""
    return next(entry for entry in SLIDES if entry["id"] == sid)


def html(sid: str) -> str:
    """The generated file of one slide, footer and notes included."""
    return (ROOT / "deck" / "project" / "slides" / f"{sid}.html").read_text()


def talk(sid: str) -> dict:
    return TALK["slides"][sid]


def part(sid: str) -> dict:
    """The part of the written run-through that is spoken on one slide."""
    return next(entry for entry in SCRIPT["parts"] if entry["slide"] == sid)


def spoken(sid: str) -> str:
    """Everything the presenter says or reads on one slide: notes, talking points and script."""
    points = [point["text"] for point in talk(sid).get("points", [])]
    return " ".join([slide(sid)["notes"], *points, *part(sid)["say"]])


def test_the_segment_sits_between_patterns_and_demo() -> None:
    ids = [entry["id"] for entry in SLIDES]
    at = ids.index("patterns")
    assert ids[at : at + 6] == ["patterns", *SEC, "demo"]
    assert {slide(sid)["section"] for sid in SEC} == {"Putting it together"}


def test_the_papers_numbers_agree_everywhere() -> None:
    for number in ("315", "2.42", "74", "1,651"):
        assert number in slide("sec-limit")["notes"], number
        assert any(number in point["text"] for point in talk("sec-limit")["points"]), number
        assert any(number in sentence for sentence in part("sec-limit")["say"]), number
    assert "0.856" in slide("sec-limit")["notes"] and "0.880" in slide("sec-limit")["notes"]


def test_nothing_from_the_papers_abstract_is_quoted() -> None:
    for sid in SEC:
        everything = slide(sid)["text"] + spoken(sid)
        assert not [word for word in FORBIDDEN if word in everything], sid


def test_every_slide_names_its_source() -> None:
    for sid, source in SOURCES.items():
        assert source in html(sid), sid


def test_the_slides_survive_the_stage_page() -> None:
    """The stage page removes style elements, ids and handlers, and only restarts CSS animations."""
    for sid in SEC:
        body = html(sid)
        for banned in ("<script", "<style", "<animate", "data-live"):
            assert banned not in body, (sid, banned)
        assert body.count(" id=") == 1, sid  # only the section's own id
        assert not re.search(r"\son\w+=", body), sid
        assert "<" not in slide(sid)["text"], sid


def test_the_four_parts_fit_the_time_they_were_given() -> None:
    assert sum(len(" ".join(part(sid)["say"]).split()) for sid in SEC) <= 320
