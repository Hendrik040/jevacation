"""The rolling transcript window: what the presenter just said, and what was said on this slide.

The speech-to-text engine sends `TranscriptEvent`s. The window cleans their text, remembers
when every word was first heard, and gives the tick loop two short texts for Jev:

- `just_said(now)`: the words first heard in the last `just_said_s` seconds.
- `on_this_slide()`: the words heard since the slide on screen came up.

How events are read
-------------------
1. An interim event carries the whole text of the current utterance so far and replaces the
   earlier interim text of the same utterance. A final event freezes the utterance: its words
   become committed words. An utterance is told apart by its source and its number.
2. Every word remembers the time it was first heard. When an utterance is revised, the new
   text is compared with the previous text word by word from the start, ignoring letter case
   and punctuation at the two ends of a word. The unchanged leading words keep their times.
   Every word from the first difference onward counts as heard at the time of the new event.
3. A final event is always accepted, even when its utterance number was finalised before,
   because a client that never numbers its utterances sends 0 every time. An interim event
   for an utterance that was already finalised is ignored, so a late interim cannot say the
   same words twice. The last `REMEMBERED_FINALS` finalised utterances are remembered.
4. When the engine moves on to another utterance without sending the final of the one in
   progress, the words of the one in progress are committed as they are. Heard words are
   never silently lost. That utterance then counts as finalised.
5. An event without words withdraws the words of the utterance in progress when it carries
   the same source and number: the engine took its guess back. Any other event without
   words changes nothing.
6. Text is cleaned on arrival: runs of white space become one space, then the `fixes` are
   applied (see `Window`), then the text is split into words on white space. Punctuation
   stays attached to its word.

Time
----
Event times normally never go backwards. An event whose time is earlier than the latest
time seen, or is not a usable number, counts as arriving at the latest time seen. Because
of that, the words held are always in the order of the time they were first heard.

Forgetting
----------
`cut(at)` forgets every word first heard before `at`. The loop calls it when the slide
changes. Words that can never be returned again are dropped at once, so memory stays the
same size however long the talk runs: at most as many committed words as the longer of the
two texts may hold, plus the one utterance in progress.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Any, Hashable, Mapping

from .config import Window as WindowSettings
from .types import TranscriptEvent

REMEMBERED_FINALS = 256
"""How many finalised utterances are remembered, so that a late interim event for one of them is ignored."""


@dataclass(frozen=True, slots=True)
class _Word:
    """One word the window holds."""

    text: str
    """The word as it is returned, with its punctuation."""
    plain: str
    """The word without letter case and without punctuation at its two ends. Two versions of an
    utterance are compared in this form."""
    heard: float
    """When the word was first heard, in director clock seconds."""


def _number(value: Any) -> float | None:
    """`value` as a float, or None when it is not a number that can be compared (NaN included)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return None if math.isnan(number) else number


def _is_punctuation(char: str) -> bool:
    """True for punctuation marks and symbols, in any script."""
    return unicodedata.category(char)[0] in "PS"


def _plain(word: str) -> str:
    """The form of a word used to compare two versions of an utterance."""
    start, end = 0, len(word)
    while start < end and _is_punctuation(word[start]):
        start += 1
    while end > start and _is_punctuation(word[end - 1]):
        end -= 1
    # A word that is nothing but punctuation, such as a dash, is compared as it stands.
    return (word[start:end] or word).casefold()


def _continues_a_word(char: str) -> bool:
    """True when `char` is part of a word: a letter, a digit, an underscore, or an accent that sits on a letter."""
    return char.isalnum() or char == "_" or unicodedata.category(char)[0] == "M"


def _compile_fixes(fixes: Mapping[str, str] | None) -> tuple[tuple[re.Pattern[str], str], ...]:
    """Turn the fixes into search patterns, longest phrase first. An entry that cannot be used is left out."""
    usable: list[tuple[str, str]] = []
    for phrase, correction in dict(fixes or {}).items():
        if not isinstance(phrase, str) or not isinstance(correction, str):
            continue
        # The text is searched after its white space was collapsed, so the phrase gets the same treatment.
        phrase = " ".join(phrase.split())
        if phrase:
            usable.append((phrase, correction))
    # The second sort key makes the order the same whatever order the mapping lists its phrases in.
    usable.sort(key=lambda fix: (-len(fix[0]), fix[0]))
    return tuple((re.compile(re.escape(phrase), re.IGNORECASE), correction) for phrase, correction in usable)


def _utterance_of(event: TranscriptEvent) -> Hashable:
    """What tells one utterance from another: its source and its number."""
    key = (event.source, event.utterance)
    try:
        hash(key)
    except TypeError:
        # A source or number that cannot be looked up is odd input. Its written form still tells utterances apart.
        return (repr(event.source), repr(event.utterance))
    return key


def _last(words: list[str], most: int) -> list[str]:
    """At most the last `most` words. A plain `words[-most:]` would return everything when `most` is 0."""
    return words[-most:] if most > 0 else []


class Window:
    """The words heard lately, each with the time it was first heard.

    `fixes` maps a misheard word or phrase to its correction, for example `{"jeff": "Jev"}`.
    A fix is applied to every text on arrival. It ignores letter case and matches whole words
    only: a fix for "jeff" leaves "jeffrey" alone, and turns "Jeff's" into "Jev's". The longest
    phrase is tried first, a phrase may be several words long, and the correction is inserted
    exactly as written. Text that a correction put in is never corrected a second time.

    `version` goes up by one whenever a call changed the words held. The loop asks Jev again
    only when it has moved, so nothing else may change what `just_said` and `on_this_slide`
    return, apart from the passing of time.
    """

    def __init__(self, settings: WindowSettings, fixes: Mapping[str, str] | None = None) -> None:
        self.settings = settings
        self._fixes = _compile_fixes(fixes)
        self._committed: deque[_Word] = deque()
        """Words of finished utterances, oldest first. None of them was first heard before the latest cut."""
        self._pending: list[_Word] = []
        """Every word of the utterance in progress. Words first heard before the latest cut stay here,
        unseen, because the next version of the utterance has to be compared with the whole text."""
        self._pending_key: Hashable | None = None
        """Which utterance is in progress, or None."""
        self._finalised: OrderedDict[Hashable, None] = OrderedDict()
        """The utterances finalised most recently, oldest first."""
        self._cut_at = -math.inf
        self._latest: float | None = None
        """The latest event time seen so far."""
        self._version = 0

    # ------------------------------------------------------------------ reading

    @property
    def version(self) -> int:
        """A counter that starts at 0 and goes up by one for each `add` or `cut` that changed the words held."""
        return self._version

    def just_said(self, now: float) -> str:
        """The words first heard in the last `just_said_s` seconds, oldest first, with single spaces between them.

        A word first heard exactly `just_said_s` seconds before `now` is still included. The text
        holds at most the last `just_said_max_words` words. Words of the utterance in progress count.
        """
        return " ".join(self._recent(now))

    def on_this_slide(self) -> str:
        """The words heard since the latest cut, at most the last `on_this_slide_max_words`, with single spaces.

        Without a cut these are all the words heard. Words of the utterance in progress count.
        """
        return " ".join(_last([word.text for word in self._held()], self.settings.on_this_slide_max_words))

    def enough(self, now: float) -> bool:
        """True when `just_said(now)` has at least `just_said_min_words` words: enough to ask Jev about."""
        return len(self._recent(now)) >= self.settings.just_said_min_words

    def snapshot(self, now: float) -> dict[str, Any]:
        """The state of the window as plain values, for debugging.

        `just_said` and `on_this_slide` are the two texts. `words` is how many words are held,
        `pending` is the text of the utterance in progress that is still held, and `version`
        is the counter.
        """
        seen = self._seen(self._pending)
        return {
            "just_said": self.just_said(now),
            "on_this_slide": self.on_this_slide(),
            "words": len(self._committed) + len(seen),
            "pending": " ".join(word.text for word in seen),
            "version": self._version,
        }

    # ----------------------------------------------------------------- changing

    def add(self, event: TranscriptEvent) -> bool:
        """Take one event from the speech-to-text engine. Returns True when the words held changed.

        Odd values in an event never raise: a time that goes backwards or is not a number counts
        as the latest time seen, and a text that is not a string counts as empty.
        """
        heard = self._clock(event.t)
        key = _utterance_of(event)
        texts = self._clean(event.text)
        final = bool(event.final)
        in_progress = self._pending_key is not None and self._pending_key == key

        if not texts:
            if not in_progress:
                return False
            # The engine took its guess back.
            withdrawn = self._seen(self._pending)
            self._pending = []
            if final:
                self._pending_key = None
                self._remember(key)
            return self._changed(bool(withdrawn))

        if not final and not in_progress and key in self._finalised:
            # A late interim for an utterance that is already committed would say its words twice.
            return False

        if self._pending_key is not None and not in_progress:
            # The engine moved on without sending the final. What was heard is kept as it is.
            self._commit(self._pending)
            self._remember(self._pending_key)
            self._pending, self._pending_key = [], None

        earlier = self._pending if in_progress else []
        words: list[_Word] = []
        unchanged = True
        for index, text in enumerate(texts):
            plain = _plain(text)
            unchanged = unchanged and index < len(earlier) and earlier[index].plain == plain
            words.append(_Word(text, plain, earlier[index].heard if unchanged else heard))

        # A word is the same word only when its text and the time it was first heard are both the same.
        # Comparing the text alone would miss a revision that makes an old word count as newly heard.
        changed = self._seen(earlier) != self._seen(words)
        if final:
            self._commit(words)
            self._remember(key)
            self._pending, self._pending_key = [], None
        else:
            self._pending, self._pending_key = words, key
        return self._changed(changed)

    def cut(self, at: float) -> bool:
        """Forget every word first heard before `at`. Returns True when at least one word was dropped.

        The loop calls this when the slide changes. No word first heard before `at` is returned
        again, including the unchanged leading words of an utterance that is still in progress and
        is revised or finalised later. A cut with an earlier time than a previous cut changes nothing.
        """
        moment = _number(at)
        if moment is None or moment <= self._cut_at:
            return False
        dropped = False
        # The committed words are in the order they were first heard, so the ones to forget are at the front.
        while self._committed and self._committed[0].heard < moment:
            self._committed.popleft()
            dropped = True
        dropped = dropped or any(self._cut_at <= word.heard < moment for word in self._pending)
        self._cut_at = moment
        return self._changed(dropped)

    # ---------------------------------------------------------------- internals

    def _changed(self, changed: bool) -> bool:
        if changed:
            self._version += 1
        return changed

    def _clock(self, t: Any) -> float:
        """The time an event counts as arriving at: its own time, or the latest time seen when that is later."""
        moment = _number(t)
        if moment is not None and math.isfinite(moment) and (self._latest is None or moment > self._latest):
            self._latest = moment
        if self._latest is None:
            # The very first event came without a usable time. The director's clock starts at zero.
            self._latest = 0.0
        return self._latest

    def _clean(self, text: Any) -> list[str]:
        """The words of a text: white space collapsed, fixes applied, split on white space."""
        if not isinstance(text, str):
            return []
        flat = " ".join(text.split())
        if flat and self._fixes:
            flat = self._fix(flat)
        return flat.split()

    def _fix(self, text: str) -> str:
        """Apply the fixes to a text whose white space is already collapsed."""
        taken = bytearray(len(text))  # 1 where a longer phrase already claimed the character
        corrections: list[tuple[int, int, str]] = []
        for pattern, correction in self._fixes:
            position = 0
            while (match := pattern.search(text, position)) is not None:
                start, end = match.span()
                whole_words = (start == 0 or not _continues_a_word(text[start - 1])) and (
                    end == len(text) or not _continues_a_word(text[end])
                )
                if whole_words and not any(taken[start:end]):
                    taken[start:end] = b"\x01" * (end - start)
                    corrections.append((start, end, correction))
                    position = end
                else:
                    position = start + 1
        if not corrections:
            return text
        # Every phrase was looked for in the text as it arrived, and the corrections are put in
        # afterwards in one go. A correction can therefore never be changed by another fix.
        corrections.sort()
        parts: list[str] = []
        position = 0
        for start, end, correction in corrections:
            parts.append(text[position:start])
            parts.append(correction)
            position = end
        parts.append(text[position:])
        return "".join(parts)

    def _seen(self, words: list[_Word]) -> list[_Word]:
        """The words of an utterance that were not forgotten by a cut."""
        return [word for word in words if word.heard >= self._cut_at]

    def _held(self) -> list[_Word]:
        """Every word that can still be returned, oldest first: the committed words, then the utterance in progress."""
        return [*self._committed, *self._seen(self._pending)]

    def _recent(self, now: Any) -> list[str]:
        """The words of `just_said(now)`."""
        moment = _number(now)
        if moment is None:
            moment = self._latest if self._latest is not None else 0.0
        since = moment - self.settings.just_said_s
        recent = [word.text for word in self._held() if word.heard >= since]
        return _last(recent, self.settings.just_said_max_words)

    def _commit(self, words: list[_Word]) -> None:
        """Move the words of an utterance to the committed words, and drop what can never be returned again."""
        self._committed.extend(self._seen(words))
        # Both texts end with the newest word and neither is longer than `keep` words. Committed words
        # are only ever added at the end, so a word further back than that can never be returned again.
        keep = max(0, self.settings.just_said_max_words, self.settings.on_this_slide_max_words)
        while len(self._committed) > keep:
            self._committed.popleft()

    def _remember(self, key: Hashable) -> None:
        """Note that an utterance is finalised, and forget the oldest note when there are too many."""
        self._finalised[key] = None
        self._finalised.move_to_end(key)
        while len(self._finalised) > REMEMBERED_FINALS:
            self._finalised.popitem(last=False)
