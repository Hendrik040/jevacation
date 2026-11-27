/**
 * The stage page in a real browser against a mock director: the deck loads, the keys act in the
 * page and are reported, a show message switches the slide, and the typing box and the microphone
 * send transcripts.
 *
 * Run from the repository root:  node --test tests/e2e/stage_test_*.mjs
 */
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import { fixtures, inUi, loadChromium, settle, stateOf, waitUi, withStage } from "./stage_mock.mjs";
import * as overlay from "../../stage/ui-overlay.js";

const f = fixtures();
const IDS = f.hello.slides.map((slide) => slide.id);
let browser;

before(async () => {
  browser = await (await loadChromium()).launch();
});
after(async () => {
  await browser?.close();
});

/** The messages the page sent after its hello. */
function sentAfterHello(mock) {
  return mock.received.filter((message) => message.type !== "hello");
}

/** The ids of the slides that are drawn right now. */
function visibleSlides(page) {
  return page.evaluate(() =>
    [...document.querySelectorAll("#jv-slides > section")].filter((s) => getComputedStyle(s).display !== "none").map((s) => s.id),
  );
}

test("all 30 slides are in the page, in script order, and only the first is visible", async () => {
  await withStage(browser, {}, async (page, mock) => {
    assert.equal(IDS.length, 30);
    const inPage = await page.evaluate(() => [...document.querySelectorAll("#jv-slides > section")].map((s) => s.id));
    assert.deepEqual(inPage, IDS);
    assert.deepEqual(await visibleSlides(page), ["cover"]);
    assert.equal(await stateOf(page, "slide"), "cover");
    assert.deepEqual(mock.received[0], { type: "hello", page: "stage", load: await stateOf(page, "loadId") });

    const look = await page.evaluate(() => {
      const cover = document.getElementById("cover");
      const box = cover.getBoundingClientRect();
      return {
        width: box.width,
        height: box.height,
        left: box.left,
        top: box.top,
        h1: getComputedStyle(cover.querySelector("h1")).fontSize,
        notesShown: [...document.querySelectorAll("#jv-slides aside")].filter((a) => getComputedStyle(a).display !== "none").length,
        notes: document.querySelectorAll("#jv-slides aside").length,
        background: getComputedStyle(document.body).backgroundColor,
        images: [...document.querySelectorAll("#jv-slides img")].map((img) => img.getAttribute("src")),
      };
    });
    // 1920 by 1080 in a window of the same size: no scaling, no bars.
    assert.deepEqual([look.width, look.height, look.left, look.top], [1920, 1080, 0, 0]);
    assert.equal(look.h1, "168px", "the deck's stylesheet must style the slides");
    assert.ok(look.notes > 0, "the deck has speaker notes");
    assert.equal(look.notesShown, 0, "speaker notes must stay hidden");
    assert.equal(look.background, "rgb(0, 0, 0)");
    assert.ok(look.images.length > 0 && look.images.every((src) => src.startsWith("/deck/assets/")), JSON.stringify(look.images));
  });
});

test("the stage is scaled to fit and letterboxed in a window of another shape", async () => {
  await withStage(browser, { width: 1280, height: 900 }, async (page) => {
    const box = await page.evaluate(() => {
      const r = document.getElementById("cover").getBoundingClientRect();
      return [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)];
    });
    assert.deepEqual(box, [0, 90, 1280, 720]);
    await page.setViewportSize({ width: 800, height: 300 });
    await page.waitForFunction(() => Math.round(document.getElementById("cover").getBoundingClientRect().height) === 300);
    const narrow = await page.evaluate(() => {
      const r = document.getElementById("cover").getBoundingClientRect();
      return [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)];
    });
    assert.deepEqual(narrow, [133, 0, 533, 300]);
  });
});

test("the slide keys move in the page and report the slide that is now shown", async () => {
  await withStage(browser, {}, async (page, mock) => {
    const steps = [
      ["ArrowRight", "next", "hook"],
      ["PageDown", "next", "why"],
      ["ArrowLeft", "prev", "hook"],
      ["PageUp", "prev", "cover"],
      // At the first slide the key still reports, so the director knows the presenter pressed it.
      ["PageUp", "prev", "cover"],
      ["End", "last", "wrap"],
      ["ArrowRight", "next", "wrap"],
      ["Home", "first", "cover"],
    ];
    for (const [key, action, slide] of steps) {
      const from = mock.received.length;
      await page.keyboard.press(key);
      assert.equal(await stateOf(page, "slide"), slide, `after ${key}`);
      assert.deepEqual(await visibleSlides(page), [slide], `after ${key}`);
      assert.deepEqual(await mock.waitFor((m) => m.type === "key", 4000, from), { type: "key", action, slide });
    }
    assert.equal(sentAfterHello(mock).length, steps.length, "one message per key press and nothing else");

    // A key combination belongs to the browser and must not move the slide.
    await page.keyboard.press("Control+ArrowRight");
    await page.keyboard.press("Alt+End");
    assert.equal(await stateOf(page, "slide"), "cover");

    // The test hook does the same as a real key.
    const from = mock.received.length;
    assert.equal(await page.evaluate(() => window.__stage.press("ArrowRight")), true);
    assert.equal(await stateOf(page, "slide"), "hook");
    assert.deepEqual(await mock.waitFor((m) => m.type === "key", 4000, from), { type: "key", action: "next", slide: "hook" });
    assert.equal(await page.evaluate(() => window.__stage.press("z")), false, "an unknown key does nothing");
  });
});

test("show switches the slide and restarts its entrance animations; a show for the slide on screen changes nothing", async () => {
  await withStage(browser, {}, async (page, mock) => {
    const anim = () =>
      page.evaluate(() => {
        const moving = document.querySelector("#hook .in");
        const a = moving.getAnimations()[0];
        return a ? { state: a.playState, time: a.currentTime } : null;
      });
    mock.send(f.show_hook);
    await page.waitForFunction(() => window.__stage.state.slide === "hook");
    assert.deepEqual(await visibleSlides(page), ["hook"]);
    const first = await anim();
    assert.ok(first && first.state === "running" && first.time < 450, JSON.stringify(first));
    const shows = await stateOf(page, "shows");

    await page.waitForFunction(() => document.querySelector("#hook .in").getAnimations()[0]?.playState === "finished");
    mock.send(f.show_hook);
    mock.send({ ...f.show_hook, slide: "no-such-slide" });
    mock.send({ ...f.show_hook, slide: "" });
    await settle(page, mock);
    assert.equal(await stateOf(page, "shows"), shows, "the same slide and unknown slides must not redraw anything");
    assert.equal((await anim()).state, "finished", "the animation must not start again");
    assert.equal(await stateOf(page, "slide"), "hook");

    mock.send(f.show_why);
    await page.waitForFunction(() => window.__stage.state.slide === "why");
    mock.send(f.show_hook);
    await page.waitForFunction(() => window.__stage.state.slide === "hook");
    const again = await anim();
    assert.ok(again && again.state === "running" && again.time < 450, JSON.stringify(again));
    assert.equal(await stateOf(page, "shows"), shows + 2);
    assert.equal(sentAfterHello(mock).length, 0, "a show from the director is never reported back as a key");
  });
});

test("Space pauses and resumes, q switches Q&A mode on and off, and both are sent", async () => {
  await withStage(browser, {}, async (page, mock) => {
    await page.keyboard.press("Space");
    assert.deepEqual(await mock.waitFor((m) => m.type === "pause"), { type: "pause", paused: true });
    assert.equal(await stateOf(page, "paused"), true);
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.paused").hidden), false);
    await page.keyboard.press("Space");
    assert.deepEqual(await mock.waitFor((m) => m.type === "pause" && m.paused === false), { type: "pause", paused: false });
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.paused").hidden), true);

    assert.equal(await inUi(page, (root) => root.querySelector(".pill.mode").textContent), "Talk");
    await page.keyboard.press("q");
    assert.deepEqual(await mock.waitFor((m) => m.type === "mode"), { type: "mode", mode: "qa" });
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.mode").textContent), "Q&A");
    await page.keyboard.press("Q");
    assert.deepEqual(await mock.waitFor((m) => m.type === "mode" && m.mode === "talk"), { type: "mode", mode: "talk" });
    assert.equal(await stateOf(page, "mode"), "talk");
    assert.deepEqual(
      sentAfterHello(mock).map((m) => m.type),
      ["pause", "pause", "mode", "mode"],
    );
  });
});

test("o hides and shows the overlay, t the tray, ? the help card, f full screen, and none of them is sent", async () => {
  await withStage(browser, {}, async (page, mock) => {
    const hidden = (selector) => inUi(page, (root, sel) => getComputedStyle(root.querySelector(sel)).display === "none", selector);
    assert.equal(await hidden(".top"), false, "the overlay is on by default");
    assert.equal(await hidden(".tray"), false, "the tray is on by default");
    await page.keyboard.press("o");
    assert.equal(await hidden(".top"), true);
    assert.equal(await hidden(".tray"), false);
    await page.keyboard.press("t");
    assert.equal(await hidden(".tray"), true);
    await page.keyboard.press("o");
    await page.keyboard.press("t");
    assert.equal(await hidden(".top"), false);
    assert.equal(await hidden(".tray"), false);

    assert.equal(await hidden(".help"), true);
    await page.keyboard.press("?");
    assert.equal(await hidden(".help"), false);
    const help = await inUi(page, (root) => [...root.querySelectorAll(".help dt")].map((dt) => `${dt.textContent} = ${dt.nextElementSibling.textContent}`));
    assert.equal(help.length, 14);
    for (const word of ["PageDown", "PageUp", "Home / End", "Space", "q =", "o =", "t =", "Enter or c", "Escape", "x =", "m =", "/ =", "f =", "? ="]) {
      assert.ok(help.some((line) => line.includes(word)), `the help card must list ${word}`);
    }
    assert.ok(help.includes("f = Full screen on or off. Holding Escape also leaves it"), "the help card says how to leave full screen");
    assert.equal(await inUi(page, (root) => root.querySelector(".help .note")?.textContent), overlay.HELP_NOTE ?? "a note under the keys");
    await page.keyboard.press("Escape");
    assert.equal(await hidden(".help"), true, "Escape closes the help card");

    await page.evaluate(() => {
      window.__fs = [];
      document.documentElement.requestFullscreen = () => {
        window.__fs.push("enter");
        return Promise.resolve();
      };
    });
    await page.keyboard.press("f");
    assert.deepEqual(await page.evaluate(() => window.__fs), ["enter"]);

    await settle(page, mock);
    assert.deepEqual(sentAfterHello(mock), [], "these keys only change the page");
  });
});

/**
 * Replace the page's full screen calls and navigator.keyboard with spies that log, in order, what was
 * called into `window.__fs`. `enter` is "resolve" or "reject" (the browser refuses full screen),
 * `lock` is "resolve", "reject" (the browser refuses the lock) or "throw", and `keyboard` false takes
 * the Keyboard Lock API away. `window.__fsChange(element)` plays the browser entering or leaving full
 * screen by itself. Unhandled promise rejections are kept in `window.__rejections`.
 */
async function spyFullScreen(page, options = {}) {
  await page.evaluate(({ enter = "resolve", lock = "resolve", keyboard = true }) => {
    const calls = (window.__fs = []);
    window.__rejections = [];
    window.addEventListener("unhandledrejection", (event) => window.__rejections.push(String(event.reason)));
    let element = null;
    Object.defineProperty(document, "fullscreenElement", { configurable: true, get: () => element });
    window.__fsChange = (to) => {
      element = to;
      document.dispatchEvent(new Event("fullscreenchange"));
    };
    document.documentElement.requestFullscreen = () => {
      calls.push("request");
      if (enter === "reject") return Promise.reject(new TypeError("Permissions check failed"));
      window.__fsChange(document.documentElement);
      return Promise.resolve();
    };
    document.exitFullscreen = () => {
      calls.push("exit");
      window.__fsChange(null);
      return Promise.resolve();
    };
    const api = {
      lock(keys) {
        calls.push(`lock ${keys.join(",")}`);
        if (lock === "reject") return Promise.reject(new DOMException("The lock was refused.", "NotAllowedError"));
        if (lock === "throw") throw new DOMException("The lock was refused.", "InvalidStateError");
        return Promise.resolve();
      },
      unlock() {
        calls.push("unlock");
      },
    };
    Object.defineProperty(navigator, "keyboard", { configurable: true, get: () => (keyboard ? api : undefined) });
  }, options);
}

/** What the full screen spies logged, once the promises of the last key have run. */
async function fullScreenCalls(page) {
  await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 50)));
  return page.evaluate(() => window.__fs);
}

test("f takes Escape with the Keyboard Lock once full screen is on, and gives it back whenever full screen ends", async () => {
  await withStage(browser, {}, async (page, mock) => {
    await spyFullScreen(page);
    await page.keyboard.press("f");
    assert.deepEqual(await fullScreenCalls(page), ["request", "lock Escape"], "the lock is asked for after full screen was granted");
    assert.equal(await page.evaluate(() => Boolean(document.fullscreenElement)), true);

    await page.keyboard.press("f");
    assert.deepEqual(await fullScreenCalls(page), ["request", "lock Escape", "unlock", "exit", "unlock"], "f gives Escape back and leaves");

    // Full screen left by the browser, for example by holding Escape: the page gives the key back too.
    await page.keyboard.press("f");
    await page.evaluate(() => window.__fsChange(null));
    assert.deepEqual((await fullScreenCalls(page)).slice(5), ["request", "lock Escape", "unlock"]);
    assert.deepEqual(await page.evaluate(() => window.__rejections), []);
    await settle(page, mock);
    assert.deepEqual(sentAfterHello(mock), [], "full screen is the page's own business");
  });
});

for (const [name, options, expected] of [
  ["a lock the browser refuses", { lock: "reject" }, ["request", "lock Escape"]],
  ["a lock that throws at once", { lock: "throw" }, ["request", "lock Escape"]],
  ["a browser without navigator.keyboard", { keyboard: false }, ["request"]],
  ["a browser that refuses full screen", { enter: "reject" }, ["request"]],
]) {
  test(`f with ${name} breaks nothing, and x still dismisses the composed slide`, async () => {
    await withStage(browser, {}, async (page, mock) => {
      await spyFullScreen(page, options);
      await page.keyboard.press("f");
      assert.deepEqual(await fullScreenCalls(page), expected);
      assert.deepEqual(await page.evaluate(() => window.__rejections), [], "no promise is left rejected");
      mock.send(f.status_qa);
      mock.send(f.composed_offer);
      await settle(page, mock);
      await page.keyboard.press("x");
      assert.deepEqual(await mock.waitFor((m) => m.type === "dismiss_composed"), { type: "dismiss_composed" });
      assert.equal(await stateOf(page, "offer"), null);
      // Leaving again is as harmless.
      await page.keyboard.press("f");
      await page.evaluate(() => window.__fsChange(null));
      assert.deepEqual(await page.evaluate(() => window.__rejections), []);
    });
  });
}

test("x dismisses a waiting composed slide and does nothing else; in the typing box it is a letter", async () => {
  await withStage(browser, {}, async (page, mock) => {
    // Nothing waits: x does nothing and sends nothing.
    assert.equal(await page.evaluate(() => window.__stage.press("x")), false);
    await page.keyboard.press("x");
    await settle(page, mock);
    assert.deepEqual(sentAfterHello(mock), []);
    assert.equal(await stateOf(page, "slide"), "cover");

    mock.send(f.status_qa);
    mock.send(f.composed_offer);
    await settle(page, mock);
    assert.ok(await stateOf(page, "offer"));

    // In the typing box x is typed, and the offer stays.
    await page.keyboard.press("/");
    await page.keyboard.type("x marks the spot");
    assert.equal(await inUi(page, (root) => root.querySelector(".typebox input").value), "x marks the spot");
    assert.ok(await stateOf(page, "offer"), "x in the typing box must not dismiss the offer");
    await page.keyboard.press("Escape");
    assert.ok(await stateOf(page, "offer"), "Escape closed only the box");

    await page.keyboard.press("X");
    assert.deepEqual(await mock.waitFor((m) => m.type === "dismiss_composed"), { type: "dismiss_composed" });
    assert.equal(await stateOf(page, "offer"), null);
    assert.equal(await stateOf(page, "slide"), "cover", "dismissing never changes the slide");
    await page.keyboard.press("x");
    await settle(page, mock);
    assert.deepEqual(
      sentAfterHello(mock).map((m) => m.type),
      ["dismiss_composed"],
      "x sends one dismiss and nothing else",
    );
  });
});

test("the typing box sends each line as a final typed transcript, and other keys do nothing while it has focus", async () => {
  await withStage(browser, {}, async (page, mock) => {
    const boxHidden = () => inUi(page, (root) => getComputedStyle(root.querySelector(".typebox")).display === "none");
    const value = () => inUi(page, (root) => root.querySelector(".typebox input").value);
    assert.equal(await boxHidden(), true);
    await page.keyboard.press("/");
    assert.equal(await boxHidden(), false);
    assert.equal(await inUi(page, (root) => root.activeElement === root.querySelector(".typebox input")), true);
    assert.equal(await value(), "", "the slash that opened the box must not be typed into it");

    // Every one of these is a key of the page. In the box they are only letters.
    await page.keyboard.type("q o t m f c x ? / so next");
    await page.keyboard.press("ArrowRight");
    await page.keyboard.press("End");
    await page.keyboard.press("Space");
    assert.equal(await value(), "q o t m f c x ? / so next ");
    assert.equal(await stateOf(page, "slide"), "cover");
    assert.equal(await stateOf(page, "mode"), "talk");
    assert.equal(await stateOf(page, "paused"), false);
    assert.equal(await stateOf(page, "overlay"), true);
    assert.equal(await stateOf(page, "tray"), true);
    assert.equal(await stateOf(page, "help"), false);
    assert.equal(sentAfterHello(mock).length, 0);

    await page.keyboard.press("Enter");
    assert.deepEqual(await mock.waitFor((m) => m.type === "transcript"), {
      type: "transcript",
      text: "q o t m f c x ? / so next",
      final: true,
      utterance: 1,
      source: "typed",
    });
    assert.equal(await value(), "", "the box is emptied for the next line");
    assert.equal(await boxHidden(), false, "the box stays open for the next line");

    await page.keyboard.press("Enter");
    await page.keyboard.type("   ");
    await page.keyboard.press("Enter");
    await page.keyboard.type("Ünïcödé \u{1F600} and Jev");
    await page.keyboard.press("Enter");
    assert.deepEqual(await mock.waitFor((m) => m.type === "transcript" && m.utterance === 2), {
      type: "transcript",
      text: "Ünïcödé \u{1F600} and Jev",
      final: true,
      utterance: 2,
      source: "typed",
    });
    assert.equal(sentAfterHello(mock).length, 2, "an empty line sends nothing");

    await page.keyboard.type("not sent");
    await page.keyboard.press("Escape");
    assert.equal(await boxHidden(), true);
    await page.keyboard.press("q");
    assert.deepEqual(await mock.waitFor((m) => m.type === "mode"), { type: "mode", mode: "qa" });
    assert.equal(sentAfterHello(mock).filter((m) => m.type === "dismiss_composed").length, 0, "Escape only closed the box");
    await page.keyboard.press("/");
    assert.equal(await value(), "", "a closed box forgets its text");
  });
});

test("a clicker changes the slide while the typing box is open, and the box keeps its text and its focus", async () => {
  await withStage(browser, {}, async (page, mock) => {
    const value = () => inUi(page, (root) => root.querySelector(".typebox input").value);
    const focused = () => inUi(page, (root) => root.activeElement === root.querySelector(".typebox input"));
    await page.keyboard.press("/");
    await page.keyboard.type("what does it cost");
    assert.equal(await focused(), true);

    // A clicker sends PageDown and PageUp.
    await page.keyboard.press("PageDown");
    const next = await mock.waitFor((m) => m.type === "key");
    assert.deepEqual({ action: next.action, slide: next.slide }, { action: "next", slide: "hook" });
    assert.equal(await stateOf(page, "slide"), "hook");
    await page.keyboard.press("PageDown");
    await mock.waitFor((m) => m.type === "key" && m.slide === "why");
    await page.keyboard.press("PageUp");
    const back = await mock.waitFor((m) => m.type === "key" && m.action === "prev");
    assert.equal(back.slide, "hook");
    assert.equal(await stateOf(page, "slide"), "hook");

    assert.equal(await value(), "what does it cost", "the text in the box is untouched");
    assert.equal(await focused(), true, "the box keeps the focus, so the line can be finished");
    assert.equal(await stateOf(page, "typing"), true);

    // The arrow keys, Home and End stay with the text in the box.
    for (const key of ["ArrowLeft", "ArrowRight", "Home", "End"]) await page.keyboard.press(key);
    assert.equal(await stateOf(page, "slide"), "hook");
    assert.equal(sentAfterHello(mock).filter((m) => m.type === "key").length, 3);

    await page.keyboard.press("Enter");
    const typed = await mock.waitFor((m) => m.type === "transcript");
    assert.equal(typed.text, "what does it cost");
  });
});

test("say() splits a very long text into messages the director accepts and loses nothing", async () => {
  await withStage(browser, {}, async (page, mock) => {
    const words = Array.from({ length: 1800 }, (_, i) => `word${i}`).join(" ");
    assert.ok(words.length > 8000);
    const sent = await page.evaluate((text) => window.__stage.say(text), words);
    assert.ok(sent >= 3);
    await mock.waitFor((m) => m.type === "transcript" && m.utterance === sent);
    const lines = sentAfterHello(mock);
    assert.equal(lines.length, sent);
    assert.ok(lines.every((m) => m.text.length <= 4000 && m.final === true && m.source === "typed"));
    assert.deepEqual(
      lines.map((m) => m.utterance),
      lines.map((_, i) => i + 1),
    );
    assert.equal(lines.map((m) => m.text).join(" "), words);
    assert.equal(await page.evaluate(() => window.__stage.say("")), 0);
    assert.equal(await page.evaluate(() => window.__stage.say("   \n ")), 0);
    assert.equal(await page.evaluate(() => window.__stage.say(42)), 0);
    await settle(page, mock);
    assert.equal(sentAfterHello(mock).length, sent, "empty input sends nothing");
  });
});

test("clicking a tray thumbnail of a deck slide goes to it and reports a goto", async () => {
  await withStage(browser, {}, async (page, mock) => {
    const cells = await inUi(page, (root) => [...root.querySelectorAll(".tray .cell")].filter((c) => !c.hidden).map((c) => [c.dataset.slot, c.dataset.slide]));
    assert.deepEqual(cells, [
      ["current", "cover"],
      ["next", "hook"],
    ]);
    const box = await inUi(page, (root) => {
      const r = root.querySelector('.tray .cell[data-slide="hook"] .go').getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    });
    await page.mouse.click(box.x, box.y);
    assert.equal(await stateOf(page, "slide"), "hook");
    assert.deepEqual(await mock.waitFor((m) => m.type === "key"), { type: "key", action: "goto", slide: "hook" });
    // The click must not leave the keyboard on the thumbnail: Enter has its own meaning on this page.
    await page.keyboard.press("Enter");
    await page.keyboard.press("Space");
    await mock.waitFor((m) => m.type === "pause");
    assert.deepEqual(
      sentAfterHello(mock).map((m) => m.type),
      ["key", "pause"],
    );
    assert.equal(await stateOf(page, "slide"), "hook");
  });
});

test("m starts the microphone through the adapter and every event is forwarded with the adapter's name", async () => {
  await withStage(browser, {}, async (page, mock) => {
    assert.equal(await page.evaluate(() => window.__fakeStt), undefined, "nothing touches the microphone before a user action");
    assert.equal(await inUi(page, (root) => root.querySelector("button.listen").hidden), false, "a visible Start listening button");
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.mic").textContent), "Microphone off");

    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "listening");
    assert.deepEqual(await page.evaluate(() => window.__fakeStt.created), [
      { name: "chrome", options: { lang: "en-US", phrases: ["Jev", "Noul", "TypeSafe"], url: "ws://localhost:8000/asr", onDevice: false } },
    ]);
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.mic").textContent), "Listening (chrome)");
    assert.equal(await inUi(page, (root) => root.querySelector("button.listen").hidden), true);

    const emit = (event) => page.evaluate((e) => window.__fakeStt.emit(e), event);
    await emit({ text: "so the", final: false, utterance: 7 });
    await emit({ text: "so the price", final: false, utterance: 7 });
    await emit({ text: "So the price is low.", final: true, utterance: 7 });
    await emit({ text: "next", final: false, utterance: 8 });
    // Things an adapter should never send. They must be dropped, not forwarded.
    await emit({ text: 5, final: false, utterance: 9 });
    await emit({ text: "no final flag", utterance: 9 });
    await emit(null);
    await page.evaluate(() => window.__stage.say("a typed line"));
    await mock.waitFor((m) => m.source === "typed");
    assert.deepEqual(sentAfterHello(mock), [
      { type: "transcript", text: "so the", final: false, utterance: 1, source: "chrome" },
      { type: "transcript", text: "so the price", final: false, utterance: 1, source: "chrome" },
      { type: "transcript", text: "So the price is low.", final: true, utterance: 1, source: "chrome" },
      { type: "transcript", text: "next", final: false, utterance: 2, source: "chrome" },
      { type: "transcript", text: "a typed line", final: true, utterance: 3, source: "typed" },
    ]);

    const long = "x".repeat(5000) + " the end";
    await emit({ text: long, final: false, utterance: 8 });
    const clipped = await mock.waitFor((m) => m.type === "transcript" && m.text.endsWith("the end"));
    assert.equal(clipped.text.length, 4000, "an interim text longer than the director accepts keeps its newest words");
    assert.equal(clipped.utterance, 2);

    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "stopped");
    assert.equal(await page.evaluate(() => window.__fakeStt.stops), 1);
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.mic").textContent), "Microphone off");

    // The visible button does the same as the key.
    const button = await inUi(page, (root) => {
      const r = root.querySelector("button.listen").getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    });
    await page.mouse.click(button.x, button.y);
    await page.waitForFunction(() => window.__stage.state.mic.state === "listening");
    assert.equal(await page.evaluate(() => window.__fakeStt.starts), 2);
  });
});

test("the page address picks the whisper engine and its address, and a failing microphone is reported", async () => {
  await withStage(browser, { query: "?stt=whisper&whisper=ws%3A%2F%2F127.0.0.1%3A9%2Fasr" }, async (page, mock) => {
    await page.evaluate(() => {
      window.__fakeStt = { starts: 0, stops: 0, created: [], failStart: true };
    });
    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "error");
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.mic").textContent), "Microphone error: The microphone is blocked.");
    const created = await page.evaluate(() => window.__fakeStt.created);
    assert.equal(created[0].name, "whisper");
    assert.equal(created[0].options.url, "ws://127.0.0.1:9/asr");

    await page.evaluate(() => {
      window.__fakeStt.failStart = false;
    });
    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "listening");
    await page.evaluate(() => window.__fakeStt.emit({ text: "hello room", final: true, utterance: 0 }));
    assert.deepEqual(await mock.waitFor((m) => m.type === "transcript"), {
      type: "transcript",
      text: "hello room",
      final: true,
      utterance: 1,
      source: "whisper",
    });
    await waitUi(page, (root) => root.querySelector(".pill.mic").textContent === "Listening (whisper)");
  });
});
