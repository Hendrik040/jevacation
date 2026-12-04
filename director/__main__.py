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
import re
import sys
from pathlib import Path
from typing import Any, Iterator, Sequence

from .config import Settings, SettingsError, load_settings

KEY_NAME = "TYPESAFE_API_KEY"

_VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
"""What the name of an environment variable looks like. A `.env` line with anything else before
the equals sign is not a variable: it may be a key that happens to hold an equals sign."""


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


def _env_entries(text: str) -> Iterator[tuple[int, str, str | None]]:
    """The lines of a `.env` file that hold something, as (line number, name, value).

    A line without an equals sign has the value None, and its name is then the whole line.
    """
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            yield number, line, None
            continue
        name, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        yield number, name.strip(), value


def load_env_file(path: Path) -> list[str]:
    """Read `NAME=value` lines from a `.env` file into the environment. Returns the names it set.

    A variable that is already set wins, unless it is blank and the file has a value for it: an
    empty TYPESAFE_API_KEY left over in a shell would otherwise hide the key in the file. A line
    whose name is not the name of a variable is left out, so that a key written alone on a line
    never becomes a name in the environment. Values are never printed, and no message quotes a
    line of the file, because the file is where the API key lives. A file that cannot be read as
    text raises SettingsError: someone who put a key there expects Jev, so ignoring the file and
    going on without the key would hide the mistake. `missing_key_reason` says what the file
    looks like when no key came out of it.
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
    for number, name, value in _env_entries(text):
        if value is None:
            continue
        if "\x00" in name or "\x00" in value:
            # What UTF-16 without a mark looks like when it is read as UTF-8.
            raise SettingsError(
                f"{path}, line {number}: the line holds a character that cannot be part of a variable. "
                "The file may have been saved as UTF-16: save it as UTF-8 and start again."
            )
        if not _VARIABLE_NAME.match(name):
            continue
        held = os.environ.get(name)
        if held is None or (not held.strip() and value.strip()):
            os.environ[name] = value
            names.append(name)
    return names


MISSING_KEY_LINES = 3
"""How many lines of a `.env` file `missing_key_reason` describes one by one."""


def _is_the_key_name(name: str) -> bool:
    """Whether `name` is the key's name written loosely: other case, or with characters that cannot be seen."""
    return "".join(ch for ch in name if ch.isascii() and (ch.isalnum() or ch == "_")).upper() == KEY_NAME


def missing_key_reason(path: Path | None = None) -> str:
    """Why no API key was found, in a few sentences for the message that says so.

    Call it after `load_env_file`, when the environment holds no key. It describes the `.env` file
    by line numbers only. It never repeats a name, a value or any other part of a line, because
    whatever stands in that file may be the key or a piece of it. The one name it does say is
    TYPESAFE_API_KEY, which is public.
    """
    path = Path(".env") if path is None else path
    folder = Path(os.path.abspath(path)).parent
    held = os.environ.get(KEY_NAME)

    def with_environment(about_file: str) -> str:
        if held is None:
            return f"The environment variable {KEY_NAME} is not set. {about_file}"
        return f"The environment variable {KEY_NAME} is set, but it is empty. {about_file}"

    if not path.is_file():
        if path.is_dir():
            return with_environment(f"What is named {path.name} in this folder ({folder}) is a folder, not a file.")
        try:
            listed = path.name in os.listdir(folder)
        except OSError:
            listed = False
        if listed:
            return with_environment(
                f"A file named {path.name} is listed in this folder ({folder}), but this program cannot open it. "
                "A permission or a sandbox may be in the way."
            )
        return with_environment(f"There is no file named {path.name} in this folder ({folder}).")
    try:
        text = _decode_env(path.read_bytes())
    except UnicodeError:
        return with_environment(
            f"The file {path.name} in this folder ({folder}) is not text in UTF-8 or UTF-16, so it cannot be read."
        )
    except OSError as error:
        return with_environment(f"The file {path.name} in this folder ({folder}) cannot be read: {_plain(error)}.")

    entries = list(_env_entries(text))
    file = f"The file {path.name} in this folder ({folder})"
    empty = [number for number, name, value in entries if value is not None and name == KEY_NAME]
    if empty:
        # The loader took the name from the file, so the environment part would only repeat this.
        return (
            f"{file} was read. Its line {empty[0]} has {KEY_NAME}= with no key after the equals sign. "
            "The key belongs on that same line."
        )
    if not entries:
        return with_environment(f"{file} was read, and it holds no line with text.")

    # Lines of one kind are said together, in the order in which each kind first appears.
    kinds: dict[str, list[int]] = {}
    for number, name, value in entries[:MISSING_KEY_LINES]:
        if value is None and _is_the_key_name(name[: len(KEY_NAME)]):
            kind = "no equals sign"
        elif value is not None and _is_the_key_name(name):
            kind = "not exactly"
        elif value is not None and _VARIABLE_NAME.match(name):
            kind = "another name"
        else:
            kind = "no name"
        kinds.setdefault(kind, []).append(number)
    said: list[str] = []
    for kind, numbers in kinds.items():
        one = len(numbers) == 1
        lines = f"Line {numbers[0]}" if one else f"Lines {', '.join(map(str, numbers[:-1]))} and {numbers[-1]}"
        if kind == "no equals sign":
            said.append(f"{lines} start{'s' if one else ''} with that name, but no equals sign follows it.")
        elif kind == "not exactly":
            said.append(
                f"{lines} {'has' if one else 'have'} the name, but not exactly. It has to be {KEY_NAME} in capitals, "
                "with nothing else before the equals sign."
            )
        elif kind == "another name":
            said.append(f"{lines} set{'s another name' if one else ' other names'}.")
        else:
            said.append(
                f"{lines} {'does' if one else 'do'} not start with a name and an equals sign. "
                f"If {'that line' if one else 'one of them'} is the key, write {KEY_NAME}= directly in front of it, "
                "on the same line."
            )
    more = len(entries) - MISSING_KEY_LINES
    if more > 0:
        said.append(f"There {'is' if more == 1 else 'are'} {more} more line{'' if more == 1 else 's'} with text.")
    if any("\x00" in name for _number, name, _value in entries):
        said.append("The file may have been saved as UTF-16 without a mark. Save it as UTF-8.")
    return with_environment(
        f"{file} was read, and no line in it starts with {KEY_NAME}=. {' '.join(said)} No part of the file is shown here."
    )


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
    from . import versions
    from .server import build_app
    from .types import JevError

    try:
        load_env_file(Path(".env"))
        settings = _settings(args.settings)
        whole = len(load_deck(args.deck).slides)

        def version_of(number: int) -> tuple[Any, dict[str, Any]]:
            """The deck and the page payload for one version, both read fresh from the deck folder."""
            whole_deck = load_deck(args.deck)
            # The room sees the stage page, so the speaker notes are cut out before anything is served.
            whole_payload = without_notes(deck_page(args.deck))
            if number == versions.WHOLE:
                return whole_deck, whole_payload
            chosen = versions.load(Path(args.deck) / "versions.json")
            keep = versions.kept([slide.id for slide in whole_deck.slides], chosen, number)
            return versions.narrow(whole_deck, whole_payload, keep)

        deck, payload = version_of(args.version)
    except (SettingsError, DeckError, versions.VersionError, OSError) as error:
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

    def switch(number: int) -> tuple[Director, dict[str, Any]]:
        """A director for another version of the deck, on the same settings, Jev mode and recording.

        Used by the review page's Present button (POST /api/present/version)."""
        new_deck, new_payload = version_of(number)
        new_client = make_client(new_deck, settings, simulate=args.simulate)
        return Director(new_deck, settings, new_client, recorder=recorder), new_payload
    recorder.meta(
        settings=settings,
        deck=deck,
        simulated=client.simulated,
        model=director.model,
        started_wall=started.isoformat(timespec="seconds"),
    )
    app = build_app(
        director,
        stage_dir=stage_dir,
        deck_dir=Path(args.deck),
        deck_payload=payload,
        host=args.host,
        notes_path=Path(args.notes),
        version=args.version,
        switch=switch,
    )

    shown_host = "localhost" if args.host in ("127.0.0.1", "0.0.0.0", "::") else args.host
    print(f"Stage page:  http://{shown_host}:{args.port}/")
    print(f"Audience:    http://{shown_host}:{args.port}/?audience  (slides only, for the second screen)")
    print(f"Review page: http://{shown_host}:{args.port}/review  (notes go to {args.notes})")
    print(f"Version:     {args.version}, {len(deck.slides)} of {whole} slides")
    print(f"Deck:        {len(deck.slides)} slides, {sum(len(s.points) for s in deck.slides)} talking points, {len(deck.blocks)} blocks")
    if client.simulated:
        if args.simulate:
            print("Jev:         SIMULATED, because --simulate was given.")
        else:
            print(f"Jev:         SIMULATED, because no API key was found. {missing_key_reason()}")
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
    from .measure import SESSION_MINUTES, tick_cost
    from .questions import build_questions, build_state
    from .rehearse import TYPICAL_LATENCY_S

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
        # The same arithmetic as the table of `measure`, with a typical latency in place of a measured one.
        cost = tick_cost(
            latency_ms=TYPICAL_LATENCY_S * 1000.0,
            input_tokens=tokens,
            price_per_million_usd=price,
            floor_s=settings.tick.floor_s,
        )
        print(
            f"One tick, {mode:4} mode: {len(questions):3} questions, about {tokens:,.0f} input tokens "
            f"(estimated), about ${cost['session_cost_usd']:.2f} for {SESSION_MINUTES:g} minutes of speech without a pause"
        )
    floor = settings.tick.floor_s
    requests = f"{cost['ticks_in_session']:,.0f} requests in {SESSION_MINUTES:g} minutes"
    if floor >= TYPICAL_LATENCY_S:
        pace = f"at most one request every {floor:g} s (tick.floor_s), so at most {requests}"
    else:
        pace = (
            f"one request after the other, about one every {TYPICAL_LATENCY_S:g} s, which is what an answer "
            f"typically takes (tick.floor_s is {floor:g} s), so about {requests}"
        )
    print(f"Pace:            while someone speaks, {pace}. Silence sends nothing, so a real session costs less.")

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
    serve.add_argument(
        "--notes",
        default="review/notes.json",
        help="where the review page (/review) keeps its notes (default: review/notes.json)",
    )
    serve.add_argument(
        "--version",
        type=int,
        default=1,
        help="the version of the deck to talk on, made on the review page (default: 1, the whole deck)",
    )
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
