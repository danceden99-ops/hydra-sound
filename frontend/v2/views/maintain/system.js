// Maintain -> System: software source, OS options, SSH and power.

import { get, post, put } from "../../core/api.js";
import { actionButton, card, errText } from "../../core/actions.js";
import { clear, h, toast } from "../../core/dom.js";
import { block, select, text } from "../../core/forms.js";
import { rerender } from "../../core/render.js";
import { value } from "../../core/pending.js";
import { subscribe } from "../../core/store.js";

export function mount(root) {
  const repo = h("div", { class: "blocks", id: "system-repo" });
  const os = h("div", { id: "system-os" });
  const ssh = h("div", { id: "system-ssh" });
  const power = h("div", { id: "system-power" });
  clear(root, h("h2", {}, "System"), h("div", { class: "blocks" }, repo, os, ssh, power));

  // ---- software source (Apply bar)
  function buildRepo(target = repo) {
    clear(target, block({
      sections: ["system"],
      id: "repo",
      title: "Software source and system",
      summary: `${value("system.github_repo") || "no repository"} \u00b7 ${value("system.length_unit") === "m" ? "meters" : "feet"}`,
      basic: [
        text("@system.github_repo", "GitHub repository", { hint: "owner/name that Updates reads releases from. Empty turns release checks off." }),
        select("@system.length_unit", "Length unit", [{ value: "ft", label: "Feet (ft)" }, { value: "m", label: "Meters (m)" }], { hint: "Used for the room dimensions in the DBA wizard. Feet is the default; values are stored in meters." }),
      ],
    }));
  }
  buildRepo();

  // ---- OS optimizations (live action: it changes boot and OS settings)
  (async () => {
    let cur;
    try {
      cur = (await get("/api/config")).os_optimizations;
    } catch (err) {
      return clear(os, card("os", "Operating-system tuning", "unavailable", h("p", { class: "note warn" }, errText(err))));
    }
    const boxes = {};
    const row = (key, label, hint) => {
      boxes[key] = h("input", { type: "checkbox", id: `os-${key}`, checked: Boolean(cur[key]) });
      return h("label", { class: "field" }, h("span", { class: "field-label" }, label), h("span", { class: "switch" }, boxes[key], h("span", { class: "slider" })), h("span", { class: "muted small" }, hint));
    };
    const out = h("p", { class: "muted small", id: "os-out", "aria-live": "polite" });
    clear(os, card("os", "Operating-system tuning", "applies immediately",
      h("div", { class: "fields" },
        row("disable_wifi_bt", "Turn off Wi-Fi and Bluetooth", "For a wired-only box. Bluetooth and Wi-Fi stop working."),
        row("zram_enabled", "Compressed swap in RAM (zram)", cur.zram_active ? "Active now." : "Not active now."),
        row("headless_gpu_mem", "Minimal GPU memory", cur.has_pi_boot_config ? "Frees RAM on a box with no screen. Needs a reboot." : "Only applies on a Raspberry Pi.")),
      actionButton("Save OS tuning", async () => {
        if (!window.confirm("Apply these operating-system settings now?")) return;
        const res = await put("/api/system/os-optimizations", Object.fromEntries(Object.keys(boxes).map((k) => [k, boxes[k].checked])));
        out.textContent = [res.ok ? "Saved." : "Some settings could not be applied.", ...(res.changes || []), ...(res.warnings || []).map((w) => `Warning: ${w}`), res.reboot_required ? "A reboot is needed." : ""].filter(Boolean).join(" ");
        toast(res.ok ? "OS tuning saved" : "OS tuning partly failed", res.ok ? "info" : "error");
      }, { id: "os-save", kind: "btn-primary" }),
      out));
  })();

  // ---- SSH
  async function loadSsh() {
    let st;
    try {
      st = await get("/api/system/ssh");
    } catch (err) {
      return clear(ssh, card("ssh", "SSH access", "unavailable", h("p", { class: "note warn" }, errText(err))));
    }
    if (!st.supported) return clear(ssh, card("ssh", "SSH access", "not available", h("p", { class: "muted" }, st.message || "SSH cannot be managed on this system.")));
    const user = h("select", { id: "ssh-user", "aria-label": "User" }, (st.users || []).map((u) => h("option", { value: u, selected: u === st.default_user }, u)));
    const pw = h("input", { type: "password", id: "ssh-pass", autocomplete: "new-password", placeholder: "new password", "aria-label": "New password" });
    clear(ssh, card("ssh", "SSH access", st.enabled ? "On" : "Off",
      h("p", { class: "muted small" }, st.enabled ? "Anyone on the network who knows a password can log in. Turn it off when you are done." : "Off. Turn it on to log in from a computer for maintenance."),
      h("div", { class: "buttons" },
        actionButton(st.enabled ? "Turn SSH off" : "Turn SSH on", async () => {
          const res = await post("/api/system/ssh/toggle", { enabled: !st.enabled });
          if (res.ok === false) throw new Error(res.error || res.message || "Could not change SSH");
          await loadSsh();
        }, { id: "ssh-toggle" })),
      h("div", { class: "buttons" }, user, pw,
        actionButton("Set password", async () => {
          if (!pw.value) throw new Error("Type a password first");
          if (!window.confirm(`Set a new SSH password for ${user.value}?`)) return;
          const res = await post("/api/system/ssh/credentials", { username: user.value, password: pw.value });
          pw.value = "";
          if (res.ok === false) throw new Error(res.error || res.message || "Could not set the password");
          toast("Password set");
        }, { id: "ssh-setpw" }))));
  }
  loadSsh();

  // ---- power
  clear(power, card("power", "Power", "",
    h("p", { class: "muted small" }, "Playback stops. The program log is saved to disk first, also when it is kept in memory only. After a shutdown the box must be powered on by hand."),
    h("div", { class: "buttons" },
      actionButton("Reboot", async () => {
        if (!window.confirm("Reboot this box now?")) return;
        const res = await post("/api/system/power", { action: "reboot" });
        if (res.log_saved === false) toast("The log could not be saved to disk. The box reboots anyway.", "warn");
        toast("Rebooting\u2026 this page reconnects when the box is back");
      }, { id: "power-reboot" }),
      actionButton("Shut down", async () => {
        if (!window.confirm("Shut this box down now? You will have to switch it back on by hand.")) return;
        const res = await post("/api/system/power", { action: "shutdown" });
        if (res.log_saved === false) toast("The log could not be saved to disk. The box shuts down anyway.", "warn");
        toast("Shutting down\u2026");
      }, { id: "power-shutdown", kind: "btn-danger" }))));

  const off = subscribe((kind) => {
    if (kind === "pending" || kind === "config") rerender(repo, buildRepo);
  });
  return off;
}
