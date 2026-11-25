/**
 * What only the presenter does, against the real director and the real stage page: the slide keys,
 * a key that wins over speech, pause, the typed line, and the two talk-mode limits of the rules
 * (no going back, no jump of more than other_reach slides).
 *
 * The director runs with short timers from a settings file, so the tests do not wait for the six
 * seconds a slide needs on screen in a talk.
 *
 * Run from tests/e2e:  node --test real_test_presenter.mjs
 */
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import {
  FAST_TIMERS,
  SLIDE_IDS,
  Speaker,
  closeBrowser,
  openSocket,
  openStage,
  partOf,
  sleep,
  stageState,
  startDirector,
  stopAll,
  trackSlides,
  uiText,
  uiVisible,
  waitHealth,
  waitState,
  waitTick,
} from "./real_kit.mjs";

const HOLD_S = FAST_TIMERS.timers.manual_hold_s;
const REACH = 3;

let director;
let stage;

before(async () => {
  director = await startDirector({ settings: FAST_TIMERS });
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

/** Put the deck on `slide` with the keys and wait until the hold of the keys is over. */
async function startFrom(page, slide) {
  // A test that failed may have left the typing box open, which would take the keys.
  if ((await stageState(page)).typing) await page.keyboard.press("Escape");
  if ((await stageState(page)).paused) await page.keyboard.press(" ");
  await page.keyboard.press("Home");
  const target = SLIDE_IDS.indexOf(slide);
  for (let i = 0; i < target; i += 1) await page.keyboard.press("ArrowRight");
  assert.equal((await stageState(page)).slide, slide);
  await waitHealth(director, (h) => h.on_screen === slide, 15000, `the director on "${slide}"`);
  await sleep(HOLD_S * 1000 + 500);
}

test("arrow keys, Home and End change the slide at once, the director follows, and the hold is visible", async () => {
  await withOutput(async () => {
    const { page, problems } = stage;
    assert.equal((await stageState(page)).slide, "cover");

    await page.keyboard.press("ArrowRight");
    // No wait: the page moves before the director has heard of the key.
    assert.equal((await stageState(page)).slide, "hook");
    await waitHealth(director, (h) => h.on_screen === "hook", 15000, "the director to follow the key to the hook");
    assert.equal(await uiVisible(page, ".pill.hold"), true, "The hold countdown is not shown.");
    assert.match(await uiText(page, ".pill.hold"), /^Keys hold changes: \d+ s$/);

    // A tick during the hold says so, and stays on the slide the key chose.
    const mouth = await openSocket(director);
    try {
      const before = (await stageState(page)).ticks;
      await new Speaker(mouth, { stepMs: 300 }).sentence("So why should you care? Two reasons: speed and price, and both matter a lot.");
      const state = await waitTick(page, before, 15000);
      assert.equal(state.tick.decision.rule, "manual_hold", `The tick decided by ${state.tick.decision.rule}.`);
      assert.ok(state.tick.hold_s > 0 && state.tick.hold_s <= HOLD_S, `hold_s is ${state.tick.hold_s}.`);
      assert.equal(state.slide, "hook");
    } finally {
      mouth.close();
    }

    await page.keyboard.press("End");
    assert.equal((await stageState(page)).slide, "wrap");
    await waitHealth(director, (h) => h.on_screen === "wrap", 15000, "the director on the last slide");
    await page.keyboard.press("ArrowLeft");
    assert.equal((await stageState(page)).slide, "coderabbit");
    await waitHealth(director, (h) => h.on_screen === "coderabbit");
    await page.keyboard.press("Home");
    assert.equal((await stageState(page)).slide, "cover");
    await waitHealth(director, (h) => h.on_screen === "cover");
    // The hold runs out.
    await sleep(HOLD_S * 1000 + 500);
    assert.equal(await uiVisible(page, ".pill.hold"), false, "The hold countdown is still shown after the hold.");
    problems.assertNone("the stage page");
  });
});

test("a key pressed while speech is flowing wins: the slide it chose stays", { timeout: 120000 }, async () => {
  await withOutput(async () => {
    const { page, problems } = stage;
    await startFrom(page, "cover");
    const mouth = await openSocket(director);
    const speaker = new Speaker(mouth, { stepMs: 400 });
    try {
      // The hook's lines make the next slide win on the cover; wait until a rule change is on its way.
      speaker.loop(partOf("hook"));
      await waitState(
        page,
        (s) => s.tick && s.tick.on_screen === "cover" && (s.tick.answers?.started || []).some((r) => r.slide === "hook" && r.ticks >= 1),
        40000,
        "a tick on the cover that counts the hook as started",
      );
      await page.keyboard.press("ArrowRight");
      await page.keyboard.press("ArrowRight");
      assert.equal((await stageState(page)).slide, "why");
      const seen = await trackSlides(page);
      // Within the hold nothing may move the slide away from where the key put it.
      await sleep((HOLD_S - 0.5) * 1000);
      assert.deepEqual(await seen(), ["why"], "The slide moved away from the one the key chose.");
      assert.equal((await director.health()).on_screen, "why");
    } finally {
      await speaker.stop();
      mouth.close();
    }
    // The director never sent the page back to the cover or the hook after the key.
    const after = mouth.messages.filter((m) => m.type === "show");
    const lastKey = after.map((m) => m.cause).lastIndexOf("key");
    assert.ok(lastKey >= 0, "The director did not answer the keys.");
    for (const message of after.slice(lastKey + 1)) {
      assert.notEqual(SLIDE_IDS.indexOf(message.slide) < SLIDE_IDS.indexOf("why"), true, `The director went back to ${message.slide}.`);
    }
    problems.assertNone("the stage page");
  });
});

test("Space pauses the director: speech leads to no ticks; Space again resumes it", { timeout: 120000 }, async () => {
  await withOutput(async () => {
    const { page, problems } = stage;
    await startFrom(page, "map");
    const mouth = await openSocket(director);
    const speaker = new Speaker(mouth, { stepMs: 300 });
    try {
      await page.keyboard.press(" ");
      assert.equal((await stageState(page)).paused, true);
      await waitHealth(director, (h) => h.paused === true, 10000, "the director to pause");
      assert.equal(await uiVisible(page, ".pill.paused"), true);
      const ticksBefore = (await director.health()).ticks;
      const pageTicks = (await stageState(page)).ticks;
      await speaker.say(partOf("paradigm").slice(0, 3));
      await sleep(1500);
      assert.equal((await director.health()).ticks, ticksBefore, "The director ticked while paused.");
      assert.equal((await stageState(page)).ticks, pageTicks, "The page received ticks while paused.");
      assert.equal((await stageState(page)).slide, "map");

      await page.keyboard.press(" ");
      assert.equal((await stageState(page)).paused, false);
      await waitHealth(director, (h) => h.paused === false, 10000, "the director to resume");
      assert.equal(await uiVisible(page, ".pill.paused"), false);
      await speaker.sentence("Jev decides. It gives you a value your code can branch on, urgent at 0.94.");
      await waitTick(page, pageTicks, 15000);
      assert.ok((await director.health()).ticks > ticksBefore);
    } finally {
      mouth.close();
    }
    problems.assertNone("the stage page");
  });
});

test("the typed line reaches the director as a transcript and produces a tick", async () => {
  await withOutput(async () => {
    const { page, problems } = stage;
    const before = (await stageState(page)).ticks;
    const healthBefore = (await director.health()).ticks;
    await page.keyboard.press("/");
    assert.equal(await uiVisible(page, ".typebox"), true, "The typing box did not open.");
    const line = "Most calls come back in about one hundred milliseconds according to TypeSafe";
    await page.keyboard.type(line);
    await page.keyboard.press("Enter");
    // A tick of the speech before may still arrive; the one that counts has heard the typed line.
    const state = await waitState(
      page,
      (s) => s.ticks > before && /hundred milliseconds according to TypeSafe/.test(s.tick?.just_said ?? ""),
      15000,
      "a tick that heard the typed line",
    );
    assert.ok(state.sent > 0);
    assert.ok((await director.health()).ticks > healthBefore);
    await page.keyboard.press("Escape");
    assert.equal(await uiVisible(page, ".typebox"), false);
    problems.assertNone("the stage page");
  });
});

test("talk mode: speaking an earlier part on a later slide never moves the deck back", { timeout: 150000 }, async () => {
  await withOutput(async () => {
    const { page, problems } = stage;
    await startFrom(page, "map");
    const seen = await trackSlides(page);
    const mouth = await openSocket(director);
    mouth.mark();
    try {
      await new Speaker(mouth, { stepMs: 400 }).say(partOf("hook"));
      await sleep(1000);
    } finally {
      mouth.close();
    }
    const ticks = mouth.messages.filter((m) => m.type === "tick" && m.answers);
    assert.ok(ticks.length >= 10, `Only ${ticks.length} ticks.`);
    // The evidence for the earlier slide was there: without the rule the deck could have gone back.
    const best = Math.max(...ticks.map((t) => t.answers.started.find((r) => r.slide === "hook")?.p ?? 0));
    assert.ok(best >= 0.85, `The hook never looked started (best ${best}), so this test proves nothing.`);
    const shown = await seen();
    const minIndex = Math.min(...shown.map((id) => SLIDE_IDS.indexOf(id)));
    assert.ok(minIndex >= SLIDE_IDS.indexOf("map"), `The deck went back: ${shown.join(" -> ")}`);
    assert.equal((await director.health()).on_screen, shown[shown.length - 1]);
    for (const show of mouth.messages.filter((m) => m.type === "show" && m.cause === "rule")) {
      assert.ok(SLIDE_IDS.indexOf(show.slide) > SLIDE_IDS.indexOf("map"), `A rule moved back to ${show.slide}.`);
    }
    problems.assertNone("the stage page");
  });
});

test("talk mode: on the cover, speaking a part far ahead never jumps more than three slides", { timeout: 150000 }, async () => {
  await withOutput(async () => {
    const { page, problems } = stage;
    await startFrom(page, "cover");
    const seen = await trackSlides(page);
    const mouth = await openSocket(director);
    mouth.mark();
    try {
      await new Speaker(mouth, { stepMs: 400 }).say(partOf("not-for"));
      await sleep(1000);
    } finally {
      mouth.close();
    }
    const ticks = mouth.messages.filter((m) => m.type === "tick" && m.answers);
    const story = mouth.messages.map((m) => (m.type === "tick" ? `tick ${m.n} ${m.on_screen} ${m.decision.rule}` : m.type === "show" ? `show ${m.slide} ${m.cause}` : m.type)).join("; ");
    assert.ok(ticks.length >= 10, `Only ${ticks.length} ticks: ${story}`);
    const best = Math.max(...ticks.map((t) => t.answers.started.find((r) => r.slide === "not-for")?.p ?? 0));
    assert.ok(best >= 0.85, `"not-for" never looked started (best ${best}), so this test proves nothing.`);
    const shown = await seen();
    const maxIndex = Math.max(...shown.map((id) => SLIDE_IDS.indexOf(id)));
    assert.ok(maxIndex <= REACH, `The deck jumped too far: ${shown.join(" -> ")}`);
    assert.ok(!shown.includes("not-for"));
    problems.assertNone("the stage page");
  });
});
