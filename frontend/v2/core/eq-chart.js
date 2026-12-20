// Room EQ frequency-response preview, 20 Hz - 20 kHz, drawn from POST /api/eq/preview.
// update(preset) takes { bands, target_curve, impulse_peak_gain_db, measurement_freqs?, measurement_spl? }.
// FIR (impulse) presets have no filters to draw, so they show a note instead of a flat line.

import { post } from "./api.js";
import { clear, h } from "./dom.js";

const NS = "http://www.w3.org/2000/svg";
const W = 640;
const H = 240;
const PAD = { l: 34, r: 8, t: 8, b: 20 };
const DB_MIN = -18;
const DB_MAX = 18;
const x = (hz) => PAD.l + ((Math.log10(Math.min(20000, Math.max(20, hz))) - Math.log10(20)) / 3) * (W - PAD.l - PAD.r);
const y = (db) => PAD.t + ((DB_MAX - Math.min(DB_MAX, Math.max(DB_MIN, db))) / (DB_MAX - DB_MIN)) * (H - PAD.t - PAD.b);

function svgEl(name, attrs = {}, text) {
  const e = document.createElementNS(NS, name);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, String(v));
  if (text !== undefined) e.textContent = text;
  return e;
}

const line = (freqs, vals, color, width = 2, dash = "") =>
  svgEl("polyline", { points: freqs.map((f, i) => `${x(f).toFixed(1)},${y(vals[i]).toFixed(1)}`).join(" "), fill: "none", stroke: color, "stroke-width": width, ...(dash ? { "stroke-dasharray": dash } : {}) });

export function drawEqChart(data, preset = {}) {
  const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, class: "dba-chart eq-chart", role: "img", "aria-label": "Room EQ frequency response, 20 Hz to 20 kHz" });
  for (const hz of [20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000]) {
    svg.append(svgEl("line", { x1: x(hz), x2: x(hz), y1: PAD.t, y2: H - PAD.b, class: "grid" }), svgEl("text", { x: x(hz), y: H - 6 }, hz >= 1000 ? `${hz / 1000}k` : `${hz}`));
  }
  for (const db of [-12, -6, 0, 6, 12]) {
    svg.append(svgEl("line", { x1: PAD.l, x2: W - PAD.r, y1: y(db), y2: y(db), class: db === 0 ? "grid zero" : "grid" }), svgEl("text", { x: PAD.l - 4, y: y(db) + 4, "text-anchor": "end" }, `${db > 0 ? "+" : ""}${db}`));
  }
  const f = data.freqs;
  const legend = [["#8b949e", "Target"]];
  svg.append(line(f, data.target, "#8b949e", 1.5, "4 4"));
  const m = preset.measurement_freqs?.length && preset.measurement_spl?.length ? preset : null;
  if (m) {
    svg.append(line(m.measurement_freqs, m.measurement_spl, "#d29922", 1.5));
    const pred = f.map((_, i) => (m.measurement_spl[Math.min(i, m.measurement_spl.length - 1)] || 0) + (data.biquad_left[i] || 0));
    svg.append(line(f, pred, "#3fb950", 2));
    legend.push(["#d29922", "Measured"], ["#3fb950", "Predicted"]);
  }
  svg.append(line(f, data.biquad_left, "#38bdf8", 2));
  legend.push(["#38bdf8", "EQ, left"]);
  if (data.biquad_right.some((v, i) => Math.abs(v - data.biquad_left[i]) > 0.05)) {
    svg.append(line(f, data.biquad_right, "#f472b6", 2, "5 3"));
    legend.push(["#f472b6", "EQ, right"]);
  }
  const headroom = data.headroom_db > 0 ? data.headroom_db + 0.1 : 0;
  return h("figure", {}, svg, h("figcaption", { class: "legend" }, legend.map(([c, n]) => h("span", {}, h("i", { style: `background:${c}` }), n)), h("span", { class: "eq-headroom" }, `Headroom pre-gain: \u2212${headroom.toFixed(1)} dB`)));
}

export function eqChart() {
  const el = h("div", { class: "eqchart", id: "eq-preview" });
  let seq = 0;
  let lastKey = "";
  async function update(preset) {
    const key = JSON.stringify(preset ?? null);
    if (key === lastKey && el.firstChild) return; // callers repaint every few seconds; redraw only on change
    lastKey = key;
    const mine = ++seq;
    if (!preset || preset.left_impulse_path || preset.right_impulse_path) {
      clear(el, h("p", { class: "muted small" }, preset ? "FIR presets have no filters to draw; check the response in REW." : ""));
      return;
    }
    try {
      const data = await post("/api/eq/preview", { bands: (preset.bands || []).filter((b) => b.enabled !== false), target_curve: preset.target_curve || "harman", impulse_peak_gain_db: preset.impulse_peak_gain_db || 0 });
      if (mine === seq) clear(el, drawEqChart(data, preset));
    } catch (err) {
      if (mine === seq) clear(el, h("p", { class: "muted small" }, `Preview unavailable: ${err.message}`));
    }
  }
  return { el, update };
}
