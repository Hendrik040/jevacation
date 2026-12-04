/**
 * The review page: the real slides, one at a time, with four tools to leave notes on them.
 *
 *   Pin         click a spot, type a comment
 *   Pen         draw by hand; a comment is optional
 *   Text        click a piece of text, type what it should say
 *   Slide note  a comment on the slide as a whole
 *   Edit        click a piece of text on the slide and type: the text itself changes, at once
 *
 * An edit is not a note for someone else to act on. It is kept in deck/edits.json through
 * /api/review/edits (director/edits.py, stage/edits.js) and put onto the slide every time the
 * slide is drawn, here and on the stage, so it survives a rebuild of the deck and needs no model.
 *
 * Versions: the list at the far left picks the version of the deck. Version 1 is the whole deck.
 * A later version is the whole deck minus the slides cut from it with the Cut button (X), and is
 * kept in deck/versions.json through /api/review/versions (director/versions.py). A later version
 * shows only the slides it keeps: a cut slide is gone from its list, its arrows and its count, and
 * the page moves on to the closest slide that is kept. Version 1 still has every slide, so a slide
 * comes back by making a new version from version 1. `serve --version N` talks on version N.
 *
 * Every note is sent to /api/review/notes as one operation the moment it is made, and the server
 * keeps them in review/notes.json (director/review.py). A note that could not be saved stays on
 * the page, marked, with a retry. The notes are read again whenever the page gets the focus and on
 * every slide change, so what Claude writes into the file (a note marked done, a reply) shows up.
 *
 * The slide is drawn in an iframe of this origin with the deck's own stylesheet, so this page's
 * styles and the deck's never meet. Every coordinate is in the 1920 by 1080 slide frame.
 */
import { FRAME, boxOf, capStroke, clip, cssPath, cutsOf, keepOnLeave, newNote, overlaps, slideCounts, toFrame, unsavedWork, versionLabel, versionNumbers } from "./review-core.js";
import { applyEdits, cleanHtml, editsOf, findByPath } from "./edits.js";
import { parseSection } from "./ui-tray.js";

const SVG = "http://www.w3.org/2000/svg";
const KIND_LABEL = { pin: "pin", stroke: "drawing", text: "text change", slide: "slide note" };
const TOOLS = ["pin", "pen", "text", "slide", "play", "edit"];
/** What typing never reaches into: controls, pictures, and anything a click-through is wired to. */
const NO_EDIT = "input, svg, iframe, img, label, button, select, textarea, video, canvas, [id]";
const MAX_UNDER = 5;

const $ = (id) => document.getElementById(id);
const ui = {
  stage: $("stage"),
  frame: $("frame"),
  iframe: $("slide"),
  ink: $("ink"),
  gone: $("gone"),
  list: $("slide-list"),
  count: $("slide-count"),
  prev: $("prev"),
  next: $("next"),
  showDone: $("show-done"),
  banner: $("banner"),
  notesTitle: $("notes-title"),
  notes: $("notes-list"),
  slideNote: $("slide-note"),
  slideNoteText: $("slide-note-text"),
  editor: $("editor"),
  editorLabel: $("editor-label"),
  editorText: $("editor-text"),
  editorWhy: $("editor-why"),
  editorSave: $("editor-save"),
  editorCancel: $("editor-cancel"),
  version: $("version"),
  cut: $("cut"),
  cutMark: $("cut-mark"),
  editsTitle: $("edits-title"),
  edits: $("edits-list"),
};

/** The tool that was in use the last time, so a reload in the middle of editing goes on editing. */
function rememberedTool() {
  try {
    const tool = localStorage.getItem("review-tool");
    return tool === "edit" || tool === "pin" ? tool : "pin";
  } catch {
    return "pin";
  }
}

const state = {
  ids: [],
  titles: {},
  slide: "",
  notes: [],
  unsaved: [],
  tool: rememberedTool(),
  showDone: false,
  loadError: "",
  notesError: "",
  pending: null, // the note being typed in the editor box
  drawing: null, // the points of the stroke being drawn
  hover: null, // the element the text tool points at
  hot: "",
  temp: 0,
  versions: { versions: [] },
  version: Number(new URLSearchParams(location.search).get("v")) || 1,
  versionsError: "",
  click: 0, // how many of the slide's own clicks (steps, nodes, views, reveals) are taken
  edits: [], // every text edit of the deck (deck/edits.json)
  stale: new Set(), // ids of edits that could not be put onto their slide: its text was rebuilt
  editsError: "",
  editing: null, // {slide, element, start, popup}: the element being typed in, and its HTML before
};

let idoc = null; // the iframe's document
/** Every slide's section as it was built, before any edit: what an edit is measured against. */
const pristine = new Map();

// ------------------------------------------------------------------ the server

async function send(op) {
  let response;
  try {
    response = await fetch("/api/review/notes", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(op),
    });
  } catch {
    throw new Error("The server could not be reached. Is director serve still running?");
  }
  let body = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok) throw new Error(body?.error || `The server answered ${response.status}.`);
  return body;
}

async function fetchNotes() {
  try {
    let response;
    try {
      response = await fetch("/api/review/notes", { cache: "no-store" });
    } catch {
      throw new Error("The notes could not be read: the server could not be reached. Is director serve still running?");
    }
    const body = await response.json();
    if (!response.ok) throw new Error(body?.error || `The server answered ${response.status}.`);
    state.notes = body.notes;
    state.notesError = "";
  } catch (error) {
    state.notesError = error instanceof Error ? error.message : String(error);
  }
  render();
}

/** Save a new note. It shows at once; when the save fails it stays, marked, with a retry. */
async function submit(note) {
  const entry = { temp: `u${++state.temp}`, note, error: "" };
  state.unsaved.push(entry);
  render();
  await retry(entry);
}

async function retry(entry) {
  entry.error = "";
  render();
  try {
    const body = await send({ op: "add", note: entry.note });
    state.unsaved = state.unsaved.filter((other) => other !== entry);
    state.notes = body.notes.notes;
    state.notesError = "";
  } catch (error) {
    entry.error = error instanceof Error ? error.message : String(error);
  }
  render();
}

async function change(op) {
  try {
    const body = await send(op);
    state.notes = body.notes.notes;
    state.notesError = "";
  } catch (error) {
    state.notesError = error instanceof Error ? error.message : String(error);
  }
  render();
}

// ------------------------------------------------------------------ text edits

async function editCall(op) {
  const options = op
    ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(op) }
    : { cache: "no-store" };
  let response;
  try {
    response = await fetch("/api/review/edits", options);
  } catch {
    throw new Error("The server could not be reached. Is director serve still running?");
  }
  let body = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok) throw new Error(body?.error || `The server answered ${response.status}.`);
  return body;
}

/** Note which of a slide's edits could not be applied. */
function setStale(slide, staleIds) {
  for (const edit of state.edits) if (edit.slide === slide) state.stale.delete(edit.id);
  for (const id of staleIds) state.stale.add(id);
}

/** Draw a slide again from how it was built, with the edits there are now. */
function rebuildSection(id) {
  const old = sectionOf(id);
  const clean = pristine.get(id);
  if (!old || !clean || !idoc) return;
  const fresh = idoc.importNode(clean, true);
  setStale(id, applyEdits(fresh, editsOf(state.edits, id), idoc).stale);
  old.replaceWith(fresh);
  state.hover = null;
  if (id === state.slide) {
    fresh.classList.add("jv-on");
    settle();
    setClick(state.click);
  }
}

/** Entrance animations are shown finished; looping ones keep going. */
function settle() {
  if (!idoc) return;
  for (const animation of idoc.getAnimations()) {
    const end = animation.effect?.getComputedTiming().endTime;
    if (Number.isFinite(end)) animation.finish();
  }
}

/** The element a click in the Edit tool would type into: the block of text under it, or null. */
function editTarget(node) {
  const section = sectionOf(state.slide);
  let element = node?.nodeType === 3 ? node.parentElement : node;
  if (!section || !element || element === section || !section.contains(element)) return null;
  // In a drawing a piece of text is one <text> or <tspan>; it is edited in the box, not in place.
  if (element.namespaceURI === SVG) return ownText(element) && element.children.length === 0 ? element : null;
  if (!ownText(element)) return null;
  const view = idoc.defaultView;
  // A bold word or a number inside a sentence: the whole sentence is what gets edited.
  while (
    element.parentElement && element.parentElement !== section
    && view.getComputedStyle(element).display === "inline" && !element.parentElement.querySelector(NO_EDIT)
  ) element = element.parentElement;
  return element.closest("button, select, textarea") ? null : element;
}

/**
 * The text a click at a point of the slide would type into. Some slides lay an invisible layer
 * over themselves that takes the click (a reveal, a "next step"); the text under it is still found.
 */
function editTargetAt(x, y) {
  for (const element of idoc.elementsFromPoint(x, y)) {
    const target = editTarget(element);
    if (target) return target;
  }
  return null;
}

/** The controls and pictures inside an element, as text: typing may change the words, never these. */
function fixtures(element) {
  return [...element.querySelectorAll(NO_EDIT)].map((node) => node.outerHTML).join("\n");
}

function onEditBlur() {
  finishEdit();
}

/** Start typing in an element of the slide. In a drawing, the text opens in the box instead. */
function startEdit(element, event) {
  state.hover = null;
  if (element.namespaceURI === SVG) {
    const rect = ui.ink.getBoundingClientRect();
    const at = { clientX: rect.left + (event.clientX / FRAME.w) * rect.width, clientY: rect.top + (event.clientY / FRAME.h) * rect.height };
    state.editing = { slide: state.slide, element, start: element.innerHTML, popup: true };
    openEditor({ kind: "edit" }, at, "Edit this text", element.textContent);
    return;
  }
  // A layer that lies over the text (a reveal, a "next step") lets the mouse through while typing,
  // so the caret can be placed and words selected. It takes its clicks again afterwards.
  const lifted = [];
  for (const over of idoc.elementsFromPoint(event.clientX, event.clientY)) {
    if (over === element || element.contains(over)) break;
    if (over.contains(element)) continue;
    lifted.push([over, over.getAttribute("style")]);
    over.style.pointerEvents = "none";
  }
  state.editing = { slide: state.slide, element, start: element.innerHTML, fixed: fixtures(element), lifted, popup: false };
  element.setAttribute("data-jv-editing", "");
  element.contentEditable = "plaintext-only";
  if (element.contentEditable !== "plaintext-only") element.contentEditable = "true";
  element.addEventListener("blur", onEditBlur);
  element.focus();
  const range = idoc.caretRangeFromPoint?.(event.clientX, event.clientY);
  if (range && element.contains(range.startContainer)) {
    const selection = idoc.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
  }
  render();
}

function stopTyping({ element, lifted = [] }) {
  element.removeEventListener("blur", onEditBlur);
  element.removeAttribute("contenteditable");
  element.removeAttribute("data-jv-editing");
  for (const [over, style] of lifted) {
    if (style === null) over.removeAttribute("style");
    else over.setAttribute("style", style);
  }
}

/** Done typing: keep what the element reads now. */
function finishEdit() {
  const editing = state.editing;
  if (!editing || editing.popup) return Promise.resolve();
  state.editing = null;
  stopTyping(editing);
  // An emptied element is left with a lone line break by the browser.
  if (editing.element.innerHTML === "<br>") editing.element.innerHTML = "";
  if (fixtures(editing.element) !== editing.fixed) {
    // A checkbox, a tab or a picture inside the text was deleted or changed along with the words.
    editing.element.innerHTML = editing.start;
    state.editsError = "That edit would have removed a control or a picture of the slide, so the text is back as it was. Edit only the words.";
    render();
    return Promise.resolve();
  }
  return commitEdit(editing);
}

/** Escape: the element reads again what it read before the typing. */
function cancelEdit() {
  const editing = state.editing;
  if (!editing) return;
  state.editing = null;
  if (editing.popup) return;
  stopTyping(editing);
  editing.element.innerHTML = editing.start;
  render();
}

/** Save what an element reads now as its edit. Typing inside an edited element changes that element's edit. */
async function commitEdit({ slide, element, start }) {
  const section = sectionOf(slide);
  if (!section || !section.contains(element) || element.innerHTML === start) return render();
  let target = element;
  let path = pathOf(element);
  try {
    // An edit that no longer fits its slide gives way to the new one.
    for (const edit of state.edits) {
      if (edit.slide === slide && state.stale.has(edit.id) && (edit.path === path || path.startsWith(`${edit.path} > `))) {
        state.edits = (await editCall({ op: "delete", id: edit.id })).edits;
      }
    }
    const outer = editsOf(state.edits, slide).find((edit) => path.startsWith(`${edit.path} > `));
    let before;
    if (outer && findByPath(section, outer.path)) {
      target = findByPath(section, outer.path);
      path = outer.path;
      before = outer.before;
    } else {
      const own = state.edits.find((edit) => edit.slide === slide && edit.path === path);
      before = own ? own.before : findByPath(pristine.get(slide), path)?.innerHTML ?? start;
    }
    const body = await editCall({ op: "set", slide, path, before, html: cleanHtml(target.innerHTML, idoc) });
    state.edits = body.edits;
    state.editsError = "";
  } catch (error) {
    // Nothing half-saved stays on screen: the slide is drawn again from what is on disk.
    state.editsError = `The edit was not saved: ${error instanceof Error ? error.message : error}`;
    rebuildSection(slide);
  }
  render();
}

/** Put one edited element back as it was built. */
async function revertEdit(edit) {
  try {
    state.edits = (await editCall({ op: "delete", id: edit.id })).edits;
    state.stale.delete(edit.id);
    state.editsError = "";
  } catch (error) {
    state.editsError = `The edit could not be removed: ${error instanceof Error ? error.message : error}`;
  }
  rebuildSection(edit.slide);
  render();
}

// ------------------------------------------------------------------ versions

async function versionCall(op) {
  const options = op
    ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(op) }
    : { cache: "no-store" };
  let response;
  try {
    response = await fetch("/api/review/versions", options);
  } catch {
    throw new Error("The versions could not be reached. Is director serve still running?");
  }
  let body = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok) throw new Error(body?.error || `The server answered ${response.status}.`);
  return body;
}

async function fetchVersions() {
  try {
    state.versions = await versionCall(null);
    state.versionsError = "";
  } catch (error) {
    state.versionsError = error instanceof Error ? error.message : String(error);
  }
  if (!versionNumbers(state.versions).includes(state.version)) setVersion(1);
  render();
  keepVisible();
}

async function changeVersions(op) {
  try {
    const body = await versionCall(op);
    state.versions = body.versions;
    state.versionsError = "";
    return body.version;
  } catch (error) {
    state.versionsError = error instanceof Error ? error.message : String(error);
    return null;
  } finally {
    render();
  }
}

function setVersion(number) {
  state.version = number;
  const url = new URL(location.href);
  if (number === 1) url.searchParams.delete("v");
  else url.searchParams.set("v", String(number));
  history.replaceState(null, "", url);
  render();
  keepVisible();
}

function isCut(id) {
  return state.version !== 1 && cutsOf(state.versions, state.version).has(id);
}

/** The slides of the version on screen, in deck order. Version 1 is every slide. */
function shown() {
  return state.ids.filter((id) => !isCut(id));
}

/** The kept slide closest to `id`: the next one in deck order, else the one before. */
function nearestKept(id) {
  const kept = shown();
  if (kept.length === 0 || kept.includes(id)) return id;
  const at = state.ids.indexOf(id);
  return kept.find((other) => state.ids.indexOf(other) > at) ?? kept[kept.length - 1];
}

/** When the slide on screen is not in the version on screen, move to the closest one that is. */
function keepVisible() {
  if (!state.ids.includes(state.slide)) return;
  const target = nearestKept(state.slide);
  if (target !== state.slide) show(target);
}

async function toggleCut() {
  if (state.version === 1 || !state.ids.includes(state.slide) || isCut(state.slide)) return;
  await changeVersions({ op: "cut", version: state.version, slide: state.slide, cut: true });
  keepVisible();
}

ui.version.addEventListener("change", async () => {
  const picked = ui.version.value;
  // The arrows and X belong to the slides again once a version is picked.
  ui.version.blur();
  if (picked === "new") {
    const made = await changeVersions({ op: "new", from: state.version });
    setVersion(made ?? state.version);
  } else if (picked === "delete") {
    const number = state.version;
    if (window.confirm(`Delete version ${number}? Its list of cut slides is lost. The slides themselves stay.`)) {
      if ((await changeVersions({ op: "delete", version: number })) !== null) setVersion(1);
    }
    render();
  } else {
    setVersion(Number(picked));
  }
});
ui.cut.addEventListener("click", toggleCut);

// ------------------------------------------------------------------ the deck

function attr(value) {
  return String(value).replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;");
}

function frameLoaded(iframe, srcdoc) {
  return new Promise((resolve) => {
    iframe.addEventListener("load", resolve, { once: true });
    iframe.srcdoc = srcdoc;
  });
}

async function loadDeck() {
  let deck;
  try {
    const response = await fetch("/api/review/deck", { cache: "no-store" });
    deck = await response.json();
    if (!response.ok) throw new Error(deck?.error || `The server answered ${response.status}.`);
    if (!Array.isArray(deck.slides) || deck.slides.length === 0) throw new Error("The deck has no slides.");
  } catch (error) {
    state.loadError = `The deck could not be loaded: ${error instanceof Error ? error.message : error}`;
    render();
    return;
  }
  try {
    state.edits = (await editCall(null)).edits;
  } catch (error) {
    state.editsError = `The text edits could not be read: ${error instanceof Error ? error.message : error}`;
  }
  if (deck.title) document.title = `Review · ${deck.title}`;
  const links = [
    '<link rel="stylesheet" href="/stage/stage.css">',
    // The deck's fonts as files on this computer, first, so the slides look the same with no network.
    '<link rel="stylesheet" href="/deck/fonts/fonts.css">',
    ...(Array.isArray(deck.fonts) ? deck.fonts : []).map((href) => `<link rel="stylesheet" href="${attr(href)}">`),
    deck.css ? `<link rel="stylesheet" href="${attr(deck.css)}">` : "",
  ].join("");
  await frameLoaded(ui.iframe, `<!doctype html><html><head><meta charset="utf-8">${links}<style>[data-jv-editing]{outline:4px solid #E8608A;outline-offset:6px;cursor:text;min-width:24px;animation:none!important;transition:none!important}</style></head><body><div class="jv-slides"></div></body></html>`);
  idoc = ui.iframe.contentDocument;
  // With the Play tool a click puts the focus inside the slide. The page's keys (arrows, tools,
  // cut, present) still work from there, except on the slide's own controls, where arrows step
  // between the options of a click-through.
  idoc.addEventListener("change", (event) => {
    const clicks = clicksOf(sectionOf(state.slide));
    const at = clicks.indexOf(event.target);
    if (at >= 0) {
      state.click = at + 1;
      render();
    }
  });
  // The Edit tool: a click on a piece of text makes it typeable; a click elsewhere ends the typing.
  idoc.addEventListener("mousemove", (event) => {
    if (state.tool !== "edit" || state.editing) return;
    const target = editTargetAt(event.clientX, event.clientY);
    if (target !== state.hover) {
      state.hover = target;
      drawMarks();
    }
  });
  idoc.addEventListener("mousedown", (event) => {
    if (state.tool !== "edit") return;
    // Inside the element being typed in, the press places the caret. Anywhere else it must not
    // move the focus, select text or drag.
    if (state.editing && !state.editing.popup && state.editing.element.contains(event.target)) return;
    event.preventDefault();
  }, true);
  idoc.addEventListener("click", (event) => {
    if (state.tool !== "edit") return;
    if (state.editing && !state.editing.popup && state.editing.element.contains(event.target)) return;
    // The slide's own tabs and steps do not react while its text is edited.
    event.preventDefault();
    event.stopPropagation();
    const target = editTargetAt(event.clientX, event.clientY);
    leaveEditor();
    finishEdit();
    if (target) startEdit(target, event);
  }, true);
  idoc.addEventListener("keydown", (event) => {
    if (state.editing && !state.editing.popup) {
      // Typing stays in the slide: Enter keeps the text, Escape puts it back, Shift+Enter breaks the line.
      if (event.key === "Enter" && event.shiftKey) {
        event.preventDefault();
        idoc.execCommand("insertLineBreak");
      } else if (event.key === "Enter") {
        event.preventDefault();
        finishEdit();
      } else if (event.key === "Escape") {
        event.preventDefault();
        cancelEdit();
      }
      return;
    }
    if (event.target instanceof idoc.defaultView.HTMLInputElement) return;
    document.dispatchEvent(new KeyboardEvent("keydown", { key: event.key, ctrlKey: event.ctrlKey, metaKey: event.metaKey, altKey: event.altKey }));
  });
  const box = idoc.querySelector(".jv-slides");
  for (const slide of deck.slides) {
    const section = parseSection(slide.html);
    if (!section || !slide.id || state.ids.includes(slide.id)) continue;
    for (const note of section.querySelectorAll("aside")) note.remove();
    section.id = slide.id;
    pristine.set(slide.id, section.cloneNode(true));
    setStale(slide.id, applyEdits(section, editsOf(state.edits, slide.id)).stale);
    box.append(idoc.adoptNode(section));
    state.ids.push(slide.id);
    state.titles[slide.id] = slide.title || "";
  }
  const wanted = decodeURIComponent(location.hash.slice(1));
  await show(state.ids.includes(wanted) ? wanted : state.ids[0]);
}

function sectionOf(id) {
  if (!idoc) return null;
  for (const section of idoc.querySelector(".jv-slides").children) {
    if (section.id === id) return section;
  }
  return null;
}

/** Show a slide (or a removed slide's notes) and read the notes again. */
async function show(id, click = 0) {
  leaveEditor();
  finishEdit();
  state.slide = id;
  state.hover = null;
  const section = sectionOf(id);
  for (const other of idoc ? idoc.querySelector(".jv-slides").children : []) other.classList.toggle("jv-on", other === section);
  // With the Play tool the slide starts from the beginning: its animations run and its
  // click-throughs start on their first step. Otherwise it is shown as it ends up: entrance
  // animations are finished, looping ones keep going.
  if (section && state.tool === "play") replay(section);
  else if (section) settle();
  setClick(click);
  history.replaceState(null, "", `#${encodeURIComponent(id)}`);
  render();
  await fetchNotes();
}

/** Start a slide again from the beginning: a fresh copy restarts its animations and its click-throughs. */
function replay(section) {
  const fresh = section.cloneNode(true);
  section.replaceWith(fresh);
  fresh.classList.add("jv-on");
}

/**
 * The slide's own clicks, in order: every radio button and checkbox the slide opens without. Taking
 * click k checks the k-th of them, so a pipeline walks its steps, a chart switches views, a hidden
 * number appears. The deck's click-throughs are CSS on :checked, so checking the input is the click.
 */
function clicksOf(section) {
  if (!section) return [];
  return [...section.querySelectorAll("input[type=radio], input[type=checkbox]")].filter((input) => !input.defaultChecked);
}

/** Put the slide on its click k: back to how it opens, then the first k clicks taken. */
function setClick(k) {
  const section = sectionOf(state.slide);
  const clicks = clicksOf(section);
  state.click = Math.max(0, Math.min(clicks.length, k));
  if (!section) return;
  for (const input of section.querySelectorAll("input")) input.checked = input.defaultChecked;
  clicks.slice(0, state.click).forEach((input) => { input.checked = true; });
}

/** The arrows walk the slide's own clicks first, then move on to the next slide (or back to the last click of the one before). */
function step(by) {
  const kept = shown();
  if (kept.length === 0) return;
  const total = clicksOf(sectionOf(state.slide)).length;
  if ((by > 0 && state.click < total) || (by < 0 && state.click > 0)) {
    setClick(state.click + by);
    render();
    return;
  }
  const index = kept.indexOf(state.slide);
  const next = index < 0 ? 0 : Math.min(kept.length - 1, Math.max(0, index + by));
  if (kept[next] === state.slide) return;
  show(kept[next], by < 0 ? clicksOf(sectionOf(kept[next])).length : 0);
}

/** Switch to present mode: the server presents this version, and the stage opens on this slide. */
async function present() {
  const button = $("present");
  button.disabled = true;
  try {
    const response = await fetch("/api/present/version", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ version: state.version }),
    });
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new Error(body.error || `The server answered ${response.status}.`);
    }
    location.href = `/#${encodeURIComponent(state.slide)}`;
  } catch (error) {
    button.disabled = false;
    alert(`Could not start presenting: ${error instanceof Error ? error.message : error}`);
  }
}

// ------------------------------------------------------------------ what is under a point

function ownText(element) {
  return [...element.childNodes].some((node) => node.nodeType === 3 && node.textContent.trim());
}

/** The elements of the current slide at a frame point, the topmost first. */
function slideElementsAt(point) {
  const section = sectionOf(state.slide);
  if (!section || !idoc) return [];
  return idoc.elementsFromPoint(point.x, point.y).filter((element) => element !== section && section.contains(element));
}

/** The innermost element with its own text at a point, or null. */
function textElementAt(point) {
  return slideElementsAt(point).find(ownText) || null;
}

function describe(element) {
  return { tag: element.tagName.toLowerCase(), text: clip(element.textContent) };
}

/** What a pin points at: the text element at the spot, or else whatever element is there. */
function underPoint(point) {
  const elements = slideElementsAt(point);
  const element = elements.find(ownText) || elements[0];
  return element ? [describe(element)] : [];
}

/** The text elements a stroke's box covers, in document order, at most five. */
function underBox(box) {
  const section = sectionOf(state.slide);
  if (!section) return [];
  const found = [];
  for (const element of section.querySelectorAll("*")) {
    if (found.length >= MAX_UNDER) break;
    if (!ownText(element)) continue;
    const rect = element.getBoundingClientRect();
    if (rect.width === 0 || rect.height === 0) continue;
    if (overlaps(box, { x: rect.left, y: rect.top, w: rect.width, h: rect.height })) found.push(describe(element));
  }
  return found;
}

/** The CSS path of an element inside the current slide, from its section. */
function pathOf(element) {
  const steps = [];
  for (let node = element; node && node.tagName.toLowerCase() !== "section"; node = node.parentElement) {
    let index = 1;
    for (let sibling = node.previousElementSibling; sibling; sibling = sibling.previousElementSibling) {
      if (sibling.tagName === node.tagName) index += 1;
    }
    steps.unshift({ tag: node.tagName.toLowerCase(), index });
  }
  return cssPath([{ tag: "section", index: 1 }, ...steps]);
}

/** The element a text note points at, found again by its path, or null. */
function targetOf(note) {
  const section = sectionOf(note.slide);
  if (!section || !note.target?.path?.startsWith("section")) return null;
  const rest = note.target.path.slice("section".length).replace(/^\s*>\s*/, "");
  if (!rest) return section;
  try {
    return section.querySelector(`:scope > ${rest}`);
  } catch {
    return null;
  }
}

function frameRect(element) {
  const rect = element.getBoundingClientRect();
  return { x: rect.left, y: rect.top, w: rect.width, h: rect.height };
}

// ------------------------------------------------------------------ the tools

function pointOf(event) {
  return toFrame(event.clientX, event.clientY, ui.ink.getBoundingClientRect());
}

function setTool(tool) {
  if (!TOOLS.includes(tool)) return;
  leaveEditor();
  finishEdit();
  state.tool = tool;
  state.hover = null;
  try {
    localStorage.setItem("review-tool", tool);
  } catch {
    // Without storage the page simply opens on the Pin tool.
  }
  render();
  if (tool === "slide") ui.slideNoteText.focus();
  if (tool === "play" && sectionOf(state.slide)) {
    replay(sectionOf(state.slide));
    setClick(0);
  }
}

ui.ink.addEventListener("pointerdown", (event) => {
  if (event.button !== 0 || !sectionOf(state.slide)) return;
  // Without this the mouse-down that follows moves the focus to the body, away from the box
  // that opens for typing the note.
  event.preventDefault();
  // A note still in the box is saved (or dropped when nothing was typed), and this press goes on
  // to start the next one: drawing several strokes in a row loses none of them.
  if (state.pending) leaveEditor();
  const point = pointOf(event);
  if (state.tool === "pin") {
    openEditor({ kind: "pin", at: point, under: underPoint(point) }, event, "Comment");
  } else if (state.tool === "pen") {
    state.drawing = [[point.x, point.y]];
    ui.ink.setPointerCapture(event.pointerId);
    render();
  } else if (state.tool === "text") {
    const element = textElementAt(point);
    if (!element) return;
    const text = clip(element.textContent, 4000);
    openEditor(
      { kind: "text", target: { tag: element.tagName.toLowerCase(), path: pathOf(element), text_now: text } },
      event,
      "Change this text to",
      text,
    );
  }
});

ui.ink.addEventListener("pointermove", (event) => {
  if (state.drawing) {
    const point = pointOf(event);
    state.drawing.push([point.x, point.y]);
    drawLive();
  } else if (state.tool === "text" && !state.pending) {
    const element = textElementAt(pointOf(event));
    if (element !== state.hover) {
      state.hover = element;
      render();
    }
  }
});

function endStroke(event) {
  if (!state.drawing) return;
  const points = capStroke(state.drawing);
  state.drawing = null;
  const box = boxOf(points);
  openEditor({ kind: "stroke", points, box, under: underBox(box) }, event, "Comment on this drawing (optional)");
}
ui.ink.addEventListener("pointerup", endStroke);
ui.ink.addEventListener("pointercancel", () => {
  state.drawing = null;
  render();
});

// ------------------------------------------------------------------ the box for typing

function openEditor(pending, event, label, text = "") {
  state.pending = pending;
  ui.editorLabel.textContent = label;
  ui.editorText.value = text;
  ui.editorWhy.value = "";
  ui.editorWhy.hidden = pending.kind !== "text";
  const area = ui.stage.getBoundingClientRect();
  const left = Math.min(Math.max(8, event.clientX - area.left + 14), area.width - 392);
  const top = Math.min(Math.max(8, event.clientY - area.top + 14), area.height - 190);
  ui.editor.style.left = `${Math.max(8, left)}px`;
  ui.editor.style.top = `${Math.max(8, top)}px`;
  ui.editor.hidden = false;
  render();
  ui.editorText.focus();
  ui.editorText.select();
}

/** Leave the box by doing something else: keep the note when it is worth keeping, else drop it. */
function leaveEditor() {
  if (keepOnLeave(state.pending, ui.editorText.value)) saveEditor();
  else closeEditor();
}

function closeEditor() {
  if (state.pending?.kind === "edit") state.editing = null;
  state.pending = null;
  ui.editor.hidden = true;
  render();
}

function saveEditor() {
  const pending = state.pending;
  if (!pending) return;
  const text = ui.editorText.value.trim();
  if (pending.kind === "edit") {
    // A piece of text in a drawing: what was typed in the box is what it reads now.
    const editing = state.editing;
    closeEditor();
    if (editing && text !== editing.element.textContent.trim()) {
      editing.element.textContent = text;
      commitEdit(editing);
    }
    return;
  }
  const fields = { slide_title: state.titles[state.slide] || "" };
  if (pending.kind === "pin") {
    if (!text) return ui.editorText.focus();
    Object.assign(fields, { at: pending.at, under: pending.under, comment: text });
  } else if (pending.kind === "stroke") {
    Object.assign(fields, { points: pending.points, box: pending.box, under: pending.under, comment: text || undefined });
  } else if (pending.kind === "text") {
    if (!text || text === pending.target.text_now) return ui.editorText.focus();
    const why = ui.editorWhy.value.trim();
    Object.assign(fields, { target: pending.target, text_wanted: text, comment: why || undefined });
  }
  if (state.click > 0) fields.step = state.click;
  closeEditor();
  submit(newNote(pending.kind, state.slide, fields));
}

ui.editorSave.addEventListener("click", saveEditor);
ui.editorCancel.addEventListener("click", closeEditor);
for (const field of [ui.editorText, ui.editorWhy]) {
  field.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      saveEditor();
    } else if (event.key === "Escape") {
      event.preventDefault();
      closeEditor();
    }
  });
}

ui.slideNote.addEventListener("submit", (event) => {
  event.preventDefault();
  const text = ui.slideNoteText.value.trim();
  if (!text || !state.slide) return;
  ui.slideNoteText.value = "";
  const fields = { slide_title: state.titles[state.slide] || "", comment: text };
  if (state.click > 0) fields.step = state.click;
  submit(newNote("slide", state.slide, fields));
});

// ------------------------------------------------------------------ drawing the page

function svg(tag, attributes = {}, parent = ui.ink) {
  const node = document.createElementNS(SVG, tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, String(value));
  parent.append(node);
  return node;
}

function label(group, x, y, text) {
  svg("circle", { cx: x, cy: y, r: 22 }, group);
  const number = svg("text", { x, y, class: "num" }, group);
  number.textContent = text;
}

function drawLive() {
  let line = ui.ink.querySelector(".drawing");
  if (!line) line = svg("polyline", { class: "drawing" });
  line.setAttribute("points", state.drawing.map((p) => p.join(",")).join(" "));
}

function slideNotes() {
  return state.notes.filter((note) => note.slide === state.slide);
}

function drawMarks() {
  ui.ink.replaceChildren();
  if (!sectionOf(state.slide)) return;
  slideNotes().forEach((note, index) => {
    if (note.status === "done" && !state.showDone) return;
    const classes = [note.kind, note.status === "done" ? "done" : "", note.id === state.hot ? "hot" : ""].join(" ");
    const group = svg("g", { class: classes, "data-id": note.id });
    const number = String(index + 1);
    if (note.kind === "pin") {
      label(group, note.at.x, note.at.y, number);
    } else if (note.kind === "stroke") {
      svg("polyline", { points: note.points.map((p) => p.join(",")).join(" ") }, group);
      label(group, note.points[0][0], note.points[0][1], number);
    } else if (note.kind === "text") {
      const element = targetOf(note);
      if (!element) return;
      const r = frameRect(element);
      svg("rect", { x: r.x - 6, y: r.y - 6, width: r.w + 12, height: r.h + 12 }, group);
      label(group, Math.max(22, r.x - 6), Math.max(22, r.y - 6), number);
    }
  });
  for (const entry of state.unsaved) {
    const note = entry.note;
    if (note.slide !== state.slide) continue;
    const group = svg("g", { class: note.kind });
    if (note.kind === "pin") label(group, note.at.x, note.at.y, "•");
    if (note.kind === "stroke") svg("polyline", { points: note.points.map((p) => p.join(",")).join(" ") }, group);
  }
  if (state.pending?.kind === "pin") label(svg("g", { class: "pin" }), state.pending.at.x, state.pending.at.y, "+");
  if (state.pending?.kind === "stroke") svg("polyline", { class: "drawing", points: state.pending.points.map((p) => p.join(",")).join(" ") });
  const hover = state.tool === "edit" ? (state.editing ? null : state.hover)
    : state.tool === "text" ? state.pending?.target && targetOf({ slide: state.slide, target: state.pending.target }) || state.hover : null;
  if (hover) {
    const r = frameRect(hover);
    svg("rect", { class: "hover", x: r.x - 6, y: r.y - 6, width: r.w + 12, height: r.h + 12 });
  }
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function button(text, onClick) {
  const node = el("button", "", text);
  node.type = "button";
  node.addEventListener("click", (event) => {
    event.stopPropagation();
    onClick();
  });
  return node;
}

function noteBody(note) {
  const body = el("div", "note-body");
  if (note.kind === "text") {
    body.append(el("span", "from", note.target.text_now), document.createTextNode(" → "), document.createTextNode(note.text_wanted));
    if (note.comment) body.append(document.createTextNode(`\n${note.comment}`));
  } else {
    body.textContent = note.comment || "(no comment)";
  }
  return body;
}

function drawList() {
  const notes = slideNotes();
  const shown = notes.filter((note) => state.showDone || note.status !== "done");
  const open = notes.filter((note) => note.status === "open").length;
  ui.notesTitle.textContent = `Notes on this slide · ${open} open${notes.length > open ? `, ${notes.length - open} done` : ""}`;
  ui.notes.replaceChildren();
  for (const note of notes) {
    if (!shown.includes(note)) continue;
    const item = el("li", [note.status === "done" ? "done" : "", note.id === state.hot ? "hot" : ""].join(" "));
    const head = el("div", "note-head");
    head.append(el("span", "n", String(notes.indexOf(note) + 1)), el("span", "", KIND_LABEL[note.kind]), el("span", "grow"), el("span", "", `${note.step ? `click ${note.step} · ` : ""}${note.id} · ${note.status}`));
    item.append(head, noteBody(note));
    if (note.reply) item.append(el("div", "note-reply", note.reply));
    const actions = el("div", "note-actions");
    actions.append(
      button(note.status === "done" ? "Reopen" : "Done", () => change({ op: "update", id: note.id, changes: { status: note.status === "done" ? "open" : "done" } })),
      button("Delete", () => {
        if (window.confirm(`Delete note ${note.id}? This cannot be undone.`)) change({ op: "delete", id: note.id });
      }),
    );
    item.append(actions);
    item.addEventListener("click", () => {
      // A note left on one of the slide's clicks puts the slide back on that click.
      if (note.step !== undefined && note.step !== state.click) setClick(note.step);
      state.hot = note.id;
      render();
      setTimeout(() => {
        if (state.hot === note.id) {
          state.hot = "";
          render();
        }
      }, 2000);
    });
    ui.notes.append(item);
  }
  for (const entry of state.unsaved) {
    if (entry.note.slide !== state.slide) continue;
    const item = el("li", "unsaved");
    const head = el("div", "note-head");
    head.append(el("span", "n", "•"), el("span", "", KIND_LABEL[entry.note.kind]), el("span", "grow"), el("span", "", entry.error ? "not saved" : "saving…"));
    item.append(head, noteBody(entry.note));
    if (entry.error) {
      item.append(el("div", "note-reply", entry.error));
      const actions = el("div", "note-actions");
      actions.append(
        button("Retry", () => retry(entry)),
        button("Discard", () => {
          state.unsaved = state.unsaved.filter((other) => other !== entry);
          render();
        }),
      );
      item.append(actions);
    }
    ui.notes.append(item);
  }
}

function drawVersions() {
  const numbers = versionNumbers(state.versions);
  const options = numbers.map((number) => {
    const option = el("option", "", versionLabel(state.versions, number, state.ids));
    option.value = String(number);
    return option;
  });
  const fresh = el("option", "", `+ New version, copy of version ${state.version}`);
  fresh.value = "new";
  options.push(fresh);
  if (state.version !== 1) {
    const drop = el("option", "", `Delete version ${state.version}…`);
    drop.value = "delete";
    options.push(drop);
  }
  ui.version.replaceChildren(...options);
  ui.version.value = String(state.version);
  const here = state.ids.includes(state.slide);
  ui.cut.disabled = state.version === 1 || !here;
  ui.cut.setAttribute("aria-pressed", "false");
  ui.cut.textContent = "✂ Cut";
  ui.cut.title = state.version === 1
    ? "Version 1 is the whole deck. Pick “+ New version” in the list on the left to cut slides."
    : `Cut this slide from version ${state.version} (X). It disappears from this version; version 1 keeps it.`;
  ui.frame.classList.remove("is-cut");
  ui.cutMark.hidden = true;
}

function drawSlideList() {
  const { open, removed } = slideCounts(state.notes, state.ids);
  const kept = shown();
  const options = kept.map((id, index) => {
    const option = el("option", "", `${index + 1}. ${state.titles[id] || id}${open[id] ? `  · ${open[id]} open` : ""}`);
    option.value = id;
    return option;
  });
  const parts = [...options];
  if (removed.length > 0) {
    const group = document.createElement("optgroup");
    group.label = "Removed slides";
    for (const id of removed) {
      const option = el("option", "", `${id}${open[id] ? `  · ${open[id]} open` : ""}`);
      option.value = id;
      group.append(option);
    }
    parts.push(group);
  }
  ui.list.replaceChildren(...parts);
  ui.list.value = state.slide;
  const index = kept.indexOf(state.slide);
  const clicks = clicksOf(sectionOf(state.slide)).length;
  ui.count.textContent = (index >= 0 ? `${index + 1}/${kept.length}` : "removed") + (clicks ? ` · click ${state.click}/${clicks}` : "");
}

/** The text of a piece of HTML, on one line. */
function plain(html) {
  const template = document.createElement("template");
  template.innerHTML = String(html ?? "").replace(/<br\s*\/?>/gi, " ");
  return clip(template.content.textContent, 300);
}

/** The text edits of the slide on screen, each with a way back. */
function drawEdits() {
  const here = editsOf(state.edits, state.slide);
  ui.editsTitle.textContent = `Text edits on this slide · ${here.length}${state.edits.length > here.length ? `, ${state.edits.length} in the deck` : ""}`;
  ui.edits.replaceChildren();
  for (const edit of here) {
    const stale = state.stale.has(edit.id);
    const item = el("li", stale ? "unsaved" : "");
    const head = el("div", "note-head");
    head.append(el("span", "n", "✎"), el("span", "", stale ? "not shown: this text was rebuilt" : "edited"), el("span", "grow"), el("span", "", edit.id));
    const body = el("div", "note-body");
    body.append(el("span", "from", plain(edit.before) || "(empty)"), document.createTextNode(" → "), document.createTextNode(plain(edit.html) || "(empty)"));
    const actions = el("div", "note-actions");
    actions.append(button(stale ? "Remove" : "Put back", () => revertEdit(edit)));
    item.append(head, body, actions);
    ui.edits.append(item);
  }
}

function drawBanner() {
  const failed = state.unsaved.filter((entry) => entry.error).length;
  const lines = [state.loadError, state.notesError, state.versionsError, state.editsError, failed ? `${failed} note${failed === 1 ? " is" : "s are"} not saved yet. Retry when the server is back.` : ""];
  const text = lines.filter(Boolean).join("\n");
  ui.banner.textContent = text;
  ui.banner.hidden = !text;
}

function render() {
  document.body.dataset.tool = state.tool;
  for (const tool of document.querySelectorAll("[data-tool]")) tool.setAttribute("aria-checked", String(tool.dataset.tool === state.tool));
  ui.showDone.checked = state.showDone;
  ui.gone.hidden = !state.slide || Boolean(sectionOf(state.slide)) || !idoc;
  drawVersions();
  drawSlideList();
  drawMarks();
  if (state.drawing) drawLive();
  drawList();
  drawEdits();
  drawBanner();
}

// ------------------------------------------------------------------ fitting and keys

function fit() {
  const area = ui.stage.getBoundingClientRect();
  const scale = Math.min(area.width / FRAME.w, area.height / FRAME.h);
  ui.frame.style.setProperty("--scale", String(scale));
  ui.frame.style.setProperty("--x", `${(area.width - FRAME.w * scale) / 2}px`);
  ui.frame.style.setProperty("--y", `${(area.height - FRAME.h * scale) / 2}px`);
}

document.addEventListener("keydown", (event) => {
  if (event.ctrlKey || event.metaKey || event.altKey) return;
  const target = event.target;
  // Keys belong to the text fields and the slide list while they have the focus; a checkbox or a
  // button that was just clicked must not swallow them.
  if (target instanceof HTMLElement && target.closest("textarea, input[type=text], select")) return;
  if (event.key === "ArrowRight") step(1);
  else if (event.key === "ArrowLeft") step(-1);
  else if (["1", "2", "3", "4", "5", "6"].includes(event.key)) setTool(TOOLS[Number(event.key) - 1]);
  else if (event.key === "p" || event.key === "P") present();
  else if (event.key === "x" || event.key === "X") toggleCut();
  else if (event.key === "Escape") {
    state.drawing = null;
    closeEditor();
    cancelEdit();
  } else return;
  event.preventDefault();
});

for (const tool of document.querySelectorAll("[data-tool]")) tool.addEventListener("click", () => setTool(tool.dataset.tool));
ui.prev.addEventListener("click", () => step(-1));
$("present").addEventListener("click", present);
ui.next.addEventListener("click", () => step(1));
ui.list.addEventListener("change", () => show(ui.list.value));
ui.showDone.addEventListener("change", () => {
  state.showDone = ui.showDone.checked;
  render();
});
window.addEventListener("resize", fit);
// Closing or reloading the page would lose a note that is not on disk yet: the browser asks first.
window.addEventListener("beforeunload", (event) => {
  if (!unsavedWork(state.unsaved, state.pending, ui.editorText.value) && !state.editing) return;
  event.preventDefault();
  event.returnValue = "";
});
window.addEventListener("focus", fetchNotes);
window.addEventListener("focus", fetchVersions);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") fetchNotes();
});

fit();
render();
loadDeck().then(fetchVersions);

// For tests and for looking around in the console.
window.__review = { state };
