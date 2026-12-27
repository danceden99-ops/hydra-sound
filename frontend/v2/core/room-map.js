// The user's floor plan (backend app/audio/room_plan.py): say where the microphone stood and which
// speaker was measured by clicking on it. These are notes; nothing is calculated from them.

import { get } from "./api.js";
import { clear, h } from "./dom.js";

const SVG = "http://www.w3.org/2000/svg";

let cached = null;
let asked = null;

/** The plan and which sweep choices each speaker on it stands for. Fetched again when ``revision`` changes. */
export function loadRoom(revision) {
  if (cached && (revision === undefined || cached.revision === revision)) return Promise.resolve(cached);
  asked ||= get("/api/room-plan")
    .then((room) => (cached = room))
    .finally(() => { asked = null; });
  return asked;
}

export function forgetRoom() {
  cached = null;
}

function s(tag, attrs, ...children) {
  const el = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v !== undefined && v !== null && v !== false) el.setAttribute(k, String(v));
  el.append(...children.filter(Boolean));
  return el;
}

function far(plan, a, b) {
  const d = Math.hypot(a.x - b.x, a.y - b.y);
  return plan.unit === "cm" ? `${(d / 100).toFixed(1)} m` : `${(d / 12).toFixed(1)} ft`;
}

function picture(plan, { mic, speaker, plays, sounding }, onSpot, onPoint) {
  const xs = plan.outline.map((p) => p[0]);
  const ys = plan.outline.map((p) => p[1]);
  const [x0, x1, y0, y1] = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)];
  const u = (x1 - x0) / 100; // sizes follow the room, whatever its unit
  const pad = 2 * u;
  const svg = s("svg", { viewBox: `${x0 - pad} ${y0 - pad} ${x1 - x0 + 2 * pad} ${y1 - y0 + 2 * pad}`, class: "rm-pic", role: "group", "aria-label": `Floor plan ${plan.name}`.trim() });
  const text = (x, y, words, cls = "", size = 2.1, anchor = "middle") => s("text", { x, y, class: cls, "font-size": size * u, "text-anchor": anchor }, document.createTextNode(words));
  svg.append(s("polygon", { points: plan.outline.map((p) => p.join(",")).join(" "), class: "rm-room", "stroke-width": 0.8 * u }));
  for (const p of plan.shapes) {
    const turn = p.angle ? `rotate(${p.angle} ${p.x + p.w / 2} ${p.y + p.h / 2})` : null;
    if (p.kind === "line") svg.append(s("polyline", { points: p.points.map((q) => q.join(",")).join(" "), class: "rm-line", "stroke-width": 0.5 * u }));
    else svg.append(s("rect", { x: p.x, y: p.y, width: p.w, height: p.h, rx: p.kind === "furniture" ? u : 0, class: `rm-s-${p.kind}`, "stroke-width": 0.3 * u, transform: turn }));
    if (p.label) {
      const cx = p.x + p.w / 2;
      const cy = p.y + p.h / 2;
      const label = text(cx, cy + 0.6 * u, p.label, "rm-small", 1.7);
      if (p.h > p.w * 2) label.setAttribute("transform", `rotate(-90 ${cx} ${cy})`);
      svg.append(label);
    }
  }
  const chosen = plan.spots.find((q) => q.kind === "speaker" && (plays?.[q.id] || []).includes(speaker));
  if (mic && chosen) {
    svg.append(s("line", { x1: mic.x, y1: mic.y, x2: chosen.x, y2: chosen.y, class: "rm-reach", "stroke-width": 0.35 * u, "stroke-dasharray": `${u} ${u}` }));
    svg.append(text((mic.x + chosen.x) / 2, (mic.y + chosen.y) / 2 - u, far(plan, mic, chosen), "rm-distance", 2));
  }
  for (const spot of plan.spots) {
    const seat = spot.kind === "seat";
    const clickable = seat || plays !== null;
    const on = spot === chosen || sounding.includes(spot) || (seat && mic?.spot === spot.id);
    const g = s("g", { class: `rm-spot rm-${spot.kind}${spot.main ? " rm-main" : ""}${on ? " rm-on" : ""}${clickable ? "" : " rm-still"}`, "data-spot": spot.id, tabindex: clickable ? 0 : null, role: clickable ? "button" : null, "aria-label": seat ? `Microphone at ${spot.name}` : `Speaker ${spot.name}`, "aria-pressed": clickable ? String(on) : null });
    g.append(seat ? s("circle", { cx: spot.x, cy: spot.y, r: 2.4 * u, "stroke-width": 0.4 * u }) : s("rect", { x: spot.x - 2.6 * u, y: spot.y - 2.6 * u, width: 5.2 * u, height: 5.2 * u, rx: 0.6 * u, "stroke-width": 0.4 * u }));
    const at = { below: [0, 5, "middle"], above: [0, -3.6, "middle"], left: [-3.4, 0.7, "end"], right: [3.4, 0.7, "start"] }[spot.label];
    g.append(text(spot.x + at[0] * u, spot.y + at[1] * u, spot.name, "rm-name", 2.1, at[2]));
    if (clickable) {
      g.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          onSpot(spot);
        }
      });
    }
    svg.append(g);
  }
  if (mic) {
    svg.append(s("g", { class: "rm-mic", "stroke-width": 0.5 * u }, s("circle", { cx: mic.x, cy: mic.y, r: 1.3 * u }), s("path", { d: `M${mic.x - 3.4 * u} ${mic.y}h${6.8 * u}M${mic.x} ${mic.y - 3.4 * u}v${6.8 * u}`, fill: "none" })));
  }
  svg.addEventListener("click", (e) => {
    const id = e.target.closest("[data-spot]")?.getAttribute("data-spot");
    const spot = plan.spots.find((q) => q.id === id);
    if (spot) return onSpot(spot);
    const p = new DOMPoint(e.clientX, e.clientY).matrixTransform(svg.getScreenCTM().inverse());
    if (p.x >= x0 && p.x <= x1 && p.y >= y0 && p.y <= y1) onPoint({ x: Math.round(p.x * 10) / 10, y: Math.round(p.y * 10) / 10 });
  });
  return svg;
}

/**
 * A plan to click on. ``onChange`` gets ``{mic: {x, y}}`` or ``{speaker: id}``.
 * ``speakers: false``: only the microphone is chosen here.
 */
export function roomPicker({ id, onChange, speakers = true }) {
  const host = h("div", { class: "rm-box", id });
  let shown = "";
  let last = null;
  let choose = null; // a speaker with more than one kind of sweep, waiting for which

  /** The other speakers that sound in this sweep. The rear sub not when the sweep's label says DBA off. */
  function soundingWith(room, state) {
    if (!speakers || !state.speaker) return [];
    return room.plan.spots.filter((q) => room.also?.[q.id]?.includes(state.speaker) && !(state.dba === false && room.plays[q.id]?.includes("rear")));
  }

  function draw(room, state) {
    last = [room, state];
    if (!room?.plan) return clear(host);
    const key = JSON.stringify([room.revision, state.mic, state.speaker, state.position, state.dba, choose?.id]);
    if (key === shown) return host;
    shown = key;
    const plan = room.plan;
    const main = plan.spots.find((q) => q.main);
    const mic = state.mic || (state.position === "seat" && main ? { x: main.x, y: main.y, spot: main.id } : null);
    const names = Object.fromEntries(room.speakers.map((x) => [x.id, x.name]));
    const focus = host.contains(document.activeElement) ? document.activeElement.getAttribute("data-spot") : null;
    const onSpot = (spot) => {
      if (spot.kind === "seat") {
        choose = null;
        return onChange({ mic: { x: spot.x, y: spot.y } });
      }
      const fits = room.plays[spot.id] || [];
      choose = fits.length === 1 ? null : spot;
      if (fits.length === 1) return onChange({ speaker: fits[0] });
      shown = "";
      draw(...last);
    };
    const onPoint = (point) => {
      choose = null;
      onChange({ mic: point });
    };
    let more = null;
    if (choose && speakers) {
      const fits = room.plays[choose.id] || [];
      more = fits.length
        ? h("div", { class: "btnrow rm-choose" }, h("span", {}, `${choose.name}: what is measured?`), fits.map((f) => h("button", { class: `btn${f === state.speaker ? " btn-primary" : ""}`, type: "button", dataset: { speaker: f }, onclick: () => { choose = null; onChange({ speaker: f }); shown = ""; draw(...last); } }, names[f])))
        : h("p", { class: "note small" }, `Hydra has no sweep choice for ${choose.name} yet. A sub gets one when it is an output under Multichannel.`);
    }
    const sounding = soundingWith(room, state);
    const first = sounding.length ? plan.spots.find((q) => q.kind === "speaker" && room.plays[q.id]?.includes(state.speaker)) : null;
    clear(
      host,
      picture(plan, { mic, speaker: state.speaker, plays: speakers ? room.plays : null, sounding }, onSpot, onPoint),
      more,
      sounding.length ? h("p", { class: "small rm-sounding" }, `Playing in this sweep: ${[first, ...sounding].filter(Boolean).map((q) => q.name).join(", ")}.`) : null,
      h("p", { class: "muted small" }, speakers ? "Click a seat or any place for the microphone, and a speaker for what is measured. " : "Click a seat or any place for the microphone. ", "Approximate notes only: delays come from the sweeps themselves.")
    );
    if (focus) host.querySelector(`[data-spot="${focus}"]`)?.focus({ preventScroll: true });
    return host;
  }

  return { el: host, draw };
}
