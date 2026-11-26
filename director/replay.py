"""The rules replay: run the answers of a recorded session through the rules again.

A recording holds, for every tick, the raw answers Jev gave and the decision the rules took.
`replay_rules` feeds those answers to a fresh `director.rules.Rules` with the settings it is
given, applies what the presenter did (keys, mode, pause, composed slides) at the recorded
times, and compares every decision with the recorded one. With the settings of the recording
it reproduces the session exactly. With other settings it shows what they change.

What it can tell you, and what it cannot
----------------------------------------
It answers one tuning question honestly: "what is the first decision these settings would
change?"

It cannot tell you how the rest of the talk would have gone. Every recorded answer is about
the slide that was on screen IN THE RECORDING. As soon as the replay shows a different slide
than the recording did at the same point, the remaining answers are about the wrong slide.
The replay stops there and says what happened, in `diverged_at` and `divergence`. Nothing
after that moment is replayed, and nothing is made up.

A full what-if needs the questions to be asked again about the recorded speech. Another part
of the program will do that. It is not done here.

How a recording is walked
-------------------------
The lines are taken in the order they were written, never sorted by time. A tick that was
recorded with an error is a tick without an answer (`Rules.no_answer`). A tick whose answer
arrived after the presenter had changed something was dropped when it was recorded (rule
`stale`), so its answers are not read here either. `transcript` lines and the `offered` notes
about composed slides change nothing in the rules and are skipped: the rules make offers by
themselves. An `expired` note is replayed at its recorded time, because a slide that ran out
counts as dismissed from that moment and the director may have found it too old between two
ticks. The rules still check the age themselves, so with a longer `offer_ttl_s` the slide
stays, and with a shorter one it left on an earlier tick.
"""

from __future__ import annotations

import math
import textwrap
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from .config import Settings, settings_to_dict
from .recorder import VERSION
from .rules import COMPOSED, NO_ANSWER, RULE_IDS, STALE, Rules
from .types import Deck, RawAnswer, TickAnswers

AnswerReader = Callable[[Mapping[str, RawAnswer]], TickAnswers]

_MOVES = ("advance", "jump")
"""The actions that put another slide on screen."""

_WIDTH = 96
"""The widest line of running text in a report."""


class ReplayError(ValueError):
    """A recording cannot be replayed: a line is not what the recorder writes, or it was made with another deck."""


@dataclass(frozen=True)
class Shown:
    """One slide change: at time `t` the slide `slide` went on screen."""

    t: float
    slide: str
    """A deck slide id, or "composed" for a composed slide."""
    cause: str
    """`rule`, `key`, `composed` or `sync`."""
    rule: str
    """The rule that fired when the cause is `rule`, else ""."""


@dataclass(frozen=True)
class ReplayResult:
    """What a replay found. `format_report` turns it into text."""

    recorded: tuple[Shown, ...]
    """Every slide change in the recording, from its show lines. This covers the whole recording,
    also the part after the replay stopped."""
    replayed: tuple[Shown, ...]
    """Every slide change the replay made, up to where it stopped."""
    ticks: int
    """Ticks that were replayed, the one at which the replay stopped included."""
    decisions_changed: int
    """Replayed ticks whose decision differs from the recorded one in action, rule or target."""
    diverged_at: float | None
    """The recorded time at which the replay first showed a different slide than the recording, or None.
    The replay stops there."""
    divergence: str
    """One plain sentence about that moment: what the recording did, what the replay did and which rule
    caused it. "" when the replay did not diverge."""
    recorded_rules: dict[str, int]
    """How often each rule decided in the recording, over the ticks that were replayed."""
    replayed_rules: dict[str, int]
    """How often each rule decided in the replay, over the same ticks."""
    simulated: bool = False
    """True when the recording says its answers were simulated. They are then not Jev's answers."""
    settings_changed: dict[str, tuple[Any, Any]] | None = None
    """The settings that differ from the ones the recording was made with: name to (recorded, replayed).
    Empty when they are the same. None when the recording does not say which settings it was made with."""


def _answer_reader() -> AnswerReader:
    """The function that turns raw answers into numbers.

    It is fetched only when a tick needs it, so that a recording without answers can be
    replayed, and this module can be loaded, without the questions module.
    """
    from .questions import read_answers

    return read_answers


# ------------------------------------------------------------------------- words


def _when(t: float) -> str:
    """A time for a sentence: seconds, and from one minute on also minutes and seconds, to find it in a video."""
    if t < 60:
        return f"{t:.1f} s"
    minutes, seconds = divmod(int(t), 60)
    return f"{t:.1f} s ({minutes}:{seconds:02d})"


def _name(slide: str) -> str:
    return "the composed slide" if slide == COMPOSED else f'"{slide}"'


def _did(who: str, before: str, action: str, move: str | None, rule: str) -> str:
    """What the recording or the replay did on one tick, as half a sentence."""
    if move is None:
        return f'{who} stayed on {_name(before)} (rule "{rule}")'
    verb = {"advance": "advanced", "jump": "jumped"}.get(action, "moved")
    return f'{who} {verb} to {_name(move)} (rule "{rule}")'


def _built_from(blocks: Sequence[str], layout: str, headline: str) -> str:
    """What a composed slide is made of, as part of a sentence."""
    made_of = " and ".join(blocks) if blocks else "no blocks"
    title = f'the headline "{headline}"' if headline else "no prepared headline"
    return f'{made_of} in the layout "{layout}" with {title}'


def _unexplained(t: float, recorded: str, replayed: str) -> str:
    return (
        f"At {_when(t)} the recording had {_name(recorded)} on screen and the replay had {_name(replayed)}, "
        "and no line in the recording explains the difference."
    )


def _time(line: Mapping[str, Any], number: int) -> float:
    t = line.get("t")
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t):
        raise ReplayError(f'Line {number} has no usable time: "t" must be a number of seconds.')
    return float(t)


def _shown(line: Mapping[str, Any], number: int) -> Shown:
    """A show line as a slide change."""
    slide = line.get("slide")
    if not isinstance(slide, str) or not slide:
        raise ReplayError(f'Line {number} is a show line without a slide: "slide" must be a slide id.')
    cause = line.get("cause")
    rule = line.get("rule")
    return Shown(
        t=_time(line, number),
        slide=slide,
        cause=cause if isinstance(cause, str) else "",
        rule=rule if isinstance(rule, str) else "",
    )


def _deck_differs(recorded: Sequence[Any], now: Sequence[str]) -> str:
    """Why the slides of a recording are not the slides of the deck, as a sentence for an error."""
    known = {slide for slide in recorded if isinstance(slide, str)}
    gone = [slide for slide in recorded if isinstance(slide, str) and slide not in now]
    new = [slide for slide in now if slide not in known]
    if gone:
        detail = f"the recording has {', '.join(gone)}, which this deck does not have"
    elif new:
        detail = f"this deck has {', '.join(new)}, which the recording does not have"
    else:
        detail = "the slides are in another order"
    return (
        f"The recording was made with another deck ({detail}), so its answers do not fit this one. "
        "Replay it with the deck it was recorded with."
    )


def _settings_changed(recorded: Mapping[str, Any], settings: Settings) -> dict[str, tuple[Any, Any]]:
    """The settings that differ from the recorded ones. A setting the recording does not know is left out."""
    changed: dict[str, tuple[Any, Any]] = {}
    for section, values in settings_to_dict(settings).items():
        before = recorded.get(section)
        if not isinstance(before, Mapping):
            continue
        for name, value in values.items():
            if name in before and before[name] != value:
                changed[f"{section}.{name}"] = (before[name], value)
    return changed


def _in_rule_order(counts: Mapping[str, int]) -> dict[str, int]:
    """Counts by rule, in the order the rules are tried, so that two results print alike."""
    known = [rule for rule in RULE_IDS if rule in counts]
    other = sorted(rule for rule in counts if rule not in RULE_IDS)
    return {rule: counts[rule] for rule in (*known, *other)}


# ---------------------------------------------------------------------- the walk


class _Walk:
    """One walk through a recording: the rules being replayed and what has been found so far."""

    def __init__(self, deck: Deck, settings: Settings) -> None:
        self.deck = deck
        self.settings = settings
        self.rules: Rules | None = None
        self.begun = False
        """True once a line has been replayed. A meta line after that would start a second session."""
        self.replayed: list[Shown] = []
        self.ticks = 0
        self.decisions_changed = 0
        self.recorded_rules: Counter[str] = Counter()
        self.replayed_rules: Counter[str] = Counter()
        self.diverged_at: float | None = None
        self.divergence = ""
        self.settings_changed: dict[str, tuple[Any, Any]] | None = None
        self._read: AnswerReader | None = None
        self._steps: dict[str, Callable[[Mapping[str, Any], int], None]] = {
            "tick": self._tick,
            "key": self._key,
            "mode": self._mode,
            "pause": self._pause,
            "composed": self._composed,
            "show": self._show,
        }

    def step(self, line: Mapping[str, Any], number: int) -> None:
        """Replay one line. Lines of a kind that does not touch the rules are skipped."""
        kind = line.get("kind")
        if not isinstance(kind, str):
            return
        if kind == "meta":
            self._meta(line, number)
        elif kind in self._steps:
            self.begun = True
            self._steps[kind](line, number)

    def _started(self) -> Rules:
        """The rules, started on the deck's first slide when no meta line said where the session began."""
        if self.rules is None:
            self.rules = Rules(self.deck, self.settings, now=0.0)
        return self.rules

    def _stop(self, t: float, sentence: str) -> None:
        self.diverged_at = t
        self.divergence = sentence

    # ------------------------------------------------------------------ meta

    def _meta(self, line: Mapping[str, Any], number: int) -> None:
        if self.begun:
            raise ReplayError(
                f"Line {number} starts another session, and a replay covers one session. "
                "Split the file and replay each part on its own."
            )
        version = line.get("version")
        if version is not None and version != VERSION:
            shown = version if isinstance(version, int) else "an unknown version"
            raise ReplayError(f"The recording has the format version {shown}. This program replays version {VERSION}.")
        ids = [slide.id for slide in self.deck.slides]
        slides = line.get("slides")
        if isinstance(slides, (list, tuple)) and list(slides) != ids:
            raise ReplayError(_deck_differs(slides, ids))
        first = line.get("first")
        if isinstance(first, str) and first:
            if not self.deck.has_slide(first):
                raise ReplayError(f'The recording starts on the slide "{first}", which is not in this deck.')
            self.rules = Rules(self.deck, self.settings, on_screen=first, now=0.0)
        else:
            self.rules = Rules(self.deck, self.settings, now=0.0)
        recorded = line.get("settings")
        self.settings_changed = _settings_changed(recorded, self.settings) if isinstance(recorded, Mapping) else None

    # ------------------------------------------------------------------ ticks

    def _answers(self, line: Mapping[str, Any], number: int) -> TickAnswers:
        raw = line.get("answers")
        if raw is None:
            raw = {}
        if not isinstance(raw, Mapping):
            raise ReplayError(f'Line {number} is a tick whose "answers" are not an object of answers by question name.')
        if self._read is None:
            self._read = _answer_reader()
        try:
            return self._read(raw)
        except Exception as error:  # noqa: BLE001 - whatever the reader trips over, say which line it was
            raise ReplayError(
                f"The recorded answers on line {number} could not be read ({type(error).__name__})."
            ) from error

    def _tick(self, line: Mapping[str, Any], number: int) -> None:
        rules = self._started()
        t = _time(line, number)
        recorded = line.get("decision")
        if (
            not isinstance(recorded, Mapping)
            or not isinstance(recorded.get("action"), str)
            or not isinstance(recorded.get("rule"), str)
        ):
            raise ReplayError(
                f"Line {number} is a tick without a recorded decision, so there is nothing to compare the replay with."
            )
        action: str = recorded["action"]
        rule: str = recorded["rule"]
        target = recorded.get("target") if isinstance(recorded.get("target"), str) else None
        before = rules.on_screen

        if line.get("error") or rule == NO_ANSWER.id:
            decision = rules.no_answer(t)
        elif rule == STALE.id:
            # The presenter changed something while Jev was answering, and the director dropped the
            # answer. Reading it now would count evidence that the recorded session never counted.
            decision = rules.stale()
        else:
            asked_on = line.get("on_screen")
            if isinstance(asked_on, str) and asked_on != before:
                # These answers are about a slide the replay does not show. They must not be read.
                self._stop(t, _unexplained(t, asked_on, before))
                return
            decision = rules.tick(self._answers(line, number), t, settled=line.get("settled") is True)

        self.ticks += 1
        self.recorded_rules[rule] += 1
        self.replayed_rules[decision.rule] += 1
        if (decision.action, decision.rule, decision.target) != (action, rule, target):
            self.decisions_changed += 1

        recorded_move = target if action in _MOVES else None
        replayed_move = decision.target if decision.action in _MOVES else None
        if replayed_move is not None:
            self.replayed.append(Shown(t, replayed_move, "rule", decision.rule))
        if replayed_move != recorded_move:
            self._stop(
                t,
                f"At {_when(t)} {_did('the recording', before, action, recorded_move, rule)}, "
                f"but {_did('the replay', before, decision.action, replayed_move, decision.rule)}.",
            )

    # ------------------------------------------------- what the presenter did

    def _key(self, line: Mapping[str, Any], number: int) -> None:
        rules = self._started()
        t = _time(line, number)
        slide = line.get("slide")
        if not isinstance(slide, str) or not self.deck.has_slide(slide):
            shown = f'"{slide}"' if isinstance(slide, str) else "a slide without an id"
            raise ReplayError(f"Line {number} is a key press that moved to {shown}, which is not in this deck.")
        if rules.key(slide, t):
            self.replayed.append(Shown(t, slide, "key", ""))

    def _mode(self, line: Mapping[str, Any], number: int) -> None:
        rules = self._started()
        t = _time(line, number)
        mode = line.get("mode")
        if mode not in ("talk", "qa"):
            raise ReplayError(f'Line {number} is a mode line without a mode: "mode" must be "talk" or "qa".')
        back_to = rules.set_mode(mode, t)
        if back_to is not None:
            self.replayed.append(Shown(t, back_to, "sync", ""))

    def _pause(self, line: Mapping[str, Any], number: int) -> None:
        paused = line.get("paused")
        if not isinstance(paused, bool):
            raise ReplayError(f'Line {number} is a pause line that does not say which: "paused" must be true or false.')
        self._started().set_paused(paused)

    def _composed(self, line: Mapping[str, Any], number: int) -> None:
        rules = self._started()
        event = line.get("event")
        if event == "dismissed":
            # The quiet time after a dismissal runs from the moment the presenter said no.
            rules.dismiss_offer(_time(line, number))
        elif event == "expired":
            # A slide that ran out counts as dismissed from the moment the director dropped it.
            rules.expire_offer(_time(line, number))
        elif event == "accepted":
            self._accepted(rules, line, number)

    def _accepted(self, rules: Rules, line: Mapping[str, Any], number: int) -> None:
        t = _time(line, number)
        before = rules.on_screen
        waiting = rules.offer
        offer = rules.accept_offer(t)
        if offer is None:
            if waiting is None and _held_back(rules, line.get("offer")) and rules.ran_out():
                why = (
                    "in the replay that slide or one much like it had run out in the tray (compose.offer_ttl_s had "
                    "passed), and a slide that ran out stays out of the tray like a dismissed one "
                    "(compose.dismiss_quiet_s had not passed)"
                )
            elif waiting is None and _held_back(rules, line.get("offer")):
                why = (
                    "in the replay that slide was held out of the tray, because the presenter had dismissed "
                    "it or one much like it (compose.dismiss_quiet_s had not passed)"
                )
            elif waiting is None:
                why = 'in the replay no composed slide was waiting in the tray (rule "compose" had not offered one)'
            else:
                why = "in the replay that slide had already left the tray (compose.offer_ttl_s had passed)"
            self._stop(
                t,
                f"At {_when(t)} the recording showed a composed slide that the presenter accepted, "
                f"but {why}, so the replay stayed on {_name(before)}.",
            )
            return
        self.replayed.append(Shown(t, COMPOSED, "composed", ""))
        recorded = _recorded_offer(line.get("offer"))
        if recorded is not None and recorded != (offer.blocks, offer.layout, offer.headline):
            self._stop(
                t,
                f"At {_when(t)} the presenter accepted a composed slide: the recording showed "
                f"{_built_from(*recorded)}, but the replay showed "
                f'{_built_from(offer.blocks, offer.layout, offer.headline)} (rule "compose" built it differently).',
            )

    # ------------------------------------------------------------ show lines

    def _show(self, line: Mapping[str, Any], number: int) -> None:
        """A show line changes nothing: the replay makes its own slide changes. It is only checked."""
        rules = self._started()
        shown = _shown(line, number)
        if shown.slide != rules.on_screen:
            self._stop(shown.t, _unexplained(shown.t, shown.slide, rules.on_screen))


def _held_back(rules: Rules, data: Any) -> bool:
    """True when half or more of the recorded slide's blocks come from the slide the replay last saw dismissed or run out."""
    recorded = _recorded_offer(data)
    if recorded is None or not recorded[0]:
        return False
    dismissed = rules.dismissed()
    return 2 * sum(1 for block in recorded[0] if block in dismissed) >= len(recorded[0])


def _recorded_offer(data: Any) -> tuple[tuple[str, ...], str, str] | None:
    """What a recorded composed slide was built from, or None when the line does not say."""
    if not isinstance(data, Mapping):
        return None
    blocks, layout, headline = data.get("blocks"), data.get("layout"), data.get("headline")
    if not isinstance(blocks, (list, tuple)) or not isinstance(layout, str) or not isinstance(headline, str):
        return None
    return tuple(str(block) for block in blocks), layout, headline


def _is_simulated(line: Mapping[str, Any]) -> bool:
    kind = line.get("kind")
    return (kind == "meta" and line.get("jev") == "simulated") or (kind == "tick" and line.get("simulated") is True)


def replay_rules(lines: Sequence[Mapping[str, Any]], deck: Deck, settings: Settings) -> ReplayResult:
    """Run a recorded session through the rules again with `settings`, and compare.

    `lines` are the lines of one recording, as `director.recorder.read_recording` returns them.
    The rules start on the slide named by the meta line, or on the first slide of the deck when
    there is no meta line. The replay stops at the first moment it shows a different slide than
    the recording did (see the module text for why), and `diverged_at` and `divergence` say where
    and what.

    Raises `ReplayError`, a `ValueError`, when a line is not what the recorder writes, when the
    recording was made with another deck, or when the file holds more than one session.
    """
    rows = list(lines)
    recorded: list[Shown] = []
    simulated = False
    for number, line in enumerate(rows, start=1):
        if not isinstance(line, Mapping):
            raise ReplayError(f"Line {number} of the recording is not a JSON object.")
        if line.get("kind") == "show":
            recorded.append(_shown(line, number))
        simulated = simulated or _is_simulated(line)

    walk = _Walk(deck, settings)
    for number, line in enumerate(rows, start=1):
        walk.step(line, number)
        if walk.diverged_at is not None:
            break

    return ReplayResult(
        recorded=tuple(recorded),
        replayed=tuple(walk.replayed),
        ticks=walk.ticks,
        decisions_changed=walk.decisions_changed,
        diverged_at=walk.diverged_at,
        divergence=walk.divergence,
        recorded_rules=_in_rule_order(walk.recorded_rules),
        replayed_rules=_in_rule_order(walk.replayed_rules),
        simulated=simulated,
        settings_changed=walk.settings_changed,
    )


# --------------------------------------------------------------------- the report


def _wrap(text: str) -> str:
    return textwrap.fill(text, width=_WIDTH)


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def _table(title: str, header: tuple[str, ...], rows: Sequence[tuple[str, ...]], right: tuple[int, ...] = ()) -> str:
    """A small table of text columns under a title. Columns listed in `right` are aligned to the right."""
    widths = [max(len(row[column]) for row in (header, *rows)) for column in range(len(header))]

    def one(row: tuple[str, ...]) -> str:
        cells = [
            cell.rjust(widths[column]) if column in right else cell.ljust(widths[column])
            for column, cell in enumerate(row)
        ]
        return ("  " + "  ".join(cells)).rstrip()

    return "\n".join([title, one(header), *(one(row) for row in rows)])


def _cell(shown: Shown) -> str:
    cause = f"rule {shown.rule}" if shown.cause == "rule" and shown.rule else shown.cause
    return f"{shown.slide} ({cause})" if cause else shown.slide


def _slide_rows(result: ReplayResult) -> list[tuple[str, str, str]]:
    """The slide changes of the recording and of the replay side by side, in time order."""
    rows: list[tuple[str, str, str]] = []
    recorded, replayed = result.recorded, result.replayed
    i = j = 0
    while i < len(recorded) or j < len(replayed):
        left = recorded[i] if i < len(recorded) else None
        right = replayed[j] if j < len(replayed) else None
        if left is not None and right is not None and left.t == right.t:
            rows.append((f"{left.t:.1f} s", _cell(left), "same" if left == right else _cell(right)))
            i, j = i + 1, j + 1
        elif right is None or (left is not None and left.t < right.t):
            assert left is not None
            after_stop = result.diverged_at is not None and left.t > result.diverged_at
            rows.append((f"{left.t:.1f} s", _cell(left), "not replayed" if after_stop else "no change"))
            i += 1
        else:
            rows.append((f"{right.t:.1f} s", "no change", _cell(right)))
            j += 1
    return rows


def _settings_text(changed: Mapping[str, tuple[Any, Any]] | None) -> str:
    if changed is None:
        return "The recording does not say which settings it was made with."
    if not changed:
        return "The settings are the same as the ones the recording was made with."
    rows = [(name, f"{before} -> {now}") for name, (before, now) in changed.items()]
    return _table("Settings that differ from the recording:", ("setting", "recorded -> replayed"), rows)


def format_report(result: ReplayResult) -> str:
    """A replay result as plain text for a terminal.

    The text says how many ticks were replayed and how many decisions changed, which settings
    differ from the recorded ones, where and why the replay stopped when it diverged, and lists
    the slide changes of the recording and the replay side by side.
    """
    parts: list[str] = ["Rules replay"]
    if result.simulated:
        parts.append(
            _wrap(
                "The answers in this recording are simulated. They are not Jev's answers, so this replay "
                "says little about how these settings would do with Jev."
            )
        )
    parts.append(_settings_text(result.settings_changed))

    diverged = result.diverged_at is not None
    changed = result.decisions_changed
    if result.ticks == 0:
        nothing = "No tick was replayed." if diverged else "The recording has no ticks, so there was nothing to replay."
        parts.append(nothing)
    else:
        if changed:
            outcome = f"{_count(changed, 'decision', 'decisions')} came out differently from the recording."
        else:
            outcome = "Every decision came out the same as in the recording."
        parts.append(f"{_count(result.ticks, 'tick was', 'ticks were')} replayed. {outcome}")

    if diverged:
        assert result.diverged_at is not None
        parts.append(
            _wrap(
                f"The replay stopped at {_when(result.diverged_at)}, where it first showed a different slide "
                "than the recording."
            )
            + ("\n" + _wrap(result.divergence) if result.divergence else "")
        )
        parts.append(
            _wrap(
                "The rest of the recording was not replayed. Every later answer in it is about the slide "
                "the recording had on screen, and the replay no longer shows that slide. To see the rest of "
                "the talk with these settings, the questions have to be asked again about the recorded speech. "
                "This replay does not do that."
            )
        )
    elif result.ticks and changed:
        parts.append(
            _wrap(
                "The slides on screen stayed the same as in the recording: the decisions that differ "
                "did not change a slide."
            )
        )
    elif result.ticks:
        parts.append("The replay showed the same slides as the recording, from the first tick to the last.")

    if result.settings_changed is not None and not result.settings_changed and (changed or diverged):
        parts.append(
            _wrap(
                "With the same settings every decision should come out the same. A difference means that "
                "something else has changed since the recording was made, for example the rules or the deck."
            )
        )

    slide_rows = _slide_rows(result)
    if slide_rows:
        parts.append(_table("Slide changes:", ("time", "recording", "replay"), slide_rows, right=(0,)))

    rules = _in_rule_order({**result.recorded_rules, **result.replayed_rules})
    if rules:
        rule_rows = [
            (rule, str(result.recorded_rules.get(rule, 0)), str(result.replayed_rules.get(rule, 0))) for rule in rules
        ]
        parts.append(
            _table(
                "How often each rule decided, over the ticks that were replayed:",
                ("rule", "recording", "replay"),
                rule_rows,
                right=(1, 2),
            )
        )
    return "\n\n".join(parts)
