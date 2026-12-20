// Maintain -> System. Phase 3a holds the Interface switch; the rest of System stays in the
// classic interface until Phase 3c.

import { get, post, put } from "../../core/api.js";
import { actionButton, card, errText } from "../../core/actions.js";
import { clear, h, toast } from "../../core/dom.js";
import { block, text } from "../../core/forms.js";
import { rerender } from "../../core/render.js";
import { applyPending, revertPending } from "../../core/apply.js";
import { hasPending, value } from "../../core/pending.js";
import { getCalibration, ledger, ledgerItem, restoreAll } from "../../core/calibration.js";
import { refreshConfig, state, subscribe } from "../../core/store.js";

const COOKIE = "hydra_ui";
const YEAR = 60 * 60 * 24 * 365;

export function readDeviceChoice() {
  const m = document.cookie.match(/(?:^|;\s*)hydra_ui=(new|classic)\b/);
  return m ? m[1] : "follow";
}

export function writeDeviceChoice(choice) {
  if (choice === "follow") document.cookie = `${COOKIE}=; Path=/; Max-Age=0; SameSite=Lax`;
  else document.cookie = `${COOKIE}=${choice}; Path=/; Max-Age=${YEAR}; SameSite=Lax`;
}

/** Ask what to do with unsaved edits before leaving the page. Resolves true to continue. */
export async function settlePendingBeforeLeaving() {
  let temp = ledger();
  try {
    temp = (await getCalibration()).ledger; // fresh: the status frame can be a second old
  } catch {
    /* fall back to the last status frame */
  }
  if (temp.length) {
    const restore = window.confirm(
      `A calibration still has settings temporarily changed:\n\n${temp.map((e) => "\u2022 " + ledgerItem(e)).join("\n")}\n\n` +
        "OK = restore them now, then switch.\nCancel = switch anyway (the classic interface shows a banner until they are restored)."
    );
    if (restore) {
      const res = await restoreAll();
      if (!res.ok) return false;
    }
  }
  if (!hasPending()) return true;
  const apply = window.confirm("You have unapplied changes.\n\nOK = apply them now, then switch.\nCancel = choose again.");
  if (apply) {
    await applyPending();
    return !hasPending();
  }
  const discard = window.confirm("Discard the unapplied changes and switch?\n\nOK = discard, Cancel = stay here.");
  if (discard) revertPending();
  return discard;
}

export function mount(root) {
  const el = h("div", { id: "system-interface" });
  const repo = h("div", { class: "blocks", id: "system-repo" });
  const os = h("div", { id: "system-os" });
  const ssh = h("div", { id: "system-ssh" });
  const power = h("div", { id: "system-power" });
  clear(root, h("h2", {}, "System"), el, h("div", { class: "blocks" }, repo, os, ssh, power));
  const status = h("p", { class: "muted small", id: "ui-status", "aria-live": "polite" });

  function render() {
    const box = state.config?.system?.ui_preference || "classic";
    const dev = readDeviceChoice();
    const boxSel = h("select", { id: "ui-box" }, ["new", "classic"].map((v) => h("option", { value: v, selected: v === box }, v === "new" ? "New interface" : "Classic interface")));
    const devSel = h(
      "select",
      { id: "ui-device" },
      [["follow", "Follow the box default"], ["new", "New interface"], ["classic", "Classic interface"]].map(([v, l]) => h("option", { value: v, selected: v === dev }, l))
    );

    const saveBox = h("button", { class: "btn", id: "ui-save-box", type: "button" }, "Save box default");
    saveBox.addEventListener("click", async () => {
      try {
        await put("/api/config/system", { ui_preference: boxSel.value });
        await refreshConfig();
        toast("Box default saved");
      } catch (err) {
        toast(`Could not save: ${err.message}`, "error");
      }
    });

    const saveDev = h("button", { class: "btn btn-primary", id: "ui-save-device", type: "button" }, "Save and switch");
    saveDev.addEventListener("click", async () => {
      const choice = devSel.value;
      const target = choice === "follow" ? (state.config?.system?.ui_preference === "new" ? "/v2/" : "/classic/") : choice === "new" ? "/v2/" : "/classic/";
      if (!target.startsWith("/v2/") && !(await settlePendingBeforeLeaving())) return;
      writeDeviceChoice(choice);
      status.textContent = "Saved for this device.";
      if (target !== "/v2/") location.href = target;
    });

    clear(
      el,
      h(
        "section",
        { class: "block" },
        h("header", {}, h("h3", {}, "Interface"), h("span", { class: "summary" }, "Which web interface opens at the box address")),
        h(
          "div",
          { class: "block-body" },
          h("div", { class: "fields" },
            h("label", { class: "field" }, h("span", { class: "field-label" }, "Box default (all devices)"), boxSel, saveBox),
            h("label", { class: "field" }, h("span", { class: "field-label" }, "This device"), devSel, saveDev)
          ),
          h("p", { class: "muted small" }, "Both interfaces stay reachable at ", h("a", { href: "/classic/" }, "/classic/"), " and ", h("a", { href: "/v2/" }, "/v2/"), ". Switching checks for unapplied changes first."),
          status
        )
      )
    );
  }

  render();

  // ---- software source (Apply bar)
  function buildRepo(target = repo) {
    clear(target, block({
      sections: ["system"],
      id: "repo",
      title: "Software source and system",
      summary: value("system.github_repo") || "not set",
      basic: [text("@system.github_repo", "GitHub repository", { hint: "owner/name that Updates reads releases from. Empty turns release checks off." })],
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
    h("p", { class: "muted small" }, "Playback stops. After a shutdown the box must be powered on by hand."),
    h("div", { class: "buttons" },
      actionButton("Reboot", async () => {
        if (!window.confirm("Reboot this box now?")) return;
        await post("/api/system/power", { action: "reboot" });
        toast("Rebooting\u2026 this page reconnects when the box is back");
      }, { id: "power-reboot" }),
      actionButton("Shut down", async () => {
        if (!window.confirm("Shut this box down now? You will have to switch it back on by hand.")) return;
        await post("/api/system/power", { action: "shutdown" });
        toast("Shutting down\u2026");
      }, { id: "power-shutdown", kind: "btn-danger" }))));

  const off = subscribe((kind) => {
    if (kind === "config" && !el.contains(document.activeElement)) render();
    if (kind === "pending" || kind === "config") rerender(repo, buildRepo);
  });
  return off;
}
