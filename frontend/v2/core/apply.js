// The Apply bar: lists pending changes, says what each does, then applies them through the
// classic endpoints (one request per section). A batch endpoint can replace this later
// without touching the views.

import { ApiError, post, put } from "./api.js";
import { clear, h, toast } from "./dom.js";
import { BUS_PREFIX, clearPending, hasPending } from "./pending.js";
import { bus, refreshConfig, state, subscribe } from "./store.js";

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

const sub = (path) => path.slice(BUS_PREFIX.length);
const sectionOf = (path) => (sub(path).startsWith("device.") ? "device" : sub(path).startsWith("volume.") ? "volume" : "eq");

/** Human description of one pending change. */
export function describe(path, entry) {
  const key = sub(path);
  const fmt = (v) => (v === true ? "on" : v === false ? "off" : v === null || v === "" ? "none" : String(v));
  let to = fmt(entry.value);
  let from = fmt(entry.base);
  if (key === "eq_preset_id") {
    const name = (id) => state.config?.eq_presets?.find((p) => p.id === id)?.name || fmt(id);
    from = name(entry.base);
    to = name(entry.value);
  }
  return { label: LABELS[key] || key, from, to };
}

/** "live" applies without interrupting audio; "restart" briefly restarts the output or CamillaDSP. */
export function impact(path) {
  const key = sub(path);
  if (key === "eq_preset_id") return "live";
  if (key === "volume.power_on_volume" || key === "volume.step_size" || key === "volume.hardware_mixer_name") return "live";
  if (key === "volume.max_volume" || key === "volume.curve") return bus()?.volume?.mode === "software" ? "restart" : "live";
  return "restart";
}

function collect() {
  const groups = { device: {}, volume: {}, eq: {} };
  for (const [path, entry] of state.pending) {
    const key = sub(path);
    const section = sectionOf(path);
    groups[section][section === "eq" ? key : key.slice(section.length + 1)] = entry.value;
  }
  return groups;
}

async function applyDevice(changes) {
  const body = { ...bus().device, ...changes };
  if ("resample_enabled" in changes) body.bit_perfect = !changes.resample_enabled;
  const res = await put("/api/config/audio", body);
  if (res.usb_safety_muted) {
    const ok = window.confirm(
      "SPEAKER PROTECTION WARNING\n\nYou are routing to a USB DAC with Volume mode = Disabled " +
        "(0 dB pass-through, no maximum-volume limiter).\n\nOutput stays MUTED until you confirm.\n\n" +
        "Is this intentional, and is your downstream amp/DAC volume safe?"
    );
    if (ok) {
      await post("/api/volume/confirm-usb-disabled");
      toast("USB 0 dB pass-through confirmed");
    } else {
      toast("Output stays muted until USB 0 dB pass-through is confirmed", "error");
    }
  }
}

async function applyVolume(changes) {
  const res = await put("/api/config/volume", changes);
  if (res.fallback_to_software) toast(`Hardware volume unavailable (${res.hardware_error}); using software volume.`, "error");
  if (res.usb_safety_muted) {
    const ok = window.confirm("Volume is Disabled on a USB DAC: confirm 0 dB pass-through? Output stays muted until you do.");
    if (ok) await post("/api/volume/confirm-usb-disabled");
  }
}

async function applyEq(changes) {
  const b = bus();
  await put("/api/eq", {
    enabled: "eq_enabled" in changes ? changes.eq_enabled : b.eq_enabled,
    active_preset_id: "eq_preset_id" in changes ? changes.eq_preset_id : b.eq_preset_id,
    presets: state.config.eq_presets,
  });
}

const APPLIERS = { device: applyDevice, volume: applyVolume, eq: applyEq };
let busy = false;

export async function applyPending() {
  if (busy || !hasPending()) return;
  busy = true;
  render();
  const groups = collect();
  const failed = [];
  for (const section of ["device", "volume", "eq"]) {
    if (!Object.keys(groups[section]).length) continue;
    try {
      await APPLIERS[section](groups[section]);
      clearPending((path) => sectionOf(path) === section);
    } catch (err) {
      failed.push(`${section}: ${err instanceof ApiError ? err.message : err}`);
    }
  }
  try {
    await refreshConfig();
  } catch (err) {
    failed.push(`refresh: ${err.message}`);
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
      h("span", { class: `tag tag-${kind}`, title: kind === "live" ? "Applies without interrupting audio" : "Briefly restarts the audio output or CamillaDSP" }, kind === "live" ? "live" : "restarts audio")
    );
  });
  const restarts = [...state.pending.keys()].some((p) => impact(p) === "restart");
  clear(
    host,
    h("div", { class: "applybar-body" },
      h("div", {},
        h("div", { class: "applybar-title" }, `${state.pending.size} pending change${state.pending.size === 1 ? "" : "s"}`),
        h("ul", {}, rows),
        restarts ? h("p", { class: "muted small" }, "Applying will briefly interrupt playback.") : null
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
