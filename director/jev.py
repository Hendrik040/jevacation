"""The clients that answer the director's questions: Jev through TypeSafe's SDK, and a stand-in.

`SdkJev` is the real thing. It sends one request per tick to TypeSafe's System One endpoint
through the official SDK, and hands back Jev's answers as plain dictionaries.

`SimulatedJev` answers WITHOUT Jev. It matches words, so the director can be developed and
tested with no API key and no network. Its numbers are not Jev's and say nothing about Jev.

`make_client` picks one of the two: the real one when there is an API key, otherwise the stand-in.

Both keep the promise of `director.types.JevClient`. Answers come back in the TypeSafe wire
format (`RawAnswer`), and every failure is a `JevError`, so the loop never sees an SDK type.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Collection, Iterable, Mapping, Sequence

from typesafe_sdk import (
    AsyncTypeSafeClient,
    RetryPolicy,
    TypeSafeAPIError,
    TypeSafeAPIResponseValidationError,
    TypeSafeError,
)
from typesafe_sdk import constants as sdk_constants

from . import keys
from .config import Settings
from .types import Deck, JevClient, JevError, JevResult, Layout, Questions, RawAnswer, Slide

__all__ = ["SdkJev", "SimulatedJev", "make_client"]

log = logging.getLogger("director.jev")

API_KEY_ENV = "TYPESAFE_API_KEY"
"""The environment variable that holds the TypeSafe API key."""
BASE_URL_ENV = "TYPESAFE_BASE_URL"
"""The environment variable that points the SDK at another address than TypeSafe's own."""

DEADLINE_MARGIN_S = 0.1
"""How long after the timeout `SdkJev.ask` gives up on its own account.

The SDK applies the timeout to each network step (connect, send, read), not to the request as a
whole, so a server that answers in a trickle could hold a request open far longer. The margin
gives the SDK's own timeout the first chance to fire, because it closes the connection cleanly."""

RATE_LIMIT_BACKOFF_S = 2.0
"""How long the loop is asked to wait after a rate limit answer that does not say how long."""
OVERLOADED_BACKOFF_S = 2.0
"""How long the loop is asked to wait after TypeSafe says it is overloaded."""
MAX_BACKOFF_S = 30.0
"""The longest wait a rate limit answer can ask for. A talk cannot stand still for longer."""

SIMULATED_MODEL = "simulated"
"""The model name on every result of `SimulatedJev`."""


# --------------------------------------------------------------------------- the real client


class SdkJev:
    """Jev itself, through TypeSafe's SDK. One call to `ask` is one request to the System One endpoint.

    The key comes from `api_key`, or from the TYPESAFE_API_KEY environment variable, which the
    SDK reads. It is handed to the SDK and kept nowhere else: this class never stores, prints
    or logs it. Without a usable key the constructor raises `JevError` with the kind `auth`.

    Retries are off. A late answer is about speech that is no longer current, and the loop asks
    again on its next tick anyway, with newer words.

    `base_url` set to None leaves the address to the SDK: TYPESAFE_BASE_URL when it is set,
    otherwise TypeSafe's own. `transport` is passed to the SDK as it is, so tests can run this
    adapter offline.
    """

    simulated = False
    """These answers come from Jev."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str = "jev-latest",
        base_url: str | None = None,
        transport: Any = None,
    ) -> None:
        self.model = model
        """The model name or alias that is asked. The model that answered is on each `JevResult`."""
        self.base_url = (base_url.strip() or None) if base_url is not None else None
        """The address given to the SDK, or None when the SDK chooses it."""
        self._closed = False
        try:
            self._client = AsyncTypeSafeClient(
                api_key=api_key,
                model=model,
                base_url=self.base_url,
                transport=transport,
                retry=RetryPolicy(max_retries=0),
            )
        except TypeSafeError as error:
            # At this point the SDK has checked nothing but the key, and its message never holds the key.
            raise JevError(
                f"The TypeSafe API key ({API_KEY_ENV}) is missing or is not a usable key.", kind="auth"
            ) from error

    async def ask(self, state: Mapping[str, Any], questions: Questions, *, timeout: float) -> JevResult:
        """Send the state and every question to Jev in one request, and return Jev's answers.

        The answers are plain dictionaries in the wire format, under the names of their questions
        and in the order the questions were given. A question Jev did not answer has no entry.
        An answer nobody asked for, or of another type than its question, is left out. `latency_ms`
        is the time the request took, and `model` is the model that answered.

        Raises `JevError` for every failure, with a `kind`: `timeout` when no answer arrived in
        `timeout` seconds (plus `DEADLINE_MARGIN_S` at most), `rate_limit` and `overloaded` with
        a `backoff_s` above zero, `auth`, `http`, `connection`, `bad_response`, and `error` for a
        request that could not be sent at all. Nothing else is raised, except the cancellation of
        the task that is asking, which passes through untouched.
        """
        try:
            return await self._ask(state, questions, timeout)
        except JevError:
            raise
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is None or task.cancelling() > 0:
                raise
            # Nobody asked this task to stop, so the cancellation leaked out of the network layer.
            # Passing it on would end the director's loop in the middle of a talk.
            raise JevError("The request to Jev was cut off before an answer arrived.", kind="connection") from None
        except Exception as error:  # noqa: BLE001 - the loop is promised JevError and nothing else
            # A message from outside the SDK has not been checked for the key, so only its type is passed on.
            raise JevError(f"The request to Jev failed in an unexpected way ({type(error).__name__}).") from None

    async def aclose(self) -> None:
        """Close the SDK client and its connections. Calling it again does nothing."""
        if self._closed:
            return
        self._closed = True
        try:
            await self._client.aclose()
        except Exception as error:  # noqa: BLE001 - closing happens while the talk ends, and must not add a failure
            log.warning("The TypeSafe client did not close cleanly (%s).", type(error).__name__)

    async def _ask(self, state: Mapping[str, Any], questions: Questions, timeout: float) -> JevResult:
        if self._closed:
            raise JevError("This Jev client is closed, so the request was not sent.")
        _check_timeout(timeout)
        if not questions:
            raise JevError("There were no questions to ask, so nothing was sent to Jev.")

        asked = {str(name): _declared_type(question) for name, question in questions.items()}
        # The SDK takes a question only as a real dict. Ours may be any mapping, for example a read-only one.
        wire = {
            str(name): dict(question) if isinstance(question, Mapping) else question
            for name, question in questions.items()
        }

        started = time.perf_counter()
        try:
            response = await asyncio.wait_for(
                self._client.system_one(state, wire, timeout=timeout),
                timeout + DEADLINE_MARGIN_S,
            )
        except TimeoutError as error:
            # Both timeouts end here: the SDK's own, and ours for a request that never ends.
            raise JevError(f"Jev did not answer within {_seconds(timeout)}.", kind="timeout") from _cause(error)
        except TypeSafeAPIResponseValidationError as error:
            raise JevError(_BAD_SHAPE, kind="bad_response") from error
        except TypeSafeAPIError as error:
            raise _http_failure(error) from error
        except OSError as error:
            # The SDK's connection error is an OSError, and so is anything the network stack lets through.
            raise JevError(
                "The connection to TypeSafe failed before an answer arrived.", kind="connection"
            ) from _cause(error)
        except TypeSafeError as error:
            # What is left of the SDK's errors is raised before anything is sent: a state or a
            # question that cannot be written as JSON, or a question without a type.
            raise JevError("The request to Jev could not be put together, so it was not sent.") from error
        latency_ms = (time.perf_counter() - started) * 1000.0

        try:
            answers = _plain_answers(response, asked)
            # A reply that does not name its model is still a reply. The name is then left empty,
            # so that nothing made up is ever reported as the model that answered.
            named = getattr(response, "model", None)
            model = named.strip() if isinstance(named, str) else ""
            tokens = _input_tokens(response)
        except Exception as error:  # noqa: BLE001 - whatever is wrong with the reply, it is a reply we cannot use
            raise JevError(_BAD_SHAPE, kind="bad_response") from _cause(error)
        if not answers:
            raise JevError(
                "Jev's reply held no answer to any of the questions that were asked.", kind="bad_response"
            )
        return JevResult(answers=answers, latency_ms=latency_ms, input_tokens=tokens, model=model, simulated=False)


_BAD_SHAPE = "Jev's reply did not have the expected shape, so it was not used."


def _check_timeout(timeout: Any) -> None:
    """Refuse a time limit that no request can be held to. Both clients do, so the stand-in fails where Jev would."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or math.isnan(timeout):
        raise JevError("The time allowed for an answer was not a number, so nothing was asked.")
    if timeout <= 0:
        raise JevError("No time was allowed for an answer, so nothing was asked.", kind="timeout")
    if math.isinf(timeout):
        raise JevError("The time allowed for an answer had no end, so nothing was asked.")


def _cause(error: BaseException) -> BaseException | None:
    """The error to chain a `JevError` from: SDK errors only.

    The SDK removes the key from its own errors. An error from anywhere else has not been
    checked, so it is not kept, and cannot end up in a log together with the `JevError`.
    """
    return error if isinstance(error, TypeSafeError) else None


def _seconds(value: float) -> str:
    """A number of seconds for a sentence: "2 seconds", "0.5 seconds", "1 second"."""
    text = f"{value:.3g}"
    return f"{text} second" if text == "1" else f"{text} seconds"


def _declared_type(question: Any) -> str | None:
    """The `type` a question declares, or None when it declares none."""
    declared = question.get("type") if isinstance(question, Mapping) else getattr(question, "type", None)
    return declared if isinstance(declared, str) else None


def _http_failure(error: TypeSafeAPIError) -> JevError:
    """The `JevError` for an answer with an error status. The sentence holds the status and nothing from the reply."""
    status = error.status
    if status == 429:
        return JevError(
            "TypeSafe turned the request down because the rate limit was reached (HTTP 429).",
            kind="rate_limit",
            backoff_s=_rate_limit_backoff(error),
        )
    if status == 529:
        return JevError(
            "TypeSafe is overloaded at the moment (HTTP 529).", kind="overloaded", backoff_s=OVERLOADED_BACKOFF_S
        )
    if status == 401:
        return JevError("TypeSafe did not accept the API key (HTTP 401).", kind="auth")
    if status == 403:
        return JevError("TypeSafe refused access for this API key (HTTP 403).", kind="auth")
    if status in (400, 422):
        return JevError(f"TypeSafe rejected the request as not valid (HTTP {status}).", kind="http")
    if status == 404:
        return JevError("TypeSafe did not find the address or the model that was asked for (HTTP 404).", kind="http")
    if status == 413:
        return JevError("TypeSafe rejected the request because it was too large (HTTP 413).", kind="http")
    if isinstance(status, int) and status >= 500:
        return JevError(f"TypeSafe had a problem on its side (HTTP {status}).", kind="http")
    return JevError(f"TypeSafe answered with an error status (HTTP {status!s:.10}).", kind="http")


def _rate_limit_backoff(error: TypeSafeAPIError) -> float:
    """How long to wait after a rate limit answer: what TypeSafe asked for, within limits, or the default.

    The SDK reads the Retry-After headers into `retry_after_ms`. A wait of zero, which is also
    what a date in the past turns into, tells us nothing, so the default is used for it.
    """
    wait_ms = getattr(error, "retry_after_ms", None)
    if isinstance(wait_ms, (int, float)) and not isinstance(wait_ms, bool) and math.isfinite(wait_ms) and wait_ms > 0:
        return min(wait_ms / 1000.0, MAX_BACKOFF_S)
    return RATE_LIMIT_BACKOFF_S


def _plain_answers(response: Any, asked: Mapping[str, str | None]) -> dict[str, RawAnswer]:
    """Jev's answers as plain dictionaries in the wire format, for the questions that were asked.

    The SDK's own JSON form of an answer is the wire format: a Score's levels become the strings
    "0", "1" and so on again. An answer of another type than its question is left out, because
    TypeSafe promises that the types match and a reader must be able to rely on it.
    """
    replies = response.answers
    answers: dict[str, RawAnswer] = {}
    mismatched: list[str] = []
    for name, expected in asked.items():
        reply = replies.get(name)
        if reply is None:
            continue
        plain = reply.model_dump(mode="json")
        if expected is not None and plain.get("type") != expected:
            mismatched.append(name)
            continue
        answers[name] = plain
    if mismatched:
        log.warning(
            "Jev answered %d question(s) with another type of answer than was asked. They were left out: %s",
            len(mismatched),
            ", ".join(mismatched[:8]),
        )
    return answers


def _input_tokens(response: Any) -> int | None:
    """The billable input tokens of a request, or None when TypeSafe did not report them."""
    tokens = getattr(getattr(response, "usage", None), "input_tokens", None)
    if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
        return None
    return tokens


# ------------------------------------------------------------------ the stand-in: its words

_DOZEN = 12
"""Words at an ordinary speaking pace in about five seconds. The stand-in counts recency in dozens."""

_FULL = 2.0
"""The matching weight that counts as a full match: two words that belong to one slide only."""

_LOW, _HIGH, _STEEP = 0.02, 0.98, 10.0
"""The squash: no match gives about 0.03, a full match about 0.97, and a half match gives 0.5."""

_YES, _NO = 0.9, 0.05
"""The two answers to a question that is settled by a cue phrase or by "does any block match"."""

_WELL = 0.7
"""A block "matches well" at or above this."""

_FAVOURED = 0.8
"""The probability the favoured option of a Choice gets. The other options share the rest."""

_SPREAD = 0.6
"""How far a coverage answer spreads over the levels next to its centre."""

_APOSTROPHE = re.compile("['’‘ʼ`´]")
_WORD = re.compile("[^\\W_]+(?:['’‘ʼ`´][^\\W_]+)*")

_STOP = frozenset(
    """
    a an the and or but nor so yet if then than as of to in on at by for with from into onto over under about
    above below between through during before after up down out off again now here there whether
    i me my mine we us our ours you your yours he him his she her hers it its they them their theirs
    this that these those who whom whose which what when where why how
    am is are was were be been being do does did doing done have has had having
    will would shall should can could may might must
    not no only own same too very just also both each few more most much many other some such any all
    um uh erm hmm okay ok yeah
    im ive id ill youre youve youll youd hes shes weve well wed theyre theyve theyll theyd
    thats theres heres whats lets dont doesnt didnt isnt arent wasnt werent cant couldnt wont wouldnt
    shouldnt havent hasnt hadnt
    """.split()
)
"""Words that say nothing about a topic. Contractions are listed closed up, the way `_words` returns them."""

_VOWELS = frozenset("aeiouy")


def _words(text: Any) -> list[str]:
    """Every word of a text, in order: lower case, without punctuation, contractions closed up.

    "Let's look at the PRICE." gives lets, look, at, the, price. Anything that is not text gives
    no words. A list of texts is read as one text.
    """
    if isinstance(text, (list, tuple)):
        text = " ".join(part for part in text if isinstance(part, str))
    if not isinstance(text, str):
        return []
    # Folding case can change the shape of a letter, so the text is brought to one form before and after.
    folded = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", text).casefold())
    return [_APOSTROPHE.sub("", word) for word in _WORD.findall(folded)]


@lru_cache(maxsize=4096)
def _stem(word: str) -> str:
    """A crude stem, so that a word and its close forms count as one word: "costs" and "cost", "covering" and "covered".

    It is not a real stemmer, and many of its stems are not words. That does not matter:
    stems are only ever compared with other stems.
    """
    if len(word) < 3 or not word.isascii() or not word.isalpha():
        return word
    if word.endswith("ies") and len(word) > 4:
        word = word[:-3] + "y"
    elif word.endswith("es") and len(word) > 4 and (word[-3] in "sxz" or word[-4:-2] in ("ch", "sh")):
        word = word[:-2]
    elif word.endswith("s") and len(word) > 3 and not word.endswith(("ss", "us", "is")):
        word = word[:-1]
    for ending in ("ing", "ed"):
        stem = word[: -len(ending)]
        if not word.endswith(ending) or len(stem) < 2 or not _VOWELS.intersection(stem):
            continue
        if ending == "ed" and stem.endswith("e"):
            continue  # "speed" and "need" are not past tenses
        if len(stem) > 3 and stem[-1] == stem[-2] and stem[-1] not in "lsz":
            stem = stem[:-1]  # "stopped" and "running" double their last letter
        word = stem
        break
    if word.endswith("e") and len(word) > 2:
        word = word[:-1]
    return word


def _key_words(text: Any) -> list[str]:
    """The words of a text that carry its meaning, in order: stop words dropped, the rest stemmed."""
    return [_stem(word) for word in _words(text) if word not in _STOP]


def _unique(words: Iterable[str]) -> tuple[str, ...]:
    """The words without repeats, in the order they first appear."""
    return tuple(dict.fromkeys(words))


def _cues(*phrases: str) -> tuple[tuple[str, ...], ...]:
    """Cue phrases as word sequences, in the form `_words` gives to speech."""
    return tuple(tuple(_words(phrase)) for phrase in phrases)


_HANDOFF_CUES = _cues(
    "next",
    "moving on",
    "let's look at",
    "let us look at",
    "that brings us to",
    "now let's",
    "now let us",
    "turning to",
    "on to",
)
"""Phrases a presenter uses to move to another topic."""

_ASKS_NEXT_CUES = _cues(
    "next slide",
    "next one",
    "change the slide",
    "change slides",
    "go to the next",
    "move on to the next",
    "move onto the next",
)

_PREVIEW_CUES = _cues(
    "later",
    "we will get to",
    "we'll get to",
    "we will come back to",
    "we'll come back to",
    "in a few minutes",
    "at the end",
    "coming up",
)
"""Phrases a presenter uses to announce a topic without starting on it."""


def _has_cue(words: Sequence[str], cues: Iterable[tuple[str, ...]]) -> bool:
    """True when one of the cue phrases appears in the words, as whole words next to each other."""
    for cue in cues:
        size = len(cue)
        if size and any(tuple(words[start : start + size]) == cue for start in range(len(words) - size + 1)):
            return True
    return False


def _said(words: Sequence[str]) -> dict[str, float]:
    """The key words of the later part of what was just said, each with a weight for how recent it is.

    The later part is the last two dozen words. A key word among the newest dozen counts in full,
    one among the dozen before counts half, and anything older does not count.
    """
    later = words[-2 * _DOZEN :]
    newest_from = len(later) - _DOZEN
    weights: dict[str, float] = {}
    for position, word in enumerate(later):
        if word in _STOP:
            continue
        weight = 1.0 if position >= newest_from else 0.5
        stem = _stem(word)
        if weight > weights.get(stem, 0.0):
            weights[stem] = weight
    return weights


def _rarity(groups: Sequence[Collection[str]]) -> dict[str, float]:
    """How rare each key word is across the groups: 1 for a word of one group only, close to 0 for a word of all.

    A group is the key words of one slide, one block or one option.
    """
    counts: dict[str, int] = {}
    for group in groups:
        for word in frozenset(group):
            counts[word] = counts.get(word, 0) + 1
    scale = math.log(len(groups) + 1)
    return {word: math.log((len(groups) + 1) / count) / scale for word, count in counts.items()}


@dataclass(frozen=True)
class _Target:
    """What speech is matched against: the key words of a slide or a block, and the weight of a full match."""

    words: frozenset[str]
    full: float


def _target(words: Sequence[str], topic_words: Sequence[str], rarity: Mapping[str, float]) -> _Target:
    """A target from all the key words of a slide or block, and those of its topic alone.

    A full match is everything the topic weighs, and never more than `_FULL`: a long topic does
    not have to be said word for word. Without topic words the other key words set the measure.
    """
    measure = _unique(topic_words) or _unique(words)
    # math.fsum gives the same total in any order, so answers cannot differ from one run to the next.
    full = min(math.fsum(rarity.get(word, 1.0) for word in measure), _FULL)
    return _Target(frozenset(words), full)


def _strength(said: Mapping[str, float], target: _Target, rarity: Mapping[str, float], *, share: bool) -> float:
    """How strongly what was just said matches a target, from 0 to 1.

    `reach` is how much of a full match was said: the rarity of the target's key words that were
    said, weighted by how recent they are, over the target's full weight.

    With `share`, that is multiplied by the part of everything said that belongs to this target,
    counting only words the deck knows. So a slide is matched by speech that is about that slide
    and not much else, and one common word cannot match every slide that has it.
    """
    hit = math.fsum(weight * rarity.get(word, 1.0) for word, weight in said.items() if word in target.words)
    if hit <= 0.0 or target.full <= 0.0:
        return 0.0
    reach = min(1.0, hit / target.full)
    if not share:
        return reach
    known = math.fsum(
        weight * rarity.get(word, 1.0) for word, weight in said.items() if word in rarity or word in target.words
    )
    return reach * hit / known


def _squash(strength: float) -> float:
    """A match strength from 0 to 1 as a probability: values near the middle are pushed apart."""
    return round(_LOW + (_HIGH - _LOW) / (1.0 + math.exp(-_STEEP * (strength - 0.5))), 4)


def _noul(probability: float) -> dict[str, Any]:
    """A yes/no answer in the wire format."""
    return {"type": "noul", "noul": probability}


def _score_answer(share: float, levels: Sequence[Any]) -> dict[str, Any]:
    """A Score answer in the wire format, for a point of which `share` (0 to 1) has been said.

    The probabilities form a bell over the levels, centred on `share` of the way up. `score` is
    their expected level. `confidence` is our own formula, because TypeSafe does not publish
    theirs: 1 when one level has all the probability, 0 when the levels are equally likely, and
    probability on a level further from the top one costs more than on a level next to it.
    """
    count = len(levels)
    centre = min(1.0, max(0.0, share)) * (count - 1)
    bell = [math.exp(-((level - centre) ** 2) / (2.0 * _SPREAD**2)) for level in range(count)]
    total = math.fsum(bell)
    probabilities = [value / total for value in bell]
    score = math.fsum(level * probability for level, probability in enumerate(probabilities))
    top = max(range(count), key=probabilities.__getitem__)
    off = math.fsum(probability * abs(level - top) for level, probability in enumerate(probabilities))
    even = math.fsum(abs(level - top) for level in range(count)) / count
    confidence = 1.0 if even <= 0.0 else max(0.0, 1.0 - off / even)
    return {
        "type": "score",
        "score": round(score, 4),
        "confidence": round(confidence, 4),
        "legend": {str(level): text for level, text in enumerate(levels)},
        "probabilities": {str(level): round(probability, 4) for level, probability in enumerate(probabilities)},
    }


def _choice_answer(options: Sequence[str], favoured: Collection[str]) -> dict[str, Any]:
    """A Choice answer in the wire format over the options that were offered.

    The favoured options share `_FAVOURED`, the others share the rest. With no favourite, or
    with nothing but favourites, every option is equally likely. `choice` is the most probable
    option, the first one offered when several are level. `confidence` is our own formula: it
    uses the top probability only, 1 for a certain choice and 0 for a level field.
    """
    count = len(options)
    liked = [option for option in options if option in favoured]
    probabilities = {option: 1.0 / count for option in options}
    if liked and len(liked) < count:
        high, low = _FAVOURED / len(liked), (1.0 - _FAVOURED) / (count - len(liked))
        if high > low:
            probabilities = {option: high if option in favoured else low for option in options}
    choice = max(options, key=probabilities.__getitem__)
    confidence = 1.0 if count == 1 else (probabilities[choice] - 1.0 / count) / (1.0 - 1.0 / count)
    return {
        "type": "choice",
        "choice": choice,
        "confidence": round(confidence, 4),
        "probabilities": {option: round(probability, 4) for option, probability in probabilities.items()},
    }


def _text(state: Any, name: str) -> Any:
    """One text of the state, or None when the state has no such part."""
    return state.get(name) if isinstance(state, Mapping) else None


_ANSWER_TYPES = {
    keys.STILL_ON_TOPIC: "noul",
    keys.HANDING_OFF: "noul",
    keys.ASKS_NEXT: "noul",
    keys.ONLY_PREVIEWING: "noul",
    keys.LAYOUT: "choice",
    keys.LAYOUT_FITS: "noul",
    keys.HEADLINE: "choice",
    keys.HEADLINE_FITS: "noul",
    "started": "noul",
    "covered": "score",
    "about": "noul",
}
"""The type of question each kind of name stands for, as `director.keys` documents them."""


# -------------------------------------------------------------------- the stand-in: the client


class SimulatedJev:
    """A stand-in that answers WITHOUT Jev, for development and tests when there is no API key.

    Nothing here comes from Jev, or from any model. Every number is made by word matching: the
    words in the state are compared with the words of the deck, by the fixed rules below. These
    numbers say nothing about how Jev behaves: not which slide Jev would pick, not how sure it
    would be, and not how fast it would answer. Use this client to exercise the loop, the rules
    and the stage page. Do not use it to tune a threshold or to judge Jev.

    So that nobody can mistake it for the real thing, `simulated` is True on the client and on
    every result, and the model name is "simulated".

    The same state and questions always give the same answers. There is no randomness and no
    clock in here.

    How the numbers are made

    - Words. Text is put in lower case, punctuation is stripped, a small list of stop words is
      dropped and what is left is crudely stemmed, so that "costs" and "cost" are one word.
    - Key words. A slide's key words come from its title, its topic and its talking points.
      Each has a weight for how rare it is across the slides: 1 for a word that only one slide
      has, close to 0 for a word that every slide has.
    - `started__<slide>`. How strongly the later part of `just_said` matches the slide's key
      words. The later part is the last two dozen words: the newest dozen count in full, the
      dozen before count half. Two things are multiplied. One is how much of a full match was
      said, where a full match is the weight of the slide's topic, or of two rare words when
      the topic weighs more. The other is which part of the deck's words in that speech belongs
      to this slide. The result is squashed into 0 to 1: about 0.03 for no match, 0.5 for half
      a match, about 0.97 for a full one.
    - `still_on_topic`. The same measure for the slide on screen. The state has no slide id,
      so the slide is found by its title, and by its topic when the state has one. When no deck
      slide fits, as for a composed slide, the measure is taken against the words of the title
      and topic in the state.
    - `handing_off`. 0.9 when the last dozen words hold a cue phrase such as "next", "moving
      on", "let's look at", "that brings us to", "now let's", "turning to" or "on to".
      Otherwise 0.05.
    - `asks_next`. 0.9 when the last dozen words hold a cue phrase such as "next slide", "next
      one", "change the slide" or "go to the next". Otherwise 0.05.
    - `only_previewing`. 0.9 when the later part of `just_said` holds a cue phrase such as
      "later", "we will get to", "we'll come back to", "in a few minutes", "at the end" or
      "coming up". Otherwise 0.05.
    - `covered__<point>`. The share of the talking point's key words that occur in
      `on_this_slide`, spread as a bell over the levels of the question. `score` is the
      expected level, from 0 to 4 with the usual five levels.
    - `about__<block>`. How much of a full match with the block's topic, label and text was
      said in the later part of `just_said`. Several blocks can match at once, because a
      composed slide needs several.
    - `layout`. Probabilities over the options offered in the question. When blocks match well
      (0.7 or more), the favoured layout is the one that accepts all their kinds and the fewest
      other kinds: a layout for stat blocks only when they are all stats, otherwise one that
      takes any kind. The favourite gets 0.8.
    - `headline`. Probabilities over the options offered. The favourite is the headline whose
      words (its text, its "when" and the description in the question) share the most with what
      was just said and with the blocks that match well. Without a shared word there is no
      favourite and the options are equally likely.
    - `layout_fits` and `headline_fits`. 0.9 when at least one block matches well, otherwise 0.05.

    A name this client does not understand gets no answer. Neither does a slide, talking point
    or block the deck does not have, a question whose type does not fit its name, or a Choice
    without options.
    """

    simulated = True
    """These answers do not come from Jev."""

    model = SIMULATED_MODEL
    """The model name on every result."""

    def __init__(self, deck: Deck, *, latency_ms: float = 0.0) -> None:
        self.deck = deck
        self.latency_ms = float(latency_ms) if latency_ms > 0 else 0.0
        """How long `ask` waits before it answers, to stand in for the network. It is also the latency reported."""
        self._closed = False

        slide_words: dict[str, tuple[str, ...]] = {}
        topic_words: dict[str, tuple[str, ...]] = {}
        self._by_title: dict[tuple[str, ...], list[Slide]] = {}
        self._points: dict[str, tuple[str, ...]] = {}
        for slide in deck.slides:
            if slide.id in slide_words:
                continue  # `Deck.slide` finds the first slide with an id, so the first one counts here too
            words = _key_words(slide.title) + _key_words(slide.topic)
            for point in slide.points:
                words += _key_words(point.text)
                self._points.setdefault(point.id, _unique(_key_words(point.text)))
            slide_words[slide.id] = _unique(words)
            topic_words[slide.id] = _unique(_key_words(slide.topic))
            self._by_title.setdefault(tuple(_words(slide.title)), []).append(slide)
        self._slide_rarity = _rarity(list(slide_words.values()))
        self._slides = {
            slide_id: _target(words, topic_words[slide_id], self._slide_rarity)
            for slide_id, words in slide_words.items()
        }

        block_words: dict[str, tuple[str, ...]] = {}
        block_topics: dict[str, tuple[str, ...]] = {}
        self._block_kinds: dict[str, str] = {}
        self._block_names: dict[str, tuple[str, ...]] = {}
        for block in deck.blocks:
            if block.id in block_words:
                continue
            topic, label = _key_words(block.topic), _key_words(block.label)
            block_words[block.id] = _unique(topic + label + _key_words(block.text))
            block_topics[block.id] = _unique(topic)
            self._block_kinds[block.id] = block.kind
            self._block_names[block.id] = _unique(topic + label)
        self._block_rarity = _rarity(list(block_words.values()))
        self._blocks = {
            block_id: _target(words, block_topics[block_id], self._block_rarity)
            for block_id, words in block_words.items()
        }

        self._layouts: dict[str, Layout] = {}
        for layout in deck.layouts:
            self._layouts.setdefault(layout.id, layout)
        self._headlines: dict[str, tuple[str, ...]] = {}
        for headline in deck.headlines:
            self._headlines.setdefault(headline.id, _unique(_key_words(headline.text) + _key_words(headline.when)))

    async def ask(self, state: Mapping[str, Any], questions: Questions, *, timeout: float) -> JevResult:
        """Answer every question this client understands, by word matching. No answer here comes from Jev.

        Waits `latency_ms` first when that is above zero. When the wait is longer than `timeout`
        seconds, it waits `timeout` seconds and raises `JevError` with the kind `timeout`, as the
        real client would. The result has `simulated` set, the model "simulated", no token count,
        and `latency_ms` as it was configured, not as it was measured.
        """
        if self._closed:
            raise JevError("The simulated Jev client is closed, so it did not answer.")
        _check_timeout(timeout)
        wait_s = self.latency_ms / 1000.0
        if wait_s > 0:
            if wait_s > timeout:
                await asyncio.sleep(max(0.0, timeout))
                raise JevError(
                    f"The simulated Jev is set to answer after {_seconds(wait_s)}, "
                    f"which is longer than the {_seconds(timeout)} allowed.",
                    kind="timeout",
                )
            await asyncio.sleep(wait_s)
        return JevResult(
            answers=self.answer(state, questions),
            latency_ms=self.latency_ms,
            input_tokens=None,
            model=SIMULATED_MODEL,
            simulated=True,
        )

    async def aclose(self) -> None:
        """Mark the client as closed. There is nothing to release, and calling it again does nothing."""
        self._closed = True

    def answer(self, state: Mapping[str, Any], questions: Questions) -> dict[str, RawAnswer]:
        """The answers alone, worked out at once and without the wait. `ask` wraps this.

        Answers are in the wire format, under the names of their questions and in the order the
        questions were given. It never raises: a state or a question it cannot read gets no answer.
        """
        if not isinstance(questions, Mapping):
            return {}
        words = _words(_text(state, "just_said"))
        said = _said(words)
        heard = frozenset(_key_words(_text(state, "on_this_slide")))
        about = {
            block_id: _squash(_strength(said, target, self._block_rarity, share=False))
            for block_id, target in self._blocks.items()
        }
        matching = [block_id for block_id, probability in about.items() if probability >= _WELL]
        fits = _noul(_YES if matching else _NO)

        answers: dict[str, RawAnswer] = {}
        for name, question in questions.items():
            if not isinstance(name, str):
                continue
            kind, subject = keys.parse_key(name)
            if not kind or _declared_type(question) != _ANSWER_TYPES.get(kind):
                continue
            answer: dict[str, Any] | None = None
            if kind == keys.STILL_ON_TOPIC:
                answer = _noul(_squash(_strength(said, self._on_screen(state), self._slide_rarity, share=True)))
            elif kind == keys.HANDING_OFF:
                answer = _noul(_YES if _has_cue(words[-_DOZEN:], _HANDOFF_CUES) else _NO)
            elif kind == keys.ASKS_NEXT:
                answer = _noul(_YES if _has_cue(words[-_DOZEN:], _ASKS_NEXT_CUES) else _NO)
            elif kind == keys.ONLY_PREVIEWING:
                answer = _noul(_YES if _has_cue(words[-2 * _DOZEN :], _PREVIEW_CUES) else _NO)
            elif kind == "started":
                if subject in self._slides:
                    answer = _noul(_squash(_strength(said, self._slides[subject], self._slide_rarity, share=True)))
            elif kind == "covered":
                if subject in self._points:
                    answer = self._covered(self._points[subject], question, heard)
            elif kind == "about":
                if subject in about:
                    answer = _noul(about[subject])
            elif kind == keys.LAYOUT:
                answer = self._layout(question, matching)
            elif kind == keys.HEADLINE:
                answer = self._headline(question, said, matching)
            elif kind in (keys.LAYOUT_FITS, keys.HEADLINE_FITS):
                answer = dict(fits)
            if answer is not None:
                answers[name] = answer
        return answers

    # ---------------------------------------------------------------- internals

    def _on_screen(self, state: Any) -> _Target:
        """What `still_on_topic` is measured against: the deck slide on screen, or the title and topic in the state."""
        screen = _text(state, "on_screen")
        title, topic = _text(screen, "title"), _text(screen, "topic")
        title_words, topic_words = tuple(_words(title)), _words(topic)
        for slide in self._by_title.get(title_words, []) if title_words else []:
            # A composed slide can carry the title of a deck slide, so the topic has to agree when there is one.
            if not topic_words or _words(slide.topic) == topic_words:
                return self._slides[slide.id]
        return _target(_key_words(title) + _key_words(topic), _key_words(topic), self._slide_rarity)

    def _covered(self, point_words: Sequence[str], question: Any, heard: Collection[str]) -> dict[str, Any]:
        """The Score answer for a talking point: the share of its key words that were said on this slide."""
        levels = _field(question, "criteria")
        if isinstance(levels, (str, bytes)) or not isinstance(levels, Sequence) or not levels:
            levels = keys.SCORE_LEVELS
        said = sum(1 for word in point_words if word in heard)
        return _score_answer(said / len(point_words) if point_words else 0.0, list(levels))

    def _options(self, question: Any) -> tuple[list[str], Mapping[Any, Any]]:
        """The option names a Choice question offers, in its order, and their descriptions."""
        criteria = _field(question, "criteria")
        if not isinstance(criteria, Mapping):
            return [], {}
        return [name for name in criteria if isinstance(name, str)], criteria

    def _layout(self, question: Any, matching: Sequence[str]) -> dict[str, Any] | None:
        """The Choice answer for `layout`: the layout that takes every well matching block and few other kinds."""
        options, _ = self._options(question)
        if not options:
            return None
        kinds = {self._block_kinds[block_id] for block_id in matching}
        fitting: dict[str, float] = {}
        for option in options:
            layout = self._layouts.get(option)
            if layout is not None and kinds and (not layout.kinds or kinds <= set(layout.kinds)):
                fitting[option] = float(len(set(layout.kinds))) if layout.kinds else math.inf
        narrowest = min(fitting.values(), default=0.0)
        return _choice_answer(options, {option for option, breadth in fitting.items() if breadth == narrowest})

    def _headline(self, question: Any, said: Mapping[str, float], matching: Sequence[str]) -> dict[str, Any] | None:
        """The Choice answer for `headline`: the headline that shares the most words with the speech and its blocks."""
        options, criteria = self._options(question)
        if not options:
            return None
        mentioned = set(said)
        for block_id in matching:
            mentioned.update(self._block_names[block_id])
        words = {
            option: _unique(self._headlines.get(option, ()) + tuple(_key_words(criteria.get(option))))
            for option in options
        }
        rarity = _rarity(list(words.values()))
        shared = {
            option: math.fsum(rarity[word] for word in option_words if word in mentioned)
            for option, option_words in words.items()
        }
        best = max(shared.values())
        return _choice_answer(options, {option for option, weight in shared.items() if best > 0.0 and weight == best})


def _field(question: Any, name: str) -> Any:
    """One field of a question, whether the question is a plain dictionary or an SDK question object."""
    return question.get(name) if isinstance(question, Mapping) else getattr(question, name, None)


# ------------------------------------------------------------------------------- the choice


def make_client(
    deck: Deck,
    settings: Settings,
    *,
    simulate: bool = False,
    env: Mapping[str, str] | None = None,
) -> JevClient:
    """The Jev client for this run: the real one when there is an API key, otherwise the stand-in.

    `env` is where the key is looked up, the process environment when it is None. With a
    TYPESAFE_API_KEY that is not blank, and `simulate` False, this returns an `SdkJev` for the
    model in the settings, at TYPESAFE_BASE_URL when `env` has one and at TypeSafe's own address
    otherwise. In every other case it returns a `SimulatedJev`, whose answers are not Jev's.

    A key that is set but cannot be used raises `JevError` with the kind `auth`. It does not
    fall back to the stand-in: someone who set a key expects Jev.
    """
    if simulate:
        log.info("Jev is simulated because that was asked for. The answers are word matching, not Jev's.")
        return SimulatedJev(deck)
    source = os.environ if env is None else env
    key = _env_value(source, API_KEY_ENV)
    if not key:
        log.info("Jev is simulated because %s is not set. The answers are word matching, not Jev's.", API_KEY_ENV)
        return SimulatedJev(deck)
    # The address is always given, so that the SDK never looks one up in the process environment
    # when the caller handed us another `env`.
    base_url = _env_value(source, BASE_URL_ENV) or sdk_constants.DEFAULT_BASE_URL
    log.info("Jev is live: the answers come from TypeSafe, model %s.", settings.jev.model)
    return SdkJev(api_key=key, model=settings.jev.model, base_url=base_url)


def _env_value(source: Mapping[str, str], name: str) -> str:
    """A value from the environment without the space around it, or "" when it is missing or not text."""
    value = source.get(name)
    return value.strip() if isinstance(value, str) else ""
