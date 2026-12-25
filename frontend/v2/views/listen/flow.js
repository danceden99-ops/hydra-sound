// Listen -> Signal flow (home): Source -> Stream lock -> DSP -> Output, live from /ws/status,
// with a side panel holding the selected block's Basic/Advanced settings.

import { flowOutputLine, setupWarningList } from "../configure/multichannel.js";
import { clear, h } from "../../core/dom.js";
import { canBeBitPerfect, formatLine, sourceName } from "../../core/format.js";
import { bus, featureAvailable, state, subscribe } from "../../core/store.js";
import { loadDevices } from "../../core/audio-info.js";
import { get } from "../../core/api.js";
import { formatDelayOneLiner } from "../../core/budget.js";
import { dbaStatusClass, dbaStatusText, slaveLine } from "../../core/dba-status.js";
import { BLOCKS, blockAvailable } from "../configure/output.js";
import { eqQuickSelect, movieSwitch, profileQuickSelect, releaseLockButton, volumeControl } from "./controls.js";

let selected = null; // no panel until a block is clicked; clicking it again closes it

// Who holds the output, and the rule for a second source ("Stream lock" box and its panel).
const LOCK_POLICY = {
  preempt_paused: { short: "taken over once paused", long: "A new source can take over once the current one is paused." },
  strict: { short: "strict: first keeps it", long: "Strict: the first source keeps the output until it stops." },
  last_wins: { short: "newest source takes over", long: "Last wins: the newest source always takes over." },
};
function lockInfo() {
  const st = state.status;
  const stream = st?.stream || {};
  const rcfg = state.config?.renderers || {};
  const policy = LOCK_POLICY[rcfg.lock_mode] || LOCK_POLICY.preempt_paused;
  const holder = stream.active_source && (stream.state === "playing" || stream.state === "paused") ? sourceName(stream.active_source) : null;
  const usbLock = Boolean(st?.input_priority_locked);
  const remaining = holder && stream.state === "paused" && rcfg.lock_mode !== "strict" ? stream.pause_remaining_seconds : null;
  return { holder, usbLock, policy, remaining, mode: rcfg.lock_mode || "preempt_paused", timeout: rcfg.pause_timeout_seconds };
}

function nodes() {
  const st = state.status;
  const stream = st?.stream || {};
  const cfg = bus();
  const out = [];
  out.push({
    id: "source",
    title: "Source",
    line: stream.active_source ? sourceName(stream.active_source) : "Idle",
    detail: formatLine(stream, "incoming") || (stream.state === "idle" ? "nothing playing" : stream.state),
    cls: stream.active_source ? "on" : "",
  });
  const lk = lockInfo();
  out.push({
    id: "lock",
    title: "Stream lock",
    line: lk.usbLock ? "USB input locked" : lk.holder ? `${lk.holder} holds output` : "Free",
    detail: lk.remaining != null ? `paused \u00b7 releases in ${lk.remaining} s` : lk.policy.short,
    cls: lk.usbLock ? "warn" : lk.holder ? "on" : "",
  });
  const dspOn = st ? st.dsp_active : null;
  if (dspOn === false || dspOn === null) {
    out.push({ id: "bypass", title: "DSP", line: dspOn === null ? "\u2026" : "Bypassed", detail: dspOn === null ? "" : canBeBitPerfect(stream.active_source) ? "bit-perfect" : "no processing", cls: dspOn === false ? "good" : "" });
  } else {
    if (cfg?.device.resample_enabled && blockAvailable("resample")) {
      out.push({ id: "resample", title: "Resample", line: BLOCKS.resample.summary(), detail: cfg.device.resample_algorithm, cls: "dsp" });
    }
    if (st.eq?.enabled && blockAvailable("eq")) {
      out.push({ id: "eq", title: "Room EQ", line: BLOCKS.eq.summary(), detail: "", cls: "dsp" });
    }
    if (blockAvailable("volume")) {
      out.push({ id: "volume", title: "Volume", line: st.volume?.muted ? "MUTED" : `${st.volume?.current_volume ?? "--"}%`, detail: st.volume?.mode || "", cls: "dsp" });
    }
    if (!out.some((n) => n.cls === "dsp")) out.push({ id: "bypass", title: "DSP", line: "Pass-through", detail: "no active blocks", cls: "dsp" });
  }
  const mc = state.config?.multichannel?.enabled ? flowOutputLine(state.config) : null;
  out.push({
    id: "output",
    title: mc ? "Outputs" : "Output",
    line: mc ? mc.line : cfg?.device.device_name || "No device",
    detail: formatLine(stream, "outgoing"),
    cls: stream.state === "playing" ? "on" : "",
  });
  return out;
}

function branch() {
  const st = state.status;
  const cfg = state.config;
  if (!featureAvailable("dba") || !cfg || cfg.system.node_role !== "master" || !cfg.dba.enabled) return null;
  const tx = st?.aes67_tx || {};
  return h(
    "div",
    { class: "branch" },
    h("span", { class: "branch-label" }, "DBA rear branch"),
    h("div", { class: `node ${tx.running ? "on" : tx.error ? "bad" : ""}` }, h("strong", {}, "AES67 transmit"), h("span", {}, tx.running ? "sending" : tx.error ? "error" : "stopped"), h("small", {}, tx.error || "")),
    h("span", { class: "arrow" }, "\u2192"),
    h("div", { class: "node" }, h("strong", {}, "Rear DBA node"), h("span", {}, cfg.dba.paired_slave_hostname || cfg.dba.paired_slave_ip || "not paired"))
  );
}

function sourceChips() {
  const renderers = state.status?.renderers || {};
  const chips = Object.entries(renderers)
    .filter(([, r]) => r.enabled)
    .map(([id, r]) => h("span", { class: `chip chip-${r.status}`, title: r.detail || "" }, r.display_name || sourceName(id), h("small", {}, r.status)));
  return chips.length ? h("div", { class: "chips" }, h("span", { class: "muted small" }, "Enabled sources"), chips) : null;
}

// Master / rear slave only: the PTP + role line from Configure -> Network, under the source chips.
const dbaNode = () => {
  const role = state.config?.system?.node_role;
  return featureAvailable("dba") && (role === "master" || role === "slave_dba");
};

export function mount(el) {
  const vol = volumeControl();
  const eqq = eqQuickSelect();
  const prof = profileQuickSelect();
  const release = releaseLockButton();
  const movies = movieSwitch();
  const flow = h("div", { class: "flow", id: "flow" });
  const delayLine = h("p", { class: "muted small", id: "flow-delay-line", hidden: true, style: "margin:6px 2px 0;" });
  const chips = h("div", { id: "source-chips" });
  const dbaBanner = h("div", { class: "pathsummary", id: "dba-status", hidden: true });
  const mcWarnings = h("div", { id: "mc-setup-warnings" });
  const panel = h("aside", { class: "sidepanel", id: "sidepanel" });
  const controls = h("div", { class: "controls" }, vol?.el, movies.el, prof.el, eqq?.el, release.el);

  clear(
    el,
    h("h2", {}, "Signal Flow"),
    h("div", { class: "flowpage" }, h("div", { class: "flowmain" }, flow, delayLine, mcWarnings, chips, dbaBanner, controls), panel)
  );

  let flowSig = "";
  function renderFlow() {
    const list = nodes();
    const sig = `${list.map((n) => n.id).join(",")}|${selected}`;
    if (sig === flowSig) {
      // Same shape: update text in place so a click is never lost to a re-render.
      for (const n of list) {
        const node = flow.querySelector(`[data-node="${n.id}"]`);
        if (!node) continue;
        node.className = `node ${n.cls}${selected === n.id ? " selected" : ""}`;
        const [, line, detail] = node.children;
        line.textContent = n.line;
        detail.textContent = n.detail;
      }
    } else {
      flowSig = sig;
      const items = [];
      list.forEach((n, i) => {
        if (i) items.push(h("span", { class: "arrow", "aria-hidden": "true" }, "\u2192"));
        items.push(
          h(
            "button",
            { class: `node ${n.cls}${selected === n.id ? " selected" : ""}`, type: "button", dataset: { node: n.id }, onclick: () => select(n.id) },
            h("strong", {}, n.title),
            h("span", {}, n.line),
            h("small", {}, n.detail)
          )
        );
      });
      clear(flow, h("div", { class: "flowrow" }, items), h("div", { class: "branchhost" }));
    }
    const host = flow.querySelector(".branchhost");
    if (host) clear(host, branch());
    clear(chips, sourceChips());
  }

  let dbaStatus = null;
  function paintDba() {
    dbaBanner.hidden = !dbaNode() || !dbaStatus;
    if (dbaBanner.hidden) return;
    dbaBanner.className = `pathsummary ${dbaStatusClass(dbaStatus)}`;
    const sl = slaveLine(dbaStatus);
    clear(
      dbaBanner,
      h("div", {}, dbaStatusText(dbaStatus)),
      sl ? h("div", { id: "dba-slave", class: sl.ok ? "ok" : "warn" }, sl.text) : null,
    );
  }
  let alive = true;
  async function pollDelays() {
    try {
      const r = await get("/api/v2/calibration/delays");
      if (!alive) return;
      const text = formatDelayOneLiner(r?.front, r?.rear);
      delayLine.hidden = !text;
      if (text) {
        clear(delayLine, `Delay \u2014 ${text} \u00b7 `, h("a", { href: "#/maintain/logs" }, "Details"));
      }
    } catch {
      // keep previous line
    }
  }
  async function pollDba() {
    if (!dbaNode()) {
      dbaStatus = null;
      paintDba();
      return;
    }
    try {
      const st = await get("/api/dba/status");
      if (alive) dbaStatus = st;
    } catch {
      return; // keep the last line; the next poll retries
    }
    if (alive) paintDba();
  }

  function renderPanel() {
    const stream = state.status?.stream || {};
    const parts = [];
    if (selected === null) {
      // nothing selected: the flow uses the whole page
    } else if (selected === "source") {
      parts.push(
        h("h3", {}, "Source"),
        h("p", {}, "What is playing, with its artwork and the formats in and out, is on ", h("a", { href: "#/listen/now-playing" }, "Now playing"), "."),
        h("p", {}, "Turn sources on or off, and choose what happens when a second one starts, under ", h("a", { href: "#/configure/sources" }, "Configure \u2192 Sources"), ".")
      );
    } else if (selected === "lock") {
      const lk = lockInfo();
      parts.push(
        h("h3", {}, "Stream lock"),
        h(
          "p",
          {},
          lk.usbLock
            ? "The USB input has priority: every other source is refused until it is released."
            : lk.holder
              ? `${lk.holder} holds the output (${stream.state}).`
              : "No source holds the output; the next one to play gets it."
        ),
        h("p", {}, `Rule for a second source: ${lk.policy.long}`),
        lk.mode === "preempt_paused" && lk.timeout ? h("p", { class: "muted small" }, `A paused source keeps the output for ${lk.timeout} s${lk.remaining != null ? ` (${lk.remaining} s left)` : ""}.`) : null,
        h("p", { class: "muted small" }, "Change the rule under Configure \u2192 Sources.")
      );
    } else if (selected === "output") {
      parts.push(h("h3", {}, "Output"), blockAvailable("device") ? BLOCKS.device.build() : h("p", {}, "Not available in this profile."));
    } else if (selected === "bypass") {
      parts.push(
        h("h3", {}, "DSP bypass"),
        h("p", {}, state.status?.dsp_active ? "DSP is on but no block changes the signal." : "Nothing processes the audio, so lossless sources play bit-perfect. Turning on resampling, Room EQ or software volume inserts DSP."),
        ...["resample", "eq"].filter(blockAvailable).map((id) => BLOCKS[id].build())
      );
    } else if (BLOCKS[selected] && blockAvailable(selected)) {
      parts.push(BLOCKS[selected].build());
    } else {
      parts.push(h("p", {}, "Select a block."));
    }
    panel.hidden = selected === null;
    const openAdv = new Set([...panel.querySelectorAll("details.advanced[open]")].map((d) => d.dataset.block));
    clear(panel, parts);
    for (const id of openAdv) panel.querySelector(`details.advanced[data-block="${id}"]`)?.setAttribute("open", "");
  }

  function select(id) {
    selected = selected === id ? null : id;
    renderFlow();
    renderPanel();
  }

  loadDevices().then(() => renderPanel());
  renderFlow();
  renderPanel();
  vol?.update(state.status);
  release.update(state.status);
  prof.update(state.status);
  movies.update();

  async function pollMcWarnings() {
    if (!state.config?.multichannel?.enabled) return clear(mcWarnings);
    try {
      const r = await get("/api/v2/multichannel");
      if (alive) clear(mcWarnings, setupWarningList(r.warnings));
    } catch {
      // keep the last warnings; the next poll retries
    }
  }

  pollMcWarnings();
  const mcTimer = setInterval(pollMcWarnings, 10000);
  pollDba();
  pollDelays();
  const dbaTimer = setInterval(pollDba, 3000);
  const delayTimer = setInterval(pollDelays, 10000);
  const off = subscribe((kind) => {
    if (kind === "config") {
      pollDba();
      pollDelays();
      pollMcWarnings();
    }
    if (kind === "status") {
      renderFlow();
      vol?.update(state.status);
      eqq?.update(state.status);
      release.update(state.status);
      prof.update(state.status);
      movies.update();
      if (selected === "source" || selected === "lock") renderPanel();
    } else if (kind === "config" || kind === "pending") {
      renderFlow();
      renderPanel();
      eqq?.refill();
    }
  });
  return () => {
    alive = false;
    clearInterval(dbaTimer);
    clearInterval(delayTimer);
    clearInterval(mcTimer);
    off();
  };
}
