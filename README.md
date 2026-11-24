# jevacation

A talk and demo about building with Jev, TypeSafe AI's System One decision model: **Find Your One Decision**.

Status: the slide deck is built. The live part, where the deck listens and Jev picks the slide, is designed but not built yet. See "Planned: the always-on loop" below.

## What is here

| Path | What it is |
| --- | --- |
| `deck/project/` | The Claude Slides artifact source: `deck.json`, `deck.css`, `slides/*.html` (28 slides with speaker notes) |
| `deck/assets/` | Textures used by the deck (sky wash, dither blob and ramp) |
| `tools/build_slides.py` | Generates every slide file from one script. Edit this, not the HTML |
| `tools/preview.py`, `tools/shot.js`, `tools/sheet.py` | Local preview: one HTML page, Playwright screenshots, contact sheets |
| `brand-kit/` | Visual tokens and components inspired by TypeSafe's public site (`kit.css`, textures, style board) |

## Rebuild and preview

```bash
python3 tools/build_slides.py deck > order.json   # writes deck/project/slides/*.html, updates the order in deck.json
python3 tools/preview.py                          # writes preview.html
mkdir -p shots && node tools/shot.js              # needs `npm i playwright`; writes shots/<slide>.png
node tools/shot.js hook fanout-live               # or only the slides you name
```

The generator is the source of truth: it rewrites every slide file, sets the slide order in `deck.json`, and removes slide files it no longer produces.

The published deck loads the three images as artifact assets (`/_blob/...` ids in `build_slides.py`); `preview.py` maps them back to `deck/assets/`.

## Planned: the always-on loop

Not built yet. The deck will listen all the time. On every tick it asks Jev one yes/no question per slide it might need, which is TypeSafe's [speculative fan-out](https://docs.typesafe.ai/patterns/fan-out.md) pattern. The leading options are rendered before they are needed, and plain code decides whether anything changes. Staying on the current slide is the default.

```mermaid
flowchart LR
  subgraph Browser["Stage page (browser)"]
    mic["Mic and speech-to-text"]
    keys["Keys: arrows override, space pauses"]
    stage["Stage: shows one slide"]
    tray["Candidate tray: leading options, already rendered"]
  end
  subgraph Director["Director (local Python server)"]
    win["Rolling window: just_said, on_this_slide"]
    pick["Candidate picker"]
    ask["Question builder: one yes/no per candidate"]
    rules["Rules: thresholds, repeated agreement, timers"]
    comp["Composer"]
    rec["Recorder"]
  end
  jev["Jev (TypeSafe API): one call per tick"]
  files["Deck files: slides, talking points, blocks"]
  replay["Replay harness"]
  mic --> win --> pick --> ask --> jev --> rules --> stage
  files --> pick
  rules --> comp --> tray --> stage
  keys --> stage
  rec --> replay
```

- Jev returns probabilities and never acts. The rules that change a slide live in code.
- The browser decides nothing. Arrow keys act on the stage directly, so they work with the server or the network down.
- Every tick is recorded, so a rehearsal can be replayed to tune thresholds.
- The loop starts from TypeSafe's [Intelliprompter cookbook](https://docs.typesafe.ai/cookbooks/intelliprompter.md), which ticks off talking points from a live transcript, and extends it to drive the slides.

## Notes

- Fonts are free stand-ins (Inter Tight, Inter, Fragment Mono, VT323). No TypeSafe logo, artwork or font files are included.
- Numbers on slides about speed and cost are TypeSafe's own claims, labelled as such. Numbers inside the example windows are illustrative.
- Bracketed items in the speaker notes mark details only the presenter can fill in.
- Never commit a `TYPESAFE_API_KEY`. The key belongs on a server, in `.env`, which is git-ignored.
