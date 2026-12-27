// A level curve over frequency (log scale), used by the bass calibration pages.

import { h } from "./dom.js";

const NS = "http://www.w3.org/2000/svg";

/** freqs: Hz values. lines: [[dB values (null = gap), colour, name], ...] of the same length. */
export function bassChart(freqs, lines, label) {
  const f = freqs || [];
  const series = lines.filter(([s]) => Array.isArray(s) && s.length === f.length);
  const all = series.flatMap(([s]) => s).filter((v) => v !== null);
  if (!f.length || !all.length) return null;
  const lo = Math.min(...all) - 3;
  const hi = Math.max(...all) + 3;
  const W = 640;
  const H = 240;
  const x = (hz) => (Math.log(hz / f[0]) / Math.log(f[f.length - 1] / f[0])) * W;
  const y = (db) => H - ((db - lo) / (hi - lo)) * H;
  const make = (tag, attrs, text) => {
    const el = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
    if (text) el.textContent = text;
    return el;
  };
  const svg = make("svg", { viewBox: `0 0 ${W} ${H + 20}`, class: "dba-chart", role: "img", "aria-label": label });
  for (const hz of f[f.length - 1] > 1000 ? [50, 100, 200, 500, 1000, 2000, 5000, 10000] : [20, 30, 50, 80, 100, 150, 200]) {
    if (hz < f[0] || hz > f[f.length - 1]) continue;
    svg.append(make("text", { x: x(hz), y: H + 14 }, `${hz}`), make("line", { x1: x(hz), x2: x(hz), y1: 0, y2: H, class: "grid" }));
  }
  for (let db = Math.ceil(lo / 10) * 10; db < hi; db += 10) {
    svg.append(make("line", { x1: 0, x2: W, y1: y(db), y2: y(db), class: "grid" }), make("text", { x: 4, y: y(db) - 3, style: "text-anchor: start" }, `${db} dB`));
  }
  for (const [s, color] of series) {
    const points = s.map((v, i) => (v === null ? null : `${x(f[i]).toFixed(1)},${y(v).toFixed(1)}`)).filter(Boolean).join(" ");
    svg.append(make("polyline", { points, stroke: color, fill: "none", "stroke-width": "2" }));
  }
  return h("figure", {}, svg, h("figcaption", { class: "legend" }, series.map(([, c, n]) => h("span", {}, h("i", { style: `background:${c}` }), n))));
}
