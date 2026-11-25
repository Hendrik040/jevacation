"""Tests of director/bench/results.py: the result file of a benchmark run."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from director.bench import results
from director.bench.results import (
    PairDelay,
    ResultError,
    engine_events,
    format_pair_delay,
    load,
    pairwise_delay,
    result_filename,
    save,
    score_result,
    validate,
)
from director.types import TranscriptEvent

NOW = datetime(2026, 11, 25, 16, 37, 30, 123000, tzinfo=timezone.utc)


def ev(t: float, text: str, final: bool, utterance: int) -> dict[str, Any]:
    return {"t": t, "text": text, "final": final, "utterance": utterance}


def body(**changes: Any) -> dict[str, Any]:
    """A valid posted body with two engines that heard the same short passage."""
    data: dict[str, Any] = {
        "version": 1,
        "label": "Kitchen, laptop mic",
        "started": "2026-11-25T16:37:30.123Z",
        "user_agent": "Mozilla/5.0 Chrome/158",
        "seconds": 12.5,
        "passage": "Jev picks the slide. Noul is a yes or no.",
        "terms": ["Jev", "Noul"],
        "engines": {
            "chrome": {
                "events": [
                    ev(1.0, "jeff picks", False, 1),
                    ev(2.0, "Jev picks the slide", True, 1),
                    ev(3.0, "Noul is a yes", False, 2),
                    ev(4.0, "Noul is a yes or no", True, 2),
                ],
                "statuses": [
                    {"t": 0.0, "state": "starting", "detail": ""},
                    {"t": 0.2, "state": "listening", "detail": ""},
                ],
                "capabilities": {"supported": True},
                "error": "",
            },
            "whisper": {
                "events": [
                    ev(1.5, "Jev", False, 1),
                    ev(2.5, "Jev picks the slide.", True, 1),
                    ev(4.5, "Null is a yes or no.", True, 2),
                ],
                "statuses": [],
                "capabilities": {},
                "error": "",
            },
        },
    }
    data.update(changes)
    return data


# ------------------------------------------------------------------- validation


def test_a_valid_body_passes_and_comes_back_clean() -> None:
    clean = validate(body())
    assert clean["engines"]["chrome"]["events"][1] == ev(2.0, "Jev picks the slide", True, 1)
    assert clean["seconds"] == 12.5
    assert set(clean) == {"version", "label", "started", "user_agent", "seconds", "passage", "terms", "engines"}


def test_an_engine_that_did_not_run_is_valid() -> None:
    data = body()
    data["engines"]["whisper"] = {"events": [], "statuses": [], "capabilities": {}, "error": "No server."}
    assert validate(data)["engines"]["whisper"]["error"] == "No server."


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d.pop("passage"), "missing the field 'passage'"),
        (lambda d: d.update(extra=1), "does not know: 'extra'"),
        (lambda d: d.update(version=2), "'version' must be 1"),
        (lambda d: d.update(version=True), "'version' must be 1"),
        (lambda d: d.update(label=5), "'label' must be text"),
        (lambda d: d.update(label="x" * 201), "'label' is longer than 200"),
        (lambda d: d.update(started="yesterday"), "'started' must be a time in ISO 8601"),
        (lambda d: d.update(seconds=-1), "'seconds' must be a number"),
        (lambda d: d.update(seconds="12"), "'seconds' must be a number"),
        (lambda d: d.update(seconds=float("nan")), "'seconds' must be a number"),
        (lambda d: d.update(terms="Jev"), "'terms' must be a list of texts"),
        (lambda d: d.update(terms=["Jev", 3]), "'terms' must be a list of texts"),
        (lambda d: d.update(engines={}), "at least one engine"),
        (lambda d: d.update(engines=[]), "at least one engine"),
        (lambda d: d["engines"].update({"../x": d["engines"]["chrome"]}), "engine name may hold only"),
        (lambda d: d["engines"]["chrome"].pop("error"), "engine 'chrome' is missing the field 'error'"),
        (lambda d: d["engines"]["chrome"].update(events={}), "'events' must be a list"),
        (lambda d: d["engines"]["chrome"].update(statuses=None), "'statuses' must be a list"),
        (lambda d: d["engines"]["chrome"].update(capabilities=[]), "'capabilities' must be a JSON object"),
        (lambda d: d["engines"]["chrome"]["events"][0].update(t=-0.1), "Event 1 of the engine 'chrome' field 't'"),
        (lambda d: d["engines"]["chrome"]["events"][0].update(t=None), "Event 1 of the engine 'chrome' field 't'"),
        (lambda d: d["engines"]["chrome"]["events"][1].update(final=1), "Event 2 of the engine 'chrome' field 'final'"),
        (lambda d: d["engines"]["chrome"]["events"][1].update(text=None), "field 'text' must be text"),
        (lambda d: d["engines"]["chrome"]["events"][1].update(utterance=1.5), "field 'utterance' must be a whole"),
        (lambda d: d["engines"]["chrome"]["events"][1].update(utterance=-1), "field 'utterance' must be a whole"),
        (lambda d: d["engines"]["chrome"]["events"][1].update(utterance=True), "field 'utterance' must be a whole"),
        (lambda d: d["engines"]["chrome"]["events"][1].update(source="x"), "does not know: 'source'"),
        (lambda d: d["engines"]["chrome"]["events"][2].update(t=0.5), "not in the order in which they arrived"),
        (lambda d: d["engines"]["chrome"]["statuses"][0].update(state="busy"), "field 'state' must be one of"),
        (lambda d: d["engines"]["chrome"]["statuses"].append("x"), "Status 3 of the engine 'chrome' must be"),
    ],
)
def test_each_wrong_field_is_named(change: Any, message: str) -> None:
    data = body()
    change(data)
    with pytest.raises(ResultError) as caught:
        validate(data)
    assert message in str(caught.value)
    assert str(caught.value).endswith(".")


def test_not_an_object_is_refused() -> None:
    for value in (None, [], "text", 3):
        with pytest.raises(ResultError, match="must be a JSON object"):
            validate(value)


def test_equal_times_are_in_order() -> None:
    data = body()
    data["engines"]["chrome"]["events"][1]["t"] = 1.0
    validate(data)


def test_stored_form_needs_saved_at_and_source() -> None:
    with pytest.raises(ResultError, match="missing the field 'saved_at'"):
        validate(body(), stored=True)
    data = body(saved_at="2026-11-25T16:40:00.000Z", source="radio")
    with pytest.raises(ResultError, match="'source' must be one of page, wav"):
        validate(data, stored=True)
    data["source"] = "wav"
    assert validate(data, stored=True)["source"] == "wav"
    with pytest.raises(ResultError, match="does not know: 'saved_at'"):
        validate(data)


# ------------------------------------------------------------------- storing


def test_save_and_load_round_trip(tmp_path: Path) -> None:
    path = save(body(), tmp_path / "bench-results", source="page", now=NOW)
    assert path.name == "20261125T163730Z-kitchen-laptop-mic.json"
    stored = load(path)
    assert stored["saved_at"] == "2026-11-25T16:37:30.123Z"
    assert stored["source"] == "page"
    expected = validate(body())
    assert {k: v for k, v in stored.items() if k not in ("saved_at", "source")} == expected


def test_the_file_name_never_comes_from_the_request_as_a_path(tmp_path: Path) -> None:
    folder = tmp_path / "out"
    path = save(body(label="../../etc/passwd\x00 ünïcode"), folder, source="page", now=NOW)
    assert path.parent == folder
    assert path.name == "20261125T163730Z-etc-passwd-n-code.json"
    assert list(folder.iterdir()) == [path]


def test_without_a_label_the_engine_names_are_used() -> None:
    assert result_filename(body(label=""), NOW) == "20261125T163730Z-chrome-whisper.json"
    assert result_filename(body(label="!!!"), NOW) == "20261125T163730Z-chrome-whisper.json"


def test_a_long_label_is_cut() -> None:
    name = result_filename(body(label="word " * 50), NOW)
    assert len(name) <= len("20261125T163730Z-") + 40 + len(".json")
    assert not name.endswith("-.json")


def test_two_results_in_the_same_second_both_survive(tmp_path: Path) -> None:
    first = save(body(), tmp_path, source="page", now=NOW)
    second = save(body(), tmp_path, source="wav", now=NOW)
    assert first != second
    assert second.name == "20261125T163730Z-kitchen-laptop-mic-2.json"
    assert load(first)["source"] == "page" and load(second)["source"] == "wav"


def test_save_refuses_a_bad_body_and_writes_nothing(tmp_path: Path) -> None:
    with pytest.raises(ResultError):
        save(body(version=3), tmp_path / "x", source="page", now=NOW)
    assert not (tmp_path / "x").exists() or not list((tmp_path / "x").iterdir())
    with pytest.raises(ResultError, match="source"):
        save(body(), tmp_path, source="tape", now=NOW)


def test_load_errors_are_plain(tmp_path: Path) -> None:
    with pytest.raises(ResultError, match="does not exist"):
        load(tmp_path / "none.json")
    with pytest.raises(ResultError, match="is a folder"):
        load(tmp_path)
    broken = tmp_path / "b.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(ResultError, match="does not hold JSON"):
        load(broken)
    binary = tmp_path / "bin.json"
    binary.write_bytes(b"\xff\xfe\x00\x01")
    with pytest.raises(ResultError, match="not text"):
        load(binary)
    posted_only = tmp_path / "p.json"
    posted_only.write_text(json.dumps(body()), encoding="utf-8")
    with pytest.raises(ResultError, match="not a usable result file.*saved_at"):
        load(posted_only)


def test_relative_path_inside_and_outside(tmp_path: Path) -> None:
    inside = tmp_path / "bench-results" / "a.json"
    assert results.relative_path(inside, tmp_path) == str(Path("bench-results") / "a.json")
    assert results.relative_path(Path("/"), tmp_path) == "/"


# ------------------------------------------------------------------- scoring


def test_engine_events_become_transcript_events() -> None:
    events = engine_events(validate(body()), "whisper")
    assert events[0] == TranscriptEvent(text="Jev", final=False, t=1.5, utterance=1, source="whisper")
    assert len(events) == 3


def test_scoring_two_engines() -> None:
    reports = score_result(validate(body()))
    chrome, whisper = reports
    assert chrome.engine == "chrome" and whisper.engine == "whisper"
    assert chrome.wer.errors == 0
    assert chrome.term_recall == 1.0
    # Whisper wrote "Null" for "Noul": one substitution, and the term was missed.
    assert whisper.wer.substitutions == 1 and whisper.wer.errors == 1
    assert [(t.term, t.found, t.expected) for t in whisper.terms] == [("Jev", 1, 1), ("Noul", 0, 1)]
    assert chrome.delay is None


def test_scoring_with_another_reference_and_terms() -> None:
    reports = score_result(
        validate(body()), reference="Jev picks the slide.", terms=["slide"], name_format="{engine} ({label})"
    )
    assert reports[0].engine == "chrome (Kitchen, laptop mic)"
    assert reports[0].wer.words == 4
    assert [t.term for t in reports[0].terms] == ["slide"]


def tev(t: float, text: str, final: bool, utterance: int) -> TranscriptEvent:
    return TranscriptEvent(text=text, final=final, t=t, utterance=utterance)


def test_pairwise_delay_by_hand() -> None:
    # Engine A shows "a b" at 1.0, finalises at 2.0, then "c d" at 3.0 and finalises at 4.0.
    a = [tev(1.0, "a b", False, 1), tev(2.0, "a b", True, 1), tev(3.0, "c d", False, 2), tev(4.0, "c d", True, 2)]
    # Engine B: "a" at 1.5, "a b" at 2.0 (b first shown at 2.0), final at 3.0; "c x d" final at 6.0, never interim.
    b = [tev(1.5, "a", False, 1), tev(2.0, "a b", False, 1), tev(3.0, "a b", True, 1), tev(6.0, "c x d", True, 2)]
    pair = pairwise_delay(a, b, ("A", "B"))
    # Common words: a (+0.5), b (+1.0), c (+3.0), d (+3.0). Median of 0.5, 1.0, 3.0, 3.0 = 2.0. p90 rank 4 = 3.0.
    assert pair == PairDelay("A", "B", 4, 2.0, 3.0, 4, 1.5, 2.0)
    # Finals: a +1.0, b +1.0, c +2.0, d +2.0: median 1.5, p90 2.0.


def test_pairwise_delay_skips_words_not_finalised_by_both() -> None:
    a = [tev(1.0, "one two", True, 1)]
    b = [tev(2.0, "one two", False, 1)]
    pair = pairwise_delay(a, b)
    assert pair.count == 2 and pair.first_median == 1.0
    assert pair.final_count == 0 and pair.final_median is None and pair.final_p90 is None
    assert "no common word was finalised" in format_pair_delay(pair)


def test_pairwise_delay_with_nothing_in_common() -> None:
    pair = pairwise_delay([tev(1.0, "alpha", True, 1)], [tev(1.0, "beta", True, 1)])
    assert pair.count == 0 and pair.first_median is None
    assert "nothing could be compared" in format_pair_delay(pair)
    assert pairwise_delay([], []).count == 0


def test_pairwise_delay_p90_uses_nearest_rank() -> None:
    words = " ".join(f"w{i}" for i in range(10))
    a = [tev(0.0, words, True, 1)]
    b = [tev(0.0, " ".join(f"w{i}" for i in range(k + 1)), False, 1) for k in range(10)]
    b = [TranscriptEvent(text=e.text, final=False, t=float(i), utterance=1) for i, e in enumerate(b)]
    pair = pairwise_delay(a, b)
    # Differences 0..9; nearest rank ceil(0.9 * 10) = 9 gives the 9th smallest value, 8.
    assert pair.first_p90 == 8.0
    assert pair.first_median == 4.5


def test_format_pair_delay_text() -> None:
    text = format_pair_delay(PairDelay("chrome", "whisper", 3, 0.25, 0.5, 2, -0.1, 0.0))
    assert "How much later whisper showed a word than chrome" in text
    assert "median +0.25 s, 90th percentile +0.50 s, over 3 words" in text
    assert "median -0.10 s" in text
    assert "Method:" in text


def test_validation_does_not_change_the_input() -> None:
    data = body()
    before = copy.deepcopy(data)
    validate(data)
    assert data == before
