// Configure -> Output & DSP -> Multichannel (2 in / 6 out).
//
// Off by default: the block shows one switch and the page stays 1 in / 1 out. When on, it edits
// the multichannel device, the clock, up to six output buses and the 2 x N routing grid.
// Edits are one pending change ("multichannel": the whole draft) applied by the Apply bar
// (section "multichannel" of POST /api/v2/apply); the draft is checked as you edit.

import { get, post, put } from "../../core/api.js";
import { cachedDevices, loadDevices, resetAudioInfo } from "../../core/audio-info.js";
import { clear, h, toast } from "../../core/dom.js";
import { help } from "../../core/forms.js";
import { setValue } from "../../core/pending.js";
import { featureAvailable, state } from "../../core/store.js";

export const MC_PATH = "multichannel";
export const INPUTS = [
  ["input_a", "A", "Streaming sources"],
  ["input_b", "B", "Line / S/PDIF / USB input"],
];
const MAX_BUSES = 6;
const RATES = [44100, 48000, 88200, 96000, 176400, 192000];
const BUS_FIELDS = ["id", "name", "eq_enabled", "eq_preset_id", "transport", "channel_offset", "trim_db", "delay_ms", "polarity_inverted", "muted", "aes67_multicast_group", "aes67_port", "aes67_stream_name", "crossover_role", "xo_highpass", "xo_lowpass", "safety_cap_uf", "driver_impedance_ohms", "mono", "speaker_eq", "lfe", "lfe_lowpass_hz"];
export const ROLES = [
  ["none", "Not part of a crossover"],
  ["tweeter", "Tweeter"],
  ["midrange", "Midrange"],
  ["woofer", "Woofer"],
  ["subwoofer", "Subwoofer"],
];
export const TWEETER_MIN_HPF_HZ = 500;
const XO_OFF = () => ({ enabled: false, kind: "LinkwitzRiley", order: 4, freq: 2000 });
const LOW_CUT_MIN_HZ = 15;
const LOW_CUT_MIN_ORDER = 3;
const MAX_SPEAKER_BANDS = 10;
const BAND_TYPES = [["Peaking", "Peak"], ["LowShelf", "Low shelf"], ["HighShelf", "High shelf"], ["Lowpass", "Low-pass"], ["Highpass", "High-pass"]];
const SPEAKER_OFF = () => ({ enabled: false, low_cut: { enabled: false, kind: "Butterworth", order: 3, freq: LOW_CUT_MIN_HZ }, bands: [], left_delay_ms: 0, right_delay_ms: 0, require_low_cut: false });
const DEFAULTS = { xo_highpass: XO_OFF, xo_lowpass: XO_OFF, crossover_role: () => "none", safety_cap_uf: () => 0, driver_impedance_ohms: () => 4, mono: () => false, speaker_eq: SPEAKER_OFF, lfe: () => false, lfe_lowpass_hz: () => 120 };

/** The saved settings in the shape PUT /api/v2/multichannel takes. */
export function savedDraft(cfg = state.config) {
  return structuredClone({
    multichannel: cfg?.multichannel || { enabled: false, matrix: { input_a: ["bus1"], input_b: ["bus1"] } },
    buses: (cfg?.outputs || []).map((b) => Object.fromEntries(BUS_FIELDS.map((k) => [k, b[k] ?? DEFAULTS[k]?.() ?? b[k]]))),
  });
}

/** The draft being edited: the pending one, else the saved one. */
export function currentDraft() {
  const p = state.pending.get(MC_PATH);
  return p ? structuredClone(p.value) : savedDraft();
}

/** One line for the Apply bar. */
export function describeDraft(d) {
  if (!d?.multichannel?.enabled) {
    const main = d?.buses?.[0];
    const own = [main?.mono ? "mono" : null, main?.speaker_eq?.enabled ? "speaker EQ" : null].filter(Boolean);
    return `off (1 in / 1 out)${own.length ? `, ${own.join(" + ")}` : ""}`;
  }
  const routed = (id) => (d.multichannel.matrix[id] || []).length;
  const xo = d.buses.filter((b) => b.crossover_role && b.crossover_role !== "none").length;
  return `on, ${d.buses.length} bus${d.buses.length === 1 ? "" : "es"}${xo ? ` (${xo} in a crossover)` : ""}, A\u2192${routed("input_a")} B\u2192${routed("input_b")}`;
}

function commit(d) {
  // Back to exactly what is saved: no pending change.
  if (JSON.stringify(d) === JSON.stringify(savedDraft())) setValue(MC_PATH, state.config?.multichannel);
  else setValue(MC_PATH, d);
}

function nextBusId(d) {
  for (let i = 2; i <= MAX_BUSES; i++) if (!d.buses.some((b) => b.id === `bus${i}`)) return `bus${i}`;
  return null;
}

function freePair(d) {
  const used = new Set(d.buses.filter((b) => b.transport === "local").map((b) => b.channel_offset));
  for (let o = 0; o + 1 < (d.multichannel.device_channels || 8); o += 2) if (!used.has(o)) return o;
  return 0;
}

const field = (label, control, hint) => h("label", { class: "field" }, h("span", { class: "field-label" }, label, hint ? help(hint) : null), control);

function input(type, valueNow, onChange, attrs = {}) {
  const el = h("input", { type, value: valueNow ?? "", ...attrs });
  el.addEventListener("change", () => onChange(type === "number" ? Number(el.value) : el.value));
  return el;
}

function checkbox(checked, onChange, attrs = {}) {
  const el = h("input", { type: "checkbox", checked: Boolean(checked), ...attrs });
  el.addEventListener("change", () => onChange(el.checked));
  return el;
}

function choose(options, current, onChange, attrs = {}) {
  const el = h("select", attrs, options.map(([v, l]) => h("option", { value: String(v), selected: String(v) === String(current ?? "") }, l)));
  el.addEventListener("change", () => onChange(el.value));
  return el;
}

/** Why protection would mute this bus (same rules as the server), or "". */
export function safetyReason(bus) {
  if (!bus.crossover_role || bus.crossover_role === "none") return "";
  const hp = bus.xo_highpass || {};
  const lp = bus.xo_lowpass || {};
  if (bus.crossover_role === "tweeter") {
    if (!hp.enabled) return "no high-pass filter";
    if (Number(hp.freq) < TWEETER_MIN_HPF_HZ) return `high-pass at ${hp.freq} Hz is below ${TWEETER_MIN_HPF_HZ} Hz`;
    return "";
  }
  return hp.enabled || lp.enabled ? "" : "no crossover filter";
}

/** Why the low-cut protection would mute this output (same rules as the server), or "". */
export function lowCutReason(bus) {
  const eq = bus.speaker_eq || SPEAKER_OFF();
  const boosts = eq.enabled && (eq.bands || []).some((b) => b.enabled !== false && b.gain >= 3 && (b.type === "LowShelf" || (b.type === "Peaking" && b.freq < 40)));
  if (!eq.require_low_cut && !boosts && !(bus.lfe && bus.crossover_role === "subwoofer")) return "";
  const cuts = (f) => f?.enabled && Number(f.freq) >= LOW_CUT_MIN_HZ && Number(f.order) >= LOW_CUT_MIN_ORDER;
  if (eq.enabled && cuts(eq.low_cut)) return "";
  if ((bus.crossover_role || "none") !== "none" && cuts(bus.xo_highpass)) return "";
  return `no low cut at ${LOW_CUT_MIN_HZ} Hz or above, ${LOW_CUT_MIN_ORDER * 6} dB/oct or steeper`;
}

/** The speaker on this output: mono, speaker EQ and the low-cut protection. */
function speakerSection(bus, edit) {
  const eq = { ...SPEAKER_OFF(), ...bus.speaker_eq };
  const set = (fn) => edit((x) => { const b = x.buses.find((y) => y.id === bus.id); b.speaker_eq = { ...SPEAKER_OFF(), ...b.speaker_eq }; fn(b.speaker_eq); });
  const num = (label, valueNow, onChange, attrs, unit) =>
    h("span", { class: "with-unit" }, input("number", valueNow, onChange, { "aria-label": `${bus.name} ${label}`, ...attrs }), unit ? h("span", { class: "unit" }, unit) : null);
  const cut = { ...SPEAKER_OFF().low_cut, ...eq.low_cut };
  const cutSet = (fn) => set((x) => { x.low_cut = { ...SPEAKER_OFF().low_cut, ...x.low_cut }; fn(x.low_cut); });
  const bandRow = (band, i) => {
    const bandSet = (k, v) => set((x) => { x.bands[i][k] = v; });
    const gained = band.type !== "Lowpass" && band.type !== "Highpass";
    return h(
      "div",
      { class: "xo-fields", dataset: { spkBand: `${bus.id}:${i}` } },
      choose(BAND_TYPES, band.type, (v) => bandSet("type", v), { "aria-label": `${bus.name} filter ${i + 1} type` }),
      num(`filter ${i + 1} frequency`, band.freq, (v) => bandSet("freq", Math.max(10, Math.min(24000, v || 1000))), { min: 10, max: 24000, step: 1 }, "Hz"),
      gained ? num(`filter ${i + 1} gain`, band.gain, (v) => bandSet("gain", Math.max(-24, Math.min(12, v || 0))), { min: -24, max: 12, step: 0.5 }, "dB") : null,
      num(`filter ${i + 1} Q`, band.q, (v) => bandSet("q", Math.max(0.1, Math.min(20, v || 0.707))), { min: 0.1, max: 20, step: 0.1 }, "Q"),
      choose([["both", "Both"], ["left", "Left"], ["right", "Right"]], band.channel, (v) => bandSet("channel", v), { "aria-label": `${bus.name} filter ${i + 1} channel` }),
      bus.crossover_role === "subwoofer" && band.type === "Peaking" && band.gain <= 0
        ? h("label", { class: "xo-on small", title: "For the room, not the speaker. The next Subwoofer Tuning replaces it, and a DSP profile can have its own." }, checkbox(band.room_cut, (v) => bandSet("room_cut", v), { dataset: { roomCut: `${bus.id}:${i}` } }), " Room cut")
        : null,
      h("button", { class: "btn btn-sm", type: "button", "aria-label": `${bus.name} remove filter ${i + 1}`, onclick: () => set((x) => { x.bands.splice(i, 1); }) }, "Remove")
    );
  };
  const reason = lowCutReason(bus);
  const pc = state.config?.profiles;
  const own = pc?.enabled && bus.crossover_role === "subwoofer" ? pc.profiles.find((p) => p.id === pc.active_id && p.own_subs) : null;
  return h(
    "div",
    { class: "xo-section spk-section", dataset: { speaker: bus.id } },
    h(
      "div",
      { class: "fields" },
      field("Mix to mono", checkbox(bus.mono, (v) => edit((x) => { x.buses.find((y) => y.id === bus.id).mono = v; }), { dataset: { busMono: bus.id } }), "Both channels of this output play (left + right) / 2, for subwoofers. Check the level again after turning it on."),
      bus.crossover_role === "subwoofer"
        ? field("Plays the LFE in movies", checkbox(bus.lfe, (v) => edit((x) => { x.buses.find((y) => y.id === bus.id).lfe = v; }), { dataset: { busLfe: bus.id } }), "While the line input is the ADAT input with LFE, this output plays the LFE channel, with the low-pass below instead of the crossover's. It must have a low cut (speaker EQ or crossover), or it stays silent. Level and delay are the profile's own; measure the delay again for movies.")
        : null,
      bus.crossover_role === "subwoofer" && bus.lfe
        ? field("LFE low-pass", num("LFE low-pass", bus.lfe_lowpass_hz ?? 120, (v) => edit((x) => { x.buses.find((y) => y.id === bus.id).lfe_lowpass_hz = Math.max(40, Math.min(200, v || 120)); }), { min: 40, max: 200, step: 5 }, "Hz"), "24 dB/oct. The LFE channel goes up to 120 Hz.")
        : null,
      field("Speaker EQ", checkbox(eq.enabled, (v) => set((x) => { x.enabled = v; }), { dataset: { busSpeaker: bus.id } }), "What the speaker itself needs, in any room: low cut, tone correction, delays. Room EQ and its presets do not change it. A DSP profile can only have its own polarity, left/right delays and room cuts, for subwoofers."),
      field("Needs a low cut", checkbox(eq.require_low_cut, (v) => set((x) => { x.require_low_cut = v; }), { dataset: { busNeedsCut: bus.id } }), `For a passive subwoofer: this output stays silent unless a low cut at ${LOW_CUT_MIN_HZ} Hz or above, ${LOW_CUT_MIN_ORDER * 6} dB/oct or steeper, is on.`)
    ),
    eq.enabled
      ? h(
          "div",
          { class: "xo-filters" },
          h(
            "div",
            { class: "xo" },
            h("label", { class: "xo-on" }, checkbox(cut.enabled, (v) => cutSet((f) => { f.enabled = v; }), { dataset: { spkCut: bus.id } }), " Low cut (Butterworth)"),
            cut.enabled
              ? h(
                  "div",
                  { class: "xo-fields" },
                  choose([1, 2, 3, 4, 5, 6, 7, 8].map((o) => [o, `${o * 6} dB/oct`]), cut.order, (v) => cutSet((f) => { f.order = Number(v); f.kind = "Butterworth"; }), { "aria-label": `${bus.name} low cut slope` }),
                  num("low cut frequency", cut.freq, (v) => cutSet((f) => { f.freq = Math.max(10, Math.min(20000, v || LOW_CUT_MIN_HZ)); }), { min: 10, max: 20000, step: 1 }, "Hz")
                )
              : null
          ),
          (eq.bands || []).map(bandRow),
          (eq.bands || []).length < MAX_SPEAKER_BANDS
            ? h("button", { class: "btn btn-sm", type: "button", dataset: { spkAdd: bus.id }, onclick: () => set((x) => { x.bands.push({ channel: "both", type: "Peaking", freq: 100, gain: 0, q: 1, enabled: true }); }) }, "+ Add speaker filter")
            : null,
          h(
            "div",
            { class: "fields" },
            field("Left delay", num("left speaker delay", eq.left_delay_ms, (v) => set((x) => { x.left_delay_ms = Math.max(0, Math.min(100, v || 0)); }), { min: 0, max: 100, step: 0.01 }, "ms")),
            field("Right delay", num("right speaker delay", eq.right_delay_ms, (v) => set((x) => { x.right_delay_ms = Math.max(0, Math.min(100, v || 0)); }), { min: 0, max: 100, step: 0.01 }, "ms"))
          )
        )
      : null,
    own ? h("p", { class: "note", dataset: { ownSubs: bus.id } }, `The profile ${own.name} is in use and has its own polarity, left/right delays and room cuts for this subwoofer. Changes to those stay in ${own.name}. Everything else here is the same in every profile.`) : null,
    reason ? h("p", { class: "note bad", id: `spk-safety-${bus.id}`, role: "alert" }, `Speaker protection: this output is muted \u2014 ${reason}.`) : null
  );
}

function xoControls(bus, key, label, edit) {
  const f = bus[key] || XO_OFF();
  const set = (fn) => edit((x) => { const b = x.buses.find((y) => y.id === bus.id); b[key] = { ...XO_OFF(), ...b[key] }; fn(b[key]); });
  const orders = f.kind === "LinkwitzRiley" ? [2, 4, 6, 8] : [1, 2, 3, 4, 5, 6, 7, 8];
  const slope = (o) => `${o * 6} dB/oct (order ${o})`;
  return h(
    "div",
    { class: "xo", dataset: { xo: `${bus.id}:${key}` } },
    h("label", { class: "xo-on" }, checkbox(f.enabled, (v) => set((x) => { x.enabled = v; }), { dataset: { xoEnabled: `${bus.id}:${key}` } }), ` ${label}`),
    f.enabled
      ? h(
          "div",
          { class: "xo-fields" },
          choose([["LinkwitzRiley", "Linkwitz-Riley"], ["Butterworth", "Butterworth"]], f.kind, (v) => set((x) => { x.kind = v; if (v === "LinkwitzRiley" && x.order % 2) x.order = Math.min(8, x.order + 1); }), { "aria-label": `${label} type`, dataset: { xoKind: `${bus.id}:${key}` } }),
          choose(orders.map((o) => [o, slope(o)]), f.order, (v) => set((x) => { x.order = Number(v); }), { "aria-label": `${label} slope`, dataset: { xoOrder: `${bus.id}:${key}` } }),
          h("span", { class: "with-unit" }, input("number", f.freq, (v) => set((x) => { x.freq = Math.max(10, Math.min(20000, v || 2000)); }), { min: 10, max: 20000, step: 1, "aria-label": `${label} frequency`, dataset: { xoFreq: `${bus.id}:${key}` } }), h("span", { class: "unit" }, "Hz"))
        )
      : null
  );
}

function safetyCapReadout(bus) {
  const capUf = Number(bus.safety_cap_uf) || 0;
  const impOhm = Number(bus.driver_impedance_ohms) || 4;
  if (capUf <= 0 || impOhm <= 0) return null;
  const f3 = 1 / (2 * Math.PI * impOhm * (capUf * 1e-6));
  const hp = bus.xo_highpass || {};
  if (hp.enabled && Number(hp.freq) > 0) {
    const f = Number(hp.freq);
    const ratio = f3 / f;
    const magDb = -10 * Math.log10(1 + ratio * ratio);
    const phaseDeg = (Math.atan(ratio) * 180) / Math.PI;
    const octavesBelow = Math.log2(f / f3);
    const isClear = octavesBelow >= 1.5;
    return h(
      "p",
      { class: `note ${isClear ? "good" : "warn"} small`, id: `xo-cap-note-${bus.id}`, style: "margin:6px 0 0;" },
      `Safety cap (${capUf} \u00b5F / ${impOhm} \u03a9): approx. -3 dB knee at ${Math.round(f3)} Hz. ` +
        `At your ${f} Hz high-pass it adds ${magDb.toFixed(1)} dB and +${phaseDeg.toFixed(1)}\u00b0 phase shift ` +
        (isClear
          ? "(well below the crossover \u2014 transparent)."
          : "(interacts with your active crossover \u2014 verify the combined acoustic response in REW). ") +
        " Approximate (assumes flat nominal impedance; does not replace the software HPF gate)."
    );
  }
  return h(
    "p",
    { class: "note small", id: `xo-cap-note-${bus.id}`, style: "margin:6px 0 0;" },
    `Safety cap (${capUf} \u00b5F / ${impOhm} \u03a9): approx. -3 dB first-order knee at ${Math.round(f3)} Hz (blocks DC & sub-bass; does not replace the software HPF gate).`
  );
}

function safetyCapControls(bus, edit) {
  const role = bus.crossover_role || "none";
  if (role !== "tweeter" && role !== "midrange") return null;
  const capInp = h("input", {
    type: "number",
    min: 0,
    max: 2000,
    step: 0.5,
    value: String(bus.safety_cap_uf ?? 0),
    style: "width:90px;",
    "aria-label": "Series safety cap (microfarads)",
    dataset: { busCap: bus.id },
  });
  capInp.addEventListener("change", () =>
    edit((x) => {
      const b = x.buses.find((y) => y.id === bus.id);
      if (b) b.safety_cap_uf = Math.max(0, Math.min(2000, Number(capInp.value) || 0));
    })
  );
  const impInp = h("input", {
    type: "number",
    min: 1,
    max: 32,
    step: 0.5,
    value: String(bus.driver_impedance_ohms ?? 4),
    style: "width:76px;",
    "aria-label": "Nominal driver impedance (ohms)",
    dataset: { busImp: bus.id },
  });
  impInp.addEventListener("change", () =>
    edit((x) => {
      const b = x.buses.find((y) => y.id === bus.id);
      if (b) b.driver_impedance_ohms = Math.max(1, Math.min(32, Number(impInp.value) || 4));
    })
  );
  return h(
    "div",
    { class: "xo-cap-section", style: "margin-top:8px;" },
    h(
      "div",
      { style: "display:flex;align-items:center;gap:12px;flex-wrap:wrap;" },
      h("label", { class: "inline small" }, "Series safety cap (\u00b5F) ", capInp),
      h("label", { class: "inline small" }, "Driver impedance (\u03a9) ", impInp)
    ),
    safetyCapReadout(bus)
  );
}

function crossoverSection(bus, edit) {
  const role = bus.crossover_role || "none";
  const reason = safetyReason(bus);
  const roleSel = choose(ROLES, role, (v) =>
    edit((x) => {
      const b = x.buses.find((y) => y.id === bus.id);
      // A changed role always starts muted (the server enforces this too).
      if (v !== (b.crossover_role || "none")) b.muted = true;
      b.crossover_role = v;
    }),
    { dataset: { busRole: bus.id } }
  );
  return h(
    "div",
    { class: "xo-section" },
    field("Crossover", roleSel, "Mark the buses of an active crossover (e.g. tweeters and woofers). An output whose role changes, also back to none, is muted until you unmute it. A crossover bus also needs its filter. A tweeter must have a high-pass at or above 500 Hz."),
    role === "none"
      ? null
      : h(
          "div",
          { class: "xo-filters" },
          xoControls(bus, "xo_highpass", "High-pass", edit),
          xoControls(bus, "xo_lowpass", "Low-pass", edit),
          safetyCapControls(bus, edit),
          reason
            ? h("p", { class: "note bad xo-safety", id: `xo-safety-${bus.id}`, role: "alert" }, `${role === "tweeter" ? "Tweeter" : "Crossover"} protection: this bus is muted \u2014 ${reason}.`)
            : bus.muted
              ? h("p", { class: "note xo-muted", id: `xo-safety-${bus.id}` }, "Filter set. The bus is still muted: unmute it when the drivers are connected.")
              : null
        )
  );
}

function busEditor(d, bus, edit, roomEqNote = "Set in the Room EQ block above (Bus 1).") {
  const set = (k, v) => edit((x) => { x.buses.find((b) => b.id === bus.id)[k] = v; });
  const presets = state.config?.eq_presets || [];
  const isMain = bus.id === "bus1";
  const where =
    bus.transport === "aes67"
      ? [
          field("Multicast group", input("text", bus.aes67_multicast_group, (v) => set("aes67_multicast_group", v.trim()), { placeholder: "239.69.30.1", "aria-label": `${bus.name} multicast group` }), "The remote Hydra node listens to this group (Configure \u2192 Sources \u2192 AES67 receiver on that box)."),
          field("Port", input("number", bus.aes67_port, (v) => set("aes67_port", v), { min: 1024, max: 65535 })),
          field("Stream name", input("text", bus.aes67_stream_name, (v) => set("aes67_stream_name", v), { maxlength: 40, placeholder: `Hydra Sound ${bus.name}` })),
        ]
      : [
          field(
            "Channels",
            choose(
              Array.from({ length: Math.max(1, Math.floor((d.multichannel.device_channels || 8) / 2)) }, (_, i) => [i * 2, `${i * 2 + 1}\u2013${i * 2 + 2}`]),
              bus.channel_offset,
              (v) => set("channel_offset", Number(v)),
              { "aria-label": `${bus.name} channels`, dataset: { busChannels: bus.id } }
            )
          ),
        ];
  return h(
    "div",
    { class: "mcbus", dataset: { bus: bus.id } },
    h(
      "div",
      { class: "mcbus-head" },
      input("text", bus.name, (v) => set("name", v.trim() || bus.id), { maxlength: 40, "aria-label": "Bus name", class: "mcbus-name" }),
      h("span", { class: "muted small" }, bus.id),
      isMain ? null : h("button", { class: "btn btn-sm", type: "button", dataset: { removeBus: bus.id }, onclick: () => edit((x) => { x.buses = x.buses.filter((b) => b.id !== bus.id); for (const k of Object.keys(x.multichannel.matrix)) x.multichannel.matrix[k] = x.multichannel.matrix[k].filter((id) => id !== bus.id); }) }, "Remove")
    ),
    h(
      "div",
      { class: "fields" },
      field("Goes to", choose([["local", "Channels on the multichannel device"], ["aes67", "Remote Hydra node (AES67)"]], bus.transport, (v) => edit((x) => { const b = x.buses.find((y) => y.id === bus.id); b.transport = v; if (v === "local") b.channel_offset = freePair(x); }), { dataset: { busTransport: bus.id } })),
      ...where,
      isMain
        ? field("Room EQ", h("span", { class: "muted small" }, roomEqNote))
        : field(
            "Room EQ preset",
            choose([["", "None"], ...presets.map((p) => [p.id, `${p.name}${p.left_impulse_path || p.right_impulse_path ? " (FIR)" : ""}`])], bus.eq_enabled ? bus.eq_preset_id : "", (v) => edit((x) => { const b = x.buses.find((y) => y.id === bus.id); b.eq_preset_id = v || null; b.eq_enabled = Boolean(v); }), { dataset: { busEq: bus.id } }),
            "Any bus can use a FIR preset. To correct a whole speaker, choose the same preset on its tweeter and its woofer bus. The other buses get matching delay automatically."
          ),
      field("Trim", h("span", { class: "with-unit" }, input("number", bus.trim_db, (v) => set("trim_db", Math.max(-40, Math.min(0, v || 0))), { min: -40, max: 0, step: 0.5 }), h("span", { class: "unit" }, "dB"))),
      field("Delay", h("span", { class: "with-unit" }, input("number", bus.delay_ms, (v) => set("delay_ms", Math.max(0, Math.min(500, v || 0))), { min: 0, max: 500, step: 0.01 }), h("span", { class: "unit" }, "ms")), "Added to any FIR alignment delay."),
      field("Polarity inverted", checkbox(bus.polarity_inverted, (v) => set("polarity_inverted", v)), "A 2nd-order Linkwitz-Riley crossover needs one driver inverted."),
      field("Muted", checkbox(bus.muted, (v) => set("muted", v), { dataset: { busMuted: bus.id } }))
    ),
    crossoverSection(bus, edit),
    speakerSection(bus, edit)
  );
}

function routingGrid(d, edit) {
  return h(
    "table",
    { class: "mcgrid", id: "mc-matrix" },
    h("thead", {}, h("tr", {}, h("th", {}, "Input \u2193 / Bus \u2192"), d.buses.map((b) => h("th", {}, b.name)))),
    h(
      "tbody",
      {},
      INPUTS.map(([id, letter, label]) =>
        h(
          "tr",
          {},
          h("th", {}, `${letter}: ${label}`),
          d.buses.map((b) =>
            h(
              "td",
              {},
              checkbox((d.multichannel.matrix[id] || []).includes(b.id), (on) => edit((x) => { const list = x.multichannel.matrix[id] || []; x.multichannel.matrix[id] = on ? [...new Set([...list, b.id])] : list.filter((y) => y !== b.id); }), { "aria-label": `${label} to ${b.name}`, dataset: { route: `${id}:${b.id}` } })
            )
          )
        )
      )
    )
  );
}

/** Setups where streaming cannot play, or plays in a non-ideal way (from the server). */
export function setupWarningList(warnings) {
  return (warnings || []).map((w) => h("p", { class: `note ${w.level === "error" ? "bad" : "warn"}` }, w.text));
}

// `only` draws one part, for the Audio Path page: an output's id, or "routing" (which outputs each
// input plays to). It is the same draft, the same checks and the same Apply bar.
export function mountMultichannel(host, { only = "" } = {}) {
  let checkSeq = 0;
  const problemsBox = h("div", { id: "mc-problems" });
  const layoutBox = h("div", { id: "mc-layout", class: "muted small" });

  async function check(d) {
    const mine = ++checkSeq;
    if (!d.multichannel.enabled) return clear(problemsBox), clear(layoutBox);
    let r;
    try {
      r = await post("/api/v2/multichannel/check", d);
    } catch {
      return;
    }
    if (mine !== checkSeq) return;
    const safe = r.summary?.crossover_safety || [];
    clear(
      problemsBox,
      setupWarningList(r.warnings),
      r.problems.length ? h("ul", { class: "note warn mcproblems" }, r.problems.map((p) => h("li", {}, p))) : null,
      safe.length ? h("ul", { class: "note bad mcproblems", id: "mc-xo-safety" }, safe.map((s) => h("li", {}, `${s.name} (${s.role}) will be muted by ${s.kind === "low_cut" ? "speaker" : "crossover"} protection: ${s.reason}.`))) : null
    );
    clear(
      layoutBox,
      r.summary && !only
        ? [
            `${r.summary.total_channels} output channels${r.summary.fixed_rate ? ` at ${r.summary.fixed_rate / 1000} kHz` : " (rate follows the playing input)"}. `,
            r.summary.dba_feed?.active ? "The last 2 feed the rear DBA node over the network. " : null,
            r.summary.buses.map((b) => `${b.name}: ${b.transport === "aes67" ? `AES67 via ${b.loopback}` : `ch ${b.channels.join("\u2013")}`}${b.fir ? `, FIR ${b.fir_latency_ms} ms` : ""}`).join(" \u00b7 "),
          ]
        : null
    );
  }

  function edit(fn) {
    const d = currentDraft();
    fn(d);
    commit(d);
    render();
  }

  // Rebuilding replaces the controls; put focus back on the same control (Tab between fields).
  function focusKey(el) {
    if (!el || !host.contains(el)) return null;
    if (el.id) return `#${CSS.escape(el.id)}`;
    const attr = [...el.attributes].find((a) => a.name === "aria-label" || a.name.startsWith("data-"));
    if (!attr) return null;
    const bus = el.closest("[data-bus]")?.dataset.bus;
    return `${bus ? `[data-bus="${bus}"] ` : ""}[${attr.name}="${CSS.escape(attr.value)}"]`;
  }

  function render() {
    const key = focusKey(document.activeElement);
    draw();
    if (key) host.querySelector(key)?.focus();
  }

  function drawSpeakerOnly(d) {
    const main = d.buses[0];
    if (!main) return clear(host);
    clear(host, h("section", { class: "block", id: "block-speaker" }, h("header", {}, h("h3", {}, "Speaker on the output")), h("div", { class: "block-body" }, h("div", { class: "mcbus", dataset: { bus: main.id } }, speakerSection(main, edit)))));
  }

  function drawPart(d) {
    const multi = featureAvailable("multichannel") && d.multichannel.enabled;
    if (only === "routing") {
      clear(host, multi ? h("div", { class: "block-body" }, h("h4", {}, "Routing"), h("p", { class: "muted small" }, "Which outputs each input plays to. One input plays at a time."), routingGrid(d, edit), problemsBox) : null);
    } else {
      const b = d.buses.find((x) => x.id === only);
      const body = !b ? null : multi ? busEditor(d, b, edit, "Set on Output & DSP, in the Room EQ block (Bus 1).") : h("div", { class: "mcbus", dataset: { bus: b.id } }, speakerSection(b, edit));
      clear(host, body, problemsBox);
    }
    check(d);
  }

  // Audio Path shows itself with a multi-output interface or Multichannel on. This opens it without.
  let setupPage = null;
  async function loadSetupPage() {
    try {
      setupPage = await get("/api/v2/audio-path/visibility");
      draw();
    } catch {
      /* not offered in this install profile */
    }
  }
  function setupSwitch() {
    if (!setupPage || (setupPage.shown && !setupPage.always)) return null;
    const box = checkbox(setupPage.always, async (v) => {
      try {
        setupPage = await put("/api/v2/audio-path/visibility", { always: v });
        window.dispatchEvent(new Event("hydra:menu"));
      } catch (err) {
        toast(`Not saved: ${err.message}`, "error");
      }
      draw();
    }, { id: "mc-show-setup" });
    return h("div", { class: "fields" }, field("Always show the Audio Path page", h("span", { class: "switch" }, box, h("span", { class: "slider" })), "The picture of inputs, outputs and cables. It appears by itself when an interface with several outputs is connected or Multichannel is on. This only changes the menu, at once."));
  }

  function draw() {
    const d = currentDraft();
    if (only) return drawPart(d);
    // Standard and Lite have one plain output: only the speaker on it is set here.
    if (!featureAvailable("multichannel")) return drawSpeakerOnly(d);
    const mc = d.multichannel;
    const on = Boolean(mc.enabled);
    const pending = state.pending.has(MC_PATH);
    const toggleEl = h("span", { class: "switch" }, checkbox(on, (v) => edit((x) => { x.multichannel.enabled = v; }), { id: "mc-enabled" }), h("span", { class: "slider" }));
    const head = h("header", {}, h("h3", {}, "Multichannel (2 in / 6 out)"), h("span", { class: "summary" }, describeDraft(d)));
    const intro = h(
      "div",
      { class: "fields" },
      h("label", { class: `field${pending ? " is-pending" : ""}` }, h("span", { class: "field-label" }, "Use multichannel routing", help("Route the streaming sources (Input A) and the line / S/PDIF / USB input (Input B) to up to six stereo output buses, each with its own Room EQ, trim, delay and polarity. One input plays at a time. Off keeps the normal single output.")), toggleEl)
    );
    if (!on) {
      const main = d.buses[0];
      clear(host, h("section", { class: "block", id: "block-multichannel" }, head, h("div", { class: "block-body" }, intro, h("p", { class: "muted small" }, "Off: one input plays to one output (the device above)."), setupSwitch(), main ? [h("h4", {}, "Speaker on the output"), h("div", { class: "mcbus", dataset: { bus: main.id } }, speakerSection(main, edit))] : null)));
      check(d);
      return;
    }
    const devs = cachedDevices() || [];
    const devOptions = [["", "\u2014 choose the multichannel interface \u2014"], ...devs.map((x) => [x.id, x.name || x.id])];
    if (mc.device_id && !devs.some((x) => x.id === mc.device_id)) devOptions.splice(1, 0, [mc.device_id, mc.device_name || mc.device_id]);
    const setMc = (k, v) => edit((x) => { x.multichannel[k] = v; });
    const settings = h(
      "div",
      { class: "fields" },
      field("Multichannel device", choose(devOptions, mc.device_id, (v) => edit((x) => { x.multichannel.device_id = v; x.multichannel.device_name = devs.find((y) => y.id === v)?.name || v; }), { id: "mc-device" }), "Local buses are channel pairs on this device, e.g. the RME Digiface USB in class-compliant mode."),
      field("Device channels", input("number", mc.device_channels, (v) => setMc("device_channels", Math.max(2, Math.min(64, Math.round(v / 2) * 2 || 8))), { min: 2, max: 64, step: 2, id: "mc-channels" }), "How many channels the device opens with. On the RME Digiface it depends on the rate: ADAT carries 8 channels per port at 44.1/48 kHz and 4 at 88.2/96 kHz."),
      field("Output format", choose([["S32_LE", "32-bit (S32_LE)"], ["S24_3_LE", "24-bit packed (S24_3_LE)"], ["S24_4_LE", "24-bit in 32 (S24_4_LE)"], ["S16_LE", "16-bit (S16_LE)"]], mc.output_format, (v) => setMc("output_format", v))),
      field("Clock source", choose([["follow_active", "Follow the playing input"], ["input_a", "Input A (fixed rate)"], ["input_b", "Input B (fixed rate)"]], mc.clock_source, (v) => setMc("clock_source", v), { id: "mc-clock" }), "Fixed: the outputs always run at that input's rate and the other input is resampled. Needed for AES67 buses, and keeps an interface like the Digiface from switching rate and channel count."),
      mc.clock_source === "input_a" ? field("Input A rate", choose(RATES.map((r) => [r, `${r / 1000} kHz`]), mc.input_a_rate, (v) => setMc("input_a_rate", Number(v)), { id: "mc-rate-a" })) : null,
      mc.clock_source === "input_b" ? field("Input B rate", h("span", { class: "muted small" }, `${(state.config?.renderers?.usb_input?.sample_rate || 48000) / 1000} kHz (Configure \u2192 Sources \u2192 Line / S/PDIF / USB input)`)) : null
    );
    const add = d.buses.length < MAX_BUSES
      ? h("button", { class: "btn", type: "button", id: "mc-add-bus", onclick: () => edit((x) => { const id = nextBusId(x); x.buses.push({ id, name: `Bus ${id.slice(3)}`, eq_enabled: false, eq_preset_id: null, transport: "local", channel_offset: freePair(x), trim_db: 0, delay_ms: 0, polarity_inverted: false, muted: false, aes67_multicast_group: "", aes67_port: 5004, aes67_stream_name: "", crossover_role: "none", xo_highpass: XO_OFF(), xo_lowpass: XO_OFF(), mono: false, speaker_eq: SPEAKER_OFF(), lfe: false, lfe_lowpass_hz: 120 }); }) }, "+ Add output bus")
      : null;
    clear(
      host,
      h(
        "section",
        { class: "block", id: "block-multichannel" },
        head,
        h(
          "div",
          { class: "block-body" },
          intro,
          settings,
          h("h4", {}, "Routing"),
          h("p", { class: "muted small" }, "Which buses each input plays to. One input plays at a time (the stream lock decides which)."),
          routingGrid(d, edit),
          h("h4", {}, "Output buses"),
          h("div", { class: "mcbuses" }, d.buses.map((b) => busEditor(d, b, edit))),
          add,
          layoutBox,
          problemsBox,
          h("p", { class: "muted small" }, "Bus 1's device, volume and resampling settings above act as the master settings: master volume, USB speaker protection and headroom apply to every bus.")
        )
      )
    );
    check(d);
  }

  resetAudioInfo(); // card numbers change at a restart: never offer a list read earlier
  loadDevices().then(render).catch(() => {});
  render();
  if (!only && featureAvailable("multichannel")) loadSetupPage();
  return render;
}

/** Signal-flow output node when multichannel is on. */
export function flowOutputLine(cfg) {
  const d = savedDraft(cfg);
  return { line: `${d.buses.length} output bus${d.buses.length === 1 ? "" : "es"}`, detail: cfg.multichannel.device_name || cfg.multichannel.device_id || "" };
}

export async function multichannelYaml(inputId = "input_a") {
  return get(`/api/v2/multichannel/camilladsp.yml?input=${inputId}`);
}
