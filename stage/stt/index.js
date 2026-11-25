/**
 * The speech-to-text engines of the stage page, behind one interface.
 *
 *   import { createAdapter, listEngines } from "/stage/stt/index.js"
 *   const adapter = createAdapter("chrome", { lang: "en-US", phrases: ["Jev", "Noul"] })
 *   adapter.onevent = ({ text, final, utterance }) => ...
 *   adapter.onstatus = ({ state, detail }) => ...     state: idle, starting, listening, error, stopped
 *   await adapter.start()
 *   await adapter.stop()
 *   await adapter.capabilities()                      { supported, onDevice, phrases }
 *   adapter.name
 *
 * Events follow the director's TranscriptEvent: an interim event carries the whole text of
 * its utterance so far and replaces the earlier interim of the same utterance number, and a
 * final event freezes that utterance. An interim with empty text withdraws a guess.
 * Utterance numbers start at 1, only go up and are never used twice in a page session,
 * also when an engine restarts or the page swaps one engine for another.
 */
import { ChromeAdapter } from "./chrome.js";
import { WhisperAdapter } from "./whisper.js";

const ENGINES = [
  {
    name: "chrome",
    label: "Chrome built-in recognition",
    needs: "Chrome with microphone access, and an internet connection unless the on-device language pack is installed",
    create: (options) => new ChromeAdapter(options),
  },
  {
    name: "whisper",
    label: "Local Whisper (WhisperLiveKit)",
    needs: "a WhisperLiveKit server started with --pcm-input",
    create: (options) => new WhisperAdapter(options),
  },
];

/**
 * List the engines the page can offer.
 *
 * @returns {Array<{ name: string, label: string, needs: string }>}
 */
export function listEngines() {
  return ENGINES.map(({ name, label, needs }) => ({ name, label, needs }));
}

/**
 * Create the adapter of one engine. Nothing is started and no permission is asked yet.
 *
 * @param {string} name "chrome" or "whisper"
 * @param {object} [options]
 * @param {string} [options.lang] the language as a BCP 47 tag. Default "en-US".
 * @param {string[]} [options.phrases] names and terms the engine should expect to hear.
 * @param {string} [options.url] the WhisperLiveKit address, for whisper only. Default "ws://localhost:8000/asr".
 * @param {boolean} [options.onDevice] ask Chrome to recognise on this device when it can. Default false.
 * @param {number} [options.boost] how strongly Chrome should favour the phrases, 0 to 10. Default 5.
 * @returns {import("./chrome.js").ChromeAdapter | import("./whisper.js").WhisperAdapter}
 */
export function createAdapter(name, options) {
  const engine = ENGINES.find((candidate) => candidate.name === name);
  if (!engine) {
    const known = ENGINES.map((candidate) => `"${candidate.name}"`).join(" or ");
    throw new Error(`There is no speech-to-text engine called "${String(name)}". Choose ${known}.`);
  }
  return engine.create(options);
}
