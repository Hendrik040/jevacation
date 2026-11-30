// Tests for stage/review-core.js: the review page's logic that needs no browser.

import { test } from "node:test";
import assert from "node:assert/strict";

import { FRAME, boxOf, clip, cssPath, newNote, overlaps, slideCounts, thin, toFrame } from "../../stage/review-core.js";

test("the frame is 1920 by 1080", () => {
  assert.deepEqual(FRAME, { w: 1920, h: 1080 });
});

test("thin keeps both ends and drops points close to the last kept one", () => {
  const points = [[0, 0], [2, 0], [10, 0], [11, 0], [20.4, 0.6]];
  assert.deepEqual(thin(points), [[0, 0], [10, 0], [20, 1]]);
});

test("thin keeps the last point even when it is close", () => {
  assert.deepEqual(thin([[0, 0], [10, 0], [11, 0]]), [[0, 0], [10, 0], [11, 0]]);
});

test("thin clamps points into the frame", () => {
  assert.deepEqual(thin([[-5, 2000], [100, 100]]), [[0, 1080], [100, 100]]);
});

test("thin of one point gives that point twice, so a dot is a stroke", () => {
  assert.deepEqual(thin([[5, 5]]), [[5, 5], [5, 5]]);
});

test("boxOf is the smallest box around the points", () => {
  assert.deepEqual(boxOf([[10, 20], [30, 5]]), { x: 10, y: 5, w: 20, h: 15 });
});

test("overlaps counts touching boxes and not boxes apart", () => {
  const a = { x: 0, y: 0, w: 10, h: 10 };
  assert.equal(overlaps(a, { x: 10, y: 10, w: 5, h: 5 }), true);
  assert.equal(overlaps(a, { x: 5, y: 5, w: 1, h: 1 }), true);
  assert.equal(overlaps(a, { x: 11, y: 0, w: 5, h: 5 }), false);
  assert.equal(overlaps(a, { x: 0, y: 11, w: 5, h: 5 }), false);
});

test("toFrame turns a page point into frame coordinates", () => {
  assert.deepEqual(toFrame(480, 270, { left: 0, top: 0, width: 960, height: 540 }), { x: 960, y: 540 });
  assert.deepEqual(toFrame(110, 60, { left: 100, top: 50, width: 192, height: 108 }), { x: 100, y: 100 });
  assert.deepEqual(toFrame(-50, 9999, { left: 0, top: 0, width: 960, height: 540 }), { x: 0, y: 1080 });
});

test("cssPath names each step, with nth-of-type only when it is not the first", () => {
  assert.equal(
    cssPath([{ tag: "section", index: 1 }, { tag: "div", index: 2 }, { tag: "h1", index: 1 }]),
    "section > div:nth-of-type(2) > h1",
  );
  assert.equal(cssPath([]), "");
});

test("clip collapses whitespace and cuts long text with an ellipsis", () => {
  assert.equal(clip("a\n   b\t c "), "a b c");
  const long = clip("x".repeat(600));
  assert.equal(long.length, 500);
  assert.ok(long.endsWith("…"));
  assert.equal(clip("x".repeat(500)), "x".repeat(500));
  assert.equal(clip(null), "");
});

test("slideCounts counts open notes per slide and finds removed slides", () => {
  const notes = [
    { slide: "sec-limit", status: "open" },
    { slide: "sec-limit", status: "open" },
    { slide: "sec-limit", status: "done" },
    { slide: "gone", status: "open" },
    { slide: "gone", status: "done" },
    { slide: "also-gone", status: "done" },
  ];
  assert.deepEqual(slideCounts(notes, ["cover", "sec-limit"]), {
    open: { "sec-limit": 2, gone: 1 },
    removed: ["gone", "also-gone"],
  });
});

test("newNote builds the add payload and drops undefined fields", () => {
  const note = newNote("pin", "cover", { slide_title: "Cover", at: { x: 1, y: 2 }, comment: "c", under: undefined });
  assert.deepEqual(note, { slide: "cover", kind: "pin", slide_title: "Cover", at: { x: 1, y: 2 }, comment: "c" });
  assert.equal("under" in note, false);
});

// --- final review: no note may be lost by leaving the box or by a long scribble

import { capStroke, keepOnLeave, unsavedWork } from "../../stage/review-core.js";

test("capStroke keeps a stroke at or under the server's 5000 points, ends included", () => {
  const scribble = Array.from({ length: 40000 }, (_, i) => [(i * 37) % 1900, (i * 53) % 1070]);
  const kept = capStroke(scribble);
  assert.ok(kept.length <= 5000 && kept.length >= 2, String(kept.length));
  assert.deepEqual(kept[0], [0, 0]);
  assert.deepEqual(kept[kept.length - 1], scribble[scribble.length - 1]);
  const short = [[0, 0], [10, 0], [20, 0]];
  assert.deepEqual(capStroke(short), thin(short));
});

test("keepOnLeave saves a drawing always, and a pin or text change only when something was typed", () => {
  assert.equal(keepOnLeave({ kind: "stroke" }, ""), true);
  assert.equal(keepOnLeave({ kind: "pin" }, "  "), false);
  assert.equal(keepOnLeave({ kind: "pin" }, "a comment"), true);
  assert.equal(keepOnLeave({ kind: "text", target: { text_now: "Old" } }, "Old"), false);
  assert.equal(keepOnLeave({ kind: "text", target: { text_now: "Old" } }, "New"), true);
  assert.equal(keepOnLeave(null, "x"), false);
});

test("unsavedWork is true while a note is not on disk or is being typed", () => {
  assert.equal(unsavedWork([], null, ""), false);
  assert.equal(unsavedWork([{}], null, ""), true);
  assert.equal(unsavedWork([], { kind: "stroke" }, ""), true);
  assert.equal(unsavedWork([], { kind: "pin" }, "typed"), true);
  assert.equal(unsavedWork([], { kind: "pin" }, ""), false);
});
