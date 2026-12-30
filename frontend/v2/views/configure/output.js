// Configure -> Output & DSP, and the block builders the signal-flow side panel reuses.

import { get } from "../../core/api.js";
import { cachedDevices, loadCaps, loadDevices, resetAudioInfo } from "../../core/audio-info.js";
import { clear, h, toast } from "../../core/dom.js";
import { block, number, P, select, text, toggle } from "../../core/forms.js";
import { rateLabel } from "../../core/format.js";
import { setValue, value } from "../../core/pending.js";
import { rerender } from "../../core/render.js";
import { bus, featureAvailable, state, subscribe } from "../../core/store.js";
import { mountMonitor } from "./equipment-monitor.js";
import { mountInterfaces } from "./interface-box.js";
import { mountMultichannel } from "./multichannel.js";
import { mountProfiles } from "./profiles.js";

const RATES = [44100, 48000, 88200, 96000, 176400, 192000, 352800, 384000];
const BITS = [16, 24, 32];
const ALGOS = [
  ["SincVeryHigh", "Sinc very high (best)"],
  ["SincHigh", "Sinc high"],
  ["SincMedium", "Sinc medium"],
  ["SincFast", "Sinc fast (lowest load)"],
];
const capsByDevice = new Map(); // filled by loadCaps().then

export const BLOCK_IDS = ["device", "volume", "eq", "resample"];

export function blockAvailable(id) {
  if (id === "eq") return featureAvailable("room_eq");
  if (id === "volume") return featureAvailable("volume");
  return featureAvailable("output_dsp");
}

function deviceOptions() {
  const list = [...(cachedDevices() || [])];
  const cur = value(P("device.device_id"));
  if (cur && !list.some((d) => d.id === cur)) {
    list.unshift({ id: cur, name: value(P("device.device_name")) || cur, description: "" });
  }
  return list;
}

function currentCaps() {
  return capsByDevice.get(value(P("device.device_id"))) || null;
}

export const BLOCKS = {
  device: {
    title: "Output device",
    summary: () => value(P("device.device_name")) || value(P("device.device_id")) || "none",
    build() {
      const options = deviceOptions().map((d) => ({
        value: d.id,
        label: `${d.name || d.id}${d.description && d.description !== d.name ? ` \u2014 ${d.description}` : ""}`,
      }));
      const changed = value(P("device.device_id")) !== bus().device.device_id;
      const curId = value(P("device.device_id"));
      const curCaps = capsByDevice.get(curId) || null;
      const curDev = deviceOptions().find((d) => d.id === curId);
      const scanBtn = h(
        "button",
        {
          class: "btn btn-sm",
          type: "button",
          id: "btn-scan-audio-devices",
          onclick: async () => {
            scanBtn.disabled = true;
            scanBtn.textContent = "Scanning\u2026";
            try {
              resetAudioInfo();
              capsByDevice.clear();
              const devs = await loadDevices();
              const id = value(P("device.device_id"));
              if (id) {
                const c = await loadCaps(id);
                capsByDevice.set(id, c || {});
              }
              toast(`Found ${devs.length} playback device(s)`);
              window.dispatchEvent(new CustomEvent("hydra:audio-rescanned"));
            } catch (err) {
              toast(`Scan failed: ${err.message}`, "error");
            } finally {
              scanBtn.disabled = false;
              scanBtn.textContent = "Scan devices & capabilities";
            }
          },
        },
        "Scan devices & capabilities"
      );
      const capsLine = curCaps && (curCaps.supported_rates?.length || curCaps.supported_bit_depths?.length)
        ? `Rates: ${(curCaps.supported_rates || []).map((r) => `${r / 1000} kHz`).join(", ") || "unknown"} \u00b7 Bits: ${(curCaps.supported_bit_depths || []).map((b) => `${b}-bit`).join(", ") || "unknown"}${curDev?.mixers?.length ? ` \u00b7 Mixers: ${curDev.mixers.join(", ")}` : ""}`
        : "";
      return block({
        id: "device",
        title: "Output device",
        summary: BLOCKS.device.summary(),
        basic: [
          select("device.device_id", "DAC / output", options, {
            onChange(id) {
              const dev = deviceOptions().find((d) => d.id === id);
              setValue(P("device.device_name"), dev?.name || id);
            },
          }),
          h(
            "div",
            { class: "field" },
            h("div", { class: "buttons" }, scanBtn),
            capsLine ? h("p", { class: "muted small", id: "audio-caps-summary" }, capsLine) : null
          ),
        ],
        notes: changed ? [h("p", { class: "note warn" }, "Changing the device resets the volume to the power-on level.")] : [],
      });
    },
  },
  resample: {
    title: "Resampling",
    summary: () =>
      value(P("device.resample_enabled"))
        ? `${rateLabel(value(P("device.resample_rate")))} / ${value(P("device.resample_bit_depth"))}-bit`
        : "Off (bit-perfect)",
    build() {
      const caps = currentCaps();
      const rates = caps?.supported_rates || [];
      const bits = caps?.supported_bit_depths || [];
      const rateOpts = RATES.map((r) => {
        const ok = !rates.length || rates.includes(r);
        return { value: r, disabled: !ok, label: `${rateLabel(r)}${!ok ? " (unsupported)" : r === caps?.recommended_rate ? " \u2605 recommended" : ""}` };
      });
      const bitOpts = BITS.map((b) => {
        const ok = !bits.length || bits.includes(b);
        return { value: b, disabled: !ok, label: `${b}-bit${!ok ? " (unsupported)" : b === caps?.recommended_bit_depth ? " \u2605 recommended" : ""}` };
      });
      const on = value(P("device.resample_enabled"));
      return block({
        sections: ["outputs.bus1.device"],
        id: "resample",
        title: "Resampling",
        summary: BLOCKS.resample.summary(),
        basic: [
          toggle("device.resample_enabled", "Resample to a fixed rate", {
            hint: "Off keeps playback bit-perfect when nothing else needs DSP. On converts every source to the rate and depth below.",
          }),
          select("device.resample_rate", "Sample rate", rateOpts, { disabled: !on }),
          select("device.resample_bit_depth", "Bit depth", bitOpts, { disabled: !on }),
        ],
        advanced: [
          select("device.resample_algorithm", "Resampler algorithm", ALGOS.map(([v, l]) => ({ value: v, label: l })), { advanced: true, disabled: !on }),
          toggle("device.dither_24bit_spdif", "24-bit dither for S/PDIF and Toslink", {
            advanced: true,
            hint: "S/PDIF and Toslink carry at most 24 bits; TPDF dither avoids truncation noise. Only used in DSP mode.",
          }),
          number("device.dsp_headroom_db", "DSP headroom", { min: 0, max: 12, step: 0.5, unit: "dB", advanced: true, hint: "Digital headroom kept free when resampling or EQ/FIR is active, so inter-sample overs are not clipped." }),
        ],
      });
    },
  },
  eq: {
    title: "Room EQ",
    summary: () => {
      if (!value(P("eq_enabled"))) return "Off";
      const id = value(P("eq_preset_id"));
      return state.config?.eq_presets?.find((p) => p.id === id)?.name || "No preset selected";
    },
    build() {
      const presets = state.config?.eq_presets || [];
      const options = [{ value: "", label: presets.length ? "\u2014 none \u2014" : "No presets yet" }, ...presets.map((p) => ({ value: p.id, label: p.name }))];
      return block({
        id: "eq",
        title: "Room EQ / FIR",
        summary: BLOCKS.eq.summary(),
        basic: [
          toggle("eq_enabled", "Apply Room EQ", { disabled: !presets.length }),
          select("eq_preset_id", "Preset", options, {
            disabled: !presets.length,
          }),
        ],
        notes: presets.length
          ? []
          : [h("p", { class: "note" }, "No presets yet. Make one with the ", h("a", { href: "#/calibrate/room-eq" }, "Room EQ wizard"), ".")],
      });
    },
  },
  volume: {
    title: "Volume",
    summary: () => {
      const mode = value(P("volume.mode"));
      return mode === "disabled" ? "Disabled (0 dB pass-through)" : `${mode}, max ${value(P("volume.max_volume"))}%`;
    },
    build() {
      const mode = value(P("volume.mode"));
      const dev = deviceOptions().find((d) => d.id === value(P("device.device_id")));
      const mixers = dev?.mixers || [];
      const mixerOpts = [...new Set([value(P("volume.hardware_mixer_name")), ...mixers].filter(Boolean))].map((m) => ({ value: m, label: m }));
      const usbDisabled = mode === "disabled" && /usb/i.test(dev?.device_type || "");
      const unlimited = mode === "disabled";
      return block({
        sections: ["outputs.bus1.volume"],
        id: "volume",
        title: "Volume",
        summary: BLOCKS.volume.summary(),
        basic: [
          select("volume.mode", "Control", [
            { value: "disabled", label: "Disabled \u2014 0 dB pass-through" },
            { value: "hardware", label: "Hardware mixer (DAC)" },
            { value: "software", label: "Software (CamillaDSP)" },
          ]),
          number("volume.max_volume", "Maximum volume", { min: 1, max: 100, unit: "%", disabled: mode === "disabled", hint: "Starts at 70%; you can raise it to 100%. Switching between hardware and software, or to a linear curve, lowers it to a safe value again." }),
          number("volume.power_on_volume", "Power-on volume", { min: 0, max: 100, unit: "%", disabled: mode === "disabled" }),
        ],
        advanced: [
          select("volume.curve", "Curve", [{ value: "logarithmic", label: "Logarithmic" }, { value: "linear", label: "Linear" }], { advanced: true, disabled: mode === "disabled" }),
          number("volume.step_size", "Step size", { min: 1, max: 20, unit: "%", advanced: true, disabled: mode === "disabled" }),
          mixerOpts.length
            ? select("volume.hardware_mixer_name", "Hardware mixer name", mixerOpts, { advanced: true, disabled: mode !== "hardware" })
            : text("volume.hardware_mixer_name", "Hardware mixer name", { advanced: true, disabled: mode !== "hardware" }),
        ],
        notes: [
          ...(unlimited
            ? [h("p", { class: "note warn", id: "volume-disabled-warning" }, usbDisabled
                ? "Volume is disabled: Hydra Sound sends full-scale audio with no limiter. Set the maximum listening level downstream, on your preamp, amplifier or receiver, before you play anything. You will be asked to confirm before this USB DAC unmutes."
                : "Volume is disabled: Hydra Sound sends full-scale audio with no limiter. Set the maximum listening level downstream, on your preamp, amplifier or receiver, before you play anything.")]
            : []),
          ...hardCapNote(mode),
        ],
      });
    },
  },
};

// OS-level cap from the HYDRA_HARD_MAX_VOLUME environment variable (same notice as the classic UI).
function hardCapNote(mode) {
  const hard = state.status?.hard_max_volume;
  if (hard == null) return [];
  const eff = state.status?.effective_max_volume ?? hard;
  const text =
    mode === "disabled"
      ? `OS hard limit active: ${hard}%. It applies when volume control is Hardware or Software.`
      : `OS hard limit active: ${hard}% (effective max: ${eff}%). Set by HYDRA_HARD_MAX_VOLUME on the box; a higher Maximum volume has no effect.`;
  return [h("p", { class: "note", id: "vol-hardcap-note" }, text)];
}

function pathSummary() {
  const st = state.status;
  if (!st) return { cls: "", text: "Checking the signal path\u2026" };
  if (!st.dsp_active) return { cls: "good", text: "No processing: audio goes straight to the DAC (bit-perfect for lossless sources)." };
  const labels = (bus()?.chain || []).map((b) => b.label);
  return { cls: "dsp", text: `DSP active (64-bit float): ${[...new Set(labels)].join(" \u2192 ") || "processing"}.` };
}

export function mount(el) {
  const body = h("div", { class: "blocks" });
  const summary = h("div", { class: "pathsummary", id: "path-summary" });
  const yamlBox = h("div", { class: "yaml" });
  const frHost = h("div", { class: "blocks", id: "focusrite-host" });
  const mcHost = h("div", { class: "blocks", id: "mc-host" });
  const monHost = h("div", { class: "blocks", id: "monitor-host" });
  const profHost = h("div", { class: "blocks", id: "profiles-host" });
  clear(el, h("h2", {}, "Output & DSP"), summary, frHost, body, profHost, mcHost, monHost, yamlBox);
  const renderFocusrite = featureAvailable("focusrite") ? mountInterfaces(frHost) : () => {};
  // DSP profiles (Music / Home Theater): any box with an output, not on a rear slave.
  const renderProfiles =
    featureAvailable("output_dsp") && state.config?.system?.node_role !== "slave_dba" ? mountProfiles(profHost) : () => {};
  // Multichannel needs CamillaDSP and a real output; not offered on a rear slave or AES67 bridge.
  const mcAvailable = () => featureAvailable("output_dsp") && featureAvailable("room_eq") && state.config?.system?.node_role !== "slave_dba";
  const renderMc = mcAvailable() ? mountMultichannel(mcHost) : () => {};
  const stopMonitor = featureAvailable("focusrite") ? mountMonitor(monHost) : () => {};
  let yamlShown = false;

  function renderBlocks() {
    rerender(body, (target) => clear(target, BLOCK_IDS.filter(blockAvailable).map((id) => BLOCKS[id].build())));
    const dev = value(P("device.device_id"));
    if (dev && !capsByDevice.has(dev)) {
      loadCaps(dev).then((c) => {
        capsByDevice.set(dev, c || {});
        renderBlocks();
      });
    }
  }

  function renderSummary() {
    const s = pathSummary();
    summary.className = `pathsummary ${s.cls}`;
    summary.textContent = s.text;
  }

  async function renderYaml() {
    clear(yamlBox);
    const btn = h("button", { class: "btn", id: "yaml-btn" }, yamlShown ? "Hide generated CamillaDSP YAML" : "View generated CamillaDSP YAML");
    btn.addEventListener("click", () => {
      yamlShown = !yamlShown;
      renderYaml();
    });
    yamlBox.append(btn);
    if (!yamlShown) return;
    const pre = h("pre", { class: "yamltext" }, "Loading\u2026");
    yamlBox.append(h("p", { class: "muted small" }, "Generated from the saved settings (pending changes are not included). While playback is bit-perfect, CamillaDSP is bypassed and this is not running."), pre);
    try {
      pre.textContent = state.config?.multichannel?.enabled
        ? await get("/api/v2/multichannel/camilladsp.yml?input=input_a")
        : await get("/api/v2/outputs/bus1/camilladsp.yml");
    } catch (err) {
      pre.textContent = `Could not load: ${err.message}`;
    }
  }

  let lastCap = `${state.status?.hard_max_volume ?? ""}/${state.status?.effective_max_volume ?? ""}`;
  resetAudioInfo(); // card numbers change at a restart: never offer a list read earlier
  loadDevices().then(renderBlocks);
  renderBlocks();
  renderSummary();
  renderYaml();
  const onRescan = () => {
    renderBlocks();
    renderFocusrite();
  };
  window.addEventListener("hydra:audio-rescanned", onRescan);
  const off = subscribe((kind) => {
    if (kind === "config" || kind === "pending") {
      renderBlocks();
      renderSummary();
      if (!mcHost.contains(document.activeElement) || document.activeElement === document.body) renderMc();
      if (kind === "config" && yamlShown) renderYaml();
      if (kind === "config" && !profHost.contains(document.activeElement)) renderProfiles();
    } else if (kind === "status") {
      renderSummary();
      const cap = `${state.status?.hard_max_volume ?? ""}/${state.status?.effective_max_volume ?? ""}`;
      if (cap !== lastCap) {
        lastCap = cap;
        renderBlocks();
      }
    }
  });
  return () => {
    window.removeEventListener("hydra:audio-rescanned", onRescan);
    stopMonitor();
    off();
  };
}
