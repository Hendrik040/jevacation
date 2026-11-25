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

QUESTIONS: dict[str, dict[str, Any]] = {keys.STILL_ON_TOPIC: NOUL, keys.LAYOUT: CHOICE, "covered__price.per_million": SCORE}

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
        {"just_said": "naïve café, 日本語 and 😀 “quotes”", "on_this_slide": "", "on_screen": {"title": "Ünï", "topic": ""}}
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
    reply = dict(WIRE_OK, answers={keys.STILL_ON_TOPIC: WIRE_ANSWERS[keys.STILL_ON_TOPIC], "stowaway": {"type": "noul", "noul": 1.0}})
    client = sdk_jev(Wire(httpx2.Response(200, json=reply)))
    result = await client.ask(STATE, QUESTIONS, timeout=2.0)
    await client.aclose()

    assert dict(result.answers) == {keys.STILL_ON_TOPIC: {"type": "noul", "noul": 0.93}}


async def test_sdk_leaves_out_an_answer_of_another_type_than_its_question() -> None:
    answers = dict(WIRE_ANSWERS)
    answers[keys.LAYOUT] = {"type": "noul", "noul": 0.99}
    client = sdk_jev(Wire(httpx2.Response(200, json=dict(WIRE_OK, answers=answers))))
    try:
        result = await client.ask(STATE, QUESTIONS, timeout=2.0)
    except JevError as error:
        # The SDK may refuse the whole reply itself. Either way a Noul never arrives under a Choice's name.
        assert error.kind == "bad_response"
    else:
        assert keys.LAYOUT not in result.answers
        assert result.answers[keys.STILL_ON_TOPIC] == WIRE_ANSWERS[keys.STILL_ON_TOPIC]
    finally:
        await client.aclose()


async def test_sdk_reports_no_token_count_when_usage_is_missing() -> None:
    reply = {"model": "jev-1.13.0", "answers": WIRE_ANSWERS}
    client = sdk_jev(Wire(httpx2.Response(200, json=reply)))
    try:
        result = await client.ask(STATE, QUESTIONS, timeout=2.0)
    except JevError as error:
        assert error.kind == "bad_response"  # the SDK is allowed to insist on usage
    else:
        assert result.input_tokens is None
        assert result.answers == WIRE_ANSWERS
    finally:
        await client.aclose()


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
async def test_sdk_rate_limit_backoff_follows_retry_after_within_limits(headers: dict[str, str], backoff_s: float) -> None:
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
        httpx2.Response(200, content=b'{"model": "jev-1.13.0", "answers": {"still_on_topic": {"type": "noul", "noul": 0.9'),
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
    ],
    ids=[
        "html", "empty", "cut-off", "a-list", "a-string", "no-answers", "answers-a-list", "noul-without-value",
        "noul-not-a-number", "unknown-type", "answer-not-an-object", "answers-empty", "only-unasked-answers",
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
    [{}, {"q": {"instructions": "no type"}}, {"q": "just text"}, {"q": {"type": "choice", "instructions": "no options"}}],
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
    [(0, "timeout"), (0.0, "timeout"), (-1.0, "timeout"), (float("nan"), "error"), (float("inf"), "error"), (None, "error"),
     ("2", "error"), (True, "error")],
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

    client = sdk_jev(Wire(hang))
    task = asyncio.ensure_future(client.ask(STATE, QUESTIONS, timeout=5.0))
    await asyncio.wait_for(reached.wait(), 2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()

    # The client is still usable: the loop is cancelled on pause and asks again later.
    client._client._http_client._transport = httpx2.MockTransport(Wire())  # noqa: SLF001 - swap the wire, nothing else
    result = await client.ask(STATE, QUESTIONS, timeout=2.0)
    await client.aclose()
    assert result.answers == WIRE_ANSWERS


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
    logging.getLogger("typesafe_sdk").setLevel(logging.DEBUG)
    try:
        for reply in (httpx2.Response(200, json=WIRE_OK), httpx2.Response(401, json={"detail": "bad key"})):
            client = sdk_jev(Wire(reply))
            try:
                await client.ask(STATE, QUESTIONS, timeout=2.0)
            except JevError as error:
                logging.getLogger("director.test").exception("failed: %s", error)
            await client.aclose()
    finally:
        logging.getLogger("typesafe_sdk").setLevel(logging.NOTSET)

    assert caplog.records, "the test must have captured something to look through"
    assert TEST_KEY not in caplog.text
    assert TEST_KEY not in repr(client) and TEST_KEY not in str(vars(client))
