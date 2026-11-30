// Tests for stage/ui-audience.js: which page is the audience window, and which keys it takes.
// Run with `node --test tests/js/` (tests/integration/test_js.py runs it with the Python suite).

import { test } from "node:test";
import assert from "node:assert/strict";

import { AUDIENCE_URL, audienceAllows, isAudience } from "../../stage/ui-audience.js";

test("the audience window is the page opened with ?audience", () => {
  for (const search of ["?audience", "?audience=1", "?stt=chrome&audience", "audience"]) {
    assert.equal(isAudience(search), true, search);
  }
  for (const search of ["", "?", "?audiences", "?x=audience", undefined, null]) {
    assert.equal(isAudience(search), false, String(search));
  }
});

test("the audience window takes the slide keys and full screen", () => {
  for (const key of ["ArrowRight", "ArrowLeft", "PageDown", "PageUp", "Home", "End", "f", "F"]) {
    assert.equal(audienceAllows(key), true, key);
  }
});

test("the audience window ignores every key that changes the talk or opens a box", () => {
  for (const key of [" ", "Spacebar", "q", "m", "/", "Enter", "c", "x", "Escape", "o", "t", "a", "?", "p"]) {
    assert.equal(audienceAllows(key), false, key);
  }
});

test("the presenter opens the audience window at /?audience", () => {
  assert.equal(AUDIENCE_URL, "/?audience");
  assert.equal(isAudience(new URL(AUDIENCE_URL, "http://localhost").search), true);
});

// --- final review: a second `a` must not reload the projector window

import { openAudience } from "../../stage/ui-audience.js";

function fakeOpen(existing) {
  const calls = [];
  const open = (url, name, features) => {
    calls.push([url, name, features]);
    return existing;
  };
  return { open, calls };
}

test("a second press focuses the audience window that is open, without loading it again", () => {
  let focused = 0;
  const win = { closed: false, location: { search: "?audience", href: "http://localhost:8765/?audience" }, focus: () => (focused += 1) };
  const { open, calls } = fakeOpen(win);
  assert.equal(openAudience(open), win);
  assert.equal(win.location.href, "http://localhost:8765/?audience", "the window must not be sent anywhere");
  assert.equal(focused, 1);
  assert.deepEqual(calls, [["", "jev-audience", "popup,width=1280,height=720"]], "only an empty url looks the window up");
});

test("the first press loads the audience page into the new, empty window", () => {
  const win = { closed: false, location: { search: "", href: "about:blank" }, focus() {} };
  const { open } = fakeOpen(win);
  openAudience(open);
  assert.equal(win.location.href, AUDIENCE_URL);
});

test("a blocked window is reported as null", () => {
  assert.equal(openAudience(fakeOpen(null).open), null);
});
