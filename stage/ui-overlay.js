/**
 * The page's own interface, built inside a shadow root so the deck's stylesheet cannot reach it:
 * the overlay band with what Jev heard and answered, the badges, the talking points, the typing box,
 * the help card and the one big message for a director this page cannot work with.
 *
 * Everything is drawn from a plain `view` object. Text from the director is always set as text,
 * never as markup.
 */
import { UI_CSS } from "./ui-style.js";
import { fmtCost, fmtInt, fmtMs, fmtP, fmtSeconds, num, pct, shortName, str, tail } from "./ui-format.js";
import { answerRows, decisionParts, pointGroups } from "./ui-model.js";

/** The badge that must stay on screen whenever simulated numbers are visible. */
export const SIMULATED_TEXT = "Simulated answers, not Jev";

/** The badge shown while the director cannot be reached. */
export const OFFLINE_TEXT = "Director offline";

/** What the manual badge says. It is short on purpose, so the row of badges never has to cut it. */
export const MANUAL_TEXT = "Manual mode: use the arrow keys";

/** What stands in the place of the decision while the director is away. */
export const OFFLINE_REASON = "No answers arrive while the director is offline. The slide keys still work.";

/** What stands in the place of the decision while the last tick is about another slide than the one on screen. */
export const STALE_REASON = "Waiting for answers about this slide.";

/** The keys, as the help card lists them. */
export const HELP_KEYS = [
  ["→ or PageDown", "Next slide"],
  ["← or PageUp", "Previous slide"],
  ["Home / End", "First slide / last slide"],
  ["Space", "Pause or resume the director"],
  ["q", "Q&A mode on or off"],
  ["o", "Show or hide the overlay"],
  ["t", "Show or hide the tray"],
  ["Enter or c", "Show the composed slide that is waiting"],
  ["Escape", "Close a box, or dismiss the composed slide"],
  ["x", "Dismiss the composed slide that is waiting"],
  ["m", "Microphone on or off"],
  ["/", "Type a line instead of saying it"],
  ["f", "Full screen on or off. Holding Escape also leaves it"],
  ["a", "Open the audience window (slides only) for the second screen"],
  ["e", "Edit & review: comment on this slide, in this version"],
  ["?", "Show or hide this card"],
];

/**
 * What the help card says under the keys. In full screen Chrome keeps Escape for itself unless it
 * lets the page lock that key (stage.js, lockEscape), and only a secure page such as one on
 * localhost may ask.
 */
export const HELP_NOTE =
  "In full screen a short Escape reaches this page only where the browser allows it, as Chrome does on localhost. " +
  "Elsewhere Escape leaves full screen, and x still dismisses the composed slide.";

/** The padding of the band at the top on each side, and the least distance between the badges and the totals, in pixels. */
const TOP_PADDING = 20;
const TOTALS_GAP = 20;

/**
 * The session totals in three forms, the longest first: everything, then without the word
 * "session" and the tokens, then the cost alone. When the row of badges is long, a shorter one is shown.
 */
export function totalsLines(sum) {
  const totals = sum !== null && typeof sum === "object" ? sum : {};
  const failed = num(totals.failed) ? ` (${fmtInt(totals.failed)} failed)` : "";
  const ticks = `${fmtInt(totals.ticks)} ${num(totals.ticks) === 1 ? "tick" : "ticks"}${failed}`;
  const money = fmtCost(totals.cost_usd);
  // "under $0.0001" is an estimate in itself, and "about under" would be one word too many.
  const cost = money.startsWith("under") ? money : `about ${money}`;
  return [`session: ${ticks} · ${fmtInt(totals.input_tokens)} tokens · ${cost}`, `${ticks} · ${cost}`, cost];
}

/** A new element with a class and, when given, text. */
export function el(tag, className = "", text = null) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== null) node.textContent = text;
  return node;
}

/** What the microphone badge says for one adapter state. Returns {text, cls, button}. */
export function micBadge(mic) {
  const state = str(mic?.state) || "idle";
  const detail = str(mic?.detail);
  const engine = str(mic?.engine);
  if (state === "unavailable") return { text: "speech-to-text not available", cls: "error", button: "" };
  // While an engine restarts by itself its detail says why ("No microphone was found ..."), and that matters.
  if (state === "starting") return { text: detail || "Microphone is starting", cls: detail ? "warn" : "", button: "" };
  if (state === "listening") return { text: engine ? `Listening (${engine})` : "Listening", cls: "listening", button: "" };
  if (state === "error") return { text: detail ? `Microphone error: ${detail}` : "Microphone error", cls: "error", button: "Start listening" };
  if (state === "stopped" && detail) return { text: "Microphone stopped", cls: "error", button: "Start listening" };
  return { text: "Microphone off", cls: "", button: "Start listening" };
}

/**
 * The plain message for a microphone that is not listening although the presenter wanted it to,
 * or null when there is nothing to say. Returns {title, text}. It is shown in full at the bottom of
 * the screen, where a badge would have to cut it short.
 */
export function micNotice(mic) {
  const state = str(mic?.state);
  const detail = str(mic?.detail);
  const keys = "The slide keys still work.";
  if (state === "unavailable") {
    return {
      title: "Speech-to-text is not available.",
      text: `${detail ? `${detail} ` : ""}Type a line with / instead, or press m to try again. ${keys}`,
    };
  }
  if (state === "error") {
    return {
      title: "The microphone is not listening.",
      text: `${detail || "It could not be started."} Press m to try again. ${keys}`,
    };
  }
  if (state === "stopped" && detail) return { title: "The microphone is not listening.", text: `${detail} ${keys}` };
  return null;
}

/**
 * Build the interface inside `host` and return it.
 *
 * `actions.listen()` is called by the "Start listening" button. The keys of the typing box are
 * handled by stage.js, which reads the box through `input`.
 * The result has `root` (the shadow root), `trayBox` (where ui-tray.js draws), `input` (the typing
 * box), `render(view)`, `renderClock(view)` (only the parts that count down) and `layout()` (call it
 * after the tray was drawn: it hides the bottom band when nothing is in it).
 */
export function createInterface(host, actions) {
  const root = host.attachShadow({ mode: "open" });
  const sheet = new CSSStyleSheet();
  sheet.replaceSync(UI_CSS);
  root.adoptedStyleSheets = [sheet];

  const top = el("div", "top");
  const totals = el("div", "totals");
  const heard = el("div", "heard");
  const heardWords = el("div", "words");
  heard.append(el("div", "k", "Heard"), heardWords);
  const bars = el("div", "bars");
  const decision = el("div", "decision");
  const decisionText = el("div", "text");
  const cost = el("div", "cost");
  // The label and the cost of the tick share one line, so the reason below keeps two full lines.
  const decisionHead = el("div", "head");
  decisionHead.append(el("div", "k", "Decision"), cost);
  decision.append(decisionHead, decisionText);
  top.append(totals, heard, bars, decision);

  const pills = el("div", "pills");
  const sim = el("div", "pill sim", SIMULATED_TEXT);
  const offline = el("div", "pill offline", OFFLINE_TEXT);
  const mode = el("div", "pill mode");
  const paused = el("div", "pill paused", "Paused");
  const manual = el("div", "pill manual");
  const hold = el("div", "pill hold");
  const mic = el("div", "pill mic");
  const listen = el("button", "listen", "Start listening");
  listen.type = "button";
  listen.addEventListener("click", () => {
    // The button must not keep the keyboard: the next key press belongs to the page.
    listen.blur();
    actions.listen?.();
  });
  pills.append(sim, offline, mode, paused, manual, hold, mic, listen);

  const bottom = el("div", "bottom");
  const notice = el("div", "notice");
  notice.setAttribute("role", "status");
  const points = el("div", "points");
  const trayBox = el("div", "tray");
  bottom.append(notice, points, trayBox);

  const typebox = el("div", "typebox");
  const label = el("label", "", "Type what would be said. Enter sends the line, Escape closes this box.");
  const input = el("input");
  input.type = "text";
  input.autocomplete = "off";
  input.spellcheck = false;
  input.setAttribute("aria-label", "Typed line");
  const typeNote = el("div", "note");
  typebox.append(label, input, typeNote);

  const help = el("div", "help");
  help.append(el("h3", "", "Keys"));
  const keys = el("dl");
  for (const [key, what] of HELP_KEYS) keys.append(el("dt", "", key), el("dd", "", what));
  help.append(keys, el("p", "note", HELP_NOTE));

  const fatal = el("div", "fatal");
  fatal.setAttribute("role", "alert");

  root.append(top, pills, bottom, typebox, help, fatal);

  function renderBars(view) {
    bars.replaceChildren();
    if (!view.tick) {
      bars.append(el("div", "bar", "Waiting for the first answers."));
      return;
    }
    const rows = answerRows(view.tick, view.thresholds, view.outline, view.tick.next ? 2 : 3);
    for (const row of rows) {
      const bar = el("div", `bar ${row.role}${row.picked ? " picked" : ""}`);
      bar.dataset.slide = row.slide;
      bar.dataset.role = row.role;
      const who = el("div", "who");
      who.append(el("b", "", `${row.word}: `), document.createTextNode(row.title || shortName(row.slide)));
      const dots = el("div", "dots");
      for (let i = 0; i < row.needed; i += 1) dots.append(el("i", i < row.ticks ? "on" : ""));
      dots.dataset.ticks = String(row.ticks);
      const number = el("div", "num", fmtP(row.p));
      const track = el("div", "track");
      const fill = el("i", "fill");
      fill.style.width = pct(row.p);
      track.append(fill);
      if (row.threshold !== null) {
        const mark = el("i", "mark");
        mark.style.left = pct(row.threshold);
        mark.dataset.at = String(row.threshold);
        track.append(mark);
      }
      bar.append(who, dots, number, track);
      bars.append(bar);
    }
  }

  function renderPoints(view) {
    const groups = pointGroups({ tick: view.tick, slide: view.slide, outline: view.outline, done: view.done });
    points.replaceChildren();
    for (const [name, title, rows] of [["must", "Must say", groups.must], ["nice", "Nice to have", groups.nice]]) {
      if (rows.length === 0) continue;
      const group = el("div", `group ${name}`);
      group.append(el("h4", "", title));
      const ul = el("ul");
      for (const row of rows) {
        const li = el("li", row.done ? "done" : "");
        li.dataset.point = row.id;
        li.append(el("span", "box", row.done ? "✓" : "○"), document.createTextNode(row.text));
        li.title = row.text;
        ul.append(li);
      }
      group.append(ul);
      points.append(group);
    }
    // A microphone that stopped listening is more urgent than the talking points, and takes their place.
    points.hidden = !view.overlay || points.childElementCount === 0 || !notice.hidden;
  }

  function renderNotice(view) {
    const note = micNotice(view.mic);
    notice.hidden = !note || !(view.overlay || view.tray);
    notice.replaceChildren();
    if (note) notice.append(el("b", "", note.title), el("p", "", note.text));
  }

  /** The forms of the session totals, the longest first (totalsLines). The longest that fits is shown. */
  let totalsForms = [""];

  /**
   * Show the longest form of the session totals that fits to the right of the badges.
   * The badges come first: they say what the presenter has to do, and the totals only count.
   */
  function fitTotals() {
    if (top.hidden) return;
    const row = pills.offsetWidth > 0 ? pills.offsetLeft + pills.offsetWidth + TOTALS_GAP : 0;
    const room = top.clientWidth - TOP_PADDING - Math.max(row, TOP_PADDING);
    for (const form of totalsForms) {
      if (totals.textContent !== form) totals.textContent = form;
      if (form === "" || totals.scrollWidth <= room) return;
    }
    totals.textContent = "";
  }

  /** Hide the band at the bottom when nothing is in it, so it never covers the slide for nothing. */
  function layout() {
    bottom.hidden = notice.hidden && points.hidden && trayBox.hidden;
    fitTotals();
  }

  function renderClock(view) {
    const left = num(view.holdLeft) ?? 0;
    const hidden = !view.overlay || left <= 0;
    const changed = hold.hidden !== hidden;
    hold.hidden = hidden;
    hold.textContent = `Keys hold changes: ${fmtSeconds(left)}`;
    // The countdown badge comes and goes between two messages from the director.
    if (changed) fitTotals();
  }

  function render(view) {
    top.hidden = !view.overlay;
    const tick = view.tick;

    // Badges. With the overlay off, the simulated and offline badges stay while the tray is on.
    // With both off nothing covers the slide: from the director's hello on, the live windows on the
    // slides say "simulated" themselves (ui-live.js), whether they show numbers or wait for them.
    sim.hidden = !(view.simulated && (view.overlay || view.tray));
    offline.hidden = !view.offline || !(view.overlay || view.tray);
    mode.hidden = !view.overlay;
    mode.textContent = view.mode === "qa" ? "Q&A" : "Talk";
    mode.className = `pill mode ${view.mode === "qa" ? "qa" : "talk"}`;
    paused.hidden = !view.overlay || !view.paused;
    manual.hidden = !view.overlay || !view.manual;
    manual.textContent = MANUAL_TEXT;
    // The director's own sentence, with the number of failures, for whoever points at the badge.
    manual.title = view.detail ? `Manual mode: ${view.detail}` : MANUAL_TEXT;
    const badge = micBadge(view.mic);
    mic.hidden = !view.overlay;
    mic.textContent = badge.text;
    mic.title = badge.text;
    mic.className = `pill mic ${badge.cls}`;
    listen.hidden = !view.overlay || !badge.button;
    pills.classList.toggle("bare", !view.overlay);
    renderClock(view);

    if (view.overlay) {
      // While the director is away, the last answers are about a moment that has passed and may be
      // about another slide than the one the keys have put on screen. They stay, dimmed, and the
      // place of the decision says why nothing new arrives. The same holds, until the next tick,
      // after the slide changed: the last answers are about the slide that left.
      const stale = Boolean(view.offline) || Boolean(tick && !view.tickCurrent);
      top.classList.toggle("stale", stale);
      heardWords.textContent = tick && str(tick.just_said).trim() ? tail(tick.just_said, 88) : "Nothing heard yet.";
      renderBars(view);
      decisionText.replaceChildren();
      totalsForms = tick ? totalsLines(tick.totals) : [""];
      if (view.offline) {
        decisionText.append(el("b", "", "offline"), document.createTextNode(`: ${OFFLINE_REASON}`));
        cost.textContent = "";
      } else if (stale) {
        decisionText.textContent = STALE_REASON;
        cost.textContent = "";
      } else if (tick) {
        const { rule, reason } = decisionParts(tick);
        decisionText.append(el("b", "", rule || "no rule"), document.createTextNode(`: ${reason || "no reason given"}`));
        cost.textContent = `${fmtMs(tick.latency_ms)} · ${fmtInt(tick.questions)} questions · ${fmtInt(tick.input_tokens)} tokens`;
      } else {
        decisionText.textContent = "No decision yet.";
        cost.textContent = "";
      }
    }
    renderNotice(view);
    renderPoints(view);
    layout();

    typebox.hidden = !view.typing;
    typeNote.textContent = view.typeNote || "";
    help.hidden = !view.help;
    fatal.hidden = !view.fatal;
    fatal.replaceChildren();
    if (view.fatal) {
      fatal.append(document.createTextNode(view.fatal.title), el("small", "", view.fatal.detail));
    }
  }

  return { root, trayBox, input, render, renderClock, layout };
}
