// The small status box of a recording interface (Scarlett 16i16, 6i6, ...). Hydra sets such an
// interface up itself, so the box only says "Ready" or what is wrong. The full Focusrite panel
// (routing, mixer, strips) is behind the Expert switch.

import { get, post } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";
import { mountFocusrite } from "./focusrite.js";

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
        h("div", { class: "btnrow" }, i.can_set_up ? fix : null, i.can_undo ? undo : null),
        h("details", { class: "advanced" }, h("summary", {}, "Expert"), h("label", { class: "small" }, expert, " Show the interface's own routing and mixer. For troubleshooting only: sound sent through that mixer skips Hydra's volume and crossover."))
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
