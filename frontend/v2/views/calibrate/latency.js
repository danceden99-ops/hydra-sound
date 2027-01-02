// Calibrate -> Latency Test: one cabling picture at a time. Hydra changes its settings for the
// measurement by itself and puts them back (backend app/system/latency_run.py).

import { get, post } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";
import { featureAvailable } from "../../core/store.js";
import { mount16i16 } from "./latency-16i16.js";

const NAMES = { standard: "Standard", low: "Low", lowest: "Lowest" };
const NS = "http://www.w3.org/2000/svg";

function svg(tag, attrs, ...children) {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  for (const c of children) el.append(c);
  return el;
}

const box = (x, y, w, title, jacks) => [
  svg("rect", { x, y, width: w, height: 128, rx: 8, class: "lt-box" }),
  svg("text", { x: x + w / 2, y: y + 24, class: "lt-title" }, title),
  ...jacks.flatMap(([label, jy, side]) => [
    svg("circle", { cx: side === "l" ? x : x + w, cy: y + jy, r: 6, class: "lt-jack" }),
    svg("text", { x: side === "l" ? x + 14 : x + w - 14, y: y + jy + 4, class: side === "l" ? "lt-lab" : "lt-lab end" }, label),
  ]),
];

/** The Solo's jacks have fixed names; anything else is described in general words. */
function meterJacks(m) {
  return m?.catalog_id === "solo-3g" ? ["Back, output L", "Front, input 2"] : ["Output 1", "Line input"];
}
function testedJacks(t) {
  if (t?.catalog_id === "16i16-4g") return ["Front, input 1", "Back, line output 1"];
  if (t?.catalog_id === "6i6-2g") return ["Front, input 1", "Back, line output 1"];
  return ["Line input 1", "Line output 1"];
}

function picture(step, meter, tested) {
  const [mo, mi] = meterJacks(meter);
  const [ti, to] = testedJacks(tested);
  const label = step === 1 ? `One cable: ${mo} to ${mi}, both on the ${meter?.name}` : `Two cables: ${meter?.name} ${mo} to ${tested?.name} ${ti}, and ${tested?.name} ${to} to ${meter?.name} ${mi}`;
  const el = svg("svg", { viewBox: "0 0 640 170", class: "lt-pic", role: "img", "aria-label": label });
  if (step === 1) {
    el.append(...box(60, 20, 250, meter?.name || "Measuring interface", [[mo, 58, "r"], [mi, 98, "r"]]));
    el.append(svg("path", { d: "M316 78 C 420 78, 420 118, 316 118", class: "lt-cable" }), svg("text", { x: 410, y: 102, class: "lt-lab" }, "Cable 1"));
  } else {
    el.append(...box(10, 20, 220, meter?.name || "Measuring interface", [[mo, 58, "r"], [mi, 98, "r"]]));
    el.append(...box(410, 20, 220, tested?.name || "Interface to test", [[ti, 58, "l"], [to, 98, "l"]]));
    el.append(svg("path", { d: "M236 78 L 404 78", class: "lt-cable" }), svg("path", { d: "M404 118 L 236 118", class: "lt-cable two" }));
    el.append(svg("text", { x: 320, y: 70, class: "lt-title" }, "Cable 1 \u2192"), svg("text", { x: 320, y: 138, class: "lt-title" }, "\u2190 Cable 2"));
  }
  return el;
}

export function mount(el) {
  let data = null;
  let meter = "";
  let tested = "";
  let screen = "start"; // start | cable | hydra | done
  let sending = false;
  const body = h("div", { id: "lt-body" });
  const big = h("div", { id: "lt-16i16" });
  const stopBig = featureAvailable("confidence") ? mount16i16(big) : () => {};
  clear(el, h("h2", {}, "Latency Test"), h("p", { class: "muted" }, "Measures how long sound takes from Hydra's line input to its output, and what the devices around it add. The result replaces the estimate under Calibration Plan, Signal Flow and Logs & health. ", h("a", { href: "/help/LATENCY-TEST.md", target: "_blank", rel: "noopener" }, "Guide")), big, h("h3", {}, "Any other interface, with a second USB interface to measure"), h("p", { class: "muted" }, "Plain stereo at 48 kHz, from socket to socket."), body);

  const dev = (id) => data?.devices?.find((d) => d.device_id === id) || remembered[id];
  const remembered = {};

  function choose() {
    for (const d of data.devices || []) remembered[d.device_id] = d;
    const list = data.devices || [];
    if (list.length && !dev(tested)) {
      // The bigger known interface is the one to test, the smallest measures.
      const byInputs = [...list].sort((a, b) => b.inputs.length - a.inputs.length);
      tested = byInputs[0]?.device_id || "";
      meter = byInputs.length > 1 ? byInputs[byInputs.length - 1].device_id : "";
    }
  }

  async function poll() {
    try {
      data = await get("/api/v2/latency-test");
    } catch {
      return;
    }
    choose();
    const s = data.step;
    if (data.running) screen = s === "baseline" ? "cable" : "hydra";
    else if (s === "done") screen = "done";
    else if (s === "ready" && screen === "cable") screen = "hydra";
    draw();
  }

  async function run(step) {
    sending = true;
    draw();
    try {
      data = { ...data, ...(await post("/api/v2/latency-test", { step, meter, tested })) };
    } catch (err) {
      toast(err.message, "error");
      data = { ...data, error: err.message };
    }
    sending = false;
    draw();
  }

  async function stop() {
    try {
      await post("/api/v2/latency-test/stop", {});
    } catch (err) {
      toast(err.message, "error");
    }
    screen = "start";
    await poll();
  }

  const button = (label, onclick, primary = false, id = "") => h("button", { class: `btn${primary ? " btn-primary" : ""}`, type: "button", id: id || null, onclick, disabled: sending }, label);
  const select = (label, id, current, onchange) =>
    h("label", { class: "field" }, h("span", { class: "field-label" }, label), h("select", { id, onchange: (e) => { onchange(e.target.value); draw(); } }, (data.devices || []).map((d) => h("option", { value: d.device_id, selected: d.device_id === current }, d.name))));

  const steps = (...lines) => h("ol", {}, lines.map((t) => h("li", {}, t)));

  function results() {
    return h(
      "table",
      { class: "lt-results", id: "lt-results" },
      h("thead", {}, h("tr", {}, ["Latency mode", "Hydra adds", "As AVR distance"].map((t) => h("th", {}, t)))),
      h("tbody", {}, data.results.map((r) => h("tr", {}, h("td", {}, NAMES[r.mode] || r.mode), r.ok ? h("td", {}, h("strong", {}, `${r.ms.toFixed(1)} ms`), h("span", { class: "muted small" }, ` \u00b1 ${r.plus_minus_ms.toFixed(1)}`)) : h("td", {}, "No result"), h("td", {}, r.ok ? `${r.feet} ft` : r.error))))
    );
  }

  function draw() {
    if (!data) return clear(body, h("p", { class: "muted" }, "Looking for interfaces\u2026"));
    const m = dev(meter);
    const t = dev(tested);
    const problem = data.error ? h("p", { class: "note bad", id: "lt-error" }, data.error) : null;
    if (data.running) {
      return clear(body, h("section", { class: "block" }, h("header", {}, h("h3", {}, "Measuring")), h("div", { class: "block-body" }, h("p", { id: "lt-message", role: "status" }, data.message), h("progress", {}), data.results.length ? results() : null, h("div", { class: "btnrow" }, button("Stop", stop)))));
    }
    if (screen === "start") {
      const enough = (data.devices || []).length >= 2 && meter !== tested;
      return clear(
        body,
        problem,
        h(
          "section",
          { class: "block" },
          h("header", {}, h("h3", {}, "Before you start"), h("span", { class: "summary" }, "Step 1 of 3")),
          h(
            "div",
            { class: "block-body" },
            h("ul", {}, h("li", {}, "Unplug everything except the test cables from the interface you test: no amplifiers, no speakers."), h("li", {}, "You need two 1/4\u2033 cables."), h("li", {}, "Music stops during the test. Hydra changes its own settings for it and puts them back afterwards.")),
            (data.devices || []).length < 2
              ? h("p", { class: "note warn", id: "lt-need" }, `Connect two USB interfaces to this box. Found: ${(data.devices || []).map((d) => d.name).join(", ") || "none"}.`)
              : h("div", { class: "fields" }, select("Interface to test", "lt-tested", tested, (v) => { tested = v; }), select("Measure with", "lt-meter", meter, (v) => { meter = v; })),
            meter === tested && (data.devices || []).length >= 2 ? h("p", { class: "note warn" }, "Choose two different interfaces.") : null,
            h("div", { class: "btnrow" }, enough ? button("Next", () => { screen = "cable"; draw(); }, true, "lt-next") : button("Look again", poll))
          )
        )
      );
    }
    if (screen === "cable") {
      return clear(body, problem, h("section", { class: "block" }, h("header", {}, h("h3", {}, "Connect one cable"), h("span", { class: "summary" }, "Step 2 of 3")), h("div", { class: "block-body" }, picture(1, m, t), steps(`Plug one cable in as shown: both ends go into the ${m?.name}.`, "Turn its input gain to about 9 o'clock, and its output knob all the way up.", "Its input must be on Line, not Inst. 48V off."), h("div", { class: "btnrow" }, button("Back", () => { screen = "start"; draw(); }), button("Measure the cable", () => run("baseline"), true, "lt-baseline")))));
    }
    if (screen === "hydra") {
      return clear(body, problem, h("section", { class: "block" }, h("header", {}, h("h3", {}, "Now through Hydra"), h("span", { class: "summary" }, "Step 3 of 3")), h("div", { class: "block-body" }, data.baseline ? h("p", { class: "note" }, `The cable alone: ${data.baseline.ms.toFixed(2)} ms. This is subtracted from the result.`) : null, picture(2, m, t), steps(`Cable 1: leave the end in \u201c${meterJacks(m)[0]}\u201d. Move the other end to the ${t?.name}, \u201c${testedJacks(t)[0]}\u201d.`, `Cable 2: from the ${t?.name}, \u201c${testedJacks(t)[1]}\u201d, to the ${m?.name}, \u201c${meterJacks(m)[1]}\u201d.`, `Turn the ${t?.name}'s input 1 gain nearly all the way down, and its output knob all the way up.`, `Leave the knobs of the ${m?.name} as they are.`), h("div", { class: "btnrow" }, button("Back", () => { screen = "cable"; draw(); }), button("Measure Hydra", () => run("hydra"), true, "lt-hydra")))));
    }
    return clear(body, problem, h("section", { class: "block" }, h("header", {}, h("h3", {}, "Result"), h("span", { class: "summary" }, "Your settings are back")), h("div", { class: "block-body" }, results(), data.results.filter((r) => r.note).slice(0, 1).map((r) => h("p", { class: "note warn" }, r.note)), h("p", { class: "muted small" }, "Measured from line input to line output, the interface's converters included, as plain stereo at 48 kHz. Hydra's own delay in milliseconds is the same at 96 kHz. Not included: a FIR, Room EQ delays, the rear sub, the AV receiver and the picture. The same numbers are in the log."), h("div", { class: "btnrow" }, button("Measure again", () => { screen = "hydra"; data = { ...data, step: "ready" }; draw(); }), button("Start over", stop)))));
  }

  poll();
  const timer = setInterval(() => {
    if (data?.running) poll();
  }, 1500);
  return () => {
    clearInterval(timer);
    stopBig();
  };
}
