// Conditional Focusrite Scarlett hardware card (shown only when a Scarlett interface is detected).
// Uses stock ALSA `scarlett2` kernel controls (and optional `scarlett2` CLI / 4th-Gen `fcp-server`).

import { del, get, post } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";

export function mountFocusrite(host) {
  let busy = false;

  async function refresh() {
    let data;
    let snaps = [];
    try {
      data = await get("/api/v2/focusrite/status");
      const snapRes = await get("/api/v2/focusrite/snapshots").catch(() => ({ snapshots: [] }));
      snaps = snapRes?.snapshots || [];
    } catch {
      clear(host);
      return;
    }
    const devs = data?.devices || [];
    if (!devs.length) {
      clear(host);
      return;
    }

    const cards = devs.map((d) => {
      const summary = [
        d.generation,
        d.clock_source ? `Clock: ${d.clock_source}` : "",
        d.sync_status ? `(${d.sync_status})` : "",
      ].filter(Boolean).join(" \u00b7 ");

      const notes = [];
      if (d.msd_mode) {
        notes.push(
          h(
            "p",
            { class: "note warn" },
            "MSD ('Easy Start') mode is active. Disable it via firmware update or the optional ",
            h("strong", {}, "Focusrite Scarlett2 CLI"),
            " in Maintain \u2192 Updates to unlock all audio channels and mixer controls."
          )
        );
      }
      if (d.needs_fcp && !d.fcp_installed) {
        notes.push(
          h(
            "p",
            { class: "note warn" },
            `${d.model} is a large 4th Gen Scarlett. Install `,
            h("strong", {}, "Focusrite 4th Gen FCP"),
            " from Maintain \u2192 Updates for full mixer/routing control."
          )
        );
      }

      const basic = [];
      if (d.clock_choices?.length) {
        const sel = h(
          "select",
          {
            "aria-label": "Focusrite clock source",
            disabled: busy,
          },
          d.clock_choices.map((c) => h("option", { value: c, selected: c === d.clock_source }, c))
        );
        sel.addEventListener("change", async () => {
          busy = true;
          try {
            await post("/api/v2/focusrite/control", {
              card: d.card,
              control: "Clock Source",
              value: sel.value,
            });
            toast(`Clock source set to ${sel.value}`);
          } catch (err) {
            toast(`Could not set clock source: ${err.message}`, "error");
          } finally {
            busy = false;
            refresh();
          }
        });
        basic.push(
          h(
            "div",
            { class: "field" },
            h("span", { class: "field-label" }, "Clock source"),
            sel,
            d.sync_status ? h("p", { class: "muted small" }, `Sync status: ${d.sync_status}`) : null
          )
        );
      }

      const routeBtn = h(
        "button",
        { class: "btn btn-primary", type: "button", disabled: busy },
        "Apply Transparent Hydra Routing"
      );
      routeBtn.addEventListener("click", async () => {
        busy = true;
        routeBtn.disabled = true;
        try {
          const res = await post("/api/v2/focusrite/apply-passthrough", { card: d.card });
          toast(`Applied transparent routing (${res.applied_count || 0} controls)`);
        } catch (err) {
          toast(`Routing failed: ${err.message}`, "error");
        } finally {
          busy = false;
          refresh();
        }
      });

      const refreshBtn = h("button", { class: "btn", type: "button" }, "Refresh");
      refreshBtn.addEventListener("click", refresh);

      basic.push(
        h(
          "div",
          { class: "field" },
          h("div", { class: "buttons" }, routeBtn, refreshBtn),
          h("p", { class: "muted small" }, "Maps physical inputs directly to USB capture and USB playback directly to outputs, with direct monitoring muted so CamillaDSP owns all DSP and routing.")
        )
      );

      // Hardware snapshots (Hydra JSON copy of writable scarlett2/ALSA controls)
      const snapNameInput = h("input", {
        type: "text",
        placeholder: "Snapshot name (e.g. Music 96k)",
        "aria-label": "Snapshot name",
      });
      const saveSnapBtn = h("button", { class: "btn btn-sm", type: "button" }, "Save snapshot");
      saveSnapBtn.addEventListener("click", async () => {
        const name = snapNameInput.value.trim();
        if (!name) return toast("Enter a snapshot name first", "error");
        saveSnapBtn.disabled = true;
        try {
          const res = await post("/api/v2/focusrite/snapshots/save", { card: d.card, name });
          toast(`Saved snapshot '${res.name}' (${res.control_count} controls)`);
          refresh();
        } catch (err) {
          toast(`Save failed: ${err.message}`, "error");
          saveSnapBtn.disabled = false;
        }
      });

      const snapSel = h(
        "select",
        { "aria-label": "Saved Focusrite snapshots", disabled: !snaps.length },
        snaps.length
          ? snaps.map((s) => h("option", { value: s.name }, `${s.name} (${s.control_count} ctrls)`))
          : h("option", { value: "" }, "No snapshots saved")
      );
      const loadSnapBtn = h("button", { class: "btn btn-sm btn-primary", type: "button", disabled: !snaps.length }, "Load");
      loadSnapBtn.addEventListener("click", async () => {
        loadSnapBtn.disabled = true;
        try {
          const res = await post("/api/v2/focusrite/snapshots/load", { card: d.card, name: snapSel.value });
          toast(`Loaded '${res.name}' (${res.applied_count} controls)`);
          refresh();
        } catch (err) {
          toast(`Load failed: ${err.message}`, "error");
          loadSnapBtn.disabled = false;
        }
      });
      const delSnapBtn = h("button", { class: "btn btn-sm btn-danger", type: "button", disabled: !snaps.length }, "Delete");
      delSnapBtn.addEventListener("click", async () => {
        if (!window.confirm(`Delete snapshot '${snapSel.value}'?`)) return;
        try {
          await del(`/api/v2/focusrite/snapshots/${encodeURIComponent(snapSel.value)}`);
          toast(`Deleted '${snapSel.value}'`);
          refresh();
        } catch (err) {
          toast(`Delete failed: ${err.message}`, "error");
        }
      });
      basic.push(
        h(
          "div",
          { class: "field" },
          h("span", { class: "field-label" }, "Hardware snapshots"),
          h("div", { class: "buttons" }, snapNameInput, saveSnapBtn),
          h("div", { class: "buttons", style: "margin-top:6px" }, snapSel, loadSnapBtn, delSnapBtn)
        )
      );

      const advFields = (d.controls || []).map((ctrl) => {
        let inputEl;
        if (ctrl.type === "ENUMERATED" && ctrl.choices?.length) {
          inputEl = h(
            "select",
            { "aria-label": ctrl.name },
            ctrl.choices.map((c) => h("option", { value: c, selected: c === ctrl.value }, c))
          );
          inputEl.addEventListener("change", async () => {
            try {
              await post("/api/v2/focusrite/control", { card: d.card, control: ctrl.name, value: inputEl.value });
              toast(`${ctrl.name} set to ${inputEl.value}`);
            } catch (err) {
              toast(`Failed: ${err.message}`, "error");
            }
          });
        } else {
          const checked = String(ctrl.value).toLowerCase() === "on" || String(ctrl.value) === "1";
          inputEl = h("input", { type: "checkbox", checked });
          inputEl.addEventListener("change", async () => {
            try {
              await post("/api/v2/focusrite/control", { card: d.card, control: ctrl.name, value: inputEl.checked ? "on" : "off" });
              toast(`${ctrl.name}: ${inputEl.checked ? "on" : "off"}`);
            } catch (err) {
              toast(`Failed: ${err.message}`, "error");
            }
          });
        }
        return h("div", { class: "field" }, h("span", { class: "field-label" }, ctrl.name), inputEl);
      });

      const body = h("div", { class: "block-body" }, ...notes, h("div", { class: "fields" }, ...basic));
      if (advFields.length) {
        body.append(
          h(
            "details",
            { class: "advanced", dataset: { block: `focusrite-${d.card}` } },
            h("summary", {}, "Advanced input controls (48V / Air / Pad / Line-Inst)"),
            h("div", { class: "fields" }, ...advFields)
          )
        );
      }

      return h(
        "section",
        { class: "block", id: `block-focusrite-${d.card}` },
        h("header", {}, h("h3", {}, `Focusrite ${d.model}`), h("span", { class: "summary" }, summary)),
        body
      );
    });

    clear(host, ...cards);
  }

  refresh();
  return refresh;
}
