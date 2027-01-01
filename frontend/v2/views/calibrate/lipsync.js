// Calibrate -> Lip Sync (iPhone): an optional way to set lip sync. A phone films a test clip at the seat; the box
// works out how early or late the sound is (backend app/lipsync). Hydra only shows values: the user enters them
// in the AV receiver or in the player.

import { ApiError, api, get, post } from "../../core/api.js";
import { actionButton, card, errText, every, fmtBytes } from "../../core/actions.js";
import { clear, h, toast } from "../../core/dom.js";

const STORE_KEY = "hydra.lipsync";
const PLAYERS = [["Roku", "Roku"], ["PC with mpv", "PC with mpv"], ["", "Another player"]];
const STEPS = { starting: "Starting", picture: "Looking at the picture", compare: "Comparing the sound" };
const WORDS = { good: ["good", "Good"], ok: ["warn", "Within limits"], bad: ["bad", "Outside the limits"] };

/** 38 -> "38 ms early", -42 -> "42 ms late" */
export function offset(ms) {
  const n = Math.round(ms);
  return n === 0 ? "exactly in time" : `${Math.abs(n)} ms ${n > 0 ? "early" : "late"}`;
}

/** The latest and earliest start as one phrase. */
export function range(w) {
  const late = Math.round(w.late);
  const early = Math.round(w.early);
  if (late === early) return offset(late);
  if (late >= 0) return `${late} to ${early} ms early`;
  if (early <= 0) return `${-early} to ${-late} ms late`;
  return `${-late} ms late to ${early} ms early`;
}

/** A line for mpv.conf, in seconds. Positive = sound later. */
export const mpvDelay = (ms) => `audio-delay=${(ms / 1000).toFixed(3)}`;

function remembered() {
  try {
    return JSON.parse(localStorage.getItem(STORE_KEY) || "{}");
  } catch {
    return {};
  }
}

/** The file as it is, with progress. fetch() cannot tell how much was sent. */
function send(url, file, onProgress) {
  const xhr = new XMLHttpRequest();
  const done = new Promise((resolve, reject) => {
    xhr.open("PUT", url);
    xhr.responseType = "json";
    xhr.upload.onprogress = (e) => e.lengthComputable && onProgress(e.loaded / e.total);
    xhr.onload = () => (xhr.status < 300 ? resolve(xhr.response) : reject(new ApiError(xhr.status, xhr.response?.detail || `HTTP ${xhr.status}`)));
    xhr.onerror = () => reject(new Error("The file could not be sent. Is the box still there?"));
    xhr.onabort = () => reject(new Error("Stopped."));
    xhr.send(file);
  });
  return { done, stop: () => xhr.abort() };
}

export function mount(el) {
  let data = null;
  let gone = false;
  let sending = null;
  let stopPoll = null;
  let sound = null; // the user's own sound file, on the box
  const say = { clip: "", player: "Roku", other: "", otherOwn: false, avr: "", avrRead: false, playerMs: "0", through: false, phone: "", rate: "24", kind: "dd", ...remembered() };
  const keep = () => {
    try {
      localStorage.setItem(STORE_KEY, JSON.stringify({ ...say, avrRead: false, avr: "" }));
    } catch {
      /* private window */
    }
  };
  const slots = Object.fromEntries(["tools", "clips", "film", "send", "work", "result", "history"].map((k) => [k, h("div", { id: `ls-${k}`, class: "ls-slot" })]));
  clear(
    el,
    h("h2", {}, "Lip Sync (iPhone)"),
    h("p", { class: "muted" }, "Optional. Measures at your seat how early or late the sound is, with a phone video of a test clip. It covers everything in between: player, AV receiver, projector or TV, and Hydra. The other procedures on the Calibration Plan stay as they are. Hydra changes nothing by itself: you enter the values. ", h("a", { href: "/help/LIP-SYNC.md", target: "_blank", rel: "noopener" }, "Guide")),
    Object.values(slots)
  );

  const ownDelay = () => say.player === "PC with mpv" || (say.player === "" && say.otherOwn);
  const field = (label, control, note) => h("label", { class: "field" }, h("span", { class: "field-label" }, label), control, note ? h("span", { class: "muted small" }, note) : null);
  const select = (id, current, options, onchange) => h("select", { id, onchange: (e) => { onchange(e.target.value); keep(); } }, options.map(([v, label]) => h("option", { value: v, selected: v === current }, label)));
  const check = (id, current, label, onchange) => h("label", { class: "st-check" }, h("input", { type: "checkbox", id, checked: current, onchange: (e) => { onchange(e.target.checked); keep(); } }), label);

  async function refresh() {
    const now = say.avr === "" ? "" : `?avr_ms=${encodeURIComponent(say.avr)}`;
    try {
      data = await get(`/api/lipsync${now}`);
    } catch (err) {
      return clear(slots.tools, h("p", { class: "note bad" }, errText(err)));
    }
    if (gone) return;
    drawAll();
    if (data.job.running) follow();
  }

  function drawAll() {
    drawTools();
    drawClips();
    drawFilm();
    drawSend();
    drawWork(data.job);
    drawResult();
    drawHistory();
  }

  // ------------------------------------------------------------------ ffmpeg
  function drawTools(text = "") {
    if (data.tools) return clear(slots.tools);
    clear(
      slots.tools,
      h("div", { class: "note warn", id: "ls-need-tools" },
        h("p", {}, "This page needs the free program ffmpeg, which is not on this box yet. Installing it takes a few minutes; music can go on."),
        h("div", { class: "btnrow" }, actionButton("Install ffmpeg", install, { id: "ls-install", kind: "btn-primary" })),
        text ? h("pre", { class: "logbox" }, text) : null)
    );
  }
  async function install() {
    const res = await post("/api/modules/ffmpeg/update");
    if (res.ok === false) throw new Error(res.error || "Could not start");
    const stop = every(async () => {
      const st = await get("/api/modules/update/status");
      if (gone) return stop();
      if (st.running) return drawTools(st.output);
      stop();
      toast(st.ok ? "ffmpeg is installed" : "The installation failed. See the log.", st.ok ? "info" : "error");
      refresh();
    }, 2000);
  }

  // ------------------------------------------------------------------ 1. clips
  function drawClips() {
    const busy = data.job.running;
    const rate = select("ls-rate", say.rate, data.rates.map((r) => [r.id, r.label]), (v) => { say.rate = v; });
    const kind = select("ls-kind", say.kind, data.sounds.map((s) => [s.id, s.label]), (v) => { say.kind = v; });
    const make = actionButton("Make this clip", async () => { take(await post("/api/lipsync/clips", { rate: say.rate, sound: say.kind })); }, { id: "ls-make", kind: "btn-primary" });
    make.disabled = busy || !data.tools;
    clear(
      slots.clips,
      card("ls-clips", "1. Test clips", `${data.clips.length} on this box`,
        h("p", {}, `One clip lasts ${data.length_s} seconds: a white picture, then 12 flashes with a sound. Make one for each frame rate and sound format you use, because both change the timing. Films are 23.976 fps. Then copy it to where your player finds it.`),
        data.clips.length
          ? h("ul", { class: "modlist", id: "ls-cliplist" }, data.clips.map((c) => h("li", { class: "modrow", dataset: { clip: c.id } },
              h("div", {}, h("strong", {}, `${c.sound}, ${label(c.rate)}`), h("div", { class: "muted small" }, [fmtBytes(c.bytes), c.own ? "short chirps" : "your own sound", c.made_at].join(" \u00b7 "))),
              h("div", { class: "rowactions" },
                h("a", { class: "btn", href: `/api/lipsync/clips/${encodeURIComponent(c.id)}/file`, download: c.file }, "Download"),
                actionButton("Delete", async () => {
                  if (!window.confirm(`Delete the clip ${c.sound}, ${label(c.rate)}?`)) return;
                  take(await api(`/api/lipsync/clips/${encodeURIComponent(c.id)}`, { method: "DELETE" }));
                }, { kind: "btn-danger" })))))
          : null,
        h("div", { class: "fields" }, field("Frame rate", rate), field("Sound", kind)),
        h("div", { class: "btnrow" }, make),
        drawOwn(busy))
    );
  }
  const label = (rate) => data.rates.find((r) => r.id === rate)?.label || rate;

  function drawOwn(busy) {
    const input = h("input", { type: "file", id: "ls-sound-file", multiple: true, hidden: true });
    input.addEventListener("change", async () => {
      const files = [...input.files];
      input.value = "";
      let added = 0;
      for (const f of files) {
        if (gone) return;
        let other = false;
        await upload("sound", f, (got) => {
          if (got.clip) return void added++;
          sound = { ...got, name: f.name, track: got.tracks[0].index, begin: "0" };
          other = true;
          drawClips();
        });
        if (other) break; // this one needs choices first, and the box keeps one file at a time
      }
      if (added) toast(added === 1 ? "The clip was added" : `${added} clips were added`);
    });
    const pick = h("button", { class: "btn", type: "button", id: "ls-sound-pick", disabled: busy || !data.tools || Boolean(sending), onclick: () => input.click() }, sound ? "Choose another file\u2026" : "Choose files\u2026");
    const begin = h("input", { type: "number", id: "ls-begin", min: 0, step: 1, value: sound?.begin || "0", oninput: (e) => { sound.begin = e.target.value; } });
    return h("details", { class: "advanced", id: "ls-own", open: Boolean(sound) },
      h("summary", {}, "Atmos, TrueHD or DTS: add your own clips or sound files"),
      h("p", {}, h("strong", {}, "Finished clips"), " (made on a Hydra page or with the earlier test kit): choose one or several. They are added as they are."),
      h("p", {}, h("strong", {}, "Any other sound file:"), ` Hydra cannot make these formats, but it makes a clip with the track of your file, unchanged. It needs ${data.length_s} seconds of sound that does not repeat itself. Steady noise from a Dolby or DTS test disc works best; music and speech often work too.`),
      sound
        ? h("div", {},
            h("p", {}, h("strong", {}, sound.name), ` (${fmtBytes(sound.bytes)})`),
            h("div", { class: "fields" },
              field("Sound track", select("ls-track", String(sound.track), sound.tracks.map((t) => [String(t.index), `${t.name}${t.channels ? `, ${t.channels} channels` : ""}${t.language ? `, ${t.language}` : ""}`]), (v) => { sound.track = Number(v); })),
              field("Start at second", begin),
              field("Frame rate", select("ls-own-rate", say.rate, data.rates.map((r) => [r.id, r.label]), (v) => { say.rate = v; }))),
            h("div", { class: "btnrow" }, actionButton("Make a clip with this sound", async () => {
              take(await post("/api/lipsync/clips/from", { upload: sound.token, track: sound.track, rate: say.rate, begin_s: Number(sound.begin) || 0 }));
            }, { id: "ls-make-own", kind: "btn-primary" }), pick))
        : h("div", { class: "btnrow" }, pick),
      input);
  }

  // ------------------------------------------------------------------ 2. film
  function drawFilm() {
    const li = (...t) => h("li", {}, t);
    clear(
      slots.film,
      card("ls-film", "2. Film the screen", "",
        h("ol", {},
          li(h("strong", {}, "iPhone, once: "), "Settings, Camera, Record Video: ", h("strong", {}, "1080p at 60 fps"), ", and ", h("strong", {}, "Auto FPS off"), "."),
          li("Settings of the AV receiver as for films: the same sound mode, and Lip Sync on ", h("strong", {}, "Manual"), "."),
          li("Turn the volume ", h("strong", {}, "down"), " before the first start, above all with steady noise. Then raise it until it is about as loud as speech."),
          li("Hold the phone at your seat, or put it on a stand there. The screen must fill the middle of the picture."),
          li("Start recording, then play the clip. While the white picture shows, press and hold on it until AE/AF LOCK appears."),
          li("Keep recording until after the last flash. Then start the clip again from the beginning, ", h("strong", {}, "at least 3 times"), ", all in one video. Each start is a little different, so one is not enough."),
          li("Look at the AV receiver's display: does it show the sound format of the clip? If not, the player converts it.")),
        h("p", { class: "muted small" }, "The screen flashes white 12 times, about every 2 seconds. Other phones work too, if they film 60 pictures a second."))
    );
  }

  // ------------------------------------------------------------------ 3. send
  function drawSend() {
    const clips = data.clips;
    if (!clips.some((c) => c.id === say.clip)) say.clip = clips[clips.length - 1]?.id || "";
    if (say.phone === "") say.phone = String(data.phone_ms);
    const input = h("input", { type: "file", accept: "video/*,.mov,.mp4,.m4v", id: "ls-video", hidden: true });
    input.addEventListener("change", () => {
      const f = input.files[0];
      input.value = "";
      if (f) upload("recording", f, analyzeNow);
    });
    const ms = h("input", { type: "number", id: "ls-avr-ms", min: 0, max: 500, step: 1, value: say.avr, placeholder: "ms", oninput: (e) => { say.avr = e.target.value; say.avrRead = false; } });
    const ip = h("input", { type: "text", id: "ls-avr-ip", value: data.avr.ip, placeholder: "192.168.x.x" });
    const read = actionButton("Read it from the Yamaha", async () => {
      if (!ip.value.trim()) throw new Error("Enter the receiver's IP address first.");
      const got = await post("/api/lipsync/avr", { ip: ip.value });
      data.avr.ip = ip.value.trim();
      Object.assign(say, { avr: String(got.lipsync_ms), avrRead: true });
      toast(`Lip Sync is ${got.lipsync_ms} ms${got.lipsync_mode ? ` (${got.lipsync_mode})` : ""}`);
      if (/auto/i.test(got.lipsync_mode || "")) toast("Lip Sync is on Auto. Set it to Manual, or the value can change by itself.", "error");
      await refresh();
    }, { id: "ls-avr-read" });
    const again = data.upload?.kind === "recording" && !data.job.running;
    const go = h("button", { class: "btn btn-primary", type: "button", id: "ls-choose", disabled: !clips.length || !data.tools || data.job.running || Boolean(sending), onclick: () => { if (ready()) input.click(); } }, again ? "Choose another video\u2026" : "Choose the video and measure\u2026");
    clear(
      slots.send,
      card("ls-send", "3. Send the recording", "",
        h("div", { class: "fields" },
          field("Clip that was played", select("ls-clip", say.clip, clips.length ? clips.map((c) => [c.id, `${c.sound}, ${label(c.rate)}${c.own ? "" : " (own sound)"}`]) : [["", "Make a clip first"]], (v) => { say.clip = v; })),
          field("Player", select("ls-player", say.player, PLAYERS, (v) => { say.player = v; drawSend(); })),
          say.player === "" ? field("Its name", h("input", { type: "text", id: "ls-other", maxlength: 40, value: say.other, oninput: (e) => { say.other = e.target.value; keep(); } })) : null,
          ownDelay() ? field("Its own sound delay during the recording (ms)", h("input", { type: "number", id: "ls-player-ms", step: 1, value: say.playerMs, oninput: (e) => { say.playerMs = e.target.value; keep(); } }), say.player === "PC with mpv" ? "0, unless mpv.conf sets audio-delay" : "+ = sound later") : null,
          field("Lip Sync of the AV receiver during the recording (ms)", ms, say.avrRead ? "Read from the receiver" : "0 if you have no AV receiver")),
        say.player === "" ? check("ls-other-own", say.otherOwn, "This player can delay its own sound", (v) => { say.otherOwn = v; drawSend(); }) : null,
        h("div", { class: "btnrow" }, field("Yamaha's IP address", ip), read),
        h("p", {}, check("ls-through", say.through, "Film sound goes through Hydra Sound (line input)", (v) => { say.through = v; })),
        h("details", { class: "advanced" }, h("summary", {}, "Phone correction"),
          h("div", { class: "fields" }, field("The phone's picture is later than its sound by (ms)", h("input", { type: "number", id: "ls-phone", step: 0.5, value: say.phone, oninput: (e) => { say.phone = e.target.value; keep(); } }), "3 was measured on an iPhone 17. Keep it if you do not know better."))),
        h("div", { class: "btnrow" }, again ? actionButton("Measure the same video again", () => analyzeNow(data.upload), { id: "ls-again", kind: "btn-primary" }) : null, go),
        input,
        h("p", { class: "muted small" }, "Copy the video from the phone as it is: with AirDrop, a cable, iCloud Drive or Google Drive. On the phone itself, choose it from Files and not from Photos, which makes it smaller and spoils it. Hydra deletes the video after measuring."))
    );
  }

  function ready() {
    const ms = Number(say.avr);
    if (say.avr === "" || !(ms >= 0 && ms <= 500)) return toast("Enter the AV receiver's Lip Sync value first (0 to 500 ms), or read it.", "error"), false;
    if (say.player === "" && !say.other.trim()) return toast("Enter the player's name first.", "error"), false;
    return true;
  }

  async function analyzeNow(got) {
    if (!ready()) return refresh();
    const taken = {
      clip: say.clip, player: say.player || say.other, own_delay: ownDelay(), avr_ms: Number(say.avr), avr_read: say.avrRead,
      player_ms: ownDelay() ? Number(say.playerMs) || 0 : 0, through_hydra: say.through, phone_ms: Number(say.phone) || 0,
    };
    take(await post("/api/lipsync/analyze", { upload: got.token, taken }));
  }

  // ------------------------------------------------------------------ uploads and work
  async function upload(kind, file, then) {
    const bar = h("progress", { max: 1, value: 0 });
    const text = h("p", { role: "status" }, `Sending ${file.name} (${fmtBytes(file.size)})\u2026`);
    sending = send(`/api/lipsync/upload/${kind}`, file, (p) => { bar.value = p; if (p === 1) text.textContent = "Checking the file\u2026"; });
    drawClips();
    drawSend();
    clear(slots.work, h("div", { class: "note", id: "ls-sending" }, text, bar, h("div", { class: "btnrow" }, h("button", { class: "btn", type: "button", onclick: () => sending?.stop() }, "Stop"))));
    slots.work.scrollIntoView({ block: "nearest" });
    let got = null;
    try {
      got = await sending.done;
    } catch (err) {
      toast(errText(err), "error");
    }
    sending = null;
    if (gone) return;
    clear(slots.work);
    try {
      if (got) await then(got);
    } catch (err) {
      toast(errText(err), "error");
    }
    if (!stopPoll) await refresh();
  }

  function take(view) {
    data = { ...data, ...view };
    drawAll();
    if (data.job.running) follow();
  }

  function follow() {
    if (stopPoll) return;
    stopPoll = every(async () => {
      const job = await get("/api/lipsync/job");
      if (gone) return;
      if (job.running) return drawWork(job);
      stopPoll?.();
      stopPoll = null;
      if (!job.error && job.what === "clip") toast("The clip is ready");
      await refresh();
      if (!job.error && job.what === "analysis") slots.result.scrollIntoView({ behavior: "smooth", block: "start" });
    }, 1000);
  }

  function drawWork(job) {
    if (sending) return;
    if (job.running) {
      const what = job.what === "clip" ? "Making the clip. This takes a minute or two." : `${STEPS[job.step] || "Working"}\u2026 This takes about as long as the recording. Music goes on.`;
      const old = slots.work.querySelector("#ls-working");
      if (old) {
        old.querySelector("p").textContent = what;
        const bar = old.querySelector("progress");
        if (job.step === "picture") bar.value = job.done;
        else bar.removeAttribute("value");
        return;
      }
      return clear(slots.work, h("div", { class: "note", id: "ls-working" }, h("p", { role: "status" }, what), h("progress", { max: 1 }), h("div", { class: "btnrow" }, actionButton("Cancel", async () => {
        stopPoll?.();
        stopPoll = null;
        take(await post("/api/lipsync/cancel"));
      }, { id: "ls-cancel" }))));
    }
    clear(slots.work, job.error ? h("p", { class: "note bad", id: "ls-error" }, job.error) : null);
  }

  // ------------------------------------------------------------------ 4. result
  const badge = (v) => h("span", { class: `badge ${WORDS[v][0]}` }, WORDS[v][1]);

  function setting(r, a) {
    if (r.own_delay) return h("div", {}, r.player === "PC with mpv" ? h("code", {}, mpvDelay(r.player_ms)) : `Sound delay ${r.player_ms} ms in the player`, h("div", { class: "muted small" }, `with the AV receiver at ${a.used_ms} ms`));
    if (a.avr_ms !== null) return `AV receiver: ${a.avr_ms} ms`;
    return h("div", {}, `AV receiver: ${r.single_ms} ms`, h("div", { class: "muted small" }, "only while this plays"));
  }

  function drawResult() {
    const a = data.advice;
    if (!a) return clear(slots.result, card("ls-result", "4. Result", "", h("p", { class: "muted" }, "Nothing measured yet.")));
    const receiver = a.rows.some((r) => !r.own_delay);
    const why = a.notes.some((n) => n.kind === "bad"); // the note says it better
    const head = a.avr_ms !== null
      ? h("p", { class: "note good", id: "ls-advice" }, h("strong", {}, `Set Lip Sync on the AV receiver to ${a.avr_ms} ms, on Manual.`), a.avr_now_ms !== null ? ` It is ${a.avr_now_ms} ms now.` : "")
      : why ? null : receiver ? h("p", { class: "note warn", id: "ls-advice" }, h("strong", {}, "No single AV receiver value fits everything you measured.")) : h("p", { class: "note good", id: "ls-advice" }, h("strong", {}, "Set the delay in the player, as listed below."));
    clear(
      slots.result,
      card("ls-result", "4. Result", data.setup,
        head,
        a.notes.map((n) => h("p", { class: `note ${n.kind}` }, n.text)),
        h("div", { class: "as-tablewrap" }, h("table", { class: "lt-results", id: "ls-table" },
          h("thead", {}, h("tr", {}, ["Player and sound", "Without any delay", "What to set", "Then every start is", ""].map((t) => h("th", {}, t)))),
          h("tbody", {}, a.rows.map((r) => {
            const then = !r.own_delay && a.avr_ms === null ? r.with_single : r.with_best;
            return h("tr", {},
              h("td", {}, h("strong", {}, r.player), h("div", {}, `${r.sound}, ${r.rate}`), h("div", { class: "muted small" }, `${r.count} start${r.count === 1 ? "" : "s"}`)),
              h("td", {}, offset(r.without_delay.average), h("div", { class: "muted small" }, range(r.without_delay))),
              h("td", {}, setting(r, a)), h("td", {}, range(then)), h("td", {}, badge(then.verdict)));
          })))),
        h("p", { class: "muted small" }, `Good: every start within ${a.limits.goal} ms. Within limits: at most ${a.limits.early} ms early or ${a.limits.late} ms late, which most people do not notice (ITU-R BT.1359). Early is noticed much sooner than late.`),
        h("p", { class: "muted small" }, "After you have set a value, record once more to check it. Measure again when something in the chain changes: latency mode, FIR, AV receiver sound settings, projector picture mode."))
    );
  }

  // ------------------------------------------------------------------ history
  function drawHistory() {
    if (!data.results.length) return clear(slots.history);
    clear(
      slots.history,
      card("ls-history", "Measurements", `${data.results.length}`,
        h("ul", { class: "modlist", id: "ls-list" }, data.results.map((r) => h("li", { class: "modrow", dataset: { result: r.id } },
          h("div", {},
            h("strong", {}, `${r.player}, ${r.sound}, ${r.rate_label} `), badge(r.verdict), r.current ? null : h("span", { class: "badge muted" }, "older setup, not counted"),
            h("div", {}, `Starts: ${r.starts.map(offset).join(", ")}`),
            h("div", { class: "muted small" }, [r.at, `AV receiver at ${r.avr_ms} ms`, r.own_delay ? `player at ${r.player_ms} ms` : "", r.setup, r.plus_minus_ms ? `\u00b1 ${Math.ceil(r.plus_minus_ms)} ms` : "", r.front_ms !== null && r.center_ms !== null ? `front ${offset(r.front_ms)}, center ${offset(r.center_ms)}` : ""].filter(Boolean).join(" \u00b7 ")),
            r.warnings.map((w) => h("div", { class: "note warn small" }, w))),
          h("div", { class: "rowactions" }, actionButton("Delete", async () => {
            if (!window.confirm("Delete this measurement?")) return;
            await api(`/api/lipsync/results/${encodeURIComponent(r.id)}`, { method: "DELETE" });
            await refresh();
          }, { kind: "btn-danger" }))))))
    );
  }

  refresh();
  return () => {
    gone = true;
    stopPoll?.();
    sending?.stop();
  };
}
