// Maintain -> Confidence Tests: the Audio Path Check of this unit or another one (backend app/system/dsp_check.py),
// loop tests between this Leader and a Follower, and the PTP clock test with a follower or DBA slave
// (backend app/system/confidence.py and ptp_test.py). The tests with a 16i16 on this unit are in loop-tests.js.

import { get, post, put } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";
import { loopBlock, stepBlock } from "./loop-tests.js";

const LABELS = { 30: "30 seconds", 60: "1 minute", 300: "5 minutes", 3600: "1 hour", 28800: "8 hours" };
const GRADES = { pass: ["good", "Pass"], warn: ["warn", "Warning"], fail: ["bad", "Fail"], running: ["", "Running"], skip: ["", "Not tested"], stop: ["warn", "Stopped"] };
const TESTS = {
  loop: { title: "16i16 loop tests" },
  latency: { title: "Latency Test" },
  dsp: {
    title: "Audio Path Check",
    about: "Checks that what leaves CamillaDSP is what your settings say: crossovers, EQ, FIR, levels, delays, polarity, headroom, noise, and the volume a stream starts with. It plays test signals into memory only. Nothing goes to a speaker, so the amps can be on, and music keeps playing. Run it after importing a FIR, changing a crossover or updating.",
  },
  fir: {
    title: "FIR load & thermal test",
    about: "Runs continuous 65,536-tap 2-channel FFT FIR convolution in memory with all speakers muted, while monitoring CPU load, CPU temperature, RP1 temperature, fan speed, and throttling.",
  },
  stress: {
    title: "Stress test",
    about: "Runs these tests at the same time: Audio Path Check, FIR load & thermals, AES67 network loop, PTP clock, USB to the 16i16, and the ADAT link when both optical cables are connected. Playback stops and nothing is sent to a speaker. What cannot be tested is marked \"Not tested\". Before it counts, the test sends faults on purpose and must find them.",
  },
  usb: {
    title: "USB test with the 16i16",
    about: "Sends known numbers to the 16i16 over USB, takes them back inside it, and checks every sample. Needs no cable and no second unit. Playback stops, and all speaker, headphone and optical outputs of the 16i16 are off until the test ends. One error under 1 ms in an hour is a warning, more is a failure. Each error is written down with its time and what the system reported.",
  },
  ptp: {
    title: "PTP clock",
    about: "Checks that a follower or DBA slave is locked to the same clock as this unit, and how closely. It only reads the clocks, so music keeps playing and nothing is muted.",
  },
  aes67: {
    title: "AES67 network loop",
    about: "Sends an audio stream to the follower and back over the network, and counts lost or damaged packets and the round-trip time. The stream is like the one for the rear box. A packet later than 32 ms counts as too late, because the rear box holds that much sound. Music can keep playing.",
  },
  adat: {
    title: "ADAT loop",
    about: "Needs two Scarlett 16i16s with an optical cable in each direction (Out to In). Both units stop playing and switch off all speaker and headphone outputs for the test; routing, line input and profile are put back afterwards, also after a restart or power cut.",
  },
};

export function mount(el) {
  const top = h("div", { class: "blocks" });
  const step = h("div", { class: "blocks", "aria-live": "assertive" });
  const status = h("div", { "aria-live": "polite" });
  const root = h("div", { class: "blocks", id: "confidence-root" }, step, top, status);
  clear(el, h("h2", {}, "Confidence Tests"), root);
  let timer = null;
  let drawn = "";
  let scan = null; // the last PTP scan
  let scanning = false;
  let last = null;
  let loop = null; // what loop tests are possible, looked up before each run
  const loopBox = h("div", {});
  const dspMsg = h("div", { id: "dsp-inline-result", "aria-live": "polite" });
  let looked = false;
  let stepDrawn = "";
  let wasRunningDsp = false;
  let dspStartError = "";
  const picked = new Set(["live", "rates"]);

  async function findLoop() {
    looked = true;
    try {
      loop = await get("/api/confidence/loop");
    } catch (err) {
      loop = null;
      if (!last?.running) toast(err.message, "error");
    }
    drawLoop();
  }

  function drawLoop() {
    const at = document.activeElement?.id;
    const start = (tests) => call("/api/confidence/start", { test: "loop", tests });
    clear(loopBox, loopBlock(loop, picked, Boolean(last?.running), { redraw: drawLoop, look: () => { loop = null; drawLoop(); findLoop(); }, start }));
    if (at?.startsWith("loop-")) document.getElementById(at)?.focus();
  }

  async function call(path, body) {
    try {
      await post(path, body);
    } catch (err) {
      toast(err.message, "error");
    }
    await load();
  }

  async function findUnits() {
    scanning = true;
    redraw();
    try {
      scan = await get("/api/confidence/ptp/scan");
    } catch (err) {
      scan = null;
      toast(err.message, "error");
    }
    scanning = false;
    redraw();
  }

  function ptpBlock(data) {
    const t = TESTS.ptp;
    const running = scan ? scan.units.filter((u) => u.running) : [];
    const unit = h("select", { "aria-label": "Unit for the PTP test", id: "ptp-unit" }, running.map((u) => h("option", { value: u.ip }, `${u.name} (${u.ip}, ${u.state || "?"})`)));
    const seconds = h("select", { "aria-label": `Length of ${t.title}` }, data.durations.map((s) => h("option", { value: s }, LABELS[s] || `${s} s`)));
    const find = h("button", { class: "btn", type: "button", id: "ptp-scan", disabled: scanning || data.running, onclick: findUnits }, scanning ? "Scanning\u2026" : "Scan for units");
    const start = h(
      "button",
      {
        class: "btn btn-primary",
        type: "button",
        id: "start-ptp",
        disabled: data.running || scanning || !running.length || !scan.this_unit.running,
        onclick: () => {
          start.disabled = true;
          call("/api/confidence/start", { test: "ptp", address: unit.value, seconds: Number(seconds.value) });
        },
      },
      "Run PTP test"
    );
    const notes = [];
    if (scan && !scan.this_unit.running) notes.push(h("p", { class: "note warn" }, "PTP is not running on this unit (Configure \u2192 Network & DBA)."));
    if (scan && !scan.units.length) notes.push(h("p", { class: "note warn" }, "No follower or DBA slave was found."));
    else if (scan && !running.length) notes.push(h("p", { class: "note warn" }, "None of the units found is running PTP."));
    const others = scan ? scan.units.filter((u) => !u.running) : [];
    if (others.length) notes.push(h("p", { class: "muted small" }, others.map((u) => `${u.name}: ${u.note}`).join(" \u00b7 ")));
    return h(
      "section",
      { class: "block", id: "block-confidence-ptp" },
      h("header", {}, h("h3", {}, t.title)),
      h("div", { class: "block-body" }, h("p", { class: "muted small" }, t.about), ...notes, h("div", { class: "buttons" }, find, running.length ? unit : null, seconds, start))
    );
  }

  function drawDspMsg(data) {
    if (dspStartError) {
      clear(dspMsg, h("p", { class: "note bad", style: "margin-top:8px" }, `Audio Path Check failed to start: ${dspStartError}`));
      return;
    }
    if (data.running && data.test === "dsp") {
      clear(dspMsg, h("p", { class: "note", style: "margin-top:8px" }, `Running Audio Path Check\u2026 ${data.message || ""}`));
      return;
    }
    const r = data.result;
    if (!r || r.test !== "dsp") {
      clear(dspMsg);
      return;
    }
    const bad = (r.checks || []).filter((c) => c.grade === "fail");
    const warns = (r.checks || []).filter((c) => c.grade === "warn");
    if (r.grade === "fail" || !r.ok) {
      const reasons = bad.length
        ? bad.slice(0, 5).map((c) => `${c.name}: ${c.text}`)
        : [];
      clear(
        dspMsg,
        h(
          "div",
          { class: "note bad", style: "margin-top:8px" },
          h("strong", {}, "Audio Path Check failed: "),
          r.summary || "One or more checks failed. See the details below.",
          reasons.length ? h("ul", { style: "margin:4px 0 0 18px;padding:0" }, reasons.map((t) => h("li", {}, t))) : null,
          bad.length > 5 ? h("div", { class: "small" }, `...and ${bad.length - 5} more failed check(s) in Last result below.`) : null
        )
      );
    } else if (r.grade === "warn") {
      const reasons = warns.slice(0, 5).map((c) => `${c.name}: ${c.text}`);
      clear(
        dspMsg,
        h(
          "div",
          { class: "note warn", style: "margin-top:8px" },
          h("strong", {}, "Audio Path Check passed with warnings: "),
          r.summary || "Review the warnings below.",
          reasons.length ? h("ul", { style: "margin:4px 0 0 18px;padding:0" }, reasons.map((t) => h("li", {}, t))) : null
        )
      );
    } else {
      clear(
        dspMsg,
        h(
          "div",
          { class: "note good", style: "margin-top:8px" },
          h("strong", {}, "Audio Path Check succeeded: "),
          r.summary || `All ${(r.checks || []).length} checks passed.`
        )
      );
    }
  }

  function dspBlock(data) {
    const t = TESTS.dsp;
    const unit = h("select", { "aria-label": "Unit to check", id: "dsp-unit" }, h("option", { value: "" }, "This unit"), data.units.map((u) => h("option", { value: u.ip }, `${u.name} (${u.ip})`)));
    const start = h(
      "button",
      {
        class: "btn btn-primary",
        type: "button",
        id: "start-dsp",
        disabled: data.running,
        onclick: async () => {
          start.disabled = true;
          dspStartError = "";
          clear(dspMsg, h("p", { class: "note", style: "margin-top:8px" }, "Starting Audio Path Check\u2026"));
          try {
            await post("/api/confidence/start", { test: "dsp", address: unit.value });
          } catch (err) {
            dspStartError = err.message;
            toast(`Audio Path Check failed to start: ${err.message}`, "error");
          }
          await load();
        },
      },
      "Run check"
    );
    return h(
      "section",
      { class: "block", id: "block-confidence-dsp" },
      h("header", {}, h("h3", {}, t.title)),
      h("div", { class: "block-body" }, h("p", { class: "muted small" }, t.about), h("div", { class: "buttons" }, data.units.length ? unit : null, start), dspMsg)
    );
  }

  async function setStop(stop, unsafe) {
    const now = unsafe.length ? `\n\nUnsafe now: ${unsafe.map((r) => r.place).join(", ")}. That will be muted from the next stream on.` : "";
    const ask = stop ? `Stop unsafe setups?\n\nFrom now on a speaker setup that breaks a rule starts muted, and a Room EQ change that breaks one is not used.${now}` : "Only report again?\n\nA setup that is muted now becomes audible at the current volume. Turn the amps off first if you are not sure about it.";
    if (!window.confirm(ask)) return redraw();
    try {
      const res = await put("/api/confidence/output-check", { stop });
      if (res.refused) toast(`Muted from the next stream on: ${res.refused}`, "error");
      else toast(stop ? "Unsafe setups are stopped from now on." : "The output checker only reports.", "ok");
    } catch (err) {
      toast(err.message, "error");
    }
    drawn = "";
    await load();
  }

  // What the output checker found in the setups Hydra Sound made since it started (backend app/output).
  function outputBlock(rows, stop, problem) {
    const unsafe = rows.filter((r) => !r.ok);
    const badge = !rows.length ? null : unsafe.length ? h("span", { class: "badge bad" }, "Look here") : h("span", { class: "badge good" }, "Safe");
    const row = (r) =>
      h(
        "tr",
        {},
        h("td", {}, h("span", { class: `badge ${r.ok ? "good" : r.error ? "warn" : "bad"}` }, r.ok ? "Safe" : r.error ? "Not checked" : "Unsafe"), r.stopped ? h("div", { class: "small" }, "Stopped") : null),
        h("td", {}, r.place),
        h("td", {}, r.error || (r.findings.length ? r.findings.map((t) => h("div", {}, t)) : null), h("div", { class: "muted small" }, `Last: ${new Date(r.when).toLocaleString()}. ${r.checked} checked, ${r.unsafe} unsafe.`))
      );
    return h(
      "section",
      { class: "block", id: "block-output-check" },
      h("header", {}, h("h3", {}, "Output checker"), badge),
      h(
        "div",
        { class: "block-body" },
        h("p", { class: "muted small" }, "Reads every speaker setup that Hydra Sound makes: maximum volume, crossovers, low cuts, levels, unused outputs. Everything it finds is in the log."),
        problem ? h("p", { class: "note warn", id: "output-problem" }, `The speakers are muted. ${problem}. Correct the setting, or turn the switch off.`) : null,
        h(
          "label",
          { class: "check" },
          h("input", { type: "checkbox", id: "output-stop", checked: stop, onchange: (ev) => setStop(ev.target.checked, unsafe) }),
          " Stop unsafe setups"
        ),
        h("p", { class: "muted small" }, stop ? "On: an unsafe setup starts muted, also after a restart or a power cut, and an unsafe Room EQ change is not used." : "Off: it only reports. Nothing is stopped or muted. Turn it on once this list has stayed \"Safe\" for some days."),
        rows.length ? h("table", { class: "proftable", id: "output-checks" }, h("tbody", {}, rows.map(row))) : h("p", {}, "Nothing has been checked since Hydra Sound started.")
      )
    );
  }

  function checkTable(checks) {
    const rows = [];
    let part = "";
    for (const c of checks) {
      if (c.part && c.part !== part) {
        part = c.part;
        rows.push(h("tr", { class: "part" }, h("th", { colspan: 3 }, part)));
      }
      rows.push(checkRow(c));
    }
    return h("table", { class: "proftable", id: "confidence-checks" }, h("tbody", {}, rows));
  }

  function checkRow(c) {
    const [tone, word] = GRADES[c.grade] || GRADES.fail;
    return h("tr", {}, h("td", {}, h("span", { class: `badge ${tone}` }, word)), h("td", {}, c.name), h("td", {}, c.text, c.detail ? h("div", { class: "muted small" }, c.detail) : null));
  }

  function redraw() {
    drawn = "";
    if (last) render(last);
  }

  function testBlock(id, data) {
    const t = TESTS[id];
    const online = data.followers.filter((f) => f.online);
    const follower = h("select", { "aria-label": `Follower for ${t.title}` }, online.map((f) => h("option", { value: f.uuid }, f.name)));
    const seconds = h("select", { "aria-label": `Length of ${t.title}` }, data.durations.map((s) => h("option", { value: s }, LABELS[s] || `${s} s`)));
    const blocked = id === "adat" && data.adat && !data.adat.ok ? data.adat.reason : "";
    const start = h(
      "button",
      {
        class: "btn btn-primary",
        type: "button",
        id: `start-${id}`,
        disabled: data.running || !online.length || Boolean(blocked),
        onclick: () => {
          if (id === "adat" && !window.confirm("Playback stops on this unit and the follower until the test ends. Start?")) return;
          start.disabled = true;
          call("/api/confidence/start", { test: id, follower_uuid: follower.value, seconds: Number(seconds.value) });
        },
      },
      "Start"
    );
    return h(
      "section",
      { class: "block", id: `block-confidence-${id}` },
      h("header", {}, h("h3", {}, t.title)),
      h(
        "div",
        { class: "block-body" },
        h("p", { class: "muted small" }, t.about),
        blocked ? h("p", { class: "note warn" }, blocked) : null,
        h("div", { class: "buttons" }, follower, seconds, start)
      )
    );
  }

  function usbBlock(data) {
    const t = TESTS.usb;
    const blocked = data.adat && data.adat.card == null ? data.adat.reason : "";
    const seconds = h("select", { "aria-label": `Length of ${t.title}`, id: "usb-seconds" }, (data.usb_durations || [300, 3600, 28800]).map((s) => h("option", { value: s }, LABELS[s] || `${s} s`)));
    const start = h(
      "button",
      {
        class: "btn btn-primary",
        type: "button",
        id: "start-usb",
        disabled: data.running || Boolean(blocked),
        onclick: () => {
          if (!window.confirm("Playback stops and every output of the 16i16 is off until the test ends. Start?")) return;
          start.disabled = true;
          call("/api/confidence/start", { test: "usb", seconds: Number(seconds.value) });
        },
      },
      "Start USB test"
    );
    return h(
      "section",
      { class: "block", id: "block-confidence-usb" },
      h("header", {}, h("h3", {}, t.title)),
      h("div", { class: "block-body" }, h("p", { class: "muted small" }, t.about), blocked ? h("p", { class: "note warn" }, blocked) : null, h("div", { class: "buttons" }, seconds, start))
    );
  }

  function firBlock(data) {
    const t = TESTS.fir;
    const durs = data.fir_durations || [60, 300];
    const seconds = h("select", { "aria-label": `Length of ${t.title}`, id: "fir-seconds" }, durs.map((s) => h("option", { value: s }, LABELS[s] || `${s} s`)));
    const start = h(
      "button",
      {
        class: "btn btn-primary",
        type: "button",
        id: "start-fir",
        disabled: data.running,
        onclick: () => {
          if (!window.confirm("Speakers are muted and playback stops during the FIR load test. Start?")) return;
          start.disabled = true;
          call("/api/confidence/start", { test: "fir", seconds: Number(seconds.value) });
        },
      },
      "Start"
    );
    return h(
      "section",
      { class: "block", id: "block-confidence-fir" },
      h("header", {}, h("h3", {}, t.title)),
      h("div", { class: "block-body" }, h("p", { class: "muted small" }, t.about), h("div", { class: "buttons" }, seconds, start))
    );
  }

  function stressBlock(data) {
    const t = TESTS.stress;
    const online = data.followers.filter((f) => f.online);
    const follower = online.length ? h("select", { "aria-label": `Follower for ${t.title}`, id: "stress-follower" }, online.map((f) => h("option", { value: f.uuid }, f.name))) : null;
    const durs = data.stress_durations || [60, 300, 3600];
    const seconds = h("select", { "aria-label": `Length of ${t.title}`, id: "stress-seconds" }, durs.map((s) => h("option", { value: s }, LABELS[s] || `${s} s`)));
    const start = h(
      "button",
      {
        class: "btn btn-primary",
        type: "button",
        id: "start-stress",
        disabled: data.running,
        onclick: () => {
          if (!window.confirm("Playback stops on this unit, and on the follower when the ADAT link is tested, until the Stress test ends. Start?")) return;
          start.disabled = true;
          call("/api/confidence/start", { test: "stress", follower_uuid: follower ? follower.value : "", seconds: Number(seconds.value) });
        },
      },
      "Start Stress test"
    );
    return h(
      "section",
      { class: "block", id: "block-confidence-stress" },
      h("header", {}, h("h3", {}, t.title)),
      h("div", { class: "block-body" }, h("p", { class: "muted small" }, t.about), h("div", { class: "buttons" }, follower, seconds, start))
    );
  }

  function render(data) {
    last = data;
    // The choices are only redrawn when something about them changes, so a selection is not lost.
    const key = JSON.stringify([data.leader, data.followers, data.running, data.adat, data.units, data.output_check, data.output_stop, data.output_problem]);
    if (key !== drawn) {
      drawn = key;
      const notes = [];
      if (!data.leader) notes.push(h("p", { class: "note" }, "Run the AES67 and ADAT loop tests from the cluster Leader (Configure \u2192 Cluster Manager)."));
      else if (!data.followers.some((f) => f.online)) notes.push(h("p", { class: "note warn" }, "No follower is online."));
      clear(
        top,
        outputBlock(data.output_check || [], Boolean(data.output_stop), data.output_problem || ""),
        dspBlock(data),
        firBlock(data),
        stressBlock(data),
        usbBlock(data),
        loopBox,
        ptpBlock(data),
        ...notes,
        testBlock("aes67", data),
        testBlock("adat", data)
      );
    }
    const now = JSON.stringify([data.running, data.ask, data.muted]);
    if (now !== stepDrawn) {
      stepDrawn = now;
      clear(step, stepBlock(data, call));
      if (data.ask) step.scrollIntoView({ block: "start", behavior: "smooth" });
      drawLoop();
    }
    if (data.running) looked = false; // a run can change what is possible
    else if (!looked) findLoop();
    const r = data.result;
    if (data.running && data.test === "dsp") {
      wasRunningDsp = true;
    } else if (wasRunningDsp && !data.running && r && r.test === "dsp") {
      wasRunningDsp = false;
      if (r.grade === "fail" || !r.ok) toast(`Audio Path Check failed: ${r.summary || "see details"}`, "error");
      else if (r.grade === "warn") toast(`Audio Path Check warning: ${r.summary || "see details"}`, "warn");
      else toast(`Audio Path Check succeeded: ${r.summary || "all checks passed."}`, "ok");
    }
    drawDspMsg(data);
    const done = Math.floor(data.elapsed / 60);
    const timed = data.seconds > 0;
    const [tone, word] = (r && GRADES[r.grade]) || (r && r.ok ? ["good", "Passed"] : ["bad", "Failed"]);
    const about = r ? [TESTS[r.test]?.title, r.follower, LABELS[r.seconds], new Date(r.when).toLocaleString()].filter(Boolean).join(" \u00b7 ") : "";
    clear(
      status,
      data.running
        ? h(
            "section",
            { class: "block", id: "block-confidence-status" },
            h("header", {}, h("h3", {}, `Running: ${TESTS[data.test]?.title}, ${data.follower}`), timed ? h("span", { class: "summary" }, `${done}:${String(data.elapsed % 60).padStart(2, "0")} of ${LABELS[data.seconds]}`) : null),
            h(
              "div",
              { class: "block-body" },
              h("progress", timed ? { max: data.seconds, value: data.elapsed, style: "width:100%" } : { max: 1, value: data.progress || 0, style: "width:100%" }),
              h("p", {}, data.message),
              h("div", { class: "buttons" }, h("button", { class: "btn btn-danger", type: "button", onclick: () => call("/api/confidence/stop", {}) }, "Stop test"))
            )
          )
        : null,
      r
        ? h(
            "section",
            { class: "block", id: "block-confidence-result" },
            h("header", {}, h("h3", {}, data.running ? "Last result (live)" : "Last result"), h("span", { class: `badge ${tone}` }, word)),
            h("div", { class: "block-body" }, h("p", {}, r.summary), r.checks ? checkTable(r.checks) : null, h("p", { class: "muted small" }, about))
          )
        : null,
      data.lines.length ? h("pre", { class: "small", style: "white-space:pre-wrap;max-height:16em;overflow:auto" }, data.lines.join("\n")) : null
    );
  }

  async function load() {
    try {
      render(await get("/api/confidence"));
    } catch (err) {
      clear(status, h("p", { class: "note warn" }, `Could not load: ${err.message}`));
    }
  }

  load();
  timer = setInterval(load, 2000);
  return () => clearInterval(timer);
}
