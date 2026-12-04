/**
 * Pure functions that turn the director's messages into what the overlay, the tray and the live
 * windows print. Nothing here touches the page and nothing here decides anything: the numbers, the
 * rule and the reason all come from the director.
 */
import { count, num, str, boundAbove, fmtP, shortName, shortTitle, tail } from "./ui-format.js";

/** The id the director uses for a composed slide (director.rules.COMPOSED). */
export const COMPOSED = "composed";

/** The words printed for each tray slot. */
export const SLOT_LABELS = { current: "on screen now", next: "next in script", other: "ready", composed: "composed" };

/** A plain object, or an empty one for anything else, so a wrong value from the wire never throws. */
function obj(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value : {};
}

/** An array, or an empty one for anything else. */
function list(value) {
  return Array.isArray(value) ? value : [];
}

/** True when the tick's slide has at least one must-say point and all of them are done (rules.finished). */
export function finished(tick) {
  const must = list(obj(tick).points).filter((point) => obj(point).must === true);
  return must.length > 0 && must.every((point) => point.done === true);
}

/**
 * The answer rows of one tick: the slide on screen, the next slide in the script, and the leading
 * other slides (at most `others`).
 *
 * Each row is {role, slide, title, p, ticks, needed, threshold, picked, word}. `threshold` is the
 * bar the row's rule uses, from the director's settings, or null when the settings are not known.
 * `needed` is how many ticks in a row that rule wants (0 for the slide on screen). `picked` marks
 * the slide that is on screen after this tick. `word` is "stay", "next", "skip", "back" or "jump".
 */
export function answerRows(tick, thresholds, outline, others = 2) {
  const t = obj(tick);
  const th = obj(thresholds);
  const answers = t.answers === null || t.answers === undefined ? null : obj(t.answers);
  const decision = obj(t.decision);
  const onScreen = str(t.on_screen);
  const nextId = str(t.next);
  const started = answers ? list(answers.started).map(obj) : [];
  const tray = list(t.tray).map(obj);
  const index = new Map(list(outline).map((slide, i) => [str(obj(slide).id), i]));
  const titleOf = (id) => {
    const slide = list(outline).find((s) => obj(s).id === id);
    return slide ? str(slide.title) : "";
  };
  const changes = decision.action === "advance" || decision.action === "jump";
  const target = changes ? str(decision.target) : onScreen;

  const rows = [];
  rows.push({
    role: "current",
    word: "stay",
    slide: onScreen,
    title: titleOf(onScreen) || str(tray.find((item) => item.slot === "current")?.title),
    p: answers ? num(answers.still_on_topic) : null,
    ticks: 0,
    needed: 0,
    threshold: num(th.still_on_topic),
  });
  if (nextId) {
    const item = started.find((entry) => entry.slide === nextId);
    const inTray = tray.find((entry) => entry.slot === "next" && entry.slide === nextId);
    rows.push({
      role: "next",
      word: "next",
      slide: nextId,
      title: str(item?.title) || titleOf(nextId),
      // The next slide is not always among the leaders the director lists by name. The tray carries its score too.
      p: item ? num(item.p) : answers && inTray ? num(inTray.score) : null,
      ticks: item ? count(item.ticks) : 0,
      needed: count(th.next_ticks),
      threshold: finished(t) ? num(th.finished_next_started) : num(th.next_started),
    });
  }
  const here = index.get(onScreen);
  for (const entry of started) {
    if (rows.length >= (nextId ? 2 : 1) + others) break;
    const id = str(entry.slide);
    if (!id || id === nextId || id === onScreen) continue;
    const there = index.get(id);
    rows.push({
      role: "other",
      word: here === undefined || there === undefined ? "jump" : there < here ? "back" : "skip",
      slide: id,
      title: str(entry.title) || titleOf(id),
      p: num(entry.p),
      ticks: count(entry.ticks),
      needed: count(th.other_ticks),
      threshold: num(th.other_started),
    });
  }
  for (const row of rows) row.picked = row.slide === target;
  return rows;
}

/** The decision of a tick as "rule: reason", the way the overlay prints it. */
export function decisionParts(tick) {
  const decision = obj(obj(tick).decision);
  return { rule: str(decision.rule), reason: str(decision.reason), action: str(decision.action), target: str(decision.target) };
}

/**
 * One line that names the rule that fired and what it did, for the live windows on the slides.
 * `changed` and `stayed` are the words for the two outcomes, so each window keeps its own wording.
 */
export function verdictLine(tick, changed = "show") {
  const { rule, action, target } = decisionParts(tick);
  const name = rule || "no rule";
  if ((action === "advance" || action === "jump") && target) return `rule fired: ${name} → ${changed} "${shortName(target)}"`;
  if (action === "offer_composed") return `rule fired: ${name} → composed slide ready`;
  return `rule: ${name} → stay`;
}

/**
 * The line "+ N more slides under X. Ready to show:" for a window that lists `rows`.
 *
 * The director names its leading slides in answers.started and sums up all the others in
 * answers.started_rest. A window shows fewer rows than the director names. So the named slides
 * that the window leaves out are counted here as well, and X is above the highest probability of
 * every slide that is not shown. A row whose slide the director did not name (the next slide can
 * rank below the leaders) is one of the summed-up slides, and it is taken out of their number.
 * Without `rows`, every named slide counts as shown.
 */
export function restLine(tick, rows) {
  const answers = obj(obj(tick).answers);
  const rest = obj(answers.started_rest);
  const named = list(answers.started).map(obj);
  const shown = rows === undefined ? null : new Set(list(rows).map((row) => str(obj(row).slide)));
  const hidden = shown ? named.filter((entry) => !shown.has(str(entry.slide))) : [];
  const names = new Set(named.map((entry) => str(entry.slide)));
  const asked = shown ? list(rows).map(obj).filter((row) => row.role !== "current" && !names.has(str(row.slide))) : [];
  const n = Math.max(0, count(rest.count) - asked.length) + hidden.length;
  const highest = [rest.max, ...hidden.map((entry) => entry.p)].map(num).filter((p) => p !== null);
  const bound = boundAbove(highest.length ? Math.max(...highest) : null);
  if (n === 0) return "Every slide asked about is listed. Ready to show:";
  const slides = n === 1 ? "slide" : "slides";
  if (bound === null) return `+ ${n} more ${slides}. Ready to show:`;
  return `+ ${n} more ${slides} under ${bound.toFixed(2)}. Ready to show:`;
}

/** just_said as the slides print it: a name, and the last words in quotes. */
export function justSaidLine(tick, maxChars) {
  const words = tail(str(obj(tick).just_said), maxChars);
  return `just_said: "${words}"`;
}

/**
 * What the tray shows: at most four entries {slot, slide, title, score, label}.
 *
 * While the last tick is about the slide on screen, its tray is used as it is. After a slide change
 * and before the next tick the tray is rebuilt from what the page knows (the slide on screen and the
 * next one in the script, without scores), so it never shows options for a slide that is gone.
 * The composed entry comes from the composed message, which is the truth about the offer.
 */
export function trayEntries({ tick, slide, outline, mode, offer }) {
  const slides = list(outline).map(obj);
  const t = obj(tick);
  const entries = [];
  const fresh = tick && str(t.on_screen) === slide && str(t.mode || mode) === mode;
  if (fresh) {
    for (const item of list(t.tray).map(obj)) {
      if (item.slot === COMPOSED || item.slide === COMPOSED && item.slot !== "current") continue;
      if (!SLOT_LABELS[item.slot]) continue;
      entries.push({ slot: item.slot, slide: str(item.slide), title: str(item.title), score: num(item.score) });
    }
  } else if (slide) {
    const at = slides.findIndex((s) => s.id === slide);
    entries.push({ slot: "current", slide, title: at >= 0 ? str(slides[at].title) : "", score: null });
    if (mode === "talk" && at >= 0 && at + 1 < slides.length) {
      entries.push({ slot: "next", slide: str(slides[at + 1].id), title: str(slides[at + 1].title), score: null });
    }
  }
  const shown = entries.slice(0, 3);
  if (offer) shown.push({ slot: COMPOSED, slide: COMPOSED, title: str(offer.title), score: null });
  for (const entry of shown) entry.label = SLOT_LABELS[entry.slot];
  return shown;
}

/** The three small boxes of the "tick" window: {kind, title, score, picked} from the tick's tray. */
export function trayThumbs(tick) {
  const t = obj(tick);
  const decision = obj(t.decision);
  const changes = decision.action === "advance" || decision.action === "jump";
  const target = changes ? str(decision.target) : str(t.on_screen);
  const kinds = { current: "on screen now", next: "next in script", other: "skip ahead", composed: "composed" };
  return list(t.tray)
    .map(obj)
    .filter((item) => kinds[item.slot])
    .slice(0, 3)
    .map((item) => ({
      kind: kinds[item.slot],
      title: item.slide === COMPOSED ? "Composed" : shortTitle(str(item.slide)),
      score: fmtP(item.score),
      picked: item.slide === target,
    }));
}

/**
 * The talking points of the slide on screen, split into must-say and nice-to-have.
 *
 * `tick` is used when it is about this slide. Otherwise the points come from the outline in hello.
 * `done` is the set of point ids the director has reported as done so far: a point that was covered
 * stays covered for the rest of the session.
 */
export function pointGroups({ tick, slide, outline, done }) {
  const t = obj(tick);
  let points = [];
  if (tick && str(t.on_screen) === slide) points = list(t.points).map(obj);
  else points = list(obj(list(outline).find((s) => obj(s).id === slide)).points).map(obj);
  const rows = points
    .filter((point) => str(point.id) && str(point.text))
    .map((point) => ({ id: point.id, text: point.text, must: point.must !== false, done: point.done === true || done.has(point.id) }));
  return { must: rows.filter((row) => row.must), nice: rows.filter((row) => !row.must) };
}

/** The hosts whose pages a slide may embed: this machine only. */
const LOCAL_HOSTS = new Set(["127.0.0.1", "localhost"]);

/**
 * The address a slide's iframe may load, or null. Only a page served over plain http on this machine is
 * kept (the siege page of the siege-run slide, http://127.0.0.1:8771/siege/...); every other iframe is
 * removed from the slide, as before.
 */
export function localFrame(src) {
  if (typeof src !== "string" || !/^http:\/\//i.test(src)) return null;
  let url;
  try {
    url = new URL(src);
  } catch {
    return null;
  }
  if (url.protocol !== "http:" || url.username || url.password || !LOCAL_HOSTS.has(url.hostname)) return null;
  return src;
}
