/**
 * The microphone: a thin layer between the page and the speech-to-text adapters in stage/stt/.
 *
 * The adapter module is loaded only when the microphone is first switched on, and the page keeps
 * working when it is missing or broken: the status then reads "speech-to-text not available".
 * The microphone starts only from a user action, because browsers require that.
 */
import { clipEnd, str } from "./ui-format.js";

/** The engines the director accepts as a transcript source, and the adapters can provide. */
export const ENGINES = ["chrome", "whisper"];

/** Where a local whisper server listens unless the page address says otherwise. */
export const DEFAULT_WHISPER_URL = "ws://localhost:8000/asr";

/** The address of the adapter module. A colleague's code: this page only uses its interface. */
export const ADAPTER_MODULE = "/stage/stt/index.js";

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
 * onTranscript({text, final, utterance, source}), onStatus({state, detail, engine}), load()}.
 * `load` returns the adapter module and is replaceable for tests.
 * The states are the adapter's ("idle", "starting", "listening", "error", "stopped") plus
 * "unavailable" when the adapter module cannot be used.
 *
 * Returns {toggle(), start(), stop(), status()}. None of them throws.
 */
export function createSpeech(options) {
  const engine = options.engine;
  const load = options.load || (() => import(ADAPTER_MODULE));
  let adapter = null;
  let current = { state: "idle", detail: "", engine };
  let busy = false;
  // The adapter numbers its utterances from wherever it likes, and may start again after a restart.
  // The page gives each one a fresh number of its own, so two utterances never share a number.
  let numbers = new Map();

  function report(state, detail = "") {
    current = { state, detail: str(detail), engine };
    options.onStatus?.(current);
  }

  function message(error) {
    return error instanceof Error && error.message ? error.message : String(error ?? "");
  }

  async function start() {
    if (busy || current.state === "starting" || current.state === "listening") return;
    busy = true;
    try {
      report("starting");
      let module;
      try {
        module = await load();
      } catch (error) {
        console.warn("The speech-to-text module could not be loaded.", error);
        report("unavailable", "The speech-to-text module could not be loaded.");
        return;
      }
      if (typeof module?.createAdapter !== "function") {
        report("unavailable", "The speech-to-text module has no createAdapter function.");
        return;
      }
      const mine = (() => {
        try {
          return module.createAdapter(engine, {
            lang: "en-US",
            phrases: [...(options.phrases?.() || [])],
            url: options.whisperUrl,
            onDevice: false,
          });
        } catch (error) {
          report("unavailable", message(error));
          return null;
        }
      })();
      if (!mine) return;
      // An adapter left over from a failed run must not keep the microphone or send late events.
      const old = adapter;
      adapter = mine;
      if (old) {
        try {
          await old.stop();
        } catch (error) {
          // It failed before. There is nothing more to do with it.
        }
      }
      numbers = new Map();
      mine.onevent = (event) => {
        if (adapter !== mine || !event || typeof event.text !== "string" || typeof event.final !== "boolean") return;
        const key = Number.isSafeInteger(event.utterance) ? event.utterance : 0;
        if (!numbers.has(key)) numbers.set(key, options.nextUtterance());
        const utterance = numbers.get(key);
        // A final freezes the utterance. If the adapter reuses the number, that is a new utterance.
        if (event.final) numbers.delete(key);
        options.onTranscript?.({ text: clipEnd(event.text), final: event.final, utterance, source: engine });
      };
      mine.onstatus = (status) => {
        if (adapter !== mine || !status) return;
        report(str(status.state) || "idle", status.detail);
      };
      try {
        await mine.start();
      } catch (error) {
        if (adapter === mine) report("error", message(error) || "The microphone could not be started.");
        return;
      }
      // An adapter that reported nothing while starting is taken at its word: start() returned, so it listens.
      if (adapter === mine && current.state === "starting") report("listening");
    } finally {
      busy = false;
    }
  }

  async function stop() {
    if (busy) return;
    const mine = adapter;
    if (!mine) return;
    busy = true;
    try {
      await mine.stop();
    } catch (error) {
      console.warn("The speech-to-text adapter did not stop cleanly.", error);
    } finally {
      busy = false;
    }
    if (adapter === mine) {
      adapter = null;
      report("stopped");
    }
  }

  async function toggle() {
    if (current.state === "starting" || current.state === "listening") await stop();
    else await start();
  }

  return { toggle, start, stop, status: () => current };
}
