// Calibrate -> Test signals: sine tones (incl. the room's f1 / 2*f1), band-limited pink noise and
// uploaded WAV files, all through the normal output path (volume limit and Room EQ apply).

import { api, get, post } from "../../core/api.js";
import { actionButton, card, errText, fmtBytes } from "../../core/actions.js";
import { clear, h, toast } from "../../core/dom.js";
import { state, subscribe } from "../../core/store.js";
import { formatLength } from "../../core/units.js";

const SPEED_OF_SOUND = 343.0;
const clampHz = (v) => Math.max(15, Math.min(500, Math.round(v * 10) / 10));

export function roomModes(lengthM) {
  const f1 = SPEED_OF_SOUND / (2 * Math.max(0.5, Number(lengthM) || 0));
  return { f1: Math.round(f1 * 10) / 10, f2: Math.round(2 * f1 * 10) / 10 };
}

export function mount(el) {
  const nowBox = h("div", { class: "pathsummary", id: "tone-now" }, "Nothing playing.");
  const stopBtn = h("button", { class: "btn btn-danger", type: "button", id: "tone-stop", hidden: true }, "Stop");
  const override = h("input", { type: "checkbox", id: "tone-override" });
  const files = h("div", { id: "tone-files" });
  const xoBox = h("div", { id: "ts-xo-routing" });
  clear(
    el,
    h("h2", {}, "Test Signals"),
    h("p", { class: "muted" }, "Signals play through the normal output: resampling, Room EQ and the maximum-volume limit all apply. Only one plays at a time."),
    xoBox,
    h("div", { class: "nowrow" }, nowBox, stopBtn),
    h("div", { class: "blocks" }, h("div", { id: "slot-sine" }), h("div", { id: "slot-pink" }), files, h("div", { id: "slot-level" }))
  );

  // ------------------------------------------------------------------ crossover routing warning
  // With a speaker crossover set up, test signals go through CamillaDSP like a streaming source
  // (Input A): the routing grid, the crossover filters and the tweeter protection all apply.
  let xoKey = "";
  async function paintCrossover() {
    const cfg = state.config;
    const has = Boolean(cfg?.multichannel?.enabled) && (cfg?.outputs || []).some((b) => b.crossover_role && b.crossover_role !== "none");
    if (!has) {
      xoKey = "";
      return clear(xoBox);
    }
    let r;
    try {
      r = (await get("/api/v2/multichannel")).summary.test_signal_routing || [];
    } catch {
      return;
    }
    const k = JSON.stringify(r);
    if (k === xoKey) return;
    xoKey = k;
    const label = { plays: "plays", muted: "MUTED", protected: "MUTED (protection)", not_routed: "not routed" };
    clear(
      xoBox,
      h(
        "div",
        { class: "note warn xo-route", role: "alert" },
        h("strong", {}, "Speaker crossover loaded. "),
        "Test signals play through CamillaDSP with the crossover: they follow Input A's routing (streaming sources), each bus's crossover filter, trim and polarity. Crossover buses stay muted until their high-pass or low-pass is set. Start at a low volume.",
        h(
          "table",
          { class: "mcgrid", id: "ts-xo-table" },
          h("thead", {}, h("tr", {}, ["Bus", "Driver", "Output", "Crossover", "Test signal"].map((t) => h("th", {}, t)))),
          h(
            "tbody",
            {},
            r.map((b) =>
              h(
                "tr",
                { dataset: { bus: b.bus_id, state: b.state } },
                h("td", {}, b.name),
                h("td", {}, b.role === "none" ? "\u2014" : b.role),
                h("td", {}, b.where),
                h("td", {}, b.filters.join(", ") || (b.role === "none" ? "\u2014" : "none")),
                h("td", { class: b.state === "plays" ? "" : "bad" }, label[b.state] || b.state, b.state === "protected" ? h("div", { class: "small" }, b.detail.replace("muted by crossover protection: ", "")) : null)
              )
            )
          )
        ),
        h("a", { href: "#/configure/output" }, "Change the crossover and routing")
      )
    );
  }
  paintCrossover();

  // ------------------------------------------------------------------ playing state
  let playing = false;
  function paintNow() {
    const st = state.status;
    playing = Boolean(st?.test_tone_active);
    nowBox.textContent = playing ? `Playing: ${st.test_tone_file || "440 Hz sine"}` : "Nothing playing.";
    nowBox.className = `pathsummary${playing ? " dsp" : ""}`;
    stopBtn.hidden = !playing;
  }
  stopBtn.addEventListener("click", async () => {
    try {
      const r = await post("/api/audio/test-tone");
      if (r.playing) await post("/api/audio/test-tone"); // it had stopped already and started again
    } catch (err) {
      toast(errText(err), "error");
    }
  });

  /** Start a signal. The endpoint toggles, so a running signal is stopped first. */
  async function play(body, label) {
    const payload = { override_test_cap: override.checked, ...body };
    let r = await post("/api/audio/test-tone", payload);
    if (!r.playing) r = await post("/api/audio/test-tone", payload);
    toast(`Playing ${r.file || label}`);
  }

  // ------------------------------------------------------------------ sine
  const freq = h("input", { type: "number", id: "tone-freq", min: 15, max: 500, step: 0.1, value: 50, "aria-label": "Frequency in Hz" });
  const length = state.config?.dba?.room_length_m;
  const lengthText = length ? formatLength(length) : "not set";
  const modes = roomModes(length);
  const quick = [
    actionButton("440 Hz", () => play({ mode: "default" }, "440 Hz sine"), { id: "tone-440" }),
    actionButton(`f1 \u00b7 ${modes.f1} Hz`, () => play({ mode: "sine", freq_hz: clampHz(modes.f1) }, "f1"), { id: "tone-f1", title: `Lowest length mode of a ${lengthText} room` }),
    actionButton(`2\u00b7f1 \u00b7 ${modes.f2} Hz`, () => play({ mode: "sine", freq_hz: clampHz(modes.f2) }, "2\u00b7f1"), { id: "tone-f2" }),
  ];
  clear(
    el.querySelector("#slot-sine"),
    card(
      "sine",
      "Sine tone",
      "15\u2013500 Hz",
      h("div", { class: "buttons" }, quick),
      h("p", { class: "muted small" }, `f1 and 2\u00b7f1 come from the room length (${lengthText}, Network & sync / DBA wizard). Use them for live nulling.`),
      h("div", { class: "buttons" }, h("label", { class: "inline" }, "Frequency ", freq, " Hz"), actionButton("Play", () => {
        const v = Number(freq.value);
        if (!(v >= 15 && v <= 500)) throw new Error("Choose a frequency between 15 and 500 Hz.");
        return play({ mode: "sine", freq_hz: v }, `${v} Hz`);
      }, { id: "tone-custom", kind: "btn-primary" }))
    )
  );

  // ------------------------------------------------------------------ pink noise
  const lo = h("input", { type: "number", id: "pink-lo", min: 15, max: 200, value: 30, "aria-label": "Low edge in Hz" });
  const hi = h("input", { type: "number", id: "pink-hi", min: 20, max: 400, value: 80, "aria-label": "High edge in Hz" });
  clear(
    el.querySelector("#slot-pink"),
    card(
      "pink",
      "Band-limited pink noise",
      "15 s",
      h("p", { class: "muted small" }, "For level checks with an SPL meter or RTA, such as matching two rear subs (30\u201380 Hz)."),
      h("div", { class: "buttons" }, h("label", { class: "inline" }, "From ", lo, " Hz"), h("label", { class: "inline" }, "to ", hi, " Hz"), actionButton("Play", () => {
        const a = Number(lo.value);
        const b = Number(hi.value);
        if (!(a >= 15 && a <= 200 && b >= 20 && b <= 400 && b > a)) throw new Error("Choose 15\u2013200 Hz for the low edge and a higher edge up to 400 Hz.");
        return play({ mode: "pink_noise", low_hz: a, high_hz: b }, "pink noise");
      }, { id: "pink-play", kind: "btn-primary" }))
    )
  );

  // ------------------------------------------------------------------ uploaded files
  async function loadFiles() {
    let lib;
    try {
      lib = await get("/api/audio/test-tones");
    } catch (err) {
      return clear(files, card("files", "Your WAV files", "unavailable", h("p", { class: "note warn" }, errText(err))));
    }
    const input = h("input", { type: "file", accept: ".wav,audio/wav,audio/x-wav", id: "tone-upload", hidden: true });
    input.addEventListener("change", async () => {
      const f = input.files[0];
      input.value = "";
      if (!f) return;
      if (f.size > lib.max_bytes) return toast(`Too large: at most ${fmtBytes(lib.max_bytes)}.`, "error");
      try {
        const b64 = await new Promise((resolve, reject) => {
          const r = new FileReader();
          r.onload = () => resolve(String(r.result).split(",")[1] || "");
          r.onerror = () => reject(new Error("Could not read the file"));
          r.readAsDataURL(f);
        });
        await post("/api/audio/test-tones", { filename: f.name, content_b64: b64 });
        toast(`Uploaded ${f.name}`);
        loadFiles();
      } catch (err) {
        toast(`Upload failed: ${errText(err)}`, "error");
      }
    });
    clear(
      files,
      card(
        "files",
        "Your WAV files",
        `${lib.files.length} of ${lib.max_files}`,
        h("p", { class: "muted small" }, "Signals made with REW's generator (sweeps, pink noise\u2026): mono or stereo, 16/24/32-bit PCM or 32-bit float."),
        lib.files.length
          ? h("ul", { class: "modlist" }, lib.files.map((f) => h("li", { class: "modrow", dataset: { tone: f.name } }, h("div", {}, h("strong", {}, f.name), h("div", { class: "muted small" }, [fmtBytes(f.size_bytes), f.sample_rate ? `${f.sample_rate / 1000} kHz` : "", f.channels ? `${f.channels} ch` : "", f.duration_s ? `${Math.round(f.duration_s)} s` : ""].filter(Boolean).join(" \u00b7 "))), h("div", { class: "rowactions" }, actionButton("Play", () => play({ file: f.name }, f.name)), actionButton("Delete", async () => { if (!window.confirm(`Delete ${f.name}?`)) return; await api(`/api/audio/test-tones/${encodeURIComponent(f.name)}`, { method: "DELETE" }); loadFiles(); }, { kind: "btn-danger" })))))
          : h("p", { class: "muted" }, "No files uploaded."),
        lib.files.length < lib.max_files ? h("button", { class: "btn", type: "button", id: "tone-upload-btn", onclick: () => input.click() }, "Upload a WAV\u2026") : null,
        input
      )
    );
  }
  loadFiles();

  // ------------------------------------------------------------------ level
  override.addEventListener("change", () => {
    if (override.checked && !window.confirm("Play test signals above 50 % volume?\n\nThe maximum-volume limit still applies, but test tones are loud and steady. Start low.")) override.checked = false;
  });
  clear(
    el.querySelector("#slot-level"),
    card(
      "level",
      "Level",
      "",
      h("p", { class: "muted small" }, "Test signals start at your current volume, capped at 50 %. Keep one volume for all measurements in a calibration."),
      h("label", { class: "inline" }, override, " Allow above 50 % (up to the maximum-volume limit)")
    )
  );

  paintNow();
  return subscribe((kind) => {
    if (kind === "config") paintCrossover();
    if (kind === "status") paintNow();
  });
}
