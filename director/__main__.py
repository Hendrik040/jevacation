"""Command line for the director: `python -m director <command>`.

    serve     run the director and open the stage page in a browser at the printed address
    check     validate the deck files and the settings, and show what one tick will ask
    replay    run a recorded session through the rules again, for example with other settings
    rehearse  play a written run-through of the talk to the director and report how well the deck followed
    speak     say the same run-through to a director that is running, so the deck can be watched following it
    measure   time real requests to Jev (needs an API key; asks before it sends anything)

The speech-to-text benchmark has its own command: `python -m director.bench`.

The API key is read from the environment variable TYPESAFE_API_KEY, or from a `.env` file in
the folder the command is run from. Without a key, `serve` uses a simulated client and says so.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import errno
import json
import logging
import os
import sys
from pathlib import Path
from typing import Iterator, Sequence

from .config import Settings, SettingsError, load_settings

KEY_NAME = "TYPESAFE_API_KEY"


def _plain(error: BaseException) -> str:
    """An error as words for the presenter. The operating system's own wording ("[Errno 2] ...") is not a sentence."""
    if not isinstance(error, OSError):
        return str(error)
    name = str(error.filename) if error.filename is not None else "a file that was needed"
    if isinstance(error, FileNotFoundError):
        return f"the file {name} does not exist"
    if isinstance(error, IsADirectoryError):
        return f"{name} is a folder, not a file"
    if isinstance(error, NotADirectoryError):
        return f"a part of the path {name} is a file, not a folder"
    if isinstance(error, PermissionError):
        return f"{name} cannot be opened, because this user has no permission for it"
    reason = (error.strerror or type(error).__name__).rstrip(".")
    return f"{name}: {reason[:1].lower()}{reason[1:]}"


def _decode_env(data: bytes) -> str:
    """The text of a `.env` file. Editors on Windows save UTF-8 with a byte order mark, or UTF-16: both are read."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def load_env_file(path: Path) -> list[str]:
    """Read `NAME=value` lines from a `.env` file into the environment. Returns the names it set.

    A variable that is already set wins. Values are never printed, and no message quotes a line of
    the file, because the file is where the API key lives. A file that cannot be read as text
    raises SettingsError: someone who put a key there expects Jev, so ignoring the file and going
    on without the key would hide the mistake.
    """
    if not path.is_file():
        return []
    try:
        text = _decode_env(path.read_bytes())
    except UnicodeError:
        raise SettingsError(
            f"{path}: the file is not text in UTF-8 or UTF-16, so it cannot be read. Save it as UTF-8 and start again."
        ) from None
    except OSError as error:
        raise SettingsError(f"{path}: {_plain(error)}") from None
    names: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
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
        if "\x00" in name or "\x00" in value:
            # What UTF-16 without a mark looks like when it is read as UTF-8.
            raise SettingsError(
                f"{path}, line {number}: the line holds a character that cannot be part of a variable. "
                "The file may have been saved as UTF-16: save it as UTF-8 and start again."
            )
        if name and name not in os.environ:
            os.environ[name] = value
            names.append(name)
    return names


def _port(text: str) -> int:
    """The value of --port: a whole number from 1 to 65535."""
    try:
        port = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"the port must be a whole number from 1 to 65535, but it is {text!r}") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"the port must be from 1 to 65535, but it is {port}")
    return port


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

    try:
        load_env_file(Path(".env"))
        settings = _settings(args.settings)
        deck = load_deck(args.deck)
        # The room sees the stage page, so the speaker notes are cut out before anything is served.
        payload = without_notes(deck_page(args.deck))
    except (SettingsError, DeckError, OSError) as error:
        return _fail(f"Cannot start: {_plain(error)}")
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
        return _fail(
            f"Cannot start: the recording cannot be written ({_plain(error)}). Run with --no-record to go without one."
        )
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
        if error.errno == errno.EADDRINUSE:
            reason = "another program is already using that port"
        elif error.errno == errno.EACCES:
            reason = "this user is not allowed to use that port"
        elif error.errno == errno.EADDRNOTAVAIL:
            reason = "this computer has no such address"
        else:
            reason = (error.strerror or type(error).__name__).rstrip(".")
        return _fail(
            f"Cannot listen on {args.host}, port {args.port}: {reason}. "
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
        return _fail(f"Not valid: {_plain(error)}")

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
    price = settings.jev.price_per_million_input_tokens_usd
    for mode in ("talk", "qa"):
        questions = build_questions(deck=deck, on_screen=busiest.id, mode=mode, covered=(), tick=0)  # type: ignore[arg-type]
        # The state as the loop sends it with these questions: in Q&A mode without the slide's running text.
        state = build_state(
            just_said=words, on_this_slide=long_words, title=busiest.title, topic=busiest.topic, questions=questions
        )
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
        return _fail(f"Cannot replay: {_plain(error)}")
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
    serve.add_argument("--port", type=_port, default=8765, help="the port to listen on, 1 to 65535 (default: 8765)")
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
    for module_name in ("rehearse", "speak", "measure"):
        try:
            module = __import__(f"director.{module_name}", fromlist=["register"])
        except ImportError:
            continue
        module.register(sub, common)
    return parser


QUIET_LOGGERS = ("httpx", "httpx2", "httpcore", "typesafe_sdk")
"""Loggers that write a line for every request to TypeSafe at the INFO level. With a live key that
is two or three lines a second for the whole talk, which buries the few lines the presenter needs."""


@contextlib.contextmanager
def quiet_request_logs(verbose: bool) -> Iterator[None]:
    """Hold the per-request loggers at WARNING while a command runs, unless --verbose was given.

    Warnings and errors from them still show. The levels are put back afterwards, so that other
    commands and tests in the same process keep the levels they had.
    """
    if verbose:
        yield
        return
    loggers = [logging.getLogger(name) for name in QUIET_LOGGERS]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        if logger.getEffectiveLevel() < logging.WARNING:
            logger.setLevel(logging.WARNING)
    try:
        yield
    finally:
        for logger, level in zip(loggers, levels):
            logger.setLevel(level)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    with quiet_request_logs(args.verbose):
        return int(args.run(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
