/**
 * The connection between the real stage page and the real director: a reload in the middle of a
 * talk, two pages on one director, and a director that stops and is started again on the same port.
 *
 * Run from tests/e2e:  node --test real_test_connection.mjs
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
  waitSynced,
} from "./real_kit.mjs";

let director;
const contexts = [];

before(async () => {
  director = await startDirector({ settings: FAST_TIMERS });
});

after(async () => {
  for (const context of contexts) await context.close().catch(() => {});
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

async function open(options) {
  const stage = await openStage(director, options);
  contexts.push(stage.context);
  return stage;
}

test("a reload in the middle of a talk brings back the director's slide, mode and pause state", async () => {
  await withOutput(async () => {
    const { page, problems, context } = await open();
    for (let i = 0; i < SLIDE_IDS.indexOf("map"); i += 1) await page.keyboard.press("ArrowRight");
    await page.keyboard.press("q");
    await page.keyboard.press(" ");
    await waitHealth(director, (h) => h.on_screen === "map" && h.mode === "qa" && h.paused, 10000, "map, Q&A mode and paused");

    await page.reload();
    await waitSynced(page);
    const state = await stageState(page);
    assert.deepEqual({ slide: state.slide, mode: state.mode, paused: state.paused }, { slide: "map", mode: "qa", paused: true });
    assert.equal(await page.evaluate(() => document.querySelector("#jv-slides > section.jv-on")?.id), "map");
    assert.equal(await uiText(page, ".pill.mode"), "Q&A");
    assert.equal(await uiVisible(page, ".pill.paused"), true);
    assert.equal(await uiVisible(page, ".pill.sim"), true);

    // Back to a plain state for the next tests.
    await page.keyboard.press(" ");
    await page.keyboard.press("q");
    await page.keyboard.press("Home");
    await waitHealth(director, (h) => h.on_screen === "cover" && h.mode === "talk" && !h.paused, 10000, "cover, talk mode, running");
    problems.assertNone("the stage page");
    await context.close();
  });
});

test("after a reload, speech from the new page session is followed as it grows, like before", { timeout: 60000 }, async () => {
  // The page numbers its utterances from 1 on every load (stage/stt/core.js, pageUtterances), with
  // the same source. This speaks the way such a page does: first one page session, then, after a
  // reload, a second one that starts at 1 again.
  await withOutput(async () => {
    await sleep(FAST_TIMERS.timers.manual_hold_s * 1000 + 500);
    const first = await openSocket(director);
    await new Speaker(first, { stepMs: 300, source: "chrome", firstUtterance: 1 }).say(partOf("hook").slice(0, 3));
    first.close();
    await sleep(1500);

    const second = await openSocket(director);
    try {
      const interimsOnly = async (utterance, sentence, heard) => {
        const start = Date.now();
        const words = sentence.split(" ");
        for (let n = 2; n <= words.length; n += 2) {
          second.send({ type: "transcript", text: words.slice(0, n).join(" "), final: false, utterance, source: "chrome" });
          await sleep(300);
        }
        await sleep(2000);
        const ticks = second.messages.filter((m) => m.type === "tick" && m.at >= start && heard.test(m.just_said));
        // The final, so the window moves on.
        second.send({ type: "transcript", text: sentence, final: true, utterance, source: "chrome" });
        await sleep(1000);
        return ticks.length;
      };
      const sentence = "And it costs about four cents per million input tokens because output is free and only an answer";
      const reloaded = await interimsOnly(1, sentence, /four cents per million/);
      const fresh = await interimsOnly(500, sentence.replace("four cents", "four whole cents"), /four whole cents per million/);
      assert.ok(fresh > 0, "Even interim text with a new utterance number produced no tick, so this test proves nothing.");
      assert.ok(
        reloaded > 0,
        `After the reload, ${reloaded} ticks heard the growing interim text of utterance 1 (with a new number: ${fresh}). ` +
          "The director ignores interim text for an utterance number it finalised before the reload.",
      );
    } finally {
      second.close();
    }
  });
});

test("a page that loses its connection in the middle of a sentence is heard once, not twice", { timeout: 60000 }, async () => {
  // A stage page gives itself an id when it loads and says it in every hello (stage/stage.js, LOAD_ID).
  // This speaks the way such a page does when its connection drops in the middle of a sentence: the
  // first half as interim text on one connection, the rest on a new connection with the same id.
  await withOutput(async () => {
    await sleep(FAST_TIMERS.timers.manual_hold_s * 1000 + 500);
    const watcher = await openSocket(director);
    const slideChanges = () => watcher.messages.filter((m) => m.type === "show" && m.cause !== "sync").length;

    const speak = async (utterance, marker, firstLoad, secondLoad) => {
      // Words that are about no slide, so that no rule changes the slide and starts the window again.
      // The marker comes first, so the half that is said before the connection drops holds it.
      const sentence = `${marker} minutes was how late the train ran this morning so we all walked the last part`;
      const words = sentence.split(" ");
      const half = Math.floor(words.length / 2);
      const send = (socket, n, final = false) =>
        socket.send({ type: "transcript", text: words.slice(0, n).join(" "), final, utterance, source: "chrome" });

      const first = await openSocket(director, { load: firstLoad });
      for (let n = 2; n <= half; n += 2) {
        send(first, n);
        await sleep(200);
      }
      first.close();
      await sleep(500);

      const second = await openSocket(director, { load: secondLoad });
      try {
        for (let n = half + 2; n < words.length; n += 2) {
          send(second, n);
          await sleep(200);
        }
        send(second, words.length, true);
        // The whole sentence, at the end of what was just said: the sentence of the run before is still in the window.
        const heardTheEnd = (m) => m.type === "tick" && m.just_said.endsWith(sentence);
        const tick = await second.next(heardTheEnd, 15000, "a tick that heard the end of the sentence");
        return tick.just_said.split(marker).length - 1;
      } finally {
        second.close();
      }
    };

    const samePage = await speak(71, "Forty two", "page-that-reconnects", "page-that-reconnects");
    const otherPage = await speak(72, "Ninety nine", "page-one", "page-two");
    assert.equal(slideChanges(), 0, "A slide change started the window again, so this test proves nothing.");

    assert.ok(
      otherPage >= 2,
      `Two different pages said the same words and they were heard ${otherPage} time(s), ` +
        "so this test cannot tell a sentence heard twice from one heard once.",
    );
    assert.equal(samePage, 1, `The sentence of a page that reconnected was heard ${samePage} times.`);
    watcher.close();
  });
});

test("two pages: a key in one moves the other, and both show the same ticks", { timeout: 60000 }, async () => {
  await withOutput(async () => {
    const a = await open();
    const b = await open();
    // The test before may have moved the deck by speaking.
    await a.page.keyboard.press("Home");
    await waitSlide(b.page, "cover", 10000);
    await a.page.keyboard.press("ArrowRight");
    assert.equal((await stageState(a.page)).slide, "hook");
    await waitSlide(b.page, "hook", 10000);
    await waitHealth(director, (h) => h.on_screen === "hook" && h.pages >= 2, 10000, "the director on the hook with two pages");

    await b.page.keyboard.press("ArrowRight");
    await waitSlide(a.page, "why", 10000);

    const mouth = await openSocket(director);
    try {
      await new Speaker(mouth, { stepMs: 300 }).say(partOf("why").slice(0, 2));
    } finally {
      mouth.close();
    }
    // Wait until no tick has arrived for a while, then both pages must hold the same one.
    let last = -1;
    for (let i = 0; i < 40; i += 1) {
      const n = (await director.health()).ticks;
      if (n === last) break;
      last = n;
      await sleep(1000);
    }
    const sa = await waitState(a.page, (s) => s.tick && s.tick.n >= last, 10000, "page A to have the last tick");
    const sb = await waitState(b.page, (s) => s.tick && s.tick.n >= last, 10000, "page B to have the last tick");
    assert.equal(sa.tick.n, sb.tick.n);
    assert.equal(sa.tick.just_said, sb.tick.just_said);
    assert.ok(sa.tick.just_said.length > 20);
    assert.equal(await uiText(a.page, ".heard .words"), await uiText(b.page, ".heard .words"));
    assert.equal(await uiText(a.page, ".decision .text"), await uiText(b.page, ".decision .text"));
    a.problems.assertNone("page A");
    b.problems.assertNone("page B");
    await a.context.close();
    await b.context.close();
  });
});

test("a director that stops: the page says it is offline and the keys still work; a new one on the same port follows the page's slide", { timeout: 90000 }, async () => {
  await withOutput(async () => {
    const { page, problems } = await open();
    const port = director.port;
    const before = (await stageState(page)).slide;
    problems.allowOffline(true);
    const exit = await director.stop();
    assert.ok(exit, "The director did not stop.");
    await waitState(page, (s) => s.offline && !s.synced, 15000, "the page to notice that the director is gone");
    assert.equal(await uiVisible(page, ".pill.offline"), true, "The offline badge is not shown.");
    assert.equal(await uiText(page, ".pill.offline"), "Director offline");

    await page.keyboard.press("ArrowRight");
    const moved = SLIDE_IDS[SLIDE_IDS.indexOf(before) + 1];
    assert.equal((await stageState(page)).slide, moved, "The arrow key did not change the slide while offline.");
    await page.keyboard.press("End");
    assert.equal((await stageState(page)).slide, "wrap");
    await sleep(300);
    await shot(page, "real-offline");

    director = await startDirector({ settings: FAST_TIMERS, port });
    // The new director starts on the cover and knows nothing of the talk. Someone has also put it in
    // Q&A mode. The page keeps the slide the presenter chose and reports it, and the director
    // follows. The mode is the director's to say, so the page takes that over.
    assert.equal((await director.health()).on_screen, "cover");
    const hands = await openSocket(director);
    hands.send({ type: "mode", mode: "qa" });
    await waitHealth(director, (h) => h.mode === "qa", 10000, "the new director in Q&A mode");
    hands.close();

    await waitState(page, (s) => s.synced && !s.offline && s.mode === "qa", 30000, "the page to reconnect and take over the mode");
    assert.equal((await stageState(page)).slide, "wrap", "The page gave up the presenter's slide for the new director's.");
    await waitHealth(director, (h) => h.on_screen === "wrap" && h.pages >= 1, 10000, "the new director to follow the page to its slide");
    assert.equal((await stageState(page)).slide, "wrap");
    problems.allowOffline(false);
    assert.equal(await uiVisible(page, ".pill.offline"), false);
    assert.equal(await uiVisible(page, ".pill.sim"), true);
    problems.assertNone("the stage page");
  });
});

test("the kit notices when another director already answers on the port it was given", { timeout: 60000 }, async () => {
  // A director left over from an earlier run must never be mistaken for the one a test started.
  await assert.rejects(
    startDirector({ settings: FAST_TIMERS, port: director.port }),
    (error) => /exited before it answered|is not the one started here|Another program answers/.test(error.message),
  );
  assert.ok(director.alive, "The director that holds the port was stopped by mistake.");
  assert.equal((await director.health()).ok, true);
});
