/**
 * The two live windows on the slides: "answers" on the hook slide and "tick" on the fan-out slide.
 *
 * Each window holds a static illustration in the deck's HTML. While ticks with answers arrive, the
 * content of its `.win-body` is replaced by the real numbers of the last tick, in the same markup
 * and classes the deck uses (see win(), ans() and thumb() in tools/build_slides.py), so it looks
 * like the illustration it replaces. Before the first tick, and on a tick without answers, nothing
 * is touched.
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
    node("p", "q", restLine(tick)),
    tray,
    node("p", "verdict", verdictLine(tick, "swap to")),
  ];
}

/**
 * Return `render({tick, thresholds, outline, simulated})`, which fills every live window under
 * `roots` from a tick that has answers and leaves them alone otherwise.
 *
 * The windows are looked up on every call, not once: the tray holds copies of the slides, made at
 * any time, and a copy of a slide with a live window must show the same numbers as the slide.
 */
export function createLiveWindows(roots) {
  function windows() {
    return roots.flatMap((root) => [...root.querySelectorAll("[data-live]")]);
  }

  function render({ tick, thresholds, outline, simulated }) {
    if (!tick || tick.answers === null || typeof tick.answers !== "object") return;
    for (const win of windows()) {
      const body = win.querySelector(".win-body");
      if (!body) continue;
      let children = null;
      if (win.dataset.live === "answers") children = answersBody(tick, thresholds, outline);
      else if (win.dataset.live === "tick") children = tickBody(tick, thresholds, outline);
      if (children === null) continue;
      body.replaceChildren(...children);
      win.dataset.liveTick = String(tick.n);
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
