/**
 * A mock director for the stage page tests, and the helpers to open the page in a browser.
 *
 * The mock is an http server with the director's routes (GET /, /stage/..., /deck/..., /api/deck)
 * and a scripted WebSocket at /ws: it records everything the page sends, and sends what the test
 * tells it to. /api/deck is built from the repository's real deck files, in the shape that
 * director.deck.deck_page documents.
 *
 * The speech-to-text module is a colleague's work in progress, so the mock serves its own small
 * stand-in at /stage/stt/index.js (or nothing at all, to test a missing module).
 */
import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { WebSocketServer } from "ws";
import { REPO, fixtures } from "./stage_fixtures.mjs";

export { REPO, fixtures };

/** Where screenshots go. The folder is ignored by git. */
export const SHOTS = path.join(REPO, "tests", "e2e", "shots");

const TYPES = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".svg": "image/svg+xml",
};

/**
 * A stand-in for stage/stt/index.js with the agreed interface. It remembers how it was created in
 * `window.__fakeStt`, and a test speaks through `window.__fakeStt.emit({text, final, utterance})`
 * and changes the state through `window.__fakeStt.status({state, detail})`.
 *
 * How start() behaves is set before the key press: `failStart` true makes it report the error
 * `failDetail` (when set) and then reject with `failMessage` (default "The microphone is blocked.");
 * `hang` true makes it wait until the test calls `window.__fakeStt.finishStart()`.
 */
const FAKE_STT = `
export function createAdapter(name, options) {
  const record = window.__fakeStt || (window.__fakeStt = { starts: 0, stops: 0, created: [], failStart: false });
  const adapter = {
    onevent: null,
    onstatus: null,
    async start() {
      record.starts += 1;
      adapter.onstatus?.({ state: "starting", detail: "" });
      if (record.hang) await new Promise((resolve) => { record.finishStart = resolve; });
      if (record.failStart) {
        if (record.failDetail) adapter.onstatus?.({ state: "error", detail: record.failDetail });
        throw new Error(record.failMessage || "The microphone is blocked.");
      }
      adapter.onstatus?.({ state: "listening", detail: "" });
    },
    async stop() {
      record.stops += 1;
      adapter.onstatus?.({ state: "stopped", detail: "" });
    },
  };
  record.created.push({ name, options });
  record.emit = (event) => adapter.onevent?.(event);
  record.status = (status) => adapter.onstatus?.(status);
  return adapter;
}
`;

/** The payload of GET /api/deck, built from deck/slides.json, deck/project/deck.json and the slide files. */
export function deckPayload() {
  const outline = JSON.parse(fs.readFileSync(path.join(REPO, "deck/slides.json"), "utf8"));
  const index = JSON.parse(fs.readFileSync(path.join(REPO, "deck/project/deck.json"), "utf8"));
  const fonts = [...new Set(Object.values(index.faces || {}).map((face) => face.href))];
  const slides = outline.slides.map((slide) => {
    let html = fs.readFileSync(path.join(REPO, "deck/project/slides", `${slide.id}.html`), "utf8");
    for (const [blob, file] of Object.entries(outline.assets)) html = html.split(blob).join(`/deck/${file}`);
    return { id: slide.id, title: slide.title, section: slide.section, html };
  });
  return { title: index.title, css: "/deck/project/deck.css", fonts, slides };
}

function sendFile(response, root, relative) {
  const file = path.resolve(root, relative);
  // A request must never climb out of the folder it is served from.
  if (!file.startsWith(root + path.sep) || !fs.existsSync(file) || !fs.statSync(file).isFile()) {
    response.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" });
    response.end("Not found.");
    return;
  }
  response.writeHead(200, { "Content-Type": TYPES[path.extname(file)] || "application/octet-stream", "Cache-Control": "no-cache" });
  response.end(fs.readFileSync(file));
}

/**
 * Start a mock director on a free port of this computer.
 *
 * Options: `stt` is "fake" (the stand-in adapter, the default), "missing" (404) or "real" (the
 * colleague's adapters from stage/stt/, for tests that replace the browser's recognition instead);
 * `greet` is the list of messages sent in answer to the page's hello (default: hello, a show of
 * the cover, an empty composed slot and an ok status), a function that returns that list at the
 * moment of the hello (it can use `keySlide`, the slide of the last key the mock received, to say
 * where a real director would be by then), or null to answer nothing;
 * `ackKeys` (default true) answers every key message at once with a show of cause "key", sent to
 * every page that is connected, as the real director does (director/loop.py, on_key);
 * `holdDeck` (default false) keeps every request for the deck waiting until `releaseDeck()`, for
 * tests of what arrives while the deck loads (open such a page with `openStage`'s `ready: false`).
 *
 * The result has `url`, `received` (every message from the page, parsed, in order), `hellos`
 * (how many times a page said hello), `greet` (replaceable), `send(message)`,
 * `waitFor(test, ms)` (the first received message, from `after` on, for which `test` is true),
 * `sendRaw(text)`, `drop()` (close every socket), `refuse(on)` (refuse new sockets; the time of
 * every refused attempt is kept in `attempts`), `pages()`, `holdAcks()` (keep the answers to
 * keys back, to send other messages before them), `releaseAcks()` (send the answers kept back),
 * `releaseDeck()` (answer the requests for the deck that `holdDeck` kept waiting) and `close()`.
 */
export async function startMock(options = {}) {
  const f = fixtures();
  const stageDir = path.join(REPO, "stage");
  const deckDir = path.join(REPO, "deck");
  const payload = deckPayload();
  const mock = {
    url: "",
    received: [],
    hellos: 0,
    greet: options.greet === undefined ? [f.hello, f.show_cover, f.composed_none, f.status_ok] : options.greet,
    refusing: false,
    attempts: [],
    sent: 0,
    ackKeys: options.ackKeys !== false,
    holding: false,
    held: [],
    deckHeld: options.holdDeck === true,
    deckWaiting: [],
    keySlide: "",
  };
  const sockets = new Set();
  const waiters = new Set();

  const server = http.createServer((request, response) => {
    const url = new URL(request.url, "http://localhost");
    const route = decodeURIComponent(url.pathname);
    if (route === "/") return sendFile(response, stageDir, "index.html");
    if (route === "/api/deck") {
      const answer = () => {
        response.writeHead(200, { "Content-Type": TYPES[".json"], "Cache-Control": "no-cache" });
        response.end(JSON.stringify(payload));
      };
      if (mock.deckHeld) return void mock.deckWaiting.push(answer);
      return answer();
    }
    if (route === "/stage/stt/index.js" && options.stt !== "real") {
      if ((options.stt || "fake") === "missing") {
        response.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" });
        return response.end("Not found.");
      }
      response.writeHead(200, { "Content-Type": TYPES[".js"], "Cache-Control": "no-cache" });
      return response.end(FAKE_STT);
    }
    if (route.startsWith("/stage/")) return sendFile(response, stageDir, route.slice("/stage/".length));
    if (route.startsWith("/deck/")) return sendFile(response, deckDir, route.slice("/deck/".length));
    response.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" });
    return response.end("Not found.");
  });

  const wss = new WebSocketServer({ noServer: true });
  server.on("upgrade", (request, socket, head) => {
    if (mock.refusing || new URL(request.url, "http://localhost").pathname !== "/ws") {
      mock.attempts.push(Date.now());
      socket.destroy();
      return;
    }
    wss.handleUpgrade(request, socket, head, (ws) => {
      sockets.add(ws);
      ws.on("close", () => sockets.delete(ws));
      ws.on("message", (data) => {
        let message;
        try {
          message = JSON.parse(data.toString("utf8"));
        } catch (error) {
          message = { type: "__not_json__", raw: data.toString("utf8") };
        }
        mock.received.push(message);
        if (message.type === "hello") {
          mock.hellos += 1;
          // Counted from the page's hello on, like the page counts what it received on this connection.
          mock.sent = 0;
          for (const reply of (typeof mock.greet === "function" ? mock.greet() : mock.greet) || []) {
            ws.send(JSON.stringify(reply));
            mock.sent += 1;
          }
        }
        // The slide of the last key, for a greeting that says where the director is by now.
        if (message.type === "key" && typeof message.slide === "string") mock.keySlide = message.slide;
        if (message.type === "key" && mock.ackKeys) {
          const ack = { type: "show", slide: message.slide, cause: "key", rule: "", reason: "", t: 0 };
          if (mock.holding) mock.held.push(ack);
          else mock.send(ack);
        }
        for (const waiter of [...waiters]) waiter();
      });
    });
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  mock.url = `http://127.0.0.1:${server.address().port}`;

  mock.send = (message) => {
    for (const ws of sockets) {
      ws.send(JSON.stringify(message));
      mock.sent += 1;
    }
  };
  mock.sendRaw = (text) => {
    for (const ws of sockets) ws.send(text);
  };
  mock.pages = () => sockets.size;
  mock.holdAcks = () => {
    mock.holding = true;
  };
  mock.releaseAcks = () => {
    mock.holding = false;
    for (const ack of mock.held.splice(0)) mock.send(ack);
  };
  mock.releaseDeck = () => {
    mock.deckHeld = false;
    for (const answer of mock.deckWaiting.splice(0)) answer();
  };
  mock.drop = () => {
    for (const ws of sockets) ws.terminate();
  };
  mock.refuse = (on) => {
    mock.refusing = on;
  };
  mock.waitFor = (test, ms = 4000, after = 0) =>
    new Promise((resolve, reject) => {
      const look = () => {
        const found = mock.received.slice(after).find(test);
        if (found === undefined) return false;
        clearTimeout(timer);
        waiters.delete(look);
        resolve(found);
        return true;
      };
      const timer = setTimeout(() => {
        waiters.delete(look);
        reject(new Error(`The page did not send the expected message within ${ms} ms. It sent: ${JSON.stringify(mock.received.slice(after))}`));
      }, ms);
      if (!look()) waiters.add(look);
    });
  mock.close = async () => {
    for (const ws of sockets) ws.terminate();
    wss.close();
    server.closeAllConnections?.();
    await new Promise((resolve) => server.close(resolve));
  };
  return mock;
}

/**
 * Playwright's chromium. The plain import works where Playwright is installed next to the tests;
 * on this machine it is installed globally, where only `require` (through NODE_PATH) finds it.
 */
export async function loadChromium() {
  try {
    return (await import("playwright")).chromium;
  } catch (error) {
    const require = createRequire(import.meta.url);
    for (const name of ["playwright", "/opt/node22/lib/node_modules/playwright"]) {
      try {
        return require(name).chromium;
      } catch (inner) {
        // Try the next place.
      }
    }
    throw error;
  }
}

/**
 * Open the stage page of `mock` in a new browser page and wait until the deck is loaded
 * (unless `ready` is false) and the director's hello was taken (unless `synced` is false).
 * `query` is added to the address (for example "?stt=whisper"). Requests to other hosts (the web
 * fonts) are answered at once with an empty stylesheet, so no test waits for the network. `init` is a function run in the
 * page before any of its own scripts (for example to replace the browser's speech recognition).
 * Returns the Playwright page, with `page.errors` holding every uncaught error of the page and
 * `page.problems` every console error, failed request and error answer from the mock.
 */
export async function openStage(
  browser,
  mock,
  { query = "", width = 1920, height = 1080, synced = true, init = null, ready = true } = {},
) {
  const context = await browser.newContext({ viewport: { width, height }, deviceScaleFactor: 1 });
  // Answered with nothing rather than refused: a refused request is logged as an error, and no
  // scenario here may log one.
  await context.route(
    (url) => url.hostname !== "127.0.0.1",
    (route) => route.fulfill({ status: 200, contentType: "text/css", body: "" }),
  );
  if (init) await context.addInitScript(init);
  const page = await context.newPage();
  page.errors = [];
  page.problems = [];
  page.on("pageerror", (error) => page.errors.push(String(error)));
  page.on("console", (message) => {
    if (message.type() === "error") page.problems.push(`console error: ${message.text()}`);
  });
  page.on("requestfailed", (request) => {
    page.problems.push(`request failed: ${request.url()}`);
  });
  page.on("response", (response) => {
    if (response.status() >= 400) page.problems.push(`answer ${response.status()}: ${response.url()}`);
  });
  await page.goto(`${mock.url}/${query}`);
  // With `ready: false` the page is returned while its deck may still be loading (see `holdDeck`).
  if (ready) await page.waitForFunction(() => window.__stage?.state.ready === true, null, { timeout: 10000 });
  if (synced) await page.waitForFunction(() => window.__stage?.state.synced === true, null, { timeout: 5000 });
  return page;
}

/** Read something from the page's state: `stateOf(page, "slide")`. */
export function stateOf(page, key) {
  return page.evaluate((name) => window.__stage.state[name], key);
}

/** Run `read` inside the interface's shadow root and return its result. `read` gets the root and `arg`. */
export function inUi(page, read, arg) {
  return page.evaluate(
    ([source, value]) => {
      const root = document.getElementById("jv-ui").shadowRoot;
      return new Function("root", "arg", `return (${source})(root, arg);`)(root, value);
    },
    [read.toString(), arg],
  );
}

/** Wait until `test` (run in the page, with the shadow root and `arg`) returns something true. */
export function waitUi(page, test, arg, ms = 4000) {
  return page.waitForFunction(
    ([source, value]) => {
      const root = document.getElementById("jv-ui").shadowRoot;
      return new Function("root", "arg", `return (${source})(root, arg);`)(root, value);
    },
    [test.toString(), arg],
    { timeout: ms },
  );
}

/** Save a screenshot of the window into tests/e2e/shots/ and return its path. */
export async function shot(page, name) {
  fs.mkdirSync(SHOTS, { recursive: true });
  const file = path.join(SHOTS, `${name}.png`);
  await page.screenshot({ path: file });
  return file;
}

/**
 * Run `body(page, mock)` against a fresh mock director and a fresh page, and tidy up afterwards.
 * `options` are those of `startMock` and `openStage` together. Fails when the page threw an error,
 * logged a console error, or had a request fail, unless `options.expected` (a regular expression)
 * matches that problem: a test of a missing file expects its 404.
 */
export async function withStage(browser, options, body) {
  const mock = await startMock(options);
  let page = null;
  try {
    page = await openStage(browser, mock, options);
    await body(page, mock);
    if (page.errors.length > 0) throw new Error(`The page threw: ${page.errors.join(" | ")}`);
    const problems = page.problems.filter((problem) => !(options.expected && options.expected.test(problem)));
    if (problems.length > 0) throw new Error(`The page had problems: ${problems.join(" | ")}`);
  } finally {
    if (page) await page.context().close();
    await mock.close();
  }
}

/**
 * Wait until the page has taken every message the mock sent on the current connection.
 * Messages arrive in order and are applied as they arrive, so after this the page shows them all.
 */
export async function settle(page, mock) {
  await page.waitForFunction((sent) => window.__stage.state.received >= sent, mock.sent, { timeout: 4000 });
}
