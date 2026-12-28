// The small status box of a recording interface (Scarlett 16i16, 6i6, ...). Hydra sets such an
// interface up itself, so the box only says "Ready" or what is wrong. The full Focusrite panel
// (routing, mixer, strips) is behind the Expert switch.

import { get, post, put } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";
import { mountFocusrite } from "./focusrite.js";

/** What was put back, levels changed at the unit, and the buttons for the remembered levels. */
export function watchRows(w, levels) {
  const button = (action, text) => h("button", { class: "btn btn-sm", type: "button", onclick: (e) => levels(e.target, action) }, text);
  return [
    w.problems?.length ? h("ul", { class: "note warn" }, w.problems.map((p) => h("li", {}, p))) : null,
    w.restores ? h("p", { class: "muted small" }, `Settings put back ${w.restores} time(s) since Hydra started, last ${w.last_restore}. The log says which.`) : null,
    h(
      "p",
      { class: "muted small", "data-levels": "" },
      w.levels ? `Saved levels: ${w.levels}. Hydra puts them back when the unit has lost its settings, and when it or Hydra has restarted.` : "Levels are not saved yet. Once they are right, press Save levels: Hydra puts them back if the unit forgets them."
    ),
    w.notes?.length ? h("ul", { class: "note warn", "data-level-notes": "" }, w.notes.map((n) => h("li", {}, `${n}. Changed at the unit?`))) : null,
    h("div", { class: "btnrow" }, button("remember", "Save levels"), w.notes?.length ? button("put_back", "Put saved levels back") : null, w.levels ? button("forget", "Delete saved levels") : null),
  ];
}

const KEY = "hydra-interface-expert";
const expertOn = () => {
  try {
    return localStorage.getItem(KEY) === "1";
  } catch {
    return false;
  }
};

export function mountInterfaces(host) {
  const boxes = h("div", { class: "blocks", id: "interface-boxes" });
  const expertHost = h("div", { class: "blocks", id: "focusrite-panel" });
  clear(host, boxes, expertHost);
  let last = "";
  let panel = null;

  function showPanel(on) {
    try {
      localStorage.setItem(KEY, on ? "1" : "0");
    } catch {
      /* private window: only for this visit */
    }
    if (on) panel = panel || mountFocusrite(expertHost);
    else {
      panel = null;
      clear(expertHost);
    }
  }

  async function act(btn, path, device_id, done) {
    btn.disabled = true;
    try {
      await post(path, { device_id });
      toast(done);
    } catch (err) {
      toast(err.message, "error");
    }
    last = "";
    await refresh();
  }

  function watchPart(i) {
    if (!i.watch) return [];
    const auto = h("input", { type: "checkbox", id: "interface-auto", checked: i.watch.auto_restore });
    const send = async (btn, call, done) => {
      btn.disabled = true;
      try {
        await call();
        if (done) toast(done);
      } catch (err) {
        toast(err.message, "error");
      }
      last = "";
      await refresh();
    };
    auto.addEventListener("change", () => send(auto, () => put("/api/v2/interfaces/watch", { auto_restore: auto.checked })));
    const check = h("button", { class: "btn btn-sm", type: "button", id: "interface-check" }, "Check now");
    check.addEventListener("click", () => send(check, () => post("/api/v2/interfaces/check", {}), "Checked"));
    return [
      h("div", {}, h("label", { class: "small" }, auto, " Put wrong settings back by itself (a short silence while it does). Checked every minute and before the first sound.")),
      ...watchRows(i.watch, (btn, action) => send(btn, () => post("/api/v2/interfaces/levels", { action }), { remember: "Levels saved", put_back: "Levels put back", forget: "Saved levels deleted" }[action])),
      h("div", { class: "btnrow" }, check),
    ];
  }

  function box(i) {
    const fix = h("button", { class: "btn btn-primary", type: "button", dataset: { setUp: i.id } }, "Set up for Hydra");
    const direct = i.problems.some((p) => p.includes("plays an input directly"));
    const sure = () => !direct || window.confirm(`Some outputs of the ${i.name} play an input directly, without Hydra. After this they play only what Hydra sends.\n\nContinue?`);
    fix.addEventListener("click", () => sure() && act(fix, "/api/v2/interfaces/set-up", i.device_id, `${i.name} is set up`));
    const undo = h("button", { class: "btn", type: "button" }, "Undo Hydra's setup");
    undo.addEventListener("click", () => act(undo, "/api/v2/interfaces/undo", i.device_id, "The interface's old settings are back"));
    const expert = h("input", { type: "checkbox", id: `expert-${i.id}`, onchange: (e) => showPanel(e.target.checked) });
    expert.checked = expertOn();
    return h(
      "section",
      { class: "block", id: `block-interface-${i.id}` },
      h("header", {}, h("h3", {}, i.name), h("span", { class: `summary ${i.ready ? "ok" : "warn"}` }, i.ready ? "Ready" : "Needs attention")),
      h(
        "div",
        { class: "block-body" },
        i.ready
          ? h("p", { class: "muted small" }, "Every jack is connected straight to Hydra. There is nothing to set here.")
          : h("ul", { class: "small", id: `problems-${i.id}` }, i.problems.map((p) => h("li", {}, p))),
        ...watchPart(i),
        h("div", { class: "btnrow" }, i.can_set_up ? fix : null, i.can_undo ? undo : null),
        h("details", { class: "advanced" }, h("summary", {}, "Expert"), h("label", { class: "small" }, expert, " Show the interface's own routing and mixer. For troubleshooting only: sound sent through that mixer skips Hydra's volume and crossover.", i.watch?.auto_restore ? " Hydra puts the sources of the outputs it uses back within a minute." : ""))
      )
    );
  }

  async function refresh() {
    let rows;
    try {
      rows = (await get("/api/v2/interfaces")).interfaces || [];
    } catch {
      return;
    }
    const now = JSON.stringify(rows);
    if (now === last) return;
    last = now;
    clear(boxes, rows.map(box));
    if (rows.length && expertOn() && !panel) showPanel(true);
    if (!rows.length) clear(expertHost);
  }

  refresh();
  return refresh;
}
