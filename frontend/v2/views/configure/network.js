// Configure -> Network & sync: node role, PTP, the master/slave link (pairing, AES67 link,
// the rear trim pushed to the slave) and the LAN. Settings go through the Apply bar; pairing,
// scanning and the slave trim are live actions that act immediately, like the volume slider.

import { get, post, ApiError } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";
import { block, info, number, select, text, toggle } from "../../core/forms.js";
import { setValue, value } from "../../core/pending.js";
import { rerender } from "../../core/render.js";
import { featureAvailable, state, subscribe } from "../../core/store.js";
import { mountPtpTuning, mountWifi } from "./wifi.js";
import { budgetView } from "../../core/budget.js";
import { dbaStatusClass, dbaStatusText, ptpText } from "../../core/dba-status.js";

const ROLES = [
  { value: "standalone", label: "Standalone (one box)" },
  { value: "master", label: "Master (front speakers, drives a rear slave)" },
  { value: "slave_dba", label: "Rear DBA slave (plays what the master sends)" },
];
const roleNow = () => value("system.node_role") || "standalone";
const savedRole = () => state.config?.system?.node_role || "standalone";

function roleBlock() {
  const forced = state.manifest?.forced_node_role;
  const options = ROLES.filter((r) => featureAvailable("dba") || r.value === "standalone" || r.value === forced).map((r) => ({
    ...r,
    disabled: Boolean(forced && r.value !== forced),
  }));
  return block({
    id: "net-role",
    title: "DBA role",
    summary: ROLES.find((r) => r.value === roleNow())?.label.split(" (")[0] || roleNow(),
    basic: [select("@system.node_role", "This box is", options, { disabled: Boolean(forced), hint: "A master and its rear slave form a dynamic bass array (DBA). Changing the role restarts sources and sync." })],
    notes: forced ? [h("p", { class: "note" }, state.manifest.node_role_locked_message || "The DBA role is fixed in this install profile.")] : [],
  });
}

function ptpBlock() {
  const enabled = value("ptp.enabled");
  const standalone = roleNow() === "standalone";
  return block({
    sections: ["ptp"],
    id: "net-ptp",
    title: "PTP clock (IEEE 1588)",
    summary: enabled ? `On, ${value("ptp.interface")}, domain ${value("ptp.domain")}${standalone && value("ptp.follow_grandmaster") ? ", slave clock" : ""}` : "Off",
    basic: [
      toggle("@ptp.enabled", "Run PTP", { hint: "Keeps this box's clock in step with the rest of the AES67 / DBA system." }),
      standalone
        ? toggle("@ptp.follow_grandmaster", "Follow grandmaster clock", {
            hint: "Slaves this box's clock to the PTP grandmaster without enabling DBA slave mode or changing audio routing.",
          })
        : null,
      text("@ptp.interface", "Network interface"),
      number("@ptp.domain", "PTP domain", { min: 0, max: 127 }),
      h("div", { class: "field", id: "ptp-live" }, h("span", { class: "field-label" }, "Status"), h("span", { id: "ptp-live-text", class: "info-value" }, "\u2026")),
      h("div", { class: "field" }, h("button", { class: "btn", type: "button", id: "ptp-probe" }, "Check hardware timestamping"), h("pre", { class: "probe", id: "ptp-probe-out", hidden: true })),
    ],
    advanced: [
      number("@ptp.priority1", "Priority 1", { min: 0, max: 255, advanced: true, hint: "Lower wins the grandmaster election." }),
      number("@ptp.dscp_event", "DSCP, event messages", { min: 0, max: 63, advanced: true }),
      number("@ptp.dscp_general", "DSCP, general messages", { min: 0, max: 63, advanced: true }),
      toggle("@ptp.disable_eee", "Turn off Energy-Efficient Ethernet", { advanced: true }),
    ],
  });
}

function linkBlock() {
  const role = roleNow();
  if (!featureAvailable("dba")) return null;
  if (role === "standalone") {
    return block({ id: "net-link", title: "Master / slave link", summary: "Not used", basic: [], notes: [h("p", { class: "note" }, "Set this box to Master to pair it with a rear slave, or to Rear DBA slave to be paired by a master.")] });
  }
  const master = role === "master";
  const fields = [
    text("@dba.aes67_multicast_group", "AES67 multicast group", { disabled: !master }),
    number("@dba.aes67_port", "AES67 port", { min: 1024, max: 65535, disabled: !master }),
    select("@dba.aes67_sample_rate", "AES67 rate", [44100, 48000, 88200, 96000, 176400, 192000].map((r) => ({ value: r, label: `${r / 1000} kHz` })), { disabled: !master }),
    select("@dba.aes67_encoding", "AES67 encoding", [{ value: "L16", label: "L16" }, { value: "L24", label: "L24" }], { disabled: !master }),
  ];
  return block({
    id: "net-link",
    title: master ? "Link to the rear slave" : "Link to the master",
    summary: master ? "AES67 transport" : "Set by the master",
    basic: fields,
    advanced: [
      number("@dba.aes67_ptime_ms", "Packet time", { min: 0.25, max: 4, step: 0.25, unit: "ms", advanced: true, disabled: !master }),
      number("@dba.aes67_link_offset_ms", "Link offset", { min: 0.5, max: 50, step: 0.5, unit: "ms", advanced: true, disabled: !master, hint: "Playout delay that absorbs network jitter between the boxes. Counted in the rear delay." }),
    ],
    notes: master ? [] : [h("p", { class: "note" }, "A slave takes these values from its master when it is paired.")],
  });
}

function lanBlock() {
  const static_ = value("network.mode") === "static";
  return block({
    sections: ["network"],
    skip: ["network.static_ip", "network.subnet_mask", "network.gateway", "network.dns"],
    id: "net-lan",
    title: "LAN",
    summary: static_ ? `Static ${value("network.static_ip") || "(no address)"}` : "DHCP",
    basic: [
      text("@network.hostname", "Network name", {
        hint: "Single name used for .local / SSH, streaming apps (AirPlay, Spotify, DLNA, Cast, Bluetooth), and Cluster Manager. Letters, numbers, and hyphens only (no spaces).",
      }),
      select("@network.mode", "Address", [{ value: "dhcp", label: "Automatic (DHCP)" }, { value: "static", label: "Fixed address" }]),
      static_ ? text("@network.static_ip", "IP address") : null,
      static_ ? text("@network.subnet_mask", "Subnet prefix or mask") : null,
      static_ ? text("@network.gateway", "Gateway") : null,
      static_ ? text("@network.dns", "DNS servers (comma separated)") : null,
    ],
    advanced: [
      text("@network.interface", "Interface", { advanced: true }),
      text("@network.extra_networks", "Also allow these networks", { advanced: true, hint: "This page only answers devices on the same network as this box. List others here, for example a VPN: 10.8.0.0/24. Separate them with commas." }),
    ],
  });
}

// ---------------------------------------------------------------- live section (not in Apply)

function liveSection() {
  const host = h("div", { class: "blocks", id: "net-live" });
  return host;
}

/** Rear limiter switch and level, with a word on when the rear output reaches full level. */
function limiterControl(send) {
  const on = h("input", { type: "checkbox", id: "rear-limiter" });
  const level = h("input", { type: "number", id: "rear-limiter-db", min: -20, max: 0, step: 0.5, style: "width:80px;", "aria-label": "Rear limit in dBFS" });
  const note = h("p", { class: "muted small", id: "rear-limiter-note" });
  on.addEventListener("change", () => send({ rear_limiter_enabled: on.checked }));
  level.addEventListener("change", () => {
    const v = Math.max(-20, Math.min(0, Number(level.value) || 0));
    level.value = v;
    send({ rear_limiter_db: v });
  });
  return {
    el: h(
      "div",
      { class: "field" },
      h("label", { class: "inline" }, on, " Rear limiter at ", level, " dB"),
      h("p", { class: "muted small" }, "Holds back only the peaks above this level, for a rear amplifier that would clip on them. Below it nothing changes. Both boxes need this version."),
      note
    ),
    update(st) {
      const d = st.dba || {};
      if (document.activeElement !== on) on.checked = Boolean(d.rear_limiter_enabled);
      if (document.activeElement !== level) level.value = d.rear_limiter_db ?? -2.5;
      const full = st.rear_full_level_percent ?? 100;
      const risk = st.node_role === "master" && !d.rear_limiter_enabled && full < (st.max_volume_percent ?? 100);
      note.className = risk ? "note warn small" : "muted small";
      note.textContent = full >= 100 ? "" : `With this trim, loud bass can reach the rear box's full level from about ${full}% volume${risk ? ", which your maximum volume allows. Lower the trim or turn the limiter on." : "."}`;
    },
  };
}

/** One button that silences the rear sub and brings it back. Takes effect at once. */
function muteControl(send) {
  let muted = false;
  const button = h("button", { class: "btn", type: "button", id: "rear-mute", "aria-pressed": "false" }, "Mute rear");
  const note = h("p", { class: "note warn small", id: "rear-mute-note", hidden: true }, "The rear sub is muted. It stays muted until you unmute it.");
  const show = (on) => {
    muted = on;
    button.textContent = on ? "Unmute rear" : "Mute rear";
    button.className = on ? "btn btn-danger" : "btn";
    button.setAttribute("aria-pressed", String(on));
    note.hidden = !on;
  };
  button.addEventListener("click", async () => {
    button.disabled = true;
    await send(!muted);
    button.disabled = false;
  });
  return { el: h("div", {}, h("div", { class: "btnrow" }, button), note), show, busy: () => button.disabled };
}

function trimControl(onNudge) {
  const input = h("input", { type: "number", id: "slave-trim", min: -30, max: 6, step: 0.5 });
  const range = h("input", { type: "range", id: "slave-trim-range", min: -30, max: 6, step: 0.5, "aria-label": "Rear trim" });
  const readout = h("strong", { id: "slave-trim-val" });
  const set = (n, send) => {
    const v = Math.max(-30, Math.min(6, Math.round(n * 2) / 2));
    input.value = v.toFixed(1);
    range.value = v;
    readout.textContent = `${v.toFixed(1)} dB`;
    if (send) onNudge(v);
  };
  input.addEventListener("change", () => set(Number(input.value), true));
  range.addEventListener("input", () => set(Number(range.value), false));
  range.addEventListener("change", () => set(Number(range.value), true));
  const step = (d) => h("button", { class: "btn", type: "button", onclick: () => set(Number(input.value) + d, true) }, d > 0 ? `+${d} dB` : `${d} dB`);
  const el = h("div", { class: "trim" }, h("div", { class: "livevol-row" }, step(-0.5), range, step(0.5)), h("div", { class: "livevol-row" }, readout, input, h("span", { class: "unit" }, "dB")));
  return { el, set, focused: () => el.contains(document.activeElement) };
}

// DBA actions that act immediately (like the trim slider): the PTP/network confidence test, re-sending the
// DBA setup to both boxes, clearing the DBA filters, and (on a rear slave) leaving slave mode.
function dbaActions(role) {
  const out = h("div", { class: "confidence", id: "dba-action-out", role: "status", hidden: true });
  const say = (...kids) => {
    clear(out, ...kids);
    out.hidden = false;
  };
  const action = (id, label, cls, run) => {
    const b = h("button", { class: `btn ${cls}`.trim(), type: "button", id }, label);
    b.addEventListener("click", async () => {
      b.disabled = true;
      try {
        await run();
      } catch (err) {
        toast(`${label} failed: ${err instanceof ApiError ? err.message : err}`, "error");
      }
      b.disabled = false;
    });
    return b;
  };
  const buttons = [];
  if (role === "master") {
    buttons.push(
      action("dba-confidence", "Run PTP confidence test", "", async () => {
        say("Running the master \u2194 slave PTP and network test (10 probes)\u2026");
        const res = await post("/api/dba/confidence-test", { samples: 10 });
        const cls = res.verdict === "PASS" ? "good" : res.verdict === "WARN" ? "warn" : "bad";
        say(
          h("p", {}, h("span", { class: `badge verdict-${cls}`, id: "dba-verdict" }, `Confidence test: ${res.verdict}`), ` ${res.target_ip}:${res.target_port}`),
          h("ul", {}, (res.checks || []).map((c) => h("li", {}, h("strong", {}, `[${c.status}] ${c.name}: `), c.detail)))
        );
      }),
      action("dba-apply", "Apply DBA to master and slave", "btn-primary", async () => {
        const res = await post("/api/dba/apply");
        if (res.slave?.warning) {
          toast(res.slave.warning, "error");
        } else {
          toast(res.slave?.ok === false ? "Applied to the master; the slave did not accept it" : "DBA setup applied to the master and slave");
        }
      }),
      h("a", { class: "btn", id: "dba-package", href: "/api/dba/package", download: "hydrasound_dba_package.zip" }, "Download DBA filter package (ZIP)"),
      action("dba-clear-eq", "Clear the rear sub's EQ cuts", "", async () => {
        const bands = state.config?.dba?.peq_bands || [];
        const list = bands.map((b) => `${b.freq} Hz ${b.gain} dB Q${b.q}`).join(", ");
        if (!window.confirm(`Remove the rear sub's EQ cuts${list ? ` (${list})` : ""} from every DSP profile? Delay, level and polarity stay. The bass gets louder at those frequencies.`)) return;
        const res = await post("/api/dba/clear-eq");
        if (res.slave && res.slave.ok === false) toast("Cleared on the master; the rear box did not accept it", "error");
        else toast(res.removed.length ? `Removed ${res.removed.length} EQ cut(s)` : "The rear sub had no EQ cuts");
      }),
      action("dba-clear", "Disable and clear DBA filters", "btn-danger", async () => {
        if (!window.confirm("Turn DBA off and delete the saved sweeps and filters? You can set it up again in the DBA wizard.")) return;
        await post("/api/dba/clear");
        toast("DBA filters cleared");
      })
    );
  } else {
    const slimSlave = state.config?.system?.install_profile === "dba_slave";
    if (slimSlave) {
      buttons.push(
        h(
          "p",
          { class: "note", id: "dba-exit-slave-disabled", style: "margin:0;" },
          "This node was installed with the slim ",
          h("code", {}, "--profile dba-slave"),
          " package, so standalone mode is disabled (streaming renderers are not installed). For local tones/sweeps use ",
          h("a", { href: "#/calibrate/test-signals" }, "Calibrate \u2192 Test Signals"),
          ". To convert it to a full standalone player, run ",
          h("code", {}, "sudo bash scripts/install.sh --profile full"),
          " over SSH."
        )
      );
    } else {
      buttons.push(
        action("dba-exit-slave", "Exit slave mode (switch to full mode)", "btn-danger", async () => {
          if (!window.confirm("Switch this box back to a full standalone player and restart Hydra Sound (about 3 seconds)?")) return;
          await post("/api/dba/switch-full-mode");
          toast("Switching to full mode. Restarting\u2026");
          setTimeout(() => location.reload(), 3500);
        })
      );
    }
  }
  return h("section", { class: "block", id: "block-net-actions" }, h("header", {}, h("h3", {}, "DBA actions"), h("span", { class: "summary" }, "act immediately")), h("div", { class: "block-body" }, h("div", { class: "btnrow" }, buttons), out));
}

export function mount(el) {
  const blocks = h("div", { class: "blocks", id: "net-blocks" });
  const strip = h("div", { class: "pathsummary", id: "net-strip" }, "Checking sync\u2026");
  const live = liveSection();
  const budgetHost = h("div", { id: "net-budget" });
  let budgetKey = "";
  const tuning = h("div", { id: "net-tuning" });
  const wifi = h("div", { id: "net-wifi" });
  clear(el, h("h2", {}, "Network & DBA"), strip, blocks, live, budgetHost, h("div", { class: "blocks" }, tuning, wifi));
  mountPtpTuning(tuning);
  const stopWifi = mountWifi(wifi);

  let lastStatus = null;
  let builtRole = null;
  let nodesKey = "";
  let trim = null;
  let limiter = null;
  let mute = null;
  let busyScan = false;

  function build(target = blocks) {
    clear(target, roleBlock(), ptpBlock(), linkBlock(), lanBlock());
    const probe = target.querySelector("#ptp-probe");
    probe?.addEventListener("click", async () => {
      const out = blocks.querySelector("#ptp-probe-out");
      try {
        const res = await post("/api/dba/ptp/probe");
        const c = res.capabilities || {};
        out.textContent = Object.entries(c).map(([k, v]) => `${k}: ${v}`).join("\n");
      } catch (err) {
        out.textContent = `Could not check: ${err.message}`;
      }
      out.hidden = false;
    });
  }

  // ---- in-place status painting (runs every poll, never rebuilds forms)
  function paintPtp() {
    const t = blocks.querySelector("#ptp-live-text");
    if (t) t.textContent = ptpText(lastStatus?.ptp);
  }
  function paintStrip() {
    const st = lastStatus;
    if (!st) return;
    strip.className = `pathsummary ${dbaStatusClass(st)}`;
    strip.textContent = dbaStatusText(st, { extras: true });
  }

  function paintLive() {
    const st = lastStatus;
    const role = savedRole();
    if (!st || !featureAvailable("dba") || role === "standalone") {
      clear(live);
      trim = null;
      nodesKey = "";
      return;
    }
    const dba = st.dba || {};
    if (!live.querySelector("#slave-trim") || builtRole !== role) {
      // build once (again if the saved role changed)
      builtRole = role;
      trim = trimControl(async (v) => {
        try {
          await post("/api/dba/nudge", { absorption_trim_db: v });
          toast(role === "master" ? `Slave rear trim ${v.toFixed(1)} dB sent` : `Rear trim ${v.toFixed(1)} dB saved`);
        } catch (err) {
          toast(`Trim not applied: ${err instanceof ApiError ? err.message : err}`, "error");
        }
      });
      // Only on the Master: it sends its rear settings again every 30 s.
      limiter = role !== "master" ? null : limiterControl(async (body) => {
        try {
          const res = await post("/api/dba/nudge", body);
          toast(res.slave?.ok === false ? `Saved here, but not sent to the rear box: ${res.slave.error || "no answer"}` : "Rear limiter saved and sent", res.slave?.ok === false ? "error" : "info");
        } catch (err) {
          toast(`Limiter not changed: ${err instanceof ApiError ? err.message : err}`, "error");
        }
      });
      // Also only on the Master, for the same reason.
      mute = role !== "master" ? null : muteControl(async (on) => {
        try {
          const res = await post("/api/dba/nudge", { rear_muted: on });
          mute.show(on);
          if (res.slave?.ok === false) toast(`Saved here, but the rear box did not take it: ${res.slave.error || "no answer"}`, "error");
          else toast(on ? "Rear sub muted" : "Rear sub unmuted");
        } catch (err) {
          toast(`Mute not changed: ${err instanceof ApiError ? err.message : err}`, "error");
        }
      });
      clear(
        live,
        h("section", { class: "block", id: "block-net-trim" }, h("header", {}, h("h3", {}, role === "master" ? "Slave rear trim" : "Rear trim"), h("span", { class: "summary" }, "applies immediately")),
          h("div", { class: "block-body" }, mute?.el, trim.el,
            h("p", { class: "muted small" }, role === "master" ? "Absorption trim of the rear slave, sent to it as you adjust. The rear delay and polarity are set in the DBA wizard." : "Absorption trim of this rear box. The master can adjust it too."),
            limiter?.el)),
        h("section", { class: "block", id: "block-net-pair" }, h("header", {}, h("h3", {}, role === "master" ? "Pairing" : "Master"), h("span", { class: "summary", id: "pair-summary" })), h("div", { class: "block-body", id: "pair-body" })),
        dbaActions(role)
      );
      nodesKey = "";
    }
    if (trim && !trim.focused()) trim.set(Number(dba.absorption_trim_db ?? 0), false);
    limiter?.update(st);
    if (mute && !mute.busy()) mute.show(Boolean(dba.rear_muted));
    // pairing body: rebuild only when its content changes
    const sl = st.slave_health || {};
    const nodes = (st.discovered_nodes || []).filter((n) => (role === "master" ? n.role !== "master" : n.role === "master"));
    const key = JSON.stringify([role, dba.paired_slave_ip, dba.paired_slave_hostname, dba.paired_master_ip, sl.online, nodes.map((n) => [n.ip, n.hostname]), busyScan]);
    if (key === nodesKey) return;
    nodesKey = key;
    const body = live.querySelector("#pair-body");
    const sum = live.querySelector("#pair-summary");
    if (role === "master") {
      sum.textContent = dba.paired_slave_ip ? `${dba.paired_slave_hostname || dba.paired_slave_ip} ${sl.online ? "online" : "offline"}` : "not paired";
      const scan = h("button", { class: "btn", type: "button", id: "dba-scan", disabled: busyScan }, busyScan ? "Scanning\u2026" : "Scan for slaves");
      scan.addEventListener("click", async () => {
        busyScan = true;
        nodesKey = "";
        paintLive();
        try {
          await post("/api/dba/discovery/scan");
        } catch (err) {
          toast(`Scan failed: ${err.message}`, "error");
        }
        busyScan = false;
        nodesKey = "";
        await poll();
      });
      const rows = nodes.map((n) => {
        const pair = h("button", { class: "btn btn-primary", type: "button", dataset: { pair: n.ip } }, n.ip === dba.paired_slave_ip ? "Re-pair" : "Pair");
        pair.addEventListener("click", async () => {
          pair.disabled = true;
          try {
            const res = await post("/api/dba/pair", { target_ip: n.ip, target_port: n.port || 8000 });
            toast(res.needs_filter_setup ? `Paired with ${n.hostname || n.ip}. Run the DBA wizard to set up its filters.` : `Paired with ${n.hostname || n.ip}`);
          } catch (err) {
            toast(`Pairing failed: ${err instanceof ApiError ? err.message : err}`, "error");
          }
          pair.disabled = false;
          nodesKey = "";
          await poll();
        });
        return h("li", {}, h("strong", {}, n.hostname || n.ip), h("span", { class: "muted" }, ` ${n.ip}${n.ptp_locked ? ", PTP locked" : ""}`), pair);
      });
      clear(
        body,
        dba.paired_slave_ip
          ? h("p", {}, `Paired with ${dba.paired_slave_hostname || "slave"} at ${dba.paired_slave_ip}. ${sl.online ? `Online${sl.rtt_ms ? `, ${sl.rtt_ms} ms` : ""}; PTP ${sl.ptp_lock_state || "unknown"}; AES67 ${sl.aes67_status || "unknown"}.` : sl.error ? `Offline: ${sl.error}` : "Not responding."}`)
          : h("p", { class: "muted" }, "No slave paired yet."),
        scan,
        rows.length ? h("ul", { class: "nodes" }, rows) : h("p", { class: "muted small" }, "Press Scan to look for rear slaves on the network.")
      );
    } else {
      sum.textContent = dba.paired_master_ip ? dba.paired_master_ip : "not paired";
      clear(body, dba.paired_master_ip ? h("p", {}, `Paired with the master at ${dba.paired_master_ip}.`) : h("p", { class: "muted" }, "Not paired. Start the pairing from the master's Network & DBA page."));
    }
  }

  async function paintBudget() {
    if (savedRole() !== "master" || !featureAvailable("dba")) {
      budgetKey = "";
      return clear(budgetHost);
    }
    let b = null;
    try {
      b = (await get("/api/v2/calibration")).budget;
    } catch {
      return;
    }
    const key = JSON.stringify(b);
    if (key === budgetKey) return;
    budgetKey = key;
    clear(budgetHost, b ? h("section", { class: "block", id: "block-net-budget" }, h("header", {}, h("h3", {}, "Rear delay budget"), h("span", { class: "summary" }, `${b.rear_delay_ms.toFixed(2)} ms`)), h("div", { class: "block-body" }, budgetView(b))) : null);
  }

  async function poll() {
    paintBudget();
    try {
      lastStatus = await get("/api/dba/status");
    } catch {
      return;
    }
    paintStrip();
    paintPtp();
    paintLive();
  }

  build();
  paintPtp();
  poll();
  const timer = setInterval(poll, 3000);
  const off = subscribe((kind) => {
    if (kind === "pending" || kind === "config") {
      rerender(blocks, build);
      paintPtp();
      if (kind === "config") {
        nodesKey = "";
        paintLive();
      }
    }
  });
  return () => {
    clearInterval(timer);
    stopWifi();
    off();
  };
}
