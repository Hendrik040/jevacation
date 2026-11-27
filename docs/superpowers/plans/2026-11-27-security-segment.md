# Security Segment Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a four-slide security segment to the deck "Find Your One Decision", on top of a branch that first combines the three unmerged slide branches.

**Architecture:** Deck content only. Slides are declared in `tools/build_slides.py`, which generates the slide HTML and `deck/slides.json`; styles live in `deck/project/deck.css`; what the director listens for lives in `deck/talk.json`; the written run-through lives in `deck/rehearsal.json`. Motion is CSS only. No director or stage code changes.

**Tech Stack:** Python 3 (generator, pytest), hand-written HTML and CSS, JSON.

**Spec:** `docs/superpowers/specs/2026-11-27-security-segment-design.md`. Read it before starting; this plan argues from it.

Deliberate differences from the spec:
- The paper's "labelled examples" pattern is in the notes and an optional talking point of `sec-questions`, not `sec-middle`, because it is about how questions are asked.
- `sec-limit` and `sec-stream` have four talking points each (the spec says two or three); the fourth is optional and carries the "fit with existing slides" explanation.
- No vocabulary terms are added. Every vocabulary term must appear twice in `deck/bench_passage.txt`, Hendrik's speech-benchmark text, which is already at its 320-word limit. Changing that text is his call; see "Left for Hendrik" at the end.

**Reviewed on 27 November 2026.** Three reviewers replayed this plan in throwaway clones (both merges, Tasks 1 and 2 verbatim, stub bodies for Tasks 3 to 6) and ran the suite. Their measured values are quoted below as expected output. The paper's numbers were confirmed by two independent reads of Tables 2 and 4, and NetworkSentinel's questions, rule and thresholds were copied byte-exact with `gh api`.

## Global Constraints

- New slide ids, in this order, between `patterns` and `demo`, section "Putting it together": `sec-limit`, `sec-stream`, `sec-questions`, `sec-middle`.
- Paper numbers, usable only from Tables 2 and 4 of arXiv:2610.01079v1 (k=1 unless stated): Jev **315 ms**, Gemini 3.6 Flash **2.42 s**, ratio **7.7×**; **$74** against **$1,651** per million decisions, ratio **22×**; F1 **0.856** against **0.880**; Jev F1 at k=0 **0.782**. Seven numbers.
- Do not overstate the sources: the paper is an offline benchmark on 2,000 old NSL-KDD flows; NetworkSentinel is a proof of concept with no accuracy figures. Anything not measured (the queue in the race, answer values on the cards) is labelled as an illustration on the slide.
- What NetworkSentinel does with a judged flow: it is always saved and shown on its dashboard; an alert is sent only when the rule holds. The slides say "saved, no alert", never "dropped" or "blocked".
- Never on a slide, in notes, talking points or script: `GPT`, `Luna`, `4.8`, `3.8 times`, `15 times`, `300-flow`, `5,400`. These come from the paper's abstract and do not match its tables.
- NetworkSentinel defaults: `ALERT_THRESHOLD_NOUL = 0.85`, `ALERT_MIN_SEVERITY = 3`.
- NetworkSentinel question wording, byte-exact from `app/worker.py`:
  - `is_suspicious` (noul): `Does this network event indicate malicious behavior, exploit activity, unauthorized tunneling, or C2 beaconing?`
  - `threat_category` (choice): `Categorize the threat classification of this traffic.` Options: `benign`, `c2_beacon`, `dns_tunneling`, `exploit_attempt`, `reconnaissance`.
  - `severity` (score): `Rate the operational risk of this network anomaly.`
- No `<script>`, no `<style>`, no SMIL (`<animate…>`), no `id=` attributes, no `on…=` attributes and no `data-live` inside the new slides. The stage page strips `<style>` and ids, and only CSS animations restart when a slide is shown.
- All new CSS goes in `deck/project/deck.css`, in class names starting with `sec-`. `deck.css` may not contain `/_blob/`.
- Every animation ends in the state that carries the meaning: the base style is the final state and keyframes only describe where it comes from (`animation-fill-mode: both`). Every new animated class is listed in a `prefers-reduced-motion: reduce` rule and in a `.jv-mini … { animation: none !important; }` rule, because the stage tray's small copies only still `.in`.
- `.track`, `.dot` and `.mark` are styled only inside `.ans`. The segment defines its own `sec-track`, `sec-pin` (the dot) and `sec-cut` (the mark).
- A footer line holds about 90 characters before it wraps.
- In slide bodies write `&gt;`, `&ge;`, `&ne;`, never a raw `>` inside an attribute value: `plain()` in the generator breaks on it.
- Existing slides are not edited, including `demo`, `why` and `ex-security`.
- Rehearsal length limit becomes 21 minutes. The four new parts together stay at or under 320 words.
- No push. Never open or print `.env`. Install nothing.
- Run every command from the worktree root. The worktree has no virtualenv, so use the main checkout's:
  `PY=/Users/hendrikkrack/Desktop/jev-prep/jevacation/.venv/bin/python` and prefix Python commands with `PYTHONPATH=.`.

## Review Focus

1. **A slide is shown, left and shown again on stage.** Its animation must replay and must never stay half-drawn. Pinned by the "no SMIL" test in Task 2 and the stage check in Task 7.
2. **The slide is seen as a still** (published deck, screenshot, reduced motion, the stage tray's small copies). Every number and label must be readable without motion. Pinned by `test_every_moving_part_stands_still_when_asked` in Task 3 and the stills check in each of Tasks 3 to 6.
3. **A number is edited in one place only.** Slide, notes, talking points and script must agree. Pinned by `test_the_papers_numbers_agree_everywhere` in Task 2 and `test_the_race_shows_the_papers_numbers` in Task 3.
4. **Long quoted wording overflows the 1920 × 1080 canvas** (792 px of usable height). Pinned by the stills check in each of Tasks 3 to 6; there is no automated overflow test without Playwright.
5. **Speech recognition mishears the new proper nouns.** Not pinned: see "Left for Hendrik".

---

## File map

| File | Responsibility | Tasks |
| --- | --- | --- |
| `tools/build_slides.py` | Declares every slide. Four new `add(...)` calls on the blank line between `add("patterns"…)` and `add("demo"…)`; small helpers directly above them | 1, 2, 3, 4, 5, 6 |
| `deck/project/deck.css` | New `sec-` block appended at the end | 3, 4, 5, 6 |
| `deck/talk.json` | `learnings` entry; four `sec-*` entries | 1, 2 |
| `deck/rehearsal.json` | `learnings` part; four `sec-*` parts | 1, 2 |
| `tests/unit/test_security_segment.py` | New. Everything the segment promises | 2, 3, 4, 5, 6 |
| Count literals in existing tests, `README.md` | Slide, point and transition counts; length and cost bounds | 1, 2, 7 |
| Generated, never hand-edited: `deck/project/slides/*.html`, `deck/slides.json`, `order` in `deck/project/deck.json`, `order.json` | Output of `python3 tools/build_slides.py deck > order.json` | all |

Count literals (line numbers as on `deck/last-1-percent`):

| Where | Counts | After Task 1 | After Task 2 |
| --- | --- | --- | --- |
| `tests/unit/test_talk_content.py:229` (value and message) | slides | 32 | 36 |
| `tests/unit/test_deck.py:1119, 1139` (test names), `:1123, 1144, 1146` | slides | 32 | 36 |
| `tests/integration/test_cli.py:170`, `:381` ("N slides"), `:550`, `:570` | slides | 32 | 36 |
| `tests/integration/test_cli.py:172` | talking points | 99 | 113 |
| `tests/integration/test_rehearse_real.py:88` | script parts | 32 | 36 |
| `tests/integration/test_rehearse_real.py:165` | transitions | 31 | 35 |
| `tests/integration/test_rehearse_real.py:95` | minutes | `12 <= minutes <= 21` | unchanged |
| `tests/e2e/real_test_talk.mjs:59, 63`, `stage_test_keys.mjs:36, 38`, `stage_test_tick.mjs:616, 651`, `stage_fixtures.mjs:6` | slides | 32 | 36 |
| `tests/e2e/stage_test_tick.mjs:540` (`count:`) | slides + 1 | 33 | 37 |
| `README.md:268` | slides | 32 | 36 |

---

### Task 1: One branch with all three existing slides

**Files:**
- Modify: `tools/build_slides.py`, `deck/talk.json`, `deck/rehearsal.json`, `README.md`, the count literals above
- Regenerate: the generated files

**Interfaces:**
- Produces: branch `deck/security-segment` in worktree `/Users/hendrikkrack/Desktop/jev-prep/jevacation-security-segment`, 32 slides, closing order `coderabbit, review-context, learnings, triage, wrap`. The triage branch's `.walk` styles and the keyframes `walk-in` and `walk-grow` are now in `deck.css`; later tasks reuse the keyframes.

- [ ] **Step 1: Create the worktree and take a baseline.** Use superpowers:using-git-worktrees. Branch `deck/security-segment` from `deck/last-1-percent`.

Run: `PYTHONPATH=. $PY -c "import director; print(director.__file__)"`
Expected: a path inside `jevacation-security-segment`.

Run: `PYTHONPATH=. $PY -m pytest tests/unit tests/integration -q -o addopts=""`
Expected: all pass (about 4,800 tests, under two minutes).

- [ ] **Step 2: Bring the spec and this plan onto the branch.** Copy `docs/superpowers/` from the main checkout (it is untracked there) and commit it.

- [ ] **Step 3: Merge `deck/learnings-slide`, then `deck/triage-slide`.** Do not touch any count between the two merges. Resolve conflicts like this:
  - `tools/build_slides.py`: keep all three `add(...)` blocks between `add("coderabbit"…)` and `add("wrap"…)`, in the order `review-context`, `learnings`, `triage`. The triage helpers (`walk_bar`, `walk_rule`, `walk_panel`, `WALKS`, `walk`) stay directly above `add("triage"…)`.
  - `deck/talk.json`, `deck/rehearsal.json`: keep both sides' entries, same order. The conflict hunks stop before the shared closing lines, so give each kept entry its own closing brackets and check the file parses.
  - `deck/project/deck.json`, `deck/slides.json`: take either side; Step 5 regenerates them.
  - `tests/integration/test_cli.py:172`: leave either value; Step 6 sets it.

- [ ] **Step 4: Give `learnings` its spoken content.** That branch added the slide but no talk entry and no script part, so the deck does not load without them.

In `deck/talk.json`, between `review-context` and `triage`:

```json
"learnings": {
  "topic": "which past maintainer corrections reach the reviewer, chosen by four yes or no questions per candidate",
  "points": [
    {"id": "learnings.similarity-misses", "text": "Similarity alone let through only 32 of 59 useful learnings, plus 8 notes that tell the reviewer to stay quiet about the very bug."},
    {"id": "learnings.four-questions", "text": "Now vectors find candidates at a lower bar and Jev answers four yes or no questions about each one in a single request."},
    {"id": "learnings.code-sorts", "text": "Code drops the injections and the quiet ones and sorts the rest by risk, so 49 of 59 useful learnings arrive and none of those notes."},
    {"id": "learnings.caveat", "text": "The bugs are real, but Claude wrote the learnings, not maintainers, and nobody has checked that the reviewer then finds more bugs.", "must": false}
  ]
}
```

In `deck/rehearsal.json`, between the `review-context` and `triage` parts:

```json
{
  "slide": "learnings",
  "say": [
    "A third decision in the same agent: which past corrections should the reviewer see?",
    "Similarity alone let through only 32 of 59 useful learnings, plus 8 notes that tell the reviewer to stay quiet about the very bug.",
    "Now Jev answers four yes or no questions per candidate and code sorts by risk: 49 of 59 arrive, and none of those notes."
  ]
}
```

- [ ] **Step 5: Regenerate.**

Run: `python3 tools/build_slides.py deck > order.json && tail -c 120 order.json`
Expected: the list ends `"coderabbit", "review-context", "learnings", "triage", "wrap"]`.

- [ ] **Step 6: Set the counts.** Apply the "After Task 1" column of the count table. Rename the two test functions in `tests/unit/test_deck.py` from `_30_` to `_32_`.

- [ ] **Step 7: Set the cost bounds from what the deck now costs.**

Run: `PYTHONPATH=. $PY -m director check`
Expected: `Slides:          32 (31 can be picked by a rule)`, `Talking points:  99 (65 must-say)`, `The deck and the settings are valid.`, and about $1.11 (talk mode) and $1.42 (Q&A mode) for 45 minutes.

In `tests/integration/test_cli.py:250-251`, set each pair of bounds to the printed amount minus 0.10 and plus 0.10. Update the docstring above it and `README.md:56` with the printed question counts, token counts and amounts.

- [ ] **Step 8: Verify.**

Run: `PYTHONPATH=. $PY -m pytest tests/unit tests/integration -q -o addopts=""`
Expected: all pass.

Run: `PYTHONPATH=. $PY -m director rehearse --simulate`
Expected: `Followed by rule: 31 of 31 transitions.`, `No slide was missed.`, worst lag about +14.2 s. The script is about 18 min 44 s.

If a content rule in `tests/unit/test_talk_content.py` or `tests/unit/test_jev.py` rejects the `learnings` wording, change only the wording it names and keep every number.

- [ ] **Step 9: Commit.** One commit for Steps 4 to 7: `deck: combine review-context, learnings and triage; learnings gets its talking points`.

---

### Task 2: The segment's words

The four slides exist with title, lead-in, source line and speaker notes; the director can follow them; all counts are final. No pictures yet.

**Files:**
- Create: `tests/unit/test_security_segment.py`
- Modify: `tools/build_slides.py`, `deck/talk.json`, `deck/rehearsal.json`, `deck/project/deck.json` (the `sections.s4.description` only), the count literals
- Regenerate: the generated files

**Interfaces:**
- Produces, in `tests/unit/test_security_segment.py`:
  - `SLIDES: list[dict]` = `deck/slides.json["slides"]`, `TALK: dict` = `deck/talk.json`, `SCRIPT: dict` = `deck/rehearsal.json`
  - `SEC: list[str]` = the four ids in order
  - `slide(sid: str) -> dict` (entry from `deck/slides.json`), `html(sid: str) -> str` (the generated slide file), `talk(sid: str) -> dict`, `part(sid: str) -> dict` (rehearsal part)
  - `spoken(sid: str) -> str` = notes + all point texts + all `say` sentences, joined
- Produces, in `tools/build_slides.py`: `SEC_FOOT = "Putting it together"`, and one function per slide returning its body, called from its `add(...)`: `sec_limit_body() -> str`, `sec_stream_body() -> str`, `sec_questions_body() -> str`, `sec_middle_body() -> str`. Tasks 3 to 6 each replace one body.

- [ ] **Step 1: Write the failing tests.** Load files the way `tests/unit/test_deck_facts.py` does (`ROOT = Path(__file__).resolve().parents[2]`).

```python
SEC = ["sec-limit", "sec-stream", "sec-questions", "sec-middle"]
FORBIDDEN = ["GPT", "Luna", "4.8", "3.8 times", "15 times", "300-flow", "5,400"]
SOURCES = {
    "sec-limit": "arXiv:2610.01079v1, Tables 2 and 4",
    "sec-stream": "NetworkSentinel",
    "sec-questions": "app/worker.py and app/config.py",
    "sec-middle": "ALERT_THRESHOLD_NOUL = 0.85",
}

def test_the_segment_sits_between_patterns_and_demo():
    ids = [s["id"] for s in SLIDES]
    i = ids.index("patterns")
    assert ids[i:i + 6] == ["patterns", *SEC, "demo"]
    assert {slide(s)["section"] for s in SEC} == {"Putting it together"}

def test_the_papers_numbers_agree_everywhere():
    for number in ("315", "2.42", "74", "1,651"):
        assert number in slide("sec-limit")["notes"]
        assert any(number in p["text"] for p in talk("sec-limit")["points"])
        assert any(number in s for s in part("sec-limit")["say"])
    assert "0.856" in slide("sec-limit")["notes"] and "0.880" in slide("sec-limit")["notes"]

def test_nothing_from_the_papers_abstract_is_quoted():
    for sid in SEC:
        everything = slide(sid)["text"] + spoken(sid)
        assert not [w for w in FORBIDDEN if w in everything], sid

def test_every_slide_names_its_source():
    for sid, source in SOURCES.items():
        assert source in html(sid), sid

def test_the_slides_survive_the_stage_page():
    for sid in SEC:
        body = html(sid)
        for banned in ("<script", "<style", "<animate", "data-live"):
            assert banned not in body, (sid, banned)
        assert body.count(" id=") == 1, sid          # only the section's own id
        assert not re.search(r"\son\w+=", body), sid
        assert "<" not in slide(sid)["text"], sid

def test_the_four_parts_fit_the_time_they_were_given():
    assert sum(len(" ".join(part(s)["say"]).split()) for s in SEC) <= 320
```

- [ ] **Step 2: Run them.**

Run: `PYTHONPATH=. $PY -m pytest tests/unit/test_security_segment.py -q -o addopts=""`
Expected: FAIL, `'sec-limit' is not in list` or a `KeyError`.

- [ ] **Step 3: Declare the four slides** in `tools/build_slides.py`, on the blank line between `add("patterns"…)` and `add("demo"…)`. Each is `add(sid, "", sec_<name>_body(), notes, foot_l=<source>, foot_r=SEC_FOOT)`. For now each body is a `.head` block (a `p.label`, the `h2`) followed by `p.lede`, the markup of the slides `why` and `chain`.

| id | `p.label` | `h2` | `p.lede` | `foot_l` |
| --- | --- | --- | --- | --- |
| `sec-limit` | Two public projects / the limit | Too Slow To Watch Every Flow | Coding agents ship faster than review can check. Some checks have to run live, on every flow. A language model cannot keep up. | Source: Jev-IDS, arXiv:2610.01079v1, Tables 2 and 4 (k=1, NSL-KDD) |
| `sec-stream` | Two public projects / what NetworkSentinel built | Jev Sits Beside The Traffic | Traffic never stops. Plain local rules clear most of it for free. Only the odd flow goes to Jev, in a side channel. | Source: NetworkSentinel (MIT), app/worker.py and app/config.py |
| `sec-questions` | Two public projects / the question structure | Three Answers, One If | Three questions of three types go out in one call. One if statement reads the answers. | Source: NetworkSentinel (MIT), app/worker.py and app/config.py |
| `sec-middle` | Two public projects / the gap | One Cut, No Middle | Everything below the cut is treated the same, whether the model said clearly fine or very likely. | Source: NetworkSentinel defaults: ALERT_THRESHOLD_NOUL = 0.85, ALERT_MIN_SEVERITY = 3 |

Speaker notes (the fourth argument), exact:

- `sec-limit`: This is the limit of language models for live security: they are too slow and too costly to judge every network flow. Why it matters now: coding agents ship code faster than review can check it, so security needs a check that runs live on the running system. The numbers are from the Jev-IDS paper by Severo, Quincozes and Dias, Tables 2 and 4, with one labelled example per category on NSL-KDD: a Jev decision took 315 milliseconds and cost 74 dollars per million, against 2.42 seconds and 1,651 dollars for Gemini 3.6 Flash. Accuracy is about the same, F1 0.856 for Jev against 0.880 for Gemini, so the gain is speed and price, and that is what makes a live check affordable. Be exact with this room: the 315 milliseconds are measured end to end, including the network, which sits inside the range of 70 to 500 milliseconds on the earlier slide. Costs are list-price estimates, the paper says itself that NSL-KDD is old data, and the queue on the slide is an illustration of the measured time per decision, not a measurement.
- `sec-stream`: What NetworkSentinel built: a cheap local filter, and Jev as a side channel beside the traffic stream. Most traffic is routine, and plain local rules clear it for free before any model is asked. Jev sits beside the stream as a side channel and raises alerts, so the traffic never waits for it. The Jev-IDS paper places Jev the same way: an asynchronous side channel, not an inline filter. For a flow that looks odd, one call returns three answers, and a chain of conditions in code turns them into an alert or a saved record. Link back to the earlier security example: that was a gate in front of one agent command, which can wait a moment, while network traffic cannot. NetworkSentinel is a small open-source proof of concept, and its README says not to rely on it in production.
- `sec-questions`: How NetworkSentinel structures its three typed questions, and the single if statement that reads their answers. It asks three questions of different types in one call: a yes or no, a pick one and a scale from zero to four. The wording on the cards is quoted from its code. The answer values are illustrative. The alert rule is one expression with three conditions that compare those answers with 0.85 and 3, the defaults in its config file, so the model answered and the code decided. The if and else on the slide are a simplified rendering of it: every judged flow is saved, and an alert is sent only when the rule holds. One more pattern, from the Jev-IDS paper: it adds a few labelled examples next to the flow, and one example per category lifted F1 from 0.782 to 0.856.
- `sec-middle`: The gap in that alert rule: one cut at 0.85, with no outcome for an unsure answer. An answer of 0.84 gets no alert, exactly like an answer of 0.05. What I would change: give the unsure middle its own outcome, such as sending it to a person or to a slower model. That is the 0.3 to 0.7 band on the demo slide. And the first question joins four conditions with or. Asked as four separate questions in the same call, the code could tell which one fired. This is a comment on the structure, not on the authors: it is a small proof of concept and says so.

- [ ] **Step 4: Add the talk entries** to `deck/talk.json`, between `patterns` and `demo`. No change to `vocabulary` or `fixes`.

```json
"sec-limit": {
  "topic": "the limit of language models for live security, too slow and too costly to judge every network flow",
  "points": [
    {"id": "sec-limit.thesis", "text": "Coding agents ship code faster than review can check it, so security needs a check that runs live on the running system."},
    {"id": "sec-limit.numbers", "text": "In the Jev-IDS paper a Jev decision took 315 milliseconds and cost 74 dollars per million, against 2.42 seconds and 1,651 dollars for Gemini 3.6 Flash."},
    {"id": "sec-limit.accuracy", "text": "Accuracy is about the same, so the gain is speed and price, and that is what makes a live check affordable."},
    {"id": "sec-limit.end-to-end", "text": "The 315 milliseconds are measured end to end, including the network, which sits inside the range of 70 to 500 milliseconds on the earlier slide.", "must": false}
  ]
},
"sec-stream": {
  "topic": "what NetworkSentinel built, a cheap local filter and Jev as a side channel beside the traffic stream",
  "points": [
    {"id": "sec-stream.filter", "text": "Most traffic is routine, and plain local rules clear it for free before any model is asked."},
    {"id": "sec-stream.beside", "text": "Jev sits beside the stream as a side channel and raises alerts, so the traffic never waits for it."},
    {"id": "sec-stream.one-call", "text": "For a flow that looks odd, one call returns three answers, and a chain of conditions in code turns them into an alert or a saved record."},
    {"id": "sec-stream.gate-differs", "text": "The earlier security example was a gate in front of one agent command, which can wait a moment, while network traffic cannot.", "must": false}
  ]
},
"sec-questions": {
  "topic": "how NetworkSentinel structures its three typed questions and the single if statement that reads their answers",
  "points": [
    {"id": "sec-questions.three-types", "text": "NetworkSentinel asks three questions of different types in one call: a yes or no, a pick one and a scale from zero to four."},
    {"id": "sec-questions.code-decides", "text": "The alert rule is one expression with three conditions that compare those answers with 0.85 and 3, so the model answered and the code decided."},
    {"id": "sec-questions.examples", "text": "The Jev-IDS paper adds a few labelled examples next to the flow, and one example per category lifted F1 from 0.782 to 0.856.", "must": false}
  ]
},
"sec-middle": {
  "topic": "the gap in that alert rule, one cut at 0.85 with no outcome for an unsure answer",
  "points": [
    {"id": "sec-middle.one-cut", "text": "The rule has one cut at 0.85, so an answer of 0.84 gets no alert, exactly like an answer of 0.05."},
    {"id": "sec-middle.give-middle", "text": "I would give the unsure middle its own outcome, such as sending it to a person or to a slower model."},
    {"id": "sec-middle.split-or", "text": "The first question joins four conditions with or, and asked as four separate questions the code could tell which one fired.", "must": false}
  ]
}
```

- [ ] **Step 5: Add the script parts** to `deck/rehearsal.json`, between the `patterns` and `demo` parts.

```json
{"slide": "sec-limit", "say": [
  "A language model is too slow and too costly to judge every network flow live.",
  "Coding agents ship code faster than review can check it, so security needs a check that runs live on the running system.",
  "In the Jev-IDS paper a Jev decision took 315 milliseconds and cost 74 dollars per million, against 2.42 seconds and 1,651 dollars for Gemini 3.6 Flash.",
  "Accuracy is about the same, so the gain is speed and price, and that is what makes a live check affordable."
]},
{"slide": "sec-stream", "say": [
  "So what did NetworkSentinel build?",
  "Most traffic is routine, and plain local rules clear it for free before any model is asked.",
  "Jev sits beside the stream as a side channel and raises alerts, so the traffic never waits for it.",
  "For a flow that looks odd, one call returns three answers, and a chain of conditions in code turns them into an alert or a saved record."
]},
{"slide": "sec-questions", "say": [
  "Now the part I like most, the structure of the questions.",
  "NetworkSentinel asks three questions of different types in one call: a yes or no, a pick one and a scale from zero to four.",
  "The alert rule is one expression with three conditions that compare those answers with 0.85 and 3, so the model answered and the code decided."
]},
{"slide": "sec-middle", "say": [
  "But look at the gap in that alert rule.",
  "The rule has one cut at 0.85, so an answer of 0.84 gets no alert, exactly like an answer of 0.05.",
  "I would give the unsure middle its own outcome, such as sending it to a person or to a slower model."
]}
```

- [ ] **Step 6: Regenerate, then set the counts.** Run `python3 tools/build_slides.py deck > order.json`. Apply the "After Task 2" column of the count table; rename the two test functions to `_36_`. Repeat Task 1 Step 7 for the cost bounds (expect `Slides:          36`, `Talking points:  113 (75 must-say)`, about $1.22 and $1.53). In `deck/project/deck.json`, set `sections.s4.description` to `Putting it together: the chain, speculative fan-out, a security case and the live demo`.

- [ ] **Step 7: Verify.**

Run: `PYTHONPATH=. $PY -m pytest tests/unit tests/integration -q -o addopts=""`
Expected: all pass, including the six new tests and the length test (the script is about 20 min 35 s).

Run: `PYTHONPATH=. $PY -m director rehearse --simulate`
Expected: `Followed by rule: 35 of 35 transitions.`, `No slide was missed.`, worst lag under 15 s (about +14.2 s, on `wrap`, as today).

If a wording rule fails (`tests/unit/test_talk_content.py`: topic length, grounding and overlap; `tests/unit/test_jev.py:1704, 1725`: a topic must lead for its own slide and few slides may be crowded) or a transition is missed, change the wording the failure names. Keep every number, keep each point one sentence, and keep the first `say` sentence of a part built from words of that slide's topic.

- [ ] **Step 8: Commit.** `deck: the security segment's four slides, in words`.

---

### Task 3: `sec-limit`, the race

**Files:**
- Modify: `tools/build_slides.py` (`sec_limit_body`), `deck/project/deck.css`, `tests/unit/test_security_segment.py`

**Interfaces:**
- Consumes: `sec_limit_body()`, `html()`, `slide()` from Task 2; keyframes `walk-in` and `walk-grow` from the triage block.
- Produces, in `deck.css`, for Tasks 4 to 6:
  - `.sec-step`: appears once. `animation: walk-in 450ms ease-out both; animation-delay: var(--t)`.
  - `.sec-dot`: a 20px round dot that loops left to right along its parent `.sec-road`. `animation: sec-run var(--dur) linear infinite; animation-delay: var(--t, 0s)`, with `@keyframes sec-run` moving `left` from 0% to 100%.
  - `.sec-road`: `position: relative`, a 2px line, the dots' track.
  - Two stillness rules, each naming every animated `sec-` class in one selector list: `@media (prefers-reduced-motion: reduce) { … { animation: none; } }` and `.jv-mini .sec-…, … { animation: none !important; }`. Without animation, dots rest at an inline `left` that spreads them along the road.
  - `sec-track`, `sec-pin`, `sec-cut`: a thin track, a dot on it at an inline `left`, and a dashed cut mark at an inline `left`.

- [ ] **Step 1: Write the failing tests.**

```python
def test_the_race_shows_the_papers_numbers():
    text = slide("sec-limit")["text"]
    for shown in ("315 ms", "2.42 s", "$74", "$1,651", "Jev 0.856", "Gemini 0.880",
                  "end to end, including the network", "The queue is an illustration"):
        assert shown in text, shown

def test_the_slow_lane_is_as_much_slower_as_the_paper_measured():
    durs = sorted({float(d) for d in re.findall(r"--dur:([\d.]+)s", html("sec-limit"))})
    assert len(durs) == 2
    assert 7.6 <= durs[1] / durs[0] <= 7.8

def test_the_cost_bars_are_to_scale():
    widths = sorted(float(w) for w in re.findall(r'class="sec-bar[^"]*" style="width:([\d.]+)%', html("sec-limit")))
    assert widths[-1] == 100.0
    assert 4.3 <= widths[0] <= 4.7          # 74 / 1,651

def test_the_two_lanes_carry_the_same_number_of_flows():
    lanes = html("sec-limit").split('class="sec-lane')[1:]
    assert [lane.count('class="sec-dot"') for lane in lanes] == [4, 4]

def test_every_moving_part_stands_still_when_asked():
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
```

- [ ] **Step 2: Run them.** Expected: FAIL, `'315 ms'` not in text.

- [ ] **Step 3: Build the body in `sec_limit_body()`** below the `.head` and lede from Task 2:
  - `div.sec-race` with two `div.sec-lane`.
    - Lane 1: name `Jev`, time `315 ms`, small line `end to end, including the network`, a `.sec-road` with four `.sec-dot` at `--dur:1.6s` and `--t` of `0s`, `-0.4s`, `-0.8s`, `-1.2s`, end label `keeps up`.
    - Lane 2: name `Gemini 3.6 Flash`, time `2.42 s`, a `.sec-queue` of ten small dots that are `.sec-step` with `--t` from `0.8s` in steps of `0.6s`, a `.sec-road` with four `.sec-dot` at `--dur:12.3s` and `--t` of `0s`, `-3.075s`, `-6.15s`, `-9.225s`, end label `falls behind`. Both lanes carry four dots so that only the speed differs.
  - `div.sec-cost`: label `cost per million decisions`, a bar `class="sec-bar"` at `width:4.5%` labelled `$74`, a bar at `width:100%` labelled `$1,651`. Bars grow with `walk-grow`.
  - `p.note`: `Accuracy is close. F1: Jev 0.856, Gemini 0.880. The gain is speed and price. The queue is an illustration of the time per decision.`

- [ ] **Step 4: Add the `sec-` block to the end of `deck/project/deck.css`** with the shared classes from the Interfaces block and this slide's layout. Use only the deck's existing colour tokens. `walk-grow` scales on the x axis, so `.sec-bar` needs `transform-origin: left`. End the block with the two stillness rules (`prefers-reduced-motion` and `.jv-mini`).

- [ ] **Step 4b: Look at the still.** Run `python3 tools/preview.py`, open `preview.html`, and check this slide at 1920 × 1080: nothing is cut off, the footer is on one line, every number is readable.

- [ ] **Step 5: Regenerate and run the tests.**

Run: `python3 tools/build_slides.py deck > order.json && PYTHONPATH=. $PY -m pytest tests/unit tests/integration -q -o addopts=""`
Expected: all pass.

- [ ] **Step 6: Commit.** `deck: sec-limit, a race between Jev and a language model`.

---

### Task 4: `sec-stream`, the stream and its side channel

**Files:**
- Modify: `tools/build_slides.py` (`sec_stream_body`), `deck/project/deck.css`, `tests/unit/test_security_segment.py`

**Interfaces:**
- Consumes: `.sec-road`, `.sec-dot`, `.sec-step` from Task 3; the deck's existing `.flow`, `.node`, `.node.dash`, `.node.hot`, `.arrow`.

- [ ] **Step 1: Write the failing tests.**

```python
def test_the_side_channel_reads_as_the_real_alert_rule():
    text = slide("sec-stream")["text"]
    chain = ["one Jev call", "if suspicious ≥ 0.85", "and severity ≥ 3", "and kind ≠ benign", "ALERT"]
    positions = [text.index(c) for c in chain]
    assert positions == sorted(positions)
    assert "else: saved, no alert" in text

def test_the_stream_is_never_drawn_as_blocked():
    body = html("sec-stream")
    assert body.count('class="sec-dot"') >= 6          # traffic keeps flowing
    assert body.index("sec-road") < body.index('class="flow')   # the chain is below the stream
    assert "nothing is sent" in slide("sec-stream")["text"]
```

- [ ] **Step 2: Run them.** Expected: FAIL, `substring not found`.

- [ ] **Step 3: Build the body in `sec_stream_body()`** below the head and lede:
  - `div.sec-stream`: labels `live traffic` and `routine traffic passes, nothing is sent`; one `.sec-road` with seven `.sec-dot` at `--dur:5s`, delays spread evenly; a `div.sec-gate` on the road labelled `local rules, plain code, free`; one `div.sec-odd` dot that travels to the gate and drops below the road once, then stays there.
  - Below it, a `.flow` row: `.node` `one Jev call`, then three `.node.dash` reading `if suspicious &ge; 0.85`, `and severity &ge; 3`, `and kind &ne; benign`, then `.node.hot` `ALERT`, with `.arrow` between them. Each node is a `.sec-step`, `--t` from `1.6s` in steps of `0.5s`.
  - `p.note`: `else: saved, no alert`.

- [ ] **Step 4: Add this slide's layout and the `sec-odd` drop animation to the `sec-` block**, and add `sec-odd` to both stillness rules. Its base position is below the road, where it ends. Then look at the still, as in Task 3 Step 4b.

- [ ] **Step 5: Regenerate and run all tests.** Expected: all pass.

- [ ] **Step 6: Commit.** `deck: sec-stream, Jev beside the traffic`.

---

### Task 5: `sec-questions`, three answers and one if

**Files:**
- Modify: `tools/build_slides.py` (`sec_questions_body`), `deck/project/deck.css`, `tests/unit/test_security_segment.py`

**Interfaces:**
- Consumes: `.sec-step`, `sec-track`, `sec-pin`, `sec-cut`; the deck's `.split`, `.col`, `.chip`, `win()`, and the code-block markup of the slide `code` (`div.code > p`, `span.k`, `span.c`, `&#160;` for indentation).
- Produces: marker classes `sec-q1`, `sec-q2`, `sec-q3`, each readable on a paper card and on the ink background of `.code`: `sec-q1` a `--pink` fill, `sec-q2` a `--paper` fill with a 3px `--pink-deep` border, `sec-q3` a `--mute` fill; ink text on all three. The same class marks a card's type chip and that answer's variable in the code.

- [ ] **Step 1: Write the failing tests.**

```python
WORDING = {
    "is_suspicious": "Does this network event indicate malicious behavior, exploit activity, unauthorized tunneling, or C2 beaconing?",
    "threat_category": "Categorize the threat classification of this traffic.",
    "severity": "Rate the operational risk of this network anomaly.",
}

def test_the_cards_quote_networksentinel_word_for_word():
    text = slide("sec-questions")["text"]
    for name, wording in WORDING.items():
        assert name in text and wording in text, name

def test_each_answer_is_marked_like_its_variable_in_the_code():
    body = html("sec-questions")
    code = body[body.index('class="code"'):]
    for marker, name in (("sec-q1", "is_suspicious"), ("sec-q2", "threat_category"), ("sec-q3", "severity")):
        assert body.count(marker) == 2, marker
        assert re.search(rf'class="{marker}"[^>]*>{name}<', code), name

def test_the_rule_carries_networksentinels_real_cuts():
    text = slide("sec-questions")["text"]
    for shown in ("is_suspicious >= 0.85", "severity >= 3", 'threat_category != "benign"',
                  "ALERT_THRESHOLD_NOUL", "ALERT_MIN_SEVERITY", "Answer values are illustrative",
                  "simplified from app/worker.py"):
        assert shown in text, shown
```

- [ ] **Step 2: Run them.** Expected: FAIL.

- [ ] **Step 3: Build the body in `sec_questions_body()`** as a `.split` below the head and lede.
  - Left `.col`, three `div.sec-card.sec-step` with `--t` of `0.2s`, `1.4s`, `2.6s`. Each has a type chip carrying its marker class, the id in mono, the quoted wording, and an illustrative answer:
    - `sec-q1`, chip `yes / no · Noul`, `is_suspicious`, answer `0.91` on a `sec-track` with the `sec-pin` at 91% and a `sec-cut` at 85%.
    - `sec-q2`, chip `pick one · Choice`, `threat_category`, answer `exploit_attempt 0.84`, then in small mono `reconnaissance 0.09 · c2_beacon 0.04 · dns_tunneling 0.02 · benign 0.01`.
    - `sec-q3`, chip `scale 0–4 · Score`, `severity`, answer `3.2 · High` on a `sec-track` with the `sec-pin` at 80% and a `sec-cut` at 75%.
  - Right: `<div class="sec-step" style="--t:3.8s">` around `win("the alert rule, simplified from app/worker.py", …)` (`win()` has no style parameter), holding this code, with each variable name wrapped in a `span` of its marker class:

```python
if (is_suspicious >= 0.85
    and severity >= 3
    and threat_category != "benign"):
    alert()
else:
    pass  # saved, no alert
# 0.85 is ALERT_THRESHOLD_NOUL
# 3 is ALERT_MIN_SEVERITY
```

  - `p.note`: `The model answered. This file decided. Answer values are illustrative.`

- [ ] **Step 4: Add the card layout and the three marker classes to the `sec-` block.** Then look at the still, as in Task 3 Step 4b; the quoted questions are long, so check the left column does not overflow.

- [ ] **Step 5: Regenerate and run all tests.** Expected: all pass.

- [ ] **Step 6: Commit.** `deck: sec-questions, three answers plug into one if`.

---

### Task 6: `sec-middle`, the truth table

**Files:**
- Modify: `tools/build_slides.py` (`sec_middle_body`), `deck/project/deck.css`, `tests/unit/test_security_segment.py`

**Interfaces:**
- Consumes: `.sec-step`, `sec-track`, `sec-pin`, `sec-cut`; the deck's `.rule-label`.

- [ ] **Step 1: Write the failing tests.**

```python
ROWS = [
    ("0.85 or more", "3 or more", "not benign", "alert"),
    ("0.85 or more", "below 3", "any", "saved, no alert"),
    ("0.85 or more", "3 or more", "benign", "saved, no alert"),
    ("below 0.85", "any", "any", "saved, no alert"),
]

def test_the_table_is_networksentinels_rule_row_by_row():
    text = slide("sec-middle")["text"]
    for row in ROWS:
        assert " ".join(row) in text, row

def test_only_the_row_below_the_cut_is_highlighted_and_it_shows_three_answers():
    body = html("sec-middle")
    assert body.count("sec-row hot") == 1
    hot = body[body.index("sec-row hot"):]
    for left, label in (("5%", "0.05 clearly fine"), ("50%", "0.50 cannot tell"), ("84%", "0.84 very likely")):
        assert f'class="sec-pin" style="left:{left}"' in hot and label in hot, label
    assert 'class="sec-cut" style="left:85%"' in hot

def test_the_slide_says_what_hendrik_would_change():
    text = slide("sec-middle")["text"]
    assert "Give the middle its own outcome" in text
    assert "four yes/no questions" in text
```

- [ ] **Step 2: Run them.** Expected: FAIL.

- [ ] **Step 3: Build the body in `sec_middle_body()`** below the head and lede.
  - `div.sec-table`: a four-column grid. A header row `suspicious`, `severity`, `kind`, `what the code does`, then one `div.sec-row` per entry of `ROWS`, cells in that order. The last row is `div.sec-row hot` and is a `.sec-step` at `--t:1.2s`.
  - Inside the hot row, under its cells, one `sec-track` with a `sec-cut` at `left:85%` and three `sec-pin` at `left:5%`, `left:50%`, `left:84%`, labelled `0.05 clearly fine`, `0.50 cannot tell`, `0.84 very likely`.
  - Two `div.rule-label.sec-step` (`--t:2.2s`, `2.8s`) under a `p.label` `What I would change`:
    - `Give the middle its own outcome: a person, or a slower model.`
    - `Ask the four-way or as four yes/no questions in the same call, so code can tell which one fired.`

- [ ] **Step 4: Add the table grid and the `hot` row style to the `sec-` block.** The highlight follows `.node.hot` (pink fill, ink border). Then look at the still, as in Task 3 Step 4b.

- [ ] **Step 5: Regenerate and run all tests.** Expected: all pass.

- [ ] **Step 6: Commit.** `deck: sec-middle, one cut and no middle`.

---

### Task 7: Check it as an audience would see it

**Files:**
- Modify: `README.md` (lines 42, 56, 218, 223, 230, 233, 268: every count, length, lag and cost it states, including the "at 1.0" amount on line 56)

- [ ] **Step 1: Bring the README up to date** from real output.

Run: `PYTHONPATH=. $PY -m director check` and `PYTHONPATH=. $PY -m director rehearse --simulate`
Copy the slide count (36), questions per tick, token counts, dollar amounts, script length and transitions (35 of 35) into the README lines above.

- [ ] **Step 2: Run everything once more.**

Run: `PYTHONPATH=. $PY -m pytest tests/unit tests/integration -q -o addopts=""`
Expected: all pass.

- [ ] **Step 3: Look at the four stills together.**

Run: `python3 tools/preview.py`, then open `preview.html` at 1920 px wide.
Expected: the four slides read as one segment in the deck's look; nothing is cut off or overlaps a footer; the final state of each animation makes sense without having seen the motion.

- [ ] **Step 4: Look at it on stage.**

Run: `PYTHONPATH=. $PY -m director serve --simulate`, open the printed address in Chrome, press `?` for the keys, and step from `patterns` to `demo` and back.
Expected: each slide animates when it appears and again when re-entered; the tray's small copies are legible; the yellow "simulated" badge is on.

- [ ] **Step 5: Re-check every fact against its source**, by eye, with the paper's Tables 2 and 4 (`https://arxiv.org/html/2610.01079`) and NetworkSentinel's `app/worker.py` and `app/config.py` open: the seven paper numbers, the three quoted questions, the two thresholds, the alert rule.

- [ ] **Step 6: Commit and report.** Commit `README: counts and costs for 36 slides`. Report to Hendrik, plainly:
  - what passed, with the test count;
  - that the browser tests in `tests/e2e` were not run (the worktree has no `node_modules` and nothing may be installed), so the count literals edited there are unverified;
  - that nothing was pushed.

---

## Left for Hendrik

- **Speech vocabulary.** `NetworkSentinel`, `Jev-IDS` and `Gemini` are not in `deck/talk.json`'s `vocabulary`, so Chrome's recognition gets no hint for them. Adding them requires each to appear twice in `deck/bench_passage.txt` (`tests/integration/test_bench_cli.py:147-155`), which is at its 320-word limit. A reviewer confirmed this edit passes (319 words, all 35 terms at least twice): delete "There are four answer types. "; "In this deck, a Score or a Box is rare." becomes "A Score or a Box is rare."; "That is speculative fan-out: ask before you need the answer." becomes "That is speculative fan-out."; "Because the number is calibrated, a threshold of 0.7" becomes "A calibrated threshold of 0.7"; "quotes about 100 milliseconds" becomes "quotes 100 milliseconds"; "lists that jaggedness openly." becomes "lists that jaggedness."; "So, in 2 lines" becomes "In 2 lines"; and after "…are my examples." add "NetworkSentinel puts Jev beside network traffic, and Jev-IDS measured it against Gemini. NetworkSentinel, Jev-IDS and Gemini are the security case."
- **The `learnings` wording** in Task 1 Step 4 was drafted from that slide's notes and is his to rewrite.
- **The order of the three closing slides** (`review-context`, `learnings`, `triage`) is inferred from how their notes refer to each other.
- **Browser tests** were not run; the count literals in `tests/e2e` were edited by reading.
