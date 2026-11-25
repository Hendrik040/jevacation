"""Tests for director.bench.metrics: word error rate, key terms, delay and the comparison table."""

from __future__ import annotations

import itertools
import json
import random
import time
from typing import Sequence

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from director.bench import metrics
from director.bench.metrics import (
    Delay,
    EngineReport,
    HeardWord,
    Op,
    TermResult,
    TimedWord,
    Wer,
    align,
    delay,
    final_text,
    format_table,
    heard_words,
    key_terms,
    normalize,
    report_to_dict,
    revisions,
    score_engine,
    term_recall,
    wer,
)
from director.types import TranscriptEvent


def ev(text: str, t: float, final: bool = False, utterance: int = 0) -> TranscriptEvent:
    """A transcript event with short arguments."""
    return TranscriptEvent(text=text, final=final, t=t, utterance=utterance)


def kinds(ops: Sequence[Op]) -> list[str]:
    """The kinds of an alignment, in order."""
    return [op.kind for op in ops]


Steps = list[tuple[str, int | None, int | None]]


def slow_exact_alignment(ref: Sequence[str], hyp: Sequence[str]) -> tuple[Steps, int]:
    """The documented rule of `align`, written the slow and obvious way, plus the edit distance.

    Cost is the pair (errors, substitutions), smallest first, which means: fewest errors, then most
    exact matches. Reading forwards: pair equal words, else substitute, else delete, else insert.
    """
    n, m = len(ref), len(hyp)
    cost: list[list[tuple[int, int]]] = [[(0, 0)] * (m + 1) for _ in range(n + 1)]
    for i in range(n, -1, -1):
        for j in range(m, -1, -1):
            if i == n:
                cost[i][j] = (m - j, 0)
            elif j == m:
                cost[i][j] = (n - i, 0)
            else:
                e, s = cost[i + 1][j + 1]
                diagonal = (e, s) if ref[i] == hyp[j] else (e + 1, s + 1)
                deletion = (cost[i + 1][j][0] + 1, cost[i + 1][j][1])
                insertion = (cost[i][j + 1][0] + 1, cost[i][j + 1][1])
                cost[i][j] = min(diagonal, deletion, insertion)
    steps: list[tuple[str, int | None, int | None]] = []
    i = j = 0
    while i < n or j < m:
        here = cost[i][j]
        if i < n and j < m and ref[i] == hyp[j]:
            steps.append(("ok", i, j))
            i, j = i + 1, j + 1
        elif i < n and j < m and (cost[i + 1][j + 1][0] + 1, cost[i + 1][j + 1][1] + 1) == here:
            steps.append(("sub", i, j))
            i, j = i + 1, j + 1
        elif i < n and (cost[i + 1][j][0] + 1, cost[i + 1][j][1]) == here:
            steps.append(("del", i, None))
            i += 1
        else:
            steps.append(("ins", None, j))
            j += 1
    return steps, cost[0][0][0]


def as_steps(ops: Sequence[Op]) -> Steps:
    """An alignment as (kind, reference index, hypothesis index) triples."""
    return [(op.kind, op.ref_index, op.hyp_index) for op in ops]


# ------------------------------------------------------------------- normalize


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("Hello, World!", ["hello", "world"]),
        ("  a \n\t b  ", ["a", "b"]),
        ("", []),
        ("   ", []),
        ("?!... — ¿", []),
        ("don't", ["don't"]),
        ("don’t", ["don't"]),
        ("'quoted' “words”", ["quoted", "words"]),
        ("the dogs' bowl", ["the", "dogs", "bowl"]),
        ("'tis", ["tis"]),
        ("state-of-the-art", ["state", "of", "the", "art"]),
        ("and/or", ["and", "or"]),
        ("word—word", ["word", "word"]),
        ("U.S.", ["us"]),
        ("1,000", ["1000"]),
        ("3 three", ["3", "three"]),
        ("ＴｙｐｅＳａｆｅ", ["typesafe"]),
        ("ﬁne", ["fine"]),
        ("日本語 テスト", ["日本語", "テスト"]),
        ("Über Straße", ["über", "straße"]),
        ("Jev \U0001f600 Noul", ["jev", "noul"]),
        ("100%", ["100"]),
    ],
)
def test_normalize_examples(text: str, words: list[str]) -> None:
    assert normalize(text) == words


def test_normalize_composed_and_decomposed_accents_are_equal() -> None:
    assert normalize("Café") == normalize("Café") == ["café"]


def test_normalize_very_long_text() -> None:
    words = normalize("Jev, " * 20000)
    assert len(words) == 20000
    assert set(words) == {"jev"}


@given(st.text(max_size=60))
def test_normalize_is_stable_and_clean(text: str) -> None:
    words = normalize(text)
    assert normalize(" ".join(words)) == words
    for word in words:
        assert word
        assert not any(ch.isspace() for ch in word)
        assert not word.startswith("'") and not word.endswith("'")
        assert not any(ch in word for ch in ".,;:!?-/\"()")


# ----------------------------------------------------------------------- align


def test_align_identical_lists() -> None:
    ops = align(["a", "b", "c"], ["a", "b", "c"])
    assert ops == [Op("ok", "a", "a", 0, 0), Op("ok", "b", "b", 1, 1), Op("ok", "c", "c", 2, 2)]


def test_align_empty_cases() -> None:
    assert align([], []) == []
    assert align([], ["x", "y"]) == [Op("ins", None, "x", None, 0), Op("ins", None, "y", None, 1)]
    assert align(["x", "y"], []) == [Op("del", "x", None, 0, None), Op("del", "y", None, 1, None)]


def test_align_substitution_in_the_middle() -> None:
    ops = align(["a", "b", "c"], ["a", "x", "c"])
    assert ops == [Op("ok", "a", "a", 0, 0), Op("sub", "b", "x", 1, 1), Op("ok", "c", "c", 2, 2)]


def test_align_deletion_and_insertion() -> None:
    assert kinds(align("the cat sat".split(), "the sat".split())) == ["ok", "del", "ok"]
    assert as_steps(align("the sat".split(), "the cat sat".split())) == [("ok", 0, 0), ("ins", None, 1), ("ok", 1, 2)]


def test_align_prefers_substitution_then_deletion_then_insertion() -> None:
    assert kinds(align(["a", "b"], ["x", "y", "z"])) == ["sub", "sub", "ins"]
    assert kinds(align(["a", "b", "c"], ["x", "y"])) == ["sub", "sub", "del"]


def test_align_takes_the_most_exact_matches_among_equal_error_counts() -> None:
    # Two substitutions and "delete, match, insert" both cost two errors. Only the second keeps a match.
    ops = align(["a", "b"], ["b", "a"])
    assert as_steps(ops) == [("del", 0, None), ("ok", 1, 0), ("ins", None, 1)]


def test_align_accepts_tuples_and_does_not_change_its_input() -> None:
    ref, hyp = ("a", "b"), ("a", "c")
    assert kinds(align(ref, hyp)) == ["ok", "sub"]
    assert ref == ("a", "b") and hyp == ("a", "c")


def test_align_matches_the_slow_exact_rule_on_every_short_input() -> None:
    sequences = [list(s) for size in range(5) for s in itertools.product("ab", repeat=size)]
    sequences += [list(s) for size in range(4) for s in itertools.product("abc", repeat=size)]
    checked = 0
    for ref in sequences:
        for hyp in sequences:
            assert as_steps(align(ref, hyp)) == slow_exact_alignment(ref, hyp)[0], (ref, hyp)
            checked += 1
    assert checked > 4000


def test_align_matches_the_slow_exact_rule_on_random_input() -> None:
    rnd = random.Random(7)
    for _ in range(300):
        size = rnd.choice([2, 3, 5, 20])
        ref = [str(rnd.randrange(size)) for _ in range(rnd.randrange(0, 70))]
        hyp = [str(rnd.randrange(size)) for _ in range(rnd.randrange(0, 70))]
        assert as_steps(align(ref, hyp)) == slow_exact_alignment(ref, hyp)[0], (ref, hyp)


def test_align_is_deterministic() -> None:
    rnd = random.Random(3)
    ref = [str(rnd.randrange(6)) for _ in range(200)]
    hyp = [str(rnd.randrange(6)) for _ in range(180)]
    assert align(ref, hyp) == align(list(ref), list(hyp))


def test_align_speed_3000_against_3000_words() -> None:
    rnd = random.Random(5)
    for vocabulary in (2, 60, 2000):
        ref = [f"w{rnd.randrange(vocabulary)}" for _ in range(3000)]
        hyp = [f"w{rnd.randrange(vocabulary)}" for _ in range(3000)]
        began = time.perf_counter()
        ops = align(ref, hyp)
        took = time.perf_counter() - began
        assert took < 1.0, f"align took {took:.2f} s with a vocabulary of {vocabulary} words"
        assert sum(1 for op in ops if op.kind != "ins") == 3000
        assert sum(1 for op in ops if op.kind != "del") == 3000


def test_align_speed_on_a_realistic_transcript() -> None:
    rnd = random.Random(9)
    ref = [f"w{rnd.randrange(800)}" for _ in range(4000)]
    hyp: list[str] = []
    for word in ref:
        roll = rnd.random()
        if roll < 0.04:
            continue
        hyp.append("zz" + word if roll < 0.09 else word)
        if roll > 0.98:
            hyp.append("extra")
    began = time.perf_counter()
    ops = align(ref, hyp)
    assert time.perf_counter() - began < 1.0
    assert sum(1 for op in ops if op.kind == "ok") > 3500


@pytest.mark.parametrize(("ref_size", "hyp_size"), [(3000, 1500), (1500, 3000), (3000, 3000), (1, 3000)])
def test_align_long_texts_with_nothing_in_common_stay_fast_and_minimal(ref_size: int, hyp_size: int) -> None:
    began = time.perf_counter()
    ops = align(["a"] * ref_size, ["b"] * hyp_size)
    assert time.perf_counter() - began < 2.0
    assert sum(1 for op in ops if op.kind != "ok") == max(ref_size, hyp_size)
    assert sum(1 for op in ops if op.kind in ("sub", "del")) == ref_size
    assert sum(1 for op in ops if op.kind in ("sub", "ins")) == hyp_size


def test_align_fallback_rule_still_has_the_fewest_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metrics, "_SEARCH_BUDGET", 2)
    rnd = random.Random(11)
    for _ in range(200):
        size = rnd.choice([2, 3, 8])
        ref = [str(rnd.randrange(size)) for _ in range(rnd.randrange(0, 50))]
        hyp = [str(rnd.randrange(size)) for _ in range(rnd.randrange(0, 50))]
        ops = align(ref, hyp)
        assert sum(1 for op in ops if op.kind != "ok") == slow_exact_alignment(ref, hyp)[1]
        assert [op.ref for op in ops if op.ref_index is not None] == ref
        assert [op.hyp for op in ops if op.hyp_index is not None] == hyp
    # The fallback order is deletion, insertion, substitution.
    assert kinds(align(["a", "b"], ["b", "a"])) == ["del", "ok", "ins"]


word_lists = st.lists(st.sampled_from(["a", "b", "c", "jev", "noul"]), max_size=40)


@given(word_lists, word_lists)
def test_align_properties(ref: list[str], hyp: list[str]) -> None:
    ops = align(ref, hyp)
    count = {kind: sum(1 for op in ops if op.kind == kind) for kind in ("ok", "sub", "del", "ins")}
    assert sum(count.values()) == len(ops)
    assert count["ok"] + count["sub"] + count["del"] == len(ref)
    assert count["ok"] + count["sub"] + count["ins"] == len(hyp)
    errors = count["sub"] + count["del"] + count["ins"]
    assert abs(len(ref) - len(hyp)) <= errors <= max(len(ref), len(hyp))
    assert errors == slow_exact_alignment(ref, hyp)[1]
    # Both lists are read from start to end, once, and every step is labelled truthfully.
    assert [op.ref_index for op in ops if op.ref_index is not None] == list(range(len(ref)))
    assert [op.hyp_index for op in ops if op.hyp_index is not None] == list(range(len(hyp)))
    for op in ops:
        if op.kind == "ok":
            assert op.ref == op.hyp == ref[op.ref_index] == hyp[op.hyp_index]
        elif op.kind == "sub":
            assert op.ref != op.hyp and op.ref == ref[op.ref_index] and op.hyp == hyp[op.hyp_index]
        elif op.kind == "del":
            assert op.hyp is None and op.hyp_index is None and op.ref == ref[op.ref_index]
        else:
            assert op.ref is None and op.ref_index is None and op.hyp == hyp[op.hyp_index]


# ------------------------------------------------------------------------- wer


def test_wer_classic_substitution_and_deletion() -> None:
    result = wer("The cat sat on the mat.", "the cat sit on mat")
    assert result == Wer(words=6, substitutions=1, deletions=1, insertions=0, errors=2, rate=pytest.approx(2 / 6))


def test_wer_insertion() -> None:
    result = wer("the cat sat on the mat", "the big cat sat on the mat")
    assert (result.substitutions, result.deletions, result.insertions) == (0, 0, 1)
    assert result.rate == pytest.approx(1 / 6)


def test_wer_ignores_case_and_punctuation() -> None:
    result = wer("Jev answers. Plain code decides!", "jev answers plain code decides")
    assert result.errors == 0 and result.rate == 0.0 and result.words == 5


def test_wer_everything_wrong_is_one_hundred_percent() -> None:
    result = wer("one two three", "four five six")
    assert result == Wer(words=3, substitutions=3, deletions=0, insertions=0, errors=3, rate=1.0)


def test_wer_empty_reference_and_hypothesis() -> None:
    assert wer("", "") == Wer(words=0, substitutions=0, deletions=0, insertions=0, errors=0, rate=0.0)
    assert wer("...", " !? ") == Wer(words=0, substitutions=0, deletions=0, insertions=0, errors=0, rate=0.0)


def test_wer_empty_reference_counts_inserted_words() -> None:
    result = wer("", "three extra words")
    assert result == Wer(words=0, substitutions=0, deletions=0, insertions=3, errors=3, rate=3.0)
    assert isinstance(result.rate, float)


def test_wer_empty_hypothesis_deletes_everything() -> None:
    assert wer("two words", "") == Wer(words=2, substitutions=0, deletions=2, insertions=0, errors=2, rate=1.0)


def test_wer_hypothesis_far_longer_than_reference() -> None:
    result = wer("hello", "hello " + "blah " * 50)
    assert result.insertions == 50 and result.substitutions == 0 and result.deletions == 0
    assert result.rate == 50.0


def test_wer_digit_against_spelled_number_is_an_error() -> None:
    assert wer("I asked 3 questions", "I asked three questions").substitutions == 1


def test_wer_unicode_text() -> None:
    assert wer("Café 日本語 naïve", "café 日本語 naive").errors == 1


def test_wer_hyphenated_word_equals_separate_words() -> None:
    assert wer("a state-of-the-art model", "a state of the art model").errors == 0


texts = st.text(alphabet=st.sampled_from(list("abcJN o'-.,3é日 ")), max_size=80)


@given(texts)
def test_wer_of_a_text_against_itself_has_no_errors(text: str) -> None:
    result = wer(text, text)
    assert result.errors == 0 and result.rate == 0.0
    assert result.words == len(normalize(text))


@given(texts, texts)
def test_wer_properties(reference: str, hypothesis: str) -> None:
    result = wer(reference, hypothesis)
    ref_size, hyp_size = len(normalize(reference)), len(normalize(hypothesis))
    assert result.words == ref_size
    assert result.errors == result.substitutions + result.deletions + result.insertions
    assert abs(ref_size - hyp_size) <= result.errors <= max(ref_size, hyp_size)
    assert result.insertions - result.deletions == hyp_size - ref_size
    if ref_size:
        assert result.rate == pytest.approx(result.errors / ref_size)
    else:
        assert result.rate == float(hyp_size)


# ------------------------------------------------------------------- key terms


def test_key_terms_found_substituted_and_absent() -> None:
    results = key_terms("Jev answers a Noul.", "jev answers a null", ["Jev", "Noul", "TypeSafe"])
    assert results == [TermResult("Jev", 1, 1), TermResult("Noul", 1, 0), TermResult("TypeSafe", 0, 0)]


def test_key_terms_term_in_the_wrong_place_does_not_count() -> None:
    reference = "ask Jev now then stop here please"
    hypothesis = "ask Jeff now then stop here please Jev"
    assert "jev" in normalize(hypothesis)
    assert key_terms(reference, hypothesis, ["Jev"]) == [TermResult("Jev", 1, 0)]


def test_key_terms_counts_every_occurrence() -> None:
    reference = "Jev is fast. Jev is cheap. Ask Jev."
    hypothesis = "Jev is fast. Jeff is cheap. Ask Jev."
    assert key_terms(reference, hypothesis, ["Jev"]) == [TermResult("Jev", 3, 2)]


def test_key_terms_multi_word_term_needs_every_word() -> None:
    reference = "System One is fast. System One is cheap."
    hypothesis = "system one is fast system won is cheap"
    assert key_terms(reference, hypothesis, ["System One"]) == [TermResult("System One", 2, 1)]


def test_key_terms_multi_word_term_is_normalised_like_the_text() -> None:
    assert key_terms("a fan-out of questions", "a fan out of questions", ["Fan-Out"]) == [TermResult("Fan-Out", 1, 1)]
    assert key_terms("a fan-out of questions", "a fanout of questions", ["fan out"]) == [TermResult("fan out", 1, 0)]


def test_key_terms_overlapping_occurrences() -> None:
    assert key_terms("no no no", "no no no", ["no no"]) == [TermResult("no no", 2, 2)]


def test_key_terms_empty_inputs() -> None:
    assert key_terms("Jev", "Jev", []) == []
    assert key_terms("", "", ["Jev"]) == [TermResult("Jev", 0, 0)]
    assert key_terms("", "Jev Jev", ["Jev"]) == [TermResult("Jev", 0, 0)]
    assert key_terms("Jev", "", ["Jev"]) == [TermResult("Jev", 1, 0)]
    assert key_terms("Jev", "Jev", ["", "..."]) == [TermResult("", 0, 0)]


def test_key_terms_repeated_term_is_returned_once() -> None:
    results = key_terms("Jev and Noul", "Jev and Noul", ["Jev", "jev", "Noul", "JEV!"])
    assert results == [TermResult("Jev", 1, 1), TermResult("Noul", 1, 1)]


def test_key_terms_term_longer_than_the_reference() -> None:
    assert key_terms("Jev", "Jev", ["Jev by TypeSafe"]) == [TermResult("Jev by TypeSafe", 0, 0)]


def test_key_terms_unicode_term() -> None:
    assert key_terms("das Café ist offen", "das café ist offen", ["CAFÉ"]) == [TermResult("CAFÉ", 1, 1)]


def test_term_recall() -> None:
    assert term_recall([]) == 1.0
    assert term_recall([TermResult("x", 0, 0)]) == 1.0
    assert term_recall([TermResult("a", 3, 2), TermResult("b", 1, 0)]) == 0.5
    assert term_recall([TermResult("a", 2, 2), TermResult("b", 0, 0)]) == 1.0
    assert term_recall([TermResult("a", 4, 0)]) == 0.0


@given(texts, texts)
def test_key_terms_never_finds_more_than_expected(reference: str, hypothesis: str) -> None:
    results = key_terms(reference, hypothesis, ["a", "J", "a b", "日"])
    assert [r.term for r in results] == ["a", "J", "a b", "日"]
    for result in results:
        assert 0 <= result.found <= result.expected
    assert 0.0 <= term_recall(results) <= 1.0
    perfect = key_terms(reference, reference, ["a", "J", "a b", "日"])
    assert all(r.found == r.expected for r in perfect)
    assert [r.expected for r in perfect] == [r.expected for r in results]


# ----------------------------------------------------------------- heard words

FLICKER = [
    ev("hello", 1.0),
    ev("hello world", 1.5),
    ev("hello word is", 2.0),
    ev("Hello, world is here.", 3.0, final=True),
]


def test_heard_words_times_follow_the_first_difference() -> None:
    assert heard_words(FLICKER) == [
        HeardWord("hello", 1.0, 3.0),
        HeardWord("world", 3.0, 3.0),
        HeardWord("is", 3.0, 3.0),
        HeardWord("here", 3.0, 3.0),
    ]


def test_heard_words_growing_text_keeps_the_time_of_each_word() -> None:
    events = [ev("so", 1.0), ev("so Jev", 1.4), ev("So, Jev answers", 2.0), ev("So, Jev answers.", 2.5, final=True)]
    expected = [HeardWord("so", 1.0, 2.5), HeardWord("jev", 1.4, 2.5), HeardWord("answers", 2.0, 2.5)]
    assert heard_words(events) == expected


def test_heard_words_case_and_punctuation_changes_keep_the_time() -> None:
    events = [ev("hello world", 1.0), ev("Hello, World!", 2.0), ev("HELLO WORLD", 3.0, final=True)]
    assert heard_words(events) == [HeardWord("hello", 1.0, 3.0), HeardWord("world", 1.0, 3.0)]


def test_heard_words_without_a_final_still_counts() -> None:
    events = [ev("never", 1.0), ev("never finished", 2.0)]
    assert heard_words(events) == [HeardWord("never", 1.0, None), HeardWord("finished", 2.0, None)]


def test_heard_words_final_only_engine() -> None:
    events = [ev("one two", 4.0, final=True, utterance=0), ev("three", 9.0, final=True, utterance=1)]
    assert heard_words(events) == [HeardWord("one", 4.0, 4.0), HeardWord("two", 4.0, 4.0), HeardWord("three", 9.0, 9.0)]


def test_heard_words_ignores_events_after_the_final() -> None:
    events = [ev("done", 1.0, final=True), ev("done and more", 2.0), ev("something else", 3.0, final=True)]
    assert heard_words(events) == [HeardWord("done", 1.0, 1.0)]


def test_heard_words_interleaved_utterances_come_in_order_of_first_appearance() -> None:
    events = [
        ev("second", 1.0, utterance=7),
        ev("first", 1.5, utterance=2),
        ev("second one", 2.0, final=True, utterance=7),
        ev("first one", 2.5, final=True, utterance=2),
    ]
    assert [w.word for w in heard_words(events)] == ["second", "one", "first", "one"]
    assert [w.final_at for w in heard_words(events)] == [2.0, 2.0, 2.5, 2.5]


def test_heard_words_shuffled_events_give_the_same_result() -> None:
    shuffled = [FLICKER[3], FLICKER[1], FLICKER[0], FLICKER[2]]
    assert heard_words(shuffled) == heard_words(FLICKER)
    assert revisions(shuffled) == revisions(FLICKER)
    assert final_text(shuffled) == final_text(FLICKER)


def test_heard_words_repeated_events_change_nothing() -> None:
    doubled = [event for event in FLICKER for _ in range(2)]
    assert heard_words(doubled) == heard_words(FLICKER)
    assert revisions(doubled) == revisions(FLICKER)


def test_heard_words_empty_input_and_empty_text() -> None:
    assert heard_words([]) == []
    assert heard_words([ev("", 1.0), ev("...", 2.0, final=True)]) == []
    # A final that takes the words back leaves nothing.
    assert heard_words([ev("noise", 1.0), ev("", 2.0, final=True)]) == []


def test_heard_words_shrinking_text_drops_the_words() -> None:
    assert heard_words([ev("a b c", 1.0), ev("a", 2.0)]) == [HeardWord("a", 1.0, None)]


def test_heard_words_hyphenated_and_unicode_words() -> None:
    events = [ev("Fan-out 日本語", 1.0), ev("Fan-out 日本語 café", 2.0, final=True)]
    assert heard_words(events) == [
        HeardWord("fan", 1.0, 2.0),
        HeardWord("out", 1.0, 2.0),
        HeardWord("日本語", 1.0, 2.0),
        HeardWord("café", 2.0, 2.0),
    ]


def test_final_text_keeps_the_engine_spelling() -> None:
    events = FLICKER + [ev("  So  Jev ", 5.0, utterance=1), ev("", 6.0, final=True, utterance=2)]
    assert final_text(events) == "Hello, world is here. So Jev"
    assert final_text([]) == ""


# ------------------------------------------------------------------- revisions


def test_revisions_counts_changed_words() -> None:
    # "world" became "word" (1), then "word" became "world" again in the final (1).
    assert revisions(FLICKER) == 2


def test_revisions_zero_when_text_only_grows() -> None:
    assert revisions([ev("a", 1.0), ev("a b", 2.0), ev("A, b c.", 3.0, final=True)]) == 0
    assert revisions([]) == 0
    assert revisions([ev("only a final", 1.0, final=True)]) == 0


def test_revisions_counts_removed_words() -> None:
    assert revisions([ev("a b c", 1.0), ev("a", 2.0)]) == 2
    assert revisions([ev("a b c", 1.0), ev("", 2.0, final=True)]) == 3


def test_revisions_word_added_in_the_middle_is_not_a_revision() -> None:
    assert revisions([ev("a c d", 1.0), ev("a b c d", 2.0)]) == 0


def test_revisions_whole_text_replaced() -> None:
    assert revisions([ev("recognise speech", 1.0), ev("wreck a nice beach", 2.0)]) == 2


def test_revisions_adds_up_over_utterances_and_ignores_events_after_a_final() -> None:
    events = [
        ev("x y", 1.0, utterance=0),
        ev("x z", 2.0, final=True, utterance=0),
        ev("q", 3.0, utterance=0),
        ev("m n", 4.0, utterance=1),
        ev("k n", 5.0, utterance=1),
    ]
    assert revisions(events) == 2


# ----------------------------------------------------------------------- delay


def test_delay_with_known_numbers() -> None:
    reference = [TimedWord("Hello", 0.0, 0.4), TimedWord("world", 0.5, 0.9), TimedWord("again", 1.0, 1.5)]
    result = delay(reference, heard_words(FLICKER))
    # hello: first 1.0 - 0.4, final 3.0 - 0.4. world: first 3.0 - 0.9, final 3.0 - 0.9. "again" was not heard.
    assert result is not None
    assert result.count == 2
    assert result.first_median == pytest.approx(1.35)
    assert result.first_p90 == pytest.approx(2.1)
    assert result.first_max == pytest.approx(2.1)
    assert result.final_median == pytest.approx(2.35)
    assert result.final_p90 == pytest.approx(2.6)
    assert result.final_max == pytest.approx(2.6)


def test_delay_median_and_nearest_rank_percentile_on_ten_and_eleven_words() -> None:
    for size, p90 in ((10, 9.0), (11, 10.0), (1, 1.0), (9, 9.0), (20, 18.0)):
        reference = [TimedWord(f"w{i}", float(i), float(i)) for i in range(size)]
        heard = [HeardWord(f"w{i}", i + float(i + 1), i + 2.0 * (i + 1)) for i in range(size)]
        result = delay(reference, heard)
        assert result is not None
        assert result.count == size
        assert result.first_median == pytest.approx((size + 1) / 2)
        assert result.first_p90 == pytest.approx(p90)
        assert result.first_max == pytest.approx(float(size))
        assert result.final_median == pytest.approx(size + 1.0)
        assert result.final_p90 == pytest.approx(2 * p90)
        assert result.final_max == pytest.approx(2.0 * size)


def test_delay_only_counts_correctly_recognised_words() -> None:
    reference = [TimedWord("ask", 0.0, 1.0), TimedWord("Jev", 1.0, 2.0), TimedWord("now", 2.0, 3.0)]
    heard = [HeardWord("ask", 1.5, 4.0), HeardWord("jeff", 100.0, 200.0), HeardWord("now", 3.25, 4.0)]
    assert delay(reference, heard) == Delay(
        count=2, first_median=0.375, first_p90=0.5, first_max=0.5, final_median=2.0, final_p90=3.0, final_max=3.0
    )


def test_delay_none_when_nothing_matched() -> None:
    assert delay([], []) is None
    assert delay([TimedWord("a", 0.0, 1.0)], []) is None
    assert delay([], [HeardWord("a", 1.0, 2.0)]) is None
    assert delay([TimedWord("a", 0.0, 1.0)], [HeardWord("b", 1.0, 2.0)]) is None
    assert delay([TimedWord("...", 0.0, 1.0)], [HeardWord("?", 1.0, 2.0)]) is None


def test_delay_without_finals_has_no_final_figures() -> None:
    reference = [TimedWord("a", 0.0, 1.0), TimedWord("b", 1.0, 2.0)]
    result = delay(reference, [HeardWord("a", 1.5, None), HeardWord("b", 2.25, None)])
    assert result == Delay(2, 0.375, 0.5, 0.5, None, None, None)


def test_delay_mixed_finals_use_only_the_finalised_words() -> None:
    reference = [TimedWord("a", 0.0, 1.0), TimedWord("b", 1.0, 2.0)]
    result = delay(reference, [HeardWord("a", 1.5, 5.0), HeardWord("b", 2.5, None)])
    assert result is not None
    assert result.count == 2
    assert (result.final_median, result.final_p90, result.final_max) == (4.0, 4.0, 4.0)


def test_delay_can_be_negative() -> None:
    result = delay([TimedWord("early", 0.0, 2.0)], [HeardWord("early", 1.5, 1.75)])
    assert result == Delay(1, -0.5, -0.5, -0.5, -0.25, -0.25, -0.25)


def test_delay_normalises_words_on_both_sides() -> None:
    reference = [TimedWord("Fan-out,", 0.0, 1.0), TimedWord("—", 1.0, 1.1), TimedWord("JEV!", 1.1, 2.0)]
    heard = [HeardWord("fan", 1.5, 3.0), HeardWord("out", 1.75, 3.0), HeardWord("Jev", 2.5, 3.0)]
    result = delay(reference, heard)
    assert result is not None
    # fan 0.5, out 0.75, jev 0.5 after the end of their reference items.
    assert result.count == 3
    assert result.first_median == 0.5 and result.first_max == 0.75
    assert result.final_max == 2.0


# ---------------------------------------------------------------------- report

REFERENCE = "Hello world is here. So Jev answers a Noul with System One."
TERMS = ["Jev", "Noul", "System One", "TypeSafe"]
TIMED = [
    TimedWord(word, 0.5 * i, 0.5 * i + 0.4)
    for i, word in enumerate("Hello world is here So Jev answers a Noul with System One".split())
]
CHROME = FLICKER + [
    ev("so Jeff", 3.5, utterance=1),
    ev("so Jev answers a null", 5.0, utterance=1),
    ev("So Jev answers a null with system one", 7.0, final=True, utterance=1),
]
WHISPER = [
    TranscriptEvent("Hello world is here.", True, 4.0, 0, "whisper"),
    TranscriptEvent("So Jev answers a Noul with System One.", True, 9.0, 1, "whisper"),
]


def both_reports() -> list[EngineReport]:
    """The reports of the two example engines: Chrome with timings, Whisper without."""
    chrome = score_engine("chrome", CHROME, REFERENCE, TERMS, TIMED)
    return [chrome, score_engine("whisper", WHISPER, REFERENCE, TERMS)]


def test_score_engine_end_to_end() -> None:
    report = score_engine("chrome", CHROME, REFERENCE, TERMS, TIMED)
    assert report.engine == "chrome"
    assert report.wer == Wer(words=12, substitutions=1, deletions=0, insertions=0, errors=1, rate=pytest.approx(1 / 12))
    assert report.terms == (
        TermResult("Jev", 1, 1),
        TermResult("Noul", 1, 0),
        TermResult("System One", 1, 1),
        TermResult("TypeSafe", 0, 0),
    )
    assert report.term_recall == pytest.approx(2 / 3)
    assert report.delay is not None and report.delay.count == 11
    assert report.revisions == 3
    assert report.events == 7
    assert report.text == "Hello, world is here. So Jev answers a null with system one"


def test_score_engine_agrees_with_the_separate_functions() -> None:
    report = score_engine("chrome", CHROME, REFERENCE, TERMS, TIMED)
    assert report.wer == wer(REFERENCE, final_text(CHROME))
    assert list(report.terms) == key_terms(REFERENCE, final_text(CHROME), TERMS)
    assert report.term_recall == term_recall(report.terms)
    assert report.delay == delay(TIMED, heard_words(CHROME))
    assert report.revisions == revisions(CHROME)


def test_score_engine_perfect_engine_without_timings() -> None:
    report = score_engine("whisper", WHISPER, REFERENCE, TERMS)
    assert report.wer.errors == 0 and report.wer.rate == 0.0
    assert report.term_recall == 1.0
    assert report.delay is None
    assert report.revisions == 0
    assert report.events == 2
    assert score_engine("whisper", WHISPER, REFERENCE, TERMS, []).delay is None


def test_score_engine_with_no_events() -> None:
    report = score_engine("silent", [], REFERENCE, TERMS, TIMED)
    assert report.wer == Wer(words=12, substitutions=0, deletions=12, insertions=0, errors=12, rate=1.0)
    assert report.term_recall == 0.0
    assert report.delay is None
    assert (report.revisions, report.events, report.text) == (0, 0, "")


def test_score_engine_with_everything_empty() -> None:
    report = score_engine("", [], "", [])
    assert report.wer.rate == 0.0 and report.wer.words == 0
    assert report.terms == () and report.term_recall == 1.0
    assert report.delay is None


def test_report_to_dict_is_plain_json() -> None:
    report = score_engine("chrome", CHROME, REFERENCE, TERMS, TIMED)
    data = report_to_dict(report)
    assert json.loads(json.dumps(data, allow_nan=False)) == data
    assert set(data) == {"engine", "wer", "terms", "term_recall", "delay", "revisions", "events", "text"}
    assert data["engine"] == "chrome"
    counts = {"words": 12, "substitutions": 1, "deletions": 0, "insertions": 0, "errors": 1}
    assert data["wer"] == {**counts, "rate": 1 / 12}
    assert data["terms"][1] == {"term": "Noul", "expected": 1, "found": 0}
    assert isinstance(data["terms"], list)
    assert data["delay"]["count"] == 11
    assert set(data["delay"]) == {
        "count", "first_median", "first_p90", "first_max", "final_median", "final_p90", "final_max",
    }
    assert data["revisions"] == 3 and data["events"] == 7
    assert data["text"] == report.text


def test_report_to_dict_without_delay_and_with_odd_numbers() -> None:
    data = report_to_dict(score_engine("whisper", WHISPER, REFERENCE, TERMS))
    assert data["delay"] is None
    assert json.loads(json.dumps(data, allow_nan=False)) == data
    odd = EngineReport(
        engine="odd",
        wer=Wer(0, 0, 0, 0, 0, 0.0),
        terms=(),
        term_recall=1.0,
        delay=Delay(1, float("inf"), float("nan"), 1.0, None, None, None),
        revisions=0,
        events=0,
        text="",
    )
    odd_data = report_to_dict(odd)
    assert odd_data["delay"]["first_median"] is None and odd_data["delay"]["first_p90"] is None
    assert odd_data["delay"]["first_max"] == 1.0
    json.dumps(odd_data, allow_nan=False)


def test_format_table_shows_the_engines_side_by_side() -> None:
    reports = both_reports()
    table = format_table(reports)
    lines = table.splitlines()
    assert all(len(line) <= 100 for line in lines)
    assert "chrome" in lines[0] and "whisper" in lines[0]
    assert lines[0].index("chrome") < lines[0].index("whisper")
    row = {line[:30].strip(): line[30:].split("  ") for line in lines if line[:30].strip()}
    cells = {label: [c.strip() for c in values if c.strip()] for label, values in row.items()}
    assert cells["Word error rate"] == ["8.3 %", "0.0 %"]
    assert cells["Reference words"] == ["12", "12"]
    assert cells["Substitutions"] == ["1", "0"]
    assert cells["Deletions"] == ["0", "0"]
    assert cells["Insertions"] == ["0", "0"]
    assert cells["Key-term recall"] == ["66.7 %", "100.0 %"]
    assert cells["Key terms found"] == ["2 of 3", "3 of 3"]
    assert cells["First shown after, median"][1] == "not measured"
    assert cells["First shown after, median"][0].endswith(" s")
    assert cells["Final after, 90th pct."][0] == f"{reports[0].delay.final_p90:.2f} s"
    assert cells["Words timed"] == ["11", "0"]
    assert cells["Revisions"] == ["3", "0"]
    assert cells["Events"] == ["7", "2"]
    assert "  chrome: Noul (0 of 1)" in lines
    assert "  whisper: none" in lines
    assert "—" not in table and "\t" not in table


def test_format_table_columns_line_up() -> None:
    reports = both_reports()
    lines = format_table(reports).splitlines()
    body = lines[: lines.index("")]
    assert len({len(line) for line in body[1:]}) == 1
    assert set(body[1]) == {"-"}


def test_format_table_empty_and_no_terms() -> None:
    assert format_table([]) == "No engines were measured."
    table = format_table([score_engine("chrome", CHROME, REFERENCE, [])])
    assert "none expected" in table
    assert "  chrome: no key terms occur in the reference" in table


def test_format_table_many_engines_and_long_names_stay_within_100_characters() -> None:
    names = ["chrome", "whisper-large-v3-on-a-very-long-machine-name", "", "d", "e", "f", "g", "h", "i"]
    many_terms = [f"term{i}" for i in range(40)]
    reference = " ".join(many_terms)
    reports = [score_engine(name, [ev("nothing right", 1.0, final=True)], reference, many_terms) for name in names]
    table = format_table(reports)
    lines = table.splitlines()
    assert all(len(line) <= 100 for line in lines)
    assert sum(1 for line in lines if line.startswith("Word error rate")) >= 2
    assert sum(len(line[30:].split()) // 2 for line in lines if line.startswith("Word error rate")) == len(names)
    assert "whisper-large-v3-on-a..." in table
    assert "(no name)" in table
    assert table.count("term39 (0 of 1)") == len(names)


def test_format_table_error_rate_above_one_hundred_percent() -> None:
    report = score_engine("noisy", [ev("a b c d e f", 1.0, final=True)], "z", [])
    assert "600.0 %" in format_table([report])
