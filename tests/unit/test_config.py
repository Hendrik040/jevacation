"""Tests for director/config.py and the settings.toml in the repository root.

The docstrings of config.py are the specification: every value has a default, a key the loader
does not know is an error, and every wrong value is a SettingsError that names the key and says
what is allowed.
"""

from __future__ import annotations

import dataclasses
import json
import math
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest

from director import keys, rules
from director.config import (
    Compose,
    Jev,
    Settings,
    SettingsError,
    Thresholds,
    Tick,
    Timers,
    Window,
    load_settings,
    settings_from_dict,
    settings_to_dict,
)

ROOT = Path(__file__).resolve().parents[2]
SETTINGS_TOML = ROOT / "settings.toml"

DOCUMENTED_DEFAULTS: dict[str, dict[str, Any]] = {
    "thresholds": {
        "yes_above": 0.7,
        "no_below": 0.3,
        "still_on_topic": 0.7,
        "handoff": 0.7,
        "asked_next": 0.7,
        "next_started": 0.7,
        "next_ticks": 2,
        "finished_next_started": 0.5,
        "other_started": 0.85,
        "other_ticks": 3,
        "other_lead": 0.2,
        "other_reach": 3,
        "covered_at": 0.375,
        "no_slide_above": 0.85,
        "block_about": 0.7,
        "block_ticks": 3,
        "blocks_min": 2,
        "fits": 0.7,
    },
    "timers": {"min_on_screen_s": 6.0, "cooldown_s": 4.0, "manual_hold_s": 10.0},
    "tick": {"floor_s": 0.4, "timeout_s": 2.0, "errors_before_manual": 5, "qa_settle_s": 1.0},
    "window": {
        "just_said_s": 12.0,
        "just_said_min_words": 6,
        "just_said_max_words": 60,
        "on_this_slide_max_words": 220,
        "carry_s": 3.0,
    },
    "jev": {"model": "jev-latest", "price_per_million_input_tokens_usd": 0.042},
    "compose": {"max_blocks": 4, "offer_ttl_s": 45.0, "dismiss_quiet_s": 60.0},
}
"""The defaults as config.py and settings.toml document them, written out once more by hand."""

OTHER_VALUES: dict[str, dict[str, Any]] = {
    "thresholds": {
        "yes_above": 0.8,
        "no_below": 0.2,
        "still_on_topic": 0.6,
        "handoff": 0.65,
        "asked_next": 0.55,
        "next_started": 0.75,
        "next_ticks": 3,
        "finished_next_started": 0.4,
        "other_started": 0.9,
        "other_ticks": 4,
        "other_lead": 0.1,
        "other_reach": 2,
        "covered_at": 0.5,
        "no_slide_above": 0.4,
        "block_about": 0.6,
        "block_ticks": 4,
        "blocks_min": 3,
        "fits": 0.55,
    },
    "timers": {"min_on_screen_s": 7.5, "cooldown_s": 3.5, "manual_hold_s": 12.5},
    "tick": {"floor_s": 0.5, "timeout_s": 3.0, "errors_before_manual": 7, "qa_settle_s": 1.5},
    "window": {
        "just_said_s": 10.0,
        "just_said_min_words": 5,
        "just_said_max_words": 50,
        "on_this_slide_max_words": 200,
        "carry_s": 2.5,
    },
    "jev": {"model": "jev-test", "price_per_million_input_tokens_usd": 0.05},
    "compose": {"max_blocks": 3, "offer_ttl_s": 30.0, "dismiss_quiet_s": 20.0},
}
"""For every setting one other value that is valid on its own, next to all the other defaults."""

ALL_KEYS = [(section, name) for section, values in DOCUMENTED_DEFAULTS.items() for name in values]
FLOAT_KEYS = [(s, n) for s, n in ALL_KEYS if isinstance(DOCUMENTED_DEFAULTS[s][n], float)]
INT_KEYS = [(s, n) for s, n in ALL_KEYS if isinstance(DOCUMENTED_DEFAULTS[s][n], int)]
PROBABILITY_KEYS = [(s, n) for s, n in FLOAT_KEYS if s == "thresholds"]
DURATION_KEYS = [(s, n) for s, n in FLOAT_KEYS if s != "thresholds"]


def _toml_value(value: Any) -> str:
    """One value in TOML syntax. Strings use JSON quoting, which TOML basic strings accept."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, float):
        if math.isnan(value):
            return "nan"
        if math.isinf(value):
            return "inf" if value > 0 else "-inf"
    return repr(value)


def _toml(data: dict[str, dict[str, Any]]) -> str:
    """A nested dictionary as the text of a TOML file."""
    lines: list[str] = []
    for section, values in data.items():
        lines.append(f"[{section}]")
        lines.extend(f"{name} = {_toml_value(value)}" for name, value in values.items())
        lines.append("")
    return "\n".join(lines)


def _write(tmp_path: Path, text: str | bytes, name: str = "settings.toml") -> Path:
    path = tmp_path / name
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


def _error(data: dict[str, Any]) -> str:
    """The message of the SettingsError that `data` causes."""
    with pytest.raises(SettingsError) as caught:
        settings_from_dict(data)
    message = str(caught.value)
    assert "—" not in message, "error messages are written without em-dashes"
    return message


# --------------------------------------------------------------------------------------- defaults


def test_the_defaults_are_the_documented_values() -> None:
    assert settings_to_dict(Settings()) == DOCUMENTED_DEFAULTS


def test_the_hand_written_tables_in_this_file_cover_every_setting() -> None:
    actual = {
        section.name: {f.name for f in dataclasses.fields(getattr(Settings(), section.name))}
        for section in dataclasses.fields(Settings)
    }
    assert {s: set(v) for s, v in DOCUMENTED_DEFAULTS.items()} == actual
    assert {s: set(v) for s, v in OTHER_VALUES.items()} == actual


def test_every_default_has_the_type_its_name_promises() -> None:
    for section, values in settings_to_dict(Settings()).items():
        for name, value in values.items():
            expected = type(DOCUMENTED_DEFAULTS[section][name])
            assert type(value) is expected, f"[{section}] {name} is {type(value).__name__}"


def test_the_yes_and_no_thresholds_are_the_ones_typesafe_suggests() -> None:
    thresholds = Settings().thresholds
    assert (thresholds.yes_above, thresholds.no_below) == (0.7, 0.3)


def test_covered_at_is_an_expected_score_of_one_and_a_half_out_of_four() -> None:
    """The docstring says 0.375 is 1.5 on the 0 to 4 scale and 2.5 on the 1 to 5 scale."""
    assert Settings().thresholds.covered_at == 1.5 / keys.TOP_LEVEL
    assert Settings().thresholds.covered_at == (2.5 - 1) / (5 - 1)


def test_the_defaults_pass_their_own_checks() -> None:
    assert settings_from_dict(settings_to_dict(Settings())) == Settings()


def test_the_defaults_keep_the_order_the_rules_rely_on() -> None:
    t = Settings().thresholds
    assert t.no_below < t.yes_above
    assert t.finished_next_started <= t.next_started <= t.other_started
    assert Settings().window.just_said_min_words <= Settings().window.just_said_max_words
    assert Settings().timers.cooldown_s <= Settings().timers.min_on_screen_s
    assert Settings().tick.floor_s < Settings().tick.timeout_s
    assert t.blocks_min <= Settings().compose.max_blocks


def test_load_settings_without_a_path_gives_the_defaults() -> None:
    assert load_settings(None) == Settings()
    assert load_settings() == Settings()


def test_settings_are_frozen_all_the_way_down() -> None:
    settings = Settings()
    with pytest.raises(dataclasses.FrozenInstanceError):
        settings.thresholds = Thresholds()  # type: ignore[misc]
    for section in (settings.thresholds, settings.timers, settings.tick, settings.window, settings.jev, settings.compose):
        name = dataclasses.fields(section)[0].name
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(section, name, getattr(section, name))


def test_two_default_settings_are_equal_and_can_be_hashed() -> None:
    assert Settings() == Settings()
    assert hash(Settings()) == hash(Settings())
    assert Settings() != settings_from_dict({"timers": {"cooldown_s": 0.0}})


def test_every_section_class_matches_its_section_name() -> None:
    kinds = {"thresholds": Thresholds, "timers": Timers, "tick": Tick, "window": Window, "jev": Jev, "compose": Compose}
    for name, kind in kinds.items():
        assert type(getattr(Settings(), name)) is kind
    assert set(kinds) == {f.name for f in dataclasses.fields(Settings)}


# ------------------------------------------------------------------------ the repository's settings.toml


def test_the_repository_settings_file_loads_and_equals_the_defaults() -> None:
    assert load_settings(SETTINGS_TOML) == Settings()
    assert load_settings(str(SETTINGS_TOML)) == Settings()


def test_the_repository_settings_file_names_every_setting_with_its_documented_value() -> None:
    """Its first line says every value in it is the default, so no key may be missing and none may differ."""
    with open(SETTINGS_TOML, "rb") as handle:
        raw = tomllib.load(handle)
    assert raw == DOCUMENTED_DEFAULTS


def test_every_setting_the_rules_name_is_in_the_settings_file() -> None:
    """The rule summaries and the rules docstring name settings such as `next_ticks`. Each must exist."""
    with open(SETTINGS_TOML, "rb") as handle:
        raw = tomllib.load(handle)
    in_file = {name for values in raw.values() for name in values}
    not_settings = set(keys.SINGLE) | set(rules.RULE_IDS)
    named: set[str] = set()
    for rule in (*rules.RULES, rules.NO_ANSWER, rules.STALE):
        named |= set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", rule.summary))
    named |= set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", rules.__doc__ or ""))
    assert named - not_settings - in_file == set(), "the rules name settings that settings.toml does not have"
    # The thresholds, timers and counts the rules are documented to use.
    text = " ".join([rules.__doc__ or ""] + [rule.summary for rule in rules.RULES])
    for expected in (
        "covered_at", "next_started", "other_started", "still_on_topic", "block_about", "manual_hold_s",
        "cooldown_s", "handoff", "asked_next", "min_on_screen_s", "next_ticks", "finished_next_started", "other_ticks",
        "other_lead", "other_reach", "no_slide_above", "blocks_min", "block_ticks", "dismiss_quiet_s",
    ):
        assert re.search(rf"\b{expected}\b", text), f"the rules documentation no longer names {expected}"
        assert expected in in_file, f"settings.toml has no {expected}"


# ------------------------------------------------------------------------------- loading from a file


@pytest.mark.parametrize(("section", "name"), ALL_KEYS)
def test_every_setting_can_be_set_from_a_file_and_changes_nothing_else(tmp_path: Path, section: str, name: str) -> None:
    value = OTHER_VALUES[section][name]
    assert value != DOCUMENTED_DEFAULTS[section][name]
    loaded = load_settings(_write(tmp_path, _toml({section: {name: value}})))
    expected = {s: dict(v) for s, v in DOCUMENTED_DEFAULTS.items()}
    expected[section][name] = value
    assert settings_to_dict(loaded) == expected
    assert type(getattr(getattr(loaded, section), name)) is type(value)


def test_every_setting_can_be_set_in_one_file(tmp_path: Path) -> None:
    loaded = load_settings(_write(tmp_path, _toml(OTHER_VALUES)))
    assert settings_to_dict(loaded) == OTHER_VALUES


def test_an_empty_file_gives_the_defaults(tmp_path: Path) -> None:
    assert load_settings(_write(tmp_path, "")) == Settings()


def test_a_file_with_only_comments_and_blank_lines_gives_the_defaults(tmp_path: Path) -> None:
    assert load_settings(_write(tmp_path, "# nothing set\n\n   \n# still nothing\n")) == Settings()


def test_a_file_with_only_one_table_keeps_every_other_default(tmp_path: Path) -> None:
    loaded = load_settings(_write(tmp_path, "[timers]\ncooldown_s = 1.5\n"))
    assert loaded.timers == Timers(cooldown_s=1.5)
    assert dataclasses.replace(loaded, timers=Timers()) == Settings()


def test_an_empty_table_changes_nothing(tmp_path: Path) -> None:
    assert load_settings(_write(tmp_path, "[thresholds]\n\n[compose]\n")) == Settings()


def test_a_file_with_windows_line_endings_loads(tmp_path: Path) -> None:
    loaded = load_settings(_write(tmp_path, b"[timers]\r\ncooldown_s = 2.0\r\n\r\n[tick]\r\nfloor_s = 0.5\r\n"))
    assert (loaded.timers.cooldown_s, loaded.tick.floor_s) == (2.0, 0.5)


def test_a_path_may_be_a_string_or_a_path(tmp_path: Path) -> None:
    path = _write(tmp_path, "[compose]\nmax_blocks = 2\n")
    assert load_settings(path) == load_settings(str(path))
    assert load_settings(path).compose.max_blocks == 2


def test_a_whole_number_for_a_duration_is_accepted_and_becomes_a_float(tmp_path: Path) -> None:
    loaded = load_settings(_write(tmp_path, "[timers]\ncooldown_s = 4\n[thresholds]\nyes_above = 1\n"))
    assert loaded.timers.cooldown_s == 4.0 and type(loaded.timers.cooldown_s) is float
    assert loaded.thresholds.yes_above == 1.0 and type(loaded.thresholds.yes_above) is float


def test_a_model_name_with_unicode_survives(tmp_path: Path) -> None:
    loaded = load_settings(_write(tmp_path, _toml({"jev": {"model": "jev-größer-日本-🙂"}})))
    assert loaded.jev.model == "jev-größer-日本-🙂"


def test_a_missing_file_is_an_error_that_names_the_file(tmp_path: Path) -> None:
    missing = tmp_path / "no-such-settings.toml"
    with pytest.raises((SettingsError, OSError)) as caught:
        load_settings(missing)
    assert "no-such-settings.toml" in str(caught.value)


def test_a_folder_instead_of_a_file_is_an_error_that_names_it(tmp_path: Path) -> None:
    with pytest.raises((SettingsError, OSError)) as caught:
        load_settings(tmp_path)
    assert tmp_path.name in str(caught.value)


@pytest.mark.parametrize(
    "text",
    [
        "this is not toml",
        "[thresholds\nyes_above = 0.7\n",
        "[thresholds]\nyes_above = \n",
        "[thresholds]\nyes_above = 0.7\nyes_above = 0.8\n",
        "[timers]\n[timers]\n",
        '{"thresholds": {"yes_above": 0.7}}',
        "[thresholds]\nyes_above = 0,7\n",
    ],
)
def test_a_file_that_is_not_toml_is_a_settings_error_that_names_the_file(tmp_path: Path, text: str) -> None:
    path = _write(tmp_path, text, "broken-settings.toml")
    with pytest.raises(SettingsError) as caught:
        load_settings(path)
    assert "broken-settings.toml" in str(caught.value)
    assert "line" in str(caught.value), "the message should say where in the file the problem is"


def test_a_file_that_is_not_text_is_a_settings_error_that_names_the_file(tmp_path: Path) -> None:
    """A settings file saved in the wrong encoding (or a binary file picked by mistake) is not TOML either."""
    path = _write(tmp_path, b"\xff\xfe[\x00t\x00i\x00m\x00e\x00r\x00s\x00]\x00", "utf16-settings.toml")
    with pytest.raises(SettingsError) as caught:
        load_settings(path)
    assert "utf16-settings.toml" in str(caught.value)


# ---------------------------------------------------------------------------------- unknown keys


def test_an_unknown_section_is_an_error_that_names_it_and_lists_the_known_ones() -> None:
    message = _error({"treshholds": {"yes_above": 0.7}})
    assert "treshholds" in message
    for section in DOCUMENTED_DEFAULTS:
        assert section in message


@pytest.mark.parametrize(("section", "name"), [(s, next(iter(v))) for s, v in DOCUMENTED_DEFAULTS.items()])
def test_an_unknown_key_is_an_error_that_names_it_and_lists_the_known_ones(section: str, name: str) -> None:
    typo = name + "x"
    message = _error({section: {typo: DOCUMENTED_DEFAULTS[section][name]}})
    assert typo in message and f"[{section}]" in message
    for known in DOCUMENTED_DEFAULTS[section]:
        assert known in message


def test_a_setting_written_outside_its_table_is_an_error_that_names_it(tmp_path: Path) -> None:
    with pytest.raises(SettingsError) as caught:
        load_settings(_write(tmp_path, "yes_above = 0.7\n"))
    assert "yes_above" in str(caught.value)


def test_a_key_from_another_section_is_unknown() -> None:
    message = _error({"timers": {"yes_above": 0.7}})
    assert "yes_above" in message and "[timers]" in message


def test_keys_are_case_sensitive() -> None:
    assert "Yes_Above" in _error({"thresholds": {"Yes_Above": 0.7}})
    assert "Thresholds" in _error({"Thresholds": {"yes_above": 0.7}})


def test_one_unknown_key_refuses_the_whole_file(tmp_path: Path) -> None:
    text = _toml(OTHER_VALUES) + "\n[tick]\n".replace("[tick]", "[extra]") + "anything = 1\n"
    with pytest.raises(SettingsError, match="extra"):
        load_settings(_write(tmp_path, text))


@pytest.mark.parametrize("value", [3, 0.5, "text", True, [1, 2], None])
def test_a_section_that_is_not_a_table_is_an_error_that_names_the_section(value: Any) -> None:
    message = _error({"thresholds": value})
    assert "[thresholds]" in message and "table" in message


def test_a_table_inside_a_section_is_refused() -> None:
    assert "extra" in _error({"thresholds": {"extra": {"yes_above": 0.7}}})
    message = _error({"thresholds": {"yes_above": {"value": 0.7}}})
    assert "[thresholds] yes_above" in message and "number" in message


# ------------------------------------------------------------------------------------ wrong types


@pytest.mark.parametrize(("section", "name"), FLOAT_KEYS)
@pytest.mark.parametrize("value", ["0.5", "", True, False, [0.5], None])
def test_a_number_setting_refuses_anything_that_is_not_a_number(section: str, name: str, value: Any) -> None:
    message = _error({section: {name: value}})
    assert f"[{section}] {name}" in message
    assert "number" in message


@pytest.mark.parametrize(("section", "name"), INT_KEYS)
@pytest.mark.parametrize("value", ["3", True, False, 2.5, 2.0, [3], None])
def test_a_count_setting_refuses_anything_that_is_not_a_whole_number(section: str, name: str, value: Any) -> None:
    message = _error({section: {name: value}})
    assert f"[{section}] {name}" in message
    assert "whole number" in message


@pytest.mark.parametrize("value", [3, 1.5, True, None, ["jev-latest"], "", "   ", "\n\t"])
def test_the_model_name_must_be_a_string_that_is_not_empty(value: Any) -> None:
    message = _error({"jev": {"model": value}})
    assert "[jev] model" in message
    assert "string" in message


def test_a_boolean_in_a_file_is_not_taken_for_a_number(tmp_path: Path) -> None:
    """In Python True is also the number 1. A `true` in the file must not become a count of one."""
    for text, key in (("[thresholds]\nnext_ticks = true\n", "next_ticks"), ("[timers]\ncooldown_s = false\n", "cooldown_s")):
        with pytest.raises(SettingsError) as caught:
            load_settings(_write(tmp_path, text))
        assert key in str(caught.value)


def test_a_date_in_a_file_is_not_taken_for_a_number(tmp_path: Path) -> None:
    with pytest.raises(SettingsError) as caught:
        load_settings(_write(tmp_path, "[timers]\ncooldown_s = 1979-05-27\n"))
    assert "[timers] cooldown_s" in str(caught.value) and "number" in str(caught.value)


# ------------------------------------------------------------------------------- values out of range


@pytest.mark.parametrize(("section", "name"), FLOAT_KEYS)
@pytest.mark.parametrize("value", [-0.001, -1.0, -5, float("nan"), float("inf"), float("-inf")])
def test_a_number_setting_refuses_negative_and_non_finite_values(section: str, name: str, value: float) -> None:
    message = _error({section: {name: value}})
    assert f"[{section}] {name}" in message
    assert "zero or more" in message or "between 0 and 1" in message


@pytest.mark.parametrize(("section", "name"), FLOAT_KEYS)
@pytest.mark.parametrize("value", ["nan", "inf", "+inf", "-inf", "-nan"])
def test_nan_and_infinity_written_in_a_file_are_refused(tmp_path: Path, section: str, name: str, value: str) -> None:
    with pytest.raises(SettingsError) as caught:
        load_settings(_write(tmp_path, f"[{section}]\n{name} = {value}\n"))
    assert f"[{section}] {name}" in str(caught.value)


@pytest.mark.parametrize(("section", "name"), PROBABILITY_KEYS)
@pytest.mark.parametrize("value", [math.nextafter(1.0, 2.0), 1.01, 2, 70, 1e9])
def test_a_probability_above_one_is_refused(section: str, name: str, value: float) -> None:
    message = _error({section: {name: value}})
    assert f"[{section}] {name}" in message
    assert "between 0 and 1" in message


def test_every_threshold_that_is_not_a_count_is_treated_as_a_probability() -> None:
    """A 70 typed for 0.7 must be caught for every one of them, so none may be missing from the list."""
    for section, name in PROBABILITY_KEYS:
        with pytest.raises(SettingsError):
            settings_from_dict({section: {name: 70}})


@pytest.mark.parametrize(("section", "name"), DURATION_KEYS)
def test_a_duration_or_price_may_be_above_one(section: str, name: str) -> None:
    loaded = settings_from_dict({section: {name: 123.5}})
    assert getattr(getattr(loaded, section), name) == 123.5


@pytest.mark.parametrize(("section", "name"), INT_KEYS)
@pytest.mark.parametrize("value", [0, -1, -1000])
def test_a_count_below_one_is_refused(section: str, name: str, value: int) -> None:
    message = _error({section: {name: value}})
    assert f"[{section}] {name}" in message
    assert "at least 1" in message


def test_a_whole_number_too_large_for_a_float_is_a_settings_error() -> None:
    """TOML whole numbers have no upper limit. One that does not fit a float must still be a plain error."""
    message = _error({"timers": {"cooldown_s": 10**400}})
    assert "[timers] cooldown_s" in message


# ----------------------------------------------------------------------------- values on a boundary


@pytest.mark.parametrize(("section", "name"), INT_KEYS)
def test_a_count_of_exactly_one_is_accepted(section: str, name: str) -> None:
    data: dict[str, dict[str, Any]] = {section: {name: 1}}
    if (section, name) == ("window", "just_said_max_words"):
        data["window"]["just_said_min_words"] = 1  # the smallest window still needs min <= max
    loaded = settings_from_dict(data)
    assert getattr(getattr(loaded, section), name) == 1


@pytest.mark.parametrize(("section", "name"), [k for k in DURATION_KEYS if k != ("tick", "timeout_s")])
def test_a_duration_of_exactly_zero_is_accepted(section: str, name: str) -> None:
    loaded = settings_from_dict({section: {name: 0.0}})
    assert getattr(getattr(loaded, section), name) == 0.0


def test_a_request_timeout_of_zero_is_refused_and_the_smallest_positive_one_is_accepted() -> None:
    message = _error({"tick": {"timeout_s": 0.0}})
    assert "[tick] timeout_s" in message and "above 0" in message
    assert settings_from_dict({"tick": {"timeout_s": 5e-324}}).tick.timeout_s == 5e-324


def test_probabilities_of_exactly_zero_and_exactly_one_are_accepted() -> None:
    low = settings_from_dict(
        {"thresholds": {name: 0.0 for _, name in PROBABILITY_KEYS if name != "yes_above"} | {"yes_above": 5e-324}}
    )
    assert low.thresholds.no_below == 0.0 and low.thresholds.other_started == 0.0
    high = settings_from_dict(
        {"thresholds": {name: 1.0 for _, name in PROBABILITY_KEYS if name != "no_below"} | {"no_below": 0.3}}
    )
    assert high.thresholds.yes_above == 1.0 and high.thresholds.covered_at == 1.0 and high.thresholds.other_lead == 1.0


def test_no_below_must_be_strictly_below_yes_above() -> None:
    message = _error({"thresholds": {"yes_above": 0.5, "no_below": 0.5}})
    assert "no_below" in message and "yes_above" in message
    assert "no_below" in _error({"thresholds": {"yes_above": 0.3, "no_below": 0.7}})
    just = settings_from_dict({"thresholds": {"yes_above": 0.5, "no_below": math.nextafter(0.5, 0.0)}})
    assert just.thresholds.no_below < just.thresholds.yes_above


def test_the_yes_threshold_alone_cannot_be_moved_under_the_default_no_threshold() -> None:
    message = _error({"thresholds": {"yes_above": 0.3}})
    assert "no_below" in message and "yes_above" in message


def test_finished_next_started_may_equal_next_started_but_not_exceed_it() -> None:
    equal = settings_from_dict({"thresholds": {"finished_next_started": 0.7, "next_started": 0.7}})
    assert equal.thresholds.finished_next_started == equal.thresholds.next_started == 0.7
    message = _error({"thresholds": {"finished_next_started": math.nextafter(0.7, 1.0), "next_started": 0.7}})
    assert "finished_next_started" in message and "next_started" in message


def test_other_started_may_equal_next_started_but_not_be_below_it() -> None:
    equal = settings_from_dict({"thresholds": {"other_started": 0.7, "next_started": 0.7}})
    assert equal.thresholds.other_started == 0.7
    message = _error({"thresholds": {"other_started": math.nextafter(0.7, 0.0), "next_started": 0.7}})
    assert "other_started" in message and "next_started" in message


def test_the_fewest_words_may_equal_the_most_words_but_not_exceed_them() -> None:
    equal = settings_from_dict({"window": {"just_said_min_words": 60}})
    assert equal.window.just_said_min_words == equal.window.just_said_max_words == 60
    message = _error({"window": {"just_said_min_words": 61}})
    assert "just_said_min_words" in message and "just_said_max_words" in message
    assert "just_said_min_words" in _error({"window": {"just_said_max_words": 5}})


def test_a_refused_file_leaves_no_half_loaded_settings(tmp_path: Path) -> None:
    """A file with one good and one bad value gives an error, never settings with only the good value."""
    with pytest.raises(SettingsError, match="cooldown_s"):
        load_settings(_write(tmp_path, "[thresholds]\nyes_above = 0.9\n[timers]\ncooldown_s = -1\n"))
    assert load_settings(None).thresholds.yes_above == 0.7


# --------------------------------------------------------------------------- the dictionary form


def test_the_dictionary_form_has_every_section_and_key_and_plain_values() -> None:
    data = settings_to_dict(Settings())
    assert list(data) == [f.name for f in dataclasses.fields(Settings)]
    for section, values in data.items():
        assert list(values) == [f.name for f in dataclasses.fields(getattr(Settings(), section))]
        for value in values.values():
            assert type(value) in (int, float, str)


def test_the_dictionary_form_is_json_and_toml_friendly() -> None:
    data = settings_to_dict(Settings())
    assert json.loads(json.dumps(data, allow_nan=False)) == data
    assert tomllib.loads(_toml(data)) == data


@pytest.mark.parametrize("data", [DOCUMENTED_DEFAULTS, OTHER_VALUES], ids=["defaults", "other-values"])
def test_settings_to_dictionary_to_settings_is_a_round_trip(data: dict[str, dict[str, Any]]) -> None:
    settings = settings_from_dict(data)
    again = settings_from_dict(settings_to_dict(settings))
    assert again == settings
    assert settings_to_dict(again) == data


def test_the_round_trip_survives_json(tmp_path: Path) -> None:
    """Recordings store the settings as JSON, and the replay reads them back."""
    settings = settings_from_dict(OTHER_VALUES)
    assert settings_from_dict(json.loads(json.dumps(settings_to_dict(settings)))) == settings


def test_changing_the_dictionary_does_not_change_the_settings() -> None:
    settings = Settings()
    data = settings_to_dict(settings)
    data["timers"]["cooldown_s"] = 99.0
    data["thresholds"].clear()
    assert settings == Settings()
    assert settings_to_dict(settings) == DOCUMENTED_DEFAULTS


def test_settings_from_an_empty_dictionary_are_the_defaults() -> None:
    assert settings_from_dict({}) == Settings()
    assert settings_from_dict({name: {} for name in DOCUMENTED_DEFAULTS}) == Settings()


def test_settings_from_dict_does_not_change_its_input() -> None:
    data = {"timers": {"cooldown_s": 1}, "jev": {"model": "m"}}
    settings_from_dict(data)
    assert data == {"timers": {"cooldown_s": 1}, "jev": {"model": "m"}}
    assert type(data["timers"]["cooldown_s"]) is int
