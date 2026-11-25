/**
 * Browser tests of stage/stt/whisper.js against a fake WhisperLiveKit server.
 *
 * The page runs in Chromium with its fake microphone, which produces a steady beep, and
 * the server is a small WebSocket server that speaks WhisperLiveKit's protocol as far as
 * the adapter uses it. A real Whisper server cannot run here.
 *
 * Run from the repository root: node --test "tests/e2e/stt_*.mjs"
 */
import assert from "node:assert/strict";
import { after, before, describe, test } from "node:test";

import { WebSocketServer } from "ws";

import { beginStart, createInPage, loadChromium, serveStage, waitFor } from "./stt_support.mjs";

const GOOD_CONFIG = {
  type: "config",
  useAudioWorklet: true,
  mode: "full",
  context: { supported: true, maxCharacters: 1000, backend: "faster-whisper" },
};

/**
 * Start a fake WhisperLiveKit server on a free port.
 *
 * Every connection is recorded with its query, the binary frames it received and whether
 * the end-of-audio frame arrived. `options.config` is the first message (null sends none),
 * and `options.onEnd(connection)` decides what happens when the audio ends. By default
 * the server then answers "ready_to_stop", like the real one.
 */
async function startFakeWhisper(options = {}) {
  const wss = new WebSocketServer({
    port: 0,
    host: "127.0.0.1",
    // WhisperLiveKit 0.2.28 closes before accepting when the token is wrong or the server is
    // full, which a browser sees as a failed handshake (HTTP 403), never as a close code.
    verifyClient: (_info, done) => (server.refuse ? done(false, 403) : done(true)),
  });
  await new Promise((resolve) => wss.once("listening", resolve));
  const server = {
    url: `ws://localhost:${wss.address().port}/asr`,
    connections: [],
    config: options.config === undefined ? GOOD_CONFIG : options.config,
    refuse: false,
    // Like the real server: the rest of the transcript, then ready_to_stop, then a normal close.
    onEnd:
      options.onEnd ||
      ((connection) => {
        connection.send({ type: "ready_to_stop" });
        connection.close(1000);
      }),
    last: () => server.connections.at(-1),
    close: () =>
      new Promise((resolve) => {
        for (const client of wss.clients) client.terminate();
        wss.close(() => resolve());
      }),
  };
  wss.on("connection", (socket, request) => {
    const connection = {
      path: request.url,
      query: new URL(request.url, "ws://localhost").searchParams,
      at: Date.now(),
      frames: [],
      texts: [],
      ended: false,
      framesAfterEnd: 0,
      closed: false,
      closeCode: null,
      send: (message) => socket.send(JSON.stringify(message)),
      close: (code = 1000) => socket.close(code),
      terminate: () => socket.terminate(),
    };
    server.connections.push(connection);
    socket.on("message", (data, isBinary) => {
      if (!isBinary) {
        connection.texts.push(data.toString());
        return;
      }
      if (connection.ended) connection.framesAfterEnd += 1;
      if (data.length === 0) {
        connection.ended = true;
        server.onEnd(connection);
        return;
      }
      connection.frames.push({ at: Date.now(), data: Buffer.from(data) });
    });
    socket.on("close", (code) => {
      connection.closed = true;
      connection.closeCode = code;
    });
    if (server.config) connection.send(server.config);
  });
  return server;
}

/** Build a full-mode update the way WhisperLiveKit sends it. */
function update(lines, buffer = "", extra = {}) {
  return {
    status: "active_transcription",
    lines: lines.map((line) =>
      typeof line === "string" ? { speaker: 1, text: line, start: "0:00:00", end: "0:00:02" } : line,
    ),
    buffer_transcription: buffer,
    buffer_diarization: "",
    buffer_translation: "",
    remaining_time_transcription: 0.3,
    remaining_time_diarization: 0,
    ...extra,
  };
}

let browser;
let site;

before(async () => {
  const chromium = await loadChromium();
  browser = await chromium.launch({
    args: [
      "--use-fake-device-for-media-stream",
      "--use-fake-ui-for-media-stream",
      "--autoplay-policy=no-user-gesture-required",
    ],
  });
  site = await serveStage();
});

after(async () => {
  await browser?.close();
  await site?.close();
});

/** Open a fresh page, create a whisper adapter for `server` and run `body`. */
async function withAdapter(server, options, body) {
  const context = await browser.newContext();
  const page = await context.newPage();
  const pageErrors = [];
  page.on("pageerror", (error) => pageErrors.push(String(error)));
  try {
    await page.goto(site.url);
    await createInPage(page, "whisper", { url: server ? server.url : undefined, ...options });
    await body(page);
    assert.deepEqual(pageErrors, [], "the page reported no uncaught errors");
  } finally {
    await context.close();
    if (server) await server.close();
  }
}

const events = (page) => page.evaluate(() => window.events);
const statuses = (page) => page.evaluate(() => window.statuses);
const lastStatus = async (page) => (await statuses(page)).at(-1);
const startOutcome = (page) => page.evaluate(() => window.startOutcome);

/** Start the adapter and wait until start() has resolved or rejected. */
async function start(page) {
  await beginStart(page);
  return waitFor(async () => {
    const outcome = await startOutcome(page);
    return outcome !== "pending" && outcome;
  }, "start() to settle");
}

/** Wait until the page has received at least `count` transcript events, and return them all. */
function eventsAtLeast(page, count) {
  return waitFor(async () => {
    const list = await events(page);
    return list.length >= count && list;
  }, `${count} transcript events`);
}

describe("whisper adapter: connecting", () => {
  test("the address carries the language, full mode and the phrases as context", async () => {
    const server = await startFakeWhisper();
    await withAdapter(
      server,
      { lang: "en-US", phrases: ["Jev", "Noul", "speculative fan-out", "Größe & 日本語"] },
      async (page) => {
        assert.equal(await start(page), "resolved");
        const { path, query } = server.last();
        assert.equal(query.get("language"), "en");
        assert.equal(query.get("mode"), "full");
        assert.equal(query.get("context"), "Jev, Noul, speculative fan-out, Größe & 日本語");
        assert.match(path, /^\/asr\?language=en&mode=full&context=Jev%2C%20Noul%2C%20speculative%20fan-out%2C%20/);
        assert.deepEqual(await lastStatus(page), { state: "listening", detail: "" });
        assert.equal(await page.evaluate(() => window.adapter.name), "whisper");
      },
    );
  });

  test("a long phrase list is cut to at most 1000 characters of whole phrases", async () => {
    const server = await startFakeWhisper();
    const phrases = Array.from({ length: 600 }, (_, i) => `term number ${i}`);
    await withAdapter(server, { phrases }, async (page) => {
      assert.equal(await start(page), "resolved");
      const context = server.last().query.get("context");
      assert.ok(context.length <= 1000 && context.length > 950, `context has ${context.length} characters`);
      const kept = context.split(", ");
      assert.deepEqual(kept, phrases.slice(0, kept.length));
    });
  });

  test("without phrases no context is sent, and another language is passed on", async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, { lang: "de-DE" }, async (page) => {
      assert.equal(await start(page), "resolved");
      assert.equal(server.last().path, "/asr?language=de&mode=full");
    });
  });

  test("statuses go from starting to listening, and start() twice opens one connection", async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, {}, async (page) => {
      await page.evaluate(() => Promise.all([window.adapter.start(), window.adapter.start()]));
      await page.evaluate(() => window.adapter.start());
      assert.deepEqual(await statuses(page), [
        { state: "starting", detail: "" },
        { state: "listening", detail: "" },
      ]);
      assert.equal(server.connections.length, 1);
    });
  });

  test("a server that expects encoded audio is refused with the instruction to use --pcm-input", async () => {
    for (const config of [
      { type: "config", useAudioWorklet: false, mode: "full" },
      { type: "config", mode: "full" },
      { type: "config", useAudioWorklet: "true" },
    ]) {
      const server = await startFakeWhisper({ config });
      await withAdapter(server, {}, async (page) => {
        assert.equal(await start(page), "rejected: Start the Whisper server with --pcm-input.");
        assert.deepEqual(await lastStatus(page), {
          state: "error",
          detail: "Start the Whisper server with --pcm-input.",
        });
        await waitFor(() => server.last().closed, "the adapter to close the connection");
        // Raw PCM must never reach a server that would decode it as something else.
        await new Promise((resolve) => setTimeout(resolve, 700));
        assert.equal(server.last().frames.length, 0);
        assert.equal(server.connections.length, 1, "no reconnect follows this error");
      });
    }
  });

  test("a server that cannot be reached rejects start() with a plain message that hides the token", async () => {
    const server = await startFakeWhisper();
    const dead = server.url.replace("/asr", "/asr?token=TOP-SECRET-TOKEN");
    await server.close();
    await withAdapter(null, { url: dead }, async (page) => {
      const outcome = await start(page);
      assert.match(
        outcome,
        /^rejected: The Whisper server at ws:\/\/localhost:\d+\/asr cannot be reached or refused the connection\. /,
      );
      // The address is shown without its query, and the token itself never appears.
      assert.doesNotMatch(outcome, /TOP-SECRET-TOKEN|asr\?/);
      assert.match(outcome, /check the token in the server address/);
      const status = await lastStatus(page);
      assert.equal(status.state, "error");
      assert.doesNotMatch(status.detail, /TOP-SECRET-TOKEN/);
    });
  });

  test("a server that asks for a token says so", async () => {
    const server = await startFakeWhisper({ config: null });
    await withAdapter(server, {}, async (page) => {
      await beginStart(page);
      await waitFor(() => server.last(), "the connection");
      server.last().close(4401);
      const outcome = await waitFor(
        async () => (await startOutcome(page)) !== "pending" && startOutcome(page),
        "start() to settle",
      );
      assert.match(outcome, /^rejected: The Whisper server at ws:\/\/localhost:\d+\/asr asks for an access token\./);
    });
  });

  test("an address that is not a WebSocket address is refused with a plain message", async () => {
    for (const url of ["not a url", "http://localhost:8000/asr", "/asr"]) {
      await withAdapter(null, { url }, async (page) => {
        const outcome = await start(page);
        assert.equal(
          outcome,
          `rejected: The Whisper server address ${url} is not a usable WebSocket address. ` +
            "It should look like ws://localhost:8000/asr.",
        );
        assert.deepEqual(
          (await statuses(page)).map((s) => s.state),
          ["error"],
          "the microphone was never asked for",
        );
      });
    }
  });

  test("capabilities() says what the browser can do and whether the audio stays on this computer", async () => {
    const server = await startFakeWhisper({ config: { ...GOOD_CONFIG, context: { supported: false } } });
    await withAdapter(server, {}, async (page) => {
      assert.deepEqual(await page.evaluate(() => window.adapter.capabilities()), {
        supported: true,
        onDevice: "available",
        phrases: true,
      });
      assert.equal(server.connections.length, 0, "asking connects to nothing");
      assert.equal(await start(page), "resolved");
      assert.equal(
        (await page.evaluate(() => window.adapter.capabilities())).phrases,
        false,
        "the server said its model takes no context",
      );
      const remote = await page.evaluate(async () => {
        const { createAdapter } = await import("/stage/stt/index.js");
        return [
          await createAdapter("whisper", { url: "ws://whisper.example.org:8000/asr" }).capabilities(),
          await createAdapter("whisper", { url: "::::" }).capabilities(),
        ];
      });
      assert.equal(remote[0].onDevice, "unavailable");
      assert.equal(remote[1].onDevice, "unknown");
    });
  });
});

describe("whisper adapter: WhisperLiveKit 0.2.28", () => {
  test("a token refusal before the handshake says the server refused and how to pass a token", async () => {
    const server = await startFakeWhisper();
    server.refuse = true;
    await withAdapter(server, {}, async (page) => {
      const outcome = await start(page);
      assert.match(outcome, /^rejected: .* cannot be reached or refused the connection\./);
      assert.match(outcome, /--api-token/);
      assert.match(outcome, /\?token=/);
      assert.equal((await lastStatus(page)).state, "error");
    });
  });

  test("a backend that takes no context refuses it, and the adapter asks again without phrases", async () => {
    const server = await startFakeWhisper({ config: null });
    await withAdapter(server, { phrases: ["Jev", "Noul"] }, async (page) => {
      await beginStart(page);
      await waitFor(() => server.last(), "the first connection");
      const first = server.last();
      assert.equal(first.query.get("context"), "Jev, Noul");
      // What 0.2.28 does for a backend such as voxtral-mlx: an error before the config, then 4400.
      server.config = { ...GOOD_CONFIG, context: { supported: false, maxCharacters: 1000, backend: "voxtral-mlx" } };
      first.send({
        type: "error",
        error:
          "Session context is not supported by backend 'voxtral-mlx'. " +
          "Use Whisper, Faster-Whisper, MLX Whisper, OpenAI API, or SimulStreaming.",
      });
      first.close(4400);
      await waitFor(() => server.connections.length === 2, "the second connection");
      assert.equal(server.last().query.get("context"), null, "the second attempt sends no context");
      assert.equal(
        await waitFor(async () => (await startOutcome(page)) !== "pending" && startOutcome(page), "start()"),
        "resolved",
      );
      assert.deepEqual(await lastStatus(page), {
        state: "listening",
        detail:
          "This Whisper server's model does not take phrase hints, so it listens without them and may mishear names.",
      });
      server.last().send(update(["It still works."]));
      assert.deepEqual(await eventsAtLeast(page, 1), [{ text: "It still works.", final: true, utterance: 1 }]);
      assert.equal((await page.evaluate(() => window.adapter.capabilities())).phrases, false);
    });
  });

  test("a refusal about something else than the context still ends listening", async () => {
    const server = await startFakeWhisper({ config: null });
    await withAdapter(server, { phrases: ["Jev"] }, async (page) => {
      await beginStart(page);
      await waitFor(() => server.last(), "the connection");
      server.last().send({ type: "error", error: "Unable to process audio." });
      server.last().close(1011);
      const outcome = await waitFor(
        async () => (await startOutcome(page)) !== "pending" && startOutcome(page),
        "start() to settle",
      );
      assert.equal(outcome, "rejected: The Whisper server reported an error: Unable to process audio.");
      await new Promise((resolve) => setTimeout(resolve, 700));
      assert.equal(server.connections.length, 1);
    });
  });

  test("every session starts with no_audio_detected, which is shown as no words yet and cleared by words", async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, {}, async (page) => {
      assert.equal(await start(page), "resolved");
      // 0.2.28 sends this while it has no line and no guess, which is right after connecting.
      server.last().send({ ...update([], ""), status: "no_audio_detected" });
      await waitFor(async () => (await lastStatus(page)).detail !== "", "the notice");
      assert.match((await lastStatus(page)).detail, /not heard any words yet/);
      assert.doesNotMatch((await lastStatus(page)).detail, /microphone/);
      server.last().send(update([], "hello"));
      await eventsAtLeast(page, 1);
      assert.deepEqual(await lastStatus(page), { state: "listening", detail: "" });
    });
  });

  test("the server closing an idle session (1001) is followed by a reconnect, not an error", async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, {}, async (page) => {
      assert.equal(await start(page), "resolved");
      server.last().close(1001);
      await waitFor(() => server.connections.length === 2, "the reconnect");
      await waitFor(async () => (await lastStatus(page)).state === "listening", "listening again");
      assert.ok(!(await statuses(page)).some((s) => s.state === "error"));
    });
  });

  test("phrases with control characters reach the server without them", async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, { phrases: ["Je\u0000v", "No\u0007ul"] }, async (page) => {
      assert.equal(await start(page), "resolved");
      assert.equal(server.last().query.get("context"), "Jev, Noul");
    });
  });
});

describe("whisper adapter: audio", () => {
  test("sends about 32000 bytes a second as 100 ms frames of whole 16-bit samples that carry sound", async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, {}, async (page) => {
      assert.equal(await start(page), "resolved");
      const connection = server.last();
      await waitFor(() => connection.frames.length >= 5, "the first audio frames");
      // Measure over a window that starts after the first frames, which include queued audio.
      const firstIndex = connection.frames.length;
      const startedAt = Date.now();
      await new Promise((resolve) => setTimeout(resolve, 2500));
      const seconds = (Date.now() - startedAt) / 1000;
      const frames = connection.frames.slice(firstIndex);
      const bytes = frames.reduce((sum, frame) => sum + frame.data.length, 0);
      const rate = bytes / seconds;
      assert.ok(rate > 32000 * 0.85 && rate < 32000 * 1.15, `the rate was ${Math.round(rate)} bytes a second`);
      for (const frame of connection.frames) {
        assert.equal(frame.data.length % 2, 0, "a frame holds whole samples");
        assert.equal(frame.data.length, 3200, "a frame holds 100 ms");
      }
      // The fake microphone beeps. If the samples were lost on the way, everything would be zero.
      let loudest = 0;
      for (const frame of connection.frames) {
        for (let i = 0; i < frame.data.length; i += 2) loudest = Math.max(loudest, Math.abs(frame.data.readInt16LE(i)));
      }
      assert.ok(loudest > 500, `the loudest sample was ${loudest}`);
      assert.deepEqual(connection.texts, [], "only binary frames are sent");
    });
  });
});

describe("whisper adapter: updates", () => {
  test("updates become interim and final events with rising numbers", async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, {}, async (page) => {
      assert.equal(await start(page), "resolved");
      const connection = server.last();
      connection.send(update([], "Hello wor"));
      connection.send(update(["Hello world."], "how are"));
      connection.send(update(["Hello world."], "how are"));
      connection.send(
        update(["Hello world.", { speaker: -2, text: "", start: "0:00:02", end: "0:00:08" }, "How are you?"], ""),
      );
      connection.send(update(["Hello world.", { speaker: -2, text: null }, "How are you today?"], "I am"));
      connection.send(update(["Hello world.", { speaker: -2, text: null }, "How are you today?"], ""));
      assert.deepEqual(await eventsAtLeast(page, 7), [
        { text: "Hello wor", final: false, utterance: 1 },
        { text: "Hello world.", final: true, utterance: 1 },
        { text: "how are", final: false, utterance: 2 },
        { text: "How are you?", final: true, utterance: 2 },
        { text: "today?", final: true, utterance: 3 },
        { text: "I am", final: false, utterance: 4 },
        { text: "", final: false, utterance: 4 },
      ]);
    });
  });

  test("messages that are not updates are ignored", async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, {}, async (page) => {
      assert.equal(await start(page), "resolved");
      const connection = server.last();
      connection.send({
        type: "snapshot",
        seq: 1,
        lines: [{ speaker: 1, text: "from another mode" }],
        buffer_transcription: "x",
      });
      connection.send({ type: "diff", seq: 2, new_lines: [{ speaker: 1, text: "also not ours" }] });
      connection.send([1, 2, 3]);
      connection.send("just text");
      connection.send(null);
      connection.send(update(["Only this."]));
      assert.deepEqual(await eventsAtLeast(page, 1), [{ text: "Only this.", final: true, utterance: 1 }]);
      assert.equal((await lastStatus(page)).state, "listening");
    });
  });

  test('"no_audio_detected" is shown while listening and cleared by the next active update', async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, {}, async (page) => {
      assert.equal(await start(page), "resolved");
      server.last().send(update([], "", { status: "no_audio_detected" }));
      await waitFor(async () => (await lastStatus(page)).detail !== "", "the silence notice");
      assert.deepEqual(await lastStatus(page), {
        state: "listening",
        detail: "Connected. The Whisper server has not heard any words yet.",
      });
      server.last().send(update(["Sound."], ""));
      await eventsAtLeast(page, 1);
      assert.deepEqual(await lastStatus(page), { state: "listening", detail: "" });
    });
  });

  test('an update with status "error" ends listening with the server\'s own words', async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, {}, async (page) => {
      assert.equal(await start(page), "resolved");
      // The real server sends the error update and closes with 1011 straight after.
      server.last().send(update(["Said before it broke."], "half a", { status: "error", error: "CUDA out of memory" }));
      server.last().close(1011);
      await waitFor(async () => (await lastStatus(page)).state === "error", "the error status");
      assert.deepEqual(await lastStatus(page), {
        state: "error",
        detail: "The Whisper server reported an error: CUDA out of memory",
      });
      // What was heard before the error is kept, and the open guess is frozen.
      assert.deepEqual(await events(page), [
        { text: "Said before it broke.", final: true, utterance: 1 },
        { text: "half a", final: false, utterance: 2 },
        { text: "half a", final: true, utterance: 2 },
      ]);
      await waitFor(() => server.last().closed, "the adapter to close the connection");
      await new Promise((resolve) => setTimeout(resolve, 800));
      assert.equal(server.connections.length, 1, "there is no reconnect after a server error");
    });
  });

  test("a refused session reports the server's reason and rejects start()", async () => {
    const server = await startFakeWhisper({ config: null });
    await withAdapter(server, { lang: "xx-YY" }, async (page) => {
      await beginStart(page);
      await waitFor(() => server.last(), "the connection");
      server.last().send({ type: "error", error: "Language 'xx' is not supported by this backend." });
      server.last().close(4400);
      const outcome = await waitFor(
        async () => (await startOutcome(page)) !== "pending" && startOutcome(page),
        "start() to settle",
      );
      assert.equal(
        outcome,
        "rejected: The Whisper server reported an error: Language 'xx' is not supported by this backend.",
      );
      assert.equal((await lastStatus(page)).state, "error");
    });
  });

  test("an error without a reason still gives a full sentence", async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, {}, async (page) => {
      assert.equal(await start(page), "resolved");
      server.last().send({ status: "error", lines: [], buffer_transcription: "" });
      await waitFor(async () => (await lastStatus(page)).state === "error", "the error status");
      assert.equal((await lastStatus(page)).detail, "The Whisper server reported an error: It gave no reason.");
    });
  });
});

describe("whisper adapter: stopping", () => {
  test("stop() sends the end-of-audio frame, takes the last updates and closes after ready_to_stop", async () => {
    const server = await startFakeWhisper({
      onEnd: (connection) => {
        // The real server drains its audio first: more text arrives, then ready_to_stop.
        setTimeout(() => connection.send(update(["Thank you all."], "")), 150);
        setTimeout(() => connection.send({ type: "ready_to_stop" }), 300);
      },
    });
    await withAdapter(server, {}, async (page) => {
      assert.equal(await start(page), "resolved");
      const connection = server.last();
      await waitFor(() => connection.frames.length >= 3, "audio to flow");
      connection.send(update([], "Thank you"));
      await eventsAtLeast(page, 1);
      const began = Date.now();
      await page.evaluate(() => window.adapter.stop());
      const took = Date.now() - began;
      assert.ok(
        took >= 280 && took < 2500,
        `stop() took ${took} ms: it waits for ready_to_stop, not for the 3 s limit`,
      );
      assert.equal(connection.ended, true, "the empty frame arrived");
      assert.equal(connection.framesAfterEnd, 0, "no audio follows the end-of-audio frame");
      assert.deepEqual(await events(page), [
        { text: "Thank you", final: false, utterance: 1 },
        { text: "Thank you all.", final: true, utterance: 1 },
      ]);
      assert.deepEqual(await lastStatus(page), { state: "stopped", detail: "" });
      await waitFor(() => connection.closed, "the socket to close");
      for (const frame of connection.frames) assert.equal(frame.data.length % 2, 0);
      const count = connection.frames.length;
      await new Promise((resolve) => setTimeout(resolve, 600));
      assert.equal(connection.frames.length, count);
      assert.equal(server.connections.length, 1, "nothing reconnects after stop()");
    });
  });

  test("stop() gives the server 3 s and then closes anyway, freezing the open guess", async () => {
    const server = await startFakeWhisper({ onEnd: () => {} });
    await withAdapter(server, {}, async (page) => {
      assert.equal(await start(page), "resolved");
      server.last().send(update([], "never confirmed"));
      await eventsAtLeast(page, 1);
      const began = Date.now();
      await page.evaluate(() => window.adapter.stop());
      const took = Date.now() - began;
      assert.ok(took >= 2900 && took < 5000, `stop() took ${took} ms`);
      assert.deepEqual(await events(page), [
        { text: "never confirmed", final: false, utterance: 1 },
        { text: "never confirmed", final: true, utterance: 1 },
      ]);
      assert.equal((await lastStatus(page)).state, "stopped");
      await waitFor(() => server.last().closed, "the socket to close");
    });
  });

  test("stop() releases the microphone and the audio context", async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, {}, async (page) => {
      await page.evaluate(() => {
        window.tracks = [];
        window.contexts = [];
        const original = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
        navigator.mediaDevices.getUserMedia = async (constraints) => {
          const stream = await original(constraints);
          window.tracks.push(...stream.getTracks());
          return stream;
        };
        const RealContext = window.AudioContext;
        window.AudioContext = class extends RealContext {
          constructor(...args) {
            super(...args);
            window.contexts.push(this);
          }
        };
      });
      assert.equal(await start(page), "resolved");
      assert.deepEqual(
        await page.evaluate(() => [window.tracks.map((t) => t.readyState), window.contexts.map((c) => c.state)]),
        [["live"], ["running"]],
      );
      await page.evaluate(() => window.adapter.stop());
      assert.deepEqual(
        await page.evaluate(() => [window.tracks.map((t) => t.readyState), window.contexts.map((c) => c.state)]),
        [["ended"], ["closed"]],
      );
    });
  });

  test("stop() without start() and stop() twice do nothing harmful, and start() works again afterwards", async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, {}, async (page) => {
      await page.evaluate(() => window.adapter.stop());
      assert.deepEqual(await statuses(page), []);
      assert.equal(await start(page), "resolved");
      server.last().send(update(["First run."]));
      await eventsAtLeast(page, 1);
      await page.evaluate(() => Promise.all([window.adapter.stop(), window.adapter.stop()]));
      await page.evaluate(() => window.adapter.stop());
      assert.equal(await start(page), "resolved");
      assert.equal(server.connections.length, 2);
      // The new server session starts from nothing, and the numbers keep going up.
      server.last().send(update(["First run."], "again"));
      assert.deepEqual(await eventsAtLeast(page, 3), [
        { text: "First run.", final: true, utterance: 1 },
        { text: "First run.", final: true, utterance: 2 },
        { text: "again", final: false, utterance: 3 },
      ]);
      assert.deepEqual(
        (await statuses(page)).map((s) => s.state),
        ["starting", "listening", "stopped", "starting", "listening"],
      );
    });
  });

  test("stop() while start() is still connecting rejects start() with a plain message", async () => {
    const server = await startFakeWhisper({ config: null });
    await withAdapter(server, {}, async (page) => {
      await beginStart(page);
      await waitFor(() => server.last(), "the connection");
      await page.evaluate(() => window.adapter.stop());
      assert.equal(await startOutcome(page), "rejected: Listening was stopped before it had started.");
      assert.equal((await lastStatus(page)).state, "stopped");
      await waitFor(() => server.last().closed, "the socket to close");
      assert.equal(server.last().ended, false, "a session that never began gets no end-of-audio frame");
    });
  });
});

describe("whisper adapter: reconnecting", () => {
  test("a lost connection is opened again, audio flows again and the numbers keep going up", async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, {}, async (page) => {
      assert.equal(await start(page), "resolved");
      const first = server.last();
      first.send(update(["Before the gap."], "and then"));
      await eventsAtLeast(page, 2);
      const lostAt = Date.now();
      first.terminate();
      await waitFor(async () => (await lastStatus(page)).state === "starting", "the reconnecting status");
      assert.deepEqual(await lastStatus(page), {
        state: "starting",
        detail: "The connection to the Whisper server was lost. Trying again.",
      });
      await waitFor(() => server.connections.length === 2, "the second connection");
      assert.ok(
        server.last().at - lostAt >= 450,
        `the reconnect came after ${server.last().at - lostAt} ms, not at once`,
      );
      await waitFor(async () => (await lastStatus(page)).state === "listening", "listening again");
      const second = server.last();
      assert.equal(second.path, first.path, "the same language and context are asked for again");
      await waitFor(() => second.frames.length >= 5, "audio on the new connection");
      for (const frame of second.frames) assert.equal(frame.data.length, 3200);
      // The new server session knows nothing of the old one and repeats a sentence.
      second.send(update(["Before the gap."], "more"));
      assert.deepEqual(await eventsAtLeast(page, 5), [
        { text: "Before the gap.", final: true, utterance: 1 },
        { text: "and then", final: false, utterance: 2 },
        // The guess that was open when the connection broke is frozen, not lost.
        { text: "and then", final: true, utterance: 2 },
        { text: "Before the gap.", final: true, utterance: 3 },
        { text: "more", final: false, utterance: 4 },
      ]);
      assert.equal(await startOutcome(page), "resolved");
    });
  });

  test("the pauses between attempts grow while the server keeps dropping the connection", async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, {}, async (page) => {
      assert.equal(await start(page), "resolved");
      const dropAll = setInterval(() => {
        for (const connection of server.connections) if (!connection.closed) connection.terminate();
      }, 20);
      try {
        await waitFor(() => server.connections.length >= 4, "three reconnects", 10_000);
      } finally {
        clearInterval(dropAll);
      }
      const gaps = server.connections.slice(1, 4).map((connection, i) => connection.at - server.connections[i].at);
      assert.ok(gaps[0] >= 450 && gaps[0] < 1000, `first pause ${gaps[0]} ms`);
      assert.ok(gaps[1] >= 950 && gaps[1] < 1900, `second pause ${gaps[1]} ms`);
      assert.ok(gaps[2] >= 1900 && gaps[2] < 3500, `third pause ${gaps[2]} ms`);
    });
  });

  test("stop() during the pause cancels the reconnect", async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, {}, async (page) => {
      assert.equal(await start(page), "resolved");
      server.last().terminate();
      await waitFor(async () => (await lastStatus(page)).state === "starting", "the reconnecting status");
      await page.evaluate(() => window.adapter.stop());
      assert.equal((await lastStatus(page)).state, "stopped");
      await new Promise((resolve) => setTimeout(resolve, 1200));
      assert.equal(server.connections.length, 1);
    });
  });

  test("a server that comes back in the wrong input mode ends listening with the instruction", async () => {
    const server = await startFakeWhisper();
    await withAdapter(server, {}, async (page) => {
      assert.equal(await start(page), "resolved");
      server.config = { type: "config", useAudioWorklet: false };
      server.last().terminate();
      await waitFor(async () => (await lastStatus(page)).state === "error", "the error status");
      assert.equal((await lastStatus(page)).detail, "Start the Whisper server with --pcm-input.");
      assert.equal(server.connections.length, 2);
      assert.equal(server.last().frames.length, 0);
    });
  });
});
