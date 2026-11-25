/**
 * The speech-to-text benchmark page: every engine listens to the same microphone at the same
 * time, side by side, while the presenter reads a passage aloud once.
 *
 * The page asks its server for the passage, the talk's terms and the engines
 * (GET /api/bench/config), runs each engine through the adapters of stage/stt/ (createAdapter
 * and listEngines only), and when the run ends posts everything the engines reported to
 * POST /api/bench/result. The shape of that body is the contract with director/bench/server.py:
 * one clock for all engines (t is seconds since Start was pressed), events in the order they
 * arrived, statuses likewise, what each adapter's capabilities() said, and one plain sentence
 * per engine that could not run.
 *
 * Address options: ?auto=1 starts without a click and stops by itself after ?seconds=N
 * (default 120); ?engines=chrome,whisper overrides the server's list; ?label=<text> sets the
 * label; ?ondevice=1 asks Chrome for on-device recognition where its language pack is installed.
 *
 * The live word count and the terms heard are a simple case-insensitive match, for watching the
 * run. The real scoring happens in Python (python -m director.bench score <file>).
 *
 * For automation: window.__bench = { state, start(), stop(), result() }.
 */
import { createAdapter, listEngines } from "./stt/index.js";

/** How long an automatic run lasts when the address does not say, in seconds. */
const DEFAULT_SECONDS = 120;

/** The longest label the server takes. */
const LABEL_LIMIT = 200;

/** How long Stop waits for an engine to finish before the result is sent without it finishing. */
const STOP_WAIT_MS = 8000;

/** The Whisper server command the page suggests when no server answers. */
const WLK_COMMAND = "wlk --model base.en --language en --pcm-input --port";

/** Where that command comes from, for someone who has never installed the server. */
const WLK_INSTALL_NOTE =
  "The command comes with WhisperLiveKit: pip install whisperlivekit, in an environment with Python 3.11, 3.12 or " +
  "3.13. The README says what its first start downloads.";

const STATE_WORDS = {
  idle: "Not started",
  starting: "Starting",
  listening: "Listening",
  error: "Could not run",
  stopped: "Stopped",
};

const ON_DEVICE_WORDS = {
  available: "installed",
  downloadable: "not installed (Chrome can download it)",
  downloading: "being downloaded",
  unavailable: "not offered by this browser",
  unknown: "unknown",
};

// ----------------------------------------------------------------------------- address options

const params = new URLSearchParams(location.search);
const AUTO = ["1", "true", "yes"].includes((params.get("auto") || "").toLowerCase());
const SECONDS = positiveNumber(params.get("seconds"), DEFAULT_SECONDS);
const ON_DEVICE = params.get("ondevice") === "1";

/** A number above zero from an address option, or the fallback. */
function positiveNumber(text, fallback) {
  const value = Number(text);
  return text !== null && Number.isFinite(value) && value > 0 ? value : fallback;
}

// ----------------------------------------------------------------------------- state

/** Everything the page knows. `records` holds one entry per engine, in the order shown. */
const page = {
  phase: "loading",
  message: "",
  config: null,
  label: "",
  ignored: [],
  records: [],
  t0: null,
  started: "",
  stoppedAt: null,
  saved: null,
  postError: null,
  downloadUrl: null,
  autoTimer: null,
  finished: null,
};

const $ = (id) => document.getElementById(id);

/** Seconds since Start, rounded to milliseconds. Rounding keeps the order, so t never goes back. */
function now() {
  return Math.round(performance.now() - page.t0) / 1000;
}

// ----------------------------------------------------------------------------- terms

/** Escape text for use inside a regular expression. */
function escapeRegExp(text) {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** The pattern of a term: case-insensitive, whole words, with a space and a dash counting as the same. */
function termSource(term) {
  return escapeRegExp(term.trim()).replace(/[\s-]+/g, "[\\s-]+");
}

/** Make a test that tells whether a text holds a term as a whole word. */
function termMatcher(term) {
  const pattern = new RegExp(`(?<![\\p{L}\\p{N}])${termSource(term)}(?![\\p{L}\\p{N}])`, "iu");
  return (text) => pattern.test(text);
}

/** Count the words of a text. */
function countWords(text) {
  const trimmed = text.trim();
  return trimmed ? trimmed.split(/\s+/).length : 0;
}

// ----------------------------------------------------------------------------- setup

/** Load the settings, build one column per engine and, with ?auto=1, start. */
async function boot() {
  $("start").addEventListener("click", () => start());
  $("stop").addEventListener("click", () => stop());
  $("label").addEventListener("input", () => {
    page.label = $("label").value.slice(0, LABEL_LIMIT);
  });

  let config;
  try {
    const response = await fetch("/api/bench/config", { cache: "no-store" });
    if (!response.ok) throw new Error(`the server answered with status ${response.status}`);
    config = readConfig(await response.json());
  } catch (error) {
    fail(
      `The page could not load the passage and the settings from the server (${reason(error)}). ` +
        "Check that python -m director.bench serve is still running, then reload this page.",
    );
    return;
  }
  page.config = config;
  page.label = (params.has("label") ? params.get("label") : config.label).slice(0, LABEL_LIMIT);
  $("label").value = page.label;
  showPassage(config.passage, config.terms);

  const known = new Map(listEngines().map((engine) => [engine.name, engine]));
  const wanted = params.has("engines")
    ? params
        .get("engines")
        .split(",")
        .map((name) => name.trim())
        .filter(Boolean)
    : config.engines;
  const names = [];
  for (const name of wanted) {
    if (!known.has(name)) page.ignored.push(name);
    else if (!names.includes(name)) names.push(name);
  }
  if (!names.length) {
    fail(
      "None of the engines asked for is one this page knows. " +
        `Use ${[...known.keys()].join(" or ")}, for example ?engines=chrome,whisper.`,
    );
    return;
  }
  for (const name of names) page.records.push(makeRecord(known.get(name), config));
  await Promise.all(page.records.map((record) => readCapabilities(record)));

  page.phase = "ready";
  render();
  if (AUTO) start();
}

/** Take the server's settings, with a safe value for anything missing. */
function readConfig(data) {
  const given = data && typeof data === "object" ? data : {};
  const list = (value) => (Array.isArray(value) ? value.filter((item) => typeof item === "string") : []);
  const text = (value, fallback) => (typeof value === "string" ? value : fallback);
  return {
    passage: text(given.passage, ""),
    terms: list(given.terms),
    engines: list(given.engines),
    whisper_url: text(given.whisper_url, "ws://localhost:8000/asr"),
    lang: text(given.lang, "en-US") || "en-US",
    label: text(given.label, ""),
  };
}

/** Show the passage in large type, with the talk's terms underlined. */
function showPassage(passage, terms) {
  const box = $("passage");
  box.textContent = "";
  const sources = [...terms]
    .filter((term) => term.trim())
    .sort((a, b) => b.length - a.length)
    .map(termSource);
  const paragraphs = passage.split(/\n\s*\n/).filter((part) => part.trim());
  if (!paragraphs.length) {
    box.textContent = "The server sent no passage. Read any text aloud, or restart the server with --passage FILE.";
    return;
  }
  const pattern = sources.length
    ? new RegExp(`(?<![\\p{L}\\p{N}])(?:${sources.join("|")})(?![\\p{L}\\p{N}])`, "giu")
    : null;
  for (const paragraph of paragraphs) {
    const p = document.createElement("p");
    const text = paragraph.replace(/\s+/g, " ").trim();
    let at = 0;
    if (pattern) {
      for (const match of text.matchAll(pattern)) {
        p.append(text.slice(at, match.index));
        const mark = document.createElement("span");
        mark.className = "term";
        mark.textContent = match[0];
        p.append(mark);
        at = match.index + match[0].length;
      }
    }
    p.append(text.slice(at));
    box.append(p);
  }
}

/** Create one engine's adapter, its column and the record of what it reports. */
function makeRecord(engine, config) {
  const node = $("engine-template").content.firstElementChild.cloneNode(true);
  node.dataset.engine = engine.name;
  $("engines").append(node);
  const record = {
    name: engine.name,
    label: engine.label,
    needs: engine.needs,
    adapter: null,
    events: [],
    statuses: [],
    capabilities: {},
    error: "",
    state: "idle",
    detail: "",
    everListened: false,
    utterances: new Map(),
    lastT: null,
    terms: config.terms.filter((term) => term.trim()).map((term) => ({ term, test: termMatcher(term), heard: false })),
    node,
  };
  node.querySelector(".engine-label").textContent = engine.label;
  const needs = node.querySelector(".engine-needs");
  needs.textContent = needsText(engine);
  if (engine.name === "whisper") {
    needs.append(commandCode(whisperCommand()));
  }
  const list = node.querySelector(".terms");
  for (const item of record.terms) {
    const li = document.createElement("li");
    li.textContent = item.term;
    item.node = li;
    list.append(li);
  }
  try {
    record.adapter = createAdapter(engine.name, {
      lang: config.lang,
      // Both engines get the same phrases, so that a Chrome run and a Whisper run can be compared.
      phrases: config.terms,
      url: config.whisper_url,
      onDevice: engine.name === "chrome" && ON_DEVICE,
    });
    record.adapter.onevent = (event) => onEvent(record, event);
    record.adapter.onstatus = (status) => onStatus(record, status);
  } catch (error) {
    record.error = plainSentence(reason(error));
    record.state = "error";
    record.detail = record.error;
  }
  return record;
}

/** What an engine needs, in one or two plain sentences. */
function needsText(engine) {
  if (engine.name === "chrome") {
    return (
      "Starts only after a click on Start. It sends the audio to Google's speech service, so it needs an internet " +
      "connection, unless Chrome's on-device language pack is installed and used."
    );
  }
  if (engine.name === "whisper") {
    return "Needs a WhisperLiveKit server on this computer, started in a terminal with ";
  }
  return `Needs ${engine.needs}.`;
}

/** The command that starts a Whisper server on the port of the configured address. */
function whisperCommand() {
  let port = "8000";
  try {
    port = new URL(page.config.whisper_url).port || "8000";
  } catch {
    // An address the adapter cannot use is reported by the adapter itself.
  }
  return `${WLK_COMMAND} ${port}`;
}

/** Ask an adapter what this browser supports, without starting anything. */
async function readCapabilities(record) {
  if (!record.adapter) return;
  try {
    const answer = await withTimeout(record.adapter.capabilities(), 3000);
    if (answer && typeof answer === "object") record.capabilities = JSON.parse(JSON.stringify(answer));
  } catch {
    // Not knowing what the browser supports must not stop the run. The result then holds {}.
  }
}

/** Resolve with a promise's value, or reject after `ms` milliseconds. */
function withTimeout(promise, ms) {
  let timer;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error("no answer in time")), ms);
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

// ----------------------------------------------------------------------------- the run

/**
 * Start every engine at once. The adapters are started before anything is awaited, so
 * that Chrome sees the click that allows it to open the microphone.
 */
function start() {
  if (page.phase !== "ready") return;
  page.phase = "running";
  page.label = $("label").value.slice(0, LABEL_LIMIT);
  page.t0 = performance.now();
  page.started = new Date().toISOString();
  for (const record of page.records) {
    if (!record.adapter) continue;
    let started;
    try {
      started = record.adapter.start();
    } catch (error) {
      started = Promise.reject(error);
    }
    Promise.resolve(started).catch((error) => {
      // A start that stop() interrupted is not a failure of the engine.
      if (page.phase !== "running" || record.error) return;
      record.error = plainSentence(reason(error));
      render();
    });
  }
  if (AUTO) page.autoTimer = setTimeout(() => stop(), SECONDS * 1000);
  page.clockTimer = setInterval(renderClock, 250);
  render();
}

/**
 * Stop every engine, wait until each has said its last words, and send the result.
 *
 * @returns {Promise<void>} resolves when the result was stored, or when the download is offered.
 */
function stop() {
  if (page.finished) return page.finished;
  if (page.phase !== "running") return Promise.resolve();
  page.finished = finish();
  return page.finished;
}

async function finish() {
  page.phase = "stopping";
  clearTimeout(page.autoTimer);
  render();
  await Promise.all(
    page.records.map(async (record) => {
      if (!record.adapter) return;
      try {
        await withTimeout(Promise.resolve(record.adapter.stop()), STOP_WAIT_MS);
      } catch {
        // An engine that does not stop in time is left behind: the words it sent are kept.
      }
    }),
  );
  // Only Whisper's answer can change during a run (its server may refuse the phrase hints). Chrome's
  // is asked once, before the run. Asking about the on-device language pack crashed the tab in the
  // cut-down headless browser the tests use (Chromium 158 headless shell), while the full browser
  // answered. Should a browser crash there after all, it happens before the reading and costs none.
  await Promise.all(
    page.records.filter((record) => record.name === "whisper").map((record) => readCapabilities(record)),
  );
  page.stoppedAt = now();
  clearInterval(page.clockTimer);
  page.phase = "posting";
  render();
  await post(buildResult());
  render();
}

/** Send the result to the server. When that fails, offer the same data as a download. */
async function post(body) {
  try {
    const response = await fetch("/api/bench/result", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    });
    let answer = null;
    try {
      answer = await response.json();
    } catch {
      answer = null;
    }
    if (response.ok && answer && typeof answer.saved === "string") {
      page.saved = answer.saved;
      page.phase = "done";
      return;
    }
    const why =
      answer && typeof answer.error === "string" && answer.error.trim()
        ? answer.error.trim()
        : response.status === 413
          ? "The result was too large for the server."
          : `The server answered with status ${response.status}.`;
    offerDownload(body, why);
  } catch (error) {
    offerDownload(body, `The server could not be reached (${reason(error)}).`);
  }
}

/** Keep the result as a file the presenter can save, with the two fields a stored file adds. */
function offerDownload(body, why) {
  // saved_at and source make the file the same shape as one the server stores, so that
  // python -m director.bench score can read it as it is.
  const stored = { ...body, saved_at: new Date().toISOString(), source: "page" };
  const blob = new Blob([JSON.stringify(stored, null, 1)], { type: "application/json" });
  page.downloadUrl = URL.createObjectURL(blob);
  page.postError = plainSentence(why);
  page.phase = "unsaved";
}

/**
 * The result body of the contract, from what the engines reported so far.
 *
 * @returns {object}
 */
function buildResult() {
  const engines = {};
  for (const record of page.records) {
    engines[record.name] = {
      events: record.events.map((event) => ({ ...event })),
      statuses: record.statuses.map((status) => ({ ...status })),
      capabilities: JSON.parse(JSON.stringify(record.capabilities || {})),
      error: record.error,
    };
  }
  return {
    version: 1,
    label: page.label.slice(0, LABEL_LIMIT),
    started: page.started,
    user_agent: navigator.userAgent,
    seconds: page.stoppedAt ?? (page.t0 === null ? 0 : now()),
    passage: page.config ? page.config.passage : "",
    terms: page.config ? [...page.config.terms] : [],
    engines,
  };
}

// ----------------------------------------------------------------------------- adapter reports

/** Is the run still recording what the engines say? Until the result is built, yes. */
function recording() {
  return page.t0 !== null && (page.phase === "running" || page.phase === "stopping");
}

/** Take one time for an engine, never earlier than its previous one. */
function stamp(record) {
  const t = Math.max(now(), record.lastStamp ?? 0);
  record.lastStamp = t;
  return t;
}

function onEvent(record, event) {
  if (!recording() || !event || typeof event !== "object") return;
  const text = typeof event.text === "string" ? event.text : "";
  const final = event.final === true;
  const utterance = Number.isInteger(event.utterance) && event.utterance >= 0 ? event.utterance : 0;
  const t = stamp(record);
  record.events.push({ t, text, final, utterance });
  record.lastT = t;
  const before = record.utterances.get(utterance);
  if (before && before.final) {
    // A final froze this utterance. The director ignores what follows, and so does the live view.
  } else if (!final && !text) {
    record.utterances.delete(utterance);
  } else {
    record.utterances.set(utterance, { text, final });
  }
  scheduleRender();
}

function onStatus(record, status) {
  if (!status || typeof status !== "object") return;
  const state = STATE_WORDS[status.state] ? status.state : "error";
  const detail = typeof status.detail === "string" ? status.detail : "";
  record.state = state;
  record.detail = detail;
  if (state === "listening") record.everListened = true;
  if (recording()) {
    record.statuses.push({ t: stamp(record), state, detail });
    if (state === "error" && !record.error) record.error = plainSentence(detail || "The engine stopped with an error.");
  }
  scheduleRender();
}

// ----------------------------------------------------------------------------- drawing

let renderQueued = false;

function scheduleRender() {
  if (renderQueued) return;
  renderQueued = true;
  requestAnimationFrame(() => {
    renderQueued = false;
    render();
  });
}

/** Bring the whole page up to date with `page`. */
function render() {
  document.body.dataset.phase = page.phase;
  $("phase-note").textContent = phaseNote();
  const idle = page.phase === "ready";
  $("start").disabled = !idle;
  $("stop").disabled = page.phase !== "running";
  $("label").disabled = !idle;
  for (const record of page.records) renderEngine(record);
  renderClock();
  renderOutcome();
}

function phaseNote() {
  const ignored = page.ignored.length
    ? ` The address asks for ${page.ignored.map((name) => `"${name}"`).join(" and ")}, ` +
      `which this page does not know, so ${page.ignored.length > 1 ? "they are" : "it is"} left out.`
    : "";
  switch (page.phase) {
    case "loading":
      return "Loading the passage and the settings from the server.";
    case "ready":
      return (AUTO ? "Starting by itself." : "Press Start, then read the passage aloud.") + ignored;
    case "running":
      return (
        (AUTO
          ? `Running by itself for ${formatClock(SECONDS)}, then it stops and sends the result.`
          : "Listening. Read the passage, then press Stop.") + ignored
      );
    case "stopping":
      return "Stopping. Each engine gets a few seconds to send its last words.";
    case "posting":
      return "Sending the result to the server.";
    case "done":
      return "The run is over and its result is stored.";
    case "unsaved":
      return "The run is over, but the server did not store the result.";
    default:
      return page.message;
  }
}

function formatClock(seconds) {
  const whole = Math.max(0, Math.floor(seconds));
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
}

function renderClock() {
  const elapsed = page.t0 === null ? 0 : (page.stoppedAt ?? now());
  $("clock").textContent = AUTO ? `${formatClock(elapsed)} of ${formatClock(SECONDS)}` : formatClock(elapsed);
  for (const record of page.records) {
    const last = record.node.querySelector(".stat-last");
    const ago = record.node.querySelector(".stat-ago");
    last.textContent = record.lastT === null ? "none yet" : `at ${record.lastT.toFixed(1)} s`;
    ago.textContent =
      record.lastT === null || page.stoppedAt !== null ? "" : `${Math.max(0, elapsed - record.lastT).toFixed(0)} s ago`;
  }
}

/** Is this the common first run: Whisper chosen, but no server answering? */
function whisperMissing(record) {
  return (
    record.name === "whisper" &&
    !record.everListened &&
    Boolean(record.error) &&
    /cannot be reached|refused the connection/i.test(record.error)
  );
}

function renderEngine(record) {
  const node = record.node;
  const missing = whisperMissing(record);
  node.dataset.state = record.state;
  node.classList.toggle("missing", missing);
  const pill = node.querySelector(".engine-state");
  pill.dataset.state = missing ? "missing" : record.state;
  pill.textContent = missing ? "Not running" : STATE_WORDS[record.state];

  const problem = node.querySelector(".engine-problem");
  const detail = node.querySelector(".engine-detail");
  if (missing) {
    problem.hidden = false;
    detail.textContent = "";
    if (problem.dataset.kind !== "missing") {
      problem.dataset.kind = "missing";
      problem.textContent = "";
      const sentence = document.createElement("p");
      sentence.textContent =
        `No Whisper server answered at ${shownAddress(page.config.whisper_url)}, so this run goes on without ` +
        "Whisper. To include it, start the server in a terminal with this command and run again:";
      const install = document.createElement("p");
      install.className = "install-note";
      install.textContent = WLK_INSTALL_NOTE;
      problem.append(sentence, commandCode(whisperCommand(), "command"), install);
    }
  } else if (record.error) {
    problem.hidden = false;
    detail.textContent = "";
    if (problem.dataset.kind !== record.error) {
      problem.dataset.kind = record.error;
      problem.textContent = "";
      const sentence = document.createElement("p");
      sentence.textContent = record.error;
      problem.append(sentence);
    }
  } else {
    problem.hidden = true;
    detail.textContent = record.detail;
  }

  node.querySelector(".engine-caps").textContent = capabilitiesText(record);

  const box = node.querySelector(".transcript");
  const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  box.textContent = "";
  const ordered = [...record.utterances.entries()].sort((a, b) => a[0] - b[0]);
  let words = 0;
  let all = "";
  for (const [, part] of ordered) {
    const span = document.createElement("span");
    span.className = part.final ? "final" : "interim";
    span.textContent = `${part.text} `;
    box.append(span);
    words += countWords(part.text);
    all += ` ${part.text}`;
  }
  if (!ordered.length) {
    const empty = document.createElement("span");
    empty.className = "empty";
    empty.textContent = missing || record.error ? "This engine heard nothing in this run." : "Nothing heard yet.";
    box.append(empty);
  }
  if (nearBottom) box.scrollTop = box.scrollHeight;

  let heard = 0;
  for (const item of record.terms) {
    item.heard = item.test(all);
    if (item.heard) heard += 1;
    item.node.classList.toggle("heard", item.heard);
  }
  node.querySelector(".stat-words").textContent = String(words);
  node.querySelector(".stat-terms").textContent = `${heard} of ${record.terms.length}`;
}

/** What the browser supports for this engine, in plain words. */
function capabilitiesText(record) {
  const caps = record.capabilities || {};
  if (!Object.keys(caps).length) return "";
  const parts = [];
  if (record.name === "chrome") {
    parts.push(
      caps.supported
        ? "This browser has built-in speech recognition."
        : "This browser has no built-in speech recognition.",
    );
    if (caps.onDevice) {
      let line = `On-device language pack for ${page.config.lang}: ${ON_DEVICE_WORDS[caps.onDevice] || caps.onDevice}.`;
      if (caps.onDevice === "available" && !ON_DEVICE) line += " Add ?ondevice=1 to the address to use it.";
      parts.push(line);
    }
    parts.push(caps.phrases ? "It takes the talk's terms as hints." : "It takes no hints for the talk's terms.");
  } else if (record.name === "whisper") {
    parts.push(
      caps.supported
        ? "This browser can send microphone audio to the server."
        : "This browser cannot send microphone audio to the server.",
    );
    if (caps.onDevice === "available") parts.push("The server address is on this computer, so the audio stays here.");
    else if (caps.onDevice === "unavailable")
      parts.push("The server address is another computer, so the audio leaves this one.");
    parts.push(
      caps.phrases
        ? "The talk's terms go to the server as context."
        : "The server's model takes no context, so it listens without the terms.",
    );
  } else {
    parts.push(caps.supported ? "Supported by this browser." : "Not supported by this browser.");
  }
  return parts.join(" ");
}

function renderOutcome() {
  const box = $("outcome");
  if (!["posting", "done", "unsaved", "failed"].includes(page.phase)) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  box.dataset.phase = page.phase;
  box.textContent = "";
  const p = (text) => {
    const node = document.createElement("p");
    node.textContent = text;
    box.append(node);
    return node;
  };
  if (page.phase === "posting") {
    p("Sending the result to the server.");
  } else if (page.phase === "done") {
    const line = p("Stored in ");
    const path = document.createElement("code");
    path.className = "saved-path";
    path.textContent = page.saved;
    line.append(path, ". Score it, and compare it with other runs, with:");
    box.append(commandCode(`python -m director.bench score ${page.saved}`, "command"));
  } else if (page.phase === "unsaved") {
    p(`The server did not store the result. ${page.postError}`);
    const line = p("Nothing is lost: ");
    const link = document.createElement("a");
    link.className = "download";
    link.href = page.downloadUrl;
    link.download = `bench-${page.started.replace(/[^0-9TZ]/g, "")}.json`;
    link.textContent = "download the result as a JSON file";
    line.append(link, ", then score it with:");
    box.append(commandCode(`python -m director.bench score ${link.download}`, "command"));
  } else {
    p(page.message);
  }
}

// ----------------------------------------------------------------------------- small helpers

/** Show a problem that stops the page from running at all. */
function fail(message) {
  page.phase = "failed";
  page.message = message;
  render();
}

/** The message of an error, or a plain fallback. */
function reason(error) {
  const text = error && typeof error.message === "string" ? error.message.trim() : "";
  return text || "no reason was given";
}

/** Make sure a message reads as a sentence: a capital letter at the start and a full stop at the end. */
function plainSentence(text) {
  const trimmed = String(text).trim();
  if (!trimmed) return "";
  const first = trimmed[0].toUpperCase() + trimmed.slice(1);
  return /[.!?]$/.test(first) ? first : `${first}.`;
}

/**
 * A command as a code element. Each word is kept whole, so a narrow column breaks the line
 * between words and never inside an option such as --language.
 */
function commandCode(text, className = "") {
  const code = document.createElement("code");
  if (className) code.className = className;
  text.split(" ").forEach((word, index) => {
    if (index) code.append(" ");
    const span = document.createElement("span");
    span.className = "word";
    span.textContent = word;
    code.append(span);
  });
  return code;
}

/** A server address without its query, which may hold an access token. */
function shownAddress(url) {
  const at = url.indexOf("?");
  return at === -1 ? url : url.slice(0, at);
}

window.__bench = {
  /** A snapshot of the page: the phase, and per engine its status, error, words and terms heard. */
  get state() {
    const engines = {};
    for (const record of page.records) {
      engines[record.name] = {
        state: record.state,
        detail: record.detail,
        error: record.error,
        missing: whisperMissing(record),
        events: record.events.length,
        words: [...record.utterances.values()].reduce((sum, part) => sum + countWords(part.text), 0),
        terms: record.terms.filter((item) => item.heard).map((item) => item.term),
      };
    }
    return {
      phase: page.phase,
      message: page.message,
      auto: AUTO,
      seconds: SECONDS,
      label: page.label,
      engines,
      saved: page.saved,
      postError: page.postError,
    };
  },
  start,
  stop,
  result: buildResult,
};

boot();
