"""Property tests for the rules engine, and a comparison with a second reading of its specification.

`director/rules.py` is tested here as a black box. Nothing in this file looks at how `Rules` keeps
its state: the tests call the public methods, read the public attributes, and compare what comes
back with what the specification promises. The specification is the module docstring of
`director/rules.py`, the summaries in `RULES`, the docstrings of the public methods of `Rules`, and
the docstrings in `director/config.py`.

There are four kinds of test.

1. Invariants. A random session (ticks, failed requests, slide keys, mode switches, pauses and the
   composed-slide buttons, at times that never go backwards) is played against `Rules`. After every
   step an observer, the `Session` class, checks everything the specification promises about that
   step. The observer keeps its own notes and never trusts the bookkeeping of `Rules`.
2. A reference model. `ReferenceTalk` is a second, independent implementation of the decision
   order for talk mode. It counts by looking back over the answers it has kept, so it shares no
   bookkeeping with `Rules`. Random talk-mode sessions must be decided the same way by both.
3. Same-answer properties: playing a session twice, moving it in time, reordering the keys of an
   answer, or dropping a Choice that may not be read, must not change a single decision.
4. Boundary properties: every threshold and every timer is hit exactly, and one step short of it.

Readings. Where the specification does not say what happens, the tests take the readings below.
Each one is what `rules.py` does today and each one errs on the side of staying.

R1. Any slide key press starts the counts again, also one that leaves the slide where it is.
R2. A jump candidate must be `other_lead` ahead of the best other slide that was asked about on
    the tick. When no other slide was asked about, it must be `other_lead` ahead of zero.
R3. A slide with no must-say point is never finished. The docstring of `Rules.finished` says so,
    the summary of the `finished` rule does not.
R4. An answer about the slide on screen itself is ignored. It is neither a candidate nor a rival.
R5. "Only previewing" means `only_previewing` at or above `yes_above`.
R6. Accepting a composed slide may start the manual hold, as a key press does.
R7. A point with no probability for "Not mentioned at all" on a tick follows its coverage alone,
    and such a probability about a point that has no coverage on the tick does nothing.

Two promises are checked from more than one side. In talk mode no rule goes back to an earlier
slide or jumps more than `other_reach` slides ahead: the observer checks every jump, the reference
model only allows slides in reach, and one test watches whole sessions in which no key is pressed.
A composed slide the presenter dismissed stays
out of the tray for `dismiss_quiet_s`, and so does one that takes half or more of its blocks from
it: the observer checks every offer, and a boundary test hits the end of the quiet time exactly.
A slide that ran out in the tray after `offer_ttl_s` counts as dismissed at the moment the rules
find it too old, on a tick, a failed request, an accept or an expiry check, and the observer notes
it down at each of them.

The numbers. Probabilities are drawn from a short list that holds every threshold a test can set,
the nearest float below it and the nearest float above it. Times and timers are multiples of a
quarter of a second, so every sum and difference in these tests is exact and "exactly cooldown_s
after the change" really happens.

The suite is deterministic. Hypothesis derives its examples from the test itself (`derandomize`),
uses no example database, and has no deadline, so a slow machine cannot fail a test.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, Sequence

import pytest
from hypothesis import HealthCheck, example, given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from director.config import Settings, settings_from_dict, settings_to_dict
from director.rules import COMPOSED, NO_ANSWER, RULE_IDS, RULES, STALE, Rules, offer_title
from director.types import (
    Block,
    ChoiceRead,
    ComposedOffer,
    Decision,
    Deck,
    Headline,
    Layout,
    Slide,
    TalkingPoint,
    TickAnswers,
)
from tests.helpers import make_deck


def _profile(max_examples: int) -> hypothesis_settings:
    """The hypothesis settings every test here uses, with its own number of examples."""
    return hypothesis_settings(
        max_examples=max_examples,
        derandomize=True,  # the examples come from a hash of the test, so every run tries the same ones
        database=None,  # nothing is read from or written to an example database
        deadline=None,  # a slow machine must not fail a test
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large, HealthCheck.large_base_example],
        report_multiple_bugs=False,
    )


# --------------------------------------------------------------------------- decks

LONG_ID = "long-" + "x" * 195
"""A slide id of 200 characters."""


def _solo_deck() -> Deck:
    """One slide and nothing else: no next slide, no talking points, no blocks, no layouts."""
    return Deck(slides=(Slide("only", 0, "The Only Slide", "Everything", "the whole talk on one slide"),))


def _bare_deck() -> Deck:
    """Three slides with no talking points, and blocks with no layout to put them in."""
    slides = (
        Slide("one", 0, "First Things", "Part one", "the first topic of the talk"),
        Slide("two", 1, "Second Things", "Part one", "the second topic of the talk"),
        Slide("three", 2, "Third Things", "Part two", "the third topic of the talk"),
    )
    blocks = (
        Block("fact-a", "fact", "the first fact", "Fact A", "A holds."),
        Block("fact-b", "fact", "the second fact", "Fact B", "B holds."),
        Block("stat-c", "stat", "the third figure", "Figure C", "42"),
    )
    return Deck(slides=slides, blocks=blocks)


def _odd_deck() -> Deck:
    """Six slides with awkward ids (an umlaut, Chinese, a space, an emoji, 200 characters) and awkward layouts.

    One slide has only a nice-to-have point, one does not listen, one layout wants more blocks than
    it can hold, and one block has a kind that only the catch-all layout takes.
    """
    slides = (
        Slide(
            "überblick",
            0,
            "Überblick",
            "Anfang",
            "the plan for the hour",
            (
                TalkingPoint("überblick.ziel", "The goal of the hour is one decision."),
                TalkingPoint("überblick.zeit", "It takes twenty five minutes.", must=False),
            ),
        ),
        Slide(
            "价格",
            1,
            "价格 Is The Price",
            "Mitte",
            "what one call costs",
            (TalkingPoint("价格.nice", "A language model costs far more.", must=False),),
        ),
        Slide(
            "two words",
            2,
            "Two Words",
            "Mitte",
            "why an id may contain a space",
            (
                TalkingPoint("two words.a", "An id is only a name."),
                TalkingPoint("two words.b", "A name may contain a space."),
            ),
        ),
        Slide(LONG_ID, 3, "A Very Long Id", "Mitte", "what happens with a very long id"),
        Slide("fin 🎉", 4, "Fin 🎉", "Ende", "the closing line", listen=False),
        Slide(
            "çà et là",
            5,
            "Here And There",
            "Ende",
            "the things that fit nowhere else",
            (TalkingPoint("çà et là.x", "Some things fit nowhere."),),
        ),
    )
    blocks = (
        Block("stat-größe", "stat", "how much text fits", "Größe", "64k", "tokens per request", "Docs"),
        Block("stat-preis", "stat", "what a call costs", "Preis", "$0.04", "per million input tokens", "Docs", "vendor claim"),
        Block("fact-typen", "fact", "which answer types exist", "Typen", "Three answer types.", "", "Docs"),
        Block("fact-名前", "fact", "what the model is called", "名前", "It is called Jev.", "", "Docs"),
        Block("caveat-zählen", "caveat", "whether the model can count", "Zählen", "It does not count reliably."),
        Block("step-start", "step", "how to start", "Start", "Find one decision."),
        Block("quote-🎤", "quote", "what a user said about it", "Zitat", "It just answers."),
    )
    headlines = (Headline("h-única", "La Única", "the question asks for anything at all"),)
    layouts = (
        Layout("impossible", "never, because it wants more blocks than it can hold", ("stat",), 3, 2),
        Layout("pair", "the answer is two facts or warnings side by side", ("fact", "caveat"), 2, 2),
        Layout("one-figure", "the answer is one figure", ("stat",), 1, 1),
        Layout("wall", "the answer is a longer list of anything", (), 3, 6),
    )
    return Deck(slides=slides, blocks=blocks, headlines=headlines, layouts=layouts)


def _long_deck(count: int = 40) -> Deck:
    """Forty slides in one script. Every third one has a must-say point and every seventh does not listen."""
    slides = tuple(
        Slide(
            f"s{i:02d}",
            i,
            f"Slide {i}",
            f"Part {i // 10}",
            f"topic number {i}",
            (TalkingPoint(f"s{i:02d}.p", f"Point number {i} was made."),) if i % 3 == 0 else (),
            listen=i % 7 != 6,
        )
        for i in range(count)
    )
    kinds = ("stat", "fact", "caveat", "step")
    blocks = tuple(Block(f"b{i:02d}", kinds[i % 4], f"block topic {i}", f"Block {i}", f"Text {i}.") for i in range(12))
    headlines = (Headline("h0", "In Short", "a short answer"), Headline("h1", "In Numbers", "an answer in figures"))
    layouts = (Layout("figures", "two or three figures", ("stat",), 2, 3), Layout("list", "a list of anything", (), 2, 5))
    return Deck(slides=slides, blocks=blocks, headlines=headlines, layouts=layouts)


DECKS: dict[str, Deck] = {
    "helpers": make_deck(),
    "solo": _solo_deck(),
    "bare": _bare_deck(),
    "odd": _odd_deck(),
    "long": _long_deck(),
}
"""The decks the tests run on, by the short name a failing example prints."""

SMALL_DECKS = ("helpers", "helpers", "odd", "odd", "bare", "solo")
"""The decks for ordinary sessions. The helper deck and the odd deck come up twice as often."""

JUNK_SLIDES = ("ghost", COMPOSED, "überblick", "")
"""Ids no deck here uses: an unknown slide, the reserved id, "überblick" spelled with a combining accent, and nothing."""


# --------------------------------------------------------------------------- numbers

THRESHOLDS = (0.5, 0.25, 0.75, 0.375, 0.625, 0.125, 0.875, 0.7, 0.3, 0.85, 0.2, 1.0, 0.0)
"""Every value a probability threshold can take in these tests: the eighths, which are exact in
binary, and the defaults that are not eighths. The simplest value comes first, for shrinking."""


def _around(x: float) -> set[float]:
    """The value itself and the nearest float on either side, kept between 0 and 1."""
    out = {x}
    if x > 0.0:
        out.add(math.nextafter(x, 0.0))
    if x < 1.0:
        out.add(math.nextafter(x, 1.0))
    return out


PROBABILITIES = tuple(sorted(set().union(*(_around(x) for x in THRESHOLDS))))
"""Every probability an answer can carry in these tests: each threshold and its two neighbours."""

HALF = 0.5
"""A talking point is held back while "Not mentioned at all" has this probability or more. The
module docstring of `director/rules.py` gives the number, and it is not a setting."""

SECONDS = (0, 0.5, 1, 2, 4, 6.0, 10.0)
"""Values for the three timers. Whole numbers are ints on purpose: that is what a TOML file gives."""

GAPS = (0.0, 0.25, 0.5, 1.0, 2.0, 4.0, 6.0, 10.0)
"""Seconds between two steps of a session. All are multiples of a quarter, so time stays exact."""

STARTS = (0.0, 0.25, 100.0, 3600.0)
"""Clock readings a session can start at."""

LIFETIMES = (45.0, 4.0, 1.0, 0.0)
"""Values for `offer_ttl_s`."""

QUIET_TIMES = (60.0, 4.0, 1.0, 0.0)
"""Values for `dismiss_quiet_s`."""


def _yes(p: float | None, bar: float) -> bool:
    """True when the answer is there and at or above the bar. A missing answer is never a yes."""
    return p is not None and p >= bar


@st.composite
def overrides(draw: st.DrawFn) -> dict[str, dict[str, Any]]:
    """Valid settings with every value the rules read set at random, as `settings_from_dict` takes them."""
    threshold = st.sampled_from(THRESHOLDS)
    next_started = draw(threshold)
    yes_above = draw(st.sampled_from([x for x in THRESHOLDS if x > 0.0]))
    thresholds = {
        "yes_above": yes_above,
        "no_below": draw(st.sampled_from([x for x in THRESHOLDS if x < yes_above])),
        "still_on_topic": draw(threshold),
        "handoff": draw(threshold),
        "asked_next": draw(threshold),
        "next_started": next_started,
        "next_ticks": draw(st.integers(1, 3)),
        "finished_next_started": draw(st.sampled_from([x for x in THRESHOLDS if x <= next_started])),
        "other_started": draw(st.sampled_from([x for x in THRESHOLDS if x >= next_started])),
        "other_ticks": draw(st.integers(1, 4)),
        "other_lead": draw(threshold),
        "other_reach": draw(st.sampled_from((3, 1, 2, 5, 40))),
        "covered_at": draw(threshold),
        "no_slide_above": draw(threshold),
        "block_about": draw(threshold),
        "block_ticks": draw(st.integers(1, 3)),
        "blocks_min": draw(st.integers(1, 3)),
        "fits": draw(threshold),
    }
    seconds = st.sampled_from(SECONDS)
    timers = {"min_on_screen_s": draw(seconds), "cooldown_s": draw(seconds), "manual_hold_s": draw(seconds)}
    compose = {
        "max_blocks": draw(st.integers(1, 5)),
        "offer_ttl_s": draw(st.sampled_from(LIFETIMES)),
        "dismiss_quiet_s": draw(st.sampled_from(QUIET_TIMES)),
    }
    return {"thresholds": thresholds, "timers": timers, "compose": compose}


def any_settings() -> st.SearchStrategy[dict[str, dict[str, Any]]]:
    """The default settings one time in three, random valid settings otherwise."""
    return st.one_of(st.just({}), overrides(), overrides())


def _settings(given_overrides: Mapping[str, Mapping[str, Any]]) -> Settings:
    """Build `Settings` through the loader, so that its validation applies to every example."""
    return settings_from_dict({section: dict(values) for section, values in given_overrides.items()})


def _settings_in_words(cfg: Settings) -> str:
    """The settings that differ from the defaults, for the story a failing test tells."""
    mine, default = settings_to_dict(cfg), settings_to_dict(Settings())
    changed = [
        f"{section}.{name}={value!r}"
        for section, values in mine.items()
        for name, value in values.items()
        if value != default[section][name]
    ]
    return "default settings" if not changed else "default settings except " + ", ".join(changed)


def answers_about(deck: Deck, *, junk: bool = True) -> st.SearchStrategy[TickAnswers]:
    """Random answers for one tick: any subset of the questions answered, with values on and around every threshold.

    With `junk`, an answer may also be about a slide, point, block, layout or headline the deck does not have.
    """
    p = st.sampled_from(PROBABILITIES)
    maybe = st.none() | p

    def some(ids: Sequence[str], extra: Sequence[str]) -> st.SearchStrategy[dict[str, float]]:
        known = [*ids, *(extra if junk else ())]
        return st.dictionaries(st.sampled_from(known), p) if known else st.just({})

    def choice(ids: Sequence[str], extra: str) -> st.SearchStrategy[ChoiceRead | None]:
        known = [*ids, *((extra,) if junk else ())]
        return st.none() | st.builds(ChoiceRead, st.sampled_from(known), p, maybe) if known else st.none()

    return st.builds(
        TickAnswers,
        still_on_topic=maybe,
        handing_off=maybe,
        asks_next=maybe,
        only_previewing=maybe,
        started=some([slide.id for slide in deck.slides], JUNK_SLIDES),
        covered=some([point.id for slide in deck.slides for point in slide.points], ("ghost.point",)),
        not_mentioned=some([point.id for slide in deck.slides for point in slide.points], ("ghost.point",)),
        blocks=some([block.id for block in deck.blocks], ("ghost-block",)),
        layout=choice([layout.id for layout in deck.layouts], "ghost-layout"),
        headline=choice([headline.id for headline in deck.headlines], "ghost-headline"),
    )


# ----------------------------------------------------------------------- sessions


@dataclass(frozen=True)
class Step:
    """One thing that happens in a session: a tick, a failed request, or something the presenter did."""

    what: str
    """`tick`, `no_answer`, `stale`, `key`, `key_unknown`, `mode`, `mode_unknown`, `pause`, `accept`, `dismiss` or `expire`."""
    after: float = 1.0
    """Seconds since the previous step."""
    arg: Any = None
    """For `tick` the number of the answers to send, for `key` the number of the slide, for `mode` the mode,
    for `pause` True or False."""


@dataclass(frozen=True)
class Scenario:
    """A whole session: the deck, the settings, where and when it starts, and every step."""

    deck: str
    """A name in `DECKS`."""
    overrides: Mapping[str, Mapping[str, Any]]
    """The settings, as the nested dictionary `settings_from_dict` takes. Empty means the defaults."""
    start: int
    """The number of the slide on screen at the start."""
    mode: str
    t0: float
    """The clock reading at the start."""
    palette: tuple[TickAnswers, ...]
    """The few different answers this session sends. A tick names one by its number, so the same
    answers come back again and again, which is what counting "in a row" needs."""
    steps: tuple[Step, ...]


ALL_KINDS = (
    ("tick",) * 16
    + ("key",) * 3
    + ("mode",) * 3
    + ("pause",) * 3
    + ("accept",) * 2
    + ("no_answer", "stale", "dismiss", "expire", "key_unknown", "mode_unknown")
)
"""Every kind of step, repeated by how often it should come up."""

TALK_KINDS = ("tick",) * 16 + ("key",) * 3 + ("pause",) * 3 + (
    "no_answer",
    "stale",
    "key_unknown",
    "accept",
    "dismiss",
    "expire",
    "mode",
)
"""The steps of a session that stays in talk mode. The composed-slide buttons are there to do nothing."""


def _step(kind: str, palette_size: int, slides: int, modes: Sequence[str]) -> st.SearchStrategy[Step]:
    """One random step of the given kind."""
    gap = st.sampled_from(GAPS)
    if kind == "tick":
        return st.builds(Step, st.just(kind), gap, st.integers(0, palette_size - 1))
    if kind == "key":
        return st.builds(Step, st.just(kind), gap, st.integers(0, slides - 1))
    if kind == "mode":
        return st.builds(Step, st.just(kind), gap, st.sampled_from(tuple(modes)))
    if kind == "pause":
        # Mostly "resume", so that a session does not spend most of its time paused.
        return st.builds(Step, st.just(kind), gap, st.sampled_from((False, False, False, True)))
    return st.builds(Step, st.just(kind), gap)


@st.composite
def scenarios(
    draw: st.DrawFn,
    *,
    decks: Sequence[str] = SMALL_DECKS,
    kinds: Sequence[str] = ALL_KINDS,
    modes: Sequence[str] = ("talk", "qa"),
    max_steps: int = 40,
    junk: bool = True,
) -> Scenario:
    """A random session on one of the decks."""
    name = draw(st.sampled_from(tuple(decks)))
    deck = DECKS[name]
    size = draw(st.integers(1, 4))
    # One answer in ten is the empty one: nothing was asked, or nothing came back.
    palette = tuple(
        TickAnswers() if draw(st.integers(0, 9)) == 0 else draw(answers_about(deck, junk=junk)) for _ in range(size)
    )
    # The length is drawn first because a list drawn on its own is short far too often.
    length = draw(st.integers(0, max_steps))
    one_step = st.one_of([_step(kind, size, len(deck.slides), modes) for kind in kinds])
    return Scenario(
        deck=name,
        overrides=draw(any_settings()),
        start=draw(st.integers(0, len(deck.slides) - 1)),
        mode=draw(st.sampled_from(tuple(modes))),
        t0=draw(st.sampled_from(STARTS)),
        palette=palette,
        steps=tuple(draw(st.lists(one_step, min_size=length, max_size=length))),
    )


def _start_slide(deck: Deck, number: int) -> str:
    """The id of the slide a scenario starts on."""
    return deck.slides[number % len(deck.slides)].id


def _short(text: str) -> str:
    """The same text with the 200 character id shortened, so that a story stays readable."""
    return text.replace(LONG_ID, "long-x...")


def _brief(a: TickAnswers) -> str:
    """One tick's answers on one line, leaving out everything that was not asked."""
    singles = (
        ("still_on_topic", a.still_on_topic),
        ("handing_off", a.handing_off),
        ("asks_next", a.asks_next),
        ("only_previewing", a.only_previewing),
    )
    maps = (("started", a.started), ("covered", a.covered), ("not_mentioned", a.not_mentioned), ("blocks", a.blocks))
    reads = (("layout", a.layout), ("headline", a.headline))
    parts = [f"{name}={value!r}" for name, value in singles if value is not None]
    parts += [f"{name}={dict(value)!r}" for name, value in maps if value]
    parts += [f"{name}=({value.choice!r}, {value.probability!r}, fits {value.fits!r})" for name, value in reads if value]
    return _short("tick(" + ", ".join(parts) + ")")


def _decided(d: Decision) -> str:
    """A decision in a few words."""
    return f"{d.action} by {d.rule}" + (f' to "{_short(d.target)}"' if d.target is not None else "")


# ------------------------------------------------------------ what each rule does

ORDER = tuple(rule.id for rule in RULES)
"""The ids of the rules a tick can be decided by, in the order they are tried."""

MODES_OF = {rule.id: rule.modes for rule in (*RULES, NO_ANSWER, STALE)}
"""The modes each rule may fire in, as `RULES` lists them."""

ACTION_OF = {
    "paused": "stay",
    "manual_hold": "stay",
    "cooldown": "stay",
    "handoff": "advance",
    "min_on_screen": "stay",
    "asked_next": "advance",
    "still_on_topic": "stay",
    "next_started": "advance",
    "finished": "advance",
    "other_started": "jump",
    "compose": "offer_composed",
    "stay": "stay",
    "no_answer": "stay",
    "stale": "stay",
}
"""What each rule does when it decides, read off the end of its summary in `RULES`."""

SIMPLE_RULES = ("paused", "manual_hold", "cooldown", "handoff", "min_on_screen", "asked_next", "still_on_topic")
"""The first seven rules. Each depends only on the clock and on this one tick, so an observer who
counts nothing can still say exactly which of them has to decide."""


def test_the_action_table_says_what_the_rule_summaries_say() -> None:
    """The table of "which rule does what" in this file agrees with the wording of every summary in `RULES`."""
    assert set(ACTION_OF) == set(RULE_IDS) == set(MODES_OF)
    assert len(set(RULE_IDS)) == len(RULE_IDS)
    wording = {"stay": "stay", "advance": "advance", "jump": "jump", "offer_composed": "in the tray"}
    for rule in RULES:
        consequence = rule.summary.rsplit(": ", 1)[-1]
        assert wording[ACTION_OF[rule.id]] in consequence, f'The summary of "{rule.id}" ends with "{consequence}".'
        assert rule.modes and set(rule.modes) <= {"talk", "qa"}
    assert ORDER[-1] == "stay", "Staying is the default, so the rule that always matches has to come last."


# -------------------------------------------------------------------- the observer


class Session:
    """One `Rules` instance played step by step, with an observer that checks every promise after each step.

    The observer never looks inside `Rules`. It keeps its own notes of what happened (when the slide
    changed, when a key was pressed, which answers arrived in a row) and compares what `Rules` reports
    through its public methods and attributes with what the specification promises. A broken promise
    raises an `AssertionError` that tells the whole session up to that step.
    """

    def __init__(self, scenario: Scenario) -> None:
        self.deck = DECKS[scenario.deck]
        self.cfg = _settings(scenario.overrides)
        self.palette = scenario.palette
        self.now = scenario.t0
        self.start = _start_slide(self.deck, scenario.start)
        self.rules = Rules(self.deck, self.cfg, on_screen=self.start, now=self.now, mode=scenario.mode)  # type: ignore[arg-type]
        self.slide_ids = [slide.id for slide in self.deck.slides]
        self.point_ids = {point.id for slide in self.deck.slides for point in slide.points}
        # The observer's own notes.
        self.up_since = self.now
        """When the slide on screen was put there."""
        self.changed_at: float | None = None
        """When the slide last changed. None until it changes for the first time."""
        self.key_at: float | None = None
        """When a slide key was last pressed."""
        self.accepted_at: float | None = None
        """When a composed slide was last accepted."""
        self.dismissed: frozenset[str] = frozenset()
        """The blocks of the composed slide the presenter last dismissed or let run out in the tray."""
        self.dismissed_at: float | None = None
        """When that slide was dismissed or ran out."""
        self.last_deck_slide = self.start
        self.covered: set[str] = set()
        self.row: list[TickAnswers | None] = []
        """The answers of every tick so far. None marks a point where counting had to start again."""
        self.decisions: list[Decision] = []
        self.story = [
            f'Deck "{scenario.deck}", {scenario.mode} mode, "{_short(self.start)}" on screen at t={self.now:g}, '
            f"{_settings_in_words(self.cfg)}."
        ]
        self.check_state()

    # ------------------------------------------------------------------ plumbing

    def play(self, steps: Sequence[Step]) -> Session:
        """Play every step and check the state after each one."""
        for step in steps:
            self.now += step.after
            getattr(self, "do_" + step.what)(step.arg)
            self.check_state()
        return self

    def note(self, what: str) -> None:
        """Add one line to the story of this session."""
        self.story.append(f"  t={self.now:g}  {what}")

    def expect(self, holds: bool, broken_promise: str) -> None:
        """Fail with the broken promise and the story so far when `holds` is false."""
        if not holds:
            raise AssertionError(broken_promise + "\n\nThe session up to here:\n" + "\n".join(self.story))

    def in_a_row(self, good: Callable[[TickAnswers], bool]) -> int:
        """How many of the latest ticks satisfy `good`, with nothing in between that starts counting again.

        This is the most generous count any reading of the specification allows. A key press that
        leaves the slide where it is does not break the row here, although `Rules` starts again on it.
        """
        count = 0
        for answers in reversed(self.row):
            if answers is None or not good(answers):
                break
            count += 1
        return count

    def started_in_a_row(self, slide_id: str, bar: float) -> int:
        """Ticks in a row on which the slide was at or above `bar` and the presenter was not still on topic."""
        still = self.cfg.thresholds.still_on_topic
        return self.in_a_row(lambda x: _yes(x.started.get(slide_id), bar) and not _yes(x.still_on_topic, still))

    def about_in_a_row(self, block_id: str) -> int:
        """Ticks in a row on which the block was at or above `block_about`."""
        bar = self.cfg.thresholds.block_about
        return self.in_a_row(lambda x: _yes(x.blocks.get(block_id), bar))

    def slide_changed(self) -> None:
        """Note down that the slide on screen changed just now."""
        self.up_since = self.now
        self.changed_at = self.now
        self.row.append(None)
        if self.rules.on_screen != COMPOSED:
            self.last_deck_slide = self.rules.on_screen

    def every_count_is_zero(self) -> bool:
        """True when no slide and no block has a count."""
        rules = self.rules
        return (
            not any(rules.streaks().values())
            and all(rules.streak(slide_id) == 0 for slide_id in self.slide_ids)
            and all(rules.block_streak(block.id) == 0 for block in self.deck.blocks)
        )

    def kept_offer(self, waiting: ComposedOffer | None) -> ComposedOffer | None:
        """The composed slide still in the tray after its age was checked: it leaves once it is older than `offer_ttl_s`."""
        if waiting is not None and self.now - waiting.made_at > self.cfg.compose.offer_ttl_s:
            return None
        return waiting

    def note_ran_out(self, waiting: ComposedOffer | None) -> None:
        """Note down that the rules are about to find `waiting` too old: from now it counts as dismissed.

        Called before every step in which the rules check the age of the waiting slide.
        """
        if waiting is not None and self.kept_offer(waiting) is None:
            self.dismissed, self.dismissed_at = frozenset(waiting.blocks), self.now

    def quiet(self) -> frozenset[str]:
        """The blocks of a dismissed slide whose quiet time is still running. At exactly `dismiss_quiet_s` it still runs."""
        if self.dismissed_at is not None and self.now - self.dismissed_at <= self.cfg.compose.dismiss_quiet_s:
            return self.dismissed
        return frozenset()

    # --------------------------------------------------------------------- ticks

    def do_tick(self, number: int) -> None:
        """Send one set of answers and check the decision against everything the specification says about a tick."""
        a = self.palette[number % len(self.palette)]
        rules, deck, now, expect = self.rules, self.deck, self.now, self.expect
        t, timers = self.cfg.thresholds, self.cfg.timers
        before, mode, paused, waiting = rules.on_screen, rules.mode, rules.paused, rules.offer
        self.note_ran_out(waiting)
        covered_before = set(rules.covered)
        nxt = deck.next_of(before) if mode == "talk" and before != COMPOSED else None
        p_next = a.started.get(nxt.id) if nxt is not None else None
        still = _yes(a.still_on_topic, t.still_on_topic)
        previewing = _yes(a.only_previewing, t.yes_above)
        handed_off = nxt is not None and _yes(a.handing_off, t.handoff) and _yes(p_next, t.handoff)
        asked = nxt is not None and p_next is not None and not previewing and _yes(a.asks_next, t.asked_next)

        d = rules.tick(a, now)
        self.note(f"{_brief(a)} gave {_decided(d)}")
        self.decisions.append(d)
        self.row.append(a)
        moved = rules.on_screen != before

        # The shape of a decision.
        expect(d.rule in ORDER, f'A tick was decided by "{d.rule}", which is not one of the rules in RULES.')
        expect(mode in MODES_OF[d.rule], f'The rule "{d.rule}" fired in {mode} mode, where it is not listed.')
        expect(d.action == ACTION_OF[d.rule], f'The rule "{d.rule}" must {ACTION_OF[d.rule]}, but the action is {d.action}.')
        expect(
            (d.target is not None) == (d.action in ("advance", "jump")),
            "A decision must name a target exactly when it advances or jumps.",
        )
        expect(
            (d.offer is not None) == (d.action == "offer_composed"),
            "A decision must carry a composed slide exactly when it offers one.",
        )
        self.check_words(d)

        # Evidence is updated on every tick, whatever is decided afterwards.
        newly = {
            point
            for point, coverage in a.covered.items()
            if point in self.point_ids and coverage >= t.covered_at and a.not_mentioned.get(point, 0.0) < HALF
        }
        expect(
            rules.covered == covered_before | newly,
            "After a tick the covered points must be the ones covered before plus every point of the deck whose "
            "coverage reached covered_at while \"not mentioned\" stayed below one half. "
            f"Expected {sorted(covered_before | newly)}, got {sorted(rules.covered)}.",
        )

        # The first seven rules need no counting, so the observer knows which of them has to decide.
        if paused:
            first = "paused"
        elif self.key_at is not None and now - self.key_at < timers.manual_hold_s:
            first = "manual_hold"
        elif self.changed_at is not None and now - self.changed_at < timers.cooldown_s:
            first = "cooldown"
        elif handed_off:
            first = "handoff"
        elif now - self.up_since < timers.min_on_screen_s:
            first = "min_on_screen"
        elif asked:
            first = "asked_next"
        elif still:
            first = "still_on_topic"
        else:
            first = None
        accepted = self.accepted_at is not None and now - self.accepted_at < timers.manual_hold_s
        if not (d.rule == "manual_hold" and accepted and not paused):  # reading R6
            if first is not None:
                expect(d.rule == first, f'The first rule that matches is "{first}", but "{d.rule}" decided.')
            else:
                expect(d.rule not in SIMPLE_RULES, f'The rule "{d.rule}" decided although its condition is not met.')

        # A change of slide.
        if d.action in ("advance", "jump"):
            target = d.target
            assert target is not None
            expect(deck.has_slide(target), f'The target "{target}" is not a slide of the deck.')
            expect(target != before, "A rule moved to the slide that was already on screen.")
            expect(rules.on_screen == target, "The decision names one slide but another one is on screen.")
            expect(target in a.started, "A rule moved to a slide that Jev was not asked about on this tick.")
            expect(not paused, "The slide changed while the director was paused.")
            expect(
                self.key_at is None or now - self.key_at >= timers.manual_hold_s,
                "The slide changed less than manual_hold_s after a slide key was pressed.",
            )
            expect(
                self.changed_at is None or now - self.changed_at >= timers.cooldown_s,
                "The slide changed less than cooldown_s after the last change.",
            )
            expect(
                d.rule == "handoff" or now - self.up_since >= timers.min_on_screen_s,
                f'The rule "{d.rule}" changed a slide that had been up for less than min_on_screen_s.',
            )
            bar = {
                "handoff": t.handoff,
                "asked_next": 0.0,
                "next_started": t.next_started,
                "finished": t.finished_next_started,
                "other_started": t.other_started,
            }[d.rule]
            expect(a.started[target] >= bar, f'The rule "{d.rule}" moved to a slide whose started is below its bar of {bar}.')
            expect(self.every_count_is_zero(), "Every slide change must set the counts back to zero.")
            expect(rules.offer is None, "Every slide change must remove the composed slide waiting in the tray.")
        else:
            expect(not moved, f"The slide on screen changed although the decision was {d.action}.")
        if d.action == "advance":
            expect(mode == "talk", "A slide advanced outside talk mode.")
            expect(nxt is not None and d.target == nxt.id, "An advance must go to the next slide in the script.")
        if d.action == "jump":
            expect(nxt is None or d.target != nxt.id, "A jump went to the next slide in the script. That is an advance.")
            if mode == "talk":
                ahead = self.slide_ids.index(d.target) - self.slide_ids.index(before)
                expect(ahead > 0, "In talk mode a rule moved back to an earlier slide. Going back is the presenter's key.")
                expect(
                    ahead <= t.other_reach,
                    f"In talk mode a rule jumped {ahead} slides ahead. other_reach allows {t.other_reach}.",
                )

        # Still on topic: every slide's count goes back to zero, and only a hand-off or a request to move on
        # may change the slide.
        if still:
            expect(
                all(rules.streak(slide_id) == 0 for slide_id in self.slide_ids) and not any(rules.streaks().values()),
                "still_on_topic was at or above its threshold, so every slide's count must be zero after the tick.",
            )
            if not handed_off and not asked:
                expect(d.action == "stay", "still_on_topic was at or above its threshold and there was no hand-off.")
        if not a.started:
            expect(d.action in ("stay", "offer_composed"), "The slide changed on a tick that asked about no slide.")

        # The counts, as far as any reading of the specification fixes them.
        if not moved:
            for slide in deck.slides:
                count = rules.streak(slide.id)
                bar = t.next_started if nxt is not None and slide.id == nxt.id else t.other_started
                if slide.id == before or still or not _yes(a.started.get(slide.id), bar):
                    expect(count == 0, f'The count of "{_short(slide.id)}" must be zero after this tick, but it is {count}.')
                else:
                    most = self.started_in_a_row(slide.id, bar)
                    expect(1 <= count <= most, f'The count of "{_short(slide.id)}" is {count}. It must be between 1 and {most}.')
            for block in deck.blocks:
                count = rules.block_streak(block.id)
                if mode != "qa" or not _yes(a.blocks.get(block.id), t.block_about):
                    expect(count == 0, f'The count of block "{block.id}" must be zero after this tick, but it is {count}.')
                else:
                    most = self.about_in_a_row(block.id)
                    expect(1 <= count <= most, f'The count of block "{block.id}" is {count}. It must be between 1 and {most}.')

        # The tray slot for a composed slide.
        if d.action in ("advance", "jump"):
            pass  # checked above: the slot is empty
        elif d.action == "offer_composed":
            expect(rules.offer == d.offer, "The composed slide that was offered is not the one waiting in the tray.")
        else:
            expect(rules.offer == self.kept_offer(waiting), "A tick that offers nothing must leave the tray slot as it was.")

        # What each of the counting rules needs.
        if d.rule in ("next_started", "finished", "other_started"):
            expect(not previewing, f'The rule "{d.rule}" fired although the presenter was only previewing.')
        if d.rule == "next_started":
            assert nxt is not None
            most = self.started_in_a_row(nxt.id, t.next_started)
            expect(most >= t.next_ticks, f"next_started fired after at most {most} ticks in a row. It needs {t.next_ticks}.")
        if d.rule == "finished":
            must = [point.id for point in deck.slide(before).points if point.must]
            expect(bool(must), "finished fired on a slide that has no must-say point.")
            expect(all(point in rules.covered for point in must), "finished fired before every must-say point was covered.")
        if d.rule == "other_started":
            target = d.target
            assert target is not None
            most = self.started_in_a_row(target, t.other_started)
            expect(most >= t.other_ticks, f"other_started fired after at most {most} ticks in a row. It needs {t.other_ticks}.")
            rivals = {s: p for s, p in a.started.items() if deck.has_slide(s) and s not in (target, before)}
            behind = [s for s, p in rivals.items() if not a.started[target] - p >= t.other_lead]
            expect(not behind, f"other_started jumped to a slide that is not other_lead ahead of {behind}.")
        if d.rule == "compose":
            assert d.offer is not None
            self.check_compose(d.offer, a, before)

        expect(
            rules.dismissed() == self.quiet(),
            "After a tick, dismissed() must be the blocks of the dismissed slide while its quiet time runs, and empty after it.",
        )
        self.check_tray(a)
        if moved:
            self.slide_changed()

    def check_words(self, d: Decision) -> None:
        """A decision's reason is shown to the audience and its evidence is sent to the page as JSON."""
        reason = d.reason
        self.expect(
            isinstance(reason, str) and reason == reason.strip() and reason.endswith((".", "!", "?")),
            f"A reason must be a full sentence. Got {reason!r}.",
        )
        self.expect(not any(mark in reason for mark in ("\n", "—", "–")), f"A reason must be one plain line. Got {reason!r}.")
        self.expect(
            all(isinstance(name, str) and isinstance(value, (int, float)) and math.isfinite(value) for name, value in d.evidence.items()),
            f"Evidence must be finite numbers by name. Got {dict(d.evidence)!r}.",
        )

    def check_offer(self, offer: ComposedOffer) -> None:
        """A composed slide, waiting or on screen, is built from the deck and fits its layout and both caps."""
        deck, expect = self.deck, self.expect
        known = {block.id: block for block in deck.blocks}
        expect(len(offer.blocks) >= 1, "A composed slide has no blocks.")
        expect(len(set(offer.blocks)) == len(offer.blocks), f"A composed slide repeats a block: {offer.blocks}.")
        expect(all(block_id in known for block_id in offer.blocks), f"A composed slide uses a block the deck does not have: {offer.blocks}.")
        layouts = [layout for layout in deck.layouts if layout.id == offer.layout]
        expect(len(layouts) == 1, f'A composed slide uses the layout "{offer.layout}", which the deck does not have.')
        layout = layouts[0]
        expect(
            layout.min_blocks <= len(offer.blocks) <= layout.max_blocks,
            f'The layout "{layout.id}" takes {layout.min_blocks} to {layout.max_blocks} blocks, not {len(offer.blocks)}.',
        )
        expect(
            len(offer.blocks) <= self.cfg.compose.max_blocks,
            f"A composed slide carries {len(offer.blocks)} blocks, more than max_blocks.",
        )
        expect(
            not layout.kinds or all(known[block_id].kind in layout.kinds for block_id in offer.blocks),
            f'The layout "{layout.id}" got a block of a kind it does not accept.',
        )
        texts = {headline.id: headline.text for headline in deck.headlines}
        expect(offer.headline == "" or offer.headline in texts, f'The headline "{offer.headline}" is not in the deck.')
        title = texts[offer.headline] if offer.headline else known[offer.blocks[0]].label
        expect(offer_title(deck, offer) == title, "The title of a composed slide is its headline, or else the label of its first block.")

    def check_compose(self, offer: ComposedOffer, a: TickAnswers, before: str) -> None:
        """The compose rule fired: the blocks were ready, no slide fits, and Jev's choices were read only when allowed."""
        rules, deck, expect = self.rules, self.deck, self.expect
        t, cap = self.cfg.thresholds, self.cfg.compose.max_blocks
        expect(offer.made_at == self.now, "A composed slide must be stamped with the time of the tick that offered it.")
        self.check_offer(offer)
        short = [block_id for block_id in offer.blocks if self.about_in_a_row(block_id) < t.block_ticks]
        expect(not short, f"These blocks were not at or above block_about on block_ticks ticks in a row: {short}.")
        ready = sum(1 for block in deck.blocks if self.about_in_a_row(block.id) >= t.block_ticks)
        expect(ready >= t.blocks_min, f"A composed slide was offered with {ready} blocks ready. It needs {t.blocks_min}.")
        above = [s for s, p in a.started.items() if deck.has_slide(s) and s != before and p > t.no_slide_above]
        expect(not above, f"A composed slide was offered although these slides are above no_slide_above: {above}.")
        again = [block_id for block_id in offer.blocks if block_id in self.quiet()]
        expect(
            2 * len(again) < len(offer.blocks),
            f"A composed slide was offered that takes {len(again)} of its {len(offer.blocks)} blocks from the slide "
            "the presenter dismissed, before dismiss_quiet_s was over.",
        )

        def readable(read: ChoiceRead | None) -> bool:
            return read is not None and _yes(read.fits, t.fits) and read.probability >= t.fits

        picked = a.headline.choice if a.headline is not None and readable(a.headline) else ""
        picked = picked if any(headline.id == picked for headline in deck.headlines) else ""
        expect(
            offer.headline == picked,
            f'The headline must be "{picked}": a Choice is read only when it and its companion are at or above fits.',
        )
        if a.layout is not None and readable(a.layout):
            # Jev's layout is used when it can carry the blocks that are ready on this tick.
            fitting = [
                block
                for block in deck.blocks
                if block.id in a.blocks and rules.block_streak(block.id) >= t.block_ticks
            ]
            for layout in deck.layouts:
                if layout.id != a.layout.choice:
                    continue
                takes = sum(1 for block in fitting if not layout.kinds or block.kind in layout.kinds)
                if max(layout.min_blocks, t.blocks_min) <= min(layout.max_blocks, cap, takes):
                    expect(offer.layout == layout.id, f'Jev chose the layout "{layout.id}", it fits, and it was not used.')

    def check_tray(self, a: TickAnswers | None) -> None:
        """The tray lists the slide on screen, the next one, the leading others, and a waiting composed slide last."""
        rules, deck, expect = self.rules, self.deck, self.expect
        items = rules.tray(a)
        started = dict(a.started) if a is not None else {}
        slides = [item.slide for item in items]
        expect(bool(items) and items[0].slot == "current" and items[0].slide == rules.on_screen, "The tray must start with the slide on screen.")
        expect(items[0].score == (a.still_on_topic if a is not None else None), "The slide on screen is scored by still_on_topic.")
        expect([item.slot for item in items].count("current") == 1, "The tray lists the slide on screen more than once.")
        expect(len(set(slides)) == len(slides), f"The tray lists a slide twice: {slides}.")
        nxt = rules.next_slide()
        nexts = [item for item in items if item.slot == "next"]
        if nxt is None:
            expect(not nexts, "The tray shows a next slide where there is none.")
        else:
            expect(
                len(items) > 1 and items[1].slot == "next" and items[1].slide == nxt.id and items[1].score == started.get(nxt.id),
                "The second tray item must be the next slide in the script, scored by its started.",
            )
        others = [item for item in items if item.slot == "other"]
        room = 2 - len(nexts)
        expect(len(others) <= room, f"The tray shows {len(others)} other slides. There is room for {room}.")
        for item in others:
            expect(
                deck.has_slide(item.slide) and item.slide in started and item.score == started[item.slide],
                f'The tray shows "{item.slide}", which is not a slide Jev was asked about, or its score is wrong.',
            )
            expect(item.title == deck.slide(item.slide).title, "A tray item must carry the title of its slide.")
        scores = [item.score for item in others]
        expect(scores == sorted(scores, reverse=True), "The other slides in the tray must be in order, best first.")
        left_out = [p for slide_id, p in started.items() if deck.has_slide(slide_id) and slide_id not in slides]
        if left_out:
            expect(len(others) == room and min(scores) >= max(left_out), "The tray left out a slide that leads one it shows.")
        composed = [item for item in items if item.slot == "composed"]
        expect(len(composed) == (0 if rules.offer is None else 1), "The tray shows a composed slide exactly when one is waiting.")
        if rules.offer is not None:
            expect(
                items[-1].slot == "composed" and items[-1].slide == COMPOSED and items[-1].title == offer_title(deck, rules.offer),
                "A waiting composed slide comes last in the tray, under its own title.",
            )

    # ---------------------------------------------------------- everything else

    def do_no_answer(self, _: Any = None) -> None:
        """The request to Jev failed: nothing changes and every count goes back to zero."""
        rules, expect = self.rules, self.expect
        before, covered, waiting = rules.on_screen, set(rules.covered), rules.offer
        self.note_ran_out(waiting)
        d = rules.no_answer(self.now)
        self.note(f"no answer gave {_decided(d)}")
        self.decisions.append(d)
        self.row.append(None)
        expect((d.action, d.rule, d.target, d.offer) == ("stay", NO_ANSWER.id, None, None), "A failed request must stay, by the no_answer rule.")
        self.check_words(d)
        expect(rules.on_screen == before and rules.covered == covered, "A failed request changed the slide or the covered points.")
        expect(self.every_count_is_zero(), "A failed request must set every count back to zero.")
        expect(rules.offer == self.kept_offer(waiting), "A failed request must leave the tray slot as it was.")
        expect(rules.dismissed() == self.quiet(), "A failed request must end a quiet time that is over, and no other.")

    def do_stale(self, _: Any = None) -> None:
        """Answers for a situation that is gone are dropped: nothing is counted and nothing changes."""
        rules = self.rules
        seen = (rules.view(self.now), set(rules.covered), rules.offer, rules.showing, rules.hold_left(self.now))
        d = rules.stale()
        self.note(f"a stale answer gave {_decided(d)}")
        self.decisions.append(d)
        self.expect((d.action, d.rule, d.target, d.offer) == ("stay", STALE.id, None, None), "A stale answer must stay, by the stale rule.")
        self.check_words(d)
        now_seen = (rules.view(self.now), set(rules.covered), rules.offer, rules.showing, rules.hold_left(self.now))
        self.expect(now_seen == seen, "A stale answer changed something.")

    def do_key(self, number: int) -> None:
        """The presenter moved to a slide with a key: it shows, and automatic changes are held."""
        rules, expect = self.rules, self.expect
        slide_id = self.slide_ids[number % len(self.slide_ids)]
        before, covered = rules.on_screen, set(rules.covered)
        mode, paused = rules.mode, rules.paused
        changed = rules.key(slide_id, self.now)
        self.note(f'key to "{_short(slide_id)}" returned {changed}')
        expect(changed is (slide_id != before), "key must return True exactly when the slide changed.")
        expect(rules.on_screen == slide_id, "After a key press the slide the presenter chose must be on screen.")
        expect(rules.hold_left(self.now) == self.cfg.timers.manual_hold_s, "A key press must hold automatic changes for manual_hold_s.")
        expect((rules.mode, rules.paused, rules.covered) == (mode, paused, covered), "A key press changed the mode, the pause or the covered points.")
        self.key_at = self.now
        if changed:
            expect(self.every_count_is_zero(), "Every slide change must set the counts back to zero.")
            expect(rules.offer is None, "Every slide change must remove the composed slide waiting in the tray.")
            self.slide_changed()

    def do_key_unknown(self, _: Any = None) -> None:
        """A key press for a slide the deck does not have is refused and changes nothing."""
        rules = self.rules
        for slide_id in ("ghost", COMPOSED):
            seen = (rules.view(self.now), rules.offer, rules.showing)
            with pytest.raises(KeyError):
                rules.key(slide_id, self.now)
            self.expect((rules.view(self.now), rules.offer, rules.showing) == seen, "A refused key press changed something.")
        self.note("two key presses for unknown slides were refused")

    def do_mode(self, mode: str) -> None:
        """Switch between talk and Q&A mode. Leaving Q&A on a composed slide goes back to the last deck slide."""
        rules, expect = self.rules, self.expect
        before, old_mode, seen = rules.on_screen, rules.mode, rules.view(self.now)
        back_to = rules.set_mode(mode, self.now)  # type: ignore[arg-type]
        self.note(f"mode {mode} returned {back_to!r}")
        expect(rules.mode == mode, "After set_mode the mode must be the one asked for.")
        if mode == old_mode:
            expect(back_to is None and rules.view(self.now) == seen, "Setting the mode it already has must change nothing.")
            return
        self.row.append(None)
        expect(rules.offer is None, "A composed slide may wait in the tray only in Q&A mode, and a mode switch empties the tray.")
        if mode == "talk" and before == COMPOSED:
            expect(back_to == self.last_deck_slide, "Leaving Q&A mode on a composed slide must return the last deck slide shown.")
            expect(rules.on_screen == back_to, "Leaving Q&A mode on a composed slide must put the last deck slide on screen.")
            expect(self.every_count_is_zero(), "Every slide change must set the counts back to zero.")
            self.slide_changed()
        else:
            expect(back_to is None and rules.on_screen == before, "A mode switch on a deck slide must leave it on screen.")

    def do_mode_unknown(self, _: Any = None) -> None:
        """A mode that does not exist is refused and changes nothing."""
        rules = self.rules
        seen = (rules.view(self.now), rules.offer, rules.showing)
        with pytest.raises(ValueError):
            rules.set_mode("rehearsal", self.now)  # type: ignore[arg-type]
        self.expect((rules.view(self.now), rules.offer, rules.showing) == seen, "A refused mode switch changed something.")
        self.note("a switch to an unknown mode was refused")

    def do_pause(self, paused: bool) -> None:
        """Pause or resume. Counts start again from zero after a pause."""
        rules, expect = self.rules, self.expect
        was, before, waiting = rules.paused, rules.on_screen, rules.offer
        rules.set_paused(paused)
        self.note("pause" if paused else "resume")
        expect(rules.paused is paused, "After set_paused the director must be paused exactly when asked.")
        expect(rules.on_screen == before and rules.offer == waiting, "Pausing or resuming changed the slide or the tray.")
        if paused != was:
            self.row.append(None)
        if was and not paused:
            expect(self.every_count_is_zero(), "Counts must start again from zero after a pause.")

    def do_accept(self, _: Any = None) -> None:
        """The presenter accepts the composed slide in the tray, if one is waiting and not too old."""
        rules, expect = self.rules, self.expect
        self.note_ran_out(rules.offer)
        before, waiting = rules.on_screen, self.kept_offer(self.rules.offer)
        got = rules.accept_offer(self.now)
        self.note(f"accept returned {'a composed slide' if got is not None else None}")
        expect(rules.offer is None, "After accept_offer the tray slot must be empty: the slide was shown or it was too old.")
        if waiting is None:
            expect(got is None and rules.on_screen == before, "accept_offer with nothing waiting must change nothing.")
            expect(
                rules.dismissed() in (frozenset(), self.dismissed),
                "accept_offer on a slide that ran out must remember that slide and no other.",
            )
            return
        expect(got == waiting, "accept_offer must return the composed slide that was waiting.")
        expect(rules.on_screen == COMPOSED and rules.showing == waiting, "An accepted composed slide must be on screen.")
        expect(self.every_count_is_zero(), "Every slide change must set the counts back to zero.")
        self.accepted_at = self.now
        self.slide_changed()

    def do_dismiss(self, _: Any = None) -> None:
        """The presenter dismisses the composed slide in the tray. Its quiet time starts now."""
        rules = self.rules
        before, waiting, quiet_before = rules.on_screen, rules.offer, rules.dismissed()
        had = rules.dismiss_offer(self.now)
        self.note(f"dismiss returned {had}")
        self.expect(had is (waiting is not None), "dismiss_offer must return True exactly when a composed slide was waiting.")
        self.expect(rules.offer is None and rules.on_screen == before, "After dismiss_offer the tray slot is empty and the slide is the same.")
        if waiting is None:
            self.expect(rules.dismissed() == quiet_before, "Dismissing nothing must leave an earlier dismissal as it was.")
            return
        self.dismissed, self.dismissed_at = frozenset(waiting.blocks), self.now
        self.expect(rules.dismissed() == self.dismissed, "dismissed() must be the blocks of the slide that was just dismissed.")

    def do_expire(self, _: Any = None) -> None:
        """A composed slide that is older than `offer_ttl_s` leaves the tray. At exactly that age it stays."""
        rules = self.rules
        waiting, quiet_before = rules.offer, rules.dismissed()
        kept = self.kept_offer(waiting)
        self.note_ran_out(waiting)
        dropped = rules.expire_offer(self.now)
        self.note(f"expire returned {dropped}")
        self.expect(dropped is (waiting is not None and kept is None), "expire_offer must return True exactly when it dropped a slide.")
        self.expect(rules.offer == kept, "expire_offer must drop a waiting slide only when it is older than offer_ttl_s.")
        if dropped:
            assert waiting is not None
            self.expect(
                rules.dismissed() == frozenset(waiting.blocks) and rules.quiet_since() == self.now,
                "A slide that ran out must count as dismissed from the moment it was dropped.",
            )
        else:
            self.expect(rules.dismissed() == quiet_before, "An expiry check that drops nothing must leave an earlier dismissal as it was.")

    def check_state(self) -> None:
        """What must hold at every moment of a session, whatever happened last."""
        rules, deck, expect = self.rules, self.deck, self.expect
        on_screen = rules.on_screen
        expect(on_screen == COMPOSED or deck.has_slide(on_screen), f'"{on_screen}" is on screen. It is neither a deck slide nor COMPOSED.')
        expect(rules.mode in ("talk", "qa"), f"The mode is {rules.mode!r}.")
        expect(on_screen != COMPOSED or rules.mode == "qa", "A composed slide is on screen outside Q&A mode.")
        expect((rules.showing is not None) == (on_screen == COMPOSED), "`showing` must be set exactly while a composed slide is on screen.")
        expect(rules.offer is None or rules.mode == "qa", "A composed slide is waiting in the tray outside Q&A mode.")
        expect(
            rules.dismissed() in (frozenset(), self.dismissed),
            "dismissed() must be empty or the blocks of the slide the presenter last dismissed or let run out.",
        )
        for offer in (rules.offer, rules.showing):
            if offer is not None:
                self.check_offer(offer)
        expect(rules.return_to == self.last_deck_slide, "`return_to` must be the last deck slide that was shown.")
        expect(self.covered <= rules.covered <= self.point_ids, "Covered points only grow, and all of them are points of the deck.")
        self.covered = set(rules.covered)

        counts = rules.streaks()
        expect(
            all(deck.has_slide(slide_id) and isinstance(count, int) and count >= 0 for slide_id, count in counts.items()),
            f"The counts must be whole numbers for slides of the deck. Got {counts!r}.",
        )
        expect(all(rules.streak(slide_id) == counts.get(slide_id, 0) for slide_id in self.slide_ids), "streak() and streaks() disagree.")
        expect(rules.streak(on_screen) == 0, "The slide on screen has no count.")
        if rules.mode == "talk":
            expect(all(rules.block_streak(block.id) == 0 for block in deck.blocks), "Blocks are counted in Q&A mode only.")

        on_deck = on_screen != COMPOSED
        nxt = deck.next_of(on_screen) if on_deck and rules.mode == "talk" else None
        expect(rules.next_slide() == nxt, "next_slide() must be the next slide in the script, and None in Q&A mode or on a composed slide.")
        must = [point.id for point in deck.slide(on_screen).points if point.must] if on_deck else []
        finished = bool(must) and all(point in rules.covered for point in must)
        expect(rules.finished(on_screen) is finished, "finished() must be True exactly when the slide has must-say points and all are covered.")

        hold = rules.hold_left(self.now)
        from_key = 0.0 if self.key_at is None else max(0.0, self.key_at + self.cfg.timers.manual_hold_s - self.now)
        expect(from_key <= hold <= self.cfg.timers.manual_hold_s, f"hold_left() is {hold}. It must be between {from_key} and manual_hold_s.")

        view = rules.view(self.now)
        json.dumps(view, allow_nan=False)  # the stage page gets this as JSON
        expected = {
            "on_screen": on_screen,
            "mode": rules.mode,
            "paused": rules.paused,
            "hold_s": round(hold, 3),
            "on_screen_s": round(self.now - self.up_since, 3),
            "streaks": counts,
            "covered": sorted(rules.covered),
            "finished": finished,
            "offer": rules.offer is not None,
        }
        wrong = {name: view.get(name) for name, value in expected.items() if view.get(name) != value}
        expect(not wrong, f"view() reports {wrong!r}. The observer expected {({name: expected[name] for name in wrong})!r}.")
        self.check_tray(None)


# --------------------------------------------------------- two scripted sessions


def _walk(deck: str, start: int, mode: str, palette: Sequence[TickAnswers], steps: Sequence[Step]) -> Scenario:
    """A hand-written session with the default settings, starting at t=0."""
    return Scenario(deck=deck, overrides={}, start=start, mode=mode, t0=0.0, palette=tuple(palette), steps=tuple(steps))


TALK_WALK = _walk(
    "helpers",
    0,
    "talk",
    (
        TickAnswers(handing_off=0.9, started={"price": 0.9}),
        TickAnswers(still_on_topic=0.9),
        TickAnswers(started={"types": 0.7}),
        TickAnswers(started={"limits": 0.5}, covered={"types.three": 0.375}),
        TickAnswers(started={"price": 0.85, "end": 0.5}),
        TickAnswers(),
        TickAnswers(started={"limits": 0.9, "types": 0.5}),
        TickAnswers(asks_next=0.9, still_on_topic=0.9, started={"end": 0.05}),
    ),
    (
        Step("tick", 1.0, 0),  # t=1   intro: an explicit hand-off needs no waiting at the start
        Step("tick", 1.0, 0),  # t=2   price: one second after the change
        Step("tick", 3.0, 1),  # t=5   the cooldown is over, but the slide has been up for only four seconds
        Step("tick", 2.0, 1),  # t=7   six seconds up, and still on topic
        Step("tick", 1.0, 2),  # t=8   the next slide for the first time
        Step("tick", 1.0, 2),  # t=9   and for the second time in a row: advance to types
        Step("tick", 6.0, 3),  # t=15  the one must-say point is covered and the next slide is at 0.5: advance to limits
        Step("tick", 6.0, 4),  # t=21  an earlier slide, first tick
        Step("tick", 1.0, 4),  # t=22  second tick
        Step("tick", 1.0, 4),  # t=23  third tick, 0.35 ahead of the next slide: in talk mode no rule goes back
        Step("key", 1.0, 1),  # t=24  the presenter goes back to price with a key
        Step("tick", 1.0, 5),  # t=25  held
        Step("tick", 9.0, 6),  # t=34  the hold is over: a slide after the next one, first tick
        Step("tick", 1.0, 6),  # t=35  second tick
        Step("tick", 1.0, 6),  # t=36  third tick, 0.4 ahead of the next slide: jump over types to limits
        Step("tick", 6.0, 7),  # t=42  "next slide", although nothing of end was said and still on topic: advance to end
        Step("pause", 0.0, True),
        Step("tick", 0.0, 5),
        Step("pause", 0.0, False),
        Step("no_answer", 1.0),
        Step("stale", 0.0),
    ),
)
"""A talk-mode session that reaches every rule that can fire in talk mode, in a known order.

It also holds the one thing no rule does in talk mode: three ticks for an earlier slide change nothing."""

TALK_WALK_RULES = (
    "handoff",
    "cooldown",
    "min_on_screen",
    "still_on_topic",
    "stay",
    "next_started",
    "finished",
    "stay",
    "stay",
    "stay",
    "manual_hold",
    "stay",
    "stay",
    "other_started",
    "asked_next",
    "paused",
    "no_answer",
    "stale",
)

QA_WALK = _walk(
    "helpers",
    3,
    "qa",
    (
        TickAnswers(
            blocks={"b-price": 0.9, "b-speed": 0.8},
            layout=ChoiceRead("numbers", 0.8, 0.8),
            headline=ChoiceRead("h-numbers", 0.9, 0.9),
        ),
        TickAnswers(started={"price": 0.9}),
    ),
    (
        Step("tick", 6.0, 0),  # t=6   two blocks, first tick
        Step("tick", 1.0, 0),  # t=7   second tick
        Step("tick", 1.0, 0),  # t=8   third tick: a composed slide goes into the tray
        Step("tick", 1.0, 0),  # t=9   the same slide is not offered twice
        Step("accept", 1.0),  # t=10  the presenter accepts it
        Step("tick", 1.0, 1),  # t=11  held after accepting
        Step("tick", 10.0, 1),  # t=21  the hold is over, second tick in a row for price
        Step("tick", 1.0, 1),  # t=22  third tick: jump from the composed slide to price
        Step("tick", 6.0, 0),  # t=28
        Step("tick", 1.0, 0),  # t=29
        Step("tick", 1.0, 0),  # t=30  offered again, on the new slide
        Step("expire", 45.0),  # t=75  exactly 45 seconds old: it stays
        Step("expire", 0.25),  # t=75.25  older than 45 seconds: it leaves, and counts as dismissed from now
        Step("tick", 0.0, 0),  # t=75.25  the same blocks still match, and the slide stays out of the tray
        Step("tick", 60.0, 0),  # t=135.25  exactly 60 seconds after it ran out: still quiet
        Step("tick", 0.25, 0),  # t=135.5  the quiet time is over, the row was not broken: offered again
        Step("dismiss", 0.0),  # the presenter says no
        Step("tick", 1.0, 0),  # t=136.5  the same blocks still match, and the slide stays out of the tray
        Step("tick", 59.0, 0),  # t=195.5  exactly 60 seconds after the dismissal: still quiet
        Step("tick", 0.25, 0),  # t=195.75  the quiet time is over, the row was not broken: offered again
        Step("accept", 1.0),
        Step("mode", 1.0, "talk"),  # leaving Q&A on a composed slide goes back to price
        Step("mode", 1.0, "qa"),
    ),
)
"""A Q&A session that offers, accepts, dismisses and expires composed slides and jumps away from one."""

QA_WALK_RULES = (
    "stay",
    "stay",
    "compose",
    "stay",
    "manual_hold",
    "stay",
    "other_started",
    "stay",
    "stay",
    "compose",
    "stay",
    "stay",
    "compose",
    "stay",
    "stay",
    "compose",
)


def test_the_two_scripted_sessions_reach_every_rule() -> None:
    """The hand-written sessions used as explicit examples fire every rule there is, in the order the script says.

    This keeps the property tests honest: each of them also runs on these two sessions, so none of
    them can pass by never reaching a rule.
    """
    talk = Session(TALK_WALK).play(TALK_WALK.steps)
    qa = Session(QA_WALK).play(QA_WALK.steps)
    assert tuple(d.rule for d in talk.decisions) == TALK_WALK_RULES
    assert tuple(d.rule for d in qa.decisions) == QA_WALK_RULES
    assert set(TALK_WALK_RULES) | set(QA_WALK_RULES) == set(RULE_IDS)
    assert talk.rules.on_screen == "end" and talk.rules.covered == {"types.three"}
    assert qa.rules.on_screen == "price" and qa.rules.mode == "qa" and qa.rules.offer is None


# ------------------------------------------------------------------- invariants


@_profile(350)
@example(TALK_WALK)
@example(QA_WALK)
@given(scenario=scenarios())
def test_every_step_of_a_random_session_keeps_the_promises_of_the_specification(scenario: Scenario) -> None:
    """Whatever happens in a session, in whatever order, every step keeps every promise the observer knows of.

    Among them: a tick changes the slide at most once and only by advancing or jumping. Nothing changes
    while paused, during the manual hold or the cooldown, and only a hand-off changes a slide that has
    been up for less than min_on_screen_s. An advance goes to the next slide in talk mode, a jump never
    goes to the slide on screen or the next one, in talk mode never to an earlier one or to one more
    than other_reach slides ahead, and the target was asked about on this tick and meets the bar of
    the rule that fired. Covered points only grow.
    A composed slide waits only in Q&A mode, is built from blocks of the deck within both caps and its
    layout, and is never offered while half or more of its blocks belong to a slide the presenter
    dismissed, or let run out in the tray, less than dismiss_quiet_s ago.
    """
    Session(scenario).play(scenario.steps)


@_profile(12)
@given(scenario=scenarios(decks=("long", "odd", "helpers"), max_steps=400))
def test_a_very_long_session_keeps_the_promises_too(scenario: Scenario) -> None:
    """Hundreds of steps, also on a deck of forty slides, keep the same promises as a short session."""
    Session(scenario).play(scenario.steps)


@_profile(150)
@example(TALK_WALK, 1)
@example(QA_WALK, 1)
@given(scenario=scenarios(decks=("helpers", "odd", "bare")), silent=st.integers(0, 5))
def test_a_slide_that_is_never_asked_about_is_never_shown_by_a_rule(scenario: Scenario, silent: int) -> None:
    """Take one slide out of every answer of a session: no rule ever moves to it, whatever else happens."""
    deck = DECKS[scenario.deck]
    silent_id = _start_slide(deck, silent)
    palette = tuple(replace(a, started={s: p for s, p in a.started.items() if s != silent_id}) for a in scenario.palette)
    session = Session(replace(scenario, palette=palette)).play(scenario.steps)
    targets = [d.target for d in session.decisions if d.target is not None]
    assert silent_id not in targets, f'A rule moved to "{silent_id}" although Jev was never asked about it.'


NO_KEY_KINDS = ("tick",) * 16 + ("pause",) * 2 + ("no_answer", "stale", "accept", "dismiss", "expire", "mode")
"""The steps of a talk in which the presenter never presses a slide key."""


@_profile(250)
@given(scenario=scenarios(decks=("helpers", "odd", "long"), kinds=NO_KEY_KINDS, modes=("talk",)))
def test_a_talk_that_is_left_alone_only_moves_forward(scenario: Scenario) -> None:
    """With no slide key pressed, the slide on screen in talk mode never goes back and never skips out of reach.

    A presenter who recaps says the words of earlier slides again, and one who opens with the plan
    of the talk names later ones. Whatever Jev answers then, and however often, only the presenter's
    own key takes the deck back or far ahead.
    """
    session = Session(scenario)
    order, reach = session.slide_ids, session.cfg.thresholds.other_reach
    at = order.index(session.rules.on_screen)
    for step in scenario.steps:
        session.play((step,))
        now_at = order.index(session.rules.on_screen)
        moved = f'The deck went from "{_short(order[at])}" to "{_short(order[now_at])}" with no key pressed'
        session.expect(now_at >= at, f"{moved}. That is back.")
        session.expect(now_at - at <= max(1, reach), f"{moved}. That is more than other_reach = {reach} slides ahead.")
        at = now_at


# ------------------------------------------------------------ the reference model


@dataclass(frozen=True)
class Expected:
    """What the specification allows on one tick: the rule that decides and, for a change, where to."""

    action: str
    rule: str
    targets: frozenset[str] = frozenset()
    """Every slide the rule may move to. More than one only when slides tie for a jump with `other_lead` at zero."""


class ReferenceTalk:
    """A second reading of the specification for talk mode, written on its own and kept as plain as possible.

    It keeps the answers that arrived in a row and counts by looking back over them, so it shares no
    bookkeeping with `Rules`. The readings R1 to R5 at the top of this file say what it does where
    the specification is silent.
    """

    def __init__(self, deck: Deck, cfg: Settings, start: str, now: float) -> None:
        self.deck = deck
        self.t = cfg.thresholds
        self.timers = cfg.timers
        self.points = {point.id for slide in deck.slides for point in slide.points}
        self.on_screen = start
        self.up_since = now
        self.changed_at: float | None = None
        self.key_at: float | None = None
        self.paused = False
        self.covered: set[str] = set()
        self.in_a_row: list[TickAnswers] = []
        """The answers that arrived since counting last started again, oldest first."""

    def next_id(self) -> str | None:
        """The id of the next slide in the script, or None on the last slide."""
        nxt = self.deck.next_of(self.on_screen)
        return None if nxt is None else nxt.id

    def count(self, slide_id: str) -> int:
        """Ticks in a row, up to the latest one, on which Jev said the presenter had started on the slide.

        The bar is `next_started` for the next slide in the script and `other_started` for every other
        slide. A tick on which the presenter was still on topic sets every count back to zero.
        """
        bar = self.t.next_started if slide_id == self.next_id() else self.t.other_started
        count = 0
        for answers in reversed(self.in_a_row):
            if _yes(answers.still_on_topic, self.t.still_on_topic) or not _yes(answers.started.get(slide_id), bar):
                break
            count += 1
        return count

    def finished(self) -> bool:
        """Every must-say point of the slide on screen is covered, and there is at least one (reading R3)."""
        must = [point.id for point in self.deck.slide(self.on_screen).points if point.must]
        return bool(must) and all(point in self.covered for point in must)

    def in_reach(self, slide_id: str) -> bool:
        """The slide comes after the one on screen in the script, at most `other_reach` slides ahead.

        In talk mode no rule goes back to an earlier slide, and none skips further ahead than that.
        """
        order = [slide.id for slide in self.deck.slides]
        return 0 < order.index(slide_id) - order.index(self.on_screen) <= self.t.other_reach

    def leads(self, slide_id: str, a: TickAnswers) -> bool:
        """The slide is `other_lead` ahead of every other slide asked about on this tick (readings R2 and R4).

        A slide no rule can move to, an earlier one or one out of reach, is a rival like any other.
        """
        rivals = [p for other, p in a.started.items() if self.deck.has_slide(other) and other not in (slide_id, self.on_screen)]
        return a.started[slide_id] - max(rivals, default=0.0) >= self.t.other_lead

    def tick(self, a: TickAnswers, now: float) -> Expected:
        """Update the evidence, then try the rules from the top. The first one that matches decides."""
        t, timers = self.t, self.timers
        held_back = {point for point, lowest in a.not_mentioned.items() if lowest >= HALF}
        self.covered |= {point for point, coverage in a.covered.items() if point in self.points and coverage >= t.covered_at} - held_back
        self.in_a_row.append(a)

        nxt = self.next_id()
        p_next = a.started.get(nxt) if nxt is not None else None
        previewing = _yes(a.only_previewing, t.yes_above)
        if self.paused:
            return Expected("stay", "paused")
        if self.key_at is not None and now - self.key_at < timers.manual_hold_s:
            return Expected("stay", "manual_hold")
        if self.changed_at is not None and now - self.changed_at < timers.cooldown_s:
            return Expected("stay", "cooldown")
        if nxt is not None and _yes(a.handing_off, t.handoff) and _yes(p_next, t.handoff):
            return Expected("advance", "handoff", frozenset({nxt}))
        if now - self.up_since < timers.min_on_screen_s:
            return Expected("stay", "min_on_screen")
        if nxt is not None and p_next is not None and not previewing and _yes(a.asks_next, t.asked_next):
            return Expected("advance", "asked_next", frozenset({nxt}))
        if _yes(a.still_on_topic, t.still_on_topic):
            return Expected("stay", "still_on_topic")
        if nxt is not None and not previewing and self.count(nxt) >= t.next_ticks:
            return Expected("advance", "next_started", frozenset({nxt}))
        if nxt is not None and not previewing and self.finished() and _yes(p_next, t.finished_next_started):
            return Expected("advance", "finished", frozenset({nxt}))
        if not previewing:
            targets = frozenset(
                slide.id
                for slide in self.deck.slides
                if slide.id not in (self.on_screen, nxt)
                and self.in_reach(slide.id)
                and self.count(slide.id) >= t.other_ticks
                and self.leads(slide.id, a)
            )
            if targets:
                return Expected("jump", "other_started", targets)
        return Expected("stay", "stay")

    def show(self, slide_id: str, now: float) -> None:
        """A slide change, whoever caused it: the slide is up from now and the counts start again."""
        self.on_screen = slide_id
        self.up_since = now
        self.changed_at = now
        self.in_a_row.clear()

    def key(self, slide_id: str, now: float) -> None:
        """A slide key: the slide shows, automatic changes are held, and the counts start again (reading R1)."""
        if slide_id != self.on_screen:
            self.show(slide_id, now)
        self.key_at = now
        self.in_a_row.clear()

    def no_answer(self) -> None:
        """A failed request: "in a row" has to mean answers in a row, so the counts start again."""
        self.in_a_row.clear()

    def set_paused(self, paused: bool) -> None:
        """Pause or resume. Counts start again from zero after a pause."""
        if self.paused and not paused:
            self.in_a_row.clear()
        self.paused = paused


def compare_with_reference(scenario: Scenario) -> None:
    """Play a talk-mode session against `Rules` and the reference model and fail on the first difference."""
    deck = DECKS[scenario.deck]
    cfg = _settings(scenario.overrides)
    start = _start_slide(deck, scenario.start)
    now = scenario.t0
    rules = Rules(deck, cfg, on_screen=start, now=now)
    model = ReferenceTalk(deck, cfg, start, now)
    story = [f'Deck "{scenario.deck}", talk mode, "{_short(start)}" on screen at t={now:g}, {_settings_in_words(cfg)}.']

    def differ(what: str) -> AssertionError:
        return AssertionError(what + "\n\nThe session up to here:\n" + "\n".join(story))

    for step in scenario.steps:
        now += step.after
        if step.what == "tick":
            a = scenario.palette[step.arg % len(scenario.palette)]
            got = rules.tick(a, now)
            want = model.tick(a, now)
            story.append(f"  t={now:g}  {_brief(a)} gave {_decided(got)}")
            same_target = got.target in want.targets if want.targets else got.target is None
            if (got.action, got.rule) != (want.action, want.rule) or not same_target:
                where = f" to one of {sorted(want.targets)}" if want.targets else ""
                raise differ(
                    f"Rules decided: {_decided(got)}.\n"
                    f"The specification, as the reference model reads it, says: {want.action} by {want.rule}{where}."
                )
            if got.target is not None:
                model.show(got.target, now)
        elif step.what == "no_answer":
            rules.no_answer(now)
            model.no_answer()
            story.append(f"  t={now:g}  no answer")
        elif step.what == "key":
            slide_id = _start_slide(deck, step.arg)
            rules.key(slide_id, now)
            model.key(slide_id, now)
            story.append(f'  t={now:g}  key to "{_short(slide_id)}"')
        elif step.what == "pause":
            rules.set_paused(step.arg)
            model.set_paused(step.arg)
            story.append(f"  t={now:g}  {'pause' if step.arg else 'resume'}")
        elif step.what == "stale":
            rules.stale()
        elif step.what == "key_unknown":
            with pytest.raises(KeyError):
                rules.key("ghost", now)
        else:
            # In talk mode there is never a composed slide in the tray, so these do nothing.
            nothing = {
                "mode": lambda: rules.set_mode("talk", now),
                "accept": lambda: rules.accept_offer(now),
                "dismiss": lambda: rules.dismiss_offer(now) or None,
                "expire": lambda: rules.expire_offer(now) or None,
            }[step.what]()
            if nothing is not None:
                raise differ(f"{step.what} returned {nothing!r} in talk mode, where no composed slide can be waiting.")

        if rules.on_screen != model.on_screen:
            raise differ(f'Rules shows "{rules.on_screen}". The reference model shows "{model.on_screen}".')
        if rules.covered != model.covered:
            raise differ(f"Rules has covered {sorted(rules.covered)}. The reference model has {sorted(model.covered)}.")
        if not model.paused:  # what the counts are during a pause is nobody's business: nothing is decided then
            for slide in deck.slides:
                count = 0 if slide.id == model.on_screen else model.count(slide.id)
                if rules.streak(slide.id) != count:
                    raise differ(
                        f'Rules counts {rules.streak(slide.id)} ticks in a row for "{_short(slide.id)}". '
                        f"The reference model counts {count}."
                    )


@_profile(600)
@example(TALK_WALK)
@given(scenario=scenarios(kinds=TALK_KINDS, modes=("talk",)))
def test_talk_mode_is_decided_as_a_second_reading_of_the_specification_decides_it(scenario: Scenario) -> None:
    """On random talk-mode sessions `Rules` and the reference model agree on every decision, target and count."""
    compare_with_reference(scenario)


# ------------------------------------------------- the same answers, the same decisions


def play(scenario: Scenario, *, palette: Sequence[TickAnswers] | None = None, shift: float = 0.0) -> list[Any]:
    """Play a session with no checks and return what every call gave back, with the final view at the end."""
    deck = DECKS[scenario.deck]
    answers = scenario.palette if palette is None else palette
    now = scenario.t0 + shift
    rules = Rules(deck, _settings(scenario.overrides), on_screen=_start_slide(deck, scenario.start), now=now, mode=scenario.mode)  # type: ignore[arg-type]
    out: list[Any] = []
    for step in scenario.steps:
        now += step.after
        if step.what == "tick":
            out.append(rules.tick(answers[step.arg % len(answers)], now))
        elif step.what == "no_answer":
            out.append(rules.no_answer(now))
        elif step.what == "stale":
            out.append(rules.stale())
        elif step.what == "key":
            out.append(rules.key(_start_slide(deck, step.arg), now))
        elif step.what == "mode":
            out.append(rules.set_mode(step.arg, now))
        elif step.what == "pause":
            out.append(rules.set_paused(step.arg))
        elif step.what == "accept":
            out.append(rules.accept_offer(now))
        elif step.what == "dismiss":
            out.append(rules.dismiss_offer(now))
        elif step.what == "expire":
            out.append(rules.expire_offer(now))
        else:  # a key press or a mode the director does not know: refused, and nothing happens
            with pytest.raises((KeyError, ValueError)):
                rules.key("ghost", now) if step.what == "key_unknown" else rules.set_mode("rehearsal", now)  # type: ignore[arg-type]
            out.append(step.what)
    out.append(rules.view(now))
    return out


def _rules_fired(results: Sequence[Any]) -> list[str]:
    """The rules that decided, in order, for a short message when two runs differ."""
    return [result.rule for result in results if isinstance(result, Decision)]


@_profile(150)
@example(TALK_WALK)
@example(QA_WALK)
@given(scenario=scenarios())
def test_replaying_a_session_gives_the_same_decisions(scenario: Scenario) -> None:
    """The same session played twice gives the same decisions, reasons, evidence and composed slides."""
    first, second = play(scenario), play(scenario)
    assert first == second, f"Two runs of one session differ: {_rules_fired(first)} and {_rules_fired(second)}."


@_profile(150)
@example(TALK_WALK, 86400.0)
@example(QA_WALK, 0.25)
@given(scenario=scenarios(), shift=st.sampled_from((0.25, 7.5, 1024.0, 86400.0)))
def test_only_the_time_between_events_matters(scenario: Scenario, shift: float) -> None:
    """Starting the clock later changes no decision. Every timer measures time since something happened."""

    def unshifted(result: Any) -> Any:
        if isinstance(result, ComposedOffer):
            return replace(result, made_at=result.made_at - shift)
        if isinstance(result, Decision) and result.offer is not None:
            return replace(result, offer=replace(result.offer, made_at=result.offer.made_at - shift))
        return result

    now, later = play(scenario), [unshifted(result) for result in play(scenario, shift=shift)]
    assert now == later, f"The same session {shift} s later was decided differently: {_rules_fired(now)} and {_rules_fired(later)}."


@_profile(150)
@example(TALK_WALK)
@example(QA_WALK)
@given(scenario=scenarios())
def test_the_order_of_the_keys_in_an_answer_does_not_matter(scenario: Scenario) -> None:
    """Jev's answers are a mapping. Listing the same answers in the opposite order changes no decision."""

    def backwards(a: TickAnswers) -> TickAnswers:
        return replace(
            a,
            started=dict(reversed(a.started.items())),
            covered=dict(reversed(a.covered.items())),
            not_mentioned=dict(reversed(a.not_mentioned.items())),
            blocks=dict(reversed(a.blocks.items())),
        )

    one, other = play(scenario), play(scenario, palette=[backwards(a) for a in scenario.palette])
    assert one == other, f"Reordering the answers changed the decisions: {_rules_fired(one)} and {_rules_fired(other)}."


@_profile(150)
@example(TALK_WALK)
@example(QA_WALK)
@given(scenario=scenarios(decks=("helpers", "odd", "long")))
def test_a_choice_that_may_not_be_read_changes_nothing(scenario: Scenario) -> None:
    """A Choice is read only when its companion Noul and its own probability are at or above `fits`.

    So taking every other Choice out of the answers must leave every decision and every composed slide as it was.
    """
    fits = _settings(scenario.overrides).thresholds.fits

    def only_readable(read: ChoiceRead | None) -> ChoiceRead | None:
        return read if read is not None and _yes(read.fits, fits) and read.probability >= fits else None

    cleaned = [replace(a, layout=only_readable(a.layout), headline=only_readable(a.headline)) for a in scenario.palette]
    one, other = play(scenario), play(scenario, palette=cleaned)
    assert one == other, f"A Choice that may not be read changed the decisions: {_rules_fired(one)} and {_rules_fired(other)}."


# ------------------------------------------------------------- exact boundaries


@_profile(100)
@given(given_overrides=any_settings(), start=st.integers(0, 3))
def test_a_hand_off_needs_both_answers_at_the_threshold(given_overrides: dict[str, dict[str, Any]], start: int) -> None:
    """Exactly at `handoff` both answers count. One float below, or missing, either one stops the hand-off."""
    deck, cfg = DECKS["helpers"], _settings(given_overrides)
    bar = cfg.thresholds.handoff
    here, nxt = deck.slides[start].id, deck.slides[start + 1].id

    def decide(handing_off: float | None, started: float | None) -> Decision:
        asked = {} if started is None else {nxt: started}
        return Rules(deck, cfg, on_screen=here, now=5.0).tick(TickAnswers(handing_off=handing_off, started=asked), 5.0)

    d = decide(bar, bar)
    assert (d.action, d.rule, d.target) == ("advance", "handoff", nxt)
    assert decide(None, 1.0).rule != "handoff", "A missing handing_off answer is not evidence."
    assert decide(1.0, None).action == "stay", "The next slide was not asked about, so nothing may change."
    if bar > 0.0:
        below = math.nextafter(bar, 0.0)
        assert decide(below, 1.0).rule != "handoff"
        assert decide(1.0, below).rule != "handoff"


@_profile(100)
@given(given_overrides=any_settings(), start=st.integers(0, 2), t0=st.sampled_from(STARTS))
def test_the_three_timers_end_exactly_on_time(given_overrides: dict[str, dict[str, Any]], start: int, t0: float) -> None:
    """A quarter of a second before a timer ends its rule still decides. Exactly at the end it no longer does."""
    deck, cfg = DECKS["helpers"], _settings(given_overrides)
    t, timers = cfg.thresholds, cfg.timers
    ids = [slide.id for slide in deck.slides]
    here, nxt, after_next = ids[start], ids[start + 1], ids[start + 2]

    def hand_off_to(slide_id: str) -> TickAnswers:
        return TickAnswers(handing_off=1.0, started={slide_id: 1.0})

    # The cooldown, measured from a change the rules made themselves.
    rules = Rules(deck, cfg, on_screen=here, now=t0)
    assert rules.tick(hand_off_to(nxt), t0).rule == "handoff"
    if timers.cooldown_s >= 0.25:
        assert rules.tick(hand_off_to(after_next), t0 + timers.cooldown_s - 0.25).rule == "cooldown"
    assert rules.tick(hand_off_to(after_next), t0 + timers.cooldown_s).rule == "handoff"
    assert rules.on_screen == after_next

    # The manual hold, measured from a key press that leaves the slide where it is.
    rules = Rules(deck, cfg, on_screen=here, now=t0)
    assert rules.key(here, t0) is False
    if timers.manual_hold_s >= 0.25:
        assert rules.tick(hand_off_to(nxt), t0 + timers.manual_hold_s - 0.25).rule == "manual_hold"
    assert rules.tick(hand_off_to(nxt), t0 + timers.manual_hold_s).rule == "handoff"

    # The least time on screen, measured from the start of the session.
    rules = Rules(deck, cfg, on_screen=here, now=t0)
    started = TickAnswers(started={nxt: 1.0})
    if timers.min_on_screen_s >= 0.25:
        for _ in range(t.next_ticks):
            assert rules.tick(started, t0 + timers.min_on_screen_s - 0.25).rule == "min_on_screen"
    else:
        for _ in range(t.next_ticks - 1):
            assert rules.tick(started, t0).action == "stay"
    d = rules.tick(started, t0 + timers.min_on_screen_s)
    assert (d.action, d.rule, d.target) == ("advance", "next_started", nxt)


@_profile(60)
@given(lifetime=st.sampled_from(LIFETIMES), ticks=st.integers(1, 3), t0=st.sampled_from(STARTS))
def test_a_composed_slide_leaves_the_tray_only_when_it_is_older_than_its_lifetime(lifetime: float, ticks: int, t0: float) -> None:
    """At exactly `offer_ttl_s` a composed slide can still be accepted. A quarter of a second later it is gone."""
    deck = DECKS["helpers"]
    cfg = _settings({"compose": {"offer_ttl_s": lifetime}, "thresholds": {"block_ticks": ticks}, "timers": {"min_on_screen_s": 0}})
    blocks = TickAnswers(blocks={"b-maths": 1.0, "b-count": 1.0})

    def offered() -> tuple[Rules, ComposedOffer]:
        rules = Rules(deck, cfg, on_screen="limits", now=t0, mode="qa")
        decisions = [rules.tick(blocks, t0) for _ in range(ticks)]
        assert [d.action for d in decisions] == ["stay"] * (ticks - 1) + ["offer_composed"]
        assert decisions[-1].offer is not None and rules.offer == decisions[-1].offer
        return rules, decisions[-1].offer

    rules, offer = offered()
    assert rules.expire_offer(t0 + lifetime) is False
    assert rules.accept_offer(t0 + lifetime) == offer and rules.on_screen == COMPOSED

    rules, offer = offered()
    assert rules.expire_offer(t0 + lifetime + 0.25) is True and rules.offer is None
    assert rules.dismissed() == frozenset(offer.blocks) and rules.quiet_since() == t0 + lifetime + 0.25
    # The same blocks still match, but the slide that ran out is not put back with a fresh countdown.
    back = [rules.tick(blocks, t0 + lifetime + 0.25 + 0.25 * step) for step in range(1, ticks + 3)]
    assert [d.action for d in back] == ["stay"] * (ticks + 2) and rules.offer is None

    rules, offer = offered()
    assert rules.accept_offer(t0 + lifetime + 0.25) is None and rules.on_screen == "limits"
    assert rules.dismissed() == frozenset(offer.blocks) and rules.quiet_since() == t0 + lifetime + 0.25


@_profile(60)
@given(quiet=st.sampled_from(QUIET_TIMES), ticks=st.integers(1, 3), t0=st.sampled_from(STARTS), timed=st.booleans())
def test_a_dismissed_slide_stays_out_of_the_tray_until_its_quiet_time_is_over(
    quiet: float, ticks: int, t0: float, timed: bool
) -> None:
    """At exactly `dismiss_quiet_s` the dismissed slide is still not offered. A quarter of a second later it is.

    The quiet time runs from the time given with the dismissal. A dismissal that came without a
    time is quiet from the next tick on.
    """
    deck = DECKS["helpers"]
    cfg = _settings(
        {
            "compose": {"dismiss_quiet_s": quiet, "offer_ttl_s": 45.0},
            "thresholds": {"block_ticks": ticks},
            "timers": {"min_on_screen_s": 0},
        }
    )
    blocks = TickAnswers(blocks={"b-maths": 1.0, "b-count": 1.0})
    rules = Rules(deck, cfg, on_screen="limits", now=t0, mode="qa")
    decisions = [rules.tick(blocks, t0) for _ in range(ticks)]
    assert [d.action for d in decisions] == ["stay"] * (ticks - 1) + ["offer_composed"]
    offer = decisions[-1].offer
    assert offer is not None and set(offer.blocks) == {"b-maths", "b-count"}

    if timed:
        assert rules.dismiss_offer(t0) is True
        since = t0
    else:
        assert rules.dismiss_offer() is True
        since = t0 + 2.0
        first = rules.tick(blocks, since)  # the quiet time starts with this tick
        assert (first.action, first.rule) == ("stay", "stay") and rules.offer is None
    assert rules.dismissed() == frozenset(offer.blocks)

    at_the_end = rules.tick(blocks, since + quiet)
    assert (at_the_end.action, at_the_end.rule) == ("stay", "stay"), "At exactly dismiss_quiet_s the slide is still quiet."
    assert "dismissed" in at_the_end.reason and rules.offer is None

    after = rules.tick(blocks, since + quiet + 0.25)
    assert after.action == "offer_composed", "A quarter of a second after dismiss_quiet_s the same blocks may be offered again."
    assert after.offer is not None and after.offer.blocks == offer.blocks and rules.dismissed() == frozenset()


# ------------------------------------------------- when a composed slide is offered


@st.composite
def quiet_qa_sessions(draw: st.DrawFn) -> tuple[str, dict[str, dict[str, Any]], int, TickAnswers, float]:
    """A Q&A session that sends the same answers on every tick, with no slide high enough to jump to."""
    name = draw(st.sampled_from(("helpers", "odd", "long")))
    deck = DECKS[name]
    given_overrides = draw(any_settings())
    t = _settings(given_overrides).thresholds
    start = draw(st.integers(0, len(deck.slides) - 1))
    p = st.sampled_from(PROBABILITIES)
    low = [x for x in PROBABILITIES if x < t.other_started]
    others = [slide.id for slide in deck.slides if slide.id != deck.slides[start].id]
    a = TickAnswers(
        still_on_topic=draw(st.none() | p),
        started=draw(st.dictionaries(st.sampled_from(others), st.sampled_from(low), max_size=4)) if low and others else {},
        blocks=draw(st.dictionaries(st.sampled_from([block.id for block in deck.blocks]), p)),
        layout=draw(st.none() | st.builds(ChoiceRead, st.sampled_from([layout.id for layout in deck.layouts]), p, st.none() | p)),
        headline=draw(st.none() | st.builds(ChoiceRead, st.sampled_from([headline.id for headline in deck.headlines]), p, st.none() | p)),
    )
    return name, given_overrides, start, a, draw(st.sampled_from(GAPS))


@_profile(300)
@given(session=quiet_qa_sessions())
def test_the_first_composed_slide_is_offered_exactly_when_enough_blocks_are_ready(
    session: tuple[str, dict[str, dict[str, Any]], int, TickAnswers, float]
) -> None:
    """With the same answers on every tick, the first offer comes on the first tick the specification allows it.

    That is the first tick on which the blocks have been at or above `block_about` for `block_ticks`
    ticks and the slide has been up for `min_on_screen_s`, provided that the presenter is not still on
    topic, no slide is above `no_slide_above`, at least `blocks_min` blocks are ready and some layout
    can carry the best of them. When no layout can carry even its own least number of blocks without
    leaving out a better one, nothing is ever offered.
    """
    name, given_overrides, start, a, gap = session
    deck, cfg = DECKS[name], _settings(given_overrides)
    t, timers, cap = cfg.thresholds, cfg.timers, cfg.compose.max_blocks
    here = deck.slides[start].id
    ready = [block for block in deck.blocks if _yes(a.blocks.get(block.id), t.block_about)]
    # Best first. Python's sort keeps the deck's order among blocks with the same number.
    ranked = sorted(ready, key=lambda block: -a.blocks[block.id])

    def can_carry(layout: Layout, at_least: int) -> bool:
        takes = [block for block in ranked if not layout.kinds or block.kind in layout.kinds]
        takes = takes[: max(0, min(layout.max_blocks, cap))]
        # A layout shows the best blocks or none: it never leaves out a block that ranks above one it shows.
        return len(takes) >= max(layout.min_blocks, at_least) and takes == ranked[: len(takes)]

    open_road = (
        not _yes(a.still_on_topic, t.still_on_topic)
        and all(p <= t.no_slide_above for p in a.started.values())
        and len(ready) >= t.blocks_min
    )
    # `must`: every reading agrees a slide can be composed. `may`: the reading most willing to compose
    # allows it, the one in which blocks_min counts the blocks that are ready, not the blocks on the slide.
    must = open_road and any(can_carry(layout, t.blocks_min) for layout in deck.layouts)
    may = open_road and any(can_carry(layout, 1) for layout in deck.layouts)

    rules = Rules(deck, cfg, on_screen=here, now=100.0, mode="qa")
    for tick in range(1, 9):
        now = 100.0 + tick * gap
        d = rules.tick(a, now)
        assert d.action in ("stay", "offer_composed") and rules.on_screen == here, f"The slide changed: {_decided(d)}."
        due = tick >= t.block_ticks and now - 100.0 >= timers.min_on_screen_s
        if d.action == "offer_composed":
            assert may and due, f"A composed slide was offered on tick {tick}, before the specification allows it."
            assert d.offer is not None and set(d.offer.blocks) <= {block.id for block in ready}
            return
        assert not (must and due), f"No composed slide was offered on tick {tick}, although everything it needs is there."
