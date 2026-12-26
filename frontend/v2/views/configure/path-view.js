// Configure -> Audio Path -> "What plays": the real settings as a picture, from each input to each
// speaker. Clicking a part lights its path, shows what it does, and opens its controls underneath.
// The controls are the ones from Output & DSP and Sources: same draft, checks and Apply bar.

import { errText } from "../../core/actions.js";
import { get, post } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";
import { featureAvailable, state, subscribe, refreshConfig } from "../../core/store.js";
import { lineInputControls, pollLineInput } from "./line-input.js";
import { mountMultichannel } from "./multichannel.js";

const MC_PATH = "multichannel";
const SVG = "http://www.w3.org/2000/svg";
const STATE = { plays: "", muted: "Muted", protected: "Protected", off: "Silent" };

// Kept while moving between pages.
const shown = { profile: "", source: "", pick: "" };

export function mountPath(host, { openCables, ready }) {
  let view = null; // what is drawn: the saved settings, a draft, or a preview
  let saved = null; // the saved settings, to mark what a draft changes
  let draftProblems = [];
  let error = "";
  let alive = true;
  let seq = 0;
  let lastKey = "";
  shown.source = ""; // start with what plays now
  // Two halves: the picture is redrawn freely, the controls below keep their elements (and focus).
  const upper = h("div", { class: "as-page" });
  const controls = h("section", { class: "as-section ap-controls", id: "ap-controls", hidden: true });
  clear(host, upper, controls);
  let controlsKey = "";
  let renderControls = () => {};
  let linePoll = 0;

  const draft = () => state.pending.get(MC_PATH)?.value || null;
  const previewing = () => Boolean(view?.profiles.enabled && view.profiles.shown !== view.profiles.active);

  async function load() {
    const mine = ++seq;
    try {
      await ready(); // a wiring list that was just chosen
      const query = shown.profile ? `?profile=${encodeURIComponent(shown.profile)}` : "";
      const res = await get(`/api/v2/audio-path${query}`);
      let next = res;
      let problems = [];
      const d = draft();
      if (d && res.profiles.shown === res.profiles.active) {
        const r = await post("/api/v2/audio-path/draft", d);
        if (r.outputs) next = r;
        else problems = r.problems || [];
      }
      if (!alive || mine !== seq) return;
      view = next;
      saved = res;
      draftProblems = problems;
      error = "";
    } catch (err) {
      if (!alive || mine !== seq) return;
      if (shown.profile) {
        shown.profile = ""; // the profile may have been removed
        return load();
      }
      error = errText(err);
    }
    draw();
  }

  /** The input whose path is drawn: the one chosen here, the one playing, or the one that would play. */
  function source() {
    const ids = view.sources.map((s) => s.id);
    if (ids.includes(shown.source)) return shown.source;
    const now = playing();
    return !previewing() && ids.includes(now) ? now : view.source;
  }
  function playing() {
    const s = state.status?.stream;
    if (!s?.active_source || (s.state !== "playing" && s.state !== "paused")) return "";
    return s.active_source === "usb_input" ? "input_b" : "input_a";
  }

  const changed = (o) => {
    if (view === saved) return false;
    const was = saved.outputs.find((x) => x.id === o.id);
    return JSON.stringify(was) !== JSON.stringify(o);
  };
  const cables = (o) => {
    const list = (n) => `${n.length === 1 ? "Cable" : "Cables"} ${n.join(", ")}`;
    if (!o.cables.length) return "";
    return list(o.cables) + (o.cables_after.length ? `, then ${o.cables_after.join(", ")}` : "");
  };

  function draw() {
    if (error) return closeControls(), clear(upper, h("p", { class: "note warn", id: "ap-error" }, `Could not read the audio path: ${error}`));
    if (!view) return clear(upper, h("p", { class: "muted" }, "Loading\u2026"));
    const src = source();
    const ids = [...view.outputs.map((o) => o.id), ...view.sources.map((s) => s.id)];
    if (!ids.includes(shown.pick)) shown.pick = view.outputs[0]?.id || "";
    const focus = host.contains(document.activeElement) ? document.activeElement.dataset.key : "";
    clear(upper, profileBar(), notes(), warnings("bad"), picture(src), h("div", { class: "as-main" }, detail(src), problems()));
    wires(src);
    drawControls();
    if (focus) host.querySelector(`[data-key="${CSS.escape(focus)}"]`)?.focus({ preventScroll: true });
  }

  // ------------------------------------------------------------------ the controls of the chosen part

  function closeControls() {
    clearInterval(linePoll);
    controlsKey = "";
    renderControls = () => {};
    controls.hidden = true;
    clear(controls);
  }

  /** What can be changed here for the chosen part. A preview and the rear sub change nothing here. */
  function wanted() {
    if (previewing() || state.config?.system?.node_role === "slave_dba" || !featureAvailable("output_dsp")) return "";
    // Without Multichannel there is no routing to set: only the line input has a control then.
    if (view.sources.some((s) => s.id === shown.pick)) return view.multichannel || shown.pick === "input_b" ? `input:${shown.pick}` : "";
    const o = view.outputs.find((x) => x.id === shown.pick);
    return o && o.kind !== "dba" ? `output:${o.id}` : "";
  }

  function drawControls() {
    const key = wanted();
    if (!key) return closeControls();
    if (key === controlsKey) {
      // While one of these controls is in use, it redraws itself.
      if (!controls.contains(document.activeElement)) renderControls();
      return;
    }
    closeControls();
    controlsKey = key;
    const [kind, id] = key.split(":");
    const part = h("div", { class: "ap-part" });
    const title = h("h3", { id: "ap-controls-title" });
    let extra = null;
    if (kind === "input" && id === "input_b") {
      extra = [lineInputControls(), h("p", { class: "muted small" }, "The line input switches at once, without Apply.")];
      pollLineInput();
      linePoll = setInterval(pollLineInput, 4000);
    }
    const render = mountMultichannel(part, { only: kind === "input" ? "routing" : id });
    renderControls = () => {
      const item = kind === "input" ? view.sources.find((x) => x.id === id) : view.outputs.find((x) => x.id === id);
      title.textContent = `Change ${item?.name || id}`;
      render();
    };
    controls.hidden = false;
    clear(controls, title, extra, part, kind === "output" ? h("p", { class: "muted small" }, "Changes wait for Apply at the bottom of the page.") : null);
    renderControls();
  }

  // ------------------------------------------------------------------ above the picture

  function profileBar() {
    const p = view.profiles;
    if (!p.enabled) return null;
    const name = (id) => p.list.find((x) => x.id === id)?.name || id;
    const preview = previewing();
    const pending = Boolean(draft());
    return h(
      "div",
      { class: "ap-profiles" },
      h(
        "div",
        { class: "as-picker" },
        h("span", { class: "muted small" }, "Show the profile"),
        h(
          "div",
          { class: "as-seg", role: "group", "aria-label": "Show the profile" },
          p.list.map((x) =>
            h("button", { type: "button", "aria-pressed": String(x.id === p.shown), dataset: { key: `profile:${x.id}`, profile: x.id }, onclick: () => ((shown.profile = x.id === p.active ? "" : x.id), (shown.source = ""), load()) }, x.name, x.id === p.active ? h("small", {}, " in use") : null)
          )
        )
      ),
      preview
        ? h(
            "div",
            { class: "note warn ap-preview", id: "ap-preview", role: "status" },
            h("span", {}, h("strong", {}, `Preview: ${name(p.shown)}. `), `${name(p.active)} is in use. Looking changes nothing.`, p.note ? ` ${p.note}` : ""),
            h("button", { class: "btn", type: "button", id: "ap-switch", dataset: { key: "switch" }, disabled: pending, title: pending ? "Apply or revert your changes first." : null, onclick: () => activate(p.shown) }, "Switch to this profile")
          )
        : null
    );
  }

  async function activate(id) {
    try {
      const res = await post("/api/v2/profiles/activate", { id });
      if (state.status) state.status.dsp_profile = res.status;
      shown.profile = "";
      shown.source = "";
      await refreshConfig(); // redraws through the "config" event
      for (const w of res.status?.warnings || []) toast(w, "warn");
    } catch (err) {
      toast(`Profile: ${errText(err)}`, "error");
    }
  }

  function notes() {
    const d = draft();
    if (!d) return null;
    if (previewing()) return h("p", { class: "note small" }, "Your changes that are not applied yet belong to the profile in use, so they are not in this preview.");
    if (draftProblems.length) return h("div", { class: "note warn", id: "ap-draft" }, "The picture shows the saved settings. Your changes cannot be drawn yet:", h("ul", {}, draftProblems.map((x) => h("li", {}, x))));
    return h("p", { class: "note", id: "ap-draft" }, "Dashed parts have changes that are not applied yet. Press Apply to use them.");
  }

  // ------------------------------------------------------------------ the picture

  function picture(src) {
    const now = playing();
    const arrow = () => h("span", { class: "arrow", "aria-hidden": "true" }, "\u2192");
    const node = (title, sub, cls = "") => h("span", { class: `node ${cls}` }, h("span", { class: "as-node-name" }, title), h("small", {}, sub || "\u00a0"));
    const pick = (id) => () => {
      shown.pick = id;
      draw();
      // On a phone the settings are below the whole list.
      if (!host.querySelector(".ap-wires").offsetWidth) host.querySelector("#ap-detail").scrollIntoView({ block: "start" });
    };
    return h(
      "section",
      { class: "as-section" },
      h(
        "div",
        { class: "ap-picture", id: "ap-picture" },
        h(
          "div",
          { class: "ap-sources" },
          view.sources.map((s) =>
            h(
              "button",
              { type: "button", class: `ap-source node${s.id === src ? " on" : " idle"}${shown.pick === s.id ? " selected" : ""}`, "aria-pressed": String(s.id === src), dataset: { key: `source:${s.id}`, source: s.id }, onclick: () => ((shown.source = s.id), (shown.pick = s.id), draw()) },
              h("span", { class: "as-node-name" }, s.name),
              h("small", {}, s.id === now ? "Playing now" : s.on ? "Ready" : "Off")
            )
          )
        ),
        h("div", { class: "ap-wires", "aria-hidden": "true" }),
        h(
          "div",
          { class: "ap-outputs", id: "ap-outputs" },
          h("div", { class: "ap-heads muted small", "aria-hidden": "true" }, h("span", {}, "Hydra output"), h("span", {}, "Socket and cable"), h("span", {}, "Speaker")),
          view.outputs.map((o) => {
            const path = o.paths[src];
            const cls = `${path.state === "plays" ? "" : ` ap-${path.state}`}${changed(o) ? " ap-changed" : ""}${view.warnings.some((w) => w.level === "bad" && w.output === o.id) ? " ap-wrong" : ""}`;
            return h(
              "button",
              { type: "button", class: `ap-row${cls}`, "aria-pressed": String(shown.pick === o.id), dataset: { key: `output:${o.id}`, output: o.id }, onclick: pick(o.id) },
              node(o.name, o.channels),
              arrow(),
              node(o.jack, cables(o)),
              arrow(),
              node(o.speaker, STATE[path.state] || path.plays, "ap-speaker"),
              changed(o) ? h("span", { class: "ap-badge" }, "Not applied yet") : null
            );
          })
        )
      ),
      h("p", { class: "muted small" }, view.sources.length > 1 ? "Click a speaker to see its settings, or an input to see where it plays." : "Click a speaker to see its settings.")
    );
  }

  /** Lines from the shown input to every output it plays on. */
  function wires(src) {
    const box = host.querySelector(".ap-wires");
    const from = host.querySelector(`[data-source="${src}"]`);
    if (!box || !from) return;
    const area = box.getBoundingClientRect();
    clear(box);
    if (!area.width) return; // one column on a phone: no lines
    const svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("width", area.width);
    svg.setAttribute("height", area.height);
    const mid = (el) => {
      const r = el.getBoundingClientRect();
      return r.top + r.height / 2 - area.top;
    };
    const line = (o) => {
      const row = host.querySelector(`[data-output="${CSS.escape(o.id)}"]`);
      const p = document.createElementNS(SVG, "path");
      const [y1, y2, w] = [mid(from), mid(row), area.width];
      p.setAttribute("d", `M0 ${y1} C${w / 2} ${y1} ${w / 2} ${y2} ${w} ${y2}`);
      const lit = shown.pick === o.id || shown.pick === src;
      p.setAttribute("class", `ap-wire${o.paths[src].state === "plays" ? "" : " ap-wire-off"}${lit ? " lit" : ""}${changed(o) ? " ap-wire-changed" : ""}`);
      return p;
    };
    const drawn = view.outputs.filter((o) => o.paths[src].state !== "off");
    drawn.sort((a, b) => (a.id === shown.pick) - (b.id === shown.pick)); // the chosen one on top
    svg.append(...drawn.map(line));
    box.append(svg);
  }

  // ------------------------------------------------------------------ below the picture

  function row(label, text) {
    return h("div", { class: "as-row" }, h("div", { class: "muted small" }, label), h("div", {}, text));
  }

  function detail(src) {
    const s = view.sources.find((x) => x.id === shown.pick);
    if (s) {
      const list = view.outputs.filter((o) => o.paths[s.id].state === "plays").map((o) => o.name);
      return h(
        "section",
        { class: "as-section ap-detail", id: "ap-detail" },
        h("h3", {}, s.name),
        h("div", { class: "as-card" }, row("What it is", s.detail), row("Plays on", list.join(", ") || "Nothing")),
        h("a", { class: "btn", href: "#/configure/sources" }, "Open in Sources")
      );
    }
    const o = view.outputs.find((x) => x.id === shown.pick);
    if (!o) return null;
    const path = o.paths[src];
    const from = view.sources.find((x) => x.id === src);
    const was = changed(o) ? saved.outputs.find((x) => x.id === o.id)?.paths[src].rows || [] : null;
    const before = (label, text) => {
      const old = was?.find(([l]) => l === label)?.[1];
      return was && old !== text ? h("span", {}, text, " ", h("small", { class: "muted" }, old ? `(now: ${old})` : "(new)")) : text;
    };
    return h(
      "section",
      { class: "as-section ap-detail", id: "ap-detail" },
      h("h3", {}, o.name),
      h("p", { class: "muted small" }, `With ${from.name.toLowerCase()}. ${[o.channels, o.jack, cables(o)].filter(Boolean).join(", ")}.`),
      h("div", { class: "as-card" }, path.rows.map(([label, text]) => row(label, before(label, text)))),
      previewing()
        ? h("p", { class: "muted small", id: "ap-readonly" }, "This is a preview. To change these settings, switch to this profile first.")
        : h("a", { class: "btn", id: "ap-open", href: o.kind === "dba" ? "#/configure/network" : `#/configure/output?focus=bus:${encodeURIComponent(o.id)}` }, o.kind === "dba" ? "Open its settings on Network & DBA" : "Open in Output & DSP")
    );
  }

  const warnings = (level) => view.warnings.filter((w) => w.level === level).map((w) => h("p", { class: `note ${level}`, role: level === "bad" ? "alert" : null, dataset: { warning: w.output || "" } }, w.text));

  function problems() {
    const wiring = state.config ? h("button", { class: "btn", type: "button", dataset: { key: "cables" }, onclick: openCables }, "Cables and ports") : null;
    return h(
      "section",
      { class: "as-section ap-check", id: "ap-check" },
      h("h3", {}, "Check"),
      view.warnings.length
        ? [view.warnings.some((w) => w.level === "bad") ? h("p", { class: "muted small" }, "See the red warning above the picture.") : null, warnings("warn")]
        : h("p", { class: "note good" }, view.outputs.some((o) => o.cables.length) ? "The settings match your wiring list." : "Nothing wrong found in the settings."),
      view.device.panel && !view.device.routing_read
        ? h("p", { class: "muted small", id: "ap-unread" }, `${view.device.name} cannot be read now, so its usual sockets are shown.`)
        : null,
      view.outputs.some((o) => o.cables.length) ? null : h("p", { class: "muted small" }, "Hydra cannot see your cables. To compare them with the settings, choose your wiring list under Cables and ports."),
      wiring
    );
  }

  // ------------------------------------------------------------------ staying up to date

  // Only what changes the picture: this runs once a second.
  const key = () => `${playing()}|${state.status?.dsp_profile?.active_id || ""}`;
  const off = subscribe((kind) => {
    if (kind === "config" || kind === "pending") load();
    else if (kind === "status" && key() !== lastKey) {
      const profile = lastKey.split("|")[1];
      shown.source = "";
      lastKey = key();
      if (profile !== lastKey.split("|")[1]) load(); // switched by the remote or the line input
      else if (view) draw();
    }
  });
  const resize = new ResizeObserver(() => view && !error && wires(source()));
  resize.observe(host);
  lastKey = key();
  draw();
  load();
  return () => {
    alive = false;
    closeControls();
    resize.disconnect();
    off();
  };
}
