/**
 * Helpers for the browser tests of the benchmark page (stage/bench.html). This file holds no
 * tests. It offers:
 *
 * - startMockBench(): a Node stand-in for director/bench/server.py with the routes of the
 *   contract, serving the real stage/ files.
 * - startFakeWhisper(): a fake WhisperLiveKit server written with "ws".
 * - installFakeRecognition: an init script that puts a fake SpeechRecognition into the page.
 * - checkResult(): the contract's rules for a posted result, written from the contract text.
 * - openBrowser(), freePort(), waitFor(): the plumbing.
 */
import { readFile } from "node:fs/promises";
import http from "node:http";
import net from "node:net";
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { WebSocketServer } from "ws";

export const REPOSITORY = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const STAGE = path.join(REPOSITORY, "stage");
export const SHOTS = path.join(REPOSITORY, "tests", "e2e", "shots");

const CONTENT_TYPES = {
  ".js": "text/javascript",
  ".html": "text/html",
  ".css": "text/css",
  ".json": "application/json",
};

/** The passage and terms most tests use. */
export const PASSAGE =
  "Jev is TypeSafe's System One decision model.\n\n" +
  "Every tick asks one Noul per slide, and a Score for each talking point.";
export const TERMS = ["Jev", "TypeSafe", "Noul", "Score", "System One", "fan-out"];

/**
 * A config as GET /api/bench/config answers it.
 *
 * @param {object} [overrides]
 */
export function makeConfig(overrides = {}) {
  return {
    version: 1,
    passage: PASSAGE,
    terms: TERMS,
    engines: ["chrome", "whisper"],
    whisper_url: "ws://localhost:8000/asr",
    lang: "en-US",
    label: "",
    ...overrides,
  };
}

/**
 * Find the pre-installed Playwright. It may live in a global folder that `import` does not
 * search, so `require`, which honours NODE_PATH, is tried when the plain import fails.
 */
export async function loadChromium() {
  try {
    return (await import("playwright")).chromium;
  } catch {
    return createRequire(import.meta.url)("playwright").chromium;
  }
}

/** Launch Chromium with a fake microphone that is allowed without a prompt. */
export async function openBrowser() {
  const chromium = await loadChromium();
  return chromium.launch({
    args: [
      "--use-fake-device-for-media-stream",
      "--use-fake-ui-for-media-stream",
      "--autoplay-policy=no-user-gesture-required",
    ],
  });
}

/** Ask the operating system for a port nobody uses right now. */
export async function freePort() {
  const server = net.createServer();
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  await new Promise((resolve) => server.close(resolve));
  return port;
}

/**
 * Wait until a check returns something truthy, and return that value. The default is generous,
 * because other people run tests on this machine at the same time.
 */
export async function waitFor(check, what, timeoutMs = 20000) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const value = await check();
    if (value) return value;
    if (Date.now() > deadline) throw new Error(`Timed out after ${timeoutMs} ms waiting for ${what}.`);
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
}

/**
 * Start a stand-in for the benchmark server.
 *
 * `server.config` is what GET /api/bench/config answers (set it to null for a 500).
 * `server.answer` decides the answer to a POST: "ok" (200 with a saved path), "error" (500 with
 * a plain error), or "refuse" (400 with a plain error). `server.posts` holds every posted body.
 *
 * @param {object} [config]
 */
export async function startMockBench(config = makeConfig()) {
  const mock = {
    config,
    answer: "ok",
    posts: [],
    url: "",
    close: null,
  };
  const httpServer = http.createServer(async (request, response) => {
    const url = new URL(request.url, "http://localhost");
    const pathname = decodeURIComponent(url.pathname);
    const json = (status, body) => {
      response.writeHead(status, { "content-type": "application/json", "cache-control": "no-store" });
      response.end(JSON.stringify(body));
    };
    if (request.method === "GET" && pathname === "/api/bench/config") {
      if (!mock.config) return json(500, { error: "The stand-in was told to fail." });
      return json(200, mock.config);
    }
    if (request.method === "POST" && pathname === "/api/bench/result") {
      const chunks = [];
      for await (const chunk of request) chunks.push(chunk);
      let body = null;
      try {
        body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
      } catch {
        return json(400, { error: "The result is not valid JSON." });
      }
      mock.posts.push({ body, contentType: request.headers["content-type"] || "" });
      if (mock.answer === "error") return json(500, { error: "The disk is full, so the result was not stored." });
      if (mock.answer === "refuse")
        return json(400, { error: "The result field 'label' is longer than 200 characters." });
      return json(200, { saved: `bench-results/20261125T120000Z-run-${mock.posts.length}.json` });
    }
    if (request.method !== "GET") {
      response.writeHead(405).end();
      return;
    }
    const file = pathname === "/" ? path.join(STAGE, "bench.html") : path.normalize(path.join(REPOSITORY, pathname));
    if (!file.startsWith(STAGE + path.sep)) {
      response.writeHead(404).end();
      return;
    }
    try {
      const body = await readFile(file);
      response.writeHead(200, {
        "content-type": CONTENT_TYPES[path.extname(file)] || "application/octet-stream",
        "cache-control": "no-store",
      });
      response.end(body);
    } catch {
      response.writeHead(404).end();
    }
  });
  await new Promise((resolve) => httpServer.listen(0, "127.0.0.1", resolve));
  // The name localhost matters: the microphone and AudioWorklet only work in a secure context.
  mock.url = `http://localhost:${httpServer.address().port}/`;
  mock.close = () =>
    new Promise((resolve) => {
      httpServer.closeAllConnections();
      httpServer.close(() => resolve());
    });
  return mock;
}

/**
 * Start a fake WhisperLiveKit server on a free port. It sends the config message of a server
 * started with --pcm-input, counts the audio frames, and answers the empty end-of-audio frame
 * with ready_to_stop. `fake.update(message)` sends an update to every open session.
 */
export async function startFakeWhisper() {
  const wss = new WebSocketServer({ port: 0, host: "127.0.0.1" });
  await new Promise((resolve) => wss.once("listening", resolve));
  const fake = {
    url: `ws://localhost:${wss.address().port}/asr`,
    sessions: [],
    update(message) {
      for (const session of fake.sessions) if (session.open) session.socket.send(JSON.stringify(message));
    },
    close: () =>
      new Promise((resolve) => {
        for (const client of wss.clients) client.terminate();
        wss.close(() => resolve());
      }),
  };
  wss.on("connection", (socket, request) => {
    const session = {
      socket,
      query: new URL(request.url, "ws://localhost").searchParams,
      path: new URL(request.url, "ws://localhost").pathname,
      frames: 0,
      ended: false,
      open: true,
    };
    fake.sessions.push(session);
    socket.send(JSON.stringify({ type: "config", useAudioWorklet: true }));
    socket.on("message", (data, isBinary) => {
      if (!isBinary) return;
      if (data.length === 0) {
        session.ended = true;
        socket.send(JSON.stringify({ type: "ready_to_stop" }));
        socket.close(1000);
        return;
      }
      session.frames += 1;
    });
    socket.on("close", () => {
      session.open = false;
    });
  });
  return fake;
}

/**
 * An init script for page.addInitScript: a fake SpeechRecognition the test drives.
 *
 * `options.mode` is "ok" (start works), "deny" (Chrome refuses the microphone: not-allowed),
 * or "none" (the browser has no speech recognition). In the page, `window.__sr.say(text, final)`
 * delivers a result to the open session, and `window.__sr.instances` lists every recognizer.
 *
 * @param {{ mode?: string }} options
 */
export function installFakeRecognition(options) {
  const mode = (options && options.mode) || "ok";
  const sr = { instances: [], current: null, starts: 0, phrases: null };
  window.__sr = sr;
  if (mode === "none") {
    // Headless Chromium has a real recognizer, so taking it away is what "none" means here.
    delete window.SpeechRecognition;
    delete window.webkitSpeechRecognition;
    window.SpeechRecognition = undefined;
    window.webkitSpeechRecognition = undefined;
    return;
  }

  class FakePhrase {
    constructor(phrase, boost) {
      this.phrase = phrase;
      this.boost = boost;
    }
  }

  class FakeRecognition {
    constructor() {
      this.continuous = false;
      this.interimResults = false;
      this.lang = "";
      this.maxAlternatives = 1;
      this._phrases = [];
      this.onstart = null;
      this.onresult = null;
      this.onerror = null;
      this.onend = null;
      this.results = [];
      sr.instances.push(this);
    }
    get phrases() {
      return this._phrases;
    }
    set phrases(list) {
      this._phrases = list;
      sr.phrases = list.map((item) => item.phrase);
    }
    start() {
      sr.starts += 1;
      this.results = [];
      if (mode === "deny") {
        setTimeout(() => {
          this.onerror?.({ error: "not-allowed" });
          this.onend?.({});
        }, 20);
        return;
      }
      sr.current = this;
      setTimeout(() => this.onstart?.({}), 20);
    }
    stop() {
      setTimeout(() => {
        if (sr.current === this) sr.current = null;
        this.onend?.({});
      }, 20);
    }
    abort() {
      this.stop();
    }
  }

  // A result list as Chrome shows it: an array-like of results, each with isFinal and [0].transcript.
  sr.say = (text, final) => {
    const recognition = sr.current;
    if (!recognition) return false;
    const results = recognition.results;
    const last = results[results.length - 1];
    let index;
    if (last && !last.isFinal) {
      index = results.length - 1;
    } else {
      index = results.length;
      results.push(null);
    }
    const result = [{ transcript: text, confidence: 0.9 }];
    result.isFinal = Boolean(final);
    results[index] = result;
    recognition.onresult?.({ resultIndex: index, results });
    return true;
  };

  window.SpeechRecognition = FakeRecognition;
  window.webkitSpeechRecognition = FakeRecognition;
  window.SpeechRecognitionPhrase = FakePhrase;
}

// ----------------------------------------------------------------------------- the contract

const TOP_KEYS = ["version", "label", "started", "user_agent", "seconds", "passage", "terms", "engines"];
const ENGINE_KEYS = ["events", "statuses", "capabilities", "error"];
const EVENT_KEYS = ["t", "text", "final", "utterance"];
const STATUS_KEYS = ["t", "state", "detail"];
const STATES = ["idle", "starting", "listening", "error", "stopped"];
const ISO_TIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/;

function sameKeys(where, value, keys, problems) {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    problems.push(`${where} is not an object`);
    return false;
  }
  const have = Object.keys(value).sort().join(",");
  const want = [...keys].sort().join(",");
  if (have !== want) problems.push(`${where} has the keys ${have}, the contract names ${want}`);
  return true;
}

const isNumber = (value) => typeof value === "number" && Number.isFinite(value);

/**
 * Check a posted result against the contract, field by field. Returns the list of problems,
 * empty when the body keeps the contract.
 *
 * @param {object} body the posted body
 * @param {object} config the config the page was given, whose passage and terms must be copied
 * @param {{ stored?: boolean }} [options] stored: the body is a stored file, with saved_at and source
 * @returns {string[]}
 */
export function checkResult(body, config, options = {}) {
  const problems = [];
  const keys = options.stored ? [...TOP_KEYS, "saved_at", "source"] : TOP_KEYS;
  if (!sameKeys("the result", body, keys, problems)) return problems;
  if (body.version !== 1) problems.push("version is not 1");
  if (typeof body.label !== "string") problems.push("label is not text");
  else if (body.label.length > 200) problems.push("label is longer than 200 characters");
  if (typeof body.started !== "string" || !ISO_TIME.test(body.started) || Number.isNaN(Date.parse(body.started))) {
    problems.push(`started is not an ISO 8601 time from toISOString: ${body.started}`);
  }
  if (typeof body.user_agent !== "string" || !body.user_agent) problems.push("user_agent is not the browser's");
  if (!isNumber(body.seconds) || body.seconds < 0) problems.push("seconds is not a number of seconds");
  if (body.passage !== config.passage) problems.push("passage is not the one of the config");
  if (JSON.stringify(body.terms) !== JSON.stringify(config.terms)) problems.push("terms are not those of the config");
  if (options.stored) {
    if (typeof body.saved_at !== "string" || Number.isNaN(Date.parse(body.saved_at)))
      problems.push("saved_at is wrong");
    if (!["page", "wav"].includes(body.source)) problems.push("source is wrong");
  }
  if (!body.engines || typeof body.engines !== "object" || !Object.keys(body.engines).length) {
    problems.push("engines is not an object with at least one engine");
    return problems;
  }
  for (const [name, engine] of Object.entries(body.engines)) {
    if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$/.test(name)) problems.push(`the engine name ${name} is not allowed`);
    const where = `engine ${name}`;
    if (!sameKeys(where, engine, ENGINE_KEYS, problems)) continue;
    if (!Array.isArray(engine.events)) problems.push(`${where}: events is not a list`);
    if (!Array.isArray(engine.statuses)) problems.push(`${where}: statuses is not a list`);
    if (!engine.capabilities || typeof engine.capabilities !== "object" || Array.isArray(engine.capabilities)) {
      problems.push(`${where}: capabilities is not an object`);
    }
    if (typeof engine.error !== "string") problems.push(`${where}: error is not text`);
    let last = -Infinity;
    const frozen = new Set();
    (engine.events || []).forEach((event, i) => {
      if (!sameKeys(`${where} event ${i + 1}`, event, EVENT_KEYS, problems)) return;
      if (!isNumber(event.t) || event.t < 0) problems.push(`${where} event ${i + 1}: t is not seconds since Start`);
      if (event.t < last) problems.push(`${where} event ${i + 1}: t goes back from ${last} to ${event.t}`);
      if (isNumber(body.seconds) && event.t > body.seconds)
        problems.push(`${where} event ${i + 1}: t is after the run`);
      last = event.t;
      if (typeof event.text !== "string") problems.push(`${where} event ${i + 1}: text is not text`);
      if (typeof event.final !== "boolean") problems.push(`${where} event ${i + 1}: final is not true or false`);
      if (!Number.isInteger(event.utterance) || event.utterance < 0) {
        problems.push(`${where} event ${i + 1}: utterance is not a whole number`);
      }
      // TranscriptEvent: a final event freezes its utterance.
      if (frozen.has(event.utterance)) problems.push(`${where} event ${i + 1}: utterance ${event.utterance} was final`);
      if (event.final) frozen.add(event.utterance);
    });
    last = -Infinity;
    (engine.statuses || []).forEach((status, i) => {
      if (!sameKeys(`${where} status ${i + 1}`, status, STATUS_KEYS, problems)) return;
      if (!isNumber(status.t) || status.t < 0) problems.push(`${where} status ${i + 1}: t is not seconds since Start`);
      if (status.t < last) problems.push(`${where} status ${i + 1}: t goes back`);
      last = status.t;
      if (!STATES.includes(status.state)) problems.push(`${where} status ${i + 1}: unknown state ${status.state}`);
      if (typeof status.detail !== "string") problems.push(`${where} status ${i + 1}: detail is not text`);
    });
  }
  return problems;
}

/**
 * Open the benchmark page in a fresh context with the fake recognition installed, and collect
 * the page's uncaught errors.
 *
 * @param {import("playwright").Browser} browser
 * @param {string} url
 * @param {{ recognition?: string }} [options]
 */
export async function openBench(browser, url, options = {}) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, deviceScaleFactor: 1 });
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(String(error)));
  await page.addInitScript(installFakeRecognition, { mode: options.recognition || "ok" });
  await page.goto(url);
  return { context, page, errors };
}

/** Read the page's state snapshot. */
export function benchState(page) {
  return page.evaluate(() => window.__bench.state);
}

/** Wait until the page reaches one of the given phases. */
export function waitForPhase(page, phases, timeoutMs = 30000) {
  const wanted = Array.isArray(phases) ? phases : [phases];
  return waitFor(
    async () => {
      const state = await benchState(page).catch(() => null);
      return state && wanted.includes(state.phase) ? state : null;
    },
    `the page to reach ${wanted.join(" or ")}`,
    timeoutMs,
  );
}
