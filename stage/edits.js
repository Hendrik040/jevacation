/**
 * Text edits typed onto the slides (deck/edits.json, director/edits.py), put onto a slide's section.
 *
 * An edit names one element by its CSS path from the section, the HTML it had when it was edited
 * (`before`) and the HTML it has now (`html`). It is applied only while the element still reads
 * `before`: after a rebuild with other text the edit is stale and the slide shows what was built.
 * The review page and the stage both call `applyEdits`, so what is typed in review is what is
 * presented.
 */

const DROP = "script, style, iframe, object, embed, link, meta, base, form";

/** The element of `section` at `path` ("section > div:nth-of-type(2) > h2"), or null. */
export function findByPath(section, path) {
  if (!section || typeof path !== "string" || !path.startsWith("section")) return null;
  const rest = path.slice("section".length).replace(/^\s*>\s*/, "");
  if (!rest) return section;
  try {
    return section.querySelector(`:scope > ${rest}`);
  } catch {
    return null;
  }
}

/** `html` with nothing in it that could run: no scripts, styles, frames, handlers or script links. */
export function cleanHtml(html, doc = document) {
  const template = doc.createElement("template");
  template.innerHTML = String(html ?? "");
  for (const node of template.content.querySelectorAll(DROP)) node.remove();
  for (const node of template.content.querySelectorAll("*")) {
    for (const attribute of [...node.attributes]) {
      const name = attribute.name.toLowerCase();
      if (name.startsWith("on") || /^\s*javascript:/i.test(attribute.value)) node.removeAttribute(attribute.name);
    }
  }
  return template.innerHTML;
}

/**
 * Put the edits of one slide onto its section. Returns the ids that were applied and those that
 * are stale. An element that already reads the edit's `html` counts as applied.
 */
export function applyEdits(section, edits, doc = document) {
  const applied = [];
  const stale = [];
  for (const edit of edits) {
    const element = findByPath(section, edit.path);
    if (element && element.innerHTML === edit.html) {
      applied.push(edit.id);
    } else if (element && element.innerHTML === edit.before) {
      element.innerHTML = cleanHtml(edit.html, doc);
      applied.push(edit.id);
    } else {
      stale.push(edit.id);
    }
  }
  return { applied, stale };
}

/** Read the deck's edits from the director. An empty list when there are none or it cannot be reached. */
export async function fetchEdits() {
  try {
    const response = await fetch("/api/review/edits", { cache: "no-store" });
    if (!response.ok) return [];
    const body = await response.json();
    return Array.isArray(body?.edits) ? body.edits : [];
  } catch {
    return [];
  }
}

/** The edits of one slide, outer elements first, so an inner path is looked up in what the outer left. */
export function editsOf(edits, slide) {
  return edits.filter((edit) => edit.slide === slide).sort((a, b) => a.path.length - b.path.length);
}
