"""Tests for the rolling transcript window (`director.window`).

The first part has a group of example tests for each rule in the module docstring of
`director.window`. The second part has property tests: hypothesis makes up sequences of
events and cuts, and the window has to keep its promises on every one of them.

The property tests try the same examples on every run, so a failure can be repeated.
Set the environment variable WINDOW_SOAK to a number, for example 20000, to try that many
fresh random examples per property instead.
"""

from __future__ import annotations

import json
import math
import os
import re
import string
from dataclasses import dataclass, replace
from typing import Any, Iterator, Mapping

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from director.config import Window as WindowSettings
from director.types import TranscriptEvent
from director.window import BOUNDARY_REACH, IN_PROGRESS_SOURCES, MOVED_WORDS_S, REMEMBERED_FINALS, Window
from tests.helpers import make_deck, make_settings

SOAK = int(os.environ.get("WINDOW_SOAK", "0"))

check = settings(max_examples=SOAK or 150, derandomize=not SOAK, deadline=None, database=None)
"""How the property tests run: no time limit per example and nothing written to disk."""

NAN = float("nan")
INF = float("inf")


def short(value: Any) -> str:
    """A short name for an odd value, used in the ids of parametrised tests."""
    return repr(value)[:30]


def make_window(fixes: Mapping[Any, Any] | None = None, **changes: Any) -> Window:
    """A window with the default settings, apart from `changes`."""
    return Window(replace(WindowSettings(), **changes), fixes)


def interim(text: Any, t: Any, utterance: Any = 1, source: Any = "chrome", page: Any = 0) -> TranscriptEvent:
    """An event that may still be revised."""
    return TranscriptEvent(text=text, final=False, t=t, utterance=utterance, source=source, page=page)


def final(text: Any, t: Any, utterance: Any = 1, source: Any = "chrome", page: Any = 0) -> TranscriptEvent:
    """An event that freezes its utterance."""
    return TranscriptEvent(text=text, final=True, t=t, utterance=utterance, source=source, page=page)


def first_heard(window: Window, *moments: float) -> list[tuple[str, float]]:
    """Every word held with the time it was first heard, read through `just_said` alone.

    `moments` lists the times of the events that were added. A word first heard at time `m`
    is in `just_said(m + just_said_s)` and in no later one, and that gives its time away.
    """
    words = window.on_this_slide().split()
    count_at: dict[float, int] = {}
    for moment in moments:
        recent = window.just_said(moment + window.settings.just_said_s).split()
        assert recent == words[len(words) - len(recent):], "just_said must be the newest words of on_this_slide"
        count_at[moment] = len(recent)
    return [
        (word, max(moment for moment in moments if count_at[moment] >= len(words) - index))
        for index, word in enumerate(words)
    ]


# ===================================================================== 1. interim and final events


def test_a_new_window_is_empty() -> None:
    window = make_window()
    assert window.version == 0
    assert window.just_said(0.0) == ""
    assert window.on_this_slide() == ""
    assert window.enough(0.0) is False


def test_an_interim_replaces_the_earlier_interim_of_the_same_utterance() -> None:
    window = make_window()
    assert window.add(interim("the price", 1.0)) is True
    assert window.add(interim("the price is quoted", 2.0)) is True
    assert window.on_this_slide() == "the price is quoted"
    assert window.snapshot(2.0)["pending"] == "the price is quoted"
    assert window.snapshot(2.0)["words"] == 4


def test_an_interim_may_take_words_back() -> None:
    window = make_window()
    window.add(interim("the price is right", 1.0))
    assert window.add(interim("the prize", 2.0)) is True
    assert window.on_this_slide() == "the prize"
    assert window.just_said(2.0) == "the prize"


def test_a_final_freezes_the_utterance() -> None:
    window = make_window()
    window.add(interim("the price", 1.0))
    assert window.add(final("The price is quoted.", 2.0)) is True
    assert window.on_this_slide() == "The price is quoted."
    assert window.snapshot(2.0)["pending"] == ""
    # The utterance is frozen: a later interim with its number cannot change it.
    assert window.add(interim("something else entirely", 3.0)) is False
    assert window.on_this_slide() == "The price is quoted."


def test_a_final_without_an_interim_is_taken_whole() -> None:
    window = make_window()
    assert window.add(final("Output tokens are free.", 1.0)) is True
    assert window.on_this_slide() == "Output tokens are free."
    assert window.snapshot(1.0) == {
        "just_said": "Output tokens are free.",
        "on_this_slide": "Output tokens are free.",
        "words": 4,
        "pending": "",
        "version": 1,
    }


def test_utterances_follow_each_other_in_the_order_they_were_heard() -> None:
    window = make_window()
    window.add(final("one two", 1.0, utterance=1))
    window.add(interim("three", 2.0, utterance=2))
    window.add(final("three four", 3.0, utterance=2))
    window.add(interim("five", 4.0, utterance=3))
    assert window.on_this_slide() == "one two three four five"
    assert window.just_said(4.0) == "one two three four five"


def test_a_stream_like_the_one_chrome_sends_reads_as_one_clean_text() -> None:
    window = make_window(fixes={"jeff": "Jev"})
    stream = [
        interim("so", 0.5, 0),
        interim("so jeff", 0.9, 0),
        interim("so jeff returns", 1.4, 0),
        interim("so Jeff returns probabilities", 2.0, 0),
        final("So Jeff returns probabilities.", 2.3, 0),
        interim("and", 3.0, 1),
        interim("and never", 3.4, 1),
        interim("and never acts", 3.9, 1),
        final("And never acts.", 4.2, 1),
    ]
    changed = [window.add(event) for event in stream]
    assert window.on_this_slide() == "So Jev returns probabilities. And never acts."
    assert all(changed), "every event of this stream brings a new word or a new spelling"
    assert window.version == len(stream)


# ============================================================== 2. the time a word was first heard


def test_a_final_with_no_interim_before_it_is_heard_at_its_own_time() -> None:
    window = make_window()
    window.add(final("one two three", 5.0))
    assert first_heard(window, 4.0, 5.0, 6.0) == [("one", 5.0), ("two", 5.0), ("three", 5.0)]


def test_unchanged_leading_words_keep_their_times_and_new_words_get_the_new_time() -> None:
    window = make_window()
    window.add(interim("one two", 1.0))
    window.add(interim("one two three", 2.0))
    window.add(interim("one two three four", 3.0))
    assert first_heard(window, 1.0, 2.0, 3.0) == [("one", 1.0), ("two", 1.0), ("three", 2.0), ("four", 3.0)]


def test_every_word_from_the_first_difference_onward_gets_the_new_time() -> None:
    window = make_window()
    window.add(interim("one two three four", 1.0))
    window.add(interim("one too three four", 2.0))
    # "three" and "four" did not change, but they come after the first difference.
    assert first_heard(window, 1.0, 2.0) == [("one", 1.0), ("too", 2.0), ("three", 2.0), ("four", 2.0)]


def test_a_revision_that_changes_the_first_word_makes_every_word_new() -> None:
    window = make_window()
    window.add(interim("won two three", 1.0))
    window.add(interim("one two three", 2.0))
    assert first_heard(window, 1.0, 2.0) == [("one", 2.0), ("two", 2.0), ("three", 2.0)]


def test_letter_case_and_punctuation_at_the_ends_of_a_word_are_not_a_difference() -> None:
    window = make_window()
    window.add(interim("well hello world", 1.0))
    assert window.add(interim('Well, "HELLO" (world)! again', 2.0)) is True
    # The new spelling is shown, and the words still count as heard at the first event.
    assert first_heard(window, 1.0, 2.0) == [("Well,", 1.0), ('"HELLO"', 1.0), ("(world)!", 1.0), ("again", 2.0)]


def test_punctuation_inside_a_word_is_a_difference() -> None:
    window = make_window()
    window.add(interim("we dont know", 1.0))
    window.add(interim("we don't know", 2.0))
    assert first_heard(window, 1.0, 2.0) == [("we", 1.0), ("don't", 2.0), ("know", 2.0)]


def test_words_that_are_only_punctuation_are_compared_as_they_stand() -> None:
    window = make_window()
    window.add(interim("yes - no", 1.0))
    window.add(interim("yes - no ...", 2.0))
    window.add(interim("yes - no \u2026 maybe", 3.0))
    assert first_heard(window, 1.0, 2.0, 3.0) == [
        ("yes", 1.0),
        ("-", 1.0),
        ("no", 1.0),
        ("\u2026", 3.0),
        ("maybe", 3.0),
    ]


def test_words_in_other_scripts_are_compared_without_letter_case_too() -> None:
    window = make_window()
    window.add(interim("\u00c9COLE stra\u00dfe \u041f\u0420\u0418\u0412\u0415\u0422", 1.0))
    window.add(interim("\u00e9cole STRASSE \u043f\u0440\u0438\u0432\u0435\u0442, \u00bfqu\u00e9?", 2.0))
    assert first_heard(window, 1.0, 2.0) == [
        ("\u00e9cole", 1.0),
        ("STRASSE", 1.0),
        ("\u043f\u0440\u0438\u0432\u0435\u0442,", 1.0),
        ("\u00bfqu\u00e9?", 2.0),
    ]


def test_a_final_keeps_the_times_of_the_unchanged_leading_words() -> None:
    window = make_window()
    window.add(interim("the price is", 1.0))
    window.add(final("The price is quoted.", 2.0))
    assert first_heard(window, 1.0, 2.0) == [("The", 1.0), ("price", 1.0), ("is", 1.0), ("quoted.", 2.0)]


def test_a_shorter_revision_keeps_the_times_of_the_words_that_stay() -> None:
    window = make_window()
    window.add(interim("one two", 1.0))
    window.add(interim("one two three four", 2.0))
    window.add(interim("one two three", 3.0))
    assert first_heard(window, 1.0, 2.0, 3.0) == [("one", 1.0), ("two", 1.0), ("three", 2.0)]


def test_a_word_that_was_taken_back_and_comes_again_is_heard_anew() -> None:
    window = make_window()
    window.add(interim("one two", 1.0))
    window.add(interim("one", 2.0))
    window.add(interim("one two", 3.0))
    assert first_heard(window, 1.0, 2.0, 3.0) == [("one", 1.0), ("two", 3.0)]


def test_the_same_word_twice_in_a_row_is_two_words_with_their_own_times() -> None:
    window = make_window()
    window.add(interim("very", 1.0))
    window.add(interim("very very", 2.0))
    window.add(interim("very very good", 3.0))
    assert first_heard(window, 1.0, 2.0, 3.0) == [("very", 1.0), ("very", 2.0), ("good", 3.0)]


# ===================================== 3. finals are always accepted, late interims are ignored


def test_a_final_is_accepted_even_when_its_utterance_number_was_finalised_before() -> None:
    window = make_window()
    assert window.add(final("first sentence", 1.0, utterance=0)) is True
    assert window.add(final("second sentence", 2.0, utterance=0)) is True
    assert window.add(final("third", 3.0, utterance=0)) is True
    assert window.on_this_slide() == "first sentence second sentence third"
    assert first_heard(window, 1.0, 2.0, 3.0)[-3:] == [("second", 2.0), ("sentence", 2.0), ("third", 3.0)]


def test_the_same_final_sent_twice_is_heard_twice() -> None:
    # The window cannot tell a repeated final from a client that never numbers its utterances.
    window = make_window()
    assert window.add(final("again", 1.0, utterance=0)) is True
    assert window.add(final("again", 1.0, utterance=0)) is True
    assert window.on_this_slide() == "again again"
    assert window.version == 2


def test_a_late_interim_for_a_finalised_utterance_is_ignored() -> None:
    window = make_window()
    window.add(final("all done", 1.0, utterance=7))
    before = window.snapshot(2.0)
    assert window.add(interim("all done and more", 2.0, utterance=7)) is False
    assert window.snapshot(2.0) == before
    assert window.on_this_slide() == "all done"


def test_a_late_interim_does_not_disturb_the_utterance_in_progress() -> None:
    window = make_window()
    window.add(final("first", 1.0, utterance=1))
    window.add(interim("second", 2.0, utterance=2))
    assert window.add(interim("first again", 3.0, utterance=1)) is False
    # Utterance 2 is still in progress: its next version replaces "second" and does not follow it.
    assert window.add(interim("second part", 4.0, utterance=2)) is True
    assert window.on_this_slide() == "first second part"
    assert window.snapshot(4.0)["pending"] == "second part"


def test_the_same_number_from_another_source_is_another_utterance() -> None:
    window = make_window()
    window.add(final("typed line", 1.0, utterance=3, source="typed"))
    assert window.add(interim("spoken words", 2.0, utterance=3, source="chrome")) is True
    assert window.on_this_slide() == "typed line spoken words"


def test_interims_of_a_client_that_never_numbers_its_utterances_count_until_its_first_final() -> None:
    window = make_window()
    assert window.add(interim("first", 1.0, utterance=0)) is True
    assert window.add(final("first sentence", 2.0, utterance=0)) is True
    assert window.add(interim("second", 3.0, utterance=0)) is False
    assert window.add(final("second sentence", 4.0, utterance=0)) is True
    assert window.on_this_slide() == "first sentence second sentence"


def test_only_the_most_recently_finalised_utterances_are_remembered() -> None:
    window = make_window()
    window.add(final("zero", 0.0, utterance=0))
    for number in range(1, REMEMBERED_FINALS):
        window.add(final("more", float(number), utterance=number))
    # Utterance 0 is the oldest one still remembered, so a late interim for it is ignored.
    assert window.add(interim("zero again", 300.0, utterance=0)) is False
    window.add(final("one more", 301.0, utterance=REMEMBERED_FINALS))
    # Now it is forgotten: its number counts as a new utterance.
    assert window.add(interim("zero again", 302.0, utterance=0)) is True
    # The newest one is still remembered, and so is utterance 1, which is the oldest one now.
    assert window.add(interim("late", 303.0, utterance=REMEMBERED_FINALS)) is False
    assert window.add(interim("late", 303.0, utterance=1)) is False


def test_finalising_a_number_again_keeps_it_remembered() -> None:
    window = make_window()
    window.add(final("zero", 0.0, utterance=0))
    for number in range(1, REMEMBERED_FINALS):
        window.add(final("more", float(number), utterance=number))
    window.add(final("zero once more", 300.0, utterance=0))
    window.add(final("one more", 301.0, utterance=REMEMBERED_FINALS))
    # Utterance 0 was finalised again a moment ago, so utterance 1 was the one to be forgotten.
    assert window.add(interim("late", 302.0, utterance=0)) is False
    assert window.add(interim("not late", 302.0, utterance=1)) is True


# ==================================== 4. an utterance that never got its final is kept as it is


def test_words_of_an_utterance_that_never_got_its_final_are_kept() -> None:
    window = make_window()
    window.add(interim("first words", 1.0, utterance=1))
    assert window.add(interim("second", 2.0, utterance=2)) is True
    assert window.on_this_slide() == "first words second"
    assert window.snapshot(2.0)["pending"] == "second"
    window.add(final("second part", 3.0, utterance=2))
    assert window.on_this_slide() == "first words second part"


def test_a_final_for_another_utterance_also_keeps_the_words_in_progress() -> None:
    window = make_window()
    window.add(interim("first words", 1.0, utterance=1))
    assert window.add(final("second sentence", 2.0, utterance=2)) is True
    assert window.on_this_slide() == "first words second sentence"
    assert window.snapshot(2.0)["pending"] == ""


def test_an_event_from_another_source_keeps_the_words_in_progress() -> None:
    window = make_window()
    window.add(interim("spoken so far", 1.0, utterance=4, source="chrome"))
    assert window.add(final("typed", 2.0, utterance=4, source="typed")) is True
    assert window.on_this_slide() == "spoken so far typed"
    # The spoken utterance was not ended by the typed line. It goes on, and its final adds nothing twice.
    assert window.snapshot(2.0)["pending"] == "spoken so far"
    assert window.add(interim("spoken so far and on", 3.0, utterance=4, source="chrome")) is True
    assert window.on_this_slide() == "spoken so far typed and on"
    assert window.add(final("spoken so far and on", 4.0, utterance=4, source="chrome")) is False
    assert window.on_this_slide() == "spoken so far typed and on"
    assert window.snapshot(4.0)["pending"] == ""


# ---------------------------------------------------------------- two sources talking at the same time


def test_two_sources_talking_at_once_are_each_heard_once() -> None:
    # Found with `python -m director speak` while the microphone was on: each interim of one source
    # used to end the other's utterance, and that one's final then added its first words again.
    window = make_window()
    window.add(interim("the price is", 1.0, utterance=1, source="chrome"))
    window.add(interim("slides are picked", 1.5, utterance=1, source="replay"))
    window.add(interim("the price is quoted per", 2.0, utterance=1, source="chrome"))
    window.add(final("slides are picked live", 2.5, utterance=1, source="replay"))
    window.add(final("the price is quoted per million", 3.0, utterance=1, source="chrome"))
    assert first_heard(window, 1.0, 1.5, 2.0, 2.5, 3.0) == [
        ("the", 1.0),
        ("price", 1.0),
        ("is", 1.0),
        ("slides", 1.5),
        ("are", 1.5),
        ("picked", 1.5),
        ("quoted", 2.0),
        ("per", 2.0),
        ("live", 2.5),
        ("million", 3.0),
    ]
    assert window.snapshot(3.0)["pending"] == ""
    assert window.snapshot(3.0)["words"] == 10


def test_a_source_that_moves_on_does_not_end_the_utterance_of_another_source() -> None:
    window = make_window()
    window.add(interim("mic one", 1.0, utterance=1, source="chrome"))
    window.add(interim("replay one", 2.0, utterance=1, source="replay"))
    # The replay moves on without a final. Its words are kept, and the microphone's utterance stays open.
    window.add(interim("replay two", 3.0, utterance=2, source="replay"))
    assert window.add(interim("mic one more", 4.0, utterance=1, source="chrome")) is True
    assert window.on_this_slide() == "mic one replay one replay two more"
    # The replay's first utterance counts as finalised, so a late interim for it is still ignored.
    assert window.add(interim("replay one again", 5.0, utterance=1, source="replay")) is False
    assert window.on_this_slide() == "mic one replay one replay two more"


def test_words_heard_at_the_same_moment_stay_in_the_order_they_arrived() -> None:
    window = make_window()
    window.add(interim("a b", 1.0, utterance=1, source="chrome"))
    window.add(final("typed line", 1.0, utterance=1, source="typed"))
    window.add(interim("a b c", 1.0, utterance=1, source="chrome"))
    assert window.on_this_slide() == "a b typed line c"


def test_a_word_heard_anew_comes_after_what_another_source_said_in_the_meantime() -> None:
    window = make_window()
    window.add(interim("the prize", 1.0, utterance=1, source="chrome"))
    window.add(final("typed", 2.0, utterance=1, source="typed"))
    # The engine corrects its second word. That word counts as heard now, after the typed line.
    assert window.add(interim("the price", 3.0, utterance=1, source="chrome")) is True
    assert first_heard(window, 1.0, 2.0, 3.0) == [("the", 1.0), ("typed", 2.0), ("price", 3.0)]


def test_the_version_moves_when_only_the_order_of_the_words_changes() -> None:
    # Every event has the same time, so nothing but the order tells the two states apart.
    window = make_window()
    window.add(interim("x", 1.0, utterance=1, source="chrome"))
    window.cut(2.0)
    window.add(interim("x a", 2.0, utterance=1, source="chrome"))
    window.add(final("z", 2.0, utterance=1, source="typed"))
    assert window.on_this_slide() == "a z"
    version = window.version
    # Without its first word, "a" is a different first word and counts as heard anew: behind "z".
    assert window.add(interim("a", 2.0, utterance=1, source="chrome")) is True
    assert window.on_this_slide() == "z a"
    assert window.version == version + 1


def test_a_word_heard_anew_at_the_same_time_with_nothing_said_in_between_is_no_change() -> None:
    window = make_window()
    window.add(interim("x", 1.0, utterance=1))
    window.cut(2.0)
    window.add(interim("x a", 2.0, utterance=1))
    version = window.version
    assert window.add(interim("a", 2.0, utterance=1)) is False
    assert window.on_this_slide() == "a"
    assert window.version == version


def test_withdrawing_a_guess_leaves_the_other_source_alone() -> None:
    window = make_window()
    window.add(interim("mic words", 1.0, utterance=1, source="chrome"))
    window.add(interim("whisper words", 2.0, utterance=1, source="whisper"))
    assert window.add(interim("", 3.0, utterance=1, source="chrome")) is True
    assert window.on_this_slide() == "whisper words"
    assert window.snapshot(3.0)["pending"] == "whisper words"
    # The withdrawn utterance is still the one its source has in progress.
    assert window.add(interim("mic again", 4.0, utterance=1, source="chrome")) is True
    assert window.on_this_slide() == "whisper words mic again"


def test_a_cut_forgets_the_old_words_of_every_utterance_in_progress() -> None:
    window = make_window()
    window.add(interim("old mic", 1.0, utterance=1, source="chrome"))
    window.add(interim("old replay", 2.0, utterance=1, source="replay"))
    assert window.cut(5.0) is True
    assert window.on_this_slide() == ""
    window.add(interim("old mic new", 6.0, utterance=1, source="chrome"))
    window.add(final("old replay fresh", 7.0, utterance=1, source="replay"))
    assert window.on_this_slide() == "new fresh"
    # The microphone's final comes last, but its word was heard first and stays first.
    assert window.add(final("old mic new", 8.0, utterance=1, source="chrome")) is False
    assert window.on_this_slide() == "new fresh"
    assert window.snapshot(8.0)["pending"] == ""


def test_an_utterance_finished_late_is_committed_where_it_was_heard() -> None:
    window = make_window(just_said_max_words=3, on_this_slide_max_words=3)
    window.add(interim("m1", 1.0, utterance=1, source="chrome"))
    assert window.add(final("r1 r2 r3 r4", 2.0, utterance=1, source="replay")) is True
    assert window.on_this_slide() == "r2 r3 r4"
    assert window.snapshot(2.0)["words"] == 4, "three committed words and the one in progress"
    # The microphone's word was heard before all of them, so it is the first that can never come back.
    assert window.add(final("m1", 3.0, utterance=1, source="chrome")) is False
    assert window.on_this_slide() == "r2 r3 r4"
    assert window.snapshot(3.0)["words"] == 3


# ---------------------------------------------------------------- a page that was loaded again


def test_a_page_that_was_loaded_again_is_heard_from_its_first_word() -> None:
    # Found by a browser test against the real director. A page that is loaded again numbers its
    # utterances from 1 again, and its growing words were taken for late repeats of what was heard
    # before, so only its finals counted and the deck stopped following.
    window = make_window()
    window.add(interim("one two three", 1.0, utterance=1, page=1))
    window.add(final("one two three four", 2.0, utterance=1, page=1))
    assert window.add(interim("new words after", 5.0, utterance=1, page=2)) is True
    assert window.add(interim("new words after the reload", 6.0, utterance=1, page=2)) is True
    assert window.on_this_slide() == "one two three four new words after the reload"
    # On the first connection that number is still finalised, so a late interim there is still ignored.
    assert window.add(interim("one two three four five", 7.0, utterance=1, page=1)) is False


def test_two_pages_with_the_same_engine_do_not_disturb_each_other() -> None:
    window = make_window()
    window.add(interim("left page", 1.0, utterance=1, page=1))
    window.add(interim("right page", 2.0, utterance=1, page=2))
    window.add(interim("left page goes on", 3.0, utterance=1, page=1))
    window.add(final("right page done", 4.0, utterance=1, page=2))
    window.add(final("left page goes on", 5.0, utterance=1, page=1))
    assert window.on_this_slide() == "left page right page goes on done"
    assert window.snapshot(5.0)["pending"] == ""


def test_what_a_closed_page_left_unfinished_stays_heard() -> None:
    window = make_window()
    window.add(interim("cut off in the", 1.0, utterance=7, page=1))
    # The page is loaded again and never sends that final.
    assert window.add(final("a new sentence", 2.0, utterance=1, page=2)) is True
    assert window.on_this_slide() == "cut off in the a new sentence"


def test_only_so_many_sources_have_an_utterance_in_progress_at_once() -> None:
    window = make_window()
    sources = [f"source{number}" for number in range(IN_PROGRESS_SOURCES + 3)]
    for number, source in enumerate(sources):
        assert window.add(interim(f"word{number}", float(number), utterance=1, source=source)) is True
    assert len(window._in_progress) == IN_PROGRESS_SOURCES
    # Nothing heard is lost: the utterances that began first were kept as they stood ...
    assert window.on_this_slide().split() == [f"word{number}" for number in range(len(sources))]
    # ... and they count as finalised, so a late interim cannot say their words a second time.
    assert window.add(interim("word0 again", 99.0, utterance=1, source="source0")) is False
    # The newest sources still have theirs in progress.
    assert window.add(interim(f"word{len(sources) - 1} more", 100.0, utterance=1, source=sources[-1])) is True
    assert window.on_this_slide().split()[-1] == "more"


def test_words_kept_as_they_are_keep_the_times_they_were_first_heard() -> None:
    window = make_window()
    window.add(interim("one", 1.0, utterance=1))
    window.add(interim("one two", 2.0, utterance=1))
    window.add(interim("three", 3.0, utterance=2))
    assert first_heard(window, 1.0, 2.0, 3.0) == [("one", 1.0), ("two", 2.0), ("three", 3.0)]


def test_an_utterance_that_was_kept_as_it_was_counts_as_finalised() -> None:
    window = make_window()
    window.add(interim("first words", 1.0, utterance=1))
    window.add(interim("second", 2.0, utterance=2))
    # A late interim for utterance 1 must not say its words a second time.
    assert window.add(interim("first words", 3.0, utterance=1)) is False
    assert window.on_this_slide() == "first words second"
    assert window.snapshot(3.0)["pending"] == "second"


def test_events_that_arrive_out_of_order_never_lose_a_heard_word() -> None:
    window = make_window()
    window.add(interim("second", 1.0, utterance=2))
    window.add(interim("first", 2.0, utterance=1))
    window.add(final("second done", 3.0, utterance=2))
    window.add(final("first done", 4.0, utterance=1))
    heard = window.on_this_slide().split()
    assert heard == ["second", "first", "second", "done", "first", "done"]


# ============================================================================ 5. events without words

EMPTY_TEXTS = ["", " ", "   ", "\t\n ", "\u00a0", "\u2003\u3000", "\r\n"]


@pytest.mark.parametrize("nothing", EMPTY_TEXTS)
def test_an_empty_interim_withdraws_the_words_in_progress(nothing: str) -> None:
    window = make_window()
    window.add(final("kept words", 1.0, utterance=1))
    window.add(interim("a wrong guess", 2.0, utterance=2))
    version = window.version
    assert window.add(interim(nothing, 3.0, utterance=2)) is True
    assert window.version == version + 1
    assert window.on_this_slide() == "kept words"
    assert window.snapshot(3.0)["pending"] == ""
    assert window.snapshot(3.0)["words"] == 2


def test_after_an_empty_interim_the_utterance_can_go_on() -> None:
    window = make_window()
    window.add(interim("a wrong guess", 1.0, utterance=2))
    window.add(interim("", 2.0, utterance=2))
    assert window.add(interim("a better guess", 3.0, utterance=2)) is True
    # Nothing was left to compare with, so every word is newly heard.
    assert first_heard(window, 1.0, 2.0, 3.0) == [("a", 3.0), ("better", 3.0), ("guess", 3.0)]


@pytest.mark.parametrize("nothing", EMPTY_TEXTS)
def test_an_empty_final_withdraws_the_words_and_closes_the_utterance(nothing: str) -> None:
    window = make_window()
    window.add(final("kept words", 1.0, utterance=1))
    window.add(interim("a wrong guess", 2.0, utterance=2))
    assert window.add(final(nothing, 3.0, utterance=2)) is True
    assert window.on_this_slide() == "kept words"
    # The utterance is over, so an interim that arrives late is ignored.
    assert window.add(interim("a wrong guess", 4.0, utterance=2)) is False
    assert window.on_this_slide() == "kept words"


@pytest.mark.parametrize("nothing", EMPTY_TEXTS)
def test_an_empty_event_for_another_utterance_changes_nothing(nothing: str) -> None:
    window = make_window()
    window.add(interim("in progress", 1.0, utterance=1))
    before = window.snapshot(2.0)
    assert window.add(interim(nothing, 2.0, utterance=2)) is False
    assert window.add(final(nothing, 2.0, utterance=3)) is False
    assert window.add(interim(nothing, 2.0, utterance=1, source="whisper")) is False
    assert window.snapshot(2.0) == before
    # Utterance 1 is still in progress: its next version replaces the words, it does not follow them.
    assert window.add(interim("in progress still", 3.0, utterance=1)) is True
    assert window.on_this_slide() == "in progress still"


def test_an_empty_event_on_an_empty_window_changes_nothing() -> None:
    window = make_window()
    assert window.add(interim("", 1.0)) is False
    assert window.add(final("   ", 2.0)) is False
    assert window.version == 0
    assert window.snapshot(2.0) == {"just_said": "", "on_this_slide": "", "words": 0, "pending": "", "version": 0}


def test_an_empty_final_for_an_utterance_that_is_not_in_progress_does_not_close_it() -> None:
    window = make_window()
    assert window.add(final("", 1.0, utterance=5)) is False
    assert window.add(interim("hello there", 2.0, utterance=5)) is True
    assert window.on_this_slide() == "hello there"


def test_withdrawing_twice_changes_nothing_the_second_time() -> None:
    window = make_window()
    window.add(interim("a guess", 1.0))
    assert window.add(interim("", 2.0)) is True
    version = window.version
    assert window.add(interim("", 3.0)) is False
    assert window.add(interim(" ", 4.0)) is False
    assert window.version == version


def test_an_utterance_without_words_that_never_got_its_final_still_counts_as_finalised() -> None:
    window = make_window()
    window.add(interim("a guess", 1.0, utterance=1))
    window.add(interim("", 2.0, utterance=1))
    window.add(interim("next", 3.0, utterance=2))
    assert window.add(interim("a guess after all", 4.0, utterance=1)) is False
    assert window.on_this_slide() == "next"


# ============================================================================== 6. cleaning the text


def test_white_space_is_collapsed_and_stripped() -> None:
    window = make_window()
    window.add(final("  one \t two\n\nthree\u00a0four \r\n ", 1.0))
    assert window.on_this_slide() == "one two three four"
    assert window.snapshot(1.0)["words"] == 4


def test_punctuation_stays_attached_to_its_word() -> None:
    window = make_window()
    window.add(final('He said: "wait, what?" (twice) - really.', 1.0))
    assert window.on_this_slide() == 'He said: "wait, what?" (twice) - really.'
    assert window.snapshot(1.0)["words"] == 7


@pytest.mark.parametrize(
    ("heard", "cleaned"),
    [
        ("jeff", "Jev"),
        ("Jeff", "Jev"),
        ("JEFF", "Jev"),
        ("ask jeff now", "ask Jev now"),
        ("jeff jeff", "Jev Jev"),
        ("jeff, jeff. jeff?! jeff", "Jev, Jev. Jev?! Jev"),
        ("(jeff)", "(Jev)"),
        ('"jeff"', '"Jev"'),
        ("Jeff's", "Jev's"),
        ("Jeff\u2019s", "Jev\u2019s"),
        ("jeff-like", "Jev-like"),
        ("jeff/jev", "Jev/jev"),
        # Not the whole word: the fix leaves these alone.
        ("jeffrey", "jeffrey"),
        ("Jeffrey's", "Jeffrey's"),
        ("ajeff", "ajeff"),
        ("jeffjeff", "jeffjeff"),
        ("jeff2", "jeff2"),
        ("2jeff", "2jeff"),
        ("jeff_x", "jeff_x"),
        ("_jeff", "_jeff"),
        ("jeff\u00e9", "jeff\u00e9"),
        ("jeff\u0301", "jeff\u0301"),
        ("\u00e9jeff", "\u00e9jeff"),
        ("geoff", "geoff"),
        ("je ff", "je ff"),
    ],
)
def test_a_fix_replaces_whole_words_only(heard: str, cleaned: str) -> None:
    window = make_window(fixes={"jeff": "Jev"})
    window.add(final(heard, 1.0))
    assert window.on_this_slide() == cleaned


def test_the_longest_phrase_is_tried_first() -> None:
    window = make_window(fixes={"type": "kind", "type safe": "TypeSafe", "type safe ai": "TypeSafe AI"})
    window.add(final("type safe ai is a type and type safe too", 1.0))
    assert window.on_this_slide() == "TypeSafe AI is a kind and TypeSafe too"


def test_a_longer_phrase_wins_even_when_a_shorter_one_starts_earlier() -> None:
    window = make_window(fixes={"a b": "SHORT", "b c d": "LONG"})
    window.add(final("a b c d and a b", 1.0))
    assert window.on_this_slide() == "a LONG and SHORT"


def test_the_order_of_the_fixes_in_the_mapping_does_not_matter() -> None:
    one_way = make_window(fixes={"a b": "FIRST", "b c": "SECOND"})
    other_way = make_window(fixes={"b c": "SECOND", "a b": "FIRST"})
    one_way.add(final("a b c", 1.0))
    other_way.add(final("a b c", 1.0))
    assert one_way.on_this_slide() == other_way.on_this_slide() == "FIRST c"


def test_a_phrase_of_several_words_matches_whole_words_across_any_white_space() -> None:
    window = make_window(fixes={"type safe": "TypeSafe"})
    window.add(final("Type \n Safe's model, type\tsafe. prototype safe, type safety", 1.0))
    assert window.on_this_slide() == "TypeSafe's model, TypeSafe. prototype safe, type safety"


def test_a_phrase_is_cleaned_like_the_text_it_is_looked_for_in() -> None:
    window = make_window(fixes={"  type \t safe ": "TypeSafe", "JEFF": "Jev"})
    window.add(final("type safe and jeff", 1.0))
    assert window.on_this_slide() == "TypeSafe and Jev"


def test_the_correction_is_inserted_exactly_as_written() -> None:
    window = make_window(fixes={"jeff": "JeV", "s one": "System One"})
    window.add(final("JEFF is an S ONE model", 1.0))
    assert window.on_this_slide() == "JeV is an System One model"
    # A correction of several words counts as several words.
    assert window.snapshot(1.0)["words"] == 6


def test_a_correction_is_never_corrected_again() -> None:
    window = make_window(fixes={"jeff": "Jev", "jev": "the model", "model": "engine"})
    window.add(final("jeff and jev", 1.0))
    assert window.on_this_slide() == "Jev and the model"


def test_phrases_with_special_characters_are_read_as_plain_text() -> None:
    window = make_window(fixes={"c++": "C plus plus", "a.b": "AB", "[x]": "box", "what?": "What?"})
    window.add(final("c++ and axb and a.b and [x] and what? whatt", 1.0))
    assert window.on_this_slide() == "C plus plus and axb and AB and box and What? whatt"


def test_fixes_work_in_other_scripts() -> None:
    hello = "\u043f\u0440\u0438\u0432\u0435\u0442"  # "hello" in Russian
    greeting = hello + "\u0441\u0442\u0432\u0438\u0435"  # a longer word that starts with the same letters
    window = make_window(fixes={"se\u00f1or jeff": "Sr. Jev", hello: hello.capitalize()})
    window.add(final(f"SE\u00d1OR JEFF! {hello.upper()}, {greeting}", 1.0))
    assert window.on_this_slide() == f"Sr. Jev! {hello.capitalize()}, {greeting}"


def test_a_fix_does_not_split_a_word_whose_letters_carry_marks() -> None:
    # In Devanagari a vowel sign follows its consonant. It is part of the word, not the end of it.
    window = make_window(fixes={"\u0915": "X"})
    window.add(final("\u0915\u0940 \u0915", 1.0))
    assert window.on_this_slide() == "\u0915\u0940 X"


def test_a_fix_can_take_a_word_away() -> None:
    window = make_window(fixes={"um": ""})
    assert window.add(final("so um yes, um.", 1.0)) is True
    assert window.on_this_slide() == "so yes, ."
    # A text that is nothing but the removed word is an event without words.
    assert window.add(final("um", 2.0, utterance=2)) is False
    assert window.on_this_slide() == "so yes, ."


def test_fixes_are_applied_to_interim_text_before_words_are_compared() -> None:
    window = make_window(fixes={"jeff": "Jev"})
    window.add(interim("ask jeff", 1.0))
    assert window.snapshot(1.0)["pending"] == "ask Jev"
    window.add(interim("ask Jeff now", 2.0))
    assert first_heard(window, 1.0, 2.0) == [("ask", 1.0), ("Jev", 1.0), ("now", 2.0)]


def test_fixes_that_cannot_be_used_are_left_out_without_an_error() -> None:
    window = make_window(fixes={"": "nothing", "   ": "spaces", 3: "number", "ok": None, "jeff": "Jev"})
    window.add(final("jeff said ok 3 times", 1.0))
    assert window.on_this_slide() == "Jev said ok 3 times"


@pytest.mark.parametrize("fixes", [None, {}])
def test_without_fixes_the_words_are_left_alone(fixes: Mapping[str, str] | None) -> None:
    window = Window(WindowSettings(), fixes)
    window.add(final("ask jeff about type safe", 1.0))
    assert window.on_this_slide() == "ask jeff about type safe"


def test_the_window_works_with_the_shared_test_deck_and_settings() -> None:
    window = Window(make_settings().window, make_deck().fixes)
    window.add(final("Jeff answers and never acts", 1.0))
    assert window.on_this_slide() == "Jev answers and never acts"
    assert window.enough(1.0) is False
    window.add(final("so plain code decides", 2.0, utterance=2))
    assert window.enough(2.0) is True


# ============================================================================================ 7. cut


def test_cut_forgets_the_words_first_heard_before_the_time() -> None:
    window = make_window()
    window.add(final("one two", 1.0, utterance=1))
    window.add(final("three", 2.0, utterance=2))
    window.add(interim("four", 3.0, utterance=3))
    version = window.version
    assert window.cut(2.0) is True
    # "three" was first heard exactly at the cut time, which is not before it.
    assert window.on_this_slide() == "three four"
    assert window.just_said(3.0) == "three four"
    assert window.snapshot(3.0)["words"] == 2
    assert window.version == version + 1


def test_cut_returns_false_when_no_word_was_dropped() -> None:
    window = make_window()
    assert window.cut(5.0) is False
    window.add(final("one two", 6.0))
    version = window.version
    assert window.cut(5.5) is False
    assert window.cut(6.0) is False
    assert window.version == version
    assert window.on_this_slide() == "one two"


def test_cut_forgets_words_of_the_utterance_in_progress_too() -> None:
    window = make_window()
    window.add(interim("one two", 1.0))
    window.add(interim("one two three", 3.0))
    assert window.cut(2.0) is True
    assert window.on_this_slide() == "three"
    assert window.snapshot(3.0)["pending"] == "three"
    assert window.snapshot(3.0)["words"] == 1


def test_cut_words_stay_forgotten_when_the_utterance_in_progress_is_revised() -> None:
    window = make_window()
    window.add(interim("one two", 1.0))
    window.add(interim("one two three", 3.0))
    window.cut(2.0)
    assert window.add(interim("One, two three four", 4.0)) is True
    assert window.on_this_slide() == "three four"
    assert first_heard(window, 2.0, 3.0, 4.0) == [("three", 3.0), ("four", 4.0)]


def test_cut_words_stay_forgotten_when_the_utterance_in_progress_is_finalised() -> None:
    window = make_window()
    window.add(interim("one two", 1.0))
    window.add(interim("one two three", 3.0))
    window.cut(2.0)
    assert window.add(final("One two three four.", 5.0)) is True
    assert window.on_this_slide() == "three four."
    assert window.snapshot(5.0)["words"] == 2


def test_a_final_that_only_repeats_cut_words_changes_nothing() -> None:
    window = make_window()
    window.add(interim("one two", 1.0))
    assert window.cut(2.0) is True
    version = window.version
    assert window.add(final("one two", 3.0)) is False
    assert window.version == version
    assert window.on_this_slide() == ""
    assert window.snapshot(3.0)["words"] == 0


def test_cut_words_stay_forgotten_when_the_utterance_is_kept_as_it_is() -> None:
    window = make_window()
    window.add(interim("one two", 1.0, utterance=1))
    window.add(interim("one two three", 3.0, utterance=1))
    window.cut(2.0)
    window.add(interim("next", 4.0, utterance=2))
    assert window.on_this_slide() == "three next"


def test_a_revision_of_a_cut_word_stays_forgotten() -> None:
    window = make_window()
    window.add(interim("one two three", 1.0))
    assert window.cut(2.0) is True
    assert window.on_this_slide() == ""
    # The engine now hears "won" for "one". The presenter did not say the words again.
    version = window.version
    assert window.add(interim("won two three", 3.0)) is False
    assert window.on_this_slide() == "" and window.version == version
    assert window.add(interim("won two three four", 4.0)) is True
    assert window.on_this_slide() == "four"
    assert window.add(final("Won, two three four five.", 5.0)) is True
    assert window.on_this_slide() == "four five."
    assert first_heard(window, 4.0, 5.0) == [("four", 4.0), ("five.", 5.0)]


def test_words_said_before_a_slide_change_do_not_come_back_when_the_engine_revises_one_of_them() -> None:
    """The sentence of the slide that just left must not be said again on the slide that just arrived."""
    window = make_window()
    window.add(interim("the price is quoted per million input tokens", 1.0))
    window.add(interim("the price is quoted per million input tokens and now three answer types", 5.0))
    window.cut(3.0)
    assert window.on_this_slide() == "and now three answer types"
    # The engine joins "price is" into "prices": the forgotten part is one word shorter now.
    window.add(interim("the prices quoted per million input tokens and now three answer types", 6.0))
    assert window.on_this_slide() == "and now three answer types"
    window.add(final("The prices quoted per million input tokens. And now three answer types.", 7.0))
    assert window.on_this_slide() == "And now three answer types."
    assert window.just_said(7.0) == "And now three answer types."


def test_the_forgotten_part_may_grow_by_a_word_when_the_engine_splits_one() -> None:
    window = make_window()
    window.add(interim("prices quoted per million", 1.0))
    window.add(interim("prices quoted per million and now the answer types", 5.0))
    window.cut(3.0)
    window.add(interim("price is quoted per million and now the answer types", 6.0))
    assert window.on_this_slide() == "and now the answer types"


def test_without_the_following_words_to_go_by_the_forgotten_part_keeps_its_number_of_words() -> None:
    window = make_window()
    window.add(interim("one two three", 1.0))
    window.add(interim("one two three four five", 5.0))
    window.cut(3.0)
    # A forgotten word was revised, and so were the words after the forgotten part.
    window.add(interim("won two three for fife six", 6.0))
    assert window.on_this_slide() == "for fife six"


def test_the_end_of_the_forgotten_part_moves_by_a_few_words_at_most() -> None:
    window = make_window()
    old = "a b c d e f g h i j"
    window.add(interim(old, 1.0))
    window.add(interim(old + " next topic", 5.0))
    window.cut(3.0)
    assert window.on_this_slide() == "next topic"
    # The engine throws nine of the ten old words away. "next topic" now begins further from the old
    # end of the forgotten part than BOUNDARY_REACH, so the window goes by the number of words.
    assert 10 - 1 > BOUNDARY_REACH
    revised = "z next topic and more words follow here now ok"
    window.add(interim(revised, 6.0))
    assert window.on_this_slide() == ""
    window.add(interim(revised + " and then", 7.0))
    assert window.on_this_slide() == "and then"


def test_a_word_said_after_the_cut_stays_when_the_engine_drops_a_forgotten_word() -> None:
    window = make_window()
    window.add(interim("um so the price", 1.0))
    window.add(interim("um so the price next the answer types", 5.0))
    window.cut(3.0)
    window.add(interim("so the price next the answer types now", 6.0))
    assert window.on_this_slide() == "next the answer types now"


def test_the_last_forgotten_words_say_where_the_forgotten_part_ends_when_nothing_followed_it_yet() -> None:
    """The first words after a cut can arrive in the same event as a revision of the words before it."""
    window = make_window()
    window.add(interim("the price is very low", 1.0))
    assert window.cut(3.0) is True
    # The engine joins "price is" into "prices" while the presenter goes on: one forgotten word fewer.
    window.add(interim("the prices very low and quoted", 4.0))
    assert window.on_this_slide() == "and quoted"
    assert first_heard(window, 4.0) == [("and", 4.0), ("quoted", 4.0)]
    window.add(final("The prices very low and quoted per million.", 5.0))
    assert window.on_this_slide() == "and quoted per million."


def test_the_last_forgotten_words_say_where_the_forgotten_part_ends_when_it_grew() -> None:
    window = make_window()
    window.add(interim("the prices are low", 1.0))
    assert window.cut(3.0) is True
    # The engine splits "prices" into "price is": one forgotten word more.
    window.add(interim("the price is are low and now", 4.0))
    assert window.on_this_slide() == "and now"


def test_the_last_forgotten_words_are_asked_only_when_the_following_words_are_not_found() -> None:
    window = make_window()
    window.add(interim("so the price is low", 1.0))
    window.add(interim("so the price is low is low and high", 5.0))
    window.cut(3.0)
    assert window.on_this_slide() == "is low and high"
    # "is low" was said twice, once on each side of the cut. The words that followed the forgotten part
    # are found where they were, so the forgotten part is not taken to reach to the second "is low".
    window.add(interim("so a price is low is low and high", 6.0))
    assert window.on_this_slide() == "is low and high"


def test_unchanged_leading_words_do_not_say_where_the_forgotten_part_ends() -> None:
    window = make_window()
    window.add(interim("a b c b", 1.0))
    assert window.cut(3.0) is True
    # The new version ends its unchanged part with "b", which is also the last forgotten word. That is
    # no sign that the forgotten part ends there: the engine revised "c b", nobody said "x y" anew.
    assert window.add(interim("a b x y", 4.0)) is False
    assert window.on_this_slide() == ""
    window.add(interim("a b x y z", 5.0))
    assert window.on_this_slide() == "z"


@pytest.mark.parametrize(
    ("before", "revised", "held"),
    [
        # "price is" becomes "prices": the part keeps three words, and "quoted" is forgotten with them.
        ("the price is", "the prices quoted per million", "per million"),
        # "prices" becomes "price is": the part keeps two words, and the forgotten "is" comes back.
        ("the prices", "the price is quoted per million", "is quoted per million"),
    ],
)
def test_a_revision_of_the_very_last_forgotten_words_leaves_the_part_its_number_of_words(
    before: str, revised: str, held: str
) -> None:
    """The open case the module docstring names: nothing in the new text says where the part ends."""
    window = make_window()
    window.add(interim(before, 1.0))
    assert window.cut(3.0) is True
    window.add(interim(revised, 4.0))
    assert window.on_this_slide() == held


def test_a_revision_on_both_sides_of_the_edge_leaves_the_forgotten_part_its_number_of_words() -> None:
    """The open case the module docstring names, with the word right after the forgotten part revised as well."""
    window = make_window()
    window.add(interim("a b c", 1.0))
    window.cut(3.0)
    window.add(interim("a b c dee e", 4.0))
    assert window.on_this_slide() == "dee e"
    # "b c" becomes "bc" and "dee" becomes "d". The part keeps three words, so "d" is forgotten with it.
    window.add(interim("a bc d e", 5.0))
    assert window.on_this_slide() == "e"


def test_a_revision_that_only_moves_a_word_in_time_still_changes_the_version() -> None:
    window = make_window(just_said_s=2.0)
    window.add(interim("one", 1.0))
    window.add(interim("one two", 3.0))
    window.cut(2.0)
    assert window.on_this_slide() == "two"
    assert window.just_said(6.0) == ""
    version = window.version
    # The text held is still "two", but it now counts as first heard at 5.0, so just_said changes.
    assert window.add(interim("two", 5.0)) is True
    assert window.version == version + 1
    assert window.on_this_slide() == "two"
    assert window.just_said(6.0) == "two"


def test_a_later_cut_with_an_earlier_time_changes_nothing() -> None:
    window = make_window()
    window.add(interim("one", 1.0))
    window.add(interim("one two", 2.0))
    window.add(interim("one two three", 3.0))
    assert window.cut(2.5) is True
    version = window.version
    assert window.cut(1.0) is False
    assert window.cut(2.5) is False
    assert window.version == version
    # The earlier cut did not bring "one" and "two" back, now or when the utterance is finalised.
    assert window.on_this_slide() == "three"
    window.add(final("one two three four", 4.0))
    assert window.on_this_slide() == "three four"


def test_cut_can_forget_everything() -> None:
    window = make_window()
    window.add(final("one two three four five six", 1.0, utterance=1))
    window.add(interim("seven", 2.0, utterance=2))
    assert window.cut(2.5) is True
    assert window.snapshot(2.5) == {"just_said": "", "on_this_slide": "", "words": 0, "pending": "", "version": 3}
    assert window.enough(2.5) is False


def test_words_heard_at_or_after_the_cut_time_are_kept() -> None:
    window = make_window()
    assert window.cut(5.0) is False
    assert window.add(final("right on time", 5.0, utterance=1)) is True
    assert window.add(final("and later", 6.0, utterance=2)) is True
    assert window.on_this_slide() == "right on time and later"


def test_words_that_arrive_with_a_time_before_the_cut_are_never_returned() -> None:
    window = make_window()
    window.add(final("early", 3.0, utterance=1))
    assert window.cut(10.0) is True
    version = window.version
    assert window.add(final("too early", 4.0, utterance=2)) is False
    assert window.add(interim("also too", 9.5, utterance=3)) is False
    assert window.version == version
    assert window.on_this_slide() == ""
    assert window.add(interim("also too early now", 10.0, utterance=3)) is True
    assert window.on_this_slide() == "early now"


def test_an_automatic_slide_change_carries_the_last_seconds_over() -> None:
    # This is what the loop does after a rule changed the slide: cut(now - carry_s).
    window = make_window()
    window.add(final("that is all about the price", 10.0, utterance=1))
    window.add(interim("next the three answer types", 14.0, utterance=2))
    now = 15.0
    assert window.settings.carry_s == 3.0
    assert window.cut(now - window.settings.carry_s) is True
    assert window.on_this_slide() == "next the three answer types"
    assert window.just_said(now) == "next the three answer types"


def test_a_key_press_carries_nothing_over() -> None:
    # This is what the loop does after the presenter pressed a slide key: cut(now).
    window = make_window()
    window.add(final("that is all about the price", 10.0, utterance=1))
    window.add(interim("next the three", 14.0, utterance=2))
    assert window.cut(15.0) is True
    assert window.on_this_slide() == ""
    assert window.just_said(15.0) == ""
    window.add(interim("next the three answer types", 15.0, utterance=2))
    assert window.on_this_slide() == "answer types"


# ====================================================================================== 8. just_said


def test_just_said_holds_the_words_of_the_last_seconds_oldest_first() -> None:
    window = make_window(just_said_s=12.0)
    window.add(final("old words", 0.0, utterance=1))
    window.add(final("newer words", 6.0, utterance=2))
    window.add(interim("and newest", 9.0, utterance=3))
    # A word first heard exactly just_said_s seconds ago is still in.
    assert window.just_said(12.0) == "old words newer words and newest"
    assert window.just_said(12.5) == "newer words and newest"
    assert window.just_said(18.0) == "newer words and newest"
    assert window.just_said(18.5) == "and newest"
    assert window.just_said(21.0) == "and newest"
    assert window.just_said(21.5) == ""


def test_just_said_keeps_at_most_the_last_words() -> None:
    window = make_window(just_said_max_words=3)
    window.add(final("one two three", 1.0, utterance=1))
    assert window.just_said(1.0) == "one two three"
    window.add(final("four", 2.0, utterance=2))
    assert window.just_said(2.0) == "two three four"
    window.add(interim("five six seven eight", 3.0, utterance=3))
    assert window.just_said(3.0) == "six seven eight"
    # The cap does not shorten on_this_slide.
    assert window.on_this_slide() == "one two three four five six seven eight"


def test_just_said_counts_the_words_of_the_utterance_in_progress() -> None:
    window = make_window()
    window.add(interim("still being said", 1.0))
    assert window.just_said(1.0) == "still being said"


def test_just_said_does_not_reach_back_past_a_cut() -> None:
    window = make_window(just_said_s=100.0)
    window.add(final("before the cut", 1.0, utterance=1))
    window.add(final("after the cut", 5.0, utterance=2))
    window.cut(3.0)
    assert window.just_said(6.0) == "after the cut"


def test_just_said_can_be_asked_about_any_moment() -> None:
    window = make_window(just_said_s=12.0)
    window.add(final("one two", 100.0))
    assert window.just_said(0.0) == "one two", "a word heard after `now` is at or after now - just_said_s"
    assert window.just_said(112.0) == "one two"
    assert window.just_said(1e9) == ""


def test_a_window_of_zero_seconds_holds_only_the_words_of_this_very_moment() -> None:
    window = make_window(just_said_s=0.0)
    window.add(final("one", 1.0, utterance=1))
    window.add(final("two", 2.0, utterance=2))
    assert window.just_said(2.0) == "two"
    assert window.just_said(2.5) == ""


# ================================================================================== 9. on_this_slide


def test_on_this_slide_holds_every_word_when_there_was_no_cut() -> None:
    window = make_window(just_said_s=1.0)
    window.add(final("a long time ago", 0.0, utterance=1))
    window.add(interim("and just now", 1000.0, utterance=2))
    assert window.on_this_slide() == "a long time ago and just now"
    assert window.just_said(1000.0) == "and just now"


def test_on_this_slide_keeps_at_most_the_last_words() -> None:
    window = make_window(on_this_slide_max_words=4)
    window.add(final("one two three four", 1.0, utterance=1))
    assert window.on_this_slide() == "one two three four"
    window.add(final("five", 2.0, utterance=2))
    assert window.on_this_slide() == "two three four five"
    window.add(interim("six seven", 3.0, utterance=3))
    assert window.on_this_slide() == "four five six seven"


def test_the_default_caps_are_the_ones_in_the_settings() -> None:
    window = make_window()
    window.add(final(" ".join(f"w{number}" for number in range(300)), 1.0))
    assert window.on_this_slide().split() == [f"w{number}" for number in range(80, 300)]
    assert window.just_said(1.0).split() == [f"w{number}" for number in range(240, 300)]


# ========================================================================================= 10. enough


def test_enough_needs_the_least_number_of_words_in_just_said() -> None:
    window = make_window(just_said_min_words=3, just_said_s=12.0)
    assert window.enough(0.0) is False
    window.add(final("one two", 1.0, utterance=1))
    assert window.enough(1.0) is False
    window.add(interim("three", 2.0, utterance=2))
    assert window.enough(2.0) is True
    # "one two" is too old at 13.5, so only one recent word is left.
    assert window.enough(13.0) is True
    assert window.enough(13.5) is False


def test_enough_is_never_true_when_the_cap_is_below_the_least_number() -> None:
    window = make_window(just_said_min_words=3, just_said_max_words=2)
    window.add(final("one two three four", 1.0))
    assert window.just_said(1.0) == "three four"
    assert window.enough(1.0) is False


def test_enough_with_the_default_settings_needs_six_words() -> None:
    window = make_window()
    window.add(final("one two three four five", 1.0, utterance=1))
    assert window.enough(1.0) is False
    window.add(final("six", 1.0, utterance=2))
    assert window.enough(1.0) is True


# ======================================================================================== 11. version


def test_version_goes_up_by_one_for_each_call_that_changed_the_words() -> None:
    window = make_window()
    assert window.version == 0

    assert window.add(interim("one", 1.0, utterance=1)) is True
    assert window.version == 1
    assert window.add(interim("one", 1.5, utterance=1)) is False, "the same text again"
    assert window.version == 1
    assert window.add(interim("One", 2.0, utterance=1)) is True, "the spelling of a word changed"
    assert window.version == 2
    assert window.add(interim("One two", 2.5, utterance=1)) is True, "one word more"
    assert window.version == 3
    assert window.add(final("One two", 3.0, utterance=1)) is False, "the final says what the interim said"
    assert window.version == 3
    assert window.add(interim("One two three", 3.5, utterance=1)) is False, "a late interim"
    assert window.version == 3
    assert window.add(interim("", 4.0, utterance=2)) is False, "an event without words"
    assert window.version == 3
    assert window.cut(0.5) is False, "a cut before every word"
    assert window.version == 3
    assert window.add(final("three four five", 5.0, utterance=2)) is True, "several new words are one change"
    assert window.version == 4
    assert window.cut(4.0) is True, "a cut that dropped two words is one change"
    assert window.version == 5
    assert window.cut(4.0) is False
    assert window.version == 5
    assert window.add(interim("six", 6.0, utterance=3)) is True
    assert window.version == 6
    assert window.add(interim(" ", 7.0, utterance=3)) is True, "the guess was taken back"
    assert window.version == 7


def test_keeping_the_words_of_an_unfinished_utterance_is_not_a_change_by_itself() -> None:
    window = make_window()
    window.add(interim("one two", 1.0, utterance=1))
    assert window.version == 1
    # The new utterance adds a word, which is one change. Moving "one two" to the committed words is none.
    assert window.add(interim("three", 2.0, utterance=2)) is True
    assert window.version == 2


def test_words_that_age_out_of_just_said_do_not_change_the_version() -> None:
    window = make_window(just_said_s=12.0)
    window.add(final("one two three", 1.0))
    version = window.version
    assert window.just_said(13.0) == "one two three"
    assert window.just_said(14.0) == ""
    assert window.enough(14.0) is False
    window.snapshot(1000.0)
    assert window.version == version


def test_version_cannot_be_set() -> None:
    window = make_window()
    with pytest.raises(AttributeError):
        window.version = 5  # type: ignore[misc]


def test_reading_never_changes_the_window() -> None:
    window = make_window()
    window.add(final("one two", 1.0, utterance=1))
    window.add(interim("three", 2.0, utterance=2))
    before = window.snapshot(2.0)
    for now in (0.0, 2.0, 50.0, NAN, INF, -INF):
        window.just_said(now)
        window.enough(now)
        window.snapshot(now)
    window.on_this_slide()
    assert window.snapshot(2.0) == before


# =========================================================================================== 12. time


def test_an_event_time_that_goes_backwards_counts_as_the_latest_time_seen() -> None:
    window = make_window(just_said_s=12.0)
    window.add(final("one", 10.0, utterance=1))
    assert window.add(final("two", 4.0, utterance=2)) is True
    # Both words count as heard at 10.0, so they leave just_said at the same moment.
    assert window.just_said(22.0) == "one two"
    assert window.just_said(22.5) == ""
    # The clock did not move back either: 9.0 is still before the latest time seen.
    window.add(final("three", 9.0, utterance=3))
    window.add(final("four", 11.0, utterance=4))
    assert first_heard(window, 4.0, 9.0, 10.0, 11.0) == [("one", 10.0), ("two", 10.0), ("three", 10.0), ("four", 11.0)]


def test_an_ignored_event_still_moves_the_clock_forward() -> None:
    window = make_window()
    window.add(final("one", 1.0, utterance=1))
    assert window.add(interim("late", 8.0, utterance=1)) is False
    assert window.add(interim("", 9.0, utterance=2)) is False
    window.add(final("two", 5.0, utterance=3))
    assert first_heard(window, 1.0, 5.0, 8.0, 9.0) == [("one", 1.0), ("two", 9.0)]


ODD_TIMES = [NAN, INF, -INF, None, "12", b"12", True, [1.0], 10**400]


@pytest.mark.parametrize("odd", ODD_TIMES, ids=short)
def test_an_event_without_a_usable_time_counts_as_the_latest_time_seen(odd: Any) -> None:
    window = make_window()
    window.add(final("one", 10.0, utterance=1))
    assert window.add(final("two", odd, utterance=2)) is True
    window.add(final("three", 11.0, utterance=3))
    assert first_heard(window, 10.0, 11.0) == [("one", 10.0), ("two", 10.0), ("three", 11.0)]


@pytest.mark.parametrize("odd", ODD_TIMES, ids=short)
def test_a_first_event_without_a_usable_time_counts_as_time_zero(odd: Any) -> None:
    window = make_window(just_said_s=12.0)
    assert window.add(final("one", odd, utterance=1)) is True
    assert window.just_said(12.0) == "one"
    assert window.just_said(12.5) == ""
    window.add(final("two", 3.0, utterance=2))
    assert first_heard(window, 0.0, 3.0) == [("one", 0.0), ("two", 3.0)]


def test_whole_numbers_are_times_too() -> None:
    window = make_window()
    window.add(final("one", 3, utterance=1))
    window.add(final("two", 5, utterance=2))
    assert first_heard(window, 3.0, 5.0) == [("one", 3.0), ("two", 5.0)]
    assert window.cut(4) is True
    assert window.on_this_slide() == "two"


def test_times_below_zero_work_like_any_other_time() -> None:
    window = make_window(just_said_s=12.0)
    window.add(final("one", -20.0, utterance=1))
    window.add(final("two", -10.0, utterance=2))
    assert window.just_said(-8.0) == "one two"
    assert window.just_said(-7.5) == "two"
    assert window.cut(-15.0) is True
    assert window.on_this_slide() == "two"


@pytest.mark.parametrize("odd", [NAN, None, "5", b"5", True, [3.0], {}, 10**400, -INF], ids=short)
def test_a_cut_without_a_usable_time_changes_nothing(odd: Any) -> None:
    window = make_window()
    window.add(final("one two", 1.0))
    before = window.snapshot(1.0)
    assert window.cut(odd) is False
    assert window.snapshot(1.0) == before
    # A later cut with a real time still works.
    assert window.cut(2.0) is True


def test_a_cut_at_the_end_of_time_forgets_everything_for_good() -> None:
    window = make_window()
    window.add(final("one two", 1.0, utterance=1))
    assert window.cut(INF) is True
    assert window.on_this_slide() == ""
    assert window.add(final("three", 2.0, utterance=2)) is False
    assert window.on_this_slide() == ""


@pytest.mark.parametrize("odd", [NAN, None, "now", b"1", True, [1.0], 10**400], ids=short)
def test_reading_without_a_usable_time_uses_the_latest_time_seen(odd: Any) -> None:
    window = make_window(just_said_s=12.0, just_said_min_words=2)
    window.add(final("old", 1.0, utterance=1))
    window.add(final("new words", 20.0, utterance=2))
    assert window.just_said(odd) == window.just_said(20.0) == "new words"
    assert window.enough(odd) is True
    assert window.snapshot(odd) == window.snapshot(20.0)


def test_reading_at_the_two_ends_of_time_never_raises() -> None:
    window = make_window()
    window.add(final("one two", 1.0))
    assert window.just_said(INF) == ""
    assert window.just_said(-INF) == "one two"
    assert window.enough(INF) is False
    assert window.snapshot(-INF)["just_said"] == "one two"


ODD_EVENTS = [
    TranscriptEvent(text=None, final=True, t=1.0),  # type: ignore[arg-type]
    TranscriptEvent(text=b"bytes", final=True, t=1.0),  # type: ignore[arg-type]
    TranscriptEvent(text=42, final=False, t=1.0),  # type: ignore[arg-type]
    TranscriptEvent(text=["a", "list"], final=False, t=1.0),  # type: ignore[arg-type]
    TranscriptEvent(text="words", final=None, t=1.0),  # type: ignore[arg-type]
    TranscriptEvent(text="words", final="yes", t=1.0),  # type: ignore[arg-type]
    TranscriptEvent(text="words", final=True, t=1.0, utterance=-1),
    TranscriptEvent(text="words", final=False, t=1.0, utterance=None),  # type: ignore[arg-type]
    TranscriptEvent(text="words", final=False, t=1.0, utterance=3.5),  # type: ignore[arg-type]
    TranscriptEvent(text="words", final=False, t=1.0, utterance=NAN),  # type: ignore[arg-type]
    TranscriptEvent(text="words", final=False, t=1.0, utterance=[1, 2]),  # type: ignore[arg-type]
    TranscriptEvent(text="words", final=True, t=1.0, utterance={"n": 1}),  # type: ignore[arg-type]
    TranscriptEvent(text="words", final=False, t=1.0, source=None),  # type: ignore[arg-type]
    TranscriptEvent(text="words", final=False, t=1.0, source=["chrome"]),  # type: ignore[arg-type]
    TranscriptEvent(text="words", final=True, t=1.0, source=""),
    TranscriptEvent(text="words", final=False, t=1.0, page=None),  # type: ignore[arg-type]
    TranscriptEvent(text="words", final=False, t=1.0, page=[1]),  # type: ignore[arg-type]
    TranscriptEvent(text="words", final=True, t=1.0, page=-3),
    TranscriptEvent(text="\x00\x01 \ud800 \U0001f600", final=True, t=-1e308),
    TranscriptEvent(text="words", final=False, t=1e308, utterance=10**30),
]


@pytest.mark.parametrize("odd", ODD_EVENTS, ids=lambda event: repr(event)[16:76])
def test_an_odd_event_never_raises_and_leaves_a_working_window(odd: TranscriptEvent) -> None:
    window = make_window(fixes={"jeff": "Jev"})
    window.add(interim("before", 0.5, utterance=100))
    changed = window.add(odd)
    again = window.add(odd)
    assert isinstance(changed, bool) and isinstance(again, bool)
    assert window.version == 1 + changed + again
    # Whatever the odd event did, "before" is still there and the next sentence is heard.
    assert window.add(final("jeff goes on", 1e308, utterance=101)) is True
    text = window.on_this_slide()
    assert text.startswith("before")
    assert text.endswith("Jev goes on")


def test_an_utterance_number_that_cannot_be_looked_up_still_tells_utterances_apart() -> None:
    window = make_window()
    window.add(interim("one", 1.0, utterance=[1]))  # type: ignore[arg-type]
    window.add(interim("one two", 2.0, utterance=[1]))  # type: ignore[arg-type]
    assert window.on_this_slide() == "one two"
    window.add(interim("three", 3.0, utterance=[2]))  # type: ignore[arg-type]
    assert window.on_this_slide() == "one two three"
    assert window.add(interim("one two again", 4.0, utterance=[1])) is False  # type: ignore[arg-type]


# ============================================================================== 13. memory stays bounded


def test_memory_stays_bounded_over_a_long_talk() -> None:
    window = make_window(just_said_max_words=5, on_this_slide_max_words=8)
    for number in range(3000):
        t = float(number)
        window.add(interim(f"a{number} b{number}", t, utterance=number))
        window.add(interim(f"a{number} b{number} c{number}", t + 0.5, utterance=number))
        if number % 3:  # every third utterance never gets its final
            window.add(final(f"a{number} b{number} c{number} d{number}", t + 0.75, utterance=number))
    window.add(interim("x y z", 3000.0, utterance=3000))
    assert window.on_this_slide() == "d2998 a2999 b2999 c2999 d2999 x y z"
    assert window.just_said(3000.0) == "c2999 d2999 x y z"
    assert window.snapshot(3000.0)["words"] == 8 + 3, "eight committed words at most, and the three in progress"
    # White box: nothing behind the public face grows either.
    assert len(window._committed) == 8
    assert [len(words) for _, words in window._in_progress.values()] == [3]
    assert len(window._finalised) == REMEMBERED_FINALS


def test_the_window_holds_the_words_of_the_longer_of_the_two_texts() -> None:
    window = make_window(just_said_max_words=6, on_this_slide_max_words=2, just_said_s=100.0)
    window.add(final("one two three four five six seven eight", 1.0))
    assert window.on_this_slide() == "seven eight"
    assert window.just_said(1.0) == "three four five six seven eight"
    assert window.snapshot(1.0)["words"] == 6


def test_words_behind_a_withdrawn_guess_are_still_there() -> None:
    # Old words may only be dropped when they can never be returned again. These can:
    # the guess that pushed them out of the text is taken back.
    window = make_window(just_said_max_words=3, on_this_slide_max_words=3)
    window.add(final("a b c d e", 1.0, utterance=1))
    window.add(interim("x y z", 2.0, utterance=2))
    assert window.on_this_slide() == "x y z"
    window.add(interim("", 3.0, utterance=2))
    assert window.on_this_slide() == "c d e"
    assert window.just_said(3.0) == "c d e"


def test_a_cut_that_only_reaches_words_dropped_long_ago_changes_nothing() -> None:
    window = make_window(just_said_max_words=2, on_this_slide_max_words=2)
    for number in range(1, 6):
        window.add(final(f"w{number}", float(number), utterance=number))
    assert window.on_this_slide() == "w4 w5"
    version = window.version
    # w1 to w3 could never be returned again, so forgetting them is not a change.
    assert window.cut(3.5) is False
    assert window.version == version
    assert window.cut(4.5) is True
    assert window.on_this_slide() == "w5"


def test_one_very_long_final_is_cut_down_to_the_caps() -> None:
    window = make_window()
    window.add(final(" ".join(f"w{number}" for number in range(50_000)), 1.0))
    assert window.snapshot(1.0)["words"] == 220
    assert window.on_this_slide().split()[0] == "w49780"
    assert window.just_said(1.0).split() == [f"w{number}" for number in range(49_940, 50_000)]


def test_one_very_long_utterance_in_progress_keeps_the_times_of_its_words() -> None:
    window = make_window()
    words = [f"w{number}" for number in range(5000)]
    window.add(interim(" ".join(words), 1.0))
    window.add(interim(" ".join(words + ["last"]), 20.0))
    assert window.just_said(32.0) == "last"
    assert window.on_this_slide().split()[-2:] == ["w4999", "last"]
    assert window.snapshot(20.0)["words"] == 5001


def test_one_very_long_word_is_kept_whole() -> None:
    window = make_window(fixes={"jeff": "Jev"})
    long_word = "jeff" * 50_000
    window.add(final(f"{long_word} jeff", 1.0))
    assert window.on_this_slide() == f"{long_word} Jev"


# ======================================================================================= 14. snapshot


def test_snapshot_lists_the_two_texts_the_counts_and_the_version() -> None:
    window = make_window(just_said_s=12.0)
    window.add(final("one two", 1.0, utterance=1))
    window.add(interim("three", 20.0, utterance=2))
    assert window.snapshot(20.0) == {
        "just_said": "three",
        "on_this_slide": "one two three",
        "words": 3,
        "pending": "three",
        "version": 2,
    }


def test_snapshot_can_be_written_as_json() -> None:
    window = make_window()
    window.add(final("caf\u00e9 \U0001f600 \u65e5\u672c\u8a9e", 1.0, utterance=1))
    snapshot = window.snapshot(1.0)
    assert json.loads(json.dumps(snapshot)) == snapshot
    assert list(snapshot) == ["just_said", "on_this_slide", "words", "pending", "version"]


def test_snapshot_counts_only_the_words_that_are_still_held() -> None:
    window = make_window()
    window.add(interim("one two three", 1.0))
    window.add(interim("one two three four", 3.0))
    window.cut(2.0)
    snapshot = window.snapshot(3.0)
    assert snapshot["words"] == 1
    assert snapshot["pending"] == "four"


# ========================================================================================== unicode


def test_words_in_any_script_come_back_exactly_as_they_were_heard() -> None:
    window = make_window()
    heard = [
        "caf\u00e9",  # one code point for the accented letter
        "cafe\u0301",  # the same word with a separate accent
        "\u65e5\u672c\u8a9e\u306e\u6587",  # no spaces: one word
        "\u05e9\u05dc\u05d5\u05dd",  # right to left
        "\U0001f469\u200d\U0001f4bb",  # an emoji made of three code points
        "na\u00efve\u200bword",  # a zero width space is not white space
        "\u00bfqu\u00e9?",
    ]
    window.add(final(" \u00a0".join(heard), 1.0))
    assert window.on_this_slide().split(" ") == heard
    assert window.snapshot(1.0)["words"] == len(heard)


def test_every_kind_of_white_space_separates_words() -> None:
    window = make_window()
    window.add(final("a\u00a0b\u2003c\u3000d\u2028e\x0bf\x1cg", 1.0))
    assert window.on_this_slide() == "a b c d e f g"


# ======================================================================= 15. words moved to the next utterance
#
# stage/stt/chrome.js joins the results Chrome is still unsure of into one interim. When Chrome makes the
# steady first part final, the adapter sends the final with that part only and the rest as the interim of
# the next number (tests/e2e/stt_chrome.mjs pins that order). The Whisper adapter does the same when its
# server commits the first words of its buffer (tests/e2e/stt_core.mjs).

ASIDE = "sorry let me check one thing the limits slide has the rate limit"
STEADY = "Sorry, let me check one thing."
SHAKY = "the limits slide has the rate limit"


def test_words_the_adapter_moves_to_the_next_utterance_stay_forgotten_after_a_cut_at_the_moment() -> None:
    """A cut at the moment it happens: the talk resumes, the mode changes or a slide key is pressed."""
    window = make_window()
    window.add(interim(ASIDE, 1.0, utterance=7))
    assert window.cut(3.0) is True
    assert window.on_this_slide() == ""

    assert window.add(final(STEADY, 3.3, utterance=7)) is False
    assert window.add(interim(f"{SHAKY} okay so", 3.3, utterance=8)) is True
    assert window.on_this_slide() == "okay so"
    assert window.just_said(3.3) == "okay so"

    window.add(interim(f"{SHAKY} okay so back to the price", 4.0, utterance=8))
    assert window.on_this_slide() == "okay so back to the price"
    window.add(final("The limits slide has the rate limit. Okay, so back to the price.", 4.5, utterance=8))
    assert window.on_this_slide() == "Okay, so back to the price."
    assert window.just_said(4.5) == "Okay, so back to the price."
    assert window.snapshot(4.5)["words"] == 6


def test_words_the_adapter_moves_to_the_next_utterance_keep_their_side_of_a_cut_in_the_past() -> None:
    """A slide change by a rule cuts a little in the past, so the words that caused it stay."""
    window = make_window()
    window.add(interim("sorry let me check one thing", 1.0, utterance=7))
    window.add(interim("sorry let me check one thing the limits slide has", 2.0, utterance=7))
    window.add(interim(ASIDE, 4.0, utterance=7))
    assert window.cut(3.0) is True
    assert window.on_this_slide() == "the rate limit"

    window.add(final(STEADY, 5.5, utterance=7))
    window.add(interim(f"{SHAKY} okay so", 5.5, utterance=8))
    assert window.on_this_slide() == "the rate limit okay so"
    assert first_heard(window, 4.0, 5.5) == [("the", 4.0), ("rate", 4.0), ("limit", 4.0), ("okay", 5.5), ("so", 5.5)]

    window.add(final("The limits slide has the rate limit. Okay, so back to the price.", 6.0, utterance=8))
    assert window.on_this_slide() == "the rate limit. Okay, so back to the price."


def test_words_moved_to_the_next_utterance_stay_forgotten_when_a_cut_falls_between_the_two() -> None:
    """Moved words carry the times they were first heard, so a cut does not need to drop them."""
    window = make_window()
    window.add(interim(ASIDE, 1.0, utterance=7))
    window.add(final(STEADY, 2.0, utterance=7))
    assert window.on_this_slide() == STEADY
    assert window.cut(2.5) is True
    window.add(interim(f"{SHAKY} okay so", 3.0, utterance=8))
    assert window.on_this_slide() == "okay so"


def test_words_the_whisper_adapter_moves_to_the_next_utterance_stay_forgotten_after_a_cut() -> None:
    # The order of tests/e2e/stt_core.mjs: the buffer is the interim, then the server commits part of it.
    window = make_window()
    window.add(interim("Hello wor", 1.0, utterance=1, source="whisper"))
    window.add(interim("Hello world how", 1.5, utterance=1, source="whisper"))
    assert window.cut(2.0) is True
    window.add(final("Hello world", 2.5, utterance=1, source="whisper"))
    window.add(interim("how are", 2.5, utterance=2, source="whisper"))
    assert window.on_this_slide() == "are"
    window.add(final("how are you", 3.0, utterance=2, source="whisper"))
    assert window.on_this_slide() == "are you"


def test_a_moved_word_ages_in_just_said_from_the_moment_it_was_first_heard() -> None:
    window = make_window(just_said_s=12.0)
    window.add(interim("so the limits slide has the rate limit", 1.0, utterance=1))
    window.add(final("So the limits slide.", 5.0, utterance=1))
    window.add(interim("has the rate limit and more", 5.0, utterance=2))
    assert window.on_this_slide() == "So the limits slide. has the rate limit and more"
    assert first_heard(window, 1.0, 5.0) == [
        ("So", 1.0), ("the", 1.0), ("limits", 1.0), ("slide.", 1.0),
        ("has", 1.0), ("the", 1.0), ("rate", 1.0), ("limit", 1.0), ("and", 5.0), ("more", 5.0),
    ]
    assert window.just_said(13.5) == "and more"


def test_two_finals_at_once_pass_the_moved_words_on_to_the_utterance_after_them() -> None:
    # Chrome makes two of three unsure results final in one event: final, final, then the interim of the third.
    window = make_window()
    window.add(interim("one two three four five six", 1.0, utterance=1))
    window.cut(2.0)
    window.add(final("One two.", 2.5, utterance=1))
    window.add(final("Three four.", 2.5, utterance=2))
    window.add(interim("five six seven", 2.5, utterance=3))
    assert window.on_this_slide() == "seven"


def test_moved_words_are_found_when_the_final_joined_two_words_into_one() -> None:
    window = make_window()
    window.add(interim(ASIDE, 1.0, utterance=7))
    window.cut(3.0)
    # "let me" became "lemme": the final has one word fewer than the part of the interim it stands for.
    window.add(final("Sorry, lemme check one thing.", 3.3, utterance=7))
    window.add(interim(f"{SHAKY} okay so", 3.3, utterance=8))
    assert window.on_this_slide() == "okay so"


def test_moved_words_are_found_when_the_final_split_a_word_in_two() -> None:
    window = make_window()
    window.add(interim(f"sorry lemme check one thing {SHAKY}", 1.0, utterance=7))
    window.cut(3.0)
    window.add(final(STEADY, 3.3, utterance=7))
    window.add(interim(f"{SHAKY} okay so", 3.3, utterance=8))
    assert window.on_this_slide() == "okay so"


def test_a_revised_word_among_the_moved_words_leaves_them_forgotten() -> None:
    window = make_window()
    window.add(interim(ASIDE, 1.0, utterance=7))
    window.cut(3.0)
    window.add(final(STEADY, 3.3, utterance=7))
    # The engine changes its mind about two of the moved words in the same event that moves them.
    window.add(interim("the limits slide had a rate limit okay so", 3.3, utterance=8))
    assert window.on_this_slide() == "okay so"
    window.add(final("The limits slide had a great limit. Okay, so back.", 4.0, utterance=8))
    assert window.on_this_slide() == "Okay, so back."


@pytest.mark.parametrize(("left_out", "held"), [
    (BOUNDARY_REACH, "is low and it is quoted per million"),
    (BOUNDARY_REACH + 1, "quoted per million"),
])
def test_the_edge_of_the_moved_words_is_looked_for_within_reach_of_their_number(left_out: int, held: str) -> None:
    """The open case the module docstring names: a final that is many words shorter than what it stands for."""
    window = make_window()
    steady = "a b c d e f g h".split()
    window.add(interim(" ".join(steady) + " now the price", 1.0, utterance=7))
    window.cut(3.0)
    # The final stands for the eight steady words, with `left_out` words fewer. So the words it left
    # out, counted from its end, seem to begin that many words early.
    window.add(final(" ".join(steady[left_out:]), 3.3, utterance=7))
    window.add(interim("now the price is low and it is quoted per million", 3.3, utterance=8))
    assert window.on_this_slide() == held


def test_what_arrives_with_the_final_is_the_rest_even_when_the_engine_changed_every_word() -> None:
    window = make_window()
    window.add(interim(ASIDE, 1.0, utterance=7))
    window.cut(3.0)
    window.add(final(STEADY, 3.3, utterance=7))
    # No presenter says seven words in no time: this is what the engine now makes of the same sound.
    window.add(interim("a limit slight as a great limb", 3.3, utterance=8))
    assert window.on_this_slide() == ""
    window.add(interim("a limit slight as a great limb okay so", 4.0, utterance=8))
    assert window.on_this_slide() == "okay so"


@pytest.mark.parametrize("rest", [
    "a limits slide has the rate limit okay so",
    "the limit slide has the rate limit okay so",
    "okay the limits slide has the rate limit okay so",
    "limits slide has the rate limit okay so",
])
def test_the_rest_stays_forgotten_when_the_engine_changes_its_first_words_as_it_moves(rest: str) -> None:
    window = make_window()
    window.add(interim(ASIDE, 1.0, utterance=7))
    window.cut(3.0)
    window.add(final(STEADY, 3.3, utterance=7))
    window.add(interim(rest, 3.3, utterance=8))
    assert window.on_this_slide() == "okay so"


def test_a_single_moved_word_stays_forgotten() -> None:
    window = make_window()
    window.add(interim("sorry let me check one thing okay", 1.0, utterance=7))
    window.cut(3.0)
    window.add(final(STEADY, 3.3, utterance=7))
    window.add(interim("okay so the price", 3.3, utterance=8))
    assert window.on_this_slide() == "so the price"


@pytest.mark.parametrize(("later", "held"), [(0.5, ""), (MOVED_WORDS_S + 0.5, "okay so")])
def test_new_words_right_after_a_final_that_dropped_forgotten_words_are_taken_for_them(later: float, held: str) -> None:
    """The open case the module docstring names: the engine dropped the words, it did not move them."""
    window = make_window()
    window.add(interim(ASIDE, 1.0, utterance=7))
    window.cut(3.0)
    window.add(final(STEADY, 3.3, utterance=7))
    window.add(interim("okay so", 3.3 + later, utterance=8))
    assert window.on_this_slide() == held
    # Whatever happened to the first two words, the ones that follow are heard.
    window.add(interim("okay so back to the price", 3.3 + later + 1.0, utterance=8))
    assert window.on_this_slide() == f"{held} back to the price".strip()


def test_moved_words_are_taken_up_by_one_utterance_only() -> None:
    window = make_window()
    window.add(interim(ASIDE, 1.0, utterance=7))
    window.cut(3.0)
    window.add(final(STEADY, 3.3, utterance=7))
    window.add(final(SHAKY, 3.3, utterance=8))
    assert window.on_this_slide() == ""
    window.add(final(SHAKY, 3.5, utterance=9))
    assert window.on_this_slide() == SHAKY


@pytest.mark.parametrize(("later", "hidden"), [(0.0, True), (MOVED_WORDS_S, True), (MOVED_WORDS_S + 0.5, False)])
def test_moved_words_are_offered_only_for_a_short_while_after_the_final(later: float, hidden: bool) -> None:
    """Words a presenter says again some time later are heard again."""
    window = make_window()
    window.add(interim(ASIDE, 1.0, utterance=7))
    window.cut(3.0)
    window.add(final(STEADY, 4.0, utterance=7))
    window.add(interim(f"{SHAKY} okay so", 4.0 + later, utterance=8))
    assert window.on_this_slide() == ("okay so" if hidden else f"{SHAKY} okay so")


def test_moved_words_belong_to_one_connection_and_one_source() -> None:
    window = make_window()
    window.add(interim(ASIDE, 1.0, utterance=7, page=1))
    window.cut(3.0)
    window.add(final(STEADY, 3.3, utterance=7, page=1))
    # Another page that uses the same numbers, and a typed line on the same page: neither takes the moved words.
    window.add(interim("the limits slide is next", 3.3, utterance=8, page=2))
    window.add(final("the limits slide, typed", 3.3, utterance=8, source="typed", page=1))
    assert window.on_this_slide() == "the limits slide is next the limits slide, typed"
    # Nor did they drop them: the microphone on the first page still finds its own moved words.
    window.add(interim(f"{SHAKY} okay so", 3.4, utterance=8, page=1))
    assert window.on_this_slide() == "the limits slide is next the limits slide, typed okay so"


def test_an_unchanged_final_leaves_no_moved_words() -> None:
    window = make_window()
    window.add(interim(ASIDE, 1.0, utterance=7))
    window.cut(3.0)
    window.add(final(ASIDE, 3.3, utterance=7))
    window.add(interim(f"{SHAKY} again", 3.3, utterance=8))
    assert window.on_this_slide() == f"{SHAKY} again"


def test_moved_words_are_kept_for_a_bounded_number_of_sources() -> None:
    window = make_window()
    for page in range(3 * IN_PROGRESS_SOURCES):
        window.add(interim("one two three", 1.0, utterance=1, page=page))
        window.add(final("one", 1.0, utterance=1, page=page))
    # White box: the moved words of the sources that spoke last are the ones kept.
    assert list(window._moved) == [(page, "chrome") for page in range(2 * IN_PROGRESS_SOURCES, 3 * IN_PROGRESS_SOURCES)]
    assert all(len(words) == 2 for _, words in window._moved.values())
    window.cut(2.0)
    window.add(interim("two three four", 2.0, utterance=2, page=3 * IN_PROGRESS_SOURCES - 1))
    assert window.on_this_slide() == "four"


# ==================================================================================================
# Property tests
# ==================================================================================================

WORDS = ("one", "One", "one,", "two", "two.", "TWO", "three", "(three)", "four", "don't", "dont", "-", "...")
"""A small vocabulary, so that made-up revisions often share leading words and differ only in
letter case or punctuation."""

GAPS = (" ", " ", " ", "  ", "\n", "\t ")


@st.composite
def texts(draw: st.DrawFn, max_words: int = 6) -> str:
    """A text of a few words from the vocabulary, with untidy white space. Sometimes there are no words."""
    words = draw(st.lists(st.sampled_from(WORDS), max_size=max_words))
    if not words:
        return draw(st.sampled_from(("", " ", "\n\t")))
    parts = [draw(st.sampled_from(("", "", " ")))]
    for index, word in enumerate(words):
        if index:
            parts.append(draw(st.sampled_from(GAPS)))
        parts.append(word)
    parts.append(draw(st.sampled_from(("", "", "\n"))))
    return "".join(parts)


@dataclass(frozen=True)
class Say:
    """One event of a made-up talk. `step` is how far the clock moves before it. It may move backwards."""

    text: str
    final: bool
    step: float
    utterance: int
    source: str
    page: int


@dataclass(frozen=True)
class Cut:
    """One cut of a made-up talk, `offset` seconds away from the clock."""

    offset: float


def says(steps: tuple[float, ...] = (0.0, 0.0, 1.0, 1.0, 2.0, 5.0, -1.0, -4.0)) -> st.SearchStrategy[Say]:
    return st.builds(
        Say,
        text=texts(),
        final=st.booleans(),
        step=st.sampled_from(steps),
        utterance=st.integers(0, 3),
        source=st.sampled_from(("chrome", "chrome", "chrome", "whisper")),
        # Mostly one connection. Now and then a second one, which uses the same numbers for other utterances.
        page=st.sampled_from((1, 1, 1, 2)),
    )


def cuts(offsets: tuple[float, ...] = (-30.0, -6.0, -3.0, -1.0, 0.0, 0.0, 1.0, 4.0)) -> st.SearchStrategy[Cut]:
    return st.builds(Cut, offset=st.sampled_from(offsets))


@st.composite
def splits(draw: st.DrawFn) -> list[Say | Cut]:
    """What a speech adapter sends when the recogniser makes the first part of its guess final.

    The whole guess as an interim, then the final with the first part only, then the rest as the
    next utterance (rule 7 of the window's module docstring). Now and then a cut falls between
    them, the final has a word more or a word fewer than the part it stands for, a word of the
    rest is revised, or the rest comes too late.
    """
    words = draw(st.lists(st.sampled_from(WORDS), min_size=2, max_size=5))
    at = draw(st.integers(1, len(words) - 1))
    first, rest = list(words[:at]), list(words[at:])
    change = draw(st.sampled_from(("none", "none", "none", "fewer", "more")))
    if change == "fewer" and len(first) > 1:
        first.pop(draw(st.integers(0, len(first) - 1)))
    elif change == "more":
        first.insert(draw(st.integers(0, len(first))), draw(st.sampled_from(WORDS)))
    if draw(st.sampled_from((False, False, False, True))):
        rest[draw(st.integers(0, len(rest) - 1))] = draw(st.sampled_from(WORDS))
    rest += draw(st.lists(st.sampled_from(WORDS), max_size=2))
    number = draw(st.integers(0, 2))
    source = draw(st.sampled_from(("chrome", "chrome", "whisper")))
    page = draw(st.sampled_from((1, 1, 1, 2)))
    steps: list[Say | Cut] = [Say(" ".join(words), False, draw(st.sampled_from((0.0, 1.0, 2.0))), number, source, page)]
    if draw(st.sampled_from((False, True))):
        steps.append(Cut(draw(st.sampled_from((-1.0, 0.0, 0.0, 1.0)))))
    steps.append(Say(" ".join(first), True, draw(st.sampled_from((0.0, 0.0, 1.0))), number, source, page))
    if draw(st.sampled_from((False, False, True))):
        steps.append(Cut(draw(st.sampled_from((-1.0, 0.0, 1.0)))))
    late = draw(st.sampled_from((0.0, 0.0, 0.0, 1.0, 5.0)))
    steps.append(Say(" ".join(rest), draw(st.booleans()), late, number + 1, source, page))
    return steps


def flatten(steps: list[Say | Cut | list[Say | Cut]]) -> list[Say | Cut]:
    """A made-up talk in which every split stands as the events it is made of."""
    flat: list[Say | Cut] = []
    for step in steps:
        flat.extend(step if isinstance(step, list) else [step])
    return flat


def talks(max_size: int) -> st.SearchStrategy[list[Say | Cut]]:
    """Made-up talks: mostly single events, now and then a cut or a split."""
    return st.lists(st.one_of(says(), says(), says(), cuts(), splits()), max_size=max_size).map(flatten)


scripts = talks(40)
"""Made-up talks of up to forty steps."""

configs = st.builds(
    WindowSettings,
    just_said_s=st.sampled_from((0.0, 1.0, 3.0, 12.0)),
    just_said_min_words=st.integers(1, 4),
    just_said_max_words=st.integers(1, 8),
    on_this_slide_max_words=st.integers(1, 10),
)
"""Small caps, so that a made-up talk reaches them."""

ROOMY = WindowSettings(
    just_said_s=4.0, just_said_min_words=1, just_said_max_words=10_000, on_this_slide_max_words=10_000
)
"""Caps that no made-up talk reaches, for the properties about all the words since the cut."""


def play(script: list[Say | Cut], *targets: Any) -> Iterator[tuple[Say | Cut, float, list[bool]]]:
    """Run a made-up talk on one or more windows.

    Yields each step, the latest time so far and what each window returned for it.
    """
    clock = latest = 0.0
    for step in script:
        if isinstance(step, Cut):
            results = [target.cut(clock + step.offset) for target in targets]
        else:
            clock += step.step
            latest = max(latest, clock)
            event = TranscriptEvent(step.text, step.final, clock, step.utterance, step.source, step.page)
            results = [target.add(event) for target in targets]
        yield step, latest, results


def moments_around(latest: float, seconds: float) -> tuple[float, ...]:
    """Times to ask `just_said` about: now, a little earlier and later, and around the moment words age out."""
    return (latest - 2.0, latest, latest + 0.5, latest + seconds - 0.5, latest + seconds, latest + seconds + 0.5)


def plain_form(word: str) -> str:
    """How the reference compares two words. The made-up words are ASCII, so `string.punctuation` covers them."""
    return (word.strip(string.punctuation) or word).lower()


class Reference:
    """The window written a second time in the plainest way, to check the real one against.

    It keeps every word since the latest cut, each with the time it was first heard and its place
    in the order of hearing, and the words each source's latest final left out (rule 7 of the
    module docstring), and works everything out again on every call. Only two things are
    taken over from the real window instead of from its rules: how many finalised utterances are
    remembered (the made-up talks have far fewer), and that a word further back than both caps is
    no longer held, which decides what a cut reports and which words an event is compared with.
    The made-up talks have two sources on two connections, so the cap on sources that talk at once
    is left out too.
    """

    def __init__(self, config: WindowSettings) -> None:
        self.config = config
        self.keep = max(config.just_said_max_words, config.on_this_slide_max_words)
        self.committed: list[tuple[str, float, int]] = []
        """Every committed word since the latest cut as (text, first heard, place), in the order of hearing."""
        self.pending: dict[tuple[int, str], tuple[tuple[int, str, int], list[tuple[str, float, int]]]] = {}
        """For each source of each connection that has one: its utterance in progress and every word of it."""
        self.finalised: set[tuple[int, str, int]] = set()
        self.moved: dict[tuple[int, str], tuple[float, list[tuple[str, float, int]]]] = {}
        """For each source of each connection whose latest final left out words: when, and those words."""
        self.cut_at = -math.inf
        self.latest = -math.inf
        self.place = 0
        self.version = 0

    def seen(self, words: list[tuple[str, float, int]]) -> list[tuple[str, float, int]]:
        return [word for word in words if word[1] >= self.cut_at]

    def in_progress(self) -> list[tuple[str, float, int]]:
        return [word for _, words in self.pending.values() for word in self.seen(words)]

    @staticmethod
    def in_order(words: list[tuple[str, float, int]]) -> list[tuple[str, float]]:
        """The words in the order they were first heard, each as (text, first heard)."""
        return [(text, heard) for text, heard, _ in sorted(words, key=lambda word: word[2])]

    def since_the_cut(self) -> list[tuple[str, float]]:
        return self.in_order(self.committed + self.in_progress())

    def held(self) -> list[tuple[str, float]]:
        return self.in_order(self.committed[-self.keep:] + self.in_progress())

    def add(self, event: TranscriptEvent) -> bool:
        self.latest = heard = max(self.latest, event.t)
        words = event.text.split()
        source, key = (event.page, event.source), (event.page, event.source, event.utterance)
        mine = self.pending.get(source)
        in_progress = mine is not None and mine[0] == key
        still_held = self.committed[-self.keep:]
        before = self.in_order(still_held + self.in_progress())
        added: list[tuple[str, float, int]] = []
        if not words:
            if in_progress:
                if event.final:
                    del self.pending[source]
                    self.finalised.add(key)
                else:
                    self.pending[source] = (key, [])
        elif event.final or key not in self.finalised:
            if mine is not None and not in_progress:
                added += self.seen(mine[1])
                self.finalised.add(mine[0])
                del self.pending[source]
            # The words the last final of this source left out are offered to the next utterance, once.
            # It is compared with them when it follows that final soon enough.
            moved = self.moved.pop(source, None)
            earlier: list[tuple[str, float, int]] = []
            if mine is not None and in_progress:
                earlier = mine[1]
            elif moved is not None and heard - moved[0] <= MOVED_WORDS_S:
                earlier = moved[1]
            same = 0
            while same < min(len(words), len(earlier)) and plain_form(words[same]) == plain_form(earlier[same][0]):
                same += 1
            forgotten = len([word for word in earlier if word[1] < self.cut_at])
            stays = same
            if same < forgotten:
                stays = self.forgotten_end([text for text, _, _ in earlier], words, same, forgotten)
            revised: list[tuple[str, float, int]] = []
            for index, word in enumerate(words):
                if index < same:
                    revised.append((word, earlier[index][1], earlier[index][2]))
                elif index < stays:
                    # A word in the part of the utterance that a cut has forgotten: it stays forgotten.
                    was = earlier[min(index, forgotten - 1)]
                    revised.append((word, was[1], was[2]))
                else:
                    revised.append((word, heard, self.place))
                    self.place += 1
            if event.final:
                added += self.seen(revised)
                self.finalised.add(key)
                self.pending.pop(source, None)
                if len(words) < len(earlier):
                    self.moved[source] = (heard, earlier[len(words):])
            else:
                self.pending[source] = (key, revised)
        self.committed = sorted(self.committed + added, key=lambda word: word[2])
        changed = self.in_order(still_held + added + self.in_progress()) != before
        self.version += changed
        return changed

    @staticmethod
    def forgotten_end(earlier: list[str], words: list[str], same: int, forgotten: int) -> int:
        """How many leading words of the new version `words` belong to the forgotten part.

        As many as before, unless the words that came after the forgotten part are found again up
        to `BOUNDARY_REACH` words from there, or, when none of those is found, the last words of
        the forgotten part are, beyond the unchanged leading words. Of all places allowed, the one
        where most of the words follow each other wins, then the one nearest to the old end, then
        the later one.
        """
        usual = min(forgotten, len(words))
        old = [plain_form(word) for word in earlier]
        new = [plain_form(word) for word in words]

        def begin_at(end: int) -> int:
            count = 0
            for theirs, mine in zip(old[forgotten:], new[end:]):
                if theirs != mine:
                    break
                count += 1
            return count

        def end_at(end: int) -> int:
            count = 0
            for theirs, mine in zip(reversed(old[:forgotten]), reversed(new[same:end])):
                if theirs != mine:
                    break
                count += 1
            return count

        places = [end for end in range(len(words) + 1) if end >= same and abs(end - usual) <= BOUNDARY_REACH]
        for found in (begin_at, end_at):
            longest = max(found(end) for end in places)
            if longest:
                nearest = min(abs(end - usual) for end in places if found(end) == longest)
                return max(end for end in places if found(end) == longest and abs(end - usual) == nearest)
        return usual

    def cut(self, at: float) -> bool:
        if at <= self.cut_at:
            return False
        changed = any(heard < at for _, heard in self.held())
        self.committed = [word for word in self.committed if word[1] >= at]
        self.cut_at = at
        self.version += changed
        return changed

    def just_said(self, now: float) -> str:
        recent = [text for text, heard in self.since_the_cut() if heard >= now - self.config.just_said_s]
        return " ".join(recent[-self.config.just_said_max_words:])

    def on_this_slide(self) -> str:
        return " ".join(text for text, _ in self.since_the_cut()[-self.config.on_this_slide_max_words:])

    def enough(self, now: float) -> bool:
        return len(self.just_said(now).split()) >= self.config.just_said_min_words

    def pending_text(self) -> str:
        return " ".join(text for text, _ in self.in_order(self.in_progress()))


@check
@given(config=configs, script=scripts)
def test_the_window_agrees_with_a_plain_second_version_of_itself(
    config: WindowSettings, script: list[Say | Cut]
) -> None:
    window, reference = Window(config), Reference(config)
    for _, latest, (returned, expected) in play(script, window, reference):
        assert returned is expected
        assert window.version == reference.version
        assert window.on_this_slide() == reference.on_this_slide()
        for now in moments_around(latest, config.just_said_s):
            assert window.just_said(now) == reference.just_said(now)
            assert window.enough(now) is reference.enough(now)
        snapshot = window.snapshot(latest)
        assert snapshot["words"] == len(reference.held())
        assert snapshot["pending"] == reference.pending_text()
        assert snapshot["version"] == reference.version


@check
@given(config=configs, script=scripts)
def test_both_texts_respect_their_word_caps_and_use_single_spaces(
    config: WindowSettings, script: list[Say | Cut]
) -> None:
    window = Window(config)
    for _, latest, _ in play(script, window):
        slide = window.on_this_slide()
        assert len(slide.split()) <= config.on_this_slide_max_words
        assert slide == " ".join(slide.split())
        for now in moments_around(latest, config.just_said_s):
            said = window.just_said(now)
            assert len(said.split()) <= config.just_said_max_words
            assert said == " ".join(said.split())
            assert window.enough(now) is (len(said.split()) >= config.just_said_min_words)


@check
@given(config=configs, script=scripts)
def test_the_version_never_goes_down_and_an_unchanged_version_means_unchanged_texts(
    config: WindowSettings, script: list[Say | Cut]
) -> None:
    window = Window(config)
    moments = [float(moment) for moment in range(-5, 60, 3)]

    def texts_returned() -> tuple[str, ...]:
        return (window.on_this_slide(), *(window.just_said(now) for now in moments))

    version, returned = window.version, texts_returned()
    assert version == 0
    for _, _, (changed,) in play(script, window):
        assert window.version == version + (1 if changed else 0)
        if not changed:
            assert texts_returned() == returned
        version, returned = window.version, texts_returned()


SLOW_SAYS = says(steps=(0.0, 0.0, 1.0, 1.0, 2.0, -1.0))
SLOW_SCRIPTS = st.lists(st.one_of(SLOW_SAYS, SLOW_SAYS, SLOW_SAYS, cuts((-6.0, -3.0, -1.0, 0.0, 1.0))), max_size=25)
"""Made-up talks that stay within the first fifty seconds, so that every second can be looked at."""


@check
@given(script=SLOW_SCRIPTS)
def test_the_version_changes_exactly_when_what_is_returned_could_change(script: list[Say | Cut]) -> None:
    window = Window(ROOMY)
    # Every time in these talks is a whole second. Asking just_said about every half second in between
    # shows the time each word was first heard, so the texts below tell everything about the words held.
    moments = [second + 0.5 + ROOMY.just_said_s for second in range(-1, 51)]

    def everything_returned() -> tuple[str, ...]:
        return (window.on_this_slide(), *(window.just_said(now) for now in moments))

    returned = everything_returned()
    for _, latest, (changed,) in play(script, window):
        assert latest <= 50.0
        now_returned = everything_returned()
        assert changed is (now_returned != returned)
        returned = now_returned


@check
@given(script=scripts)
def test_just_said_is_always_the_end_of_the_full_text_since_the_cut(script: list[Say | Cut]) -> None:
    window = Window(ROOMY)
    for _, latest, _ in play(script, window):
        everything = window.on_this_slide().split()
        for now in moments_around(latest, ROOMY.just_said_s):
            recent = window.just_said(now).split()
            assert recent == everything[len(everything) - len(recent):]


@check
@given(config=configs, script=scripts)
def test_replaying_the_same_sequence_gives_the_same_result(config: WindowSettings, script: list[Say | Cut]) -> None:
    first, second = Window(config), Window(config)
    record = []
    for _, latest, (returned,) in play(script, first):
        record.append((returned, first.snapshot(latest), first.snapshot(latest + 2.0)))
    replay = []
    for _, latest, (returned,) in play(script, second):
        replay.append((returned, second.snapshot(latest), second.snapshot(latest + 2.0)))
    assert replay == record


@check
@given(
    earlier=st.lists(st.sampled_from(WORDS), max_size=5),
    guesses=st.lists(st.tuples(texts(), st.sampled_from((0.0, 0.5, 1.0))), max_size=8),
    last=st.lists(st.sampled_from(WORDS), min_size=1, max_size=8),
)
def test_a_run_of_interims_followed_by_the_final_yields_each_word_once(
    earlier: list[str], guesses: list[tuple[str, float]], last: list[str]
) -> None:
    window = Window(ROOMY)
    if earlier:
        window.add(final(" ".join(earlier), 0.0, utterance=1))
    clock = 1.0
    for guess, step in guesses:
        clock += step
        window.add(interim(guess, clock, utterance=2))
    window.add(final(" ".join(last), clock + 1.0, utterance=2))
    # Whatever the engine guessed on the way, the text holds the words of the final and nothing else.
    assert window.on_this_slide().split() == earlier + last
    snapshot = window.snapshot(clock + 1.0)
    assert snapshot["words"] == len(earlier) + len(last)
    assert snapshot["pending"] == ""


@st.composite
def growing_talks(draw: st.DrawFn) -> list[tuple[str, Any]]:
    """A talk in which every word is different and an utterance only ever grows.

    For such a talk the time a word was first heard is simply the time of the first event
    that contains it, so the test below can work out what must be returned without knowing
    how the window compares two versions of an utterance.
    """
    steps: list[tuple[str, Any]] = []
    for number in range(draw(st.integers(1, 6))):
        words = [f"u{number}w{index}" for index in range(draw(st.integers(1, 6)))]
        sizes = sorted(draw(st.lists(st.integers(1, len(words)), min_size=1, max_size=4)))
        ends_with_a_final = draw(st.booleans())
        for position, size in enumerate(sizes):
            if draw(st.integers(0, 3)) == 0:
                steps.append(("cut", draw(st.sampled_from((-5.0, -2.0, -1.0, 0.0, 0.0, 2.0)))))
            is_final = ends_with_a_final and position == len(sizes) - 1
            wait = draw(st.sampled_from((0.0, 1.0, 1.0, 3.0)))
            steps.append(("say", (" ".join(words[:size]), is_final, number, wait)))
    return steps


@st.composite
def two_growing_talks(draw: st.DrawFn) -> list[tuple[str, Any, str]]:
    """Two growing talks from two sources, mixed. Each source keeps the order of its own steps."""
    mine = [(kind, detail, "chrome") for kind, detail in draw(growing_talks())]
    theirs = [
        (kind, (detail[0].replace("u", "v"), *detail[1:]) if kind == "say" else detail, "replay")
        for kind, detail in draw(growing_talks())
    ]
    mixed: list[tuple[str, Any, str]] = []
    while mine or theirs:
        take_mine = bool(mine) and (not theirs or draw(st.booleans()))
        mixed.append(mine.pop(0) if take_mine else theirs.pop(0))
    return mixed


@check
@given(talk=two_growing_talks())
def test_two_sources_at_once_give_every_word_once_in_the_order_it_was_first_heard(
    talk: list[tuple[str, Any, str]],
) -> None:
    window = Window(ROOMY)
    first_seen: dict[str, float] = {}
    clock = 0.0
    latest_cut = -math.inf
    for kind, detail, source in talk:
        if kind == "cut":
            latest_cut = max(latest_cut, clock + detail)
            window.cut(clock + detail)
        else:
            text, is_final, number, step = detail
            clock += step
            for word in text.split():
                first_seen.setdefault(word, clock)
            window.add(TranscriptEvent(text, is_final, clock, number, source))
        # `first_seen` lists the words in the order they first arrived, which is the order to return them in.
        on_slide = window.on_this_slide().split()
        assert on_slide == [word for word, seen in first_seen.items() if seen >= latest_cut]
        for now in (clock, clock + 2.0, clock + ROOMY.just_said_s, clock + ROOMY.just_said_s + 1.0):
            since = max(latest_cut, now - ROOMY.just_said_s)
            assert window.just_said(now).split() == [word for word, seen in first_seen.items() if seen >= since]


@check
@given(talk=growing_talks())
def test_no_word_first_heard_before_the_latest_cut_is_returned(talk: list[tuple[str, Any]]) -> None:
    window = Window(ROOMY)
    first_seen: dict[str, float] = {}
    clock = 0.0
    latest_cut = -math.inf
    for kind, detail in talk:
        if kind == "cut":
            latest_cut = max(latest_cut, clock + detail)
            window.cut(clock + detail)
        else:
            text, is_final, number, step = detail
            clock += step
            for word in text.split():
                first_seen.setdefault(word, clock)
            window.add(TranscriptEvent(text, is_final, clock, number))
        on_slide = window.on_this_slide().split()
        assert on_slide == [word for word, seen in first_seen.items() if seen >= latest_cut]
        assert all(first_seen[word] >= latest_cut for word in on_slide)
        for now in (clock, clock + 2.0, clock + ROOMY.just_said_s, clock + ROOMY.just_said_s + 1.0):
            since = max(latest_cut, now - ROOMY.just_said_s)
            assert window.just_said(now).split() == [word for word, seen in first_seen.items() if seen >= since]


OLD_WORDS = ("price", "is", "quoted", "per", "million", "input", "tokens", "prices", "the", "um")
"""Words for the part of an utterance that a cut forgets."""
LATER_WORDS = ("and", "now", "three", "answer", "types", "yes", "no", "choice", "score", "next")
"""Words for what is said after the cut. None of them is an old word."""


@check
@given(data=st.data())
def test_revising_the_forgotten_part_of_an_utterance_never_changes_what_was_said_after_it(data: st.DataObject) -> None:
    """The engine may change the forgotten words and, by a little, their number. They stay forgotten,
    and the words said after the cut are returned exactly as before."""
    before = data.draw(st.lists(st.sampled_from(OLD_WORDS), min_size=1, max_size=12), label="said before the cut")
    after = data.draw(st.lists(st.sampled_from(LATER_WORDS), min_size=1, max_size=8, unique=True), label="said after it")
    length = st.integers(max(0, len(before) - BOUNDARY_REACH), len(before) + BOUNDARY_REACH)
    revised = data.draw(length.flatmap(lambda n: st.lists(st.sampled_from(OLD_WORDS), min_size=n, max_size=n)), label="revised")
    more = data.draw(st.lists(st.sampled_from(OLD_WORDS + LATER_WORDS), max_size=4), label="said last")
    if len(revised) > len(before) and revised[: len(before)] == before:
        # The forgotten part was left alone and words were put in behind it. Those are words heard anew.
        return

    window = Window(ROOMY)
    window.add(TranscriptEvent(" ".join(before), False, 1.0, 1))
    window.add(TranscriptEvent(" ".join(before + after), False, 5.0, 1))
    assert window.cut(3.0) is True
    assert window.on_this_slide() == " ".join(after)

    window.add(TranscriptEvent(" ".join(revised + after), False, 6.0, 1))
    assert window.on_this_slide() == " ".join(after)
    assert window.just_said(6.0) == " ".join(after)

    window.add(TranscriptEvent(" ".join(revised + after + more), True, 7.0, 1))
    assert window.on_this_slide() == " ".join(after + more)
    assert window.snapshot(7.0)["words"] == len(after) + len(more)


@check
@given(data=st.data())
def test_an_utterance_the_adapter_splits_in_two_keeps_every_word_at_the_time_it_was_first_heard(
    data: st.DataObject,
) -> None:
    """Wherever the adapter splits an utterance, no forgotten word comes back and no later word changes its time."""
    before = data.draw(st.lists(st.sampled_from(OLD_WORDS), min_size=1, max_size=8), label="said before the cut")
    later = data.draw(st.permutations(LATER_WORDS), label="later words")
    count = data.draw(st.integers(0, 4), label="how many of them were said after the cut")
    after, more = later[:count], later[count : count + data.draw(st.integers(1, 4), label="how many follow")]
    whole = before + after
    split = data.draw(st.integers(1, len(whole) - 1), label="words in the final") if len(whole) > 1 else 0
    if not split:
        return
    source = data.draw(st.sampled_from(("chrome", "whisper")), label="source")

    def event(text: list[str], is_final: bool, t: float, utterance: int) -> TranscriptEvent:
        return TranscriptEvent(" ".join(text), is_final, t, utterance, source, 1)

    window = Window(ROOMY)
    window.add(event(before, False, 1.0, 7))
    window.add(event(whole, False, 5.0, 7))
    assert window.cut(3.0) is True
    assert window.on_this_slide() == " ".join(after)

    window.add(event(whole[:split], True, 6.0, 7))
    window.add(event(whole[split:] + more, False, 6.0, 8))
    assert window.on_this_slide() == " ".join(after + more)
    window.add(event(whole[split:] + more, True, 7.0, 8))
    assert window.on_this_slide() == " ".join(after + more)
    assert window.snapshot(7.0)["words"] == len(after) + len(more)
    # ROOMY keeps words for four seconds: at 9.0 the words first heard at 5.0 are still there, at 10.0 no longer.
    assert window.just_said(9.0) == " ".join(after + more)
    assert window.just_said(10.0) == " ".join(more)


@check
@given(config=configs, script=talks(120))
def test_the_number_of_words_held_stays_bounded(config: WindowSettings, script: list[Say | Cut]) -> None:
    window = Window(config)
    keep = max(config.just_said_max_words, config.on_this_slide_max_words)
    for step, latest, _ in play(script, window):
        in_progress = len(window.snapshot(latest)["pending"].split())
        assert window.snapshot(latest)["words"] <= keep + in_progress
        # White box: the hidden lists are bounded too, not only what the snapshot shows.
        assert len(window._committed) <= keep
        assert len(window._in_progress) <= 4, "the made-up talks have two sources on two connections"
        for _, words in window._in_progress.values():
            assert len(words) <= 6, "an utterance in progress never holds more words than its last text"
        assert len(window._finalised) <= REMEMBERED_FINALS
        assert len(window._moved) <= 4, "moved words are kept for one utterance of each source at most"
        for _, words in window._moved.values():
            assert 1 <= len(words) <= 6, "moved words are never more than the words of the version they came from"


FIX_WORDS = ("jeff", "Jeff", "JEFF", "jeffrey", "type", "Type", "safe", "SAFE", "safety", "prototype", "s", "one", "x")
FIX_EDGES = ("", "", "", ",", ".", "'s", "!", "(", ")", "-", "_", "2", "\u00e9")
SIMPLE_FIXES = {"jeff": "Jev", "type safe": "TypeSafe", "s one": "System One"}


@st.composite
def texts_with_misheard_words(draw: st.DrawFn) -> str:
    """Words that a fix may or may not apply to, with punctuation, digits and letters stuck to them."""
    parts = []
    for _ in range(draw(st.integers(0, 8))):
        before, word, after = (draw(st.sampled_from(choice)) for choice in (FIX_EDGES, FIX_WORDS, FIX_EDGES))
        parts.append(before + word + after)
    return draw(st.sampled_from((" ", " ", "  ", "\n"))).join(parts)


def fixed_by_the_book(text: str) -> str:
    """What the three simple fixes make of a text, written with the usual tools: one substitution per phrase."""
    text = " ".join(text.split())
    for phrase in sorted(SIMPLE_FIXES, key=len, reverse=True):
        text = re.sub(rf"(?<!\w){re.escape(phrase)}(?!\w)", SIMPLE_FIXES[phrase].replace("\\", r"\\"), text, flags=re.I)
    return " ".join(text.split())


@check
@given(text=texts_with_misheard_words())
def test_fixes_replace_exactly_the_whole_word_matches(text: str) -> None:
    window = Window(ROOMY, SIMPLE_FIXES)
    window.add(final(text, 1.0))
    assert window.on_this_slide() == fixed_by_the_book(text)


any_text = st.text(st.characters(exclude_categories=[]), max_size=40)
"""Any characters at all, lone surrogates included."""

odd_times = st.one_of(
    st.floats(allow_nan=True, allow_infinity=True),
    st.integers(-10, 10**6),
    st.none(),
    st.text(max_size=3),
)
odd_numbers = st.one_of(st.integers(), st.none(), st.floats(allow_nan=True), st.text(max_size=3))
odd_events = st.builds(
    TranscriptEvent,
    text=st.one_of(any_text, any_text, st.none(), st.binary(max_size=5)),
    final=st.one_of(st.booleans(), st.none()),
    t=odd_times,
    utterance=odd_numbers,
    source=st.one_of(st.sampled_from(("chrome", "whisper", "typed", "replay")), st.none(), any_text),
)
odd_steps = st.lists(st.one_of(odd_events, odd_events, odd_events, st.tuples(st.just("cut"), odd_times)), max_size=30)
odd_fixes = st.dictionaries(any_text, st.one_of(any_text, st.none()), max_size=4)


@check
@given(config=configs, fixes=odd_fixes, steps=odd_steps, now=odd_times)
def test_nothing_that_can_be_sent_makes_the_window_raise_or_break_its_promises(
    config: WindowSettings, fixes: dict[str, Any], steps: list[Any], now: Any
) -> None:
    window = Window(config, fixes)
    version = 0
    for step in steps:
        changed = window.cut(step[1]) if isinstance(step, tuple) else window.add(step)
        assert isinstance(changed, bool)
        assert window.version == version + (1 if changed else 0)
        version = window.version
        slide, said = window.on_this_slide(), window.just_said(now)
        assert isinstance(slide, str) and isinstance(said, str)
        assert len(slide.split()) <= config.on_this_slide_max_words
        assert len(said.split()) <= config.just_said_max_words
        assert slide == " ".join(slide.split()) and said == " ".join(said.split())
        assert window.enough(now) is (len(said.split()) >= config.just_said_min_words)
        snapshot = window.snapshot(now)
        assert set(snapshot) == {"just_said", "on_this_slide", "words", "pending", "version"}
        assert snapshot["just_said"] == said and snapshot["on_this_slide"] == slide
        assert snapshot["version"] == version
        assert isinstance(snapshot["words"], int) and snapshot["words"] >= len(snapshot["pending"].split())
