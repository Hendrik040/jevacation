"""Settings: every threshold, timer and size the director uses, in one place.

All numbers are starting points. 0.7 and 0.3 are the starting thresholds TypeSafe
suggests for a yes/no answer; the rest are ours, to be tuned on rehearsal replays
(`python -m director replay`). Policy lives here and in `rules.py`, never in a question.

Settings load from a TOML file (see `settings.toml` at the repo root). A key the
loader does not know is an error, so a typo cannot silently fall back to a default.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, fields, is_dataclass, replace
from pathlib import Path
from typing import Any


class SettingsError(ValueError):
    """The settings file has an unknown key or a value of the wrong type or range."""


@dataclass(frozen=True)
class Thresholds:
    yes_above: float = 0.7
    """A yes/no answer at or above this counts as yes. TypeSafe's suggested starting point."""
    no_below: float = 0.3
    """A yes/no answer at or below this counts as no. Between the two, the answer is unsettled."""

    still_on_topic: float = 0.7
    """`still_on_topic` at or above this keeps the slide and resets every pending switch."""
    handoff: float = 0.7
    """`handing_off` and the next slide's `started` both at or above this: advance on this tick."""
    asked_next: float = 0.7
    """`asks_next` at or above this advances to the next slide: the presenter asked for it, for example
    "next slide please", before saying anything of that slide. It waits for `min_on_screen_s`."""

    next_started: float = 0.7
    """The next slide in the script needs `started` at or above this ..."""
    next_ticks: int = 2
    """... on this many ticks in a row."""
    finished_next_started: float = 0.5
    """When every must-say point of the slide is covered, the next slide needs only this much."""

    other_started: float = 0.85
    """Any other slide needs `started` at or above this ..."""
    other_ticks: int = 3
    """... on this many ticks in a row ..."""
    other_lead: float = 0.2
    """... and this far ahead of every other slide on this tick, the next slide in the script included."""
    other_reach: int = 3
    """In talk mode a rule jumps at most this many slides ahead of the slide on screen, and never back.
    1 turns jumps off in talk mode: one slide ahead is the next slide, and going there is an advance.
    Q&A mode has no such limit."""

    covered_at: float = 0.375
    """A talking point counts as covered at this coverage (0 to 1). 0.375 is an expected score of 1.5
    on the 0 to 4 scale, which is 2.5 on the 1 to 5 scale TypeSafe's Intelliprompter cookbook uses.
    Whatever this is, a point is not marked covered while the lowest level, "Not mentioned at all",
    has a probability of one half or more (`director.rules.NOT_MENTIONED_WINS`)."""

    no_slide_above: float = 0.85
    """Composing is considered only when no slide's `started` is above this. It equals `other_started`,
    so a slide that could not be jumped to does not stop a composed slide either."""
    block_about: float = 0.7
    """A block counts toward a composed slide at or above this ..."""
    block_ticks: int = 3
    """... on this many ticks in a row."""
    blocks_min: int = 2
    """A composed slide needs at least this many such blocks."""
    fits: float = 0.7
    """A Choice is read only when its companion Noul and its own top probability are both at or above this."""


@dataclass(frozen=True)
class Timers:
    min_on_screen_s: float = 6.0
    """A slide stays up at least this long before a rule may change it. The one exception is an
    explicit hand-off ("next, let us look at ..."), which waits only for the cooldown."""
    cooldown_s: float = 4.0
    """Nothing changes automatically for this long after any slide change, whatever caused it."""
    manual_hold_s: float = 10.0
    """After the presenter presses a slide key, automatic changes are held this long."""


@dataclass(frozen=True)
class Tick:
    floor_s: float = 0.4
    """The least time between two requests to Jev. Respects the rate limit."""
    timeout_s: float = 2.0
    """A request that takes longer is dropped: a late answer is about speech that is no longer current."""
    errors_before_manual: int = 5
    """After this many failed requests in a row the stage page shows manual mode. The loop keeps trying."""
    qa_settle_s: float = 1.0
    """Q&A mode: when no new words have come for this long, Jev is asked once more about the finished
    question, and on that settled tick one answer at the bar is enough where the rules otherwise want
    `other_ticks` or `block_ticks` ticks in a row. A question is often only clear at its last words,
    and silence sends no requests, so a streak that starts there could never complete. 0 turns it off."""


@dataclass(frozen=True)
class Window:
    just_said_s: float = 12.0
    """`just_said` holds the words spoken in the last this-many seconds."""
    just_said_min_words: int = 6
    """Below this many words there is nothing to judge, so no request is sent."""
    just_said_max_words: int = 60
    """A hard cap, so a fast talker cannot grow the state."""
    on_this_slide_max_words: int = 220
    """`on_this_slide` keeps at most this many of the most recent words said on the current slide."""
    carry_s: float = 3.0
    """After an automatic slide change both windows restart, but keep the words heard in the last
    this-many seconds: those words caused the change, so they belong to the new slide. After a key
    press nothing is carried over."""


@dataclass(frozen=True)
class Jev:
    model: str = "jev-latest"
    """The model to ask. `jev-latest` is an alias that TypeSafe moves to newer models, so the model
    that answers can change between a rehearsal and the talk. A rehearsal report names the model
    that answered: put that name here before the talk."""
    price_per_million_input_tokens_usd: float = 0.042
    """TypeSafe's published price, used only to show an estimate. Output tokens are free."""


@dataclass(frozen=True)
class Compose:
    max_blocks: int = 4
    """A composed slide never carries more than this many blocks."""
    offer_ttl_s: float = 45.0
    """A composed slide that is not accepted leaves the tray after this long, and then counts as dismissed."""
    dismiss_quiet_s: float = 60.0
    """After the presenter dismisses a composed slide, or lets it run out in the tray, that slide is not
    offered again for this long, and neither is a slide that takes half or more of its blocks from it."""


@dataclass(frozen=True)
class Settings:
    thresholds: Thresholds = field(default_factory=Thresholds)
    timers: Timers = field(default_factory=Timers)
    tick: Tick = field(default_factory=Tick)
    window: Window = field(default_factory=Window)
    jev: Jev = field(default_factory=Jev)
    compose: Compose = field(default_factory=Compose)


_PROBABILITIES = {
    ("thresholds", name)
    for name in (
        "yes_above", "no_below", "still_on_topic", "handoff", "asked_next", "next_started", "finished_next_started",
        "other_started", "other_lead", "covered_at", "no_slide_above", "block_about", "fits",
    )
}


def _coerce(section: str, name: str, default: Any, value: Any) -> Any:
    """Check one value against the type of its default, and return it in that type."""
    where = f"[{section}] {name}"
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise SettingsError(f"{where} must be true or false, got {value!r}")
        return value
    if isinstance(default, int):
        if isinstance(value, bool) or not isinstance(value, int):
            raise SettingsError(f"{where} must be a whole number, got {value!r}")
        if value < 1:
            raise SettingsError(f"{where} must be at least 1, got {value!r}")
        return value
    if isinstance(default, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SettingsError(f"{where} must be a number, got {value!r}")
        try:
            number = float(value)
        except OverflowError:
            # A whole number with hundreds of digits cannot be a float at all.
            raise SettingsError(f"{where} must be a finite number, zero or more, got a number that is too large") from None
        if number != number or number in (float("inf"), float("-inf")) or number < 0:
            raise SettingsError(f"{where} must be a finite number, zero or more, got {value!r}")
        if (section, name) in _PROBABILITIES and number > 1:
            raise SettingsError(f"{where} is a probability and must be between 0 and 1, got {value!r}")
        return number
    if isinstance(default, str):
        if not isinstance(value, str) or not value.strip():
            raise SettingsError(f"{where} must be a non-empty string, got {value!r}")
        return value
    raise SettingsError(f"{where} has an unsupported type")  # pragma: no cover - guards future fields


def settings_from_dict(data: dict[str, Any]) -> Settings:
    """Build Settings from a nested dictionary, as parsed from TOML. Missing keys keep their defaults."""
    settings = Settings()
    known = {f.name: f for f in fields(Settings)}
    for section, values in data.items():
        if section not in known:
            raise SettingsError(f"unknown section [{section}]; known sections: {', '.join(sorted(known))}")
        current = getattr(settings, section)
        if not isinstance(values, dict) or not is_dataclass(current):
            raise SettingsError(f"[{section}] must be a table of settings")
        names = {f.name for f in fields(current)}
        changes: dict[str, Any] = {}
        for name, value in values.items():
            if name not in names:
                raise SettingsError(f"unknown setting [{section}] {name}; known: {', '.join(sorted(names))}")
            changes[name] = _coerce(section, name, getattr(current, name), value)
        settings = replace(settings, **{section: replace(current, **changes)})
    _check(settings)
    return settings


def _check(settings: Settings) -> None:
    t = settings.thresholds
    if not t.no_below < t.yes_above:
        raise SettingsError("[thresholds] no_below must be below yes_above")
    if t.finished_next_started > t.next_started:
        raise SettingsError("[thresholds] finished_next_started must not be above next_started")
    if t.other_started < t.next_started:
        raise SettingsError("[thresholds] other_started must not be below next_started: a jump needs more evidence than the next slide")
    w = settings.window
    if w.just_said_min_words > w.just_said_max_words:
        raise SettingsError("[window] just_said_min_words must not be above just_said_max_words")
    if settings.tick.timeout_s <= 0 or settings.tick.floor_s < 0:
        raise SettingsError("[tick] timeout_s must be above 0")


def load_settings(path: str | Path | None = None) -> Settings:
    """Load settings from a TOML file. `None` returns the defaults."""
    if path is None:
        return Settings()
    with open(path, "rb") as handle:
        try:
            data = tomllib.load(handle)
        except tomllib.TOMLDecodeError as error:
            raise SettingsError(f"{path}: {error}") from error
        except UnicodeDecodeError as error:
            # Not text at all, for example a binary file given by mistake.
            raise SettingsError(f"{path}: the file is not UTF-8 text, so it cannot be a settings file") from error
    try:
        return settings_from_dict(data)
    except SettingsError as error:
        # Name the file as well as the setting, so the presenter knows which file to open.
        raise SettingsError(f"{path}: {error}") from error


def settings_to_dict(settings: Settings) -> dict[str, dict[str, Any]]:
    """Settings as a nested dictionary, for recordings and for the stage page."""
    return {f.name: {g.name: getattr(getattr(settings, f.name), g.name) for g in fields(getattr(settings, f.name))} for f in fields(Settings)}
