// The line input as one card: what is connected, and a single On / Off switch. Everything here
// takes effect at once (no Apply), because it switches what is playing.

import { get, post } from "../../core/api.js";
import { clear, h, toast } from "../../core/dom.js";
import { clearPending } from "../../core/pending.js";
import { refreshConfig } from "../../core/store.js";

let view = null; // GET /api/v2/line-input
let error = "";
let busy = false;
let hosts = new Set();

export async function pollLineInput() {
  if (busy) return;
  try {
    const next = await get("/api/v2/line-input");
    if (JSON.stringify(next) === JSON.stringify(view)) return;
    view = next;
  } catch {
    return; // keep the last reading; the next poll retries
  }
  paint();
}

async function send(change) {
  busy = true;
  error = "";
  paint();
  try {
    const res = await post("/api/v2/line-input", change);
    error = res.error || "";
    view = res;
  } catch (err) {
    error = err.message;
  }
  busy = false;
  clearPending((p) => p.startsWith("renderers.usb_input."));
  try {
    await refreshConfig();
  } catch {
    /* the next config push brings it */
  }
  if (error) toast(error, "error");
  paint();
}

const pick = (id, label, options, current, onchange, disabled = false, hint = "") =>
  h(
    "label",
    { class: "field" },
    h("span", { class: "field-label" }, label),
    h("select", { id, disabled: busy || disabled, onchange: (e) => onchange(e.target.value) }, options.map(([v, text]) => h("option", { value: v, selected: String(v) === String(current) }, text))),
    hint ? h("span", { class: "muted small" }, hint) : null
  );

function draw(host) {
  if (!view) return clear(host, h("p", { class: "muted small" }, "Looking for inputs\u2026"));
  const dev = view.devices.find((d) => d.id === view.device_id);
  const port = dev?.ports.find((p) => p.id === view.port);
  const box = h("input", { type: "checkbox", id: "line-on", checked: view.on, disabled: busy || (!view.available && !view.on), onchange: (e) => send({ on: e.target.checked }) });
  box.checked = view.on;
  clear(
    host,
    h(
      "div",
      { class: "line-switch" },
      h("label", { class: "field" }, h("span", { class: "field-label" }, "Line input"), h("span", { class: "switch" }, box, h("span", { class: "slider" }))),
      h("div", { id: "line-text", role: "status" }, busy ? "Working\u2026" : view.text)
    ),
    error ? h("p", { class: "note bad", id: "line-error" }, error) : null,
    h(
      "div",
      { class: "fields" },
      pick("line-device", "Device", view.devices.length ? [...(dev ? [] : [["", "Choose a device"]]), ...view.devices.map((d) => [d.id, d.name])] : [["", "Nothing connected"]], view.device_id, (v) => v && send({ device_id: v }), !view.devices.length),
      dev?.ports.length ? pick("line-port", "What's connected?", dev.ports.map((p) => [p.id, p.label]), view.port, (v) => send({ port: v }), false, port?.hint || "") : null,
      dev?.rates.length ? pick("line-rate", port?.kind === "spdif" ? "Rate of the digital source" : "Sample rate", (dev.rates.includes(view.sample_rate) ? dev.rates : [view.sample_rate, ...dev.rates]).map((r) => [r, `${r / 1000} kHz`]), view.sample_rate, (v) => send({ sample_rate: Number(v) }), Boolean(view.rate_locked), view.rate_locked) : null
    )
  );
}

function paint() {
  for (const host of [...hosts]) {
    if (!host.isConnected && host.dataset.shown) hosts.delete(host);
    else draw(host);
  }
}

/** The card's content, redrawn in place while it is on the page. */
export function lineInputControls() {
  hosts = new Set([...hosts].filter((x) => x.isConnected));
  const host = h("div", { class: "line-input", id: "line-input" });
  hosts.add(host);
  draw(host);
  requestAnimationFrame(() => { host.dataset.shown = "1"; });
  return host;
}
