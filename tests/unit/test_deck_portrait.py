"""The cover portrait must look the same on every screen size.

The portrait is dithered in one-pixel dots. Drawn with `image-rendering: pixelated`, a slide that is
shrunk (the review page at half size, a 1280 by 720 projector, a window that is not full screen)
keeps some pixels and drops the rest: whole areas turn black, or a plaid pattern appears that is not
in the picture. Drawn smoothly, it is identical at full size, because it is shown at its own size.
"""

from __future__ import annotations

import re
import struct
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CSS = (REPO / "deck" / "project" / "deck.css").read_text(encoding="utf-8")
PORTRAIT = REPO / "deck" / "assets" / "portrait-hendrik-talk.png"


def rule(selector: str) -> str:
    match = re.search(rf"(?m)^{re.escape(selector)}\s*\{{([^}}]*)\}}", CSS)
    assert match, f"{selector} is not in deck.css"
    return match.group(1)


def test_the_portrait_is_not_drawn_pixel_by_pixel() -> None:
    body = rule(".portrait")
    assert "pixelated" not in body and "crisp-edges" not in body, body


def test_the_portrait_is_shown_at_its_own_size() -> None:
    width, height = struct.unpack(">II", PORTRAIT.read_bytes()[16:24])
    body = rule(".portrait")
    assert f"width: {width}px" in body and f"height: {height}px" in body, (width, height, body)
