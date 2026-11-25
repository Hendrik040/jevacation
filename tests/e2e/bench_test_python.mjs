/**
 * The one test in which the benchmark page meets the real Python server (python -m director.bench
 * serve): an automatic run posts a result, the server stores it, and the stored file is read back,
 * checked against the contract and scored by python -m director.bench score.
 *
 * Chrome's recognition is the fake one of bench_kit.mjs, and no Whisper server runs, which is
 * the owner's common first run.
 */
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { mkdir, mkdtemp, readFile, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";

import {
  REPOSITORY,
  SHOTS,
  benchState,
  checkResult,
  freePort,
  openBench,
  openBrowser,
  waitFor,
  waitForPhase,
} from "./bench_kit.mjs";

const PYTHON = path.join(REPOSITORY, ".venv", "bin", "python");

/** Stop a server process with an interrupt, and kill it when it does not end in time. */
async function stopProcess(child) {
  if (child.exitCode !== null || child.signalCode !== null) return;
  const ended = new Promise((resolve) => child.once("exit", resolve));
  child.kill("SIGINT");
  const timer = setTimeout(() => child.kill("SIGKILL"), 10000);
  await ended;
  clearTimeout(timer);
}

test("the page and the real Python server: a run is posted, stored and can be scored", async () => {
  await mkdir(SHOTS, { recursive: true });
  const folder = await mkdtemp(path.join(os.tmpdir(), "bench-page-"));
  const port = await freePort();
  const closedPort = await freePort();
  const output = [];
  const child = spawn(
    PYTHON,
    [
      "-m",
      "director.bench",
      "serve",
      "--port",
      String(port),
      "--out",
      folder,
      "--whisper-url",
      `ws://localhost:${closedPort}/asr`,
      "--label",
      "from the server",
    ],
    { cwd: REPOSITORY, stdio: ["ignore", "pipe", "pipe"] },
  );
  child.stdout.on("data", (chunk) => output.push(String(chunk)));
  child.stderr.on("data", (chunk) => output.push(String(chunk)));
  let browser = null;
  try {
    const base = `http://localhost:${port}/`;
    const config = await waitFor(
      async () => {
        if (child.exitCode !== null) throw new Error(`The bench server ended early:\n${output.join("")}`);
        try {
          const response = await fetch(`${base}api/bench/config`);
          return response.ok ? await response.json() : null;
        } catch {
          return null;
        }
      },
      "the Python bench server to answer",
      60000,
    );
    // Another process could have answered on this port: make sure it is ours, and still running.
    assert.equal(child.exitCode, null, `our server is still running:\n${output.join("")}`);
    assert.equal(config.whisper_url, `ws://localhost:${closedPort}/asr`, "the answer comes from the server we started");
    assert.ok(config.terms.includes("Jev"), "the terms are the deck's vocabulary");

    browser = await openBrowser();
    const { page, context, errors } = await openBench(browser, `${base}?auto=1&seconds=3`);
    try {
      await waitFor(
        async () => (await benchState(page).catch(() => null))?.engines?.chrome?.state === "listening",
        "Chrome to listen",
        30000,
      );
      await page.evaluate(() => window.__sr.say("Jev is TypeSafe's System One", true));
      await page.evaluate(() => window.__sr.say("decision model", false));
      const state = await waitForPhase(page, ["done", "unsaved"], 60000);
      assert.equal(state.phase, "done", `the server stored the result (${state.postError})`);
      assert.equal(state.engines.whisper.missing, true, "no Whisper server: the page says how to start one");
      assert.deepEqual(errors, []);
      await page.screenshot({ path: path.join(SHOTS, "bench-python-done.png") });

      const file = path.isAbsolute(state.saved) ? state.saved : path.join(REPOSITORY, state.saved);
      assert.ok(file.startsWith(folder + path.sep), `the result is stored in the --out folder, not at ${file}`);
      const stored = JSON.parse(await readFile(file, "utf8"));
      assert.deepEqual(checkResult(stored, config, { stored: true }), []);
      assert.equal(stored.source, "page");
      assert.equal(stored.label, "from the server", "the config's label is used when the address gives none");
      assert.deepEqual(
        stored.engines.chrome.events.map((event) => [event.text, event.final]),
        [
          ["Jev is TypeSafe's System One", true],
          ["decision model", false],
          ["decision model", true],
        ],
      );
      assert.match(stored.engines.whisper.error, /cannot be reached/);

      const score = spawnSync(PYTHON, ["-m", "director.bench", "score", file], {
        cwd: REPOSITORY,
        encoding: "utf8",
        timeout: 60000,
      });
      assert.equal(score.status, 0, `score exits 0:\n${score.stdout}\n${score.stderr}`);
      assert.match(score.stdout, /chrome/);
    } finally {
      await context.close();
    }
  } finally {
    await browser?.close();
    await stopProcess(child);
    await rm(folder, { recursive: true, force: true });
  }
});
