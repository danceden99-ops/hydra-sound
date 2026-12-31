// Settings search (Ctrl-K / Cmd-K, or "/" when not typing): pages and every setting in
// /api/v2/settings. Choosing a setting opens its page and highlights the field.

import { clear, h } from "./dom.js";
import { state } from "./store.js";

/** Score how well an entry matches the query words (0 = no match). Pure, for tests. */
export function score(entry, words) {
  const label = entry.label.toLowerCase();
  const hay = `${label} ${(entry.group || "").toLowerCase()} ${(entry.mode || "").toLowerCase()} ${(entry.path || "").replace(/[._]/g, " ")} ${(entry.help || "").toLowerCase()}`;
  let s = 0;
  for (const w of words) {
    if (!hay.includes(w)) return 0;
    if (label.startsWith(w)) s += 6;
    else if (new RegExp(`\\b${w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`).test(label)) s += 4;
    else if (label.includes(w)) s += 3;
    else s += 1;
  }
  return s + (entry.type === "page" ? 2 : 0);
}

export function search(query, limit = 12) {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return [];
  const idx = state.settings || { fields: [], pages: [] };
  const pageLabel = Object.fromEntries(idx.pages.map((p) => [p.id, p.label]));
  const entries = [
    ...idx.pages.map((p) => ({ type: "page", label: p.label, group: p.mode, page: p.id })),
    ...(idx.panels || []).map((p) => ({ type: "panel", label: p.label, group: pageLabel[p.page], page: p.page, path: `panel:${p.label}`, help: p.keywords })),
    ...idx.fields.map((f) => ({ type: "setting", label: f.label, group: f.group, page: f.page, path: f.path, help: f.help, mode: pageLabel[f.page] })),
  ];
  return entries
    .map((e) => [score(e, words), e])
    .filter(([s]) => s > 0)
    .sort((a, b) => b[0] - a[0] || a[1].label.localeCompare(b[1].label))
    .slice(0, limit)
    .map(([, e]) => e);
}

export function hrefFor(e) {
  return e.type === "page" ? `#/${e.page}` : `#/${e.page}?focus=${encodeURIComponent(e.path)}`;
}

export function mountSearch(button) {
  const input = h("input", { type: "search", id: "search-input", placeholder: "Search settings and pages\u2026", autocomplete: "off", "aria-label": "Search settings", "aria-controls": "search-results" });
  const list = h("ul", { id: "search-results", role: "listbox" });
  const dialog = h("div", { class: "search-overlay", id: "search", hidden: true, role: "dialog", "aria-modal": "true", "aria-label": "Settings search" }, h("div", { class: "search-box" }, input, list, h("p", { class: "muted small" }, "\u2191 \u2193 to choose, Enter to open, Esc to close")));
  document.body.append(dialog);
  let results = [];
  let sel = 0;

  function paint() {
    clear(
      list,
      results.length
        ? results.map((e, i) =>
            h(
              "li",
              { role: "option", "aria-selected": String(i === sel), class: i === sel ? "sel" : "", dataset: { href: hrefFor(e) }, onmousedown: (ev) => { ev.preventDefault(); go(e); } },
              h("strong", {}, e.label),
              h("small", { class: "muted" }, e.type === "page" ? ` \u2014 page in ${e.group}` : e.type === "panel" ? ` \u2014 on ${e.group}` : ` \u2014 ${e.group}${e.mode ? `, ${e.mode}` : ""}`)
            )
          )
        : input.value.trim()
          ? h("li", { class: "muted" }, "Nothing found.")
          : null
    );
  }
  function open() {
    dialog.hidden = false;
    input.value = "";
    results = [];
    sel = 0;
    paint();
    input.focus();
  }
  function close() {
    dialog.hidden = true;
  }
  function go(e) {
    close();
    location.hash = hrefFor(e);
  }
  input.addEventListener("input", () => {
    results = search(input.value);
    sel = 0;
    paint();
  });
  input.addEventListener("keydown", (ev) => {
    if (ev.key === "ArrowDown") { sel = Math.min(sel + 1, results.length - 1); paint(); ev.preventDefault(); }
    else if (ev.key === "ArrowUp") { sel = Math.max(sel - 1, 0); paint(); ev.preventDefault(); }
    else if (ev.key === "Enter" && results[sel]) go(results[sel]);
    else if (ev.key === "Escape") close();
  });
  dialog.addEventListener("mousedown", (ev) => { if (ev.target === dialog) close(); });
  document.addEventListener("keydown", (ev) => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName || "") || document.activeElement?.isContentEditable;
    if ((ev.key === "k" || ev.key === "K") && (ev.ctrlKey || ev.metaKey)) { ev.preventDefault(); dialog.hidden ? open() : close(); }
    else if (ev.key === "/" && !typing && dialog.hidden) { ev.preventDefault(); open(); }
  });
  button.addEventListener("click", open);
}

/** After a page renders: scroll to the field for `path`, open its Advanced section, flash it. */
export async function focusField(path, root, { wait = 1500 } = {}) {
  let el = null;
  if (path.startsWith("panel:")) return focusPanel(path.slice(6), root, wait);
  // "bus:bus2" is an output's whole panel (from the Audio Path picture).
  const target = path.startsWith("bus:") ? `[data-bus="${CSS.escape(path.slice(4))}"]` : `.field[data-path="${CSS.escape(path)}"]`;
  for (let i = 0; i <= wait / 100 && !el; i++) {
    el = root.querySelector(target);
    if (!el) await new Promise((r) => setTimeout(r, 100));
  }
  if (!el) return false;
  const mark = (node) => {
    const details = node.closest("details");
    if (details) details.open = true;
    node.scrollIntoView({ block: path.startsWith("bus:") ? "start" : "center", behavior: "instant" in document.documentElement.style ? "instant" : "auto" });
    node.classList.add("flash");
  };
  mark(el);
  // A panel can draw itself again when slower data arrives, which replaces the marked element.
  let marked = el;
  const again = setInterval(() => {
    const now = root.querySelector(target);
    if (now && now !== marked) mark((marked = now));
  }, 100);
  setTimeout(() => {
    clearInterval(again);
    marked.classList.remove("flash");
  }, 2500);
  el.querySelector("input, select, textarea")?.focus({ preventScroll: true });
  return true;
}

/** The same for a whole panel, found by the start of its heading. */
async function focusPanel(title, root, wait) {
  const find = () => [...root.querySelectorAll("h3, h4")].find((n) => n.textContent.trim().startsWith(title));
  let head = null;
  for (let i = 0; i <= wait / 100 && !head; i++) {
    head = find();
    if (!head) await new Promise((r) => setTimeout(r, 100));
  }
  if (!head) return false;
  const block = head.closest(".block, section, details") || head;
  const details = head.closest("details");
  if (details) details.open = true;
  block.scrollIntoView({ block: "start" });
  block.classList.add("flash");
  setTimeout(() => block.classList.remove("flash"), 2500);
  return true;
}
