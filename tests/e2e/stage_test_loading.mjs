/**
 * The stage page while its deck is still loading: what the director says in that time must be on
 * screen once the slides are drawn. A rule can fire in that moment, and a page that is opened while
 * a composed slide is up gets that slide in a show right after the hello.
 *
 * Run from the repository root:  node --test tests/e2e/stage_test_*.mjs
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

/** Let the deck through and wait until the page has drawn it. */
async function finishLoading(page, mock) {
  mock.releaseDeck();
  await page.waitForFunction(() => window.__stage.state.ready === true, null, { timeout: 10000 });
}

/** The id of the section that is on screen, read from the page itself and not from its state. */
function sectionOnScreen(page) {
  return page.evaluate(() => {
    const shown = [...document.querySelectorAll("#jv-slides > section")].filter((section) => getComputedStyle(section).display !== "none");
    return shown.map((section) => section.id);
  });
}

const HELD = { holdDeck: true, ready: false };

test("a slide that a rule shows while the deck loads is on screen once the deck is drawn", async () => {
  await withStage(browser, HELD, async (page, mock) => {
    assert.equal(await stateOf(page, "ready"), false);
    assert.equal(await stateOf(page, "slide"), "");
    mock.send(f.show_hook);
    mock.send(f.tick_advance);
    await settle(page, mock);
    assert.equal(await stateOf(page, "ready"), false, "the deck is still held back");
    assert.deepEqual(await stateOf(page, "pendingShow"), { slide: "hook", html: "", cause: "rule" });

    await finishLoading(page, mock);
    assert.equal(await stateOf(page, "slide"), "hook", "the director is on hook, so the page is too");
    assert.deepEqual(await sectionOnScreen(page), ["hook"]);
    assert.equal(await stateOf(page, "deckSlide"), "hook");
    assert.equal(await stateOf(page, "shownBy"), "rule");
    assert.equal(await stateOf(page, "pendingShow"), null);
    // The keys move from there, and the director hears the right slide.
    await page.keyboard.press("ArrowRight");
    const key = await mock.waitFor((message) => message.type === "key");
    assert.deepEqual({ action: key.action, slide: key.slide }, { action: "next", slide: "why" });
  });
});

test("of several shows that arrive while the deck loads, the last one counts", async () => {
  await withStage(browser, HELD, async (page, mock) => {
    mock.send(f.show_hook);
    mock.send(f.show_why);
    await settle(page, mock);
    await finishLoading(page, mock);
    assert.equal(await stateOf(page, "slide"), "why");
    assert.deepEqual(await sectionOnScreen(page), ["why"]);
  });
});

test("without a show while the deck loads, the slide from the hello is on screen", async () => {
  await withStage(browser, { ...HELD, greet: [f.hello_on_map, f.composed_none, f.status_ok] }, async (page, mock) => {
    await settle(page, mock);
    assert.equal(await stateOf(page, "pendingShow"), null);
    await finishLoading(page, mock);
    assert.equal(await stateOf(page, "slide"), "map");
    assert.equal(await stateOf(page, "shownBy"), "load");
  });
});

test("a show for a slide the deck does not have, while the deck loads, leaves the slide from the hello", async () => {
  await withStage(browser, { ...HELD, greet: [f.hello_on_map, f.show_map, f.composed_none, f.status_ok] }, async (page, mock) => {
    mock.send({ ...f.show_hook, slide: "no-such-slide" });
    await settle(page, mock);
    await finishLoading(page, mock);
    assert.equal(await stateOf(page, "slide"), "map");
    assert.deepEqual(await sectionOnScreen(page), ["map"]);
  });
});

test("a page that is opened while a composed slide is up draws it over its deck slide, and the keys move from there", async () => {
  const hello = { ...f.hello, mode: "qa", on_screen: "composed", deck_slide: "why" };
  const sync = { ...f.show_composed, cause: "sync" };
  for (const held of [true, false]) {
    const options = held ? { ...HELD, greet: [hello, sync, f.composed_none, f.status_ok] } : { greet: [hello, sync, f.composed_none, f.status_ok] };
    await withStage(browser, options, async (page, mock) => {
      await settle(page, mock);
      if (held) {
        assert.equal((await stateOf(page, "pendingShow")).slide, "composed");
        await finishLoading(page, mock);
      }
      assert.equal(await stateOf(page, "slide"), "composed", `deck held back: ${held}`);
      assert.deepEqual(await sectionOnScreen(page), ["composed"]);
      assert.equal(await stateOf(page, "deckSlide"), "why", "the deck slide under the composed one comes from the hello");
      assert.equal(await stateOf(page, "shownBy"), "sync");
      assert.match(await page.evaluate(() => document.querySelector("#jv-slides > section#composed").textContent), /\S/);

      await page.keyboard.press("ArrowRight");
      const key = await mock.waitFor((message) => message.type === "key");
      assert.deepEqual({ action: key.action, slide: key.slide }, { action: "next", slide: "you" }, "next from the slide under it");
      await page.waitForFunction(() => window.__stage.state.slide === "you");
      assert.deepEqual(await sectionOnScreen(page), ["you"]);
    });
  }
});

test("a director from before this change names no deck slide, and the composed slide is still drawn", async () => {
  const hello = { ...f.hello, mode: "qa", on_screen: "composed" };
  delete hello.deck_slide;
  const sync = { ...f.show_composed, cause: "sync" };
  await withStage(browser, { ...HELD, greet: [hello, sync, f.composed_none, f.status_ok] }, async (page, mock) => {
    await settle(page, mock);
    await finishLoading(page, mock);
    assert.equal(await stateOf(page, "slide"), "composed");
    assert.equal(await stateOf(page, "deckSlide"), "cover", "with nothing said, the first slide is under it");
  });
});

test("a new hello takes the place of a show that was waiting for the deck", async () => {
  // Chrome itself logs the dropped connection. That is the scenario, not a fault of the page.
  await withStage(browser, { ...HELD, expected: /^console error: WebSocket connection to '[^']+' failed/ }, async (page, mock) => {
    mock.send(f.show_hook);
    await settle(page, mock);
    assert.equal((await stateOf(page, "pendingShow")).slide, "hook");

    // The director is started again while the deck still loads. Its hello says "map" and no show follows.
    mock.greet = [{ ...f.hello_on_map, instance: "run-two" }, f.composed_none, f.status_ok];
    const hellos = mock.hellos;
    mock.drop();
    await page.waitForFunction(() => window.__stage.state.connected === false, null, { timeout: 4000 });
    assert.equal(await stateOf(page, "pendingShow"), null, "what the lost connection said is not kept");
    await page.waitForFunction(() => window.__stage.state.synced === true, null, { timeout: 8000 });
    assert.equal(mock.hellos, hellos + 1);
    await settle(page, mock);
    assert.equal(await stateOf(page, "pendingShow"), null);

    await finishLoading(page, mock);
    assert.equal(await stateOf(page, "slide"), "map", "the page follows the director that is there now");
  });
});

test("a ready page that reconnects while a composed slide is up keeps it on screen and takes the deck slide under it", async () => {
  await withStage(browser, { expected: /^console error: WebSocket connection to '[^']+' failed/ }, async (page, mock) => {
    mock.send(f.show_why);
    mock.send({ ...f.show_composed });
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "composed");
    assert.equal(await stateOf(page, "deckSlide"), "why");
    const shows = await stateOf(page, "shows");

    // The same director, still on its composed slide. Another page moved the deck slide under it meanwhile.
    mock.greet = [{ ...f.hello, mode: "qa", on_screen: "composed", deck_slide: "map" }, { ...f.show_composed, cause: "sync" }, f.composed_none, f.status_ok];
    mock.drop();
    await page.waitForFunction(() => window.__stage.state.connected === false, null, { timeout: 4000 });
    await page.waitForFunction(() => window.__stage.state.synced === true, null, { timeout: 8000 });
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "composed");
    assert.deepEqual(await sectionOnScreen(page), ["composed"]);
    assert.equal(await stateOf(page, "deckSlide"), "map");
    assert.equal(await stateOf(page, "shows"), shows, "the same composed slide was not taken down and drawn again");
  });
});
