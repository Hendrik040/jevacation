# Review Page and Audience Window Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A `/review` page on the deck server for pinning comments, drawing and asking for text changes on the real slides, saved to `review/notes.json`; and an audience window (`/?audience`) that shows only the slide while the normal stage page stays the presenter screen.

**Architecture:** A small store module (`director/review.py`) owns the notes file: load, validate, apply one operation, write atomically. `director/server.py` gets four routes around it plus a fresh deck read. The stage page learns an audience flag (pure helpers in `stage/ui-audience.js`). The review page is plain ES modules: pure logic in `stage/review-core.js` (tested with `node --test`), DOM work in `stage/review.js`.

**Tech Stack:** Python 3 + aiohttp (existing), pytest; vanilla ES modules and CSS; Node 25 `node:test` for the pure JS (no dependencies).

**Spec:** `docs/superpowers/specs/2026-11-29-review-mode-design.md`

## Global Constraints

- No live Jev calls, no `.env`, no push, no Playwright/Chromium download (rules from `HANDOFF-jevacation.md`).
- No new dependency, no build step. Python runs as `PYTHONPATH=. ../jevacation/.venv/bin/python -m pytest tests/unit tests/integration -q -o addopts=""` from the worktree root.
- Slide files are never written by the review page or the server.
- Notes file: `review/notes.json`, `{"version": 1, "notes": [...]}`; kinds `pin | stroke | text | slide`; status `open | done`; coordinates in the 1920 by 1080 frame.
- Limits: 256 KB per POST body, 5 MB per notes file.
- Every new route sits behind `local_guard`; the POST also requires `same_origin`.
- The normal stage view (no `?audience`) must look and behave exactly as today.

## Review Focus

1. Claude edits `review/notes.json` (marks a note done) while the page is open, then Hendrik adds a note: Claude's edit must survive. Test in Task 2 (`test_an_edit_to_the_file_between_two_posts_is_kept`).
2. The notes file is hand-edited into invalid JSON: GET answers 500 with a message naming the file, POST refuses and does not overwrite it. Test in Task 2.
3. A save fails (server stopped): the note stays on the page marked "not saved" with a retry. Task 5 manual check, step 6.
4. A note whose slide was removed from the deck: listed under "removed slides", not lost. Test in Task 4 (`slideCounts`).
5. A clicker sends PageDown while the audience window has focus: the slide moves on both screens. Test in Task 3 (`audienceAllows("PageDown")`).

---

### Task 1: The notes store

**Files:**
- Create: `director/review.py`
- Test: `tests/unit/test_review.py`

**Interfaces:**
- Produces:
  - `class ReviewError(ValueError)`: the message is shown to the user as is.
  - `MAX_REQUEST_BYTES = 256 * 1024`, `MAX_FILE_BYTES = 5 * 1024 * 1024`, `KINDS = ("pin", "stroke", "text", "slide")`.
  - `empty() -> dict`: `{"version": 1, "notes": []}`.
  - `load(path: Path) -> dict`: `empty()` when the file is missing; `ReviewError` naming the path when it is not valid JSON or fails `validate`.
  - `validate(doc: dict) -> None`: raises `ReviewError`.
  - `apply(doc: dict, op: dict, now: str) -> tuple[dict, dict | None]`: returns a new document and the note added or changed (`None` for delete). Never mutates `doc`.
  - `save(path: Path, doc: dict) -> None`: validates, refuses over `MAX_FILE_BYTES`, creates the folder, writes `json.dumps(doc, indent=2, ensure_ascii=False) + "\n"` to a temporary file in the same folder and `os.replace`s it.
- Operations:
  - `{"op": "add", "note": {...}}`: the page sends every field except `id`, `status`, `created`, `reply`; the store sets `id` = `"n" + str(highest number + 1)`, `status` = `"open"`, `created` = `now`.
  - `{"op": "update", "id": "n3", "changes": {...}}`: only `comment`, `text_wanted`, `status` may change.
  - `{"op": "delete", "id": "n3"}`.
- Note rules (`validate`): `slide` non-empty string ≤ 200; `slide_title` string ≤ 500; `kind` in `KINDS`; `comment` and `text_wanted` strings ≤ 4000; `reply` string ≤ 4000; `status` in `("open", "done")`; `at` `{x, y}` numbers within 0..1920 and 0..1080; `points` list of `[x, y]` pairs within the frame, 2..5000 of them; `box` `{x, y, w, h}` numbers, w and h ≥ 0; `under` list of ≤ 5 `{tag, text}` strings (text ≤ 500); `target` `{tag, path, text_now}` strings (text_now ≤ 4000, path ≤ 500). Required per kind: pin → `at`; stroke → `points` and `box`; text → `target` and `text_wanted`; slide → `comment`. Unknown fields are refused. Ids are unique.

- [ ] **Step 1: Write the failing tests** in `tests/unit/test_review.py`:
  - `test_missing_file_loads_empty` (`load(tmp/"none.json") == empty()`)
  - `test_add_sets_id_status_and_time` (two adds → ids `n1`, `n2`; status `open`; `created == now`)
  - `test_ids_continue_after_the_highest` (doc with `n7` → next add is `n8`, also after deleting `n7` from a doc holding `n3`, next is `n4`)
  - `test_add_does_not_change_the_document_passed_in`
  - `test_each_kind_needs_its_fields` (parametrized: pin without `at`, stroke without `points`, text without `text_wanted`, slide without `comment` → `ReviewError`)
  - `test_points_outside_the_frame_are_refused` (`[1921, 0]`, `[0, -1]`)
  - `test_unknown_fields_and_unknown_ops_are_refused`
  - `test_update_changes_only_allowed_fields` (`status` to `done` works; `slide` in changes → `ReviewError`; unknown id → `ReviewError`)
  - `test_delete_removes_the_note` and `test_delete_unknown_id_is_refused`
  - `test_save_writes_formatted_json_and_round_trips` (file text ends with `"\n"`, `load` gives the same doc)
  - `test_save_leaves_no_temporary_file` (folder holds only `notes.json`)
  - `test_save_refuses_a_document_over_the_file_limit` (monkeypatch `MAX_FILE_BYTES` small; old file unchanged)
  - `test_invalid_json_on_disk_names_the_file` (`ReviewError` message contains the path)

- [ ] **Step 2: Run them, expect FAIL** (`ModuleNotFoundError: director.review`)

Run: `PYTHONPATH=. ../jevacation/.venv/bin/python -m pytest tests/unit/test_review.py -q -o addopts=""`

- [ ] **Step 3: Implement `director/review.py`** with the interface above. Validation is hand-written (no schema library), one helper per field shape.

- [ ] **Step 4: Run the tests, expect PASS**

- [ ] **Step 5: Commit** `review: a store for the review page's notes`

### Task 2: The server routes

**Files:**
- Modify: `director/server.py` (`build_app`, new handlers), `director/__main__.py:297` (pass `notes_path`)
- Test: `tests/integration/test_review_server.py`; `tests/integration/server_kit.py` (`start_rig` gets `notes_path: Path | None = None`, default `root / "review" / "notes.json"`, and passes it through)

**Interfaces:**
- Consumes: Task 1 (`load`, `apply`, `save`, `ReviewError`, `MAX_REQUEST_BYTES`); `deck_page(root)` and `DeckError` from `director/deck.py`; `same_origin` in `server.py`.
- Produces:
  - `build_app(..., notes_path: Path = Path("review/notes.json"))`.
  - `GET /review` → `stage_dir / "review.html"`.
  - `GET /api/review/deck` → `deck_page(deck_dir)` read now (in `asyncio.to_thread`); on `DeckError` 500 `{"error": str(error)}`.
  - `GET /api/review/notes` → the document; on `ReviewError` 500 `{"error": ...}`.
  - `POST /api/review/notes` → body is one operation; answers `{"note": note_or_null, "notes": doc}`. 403 when not `same_origin`; 415 unless `Content-Type` is `application/json`; 413 over `MAX_REQUEST_BYTES` (read with `request.content.read(MAX_REQUEST_BYTES + 1)`, so the app-wide 64 KB `client_max_size` does not apply); 400 `{"error": ...}` on bad JSON or `ReviewError`. Load, apply and save run under one `asyncio.Lock`, re-reading the file every time.

- [ ] **Step 1: Write the failing tests** in `tests/integration/test_review_server.py` using `running(tmp_path, ...)` from `server_kit`:
  - `test_review_page_is_served` (a `review.html` written into `rig.site.stage_dir` comes back at `/review`)
  - `test_review_deck_is_read_fresh` (build a real deck folder with `make_site`/fixture helpers, change a slide file between two GETs, the second answer holds the new HTML). If the kit's site has no real deck folder, write a minimal one with `tests/fixtures` as `test_deck.py` does.
  - `test_notes_start_empty` (`{"version": 1, "notes": []}`)
  - `test_a_note_is_added_and_saved` (POST add pin → 200, `note.id == "n1"`, file on disk holds it)
  - `test_an_edit_to_the_file_between_two_posts_is_kept` (add n1; write the file with n1 `status: done`, `reply: "fixed"`; add n2; file holds both and n1 is still done)
  - `test_post_from_another_origin_is_refused` (`Origin: http://evil.example` → 403, file unchanged)
  - `test_post_needs_json` (text/plain → 415)
  - `test_post_over_the_limit_is_refused` (300 KB body → 413)
  - `test_a_bad_operation_is_refused_with_its_reason` (400, `error` mentions the field)
  - `test_an_invalid_notes_file_is_reported_and_kept` (file holds `{oops`; GET → 500 naming the file; POST → 400 or 500; file still `{oops`)
  - `test_review_routes_are_no_cache` (each GET has `Cache-Control: no-cache`)
- [ ] **Step 2: Run them, expect FAIL** (404s)
- [ ] **Step 3: Implement the routes and the `notes_path` parameter; pass `notes_path=Path("review/notes.json")` in `cmd_serve`.** `tests/integration/test_server.py::test_only_reading_is_allowed` stays as is (its paths are untouched).
- [ ] **Step 4: Run `tests/integration/test_review_server.py` and `tests/integration/test_server.py`, expect PASS**
- [ ] **Step 5: Commit** `server: routes for the review page and its notes`

### Task 3: The audience window

**Files:**
- Create: `stage/ui-audience.js`
- Modify: `stage/stage.js` (state, `press`, `TOGGLES`, `view`, `trayView`, speech start), `stage/ui-overlay.js` (`HELP_KEYS`)
- Test: `tests/js/audience.test.mjs`; `tests/e2e/stage_test_audience.mjs` (written, not run: Chromium is missing)

**Interfaces:**
- Produces (`stage/ui-audience.js`):
  - `isAudience(search: string) -> boolean`: true when the query has `audience` (`?audience`, `?audience=1`).
  - `AUDIENCE_KEYS`: `Set(["ArrowRight", "ArrowLeft", "PageDown", "PageUp", "Home", "End", "f"])`.
  - `audienceAllows(key: string) -> boolean`: lower-cases one-letter keys like `press` does.
  - `AUDIENCE_URL = "/?audience"`.
- In `stage.js`: `const audience = isAudience(window.location.search)`; when true, `state.overlay` and `state.tray` start false and `press` returns false at once for keys `audienceAllows` rejects; `view()` returns `typing: false, help: false, fatal: null`; the `listen` callback and `m` never start speech. On the presenter screen, `a` calls `window.open(AUDIENCE_URL, "jev-audience")`; `a` joins `TOGGLES`. `HELP_KEYS` gets `["a", "Open the audience window (slides only) for the second screen"]`.

- [ ] **Step 1: Write the failing node tests** in `tests/js/audience.test.mjs` (`node:test`, `node:assert/strict`):
  - `isAudience` true for `"?audience"`, `"?audience=1"`, `"?stt=chrome&audience"`; false for `""`, `"?audiences"`, `"?x=audience"`.
  - `audienceAllows` true for every slide key, `"PageDown"`, `"f"` and `"F"`; false for `" "`, `"q"`, `"m"`, `"/"`, `"Enter"`, `"c"`, `"o"`, `"t"`, `"a"`, `"?"`.
- [ ] **Step 2: Add `tests/integration/test_js.py`**: one test that runs `node --test tests/js/` with `subprocess.run` and asserts return code 0, printing stdout on failure; `pytest.skip` when `shutil.which("node")` is None. Run it, expect FAIL (module missing).
- [ ] **Step 3: Implement `stage/ui-audience.js` and wire it into `stage.js` and `ui-overlay.js`** as in Interfaces.
- [ ] **Step 4: Write `tests/e2e/stage_test_audience.mjs`** following `stage_test_keys.mjs` and `stage_mock.mjs`: with `?audience`, `.top`, `.bottom`, `.pills` are hidden; `q` and Space send nothing; ArrowRight sends a `key` message; a `show` from the mock changes the slide. Do not run it (no Chromium); note that in the commit message.
- [ ] **Step 5: Run `test_js.py` and the full Python suite, expect PASS**
- [ ] **Step 6: Manual check in the browser pane** (`director serve --simulate --no-record --port 8792` via `.claude/launch.json` in `~/Desktop/jev-prep`): open `/` and `/?audience` in two tabs; the audience tab shows only the slide; an arrow key in either tab moves both; `a` in the presenter tab opens the audience window; `?` shows the `a` line.
- [ ] **Step 7: Commit** `stage: an audience window that shows only the slide`

### Task 4: The review page's pure logic

**Files:**
- Create: `stage/review-core.js`
- Test: `tests/js/review-core.test.mjs`

**Interfaces:**
- Produces:
  - `FRAME = { w: 1920, h: 1080 }`.
  - `thin(points: [x, y][], minGap = 4) -> [x, y][]`: drops points closer than `minGap` to the last kept one; always keeps the first and the last; rounds to whole numbers; clamps into the frame.
  - `boxOf(points) -> {x, y, w, h}`.
  - `overlaps(a: box, b: box) -> boolean` (touching edges count).
  - `toFrame(clientX, clientY, rect: {left, top, width, height}) -> {x, y}`: page point to frame coordinates, rounded, clamped.
  - `cssPath(steps: {tag: string, index: number}[]) -> string`: `"section > div:nth-of-type(2) > h1"`; `index` is the 1-based position among same-tag siblings; `:nth-of-type` only when `index > 1`.
  - `clip(text: string, max = 500) -> string`: collapse whitespace, trim, cut with `…`.
  - `slideCounts(notes, slideIds) -> {open: {[id]: number}, removed: string[]}`: open notes per slide; slide ids of notes whose slide is not in `slideIds`, each once, in first-seen order.
  - `newNote(kind, slide, fields) -> object`: the add payload for Task 2 (drops `undefined` fields).

- [ ] **Step 1: Write the failing tests**, one per function, with these cases: `thin` keeps both ends, drops a point 2 px from the last kept one, turns `[-5, 2000]` into `[0, 1080]`; `boxOf([[10,20],[30,5]])` → `{x:10,y:5,w:20,h:15}`; `overlaps` true for touching, false for apart; `toFrame(480, 270, {left:0, top:0, width:960, height:540})` → `{x:960, y:540}`; `cssPath([{tag:"section",index:1},{tag:"div",index:2},{tag:"h1",index:1}])` → `"section > div:nth-of-type(2) > h1"`; `clip("a\n  b", 500)` → `"a b"`, a 600-char string → 500 chars ending in `…`; `slideCounts` with a done note (not counted), two open on `sec-limit`, one on `gone` → `{open:{"sec-limit":2}, removed:["gone"]}`; `newNote("pin", "cover", {at:{x:1,y:2}, comment:"c", under: undefined})` has no `under` key.
- [ ] **Step 2: Run `node --test tests/js/`, expect FAIL**
- [ ] **Step 3: Implement `stage/review-core.js`**
- [ ] **Step 4: Run `node --test tests/js/` and `tests/integration/test_js.py`, expect PASS**
- [ ] **Step 5: Commit** `review: the page's pure logic, tested with node`

### Task 5: The review page

**Files:**
- Create: `stage/review.html`, `stage/review.css`, `stage/review.js`
- Test: `tests/e2e/stage_test_review.mjs` (written, not run)

**Interfaces:**
- Consumes: Task 2 routes; Task 4 functions; `parseSection` from `stage/ui-tray.js`.
- Layout (1920 by 1080 slide frame scaled to fit the left area; a 360 px notes column on the right; a toolbar on top):
  - Toolbar: `‹` slide id, `n/36`, `›`; tools Pin (`1`), Pen (`2`), Text (`3`), Slide note (`4`); pen colour pink / ink; "Show done" checkbox; a slide list dropdown showing open counts and a "removed slides" group.
  - Slide: loaded from `/api/review/deck` with the deck's CSS and fonts as `loadDeck` does in `stage.js`; after showing a slide, every animation whose `effect.getComputedTiming().endTime` is finite is `finish()`ed. `aside` (speaker notes) is removed.
  - Drawing layer: an `<svg viewBox="0 0 1920 1080">` over the slide; pins as numbered circles, strokes as polylines, text requests as a dashed box around the target.
  - Pin: click → small box at the spot to type the comment → Enter saves. `under`: the innermost element with text at the point (`document.elementsFromPoint`, skipping the svg), as `{tag, text: clip(textContent)}`.
  - Pen: pointer down/move/up draws; on up, `thin` the points, ask for an optional comment, save with `box` and `under` = up to 5 elements inside the slide whose rect `overlaps` the box (innermost elements with own text, in document order).
  - Text: hover outlines the innermost element with own text; click → box prefilled with its text; Enter saves `target` (`tag`, `cssPath`, `text_now`) and `text_wanted`.
  - Slide note: a text box in the notes column.
  - Notes column: this slide's notes in order (done ones only when "Show done"), number, kind, comment / wanted text, Claude's `reply` when present, status, delete. Click → highlight on the slide.
  - Saving: every change POSTs at once. A failed save keeps the note in the column with "not saved — retry" and a banner; nothing is dropped. Notes are re-fetched on window `focus` and on every slide change.
  - Keys: arrows change slide, `1`–`4` tools, Escape cancels the open box or the tool. Keys are ignored while typing in a box.

- [ ] **Step 1: Write `stage/review.html`** (links `/stage/review.css`, loads `/stage/review.js` as a module; no inline script).
- [ ] **Step 2: Implement `stage/review.js` and `stage/review.css`** as in Interfaces, in the deck's palette (`--pink`, `--ink`, `--paper`, `--mute`, Fragment Mono for labels).
- [ ] **Step 3: Write `tests/e2e/stage_test_review.mjs`** against the real server with the simulated client (as `real_kit.mjs` does): add a pin, reload, it is still there. Do not run it.
- [ ] **Step 4: Manual check in the browser pane** on `/review`: on `sec-middle`, (a) pin a comment on the cut label; (b) draw a circle around the table; (c) ask for a title change; (d) add a slide note. `review/notes.json` holds four notes with sensible `under` / `target`. Mark one done by editing the file, focus the page: it shows as done with the reply.
- [ ] **Step 5: Check the anti-goals**: the stage page at `/` looks as before (screenshot the cover and `sec-limit`); no WebSocket opened by `/review` (`read_network_requests`).
- [ ] **Step 6: Check a failed save**: stop the server, add a note: it shows "not saved — retry"; start the server, retry: saved.
- [ ] **Step 7: Run the full Python suite and `node --test tests/js/`, expect PASS**
- [ ] **Step 8: Commit** `review: the review page`

### Task 6: Docs and the last check

**Files:**
- Modify: `README.md` (a "Reviewing the deck" and a "Two screens" section: commands, keys, where notes go)

- [ ] **Step 1: Write the README sections** with the exact commands: `director serve --simulate --no-record`, then `http://localhost:8765/review`; and `a` / `/?audience`.
- [ ] **Step 2: Run the full suite** (`PYTHONPATH=. ../jevacation/.venv/bin/python -m pytest tests/unit tests/integration -q -o addopts=""`), expect all pass.
- [ ] **Step 3: Whole-branch review** by a fresh reviewer (superpowers:requesting-code-review), fix what is real.
- [ ] **Step 4: Commit** `README: reviewing the deck and the audience window`
