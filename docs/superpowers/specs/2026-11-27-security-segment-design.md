# Security segment for "Find Your One Decision": design

Date: 27 November 2026. Status: reviewed once by a fresh reader, waiting for Hendrik's approval.

## Intent and why

Hendrik presents this deck in a 45-minute DevRel interview at TypeSafe (about 25 minutes of talk). The room is two groups at once: engineers who have read the Jev docs but not built with it, and people who have only heard the hype.

He wants a short security segment that carries one thesis:

> Coding agents ship code faster than review can check it, so vulnerabilities will keep getting merged. Security therefore needs a check that runs live, on the running system. Regular language models are too slow and too expensive to judge every network flow. A System One model such as Jev makes that practical.

He does not want to build a detector. Two existing projects already did that. He wants **a visualization that makes their idea obvious in seconds**, quotes their data, and uses the way they structured their Jev questions (as an if/else) to teach patterns for building with Jev.

The two source projects:

- **Jev-IDS**, a research paper: Severo, Quincozes, Dias, "Jev-IDS: A System One Model for Network Intrusion Detection in Label-Scarce and Zero-Day Scenarios", arXiv:2610.01079v1, CC BY 4.0. This is the source of every measured number.
- **NetworkSentinel**, an open-source prototype: `github.com/brainstormity/Jev-Network-Packet-Analyzer`, MIT. This is the source of the question structure and the alert rule. It publishes no accuracy figures.

## Goals

1. **The limit.** Show, with the paper's numbers, that a language model is too slow and too costly to judge every flow, and that Jev is several times faster and cheaper at about the same accuracy.
2. **What they built.** Show the shape of the system: traffic never stops, cheap code clears most of it, Jev sits beside the stream, code turns its answers into an alert.
3. **The question structure.** Show NetworkSentinel's three questions and its alert rule as an if/else, then show which combinations of answers have no good outcome.
4. Each slide is understandable in a few seconds by both audience groups. The whole segment runs about three minutes.
5. Every number and quote on a slide is traceable to its source, and the slide names the source.

## Non-goals

- No live Jev requests, no detector, no replay of labelled data, no application under attack. These were discussed and set aside.
- No change to the director or the stage page. This is deck content only.
- No code taken from NetworkSentinel.
- The existing `demo` slide is not touched. Whether it stays is Hendrik's separate decision.
- No other existing slide is edited. Where the segment seems to disagree with one (see "Fit with existing slides"), the new slides and their notes explain the difference. *My call.*

## Anti-goals (these would make it a failure even if it looks good)

- Implying Jev is more accurate than the language model. In the paper it is slightly less accurate (F1 0.856 against 0.880).
- Quoting the paper's abstract. Its figures ("GPT-5.6 Luna", "4.8 times faster", "3.8 times cheaper", "15 times fewer false alarms") do not appear in the experiments. Only numbers from the body's tables may be used.
- Presenting NetworkSentinel as proven, or showing invented thresholds as if they were its real ones.
- Drawing Jev as a wall in front of the traffic. Both sources place it as a side channel that raises alerts.
- Any made-up value that is not labelled as illustrative.
- Breaking the deck: `director check`, the test suite and the simulated rehearsal must pass afterwards.

## Constraints

- Slides are generated. `tools/build_slides.py` is the source of truth and rewrites `deck/project/slides/*.html`, `deck/slides.json` and the order in `deck/project/deck.json`. Edit the generator, not the HTML.
- Each new slide needs an entry in `deck/talk.json` (a topic and talking points), because the director follows the talk from those. New proper nouns may need entries in the vocabulary and the misheard-word fixes.
- No JavaScript in slides. The triage slide (branch `deck/triage-slide`, commit `b81ac4a`) is the precedent for an animated walkthrough: CSS only, steps that build up, radio buttons for tabs.
- Each slide must still make sense as a still image (published deck, screenshots, reduced motion). The final state of any animation carries the full meaning.
- Work happens on a new branch in its own worktree, like the other slide branches. No push without Hendrik's OK. Never open or print `.env`.
- Playwright is not installed on this Mac and must not be installed without Hendrik's OK, so the browser tests cannot run here.
- The take-home asks for about four hours of preparation. Keep the segment small.
- `tests/integration/test_rehearse_real.py` requires the written run-through in `deck/rehearsal.json` to be 12 to 18 minutes long, with a part of 3 to 7 sentences for every slide. It is about 17.4 minutes today, so four new parts do not fit under the current limit. See "Decided by Hendrik".
- The slide count, talking-point totals and transition count are hard-coded in four test files, and every slide branch edits them.
- The triage slide's walkthrough styles are only on `deck/triage-slide`. They are not in `deck/last-1-percent` or `main`.

## Approaches considered

1. **A live replay tool** in its own repo: labelled web requests streamed through keyword rules and through rules plus Jev, with counts of caught, missed and false alarms. It would have produced Hendrik's own evidence. Set aside: no public dataset had both usable labels and a usable licence, it needed live API runs, and Hendrik said he wants a visualization of the existing work, not a new detector.
2. **A replay of the Jev-IDS flow data.** Set aside: it re-runs someone else's result on numeric data, which TypeSafe documents as a weak spot for Jev.
3. **Explanatory slides in this deck that visualize the two projects.** Chosen by Hendrik: "a good visualization that makes these concepts very apparent in an easy to understand and quick manner", quoting their data and showing the question structure as an if/else.

Within approach 3, Hendrik looked at browser mockups and chose:

- All three beats: the limit (a race between two lanes), what they built (a stream), and the question structure.
- For the question structure: "Y, then Z", meaning question cards that plug into the real `if` statement, followed by a truth table. He added that he also likes "X", the flowchart.

The mockups are kept at `~/Projects/jev-sec-monitor/.superpowers/brainstorm/33876-1795818424/content/` (`viz-directions.html` and `question-structure.html`). They show layout and motion only, not final styling.

## The design

Four new slides, placed together after `patterns` and before `demo`, in the section "Putting it together". By that point the audience has seen the question types, the fan-out and the split between judgment and code, so the segment can use all three.

*My call, not Hendrik's:* the placement, building it as deck slides instead of a separate page, and folding the flowchart into slide 2. Reasons are given where each appears.

### Slide 1, `sec-limit`: the limit of current models

Two lanes receive the same stream of flows.

- Top lane, Jev: dots cross quickly and nothing queues. Label: 315 ms per decision, with the words "end to end, including the network".
- Bottom lane, a language model (Gemini 3.6 Flash): each dot takes about 7.7 times as long and a queue builds on the left. Label: 2.42 s per decision.
- Cost per million decisions as two bars: $74 and $1,651.
- One plain line: accuracy is close (F1 0.856 against 0.880), the gain is speed and price.
- A lead-in line that states the thesis about coding agents and live checks.
- Source line: the paper, Tables 2 and 4, one labelled example per category, NSL-KDD.

### Slide 2, `sec-stream`: what they built

A horizontal stream of traffic dots. A marker for local rules (plain code, free) lets almost all of them pass. One odd dot drops to a side channel below the stream.

The side channel is drawn as the flowchart Hendrik liked: one Jev call, then three chained conditions (`if suspicious ≥ …`, `and severity ≥ …`, `and kind ≠ benign`), ending in an alert, with "else: log it" underneath. *My call:* the stream and the flowchart describe the same pipeline, so they share one slide instead of taking two.

- The side channel is visibly beside the stream, and the stream never stops for it.
- Source line: NetworkSentinel, `app/worker.py`.

### Slide 3, `sec-questions`: three answers, one if

Left: three cards that appear one at a time, each with the question type, the question's id, its wording quoted from NetworkSentinel, and an answer.

| id | type | wording |
| --- | --- | --- |
| `is_suspicious` | yes/no (Noul) | "Does this network event indicate malicious behavior, exploit activity, unauthorized tunneling, or C2 beaconing?" |
| `threat_category` | pick one (Choice) | "Categorize the threat classification of this traffic." Options: `benign`, `c2_beacon`, `dns_tunneling`, `exploit_attempt`, `reconnaissance` |
| `severity` | scale 0–4 (Score) | "Rate the operational risk of this network anomaly." |

Right: the alert rule as code, with each variable in the colour of its card.

```python
if (is_suspicious >= ALERT_THRESHOLD_NOUL
        and severity >= ALERT_MIN_SEVERITY
        and threat_category != "benign"):
    alert()
else:
    log()
```

- The answer values on the cards are illustrative and the slide says so.
- The slide shows the real defaults from NetworkSentinel's `app/config.py` beside the names: `ALERT_THRESHOLD_NOUL` is 0.85 and `ALERT_MIN_SEVERITY` is 3.
- A closing line: the model answered, this file decided.

### Slide 4, `sec-middle`: the unsure middle has no rule

A truth table of answer combinations and what NetworkSentinel's code does with each, using its real cut of 0.85. One row is highlighted: every `is_suspicious` answer below 0.85 gets the same treatment, so 0.84 ("very likely") and 0.50 ("can't tell") are both logged exactly like 0.05 ("clearly fine"). The rule has one cut and no middle.

Below the table, what Hendrik would change, as two short lines:

- Give the middle its own outcome, such as sending it to a person or a slower model. This connects to the deck's own 0.3 to 0.7 band on the `demo` slide.
- The first question joins four conditions with "or". Asked as four separate yes/no questions in the same call, the code could tell which one fired.

The speaker notes also carry the paper's pattern of putting labelled examples next to the flow: one example per category lifted F1 from 0.782 to 0.856.

### Fit with existing slides

- `why` says a Jev answer takes about 100 milliseconds, according to TypeSafe. `sec-limit` shows 315 ms. Both are right: the paper measured from the researchers' machine, end to end, including the network and the provider's overhead. The slide's label and its notes say so, because TypeSafe engineers will ask.
- `ex-security` shows Jev as a gate in front of an agent's own command. That is a different case: one action that can wait a moment for a check. Network traffic cannot wait, which is why this segment puts Jev beside it. The notes of `sec-stream` make that link in one sentence.

### For every new slide

- Speaker notes in the deck's existing voice.
- A `deck/talk.json` entry with a topic and two or three talking points.
- A source line in the footer.

## Facts sheet

These came from a reading pass over the paper's HTML version and NetworkSentinel's `worker.py`. **The builder re-checks each one against the source before it goes on a slide.**

Paper (body, not abstract), 2,000 flows from NSL-KDD KDDTest+, model `jev-1.13.0`, baseline Gemini 3.6 Flash:

| | Jev | Gemini 3.6 Flash | ratio |
| --- | --- | --- | --- |
| Latency per successful call, k=1 (Table 4) | 315 ms | 2.42 s | 7.7× |
| Cost per 1M decisions, k=1 (Table 4) | $74 | $1,651 | 22× |
| F1, k=1 (Table 2) | 0.856 ± 0.025 | 0.880 ± 0.020 | |
| F1, k=0 (Table 2) | 0.782 ± 0.005 | not recorded here | |

- k is the number of labelled examples per category placed in the request.
- The paper's verdict rule is `p_attack >= 0.5`, applied locally. Jev returns no verdict.
- Costs are list-price estimates. The paper says NSL-KDD does not reflect current traffic.
- The paper describes the intended placement as an asynchronous side channel, not an inline filter.

NetworkSentinel:

- Alert rule in `process_event`: `should_alert = is_suspicious >= settings.ALERT_THRESHOLD_NOUL and severity >= settings.ALERT_MIN_SEVERITY and threat_category != "benign"`.
- Before any Jev call, code clears traffic such as QUIC, TLS application data on common ports, trusted CDN ranges and empty payloads, and uses a cache of earlier benign verdicts.
- The README calls it a proof of concept that should not be relied on as a production security system.
- Defaults in `app/config.py`, repeated in `.env.example`: `ALERT_THRESHOLD_NOUL = 0.85`, `ALERT_MIN_SEVERITY = 3`, `JEV_MODEL = "jev-latest"`.
- On errors, the worker retries the same request, with the same API key, against a second domain (`thejevai.com`). This is not on any slide. Whether to mention it in Q&A is Hendrik's call.

## Decided by Hendrik on 27 November

1. **The talk grows.** The rehearsal length limit in `tests/integration/test_rehearse_real.py` is raised from 18 to about 21 minutes. No existing slide is shortened or cut. The interview allows roughly 25 minutes of presenting.
2. **All three new slides are in the presented deck.** `deck/last-1-percent` (review-context), `deck/triage-slide` (triage) and `deck/learnings-slide` (learnings) each add one slide on top of commit `7973f99`. They are combined into one branch first, and the security segment is built on top of that. The triage slide's walkthrough styles are then available for reuse. Combining needs care: all three edit the same hard-coded slide counts, `deck/rehearsal.json` and `deck/talk.json`.

## Left to the builder

- Exact layout, timing and motion, reusing the deck's existing classes where they fit.
- Slide titles, in the deck's Title Case voice.
- Wording of talking points and speaker notes, and any vocabulary or misheard-word entries.
- Whether slide 2 animates or builds up in steps.

## Verification

- The three slide branches are combined and their tests pass before any security slide is added.
- `python3 tools/build_slides.py deck > order.json` runs clean and the four slides appear in order after `patterns`.
- `.venv/bin/python -m director check` reports the deck as valid.
- `.venv/bin/python -m pytest tests/unit tests/integration -q -o addopts=""` passes.
- `.venv/bin/python -m director rehearse --simulate` still follows the talk.
- Each new slide is looked at in the preview at full size, in motion and as a still.
- Every number and quote is checked against the paper and the repository.
