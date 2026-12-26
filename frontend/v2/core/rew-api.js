// Shared helper for connecting to a running REW Web Services instance (port 4735)
// from the calibration wizards.

import { ApiError, get, put } from "./api.js";
import { clear, h } from "./dom.js";
import { loadRoom, roomPicker } from "./room-map.js";
import { featureAvailable } from "./store.js";

const REW_URL_KEY = "hydra.rewUrl";

export function loadRewUrl() {
  try {
    return localStorage.getItem(REW_URL_KEY) || "";
  } catch {
    return "";
  }
}

export function saveRewUrl(url) {
  try {
    localStorage.setItem(REW_URL_KEY, url);
  } catch {
    /* private mode */
  }
}

export function rewOptionLabel(m) {
  return m?.title || m?.name || m?.uuid || "Measurement";
}

/** The name plus what the user said it is, on Calibrate -> REW Sweeps. */
function optionText(m) {
  const flags = [m.speaker_name, m.position_name, m.dba === true ? "DBA on" : m.dba === false ? "DBA off" : "", m.fir ? "FIR on" : ""].filter(Boolean);
  return m.speaker || m.position ? `${rewOptionLabel(m)} (${flags.join(", ")})` : rewOptionLabel(m);
}

/** The newest sweep with the wanted label. ``want``: {speaker, dba, fir, place}. ``place``: the name of
 *  another seat than the main one; then only a sweep that is labelled with that seat will do. */
function wanted(measurements, want) {
  const fits = (m) => want.speaker.includes(m.speaker) && (want.place ? [m.place, m.position_name].includes(want.place) : !m.position || m.position === "seat") && ["dba", "fir"].every((k) => want[k] === undefined || m[k] === null || m[k] === undefined || m[k] === want[k]);
  return measurements.filter((m) => m.speaker && fits(m)).at(-1); // REW's order: the newest is last
}

export function populateRewSelect(select, measurements, { optional = false, want = null } = {}) {
  const prev = select.value;
  if (!select.dataset.watched) {
    select.dataset.watched = "1";
    select.addEventListener("change", () => { select.dataset.picked = "1"; }); // the user's own choice stays
  }
  const options = (rows) => rows.map((m) => h("option", { value: m.uuid }, optionText(m)));
  const kept = measurements.filter((m) => m.stored);
  const open = measurements.filter((m) => !m.stored);
  clear(
    select,
    optional ? h("option", { value: "" }, "(none)") : null,
    kept.length ? h("optgroup", { label: "Kept on Hydra" }, options(kept)) : null,
    kept.length && open.length ? h("optgroup", { label: "Open in REW now" }, options(open)) : options(open)
  );
  if (prev && [...select.options].some((o) => o.value === prev)) {
    select.value = prev;
  }
  // Once sweeps have labels, a wrong guess is worse than an empty box.
  const decide = want && !(select.value && select.dataset.picked) && measurements.some((m) => m.speaker);
  if (decide) {
    const match = wanted(measurements, want);
    if (!match && !optional) select.prepend(h("option", { value: "" }, "Choose a sweep, or take a new one"));
    select.value = match ? match.uuid : "";
  }
  select.dataset.matched = decide ? "1" : ""; // no first-come choice by the page
}

export function createRewConnector({ idPrefix = "rew", onLoaded }) {
  const urlInput = h("input", {
    type: "text",
    id: `${idPrefix}-url`,
    value: loadRewUrl(),
    placeholder: "e.g. 192.168.121.50:4735 or localhost:4735",
    "aria-label": "REW Web Services host or URL",
  });
  const status = h("span", { class: "muted small", id: `${idPrefix}-status` }, "Not connected.");
  const connectBtn = h("button", { class: "btn", type: "button", id: `${idPrefix}-connect` }, "Connect to REW");

  const auto = h("p", { class: "muted small", id: `${idPrefix}-auto` });
  let lastUrl = "";
  let measurements = [];
  let kept = []; // Hydra's own copies: usable without REW
  let byHand = null; // REW's list after pressing Connect with another address, or with "Follow REW" off
  let revision = "";
  const page = location.hash.split("?")[0];

  function show(list) {
    const now = JSON.stringify(list.map((m) => [m.uuid, m.title, m.speaker, m.position, m.dba, m.fir, m.stored]));
    if (now === revision) return;
    revision = now;
    measurements = list;
    onLoaded?.(list, lastUrl);
  }
  const merged = () => [...kept, ...(byHand || []).filter((m) => !kept.some((k) => k.uuid === m.uuid))];

  /** Hydra's list: its own copies, plus what is open in REW while "Follow REW" is on. */
  async function refresh() {
    const v = await get("/api/rew/link");
    const list = v.sweeps.filter((m) => m.stored || m.in_rew).reverse();
    kept = list.filter((m) => m.stored);
    const link = (text) => h("a", { href: "#/calibrate/rew" }, text);
    clear(auto, v.enabled ? ["New sweeps appear here by themselves. ", link("Say what each one is"), "."] : ["To let new sweeps appear by themselves, switch on ", link("Follow REW"), "."]);
    if (v.enabled && !byHand) {
      if (v.url && document.activeElement !== urlInput) urlInput.value = v.url;
      lastUrl = v.base_url;
      status.textContent = v.state === "connected" ? `Following REW. ${list.length} sweep${list.length === 1 ? "" : "s"} to choose from.` : v.state === "lost" ? `${v.error} The sweeps kept on Hydra still work.` : "Connecting\u2026";
      if (list.length || measurements.length) show(list);
    } else if (byHand || kept.length || measurements.length) {
      if (!byHand) status.textContent = `${kept.length} sweep${kept.length === 1 ? "" : "s"} kept on Hydra. Connect to see what is open in REW.`;
      show(merged());
    }
    return v;
  }
  if (featureAvailable("rew_link")) {
    const tick = async () => {
      if (location.hash.split("?")[0] !== page) return; // another page: stop
      await refresh().catch(() => {});
      setTimeout(tick, 3000);
    };
    setTimeout(tick, 0);
  }

  connectBtn.onclick = async () => {
    const raw = urlInput.value.trim() || "localhost:4735";
    saveRewUrl(urlInput.value.trim());
    connectBtn.disabled = true;
    status.textContent = "Connecting\u2026";
    try {
      const res = await get(`/api/rew/measurements?url=${encodeURIComponent(raw)}`);
      lastUrl = res.base_url;
      byHand = res.measurements || [];
      revision = "";
      const list = merged();
      status.textContent = `Connected to ${lastUrl} (${byHand.length} measurement${byHand.length === 1 ? "" : "s"}).`;
      show(list);
    } catch (err) {
      const msg = err instanceof ApiError ? err.message : err?.message || String(err);
      status.textContent = msg;
    } finally {
      connectBtn.disabled = false;
    }
  };

  return {
    el: h(
      "div",
      { class: "fields" },
      h("label", { class: "field wide" }, h("span", { class: "field-label" }, "REW API host / IP:port"), urlInput),
      h("div", { class: "buttons" }, connectBtn, status),
      auto
    ),
    getUrl: () => lastUrl || urlInput.value.trim() || "localhost:4735",
    getMeasurements: () => measurements,
    refresh,
  };
}

/** A choice of sweep with "Take a new sweep": sets the label for it, shows what to fix first, waits, and chooses it. */
export function sweepField(label, select, connector, next) {
  const out = h("div", { class: "rl-take", role: "status" });
  const page = location.hash.split("?")[0];
  let run = 0;
  const start = h("button", { class: "linklike", type: "button", id: `${select.id}-take` }, "Take a new sweep");
  const notes = (items) => items.map((n) => h("p", { class: `note small ${n.level === "bad" ? "bad" : n.level === "warn" ? "warn" : ""}` }, n.text));
  const link = h("a", { href: "#/calibrate/rew" }, "REW Sweeps");
  start.onclick = async () => {
    const mine = ++run;
    const alive = () => mine === run && location.hash.split("?")[0] === page;
    try {
      let v = await get("/api/rew/link");
      if (!v.enabled) return clear(out, h("p", { class: "note small warn" }, "Switch on Follow REW first, on ", link, "."));
      if (v.state !== "connected") return clear(out, h("p", { class: "note small warn" }, v.error || "Hydra is still connecting to REW. Try again in a moment."));
      const before = new Set(v.sweeps.map((s) => s.uuid));
      const { where = "at the main seat", ...asked } = next();
      const plan = { position: "seat", dba: null, fir: null, ...asked };
      v = await put("/api/rew/link/next", plan);
      const name = v.speakers.find((s) => s.id === plan.speaker)?.name || "the speaker";
      const stop = h("button", { class: "linklike", type: "button", onclick: () => { run++; clear(out); } }, "Stop waiting");
      while (alive()) {
        const fresh = v.sweeps.find((s) => s.new && !before.has(s.uuid));
        if (fresh) {
          await connector.refresh();
          select.value = fresh.uuid;
          select.dataset.picked = "1";
          select.dispatchEvent(new Event("change"));
          clear(out, h("p", { class: "note small good" }, `Got it: ${fresh.title}.`), notes(fresh.notes));
          return;
        }
        clear(out, h("p", { class: "note small" }, h("strong", {}, "Now press Start in REW. "), `Measure: ${name}. Microphone ${where}. Hydra is waiting. `, stop), notes(v.setup), notes(v.hydra_setup));
        await new Promise((done) => setTimeout(done, 2000));
        if (alive()) v = await get("/api/rew/link");
      }
    } catch (err) {
      if (mine === run) clear(out, h("p", { class: "note small warn" }, err?.message || String(err)));
    }
  };
  const has = featureAvailable("rew_link");
  return h("div", { class: "field" }, h("label", { class: "field-label", for: select.id }, label), select, has ? start : null, out, has ? planFor(select, connector) : null);
}

/** The chosen sweep on the floor plan, where its labels can be set by clicking. Nothing without a plan. */
function planFor(select, connector) {
  let open = false;
  let room = null;
  let row = null;
  const note = h("p", { class: "note small" });
  const toggle = h("button", { class: "linklike", type: "button", id: `${select.id}-plan`, hidden: true, "aria-expanded": "false" }, "Show on floor plan");
  const picker = roomPicker({
    id: `${select.id}-map`,
    onChange: async (change) => {
      if (!row) return;
      const label = { speaker: row.speaker, position: row.position_id ?? row.position, place: row.place, dba: row.dba, fir: row.fir, mic: row.mic };
      const next = change.mic ? { mic: change.mic, position: "other", place: "" } : change;
      try {
        await put(`/api/rew/link/sweeps/${encodeURIComponent(row.uuid)}`, { ...label, ...next });
        await connector.refresh();
        await show();
      } catch (err) {
        clear(note, err?.message || String(err));
        note.hidden = false;
      }
    },
  });
  async function show() {
    picker.el.hidden = !open;
    note.hidden = true;
    toggle.textContent = open ? "Hide the floor plan" : "Show on floor plan";
    toggle.setAttribute("aria-expanded", String(open));
    if (!open) return;
    try {
      const link = await get("/api/rew/link");
      room = await loadRoom(link.room);
      row = link.sweeps.find((x) => x.uuid === select.value) || null;
      if (row) picker.draw(room, row);
      picker.el.hidden = !row;
      clear(note, row ? "" : select.value ? "This sweep is not on Hydra’s list. Label it on Calibrate → REW Sweeps." : "Choose a sweep first.");
      note.hidden = !!row;
    } catch (err) {
      clear(note, err?.message || String(err));
      note.hidden = false;
    }
  }
  toggle.onclick = () => { open = !open; show(); };
  select.addEventListener("change", show);
  loadRoom().then((r) => { toggle.hidden = !r.plan; }).catch(() => {});
  picker.el.hidden = note.hidden = true;
  return h("div", { class: "rm-wrap" }, toggle, note, picker.el);
}
