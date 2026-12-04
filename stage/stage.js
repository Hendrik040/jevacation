/**
 * The stage page: the window the audience sees.
 *
 * It loads the deck, shows one slide, and listens to the director over a WebSocket. It decides
 * nothing: the director says which slide to show. The slide keys are the one exception in order,
 * not in authority: they act here first and are then reported, so they keep working when the
 * director or the network is down. For the same reason the page keeps its slide when it comes back
 * to a director that was started again, or after the presenter moved with a key while it was
 * offline, and reports that slide with a key (see onHello). The director then follows the presenter.
 *
 * The parts: ui-socket.js (the connection), ui-overlay.js (overlay, badges, talking points, boxes),
 * ui-tray.js (the tray), ui-live.js (the two live windows on the slides), ui-speech.js (the
 * microphone), ui-model.js and ui-format.js (pure helpers).
 */
import { count, num, splitText, str } from "./ui-format.js";
import { COMPOSED, trayEntries } from "./ui-model.js";
import { createInterface } from "./ui-overlay.js";
import { createTray, parseSection } from "./ui-tray.js";
import { createLiveWindows } from "./ui-live.js";
import { connect, socketUrl } from "./ui-socket.js";
import { createSpeech, speechOptions } from "./ui-speech.js";
import { applyEdits, editsOf, fetchEdits } from "./edits.js";

/** The stylesheet of the deck's fonts as files on this computer (deck/fonts/fonts.css). */
const LOCAL_FONTS = "/deck/fonts/fonts.css";
import { audienceAllows, isAudience, openAudience } from "./ui-audience.js";

/** The size every slide is designed at. */
const FRAME_W = 1920;
const FRAME_H = 1080;

/** The version of director/protocol.py this page speaks. */
export const PROTOCOL_VERSION = 1;

/**
 * How long the page waits for the director to acknowledge a slide key before it listens to the
 * director's shows again. The director answers every key at once; this only matters when that
 * answer is lost, so the page can never ignore the director for longer than this.
 */
export const KEY_ACK_TIMEOUT_MS = 4000;

const frame = document.getElementById("jv-frame");
const slidesBox = document.getElementById("jv-slides");
const host = document.getElementById("jv-ui");
const speechSetup = speechOptions(window.location.search);
/** True in the audience window (`?audience`): only the slide is drawn, see ui-audience.js. */
const audience = isAudience(window.location.search);

/**
 * An id for this load of the page: at most 64 letters, digits and dashes. It goes out in every hello.
 * A page that lost its connection says hello again with the same id, and the director goes on with
 * the sentence it was hearing. A page that was loaded again has a new id and is heard as a new speaker.
 */
function makeLoadId() {
  try {
    if (typeof globalThis.crypto?.randomUUID === "function") return globalThis.crypto.randomUUID();
  } catch {
    // Not available on this page (it needs https or localhost). The fallback below will do.
  }
  const random = () => Math.floor(Math.random() * 2 ** 32).toString(36);
  return `p-${Date.now().toString(36)}-${random()}${random()}`;
}

const LOAD_ID = makeLoadId();

/**
 * Everything the page knows, in one plain object, readable by tests through `window.__stage.state`.
 * `slide` is the id on screen ("composed" for a composed slide), `deckSlide` the last deck slide shown
 * and `received` the number of messages taken from the director on the current connection.
 * `keysPending` counts slide keys the director has not answered yet (see keyWins), and
 * `ignoredShows` the shows that gave way to such a key. `instance` is the name of the director run
 * whose hello was accepted last (`welcomed` is true once any hello was), `movedOffline` is true when
 * a slide key could not be reported since then, and `keptSlide` counts the hellos after which the
 * page kept its own slide. `shownBy` says what put the slide on screen
 * ("rule", "key", "sync", ... as in a show's cause), and `answered` is the last tick that carried answers.
 * `pendingShow` is the last show that arrived before the deck was drawn, kept until it can be applied.
 */
const state = {
  ready: false,
  loadId: LOAD_ID,
  loadError: "",
  title: "",
  slides: [],
  slide: "",
  deckSlide: "",
  index: -1,
  shows: 0,
  connected: false,
  received: 0,
  synced: false,
  offline: false,
  versionError: null,
  jev: "",
  model: "",
  mode: "talk",
  paused: false,
  manual: false,
  detail: "",
  errors: 0,
  audience,
  overlay: !audience,
  tray: !audience,
  help: false,
  typing: false,
  typeNote: "",
  offer: null,
  composedHtml: "",
  hello: null,
  welcomed: false,
  instance: "",
  movedOffline: false,
  keptSlide: 0,
  pendingShow: null,
  tick: null,
  answered: null,
  shownBy: "",
  ticks: 0,
  holdUntil: 0,
  utterance: 0,
  sent: 0,
  keysPending: 0,
  keySentAt: 0,
  ignoredShows: 0,
  mic: { state: "idle", detail: "", engine: speechSetup.engine },
  done: [],
};

/** The ids of the talking points the director has reported as done. Mirrored into `state.done` for tests. */
const done = new Set();

const ui = createInterface(host, {
  // The audience window never listens: the presenter's page does.
  listen: () => {
    if (!audience) speech.start();
  },
});
const tray = createTray(ui.trayBox, host, {
  goto: (id) => navigate("goto", id),
  accept: () => acceptComposed(),
});
let live = { render() {}, count: () => 0 };

// The slide named after # in the address (the review page's Present opens /#<slide>). The stage
// goes there once, as soon as the deck is drawn and the director has said hello.
let startAt = decodeURIComponent(location.hash.slice(1));
// The deck version the director presents (/api/deck). The review page can switch it; the director
// then closes this page's connection, and the page draws the new version when it comes back.
let deckVersion = 0;

function goToStart() {
  if (!startAt || !state.ready || !state.welcomed) return;
  const id = startAt;
  startAt = "";
  if (state.slides.includes(id) && id !== state.deckSlide) navigate("goto", id);
}

/** After a director restart: when it now presents another version, draw that one, from the same slide. */
async function reloadOnNewVersion() {
  try {
    const response = await fetch("/api/health", { cache: "no-store" });
    const health = await response.json();
    if (deckVersion && Number.isInteger(health?.version) && health.version !== deckVersion) {
      location.hash = state.deckSlide;
      location.reload();
    }
  } catch {
    // The director is away again; the next hello tries once more.
  }
}

/** The review page, on the version and the slide this stage shows. */
function openReview() {
  location.href = `/review?v=${deckVersion || 1}#${encodeURIComponent(state.deckSlide)}`;
}

// ------------------------------------------------------------------ the frame

/** Scale the 1920 by 1080 frame to fit the window, centred, with black bars where the shape differs. */
function fit() {
  const width = window.innerWidth || FRAME_W;
  const height = window.innerHeight || FRAME_H;
  const scale = Math.min(width / FRAME_W, height / FRAME_H);
  frame.style.setProperty("--jv-scale", String(scale));
  frame.style.setProperty("--jv-x", `${(width - FRAME_W * scale) / 2}px`);
  frame.style.setProperty("--jv-y", `${(height - FRAME_H * scale) / 2}px`);
}

/** The slide element with this id, or null. */
function sectionOf(id) {
  for (const section of slidesBox.children) {
    if (section.id === id) return section;
  }
  return null;
}

/** Start the entrance animations of a slide again (the elements with class "in"). */
function restartAnimations(section) {
  const moving = [...section.querySelectorAll(".in")];
  if (section.classList.contains("in")) moving.push(section);
  for (const element of moving) element.style.animation = "none";
  // Reading a layout value makes the browser apply "none" before it is taken away again.
  void section.offsetWidth;
  for (const element of moving) element.style.animation = "";
}

/** Make `section` the one slide that is drawn. */
function putOnScreen(section) {
  for (const other of slidesBox.children) other.classList.toggle("jv-on", other === section);
  restartAnimations(section);
  state.shows += 1;
}

/** Show a deck slide. Returns false, and changes nothing, when it is on screen already or is not in the deck. */
function showSlide(id) {
  if (id === state.slide) return false;
  const section = sectionOf(id);
  if (!section || !state.slides.includes(id)) return false;
  putOnScreen(section);
  state.slide = id;
  state.deckSlide = id;
  state.index = state.slides.indexOf(id);
  // A composed slide that was on screen is gone for good: the next one is built from a new message.
  if (id !== COMPOSED) sectionOf(COMPOSED)?.remove();
  render();
  return true;
}

/** Draw a composed slide from its markup and show it. Returns false when the same one is on screen already. */
function showComposed(html) {
  if (state.slide === COMPOSED && html === state.composedHtml) return false;
  const section = parseSection(html);
  if (!section) {
    console.warn("The director asked for a composed slide but sent no markup for it. The slide on screen stays.");
    return false;
  }
  section.id = COMPOSED;
  sectionOf(COMPOSED)?.remove();
  slidesBox.append(section);
  putOnScreen(section);
  state.slide = COMPOSED;
  state.composedHtml = html;
  state.index = -1;
  render();
  return true;
}

// ------------------------------------------------------------------ the deck

/** Wait until a stylesheet link has loaded or failed, but never longer than `ms`. */
function settled(link, ms) {
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, ms);
    const finish = () => {
      clearTimeout(timer);
      resolve();
    };
    link.addEventListener("load", finish, { once: true });
    link.addEventListener("error", finish, { once: true });
  });
}

/** Fetch the deck from the director and put every slide into the page. Tries again until it works. */
async function loadDeck() {
  let deck;
  try {
    const response = await fetch("/api/deck", { cache: "no-store" });
    if (!response.ok) throw new Error(`The director answered ${response.status}.`);
    deck = await response.json();
    if (!deck || !Array.isArray(deck.slides) || deck.slides.length === 0) throw new Error("The deck has no slides.");
    deckVersion = Number.isInteger(deck.version) ? deck.version : 1;
  } catch (error) {
    state.loadError = error instanceof Error ? error.message : String(error);
    render();
    setTimeout(loadDeck, 2000);
    return;
  }
  state.loadError = "";
  state.title = str(deck.title);
  if (state.title) document.title = state.title;

  // Fonts come from the network and may be missing in the room. The deck names fallbacks, so nothing waits for them.
  // The deck's fonts are also kept next to the deck (deck/fonts), so the slides look the same with
  // no network. That copy is loaded first; where it is missing, the request just fails.
  for (const href of [LOCAL_FONTS, ...(Array.isArray(deck.fonts) ? deck.fonts : [])]) {
    if (typeof href !== "string" || !href) continue;
    const font = document.createElement("link");
    font.rel = "stylesheet";
    font.href = href;
    document.head.append(font);
  }
  if (typeof deck.css === "string" && deck.css) {
    const css = document.createElement("link");
    css.rel = "stylesheet";
    css.href = deck.css;
    css.id = "jv-deck-css";
    // After stage.css, so the deck's own rules win over the reset, as in tools/preview.py.
    document.head.append(css);
    await settled(css, 4000);
  }

  // Text typed onto the slides on the review page (deck/edits.json) is shown here as well.
  const edits = await fetchEdits();
  const ids = [];
  slidesBox.replaceChildren();
  for (const slide of deck.slides) {
    const id = str(slide?.id);
    const section = parseSection(slide?.html);
    if (!id || id === COMPOSED || !section || ids.includes(id)) {
      console.warn(`The slide ${JSON.stringify(id)} from the director could not be used and was left out.`);
      continue;
    }
    section.id = id;
    applyEdits(section, editsOf(edits, id));
    slidesBox.append(section);
    ids.push(id);
  }
  if (ids.length === 0) {
    state.loadError = "No slide of the deck could be drawn.";
    render();
    return;
  }
  state.slides = ids;
  // The slides themselves, and their copies in the tray.
  live = createLiveWindows([slidesBox, host]);
  state.ready = true;
  // The director may have said which slide is up before the deck was here: in its hello, and in a
  // show after it (a rule can fire while the deck loads). The last of these is the one that counts.
  const pending = state.pendingShow;
  state.pendingShow = null;
  const said = [pending?.slide, state.hello?.on_screen, state.hello?.deck_slide].map(str).find((id) => ids.includes(id));
  state.shownBy = pending && pending.slide === said ? pending.cause : "load";
  showSlide(said || ids[0]);
  // A composed slide that was up when this page was opened is drawn over its deck slide.
  if (pending && pending.slide === COMPOSED) {
    const html = pending.html || str(state.offer?.html) || state.composedHtml;
    if (html && showComposed(html)) state.shownBy = pending.cause;
  }
  render();
  goToStart();
}

// ------------------------------------------------------------------ the director

/** Send one message to the director. Returns false when it could not go out. */
function send(message) {
  if (!state.synced || !socket.send(message)) return false;
  state.sent += 1;
  return true;
}

function onOpen() {
  state.connected = true;
  state.received = 0;
  socket.send({ type: "hello", page: "stage", load: LOAD_ID });
  render();
}

function onClose() {
  state.connected = false;
  state.synced = false;
  state.offline = true;
  // Keys pressed now are not sent, so there is nothing to wait for. Whether the next hello's slide
  // is obeyed depends on that director and on the keys pressed in between (see onHello).
  state.keysPending = 0;
  // A show that was waiting for the deck came over the connection that is gone. The next hello says where the director is.
  state.pendingShow = null;
  render();
}

/** The outline of the deck from hello: [{id, title, points, ...}]. */
function outline() {
  return Array.isArray(state.hello?.slides) ? state.hello.slides : [];
}

function onHello(message) {
  if (message.version !== PROTOCOL_VERSION) {
    state.versionError = { got: message.version };
    state.synced = false;
    render();
    // Nothing from this director is applied. The page tries again later, in case it was replaced.
    socket.drop();
    return;
  }
  socket.healthy();
  // A director that was started again begins on its first slide, in talk mode, and knows nothing
  // of the talk so far. And a key pressed while the page was offline never reached the director.
  // In both cases the director's on_screen is not where the presenter is. The page keeps its deck
  // slide and reports it with a goto key, and the director follows.
  const instance = str(message.instance);
  const restarted = state.welcomed && instance !== state.instance;
  const keep = state.ready && state.welcomed && (restarted || state.movedOffline) && state.slides.includes(state.deckSlide);
  state.welcomed = true;
  state.instance = instance;
  if (restarted) reloadOnNewVersion();
  queueMicrotask(goToStart);
  state.movedOffline = false;
  state.pendingShow = null;
  state.versionError = null;
  state.synced = true;
  state.offline = false;
  state.hello = message;
  state.jev = str(message.jev);
  state.model = str(message.model);
  state.mode = message.mode === "qa" ? "qa" : "talk";
  state.paused = message.paused === true;
  // Everything else that follows hello is the truth again: the mode and the pause state too, also
  // from a director that was started again. Nothing from before the connection is kept.
  state.manual = false;
  state.detail = "";
  state.tick = null;
  state.answered = null;
  state.offer = null;
  state.holdUntil = 0;
  state.keysPending = 0;
  done.clear();
  state.done = [];
  if (keep) {
    // A composed slide that was up gives way to the deck slide under it: a director that was started
    // again knows nothing of it, and the goto below names a deck slide. The key is pending until the
    // director answers it, so the "sync" show that follows this hello gives way to it (keyWins).
    state.keptSlide += 1;
    navigate("goto", state.deckSlide);
    return;
  }
  // While a composed slide is up, the hello names the deck slide under it, and the show that follows
  // this hello draws the composed one.
  const under = [message.on_screen, message.deck_slide].map(str).find((id) => state.slides.includes(id));
  if (state.ready && under) {
    if (str(message.on_screen) === COMPOSED && state.slide === COMPOSED) {
      // A composed slide is up here too. It stays until that show, so nothing flickers, and only
      // the deck slide under it is set right: the slide keys move from there.
      state.deckSlide = under;
    } else if (showSlide(under)) state.shownBy = "sync";
  }
  render();
}

/**
 * True when a show from the director must give way to a slide key the presenter pressed.
 *
 * The director answers every key with a show whose cause is "key" (director/loop.py, on_key), and
 * handles messages in order. So while a key is not yet answered, any show that arrives was decided
 * before the director knew about the key, and obeying it would move the slide away from where the
 * presenter just put it. The presenter's key wins. Of several quick keys only the answer to the
 * last one is applied, so the slide does not step back through the earlier ones.
 */
function keyWins(message) {
  if (state.keysPending > 0 && performance.now() - state.keySentAt > KEY_ACK_TIMEOUT_MS) {
    // The answer was lost. Waiting longer would make the page deaf to the director.
    state.keysPending = 0;
  }
  if (message.cause === "key" && state.keysPending > 0) {
    state.keysPending -= 1;
    return state.keysPending > 0;
  }
  return state.keysPending > 0;
}

function onShow(message) {
  const id = str(message.slide);
  if (!state.ready) {
    // The deck is still loading. The show is kept and applied when the slides are drawn (loadDeck).
    state.pendingShow = { slide: id, html: str(message.html), cause: str(message.cause) };
    return;
  }
  if (keyWins(message)) {
    state.ignoredShows += 1;
    return;
  }
  if (id === COMPOSED) {
    const html = str(message.html) || str(state.offer?.html) || state.composedHtml;
    if (showComposed(html)) state.shownBy = str(message.cause);
    render();
    return;
  }
  if (!state.slides.includes(id)) {
    console.warn(`The director asked for the slide ${JSON.stringify(id)}, which this deck does not have. The slide on screen stays.`);
    return;
  }
  if (showSlide(id)) state.shownBy = str(message.cause);
  render();
}

function onTick(message) {
  state.tick = message;
  if (message.answers !== null && typeof message.answers === "object") state.answered = message;
  state.ticks += 1;
  const hold = num(message.hold_s);
  state.holdUntil = hold !== null && hold > 0 ? performance.now() + hold * 1000 : 0;
  for (const point of Array.isArray(message.points) ? message.points : []) {
    if (point && point.done === true && typeof point.id === "string") done.add(point.id);
  }
  state.done = [...done];
  render();
}

function onComposed(message) {
  const offer = message.offer;
  if (offer === null || typeof offer !== "object") {
    state.offer = null;
  } else {
    const seconds = num(offer.expires_in_s) ?? 0;
    state.offer = {
      title: str(offer.title),
      layout: str(offer.layout),
      headline: str(offer.headline),
      blocks: Array.isArray(offer.blocks) ? offer.blocks.filter((block) => typeof block === "string") : [],
      html: str(offer.html),
      expiresAt: performance.now() + Math.max(0, seconds) * 1000,
    };
  }
  render();
}

function onStatus(message) {
  state.manual = message.state === "manual";
  if (message.mode === "talk" || message.mode === "qa") state.mode = message.mode;
  if (typeof message.paused === "boolean") state.paused = message.paused;
  state.detail = str(message.detail);
  state.errors = count(message.errors);
  render();
}

function onMessage(message) {
  state.received += 1;
  if (message.type === "hello") {
    onHello(message);
    return;
  }
  // Until this connection's hello was accepted nothing else is applied: it could be from a director this page cannot work with.
  if (!state.synced) return;
  if (message.type === "show") onShow(message);
  else if (message.type === "tick") onTick(message);
  else if (message.type === "composed") onComposed(message);
  else if (message.type === "status") onStatus(message);
}

// ------------------------------------------------------------------ what the presenter does

/** Start the local countdown for the hold the director applies after a slide key. */
function startHold() {
  const seconds = num(state.hello?.settings?.timers?.manual_hold_s);
  if (state.synced && seconds !== null && seconds > 0) state.holdUntil = performance.now() + seconds * 1000;
}

/**
 * Move to another deck slide, here first, and then tell the director.
 * `action` is "next", "prev", "first", "last" or "goto" (with `target`).
 */
function navigate(action, target = "") {
  if (!state.ready) return false;
  const ids = state.slides;
  // From a composed slide the keys move relative to the deck slide it was shown over.
  const base = Math.max(0, ids.indexOf(state.slide === COMPOSED ? state.deckSlide : state.slide));
  let to = base;
  if (action === "next") to = Math.min(ids.length - 1, base + 1);
  else if (action === "prev") to = state.slide === COMPOSED ? base : Math.max(0, base - 1);
  else if (action === "first") to = 0;
  else if (action === "last") to = ids.length - 1;
  else if (action === "goto") to = ids.indexOf(target);
  else return false;
  if (to < 0) return false;
  if (showSlide(ids[to])) state.shownBy = "key";
  if (send({ type: "key", action, slide: ids[to] })) {
    state.keysPending += 1;
    state.keySentAt = performance.now();
  } else {
    // The director never heard this key. The next hello must not undo it.
    state.movedOffline = true;
  }
  startHold();
  render();
  return true;
}

function togglePause() {
  state.paused = !state.paused;
  send({ type: "pause", paused: state.paused });
  render();
}

function toggleMode() {
  state.mode = state.mode === "qa" ? "talk" : "qa";
  // Back in talk mode a composed slide gives way to the deck slide it was shown over.
  if (state.mode === "talk" && state.slide === COMPOSED && state.deckSlide && showSlide(state.deckSlide)) state.shownBy = "mode";
  send({ type: "mode", mode: state.mode });
  render();
}

function acceptComposed() {
  if (!state.offer) return false;
  const html = state.offer.html;
  state.offer = null;
  if (html && showComposed(html)) state.shownBy = "accept";
  send({ type: "accept_composed" });
  render();
  return true;
}

function dismissComposed() {
  if (!state.offer) return false;
  state.offer = null;
  send({ type: "dismiss_composed" });
  render();
  return true;
}

/**
 * Send `text` to the director as if it had been spoken: one final transcript message per line of
 * at most 4000 characters, with source "typed" and a running utterance number.
 * Returns how many messages went out (0 for empty text or when the director is offline).
 */
function say(text) {
  let sentNow = 0;
  for (const piece of splitText(str(text))) {
    state.utterance += 1;
    if (send({ type: "transcript", text: piece, final: true, utterance: state.utterance, source: "typed" })) sentNow += 1;
  }
  return sentNow;
}

function openTyping() {
  state.typing = true;
  state.typeNote = "";
  render();
  ui.input.focus();
}

function closeTyping() {
  state.typing = false;
  state.typeNote = "";
  ui.input.value = "";
  ui.input.blur();
  render();
}

function sendTyped() {
  const text = ui.input.value;
  if (!text.trim()) return;
  if (!state.synced) {
    // The line stays in the box, so it can be sent once the director is back.
    state.typeNote = "The director is offline. This line was not sent.";
    render();
    return;
  }
  say(text);
  ui.input.value = "";
  state.typeNote = "";
  render();
}

/**
 * Ask the browser to let this page have Escape while it is in full screen.
 *
 * In full screen that a page asked for, Chrome keeps Escape for itself: a press leaves full screen
 * and the page never hears it, so Escape could not dismiss a composed slide or close a box. The
 * Keyboard Lock API hands a short press to the page; holding Escape still leaves full screen.
 * A browser without the API, or one that refuses, leaves Escape as it was, and "x" still
 * dismisses the composed slide. Nothing here may throw: full screen is a comfort, never a need.
 */
function lockEscape() {
  try {
    const keyboard = navigator.keyboard;
    if (typeof keyboard?.lock !== "function") return;
    const locked = keyboard.lock(["Escape"]);
    locked?.catch?.(() => {});
  } catch (error) {
    // Refused at once. Escape stays with the browser.
  }
}

/** Give Escape back to the browser. Harmless when it was never taken. */
function releaseEscape() {
  try {
    navigator.keyboard?.unlock?.();
  } catch (error) {
    // Nothing was locked, or the API is not there.
  }
}

function toggleFullScreen() {
  try {
    if (document.fullscreenElement) {
      releaseEscape();
      document.exitFullscreen()?.catch?.(() => {});
      return;
    }
    // The browser may refuse, for example without a user gesture. The talk goes on in the window.
    Promise.resolve(document.documentElement.requestFullscreen()).then(lockEscape, () => {});
  } catch (error) {
    // Full screen is a comfort, never a need.
  }
}

/** Full screen was entered or left, by "f" or by the browser (holding Escape, F11, another window). */
function onFullScreenChange() {
  fit();
  if (!document.fullscreenElement) releaseEscape();
}

/** True when the typing box has the keyboard. */
function typingHasFocus() {
  return state.typing && ui.root.activeElement === ui.input;
}

/**
 * Act on one key, named as in KeyboardEvent.key. Returns true when the key did something.
 * While the typing box has the keyboard only Enter (send) and Escape (close) are keys of the page.
 */
function press(key) {
  // The audience window takes the slide keys and full screen, nothing that changes the talk.
  if (audience && !audienceAllows(key)) return false;
  if (typingHasFocus()) {
    if (key === "Enter") {
      sendTyped();
      return true;
    }
    if (key === "Escape") {
      closeTyping();
      return true;
    }
    // A clicker sends PageDown and PageUp. A box of one line has no use for them, so they change
    // the slide as always, and the box stays open. The arrow keys stay with the text in the box.
    if (key === "PageDown") return navigate("next");
    if (key === "PageUp") return navigate("prev");
    return false;
  }
  const letter = typeof key === "string" && key.length === 1 ? key.toLowerCase() : key;
  switch (letter) {
    case "ArrowRight":
    case "PageDown":
      return navigate("next");
    case "ArrowLeft":
    case "PageUp":
      return navigate("prev");
    case "Home":
      return navigate("first");
    case "End":
      return navigate("last");
    case " ":
    case "Spacebar":
      togglePause();
      return true;
    case "q":
      toggleMode();
      return true;
    case "o":
      state.overlay = !state.overlay;
      render();
      return true;
    case "t":
      state.tray = !state.tray;
      render();
      return true;
    case "Enter":
    case "c":
      return acceptComposed();
    case "Escape":
      if (state.typing) {
        closeTyping();
        return true;
      }
      if (state.help) {
        state.help = false;
        render();
        return true;
      }
      return dismissComposed();
    case "x":
      // The same as Escape for a waiting composed slide, for a full screen in which the browser kept Escape.
      return dismissComposed();
    case "m":
      speech.toggle();
      return true;
    case "/":
      openTyping();
      return true;
    case "f":
      toggleFullScreen();
      return true;
    case "?":
      state.help = !state.help;
      render();
      return true;
    case "e":
      openReview();
      return true;
    case "a":
      // The slide-only window for the second screen, as a window of its own that can be dragged
      // there. A key press is the user gesture that lets the page open it. Pressed again, it only
      // brings that window forward: loading it again would drop the projector out of full screen.
      openAudience((...args) => window.open(...args));
      return true;
    default:
      return false;
  }
}

/** The keys that switch something on or off. Holding one down must not flip it back and forth. */
const TOGGLES = new Set([" ", "Spacebar", "q", "o", "t", "m", "f", "?", "/", "Enter", "c", "Escape", "x", "a", "e"]);

function onKeyDown(event) {
  // Combinations belong to the browser (Ctrl+R, Alt+Left ...).
  if (event.ctrlKey || event.metaKey || event.altKey || event.isComposing) return;
  const key = event.key;
  // Some browser events (form autofill) arrive as key events without a key.
  if (typeof key !== "string") return;
  const name = key.length === 1 ? key.toLowerCase() : key;
  if (event.repeat && TOGGLES.has(name) && !typingHasFocus()) {
    event.preventDefault();
    return;
  }
  if (press(key)) event.preventDefault();
}

// ------------------------------------------------------------------ drawing

/**
 * `tick` when it is about the slide on screen now, or null.
 *
 * A tick is about the slide that was on screen when Jev was asked (its `on_screen`). After a slide
 * key or a show the last tick is about a slide that is gone, and shown as current its numbers and
 * its decision would read as answers about the new slide. One such tick is current all the same:
 * the one whose rule put this slide on screen. The director sends that show just before the tick,
 * and the tick's decision is why the slide is up.
 */
function aboutSlideOnScreen(tick) {
  if (!tick) return null;
  if (str(tick.on_screen) === state.slide) return tick;
  const decision = tick.decision !== null && typeof tick.decision === "object" ? tick.decision : {};
  const moved = decision.action === "advance" || decision.action === "jump";
  if (state.shownBy === "rule" && moved && str(decision.target) === state.slide) return tick;
  return null;
}

/** True when the numbers on screen do not come from Jev. */
function simulated() {
  return state.jev === "simulated" || state.tick?.simulated === true;
}

/** What the big message says, or null when there is nothing to say. */
function fatalMessage() {
  if (state.versionError) {
    return {
      title: "This page and the director do not speak the same version.",
      detail:
        `The page speaks version ${PROTOCOL_VERSION} and the director sent version ${JSON.stringify(state.versionError.got ?? null)}. ` +
        "Nothing from the director is shown. The slide keys still work. Restart the director and reload this page.",
    };
  }
  if (state.loadError) {
    return { title: "The deck could not be loaded.", detail: `${state.loadError} The page tries again every two seconds.` };
  }
  return null;
}

function secondsLeft(until) {
  return until > 0 ? Math.max(0, (until - performance.now()) / 1000) : 0;
}

function view() {
  return {
    overlay: state.overlay,
    tray: state.tray,
    simulated: simulated(),
    offline: state.offline,
    mode: state.mode,
    paused: state.paused,
    manual: state.manual,
    detail: state.detail,
    mic: state.mic,
    tick: state.tick,
    tickCurrent: aboutSlideOnScreen(state.tick) !== null,
    thresholds: state.hello?.settings?.thresholds || null,
    outline: outline(),
    slide: state.slide,
    done,
    holdLeft: secondsLeft(state.holdUntil),
    // The audience window draws no box and no message: the presenter's page shows them.
    typing: audience ? false : state.typing,
    typeNote: state.typeNote,
    help: audience ? false : state.help,
    fatal: audience ? null : fatalMessage(),
  };
}

function trayView() {
  return {
    tray: state.tray && state.ready,
    entries: trayEntries({ tick: state.tick, slide: state.slide, outline: outlineOrDeck(), mode: state.mode, offer: state.offer }),
    offer: state.offer,
    shownHtml: state.composedHtml,
    sectionFor: sectionOf,
    offerLeft: state.offer ? secondsLeft(state.offer.expiresAt) : 0,
  };
}

/** The director's outline, or, before hello, the ids of the deck this page loaded, so the tray is never empty. */
function outlineOrDeck() {
  const known = outline();
  return known.length > 0 ? known : state.slides.map((id) => ({ id, title: "" }));
}

function render() {
  ui.render(view());
  // Before the tray, so a copy of a slide that the tray makes now holds what the slide shows.
  renderLive();
  tray.render(trayView());
  ui.layout();
}

/**
 * Fill the live windows on the slides. Until the director's hello is here they keep the deck's
 * illustration. From then on they show the last answers about the slide on screen, or say that
 * they are waiting for them, and never the deck's made-up numbers.
 */
function renderLive() {
  live.render({
    connected: state.hello !== null,
    tick: aboutSlideOnScreen(state.answered),
    waiting: state.answered === null ? "first" : "slide",
    thresholds: state.hello?.settings?.thresholds || null,
    outline: outline(),
    simulated: simulated(),
  });
}

/** The parts that count down, four times a second. */
function clock() {
  if (state.offer && performance.now() > state.offer.expiresAt + 1500 && !state.synced) {
    // Offline nobody will take the offer back. It has run out, so it leaves the tray.
    state.offer = null;
    render();
    return;
  }
  ui.renderClock(view());
  tray.renderClock(trayView());
}

// ------------------------------------------------------------------ start

const speech = createSpeech({
  engine: speechSetup.engine,
  whisperUrl: speechSetup.whisperUrl,
  phrases: () => (Array.isArray(state.hello?.vocabulary) ? state.hello.vocabulary.filter((word) => typeof word === "string") : []),
  nextUtterance: () => {
    state.utterance += 1;
    return state.utterance;
  },
  onTranscript: (event) => {
    send({ type: "transcript", text: event.text, final: event.final, utterance: event.utterance, source: event.source });
  },
  onStatus: (status) => {
    state.mic = status;
    // Slides can play differently while the presenter talks: the triage walkthrough runs on a timer
    // with the microphone on, and is clicked through step by step with it off.
    const listening = (typeof status === "string" ? status : status?.state) === "listening";
    document.body.dataset.voice = listening ? "on" : "off";
    render();
  },
});

const socket = connect(socketUrl(window.location), { onopen: onOpen, onmessage: onMessage, onclose: onClose });

window.addEventListener("resize", fit);
document.addEventListener("fullscreenchange", onFullScreenChange);
document.addEventListener("keydown", onKeyDown);
setInterval(clock, 250);

/** For tests and for the browser console: the state, a way to "say" a line and a way to press a key. */
window.__stage = { state, say, press };

fit();
render();
loadDeck();
