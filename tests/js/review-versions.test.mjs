// Tests for the version helpers of the review page (stage/review-core.js).

import { test } from "node:test";
import assert from "node:assert/strict";

import { cutsOf, versionLabel, versionNumbers } from "../../stage/review-core.js";

const DOC = { versions: [{ number: 3, cut: ["b"] }, { number: 2, cut: ["a", "gone"] }] };
const IDS = ["a", "b", "c", "d"];

test("version 1 is always there and comes first, the others in order", () => {
  assert.deepEqual(versionNumbers({ versions: [] }), [1]);
  assert.deepEqual(versionNumbers(DOC), [1, 2, 3]);
});

test("version 1 cuts nothing, and an unknown version cuts nothing", () => {
  assert.deepEqual([...cutsOf(DOC, 1)], []);
  assert.deepEqual([...cutsOf(DOC, 9)], []);
  assert.deepEqual([...cutsOf(DOC, 2)].sort(), ["a", "gone"]);
});

test("a version's label counts the slides it keeps of the deck as it is now", () => {
  assert.equal(versionLabel(DOC, 1, IDS), "Version 1 · all 4 slides");
  assert.equal(versionLabel(DOC, 2, IDS), "Version 2 · 3 of 4 slides");
  assert.equal(versionLabel(DOC, 3, IDS), "Version 3 · 3 of 4 slides");
});
