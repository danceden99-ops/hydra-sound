// Conditional Focusrite Scarlett hardware card (shown only when a Scarlett interface is detected).
// Uses stock ALSA `scarlett2` kernel controls (and optional `scarlett2` CLI / 4th-Gen `fcp-server`).

import { get, post } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";

export function mountFocusrite(host) {
  let busy = false;

  async function refresh() {
    let data;
    try {
      data = await get("/api/v2/focusrite/status");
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
