// Maintain -> System: software source, OS options, SSH and power.

import { get, post, put } from "../../core/api.js";
import { actionButton, card, errText, every } from "../../core/actions.js";
import { clear, h, toast } from "../../core/dom.js";
import { block, select, text, toggle } from "../../core/forms.js";
import { rerender } from "../../core/render.js";
import { value } from "../../core/pending.js";
import { subscribe } from "../../core/store.js";

export function mount(root) {
  const repo = h("div", { class: "blocks", id: "system-repo" });
  const screen = h("div", { class: "blocks", id: "system-screen" });
  const os = h("div", { id: "system-os" });
  const ssh = h("div", { id: "system-ssh" });
  const power = h("div", { id: "system-power" });
  clear(root, h("h2", {}, "System"), h("div", { class: "blocks" }, repo, screen, os, ssh, power));

  // ---- software source (Apply bar)
  function buildRepo(target = repo) {
    clear(target, block({
      sections: ["system"],
      skip: ["system.status_display", "system.screen_sleep", "system.screen_dim_look", "system.screen_dim_backlight", "system.screen_backlight"], // drawn in their own card below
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

  // ---- status screen on HDMI (Apply bar for the switch; the rest only reads)
  const screenState = h("p", { class: "muted small", id: "screen-state", role: "status" }, "Looking for a display\u2026");
  const picture = h("div", { id: "screen-picture" });
  let pictureUrl = "";
  const drop = () => { if (pictureUrl) URL.revokeObjectURL(pictureUrl); pictureUrl = ""; };
  const preview = actionButton("Show the picture here", async () => {
    const res = await fetch("/api/kiosk/preview.png", { cache: "no-store" });
    if (!res.ok) throw new Error((await res.json().catch(() => null))?.detail || "The picture could not be drawn");
    drop();
    pictureUrl = URL.createObjectURL(await res.blob());
    clear(picture, h("img", { src: pictureUrl, alt: "The status screen as a display on this box shows it now", style: "width:100%;max-width:960px;margin-top:12px;border:1px solid var(--border);border-radius:8px;display:block;" }));
  }, { id: "screen-preview" });
  // What the selects show now, saved or not, so that a choice can be judged before Apply.
  const tryOn = (stage, label, id) => actionButton(label, async () => {
    await post("/api/kiosk/try", {
      stage,
      look: value("system.screen_dim_look"),
      backlight: Number(value("system.screen_backlight")),
      dim_backlight: Number(value("system.screen_dim_backlight")),
    });
    toast("The display shows it for 30 seconds");
  }, { id });
  const tryDim = tryOn("dim", "Try the dimmed screen", "screen-try-dim");
  const tryBright = tryOn("bright", "Try the bright screen", "screen-try-bright");
  const percent = (list) => list.map(([v, label]) => ({ value: v, label }));
  function buildScreen(target = screen) {
    clear(target, block({
      id: "status-screen",
      title: "Status screen on HDMI",
      summary: value("system.status_display") === false ? "Off" : "On when a display is plugged in",
      basic: [
        toggle("@system.status_display", "Show the status on a plugged-in display", { hint: "Plug a monitor or TV into this box: it shows what plays, the signal path and every box, without touch or mouse. In a system with several boxes each of them shows the main box\u2019s status. Switch it off to see the text console on HDMI instead." }),
        toggle("@system.screen_sleep", "Put the display to sleep when idle", { hint: "Master or single box: asleep after 10 minutes without music; in a movie profile 2 minutes bright, 5 minutes dimmed, then asleep. Follower or rear box: asleep 1 minute after the sound stops. Using this page wakes it. Off: a moving sentence is shown instead of sleeping." }),
        select("@system.screen_dim_look", "Colours of the dimmed screen", percent([["warm", "One warm colour"], ["grey", "No colours"], ["half", "Half brightness"], ["quarter", "Quarter brightness"], ["full", "Full colours"]])),
        select("@system.screen_dim_backlight", "Backlight of the dimmed screen", percent([[100, "Same as bright"], [75, "75% of bright"], [50, "Half of bright"], [25, "A quarter of bright"], [10, "A tenth of bright"]]), { hint: "Needs a monitor that allows it over HDMI; others only change colours." }),
        select("@system.screen_backlight", "Backlight of the bright screen", percent([[0, "As set on the monitor"], [100, "100%"], [75, "75%"], [50, "50%"], [25, "25%"], [10, "10%"]])),
        h("div", { class: "field wide" }, screenState, h("div", { class: "rowactions" }, tryDim, tryBright, preview), picture),
      ],
    }));
  }
  buildScreen();
  const lookAtScreen = async () => {
    try {
      const d = await get("/api/kiosk/display");
      const whose = d.shows ? (d.found ? ` It shows the status of ${d.shows}.` : ` It waits for ${d.shows}.`) : "";
      screenState.textContent = !d.supported ? "This box has no display output that Hydra can use." : d.error ? `The display cannot be used: ${d.error}` : !d.connected ? "No display is plugged in." : d.showing ? `${d.showing} is showing the status screen.${whose}` : d.enabled ? "A display is plugged in. The picture starts in a moment." : "A display is plugged in, but the status screen is off.";
    } catch (err) {
      screenState.textContent = errText(err);
    }
  };
  const stopLooking = every(lookAtScreen, 5000);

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
    if (kind === "pending" || kind === "config") {
      rerender(repo, buildRepo);
      if (kind === "config" || !screen.contains(document.activeElement)) buildScreen();
    }
  });
  return () => {
    off();
    stopLooking();
    drop();
  };
}
