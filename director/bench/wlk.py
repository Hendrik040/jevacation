"""A WhisperLiveKit client for the benchmark: stream a recording to a local Whisper server without a browser.

The server is started by the presenter himself, never by this program:

    wlk --model base.en --language en --pcm-input --port 8000 --log-level INFO

The `wlk` command comes with `pip install whisperlivekit`. Version 0.2.28 installs on Python 3.11,
3.12 and 3.13 only (its package says so), so it needs an environment of its own wherever the
director runs on a newer Python. On an Apple Silicon Mac with Python 3.11 that is 70 packages
and about 250 MB of downloads, torch being the largest (worked out from the package index, not
installed).

Its first start downloads two model files: base.en.pt (about 140 MB) from
openaipublic.azureedge.net, and the same model in a second format (about 140 MB) from
huggingface.co, which is Systran/faster-whisper-base.en, or mlx-community/whisper-base.en-mlx
on a Mac that has mlx-whisper installed. Unless it is given --warmup-file, it also fetches a
short recording to warm the model up with (jfk.wav, about 0.4 MB, from github.com) whenever
none is left in the temporary folder. Its voice detector comes inside the package. (All of
this is read from the source of WhisperLiveKit 0.2.28, not tried.) Nothing here downloads a
model or starts a server.

THE PROTOCOL (WhisperLiveKit 0.2.28, read from its source, whisperlivekit/basic_server.py):

- The session is a WebSocket at /asr with the query parameters language, mode (always "full"
  here), context (the phrase hints, at most 1000 characters, left out when there are none) and,
  for a server started with --api-token, token. A wrong or missing token is refused before the
  connection opens, which a client cannot tell apart from a server that is not running.
- The first message is {"type": "config", "useAudioWorklet": <true when the server runs with
  --pcm-input>, "mode": "full", "context": {"supported": <bool>, ...}}. Without --pcm-input the
  server would feed raw samples to its audio decoder as noise, so this client refuses it.
- A context the backend cannot use is refused with {"type": "error", "error": "...context..."}
  and close code 4400 before the config message. The client then asks again without the context,
  as the page's adapter does.
- Audio goes up as binary frames of 16 kHz mono 16-bit little-endian PCM, here 100 ms (3200
  bytes) each, sent at the pace of the recording. An empty binary frame says the audio has
  ended: the server finishes the audio it holds, sends {"type": "ready_to_stop"} and closes with
  code 1000.
- Updates carry "status" ("active_transcription", "no_audio_detected" which means no words yet,
  not no sound, or "error"), "lines" ([{speaker, text, start, end}], speaker -2 marks silence)
  and "buffer_transcription" (the words the server is not sure of yet). An update with status
  "error" is followed by close code 1011. A session that receives nothing for a while (60 s by
  default) is closed with code 1001.

THE CONVERSION from updates to transcript events (`UpdateTracker`) is a faithful port of
`createUpdateTracker` and `committedWords` in stage/stt/core.js, and `whisper_url` of `whisperUrl`
there, so that the page and this client produce the same events from the same updates. The tests in
tests/unit/test_bench_wlk.py run the scenarios of tests/e2e/stt_core.mjs and stt_whisper.mjs.
Change both together.

`stream` is the client: it connects, checks the config, streams a recording at real-time pace (or
faster with `speed`), records every update with its arrival time and turns the updates into
events. Its times are seconds since the first audio frame was sent, so a word's time is close to
its place in the recording plus the server's delay.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable
from urllib.parse import quote, urlsplit

import aiohttp

from .audio import Audio, pcm16_bytes, resample

__all__ = [
    "CONTEXT_LIMIT",
    "DEFAULT_URL",
    "FRAME_BYTES",
    "SAMPLE_RATE",
    "SERVER_COMMAND",
    "SERVER_DOWNLOAD_NOTE",
    "SERVER_INSTALL_NOTE",
    "UpdateTracker",
    "WlkError",
    "WlkRun",
    "clean_phrases",
    "committed_words",
    "context_string",
    "shown_address",
    "stream",
    "whisper_language",
    "whisper_url",
]

SAMPLE_RATE = 16000
"""The sample rate WhisperLiveKit expects for raw PCM input."""

FRAME_BYTES = 3200
"""One frame: 100 ms of 16 kHz, 16-bit, mono audio."""

CONTEXT_LIMIT = 1000
"""The longest context WhisperLiveKit accepts, counted as the page counts it (UTF-16 units)."""

DEFAULT_URL = "ws://localhost:8000/asr"
"""The address of a WhisperLiveKit server started with its default host and port."""

SERVER_COMMAND = "wlk --model base.en --language en --pcm-input --port 8000 --log-level INFO"
"""The command that starts the Whisper server for this benchmark."""

SERVER_DOWNLOAD_NOTE = (
    "Its first start downloads two model files: base.en.pt (about 140 MB) from openaipublic.azureedge.net, "
    "and the same model in a second format (about 140 MB) from huggingface.co. It also fetches a short "
    "recording to warm up with (jfk.wav, about 0.4 MB) from github.com."
)
"""What the first start of the server downloads, for every message that names the server command."""

SERVER_INSTALL_NOTE = (
    "The wlk command comes with `pip install whisperlivekit`, which needs Python 3.11, 3.12 or 3.13 "
    "(version 0.2.28 does not install on 3.14 or later), so give it an environment of its own."
)
"""Where the server command comes from, for the help texts."""

WRONG_INPUT_MODE = f"The Whisper server does not take raw audio. Start it with --pcm-input: {SERVER_COMMAND}"
NO_WORDS_YET = "Connected. The Whisper server has not heard any words yet."
NO_PHRASE_HINTS = (
    "This Whisper server's model does not take phrase hints, so it listens without them and may mishear names."
)

_CONTEXT_REFUSED = re.compile("context", re.IGNORECASE)

# JavaScript's \s, so that words are split exactly as the page splits them.
_JS_SPACE = "\t\n\v\f\r    -     　﻿"
_JS_SPACES = re.compile(f"[{_JS_SPACE}]+")
_JS_TRIM = re.compile(f"^[{_JS_SPACE}]+|[{_JS_SPACE}]+$")


class WlkError(Exception):
    """The Whisper server could not be used. The message is one plain sentence (or two) that says what to check."""


# ----------------------------------------------------------------- phrases and URL


def clean_phrases(phrases: Any) -> list[str]:
    """Keep the usable phrases of a list: text only, trimmed, without control characters, not empty, each once."""
    if not isinstance(phrases, (list, tuple)):
        return []
    seen: set[str] = set()
    kept: list[str] = []
    for phrase in phrases:
        if not isinstance(phrase, str):
            continue
        # WhisperLiveKit refuses a whole session whose context holds a NUL character.
        text = re.sub(r"[\x00-\x1f\x7f]", "", _JS_SPACES.sub(" ", phrase))
        text = _JS_TRIM.sub("", text)
        if not text or text in seen:
            continue
        seen.add(text)
        kept.append(text)
    return kept


def _js_length(text: str) -> int:
    """The length of text as JavaScript counts it, in UTF-16 units."""
    return len(text.encode("utf-16-le")) // 2


def _cut(text: str, limit: int) -> str:
    """Cut text to at most `limit` UTF-16 units, never in the middle of a character."""
    out: list[str] = []
    used = 0
    for ch in text:
        size = 2 if ord(ch) > 0xFFFF else 1
        if used + size > limit:
            break
        out.append(ch)
        used += size
    return _JS_TRIM.sub("", "".join(out)) if out else ""


def context_string(phrases: Any, limit: int = CONTEXT_LIMIT) -> str:
    """Join phrases into the context for WhisperLiveKit, whole phrases only, at most `limit` characters long."""
    joined = ""
    for phrase in clean_phrases(phrases):
        candidate = f"{joined}, {phrase}" if joined else phrase
        if _js_length(candidate) > limit:
            if not joined:
                joined = _cut(phrase, limit)
            break
        joined = candidate
    return joined


def whisper_language(lang: Any) -> str:
    """Turn a browser language tag such as "en-US" into WhisperLiveKit's code ("en"); "auto" when unusable."""
    if not isinstance(lang, str):
        return "auto"
    primary = re.split(r"[-_]", _JS_TRIM.sub("", lang))[0].lower()
    return primary if re.fullmatch(r"[a-z]{2,3}", primary) else "auto"


def _encode(text: str) -> str:
    """Percent-encode as JavaScript's encodeURIComponent does."""
    return quote(text, safe="-_.!~*'()")


def whisper_url(url: str, lang: str, phrases: Any) -> str:
    """The WebSocket address of a session: `url?language=<code>&mode=full&context=<phrases>`.

    The context is left out when there are no phrases. A query already in `url` (a token) is kept.
    """
    base = url.strip() if isinstance(url, str) and url.strip() else DEFAULT_URL
    context = context_string(phrases)
    query = f"language={_encode(whisper_language(lang))}&mode=full"
    if context:
        query += f"&context={_encode(context)}"
    joiner = "?" if "?" not in base else "" if base.endswith(("?", "&")) else "&"
    return f"{base}{joiner}{query}"


def shown_address(url: str) -> str:
    """The server address without its query, which may hold an access token and must never be shown."""
    return url.split("?", 1)[0]


# ----------------------------------------------------------------- updates to events


def _words(text: Any) -> list[str]:
    """Split text into words on white space, as the page does."""
    trimmed = _JS_TRIM.sub("", text) if isinstance(text, str) else ""
    return _JS_SPACES.split(trimmed) if trimmed else []


def _is_letter_or_digit(ch: str) -> bool:
    """True for the characters JavaScript's \\p{L} and \\p{N} match: letters and digits of any script."""
    return unicodedata.category(ch)[0] in "LN"


def _word_key(word: str) -> str:
    """Lower case, without punctuation at the two ends: "Hello," and "hello" are the same word."""
    lowered = word.lower()
    start, end = 0, len(lowered)
    while start < end and not _is_letter_or_digit(lowered[start]):
        start += 1
    while end > start and not _is_letter_or_digit(lowered[end - 1]):
        end -= 1
    return lowered[start:end] or word


def committed_words(lines: Any) -> list[str]:
    """The committed words of an update's `lines`. Silence lines (speaker -2) and lines without text are skipped."""
    if not isinstance(lines, list):
        return []
    words: list[str] = []
    for line in lines:
        if not isinstance(line, dict) or line.get("speaker") == -2:
            continue
        words.extend(_words(line.get("text")))
    return words


class UpdateTracker:
    """Turns WhisperLiveKit updates into transcript events, exactly as createUpdateTracker in stage/stt/core.js.

    Events are dictionaries {"text", "final", "utterance"}. Committed words that are new since
    the last update become one final event; when the server rewrote words it had committed, only
    what follows the longest common run of words at the start is sent. Finals are never taken
    back. The buffer becomes an interim event for the next utterance number, an emptied buffer
    withdraws the guess with an empty interim, and the same interim is never sent twice in a row.
    """

    def __init__(self, claim: Callable[[], int] | None = None) -> None:
        self._own = 0
        self._claim = claim or self._count
        self._sent: list[str] = []
        self._current: int | None = None
        self._interim = ""

    def _count(self) -> int:
        self._own += 1
        return self._own

    def _number(self) -> int:
        if self._current is None:
            self._current = self._claim()
        return self._current

    def update(self, message: Any) -> list[dict[str, Any]]:
        """The events one update leads to."""
        events: list[dict[str, Any]] = []
        if not isinstance(message, dict):
            return events
        lines = message.get("lines")
        if isinstance(lines, list):
            words = committed_words(lines)
            keys = [_word_key(word) for word in words]
            common = 0
            while common < len(keys) and common < len(self._sent) and keys[common] == self._sent[common]:
                common += 1
            if common < len(keys):
                events.append({"text": " ".join(words[common:]), "final": True, "utterance": self._number()})
                self._current = None
                self._interim = ""
                self._sent = keys
            # When the server only dropped words from the end, what was sent is kept, so the same
            # words coming back later are not said twice.
        buffer = message.get("buffer_transcription")
        if isinstance(buffer, str):
            text = _JS_TRIM.sub("", _JS_SPACES.sub(" ", buffer))
            if text != self._interim:
                events.append({"text": text, "final": False, "utterance": self._number()})
                self._interim = text
        return events

    def end_session(self) -> list[dict[str, Any]]:
        """For a lost connection or the end of listening: freeze an open guess, forget the committed words."""
        events: list[dict[str, Any]] = []
        if self._interim:
            events.append({"text": self._interim, "final": True, "utterance": self._number()})
        self._sent = []
        self._current = None
        self._interim = ""
        return events


# ----------------------------------------------------------------- the client


@dataclass
class WlkRun:
    """Everything one streamed recording produced. Times are seconds since the first audio frame was sent."""

    url: str
    """The address without its query."""
    events: list[dict[str, Any]] = field(default_factory=list)
    """{"t", "text", "final", "utterance"} in the order they arose."""
    statuses: list[dict[str, Any]] = field(default_factory=list)
    """{"t", "state", "detail"} as the page's adapter would report them."""
    updates: list[dict[str, Any]] = field(default_factory=list)
    """Every message the server sent after its config: {"t", "message"}."""
    frame_times: list[float] = field(default_factory=list)
    """When each audio frame was sent."""
    frames_sent: int = 0
    bytes_sent: int = 0
    config: dict[str, Any] = field(default_factory=dict)
    """The server's config message."""
    context_sent: bool = False
    """True when the session that was used carried phrase hints."""
    ready_to_stop: bool = False
    """True when the server confirmed that it had finished the audio."""
    close_code: int | None = None
    error: str = ""
    """Empty, or one plain sentence on why the run did not finish normally."""
    seconds: float = 0.0
    """How long the run lasted, from the first frame until the connection was closed."""

    def capabilities(self) -> dict[str, Any]:
        """What the page's adapter.capabilities() would report for this server."""
        host = (urlsplit(self.url).hostname or "").lower()
        local = host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost")
        supported = (self.config.get("context") or {}).get("supported") if isinstance(self.config, dict) else None
        return {
            "supported": True,
            "onDevice": "available" if local else "unavailable",
            "phrases": supported is not False,
        }


def _server_error(text: Any) -> str:
    """The sentence for an error the server reported."""
    reason = text.strip() if isinstance(text, str) and text.strip() else "It gave no reason."
    return f"The Whisper server reported an error: {reason}"


def _unreachable(url: str) -> str:
    """The sentence for a server that cannot be reached or refused the connection."""
    token = (
        "If it was started with --api-token, check the token in the address."
        if re.search(r"[?&]token=", url)
        else "If it was started with --api-token, add ?token= and the token to the address."
    )
    return (
        f"The Whisper server at {shown_address(url)} cannot be reached or refused the connection. "
        f"Start it with: {SERVER_COMMAND} ({SERVER_DOWNLOAD_NOTE}) {token}"
    )


Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[Any]]


def frames_of(audio: Audio, frame_bytes: int = FRAME_BYTES) -> list[bytes]:
    """The recording as 16 kHz PCM frames of `frame_bytes` each; the last one may be shorter, in whole samples."""
    data = pcm16_bytes(resample(audio, SAMPLE_RATE))
    return [data[at : at + frame_bytes] for at in range(0, len(data), frame_bytes)]


async def _open_session(
    session: aiohttp.ClientSession, url: str, lang: str, phrases: list[str], run: WlkRun, connect_timeout: float
) -> aiohttp.ClientWebSocketResponse:
    """Connect and wait for the config. Retries once without phrases when the backend refuses a context."""
    for attempt in range(2):
        with_context = bool(phrases) and attempt == 0
        full = whisper_url(url, lang, phrases if with_context else [])
        try:
            ws = await asyncio.wait_for(session.ws_connect(full, heartbeat=None), connect_timeout)
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError):
            raise WlkError(_unreachable(url)) from None
        try:
            message = await ws.receive(timeout=connect_timeout)
        except asyncio.TimeoutError:
            await ws.close()
            raise WlkError(
                f"The Whisper server at {shown_address(url)} accepted the connection but sent nothing for "
                f"{connect_timeout:g} seconds. Check that it is WhisperLiveKit, started with: {SERVER_COMMAND}"
            ) from None
        data = _parse(message)
        if data is None:
            await ws.close()
            if message.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
                raise WlkError(_unreachable(url))
            raise WlkError(
                f"The server at {shown_address(url)} did not answer like WhisperLiveKit. "
                f"Start it with: {SERVER_COMMAND}"
            )
        if data.get("type") == "config":
            if data.get("useAudioWorklet") is not True:
                await ws.close()
                raise WlkError(WRONG_INPUT_MODE)
            run.config = data
            run.context_sent = with_context
            return ws
        await ws.close()
        if data.get("type") == "error":
            error = data.get("error")
            if with_context and isinstance(error, str) and _CONTEXT_REFUSED.search(error):
                continue
            raise WlkError(_server_error(error))
        raise WlkError(
            f"The server at {shown_address(url)} did not start with WhisperLiveKit's config message. "
            f"Start it with: {SERVER_COMMAND}"
        )
    raise WlkError(_unreachable(url))  # not reached: the second attempt sends no context


def _parse(message: aiohttp.WSMessage) -> dict[str, Any] | None:
    """A text frame's JSON object, or None for anything else."""
    if message.type != aiohttp.WSMsgType.TEXT:
        return None
    try:
        data = json.loads(message.data)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


async def stream(
    audio: Audio,
    url: str = DEFAULT_URL,
    *,
    lang: str = "en-US",
    phrases: Iterable[str] = (),
    speed: float = 1.0,
    connect_timeout: float = 10.0,
    stop_timeout: float = 30.0,
    clock: Clock = time.monotonic,
    sleep: Sleep = asyncio.sleep,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> WlkRun:
    """Stream a recording to a WhisperLiveKit server at the pace of the recording and collect what it heard.

    `speed` above 1 sends faster than real time (2.0 takes half as long). After the last frame
    the empty end-of-audio frame is sent and the client waits up to `stop_timeout` seconds for
    ready_to_stop, so that the server can finish the audio it still holds.

    Raises WlkError with a plain sentence when no session could be opened (no server, a refused
    token, a server without --pcm-input, a refused language). A problem after the session was
    open does not raise: the run comes back with `error` set and with everything heard until then.
    `clock` and `sleep` set the pace and can be replaced in tests.
    """
    if not (isinstance(speed, (int, float)) and 0 < speed <= 100):
        raise WlkError("The speed must be a number above 0 and at most 100, where 1.0 is real time.")
    phrase_list = clean_phrases(list(phrases))
    run = WlkRun(url=shown_address(url))
    tracker = UpdateTracker()
    frames = frames_of(audio)
    frame_seconds = FRAME_BYTES / 2 / SAMPLE_RATE

    def status(t: float, state: str, detail: str = "") -> None:
        if run.statuses and run.statuses[-1]["state"] == state and run.statuses[-1]["detail"] == detail:
            return
        run.statuses.append({"t": t, "state": state, "detail": detail})

    def add(t: float, events: list[dict[str, Any]]) -> None:
        for event in events:
            item = {"t": t, **event}
            run.events.append(item)
            if on_event is not None:
                on_event(item)

    status(0.0, "starting")
    async with aiohttp.ClientSession() as session:
        try:
            ws = await _open_session(session, url, lang, phrase_list, run, connect_timeout)
        except WlkError as error:
            run.error = str(error)
            status(0.0, "error", run.error)
            raise
        listening_detail = NO_PHRASE_HINTS if phrase_list and not run.context_sent else ""
        status(0.0, "listening", listening_detail)
        t0 = clock()
        stopping = False
        finished = asyncio.Event()

        def now() -> float:
            return max(0.0, clock() - t0)

        def fail(message: str) -> None:
            if not run.error:
                run.error = message
                add(now(), tracker.end_session())
                status(now(), "error", message)
            finished.set()

        async def receive() -> None:
            async for message in ws:
                data = _parse(message)
                if data is None:
                    continue
                t = now()
                run.updates.append({"t": t, "message": data})
                kind = data.get("type")
                if kind == "ready_to_stop":
                    run.ready_to_stop = True
                    finished.set()
                    continue
                if kind == "error":
                    fail(_server_error(data.get("error")))
                    continue
                if kind is not None:
                    continue  # messages of other modes
                add(t, tracker.update(data))
                if data.get("status") == "error":
                    fail(_server_error(data.get("error")))
                elif not run.error:
                    nothing_yet = data.get("status") == "no_audio_detected"
                    status(t, "listening", NO_WORDS_YET if nothing_yet else listening_detail)
            run.close_code = ws.close_code
            if not stopping and not run.error:
                code = ws.close_code
                hint = " It closes a session that receives no audio for a while." if code == 1001 else ""
                fail(f"The Whisper server closed the connection (code {code}) before the recording was finished.{hint}")
            finished.set()

        reader = asyncio.create_task(receive())
        try:
            for index, frame in enumerate(frames):
                if finished.is_set():
                    break
                wait = index * frame_seconds / speed - (clock() - t0)
                if wait > 0:
                    await sleep(wait)
                if finished.is_set() or ws.closed:
                    break
                try:
                    await ws.send_bytes(frame)
                except (ConnectionError, aiohttp.ClientError, RuntimeError):
                    fail("The connection to the Whisper server broke while the recording was being sent.")
                    break
                run.frame_times.append(clock() - t0)
                run.frames_sent += 1
                run.bytes_sent += len(frame)
            stopping = True
            if not finished.is_set() and not ws.closed:
                # The rest of the recording reaches the server only after the pace above, so wait one frame.
                wait = len(frames) * frame_seconds / speed - (clock() - t0)
                if wait > 0:
                    await sleep(wait)
                try:
                    await ws.send_bytes(b"")
                    await asyncio.wait_for(finished.wait(), stop_timeout)
                except asyncio.TimeoutError:
                    pass  # the open guess is frozen below; the run keeps what it has
                except (ConnectionError, aiohttp.ClientError, RuntimeError):
                    pass
        finally:
            stopping = True
            if not ws.closed:
                try:
                    await asyncio.wait_for(ws.close(), 2.0)
                except (asyncio.TimeoutError, aiohttp.ClientError, OSError):
                    pass
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        if run.close_code is None:
            run.close_code = ws.close_code
        add(now(), tracker.end_session())
        run.seconds = now()
        if not run.error:
            status(run.seconds, "stopped")
    return run
