"""The tick loop: the one place where the transcript, Jev and the rules meet.

One tick is:

1. Take the rolling window of what was just said.
2. Build one small JSON state and the full set of typed questions (`director.questions`).
3. Send them to Jev in ONE request. That is the speculative fan-out: the request asks
   about every slide the deck might need, and most of the answers are never used.
4. Hand the numbers to the rules (`director.rules`), which decide. Staying is the default.
5. Tell the stage page, and write everything to the recording.

A tick starts when the transcript has changed and no request is in progress, the same
trigger TypeSafe's Intelliprompter cookbook describes. Requests never overlap, and they are
never closer together than `tick.floor_s`. One request at a time is the contract with Jev's
rate limit, and it holds for direct calls of `tick_once` too: a call made while another tick
is in progress returns None at once, without asking (the words it would have asked about are
still new, so the next tick asks about them).

`stop` ends `run` whenever it is called: before `run` has started (then `run` returns at
once), while it waits or sleeps (it wakes up), or while a request is in flight (it returns
when that tick is done, which `tick.timeout_s` bounds). A director runs once: after `stop`,
`run` returns at once.

The loop has to survive anything during a talk. A failed request means "stay". An answer
that arrives after the presenter changed the slide is dropped. After several failures in a
row the page is told to show manual mode, and the loop keeps trying.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import replace
from typing import Any, Awaitable, Callable, Mapping

from . import protocol
from .clock import RealClock
from .composer import render_offer
from .config import Settings
from .questions import build_questions, build_state, read_answers
from .recorder import Recorder
from .rules import COMPOSED, STALE, Rules, offer_title
from .types import (
    Clock,
    ComposedOffer,
    Decision,
    Deck,
    JevClient,
    JevError,
    Mode,
    TickAnswers,
    TickRecord,
    TranscriptEvent,
)
from .window import Window

log = logging.getLogger("director")

Send = Callable[[dict[str, Any]], Awaitable[None]]
"""Delivers one message to every connected page."""

IDLE_S = 0.5
"""How long the loop sleeps when there is nothing to ask, before it looks again."""


async def _send_nothing(message: dict[str, Any]) -> None:
    return None


class Director:
    """Runs the talk: holds the window and the rules, asks Jev, and tells the page what to show."""

    def __init__(
        self,
        deck: Deck,
        settings: Settings,
        jev: JevClient,
        *,
        clock: Clock | None = None,
        recorder: Recorder | None = None,
        send: Send | None = None,
    ) -> None:
        self.deck = deck
        self.settings = settings
        self.jev = jev
        self.clock: Clock = clock if clock is not None else RealClock()
        self.recorder = recorder if recorder is not None else Recorder(None)
        self.send: Send = send if send is not None else _send_nothing
        self.window = Window(settings.window, deck.fixes)
        self.rules = Rules(deck, settings, now=self.clock.now())
        self.instance: str = secrets.token_hex(8)
        """A name for this run of the director, sent in every hello. A director that is started
        again has another one, so a page can tell a restart from a connection that only dropped."""

        self.ticks = 0
        """Ticks that got an answer from Jev."""
        self.failed = 0
        """Requests that failed or timed out."""
        self.input_tokens = 0
        self.manual = False
        """True after `errors_before_manual` failures in a row, until a request succeeds again."""
        self.answered_by: list[str] = []
        """The models that answered so far, as the responses named them, in the order they first did.
        Normally one name. It is the name to put into the settings before the talk, because the
        name that is asked for can be an alias. Two names mean the alias moved during the run.
        Empty until an answer names its model, and always empty with simulated answers."""

        self._n = 0
        self._asked_version = -1
        self._settled_version = -1  # the window version the last settled Q&A tick asked about
        self._words_at = float("-inf")  # when the words held last changed because of speech
        self._errors_in_row = 0
        self._last_request_at = float("-inf")
        self._backoff_until = float("-inf")
        self._epoch = 0  # goes up whenever the presenter changes what a pending answer would be about
        self._offer_sent: ComposedOffer | None = None
        self._last_tick: dict[str, Any] | None = None
        self._changed = asyncio.Event()
        self._stopped = asyncio.Event()  # set once by stop() and never cleared, so no stop is ever lost
        self._ticking = False  # a tick is in progress; a second one does not start

    # ------------------------------------------------------------ what a page gets

    @property
    def model(self) -> str:
        """The model that is asked for, or "simulated". `answered_by` has the models that answered."""
        return "simulated" if self.jev.simulated else self.settings.jev.model

    def hello_messages(self) -> list[dict[str, Any]]:
        """Everything a page needs when it connects, in the order it should be applied."""
        now = self.clock.now()
        messages = [
            protocol.hello(
                deck=self.deck,
                settings=self.settings,
                on_screen=self.rules.on_screen,
                mode=self.rules.mode,
                paused=self.rules.paused,
                simulated=self.jev.simulated,
                model=self.model,
                instance=self.instance,
                deck_slide=self.rules.return_to,
            ),
            protocol.show(slide=self.rules.on_screen, cause="sync", t=now, html=self._showing_html()),
            self._waiting_message(now),
            self._status_message(),
        ]
        if self._last_tick is not None:
            messages.append(self._last_tick)
        return messages

    # ------------------------------------------------------------- from the page

    async def handle(self, message: protocol.ClientMessage, page: int = 0) -> None:
        """Act on one parsed message from a page. `Hello` is answered by the server with `hello_messages`.

        `page` is the number the server gave the connection the message came over.
        """
        if isinstance(message, protocol.Transcript):
            await self.on_transcript(message.text, message.final, message.utterance, message.source, page)
        elif isinstance(message, protocol.Key):
            await self.on_key(message.action, message.slide)
        elif isinstance(message, protocol.SetMode):
            await self.set_mode(message.mode)
        elif isinstance(message, protocol.SetPaused):
            await self.set_paused(message.paused)
        elif isinstance(message, protocol.AcceptComposed):
            await self.accept_composed()
        elif isinstance(message, protocol.DismissComposed):
            await self.dismiss_composed()

    async def on_transcript(
        self, text: str, final: bool, utterance: int = 0, source: str = "chrome", page: int = 0
    ) -> None:
        """Words from the speech-to-text engine. The time of arrival is the director's own clock.

        `page` tells the connections of the pages apart. A page that is loaded again numbers its
        utterances from 1 again, and without this its words would be taken for late repeats of
        the utterances heard before.
        """
        event = TranscriptEvent(
            text=text, final=final, t=self.clock.now(), utterance=utterance, source=source, page=page
        )
        self.recorder.transcript(event)
        if self.window.add(event):
            self._words_at = event.t
            self._changed.set()

    async def on_key(self, action: str, slide: str) -> None:
        """The presenter moved to `slide` with a key. The page shows it already; the director follows."""
        now = self.clock.now()
        if not self.deck.has_slide(slide):
            # The page and the director disagree about the deck. Bring the page back in line.
            log.warning("key press reported an unknown slide %r", slide if len(slide) <= 60 else slide[:57] + "...")
            await self._send(protocol.show(slide=self.rules.on_screen, cause="sync", t=now, html=self._showing_html()))
            return
        self.recorder.key(t=now, action=action, slide=slide)
        if self.rules.key(slide, now):
            self._presenter_changed_slide(now)
            self.recorder.show(t=now, slide=slide, cause="key")
        # Always answer, also when the director was on that slide already: the page that sent
        # the key knows it was heard, and every other page follows.
        await self._send(protocol.show(slide=slide, cause="key", t=now))
        await self._sync_offer(now)
        self._changed.set()

    async def set_mode(self, mode: Mode) -> None:
        """Switch between talk mode and Q&A mode.

        The window starts again from the switch. What was said in the talk is not a question from
        the audience, and what was said in the Q&A is not the next part of the talk.
        """
        now = self.clock.now()
        if mode == self.rules.mode:
            return
        back_to = self.rules.set_mode(mode, now)
        self._epoch += 1
        self._asked_version = -1
        self.window.cut(now)
        self.recorder.mode(t=now, mode=mode)
        if back_to is not None:
            self.recorder.show(t=now, slide=back_to, cause="sync")
            await self._send(protocol.show(slide=back_to, cause="sync", t=now))
        await self._sync_offer(now)
        await self._send(self._status_message())
        self._changed.set()

    async def set_paused(self, paused: bool) -> None:
        """Pause or resume. While paused nothing is asked and nothing changes.

        The window starts again when the talk resumes. A pause is for an aside or an interruption,
        and what was said in it must not move the deck afterwards. The words said on this slide
        before the pause go too. The talking points they covered stay covered.
        """
        now = self.clock.now()
        if paused == self.rules.paused:
            return
        self.rules.set_paused(paused)
        self._epoch += 1
        self._asked_version = -1
        if not paused:
            self.window.cut(now)
        self.recorder.pause(t=now, paused=paused)
        await self._send(self._status_message())
        self._changed.set()

    async def accept_composed(self) -> None:
        """The presenter accepted the composed slide that was waiting in the tray."""
        now = self.clock.now()
        offer = self.rules.accept_offer(now)
        if offer is None:
            # The page shows a composed slide the moment Enter is pressed. Here it was gone already:
            # it had waited too long, or a slide change had removed it and the page did not know yet.
            # So the page is told what is on screen, or it would stay on a slide the director never showed.
            await self._sync_offer(now)
            await self._send(protocol.show(slide=self.rules.on_screen, cause="sync", t=now, html=self._showing_html()))
            return
        self._presenter_changed_slide(now)
        self._offer_sent = None
        self.recorder.composed(t=now, event="accepted", offer=offer)
        self.recorder.show(t=now, slide=COMPOSED, cause="composed")
        await self._send(protocol.show(slide=COMPOSED, cause="composed", t=now, html=self._showing_html()))
        await self._send(protocol.composed(None))
        self._changed.set()

    async def dismiss_composed(self) -> None:
        """The presenter dismissed the composed slide that was waiting in the tray.

        The rules keep that slide, and one much like it, out of the tray for `compose.dismiss_quiet_s`.
        """
        now = self.clock.now()
        offer = self.rules.offer
        if self.rules.dismiss_offer(now):
            self.recorder.composed(t=now, event="dismissed", offer=offer)
        await self._sync_offer(now)

    # ------------------------------------------------------------------ the loop

    async def run(self) -> None:
        """Tick until `stop` is called. Never raises: a failing tick is logged and the loop goes on."""
        while not self._stopped.is_set():
            self._changed.clear()
            try:
                now = self.clock.now()
                if self.rules.expire_offer(now):
                    self.recorder.composed(t=now, event="expired", offer=self._offer_sent)
                    await self._sync_offer(now)
                ready_at = max(self._last_request_at + self.settings.tick.floor_s, self._backoff_until)
                if now < ready_at:
                    await self._wait(min(ready_at - now, IDLE_S), wake_on_change=False)
                    continue
                if self._should_ask(now):
                    await self.tick_once()
                    continue
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the loop must outlive any bug during a talk
                log.exception("a tick failed in an unexpected way; the slide stays where it is")
                self.failed += 1
                self._errors_in_row += 1
                try:
                    await self._update_health()
                except Exception:  # noqa: BLE001
                    log.exception("the page could not be told about the failure")
                await self._wait(IDLE_S, wake_on_change=False)
                continue
            await self._wait(IDLE_S, wake_on_change=True)

    async def _idle(self, seconds: float) -> None:
        """Wait until something changed, until `stop` is called, or until `seconds` have passed."""
        await self._wait(seconds, wake_on_change=True)

    async def _wait(self, seconds: float, *, wake_on_change: bool) -> None:
        """Sleep `seconds` on the director's clock. `stop` always wakes it; a change does with `wake_on_change`."""
        if self._stopped.is_set():
            return
        waits = [asyncio.ensure_future(self.clock.sleep(seconds)), asyncio.ensure_future(self._stopped.wait())]
        if wake_on_change:
            waits.append(asyncio.ensure_future(self._changed.wait()))
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in waits:
                task.cancel()
            await asyncio.gather(*waits, return_exceptions=True)

    def stop(self) -> None:
        """Make `run` return: at once when it waits or has not started yet, after the tick when one is in progress."""
        self._stopped.set()
        self._changed.set()

    async def aclose(self) -> None:
        """Stop, close the Jev client and the recording."""
        self.stop()
        try:
            await self.jev.aclose()
        finally:
            self.recorder.close()

    def _should_ask(self, now: float) -> bool:
        # A tick in progress (a direct call of tick_once) keeps run() waiting instead of spinning.
        return (
            not self._ticking
            and not self.rules.paused
            and (self.window.version != self._asked_version or self._settle_due(now))
            and self.window.enough(now)
        )

    def _settle_due(self, now: float) -> bool:
        """Q&A mode: the words were asked about and nothing new came for `tick.qa_settle_s`, once per version.

        Silence sends no requests, so without this a question that only became clear at its last
        words would never get a second tick. The settled tick asks Jev once more about the same words,
        and the rules accept one answer at the bar on it (`Rules.tick`).
        """
        settle_s = self.settings.tick.qa_settle_s
        return (
            self.rules.mode == "qa"
            and settle_s > 0
            and self.window.version == self._asked_version
            and self._settled_version != self.window.version
            and now - self._words_at >= settle_s
        )

    async def tick_once(self) -> TickRecord | None:
        """One tick, when there is something new to ask about. Returns its record, or None when nothing was asked.

        This does not wait for `tick.floor_s`: `run` does that. Tests and replays call it directly.
        While another tick is in progress it returns None at once and asks nothing, so that there is
        never more than one request to Jev at a time.
        """
        if self._ticking:
            return None
        now = self.clock.now()
        if not self._should_ask(now):
            return None
        self._ticking = True
        try:
            return await self._tick(now)
        finally:
            self._ticking = False

    async def _tick(self, now: float) -> TickRecord:
        """The body of `tick_once`, once it is certain that this tick asks."""

        on_screen = self.rules.on_screen
        mode = self.rules.mode
        epoch = self._epoch
        title, topic = self._on_screen_words()
        questions = build_questions(
            deck=self.deck,
            on_screen=on_screen,
            mode=mode,
            covered=self.rules.covered,
            tick=self._n,
        )
        state = build_state(
            just_said=self.window.just_said(now),
            on_this_slide=self.window.on_this_slide(),
            title=title,
            topic=topic,
            questions=questions,
        )
        self._n += 1
        n = self._n
        asked_at = now
        settled = self.window.version == self._asked_version
        if settled:
            self._settled_version = self.window.version
        self._asked_version = self.window.version
        self._last_request_at = now

        answers: TickAnswers | None = None
        raw: Mapping[str, Any] = {}
        latency_ms: float | None = None
        tokens: int | None = None
        error = ""
        model = ""
        backoff = 0.0
        try:
            result = await self.jev.ask(state, questions, timeout=self.settings.tick.timeout_s)
        except JevError as failure:
            error = f"{failure.kind}: {failure}"
            backoff = failure.backoff_s
        except asyncio.CancelledError:
            raise
        except Exception as failure:  # noqa: BLE001 - a client must not be able to stop the loop
            log.exception("the Jev client raised something other than JevError")
            error = f"error: {type(failure).__name__}"
            backoff = 0.0
        else:
            raw = result.answers
            latency_ms = result.latency_ms
            tokens = result.input_tokens
            answers = read_answers(raw)
            model = result.model if isinstance(result.model, str) else ""
            if model and not self.jev.simulated and model not in self.answered_by:
                self.answered_by.append(model)

        now = self.clock.now()
        if answers is None:
            self.failed += 1
            self._errors_in_row += 1
            if backoff > 0:
                self._backoff_until = now + backoff
            # Ask again about the same words: the presenter may be waiting for the slide to change.
            self._asked_version = -1
            self._settled_version = -1
            decision = self.rules.no_answer(now)
        elif epoch != self._epoch:
            # The presenter changed the slide, the mode or paused while Jev was answering.
            # These answers are about a situation that is gone, so they are not evidence.
            decision = self.rules.stale()
            self.ticks += 1
            self.input_tokens += tokens or 0
            self._errors_in_row = 0
        else:
            self.ticks += 1
            self.input_tokens += tokens or 0
            self._errors_in_row = 0
            decision = self.rules.tick(answers, now, settled=settled)

        changed = decision.action in ("advance", "jump") and decision.target is not None
        tray_answers = answers
        if answers is not None and changed and decision.target is not None:
            # The answers were about the slide that just left. For the slide that just arrived,
            # the number that matters is how sure Jev was that the presenter had started on it.
            tray_answers = replace(answers, still_on_topic=answers.started.get(decision.target))
        if decision.rule == STALE.id:
            tray_answers = None

        record = TickRecord(
            n=n,
            t=now,
            mode=mode,
            on_screen=on_screen,
            state=state,
            question_keys=tuple(questions),
            answers=raw,
            decision=decision,
            tray=self.rules.tray(tray_answers),
            latency_ms=latency_ms,
            input_tokens=tokens,
            simulated=self.jev.simulated,
            error=error,
            model=model,
            settled=settled,
        )
        self.recorder.tick(record)

        if changed and decision.target is not None:
            # The words that caused the change belong to the new slide; older words do not. They are
            # the last words of the text Jev was asked about, so the time counts back from the moment
            # of asking. Counted from the answer, a slow answer would eat into the new slide's opening.
            self.window.cut(asked_at - self.settings.window.carry_s)
            self.recorder.show(t=now, slide=decision.target, cause="rule", rule=decision.rule, reason=decision.reason)
            await self._send(
                protocol.show(slide=decision.target, cause="rule", t=now, rule=decision.rule, reason=decision.reason)
            )
        if decision.action == "offer_composed" and decision.offer is not None:
            self.recorder.composed(t=now, event="offered", offer=decision.offer)
        await self._sync_offer(now)

        self._last_tick = protocol.tick(
            record,
            deck=self.deck,
            settings=self.settings,
            answers=None if decision.rule == STALE.id else answers,
            streaks=self.rules.streaks(),
            covered=self.rules.covered,
            hold_s=self.rules.hold_left(now),
            ticks=self.ticks,
            failed=self.failed,
            input_tokens=self.input_tokens,
        )
        await self._send(self._last_tick)
        await self._update_health()
        return record

    # ----------------------------------------------------------------- internals

    def _presenter_changed_slide(self, now: float) -> None:
        """A key press or an accepted composed slide: nothing said before it counts for the new slide."""
        self._epoch += 1
        self._asked_version = -1
        self.window.cut(now)

    def _on_screen_words(self) -> tuple[str, str]:
        """The title and topic of what is on screen, as Jev will see them in the state."""
        if self.rules.on_screen == COMPOSED:
            offer = self.rules.showing
            if offer is None:
                return "", ""
            topics = "; ".join(self.deck.block(block_id).topic for block_id in offer.blocks)
            return offer_title(self.deck, offer), topics
        slide = self.deck.slide(self.rules.on_screen)
        return slide.title, slide.topic

    def _showing_html(self) -> str:
        """The markup of the composed slide on screen, or "" when a deck slide is showing."""
        if self.rules.on_screen != COMPOSED or self.rules.showing is None:
            return ""
        try:
            return render_offer(self.rules.showing, self.deck)
        except ValueError:
            log.exception("the composed slide on screen could not be drawn")
            return ""

    def _waiting_message(self, now: float) -> dict[str, Any]:
        """The composed slide waiting in the tray, for a page that just connected."""
        try:
            return self._composed_message(self.rules.offer, now)
        except ValueError:
            log.exception("the composed slide in the tray could not be drawn")
            return protocol.composed(None)

    def _composed_message(self, offer: ComposedOffer | None, now: float) -> dict[str, Any]:
        if offer is None:
            return protocol.composed(None)
        left = max(0.0, self.settings.compose.offer_ttl_s - (now - offer.made_at))
        return protocol.composed(
            offer,
            title=offer_title(self.deck, offer),
            html=render_offer(offer, self.deck),
            expires_in_s=left,
        )

    async def _sync_offer(self, now: float) -> None:
        """Tell the page when the composed slide waiting in the tray appeared, changed or went away."""
        offer = self.rules.offer
        if offer == self._offer_sent:
            return
        if offer is not None:
            try:
                message = self._composed_message(offer, now)
            except ValueError:
                # A block library problem must not stop the talk: drop the offer and carry on. Dropping it
                # as a dismissal keeps it out for the quiet time, so it does not fail again on every tick.
                log.exception("a composed slide could not be drawn and was dropped")
                self.rules.dismiss_offer(now)
                offer = None
                message = protocol.composed(None)
                if self._offer_sent is None:
                    return
        else:
            message = protocol.composed(None)
        self._offer_sent = offer
        await self._send(message)

    def _status_message(self) -> dict[str, Any]:
        detail = ""
        if self.manual:
            detail = (
                f"Jev has not answered {self._errors_in_row} times in a row. "
                "Use the arrow keys. The director keeps trying."
            )
        return protocol.status(
            state="manual" if self.manual else "ok",
            mode=self.rules.mode,
            paused=self.rules.paused,
            detail=detail,
            errors=self._errors_in_row,
        )

    async def _update_health(self) -> None:
        manual = self._errors_in_row >= self.settings.tick.errors_before_manual
        if manual != self.manual:
            self.manual = manual
            await self._send(self._status_message())

    async def _send(self, message: dict[str, Any]) -> None:
        try:
            await self.send(message)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a page that went away must not stop the loop
            log.exception("a message could not be sent to the page")
