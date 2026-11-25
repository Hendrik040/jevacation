/**
 * Node tests of the stage page's pure functions that need no browser (stage/ui-model.js):
 * the line that sums up the slides a live window does not list.
 *
 * Run from the repository root: node --test tests/e2e/stage_test_model.mjs
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { answerRows, restLine } from "../../stage/ui-model.js";

const OUTLINE = ["cover", "hook", "why", "you", "map", "paradigm", "primitives"].map((id) => ({ id, title: id }));

/** A tick on "hook" in which the director names `started` and sums up `count` further slides whose highest is `max`. */
function tickWith(started, count, max, more = {}) {
  return {
    on_screen: "hook",
    next: "why",
    mode: "talk",
    answers: { still_on_topic: 0.3, started, started_rest: { count, max } },
    decision: { action: "stay" },
    tray: [],
    ...more,
  };
}

const SIX = [
  { slide: "why", p: 0.9 },
  { slide: "paradigm", p: 0.5 },
  { slide: "you", p: 0.4 },
  { slide: "map", p: 0.35 },
  { slide: "primitives", p: 0.3 },
  { slide: "cover", p: 0.2 },
];

test("the rest line counts the named slides a window leaves out, and its bound is above the highest of them", () => {
  // The director asks about 27 slides: it names six and sums up 21. The window on the fan-out slide
  // shows the slide on screen, the next one and one other.
  const tick = tickWith(SIX, 21, 0.03);
  const rows = answerRows(tick, {}, OUTLINE, 1);
  assert.deepEqual(rows.map((row) => `${row.word}: ${row.slide} ${row.p}`), ["stay: hook 0.3", "next: why 0.9", "skip: paradigm 0.5"]);
  // Not shown: you 0.40, map 0.35, primitives 0.30, cover 0.20 and the 21 that were summed up. The highest is 0.40.
  assert.equal(restLine(tick, rows), "+ 25 more slides under 0.41. Ready to show:");
});

test("with every named slide shown, the rest line is the director's own sum", () => {
  const tick = tickWith(SIX.slice(0, 2), 21, 0.03);
  const rows = answerRows(tick, {}, OUTLINE, 1);
  assert.equal(rows.length, 3);
  assert.equal(restLine(tick, rows), "+ 21 more slides under 0.04. Ready to show:");
  // Without rows, every named slide counts as shown.
  assert.equal(restLine(tickWith(SIX, 21, 0.03)), "+ 21 more slides under 0.04. Ready to show:");
});

test("the rest line says so when nothing is left out", () => {
  const tick = tickWith(SIX.slice(0, 2), 0, null);
  assert.equal(restLine(tick, answerRows(tick, {}, OUTLINE, 1)), "Every slide asked about is listed. Ready to show:");
});

test("one slide left out is one slide, and a missing bound is left out of the line", () => {
  const one = tickWith(SIX.slice(0, 3), 0, null);
  assert.equal(restLine(one, answerRows(one, {}, OUTLINE, 1)), "+ 1 more slide under 0.41. Ready to show:");
  const unknown = tickWith([{ slide: "why", p: 0.9 }, { slide: "paradigm", p: 0.5 }, { slide: "you" }], 2, null);
  assert.equal(restLine(unknown, answerRows(unknown, {}, OUTLINE, 1)), "+ 3 more slides. Ready to show:");
});

test("a next slide that the director did not name is shown from the tray and is not counted twice", () => {
  // The next slide ranks below the six leaders, so it is one of the 21 that were summed up.
  const named = SIX.filter((entry) => entry.slide !== "why").concat([{ slide: "ex-ui", p: 0.15 }]);
  const tick = tickWith(named, 21, 0.1, { tray: [{ slot: "next", slide: "why", score: 0.1 }] });
  const rows = answerRows(tick, {}, OUTLINE, 1);
  assert.deepEqual(rows.map((row) => `${row.word}: ${row.slide} ${row.p}`), ["stay: hook 0.3", "next: why 0.1", "skip: paradigm 0.5"]);
  // Not shown: five named slides (the highest is you at 0.40) and 20 of the 21 that were summed up.
  assert.equal(restLine(tick, rows), "+ 25 more slides under 0.41. Ready to show:");
});

test("in Q&A mode there is no next slide, and the window shows two others", () => {
  const tick = tickWith(SIX, 21, 0.03, { next: "", mode: "qa" });
  const rows = answerRows(tick, {}, OUTLINE, 2);
  assert.deepEqual(rows.map((row) => row.slide), ["hook", "why", "paradigm"]);
  assert.equal(restLine(tick, rows), "+ 25 more slides under 0.41. Ready to show:");
});

test("the bound is never below the highest of the slides that were summed up", () => {
  const tick = tickWith(SIX.slice(0, 4), 5, 0.6);
  assert.equal(restLine(tick, answerRows(tick, {}, OUTLINE, 1)), "+ 7 more slides under 0.61. Ready to show:");
});

test("values that are not what the director sends never throw", () => {
  for (const tick of [null, undefined, 3, "tick", [], {}, { answers: null }, { answers: { started: "x", started_rest: 7 } }]) {
    for (const rows of [undefined, null, "rows", 3, [], [null, 4, {}]]) {
      assert.equal(restLine(tick, rows), "Every slide asked about is listed. Ready to show:");
    }
  }
  const odd = tickWith([{ slide: "why", p: "high" }, null, 7, { p: 0.5 }], -3, "x");
  assert.equal(restLine(odd, []), "+ 4 more slides under 0.51. Ready to show:");
});
