"""The rules: plain code that turns Jev's numbers into at most one slide change per tick.

Jev answers questions and never acts. Everything that changes what the audience sees
is decided here, from the numbers in a `TickAnswers` and the settings in `config.py`.

How a tick is decided
---------------------
1. Evidence is updated on every tick, whatever is decided afterwards:
   - A talking point whose coverage reaches `covered_at` is marked covered, unless Jev
     gives the lowest level, "Not mentioned at all", a probability of one half or more (see
     `NOT_MENTIONED_WINS`). A point without that probability follows its coverage alone.
     A covered point stays covered for the rest of the session.
   - Each slide other than the one on screen has a count of ticks in a row on which Jev
     said the presenter had started on it. The bar is `next_started` for the next slide in
     the script (talk mode) and `other_started` for every other slide. A tick below the bar,
     or a tick on which the slide was not asked about, sets its count back to zero.
   - When Jev says the presenter is still on the current slide's topic (`still_on_topic` at
     or above its threshold), every slide's count goes back to zero.
   - In Q&A mode each block has the same kind of count, for `about` at or above `block_about`.
2. The rules in `RULES` are tried from the top. The first one that matches decides.
3. Staying is the default. A rule changes the slide only on positive evidence, and a missing
   answer is never evidence.

A request to Jev that failed or timed out is not a tick. Call `no_answer`: it stays, and it
sets every count back to zero, because "in a row" has to mean answers in a row.

Every slide change, whoever caused it, sets the counts back to zero and removes a composed
slide that was waiting in the tray.

Three things only the presenter does
------------------------------------
- Going back. In talk mode a rule never moves the deck to an earlier slide. A presenter who
  recaps says the words of earlier slides again, and that must not turn the deck back: the
  arrow key does that.
- Skipping far ahead. In talk mode a rule jumps at most `other_reach` slides ahead. An opening
  that says what the talk will cover names many later slides, and a jump across half the deck
  is the worst mistake the deck can make, because no rule takes it back.
  A slide no rule can go to still counts as a rival when another slide wants to lead. In Q&A
  mode a rule may go to any slide.
- Saying no. A composed slide the presenter dismissed is not offered again for
  `dismiss_quiet_s`, and neither is one that takes half or more of its blocks from it:
  otherwise it would be back in the tray on the next tick, because the same blocks still match.
  A slide that waited in the tray for `offer_ttl_s` without being accepted counts as dismissed
  at that moment, for the same reason: without that the tray would empty and fill again with
  the same slide and a fresh countdown for as long as the blocks match.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Sequence

from .config import Settings
from .types import Block, ChoiceRead, ComposedOffer, Decision, Deck, Layout, Mode, Slide, TickAnswers, TrayItem

COMPOSED = "composed"
"""The id reported as on screen while a composed slide is shown. No slide in a deck may use it."""

NOT_MENTIONED_WINS = 0.5
"""A talking point is not marked covered while "Not mentioned at all", the lowest level of its
Score, has this probability or more.

Coverage is the mean of the Score's levels, the reading TypeSafe's Intelliprompter cookbook uses.
A mean can be carried past `covered_at` by a smaller chance of a high level: 0.6 on "Not mentioned
at all" and 0.4 on the top level give a mean of 1.6 of 4. This is the case of TypeSafe's pattern
"Routing by confidence" (docs.typesafe.ai/patterns/confidence-routing.md, read 2026-11-25): before
code routes on a Score, it looks at how the probability is spread over the levels, and it adds up
the levels on the side that matters. Here that side is the one lowest level. The mean is not
trusted against an answer that is at least as likely as all the others together, and one half is
that point by definition. It is not a threshold to tune, so it is not in the settings."""

_NEVER = float("-inf")


@dataclass(frozen=True)
class Rule:
    """One rule, for the README, the overlay and the tests. The logic itself is in `Rules._decide`."""

    id: str
    modes: tuple[Mode, ...]
    summary: str


RULES: tuple[Rule, ...] = (
    Rule("paused", ("talk", "qa"), "The presenter paused the director: stay."),
    Rule("manual_hold", ("talk", "qa"), "A slide key was pressed less than manual_hold_s ago: stay."),
    Rule("cooldown", ("talk", "qa"), "The slide changed less than cooldown_s ago: stay."),
    Rule(
        "handoff",
        ("talk",),
        "handing_off and the next slide's started are both at or above handoff: advance on this tick.",
    ),
    Rule("min_on_screen", ("talk", "qa"), "The slide has been up for less than min_on_screen_s: stay."),
    Rule(
        "asked_next",
        ("talk",),
        "asks_next is at or above asked_next and the presenter is not only previewing: advance, "
        "even when nothing of the next slide has been said yet.",
    ),
    Rule("still_on_topic", ("talk", "qa"), "still_on_topic is at or above its threshold: stay."),
    Rule(
        "next_started",
        ("talk",),
        "The next slide's started was at or above next_started on next_ticks ticks in a row, "
        "and the presenter is not only previewing: advance.",
    ),
    Rule(
        "finished",
        ("talk",),
        "Every must-say point of the slide is covered, the next slide's started is at or above "
        "finished_next_started, and the presenter is not only previewing: advance.",
    ),
    Rule(
        "other_started",
        ("talk", "qa"),
        "Another slide's started was at or above other_started on other_ticks ticks in a row, it is "
        "other_lead ahead of every other slide, and the presenter is not only previewing: jump. "
        "In talk mode only to a later slide, at most other_reach slides ahead. In Q&A mode, on the "
        "settled tick after the question ended (tick.qa_settle_s), one tick at the bar is enough.",
    ),
    Rule(
        "compose",
        ("qa",),
        "No slide's started is above no_slide_above and at least blocks_min blocks were at or above "
        "block_about on block_ticks ticks in a row (one tick on the settled tick after the question ended): "
        "put a composed slide in the tray, unless the "
        "presenter dismissed that slide or one much like it, or let it run out in the tray, within "
        "dismiss_quiet_s.",
    ),
    Rule("stay", ("talk", "qa"), "Nothing is clear enough to change the slide: stay."),
)
"""The rules in the order they are tried. The first match decides."""

NO_ANSWER = Rule("no_answer", ("talk", "qa"), "The request to Jev failed or timed out: stay and start counting again.")
"""Not part of the order above: it applies when there are no answers to try the rules on."""

STALE = Rule(
    "stale",
    ("talk", "qa"),
    "The presenter changed the slide, the mode or paused while Jev was answering: the answer is dropped.",
)
"""Not part of the order above either: the answers are about a situation that is gone, so they are never read."""

RULE_IDS: tuple[str, ...] = tuple(rule.id for rule in RULES) + (NO_ANSWER.id, STALE.id)


def offer_title(deck: Deck, offer: ComposedOffer) -> str:
    """The headline a composed slide is shown with: the prepared headline Jev picked, or the label of its first block."""
    for headline in deck.headlines:
        if headline.id == offer.headline:
            return headline.text
    return deck.block(offer.blocks[0]).label if offer.blocks else ""


def _same_blocks(a: ComposedOffer | None, b: ComposedOffer | None) -> bool:
    """True when both slides are made of the same blocks, in whatever order."""
    return a is not None and b is not None and frozenset(a.blocks) == frozenset(b.blocks)


def _same_slide(a: ComposedOffer | None, b: ComposedOffer | None) -> bool:
    """True when both are the same composed slide: the same blocks, layout and headline.

    The order of the blocks does not count. It is the order of this tick's probabilities, and two
    blocks that match about equally well change places from one tick to the next.
    """
    return _same_blocks(a, b) and a is not None and b is not None and (a.layout, a.headline) == (b.layout, b.headline)


class Rules:
    """The rules and the little they remember between ticks.

    One instance lives for one session. `tick` is the only method that reads Jev's answers.
    The other methods record what the presenter did: `key`, `accept_offer`, `dismiss_offer`,
    `set_mode` and `set_paused`. All times are director clock seconds.
    """

    def __init__(
        self,
        deck: Deck,
        settings: Settings,
        *,
        on_screen: str | None = None,
        now: float = 0.0,
        mode: Mode = "talk",
    ) -> None:
        if not deck.slides:
            raise ValueError("the deck has no slides")
        if deck.has_slide(COMPOSED):
            raise ValueError(f'a deck slide may not use the id "{COMPOSED}"')
        start = deck.slides[0].id if on_screen is None else on_screen
        if not deck.has_slide(start):
            raise KeyError(start)
        self.deck = deck
        self.settings = settings
        self.mode: Mode = mode
        self._settled = False
        """True only while `tick` decides on a settled Q&A tick."""
        self.paused = False
        self.on_screen: str = start
        """The slide on screen: a deck slide id, or `COMPOSED`."""
        self.return_to: str = start
        """The last deck slide shown. Leaving a composed slide without a target goes back here."""
        self.shown_at: float = now
        self.changed_at: float = _NEVER
        self.hold_until: float = _NEVER
        self.covered: set[str] = set()
        """Ids of talking points that have been covered. A point never leaves this set."""
        self.offer: ComposedOffer | None = None
        """A composed slide waiting in the tray."""
        self.showing: ComposedOffer | None = None
        """The composed slide on screen, when `on_screen` is `COMPOSED`."""
        self._streak: dict[str, int] = {}
        self._block_streak: dict[str, int] = {}
        self._point_ids = {point.id for slide in deck.slides for point in slide.points}
        self._dismissed: frozenset[str] = frozenset()
        self._dismissed_at: float | None = None
        self._ran_out = False  # the remembered slide was not dismissed by a key: it ran out in the tray

    # ------------------------------------------------------------------ reading

    def streak(self, slide_id: str) -> int:
        """Ticks in a row on which Jev said the presenter had started on this slide."""
        return self._streak.get(slide_id, 0)

    def streaks(self) -> dict[str, int]:
        return dict(self._streak)

    def block_streak(self, block_id: str) -> int:
        return self._block_streak.get(block_id, 0)

    def finished(self, slide_id: str) -> bool:
        """True when the slide has at least one must-say point and all of them are covered."""
        if not self.deck.has_slide(slide_id):
            return False
        must = [point.id for point in self.deck.slide(slide_id).points if point.must]
        return bool(must) and all(point_id in self.covered for point_id in must)

    def dismissed(self) -> frozenset[str]:
        """The blocks of the composed slide the presenter last dismissed or let run out in the tray.

        Empty when there was none, and again once a tick or a failed request has found the
        quiet time over.
        """
        return self._dismissed

    def ran_out(self) -> bool:
        """True when the slide in `dismissed()` was not dismissed with a key but ran out in the tray."""
        return bool(self._dismissed) and self._ran_out

    def quiet_since(self) -> float | None:
        """When the quiet time of the slide in `dismissed()` began. None when no slide is remembered,
        and for a dismissal that came without a time until the next tick gives it one."""
        return self._dismissed_at if self._dismissed else None

    def hold_left(self, now: float) -> float:
        """Seconds until automatic changes resume after a key press. Zero when there is no hold."""
        return max(0.0, self.hold_until - now)

    def next_slide(self) -> Slide | None:
        """The next slide in the script. None in Q&A mode, on the last slide and on a composed slide."""
        if self.mode != "talk" or self.on_screen == COMPOSED:
            return None
        return self.deck.next_of(self.on_screen)

    def tray(self, answers: TickAnswers | None = None) -> tuple[TrayItem, ...]:
        """The ready options, in the order the tray shows them.

        Talk mode: the slide on screen, the next slide in the script and the leading other slide.
        Q&A mode: the slide on screen and the two leading other slides. A composed slide that is
        waiting comes last.
        """
        started = dict(answers.started) if answers is not None else {}
        if self.on_screen == COMPOSED:
            title = offer_title(self.deck, self.showing) if self.showing is not None else ""
        else:
            title = self.deck.slide(self.on_screen).title
        items = [TrayItem("current", self.on_screen, title, answers.still_on_topic if answers is not None else None)]
        skip = {self.on_screen}
        nxt = self.next_slide()
        if nxt is not None:
            items.append(TrayItem("next", nxt.id, nxt.title, started.get(nxt.id)))
            skip.add(nxt.id)
        others = [(started[s.id], s) for s in self.deck.slides if s.id not in skip and s.id in started]
        others.sort(key=lambda pair: (-pair[0], pair[1].index))
        for p, slide in others[: 3 - len(items)]:
            items.append(TrayItem("other", slide.id, slide.title, p))
        if self.offer is not None:
            items.append(TrayItem("composed", COMPOSED, offer_title(self.deck, self.offer), None))
        return tuple(items)

    def view(self, now: float) -> dict[str, Any]:
        """What the rules remember, as plain JSON, for the stage page and the recorder."""
        return {
            "on_screen": self.on_screen,
            "mode": self.mode,
            "paused": self.paused,
            "hold_s": round(self.hold_left(now), 3),
            "on_screen_s": round(max(0.0, now - self.shown_at), 3),
            "streaks": dict(self._streak),
            "block_streaks": dict(self._block_streak),
            "covered": sorted(self.covered),
            "finished": self.finished(self.on_screen),
            "offer": self.offer is not None,
        }

    # ------------------------------------------------------- what the presenter did

    def key(self, slide_id: str, now: float) -> bool:
        """The presenter moved to `slide_id` with a key. Returns True when the slide changed.

        Automatic changes are held for `manual_hold_s` either way: a key press means the
        presenter is steering.
        """
        if not self.deck.has_slide(slide_id):
            raise KeyError(slide_id)
        changed = slide_id != self.on_screen
        if changed:
            self._show(slide_id, now)
        self._streak.clear()
        self._block_streak.clear()
        self.hold_until = now + self.settings.timers.manual_hold_s
        return changed

    def accept_offer(self, now: float) -> ComposedOffer | None:
        """The presenter accepted the composed slide in the tray. Returns it, or None when nothing is waiting."""
        self.expire_offer(now)
        offer = self.offer
        if offer is None:
            return None
        self._show(COMPOSED, now)
        self.showing = offer
        self.hold_until = now + self.settings.timers.manual_hold_s
        return offer

    def dismiss_offer(self, now: float | None = None) -> bool:
        """The presenter dismissed the composed slide in the tray. Returns True when one was waiting.

        That slide, and any slide that takes half or more of its blocks from it, stays out of the
        tray for `dismiss_quiet_s`. The time runs from `now`, or from the next tick when the
        dismissal came without a time. A later dismissal replaces an earlier one.
        """
        offer = self.offer
        if offer is None:
            return False
        self.offer = None
        self._dismissed = frozenset(offer.blocks)
        self._dismissed_at = now
        self._ran_out = False
        return True

    def expire_offer(self, now: float) -> bool:
        """Drop a waiting composed slide that is older than `offer_ttl_s`. Returns True when one was dropped.

        A slide that ran out counts as dismissed from `now`: it, and any slide that takes half or
        more of its blocks from it, stays out of the tray for `dismiss_quiet_s`. The same blocks
        still match on the next tick, so without this the slide would be back at once with a
        fresh countdown, and `offer_ttl_s` would only make the tray flicker.
        """
        offer = self.offer
        if offer is None or now - offer.made_at <= self.settings.compose.offer_ttl_s:
            return False
        self.offer = None
        self._dismissed = frozenset(offer.blocks)
        self._dismissed_at = now
        self._ran_out = True
        return True

    def set_mode(self, mode: Mode, now: float) -> str | None:
        """Switch between talk and Q&A mode. Returns a slide id when the page has to show another slide.

        Leaving Q&A mode while a composed slide is on screen goes back to the last deck slide.
        """
        if mode not in ("talk", "qa"):
            raise ValueError(f"unknown mode {mode!r}")
        if mode == self.mode:
            return None
        self.mode = mode
        self._streak.clear()
        self._block_streak.clear()
        self.offer = None
        if mode == "talk" and self.on_screen == COMPOSED:
            self._show(self.return_to, now)
            return self.return_to
        return None

    def set_paused(self, paused: bool) -> None:
        """Pause or resume. Counts start again from zero after a pause."""
        if paused != self.paused:
            self.paused = paused
            self._streak.clear()
            self._block_streak.clear()

    # ----------------------------------------------------------------- the tick

    def no_answer(self, now: float) -> Decision:
        """The request to Jev failed or timed out. Stay, and start counting again."""
        self.expire_offer(now)
        self._age_dismissal(now)
        self._streak.clear()
        self._block_streak.clear()
        return Decision("stay", NO_ANSWER.id, "No answer from Jev on this tick, so nothing changes.")

    def stale(self) -> Decision:
        """Answers arrived for a situation that is gone (the presenter changed the slide, the mode
        or paused while Jev was answering). They are not evidence: nothing is counted and nothing changes."""
        return Decision("stay", STALE.id, "You changed something while Jev was answering, so that answer was dropped.")

    def tick(self, answers: TickAnswers, now: float, *, settled: bool = False) -> Decision:
        """Read one set of answers and decide. The decision is already applied when this returns.

        `settled` marks the Q&A tick asked after the words stopped coming (`tick.qa_settle_s`): the
        answers are about the whole question, so in Q&A mode one tick at the bar is enough for a jump
        and for a composed slide. Every other condition still holds. In talk mode it changes nothing.
        """
        self.expire_offer(now)
        self._age_dismissal(now)
        self._update_evidence(answers)
        self._settled = settled and self.mode == "qa"
        try:
            decision = self._decide(answers, now)
        finally:
            self._settled = False
        if decision.action in ("advance", "jump") and decision.target is not None:
            self._show(decision.target, now)
        elif decision.action == "offer_composed" and decision.offer is not None:
            self.offer = decision.offer
        return decision

    # ---------------------------------------------------------------- internals

    def _age_dismissal(self, now: float) -> None:
        """Start the quiet time of a dismissal that came without a time, and forget one whose quiet time is over."""
        if not self._dismissed:
            return
        if self._dismissed_at is None:
            self._dismissed_at = now
        elif now - self._dismissed_at > self.settings.compose.dismiss_quiet_s:
            self._dismissed = frozenset()
            self._dismissed_at = None
            self._ran_out = False

    def _like_dismissed(self, offer: ComposedOffer) -> bool:
        """True when half or more of the slide's blocks come from the slide that was dismissed or ran out."""
        if not self._dismissed or not offer.blocks:
            return False
        shared = sum(1 for block_id in offer.blocks if block_id in self._dismissed)
        return 2 * shared >= len(offer.blocks)

    def _show(self, slide_id: str, now: float) -> None:
        self.on_screen = slide_id
        self.shown_at = now
        self.changed_at = now
        self.offer = None
        self.showing = None
        self._streak.clear()
        self._block_streak.clear()
        if slide_id != COMPOSED:
            self.return_to = slide_id

    def _update_evidence(self, a: TickAnswers) -> None:
        t = self.settings.thresholds
        for point_id, coverage in a.covered.items():
            if point_id not in self._point_ids or coverage < t.covered_at:
                continue
            if a.not_mentioned.get(point_id, 0.0) >= NOT_MENTIONED_WINS:
                continue
            self.covered.add(point_id)

        if a.still_on_topic is not None and a.still_on_topic >= t.still_on_topic:
            self._streak.clear()
        else:
            nxt = self.next_slide()
            counts: dict[str, int] = {}
            for slide in self.deck.slides:
                if slide.id == self.on_screen:
                    continue
                p = a.started.get(slide.id)
                bar = t.next_started if nxt is not None and slide.id == nxt.id else t.other_started
                if p is not None and p >= bar:
                    counts[slide.id] = self._streak.get(slide.id, 0) + 1
            self._streak = counts

        if self.mode == "qa":
            block_counts: dict[str, int] = {}
            for block in self.deck.blocks:
                p = a.blocks.get(block.id)
                if p is not None and p >= t.block_about:
                    block_counts[block.id] = self._block_streak.get(block.id, 0) + 1
            self._block_streak = block_counts
        else:
            self._block_streak.clear()

    def _decide(self, a: TickAnswers, now: float) -> Decision:
        t = self.settings.thresholds
        timers = self.settings.timers

        if self.paused:
            return Decision("stay", "paused", "Paused. Nothing changes until you resume.")

        if now < self.hold_until:
            left = self.hold_until - now
            return Decision(
                "stay",
                "manual_hold",
                f"You pressed a key. Automatic changes resume in {left:.0f} s.",
                evidence={"seconds_left": round(left, 2)},
            )

        since_change = now - self.changed_at
        if since_change < timers.cooldown_s:
            left = timers.cooldown_s - since_change
            return Decision(
                "stay",
                "cooldown",
                f"The slide just changed. Nothing changes for another {left:.0f} s.",
                evidence={"seconds_left": round(left, 2)},
            )

        nxt = self.next_slide()
        p_next = a.started.get(nxt.id) if nxt is not None else None
        previewing = a.only_previewing is not None and a.only_previewing >= t.yes_above

        if nxt is not None and p_next is not None and a.handing_off is not None:
            if a.handing_off >= t.handoff and p_next >= t.handoff:
                return Decision(
                    "advance",
                    "handoff",
                    f'You handed off to the next slide, "{nxt.title}".',
                    target=nxt.id,
                    evidence={"handing_off": a.handing_off, "next_started": p_next},
                )

        on_screen_for = now - self.shown_at
        if on_screen_for < timers.min_on_screen_s:
            left = timers.min_on_screen_s - on_screen_for
            return Decision(
                "stay",
                "min_on_screen",
                f"This slide has only been up for {on_screen_for:.0f} s. It stays for another {left:.0f} s.",
                evidence={"seconds_left": round(left, 2)},
            )

        if nxt is not None and p_next is not None and not previewing:
            if a.asks_next is not None and a.asks_next >= t.asked_next:
                return Decision(
                    "advance",
                    "asked_next",
                    f'You asked for the next slide, "{nxt.title}".',
                    target=nxt.id,
                    evidence={"asks_next": a.asks_next, "next_started": p_next},
                )

        if a.still_on_topic is not None and a.still_on_topic >= t.still_on_topic:
            return Decision(
                "stay",
                "still_on_topic",
                "You are still on this slide's topic.",
                evidence={"still_on_topic": a.still_on_topic},
            )

        if nxt is not None and p_next is not None and not previewing:
            ticks = self.streak(nxt.id)
            if ticks >= t.next_ticks:
                return Decision(
                    "advance",
                    "next_started",
                    f'You started on the next slide, "{nxt.title}", on {ticks} ticks in a row.',
                    target=nxt.id,
                    evidence={"next_started": p_next, "ticks": float(ticks)},
                )
            if self.finished(self.on_screen) and p_next >= t.finished_next_started:
                return Decision(
                    "advance",
                    "finished",
                    f'Every must-say point of this slide is covered and you are moving to "{nxt.title}".',
                    target=nxt.id,
                    evidence={"next_started": p_next},
                )

        jump = None if previewing else self._leader(a, nxt)
        if jump is not None:
            slide, p, runner_up = jump
            return Decision(
                "jump",
                "other_started",
                f'The question is about "{slide.title}", on the finished question.'
                if self._settled
                else f'You are talking about "{slide.title}", on {self.streak(slide.id)} ticks in a row.',
                target=slide.id,
                evidence={"started": p, "ticks": float(self.streak(slide.id)), "runner_up": runner_up},
            )

        if self.mode == "qa":
            composed = self._compose(a, now)
            if composed is not None:
                return composed

        return Decision("stay", "stay", "Nothing is clear enough to change the slide.")

    def _leader(self, a: TickAnswers, nxt: Slide | None) -> tuple[Slide, float, float] | None:
        """The slide to jump to, with its probability and the runner-up's, or None."""
        t = self.settings.thresholds
        asked = [
            (a.started[slide.id], slide)
            for slide in self.deck.slides
            if slide.id != self.on_screen and slide.id in a.started
        ]
        # Going back and skipping far ahead are the presenter's keys. A slide out of reach stays in
        # `asked`, so it still counts as a rival.
        if self.mode == "talk" and self.on_screen != COMPOSED:
            here = self.deck.slide(self.on_screen).index
            farthest = here + t.other_reach
        else:
            here, farthest = -1, len(self.deck.slides)
        candidates = [
            (p, slide)
            for p, slide in asked
            if (nxt is None or slide.id != nxt.id)
            and here < slide.index <= farthest
            and p >= t.other_started
            and self.streak(slide.id) >= (1 if self._settled else t.other_ticks)
        ]
        if not candidates:
            return None
        p, best = min(candidates, key=lambda pair: (-pair[0], pair[1].index))
        runner_up = max((q for q, slide in asked if slide.id != best.id), default=0.0)
        if p - runner_up < t.other_lead:
            return None
        return best, p, runner_up

    def _compose(self, a: TickAnswers, now: float) -> Decision | None:
        t = self.settings.thresholds
        top_slide = max((p for slide_id, p in a.started.items() if slide_id != self.on_screen), default=0.0)
        if top_slide > t.no_slide_above:
            return None
        ready = [
            (a.blocks[block.id], index, block)
            for index, block in enumerate(self.deck.blocks)
            if block.id in a.blocks and self.block_streak(block.id) >= (1 if self._settled else t.block_ticks)
        ]
        if len(ready) < t.blocks_min:
            return None
        ready.sort(key=lambda item: (-item[0], item[1]))
        offer = self._build_offer([block for _, _, block in ready], a, now)
        if offer is None or _same_slide(offer, self.offer) or _same_slide(offer, self.showing):
            return None
        if _same_blocks(offer, self.offer):
            # The blocks that are waiting, under another headline or in another layout. They keep
            # their order and the time they have waited, so `offer_ttl_s` counts from the first offer.
            assert self.offer is not None
            offer = replace(offer, blocks=self.offer.blocks, made_at=self.offer.made_at)
        if self._like_dismissed(offer):
            how = "that composed slide ran out in the tray" if self.ran_out() else "you dismissed that composed slide"
            # The evidence tells this stay apart from a plain one, for a report or a recording.
            return Decision(
                "stay",
                "stay",
                f"Prepared blocks fit what was just said, but {how} a moment ago, so it stays out of the tray.",
                evidence={"blocks": float(len(offer.blocks)), "top_slide": top_slide, "held_back": 1.0},
            )
        return Decision(
            "offer_composed",
            "compose",
            f"No slide fits what was just said, but {len(offer.blocks)} prepared blocks do. "
            "A composed slide is waiting in the tray.",
            evidence={"blocks": float(len(offer.blocks)), "top_slide": top_slide},
            offer=offer,
        )

    def _readable(self, choice: ChoiceRead | None) -> bool:
        """A Choice always picks something. Read it only when its companion Noul and its own probability are high."""
        fits = self.settings.thresholds.fits
        return choice is not None and choice.fits is not None and choice.fits >= fits and choice.probability >= fits

    def _build_offer(self, ranked: Sequence[Block], a: TickAnswers, now: float) -> ComposedOffer | None:
        """Pick a layout, the blocks it takes and a headline. `ranked` is best first."""
        t = self.settings.thresholds
        cap = self.settings.compose.max_blocks

        def take(layout: Layout) -> tuple[str, ...] | None:
            """The blocks this layout would show, or None when it cannot show the best-matching ones."""
            accepted = [block.id for block in ranked if not layout.kinds or block.kind in layout.kinds]
            accepted = accepted[: min(layout.max_blocks, cap)]
            if len(accepted) < max(layout.min_blocks, t.blocks_min):
                return None
            # A layout takes the best blocks or none. One that only takes some kinds of block would
            # otherwise leave out a block that matches better than the ones it shows, and the slide
            # would answer with what fits the layout instead of what fits the question.
            if accepted != [block.id for block in ranked[: len(accepted)]]:
                return None
            return tuple(accepted)

        chosen: tuple[Layout, tuple[str, ...]] | None = None
        if self._readable(a.layout):
            assert a.layout is not None
            for layout in self.deck.layouts:
                if layout.id == a.layout.choice:
                    blocks = take(layout)
                    if blocks is not None:
                        chosen = (layout, blocks)
                    break
        if chosen is None:
            for layout in self.deck.layouts:
                blocks = take(layout)
                if blocks is not None:
                    chosen = (layout, blocks)
                    break
        if chosen is None:
            return None

        headline = ""
        if self._readable(a.headline):
            assert a.headline is not None
            if any(h.id == a.headline.choice for h in self.deck.headlines):
                headline = a.headline.choice
        return ComposedOffer(blocks=chosen[1], layout=chosen[0].id, headline=headline, made_at=now)
