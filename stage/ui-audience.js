/**
 * The audience window: the stage page opened with `?audience`, for the second screen.
 *
 * It shows only the slide. The presenter's own stage page (without `?audience`) keeps the bands,
 * the talking points, the tray and every warning. The director sends every message to every page,
 * so both windows show the same slide. The audience window never starts the microphone and takes
 * only the slide keys (a clicker works whichever window has the focus) and `f` for full screen.
 */

/** Where the presenter's `a` key opens the audience window. */
export const AUDIENCE_URL = "/?audience";

/** The keys the audience window acts on. One-letter keys are compared in lower case. */
export const AUDIENCE_KEYS = new Set(["ArrowRight", "ArrowLeft", "PageDown", "PageUp", "Home", "End", "f"]);

/** True when the page was opened as the audience window (`?audience`, `?audience=1`, ...). */
export function isAudience(search) {
  if (typeof search !== "string") return false;
  return new URLSearchParams(search).has("audience");
}

/** True when the audience window acts on `key` (a KeyboardEvent key). */
export function audienceAllows(key) {
  const letter = typeof key === "string" && key.length === 1 ? key.toLowerCase() : key;
  return AUDIENCE_KEYS.has(letter);
}

/** The name and shape of the audience window. */
export const AUDIENCE_NAME = "jev-audience";
export const AUDIENCE_FEATURES = "popup,width=1280,height=720";

/**
 * Open the audience window, or bring forward the one that is open already.
 *
 * `open` is `window.open`. It is asked for the window by name with an empty address, which finds
 * an open audience window without loading it again (a reload would drop the projector out of full
 * screen), or makes a new, empty one, which then gets the audience page. Returns the window, or
 * null when the browser refused to open one.
 */
export function openAudience(open) {
  const win = open("", AUDIENCE_NAME, AUDIENCE_FEATURES);
  if (!win) return null;
  let showing = false;
  try {
    showing = isAudience(win.location.search);
  } catch {
    showing = false; // another origin: not ours, load the audience page into it
  }
  if (!showing) win.location.href = AUDIENCE_URL;
  win.focus?.();
  return win;
}
