/**
 * The microphone path of the stage page, for the day it first runs in a real Chrome: permission
 * refused, no microphone, a browser without speech recognition, a recognizer that ends by itself,
 * a start that never finishes, and the tab going to the background. Each gives a plain visible
 * message, and the slide keys keep working.
 *
 * Most tests drive the page with the mock's fake adapter. Two use the real Chrome adapter from
 * stage/stt/ with the browser's recognition removed or replaced, because those messages come
 * from the adapter itself.
 *
 * Run from the repository root:  node --test tests/e2e/stage_test_speech.mjs
 */
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import { fixtures, inUi, loadChromium, stateOf, waitUi, withStage } from "./stage_mock.mjs";

const f = fixtures();
let browser;

before(async () => {
  browser = await (await loadChromium()).launch();
});
after(async () => {
  await browser?.close();
});

/** What the presenter can read about the microphone: the badge, the notice at the bottom and the button. */
function micView(page) {
  return inUi(page, (root) => {
    const shown = (el) => Boolean(el) && !el.hidden && getComputedStyle(el).display !== "none" && el.getBoundingClientRect().width > 0;
    const notice = root.querySelector(".notice");
    return {
      pill: root.querySelector(".pill.mic").textContent,
      pillShown: shown(root.querySelector(".pill.mic")),
      notice: shown(notice) ? notice.textContent : null,
      button: shown(root.querySelector("button.listen")),
      points: shown(root.querySelector(".points")),
    };
  });
}

/** The slide keys still act in the page and are still reported. */
async function keysStillWork(page, mock) {
  const from = mock.received.length;
  const before = await stateOf(page, "slide");
  await page.keyboard.press("ArrowRight");
  const after = await stateOf(page, "slide");
  assert.notEqual(after, before, "ArrowRight still moves the slide");
  assert.deepEqual(await mock.waitFor((m) => m.type === "key", 4000, from), { type: "key", action: "next", slide: after });
}

/** Make the fake adapter behave in a certain way before the next start. */
function fakeWill(page, behaviour) {
  return page.evaluate((b) => {
    window.__fakeStt = Object.assign(window.__fakeStt || { starts: 0, stops: 0, created: [] }, b);
  }, behaviour);
}

test("a refused microphone permission is explained in full, m tries again, and the keys keep working", async () => {
  await withStage(browser, {}, async (page, mock) => {
    const refused = "Chrome may not use the microphone. Allow microphone access for this page, then start listening again.";
    await fakeWill(page, { failStart: true, failDetail: refused, failMessage: refused });
    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "error", null, { timeout: 4000 });
    const view = await micView(page);
    assert.equal(view.pill, `Microphone error: ${refused}`);
    assert.equal(view.notice, `The microphone is not listening.${refused} Press m to try again. The slide keys still work.`);
    assert.equal(view.button, true, "the Start listening button is offered again");
    await keysStillWork(page, mock);

    await fakeWill(page, { failStart: false, failDetail: "" });
    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "listening", null, { timeout: 4000 });
    assert.equal((await micView(page)).notice, null, "the message goes away once the microphone listens");
    assert.equal(await page.evaluate(() => window.__fakeStt.starts), 2);
  });
});

test("a missing microphone is shown while the engine retries, and in full once it gives up", async () => {
  await withStage(browser, {}, async (page, mock) => {
    mock.send(f.show_hook);
    mock.send(f.tick_stay);
    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "listening", null, { timeout: 4000 });
    assert.equal((await micView(page)).points, true, "the talking points are shown while all is well");

    const retrying = "No microphone was found. Connect a microphone. Trying again.";
    await page.evaluate((detail) => window.__fakeStt.status({ state: "starting", detail }), retrying);
    let view = await micView(page);
    assert.equal(view.pill, retrying, "the reason for the restart is on the badge, not a bare 'starting'");
    assert.equal(view.pillShown, true);
    assert.equal(view.notice, null, "a restart the engine handles by itself does not take over the screen");

    const gaveUp = "No microphone was found. Connect a microphone, then start listening again.";
    await page.evaluate((detail) => window.__fakeStt.status({ state: "error", detail }), gaveUp);
    view = await micView(page);
    assert.equal(view.notice, `The microphone is not listening.${gaveUp} Press m to try again. The slide keys still work.`);
    assert.equal(view.points, false, "the message takes the place of the talking points");
    await keysStillWork(page, mock);
  });
});

test("a recognizer that stops by itself says so, and m starts a fresh one", async () => {
  await withStage(browser, {}, async (page, mock) => {
    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "listening", null, { timeout: 4000 });
    await page.evaluate(() => window.__fakeStt.status({ state: "stopped", detail: "" }));
    const view = await micView(page);
    assert.equal(view.pill, "Microphone stopped");
    assert.equal(
      view.notice,
      "The microphone is not listening.The speech-to-text engine stopped by itself. Press m to start listening again. The slide keys still work.",
    );
    assert.equal(view.button, true);
    await keysStillWork(page, mock);

    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "listening", null, { timeout: 4000 });
    assert.equal(await page.evaluate(() => window.__fakeStt.created.length), 2, "a fresh adapter, not the one that stopped");
    await page.evaluate(() => window.__fakeStt.emit({ text: "and we are back", final: true, utterance: 1 }));
    const said = await mock.waitFor((m) => m.type === "transcript");
    assert.equal(said.text, "and we are back");
    assert.equal(said.source, "chrome");
  });
});

test("a start that hangs can be cancelled with m, and the cancelled adapter is never heard from", async () => {
  await withStage(browser, {}, async (page, mock) => {
    await fakeWill(page, { hang: true });
    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "starting" && typeof window.__fakeStt.finishStart === "function", null, {
      timeout: 4000,
    });
    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "stopped", null, { timeout: 4000 });
    assert.equal(await page.evaluate(() => window.__fakeStt.stops), 1, "the hanging adapter was told to stop");
    assert.equal((await micView(page)).pill, "Microphone off");

    await page.evaluate(() => {
      window.__fakeStt.finishStart();
      window.__fakeStt.emit({ text: "late words", final: true, utterance: 1 });
    });
    await page.waitForTimeout(150);
    assert.equal(await stateOf(page, "mic").then((mic) => mic.state), "stopped", "a late start does not switch the microphone back on");
    assert.equal(mock.received.filter((m) => m.type === "transcript").length, 0);
    await keysStillWork(page, mock);
  });
});

test("after the tab was in the background the presenter is told that listening stopped", async () => {
  await withStage(browser, {}, async (page, mock) => {
    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "listening", null, { timeout: 4000 });
    const setVisibility = (state) =>
      page.evaluate((value) => {
        Object.defineProperty(document, "visibilityState", { configurable: true, get: () => value });
        document.dispatchEvent(new Event("visibilitychange"));
      }, state);

    // Still listening when the tab comes back: nothing to say.
    await setVisibility("hidden");
    await setVisibility("visible");
    assert.equal((await micView(page)).notice, null);

    await setVisibility("hidden");
    await page.evaluate(() => window.__fakeStt.status({ state: "stopped", detail: "" }));
    await setVisibility("visible");
    const view = await micView(page);
    assert.equal(
      view.notice,
      "The microphone is not listening.Listening stopped while this tab was in the background. Press m to start listening again. The slide keys still work.",
    );
    await keysStillWork(page, mock);
  });
});

test("with the real Chrome adapter, a browser without speech recognition gets a plain message", async () => {
  const init = () => {
    delete window.SpeechRecognition;
    delete window.webkitSpeechRecognition;
  };
  await withStage(browser, { stt: "real", init }, async (page, mock) => {
    assert.equal(await page.evaluate(() => "webkitSpeechRecognition" in window || "SpeechRecognition" in window), false);
    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "error", null, { timeout: 4000 });
    const view = await micView(page);
    assert.match(view.notice, /^The microphone is not listening\.This browser has no built-in speech recognition\./);
    assert.match(view.notice, /The slide keys still work\.$/);
    await keysStillWork(page, mock);
  });
});

test("with the real Chrome adapter, a refused permission ends in its own plain message", async () => {
  // A stand-in for Chrome's recognizer that is refused the microphone, as Chrome reports it.
  const init = () => {
    class Refused {
      constructor() {
        this.continuous = false;
        this.interimResults = false;
        this.lang = "";
        this.maxAlternatives = 1;
      }
      start() {
        setTimeout(() => {
          this.onerror?.({ error: "not-allowed" });
          this.onend?.();
        }, 20);
      }
      stop() {
        setTimeout(() => this.onend?.(), 5);
      }
      abort() {
        setTimeout(() => this.onend?.(), 5);
      }
    }
    window.SpeechRecognition = Refused;
    window.webkitSpeechRecognition = Refused;
  };
  await withStage(browser, { stt: "real", init }, async (page, mock) => {
    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "error", null, { timeout: 4000 });
    const view = await micView(page);
    assert.match(view.notice, /Allow microphone access for this page/);
    assert.match(view.pill, /^Microphone error: /);
    await keysStillWork(page, mock);
    // A second press tries again and ends the same way, without an error in the page.
    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "error", null, { timeout: 4000 });
    await waitUi(page, (root) => !root.querySelector(".notice").hidden, null, 2000);
  });
});
