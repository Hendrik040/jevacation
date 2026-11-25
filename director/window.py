"""The rolling transcript window: what the presenter just said, and what was said on this slide.

The speech-to-text engine sends `TranscriptEvent`s. The window cleans their text, remembers
when every word was first heard, and gives the tick loop two short texts for Jev:

- `just_said(now)`: the words first heard in the last `just_said_s` seconds.
- `on_this_slide()`: the words heard since the slide on screen came up.

How events are read
-------------------
1. An interim event carries the whole text of the current utterance so far and replaces the
   earlier interim text of the same utterance. A final event freezes the utterance: its words
   become committed words. An utterance is told apart by the page connection it came over,
   its source and its number. Every source of every connection has its own utterance in
   progress, so the microphone and a typed line, or the microphone and the `speak` command,
   can talk at the same time without disturbing each other. And a page that was loaded again,
   which counts its utterances from 1 again, is heard like a new speaker.
2. Every word remembers the time it was first heard. When an utterance is revised, the new
   text is compared with the previous text word by word from the start, ignoring letter case
   and punctuation at the two ends of a word. The unchanged leading words keep their times.
   Every word from the first difference onward counts as heard at the time of the new event.
   There is one exception: the part of an utterance that a cut has forgotten stays forgotten
   when the engine changes its mind about a word in it (see "Forgetting").
3. A final event is always accepted, even when its utterance number was finalised before,
   because a client that never numbers its utterances sends 0 every time. An interim event
   for an utterance that was already finalised is ignored, so a late interim cannot say the
   same words twice. The last `REMEMBERED_FINALS` finalised utterances are remembered.
   "Finalised before" always means on the same connection.
4. When a source moves on to another utterance without sending the final of the one it has
   in progress, the words of the one in progress are committed as they are. Heard words are
   never silently lost. That utterance then counts as finalised. An event from another source
   does not end it.
5. An event without words withdraws the words of the utterance in progress when it carries
   the same connection, source and number: the engine took its guess back. Any other event
   without words changes nothing.
6. Text is cleaned on arrival: runs of white space become one space, then the `fixes` are
   applied (see `Window`), then the text is split into words on white space. Punctuation
   stays attached to its word.
7. A speech adapter can move words from the end of one utterance to the start of the next.
   Chrome's adapter does it when Chrome makes the steady first part of its guess final: it
   sends the final with that part only and the rest as the interim of the next number. The
   Whisper adapter does the same when its server commits the first words of its buffer. So
   when a final has fewer words than the version it replaces, the words it left out are kept
   aside as moved words of that connection and source, each with the time it was first heard.
   When the next utterance of that source begins within `MOVED_WORDS_S` seconds of that
   final, it is compared with them as if it were a later version of the utterance they came
   from, by rule 2 and the rule of the forgotten part (see "Forgetting"). Both adapters send
   the rest in the same moment as the final, so what arrives that soon is the rest as the
   engine hears it now, not new speech. So a moved word keeps the time it was first heard: a
   cut hides it like any other word heard before the cut, and it ages in `just_said` from the
   moment it was heard. The moved words are offered once, to the next utterance of that
   source. A presenter who says the same words again later is heard again.

Time
----
Event times normally never go backwards. An event whose time is earlier than the latest
time seen, or is not a usable number, counts as arriving at the latest time seen. Because
of that, the words held are always in the order of the time they were first heard,
whichever source they came from. Words first heard at the same time are in the order they
arrived. So when two sources talk at the same time their words are mixed as they were
heard, and no word is counted twice.

Forgetting
----------
`cut(at)` forgets every word first heard before `at`. The loop calls it when the slide
changes, when the talk resumes after a pause and when the mode changes. Words that can never
be returned again are dropped at once, so memory stays the same size however long the talk
runs: at most as many committed words as the longer of the two texts may hold, plus one
utterance in progress for each source that is talking, plus the moved words of rule 7. At
most `IN_PROGRESS_SOURCES` sources have an utterance in progress at a time, and at most as
many have moved words, counting the same source on two connections as two. Moved words are
not dropped by a cut: they carry the times they were first heard, so a cut hides those of
them that were heard before it, also after they have moved.

A cut can fall in the middle of an utterance that is still in progress. The words of it that
were heard before the cut are its forgotten part, and they are always its leading words. When
a later version of the utterance changes a word in that part, the part stays forgotten: the
engine changed its mind about a word, the presenter did not say it again. The forgotten part
of the new version normally has as many words as it had before. A revision can also change
the number of words there ("price is" becomes "prices"). So the end of the part is looked for
up to `BOUNDARY_REACH` words earlier or later. The words that followed the forgotten part say
where it ends: where they begin. When none of them is found again, or none followed yet, the
last words of the forgotten part say it: where they end.

What can still go wrong at that edge
------------------------------------
The window sees words, not sound, so three cases stay open. Each of them needs a cut that
falls inside an utterance in progress, and a revision of its forgotten part afterwards. Each
is pinned by a test, so that this list stays true.

- The engine revises the very last words of the forgotten part, and the words right after
  them are new or revised in the same event. Nothing then says where the part ends, and it
  keeps its number of words. When the revision made the part shorter ("price is" becomes
  "prices"), as many words said after the cut are forgotten with it. When it made the part
  longer, as many forgotten words come back. Moved words (rule 7) are compared in the same
  way, so the same holds for them.
- The engine changes the number of forgotten words by more than `BOUNDARY_REACH` in one
  revision, or a final has that many words more or fewer than the part of its utterance it
  stands for. The same happens then, with more words.
- The engine drops forgotten words for good, instead of moving them (rule 7), and the
  presenter's next words arrive within `MOVED_WORDS_S` seconds of that final. As many of
  those words as were dropped are taken for the forgotten ones.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from operator import attrgetter
from typing import Any, Hashable, Mapping

from .config import Window as WindowSettings
from .types import TranscriptEvent

REMEMBERED_FINALS = 256
"""How many finalised utterances are remembered, so that a late interim event for one of them is ignored."""

BOUNDARY_REACH = 4
"""How many words the end of the forgotten part of an utterance may move when the engine revises
a word in that part. A revision of earlier words changes their number by one or two."""

MOVED_WORDS_S = 1.0
"""How long after a final the next utterance of the same source still counts as the words that
final left out (rule 7 of the module docstring). Both speech adapters send those words in the same
moment as the final, so this only has to allow for a recogniser that sends them in its next result,
a fraction of a second later. In so short a time a presenter says two or three new words at most."""

IN_PROGRESS_SOURCES = 8
"""How many sources may have an utterance in progress at the same time. A source is one engine on
one page connection, and a talk normally has one or two. When one more than this many talk at
once, the utterance that began first is committed as it stands. That also clears away what a
page left unfinished when it was closed or loaded again, so memory stays bounded."""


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
    order: int = field(compare=False)
    """The place of the word among all words in the order they were first heard. A later word never
    has an earlier time. It is left out when two words are compared, because a word is the same
    word when its text and its time are the same."""


_by_order = attrgetter("order")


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


def _source_of(event: TranscriptEvent) -> Hashable:
    """What tells one speaker from another: the page connection and the source."""
    key = (event.page, event.source)
    try:
        hash(key)
    except TypeError:
        # A page or source that cannot be looked up is odd input. Its written form still tells speakers apart.
        return (repr(event.page), repr(event.source))
    return key


def _utterance_of(event: TranscriptEvent) -> Hashable:
    """What tells one utterance from another: the page connection, the source and the number."""
    key = (event.page, event.source, event.utterance)
    try:
        hash(key)
    except TypeError:
        # A value that cannot be looked up is odd input. Its written form still tells utterances apart.
        return (repr(event.page), repr(event.source), repr(event.utterance))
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
        """Words of finished utterances, in the order they were first heard. None of them was first
        heard before the latest cut."""
        self._in_progress: dict[Hashable, tuple[Hashable, list[_Word]]] = {}
        """For every source that has an utterance in progress: which utterance it is, and every word
        of it. Words first heard before the latest cut stay here, unseen, because the next version of
        the utterance has to be compared with the whole text. The source whose utterance began first
        comes first."""
        self._moved: dict[Hashable, tuple[float, list[_Word]]] = {}
        """For every source whose latest final left out trailing words of the version it replaced: when
        that final arrived, and the words it left out, each with the time it was first heard. The next
        utterance of the source is compared with them (rule 7 of the module docstring). Nothing is
        ever returned from here."""
        self._order = 0
        """How many words were given a time so far. The next word heard gets this as its place."""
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
        `pending` is the text of the utterances in progress that is still held, and `version`
        is the counter.
        """
        seen = self._seen_in_progress()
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
        source, key = _source_of(event), _utterance_of(event)
        texts = self._clean(event.text)
        final = bool(event.final)
        mine = self._in_progress.get(source)
        in_progress = mine is not None and mine[0] == key

        if not texts:
            if mine is None or not in_progress:
                return False
            # The engine took its guess back.
            withdrawn = self._seen(mine[1])
            if final:
                del self._in_progress[source]
                self._remember(key)
            else:
                self._in_progress[source] = (key, [])
            return self._changed(bool(withdrawn))

        if not final and not in_progress and key in self._finalised:
            # A late interim for an utterance that is already committed would say its words twice.
            return False

        before = self._held()
        if mine is not None and not in_progress:
            # This source moved on without sending the final. What was heard is kept as it is.
            self._commit(mine[1])
            self._remember(mine[0])
            del self._in_progress[source]

        plains = [_plain(text) for text in texts]
        # The words this event is compared with: the earlier version of the same utterance, or, for a new
        # utterance that follows a final of this source at once, the words that final left out. They are
        # offered to one utterance only, so they are taken away here whether or not it is in time.
        moved = self._moved.pop(source, None)
        earlier: list[_Word] = []
        if mine is not None and in_progress:
            earlier = mine[1]
        elif moved is not None and heard - moved[0] <= MOVED_WORDS_S:
            earlier = moved[1]
        same = 0
        while same < len(plains) and same < len(earlier) and earlier[same].plain == plains[same]:
            same += 1
        forgotten = sum(1 for word in earlier if word.heard < self._cut_at)
        # The first difference lies in the part a cut has forgotten: that part stays forgotten.
        stays = self._forgotten_end(earlier, plains, same, forgotten) if same < forgotten else same
        words: list[_Word] = []
        for index, (text, plain) in enumerate(zip(texts, plains)):
            if index < same:
                words.append(_Word(text, plain, earlier[index].heard, earlier[index].order))
            elif index < stays:
                was = earlier[min(index, forgotten - 1)]
                words.append(_Word(text, plain, was.heard, was.order))
            else:
                words.append(_Word(text, plain, heard, self._order))
                self._order += 1

        if final:
            self._commit(words)
            self._remember(key)
            self._in_progress.pop(source, None)
            if len(words) < len(earlier):
                # The final left words out. The adapter sends them as the next utterance of this source (rule 7).
                self._moved[source] = (heard, earlier[len(words):])
                while len(self._moved) > IN_PROGRESS_SOURCES:
                    del self._moved[next(iter(self._moved))]
        else:
            self._in_progress[source] = (key, words)
            while len(self._in_progress) > IN_PROGRESS_SOURCES:
                # Too many sources talk at once. The utterance that began first is kept as it stands.
                oldest = next(iter(self._in_progress))
                oldest_key, oldest_words = self._in_progress.pop(oldest)
                self._commit(oldest_words)
                self._remember(oldest_key)

        # Every word that can be returned is compared, in order, with what could be returned before.
        # A word is the same word only when its text and the time it was first heard are both the same.
        # Looking at this utterance alone would not be enough: a word that is heard anew moves behind
        # the words another source said in the meantime.
        changed = self._held() != before
        self._trim()
        return self._changed(changed)

    def cut(self, at: float) -> bool:
        """Forget every word first heard before `at`. Returns True when at least one word was dropped.

        The loop calls this when the slide changes, when the talk resumes after a pause and when
        the mode changes. No word first heard before `at` is returned again. That includes the
        leading words of an utterance that is still in progress and is revised or finalised
        later, whether the later version repeats them or changes them, and the words a speech
        adapter moves from the end of that utterance to the start of the next one (rule 7 of
        the module docstring). The module docstring lists the three cases in which a revision
        can still bring such a word back or take a later word with it. A cut with an earlier
        time than a previous cut changes nothing.
        """
        moment = _number(at)
        if moment is None or moment <= self._cut_at:
            return False
        dropped = False
        # The committed words are in the order they were first heard, so the ones to forget are at the front.
        while self._committed and self._committed[0].heard < moment:
            self._committed.popleft()
            dropped = True
        dropped = dropped or any(
            self._cut_at <= word.heard < moment for _, words in self._in_progress.values() for word in words
        )
        self._cut_at = moment
        return self._changed(dropped)

    # ---------------------------------------------------------------- internals

    @staticmethod
    def _forgotten_end(earlier: list[_Word], plains: list[str], same: int, forgotten: int) -> int:
        """How many leading words of a new version of an utterance belong to its forgotten part.

        `earlier` is the previous version, whose first `forgotten` words a cut has forgotten.
        `plains` is the new version, and its first `same` words are unchanged, with `same` below
        `forgotten`. The answer is `forgotten` again, unless something says that the part ends at
        another place within `BOUNDARY_REACH` words of there. The words that followed the forgotten
        part are asked first: the part ends where they begin. When none of them is found, or none
        followed, the last words of the forgotten part are asked: the part ends where they end.
        The unchanged leading words are not counted for that, because they are where they were.
        Either way the place where most of the words follow each other wins, then the nearer
        place, then the later one: forgetting a word too many does less harm than bringing a
        forgotten word back.
        """
        usual = min(forgotten, len(plains))
        after = [word.plain for word in earlier[forgotten:]]

        def begin_at(end: int) -> int:
            """How many of the words that followed the forgotten part stand at `end`, one after the other."""
            found = 0
            while found < len(after) and end + found < len(plains) and plains[end + found] == after[found]:
                found += 1
            return found

        def end_at(end: int) -> int:
            """How many of the last words of the forgotten part stand before `end`, one before the other."""
            found = 0
            while (
                found < forgotten
                and end - found > same
                and plains[end - found - 1] == earlier[forgotten - found - 1].plain
            ):
                found += 1
            return found

        for count in (begin_at, end_at):
            best, best_found = usual, 0
            for end in range(max(same, usual - BOUNDARY_REACH), min(len(plains), usual + BOUNDARY_REACH) + 1):
                found = count(end)
                if (found, -abs(end - usual), end) > (best_found, -abs(best - usual), best):
                    best, best_found = end, found
            if best_found:
                return best
        return usual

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

    def _seen_in_progress(self) -> list[_Word]:
        """The words of the utterances in progress that were not forgotten by a cut, in the order they were heard."""
        words = [word for _, pending in self._in_progress.values() for word in self._seen(pending)]
        if len(self._in_progress) > 1:
            words.sort(key=_by_order)
        return words

    def _held(self) -> list[_Word]:
        """Every word that can still be returned, in the order the words were first heard."""
        words = [*self._committed, *self._seen_in_progress()]
        # With one source the list is in order already, and sorting an ordered list is one pass over it.
        words.sort(key=_by_order)
        return words

    def _recent(self, now: Any) -> list[str]:
        """The words of `just_said(now)`."""
        moment = _number(now)
        if moment is None:
            moment = self._latest if self._latest is not None else 0.0
        since = moment - self.settings.just_said_s
        recent = [word.text for word in self._held() if word.heard >= since]
        return _last(recent, self.settings.just_said_max_words)

    def _commit(self, words: list[_Word]) -> None:
        """Add the words of an utterance to the committed words, each at the place it was first heard."""
        seen = self._seen(words)
        if not seen:
            return
        if self._committed and seen[0].order < self._committed[-1].order:
            # Another source finished a later utterance first.
            self._committed = deque(sorted([*self._committed, *seen], key=_by_order))
        else:
            self._committed.extend(seen)

    def _trim(self) -> None:
        """Drop the committed words that can never be returned again."""
        # The words are held in the order they were first heard, and a later word never has an earlier
        # time. So both texts are made of the newest words held, and neither is longer than `keep` words:
        # a committed word with `keep` committed words behind it can never be returned again.
        keep = max(0, self.settings.just_said_max_words, self.settings.on_this_slide_max_words)
        while len(self._committed) > keep:
            self._committed.popleft()

    def _remember(self, key: Hashable) -> None:
        """Note that an utterance is finalised, and forget the oldest note when there are too many."""
        self._finalised[key] = None
        self._finalised.move_to_end(key)
        while len(self._finalised) > REMEMBERED_FINALS:
            self._finalised.popitem(last=False)
