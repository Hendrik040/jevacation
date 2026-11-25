/**
 * Small pure helpers that turn numbers and text into what the stage page prints.
 *
 * Nothing here touches the page, so every function can be tested with plain values.
 */

/** Printed where a number is not known: a question that was not asked, or a tick without answers. */
export const DASH = "–";

/** The longest transcript text the director accepts in one message (protocol.MAX_TEXT_CHARS). */
export const MAX_TEXT_CHARS = 4000;

/**
 * A finite number, or null for anything else.
 * Booleans and numeric strings are not numbers here: a wrong type from the wire must not draw a bar.
 */
export function num(value) {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** A whole number of at least zero, or `fallback` for anything else. */
export function count(value, fallback = 0) {
  return Number.isSafeInteger(value) && value >= 0 ? value : fallback;
}

/** A string, or "" for anything else. */
export function str(value) {
  return typeof value === "string" ? value : "";
}

/** `value` held between 0 and 1. Null for anything that is not a number. */
export function clamp01(value) {
  const n = num(value);
  if (n === null) return null;
  return Math.min(1, Math.max(0, n));
}

/**
 * A probability with two decimals, for example "0.93". A dash when it is not known.
 *
 * The number is cut, not rounded: every rule fires "at or above" its threshold, so 0.699 must
 * never be printed as 0.70 next to a 0.7 mark that it did not reach.
 */
export function fmtP(value) {
  const p = clamp01(value);
  if (p === null) return DASH;
  // The director sends four decimals, so the small nudge only repairs binary noise such as 0.29 * 100 = 28.999...
  return (Math.floor(p * 100 + 1e-6) / 100).toFixed(2);
}

/** A probability as a CSS percentage, for the position of a mark or the width of a bar. */
export function pct(value) {
  const p = clamp01(value);
  return p === null ? "0%" : `${(p * 100).toFixed(1)}%`;
}

/**
 * The smallest two-decimal number that is truly above `max`, for the line "+ N more slides under X".
 * Null when `max` is not known. Never more than 1.
 */
export function boundAbove(max) {
  const p = clamp01(max);
  if (p === null) return null;
  return Math.min(1, (Math.floor(p * 100 + 1e-6) + 1) / 100);
}

/** A whole number with thousands separators, for example "251,331". A dash when it is not known. */
export function fmtInt(value) {
  const n = num(value);
  if (n === null) return DASH;
  return Math.round(n).toLocaleString("en-US");
}

/** A latency such as "112 ms". "no answer" when the request failed. */
export function fmtMs(value) {
  const n = num(value);
  if (n === null || n < 0) return "no answer";
  return `${Math.round(n).toLocaleString("en-US")} ms`;
}

/** A cost estimate in US dollars: four decimals under one dollar, because a whole talk costs cents. */
export function fmtCost(value) {
  const n = num(value);
  if (n === null || n < 0) return DASH;
  if (n === 0) return "$0.0000";
  if (n < 0.0001) return "under $0.0001";
  return n < 1 ? `$${n.toFixed(4)}` : `$${n.toFixed(2)}`;
}

/** Whole seconds left, rounded up, so a countdown never shows 0 while time is left. */
export function fmtSeconds(seconds) {
  const n = num(seconds);
  return `${n === null || n <= 0 ? 0 : Math.ceil(n)} s`;
}

/** True when the UTF-16 unit at `index` is the second half of a character outside the basic plane. */
function isLowSurrogate(text, index) {
  const code = text.charCodeAt(index);
  return code >= 0xdc00 && code <= 0xdfff;
}

/** White space of every kind folded to single spaces, and none at the ends. */
export function oneLine(text) {
  return str(text).replace(/\s+/g, " ").trim();
}

/**
 * The last words of `text` that fit in `maxChars`, with a leading ellipsis when something was cut.
 * Cuts at a space where it can, and never through the middle of a character.
 */
export function tail(text, maxChars) {
  const clean = oneLine(text);
  const limit = Math.max(2, Math.floor(maxChars));
  if (clean.length <= limit) return clean;
  let start = clean.length - (limit - 1);
  const space = clean.indexOf(" ", start);
  // Drop the broken first word, unless that would throw away most of what fits (one very long word).
  if (space !== -1 && space - start < limit / 2) start = space + 1;
  if (isLowSurrogate(clean, start)) start += 1;
  return `…${clean.slice(start)}`;
}

/**
 * The end of `text`, at most `maxChars` long, for a transcript message.
 * An interim text holds the whole utterance so far, so when it is too long the newest words are the ones to keep.
 */
export function clipEnd(text, maxChars = MAX_TEXT_CHARS) {
  const value = str(text);
  if (value.length <= maxChars) return value;
  let start = value.length - maxChars;
  if (isLowSurrogate(value, start)) start += 1;
  return value.slice(start);
}

/**
 * `text` in pieces of at most `maxChars`, cut at spaces where possible and never through a character.
 * A typed line longer than the director accepts is sent as several lines, so nothing is lost.
 */
export function splitText(text, maxChars = MAX_TEXT_CHARS) {
  const limit = Math.max(2, Math.floor(maxChars));
  const pieces = [];
  let rest = oneLine(text);
  while (rest.length > limit) {
    let cut = rest.lastIndexOf(" ", limit);
    if (cut <= 0) {
      cut = limit;
      if (isLowSurrogate(rest, cut)) cut -= 1;
    }
    pieces.push(rest.slice(0, cut).trim());
    rest = rest.slice(cut).trim();
  }
  if (rest) pieces.push(rest);
  return pieces.filter((piece) => piece.length > 0);
}

/**
 * A short lower-case name for a slide, made from its id, as the deck's own illustrations print it:
 * "ex-guardrails" becomes "guardrails", "fanout-live" becomes "fanout live".
 */
export function shortName(slideId) {
  const id = str(slideId).trim();
  // The deck names its seven thought examples "ex-...", and drops that prefix wherever it shows them.
  const bare = id.replace(/^ex-(?=.)/, "");
  return bare.replace(/[-_]+/g, " ").trim() || id;
}

/** `shortName` with a capital first letter, for a place where the deck uses a display font. */
export function shortTitle(slideId) {
  const name = shortName(slideId);
  return name ? name[0].toUpperCase() + name.slice(1) : name;
}
