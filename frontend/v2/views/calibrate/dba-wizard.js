// Calibrate -> DBA wizard: the order of dba_live_nulling_procedure.md, corrected so the REW
// analysis comes before live nulling (doc section 3.5).
//
//   1 Link check  2 Room & subs  3 Prepare  4 Measure  5 Analyze  6 Live null  7 Verify & save
//
// Every live change made for measuring goes through the temporary-settings ledger
// (/api/v2/calibration/temp), so it is put back even if the page is closed half-way.
// Live nulling itself uses /api/dba/nudge: those are the values being tuned, not temporary ones.

import { bassChart } from "../../core/bass-chart.js";
import { ApiError, get, post, put } from "../../core/api.js";
import { budgetView } from "../../core/budget.js";
import { aes67Receiving } from "../../core/dba-status.js";
import { getCalibration, ledgerList } from "../../core/calibration.js";
import { clear, h, toast } from "../../core/dom.js";
import { createRewConnector, populateRewSelect, rewOptionLabel, sweepField } from "../../core/rew-api.js";
import { refreshConfig, state, subscribe, featureAvailable } from "../../core/store.js";
import { formatLength, inputValue, lengthUnit, toMetres } from "../../core/units.js";

const STEPS = ["Link check", "Room & subs", "Prepare", "Measure", "Analyze", "Live null", "Verify & save"];
const STORE_KEY = "hydra.dbaWizard";
// Embedded help: the matching part of the procedure for each step.
const DOC = "/help/dba_live_nulling_procedure.md";
const HELP = [
  ["#part-1-pre-checks-before-you-start", "Part 1: pre-checks"],
  ["#part-6-additional-steps-for-2-or-4-rear-dba-subs-rear_sub_count--2-or-4", "Part 6: two or four rear subs"],
  ["#part-1-pre-checks-before-you-start", "Part 1: pre-checks"],
  ["#part-2-rew-measurement-procedure-fronts--rear-dba", "Part 2: REW measurements"],
  ["#part-3-automated-baseline--rew-alignment", "Part 3: analyzer and REW alignment"],
  ["#part-4-step-by-step-live-nulling-procedure", "Part 4: live nulling"],
  ["#part-5-post-null-verification--gotchas", "Part 5: verification"],
];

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
    /* private mode: the wizard still works, it just starts at step 1 next time */
  }
}

const errText = (err) => (err instanceof ApiError ? err.message : err?.message || String(err));
const temp = (key, value, step) => post("/api/v2/calibration/temp", { key, value, step });
const manual = (key, label, step) => post("/api/v2/calibration/manual", { key, label, step });
const has = (data, key) => (data?.ledger || []).some((e) => e.key === key);
const check = (ok, text, detail) =>
  h("li", { class: `check ${ok === true ? "ok" : ok === false ? "bad" : "na"}` }, h("span", { class: "mark" }, ok === true ? "\u2713" : ok === false ? "\u2717" : "\u2013"), h("span", {}, text), detail ? h("small", { class: "muted" }, ` ${detail}`) : null);
const ticks = (items, saved, id) =>
  h(
    "ul",
    { class: "checks ticks", id },
    items.map(([k, text]) =>
      h(
        "li",
        {},
        h("label", { class: "inline" }, h("input", { type: "checkbox", dataset: { tick: k }, checked: Boolean(saved[k]), onchange: (e) => { saved[k] = e.target.checked; } }), " ", text)
      )
    )
  );

/** Start a test tone; the endpoint toggles, so a running one is stopped first. */
async function playTone(body) {
  let r = await post("/api/audio/test-tone", body);
  if (!r.playing) r = await post("/api/audio/test-tone", body);
  return r;
}
async function stopTone() {
  if (!state.status?.test_tone_active) return;
  const r = await post("/api/audio/test-tone");
  if (r.playing) await post("/api/audio/test-tone");
}

export function mount(el) {
  const saved = { step: 0, method: "2", ticks: {}, ...loadSaved() };
  const link = h("div", { class: "pathsummary", id: "dba-link" }, "Checking the link\u2026");
  const stepper = h("ol", { class: "stepper", id: "dba-steps" });
  const body = h("div", { class: "wizard-body", id: "dba-step" });
  const nav = h("div", { class: "wizard-nav" });
  const volWarn = h("p", { class: "note warn", id: "dba-volwarn", hidden: true });
  const help = h("p", { class: "muted small", id: "dba-help" });
  clear(el, h("h2", {}, "DBA Wizard"), link, volWarn, stepper, body, nav, help);

  let data = null; // GET /api/v2/calibration
  let current = null; // {paint(data), ready(data) -> [bool, reason]}
  let analysis = null;
  let sweeps = null; // GET /api/dba/sweeps: the REW sweeps already kept on this box

  async function loadSweeps() {
    try {
      sweeps = await get("/api/dba/sweeps");
    } catch {
      sweeps = null;
    }
    current?.paintSweeps?.();
  }

  const cfgDba = () => state.config?.dba || {};
  const modes = () => {
    const f1 = 343 / (2 * Math.max(0.5, Number(cfgDba().room_length_m) || 6));
    return { f1: Math.round(f1 * 10) / 10, f2: Math.round(2 * f1 * 10) / 10 };
  };

  // ------------------------------------------------------------------ chrome
  function paintLink() {
    const sh = state.status?.slave_health || {};
    const tx = state.status?.aes67_tx || {};
    const ok = sh.online && String(sh.ptp_lock_state).toUpperCase() === "SLAVE_LOCKED" && aes67Receiving(sh.aes67_status);
    link.className = `pathsummary ${ok && tx.running ? "good" : "warn-border"}`;
    link.textContent = cfgDba().paired_slave_ip
      ? `Rear node ${cfgDba().paired_slave_hostname || cfgDba().paired_slave_ip}: ${[sh.online ? "ONLINE" : "OFFLINE", sh.ptp_lock_state, sh.aes67_status].filter(Boolean).join(" \u00b7 ")} \u00b7 AES67 TX ${tx.running ? `ON (${tx.packets_sent} packets)` : "off"}`
      : "No rear node paired.";
  }

  function paintVolume() {
    const entry = (data?.ledger || []).find((e) => e.key === "volume.current_volume");
    const now = state.status?.volume?.current_volume;
    const locked = entry ? parseInt(entry.temp_text, 10) : null;
    volWarn.hidden = !(entry && Number.isFinite(now) && now !== locked);
    if (!volWarn.hidden) volWarn.textContent = `The volume changed from the measurement volume (${locked}% \u2192 ${now}%). Keep one volume for every sweep and the live null.`;
  }

  function paintStepper() {
    clear(
      stepper,
      STEPS.map((name, i) =>
        h("li", { class: i === saved.step ? "active" : i < saved.step ? "past" : "" }, h("button", { type: "button", class: "linkbtn", dataset: { step: i }, onclick: () => go(i), "aria-current": i === saved.step ? "step" : null }, `${i + 1}. ${name}${i === 3 && saved.skipMeasure ? " (skipped)" : ""}`))
      )
    );
  }

  let loaded = false; // the current step has fresh data (until then Next stays disabled)
  function paintNav() {
    const [ready, why] = !loaded ? [false, "Loading\u2026"] : current?.ready ? current.ready(data) : [true, ""];
    clear(
      nav,
      saved.step > 0 ? h("button", { class: "btn", type: "button", id: "dba-back", onclick: () => go(saved.step - 1) }, "Back") : h("a", { class: "btn", href: "#/calibrate/plan" }, "Calibration plan"),
      h("span", { class: "muted small", id: "dba-why" }, ready ? "" : why),
      saved.step < STEPS.length - 1 ? h("button", { class: "btn btn-primary", type: "button", id: "dba-next", disabled: !ready, onclick: next }, "Next") : null
    );
  }

  async function next() {
    try {
      if (current?.leave) await current.leave();
      go(saved.step + 1);
    } catch (err) {
      toast(errText(err), "error");
    }
  }

  function go(i) {
    saved.step = Math.max(0, Math.min(STEPS.length - 1, i));
    save(saved);
    loaded = false;
    current = BUILD[saved.step]();
    clear(body, current.el);
    clear(help, "Procedure: ", h("a", { href: DOC + HELP[saved.step][0], target: "_blank", rel: "noopener" }, `DBA live nulling procedure, ${HELP[saved.step][1]}`));
    paintStepper();
    paintNav();
    refresh();
    loadSweeps();
  }

  async function refresh() {
    try {
      [data] = await Promise.all([getCalibration(), refreshConfig()]);
    } catch {
      return;
    }
    loaded = true;
    paintLink();
    paintVolume();
    current?.paint?.(data);
    paintNav();
  }

  async function act(fn) {
    try {
      await fn();
    } catch (err) {
      toast(errText(err), "error");
    }
    await refreshConfig().catch(() => {});
    await refresh();
  }

  // ------------------------------------------------------------------ 1 link check
  function stepLink() {
    const list = h("ul", { class: "checks", id: "dba-link-checks" });
    return {
      el: h(
        "div",
        {},
        h("p", {}, "Start music playing on this box first and leave it playing: the rear node can only show it is receiving audio while something plays. Then every line below must have a tick before you can press Next."),
        list,
        h("div", { class: "buttons" }, h("a", { class: "btn", href: "#/configure/network" }, "Network & DBA (role, PTP, pairing)"), h("button", { class: "btn", type: "button", onclick: refresh }, "Check again"))
      ),
      paint(d) {
        const stage = d.plan.stages.find((s) => s.id === "dba");
        clear(list, stage.status === "skipped" ? check(false, stage.reason) : stage.checks.filter((c) => c.id !== "eq_bypassed").map((c) => check(c.ok, c.label, c.detail)));
      },
      ready(d) {
        const stage = d?.plan.stages.find((s) => s.id === "dba");
        const ok = stage && stage.status !== "skipped" && stage.checks.filter((c) => c.id !== "eq_bypassed").every((c) => c.ok);
        return [Boolean(ok), "Every link check must pass first."];
      },
    };
  }

  // ------------------------------------------------------------------ 2 room & subs
  function stepRoom() {
    const d = cfgDba();
    const unit = lengthUnit();
    const num = (id, label, metres, min, max) => {
      const input = h("input", { type: "number", id, value: inputValue(metres), min: inputValue(min), max: inputValue(max), step: 0.01 });
      const field = h("label", { class: "field" }, h("span", { class: "field-label" }, label), h("span", { class: "with-unit" }, input, h("span", { class: "unit" }, unit)));
      // An untouched box gives back the stored metres exactly, so showing feet never nudges the saved value.
      field.metres = () => {
        const v = Number(input.value);
        return v === inputValue(metres) ? metres : Math.min(max, Math.max(min, toMetres(v)));
      };
      return field;
    };
    const L = num("room-l", "Length (front to back wall)", d.room_length_m, 1, 30);
    const W = num("room-w", "Width", d.room_width_m, 1, 30);
    const H = num("room-h", "Height", d.room_height_m, 1.5, 10);
    const count = h("select", { id: "room-subs" }, [1, 2, 4].map((n) => h("option", { value: n, selected: n === d.rear_sub_count }, `${n} rear sub${n > 1 ? "s" : ""}`)));
    const asym = h("input", { type: "checkbox", id: "room-asym", checked: Boolean(d.asymmetric_rear_sub) });
    const out = h("div", { id: "room-out" });
    const matchHost = h("div", { id: "room-match" });
    const val = (f) => f.metres();
    async function compute() {
      try {
        const res = await post("/api/dba/acoustics", { room_length_m: val(L), room_width_m: val(W), room_height_m: val(H), rear_sub_count: Number(count.value), asymmetric_rear_sub: asym.checked });
        const a = res.acoustics;
        clear(out, h("dl", { class: "facts" }, h("dt", {}, "f1 (length mode)"), h("dd", { id: "room-f1" }, `${a.longitudinal_modes_hz.f1} Hz`), h("dt", {}, "2\u00b7f1"), h("dd", {}, `${a.longitudinal_modes_hz.f2} Hz`), h("dt", {}, "Plane-wave limit"), h("dd", {}, `${a.planar_cutoff_hz} Hz (343 / (2 \u00b7 largest sub spacing))`), h("dt", {}, "Recommended low-pass"), h("dd", {}, `${a.recommended_lowpass_hz} Hz`), h("dt", {}, "Sound travel"), h("dd", {}, `${a.t_transit_ms} ms over ${formatLength(val(L))}`)));
      } catch (err) {
        clear(out, h("p", { class: "note warn" }, errText(err)));
      }
      clear(
        matchHost,
        Number(count.value) >= 2
          ? h("div", {}, h("h4", {}, "Match the rear subs to each other first"), ticks([["same_polarity", "Same polarity, onboard low-pass bypassed, same gain knob setting"], ["match_1db", "Each rear sub alone: 30\u201380 Hz average within about 1 dB of the other (adjust the hotter sub's gain knob)"], ["sum", "Both together: about +3 to +6 dB over one, no notch between them"]], saved.ticks, "room-ticks"), h("p", { class: "muted small" }, "Use pink noise 30\u201380 Hz from Test signals and an SPL meter or RTA."))
          : null
      );
      for (const box of matchHost.querySelectorAll("input")) box.addEventListener("change", () => { save(saved); paintNav(); });
      paintNav();
    }
    for (const f of [L, W, H]) f.querySelector("input").addEventListener("change", compute);
    count.addEventListener("change", compute);
    asym.addEventListener("change", compute);
    compute();
    return {
      el: h(
        "div",
        {},
        h("p", {}, "The room's length sets the mode the rear array cancels (f1) and the starting delay."),
        h("p", { class: "muted small", id: "room-unit-note" }, `Dimensions are in ${unit === "ft" ? "feet" : "meters"}. Change this under `, h("a", { href: "#/maintain/system" }, "Maintain \u2192 System"), "."),
        h("div", { class: "fields" }, L, W, H, h("label", { class: "field" }, h("span", { class: "field-label" }, "Rear array"), count), h("label", { class: "field" }, h("span", { class: "field-label" }, "Rear sub plays less deep than the fronts"), h("span", {}, asym, " a 22 Hz subsonic filter protects it"))),
        out,
        matchHost
      ),
      ready() {
        if (Number(count.value) < 2) return [true, ""];
        return [["same_polarity", "match_1db", "sum"].every((k) => saved.ticks[k]), "Tick the rear-sub matching checks."];
      },
      async leave() {
        const merged = { ...cfgDba(), room_length_m: val(L), room_width_m: val(W), room_height_m: val(H), rear_sub_count: Number(count.value), asymmetric_rear_sub: asym.checked };
        await put("/api/dba/config", { dba: merged });
        await refreshConfig();
      },
    };
  }

  // ------------------------------------------------------------------ 3 prepare
  function stepPrepare() {
    const eqLine = h("ul", { class: "checks", id: "prep-checks" });
    const vol = h("input", { type: "number", id: "prep-vol", min: 1, max: 100, value: state.status?.volume?.current_volume ?? state.config?.outputs?.[0]?.volume?.current_volume ?? 50 });
    return {
      el: h(
        "div",
        {},
        h("p", {}, "Calibrate the DBA with Room EQ bypassed, at one fixed volume, with the microphone at the listening position."),
        eqLine,
        state.config?.multichannel?.enabled ? h("p", { class: "note", id: "prep-multichannel" }, "Multichannel is on. This bypasses the Room EQ of Bus 1 only. Finish the crossover first (filters, trims, delays and Room EQ of the other buses), and leave it unchanged from the first sweep on: the rear sub is tuned to it.") : null,
        h("div", { class: "buttons" }, h("button", { class: "btn", type: "button", id: "prep-bypass", onclick: () => act(() => temp("eq.bypass", true, "dba/prepare")) }, "Bypass Room EQ")),
        h("div", { class: "buttons" }, h("label", { class: "inline" }, "Measurement volume ", vol, " %"), h("button", { class: "btn", type: "button", id: "prep-lock-vol", onclick: () => act(() => temp("volume.current_volume", Number(vol.value), "dba/prepare")) }, "Set and keep this volume")),
        h("p", { class: "muted small" }, "65\u201375 % is typical. Start lower and raise it until the sweeps are well above the room noise. Both changes are put back when you finish."),
        ticks([["dac_fixed", "DAC/bridge filter and oversampling modes are set for good (changing them later shifts the rear timing)"], ["mic", "Calibrated mic (e.g. UMIK-1) at ear height at the listening position, not moved between sweeps"], ["body", "You will not stand directly behind the mic during sweeps"]], saved.ticks, "prep-ticks")
      ),
      paint(d) {
        const eqOff = !state.config?.outputs?.[0]?.eq_enabled;
        clear(eqLine, check(eqOff, "Room EQ bypassed", has(d, "eq.bypass") ? "(restored later)" : ""), check(has(d, "volume.current_volume"), "Measurement volume set", (d.ledger.find((e) => e.key === "volume.current_volume") || {}).temp_text));
        body.querySelector("#prep-bypass").hidden = eqOff;
        for (const box of body.querySelectorAll("#prep-ticks input")) box.onchange = (e) => { saved.ticks[e.target.dataset.tick] = e.target.checked; save(saved); paintNav(); };
      },
      ready(d) {
        if (state.config?.outputs?.[0]?.eq_enabled) return [false, "Bypass Room EQ first."];
        if (!has(d, "volume.current_volume")) return [false, "Set the measurement volume."];
        return [["dac_fixed", "mic", "body"].every((k) => saved.ticks[k]), "Tick the checklist."];
      },
    };
  }

  // ------------------------------------------------------------------ 4 measure
  function stepMeasure() {
    const methodBox = h("div", { class: "buttons", id: "measure-method" });
    const frontState = h("ul", { class: "checks", id: "measure-front" });
    const rearState = h("ul", { class: "checks", id: "measure-rear" });
    const methodText = h("div", { id: "measure-method-text" });
    function paintMethod() {
      clear(
        methodBox,
        [["1", "Method 1: with timing reference (needed for the delay optimizer; also for REW's Alignment Tool)"], ["2", "Method 2: no timing reference (simpler; Hydra's analyzer only, not the optimizer)"]].map(([v, t]) =>
          h("label", { class: "inline" }, h("input", { type: "radio", name: "method", value: v, checked: saved.method === v, onchange: () => { saved.method = v; save(saved); paintMethod(); } }), " ", t)
        )
      );
      clear(
        methodText,
        saved.method === "1"
          ? h("ol", {}, h("li", {}, "Power off or mute all front subs."), h("li", {}, "Mute only the RIGHT front main (pull its amp input, or balance full left). The left main stays on: it only plays REW's 5\u201320 kHz timing chirp, which the rear node's low-pass ignores."), h("li", {}, "REW: Output Right, Timing \u201cUse acoustic timing reference\u201d, Ref output Left, range 15\u2013250 Hz."))
          : h("ol", {}, h("li", {}, "Power off or mute all front subs AND the main speaker amplifier (both mains silent)."), h("li", {}, "REW: Timing \u201cNo timing reference\u201d, sweep 15\u2013120 Hz on one channel, same level as sweeps 1 and 2."))
      );
    }
    paintMethod();
    const manualSteps = () =>
      saved.method === "1"
        ? [["manual.front_subs_off", "Front subs muted or off"], ["manual.right_main_off", "Right front main muted (amp input pulled)"]]
        : [["manual.front_subs_off", "Front subs muted or off"], ["manual.mains_off", "Main speaker amplifier off"]];
    const stored = h("p", { class: "muted small", id: "measure-stored" });
    const skipBox = h("input", { type: "checkbox", id: "measure-skip", checked: Boolean(saved.skipMeasure), onchange: (e) => {
      saved.skipMeasure = e.target.checked;
      guide.hidden = saved.skipMeasure;
      save(saved);
      paintStepper();
      paintNav();
    } });
    const existing = h(
      "div",
      { class: "note", id: "measure-existing" },
      h("h3", {}, "Already have your REW measurements?"),
      h("p", {}, "If you already measured Left + subs, Right + subs and (optionally) the rear sub alone, you can skip measuring. Upload the REW text files in the next step, or use the ones already stored on Hydra Sound."),
      stored,
      h("label", { class: "inline" }, skipBox, " I already have my REW measurements: skip measuring"),
      h("p", { class: "muted small" }, "They must have been taken with Room EQ bypassed, and the rear sub alone at 0 ms, 0 dB and normal polarity, as described below. Otherwise the analysis will be off.")
    );
    function paintSweeps() {
      clear(stored, sweeps?.has_saved_sweeps ? `Stored on Hydra Sound: Left ${sweeps.left_filename}, Right ${sweeps.right_filename}, Rear ${sweeps.rear_filename || "none"}${sweeps.saved_at ? ` (saved ${new Date(sweeps.saved_at).toLocaleString()})` : ""}.` : "No sweeps are stored on Hydra Sound yet: you can choose the files in the next step.");
    }
    paintSweeps();
    const guide = h(
      "div",
      { id: "measure-guide", hidden: Boolean(saved.skipMeasure) },
      h("h3", {}, "Sweeps 1 and 2: the fronts"),
        h("ol", {}, h("li", {}, "Mute or power off the rear DBA sub."), h("li", {}, "REW Measure: range 15\u2013250 Hz, length 256k or 512k."), h("li", {}, "Sweep 1 \u201cFront Left + Front Subs\u201d: output Left. Sweep 2 \u201cFront Right + Front Subs\u201d: output Right, same timing setting."), h("li", {}, "For the delay optimizer, set Timing \u201cUse acoustic timing reference\u201d with the same Ref output (Left) for all three sweeps."), h("li", {}, "Export each: File \u2192 Export \u2192 Export measurement as text. (Not needed if Hydra reads the sweeps from REW over the network.)")),
        frontState,
        h("div", { class: "buttons" }, h("button", { class: "btn", type: "button", id: "measure-rear-muted", onclick: () => act(() => manual("manual.rear_muted", "Rear DBA sub muted or off", "dba/measure")) }, "I muted the rear sub")),
        h("h3", {}, "Sweep 3: the rear sub alone"),
        methodBox,
        methodText,
        h("p", {}, "For this sweep the rear sub must play as it is: delay 0 ms, trim 0 dB, polarity normal. Hydra sets this and puts your values back later."),
        rearState,
        h(
          "div",
          { class: "buttons" },
          h("button", { class: "btn btn-primary", type: "button", id: "measure-rear-prepare", onclick: () => act(async () => {
            for (const [k, v] of [["dba.rear_delay_ms", 0], ["dba.absorption_trim_db", 0], ["dba.polarity_inverted", false]]) {
              const r = await temp(k, v, "dba/measure");
              if (r.ok === false) throw new Error(r.error);
            }
          }) }, "Set the rear sub for its sweep"),
          h("button", { class: "btn", type: "button", id: "measure-fronts-off", onclick: () => act(async () => {
            for (const [k, label] of manualSteps()) await manual(k, label, "dba/measure");
            if (has(data, "manual.rear_muted")) await post("/api/v2/calibration/manual/done", { keys: ["manual.rear_muted"] });
          }) }, "I silenced the fronts and un-muted the rear sub")
        ),
        h("p", { class: "muted small" }, "Then run sweep 3 (\u201cRear DBA Raw\u201d) and export it as text. Main speakers still play 45\u2013250 Hz, so never leave both mains on for this sweep.")
    );
    return {
      el: h("div", {}, existing, guide),
      paintSweeps,
      paint(d) {
        clear(frontState, check(has(d, "manual.rear_muted") || has(d, "manual.front_subs_off"), "Rear sub muted for the front sweeps", has(d, "manual.front_subs_off") ? "(done; rear sweep set up)" : ""));
        const temps = ["dba.rear_delay_ms", "dba.absorption_trim_db", "dba.polarity_inverted"].every((k) => has(d, k));
        clear(rearState, check(temps, "Rear sub at 0 ms, 0 dB, normal polarity"), check(has(d, "manual.front_subs_off"), "Fronts silenced for the rear sweep"));
      },
      ready(d) {
        const temps = ["dba.rear_delay_ms", "dba.absorption_trim_db", "dba.polarity_inverted"].every((k) => has(d, k));
        return [Boolean(saved.skipMeasure) || temps || Boolean(d?.marks?.dba_analysis_applied), "Set the rear sub for its sweep first, or tick that you already have your REW measurements."];
      },
    };
  }

  // ------------------------------------------------------------------ 5 analyze
  const chart = (a, lines, label = "Front, rear and predicted bass response") =>
    bassChart(a.freqs_hz, lines || [[a.front_combined_spl_db, "#d29922", "Front (L+R)"], [a.rear_dba_spl_db, "#3fb950", "Rear DBA"], [a.predicted_dba_spl_db, "#39c5cf", "Predicted with DBA"]], label);

  function stepAnalyze() {
    const file = (id, label) => h("label", { class: "field" }, h("span", { class: "field-label" }, label), h("input", { type: "file", id, accept: ".txt,text/plain" }));
    const fL = file("rew-left", "Sweep 1: Left + subs (.txt)");
    const fR = file("rew-right", "Sweep 2: Right + subs (.txt)");
    const fRear = file("rew-rear", "Sweep 3: Rear DBA raw (.txt, optional)");
    const out = h("div", { id: "analysis-out" });
    const overwrite = h("p", { class: "note warn", id: "analysis-overwrite", hidden: true }, "The rear delay or trim was live-nulled after the last analysis. Accepting a new analysis replaces those values. Only re-analyze if you measured new sweeps on purpose (not a verification sweep with the DBA on).");
    const rewSelL = h("select", { id: "dba-rew-left", "aria-label": "REW Left + subs" }, h("option", { value: "" }, "Connect to REW first"));
    const rewSelR = h("select", { id: "dba-rew-right", "aria-label": "REW Right + subs" }, h("option", { value: "" }, "Connect to REW first"));
    const rewSelRear = h("select", { id: "dba-rew-rear", "aria-label": "REW Rear DBA raw (optional)" }, h("option", { value: "" }, "(none)"));
    const rewFetchBtn = h("button", { class: "btn btn-primary", type: "button", id: "dba-rew-fetch", disabled: true }, "Fetch & Analyze from REW");
    const optimizer = optimizerBox((r) => accept(r), () => rewConn);
    const rewConn = createRewConnector({
      idPrefix: "dba-rew",
      onLoaded(list) {
        populateRewSelect(rewSelL, list, { want: { speaker: ["left_subs"], dba: false, fir: false } });
        populateRewSelect(rewSelR, list, { want: { speaker: ["right_subs"], dba: false, fir: false } });
        populateRewSelect(rewSelRear, list, { optional: true, want: { speaker: ["rear"], fir: false } });
        if (list.length >= 2 && rewSelR.selectedIndex === 0 && !rewSelR.dataset.matched) rewSelR.selectedIndex = 1;
        rewFetchBtn.disabled = list.length < 2;
        optimizer.loaded(list);
      },
    });
    rewFetchBtn.onclick = () => act(async () => {
      const list = rewConn.getMeasurements();
      const titleOf = (uuid) => rewOptionLabel(list.find((m) => m.uuid === uuid));
      const d = cfgDba();
      const res = await post("/api/rew/dba/analyze", {
        rew_url: rewConn.getUrl(),
        left_uuid: rewSelL.value,
        right_uuid: rewSelR.value,
        rear_uuid: rewSelRear.value || null,
        left_title: titleOf(rewSelL.value),
        right_title: titleOf(rewSelR.value),
        rear_title: rewSelRear.value ? titleOf(rewSelRear.value) : "",
        room_length_m: d.room_length_m,
        room_width_m: d.room_width_m,
        room_height_m: d.room_height_m,
        rear_sub_count: d.rear_sub_count,
        asymmetric_rear_sub: d.asymmetric_rear_sub,
      });
      analysis = res.analysis;
      show(analysis);
      await loadSweeps();
    });
    const rewBox = h(
      "div",
      { class: "note", id: "analysis-rew-api" },
      h("h3", {}, "Fetch directly from REW API"),
      h("p", { class: "muted small" }, "Uses the REW connection made above."),
      h("div", { class: "fields" },
        sweepField("Sweep 1: Left + subs", rewSelL, rewConn, () => ({ speaker: "left_subs", dba: false, fir: false })),
        sweepField("Sweep 2: Right + subs", rewSelR, rewConn, () => ({ speaker: "right_subs", dba: false, fir: false })),
        sweepField("Sweep 3: Rear DBA raw (optional)", rewSelRear, rewConn, () => ({ speaker: "rear", fir: false }))
      ),
      h("div", { class: "buttons" }, rewFetchBtn)
    );
    const txt = async (f) => (f.querySelector("input").files[0] ? f.querySelector("input").files[0].text() : null);
    const name = (f) => f.querySelector("input").files[0]?.name;
    function show(a) {
      const r = a.recommended;
      clear(
        out,
        h("dl", { class: "facts", id: "analysis-facts" },
          h("dt", {}, "Matched f1"), h("dd", {}, `${a.matched_f1_hz} Hz (room acts ${formatLength(a.inferred_room_length_m)} long)`),
          h("dt", {}, "Rear delay"), h("dd", { id: "rec-delay" }, `${r.rear_delay_ms} ms`),
          h("dt", {}, "Trim"), h("dd", { id: "rec-trim" }, `${r.absorption_trim_db} dB`),
          h("dt", {}, "Polarity"), h("dd", {}, r.polarity_inverted ? "inverted (absorbs the back-wall reflection)" : "normal"),
          h("dt", {}, "Low-pass"), h("dd", {}, `${r.lowpass_hz} Hz, ${r.lowpass_slope || 24} dB/oct`),
          h("dt", {}, "Subsonic filter"), h("dd", {}, r.subsonic_hpf_enabled ? `${r.subsonic_hpf_hz} Hz` : "off"),
          h("dt", {}, "Extra PEQ"), h("dd", {}, r.peq_bands?.length ? r.peq_bands.map((b) => `${b.type} ${b.freq} Hz ${b.gain} dB Q${b.q}`).join("; ") : "none")
        ),
        chart(a),
        h("div", { class: "buttons" }, h("button", { class: "btn btn-primary", type: "button", id: "analysis-accept", onclick: () => act(accept) }, "Accept and apply to master and rear node"))
      );
    }
    const storedBox = h("div", { id: "analysis-stored" });
    function paintSweeps() {
      clear(
        storedBox,
        sweeps?.has_saved_sweeps
          ? h(
              "div",
              { class: "note", id: "analysis-stored-box" },
              h("p", {}, h("strong", {}, "Stored on Hydra Sound: "), `Left ${sweeps.left_filename}, Right ${sweeps.right_filename}, Rear ${sweeps.rear_filename || "none"}${sweeps.saved_at ? `, saved ${new Date(sweeps.saved_at).toLocaleString()}` : ""}.`),
              h("div", { class: "buttons" }, h("button", { class: "btn btn-primary", type: "button", id: "analysis-use-stored", onclick: () => act(() => run(true)) }, "Analyze the stored sweeps")),
              h("p", { class: "muted small" }, "Or choose different files below: they replace the stored ones.")
            )
          : h("p", { class: "muted small", id: "analysis-none-stored" }, "No sweeps are stored on Hydra Sound yet. Choose your REW text files below.")
      );
    }
    paintSweeps();
    async function run(useStored) {
      const d = cfgDba();
      const room = { room_length_m: d.room_length_m, room_width_m: d.room_width_m, room_height_m: d.room_height_m, rear_sub_count: d.rear_sub_count, asymmetric_rear_sub: d.asymmetric_rear_sub };
      let body;
      if (useStored) {
        body = { use_saved: true, ...room };
      } else {
        const [l, r, rear] = await Promise.all([txt(fL), txt(fR), txt(fRear)]);
        if (!l || !r) throw new Error(sweeps?.has_saved_sweeps ? "Choose the Left and Right sweep files, or analyze the stored sweeps." : "Choose the Left and Right sweep files.");
        body = { left_txt: l, right_txt: r, rear_txt: rear, left_filename: name(fL), right_filename: name(fR), rear_filename: name(fRear) || "", ...room };
      }
      const res = await post("/api/dba/analyze", body);
      analysis = res.analysis;
      show(analysis);
      await loadSweeps();
    }
    async function accept(r = analysis.recommended) {
      const payload = { ...r, confirm_overwrite: false };
      if (data?.live_nulled_since_analysis) {
        if (!window.confirm("Replace the live-nulled delay and trim with the analyzer's values?")) return;
        payload.confirm_overwrite = true;
      }
      let res;
      try {
        res = await post("/api/v2/calibration/dba/accept-analysis", payload);
      } catch (err) {
        if (err instanceof ApiError && err.status === 409 && /live-nulled/.test(err.message) && window.confirm(`${err.message}\n\nReplace them?`)) {
          res = await post("/api/v2/calibration/dba/accept-analysis", { ...payload, confirm_overwrite: true });
        } else throw err;
      }
      toast(res.warning || "Analysis applied: the rear sub is inverted again with the new delay and trim.", res.warning ? "error" : "info");
    }
    return {
      el: h(
        "div",
        {},
        featureAvailable("sub_tuning") ? h("p", { class: "note", id: "dba-to-mic" }, "With a microphone on this box\u2019s 16i16, Hydra can measure and tune all subwoofers by itself, without REW: ", h("a", { href: "#/calibrate/sub-tuning" }, "Subwoofer Tuning"), ".") : null,
        h("p", {}, "The delay optimizer works from impulse responses and needs sweeps with a timing reference. The analyzer below it works from frequency responses or exported REW .txt files, and also proposes the low-pass. Use one of them; live nulling can then refine the result."),
        h("div", { class: "note", id: "optimizer-rew" }, h("h3", {}, "Connect to REW"), h("p", { class: "muted small" }, "In REW, enable Preferences \u2192 API \u2192 Start Web Services (port 4735), then connect."), rewConn.el),
        optimizer.el,
        h("h3", {}, "Analyzer (frequency responses)"),
        rewBox,
        storedBox,
        h("div", { class: "fields" }, fL, fR, fRear),
        h("div", { class: "buttons" }, h("button", { class: "btn btn-primary", type: "button", id: "analysis-run", onclick: () => act(() => run(false)) }, "Analyze")),
        overwrite,
        out
      ),
      paintSweeps,
      paint(d) {
        overwrite.hidden = !d.live_nulled_since_analysis;
        optimizer.paint();
      },
      ready(d) {
        const fresh = ["dba.rear_delay_ms", "dba.absorption_trim_db", "dba.polarity_inverted"].some((k) => has(d, k));
        return [Boolean(d?.marks?.dba_analysis_applied) && !fresh, "Accept an analysis first."];
      },
    };
  }

  // Delay optimizer: rear delay, trim and polarity searched on the impulse responses of three sweeps.
  function optimizerBox(apply, conn) {
    const link = { refresh: () => conn().refresh() };
    let list = [];
    let edited = false;
    const select = (id, label) => h("select", { id, "aria-label": label }, h("option", { value: "" }, "Connect to REW first"));
    const selL = select("opt-left", "Front left with front subs");
    const selR = select("opt-right", "Front right with front subs");
    const selRear = select("opt-rear", "Rear sub alone");
    const selCheck = select("opt-check", "New sweep with the DBA on");
    const side = h("select", { id: "opt-check-side", "aria-label": "Side of the check sweep" }, h("option", { value: "left" }, "Left"), h("option", { value: "right" }, "Right"));
    const num = (id, min, max, step) => h("input", { type: "number", id, min, max, step, oninput: () => { edited = true; } });
    const refDelay = num("opt-ref-delay", 0, 600, 0.01);
    const refTrim = num("opt-ref-trim", -30, 6, 0.5);
    const refInv = h("input", { type: "checkbox", id: "opt-ref-inverted", onchange: () => { edited = true; } });
    const out = h("div", { id: "opt-out" });
    const checkOut = h("div", { id: "opt-check-out" });
    const run = h("button", { class: "btn btn-primary", type: "button", id: "opt-run", disabled: true }, "Find the best settings");
    const rerun = h("button", { class: "btn", type: "button", id: "opt-saved", hidden: true }, "Run again on the saved sweeps");
    const check = h("button", { class: "btn", type: "button", id: "opt-check-run", disabled: true }, "Compare with the prediction");
    const refFrom = h("p", { class: "muted small", id: "opt-ref-from" });
    /** The rear settings of the chosen rear sweep: what Hydra noted when it arrived, else those in use. */
    function fillRear() {
      if (edited) return;
      const noted = list.find((m) => m.uuid === selRear.value)?.rear;
      const d = cfgDba();
      refDelay.value = noted ? noted.delay_ms : d.rear_delay_ms;
      refTrim.value = noted ? noted.trim_db : d.absorption_trim_db;
      refInv.checked = Boolean(noted ? noted.inverted : d.polarity_inverted);
      refFrom.textContent = noted ? "Filled with what Hydra was set to when this sweep arrived." : "";
    }
    selRear.addEventListener("change", fillRear);
    const rewUrl = () => document.getElementById("dba-rew-url")?.value.trim() || "localhost:4735";
    const title = (uuid) => (uuid ? rewOptionLabel(list.find((m) => m.uuid === uuid)) : "");
    const fmt = (v) => Number(v).toFixed(2);

    function show(res, meta) {
      const r = res.recommended;
      const m = res.metrics;
      const ref = res.reference;
      const row = (name, v) => h("tr", {}, h("th", {}, name), h("td", {}, fmt(v.unevenness_left)), h("td", {}, fmt(v.unevenness_right)), h("td", {}, `${(v.late_db - m.off.late_db).toFixed(1)} dB`));
      const alt = res.alternative_normal_polarity;
      clear(
        out,
        res.warnings.map((w) => h("p", { class: "note warn" }, w)),
        h("dl", { class: "facts", id: "opt-facts" },
          h("dt", {}, "Rear delay"), h("dd", { id: "opt-delay" }, `${r.rear_delay_ms} ms`),
          h("dt", {}, "About as good"), h("dd", {}, `${res.delay_range_ms[0]} to ${res.delay_range_ms[1]} ms`),
          h("dt", {}, "Trim"), h("dd", { id: "opt-trim" }, `${r.absorption_trim_db} dB`),
          h("dt", {}, "Polarity"), h("dd", {}, "inverted")
        ),
        h("div", { class: "opt-scroll" }, h("table", { class: "opt-table" },
          h("tr", {}, h("th", {}, "At your seat"), h("th", {}, "Unevenness, left (dB)"), h("th", {}, "Unevenness, right (dB)"), h("th", {}, "Late bass vs rear off")),
          row("Rear subs off", m.off),
          row(`Sweep settings (${ref.delay_ms} ms, ${ref.trim_db} dB)`, m.reference),
          row("Recommended (predicted)", m.predicted)
        )),
        h("p", { class: "muted small" }, "Lower unevenness is better. For late bass, a more negative number is better."),
        chart(res.curves, [[res.curves.off, "#d29922", "Rear off"], [res.curves.reference, "#8b949e", "Sweep settings"], [res.curves.predicted, "#39c5cf", "Recommended"]], "Bass response with the rear subs off, at the sweep settings and as recommended"),
        alt ? h("p", { class: "note" }, `Not a classic DBA, but normal polarity at ${alt.rear_delay_ms} ms and ${alt.absorption_trim_db} dB also scores well in this room. It is not applied from here.`) : null,
        h("div", { class: "buttons" }, h("button", { class: "btn btn-primary", type: "button", id: "opt-apply", onclick: () => act(async () => {
          const d = cfgDba();
          await apply({ rear_delay_ms: r.rear_delay_ms, absorption_trim_db: r.absorption_trim_db, polarity_inverted: r.polarity_inverted, lowpass_hz: d.lowpass_hz, lowpass_slope: d.lowpass_slope, subsonic_hpf_enabled: d.subsonic_hpf_enabled, subsonic_hpf_hz: d.subsonic_hpf_hz, peq_bands: d.peq_bands || [] });
        }) }, "Apply delay, trim and polarity"))
      );
      rerun.hidden = !meta;
      check.disabled = list.length === 0;
    }

    run.onclick = () => act(async () => {
      run.disabled = true;
      clear(out, h("p", { class: "muted" }, "Reading the sweeps from REW and searching\u2026"));
      try {
        const res = await post("/api/dba/optimize", {
          rew_url: rewUrl(),
          left_uuid: selL.value,
          right_uuid: selR.value,
          rear_uuid: selRear.value,
          left_title: title(selL.value),
          right_title: title(selR.value),
          rear_title: title(selRear.value),
          rear_delay_ms: Number(refDelay.value),
          rear_trim_db: Number(refTrim.value),
          rear_inverted: refInv.checked,
        });
        show(res.result, res.saved);
      } catch (err) {
        clear(out, h("p", { class: "note warn" }, errText(err)));
      } finally {
        run.disabled = list.length < 3;
      }
    });
    rerun.onclick = () => act(async () => {
      const res = await post("/api/dba/optimize", { use_saved: true });
      show(res.result, res.saved);
    });
    check.onclick = () => act(async () => {
      if (!selCheck.value) return clear(checkOut, h("p", { class: "note warn" }, "Choose the new sweep first."));
      try {
        const res = await post("/api/dba/optimize/verify", { rew_url: rewUrl(), uuid: selCheck.value, side: side.value });
        const c = res.result;
        clear(checkOut, h("p", { class: c.matches ? "note" : "note warn", id: "opt-check-result" },
          c.matches
            ? `It matches: the measured bass is within ${c.difference_db} dB of the prediction. Unevenness ${c.measured.unevenness} measured, ${c.predicted.unevenness} predicted.`
            : `It does not match: the measured bass differs from the prediction by ${c.difference_db} dB. Check the volume, mic position, side and timing reference, then measure again.`));
      } catch (err) {
        clear(checkOut, h("p", { class: "note warn" }, errText(err)));
      }
    });
    get("/api/dba/optimize/saved").then((r) => {
      if (!r.saved) return;
      rerun.hidden = false;
      check.disabled = list.length === 0;
    }).catch(() => {});

    const field = (label, control) => h("label", { class: "field" }, h("span", { class: "field-label" }, label), control);
    return {
      el: h(
        "div",
        { class: "note", id: "optimizer" },
        h("h3", {}, "Delay optimizer"),
        h("p", { class: "muted small" }, "Needs three sweeps at the listening position, all with the same acoustic timing reference (Hydra refuses sweeps without one) and the same volume, with Room EQ bypassed: front left and front right with the rear sub muted, and the rear sub alone with the mains muted."),
        h("div", { class: "fields" }, sweepField("Front left + front subs", selL, link, () => ({ speaker: "left_subs", dba: false, fir: false })), sweepField("Front right + front subs", selR, link, () => ({ speaker: "right_subs", dba: false, fir: false })), sweepField("Rear sub alone", selRear, link, () => ({ speaker: "rear", fir: false }))),
        h("h4", {}, "Rear settings during the rear sweep"),
        h("p", { class: "muted small" }, "Filled with the settings in use now (0 ms, 0 dB, normal if the wizard set the rear sub for its sweep). Change them if the sweep was taken at other settings, or the result will be wrong."),
        h("div", { class: "fields" }, field("Delay (ms)", refDelay), field("Trim (dB)", refTrim), field("Polarity", h("span", {}, refInv, " inverted"))),
        refFrom,
        h("div", { class: "buttons" }, run, rerun),
        out,
        h("h4", {}, "Check it after applying"),
        h("p", { class: "muted small" }, "Turn every speaker back on, sweep one side again with the DBA on, and choose the new sweep (connect to REW again if you do not follow it)."),
        h("div", { class: "fields" }, sweepField("New sweep", selCheck, link, () => ({ speaker: `${side.value}_subs`, dba: true, fir: false })), field("Side", side)),
        h("div", { class: "buttons" }, check),
        checkOut
      ),
      loaded(measurements) {
        list = measurements;
        populateRewSelect(selL, list, { want: { speaker: ["left_subs"], dba: false, fir: false } });
        populateRewSelect(selR, list, { want: { speaker: ["right_subs"], dba: false, fir: false } });
        populateRewSelect(selRear, list, { want: { speaker: ["rear"], fir: false } });
        populateRewSelect(selCheck, list, { want: { speaker: ["left_subs", "right_subs"], dba: true, fir: false } });
        const checked = list.find((m) => m.uuid === selCheck.value);
        if (checked?.speaker && !selCheck.dataset.picked) side.value = checked.speaker === "right_subs" ? "right" : "left";
        // Three different entries to start from, not the same one three times.
        [selL, selR, selRear].forEach((s, i) => { if (s.selectedIndex <= 0 && i < list.length && !s.dataset.matched) s.selectedIndex = i; });
        run.disabled = list.length < 3;
        check.disabled = list.length === 0;
        fillRear();
      },
      paint: fillRear,
    };
  }

  // ------------------------------------------------------------------ 6 live null
  function stepNull() {
    const speakers = h("div", { id: "null-speakers" });
    const values = h("div", { class: "nullvals", id: "null-values" });
    const falseNull = h("div", { id: "null-false" });
    const budget = h("div", { id: "null-budget" });
    const custom = h("input", { type: "number", id: "null-custom-hz", min: 15, max: 500, step: 0.1, value: modes().f1 });
    const m = modes();
    const half = Math.round((1000 / (2 * m.f1)) * 100) / 100;
    const nudge = (field, delta, lo, hi) => () => act(async () => {
      const cur = Number(cfgDba()[field] ?? 0); // refreshed after every action; the status frame can be a second old
      const v = Math.max(lo, Math.min(hi, Math.round((cur + delta) * 100) / 100));
      await post("/api/dba/nudge", { [field]: v });
    });
    const two = Number(cfgDba().rear_sub_count) >= 2;
    return {
      el: h(
        "div",
        {},
        h("p", {}, "Fine-tune the rear delay and trim against the room's standing wave at the listening position. Watch REW's SPL meter or RTA (slow or averaged) and look for the deepest, steady dip."),
        speakers,
        h("h3", {}, "Tone"),
        h("div", { class: "buttons" },
          h("button", { class: "btn", type: "button", id: "null-f1", onclick: () => act(() => playTone({ mode: "sine", freq_hz: m.f1 })) }, `Play f1 (${m.f1} Hz)`),
          h("button", { class: "btn", type: "button", id: "null-f2", onclick: () => act(() => playTone({ mode: "sine", freq_hz: m.f2 })) }, `Play 2\u00b7f1 (${m.f2} Hz)`),
          h("label", { class: "inline" }, custom, " Hz"),
          h("button", { class: "btn", type: "button", onclick: () => act(() => playTone({ mode: "sine", freq_hz: Number(custom.value) })) }, "Play"),
          h("button", { class: "btn btn-danger", type: "button", id: "null-stop", onclick: () => act(stopTone) }, "Stop tone")
        ),
        two ? h("p", { class: "note" }, "Two rear subs: null f1 first, then check 2\u00b7f1. Both should null at nearly the same delay; if not, pick the delay with the cleanest combined reduction.") : null,
        h("h3", {}, "Adjust"),
        values,
        h("div", { class: "buttons" }, h("span", { class: "muted small" }, "Coarse bracket first:"), h("button", { class: "btn", type: "button", id: "null-d-m1", onclick: nudge("rear_delay_ms", -1, 0, 600) }, "\u22121 ms"), h("button", { class: "btn", type: "button", id: "null-d-p1", onclick: nudge("rear_delay_ms", 1, 0, 600) }, "+1 ms")),
        h("div", { class: "buttons" }, h("span", { class: "muted small" }, "Delay:"), h("button", { class: "btn", type: "button", id: "null-d-m", onclick: nudge("rear_delay_ms", -0.1, 0, 600) }, "\u22120.1 ms"), h("button", { class: "btn", type: "button", id: "null-d-p", onclick: nudge("rear_delay_ms", 0.1, 0, 600) }, "+0.1 ms"), h("span", { class: "muted small" }, "Trim:"), h("button", { class: "btn", type: "button", id: "null-t-m", onclick: nudge("absorption_trim_db", -0.5, -30, 6) }, "\u22120.5 dB"), h("button", { class: "btn", type: "button", id: "null-t-p", onclick: nudge("absorption_trim_db", 0.5, -30, 6) }, "+0.5 dB")),
        h("p", { class: "muted small" }, "Each step is saved and sent to the rear node at once. Pause a couple of seconds after each so the room settles. Stop raising the trim if the rear sub nears its excursion limit."),
        h("h3", {}, "Check for a false null"),
        falseNull,
        h("h3", {}, "Rear delay budget"),
        budget
      ),
      paint(d) {
        const manualLeft = (d.ledger || []).filter((e) => e.manual);
        clear(speakers, manualLeft.length ? h("div", { class: "note warn" }, h("p", {}, "Turn every speaker back on before nulling:"), ledgerList(manualLeft, { onChange: refresh })) : h("ul", { class: "checks" }, check(true, "All speakers on")));
        const dba = cfgDba();
        clear(values, h("span", {}, "Delay ", h("strong", { id: "null-delay" }, `${Number(dba.rear_delay_ms).toFixed(2)} ms`)), h("span", {}, "Trim ", h("strong", { id: "null-trim" }, `${Number(dba.absorption_trim_db).toFixed(1)} dB`)), h("span", {}, "Polarity ", h("strong", {}, dba.polarity_inverted ? "inverted" : "NORMAL")));
        const testing = has(d, "dba.polarity_inverted");
        clear(
          falseNull,
          testing
            ? h("div", { class: "note warn", id: "null-false-ask" }, h("p", {}, "The rear sub is NOT inverted now. Is the level at the mic HIGHER than with it inverted?"), h("div", { class: "buttons" },
                h("button", { class: "btn btn-primary", type: "button", id: "null-false-ok", onclick: () => act(() => post("/api/v2/calibration/restore", { keys: ["dba.polarity_inverted"] })) }, "Yes, higher: re-invert (true null)"),
                h("button", { class: "btn", type: "button", id: "null-false-bad", onclick: () => act(async () => { await post("/api/v2/calibration/restore", { keys: ["dba.polarity_inverted"] }); saved.falseNull = true; save(saved); }) }, "No, lower: re-invert, then shift the delay")))
            : h("div", {},
                h("p", { class: "muted small" }, "Briefly un-inverts the rear sub. A true null gets LOUDER without inversion."),
                h("button", { class: "btn", type: "button", id: "null-false-check", onclick: () => act(() => temp("dba.polarity_inverted", false, "dba/false-null")) }, "Check for a false null"),
                saved.falseNull ? h("div", { class: "buttons" }, h("span", { class: "muted small" }, `You are about half a period out at f1. Shift by ${half} ms:`), h("button", { class: "btn", type: "button", onclick: () => { saved.falseNull = false; save(saved); nudge("rear_delay_ms", -half, 0, 600)(); } }, `\u2212${half} ms`), h("button", { class: "btn", type: "button", onclick: () => { saved.falseNull = false; save(saved); nudge("rear_delay_ms", half, 0, 600)(); } }, `+${half} ms`)) : null)
        );
        clear(budget, budgetView(d.budget));
      },
      ready(d) {
        if (has(d, "dba.polarity_inverted")) return [false, "Finish the false-null check (re-invert the rear sub)."];
        return [!(d.ledger || []).some((e) => e.manual), "Turn every speaker back on."];
      },
      async leave() {
        await stopTone();
      },
    };
  }

  // ------------------------------------------------------------------ 7 verify & save
  function stepVerify() {
    const left = h("div", { id: "verify-left" });
    const done = h("div", { id: "verify-done" });
    const two = Number(cfgDba().rear_sub_count) >= 2;
    return {
      el: h(
        "div",
        {},
        h("p", {}, "Run one verification sweep (15\u2013250 Hz) with everything on, at the same mic position and volume, and compare it in REW with the front-only sweep."),
        ticks(
          [
            ["v_spl", "All SPL: the f1 peak (and 2\u00b7f1 within the low-pass) dropped clearly, typically 5\u201312 dB"],
            ["v_decay", "Waterfall / spectrogram: bass decay in 30\u201380 Hz is clearly shorter"],
            ...(two ? [["v_seats", "2\u20133 ft left and right of the listening position the peaks dropped evenly, no new dips"]] : []),
          ],
          saved.ticks,
          "verify-ticks"
        ),
        h("p", { class: "note" }, "Do not upload this verification sweep to the analyzer: it would replace your live-nulled delay and trim."),
        left,
        done
      ),
      paint(d) {
        for (const box of body.querySelectorAll("#verify-ticks input")) box.onchange = (e) => { saved.ticks[e.target.dataset.tick] = e.target.checked; save(saved); paintNav(); };
        const pending = (d.ledger || []).filter((e) => e.key !== "eq.bypass");
        const finished = Boolean(d.marks.dba_calibrated) && !pending.length && (d.plan.stages.find((s) => s.id === "dba") || {}).status === "done";
        clear(
          left,
          pending.length ? h("div", {}, h("h3", {}, "Put back"), ledgerList(pending, { onChange: refresh })) : null,
          has(d, "eq.bypass") ? h("p", { class: "muted small" }, "Room EQ stays bypassed for the next stage (measuring for the FIR with the DBA on). The Room EQ wizard turns it back on, or restore it from the calibration plan if you are not making a FIR.") : null
        );
        const needed = ["v_spl", "v_decay", ...(two ? ["v_seats"] : [])];
        clear(
          done,
          finished
            ? h("div", { class: "note", id: "verify-finished" }, h("p", {}, "The DBA is calibrated."), h("div", { class: "buttons" }, h("button", { class: "btn", type: "button", id: "verify-backup", onclick: () => act(async () => { const r = await post("/api/system/backups/create"); if (r.ok === false) throw new Error(r.error || "Backup failed"); toast(`Saved ${r.filename}`); }) }, "Save a backup"), h("a", { class: "btn btn-primary", href: "#/calibrate/plan" }, "Back to the calibration plan")))
            : h("button", { class: "btn btn-primary", type: "button", id: "verify-finish", disabled: !needed.every((k) => saved.ticks[k]), onclick: () => act(async () => {
                const keys = pending.filter((e) => !e.manual).map((e) => e.key);
                if (keys.length) {
                  const r = await post("/api/v2/calibration/restore", { keys });
                  if (!r.ok) throw new Error("Some settings could not be put back; see the list.");
                }
                if (pending.some((e) => e.manual)) throw new Error("Confirm the physical steps in the list first.");
                await post("/api/v2/calibration/mark", { event: "dba_calibrated" });
                saved.ticks = {};
                saved.skipMeasure = false;
                save(saved);
                toast("DBA calibration finished");
              }) }, "Finish: put settings back and mark the DBA calibrated")
        );
      },
    };
  }

  const BUILD = [stepLink, stepRoom, stepPrepare, stepMeasure, stepAnalyze, stepNull, stepVerify];

  go(saved.step);
  const timer = setInterval(refresh, 2500);
  const off = subscribe((kind) => {
    if (kind === "status") {
      paintLink();
      paintVolume();
    }
  });
  return () => {
    clearInterval(timer);
    off();
  };
}
