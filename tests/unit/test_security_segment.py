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


# --- sec-limit: the race between Jev and a language model ---


def test_the_race_shows_the_papers_numbers() -> None:
    text = slide("sec-limit")["text"]
    for shown in ("315 ms", "2.42 s", "$74", "$1,651", "Jev 0.856", "Gemini 0.880",
                  "end to end, including the network", "are an illustration"):
        assert shown in text, shown


def test_the_slow_lane_is_as_much_slower_as_the_paper_measured() -> None:
    """Table 4 gives 315 ms against 2.42 s, a ratio of 7.7. The dots move at that ratio."""
    durations = sorted({float(d) for d in re.findall(r"--dur:([\d.]+)s", html("sec-limit"))})
    assert len(durations) == 2
    assert 7.6 <= durations[1] / durations[0] <= 7.8


def test_the_two_lanes_carry_the_same_number_of_flows() -> None:
    """Only the speed differs between the lanes. A lane with fewer dots would show a bigger gap than measured."""
    lanes = html("sec-limit").split('class="sec-lane')[1:]
    assert [lane.count('class="sec-dot"') for lane in lanes] == [4, 4]


def test_the_cost_bars_are_to_scale() -> None:
    widths = sorted(float(w) for w in re.findall(r'class="sec-bar[^"]*" style="width:([\d.]+)%', html("sec-limit")))
    assert widths[-1] == 100.0
    assert 4.3 <= widths[0] <= 4.7  # 74 / 1,651


def test_every_moving_part_stands_still_when_asked() -> None:
    """Reduced motion and the stage tray's small copies get the final state of every animation."""
    css = (ROOT / "deck" / "project" / "deck.css").read_text()
    sec = css[css.index(".sec-"):]
    blocks = re.findall(r"([^{}]+)\{([^{}]*)\}", sec)
    moving = {name for selector, body in blocks if "animation" in body and "none" not in body
              for name in re.findall(r"\.(sec-[a-z0-9-]+)", selector)}
    assert moving
    reduced = re.search(r"@media \(prefers-reduced-motion: reduce\) \{([^{}]+)\{\s*animation: none;", sec)
    mini = [selector for selector, body in blocks if ".jv-mini" in selector and "animation: none" in body]
    assert reduced and len(mini) == 1
    for name in moving:
        assert f".{name}" in reduced.group(1), name
        assert f".jv-mini .{name}" in mini[0], name


# --- sec-stream: the traffic stream and its side channel ---


def test_the_side_channel_reads_as_the_real_alert_rule() -> None:
    """NetworkSentinel alerts when all three hold, with its defaults of 0.85 and 3. Anything else is saved."""
    text = slide("sec-stream")["text"]
    chain = ["one Jev call", "if suspicious ≥ 0.85", "and severity ≥ 3", "and kind ≠ benign", "ALERT"]
    positions = [text.index(step) for step in chain]
    assert positions == sorted(positions)
    assert "else: saved, no alert" in text


def test_the_stream_is_never_drawn_as_blocked() -> None:
    """Both sources put Jev beside the traffic. The road keeps its dots, and the chain hangs below it."""
    body = html("sec-stream")
    assert body.count('class="sec-dot"') >= 6
    assert body.index("sec-road") < body.index('class="flow')
    assert "nothing is sent" in slide("sec-stream")["text"]


# --- sec-questions: three answers plug into one if ---

WORDING = {
    "is_suspicious": "Does this network event indicate malicious behavior, exploit activity, unauthorized tunneling, or C2 beaconing?",
    "threat_category": "Categorize the threat classification of this traffic.",
    "severity": "Rate the operational risk of this network anomaly.",
}
"""The `instructions` of JEV_QUESTIONS in NetworkSentinel's app/worker.py, character for character."""


def test_the_cards_quote_networksentinel_word_for_word() -> None:
    text = slide("sec-questions")["text"]
    for name, wording in WORDING.items():
        assert name in text and wording in text, name


def test_each_answer_is_marked_like_its_variable_in_the_code() -> None:
    """One marker per question, used exactly twice: on its card and on its variable in the rule."""
    body = html("sec-questions")
    code = body[body.index('class="code"'):]
    for marker, name in (("sec-q1", "is_suspicious"), ("sec-q2", "threat_category"), ("sec-q3", "severity")):
        assert body.count(marker) == 2, marker
        assert re.search(rf'class="{marker}"[^>]*>{name}<', code), name


def test_the_rule_carries_networksentinels_real_cuts() -> None:
    """app/config.py: ALERT_THRESHOLD_NOUL = 0.85 and ALERT_MIN_SEVERITY = 3. The if is a simplified rendering."""
    text = slide("sec-questions")["text"]
    for shown in ("is_suspicious >= 0.85", "severity >= 3", 'threat_category != "benign"',
                  "ALERT_THRESHOLD_NOUL", "ALERT_MIN_SEVERITY", "Answer values are illustrative",
                  "simplified from app/worker.py"):
        assert shown in text, shown


# --- sec-middle: the truth table of the alert rule ---

ROWS = [
    ("0.85 or more", "3 or more", "not benign", "alert"),
    ("0.85 or more", "below 3", "any", "saved, no alert"),
    ("0.85 or more", "3 or more", "benign", "saved, no alert"),
    ("below 0.85", "any", "any", "saved, no alert"),
]
"""Every combination of the three answers and what NetworkSentinel's rule does with it. A judged flow
is always saved; the alert is sent only when all three conditions hold."""


def test_the_table_is_networksentinels_rule_row_by_row() -> None:
    text = slide("sec-middle")["text"]
    for row in ROWS:
        assert " ".join(row) in text, row


def test_only_the_row_below_the_cut_is_highlighted_and_it_shows_three_answers() -> None:
    """The point of the slide: 0.84, 0.50 and 0.05 fall on the same side of one cut at 0.85."""
    body = html("sec-middle")
    assert body.count("sec-row hot") == 1
    hot = body[body.index("sec-row hot"):]
    for left, label in (("5%", "0.05 clearly fine"), ("50%", "0.50 cannot tell"), ("84%", "0.84 very likely")):
        assert f'class="sec-pin" style="left:{left}"' in hot and label in hot, label
    assert 'class="sec-cut" style="left:85%"' in hot


def test_the_slide_says_what_hendrik_would_change() -> None:
    text = slide("sec-middle")["text"]
    assert "Give the middle its own outcome" in text
    assert "four yes/no questions" in text


# --- what the review of the whole branch found ---


def test_the_race_claims_only_what_was_measured() -> None:
    """The paper timed single decisions offline. It did not measure a model keeping up with live traffic,
    so the slide gives the two measured ratios and calls the moving picture an illustration."""
    text = slide("sec-limit")["text"]
    for claim in ("keeps up", "falls behind", "cannot keep up"):
        assert claim not in text, claim
    for shown in ("7.7 times as long", "22 times the price", "list price", "The lanes and the queue are an illustration"):
        assert shown in text, shown


def test_each_lane_moves_at_the_time_it_shows() -> None:
    fast, slow = html("sec-limit").split('class="sec-lane')[1:]
    assert "315 ms" in fast and "--dur:1.6s" in fast and "--dur:12.3s" not in fast
    assert "2.42 s" in slow and "--dur:12.3s" in slow and "--dur:1.6s" not in slow


def test_networksentinel_is_called_a_proof_of_concept_on_the_slide_and_out_loud() -> None:
    """It follows a slide of measured numbers, and it has none of its own."""
    assert "proof of concept" in slide("sec-stream")["text"]
    must = [point["text"] for point in talk("sec-stream")["points"] if point.get("must", True)]
    assert any("proof of concept" in text for text in must)
    assert any("proof of concept" in sentence for sentence in part("sec-stream")["say"])


def test_code_raises_the_alert_not_jev() -> None:
    """The lesson of the segment: the model answers and code decides."""
    for sid in SEC:
        assert "raises alerts" not in spoken(sid), sid


def test_the_illustration_label_does_not_wait_for_an_animation() -> None:
    note = re.search(r'<p class="note[^"]*"[^>]*>[^<]*Answer values are illustrative', html("sec-questions"))
    assert note and "sec-step" not in note.group(0)


def test_the_notes_point_at_a_slide_that_shows_what_they_say() -> None:
    """The 0.3 to 0.7 band is explained earlier in the talk; the demo slide shows no numbers."""
    assert "on the demo slide" not in slide("sec-middle")["notes"]
