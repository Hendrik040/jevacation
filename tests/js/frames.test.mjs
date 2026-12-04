// Tests for stage/ui-model.js localFrame: which embedded page a slide may show. The stage removes every
// iframe of a slide except one that shows a page served on this machine (the siege page of siege-run,
// http://127.0.0.1:8770/siege/...). Run with `node --test tests/js/`.

import { test } from "node:test";
import assert from "node:assert/strict";

import { localFrame } from "../../stage/ui-model.js";

test("a page served on this machine over http may be shown", () => {
  const siege = "http://127.0.0.1:8770/siege/?round=live/2026-12-03-jev-v2&view=talk";
  assert.equal(localFrame(siege), siege);
  assert.equal(localFrame("http://localhost:8770/siege/"), "http://localhost:8770/siege/");
  assert.equal(localFrame("http://127.0.0.1/"), "http://127.0.0.1/");
});

test("anything else is not shown", () => {
  for (const src of [
    "https://example.com/", "http://example.com/", "http://127.0.0.1.example.com/", "http://localhost.example.com:8770/",
    "javascript:alert(1)", "data:text/html,<b>x</b>", "file:///etc/passwd", "//127.0.0.1:8770/", "/siege/",
    "http://user@127.0.0.1:8770/", "http://10.0.0.1:8770/", "", null, undefined, 42,
  ]) {
    assert.equal(localFrame(src), null, String(src));
  }
});
