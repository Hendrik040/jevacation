# jevacation

**Judgment as a Primitive** is a talk about building with Jev, TypeSafe AI's System One decision model. This repository holds the slides and the program that shows them: a deck that listens to the presenter the whole time and lets Jev pick the slide.

![The stage page while a run-through is spoken to it. A yellow badge says the answers are simulated.](docs/stage-simulated.png)

*The stage page during a run-through with the simulated client, which the yellow badge says. The top band shows what was heard, the probability for each slide that could come next, and the rule that decided. The bottom band shows the talking points of the slide and the slides that are ready. `o` hides the overlay and `t` the tray, which leaves only the slide.*

## The idea

While the presenter speaks, the director sends Jev what was just said, together with one typed question for everything that could happen next. It asks again whenever the words have changed, at most every 0.4 seconds. Is the presenter still on this slide's topic? Has the presenter started on that slide? How completely is this talking point covered? This is TypeSafe's [speculative fan-out](https://docs.typesafe.ai/patterns/fan-out.md) pattern: ask about slides the deck may never show, because one more question in the same request costs almost nothing.

- **Jev answers and never acts.** It returns probabilities. A short list of rules in plain code decides whether the slide changes, and staying is the default.
- **The presenter always wins.** A key press changes the slide at once, with the director or the network down too, and holds the rules back for ten seconds.
- **No model writes anything on screen.** In Q&A mode the deck can offer a slide made of prepared blocks. Jev only picks which blocks, and every word on them was written by a person before the talk.
- **Every tick is recorded**, so a rehearsal can be replayed against other settings instead of tuning them by feel.

The loop starts from TypeSafe's [Intelliprompter cookbook](https://docs.typesafe.ai/cookbooks/intelliprompter.md), which ticks off talking points from a live transcript, and extends it to drive the slides.

## Status on 25 November 2026

| | |
| --- | --- |
| Built | The director (speech window, questions, rules, loop, server, recorder), the stage page, the replay, the rehearsal, a command that speaks the run-through to the open page, two speech-to-text adapters (Chrome's built-in recognition and a local Whisper server), and a benchmark that compares the two |
| Tested | About 4,800 Python tests and 293 browser tests. All of them run against stand-ins for Jev and for the speech engines. Eighteen of the browser tests drive the real director, most of them together with the real stage page |
| Not done yet | No request has been sent to the real Jev so far. Every number below about how well the deck follows a talk comes from the simulated client, which matches words and says nothing about Jev's judgment. The latency measurement has not been run. The benchmark has not heard a real voice yet: neither Chrome's recognition nor a Whisper server has been run with it |

## Try it without an API key

You need Python 3.11 or later and Chrome.

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'

.venv/bin/python -m director check                 # is the deck valid, and how big is one tick?
.venv/bin/python -m director rehearse --simulate   # play the written run-through, report how the deck followed
.venv/bin/python -m director serve --simulate      # then open http://localhost:8765 in Chrome
.venv/bin/python -m director speak --to why        # in a second terminal: says the first three parts to that page
```

The last command needs no microphone. It says the written run-through to the running director at speaking pace, the way a speech recognizer would deliver it, and prints it like a teleprompter while the deck on the page follows. Without `--to` it speaks the whole talk, which takes about 22 minutes.

On the page, `m` turns the microphone on (Chrome asks for permission once) and `?` lists every key. Without a key the answers come from `SimulatedJev`, which matches words. The page, the terminal, the recording and the rehearsal report all say so, and its numbers are never shown as Jev's. It follows best when you say the words that are on the slides.

## With the real Jev

1. Copy `.env.example` to `.env` and put your TypeSafe API key after the equals sign, so that the line reads `TYPESAFE_API_KEY=` and then the key. `.env` is git-ignored. Never commit a key and never paste one into a chat or an issue. When the director finds no key, `serve`, `measure` and `rehearse` say why: whether the file is there, and which line is not of that form, by its number and without showing any part of the file.
2. Start `python -m director serve` without `--simulate`. The terminal then reports Jev as live, with the model name, and the yellow badge is gone.
3. `python -m director measure` times real requests. It prints what it will send and asks before it sends anything.

The key stays in the director. The page in the browser never sees it.

**What goes to TypeSafe on a tick:** the words of the last 12 seconds (at most 60), the title and topic of the slide on screen, and the questions, which carry the topics and talking points from `deck/talk.json`. While a talking point of the slide is still open, the most recent words said on that slide (at most 220) go too, because only those questions read them. The director sends no audio anywhere. Chrome's built-in recognition does need an internet connection unless its on-device language pack is installed.

**What it costs:** `check` prints an estimate from TypeSafe's published price of $0.042 per million input tokens. On this deck one tick in talk mode is 52 questions and about 5,300 input tokens, and in Q&A mode 81 questions and about 6,400. While someone speaks, the director asks at most every 0.4 seconds (`tick.floor_s` in `settings.toml`), so 45 minutes of speech without a single pause are 6,750 requests: about $1.49 in talk mode and about $1.81 in Q&A mode (`check` prints the amounts to the cent for the deck as it is). Silence sends nothing, so a real session costs less. A larger `tick.floor_s` is cheaper and follows more slowly: at 1.0 the same 45 minutes are about $0.60. The token counts are estimates until `measure` has been run, which prints the same table from the token counts and latencies the API reported.

## How one tick works

```mermaid
flowchart LR
  subgraph Browser["Stage page (Chrome)"]
    stt["Speech-to-text: Chrome or local Whisper"]
    keys["Keys: arrows override, space pauses"]
    stage["Stage: one slide"]
    overlay["Overlay and tray"]
  end
  subgraph Director["Director (local Python server)"]
    win["Window: just_said, on_this_slide"]
    ask["Questions: one per slide, point and block"]
    rules["Rules: thresholds, ticks in a row, timers"]
    comp["Composer: prepared blocks only"]
    rec["Recorder"]
  end
  jev["Jev (TypeSafe API): one request per tick"]
  files["deck/: slides, talking points, blocks"]
  replay["replay and rehearse"]
  stt -- "transcripts over a WebSocket" --> win --> ask --> jev --> rules
  files --> ask
  rules -- "show" --> stage
  rules -- "tick" --> overlay
  rules --> comp --> overlay
  keys --> stage
  keys --> rules
  rules --> rec --> replay
```

1. The stage page turns speech into text and sends every interim and final transcript to the director.
2. The director keeps two windows: `just_said` (the last 12 seconds) and `on_this_slide` (what has been said since the slide came up). Both start again when the slide changes, when the presenter resumes after a pause, and when the mode changes, so an aside said during a pause does not count afterwards. A speech engine keeps revising what it heard and moves words from one utterance to the next. The window follows that, so that words from before such a moment stay out. `director/window.py` lists the three edge cases in which a word can still slip through.
3. When there is new speech, and at least 0.4 seconds after the last request, it sends one request with a small state and all questions.
4. A request that takes longer than 2 seconds is dropped: a late answer is about speech that is no longer current.
5. The rules read the numbers and change the slide at most once per tick.
6. The page shows the slide, the overlay and the tray. The tick is written to the recording.

### The questions

| Question | Type | Asked |
| --- | --- | --- |
| `still_on_topic` | Noul | Always: is the presenter still talking about the topic of the slide on screen? |
| `started__<slide>` | Noul | Always, once for every other slide. Talk mode: has the presenter started explaining this topic? Q&A mode: does the latest question ask about this topic? |
| `handing_off` | Noul | Talk mode: is the presenter moving on to a different topic? |
| `asks_next` | Noul | Talk mode: is the presenter asking for the next slide ("next slide please")? |
| `only_previewing` | Noul | Talk mode: is the presenter only announcing topics that come later? |
| `covered__<point>` | Score | Talk mode, for every talking point of the slide that is not covered yet |
| `about__<block>` | Noul | Q&A mode, once for every prepared block: is the latest question about this? |
| `layout`, `headline` | Choice | Q&A mode: which layout and which headline suit an answer? |
| `layout_fits`, `headline_fits` | Noul | Q&A mode: does any of the options fit at all? A Choice always picks something, so it is read only when this companion says yes |

The wording lives in one file, `director/questions.py`, and follows TypeSafe's guidance: one judgment per question, the state field named in backticks, a small state, and no policy in a question. No question names a threshold or asks whether the slide should change.

### The rules

The rules are tried in this order and the first match decides. The numbers are the defaults from `settings.toml`.

| # | Rule | Mode | What it does |
| --- | --- | --- | --- |
| 1 | `paused` | both | The presenter paused the director: stay |
| 2 | `manual_hold` | both | A slide key was pressed less than 10 s ago: stay |
| 3 | `cooldown` | both | The slide changed less than 4 s ago: stay |
| 4 | `handoff` | talk | A spoken hand-off and the next slide's `started` are both at 0.7 or more: advance on this tick |
| 5 | `min_on_screen` | both | The slide has been up for less than 6 s: stay |
| 6 | `asked_next` | talk | A spoken request for the next slide (`asks_next` at 0.7 or more), and the presenter is not only previewing: advance, even before anything of the next slide is said |
| 7 | `still_on_topic` | both | `still_on_topic` is at 0.7 or more: stay |
| 8 | `next_started` | talk | The next slide's `started` was at 0.7 or more on 2 ticks in a row, and the presenter is not only previewing: advance |
| 9 | `finished` | talk | Every must-say point is covered, the next slide's `started` is at 0.5 or more, and the presenter is not only previewing: advance |
| 10 | `other_started` | both | Another slide's `started` was at 0.85 or more on 3 ticks in a row and 0.2 ahead of every other slide: jump. In talk mode only forward, and at most 3 slides. In Q&A, on the settled tick 1 s after the question ends, one tick is enough |
| 11 | `compose` | Q&A | No slide is above 0.85 and at least 2 prepared blocks matched on 3 ticks in a row, or on the settled tick after the question ends: put a composed slide in the tray. It is shown only when the presenter presses Enter |
| 12 | `stay` | both | Nothing is clear enough: stay |

A request that failed or timed out is not a tick. The deck stays and every count of "ticks in a row" starts again. A missing answer is never evidence.

A talking point counts as covered when its Score reaches a coverage of 0.375, which is an expected level of 1.5 on the scale from 0 to 4 and the reading TypeSafe's Intelliprompter cookbook uses. One guard is added: a point is not marked covered while Jev gives the lowest level, "Not mentioned at all", half the probability or more, because an expected level can pass the bar on a smaller chance of a high level. A covered point stays covered and is not asked about again.

A composed slide takes the blocks that matched best, at most four. A layout that only takes figures is used when the best matches are all figures, and no layout ever leaves out a block that matched better than the ones it shows.

Three things only the presenter does:

- **Going back.** In talk mode no rule moves the deck to an earlier slide. A recap repeats the words of earlier slides, and that must not turn the deck back.
- **Skipping far ahead.** In talk mode a rule jumps at most `other_reach` slides ahead. An opening that says what the talk will cover names many later slides.
- **Saying no.** A composed slide the presenter dismissed stays out of the tray for a minute, and so does one that takes half or more of its blocks from it. A slide that waited in the tray for 45 seconds without being accepted counts as dismissed too: the same blocks would still match, and it would be back at once with a fresh countdown.

## Commands

| Command | What it does |
| --- | --- |
| `python -m director serve` | Runs the director and serves the stage page on http://localhost:8765. `--simulate` never calls Jev. A recording goes to `recordings/<time>.jsonl` unless `--no-record` is given |
| `python -m director check` | Validates the deck and the settings, and prints the size and estimated cost of one tick |
| `python -m director replay <recording>` | Runs the recorded answers through the rules again. With `--settings other.toml` it shows the first decision those settings would change |
| `python -m director rehearse` | Plays the written run-through in `deck/rehearsal.json` to the director and reports, slide by slide, how the deck followed. `--qa` also asks the audience questions in the script. Without `--simulate` it sends real requests and asks first |
| `python -m director speak` | Says the same run-through to a director that is already running, in real time, so the deck can be watched following it on the page. `--from` and `--to` pick a range of slides, `--qa` also asks the audience questions. Turn the page's microphone off while it speaks |
| `python -m director measure` | Times real requests to Jev: latency against the number of questions, how repeatable the answers are, and the cost of the real tick. Needs a key and asks before it sends anything |
| `python -m director.bench` | Compares the two speech engines on your own voice. See [Which speech engine](#which-speech-engine) |

Every `python -m director` command takes `--deck` and `--settings`. The benchmark has commands of its own (`passage`, `serve`, `whisper`, `chrome`, `score`) and reads no settings file. `--help` after any command lists its options.

## The stage page

| Key | What it does |
| --- | --- |
| → or PageDown | Next slide |
| ← or PageUp | Previous slide |
| Home / End | First slide / last slide |
| Space | Pause or resume the director |
| q | Q&A mode on or off |
| o | Show or hide the overlay |
| t | Show or hide the tray |
| Enter or c | Show the composed slide that is waiting |
| Escape | Close a box, or dismiss the composed slide that is waiting |
| x | Dismiss the composed slide that is waiting |
| m | Microphone on or off |
| / | Type a line instead of saying it. PageDown and PageUp still change the slide while the box is open, so a clicker keeps working |
| f | Full screen on or off. Holding Escape also leaves it |
| a | Open the audience window (slides only) for the second screen |
| ? | Show or hide the list of keys |

The slide keys act on the page directly, so they keep working when the director or the network is down. While the director is away the page says so, and dims the last answers, because they are about a moment that has passed. Reloading the page in the middle of a talk is safe: the director sends the slide, the mode and the last tick again and goes on listening. That holds while a composed slide is up too: the page draws it again over the deck slide it was shown on, and the slide keys move from there. A slide change that arrives while the page is still loading the deck is kept and applied as soon as the slides are drawn. A page that loses its connection in the middle of a sentence goes on with that sentence when it is back, so nothing is heard twice. Speaker notes are cut out before anything is served, because the room sees this page.

The band at the bottom, with the talking points and the tray, covers the footer line of every slide, which is where the deck names its sources. `t` takes the band away and shows the line. Nothing that the room must see is left to that line: the two numbers on the slide `why` say "per TypeSafe" beside them, and on a composed slide a flag such as "vendor claim" stands with the block it is about, under the big number or under the label of the row. `check` makes sure the rows of a composed slide end above the band.

The badges at the top left say what the presenter has to know: the mode, a pause, the countdown after a slide key, the microphone, and "Manual mode: use the arrow keys" when Jev has stopped answering. The short ones are never cut. When many are up, the microphone badge is the one that is shortened (its whole message is at the bottom of the screen), and the session totals at the right shrink to the cost alone rather than be covered.

If the director has to be started again in the middle of a talk, the page keeps the slide that is on screen and reports it, and the new director follows. The page does the same when a slide key was pressed while the director was away. The mode and the pause state are the new director's to say. It starts in talk mode and running, so press `q` again if the talk was in Q&A.

In full screen that a page asked for, Chrome keeps Escape for itself: a press leaves full screen and the page never hears it. So when `f` turns full screen on, the page asks Chrome to let it have that key, which Chrome allows on localhost. A short Escape then closes a box or dismisses the composed slide, and holding Escape leaves full screen. Where the browser refuses, `x` still dismisses the composed slide.

The windows on the slides `hook` and `fanout-live` show the last answers about the slide on screen. Until the first answers arrive, and right after a slide change, they say that they are waiting, and the band at the top does the same. They never show numbers that nobody measured. With `--simulate` their title reads "simulated, not jev". The window on `fanout-live` lists the slide on screen, the next one and the leading other one. Its line "+ N more slides under X" counts every other slide that was asked about, and X is above the highest probability among them.

Speech-to-text has two engines behind one adapter (`stage/stt/`):

- `http://localhost:8765/` uses Chrome's built-in recognition. The deck's vocabulary is handed to it as phrases to expect, and `deck/talk.json` lists fixes for words it mishears, such as "Jeff" for Jev.
- `http://localhost:8765/?stt=whisper` uses a local [WhisperLiveKit](https://github.com/QuentinFuxa/WhisperLiveKit) server at `ws://localhost:8000/asr`, started with `wlk --model base.en --language en --pcm-input --port 8000`. That server is a separate install, described under "Which speech engine" below. `?whisper=ws://host:port/asr` points the page at another address.

### Two screens

On two screens, the projector shows the audience window and the laptop keeps the stage page. Press `a` on the stage page (or open `http://localhost:8765/?audience`), drag the new window to the projector and press `f` there. The audience window draws only the slide: no bands, badges, boxes or messages, and it never turns the microphone on. The director sends every slide change to every open page, so both windows show the same slide, and a composed slide reaches the projector when it is accepted on the laptop. In the audience window only the slide keys and `f` work, so a clicker moves the talk whichever window has the focus. Pause, Q&A, the composed slide, typing and the microphone stay on the laptop, with every warning.

### Reviewing the deck

`http://localhost:8765/review` shows the slides one at a time, as they are on disk now (rebuild the slides, reload the page), with four tools:

| Tool | Key | What it leaves |
| --- | --- | --- |
| Pin | 1 | A comment on a spot. It records the text under the spot. |
| Pen | 2 | A drawing, with a comment if you like. It records the texts it covers. |
| Text | 3 | "This text becomes that": click a piece of text and type what it should say. |
| Slide note | 4 | A comment on the slide as a whole. |

Every note is saved at once to `review/notes.json` (`serve --notes FILE` puts it elsewhere), with the slide, the spot in the 1920 by 1080 frame and the text under it, so a change request lands on the right thing even after the layout moved. The slides are never written: Claude reads the file, changes `tools/build_slides.py` or the deck's other sources, marks the note `done` with a one-line `reply`, and the page shows that the next time it gets the focus. A note that could not be saved stays on the page with a Retry. The review page never opens the director's WebSocket, so it cannot move the talk.

#### Versions of the deck

The list at the far left of the review page picks a version. Version 1 is always the whole deck. "+ New version" makes the next number as a copy of the version you are on, and the Cut button (or X) cuts the slide you are looking at from that version. A later version shows only the slides it keeps: a cut slide leaves its slide list, its arrows and its count, and the page moves on to the closest kept slide. Version 1 still has every slide, so to bring a slide back, make a new version from version 1. The versions are kept in `deck/versions.json`, as the slides each one cuts, so a slide fixed or added later is fixed or added in every version that has not cut it.

```bash
python -m director serve --version 2      # the talk, the stage page and the audience window run on version 2
```

The review page always shows every slide. The rehearsal script and its timing checks are written for version 1.

### Which speech engine

The two engines make different mistakes, and the names in this talk (Jev, TypeSafe, Noul) are exactly the words a recognizer has never heard. `python -m director.bench` measures both on the presenter's own voice instead of guessing:

```bash
.venv/bin/python -m director.bench passage         # prints the text to read: about 300 words that use every term of the talk
.venv/bin/python -m director.bench serve           # then open http://localhost:8766 in Chrome, press Start, read, press Stop
.venv/bin/python -m director.bench score bench-results/*.json
```

The page runs both engines on the same microphone at the same time and stores what each one reported, with times. `score` prints the word error rate, which of the talk's terms each engine got, how often it revised a word, and how much later one engine showed each word than the other. `whisper --wav FILE` and `chrome --wav FILE` repeat a run from a recording.

The Whisper column needs a WhisperLiveKit server that you install and start yourself. No command here starts a server or downloads a model. Without a server the page says so and measures Chrome alone.

```bash
python3.11 -m venv ~/whisper-env                    # WhisperLiveKit 0.2.28 installs on Python 3.11, 3.12 and 3.13 only
~/whisper-env/bin/pip install whisperlivekit==0.2.28
~/whisper-env/bin/wlk --model base.en --language en --pcm-input --port 8000
```

The director itself runs on newer Pythons too, which is why the server gets an environment of its own. On an Apple Silicon Mac the install is 70 packages and about 250 MB of downloads, torch being the largest. The server's first start then downloads two model files of about 140 MB each (`base.en.pt` from openaipublic.azureedge.net, and the same model in a second format from huggingface.co) and a short recording to warm up with (`jfk.wav`, about 0.4 MB, from github.com). These numbers come from the package index and from the server's source; the install has not been run yet.

This is built and tested against stand-ins only. It has not been run with a real voice, a real Chrome recognizer or a real Whisper server yet, and `chrome --wav`, which plays a recording into Chrome's fake microphone, could not be tried against a real Chrome at all.

## Rehearse, record, replay

`deck/rehearsal.json` is a written run-through of the whole talk, with twelve questions from an audience. `rehearse` speaks it to the director at 150 words a minute on a virtual clock, so 23 minutes of talk take about two seconds with the simulated client.

```
SIMULATED answers (word matching), not Jev. This checks the plumbing and the rules, not Jev's judgment.

Rehearsal: 42 parts, 22 min 28 s of talk at 150 words a minute. Model: simulated.

    #   start  slide               lag  cause              ticks    wrong
    1    0:00  cover            +0.0 s  start                 44    0.0 s
    2    0:20  hook             +8.2 s  rule:next_started    107    0.0 s
    3    1:04  why              +7.4 s  rule:finished         87    0.0 s
    ...
Followed by rule: 39 of 39 transitions.
No slide was missed.
No change by rule went to a slide that was neither being spoken nor next.
Lag of the slides a rule reached: median +5.0 s, worst +14.2 s.
```

These numbers show that the plumbing and the rules work on a script. They are not a measurement of Jev. The same command without `--simulate` asks Jev, and its recording can then be replayed with other thresholds:

```bash
.venv/bin/python -m director rehearse --record recordings/rehearsal.jsonl
.venv/bin/python -m director replay recordings/rehearsal.jsonl --settings tighter.toml
```

`tighter.toml` stands for a settings file of your own: a copy of `settings.toml` with the values you want to try. It may hold only the lines that differ, under their section headings, because every line that is left out keeps its default.

A replay answers one question honestly: what is the first decision these settings would change? It stops there and says so, because every later answer in the recording is about a slide that would no longer be on screen.

Recordings hold what was said, so the `recordings/` folder is git-ignored.

## Settings

`settings.toml` lists every threshold and timer with its default and a comment. Deleting a line changes nothing, and a name the loader does not know is an error, so a typo cannot silently fall back to a default. The yes and no thresholds of 0.7 and 0.3 are TypeSafe's suggested starting points. No rule acts on a no: the lower threshold only decides how an answer is labelled in the overlay and in the measurement report. The model is the alias `jev-latest`, which TypeSafe moves to newer models, so put the model name a rehearsal reports into the settings before the talk. The first line of a rehearsal report names the model that answered, and the line below it says what to put into `settings.toml`. A recording keeps the model on every tick, and `/api/health` lists the models that answered so far under `answered_by`.

## Tests

```bash
.venv/bin/python -m pytest tests/unit tests/integration -q   # about a minute and a half
cd tests/e2e && npm install && npx playwright install chromium && npm test   # browser tests, about two minutes
```

The Python tests cover the window, the questions, the rules (as tables, and as properties checked against a second, independent reading of the rules), the loop on a virtual clock, the server over real sockets, the recorder, the replay, the rehearsal, the benchmark, the review page's notes and the command line. `tests/integration/test_js.py` also runs the page logic in `tests/js/` with Node, when Node is installed. The browser tests come in three kinds. Most drive the real stage page in Chromium against a mock director, and the two speech adapters against a fake recognizer and a stand-in for the WhisperLiveKit server. Nineteen (`real_test_*.mjs`) start the real director with the simulated client and drive it the way a presenter's page would: speech at speaking pace, keys while speech is flowing, a reload in the middle of a talk, a connection lost in the middle of a sentence, a director that stops and comes back, and the review page saving its notes. Twelve test the benchmark page, one of them against the real benchmark server. They run on [Playwright](https://playwright.dev) with Chromium: `npm install` brings Playwright, and `npx playwright install chromium` downloads the browser it drives, once.

No test calls TypeSafe. The stand-ins for the API read request bodies the way the server would, including the compression the SDK applies to larger bodies.

## The deck

| Path | What it is |
| --- | --- |
| `deck/project/` | The slide deck as a Claude Slides artifact: `deck.json`, `deck.css`, `slides/*.html` (40 slides with speaker notes) |
| `deck/talk.json` | What the director listens for: the topic and the talking points of every slide, the vocabulary, and fixes for misheard words |
| `deck/blocks.json` | The prepared blocks, headlines and layouts that composed slides are made of |
| `deck/rehearsal.json` | The written run-through and the audience questions |
| `deck/bench_passage.txt` | The text to read aloud for the speech engine benchmark |
| `deck/assets/` | Textures used by the deck |
| `tools/build_slides.py` | Generates every slide file from one script. Edit this, not the HTML |

```bash
python3 tools/build_slides.py deck > order.json   # writes deck/project/slides/*.html and deck/slides.json, updates the order in deck.json
python3 tools/preview.py                          # writes preview.html
mkdir -p shots && NODE_PATH=tests/e2e/node_modules node tools/shot.js   # writes shots/<slide>.png
NODE_PATH=tests/e2e/node_modules node tools/stage_shot.cjs docs/stage-simulated.png   # retakes the picture at the top of this page
```

The two picture scripts use the Playwright that the browser tests install, which is what `NODE_PATH` points them to. The generator is the source of truth: it rewrites every slide file, sets the slide order in `deck.json`, and removes slide files it no longer produces. The published deck loads its three images as artifact assets (`/_blob/...` ids in `build_slides.py`), and `preview.py` maps them back to `deck/assets/`.

## Where things are

| Path | What it is |
| --- | --- |
| `director/` | The local server: `window.py`, `questions.py`, `rules.py`, `loop.py`, `server.py`, `jev.py`, `composer.py`, `recorder.py`, `replay.py`, `rehearse.py`, `speak.py`, `measure.py`, and `review.py` for the review page's notes |
| `director/bench/` | The speech-to-text benchmark: its server, a Whisper client, the Chrome launcher and the scoring |
| `stage/` | The page the room sees: the slide, the overlay, the tray, and the speech-to-text adapters in `stage/stt/`. `bench.html` is the benchmark page, `review.html` the review page, `ui-audience.js` the audience window |
| `tests/` | `unit/` and `integration/` in Python, `e2e/` in the browser, `js/` for the page logic that Node tests without a browser |
| `settings.toml` | Every threshold and timer |
| `review/notes.json` | The notes left on the review page (made on first use) |
| `brand-kit/` | Visual tokens and components inspired by TypeSafe's public site |
| `tools/` | The slide generator and the screenshot scripts |

## Sources

What the slides and this page say about Jev comes from the pages below, read on 24 and 25 November 2026. The numbers are TypeSafe's own: this project has measured nothing until `measure` has been run with a key.

| Source | What is taken from it |
| --- | --- |
| [Models](https://docs.typesafe.ai/models.md) | The price of $0.042 per million input tokens, with output tokens free, and the limits: 64k tokens for a request, 32k for one question with the state, 255 options for a Choice, 10 levels for a Score |
| [How to build with System One](https://docs.typesafe.ai/concepts/how-to-build-with-system-one.md) | "About 100 ms" for most calls, and that answers are there to drive `if` statements and thresholds in code |
| [Confidence](https://docs.typesafe.ai/confidence.md) | 0.7 and 0.3 as starting thresholds, and that an action with worse consequences gets a stricter one |
| The six pattern pages: [speculative fan-out](https://docs.typesafe.ai/patterns/fan-out.md), [screen with a Noul first](https://docs.typesafe.ai/patterns/noul-screen.md), [companion Noul](https://docs.typesafe.ai/patterns/companion-noul.md), [routing by confidence](https://docs.typesafe.ai/patterns/confidence-routing.md), [routing by probability](https://docs.typesafe.ai/patterns/probability-routing.md), [composite scoring](https://docs.typesafe.ai/patterns/composite-scoring.md) | The slide `patterns` and the shape of the loop: every question in one request, `still_on_topic` read before anything else, a yes/no beside each Choice, the guard on a coverage Score, a higher bar for a riskier move, and a Score of its own for each talking point |
| [Model jaggedness](https://docs.typesafe.ai/model-jaggedness.md) | What Jev is weak at, on the slide `not-for` and in the blocks about its limits |
| [Intelliprompter cookbook](https://docs.typesafe.ai/cookbooks/intelliprompter.md) | The loop this one starts from: ask when the transcript has changed and no request is out, one Score with five levels per talking point, covered from 2.5 on its scale of 1 to 5 |
| [State](https://docs.typesafe.ai/go/state) | What the slide `flow` says a state can be: a string, a JSON object or an array, which can include images. An array can be a sequence of messages. Audio and video are not supported |
| [LangChain's TypeSafe provider page](https://docs.langchain.com/oss/python/integrations/providers/typesafe) | That the integration named on the slide `flow` exists, and that it takes chat messages as the state |
| [OpenRouter's listing of Jev 1.14](https://openrouter.ai/models/typesafe/jev-1.14) | The same price from a second place, and median latencies of 0.08 and 0.13 s on the day it was read |
| [eesel's review](https://www.eesel.ai/blog/jev-ultrafast) | The range of 70 to 500 ms end to end. The review gives it as TypeSafe's figure, not as a measurement of its own |
| [CodeRabbit's post about "The Merge" episode with TypeSafe](https://coderabbit.ai/blog/the-merge-typesafe-jev-smart-if-statements) | "A smart if statement" as TypeSafe's way of putting it, and once more that the latency figures are the vendor's |

`tests/unit/test_deck_facts.py` holds the sentences the deck says about its own rules against the rules and the settings, so a changed threshold cannot leave a false sentence on a slide. It cannot check the pages above: what they said on those two days is recorded here and in that file.

## Notes

- Fonts are free stand-ins (Inter Tight, Inter, Fragment Mono, VT323). No TypeSafe logo, artwork or font files are included.
- Numbers on slides about speed and cost are TypeSafe's own claims and are labelled as such. Numbers inside the example windows are illustrative.
- Bracketed items in the speaker notes mark details only the presenter can fill in.
- Never commit a `TYPESAFE_API_KEY`. The key belongs in `.env`, which is git-ignored and read only by the director.
