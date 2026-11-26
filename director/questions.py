"""The questions the director asks Jev on every tick, and the reader for Jev's answers.

This is the only module that knows how a question to Jev is worded. It has three functions:

- `build_state` makes the small JSON state: what was just said, what has been said on this
  slide (when a question reads it), and the title and topic of what is on screen.
- `build_questions` makes every question for one tick, as plain dictionaries in the TypeSafe
  wire format. All of them go to Jev in one request.
- `read_answers` turns the raw answers into a `TickAnswers` of plain numbers.

The wording follows TypeSafe's guidance for System One models:

- One judgment per question. Jev reads a question literally, so each one names the state
  field it is about in backticks: `just_said`, `on_this_slide` or `on_screen.topic`.
- What a question is about (a slide's topic, a talking point, a block's topic) is written
  into that question. The state holds only the speech and what is on screen, because
  TypeSafe says accuracy falls as the state grows with content unrelated to the decision.
- No policy. A question never names a threshold and never asks whether the slide should
  change. Jev returns probabilities, and `director.rules` decides.
- A Choice always picks something, even when nothing fits. So each Choice has a companion
  yes/no question that shows Jev the same options and asks whether any of them fits.
- Jev leans toward the first option of a Choice, so the options change order on every tick.

To tune a wording, edit the constants below. No other part of this file holds wording.
"""

from __future__ import annotations

import math
import re
from collections.abc import Collection, Iterable, Mapping
from typing import Any

from . import keys
from .rules import COMPOSED
from .types import ChoiceRead, Deck, Mode, Slide, TickAnswers

# ---------------------------------------------------------------------------- wording
#
# Every sentence Jev reads is one of these constants. A placeholder is replaced with text
# from the deck's content file, and a template must contain its placeholder exactly once.
# The module refuses to load otherwise, so a slip shows at start-up and not during the talk.

TOPIC_SLOT = "{topic}"
"""Placeholder for a slide's or a block's topic."""
TEXT_SLOT = "{text}"
"""Placeholder for the sentence of a talking point."""

ASK_STILL_ON_TOPIC = "Is the presenter still talking about `on_screen.topic` in `just_said`?"
"""Noul `still_on_topic`. "Still" matters: it asks whether the presenter has stayed on the topic
up to the end of `just_said`, not whether the topic comes up somewhere in it."""

ASK_STARTED = 'Has the presenter started explaining this topic in `just_said`: "{topic}"?'
"""Noul `started__<slide id>`, asked once for every slide that listens. `{topic}` is that slide's topic."""
STARTED_YES = "The presenter is explaining this topic now."
"""What counts as yes for `ASK_STARTED`."""
STARTED_NO = "The presenter is talking about something else, or only mentions this topic in passing."
"""What counts as no for `ASK_STARTED`. A passing mention is the case that is easy to mistake for a start."""

ASK_ASKS_ABOUT = 'Does the latest question or remark in `just_said` ask about this: "{topic}"?'
"""Noul `started__<slide id>` in Q&A mode, in place of `ASK_STARTED`. The key stays the same, so the rules
read it as the slide's `started`. In Q&A the speaker is mostly someone in the audience asking to go back to
a topic, which `ASK_STARTED` does not describe: on the scripted "go back to that slide" questions it gave the
asked-for slide 0.17 to 0.77, and this wording 0.95 to 0.99, while questions for prepared blocks and
off-topic remarks stayed at 0.6 or below for every slide. Checked on jev-latest, 2026-11-26."""
ASKS_ABOUT_YES = "The question asks about this topic, or asks to see it again."
"""What counts as yes for `ASK_ASKS_ABOUT`. Asking to see a slide again is the Q&A case the deck acts on."""
ASKS_ABOUT_NO = "The question is about a different topic, or only shares a word with this one."
"""What counts as no for `ASK_ASKS_ABOUT`. A shared word is the case that is easy to mistake for a match."""

ASK_HANDING_OFF = "In `just_said`, is the presenter moving on from `on_screen.topic` to a different topic?"
"""Noul `handing_off`, talk mode only: the spoken hand-off from this slide's topic to another one."""

ASK_ASKS_NEXT = (
    "In `just_said`, is the presenter asking for the slide to change to the next one, "
    "or saying they are going to the next slide now?"
)
"""Noul `asks_next`, talk mode only: a plain request for the next slide ("next slide please").
`handing_off` does not catch this: Jev reads a request to change the slide as something other than
moving to a different topic, and scores unrelated chatter as a change of topic. Checked on
jev-1.14.0, 2026-11-26: requests 0.94 to 0.98; explaining, previewing and chatter 0.02 to 0.24."""
ASKS_NEXT_YES = (
    'The presenter asks for the next slide or says they are moving to it now, for example "next slide please" '
    "or \"let's go to the next slide\"."
)
ASKS_NEXT_NO = "The presenter is explaining something, only mentions slides in passing, or says a topic comes later."

ASK_ONLY_PREVIEWING = "In `just_said`, is the presenter only announcing topics that will come later in the talk?"
"""Noul `only_previewing`, talk mode only: an agenda or a preview, which names topics without starting on them."""

ASK_COVERED = 'How completely has the presenter covered this point in `on_this_slide`: "{text}"'
"""Score `covered__<talking point id>`, with `keys.SCORE_LEVELS` as its levels. `{text}` is the talking point.
This is the wording of TypeSafe's Intelliprompter cookbook, with our names for the speaker and the state field."""

ASK_ABOUT = 'Is the latest question or remark in `just_said` about this: "{topic}"?'
"""Noul `about__<block id>`, Q&A mode only. `{topic}` is the block's topic."""

ASK_LAYOUT = "Which layout suits a slide that answers the latest question in `just_said`?"
"""Choice `layout`, Q&A mode only. The options are the deck's layouts: id as the name, `when` as the description."""
ASK_LAYOUT_FITS = "Does any of these layouts suit a slide that answers the latest question in `just_said`?"
"""Noul `layout_fits`, the companion of `layout`. It is sent with the same layouts, under `LAYOUT_OPTIONS`."""

ASK_HEADLINE = "Which headline suits a slide that answers the latest question in `just_said`?"
"""Choice `headline`, Q&A mode only. The options are the deck's headlines: id as the name, `when` as the description."""
ASK_HEADLINE_FITS = "Does any of these headlines suit a slide that answers the latest question in `just_said`?"
"""Noul `headline_fits`, the companion of `headline`. It is sent with the same headlines, under `HEADLINE_OPTIONS`."""

# A companion Noul cannot see the Choice beside it: Jev answers every question on its own.
# So its instructions are a JSON object with the question and the options side by side,
# the shape TypeSafe documents for instructions that carry supporting data.
FITS_QUESTION = "question"
"""In a companion Noul's instructions, the name of the part that holds the question."""
LAYOUT_OPTIONS = "layouts"
"""In the instructions of `layout_fits`, the name of the part that holds the layouts."""
HEADLINE_OPTIONS = "headlines"
"""In the instructions of `headline_fits`, the name of the part that holds the headlines."""


def _check_wording() -> None:
    """Refuse to load when a template has lost its placeholder: every question of that kind would be the same."""
    for name, template, slot in (
        ("ASK_STARTED", ASK_STARTED, TOPIC_SLOT),
        ("ASK_ASKS_ABOUT", ASK_ASKS_ABOUT, TOPIC_SLOT),
        ("ASK_COVERED", ASK_COVERED, TEXT_SLOT),
        ("ASK_ABOUT", ASK_ABOUT, TOPIC_SLOT),
    ):
        if template.count(slot) != 1:
            raise ValueError(f"The wording {name} in director/questions.py must contain {slot} exactly once.")


_check_wording()

# ------------------------------------------------------------------------------ names

_MODES: tuple[Mode, ...] = ("talk", "qa")

_NOULS = (keys.STILL_ON_TOPIC, keys.HANDING_OFF, keys.ASKS_NEXT, keys.ONLY_PREVIEWING, keys.LAYOUT_FITS, keys.HEADLINE_FITS)
"""The single questions that are answered with a yes/no probability."""
_CHOICES = (keys.LAYOUT, keys.HEADLINE)
"""The single questions that are answered with one option out of several."""

# The kinds `keys.parse_key` reports for a name with a prefix.
_STARTED = "started"
_COVERED = "covered"
_ABOUT = "about"

_LONE_SURROGATE = re.compile("[\ud800-\udfff]")

# ------------------------------------------------------------------------------ state


def reads_slide_text(questions: Mapping[str, Any]) -> bool:
    """True when one of these questions is about `on_this_slide`. Only the coverage questions are."""
    return any(isinstance(name, str) and keys.parse_key(name)[0] == _COVERED for name in questions)


def build_state(
    *,
    just_said: str,
    on_this_slide: str,
    title: str,
    topic: str,
    questions: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The JSON state for one tick: the content Jev judges every question against.

    `just_said` is the last few seconds of speech, and `on_this_slide` is what has been said since
    this slide came up. `title` and `topic` describe what is on screen: a deck slide's own, or for
    a composed slide its headline and the topics of its blocks.

    `questions` are the questions the state is sent with. `on_this_slide` goes along only when one
    of them reads it. So a request in Q&A mode, and one for a slide whose talking points are all
    covered, does not carry up to `on_this_slide_max_words` words that nothing asks about: TypeSafe
    says accuracy falls as the state grows with content unrelated to the decision. Without
    `questions` the state is complete.

    The texts are sent as they are, with one exception. Half of a surrogate pair, which a browser
    can send when it cuts an emoji in two, cannot be written as UTF-8. It is replaced by the
    replacement character U+FFFD. Without that the request could not be encoded, and every tick
    would fail for as long as the character stayed in the window.
    """
    state: dict[str, Any] = {"just_said": _sendable(just_said)}
    if questions is None or reads_slide_text(questions):
        state["on_this_slide"] = _sendable(on_this_slide)
    state["on_screen"] = {"title": _sendable(title), "topic": _sendable(topic)}
    return state


def _sendable(text: str) -> str:
    """`text` with every character that cannot be encoded as UTF-8 replaced by U+FFFD."""
    return _LONE_SURROGATE.sub("\ufffd", text)


# -------------------------------------------------------------------------- questions


def build_questions(
    *,
    deck: Deck,
    on_screen: str,
    mode: Mode,
    covered: Collection[str],
    tick: int,
) -> dict[str, dict[str, Any]]:
    """Every question for one tick, by name, as plain dictionaries in the TypeSafe wire format.

    `on_screen` is the id of the deck slide on screen, or `director.rules.COMPOSED` while a
    composed slide is shown. `covered` holds the ids of the talking points that are already
    covered. `tick` is the tick number: it only decides the order of the options of a Choice.

    Talk mode asks:

    - `still_on_topic`, `handing_off`, `asks_next` and `only_previewing`;
    - `covered__<point id>` for every talking point of the slide on screen that is not in
      `covered`, must-say and nice-to-have alike. A covered point is never asked about again;
    - `started__<slide id>` for every slide that listens, except the one on screen.

    Q&A mode asks:

    - `still_on_topic`;
    - `started__<slide id>` for every slide that listens, except the one on screen, worded as
      `ASK_ASKS_ABOUT`: does the latest question ask about that slide's topic?
    - `about__<block id>` for every block;
    - `layout` and `layout_fits` when the deck has layouts, `headline` and `headline_fits`
      when it has headlines.

    A composed slide is not a deck slide: no slide is left out for it, and it has no talking points.

    Text from the content file is tidied before it goes into a question (see `_plain` and
    `_quoted`). A slide, talking point or block whose text is blank is not asked about: there
    would be nothing to judge, and Jev's answer would be noise that the rules read as evidence.

    Raises `KeyError` when `on_screen` is neither a slide of the deck nor `COMPOSED`, and
    `ValueError` when `mode` is neither "talk" nor "qa".
    """
    if mode not in _MODES:
        raise ValueError(f'The mode must be "talk" or "qa", but it was {mode!r}.')
    current = None if on_screen == COMPOSED else _slide_on_screen(deck, on_screen)
    done = _ids(covered)

    questions: dict[str, dict[str, Any]] = {keys.STILL_ON_TOPIC: _noul(ASK_STILL_ON_TOPIC)}

    if mode == "talk":
        questions[keys.HANDING_OFF] = _noul(ASK_HANDING_OFF)
        questions[keys.ASKS_NEXT] = _noul(ASK_ASKS_NEXT, yes=ASKS_NEXT_YES, no=ASKS_NEXT_NO)
        questions[keys.ONLY_PREVIEWING] = _noul(ASK_ONLY_PREVIEWING)
        for point in current.points if current is not None else ():
            text = _quoted(point.text)
            if text and point.id not in done:
                questions[keys.covered_key(point.id)] = _score(ASK_COVERED.replace(TEXT_SLOT, text))

    if mode == "talk":
        ask_slide, slide_yes, slide_no = ASK_STARTED, STARTED_YES, STARTED_NO
    else:
        ask_slide, slide_yes, slide_no = ASK_ASKS_ABOUT, ASKS_ABOUT_YES, ASKS_ABOUT_NO
    for slide in deck.slides:
        topic = _quoted(slide.topic)
        if slide.listen and topic and (current is None or slide.id != current.id):
            questions[keys.started_key(slide.id)] = _noul(
                ask_slide.replace(TOPIC_SLOT, topic), yes=slide_yes, no=slide_no
            )

    if mode == "qa":
        for block in deck.blocks:
            topic = _quoted(block.topic)
            if topic:
                questions[keys.about_key(block.id)] = _noul(ASK_ABOUT.replace(TOPIC_SLOT, topic))
        _add_choice(
            questions,
            name=keys.LAYOUT,
            fits_name=keys.LAYOUT_FITS,
            ask=ASK_LAYOUT,
            ask_fits=ASK_LAYOUT_FITS,
            options_name=LAYOUT_OPTIONS,
            options=_options(((layout.id, layout.when) for layout in deck.layouts), tick),
        )
        _add_choice(
            questions,
            name=keys.HEADLINE,
            fits_name=keys.HEADLINE_FITS,
            ask=ASK_HEADLINE,
            ask_fits=ASK_HEADLINE_FITS,
            options_name=HEADLINE_OPTIONS,
            options=_options(((headline.id, headline.when) for headline in deck.headlines), tick),
        )

    return questions


def _slide_on_screen(deck: Deck, slide_id: str) -> Slide:
    """The deck slide with this id. The error names the id, because it ends up in the director's log."""
    if not deck.has_slide(slide_id):
        raise KeyError(f'There is no slide with the id "{slide_id}" in the deck.')
    return deck.slide(slide_id)


def _ids(covered: Collection[str] | None) -> frozenset[str]:
    """The covered talking point ids as a set. One id passed as a bare string counts as that id, not as its letters."""
    if covered is None:
        return frozenset()
    if isinstance(covered, str):
        return frozenset((covered,))
    return frozenset(item for item in covered if isinstance(item, str))


def _plain(text: Any) -> str:
    """Text from the content file on one line, safe to show to Jev. Anything that is not text gives "".

    Line breaks and runs of spaces become one space. A backtick becomes a single quote: in a
    question, backticks mark the name of a state field, and a topic must not look like one.
    """
    if not isinstance(text, str):
        return ""
    return " ".join(text.split()).replace("`", "'")


def _quoted(text: Any) -> str:
    """Text from the content file, ready to stand between the double quotes of an instruction.

    A double quote inside the text becomes a single quote. Otherwise it would end the quotation
    early, and Jev would read a different topic from the one that was written.
    """
    return _plain(text).replace('"', "'")


def _noul(instructions: str | dict[str, Any], *, yes: str | None = None, no: str | None = None) -> dict[str, Any]:
    """A yes/no question. `yes` and `no` say what counts as each answer, when the boundary needs saying."""
    question: dict[str, Any] = {"type": "noul", "instructions": instructions}
    if yes is not None or no is not None:
        question["criteria"] = {"true": yes, "false": no}
    return question


def _score(instructions: str) -> dict[str, Any]:
    """A coverage question. Each one gets its own list of levels, so no two questions share an object."""
    return {"type": "score", "instructions": instructions, "criteria": list(keys.SCORE_LEVELS)}


def _options(items: Iterable[tuple[str, str]], tick: int) -> dict[str, str | None]:
    """The options of a Choice by name, in the order for this tick.

    The order is the deck's order, rotated left by the tick number. Jev leans toward the first
    option, and the rotation gives every option its turn in front. A blank description becomes
    None: TypeSafe then judges the option by its name alone. Of two options with the same name
    the first one counts, which is also the one the rules find.
    """
    named: dict[str, str | None] = {}
    for name, when in items:
        named.setdefault(name, _plain(when) or None)
    pairs = list(named.items())
    shift = tick % len(pairs) if pairs else 0
    return dict(pairs[shift:] + pairs[:shift])


def _add_choice(
    questions: dict[str, dict[str, Any]],
    *,
    name: str,
    fits_name: str,
    ask: str,
    ask_fits: str,
    options_name: str,
    options: dict[str, str | None],
) -> None:
    """Add a Choice and its companion Noul, which sees the same options in the same order. No options, no questions."""
    if not options:
        return
    questions[name] = {"type": "choice", "instructions": ask, "criteria": options}
    questions[fits_name] = _noul({FITS_QUESTION: ask_fits, options_name: dict(options)})


# ---------------------------------------------------------------------------- answers


def read_answers(raw: Mapping[str, Mapping[str, Any]]) -> TickAnswers:
    """Jev's raw answers for one tick, reduced to plain numbers.

    The name of an answer says what was asked (see `director.keys`), and so which field is read:

    - a Noul gives its `noul`, a probability from 0 to 1;
    - a Score gives coverage: its `score` divided by the top level, kept within 0 to 1. Its
      `probabilities` give `not_mentioned`, the probability of the lowest level, when they can be
      read. The score is a mean over the levels, and a mean can be high while "not mentioned" is
      the likeliest level, so the rules also look at this one probability (TypeSafe's pattern
      "Routing by confidence", see `director.rules.NOT_MENTIONED_WINS`);
    - a Choice gives a `ChoiceRead`: the chosen option, that option's probability taken from
      `probabilities` (not `confidence`), and the companion Noul as `fits`, or None without one.

    Nothing is ever filled in. An answer that is missing or malformed counts as "not answered"
    and is left out: an answer that is not an object, a `type` that names another kind of answer,
    a missing field, a value of the wrong type (a JSON true is not a number), NaN or infinity,
    a probability outside 0 to 1 (it is dropped, not pulled into range, because it shows that
    something upstream is broken), or a chosen option without a probability. An answer without a
    `type` is read by its fields. Names that are not ours are ignored, the order of the answers
    does not matter, and this function never raises.
    """
    nouls: dict[str, float] = {}
    started: dict[str, float] = {}
    covered: dict[str, float] = {}
    not_mentioned: dict[str, float] = {}
    blocks: dict[str, float] = {}
    picks: dict[str, tuple[str, float]] = {}

    for name, answer in _entries(raw):
        # The loop reads answers in the middle of a talk. One answer that cannot be read must
        # count as an answer that did not arrive, and must not cost the tick its other answers.
        try:
            kind, subject = keys.parse_key(name) if isinstance(name, str) else ("", "")
            if kind in _NOULS:
                _keep(nouls, kind, _read_noul(answer))
            elif kind == _STARTED:
                _keep(started, subject, _read_noul(answer))
            elif kind == _ABOUT:
                _keep(blocks, subject, _read_noul(answer))
            elif kind == _COVERED:
                coverage = _read_score(answer)
                _keep(covered, subject, coverage)
                if coverage is not None:
                    _keep(not_mentioned, subject, _read_not_mentioned(answer))
            elif kind in _CHOICES:
                _keep(picks, kind, _read_choice(answer))
        except Exception:  # noqa: BLE001 - see the comment above
            continue

    return TickAnswers(
        still_on_topic=nouls.get(keys.STILL_ON_TOPIC),
        handing_off=nouls.get(keys.HANDING_OFF),
        asks_next=nouls.get(keys.ASKS_NEXT),
        only_previewing=nouls.get(keys.ONLY_PREVIEWING),
        started=started,
        covered=covered,
        not_mentioned=not_mentioned,
        blocks=blocks,
        layout=_choice_read(picks.get(keys.LAYOUT), nouls.get(keys.LAYOUT_FITS)),
        headline=_choice_read(picks.get(keys.HEADLINE), nouls.get(keys.HEADLINE_FITS)),
    )


def _entries(raw: Any) -> list[tuple[Any, Any]]:
    """The answers as (name, answer) pairs. Anything that is not a mapping has none."""
    if not isinstance(raw, Mapping):
        return []
    try:
        return list(raw.items())
    except Exception:  # noqa: BLE001 - a mapping that cannot be listed holds no answers we can read
        return []


def _keep(target: dict[str, Any], name: str, value: Any) -> None:
    """Store an answer that could be read. One that could not is left out, never stored as a default."""
    if value is not None:
        target[name] = value


def _number(value: Any) -> float | None:
    """A finite number as a float, or None. A JSON true or false is not a number, and neither is text."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None  # a whole number too large for a float
    # Adding zero turns the float "minus zero" into plain zero, so "-0.0" is never shown or recorded.
    return number + 0.0 if math.isfinite(number) else None


def _probability(value: Any) -> float | None:
    """A probability from 0 to 1, or None. A value outside that range is rejected, not clipped."""
    number = _number(value)
    if number is None or not 0.0 <= number <= 1.0:
        return None
    return number


def _field(answer: Any, kind: str, name: str) -> Any:
    """The field `name` of an answer of type `kind`, or None when the answer is of another type or has no such field."""
    if not isinstance(answer, Mapping):
        return None
    declared = answer.get("type")
    if declared is not None and declared != kind:
        return None
    return answer.get(name)


def _read_noul(answer: Any) -> float | None:
    """The probability of yes, from `{"type": "noul", "noul": 0.93}`."""
    return _probability(_field(answer, "noul", "noul"))


def _read_score(answer: Any) -> float | None:
    """Coverage from 0 to 1, from `{"type": "score", "score": 1.7, ...}`: the expected level over the top level."""
    score = _number(_field(answer, "score", "score"))
    if score is None or keys.TOP_LEVEL <= 0:
        return None
    return min(1.0, max(0.0, score / keys.TOP_LEVEL)) + 0.0


def _read_not_mentioned(answer: Any) -> float | None:
    """The probability of the lowest level of a Score, from its `probabilities`, or None when it cannot be read.

    On the wire the levels are the strings "0", "1" and so on. The Python SDK hands them over as
    whole numbers, so both are looked for.
    """
    probabilities = _field(answer, "score", "probabilities")
    if not isinstance(probabilities, Mapping):
        return None
    for lowest in ("0", 0):
        if lowest in probabilities:
            return _probability(probabilities[lowest])
    return None


def _read_choice(answer: Any) -> tuple[str, float] | None:
    """The chosen option and its own probability, from `{"type": "choice", "choice": ..., "probabilities": {...}}`."""
    choice = _field(answer, "choice", "choice")
    probabilities = _field(answer, "choice", "probabilities")
    if not isinstance(choice, str) or not isinstance(probabilities, Mapping):
        return None
    probability = _probability(probabilities.get(choice))
    return None if probability is None else (choice, probability)


def _choice_read(pick: tuple[str, float] | None, fits: float | None) -> ChoiceRead | None:
    """A Choice with its companion. Without the Choice itself there is nothing to read, whatever the companion says."""
    if pick is None:
        return None
    return ChoiceRead(choice=pick[0], probability=pick[1], fits=fits)
