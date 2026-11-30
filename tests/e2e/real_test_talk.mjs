/**
 * The real director and the real stage page, together, in talk mode with the default settings.
 *
 * The director runs as a subprocess with the simulated client (word matching, no key, no network)
 * and the page has to say so. The main test speaks the first three parts of deck/rehearsal.json at
 * speaking pace, the way a recognizer delivers speech, and the deck has to follow by rule from the
 * cover to the hook to "why", in real time.
 *
 * Run from tests/e2e:  node --test real_test_talk.mjs
 */
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import {
  SLIDE_IDS,
  Speaker,
  closeBrowser,
  inUi,
  openSocket,
  openStage,
  partOf,
  shot,
  sleep,
  stageState,
  startDirector,
  stopAll,
  trackSlides,
  uiText,
  uiVisible,
  waitSlide,
  waitTick,
} from "./real_kit.mjs";

const SIM_TEXT = "Simulated answers, not Jev";

let director;
let stage;

before(async () => {
  director = await startDirector();
  stage = await openStage(director);
});

after(async () => {
  await stage?.context.close();
  await closeBrowser();
  await stopAll();
});

/** Fail with the director's output attached, so a failure here can be read without running it again. */
async function withOutput(body) {
  try {
    await body();
  } catch (error) {
    error.message += `\n${director.output()}`;
    throw error;
  }
}

test("the page loads the real 40 slides, shows the first one and says the answers are simulated", async () => {
  await withOutput(async () => {
    const { page, problems } = stage;
    const state = await stageState(page);
    assert.equal(state.slides.length, 40);
    assert.deepEqual(state.slides, SLIDE_IDS);
    assert.equal(state.slide, "cover");
    assert.equal(state.jev, "simulated");
    const drawn = await page.evaluate(() => {
      const on = document.querySelectorAll("#jv-slides > section.jv-on");
      const box = on[0]?.getBoundingClientRect();
      return { count: on.length, id: on[0]?.id, width: box?.width ?? 0 };
    });
    assert.deepEqual({ count: drawn.count, id: drawn.id }, { count: 1, id: "cover" });
    assert.ok(drawn.width > 0, "The cover is not drawn.");
    assert.equal(await uiVisible(page, ".pill.sim"), true, "The simulated badge is not visible.");
    assert.equal(await uiText(page, ".pill.sim"), SIM_TEXT);
    assert.equal(await uiVisible(page, ".pill.offline"), false);

    const health = await director.health();
    assert.equal(health.jev, "simulated");
    assert.equal(health.model, "simulated");
    assert.equal(health.on_screen, "cover");
    assert.equal(health.mode, "talk");
    assert.equal(health.paused, false);
    assert.ok(health.pages >= 1, `The director counts ${health.pages} pages.`);

    // Let the cover's entrance animation finish before the picture.
    await sleep(1500);
    await shot(page, "real-first-slide");
    problems.assertNone("the stage page");
  });
});

test("speaking the run-through at speaking pace moves the deck from the cover to the hook to why, by rule", { timeout: 300000 }, async () => {
  await withOutput(async () => {
    const { page, problems } = stage;
    const seen = await trackSlides(page);
    const mouth = await openSocket(director);
    const speaker = new Speaker(mouth); // two words every 0.8 s: 150 words a minute
    const ticksBefore = (await stageState(page)).ticks;
    let tickShot = false;
    try {
      for (const part of ["cover", "hook", "why"]) {
        await speaker.say(partOf(part), async () => {
          if (!tickShot && (await stageState(page)).slide === "hook") {
            // A tick on the hook, with numbers, for the picture. Taken while the speech flows.
            const s = await stageState(page);
            if (s.tick && s.tick.on_screen === "hook" && s.tick.answers) {
              tickShot = true;
              await shot(page, "real-tick-numbers");
            }
          }
          return part === "why" && (await stageState(page)).slide === "why";
        });
      }
    } finally {
      mouth.close();
    }

    // Ticks arrived, and the overlay shows the words heard, the numbers and the rule.
    const state = await waitTick(page, ticksBefore);
    assert.ok(state.ticks - ticksBefore >= 10, `Only ${state.ticks - ticksBefore} ticks reached the page.`);
    assert.equal(state.tick.simulated, true);
    const heard = await uiText(page, ".heard .words");
    assert.notEqual(heard, "Nothing heard yet.");
    assert.ok(heard.trim().split(/\s+/).length >= 4, `The overlay shows too little of what was heard: "${heard}"`);
    const numbers = await inUi(page, (root) => [...root.querySelectorAll(".bar .num")].map((n) => n.textContent));
    assert.ok(numbers.length >= 2, "The overlay shows no bars.");
    assert.ok(numbers.some((n) => /\d/.test(n)), `No number in the bars: ${JSON.stringify(numbers)}`);
    const decision = await uiText(page, ".decision .text");
    const rules = state.hello.rules.map((r) => r.id);
    assert.ok(rules.some((rule) => decision.startsWith(`${rule}:`)), `The decision line names no rule: "${decision}"`);
    assert.equal(await uiVisible(page, ".pill.sim"), true);

    // The deck followed: on the page, in its state and in the director.
    const shows = mouth.messages.filter((m) => m.type === "show" && m.cause !== "sync");
    const path = shows.map((m) => `${m.slide} (${m.cause}${m.rule ? `, ${m.rule}` : ""})`);
    assert.deepEqual(
      shows.map((m) => m.slide),
      ["hook", "why"],
      `The director showed: ${path.join(" -> ") || "nothing"}. Last tick: ${JSON.stringify(state.tick?.decision)}`,
    );
    for (const message of shows) {
      assert.equal(message.cause, "rule", `The change to ${message.slide} was not caused by a rule: ${JSON.stringify(message)}`);
      assert.ok(rules.includes(message.rule), `Unknown rule ${JSON.stringify(message.rule)}`);
      assert.ok(message.reason.length > 10, `The change to ${message.slide} gives no reason.`);
    }
    await waitSlide(page, "why", 5000);
    assert.equal((await stageState(page)).slide, "why");
    assert.equal(await page.evaluate(() => document.querySelector("#jv-slides > section.jv-on")?.id), "why");
    assert.equal((await director.health()).on_screen, "why");
    assert.deepEqual(await seen(), ["cover", "hook", "why"], "The page showed other slides on the way.");
    assert.ok(tickShot, "No tick on the hook was seen for the picture.");
    problems.assertNone("the stage page");
  });
});

test("with the overlay and the tray off only the slide is visible; either one brings the simulated badge back", async () => {
  await withOutput(async () => {
    const { page, problems } = stage;
    const drawnUi = () =>
      inUi(page, (root) => {
        const visible = (el) => {
          for (let node = el; node && node !== root; node = node.parentNode) if (node.hidden) return false;
          const style = getComputedStyle(el);
          const box = el.getBoundingClientRect();
          return style.display !== "none" && style.visibility !== "hidden" && box.width > 0 && box.height > 0;
        };
        return [...root.querySelectorAll("*")].filter((el) => visible(el) && el.tagName !== "SLOT" && el.tagName !== "STYLE").map((el) => `${el.tagName}.${el.className}`);
      });
    const minis = () =>
      page.evaluate(() =>
        [...document.querySelectorAll("#jv-ui > .jv-mini")].filter((el) => {
          const box = el.getBoundingClientRect();
          return box.width > 0 && box.height > 0;
        }).length,
      );
    assert.ok((await drawnUi()).length > 0, "The overlay should be drawn at first.");

    await page.keyboard.press("o");
    await page.keyboard.press("t");
    let state = await stageState(page);
    assert.deepEqual({ overlay: state.overlay, tray: state.tray }, { overlay: false, tray: false });
    assert.deepEqual(await drawnUi(), [], "Something of the interface is still drawn over the slide.");
    assert.equal(await minis(), 0, "A tray copy is still drawn.");
    assert.equal(await uiVisible(page, ".pill.sim"), false);
    await shot(page, "real-bare-slide");

    await page.keyboard.press("o");
    assert.equal(await uiVisible(page, ".pill.sim"), true, "The badge is missing with the overlay on.");
    await page.keyboard.press("o");
    await page.keyboard.press("t");
    state = await stageState(page);
    assert.deepEqual({ overlay: state.overlay, tray: state.tray }, { overlay: false, tray: true });
    assert.equal(await uiVisible(page, ".pill.sim"), true, "The badge is missing with the tray on.");
    await page.keyboard.press("o");
    assert.equal(await uiVisible(page, ".pill.sim"), true);
    problems.assertNone("the stage page");
  });
});
