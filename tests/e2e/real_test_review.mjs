/**
 * The review page against the real director (simulated Jev): a pin and a slide note are saved to
 * the notes file given with --notes, survive a reload, and a note marked done in the file shows as
 * done when the page gets the focus. The page never opens the director's WebSocket.
 *
 * Run from the repository root:  node --test tests/e2e/real_test_review.mjs
 */
import { test, after } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { browser, closeBrowser, collectProblems, startDirector, stopAll } from "./real_kit.mjs";

after(async () => {
  await closeBrowser();
  await stopAll();
});

const notesOf = (file) => JSON.parse(readFileSync(file, "utf8")).notes;

test("notes made on the review page land in the notes file and come back", async () => {
  const notes = path.join(mkdtempSync(path.join(os.tmpdir(), "review-")), "notes.json");
  const director = await startDirector({ extraArgs: ["--notes", notes] });
  const b = await browser();
  const context = await b.newContext({ viewport: { width: 1600, height: 900 }, deviceScaleFactor: 1 });
  await context.route(
    (url) => !["127.0.0.1", "localhost"].includes(url.hostname),
    (route) => route.fulfill({ status: 200, contentType: "text/css", body: "" }),
  );
  const page = await context.newPage();
  const problems = collectProblems(page);
  const sockets = [];
  page.on("websocket", (socket) => sockets.push(socket.url()));
  await page.goto(`${director.url}/review#sec-middle`);
  await page.waitForFunction(() => window.__review?.state.ids.length > 0 && window.__review.state.slide === "sec-middle");

  // A pin in the middle of the slide.
  const ink = await page.locator("#ink").boundingBox();
  await page.mouse.click(ink.x + ink.width / 2, ink.y + ink.height / 2);
  await page.keyboard.type("a pin from the test");
  await page.keyboard.press("Enter");
  await page.waitForFunction(() => window.__review.state.notes.length === 1);

  // A note on the whole slide.
  await page.fill("#slide-note-text", "a slide note from the test");
  await page.click("#slide-note button[type=submit]");
  await page.waitForFunction(() => window.__review.state.notes.length === 2);

  const saved = notesOf(notes);
  assert.deepEqual(saved.map((n) => [n.id, n.kind, n.slide, n.status]), [["n1", "pin", "sec-middle", "open"], ["n2", "slide", "sec-middle", "open"]]);
  assert.equal(saved[0].comment, "a pin from the test");
  assert.ok(saved[0].at.x > 900 && saved[0].at.x < 1020 && saved[0].at.y > 480 && saved[0].at.y < 600, JSON.stringify(saved[0].at));

  // Claude marks the pin done in the file; the page shows it when it gets the focus.
  const doc = JSON.parse(readFileSync(notes, "utf8"));
  doc.notes[0].status = "done";
  doc.notes[0].reply = "done in the test";
  writeFileSync(notes, JSON.stringify(doc));
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await page.waitForFunction(() => window.__review.state.notes[0]?.status === "done");
  await page.check("#show-done");
  assert.match(await page.locator("#notes-list").innerText(), /done in the test/);

  // A reload shows the same notes.
  await page.reload();
  await page.waitForFunction(() => window.__review?.state.notes.length === 2);

  assert.deepEqual(sockets, [], "the review page must not open the director's WebSocket");
  problems.assertNone("the review page");
  await context.close();
});
