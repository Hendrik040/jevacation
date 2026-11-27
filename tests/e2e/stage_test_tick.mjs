/**
 * What a tick does to the stage page: the overlay, the tray, the two live windows, the composed
 * slide, and the badge that says when the numbers are simulated. All messages are built by the real
 * protocol module (see stage_fixtures.mjs).
 *
 * Run from the repository root:  node --test tests/e2e/stage_test_*.mjs
 */
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import { fixtures, inUi, loadChromium, settle, shot, stateOf, waitUi, withStage } from "./stage_mock.mjs";

const f = fixtures();
let browser;

before(async () => {
  browser = await (await loadChromium()).launch();
});
after(async () => {
  await browser?.close();
});

function sentAfterHello(mock) {
  return mock.received.filter((message) => message.type !== "hello");
}

/** Put the hook slide on screen and deliver one tick about it. */
async function tickOnHook(page, mock, tick = f.tick_advance) {
  mock.send(f.show_hook);
  mock.send(tick);
  await settle(page, mock);
}

/** The text and state of every bar of the overlay. */
function bars(page) {
  return inUi(page, (root) =>
    [...root.querySelectorAll(".bars .bar")].map((bar) => ({
      role: bar.dataset.role,
      slide: bar.dataset.slide,
      who: bar.querySelector(".who")?.textContent,
      num: bar.querySelector(".num")?.textContent,
      fill: bar.querySelector(".fill")?.style.width,
      mark: bar.querySelector(".mark")?.style.left ?? null,
      dots: [...bar.querySelectorAll(".dots i")].map((dot) => dot.classList.contains("on")),
      picked: bar.classList.contains("picked"),
    })),
  );
}

/** What a live window on a slide shows right now. */
function liveWindow(page, kind) {
  return page.evaluate((name) => {
    const win = document.querySelector(`#jv-slides [data-live="${name}"]`);
    const text = (selector) => [...win.querySelectorAll(selector)].map((node) => node.textContent);
    return {
      chip: win.querySelector(".win-bar .chip").textContent,
      q: text(".win-body > p.q"),
      state: text(".win-body > p.state"),
      rows: [...win.querySelectorAll(".win-body > .ans")].map((ans) => ({
        chip: ans.querySelector(".chip").textContent,
        prob: ans.querySelector(".prob").textContent,
        dot: ans.querySelector(".dot")?.style.left ?? null,
        mark: ans.querySelector(".mark")?.style.left ?? null,
        picked: ans.classList.contains("picked"),
      })),
      thumbs: [...win.querySelectorAll(".tray .thumb")].map((thumb) => ({
        k: thumb.querySelector(".k").textContent,
        t: thumb.querySelector(".t").textContent,
        p: thumb.querySelector(".p").textContent,
        picked: thumb.classList.contains("picked"),
      })),
      verdict: text(".win-body > p.verdict"),
      tick: win.dataset.liveTick ?? null,
    };
  }, kind);
}

test("a tick fills the overlay: what was heard, bars with thresholds and dots, the decision, the cost and the talking points", async () => {
  await withStage(browser, {}, async (page, mock) => {
    assert.equal(await inUi(page, (root) => root.querySelector(".heard .words").textContent), "Nothing heard yet.");
    assert.equal(await inUi(page, (root) => root.querySelector(".decision .text").textContent), "No decision yet.");
    await tickOnHook(page, mock);

    const heard = await inUi(page, (root) => root.querySelector(".heard .words").textContent);
    assert.ok(heard.startsWith("…") && heard.endsWith("nothing here is written by a model"), heard);
    assert.ok(heard.length <= 88);

    assert.deepEqual(await bars(page), [
      { role: "current", slide: "hook", who: "stay: These Slides Are Being Picked Live By Jev", num: "0.31", fill: "31%", mark: "70%", dots: [], picked: false },
      { role: "next", slide: "why", who: "next: A Decision Cheap Enough To Make On Every Event", num: "0.91", fill: "91%", mark: "70%", dots: [true, true], picked: true },
      // 0.2249 is cut to 0.22, never rounded up towards a threshold.
      { role: "other", slide: "you", who: "skip: Two Starting Points, One Destination", num: "0.22", fill: "22.5%", mark: "85%", dots: [false, false, false], picked: false },
      { role: "other", slide: "map", who: "skip: We Start Wide And End On One Thing", num: "0.12", fill: "12%", mark: "85%", dots: [false, false, false], picked: false },
    ]);

    assert.equal(
      await inUi(page, (root) => root.querySelector(".decision .text").textContent),
      "next_started: The next slide was started on 2 ticks in a row.",
    );
    assert.equal(await inUi(page, (root) => root.querySelector(".decision .cost").textContent), "112 ms · 31 questions · 1,204 tokens");
    assert.equal(
      await inUi(page, (root) => root.querySelector(".totals").textContent),
      "session: 7 ticks (1 failed) · 8,421 tokens · about $0.0004",
    );

    const points = await inUi(page, (root) =>
      [...root.querySelectorAll(".points .group")].map((group) => ({
        cls: group.className,
        title: group.querySelector("h4").textContent,
        rows: [...group.querySelectorAll("li")].map((li) => [li.dataset.point, li.classList.contains("done"), li.textContent]),
      })),
    );
    assert.deepEqual(points, [
      {
        cls: "group must",
        title: "Must say",
        rows: [
          ["hook.live", true, "✓The slides are being picked live by Jev while I talk."],
          ["hook.code", false, "○Plain code changes the slide, not a model."],
        ],
      },
      { cls: "group nice", title: "Nice to have", rows: [["hook.window", false, "○The window shows what Jev heard and answered."]] },
    ]);

    // The next tick says the second point is done, and that Jev says the presenter is still on the slide.
    mock.send(f.tick_stay);
    await settle(page, mock);
    const after = await bars(page);
    assert.deepEqual(after.map((bar) => [bar.role, bar.slide, bar.num, bar.picked]), [
      ["current", "hook", "0.86", true],
      ["next", "why", "0.33", false],
      ["other", "ex-security", "0.41", false],
      ["other", "you", "0.02", false],
    ]);
    // Every must-say point is done now, so the next slide's bar is marked at finished_next_started.
    assert.equal(after[1].mark, "50%");
    assert.deepEqual(after[1].dots, [false, false]);
    assert.deepEqual(
      await inUi(page, (root) => [...root.querySelectorAll(".points li.done")].map((li) => li.dataset.point)),
      ["hook.live", "hook.code"],
    );
    await shot(page, "stage-overlay-hook");
  });
});

test("a tick fills the tray with live copies of the slides, each with its score", async () => {
  await withStage(browser, {}, async (page, mock) => {
    await tickOnHook(page, mock);
    const cells = await inUi(page, (root) =>
      [...root.querySelectorAll(".tray .cell")]
        .filter((cell) => !cell.hidden)
        .map((cell) => [cell.dataset.slot, cell.dataset.slide, cell.querySelector(".slot").textContent, cell.querySelector(".score").textContent]),
    );
    assert.deepEqual(cells, [
      ["current", "hook", "on screen now", "0.31"],
      ["next", "why", "next in script", "0.91"],
      ["other", "you", "ready", "0.22"],
    ]);
    const copies = await page.evaluate(() =>
      [...document.querySelectorAll("#jv-ui > .jv-mini")]
        .filter((mini) => mini.firstElementChild)
        .map((mini) => {
          const section = mini.firstElementChild;
          const box = mini.getBoundingClientRect();
          const original = document.getElementById(section.dataset.copyOf);
          return {
            of: section.dataset.copyOf,
            tag: section.tagName,
            size: [Math.round(box.width), Math.round(box.height)],
            inWindow: box.left >= 0 && box.right <= 1920 && box.top >= 0 && box.bottom <= 1080,
            ids: mini.querySelectorAll("[id]").length,
            notes: mini.querySelectorAll("aside").length,
            sameHeadline: section.querySelector("h1, h2").textContent === original.querySelector("h1, h2").textContent,
            headlineSize: getComputedStyle(section.querySelector("h1, h2")).fontSize,
            drawnWidth: Math.round(section.getBoundingClientRect().width),
            elements: section.querySelectorAll("*").length === original.querySelectorAll("*:not(aside)").length,
          };
        }),
    );
    assert.deepEqual(
      copies.map((copy) => copy.of),
      ["hook", "why", "you"],
    );
    for (const copy of copies) {
      assert.equal(copy.tag, "SECTION");
      assert.deepEqual(copy.size, [192, 108], "a copy is a small 16 by 9 box");
      assert.equal(copy.drawnWidth, 192, "the whole 1920 pixel slide is scaled into the box");
      assert.equal(copy.inWindow, true);
      assert.equal(copy.ids, 0, "copies must not repeat ids");
      assert.equal(copy.notes, 0, "copies must not carry speaker notes");
      assert.equal(copy.sameHeadline, true);
      assert.equal(copy.headlineSize, "84px", "the deck's stylesheet must style the copy");
      assert.equal(copy.elements, true, "the copy is the slide's whole DOM, not a picture of it");
    }
    assert.equal(await page.evaluate(() => document.querySelectorAll("#hook").length), 1);
    // The hook slide has a live window. Its copy in the tray shows the same live numbers as the slide.
    assert.deepEqual(
      await page.evaluate(() => [...document.querySelectorAll('#jv-ui > .jv-mini [data-live="answers"] .prob')].map((p) => p.textContent)),
      ["0.31", "0.91", "0.22"],
    );

    // After a slide change, and before the next tick, the tray must not show options for the old slide.
    mock.send(f.show_why);
    await settle(page, mock);
    const stale = await inUi(page, (root) =>
      [...root.querySelectorAll(".tray .cell")].filter((cell) => !cell.hidden).map((cell) => [cell.dataset.slot, cell.dataset.slide, cell.querySelector(".score").textContent]),
    );
    assert.deepEqual(stale, [
      ["current", "why", "–"],
      ["next", "you", "–"],
    ]);
  });
});

test("a tick fills both live windows on the slides, in the deck's own markup", async () => {
  await withStage(browser, {}, async (page, mock) => {
    // The deck's illustration holds made-up numbers. Once the director's hello is here it never shows.
    for (const kind of ["answers", "tick"]) {
      const before = await liveWindow(page, kind);
      assert.equal(before.tick, "", `${kind}: no tick is drawn yet`);
      assert.deepEqual(before.rows, [], `${kind}: none of the deck's made-up rows is left`);
      assert.deepEqual(before.thumbs, []);
      assert.deepEqual([...before.q, ...before.state], ['just_said: ""']);
      assert.deepEqual(before.verdict, ["waiting for the first answers"]);
    }
    assert.equal((await liveWindow(page, "answers")).chip, "jev.answers", "the hello says Jev is live");

    await tickOnHook(page, mock);
    const answers = await liveWindow(page, "answers");
    assert.equal(answers.chip, "jev.answers");
    assert.equal(answers.q.length, 1);
    assert.match(answers.q[0], /^just_said: "….*nothing here is written by a model"$/);
    assert.deepEqual(answers.rows, [
      { chip: "stay: hook", prob: "0.31", dot: "31%", mark: "70%", picked: false },
      { chip: "next: why", prob: "0.91", dot: "91%", mark: "70%", picked: true },
      { chip: "skip: you", prob: "0.22", dot: "22.5%", mark: "85%", picked: false },
    ]);
    assert.deepEqual(answers.verdict, ['rule fired: next_started → show "why"']);
    assert.equal(answers.tick, "7");

    const tick = await liveWindow(page, "tick");
    assert.equal(tick.chip, "deck.tick");
    assert.match(tick.state[0], /^just_said: ".*nothing here is written by a model"$/);
    assert.deepEqual(tick.rows, answers.rows);
    // 27 slides are asked about and the window shows two of them. Of the 25 others the director names
    // four and sums up 21, and the highest of the 25 is "map" at 0.12.
    assert.deepEqual(tick.q, ["+ 25 more slides under 0.13. Ready to show:"]);
    assert.deepEqual(tick.thumbs, [
      { k: "on screen now", t: "Hook", p: "0.31", picked: false },
      { k: "next in script", t: "Why", p: "0.91", picked: true },
      { k: "skip ahead", t: "You", p: "0.22", picked: false },
    ]);
    assert.deepEqual(tick.verdict, ['rule fired: next_started → swap to "why"']);

    // The window must still fit inside its slide.
    for (const [slide, kind] of [["hook", "answers"], ["fanout-live", "tick"]]) {
      mock.send({ ...f.show_why, slide });
      await settle(page, mock);
      const fits = await page.evaluate((name) => {
        const win = document.querySelector(`#jv-slides [data-live="${name}"]`).getBoundingClientRect();
        return win.top >= 122 && win.bottom <= 930 && win.right <= 1810 && win.width > 300;
      }, kind);
      assert.equal(fits, true, `the ${kind} window must stay inside the slide's content area`);
    }
    await page.waitForFunction(() => document.querySelector("#fanout-live .in").getAnimations()[0]?.playState === "finished");
    await shot(page, "stage-live-tick-window");
  });
});

test("a tick without answers keeps what the live windows show, and the overlay says that there was no answer", async () => {
  await withStage(browser, {}, async (page, mock) => {
    await tickOnHook(page, mock, f.tick_no_answer);
    const still = await liveWindow(page, "answers");
    assert.equal(still.tick, "");
    assert.deepEqual(still.verdict, ["waiting for the first answers"], "a tick without answers gives the window nothing to show");
    assert.deepEqual((await liveWindow(page, "tick")).thumbs, [], "the deck's made-up thumbnails never come back");

    assert.equal(
      await inUi(page, (root) => root.querySelector(".decision .text").textContent),
      "no_answer: The request to Jev timed out after 2.0 seconds.",
    );
    assert.equal(await inUi(page, (root) => root.querySelector(".decision .cost").textContent), "no answer · 31 questions · – tokens");
    assert.deepEqual(
      (await bars(page)).map((bar) => [bar.role, bar.num, bar.fill]),
      [
        ["current", "–", "0%"],
        ["next", "–", "0%"],
      ],
    );
    assert.equal(await inUi(page, (root) => root.querySelector(".totals").textContent), "session: 10 ticks (2 failed) · 10,800 tokens · about $0.0005");
    // Points that were done stay done: the tick still lists them.
    assert.equal(await inUi(page, (root) => root.querySelectorAll(".points li.done").length), 2);

    mock.send(f.tick_advance);
    await settle(page, mock);
    assert.equal((await liveWindow(page, "answers")).tick, "7");
    mock.send(f.tick_no_answer);
    await settle(page, mock);
    const kept = await liveWindow(page, "answers");
    assert.equal(kept.tick, "7", "a failed tick must not wipe the last real answers from the window");
    assert.equal(kept.rows[1].prob, "0.91");
  });
});

test("with a simulated director the live windows say so from the hello on, before any answers and with the overlay and tray off", async () => {
  const greet = [f.hello_simulated, f.show_cover, f.composed_none, f.status_ok];
  await withStage(browser, { greet }, async (page, mock) => {
    await page.keyboard.press("o");
    await page.keyboard.press("t");
    await page.keyboard.press("ArrowRight");
    assert.equal(await stateOf(page, "slide"), "hook");
    for (const kind of ["answers", "tick"]) {
      const win = await liveWindow(page, kind);
      assert.equal(win.chip, "simulated, not jev", `${kind}: the window must not carry Jev's name over simulated answers`);
      assert.deepEqual(win.rows, [], `${kind}: none of the deck's made-up numbers`);
      assert.deepEqual(win.verdict, ["waiting for the first answers"]);
    }
    assert.equal(await page.evaluate(() => document.querySelector('#hook [data-live]').dataset.liveSource), "simulated");
  });
});

test("after a slide key the last tick is about the slide that left: the band says it waits, and the live window waits too", async () => {
  await withStage(browser, {}, async (page, mock) => {
    // A tick about the cover, which stays.
    const onCover = { ...f.tick_stay, n: 3, on_screen: "cover", next: "hook" };
    mock.send(onCover);
    await settle(page, mock);
    const band = () =>
      inUi(page, (root) => ({
        stale: root.querySelector(".top").classList.contains("stale"),
        decision: root.querySelector(".decision .text").textContent,
        cost: root.querySelector(".decision .cost").textContent,
        bars: getComputedStyle(root.querySelector(".bars")).opacity,
      }));
    assert.deepEqual(await band(), {
      stale: false,
      decision: "still_on_topic: The presenter is still on this slide's topic.",
      cost: "112 ms · 31 questions · 1,204 tokens",
      bars: "1",
    });

    await page.keyboard.press("ArrowRight");
    assert.equal(await stateOf(page, "slide"), "hook");
    assert.deepEqual(await band(), { stale: true, decision: "Waiting for answers about this slide.", cost: "", bars: "0.35" });
    const waiting = await liveWindow(page, "answers");
    assert.deepEqual(waiting.rows, [], "the answers about the cover are not shown as answers about the hook slide");
    assert.deepEqual(waiting.verdict, ["waiting for answers about this slide"]);
    assert.equal(waiting.tick, "");

    // The first tick about the hook slide makes both current again.
    mock.send(f.tick_stay);
    await settle(page, mock);
    assert.deepEqual(await band(), {
      stale: false,
      decision: "still_on_topic: The presenter is still on this slide's topic.",
      cost: "112 ms · 31 questions · 1,204 tokens",
      bars: "1",
    });
    assert.equal((await liveWindow(page, "answers")).tick, "8");

    // A show from the director that is not a rule's (here the answer to another page's key) does the same as a key.
    mock.send(f.show_map);
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "map");
    assert.equal((await band()).decision, "Waiting for answers about this slide.");
  });
});

test("the tick whose rule put the slide on screen is current on that slide, and the hook window shows it", async () => {
  await withStage(browser, {}, async (page, mock) => {
    // On the cover Jev hears the hook start. The director sends the show first and the tick after it.
    const advance = { ...f.tick_advance, n: 4, on_screen: "cover", next: "hook", decision: { ...f.tick_advance.decision, target: "hook" } };
    mock.send(f.show_hook);
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "hook");
    assert.deepEqual((await liveWindow(page, "answers")).verdict, ["waiting for the first answers"]);
    mock.send(advance);
    await settle(page, mock);
    const win = await liveWindow(page, "answers");
    assert.equal(win.tick, "4");
    assert.deepEqual(win.verdict, ['rule fired: next_started → show "hook"']);
    assert.deepEqual(
      win.rows.map((row) => [row.chip, row.picked]),
      [["stay: cover", false], ["next: hook", true], ["skip: why", false]],
    );
    assert.equal(await inUi(page, (root) => root.querySelector(".top").classList.contains("stale")), false);
    assert.equal(await inUi(page, (root) => root.querySelector(".decision .text").textContent), "next_started: The next slide was started on 2 ticks in a row.");

    // The same tick after the presenter went back and forth with the keys is no longer why the slide is up.
    await page.keyboard.press("ArrowLeft");
    await page.keyboard.press("ArrowRight");
    assert.equal(await stateOf(page, "slide"), "hook");
    assert.deepEqual((await liveWindow(page, "answers")).verdict, ["waiting for answers about this slide"]);
    assert.equal(await inUi(page, (root) => root.querySelector(".decision .text").textContent), "Waiting for answers about this slide.");
  });
});

test("the overlay counts down while a key press holds automatic changes, and shows manual mode with its reason", async () => {
  await withStage(browser, {}, async (page, mock) => {
    const hold = () => inUi(page, (root) => ({ hidden: root.querySelector(".pill.hold").hidden, text: root.querySelector(".pill.hold").textContent }));
    assert.equal((await hold()).hidden, true);
    await tickOnHook(page, mock, f.tick_hold);
    // 7.4 seconds are left: rounded up, so the badge never says 0 while time is left.
    assert.deepEqual(await hold(), { hidden: false, text: "Keys hold changes: 8 s" });
    assert.equal(await inUi(page, (root) => root.querySelector(".decision .text").textContent), "manual_hold: A slide key was pressed 2.6 seconds ago.");
    await waitUi(page, (root) => root.querySelector(".pill.hold").textContent === "Keys hold changes: 6 s", null, 4000);
    mock.send(f.tick_stay);
    await settle(page, mock);
    assert.equal((await hold()).hidden, true, "a tick without a hold ends the countdown");

    // A slide key starts the countdown at once, before the director's next tick says so.
    await page.keyboard.press("ArrowRight");
    assert.deepEqual(await hold(), { hidden: false, text: "Keys hold changes: 10 s" });

    const manual = () => inUi(page, (root) => ({ hidden: root.querySelector(".pill.manual").hidden, text: root.querySelector(".pill.manual").textContent }));
    assert.equal((await manual()).hidden, true);
    mock.send(f.status_manual);
    await settle(page, mock);
    // The badge says what to do in words that always fit. The director's own sentence is its title.
    assert.deepEqual(await manual(), { hidden: false, text: "Manual mode: use the arrow keys" });
    assert.equal(
      await inUi(page, (root) => root.querySelector(".pill.manual").title),
      "Manual mode: Jev did not answer 5 times in a row. Use the keys.",
    );
    assert.equal(await stateOf(page, "manual"), true);
    mock.send(f.status_paused);
    await settle(page, mock);
    assert.equal((await manual()).hidden, true);
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.paused").hidden), false);
    assert.equal(await stateOf(page, "paused"), true);
    mock.send(f.status_qa);
    await settle(page, mock);
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.paused").hidden), true);
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.mode").textContent), "Q&A");
    assert.deepEqual(
      sentAfterHello(mock).map((m) => m.type),
      ["key"],
      "a status from the director is never echoed back",
    );
  });
});

test("with simulated answers a badge stays on screen whenever the overlay or the tray is visible", async () => {
  const greet = [f.hello_simulated, f.show_cover, f.composed_none, f.status_ok];
  await withStage(browser, { greet }, async (page, mock) => {
    const badge = () =>
      inUi(page, (root) => {
        const pill = root.querySelector(".pill.sim");
        const box = pill.getBoundingClientRect();
        return { shown: getComputedStyle(pill).display !== "none" && box.width > 0, text: pill.textContent, height: box.height, width: box.width, top: box.top, left: box.left };
      });
    const first = await badge();
    assert.equal(first.shown, true);
    assert.equal(first.text, "Simulated answers, not Jev");
    assert.ok(first.height >= 28 && first.width >= 300 && first.top >= 0 && first.left >= 0, JSON.stringify(first));

    await tickOnHook(page, mock, f.tick_advance_simulated);
    assert.equal((await badge()).shown, true);
    // The windows on the slides are titled "jev.answers" and "deck.tick". Simulated numbers must not sit under Jev's name.
    assert.equal((await liveWindow(page, "answers")).chip, "simulated, not jev");
    assert.equal((await liveWindow(page, "tick")).chip, "simulated, not jev");
    await shot(page, "stage-simulated");

    await page.keyboard.press("o");
    assert.equal((await badge()).shown, true, "overlay off, tray on: the badge stays");
    await page.keyboard.press("t");
    assert.equal((await badge()).shown, false, "nothing simulated is visible, so no badge is needed");
    await page.keyboard.press("o");
    assert.equal((await badge()).shown, true, "overlay on, tray off: the badge is back");
    await page.keyboard.press("o");
    await page.keyboard.press("t");
    assert.equal((await badge()).shown, true);
  });
});

test("with a live Jev there is no simulated badge, unless a tick says its answers were simulated", async () => {
  await withStage(browser, {}, async (page, mock) => {
    const shown = () => inUi(page, (root) => getComputedStyle(root.querySelector(".pill.sim")).display !== "none");
    assert.equal(await shown(), false);
    await tickOnHook(page, mock);
    assert.equal(await shown(), false);
    assert.equal((await liveWindow(page, "answers")).chip, "jev.answers");
    mock.send(f.tick_advance_simulated);
    await settle(page, mock);
    assert.equal(await shown(), true);
    assert.equal((await liveWindow(page, "answers")).chip, "simulated, not jev");
  });
});

test("a composed slide waits in the tray, Enter accepts it, a show draws it, and the next key leaves it", async () => {
  await withStage(browser, {}, async (page, mock) => {
    mock.send(f.status_qa);
    mock.send(f.show_why);
    mock.send(f.tick_qa);
    mock.send(f.composed_offer);
    await settle(page, mock);

    const cell = () =>
      inUi(page, (root) => {
        const found = root.querySelector('.tray .cell[data-slot="composed"]');
        if (!found || found.hidden) return null;
        return {
          slot: found.querySelector(".slot").textContent,
          headline: found.querySelector(".headline").textContent,
          hint: found.querySelector(".hint").textContent,
          left: found.querySelector(".left").textContent,
          sideShown: getComputedStyle(found.querySelector(".side")).display !== "none",
        };
      });
    assert.deepEqual(await cell(), { slot: "composed", headline: "The Numbers", hint: "Enter shows it, x or Escape dismisses it", left: "45 s left", sideShown: true });
    const cells = await inUi(page, (root) => [...root.querySelectorAll(".tray .cell")].filter((c) => !c.hidden).map((c) => [c.dataset.slot, c.dataset.slide]));
    assert.deepEqual(cells, [["current", "why"], ["other", "you"], ["other", "map"], ["composed", "composed"]]);
    const copy = await page.evaluate(() => {
      const mini = document.querySelector('#jv-ui > .jv-mini[data-slide="composed"]');
      return { headline: mini.querySelector("h2").textContent, big: mini.querySelector(".num").textContent, width: Math.round(mini.getBoundingClientRect().width) };
    });
    assert.deepEqual(copy, { headline: "The Numbers", big: "$0.04", width: 192 }, "the composed slide is rendered in the tray before it is needed");
    await waitUi(page, (root) => root.querySelector('.tray .cell[data-slot="composed"] .left').textContent === "44 s left", null, 4000);
    await shot(page, "stage-composed-offer");

    await page.keyboard.press("Enter");
    assert.deepEqual(await mock.waitFor((m) => m.type === "accept_composed"), { type: "accept_composed" });
    assert.equal(await stateOf(page, "slide"), "composed", "the key acts in the page first");
    mock.send(f.show_composed);
    mock.send(f.composed_none);
    await settle(page, mock);
    const drawn = await page.evaluate(() => {
      const visible = [...document.querySelectorAll("#jv-slides > section")].filter((s) => getComputedStyle(s).display !== "none");
      const composed = document.getElementById("composed");
      return {
        visible: visible.map((s) => s.id),
        count: document.querySelectorAll("#jv-slides > section").length,
        label: composed.querySelector(".label").textContent,
        headline: composed.querySelector("h2").textContent,
        numbers: [...composed.querySelectorAll(".num")].map((n) => n.textContent),
        size: [composed.getBoundingClientRect().width, composed.getBoundingClientRect().height],
      };
    });
    assert.deepEqual(drawn, {
      visible: ["composed"],
      count: 37,
      label: "Composed from prepared blocks",
      headline: "The Numbers",
      numbers: ["$0.04", "100 ms"],
      size: [1920, 1080],
    });
    assert.equal(await cell(), null, "the offer left the tray");
    const shows = await stateOf(page, "shows");
    mock.send(f.show_composed);
    await settle(page, mock);
    assert.equal(await stateOf(page, "shows"), shows, "the same composed slide is not drawn twice");
    await shot(page, "stage-composed-shown");

    // Enter with nothing waiting sends nothing.
    await page.keyboard.press("Enter");
    await page.keyboard.press("c");
    await page.keyboard.press("Escape");
    const from = mock.received.length;
    await page.keyboard.press("ArrowRight");
    assert.deepEqual(await mock.waitFor((m) => m.type === "key", 4000, from), { type: "key", action: "next", slide: "you" });
    assert.equal(await stateOf(page, "slide"), "you");
    assert.equal(await page.evaluate(() => document.getElementById("composed")), null, "the composed slide is gone once it is left");
    assert.deepEqual(
      sentAfterHello(mock).map((m) => m.type),
      ["accept_composed", "key"],
    );
  });
});

test("Escape dismisses a waiting composed slide, c accepts one, and a show without markup uses the last offer", async () => {
  await withStage(browser, {}, async (page, mock) => {
    const waiting = () => inUi(page, (root) => [...root.querySelectorAll(".tray .cell")].some((c) => !c.hidden && c.dataset.slot === "composed"));
    mock.send(f.status_qa);
    mock.send(f.composed_offer);
    await settle(page, mock);
    assert.equal(await waiting(), true);
    await page.keyboard.press("Escape");
    assert.deepEqual(await mock.waitFor((m) => m.type === "dismiss_composed"), { type: "dismiss_composed" });
    assert.equal(await waiting(), false);
    assert.equal(await stateOf(page, "slide"), "cover", "dismissing never changes the slide");
    await page.keyboard.press("Escape");

    // The director shows the composed slide without repeating its markup: the last offer is drawn.
    mock.send(f.composed_offer);
    mock.send(f.show_composed_bare);
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "composed");
    assert.equal(await page.evaluate(() => document.querySelector("#composed h2").textContent), "The Numbers");

    // Back to a deck slide, a new offer, and the c key.
    mock.send(f.show_map);
    mock.send(f.composed_offer);
    await settle(page, mock);
    await page.keyboard.press("c");
    await mock.waitFor((m) => m.type === "accept_composed");
    assert.equal(await stateOf(page, "slide"), "composed");
    // Leaving Q&A mode puts the deck slide back, as the director will.
    await page.keyboard.press("q");
    assert.deepEqual(await mock.waitFor((m) => m.type === "mode"), { type: "mode", mode: "talk" });
    assert.equal(await stateOf(page, "slide"), "map");
    assert.deepEqual(
      sentAfterHello(mock).map((m) => m.type),
      ["dismiss_composed", "accept_composed", "mode"],
      "a second Escape with nothing waiting sends nothing",
    );

    // A show for a composed slide that nobody ever described changes nothing.
    mock.send(f.composed_none);
    await page.reload();
    await page.waitForFunction(() => window.__stage?.state.ready && window.__stage.state.synced);
    mock.send(f.show_composed_bare);
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "cover");
  });
});

test("the overlay, the talking points and the tray never cover a headline, on any of the 36 slides", async () => {
  await withStage(browser, {}, async (page, mock) => {
    // The widest tray there is: three slides and a composed one, with talking points on screen.
    mock.send(f.status_qa);
    mock.send(f.show_why);
    mock.send(f.tick_qa);
    mock.send(f.composed_offer);
    await settle(page, mock);
    // The final place of everything is what counts, not a frame in the middle of an entrance animation.
    await page.addStyleTag({ content: ".in { animation: none !important; }" });
    const report = await page.evaluate(() => {
      const root = document.getElementById("jv-ui").shadowRoot;
      const hits = [];
      const seen = [];
      const overlap = (a, b) => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
      for (const id of window.__stage.state.slides) {
        window.__stage.press("Home");
        while (window.__stage.state.slide !== id) window.__stage.press("ArrowRight");
        const panels = [".top", ".pills", ".points", ".tray"]
          .map((selector) => [selector, root.querySelector(selector)])
          .filter(([, node]) => getComputedStyle(node).display !== "none")
          .map(([selector, node]) => [selector, node.getBoundingClientRect()]);
        seen.push(panels.map(([selector]) => selector).join(" "));
        const section = document.getElementById(id);
        // The headline, and with it everything a slide says in its main text and its windows.
        for (const node of section.querySelectorAll("h1, h2, h3, .lede, .win, .stat, .row, .node, .code, .fb, .rule-label")) {
          const box = node.getBoundingClientRect();
          if (box.width === 0) continue;
          for (const [selector, panel] of panels) {
            if (overlap(box, panel)) hits.push(`${id}: ${selector} covers ${node.tagName.toLowerCase()}.${node.className}`);
          }
        }
      }
      return { hits, seen };
    });
    assert.equal(report.seen.length, 36);
    assert.ok(report.seen.every((panels) => panels.includes(".top") && panels.includes(".tray")), "the overlay and the tray were on screen for the check");
    assert.ok(report.seen.some((panels) => panels.includes(".points")), "the talking points were on screen for the check");
    assert.deepEqual(report.hits, []);
  });
});

test("the interface is out of reach of the deck's stylesheet, and its text is large enough to read", async () => {
  await withStage(browser, {}, async (page, mock) => {
    await tickOnHook(page, mock);
    const look = await inUi(page, (root) => {
      const size = (selector) => parseFloat(getComputedStyle(root.querySelector(selector)).fontSize);
      return {
        // The deck gives every .chip a pixel font and every p 32 pixels. Nothing of that may leak in.
        font: getComputedStyle(root.querySelector(".bar .who")).fontFamily,
        sizes: [".heard .words", ".bar .who", ".bar .num", ".decision .text", ".points li", ".cell .score", ".pill.mode"].map(size),
        small: [".totals", ".decision .cost", ".cell .slot", ".group h4"].map(size),
        band: root.querySelector(".top").getBoundingClientRect().bottom,
        trayTop: root.querySelector(".tray").getBoundingClientRect().top,
        pointsTop: root.querySelector(".points").getBoundingClientRect().top,
        clipped: [".heard", ".decision"].filter((selector) => {
          const node = root.querySelector(selector);
          return node.scrollHeight > node.clientHeight + 1;
        }),
        lastBar: Math.max(...[...root.querySelectorAll(".bar .track")].map((track) => track.getBoundingClientRect().bottom)),
      };
    });
    assert.ok(!look.font.includes("VT323"), look.font);
    assert.ok(look.sizes.every((px) => px >= 19), `main text sizes: ${look.sizes}`);
    assert.ok(look.small.every((px) => px >= 16), `small text sizes: ${look.small}`);
    // Slides keep their content between y 128 and y 920 (measured over the whole deck).
    assert.ok(look.band <= 125, `the overlay band ends at ${look.band}`);
    assert.ok(look.trayTop >= 920, `the tray starts at ${look.trayTop}`);
    assert.ok(look.pointsTop >= 920, `the talking points start at ${look.pointsTop}`);
    assert.deepEqual(look.clipped, [], "nothing in the band is cut off");
    assert.ok(look.lastBar <= look.band, `the last bar ends at ${look.lastBar}, inside the band`);
  });
});
