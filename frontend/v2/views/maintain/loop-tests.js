// The loop tests with a 16i16 on this unit: which to run, the cables they need, the warning about muted outputs, and
// the cable steps during a run (backend app/system/loop_tests.py).

import { h } from "../../core/dom.js";

export const minutes = (n) => (n < 1 ? "under a minute" : `about ${Math.round(n)} ${Math.round(n) === 1 ? "minute" : "minutes"}`);

// Two tests can share a cable step: each cable is listed once.
export function cablesOf(tests) {
  const found = new Map();
  for (const t of tests) for (const c of t.cables) found.set(`${c.title}>${c.from}>${c.to}`, c);
  return [...found.values()];
}

// A step can need several cables at once.
const all = (c) => [c, ...(c.more || [])];

export function cableTable(cables) {
  return h(
    "table",
    { class: "proftable", id: "loop-cables" },
    h("thead", {}, h("tr", {}, ["Step", "Take out first", "Plug the test cable from", "to", "Cable"].map((t) => h("th", {}, t)))),
    h("tbody", {}, cables.map((step, i) => all(step).map((c, k) => h("tr", {}, h("td", {}, k ? "" : String(i + 1)), h("td", {}, k ? "" : step.unplug[0].toUpperCase() + step.unplug.slice(1)), h("td", {}, h("strong", {}, c.from)), h("td", {}, h("strong", {}, c.to)), h("td", {}, c.kind, c.note ? h("div", { class: "muted small" }, c.note) : null)))))
  );
}

// ``picked``: a Set of test ids that lives as long as the page. ``start``: called with the ids after the warning.
export function loopBlock(offer, picked, running, { redraw, look, start }) {
  const body = h("div", { class: "block-body" });
  const block = h("section", { class: "block", id: "block-confidence-loop" }, h("header", {}, h("h3", {}, "16i16 loop tests"), h("span", { class: "summary" }, offer?.unit || "")), body);
  body.append(h("p", { class: "muted small" }, "Hydra plays test signals and the Scarlett 16i16 records what really comes out. Choose the tests to run. Some need a cable from an output to an input of the 16i16; Hydra tells you which one, and waits at each step until it is in."));
  if (!offer) {
    body.append(h("p", { class: "muted" }, running ? "Available when no test is running." : "Looking at the 16i16\u2026"));
    return block;
  }
  if (offer.borrowed) body.append(h("p", { class: "note" }, "Hydra plays through another device now. These tests use the 16i16 with your main output's settings, so they check the 16i16, its driver and CamillaDSP, not your DAC."));
  const row = (t) =>
    h(
      "tr",
      { dataset: { test: t.id } },
      h("td", {}, h("input", { type: "checkbox", id: `loop-${t.id}`, checked: picked.has(t.id) && !t.why, disabled: running || Boolean(t.why), onchange: (e) => { if (e.target.checked) picked.add(t.id); else picked.delete(t.id); redraw(); } })),
      h("td", {}, h("label", { for: `loop-${t.id}` }, h("strong", {}, t.name)), h("div", { class: "muted small" }, t.about), t.why ? h("div", { class: "note warn small" }, `Not possible now: ${t.why}`) : null, t.id === "line" && offer.line_about ? h("div", { class: "muted small" }, `Now: ${offer.line_about}.`) : null),
      h("td", {}, h("span", { class: `badge ${t.needs_cable ? "warn" : "good"}` }, t.needs_cable ? (t.cables.length > 1 ? `Cable, ${t.cables.length} steps` : "Cable") : "No cable")),
      h("td", { class: "small" }, t.why ? "" : minutes(t.minutes))
    );
  body.append(h("table", { class: "proftable", id: "loop-list" }, h("tbody", {}, offer.tests.map(row))));
  const chosen = offer.tests.filter((t) => picked.has(t.id) && !t.why);
  const cables = cablesOf(chosen);
  if (cables.length) {
    body.append(h("h4", {}, "Cables for your choice"), h("p", { class: "note warn small" }, "Each step means taking one of your own cables out for a moment. Do not move anything yet: start the tests first. Then all outputs are muted, and Hydra asks for one cable at a time. You can leave any step out."), cableTable(cables));
  }
  const total = chosen.reduce((n, t) => n + t.minutes, 0);
  const go = h("button", { class: "btn btn-primary", type: "button", id: "start-loop", disabled: running || !chosen.length, onclick: () => (chosen.some((t) => t.mutes) ? warn(offer, chosen, cables, () => start(chosen.map((t) => t.id))) : start(chosen.map((t) => t.id))) }, "Run selected tests");
  body.append(h("div", { class: "buttons" }, go, chosen.length ? h("span", { class: "muted small" }, `${chosen.length} selected, ${minutes(total)}${cables.length ? " plus the time for the cables" : ""}`) : h("span", { class: "muted small" }, "Nothing selected"), h("button", { class: "btn", type: "button", id: "loop-look", disabled: running, onclick: look }, "Look at the 16i16 again")));
  return block;
}

export function warn(offer, chosen, cables, start) {
  const before = document.activeElement;
  const close = () => { box.remove(); document.removeEventListener("keydown", esc); before?.focus?.(); };
  const esc = (e) => { if (e.key === "Escape") close(); };
  const go = h("button", { class: "btn btn-primary", type: "button", id: "loop-warning-go", onclick: () => { close(); start(); } }, "Mute them and start");
  const box = h(
    "div",
    { class: "search-overlay", id: "loop-warning", role: "alertdialog", "aria-modal": "true", "aria-labelledby": "loop-warning-title" },
    h(
      "div",
      { class: "search-box loop-warning" },
      h("h3", { id: "loop-warning-title" }, "These outputs will be muted"),
      h("p", {}, "Music stops, and every output of the 16i16 is switched off until the tests are over:"),
      h("ul", { id: "loop-muted" }, offer.muted.map((m) => h("li", {}, m))),
      cables.length ? h("p", {}, "At a cable step, only the one socket that you connect to the input is switched on, first with a very quiet tone. The others stay muted.") : null,
      chosen.some((t) => t.id === "rear") ? h("p", { class: "note warn" }, "The rear box plays bass noise during its test. Unplug its amplifier from the DAC when Hydra asks for it.") : null,
      h("p", { class: "muted small" }, "Afterwards all outputs come back as they were, also after a crash or power cut."),
      h("div", { class: "buttons" }, go, h("button", { class: "btn", type: "button", id: "loop-warning-cancel", onclick: () => close() }, "Cancel"))
    )
  );
  box.addEventListener("mousedown", (e) => { if (e.target === box) close(); });
  document.addEventListener("keydown", esc);
  document.body.append(box);
  go.focus();
}

// What a run waits for, and which outputs are off meanwhile.
export function stepBlock(data, call) {
  const muted = data.muted || [];
  const ask = data.ask;
  if (!data.running || (!muted.length && !ask)) return null;
  const answer = (what) => (e) => { e.target.disabled = true; call("/api/confidence/answer", { answer: what }); };
  const parts = [];
  if (ask?.kind === "cable") {
    const c = ask.cable;
    parts.push(
      h("h3", {}, ask.title),
      ask.problem ? h("p", { class: "note bad", id: "loop-problem" }, ask.problem) : null,
      h("ol", {}, ask.n > 1 && !ask.problem ? h("li", {}, "Take the test cable out of the last socket. You can put your own cable back in there now: it stays muted.") : null, h("li", {}, `Take out ${ask.unplug}.`), all(c).map((x) => h("li", {}, all(c).length > 1 ? `${x.kind}: from ` : "Plug the test cable from ", h("strong", {}, x.from), " to ", h("strong", {}, x.to), ".", x.note ? h("div", { class: "muted small" }, x.note) : null)), ask.then ? h("li", {}, ask.then) : null, h("li", {}, "Press \u201cCable is in\u201d.")),
      c.more ? null : h("p", { class: "muted small" }, `Cable: ${c.kind}.`),
      h("p", { class: "muted small" }, `Tests: ${ask.tests.join(", ")}`),
      h("div", { class: "buttons" }, h("button", { class: "btn btn-primary", type: "button", id: "loop-go", onclick: answer("go") }, "Cable is in"), h("button", { class: "btn", type: "button", id: "loop-skip", onclick: answer("skip") }, "Leave this step out"), h("button", { class: "btn btn-danger", type: "button", onclick: () => call("/api/confidence/stop", {}) }, "Stop all tests"))
    );
  } else if (ask) {
    parts.push(h("h3", {}, ask.title), h("p", {}, ask.text), h("div", { class: "buttons" }, h("button", { class: "btn btn-primary", type: "button", id: "loop-go", onclick: answer("go") }, "Done")));
  }
  if (muted.length) parts.push(h("div", { class: "note warn", id: "loop-muted-now" }, h("strong", {}, "Muted now: "), muted.join(" \u00b7 ")));
  return h("section", { class: "block", id: "block-loop-step" }, h("div", { class: "block-body" }, parts));
}
