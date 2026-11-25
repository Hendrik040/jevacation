// Takes the picture of the stage page that the README shows.
//
//   node tools/stage_shot.cjs docs/stage-simulated.png [slide id]
//
// It starts the real director with the simulated client (no API key, no request to TypeSafe),
// opens the real stage page, and speaks the rehearsal script up to the slide you name
// (default "why"). The speech is fed the way a recognizer delivers it: an interim text that
// grows at speaking pace, then a final. Whole lines sent one at a time rarely move the deck
// with the simulated client: that is one tick per line, the rules want the same answer on
// two ticks in a row, and word matching swings from one line to the next.
//
// Needs Playwright with Chromium, and `npm install` in tests/e2e for the WebSocket client.
// SPEED=2 speaks twice as fast.
const { spawn } = require("node:child_process");
const { existsSync, readFileSync } = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");

const REPO = path.resolve(__dirname, "..");
const WebSocket = require(path.join(REPO, "tests", "e2e", "node_modules", "ws"));

const PORT = Number(process.env.PORT || 8791);
const SPEED = Number(process.env.SPEED || 1);
const out = process.argv[2];
const upTo = process.argv[3] || "why";
if (!out) {
  console.error("Say where to write the picture: node tools/stage_shot.cjs docs/stage-simulated.png");
  process.exit(2);
}

const venvPython = path.join(REPO, ".venv", "bin", "python");
const python = process.env.PYTHON || (existsSync(venvPython) ? venvPython : "python3");
const parts = JSON.parse(readFileSync(path.join(REPO, "deck", "rehearsal.json"), "utf8")).parts;
if (!parts.some((part) => part.slide === upTo)) {
  console.error(`The rehearsal script has no part for the slide "${upTo}".`);
  process.exit(2);
}
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

(async () => {
  const director = spawn(
    python,
    ["-u", "-m", "director", "serve", "--simulate", "--no-record", "--port", String(PORT)],
    { cwd: REPO, stdio: "ignore" },
  );
  let browser = null;
  let failed = false;
  try {
    let up = false;
    for (let i = 0; i < 80 && !up; i++) {
      try {
        up = (await fetch(`http://127.0.0.1:${PORT}/api/health`)).ok;
      } catch {
        // Not listening yet.
      }
      if (!up) await sleep(250);
    }
    if (!up) throw new Error(`The director did not answer on port ${PORT}.`);

    browser = await chromium.launch();
    const page = await browser.newPage({ viewport: { width: 1280, height: 720 }, deviceScaleFactor: 2 });
    await page.goto(`http://127.0.0.1:${PORT}/`);
    await page.waitForFunction(() => window.__stage && window.__stage.state.synced, null, { timeout: 15000 });

    // A second page of the same director stands in for the microphone.
    const ws = new WebSocket(`ws://127.0.0.1:${PORT}/ws`, { origin: `http://127.0.0.1:${PORT}` });
    await new Promise((resolve, reject) => {
      ws.once("open", resolve);
      ws.once("error", reject);
    });
    ws.send(JSON.stringify({ type: "hello", page: "stage" }));
    let utterance = 0;
    const speak = async (sentence) => {
      utterance += 1;
      const words = sentence.split(/\s+/);
      for (let n = 2; n < words.length; n += 2) {
        const text = words.slice(0, n).join(" ");
        ws.send(JSON.stringify({ type: "transcript", text, final: false, utterance, source: "typed" }));
        await sleep(800 / SPEED);
      }
      ws.send(JSON.stringify({ type: "transcript", text: sentence, final: true, utterance, source: "typed" }));
      await sleep(400 / SPEED);
    };
    const onScreen = () => page.evaluate(() => window.__stage.state.slide);

    let arrived = false;
    for (const part of parts) {
      for (const sentence of part.say) {
        await speak(sentence);
        if (part.slide === upTo && (await onScreen()) === upTo) {
          arrived = true;
          break;
        }
      }
      console.log(`${part.slide} spoken; on screen: ${await onScreen()}`);
      if (arrived || part.slide === upTo) break;
    }
    await sleep(600);
    await page.screenshot({ path: path.resolve(out) });
    ws.close();
    if ((await onScreen()) !== upTo) {
      throw new Error(`The deck did not reach "${upTo}". The picture shows where it was.`);
    }
    console.log(`Wrote ${out}`);
  } catch (error) {
    failed = true;
    console.error(String(error && error.message ? error.message : error));
  } finally {
    if (browser) await browser.close();
    director.kill("SIGINT");
  }
  process.exit(failed ? 1 : 0);
})();
