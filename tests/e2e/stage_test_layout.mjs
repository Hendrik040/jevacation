/**
 * Where the page's own interface sits, and the simulated badge in every state.
 *
 * With everything on, the overlay band, the bottom band and the badges must leave the headline and
 * the main content of every slide readable, at 1280 by 720 and at 1920 by 1080. With the overlay
 * and the tray off (keys o and t) nothing at all may cover the slide. And whenever numbers are on
 * screen while the director reports simulated answers, something visible says they are simulated.
 *
 * Run from the repository root:  node --test tests/e2e/stage_test_layout.mjs
 */
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import { fixtures, loadChromium, settle, shot, stateOf, withStage } from "./stage_mock.mjs";

const f = fixtures();
const IDS = f.hello.slides.map((slide) => slide.id);
let browser;

before(async () => {
  browser = await (await loadChromium()).launch();
});
after(async () => {
  await browser?.close();
});

/** Put the slide `id` on screen with the keys and let its entrance animations finish. */
function goTo(page, id) {
  return page.evaluate((target) => {
    const stage = window.__stage;
    stage.press("Home");
    for (let i = 0; i < 40 && stage.state.slide !== target; i += 1) stage.press("ArrowRight");
    // A looping animation has no end to jump to: finish() throws on it. The dots of the security slides loop.
    for (const animation of document.getElementById(target).getAnimations({ subtree: true })) {
      if (Number.isFinite(animation.effect.getComputedTiming().endTime)) animation.finish();
    }
    return stage.state.slide;
  }, id);
}

/**
 * The boxes of the slide's main content (every element with its own text, and every image), and
 * the boxes of the interface that are drawn over it. Speaker notes, the footer line and decorative
 * images are not main content.
 */
function measure(page) {
  return page.evaluate(() => {
    const visible = (el) => {
      const style = getComputedStyle(el);
      const r = el.getBoundingClientRect();
      return style.display !== "none" && style.visibility !== "hidden" && r.width > 0 && r.height > 0;
    };
    const box = (el, name) => {
      const r = el.getBoundingClientRect();
      return { name, left: r.left, top: r.top, right: r.right, bottom: r.bottom };
    };
    const section = document.querySelector("#jv-slides > section.jv-on");
    const content = [];
    for (const el of section.querySelectorAll("*")) {
      if (el.closest("aside, .foot") || !visible(el)) continue;
      const ownText = [...el.childNodes].some((n) => n.nodeType === Node.TEXT_NODE && n.textContent.trim());
      // An image with an empty alt text is decoration (the backgrounds of the cover and the last slide).
      const picture = el.tagName === "IMG" && el.getAttribute("alt") !== "";
      if (ownText || picture) content.push(box(el, `${el.tagName.toLowerCase()}.${el.className}: ${el.textContent.trim().slice(0, 30)}`));
    }
    const root = document.getElementById("jv-ui").shadowRoot;
    const ui = [];
    for (const el of root.querySelectorAll(".top, .pill, button.listen, .bottom")) if (visible(el)) ui.push(box(el, el.className));
    const headline = section.querySelector("h1, h2");
    const foot = section.querySelector(".foot");
    return {
      content,
      ui,
      headline: headline ? box(headline, "headline") : null,
      foot: foot && visible(foot) ? [...foot.querySelectorAll("*")].filter((el) => el.textContent.trim() && !el.children.length).map((el) => box(el, el.textContent.trim())) : [],
    };
  });
}

function overlaps(a, b) {
  return a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
}

/** True when `inner` lies wholly inside `outer`. */
function inside(inner, outer) {
  return inner.left >= outer.left && inner.right <= outer.right && inner.top >= outer.top && inner.bottom <= outer.bottom;
}

/** Every element of the interface that is drawn at all, with its size: none may be left with o and t off. */
function drawnInterface(page) {
  return page.evaluate(() => {
    const root = document.getElementById("jv-ui").shadowRoot;
    const all = [...root.querySelectorAll("*"), ...document.querySelectorAll("#jv-ui > *")];
    return all
      .filter((el) => {
        const r = el.getBoundingClientRect();
        return el.getClientRects().length > 0 && r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== "hidden";
      })
      .map((el) => `${el.tagName.toLowerCase()}.${el.className}`);
  });
}

for (const [width, height] of [
  [1280, 720],
  [1920, 1080],
]) {
  test(`at ${width} by ${height}, with everything on no slide's headline or main content is covered, and with o and t off nothing is`, async () => {
    const options = {
      width,
      height,
      greet: [f.hello_simulated, f.show_cover, f.composed_none, f.status_ok],
      // Chrome itself logs the refused reconnects at the end.
      expected: /^console error: WebSocket connection to '[^']+' failed/,
    };
    await withStage(browser, options, async (page, mock) => {
      mock.send(f.tick_advance_simulated);
      await settle(page, mock);
      const covered = [];
      for (const id of IDS) {
        assert.equal(await goTo(page, id), id);
        const { content, ui, headline, foot } = await measure(page);
        // The band's class list may carry "stale" too, after a slide key and before the next tick.
        assert.ok(ui.some((b) => b.name.split(" ")[0] === "top"), "the overlay band is drawn");
        assert.ok(ui.some((b) => b.name.split(" ")[0] === "bottom"), "the bottom band is drawn");
        if (headline) assert.ok(headline.top >= 0 && headline.bottom <= height, `${id}: the headline is inside the window`);
        for (const c of content) {
          for (const u of ui) if (overlaps(c, u)) covered.push(`${id}: ${c.name} under ${u.name}`);
        }
        // The footer line may be hidden, but whole: a line cut in half reads as a mistake.
        for (const line of foot) {
          const under = ui.filter((u) => overlaps(line, u));
          if (under.length > 0 && !under.some((u) => inside(line, u))) covered.push(`${id}: footer "${line.name}" half covered`);
        }
        if (["hook", "fanout-live", "map", "demo"].includes(id)) await shot(page, `stage-layout-${width}-${id}`);
      }
      assert.deepEqual(covered, [], "no main content may sit under the interface");

      await page.keyboard.press("o");
      await page.keyboard.press("t");
      for (const id of ["cover", "hook", "fanout-live", "wrap"]) {
        await goTo(page, id);
        assert.deepEqual(await drawnInterface(page), [], `${id}: with the overlay and the tray off nothing covers the slide`);
      }
      // Not even when the director goes away or a composed slide is offered.
      mock.send(f.composed_offer);
      mock.send(f.status_manual);
      await settle(page, mock);
      assert.deepEqual(await drawnInterface(page), []);
      await shot(page, `stage-layout-${width}-bare`);
      mock.refuse(true);
      mock.drop();
      await page.waitForFunction(() => window.__stage.state.offline === true, null, { timeout: 4000 });
      assert.deepEqual(await drawnInterface(page), []);
    });
  });
}

/**
 * What the page shows about where its numbers come from: whether numbers are visible at all, the
 * simulated badge (and whether something covers it), and the chip of the live window on the slide.
 */
function honesty(page) {
  return page.evaluate(() => {
    const root = document.getElementById("jv-ui").shadowRoot;
    const shown = (el) => Boolean(el) && el.getClientRects().length > 0 && el.getBoundingClientRect().width > 0;
    const sim = root.querySelector(".pill.sim");
    const r = sim.getBoundingClientRect();
    const over = [...root.querySelectorAll(".help, .typebox, .fatal, .bottom")].filter((el) => {
      if (!shown(el)) return false;
      const o = el.getBoundingClientRect();
      return r.left < o.right && o.left < r.right && r.top < o.bottom && o.top < r.bottom;
    });
    const section = document.querySelector("#jv-slides > section.jv-on");
    const win = section.querySelector('[data-live][data-live-source="simulated"]');
    const scores = [...root.querySelectorAll(".tray .cell:not([hidden]) .score")].filter((s) => shown(s) && /\d/.test(s.textContent));
    return {
      bars: shown(root.querySelector(".top")) && root.querySelectorAll(".bar .num").length > 0,
      scores: scores.length > 0,
      window: Boolean(win),
      badge: shown(sim) && sim.textContent === "Simulated answers, not Jev",
      covered: over.map((el) => el.className),
      chip: win ? win.querySelector(".win-bar .chip")?.textContent : null,
    };
  });
}

/** The badges that are on screen, each with its text, its box and whether its text is cut, and the same for the totals. */
function badgeRow(page) {
  return page.evaluate(() => {
    const root = document.getElementById("jv-ui").shadowRoot;
    const shown = (el) => Boolean(el) && el.getClientRects().length > 0 && el.getBoundingClientRect().width > 0;
    const read = (el) => {
      const r = el.getBoundingClientRect();
      const name = el.tagName === "BUTTON" ? "listen" : el.className.replace("pill ", "").split(" ")[0];
      return { name, text: el.textContent, left: r.left, right: r.right, cut: el.scrollWidth > el.clientWidth };
    };
    const totals = root.querySelector(".totals");
    return {
      pills: [...root.querySelectorAll(".pills > *")].filter(shown).map(read),
      totals: shown(totals) && totals.textContent ? read(totals) : null,
      band: root.querySelector(".top").getBoundingClientRect().right,
    };
  });
}

test("with many badges up, the short ones are never cut and the session totals give way instead of being covered", async () => {
  await withStage(browser, {}, async (page, mock) => {
    // A calm moment first: one badge for the mode, one for the microphone, and the whole totals line.
    mock.send(f.show_hook);
    mock.send(f.tick_stay);
    await settle(page, mock);
    let row = await badgeRow(page);
    assert.deepEqual(row.pills.map((pill) => pill.name), ["mode", "mic", "listen"]);
    assert.equal(row.totals.text, "session: 8 ticks (1 failed) · 9,630 tokens · about $0.0004");

    // An outage: Jev stopped answering, the talk is paused, a slide key was just pressed, and the microphone failed.
    const failed = "Chrome could not reach its speech service. Check the internet connection, then start listening again.";
    await page.evaluate((detail) => {
      window.__fakeStt = Object.assign(window.__fakeStt || { starts: 0, stops: 0, created: [] }, { failStart: true, failDetail: detail, failMessage: detail });
    }, failed);
    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "error", null, { timeout: 4000 });
    mock.send({ ...f.status_manual, paused: true });
    mock.send(f.tick_hold);
    await settle(page, mock);
    await page.keyboard.press("ArrowRight");
    await page.keyboard.press("ArrowLeft");
    await page.waitForFunction(() => window.__stage.state.slide === "hook");
    mock.send(f.tick_hold);
    await settle(page, mock);

    row = await badgeRow(page);
    const texts = Object.fromEntries(row.pills.map((pill) => [pill.name, pill.text]));
    assert.deepEqual(Object.keys(texts), ["mode", "paused", "manual", "hold", "mic", "listen"]);
    assert.equal(texts.mode, "Talk");
    assert.equal(texts.paused, "Paused");
    assert.equal(texts.manual, "Manual mode: use the arrow keys");
    assert.match(texts.hold, /^Keys hold changes: \d+ s$/);
    for (const pill of row.pills) {
      if (pill.name !== "mic") assert.equal(pill.cut, false, `the badge "${pill.text}" is shown whole`);
    }
    const mic = row.pills.find((pill) => pill.name === "mic");
    assert.ok(mic.right - mic.left >= 190, "the microphone badge is cut, but not to nothing");
    // The whole message of the microphone is at the bottom, where there is room for it.
    assert.match(await page.evaluate(() => document.getElementById("jv-ui").shadowRoot.querySelector(".notice").textContent), /Chrome could not reach its speech service\./);

    const end = Math.max(...row.pills.map((pill) => pill.right));
    assert.ok(row.totals, "the totals are still there, in a shorter form");
    assert.ok(row.totals.left > end, `the totals (from ${row.totals.left}) start after the last badge (to ${end})`);
    assert.ok(row.totals.right <= row.band, "the totals end inside the band");
    assert.equal(row.totals.cut, false);
    assert.match(row.totals.text, /about \$0\.0005$/);
    assert.notEqual(row.totals.text, "session: 9 ticks (1 failed) · 10,800 tokens · about $0.0005", "the long form would not fit here");

    // When the badges go, the whole line comes back.
    mock.send(f.status_ok);
    await settle(page, mock);
    await page.keyboard.press("m");
    await page.evaluate(() => { window.__fakeStt.failStart = false; });
    await page.waitForFunction(() => window.__stage.state.holdUntil < performance.now(), null, { timeout: 15000 });
    mock.send(f.tick_stay);
    await settle(page, mock);
    row = await badgeRow(page);
    assert.equal(row.totals.text, "session: 8 ticks (1 failed) · 9,630 tokens · about $0.0004");
  });
});

test("the session totals come in three forms, the longest first", async () => {
  const { totalsLines } = await import("../../stage/ui-overlay.js");
  assert.deepEqual(totalsLines({ ticks: 6480, failed: 12, input_tokens: 7931204, cost_usd: 0.3331 }), [
    "session: 6,480 ticks (12 failed) · 7,931,204 tokens · about $0.3331",
    "6,480 ticks (12 failed) · about $0.3331",
    "about $0.3331",
  ]);
  // One tick is one tick, and a cost that is only known as a bound is not "about" that bound.
  assert.deepEqual(totalsLines({ ticks: 1, failed: 0, input_tokens: 1204, cost_usd: 0.00005 }), [
    "session: 1 tick · 1,204 tokens · under $0.0001",
    "1 tick · under $0.0001",
    "under $0.0001",
  ]);
  for (const odd of [null, undefined, 3, "x", []]) assert.equal(totalsLines(odd).length, 3);
});

test("whenever numbers are on screen while the answers are simulated, something visible says so", async () => {
  // Chrome itself logs the refused reconnects at the end. They are the scenario, not a fault of the page.
  const options = {
    greet: [f.hello_simulated, f.show_cover, f.composed_none, f.status_ok],
    expected: /^console error: WebSocket connection to '[^']+' failed/,
  };
  await withStage(browser, options, async (page, mock) => {
    mock.send(f.tick_advance_simulated);
    await settle(page, mock);
    const seen = [];
    const check = async (label) => {
      const h = await honesty(page);
      const numbers = h.bars || h.scores || h.window;
      seen.push(`${label}: ${numbers ? "numbers" : "no numbers"}`);
      if (!numbers) return;
      assert.deepEqual(h.covered, [], `${label}: nothing covers the simulated badge`);
      if (h.bars || h.scores) assert.equal(h.badge, true, `${label}: the badge is visible`);
      if (h.window) assert.equal(h.chip, "simulated, not jev", `${label}: the live window says its numbers are simulated`);
    };
    const press = (key) => page.keyboard.press(key);

    for (const slide of ["cover", "hook"]) {
      await goTo(page, slide);
      for (const [overlay, tray] of [
        [true, true],
        [false, true],
        [true, false],
        [false, false],
      ]) {
        if ((await stateOf(page, "overlay")) !== overlay) await press("o");
        if ((await stateOf(page, "tray")) !== tray) await press("t");
        await check(`${slide}, overlay ${overlay}, tray ${tray}`);
      }
      await press("o");
      await press("t");
      await press("?");
      await check(`${slide}, help card open`);
      await press("?");
      await press("/");
      await check(`${slide}, typing box open`);
      await press("Escape");
    }

    mock.send(f.composed_offer);
    mock.send(f.status_manual);
    await settle(page, mock);
    await check("composed slide waiting, manual mode");
    mock.send(f.status_paused);
    await settle(page, mock);
    await check("paused");

    // The director goes away: the numbers that stay on screen are still simulated ones.
    mock.refuse(true);
    mock.drop();
    await page.waitForFunction(() => window.__stage.state.offline === true, null, { timeout: 4000 });
    await check("director offline");
    assert.ok(seen.filter((s) => s.endsWith(": numbers")).length >= 10, seen.join("\n"));
    assert.ok(seen.includes("cover, overlay false, tray false: no numbers"), "with both off on a slide without a live window nothing shows numbers");
    assert.ok(seen.includes("hook, overlay false, tray false: numbers"), "the live window on the hook slide shows numbers by itself");
  });
});
