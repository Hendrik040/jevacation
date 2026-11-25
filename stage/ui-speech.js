/**
 * The microphone: a thin layer between the page and the speech-to-text adapters in stage/stt/.
 *
 * The adapter module is loaded only when the microphone is first switched on, and the page keeps
 * working when it is missing or broken: the status then reads "speech-to-text not available".
 * The microphone starts only from a user action, because browsers require that.
 *
 * Whatever goes wrong with the microphone (permission refused, no microphone, a browser without
 * speech recognition, an engine that stops by itself, a tab that was in the background) ends in a
 * status with a plain detail the page can show. Nothing here throws, so the keys always keep working.
 */
import { clipEnd, str } from "./ui-format.js";

/** The engines the director accepts as a transcript source, and the adapters can provide. */
export const ENGINES = ["chrome", "whisper"];

/** Where a local whisper server listens unless the page address says otherwise. */
export const DEFAULT_WHISPER_URL = "ws://localhost:8000/asr";

/** The address of the adapter module. A colleague's code: this page only uses its interface. */
export const ADAPTER_MODULE = "/stage/stt/index.js";

/** What the page says when the engine stopped although nobody asked it to. */
export const STOPPED_BY_ITSELF = "The speech-to-text engine stopped by itself. Press m to start listening again.";

/** What the page says when listening ended while the tab was in the background. */
export const STOPPED_IN_BACKGROUND = "Listening stopped while this tab was in the background. Press m to start listening again.";

/**
 * The engine and the whisper address from the page address: `?stt=chrome` (the default) or
 * `?stt=whisper`, and `?whisper=<ws url>`. An unknown engine or an address that is not a WebSocket
 * address falls back to the default, so a typo cannot stop the talk.
 */
export function speechOptions(search) {
  const params = new URLSearchParams(search || "");
  const wanted = (params.get("stt") || "").trim().toLowerCase();
  const engine = ENGINES.includes(wanted) ? wanted : "chrome";
  const url = (params.get("whisper") || "").trim();
  const whisperUrl = /^wss?:\/\/\S+$/i.test(url) ? url : DEFAULT_WHISPER_URL;
  return { engine, whisperUrl };
}

/**
 * Create the microphone control.
 *
 * `options` is {engine, whisperUrl, phrases() -> list of words, nextUtterance() -> number,
 * onTranscript({text, final, utterance, source}), onStatus({state, detail, engine}), load(),
 * document}. `load` returns the adapter module and is replaceable for tests; `document` is watched
 * for the tab going to the background and back.
 * The states are the adapter's ("idle", "starting", "listening", "error", "stopped") plus
 * "unavailable" when the adapter module cannot be used.
 *
 * Returns {toggle(), start(), stop(), status()}. None of them throws. stop() also works while the
 * microphone is still starting, so a start that hangs can always be cancelled with the same key.
 */
export function createSpeech(options) {
  const engine = options.engine;
  const load = options.load || (() => import(ADAPTER_MODULE));
  const doc = options.document === undefined ? globalThis.document : options.document;
  let adapter = null;
  let current = { state: "idle", detail: "", engine };
  // Every start and every stop opens a new generation. A step that finds a newer generation than
  // its own was overtaken by the presenter and quietly gives up.
  let generation = 0;
  // True from a start until a stop asked for by the presenter.
  let wanted = false;
  // The adapter numbers its utterances from wherever it likes, and may start again after a restart.
  // The page gives each one a fresh number of its own, so two utterances never share a number.
  let numbers = new Map();

  function report(state, detail = "") {
    current = { state, detail: str(detail), engine };
    try {
      options.onStatus?.(current);
    } catch (error) {
      console.warn("The page could not show the microphone status.", error);
    }
  }

  function message(error) {
    return error instanceof Error && error.message ? error.message : String(error ?? "");
  }

  /** Stop an adapter that is no longer wanted. Never throws. */
  async function retire(old) {
    if (!old) return;
    try {
      await old.stop();
    } catch (error) {
      // It is being let go. A failure to stop cleanly changes nothing for the talk.
    }
  }

  async function start() {
    if (current.state === "starting" || current.state === "listening") return;
    const mine = ++generation;
    wanted = true;
    report("starting");
    let module;
    try {
      module = await load();
    } catch (error) {
      console.warn("The speech-to-text module could not be loaded.", error);
      if (mine === generation) report("unavailable", "The speech-to-text module could not be loaded.");
      return;
    }
    if (mine !== generation) return;
    if (typeof module?.createAdapter !== "function") {
      report("unavailable", "The speech-to-text module has no createAdapter function.");
      return;
    }
    let made;
    try {
      made = module.createAdapter(engine, {
        lang: "en-US",
        phrases: [...(options.phrases?.() || [])],
        url: options.whisperUrl,
        onDevice: false,
      });
    } catch (error) {
      report("unavailable", message(error) || "The speech-to-text engine could not be created.");
      return;
    }
    if (!made || typeof made.start !== "function" || typeof made.stop !== "function") {
      report("unavailable", "The speech-to-text engine cannot be started.");
      return;
    }
    // An adapter left over from a failed run must not keep the microphone or send late events.
    const old = adapter;
    adapter = made;
    await retire(old);
    if (mine !== generation) {
      if (adapter === made) adapter = null;
      await retire(made);
      return;
    }
    numbers = new Map();
    made.onevent = (event) => {
      if (adapter !== made || !event || typeof event.text !== "string" || typeof event.final !== "boolean") return;
      const key = Number.isSafeInteger(event.utterance) ? event.utterance : 0;
      if (!numbers.has(key)) numbers.set(key, options.nextUtterance());
      const utterance = numbers.get(key);
      // A final freezes the utterance. If the adapter reuses the number, that is a new utterance.
      if (event.final) numbers.delete(key);
      options.onTranscript?.({ text: clipEnd(event.text), final: event.final, utterance, source: engine });
    };
    made.onstatus = (status) => {
      if (adapter !== made || !status) return;
      const state = str(status.state) || "idle";
      if (state === "stopped" && wanted) {
        // Nobody asked for this. Say so, and let the next press of m start a fresh adapter.
        adapter = null;
        report("stopped", str(status.detail) || STOPPED_BY_ITSELF);
        return;
      }
      report(state, status.detail);
    };
    try {
      await made.start();
    } catch (error) {
      if (adapter === made && mine === generation) {
        // The adapter may have said why already, with the same words or better ones.
        const detail = current.state === "error" && current.detail ? current.detail : message(error);
        report("error", detail || "The microphone could not be started.");
      }
      return;
    }
    // An adapter that reported nothing while starting is taken at its word: start() returned, so it listens.
    if (adapter === made && mine === generation && current.state === "starting") report("listening");
  }

  async function stop() {
    const mine = ++generation;
    wanted = false;
    const old = adapter;
    adapter = null;
    if (!old) {
      if (current.state === "starting") report("stopped");
      return;
    }
    try {
      await old.stop();
    } catch (error) {
      console.warn("The speech-to-text adapter did not stop cleanly.", error);
    }
    if (mine === generation) report("stopped");
  }

  async function toggle() {
    if (current.state === "starting" || current.state === "listening") await stop();
    else await start();
  }

  // A browser may end recognition while the tab is hidden. Back in front, the presenter is told,
  // instead of finding out from slides that no longer follow the talk.
  doc?.addEventListener?.("visibilitychange", () => {
    if (doc.visibilityState !== "visible" || !wanted) return;
    if (current.state === "stopped" || current.state === "idle") {
      adapter = null;
      report("stopped", STOPPED_IN_BACKGROUND);
    }
  });

  return { toggle, start, stop, status: () => current };
}
