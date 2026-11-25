/**
 * The parts of the speech-to-text adapters that need no browser.
 *
 * Everything here is a plain function or a small object with plain state, so it can be
 * tested in Node: the option defaults, the utterance numbers shared by all engines, the
 * WhisperLiveKit URL, the resampler, the 16-bit conversion, the frame chunker and the
 * conversion of WhisperLiveKit updates into transcript events.
 */

/** The sample rate WhisperLiveKit expects for raw PCM input. */
export const WHISPER_SAMPLE_RATE = 16000;

/** How many bytes one audio frame holds: 100 ms of 16 kHz, 16-bit, mono audio. */
export const FRAME_BYTES = 3200;

/** The longest context string WhisperLiveKit accepts, in characters. */
export const CONTEXT_LIMIT = 1000;

/** The address of a WhisperLiveKit server started with its default host and port. */
export const DEFAULT_WHISPER_URL = "ws://localhost:8000/asr";

/**
 * Fill in the defaults of the options an adapter is created with.
 *
 * Wrong values never throw here, because the page passes on what a person typed:
 * a boost outside 0 to 10 is brought back into that range, and phrases that are not
 * text or are empty are left out.
 *
 * @param {object} [options]
 * @returns {{ lang: string, phrases: string[], url: string, onDevice: boolean, boost: number }}
 */
export function normalizeOptions(options) {
  const given = options && typeof options === "object" ? options : {};
  const lang = typeof given.lang === "string" && given.lang.trim() ? given.lang.trim() : "en-US";
  const url = typeof given.url === "string" && given.url.trim() ? given.url.trim() : DEFAULT_WHISPER_URL;
  const boost = Number.isFinite(given.boost) ? Math.min(10, Math.max(0, given.boost)) : 5;
  return { lang, phrases: cleanPhrases(given.phrases), url, onDevice: given.onDevice === true, boost };
}

/**
 * Keep the usable phrases of a list: text only, trimmed, without control characters, not empty, each one once.
 *
 * @param {unknown} phrases
 * @returns {string[]}
 */
export function cleanPhrases(phrases) {
  if (!Array.isArray(phrases)) return [];
  const seen = new Set();
  const kept = [];
  for (const phrase of phrases) {
    if (typeof phrase !== "string") continue;
    // WhisperLiveKit refuses a whole session whose context holds a NUL character, so control
    // characters, which no phrase needs, are dropped.
    // eslint-disable-next-line no-control-regex
    const text = phrase.replace(/\s+/g, " ").replace(/[\u0000-\u001f\u007f]/g, "").trim();
    if (!text || seen.has(text)) continue;
    seen.add(text);
    kept.push(text);
  }
  return kept;
}

// ----------------------------------------------------------------- utterance numbers

/**
 * Make a counter of utterance numbers.
 *
 * Numbers start at 1, because the director reads 0 as "this client does not number its
 * utterances". They only go up. `firstFree()` is the lowest number never used, `markUsed(n)`
 * records a number an engine put on an event, and `claim()` does both in one step.
 *
 * @returns {{ firstFree: () => number, markUsed: (n: number) => void, claim: () => number }}
 */
export function createUtteranceCounter() {
  let highest = 0;
  return {
    firstFree: () => highest + 1,
    markUsed(n) {
      if (Number.isInteger(n) && n > highest) highest = n;
    },
    claim() {
      highest += 1;
      return highest;
    },
  };
}

/**
 * The one counter of this page session. Every adapter uses it, so a number is never used
 * twice, not after an engine restarts and not after the page swaps one engine for another.
 */
export const pageUtterances = createUtteranceCounter();

// ----------------------------------------------------------------- WhisperLiveKit URL

/**
 * Join phrases into the context string for WhisperLiveKit, at most `limit` characters long.
 *
 * Whole phrases are kept for as long as they fit, so the model is never handed half a
 * name. Only when the very first phrase is longer than the limit is it cut, and then
 * never in the middle of a character pair such as an emoji, which could not be sent.
 *
 * @param {unknown} phrases
 * @param {number} [limit]
 * @returns {string}
 */
export function contextString(phrases, limit = CONTEXT_LIMIT) {
  const max = Number.isFinite(limit) && limit > 0 ? Math.floor(limit) : 0;
  let joined = "";
  for (const phrase of cleanPhrases(phrases)) {
    const next = joined ? `${joined}, ${phrase}` : phrase;
    if (next.length > max) {
      if (!joined) joined = cutText(phrase, max);
      break;
    }
    joined = next;
  }
  return joined;
}

/** Cut text to `max` UTF-16 units without leaving half of a surrogate pair at the end. */
function cutText(text, max) {
  let cut = text.slice(0, max);
  const last = cut.charCodeAt(cut.length - 1);
  if (last >= 0xd800 && last <= 0xdbff) cut = cut.slice(0, -1);
  return cut.trimEnd();
}

/**
 * Turn a browser language tag into the language code WhisperLiveKit takes.
 *
 * "en-US" becomes "en". An empty or unusable tag becomes "auto", which lets the server detect it.
 *
 * @param {unknown} lang
 * @returns {string}
 */
export function whisperLanguage(lang) {
  if (typeof lang !== "string") return "auto";
  const primary = lang.trim().split(/[-_]/)[0].toLowerCase();
  return /^[a-z]{2,3}$/.test(primary) ? primary : "auto";
}

/**
 * Build the WebSocket address of a WhisperLiveKit session.
 *
 * The result is `url?language=<code>&mode=full&context=<phrases>`. The context is left out
 * when there are no phrases, because some server backends refuse a session that sends one.
 *
 * @param {string} url
 * @param {string} lang
 * @param {unknown} phrases
 * @returns {string}
 */
export function whisperUrl(url, lang, phrases) {
  const base = typeof url === "string" && url.trim() ? url.trim() : DEFAULT_WHISPER_URL;
  const context = contextString(phrases);
  let query = `language=${encodeURIComponent(whisperLanguage(lang))}&mode=full`;
  if (context) query += `&context=${encodeURIComponent(context)}`;
  const joiner = !base.includes("?") ? "?" : base.endsWith("?") || base.endsWith("&") ? "" : "&";
  return `${base}${joiner}${query}`;
}

// ----------------------------------------------------------------- audio

/**
 * Make a resampler that can be fed a stream of audio in pieces of any size.
 *
 * Every output sample is the average of the input over its own span of time, with the two
 * ends of the span weighted by how much of an input sample they cover. Averaging is a
 * simple low-pass filter, so going down from 48 kHz does not fold high tones into the
 * speech band the way picking every third sample would. The position between pieces is
 * kept in whole numbers, so hours of audio never drift by a sample.
 *
 * @param {number} fromRate the rate of the input, in samples per second
 * @param {number} [toRate] the rate of the output
 * @returns {{ push: (input: Float32Array) => Float32Array, reset: () => void }}
 */
export function createResampler(fromRate, toRate = WHISPER_SAMPLE_RATE) {
  const from = Math.round(fromRate);
  const to = Math.round(toRate);
  if (!(from > 0) || !(to > 0)) {
    throw new Error(`The resampler needs two sample rates above zero. It was given ${fromRate} and ${toRate}.`);
  }
  // One input sample is `to` units wide and one output sample needs `from` units,
  // which keeps every position a whole number whatever the two rates are.
  let sum = 0;
  let filled = 0;
  return {
    push(input) {
      const out = new Float32Array(Math.floor((filled + input.length * to) / from));
      let n = 0;
      for (let i = 0; i < input.length; i++) {
        const sample = Number.isFinite(input[i]) ? input[i] : 0;
        let left = to;
        while (filled + left >= from) {
          const take = from - filled;
          out[n++] = (sum + sample * take) / from;
          sum = 0;
          filled = 0;
          left -= take;
        }
        sum += sample * left;
        filled += left;
      }
      return out;
    },
    reset() {
      sum = 0;
      filled = 0;
    },
  };
}

/**
 * Resample one complete piece of audio. For a live stream use `createResampler` instead.
 *
 * @param {Float32Array} input
 * @param {number} fromRate
 * @param {number} [toRate]
 * @returns {Float32Array}
 */
export function resample(input, fromRate, toRate = WHISPER_SAMPLE_RATE) {
  return createResampler(fromRate, toRate).push(input);
}

/**
 * Convert samples between -1 and 1 into 16-bit little-endian PCM bytes.
 *
 * Samples outside the range are clipped to the loudest value instead of wrapping around,
 * which would turn a loud voice into a crackle. A sample that is not a number becomes silence.
 *
 * @param {Float32Array | number[]} samples
 * @returns {Uint8Array} two bytes per sample
 */
export function floatToPcm16(samples) {
  const bytes = new Uint8Array(samples.length * 2);
  const view = new DataView(bytes.buffer);
  for (let i = 0; i < samples.length; i++) {
    const sample = samples[i];
    let value = 0;
    if (sample >= 1) value = 0x7fff;
    else if (sample <= -1) value = -0x8000;
    else if (sample === sample) value = Math.round(sample < 0 ? sample * 0x8000 : sample * 0x7fff);
    view.setInt16(i * 2, value, true);
  }
  return bytes;
}

/**
 * Make a chunker that cuts a stream of bytes into frames of one fixed size.
 *
 * `push(bytes)` returns the frames that became complete. `flush()` returns what is left
 * over as one last, shorter frame, or null when nothing is left.
 *
 * @param {number} [frameBytes]
 * @returns {{ push: (bytes: Uint8Array) => Uint8Array[], flush: () => Uint8Array | null }}
 */
export function createFrameChunker(frameBytes = FRAME_BYTES) {
  if (!Number.isInteger(frameBytes) || frameBytes <= 0) {
    throw new Error(`A frame must hold a whole number of bytes above zero. It was given ${frameBytes}.`);
  }
  let frame = new Uint8Array(frameBytes);
  let used = 0;
  return {
    push(bytes) {
      const frames = [];
      let offset = 0;
      while (offset < bytes.length) {
        const take = Math.min(frameBytes - used, bytes.length - offset);
        frame.set(bytes.subarray(offset, offset + take), used);
        used += take;
        offset += take;
        if (used === frameBytes) {
          frames.push(frame);
          frame = new Uint8Array(frameBytes);
          used = 0;
        }
      }
      return frames;
    },
    flush() {
      if (used === 0) return null;
      const rest = frame.slice(0, used);
      used = 0;
      return rest;
    },
  };
}

/**
 * Make the whole audio path for WhisperLiveKit: microphone samples in, PCM frames out.
 *
 * `push(samples)` takes mono samples at the microphone's rate and returns the complete
 * 100 ms frames of 16 kHz, 16-bit little-endian PCM. `flush()` returns the last partial frame.
 *
 * @param {number} fromRate the sample rate of the microphone audio
 * @returns {{ push: (samples: Float32Array) => Uint8Array[], flush: () => Uint8Array | null }}
 */
export function createPcmPipeline(fromRate) {
  const resampler = createResampler(fromRate, WHISPER_SAMPLE_RATE);
  const chunker = createFrameChunker(FRAME_BYTES);
  return {
    push: (samples) => chunker.push(floatToPcm16(resampler.push(samples))),
    flush: () => chunker.flush(),
  };
}

// ----------------------------------------------------------------- updates to events

/** Split text into words on white space. */
function wordsOf(text) {
  const trimmed = typeof text === "string" ? text.trim() : "";
  return trimmed ? trimmed.split(/\s+/) : [];
}

/**
 * The form of a word used to tell whether two words are the same: lower case, without
 * punctuation at its two ends. The server often adds a comma or a capital letter to a
 * word it already sent, and that must not count as a new word.
 */
function wordKey(word) {
  const bare = word.toLowerCase().replace(/^[^\p{L}\p{N}]+|[^\p{L}\p{N}]+$/gu, "");
  return bare || word;
}

/**
 * Read the committed words out of a WhisperLiveKit update.
 *
 * Lines with speaker -2 mark silence and are skipped, and so are lines without text.
 *
 * @param {unknown} lines the `lines` field of an update
 * @returns {string[]}
 */
export function committedWords(lines) {
  if (!Array.isArray(lines)) return [];
  const words = [];
  for (const line of lines) {
    if (!line || typeof line !== "object" || line.speaker === -2) continue;
    for (const word of wordsOf(line.text)) words.push(word);
  }
  return words;
}

/**
 * Make the tracker that turns WhisperLiveKit updates into transcript events.
 *
 * The server sends its whole committed transcript on every update, plus a buffer of text
 * it is not sure of yet. The page wants events: an interim event holds the whole text of
 * the utterance in progress, a final event freezes it.
 *
 * - `update(message)` returns the events one update leads to. Committed words that are new
 *   since the last update become one final event. When the server rewrote words it had
 *   committed before, only what follows the longest common run of words at the start is
 *   sent, as a new final. Finals are never taken back. The buffer becomes an interim event
 *   for the next utterance number. When the buffer empties, an interim with empty text
 *   withdraws the old guess. The same interim is never sent twice in a row.
 * - `endSession()` is for a lost connection or the end of listening. The server's next
 *   transcript starts from nothing, so the committed words are forgotten. A guess that was
 *   still on the table is frozen as a final event, because no better version will arrive
 *   and words that were heard must not be lost.
 *
 * @param {() => number} [claim] gives the next free utterance number. By default the tracker counts from 1.
 * @returns {{ update: (message: unknown) => Array<{ text: string, final: boolean, utterance: number }>,
 *             endSession: () => Array<{ text: string, final: boolean, utterance: number }> }}
 */
export function createUpdateTracker(claim) {
  let own = 0;
  const next = typeof claim === "function" ? claim : () => ++own;
  /** Comparison keys of the committed words sent as finals in this server session. */
  let sent = [];
  /** The number of the utterance in progress, or null when the next event must claim one. */
  let current = null;
  let interim = "";

  const number = () => {
    if (current === null) current = next();
    return current;
  };

  return {
    update(message) {
      const events = [];
      if (!message || typeof message !== "object") return events;

      if (Array.isArray(message.lines)) {
        const words = committedWords(message.lines);
        const keys = words.map(wordKey);
        let common = 0;
        while (common < keys.length && common < sent.length && keys[common] === sent[common]) common++;
        if (common < keys.length) {
          events.push({ text: words.slice(common).join(" "), final: true, utterance: number() });
          current = null;
          interim = "";
          sent = keys;
        }
        // When the server only dropped words from the end, what was sent is kept as it is,
        // so the same words coming back in a later update are not said twice.
      }

      if (typeof message.buffer_transcription === "string") {
        const text = message.buffer_transcription.replace(/\s+/g, " ").trim();
        if (text !== interim) {
          events.push({ text, final: false, utterance: number() });
          interim = text;
        }
      }
      return events;
    },

    endSession() {
      const events = [];
      if (interim) events.push({ text: interim, final: true, utterance: number() });
      sent = [];
      current = null;
      interim = "";
      return events;
    },
  };
}
