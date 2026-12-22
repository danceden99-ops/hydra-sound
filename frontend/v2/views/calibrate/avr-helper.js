// Read-only AVR Calibration Helper (Yamaha RX-A/RX-V, Denon/Marantz).
// Optional alternative to REW timing sweeps for hybrid AVR + Hydra Sound 5.1.4 setups.
// STRICTLY READ-ONLY: never writes any setting to the receiver.

import { get, post } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";

export function mountAvrHelper(host) {
  let avr = { brand: "yamaha", ip: "", pattern: "Pattern_2", baseline: null, last_read: null };
  let estimatedFrontMs = null;
  let lastResult = null;
  let lastError = "";
  let busy = false;

  async function load() {
    try {
      const [res, delays] = await Promise.all([
        get("/api/v2/avr/config"),
        get("/api/v2/calibration/delays").catch(() => null),
      ]);
      if (res?.avr) avr = res.avr;
      if (delays?.front && Number.isFinite(delays.front.total_ms)) {
        estimatedFrontMs = delays.front.total_ms;
      }
    } catch {
      // ignore initial error
    }
    render();
  }

  async function doRead(saveBaseline) {
    const ip = host.querySelector("#avr-ip")?.value?.trim() || "";
    const brand = host.querySelector("#avr-brand")?.value || "yamaha";
    const pattern = host.querySelector("#avr-pattern")?.value || "Pattern_2";
    if (!ip) return toast("Enter your AVR IP address first.", "error");
    busy = true;
    lastError = "";
    render();
    try {
      const res = await post("/api/v2/avr/read", { brand, ip, pattern, save_baseline: saveBaseline });
      avr = res.avr;
      const n = Object.keys(res.snapshot?.distances_ft || {}).length;
      toast(
        saveBaseline
          ? `Saved AVR baseline (${n} ch, lip-sync ${res.snapshot?.lipsync_ms ?? "?"} ms)`
          : `Read AVR (${n} ch, lip-sync ${res.snapshot?.lipsync_ms ?? "?"} ms)`
      );
      if (avr.baseline && avr.last_read) {
        await runCompare(null);
      }
    } catch (err) {
      lastError = err.message || String(err);
      toast("Could not read AVR — see details in AVR calibration helper.", "error");
    } finally {
      busy = false;
      render();
    }
  }

  async function runCompare(manualMs) {
    try {
      const payload = {};
      if (manualMs !== null && manualMs !== "" && Number.isFinite(Number(manualMs))) {
        payload.manual_hydra_ms = Number(manualMs);
      }
      lastResult = await post("/api/v2/avr/compare", payload);
      render();
    } catch (err) {
      toast(`Could not calculate: ${err.message}`, "error");
    }
  }

  function renderTable() {
    if (!lastResult) return null;
    const r = lastResult;
    const warnEls = (r.warnings || []).map((w) => h("p", { class: "note warn", style: "margin:6px 0;" }, w));

    const summaryLine = [
      r.pattern ? `Using ${r.pattern}` : null,
      r.active_pattern ? `(AVR active: ${r.active_pattern})` : null,
      r.measured_delta_ms !== null
        ? `Measured Hydra delay (YPAO/Audyssey \u0394): ${r.measured_delta_ms} ms`
        : null,
      `Using \u0394T_hydra = ${r.hydra_delay_ms} ms (${r.hydra_delay_ft} ft)`,
      r.suggested_lipsync_ms !== null
        ? `Lip Sync: ${r.baseline_lipsync_ms} ms (${r.baseline_lipsync_mode || "unknown"}) \u2192 ${r.suggested_lipsync_ms} ms (Manual)`
        : null,
    ].filter(Boolean).join(" \u00b7 ");

    const header = h(
      "tr",
      {},
      h("th", { style: "text-align:left;padding:6px 8px;border-bottom:1px solid #30363d;" }, "Channel"),
      h("th", { style: "text-align:right;padding:6px 8px;border-bottom:1px solid #30363d;" }, "Before (ft)"),
      h("th", { style: "text-align:right;padding:6px 8px;border-bottom:1px solid #30363d;" }, "After Sweep (ft)"),
      h("th", { style: "text-align:right;padding:6px 8px;border-bottom:1px solid #30363d;" }, "Room \u0394 vs Front"),
      h("th", { style: "text-align:right;padding:6px 8px;border-bottom:1px solid #30363d;" }, "Suggested New (ft)"),
      h("th", { style: "text-align:right;padding:6px 8px;border-bottom:1px solid #30363d;" }, "Margin vs 1.0 ft")
    );

    const rows = (r.rows || []).map((row) =>
      h(
        "tr",
        { style: row.clipped ? "background:rgba(239,68,68,0.14);" : "" },
        h("td", { style: "padding:5px 8px;border-bottom:1px solid #21262d;font-weight:600;" }, row.channel),
        h("td", { style: "padding:5px 8px;border-bottom:1px solid #21262d;text-align:right;font-family:monospace;" }, row.before_ft.toFixed(1)),
        h("td", { style: "padding:5px 8px;border-bottom:1px solid #21262d;text-align:right;font-family:monospace;color:#9ca3af;" }, row.after_raw_ft !== null ? row.after_raw_ft.toFixed(1) : "\u2014"),
        h("td", { style: "padding:5px 8px;border-bottom:1px solid #21262d;text-align:right;font-family:monospace;color:#9ca3af;" }, `${row.room_delta_vs_front_ft.toFixed(1)} ft`),
        h("td", { style: "padding:5px 8px;border-bottom:1px solid #21262d;text-align:right;font-family:monospace;color:#60a5fa;font-weight:700;" }, row.suggested_ft.toFixed(1)),
        h("td", { style: `padding:5px 8px;border-bottom:1px solid #21262d;text-align:right;font-family:monospace;color:${row.clipped ? "#f87171" : "#4ade80"};` }, row.clipped ? "CLIPPED" : `+${row.margin_ft.toFixed(1)} ft`)
      )
    );

    const lipRow = r.suggested_lipsync_ms !== null
      ? h(
          "tr",
          { style: "background:rgba(56,189,248,0.08);" },
          h("td", { style: "padding:6px 8px;font-weight:700;" }, "Lip Sync"),
          h("td", { style: "padding:6px 8px;text-align:right;font-family:monospace;" }, `${r.baseline_lipsync_ms} ms (${r.baseline_lipsync_mode || ""})`),
          h("td", { style: "padding:6px 8px;text-align:right;color:#9ca3af;" }, "\u2014"),
          h("td", { style: "padding:6px 8px;text-align:right;color:#9ca3af;" }, `max(0, ${r.baseline_lipsync_ms} \u2212 ${r.hydra_delay_ms})`),
          h("td", { style: "padding:6px 8px;text-align:right;font-family:monospace;color:#60a5fa;font-weight:700;" }, `${r.suggested_lipsync_ms} ms`),
          h("td", { style: "padding:6px 8px;text-align:right;color:#fbbf24;font-size:11px;" }, "Set Mode = Manual")
        )
      : null;

    return h(
      "div",
      { style: "margin-top:12px;" },
      h("p", { class: "small", style: "margin:4px 0 8px;color:#cbd5e1;" }, summaryLine),
      ...warnEls,
      h(
        "div",
        { style: "overflow-x:auto;border:1px solid #30363d;border-radius:8px;background:#0e1116;" },
        h("table", { style: "border-collapse:collapse;width:100%;font-size:12px;" }, h("thead", {}, header), h("tbody", {}, ...rows, lipRow))
      ),
      h("p", { class: "muted small", style: "margin-top:6px;" }, "Enter the Suggested New values manually in your AVR setup menu. Hydra Sound never writes to your receiver.")
    );
  }

  function render() {
    const brandSel = h(
      "select",
      { id: "avr-brand", "aria-label": "AVR brand", disabled: busy },
      [
        ["yamaha", "Yamaha (RX-A / RX-V)"],
        ["denon_marantz", "Denon / Marantz"],
      ].map(([v, l]) => h("option", { value: v, selected: v === avr.brand }, l))
    );
    const ipInput = h("input", {
      type: "text",
      id: "avr-ip",
      value: avr.ip || "",
      placeholder: "e.g. 192.168.121.199",
      disabled: busy,
    });
    const patSel = h(
      "select",
      { id: "avr-pattern", "aria-label": "Yamaha speaker pattern", disabled: busy || avr.brand !== "yamaha" },
      [
        ["Pattern_2", "Pattern 2"],
        ["Pattern_1", "Pattern 1"],
      ].map(([v, l]) => h("option", { value: v, selected: v === avr.pattern }, l))
    );
    brandSel.addEventListener("change", () => {
      patSel.disabled = brandSel.value !== "yamaha";
    });

    const manualInput = h("input", {
      type: "number",
      id: "avr-manual-ms",
      step: "0.5",
      min: "0",
      max: "500",
      placeholder: estimatedFrontMs !== null ? `est. ${estimatedFrontMs.toFixed(1)}` : "e.g. 35",
      title: estimatedFrontMs !== null ? `Estimated from current profile: ~${estimatedFrontMs.toFixed(1)} ms` : "",
      style: "width:100px;",
    });

    const baseBtn = h("button", { class: "btn btn-primary", type: "button", disabled: busy, onclick: () => doRead(true) }, "1. Read & save baseline (before Hydra)");
    const afterBtn = h("button", { class: "btn", type: "button", disabled: busy || !avr.baseline, onclick: () => doRead(false) }, "2. Read after sweep & compare");
    const previewBtn = h("button", { class: "btn", type: "button", disabled: busy || !avr.baseline, onclick: () => runCompare(manualInput.value) }, "Calculate table");

    const basePat = avr.baseline?.pattern ? `, ${avr.baseline.pattern.replace("_", " ")}` : "";
    const activePat = avr.baseline?.active_pattern ? ` [AVR active: ${avr.baseline.active_pattern}]` : "";
    const baseSummary = avr.baseline
      ? `Baseline saved ${avr.baseline.captured_at || ""}${basePat}${activePat} (${Object.keys(avr.baseline.distances_ft || {}).length} ch, Lip Sync ${avr.baseline.lipsync_ms ?? "?"} ms ${avr.baseline.lipsync_mode || ""})`
      : "No baseline snapshot saved yet.";

    clear(
      host,
      h(
        "section",
        { class: "block", id: "block-avr-helper", style: "margin-top:16px;" },
        h("header", {}, h("h3", {}, "AVR calibration helper (read-only alternate method)"), h("span", { class: "summary" }, "Yamaha / Denon / Marantz \u00b7 never writes to AVR")),
        h(
          "div",
          { class: "block-body" },
          h(
            "p",
            { class: "muted small", style: "margin:0 0 10px;" },
            "Optional alternative to REW timing sweeps for hybrid AVR + Hydra Sound 5.1.4 setups. Hydra Sound reads your AVR's speaker distances and lip-sync delay before and after running YPAO / Audyssey, then displays a Before/After summary table for you to enter manually."
          ),
          h(
            "div",
            { class: "fields" },
            h("div", { class: "field" }, h("span", { class: "field-label" }, "AVR brand"), brandSel),
            h("div", { class: "field" }, h("span", { class: "field-label" }, "AVR IP address"), ipInput),
            h("div", { class: "field" }, h("span", { class: "field-label" }, "Pattern (Yamaha)"), patSel),
            h("div", { class: "field" }, h("span", { class: "field-label" }, "Optional manual Hydra delay (ms)"), h("div", { class: "buttons" }, manualInput, previewBtn))
          ),
          h("div", { class: "buttons", style: "margin-top:8px;" }, baseBtn, afterBtn),
          lastError ? h("p", { class: "note warn", role: "alert", style: "margin:10px 0 0;" }, lastError) : null,
          h("p", { class: "muted small", style: "margin:8px 0 0;" }, baseSummary),
          renderTable()
        )
      )
    );
  }

  load();
}
