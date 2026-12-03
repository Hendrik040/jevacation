/**
 * The review page's logic that needs no browser: strokes, boxes, coordinates, element paths and
 * note counts. Everything is in the 1920 by 1080 slide frame. Tested with node (tests/js).
 */

/** The size every slide is designed at. */
export const FRAME = { w: 1920, h: 1080 };

/** The longest text kept for an element under a note (the server allows 500). */
export const MAX_UNDER_TEXT = 500;

function clampTo(value, max) {
  return Math.min(max, Math.max(0, Math.round(value)));
}

/**
 * The points of a stroke worth keeping: rounded to whole numbers, clamped into the frame, without
 * points closer than `minGap` to the last one kept. The first and the last point always stay, and a
 * single point becomes a stroke of two equal points.
 */
export function thin(points, minGap = 4) {
  const clean = points.map(([x, y]) => [clampTo(x, FRAME.w), clampTo(y, FRAME.h)]);
  if (clean.length === 0) return [];
  if (clean.length === 1) return [clean[0], [...clean[0]]];
  const kept = [clean[0]];
  for (let i = 1; i < clean.length - 1; i += 1) {
    const [lx, ly] = kept[kept.length - 1];
    if (Math.hypot(clean[i][0] - lx, clean[i][1] - ly) >= minGap) kept.push(clean[i]);
  }
  kept.push(clean[clean.length - 1]);
  return kept;
}

/** The smallest box {x, y, w, h} around the points. */
export function boxOf(points) {
  const xs = points.map((p) => p[0]);
  const ys = points.map((p) => p[1]);
  const x = Math.min(...xs);
  const y = Math.min(...ys);
  return { x, y, w: Math.max(...xs) - x, h: Math.max(...ys) - y };
}

/** True when two boxes overlap or touch. */
export function overlaps(a, b) {
  return a.x <= b.x + b.w && b.x <= a.x + a.w && a.y <= b.y + b.h && b.y <= a.y + a.h;
}

/** A point of the page (clientX, clientY) in frame coordinates, given the frame's rect on the page. */
export function toFrame(clientX, clientY, rect) {
  return {
    x: clampTo(((clientX - rect.left) / rect.width) * FRAME.w, FRAME.w),
    y: clampTo(((clientY - rect.top) / rect.height) * FRAME.h, FRAME.h),
  };
}

/**
 * A CSS path from the slide's section down to an element: "section > div:nth-of-type(2) > h1".
 * `steps` are {tag, index}, index being the 1-based place among siblings with the same tag.
 */
export function cssPath(steps) {
  return steps.map(({ tag, index }) => (index > 1 ? `${tag}:nth-of-type(${index})` : tag)).join(" > ");
}

/** Text on one line, trimmed, cut to `max` characters with an ellipsis. */
export function clip(text, max = MAX_UNDER_TEXT) {
  const line = String(text ?? "").replace(/\s+/g, " ").trim();
  return line.length > max ? `${line.slice(0, max - 1)}…` : line;
}

/**
 * Open notes per slide, and the slides that notes point at but the deck no longer has, each once,
 * in the order they first appear.
 */
export function slideCounts(notes, slideIds) {
  const known = new Set(slideIds);
  const open = {};
  const removed = [];
  for (const note of notes) {
    if (note.status === "open") open[note.slide] = (open[note.slide] || 0) + 1;
    if (!known.has(note.slide) && !removed.includes(note.slide)) removed.push(note.slide);
  }
  return { open, removed };
}

/** The note the page sends to the server in an add operation. Fields that are undefined are left out. */
export function newNote(kind, slide, fields) {
  const note = { slide, kind };
  for (const [key, value] of Object.entries(fields)) {
    if (value !== undefined) note[key] = value;
  }
  return note;
}

/** The most points the server keeps for one stroke (director/review.py MAX_POINTS). */
export const MAX_STROKE_POINTS = 5000;

/** `thin` with a gap that doubles until the stroke fits the server's limit. Both ends always stay. */
export function capStroke(points, max = MAX_STROKE_POINTS) {
  let gap = 4;
  let kept = thin(points, gap);
  while (kept.length > max) {
    gap *= 2;
    kept = thin(points, gap);
  }
  return kept;
}

/**
 * Whether a note being typed is saved, rather than dropped, when the presenter clicks elsewhere,
 * changes the slide or picks another tool. A drawing is the note itself, so it is always kept;
 * a pin or a text change only when something was typed. Escape and Cancel still drop it.
 */
export function keepOnLeave(pending, text) {
  if (!pending) return false;
  const typed = String(text ?? "").trim();
  if (pending.kind === "stroke") return true;
  if (pending.kind === "text") return Boolean(typed) && typed !== pending.target?.text_now;
  return Boolean(typed);
}

/** True while a note is not on disk yet, or is being typed: closing the page would lose it. */
export function unsavedWork(unsaved, pending, text) {
  return unsaved.length > 0 || (pending ? pending.kind === "stroke" || Boolean(String(text ?? "").trim()) : false);
}

/** The version numbers there are: 1, the whole deck, and then those in the versions file, in order. */
export function versionNumbers(doc) {
  return [1, ...(doc?.versions ?? []).map((version) => version.number).sort((a, b) => a - b)];
}

/** The slide ids cut from a version, as a Set. Version 1 and an unknown version cut nothing. */
export function cutsOf(doc, number) {
  const version = (doc?.versions ?? []).find((entry) => entry.number === number);
  return new Set(version ? version.cut : []);
}

/** How a version is named in the version list: its number and how many of the deck's slides it keeps. */
export function versionLabel(doc, number, slideIds) {
  if (number === 1) return `Version 1 · all ${slideIds.length} slides`;
  const cut = cutsOf(doc, number);
  const keeps = slideIds.filter((id) => !cut.has(id)).length;
  return `Version ${number} · ${keeps} of ${slideIds.length} slides`;
}
