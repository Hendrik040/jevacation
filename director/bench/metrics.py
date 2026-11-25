"""Measurements for the speech-to-text benchmark: accuracy, key terms and delay.

The presenter reads part of the talk aloud, each engine (Chrome's built-in recognition, a local
Whisper server) transcribes the recording, and this module says how well each one did:

- accuracy: the word error rate against the text that was read (`wer`),
- names and jargon: whether "Jev", "Noul" or "TypeSafe" came out right where they were said (`key_terms`),
- delay: how long after a word was spoken it appeared on screen, and how long until it was final (`delay`),
- flicker: how often words that were already shown were changed again (`revisions`).

`score_engine` runs all of them for one engine and `format_table` prints the engines side by side.

Everything here is plain arithmetic on text and on `TranscriptEvent` lists. Nothing talks to the
network, to an engine or to Jev, and nothing reads a clock. Standard library only.
"""

from __future__ import annotations

import math
import statistics
import textwrap
import unicodedata
from dataclasses import dataclass
from typing import Any, Sequence

from director.types import TranscriptEvent

__all__ = [
    "Delay",
    "EngineReport",
    "HeardWord",
    "Op",
    "TermResult",
    "TimedWord",
    "Wer",
    "align",
    "delay",
    "final_text",
    "format_table",
    "heard_words",
    "key_terms",
    "normalize",
    "report_to_dict",
    "revisions",
    "score_engine",
    "term_recall",
    "wer",
]


# ------------------------------------------------------------------- normalising

_APOSTROPHES = frozenset("'’‘ʼ`´＇")
"""Characters people and engines use as an apostrophe. All of them are read as a plain "'"."""

_SLASHES = frozenset("/\\⁄∕")
"""Slashes, including the fraction slash that NFKC produces from characters such as "½"."""


def _is_word_char(ch: str) -> bool:
    """True for letters, digits and the combining marks that belong to them, in any script."""
    return unicodedata.category(ch)[0] in "LNM"


def normalize(text: str) -> list[str]:
    """Turn text into the list of words that are compared.

    The steps: Unicode NFKC (so that full-width letters, ligatures and composed accents compare
    equal), lower case, hyphens, dashes and slashes become spaces ("state-of-the-art" is four
    words), an apostrophe inside a word is kept ("don't", also when typed as a curly quote), every
    other punctuation mark or symbol is removed ("U.S." becomes "us", "1,000" becomes "1000"), and
    white space is collapsed.

    Digits are left as they are. "3" against "three" therefore counts as an error. This is the
    usual caveat of word error rate: it compares spellings, not meanings.
    """
    folded = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", text).lower())
    out: list[str] = []
    size = len(folded)
    for i, ch in enumerate(folded):
        if _is_word_char(ch):
            out.append(ch)
        elif ch in _APOSTROPHES:
            # Kept only between two word characters, so that quotation marks around a word vanish.
            if i > 0 and i + 1 < size and _is_word_char(folded[i - 1]) and _is_word_char(folded[i + 1]):
                out.append("'")
        elif ch.isspace() or ch in _SLASHES or unicodedata.category(ch) == "Pd":
            out.append(" ")
    # Removing a mark can bring a letter and an accent together; compose them so that the
    # result is stable when it is normalised a second time.
    return [unicodedata.normalize("NFKC", word) for word in "".join(out).split()]


# ---------------------------------------------------------------------- aligning


@dataclass(frozen=True)
class Op:
    """One step of an alignment between the reference words and the hypothesis words."""

    kind: str
    """`ok` (the same word on both sides), `sub` (a different word in its place), `del` (a
    reference word that is missing from the hypothesis) or `ins` (an extra hypothesis word)."""
    ref: str | None
    """The reference word, or None for `ins`."""
    hyp: str | None
    """The hypothesis word, or None for `del`."""
    ref_index: int | None
    """Position of the reference word, from 0, or None for `ins`."""
    hyp_index: int | None
    """Position of the hypothesis word, from 0, or None for `del`."""


_SEARCH_BUDGET = 250_000
"""How many places in the comparison grid `align` may look at while it searches for the alignment
with the most exact matches. Real transcripts need about one or two per word. Two long texts with
nothing in common can need millions, and then `align` falls back to a simpler rule (see `align`)."""

_Step = tuple[str, int | None, int | None]


def align(reference: Sequence[str], hypothesis: Sequence[str]) -> list[Op]:
    """Align two word lists with the fewest possible errors and say what happened to every word.

    The result reads both lists from the start to the end. The number of `sub`, `del` and `ins`
    steps is the word-level edit distance (Levenshtein distance), which is the smallest possible.

    Several alignments usually share that smallest number. The choice between them is fixed:

    1. Among the alignments with the fewest errors, one with the most exact matches is taken
       (which is the same as the fewest substitutions). This matters for key terms and for delays,
       which both look at the words that were matched exactly.
    2. Among those, reading from the start, two equal words that face each other are always
       paired. Where they differ and there is still a choice, a substitution is preferred, then a
       deletion, then an insertion. So for "a b" against "x y z" the result is sub, sub, ins.

    The same input always gives the same output.

    One exception keeps the function fast. When the two texts have so little in common that the
    search for rule 1 would have to look at more than 250,000 places, rule 1 is dropped for that
    call and the choice at each difference is: deletion, then insertion, then substitution. The
    number of errors is still the smallest possible.

    The distances are computed with bit operations on whole rows at once (Myers' algorithm), so
    3000 words against 3000 words take a few milliseconds. Nothing here is recursive.
    """
    ref = list(reference)
    hyp = list(hypothesis)
    n, m = len(ref), len(hyp)

    steps: list[_Step] = []
    start = 0
    while start < n and start < m and ref[start] == hyp[start]:
        steps.append(("ok", start, start))
        start += 1

    rows, cols = n - start, m - start
    if rows and cols:
        # The grid is indexed by how many words are still to come on each side: cell (i, j) holds
        # the distance between the last i reference words and the last j hypothesis words. Working
        # from the end lets the trace below run forwards through both texts.
        masks: dict[str, int] = {}
        for r in range(rows):
            word = ref[n - 1 - r]
            masks[word] = masks.get(word, 0) | (1 << r)
        full = (1 << rows) - 1
        vp, vn = full, 0
        # Per column j, bit i-1 says: the distance at (i, j) equals the one at (i-1, j-1); is one
        # more than at (i-1, j); is one more than at (i, j-1).
        diag_zero = [0] * (cols + 1)
        vert_plus = [0] * (cols + 1)
        horiz_plus = [0] * (cols + 1)
        get = masks.get
        for c in range(1, cols + 1):
            eq = get(hyp[m - c], 0)
            d0 = ((((eq & vp) + vp) ^ vp) | eq | vn) & full
            hp = (vn | ~(d0 | vp)) & full
            hn = d0 & vp
            x = ((hp << 1) | 1) & full
            vp = ((hn << 1) | ~(d0 | x)) & full
            vn = d0 & x
            diag_zero[c] = d0
            vert_plus[c] = vp
            horiz_plus[c] = hp
        tail = _trace_most_matches(ref, hyp, start, diag_zero, vert_plus, horiz_plus)
        if tail is None:
            tail = _trace_simple(ref, hyp, start, diag_zero, vert_plus, horiz_plus)
        steps.extend(tail)
    else:
        steps.extend(("del", a, None) for a in range(start, n))
        steps.extend(("ins", None, b) for b in range(start, m))

    return [
        Op(kind, None if a is None else ref[a], None if b is None else hyp[b], a, b) for kind, a, b in steps
    ]


def _trace_most_matches(
    ref: Sequence[str],
    hyp: Sequence[str],
    start: int,
    diag_zero: Sequence[int],
    vert_plus: Sequence[int],
    horiz_plus: Sequence[int],
) -> list[_Step] | None:
    """Walk the grid from the first difference and return the steps chosen by rules 1 and 2 of `align`.

    Returns None when more than `_SEARCH_BUDGET` cells lie on alignments with the fewest errors.
    """
    n, m = len(ref), len(hyp)
    rows, cols = n - start, m - start
    width = cols + 1

    # Pass 1: collect every cell that some fewest-error alignment passes through, level by level
    # (the level of a cell is the number of words still to come on both sides together). Equal
    # words are always paired: any alignment that does not pair them can be changed into one that
    # does without more errors or fewer matches, and pairing them keeps this set small (the tests
    # compare the result with a slow exact search). `moves` holds, per cell, the allowed steps in
    # order of preference.
    moves: dict[int, tuple[tuple[str, int], ...]] = {}
    order: list[int] = []
    current: set[int] = {rows * width + cols}
    below: set[int] = set()
    while current or below:
        two_below: set[int] = set()
        for key in current:
            i, j = divmod(key, width)
            if i == 0 or j == 0:
                moves[key] = ()
                continue
            if ref[n - i] == hyp[m - j]:
                moves[key] = (("ok", key - width - 1),)
                two_below.add(key - width - 1)
                continue
            bit = 1 << (i - 1)
            options: list[tuple[str, int]] = []
            if not diag_zero[j] & bit:
                options.append(("sub", key - width - 1))
                two_below.add(key - width - 1)
            if vert_plus[j] & bit:
                options.append(("del", key - width))
                below.add(key - width)
            if horiz_plus[j] & bit:
                options.append(("ins", key - 1))
                below.add(key - 1)
            moves[key] = tuple(options)
        order.extend(current)
        if len(order) > _SEARCH_BUDGET:
            return None
        current, below = below, two_below

    # Pass 2: from the end backwards, the most exact matches that can still be made from each cell.
    best: dict[int, int] = {}
    for key in reversed(order):
        options_here = moves[key]
        if not options_here:
            best[key] = 0
        elif options_here[0][0] == "ok":
            best[key] = best[options_here[0][1]] + 1
        else:
            best[key] = max(best[nxt] for _, nxt in options_here)

    # Pass 3: read forwards and take the first preferred step that still reaches the best count.
    steps: list[_Step] = []
    key = rows * width + cols
    while True:
        i, j = divmod(key, width)
        options_here = moves[key]
        if not options_here:
            steps.extend(("del", a, None) for a in range(n - i, n))
            steps.extend(("ins", None, b) for b in range(m - j, m))
            return steps
        if options_here[0][0] == "ok":
            kind, nxt = options_here[0]
        else:
            target = best[key]
            kind, nxt = next(option for option in options_here if best[option[1]] == target)
        if kind == "del":
            steps.append(("del", n - i, None))
        elif kind == "ins":
            steps.append(("ins", None, m - j))
        else:
            steps.append((kind, n - i, m - j))
        key = nxt


def _trace_simple(
    ref: Sequence[str],
    hyp: Sequence[str],
    start: int,
    diag_zero: Sequence[int],
    vert_plus: Sequence[int],
    horiz_plus: Sequence[int],
) -> list[_Step]:
    """The fallback trace of `align`: pair equal words, otherwise delete, then insert, then substitute."""
    n, m = len(ref), len(hyp)
    i, j = n - start, m - start
    steps: list[_Step] = []
    while i > 0 and j > 0:
        a, b = n - i, m - j
        bit = 1 << (i - 1)
        if ref[a] == hyp[b]:
            steps.append(("ok", a, b))
            i -= 1
            j -= 1
        elif vert_plus[j] & bit:
            steps.append(("del", a, None))
            i -= 1
        elif horiz_plus[j] & bit:
            steps.append(("ins", None, b))
            j -= 1
        else:
            steps.append(("sub", a, b))
            i -= 1
            j -= 1
    steps.extend(("del", a, None) for a in range(n - i, n))
    steps.extend(("ins", None, b) for b in range(m - j, m))
    return steps


# --------------------------------------------------------------- word error rate


@dataclass(frozen=True)
class Wer:
    """The word error rate of one hypothesis against one reference, with its parts."""

    words: int
    """Number of words in the reference."""
    substitutions: int
    deletions: int
    insertions: int
    errors: int
    """substitutions + deletions + insertions."""
    rate: float
    """errors / words. It can be above 1.0 when the hypothesis has many extra words."""


def _wer_from_ops(ops: Sequence[Op]) -> Wer:
    """Count the steps of an alignment into a `Wer`."""
    subs = sum(1 for op in ops if op.kind == "sub")
    dels = sum(1 for op in ops if op.kind == "del")
    ins = sum(1 for op in ops if op.kind == "ins")
    words = sum(1 for op in ops if op.kind != "ins")
    errors = subs + dels + ins
    rate = errors / words if words else float(errors)
    return Wer(words=words, substitutions=subs, deletions=dels, insertions=ins, errors=errors, rate=rate)


def wer(reference: str, hypothesis: str) -> Wer:
    """Word error rate of `hypothesis` against `reference`, both given as ordinary text.

    Both texts go through `normalize` first. rate = errors / words, where words is the number of
    reference words. With an empty reference there is nothing to divide by: the rate is then 0.0
    when the hypothesis is empty too, and otherwise the number of inserted words as a float.
    """
    return _wer_from_ops(align(normalize(reference), normalize(hypothesis)))


# --------------------------------------------------------------------- key terms


@dataclass(frozen=True)
class TermResult:
    """How often one name or piece of jargon was said, and how often the engine got it right."""

    term: str
    """The term as the caller wrote it, for example "System One"."""
    expected: int
    """How many times the term occurs in the reference."""
    found: int
    """How many of those occurrences the engine transcribed exactly, in the right place."""


def _key_terms_from_ops(ref_words: Sequence[str], ops: Sequence[Op], terms: Sequence[str]) -> list[TermResult]:
    """Count the terms in `ref_words` and check each occurrence against the alignment `ops`."""
    matched = [False] * len(ref_words)
    for op in ops:
        if op.kind == "ok" and op.ref_index is not None:
            matched[op.ref_index] = True
    results: list[TermResult] = []
    seen: set[tuple[str, ...]] = set()
    for term in terms:
        parts = tuple(normalize(term))
        if parts in seen:
            continue
        seen.add(parts)
        expected = found = 0
        size = len(parts)
        if size:
            first = parts[0]
            for at in range(len(ref_words) - size + 1):
                if ref_words[at] == first and tuple(ref_words[at : at + size]) == parts:
                    expected += 1
                    if all(matched[at : at + size]):
                        found += 1
        results.append(TermResult(term=term, expected=expected, found=found))
    return results


def key_terms(reference: str, hypothesis: str, terms: Sequence[str]) -> list[TermResult]:
    """Check whether the names and jargon of the talk came out right where they were said.

    A term is one or several words, for example "Jev" or "System One". It is normalised like the
    texts, so case and punctuation do not matter. Each place where the term occurs in the reference
    counts as one expected occurrence (occurrences may overlap). An occurrence is found when the
    alignment of the two texts pairs every one of its words with an equal hypothesis word. Because
    the alignment is used, the term turning up somewhere else in the hypothesis does not count.

    The results come in the order of `terms`. A term that never occurs in the reference is returned
    with expected 0. A term that is given twice (also in a different case or with different
    punctuation) is returned once, with the first spelling, so that it is not counted twice.
    """
    ref_words = normalize(reference)
    return _key_terms_from_ops(ref_words, align(ref_words, normalize(hypothesis)), terms)


def term_recall(results: Sequence[TermResult]) -> float:
    """The share of all expected term occurrences that were found: found / expected over all terms.

    1.0 when nothing was expected, because nothing was missed.
    """
    expected = sum(r.expected for r in results)
    if expected == 0:
        return 1.0
    return sum(r.found for r in results) / expected


# ------------------------------------------------------------------------- delay


@dataclass(frozen=True)
class TimedWord:
    """A reference word and when it was spoken, in seconds on the same clock as the events."""

    word: str
    start: float
    end: float


@dataclass(frozen=True)
class HeardWord:
    """One word of an engine's final hypothesis and when it showed up."""

    word: str
    """The word as `normalize` writes it."""
    first_seen: float
    """Time of the first event that showed this word at its place in the utterance."""
    final_at: float | None
    """Time of the final event of its utterance, or None when the utterance was never finalised."""


class _Utterance:
    """The state of one utterance while the events are replayed."""

    def __init__(self) -> None:
        self.words: list[str] = []
        self.seen: list[float] = []
        self.text = ""
        self.final_at: float | None = None
        self.revisions = 0


def _replay(events: Sequence[TranscriptEvent]) -> list[_Utterance]:
    """Replay the events and return the utterances in the order in which they first appeared.

    The events are put in the order of their arrival time first (events with the same time keep
    the order in which they were given), so a list that was merged or shuffled gives the same
    result as the original one.
    """
    utterances: dict[int, _Utterance] = {}
    for event in sorted(events, key=lambda e: e.t):
        utterance = utterances.get(event.utterance)
        if utterance is None:
            utterance = utterances[event.utterance] = _Utterance()
        elif utterance.final_at is not None:
            # A final freezes the utterance. Whatever arrives for it afterwards is a stray.
            continue
        words = normalize(event.text)
        old = utterance.words
        keep = 0
        limit = min(len(old), len(words))
        while keep < limit and old[keep] == words[keep]:
            keep += 1
        if keep < len(old):
            # Words that were on screen were changed or removed. Count them with an alignment, so
            # that one word inserted in the middle does not count every word after it as changed.
            utterance.revisions += sum(1 for op in align(old[keep:], words[keep:]) if op.kind in ("sub", "del"))
        utterance.seen = utterance.seen[:keep] + [event.t] * (len(words) - keep)
        utterance.words = words
        utterance.text = event.text
        if event.final:
            utterance.final_at = event.t
    return list(utterances.values())


def heard_words(events: Sequence[TranscriptEvent]) -> list[HeardWord]:
    """Replay an engine's events and return its final hypothesis word by word, with times.

    Every word carries the time it FIRST appeared at its place. Successive texts of an utterance
    are compared from the start, as normalised words (so case and punctuation do not matter): the
    unchanged leading words keep their time, and everything from the first difference on gets the
    time of the new event. Every word also carries the time its utterance was finalised, or None
    when it never was.

    Utterances come in the order in which they first appeared. An utterance that never got a final
    still counts, with its last interim text. An interim or a second final for an utterance that
    was already finalised is ignored. Events are replayed in the order of their time `t`.
    """
    return [
        HeardWord(word=word, first_seen=seen, final_at=utterance.final_at)
        for utterance in _replay(events)
        for word, seen in zip(utterance.words, utterance.seen)
    ]


def final_text(events: Sequence[TranscriptEvent]) -> str:
    """The engine's final hypothesis as it wrote it, with its own capitals and punctuation.

    The last text of every utterance (the final one, or the last interim when there was no final),
    joined with single spaces in the order in which the utterances first appeared.
    """
    return " ".join(part for part in (" ".join(u.text.split()) for u in _replay(events)) if part)


def revisions(events: Sequence[TranscriptEvent]) -> int:
    """How much the text flickers: the number of shown words that a later event changed or removed.

    Each event of an utterance is compared with the text shown before it. Every word that was
    already shown and is replaced by another word, or is gone, counts once. New words do not count,
    whether they are added at the end or in the middle, and neither do changes of case or
    punctuation. Events for an utterance that was already finalised are ignored.
    """
    return sum(utterance.revisions for utterance in _replay(events))


@dataclass(frozen=True)
class Delay:
    """How long after a word was spoken it appeared, summarised over the correctly recognised words.

    All times are in seconds, measured from the END of the spoken word. A value can be negative
    when an engine shows a word before the speaker has finished it.
    """

    count: int
    """Number of words that were matched and timed."""
    first_median: float
    first_p90: float
    first_max: float
    final_median: float | None
    """None when none of the matched words belongs to a finalised utterance. The same holds for the other two."""
    final_p90: float | None
    final_max: float | None


def _percentile(values: Sequence[float], percent: float) -> float:
    """The percentile by the nearest-rank method: the value at position ceil(percent / 100 * N), counted from 1."""
    ordered = sorted(values)
    rank = max(1, math.ceil(percent / 100.0 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def _spread(words: Sequence[TimedWord] | Sequence[HeardWord]) -> tuple[list[str], list[int]]:
    """Normalise the words of timed items. Returns the words and, for each, the index of its item.

    An item can hold several words ("state-of-the-art") or none (a lone dash), so the alignment
    cannot simply use one word per item.
    """
    out: list[str] = []
    owner: list[int] = []
    for index, item in enumerate(words):
        for part in normalize(item.word):
            out.append(part)
            owner.append(index)
    return out, owner


def delay(reference: Sequence[TimedWord], heard: Sequence[HeardWord]) -> Delay | None:
    """Measure how long after each word was spoken the engine showed it and finalised it.

    The reference words are aligned with the heard words (see `align`). For every word that was
    recognised correctly: first = first_seen - end of the spoken word, final = final_at - end of
    the spoken word. Words of utterances that were never finalised have no final value and are left
    out of the three final figures. Returns None when no word matched.

    The median is the middle value, or the mean of the two middle values when their number is
    even. The 90th percentile uses the nearest-rank method: with N values sorted from small to
    large it is the value at position ceil(0.9 * N), counted from 1. So it is always one of the
    measured values, and with fewer than ten values it is the largest one.

    The reference times and the event times must come from the same clock.
    """
    ref_words, ref_owner = _spread(reference)
    hyp_words, hyp_owner = _spread(heard)
    firsts: list[float] = []
    finals: list[float] = []
    for op in align(ref_words, hyp_words):
        if op.kind != "ok" or op.ref_index is None or op.hyp_index is None:
            continue
        spoken = reference[ref_owner[op.ref_index]]
        shown = heard[hyp_owner[op.hyp_index]]
        firsts.append(shown.first_seen - spoken.end)
        if shown.final_at is not None:
            finals.append(shown.final_at - spoken.end)
    if not firsts:
        return None
    return Delay(
        count=len(firsts),
        first_median=statistics.median(firsts),
        first_p90=_percentile(firsts, 90),
        first_max=max(firsts),
        final_median=statistics.median(finals) if finals else None,
        final_p90=_percentile(finals, 90) if finals else None,
        final_max=max(finals) if finals else None,
    )


# ------------------------------------------------------------------------ report


@dataclass(frozen=True)
class EngineReport:
    """Everything that was measured for one engine on one recording."""

    engine: str
    wer: Wer
    terms: tuple[TermResult, ...]
    term_recall: float
    delay: Delay | None
    """None when no reference timings were given or no word matched."""
    revisions: int
    events: int
    """Number of transcript events the engine produced."""
    text: str
    """The engine's final hypothesis as it wrote it (see `final_text`)."""


def score_engine(
    engine: str,
    events: Sequence[TranscriptEvent],
    reference_text: str,
    terms: Sequence[str],
    reference_words: Sequence[TimedWord] | None = None,
) -> EngineReport:
    """Measure one engine: word error rate, key terms, delay and revisions.

    `events` is everything the engine produced for the recording. `reference_text` is what was
    read. `terms` are the names and jargon to check. `reference_words` gives the time at which each
    reference word was spoken; without it (or when it is empty) no delay is measured.

    The hypothesis is the engine's final text: the words of `heard_words(events)`.
    """
    heard = heard_words(events)
    ref_words = normalize(reference_text)
    ops = align(ref_words, [word.word for word in heard])
    results = tuple(_key_terms_from_ops(ref_words, ops, terms))
    return EngineReport(
        engine=engine,
        wer=_wer_from_ops(ops),
        terms=results,
        term_recall=term_recall(results),
        delay=delay(reference_words, heard) if reference_words else None,
        revisions=revisions(events),
        events=len(events),
        text=final_text(events),
    )


def _number(value: float | None) -> float | None:
    """A float that JSON can hold: None stays None, and infinity or not-a-number become None."""
    if value is None or not math.isfinite(value):
        return None
    return float(value)


def report_to_dict(report: EngineReport) -> dict[str, Any]:
    """Turn a report into plain JSON data: dictionaries, lists, strings, numbers and None only."""
    d = report.delay
    return {
        "engine": report.engine,
        "wer": {
            "words": report.wer.words,
            "substitutions": report.wer.substitutions,
            "deletions": report.wer.deletions,
            "insertions": report.wer.insertions,
            "errors": report.wer.errors,
            "rate": _number(report.wer.rate),
        },
        "terms": [{"term": t.term, "expected": t.expected, "found": t.found} for t in report.terms],
        "term_recall": _number(report.term_recall),
        "delay": None
        if d is None
        else {
            "count": d.count,
            "first_median": _number(d.first_median),
            "first_p90": _number(d.first_p90),
            "first_max": _number(d.first_max),
            "final_median": _number(d.final_median),
            "final_p90": _number(d.final_p90),
            "final_max": _number(d.final_max),
        },
        "revisions": report.revisions,
        "events": report.events,
        "text": report.text,
    }


_TABLE_WIDTH = 100
_LABEL_WIDTH = 30
_MIN_COLUMN = 12
_MAX_NAME = 24


def _percent(value: float) -> str:
    """A share as a percentage with one decimal, for example "12.5 %"."""
    return f"{value * 100:.1f} %"


def _seconds(value: float | None) -> str:
    """A time in seconds with two decimals, or "not measured"."""
    return "not measured" if value is None else f"{value:.2f} s"


def _short_name(name: str) -> str:
    """An engine name that fits a column header."""
    name = " ".join(name.split()) or "(no name)"
    return name if len(name) <= _MAX_NAME else name[: _MAX_NAME - 3] + "..."


def format_table(reports: Sequence[EngineReport]) -> str:
    """A plain text table that compares the engines side by side, at most 100 characters wide.

    One column per engine and one row per measurement: word error rate in percent, reference
    words, substitutions, deletions, insertions, key-term recall, delay to first appearance and to
    final (median and 90th percentile), the number of words that were timed, revisions and events.
    Under the table, the key terms each engine missed. When there are more engines than fit in 100
    characters, the table continues in a second block.
    """
    if not reports:
        return "No engines were measured."

    def delay_cell(report: EngineReport, name: str) -> str:
        return _seconds(None if report.delay is None else getattr(report.delay, name))

    def terms_cell(report: EngineReport) -> str:
        expected = sum(t.expected for t in report.terms)
        return "none expected" if expected == 0 else f"{sum(t.found for t in report.terms)} of {expected}"

    rows: list[tuple[str, list[str]]] = [
        ("Word error rate", [_percent(r.wer.rate) for r in reports]),
        ("Reference words", [str(r.wer.words) for r in reports]),
        ("Substitutions", [str(r.wer.substitutions) for r in reports]),
        ("Deletions", [str(r.wer.deletions) for r in reports]),
        ("Insertions", [str(r.wer.insertions) for r in reports]),
        ("Key-term recall", [_percent(r.term_recall) for r in reports]),
        ("Key terms found", [terms_cell(r) for r in reports]),
        ("First shown after, median", [delay_cell(r, "first_median") for r in reports]),
        ("First shown after, 90th pct.", [delay_cell(r, "first_p90") for r in reports]),
        ("Final after, median", [delay_cell(r, "final_median") for r in reports]),
        ("Final after, 90th pct.", [delay_cell(r, "final_p90") for r in reports]),
        ("Words timed", [str(r.delay.count) if r.delay is not None else "0" for r in reports]),
        ("Revisions", [str(r.revisions) for r in reports]),
        ("Events", [str(r.events) for r in reports]),
    ]
    names = [_short_name(r.engine) for r in reports]
    widths = [max(_MIN_COLUMN, len(name), *(len(cells[i]) for _, cells in rows)) for i, name in enumerate(names)]

    # Split the engines into blocks that fit the width. One engine always fits.
    blocks: list[list[int]] = [[]]
    used = _LABEL_WIDTH
    for i, width in enumerate(widths):
        if blocks[-1] and used + 2 + width > _TABLE_WIDTH:
            blocks.append([])
            used = _LABEL_WIDTH
        blocks[-1].append(i)
        used += 2 + width

    lines: list[str] = []
    for block in blocks:
        if lines:
            lines.append("")
        lines.append((" " * _LABEL_WIDTH + "".join("  " + names[i].rjust(widths[i]) for i in block)).rstrip())
        lines.append("-" * (_LABEL_WIDTH + sum(2 + widths[i] for i in block)))
        for label, cells in rows:
            lines.append(label.ljust(_LABEL_WIDTH) + "".join("  " + cells[i].rjust(widths[i]) for i in block))

    lines.append("")
    lines.append("Key terms missed (found of expected)")
    for name, report in zip(names, reports):
        missed = [f"{t.term} ({t.found} of {t.expected})" for t in report.terms if t.found < t.expected]
        if missed:
            body = ", ".join(missed)
        elif any(t.expected for t in report.terms):
            body = "none"
        else:
            body = "no key terms occur in the reference"
        lines.extend(
            textwrap.wrap(
                f"{name}: {body}",
                width=_TABLE_WIDTH,
                initial_indent="  ",
                subsequent_indent="      ",
                break_long_words=True,
            )
        )
    return "\n".join(lines)
