// Calibrate -> Room EQ wizard (FIR path of dba_and_fir_calibration_procedure.md) and the preset
// library. Three import paths stay: A REW filters, B auto-EQ from a measurement, C FIR impulse.
//
//   1 Path  2 Measure (conditions: DBA on, Room EQ bypassed = no double EQ)  3 Import
//   4 Turn on (shows the FIR latency added to the rear delay)  5 Verify & save

import { ApiError, api, post, put } from "../../core/api.js";
import { budgetView } from "../../core/budget.js";
import { getCalibration, ledgerList } from "../../core/calibration.js";
import { clear, h, toast } from "../../core/dom.js";
import { eqChart } from "../../core/eq-chart.js";
import { createRewConnector, populateRewSelect, rewOptionLabel, sweepField } from "../../core/rew-api.js";
import { refreshConfig, state } from "../../core/store.js";

const STEPS = ["Path", "Measure", "Import", "Turn on", "Verify & save"];
const STORE_KEY = "hydra.eqWizard";
const DOC = "/help/dba_and_fir_calibration_procedure.md";
const HELP = ["#why-dba-must-come-before-fir", "#phase-2--measure-at-mlp-for-decaycore-fir-dba--on-room-eq--bypassed", "#phase-3--load-fir-into-hydra-sound--verify", "#phase-3--load-fir-into-hydra-sound--verify", "#phase-3--load-fir-into-hydra-sound--verify"];
const PATHS = {
  A: ["REW filters", "Parametric filters exported from REW (Filter Settings text or CamillaDSP YAML)."],
  B: ["Auto-EQ from a measurement", "Hydra fits up to 10 cuts to a REW measurement (.txt) toward a Harman or flat target."],
  C: ["FIR impulse", "Left and right FIR filters, e.g. from DecayCore or rePhase (.wav, .txt or .bin)."],
};
const errText = (err) => (err instanceof ApiError ? (typeof err.detail === "object" && err.detail?.message) || err.message : err?.message || String(err));
const bus = () => state.config?.outputs?.[0] || {};
const presets = () => state.config?.eq_presets || [];

function loadSaved() {
  try {
    return JSON.parse(localStorage.getItem(STORE_KEY) || "{}");
  } catch {
    return {};
  }
}
function save(s) {
  try {
    localStorage.setItem(STORE_KEY, JSON.stringify(s));
  } catch {
    /* private mode */
  }
}
const readText = (input) => (input.files[0] ? input.files[0].text() : Promise.resolve(""));
const readB64 = (file) =>
  new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result).split(",")[1] || "");
    r.onerror = () => reject(new Error("Could not read the file"));
    r.readAsDataURL(file);
  });
const check = (ok, text, detail) =>
  h("li", { class: `check ${ok === true ? "ok" : ok === false ? "bad" : "na"}` }, h("span", { class: "mark" }, ok === true ? "\u2713" : ok === false ? "\u2717" : "\u2013"), h("span", {}, text), detail ? h("small", { class: "muted" }, ` ${detail}`) : null);

function issuesView(report) {
  if (!report?.issues?.length) return h("p", { class: "muted small" }, "No compatibility problems found.");
  return h("ul", { class: "checks", id: "fir-issues" }, report.issues.map((i) => h("li", { class: `check ${i.level === "error" ? "bad" : i.level === "warning" ? "na" : "ok"}` }, h("span", { class: "mark" }, i.level === "error" ? "\u2717" : i.level === "warning" ? "!" : "i"), h("span", {}, `${i.title}: ${i.detail}`), i.fix ? h("small", { class: "muted" }, ` ${i.fix}`) : null)));
}

// ------------------------------------------------------------------ presets tab

function presetsTab(host, reload) {
  const list = presets();
  const active = bus().eq_preset_id;
  const on = Boolean(bus().eq_enabled);
  const editHost = h("div", { id: "eq-edit" });
  const rows = list.map((p) => {
    const fir = Boolean(p.left_impulse_path || p.right_impulse_path);
    return h(
      "li",
      { class: "modrow", dataset: { preset: p.id } },
      h("div", {}, h("strong", {}, p.name), p.id === active ? h("span", { class: "badge good" }, on ? "on" : "selected, Room EQ off") : null, h("div", { class: "muted small" }, fir ? `FIR${p.impulse_taps ? `, ${p.impulse_taps} taps` : ""}${p.impulse_sample_rate ? ` @ ${p.impulse_sample_rate / 1000} kHz` : ""}` : `${p.bands.length} filter${p.bands.length === 1 ? "" : "s"} (${p.source_type.replace(/_/g, " ")})`)),
      h(
        "div",
        { class: "rowactions" },
        p.id === active && on ? null : h("button", { class: "btn", type: "button", onclick: () => run(async () => { if (state.status?.calibration_ledger?.some((e) => e.key === "eq.bypass") && !window.confirm("A calibration has Room EQ bypassed for measuring. Turn this preset on anyway?")) return; await put("/api/eq", { enabled: true, active_preset_id: p.id, presets: list }); toast(`${p.name} on`); }) }, "Use"),
        fir ? null : h("button", { class: "btn", type: "button", dataset: { edit: p.id }, onclick: () => clear(editHost, bandEditor(p, reload)) }, "Edit filters"),
        h("button", { class: "btn btn-danger", type: "button", onclick: () => run(async () => { if (!window.confirm(`Delete the preset ${p.name}?${fir ? " Its FIR files are deleted too." : ""}`)) return; await api(`/api/eq/presets/${encodeURIComponent(p.id)}`, { method: "DELETE" }); }) }, "Delete")
      )
    );
  });
  async function run(fn) {
    try {
      await fn();
    } catch (err) {
      toast(errText(err), "error");
    }
    await reload();
  }
  clear(
    host,
    h("p", { class: "muted" }, on ? "Room EQ is on." : "Room EQ is off (bit-perfect unless other DSP is active)."),
    on ? h("button", { class: "btn", type: "button", id: "eq-off", onclick: () => run(() => put("/api/eq", { enabled: false, active_preset_id: active, presets: list })) }, "Turn Room EQ off") : null,
    list.length ? h("ul", { class: "modlist", id: "eq-presets" }, rows) : h("p", { class: "muted" }, "No presets yet. Use the wizard to import one."),
    h("button", { class: "btn", type: "button", id: "eq-new", onclick: () => clear(editHost, bandEditor({ id: "", name: "Manual EQ", source_type: "manual", target_curve: "harman", bands: [] }, reload)) }, "New manual preset"),
    editHost
  );
}

function bandEditor(preset, reload) {
  const bands = preset.bands.map((b) => ({ ...b }));
  const chart = eqChart();
  let previewTimer = 0;
  const preview = () => {
    clearTimeout(previewTimer);
    previewTimer = setTimeout(() => chart.update({ ...preset, bands }), 250);
  };
  const name = h("input", { type: "text", id: "eq-edit-name", value: preset.name, "aria-label": "Preset name" });
  const table = h("tbody", {});
  const TYPES = ["Peaking", "LowShelf", "HighShelf", "Lowpass", "Highpass"];
  function paint() {
    clear(
      table,
      bands.map((b, i) => {
        const num = (k, min, max, step) => h("input", { type: "number", min, max, step, value: b[k], "aria-label": k, onchange: (e) => { b[k] = Number(e.target.value); preview(); } });
        return h(
          "tr",
          { dataset: { band: i } },
          h("td", {}, h("input", { type: "checkbox", checked: b.enabled !== false, "aria-label": "enabled", onchange: (e) => { b.enabled = e.target.checked; preview(); } })),
          h("td", {}, h("select", { "aria-label": "type", onchange: (e) => { b.type = e.target.value; preview(); } }, TYPES.map((t) => h("option", { value: t, selected: t === b.type }, t)))),
          h("td", {}, num("freq", 10, 24000, 1)),
          h("td", {}, num("gain", -24, 12, 0.1)),
          h("td", {}, num("q", 0.1, 25, 0.01)),
          h("td", {}, h("select", { "aria-label": "channel", onchange: (e) => { b.channel = e.target.value; preview(); } }, ["both", "left", "right"].map((c) => h("option", { value: c, selected: c === (b.channel || "both") }, c)))),
          h("td", {}, h("button", { class: "btn btn-sm", type: "button", onclick: () => { bands.splice(i, 1); paint(); preview(); } }, "Remove"))
        );
      })
    );
  }
  paint();
  chart.update({ ...preset, bands });
  return h(
    "section",
    { class: "block", id: "block-eq-edit" },
    h("header", {}, h("h3", {}, preset.id ? `Edit ${preset.name}` : "New manual preset"), h("span", { class: "summary" }, "max 24 filters")),
    h(
      "div",
      { class: "block-body" },
      h("label", { class: "inline" }, "Name ", name),
      chart.el,
      h("table", { class: "bands" }, h("thead", {}, h("tr", {}, ["On", "Type", "Hz", "dB", "Q", "Channel", ""].map((t) => h("th", {}, t)))), table),
      h(
        "div",
        { class: "buttons" },
        h("button", { class: "btn", type: "button", id: "eq-add-band", onclick: () => { if (bands.length < 24) { bands.push({ type: "Peaking", freq: 100, gain: -3, q: 2, channel: "both", enabled: true }); paint(); preview(); } } }, "Add filter"),
        h("button", { class: "btn btn-primary", type: "button", id: "eq-save-preset", onclick: async () => {
          try {
            await post("/api/eq/presets", { ...preset, name: name.value.trim() || "Manual EQ", bands });
            toast("Preset saved and selected");
          } catch (err) {
            toast(errText(err), "error");
          }
          await reload();
        } }, "Save")
      ),
      h("p", { class: "muted small" }, "Saving selects the preset; it plays only while Room EQ is on.")
    )
  );
}

// ------------------------------------------------------------------ wizard

export function mount(el) {
  const saved = { step: 0, path: "C", ...loadSaved() };
  const tabs = h("div", { class: "buttons tabs", role: "tablist" });
  const wizard = h("div", { id: "eq-wizard" });
  const library = h("div", { id: "eq-library", hidden: true });
  clear(el, h("h2", {}, "Room EQ Wizard"), tabs, wizard, library);

  let tab = "wizard";
  function paintTabs() {
    clear(
      tabs,
      [["wizard", "Wizard"], ["presets", "Presets"]].map(([id, label]) => h("button", { class: `btn${tab === id ? " btn-primary" : ""}`, type: "button", role: "tab", id: `tab-${id}`, "aria-selected": String(tab === id), onclick: () => { tab = id; paintTabs(); show(); } }, label))
    );
  }
  async function reloadLibrary() {
    await refreshConfig().catch(() => {});
    presetsTab(library, reloadLibrary);
  }
  function show() {
    wizard.hidden = tab !== "wizard";
    library.hidden = tab !== "presets";
    if (tab === "presets") reloadLibrary();
  }

  const stepper = h("ol", { class: "stepper", id: "eq-steps" });
  const body = h("div", { class: "wizard-body", id: "eq-step" });
  const nav = h("div", { class: "wizard-nav" });
  const help = h("p", { class: "muted small", id: "eq-help" });
  clear(wizard, stepper, body, nav, help);

  let data = null;
  let current = null;
  let loaded = false;

  async function refresh() {
    try {
      [data] = await Promise.all([getCalibration(), refreshConfig()]);
    } catch {
      return;
    }
    loaded = true;
    current?.paint?.(data);
    paintNav();
  }
  async function act(fn) {
    try {
      await fn();
    } catch (err) {
      toast(errText(err), "error");
    }
    await refresh();
  }
  function paintStepper() {
    clear(stepper, STEPS.map((n, i) => h("li", { class: i === saved.step ? "active" : i < saved.step ? "past" : "" }, h("button", { type: "button", class: "linkbtn", dataset: { step: i }, onclick: () => go(i) }, `${i + 1}. ${n}`))));
  }
  function paintNav() {
    const [ready, why] = !loaded ? [false, "Loading\u2026"] : current?.ready ? current.ready(data) : [true, ""];
    clear(
      nav,
      saved.step > 0 ? h("button", { class: "btn", type: "button", onclick: () => go(saved.step - 1) }, "Back") : h("a", { class: "btn", href: "#/calibrate/plan" }, "Calibration Plan"),
      h("span", { class: "muted small", id: "eq-why" }, ready ? "" : why),
      saved.step < STEPS.length - 1 ? h("button", { class: "btn btn-primary", type: "button", id: "eq-next", disabled: !ready, onclick: () => go(saved.step + 1) }, "Next") : null
    );
  }
  function go(i) {
    saved.step = Math.max(0, Math.min(STEPS.length - 1, i));
    save(saved);
    loaded = false;
    current = BUILD[saved.step]();
    clear(body, current.el);
    clear(help, "Procedure: ", h("a", { href: DOC + HELP[saved.step], target: "_blank", rel: "noopener" }, "DBA & FIR calibration order"));
    paintStepper();
    paintNav();
    refresh();
  }

  const stage = (d, id) => d?.plan?.stages?.find((s) => s.id === id) || {};

  // 1 path
  function stepPath() {
    return {
      el: h(
        "div",
        {},
        h("p", {}, "Choose how the new Room EQ is made. All three start from measurements at the listening position."),
        h("div", { class: "pathchoice", id: "eq-paths" }, Object.entries(PATHS).map(([k, [title, text]]) => h("label", { class: `choice${saved.path === k ? " on" : ""}` }, h("input", { type: "radio", name: "eqpath", value: k, checked: saved.path === k, onchange: () => { saved.path = k; save(saved); go(0); } }), h("strong", {}, ` ${k}. ${title}`), h("p", { class: "muted small" }, text)))),
        h("p", { class: "muted small" }, "With a rear DBA, calibrate it first (Calibration plan, stage 1): the FIR must be built on the bass response with the DBA on.")
      ),
    };
  }

  // 2 measure
  function stepMeasure() {
    const list = h("ul", { class: "checks", id: "eq-conditions" });
    const vol = h("input", { type: "number", id: "eq-vol", min: 1, max: 100, value: state.status?.volume?.current_volume ?? 50 });
    const markBtn = h("button", { class: "btn btn-primary", type: "button", id: "eq-mark-measured", onclick: () => act(() => post("/api/v2/calibration/mark", { event: "fir_measured" })) }, "I took the measurements");
    return {
      el: h(
        "div",
        {},
        list,
        h("div", { class: "buttons" }, h("button", { class: "btn", type: "button", id: "eq-bypass", onclick: () => act(() => post("/api/v2/calibration/temp", { key: "eq.bypass", value: true, step: "eq/measure" })) }, "Bypass Room EQ"), h("label", { class: "inline" }, "Measurement volume ", vol, " %"), h("button", { class: "btn", type: "button", id: "eq-lock-vol", onclick: () => act(() => post("/api/v2/calibration/temp", { key: "volume.current_volume", value: Number(vol.value), step: "eq/measure" })) }, "Keep this volume")),
        h("h3", {}, "In REW"),
        h("ol", {}, h("li", {}, "Mic at the listening position (or a spatial average around it), the same as for the DBA."), h("li", {}, "Sweeps from 15 Hz to 3 kHz or higher, with the acoustic timing reference (Room EQ corrects nothing above that, and a ribbon tweeter is spared): Left (left main + subs + rear DBA) and Right (right main + subs + rear DBA)."), h("li", {}, saved.path === "C" ? "Build the left and right FIR from these (e.g. DecayCore at 96 kHz) and export the .wav files." : saved.path === "B" ? "Export each measurement as text (File \u2192 Export \u2192 Export measurement as text)." : "Use REW's EQ window to make filters and export the filter settings.")),
        markBtn,
        h("p", { class: "muted small" }, "Marking is refused while Room EQ is on: a filter measured through the current EQ would be built on top of it (double EQ).")
      ),
      paint(d) {
        const uses = d.plan.uses_dba;
        const dba = stage(d, "dba");
        const eqOff = !bus().eq_enabled;
        const rear = (dba.checks || []).filter((c) => c.id.startsWith("slave_"));
        clear(
          list,
          uses ? check(dba.status === "done", "DBA calibrated", dba.status === "out_of_date" ? "out of date" : "") : null,
          uses ? check(Boolean(state.config?.dba?.enabled), "DBA on") : null,
          uses ? rear.map((c) => check(c.ok, c.label, c.detail)) : null,
          check(eqOff, "Room EQ bypassed (no double EQ)"),
          check(d.ledger.some((e) => e.key === "volume.current_volume") ? true : null, "Volume kept for the measurements", (d.ledger.find((e) => e.key === "volume.current_volume") || {}).temp_text || "optional")
        );
        body.querySelector("#eq-bypass").hidden = eqOff;
        markBtn.disabled = !eqOff;
        const m = stage(d, "measure");
        markBtn.textContent = m.status === "done" ? "Measured \u2713 (mark again after new sweeps)" : "I took the measurements";
      },
      ready(d) {
        if (bus().eq_enabled) return [false, "Bypass Room EQ before measuring."];
        return [stage(d, "measure").status === "done", "Mark the measurements as taken."];
      },
    };
  }

  // 3 import
  function stepImport() {
    const nameIn = h("input", { type: "text", id: "eq-name", value: saved.path === "C" ? "FIR" : saved.path === "B" ? "Auto-EQ" : "REW EQ", "aria-label": "Preset name" });
    const out = h("div", { id: "eq-import-out" });
    const channel = h("select", { id: "eq-channel", "aria-label": "Channel" }, ["both", "left", "right"].map((c) => h("option", { value: c }, c)));
    let content;
    if (saved.path === "A") {
      const file = h("input", { type: "file", id: "eq-filter-file", accept: ".txt,.yml,.yaml,text/plain" });
      const text = h("textarea", { id: "eq-filter-text", rows: 6, placeholder: "\u2026or paste REW Filter Settings text / CamillaDSP YAML here", spellcheck: "false" });
      content = h("div", { class: "fields" }, h("label", { class: "field" }, h("span", { class: "field-label" }, "Filter file"), file), h("label", { class: "field" }, h("span", { class: "field-label" }, "Channel"), channel), h("label", { class: "field wide" }, h("span", { class: "field-label" }, "Or paste"), text), h("button", { class: "btn btn-primary", type: "button", id: "eq-import", onclick: () => act(async () => {
        const body = text.value.trim() || (await readText(file));
        if (!body) throw new Error("Choose a filter file or paste the filters.");
        const r = await post("/api/eq/import/filters", { preset_name: nameIn.value, channel: channel.value, content: body });
        saved.presetId = r.preset.id;
        save(saved);
        clear(out, h("p", { class: "note" }, `Imported ${r.imported_count} filters into \u201c${r.preset.name}\u201d.`));
      }) }, "Import"));
    } else if (saved.path === "B") {
      const file = h("input", { type: "file", id: "eq-meas-file", accept: ".txt,text/plain" });
      const target = h("select", { id: "eq-target" }, h("option", { value: "harman" }, "Harman (gentle bass rise)"), h("option", { value: "flat" }, "Flat"));
      const rewSel = h("select", { id: "eq-rew-meas", "aria-label": "REW measurement" }, h("option", { value: "" }, "Connect to REW first"));
      const rewFetchBtn = h("button", { class: "btn btn-primary", type: "button", id: "eq-rew-fetch", disabled: true }, "Fetch & Make the EQ");
      const fill = (list) => populateRewSelect(rewSel, list, { want: channel.value === "both" ? null : { speaker: [`${channel.value}_subs`], fir: false } });
      channel.addEventListener("change", () => rewConn.getMeasurements().length && fill(rewConn.getMeasurements()));
      const rewConn = createRewConnector({
        idPrefix: "eq-rew",
        onLoaded(list) {
          fill(list);
          rewFetchBtn.disabled = list.length === 0;
        },
      });
      rewFetchBtn.onclick = () => act(async () => {
        const m = rewConn.getMeasurements().find((x) => x.uuid === rewSel.value);
        const r = await post("/api/rew/eq/import-measurement", {
          rew_url: rewConn.getUrl(),
          uuid: rewSel.value,
          title: rewOptionLabel(m),
          preset_name: nameIn.value,
          channel: channel.value,
          target_curve: target.value,
        });
        saved.presetId = r.preset.id;
        save(saved);
        clear(out, h("p", { class: "note" }, `Made ${r.imported_count} filters for \u201c${r.preset.name}\u201d from REW.`));
      });
      content = h(
        "div",
        {},
        h(
          "div",
          { class: "note", id: "eq-rew-api" },
          h("h3", {}, "Fetch directly from REW API"),
          h("p", { class: "muted small" }, "In REW, enable Preferences \u2192 API \u2192 Start Web Services (port 4735), then connect and pick a measurement."),
          rewConn.el,
          h("div", { class: "fields" }, sweepField("REW measurement", rewSel, rewConn, () => ({ speaker: channel.value === "right" ? "right_subs" : "left_subs", fir: false }))),
          h("div", { class: "buttons" }, rewFetchBtn)
        ),
        h("div", { class: "fields" }, h("label", { class: "field" }, h("span", { class: "field-label" }, "Or upload REW measurement (.txt)"), file), h("label", { class: "field" }, h("span", { class: "field-label" }, "Channel"), channel), h("label", { class: "field" }, h("span", { class: "field-label" }, "Target"), target), h("button", { class: "btn btn-primary", type: "button", id: "eq-import", onclick: () => act(async () => {
          const body = await readText(file);
          if (!body) throw new Error("Choose the measurement file.");
          const r = await post("/api/eq/import/measurement", { preset_name: nameIn.value, channel: channel.value, target_curve: target.value, content: body });
          saved.presetId = r.preset.id;
          save(saved);
          clear(out, h("p", { class: "note" }, `Made ${r.imported_count} filters for \u201c${r.preset.name}\u201d.`));
        }) }, "Make the EQ"))
      );
    } else {
      const mode = h("select", { id: "eq-fir-mode" }, h("option", { value: "pair" }, "Separate left and right files"), h("option", { value: "stereo" }, "One stereo file"));
      const left = h("input", { type: "file", id: "eq-fir-left", accept: ".wav,.txt,.bin" });
      const right = h("input", { type: "file", id: "eq-fir-right", accept: ".wav,.txt,.bin" });
      const rate = h("select", { id: "eq-fir-rate" }, [44100, 48000, 88200, 96000, 192000].map((r) => h("option", { value: r, selected: r === 96000 }, `${r / 1000} kHz`)));
      const jobs = () => (mode.value === "stereo" ? [[left, "stereo"]] : [[left, "left"], [right, "right"]]).filter(([f]) => f.files[0]);
      const send = async (path) => {
        const reports = [];
        for (const [f, side] of jobs()) {
          const file = f.files[0];
          const r = await post(path, { preset_name: nameIn.value, side, filename: file.name, content_b64: await readB64(file), sample_rate: Number(rate.value) });
          reports.push([side, r]);
        }
        return reports;
      };
      content = h(
        "div",
        { class: "fields" },
        h("label", { class: "field" }, h("span", { class: "field-label" }, "Files"), mode),
        h("label", { class: "field" }, h("span", { class: "field-label" }, "Left (or stereo)"), left),
        h("label", { class: "field" }, h("span", { class: "field-label" }, "Right"), right),
        h("label", { class: "field" }, h("span", { class: "field-label" }, "Rate (.txt/.bin only)"), rate),
        h("div", { class: "buttons" },
          h("button", { class: "btn", type: "button", id: "eq-fir-check", onclick: () => act(async () => {
            if (!jobs().length) throw new Error("Choose the FIR file(s).");
            const reps = await send("/api/eq/import/impulse/check");
            clear(out, reps.map(([side, r]) => h("div", {}, h("h4", {}, side), issuesView(r.report))));
          }) }, "Check files"),
          h("button", { class: "btn btn-primary", type: "button", id: "eq-import", onclick: () => act(async () => {
            if (mode.value === "pair" && (!left.files[0] || !right.files[0])) throw new Error("Choose both the left and the right file.");
            if (!jobs().length) throw new Error("Choose the FIR file(s).");
            const reps = await send("/api/eq/import/impulse");
            const p = reps[reps.length - 1][1].preset;
            saved.presetId = p.id;
            save(saved);
            clear(out, h("p", { class: "note" }, `Imported into \u201c${p.name}\u201d: ${p.impulse_taps || "?"} taps at ${(p.impulse_sample_rate || 0) / 1000} kHz.`), reps.map(([side, r]) => h("div", {}, h("h4", {}, side), issuesView(r.impulse_report))));
          }) }, "Import")
        )
      );
    }
    const chart = eqChart();
    return {
      el: h("div", {}, h("p", {}, `${PATHS[saved.path][0]}: ${PATHS[saved.path][1]}`), h("label", { class: "inline" }, "Preset name ", nameIn), content, out, chart.el, h("p", { class: "muted small" }, "Importing does not turn Room EQ on; the next step does, and adjusts the rear delay.")),
      paint() {
        chart.update(presets().find((x) => x.id === saved.presetId));
      },
      ready() {
        return [Boolean(saved.presetId && presets().some((p) => p.id === saved.presetId)), "Import the filters first."];
      },
    };
  }

  // 4 turn on
  function stepTurnOn() {
    const before = { rear: state.config?.dba?.rear_delay_ms };
    const out = h("div", { id: "eq-on-out" });
    const budget = h("div", { id: "eq-budget" });
    const chart = eqChart();
    const btn = h("button", { class: "btn btn-primary", type: "button", id: "eq-turn-on", onclick: () => act(async () => {
      const p = presets().find((x) => x.id === saved.presetId);
      if (!p) throw new Error("The imported preset is gone; import it again.");
      before.rear = state.config?.dba?.rear_delay_ms;
      await put("/api/eq", { enabled: true, active_preset_id: p.id, presets: presets() });
      // The new preset replaces the one the measurement bypassed: keep it as the new normal.
      await post("/api/v2/calibration/commit", { keys: ["eq.bypass"] });
      saved.turnedOn = p.id;
      save(saved);
      toast(`${p.name} on`);
    }) }, "Turn the new preset on");
    return {
      el: h("div", {}, h("p", {}, "Hydra reads the FIR's delay from the filter file when you turn the preset on. A rear DBA stays aligned by itself: its audio already contains the FIR's latency."), btn, out, chart.el, budget),
      paint(d) {
        const p = presets().find((x) => x.id === saved.presetId);
        chart.update(p);
        const on = bus().eq_enabled && bus().eq_preset_id === saved.presetId;
        btn.hidden = on;
        const dba = state.config?.dba || {};
        clear(
          out,
          on
            ? h("dl", { class: "facts", id: "eq-latency" },
                h("dt", {}, "Preset"), h("dd", {}, p?.name || saved.presetId),
                h("dt", {}, "FIR delay (from the filter file)"), h("dd", { id: "eq-fir-ms" }, `${Number((d.front_budget?.terms || []).find((t) => t.id === "front_fir")?.ms || 0).toFixed(2)} ms`),
                d.plan.uses_dba ? [h("dt", {}, "Rear delay"), h("dd", { id: "eq-rear-ms" }, before.rear !== undefined && Math.abs(before.rear - dba.rear_delay_ms) > 0.005 ? `${Number(before.rear).toFixed(2)} \u2192 ${Number(dba.rear_delay_ms).toFixed(2)} ms (sent to the rear node)` : `${Number(dba.rear_delay_ms).toFixed(2)} ms`)] : null)
            : null
        );
        clear(budget, d.budget ? budgetView(d.budget) : null);
      },
      ready() {
        return [bus().eq_enabled && bus().eq_preset_id === saved.presetId, "Turn the new preset on."];
      },
    };
  }

  // 5 verify & save
  function stepVerify() {
    const left = h("div", { id: "eq-verify-left" });
    const done = h("div", { id: "eq-verify-done" });
    const chart = eqChart();
    return {
      el: h("div", {}, h("p", {}, "Run one verification sweep for left and right with everything on (DBA on + FIR on), same mic position and volume. The target curve, the crossover blend and the bass decay should look clean."), chart.el, left, done),
      paint(d) {
        chart.update(presets().find((x) => x.id === saved.presetId));
        const pending = d.ledger || [];
        const verified = stage(d, "fir").status === "done";
        clear(left, pending.length ? h("div", {}, h("h3", {}, "Put back"), ledgerList(pending, { onChange: refresh })) : null);
        clear(
          done,
          verified
            ? h("div", { class: "note", id: "eq-finished" }, h("p", {}, "The FIR is loaded and verified."), h("div", { class: "buttons" }, h("button", { class: "btn btn-primary", type: "button", id: "eq-backup", onclick: () => act(async () => { const r = await post("/api/system/backups/create"); if (r.ok === false) throw new Error(r.error || "Backup failed"); toast(`Saved ${r.filename}`); }) }, "Save a backup"), h("a", { class: "btn", href: "#/calibrate/plan" }, "Calibration plan")))
            : h("button", { class: "btn btn-primary", type: "button", id: "eq-verified", onclick: () => act(async () => {
                if (pending.some((e) => !e.manual)) {
                  const r = await post("/api/v2/calibration/restore", { keys: pending.filter((e) => !e.manual).map((e) => e.key) });
                  if (!r.ok) throw new Error("Some settings could not be put back.");
                }
                await post("/api/v2/calibration/mark", { event: "fir_verified" });
                toast("FIR verified");
              }) }, "The verification sweep looks right")
        );
      },
    };
  }

  const BUILD = [stepPath, stepMeasure, stepImport, stepTurnOn, stepVerify];
  paintTabs();
  show();
  go(saved.step);
  const timer = setInterval(() => { if (tab === "wizard") refresh(); }, 3000);
  return () => clearInterval(timer);
}
