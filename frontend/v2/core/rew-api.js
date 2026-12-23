// Shared helper for connecting to a running REW Web Services instance (port 4735)
// from the calibration wizards.

import { ApiError, get } from "./api.js";
import { clear, h } from "./dom.js";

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

export function populateRewSelect(select, measurements, { optional = false } = {}) {
  const prev = select.value;
  clear(
    select,
    optional ? h("option", { value: "" }, "(none)") : null,
    measurements.map((m) => h("option", { value: m.uuid }, rewOptionLabel(m)))
  );
  if (prev && [...select.options].some((o) => o.value === prev)) {
    select.value = prev;
  }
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

  let lastUrl = "";
  let measurements = [];

  connectBtn.onclick = async () => {
    const raw = urlInput.value.trim() || "localhost:4735";
    saveRewUrl(urlInput.value.trim());
    connectBtn.disabled = true;
    status.textContent = "Connecting\u2026";
    try {
      const res = await get(`/api/rew/measurements?url=${encodeURIComponent(raw)}`);
      lastUrl = res.base_url;
      measurements = res.measurements || [];
      status.textContent = `Connected to ${lastUrl} (${measurements.length} measurement${measurements.length === 1 ? "" : "s"}).`;
      onLoaded?.(measurements, lastUrl);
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
      h("div", { class: "buttons" }, connectBtn, status)
    ),
    getUrl: () => lastUrl || urlInput.value.trim() || "localhost:4735",
    getMeasurements: () => measurements,
  };
}
