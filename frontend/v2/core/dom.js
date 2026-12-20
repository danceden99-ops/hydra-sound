// Tiny element builder: h("div", {class: "x", onclick: fn}, child, "text", [more]).

export function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [key, val] of Object.entries(attrs || {})) {
    if (val === undefined || val === null || val === false) continue;
    if (key.startsWith("on") && typeof val === "function") {
      el.addEventListener(key.slice(2).toLowerCase(), val);
    } else if (key === "class") {
      el.className = val;
    } else if (key === "dataset") {
      Object.assign(el.dataset, val);
    } else if (key === "value" || key === "checked" || key === "disabled" || key === "selected") {
      el[key] = val;
    } else {
      el.setAttribute(key, val === true ? "" : String(val));
    }
  }
  append(el, children);
  return el;
}

function append(el, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
}

export function clear(el, ...children) {
  el.replaceChildren();
  append(el, children);
  return el;
}

export function toast(message, kind = "info") {
  let host = document.getElementById("toasts");
  if (!host) {
    host = h("div", { id: "toasts", "aria-live": "polite" });
    document.body.append(host);
  }
  const t = h("div", { class: `toast toast-${kind}` }, message);
  host.append(t);
  setTimeout(() => t.remove(), kind === "error" ? 8000 : 3500);
}
