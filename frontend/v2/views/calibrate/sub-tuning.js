// Calibrate -> Subwoofer Tuning: a microphone on the 16i16 measures each subwoofer, Hydra works out
// delays, levels, polarity and EQ cuts (backend app/measure). Woofers and tweeters are never played.

import { api, get, post } from "../../core/api.js";
import { bassChart } from "../../core/bass-chart.js";
import { clear, h, toast } from "../../core/dom.js";
import { createRewConnector, populateRewSelect, sweepField } from "../../core/rew-api.js";
import { featureAvailable } from "../../core/store.js";
import { loadRoom, roomPicker } from "../../core/room-map.js";

const COLORS = ["#58a6ff", "#39c5cf", "#d29922", "#e3b341", "#bc8cff", "#3fb950"];
const BASE = "/api/measure";
const PAGE = Math.random().toString(36).slice(2, 12); // the sound ends when the page that started it is gone
const at = (path = "") => `${BASE}${path ? `/${path}` : ""}?page=${PAGE}`;
const fixed = (v, n = 1) => (v === null || v === undefined ? "\u2013" : Number(v).toFixed(n));

export function mount(el) {
  let view = null;
  let curves = null;
  let position = "seat";
  let tune = null; // ids of the outputs to tune; null: all that can be
  let cuts = true;
  let useMains = true;
  let bass = ""; // bass above the main speakers, dB; "": leave the levels
  let ownSubs = true; // a movie profile gets its own polarity, left/right delays and EQ cuts
  const spotAsk = { target: "", name: "", position: "seat" };
  let spotOpen = false;
  let rewAll = null; // what "Look in REW" or "Add all places" said
  const mimoAsk = { use: null, lead: "30", strength: "normal", bass: "0" }; // step 8; use null: every sub
  let seats = ""; // "main" or "two"; "": two for movies, once the second seat is measured
  let profile = "";
  let sending = false;
  let heard = false;
  let gone = false;
  let failed = 0;
  const drawn = {}; // block -> what it was drawn from, so typing is never interrupted
  let room = null; // the floor plan, if the user has one
  const micMap = roomPicker({ id: "st-map", speakers: false, onChange: ({ mic }) => mic && act("place", { position, mic }) });

  const stopButton = h("button", { class: "st-stop", type: "button", id: "st-stop", onclick: () => stop() }, "STOP");
  const stopText = h("span", { id: "st-now", role: "status" });
  const stopBar = h("div", { class: "st-bar", id: "st-bar", hidden: true }, stopButton, stopText);
  const parts = Object.fromEntries(["error", "ready", "mic", "loud", "match", "sweeps", "spot", "result", "rew", "mimo"].map((id) => [id, h("div", { id: `st-${id}` })]));
  clear(
    el,
    h("h2", {}, "Subwoofer Tuning"),
    h("p", { class: "muted" }, "Hydra measures each subwoofer with your microphone and works out how they fit together. The woofers and tweeters get no sound here and none of their settings are changed; align those by hand in REW."),
    stopBar,
    h("div", { class: "blocks" }, Object.values(parts))
  );

  const open = () => view && ["ready", "noise", "sweeping"].includes(view.stage);
  const free = () => view && ["ready", "noise"].includes(view.stage) && !sending;

  async function stop() {
    stopText.textContent = "Stopping\u2026";
    try {
      const res = await post(at("stop"), {});
      if (res.view) view = res.view;
    } catch (err) {
      toast(`STOP did not reach Hydra (${err.message}). Turn the subwoofer amplifiers off.`, "error");
    }
    draw();
  }

  async function act(path, body = {}) {
    sending = true;
    draw();
    let res = null;
    try {
      res = await post(at(path), body);
      if (res.view) view = res.view;
    } catch (err) {
      toast(err.message || String(err), "error");
    }
    sending = false;
    draw();
    return res;
  }

  async function poll() {
    try {
      view = await get(at());
      failed = 0;
    } catch (err) {
      failed += 1;
      if (!view) clear(parts.error, h("p", { class: "note warn" }, err.message));
      else if (failed === 3) toast("No connection to Hydra. It stops the sound by itself within 15 seconds.", "error");
      return;
    }
    if (view.positions.some((p) => p.done) && curves?.key !== view.saved_at) {
      try {
        curves = { key: view.saved_at, ...(await get(`${BASE}/curves`)) };
      } catch {
        /* the next poll tries again */
      }
    }
    if (!gone) draw();
  }

  const button = (label, onclick, { primary = false, id = "", off = false } = {}) => h("button", { class: `btn${primary ? " btn-primary" : ""}`, type: "button", id: id || null, onclick, disabled: off || sending }, label);
  const block = (title, summary, ...body) => h("section", { class: "block" }, h("header", {}, h("h3", {}, title), summary ? h("span", { class: "summary" }, summary) : null), h("div", { class: "block-body" }, body));

  /** Draws a block again only when the data it shows has changed. */
  function part(id, data, make) {
    const key = JSON.stringify([data, sending]);
    if (drawn[id] === key) return;
    drawn[id] = key;
    clear(parts[id], make());
  }

  function draw() {
    if (!view) return;
    const s = view.stage;
    stopBar.hidden = !view.holding && s === "idle";
    stopText.textContent = s === "stopped" ? "Stopped. No music, line input or profile switch until you press Resume music." : view.message;
    part("error", [view.error, view.rear_note], () => [
      view.error ? h("p", { class: "note bad", id: "st-error-text" }, view.error) : null,
      view.rear_note ? h("p", { class: "note warn" }, view.rear_note) : null,
    ]);
    part("ready", [s, view.problems, view.wiring_heard, view.no_low_cut, heard], ready);
    part("mic", [s, view.microphone.file, view.microphone.gain, view.targets, view.noise, view.max_drive_db], microphone);
    part("loud", [s, view.noise, view.microphone.meter_delta_db, view.microphone.loudness_known], loudness);
    part("match", [s === "sweeping", free(), view.match, view.progress, view.microphone.loudness_known, view.positions[0].done], match);
    part("sweeps", [s === "sweeping", free(), view.progress, view.positions, view.stale, curves?.key, view.microphone.loudness_known, view.room, !!room?.plan], sweeps);
    if (room?.plan) micMap.draw(room, { mic: view.positions.find((p) => p.id === position)?.place || null });
    if (room?.revision !== view.room) loadRoom(view.room).then((found) => { if (!gone && found !== room) { room = found; draw(); } }).catch(() => {});
    part("spot", [s === "sweeping", free(), view.spots, view.targets, view.stale, view.positions.map((p) => p.done)], spots);
    part("result", [s, view.positions.map((p) => p.done), view.result, view.applied, view.check, view.undo_steps, view.apply_problem, view.profiles, view.stale, view.mains], result);
    part("rew", [view.positions.map((p) => p.sweeps.map((x) => x.id)), view.bridge, view.rew_sent, view.mains, view.mains_old, view.mains_before_sweeps, view.positions.map((p) => p.place?.name), view.profiles, view.rew_names], rew);
    part("mimo", [s, { ...view.mimo, search: view.mimo?.search && (view.mimo.search.error || "runs") }, view.positions.map((p) => [p.done, p.place?.name])], mimoEq);
    searchProgress();
    meter();
  }

  // ------------------------------------------------------------------ 1. get ready
  function ready() {
    const s = view.stage;
    const start = s === "idle" || s === "stopped";
    const sure = view.wiring_heard || heard;
    return block(
      "1. Get ready",
      { idle: "Not started", starting: "Starting", stopped: "Stopped", ending: "Ending" }[s] || "Open, music paused",
      view.problems.length
        ? h("div", { class: "note warn", id: "st-problems" }, h("p", {}, "This box cannot start yet:"), h("ul", {}, view.problems.map((p) => h("li", {}, p))))
        : null,
      start
        ? h(
            "ol",
            {},
            h("li", {}, "Plug the microphone into input 1 on the front of the Master\u2019s 16i16 with an XLR cable. Hydra turns 48V on by itself."),
            h("li", {}, "Put it at the main seat at ear height, pointing straight up, on a stand."),
            h("li", {}, "Turn the tweeter amplifier off. It is not needed, and it is the safest."),
            h("li", {}, "Set the knobs on each subwoofer and its amplifier (table below), then turn the subwoofer amplifiers on."),
            h("li", {}, "The music stops when you press Start, and comes back with Resume music.")
          )
        : null,
      start && !view.wiring_heard
        ? h("div", { class: "note warn", id: "st-wiring" },
            h("p", {}, "Hydra cannot see a swapped cable. With one, a sweep would go to a woofer or tweeter. So listen first: ", h("a", { href: "#/calibrate/test-signals" }, "Test Signals"), ", volume low, one amplifier on at a time."),
            h("label", { class: "st-check" }, h("input", { type: "checkbox", id: "st-heard", checked: heard, onchange: (e) => { heard = e.target.checked; draw(); } }), " I have heard every output play on its own speaker."))
        : null,
      start && view.no_low_cut.length
        ? h("p", { class: "note", id: "st-no-low-cut" }, `${view.no_low_cut.join(" and ")}: no low cut in Hydra, so the sweep starts at 15 Hz. That is fine for a subwoofer with its own amplifier and protection. A subwoofer with a separate amplifier needs one (Output & DSP, Speaker EQ).`)
        : null,
      start ? knobs() : null,
      h(
        "div",
        { class: "btnrow" },
        start ? button(s === "stopped" ? "Start again" : "Start", () => act("start", { heard: sure }), { primary: s === "idle", id: "st-start", off: !sure || (s === "idle" && view.problems.length > 0) }) : null,
        view.holding ? button("Resume music", () => act("end"), { primary: s === "stopped", id: "st-end", off: s === "ending" }) : null
      )
    );
  }

  /** Where every knob belongs before the first sweep. Hydra cannot see or turn them. */
  function knobs() {
    const rows = [
      ["Phase knob or switch", "0", "Hydra sets an exact delay instead."],
      ["Low-pass (crossover) dial", "Off or LFE. If there is no such setting: the highest frequency", "Hydra has its own low-pass. Two in a row cut too much and add delay."],
      ["Gain or volume", "The same on both subs of a pair, about the middle. Fine setting in step 4", "Hydra can lower a sub, but not raise it above 0 dB."],
      ["Speaker wires, if the sub has a separate amplifier", "+ to + and \u2212 to \u2212, unless you swapped them on purpose", "Hydra can only turn both subs of a pair around together."],
      ["Built-in EQ or room correction", "Off", "It would change the sound after Hydra measured it."],
      ["Auto standby", "Always on, if there is a choice", "A sleeping sub would miss the start of a sweep."],
      ["DAC volume of the rear DBA sub", "100%, as when it was tuned", "Hydra sets its level."],
    ];
    return h(
      "details",
      { id: "st-knobs", open: !view.positions[0].done },
      h("summary", {}, "Starting position of every knob"),
      h("table", { class: "lt-results" }, h("thead", {}, h("tr", {}, ["Control", "Set it to", "Why"].map((t) => h("th", {}, t)))), h("tbody", {}, rows.map((r) => h("tr", {}, r.map((c) => h("td", {}, c)))))),
      h("p", { class: "note warn" }, "Turn an amplifier off before you touch its speaker wires. If you change a sub\u2019s low-pass dial, align the main speakers in REW after that, not before.")
    );
  }

  // ------------------------------------------------------------------ 2. microphone
  const meterBox = h("div", { class: "st-meter", id: "st-meter" });

  function meter() {
    const m = view.meter;
    if (!m) return clear(meterBox, h("p", { class: "muted small" }, "The level shows here while the session is open."));
    const pos = Math.max(0, Math.min(100, ((m.peak_dbfs + 70) / 70) * 100));
    const a = m.advice;
    clear(
      meterBox,
      h("div", { class: "st-scale" }, h("i", { class: `st-level ${a?.state || ""}`, style: `width:${pos}%` }), h("i", { class: "st-zone" })),
      h("p", { class: "small" }, `Peak ${fixed(m.peak_dbfs, 0)} dB of full scale. `, a ? h("strong", { id: "st-advice" }, a.text) : "Play the noise to set the gain.", a && a.state !== "good" && a.gain ? ` Try ${a.gain} dB.` : "", view.microphone.loudness_known ? ` About ${fixed(m.spl_c, 0)} dB C at the microphone.` : "")
    );
  }

  function microphone() {
    const m = view.microphone;
    const n = view.noise;
    const file = h("input", {
      type: "file",
      id: "st-cal-file",
      accept: ".txt,.cal,.frd,text/plain",
      onchange: async (e) => {
        const f = e.target.files[0];
        if (f) await act("calibration-file", { text: await f.text(), name: f.name });
      },
    });
    const shown = h("output", { id: "st-gain-value" }, `${m.gain} dB`);
    const slider = h("input", {
      type: "range", id: "st-gain", min: m.min, max: m.max, step: 1, value: m.gain, disabled: !free(),
      oninput: (e) => { shown.textContent = `${e.target.value} dB`; },
      onchange: (e) => act("gain", { gain: Number(e.target.value) }),
    });
    return block(
      "2. Microphone",
      m.file || "No calibration file",
      h("div", { class: "fields" }, h("label", { class: "field" }, h("span", { class: "field-label" }, "Calibration file"), file)),
      h("p", { class: "muted small" }, m.file ? `In use: ${m.file}${m.sensitivity !== null ? `, sensitivity ${m.sensitivity} dB` : ""}.` : "Your EMM-6 has its own file from the maker\u2019s site, named after its serial number."),
      h("p", {}, "Play the noise and press Louder until it is about 75 dB. Then move the gain until the bar ends between the green marks."),
      h("div", { class: "btnrow" }, noiseSelect(), noiseButton(), button("Quieter", () => act("noise", { target: n.target, drive_db: n.drive_db - 3 }), { id: "st-quieter", off: !n }), button("Louder", () => act("noise", { target: n.target, drive_db: n.drive_db + 3 }), { id: "st-louder", off: !n || n.at_limit })),
      n?.at_limit ? h("p", { class: "note warn" }, view.max_drive_db < -12 ? "This is the loudest your maximum volume allows. If it is still too quiet, raise the maximum volume on Output & DSP, or turn up the sub\u2019s amplifier." : "This is the loudest the test may play. Turn up the sub\u2019s amplifier if it is still too quiet.") : null,
      h("label", { class: "field st-gain" }, h("span", { class: "field-label" }, "Gain of input 1"), slider, shown),
      meterBox
    );
  }

  let noiseTarget = "";
  function noiseSelect() {
    if (!view.targets.some((t) => t.id === noiseTarget)) noiseTarget = view.targets[0]?.id || "";
    return h("select", { id: "st-noise-target", "aria-label": "Subwoofer for the noise", disabled: !free(), onchange: (e) => { noiseTarget = e.target.value; if (view.noise) act("noise", { target: noiseTarget }); } }, view.targets.map((t) => h("option", { value: t.id, selected: t.id === (view.noise?.target || noiseTarget) }, t.label)));
  }
  const noiseButton = () => (view.stage === "noise" ? button("Stop the noise", () => act("noise", { target: null }), { id: "st-noise-off" }) : button("Play noise", () => act("noise", { target: noiseTarget }), { primary: view.stage === "ready", id: "st-noise-on", off: view.stage !== "ready" }));

  // ------------------------------------------------------------------ 3. loudness
  function loudness() {
    const n = view.noise;
    const m = view.microphone;
    const value = h("input", { type: "number", id: "st-meter-value", min: 40, max: 100, step: 0.5, placeholder: "75", "aria-label": "Sound level meter reading in dB", disabled: !n });
    const typed = async () => {
      const asked = Number(value.value);
      if (!asked) return;
      const res = await act("meter", { value: asked, sure: false });
      if (res && res.ok === false) {
        if (window.confirm(`${res.text}\n\nUse ${asked} dB anyway?`)) await act("meter", { value: asked, sure: true });
      } else if (res) toast("Loudness set.");
    };
    return block(
      "3. Loudness",
      m.meter_delta_db !== null ? "Set with your meter" : m.loudness_known ? "From the microphone\u2019s file" : "Not set",
      h("p", {}, "Set your sound level meter to C and Slow and hold it next to the microphone. With the noise playing at about 75 dB, type what the meter shows."),
      h("div", { class: "buttons" }, h("label", {}, "The meter shows ", value, " dB "), button("Use this", typed, { id: "st-meter-use", off: !n })),
      h("p", { class: "muted small" }, `Optional with a calibration file. The sweeps aim for ${view.target_spl} dB and stop by themselves above ${view.limit_spl} dB.`)
    );
  }

  // ------------------------------------------------------------------ 4. levels
  function match() {
    const m = view.match;
    const off = !free() || !view.microphone.loudness_known;
    return block(
      "4. Match the sub levels",
      !m ? "Not checked" : !m.complete ? "Partly checked" : m.advice.length ? "Turn a knob" : "Matched",
      h("p", {}, "Do this before the sweeps. Hydra plays noise on each subwoofer and tells you which gain knob to turn. Turn it, then press Again."),
      h("div", { class: "btnrow" }, button("Compare all subs", () => act("match", {}), { primary: !m, id: "st-match-all", off })),
      m
        ? h(
            "table",
            { class: "lt-results", id: "st-levels" },
            h("thead", {}, h("tr", {}, ["Subwoofer", "Loudness", ""].map((t) => h("th", {}, t)))),
            h("tbody", {}, m.rows.map((r) => h("tr", {}, h("td", {}, r.label), h("td", {}, `${r.level_db > 0 ? "+" : ""}${fixed(r.level_db)} dB`), h("td", {}, button("Again", () => act("match", { targets: [r.id] }), { off })))))
          )
        : null,
      m ? h("p", { class: "muted small" }, "Compared with the subs that are lined up with the main speakers, at Hydra\u2019s present level settings.") : null,
      m && m.advice.length ? h("ul", { class: "note warn", id: "st-match-advice" }, m.advice.map((a) => h("li", {}, a))) : null,
      m && m.complete && !m.advice.length ? h("p", { class: "note", id: "st-match-ok" }, "The levels fit. Mark the knobs with tape and do not touch them again.") : null,
      view.positions[0].done ? h("p", { class: "note warn" }, "If you turned a knob or swapped a wire after the sweeps, measure again. Hydra cannot notice that by itself.") : null
    );
  }

  // ------------------------------------------------------------------ 5. sweeps
  function sweeps() {
    const busy = view.stage === "sweeping" && view.progress.length;
    const done = view.positions.filter((p) => p.done);
    const lines = (curves?.lines || []).filter((l) => l.position === (done.some((p) => p.id === position) ? position : "seat"));
    const names = view.positions.find((p) => p.id === position);
    return block(
      "5. Sweeps",
      done.length ? `${done.length} ${done.length === 1 ? "place" : "places"} measured` : "Not measured",
      view.stale ? h("p", { class: "note warn", id: "st-stale" }, "A subwoofer\u2019s filters were changed after these sweeps. Measure again.") : null,
      h("p", {}, "Each subwoofer plays by itself, twice. Leave the room or sit still, and close doors and windows."),
      h("div", { class: "btnrow" }, h("select", { id: "st-position", "aria-label": "Microphone position", disabled: view.stage === "sweeping", onchange: (e) => { position = e.target.value; delete drawn.sweeps; draw(); } }, view.positions.map((p) => h("option", { value: p.id, selected: p.id === position }, `${p.label[0].toUpperCase()}${p.label.slice(1)}${p.place && p.id !== "seat" ? `: ${p.place.name}` : ""}${p.done ? " \u2713" : ""}`))), button("Measure all subs", () => act("sweep", { position }), { primary: true, id: "st-sweep", off: !free() || !view.microphone.loudness_known })),
      !view.microphone.loudness_known ? h("p", { class: "note warn" }, "Load the calibration file or set the loudness first.") : null,
      room?.plan ? micMap.el : null,
      room?.plan && names?.place ? h("p", { class: "small", id: "st-place" }, `Noted: the microphone ${names.done ? "was" : "is"} at ${names.place.name || "the marked place"}.`) : null,
      !room?.plan && featureAvailable("rew_link") ? h("p", { class: "muted small" }, "To note on a floor plan where the microphone stands, add the plan on ", h("a", { href: "#/calibrate/rew" }, "REW Sweeps"), ".") : null,
      h("p", { class: "muted small", id: "st-place-help" }, {
        seat: "For one listener the main seat is enough.",
        left: "Optional, for one listener: about 30 cm to the left of the main seat. The result then holds for a wider area.",
        right: "Optional, for one listener: about 30 cm to the right of the main seat. The result then holds for a wider area.",
        second: "For movies with two people: the other seat. It counts as much as the main seat when you tune for two, and not at all for one listener.",
        check: "A seat that only must not get bad, for example in the back row. It never steers the result. It decides between settings that are equally good for the others, and Hydra warns if it gets worse.",
        front: "Only for MIMO-EQ (step 8): about 45 cm in front of the main seat, at ear height.",
        back: "Only for MIMO-EQ (step 8): about 45 cm behind the main seat, at ear height.",
        up: "Only for MIMO-EQ (step 8): at the main seat, about 30 cm higher.",
        down: "Only for MIMO-EQ (step 8): at the main seat, about 30 cm lower.",
        sofa_left: "Not used yet. It is kept for MIMO-EQ in movies, which is planned: the left end of the sofa, about 25 cm past the armrest.",
        sofa_right: "Not used yet. It is kept for MIMO-EQ in movies, which is planned: the right end of the sofa, about 25 cm past the armrest.",
      }[position]),
      busy
        ? h("ul", { class: "checks", id: "st-progress" }, view.progress.map((p) => h("li", { class: `check ${p.state === "done" ? (p.good === false ? "bad" : "ok") : "na"}` }, h("span", { class: "mark", "aria-hidden": "true" }, p.state === "done" ? "\u2713" : p.state === "running" ? "\u25B6" : "\u2013"), h("span", {}, p.label))))
        : null,
      names?.done && !busy
        ? h(
            "table",
            { class: "lt-results", id: "st-quality" },
            h("thead", {}, h("tr", {}, ["Subwoofer", "Both sweeps agree", "Within"].map((t) => h("th", {}, t)))),
            h("tbody", {}, names.sweeps.map((q) => h("tr", {}, h("td", {}, q.label), h("td", {}, q.good ? "Yes" : h("strong", {}, "No, measure again")), h("td", {}, `${fixed(Math.abs(q.level_diff_db), 2)} dB, ${fixed(Math.abs(q.delay_diff_ms), 2)} ms`))))
          )
        : null,
      lines.length ? bassChart(curves.freqs_hz, lines.map((l, i) => [l.db, COLORS[i % COLORS.length], l.label]), "Measured level of each subwoofer") : null,
      done.length ? h("div", { class: "btnrow" }, button("Delete all sweeps", () => { if (window.confirm("Delete the saved sweeps? Settings that are already applied stay.")) act("forget", {}); }, { off: view.stage === "sweeping" })) : null
    );
  }

  // ------------------------------------------------------------------ one sub at another position
  function spots() {
    const v = view.spots;
    if (!view.positions[0].done || !v) return null;
    const done = view.positions.filter((p) => p.done);
    if (!done.some((p) => p.id === spotAsk.position)) spotAsk.position = "seat";
    const chosen = () => view.spots.target || spotAsk.target || view.targets[view.targets.length - 1]?.id;
    const target = chosen();
    const r = v.result;
    const field = (label, control) => h("label", { class: "field" }, h("span", { class: "field-label" }, label), control);
    const pick = (id, label, value, rows, set, off = false) => field(label, h("select", { id, disabled: off, onchange: (e) => set(e.target.value) }, rows.map(([x, text]) => h("option", { value: x, selected: x === value }, text))));
    const label = (id) => view.targets.find((t) => t.id === id)?.label || id;
    const where = (name) => name || "Where it was";
    const keep = async (name) => {
      if (!window.confirm(name ? `Keep ${label(target)} at \u201c${name}\u201d? Its new sweeps replace the old ones. The other tried positions are deleted.` : `Put ${label(target)} back where it was? The tried positions are deleted.`)) return;
      const res = await act("spot/use", { name });
      if (res) toast(res.forgotten?.length ? `Kept. These places have to be measured again: ${res.forgotten.join(", ")}.` : name ? "Kept. Press Find the best settings again." : "The tried positions are deleted.");
    };
    return h("details", { class: "block", id: "st-spots", open: spotOpen || Boolean(v.tried.length), ontoggle: (e) => { spotOpen = e.target.open; } },
      h("summary", {}, "Could one subwoofer stand somewhere else? (optional)"), h("div", { class: "block-body" },
      h("p", {}, "Move one subwoofer, then measure only that one. The sweeps of all others stay valid. Hydra works out the best tuning for each position and compares them. Its cables, gain and phase must stay as they are."),
      h("div", { class: "fields" },
        pick("st-spot-sub", "Subwoofer that was moved", target, view.targets.map((t) => [t.id, t.label]), (x) => { spotAsk.target = x; }, Boolean(v.target)),
        field("It stands now", h("input", { id: "st-spot-name", type: "text", maxlength: 30, placeholder: "for example 1 ft back", value: spotAsk.name, oninput: (e) => { spotAsk.name = e.target.value; } })),
        pick("st-spot-mic", "Microphone at", spotAsk.position, done.map((p) => [p.id, placeName(p)]), (x) => { spotAsk.position = x; })),
      h("div", { class: "btnrow" }, button("Measure only this subwoofer", () => act("spot/sweep", { target: chosen(), name: spotAsk.name, position: spotAsk.position }), { id: "st-spot-sweep", off: !free() || view.stale || !view.microphone.loudness_known })),
      v.tried.length
        ? [
            h("ul", { class: "checks", id: "st-spot-tried" }, v.tried.map((t) => h("li", { class: "check ok" }, h("span", { class: "mark", "aria-hidden": "true" }, "\u2713"), h("span", {}, `${t.name}: ${t.places.map((p) => `${p.name}${p.good ? "" : " (the two sweeps differ, measure again)"}`).join(", ")}`)))),
            h("div", { class: "btnrow" }, button(sending ? "Working\u2026" : "Compare the positions", () => act("spot/compare"), { id: "st-spot-compare", primary: !r, off: view.stage === "sweeping" })),
            r ? h("table", { class: "lt-results", id: "st-spot-result" }, h("thead", {}, h("tr", {}, [r.label, "Unevenness", "Late bass (dB)", "Bass level (dB)", ""].map((t) => h("th", {}, t)))), h("tbody", {}, r.rows.map((x) => h("tr", {}, h("td", {}, where(x.name), r.clear && r.best === x.name ? h("strong", {}, " (best)") : ""), h("td", {}, fixed(x.unevenness, 1)), h("td", {}, fixed(x.late_db)), h("td", {}, `${x.level_db - r.rows[0].level_db > 0 ? "+" : ""}${fixed(x.level_db - r.rows[0].level_db)}`), h("td", {}, button(x.name ? "Keep it here" : "Put it back", () => keep(x.name), { off: view.stage === "sweeping" })))))) : null,
            r ? h("p", { class: "note", id: "st-spot-text" }, r.clear ? `\u201c${r.best}\u201d is clearly better, each position with its own best tuning.` : "No position is clearly better than where it was. Moving it is not worth it.", ` Compared at: ${r.places.join(", ")}.`) : null,
          ]
        : null));
  }

  // ------------------------------------------------------------------ 6. result
  function result() {
    const r = view.result;
    const idle = !["sweeping", "starting", "ending", "noise"].includes(view.stage);
    const measured = view.positions[0].done;
    const outputs = new Map();
    for (const t of view.targets) {
      const id = t.id === "rear" ? "rear" : t.id.replace(/_(left|right)$/, "");
      if (!outputs.has(id)) outputs.set(id, t.id === "rear" ? t.label : t.label.replace(/ (left|right)$/, ""));
    }
    const chosen = () => tune || [...outputs.keys()];
    const boxes = [...outputs].map(([id, name]) => id === view.anchor ? h("span", { class: "st-check muted" }, `${name} (stays as it is)`) : h("label", { class: "st-check" }, h("input", { type: "checkbox", checked: chosen().includes(id), dataset: { tune: id }, onchange: (e) => { tune = e.target.checked ? [...chosen(), id] : chosen().filter((x) => x !== id); } }), ` ${name}`));
    const setting = (id, s) => {
      const two = s.left_ms !== s.right_ms;
      return h("tr", { dataset: { output: id } }, h("td", {}, r.names[id] || id), h("td", {}, two ? `left ${fixed(s.left_ms, 2)} ms, right ${fixed(s.right_ms, 2)} ms` : `${fixed(s.left_ms, 2)} ms`), h("td", {}, `${s.trim_db > 0 ? "+" : ""}${fixed(s.trim_db)} dB`), h("td", {}, s.inverted ? "Inverted" : "Normal"));
    };
    const louder = (db) => `${Math.abs(db).toFixed(1)} dB ${db > 0 ? "louder" : "quieter"}`;
    const metric = (name, m) => {
      if (!m) return null;
      const change = m.level_db - r.metrics.now.level_db;
      return h("tr", {}, h("td", {}, name), h("td", {}, fixed(m.unevenness, 2)), h("td", {}, fixed(m.late_db)), h("td", {}, m === r.metrics.now ? "\u2013" : `${change > 0 ? "+" : ""}${fixed(change)} dB`));
    };
    // Apply and Undo ask first when the main speakers would get louder as well.
    const change = async (path) => {
      let res = await act(path);
      if (res && res.ok === false) {
        if (!window.confirm(`${res.text}\n\nGo on?`)) return null;
        res = await act(path, { sure: true });
      }
      return res;
    };
    const active = view.profiles.find((p) => p.active);
    const target = view.profiles.find((p) => (p.active ? "" : p.id) === profile) || active;
    const movies = Boolean(target && !target.music);
    const musicName = view.profiles.find((p) => p.music)?.name || "Music";
    const second = view.positions.find((p) => p.id === "second");
    const seatMode = !second?.done ? "main" : seats || (movies ? "two" : "main");
    const seatName = (p) => p?.place?.name || p?.label || "";
    return block(
      "6. Result",
      view.applied ? "Applied" : r ? "Found, not applied" : "",
      !measured ? h("p", { class: "muted" }, "Measure at the main seat first.") : [
        h("p", {}, "Choose what Hydra may change. The sub output that is lined up with the main speakers always keeps its delay."),
        h("div", { class: "btnrow" }, boxes),
        h("div", { class: "btnrow" },
          h("label", { class: "st-check" }, h("input", { type: "checkbox", id: "st-cuts", checked: cuts, onchange: (e) => { cuts = e.target.checked; } }), " Also propose EQ cuts (3 at most, never boosts)"),
          view.mains.length ? h("label", { class: "st-check" }, h("input", { type: "checkbox", id: "st-use-mains", checked: useMains, onchange: (e) => { useMains = e.target.checked; } }), " Include the main speakers\u2019 REW sweeps") : null),
        view.profiles.length ? h("label", { class: "field" }, h("span", { class: "field-label" }, "For DSP profile"), h("select", { id: "st-profile", onchange: (e) => { profile = e.target.value; delete drawn.result; draw(); } }, view.profiles.map((p) => h("option", { value: p.active ? "" : p.id, selected: (p.active ? "" : p.id) === profile }, `${p.name}${p.active ? " (in use)" : ""}`)))) : null,
        second?.done
          ? h("label", { class: "field" }, h("span", { class: "field-label" }, "Tune for"), h("select", { id: "st-seats", onchange: (e) => { seats = e.target.value; } }, [["main", "One listener at the main seat"], ["two", `Two seats alike: ${seatName(view.positions[0])} and ${seatName(second)}`]].map(([v, label]) => h("option", { value: v, selected: v === seatMode }, label))))
          : movies
            ? h("p", { class: "muted small", id: "st-second-hint" }, "Two people? Measure the second seat in step 5 first. Then you can tune for both seats alike.")
            : null,
        view.mains.length && useMains
          ? h("label", { class: "field" }, h("span", { class: "field-label" }, "Bass level against the main speakers"), h("select", { id: "st-bass", onchange: (e) => { bass = e.target.value; } }, [["", "Leave the sub levels as found"], ["0", "Level with the main speakers"], ["3", "3 dB above them"], ["6", "6 dB above them"]].map(([v, label]) => h("option", { value: v, selected: v === bass }, label))))
          : h("p", { class: "muted small", id: "st-bass-hint" }, "With your main speaker sweeps (step 7), Hydra can also set the subs\u2019 level against the main speakers."),
        movies ? h("label", { class: "st-check" }, h("input", { type: "checkbox", id: "st-own", checked: ownSubs, onchange: (e) => { ownSubs = e.target.checked; } }), ` ${target.name} gets its own polarity, left/right delays and EQ cuts for the subwoofers. ${musicName} keeps its own. Without this they stay as ${musicName} has them.`) : null,
        movies ? h("p", { class: "note", id: "st-movie-note" }, "For movies, first set the subwoofer level with the receiver\u2019s test tone and your meter. Hydra leaves the level of the subs that play the LFE alone. Low cuts, boosts and crossovers never change. Steps: \u201cMovies and the LFE channel\u201d in the user guide.") : null,
        h("div", { class: "btnrow" }, button(sending ? "Working\u2026" : "Find the best settings", () => act("optimize", { tune: chosen(), cuts, use_mains: useMains, profile_id: profile, own_subs: movies ? ownSubs : null, seats: seatMode, bass_db: bass === "" || !useMains || !view.mains.length ? null : Number(bass) }), { primary: !r, id: "st-optimize", off: view.stage === "sweeping" || view.stale })),
      ],
      r
        ? [
            r.profile_id ? h("p", { class: "note" }, "These settings are for a profile that is not in use now.") : null,
            r.warnings.map((w) => h("p", { class: "note warn" }, w)),
            tunedTo(r),
            h("table", { class: "lt-results", id: "st-settings" }, h("thead", {}, h("tr", {}, ["Output", "Delay", "Level", "Polarity"].map((t) => h("th", {}, t)))), h("tbody", {}, Object.entries(r.settings).map(([id, s]) => setting(id, s)))),
            r.cuts.length ? h("p", { id: "st-cut-list" }, "EQ cuts on every subwoofer: ", r.cuts.map((c) => `${c.freq} Hz ${c.gain} dB (Q ${c.q})`).join(", "), ".") : r.cuts_asked && r.cuts_possible ? h("p", { class: "muted" }, "No EQ cut would make the bass more even.") : null,
            h("table", { class: "lt-results" }, h("thead", {}, h("tr", {}, ["", "Unevenness", "Late bass (dB)", "Bass level"].map((t) => h("th", {}, t)))), h("tbody", {}, metric("Now", r.metrics.now), metric("With these settings", r.metrics.predicted))),
            h("p", { class: "muted small" }, "Lower unevenness is better. For late bass, a more negative number is better. The bass level is the average; taking peaks away lowers it a little."),
            (r.advice || []).map((t) => h("p", { class: "note", dataset: { advice: "pair" } }, h("strong", {}, "By hand: "), t)),
            seatTable(r),
            bassLevel(r),
            r.loudness_db && Math.abs(r.loudness_db) >= 0.5 ? h("p", { class: `note${r.loudness_db > 1 ? " warn" : ""}`, id: "st-loudness" }, `After Apply everything plays ${louder(r.loudness_db)}, the main speakers too, because the subs\u2019 boost needs ${r.loudness_db > 0 ? "less" : "more"} room. The balance stays right. Check the fixed movie volume again.`) : null,
            bassChart(r.curves.freqs_hz, [[r.curves.now, "#8b949e", "Now"], [r.curves.predicted, "#39c5cf", "With these settings"]], "Bass at the seat now and with the settings that were found"),
            r.alternative_rear ? h("p", { class: "note" }, `The rear sub would also score well with normal polarity (${r.alternative_rear.left_ms} ms, ${r.alternative_rear.trim_db} dB), but then it is no longer a bass array. It is not applied from here.`) : null,
            view.apply_problem ? h("p", { class: "note warn", id: "st-apply-problem" }, view.apply_problem) : null,
            h("div", { class: "btnrow" }, button("Apply", async () => { const res = await change("apply"); if (res) toast(res.warning || "Applied. Undo brings the old settings back.", res.warning ? "error" : "info"); }, { primary: true, id: "st-apply", off: !idle || Boolean(view.apply_problem) })),
          ]
        : null,
      (view.applied?.notes || []).map((n) => h("p", { class: "note warn" }, n)),
      view.can_undo && Math.abs(view.applied?.loudness_db || 0) > 1 ? h("p", { class: "note" }, `Undo makes everything ${louder(-view.applied.loudness_db)} again.`) : null,
      view.applied || view.can_undo
        ? h("div", { class: "btnrow st-after" }, button(view.undo_steps > 1 ? `Undo (${view.undo_steps} steps)` : "Undo", async () => { const res = await change("undo"); if (res) toast(res.warning || "The old settings are back."); }, { id: "st-undo", off: !view.can_undo || !idle }), button("Check with a sweep", () => act("check"), { id: "st-check", off: view.stage !== "ready" || Boolean(view.applied?.profile_id) }), h("span", { class: "muted small" }, "The check plays all subs together. The session must be open."))
        : null,
      view.check ? h("p", { class: view.check.matches ? "note" : "note warn", id: "st-check-result" }, view.check.matches ? `It matches: left within ${view.check.left.difference_db} dB and right within ${view.check.right.difference_db} dB of what was worked out.` : `It does not match (left ${view.check.left.difference_db} dB, right ${view.check.right.difference_db} dB apart). Was the microphone or an amplifier\u2019s level moved? Measure again, or press Undo.`) : null
    );
  }

  /** The subs' level against the main speakers, when their sweeps are there. */
  function bassLevel(r) {
    const b = r.bass_vs_mains;
    if (!b) return null;
    const rel = (db) => (Math.abs(db) < 0.5 ? "level with" : `${Math.abs(db).toFixed(1)} dB ${db > 0 ? "above" : "below"}`);
    return h("p", { class: "note", id: "st-bass-result" },
      `Bass (25 to 80 Hz) is ${rel(b.now_db)} the main speakers (100 to 250 Hz) now, and ${rel(b.then_db)} them with these settings.`,
      b.shift_db ? ` All subs that play the front bass are turned ${b.shift_db > 0 ? "up" : "down"} by ${Math.abs(b.shift_db).toFixed(1)} dB for that, the ones that stay as they are included.` : "");
  }

  /** Up to where the bass was made even, and what is needed to go further. */
  function tunedTo(r) {
    if (!r.tuned_to) return null;
    const { front_hz: front, lfe_hz: lfe } = r.tuned_to;
    const missing = (r.mains_missing || []).map((s) => s.name).join(" and ");
    return h("div", { class: "note", id: "st-tuned-to" },
      h("p", {}, `Made even from 22 to ${front} Hz${lfe ? ` for the front left and right bass, and to ${lfe} Hz for the LFE` : ""}.`),
      front < 80 ? h("p", {}, `Above ${front} Hz your woofers play too, and they are not in Hydra\u2019s sweeps. To go up to 80 Hz, Hydra needs three REW sweeps of 15 to 300 Hz at: ${missing}. You take those yourself. `, h("button", { class: "linklike", type: "button", id: "st-show-mains", onclick: showMains }, "Show how")) : null);
  }

  function showMains() {
    const box = document.getElementById("st-mains-guide");
    if (!box) return;
    box.open = true;
    box.scrollIntoView({ block: "start" });
  }

  /** Before and after at every measured place, also those that do not count. */
  function seatTable(r) {
    if (!r.seats || r.seats.length < 2) return null;
    const both = (a, b, n = 0) => `${fixed(a, n)} \u2192 ${fixed(b, n)}`;
    return [
      h("h4", {}, "Seat by seat, now and with these settings"),
      h("div", { class: "as-tablewrap" }, h("table", { class: "lt-results", id: "st-seat-table" },
        h("thead", {}, h("tr", {}, ["Seat", "Unevenness", "Deepest hole (dB)", "Highest peak (dB)", "Bass level"].map((t) => h("th", {}, t)))),
        h("tbody", {}, r.seats.map((s) => {
          const change = s.then.level_db - s.now.level_db;
          return h("tr", { dataset: { seat: s.id } }, h("td", {}, s.name[0].toUpperCase() + s.name.slice(1), s.counts ? "" : h("span", { class: "muted small" }, s.id === "check" ? " (check only)" : " (not counted)")), h("td", {}, both(s.now.unevenness, s.then.unevenness, 1)), h("td", {}, `${both(s.now.hole_db, s.then.hole_db)} at ${fixed(s.then.hole_hz, 0)} Hz`), h("td", {}, `${both(s.now.peak_db, s.then.peak_db)} at ${fixed(s.then.peak_hz, 0)} Hz`), h("td", {}, `${change > 0 ? "+" : ""}${fixed(change)} dB`));
        })))),
      h("p", { class: "muted small" }, "Holes and peaks are between 20 and 80 Hz, compared with that seat\u2019s own average, for the worst of all sounds (left, right and, in movies, the LFE). The search also counts how fast the bass dies away, so one number can get a little worse while the whole gets better."),
      r.check_note ? h("p", { class: r.check_ok ? "note good" : "note warn", id: "st-check-seat" }, r.check_note[0].toUpperCase() + r.check_note.slice(1)) : null,
    ];
  }

  // ------------------------------------------------------------------ 7. REW
  const selects = {};
  for (const [id, label] of [["cmp", "REW sweep of this sub"], ["left", "Left main speaker"], ["right", "Right main speaker"], ["sub", "The sub that was measured both ways"], ["sub2", "A second sub, to check the timing"]]) {
    selects[id] = h("select", { id: `st-rew-${id}`, "aria-label": label }, h("option", { value: "" }, "Connect to REW first"));
  }
  const rewOut = h("div", { id: "st-rew-out" });
  let mainsAt = "seat"; // the place whose main speaker sweeps are being added
  let rewList = [];
  const atSeat = () => view?.positions.find((p) => p.id === mainsAt);
  const placeName = (p) => p?.place?.name || (p ? p.label[0].toUpperCase() + p.label.slice(1) : "");
  /** The label for a sweep at that place, on REW Sweeps as well. */
  const labelFor = () => {
    const p = atSeat();
    if (!p || p.id === "seat") return {};
    return { position: "other", place: placeName(p), mic: p.place ? { x: p.place.x, y: p.place.y } : null, where: `at: ${placeName(p)}` };
  };
  const fillMains = () => {
    const place = mainsAt === "seat" ? undefined : placeName(atSeat());
    populateRewSelect(selects.left, rewList, { want: { speaker: ["left_main"], fir: false, place } });
    populateRewSelect(selects.right, rewList, { want: { speaker: ["right_main"], fir: false, place } });
  };
  const connector = createRewConnector({ idPrefix: "st-rew", onLoaded: (list) => {
    rewList = list;
    fillMains();
    populateRewSelect(selects.cmp, list);
    populateRewSelect(selects.sub, list);
    populateRewSelect(selects.sub2, list, { optional: true });
  } });

  const rewId = (id) => (id.includes("_") ? `sub:${id.replace(/_(left|right)$/, ":$1")}` : "rear"); // "bus2_left" is "sub:bus2:left" there

  function rew() {
    const seat = view.positions[0];
    if (!seat.done) return null;
    const subs = (id) => h("select", { id, "aria-label": "Subwoofer" }, seat.sweeps.map((q) => h("option", { value: q.id }, q.label)));
    const which = subs("st-rew-which");
    const field = (label, control) => h("label", { class: "field" }, h("span", { class: "field-label" }, label), control);
    const url = () => connector.getUrl();
    return block(
      "7. REW (optional)",
      view.rew_sent ? `${view.rew_sent} sweeps sent` : "",
      h("p", {}, "Works with the free version of REW. Open REW on the theater PC, Preferences, API, Start."),
      connector.el,
      h("div", { class: "btnrow" }, button("Send Hydra\u2019s sweeps to REW", async () => { const res = await act("rew/send", { rew_url: url() }); if (res) toast(`${res.sent} sweeps sent to REW.`); }, { id: "st-rew-send" })),
      h("details", {}, h("summary", {}, "Compare one sub with a REW sweep"), h("p", { class: "muted small" }, "Sweep one sub by hand in REW, with Room EQ off and the microphone in the same place."), h("div", { class: "fields" }, field("Subwoofer", which), sweepField("REW sweep of it", selects.cmp, connector, () => ({ speaker: rewId(which.value) }))), h("div", { class: "btnrow" }, button("Compare", async () => {
        const res = await act("rew/compare", { rew_url: url(), uuid: selects.cmp.value, target: which.value });
        if (res) clear(rewOut, h("p", { class: res.matches ? "note" : "note warn" }, res.matches ? `They match: at most ${fixed(res.worst_db)} dB apart between 20 and 100 Hz.` : `They are up to ${fixed(res.worst_db)} dB apart between 20 and 100 Hz. Same microphone place, and only this sub playing?`));
      }, { id: "st-rew-compare" }))),
      mainsGuide(url),
      rewOut
    );
  }

  const redrawRew = () => { delete drawn.rew; draw(); };

  /** Which sweeps of the main speakers Hydra needs, how to take them, and where to hand them over. */
  function mainsGuide(url) {
    const measured = view.positions.filter((p) => p.done && p.id !== "check");
    if (!measured.some((p) => p.id === mainsAt)) mainsAt = "seat";
    const here = atSeat();
    const both = h("select", { id: "st-rew-both", "aria-label": "Subwoofer" }, here.sweeps.map((q) => h("option", { value: q.id }, q.label)));
    const both2 = h("select", { id: "st-rew-both2", "aria-label": "Second subwoofer" }, here.sweeps.map((q, i) => h("option", { value: q.id, selected: i === 1 }, q.label)));
    const field = (label, control) => h("label", { class: "field" }, h("span", { class: "field-label" }, label), control);
    const state = (p) => (!p.done ? "Measure the subs there first" : view.mains_old?.includes(p.id) ? "Take them again: the woofers\u2019 crossover or EQ was changed" : view.mains.includes(p.id) ? (view.mains_before_sweeps?.includes(p.id) ? "Added, but the subs were measured there again later. If the microphone was not at exactly the same place, take these again." : "Added") : "Missing");
    const seat = view.positions.find((p) => p.id === "seat");
    const second = view.positions.find((p) => p.id === "second");
    const others = measured.filter((p) => p.id === "left" || p.id === "right");
    const extra = measured.filter((p) => ["front", "back", "up", "down"].includes(p.id));
    const row = (use, p) => h("tr", { dataset: { mains: p.id } }, h("td", {}, use), h("td", {}, placeName(p)), h("td", {}, state(p)));
    const sub = here.sweeps.find((q) => q.id === view.positions[0].sweeps[0]?.id)?.label || "one subwoofer";
    const sweep = (name, on, off) => h("tr", {}, h("td", {}, h("strong", {}, name)), h("td", {}, on), h("td", {}, off));
    return h(
      "details",
      { id: "st-mains-guide", open: Boolean(document.getElementById("st-mains-guide")?.open) }, // a redraw keeps it as it is
      h("summary", {}, "Add your main speaker sweeps (tunes the front bass up to 80 Hz)"),
      h("p", {}, "Hydra never plays your woofers and tweeters, so you take these sweeps by hand in REW. Without them, Hydra makes the front bass even up to 55 Hz only. The LFE in movies does not need them."),
      h("h4", {}, "Where they are needed"),
      h("table", { class: "lt-results", id: "st-mains-needed" }, h("thead", {}, h("tr", {}, ["For", "Microphone at", "Status"].map((t) => h("th", {}, t)))), h("tbody", {}, row("Music, and movies for one", seat), row("Movies for two, also here", second), others.map((p) => row("One listener, because you measured here too", p)), extra.map((p) => row("MIMO-EQ, because you measured here too", p)))),
      h("h4", {}, "Three sweeps at each place"),
      h("table", { class: "lt-results", id: "st-mains-sweeps" }, h("thead", {}, h("tr", {}, ["Sweep", "Amplifiers on", "Amplifiers off"].map((t) => h("th", {}, t)))), h("tbody", {},
        sweep("1. Left main speaker", "Woofers and tweeters", "Every subwoofer, the rear one too"),
        sweep("2. Right main speaker", "Woofers and tweeters", "Every subwoofer, the rear one too"),
        sweep(`3. One subwoofer alone, for example ${sub}`, "That subwoofer and the tweeters", "Woofers and all other subwoofers"),
        sweep("4. For MIMO-EQ: a second subwoofer alone", "That subwoofer and the tweeters", "Woofers and all other subwoofers"))),
      h("p", { class: "muted small" }, "The third sweep ties REW\u2019s time and level to Hydra\u2019s. The tweeters must be on in all of them, for REW\u2019s timing chirp. The fourth is only needed for MIMO-EQ: it proves that the timing is right."),
      h("h4", {}, "Settings in REW"),
      h("ul", { id: "st-mains-settings" }, [
        "Range 15 to 300 Hz, the same as Hydra\u2019s own sweeps. Full range is not needed.",
        "Timing: the acoustic timing reference, with the same reference speaker for all of them, the left and the right sweep included.",
        "The same level and the same length for all of them. Length 512k, or 256k with 2 repetitions.",
        "Room EQ off in Hydra. Do not change delays, levels or crossovers until the sweeps are added.",
        "The microphone exactly where it stood for Hydra\u2019s own sweeps of that place. Best: take these right after them, without moving it. Press Resume music first (it switches 48V off), then move only the microphone\u2019s plug.",
        "Turn the tweeter amplifier off again before the next Hydra sweeps.",
      ].map((t) => h("li", {}, t))),
      h("h4", {}, "All places at once"),
      h("p", {}, "Take the sweeps at every place first, then hand them all over with one button. Hydra has to know what each sweep is. There are two ways, and you can mix them:"),
      h("ul", {},
        h("li", {}, h("strong", {}, "Click. "), "On ", h("a", { href: "#/calibrate/rew" }, "REW Sweeps"), ", choose the speaker and the microphone\u2019s place of each sweep, in the list or on the floor plan. Click the microphone\u2019s place in step 5 here as well, so that both are the same spot. Higher and lower look the same on a floor plan: name those."),
        h("li", {}, h("strong", {}, "Name. "), "Give the sweep in REW the name from this table. Capital letters do not matter, and a take number at the end (t1, t2) is fine.")),
      h("p", { class: "muted small" }, "Of two sweeps of the same thing the newer one counts."),
      h("table", { class: "lt-results", id: "st-rew-names" }, h("thead", {}, h("tr", {}, ["Microphone at", "Sweeps, by their names", ""].map((t) => h("th", {}, t)))), h("tbody", {}, view.rew_names.map((p) => {
        const got = rewAll?.places?.find((q) => q.position === p.position);
        const done = rewAll?.rows?.find((q) => q.position === p.position);
        return h("tr", { dataset: { names: p.position } }, h("td", {}, p.name[0].toUpperCase() + p.name.slice(1)), h("td", {}, p.names.map((n) => h("div", {}, h("code", {}, n), got ? (got.missing.includes(n) ? " \u2013 missing" : " \u2713") : ""))), h("td", {}, got?.found.length ? h("div", { class: "muted small" }, `Found: ${got.found.join(", ")}`) : null, done ? `${done.ok ? "Added. " : "Not added. "}${done.text}` : got ? (got.ready ? (got.missing.length ? "Can be added, but not good enough for MIMO-EQ" : "Complete") : "Not complete") : ""));
      }))),
      h("div", { class: "btnrow" },
        button("Look in REW", async () => { const res = await act("rew/find", { rew_url: url() }); if (res) { rewAll = { places: res.places }; redrawRew(); } }, { id: "st-rew-find", off: !view.rew_names.length }),
        button("Add all places", async () => {
          const res = await act("rew/mains-all", { rew_url: url() });
          if (!res) return;
          rewAll = { rows: res.rows };
          redrawRew();
          const n = res.rows.filter((r) => r.ok).length;
          toast(`${n} of ${res.rows.length} places added.${res.ok ? "" : " The table says why the others were not."}`, res.ok ? "info" : "error");
        }, { id: "st-rew-all", primary: true, off: !view.rew_names.length })),
      h("h4", {}, "Or one place by hand"),
      h("div", { class: "fields" },
        field("Microphone was at", h("select", { id: "st-rew-at", onchange: (e) => { mainsAt = e.target.value; for (const id of ["left", "right", "sub", "sub2"]) { selects[id].dataset.picked = ""; selects[id].value = ""; } fillMains(); delete drawn.rew; draw(); } }, measured.map((p) => h("option", { value: p.id, selected: p.id === mainsAt }, placeName(p))))),
        sweepField("1. Left main speaker", selects.left, connector, () => ({ speaker: "left_main", fir: false, ...labelFor() })),
        sweepField("2. Right main speaker", selects.right, connector, () => ({ speaker: "right_main", fir: false, ...labelFor() })),
        sweepField("3. Subwoofer alone", selects.sub, connector, () => ({ speaker: rewId(both.value), fir: false, ...labelFor() })),
        field("Which subwoofer that is", both),
        sweepField("4. Second subwoofer alone (for MIMO-EQ)", selects.sub2, connector, () => ({ speaker: rewId(both2.value), fir: false, ...labelFor() })),
        field("Which subwoofer that is", both2)),
      view.profiles.length ? h("p", { class: "muted small" }, "Press Add them while the DSP profile is in use in which you took the sweeps.") : null,
      h("div", { class: "btnrow" }, button("Add them", async () => {
        const res = await act("rew/mains", { rew_url: url(), left: selects.left.value, right: selects.right.value, sub: selects.sub.value, target: both.value, position: mainsAt, ...(selects.sub2.value ? { sub2: selects.sub2.value, target2: both2.value } : {}) });
        if (res) toast(res.warnings?.[0] || `The main speakers at ${placeName(atSeat())} are included now. Press Find the best settings again.`);
      }, { id: "st-rew-mains" }))
    );
  }

  // ------------------------------------------------------------------ 8. MIMO-EQ
  function mimoEq() {
    const m = view.mimo;
    if (!m) return null;
    const idle = !["sweeping", "starting", "ending", "noise"].includes(view.stage);
    const searching = m.search && !m.search.error;
    const use = () => mimoAsk.use || m.outputs.map((o) => o.id);
    const r = m.result;
    const good = m.places.filter((p) => p.done && !p.problem).length;
    const pick = (id, label, key, rows) => h("label", { class: "field" }, h("span", { class: "field-label" }, label), h("select", { id, onchange: (e) => { mimoAsk[key] = e.target.value; } }, rows.map(([v, text]) => h("option", { value: v, selected: v === mimoAsk[key] }, text))));
    const turn = async (on) => {
      let res = await act("mimo/switch", { on });
      if (res && res.ok === false) {
        if (!window.confirm(`${res.text}\n\nGo on?`)) return;
        res = await act("mimo/switch", { on, sure: true });
      }
      if (res) toast(res.warning || (on ? "MIMO-EQ plays for streamed music now." : "The normal tuning plays again."), res.warning ? "error" : "info");
    };
    const row = (name, n) => (n ? h("tr", {}, h("td", {}, name), h("td", {}, fixed(n.unevenness, 1)), h("td", {}, fixed(n.late_db)), h("td", {}, `${n.level_db - r.now.level_db > 0 ? "+" : ""}${fixed(n.level_db - r.now.level_db)} dB`)) : null);
    const isNew = r && r.made_at !== m.made_at;
    return block(
      "8. MIMO-EQ for music (optional)",
      searching ? "Finding the filters\u2026" : m.plays ? "Playing" : m.on ? "On, but not playing" : m.made || r ? "Off" : "",
      h("p", {}, "Every subwoofer gets one filter from the left and one from the right signal, so that together they make the bass even and let it die away fast. It replaces the subs\u2019 delays, crossover and EQ cuts from step 6, for streamed music only. Movies and the line input keep the normal tuning. Your main speakers are not filtered; they only play a little later."),
      m.problem ? h("p", { class: "note warn", id: "st-mimo-problem" }, m.problem) : null,
      h("h4", {}, "Places around the main seat"),
      h("ul", { class: "checks", id: "st-mimo-places" }, m.places.map((p) => h("li", { class: `check ${p.done && !p.problem ? "ok" : p.done ? "bad" : "na"}` }, h("span", { class: "mark", "aria-hidden": "true" }, p.done && !p.problem ? "\u2713" : "\u2013"), h("span", {}, `${p.name[0].toUpperCase()}${p.name.slice(1)}${p.done ? (p.problem ? `: ${p.problem}` : "") : ": not measured"}`)))),
      h("p", { class: "muted small" }, `Each place needs Hydra\u2019s sweeps (step 5) and your REW sweeps of the main speakers (step 7). ${good} of 7 ready. Three are the least for a result that Hydra can test, five to seven are better.`),
      h("div", { class: "btnrow" }, m.outputs.map((o) => h("label", { class: "st-check" }, h("input", { type: "checkbox", checked: use().includes(o.id), dataset: { mimo: o.id }, onchange: (e) => { mimoAsk.use = e.target.checked ? [...use(), o.id] : use().filter((x) => x !== o.id); } }), ` ${o.name}`))),
      h("div", { class: "fields" },
        pick("st-mimo-strength", "How strongly", "strength", [["gentle", "Gentle"], ["normal", "Normal"], ["strong", "Strong"]]),
        pick("st-mimo-lead", "Main speakers play later by", "lead", [["15", "15 ms"], ["30", "30 ms"], ["50", "50 ms"]]),
        pick("st-mimo-bass", "Bass level", "bass", [["-3", "3 dB less than now"], ["0", "As now"], ["3", "3 dB more than now"]])),
      h("p", { class: "muted small" }, "A Raspberry Pi 5 needs about half a minute for 3 places and under 2 minutes for 7, because Hydra also finds the filters once without each place, to test them there. Music can go on playing, and you can leave this page."),
      searching
        ? h("div", { id: "st-mimo-search" }, h("progress", { id: "st-mimo-bar", max: 1, value: 0, "aria-label": "Finding the filters" }), h("p", { class: "small", id: "st-mimo-working" }, h("span", { class: "st-spin", "aria-hidden": "true" }), h("span", { id: "st-mimo-how-far", role: "status" }, "Working\u2026")), h("div", { class: "btnrow" }, button("Cancel", () => act("mimo/cancel"), { id: "st-mimo-cancel" })))
        : h("div", { class: "btnrow" }, button("Find the filters", () => act("mimo/find", { use: use(), strength: mimoAsk.strength, lead_ms: Number(mimoAsk.lead), bass_db: Number(mimoAsk.bass) }), { id: "st-mimo-find", primary: !r, off: !idle || Boolean(m.problem) })),
      m.search?.error ? h("p", { class: "note bad", id: "st-mimo-failed" }, `The search did not finish: ${m.search.error}`) : null,
      r
        ? [
            r.warnings.map((w) => h("p", { class: "note warn" }, w)),
            h("table", { class: "lt-results", id: "st-mimo-result" }, h("thead", {}, h("tr", {}, ["", "Unevenness", "Late bass (dB)", "Bass level"].map((t) => h("th", {}, t)))), h("tbody", {}, row("Normal tuning", r.now), row("With MIMO-EQ", r.then), row("With MIMO-EQ, tested", r.untested))),
            h("p", { class: "muted small" }, r.untested ? "Tested: each place was left out once while the filters were found, then used to check them. That is what to expect a little beside the measured places. Lower unevenness is better; for late bass, a more negative number is better." : "Lower unevenness is better; for late bass, a more negative number is better."),
            r.spread_db ? h("p", { class: "small" }, `Difference between the places: ${fixed(r.spread_db.now)} dB with the normal tuning, ${fixed(r.spread_db.then)} dB with MIMO-EQ.`) : null,
            r.at_limit?.length ? h("p", { class: "small" }, `At its limit: ${r.at_limit.join(", ")}. Hydra never asks a subwoofer for more than 3 dB above what plain music asks, and the rear one for nothing above it.`) : null,
            bassChart(r.curves.freqs_hz, [[r.curves.now_left, "#8b949e", "Normal, left"], [r.curves.then_left, "#39c5cf", "MIMO-EQ, left"], [r.curves.now_right, "#d29922", "Normal, right"], [r.curves.then_right, "#bc8cff", "MIMO-EQ, right"]], "Bass at the main seat with the normal tuning and with MIMO-EQ"),
            m.result_old ? h("p", { class: "note warn", id: "st-mimo-old" }, "The sweeps or a speaker setting changed after these filters were found. Find them again.") : null,
          ]
        : null,
      m.on && !m.plays ? h("p", { class: "note warn", id: "st-mimo-why" }, `The normal tuning plays now. ${m.why_not || "MIMO-EQ plays again with the music profile."}`) : null,
      m.made || r
        ? h("div", { class: "btnrow st-after" },
            button(isNew ? "Use these filters" : "MIMO-EQ on", () => turn(true), { id: "st-mimo-on", primary: Boolean(isNew), off: !idle || (isNew ? m.result_old || r.better === false : m.on) }),
            button("Normal tuning", () => turn(false), { id: "st-mimo-off", off: !idle || !m.on }),
            h("span", { class: "muted small" }, "Switch between the two while music plays to compare them. One can be a little louder; Hydra asks first when it would be more than 1 dB."))
        : null,
      m.made || r ? checkFilters(m) : null,
      m.made || r ? mimoRoomEq(m, idle) : null
    );
  }

  /** The search tells how far it is twice a second; only these two are changed then. */
  function searchProgress() {
    const s = view.mimo?.search;
    const bar = document.getElementById("st-mimo-bar");
    if (!s || s.error || !bar) return;
    bar.value = s.done;
    const left = s.done > 0.05 ? Math.round((s.seconds * (1 - s.done)) / s.done) : null;
    const time = (n) => (n < 90 ? `${n} s` : `${Math.round(n / 60)} min`);
    const what = !s.part ? "Getting ready" : s.part === 1 ? "Finding the filters" : `Testing without place ${s.part - 1} of ${s.parts - 1}`;
    const stuck = s.quiet_s >= 30;
    document.getElementById("st-mimo-working").classList.toggle("st-stuck", stuck);
    if (stuck) {
      document.getElementById("st-mimo-how-far").textContent = `No step for ${time(s.quiet_s)}. The box may be very busy. If this goes on for some minutes, press Cancel and start again.`;
      return;
    }
    document.getElementById("st-mimo-how-far").textContent = `Working: ${what[0].toLowerCase()}${what.slice(1)}. ${Math.round(s.done * 100)}% after ${time(s.seconds)}${left === null ? "" : `, about ${time(left)} to go`}.`;
  }

  /** All subs together through the real filters, against what was worked out. */
  function checkFilters(m) {
    const c = m.check;
    const latest = m.result?.made_at || m.made_at;
    return [
      h("h4", {}, "Check the filters with a sweep"),
      h("p", { class: "small" }, "Hydra plays the subwoofers through the real filter files and compares the main seat with what was worked out. The main speakers stay silent. It works before you switch MIMO-EQ on. The session must be open (step 1), and the microphone must stand where it stood for the main seat."),
      h("div", { class: "btnrow" }, button("Check with a sweep", () => act("mimo/check"), { id: "st-mimo-check", off: view.stage !== "ready" || Boolean(m.check_problem) || Boolean(m.search && !m.search.error) })),
      m.check_problem ? h("p", { class: "muted small", id: "st-mimo-check-problem" }, m.check_problem) : null,
      c ? h("p", { class: c.matches ? "note" : "note warn", id: "st-mimo-check-result" }, `${c.made_at === latest ? "" : "Of older filters: "}${c.matches ? "It matches" : "It does not match"}: between 22 and 80 Hz the left sound is ${c.left.difference_db} dB and the right sound ${c.right.difference_db} dB from what was worked out. ${c.matches ? "" : "Was the microphone, a subwoofer or an amplifier\u2019s knob moved since the sweeps? Then measure again. If not, stay with the normal tuning."}`) : null,
    ];
  }

  /** A Room EQ made for one tuning is wrong in the bass for the other. */
  function mimoRoomEq(m, idle) {
    return [
      h("h4", {}, "Room EQ while MIMO-EQ plays"),
      h("p", { class: "small" }, "A Room EQ made with the normal tuning does not fit the bass of MIMO-EQ. Make a second one with MIMO-EQ on, then choose it here. Hydra changes over by itself: the normal Room EQ comes back with the normal tuning, for movies and for the line input."),
      h("div", { class: "fields", id: "st-mimo-room-eq" }, m.room_eq_outputs.map((o) => {
        const now = m.room_eq[o.id] || "";
        const gone_ = now && now !== "off" && !m.presets.some((p) => p.id === now);
        const rows = [["", `Normal one (${o.normal || "off"})`], ["off", "Off"], ...m.presets.map((p) => [p.id, p.name]), ...(gone_ ? [[now, "Off: the chosen preset was deleted"]] : [])];
        return h("label", { class: "field" }, h("span", { class: "field-label" }, o.name), h("select", { dataset: { roomEq: o.id }, disabled: !idle || sending, onchange: async (e) => {
          const res = await act("mimo/room-eq", { room_eq: { [o.id]: e.target.value } });
          if (res) toast(res.warning || "Saved.", res.warning ? "error" : "info");
        } }, rows.map(([v, text]) => h("option", { value: v, selected: v === now }, text))));
      })),
      Object.values(m.room_eq).length === 0 && m.room_eq_outputs.some((o) => o.normal) ? h("p", { class: "note", id: "st-mimo-room-eq-note" }, "Until you have made one for MIMO-EQ, choose Off here for a fair comparison: your present Room EQ was made for the normal tuning.") : null,
    ];
  }

  const onKey = (e) => {
    if (e.key === "Escape" && (view?.holding || view?.running)) {
      e.preventDefault();
      stop();
    }
  };
  document.addEventListener("keydown", onKey);
  poll();
  let timer = null;
  const loop = async () => {
    await poll();
    if (!gone) timer = setTimeout(loop, open() || view?.running || (view?.mimo?.search && !view.mimo.search.error) ? 500 : 2000);
  };
  timer = setTimeout(loop, 500);
  return () => {
    gone = true;
    clearTimeout(timer);
    document.removeEventListener("keydown", onKey);
    // Leaving the page while something plays: stop now, not after the 15 seconds.
    if (view && ["noise", "sweeping", "starting"].includes(view.stage)) api(at("stop"), { method: "POST", body: {} }).catch(() => {});
  };
}
