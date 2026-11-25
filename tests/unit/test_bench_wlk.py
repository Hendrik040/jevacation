"""Tests of director/bench/wlk.py: the WhisperLiveKit conversion and client.

The conversion tests run the scenarios of tests/e2e/stt_core.mjs and tests/e2e/stt_whisper.mjs, so
that the page and the Python client are known to make the same events from the same updates. The
client tests use a fake WhisperLiveKit server written with aiohttp on localhost, which follows what
WhisperLiveKit 0.2.28 does (see the module docstring of director/bench/wlk.py).
"""

from __future__ import annotations

import asyncio
import copy
import math
import time
from array import array
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer

from director.bench.audio import Audio
from director.bench.wlk import (
    CONTEXT_LIMIT,
    FRAME_BYTES,
    NO_PHRASE_HINTS,
    NO_WORDS_YET,
    SERVER_COMMAND,
    UpdateTracker,
    WlkError,
    clean_phrases,
    committed_words,
    context_string,
    frames_of,
    stream,
    whisper_language,
    whisper_url,
)

WAIT = 10.0
"""The longest any single wait in these tests may take."""


def update(lines: list[Any], buffer: str = "", status: str = "active_transcription", **extra: Any) -> dict[str, Any]:
    """A full-mode update the way WhisperLiveKit sends it."""
    return {
        "status": status,
        "lines": [
            {"speaker": 1, "text": line, "start": "0:00:00", "end": "0:00:01"} if isinstance(line, str) else line
            for line in lines
        ],
        "buffer_transcription": buffer,
        "buffer_diarization": "",
        **extra,
    }


SILENCE = {"speaker": -2, "text": "", "start": "0:00:01", "end": "0:00:06"}


def run_updates(updates: list[Any], tracker: UpdateTracker | None = None) -> list[dict[str, Any]]:
    tracker = tracker or UpdateTracker()
    return [event for message in updates for event in tracker.update(message)]


def E(text: str, final: bool, utterance: int) -> dict[str, Any]:  # noqa: N802 - reads like the JavaScript tests
    return {"text": text, "final": final, "utterance": utterance}


# ======================================================================= conversion (stt_core.mjs)


def test_a_line_that_grows_sends_only_the_new_words() -> None:
    events = run_updates([update(["Hello"]), update(["Hello world"]), update(["Hello world, how are you?"])])
    assert events == [E("Hello", True, 1), E("world", True, 2), E("how are you?", True, 3)]


def test_new_lines_are_joined_with_a_space() -> None:
    events = run_updates(
        [update(["One two."]), update(["One two.", "Three four."]), update(["One two.", "Three four.", "Five."])]
    )
    assert [e["text"] for e in events] == ["One two.", "Three four.", "Five."]
    assert [e["utterance"] for e in events] == [1, 2, 3]
    assert all(e["final"] for e in events)


def test_the_buffer_is_an_interim_for_the_next_number() -> None:
    events = run_updates(
        [
            update([], "Hello wor"),
            update([], "Hello world how"),
            update(["Hello world"], "how are"),
            update(["Hello world how are you"], ""),
        ]
    )
    assert events == [
        E("Hello wor", False, 1),
        E("Hello world how", False, 1),
        E("Hello world", True, 1),
        E("how are", False, 2),
        E("how are you", True, 2),
    ]


def test_silence_lines_and_lines_without_text_are_skipped() -> None:
    events = run_updates(
        [
            update(["Before the pause."]),
            update(["Before the pause.", SILENCE]),
            update(
                ["Before the pause.", SILENCE, {"speaker": 1, "text": None}, {"speaker": 1, "text": "   "}, "After it."]
            ),
            update([{"speaker": -2, "text": "never spoken"}]),
        ]
    )
    assert events == [E("Before the pause.", True, 1), E("After it.", True, 2)]


def test_a_buffer_that_empties_withdraws_the_guess_once() -> None:
    events = run_updates([update([], "maybe"), update([], ""), update([], ""), update([], "again")])
    assert events == [E("maybe", False, 1), E("", False, 1), E("again", False, 1)]


def test_an_empty_buffer_on_the_first_update_sends_nothing() -> None:
    assert run_updates([update([], ""), update([], "   ")]) == []


def test_the_same_update_repeated_sends_nothing_new() -> None:
    one = update(["Hello world"], "and then")
    assert run_updates([one, one, one, copy.deepcopy(one)]) == [E("Hello world", True, 1), E("and then", False, 2)]


def test_an_unchanged_buffer_is_sent_again_after_a_final() -> None:
    assert run_updates([update([], "so"), update(["first"], "so")]) == [
        E("so", False, 1),
        E("first", True, 1),
        E("so", False, 2),
    ]


def test_a_rewritten_prefix_sends_only_what_follows_the_common_run() -> None:
    events = run_updates([update(["the cat sat on the mat"]), update(["the cat sat in the hat today"])])
    assert events == [E("the cat sat on the mat", True, 1), E("in the hat today", True, 2)]


def test_a_completely_different_transcript_is_sent_whole() -> None:
    events = run_updates([update(["alpha beta"]), update(["gamma delta"])])
    assert [(e["text"], e["final"], e["utterance"]) for e in events] == [
        ("alpha beta", True, 1),
        ("gamma delta", True, 2),
    ]


def test_punctuation_or_a_capital_is_not_a_new_word() -> None:
    events = run_updates([update(["hello world"]), update(["Hello, world. How are you?"])])
    assert events == [E("hello world", True, 1), E("How are you?", True, 2)]


def test_words_dropped_from_the_end_are_not_said_twice() -> None:
    events = run_updates([update(["one two three"]), update(["one two"]), update(["one two three four"])])
    assert [e["text"] for e in events] == ["one two three", "four"]


def test_words_are_compared_whole() -> None:
    events = run_updates([update(["we test"]), update(["we tested it"])])
    assert [e["text"] for e in events] == ["we test", "tested it"]


def test_line_breaks_and_repeated_spaces_never_reach_an_event() -> None:
    assert run_updates([update(["  Hello \n world  "], "  and\tthen  ")]) == [
        E("Hello world", True, 1),
        E("and then", False, 2),
    ]


def test_unicode_text_is_kept() -> None:
    events = run_updates([update(["Größe naïve 日本語 👍"]), update(["Größe naïve 日本語 👍 café"])])
    assert [e["text"] for e in events] == ["Größe naïve 日本語 👍", "café"]


def test_messages_that_are_not_updates_change_nothing() -> None:
    tracker = UpdateTracker()
    for message in (None, 7, "text", [], {}, {"lines": "no"}, {"buffer_transcription": 5}):
        assert tracker.update(message) == []
    assert tracker.update(update(["still works"])) == [E("still works", True, 1)]


def test_an_update_without_a_buffer_field_leaves_the_guess() -> None:
    tracker = UpdateTracker()
    assert len(tracker.update(update([], "a guess"))) == 1
    assert tracker.update({"status": "no_audio_detected", "lines": []}) == []
    assert tracker.update(update([], "a guess")) == []


def test_numbers_only_go_up_over_a_long_messy_sequence() -> None:
    tracker = UpdateTracker()
    events: list[dict[str, Any]] = []
    lines: list[str] = []
    for i in range(200):
        if i % 3 == 0:
            lines.append(f"sentence {i}.")
        if i % 17 == 0 and lines:
            lines[-1] = f"rewritten {i}."
        events.extend(tracker.update(update(list(lines), "" if i % 4 == 0 else f"guess {i}")))
    finals = [e["utterance"] for e in events if e["final"]]
    assert len(finals) > 60
    assert len(finals) == len(set(finals))
    assert all(b["utterance"] >= a["utterance"] for a, b in zip(events, events[1:]))
    frozen: set[int] = set()
    for event in events:
        assert event["utterance"] not in frozen
        if event["final"]:
            frozen.add(event["utterance"])


def test_a_thousand_committed_lines_send_one_word_per_update() -> None:
    tracker = UpdateTracker()
    lines: list[str] = []
    count = 0
    for i in range(1000):
        lines.append(f"word{i}")
        count += len(tracker.update(update(list(lines))))
    assert count == 1000


def test_ending_the_session_freezes_the_guess_and_forgets_the_words() -> None:
    tracker = UpdateTracker()
    run_updates([update(["Hello world"], "and the")], tracker)
    assert tracker.end_session() == [E("and the", True, 2)]
    assert tracker.end_session() == []
    assert tracker.update(update(["Hello world"], "again")) == [E("Hello world", True, 3), E("again", False, 4)]


def test_ending_with_nothing_open_keeps_the_numbers_going_up() -> None:
    tracker = UpdateTracker()
    run_updates([update(["one"])], tracker)
    assert tracker.end_session() == []
    assert tracker.update(update(["two"])) == [E("two", True, 2)]


def test_a_withdrawn_guess_leaves_its_number_to_the_next_utterance() -> None:
    assert run_updates([update([], "uh"), update([], ""), update(["Right."], "")]) == [
        E("uh", False, 1),
        E("", False, 1),
        E("Right.", True, 1),
    ]


def test_numbers_come_from_the_counter_the_tracker_is_given() -> None:
    numbers = iter(range(42, 100))
    tracker = UpdateTracker(lambda: next(numbers))
    assert [e["utterance"] for e in tracker.update(update(["x"], "y"))] == [42, 43]


def test_committed_words_survive_odd_input() -> None:
    assert committed_words([{"speaker": 1, "text": "a b"}, None, 3, {"speaker": 2, "text": "c"}]) == ["a", "b", "c"]
    assert committed_words(None) == []
    assert committed_words("a b") == []


def test_the_browser_scenario_of_stt_whisper_mjs() -> None:
    """'updates become interim and final events with rising numbers', from tests/e2e/stt_whisper.mjs."""
    events = run_updates(
        [
            update([], "Hello wor"),
            update(["Hello world."], "how are"),
            update(["Hello world."], "how are"),
            update(
                ["Hello world.", {"speaker": -2, "text": "", "start": "0:00:02", "end": "0:00:08"}, "How are you?"], ""
            ),
            update(["Hello world.", {"speaker": -2, "text": None}, "How are you today?"], "I am"),
            update(["Hello world.", {"speaker": -2, "text": None}, "How are you today?"], ""),
        ]
    )
    assert events == [
        E("Hello wor", False, 1),
        E("Hello world.", True, 1),
        E("how are", False, 2),
        E("How are you?", True, 2),
        E("today?", True, 3),
        E("I am", False, 4),
        E("", False, 4),
    ]


# ======================================================================= phrases and URL (stt_core.mjs)


def test_context_string_joins_and_cleans() -> None:
    assert context_string(["Jev", "Noul", "TypeSafe"]) == "Jev, Noul, TypeSafe"
    assert context_string(["Je\x00v", "No\x07ul", "\x00"]) == "Jev, Noul"
    assert clean_phrases(["a\x7fb", "\x1f"]) == ["ab"]
    assert context_string([]) == context_string(None) == context_string("Jev") == ""
    assert context_string([None, 5, "", "   ", {}]) == ""
    assert clean_phrases(["  Jev ", "Jev", "Noul\n", "speculative   fan-out", 3, None]) == [
        "Jev",
        "Noul",
        "speculative fan-out",
    ]


def test_context_limit_keeps_whole_phrases() -> None:
    assert CONTEXT_LIMIT == 1000
    phrases = [f"phrase{i}" for i in range(400)]
    context = context_string(phrases)
    assert 980 < len(context) <= 1000
    kept = context.split(", ")
    assert kept == phrases[: len(kept)]
    assert len(context_string(["a" * 498, "b" * 500])) == 1000
    assert context_string(["a" * 498, "b" * 501]) == "a" * 498
    assert context_string(["x" * 5000, "y"]) == "x" * 1000


def test_a_cut_never_leaves_half_an_emoji() -> None:
    assert context_string(["a" * 999 + "👍👍"]) == "a" * 999
    assert context_string(["👍👍👍"], 3) == "👍"


def test_the_url_carries_language_mode_and_context() -> None:
    url = whisper_url("ws://localhost:8000/asr", "en-US", ["Jev", "Noul & co", "fan-out"])
    assert url == "ws://localhost:8000/asr?language=en&mode=full&context=Jev%2C%20Noul%20%26%20co%2C%20fan-out"
    query = parse_qs(urlsplit(url).query)
    assert query["context"] == ["Jev, Noul & co, fan-out"]
    assert whisper_url("ws://localhost:8000/asr", "en-US", []) == "ws://localhost:8000/asr?language=en&mode=full"
    assert whisper_url("ws://h:1/asr?token=abc", "fr", []) == "ws://h:1/asr?token=abc&language=fr&mode=full"
    assert whisper_url("ws://h:1/asr?", "fr", []) == "ws://h:1/asr?language=fr&mode=full"
    phrases = ["Größe", "日本語", "café ☕"]
    assert parse_qs(urlsplit(whisper_url("ws://x/asr", "de-DE", phrases)).query)["context"] == [", ".join(phrases)]


def test_language_tags_become_codes() -> None:
    assert [whisper_language(x) for x in ("en-US", "PT_br", "de", "auto", "", None, "x&y=1")] == [
        "en",
        "pt",
        "de",
        "auto",
        "auto",
        "auto",
        "auto",
    ]


# ======================================================================= the client


GOOD_CONFIG = {
    "type": "config",
    "useAudioWorklet": True,
    "mode": "full",
    "context": {"supported": True, "maxCharacters": 1000, "backend": "faster-whisper"},
}

Hook = Callable[["Conn", web.WebSocketResponse], Awaitable[None]]


@dataclass
class Conn:
    """One connection the fake server accepted."""

    query: dict[str, str]
    frames: list[bytes] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)
    ended: bool = False
    frames_after_end: int = 0


async def ready_and_close(conn: Conn, ws: web.WebSocketResponse) -> None:
    await ws.send_json({"type": "ready_to_stop"})
    await ws.close(code=1000)


class FakeWlk:
    """A fake WhisperLiveKit server: config first, frames recorded, ready_to_stop after the empty frame."""

    def __init__(self) -> None:
        self.config: dict[str, Any] | None = dict(GOOD_CONFIG)
        self.refuse = False
        self.before_config: Hook | None = None
        self.after_config: Hook | None = None
        self.on_frame: Callable[[Conn, web.WebSocketResponse, int], Awaitable[None]] | None = None
        self.on_end: Hook = ready_and_close
        self.connections: list[Conn] = []
        self.server: TestServer | None = None

    async def handler(self, request: web.Request) -> web.StreamResponse:
        if self.refuse:
            # WhisperLiveKit closes before accepting, which a client sees as a refused handshake.
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        conn = Conn(query=dict(request.query))
        self.connections.append(conn)
        if self.before_config is not None:
            await self.before_config(conn, ws)
            if ws.closed:
                return ws
        if self.config is not None:
            await ws.send_json(self.config)
        if self.after_config is not None:
            await self.after_config(conn, ws)
        async for message in ws:
            if message.type == WSMsgType.BINARY:
                if conn.ended:
                    conn.frames_after_end += 1
                if len(message.data) == 0:
                    conn.ended = True
                    await self.on_end(conn, ws)
                else:
                    conn.frames.append(message.data)
                    if self.on_frame is not None:
                        await self.on_frame(conn, ws, len(conn.frames))
            elif message.type == WSMsgType.TEXT:
                conn.texts.append(message.data)
        return ws

    async def start(self) -> str:
        app = web.Application()
        app.router.add_get("/asr", self.handler)
        self.server = TestServer(app, host="127.0.0.1")
        await self.server.start_server()
        return f"ws://127.0.0.1:{self.server.port}/asr"

    async def close(self) -> None:
        if self.server is not None:
            await self.server.close()


@pytest.fixture
async def fake() -> Any:
    server = FakeWlk()
    server.url = await server.start()  # type: ignore[attr-defined]
    yield server
    await server.close()


def tone(seconds: float, rate: int = 16000) -> Audio:
    """A quiet 300 Hz tone."""
    return Audio(
        rate, array("h", [round(8000 * math.sin(2 * math.pi * 300 * i / rate)) for i in range(int(rate * seconds))])
    )


class FakeClock:
    """A clock whose sleep moves time on at once, so that the pace can be checked without waiting."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


async def test_frames_and_the_query_string(fake: Any) -> None:
    clock = FakeClock()
    run = await asyncio.wait_for(
        stream(tone(1.05), fake.url, phrases=["Jev", "Noul"], clock=clock, sleep=clock.sleep), WAIT
    )
    conn = fake.connections[0]
    assert conn.query == {"language": "en", "mode": "full", "context": "Jev, Noul"}
    assert [len(f) for f in conn.frames] == [3200] * 10 + [1600]
    assert conn.ended and conn.frames_after_end == 0
    assert conn.texts == []
    assert run.frames_sent == 11 and run.bytes_sent == 33600
    assert run.ready_to_stop and run.error == "" and run.close_code == 1000
    assert run.context_sent is True
    assert [s["state"] for s in run.statuses] == ["starting", "listening", "stopped"]


async def test_the_pace_is_one_frame_per_100_ms_divided_by_the_speed(fake: Any) -> None:
    for speed in (1.0, 2.5):
        clock = FakeClock()
        run = await asyncio.wait_for(stream(tone(0.5), fake.url, speed=speed, clock=clock, sleep=clock.sleep), WAIT)
        assert run.frame_times == pytest.approx([i * 0.1 / speed for i in range(5)])
        # The end-of-audio frame waits until the recording would have finished playing.
        assert sum(clock.sleeps) == pytest.approx(0.5 / speed)


async def test_real_time_pace_takes_at_least_the_length_of_the_recording(fake: Any) -> None:
    began = time.monotonic()
    run = await asyncio.wait_for(stream(tone(0.6), fake.url), WAIT)
    assert time.monotonic() - began >= 0.55
    assert run.frame_times[-1] >= 0.45


async def test_audio_at_another_rate_is_brought_to_16_khz_pcm() -> None:
    frames = frames_of(tone(1.0, rate=48000))
    assert sum(len(f) for f in frames) == 32000
    assert all(len(f) == FRAME_BYTES for f in frames)
    samples = array("h")
    samples.frombytes(frames[3])
    assert max(samples) > 7000


async def test_no_context_without_phrases_and_a_token_is_kept(fake: Any) -> None:
    clock = FakeClock()
    await asyncio.wait_for(stream(tone(0.2), fake.url + "?token=s3cret", clock=clock, sleep=clock.sleep), WAIT)
    assert fake.connections[0].query == {"token": "s3cret", "language": "en", "mode": "full"}


async def test_updates_become_events_with_their_arrival_time(fake: Any) -> None:
    async def talk(conn: Conn, ws: web.WebSocketResponse, count: int) -> None:
        if count == 2:
            await ws.send_json(update([], "Hello wor"))
        if count == 4:
            await ws.send_json(update(["Hello world."], "how are"))

    async def finish(conn: Conn, ws: web.WebSocketResponse) -> None:
        await ws.send_json(update(["Hello world.", "How are you?"], ""))
        await ready_and_close(conn, ws)

    fake.on_frame = talk
    fake.on_end = finish
    run = await asyncio.wait_for(stream(tone(0.6), fake.url, speed=4.0), WAIT)
    assert [(e["text"], e["final"], e["utterance"]) for e in run.events] == [
        ("Hello wor", False, 1),
        ("Hello world.", True, 1),
        ("how are", False, 2),
        ("How are you?", True, 2),
    ]
    times = [e["t"] for e in run.events]
    assert times == sorted(times) and times[0] >= 0
    assert len(run.updates) == 4 and run.updates[-1]["message"] == {"type": "ready_to_stop"}


async def test_a_server_without_pcm_input_is_refused(fake: Any) -> None:
    fake.config = {**GOOD_CONFIG, "useAudioWorklet": False}
    with pytest.raises(WlkError) as caught:
        await asyncio.wait_for(stream(tone(0.3), fake.url), WAIT)
    assert "--pcm-input" in str(caught.value)
    assert SERVER_COMMAND in str(caught.value)
    await asyncio.sleep(0.1)
    assert fake.connections[0].frames == []


async def test_a_server_that_is_not_there_gives_one_plain_sentence() -> None:
    server = FakeWlk()
    url = await server.start()
    await server.close()
    with pytest.raises(WlkError) as caught:
        await asyncio.wait_for(stream(tone(0.2), url + "?token=hidden"), WAIT)
    message = str(caught.value)
    assert message.startswith(f"The Whisper server at {url} cannot be reached or refused the connection.")
    assert SERVER_COMMAND in message and "base.en.pt" in message and "140 MB" in message
    assert "jfk.wav" in message, "the small download is named too"
    assert "hidden" not in message
    assert "Traceback" not in message and "Errno" not in message


async def test_a_refused_token_says_to_check_it(fake: Any) -> None:
    fake.refuse = True
    with pytest.raises(WlkError) as caught:
        await asyncio.wait_for(stream(tone(0.2), fake.url + "?token=wrong-one"), WAIT)
    assert "cannot be reached or refused" in str(caught.value)
    assert "check the token" in str(caught.value)
    assert "wrong-one" not in str(caught.value)


async def test_a_backend_without_context_is_asked_again_without_phrases(fake: Any) -> None:
    async def refuse_context(conn: Conn, ws: web.WebSocketResponse) -> None:
        if "context" in conn.query:
            await ws.send_json({"type": "error", "error": "Session context is not supported by backend 'voxtral-mlx'."})
            await ws.close(code=4400)

    fake.before_config = refuse_context
    fake.config = {**GOOD_CONFIG, "context": {"supported": False, "maxCharacters": 1000, "backend": "voxtral-mlx"}}
    run = await asyncio.wait_for(stream(tone(0.2), fake.url, phrases=["Jev"], speed=10), WAIT)
    assert len(fake.connections) == 2
    assert "context" not in fake.connections[1].query
    assert run.context_sent is False
    assert {"t": 0.0, "state": "listening", "detail": NO_PHRASE_HINTS} in run.statuses
    assert run.capabilities()["phrases"] is False
    assert run.error == ""


async def test_another_refusal_ends_the_run_with_the_servers_words(fake: Any) -> None:
    async def refuse(conn: Conn, ws: web.WebSocketResponse) -> None:
        await ws.send_json({"type": "error", "error": "Language 'xx' is not supported by this backend."})
        await ws.close(code=4400)

    fake.before_config = refuse
    with pytest.raises(WlkError, match=r"^The Whisper server reported an error: Language 'xx' is not supported"):
        await asyncio.wait_for(stream(tone(0.2), fake.url, phrases=["Jev"]), WAIT)
    assert len(fake.connections) == 1


async def test_an_error_update_ends_the_run_and_keeps_what_was_heard(fake: Any) -> None:
    async def breaks(conn: Conn, ws: web.WebSocketResponse, count: int) -> None:
        if count == 2:
            await ws.send_json(update(["Said before it broke."], "half a", status="error", error="CUDA out of memory"))
            await ws.close(code=1011)

    fake.on_frame = breaks
    run = await asyncio.wait_for(stream(tone(1.0), fake.url, speed=5), WAIT)
    assert run.error == "The Whisper server reported an error: CUDA out of memory"
    assert [(e["text"], e["final"], e["utterance"]) for e in run.events] == [
        ("Said before it broke.", True, 1),
        ("half a", False, 2),
        ("half a", True, 2),
    ]
    assert run.statuses[-1]["state"] == "error"
    assert run.frames_sent < 10
    assert not fake.connections[0].ended


async def test_an_error_without_a_reason_is_still_a_sentence(fake: Any) -> None:
    async def breaks(conn: Conn, ws: web.WebSocketResponse) -> None:
        await ws.send_json({"status": "error", "lines": [], "buffer_transcription": ""})

    fake.after_config = breaks
    run = await asyncio.wait_for(stream(tone(0.5), fake.url, speed=5, stop_timeout=2), WAIT)
    assert run.error == "The Whisper server reported an error: It gave no reason."


async def test_a_server_that_closes_the_session_early_is_reported(fake: Any) -> None:
    async def idle(conn: Conn, ws: web.WebSocketResponse, count: int) -> None:
        if count == 1:
            await ws.send_json(update([], "open guess"))
        if count == 2:
            await ws.close(code=1001)

    fake.on_frame = idle
    run = await asyncio.wait_for(stream(tone(1.0), fake.url, speed=5), WAIT)
    assert "closed the connection (code 1001) before the recording was finished" in run.error
    assert run.events[-1] == {"t": run.events[-1]["t"], "text": "open guess", "final": True, "utterance": 1}


async def test_no_ready_to_stop_means_the_guess_is_frozen_after_the_wait(fake: Any) -> None:
    async def say(conn: Conn, ws: web.WebSocketResponse) -> None:
        await ws.send_json(update([], "never confirmed"))

    async def silent(conn: Conn, ws: web.WebSocketResponse) -> None:
        return None

    fake.after_config = say
    fake.on_end = silent
    run = await asyncio.wait_for(stream(tone(0.2), fake.url, speed=5, stop_timeout=0.3), WAIT)
    assert [(e["text"], e["final"]) for e in run.events] == [("never confirmed", False), ("never confirmed", True)]
    assert run.ready_to_stop is False and run.error == ""
    assert fake.connections[0].ended


async def test_no_audio_detected_means_no_words_yet(fake: Any) -> None:
    async def nothing(conn: Conn, ws: web.WebSocketResponse) -> None:
        await ws.send_json(update([], "", status="no_audio_detected"))

    fake.after_config = nothing
    run = await asyncio.wait_for(stream(tone(0.2), fake.url, speed=5), WAIT)
    assert any(s["state"] == "listening" and s["detail"] == NO_WORDS_YET for s in run.statuses)
    assert run.events == []


async def test_messages_of_other_modes_are_ignored(fake: Any) -> None:
    async def noise(conn: Conn, ws: web.WebSocketResponse) -> None:
        await ws.send_json({"type": "snapshot", "lines": [{"speaker": 1, "text": "x"}], "buffer_transcription": "x"})
        await ws.send_str("not json")
        await ws.send_json([1, 2, 3])
        await ws.send_bytes(b"\x00\x01")
        await ws.send_json(update(["Only this."]))

    fake.after_config = noise
    run = await asyncio.wait_for(stream(tone(0.2), fake.url, speed=5), WAIT)
    assert [e["text"] for e in run.events] == ["Only this."]


async def test_a_server_that_says_nothing_times_out_plainly(fake: Any) -> None:
    fake.config = None
    with pytest.raises(WlkError, match="sent nothing for 0.3 seconds"):
        await asyncio.wait_for(stream(tone(0.2), fake.url, connect_timeout=0.3), WAIT)


async def test_a_bad_speed_and_a_bad_address_are_refused() -> None:
    with pytest.raises(WlkError, match="speed"):
        await stream(tone(0.1), "ws://127.0.0.1:1/asr", speed=0)
    with pytest.raises(WlkError, match="cannot be reached"):
        await asyncio.wait_for(stream(tone(0.1), "not a url"), WAIT)
