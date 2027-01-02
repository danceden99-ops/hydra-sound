// Read-only AVR Calibration Helper (Yamaha RX-A/RX-V, Denon/Marantz).
// Optional alternative to REW timing sweeps for hybrid AVR + Hydra Sound 5.1.4 setups.
// STRICTLY READ-ONLY: never writes any setting to the receiver.

import { get, post } from "../../core/api.js";
import { bassChart } from "../../core/bass-chart.js";
import { frontText } from "../../core/budget.js";
import { clear, h, toast } from "../../core/dom.js";

export function mountAvrHelper(host) {
  let avr = { brand: "yamaha", ip: "", pattern: "Pattern_2", baseline: null, last_read: null };
  let front = null; // Hydra's front delay: {total_ms, total_source, ...}
  let lastResult = null;
  let lastError = "";
  let eqResult = null;
  let current = null;
  let busy = false;

  async function load() {
    try {
      const [res, delays] = await Promise.all([
        get("/api/v2/avr/config"),
        get("/api/v2/calibration/delays").catch(() => null),
      ]);
      if (res?.avr) avr = res.avr;
      if (delays?.front && Number.isFinite(delays.front.total_ms)) {
        front = delays.front;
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

  async function doCurrent() {
    const ip = host.querySelector("#avr-ip")?.value?.trim() || "";
    const brand = host.querySelector("#avr-brand")?.value || "yamaha";
    const pattern = host.querySelector("#avr-pattern")?.value || "Pattern_2";
    if (!ip) return toast("Enter your AVR IP address first.", "error");
    busy = true;
    lastError = "";
    current = null;
    render();
    try {
      current = (await post("/api/v2/avr/current", { brand, ip, pattern })).current;
      Object.assign(avr, { brand, ip });
    } catch (err) {
      lastError = err.message || String(err);
      toast("Could not read AVR — see details in AVR calibration helper.", "error");
    } finally {
      busy = false;
      render();
    }
  }

  function renderCurrent() {
    if (!current) return null;
    const c = current;
    const y = c.ypao;
    const unknown = "not reported";
    const table = (id, rows) => h("div", { class: "as-tablewrap" }, h("table", { class: "lt-results", id }, h("tbody", {}, rows.map(([k, v]) => h("tr", {}, h("th", {}, k), h("td", {}, v || unknown))))));
    const name = (ch) => ch.replaceAll("_", " ");
    return h("div", { id: "avr-current", style: "margin-top:14px;" },
      h("h4", {}, `Receiver settings now (${c.captured_at || ""})`),
      h("p", { class: "muted small" }, "For viewing only: nothing is saved and nothing on the receiver is changed."),
      h("h4", {}, "Lip sync"),
      table("avr-current-lipsync", [
        ["Mode (Auto / Manual)", c.lipsync_mode],
        ["Delay in effect", c.lipsync_ms === null || c.lipsync_ms === undefined ? "" : `${c.lipsync_ms} ms`],
        ["Lip sync for the selected input", c.lipsync_enabled],
        ["Delay follows", c.lipsync_source],
      ]),
      h("h4", {}, `Speakers${c.pattern ? ` (${c.pattern.replace("_", " ")})` : ""}`),
      table("avr-current-speakers", [
        ...Object.entries(c.distances_ft || {}).map(([ch, ft]) => [name(ch), `${ft} ft`]),
        ...(y ? [["Front size", y.front_size], ["Subwoofer 1", y.subwoofer_1], ["Subwoofer 2", y.subwoofer_2]] : []),
      ]),
      h("h4", {}, "YPAO and sound settings"),
      y
        ? table("avr-current-ypao", [["EQ type", y.eq_type], ["YPAO Volume", y.ypao_volume], ["Adaptive DRC", y.adaptive_drc], ["Extra Bass", y.extra_bass]])
        : h("p", { class: "note" }, c.ypao_error || "These settings can only be read from a Yamaha.")
    );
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

  async function doEq() {
    const ip = host.querySelector("#avr-ip")?.value?.trim() || "";
    const pattern = host.querySelector("#avr-pattern")?.value || "Pattern_2";
    if (!ip) return toast("Enter your AVR IP address first.", "error");
    busy = true;
    lastError = "";
    eqResult = null;
    render();
    try {
      eqResult = await post("/api/v2/avr/eq", { ip, pattern });
      avr.ip = ip;
    } catch (err) {
      lastError = err.message || String(err);
      toast("Could not read the receiver's EQ \u2014 see details in AVR calibration helper.", "error");
    } finally {
      busy = false;
      render();
    }
  }

  const hz = (f) => (f >= 1000 ? `${+(f / 1000).toFixed(2)} kHz` : `${Math.round(f)} Hz`);
  const db = (v) => `${v > 0 ? "+" : ""}${v.toFixed(1)} dB`;
  const bandText = (bands) => bands.map((b) => `${hz(b.freq)} ${db(b.gain)} (Q ${b.q})`).join(", ") || "No EQ";
  const EQ_COLORS = ["#d29922", "#f778ba", "#39c5cf", "#7ee787", "#a5a5ff", "#ff7b72", "#8b949e"];

  function renderEq() {
    if (!eqResult) return null;
    const r = eqResult;
    const x = r.receiver;
    return h("div", { id: "avr-eq", style: "margin-top:14px;" },
      h("h4", {}, `EQ in movies: receiver and Hydra${r.profile ? ` (profile ${r.profile})` : ""}`),
      h("p", { class: "small", id: "avr-eq-settings" }, `Receiver ${x.pattern.replace("_", " ")} (in use): EQ type ${x.eq_type}, YPAO Volume ${x.ypao_volume || "?"}, Adaptive DRC ${x.adaptive_drc || "?"}, Extra Bass ${x.extra_bass || "?"}, fronts ${x.front_size || "?"}, Subwoofer 1 ${x.subwoofer_1 || "?"}.`),
      r.warnings.map((w) => h("p", { class: "note warn" }, w)),
      r.notes.map((n) => h("p", { class: "note" }, n)),
      r.paths.map((path) => h("section", { dataset: { eqPath: path.id } },
        h("h4", {}, path.label),
        h("div", { class: "as-tablewrap" }, h("table", { class: "lt-results" }, h("thead", {}, h("tr", {}, h("th", {}, "Where"), h("th", {}, "EQ filters"))),
          h("tbody", {}, [...path.receiver, ...path.hydra].map((e) => h("tr", {}, h("td", {}, e.name), h("td", {}, bandText(e.bands), e.note ? h("div", { class: "muted small" }, e.note) : null)))))),
        path.overlaps.length
          ? h("ul", { class: "note warn avr-eq-overlaps", style: "padding-left:28px;" }, path.overlaps.map((o) => h("li", {}, `${hz(o.from_hz)}${o.to_hz > o.from_hz ? ` to ${hz(o.to_hz)}` : ""}: ${o.receiver} ${db(o.first_db)} and ${o.output} ${db(o.second_db)} ${o.kind === "add" ? "add up" : "work against each other"}.`)))
          : h("p", { class: "note good avr-eq-clear" }, "No overlap: nowhere do both change the level by 1 dB or more."),
        bassChart(r.freqs_hz, [...path.receiver.filter((e) => e.bands.length), ...path.hydra.filter((e) => e.bands.length)].map((e, i) => [e.response, EQ_COLORS[i % EQ_COLORS.length], e.name]), `EQ of the receiver and Hydra, ${path.label}`))),
      h("p", { class: "muted small" }, "Only EQ filters are compared, not crossovers, levels or delays. Yamaha does not publish how its Q is defined, so its curve is close but not exact."));
  }

  function renderTable() {
    if (!lastResult) return null;
    const r = lastResult;
    const warnEls = (r.warnings || []).map((w) => h("p", { class: "note warn", style: "margin:6px 0;" }, w));

    const summaryLine = [
      r.pattern ? `Using ${r.pattern}` : null,
      r.active_pattern ? `(AVR active: ${r.active_pattern})` : null,
      r.measured_delta_ms !== null
        ? `The AVR's own sweep measured ${r.measured_delta_ms} ms for Hydra`
        : null,
      `Using \u0394T_hydra = ${r.hydra_delay_ms} ms (${r.hydra_delay_ft} ft), ${{ entered: "entered by hand", avr_sweep: "measured by the AVR", none: "not known" }[r.hydra_delay_source] || ""}`,
      r.suggested_lipsync_ms !== null
        ? `Lip Sync, estimated: ${r.baseline_lipsync_ms} ms (${r.baseline_lipsync_mode || "unknown"}) \u2192 ${r.suggested_lipsync_ms} ms (Manual)`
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
          h("td", { style: "padding:6px 8px;font-weight:700;" }, "Lip Sync (estimated)"),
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
      placeholder: front ? `e.g. ${front.total_ms.toFixed(1)}` : "e.g. 35",
      title: front ? `For the profile in use: ${frontText(front)}` : "",
      style: "width:100px;",
    });

    const currentBtn = h("button", { class: "btn btn-primary", type: "button", id: "avr-read-current", disabled: busy, onclick: doCurrent }, "1. Read current settings");
    const baseBtn = h("button", { class: "btn", type: "button", disabled: busy, onclick: () => doRead(true) }, "2. Read & save baseline (before Hydra)");
    const afterBtn = h("button", { class: "btn", type: "button", disabled: busy || !avr.baseline, onclick: () => doRead(false) }, "3. Read after sweep & compare");
    const previewBtn = h("button", { class: "btn", type: "button", disabled: busy || !avr.baseline, onclick: () => runCompare(manualInput.value) }, "Calculate table");

    const eqBtn = h("button", { class: "btn", type: "button", id: "avr-read-eq", disabled: busy || avr.brand !== "yamaha", title: "Yamaha only", onclick: doEq }, "4. Read YPAO EQ & compare with Hydra");
    brandSel.addEventListener("change", () => {
      eqBtn.disabled = brandSel.value !== "yamaha";
    });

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
            "Optional alternative to REW timing sweeps for hybrid AVR + Hydra Sound 5.1.4 setups. Hydra Sound reads your AVR's speaker distances and lip-sync delay before and after running YPAO / Audyssey, then displays a Before/After summary table for you to enter manually. It can also read a Yamaha's EQ and show it next to Hydra's EQ for movies."
          ),
          h("p", { class: "muted small", style: "margin:0 0 10px;" }, "The Lip Sync value here is an estimate: the AVR's old value minus Hydra's delay. It is only right if the old value was right. To measure it at your seat instead: ", h("a", { href: "#/calibrate/lipsync" }, "Lip Sync (iPhone)"), " (optional)."),
          h(
            "div",
            { class: "fields" },
            h("div", { class: "field" }, h("span", { class: "field-label" }, "AVR brand"), brandSel),
            h("div", { class: "field" }, h("span", { class: "field-label" }, "AVR IP address"), ipInput),
            h("div", { class: "field" }, h("span", { class: "field-label" }, "Pattern (Yamaha)"), patSel),
            h("div", { class: "field" }, h("span", { class: "field-label" }, "Optional manual Hydra delay (ms)"), h("div", { class: "buttons" }, manualInput, previewBtn), h("span", { class: "muted small", id: "avr-front" }, front ? `Hydra now: ${frontText(front)}. Left empty, the AVR's own sweep is used.` : ""))
          ),
          h("div", { class: "buttons", style: "margin-top:8px;" }, currentBtn, baseBtn, afterBtn, eqBtn),
          lastError ? h("p", { class: "note warn", role: "alert", style: "margin:10px 0 0;" }, lastError) : null,
          h("p", { class: "muted small", style: "margin:8px 0 0;" }, baseSummary),
          renderCurrent(),
          renderTable(),
          renderEq()
        )
      )
    );
  }

  load();
}
