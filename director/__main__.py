"""Command line for the director: `python -m director <command>`.

    serve     run the director and open the stage page in a browser at the printed address
    check     validate the deck files and the settings, and show what one tick will ask
    replay    run a recorded session through the rules again, for example with other settings
    rehearse  play a written run-through of the talk to the director and report how well the deck followed
    measure   time real requests to Jev (needs an API key; asks before it sends anything)

The speech-to-text benchmark has its own command: `python -m director.bench`.

The API key is read from the environment variable TYPESAFE_API_KEY, or from a `.env` file in
the folder the command is run from. Without a key, `serve` uses a simulated client and says so.
"""

from __future__ import annotations

import argparse
import datetime
import json
import logging
import os
import sys
from pathlib import Path
from typing import Sequence

from .config import Settings, SettingsError, load_settings

KEY_NAME = "TYPESAFE_API_KEY"


def load_env_file(path: Path) -> list[str]:
    """Read `NAME=value` lines from a `.env` file into the environment. Returns the names it set.

    A variable that is already set wins. Values are never printed.
    """
    if not path.is_file():
        return []
    names: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        name, _, value = line.partition("=")
        name = name.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if name and name not in os.environ:
            os.environ[name] = value
            names.append(name)
    return names


def _settings(path: str | None) -> Settings:
    """Settings from the given file, else from `settings.toml` in the current folder, else the defaults."""
    if path is not None:
        return load_settings(path)
    default = Path("settings.toml")
    return load_settings(default) if default.is_file() else load_settings(None)


def _fail(message: str) -> int:
    print(message, file=sys.stderr)
    return 2


def cmd_serve(args: argparse.Namespace) -> int:
    from aiohttp import web

    from .deck import DeckError, deck_page, load_deck, without_notes
    from .jev import make_client
    from .loop import Director
    from .recorder import Recorder
    from .server import build_app
    from .types import JevError

    load_env_file(Path(".env"))
    try:
        settings = _settings(args.settings)
        deck = load_deck(args.deck)
        # The room sees the stage page, so the speaker notes are cut out before anything is served.
        payload = without_notes(deck_page(args.deck))
    except (SettingsError, DeckError, OSError) as error:
        return _fail(f"Cannot start: {error}")
    stage_dir = Path(args.stage)
    if not (stage_dir / "index.html").is_file():
        return _fail(f"Cannot start: the stage page is missing ({stage_dir / 'index.html'}).")

    started = datetime.datetime.now().astimezone()
    record_path: Path | None = None
    if not args.no_record:
        record_path = Path(args.record) if args.record else Path("recordings") / f"{started:%Y%m%d-%H%M%S}.jsonl"
    try:
        recorder = Recorder(record_path)
    except OSError as error:
        return _fail(f"Cannot start: the recording cannot be written ({error}). Run with --no-record to go without one.")
    try:
        client = make_client(deck, settings, simulate=args.simulate)
    except JevError as error:
        # A key that is set but cannot be used. Starting on the simulated client instead would
        # hide that from someone who expects Jev, so this stops and says why.
        recorder.close()
        return _fail(f"Cannot start: {error}")
    director = Director(deck, settings, client, recorder=recorder)
    recorder.meta(
        settings=settings,
        deck=deck,
        simulated=client.simulated,
        model=director.model,
        started_wall=started.isoformat(timespec="seconds"),
    )
    app = build_app(director, stage_dir=stage_dir, deck_dir=Path(args.deck), deck_payload=payload, host=args.host)

    shown_host = "localhost" if args.host in ("127.0.0.1", "0.0.0.0", "::") else args.host
    print(f"Stage page:  http://{shown_host}:{args.port}/")
    print(f"Deck:        {len(deck.slides)} slides, {sum(len(s.points) for s in deck.slides)} talking points, {len(deck.blocks)} blocks")
    if client.simulated:
        print(f"Jev:         SIMULATED. No {KEY_NAME} was found, or --simulate was given.")
        print("             The numbers on screen come from word matching. They are not Jev's answers.")
    else:
        print(f"Jev:         live, model {settings.jev.model}")
    print(f"Recording:   {record_path if record_path is not None else 'off'}")
    print("Keys:        arrows change the slide, space pauses, q is Q&A mode, o overlay, t tray, m microphone, ? help")
    print("Stop with Ctrl+C.")
    try:
        web.run_app(app, host=args.host, port=args.port, print=None, handle_signals=True)
    except OSError as error:
        # Most often the port is taken by a director that is still running in another terminal.
        return _fail(
            f"Cannot listen on {args.host}, port {args.port}: {error}. "
            "If another director is still running, stop it, or choose another port with --port."
        )
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    from .composer import check_library
    from .deck import DeckError, load_deck
    from .questions import build_questions, build_state

    try:
        settings = _settings(args.settings)
        deck = load_deck(args.deck)
    except (SettingsError, DeckError, OSError) as error:
        return _fail(f"Not valid: {error}")

    listening = [s for s in deck.slides if s.listen]
    points = [p for s in deck.slides for p in s.points]
    print(f"Slides:          {len(deck.slides)} ({len(listening)} can be picked by a rule)")
    print(f"Talking points:  {len(points)} ({sum(1 for p in points if p.must)} must-say)")
    print(f"Blocks:          {len(deck.blocks)}, headlines {len(deck.headlines)}, layouts {len(deck.layouts)}")
    print(f"Vocabulary:      {len(deck.vocabulary)} terms, {len(deck.fixes)} fixes for misheard words")

    # What one tick asks, for the slide with the most talking points: the largest request of the talk.
    busiest = max(deck.slides, key=lambda s: len(s.points))
    words = " ".join(["word"] * settings.window.just_said_max_words)
    long_words = " ".join(["word"] * settings.window.on_this_slide_max_words)
    state = build_state(just_said=words, on_this_slide=long_words, title=busiest.title, topic=busiest.topic)
    price = settings.jev.price_per_million_input_tokens_usd
    for mode in ("talk", "qa"):
        questions = build_questions(deck=deck, on_screen=busiest.id, mode=mode, covered=(), tick=0)  # type: ignore[arg-type]
        size = len(json.dumps({"state": state, "questions": questions}))
        tokens = size / 4  # a rough rule of thumb; the API reports the real number on every answer
        per_talk = tokens * 45 * 60 * price / 1_000_000
        print(
            f"One tick, {mode:4} mode: {len(questions):3} questions, about {tokens:,.0f} input tokens "
            f"(estimated), about ${per_talk:.2f} for 45 minutes at one tick a second"
        )

    problems = check_library(deck)
    without_points = [s.id for s in deck.slides if s.listen and not any(p.must for p in s.points)]
    if without_points:
        print(f"Note: no must-say point on {', '.join(without_points)}. The 'finished' rule never fires there.")
    if problems:
        print("Problems in the block library:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print("The deck and the settings are valid.")
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    from .deck import DeckError, load_deck
    from .recorder import read_recording
    from .replay import format_report, replay_rules

    try:
        settings = _settings(args.settings)
        deck = load_deck(args.deck)
        lines = read_recording(args.recording)
        # The replay itself refuses a recording made with another deck or another format, so it
        # belongs inside the same guard as reading the file.
        result = replay_rules(lines, deck, settings)
    except (SettingsError, DeckError, OSError, ValueError) as error:
        return _fail(f"Cannot replay: {error}")
    print(format_report(result))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m director", description="The director of the always-on deck.")
    parser.add_argument("--verbose", action="store_true", help="log more")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--deck", default="deck", help="the deck folder (default: deck)")
        p.add_argument("--settings", default=None, help="a settings file (default: settings.toml when it exists)")

    serve = sub.add_parser("serve", help="run the director and serve the stage page")
    common(serve)
    serve.add_argument("--stage", default="stage", help="the folder of the stage page (default: stage)")
    serve.add_argument("--host", default="127.0.0.1", help="the address to listen on (default: this computer only)")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--simulate", action="store_true", help="never call Jev; use the simulated client")
    serve.add_argument("--record", default=None, help="where to write the recording (default: recordings/<time>.jsonl)")
    serve.add_argument("--no-record", action="store_true", help="do not write a recording")
    serve.set_defaults(run=cmd_serve)

    check = sub.add_parser("check", help="validate the deck and the settings")
    common(check)
    check.set_defaults(run=cmd_check)

    replay = sub.add_parser("replay", help="run a recording through the rules again")
    common(replay)
    replay.add_argument("recording", help="a .jsonl file written by serve")
    replay.set_defaults(run=cmd_replay)

    # Optional commands live in their own modules and register themselves when they are present.
    for module_name in ("rehearse", "measure"):
        try:
            module = __import__(f"director.{module_name}", fromlist=["register"])
        except ImportError:
            continue
        module.register(sub, common)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    return int(args.run(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
