// Maintain -> Confidence Tests: loop tests between this Leader and a Follower
// (backend app/system/confidence.py).

import { get, post } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";

const LABELS = { 30: "30 seconds", 300: "5 minutes", 3600: "1 hour" };
const TESTS = {
  aes67: {
    title: "AES67 network loop",
    about: "Sends an audio stream to the follower and back over the network, and counts lost or damaged packets and the round-trip time. Music can keep playing.",
  },
  adat: {
    title: "ADAT loop",
    about: "Needs two Scarlett 16i16s with an optical cable in each direction (Out to In). Both units stop playing and switch off all speaker and headphone outputs for the test; routing, line input and profile are put back afterwards, also after a restart or power cut.",
  },
};

export function mount(el) {
  const top = h("div", { class: "blocks" });
  const status = h("div", { "aria-live": "polite" });
  const root = h("div", { class: "blocks", id: "confidence-root" }, top, status);
  clear(el, h("h2", {}, "Confidence Tests"), root);
  let timer = null;
  let drawn = "";

  async function call(path, body) {
    try {
      await post(path, body);
    } catch (err) {
      toast(err.message, "error");
    }
    await load();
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

  function render(data) {
    // The choices are only redrawn when something about them changes, so a selection is not lost.
    const key = JSON.stringify([data.leader, data.followers, data.running, data.adat]);
    if (key !== drawn) {
      drawn = key;
      const notes = [];
      if (!data.leader) notes.push(h("p", { class: "note" }, "Run these tests from the cluster Leader (Configure \u2192 Cluster Manager)."));
      else if (!data.followers.some((f) => f.online)) notes.push(h("p", { class: "note warn" }, "No follower is online."));
      clear(
        top,
        ...notes,
        testBlock("aes67", data),
        testBlock("adat", data),
        h("p", { class: "muted small" }, "PTP clock readiness for the rear subwoofer has its own test in the ", h("a", { href: "#/calibrate/dba" }, "DBA Wizard"), ".")
      );
    }
    const r = data.result;
    const done = Math.floor(data.elapsed / 60);
    clear(
      status,
      data.running
        ? h(
            "section",
            { class: "block", id: "block-confidence-status" },
            h("header", {}, h("h3", {}, `Running: ${TESTS[data.test]?.title}, ${data.follower}`), h("span", { class: "summary" }, `${done}:${String(data.elapsed % 60).padStart(2, "0")} of ${LABELS[data.seconds]}`)),
            h(
              "div",
              { class: "block-body" },
              h("progress", { max: data.seconds, value: data.elapsed, style: "width:100%" }),
              h("p", {}, data.message),
              h("div", { class: "buttons" }, h("button", { class: "btn btn-danger", type: "button", onclick: () => call("/api/confidence/stop", {}) }, "Stop test"))
            )
          )
        : null,
      r && !data.running
        ? h(
            "section",
            { class: "block", id: "block-confidence-result" },
            h("header", {}, h("h3", {}, "Last result"), h("span", { class: `badge ${r.ok ? "good" : "bad"}` }, r.ok ? "Passed" : "Failed")),
            h("div", { class: "block-body" }, h("p", {}, r.summary), h("p", { class: "muted small" }, `${TESTS[r.test]?.title} \u00b7 ${r.follower} \u00b7 ${LABELS[r.seconds]} \u00b7 ${new Date(r.when).toLocaleString()}`))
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
