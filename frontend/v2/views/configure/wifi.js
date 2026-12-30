// Network & sync extras that act immediately: Wi-Fi (scan, connect, radio, band, power saving)
// and OS-level PTP tuning. They sit beside the Apply-bar settings but are not part of it,
// because each one reconfigures the radio or the OS the moment it is used.

import { get, post } from "../../core/api.js";
import { actionButton, card, errText, every } from "../../core/actions.js";
import { clear, h, toast } from "../../core/dom.js";
import { state } from "../../core/store.js";

export function mountWifi(host) {
  const stops = [];
  let radio = null;
  let ps = null;
  let nets = [];
  let scanning = false;
  let connecting = false;
  let draft = { ssid: "", password: "" };
  const msg = h("p", { class: "muted small", id: "wifi-msg", "aria-live": "polite" });

  async function loadStatus() {
    try {
      [radio, ps] = await Promise.all([get("/api/network/wifi/radio"), get("/api/network/wifi/power-save")]);
    } catch (err) {
      radio = { error: errText(err) };
    }
    paint();
  }

  function paint() {
    const focused = host.contains(document.activeElement) && /^(INPUT|SELECT)$/.test(document.activeElement.tagName);
    if (focused) return; // never rebuild under the user's cursor
    if (!radio) return clear(host);
    if (radio.error) return clear(host, card("wifi", "Wi-Fi", "unavailable", h("p", { class: "note warn" }, radio.error)));
    if (!radio.available) return clear(host, card("wifi", "Wi-Fi", "no adapter", h("p", { class: "muted" }, "This box has no Wi-Fi adapter, or NetworkManager is not managing it.")));
    const cfgNet = state.config?.network || {};
    const ssid = h("input", { type: "text", id: "wifi-ssid", value: draft.ssid || cfgNet.wifi_ssid || "", placeholder: "Network name", "aria-label": "Network name" });
    const pass = h("input", { type: "password", id: "wifi-pass", autocomplete: "new-password", placeholder: cfgNet.wifi_password ? "saved \u2014 type to replace" : "password (empty for open networks)", "aria-label": "Wi-Fi password" });
    ssid.addEventListener("input", () => (draft.ssid = ssid.value));
    pass.addEventListener("input", () => (draft.password = pass.value));
    const list = nets.map((n) => {
      const b = h("button", { class: "btn", type: "button", dataset: { ssid: n.ssid }, onclick: () => { draft.ssid = n.ssid; paint(); } }, `${n.ssid}  ${n.signal}%  ${n.security}`);
      return h("li", {}, b);
    });
    const band = h("select", { id: "wifi-band", "aria-label": "Band" }, [["auto", "Auto"], ["2.4ghz", "2.4 GHz"], ["5ghz", "5 GHz"]].map(([v, l]) => h("option", { value: v, selected: v === radio.band }, l)));
    band.addEventListener("change", async () => {
      try {
        const res = await post("/api/network/wifi/band", { band: band.value });
        if (res.ok === false) throw new Error(res.error || "Could not set the band");
        toast(`Band set to ${band.value}`);
      } catch (err) {
        toast(errText(err), "error");
      }
      loadStatus();
    });
    const on = Boolean(radio.wifi_enabled);
    clear(host, card("wifi", "Wi-Fi", on ? radio.connection_name || "on" : "off",
      h("div", { class: "buttons" },
        actionButton(on ? "Turn Wi-Fi off" : "Turn Wi-Fi on", async () => {
          if (on && !window.confirm("Turn Wi-Fi off? If this page is using Wi-Fi it will lose its connection.")) return;
          const res = await post("/api/network/wifi/radio", { enabled: !on });
          if (res.ok === false) throw new Error(res.error || "Failed");
          await loadStatus();
        }, { id: "wifi-radio" }),
        h("label", { class: "inline" }, "Band ", band),
        ps?.available
          ? actionButton(ps.enabled ? "Power saving: on (turn off)" : "Power saving: off (turn on)", async () => {
              const res = await post("/api/network/wifi/power-save", { enabled: !ps.enabled });
              if (res.ok === false) throw new Error(res.error || "Failed");
              await loadStatus();
            }, { id: "wifi-ps", title: "Power saving can cause audio drop-outs on Wi-Fi; off is usually better for playback." })
          : null),
      h("div", { class: "buttons" },
        actionButton(scanning ? "Scanning\u2026" : "Scan for networks", async () => {
          scanning = true;
          try {
            nets = await get("/api/network/wifi/scan");
          } finally {
            scanning = false;
            paint();
          }
        }, { id: "wifi-scan" })),
      list.length ? h("ul", { class: "nodes", id: "wifi-list" }, list) : null,
      h("div", { class: "buttons" }, ssid, pass,
        actionButton("Connect", async () => {
          if (!ssid.value.trim()) throw new Error("Choose or type a network name first");
          if (!window.confirm(`Connect to ${ssid.value.trim()}?\n\nIf this page is using Wi-Fi, it will lose its connection and the box may get a new address.`)) return;
          connecting = true;
          const res = await post("/api/network/wifi/connect", { ssid: ssid.value.trim(), password: pass.value || "********", country: cfgNet.wifi_country || "US" });
          connecting = false;
          draft = { ssid: "", password: "" };
          msg.textContent = res.ok === false ? `Failed: ${res.error || res.message || "could not connect"}` : res.message || "Connected.";
          loadStatus();
        }, { id: "wifi-connect", kind: "btn-primary" })),
      msg,
      h("p", { class: "muted small" }, "The Wi-Fi password is stored on the box and never shown again.")));
  }

  stops.push(every(loadStatus, 10000));
  return () => stops.forEach((s) => s());
}

export function mountPtpTuning(host) {
  function paint() {
    const ptp = state.config?.ptp;
    if (!ptp) return;
    const on = h("input", { type: "checkbox", id: "ptp-os-tuning", checked: Boolean(ptp.os_ptp_tuning_enabled) });
    const bt = h("input", { type: "checkbox", id: "ptp-os-wifibt", checked: Boolean(ptp.disable_wifi_bt_overlays) });
    const out = h("p", { class: "muted small", id: "ptp-os-out", "aria-live": "polite" });
    clear(host, card("ptp-os", "PTP operating-system tuning", "applies immediately",
      h("p", { class: "muted small" }, "Kernel and network settings that keep PTP accurate (hardware timestamping, interrupt handling). Needs a reboot to take full effect. Network time needs no setting: Hydra turns it off only on a rear or sub box while PTP sets its clock."),
      h("div", { class: "fields" },
        h("label", { class: "field" }, h("span", { class: "field-label" }, "Tune the OS for PTP"), h("span", { class: "switch" }, on, h("span", { class: "slider" }))),
        h("label", { class: "field" }, h("span", { class: "field-label" }, "Turn off Wi-Fi and Bluetooth overlays"), h("span", { class: "switch" }, bt, h("span", { class: "slider" })))),
      actionButton("Apply OS tuning", async () => {
        if (!window.confirm("Apply the PTP operating-system tuning now?")) return;
        const res = await post("/api/dba/os-tuning", { enabled: on.checked, interface: ptp.interface, disable_wifi_bt: bt.checked });
        const lines = [...(res.changes || []), ...(res.warnings || []).map((w) => `Warning: ${w}`)];
        out.textContent = [res.reboot_required ? "A reboot is needed." : "Done.", ...lines].join(" ");
      }, { id: "ptp-os-apply" }),
      out));
  }
  paint();
}
