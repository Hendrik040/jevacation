/**
 * The stage page and a director that is away, comes back, speaks another version, sends nonsense,
 * or has no speech-to-text module. Through all of it the slide keys must keep working.
 *
 * Run from the repository root:  node --test tests/e2e/stage_test_*.mjs
 */
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import { fixtures, inUi, loadChromium, settle, shot, stateOf, waitUi, withStage } from "./stage_mock.mjs";
import { RETRY_PAUSES_MS, retryPause, socketUrl } from "../../stage/ui-socket.js";
import { speechOptions } from "../../stage/ui-speech.js";

const f = fixtures();
let browser;

before(async () => {
  browser = await (await loadChromium()).launch();
});
after(async () => {
  await browser?.close();
});

function shownIn(page, selector) {
  return inUi(page, (root, sel) => getComputedStyle(root.querySelector(sel)).display !== "none", selector);
}

test("the pauses between attempts to reconnect grow from half a second to five seconds and stay there", () => {
  assert.deepEqual(RETRY_PAUSES_MS, [500, 1000, 2000, 4000, 5000]);
  assert.deepEqual([0, 1, 2, 3, 4, 5, 99].map(retryPause), [500, 1000, 2000, 4000, 5000, 5000, 5000]);
  assert.equal(retryPause(-3), 500);
  assert.equal(retryPause(Number.NaN), 500);
  assert.equal(retryPause(undefined), 500);
  assert.equal(retryPause(1.9), 1000);
  assert.equal(socketUrl({ protocol: "http:", host: "127.0.0.1:8765" }), "ws://127.0.0.1:8765/ws");
  assert.equal(socketUrl({ protocol: "https:", host: "stage.example" }), "wss://stage.example/ws");
});

test("the page address chooses the speech engine, and a typo falls back to the default", () => {
  assert.deepEqual(speechOptions(""), { engine: "chrome", whisperUrl: "ws://localhost:8000/asr" });
  assert.deepEqual(speechOptions(undefined), { engine: "chrome", whisperUrl: "ws://localhost:8000/asr" });
  assert.deepEqual(speechOptions("?stt=chrome"), { engine: "chrome", whisperUrl: "ws://localhost:8000/asr" });
  assert.deepEqual(speechOptions("?stt=whisper"), { engine: "whisper", whisperUrl: "ws://localhost:8000/asr" });
  assert.deepEqual(speechOptions("?stt=WHISPER&whisper=wss://box.local:9/asr"), { engine: "whisper", whisperUrl: "wss://box.local:9/asr" });
  assert.deepEqual(speechOptions("?stt=wisper"), { engine: "chrome", whisperUrl: "ws://localhost:8000/asr" });
  assert.deepEqual(speechOptions("?stt=whisper&whisper=http://box/asr"), { engine: "whisper", whisperUrl: "ws://localhost:8000/asr" });
  assert.deepEqual(speechOptions("?stt=whisper&whisper=javascript:alert(1)"), { engine: "whisper", whisperUrl: "ws://localhost:8000/asr" });
  assert.deepEqual(speechOptions("?stt=&whisper="), { engine: "chrome", whisperUrl: "ws://localhost:8000/asr" });
});

test("when the director goes away an offline badge appears, the keys keep working, and once it is back it learns the slide they left on screen", async () => {
  // Chrome itself logs every refused attempt to reconnect. That is the scenario, not a fault of the page.
  await withStage(browser, { expected: /^console error: WebSocket connection to '[^']+' failed/ }, async (page, mock) => {
    assert.equal(await shownIn(page, ".pill.offline"), false);
    mock.send(f.show_hook);
    mock.send(f.tick_advance);
    mock.send(f.composed_offer);
    await settle(page, mock);
    assert.equal(await page.evaluate(() => window.__stage.state.tick.n), 7);

    mock.refuse(true);
    mock.drop();
    await waitUi(page, (root) => getComputedStyle(root.querySelector(".pill.offline")).display !== "none");
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.offline").textContent), "Director offline");
    assert.equal(await stateOf(page, "synced"), false);
    // The last answers are old news now: they are dimmed, and the place of the decision says why.
    assert.equal(
      await inUi(page, (root) => root.querySelector(".decision .text").textContent),
      "offline: No answers arrive while the director is offline. The slide keys still work.",
    );
    assert.equal(await inUi(page, (root) => root.querySelector(".decision .cost").textContent), "");
    assert.equal(await inUi(page, (root) => getComputedStyle(root.querySelector(".bars")).opacity), "0.35");
    assert.equal(await inUi(page, (root) => getComputedStyle(root.querySelector(".heard .words")).opacity), "0.35");
    await shot(page, "stage-offline");

    // Every key still works. Nothing can be sent, and nothing throws.
    const sentBefore = mock.received.length;
    await page.keyboard.press("ArrowRight");
    assert.equal(await stateOf(page, "slide"), "why");
    await page.keyboard.press("End");
    assert.equal(await stateOf(page, "slide"), "wrap");
    await page.keyboard.press("Home");
    await page.keyboard.press("PageDown");
    assert.equal(await stateOf(page, "slide"), "hook");
    await page.keyboard.press("Space");
    assert.equal(await stateOf(page, "paused"), true);
    await page.keyboard.press("q");
    assert.equal(await stateOf(page, "mode"), "qa");
    await page.keyboard.press("o");
    assert.equal(await shownIn(page, ".top"), false);
    assert.equal(await shownIn(page, ".pill.offline"), true, "the offline badge stays with the overlay off");
    await page.keyboard.press("o");
    await page.keyboard.press("t");
    assert.equal(await shownIn(page, ".tray"), false);
    await page.keyboard.press("t");
    await page.keyboard.press("?");
    assert.equal(await shownIn(page, ".help"), true);
    await page.keyboard.press("?");
    await page.keyboard.press("Enter");
    assert.equal(await stateOf(page, "slide"), "composed", "the waiting composed slide can still be shown");
    await page.keyboard.press("ArrowLeft");
    assert.equal(await stateOf(page, "slide"), "hook");

    // A typed line cannot be sent. The box says so and keeps the line.
    await page.keyboard.press("/");
    await page.keyboard.type("is anybody there");
    await page.keyboard.press("Enter");
    assert.equal(await inUi(page, (root) => root.querySelector(".typebox .note").textContent), "The director is offline. This line was not sent.");
    assert.equal(await inUi(page, (root) => root.querySelector(".typebox input").value), "is anybody there");
    await page.keyboard.press("Escape");
    assert.equal(await page.evaluate(() => window.__stage.say("lost")), 0);

    // The page keeps trying, with pauses that grow.
    const deadline = Date.now() + 8000;
    while (mock.attempts.length < 3 && Date.now() < deadline) await new Promise((resolve) => setTimeout(resolve, 50));
    assert.ok(mock.attempts.length >= 3, `the page tried to reconnect ${mock.attempts.length} times`);
    const [a, b, c] = mock.attempts;
    assert.ok(b - a >= 900 && b - a < 1900, `second pause was ${b - a} ms`);
    assert.ok(c - b >= 1900 && c - b < 3200, `third pause was ${c - b} ms`);
    assert.equal(mock.received.length, sentBefore, "nothing was sent while the director was away");

    // The director is back. It never heard the slide keys, so its slide is not where the presenter
    // is: the page keeps "hook" and reports it. Mode and pause state are the director's, as always.
    mock.greet = [f.hello_on_map, f.show_map, f.composed_none, f.status_paused];
    mock.refuse(false);
    await page.waitForFunction(() => window.__stage.state.synced === true, null, { timeout: 9000 });
    await page.waitForFunction(() => window.__stage.state.keysPending === 0, null, { timeout: 4000 });
    await settle(page, mock);
    assert.equal(mock.hellos, 2);
    // Both hellos carry the id of this load of the page, so the director knows the same page is back
    // and goes on with the sentence it was hearing instead of hearing it again from a new speaker.
    const loadId = await stateOf(page, "loadId");
    assert.match(loadId, /^[A-Za-z0-9_-]{8,64}$/);
    assert.deepEqual(
      mock.received.filter((message) => message.type === "hello"),
      [{ type: "hello", page: "stage", load: loadId }, { type: "hello", page: "stage", load: loadId }],
    );
    assert.deepEqual(mock.received.slice(sentBefore), [
      { type: "hello", page: "stage", load: loadId },
      { type: "key", action: "goto", slide: "hook" },
    ]);
    assert.equal(await stateOf(page, "slide"), "hook", "the director's slide did not replace the one the keys chose");
    assert.equal(await stateOf(page, "mode"), "talk", "the status after hello wins over hello's own mode");
    assert.equal(await stateOf(page, "paused"), true);
    assert.equal(await stateOf(page, "tick"), null, "a tick from before the break is not kept");
    assert.equal(await stateOf(page, "offer"), null);
    assert.equal(await shownIn(page, ".pill.offline"), false);
    assert.equal(await inUi(page, (root) => root.querySelector(".decision .text").textContent), "No decision yet.");
    assert.equal(await inUi(page, (root) => getComputedStyle(root.querySelector(".bars")).opacity), "1");

    // And the page talks to the director again.
    const from = mock.received.length;
    await page.keyboard.press("ArrowRight");
    assert.deepEqual(await mock.waitFor((m) => m.type === "key", 4000, from), { type: "key", action: "next", slide: "why" });
  });
});

test("a page that is loaded again says hello with a new id", async () => {
  await withStage(browser, {}, async (page, mock) => {
    await settle(page, mock);
    const first = await stateOf(page, "loadId");
    await page.reload();
    await page.waitForFunction(() => window.__stage?.state.synced === true, null, { timeout: 9000 });
    const second = await stateOf(page, "loadId");
    assert.match(second, /^[A-Za-z0-9_-]{8,64}$/);
    assert.notEqual(second, first, "a page that was loaded again is a new speaker to the director");
    assert.deepEqual(
      mock.received.filter((message) => message.type === "hello").map((message) => message.load),
      [first, second],
    );
  });
});

test("a director that never answers hello gets no other message, and what it sends is not applied", async () => {
  await withStage(browser, { greet: null, synced: false }, async (page, mock) => {
    await mock.waitFor((m) => m.type === "hello");
    mock.send(f.show_why);
    mock.send(f.tick_advance);
    mock.send(f.status_manual);
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "cover");
    assert.equal(await stateOf(page, "tick"), null);
    assert.equal(await stateOf(page, "manual"), false);
    await page.keyboard.press("ArrowRight");
    assert.equal(await stateOf(page, "slide"), "hook", "the keys work all the same");
    assert.equal(await page.evaluate(() => window.__stage.say("hello")), 0);
    await new Promise((resolve) => setTimeout(resolve, 150));
    assert.deepEqual(mock.received, [{ type: "hello", page: "stage", load: await stateOf(page, "loadId") }]);
  });
});

for (const [name, version] of [["2", 2], ["0", 0], ['the text "1"', "1"], ["nothing", undefined], ["null", null]]) {
  test(`a hello with version ${name} is refused with a clear message, and the keys keep working`, async () => {
    const hello = { ...f.hello, jev: "simulated" };
    if (version === undefined) delete hello.version;
    else hello.version = version;
    await withStage(browser, { greet: [hello, f.show_why, f.tick_advance, f.status_manual], synced: false }, async (page, mock) => {
      await waitUi(page, (root) => getComputedStyle(root.querySelector(".fatal")).display !== "none");
      const text = await inUi(page, (root) => root.querySelector(".fatal").textContent);
      assert.ok(text.startsWith("This page and the director do not speak the same version."), text);
      assert.ok(text.includes("The page speaks version 1"), text);
      assert.ok(text.includes(`the director sent version ${JSON.stringify(version ?? null)}.`), text);
      assert.ok(!text.includes("—"), "no em-dash in text a person sees");
      // Nothing that director said is on screen.
      assert.equal(await stateOf(page, "slide"), "cover");
      assert.equal(await stateOf(page, "tick"), null);
      assert.equal(await stateOf(page, "synced"), false);
      assert.equal(await stateOf(page, "jev"), "");
      assert.equal(await shownIn(page, ".pill.manual"), false);
      await page.keyboard.press("ArrowRight");
      assert.equal(await stateOf(page, "slide"), "hook");
      await page.keyboard.press("End");
      assert.equal(await stateOf(page, "slide"), "wrap");
      assert.equal(await page.evaluate(() => window.__stage.say("hello")), 0);
      assert.ok(mock.received.every((m) => m.type === "hello"), JSON.stringify(mock.received));
      if (version === 2) await shot(page, "stage-wrong-version");
    });
  });
}

test("after a refused version the page tries again, and a director with the right version is accepted", async () => {
  await withStage(browser, { greet: [{ ...f.hello, version: 3 }], synced: false }, async (page, mock) => {
    await waitUi(page, (root) => getComputedStyle(root.querySelector(".fatal")).display !== "none");
    mock.greet = [f.hello, f.show_why, f.composed_none, f.status_ok];
    await page.waitForFunction(() => window.__stage.state.synced === true, null, { timeout: 9000 });
    await settle(page, mock);
    assert.equal(await shownIn(page, ".fatal"), false);
    assert.equal(await stateOf(page, "slide"), "why");
    assert.ok(mock.hellos >= 2);
  });
});

test("without the speech-to-text module the page says so and everything else keeps working", async () => {
  const missing = /stage\/stt\/index\.js$|^console error: Failed to load resource: the server responded with a status of 404/;
  await withStage(browser, { stt: "missing", expected: missing }, async (page, mock) => {
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.mic").textContent), "Microphone off");
    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "unavailable");
    assert.equal(await inUi(page, (root) => root.querySelector(".pill.mic").textContent), "speech-to-text not available");
    assert.equal(await shownIn(page, ".pill.mic"), true);
    // Pressing again tries again and ends the same way, without an error.
    await page.keyboard.press("m");
    await page.waitForFunction(() => window.__stage.state.mic.state === "unavailable");

    await page.keyboard.press("ArrowRight");
    assert.equal(await stateOf(page, "slide"), "hook");
    assert.deepEqual(await mock.waitFor((m) => m.type === "key"), { type: "key", action: "next", slide: "hook" });
    assert.equal(await page.evaluate(() => window.__stage.say("typed instead")), 1);
    assert.deepEqual(await mock.waitFor((m) => m.type === "transcript"), { type: "transcript", text: "typed instead", final: true, utterance: 1, source: "typed" });
    mock.send(f.tick_advance);
    await settle(page, mock);
    assert.equal(await page.evaluate(() => window.__stage.state.tick.n), 7);
  });
});

test("nonsense from the director is ignored and never breaks the page", async () => {
  // The hostile slide below carries an image with a broken address, on purpose.
  const brokenImage = /\/x$|^console error: Failed to load resource: the server responded with a status of 404/;
  await withStage(browser, { expected: brokenImage }, async (page, mock) => {
    mock.sendRaw("this is not JSON");
    mock.sendRaw("[1,2,3]");
    mock.sendRaw("null");
    mock.sendRaw('"text"');
    const junk = [
      {},
      { type: 7 },
      { type: "unknown" },
      { type: "show" },
      { type: "show", slide: 12 },
      { type: "show", slide: "composed", html: "<p>no section here</p>" },
      { type: "show", slide: "composed", html: 5 },
      { type: "composed" },
      { type: "composed", offer: 5 },
      { type: "composed", offer: { html: 7, expires_in_s: "soon", blocks: "x" } },
      { type: "status" },
      { type: "status", state: 3, mode: "party", paused: "yes", detail: 9, errors: -1 },
      { type: "tick" },
      { type: "tick", answers: "yes", points: "none", tray: 5, decision: null, totals: null, hold_s: "long", just_said: 9 },
      { type: "tick", answers: { started: [null, 5, { slide: 3, p: "high", ticks: -2 }], started_rest: null }, points: [null, { id: 4 }], tray: [null, { slot: "weird" }], decision: { rule: 5 } },
      { type: "tick", on_screen: "cover", next: "hook", answers: { still_on_topic: 7, started: [{ slide: "hook", p: -3, ticks: 1e9 }] }, tray: [], points: [] },
    ];
    for (const message of junk) mock.send(message);
    await settle(page, mock);
    assert.deepEqual(page.errors, []);
    assert.equal(await stateOf(page, "slide"), "cover");
    assert.equal(await stateOf(page, "mode"), "talk");
    assert.equal(await stateOf(page, "paused"), false);
    // A probability outside 0 to 1 is drawn inside the bar, never outside it.
    const widths = await inUi(page, (root) => [...root.querySelectorAll(".bar .fill")].map((fill) => fill.style.width));
    assert.deepEqual(widths, ["100%", "0%"]);
    const dots = await inUi(page, (root) => root.querySelectorAll(".bar .dots i").length);
    assert.equal(dots, 2, "a huge count of ticks draws only the dots the rule needs");

    // A slide from the director may carry a script. It must not run.
    const evil = f.show_composed.html.replace("<h2>", '<h2 onclick="window.__pwned = 1"><script>window.__pwned = 2</script><img src="x" onerror="window.__pwned = 3">');
    mock.send({ ...f.show_composed, html: evil });
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "composed");
    await page.evaluate(() => document.querySelector("#composed h2").click());
    await new Promise((resolve) => setTimeout(resolve, 100));
    assert.equal(await page.evaluate(() => window.__pwned), undefined);
    assert.equal(await page.evaluate(() => document.querySelectorAll("#composed script, #composed [onclick], #composed [onerror]").length), 0);

    // And a real message still works afterwards: a show, and a tick about the slide it showed.
    mock.send(f.show_hook);
    mock.send(f.tick_stay);
    await settle(page, mock);
    assert.equal(await stateOf(page, "slide"), "hook");
    assert.equal(await inUi(page, (root) => root.querySelector(".decision .text").textContent), "still_on_topic: The presenter is still on this slide's topic.");
    assert.deepEqual(page.errors, []);
  });
});
