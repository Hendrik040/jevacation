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
