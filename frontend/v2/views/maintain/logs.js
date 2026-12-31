// Maintain -> Logs & health: hardware, audio xruns, network speed test and the program log.

import { get, post } from "../../core/api.js";
import { actionButton, card, errText, every, facts, flat, fmtUptime } from "../../core/actions.js";
import { delaySummaryTableView } from "../../core/budget.js";
import { clear, h, toast } from "../../core/dom.js";
import { block, toggle } from "../../core/forms.js";
import { rerender } from "../../core/render.js";
import { subscribe, state } from "../../core/store.js";
import { value } from "../../core/pending.js";

export function mount(el) {
  const stops = [];
  const hw = h("div", { id: "slot-hw" });
  const dsp = h("div", { id: "slot-dsp" });
  const delays = h("div", { id: "slot-delays" });
  const speed = h("div", { id: "slot-speed" });
  const logs = h("div", { id: "slot-logs" });
  const settings = h("div", { class: "blocks", id: "logs-settings" });
  clear(el, h("h2", {}, "Logs & Health"), h("div", { class: "blocks" }, hw, dsp, delays, speed, settings, logs));

  // ---------------------------------------------------------------- hardware
  (async () => {
    let info;
    try {
      info = await get("/api/system/hardware");
    } catch (err) {
      return clear(hw, card("hw", "This box", "unavailable", h("p", { class: "note warn" }, errText(err))));
    }
    const fmtFan = (f) => {
      if (!f || (f.rpm == null && f.power == null && f.level == null)) return "No fan reading";
      const parts = [];
      if (f.rpm != null) parts.push(`${Math.round(f.rpm)} rpm`);
      if (f.power != null) parts.push(`${Math.round(f.power)}%`);
      if (f.level != null && f.levels != null) parts.push(`level ${Math.round(f.level)}/${Math.round(f.levels)}`);
      return parts.join(" \u00b7 ") || "No fan reading";
    };
    clear(hw, card("hw", "This box", info.model,
      facts([
        ["Model", info.model], ["OS", info.os], ["Kernel", info.kernel], ["CPU cores", info.cpu_cores],
        ["CPU temp", info.cpu_temp_f != null ? `${info.cpu_temp_f} \u00b0F` : "\u2014"],
        ["RP1 temp", info.rp1_temp_f != null ? `${info.rp1_temp_f} \u00b0F` : "\u2014"],
        ["Fan speed", fmtFan(info.fan)],
        ["Memory", `${info.ram_total_gb} GB, ${info.ram_used_percent}% used`],
        ["Storage", `${info.storage_used_gb} of ${info.storage_total_gb} GB used, ${info.storage_free_gb} GB free`],
        ["Up for", fmtUptime(info.uptime_seconds)],
      ]),
      actionButton("Reset audio xrun counters", async () => {
        await post("/api/diagnostics/xruns/reset");
        toast("Xrun counters reset");
      }, { id: "xrun-reset" })));
  })();

  // ---------------------------------------------------------------- active DSP (CamillaDSP inspector)
  const dspOut = h("div", { id: "cdsp-inspect-out" }, h("p", { class: "muted small" }, "Shows what CamillaDSP is running now: the mode, the pipeline and every loaded filter (Room EQ, DBA, volume, resampling)."));
  const inspect = actionButton("Inspect active filters", async () => {
    const r = await get("/api/audio/camilladsp/inspect");
    if (r && r.ok === false) throw new Error(r.detail || "Could not inspect CamillaDSP");
    const vol = r.volume_mode === "software" ? `software, ${r.volume_percent}%${r.volume_muted ? ", muted" : ""}` : r.volume_mode || "disabled";
    const dev = r.devices || {};
    const filters = r.filters || [];
    clear(
      dspOut,
      facts([
        ["Mode", r.dsp_active || r.dba_enabled ? "DSP active" : "Bit-perfect bypass (no filters)"],
        ["CamillaDSP", `${r.running ? "running" : "stopped"}${r.source ? ` (${r.source})` : ""}`],
        ["Room EQ", r.eq_active ? "on" : "off"],
        ["DBA", r.dba_enabled ? "on" : "off"],
        ["Volume", vol],
        ["Resample", r.resample_enabled ? `${r.resample_rate} Hz / ${r.resample_bit_depth}-bit (${r.resample_algorithm})` : "off"],
        dev.samplerate ? ["Pipeline", `${dev.samplerate} Hz, ${dev.playback_format || "?"} \u2192 ${dev.playback_device || "?"} (rate adjust ${dev.enable_rate_adjust ? "on" : "off"})`] : null,
      ].filter(Boolean)),
      filters.length
        ? h("ul", { class: "filterlist", id: "cdsp-filters" }, filters.map((f) => h("li", {}, h("code", {}, f.name), ` [${f.type}] ${f.detail}`)))
        : h("p", { class: "muted small", id: "cdsp-filters" }, "No filters loaded (clean pass-through).")
    );
  }, { id: "cdsp-inspect" });
  clear(dsp, card("dsp", "Active DSP", "CamillaDSP", dspOut, inspect));

  // ---------------------------------------------------------------- delay summary (Front & Rear)
  const delayOut = h("div", { id: "delay-summary-out" }, h("p", { class: "muted small" }, "Loading delay budgets\u2026"));
  async function loadDelays() {
    try {
      const r = await get("/api/v2/calibration/delays");
      clear(delayOut, delaySummaryTableView(r.front, r.rear));
    } catch (err) {
      clear(delayOut, h("p", { class: "note warn" }, errText(err)));
    }
  }
  const refreshDelays = actionButton("Refresh delays", loadDelays, { id: "delays-refresh" });
  clear(delays, card("delays", "Delay budget", "Front & Rear", delayOut, refreshDelays));
  loadDelays();

  // ---------------------------------------------------------------- speed test
  const out = h("div", { class: "muted small", id: "speed-out", "aria-live": "polite" });
  const bar = h("progress", { max: 100, value: 0, hidden: true, id: "speed-bar" });
  let ifaceSel = h("select", { id: "speed-iface", "aria-label": "Network interface" });
  let speedStop = null;
  function pollSpeed() {
    speedStop?.();
    speedStop = every(async () => {
      const st = await get("/api/system/speedtest/status");
      bar.hidden = !st.running;
      bar.value = st.progress || 0;
      run.disabled = st.running;
      if (st.running) out.textContent = st.message || st.phase;
      else {
        speedStop?.();
        speedStop = null;
        if (st.error) out.textContent = `Failed: ${st.error}`;
        else if (st.result) out.textContent = flat(st.result, 14).join(" \u00b7 ");
      }
    }, 1500);
  }
  const run = actionButton("Run network test", async () => {
    const res = await post("/api/system/speedtest", { interface: ifaceSel.value || null });
    if (res.ok === false) throw new Error(res.error || "Could not start");
    pollSpeed();
  }, { id: "speed-run" });
  stops.push(() => speedStop?.());
  (async () => {
    try {
      const ifs = await get("/api/system/speedtest/interfaces");
      ifaceSel = h("select", { id: "speed-iface", "aria-label": "Network interface" }, ifs.interfaces.map((i) => h("option", { value: i.name, selected: i.name === ifs.default }, `${i.name} (${i.type}${i.ip ? `, ${i.ip}` : ""})`)));
    } catch {
      /* the default interface is used */
    }
    clear(speed, card("speed", "Network test", "latency and throughput", h("p", { class: "muted small" }, "Checks the link this box plays over. Wi-Fi drop-outs show up here before they show up in the music."), h("div", { class: "buttons" }, ifaceSel, run), bar, out));
    pollSpeed();
  })();

  // ---------------------------------------------------------------- log setting (Apply bar)
  function buildSettings(target = settings) {
    clear(target, block({
      id: "logging",
      title: "Program log",
      summary: value("system.logging_enabled") ? "In memory and on disk" : "In memory only",
      basic: [toggle("@system.logging_enabled", "Keep the log on disk", { hint: "Hydra always keeps the latest lines in memory: up to 10000 (at most 4 MB), or 2000 on a 1 GB board. This page shows the newest 2000; Download has all of them. Turn this on to also keep them in a file that survives a restart or a crash. It writes to the SD card every few seconds, so leave it off unless you are chasing a problem. When it is off, a reboot or shutdown still saves the log once; you find it below as Log before the last restart." })],
    }));
  }
  buildSettings();

  // ---------------------------------------------------------------- log viewer
  const box = h("pre", { class: "logbox tall", id: "log-box", tabindex: 0 }, "Loading\u2026");
  const filter = h("input", { type: "search", id: "log-filter", placeholder: "Filter lines", "aria-label": "Filter log lines" });
  const meta = h("span", { class: "muted small", id: "log-meta" });
  let lines = [];
  function paintLog() {
    const f = filter.value.trim().toLowerCase();
    const shown = f ? lines.filter((l) => l.toLowerCase().includes(f)) : lines;
    const atEnd = box.scrollTop + box.clientHeight >= box.scrollHeight - 24;
    box.textContent = shown.length ? shown.join("\n") : lines.length ? "No line matches the filter." : "The log is empty.";
    if (atEnd) box.scrollTop = box.scrollHeight;
    meta.textContent = `${shown.length} of ${lines.length} lines`;
  }
  filter.addEventListener("input", paintLog);
  const lastRun = h("a", { class: "btn", id: "log-last-run", hidden: true, href: "/api/system/logs/last-run", download: "hydrasound-last-run.log" }, "Log before the last restart");
  const auto = h("input", { type: "checkbox", id: "log-auto", checked: true });
  stops.push(every(async () => {
    if (!auto.checked) return;
    const res = await get("/api/system/logs");
    lines = res.lines || [];
    paintLog();
    lastRun.hidden = !res.last_run;
    if (res.last_run) lastRun.title = `Saved ${new Date(res.last_run * 1000).toLocaleString()}`;
  }, 3000));
  clear(logs, card("log", "Program log", "newest at the bottom",
    h("div", { class: "buttons" }, filter,
      h("label", { class: "inline" }, auto, " Follow"),
      h("a", { class: "btn", id: "log-download", href: "/api/system/logs/download", download: "hydrasound.log" }, "Download (with diagnostics)"),
      lastRun,
      actionButton("Mark log", async () => {
        const note = window.prompt("Note to write into the log (for example: left sweep, DBA on):", "");
        if (note === null) return;
        await post("/api/system/logs/mark", { note: note.slice(0, 200) });
      }, { id: "log-mark" }),
      actionButton("Clear", async () => {
        if (!window.confirm("Clear the program log?")) return;
        await post("/api/system/logs/clear");
        lines = [];
        paintLog();
      }, { id: "log-clear", kind: "btn-danger" })),
    meta, box));

  const off = subscribe((kind) => {
    if (kind === "pending" || kind === "config") rerender(settings, buildSettings);
  });
  return () => {
    stops.forEach((s) => s());
    off();
  };
}
