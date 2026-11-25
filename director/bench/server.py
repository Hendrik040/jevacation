"""The small web server of the speech-to-text benchmark: serves the benchmark page and stores its results.

    GET  /                   the page, stage/bench.html (a plain notice while that file does not exist yet)
    GET  /stage/...          the page's own files (stage/bench.js, stage/bench.css, stage/stt/...)
    GET  /api/bench/config   {"version": 1, "passage", "terms", "engines", "whisper_url", "lang", "label"}
    POST /api/bench/result   a result (see director/bench/results.py), at most 4 MB of JSON.
                             200 {"saved": "<path relative to the folder the server was started in>"},
                             400 {"error": "<plain sentence>"} for a body that does not match,
                             403 for a page from another site, 413 for a body that is too large.

It uses the same guard as the director's server (director.server.local_guard): when it listens on
this computer only, a request addressed to another host name is refused, and every answer is
marked no-cache. A POST that carries an Origin header must come from the page's own origin, so a
web page from another site cannot store files here. Static files are served without following
symbolic links and without folder listings.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Callable, Sequence

from aiohttp import web

from director.server import local_guard, same_origin

from . import results

__all__ = ["ENGINES", "NOT_BUILT_PAGE", "RESULTS", "BenchConfig", "build_app"]

ENGINES = ("chrome", "whisper")
"""The engines the benchmark knows, in the order the page shows them."""

NOT_BUILT_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Benchmark page not built yet</title>
<meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="font: 18px/1.5 system-ui, sans-serif; max-width: 40em; margin: 3em auto; padding: 0 1em">
<h1>The benchmark page is not built yet</h1>
<p>This server works, but the file stage/bench.html does not exist yet, so there is nothing to show here.
Once that file is in place, reload this page.</p>
<p>A recording can be measured without the page: <code>python -m director.bench whisper --wav FILE</code>.</p>
</body></html>
"""
"""What GET / answers while stage/bench.html does not exist."""

RESULTS = web.AppKey("bench_results", asyncio.Queue)
"""A queue that receives (path, result) for every stored result, so that a command can wait for one."""


class BenchConfig:
    """What GET /api/bench/config tells the page, and where results are stored."""

    def __init__(
        self,
        *,
        passage: str,
        terms: Sequence[str],
        engines: Sequence[str] = ENGINES,
        whisper_url: str = "ws://localhost:8000/asr",
        lang: str = "en-US",
        label: str = "",
        results_dir: Path = Path("bench-results"),
        base_dir: Path | None = None,
    ) -> None:
        self.passage = passage
        self.terms = list(terms)
        self.engines = list(engines)
        self.whisper_url = whisper_url
        self.lang = lang
        self.label = label
        self.results_dir = Path(results_dir)
        self.base_dir = base_dir or Path.cwd()
        """The folder the saved path is given relative to: the folder the server was started in."""

    def payload(self) -> dict[str, Any]:
        """The JSON of GET /api/bench/config."""
        return {
            "version": results.VERSION,
            "passage": self.passage,
            "terms": self.terms,
            "engines": self.engines,
            "whisper_url": self.whisper_url,
            "lang": self.lang,
            "label": self.label,
        }


def _error(status: int, message: str) -> web.Response:
    """A JSON error answer with one plain sentence."""
    return web.json_response({"error": message}, status=status)


def build_app(
    config: BenchConfig,
    *,
    stage_dir: Path,
    host: str,
    on_result: Callable[[Path, dict[str, Any]], None] | None = None,
) -> web.Application:
    """The benchmark web application. `host` is the address it listens on (see director.server.local_guard)."""
    stage_dir = Path(stage_dir)

    async def index(request: web.Request) -> web.StreamResponse:
        page = stage_dir / "bench.html"
        if page.is_file():
            return web.FileResponse(page)
        return web.Response(text=NOT_BUILT_PAGE, content_type="text/html")

    async def api_config(request: web.Request) -> web.Response:
        return web.json_response(config.payload())

    async def api_result(request: web.Request) -> web.Response:
        if not same_origin(request):
            return _error(403, "This server only stores results sent by its own benchmark page.")
        if request.content_length is not None and request.content_length > results.MAX_BODY_BYTES:
            return _error(413, "The result is larger than 4 MB, so it was not stored.")
        if request.content_type != "application/json":
            return _error(400, "A result must be sent as JSON, with the Content-Type application/json.")
        try:
            raw = await request.read()
        except web.HTTPRequestEntityTooLarge:
            return _error(413, "The result is larger than 4 MB, so it was not stored.")
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return _error(400, "The result is not valid JSON.")
        try:
            path = results.save(body, config.results_dir, source="page")
        except results.ResultError as error:
            return _error(400, str(error))
        except OSError as error:
            return _error(500, f"The result could not be stored in {config.results_dir}: {error.strerror or error}.")
        stored = results.load(path)
        request.app[RESULTS].put_nowait((path, stored))
        if on_result is not None:
            on_result(path, stored)
        return web.json_response({"saved": results.relative_path(path, config.base_dir)})

    app = web.Application(middlewares=[local_guard(host)], client_max_size=results.MAX_BODY_BYTES)
    app[RESULTS] = asyncio.Queue()
    app.router.add_get("/", index)
    app.router.add_get("/api/bench/config", api_config)
    app.router.add_post("/api/bench/result", api_result)
    if stage_dir.is_dir():
        app.router.add_static("/stage/", stage_dir, show_index=False, follow_symlinks=False)
    return app
