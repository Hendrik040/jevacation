# jevacation

A talk and demo about building with Jev, TypeSafe AI's System One decision model: **Find Your One Decision**.

Status: the slide deck is built. The voice-driven demo (Jev picks which slide to show, plain code composes it) is planned but not built yet.

## What is here

| Path | What it is |
| --- | --- |
| `deck/project/` | The Claude Slides artifact source: `deck.json`, `deck.css`, `slides/*.html` (27 slides with speaker notes) |
| `deck/assets/` | Textures used by the deck (sky wash, dither blob and ramp) |
| `tools/build_slides.py` | Generates every slide file from one script. Edit this, not the HTML |
| `tools/preview.py`, `tools/shot.js`, `tools/sheet.py` | Local preview: one HTML page, Playwright screenshots, contact sheets |
| `brand-kit/` | Visual tokens and components inspired by TypeSafe's public site (`kit.css`, textures, style board) |

## Rebuild and preview

```bash
python3 tools/build_slides.py deck     # writes deck/project/slides/*.html and prints the slide order
python3 tools/build_slides.py deck > order.json
python3 tools/preview.py               # writes preview.html
mkdir -p shots && node tools/shot.js   # needs `npm i playwright`; writes shots/<slide>.png
```

The published deck loads the three images as artifact assets (`/_blob/...` ids in `build_slides.py`); `preview.py` maps them back to `deck/assets/`.

## Notes

- Fonts are free stand-ins (Inter Tight, Inter, Fragment Mono, VT323). No TypeSafe logo, artwork or font files are included.
- Numbers on slides about speed and cost are TypeSafe's own claims, labelled as such. Numbers inside the example windows are illustrative.
- Bracketed items in the speaker notes mark details only the presenter can fill in.
- Never commit a `TYPESAFE_API_KEY`. The key belongs on a server, in `.env`, which is git-ignored.
