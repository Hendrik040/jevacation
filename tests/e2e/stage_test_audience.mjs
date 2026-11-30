/**
 * The audience window (the stage page opened with ?audience) in a real browser against a mock
 * director: only the slide is drawn, only the slide keys and f act, a show from the director moves
 * it, and the presenter's `a` opens it.
 *
 * Run from the repository root:  node --test tests/e2e/stage_test_audience.mjs
 */
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import { fixtures, inUi, loadChromium, settle, stateOf, withStage } from "./stage_mock.mjs";

const f = fixtures();
const IDS = f.hello.slides.map((slide) => slide.id);
let browser;

before(async () => {
  browser = await (await loadChromium()).launch();
});
after(async () => {
  await browser?.close();
});

/** Which parts of the interface are drawn. */
function drawn(page) {
  return inUi(page, (root) => {
    const shown = (selector) => {
      const node = root.querySelector(selector);
      return Boolean(node) && !node.hidden && getComputedStyle(node).display !== "none";
    };
    const pills = [...root.querySelectorAll(".pills > *")].filter((node) => !node.hidden && getComputedStyle(node).display !== "none");
    return { top: shown(".top"), bottom: shown(".bottom"), pills: pills.length, help: shown(".help"), typebox: shown(".typebox") };
  });
}

test("the audience window draws only the slide", async () => {
  await withStage(browser, { query: "?audience" }, async (page) => {
    assert.equal(await stateOf(page, "audience"), true);
    assert.deepEqual(await drawn(page), { top: false, bottom: false, pills: 0, help: false, typebox: false });
  });
});

test("the audience window ignores the keys that change the talk or open a box", async () => {
  await withStage(browser, { query: "?audience" }, async (page, mock) => {
    for (const key of ["Space", "q", "m", "/", "Enter", "c", "o", "t", "?", "a"]) await page.keyboard.press(key);
    await page.waitForTimeout(200);
    assert.deepEqual(
      mock.received.filter((message) => message.type !== "hello"),
      [],
      "nothing may reach the director",
    );
    assert.deepEqual(await drawn(page), { top: false, bottom: false, pills: 0, help: false, typebox: false });
    assert.equal(page.context().pages().length, 1, "a does not open another window here");
  });
});

test("the slide keys move the slide and are reported to the director", async () => {
  await withStage(browser, { query: "?audience" }, async (page, mock) => {
    await page.keyboard.press("PageDown");
    await page.waitForFunction((id) => window.__stage.state.slide === id, IDS[1]);
    const keys = mock.received.filter((message) => message.type === "key");
    assert.equal(keys.length, 1);
    assert.equal(keys[0].action, "next");
  });
});

test("a show from the director moves the audience window", async () => {
  await withStage(browser, { query: "?audience" }, async (page, mock) => {
    mock.send({ type: "show", slide: IDS[3], cause: "rule", rule: "test", reason: "", t: 1 });
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), IDS[3]);
  });
});

test("a on the presenter's page opens the audience window", async () => {
  await withStage(browser, {}, async (page) => {
    const opened = page.context().waitForEvent("page");
    await page.keyboard.press("a");
    const audience = await opened;
    await audience.waitForLoadState();
    assert.match(audience.url(), /\/\?audience$/);
    await audience.close();
  });
});
