/**
 * The presenter's key wins: a show the director decided before it heard about a slide key must
 * not move the slide away from where the key put it.
 *
 * The director answers every key with a show of cause "key" (director/loop.py, on_key) and handles
 * messages in order, so a show that arrives between a key press and that answer is out of date.
 *
 * Run from the repository root:  node --test tests/e2e/stage_test_keyack.mjs
 */
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import { fixtures, loadChromium, settle, stateOf, withStage } from "./stage_mock.mjs";

const f = fixtures();
let browser;

before(async () => {
  browser = await (await loadChromium()).launch();
});
after(async () => {
  await browser?.close();
});

/** The ids of the slides that are drawn right now. */
function visibleSlides(page) {
  return page.evaluate(() =>
    [...document.querySelectorAll("#jv-slides > section")].filter((s) => getComputedStyle(s).display !== "none").map((s) => s.id),
  );
}

test("a rule's show that arrives before the director answered a key does not move the slide", async () => {
  await withStage(browser, {}, async (page, mock) => {
    mock.holdAcks();
    await page.keyboard.press("ArrowRight");
    assert.equal(await stateOf(page, "slide"), "hook");
    await mock.waitFor((m) => m.type === "key");
    const shows = await stateOf(page, "shows");

    // Decided by a rule before the director saw the key.
    mock.send(f.show_why);
    mock.send({ ...f.show_composed, cause: "composed" });
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "hook", "the key put the hook slide up and the key wins");
    assert.deepEqual(await visibleSlides(page), ["hook"]);
    assert.equal(await stateOf(page, "shows"), shows, "nothing was redrawn");
    assert.equal(await stateOf(page, "ignoredShows"), 2);

    // The director's answer to the key arrives: it agrees, so nothing moves.
    mock.releaseAcks();
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "hook");
    assert.equal(await stateOf(page, "keysPending"), 0);
    assert.equal(await stateOf(page, "shows"), shows);

    // From now on the director's shows are obeyed again.
    mock.send(f.show_why);
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "why");
    assert.deepEqual(await visibleSlides(page), ["why"]);
  });
});

test("after several quick keys only the answer to the last one counts, so the slide never steps back", async () => {
  await withStage(browser, {}, async (page, mock) => {
    mock.holdAcks();
    for (let i = 0; i < 3; i += 1) await page.keyboard.press("ArrowRight");
    assert.equal(await stateOf(page, "slide"), "you");
    await mock.waitFor((m) => m.type === "key" && m.slide === "you");
    assert.equal(await stateOf(page, "keysPending"), 3);
    const shows = await stateOf(page, "shows");

    // Answers to the first two keys name the slides the presenter already moved past.
    mock.send(f.show_hook);
    mock.releaseAcks();
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "you");
    assert.equal(await stateOf(page, "shows"), shows, "the page did not flash back through hook and why");
    assert.equal(await stateOf(page, "keysPending"), 0);

    mock.send(f.show_map);
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "map");
  });
});

test("when the director never answers a key the page listens to it again after a few seconds", async () => {
  await withStage(browser, { ackKeys: false }, async (page, mock) => {
    await page.keyboard.press("ArrowRight");
    await mock.waitFor((m) => m.type === "key");
    mock.send(f.show_why);
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "hook", "within the wait the key still wins");

    const limit = await page.evaluate(async () => (await import("/stage/stage.js")).KEY_ACK_TIMEOUT_MS);
    assert.ok(limit >= 1000 && limit <= 5000, `a lost answer must not make the page deaf for long: ${limit} ms`);
    await page.waitForTimeout(limit + 200);
    mock.send(f.show_why);
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "why");
    assert.equal(await stateOf(page, "keysPending"), 0);
  });
});

test("keys pressed while the director is away are reported once it is back, and the page then follows the director again", async () => {
  await withStage(browser, { expected: /^console error: WebSocket connection to '[^']+' failed/ }, async (page, mock) => {
    mock.refuse(true);
    mock.drop();
    await page.waitForFunction(() => window.__stage.state.synced === false, null, { timeout: 4000 });
    await page.keyboard.press("ArrowRight");
    await page.keyboard.press("ArrowRight");
    assert.equal(await stateOf(page, "slide"), "why");
    assert.equal(await stateOf(page, "keysPending"), 0, "nothing was sent, so nothing is waited for");

    // The director never heard the two keys. Its slide after hello gives way to the presenter's.
    const from = mock.received.length;
    mock.greet = [f.hello, f.show_map, f.composed_none, f.status_ok];
    mock.refuse(false);
    await page.waitForFunction(() => window.__stage.state.synced === true, null, { timeout: 8000 });
    assert.deepEqual(await mock.waitFor((m) => m.type === "key", 4000, from), { type: "key", action: "goto", slide: "why" });
    await page.waitForFunction(() => window.__stage.state.keysPending === 0, null, { timeout: 4000 });
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "why", "the slide the keys chose stays");

    // That one report is all. The director is obeyed again from here on.
    mock.send(f.show_map);
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "map");
    assert.equal(mock.received.slice(from).filter((m) => m.type === "key").length, 1);
  });
});
