/**
 * Q&A mode against the real director and the real stage page: a spoken question that matches
 * prepared blocks puts a composed slide into the tray, Enter shows it, and talk mode brings back the
 * slide that was on screen. A question that matches a prepared slide jumps to it, also backwards.
 * A composed slide the presenter dismissed stays out of the tray for compose.dismiss_quiet_s, and
 * comes back after it.
 *
 * The director runs with short timers and a short quiet time from a settings file.
 * The questions come from the "qa" list of deck/rehearsal.json.
 *
 * Run from tests/e2e:  node --test real_test_qa.mjs
 */
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import {
  FAST_TIMERS,
  REHEARSAL,
  SLIDE_IDS,
  Speaker,
  closeBrowser,
  inUi,
  mergeSettings,
  openSocket,
  openStage,
  shot,
  sleep,
  stageState,
  startDirector,
  stopAll,
  uiText,
  uiVisible,
  waitHealth,
  waitSlide,
  waitState,
} from "./real_kit.mjs";

const QUIET_S = 15;
const HOLD_S = FAST_TIMERS.timers.manual_hold_s;
const SETTINGS = mergeSettings(FAST_TIMERS, { compose: { dismiss_quiet_s: QUIET_S } });

/** The audience question that expects these blocks. */
function questionFor(blocks) {
  const entry = REHEARSAL.qa.find((q) => blocks.every((b) => q.expect_blocks.includes(b)));
  assert.ok(entry, `deck/rehearsal.json has no question for the blocks ${blocks.join(", ")}.`);
  return entry.ask;
}

/** The audience question that expects this slide. */
function questionForSlide(slide) {
  const entry = REHEARSAL.qa.find((q) => q.expect_slide === slide);
  assert.ok(entry, `deck/rehearsal.json has no question for the slide ${slide}.`);
  return entry.ask;
}

/** The share of `blocks` that also are in `dismissed`. */
function shareFrom(blocks, dismissed) {
  return blocks.length === 0 ? 0 : blocks.filter((b) => dismissed.includes(b)).length / blocks.length;
}

let director;
let stage;

before(async () => {
  director = await startDirector({ settings: SETTINGS });
  stage = await openStage(director);
});

after(async () => {
  await stage?.context.close();
  await closeBrowser();
  await stopAll();
});

async function withOutput(body) {
  try {
    await body();
  } catch (error) {
    error.message += `\n${director.output()}`;
    throw error;
  }
}

/** Put the deck on `slide` with the keys, in the mode `mode`, and wait until the hold is over. */
async function startFrom(page, slide, mode) {
  if ((await stageState(page)).mode !== mode) await page.keyboard.press("q");
  await page.keyboard.press("Home");
  for (let i = 0; i < SLIDE_IDS.indexOf(slide); i += 1) await page.keyboard.press("ArrowRight");
  await waitHealth(director, (h) => h.on_screen === slide && h.mode === mode, 15000, `the director on "${slide}" in ${mode} mode`);
  await sleep(HOLD_S * 1000 + 500);
}

test("a question that matches prepared blocks offers a composed slide; Enter shows it; talk mode returns", { timeout: 120000 }, async () => {
  await withOutput(async () => {
    const { page, problems } = stage;
    await startFrom(page, "why", "talk");
    await page.keyboard.press("q");
    assert.equal((await stageState(page)).mode, "qa");
    await waitHealth(director, (h) => h.mode === "qa", 10000, "the director in Q&A mode");
    assert.equal(await uiText(page, ".pill.mode"), "Q&A");

    const mouth = await openSocket(director);
    const speaker = new Speaker(mouth);
    const asked = Date.now();
    try {
      speaker.loop([questionFor(["calibration", "stability"])]);
      await waitState(page, (s) => s.offer !== null, 45000, "a composed slide in the tray");
    } finally {
      await speaker.stop();
      mouth.close();
    }
    const offerAfter = (Date.now() - asked) / 1000;
    const state = await stageState(page);
    assert.ok(state.offer.blocks.length >= 2, `The offer has ${state.offer.blocks.length} blocks.`);
    assert.ok(state.offer.title.length > 0);
    // The tray shows it, with its headline and what to do.
    const cell = await inUi(page, (root) => {
      const c = root.querySelector('.cell[data-slide="composed"]');
      return c && !c.hidden ? { headline: c.querySelector(".headline").textContent, hint: c.querySelector(".hint").textContent } : null;
    });
    assert.ok(cell, "The tray shows no composed entry.");
    assert.equal(cell.headline, state.offer.title);
    await shot(page, "real-tray-offer");

    await page.keyboard.press("Enter");
    await waitSlide(page, "composed", 5000);
    const shown = await page.evaluate(() => {
      const section = document.querySelector("#jv-slides > section.jv-on");
      return { id: section?.id, text: section?.textContent ?? "", width: section?.getBoundingClientRect().width ?? 0 };
    });
    assert.equal(shown.id, "composed");
    assert.ok(shown.width > 0);
    assert.match(shown.text, /Composed from prepared blocks/);
    assert.match(shown.text, new RegExp(state.offer.title.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
    await waitHealth(director, (h) => h.on_screen === "composed", 10000, "the director to show the composed slide");
    assert.equal(await uiVisible(page, ".pill.sim"), true);
    await sleep(800);
    await shot(page, "real-composed-slide");

    await page.keyboard.press("q");
    await waitSlide(page, "why", 5000);
    await waitHealth(director, (h) => h.on_screen === "why" && h.mode === "talk", 10000, "the director back on why in talk mode");
    assert.equal(await page.evaluate(() => document.getElementById("composed")), null, "The composed slide is still in the page.");
    assert.ok(offerAfter < 45, `The offer took ${offerAfter} s.`);
    problems.assertNone("the stage page");
  });
});

test("a question that matches a prepared slide jumps there in Q&A mode, also backwards", { timeout: 120000 }, async () => {
  await withOutput(async () => {
    const { page, problems } = stage;
    await startFrom(page, "wrap", "qa");
    const mouth = await openSocket(director);
    mouth.mark();
    const speaker = new Speaker(mouth);
    try {
      speaker.loop([questionForSlide("ex-security")]);
      await waitSlide(page, "ex-security", 45000);
    } finally {
      await speaker.stop();
      mouth.close();
    }
    const show = mouth.messages.find((m) => m.type === "show" && m.slide === "ex-security");
    assert.ok(show, "The director sent no show for ex-security.");
    assert.equal(show.cause, "rule");
    assert.equal(show.rule, "other_started");
    assert.ok(SLIDE_IDS.indexOf("ex-security") < SLIDE_IDS.indexOf("wrap"));
    assert.equal((await director.health()).on_screen, "ex-security");
    problems.assertNone("the stage page");
  });
});

test("a dismissed composed slide stays out of the tray for the quiet time and comes back after it", { timeout: 150000 }, async () => {
  await withOutput(async () => {
    const { page, problems } = stage;
    await startFrom(page, "cover", "qa");
    const mouth = await openSocket(director);
    mouth.mark();
    const speaker = new Speaker(mouth);
    try {
      speaker.loop([questionFor(["sdk", "find-decision"])]);
      const first = await waitState(page, (s) => s.offer !== null, 45000, "a composed slide in the tray");
      const dismissed = first.offer.blocks;
      await page.keyboard.press("Escape");
      const dismissedAt = Date.now();
      assert.equal((await stageState(page)).offer, null, "Escape did not take the offer out of the tray.");

      // Keep asking. Within the quiet time no offer like the dismissed one may come back.
      const back = await waitState(
        page,
        (s) => s.offer !== null && shareFrom(s.offer.blocks, dismissed) >= 0.5,
        (QUIET_S + 25) * 1000,
        "the dismissed composed slide to come back after the quiet time",
      );
      const awayS = (Date.now() - dismissedAt) / 1000;
      const offers = mouth.messages.filter((m) => m.type === "composed" && m.offer && m.at > dismissedAt + 300);
      const early = offers.filter((m) => m.at < dismissedAt + (QUIET_S - 0.5) * 1000 && shareFrom(m.offer.blocks, dismissed) >= 0.5);
      assert.deepEqual(early.map((m) => m.offer.blocks), [], "An offer like the dismissed one came back within the quiet time.");
      assert.ok(awayS >= QUIET_S - 0.5, `It came back after ${awayS.toFixed(1)} s, before the quiet time of ${QUIET_S} s.`);
      // The blocks kept matching during the quiet time: without the rule the offer would have been back.
      const quietTicks = mouth.messages.filter((m) => m.type === "tick" && m.answers && m.at > dismissedAt && m.at < dismissedAt + QUIET_S * 1000);
      assert.ok(quietTicks.length >= 5, `Only ${quietTicks.length} ticks during the quiet time.`);
      const matching = quietTicks.filter((t) => dismissed.every((b) => (t.answers.blocks.find((r) => r.block === b)?.p ?? 0) >= 0.7));
      assert.ok(matching.length >= 3, `The dismissed blocks matched on only ${matching.length} ticks of the quiet time.`);
      assert.ok(shareFrom(back.offer.blocks, dismissed) >= 0.5);
    } finally {
      await speaker.stop();
      mouth.close();
    }
    problems.assertNone("the stage page");
  });
});
