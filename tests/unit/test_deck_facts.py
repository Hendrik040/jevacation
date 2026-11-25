"""The numbers the deck states about itself match the settings the director runs with.

A composed slide may tell the audience how this deck decides ("two agreeing ticks", the price
of a call). Those sentences live in deck/blocks.json and the numbers live in settings.toml, so
tuning a setting could silently turn a sentence on screen into a false one. These tests fail
when the two drift apart, and they say which sentence to change.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from director.config import load_settings

ROOT = Path(__file__).resolve().parents[2]
BLOCKS_FILE = ROOT / "deck" / "blocks.json"
SETTINGS_FILE = ROOT / "settings.toml"

NUMBER_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six"}


@pytest.fixture(scope="module")
def blocks() -> dict[str, dict]:
    """The blocks of deck/blocks.json by id."""
    if not BLOCKS_FILE.is_file():
        pytest.skip("deck/blocks.json is not there")
    library = json.loads(BLOCKS_FILE.read_text(encoding="utf-8"))
    return {block["id"]: block for block in library["blocks"]}


@pytest.fixture(scope="module")
def settings():
    """The settings the repository ships with."""
    return load_settings(SETTINGS_FILE)


def shown(block: dict) -> str:
    """Everything of a block that reaches the screen, in lower case."""
    return " ".join(str(block.get(part, "")) for part in ("label", "text", "detail")).lower()


def test_the_block_about_agreeing_ticks_states_the_real_counts(blocks: dict[str, dict], settings) -> None:
    block = blocks.get("deck-ticks")
    if block is None:
        pytest.skip("the block deck-ticks is not in the library")
    text = shown(block)
    next_ticks = NUMBER_WORDS[settings.thresholds.next_ticks]
    other_ticks = NUMBER_WORDS[settings.thresholds.other_ticks]
    assert f"next slide needs {next_ticks} agreeing ticks" in text, (
        f"settings.toml asks for {settings.thresholds.next_ticks} ticks before the next slide, "
        "and the block deck-ticks in deck/blocks.json says something else"
    )
    assert f"any other slide {other_ticks}" in text, (
        f"settings.toml asks for {settings.thresholds.other_ticks} ticks before any other slide, "
        "and the block deck-ticks in deck/blocks.json says something else"
    )


def test_the_price_block_states_the_price_the_cost_estimates_use(blocks: dict[str, dict], settings) -> None:
    block = blocks.get("price")
    if block is None:
        pytest.skip("the block price is not in the library")
    price = settings.jev.price_per_million_input_tokens_usd
    assert block["text"] == f"${price:g}", (
        f"settings.toml prices a million input tokens at ${price:g}, and the block price shows {block['text']}"
    )
    assert "million input tokens" in shown(block)
