// Tests for stage/edits.js: the parts that need no browser.

import { test } from "node:test";
import assert from "node:assert/strict";

import { applyEdits, editsOf, findByPath } from "../../stage/edits.js";

/** A stand-in for a section: elements are looked up by the selector the path turns into. */
function section(elements) {
  return { querySelector: (selector) => elements[selector] ?? null };
}

test("editsOf gives one slide's edits, outer elements first", () => {
  const edits = [
    { id: "e1", slide: "a", path: "section > div > p > b" },
    { id: "e2", slide: "b", path: "section > h1" },
    { id: "e3", slide: "a", path: "section > div" },
  ];
  assert.deepEqual(editsOf(edits, "a").map((edit) => edit.id), ["e3", "e1"]);
  assert.deepEqual(editsOf(edits, "c"), []);
});

test("findByPath looks an element up from the section, and refuses other paths", () => {
  const h1 = { innerHTML: "Old" };
  const root = section({ ":scope > div > h1": h1 });
  assert.equal(findByPath(root, "section > div > h1"), h1);
  assert.equal(findByPath(root, "section"), root);
  assert.equal(findByPath(root, "div > h1"), null);
  assert.equal(findByPath(root, "section > p"), null);
  assert.equal(findByPath(null, "section > h1"), null);
});

test("an edit is applied only while its element still reads what it was made on", () => {
  const fits = { innerHTML: "Old" };
  const rebuilt = { innerHTML: "Rewritten since" };
  const already = { innerHTML: "New" };
  const root = section({ ":scope > h1": fits, ":scope > h2": rebuilt, ":scope > h3": already });
  const doc = { createElement: () => ({ set innerHTML(html) { this.html = html; }, get innerHTML() { return this.html; }, content: { querySelectorAll: () => [] } }) };
  const result = applyEdits(root, [
    { id: "e1", path: "section > h1", before: "Old", html: "New" },
    { id: "e2", path: "section > h2", before: "Old", html: "New" },
    { id: "e3", path: "section > h3", before: "Old", html: "New" },
    { id: "e4", path: "section > h4", before: "Old", html: "New" },
  ], doc);
  assert.deepEqual(result, { applied: ["e1", "e3"], stale: ["e2", "e4"] });
  assert.equal(fits.innerHTML, "New");
  assert.equal(rebuilt.innerHTML, "Rewritten since");
});
