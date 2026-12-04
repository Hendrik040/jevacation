"""Checks on deck/talk.json, the hand-written content that every question to Jev is built from.

The file is read with plain `json` here, without the deck loader, so that these checks stand
on their own. They guard the things that would hurt in front of an audience: a slide without
a topic, two slides whose topics Jev cannot tell apart, a talking point that is not one plain
sentence, and a fix for a misheard word that would also rewrite a word the presenter means.
"""

from __future__ import annotations

import itertools
import json
import re
from pathlib import Path
from typing import Any

import pytest

DECK = Path(__file__).resolve().parents[2] / "deck"
TALK_FILE = DECK / "talk.json"
SLIDES_FILE = DECK / "slides.json"

TOP_KEYS = {"vocabulary", "fixes", "slides"}
SLIDE_KEYS = {"topic", "listen", "points"}
POINT_KEYS = {"id", "text", "must"}

# The cover, and the reference slides after the thank-you slide: shown by a key press only.
SILENT_SLIDES = {"cover", "ref-framing", "ref-questions", "siege-setup"}
"""The slides Jev is never asked about. The deck starts on the cover and must never jump back to it."""
SHORT_SLIDES = {"cover", "wrap"}
"""The slides that may have no talking point at all. Every other slide is a content slide."""

TOPIC_WORDS = (8, 20)
MOST_SHARED = 0.5
"""Two topics may share at most this part of the content words of the shorter one."""
MOST_SHARED_NEARBY = 1 / 3
"""Slides next to each other in the script are the hard cases, so they get a stricter limit."""
NEARBY = 2
LEAST_GROUNDED = 0.6
"""At least this part of a topic's content words must come from the slide's own text or notes."""
POINT_LENGTH = 200
MOST_POINTS = 4
MOST_MUST = 3
VOCABULARY_SIZE = (15, 40)

DOUBLE_QUOTES = '"“”„«»'
STOP_WORDS = frozenset(
    """
    a an and are as at be been being but by can for from has have how in into is it its of on one or so such
    than that the their them then there these this to was what when where which while who why with would you
    your not no
    """.split()
)
"""Words that carry no topic. The list is short on purpose: a word left out of it only makes the checks stricter."""


# ----------------------------------------------------------------------------- helpers


def _reject_repeated_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a JSON object, and fail when a key is written twice: plain `json` would silently keep the last one."""
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise ValueError(f'The key "{key}" is written twice in the same object.')
        found[key] = value
    return found


def read_json(file: Path) -> Any:
    """Read a JSON file as UTF-8, refusing an object that has the same key twice."""
    return json.loads(file.read_text(encoding="utf-8"), object_pairs_hook=_reject_repeated_keys)


def content_words(text: str) -> frozenset[str]:
    """The words of a text that say what it is about: lower case, no stop words, plural and possessive endings cut."""
    found: set[str] = set()
    for word in re.findall(r"[a-z0-9]+(?:[.'][a-z0-9]+)*", text.lower().replace("’", "'")):
        if word.endswith("'s"):
            word = word[:-2]
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        if word and word not in STOP_WORDS:
            found.add(word)
    return frozenset(found)


def shared_part(first: str, second: str) -> float:
    """How much two texts overlap: the content words they share, as a part of the shorter text's content words."""
    a, b = content_words(first), content_words(second)
    if not a or not b:
        return 1.0 if a == b else 0.0
    return len(a & b) / min(len(a), len(b))


def is_one_sentence(text: str) -> bool:
    """True for one plain sentence: it starts with a capital or a digit and its only full stop is the last character."""
    if text != text.strip() or "\n" in text or "  " in text or not text:
        return False
    if not (text[0].isupper() or text[0].isdigit()) or not text.endswith("."):
        return False
    # A full stop inside a number or a name such as 0.7 or krackedtools.dev is followed by a letter or a
    # digit. One that ends a sentence is followed by white space or by nothing.
    return len(re.findall(r"[.!?](?=\s|$)", text)) == 1 and "?" not in text and "!" not in text


def heard_in(phrase: str, text: str) -> bool:
    """True when `phrase` stands in `text` as whole words, in any case. This is how the director applies a fix."""
    return re.search(rf"(?<![\w]){re.escape(phrase)}(?![\w])", text, re.IGNORECASE) is not None


# ----------------------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def talk() -> dict[str, Any]:
    """deck/talk.json as plain data."""
    return read_json(TALK_FILE)


@pytest.fixture(scope="module")
def outline() -> list[dict[str, Any]]:
    """The slides of deck/slides.json, in script order."""
    return read_json(SLIDES_FILE)["slides"]


@pytest.fixture(scope="module")
def entries(talk: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Slide id to its entry in talk.json."""
    return talk["slides"]


@pytest.fixture(scope="module")
def points(entries: dict[str, dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Every talking point of the talk, with the id of the slide it belongs to."""
    return [(slide_id, point) for slide_id, entry in entries.items() for point in entry.get("points", [])]


@pytest.fixture(scope="module")
def spoken(entries: dict[str, dict[str, Any]], points: list[tuple[str, dict[str, Any]]]) -> list[tuple[str, str]]:
    """Every topic and every point text, each with a short name that says where it stands."""
    texts = [(f'the topic of "{slide_id}"', entry["topic"]) for slide_id, entry in entries.items()]
    texts += [(f'the point "{point["id"]}"', point["text"]) for _, point in points]
    return texts


# ----------------------------------------------------------------------------- the helpers themselves


def test_read_json_refuses_a_key_written_twice(tmp_path: Path) -> None:
    file = tmp_path / "twice.json"
    file.write_text('{"slides": {"why": {"topic": "a"}, "why": {"topic": "b"}}}', encoding="utf-8")
    with pytest.raises(ValueError, match="written twice"):
        read_json(file)


def test_content_words_drop_stop_words_and_endings() -> None:
    assert content_words("The slides of Jev's deck, and the deck's slide") == {"slide", "jev", "deck"}
    mixed = content_words("yes/no, fan-out, 0.7 and krackedtools.dev")
    assert mixed == {"yes", "fan", "out", "0.7", "krackedtools.dev"}
    assert content_words("the and of") == frozenset()
    assert content_words("") == frozenset()
    # A word that ends in a double s keeps it, and a short word keeps its s.
    assert content_words("less gas") == {"less", "gas"}


def test_shared_part_measures_against_the_shorter_text() -> None:
    assert shared_part("the price of a call", "the price of a call") == 1.0
    assert shared_part("the price of a call", "where the model fails") == 0.0
    assert shared_part("price call speed limit", "price call") == 1.0
    assert shared_part("price call speed limit", "price call maths counting") == 0.5
    assert shared_part("", "") == 1.0
    assert shared_part("", "price") == 0.0


@pytest.mark.parametrize(
    "text",
    [
        "Jev never acts.",
        "Above 0.7 act and below 0.3 do not, and in between the answer is unsettled.",
        "The site krackedtools.dev reorders its homepage this way.",
        "100 milliseconds is the usual time.",
    ],
)
def test_is_one_sentence_accepts_a_plain_sentence(text: str) -> None:
    assert is_one_sentence(text)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Jev never acts",
        "Jev never acts. Code does.",
        "Does Jev act?",
        "Jev never acts!",
        "jev never acts.",
        " Jev never acts.",
        "Jev never acts. ",
        "Jev never\nacts.",
        "Jev  never acts.",
        "Stop. it is done.",
    ],
)
def test_is_one_sentence_refuses_anything_else(text: str) -> None:
    assert not is_one_sentence(text)


def test_heard_in_matches_whole_words_only() -> None:
    assert heard_in("jeff", "So Jeff picks the slide")
    assert heard_in("jeff", "it is jeff's answer")
    assert heard_in("type safe", "the Type Safe docs")
    assert not heard_in("jef", "So Jeff picks the slide")
    assert not heard_in("fan out", "speculative fan-out")
    assert not heard_in("nool", "a snool")


# ----------------------------------------------------------------------------- the shape of the file


def test_the_file_has_exactly_the_three_top_level_keys(talk: dict[str, Any]) -> None:
    assert isinstance(talk, dict)
    assert set(talk) == TOP_KEYS


def test_every_slide_of_the_outline_has_an_entry_and_there_are_no_others(
    outline: list[dict[str, Any]], entries: dict[str, dict[str, Any]]
) -> None:
    wanted = [slide["id"] for slide in outline]
    assert len(wanted) == 81, "The real deck has 81 slides. If that changed, talk.json has to change with it."
    assert len(set(wanted)) == len(wanted)
    assert sorted(set(wanted) - set(entries)) == [], "These slides have no entry in talk.json."
    assert sorted(set(entries) - set(wanted)) == [], "talk.json has entries for slides that do not exist."


def test_entries_follow_the_order_of_the_script(outline: list[dict[str, Any]], entries: dict[str, Any]) -> None:
    # The order has no effect on the director. It keeps the file readable next to the deck.
    assert list(entries) == [slide["id"] for slide in outline]


def test_slide_entries_have_no_unknown_keys_and_the_right_types(entries: dict[str, dict[str, Any]]) -> None:
    for slide_id, entry in entries.items():
        assert isinstance(entry, dict), slide_id
        assert set(entry) <= SLIDE_KEYS, f'Slide "{slide_id}" has unknown keys: {sorted(set(entry) - SLIDE_KEYS)}'
        assert isinstance(entry.get("topic"), str), f'Slide "{slide_id}" needs a topic.'
        assert isinstance(entry.get("listen", True), bool), slide_id
        assert isinstance(entry.get("points", []), list), slide_id


def test_points_have_no_unknown_keys_and_the_right_types(points: list[tuple[str, dict[str, Any]]]) -> None:
    assert points, "The talk has no talking points at all."
    for slide_id, point in points:
        assert isinstance(point, dict), slide_id
        assert set(point) <= POINT_KEYS, f"A point of {slide_id} has unknown keys: {sorted(set(point) - POINT_KEYS)}"
        assert isinstance(point.get("id"), str), slide_id
        assert isinstance(point.get("text"), str), point.get("id")
        assert isinstance(point.get("must", True), bool), point.get("id")


# ----------------------------------------------------------------------------- topics


def test_topics_are_noun_phrases_of_8_to_20_words(entries: dict[str, dict[str, Any]]) -> None:
    low, high = TOPIC_WORDS
    for slide_id, entry in entries.items():
        topic = entry["topic"]
        count = len(topic.split())
        assert low <= count <= high, f'The topic of "{slide_id}" has {count} words: {topic}'
        assert topic == " ".join(topic.split()), f'The topic of "{slide_id}" has stray white space.'
        # The topic is put inside a question, after "this topic:". A sentence would read badly there.
        assert topic[-1] not in ".?!:;,", f'The topic of "{slide_id}" must not end with punctuation.'
        assert topic[0].islower() or not topic[0].isalpha() or topic.split()[0] in _NAMES, (
            f'The topic of "{slide_id}" should start in lower case, as a phrase and not a sentence.'
        )


_NAMES = {"Jev", "TypeSafe", "Noul", "Choice", "Score", "CodeRabbit", "Henni", "LLM", "UI"}


def test_topics_are_unique(entries: dict[str, dict[str, Any]]) -> None:
    seen: dict[str, str] = {}
    for slide_id, entry in entries.items():
        same = entry["topic"].casefold()
        assert same not in seen, f'"{slide_id}" and "{seen.get(same)}" have the same topic.'
        seen[same] = slide_id


def test_every_topic_has_enough_content_words(entries: dict[str, dict[str, Any]]) -> None:
    for slide_id, entry in entries.items():
        words = content_words(entry["topic"])
        assert len(words) >= 5, f'The topic of "{slide_id}" says too little to tell it apart: {sorted(words)}'


def test_no_two_topics_share_more_than_half_of_their_content_words(entries: dict[str, dict[str, Any]]) -> None:
    too_close = [
        (first, second, round(shared_part(entries[first]["topic"], entries[second]["topic"]), 2))
        for first, second in itertools.combinations(entries, 2)
        if shared_part(entries[first]["topic"], entries[second]["topic"]) > MOST_SHARED
    ]
    assert too_close == [], "Jev could not tell these topics apart."


def test_topics_of_neighbouring_slides_are_clearly_different(
    outline: list[dict[str, Any]], entries: dict[str, dict[str, Any]]
) -> None:
    order = [slide["id"] for slide in outline]
    too_close = []
    for position, first in enumerate(order):
        for second in order[position + 1 : position + 1 + NEARBY]:
            part = shared_part(entries[first]["topic"], entries[second]["topic"])
            if part > MOST_SHARED_NEARBY:
                too_close.append((first, second, round(part, 2)))
    assert too_close == [], "Slides next to each other in the script need topics with few words in common."


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("cover", "wrap"),
        ("hook", "fanout-live"),
        ("speculative", "fanout-live"),
        ("fanout-live", "patterns"),
        ("not-for", "avoid"),
        ("split", "avoid"),
        ("question", "wrap"),
        ("bottleneck", "wrap"),
        ("chain", "demo"),
        ("ex-factory", "chain"),
        ("ex-guardrails", "ex-security"),
        ("ex-breakdown", "bottleneck"),
        ("why", "measure"),
    ],
)
def test_the_known_hard_pairs_are_clearly_different(
    entries: dict[str, dict[str, Any]], first: str, second: str
) -> None:
    # These pairs speak about the same idea on purpose, so their topics are the easiest to get too close.
    part = shared_part(entries[first]["topic"], entries[second]["topic"])
    assert part <= MOST_SHARED_NEARBY, f'"{first}" and "{second}" share {part:.2f} of their content words.'


def test_the_thought_examples_differ_in_more_than_the_word_example(entries: dict[str, dict[str, Any]]) -> None:
    examples = [slide_id for slide_id in entries if slide_id.startswith("ex-")]
    assert len(examples) == 7
    for first, second in itertools.combinations(examples, 2):
        shared = content_words(entries[first]["topic"]) & content_words(entries[second]["topic"])
        assert len(shared) <= 2, f'"{first}" and "{second}" share the words {sorted(shared)}.'


def test_topics_use_the_words_of_their_own_slide(
    outline: list[dict[str, Any]], entries: dict[str, dict[str, Any]]
) -> None:
    # Jev reads the topic literally against what was just said, and what is said follows the slide and
    # its notes. A topic in other words would be right in meaning and still score low.
    for slide in outline:
        source = content_words(" ".join((slide["title"], slide["text"], slide["notes"])))
        words = content_words(entries[slide["id"]]["topic"])
        grounded = len(words & source) / len(words)
        assert grounded >= LEAST_GROUNDED, (
            f'Only {grounded:.2f} of the topic of "{slide["id"]}" is in the slide or its notes. '
            f"Missing: {sorted(words - source)}"
        )


# ----------------------------------------------------------------------------- talking points


def test_point_ids_are_unique_well_formed_and_start_with_their_slide_id(
    points: list[tuple[str, dict[str, Any]]],
) -> None:
    seen: set[str] = set()
    for slide_id, point in points:
        ident = point["id"]
        assert ident not in seen, f'The point id "{ident}" is used twice.'
        seen.add(ident)
        assert re.fullmatch(rf"{re.escape(slide_id)}\.[a-z0-9][a-z0-9_-]*", ident), (
            f'The point id "{ident}" must be "{slide_id}." followed by a short lower-case name.'
        )


def test_every_point_is_one_plain_sentence_under_200_characters(points: list[tuple[str, dict[str, Any]]]) -> None:
    for _, point in points:
        text = point["text"]
        assert is_one_sentence(text), f'The point "{point["id"]}" is not one plain sentence: {text}'
        assert len(text) < POINT_LENGTH, f'The point "{point["id"]}" has {len(text)} characters.'
        assert len(text.split()) >= 4, f'The point "{point["id"]}" is too short to stand on its own: {text}'


def test_point_texts_are_unique(points: list[tuple[str, dict[str, Any]]]) -> None:
    seen: dict[str, str] = {}
    for _, point in points:
        same = point["text"].casefold()
        assert same not in seen, f'"{point["id"]}" and "{seen.get(same)}" have the same text.'
        seen[same] = point["id"]


def test_no_topic_or_point_has_square_brackets_or_double_quotes(spoken: list[tuple[str, str]]) -> None:
    # Square brackets mark notes to the presenter about things still to fill in. Double quotes would end
    # the quoted topic or point early inside the question that Jev reads.
    assert len(spoken) > 29
    for where, text in spoken:
        assert "[" not in text and "]" not in text, f"{where} has a square bracket: {text}"
        assert not any(mark in text for mark in DOUBLE_QUOTES), f"{where} has a double quote: {text}"
        assert "—" not in text and "–" not in text, f"{where} has a long dash: {text}"
        assert "`" not in text, f"{where} has a backtick, which Jev would read as the name of a state field: {text}"


def test_no_point_repeats_an_instruction_to_the_presenter(
    outline: list[dict[str, Any]], entries: dict[str, dict[str, Any]]
) -> None:
    # What stands in square brackets in the notes is still to be filled in. A point made of it could never be covered.
    checked = 0
    for slide in outline:
        bracketed = " ".join(re.findall(r"\[([^\]]*)\]", slide["notes"] + " " + slide["text"]))
        plain = re.sub(r"\[[^\]]*\]", " ", " ".join((slide["title"], slide["text"], slide["notes"])))
        only_in_brackets = content_words(bracketed) - content_words(plain)
        for point in entries[slide["id"]].get("points", []):
            words = content_words(point["text"])
            checked += 1
            from_brackets = words & only_in_brackets
            assert len(from_brackets) <= len(words) / 4, (
                f'The point "{point["id"]}" takes the words {sorted(from_brackets)} from a note in square brackets.'
            )
    assert checked > 29


def test_points_use_the_words_of_their_own_slide(
    outline: list[dict[str, Any]], entries: dict[str, dict[str, Any]]
) -> None:
    # A point must not bring in content that is neither on the slide nor in its notes.
    for slide in outline:
        source = content_words(" ".join((slide["title"], slide["text"], slide["notes"])))
        for point in entries[slide["id"]].get("points", []):
            words = content_words(point["text"])
            grounded = len(words & source) / len(words)
            assert grounded >= 0.5, (
                f'Only {grounded:.2f} of the point "{point["id"]}" is in the slide or its notes. '
                f"Missing: {sorted(words - source)}"
            )


def test_content_slides_have_one_to_three_must_say_points(entries: dict[str, dict[str, Any]]) -> None:
    for slide_id, entry in entries.items():
        listed = entry.get("points", [])
        must = [point for point in listed if point.get("must", True)]
        assert len(must) <= MOST_MUST, f'Slide "{slide_id}" has {len(must)} must-say points. Three is the most.'
        assert len(listed) <= MOST_POINTS, f'Slide "{slide_id}" has {len(listed)} points. Four is the most.'
        if slide_id in SHORT_SLIDES:
            assert len(listed) <= 1, f'Slide "{slide_id}" is a single statement and takes one point at most.'
        else:
            # A slide counts as finished when its must-say points are covered. Without one it is finished at once.
            assert len(must) >= 1, f'Slide "{slide_id}" has no must-say point.'


def test_not_every_point_is_must_say(points: list[tuple[str, dict[str, Any]]]) -> None:
    must = sum(1 for _, point in points if point.get("must", True))
    assert 0 < must < len(points)
    assert must <= 0.75 * len(points), "Nearly every point is must-say, so no slide would ever count as finished early."


# ----------------------------------------------------------------------------- listen


def test_only_the_cover_does_not_listen(entries: dict[str, dict[str, Any]]) -> None:
    silent = {slide_id for slide_id, entry in entries.items() if entry.get("listen", True) is False}
    assert silent == SILENT_SLIDES
    # The key is left out wherever it would only repeat the default.
    assert {slide_id for slide_id, entry in entries.items() if "listen" in entry} == SILENT_SLIDES


def test_the_cover_is_the_first_slide(outline: list[dict[str, Any]]) -> None:
    # The cover may be silent only because the deck starts there.
    assert outline[0]["id"] == "cover"
    # the thank-you slide closes the talk, after wrap and Where To Start; only reference slides follow it
    talk = [slide["id"] for slide in outline if slide["section"] != "Reference slides"]
    assert talk[-1] == "connect"
    assert [slide["id"] for slide in outline][len(talk):] == ["siege-setup", "ref-questions", "ref-framing"]


# ----------------------------------------------------------------------------- vocabulary and fixes


def test_vocabulary_is_a_list_of_15_to_40_different_terms(talk: dict[str, Any]) -> None:
    vocabulary = talk["vocabulary"]
    low, high = VOCABULARY_SIZE
    assert isinstance(vocabulary, list)
    assert low <= len(vocabulary) <= high
    for term in vocabulary:
        assert isinstance(term, str) and term, term
        assert term == " ".join(term.split()), f'The term "{term}" has stray white space.'
        assert len(term) <= 40, f'The term "{term}" is a phrase, not a term.'
        assert not any(mark in term for mark in DOUBLE_QUOTES + "[]"), term
    folded = [term.casefold() for term in vocabulary]
    assert len(set(folded)) == len(folded), "A term is listed twice. Upper and lower case do not make it different."


@pytest.mark.parametrize(
    "term",
    [
        "Jev",
        "TypeSafe",
        "Noul",
        "Choice",
        "Score",
        "System One",
        "Intelliprompter",
        "CodeRabbit",
        "krackedtools",
        "Henni",
        "fan-out",
    ],
)
def test_vocabulary_has_the_names_of_the_talk_as_they_are_spelled(talk: dict[str, Any], term: str) -> None:
    assert term in talk["vocabulary"]


def test_vocabulary_terms_come_from_the_slides(talk: dict[str, Any], outline: list[dict[str, Any]]) -> None:
    everything = " ".join(" ".join((slide["title"], slide["text"], slide["notes"])) for slide in outline)
    # A term may stand on the slides in the plural, as guardrails does.
    missing = [
        term
        for term in talk["vocabulary"]
        if not heard_in(term, everything) and not heard_in(term + "s", everything)
    ]
    assert missing == [], "These terms are not on any slide or in any notes, so nobody will say them."


def test_fixes_are_well_formed(talk: dict[str, Any]) -> None:
    fixes = talk["fixes"]
    assert isinstance(fixes, dict)
    assert fixes, "There is no fix at all, not even for the name Jev."
    for heard, meant in fixes.items():
        assert isinstance(heard, str) and heard, heard
        assert heard == " ".join(heard.split()).lower(), f'The key "{heard}" must be lower case with single spaces.'
        assert isinstance(meant, str) and meant == meant.strip() and meant, f'The fix for "{heard}" is empty.'
        assert heard != meant.lower(), f'The fix for "{heard}" only changes capitals, so it would hit the right word.'
        assert meant.lower() not in fixes, f'The fix for "{heard}" gives "{meant}", which is itself a misheard word.'
        assert not any(mark in heard + meant for mark in DOUBLE_QUOTES + "[]"), heard


def test_the_two_fixes_the_talk_cannot_do_without_are_there(talk: dict[str, Any]) -> None:
    assert talk["fixes"].get("jeff") == "Jev"
    assert talk["fixes"].get("type safe") == "TypeSafe"


def test_every_fix_corrects_to_a_term_of_the_vocabulary(talk: dict[str, Any]) -> None:
    vocabulary = set(talk["vocabulary"])
    strays = {heard: meant for heard, meant in talk["fixes"].items() if meant not in vocabulary}
    assert strays == {}, "A fix must give a term exactly as the vocabulary spells it."


def test_no_fix_can_hit_a_word_of_a_topic_or_a_point(talk: dict[str, Any], spoken: list[tuple[str, str]]) -> None:
    hits = [(heard, where) for heard in talk["fixes"] for where, text in spoken if heard_in(heard, text)]
    assert hits == [], "These fixes would rewrite a word that the talk itself uses."


def test_no_fix_can_hit_a_word_of_the_slides_or_the_vocabulary(
    talk: dict[str, Any], outline: list[dict[str, Any]]
) -> None:
    # The presenter speaks the words of the slides and the notes. A fix that matches one of them
    # would change what was really said before Jev reads it.
    texts = [(f'slide "{slide["id"]}"', " ".join((slide["title"], slide["text"], slide["notes"]))) for slide in outline]
    texts += [(f'the vocabulary term "{term}"', term) for term in talk["vocabulary"]]
    hits = [(heard, where) for heard in talk["fixes"] for where, text in texts if heard_in(heard, text)]
    assert hits == [], "These fixes would rewrite a word that stands on a slide, in its notes or in the vocabulary."


RISKY_FIXES = ("null", "no", "now", "choice", "score", "box", "teleprompter", "dev", "chef", "honey")


@pytest.mark.parametrize("risky", RISKY_FIXES)
def test_fixes_leave_ordinary_words_alone(talk: dict[str, Any], risky: str) -> None:
    # Each of these sounds like a name of the talk and is also a word the presenter may mean as it stands.
    assert risky not in talk["fixes"]


# ----------------------------------------------------------------------------- the loader, when it is there


def test_the_deck_loader_accepts_the_file(talk: dict[str, Any]) -> None:
    deck_module = pytest.importorskip("director.deck", reason="The deck loader is not written yet.")
    deck = deck_module.load_deck(DECK)
    assert [slide.id for slide in deck.slides] == list(talk["slides"])
    assert [slide.id for slide in deck.slides if not slide.listen] == ["cover", "siege-setup", "ref-questions", "ref-framing"]
    assert sum(len(slide.points) for slide in deck.slides) == sum(
        len(entry.get("points", [])) for entry in talk["slides"].values()
    )
    assert dict(deck.fixes) == talk["fixes"]
    assert list(deck.vocabulary) == talk["vocabulary"]
