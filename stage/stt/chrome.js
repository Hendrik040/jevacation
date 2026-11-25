/**
 * The speech-to-text adapter for Chrome's built-in recognition (the Web Speech API).
 *
 * Chrome ends a recognition session on its own after silence, after a time limit or when
 * its speech service cannot be reached. While the adapter is started it starts a new
 * session every time, with a pause that grows when sessions end in quick succession,
 * because restarting too fast has made Chrome refuse sessions altogether.
 *
 * See index.js for the interface every adapter offers.
 */
import { normalizeOptions, pageUtterances } from "./core.js";

/** The shortest and the longest pause before a new session is started, in milliseconds. */
const FIRST_PAUSE_MS = 250;
const LONGEST_PAUSE_MS = 2000;

/** A session that lasted longer than this was a healthy one, so the pause goes back to the shortest. */
const HEALTHY_SESSION_MS = 5000;

/**
 * How many sessions may end before Chrome has listened even once. After that start() gives
 * up and rejects, so a page that waits for start() is not left waiting for ever when, for
 * example, no microphone is connected. Once Chrome has listened, restarts never give up.
 */
const ATTEMPTS_BEFORE_FIRST_START = 3;

/** What start() says when Chrome never began to listen, by the last error Chrome reported. */
const NEVER_STARTED = {
  "audio-capture": "No microphone was found. Connect a microphone, then start listening again.",
  network: "Chrome could not reach its speech service. Check the internet connection, then start listening again.",
};
const NEVER_STARTED_OTHER =
  "Chrome did not start listening. Start listening again, and reload the page if that does not help.";

/** How long stop() waits for Chrome to close the session before it cuts it off. */
const STOP_WAIT_MS = 1500;

/** The answers SpeechRecognition.available() may give. */
const AVAILABILITY = ["available", "downloadable", "downloading", "unavailable"];

/** Errors after which starting again cannot help, with the message a person sees. */
const FATAL_ERRORS = {
  "not-allowed": () =>
    "Chrome may not use the microphone. Allow microphone access for this page, then start listening again.",
  "service-not-allowed": (adapter) =>
    adapter.usesOnDevice
      ? `Chrome may not use on-device recognition for ${adapter.lang}. ` +
        "Install the language pack for on-device recognition, or turn the on-device option off. " +
        "Then start listening again."
      : "Chrome may not use its speech recognition service on this page. " +
        "Allow microphone access, and if on-device recognition is switched on, install its language pack. " +
        "Then start listening again.",
  "language-not-supported": (adapter) =>
    `Chrome cannot recognise speech in the language ${adapter.lang}. ` +
    "Choose another language, then start listening again.",
};

/** Errors after which a new session is started, with the detail shown while it restarts. */
const RESTART_DETAILS = {
  "no-speech": "Chrome heard no speech and paused. Listening starts again by itself.",
  aborted: "Chrome stopped listening. Listening starts again by itself.",
  network: "Chrome could not reach its speech service. Trying again.",
  "audio-capture": "No microphone was found. Connect a microphone. Trying again.",
  "phrases-not-supported": "This recognizer does not take phrase hints. Listening goes on without them.",
};

/** What the status says while listening waits for the tab to be shown again. */
const TAB_HIDDEN = "Chrome stopped listening while this tab was hidden. Listening starts again when the tab is shown.";

/** Tell whether the page is in a tab that cannot be seen. */
function pageHidden() {
  return globalThis.document?.visibilityState === "hidden";
}

/** Find the recognition class of this browser, or null when it has none. */
function recognitionClass() {
  return globalThis.SpeechRecognition || globalThis.webkitSpeechRecognition || null;
}

/** Tell whether this browser can take phrase hints. */
function phrasesSupported() {
  const Recognition = recognitionClass();
  return (
    Boolean(Recognition) &&
    typeof globalThis.SpeechRecognitionPhrase === "function" &&
    "phrases" in Recognition.prototype
  );
}

/**
 * Ask Chrome whether on-device recognition is ready for a language.
 *
 * This only asks. It never calls install(), which downloads a language pack: that is for
 * the person at the keyboard to decide.
 *
 * For tests: in Playwright's default headless browser (the Chromium 158 headless shell) this
 * question crashes the tab. The full Chromium of the same version answers "downloadable". A test
 * that reaches this function needs a stand-in for SpeechRecognition, or the full browser.
 *
 * @param {string} lang
 * @returns {Promise<"available" | "downloadable" | "downloading" | "unavailable" | "unknown">}
 */
async function onDeviceAvailability(lang) {
  const Recognition = recognitionClass();
  if (!Recognition) return "unavailable";
  if (typeof Recognition.available !== "function") return "unavailable";
  try {
    const answer = await Recognition.available({ langs: [lang], processLocally: true });
    return AVAILABILITY.includes(answer) ? answer : "unknown";
  } catch {
    return "unknown";
  }
}

/**
 * Listens through Chrome's built-in speech recognition and reports what it hears.
 *
 * Set `onevent` to receive `{ text, final, utterance }` and `onstatus` to receive
 * `{ state, detail }`. Create it through `createAdapter("chrome", options)` in index.js.
 */
export class ChromeAdapter {
  /** The engine name, as used in createAdapter and in transcript messages. */
  name = "chrome";

  /** Called with every transcript event: `{ text, final, utterance }`. */
  onevent = null;

  /** Called when the state changes: `{ state, detail }`. */
  onstatus = null;

  #options;
  #state = "idle";
  #detail = "";
  /** True from start() until stop() or an error that ends listening. */
  #wanted = false;
  #recognition = null;
  /** True between a successful recognition.start() and its "end" event. */
  #sessionOpen = false;
  #sessionStartedAt = null;
  #pause = FIRST_PAUSE_MS;
  #timer = null;
  /** The utterance number of result index 0 in the current session. */
  #base = 1;
  /** The last event sent for each utterance of the current session, to drop repeats. */
  #sent = new Map();
  #restartDetail = "";
  /** True once Chrome has listened at least once since start() was called. */
  #hasListened = false;
  #failedAttempts = 0;
  #lastErrorCode = "";
  #onDevice = false;
  /** The detail shown while listening: where the recognition runs, when that is worth saying. */
  #listeningDetail = "";
  #pendingStart = null;
  #pendingStop = null;
  /** The number of the utterance whose interim is on the table in this session, or null. */
  #openInterim = null;
  /** True when Chrome stopped listening because the tab was hidden: the next session waits until it is shown. */
  #waitForVisible = false;

  /** @param {object} [options] see createAdapter in index.js */
  constructor(options) {
    this.#options = normalizeOptions(options);
    globalThis.document?.addEventListener?.("visibilitychange", () => this.#onVisibilityChange());
  }

  /** The language the adapter listens for, as a BCP 47 tag such as "en-US". */
  get lang() {
    return this.#options.lang;
  }

  /** True when the running recognition was told to stay on this device. */
  get usesOnDevice() {
    return this.#onDevice;
  }

  /**
   * Start listening. Resolves when Chrome has opened the microphone and is listening.
   * Rejects with an Error whose message says what to do when listening cannot start.
   *
   * @returns {Promise<void>}
   */
  async start() {
    if (this.#wanted) return this.#pendingStart ? this.#pendingStart.promise : undefined;
    if (this.#pendingStop) await this.#pendingStop.promise;

    const Recognition = recognitionClass();
    if (!Recognition) {
      const message =
        "This browser has no built-in speech recognition. Open the page in Chrome, or choose the Whisper engine.";
      this.#setStatus("error", message);
      throw new Error(message);
    }

    this.#wanted = true;
    this.#waitForVisible = false;
    this.#pause = FIRST_PAUSE_MS;
    this.#restartDetail = "";
    this.#hasListened = false;
    this.#failedAttempts = 0;
    this.#lastErrorCode = "";
    this.#setStatus("starting", "");
    const pending = (this.#pendingStart = deferred());

    let availability = null;
    if (this.#options.onDevice) availability = await onDeviceAvailability(this.#options.lang);
    // stop() may have been called while Chrome was answering.
    if (!this.#wanted || this.#pendingStart !== pending) return pending.promise;

    this.#onDevice = availability === "available";
    this.#listeningDetail = this.#onDevice ? "Recognition runs on this device." : "";
    if (this.#options.onDevice && !this.#onDevice) {
      // The person asked for on-device recognition and is not getting it, so say so for as long as it lasts.
      this.#listeningDetail =
        `On-device recognition is not ready for ${this.#options.lang} (Chrome says: ${availability}). ` +
        "Chrome's standard recognition is used instead, and it may send audio to a web service.";
      this.#setStatus("starting", this.#listeningDetail);
    }

    this.#recognition = this.#build(Recognition);
    this.#open();
    return pending.promise;
  }

  /**
   * Stop listening. Resolves when Chrome has closed the session. Words Chrome was still
   * working on are reported before this resolves.
   *
   * @returns {Promise<void>}
   */
  async stop() {
    if (this.#pendingStop) return this.#pendingStop.promise;
    if (!this.#wanted) {
      if (this.#state === "error" || this.#state === "idle") return;
      this.#setStatus("stopped", "");
      return;
    }
    this.#wanted = false;
    this.#waitForVisible = false;
    clearTimeout(this.#timer);
    this.#timer = null;
    this.#rejectStart("Listening was stopped before it had started.");

    if (this.#sessionOpen && this.#recognition) {
      const pending = (this.#pendingStop = deferred());
      // Chrome normally answers stop() with the last result and then "end". If it stays
      // silent, the session is cut off so that the microphone is certainly released.
      const giveUp = setTimeout(() => {
        try {
          this.#recognition?.abort();
        } catch {
          // Nothing is open any more, which is what stop() wants.
        }
        this.#closeSession();
      }, STOP_WAIT_MS);
      pending.promise.finally(() => clearTimeout(giveUp));
      try {
        this.#recognition.stop();
      } catch {
        this.#closeSession();
      }
      await pending.promise;
    }
    this.#recognition = null;
    this.#setStatus("stopped", "");
  }

  /**
   * Say what this browser supports, without starting anything.
   *
   * @returns {Promise<{ supported: boolean,
   *   onDevice: "available" | "downloadable" | "downloading" | "unavailable" | "unknown", phrases: boolean }>}
   */
  async capabilities() {
    return {
      supported: Boolean(recognitionClass()),
      onDevice: await onDeviceAvailability(this.#options.lang),
      phrases: phrasesSupported(),
    };
  }

  // ------------------------------------------------------------------ internals

  /** Create and configure the recognition object, and listen to its events. */
  #build(Recognition) {
    const recognition = new Recognition();
    recognition.continuous = true;
    recognition.interimResults = true;
    recognition.lang = this.#options.lang;
    recognition.maxAlternatives = 1;
    if (this.#onDevice) {
      try {
        recognition.processLocally = true;
      } catch {
        this.#onDevice = false;
      }
    }
    if (this.#options.phrases.length && phrasesSupported()) {
      // Phrase hints are new and may be refused. Listening must work without them.
      try {
        const Phrase = globalThis.SpeechRecognitionPhrase;
        recognition.phrases = this.#options.phrases.map((phrase) => new Phrase(phrase, this.#options.boost));
      } catch {
        this.#clearPhrases(recognition);
      }
    }
    // Events of an object that was replaced or dropped are ignored.
    const mine = (handler) => (event) => {
      if (this.#recognition === recognition) handler(event);
    };
    recognition.onstart = mine(() => this.#onStart());
    recognition.onresult = mine((event) => this.#onResult(event));
    recognition.onerror = mine((event) => this.#onError(event));
    recognition.onend = mine(() => this.#onEnd());
    return recognition;
  }

  #clearPhrases(recognition) {
    try {
      recognition.phrases = [];
    } catch {
      // The property cannot be written, so there is nothing to clear.
    }
  }

  /** Start a recognition session. Utterance numbers move past every number used so far. */
  #open() {
    this.#timer = null;
    if (!this.#wanted || !this.#recognition) return;
    if (this.#waitForVisible && pageHidden()) {
      // Starting while hidden would only be refused again. The tab being shown starts the session.
      this.#setStatus("starting", TAB_HIDDEN);
      return;
    }
    this.#waitForVisible = false;
    this.#base = pageUtterances.firstFree();
    this.#sent = new Map();
    this.#openInterim = null;
    this.#sessionStartedAt = null;
    try {
      this.#recognition.start();
      this.#sessionOpen = true;
    } catch {
      // Chrome refuses start() while an earlier session is still closing. Try again later.
      this.#sessionOpen = false;
      this.#scheduleRestart();
    }
  }

  #onStart() {
    this.#sessionStartedAt = performance.now();
    this.#hasListened = true;
    this.#setStatus("listening", this.#listeningDetail);
    if (this.#pendingStart) {
      this.#pendingStart.resolve();
      this.#pendingStart = null;
    }
  }

  /**
   * Turn one result event into transcript events.
   *
   * Every final result from event.resultIndex on is its own utterance, numbered base + index.
   * Chrome keeps the words it is still unsure of at the end of the list, and often splits them
   * into a steady and a shaky piece that it merges again in the next event. Those trailing
   * results are joined into ONE interim, numbered by the index of the first of them, which is
   * the index the words get once they are final. The director holds a single utterance in
   * progress and commits it when an interim for another number arrives, so two open interims
   * would make it say the same words twice.
   */
  #onResult(event) {
    const results = event.results;
    if (!results || !Number.isInteger(results.length)) return;
    const from = Number.isInteger(event.resultIndex) && event.resultIndex >= 0 ? event.resultIndex : 0;
    let tail = results.length;
    while (tail > 0 && !isFinalResult(results[tail - 1])) tail--;

    for (let index = from; index < tail; index++) {
      // A result that is not final before a final one is left until Chrome makes it final, so that
      // only one interim is ever open.
      if (isFinalResult(results[index])) this.#emit(this.#base + index, transcriptOf(results[index]), true);
    }

    const pieces = [];
    for (let index = tail; index < results.length; index++) pieces.push(transcriptOf(results[index]));
    const interim = pieces.join(" ").replace(/\s+/g, " ").trim();
    const number = interim ? this.#base + tail : null;
    const open = this.#openInterim;
    if (open !== null && open !== number && !this.#sent.get(open)?.final) {
      // Chrome dropped the words it had guessed: the guess is withdrawn, not left to be frozen later.
      this.#emit(open, "", false);
    }
    if (tail < results.length) this.#emit(this.#base + tail, interim, false);
    this.#openInterim = number;
  }

  /** Send one transcript event, unless it says nothing new about its utterance. */
  #emit(utterance, text, final) {
    const before = this.#sent.get(utterance);
    if (before) {
      // A final freezes its utterance: nothing may follow it.
      if (before.final) return;
      if (before.text === text && before.final === final) return;
    } else if (!text) {
      // There is no earlier guess to withdraw or to freeze.
      return;
    }
    this.#sent.set(utterance, { text, final });
    pageUtterances.markUsed(utterance);
    this.#call(this.onevent, { text, final, utterance });
  }

  #onError(event) {
    if (!this.#wanted) return;
    const code = event && typeof event.error === "string" ? event.error : "";
    let detail;
    if (code === "not-allowed" && this.#hasListened && pageHidden()) {
      // Permission was given and worked: Chrome refuses the microphone to a hidden tab. Showing
      // the tab again is enough, so this is not the end of listening.
      this.#waitForVisible = true;
      detail = TAB_HIDDEN;
    } else if (FATAL_ERRORS[code]) {
      this.#giveUp(FATAL_ERRORS[code](this));
      return;
    } else {
      detail =
        RESTART_DETAILS[code] ||
        `Chrome reported a problem with speech recognition (${code || "no code"}). Trying again.`;
    }
    this.#lastErrorCode = code;
    if (code === "phrases-not-supported" && this.#recognition) this.#clearPhrases(this.#recognition);
    if (this.#sessionOpen) {
      // The usual order: the error, then "end", which shows this detail while it restarts.
      this.#restartDetail = detail;
    } else {
      // Chrome sent "end" first and the restart is already waiting: say why now.
      this.#setStatus("starting", this.#waitForVisible && pageHidden() ? TAB_HIDDEN : detail);
      if (this.#waitForVisible && pageHidden()) {
        clearTimeout(this.#timer);
        this.#timer = null;
      }
    }
  }

  /** A tab shown again restarts a session that waits for it at once, without the pause. */
  #onVisibilityChange() {
    if (pageHidden() || !this.#wanted || this.#sessionOpen || !this.#waitForVisible) return;
    clearTimeout(this.#timer);
    this.#pause = FIRST_PAUSE_MS;
    this.#open();
  }

  #onEnd() {
    const lasted = this.#sessionStartedAt === null ? 0 : performance.now() - this.#sessionStartedAt;
    this.#closeSession();
    if (!this.#wanted) return;
    if (!this.#hasListened) {
      this.#failedAttempts += 1;
      if (this.#failedAttempts >= ATTEMPTS_BEFORE_FIRST_START) {
        this.#giveUp(NEVER_STARTED[this.#lastErrorCode] || NEVER_STARTED_OTHER);
        return;
      }
    }
    if (lasted > HEALTHY_SESSION_MS) this.#pause = FIRST_PAUSE_MS;
    this.#scheduleRestart();
  }

  /** End listening because of a problem that starting again by itself cannot solve. */
  #giveUp(message) {
    this.#wanted = false;
    this.#waitForVisible = false;
    clearTimeout(this.#timer);
    this.#timer = null;
    this.#setStatus("error", message);
    this.#rejectStart(message);
    if (this.#sessionOpen && this.#recognition) {
      // Chrome normally ends the session after such an error by itself. Aborting makes sure the
      // microphone is released even when it does not.
      try {
        this.#recognition.abort();
      } catch {
        this.#closeSession();
      }
    }
  }

  /** Mark the session as over and freeze what it left open. */
  #closeSession() {
    this.#sessionOpen = false;
    this.#sessionStartedAt = null;
    this.#openInterim = null;
    // A guess Chrome never confirmed is frozen as it is, so the words that were heard
    // are not lost and the next session starts from clean numbers.
    for (const [utterance, last] of this.#sent) {
      if (!last.final && last.text) this.#emit(utterance, last.text, true);
    }
    if (this.#pendingStop) {
      this.#pendingStop.resolve();
      this.#pendingStop = null;
    }
  }

  /** Start a new session after the current pause, and make the next pause longer. */
  #scheduleRestart() {
    if (this.#waitForVisible && pageHidden()) {
      this.#restartDetail = "";
      this.#setStatus("starting", TAB_HIDDEN);
      clearTimeout(this.#timer);
      this.#timer = null;
      return;
    }
    const wait = this.#pause;
    this.#pause = Math.min(this.#pause * 2, LONGEST_PAUSE_MS);
    this.#setStatus("starting", this.#restartDetail || "Chrome paused listening. Listening starts again by itself.");
    this.#restartDetail = "";
    clearTimeout(this.#timer);
    this.#timer = setTimeout(() => this.#open(), wait);
  }

  #rejectStart(message) {
    if (!this.#pendingStart) return;
    const pending = this.#pendingStart;
    this.#pendingStart = null;
    pending.reject(new Error(message));
  }

  #setStatus(state, detail) {
    if (state === this.#state && detail === this.#detail) return;
    this.#state = state;
    this.#detail = detail;
    this.#call(this.onstatus, { state, detail });
  }

  /** Call a listener of the page. A mistake in the page must not stop the recognition. */
  #call(listener, payload) {
    if (typeof listener !== "function") return;
    try {
      listener(payload);
    } catch (error) {
      console.error("A speech-to-text listener of the page failed.", error);
    }
  }
}

/** Tell whether a SpeechRecognitionResult is final. */
function isFinalResult(result) {
  return Boolean(result && result.isFinal);
}

/** The best transcript of a SpeechRecognitionResult, with white space tidied, or "" when it has none. */
function transcriptOf(result) {
  const best = result && result[0];
  const text = best && typeof best.transcript === "string" ? best.transcript : "";
  return text.replace(/\s+/g, " ").trim();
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
