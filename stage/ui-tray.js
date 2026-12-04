/**
 * The tray: up to four small live copies of slides that are ready to be shown.
 *
 * The point for the audience is that the alternatives are rendered before they are needed. Each
 * copy is a clone of the slide's real DOM, scaled down. The clones sit in the document, as children
 * of the interface's host element, because only there does the deck's stylesheet reach them. They
 * are placed into the tray's cells through slots of the shadow root.
 */
import { el } from "./ui-overlay.js";
import { fmtP, fmtSeconds } from "./ui-format.js";
import { COMPOSED, localFrame } from "./ui-model.js";

/** The width of one copy in frame pixels. The height follows from 16 by 9. */
export const MINI_WIDTH = 192;

/** The most entries the tray shows. */
export const MAX_CELLS = 4;

/** What the composed entry tells the presenter to do. */
export const COMPOSED_HINT = "Enter shows it, x or Escape dismisses it";

/**
 * One `<section>` element parsed from `html`, or null when there is none.
 * The markup comes from the director, which builds it from prepared, escaped text. Scripts and
 * inline event handlers are removed all the same: a slide never needs them. An iframe is removed too,
 * unless it shows a page served on this machine (ui-model.js localFrame, the siege page of siege-run);
 * that one keeps only its address, title and class.
 */
export function parseSection(html) {
  if (typeof html !== "string" || !html.trim()) return null;
  const parsed = new DOMParser().parseFromString(html, "text/html");
  const section = parsed.querySelector("section");
  if (!section) return null;
  for (const bad of section.querySelectorAll("script, object, embed, link, style")) bad.remove();
  for (const frame of section.querySelectorAll("iframe")) {
    const src = localFrame(frame.getAttribute("src"));
    if (src === null) {
      frame.remove();
      continue;
    }
    for (const attribute of [...frame.attributes]) {
      if (!["src", "title", "class"].includes(attribute.name.toLowerCase())) frame.removeAttribute(attribute.name);
    }
  }
  for (const node of [section, ...section.querySelectorAll("*")]) {
    for (const attribute of [...node.attributes]) {
      if (attribute.name.toLowerCase().startsWith("on")) node.removeAttribute(attribute.name);
    }
  }
  return document.importNode(section, true);
}

/** A copy of a slide for the tray: no ids (they must stay unique in the page), radio groups of its own, no speaker notes. */
export function miniCopy(section) {
  const copy = section.cloneNode(true);
  copy.classList.remove("jv-on");
  for (const node of [copy, ...copy.querySelectorAll("[id]")]) {
    if (node.id) {
      node.dataset.copyOf = node.id;
      node.removeAttribute("id");
    }
  }
  // A radio button in the copy would share its group with the slide's own and take its checked
  // step away: a click-through slide on screen would open on no step at all.
  for (const input of copy.querySelectorAll("input[name]")) {
    input.dataset.copyOfName = input.name;
    input.name = `jv-mini-${input.name}`;
  }
  for (const label of copy.querySelectorAll("label[for]")) label.removeAttribute("for");
  for (const note of copy.querySelectorAll("aside")) note.remove();
  // A small copy does not load the embedded page a second time: the frame's place stays empty.
  for (const frame of copy.querySelectorAll("iframe")) {
    const place = document.createElement("div");
    place.className = frame.className;
    frame.replaceWith(place);
  }
  copy.setAttribute("aria-hidden", "true");
  return copy;
}

/**
 * Build the tray inside `box` (an element of the shadow root); the copies go into `host`.
 *
 * `actions.goto(slideId)` is called when a copy of a deck slide is clicked and `actions.accept()`
 * when the composed one is clicked. Returns `render(view)` and `renderClock(view)`.
 * `view` is {tray, entries, offer, sectionFor(slideId), offerLeft}.
 */
export function createTray(box, host, actions) {
  const cells = [];
  for (let i = 0; i < MAX_CELLS; i += 1) {
    const cell = el("div", "cell");
    const cap = el("div", "cap");
    const slot = el("span", "slot");
    const score = el("span", "score");
    cap.append(slot, score);
    const mini = el("div", "mini");
    const place = document.createElement("slot");
    place.name = `mini-${i}`;
    const go = el("button", "go");
    go.type = "button";
    mini.append(place, go);
    const side = el("div", "side");
    const headline = el("div", "headline");
    const hint = el("div", "hint", COMPOSED_HINT);
    const left = el("div", "left");
    side.append(headline, hint, left);
    cell.append(cap, mini, side);
    cell.hidden = true;
    go.addEventListener("click", () => {
      // The button must not keep the focus: the next key press belongs to the page, not to it.
      go.blur();
      const id = cell.dataset.slide;
      if (!id) return;
      if (id === COMPOSED) actions.accept?.();
      else actions.goto?.(id);
    });

    const light = document.createElement("div");
    light.className = "jv-mini";
    light.slot = `mini-${i}`;
    light.style.setProperty("--jv-mini", String(MINI_WIDTH / 1920));
    host.append(light);

    box.append(cell);
    cells.push({ cell, slot, score, go, side, headline, left, light, key: "" });
  }

  function renderClock(view) {
    for (const item of cells) {
      if (item.cell.dataset.slide === COMPOSED) item.left.textContent = `${fmtSeconds(view.offerLeft)} left`;
    }
  }

  function render(view) {
    box.hidden = !view.tray;
    const entries = view.tray ? view.entries.slice(0, MAX_CELLS) : [];
    cells.forEach((item, i) => {
      const entry = entries[i];
      if (!entry) {
        item.cell.hidden = true;
        item.cell.dataset.slide = "";
        if (item.key) {
          item.light.replaceChildren();
          item.key = "";
        }
        return;
      }
      const composed = entry.slide === COMPOSED;
      item.cell.hidden = false;
      item.cell.className = `cell ${entry.slot}${composed ? " composed" : ""}`;
      item.cell.dataset.slide = entry.slide;
      item.cell.dataset.slot = entry.slot;
      item.slot.textContent = entry.label;
      item.score.textContent = composed ? "" : fmtP(entry.score);
      item.go.setAttribute("aria-label", composed ? "Show the composed slide" : `Go to the slide ${entry.title || entry.slide}`);
      item.go.title = entry.title || entry.slide;
      item.side.hidden = !(composed && entry.slot === COMPOSED);
      item.headline.textContent = entry.title;

      // Clone only when the slide in this cell changes. A clone per tick would flicker and cost time.
      const html = composed ? (entry.slot === COMPOSED ? view.offer?.html : view.shownHtml) || "" : "";
      const key = composed ? `${COMPOSED}:${entry.slot}:${html.length}:${html}` : entry.slide;
      if (key !== item.key) {
        item.key = key;
        const source = composed ? parseSection(html) : view.sectionFor(entry.slide);
        item.light.replaceChildren();
        if (source) item.light.append(miniCopy(source));
        item.light.dataset.slide = entry.slide;
      }
    });
    renderClock(view);
  }

  return { render, renderClock };
}
