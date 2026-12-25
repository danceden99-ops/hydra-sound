// Live Listen controls. These apply instantly (no Apply bar), as the design calls for.
// Each factory returns {el, update(status)}; update() changes text/values in place.

import { ApiError, get, post, put } from "../../core/api.js";
import { h, toast } from "../../core/dom.js";
import { refreshConfig, state, featureAvailable } from "../../core/store.js";

const errText = (err) => (err instanceof ApiError ? err.message : String(err));

export function volumeControl() {
  if (!featureAvailable("volume")) return null;
  const label = h("span", { class: "vol-value", id: "vol-value" }, "--");
  const slider = h("input", { type: "range", id: "vol-slider", min: 0, max: 100, step: 1, value: 0, "aria-label": "Volume" });
  const mute = h("button", { class: "btn", id: "btn-mute", type: "button" }, "Mute");
  const badge = h("span", { class: "badge", id: "vol-badge" }, "");
  const hardcap = h("p", { class: "muted small", id: "vol-hardcap", hidden: true }, "");
  let dragging = false;
  let timer = null;
  let inFlight = false;
  let queued = null;

  async function send(v) {
    if (inFlight) {
      queued = v;
      return;
    }
    inFlight = true;
    try {
      await post("/api/volume/set", { volume: v });
    } catch (err) {
      toast(`Volume: ${errText(err)}`, "error");
    }
    inFlight = false;
    if (queued !== null) {
      const next = queued;
      queued = null;
      send(next);
    }
  }

  slider.addEventListener("pointerdown", () => (dragging = true));
  slider.addEventListener("input", () => {
    dragging = true;
    label.textContent = `${slider.value}%`;
    clearTimeout(timer);
    timer = setTimeout(() => send(Number(slider.value)), 120);
  });
  slider.addEventListener("change", () => {
    clearTimeout(timer);
    send(Number(slider.value));
    setTimeout(() => (dragging = false), 400);
  });
  mute.addEventListener("click", async () => {
    try {
      await post("/api/volume/mute");
    } catch (err) {
      toast(`Mute: ${errText(err)}`, "error");
    }
  });

  const el = h("div", { class: "livevol" }, h("div", { class: "livevol-row" }, mute, slider, label), badge, hardcap);

  function update(status) {
    if (!status) return;
    const v = status.volume || {};
    const disabled = v.mode === "disabled";
    const fixed = status.dsp_profile?.fixed_volume;
    slider.disabled = disabled || fixed != null;
    mute.disabled = disabled;
    const effMax = status.effective_max_volume ?? v.max_volume ?? 100;
    slider.max = effMax;
    // Same notice as the classic UI: the OS-level HYDRA_HARD_MAX_VOLUME caps every volume path.
    const hard = status.hard_max_volume;
    const capText = [
      fixed != null ? `Volume fixed at ${fixed}% for this profile: set the loudness on the AVR.` : "",
      hard != null ? `OS hard limit active: ${hard}% (effective max: ${effMax}%)` : "",
    ].filter(Boolean).join(" ");
    slider.title = capText;
    hardcap.textContent = capText;
    hardcap.hidden = !capText;
    if (!dragging) {
      slider.value = v.current_volume ?? 0;
      label.textContent = v.muted ? "MUTED" : `${v.current_volume}%`;
    }
    mute.textContent = v.muted ? "Unmute" : "Mute";
    mute.classList.toggle("btn-danger", Boolean(v.muted));
    badge.textContent = status.usb_safety_muted ? "MUTED (USB SAFETY)" : disabled ? "Volume disabled (0 dB)" : v.mode;
    badge.classList.toggle("bad", Boolean(status.usb_safety_muted));
  }
  update(state.status);
  return { el, update };
}

export function eqQuickSelect() {
  if (!featureAvailable("room_eq")) return null;
  const sel = h("select", { id: "eq-quick", "aria-label": "Room EQ preset" });
  const el = h("label", { class: "eqquick" }, h("span", {}, "Room EQ"), sel);
  let busy = false;

  function fill() {
    const presets = state.config?.eq_presets || [];
    const st = state.status?.eq;
    sel.replaceChildren(
      h("option", { value: "" }, "Off"),
      ...presets.map((p) => h("option", { value: p.id }, p.name))
    );
    sel.value = st?.enabled && st.active_preset_id ? st.active_preset_id : "";
    el.hidden = presets.length === 0;
  }

  sel.addEventListener("change", async () => {
    const id = sel.value;
    busy = true;
    try {
      await put("/api/eq", {
        enabled: id !== "",
        active_preset_id: id || state.status?.eq?.active_preset_id || null,
        presets: state.config.eq_presets,
      });
      await refreshConfig();
    } catch (err) {
      toast(`Room EQ: ${errText(err)}`, "error");
    }
    busy = false;
    fill();
  });

  fill();
  return {
    el,
    update() {
      if (!busy && document.activeElement !== sel) fill();
    },
    refill: fill,
  };
}

export function profileQuickSelect() {
  // DSP profile (Music / Home Theater ...). Hidden until profiles are turned on in Output & DSP.
  const sel = h("select", { id: "profile-quick", "aria-label": "DSP profile" });
  const el = h("label", { class: "eqquick", hidden: true }, h("span", {}, "Profile"), sel);
  let busy = false;
  let sig = "";

  function fill() {
    const p = state.status?.dsp_profile;
    el.hidden = !p?.enabled;
    if (!p?.enabled) return;
    const next = JSON.stringify(p.profiles);
    if (next !== sig) {
      sig = next;
      sel.replaceChildren(...p.profiles.map((x) => h("option", { value: x.id }, x.name)));
    }
    sel.value = p.active_id;
    el.title = (p.warnings || []).join("\n");
  }

  sel.addEventListener("change", async () => {
    busy = true;
    sel.disabled = true;
    try {
      const res = await post("/api/v2/profiles/activate", { id: sel.value });
      if (state.status) state.status.dsp_profile = res.status;
      await refreshConfig();
      for (const w of res.status?.warnings || []) toast(w, "warn");
    } catch (err) {
      toast(`Profile: ${errText(err)}`, "error");
    }
    sel.disabled = false;
    busy = false;
    fill();
  });

  fill();
  return {
    el,
    update() {
      if (!busy && document.activeElement !== sel) fill();
    },
  };
}

export function releaseLockButton() {
  const btn = h("button", { class: "btn", id: "btn-release-lock", type: "button", hidden: true }, "Release input lock");
  btn.addEventListener("click", async () => {
    try {
      await post("/api/stream/release");
      toast("Input lock released");
    } catch (err) {
      toast(`Release: ${errText(err)}`, "error");
    }
  });
  return {
    el: btn,
    update(status) {
      btn.hidden = !status?.input_priority_locked;
    },
  };
}

/** One press between music and movies, where the line input is the ADAT feed from a second 16i16. */
export function movieSwitch() {
  const btn = h("button", { class: "btn", type: "button", id: "btn-movies", hidden: true });
  let on = false;
  let busy = false;
  let asked = 0;
  const wanted = () => featureAvailable("usb_input") && String(state.config?.renderers?.usb_input?.input_port || "").startsWith("adat");

  function paint(view) {
    on = Boolean(view.on);
    btn.textContent = on ? "Switch to music" : "Switch to movies";
    btn.hidden = false;
  }

  async function refresh() {
    if (!wanted()) {
      btn.hidden = true;
      return;
    }
    if (busy || Date.now() - asked < 5000) return;
    asked = Date.now();
    try {
      paint(await get("/api/v2/line-input"));
    } catch {
      btn.hidden = true;
    }
  }

  /** What to warn about before movies start at the music's volume, or "". */
  function levelWarning() {
    const v = state.status?.volume || {};
    if (v.mode === "disabled") return "";
    const pc = state.config?.profiles || {};
    const movie = (pc.profiles || []).find((x) => x.id === pc.input_map?.analog);
    if (pc.enabled && movie?.fixed_volume != null) return "";
    return `Movies will play at the current volume, ${v.current_volume}%. No fixed movie volume is set (Configure, Output & DSP, DSP profiles).\n\nSwitch anyway?`;
  }

  btn.addEventListener("click", async () => {
    const warning = on ? "" : levelWarning();
    if (warning && !window.confirm(warning)) return;
    busy = true;
    btn.disabled = true;
    try {
      const res = await post("/api/v2/line-input", { on: !on });
      if (res.error) toast(res.error, "error");
      paint(res);
      await refreshConfig();
    } catch (err) {
      toast(`Switch: ${errText(err)}`, "error");
    }
    btn.disabled = false;
    busy = false;
  });

  refresh();
  return { el: btn, update: refresh };
}
