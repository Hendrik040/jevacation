"""Shared helpers for the tests: a small deck and short ways to build answers.

The small deck has five slides in one script, with talking points, and a block library with
two layouts, so every rule can be exercised without loading the real talk.
"""

from __future__ import annotations

import json
from typing import Any, Mapping

from director.config import Settings, settings_from_dict
from director.types import Block, ChoiceRead, Deck, Headline, Layout, Slide, TalkingPoint, TickAnswers

SLIDE_IDS = ("intro", "price", "types", "limits", "end")


ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
"""The four bytes every zstd frame starts with."""


def sent_json(content: bytes, content_encoding: str | None = None) -> Any:
    """The JSON a client sent to a stand-in for TypeSafe's server.

    The SDK compresses a body of 1024 bytes or more with zstd wherever Python has zstd: from
    Python 3.14 on, or earlier with the `backports.zstd` package. So a stand-in has to read both
    forms, or the same test passes on one computer and fails on the next. A body that a server
    library has already unpacked is read as it is.
    """
    encoding = (content_encoding or "").strip().lower()
    if encoding not in ("", "identity", "zstd"):
        raise AssertionError(f"a request arrived with the Content-Encoding {content_encoding!r}, which no stand-in reads")
    if encoding == "zstd" and content.startswith(ZSTD_MAGIC):
        try:
            from compression.zstd import decompress  # Python 3.14 and later
        except ImportError:
            from backports.zstd import decompress  # the SDK's own fallback on earlier versions
        content = decompress(content)
    return json.loads(content)


def make_deck() -> Deck:
    """Five slides. `intro` does not listen. `price` has two must-say points and one nice-to-have."""
    slides = (
        Slide("intro", 0, "Welcome", "Opening", "the title of the talk and who is speaking", listen=False),
        Slide(
            "price",
            1,
            "What It Costs",
            "Basics",
            "what a call to the model costs",
            (
                TalkingPoint("price.per_million", "The price is quoted per million input tokens."),
                TalkingPoint("price.output_free", "Output tokens are free."),
                TalkingPoint("price.compare", "A language model call costs far more.", must=False),
            ),
        ),
        Slide(
            "types",
            2,
            "Three Answer Types",
            "Basics",
            "the three types of answer the model returns",
            (TalkingPoint("types.three", "There are three answer types: yes or no, a choice, and a score."),),
        ),
        Slide("limits", 3, "Where It Fails", "Warnings", "the tasks the model is bad at"),
        Slide(
            "end",
            4,
            "Thank You",
            "Closer",
            "the closing line and the invitation to ask questions",
            (TalkingPoint("end.ask", "Ask the room for questions."),),
        ),
    )
    blocks = (
        Block("b-price", "stat", "the price of a call", "Price", "$0.04", "per million input tokens", "Docs", "vendor claim"),
        Block("b-speed", "stat", "how fast a call is", "Speed", "100 ms", "most calls", "Docs", "vendor claim"),
        Block("b-limit", "stat", "how much text fits in one request", "Limit", "64k", "tokens per request", "Docs"),
        Block("b-maths", "caveat", "whether the model can do arithmetic", "Maths", "Keep arithmetic in code.", "", "Docs"),
        Block("b-count", "caveat", "whether the model can count", "Counting", "It does not count reliably.", "", "Docs"),
        Block("b-step", "step", "how to start using the model", "First step", "Find one decision.", "", "Talk"),
    )
    headlines = (
        Headline("h-numbers", "The Numbers", "the question asks for figures such as price, speed or limits"),
        Headline("h-careful", "Where To Be Careful", "the question asks about weak spots or risks"),
    )
    layouts = (
        Layout("numbers", "the answer is two or three figures", ("stat",), 2, 3),
        Layout("rows", "the answer is a short list of facts, steps or warnings", (), 2, 4),
    )
    return Deck(
        slides=slides,
        blocks=blocks,
        headlines=headlines,
        layouts=layouts,
        vocabulary=("Jev", "Noul"),
        fixes={"jeff": "Jev"},
    )


def make_settings(**sections: Mapping[str, Any]) -> Settings:
    """Default settings with some values replaced, for example `make_settings(timers={"cooldown_s": 0.0})`."""
    return settings_from_dict({name: dict(values) for name, values in sections.items()})


def answers(
    *,
    still: float | None = None,
    handing_off: float | None = None,
    asks_next: float | None = None,
    previewing: float | None = None,
    started: Mapping[str, float] | None = None,
    covered: Mapping[str, float] | None = None,
    not_mentioned: Mapping[str, float] | None = None,
    blocks: Mapping[str, float] | None = None,
    layout: ChoiceRead | None = None,
    headline: ChoiceRead | None = None,
) -> TickAnswers:
    """A `TickAnswers` with short argument names. Everything left out was "not asked"."""
    return TickAnswers(
        still_on_topic=still,
        handing_off=handing_off,
        asks_next=asks_next,
        only_previewing=previewing,
        started=dict(started or {}),
        covered=dict(covered or {}),
        not_mentioned=dict(not_mentioned or {}),
        blocks=dict(blocks or {}),
        layout=layout,
        headline=headline,
    )
