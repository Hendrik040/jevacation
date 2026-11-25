"""The command line of the speech-to-text benchmark: `python -m director.bench <command>`.

    passage   print the text to read aloud (deck/bench_passage.txt)
    serve     serve the benchmark page for a live run with the microphone, and store its results
    whisper   stream a WAV recording to a local Whisper server, without a browser, and store the result
    chrome    play a WAV recording into the benchmark page in Chrome (could not be tested against a real Chrome)
    score     compare the engines in one or more result files

None of these commands downloads a model or starts a Whisper server. The Whisper engine needs a
WhisperLiveKit server that the presenter starts himself:

    wlk --model base.en --language en --pcm-input --port 8000 --log-level INFO

The wlk command comes with `pip install whisperlivekit`, which needs Python 3.11, 3.12 or 3.13.
Its first start downloads two model files of about 140 MB each: base.en.pt from
openaipublic.azureedge.net, and the same model in a second format from huggingface.co. It also
fetches a short recording to warm up with (jfk.wav, about 0.4 MB) from github.com.

Exit codes: 0 when the command did its work, 1 when a run failed (no server, no result in time, an
engine error), 2 for wrong input (arguments, an unreadable file, a page that is not built yet).
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import json
import math
import platform
import sys
import textwrap
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import quote

from . import metrics, results
from .audio import AudioError, read_wav
from .results import ResultError
from .wlk import DEFAULT_URL, SERVER_COMMAND, SERVER_DOWNLOAD_NOTE, SERVER_INSTALL_NOTE, WlkError, shown_address

ENGINES = ("chrome", "whisper")
DEFAULT_PORT = 8766
CAVEAT = (
    "Read these numbers with care: one reading of one passage is an indication, not a statistic. "
    "Background noise, the microphone and the way the passage was read all move them. The delay against "
    "the speech itself is not measured, because nobody recorded when each word was spoken."
)


def _fail(message: str, code: int = 1) -> int:
    """Print a plain message for the presenter on standard error and return the exit code."""
    print(message, file=sys.stderr)
    return code


def _engines(text: str) -> list[str]:
    """Parse --engines: a comma-separated list of known engines, each at most once."""
    names = [part.strip().lower() for part in text.split(",") if part.strip()]
    if not names:
        raise argparse.ArgumentTypeError("name at least one engine: chrome, whisper or both")
    for name in names:
        if name not in ENGINES:
            raise argparse.ArgumentTypeError(f"{name!r} is not an engine here; the engines are chrome and whisper")
    if len(set(names)) != len(names):
        raise argparse.ArgumentTypeError("each engine may be named only once")
    return names


def _port(text: str) -> int:
    """Parse a port number from 1 to 65535."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a port number") from None
    if not 1 <= value <= 65535:
        raise argparse.ArgumentTypeError("a port is a number from 1 to 65535")
    return value


def _positive(text: str) -> float:
    """Parse a number above zero."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError("the number must be above zero")
    return value


def _ws_url(text: str) -> str:
    """Parse a ws:// or wss:// address."""
    if not text.startswith(("ws://", "wss://")):
        raise argparse.ArgumentTypeError(
            "the Whisper server address must start with ws:// or wss://, for example ws://localhost:8000/asr"
        )
    return text


def _read_text(path: Path, what: str) -> str:
    """Read a text file, or raise ResultError with a plain sentence."""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ResultError(f"The {what} {path} does not exist.") from None
    except IsADirectoryError:
        raise ResultError(f"The {what} {path} is a folder, not a file.") from None
    except UnicodeDecodeError:
        raise ResultError(f"The {what} {path} is not UTF-8 text.") from None
    except OSError as error:
        raise ResultError(f"The {what} {path} could not be read: {error.strerror or error}.") from None


def load_passage(args: argparse.Namespace) -> str:
    """The passage to read aloud: --passage FILE, or bench_passage.txt in the deck folder."""
    path = Path(args.passage) if getattr(args, "passage", None) else Path(args.deck) / "bench_passage.txt"
    text = _read_text(path, "passage file").strip()
    if not text:
        raise ResultError(f"The passage file {path} is empty.")
    return text


def load_terms(deck: str | Path) -> list[str]:
    """The names and jargon to check: the "vocabulary" of talk.json in the deck folder."""
    path = Path(deck) / "talk.json"
    try:
        data = json.loads(_read_text(path, "deck file"))
    except ValueError:
        raise ResultError(f"The deck file {path} does not hold valid JSON.") from None
    vocabulary = data.get("vocabulary") if isinstance(data, dict) else None
    if not isinstance(vocabulary, list) or not all(isinstance(term, str) for term in vocabulary):
        raise ResultError(f'The deck file {path} has no list of texts under "vocabulary".')
    return list(vocabulary)


def _whisper_help(url: str) -> list[str]:
    """The lines that say what the Whisper engine needs."""
    return [
        f"a WhisperLiveKit server at {shown_address(url)}, started in another terminal with:",
        f"  {SERVER_COMMAND}",
        SERVER_INSTALL_NOTE,
        SERVER_DOWNLOAD_NOTE,
    ]


# ------------------------------------------------------------------- passage


def cmd_passage(args: argparse.Namespace) -> int:
    try:
        text = load_passage(args)
    except ResultError as error:
        return _fail(str(error), 2)
    print(text)
    return 0


# ------------------------------------------------------------------- score


def _split_terms(text: str) -> list[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def score_files(paths: Sequence[str], reference_path: str | None, terms_text: str | None) -> str:
    """The comparison of every engine in the given result files, as text. Raises ResultError for a bad file."""
    loaded = [(Path(p), results.load(p)) for p in paths]
    reference = _read_text(Path(reference_path), "reference file") if reference_path else None
    terms = _split_terms(terms_text) if terms_text is not None else None
    several = len(loaded) > 1
    lines: list[str] = [f"Speech-to-text benchmark: {len(loaded)} result file{'s' if several else ''}"]
    reports: list[metrics.EngineReport] = []
    notes: list[str] = []
    for index, (path, result) in enumerate(loaded, start=1):
        tag = f" {index}" if several else ""
        engines = ", ".join(result["engines"])
        label = f'"{result["label"]}"' if result["label"] else "no label"
        lines.append(
            f"  {index}. {path}: {label}, {result['source']} run started {result['started']}, "
            f"{result['seconds']:.0f} s, engines {engines}"
        )
        reports += results.score_result(result, reference=reference, terms=terms, name_format="{engine}" + tag)
        for name, engine in result["engines"].items():
            if engine["error"]:
                notes.append(f"{name}{tag} reported a problem: {engine['error']}")
            elif not engine["events"]:
                notes.append(f"{name}{tag} produced no words at all.")
    lines.append(
        f"Reference: {'the file ' + reference_path if reference_path else 'the passage stored in each result'}"
        f"; key terms: {'as given with --terms' if terms is not None else 'those stored in each result'}."
    )
    lines.append("")
    lines.append(metrics.format_table(reports))
    if notes:
        lines.append("")
        lines.extend(notes)
    for index, (_path, result) in enumerate(loaded, start=1):
        names = [name for name, engine in result["engines"].items() if engine["events"]]
        tag = f" {index}" if several else ""
        for i, first in enumerate(names):
            for second in names[i + 1 :]:
                pair = results.pairwise_delay(
                    results.engine_events(result, first),
                    results.engine_events(result, second),
                    (first + tag, second + tag),
                )
                lines.append("")
                lines.append(results.format_pair_delay(pair))
    lines.append("")
    lines.append(CAVEAT)
    return "\n".join(lines)


def cmd_score(args: argparse.Namespace) -> int:
    try:
        print(score_files(args.files, args.reference, args.terms))
    except ResultError as error:
        return _fail(str(error), 2)
    return 0


# ------------------------------------------------------------------- whisper


def _user_agent() -> str:
    import aiohttp

    return f"python -m director.bench whisper (Python {platform.python_version()}, aiohttp {aiohttp.__version__})"


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def cmd_whisper(args: argparse.Namespace) -> int:
    from . import wlk

    try:
        passage = load_passage(args)
        terms = load_terms(args.deck)
        audio = read_wav(args.wav)
    except ResultError as error:
        return _fail(str(error), 2)
    except AudioError as error:
        return _fail(str(error), 2)
    seconds = audio.duration / args.speed
    print(
        f"Streaming {args.wav} ({audio.duration:.1f} s of audio) to the Whisper server at {shown_address(args.url)}"
        f" at {args.speed:g} times real time. This takes about {seconds + 2:.0f} seconds."
    )
    started = _iso_now()

    def show(event: dict[str, Any]) -> None:
        if event["final"] and event["text"]:
            print(f"  {event['t']:6.1f} s  {event['text']}")

    try:
        run = asyncio.run(
            wlk.stream(
                audio,
                args.url,
                lang="en-US",
                phrases=terms,
                speed=args.speed,
                on_event=show,
                stop_timeout=args.stop_timeout,
            )
        )
    except WlkError as error:
        return _fail(str(error), 1)
    except KeyboardInterrupt:
        return _fail("Stopped before the recording was finished. Nothing was stored.", 1)
    body = {
        "version": results.VERSION,
        "label": args.label,
        "started": started,
        "user_agent": _user_agent(),
        "seconds": round(run.seconds, 3),
        "passage": passage,
        "terms": terms,
        "engines": {
            "whisper": {
                "events": run.events,
                "statuses": run.statuses,
                "capabilities": run.capabilities(),
                "error": run.error,
            }
        },
    }
    try:
        path = results.save(body, args.out, source="wav")
        updates = path.with_name(path.stem + ".updates.jsonl")
        with open(updates, "w", encoding="utf-8") as handle:
            for item in run.updates:
                handle.write(json.dumps(item, ensure_ascii=False) + "\n")
    except (ResultError, OSError) as error:
        message = str(error) if isinstance(error, ResultError) else f"{error.strerror or error}"
        return _fail(f"The result could not be stored in {args.out}: {message}", 1)
    print()
    print(score_files([str(path)], None, None))
    print()
    print(f"Stored: {results.relative_path(path)}")
    print(f"Every update the server sent, with its arrival time: {results.relative_path(updates)}")
    if run.error:
        return _fail(f"The run did not finish normally: {run.error}", 1)
    if not run.ready_to_stop:
        print("Note: the server did not confirm that it had finished the audio, so the last words may be missing.")
    return 0


# ------------------------------------------------------------------- serve


def _bench_config(args: argparse.Namespace, engines: list[str]) -> Any:
    from .server import BenchConfig

    return BenchConfig(
        passage=load_passage(args),
        terms=load_terms(args.deck),
        engines=engines,
        whisper_url=args.whisper_url,
        lang="en-US",
        label=args.label,
        results_dir=Path(args.out),
    )


def _listen_error(error: OSError, host: str, port: int) -> str:
    """A plain sentence for a port that cannot be used."""
    if error.errno == errno.EADDRINUSE:
        reason = "another program is already using that port"
    elif error.errno == errno.EACCES:
        reason = "this user is not allowed to use that port"
    elif error.errno == errno.EADDRNOTAVAIL:
        reason = "this computer has no such address"
    else:
        reason = (error.strerror or type(error).__name__).rstrip(".")
    return (
        f"Cannot listen on {host}, port {port}: {reason}. Stop the other program, or choose another port with --port."
    )


def cmd_serve(args: argparse.Namespace) -> int:
    from aiohttp import web

    from .server import build_app

    try:
        config = _bench_config(args, args.engines)
    except ResultError as error:
        return _fail(str(error), 2)
    stage = Path(args.stage)
    app = build_app(config, stage_dir=stage, host=args.host)
    shown_host = "localhost" if args.host in ("127.0.0.1", "0.0.0.0", "::") else args.host
    print(f"Benchmark page:  http://{shown_host}:{args.port}/  (open it in Google Chrome)")
    if not (stage / "bench.html").is_file():
        print(
            f"                 The page itself ({stage / 'bench.html'}) is not built yet; until it is, "
            "the address shows a notice."
        )
    print(f"Engines:         {', '.join(args.engines)}")
    if "chrome" in args.engines:
        print("Chrome needs:    Google Chrome, online (its recognition runs on Google's servers unless on-device")
        print("                 recognition is available), and permission to use the microphone on this page.")
    if "whisper" in args.engines:
        lines = _whisper_help(args.whisper_url)
        print(f"Whisper needs:   {lines[0]}")
        for line in lines[1:]:
            print(f"                 {line}")
    print(
        f"Results:         stored in {Path(args.out)}{'' if str(args.out).endswith('/') else '/'} "
        "when a run ends; compare them with: python -m director.bench score <file>"
    )
    print("Stop with Ctrl+C.")
    try:
        web.run_app(app, host=args.host, port=args.port, print=None, handle_signals=True)
    except OSError as error:
        return _fail(_listen_error(error, args.host, args.port), 1)
    return 0


# ------------------------------------------------------------------- chrome


CHROME_CHECKS = (
    "Check that the page loaded in that Chrome window, that Chrome may use the microphone and speech recognition "
    "(it needs the internet for Google's recognition), and, for Whisper, that the server is running"
)


async def _chrome_run(args: argparse.Namespace, config: Any, chrome_path: str, workspace: Path) -> tuple[int, str]:
    """Serve the page, start Chrome on it and wait for the result. Returns the exit code and the text to print."""
    from aiohttp import web

    from . import chrome
    from .server import RESULTS, build_app

    wav, duration = chrome.prepare_wav(args.wav, workspace)
    seconds = math.ceil(duration + 8)
    timeout = args.timeout if args.timeout is not None else seconds + 30
    app = build_app(config, stage_dir=Path(args.stage), host="127.0.0.1")
    runner = web.AppRunner(app, handle_signals=False)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", args.port)
        try:
            await site.start()
        except OSError as error:
            return 1, _listen_error(error, "127.0.0.1", args.port)
        try:
            # Chrome may look up "localhost" as ::1 first; answering there too saves it a failed attempt.
            await web.TCPSite(runner, "::1", args.port).start()
        except OSError:
            pass  # a computer without IPv6 is served on 127.0.0.1 alone
        url = f"http://localhost:{args.port}/?auto=1&seconds={seconds}&label={quote(args.label, safe='')}"
        profile = workspace / "profile"
        profile.mkdir()
        print(f"Playing {args.wav} ({duration:.1f} s) into {url} in Chrome ({chrome_path}).")
        print(f"Waiting up to {timeout:.0f} seconds for the page to send its result.")
        process = chrome.launch(chrome_path, chrome.chrome_flags(wav, profile, url))
        try:
            queue: asyncio.Queue = app[RESULTS]
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            while True:
                left = deadline - loop.time()
                if left <= 0:
                    return 1, (
                        f"No result arrived from the benchmark page within {timeout:.0f} seconds. {CHROME_CHECKS}."
                    )
                try:
                    path, _ = await asyncio.wait_for(queue.get(), min(0.5, left))
                    break
                except asyncio.TimeoutError:
                    pass
                if process.poll() is not None:
                    return 1, (
                        f"Chrome closed (exit code {process.returncode}) before the page sent its result. "
                        f"{CHROME_CHECKS}."
                    )
        finally:
            await asyncio.to_thread(chrome.stop, process)
        report = score_files([str(path)], None, None)
        return 0, f"{report}\n\nStored: {results.relative_path(path)}"
    finally:
        await runner.cleanup()


def cmd_chrome(args: argparse.Namespace) -> int:
    from . import chrome

    stage = Path(args.stage)
    if not (stage / "bench.html").is_file():
        return _fail(
            f"The benchmark page {stage / 'bench.html'} is not built yet, so Chrome would have nothing to "
            "run. Use the whisper command for a run without the browser until it is.",
            2,
        )
    try:
        config = _bench_config(args, args.engines)
        chrome_path = chrome.find_chrome(args.chrome)
        read_wav(args.wav)
    except (ResultError, chrome.ChromeError, AudioError) as error:
        return _fail(str(error), 2)
    workspace = chrome.make_workspace()
    try:
        code, text = asyncio.run(_chrome_run(args, config, chrome_path, workspace))
    except chrome.ChromeError as error:
        code, text = 1, str(error)
    except AudioError as error:
        code, text = 2, str(error)
    except KeyboardInterrupt:
        code, text = 1, "Stopped before the page sent its result. Nothing was stored by this command."
    finally:
        if not chrome.remove_workspace(workspace):
            print(f"The temporary folder {workspace} could not be removed. Delete it by hand.", file=sys.stderr)
    if code == 0:
        print(text)
        return 0
    return _fail(text, code)


# ------------------------------------------------------------------- parser


_WHISPER_NEEDS = "\x00whisper\x00"
"""A marker in a description, replaced by the paragraphs on the Whisper server (see `_describe`)."""


def _describe(text: str) -> str:
    """Wrap a help text into paragraphs, with the command that starts the Whisper server on a line of its own."""
    parts = text.split(_WHISPER_NEEDS)
    paragraphs = [textwrap.fill(" ".join(part.split()), 79) for part in parts if part.strip()]
    if len(parts) > 1:
        paragraphs.append(
            "The Whisper engine needs a WhisperLiveKit server that you start yourself, in another terminal:\n\n"
            f"  {SERVER_COMMAND}\n\n"
            + textwrap.fill(SERVER_INSTALL_NOTE, 79)
            + "\n\n"
            + textwrap.fill(f"{SERVER_DOWNLOAD_NOTE} No command here downloads a model or starts a server.", 79)
        )
    return "\n\n".join(paragraphs)


class _Parser(argparse.ArgumentParser):
    """An argument parser whose descriptions are wrapped by `_describe` and keep their line breaks."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        for key in ("description", "epilog"):
            if kwargs.get(key):
                kwargs[key] = _describe(kwargs[key])
        kwargs.setdefault("formatter_class", argparse.RawDescriptionHelpFormatter)
        super().__init__(*args, **kwargs)


def build_parser() -> argparse.ArgumentParser:
    """The argument parser of `python -m director.bench`."""
    whisper_needs = _WHISPER_NEEDS
    parser = _Parser(
        prog="python -m director.bench",
        description="Compare Chrome's built-in speech recognition with a local Whisper server on your own voice: "
        "accuracy, the names and jargon of the talk, and delay.",
        epilog=whisper_needs,
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="command", parser_class=_Parser)

    def deck_option(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--deck", default="deck", help="the deck folder, for the passage and the key terms (default: deck)"
        )

    passage = sub.add_parser(
        "passage",
        help="print the text to read aloud",
        description="Print the passage to read aloud for the benchmark (about two minutes). "
        "It needs deck/bench_passage.txt, or the file given with --passage.",
    )
    deck_option(passage)
    passage.add_argument("--passage", default=None, help="another passage file (default: <deck>/bench_passage.txt)")
    passage.set_defaults(run=cmd_passage)

    serve = sub.add_parser(
        "serve",
        help="serve the benchmark page for a live run with the microphone",
        description="Serve the benchmark page for a live run: open the address in Google Chrome, press Start, read "
        "the passage aloud and press Stop. The page sends its result here, and it is stored in bench-results/. "
        "Chrome's engine needs Google Chrome, online, with the microphone allowed." + whisper_needs,
    )
    deck_option(serve)
    serve.add_argument(
        "--port", type=_port, default=DEFAULT_PORT, help=f"the port to listen on (default: {DEFAULT_PORT})"
    )
    serve.add_argument("--host", default="127.0.0.1", help="the address to listen on (default: this computer only)")
    serve.add_argument(
        "--whisper-url",
        type=_ws_url,
        default=DEFAULT_URL,
        help=f"the address of the Whisper server (default: {DEFAULT_URL})",
    )
    serve.add_argument(
        "--engines",
        type=_engines,
        default=list(ENGINES),
        help="the engines to run, separated by commas (default: chrome,whisper)",
    )
    serve.add_argument("--label", default="", help="a note stored with every result, such as the microphone used")
    serve.add_argument("--passage", default=None, help="another passage file (default: <deck>/bench_passage.txt)")
    serve.add_argument("--stage", default="stage", help="the folder of the page (default: stage)")
    serve.add_argument("--out", default="bench-results", help="where results are stored (default: bench-results)")
    serve.set_defaults(run=cmd_serve)

    whisper = sub.add_parser(
        "whisper",
        help="stream a WAV recording to a local Whisper server, without a browser",
        description="Stream a WAV recording to a WhisperLiveKit server at the pace of the recording, record every "
        'update with its arrival time, and store a result file (source "wav", engine "whisper") in '
        "bench-results/. The key terms of the deck are sent as phrase hints, as the page does." + whisper_needs,
    )
    deck_option(whisper)
    whisper.add_argument("--wav", required=True, help="the recording: an uncompressed WAV file")
    whisper.add_argument(
        "--url", type=_ws_url, default=DEFAULT_URL, help=f"the address of the Whisper server (default: {DEFAULT_URL})"
    )
    whisper.add_argument("--label", default="", help="a note stored with the result")
    whisper.add_argument(
        "--speed",
        type=_positive,
        default=1.0,
        help="how fast to send the audio; 1.0 is real time, which the delay figures assume",
    )
    whisper.add_argument("--passage", default=None, help="the text that was read (default: <deck>/bench_passage.txt)")
    whisper.add_argument("--out", default="bench-results", help="where the result is stored (default: bench-results)")
    whisper.add_argument(
        "--stop-timeout",
        type=_positive,
        default=30.0,
        help="how long to wait for the server to finish after the audio ended (default: 30)",
    )
    whisper.set_defaults(run=cmd_whisper)

    chrome = sub.add_parser(
        "chrome",
        help="play a WAV recording into the benchmark page in Chrome (untested against a real Chrome)",
        description="The repeatable run: serve the benchmark page, start your own Google Chrome with a fresh "
        "temporary profile and a fake microphone that plays the recording once, wait for the page to send its "
        "result, close Chrome, remove the temporary profile and print the comparison. This path could not be "
        "tested against a real Chrome where it was written, only against a fake one: check it on your own "
        "computer first. It needs Google Chrome (found in its usual places, or given with --chrome) and the "
        "benchmark page stage/bench.html." + whisper_needs,
    )
    deck_option(chrome)
    chrome.add_argument("--wav", required=True, help="the recording: an uncompressed WAV file")
    chrome.add_argument(
        "--engines",
        type=_engines,
        default=list(ENGINES),
        help="the engines to run, separated by commas (default: chrome,whisper)",
    )
    chrome.add_argument("--chrome", default=None, help="the path of the Chrome program, when it is not found by itself")
    chrome.add_argument(
        "--port", type=_port, default=DEFAULT_PORT, help=f"the port to serve on (default: {DEFAULT_PORT})"
    )
    chrome.add_argument("--label", default="", help="a note stored with the result")
    chrome.add_argument(
        "--timeout",
        type=_positive,
        default=None,
        help="how many seconds to wait for the result (default: the recording's length plus 38)",
    )
    chrome.add_argument(
        "--whisper-url",
        type=_ws_url,
        default=DEFAULT_URL,
        help=f"the address of the Whisper server (default: {DEFAULT_URL})",
    )
    chrome.add_argument("--passage", default=None, help="the text that was read (default: <deck>/bench_passage.txt)")
    chrome.add_argument("--stage", default="stage", help="the folder of the page (default: stage)")
    chrome.add_argument("--out", default="bench-results", help="where results are stored (default: bench-results)")
    chrome.set_defaults(run=cmd_chrome)

    score = sub.add_parser(
        "score",
        help="compare the engines in one or more result files",
        description="Print the comparison of every engine in the given result files: word error rate, key terms, "
        "revisions, and for two engines of the same run how much later one showed each word than the other. "
        "It needs result files written by serve, chrome or whisper.",
    )
    score.add_argument("files", nargs="+", help="result files (bench-results/*.json)")
    score.add_argument("--reference", default=None, help="a text file with what was read (default: the stored passage)")
    score.add_argument("--terms", default=None, help="key terms separated by commas (default: the stored terms)")
    score.set_defaults(run=cmd_score)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command and return its exit code."""
    args = build_parser().parse_args(argv)
    return int(args.run(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
