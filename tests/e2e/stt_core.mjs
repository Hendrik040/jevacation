/**
 * Node tests of the speech-to-text logic that needs no browser (stage/stt/core.js):
 * WhisperLiveKit updates turned into transcript events, the resampler, the 16-bit
 * conversion, the frame chunker, the context string and the option defaults.
 *
 * Run from the repository root: node --test "tests/e2e/stt_*.mjs"
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import {
  CONTEXT_LIMIT,
  FRAME_BYTES,
  cleanPhrases,
  committedWords,
  contextString,
  createFrameChunker,
  createPcmPipeline,
  createResampler,
  createUpdateTracker,
  createUtteranceCounter,
  floatToPcm16,
  normalizeOptions,
  resample,
  whisperLanguage,
  whisperUrl,
} from "../../stage/stt/core.js";

/** Build a full-mode update the way WhisperLiveKit sends it. */
function update(lines, buffer = "", status = "active_transcription") {
  return {
    status,
    lines: lines.map((line) =>
      typeof line === "string" ? { speaker: 1, text: line, start: "0:00:00", end: "0:00:01" } : line,
    ),
    buffer_transcription: buffer,
    buffer_diarization: "",
  };
}

const SILENCE = { speaker: -2, text: "", start: "0:00:01", end: "0:00:06" };

/** Feed updates to a fresh tracker and return every event in order. */
function run(updates, tracker = createUpdateTracker()) {
  return updates.flatMap((message) => tracker.update(message));
}

describe("updates to events", () => {
  test("a line that grows sends only the new words, each time as a new final", () => {
    const events = run([update(["Hello"]), update(["Hello world"]), update(["Hello world, how are you?"])]);
    assert.deepEqual(events, [
      { text: "Hello", final: true, utterance: 1 },
      { text: "world", final: true, utterance: 2 },
      { text: "how are you?", final: true, utterance: 3 },
    ]);
  });

  test("new lines are joined to the earlier ones with a space", () => {
    const events = run([
      update(["One two."]),
      update(["One two.", "Three four."]),
      update(["One two.", "Three four.", "Five."]),
    ]);
    assert.deepEqual(
      events.map((e) => e.text),
      ["One two.", "Three four.", "Five."],
    );
    assert.deepEqual(
      events.map((e) => e.utterance),
      [1, 2, 3],
    );
    assert.ok(events.every((e) => e.final));
  });

  test("the buffer is an interim for the next number and the final takes that same number", () => {
    const events = run([
      update([], "Hello wor"),
      update([], "Hello world how"),
      update(["Hello world"], "how are"),
      update(["Hello world how are you"], ""),
    ]);
    assert.deepEqual(events, [
      { text: "Hello wor", final: false, utterance: 1 },
      { text: "Hello world how", final: false, utterance: 1 },
      { text: "Hello world", final: true, utterance: 1 },
      { text: "how are", final: false, utterance: 2 },
      { text: "how are you", final: true, utterance: 2 },
    ]);
  });

  test("silence lines and lines without text are skipped", () => {
    const events = run([
      update(["Before the pause."]),
      update(["Before the pause.", SILENCE]),
      update(["Before the pause.", SILENCE, { speaker: 1, text: null }, { speaker: 1, text: "   " }, "After it."]),
      update([{ speaker: -2, text: "never spoken" }]),
    ]);
    assert.deepEqual(events, [
      { text: "Before the pause.", final: true, utterance: 1 },
      { text: "After it.", final: true, utterance: 2 },
    ]);
  });

  test("a buffer that empties withdraws the guess with an empty interim, once", () => {
    const events = run([update([], "maybe"), update([], ""), update([], ""), update([], "again")]);
    assert.deepEqual(events, [
      { text: "maybe", final: false, utterance: 1 },
      { text: "", final: false, utterance: 1 },
      { text: "again", final: false, utterance: 1 },
    ]);
  });

  test("an empty buffer on the very first update sends nothing", () => {
    assert.deepEqual(run([update([], ""), update([], "   ")]), []);
  });

  test("the same update repeated sends nothing new", () => {
    const one = update(["Hello world"], "and then");
    const events = run([one, one, one, structuredClone(one)]);
    assert.deepEqual(events, [
      { text: "Hello world", final: true, utterance: 1 },
      { text: "and then", final: false, utterance: 2 },
    ]);
  });

  test("an unchanged buffer is sent again after a final, because the number moved on", () => {
    const events = run([update([], "so"), update(["first"], "so")]);
    assert.deepEqual(events, [
      { text: "so", final: false, utterance: 1 },
      { text: "first", final: true, utterance: 1 },
      { text: "so", final: false, utterance: 2 },
    ]);
  });

  test("a rewritten prefix sends only what follows the longest common run of words", () => {
    const events = run([update(["the cat sat on the mat"]), update(["the cat sat in the hat today"])]);
    assert.deepEqual(events, [
      { text: "the cat sat on the mat", final: true, utterance: 1 },
      { text: "in the hat today", final: true, utterance: 2 },
    ]);
  });

  test("a completely different transcript is sent whole and earlier finals stay", () => {
    const events = run([update(["alpha beta"]), update(["gamma delta"])]);
    assert.deepEqual(
      events.map((e) => [e.text, e.final, e.utterance]),
      [
        ["alpha beta", true, 1],
        ["gamma delta", true, 2],
      ],
    );
  });

  test("punctuation or a capital letter added to a sent word is not a new word", () => {
    const events = run([update(["hello world"]), update(["Hello, world. How are you?"])]);
    assert.deepEqual(events, [
      { text: "hello world", final: true, utterance: 1 },
      { text: "How are you?", final: true, utterance: 2 },
    ]);
  });

  test("words the server drops from the end are not said twice when they come back", () => {
    const events = run([update(["one two three"]), update(["one two"]), update(["one two three four"])]);
    assert.deepEqual(
      events.map((e) => e.text),
      ["one two three", "four"],
    );
  });

  test("words are compared whole, so a longer word is a different word", () => {
    const events = run([update(["we test"]), update(["we tested it"])]);
    assert.deepEqual(
      events.map((e) => e.text),
      ["we test", "tested it"],
    );
  });

  test("line breaks and repeated spaces never reach an event", () => {
    const events = run([update(["  Hello \n world  "], "  and\tthen  ")]);
    assert.deepEqual(events, [
      { text: "Hello world", final: true, utterance: 1 },
      { text: "and then", final: false, utterance: 2 },
    ]);
  });

  test("unicode text is kept as it is", () => {
    const events = run([update(["Größe naïve 日本語 👍"]), update(["Größe naïve 日本語 👍 café"])]);
    assert.deepEqual(
      events.map((e) => e.text),
      ["Größe naïve 日本語 👍", "café"],
    );
  });

  test("messages that are not updates change nothing", () => {
    const tracker = createUpdateTracker();
    for (const message of [null, undefined, 7, "text", [], {}, { lines: "no" }, { buffer_transcription: 5 }]) {
      assert.deepEqual(tracker.update(message), []);
    }
    assert.deepEqual(tracker.update(update(["still works"])), [{ text: "still works", final: true, utterance: 1 }]);
  });

  test("an update without a buffer field leaves the guess on the table", () => {
    const tracker = createUpdateTracker();
    assert.equal(tracker.update(update([], "a guess")).length, 1);
    assert.deepEqual(tracker.update({ status: "no_audio_detected", lines: [] }), []);
    assert.deepEqual(tracker.update(update([], "a guess")), []);
  });

  test("utterance numbers only go up over a long, messy sequence", () => {
    const tracker = createUpdateTracker();
    const events = [];
    const lines = [];
    for (let i = 0; i < 200; i++) {
      if (i % 3 === 0) lines.push(`sentence ${i}.`);
      if (i % 17 === 0 && lines.length) lines[lines.length - 1] = `rewritten ${i}.`;
      events.push(...tracker.update(update(lines, i % 4 === 0 ? "" : `guess ${i}`)));
    }
    const finals = events.filter((e) => e.final).map((e) => e.utterance);
    assert.ok(finals.length > 60);
    assert.deepEqual(finals, [...new Set(finals)], "a final never reuses a number");
    for (let i = 1; i < events.length; i++) assert.ok(events[i].utterance >= events[i - 1].utterance);
    const frozen = new Set();
    for (const event of events) {
      assert.ok(!frozen.has(event.utterance), "no event follows the final of its utterance");
      if (event.final) frozen.add(event.utterance);
    }
  });

  test("a thousand committed lines stay fast and send one word per update", () => {
    const tracker = createUpdateTracker();
    const lines = [];
    let count = 0;
    for (let i = 0; i < 1000; i++) {
      lines.push(`word${i}`);
      count += tracker.update(update(lines)).length;
    }
    assert.equal(count, 1000);
  });

  test("ending the session freezes the open guess and forgets the committed words", () => {
    const tracker = createUpdateTracker();
    run([update(["Hello world"], "and the")], tracker);
    assert.deepEqual(tracker.endSession(), [{ text: "and the", final: true, utterance: 2 }]);
    assert.deepEqual(tracker.endSession(), [], "a second end has nothing left to freeze");
    // The server starts again from nothing: the same words are new speech, with new numbers.
    assert.deepEqual(tracker.update(update(["Hello world"], "again")), [
      { text: "Hello world", final: true, utterance: 3 },
      { text: "again", final: false, utterance: 4 },
    ]);
  });

  test("ending a session with nothing open sends nothing and keeps the numbers going up", () => {
    const tracker = createUpdateTracker();
    run([update(["one"])], tracker);
    assert.deepEqual(tracker.endSession(), []);
    assert.deepEqual(tracker.update(update(["two"])), [{ text: "two", final: true, utterance: 2 }]);
  });

  test("a withdrawn guess leaves its number to the next utterance", () => {
    const events = run([update([], "uh"), update([], ""), update(["Right."], "")]);
    assert.deepEqual(events, [
      { text: "uh", final: false, utterance: 1 },
      { text: "", final: false, utterance: 1 },
      { text: "Right.", final: true, utterance: 1 },
    ]);
  });

  test("numbers come from the counter the tracker is given", () => {
    const counter = createUtteranceCounter();
    counter.markUsed(41);
    const tracker = createUpdateTracker(counter.claim);
    assert.deepEqual(
      tracker.update(update(["x"], "y")).map((e) => e.utterance),
      [42, 43],
    );
    assert.equal(counter.firstFree(), 44);
  });

  test("committedWords reads lines and survives odd input", () => {
    assert.deepEqual(committedWords([{ speaker: 1, text: "a b" }, null, 3, { speaker: 2, text: "c" }]), [
      "a",
      "b",
      "c",
    ]);
    assert.deepEqual(committedWords(undefined), []);
    assert.deepEqual(committedWords("a b"), []);
  });
});

describe("utterance counter", () => {
  test("starts at 1, because 0 means an unnumbered client", () => {
    const counter = createUtteranceCounter();
    assert.equal(counter.firstFree(), 1);
    assert.equal(counter.claim(), 1);
    assert.equal(counter.claim(), 2);
  });

  test("never goes back, whatever is marked", () => {
    const counter = createUtteranceCounter();
    counter.markUsed(10);
    counter.markUsed(3);
    counter.markUsed(-5);
    counter.markUsed(2.5);
    counter.markUsed(NaN);
    assert.equal(counter.firstFree(), 11);
    assert.equal(counter.claim(), 11);
    assert.equal(counter.firstFree(), 12);
  });
});

/** A sine wave of `seconds` at `rate` samples per second. */
function sine(frequency, rate, seconds, amplitude = 0.8) {
  const out = new Float32Array(Math.round(rate * seconds));
  for (let i = 0; i < out.length; i++) out[i] = amplitude * Math.sin((2 * Math.PI * frequency * i) / rate);
  return out;
}

/** The largest absolute value, ignoring the first and last few samples. */
function peak(samples) {
  let max = 0;
  for (let i = 8; i < samples.length - 8; i++) max = Math.max(max, Math.abs(samples[i]));
  return max;
}

/** How strongly `samples` contain a tone of `frequency`, as the amplitude of that tone. */
function toneAmplitude(samples, frequency, rate) {
  let re = 0;
  let im = 0;
  for (let i = 0; i < samples.length; i++) {
    re += samples[i] * Math.cos((2 * Math.PI * frequency * i) / rate);
    im += samples[i] * Math.sin((2 * Math.PI * frequency * i) / rate);
  }
  return (2 * Math.hypot(re, im)) / samples.length;
}

describe("resampler", () => {
  test("one second at 48000 becomes exactly 16000 samples with the same loudness", () => {
    const out = resample(sine(440, 48000, 1), 48000, 16000);
    assert.equal(out.length, 16000);
    assert.ok(Math.abs(peak(out) - 0.8) < 0.01, `peak was ${peak(out)}`);
    assert.ok(Math.abs(toneAmplitude(out, 440, 16000) - 0.8) < 0.01);
  });

  test("one second at 44100 becomes exactly 16000 samples with the same loudness", () => {
    const out = resample(sine(440, 44100, 1), 44100, 16000);
    assert.equal(out.length, 16000);
    assert.ok(Math.abs(peak(out) - 0.8) < 0.01, `peak was ${peak(out)}`);
    assert.ok(Math.abs(toneAmplitude(out, 440, 16000) - 0.8) < 0.01);
  });

  test("an output sample is the average of the input it covers, not one picked sample", () => {
    assert.deepEqual([...resample(Float32Array.from([0, 0.25, 0.5, 1, 1, -0.5]), 48000, 16000)], [0.25, 0.5]);
    // Rates 3 to 2: an input sample is 2 units wide and an output sample takes 3 units.
    const out = resample(Float32Array.from([0.3, 0.6, 0.9]), 3, 2);
    assert.equal(out.length, 2);
    assert.ok(Math.abs(out[0] - (2 * 0.3 + 0.6) / 3) < 1e-6);
    assert.ok(Math.abs(out[1] - (0.6 + 2 * 0.9) / 3) < 1e-6);
  });

  test("a tone too high for 16 kHz is damped instead of folded into the speech band at full strength", () => {
    const out = resample(sine(20000, 48000, 0.5), 48000, 16000);
    assert.ok(peak(out) < 0.25, `the peak was ${peak(out)}; picking every third sample would give 0.8`);
  });

  test("the tone keeps its pitch", () => {
    const out = resample(sine(1000, 44100, 1), 44100, 16000);
    assert.ok(toneAmplitude(out, 1000, 16000) > 0.75);
    assert.ok(toneAmplitude(out, 1500, 16000) < 0.02);
  });

  test("a constant signal stays exactly constant", () => {
    for (const rate of [48000, 44100, 22050, 96000]) {
      const out = resample(new Float32Array(rate / 10).fill(0.5), rate, 16000);
      assert.equal(out.length, 1600);
      assert.ok(
        out.every((v) => Math.abs(v - 0.5) < 1e-6),
        `rate ${rate}`,
      );
    }
  });

  test("feeding small pieces gives the same samples as feeding everything at once", () => {
    for (const rate of [48000, 44100]) {
      const input = sine(300, rate, 0.5);
      const whole = resample(input, rate, 16000);
      const resampler = createResampler(rate, 16000);
      const parts = [];
      // 128 samples is what an AudioWorklet hands over; 441 and 1 are awkward on purpose.
      const sizes = [128, 441, 1, 128, 7];
      for (let at = 0, k = 0; at < input.length; k++) {
        const size = sizes[k % sizes.length];
        parts.push(resampler.push(input.subarray(at, at + size)));
        at += size;
      }
      const joined = Float32Array.from(parts.flatMap((p) => [...p]));
      assert.equal(joined.length, whole.length);
      for (let i = 0; i < whole.length; i++)
        assert.ok(Math.abs(joined[i] - whole[i]) < 1e-6, `rate ${rate}, sample ${i}`);
    }
  });

  test("an hour of 44100 audio in worklet-sized pieces never drifts by a sample", () => {
    const resampler = createResampler(44100, 16000);
    const piece = new Float32Array(128);
    let produced = 0;
    const pieces = Math.floor((44100 * 3600) / 128);
    for (let i = 0; i < pieces; i++) produced += resampler.push(piece).length;
    assert.equal(produced, Math.floor((pieces * 128 * 16000) / 44100));
  });

  test("the same rate passes the samples through", () => {
    const input = Float32Array.from([0.1, -0.2, 0.3]);
    assert.deepEqual([...resample(input, 16000, 16000)], [...input]);
  });

  test("a lower rate is brought up to 16000", () => {
    const out = resample(sine(200, 8000, 1), 8000, 16000);
    assert.equal(out.length, 16000);
    assert.ok(Math.abs(peak(out) - 0.8) < 0.02);
  });

  test("empty input gives empty output, and input shorter than one output sample is kept for later", () => {
    const resampler = createResampler(48000, 16000);
    assert.equal(resampler.push(new Float32Array(0)).length, 0);
    assert.equal(resampler.push(Float32Array.from([0.3])).length, 0);
    assert.equal(resampler.push(Float32Array.from([0.3])).length, 0);
    const out = resampler.push(Float32Array.from([0.3]));
    assert.equal(out.length, 1);
    assert.ok(Math.abs(out[0] - 0.3) < 1e-6);
  });

  test("reset forgets the audio kept for later", () => {
    const resampler = createResampler(48000, 16000);
    resampler.push(Float32Array.from([1, 1]));
    resampler.reset();
    const out = resampler.push(Float32Array.from([0, 0, 0]));
    assert.deepEqual([...out], [0]);
  });

  test("samples that are not numbers count as silence", () => {
    const out = resample(Float32Array.from([NaN, Infinity, -Infinity]), 48000, 16000);
    assert.deepEqual([...out], [0]);
  });

  test("rates that are not above zero are refused with a plain message", () => {
    assert.throws(() => createResampler(0, 16000), /two sample rates above zero/);
    assert.throws(() => createResampler(48000, -1), /two sample rates above zero/);
    assert.throws(() => createResampler(NaN, 16000), /two sample rates above zero/);
  });
});

describe("16-bit conversion", () => {
  /** Read the bytes back as signed 16-bit little-endian numbers. */
  const read = (bytes) => {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    return Array.from({ length: bytes.length / 2 }, (_, i) => view.getInt16(i * 2, true));
  };

  test("the range ends map to the largest 16-bit values", () => {
    assert.deepEqual(read(floatToPcm16([0, 1, -1, 0.5, -0.5])), [0, 32767, -32768, 16384, -16384]);
  });

  test("samples outside the range are clipped and never wrap around", () => {
    assert.deepEqual(
      read(floatToPcm16([1.0001, 2, 1000, Infinity, -1.0001, -2, -1000, -Infinity])),
      [32767, 32767, 32767, 32767, -32768, -32768, -32768, -32768],
    );
  });

  test("a sample that is not a number becomes silence", () => {
    assert.deepEqual(read(floatToPcm16([NaN, 0.25])), [0, 8192]);
  });

  test("the bytes are little-endian, two per sample", () => {
    assert.deepEqual([...floatToPcm16([1, -1])], [0xff, 0x7f, 0x00, 0x80]);
    assert.equal(floatToPcm16(new Float32Array(0)).length, 0);
    assert.equal(floatToPcm16(new Float32Array(1601)).length, 3202);
  });

  test("values just inside the range stay just inside", () => {
    const [high, low] = read(floatToPcm16([0.99999, -0.99999]));
    assert.ok(high === 32767 || high === 32766);
    assert.ok(low === -32768 || low === -32767);
  });
});

describe("frames", () => {
  test("a stream of bytes is cut into frames of exactly 3200 bytes", () => {
    const chunker = createFrameChunker();
    assert.equal(FRAME_BYTES, 3200);
    assert.deepEqual(chunker.push(new Uint8Array(3199)), []);
    const frames = chunker.push(new Uint8Array(3201 + 3100));
    assert.deepEqual(
      frames.map((f) => f.length),
      [3200, 3200],
    );
    assert.equal(chunker.flush().length, 3100);
    assert.equal(chunker.flush(), null);
    assert.deepEqual(
      chunker.push(new Uint8Array(3200)).map((f) => f.length),
      [3200],
      "exactly one frame leaves nothing over",
    );
    assert.equal(chunker.flush(), null);
  });

  test("the bytes come out in order and a frame handed out is never changed later", () => {
    const chunker = createFrameChunker(4);
    const [first] = chunker.push(Uint8Array.from([1, 2, 3, 4, 5]));
    const [second] = chunker.push(Uint8Array.from([6, 7, 8, 9]));
    assert.deepEqual([...first], [1, 2, 3, 4]);
    assert.deepEqual([...second], [5, 6, 7, 8]);
    assert.deepEqual([...chunker.flush()], [9]);
    assert.deepEqual([...first], [1, 2, 3, 4]);
  });

  test("a frame size that is not a whole number above zero is refused", () => {
    assert.throws(() => createFrameChunker(0), /whole number of bytes above zero/);
    assert.throws(() => createFrameChunker(1.5), /whole number of bytes above zero/);
  });

  test("one second of 48000 audio in worklet pieces gives ten frames of 100 ms", () => {
    const pipeline = createPcmPipeline(48000);
    const input = sine(440, 48000, 1);
    const frames = [];
    for (let at = 0; at < input.length; at += 128) frames.push(...pipeline.push(input.subarray(at, at + 128)));
    assert.equal(frames.length, 10);
    assert.ok(frames.every((f) => f.length === 3200));
    assert.equal(pipeline.flush(), null);
  });

  test("44100 audio gives 32000 bytes a second and the rest comes out on flush, always in whole samples", () => {
    const pipeline = createPcmPipeline(44100);
    const input = sine(440, 44100, 1.03);
    let bytes = 0;
    for (let at = 0; at < input.length; at += 441) {
      for (const frame of pipeline.push(input.subarray(at, at + 441))) bytes += frame.length;
    }
    const rest = pipeline.flush();
    assert.equal(bytes, 32000);
    assert.ok(rest.length > 0 && rest.length < 3200);
    assert.equal(rest.length % 2, 0);
    assert.equal(bytes + rest.length, Math.floor((input.length * 16000) / 44100) * 2);
  });
});

describe("context string and URL", () => {
  test("phrases are joined with a comma and a space", () => {
    assert.equal(contextString(["Jev", "Noul", "TypeSafe"]), "Jev, Noul, TypeSafe");
  });

  test("control characters are dropped, because WhisperLiveKit refuses a context with a NUL in it", () => {
    assert.equal(contextString(["Je\u0000v", "No\u0007ul", "\u0000"]), "Jev, Noul");
    assert.deepEqual(cleanPhrases(["a\u007fb", "\u001f"]), ["ab"]);
  });

  test("no phrases, or nothing usable, gives an empty string", () => {
    assert.equal(contextString([]), "");
    assert.equal(contextString(undefined), "");
    assert.equal(contextString("Jev"), "");
    assert.equal(contextString([null, 5, "", "   ", {}]), "");
  });

  test("the limit is 1000 characters and whole phrases are kept", () => {
    assert.equal(CONTEXT_LIMIT, 1000);
    const phrases = Array.from({ length: 400 }, (_, i) => `phrase${i}`);
    const context = contextString(phrases);
    assert.ok(context.length <= 1000);
    assert.ok(context.length > 980, `only ${context.length} characters were used`);
    const kept = context.split(", ");
    assert.deepEqual(kept, phrases.slice(0, kept.length), "only whole phrases, in order");
  });

  test("exactly 1000 characters fit and 1001 do not", () => {
    const exact = ["a".repeat(498), "b".repeat(500)];
    assert.equal(contextString(exact).length, 1000);
    assert.equal(contextString(["a".repeat(498), "b".repeat(501)]), "a".repeat(498));
    assert.equal(contextString(["c".repeat(1000)]).length, 1000);
  });

  test("one phrase longer than the limit is cut to the limit", () => {
    assert.equal(contextString(["x".repeat(5000)]), "x".repeat(1000));
    assert.equal(contextString(["x".repeat(5000), "y"]), "x".repeat(1000));
  });

  test("a cut never leaves half an emoji, which could not be put in a URL", () => {
    const context = contextString(["a".repeat(999) + "👍👍"]);
    assert.equal(context, "a".repeat(999));
    assert.doesNotThrow(() => encodeURIComponent(context));
    const custom = contextString(["👍👍👍"], 3);
    assert.equal(custom, "👍");
  });

  test("phrases are trimmed and repeated phrases are sent once", () => {
    assert.deepEqual(cleanPhrases(["  Jev ", "Jev", "Noul\n", "speculative   fan-out", 3, null]), [
      "Jev",
      "Noul",
      "speculative fan-out",
    ]);
  });

  test("the URL carries the language, full mode and the encoded context", () => {
    const url = whisperUrl("ws://localhost:8000/asr", "en-US", ["Jev", "Noul & co", "fan-out"]);
    assert.equal(url, "ws://localhost:8000/asr?language=en&mode=full&context=Jev%2C%20Noul%20%26%20co%2C%20fan-out");
    const parsed = new URL(url);
    assert.equal(parsed.searchParams.get("language"), "en");
    assert.equal(parsed.searchParams.get("mode"), "full");
    assert.equal(parsed.searchParams.get("context"), "Jev, Noul & co, fan-out");
  });

  test("unicode phrases survive the trip through the URL", () => {
    const phrases = ["Größe", "日本語", "café ☕"];
    assert.equal(
      new URL(whisperUrl("ws://localhost:8000/asr", "de-DE", phrases)).searchParams.get("context"),
      phrases.join(", "),
    );
  });

  test("without phrases the context is left out", () => {
    assert.equal(whisperUrl("ws://localhost:8000/asr", "en-US", []), "ws://localhost:8000/asr?language=en&mode=full");
  });

  test("a URL that already has a query keeps it", () => {
    assert.equal(whisperUrl("ws://h:1/asr?token=abc", "fr", []), "ws://h:1/asr?token=abc&language=fr&mode=full");
    assert.equal(whisperUrl("ws://h:1/asr?", "fr", []), "ws://h:1/asr?language=fr&mode=full");
  });

  test("a very long phrase list still gives a URL whose context is at most 1000 characters", () => {
    const phrases = Array.from({ length: 5000 }, (_, i) => `term ${i}`);
    const context = new URL(whisperUrl("ws://localhost:8000/asr", "en-US", phrases)).searchParams.get("context");
    assert.ok(context.length <= 1000 && context.length > 980);
  });

  test("language tags become WhisperLiveKit language codes", () => {
    assert.equal(whisperLanguage("en-US"), "en");
    assert.equal(whisperLanguage("PT_br"), "pt");
    assert.equal(whisperLanguage("de"), "de");
    assert.equal(whisperLanguage("auto"), "auto");
    assert.equal(whisperLanguage(""), "auto");
    assert.equal(whisperLanguage(undefined), "auto");
    assert.equal(whisperLanguage("x&y=1"), "auto");
  });
});

describe("option defaults", () => {
  test("nothing given means US English, no phrases, the local server, no on-device, boost 5", () => {
    const expected = { lang: "en-US", phrases: [], url: "ws://localhost:8000/asr", onDevice: false, boost: 5 };
    assert.deepEqual(normalizeOptions(), expected);
    assert.deepEqual(normalizeOptions(null), expected);
    assert.deepEqual(normalizeOptions("nonsense"), expected);
  });

  test("given values are kept", () => {
    const options = { lang: "de-DE", phrases: ["Jev"], url: "ws://box:9000/asr", onDevice: true, boost: 7.5 };
    assert.deepEqual(normalizeOptions(options), options);
  });

  test("the boost is held between 0 and 10, and its two ends are allowed", () => {
    assert.equal(normalizeOptions({ boost: 0 }).boost, 0);
    assert.equal(normalizeOptions({ boost: 10 }).boost, 10);
    assert.equal(normalizeOptions({ boost: -1 }).boost, 0);
    assert.equal(normalizeOptions({ boost: 10.01 }).boost, 10);
    assert.equal(normalizeOptions({ boost: NaN }).boost, 5);
    assert.equal(normalizeOptions({ boost: "8" }).boost, 5);
  });

  test("only the value true turns on-device recognition on", () => {
    assert.equal(normalizeOptions({ onDevice: "yes" }).onDevice, false);
    assert.equal(normalizeOptions({ onDevice: 1 }).onDevice, false);
  });
});
