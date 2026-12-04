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

# sec-limit has no footer: the presenter struck it in review on 4 Dec 2026. Its speaker notes name the paper.
SOURCES = {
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
    """The siege's three slides (siege-paper, siege-setup, siege-run) close the segment, between sec-middle and demo."""
    ids = [entry["id"] for entry in SLIDES]
    at = ids.index("patterns")
    # sec-watch (scan the code, watch the traffic) opens the segment.
    # siege-lite is the simple version of siege-setup; version 7 shows it instead.
    # framing-one (the one-box framing slide) follows the recorded siege.
    assert ids[at : at + 11] == ["patterns", "sec-watch", *SEC, "siege-paper", "siege-lite", "siege-run", "framing-one", "demo"]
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
    assert "Jev-IDS paper" in slide("sec-limit")["notes"]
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
    # Drawn as a chain of two Jev calls, like the Chain card; the notes say the worker asks all three in one call.
    # The conditions are comparator symbols joined by an AND gate, so each shows only its threshold.
    chain = ["Jev: suspicious?", "≥ 0.85", "Jev: severity?", "≥ 3", "≠ benign", "AND", "ALERT"]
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


# --- placement, not only presence ---


def only(number: str, text: str) -> bool:
    """True when `number` stands in `text` on its own, not inside a longer number (74, not 174 or 0.74)."""
    return re.search(rf"(?<![\d.,]){re.escape(number)}(?!\d|[.,]\d)", text) is not None


def footer(sid: str) -> str:
    found = re.search(r'<p class="foot">(.*?)</p>', html(sid), re.S)
    return found.group(1) if found else ""


def test_the_papers_numbers_stand_alone_wherever_they_are_said() -> None:
    for number in ("315", "2.42", "74", "1,651"):
        assert only(number, slide("sec-limit")["text"]), number
        assert only(number, slide("sec-limit")["notes"]), number
        assert any(only(number, point["text"]) for point in talk("sec-limit")["points"]), number
        assert any(only(number, sentence) for sentence in part("sec-limit")["say"]), number
    for number in ("0.856", "0.880"):
        assert only(number, slide("sec-limit")["text"]) and only(number, slide("sec-limit")["notes"]), number


def test_each_cost_bar_carries_its_own_price() -> None:
    """$74 is the short bar and $1,651 the full one. Swapped bars would show Jev as the expensive one."""
    rows = html("sec-limit").split('class="sec-cost-row"')[1:]
    assert len(rows) == 2
    assert "$74" in rows[0] and 'style="width:4.5%"' in rows[0]
    assert "$1,651" in rows[1] and 'style="width:100%"' in rows[1]


def test_each_card_carries_its_own_marker_and_question() -> None:
    cards = html("sec-questions").split('class="sec-card sec-step"')[1:]
    assert len(cards) == 3
    cards[2] = cards[2][: cards[2].index('class="code"')]
    for card, (marker, name) in zip(cards, (("sec-q1", "is_suspicious"), ("sec-q2", "threat_category"), ("sec-q3", "severity"))):
        assert f'class="chip {marker}"' in card and f">{name}<" in card and WORDING[name] in card, name


def test_the_cuts_and_the_examples_agree_between_slide_talking_points_and_script() -> None:
    """0.85 and 3 are NetworkSentinel's defaults, 0.84 and 0.05 the two answers the gap is shown with,
    and 0.782 to 0.856 the paper's gain from one labelled example per category."""
    for sid, numbers in (("sec-questions", ("0.85", "3")), ("sec-middle", ("0.85", "0.84", "0.05"))):
        points = " ".join(point["text"] for point in talk(sid)["points"])
        script = " ".join(part(sid)["say"])
        for number in numbers:
            assert only(number, slide(sid)["text"]), (sid, number)
            assert only(number, points) and only(number, script), (sid, number)
    examples = next(point["text"] for point in talk("sec-questions")["points"] if point["id"] == "sec-questions.examples")
    for number in ("0.782", "0.856"):
        assert only(number, examples) and only(number, slide("sec-questions")["notes"]), number


def test_the_table_rows_are_whole_cells_in_order() -> None:
    body = html("sec-middle")
    for row in ROWS:
        assert "".join(f"<span>{cell}</span>" for cell in row) in body, row


def test_nothing_from_the_abstract_is_in_a_topic_or_a_footer() -> None:
    for sid in SEC:
        for where in (talk(sid)["topic"], footer(sid)):
            assert not [word for word in FORBIDDEN if word in where], (sid, where)


def test_only_guards_against_a_number_inside_another() -> None:
    assert only("74", "cost 74 dollars") and only("74", "$74") and only("3", "with 0.85 and 3, so")
    assert not only("74", "174 dollars") and not only("74", "0.74") and not only("3", "3.2 of 4") and not only("74", "1,274")
