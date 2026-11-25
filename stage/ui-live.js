/**
 * The two live windows on the slides: "answers" on the hook slide and "tick" on the fan-out slide.
 *
 * Each window holds a static illustration in the deck's HTML, with numbers the deck made up. Once
 * the page has the director's hello the illustration never shows again: the content of `.win-body`
 * is replaced by the real numbers of the last tick with answers about the slide on screen, in the
 * same markup and classes the deck uses (see win(), ans() and thumb() in tools/build_slides.py), so
 * it looks like the illustration it replaces. Without such a tick the window says it is waiting.
 * The title chip says "simulated, not jev" whenever the numbers, or the numbers to come, are simulated.
 */
import { fmtP, pct, shortName } from "./ui-format.js";
import { answerRows, justSaidLine, restLine, trayThumbs, verdictLine } from "./ui-model.js";

/** What the window's title chip says while the numbers in it are simulated. They are not Jev's. */
export const SIMULATED_CHIP = "simulated, not jev";

/** The longest label of an answer row. The chip does not wrap, so a longer one would push the window wider. */
const MAX_LABEL = 28;

function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

/** One answer row in the deck's own markup: chip, probability, and a dot on a thin track. */
export function answerRow(row) {
  const ans = node("div", `ans${row.picked ? " picked" : ""}`);
  ans.dataset.slide = row.slide;
  let label = `${row.word}: ${shortName(row.slide)}`;
  if (label.length > MAX_LABEL) label = `${label.slice(0, MAX_LABEL - 1)}…`;
  ans.append(node("span", "chip", label), node("span", "prob", fmtP(row.p)));
  const track = node("div", "track");
  if (row.threshold !== null) {
    const mark = node("span", "mark");
    mark.style.left = pct(row.threshold);
    track.append(mark);
  }
  if (row.p !== null) {
    const dot = node("span", "dot");
    dot.style.left = pct(row.p);
    track.append(dot);
  }
  ans.append(track);
  return ans;
}

/** The content of the "answers" window for one tick, as a list of elements. */
export function answersBody(tick, thresholds, outline) {
  const rows = answerRows(tick, thresholds, outline, tick.next ? 1 : 2);
  return [node("p", "q", justSaidLine(tick, 64)), ...rows.map(answerRow), node("p", "verdict", verdictLine(tick, "show"))];
}

/** The content of the "tick" window for one tick, as a list of elements. */
export function tickBody(tick, thresholds, outline) {
  const rows = answerRows(tick, thresholds, outline, tick.next ? 1 : 2);
  const tray = node("div", "tray");
  for (const item of trayThumbs(tick)) {
    const thumb = node("div", `thumb${item.picked ? " picked" : ""}`);
    thumb.append(node("span", "k", item.kind), node("span", "t", item.title), node("span", "p", item.score));
    tray.append(thumb);
  }
  return [
    node("p", "state", justSaidLine(tick, 80)),
    ...rows.map(answerRow),
    node("p", "q", restLine(tick, rows)),
    tray,
    node("p", "verdict", verdictLine(tick, "swap to")),
  ];
}

/** What a window says while it waits: before any answers, and after the slide changed. */
export const WAITING_TEXT = { first: "waiting for the first answers", slide: "waiting for answers about this slide" };

/** The content of a window that has no answers to show, as a list of elements. */
export function waitingBody(kind, waiting) {
  const words = node("p", kind === "tick" ? "state" : "q", justSaidLine({ just_said: "" }, 80));
  return [words, node("p", "verdict", WAITING_TEXT[waiting] || WAITING_TEXT.first)];
}

/**
 * Return `render({connected, tick, waiting, thresholds, outline, simulated})`, which fills every
 * live window under `roots`.
 *
 * `connected` is false until the director's hello was accepted; until then the windows keep the
 * deck's illustration. `tick` is the last tick with answers about the slide on screen, or null, and
 * `waiting` ("first" or "slide") says which waiting line a window without such a tick shows.
 *
 * The windows are looked up on every call, not once: the tray holds copies of the slides, made at
 * any time, and a copy of a slide with a live window must show the same numbers as the slide.
 * A call that would draw the same thing as the one before changes nothing, so drawing the page
 * often costs nothing here.
 */
export function createLiveWindows(roots) {
  let drawnTick = null;
  let drawnRest = "";
  let version = 0;

  function windows() {
    return roots
      .flatMap((root) => [...root.querySelectorAll("[data-live]")])
      .filter((win) => (win.dataset.live === "answers" || win.dataset.live === "tick") && win.querySelector(".win-body"));
  }

  function render({ connected, tick, waiting, thresholds, outline, simulated }) {
    if (!connected) return;
    const answered = tick && tick.answers !== null && typeof tick.answers === "object" ? tick : null;
    const rest = JSON.stringify([answered ? "" : waiting, Boolean(simulated)]);
    const all = windows();
    if (answered === drawnTick && rest === drawnRest && all.every((win) => win.dataset.liveDrawn === String(version))) return;
    drawnTick = answered;
    drawnRest = rest;
    version += 1;
    for (const win of all) {
      const kind = win.dataset.live;
      let children;
      if (!answered) children = waitingBody(kind, waiting);
      else if (kind === "answers") children = answersBody(answered, thresholds, outline);
      else children = tickBody(answered, thresholds, outline);
      win.querySelector(".win-body").replaceChildren(...children);
      win.dataset.liveDrawn = String(version);
      win.dataset.liveTick = answered ? String(answered.n) : "";
      // The window is titled "jev.answers". With simulated numbers in it that title would be a lie.
      const chip = win.querySelector(".win-bar .chip");
      if (chip) {
        // The deck's own title is kept on the element, so a copy made later still knows it.
        if (win.dataset.liveTitle === undefined) win.dataset.liveTitle = chip.textContent;
        chip.textContent = simulated ? SIMULATED_CHIP : win.dataset.liveTitle;
      }
      win.dataset.liveSource = simulated ? "simulated" : "jev";
    }
  }

  return { render, count: () => windows().length };
}
