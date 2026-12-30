// Calibrate -> REW Sweeps: the live link to REW (backend app/audio/rew_link.py). Sweeps made in REW
// appear here, the user says what each one is, and REW's settings are checked before a sweep.
// Nothing here changes REW. Only two things change a sound setting: a list of sweeps mutes outputs while it
// is open, and Apply under "REW's Alignment Tool" sets delays.

import { errText } from "../../core/actions.js";
import { del, get, post, put } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";
import { loadRewUrl, saveRewUrl } from "../../core/rew-api.js";
import { forgetRoom, loadRoom, roomPicker } from "../../core/room-map.js";
import { featureAvailable } from "../../core/store.js";

const LINK = "/api/rew/link";
const POLL_MS = 2500;

export function mount(el) {
  let view = null;
  let alive = true;
  let timer = 0;
  let known = null; // sweeps already on the page, to announce new ones
  const compared = new Map(); // uuid -> the answer of "Compare with"
  const cards = new Map(); // uuid -> {el, key}: a card is redrawn only when its own facts change
  const drawn = {}; // the same for the other parts
  let room = null; // the floor plan, if the user has one
  const openMaps = new Set(); // sweeps whose plan is shown
  const pickers = new Map(); // uuid -> the plan of that card
  const nextMap = roomPicker({ id: "rl-next-map", onChange: (change) => saveNext(change) });

  const top = h("div", { id: "rl-top" });
  const checkNote = h("div", { id: "rl-check", "aria-live": "polite" });
  let checkSeq = 0;
  const guide = h("div", { id: "rl-guide" });
  const next = h("div", { id: "rl-next" });
  const align = h("div", { id: "rl-align" });
  let aligned = null; // the aligned sum on show: {uuid, result, error, outputs, side, profiles}
  const list = h("div", { class: "rl-list", id: "rl-list" });
  const listHead = h("div", { id: "rl-listhead" });
  const planBox = h("div", { id: "rl-plan" });
  clear(el, h("h2", {}, "REW Sweeps"), h("p", { class: "muted" }, "Sweeps you make in REW appear here by themselves, and Hydra checks REW\u2019s settings before you press Start. Hydra only reads: it never starts a sweep and never changes or deletes anything in REW."), h("div", { class: "blocks" }, top, guide, next, align, h("section", { class: "as-section", id: "rl-sweeps" }, listHead, list), planBox));

  async function send(call) {
    try {
      view = await call();
      draw();
      return true;
    } catch (err) {
      toast(errText(err), "error");
      draw(true);
      return false;
    }
  }

  async function poll() {
    clearTimeout(timer);
    try {
      const v = await get(LINK);
      if (!alive) return;
      view = v;
      draw();
      await refreshRoom();
    } catch (err) {
      if (alive && !view) clear(top, h("p", { class: "note warn" }, errText(err)));
    }
    if (alive) timer = setTimeout(poll, POLL_MS);
  }

  async function refreshRoom() {
    const found = await loadRoom(view.room).catch(() => null);
    if (!alive || !found) return;
    const changed = found !== room;
    room = found;
    if (changed) draw(true);
  }

  // What a click on the plan changes in a label.
  const fromPlan = (change) => (change.mic ? { mic: change.mic, position: "other", place: "" } : change);
  const labelOf = (x) => ({ speaker: x.speaker, position: x.position_id ?? x.position, place: x.place, dba: x.dba, fir: x.fir, mic: x.mic });
  const saveNext = (change) => send(() => put(`${LINK}/next`, { ...labelOf(view.next), ...fromPlan(change) }));

  function part(name, host, key, make, force) {
    const k = JSON.stringify(key);
    if (!force && drawn[name] === k) return;
    const focus = host.contains(document.activeElement) ? document.activeElement.id : "";
    drawn[name] = k;
    clear(host, make());
    if (focus) document.getElementById(focus)?.focus({ preventScroll: true });
  }

  const notes = (items) => items.map((n) => h("p", { class: `note small ${n.level === "bad" ? "bad" : n.level === "warn" ? "warn" : n.level === "good" ? "good" : ""}` }, n.text));

  function draw(force = false) {
    if (!view) return;
    part("top", top, [view.enabled, view.url, view.state, view.error], drawTop, force);
    part("next", next, [view.enabled, view.state, view.next, view.now, view.speakers, view.positions, view.setup, view.hydra_setup, view.settings, view.room, !!room?.plan], drawNext, force);
    if (view.enabled && room) nextMap.draw(room, view.next);
    part("guide", guide, [view.enabled, view.guide], drawGuide, force);
    part("align", align, [view.enabled, view.state, sums().map((x) => [x.uuid, x.title, x.align]), view.align_last, aligned], drawAlign, force);
    part("head", listHead, [view.enabled, view.state, view.sweeps.length, view.removed], drawHead, force);
    drawList(force);
    part("plan", planBox, [view.room, !!room?.plan, room?.plan?.name], drawPlan, force);
  }

  // ------------------------------------------------------------------ the floor plan itself

  function drawPlan() {
    if (!room) return null;
    const file = h("input", {
      type: "file",
      id: "rl-plan-file",
      accept: ".json,application/json",
      onchange: async (e) => {
        const chosen = e.target.files[0];
        if (!chosen) return;
        try {
          await put("/api/room-plan", JSON.parse(await chosen.text()));
          toast("Floor plan saved.");
          forgetRoom();
          await poll();
        } catch (err) {
          toast(err instanceof SyntaxError ? "This is not a floor plan file." : errText(err), "error");
        }
      },
    });
    const have = !!room.plan;
    return h(
      "details",
      { class: "as-section", id: "rl-planbox", open: !have },
      h("summary", {}, have ? `Floor plan: ${room.plan.name || "loaded"}` : "Add your floor plan"),
      h("p", { class: "muted small" }, "With a floor plan you can say where the microphone was and what you measured by clicking on it. Load a floor plan file (JSON); it is included in Hydra’s backups."),
      h("label", { class: "field" }, h("span", { class: "field-label" }, have ? "Replace the plan" : "Floor plan file"), file),
      have
        ? h("div", { class: "btnrow" }, h("button", { class: "btn", type: "button", id: "rl-plan-remove", onclick: async () => { if (!window.confirm("Remove the floor plan? Labels on sweeps stay.")) return; try { await del("/api/room-plan"); forgetRoom(); await poll(); } catch (err) { toast(errText(err), "error"); } } }, "Remove the plan"))
        : null
    );
  }

  // ------------------------------------------------------------------ on, off and the address

  async function checkRewUrl(raw, { quietOk = false } = {}) {
    const addr = (raw || "").trim();
    const mySeq = ++checkSeq;
    if (!addr) {
      clear(checkNote);
      return;
    }
    clear(checkNote, h("p", { class: "note small" }, `Checking REW at ${addr}\u2026`));
    try {
      const res = await post(`${LINK}/check`, { url: addr });
      if (!alive || mySeq !== checkSeq) return;
      if (res.ok) {
        clear(checkNote, h("p", { class: "note small good" }, res.message || `Connected to REW at ${res.url || addr}.`));
        if (!quietOk) toast(res.message || "Connected to REW.", "ok");
      } else {
        const msg = res.error || `No REW server responded at ${res.url || addr}.`;
        clear(checkNote, h("p", { class: "note small bad" }, msg));
        toast(msg, "error");
      }
    } catch (err) {
      if (!alive || mySeq !== checkSeq) return;
      const msg = errText(err);
      clear(checkNote, h("p", { class: "note small bad" }, `Could not check REW: ${msg}`));
      toast(`Could not check REW: ${msg}`, "error");
    }
  }

  function drawTop() {
    const url = h("input", { type: "text", id: "rl-url", value: view.url || loadRewUrl(), placeholder: "e.g. 192.168.1.50", "aria-label": "Address of the PC that runs REW" });
    const testBtn = h("button", { class: "btn", type: "button", id: "rl-test", onclick: () => checkRewUrl(url.value) }, "Test REW");
    const box = h("input", {
      type: "checkbox",
      id: "rl-on",
      checked: view.enabled,
      onchange: (e) => {
        const addr = url.value.trim();
        saveRewUrl(addr);
        send(() => put(LINK, { enabled: e.target.checked, url: addr }));
        if (e.target.checked && addr) checkRewUrl(addr, { quietOk: true });
      },
    });
    const status = { off: "Off. Hydra leaves REW alone.", connecting: "Connecting\u2026", connected: "Connected to REW.", lost: view.error }[view.state];
    url.onchange = () => {
      const addr = url.value.trim();
      saveRewUrl(addr);
      if (view.enabled || view.url) send(() => put(LINK, { url: addr }));
      if (addr) checkRewUrl(addr, { quietOk: true });
      else clear(checkNote);
    };
    return h(
      "section",
      { class: "as-section" },
      h(
        "div",
        { class: "fields" },
        h("label", { class: "field" }, h("span", { class: "field-label" }, "Follow REW"), h("span", { class: "switch" }, box, h("span", { class: "slider" })), h("small", { class: "muted" }, "Switch it off when you use REW for something else.")),
        h("div", { class: "field" }, h("label", { class: "field-label", for: "rl-url" }, "Address of the REW PC"), h("div", { class: "buttons", style: "margin-top:0" }, url, testBtn))
      ),
      checkNote,
      h("p", { class: `note small ${view.state === "connected" ? "good" : view.state === "lost" ? "warn" : ""}`, id: "rl-status", role: "status" }, status),
      view.state === "lost" || view.state === "off"
        ? h("details", { id: "rl-help" }, h("summary", {}, "How to open REW for Hydra"), h("p", {}, "Close REW, then start it on its PC like this, so that other devices on your network can reach it:"), h("pre", { class: "code" }, "\"C:\\Program Files\\REW\\roomeqwizard.exe\" -api -host \"0.0.0.0\""), h("p", { class: "muted small" }, "REW\u2019s API has no password. In the Windows firewall, allow port 4735 for this box only."))
        : null
    );
  }

  // ------------------------------------------------------------------ the next sweep

  function select(id, label, options, value, empty, onchange) {
    return h("select", { id, "aria-label": label, onchange: (e) => onchange(e.target.value) }, h("option", { value: "", selected: !value }, empty), options.map((o) => h("option", { value: o.id, selected: o.id === value }, o.name)));
  }
  function check(id, label, value, onchange) {
    const box = h("input", { type: "checkbox", id, checked: value === true, onchange: (e) => onchange(e.target.checked) });
    box.indeterminate = value === null || value === undefined;
    return h("label", { class: "rl-check" }, box, ` ${label}`, box.indeterminate ? h("span", { class: "muted small" }, " (not known)") : null);
  }

  function drawNext() {
    if (!view.enabled) return null;
    const n = view.next;
    const save = (change) => send(() => put(`${LINK}/next`, { ...labelOf(n), ...change }));
    const dba = n.dba ?? view.now.dba;
    const fir = n.fir ?? view.now.fir;
    const s = view.settings;
    const facts = [s.timing && `timing ${s.timing}`, s.sweep?.startFrequency !== undefined && `${s.sweep.startFrequency} to ${s.sweep.endFrequency} Hz, ${s.sweep.length}`, s.level?.value !== undefined && `${s.level.value} ${s.level.unit}`].filter(Boolean).join(", ");
    const fine = view.state === "connected" && !view.setup.some((x) => x.level !== "info");
    return h(
      "section",
      { class: "as-section", id: "rl-nextbox" },
      h("h3", {}, "Before you press Start in REW"),
      h("p", { class: "muted small" }, "REW does not know which speaker you measure or where the microphone is. Choose it here and the next sweep gets this label. The speaker clears after each sweep, so an old choice is never used twice."),
      h(
        "div",
        { class: "fields" },
        h("label", { class: "field" }, h("span", { class: "field-label" }, "Speaker"), select("rl-next-speaker", "Speaker of the next sweep", view.speakers, n.speaker, "Not chosen", (v) => save({ speaker: v }))),
        h("label", { class: "field" }, h("span", { class: "field-label" }, "Microphone"), select("rl-next-position", "Microphone position of the next sweep", view.positions, n.position_id, "Not chosen", (v) => save({ position: v, place: "", mic: null }))),
        n.position === "other" ? h("label", { class: "field" }, h("span", { class: "field-label" }, "Where"), h("input", { type: "text", id: "rl-next-place", maxlength: 60, value: n.place, placeholder: "e.g. rear sofa, left", onchange: (e) => save({ place: e.target.value }) })) : null
      ),
      room?.plan ? nextMap.el : null,
      h("div", { class: "rl-checks" }, view.has_dba ? check("rl-next-dba", "DBA on", dba, (v) => save({ dba: v })) : null, check("rl-next-fir", "FIR / Room EQ on", fir, (v) => save({ fir: v })), h("span", { class: "muted small" }, "These start as Hydra is set now.")),
      view.state === "connected"
        ? h("div", { id: "rl-setup" }, h("h4", {}, "REW\u2019s settings"), facts ? h("p", { class: "muted small", id: "rl-facts" }, facts) : null, fine ? h("p", { class: "note small good" }, n.speaker ? "REW is set up well for this sweep." : "REW\u2019s settings look good. Choose a speaker to check the range too.") : null, notes(view.setup))
        : null,
      view.hydra_setup.length ? h("div", { id: "rl-hydra" }, h("h4", {}, "Hydra\u2019s settings"), h("p", { class: "muted small" }, "These count when the sweep plays through Hydra."), notes(view.hydra_setup)) : null
    );
  }

  // ------------------------------------------------------------------ one sweep after the other

  function drawGuide() {
    const g = view.guide;
    if (!view.enabled || !g) return null;
    const step = (path, body) => send(() => post(`${LINK}/guide/${path}`, body));
    const btn = (id, text, fn, kind = "") => h("button", { class: `btn ${kind}`, type: "button", id, disabled: g.active?.busy, onclick: (e) => { e.target.disabled = true; fn(); } }, text);
    const note = g.note ? h("p", { class: "note small", id: "rl-guide-note", role: "status" }, g.note) : null;
    if (!g.active) {
      const mute = h("input", { type: "checkbox", id: "rl-guide-mute", checked: g.can_mute, disabled: !g.can_mute });
      return h(
        "details",
        { class: "as-section", id: "rl-guidebox", open: !!g.note },
        h("summary", {}, "A list of sweeps, one after the other"),
        h("p", { class: "muted small" }, "Hydra says which sweep is next, labels it and mutes what must be silent. You press Start in REW each time. At the end everything plays as before. If REW plays through the receiver, switch the line input on first."),
        note,
        h("label", { class: "rl-check" }, mute, g.can_mute ? " Mute the other outputs for me" : " Hydra cannot mute single speakers here. Switch their amplifiers off yourself."),
        g.sets.map((s) => h("div", { class: "rl-set" }, h("strong", {}, s.name), h("p", { class: "muted small" }, `${s.text} ${s.steps.join(", ")}.`), btn(`rl-guide-${s.id}`, "Start this list", () => step("start", { set: s.id, mute: mute.checked }), "btn-primary")))
      );
    }
    const a = g.active;
    const now = a.steps[a.i];
    return h(
      "section",
      { class: "as-section", id: "rl-guidebox" },
      h("h3", {}, a.name),
      h("ol", { class: "rl-steps" }, a.steps.map((s, i) => h("li", { class: i === a.i ? "now" : "", "aria-current": i === a.i ? "step" : null }, `${s.taken ? "\u2713 " : ""}${s.name}`))),
      h("p", { class: `note ${a.busy ? "" : "good"}`, id: "rl-guide-now", role: "status" }, a.busy ? "Muting\u2026 wait a moment." : [h("strong", {}, now?.name || ""), ": press Start in REW."]),
      a.mute ? h("p", { class: "muted small" }, a.muted.length ? `Muted by Hydra until the list ends: ${a.muted.join(", ")}.` : "Nothing is muted for this one.") : now?.silent.length ? h("p", { class: "note small warn" }, `Switch off yourself: ${now.silent.join(", ")}.`) : null,
      note,
      h("div", { class: "btnrow" }, btn("rl-guide-again", "Do the last one again", () => step("again")), btn("rl-guide-skip", "Skip this one", () => step("skip")), btn("rl-guide-stop", "Stop", () => step("stop")))
    );
  }

  // ------------------------------------------------------------------ REW's Alignment Tool

  const sums = () => (view?.sweeps || []).filter((s) => s.align && s.in_rew);

  async function lookAt(uuid, change = {}) {
    const was = aligned?.uuid === uuid ? aligned : { uuid, outputs: [], side: "both", profiles: true };
    aligned = { ...was, ...change, busy: true, error: "" };
    draw();
    try {
      const { apply, sure, ...rest } = aligned;
      const result = await post(`${LINK}/align`, { uuid, outputs: rest.outputs, side: rest.side, profiles: rest.profiles, apply: !!change.apply, sure: !!change.sure });
      aligned = { uuid, side: rest.side, profiles: rest.profiles, outputs: result.ids, result, busy: false, error: "" };
      if (change.apply) toast("Applied.");
    } catch (err) {
      aligned = { uuid, outputs: aligned.outputs, side: aligned.side, profiles: aligned.profiles, result: change.apply ? was.result : null, busy: false, error: errText(err) };
    }
    if (alive) await poll();
  }

  function drawAlign() {
    if (!view.enabled) return null;
    const list = sums();
    const undo = view.align_last?.can_undo
      ? h("p", { class: "small" }, `Applied last: ${view.align_last.lines.join("; ")}. `, h("button", { class: "linklike", type: "button", id: "rl-align-undo", onclick: async () => { try { await post(`${LINK}/align/undo`, {}); aligned = null; toast("The delays are as before."); } catch (err) { toast(errText(err), "error"); } await poll(); } }, "Undo"))
      : null;
    return h(
      "details",
      { class: "as-section", id: "rl-alignbox", open: list.length > 0 || !!undo },
      h("summary", {}, "Take over a delay from REW\u2019s Alignment Tool"),
      h("p", { class: "muted small" }, "In REW: open the Alignment Tool, choose the speaker that stays as A and the one to shift as B, find the best delay, then press Aligned sum. The sum appears here. Hydra works the delay out again from the sum itself and only goes on when both agree."),
      list.length ? h("div", { class: "rl-sums" }, list.map(sumRow)) : h("p", { class: "muted", id: "rl-align-empty" }, "REW has no aligned sum open."),
      undo
    );
  }

  function sumRow(s) {
    const a = s.align;
    const mine = aligned?.uuid === s.uuid ? aligned : null;
    const say = (ms, inv) => `${ms === 0 ? "no delay" : `${Math.abs(ms).toFixed(2)} ms ${ms > 0 ? "later" : "earlier"}`}${inv ? ", inverted" : ""}`;
    const body = [];
    if (mine?.busy) body.push(h("p", { class: "note small", role: "status" }, "Checking REW\u2019s sum\u2026"));
    if (mine?.error) body.push(h("p", { class: "note small bad", id: "rl-align-error", role: "alert" }, mine.error));
    if (mine?.result && !mine.busy) {
      const res = mine.result;
      body.push(h("p", { class: "note small good", id: "rl-align-proven" }, `Checked with the sum: B plays ${say(res.found.delay_ms, res.found.inverted)}.`));
      if (res.outputs.length) {
        body.push(
          h("fieldset", { class: "rl-checks" }, h("legend", { class: "small" }, "Which outputs played in B?"), res.outputs.map((o) => h("label", { class: "rl-check" }, h("input", { type: "checkbox", "data-out": o.id, checked: mine.outputs.includes(o.id), onchange: (e) => lookAt(s.uuid, { outputs: e.target.checked ? [...mine.outputs, o.id] : mine.outputs.filter((x) => x !== o.id) }) }), ` ${o.name}`))),
          h("div", { class: "rl-checks" }, h("label", {}, "Shift ", h("select", { id: "rl-align-side", "aria-label": "Which side to shift", onchange: (e) => lookAt(s.uuid, { side: e.target.value }) }, [["both", "left and right"], ["left", "left only"], ["right", "right only"]].map(([v, t]) => h("option", { value: v, selected: v === mine.side }, t)))), res.other_profiles.length ? h("label", { class: "rl-check" }, h("input", { type: "checkbox", id: "rl-align-profiles", checked: mine.profiles, onchange: (e) => lookAt(s.uuid, { profiles: e.target.checked }) }), ` Also in ${res.other_profiles.join(", ")}`) : null)
        );
      }
      if (res.problem && !res.applied) body.push(h("p", { class: "note small warn", id: "rl-align-problem" }, res.problem));
      if (res.lines.length) body.push(h("ul", { class: "small", id: "rl-align-lines" }, res.lines.map((x) => h("li", {}, x))));
      body.push(res.remarks.map((x) => h("p", { class: "muted small" }, x)));
      if (res.applied) body.push(h("p", { class: "note small good", id: "rl-align-done" }, "Applied. Now sweep both together in REW to check it."));
      else if (!res.problem && res.lines.length) {
        body.push(h("button", { class: "btn btn-primary", type: "button", id: "rl-align-apply", onclick: () => { if (res.known || window.confirm("Hydra did not see these sweeps being made. Are all delays and polarities still the same as during the sweeps?")) lookAt(s.uuid, { apply: true, sure: !res.known }); } }, "Apply"));
      }
    }
    return h("div", { class: "rl-sum", dataset: { sum: s.uuid } }, h("strong", {}, s.title), h("p", { class: "small" }, `A: ${a.a}. B: ${a.b}, ${say(a.delay_ms, a.inverted)}.`), mine?.result || mine?.busy ? null : h("button", { class: "btn", type: "button", dataset: { check: "" }, onclick: () => lookAt(s.uuid) }, "Check it"), body);
  }

  // ------------------------------------------------------------------ the list

  function drawHead() {
    if (!view.enabled && !view.sweeps.length) return null;
    return [
      h("h3", {}, `Sweeps (${view.sweeps.length})`),
      view.sweeps.length ? h("p", { class: "muted small" }, "Newest first. Say what each sweep is: Hydra then keeps a copy, so you can use it later without REW, and the wizards choose the right one by themselves. ", ["dba_wizard", "sub_tuning", "room_eq_wizard"].filter(featureAvailable).map((f, i) => [i ? ", " : "", h("a", { href: `#/calibrate/${{ dba_wizard: "dba", sub_tuning: "sub-tuning", room_eq_wizard: "room-eq" }[f]}` }, { dba_wizard: "DBA Wizard", sub_tuning: "Subwoofer Tuning", room_eq_wizard: "Room EQ Wizard" }[f])]), ".") : h("p", { class: "muted", id: "rl-empty" }, view.state === "connected" ? "REW has no measurements open. Make a sweep and it appears here." : "No sweeps yet."),
      view.removed ? h("p", { class: "small" }, `${view.removed} deleted from this list. `, h("button", { class: "linklike", type: "button", id: "rl-restore", onclick: () => send(() => post(`${LINK}/removed/restore`)) }, "Show those that REW still has")) : null,
    ];
  }

  function drawList(force) {
    const ids = new Set(view.sweeps.map((s) => s.uuid));
    if (known) for (const s of view.sweeps) if (s.new && !known.has(s.uuid)) toast(`New sweep from REW: ${s.title}`);
    known = ids;
    for (const [id, c] of cards) if (!ids.has(id)) { c.el.remove(); cards.delete(id); }
    const lists = JSON.stringify([view.speakers, view.positions, view.has_dba, view.room, !!room?.plan]);
    view.sweeps.forEach((s, i) => {
      const key = lists + openMaps.has(s.uuid) + JSON.stringify(s) + JSON.stringify(compared.get(s.uuid) || "") + (s.stored ? view.sweeps.filter((x) => x.stored).length : "");
      let c = cards.get(s.uuid);
      if (!c || c.key !== key || force) {
        const focus = c?.el.contains(document.activeElement) ? document.activeElement.dataset.k : "";
        const fresh = card(s);
        if (c) c.el.replaceWith(fresh);
        c = { el: fresh, key };
        cards.set(s.uuid, c);
        if (focus) fresh.querySelector(`[data-k="${focus}"]`)?.focus({ preventScroll: true });
      }
      if (list.children[i] !== c.el) list.insertBefore(c.el, list.children[i] || null);
      if (openMaps.has(s.uuid) && room) pickers.get(s.uuid)?.draw(room, s);
    });
  }

  function card(s) {
    const path = `${LINK}/sweeps/${encodeURIComponent(s.uuid)}`;
    const now = labelOf(s);
    const save = (change) => send(() => put(path, { ...now, ...change }));
    const id = `rl-${s.uuid}`;
    const mark = (node, k) => ((node.matches("input,select") ? node : node.querySelector("input")).dataset.k = k, node);
    const hint = s.suggest;
    const hintName = view.speakers.find((x) => x.id === hint.speaker)?.name;
    const facts = [s.start_hz !== null && s.end_hz !== null && s.timing !== null ? `${Math.round(s.start_hz)} to ${Math.round(s.end_hz)} Hz` : "", s.snr_db !== null ? `${Math.round(s.snr_db)} dB signal to noise` : "", s.timing ? s.timing.toLowerCase() : ""].filter(Boolean).join(", ");
    return h(
      "article",
      { class: `rl-card${s.new ? " rl-new" : ""}`, dataset: { sweep: s.uuid } },
      h("div", { class: "rl-title" }, h("strong", {}, s.title || "Without a name"), s.new ? h("span", { class: "pill" }, "New") : null, s.stored ? h("span", { class: "pill rl-kept" }, "Kept on Hydra") : null, s.in_rew ? h("span", { class: "pill rl-open" }, "Open in REW") : null, h("span", { class: "spacer" }), h("button", { class: "btn", type: "button", dataset: { k: "remove" }, "aria-label": `Delete ${s.title} from Hydra`, title: "Deletes Hydra’s copy and takes it off this list. REW keeps its own.", onclick: () => (!s.stored || window.confirm(`Delete “${s.title}” from Hydra? REW and its files are not touched.`)) && send(() => del(path)) }, "Delete")),
      h("div", { class: "muted small" }, [s.date, s.file ? `file ${s.file}` : "not saved in a file yet", facts].filter(Boolean).join(" \u00b7 ")),
      h(
        "div",
        { class: "fields" },
        h("label", { class: "field" }, h("span", { class: "field-label" }, "Speaker"), mark(select(`${id}-s`, `Speaker of ${s.title}`, view.speakers, s.speaker, "Not chosen", (v) => save({ speaker: v })), "speaker")),
        h("label", { class: "field" }, h("span", { class: "field-label" }, "Microphone"), mark(select(`${id}-p`, `Microphone position of ${s.title}`, view.positions, s.position_id, "Not chosen", (v) => save({ position: v, place: "", mic: null })), "position")),
        s.position === "other" ? h("label", { class: "field" }, h("span", { class: "field-label" }, "Where"), mark(h("input", { type: "text", maxlength: 60, value: s.place, placeholder: "e.g. rear sofa, left", onchange: (e) => save({ place: e.target.value }) }), "place")) : null
      ),
      h("div", { class: "rl-checks" }, view.has_dba ? mark(check(`${id}-d`, "DBA was on", s.dba, (v) => save({ dba: v })), "dba") : null, mark(check(`${id}-f`, "FIR / Room EQ was on", s.fir, (v) => save({ fir: v })), "fir")),
      hintName && !s.speaker
        ? h("p", { class: "small" }, "Its name sounds like: ", h("strong", {}, [hintName, hint.dba === null ? "" : `DBA ${hint.dba ? "on" : "off"}`].filter(Boolean).join(", ")), ". ", h("button", { class: "linklike", type: "button", dataset: { k: "hint" }, onclick: () => save({ speaker: hint.speaker, ...(hint.position && !s.position ? { position: hint.position } : {}), dba: hint.dba ?? s.dba, fir: hint.fir ?? s.fir }) }, "Use that"))
        : null,
      room?.plan ? planOf(s, mark) : null,
      s.hydra ? h("p", { class: "muted small" }, `Hydra when it arrived: ${s.hydra}.`) : null,
      notes(s.notes),
      s.stored ? compareWith(s) : null,
      s.store_problem ? h("p", { class: "note small warn" }, `Not kept on Hydra: ${s.store_problem}`) : null
    );
  }

  function compareWith(s) {
    const others = view.sweeps.filter((x) => x.stored && x.uuid !== s.uuid);
    if (!others.length) return null;
    const pick = select(`rl-${s.uuid}-c`, `Compare ${s.title} with`, others.map((x) => ({ id: x.uuid, name: x.title })), compared.get(s.uuid)?.with || "", "Compare with\u2026", async (v) => {
      if (!v) compared.delete(s.uuid);
      else {
        try {
          const r = await get(`${LINK}/compare?earlier=${encodeURIComponent(v)}&later=${encodeURIComponent(s.uuid)}`);
          compared.set(s.uuid, { with: v, text: r.same ? `${Math.abs(r.ms).toFixed(2)} ms ${r.ms > 0 ? "later" : "earlier"}, ${Math.abs(r.db).toFixed(1)} dB ${r.db > 0 ? "louder" : "quieter"}, the curve differs by ${r.shape_db.toFixed(1)} dB${r.inverted ? ", inverted" : ""}.` : "They have too little in common to compare." });
        } catch (err) {
          compared.set(s.uuid, { with: v, text: errText(err) });
        }
      }
      draw();
    });
    pick.dataset.k = "compare";
    const c = compared.get(s.uuid);
    return h("div", { class: "rl-checks" }, pick, c ? h("span", { class: "small", "data-compared": "" }, c.text) : null);
  }

  function planOf(s, mark) {
    const open = openMaps.has(s.uuid);
    const button = h("button", { class: "linklike", type: "button", "aria-expanded": String(open), onclick: () => { if (open) openMaps.delete(s.uuid); else openMaps.add(s.uuid); draw(); } }, open ? "Hide the floor plan" : "Show on floor plan");
    button.dataset.k = "plan";
    if (open && !pickers.has(s.uuid)) {
      pickers.set(s.uuid, roomPicker({ id: `rl-${s.uuid}-map`, onChange: (change) => { const row = view.sweeps.find((x) => x.uuid === s.uuid); if (row) send(() => put(`${LINK}/sweeps/${encodeURIComponent(s.uuid)}`, { ...labelOf(row), ...fromPlan(change) })); } }));
    }
    return h("div", { class: "rm-wrap" }, h("div", {}, button, s.distance ? h("span", { class: "muted small" }, ` Microphone to speaker: about ${s.distance}.`) : null), open ? pickers.get(s.uuid).el : null);
  }

  poll();
  return () => {
    alive = false;
    clearTimeout(timer);
  };
}
