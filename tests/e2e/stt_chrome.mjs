/**
 * Browser tests of stage/stt/chrome.js and stage/stt/index.js.
 *
 * Chrome's real recognizer cannot run here, so a fake SpeechRecognition class is put into
 * the page before any script runs. The tests fire its events by hand and drive the page's
 * clock, which makes the restart pauses exact.
 *
 * Run from the repository root: node --test "tests/e2e/stt_*.mjs"
 */
import assert from "node:assert/strict";
import { after, before, describe, test } from "node:test";

import { beginStart, createInPage, loadChromium, serveStage } from "./stt_support.mjs";

/**
 * Runs inside the page before anything else. Replaces the browser's speech recognition
 * with a fake that records what the adapter does and lets a test fire events.
 */
function installFake(config) {
  const fake = (window.__fake = {
    instances: [],
    starts: [],
    stops: 0,
    aborts: 0,
    availableCalls: [],
    installCalls: 0,
    failStarts: 0,
    endOnStop: true,
    last: () => fake.instances[fake.instances.length - 1],
    fire: (type, props) => fake.last().fire(type, props),
    /** Fire a result event. `list` holds [transcript, isFinal] for every result of the session. */
    result(resultIndex, list) {
      const results = list.map(([transcript, isFinal]) =>
        Object.assign([{ transcript, confidence: 0.9 }], { isFinal }),
      );
      fake.last().fire("result", { resultIndex, results });
    },
  });

  class FakeRecognition extends EventTarget {
    constructor() {
      super();
      this.active = false;
      fake.instances.push(this);
    }
    start() {
      if (fake.failStarts > 0 || this.active) {
        fake.failStarts = Math.max(0, fake.failStarts - 1);
        throw new DOMException("recognition has already started", "InvalidStateError");
      }
      this.active = true;
      fake.starts.push({
        at: performance.now(),
        continuous: this.continuous,
        interimResults: this.interimResults,
        lang: this.lang,
        maxAlternatives: this.maxAlternatives,
        processLocally: this.processLocally === true,
        phrases: Array.from(this.storedPhrases || [], (p) => [p.phrase, p.boost]),
      });
    }
    stop() {
      fake.stops += 1;
      if (fake.endOnStop && this.active) this.fire("end");
    }
    abort() {
      fake.aborts += 1;
      if (this.active) this.fire("end");
    }
    fire(type, props = {}) {
      if (type === "end") this.active = false;
      const event = Object.assign(new Event(type), props);
      if (typeof this[`on${type}`] === "function") this[`on${type}`](event);
    }
  }

  if (config.available !== undefined) {
    FakeRecognition.available = async (options) => {
      fake.availableCalls.push(options);
      if (config.available === "reject") throw new Error("not now");
      return config.available;
    };
    FakeRecognition.install = async () => {
      fake.installCalls += 1;
      return true;
    };
  }

  const define = (name, value) => Object.defineProperty(window, name, { value, configurable: true, writable: true });
  if (config.phrases) {
    define(
      "SpeechRecognitionPhrase",
      class {
        constructor(phrase, boost) {
          if (config.phrases === "constructor-throws") throw new TypeError("no phrases today");
          this.phrase = phrase;
          this.boost = boost;
        }
      },
    );
    Object.defineProperty(FakeRecognition.prototype, "phrases", {
      get() {
        return this.storedPhrases || [];
      },
      set(value) {
        if (config.phrases === "setter-throws") throw new TypeError("phrases cannot be set");
        this.storedPhrases = value;
      },
    });
  } else {
    define("SpeechRecognitionPhrase", undefined);
  }

  define("SpeechRecognition", config.engine === "standard" ? FakeRecognition : undefined);
  define("webkitSpeechRecognition", config.engine === "none" ? undefined : FakeRecognition);
}

let chromium;
let browser;
let site;

before(async () => {
  chromium = await loadChromium();
  browser = await chromium.launch();
  site = await serveStage();
});

after(async () => {
  await browser?.close();
  await site?.close();
});

/**
 * Open a fresh page with the fake recognizer and a paused clock, create a chrome adapter
 * and run `body`. A fresh page also means fresh utterance numbers.
 */
async function withAdapter(config, options, body) {
  const context = await browser.newContext();
  const page = await context.newPage();
  const pageErrors = [];
  page.on("pageerror", (error) => pageErrors.push(String(error)));
  try {
    await page.addInitScript(installFake, { engine: "standard", ...config });
    await page.clock.install();
    await page.goto(site.url);
    await createInPage(page, "chrome", options);
    await page.clock.pauseAt(new Date(Date.now() + 3_600_000));
    await body(new Driver(page));
    assert.deepEqual(pageErrors, [], "the page reported no uncaught errors");
  } finally {
    await context.close();
  }
}

/** Short names for what the tests do to the page. */
class Driver {
  constructor(page) {
    this.page = page;
  }
  /** Call adapter.start() and, unless told otherwise, let the fake report that it is listening. */
  async start({ fireStart = true } = {}) {
    await beginStart(this.page);
    // Let the promise chain inside start() run up to recognition.start().
    await this.page.evaluate(() => new Promise((resolve) => queueMicrotask(resolve)));
    if (fireStart) await this.fire("start");
  }
  fire(type, props) {
    return this.page.evaluate(([t, p]) => window.__fake.fire(t, p), [type, props]);
  }
  result(resultIndex, list) {
    return this.page.evaluate(([i, l]) => window.__fake.result(i, l), [resultIndex, list]);
  }
  tick(ms) {
    return this.page.clock.runFor(ms);
  }
  events() {
    return this.page.evaluate(() => window.events);
  }
  statuses() {
    return this.page.evaluate(() => window.statuses);
  }
  async lastStatus() {
    return (await this.statuses()).at(-1);
  }
  startOutcome() {
    return this.page.evaluate(() => window.startOutcome);
  }
  starts() {
    return this.page.evaluate(() => window.__fake.starts);
  }
  async startCount() {
    return (await this.starts()).length;
  }
  fake(expression) {
    return this.page.evaluate((source) => new Function("fake", `return ${source}`)(window.__fake), expression);
  }
  /** End the session and wait out the pause, so that a new session is listening. */
  async endAndRestart(pauseMs) {
    await this.fire("end");
    await this.tick(pauseMs);
    await this.fire("start");
  }
}

describe("chrome adapter: starting", () => {
  test("configures the recognition and resolves start() when Chrome is listening", async () => {
    await withAdapter({}, { lang: "en-GB" }, async (d) => {
      await d.start({ fireStart: false });
      assert.equal(await d.startOutcome(), "pending");
      assert.deepEqual(await d.statuses(), [{ state: "starting", detail: "" }]);
      const [first] = await d.starts();
      assert.deepEqual(
        {
          continuous: first.continuous,
          interimResults: first.interimResults,
          lang: first.lang,
          maxAlternatives: first.maxAlternatives,
        },
        { continuous: true, interimResults: true, lang: "en-GB", maxAlternatives: 1 },
      );
      await d.fire("start");
      assert.equal(await d.startOutcome(), "resolved");
      assert.deepEqual(await d.lastStatus(), { state: "listening", detail: "" });
      assert.equal(await d.page.evaluate(() => window.adapter.name), "chrome");
    });
  });

  test("the language defaults to en-US", async () => {
    await withAdapter({}, undefined, async (d) => {
      await d.start();
      assert.equal((await d.starts())[0].lang, "en-US");
    });
  });

  test("uses webkitSpeechRecognition when that is the only name the browser has", async () => {
    await withAdapter({ engine: "prefixed" }, {}, async (d) => {
      await d.start();
      assert.equal(await d.startOutcome(), "resolved");
      assert.equal(await d.page.evaluate(() => typeof window.SpeechRecognition), "undefined");
    });
  });

  test("without any recognition in the browser, start() rejects with a plain message", async () => {
    await withAdapter({ engine: "none" }, {}, async (d) => {
      await d.start({ fireStart: false });
      const outcome = await d.startOutcome();
      assert.match(outcome, /^rejected: This browser has no built-in speech recognition\./);
      assert.doesNotMatch(outcome, /undefined|TypeError|—/);
      assert.equal((await d.lastStatus()).state, "error");
      assert.deepEqual(await d.page.evaluate(() => window.adapter.capabilities()), {
        supported: false,
        onDevice: "unavailable",
        phrases: false,
      });
    });
  });

  test("a second start() while started does not open a second session", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.page.evaluate(() => window.adapter.start());
      assert.equal(await d.startCount(), 1);
      assert.equal(await d.fake("fake.instances.length"), 1);
    });
  });
});

describe("chrome adapter: results", () => {
  test("interim results replace each other and a final freezes the utterance", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.result(0, [["hello", false]]);
      await d.result(0, [[" hello world ", false]]);
      await d.result(0, [["Hello world.", true]]);
      assert.deepEqual(await d.events(), [
        { text: "hello", final: false, utterance: 1 },
        { text: "hello world", final: false, utterance: 1 },
        { text: "Hello world.", final: true, utterance: 1 },
      ]);
    });
  });

  test("every final from resultIndex on has its own number, and the trailing guesses form one interim", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.result(0, [
        ["one", true],
        ["two", false],
        ["three", false],
      ]);
      // Chrome says only results 1 and 2 changed. Result 0 must not be touched.
      await d.result(1, [
        ["CHANGED BUT NOT REPORTED", true],
        ["two.", true],
        ["three four", false],
      ]);
      // The director keeps one utterance in progress, so only one interim may be open at a time.
      assert.deepEqual(await d.events(), [
        { text: "one", final: true, utterance: 1 },
        { text: "two three", final: false, utterance: 2 },
        { text: "two.", final: true, utterance: 2 },
        { text: "three four", final: false, utterance: 3 },
      ]);
    });
  });

  test("a guess Chrome splits into a steady and a shaky piece and merges again is never said twice", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      // Real Chrome: the unsure words come as two results, then as one, then final.
      await d.result(0, [
        ["the next", false],
        [" slide", false],
      ]);
      await d.result(0, [["the next slide please", false]]);
      await d.result(0, [["The next slide, please.", true]]);
      await d.fire("end");
      assert.deepEqual(await d.events(), [
        { text: "the next slide", final: false, utterance: 1 },
        { text: "the next slide please", final: false, utterance: 1 },
        { text: "The next slide, please.", final: true, utterance: 1 },
      ]);
    });
  });

  test("a revised guess that gets shorter replaces the longer one", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.result(0, [["recognise speech on a beach", false]]);
      await d.result(0, [["recognise speech", false]]);
      await d.result(0, [["Recognise speech.", true]]);
      assert.deepEqual(await d.events(), [
        { text: "recognise speech on a beach", final: false, utterance: 1 },
        { text: "recognise speech", final: false, utterance: 1 },
        { text: "Recognise speech.", final: true, utterance: 1 },
      ]);
    });
  });

  test("a final with an empty transcript freezes a guess as nothing and is skipped when there was none", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.result(0, [["hmm", false]]);
      await d.result(0, [["", true]]);
      await d.result(1, [
        ["", true],
        ["", true],
      ]);
      await d.result(2, [
        ["", true],
        ["", true],
        ["real words", true],
      ]);
      assert.deepEqual(await d.events(), [
        { text: "hmm", final: false, utterance: 1 },
        { text: "", final: true, utterance: 1 },
        { text: "real words", final: true, utterance: 3 },
      ]);
    });
  });

  test("a guess that vanishes from the list is withdrawn, so the end of the session does not freeze it", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.result(0, [
        ["first.", true],
        ["noise", false],
      ]);
      // Chrome drops the unsure result without making it final.
      await d.result(0, [["first.", true]]);
      await d.fire("end");
      assert.deepEqual(await d.events(), [
        { text: "first.", final: true, utterance: 1 },
        { text: "noise", final: false, utterance: 2 },
        { text: "", final: false, utterance: 2 },
      ]);
    });
  });

  test("several finals and a guess in one event come out in order, finals first", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.result(0, [
        ["a.", true],
        ["b.", true],
        ["c.", true],
        ["d", false],
      ]);
      assert.deepEqual(await d.events(), [
        { text: "a.", final: true, utterance: 1 },
        { text: "b.", final: true, utterance: 2 },
        { text: "c.", final: true, utterance: 3 },
        { text: "d", final: false, utterance: 4 },
      ]);
    });
  });

  test("an event that repeats the text and final flag of its utterance is not sent again", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.result(0, [["same", false]]);
      await d.result(0, [["same", false]]);
      await d.result(0, [["  same  ", false]]);
      await d.result(0, [["same", true]]);
      await d.result(0, [["same", true]]);
      assert.deepEqual(await d.events(), [
        { text: "same", final: false, utterance: 1 },
        { text: "same", final: true, utterance: 1 },
      ]);
    });
  });

  test("nothing follows the final of an utterance", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.result(0, [["done", true]]);
      await d.result(0, [["done and more", false]]);
      await d.result(0, [["done and more", true]]);
      assert.deepEqual(await d.events(), [{ text: "done", final: true, utterance: 1 }]);
    });
  });

  test("a guess taken back is an empty interim, and empty text for a new utterance is not sent", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.result(0, [["   ", false]]);
      await d.result(0, [["um", false]]);
      await d.result(0, [["", false]]);
      await d.result(0, [["", false]]);
      assert.deepEqual(await d.events(), [
        { text: "um", final: false, utterance: 1 },
        { text: "", final: false, utterance: 1 },
      ]);
    });
  });

  test("unicode and very long text pass through unchanged", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      const long = Array.from({ length: 4000 }, (_, i) => `wort${i}`).join(" ");
      await d.result(0, [
        ["Größe 日本語 👍 café", true],
        [long, false],
      ]);
      const events = await d.events();
      assert.equal(events[0].text, "Größe 日本語 👍 café");
      assert.equal(events[1].text, long);
    });
  });

  test("a result event without usable content is ignored", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.fire("result", {});
      await d.fire("result", { resultIndex: 0, results: [[]] });
      await d.fire("result", { resultIndex: 5, results: [] });
      assert.deepEqual(await d.events(), []);
      await d.result(0, [["still fine", true]]);
      assert.deepEqual(await d.events(), [{ text: "still fine", final: true, utterance: 1 }]);
    });
  });

  test("a listener of the page that throws does not stop later events", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.page.evaluate(() => {
        const record = window.adapter.onevent;
        window.adapter.onevent = (event) => {
          record(event);
          throw new Error("page bug");
        };
      });
      await d.result(0, [["first", true]]);
      await d.result(1, [
        ["first", true],
        ["second", true],
      ]);
      assert.deepEqual(
        (await d.events()).map((e) => e.text),
        ["first", "second"],
      );
    });
  });
});

describe("chrome adapter: restarting", () => {
  test("numbers go on after a restart and are never used twice", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.result(0, [
        ["a", true],
        ["b", false],
      ]);
      await d.endAndRestart(250);
      await d.result(0, [["c", false]]);
      await d.result(0, [
        ["c d", true],
        ["e", true],
      ]);
      await d.endAndRestart(500);
      await d.result(0, [["f", true]]);
      const events = await d.events();
      assert.deepEqual(events, [
        { text: "a", final: true, utterance: 1 },
        { text: "b", final: false, utterance: 2 },
        // The session ended with "b" still open, so it is frozen as it was.
        { text: "b", final: true, utterance: 2 },
        { text: "c", final: false, utterance: 3 },
        { text: "c d", final: true, utterance: 3 },
        { text: "e", final: true, utterance: 4 },
        { text: "f", final: true, utterance: 5 },
      ]);
      const finals = events.filter((e) => e.final).map((e) => e.utterance);
      assert.deepEqual(finals, [...new Set(finals)]);
    });
  });

  test("numbers go on after stop() and a new start(), and across two adapters on one page", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.result(0, [
        ["one", true],
        ["two", true],
      ]);
      await d.page.evaluate(() => window.adapter.stop());
      await d.start();
      await d.result(0, [["three", true]]);
      assert.deepEqual(
        (await d.events()).map((e) => e.utterance),
        [1, 2, 3],
      );

      await d.page.evaluate(() => window.adapter.stop());
      await createInPage(d.page, "chrome", {});
      await d.start();
      await d.result(0, [["four", true]]);
      assert.deepEqual(await d.events(), [{ text: "four", final: true, utterance: 4 }]);
    });
  });

  test("an ended session is started again after 250 ms, not earlier", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.fire("end");
      assert.equal((await d.lastStatus()).state, "starting");
      await d.tick(249);
      assert.equal(await d.startCount(), 1);
      await d.tick(1);
      assert.equal(await d.startCount(), 2);
      assert.equal(await d.fake("fake.instances.length"), 1, "the same recognition object is used again");
      await d.fire("start");
      assert.equal((await d.lastStatus()).state, "listening");
    });
  });

  test("the pause doubles up to 2 s while sessions end in quick succession", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      let expected = 1;
      for (const pause of [250, 500, 1000, 2000, 2000, 2000]) {
        await d.tick(100);
        await d.fire("end");
        await d.tick(pause - 1);
        assert.equal(await d.startCount(), expected, `no restart before ${pause} ms`);
        await d.tick(1);
        expected += 1;
        assert.equal(await d.startCount(), expected, `a restart after ${pause} ms`);
        await d.fire("start");
      }
    });
  });

  test("a session that lasted over 5 s brings the pause back to 250 ms, and exactly 5 s does not", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.endAndRestart(250);
      await d.endAndRestart(500);
      // Exactly 5000 ms is not "over 5 s": the pause keeps growing.
      await d.tick(5000);
      await d.fire("end");
      await d.tick(999);
      assert.equal(await d.startCount(), 3);
      await d.tick(1);
      assert.equal(await d.startCount(), 4);
      await d.fire("start");
      // One millisecond more is a healthy session: back to 250 ms.
      await d.tick(5001);
      await d.fire("end");
      await d.tick(249);
      assert.equal(await d.startCount(), 4);
      await d.tick(1);
      assert.equal(await d.startCount(), 5);
    });
  });

  test("sessions that end before Chrome ever listened back off, and the third try can still succeed", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start({ fireStart: false });
      await d.fire("end");
      await d.tick(250);
      assert.equal(await d.startCount(), 2);
      await d.fire("end");
      await d.tick(499);
      assert.equal(await d.startCount(), 2);
      await d.tick(1);
      assert.equal(await d.startCount(), 3);
      assert.equal(await d.startOutcome(), "pending");
      await d.fire("start");
      assert.equal(await d.startOutcome(), "resolved");
      // Chrome has listened once, so from here on restarts never give up.
      for (const pause of [1000, 2000, 2000, 2000, 2000]) {
        await d.fire("end");
        await d.tick(pause);
      }
      assert.equal(await d.startCount(), 8);
      assert.equal((await d.lastStatus()).state, "starting");
    });
  });

  for (const [code, pattern] of [
    ["audio-capture", /^No microphone was found\. Connect a microphone, then start listening again\.$/],
    [
      "network",
      /^Chrome could not reach its speech service\. Check the internet connection, then start listening again\.$/,
    ],
    [undefined, /^Chrome did not start listening\. /],
  ]) {
    test(`when Chrome never listens (${code || "no error"}), start() gives up after three tries`, async () => {
      await withAdapter({}, {}, async (d) => {
        await d.start({ fireStart: false });
        for (const pause of [250, 500]) {
          if (code) await d.fire("error", { error: code });
          await d.fire("end");
          assert.equal(await d.startOutcome(), "pending");
          await d.tick(pause);
        }
        if (code) await d.fire("error", { error: code });
        await d.fire("end");
        const status = await d.lastStatus();
        assert.equal(status.state, "error");
        assert.match(status.detail, pattern);
        assert.equal(await d.startOutcome(), `rejected: ${status.detail}`);
        await d.tick(60_000);
        assert.equal(await d.startCount(), 3, "nothing restarts after giving up");
        // A new start() begins with a clean count.
        await d.start();
        assert.equal(await d.startOutcome(), "resolved");
      });
    });
  }

  test("when Chrome refuses a restart because the old session is still closing, it is tried again", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.page.evaluate(() => (window.__fake.failStarts = 1));
      await d.fire("end");
      await d.tick(250);
      assert.equal(await d.startCount(), 1, "the refused start opened nothing");
      await d.tick(500);
      assert.equal(await d.startCount(), 2);
    });
  });
});

describe("chrome adapter: errors", () => {
  for (const code of ["not-allowed", "service-not-allowed", "language-not-supported"]) {
    test(`"${code}" ends listening: status error, start() rejects, no restart`, async () => {
      await withAdapter({}, {}, async (d) => {
        await d.start({ fireStart: false });
        await d.fire("error", { error: code });
        await d.fire("end");
        const status = await d.lastStatus();
        assert.equal(status.state, "error");
        assert.ok(status.detail.length > 20 && status.detail.endsWith("."));
        assert.doesNotMatch(status.detail, /—|undefined/);
        assert.equal(await d.startOutcome(), `rejected: ${status.detail}`);
        await d.tick(60_000);
        assert.equal(await d.startCount(), 1);
        assert.deepEqual(await d.lastStatus(), status);
      });
    });
  }

  test('"not-allowed" speaks about microphone permission', async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.fire("error", { error: "not-allowed" });
      await d.fire("end");
      assert.match((await d.lastStatus()).detail, /microphone/i);
      assert.match((await d.lastStatus()).detail, /allow/i);
    });
  });

  test('"service-not-allowed" speaks about the language pack when on-device recognition is in use', async () => {
    await withAdapter({ available: "available" }, { onDevice: true, lang: "de-DE" }, async (d) => {
      await d.start();
      await d.fire("error", { error: "service-not-allowed" });
      await d.fire("end");
      const { state, detail } = await d.lastStatus();
      assert.equal(state, "error");
      assert.match(detail, /language pack/);
      assert.match(detail, /de-DE/);
    });
  });

  test('"service-not-allowed" without on-device recognition names both possible causes', async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.fire("error", { error: "service-not-allowed" });
      await d.fire("end");
      const { detail } = await d.lastStatus();
      assert.match(detail, /microphone/);
      assert.match(detail, /language pack/);
    });
  });

  test("a fatal error in the middle of a talk stops the restarts that were running", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.endAndRestart(250);
      await d.fire("error", { error: "not-allowed" });
      await d.fire("end");
      await d.tick(10_000);
      assert.equal(await d.startCount(), 2);
      assert.equal((await d.lastStatus()).state, "error");
      // After the person fixed the permission, start() works again.
      await d.start();
      assert.equal(await d.startOutcome(), "resolved");
      assert.equal((await d.lastStatus()).state, "listening");
    });
  });

  for (const [code, pattern] of [
    ["no-speech", /no speech/],
    ["aborted", /starts again/],
    ["network", /could not reach/],
    ["audio-capture", /No microphone was found/],
    ["something-new", /something-new/],
  ]) {
    test(`"${code}" leads to a restart and says why`, async () => {
      await withAdapter({}, {}, async (d) => {
        await d.start();
        await d.fire("error", { error: code });
        assert.equal(
          (await d.lastStatus()).state,
          "listening",
          "the error alone changes nothing: Chrome sends end next",
        );
        await d.fire("end");
        const status = await d.lastStatus();
        assert.equal(status.state, "starting");
        assert.match(status.detail, pattern);
        await d.tick(250);
        assert.equal(await d.startCount(), 2);
        await d.fire("start");
        assert.deepEqual(await d.lastStatus(), { state: "listening", detail: "" });
      });
    });
  }

  test('"phrases-not-supported" drops the phrases and listens without them', async () => {
    await withAdapter({ phrases: true }, { phrases: ["Jev"] }, async (d) => {
      await d.start();
      assert.deepEqual((await d.starts())[0].phrases, [["Jev", 5]]);
      await d.fire("error", { error: "phrases-not-supported" });
      await d.fire("end");
      assert.match((await d.lastStatus()).detail, /phrase hints/);
      await d.tick(250);
      assert.deepEqual((await d.starts())[1].phrases, []);
    });
  });

  test("an error event without a code still leads to a restart", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.fire("error", {});
      await d.fire("end");
      await d.tick(250);
      assert.equal(await d.startCount(), 2);
    });
  });
});

describe("chrome adapter: on-device recognition", () => {
  test("is switched on when Chrome says the language is available", async () => {
    await withAdapter({ available: "available" }, { onDevice: true, lang: "en-US" }, async (d) => {
      await d.start();
      assert.deepEqual(await d.fake("fake.availableCalls"), [{ langs: ["en-US"], processLocally: true }]);
      assert.equal((await d.starts())[0].processLocally, true);
      assert.match((await d.lastStatus()).detail, /on this device/);
      assert.equal(await d.fake("fake.installCalls"), 0);
    });
  });

  for (const answer of ["downloadable", "downloading", "unavailable", "something else"]) {
    test(`is left off when Chrome answers "${answer}", and the person is told`, async () => {
      await withAdapter({ available: answer }, { onDevice: true }, async (d) => {
        await d.start();
        assert.equal((await d.starts())[0].processLocally, false);
        const status = await d.lastStatus();
        assert.equal(status.state, "listening");
        assert.match(status.detail, /On-device recognition is not ready for en-US/);
        assert.equal(await d.fake("fake.installCalls"), 0, "a language pack is never downloaded without being asked");
      });
    });
  }

  test("is left off, and Chrome is not asked, when the option is off", async () => {
    await withAdapter({ available: "available" }, { onDevice: false }, async (d) => {
      await d.start();
      assert.deepEqual(await d.fake("fake.availableCalls"), []);
      assert.equal((await d.starts())[0].processLocally, false);
      assert.deepEqual(await d.lastStatus(), { state: "listening", detail: "" });
    });
  });

  test("a browser without SpeechRecognition.available still listens", async () => {
    await withAdapter({}, { onDevice: true }, async (d) => {
      await d.start();
      assert.equal(await d.startOutcome(), "resolved");
      assert.equal((await d.starts())[0].processLocally, false);
    });
  });

  test("a failing availability check still listens", async () => {
    await withAdapter({ available: "reject" }, { onDevice: true }, async (d) => {
      await d.start();
      assert.equal(await d.startOutcome(), "resolved");
      assert.equal((await d.starts())[0].processLocally, false);
    });
  });

  test("capabilities() reports what Chrome answers and never installs anything", async () => {
    for (const [config, expected] of [
      [{ available: "available" }, "available"],
      [{ available: "downloadable" }, "downloadable"],
      [{ available: "downloading" }, "downloading"],
      [{ available: "unavailable" }, "unavailable"],
      [{ available: "reject" }, "unknown"],
      [{ available: "maybe" }, "unknown"],
      [{}, "unavailable"],
    ]) {
      await withAdapter(config, { lang: "fr-FR" }, async (d) => {
        const capabilities = await d.page.evaluate(() => window.adapter.capabilities());
        assert.deepEqual(capabilities, { supported: true, onDevice: expected, phrases: false }, JSON.stringify(config));
        if (config.available) {
          assert.deepEqual(await d.fake("fake.availableCalls"), [{ langs: ["fr-FR"], processLocally: true }]);
          assert.equal(await d.fake("fake.installCalls"), 0);
        }
        assert.equal(await d.fake("fake.instances.length"), 0, "asking starts no recognition");
      });
    }
  });
});

describe("chrome adapter: phrases", () => {
  test("phrases are handed to Chrome with the default boost of 5", async () => {
    await withAdapter({ phrases: true }, { phrases: ["Jev", "Noul", "TypeSafe"] }, async (d) => {
      await d.start();
      assert.deepEqual((await d.starts())[0].phrases, [
        ["Jev", 5],
        ["Noul", 5],
        ["TypeSafe", 5],
      ]);
      assert.equal((await d.page.evaluate(() => window.adapter.capabilities())).phrases, true);
    });
  });

  test("the boost is used as given between 0 and 10 and held inside that range", async () => {
    for (const [boost, expected] of [
      [0, 0],
      [7.5, 7.5],
      [10, 10],
      [11, 10],
      [-3, 0],
      [NaN, 5],
    ]) {
      await withAdapter({ phrases: true }, { phrases: ["Jev"], boost }, async (d) => {
        await d.start();
        assert.deepEqual((await d.starts())[0].phrases, [["Jev", expected]], `boost ${boost}`);
      });
    }
  });

  test("a browser without SpeechRecognitionPhrase listens without phrases", async () => {
    await withAdapter({ phrases: false }, { phrases: ["Jev", "Noul"] }, async (d) => {
      await d.start();
      assert.equal(await d.startOutcome(), "resolved");
      assert.deepEqual((await d.starts())[0].phrases, []);
      assert.equal((await d.page.evaluate(() => window.adapter.capabilities())).phrases, false);
    });
  });

  for (const broken of ["setter-throws", "constructor-throws"]) {
    test(`a browser whose phrase support is broken (${broken}) listens without phrases`, async () => {
      await withAdapter({ phrases: broken }, { phrases: ["Jev"] }, async (d) => {
        await d.start();
        assert.equal(await d.startOutcome(), "resolved");
        assert.deepEqual((await d.starts())[0].phrases, []);
        await d.result(0, [["works", true]]);
        assert.equal((await d.events()).length, 1);
      });
    });
  }

  test("an empty phrase list sets nothing", async () => {
    await withAdapter({ phrases: true }, { phrases: [] }, async (d) => {
      await d.start();
      assert.equal(await d.fake("fake.last().storedPhrases === undefined"), true);
    });
  });
});

describe("chrome adapter: stopping", () => {
  test("stop() asks Chrome to stop, reports the last words and ends in the state stopped", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.result(0, [["almost", false]]);
      await d.page.evaluate(() => {
        window.__fake.endOnStop = false;
        window.stopOutcome = "pending";
        window.adapter.stop().then(() => (window.stopOutcome = "resolved"));
      });
      assert.equal(await d.fake("fake.stops"), 1);
      assert.equal(await d.page.evaluate(() => window.stopOutcome), "pending");
      // Chrome answers stop() with a last result and then the end event.
      await d.result(0, [["almost done", true]]);
      await d.fire("end");
      assert.equal(await d.page.evaluate(() => window.stopOutcome), "resolved");
      assert.deepEqual(await d.events(), [
        { text: "almost", final: false, utterance: 1 },
        { text: "almost done", final: true, utterance: 1 },
      ]);
      assert.deepEqual(await d.lastStatus(), { state: "stopped", detail: "" });
      await d.tick(60_000);
      assert.equal(await d.startCount(), 1, "nothing restarts after stop()");
    });
  });

  test("a guess still open when the session ends is frozen as a final", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.result(0, [["heard but never confirmed", false]]);
      await d.page.evaluate(() => window.adapter.stop());
      assert.deepEqual(await d.events(), [
        { text: "heard but never confirmed", final: false, utterance: 1 },
        { text: "heard but never confirmed", final: true, utterance: 1 },
      ]);
    });
  });

  test("stop() during the pause cancels the restart", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.fire("end");
      await d.tick(100);
      await d.page.evaluate(() => window.adapter.stop());
      assert.equal((await d.lastStatus()).state, "stopped");
      await d.tick(60_000);
      assert.equal(await d.startCount(), 1);
      assert.equal(await d.fake("fake.stops"), 0, "there was no open session to stop");
    });
  });

  test("when Chrome stays silent after stop(), the session is cut off after 1.5 s", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.page.evaluate(() => {
        window.__fake.endOnStop = false;
        window.stopOutcome = "pending";
        window.adapter.stop().then(() => (window.stopOutcome = "resolved"));
      });
      await d.tick(1499);
      assert.equal(await d.fake("fake.aborts"), 0);
      assert.equal(await d.page.evaluate(() => window.stopOutcome), "pending");
      await d.tick(1);
      assert.equal(await d.fake("fake.aborts"), 1);
      assert.equal(await d.page.evaluate(() => window.stopOutcome), "resolved");
      assert.equal((await d.lastStatus()).state, "stopped");
    });
  });

  test("stop() before Chrome started listening rejects start() with a plain message", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start({ fireStart: false });
      await d.page.evaluate(() => window.adapter.stop());
      assert.equal(await d.startOutcome(), "rejected: Listening was stopped before it had started.");
      assert.equal((await d.lastStatus()).state, "stopped");
    });
  });

  test("stop() twice, and stop() without start(), do nothing harmful", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.page.evaluate(() => window.adapter.stop());
      assert.deepEqual(await d.statuses(), [], "an adapter that never started stays idle");
      await d.start();
      await d.page.evaluate(() => Promise.all([window.adapter.stop(), window.adapter.stop()]));
      await d.page.evaluate(() => window.adapter.stop());
      assert.equal(await d.fake("fake.stops"), 1);
      assert.deepEqual(
        (await d.statuses()).map((s) => s.state),
        ["starting", "listening", "stopped"],
      );
    });
  });

  test("events of a stopped session that arrive late are ignored", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.page.evaluate(() => window.adapter.stop());
      await d.result(0, [["a ghost", true]]);
      await d.fire("end");
      await d.tick(5000);
      assert.deepEqual(await d.events(), []);
      assert.equal(await d.startCount(), 1);
      assert.equal((await d.lastStatus()).state, "stopped");
    });
  });

  test("the same status is never reported twice in a row", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.fire("start");
      await d.endAndRestart(250);
      await d.endAndRestart(500);
      const statuses = await d.statuses();
      for (let i = 1; i < statuses.length; i++) assert.notDeepEqual(statuses[i], statuses[i - 1]);
      assert.deepEqual(
        statuses.map((s) => s.state),
        ["starting", "listening", "starting", "listening", "starting", "listening"],
      );
    });
  });
});

/** Make the page look hidden or shown, the way switching tabs does, and tell it so. */
function setHidden(d, hidden) {
  return d.page.evaluate((value) => {
    const state = value ? "hidden" : "visible";
    Object.defineProperty(document, "visibilityState", { get: () => state, configurable: true });
    Object.defineProperty(document, "hidden", { get: () => value, configurable: true });
    document.dispatchEvent(new Event("visibilitychange"));
  }, hidden);
}

describe("chrome adapter: what a real Chrome does", () => {
  test("a session that ends by itself after its last final restarts without losing or repeating words", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.result(0, [["we start", false]]);
      await d.result(0, [["We start.", true]]);
      // A minute later Chrome closes the session: no error, only "end".
      await d.tick(60_000);
      await d.fire("end");
      assert.equal((await d.lastStatus()).state, "starting");
      await d.tick(249);
      assert.equal(await d.startCount(), 1, "not before the 250 ms pause");
      await d.tick(1);
      assert.equal(await d.startCount(), 2);
      await d.fire("start");
      // The new session counts its results from 0 again.
      await d.result(0, [["and go on", false]]);
      await d.result(0, [["And go on.", true]]);
      assert.deepEqual(await d.events(), [
        { text: "we start", final: false, utterance: 1 },
        { text: "We start.", final: true, utterance: 1 },
        { text: "and go on", final: false, utterance: 2 },
        { text: "And go on.", final: true, utterance: 2 },
      ]);
    });
  });

  test("silence: no-speech and end every few seconds restart with the short pause each time", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      for (let round = 0; round < 4; round++) {
        await d.tick(8_000);
        await d.fire("error", { error: "no-speech" });
        await d.fire("end");
        await d.tick(250);
        await d.fire("start");
      }
      assert.equal(await d.startCount(), 5);
      assert.deepEqual(await d.lastStatus(), { state: "listening", detail: "" });
      assert.deepEqual(await d.events(), []);
    });
  });

  test("end before the error: the error still explains the restart that is waiting", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.result(0, [["half a sent", false]]);
      await d.fire("end");
      await d.fire("error", { error: "network" });
      const status = await d.lastStatus();
      assert.equal(status.state, "starting");
      assert.match(status.detail, /could not reach its speech service/);
      await d.tick(250);
      assert.equal(await d.startCount(), 2);
      await d.fire("start");
      await d.result(0, [["rest", true]]);
      assert.deepEqual(await d.events(), [
        { text: "half a sent", final: false, utterance: 1 },
        { text: "half a sent", final: true, utterance: 1 },
        { text: "rest", final: true, utterance: 2 },
      ]);
    });
  });

  test("end before a fatal error: the waiting restart is cancelled", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.fire("end");
      await d.fire("error", { error: "not-allowed" });
      await d.tick(10_000);
      assert.equal(await d.startCount(), 1);
      assert.equal((await d.lastStatus()).state, "error");
    });
  });

  test("a fatal error releases the microphone even when Chrome sends no end", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.fire("error", { error: "audio-capture" });
      await d.fire("error", { error: "language-not-supported" });
      assert.equal(await d.fake("fake.aborts"), 1);
      assert.equal(await d.fake("fake.last().active"), false);
      assert.equal((await d.lastStatus()).state, "error");
    });
  });

  test("the tab hidden: Chrome refuses the microphone, and showing the tab starts listening at once", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await d.result(0, [["before the switch", true]]);
      await setHidden(d, true);
      await d.fire("error", { error: "not-allowed" });
      await d.fire("end");
      const waiting = await d.lastStatus();
      assert.equal(waiting.state, "starting", "a hidden tab is not a permission problem");
      assert.match(waiting.detail, /tab is shown/);
      await d.tick(30_000);
      assert.equal(await d.startCount(), 1, "no session is started while the tab is hidden");
      await setHidden(d, false);
      assert.equal(await d.startCount(), 2, "showing the tab starts the session without a pause");
      await d.fire("start");
      await d.result(0, [["after the switch", true]]);
      assert.deepEqual(
        (await d.events()).map((e) => [e.text, e.utterance]),
        [
          ["before the switch", 1],
          ["after the switch", 2],
        ],
      );
      assert.deepEqual(await d.lastStatus(), { state: "listening", detail: "" });
    });
  });

  test("the tab hidden while Chrome keeps listening changes nothing", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await setHidden(d, true);
      await d.result(0, [["still heard", true]]);
      await d.fire("end");
      await d.tick(250);
      assert.equal(await d.startCount(), 2, "an ordinary end restarts as usual, hidden or not");
      await setHidden(d, false);
      assert.equal(await d.startCount(), 2, "showing the tab does not open a second session");
      assert.equal((await d.events()).length, 1);
    });
  });

  test('"not-allowed" in a hidden tab before Chrome ever listened is still a permission problem', async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start({ fireStart: false });
      await setHidden(d, true);
      await d.fire("error", { error: "not-allowed" });
      await d.fire("end");
      assert.equal((await d.lastStatus()).state, "error");
      assert.match(await d.startOutcome(), /^rejected: .*microphone/);
    });
  });

  test("stop() while the session waits for the tab ends listening, and showing the tab starts nothing", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start();
      await setHidden(d, true);
      await d.fire("error", { error: "not-allowed" });
      await d.fire("end");
      await d.page.evaluate(() => window.adapter.stop());
      await setHidden(d, false);
      await d.tick(5_000);
      assert.equal(await d.startCount(), 1);
      assert.deepEqual(await d.lastStatus(), { state: "stopped", detail: "" });
    });
  });

  test("start() called twice while Chrome is asked about on-device recognition opens one session", async () => {
    await withAdapter({ available: "available" }, { onDevice: true }, async (d) => {
      await d.page.evaluate(() => {
        window.both = "pending";
        Promise.all([window.adapter.start(), window.adapter.start()]).then(() => (window.both = "resolved"));
      });
      // Let the availability answer and the promise chain inside start() run up to recognition.start().
      for (let i = 0; i < 5; i++) await d.page.evaluate(() => new Promise((resolve) => queueMicrotask(resolve)));
      assert.equal(await d.startCount(), 1);
      await d.fire("start");
      assert.equal(await d.page.evaluate(() => window.both), "resolved");
      assert.equal(await d.startCount(), 1);
    });
  });

  test("stop() while Chrome is still starting releases everything and rejects start()", async () => {
    await withAdapter({}, {}, async (d) => {
      await d.start({ fireStart: false });
      // Real Chrome answers stop() before "start" with an "aborted" error and then "end".
      await d.page.evaluate(() => {
        window.__fake.endOnStop = false;
        window.stopped = "pending";
        window.adapter.stop().then(() => (window.stopped = "done"));
      });
      await d.fire("error", { error: "aborted" });
      await d.fire("end");
      await d.page.evaluate(() => new Promise((resolve) => queueMicrotask(resolve)));
      assert.equal(await d.page.evaluate(() => window.stopped), "done");
      assert.equal(await d.startOutcome(), "rejected: Listening was stopped before it had started.");
      assert.deepEqual(await d.lastStatus(), { state: "stopped", detail: "" });
      await d.tick(5_000);
      assert.equal(await d.startCount(), 1);
    });
  });
});

describe("index.js", () => {
  test("listEngines names both engines and what each one needs", async () => {
    await withAdapter({}, {}, async (d) => {
      const engines = await d.page.evaluate(async () => (await import("/stage/stt/index.js")).listEngines());
      assert.deepEqual(
        engines.map((e) => e.name),
        ["chrome", "whisper"],
      );
      for (const engine of engines) {
        assert.deepEqual(Object.keys(engine).sort(), ["label", "name", "needs"]);
        assert.ok(engine.label.length > 5 && engine.needs.length > 10);
      }
      assert.deepEqual(engines[1], {
        name: "whisper",
        label: "Local Whisper (WhisperLiveKit)",
        needs: "a WhisperLiveKit server started with --pcm-input",
      });
    });
  });

  test("createAdapter gives each engine by name and refuses an unknown name with a plain message", async () => {
    await withAdapter({}, {}, async (d) => {
      const outcome = await d.page.evaluate(async () => {
        const { createAdapter } = await import("/stage/stt/index.js");
        const names = [createAdapter("chrome").name, createAdapter("whisper", {}).name];
        const messages = [];
        for (const bad of ["moonshine", "", undefined, "Chrome"]) {
          try {
            createAdapter(bad, {});
            messages.push("no error");
          } catch (error) {
            messages.push(error instanceof Error ? error.message : "not an Error");
          }
        }
        return { names, messages };
      });
      assert.deepEqual(outcome.names, ["chrome", "whisper"]);
      assert.equal(
        outcome.messages[0],
        'There is no speech-to-text engine called "moonshine". Choose "chrome" or "whisper".',
      );
      for (const message of outcome.messages)
        assert.match(message, /^There is no speech-to-text engine called ".*"\. Choose "chrome" or "whisper"\.$/);
    });
  });

  test("creating an adapter asks for nothing and starts nothing", async () => {
    await withAdapter({ available: "available" }, { onDevice: true }, async (d) => {
      assert.equal(await d.fake("fake.instances.length"), 0);
      assert.deepEqual(await d.fake("fake.availableCalls"), []);
      assert.deepEqual(await d.statuses(), []);
    });
  });
});
