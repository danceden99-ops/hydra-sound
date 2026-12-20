// Field and block builders. Every field reads value(path) and writes setValue(path, ...),
// so edits land in the pending list (Apply bar) and nothing is saved until Apply.

import { h } from "./dom.js";
import { BUS_PREFIX, isPending, setValue, value } from "./pending.js";

export const P = (sub) => BUS_PREFIX + sub;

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
  const path = P(sub);
  const input = h("input", {
    type: "checkbox",
    checked: Boolean(value(path)),
    disabled: opts.disabled,
    onchange: (e) => setValue(path, e.target.checked),
  });
  return wrap(path, label, h("span", { class: "switch" }, input, h("span", { class: "slider" })), opts);
}

export function select(sub, label, options, opts = {}) {
  const path = P(sub);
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
  const path = P(sub);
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
  const path = P(sub);
  const input = h("input", { type: "text", value: value(path) ?? "", disabled: opts.disabled, onchange: (e) => setValue(path, e.target.value) });
  return wrap(path, label, input, opts);
}

/** A settings block with a one-line summary, Basic fields and an Advanced toggle. */
export function block({ id, title, summary, basic, advanced = [], notes = [] }) {
  const body = h("div", { class: "block-body" }, notes, h("div", { class: "fields" }, basic));
  if (advanced.length) {
    body.append(h("details", { class: "advanced", dataset: { block: id } }, h("summary", {}, "Advanced"), h("div", { class: "fields" }, advanced)));
  }
  return h("section", { class: "block", id: `block-${id}` }, h("header", {}, h("h3", {}, title), h("span", { class: "summary" }, summary)), body);
}
