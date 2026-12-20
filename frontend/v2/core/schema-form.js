// Fields generated from /api/v2/settings (the config models' JSON Schema). A block that names
// its config sections gets every setting of those sections it does not draw by hand, so a new
// config option shows up in v2 without an HTML change.

import { number, secret, select, text, toggle } from "./forms.js";
import { state } from "./store.js";

const pretty = (v) => {
  const s = String(v).replace(/_/g, " ");
  return s.charAt(0).toUpperCase() + s.slice(1);
};

/** The settings-index entries of a section (only direct fields of that section). */
export function sectionFields(section) {
  return (state.settings?.fields || []).filter((f) => f.section === section);
}

/** One form field for a settings-index entry. */
export function fieldFor(f) {
  const sub = `@${f.path}`;
  const opts = { advanced: true, hint: f.help || undefined };
  let el;
  if (f.kind === "bool") el = toggle(sub, f.label, opts);
  else if (f.kind === "enum") el = select(sub, f.label, f.options.map((v) => ({ value: v, label: pretty(v) })), opts);
  else if (f.kind === "int" || f.kind === "number") el = number(sub, f.label, { min: f.min, max: f.max, step: f.kind === "int" ? 1 : "any", ...opts });
  else if (f.kind === "secret") el = secret(sub, f.label, opts);
  else el = text(sub, f.label, opts);
  el.classList.add("generated");
  el.dataset.generated = "1";
  return el;
}

/** Paths already drawn in these elements (their .field[data-path] and nested ones). */
export function drawnPaths(elements) {
  const out = new Set();
  for (const el of elements.flat(Infinity)) {
    if (!el || !(el instanceof Element)) continue;
    if (el.dataset?.path) out.add(el.dataset.path);
    for (const f of el.querySelectorAll(".field[data-path]")) out.add(f.dataset.path);
  }
  return out;
}

/** Generated fields for the sections' settings that are not drawn and not skipped. */
export function generatedFields(sections, drawn, skip = []) {
  const skipSet = new Set(skip);
  return sections
    .flatMap(sectionFields)
    .filter((f) => f.form && !drawn.has(f.path) && !skipSet.has(f.path))
    .map(fieldFor);
}
