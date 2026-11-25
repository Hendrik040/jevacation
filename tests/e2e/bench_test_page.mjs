/**
 * Browser tests of the benchmark page (stage/bench.html) against a Node stand-in for its server,
 * a fake SpeechRecognition and a fake WhisperLiveKit server. Chromium's fake microphone feeds
 * the Whisper adapter real audio frames.
 */
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import path from "node:path";
import { after, before, describe, test } from "node:test";

import {
  SHOTS,
  benchState,
  checkResult,
  freePort,
  makeConfig,
  openBench,
  openBrowser,
  startFakeWhisper,
  startMockBench,
  waitFor,
  waitForPhase,
} from "./bench_kit.mjs";

let browser;

before(async () => {
  browser = await openBrowser();
  await mkdir(SHOTS, { recursive: true });
});

after(async () => {
  await browser?.close();
});

/** Run a test body with a mock server, an optional fake Whisper and an open page, and clean up afterwards. */
async function withBench({ config = {}, query = "", recognition = "ok", whisper = true } = {}, body) {
  const wlk = whisper ? await startFakeWhisper() : null;
  const whisperUrl = wlk ? wlk.url : `ws://localhost:${await freePort()}/asr`;
  const mock = await startMockBench(makeConfig({ whisper_url: whisperUrl, ...config }));
  let opened = null;
  try {
    opened = await openBench(browser, mock.url + query, { recognition });
    await body({ mock, wlk, page: opened.page });
    assert.deepEqual(opened.errors, [], "the page reported no uncaught errors");
  } finally {
    await opened?.context.close();
    await mock.close();
    await wlk?.close();
  }
}

/** Speak through the fake recognition. */
function chromeSays(page, text, final) {
  return page.evaluate(([t, f]) => window.__sr.say(t, f), [text, final]);
}

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

describe("the benchmark page", () => {
  test("the config drives the page: passage, terms, engines and the Whisper address", async () => {
    await withBench(
      { config: { engines: ["whisper", "chrome"], terms: ["Jev", "Noul", "System One"] } },
      async ({ page, wlk }) => {
        await waitForPhase(page, "ready");
        const passage = await page.locator("#passage").innerText();
        assert.match(passage, /Jev is TypeSafe's System One decision model\./);
        assert.equal(await page.locator("#passage p").count(), 2, "each paragraph of the passage is its own paragraph");
        const underlined = await page.locator("#passage .term").allInnerTexts();
        assert.deepEqual(underlined, ["Jev", "System One", "Noul"], "the config's terms are underlined in the passage");
        const columns = await page.locator(".engine").evaluateAll((nodes) => nodes.map((node) => node.dataset.engine));
        assert.deepEqual(columns, ["whisper", "chrome"], "one column per engine, in the config's order");
        const chips = await page.locator('.engine[data-engine="chrome"] .terms li').allInnerTexts();
        assert.deepEqual(chips, ["Jev", "Noul", "System One"]);
        assert.match(
          await page.locator('.engine[data-engine="chrome"] .engine-needs').innerText(),
          /internet connection/,
        );
        assert.match(await page.locator('.engine[data-engine="chrome"] .engine-needs').innerText(), /click on Start/);
        assert.match(
          await page.locator('.engine[data-engine="chrome"] .engine-caps').innerText(),
          /built-in speech recognition/,
        );

        await page.click("#start");
        await waitFor(() => wlk.sessions.length > 0, "the page to connect to the configured Whisper address");
        const session = wlk.sessions[0];
        assert.equal(session.path, "/asr");
        assert.equal(session.query.get("language"), "en");
        assert.equal(session.query.get("context"), "Jev, Noul, System One", "Whisper gets the config's terms");
        await waitFor(() => page.evaluate(() => window.__sr.phrases), "Chrome to get its phrase hints");
        assert.deepEqual(await page.evaluate(() => window.__sr.phrases), ["Jev", "Noul", "System One"]);
        assert.equal(await page.evaluate(() => window.__sr.instances[0].lang), "en-US");
        await page.click("#stop");
        await waitForPhase(page, "done");
      },
    );
  });

  test("both engines run at the same time and their events land on one clock", async () => {
    await withBench({}, async ({ page, wlk, mock }) => {
      await waitForPhase(page, "ready");
      await page.fill("#label", "built-in microphone");
      await page.click("#start");
      await waitFor(async () => {
        const state = await benchState(page);
        return state.engines.chrome.state === "listening" && state.engines.whisper.state === "listening";
      }, "both engines to listen");
      await waitFor(() => wlk.sessions[0]?.frames > 3, "audio frames from the fake microphone to reach Whisper");

      await chromeSays(page, "Jev is", false);
      await pause(250);
      wlk.update({ lines: [], buffer_transcription: "Jev is type", status: "active_transcription" });
      await pause(250);
      await chromeSays(page, "Jev is TypeSafe's system one", true);
      await pause(250);
      wlk.update({
        lines: [{ speaker: 1, text: "Jev is TypeSafe's System One decision model." }],
        buffer_transcription: "every tick",
        status: "active_transcription",
      });
      await pause(150);
      await chromeSays(page, "every tick asks one", false);
      await waitFor(async () => (await benchState(page)).engines.whisper.events >= 3, "Whisper's events to arrive");

      const live = await benchState(page);
      assert.equal(live.phase, "running");
      assert.deepEqual(live.engines.chrome.terms.sort(), ["Jev", "System One", "TypeSafe"]);
      assert.deepEqual(live.engines.whisper.terms.sort(), ["Jev", "System One", "TypeSafe"]);
      assert.equal(live.engines.chrome.words, 9, "final and interim words are counted");
      const interim = await page.locator('.engine[data-engine="chrome"] .transcript .interim').innerText();
      assert.equal(interim.trim(), "every tick asks one", "the interim guess is shown apart from the final text");
      const final = await page.locator('.engine[data-engine="chrome"] .transcript .final').innerText();
      assert.equal(final.trim(), "Jev is TypeSafe's system one");
      assert.match(await page.locator('.engine[data-engine="whisper"] .stat-last').innerText(), /^at \d+\.\d s/);
      assert.match(await page.locator('.engine[data-engine="chrome"] .stat-terms').innerText(), /^3 of 6$/);
      await page.screenshot({ path: path.join(SHOTS, "bench-running.png") });

      await page.click("#stop");
      await waitForPhase(page, "done");
      assert.ok(wlk.sessions[0].ended, "Stop sends Whisper the end of the audio");
      assert.equal(mock.posts.length, 1, "one result is posted");
      const { body, contentType } = mock.posts[0];
      assert.match(contentType, /^application\/json/);
      assert.deepEqual(checkResult(body, mock.config), []);
      assert.equal(body.label, "built-in microphone");
      const chrome = body.engines.chrome.events;
      const whisper = body.engines.whisper.events;
      assert.deepEqual(
        chrome.map((event) => [event.text, event.final]),
        [
          ["Jev is", false],
          ["Jev is TypeSafe's system one", true],
          ["every tick asks one", false],
          ["every tick asks one", true],
        ],
        "the guess still open at Stop is frozen as a final",
      );
      assert.deepEqual(
        whisper.slice(0, 3).map((event) => [event.text, event.final]),
        [
          ["Jev is type", false],
          ["Jev is TypeSafe's System One decision model.", true],
          ["every tick", false],
        ],
      );
      // The events were made in the order chrome, whisper, chrome, whisper, chrome, about 150 to 250 ms apart.
      assert.ok(chrome[0].t < whisper[0].t, "one clock: Chrome's first guess came before Whisper's");
      assert.ok(whisper[0].t < chrome[1].t, "one clock: Whisper's first guess came before Chrome's final");
      assert.ok(chrome[1].t < whisper[1].t, "one clock: Chrome's final came before Whisper's final");
      assert.ok(whisper[1].t < chrome[2].t);
      assert.ok(whisper[1].t - chrome[0].t > 0.5, "the times are seconds, not milliseconds");
      for (const name of ["chrome", "whisper"]) {
        const states = body.engines[name].statuses.map((status) => status.state);
        assert.equal(states[0], "starting", `${name} starts`);
        assert.ok(states.includes("listening"), `${name} listened`);
        assert.equal(states.at(-1), "stopped", `${name} ends stopped`);
        assert.equal(body.engines[name].error, "");
        assert.equal(body.engines[name].capabilities.supported, true);
      }
      assert.equal(body.engines.whisper.capabilities.onDevice, "available", "the Whisper server is on this computer");
      const outcome = await page.locator("#outcome").innerText();
      assert.match(outcome, /Stored in bench-results\/20261125T120000Z-run-1\.json/);
      assert.match(outcome, /python -m director\.bench score bench-results\/20261125T120000Z-run-1\.json/);
    });
  });

  test("automatic mode starts without a click, stops by itself and posts, honouring engines and label", async () => {
    await withBench(
      { query: "?auto=1&seconds=2&engines=chrome&label=fake%20mic%20run" },
      async ({ page, mock, wlk }) => {
        const running = await waitForPhase(page, ["running", "stopping", "posting", "done"]);
        assert.equal(running.auto, true);
        assert.equal(await page.locator(".engine").count(), 1, "only the engine the address asks for");
        await waitFor(async () => (await benchState(page)).engines.chrome.state === "listening", "Chrome to listen");
        await chromeSays(page, "hello Jev", true);
        const started = Date.now();
        await waitForPhase(page, "done", 30000);
        assert.ok(Date.now() - started < 15000, "the run stopped by itself");
        assert.equal(mock.posts.length, 1);
        const { body } = mock.posts[0];
        assert.deepEqual(checkResult(body, mock.config), []);
        assert.deepEqual(Object.keys(body.engines), ["chrome"]);
        assert.equal(body.label, "fake mic run");
        assert.ok(body.seconds >= 2 && body.seconds < 10, `the run lasted about 2 seconds, not ${body.seconds}`);
        assert.deepEqual(
          body.engines.chrome.events.map((event) => event.text),
          ["hello Jev"],
        );
        assert.equal(wlk.sessions.length, 0, "Whisper was not started");
      },
    );
  });

  test("an unknown engine in the address is left out and said so", async () => {
    await withBench({ query: "?engines=chrome,vosk" }, async ({ page }) => {
      await waitForPhase(page, "ready");
      assert.equal(await page.locator(".engine").count(), 1);
      assert.match(await page.locator("#phase-note").innerText(), /"vosk", which this page does not know/);
    });
  });

  test("the common first run: no Whisper server, Chrome runs on, and the page says how to start one", async () => {
    // Without a fake Whisper, withBench points the config at a port nobody listens on.
    await withBench({ whisper: false }, async ({ page, mock }) => {
      await waitForPhase(page, "ready");
      await page.click("#start");
      await waitFor(
        async () => (await benchState(page)).engines.whisper.missing,
        "the Whisper column to say it is missing",
      );
      await waitFor(async () => (await benchState(page)).engines.chrome.state === "listening", "Chrome to listen");
      await chromeSays(page, "Jev picks the slide", true);
      await chromeSays(page, "and Noul", false);
      const column = page.locator('.engine[data-engine="whisper"]');
      const problem = await column.locator(".engine-problem").innerText();
      assert.match(
        problem,
        /^No Whisper server answered at ws:\/\/localhost:\d+\/asr, so this run goes on without Whisper\./,
      );
      const port = new URL(mock.config.whisper_url).port;
      assert.equal(
        await column.locator(".engine-problem code.command").innerText(),
        `wlk --model base.en --language en --pcm-input --port ${port}`,
      );
      assert.match(
        await column.locator(".engine-problem .install-note").innerText(),
        /pip install whisperlivekit, in an environment with Python 3\.11, 3\.12 or 3\.13/,
        "the page says where the command comes from",
      );
      assert.equal(await column.locator(".engine-state").innerText(), "Not running", "a calm label, not an alarm");
      assert.equal(await column.locator(".engine-needs").isVisible(), false, "the problem is said once, not twice");
      assert.equal((await benchState(page)).phase, "running", "the run goes on");
      await page.screenshot({ path: path.join(SHOTS, "bench-no-whisper.png") });

      await page.click("#stop");
      await waitForPhase(page, "done");
      const { body } = mock.posts[0];
      assert.deepEqual(checkResult(body, mock.config), []);
      assert.match(body.engines.whisper.error, /cannot be reached/);
      assert.equal(body.engines.whisper.events.length, 0);
      assert.ok(body.engines.whisper.statuses.some((status) => status.state === "error"));
      assert.equal(body.engines.chrome.error, "");
      assert.deepEqual(
        body.engines.chrome.events.map((event) => [event.text, event.final]),
        [
          ["Jev picks the slide", true],
          ["and Noul", false],
          ["and Noul", true],
        ],
      );
    });
  });

  test("Chrome refusing the microphone leaves Whisper running and is recorded", async () => {
    await withBench({ recognition: "deny" }, async ({ page, wlk, mock }) => {
      await waitForPhase(page, "ready");
      await page.click("#start");
      await waitFor(async () => (await benchState(page)).engines.chrome.error, "Chrome's error");
      await waitFor(async () => (await benchState(page)).engines.whisper.state === "listening", "Whisper to listen");
      wlk.update({
        lines: [{ speaker: 1, text: "Noul and Score." }],
        buffer_transcription: "",
        status: "active_transcription",
      });
      await waitFor(async () => (await benchState(page)).engines.whisper.events >= 1, "Whisper's event");
      const chromeColumn = page.locator('.engine[data-engine="chrome"]');
      assert.match(await chromeColumn.locator(".engine-problem").innerText(), /Allow microphone access/);
      assert.equal(await chromeColumn.locator(".engine-state").innerText(), "Could not run");
      await page.click("#stop");
      await waitForPhase(page, "done");
      const { body } = mock.posts[0];
      assert.deepEqual(checkResult(body, mock.config), []);
      assert.match(body.engines.chrome.error, /may not use the microphone/);
      assert.deepEqual(
        body.engines.whisper.events.map((event) => event.text),
        ["Noul and Score."],
      );
      assert.equal(body.engines.whisper.error, "");
    });
  });

  test("a browser without speech recognition says so in Chrome's column", async () => {
    await withBench({ recognition: "none", query: "?engines=chrome" }, async ({ page, mock }) => {
      await waitForPhase(page, "ready");
      assert.match(await page.locator(".engine-caps").innerText(), /no built-in speech recognition/);
      await page.click("#start");
      await waitFor(async () => (await benchState(page)).engines.chrome.error, "Chrome's error");
      await page.click("#stop");
      await waitForPhase(page, "done");
      const { body } = mock.posts[0];
      assert.deepEqual(checkResult(body, mock.config), []);
      assert.match(body.engines.chrome.error, /no built-in speech recognition/);
      assert.equal(body.engines.chrome.capabilities.supported, false);
    });
  });

  test("when the post fails the page offers the same result as a download", async () => {
    await withBench({ query: "?engines=chrome" }, async ({ page, mock }) => {
      mock.answer = "error";
      await waitForPhase(page, "ready");
      await page.click("#start");
      await waitFor(async () => (await benchState(page)).engines.chrome.state === "listening", "Chrome to listen");
      await chromeSays(page, "Jev answers and never acts", true);
      await page.click("#stop");
      const state = await waitForPhase(page, "unsaved");
      assert.match(state.postError, /The disk is full/);
      const outcome = await page.locator("#outcome").innerText();
      assert.match(outcome, /The server did not store the result\. The disk is full, so the result was not stored\./);
      assert.match(outcome, /download the result as a JSON file/);
      const link = page.locator("#outcome a.download");
      const name = await link.getAttribute("download");
      assert.match(name, /^bench-\d{8}T\d{6}\d{3}Z\.json$/);
      const download = await page.evaluate(async () => {
        const response = await fetch(document.querySelector("#outcome a.download").href);
        return response.json();
      });
      assert.deepEqual(checkResult(download, mock.config, { stored: true }), []);
      assert.equal(download.source, "page");
      const { saved_at: _saved, source: _source, ...posted } = download;
      assert.deepEqual(posted, mock.posts[0].body, "the download holds the same data that was posted");
      const [file] = await Promise.all([page.waitForEvent("download"), link.click()]);
      assert.equal(file.suggestedFilename(), name);
    });
  });

  test("a server that cannot be reached also leads to the download", async () => {
    await withBench({ query: "?engines=chrome" }, async ({ page, mock }) => {
      await waitForPhase(page, "ready");
      await page.click("#start");
      await waitFor(async () => (await benchState(page)).engines.chrome.state === "listening", "Chrome to listen");
      await mock.close();
      await page.click("#stop");
      const state = await waitForPhase(page, "unsaved");
      assert.match(state.postError, /^The server could not be reached/);
      assert.equal(await page.locator("#outcome a.download").count(), 1);
    });
  });

  test("a config that cannot be loaded leaves a plain message and nothing to start", async () => {
    const mock = await startMockBench(null);
    const opened = await openBench(browser, mock.url);
    try {
      const state = await waitForPhase(opened.page, "failed");
      assert.match(state.message, /could not load the passage and the settings from the server/);
      assert.match(await opened.page.locator("#outcome").innerText(), /python -m director\.bench serve/);
      assert.equal(await opened.page.locator("#start").isDisabled(), true);
      assert.deepEqual(opened.errors, []);
    } finally {
      await opened.context.close();
      await mock.close();
    }
  });

  test("result() reports the run so far, and a long label is cut to 200 characters", async () => {
    const label = "x".repeat(250);
    await withBench({ query: `?engines=chrome&label=${label}` }, async ({ page, mock }) => {
      await waitForPhase(page, "ready");
      assert.equal((await page.inputValue("#label")).length, 200);
      await page.evaluate(() => window.__bench.start());
      await waitFor(async () => (await benchState(page)).engines.chrome.state === "listening", "Chrome to listen");
      await chromeSays(page, "one two", false);
      const sofar = await page.evaluate(() => window.__bench.result());
      assert.deepEqual(checkResult(sofar, mock.config), []);
      assert.deepEqual(
        sofar.engines.chrome.events.map((event) => event.text),
        ["one two"],
      );
      await page.evaluate(() => window.__bench.stop());
      const state = await benchState(page);
      assert.equal(state.phase, "done", "stop() resolves once the result is stored");
      assert.equal(mock.posts[0].body.label.length, 200);
    });
  });
});
