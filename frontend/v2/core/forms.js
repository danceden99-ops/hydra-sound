// Field and block builders. Every field reads value(path) and writes setValue(path, ...),
// so edits land in the pending list (Apply bar) and nothing is saved until Apply.

import { h } from "./dom.js";
import { BUS_PREFIX, isPending, savedValue, setValue, value } from "./pending.js";
import { drawnPaths, generatedFields } from "./schema-form.js";

export const P = (sub) => BUS_PREFIX + sub;
/** "volume.mode" is a Bus 1 field; "@renderers.spotify.enabled" is a path from the config root. */
export const pathOf = (sub) => (sub.startsWith("@") ? sub.slice(1) : BUS_PREFIX + sub);

function wrap(path, label, control, { hint, advanced } = {}) {
  return h(
    "label",
    { class: `field${isPending(path) ? " is-pending" : ""}${advanced ? " adv" : ""}`, dataset: { path } },
    h("span", { class: "field-label" }, label, hint ? help(hint) : null),
    control
  );
}

export function help(text) {
  return h("details", { class: "hint", onclick: (e) => e.stopPropagation() }, h("summary", { "aria-label": "Help" }, "?"), h("p", {}, text));
}

export function toggle(sub, label, opts = {}) {
  const path = pathOf(sub);
  const input = h("input", {
    type: "checkbox",
    checked: Boolean(value(path)),
    disabled: opts.disabled,
    onchange: (e) => setValue(path, e.target.checked),
  });
  return wrap(path, label, h("span", { class: "switch" }, input, h("span", { class: "slider" })), opts);
}

export function select(sub, label, options, opts = {}) {
  const path = pathOf(sub);
  const current = value(path);
  const sel = h(
    "select",
    {
      disabled: opts.disabled,
      onchange: (e) => {
        const raw = e.target.value;
        const match = options.find((o) => String(o.value ?? "") === raw);
        setValue(path, match ? match.value : raw);
        if (opts.onChange) opts.onChange(match ? match.value : raw);
      },
    },
    options.map((o) => h("option", { value: o.value ?? "", selected: String(o.value ?? "") === String(current ?? ""), disabled: o.disabled }, o.label))
  );
  return wrap(path, label, sel, opts);
}

export function number(sub, label, { min, max, step = 1, unit = "", ...opts } = {}) {
  const path = pathOf(sub);
  const input = h("input", {
    type: "number",
    min,
    max,
    step,
    value: value(path),
    disabled: opts.disabled,
    onchange: (e) => {
      let n = Number(e.target.value);
      if (Number.isNaN(n)) n = value(path);
      if (min !== undefined) n = Math.max(min, n);
      if (max !== undefined) n = Math.min(max, n);
      setValue(path, n);
    },
  });
  return wrap(path, label, h("span", { class: "with-unit" }, input, unit ? h("span", { class: "unit" }, unit) : null), opts);
}

export function text(sub, label, opts = {}) {
  const path = pathOf(sub);
  const input = h("input", { type: "text", value: value(path) ?? "", disabled: opts.disabled, onchange: (e) => setValue(path, e.target.value) });
  return wrap(path, label, input, opts);
}

export function textarea(sub, label, opts = {}) {
  const path = pathOf(sub);
  const input = h("textarea", { rows: opts.rows || 6, spellcheck: "false", disabled: opts.disabled, onchange: (e) => setValue(path, e.target.value) });
  input.value = value(path) ?? "";
  return wrap(path, label, input, opts);
}

const MASK = "********";

/** A secret (password or token). The saved value is never shown; typing replaces it, empty keeps it. */
export function secret(sub, label, opts = {}) {
  const path = pathOf(sub);
  const isSet = savedValue(path) === MASK || Boolean(savedValue(path));
  const pending = isPending(path);
  const input = h("input", {
    type: "password",
    autocomplete: "new-password",
    placeholder: isSet ? "saved \u2014 type to replace" : "not set",
    disabled: opts.disabled,
    onchange: (e) => setValue(path, e.target.value === "" ? savedValue(path) : e.target.value),
  });
  if (pending) input.value = value(path) === MASK ? "" : value(path);
  return wrap(path, label, input, opts);
}

/** A read-only line inside a field grid. */
export function info(label, content, opts = {}) {
  return h("div", { class: "field info", dataset: { info: opts.id || "" } }, h("span", { class: "field-label" }, label), h("span", { class: "info-value" }, content));
}

/**
 * A settings block with a one-line summary, Basic fields and an Advanced toggle.
 * `sections` (config paths, e.g. ["renderers.slimproto"]) adds a generated field for every
 * setting of those sections the block does not draw; `skip` lists paths the block draws only in
 * some states (e.g. the password while sign-in is zeroconf), so they are not generated either.
 */
export function block({ id, title, summary, basic, advanced = [], notes = [], sections = [], skip = [] }) {
  if (sections.length) {
    const drawn = drawnPaths([basic, advanced]);
    const extra = generatedFields(sections, drawn, skip);
    if (extra.length) advanced = [...advanced, ...extra];
  }
  const body = h("div", { class: "block-body" }, notes, h("div", { class: "fields" }, basic));
  if (advanced.length) {
    body.append(h("details", { class: "advanced", dataset: { block: id } }, h("summary", {}, "Advanced"), h("div", { class: "fields" }, advanced)));
  }
  return h("section", { class: "block", id: `block-${id}` }, h("header", {}, h("h3", {}, title), h("span", { class: "summary" }, summary)), body);
}
