/**
 * A page that comes back to a director: the same one after a dropped connection, or one that was
 * started again in the middle of the talk (another `instance` in its hello).
 *
 * The page follows the director's slide on the first hello of a load, and when it comes back to
 * the same director without a slide key pressed while it was away. When the director was started
 * again, or a key was pressed offline, the page keeps its deck slide, ignores the "sync" show that
 * follows the hello, and reports its slide with a goto key so the director follows the presenter.
 * Mode and pause state always come from the hello.
 *
 * Run from tests/e2e:  node --test stage_test_restart.mjs
 */
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import { fixtures, inUi, loadChromium, openStage, settle, startMock, stateOf } from "./stage_mock.mjs";

const f = fixtures();
let browser;

before(async () => {
  browser = await (await loadChromium()).launch();
});
after(async () => {
  await browser?.close();
});

/** Chrome logs every refused attempt to reconnect. That is the scenario, not a fault of the page. */
const REFUSED = /^console error: WebSocket connection to '[^']+' failed/;

/** A hello from a director that was started again: another instance, on the cover, in talk mode, running. */
const helloRestarted = { ...f.hello, instance: "run-two" };

/** Run `body(page, mock)` with one page and fail on any problem of the page but the refused reconnects. */
async function withPage(body) {
  const mock = await startMock();
  let page = null;
  try {
    page = await openStage(browser, mock);
    await trackSlides(page);
    await body(page, mock);
    assert.deepEqual(page.errors, []);
    assert.deepEqual(page.problems.filter((problem) => !REFUSED.test(problem)), []);
  } finally {
    if (page) await page.context().close();
    await mock.close();
  }
}

/** Keep, inside the page, every slide it puts on screen, polled every 10 ms, so a slide shown for a moment is seen. */
async function trackSlides(page) {
  await page.evaluate(() => {
    const seen = [window.__stage.state.slide];
    window.__seen = seen;
    setInterval(() => {
      const now = window.__stage.state.slide;
      if (now !== seen[seen.length - 1]) seen.push(now);
    }, 10);
  });
}

function seenSlides(page) {
  return page.evaluate(() => [...window.__seen]);
}

/** How many slides the page has shown so far. `seenSlides(page).slice(mark)` are the ones shown after this call. */
async function markSlides(page) {
  return (await seenSlides(page)).length;
}

/** Take the director away, run `whileAway(page)`, and let it come back with `greet`. Waits for the new hello to be taken. */
async function awayAndBack(page, mock, greet, whileAway = async () => {}) {
  mock.refuse(true);
  mock.drop();
  await page.waitForFunction(() => window.__stage.state.offline === true, null, { timeout: 4000 });
  await whileAway(page);
  const hellos = mock.hellos;
  mock.greet = greet;
  mock.refuse(false);
  await page.waitForFunction(() => window.__stage.state.synced === true, null, { timeout: 9000 });
  assert.equal(mock.hellos, hellos + 1);
  await settle(page, mock);
}

/** The messages the page sent after its last hello. */
function sentSinceHello(mock) {
  const last = mock.received.map((m) => m.type).lastIndexOf("hello");
  return mock.received.slice(last + 1);
}

/** Walk to `slide` with the arrow key, the way a presenter does, and wait for the director's answers. */
async function walkTo(page, mock, slide) {
  for (let i = 0; i < 40 && (await stateOf(page, "slide")) !== slide; i += 1) await page.keyboard.press("ArrowRight");
  await page.waitForFunction(() => window.__stage.state.keysPending === 0, null, { timeout: 4000 });
  await settle(page, mock);
}

test("the first hello of a load is obeyed: the page shows the director's slide, mode and pause state", async () => {
  const mock = await startMock({ greet: [f.hello_on_map, f.show_map, f.composed_none] });
  try {
    const page = await openStage(browser, mock);
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "map");
    assert.equal(await stateOf(page, "mode"), "qa");
    assert.equal(await stateOf(page, "paused"), true);
    assert.equal(await stateOf(page, "instance"), "run-one");
    assert.deepEqual(sentSinceHello(mock), [], "a page that just loaded reports no slide of its own");
    await page.context().close();
  } finally {
    await mock.close();
  }
});

test("back at the same director with no key pressed offline, the page follows the director as before", async () => {
  await withPage(async (page, mock) => {
    await walkTo(page, mock, "why");
    // Meanwhile the director moved on by a rule, or by the key of another page.
    await awayAndBack(page, mock, [f.hello, f.show_map, f.composed_none, f.status_ok]);
    assert.equal(await stateOf(page, "slide"), "map");
    assert.deepEqual(sentSinceHello(mock), [], "the page reports nothing: the director is right");
    assert.equal(await stateOf(page, "keptSlide"), 0);
  });
});

test("back at the same director after a key pressed offline, the page keeps its slide and the director follows", async () => {
  await withPage(async (page, mock) => {
    await walkTo(page, mock, "why");
    const mark = await markSlides(page);
    const ignored = await stateOf(page, "ignoredShows");
    // The deck goes on with "you" and "map". The director, which heard neither key, is still on the cover.
    await awayAndBack(page, mock, [f.hello, f.show_cover, f.composed_none, f.status_ok], async () => {
      await page.keyboard.press("ArrowRight");
      await page.keyboard.press("ArrowRight");
    });
    assert.deepEqual(await mock.waitFor((m) => m.type === "key", 4000, mock.received.length - 1), { type: "key", action: "goto", slide: "map" });
    await page.waitForFunction(() => window.__stage.state.keysPending === 0, null, { timeout: 4000 });
    assert.equal(await stateOf(page, "slide"), "map");
    assert.deepEqual(sentSinceHello(mock), [{ type: "key", action: "goto", slide: "map" }]);
    const seen = (await seenSlides(page)).slice(mark);
    assert.ok(!seen.includes("cover"), `the director's old slide never reached the screen, but the page showed ${JSON.stringify(seen)}`);
    assert.equal(await stateOf(page, "ignoredShows"), ignored + 1, "the sync show after the hello gave way to the page's slide");
    assert.equal(await stateOf(page, "keptSlide"), 1);

    // Once that is settled, a later drop without keys follows the director again.
    await awayAndBack(page, mock, [f.hello, f.show_cover, f.composed_none, f.status_ok]);
    assert.equal(await stateOf(page, "slide"), "cover");
    assert.deepEqual(sentSinceHello(mock), []);
    assert.equal(await stateOf(page, "keptSlide"), 1);
  });
});

test("a director that was started again does not send the projector back to the cover, and learns the page's slide", async () => {
  await withPage(async (page, mock) => {
    await walkTo(page, mock, "map");
    const mark = await markSlides(page);
    // No key while it was away. The new director is on the cover, in talk mode, and running.
    await awayAndBack(page, mock, [helloRestarted, f.show_cover, f.composed_none, f.status_ok]);
    await page.waitForFunction(() => window.__stage.state.keysPending === 0, null, { timeout: 4000 });
    assert.equal(await stateOf(page, "slide"), "map");
    assert.deepEqual(sentSinceHello(mock), [{ type: "key", action: "goto", slide: "map" }]);
    assert.deepEqual((await seenSlides(page)).slice(mark), [], "the slide on the projector never changed");
    assert.equal(await stateOf(page, "instance"), "run-two");
    assert.equal(await stateOf(page, "keptSlide"), 1);

    // The same new director after a dropped connection is not a restart any more: the page follows it.
    await awayAndBack(page, mock, [helloRestarted, f.show_why, f.composed_none, f.status_ok]);
    assert.equal(await stateOf(page, "slide"), "why");
    assert.deepEqual(sentSinceHello(mock), []);
  });
});

test("after a restart the mode and pause badges say what the new director does, not what the old one did", async () => {
  await withPage(async (page, mock) => {
    await walkTo(page, mock, "hook");
    await page.keyboard.press("q");
    await page.keyboard.press("Space");
    await mock.waitFor((m) => m.type === "pause");
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.mode").textContent), "Q&A");
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.paused").hidden), false);

    await awayAndBack(page, mock, [helloRestarted, f.show_cover, f.composed_none]);
    assert.equal(await stateOf(page, "slide"), "hook");
    assert.equal(await stateOf(page, "mode"), "talk");
    assert.equal(await stateOf(page, "paused"), false);
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.mode").textContent), "Talk");
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.paused").hidden), true);
  });
});

test("a composed slide that was up when the director was started again gives way to the deck slide under it", async () => {
  await withPage(async (page, mock) => {
    await walkTo(page, mock, "why");
    mock.send(f.status_qa);
    mock.send(f.show_composed);
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "composed");

    await awayAndBack(page, mock, [helloRestarted, f.show_cover, f.composed_none, f.status_ok]);
    await page.waitForFunction(() => window.__stage.state.keysPending === 0, null, { timeout: 4000 });
    assert.equal(await stateOf(page, "slide"), "why");
    assert.equal(await page.evaluate(() => document.getElementById("composed")), null);
    assert.deepEqual(sentSinceHello(mock), [{ type: "key", action: "goto", slide: "why" }]);
    const seen = await seenSlides(page);
    assert.deepEqual(seen.slice(seen.lastIndexOf("composed")), ["composed", "why"], "straight from the composed slide to the deck slide under it");
  });
});

test("two pages on one director do not fight: the one that comes back without keys follows, the one with an offline key leads", async () => {
  const mock = await startMock();
  const pages = [];
  try {
    const a = await openStage(browser, mock);
    const b = await openStage(browser, mock);
    pages.push(a, b);
    await trackSlides(b);
    await a.keyboard.press("ArrowRight");
    await b.waitForFunction(() => window.__stage.state.slide === "hook", null, { timeout: 4000 });

    mock.refuse(true);
    mock.drop();
    for (const page of pages) await page.waitForFunction(() => window.__stage.state.offline === true, null, { timeout: 4000 });
    // Only page A is moved while the director is away: from "hook" over "why" to "you".
    await a.keyboard.press("ArrowRight");
    await a.keyboard.press("ArrowRight");
    const from = mock.received.length;
    // The director is on "hook" until a key moves it, and it greets a page with the slide it is on at
    // that moment, as the real one does. So it does not matter which of the two pages is back first.
    mock.keySlide = "";
    mock.greet = () => {
      const slide = mock.keySlide || "hook";
      return [{ ...f.hello, on_screen: slide, deck_slide: slide }, { ...f.show_cover, slide }, f.composed_none, f.status_ok];
    };
    mock.refuse(false);
    for (const page of pages) await page.waitForFunction(() => window.__stage.state.synced === true, null, { timeout: 9000 });

    // A reports its slide; the director's answer goes to both pages, and both end on it.
    assert.deepEqual(await mock.waitFor((m) => m.type === "key", 4000, from), { type: "key", action: "goto", slide: "you" });
    for (const page of pages) await page.waitForFunction(() => window.__stage.state.slide === "you", null, { timeout: 4000 });
    const keys = mock.received.slice(from).filter((m) => m.type === "key");
    assert.equal(keys.length, 1, `only the page that was moved reports a slide: ${JSON.stringify(keys)}`);
    assert.equal(await stateOf(b, "keptSlide"), 0, "page B followed the director");
    assert.equal(await stateOf(a, "keptSlide"), 1);
    // B never pushed its old slide back: it was on hook, followed the director's hook, then A's slide.
    const seen = await seenSlides(b);
    assert.deepEqual(seen.slice(seen.indexOf("hook")), ["hook", "you"]);
    for (const page of pages) assert.deepEqual(page.errors, []);
  } finally {
    for (const page of pages) await page.context().close();
    await mock.close();
  }
});
