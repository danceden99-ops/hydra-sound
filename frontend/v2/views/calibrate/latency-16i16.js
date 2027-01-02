// Calibrate -> Latency Test, the part with a Scarlett 16i16: what to measure, the cables for it, the steps during the
// run, and the results (backend app/system/latency_steps.py; it runs as a confidence test).

import { ApiError, get, post } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";
import { cablesOf, cableTable, minutes, stepBlock, warn } from "../maintain/loop-tests.js";

const GROUPS = [
  ["No cable needed", ["inside"]],
  ["One 16i16 and cables", ["converters", "tweeter", "rear", "optical"]],
  ["Both 16i16s", ["movie_subs", "movie_front"]],
  ["AV receiver", ["center"]],
];
const CLIPS = [["dd", "Dolby Digital"], ["ddp", "Dolby Digital Plus"], ["pcm", "PCM"]];

export function mount16i16(host) {
  let offer = null; // what can be measured, looked up before each run
  let data = null; // the state of the test runner
  let last = null; // the newest results
  let why = "";
  let gone = false;
  const picked = new Set(["inside"]);

  const mine = () => data?.test === "latency";
  const call = async (path, body) => {
    try {
      await post(path, body);
    } catch (err) {
      toast(err instanceof ApiError ? err.message : String(err), "error");
    }
    await poll();
  };

  async function look() {
    try {
      offer = await get("/api/confidence/latency");
      last = offer.last;
      why = "";
    } catch (err) {
      offer = null;
      why = err instanceof ApiError && err.status === 409 ? "" : String(err.message || err);
    }
    draw();
  }

  async function poll() {
    const was = data?.running;
    try {
      data = await get("/api/confidence");
    } catch {
      return;
    }
    if (gone) return;
    if (!data.running && (was || !offer)) return look();
    draw();
  }

  function results(rows) {
    return h("div", { class: "as-tablewrap" }, h("table", { class: "lt-results", id: "lat-results" },
      h("thead", {}, h("tr", {}, ["What", "Measured", "Meaning"].map((t) => h("th", {}, t)))),
      h("tbody", {}, rows.map((r) => h("tr", { dataset: { test: r.test } }, h("td", {}, r.name), h("td", {}, h("strong", {}, r.value)), h("td", { class: "small" }, r.note, r.when ? h("div", { class: "muted" }, `${r.when.slice(0, 16).replace("T", " ")}${r.version ? `, ${r.version}` : ""}`) : null))))));
  }

  function choice(t, running) {
    return h("tr", { dataset: { test: t.id } },
      h("td", {}, h("input", { type: "checkbox", id: `lat-${t.id}`, checked: picked.has(t.id) && !t.why, disabled: running || Boolean(t.why), onchange: (e) => { if (e.target.checked) picked.add(t.id); else picked.delete(t.id); draw(); } })),
      h("td", {}, h("label", { for: `lat-${t.id}` }, h("strong", {}, t.name)), h("div", { class: "muted small" }, t.about), t.why ? h("div", { class: "note warn small" }, `Not possible now: ${t.why}`) : null),
      h("td", { class: "small" }, t.why ? "" : minutes(t.minutes)));
  }

  function draw() {
    if (gone) return;
    const running = Boolean(data?.running);
    const body = h("div", { class: "block-body" });
    const block = h("section", { class: "block", id: "block-latency-16i16" }, h("header", {}, h("h3", {}, "With a Scarlett 16i16"), h("span", { class: "summary" }, offer?.unit || "")), body);
    body.append(h("p", { class: "muted small" }, "Very quiet noise goes round through the 16i16 and Hydra, and the time of one round is the delay. Your real settings are used, and no second interface is needed. All outputs are off; a cable step switches on one socket."));
    const parts = [block];
    if (running && mine()) {
      body.append(h("p", { id: "lat-message", role: "status" }, data.message), h("progress", { max: 1, value: data.progress || 0 }), h("div", { class: "buttons" }, h("button", { class: "btn btn-danger", type: "button", id: "lat-stop", onclick: () => call("/api/confidence/stop", {}) }, "Stop")));
      const step = stepBlock(data, call);
      if (step) parts.unshift(step);
    } else if (running) {
      body.append(h("p", { class: "note" }, "Another test is running (Maintain, Confidence Tests). Wait for it to finish."));
    } else if (!offer) {
      body.append(h("p", { class: why ? "note warn" : "muted" }, why || "Looking at the 16i16\u2026"));
    } else {
      const has = Object.fromEntries(offer.tests.map((t) => [t.id, t]));
      if (offer.borrowed) body.append(h("p", { class: "note" }, "Hydra plays through another device now. The 16i16 is measured with your main output's settings."));
      for (const [title, ids] of GROUPS) body.append(h("h4", {}, title), h("table", { class: "proftable" }, h("tbody", {}, ids.map((i) => choice(has[i], false)))));
      if (!has.center.why) body.append(h("p", { class: "small", id: "lat-clips" }, "Clip for \u201cCenter against front\u201d. Play it on the AV receiver's player: ", CLIPS.map(([id, name], i) => [i ? " \u00b7 " : "", h("a", { href: `/api/confidence/latency/clip/${id}`, download: `hydra-center-front-${id}.mkv` }, name)]), ". Making it takes some seconds the first time."));
      const chosen = offer.tests.filter((t) => picked.has(t.id) && !t.why);
      const cables = cablesOf(chosen);
      if (cables.length) body.append(h("h4", {}, "Cables for your choice"), h("p", { class: "note warn small" }, "Get these ready, but do not plug anything in yet. Start first: then all outputs are muted, and Hydra asks for one step at a time. You can leave any step out."), cableTable(cables));
      const go = () => call("/api/confidence/start", { test: "latency", tests: chosen.map((t) => t.id) });
      body.append(h("div", { class: "buttons" },
        h("button", { class: "btn btn-primary", type: "button", id: "lat-start", disabled: !chosen.length, onclick: () => warn(offer, chosen, cables, go) }, "Measure"),
        h("span", { class: "muted small" }, chosen.length ? `${chosen.length} selected, ${minutes(chosen.reduce((n, t) => n + t.minutes, 0))}${cables.length ? " plus the time for the cables" : ""}` : "Nothing selected"),
        h("button", { class: "btn", type: "button", id: "lat-look", onclick: () => { offer = null; draw(); look(); } }, "Look at the 16i16 again")));
    }
    const res = !running && mine() ? data.result : null;
    if (res && res.test === "latency") {
      const bad = (res.checks || []).filter((c) => c.grade === "fail" || c.grade === "warn");
      parts.push(h("section", { class: "block" }, h("div", { class: "block-body" }, h("p", { class: `note ${res.ok ? "good" : "warn"}`, id: "lat-summary" }, res.summary), bad.length ? h("ul", { class: "small" }, bad.map((c) => h("li", {}, `${c.part}: ${c.text}`))) : null)));
    }
    if (last?.rows?.length) parts.push(h("section", { class: "block", id: "block-latency-results" }, h("header", {}, h("h3", {}, "Measured with the 16i16"), h("span", { class: "summary" }, last.when.slice(0, 10))), h("div", { class: "block-body" }, results(last.rows), h("p", { class: "muted small" }, "The picture, and the time a receiver takes to decode a sound format, cannot be measured with cables. For those: ", h("a", { href: "#/calibrate/lipsync" }, "Lip Sync (iPhone)"), "."))));
    clear(host, parts);
  }

  poll();
  const timer = setInterval(() => { if (data?.running) poll(); }, 1000);
  return () => { gone = true; clearInterval(timer); };
}
