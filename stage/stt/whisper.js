/**
 * The speech-to-text adapter for a local Whisper server (WhisperLiveKit).
 *
 * The adapter opens the microphone, takes the raw samples through an AudioWorklet
 * (pcm-worklet.js), brings them to 16 kHz mono 16-bit PCM and sends them over a WebSocket
 * in frames of about 100 ms. The server answers with its whole transcript on every update,
 * which core.js turns into transcript events.
 *
 * See index.js for the interface every adapter offers.
 */
import { createPcmPipeline, createUpdateTracker, normalizeOptions, pageUtterances, whisperUrl } from "./core.js";

/** How long the server may take to send its first message before the attempt counts as failed. */
const CONNECT_WAIT_MS = 10000;

/** How long stop() waits for the server to finish the audio it still holds. */
const READY_TO_STOP_WAIT_MS = 3000;

/** The pause before the first reconnect, and the longest pause between two attempts. */
const FIRST_PAUSE_MS = 500;
const LONGEST_PAUSE_MS = 5000;

/** A connection that lasted longer than this was a healthy one, so the pause goes back to the shortest. */
const HEALTHY_CONNECTION_MS = 5000;

/** How many frames are kept while the server is away: 5 seconds of speech, so a short gap loses no words. */
const QUEUED_FRAMES = 50;

/** Audio is dropped when this many bytes are still waiting to leave the browser: the server is not reading. */
const SEND_BACKLOG_BYTES = 1_000_000;

const WRONG_INPUT_MODE = "Start the Whisper server with --pcm-input.";

/** Shown while a session has heard no words yet. */
const NO_WORDS_YET = "Connected. The Whisper server has not heard any words yet.";

/** Shown while listening when the server's model refused the phrase hints and listens without them. */
const NO_PHRASE_HINTS =
  "This Whisper server's model does not take phrase hints, so it listens without them and may mishear names.";

/**
 * WhisperLiveKit 0.2.28 refuses a session whose context its backend cannot use, with an
 * error message that names the context, before it sends its config.
 */
const CONTEXT_REFUSED = /context/i;

/** Tell whether this browser has everything the adapter needs. */
function browserSupported() {
  return (
    globalThis.isSecureContext === true &&
    typeof globalThis.WebSocket === "function" &&
    typeof globalThis.AudioContext === "function" &&
    typeof globalThis.AudioWorkletNode === "function" &&
    typeof globalThis.navigator?.mediaDevices?.getUserMedia === "function"
  );
}

/** Tell whether text is a complete ws:// or wss:// address. The browser itself would also accept a relative path. */
function isWebSocketAddress(url) {
  try {
    const protocol = new URL(url).protocol;
    return protocol === "ws:" || protocol === "wss:";
  } catch {
    return false;
  }
}

/** The server address without its query, which may hold an access token and must never be shown. */
function shownAddress(url) {
  const at = url.indexOf("?");
  return at === -1 ? url : url.slice(0, at);
}

/** Turn a failed getUserMedia call into a sentence that says what to do. */
function microphoneMessage(error) {
  const name = error && typeof error.name === "string" ? error.name : "";
  if (name === "NotAllowedError" || name === "SecurityError") {
    return (
      "The microphone is blocked for this page. " +
      "Allow microphone access in the browser, then start listening again."
    );
  }
  if (name === "NotFoundError" || name === "OverconstrainedError") {
    return "No microphone was found. Connect a microphone, then start listening again.";
  }
  if (name === "NotReadableError" || name === "AbortError") {
    return "The microphone could not be opened. Close other programs that use it, then start listening again.";
  }
  return "The microphone could not be opened. Check the microphone, then start listening again.";
}

/**
 * Listens through a WhisperLiveKit server and reports what it hears.
 *
 * Set `onevent` to receive `{ text, final, utterance }` and `onstatus` to receive
 * `{ state, detail }`. Create it through `createAdapter("whisper", options)` in index.js.
 */
export class WhisperAdapter {
  /** The engine name, as used in createAdapter and in transcript messages. */
  name = "whisper";

  /** Called with every transcript event: `{ text, final, utterance }`. */
  onevent = null;

  /** Called when the state changes: `{ state, detail }`. */
  onstatus = null;

  #options;
  #state = "idle";
  #detail = "";
  /** True from start() until stop() or an error that ends listening. */
  #wanted = false;
  /** Everything that belongs to one start(): microphone, audio graph, socket, timers. */
  #run = null;
  #stopping = null;
  #tracker = createUpdateTracker(pageUtterances.claim);
  /** What the server said about phrase hints, or null before it said anything. */
  #contextSupported = null;
  /** The detail shown while listening and nothing else needs saying. */
  #listeningDetail = "";

  /** @param {object} [options] see createAdapter in index.js */
  constructor(options) {
    this.#options = normalizeOptions(options);
  }

  /**
   * Start listening. Resolves when the microphone is open and the server has accepted the
   * session. Rejects with an Error whose message says what to do when listening cannot start.
   *
   * @returns {Promise<void>}
   */
  async start() {
    if (this.#wanted && this.#run) return this.#run.started.promise;
    if (this.#stopping) await this.#stopping;
    if (this.#wanted && this.#run) return this.#run.started.promise;

    if (!browserSupported()) {
      const message =
        "This browser cannot send microphone audio to the Whisper server. " +
        "Open the page from localhost in a current version of Chrome, or choose another engine.";
      this.#setStatus("error", message);
      throw new Error(message);
    }

    if (!isWebSocketAddress(this.#options.url)) {
      // Checked before the microphone is asked for: a wrong address should not cost a permission prompt.
      const message =
        `The Whisper server address ${shownAddress(this.#options.url)} is not a usable WebSocket address. ` +
        "It should look like ws://localhost:8000/asr.";
      this.#setStatus("error", message);
      throw new Error(message);
    }

    this.#wanted = true;
    this.#setStatus("starting", "");
    const run = (this.#run = {
      started: deferred(),
      stream: null,
      context: null,
      source: null,
      node: null,
      pipeline: null,
      socket: null,
      ready: false,
      everReady: false,
      readySince: 0,
      queue: [],
      pause: FIRST_PAUSE_MS,
      reconnectTimer: null,
      connectTimer: null,
      readyToStop: null,
    });

    try {
      await this.#openMicrophone(run);
    } catch (error) {
      if (this.#run === run) this.#fail(run, error.name === "PlainError" ? error.message : microphoneMessage(error));
      else stopTracks(run.stream);
      return run.started.promise;
    }
    if (this.#run !== run) {
      // stop() was called while the browser was asking for the microphone.
      this.#closeAudio(run);
      return run.started.promise;
    }
    this.#connect(run);
    return run.started.promise;
  }

  /**
   * Stop listening. The server is told that the audio has ended and gets up to three
   * seconds to send the rest of its transcript. Then the connection, the microphone and
   * the audio graph are closed. Resolves when all of that is done.
   *
   * @returns {Promise<void>}
   */
  async stop() {
    if (this.#stopping) return this.#stopping;
    const run = this.#run;
    if (!this.#wanted || !run) {
      if (this.#state === "starting" || this.#state === "listening") this.#setStatus("stopped", "");
      return;
    }
    this.#wanted = false;
    this.#stopping = this.#finish(run).finally(() => {
      this.#stopping = null;
    });
    return this.#stopping;
  }

  /**
   * Say what this browser supports, without starting anything.
   *
   * `onDevice` is "available" when the server address points at this computer, so the
   * audio never leaves it, and "unavailable" when it points at another machine.
   * `phrases` is true until a server has said that its model takes no phrase hints.
   *
   * @returns {Promise<{ supported: boolean,
   *   onDevice: "available" | "downloadable" | "downloading" | "unavailable" | "unknown", phrases: boolean }>}
   */
  async capabilities() {
    let onDevice = "unknown";
    try {
      const host = new URL(this.#options.url).hostname;
      onDevice =
        ["localhost", "127.0.0.1", "[::1]"].includes(host) || host.endsWith(".localhost") ? "available" : "unavailable";
    } catch {
      onDevice = "unknown";
    }
    return { supported: browserSupported(), onDevice, phrases: this.#contextSupported !== false };
  }

  // ------------------------------------------------------------------ audio

  /** Open the microphone and build the audio graph that feeds the worklet. */
  async #openMicrophone(run) {
    run.stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: { ideal: 1 }, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    if (this.#run !== run) return;
    try {
      run.context = new AudioContext();
      await run.context.audioWorklet.addModule(new URL("./pcm-worklet.js", import.meta.url).href);
      if (this.#run !== run) return;
      // One input channel, set explicitly: the browser then mixes a stereo microphone down to mono.
      run.node = new AudioWorkletNode(run.context, "jevacation-pcm", {
        numberOfInputs: 1,
        numberOfOutputs: 0,
        channelCount: 1,
        channelCountMode: "explicit",
        channelInterpretation: "speakers",
      });
      run.source = run.context.createMediaStreamSource(run.stream);
      run.pipeline = createPcmPipeline(run.context.sampleRate);
      run.node.port.onmessage = (event) => this.#onAudio(run, event.data);
      run.source.connect(run.node);
      // Not awaited: a browser that wants a click first keeps this pending, and listening starts with the click.
      if (run.context.state === "suspended") run.context.resume().catch(() => {});
    } catch {
      throw plainError(
        "The browser could not set up audio capture for the Whisper engine. Reload the page and start listening again.",
      );
    }
    for (const track of run.stream.getAudioTracks()) {
      track.onended = () => {
        this.#fail(run, "The microphone stopped working. Check that it is connected, then start listening again.");
      };
    }
  }

  /** Take a block of samples from the worklet and send the frames it completes. */
  #onAudio(run, samples) {
    if (this.#run !== run || !run.pipeline || !(samples instanceof Float32Array)) return;
    for (const frame of run.pipeline.push(samples)) this.#sendFrame(run, frame);
  }

  #sendFrame(run, frame) {
    const socket = run.socket;
    if (run.ready && socket && socket.readyState === WebSocket.OPEN) {
      // A server that stopped reading must not make the browser hoard audio without end.
      if (socket.bufferedAmount < SEND_BACKLOG_BYTES) socket.send(frame);
      return;
    }
    run.queue.push(frame);
    if (run.queue.length > QUEUED_FRAMES) run.queue.shift();
  }

  // ------------------------------------------------------------------ connection

  /** Open a WebSocket to the server. The server's first message decides whether the session is usable. */
  #connect(run) {
    run.reconnectTimer = null;
    if (this.#run !== run || !this.#wanted) return;
    let socket;
    try {
      const phrases = this.#contextSupported === false ? [] : this.#options.phrases;
      socket = new WebSocket(whisperUrl(this.#options.url, this.#options.lang, phrases));
    } catch {
      this.#fail(run, `The browser refused to connect to the Whisper server at ${shownAddress(this.#options.url)}.`);
      return;
    }
    socket.binaryType = "arraybuffer";
    run.socket = socket;
    run.ready = false;
    socket.onmessage = (event) => {
      if (this.#run === run && run.socket === socket) this.#onMessage(run, event.data);
    };
    socket.onclose = (event) => {
      if (this.#run === run && run.socket === socket) this.#onSocketClosed(run, event);
    };
    // A failed connection also closes the socket, and the close handler deals with it.
    socket.onerror = () => {};
    clearTimeout(run.connectTimer);
    run.connectTimer = setTimeout(() => {
      if (this.#run !== run || run.socket !== socket || run.ready) return;
      // Closing is reported by the browser as a close event only after a while, so act now.
      this.#dropSocket(run);
      this.#onConnectionLost(run, null);
    }, CONNECT_WAIT_MS);
  }

  #onMessage(run, data) {
    if (typeof data !== "string") return;
    let message;
    try {
      message = JSON.parse(data);
    } catch {
      return;
    }
    if (!message || typeof message !== "object") return;

    if (message.type === "config") {
      if (message.useAudioWorklet !== true) {
        // The server expects encoded audio and would feed raw PCM to a decoder as noise.
        this.#fail(run, WRONG_INPUT_MODE);
        return;
      }
      clearTimeout(run.connectTimer);
      if (message.context && typeof message.context.supported === "boolean") {
        this.#contextSupported = message.context.supported;
      }
      run.ready = true;
      run.everReady = true;
      run.readySince = performance.now();
      const waiting = run.queue;
      run.queue = [];
      for (const frame of waiting) this.#sendFrame(run, frame);
      if (this.#wanted) this.#setStatus("listening", this.#listeningDetail);
      run.started.resolve();
      return;
    }
    if (message.type === "ready_to_stop") {
      if (run.readyToStop) run.readyToStop.resolve();
      return;
    }
    if (message.type === "error") {
      const sentContext = this.#contextSupported !== false && this.#options.phrases.length > 0;
      if (!run.ready && sentContext && typeof message.error === "string" && CONTEXT_REFUSED.test(message.error)) {
        // Phrase hints help, but listening matters more: ask again without them, at once.
        this.#contextSupported = false;
        this.#listeningDetail = NO_PHRASE_HINTS;
        this.#dropSocket(run);
        this.#connect(run);
        return;
      }
      this.#fail(run, serverError(message.error));
      return;
    }
    // Other typed messages belong to modes this adapter does not ask for.
    if (message.type !== undefined && message.type !== null) return;

    for (const event of this.#tracker.update(message)) this.#call(this.onevent, event);
    if (message.status === "error") {
      this.#fail(run, serverError(message.error));
    } else if (this.#wanted && run.ready) {
      // WhisperLiveKit says "no_audio_detected" while it has no line and no guess yet, which is
      // every session's start, so it means "no words yet", not "no sound".
      const nothingYet = message.status === "no_audio_detected";
      this.#setStatus("listening", nothingYet ? NO_WORDS_YET : this.#listeningDetail);
    }
  }

  #onSocketClosed(run, event) {
    clearTimeout(run.connectTimer);
    run.socket = null;
    run.ready = false;
    if (run.readyToStop) {
      // stop() is waiting for the server, and the server has gone: there is nothing more to wait for.
      run.readyToStop.resolve();
      return;
    }
    this.#onConnectionLost(run, event);
  }

  /** Decide what a lost or failed connection means: give up on the first attempt, try again later on. */
  #onConnectionLost(run, event) {
    if (!this.#wanted) return;
    const address = shownAddress(this.#options.url);
    if (event && event.code === 4401) {
      this.#fail(
        run,
        `The Whisper server at ${address} asks for an access token. ` +
          "Add the token to the server address, then start listening again.",
      );
      return;
    }
    if (!run.everReady) {
      // WhisperLiveKit turns away a missing token and a full server before the connection is
      // open, so the browser cannot tell those apart from a server that is not running.
      const tokenHint = /[?&]token=/.test(this.#options.url)
        ? "If it was started with --api-token, check the token in the server address. "
        : "If it was started with --api-token, add ?token= and the token to the server address. ";
      this.#fail(
        run,
        `The Whisper server at ${address} cannot be reached or refused the connection. ` +
          `Start WhisperLiveKit with --pcm-input on that port. ${tokenHint}Then start listening again.`,
      );
      return;
    }
    // The server begins its next transcript from nothing, so a guess still open is frozen first.
    for (const transcript of this.#tracker.endSession()) this.#call(this.onevent, transcript);
    if (run.readySince && performance.now() - run.readySince > HEALTHY_CONNECTION_MS) run.pause = FIRST_PAUSE_MS;
    run.readySince = 0;
    const wait = run.pause;
    run.pause = Math.min(run.pause * 2, LONGEST_PAUSE_MS);
    this.#setStatus("starting", "The connection to the Whisper server was lost. Trying again.");
    clearTimeout(run.reconnectTimer);
    run.reconnectTimer = setTimeout(() => this.#connect(run), wait);
  }

  /** Close the socket of a run without letting its close event be handled again. */
  #dropSocket(run) {
    clearTimeout(run.connectTimer);
    const socket = run.socket;
    run.socket = null;
    run.ready = false;
    if (!socket) return;
    socket.onmessage = null;
    socket.onclose = null;
    try {
      socket.close(1000);
    } catch {
      // The socket was already closed.
    }
  }

  // ------------------------------------------------------------------ ending

  /** The orderly end of listening, used by stop(). */
  async #finish(run) {
    clearTimeout(run.reconnectTimer);
    run.started.reject(new Error("Listening was stopped before it had started."));
    // No audio may follow the end-of-audio frame, so the worklet is cut off first.
    if (run.node) run.node.port.onmessage = null;
    const socket = run.socket;
    if (run.ready && socket && socket.readyState === WebSocket.OPEN) {
      const rest = run.pipeline ? run.pipeline.flush() : null;
      run.readyToStop = deferred();
      try {
        if (rest) socket.send(rest);
        socket.send(new ArrayBuffer(0));
        let timer;
        const timeout = new Promise((resolve) => {
          timer = setTimeout(resolve, READY_TO_STOP_WAIT_MS);
        });
        // Updates that arrive while waiting are still turned into events by the message handler.
        await Promise.race([run.readyToStop.promise, timeout]);
        clearTimeout(timer);
      } catch {
        // The socket broke while sending. The rest of the cleanup still has to happen.
      }
    }
    await this.#release(run);
    this.#setStatus("stopped", "");
  }

  /** End listening because of a problem that starting again by itself cannot solve. */
  #fail(run, message) {
    if (this.#run !== run) return;
    this.#wanted = false;
    this.#release(run);
    this.#setStatus("error", message);
    run.started.reject(new Error(message));
  }

  /** Give back everything a run holds: socket, timers, microphone and audio graph. */
  async #release(run) {
    if (this.#run === run) this.#run = null;
    clearTimeout(run.reconnectTimer);
    this.#dropSocket(run);
    if (run.readyToStop) run.readyToStop.resolve();
    // A guess the server never confirmed is frozen, so the words that were heard are not lost.
    for (const transcript of this.#tracker.endSession()) this.#call(this.onevent, transcript);
    await this.#closeAudio(run);
  }

  async #closeAudio(run) {
    if (run.node) run.node.port.onmessage = null;
    try {
      run.source?.disconnect();
      run.node?.disconnect();
    } catch {
      // The graph was already taken apart.
    }
    stopTracks(run.stream);
    const context = run.context;
    run.context = null;
    if (context && context.state !== "closed") {
      try {
        await context.close();
      } catch {
        // The context was already closed.
      }
    }
  }

  #setStatus(state, detail) {
    if (state === this.#state && detail === this.#detail) return;
    this.#state = state;
    this.#detail = detail;
    this.#call(this.onstatus, { state, detail });
  }

  /** Call a listener of the page. A mistake in the page must not stop the audio. */
  #call(listener, payload) {
    if (typeof listener !== "function") return;
    try {
      listener(payload);
    } catch (error) {
      console.error("A speech-to-text listener of the page failed.", error);
    }
  }
}

/** Stop every track of a microphone stream, which also turns off the browser's recording sign. */
function stopTracks(stream) {
  if (!stream) return;
  for (const track of stream.getTracks()) {
    track.onended = null;
    track.stop();
  }
}

/** The sentence shown for an error the server reported. */
function serverError(text) {
  const reason = typeof text === "string" && text.trim() ? text.trim() : "It gave no reason.";
  return `The Whisper server reported an error: ${reason}`;
}

/** An Error whose message is already written for a person and can be shown as it is. */
function plainError(message) {
  const error = new Error(message);
  error.name = "PlainError";
  return error;
}

/** Make a promise together with the two functions that settle it. */
function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  // A caller that does not wait for start() must not cause an unhandled rejection report.
  promise.catch(() => {});
  return { promise, resolve, reject };
}
