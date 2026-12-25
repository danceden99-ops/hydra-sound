// The Apply bar: lists pending changes, says what each does, then applies them through the
// classic endpoints (one request per section). A batch endpoint can replace this later
// without touching the views.

import { ApiError, post } from "./api.js";
import { clear, h, toast } from "./dom.js";
import { BUS_PREFIX, clearPending, hasPending } from "./pending.js";
import { bus, refreshConfig, state, subscribe } from "./store.js";
import { describeDraft, MC_PATH } from "../views/configure/multichannel.js";

const LABELS = {
  "device.device_id": "Output device",
  "device.device_name": "Output device name",
  "device.resample_enabled": "Resampling",
  "device.resample_rate": "Resample rate",
  "device.resample_bit_depth": "Resample bit depth",
  "device.resample_algorithm": "Resampler algorithm",
  "device.dither_24bit_spdif": "24-bit dither",
  "device.dsp_headroom_db": "DSP headroom",
  "volume.mode": "Volume mode",
  "volume.max_volume": "Maximum volume",
  "volume.power_on_volume": "Power-on volume",
  "volume.curve": "Volume curve",
  "volume.step_size": "Volume step",
  "volume.hardware_mixer_name": "Hardware mixer",
  eq_enabled: "Room EQ",
  eq_preset_id: "Room EQ preset",
};

const sub = (path) => (path.startsWith(BUS_PREFIX) ? path.slice(BUS_PREFIX.length) : path);

export const SOURCE_NAMES = {
  spotify: "Spotify Connect",
  qobuz: "Qobuz Connect",
  airplay: "AirPlay",
  dlna: "DLNA / UPnP",
  slimproto: "Slimproto",
  googlecast: "Google Cast",
  bluetooth: "Bluetooth",
  usb_input: "Line / USB input",
  vban: "VBAN",
  aes67: "AES67 receiver",
};
const ROOT_PREFIX = {
  ptp: "PTP",
  dba: "DBA",
  network: "LAN",
  ir: "IR remote",
  home_assistant: "Home Assistant",
  system: "System",
};
const FIELD_LABELS = {
  device_name: "advertised name",
  lock_mode: "lock policy",
  pause_timeout_seconds: "pause timeout",
  absorption_trim_db: "slave rear trim",
  aes67_multicast_group: "AES67 group",
  aes67_port: "AES67 port",
  aes67_sample_rate: "AES67 rate",
  aes67_encoding: "AES67 encoding",
  aes67_ptime_ms: "AES67 packet time",
  aes67_link_offset_ms: "AES67 link offset",
  sdp: "SDP",
  node_role: "Node role",
  logging_enabled: "keep log on disk",
  verify_ssl: "verify TLS",
};
const humanize = (key) => FIELD_LABELS[key] || key.replace(/_/g, " ");
const cap = (text) => text.charAt(0).toUpperCase() + text.slice(1);

const BUS_LABELS = {
  "device.device_id": "Output device",
  "device.device_name": "Output device name",
  "device.resample_enabled": "Resampling",
  "device.resample_rate": "Resample rate",
  "device.resample_bit_depth": "Resample bit depth",
  "device.resample_algorithm": "Resampler algorithm",
  "device.dither_24bit_spdif": "24-bit dither",
  "device.dsp_headroom_db": "DSP headroom",
  "volume.mode": "Volume mode",
  "volume.max_volume": "Maximum volume",
  "volume.power_on_volume": "Power-on volume",
  "volume.curve": "Volume curve",
  "volume.step_size": "Volume step",
  "volume.hardware_mixer_name": "Hardware mixer",
  eq_enabled: "Room EQ",
  eq_preset_id: "Room EQ preset",
};

function labelFor(path) {
  if (path.startsWith(BUS_PREFIX)) return BUS_LABELS[sub(path)] || sub(path);
  const parts = path.split(".");
  if (parts[0] === "renderers") {
    if (parts.length === 2) return cap(`Sources: ${humanize(parts[1])}`);
    return `${SOURCE_NAMES[parts[1]] || parts[1]}: ${humanize(parts.slice(2).join(" "))}`;
  }
  if (path === "system.node_role") return "Node role";
  if (path === MC_PATH) return "Multichannel routing";
  return `${ROOT_PREFIX[parts[0]] || parts[0]}: ${humanize(parts.slice(1).join(" "))}`;
}

const sectionOf = (path) => {
  if (path.startsWith(BUS_PREFIX)) {
    const key = sub(path);
    return key.startsWith("device.") ? "device" : key.startsWith("volume.") ? "volume" : "eq";
  }
  const root = path.split(".")[0];
  if (path === "system.node_role" || root === "ptp" || root === "dba") return "sync";
  return root; // renderers | system | ir | network | home_assistant
};

const isSecret = (path) => /(^|\.)(password|token)$/.test(path);

/** Human description of one pending change. */
export function describe(path, entry) {
  const key = sub(path);
  const fmt = (v) => (v === true ? "on" : v === false ? "off" : v === null || v === undefined || v === "" ? "none" : String(v));
  let to = fmt(entry.value);
  let from = fmt(entry.base);
  if (isSecret(path)) {
    from = entry.base ? "set" : "not set";
    to = "changed";
  } else if (path === MC_PATH) {
    from = entry.base?.enabled ? "on" : "off";
    to = describeDraft(entry.value);
  } else if (key === "sdp") {
    from = entry.base ? "set" : "none";
    to = entry.value ? "set" : "cleared";
  } else if (key === "eq_preset_id") {
    const name = (id) => state.config?.eq_presets?.find((p) => p.id === id)?.name || fmt(id);
    from = name(entry.base);
    to = name(entry.value);
  }
  return { label: labelFor(path), from, to };
}

export const IMPACT_TEXT = {
  live: ["live", "Applies without interrupting audio"],
  restart: ["restarts audio", "Briefly restarts the audio output or CamillaDSP"],
  source: ["restarts source", "Restarts that source's receiver; other sources keep playing"],
  sync: ["restarts sync", "Restarts PTP / AES67 sync, so a paired slave may drop out briefly"],
  network: ["network change", "Changes this box's network settings; this page may lose its connection"],
};

/** What applying this change does: live | restart | source | sync | network. */
export function impact(path) {
  if (!path.startsWith(BUS_PREFIX)) {
    const section = sectionOf(path);
    if (section === "multichannel") return "restart";
    return section === "renderers" ? "source" : section === "sync" ? "sync" : section === "network" ? "network" : "live";
  }
  const key = sub(path);
  if (key === "eq_preset_id") return "live";
  if (key === "volume.power_on_volume" || key === "volume.step_size" || key === "volume.hardware_mixer_name") return "live";
  if (key === "volume.max_volume" || key === "volume.curve") return bus()?.volume?.mode === "software" ? "restart" : "live";
  return "restart";
}

/** A deep copy of one config section with every pending edit under it applied. */
function merged(root) {
  const out = structuredClone(state.config[root]);
  for (const [path, entry] of state.pending) {
    if (!path.startsWith(`${root}.`)) continue;
    const parts = path.split(".").slice(1);
    let obj = out;
    for (const part of parts.slice(0, -1)) obj = obj[part];
    obj[parts[parts.length - 1]] = entry.value;
  }
  return out;
}
const touches = (prefix) => [...state.pending.keys()].some((p) => p.startsWith(prefix));

function collect() {
  const groups = { device: {}, volume: {}, eq: {} };
  for (const [path, entry] of state.pending) {
    if (!path.startsWith(BUS_PREFIX)) continue;
    const key = sub(path);
    const section = sectionOf(path);
    groups[section][section === "eq" ? key : key.slice(section.length + 1)] = entry.value;
  }
  return groups;
}

// Each builder returns the payload for one section of POST /api/v2/apply (the classic request
// body for that section). Confirmations that need the user happen before anything is sent.
const BUILDERS = {
  device(changes) {
    const body = { ...bus().device, ...changes };
    if ("resample_enabled" in changes) body.bit_perfect = !changes.resample_enabled;
    return body;
  },
  volume: (changes) => changes, // only the changed fields
  eq(changes) {
    const b = bus();
    return {
      enabled: "eq_enabled" in changes ? changes.eq_enabled : b.eq_enabled,
      active_preset_id: "eq_preset_id" in changes ? changes.eq_preset_id : b.eq_preset_id,
      presets: state.config.eq_presets,
    };
  },
  multichannel: () => state.pending.get(MC_PATH).value,
  renderers: () => merged("renderers"),
  ir: () => merged("ir"),
  network: () => merged("network"),
  home_assistant() {
    const ha = merged("home_assistant");
    const token = state.pending.has("home_assistant.token") ? ha.token : ""; // blank keeps the saved token
    return { ...ha, token };
  },
  sync() {
    const body = {};
    if (state.pending.has("system.node_role")) body.node_role = state.pending.get("system.node_role").value;
    if (touches("ptp.")) body.ptp = merged("ptp");
    if (touches("dba.")) body.dba = merged("dba");
    return body;
  },
  system() {
    const body = {};
    for (const [path, entry] of state.pending) if (path.startsWith("system.") && path !== "system.node_role") body[path.slice(7)] = entry.value;
    return body;
  },
};
// Order is enforced by the server too; this only orders the confirmations and the list.
const ORDER = ["device", "volume", "eq", "multichannel", "renderers", "sync", "system", "ir", "home_assistant", "network"];

function confirmations(present) {
  if (present.has("sync") && state.pending.has("system.node_role")) {
    const role = state.pending.get("system.node_role").value;
    if (!window.confirm(`Change this node's role to "${role}"?\n\nSources restart and PTP / AES67 sync is reconfigured. A paired slave may drop out briefly.`)) return false;
  }
  if (present.has("network")) {
    if (
      !window.confirm(
        "NETWORK CHANGE\n\nApplying changes this box's LAN settings. If the address changes, this page will lose its " +
          "connection and you will need to reopen it at the new address.\n\nApply now?"
      )
    )
      return false;
  }
  return true;
}

function afterApply(section, result) {
  if (section === "device" && result?.usb_safety_muted) {
    const ok = window.confirm(
      "SPEAKER PROTECTION WARNING\n\nYou are routing to a USB DAC with Volume mode = Disabled " +
        "(0 dB pass-through, no maximum-volume limiter).\n\nOutput stays MUTED until you confirm.\n\n" +
        "Is this intentional, and is your downstream amp/DAC volume safe?"
    );
    if (ok) {
      post("/api/volume/confirm-usb-disabled").then(() => toast("USB 0 dB pass-through confirmed"));
    } else {
      toast("Output stays muted. Use the red banner at the top of the page to confirm when ready.", "error");
    }
  }
  if (section === "multichannel" && result?.crossover_safety?.length) {
    toast(`Crossover protection muted ${result.crossover_safety.map((s) => `${s.name} (${s.reason})`).join(", ")}`, "error");
  }
  if (section === "volume") {
    if (result?.fallback_to_software) toast(`Hardware volume unavailable (${result.hardware_error}); using software volume.`, "error");
    if (result?.usb_safety_muted && window.confirm("Volume is Disabled on a USB DAC: confirm 0 dB pass-through? Output stays muted until you do.")) {
      post("/api/volume/confirm-usb-disabled");
    }
  }
}

let busy = false;

export async function applyPending() {
  if (busy || !hasPending()) return;
  const groups = collect();
  const present = new Set([...state.pending.keys()].map(sectionOf));
  if (!confirmations(present)) return;
  busy = true;
  render();
  const sections = ORDER.filter((s) => present.has(s)).map((s) => ({ section: s, payload: BUILDERS[s](groups[s]) }));
  const failed = [];
  try {
    const res = await post("/api/v2/apply", { sections });
    for (const r of res.results) {
      if (r.status === "applied") {
        clearPending((path) => sectionOf(path) === r.section);
        afterApply(r.section, r.result);
      } else if (r.status === "failed") failed.push(`${r.section}: ${r.error}`);
    }
    const skipped = res.results.filter((r) => r.status === "skipped").map((r) => r.section);
    if (skipped.length) failed.push(`not attempted: ${skipped.join(", ")}`);
  } catch (err) {
    if (err instanceof ApiError) failed.push(err.message);
    else if (present.has("network")) failed.push("lost the connection while applying; if the network settings changed, reopen this page at the new address");
    else failed.push(err.message || String(err));
  }
  try {
    await refreshConfig();
  } catch (err) {
    if (!present.has("network")) failed.push(`refresh: ${err.message}`);
  }
  busy = false;
  if (failed.length) toast(`Not applied: ${failed.join("; ")}`, "error");
  else toast("Changes applied");
  render();
}

export function revertPending() {
  clearPending();
}

let host = null;

function render() {
  if (!host) return;
  host.hidden = !hasPending();
  if (host.hidden) return clear(host);
  const rows = [...state.pending].map(([path, entry]) => {
    const d = describe(path, entry);
    const kind = impact(path);
    return h(
      "li",
      {},
      h("strong", {}, d.label),
      h("span", { class: "chg" }, `${d.from} \u2192 ${d.to}`),
      h("span", { class: `tag tag-${kind}`, title: IMPACT_TEXT[kind][1] }, IMPACT_TEXT[kind][0])
    );
  });
  const restarts = [...state.pending.keys()].some((p) => impact(p) === "restart");
  const netChange = [...state.pending.keys()].some((p) => impact(p) === "network");
  clear(
    host,
    h("div", { class: "applybar-body" },
      h("div", {},
        h("div", { class: "applybar-title" }, `${state.pending.size} pending change${state.pending.size === 1 ? "" : "s"}`),
        h("ul", {}, rows),
        restarts ? h("p", { class: "muted small" }, "Applying will briefly interrupt playback.") : null,
        netChange ? h("p", { class: "note warn" }, "Network changes are applied last. This page may lose its connection.") : null
      ),
      h("div", { class: "applybar-actions" },
        h("button", { class: "btn", onclick: revertPending, disabled: busy }, "Revert"),
        h("button", { class: "btn btn-primary", id: "apply-btn", onclick: applyPending, disabled: busy }, busy ? "Applying\u2026" : "Apply")
      )
    )
  );
}

export function mountApplyBar(el) {
  host = el;
  subscribe((kind) => {
    if (kind === "pending" || kind === "config") render();
  });
  window.addEventListener("beforeunload", (ev) => {
    if (!hasPending()) return;
    ev.preventDefault();
    ev.returnValue = "";
  });
  render();
}
