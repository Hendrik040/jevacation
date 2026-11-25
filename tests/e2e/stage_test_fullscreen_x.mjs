/**
 * Escape in real full screen, with real key presses from the X server.
 *
 * In full screen that a page asked for, Chrome keeps Escape for itself unless the page locked the
 * key (stage/stage.js, lockEscape). Playwright's keyboard sends its keys past the browser's own
 * full screen handling, so only a key press from the window system shows whether a short Escape
 * reaches the page. This test therefore needs a headed Chromium on an X display and the XTEST
 * extension, reached from Python through ctypes. Without a display it skips itself; run it with
 *
 *     xvfb-run -a node --test stage_test_fullscreen_x.mjs
 */
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { fixtures, loadChromium, settle, startMock } from "./stage_mock.mjs";

const f = fixtures();

/** Press one key, or hold it down for `seconds` with the repeats a keyboard sends, through XTEST. */
const XKEY = String.raw`
import ctypes, sys, time
x11 = ctypes.CDLL("libX11.so.6"); xtst = ctypes.CDLL("libXtst.so.6")
x11.XOpenDisplay.restype = ctypes.c_void_p
x11.XStringToKeysym.restype = ctypes.c_ulong
x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
xtst.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
x11.XFlush.argtypes = [ctypes.c_void_p]
d = x11.XOpenDisplay(None)
if not d:
    sys.exit("no X display")
if len(sys.argv) < 2:
    sys.exit(0)
code = x11.XKeysymToKeycode(d, x11.XStringToKeysym(sys.argv[1].encode()))
seconds = float(sys.argv[2]) if len(sys.argv) > 2 else 0.05
xtst.XTestFakeKeyEvent(d, code, 1, 0); x11.XFlush(d)
end = time.time() + seconds
while time.time() < end:
    time.sleep(0.05)
    if seconds > 0.05:
        xtst.XTestFakeKeyEvent(d, code, 1, 0); x11.XFlush(d)
xtst.XTestFakeKeyEvent(d, code, 0, 0); x11.XFlush(d)
`;

function xkey(...args) {
  execFileSync("python3", ["-c", XKEY, ...args], { stdio: ["ignore", "pipe", "pipe"], timeout: 15000 });
}

/** Why this machine cannot run the test, or "" when it can. */
function missing() {
  if (!process.env.DISPLAY) return "no X display (run it under xvfb-run)";
  try {
    xkey();
  } catch (error) {
    return `no XTEST helper: ${String(error.stderr || error.message).trim().split("\n").pop()}`;
  }
  return "";
}

const why = missing();
let browser = null;
let launchError = "";

before(async () => {
  if (why) return;
  try {
    browser = await (await loadChromium()).launch({ headless: false });
  } catch (error) {
    launchError = String(error.message).split("\n")[0];
  }
});
after(async () => {
  await browser?.close();
});

test("in full screen entered with f, a short Escape reaches the page and holding Escape leaves full screen", { skip: why || false, timeout: 60000 }, async (t) => {
  if (!browser) {
    t.skip(`a headed Chromium could not start: ${launchError}`);
    return;
  }
  const mock = await startMock({ greet: [f.hello_simulated, f.show_cover, f.composed_none, f.status_qa] });
  const context = await browser.newContext({ viewport: null });
  try {
    await context.route((url) => url.hostname !== "127.0.0.1", (route) => route.fulfill({ status: 200, contentType: "text/css", body: "" }));
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", (error) => errors.push(String(error)));
    await page.goto(`${mock.url}/`);
    await page.waitForFunction(() => window.__stage?.state.synced === true && window.__stage.state.ready, null, { timeout: 10000 });
    await page.bringToFront();
    // The window must have the keyboard before the X server's keys can reach it.
    await page.mouse.click(5, 5);
    const fullScreen = () => page.evaluate(() => Boolean(document.fullscreenElement));
    const stage = (name) => page.evaluate((key) => window.__stage.state[key], name);

    xkey("f");
    await page.waitForFunction(() => Boolean(document.fullscreenElement), null, { timeout: 5000 });
    // The lock is asked for once full screen was granted. Give it a moment to take hold.
    await page.waitForTimeout(300);

    mock.send(f.composed_offer);
    await settle(page, mock);
    assert.ok(await stage("offer"));
    xkey("Escape");
    await page.waitForFunction(() => window.__stage.state.offer === null, null, { timeout: 5000 });
    assert.ok(mock.received.some((m) => m.type === "dismiss_composed"), "Escape sent the dismiss");
    await page.waitForTimeout(300);
    assert.equal(await fullScreen(), true, "a short Escape must not leave full screen");

    xkey("slash");
    await page.waitForFunction(() => window.__stage.state.typing === true, null, { timeout: 5000 });
    xkey("Escape");
    await page.waitForFunction(() => window.__stage.state.typing === false, null, { timeout: 5000 });
    assert.equal(await fullScreen(), true);

    await page.evaluate(() => window.__stage.press("?"));
    xkey("Escape");
    await page.waitForFunction(() => window.__stage.state.help === false, null, { timeout: 5000 });
    assert.equal(await fullScreen(), true);

    xkey("Escape", "3");
    await page.waitForFunction(() => !document.fullscreenElement, null, { timeout: 5000 });
    assert.deepEqual(errors, []);
  } finally {
    await context.close();
    await mock.close();
  }
});
