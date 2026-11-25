"""Tests for director.jev: the real adapter (offline, through the SDK's transport hook), the stand-in and the picker.

Nothing here touches the network or reads a real API key. `SdkJev` runs against
`httpx2.MockTransport`, so the SDK itself does all of its usual work: it builds the request,
checks the reply and raises its own errors. Only the wire is replaced.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping

import httpx2
import pytest

from director import keys
from director.jev import (
    DEADLINE_MARGIN_S,
    MAX_BACKOFF_S,
    SIMULATED_MODEL,
    SdkJev,
    SimulatedJev,
    make_client,
)
from director.types import Deck, JevError, JevResult
from tests.helpers import make_deck, make_settings

TEST_KEY = "test-key-7Qx9"
"""A dummy key. It is distinctive so a test can look for it in messages and logs."""

SECRET_WORD = "pomegranate"
"""A word put into states and server replies, to prove neither ends up in an error message."""

REPO = Path(__file__).resolve().parents[2]

NOUL = {"type": "noul", "instructions": "Is the presenter still on this topic?"}
CHOICE = {"type": "choice", "instructions": "Which layout fits?", "criteria": {"numbers": "figures", "rows": "a list"}}
SCORE = {"type": "score", "instructions": "How well is the point covered?", "criteria": list(keys.SCORE_LEVELS)}

QUESTIONS: dict[str, dict[str, Any]] = {
    keys.STILL_ON_TOPIC: NOUL,
    keys.LAYOUT: CHOICE,
    "covered__price.per_million": SCORE,
}

STATE = {
    "just_said": f"so what does a call cost, the {SECRET_WORD} price",
    "on_this_slide": "welcome everybody",
    "on_screen": {"title": "What It Costs", "topic": "what a call to the model costs"},
}

WIRE_ANSWERS: dict[str, dict[str, Any]] = {
    keys.STILL_ON_TOPIC: {"type": "noul", "noul": 0.93},
    keys.LAYOUT: {
        "type": "choice",
        "choice": "rows",
        "confidence": 0.62,
        "probabilities": {"numbers": 0.19, "rows": 0.81},
    },
    "covered__price.per_million": {
        "type": "score",
        "score": 1.7,
        "confidence": 0.55,
        "legend": {str(level): text for level, text in enumerate(keys.SCORE_LEVELS)},
        "probabilities": {"0": 0.1, "1": 0.3, "2": 0.45, "3": 0.1, "4": 0.05},
    },
}
"""A success reply in the documented wire format: one Noul, one Choice and one Score."""

WIRE_OK = {"model": "jev-1.13.0", "answers": WIRE_ANSWERS, "usage": {"input_tokens": 412, "output_tokens": 9}}


class Wire:
    """A stand-in for TypeSafe's server: it records every request and answers with what the test gives it."""

    def __init__(self, reply: Callable[[httpx2.Request], Any] | httpx2.Response | None = None) -> None:
        self.reply = reply if reply is not None else httpx2.Response(200, json=WIRE_OK)
        self.requests: list[httpx2.Request] = []

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if isinstance(self.reply, httpx2.Response):
            return self.reply
        result = self.reply(request)
        if asyncio.iscoroutine(result):
            result = await result
        return result

    @property
    def bodies(self) -> list[dict[str, Any]]:
        """The JSON body of every request received, in order."""
        assert all("content-encoding" not in request.headers for request in self.requests), "compressed body"
        return [json.loads(request.content) for request in self.requests]


def sdk_jev(wire: Wire, **options: Any) -> SdkJev:
    """The real adapter with the network replaced by `wire`."""
    return SdkJev(api_key=TEST_KEY, transport=httpx2.MockTransport(wire), **options)


async def failure_of(client: SdkJev | SimulatedJev, *, timeout: float = 2.0, **parts: Any) -> JevError:
    """Ask, expect a `JevError`, and return it."""
    with pytest.raises(JevError) as caught:
        await client.ask(parts.get("state", STATE), parts.get("questions", QUESTIONS), timeout=timeout)
    return caught.value


def assert_plain_sentence(error: JevError) -> None:
    """The message is one plain sentence, and it gives away neither the key nor what was sent or received."""
    message = str(error)
    assert message and message[0].isupper() and message.endswith(".")
    assert "\n" not in message and "—" not in message and "–" not in message
    assert message.count(". ") == 0, f"more than one sentence: {message!r}"
    for hidden in (TEST_KEY, SECRET_WORD, "just_said", "instructions", "Traceback"):
        assert hidden not in message


# ====================================================================== SdkJev: a good answer


async def test_sdk_success_returns_the_answers_in_the_wire_format() -> None:
    wire = Wire()
    client = sdk_jev(wire)
    try:
        result = await client.ask(STATE, QUESTIONS, timeout=2.0)
    finally:
        await client.aclose()

    assert isinstance(result, JevResult)
    assert result.answers == WIRE_ANSWERS
    assert list(result.answers) == list(QUESTIONS)
    assert result.model == "jev-1.13.0"
    assert result.input_tokens == 412
    assert result.simulated is False and client.simulated is False
    assert 0.0 < result.latency_ms < 2000.0


async def test_sdk_answers_are_plain_json_dictionaries() -> None:
    client = sdk_jev(Wire())
    result = await client.ask(STATE, QUESTIONS, timeout=2.0)
    await client.aclose()

    for answer in result.answers.values():
        assert type(answer) is dict
    score = result.answers["covered__price.per_million"]
    assert list(score["probabilities"]) == ["0", "1", "2", "3", "4"]
    assert list(score["legend"]) == ["0", "1", "2", "3", "4"]
    assert score["legend"]["4"] == keys.SCORE_LEVELS[4]
    # A recording is written as JSON lines, so the answers must survive a round trip unchanged.
    assert json.loads(json.dumps(result.answers)) == WIRE_ANSWERS


async def test_sdk_answers_are_read_by_the_question_module() -> None:
    questions = pytest.importorskip("director.questions")
    client = sdk_jev(Wire())
    result = await client.ask(STATE, QUESTIONS, timeout=2.0)
    await client.aclose()

    read = questions.read_answers(result.answers)
    assert read.still_on_topic == pytest.approx(0.93)
    assert read.covered == {"price.per_million": pytest.approx(1.7 / keys.TOP_LEVEL)}
    assert read.layout is not None and read.layout.choice == "rows" and read.layout.probability == pytest.approx(0.81)


async def test_sdk_request_carries_state_questions_and_model() -> None:
    wire = Wire()
    client = sdk_jev(wire, model="jev-test-model")
    await client.ask(STATE, QUESTIONS, timeout=2.0)
    await client.aclose()

    assert len(wire.requests) == 1
    request = wire.requests[0]
    assert request.method == "POST"
    assert request.url.path == "/v1/systemone"
    assert request.headers["authorization"] == f"Bearer {TEST_KEY}"
    body = wire.bodies[0]
    assert body["model"] == "jev-test-model"
    assert body["state"] == STATE
    assert body["questions"] == QUESTIONS
    assert set(body) == {"model", "state", "questions"}


async def test_sdk_default_model_is_jev_latest_and_base_url_is_used() -> None:
    wire = Wire()
    client = sdk_jev(wire, base_url="http://jev.test:8080/")
    await client.ask(STATE, QUESTIONS, timeout=2.0)
    await client.aclose()

    assert client.model == "jev-latest"
    assert wire.bodies[0]["model"] == "jev-latest"
    assert str(wire.requests[0].url) == "http://jev.test:8080/v1/systemone"


async def test_sdk_sends_unicode_and_read_only_mappings_unchanged() -> None:
    state = MappingProxyType(
        {
            "just_said": "naïve café, 日本語 and 😀 “quotes”",
            "on_this_slide": "",
            "on_screen": {"title": "Ünï", "topic": ""},
        }
    )
    questions = MappingProxyType({keys.STILL_ON_TOPIC: MappingProxyType(NOUL)})
    wire = Wire()
    client = sdk_jev(wire)
    result = await client.ask(state, questions, timeout=2.0)
    await client.aclose()

    assert wire.bodies[0]["state"] == dict(state)
    assert wire.bodies[0]["questions"] == {keys.STILL_ON_TOPIC: NOUL}
    assert list(result.answers) == [keys.STILL_ON_TOPIC]


async def test_sdk_sends_a_very_long_state_in_one_request() -> None:
    long_state = dict(STATE, on_this_slide="tokens are priced per million " * 4000)
    wire = Wire()
    client = sdk_jev(wire)
    await client.ask(long_state, QUESTIONS, timeout=2.0)
    await client.aclose()

    assert len(wire.requests) == 1
    assert wire.bodies[0]["state"]["on_this_slide"] == long_state["on_this_slide"]


async def test_sdk_leaves_out_answers_nobody_asked_for_and_reports_missing_ones_as_missing() -> None:
    answers = {keys.STILL_ON_TOPIC: WIRE_ANSWERS[keys.STILL_ON_TOPIC], "stowaway": {"type": "noul", "noul": 1.0}}
    reply = dict(WIRE_OK, answers=answers)
    client = sdk_jev(Wire(httpx2.Response(200, json=reply)))
    result = await client.ask(STATE, QUESTIONS, timeout=2.0)
    await client.aclose()

    assert dict(result.answers) == {keys.STILL_ON_TOPIC: {"type": "noul", "noul": 0.93}}


async def test_sdk_leaves_out_an_answer_of_another_type_than_its_question(caplog: pytest.LogCaptureFixture) -> None:
    answers = dict(WIRE_ANSWERS)
    answers[keys.LAYOUT] = {"type": "noul", "noul": 0.99}
    client = sdk_jev(Wire(httpx2.Response(200, json=dict(WIRE_OK, answers=answers))))
    with caplog.at_level(logging.WARNING, logger="director.jev"):
        result = await client.ask(STATE, QUESTIONS, timeout=2.0)
    await client.aclose()

    # A Noul must never arrive under the name of a Choice: a reader relies on the types matching.
    assert list(result.answers) == [keys.STILL_ON_TOPIC, "covered__price.per_million"]
    assert result.answers[keys.STILL_ON_TOPIC] == WIRE_ANSWERS[keys.STILL_ON_TOPIC]
    warned = [record.getMessage() for record in caplog.records]
    assert any(keys.LAYOUT in line for line in warned), "leaving an answer out is worth a warning"


async def test_sdk_reports_no_token_count_when_typesafe_gives_none() -> None:
    reply = dict(WIRE_OK, usage={"input_tokens": None, "output_tokens": 0})
    client = sdk_jev(Wire(httpx2.Response(200, json=reply)))
    result = await client.ask(STATE, QUESTIONS, timeout=2.0)
    await client.aclose()

    assert result.input_tokens is None
    assert result.answers == WIRE_ANSWERS


async def test_sdk_passes_jevs_numbers_on_untouched() -> None:
    # The adapter is thin on purpose. Whether a number is usable is decided in one place, the answer reader.
    answers = {
        keys.STILL_ON_TOPIC: {"type": "noul", "noul": 1.0},
        keys.LAYOUT: dict(WIRE_ANSWERS[keys.LAYOUT], choice="other"),
    }
    client = sdk_jev(Wire(httpx2.Response(200, json=dict(WIRE_OK, answers=answers))))
    result = await client.ask(STATE, QUESTIONS, timeout=2.0)
    await client.aclose()

    assert dict(result.answers) == answers


async def test_sdk_can_be_asked_again_after_a_failure() -> None:
    replies = iter([httpx2.Response(529, json={"detail": "busy"}), httpx2.Response(200, json=WIRE_OK)])
    wire = Wire(lambda request: next(replies))
    client = sdk_jev(wire)
    first = await failure_of(client)
    second = await client.ask(STATE, QUESTIONS, timeout=2.0)
    await client.aclose()

    assert first.kind == "overloaded"
    assert second.answers == WIRE_ANSWERS
    assert len(wire.requests) == 2


# ====================================================================== SdkJev: failures


@pytest.mark.parametrize("status", [500, 502, 503, 429, 529, 408])
async def test_sdk_never_retries(status: int) -> None:
    wire = Wire(httpx2.Response(status, json={"detail": "no"}, headers={"retry-after-ms": "1"}))
    client = sdk_jev(wire)
    await failure_of(client)
    await client.aclose()

    assert len(wire.requests) == 1, "a failed request must be sent once and never again"


@pytest.mark.parametrize(
    ("status", "kind", "backoff_s"),
    [
        (429, "rate_limit", 2.0),
        (529, "overloaded", 2.0),
        (401, "auth", 0.0),
        (403, "auth", 0.0),
        (400, "http", 0.0),
        (404, "http", 0.0),
        (413, "http", 0.0),
        (422, "http", 0.0),
        (500, "http", 0.0),
        (503, "http", 0.0),
        (418, "http", 0.0),
    ],
)
async def test_sdk_maps_each_status_to_a_kind(status: int, kind: str, backoff_s: float) -> None:
    body = {"detail": f"the server says {SECRET_WORD}", "error": {"message": f"key {TEST_KEY} refused"}}
    client = sdk_jev(Wire(httpx2.Response(status, json=body)))
    error = await failure_of(client)
    await client.aclose()

    assert error.kind == kind
    assert error.backoff_s == backoff_s
    assert f"HTTP {status}" in str(error)
    assert_plain_sentence(error)


@pytest.mark.parametrize(
    ("headers", "backoff_s"),
    [
        ({}, 2.0),
        ({"retry-after": "7"}, 7.0),
        ({"retry-after": "0.5"}, 0.5),
        ({"retry-after-ms": "1500"}, 1.5),
        ({"retry-after-ms": "250", "retry-after": "9"}, 0.25),
        ({"retry-after": "30"}, 30.0),
        ({"retry-after": "31"}, MAX_BACKOFF_S),
        ({"retry-after": "86400"}, MAX_BACKOFF_S),
        ({"retry-after": "0"}, 2.0),
        ({"retry-after": "-5"}, 2.0),
        ({"retry-after": "soon"}, 2.0),
        ({"retry-after": "nan"}, 2.0),
        ({"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"}, 2.0),
    ],
)
async def test_sdk_rate_limit_backoff_follows_retry_after_within_limits(
    headers: dict[str, str], backoff_s: float
) -> None:
    client = sdk_jev(Wire(httpx2.Response(429, json={"detail": "slow down"}, headers=headers)))
    error = await failure_of(client)
    await client.aclose()

    assert error.kind == "rate_limit"
    assert error.backoff_s == pytest.approx(backoff_s)
    assert 0.0 < error.backoff_s <= MAX_BACKOFF_S == 30.0


async def test_sdk_overloaded_ignores_retry_after() -> None:
    client = sdk_jev(Wire(httpx2.Response(529, json={"detail": "busy"}, headers={"retry-after": "20"})))
    error = await failure_of(client)
    await client.aclose()

    assert (error.kind, error.backoff_s) == ("overloaded", 2.0)


async def test_sdk_slow_response_becomes_a_timeout() -> None:
    async def slow(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(30)
        return httpx2.Response(200, json=WIRE_OK)

    wire = Wire(slow)
    client = sdk_jev(wire)
    started = time.perf_counter()
    error = await failure_of(client, timeout=0.05)
    waited = time.perf_counter() - started
    await client.aclose()

    assert error.kind == "timeout"
    assert error.backoff_s == 0.0
    assert "0.05 seconds" in str(error)
    assert_plain_sentence(error)
    assert 0.05 <= waited < 0.05 + DEADLINE_MARGIN_S + 1.0, "the loop must get its turn back soon after the timeout"
    assert len(wire.requests) == 1


async def test_sdk_timeout_raised_by_the_network_layer_becomes_a_timeout() -> None:
    def timed_out(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("the read timed out", request=request)

    wire = Wire(timed_out)
    client = sdk_jev(wire)
    error = await failure_of(client, timeout=1.0)
    await client.aclose()

    assert error.kind == "timeout"
    assert "1 second" in str(error) and "1 seconds" not in str(error)
    assert len(wire.requests) == 1


@pytest.mark.parametrize("failure", [httpx2.ConnectError, httpx2.ReadError, httpx2.RemoteProtocolError])
async def test_sdk_connection_failure_becomes_connection(failure: type[httpx2.RequestError]) -> None:
    def broken(request: httpx2.Request) -> httpx2.Response:
        raise failure(f"could not reach the host for {SECRET_WORD}", request=request)

    wire = Wire(broken)
    client = sdk_jev(wire)
    error = await failure_of(client)
    await client.aclose()

    assert error.kind == "connection"
    assert error.backoff_s == 0.0
    assert_plain_sentence(error)
    assert len(wire.requests) == 1


@pytest.mark.parametrize(
    "reply",
    [
        httpx2.Response(200, text="<html>502 Bad Gateway</html>"),
        httpx2.Response(200, content=b""),
        httpx2.Response(200, content=b'{"model": "jev-1.13.0", "answers": {"still_on_topic": {"type": "noul", "no'),
        httpx2.Response(200, json=[1, 2, 3]),
        httpx2.Response(200, json="fine"),
        httpx2.Response(200, json={"model": "jev-1.13.0", "usage": {"input_tokens": 1, "output_tokens": 0}}),
        httpx2.Response(200, json=dict(WIRE_OK, answers=[WIRE_ANSWERS[keys.STILL_ON_TOPIC]])),
        httpx2.Response(200, json=dict(WIRE_OK, answers={keys.STILL_ON_TOPIC: {"type": "noul"}})),
        httpx2.Response(200, json=dict(WIRE_OK, answers={keys.STILL_ON_TOPIC: {"type": "noul", "noul": "high"}})),
        httpx2.Response(200, json=dict(WIRE_OK, answers={keys.STILL_ON_TOPIC: {"type": "riddle", "riddle": 1}})),
        httpx2.Response(200, json=dict(WIRE_OK, answers={keys.STILL_ON_TOPIC: 0.9})),
        httpx2.Response(200, json=dict(WIRE_OK, answers={})),
        httpx2.Response(200, json=dict(WIRE_OK, answers={"something_else": {"type": "noul", "noul": 0.5}})),
        httpx2.Response(200, json={"model": "jev-1.13.0", "answers": WIRE_ANSWERS}),
        httpx2.Response(200, json={"answers": WIRE_ANSWERS, "usage": {"input_tokens": 1, "output_tokens": 0}}),
        httpx2.Response(204),
    ],
    ids=[
        "html", "empty", "cut-off", "a-list", "a-string", "no-answers", "answers-a-list", "noul-without-value",
        "noul-not-a-number", "unknown-type", "answer-not-an-object", "answers-empty", "only-unasked-answers",
        "no-usage", "no-model", "no-content",
    ],
)
async def test_sdk_malformed_reply_becomes_bad_response(reply: httpx2.Response) -> None:
    wire = Wire(reply)
    client = sdk_jev(wire)
    error = await failure_of(client)
    await client.aclose()

    assert error.kind == "bad_response"
    assert error.backoff_s == 0.0
    assert_plain_sentence(error)
    assert len(wire.requests) == 1


async def test_sdk_redirect_is_an_http_failure_and_is_not_followed() -> None:
    wire = Wire(httpx2.Response(302, headers={"location": "http://elsewhere.example/v1/systemone"}))
    client = sdk_jev(wire)
    error = await failure_of(client)
    await client.aclose()

    assert error.kind == "http" and "HTTP 302" in str(error)
    assert len(wire.requests) == 1, "the state must not be sent on to another address"


async def test_sdk_cancellation_that_leaks_from_the_network_layer_does_not_end_the_task() -> None:
    def leak(request: httpx2.Request) -> httpx2.Response:
        raise asyncio.CancelledError()

    client = sdk_jev(Wire(leak))
    error = await failure_of(client)
    await client.aclose()

    # Nobody cancelled this task, so the loop must see an ordinary failure and carry on.
    assert error.kind == "connection"
    assert asyncio.current_task().cancelling() == 0
    assert_plain_sentence(error)


async def test_sdk_timeout_from_an_outer_deadline_is_not_swallowed() -> None:
    async def hang(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(30)
        return httpx2.Response(200, json=WIRE_OK)

    client = sdk_jev(Wire(hang))
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await client.ask(STATE, QUESTIONS, timeout=5.0)
    await client.aclose()


async def test_sdk_two_requests_at_once_each_get_their_own_answer() -> None:
    async def echo(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        await asyncio.sleep(0.05 if body["state"]["n"] == 1 else 0.0)
        return httpx2.Response(200, json=dict(WIRE_OK, model=f"jev-{body['state']['n']}"))

    client = sdk_jev(Wire(echo))
    first, second = await asyncio.gather(
        client.ask({"n": 1}, QUESTIONS, timeout=2.0), client.ask({"n": 2}, QUESTIONS, timeout=2.0)
    )
    await client.aclose()

    assert (first.model, second.model) == ("jev-1", "jev-2")
    assert first.latency_ms > second.latency_ms


async def test_sdk_unexpected_error_inside_the_network_layer_is_still_a_jev_error() -> None:
    def explode(request: httpx2.Request) -> httpx2.Response:
        raise RuntimeError(f"boom {TEST_KEY} {SECRET_WORD}")

    client = sdk_jev(Wire(explode))
    error = await failure_of(client)
    await client.aclose()

    assert type(error) is JevError
    assert error.kind == "error"
    assert "RuntimeError" in str(error)
    assert TEST_KEY not in str(error) and SECRET_WORD not in str(error)
    # The original error is not chained, so a logged traceback cannot show its text either.
    assert error.__cause__ is None and error.__suppress_context__ is True


@pytest.mark.parametrize(
    "state",
    [{"just_said": object()}, {"just_said": "half an emoji \ud83d"}, None],
    ids=["an-object", "a-lone-surrogate", "nothing"],
)
async def test_sdk_state_that_cannot_be_sent_is_a_jev_error_and_nothing_is_sent(state: Any) -> None:
    wire = Wire()
    client = sdk_jev(wire)
    with pytest.raises(JevError) as caught:
        await client.ask(state, QUESTIONS, timeout=2.0)
    await client.aclose()

    assert caught.value.kind == "error"
    assert wire.requests == []
    assert_plain_sentence(caught.value)


@pytest.mark.parametrize(
    "questions",
    [
        {},
        {"q": {"instructions": "no type"}},
        {"q": "just text"},
        {"q": {"type": "choice", "instructions": "no options"}},
    ],
    ids=["none", "no-type", "not-an-object", "choice-without-criteria"],
)
async def test_sdk_questions_that_cannot_be_sent_are_a_jev_error_and_nothing_is_sent(questions: Any) -> None:
    wire = Wire()
    client = sdk_jev(wire)
    with pytest.raises(JevError) as caught:
        await client.ask(STATE, questions, timeout=2.0)
    await client.aclose()

    assert wire.requests == []
    assert_plain_sentence(caught.value)


@pytest.mark.parametrize(
    ("timeout", "kind"),
    [
        (0, "timeout"),
        (0.0, "timeout"),
        (-1.0, "timeout"),
        (float("nan"), "error"),
        (float("inf"), "error"),
        (None, "error"),
        ("2", "error"),
        (True, "error"),
    ],
)
async def test_sdk_refuses_a_timeout_that_cannot_be_kept(timeout: Any, kind: str) -> None:
    wire = Wire()
    client = sdk_jev(wire)
    with pytest.raises(JevError) as caught:
        await client.ask(STATE, QUESTIONS, timeout=timeout)
    await client.aclose()

    assert caught.value.kind == kind
    assert wire.requests == []
    assert_plain_sentence(caught.value)


async def test_sdk_cancellation_passes_through() -> None:
    reached = asyncio.Event()

    async def hang(request: httpx2.Request) -> httpx2.Response:
        reached.set()
        await asyncio.sleep(30)
        return httpx2.Response(200, json=WIRE_OK)

    wire = Wire(hang)
    client = sdk_jev(wire)
    task = asyncio.ensure_future(client.ask(STATE, QUESTIONS, timeout=5.0))
    await asyncio.wait_for(reached.wait(), 2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()

    # The client is still usable: the loop is cancelled when it stops or pauses, and may ask again later.
    wire.reply = httpx2.Response(200, json=WIRE_OK)
    result = await client.ask(STATE, QUESTIONS, timeout=2.0)
    await client.aclose()
    assert result.answers == WIRE_ANSWERS
    assert len(wire.requests) == 2


async def test_sdk_aclose_twice_and_ask_after_close() -> None:
    wire = Wire()
    client = sdk_jev(wire)
    await client.ask(STATE, QUESTIONS, timeout=2.0)
    await client.aclose()
    await client.aclose()

    error = await failure_of(client)
    assert error.kind == "error"
    assert "closed" in str(error)
    assert len(wire.requests) == 1, "a closed client must not send anything"
    assert_plain_sentence(error)


async def test_sdk_aclose_before_any_request_is_fine() -> None:
    client = sdk_jev(Wire())
    await client.aclose()
    await client.aclose()
    assert client._closed is True  # noqa: SLF001


@pytest.mark.parametrize("key", ["", "   ", "two words", "clé-secrète", "line\nbreak"])
def test_sdk_unusable_key_is_an_auth_error_that_does_not_show_the_key(key: str) -> None:
    with pytest.raises(JevError) as caught:
        SdkJev(api_key=key, transport=httpx2.MockTransport(Wire()))

    assert caught.value.kind == "auth"
    assert "TYPESAFE_API_KEY" in str(caught.value)
    if key.strip():
        assert key not in str(caught.value)


def test_sdk_reads_the_key_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    with pytest.raises(JevError) as caught:
        SdkJev(transport=httpx2.MockTransport(Wire()))
    assert caught.value.kind == "auth"

    monkeypatch.setenv("TYPESAFE_API_KEY", TEST_KEY)
    client = SdkJev(transport=httpx2.MockTransport(Wire()))
    assert client.simulated is False


async def test_sdk_never_logs_the_key(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    with caplog.at_level(logging.DEBUG, logger="typesafe_sdk"):
        for reply in (httpx2.Response(200, json=WIRE_OK), httpx2.Response(401, json={"detail": "bad key"})):
            client = sdk_jev(Wire(reply))
            try:
                await client.ask(STATE, QUESTIONS, timeout=2.0)
            except JevError as error:
                # What a careless caller would do: log the failure with its whole chain of causes.
                logging.getLogger("director.test").exception("failed: %s", error)
            await client.aclose()

    sdk_lines = [record.getMessage() for record in caplog.records if record.name.startswith("typesafe_sdk")]
    assert any("authorization" in line.lower() for line in sdk_lines), "the SDK's log of the headers must be captured"
    assert any(record.exc_info for record in caplog.records), "the failure and its causes must be in the capture"
    assert TEST_KEY not in caplog.text
    assert all(TEST_KEY not in str(record.args) for record in caplog.records)
    assert TEST_KEY not in repr(client) and TEST_KEY not in str(vars(client))


# ====================================================================== SimulatedJev: helpers

NOUL_Q = {"type": "noul", "instructions": "x"}
SCORE_Q = {"type": "score", "instructions": "x", "criteria": list(keys.SCORE_LEVELS)}

FILLER = "banana"
"""A word no deck knows and no stop list drops, for pushing other words back in time."""


def every_question(deck: Deck) -> dict[str, dict[str, Any]]:
    """Every question the director can ask about a deck, built by hand so it needs no other module."""
    questions: dict[str, dict[str, Any]] = {
        keys.STILL_ON_TOPIC: dict(NOUL_Q),
        keys.HANDING_OFF: dict(NOUL_Q),
        keys.ONLY_PREVIEWING: dict(NOUL_Q),
    }
    for slide in deck.slides:
        questions[keys.started_key(slide.id)] = dict(NOUL_Q)
        for point in slide.points:
            questions[keys.covered_key(point.id)] = dict(SCORE_Q)
    for block in deck.blocks:
        questions[keys.about_key(block.id)] = dict(NOUL_Q)
    if deck.layouts:
        questions[keys.LAYOUT] = {
            "type": "choice", "instructions": "x", "criteria": {item.id: item.when for item in deck.layouts}
        }
        questions[keys.LAYOUT_FITS] = dict(NOUL_Q)
    if deck.headlines:
        questions[keys.HEADLINE] = {
            "type": "choice", "instructions": "x", "criteria": {item.id: item.when for item in deck.headlines}
        }
        questions[keys.HEADLINE_FITS] = dict(NOUL_Q)
    return questions


def state_of(just_said: Any = "", on_this_slide: Any = "", title: Any = "Welcome", topic: Any = "") -> dict[str, Any]:
    """A state in the shape `director.questions.build_state` gives it."""
    return {"just_said": just_said, "on_this_slide": on_this_slide, "on_screen": {"title": title, "topic": topic}}


def nouls(answers: Mapping[str, Mapping[str, Any]], prefix: str) -> dict[str, float]:
    """The Noul values of the answers whose names start with `prefix`, by the id after it."""
    return {name[len(prefix):]: answer["noul"] for name, answer in answers.items() if name.startswith(prefix)}


def assert_wire_shape(name: str, answer: Mapping[str, Any], question: Mapping[str, Any]) -> None:
    """The answer has exactly the fields of the wire format for its question, with values in range."""
    assert type(answer) is dict, name
    assert answer["type"] == question["type"], name
    if answer["type"] == "noul":
        assert set(answer) == {"type", "noul"}, name
        assert type(answer["noul"]) is float and 0.0 <= answer["noul"] <= 1.0, name
    elif answer["type"] == "score":
        levels = question["criteria"]
        level_names = [str(level) for level in range(len(levels))]
        assert set(answer) == {"type", "score", "confidence", "legend", "probabilities"}, name
        assert list(answer["probabilities"]) == level_names, name
        assert answer["legend"] == dict(zip(level_names, levels)), name
        assert all(type(p) is float and 0.0 <= p <= 1.0 for p in answer["probabilities"].values()), name
        assert math.fsum(answer["probabilities"].values()) == pytest.approx(1.0, abs=2e-3), name
        expected = math.fsum(int(level) * p for level, p in answer["probabilities"].items())
        assert answer["score"] == pytest.approx(expected, abs=5e-3), name
        assert 0.0 <= answer["score"] <= len(levels) - 1, name
        assert type(answer["confidence"]) is float and 0.0 <= answer["confidence"] <= 1.0, name
    elif answer["type"] == "choice":
        options = list(question["criteria"])
        assert set(answer) == {"type", "choice", "confidence", "probabilities"}, name
        assert list(answer["probabilities"]) == options, name
        assert all(type(p) is float and 0.0 <= p <= 1.0 for p in answer["probabilities"].values()), name
        assert math.fsum(answer["probabilities"].values()) == pytest.approx(1.0, abs=2e-3), name
        assert answer["choice"] in options, name
        assert answer["probabilities"][answer["choice"]] == max(answer["probabilities"].values()), name
        assert type(answer["confidence"]) is float and 0.0 <= answer["confidence"] <= 1.0, name
    else:
        pytest.fail(f"{name} has the unknown answer type {answer['type']!r}")
    json.dumps(answer, allow_nan=False)


@pytest.fixture
def deck() -> Deck:
    """The small test deck: five slides, six blocks, two layouts and two headlines."""
    return make_deck()


@pytest.fixture
def sim(deck: Deck) -> SimulatedJev:
    """The stand-in for the small test deck, answering at once."""
    return SimulatedJev(deck)


# ====================================================================== SimulatedJev: what it is


async def test_simulated_says_it_is_simulated_everywhere(sim: SimulatedJev, deck: Deck) -> None:
    result = await sim.ask(state_of("what a call to the model costs"), every_question(deck), timeout=2.0)

    assert SimulatedJev.simulated is True and sim.simulated is True
    assert isinstance(result, JevResult)
    assert result.simulated is True
    assert result.model == "simulated" == SIMULATED_MODEL
    assert result.input_tokens is None
    assert result.latency_ms == 0.0
    assert result.answers, "the stand-in must answer the questions it understands"


def test_simulated_docstring_says_the_numbers_are_not_jevs() -> None:
    text = " ".join((SimulatedJev.__doc__ or "").split())

    assert "WITHOUT Jev" in text
    assert "word matching" in text
    assert "say nothing about how Jev behaves" in text


async def test_simulated_answers_every_question_in_the_wire_format(sim: SimulatedJev, deck: Deck) -> None:
    questions = every_question(deck)
    states = [
        state_of(),
        state_of("what is the price and how fast is a call", "the price is quoted per million tokens", "What It Costs"),
        state_of("can the model do arithmetic and can it count", "", "Where It Fails", "the tasks the model is bad at"),
        state_of("next, let's look at the three types of answer the model returns, later", "tokens", "Unknown", "x"),
    ]
    for state in states:
        result = await sim.ask(state, questions, timeout=2.0)
        assert list(result.answers) == list(questions), "one answer per question, in the order asked"
        for name, answer in result.answers.items():
            assert_wire_shape(name, answer, questions[name])


async def test_simulated_answers_are_read_by_the_question_module(sim: SimulatedJev, deck: Deck) -> None:
    questions_module = pytest.importorskip("director.questions")
    said_here = "the price is quoted per million input tokens"
    state = state_of("what is the price and how fast is a call", said_here, "What It Costs")
    result = await sim.ask(state, every_question(deck), timeout=2.0)
    read = questions_module.read_answers(result.answers)

    assert read.still_on_topic == result.answers[keys.STILL_ON_TOPIC]["noul"]
    assert read.handing_off == result.answers[keys.HANDING_OFF]["noul"]
    assert read.only_previewing == result.answers[keys.ONLY_PREVIEWING]["noul"]
    assert read.started == nouls(result.answers, keys.STARTED)
    assert set(read.started) == {slide.id for slide in deck.slides}
    assert read.blocks == nouls(result.answers, keys.ABOUT)
    assert set(read.blocks) == {block.id for block in deck.blocks}
    assert set(read.covered) == {point.id for slide in deck.slides for point in slide.points}
    for point_id, coverage in read.covered.items():
        assert coverage == pytest.approx(result.answers[keys.covered_key(point_id)]["score"] / keys.TOP_LEVEL)
    assert read.covered["price.per_million"] >= 0.9
    assert read.layout is not None and read.layout.choice == "numbers"
    assert read.layout.probability == pytest.approx(0.8) and read.layout.fits == pytest.approx(0.9)
    assert read.headline is not None and read.headline.choice == "h-numbers"


@pytest.mark.parametrize("mode", ["talk", "qa"])
@pytest.mark.parametrize("on_screen", ["intro", "price", "end"])
async def test_simulated_answers_exactly_what_the_question_builder_asks(
    sim: SimulatedJev, deck: Deck, mode: str, on_screen: str
) -> None:
    questions_module = pytest.importorskip("director.questions")
    slide = deck.slide(on_screen)
    state = questions_module.build_state(
        just_said="okay, what does a call cost and how fast is it",
        on_this_slide="hello",
        title=slide.title,
        topic=slide.topic,
    )
    questions = questions_module.build_questions(deck=deck, on_screen=on_screen, mode=mode, covered=(), tick=3)
    result = await sim.ask(state, questions, timeout=2.0)

    assert list(result.answers) == list(questions), "the stand-in understands every question the director asks"
    for name, answer in result.answers.items():
        assert_wire_shape(name, answer, questions[name])
    read = questions_module.read_answers(result.answers)
    assert read.still_on_topic is not None
    assert len(read.started) == sum(1 for name in questions if name.startswith(keys.STARTED))
    assert len(read.covered) == sum(1 for name in questions if name.startswith(keys.COVERED))
    assert len(read.blocks) == sum(1 for name in questions if name.startswith(keys.ABOUT))
    assert (read.layout is not None) == (keys.LAYOUT in questions)


# ====================================================================== SimulatedJev: started


@pytest.mark.parametrize("slide_id", ["intro", "price", "types", "limits", "end"])
def test_simulated_started_is_high_for_a_slides_own_topic_and_low_for_the_others(
    sim: SimulatedJev, deck: Deck, slide_id: str
) -> None:
    started = nouls(sim.answer(state_of(deck.slide(slide_id).topic), every_question(deck)), keys.STARTED)

    assert started[slide_id] >= 0.7
    for other, probability in started.items():
        if other != slide_id:
            assert probability <= 0.3, f"{other} is unrelated to what was said about {slide_id}"


@pytest.mark.parametrize(
    ("sentence", "slide_id"),
    [
        ("so now let us talk about what a call to the model costs", "price"),
        ("OK. The THREE types of ANSWER, that the model returns!", "types"),
        ("these are the tasks, frankly, that the model is bad at", "limits"),
        ("and that is the closing line, an invitation to ask questions", "end"),
    ],
)
def test_simulated_started_survives_filler_case_and_punctuation(
    sim: SimulatedJev, deck: Deck, sentence: str, slide_id: str
) -> None:
    started = nouls(sim.answer(state_of(sentence), every_question(deck)), keys.STARTED)

    assert started[slide_id] >= 0.7
    assert max(p for other, p in started.items() if other != slide_id) <= 0.3


def test_simulated_started_counts_close_forms_of_a_word_as_one(sim: SimulatedJev, deck: Deck) -> None:
    plain = nouls(sim.answer(state_of("the call cost of the model"), every_question(deck)), keys.STARTED)
    forms = nouls(sim.answer(state_of("the calls costs of the models"), every_question(deck)), keys.STARTED)

    assert forms == plain
    assert plain["price"] >= 0.7


def test_simulated_started_is_low_for_everything_when_nothing_known_is_said(sim: SimulatedJev, deck: Deck) -> None:
    unknown = ("", "   ", "um, okay, so, and the, well", "elephants juggle purple umbrellas", "?!... ---", "😀 🎉")
    for just_said in unknown:
        started = nouls(sim.answer(state_of(just_said), every_question(deck)), keys.STARTED)
        assert len(started) == len(deck.slides)
        assert max(started.values()) <= 0.3, just_said
        assert len(set(started.values())) == 1, "with no evidence no slide is ahead of another"


def test_simulated_started_weighs_recent_words_more(sim: SimulatedJev, deck: Deck) -> None:
    topic = deck.slide("price").topic
    questions = {keys.started_key("price"): NOUL_Q}

    def started_after(filler_words: int) -> float:
        just_said = " ".join([topic] + [FILLER] * filler_words)
        return sim.answer(state_of(just_said), questions)[keys.started_key("price")]["noul"]

    newest, older, gone = started_after(0), started_after(12), started_after(24)
    nothing = sim.answer(state_of(FILLER), questions)[keys.started_key("price")]["noul"]

    assert newest >= 0.7
    assert newest > older > gone
    assert gone == nothing <= 0.3, "words from more than two dozen words ago no longer count"
    assert started_after(5) == newest, "inside the newest dozen every position counts in full"


def test_simulated_started_is_about_the_later_part_only(sim: SimulatedJev, deck: Deck) -> None:
    earlier, later = deck.slide("price").topic, deck.slide("end").topic
    just_said = " ".join([earlier] + [FILLER] * 24 + [later])
    started = nouls(sim.answer(state_of(just_said), every_question(deck)), keys.STARTED)

    assert started["end"] >= 0.7
    assert started["price"] <= 0.3


def test_simulated_started_shares_the_evidence_between_two_topics_said_together(sim: SimulatedJev, deck: Deck) -> None:
    both = f"{deck.slide('price').topic} and {deck.slide('end').topic}"
    started = nouls(sim.answer(state_of(both), every_question(deck)), keys.STARTED)
    alone = nouls(sim.answer(state_of(deck.slide("price").topic), every_question(deck)), keys.STARTED)

    assert started["price"] < alone["price"], "speech about two slides is weaker evidence for each of them"
    assert started["types"] <= 0.3 and started["limits"] <= 0.3


def test_simulated_started_ignores_a_very_long_past(sim: SimulatedJev, deck: Deck) -> None:
    recent = deck.slide("types").topic
    long_ago = " ".join([deck.slide("price").topic] * 20_000)
    questions = every_question(deck)
    began = time.perf_counter()
    long_answers = sim.answer(state_of(f"{long_ago} {FILLER * 5000} {' '.join([FILLER] * 30)} {recent}"), questions)
    took = time.perf_counter() - began
    short_answers = sim.answer(state_of(f"{' '.join([FILLER] * 30)} {recent}"), questions)

    assert nouls(long_answers, keys.STARTED) == nouls(short_answers, keys.STARTED)
    assert nouls(long_answers, keys.STARTED)["types"] >= 0.7
    assert took < 5.0, "a long transcript must not make a tick slow"


# ====================================================================== SimulatedJev: still_on_topic


def still(sim: SimulatedJev, state: Mapping[str, Any]) -> float:
    """The stand-in's answer to `still_on_topic` for a state."""
    return sim.answer(state, {keys.STILL_ON_TOPIC: NOUL_Q})[keys.STILL_ON_TOPIC]["noul"]


def test_simulated_still_on_topic_follows_the_slide_on_screen(sim: SimulatedJev, deck: Deck) -> None:
    price, end = deck.slide("price"), deck.slide("end")

    assert still(sim, state_of(price.topic, "", price.title, price.topic)) >= 0.7
    assert still(sim, state_of(end.topic, "", price.title, price.topic)) <= 0.3
    assert still(sim, state_of(end.topic, "", end.title, end.topic)) >= 0.7
    assert still(sim, state_of("", "", price.title, price.topic)) <= 0.3


def test_simulated_still_on_topic_equals_started_for_the_same_slide(sim: SimulatedJev, deck: Deck) -> None:
    for slide in deck.slides:
        for just_said in (slide.topic, "the price per million tokens", "ask the room, thank you", ""):
            answers = sim.answer(state_of(just_said, "", slide.title, slide.topic), every_question(deck))
            assert answers[keys.STILL_ON_TOPIC]["noul"] == answers[keys.started_key(slide.id)]["noul"]


@pytest.mark.parametrize(
    "title", ["What It Costs", "what it costs", "WHAT IT COSTS!", "  What   it—costs  ", "What it costs."]
)
def test_simulated_finds_the_slide_on_screen_by_title_whatever_its_case_or_punctuation(
    sim: SimulatedJev, title: str
) -> None:
    # "million" and "tokens" are in the talking points of the slide, not in the title or topic given here,
    # so a high answer proves that the deck slide was found.
    assert still(sim, state_of("priced per million tokens", "", title, "")) >= 0.7
    assert still(sim, state_of("priced per million tokens", "", "Some Other Title", "")) <= 0.3


def test_simulated_measures_a_composed_slide_against_the_words_in_the_state(sim: SimulatedJev) -> None:
    title, topic = "The Numbers", "the price of a call; how fast a call is"

    assert still(sim, state_of("so how fast is a call, and what is the price", "", title, topic)) >= 0.7
    assert still(sim, state_of("please ask the room for questions", "", title, topic)) <= 0.3
    assert still(sim, state_of("", "", title, topic)) <= 0.3


def test_simulated_does_not_take_a_composed_slide_for_the_deck_slide_with_its_title(sim: SimulatedJev) -> None:
    # A composed slide may carry a deck slide's title. Its topic differs, and the topic decides.
    composed_topic = "whether the model can do arithmetic"

    assert still(sim, state_of("priced per million tokens", "", "What It Costs", composed_topic)) <= 0.3
    assert still(sim, state_of("can it do arithmetic", "", "What It Costs", composed_topic)) >= 0.7


@pytest.mark.parametrize(
    "on_screen",
    [
        None,
        {},
        {"title": None, "topic": None},
        {"title": "", "topic": ""},
        {"title": 7, "topic": ["a", "b"]},
        "What It Costs",
        3,
    ],
)
def test_simulated_still_on_topic_is_low_when_the_state_does_not_say_what_is_on_screen(
    sim: SimulatedJev, on_screen: Any
) -> None:
    state = {"just_said": "what a call to the model costs", "on_this_slide": "", "on_screen": on_screen}

    assert still(sim, state) <= 0.3


# ====================================================================== SimulatedJev: the two cue questions


def cue(sim: SimulatedJev, name: str, just_said: Any) -> float:
    """The stand-in's answer to one of the two cue questions, for what was just said."""
    return sim.answer(state_of(just_said), {name: NOUL_Q})[name]["noul"]


@pytest.mark.parametrize(
    "just_said",
    [
        "next",
        "Next, the price.",
        "okay moving on",
        "let's look at the price",
        "let’s look at the price",
        "Let us look at the price",
        "and that brings us to the limits",
        "now let's talk about cost",
        "NOW LET’S talk about cost",
        "turning to the three answer types",
        "so on to the next part",
        "and with that we go on to pricing",
        f"next {' '.join([FILLER] * 11)}",
        f"{' '.join([FILLER] * 40)} moving on {' '.join([FILLER] * 10)}",
    ],
)
def test_simulated_handing_off_is_high_on_a_cue_phrase(sim: SimulatedJev, just_said: str) -> None:
    assert cue(sim, keys.HANDING_OFF, just_said) >= 0.7
    assert cue(sim, keys.HANDING_OFF, just_said) == 0.9


@pytest.mark.parametrize(
    "just_said",
    [
        "",
        "what a call to the model costs",
        "the context of the nextdoor annexe",
        "we kept moving and it stayed on",
        "put it onto the table",
        "let them look",
        "bring us the bill now",
        "the price later",
        f"next {' '.join([FILLER] * 12)}",
        f"moving on {' '.join([FILLER] * 11)}",
        f"that brings us to the price {' '.join([FILLER] * 12)}",
    ],
)
def test_simulated_handing_off_is_low_without_a_cue_in_the_last_dozen_words(sim: SimulatedJev, just_said: str) -> None:
    assert cue(sim, keys.HANDING_OFF, just_said) == 0.05


def test_simulated_cue_matching_does_not_see_punctuation(sim: SimulatedJev) -> None:
    # Punctuation is stripped before matching, so "on. To" reads as the cue "on to". Jev would know
    # better. This is the crudeness the stand-in admits to, pinned down so that it is a known one.
    assert cue(sim, keys.HANDING_OFF, "it stays on. To be fair, it is cheap") == 0.9
    assert cue(sim, keys.ONLY_PREVIEWING, "at the. End") == 0.9


@pytest.mark.parametrize(
    "just_said",
    [
        "later",
        "we will get to the price",
        "we'll get to that",
        "we’ll come back to the limits",
        "we will come back to this",
        "more on that in a few minutes",
        "questions at the end please",
        "coming up: the limits",
        "LATER, the price.",
        f"later {' '.join([FILLER] * 23)}",
    ],
)
def test_simulated_only_previewing_is_high_on_a_cue_phrase(sim: SimulatedJev, just_said: str) -> None:
    assert cue(sim, keys.ONLY_PREVIEWING, just_said) == 0.9


@pytest.mark.parametrize(
    "just_said",
    [
        "",
        "what a call to the model costs",
        "the collateral is latent",
        "we will get there",
        "in a few words",
        "at the start",
        "coming along",
        "next, the price",
        f"later {' '.join([FILLER] * 24)}",
        f"we will get to the price {' '.join([FILLER] * 24)}",
    ],
)
def test_simulated_only_previewing_is_low_without_a_cue(sim: SimulatedJev, just_said: str) -> None:
    assert cue(sim, keys.ONLY_PREVIEWING, just_said) == 0.05


def test_simulated_tells_a_hand_off_from_a_preview(sim: SimulatedJev, deck: Deck) -> None:
    hand_off = sim.answer(state_of("next, let's look at what a call to the model costs"), every_question(deck))
    announced = "we will get to what a call to the model costs in a few minutes"
    preview = sim.answer(state_of(announced), every_question(deck))

    assert hand_off[keys.HANDING_OFF]["noul"] >= 0.7 and hand_off[keys.ONLY_PREVIEWING]["noul"] <= 0.3
    assert preview[keys.ONLY_PREVIEWING]["noul"] >= 0.7 and preview[keys.HANDING_OFF]["noul"] <= 0.3
    assert hand_off[keys.started_key("price")]["noul"] >= 0.7


# ====================================================================== SimulatedJev: coverage


def covered(sim: SimulatedJev, point_id: str, on_this_slide: Any, just_said: Any = "") -> dict[str, Any]:
    """The stand-in's Score answer for one talking point, given what was said on its slide."""
    name = keys.covered_key(point_id)
    return dict(sim.answer(state_of(just_said, on_this_slide, "What It Costs"), {name: SCORE_Q})[name])


def test_simulated_coverage_rises_as_a_points_words_are_said(sim: SimulatedJev) -> None:
    sentence = "The price is quoted per million input tokens.".split()
    said_so_far = [" ".join(sentence[:count]) for count in range(len(sentence) + 1)]
    scores = [covered(sim, "price.per_million", said)["score"] for said in said_so_far]

    assert scores == sorted(scores), "saying more of a point never lowers its coverage"
    assert len(set(scores)) >= 5, "each new key word must move the score"
    assert scores[0] <= 0.5 and scores[0] / keys.TOP_LEVEL < 0.375, "nothing said is not covered"
    assert scores[-1] >= 3.5, "the whole point said is covered"
    assert scores[-1] > scores[len(sentence) // 2] > scores[0]


def test_simulated_coverage_levels_move_with_the_share_said(sim: SimulatedJev) -> None:
    none = covered(sim, "price.per_million", "")
    half = covered(sim, "price.per_million", "price per million")
    full = covered(sim, "price.per_million", "the price is quoted per million input tokens")

    def top(answer: Mapping[str, Any]) -> str:
        return max(answer["probabilities"], key=answer["probabilities"].__getitem__)

    assert (top(none), top(half), top(full)) == ("0", "2", "4")
    assert half["score"] == pytest.approx(2.0, abs=0.01)
    for answer in (none, half, full):
        assert_wire_shape("covered", answer, SCORE_Q)
        assert answer["legend"]["0"] == "Not mentioned at all" and answer["legend"]["4"] == keys.SCORE_LEVELS[4]


def test_simulated_coverage_reads_what_was_said_on_this_slide_only(sim: SimulatedJev) -> None:
    words = "the price is quoted per million input tokens"

    assert covered(sim, "price.per_million", "", just_said=words)["score"] <= 0.5
    assert covered(sim, "price.per_million", words, just_said="")["score"] >= 3.5
    other_point = covered(sim, "price.output_free", words)["score"]
    assert other_point < covered(sim, "price.output_free", "output tokens are free")["score"]


def test_simulated_coverage_ignores_order_repeats_case_and_word_forms(sim: SimulatedJev) -> None:
    plain = covered(sim, "price.per_million", "the price is quoted per million input tokens")

    assert covered(sim, "price.per_million", "TOKENS, input! Million per quoted: PRICE") == plain
    assert covered(sim, "price.per_million", "prices quoting per millions inputs token token token") == plain
    once = covered(sim, "price.per_million", "price")["score"]
    assert covered(sim, "price.per_million", "price price price price")["score"] == once


def test_simulated_coverage_uses_the_levels_of_the_question(sim: SimulatedJev) -> None:
    name = keys.covered_key("price.per_million")
    question = {"type": "score", "instructions": "x", "criteria": ["no", "partly", "yes"]}
    state = state_of("", "the price is quoted per million input tokens", "What It Costs")
    answer = sim.answer(state, {name: question})[name]

    assert_wire_shape(name, answer, question)
    assert answer["legend"] == {"0": "no", "1": "partly", "2": "yes"}
    assert 1.5 <= answer["score"] <= 2.0

    one_level = {"type": "score", "instructions": "x", "criteria": ["only"]}
    single = sim.answer(state, {name: one_level})[name]
    assert single["probabilities"] == {"0": 1.0} and single["score"] == 0.0 and single["confidence"] == 1.0


@pytest.mark.parametrize("criteria", [None, [], "abc", 5])
def test_simulated_coverage_falls_back_to_the_five_levels_without_usable_criteria(
    sim: SimulatedJev, criteria: Any
) -> None:
    name = keys.covered_key("price.per_million")
    question = {"type": "score", "instructions": "x", "criteria": criteria}
    answer = sim.answer(state_of("", "per million", "What It Costs"), {name: question})[name]

    assert answer["legend"] == {str(level): text for level, text in enumerate(keys.SCORE_LEVELS)}
    assert list(answer["probabilities"]) == ["0", "1", "2", "3", "4"]


# ====================================================================== SimulatedJev: blocks, layout, headline


def test_simulated_about_is_high_for_the_block_asked_about_and_low_for_the_rest(sim: SimulatedJev, deck: Deck) -> None:
    for block in deck.blocks:
        about = nouls(sim.answer(state_of(block.topic), every_question(deck)), keys.ABOUT)
        assert about[block.id] >= 0.7
        assert max(p for other, p in about.items() if other != block.id) <= 0.3, block.id


def test_simulated_about_can_match_several_blocks_at_once(sim: SimulatedJev, deck: Deck) -> None:
    about = nouls(sim.answer(state_of("what is the price and how fast is a call"), every_question(deck)), keys.ABOUT)

    assert about["b-price"] >= 0.7 and about["b-speed"] >= 0.7
    assert all(about[other] <= 0.3 for other in ("b-limit", "b-maths", "b-count", "b-step"))


def qa(sim: SimulatedJev, deck: Deck, just_said: str) -> dict[str, Any]:
    """Every answer of the stand-in to a question from the room."""
    return dict(sim.answer(state_of(just_said), every_question(deck)))


def test_simulated_layout_takes_the_stat_layout_for_stat_blocks(sim: SimulatedJev, deck: Deck) -> None:
    answers = qa(sim, deck, "what is the price and how fast is a call")

    assert answers[keys.LAYOUT]["choice"] == "numbers"
    assert answers[keys.LAYOUT]["probabilities"] == {"numbers": 0.8, "rows": 0.2}
    assert answers[keys.LAYOUT_FITS]["noul"] == 0.9
    assert answers[keys.HEADLINE]["choice"] == "h-numbers"
    assert answers[keys.HEADLINE]["probabilities"]["h-numbers"] == 0.8
    assert answers[keys.HEADLINE_FITS]["noul"] == 0.9


def test_simulated_layout_takes_the_other_layout_for_other_blocks(sim: SimulatedJev, deck: Deck) -> None:
    caveats = qa(sim, deck, "can the model do arithmetic and can it count")
    mixed = qa(sim, deck, "what is the price of a call and can the model count")

    assert caveats[keys.LAYOUT]["choice"] == "rows"
    assert caveats[keys.LAYOUT]["probabilities"] == {"numbers": 0.2, "rows": 0.8}
    assert caveats[keys.LAYOUT_FITS]["noul"] == 0.9
    assert nouls(mixed, keys.ABOUT)["b-price"] >= 0.7 and nouls(mixed, keys.ABOUT)["b-count"] >= 0.7
    assert mixed[keys.LAYOUT]["choice"] == "rows", "a stat and a caveat together do not fit a layout for stats only"


def test_simulated_layout_and_headline_do_not_fit_when_no_block_matches(sim: SimulatedJev, deck: Deck) -> None:
    for just_said in ("", "elephants juggle purple umbrellas", deck.slide("end").topic):
        answers = qa(sim, deck, just_said)
        assert answers[keys.LAYOUT_FITS]["noul"] == 0.05 and answers[keys.HEADLINE_FITS]["noul"] == 0.05
        assert answers[keys.LAYOUT]["probabilities"] == {"numbers": 0.5, "rows": 0.5}
        assert answers[keys.HEADLINE]["probabilities"] == {"h-numbers": 0.5, "h-careful": 0.5}
        assert answers[keys.LAYOUT]["confidence"] == 0.0


def test_simulated_choice_covers_exactly_the_options_offered_in_any_order(sim: SimulatedJev) -> None:
    state = state_of("what is the price and how fast is a call")
    forward = {"type": "choice", "instructions": "x", "criteria": {"numbers": "figures", "rows": None}}
    backward = {"type": "choice", "instructions": "x", "criteria": {"rows": None, "numbers": "figures"}}
    with_stranger = {"type": "choice", "instructions": "x", "criteria": {"rows": "a", "mystery": "b", "numbers": "c"}}
    only_one = {"type": "choice", "instructions": "x", "criteria": {"rows": "a list"}}

    first = sim.answer(state, {keys.LAYOUT: forward})[keys.LAYOUT]
    second = sim.answer(state, {keys.LAYOUT: backward})[keys.LAYOUT]
    third = sim.answer(state, {keys.LAYOUT: with_stranger})[keys.LAYOUT]
    fourth = sim.answer(state, {keys.LAYOUT: only_one})[keys.LAYOUT]

    assert list(first["probabilities"]) == ["numbers", "rows"] and list(second["probabilities"]) == ["rows", "numbers"]
    assert dict(first["probabilities"]) == dict(second["probabilities"])
    assert first["choice"] == second["choice"] == "numbers"
    assert third["choice"] == "numbers" and third["probabilities"] == {"rows": 0.1, "mystery": 0.1, "numbers": 0.8}
    assert fourth == {"type": "choice", "choice": "rows", "confidence": 1.0, "probabilities": {"rows": 1.0}}
    for question, answer in ((forward, first), (backward, second), (with_stranger, third), (only_one, fourth)):
        assert_wire_shape(keys.LAYOUT, answer, question)


@pytest.mark.parametrize("criteria", [None, {}, [], ["numbers", "rows"], "numbers", {1: "a", 2: "b"}])
def test_simulated_choice_without_named_options_gets_no_answer(sim: SimulatedJev, criteria: Any) -> None:
    question = {"type": "choice", "instructions": "x", "criteria": criteria}
    asked = {keys.LAYOUT: question, keys.HEADLINE: question, keys.LAYOUT_FITS: NOUL_Q}
    answers = sim.answer(state_of("what is the price"), asked)

    assert list(answers) == [keys.LAYOUT_FITS]


def test_simulated_headline_follows_the_words_of_the_question_asked(sim: SimulatedJev) -> None:
    question = {
        "type": "choice",
        "instructions": "x",
        "criteria": {
            "h-careful": "the question asks about weak spots or risks",
            "h-numbers": "the question asks for figures such as price, speed or limits",
        },
    }
    figures = sim.answer(state_of("what is the price and how fast is a call"), {keys.HEADLINE: question})[keys.HEADLINE]
    risks = sim.answer(state_of("what are the risks and the weak spots"), {keys.HEADLINE: question})[keys.HEADLINE]

    assert figures["choice"] == "h-numbers" and figures["probabilities"] == {"h-careful": 0.2, "h-numbers": 0.8}
    assert risks["choice"] == "h-careful" and risks["probabilities"] == {"h-careful": 0.8, "h-numbers": 0.2}


# ====================================================================== SimulatedJev: what it leaves out


def test_simulated_gives_no_answer_to_a_name_it_does_not_understand(sim: SimulatedJev) -> None:
    questions = {
        "mystery": NOUL_Q,
        "": NOUL_Q,
        "started": NOUL_Q,
        "started__": NOUL_Q,
        "started__nope": NOUL_Q,
        "STARTED__price": NOUL_Q,
        "started_price": NOUL_Q,
        " started__price": NOUL_Q,
        "covered__nope": SCORE_Q,
        "covered__price": SCORE_Q,
        "about__nope": NOUL_Q,
        "about__price": NOUL_Q,
        "still_on_topic ": NOUL_Q,
        keys.started_key("price"): NOUL_Q,
    }
    answers = sim.answer(state_of("what a call to the model costs"), questions)

    assert list(answers) == [keys.started_key("price")]


def test_simulated_gives_no_answer_when_the_question_type_does_not_fit_its_name(sim: SimulatedJev, deck: Deck) -> None:
    layout_question = every_question(deck)[keys.LAYOUT]
    questions = {
        keys.STILL_ON_TOPIC: SCORE_Q,
        keys.HANDING_OFF: layout_question,
        keys.started_key("price"): SCORE_Q,
        keys.covered_key("price.per_million"): NOUL_Q,
        keys.about_key("b-price"): SCORE_Q,
        keys.LAYOUT: NOUL_Q,
        keys.LAYOUT_FITS: layout_question,
        keys.HEADLINE: {"instructions": "no type at all"},
        keys.ONLY_PREVIEWING: "not a question",
        keys.HEADLINE_FITS: None,
    }

    assert sim.answer(state_of("what a call to the model costs"), questions) == {}


@pytest.mark.parametrize("questions", [{}, None, [], "started__price", 5])
async def test_simulated_with_nothing_to_answer_answers_nothing(sim: SimulatedJev, questions: Any) -> None:
    assert sim.answer(state_of("what a call to the model costs"), questions) == {}
    result = await sim.ask(state_of("what a call to the model costs"), questions, timeout=1.0)
    assert result.answers == {} and result.simulated is True


@pytest.mark.parametrize(
    "state",
    [
        {},
        None,
        "just text",
        [],
        {"just_said": None, "on_this_slide": None, "on_screen": None},
        {"just_said": 5, "on_this_slide": {"a": 1}, "on_screen": []},
        {"just_said": ["what a call", "to the model costs"], "on_this_slide": ("per", "million")},
        {"unknown": "field"},
    ],
)
def test_simulated_reads_any_state_without_raising(sim: SimulatedJev, deck: Deck, state: Any) -> None:
    questions = every_question(deck)
    answers = sim.answer(state, questions)

    assert list(answers) == list(questions)
    for name, answer in answers.items():
        assert_wire_shape(name, answer, questions[name])
    if isinstance(state, dict) and isinstance(state.get("just_said"), list):
        assert answers[keys.started_key("price")]["noul"] >= 0.7, "a list of texts is read as one text"
    else:
        assert answers[keys.started_key("price")]["noul"] <= 0.3
        assert answers[keys.HANDING_OFF]["noul"] == 0.05


def test_simulated_on_an_empty_deck_still_answers_the_questions_without_a_subject() -> None:
    sim = SimulatedJev(Deck(slides=()))
    questions = {
        keys.STILL_ON_TOPIC: NOUL_Q,
        keys.HANDING_OFF: NOUL_Q,
        keys.ONLY_PREVIEWING: NOUL_Q,
        keys.started_key("price"): NOUL_Q,
        keys.covered_key("price.per_million"): SCORE_Q,
        keys.about_key("b-price"): NOUL_Q,
        keys.LAYOUT: {"type": "choice", "instructions": "x", "criteria": {"numbers": "a", "rows": "b"}},
        keys.LAYOUT_FITS: NOUL_Q,
    }
    answers = sim.answer(state_of("next, what a call costs", "", "What It Costs", "what a call costs"), questions)

    assert list(answers) == [keys.STILL_ON_TOPIC, keys.HANDING_OFF, keys.ONLY_PREVIEWING, keys.LAYOUT, keys.LAYOUT_FITS]
    assert answers[keys.HANDING_OFF]["noul"] == 0.9
    assert answers[keys.STILL_ON_TOPIC]["noul"] >= 0.7, "with no deck the state's own words describe the slide"
    assert answers[keys.LAYOUT]["probabilities"] == {"numbers": 0.5, "rows": 0.5}
    assert answers[keys.LAYOUT_FITS]["noul"] == 0.05


def test_simulated_copes_with_slides_and_blocks_that_have_no_words() -> None:
    from director.types import Block, Slide, TalkingPoint

    deck = Deck(
        slides=(
            Slide("blank", 0, "", "A", "", (TalkingPoint("blank.p", ""),)),
            Slide("stops", 1, "The", "A", "this and that", (TalkingPoint("stops.p", "it is what it is"),)),
            Slide("real", 2, "Harbour", "A", "the harbour at dawn"),
        ),
        blocks=(Block("b-blank", "stat", "", "", ""), Block("b-real", "stat", "the harbour at dawn", "Dawn", "6 am")),
    )
    sim = SimulatedJev(deck)
    questions = every_question(deck)
    for just_said in ("", "this and that", "the harbour at dawn"):
        answers = sim.answer(state_of(just_said, just_said, "", ""), questions)
        assert list(answers) == list(questions)
        for name, answer in answers.items():
            assert_wire_shape(name, answer, questions[name])
        assert answers[keys.started_key("blank")]["noul"] <= 0.3 and answers[keys.started_key("stops")]["noul"] <= 0.3
        assert answers[keys.about_key("b-blank")]["noul"] <= 0.3
        assert answers[keys.STILL_ON_TOPIC]["noul"] <= 0.3, "an empty title on screen is not the slide without a title"
        assert answers[keys.covered_key("blank.p")]["score"] <= 0.5
        assert answers[keys.covered_key("stops.p")]["score"] <= 0.5
    assert sim.answer(state_of("the harbour at dawn"), questions)[keys.started_key("real")]["noul"] >= 0.7


def test_simulated_uses_the_first_of_two_slides_with_one_id_as_the_deck_does() -> None:
    from director.types import Slide

    deck = Deck(
        slides=(
            Slide("twin", 0, "First", "A", "the harbour at dawn"),
            Slide("twin", 1, "Second", "A", "the mountain at dusk"),
            Slide("other", 2, "Third", "A", "the forest in the rain"),
        )
    )
    sim = SimulatedJev(deck)
    questions = {keys.started_key("twin"): NOUL_Q, keys.started_key("other"): NOUL_Q}

    assert deck.slide("twin").title == "First"
    assert sim.answer(state_of("the harbour at dawn"), questions)[keys.started_key("twin")]["noul"] >= 0.7
    assert sim.answer(state_of("the mountain at dusk"), questions)[keys.started_key("twin")]["noul"] <= 0.3


def test_simulated_matches_words_in_other_scripts_and_forms() -> None:
    from director.types import Slide, TalkingPoint

    point = TalkingPoint("cafe.p", "Der Café kostet fünf Euro.")
    deck = Deck(
        slides=(
            Slide("cafe", 0, "Café Größe", "A", "the naïve café", (point,)),
            Slide("jp", 1, "日本語", "A", "トークン 価格 モデル"),
            Slide("plain", 2, "Plain", "A", "ordinary harbour words"),
        )
    )
    sim = SimulatedJev(deck)
    questions = every_question(deck)

    def started(just_said: str) -> dict[str, float]:
        return nouls(sim.answer(state_of(just_said), questions), keys.STARTED)

    composed, decomposed = started("the naïve café"), started("THE NAÏVE CAFÉ")
    assert composed["cafe"] >= 0.7 and composed["jp"] <= 0.3 and composed["plain"] <= 0.3
    assert decomposed == composed, "the same letters written with combining accents are the same words"
    assert started("ｃａｆé ｎａïｖｅ") == composed, "full-width letters are the same words too"
    japanese = started("トークン 価格 モデル")
    assert japanese["jp"] >= 0.7 and japanese["cafe"] <= 0.3
    assert started("cafe naive")["cafe"] <= 0.3, "a word without its accent is another word: crude, and known"
    name = keys.covered_key("cafe.p")
    said = sim.answer(state_of("", "der café kostet fünf euro", "Café Größe"), {name: SCORE_Q})[name]
    assert said["score"] >= 3.5
    assert still(sim, state_of("the naïve café", "", "CAFÉ GRÖSSE", "")) >= 0.7, "ß and SS fold to the same title"


# ====================================================================== SimulatedJev: the same in, the same out


async def test_simulated_is_deterministic(deck: Deck) -> None:
    questions = every_question(deck)
    state = state_of(
        "next, what is the price and how fast is a call, we will get to arithmetic later",
        "the price is quoted per million input tokens and output is free",
        "What It Costs",
        "what a call to the model costs",
    )
    kept_state, kept_questions = json.dumps(state), json.dumps(questions)
    first_client, second_client = SimulatedJev(deck), SimulatedJev(make_deck())

    first = await first_client.ask(state, questions, timeout=1.0)
    again = await first_client.ask(state, questions, timeout=1.0)
    other = await second_client.ask(json.loads(kept_state), json.loads(kept_questions), timeout=1.0)

    assert first == again == other
    in_order = [json.dumps(result.answers) for result in (first, again, other)]
    assert in_order[0] == in_order[1] == in_order[2], "the order of the answers is the same too"
    assert json.dumps(state) == kept_state, "the state must not be changed by asking"
    assert json.dumps(questions) == kept_questions, "the questions must not be changed by asking"
    assert first.answers[keys.started_key("price")]["noul"] > 0.1, "the check must run on answers that carry evidence"


def test_simulated_answer_to_one_question_does_not_depend_on_the_others(sim: SimulatedJev, deck: Deck) -> None:
    questions = every_question(deck)
    state = state_of("what is the price and how fast is a call", "per million tokens", "What It Costs")
    together = sim.answer(state, questions)
    backwards = sim.answer(state, dict(reversed(list(questions.items()))))

    assert list(backwards) == list(reversed(list(questions)))
    assert dict(backwards) == dict(together)
    for name, question in questions.items():
        assert sim.answer(state, {name: question}) == {name: together[name]}


def test_simulated_gives_the_same_answers_in_another_process_with_another_hash_seed(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    just_said = "next, what is the price and how fast is a call and can it count"
    script = tmp_path / "ask_once.py"
    script.write_text(
        "import json\n"
        "from director.jev import SimulatedJev\n"
        "from tests.helpers import make_deck\n"
        "from tests.unit.test_jev import every_question, state_of\n"
        "deck = make_deck()\n"
        f"state = state_of({just_said!r}, 'price per million', 'What It Costs')\n"
        "print(json.dumps(SimulatedJev(deck).answer(state, every_question(deck))))\n",
        encoding="utf-8",
    )
    outputs = []
    for seed in ("1", "2", "31337"):
        # Only what the child needs: no API key from this process can reach it.
        env = {"PYTHONHASHSEED": seed, "PYTHONPATH": str(REPO), "PATH": os.environ.get("PATH", "")}
        command = [sys.executable, str(script)]
        done = subprocess.run(command, capture_output=True, text=True, env=env, cwd=REPO, timeout=60)
        assert done.returncode == 0, done.stderr[-2000:]
        outputs.append(done.stdout)

    deck = make_deck()
    state = state_of(just_said, "price per million", "What It Costs")
    here = json.dumps(SimulatedJev(deck).answer(state, every_question(deck))) + "\n"
    assert outputs == [here, here, here]
    assert len(json.loads(here)) == len(every_question(deck))


# ====================================================================== SimulatedJev: waiting, closing, bad timeouts


async def test_simulated_waits_for_its_latency_and_reports_it(deck: Deck) -> None:
    sim = SimulatedJev(deck, latency_ms=60.0)
    began = time.perf_counter()
    result = await sim.ask(state_of("next"), {keys.HANDING_OFF: NOUL_Q}, timeout=2.0)
    took = time.perf_counter() - began

    assert 0.055 <= took < 1.0
    assert result.latency_ms == 60.0
    assert result.answers == {keys.HANDING_OFF: {"type": "noul", "noul": 0.9}}


@pytest.mark.parametrize("latency_ms", [0.0, -5.0, float("nan"), -float("inf")])
async def test_simulated_without_a_latency_answers_at_once(deck: Deck, latency_ms: float) -> None:
    sim = SimulatedJev(deck, latency_ms=latency_ms)
    began = time.perf_counter()
    result = await sim.ask(state_of("next"), {keys.HANDING_OFF: NOUL_Q}, timeout=2.0)

    assert time.perf_counter() - began < 0.5
    assert sim.latency_ms == 0.0 and result.latency_ms == 0.0


async def test_simulated_default_latency_is_zero(deck: Deck) -> None:
    assert SimulatedJev(deck).latency_ms == 0.0


async def test_simulated_latency_exactly_at_the_timeout_still_answers(deck: Deck) -> None:
    sim = SimulatedJev(deck, latency_ms=50.0)
    result = await sim.ask(state_of("next"), {keys.HANDING_OFF: NOUL_Q}, timeout=0.05)

    assert result.answers[keys.HANDING_OFF]["noul"] == 0.9


@pytest.mark.parametrize("latency_ms", [51.0, 5_000.0, float("inf")])
async def test_simulated_latency_beyond_the_timeout_is_a_timeout(deck: Deck, latency_ms: float) -> None:
    sim = SimulatedJev(deck, latency_ms=latency_ms)
    began = time.perf_counter()
    error = await failure_of(sim, timeout=0.05)
    took = time.perf_counter() - began

    assert error.kind == "timeout"
    assert error.backoff_s == 0.0
    assert 0.045 <= took < 1.0, "it gives up when the time allowed has passed, not later"
    assert "simulated" in str(error)
    assert "—" not in str(error) and str(error).endswith(".")


async def test_simulated_cancellation_passes_through(deck: Deck) -> None:
    sim = SimulatedJev(deck, latency_ms=30_000.0)
    task = asyncio.ensure_future(sim.ask(state_of("next"), {keys.HANDING_OFF: NOUL_Q}, timeout=60.0))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize(
    ("timeout", "kind"),
    [
        (0, "timeout"),
        (-1.0, "timeout"),
        (float("nan"), "error"),
        (float("inf"), "error"),
        (None, "error"),
        ("2", "error"),
    ],
)
async def test_simulated_refuses_a_timeout_the_real_client_would_refuse(deck: Deck, timeout: Any, kind: str) -> None:
    sim = SimulatedJev(deck)
    with pytest.raises(JevError) as caught:
        await sim.ask(state_of("next"), {keys.HANDING_OFF: NOUL_Q}, timeout=timeout)

    assert caught.value.kind == kind


async def test_simulated_aclose_twice_and_ask_after_close(sim: SimulatedJev) -> None:
    await sim.aclose()
    await sim.aclose()
    error = await failure_of(sim)

    assert error.kind == "error"
    assert "closed" in str(error) and "simulated" in str(error)


# ====================================================================== SimulatedJev: any text at all

try:
    from hypothesis import given, settings as hypothesis_settings
    from hypothesis import strategies as st
except ImportError:  # pragma: no cover - hypothesis is a development dependency
    given = None  # type: ignore[assignment]

if given is not None:
    _DECK = make_deck()
    _SIM = SimulatedJev(_DECK)
    _QUESTIONS = every_question(_DECK)
    _DECK_WORDS = sorted(
        {word for slide in _DECK.slides for word in f"{slide.title} {slide.topic}".split()}
        | {"next", "later", "moving", "on", "to", "we", "will", "get", "price", "fast", "count", "arithmetic"}
        | {"😀", "naïve"}
    )
    _TEXT = st.one_of(
        st.text(max_size=200),
        st.lists(st.sampled_from(_DECK_WORDS), max_size=60).map(" ".join),
    )

    @hypothesis_settings(max_examples=150, deadline=None)
    @given(just_said=_TEXT, on_this_slide=_TEXT, title=_TEXT, topic=_TEXT)
    def test_simulated_any_text_gives_well_formed_and_repeatable_answers(
        just_said: str, on_this_slide: str, title: str, topic: str
    ) -> None:
        state = state_of(just_said, on_this_slide, title, topic)
        answers = _SIM.answer(state, _QUESTIONS)

        assert list(answers) == list(_QUESTIONS)
        for name, answer in answers.items():
            assert_wire_shape(name, answer, _QUESTIONS[name])
        assert _SIM.answer(state, _QUESTIONS) == answers
        assert SimulatedJev(_DECK).answer(state, _QUESTIONS) == answers

    @hypothesis_settings(max_examples=100, deadline=None)
    @given(words=st.lists(st.sampled_from(_DECK_WORDS), max_size=40), extra=st.sampled_from(_DECK_WORDS))
    def test_simulated_saying_one_more_word_never_lowers_coverage(words: list[str], extra: str) -> None:
        questions = {name: question for name, question in _QUESTIONS.items() if name.startswith(keys.COVERED)}
        before = _SIM.answer(state_of("", " ".join(words)), questions)
        after = _SIM.answer(state_of("", " ".join(words + [extra])), questions)

        assert len(before) == len(questions) > 0
        for name in questions:
            assert after[name]["score"] >= before[name]["score"]


# ====================================================================== SimulatedJev: the real deck


@pytest.fixture(scope="module")
def real_deck() -> Deck:
    """The deck of the talk itself. Skips when its content file or its loader is not there yet."""
    if not (REPO / "deck" / "talk.json").is_file():
        pytest.skip("deck/talk.json is not written yet")
    deck_module = pytest.importorskip("director.deck")
    try:
        return deck_module.load_deck(REPO / "deck")
    except deck_module.DeckError as problem:
        pytest.skip(f"the real deck does not load yet, and its own tests say why: {str(problem)[:200]}")


def test_real_deck_each_slides_own_topic_starts_that_slide(real_deck: Deck) -> None:
    from director.jev import _key_words

    sim = SimulatedJev(real_deck)
    questions = {keys.started_key(slide.id): NOUL_Q for slide in real_deck.slides}
    checked = 0
    for slide in real_deck.slides:
        topic_words = set(_key_words(slide.topic))
        if not topic_words:
            continue
        started = nouls(sim.answer(state_of(slide.topic), questions), keys.STARTED)
        assert started[slide.id] >= 0.7, f"{slide.id}: {slide.topic!r}"
        assert started[slide.id] == max(started.values()), f"{slide.id} must lead for its own topic"
        for other in real_deck.slides:
            words = set(_key_words(f"{other.title} {other.topic} {' '.join(point.text for point in other.points)}"))
            if other.id != slide.id and not words & topic_words:
                assert started[other.id] <= 0.3, f"{other.id} shares no word with the topic of {slide.id}"
        checked += 1
    assert checked >= len(real_deck.slides) // 2, "most slides of the real deck must have a topic to check"


def test_real_deck_most_slides_stand_alone_for_their_own_topic(real_deck: Deck) -> None:
    sim = SimulatedJev(real_deck)
    questions = {keys.started_key(slide.id): NOUL_Q for slide in real_deck.slides}
    crowded = []
    for slide in real_deck.slides:
        started = nouls(sim.answer(state_of(slide.topic), questions), keys.STARTED)
        if started[slide.id] >= 0.7 and any(p > 0.3 for other, p in started.items() if other != slide.id):
            crowded.append(slide.id)

    # Word matching cannot tell two slides apart when they use the same words. That may happen for
    # a few slides of a talk that returns to its themes, and must not be the rule.
    assert len(crowded) <= len(real_deck.slides) // 4, f"too many slides are matched together with another: {crowded}"


def test_real_deck_cues_coverage_and_wire_format(real_deck: Deck) -> None:
    sim = SimulatedJev(real_deck)
    questions = every_question(real_deck)
    with_points = [slide for slide in real_deck.slides if slide.points]
    assert with_points, "the real deck must have talking points"
    slide = with_points[0]
    point = slide.points[0]

    quiet = sim.answer(state_of("", "", slide.title, slide.topic), questions)
    # A topic of the real deck can be longer than a dozen words, so the cue is put where it is heard last.
    spoken = sim.answer(state_of(f"{slide.topic}, moving on", point.text, slide.title, slide.topic), questions)
    preview = sim.answer(state_of(f"we will get to {slide.topic} later", "", slide.title, slide.topic), questions)

    assert list(spoken) == list(questions)
    for name, answer in spoken.items():
        assert_wire_shape(name, answer, questions[name])
    assert quiet[keys.HANDING_OFF]["noul"] <= 0.3 and spoken[keys.HANDING_OFF]["noul"] >= 0.7
    assert quiet[keys.ONLY_PREVIEWING]["noul"] <= 0.3 and preview[keys.ONLY_PREVIEWING]["noul"] >= 0.7
    name = keys.covered_key(point.id)
    first_half = " ".join(point.text.split()[: len(point.text.split()) // 2])
    half = sim.answer(state_of("", first_half, slide.title), questions)
    assert quiet[name]["score"] <= half[name]["score"] <= spoken[name]["score"]
    assert spoken[name]["score"] >= 3.5 > 0.5 >= quiet[name]["score"]
    assert sim.answer(state_of(f"{slide.topic}, moving on", point.text, slide.title, slide.topic), questions) == spoken


def test_real_deck_answers_are_read_by_the_question_module(real_deck: Deck) -> None:
    questions_module = pytest.importorskip("director.questions")
    sim = SimulatedJev(real_deck)
    listening = [slide for slide in real_deck.slides if slide.listen]
    on_screen = listening[0]
    for mode in ("talk", "qa"):
        questions = questions_module.build_questions(
            deck=real_deck, on_screen=on_screen.id, mode=mode, covered=(), tick=1
        )
        state = questions_module.build_state(
            just_said=listening[-1].topic, on_this_slide=on_screen.topic, title=on_screen.title, topic=on_screen.topic
        )
        answers = sim.answer(state, questions)
        assert list(answers) == list(questions), mode
        read = questions_module.read_answers(answers)
        assert read.still_on_topic is not None
        assert len(read.started) == sum(1 for name in questions if name.startswith(keys.STARTED)) > 0
        assert len(read.blocks) == sum(1 for name in questions if name.startswith(keys.ABOUT))
        assert read.started[listening[-1].id] >= 0.7


# ====================================================================== make_client


def test_make_client_gives_the_real_client_when_the_environment_has_a_key(deck: Deck) -> None:
    settings = make_settings(jev={"model": "jev-rehearsal"})
    client = make_client(deck, settings, env={"TYPESAFE_API_KEY": TEST_KEY})

    assert isinstance(client, SdkJev)
    assert client.simulated is False
    assert client.model == "jev-rehearsal"
    assert client.base_url == "https://api.typesafe.ai"


def test_make_client_takes_the_base_url_from_the_environment_given(deck: Deck, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TYPESAFE_BASE_URL", "http://wrong.example")
    env = {"TYPESAFE_API_KEY": TEST_KEY, "TYPESAFE_BASE_URL": " http://jev.test:9000 "}
    client = make_client(deck, make_settings(), env=env)
    without = make_client(deck, make_settings(), env={"TYPESAFE_API_KEY": TEST_KEY, "TYPESAFE_BASE_URL": "  "})

    assert isinstance(client, SdkJev) and client.base_url == "http://jev.test:9000"
    assert client.model == "jev-latest"
    assert isinstance(without, SdkJev) and without.base_url == "https://api.typesafe.ai", (
        "the process environment must not be read when another one is given"
    )


async def test_make_client_real_client_talks_to_the_address_and_model_it_was_given(deck: Deck) -> None:
    env = {"TYPESAFE_API_KEY": TEST_KEY, "TYPESAFE_BASE_URL": "http://jev.test:9000"}
    client = make_client(deck, make_settings(jev={"model": "jev-rehearsal"}), env=env)
    assert isinstance(client, SdkJev)
    wire = Wire()
    client._client._http_client._transport = httpx2.MockTransport(wire)  # noqa: SLF001 - keep the test offline
    await client.ask(STATE, QUESTIONS, timeout=2.0)
    await client.aclose()

    assert str(wire.requests[0].url) == "http://jev.test:9000/v1/systemone"
    assert wire.requests[0].headers["authorization"] == f"Bearer {TEST_KEY}"
    assert wire.bodies[0]["model"] == "jev-rehearsal"


@pytest.mark.parametrize(
    "env", [{}, {"TYPESAFE_API_KEY": ""}, {"TYPESAFE_API_KEY": "   \n"}, {"TYPESAFE_BASE_URL": "http://jev.test"}]
)
def test_make_client_gives_the_stand_in_without_a_key(
    deck: Deck, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TYPESAFE_API_KEY", TEST_KEY)  # must be ignored: an explicit environment was given
    client = make_client(deck, make_settings(), env=env)

    assert isinstance(client, SimulatedJev)
    assert client.simulated is True
    assert client.deck is deck


def test_make_client_gives_the_stand_in_when_simulation_is_asked_for_even_with_a_key(deck: Deck) -> None:
    client = make_client(deck, make_settings(), simulate=True, env={"TYPESAFE_API_KEY": TEST_KEY})

    assert isinstance(client, SimulatedJev) and client.simulated is True


def test_make_client_reads_the_process_environment_by_default(deck: Deck, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_BASE_URL", raising=False)
    assert isinstance(make_client(deck, make_settings()), SimulatedJev)

    monkeypatch.setenv("TYPESAFE_API_KEY", TEST_KEY)
    live = make_client(deck, make_settings())
    assert isinstance(live, SdkJev) and live.base_url == "https://api.typesafe.ai"
    assert isinstance(make_client(deck, make_settings(), simulate=True), SimulatedJev)


def test_make_client_with_an_unusable_key_fails_and_does_not_fall_back_or_show_the_key(deck: Deck) -> None:
    with pytest.raises(JevError) as caught:
        make_client(deck, make_settings(), env={"TYPESAFE_API_KEY": "two words"})

    assert caught.value.kind == "auth"
    assert "two words" not in str(caught.value)


def test_make_client_never_logs_the_key(deck: Deck, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    make_client(deck, make_settings(), env={"TYPESAFE_API_KEY": TEST_KEY})
    make_client(deck, make_settings(), env={})

    assert any("simulated" in record.getMessage() for record in caplog.records)
    assert any("live" in record.getMessage() for record in caplog.records)
    assert TEST_KEY not in caplog.text


async def test_both_clients_keep_the_promise_of_the_protocol(deck: Deck) -> None:
    for client in (SimulatedJev(deck), sdk_jev(Wire())):
        assert isinstance(client.simulated, bool)
        result = await client.ask(STATE, QUESTIONS, timeout=2.0)
        assert isinstance(result, JevResult)
        assert result.simulated is client.simulated
        assert (result.model == "simulated") is client.simulated
        assert await client.aclose() is None
