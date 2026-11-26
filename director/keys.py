"""The names of the questions the director asks on a tick.

A question's name is ours: TypeSafe says question names are for the caller's code and
are not sent to the model. The answers come back under the same names, so the question
builder, the answer reader and the simulated client all use the helpers below.
"""

from __future__ import annotations

STILL_ON_TOPIC = "still_on_topic"
"""Noul: is the presenter still on the topic of the slide on screen?"""
HANDING_OFF = "handing_off"
"""Noul: is the presenter wrapping this topic up and moving on? Talk mode only."""
ASKS_NEXT = "asks_next"
"""Noul: is the presenter asking for the next slide, or saying they go to it now? Talk mode only."""
ONLY_PREVIEWING = "only_previewing"
"""Noul: is the presenter only announcing what comes later, without starting on it? Talk mode only."""

LAYOUT = "layout"
"""Choice: which prepared layout suits an answer to what was just asked? Q&A mode only."""
LAYOUT_FITS = "layout_fits"
"""Noul, the companion of `layout`: does any of the layouts fit?"""
HEADLINE = "headline"
"""Choice: which prepared headline suits it? Q&A mode only."""
HEADLINE_FITS = "headline_fits"
"""Noul, the companion of `headline`: does any of the headlines fit?"""

STARTED = "started__"
"""Prefix. `started__<slide id>` is a Noul: has the presenter started on that slide's topic?
In Q&A mode the same key asks whether the latest question asks about that slide's topic."""
COVERED = "covered__"
"""Prefix. `covered__<talking point id>` is a Score: how completely has that point been covered?"""
ABOUT = "about__"
"""Prefix. `about__<block id>` is a Noul: is what was just said about that block? Q&A mode only."""

SINGLE = (STILL_ON_TOPIC, HANDING_OFF, ASKS_NEXT, ONLY_PREVIEWING, LAYOUT, LAYOUT_FITS, HEADLINE, HEADLINE_FITS)
PREFIXES = {"started": STARTED, "covered": COVERED, "about": ABOUT}

SCORE_LEVELS: tuple[str, ...] = (
    "Not mentioned at all",
    "Briefly or indirectly mentioned",
    "Mentioned directly",
    "Mostly covered",
    "Covered well and with useful detail",
)
"""The five coverage levels, word for word from TypeSafe's Intelliprompter cookbook.
A Score answer is the expected level counted from 0, so it runs from 0 to 4."""

TOP_LEVEL = len(SCORE_LEVELS) - 1


def started_key(slide_id: str) -> str:
    return STARTED + slide_id


def covered_key(point_id: str) -> str:
    return COVERED + point_id


def about_key(block_id: str) -> str:
    return ABOUT + block_id


def parse_key(key: str) -> tuple[str, str]:
    """Split a question name into its kind and the id it is about.

    `started__why` gives `("started", "why")`. A single question such as `still_on_topic`
    gives `("still_on_topic", "")`. Anything else gives `("", "")`.
    """
    if key in SINGLE:
        return key, ""
    for kind, prefix in PREFIXES.items():
        if key.startswith(prefix) and len(key) > len(prefix):
            return kind, key[len(prefix):]
    return "", ""
