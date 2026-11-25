"""Tests for the recorder: what a session file holds, that it survives a crash, and that it reads back exactly."""

from __future__ import annotations

import json
import logging
import math
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings as hypothesis_settings
from hypothesis import strategies as st

from director.config import settings_to_dict
from director.recorder import (
    KINDS,
    VERSION,
    Recorder,
    RecordingError,
    event_from_dict,
    event_to_dict,
    read_recording,
    tick_from_dict,
    tick_to_dict,
)
from director.types import ComposedOffer, Decision, TickRecord, TranscriptEvent, TrayItem
from tests.helpers import SLIDE_IDS, make_deck, make_settings

SECRET = "ts-live-0123456789abcdef-do-not-write-me"
"""Stands in for an API key. No test hands it to the recorder, and no file may ever hold it."""


def strict_loads(text: str) -> Any:
    """Parse JSON the strict way: NaN and the infinities, which Python accepts by default, are refused."""

    def refuse(name: str) -> Any:
        raise AssertionError(f"the recording holds {name}, which is not JSON")

    return json.loads(text, parse_constant=refuse)


def file_lines(path: Path) -> list[dict[str, Any]]:
    """Every line of a file, parsed strictly, without going through `read_recording`."""
    return [strict_loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def make_offer(made_at: float = 41.5) -> ComposedOffer:
    return ComposedOffer(blocks=("b-price", "b-speed"), layout="numbers", headline="h-numbers", made_at=made_at)


def make_tick(**changes: Any) -> TickRecord:
    """A tick with every field filled in, the nested ones included."""
    record = TickRecord(
        n=7,
        t=42.25,
        mode="qa",
        on_screen="price",
        state={
            "just_said": "what does a call cost, and how fast is it?",
            "on_this_slide": "",
            "on_screen": {"title": "What It Costs", "topic": "what a call to the model costs"},
        },
        question_keys=("still_on_topic", "started__types", "covered__price.per_million", "about__b-price", "layout"),
        answers={
            "still_on_topic": {"type": "noul", "noul": 0.12},
            "started__types": {"type": "noul", "noul": 0.3},
            "covered__price.per_million": {
                "type": "score",
                "score": 1.7,
                "confidence": 0.9,
                "probabilities": {"0": 0.1, "1": 0.3, "2": 0.4, "3": 0.2, "4": 0.0},
            },
            "about__b-price": {"type": "noul", "noul": 0.93},
            "layout": {
                "type": "choice",
                "choice": "numbers",
                "confidence": 0.8,
                "probabilities": {"numbers": 0.8, "rows": 0.2},
            },
        },
        decision=Decision(
            action="offer_composed",
            rule="compose",
            reason="No slide fits what was just said, but 2 prepared blocks do.",
            target=None,
            evidence={"blocks": 2.0, "top_slide": 0.3},
            offer=make_offer(42.25),
        ),
        tray=(
            TrayItem("current", "price", "What It Costs", 0.12),
            TrayItem("other", "types", "Three Answer Types", 0.3),
            TrayItem("composed", "composed", "The Numbers", None),
        ),
        latency_ms=83.4,
        input_tokens=1840,
        simulated=False,
        error="",
    )
    return replace(record, **changes)


def plain_tick() -> TickRecord:
    """The smallest tick: a failed request, so no answers, no offer, an empty tray and nothing measured."""
    return TickRecord(
        n=1,
        t=0.5,
        mode="talk",
        on_screen="intro",
        state={},
        question_keys=(),
        answers={},
        decision=Decision("stay", "no_answer", "No answer from Jev on this tick, so nothing changes."),
        tray=(),
        latency_ms=None,
        input_tokens=None,
        simulated=True,
        error="timeout: Jev did not answer within 2.0 seconds",
    )


# ------------------------------------------------------------------- round trips


def test_tick_round_trip_is_exact() -> None:
    record = make_tick()
    back = tick_from_dict(tick_to_dict(record))
    assert back == record
    assert isinstance(back.question_keys, tuple)
    assert isinstance(back.tray, tuple) and all(isinstance(item, TrayItem) for item in back.tray)
    assert isinstance(back.decision, Decision)
    assert isinstance(back.decision.offer, ComposedOffer)
    assert isinstance(back.decision.offer.blocks, tuple)
    assert back.decision.offer == make_offer(42.25)


def test_tick_round_trip_survives_the_file_format() -> None:
    record = make_tick()
    text = json.dumps(tick_to_dict(record), allow_nan=False)
    assert tick_from_dict(strict_loads(text)) == record


def test_smallest_tick_round_trip() -> None:
    record = plain_tick()
    data = tick_to_dict(record)
    assert data["decision"]["offer"] is None
    assert data["decision"]["target"] is None
    assert data["latency_ms"] is None and data["input_tokens"] is None
    assert data["tray"] == [] and data["question_keys"] == [] and data["answers"] == {}
    assert tick_from_dict(strict_loads(json.dumps(data))) == record


def test_tick_dict_has_every_field_of_the_record() -> None:
    data = tick_to_dict(make_tick())
    assert data["kind"] == "tick"
    assert set(data) == {"kind", *TickRecord.__dataclass_fields__}
    assert set(data["decision"]) == set(Decision.__dataclass_fields__)
    assert set(data["decision"]["offer"]) == set(ComposedOffer.__dataclass_fields__)
    assert [set(item) for item in data["tray"]] == [set(TrayItem.__dataclass_fields__)] * 3
    assert data["question_keys"] == list(make_tick().question_keys)
    assert data["decision"]["offer"]["blocks"] == ["b-price", "b-speed"]


def test_tick_dict_is_plain_json_all_the_way_down() -> None:
    def check(value: Any) -> None:
        assert value is None or isinstance(value, (str, bool, int, float, dict, list)), type(value)
        if isinstance(value, dict):
            assert all(isinstance(key, str) for key in value)
            for item in value.values():
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)

    check(tick_to_dict(make_tick(state={"nested": ("a", ("b", 1)), 3: "whole number key"})))


def test_a_jump_keeps_its_target() -> None:
    decision = Decision("jump", "other_started", 'You are talking about "Where It Fails".', target="limits")
    back = tick_from_dict(tick_to_dict(make_tick(decision=decision)))
    assert back.decision.target == "limits"
    assert back.decision.offer is None
    assert back.decision == decision


def test_event_round_trip_is_exact() -> None:
    event = TranscriptEvent(
        text="so the price is four cents", final=True, t=12.75, utterance=9, source="whisper", page=4
    )
    data = event_to_dict(event)
    assert data == {
        "kind": "transcript",
        "t": 12.75,
        "text": "so the price is four cents",
        "final": True,
        "utterance": 9,
        "source": "whisper",
        "page": 4,
    }
    assert event_from_dict(strict_loads(json.dumps(data))) == event


def test_event_defaults_come_back_when_left_out() -> None:
    event = event_from_dict({"text": "typed by hand", "final": False, "t": 3})
    assert event == TranscriptEvent(text="typed by hand", final=False, t=3.0)
    assert isinstance(event.t, float)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "Jev sagt: „Größe“ ist kein Maß – naïve café",
        "日本語のスライド 🎤 שלום",
        'quotes " and \\ backslashes and \n newlines \t tabs   separators',
        "\x00 control \x1f characters",
        "word " * 20000,
    ],
    ids=["empty", "spaces", "accents", "scripts-and-emoji", "escapes", "control", "very-long"],
)
def test_text_of_any_kind_round_trips_through_a_file(tmp_path: Path, text: str) -> None:
    path = tmp_path / "talk.jsonl"
    event = TranscriptEvent(text=text, final=True, t=1.0, utterance=1)
    record = make_tick(state={"just_said": text}, error=text)
    with Recorder(path) as recorder:
        recorder.transcript(event)
        recorder.tick(record)
    raw = path.read_bytes()
    assert raw.count(b"\n") == 2, "one line per record, whatever the text holds"
    lines = read_recording(path)
    assert event_from_dict(lines[0]) == event
    assert tick_from_dict(lines[1]) == record


def test_half_an_emoji_does_not_lose_the_line(tmp_path: Path) -> None:
    # A browser can cut an emoji in two. Such text is not valid UTF-8, and it must still be recorded.
    path = tmp_path / "talk.jsonl"
    event = TranscriptEvent(text="cut here \ud83c", final=False, t=2.0)
    with Recorder(path) as recorder:
        recorder.transcript(event)
        assert recorder.dropped == 0
    assert event_from_dict(read_recording(path)[0]) == event


check = hypothesis_settings(max_examples=150, derandomize=True, deadline=None, database=None)
"""The same examples on every run, no deadline and no example database: a slow machine cannot fail a test."""

_json_values = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(min_value=-(2**53), max_value=2**53)
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=20),
    lambda children: st.lists(children, max_size=4) | st.dictionaries(st.text(max_size=8), children, max_size=4),
    max_leaves=12,
)
_numbers = st.floats(allow_nan=False, allow_infinity=False, width=64)
_ids = st.text(min_size=1, max_size=12)
_offers = st.builds(
    ComposedOffer,
    blocks=st.lists(_ids, max_size=4).map(tuple),
    layout=_ids,
    headline=st.text(max_size=12),
    made_at=_numbers,
)
_decisions = st.builds(
    Decision,
    action=st.sampled_from(["stay", "advance", "jump", "offer_composed"]),
    rule=_ids,
    reason=st.text(max_size=60),
    target=st.none() | _ids,
    evidence=st.dictionaries(st.text(max_size=10), _numbers, max_size=4),
    offer=st.none() | _offers,
)
_tray_items = st.builds(
    TrayItem,
    slot=st.sampled_from(["current", "next", "other", "composed"]),
    slide=_ids,
    title=st.text(max_size=30),
    score=st.none() | st.floats(min_value=0.0, max_value=1.0),
)
_ticks = st.builds(
    TickRecord,
    n=st.integers(min_value=0, max_value=10**6),
    t=_numbers,
    mode=st.sampled_from(["talk", "qa"]),
    on_screen=_ids,
    state=st.dictionaries(st.text(max_size=8), _json_values, max_size=4),
    question_keys=st.lists(_ids, max_size=6).map(tuple),
    answers=st.dictionaries(_ids, st.dictionaries(st.text(max_size=8), _json_values, max_size=4), max_size=4),
    decision=_decisions,
    tray=st.lists(_tray_items, max_size=4).map(tuple),
    latency_ms=st.none() | st.floats(min_value=0.0, max_value=1e6),
    input_tokens=st.none() | st.integers(min_value=0, max_value=10**7),
    simulated=st.booleans(),
    error=st.text(max_size=40),
)


@check
@given(record=_ticks)
def test_any_tick_round_trips_through_strict_json(record: TickRecord) -> None:
    text = json.dumps(tick_to_dict(record), allow_nan=False, ensure_ascii=False)
    assert tick_from_dict(strict_loads(text)) == record


@check
@given(
    event=st.builds(
        TranscriptEvent,
        text=st.text(max_size=200),
        final=st.booleans(),
        t=_numbers,
        utterance=st.integers(min_value=-(10**6), max_value=10**6),
        source=st.text(max_size=12),
    )
)
def test_any_event_round_trips_through_strict_json(event: TranscriptEvent) -> None:
    text = json.dumps(event_to_dict(event), allow_nan=False)
    assert event_from_dict(strict_loads(text)) == event


# ------------------------------------------------------------------- strict JSON


def test_a_number_that_json_cannot_carry_is_written_as_null(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    record = make_tick(
        answers={
            "still_on_topic": {"type": "noul", "noul": float("nan")},
            "started__types": {"type": "noul", "noul": float("inf")},
            "started__limits": {"type": "noul", "noul": float("-inf")},
            "started__end": {"type": "noul", "noul": 0.25},
        },
        latency_ms=float("nan"),
    )
    with Recorder(path) as recorder:
        recorder.tick(record)
        assert recorder.dropped == 0
    text = path.read_text(encoding="utf-8")
    assert "NaN" not in text and "Infinity" not in text
    (line,) = file_lines(path)  # parses strictly, so it holds no NaN
    assert line["answers"]["still_on_topic"] == {"type": "noul", "noul": None}
    assert line["answers"]["started__types"]["noul"] is None
    assert line["answers"]["started__limits"]["noul"] is None
    assert line["answers"]["started__end"]["noul"] == 0.25
    assert line["latency_ms"] is None
    assert tick_from_dict(line).latency_ms is None


def test_evidence_that_is_not_a_number_is_left_out_on_the_way_back() -> None:
    decision = Decision("stay", "stay", "Nothing is clear enough.", evidence={"good": 0.5, "bad": float("nan")})
    data = tick_to_dict(make_tick(decision=decision))
    assert data["decision"]["evidence"] == {"good": 0.5, "bad": None}
    assert tick_from_dict(data).decision.evidence == {"good": 0.5}


def test_reading_refuses_nan_in_a_file(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    path.write_text('{"kind":"show","t":1.0,"slide":"a"}\n{"kind":"show","t":NaN,"slide":"b"}\n{"kind":"x","t":3}\n')
    with pytest.raises(ValueError) as caught:
        read_recording(path)
    assert "line 2" in str(caught.value)


def test_reading_refuses_a_number_too_large_for_json(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    path.write_text('{"kind":"show","t":1e999,"slide":"a"}\n{"kind":"x","t":3}\n')
    with pytest.raises(ValueError, match="line 1"):
        read_recording(path)


# -------------------------------------------------------------- the no-op recorder


def test_a_recorder_without_a_path_records_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    recorder = Recorder(None)
    results = [
        recorder.meta(settings=make_settings(), deck=make_deck(), simulated=True, model="simulated"),
        recorder.transcript(TranscriptEvent("hello", True, 1.0)),
        recorder.tick(make_tick()),
        recorder.show(t=1.0, slide="price", cause="rule", rule="handoff", reason="You handed off."),
        recorder.key(t=2.0, action="next", slide="types"),
        recorder.mode(t=3.0, mode="qa"),
        recorder.pause(t=4.0, paused=True),
        recorder.composed(t=5.0, event="offered", offer=make_offer()),
        recorder.close(),
        recorder.close(),
    ]
    assert results == [None] * len(results)
    assert recorder.path is None
    assert recorder.lines == 0 and recorder.dropped == 0 and recorder.error == ""
    assert list(tmp_path.iterdir()) == [], "a recorder without a path must not create a file"
    with Recorder(None) as inside:
        assert inside.path is None


# ------------------------------------------------------------------ writing a file


def test_the_parent_folder_is_created(tmp_path: Path) -> None:
    path = tmp_path / "recordings" / "2026" / "rehearsal.jsonl"
    recorder = Recorder(path)
    try:
        assert path.parent.is_dir()
        assert path.is_file()
        assert recorder.path == path
    finally:
        recorder.close()


def test_a_path_given_as_text_works(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    with Recorder(str(path)) as recorder:
        recorder.pause(t=1.0, paused=True)
    assert read_recording(str(path)) == [{"kind": "pause", "t": 1.0, "paused": True}]


def test_every_line_can_be_read_while_the_recorder_is_still_open(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    recorder = Recorder(path)
    try:
        recorder.meta(settings=make_settings(), deck=make_deck(), simulated=False, model="jev-latest")
        assert [line["kind"] for line in read_recording(path)] == ["meta"]
        recorder.transcript(TranscriptEvent("first words", False, 0.5))
        assert [line["kind"] for line in read_recording(path)] == ["meta", "transcript"]
        recorder.tick(make_tick())
        recorder.show(t=42.25, slide="types", cause="key")
        raw = path.read_bytes()
        assert raw.endswith(b"\n"), "a line is written whole, with its line end"
        assert [line["kind"] for line in read_recording(path)] == ["meta", "transcript", "tick", "show"]
        assert recorder.lines == 4
    finally:
        recorder.close()
    assert len(read_recording(path)) == 4, "closing adds nothing and loses nothing"


def test_the_meta_line(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    settings = make_settings(thresholds={"next_started": 0.8}, timers={"cooldown_s": 2.5})
    with Recorder(path) as recorder:
        recorder.meta(
            settings=settings,
            deck=make_deck(),
            simulated=False,
            model="jev-latest",
            started_wall="2026-11-25T10:00:00+01:00",
        )
    (line,) = file_lines(path)
    assert line == {
        "kind": "meta",
        "t": 0.0,
        "version": 1,
        "started": "2026-11-25T10:00:00+01:00",
        "jev": "live",
        "model": "jev-latest",
        "settings": settings_to_dict(settings),
        "slides": list(SLIDE_IDS),
        "first": "intro",
    }
    assert VERSION == 1
    assert line["settings"]["thresholds"]["next_started"] == 0.8
    assert line["settings"]["timers"]["cooldown_s"] == 2.5


def test_the_meta_line_says_when_the_answers_are_simulated(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    with Recorder(path) as recorder:
        recorder.meta(settings=make_settings(), deck=make_deck(), simulated=True, model="simulated")
    (line,) = file_lines(path)
    assert line["jev"] == "simulated"
    assert line["started"] == ""


def test_the_other_lines(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    offer = make_offer()
    with Recorder(path) as recorder:
        recorder.transcript(TranscriptEvent("so the price", False, 0.25, utterance=3, source="chrome", page=2))
        recorder.show(t=1.0, slide="price", cause="rule", rule="handoff", reason='You handed off to "What It Costs".')
        recorder.show(t=2.0, slide="types", cause="key")
        recorder.key(t=2.0, action="next", slide="types")
        recorder.mode(t=3.0, mode="qa")
        recorder.pause(t=4.0, paused=True)
        recorder.pause(t=5.0, paused=False)
        recorder.composed(t=41.5, event="offered", offer=offer)
        recorder.composed(t=50.0, event="accepted", offer=offer)
        recorder.composed(t=60.0, event="dismissed")
        recorder.composed(t=99.0, event="expired", offer=None)
    offer_dict = {"blocks": ["b-price", "b-speed"], "layout": "numbers", "headline": "h-numbers", "made_at": 41.5}
    assert file_lines(path) == [
        {
            "kind": "transcript",
            "t": 0.25,
            "text": "so the price",
            "final": False,
            "utterance": 3,
            "source": "chrome",
            "page": 2,
        },
        {
            "kind": "show",
            "t": 1.0,
            "slide": "price",
            "cause": "rule",
            "rule": "handoff",
            "reason": 'You handed off to "What It Costs".',
        },
        {"kind": "show", "t": 2.0, "slide": "types", "cause": "key", "rule": "", "reason": ""},
        {"kind": "key", "t": 2.0, "action": "next", "slide": "types"},
        {"kind": "mode", "t": 3.0, "mode": "qa"},
        {"kind": "pause", "t": 4.0, "paused": True},
        {"kind": "pause", "t": 5.0, "paused": False},
        {"kind": "composed", "t": 41.5, "event": "offered", "offer": offer_dict},
        {"kind": "composed", "t": 50.0, "event": "accepted", "offer": offer_dict},
        {"kind": "composed", "t": 60.0, "event": "dismissed", "offer": None},
        {"kind": "composed", "t": 99.0, "event": "expired", "offer": None},
    ]


def test_every_line_has_a_kind_and_a_time_and_lines_keep_their_order(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    with Recorder(path) as recorder:
        recorder.meta(settings=make_settings(), deck=make_deck(), simulated=True, model="simulated")
        recorder.transcript(TranscriptEvent("words", True, 1.0))
        recorder.tick(make_tick())
        recorder.show(t=3.0, slide="price", cause="sync")
        recorder.key(t=4.0, action="prev", slide="intro")
        recorder.mode(t=5.0, mode="talk")
        recorder.pause(t=6.0, paused=True)
        recorder.composed(t=7.0, event="expired")
        # Out of order on purpose: the recorder writes what it is handed, in the order it is handed it.
        recorder.pause(t=0.5, paused=False)
    lines = read_recording(path)
    assert [line["kind"] for line in lines] == [*KINDS, "pause"]
    assert [line["t"] for line in lines] == [0.0, 1.0, 42.25, 3.0, 4.0, 5.0, 6.0, 7.0, 0.5]
    assert all(isinstance(line["t"], float) for line in lines)


def test_the_same_thing_recorded_twice_is_two_lines(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    event = TranscriptEvent("again", True, 1.0)
    with Recorder(path) as recorder:
        recorder.transcript(event)
        recorder.transcript(event)
        recorder.tick(make_tick())
        recorder.tick(make_tick())
    lines = read_recording(path)
    assert len(lines) == 4
    assert lines[0] == lines[1] and lines[2] == lines[3]


def test_close_is_safe_twice_and_nothing_is_written_after_it(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    recorder = Recorder(path)
    recorder.pause(t=1.0, paused=True)
    recorder.close()
    recorder.close()
    recorder.pause(t=2.0, paused=False)
    recorder.tick(make_tick())
    recorder.meta(settings=make_settings(), deck=make_deck(), simulated=True, model="simulated")
    assert read_recording(path) == [{"kind": "pause", "t": 1.0, "paused": True}]
    assert recorder.lines == 1


def test_the_recorder_is_a_context_manager_that_closes_on_an_error(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    with pytest.raises(RuntimeError, match="the talk went wrong"):
        with Recorder(path) as recorder:
            recorder.key(t=1.0, action="next", slide="price")
            raise RuntimeError("the talk went wrong")
    recorder.key(t=2.0, action="next", slide="types")  # closed: this must not be written
    assert read_recording(path) == [{"kind": "key", "t": 1.0, "action": "next", "slide": "price"}]


def test_an_earlier_recording_is_moved_aside_not_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    with Recorder(path) as first:
        first.pause(t=1.0, paused=True)
    assert first.previous is None
    with Recorder(path) as second:
        second.pause(t=2.0, paused=False)
    assert second.previous == tmp_path / "talk.1.jsonl"
    with Recorder(path) as third:
        third.mode(t=3.0, mode="qa")
    assert third.previous == tmp_path / "talk.2.jsonl"
    assert read_recording(tmp_path / "talk.1.jsonl") == [{"kind": "pause", "t": 1.0, "paused": True}]
    assert read_recording(tmp_path / "talk.2.jsonl") == [{"kind": "pause", "t": 2.0, "paused": False}]
    assert read_recording(path) == [{"kind": "mode", "t": 3.0, "mode": "qa"}]


def test_an_empty_file_at_the_path_is_reused(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    path.touch()
    with Recorder(path) as recorder:
        recorder.pause(t=1.0, paused=True)
    assert recorder.previous is None
    assert sorted(item.name for item in tmp_path.iterdir()) == ["talk.jsonl"]


def test_a_path_that_cannot_be_opened_fails_at_the_start(tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("a file where a folder is needed")
    with pytest.raises(OSError):
        Recorder(blocker / "talk.jsonl")


# ------------------------------------------------------- a recording never stops a talk


def test_a_line_that_is_not_json_is_left_out_and_the_talk_goes_on(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "talk.jsonl"
    with caplog.at_level(logging.ERROR, logger="director.recorder"):
        with Recorder(path) as recorder:
            recorder.pause(t=1.0, paused=True)
            recorder.tick(make_tick(state={"just_said": {SECRET, "a set is not JSON"}}))
            recorder.tick(make_tick(state={"just_said": object()}))
            recorder.pause(t=2.0, paused=False)
            assert recorder.dropped == 2
            assert recorder.lines == 2
            assert recorder.error == ""
    assert read_recording(path) == [
        {"kind": "pause", "t": 1.0, "paused": True},
        {"kind": "pause", "t": 2.0, "paused": False},
    ]
    assert caplog.records, "a line that was left out must be logged"
    assert SECRET not in caplog.text, "the log names the type of the value, never the value"


def test_tick_to_dict_says_what_it_cannot_write() -> None:
    with pytest.raises(TypeError) as caught:
        tick_to_dict(make_tick(state={"just_said": {SECRET}}))
    assert "set" in str(caught.value)
    assert SECRET not in str(caught.value)


def test_a_full_disk_stops_the_recording_and_not_the_talk() -> None:
    full = Path("/dev/full")
    if not full.exists():
        pytest.skip("this system has no /dev/full to stand in for a full disk")
    recorder = Recorder(full)
    try:
        recorder.pause(t=1.0, paused=True)  # must not raise
        assert recorder.lines == 0
        assert recorder.error != ""
        assert "line 1" in recorder.error
        first_error = recorder.error
        recorder.tick(make_tick())  # the recording has stopped: still no exception
        assert recorder.lines == 0
        assert recorder.error == first_error
    finally:
        recorder.close()
        recorder.close()


def test_lines_from_two_threads_never_mix(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    per_thread = 200
    with Recorder(path) as recorder:

        def write(source: str) -> None:
            for number in range(per_thread):
                recorder.transcript(TranscriptEvent("word " * 50, False, float(number), number, source))

        threads = [threading.Thread(target=write, args=(name,)) for name in ("one", "two", "three")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert recorder.lines == 3 * per_thread
    lines = read_recording(path)
    assert len(lines) == 3 * per_thread
    for name in ("one", "two", "three"):
        mine = [line["utterance"] for line in lines if line["source"] == name]
        assert mine == list(range(per_thread)), "each thread's lines are whole and in its own order"


# -------------------------------------------------------------------- no API key


def test_meta_takes_no_free_form_fields(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    with Recorder(path) as recorder:
        with pytest.raises(TypeError):
            recorder.meta(  # type: ignore[call-arg]
                settings=make_settings(), deck=make_deck(), simulated=False, model="jev-latest", api_key=SECRET
            )
        with pytest.raises(TypeError):
            recorder.meta(make_settings(), make_deck(), False, "jev-latest")  # type: ignore[misc]
    assert path.read_bytes() == b""


def test_the_environment_never_reaches_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TYPESAFE_API_KEY", "TYPESAFE_KEY", "API_KEY"):
        monkeypatch.setenv(name, SECRET)
    path = tmp_path / "talk.jsonl"
    with Recorder(path) as recorder:
        recorder.meta(settings=make_settings(), deck=make_deck(), simulated=False, model="jev-latest")
        recorder.transcript(TranscriptEvent("the key is never spoken", True, 1.0))
        recorder.tick(make_tick())
        recorder.show(t=2.0, slide="price", cause="rule", rule="handoff", reason="You handed off.")
        recorder.key(t=3.0, action="next", slide="types")
        recorder.mode(t=4.0, mode="qa")
        recorder.pause(t=5.0, paused=True)
        recorder.composed(t=6.0, event="offered", offer=make_offer())
    text = path.read_text(encoding="utf-8")
    assert SECRET not in text
    (meta, *_rest) = file_lines(path)
    assert set(meta) == {"kind", "t", "version", "started", "jev", "model", "settings", "slides", "first"}
    for section, values in meta["settings"].items():
        for name in values:
            assert "key" not in name.lower() and "token" not in name.lower().replace("tokens", ""), (section, name)


# -------------------------------------------------------------------- reading back


def test_a_cut_off_last_line_is_skipped(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    with Recorder(path) as recorder:
        recorder.pause(t=1.0, paused=True)
        recorder.tick(make_tick())
    whole = path.read_bytes()
    record = make_tick()
    for cut in (1, 2, 10, len(whole) // 3):
        path.write_bytes(whole + json.dumps(tick_to_dict(record)).encode()[:cut])
        lines = read_recording(path)
        assert [line["kind"] for line in lines] == ["pause", "tick"], f"cut after {cut} bytes"
        assert tick_from_dict(lines[1]) == record


def test_a_last_line_cut_inside_a_character_is_skipped(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    good = b'{"kind":"pause","t":1.0,"paused":true}\n'
    path.write_bytes(good + '{"kind":"transcript","text":"caf'.encode() + "é".encode()[:1])
    assert read_recording(path) == [{"kind": "pause", "t": 1.0, "paused": True}]


def test_a_file_that_is_one_cut_off_line_reads_as_empty(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    path.write_text('{"kind":"meta","t":0.0,"vers')
    assert read_recording(path) == []


def test_a_broken_line_in_the_middle_raises_with_its_line_number(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    path.write_text(
        '{"kind":"pause","t":1.0,"paused":true}\n'
        '{"kind":"pause","t":2.0,"pau\n'
        '{"kind":"pause","t":3.0,"paused":false}\n'
    )
    with pytest.raises(ValueError) as caught:
        read_recording(path)
    assert isinstance(caught.value, RecordingError)
    assert caught.value.line == 2
    assert "line 2" in str(caught.value)
    assert "—" not in str(caught.value)


def test_a_broken_first_line_followed_by_a_good_one_raises(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    path.write_text('not json at all\n{"kind":"pause","t":1.0,"paused":true}\n')
    with pytest.raises(ValueError, match="line 1"):
        read_recording(path)


def test_a_line_that_is_json_but_not_an_object_is_broken(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    path.write_text('[1, 2, 3]\n{"kind":"pause","t":1.0,"paused":true}\n')
    with pytest.raises(ValueError, match="line 1"):
        read_recording(path)
    path.write_text('{"kind":"pause","t":1.0,"paused":true}\n"just text"\n')
    assert read_recording(path) == [{"kind": "pause", "t": 1.0, "paused": True}]


def test_empty_lines_are_ignored_and_do_not_shift_line_numbers(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    path.write_text('\n{"kind":"pause","t":1.0,"paused":true}\n\n   \n{"kind":"mode","t":2.0,"mode":"qa"}\n\n')
    assert [line["kind"] for line in read_recording(path)] == ["pause", "mode"]
    path.write_text('\n{"kind":"pause","t":1.0,"paused":true}\n\n{broken\n\n{"kind":"mode","t":2.0,"mode":"qa"}\n')
    with pytest.raises(ValueError, match="line 4"):
        read_recording(path)


def test_an_empty_file_reads_as_no_lines(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    path.write_bytes(b"")
    assert read_recording(path) == []


def test_a_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        read_recording(tmp_path / "never-recorded.jsonl")


def test_a_byte_order_mark_and_windows_line_ends_are_accepted(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    path.write_bytes(b'\xef\xbb\xbf{"kind":"pause","t":1.0,"paused":true}\r\n{"kind":"mode","t":2.0,"mode":"qa"}\r\n')
    assert read_recording(path) == [
        {"kind": "pause", "t": 1.0, "paused": True},
        {"kind": "mode", "t": 2.0, "mode": "qa"},
    ]


def test_a_last_line_without_a_line_end_is_read_when_it_is_whole(tmp_path: Path) -> None:
    path = tmp_path / "talk.jsonl"
    path.write_text('{"kind":"pause","t":1.0,"paused":true}\n{"kind":"mode","t":2.0,"mode":"qa"}')
    assert [line["kind"] for line in read_recording(path)] == ["pause", "mode"]


# ------------------------------------------------------- reading a damaged object


@pytest.mark.parametrize(
    "missing", ["n", "t", "mode", "on_screen", "state", "question_keys", "answers", "decision", "tray"]
)
def test_a_tick_without_a_required_field_is_refused(missing: str) -> None:
    data = tick_to_dict(make_tick())
    del data[missing]
    with pytest.raises(ValueError) as caught:
        tick_from_dict(data)
    assert f'"{missing}"' in str(caught.value)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("n", 1.5),
        ("n", True),
        ("t", "soon"),
        ("t", True),
        ("t", None),
        ("mode", "karaoke"),
        ("on_screen", 3),
        ("state", []),
        ("question_keys", "still_on_topic"),
        ("question_keys", ["ok", 3]),
        ("answers", None),
        ("decision", "stay"),
        ("tray", {}),
        ("tray", ["current"]),
        ("latency_ms", "fast"),
        ("input_tokens", 12.5),
        ("simulated", "no"),
        ("error", None),
        ("model", None),
        ("model", 14),
    ],
)
def test_a_tick_with_a_field_of_the_wrong_type_is_refused(field: str, value: Any) -> None:
    data = tick_to_dict(make_tick())
    data[field] = value
    with pytest.raises(ValueError) as caught:
        tick_from_dict(data)
    assert f'"{field}"' in str(caught.value) or "tray item" in str(caught.value)
    assert "—" not in str(caught.value)


@pytest.mark.parametrize(
    ("where", "field", "value"),
    [
        ("decision", "action", "leap"),
        ("decision", "rule", None),
        ("decision", "target", 4),
        ("decision", "evidence", {"ticks": "two"}),
        ("decision", "evidence", {"ticks": True}),
        ("decision", "offer", "numbers"),
        ("offer", "blocks", "b-price"),
        ("offer", "made_at", None),
        ("tray", "slot", "middle"),
        ("tray", "score", "high"),
    ],
)
def test_a_damaged_nested_object_is_refused(where: str, field: str, value: Any) -> None:
    data = tick_to_dict(make_tick())
    target = {"decision": data["decision"], "offer": data["decision"]["offer"], "tray": data["tray"][0]}[where]
    target[field] = value
    with pytest.raises(ValueError):
        tick_from_dict(data)


def test_optional_tick_fields_take_their_defaults() -> None:
    data = tick_to_dict(make_tick())
    for name in ("latency_ms", "input_tokens", "simulated", "error", "model"):
        del data[name]
    back = tick_from_dict(data)
    assert (back.latency_ms, back.input_tokens, back.simulated, back.error, back.model) == (None, None, False, "", "")


def test_a_tick_keeps_the_model_that_answered_and_an_older_recording_without_it_still_loads() -> None:
    """`jev-latest` is an alias, so the recording says which model gave each answer."""
    record = make_tick(model="jev-1.14.0")
    data = tick_to_dict(record)
    assert data["model"] == "jev-1.14.0"
    assert tick_from_dict(json.loads(json.dumps(data))) == record
    assert tick_to_dict(make_tick())["model"] == "", "a tick whose request failed names no model"
    older = {name: value for name, value in data.items() if name != "model"}
    assert tick_from_dict(older).model == ""
    assert tick_from_dict(older) == make_tick()


def test_a_line_of_another_kind_is_not_a_tick_or_an_event() -> None:
    with pytest.raises(ValueError):
        tick_from_dict(event_to_dict(TranscriptEvent("words", True, 1.0)))
    with pytest.raises(ValueError):
        event_from_dict(tick_to_dict(make_tick()))
    with pytest.raises(ValueError):
        tick_from_dict(["not", "an", "object"])  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "data",
    [
        {"final": True, "t": 1.0},
        {"text": "words", "t": 1.0},
        {"text": "words", "final": True},
        {"text": "words", "final": 1, "t": 1.0},
        {"text": "words", "final": True, "t": "1.0"},
        {"text": "words", "final": True, "t": 1.0, "utterance": 1.5},
        {"text": "words", "final": True, "t": 1.0, "source": 7},
        {"text": None, "final": True, "t": 1.0},
    ],
)
def test_a_damaged_event_is_refused(data: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        event_from_dict(data)


def test_whole_number_times_come_back_as_floats() -> None:
    data = tick_to_dict(make_tick())
    data["t"] = 42
    data["latency_ms"] = 80
    back = tick_from_dict(data)
    assert back.t == 42.0 and isinstance(back.t, float)
    assert back.latency_ms == 80.0 and isinstance(back.latency_ms, float)
    assert not math.isnan(back.t)
