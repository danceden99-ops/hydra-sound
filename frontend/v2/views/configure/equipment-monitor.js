// Equipment-room monitor: this box watches a Scarlett 16i16 that works on its own next to it.

import { get, post, put } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";
import { watchRows } from "./interface-box.js";

const WIRING = "AV receiver front left and right to inputs 1 and 2, its subwoofer output to input 3, subwoofer amplifier to line outputs 3 and 4, and an optical cable each way to the Master.";

export function mountMonitor(host) {
  let last = "";

  async function save(next) {
    try {
      draw(await put("/api/v2/equipment", next), true);
    } catch (err) {
      toast(err.message, "error");
      await refresh(true);
    }
  }

  function draw(data, force) {
    const now = JSON.stringify(data);
    if (!force && now === last) return;
    last = now;
    const cfg = data.config;
    const st = data.status;
    const enabled = h("input", { type: "checkbox", id: "monitor-enabled", checked: cfg.enabled });
    enabled.addEventListener("change", () => {
      const sure = !enabled.checked || window.confirm(`Hydra will change the routing of the 16i16 connected to this box. Wiring:\n\n${WIRING}\n\nStart with the subwoofer amplifier turned down. Continue?`);
      if (sure) save({ ...cfg, enabled: enabled.checked });
      else enabled.checked = false;
    });
    const fix = h("input", { type: "checkbox", id: "monitor-fix", checked: cfg.auto_restore });
    fix.addEventListener("change", () => save({ ...cfg, auto_restore: fix.checked }));
    const rate = h("select", { id: "monitor-rate", "aria-label": "Master's sample rate" }, [44100, 48000, 88200, 96000].map((r) => h("option", { value: r }, `${r / 1000} kHz`)));
    rate.value = cfg.sample_rate;
    rate.addEventListener("change", () => save({ ...cfg, sample_rate: Number(rate.value) }));
    const copy = h("input", { type: "checkbox", id: "monitor-copy", checked: cfg.copy_to_1_2 });
    copy.addEventListener("change", () => {
      const sure = !copy.checked || window.confirm("Outputs 1 and 2 will play what outputs 3 and 4 play, in movie mode only. The front Output knob changes their level. Start with the amplifier on outputs 1 and 2 turned down. Continue?");
      if (sure) save({ ...cfg, copy_to_1_2: copy.checked });
      else copy.checked = false;
    });
    const again = h("button", { class: "btn", type: "button", id: "monitor-check" }, "Check now");
    again.addEventListener("click", async () => {
      try {
        draw(await post("/api/v2/equipment/check", {}), true);
      } catch (err) {
        toast(err.message, "error");
      }
    });
    const levels = async (btn, action) => {
      btn.disabled = true;
      try {
        draw(await post("/api/v2/equipment/levels", { action }), true);
      } catch (err) {
        toast(err.message, "error");
        await refresh(true);
      }
    };
    const summary = !cfg.enabled ? "Off" : st?.ok ? "Ready" : st?.ok === false ? "Needs attention" : "Checking";
    clear(
      host,
      h(
        "section",
        { class: "block", id: "block-monitor" },
        h("header", {}, h("h3", {}, "Equipment-room 16i16 monitor"), h("span", { class: `summary ${st?.ok ? "ok" : cfg.enabled ? "warn" : ""}` }, summary)),
        h(
          "div",
          { class: "block-body" },
          h("p", { class: "muted small" }, "For a second Hydra box with a 16i16 that passes sound to and from the Master over ADAT. It checks the unit, puts its settings back if it forgot them, and reports to the Master."),
          h("p", { class: "muted small" }, `Wiring: ${WIRING}`),
          h("div", {}, h("label", { class: "small" }, enabled, " Monitor the 16i16 on this box")),
          cfg.enabled ? h("div", {}, h("label", { class: "small" }, fix, " Put wrong settings back (outputs are off while it does)")) : null,
          cfg.enabled ? h("div", {}, h("label", { class: "small" }, "Master's sample rate ", rate)) : null,
          cfg.enabled ? h("div", {}, h("label", { class: "small" }, copy, " Outputs 1 and 2 copy outputs 3 and 4 in movie mode (bass shakers); silent for music")) : null,
          cfg.enabled && cfg.copy_to_1_2 && st ? h("p", { class: "muted small", id: "monitor-mode" }, st.movie ? "The Master is in movie mode: outputs 1 and 2 play." : "The Master is not in movie mode: outputs 1 and 2 are off.") : null,
          ...(cfg.enabled && st ? watchRows(st, levels) : []),
          cfg.enabled ? h("div", { class: "btnrow" }, again) : null
        )
      )
    );
  }

  async function refresh(force) {
    try {
      draw(await get("/api/v2/equipment"), force);
    } catch {
      clear(host);
    }
  }

  refresh(true);
  const timer = setInterval(() => refresh(false), 10000);
  return () => clearInterval(timer);
}
