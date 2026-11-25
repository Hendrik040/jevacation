/**
 * Shared helpers for the browser tests of the speech-to-text adapters. This file holds no
 * tests: it finds Playwright, serves the stage files from localhost and loads an adapter
 * into a page.
 */
import { readFile } from "node:fs/promises";
import http from "node:http";
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";

const REPOSITORY = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const STAGE = path.join(REPOSITORY, "stage");

const CONTENT_TYPES = {
  ".js": "text/javascript",
  ".html": "text/html",
  ".css": "text/css",
  ".json": "application/json",
};

/**
 * Find the pre-installed Playwright. It lives in a global folder that `import` does not
 * search, so `require`, which honours NODE_PATH, is tried when the plain import fails.
 *
 * @returns {Promise<import("playwright").BrowserType>} Playwright's `chromium`
 */
export async function loadChromium() {
  try {
    return (await import("playwright")).chromium;
  } catch {
    return createRequire(import.meta.url)("playwright").chromium;
  }
}

/**
 * Serve an empty page at "/" and the repository's stage folder at "/stage/".
 *
 * The address uses the name localhost, because the microphone and AudioWorklet only work
 * in a secure context and browsers count localhost as one.
 *
 * @returns {Promise<{ url: string, close: () => Promise<void> }>}
 */
export async function serveStage() {
  const server = http.createServer(async (request, response) => {
    const pathname = decodeURIComponent(new URL(request.url, "http://localhost").pathname);
    if (pathname === "/") {
      response.writeHead(200, { "content-type": "text/html" });
      response.end("<!doctype html><meta charset='utf-8'><title>stt test</title>");
      return;
    }
    const file = path.normalize(path.join(REPOSITORY, pathname));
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
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  return {
    url: `http://localhost:${server.address().port}/`,
    close: () =>
      new Promise((resolve) => {
        server.closeAllConnections();
        server.close(() => resolve());
      }),
  };
}

/**
 * Create an adapter inside the page and record what it reports.
 *
 * Afterwards the page has `window.adapter`, `window.events` (every transcript event) and
 * `window.statuses` (every status).
 *
 * @param {import("playwright").Page} page
 * @param {string} name the engine name
 * @param {object} options the adapter options
 */
export async function createInPage(page, name, options) {
  await page.evaluate(
    async ([engine, adapterOptions]) => {
      const { createAdapter } = await import("/stage/stt/index.js");
      const adapter = createAdapter(engine, adapterOptions);
      window.events = [];
      window.statuses = [];
      adapter.onevent = (event) => window.events.push(event);
      adapter.onstatus = (status) => window.statuses.push(status);
      window.adapter = adapter;
    },
    [name, options],
  );
}

/**
 * Call `adapter.start()` in the page without waiting for it. The outcome appears in
 * `window.startOutcome`: "pending", "resolved" or "rejected: <message>".
 *
 * @param {import("playwright").Page} page
 */
export async function beginStart(page) {
  await page.evaluate(() => {
    window.startOutcome = "pending";
    window.adapter.start().then(
      () => (window.startOutcome = "resolved"),
      (error) => (window.startOutcome = `rejected: ${error instanceof Error ? error.message : "not an Error"}`),
    );
  });
}

/**
 * Wait until a check, run in Node, returns something truthy, and return that value.
 *
 * @template T
 * @param {() => T | Promise<T>} check
 * @param {string} what said in the error when time runs out
 * @param {number} [timeoutMs]
 * @returns {Promise<T>}
 */
export async function waitFor(check, what, timeoutMs = 8000) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const value = await check();
    if (value) return value;
    if (Date.now() > deadline) throw new Error(`Timed out after ${timeoutMs} ms waiting for ${what}.`);
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
}
