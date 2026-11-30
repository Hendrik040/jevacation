/**
 * Helpers for the end-to-end tests of the real thing: the real director as a subprocess, and the
 * real stage page in Chromium.
 *
 * - `startDirector` starts `python -m director serve --simulate --no-record` on a port the operating
 *   system picked, waits for /api/health, and proves that the process it started is the one that
 *   answers. Every director it starts is stopped by `stopAll`, which also runs when Node exits.
 * - `Speaker` feeds sentences the way a recognizer does: an interim text that grows by two words at
 *   a time, then the final. Whole sentences sent as one final each rarely move the deck with the
 *   simulated client (one tick per sentence, and the rules want two ticks in a row).
 * - `openStage` opens the page with a collector for console errors, page errors and failed requests.
 * - `waitFor` and friends wait with a timeout and fail with a text that says what was seen.
 *
 * No request leaves this computer: font requests to other hosts get an empty stylesheet.
 */
import { spawn } from "node:child_process";
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";
import WebSocket from "ws";

export const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");

/** Where screenshots go. The folder is ignored by git. */
export const SHOTS = path.join(REPO, "tests", "e2e", "shots");

/** The written run-through and the audience questions. */
export const REHEARSAL = JSON.parse(readFileSync(path.join(REPO, "deck", "rehearsal.json"), "utf8"));

/** The slide ids of the real deck, in order. */
export const SLIDE_IDS = JSON.parse(readFileSync(path.join(REPO, "deck", "slides.json"), "utf8")).slides.map((s) => s.id);

/** The sentences of the run-through for one slide. */
export function partOf(slide) {
  const part = REHEARSAL.parts.find((p) => p.slide === slide);
  if (!part) throw new Error(`The run-through has no part for the slide "${slide}".`);
  return part.say;
}

export const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** Settings that make the timers short, for tests that must be fast. Lines of settings.toml format. */
export const FAST_TIMERS = {
  timers: { min_on_screen_s: 1.5, cooldown_s: 1.0, manual_hold_s: 4.0 },
};

const PYTHON = path.join(REPO, ".venv", "bin", "python");

/** A port that was free a moment ago, picked by the operating system. */
export function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      server.close(() => resolve(port));
    });
  });
}

/** Write a settings file into a fresh temporary folder. `sections` is {section: {name: value}}. Returns its path. */
export function writeSettings(sections) {
  const dir = mkdtempSync(path.join(os.tmpdir(), "jv-real-"));
  const lines = [];
  for (const [section, values] of Object.entries(sections)) {
    lines.push(`[${section}]`);
    for (const [name, value] of Object.entries(values)) {
      // The loader takes a whole number for a decimal setting, so a number is written as it is.
      lines.push(`${name} = ${typeof value === "string" ? JSON.stringify(value) : String(value)}`);
    }
    lines.push("");
  }
  const file = path.join(dir, "settings.toml");
  writeFileSync(file, lines.join("\n"));
  return file;
}

/** Merge two {section: {name: value}} objects; the second wins. */
export function mergeSettings(a = {}, b = {}) {
  const out = {};
  for (const source of [a, b]) {
    for (const [section, values] of Object.entries(source)) out[section] = { ...(out[section] || {}), ...values };
  }
  return out;
}

const running = new Set();

function killAllNow() {
  for (const director of running) {
    try {
      director.child.kill("SIGKILL");
    } catch {
      // Gone already.
    }
  }
}
// A test file that crashes must not leave a director behind to poison the next run.
process.on("exit", killAllNow);
for (const signal of ["SIGINT", "SIGTERM"]) {
  process.once(signal, () => {
    killAllNow();
    process.exit(130);
  });
}

/**
 * One director process. `output()` is everything it wrote so far, for failure messages.
 */
export class Director {
  constructor(child, port, settingsFile, nonce) {
    this.child = child;
    this.port = port;
    this.settingsFile = settingsFile;
    this.nonce = nonce;
    this.stdout = "";
    this.stderr = "";
    this.exited = null;
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (chunk) => {
      this.stdout += chunk;
    });
    child.stderr.on("data", (chunk) => {
      this.stderr += chunk;
    });
    this.exitPromise = new Promise((resolve) => {
      child.on("exit", (code, signal) => {
        this.exited = { code, signal };
        running.delete(this);
        rmSync(path.dirname(settingsFile), { recursive: true, force: true });
        resolve(this.exited);
      });
    });
  }

  get url() {
    return `http://127.0.0.1:${this.port}`;
  }

  get alive() {
    return this.exited === null;
  }

  output() {
    const cut = (text) => (text.length > 4000 ? `...${text.slice(-4000)}` : text);
    return `--- director stdout ---\n${cut(this.stdout)}\n--- director stderr ---\n${cut(this.stderr)}`;
  }

  /** GET /api/health as an object. Throws when the director does not answer. */
  async health() {
    const response = await fetch(`${this.url}/api/health`, { signal: AbortSignal.timeout(5000) });
    if (!response.ok) throw new Error(`/api/health answered ${response.status}.`);
    return response.json();
  }

  /** Stop the process (SIGINT, then SIGKILL after `ms`) and wait until it is gone. Safe to call twice. */
  async stop(ms = 5000) {
    if (!this.alive) return this.exited;
    this.child.kill("SIGINT");
    const timer = setTimeout(() => {
      if (this.alive) this.child.kill("SIGKILL");
    }, ms);
    await this.exitPromise;
    clearTimeout(timer);
    return this.exited;
  }
}

/**
 * Start a director on a free port (or `port`) with the simulated client, and wait until it answers.
 *
 * `settings` is {section: {name: value}} for a settings file in a temporary folder. The file always
 * holds a harmless nonce as `jev.model` (the simulated client reports its model as "simulated"), and
 * the hello message carries the settings, so `proveMine` can show that the director answering on the
 * port is this process and not one left over from an earlier run.
 */
export async function startDirector({ settings = {}, port = null, timeoutMs = 30000, extraArgs = [] } = {}) {
  const nonce = `jev-latest-e2e-${process.pid}-${Math.random().toString(36).slice(2, 10)}`;
  const settingsFile = writeSettings(mergeSettings(settings, { jev: { model: nonce } }));
  const chosen = port ?? (await freePort());
  const env = { ...process.env, PYTHONUNBUFFERED: "1" };
  // The simulated client is asked for with --simulate; a key in the environment must not be passed on all the same.
  delete env.TYPESAFE_API_KEY;
  const child = spawn(
    PYTHON,
    ["-u", "-m", "director", "serve", "--simulate", "--no-record", "--port", String(chosen), "--settings", settingsFile, ...extraArgs],
    { cwd: REPO, env, stdio: ["ignore", "pipe", "pipe"] },
  );
  const director = new Director(child, chosen, settingsFile, nonce);
  running.add(director);
  try {
    const deadline = Date.now() + timeoutMs;
    let up = false;
    while (!up) {
      if (!director.alive) throw new Error(`The director exited before it answered (${JSON.stringify(director.exited)}).`);
      if (Date.now() > deadline) throw new Error(`The director did not answer /api/health on port ${chosen} within ${timeoutMs} ms.`);
      try {
        up = (await fetch(`${director.url}/api/health`, { signal: AbortSignal.timeout(2000) })).ok;
      } catch {
        // Not listening yet.
      }
      if (!up) await sleep(150);
    }
    await proveMine(director);
    return director;
  } catch (error) {
    await director.stop();
    throw new Error(`${error.message}\n${director.output()}`);
  }
}

/**
 * Prove that the director answering on `director.port` is the process `director.child`: the process
 * is still alive after it answered (a second director that could not bind exits at once), and the
 * hello on its WebSocket carries this process's nonce.
 */
export async function proveMine(director) {
  await sleep(300);
  if (!director.alive) throw new Error(`Another program answers on port ${director.port}; the director started here exited.`);
  const ws = await openSocket(director);
  try {
    const hello = await ws.next((m) => m.type === "hello", 10000, "the hello message");
    const model = hello.settings?.jev?.model;
    if (model !== director.nonce) {
      throw new Error(`The director on port ${director.port} is not the one started here: its model setting is ${JSON.stringify(model)}.`);
    }
  } finally {
    ws.close();
  }
}

/** Stop every director this process started. */
export async function stopAll() {
  await Promise.all([...running].map((director) => director.stop()));
}

/**
 * A WebSocket client of the director that keeps every message it receives.
 * `next(predicate, ms, what)` resolves with the first message from now on (or already kept since
 * `mark()`) that matches.
 */
export async function openSocket(director, { page = "stage", load = "" } = {}) {
  const ws = new WebSocket(`ws://127.0.0.1:${director.port}/ws`, { origin: director.url });
  await new Promise((resolve, reject) => {
    ws.once("open", resolve);
    ws.once("error", reject);
  });
  const messages = [];
  const waiters = new Set();
  ws.on("message", (data) => {
    let message;
    try {
      message = JSON.parse(String(data));
    } catch {
      return;
    }
    // When it arrived, in this process's clock, for tests about how long something stayed away.
    Object.defineProperty(message, "at", { value: Date.now(), enumerable: false });
    messages.push(message);
    for (const waiter of [...waiters]) waiter(message);
  });
  ws.on("error", () => {});
  // `load` is the id a stage page gives itself when it loads and repeats on every reconnect.
  ws.send(JSON.stringify(load ? { type: "hello", page, load } : { type: "hello", page }));
  let from = 0;
  return {
    ws,
    messages,
    send(message) {
      ws.send(JSON.stringify(message));
    },
    /** Forget what came before: `next` only looks at messages from here on. */
    mark() {
      from = messages.length;
    },
    next(predicate, ms = 15000, what = "a message") {
      const earlier = messages.slice(from).find(predicate);
      if (earlier) {
        from = messages.indexOf(earlier) + 1;
        return Promise.resolve(earlier);
      }
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          waiters.delete(waiter);
          const kinds = messages.slice(from).map((m) => m.type).join(", ") || "nothing";
          reject(new Error(`Waited ${ms} ms for ${what}; received since: ${kinds}.`));
        }, ms);
        const waiter = (message) => {
          if (!predicate(message)) return;
          clearTimeout(timer);
          waiters.delete(waiter);
          from = messages.indexOf(message) + 1;
          resolve(message);
        };
        waiters.add(waiter);
      });
    },
    close() {
      try {
        ws.close();
      } catch {
        // Closed already.
      }
    },
  };
}

let nextUtterance = 1000;

/**
 * Speaks to a director through its own WebSocket, the way a recognizer delivers speech: an interim
 * transcript that grows by `wordsPerStep` words every `stepMs`, then the final.
 * The default, two words every 0.8 seconds, is 150 words a minute.
 */
export class Speaker {
  /**
   * `firstUtterance` numbers this speaker's utterances from there, the way one page session does
   * (stage/stt/core.js starts at 1 on every page load). Without it the numbers are unique in this process.
   */
  constructor(socket, { stepMs = 800, wordsPerStep = 2, source = "typed", firstUtterance = null } = {}) {
    this.own = firstUtterance;
    this.socket = socket;
    this.stepMs = stepMs;
    this.wordsPerStep = wordsPerStep;
    this.source = source;
    this.stopped = false;
  }

  /** Speak one sentence. `shouldStop()` is checked between steps. */
  async sentence(text, shouldStop = () => false) {
    // The director ignores interim text for an utterance number it has finalised before, so the
    // numbers are shared by every speaker of this process and never used twice.
    let utterance;
    if (this.own !== null) {
      utterance = this.own;
      this.own += 1;
    } else {
      nextUtterance += 1;
      utterance = nextUtterance;
    }
    const words = text.split(/\s+/).filter(Boolean);
    for (let n = this.wordsPerStep; n < words.length; n += this.wordsPerStep) {
      if (this.stopped || shouldStop()) return false;
      this.socket.send({ type: "transcript", text: words.slice(0, n).join(" "), final: false, utterance, source: this.source });
      await sleep(this.stepMs);
    }
    this.socket.send({ type: "transcript", text, final: true, utterance, source: this.source });
    await sleep(this.stepMs / 2);
    return true;
  }

  /**
   * Speak `sentences` one after the other until `until()` is true (checked after each sentence and
   * between steps). Returns true when `until()` became true.
   */
  async say(sentences, until = () => false) {
    for (const text of sentences) {
      if (await until()) return true;
      let hit = false;
      const check = () => hit;
      const poll = setInterval(async () => {
        try {
          hit = hit || (await until());
        } catch {
          // A check that fails counts as not yet.
        }
      }, 200);
      try {
        await this.sentence(text, check);
      } finally {
        clearInterval(poll);
      }
      if (hit || (await until())) return true;
    }
    return false;
  }

  /** Keep speaking `sentences` in a loop, in the background, until `stop()`. */
  loop(sentences) {
    this.stopped = false;
    const run = (async () => {
      while (!this.stopped) {
        for (const text of sentences) {
          if (this.stopped) break;
          await this.sentence(text);
        }
      }
    })();
    this.running = run;
    return run;
  }

  async stop() {
    this.stopped = true;
    await this.running;
  }
}

// ------------------------------------------------------------------ the browser

let browserPromise = null;

/**
 * Playwright's chromium. The plain import works where Playwright is installed next to the tests;
 * where it is installed globally only `require` (through NODE_PATH) finds it.
 */
export async function loadChromium() {
  try {
    return (await import("playwright")).chromium;
  } catch (error) {
    const require = createRequire(import.meta.url);
    for (const name of ["playwright", "/opt/node22/lib/node_modules/playwright"]) {
      try {
        return require(name).chromium;
      } catch {
        // Try the next place.
      }
    }
    throw error;
  }
}

/** One Chromium per test file. */
export function browser() {
  browserPromise ??= loadChromium().then((chromium) => chromium.launch());
  return browserPromise;
}

export async function closeBrowser() {
  if (browserPromise) {
    const b = await browserPromise;
    browserPromise = null;
    await b.close();
  }
}

/**
 * Open the stage page of `director` in a new context and wait until it is synced.
 * Returns {page, context, problems}. `problems` collects console errors, page errors, failed
 * requests and answers of 400 or more from this computer; `allowOffline()` starts accepting the
 * WebSocket errors expected while the director is down.
 */
export async function openStage(director, { width = 1280, height = 720, synced = true } = {}) {
  const b = await browser();
  const context = await b.newContext({ viewport: { width, height }, deviceScaleFactor: 1 });
  // Nothing leaves this computer in a test: the deck's web fonts get an empty stylesheet and fall back.
  await context.route(
    (url) => !["127.0.0.1", "localhost"].includes(url.hostname),
    (route) => route.fulfill({ status: 200, contentType: "text/css", body: "" }),
  );
  const page = await context.newPage();
  const problems = collectProblems(page);
  await page.goto(`${director.url}/`);
  if (synced) await waitSynced(page);
  return { page, context, problems };
}

/** Collect what must not happen on a page. */
export function collectProblems(page) {
  const list = [];
  let offline = false;
  const expectedWhileOffline = (text) => offline && /WebSocket|ERR_CONNECTION_REFUSED|net::ERR_/i.test(text);
  page.on("console", (message) => {
    if (message.type() !== "error") return;
    const text = `console error: ${message.text()}`;
    if (!expectedWhileOffline(text)) list.push(text);
  });
  page.on("pageerror", (error) => list.push(`page error: ${error.message}`));
  page.on("requestfailed", (request) => {
    const text = `failed request: ${request.url()} (${request.failure()?.errorText})`;
    // A WebSocket or fetch to a director that is down is expected only while it is down.
    if (!expectedWhileOffline(text)) list.push(text);
  });
  page.on("response", (response) => {
    if (response.status() >= 400) list.push(`answer ${response.status()} for ${response.url()}`);
  });
  return {
    list,
    allowOffline(on = true) {
      offline = on;
    },
    /** Throws with every problem seen so far. */
    assertNone(where = "the page") {
      if (list.length > 0) throw new Error(`Problems on ${where}:\n${list.join("\n")}`);
    },
  };
}

/** Wait until the page has the director's hello. */
export function waitSynced(page, ms = 20000) {
  return waitState(page, (s) => s.ready && s.synced, ms, "the page to load the deck and take the director's hello");
}

/** The page's state, as a plain copy. */
export function stageState(page) {
  return page.evaluate(() => JSON.parse(JSON.stringify(window.__stage.state)));
}

/** Wait until `predicate(state)` is true for the page's state. The failure text shows the last state seen. */
export async function waitState(page, predicate, ms = 15000, what = "a condition") {
  const deadline = Date.now() + ms;
  let last = null;
  for (;;) {
    try {
      last = await stageState(page);
      if (predicate(last)) return last;
    } catch (error) {
      last = { error: String(error) };
    }
    if (Date.now() > deadline) {
      const brief = last && !last.error
        ? { slide: last.slide, synced: last.synced, offline: last.offline, mode: last.mode, paused: last.paused, ticks: last.ticks, offer: !!last.offer }
        : last;
      throw new Error(`Waited ${ms} ms for ${what}. Last state: ${JSON.stringify(brief)}`);
    }
    await sleep(100);
  }
}

/** Wait until the page shows `slide`. */
export function waitSlide(page, slide, ms = 15000) {
  return waitState(page, (s) => s.slide === slide, ms, `the slide "${slide}" on screen`);
}

/** Wait until the page has taken more than `after` ticks. Returns the state. */
export function waitTick(page, after, ms = 15000) {
  return waitState(page, (s) => s.ticks > after && s.tick, ms, `a tick after tick count ${after}`);
}

/** Wait until the director's /api/health satisfies `predicate`. */
export async function waitHealth(director, predicate, ms = 15000, what = "a health report") {
  const deadline = Date.now() + ms;
  let last = null;
  for (;;) {
    try {
      last = await director.health();
      if (predicate(last)) return last;
    } catch (error) {
      last = { error: String(error) };
    }
    if (Date.now() > deadline) throw new Error(`Waited ${ms} ms for ${what}. Last /api/health: ${JSON.stringify(last)}`);
    await sleep(150);
  }
}

/** Run `read(root)` inside the page's shadow root. */
export function inUi(page, read, arg) {
  return page.evaluate(
    ([source, value]) => {
      const fn = new Function(`return (${source})`)();
      return fn(document.getElementById("jv-ui").shadowRoot, value);
    },
    [read.toString(), arg],
  );
}

/** True when the element matching `selector` in the shadow root is drawn. */
export function uiVisible(page, selector) {
  return inUi(
    page,
    (root, sel) => {
      const el = root.querySelector(sel);
      if (!el) return false;
      for (let node = el; node && node !== root; node = node.parentNode instanceof ShadowRoot ? null : node.parentNode) {
        if (node.hidden) return false;
      }
      const style = getComputedStyle(el);
      const box = el.getBoundingClientRect();
      return style.display !== "none" && style.visibility !== "hidden" && box.width > 0 && box.height > 0;
    },
    selector,
  );
}

/** Press a key on the page as a person would (keyboard event, not a function call). */
export async function press(page, key) {
  await page.keyboard.press(key);
}

/** Save a screenshot to tests/e2e/shots/<name>.png and return its path. */
export async function shot(page, name) {
  mkdirSync(SHOTS, { recursive: true });
  const file = path.join(SHOTS, `${name}.png`);
  await page.screenshot({ path: file });
  return file;
}

/**
 * Start recording, inside the page, every slide it puts on screen (polled every 25 ms, so even a
 * slide shown for a moment is seen). Returns a function that resolves with the list so far.
 */
export async function trackSlides(page) {
  await page.evaluate(() => {
    const seen = [window.__stage.state.slide];
    window.__seenSlides = seen;
    setInterval(() => {
      const now = window.__stage.state.slide;
      if (now !== seen[seen.length - 1]) seen.push(now);
    }, 25);
  });
  return () => page.evaluate(() => [...window.__seenSlides]);
}

/** The text of the first element matching `selector` in the page's shadow root ("" when there is none). */
export function uiText(page, selector) {
  return inUi(page, (root, sel) => root.querySelector(sel)?.textContent ?? "", selector);
}

/** The answers' `started` list of a tick message as {slide: p}. */
export function startedOf(tick) {
  const out = {};
  for (const row of tick?.answers?.started || []) out[row.slide] = row.p;
  return out;
}
