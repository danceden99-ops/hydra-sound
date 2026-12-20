// Maintain -> Updates: Hydra Sound itself, the bundled audio modules, OS packages and firmware.
// Everything here is an action; none of it goes through the Apply bar.

import { get, post } from "../../core/api.js";
import { actionButton, card, errText, every, facts, waitForBox } from "../../core/actions.js";
import { clear, h, toast } from "../../core/dom.js";

export function mount(el) {
  const host = h("div", { class: "blocks", id: "updates-blocks" });
  clear(el, h("h2", {}, "Updates"), h("p", { class: "muted" }, "Updates download software and some restart a service, so playback may stop for a moment."), host);
  const stops = [];
  const slot = (id) => host.appendChild(h("div", { id: `slot-${id}` }));
  const appSlot = slot("app");
  const modSlot = slot("modules");
  const osSlot = slot("os");
  const fwSlot = slot("fw");

  // ---------------------------------------------------------------- Hydra Sound itself
  (async () => {
    let ver = {};
    let releases = [];
    try {
      ver = await get("/api/system/version");
    } catch (err) {
      clear(appSlot, card("app", "Hydra Sound", "unavailable", h("p", { class: "note warn" }, `Could not read the version: ${errText(err)}`)));
      return;
    }
    try {
      releases = await get("/api/system/releases");
    } catch {
      releases = [];
    }
    const current = ver.app_version;
    const sel = h("select", { id: "release-select", "aria-label": "Release to install" }, releases.length ? releases.map((r) => h("option", { value: r.tag }, `${r.tag}${r.prerelease ? " (pre-release)" : ""}  ${r.published_at}${r.tag === ver.git_tag || `v${current}` === r.tag ? "  \u2190 installed" : ""}`)) : h("option", { value: "" }, "Releases not available (offline or no repository set)"));
    const newer = ver.latest_github_tag && ver.latest_github_tag.replace(/^v/, "") !== current && ver.git_tag !== ver.latest_github_tag;
    const install = actionButton("Install selected release", async () => {
      const tag = sel.value;
      if (!tag) return;
      if (!window.confirm(`Install ${tag}?\n\nHydra Sound downloads it, then restarts. Playback stops for a short while and this page reconnects by itself. Your settings are kept.`)) return;
      await post("/api/system/install-release", { tag });
      toast(`Installing ${tag}\u2026 the service is restarting`);
      waitForBox((up) => (up ? location.reload() : toast("The box did not come back in time. Check it, then reload.", "error")));
    }, { id: "install-release", kind: "btn-primary" });
    clear(
      appSlot,
      card("app", "Hydra Sound", `v${current}`,
        facts([["Version", current], ["Build", ver.git_tag], ["Commit", ver.git_commit], ["Latest release", ver.latest_github_tag], ["Repository", ver.github_repo]]),
        newer ? h("p", { class: "note" }, `A newer release is available: ${ver.latest_github_tag}.`) : null,
        h("div", { class: "field" }, h("span", { class: "field-label" }, "Release"), sel),
        install,
        h("p", { class: "muted small" }, "Changing the repository is in Maintain \u2192 System.")
      )
    );
  })();

  // ---------------------------------------------------------------- bundled modules
  const modOut = h("pre", { class: "logbox", id: "module-update-out", hidden: true });
  let modulesBox = h("div", {});
  async function loadModules() {
    let mods = [];
    try {
      mods = await get("/api/modules/updates");
    } catch (err) {
      clear(modSlot, card("modules", "Audio modules", "unavailable", h("p", { class: "note warn" }, `Could not check: ${errText(err)}`)));
      return;
    }
    const rows = mods.map((m) => {
      const can = m.update_available && !m.info_only && m.update_script;
      const btn = can
        ? actionButton(`Update to ${m.latest_version}`, async () => {
            if (!window.confirm(`Update ${m.display_name} to ${m.latest_version}?`)) return;
            const res = await post(`/api/modules/${encodeURIComponent(m.id)}/update`);
            if (res.ok === false) throw new Error(res.error || "Could not start the update");
            toast(`Updating ${m.display_name}\u2026`);
            pollModule();
          }, { kind: "btn-primary" })
        : null;
      return h("li", { class: "modrow", dataset: { module: m.id } },
        h("div", {}, h("strong", {}, m.display_name), h("div", { class: "muted small" }, `${m.installed_version} \u2192 ${m.latest_version}${m.update_available ? "  (update available)" : ""}`), m.info_only ? h("div", { class: "muted small" }, "Updated together with Hydra Sound") : null),
        btn
      );
    });
    modulesBox = h("ul", { class: "modlist" }, rows);
    let vban = null;
    try {
      vban = await get("/api/modules/vban-upstream");
    } catch {
      vban = null; // the GitHub lookup is optional; no notice when it fails
    }
    const vbanNote = vban?.newer_available
      ? h("p", { class: "note warn", id: "vban-upstream-note" }, `VBAN: upstream ${vban.repo} has a newer release (${vban.latest_version}) than the one Hydra's built-in VBAN receiver was reviewed against (${vban.reviewed_version}). Review the upstream changes for protocol updates \u2014 Upstream newer, review.`)
      : null;
    clear(modSlot, card("modules", "Audio modules", `${mods.filter((m) => m.update_available).length} update(s)`, modulesBox, vbanNote, modOut));
  }
  let modStop = null;
  function pollModule() {
    modStop?.();
    modStop = every(async () => {
      const st = await get("/api/modules/update/status");
      modOut.hidden = !st.output && !st.running;
      modOut.textContent = [st.running ? `Updating ${st.display_name}\u2026` : "", st.output, st.error ? `ERROR: ${st.error}` : ""].filter(Boolean).join("\n");
      modOut.scrollTop = modOut.scrollHeight;
      if (!st.running) {
        modStop?.();
        modStop = null;
        if (st.ok !== null) {
          toast(st.ok ? `${st.display_name} updated` : `${st.display_name} update failed`, st.ok ? "info" : "error");
          loadModules();
        }
      }
    }, 2000);
  }
  stops.push(() => modStop?.());
  loadModules().then(pollModule);

  // ---------------------------------------------------------------- OS packages
  const osOut = h("pre", { class: "logbox", id: "os-update-out", hidden: true });
  const osBtn = actionButton("Update OS packages", async () => {
    if (!window.confirm("Run the operating-system package update (apt)?\n\nIt can take several minutes and may ask for a reboot afterwards.")) return;
    const res = await post("/api/system/os-update");
    if (res.ok === false) throw new Error(res.error || "Could not start");
    toast(res.already_running ? "An update is already running" : "OS update started");
    pollOs();
  }, { id: "os-update", kind: "btn-primary" });
  const osNote = h("p", { class: "note warn", id: "os-reboot", hidden: true }, "A reboot is needed to finish the update (Maintain \u2192 System \u2192 Power).");
  let osStop = null;
  function pollOs() {
    osStop?.();
    osStop = every(async () => {
      const st = await get("/api/system/os-update/status");
      osBtn.disabled = st.running;
      osOut.hidden = !st.output && !st.running;
      osOut.textContent = [st.running ? "Updating\u2026" : "", st.output, st.error ? `ERROR: ${st.error}` : ""].filter(Boolean).join("\n");
      osOut.scrollTop = osOut.scrollHeight;
      osNote.hidden = !st.reboot_required;
      if (!st.running) {
        osStop?.();
        osStop = null;
      }
    }, 2500);
  }
  stops.push(() => osStop?.());
  clear(osSlot, card("os", "Operating system packages", "apt", h("p", { class: "muted small" }, "Installs the latest security and bug-fix packages from the OS repositories."), osBtn, osNote, osOut));
  pollOs();

  // ---------------------------------------------------------------- firmware
  async function loadFirmware(refresh = false) {
    let fw;
    try {
      fw = await get(`/api/system/firmware${refresh ? "?refresh=true" : ""}`);
    } catch (err) {
      clear(fwSlot, card("fw", "Raspberry Pi firmware", "unavailable", h("p", { class: "note warn" }, errText(err))));
      return;
    }
    const upd = fw.supported && fw.update_available
      ? actionButton("Install firmware update", async () => {
          if (!window.confirm("Install the Raspberry Pi bootloader firmware update?\n\nA reboot is needed afterwards.")) return;
          const res = await post("/api/system/firmware/update");
          toast(res.message || (res.ok === false ? res.error || "Failed" : "Firmware update staged; reboot to finish"), res.ok === false ? "error" : "info");
          await loadFirmware(false);
        }, { id: "fw-update", kind: "btn-primary" })
      : null;
    const recheck = actionButton("Check again", async () => {
      await loadFirmware(true);
      toast("Firmware version checked");
    }, { id: "fw-recheck" });
    clear(fwSlot, card("fw", "Raspberry Pi firmware", fw.supported ? fw.status : "not available",
      fw.supported ? facts([["Model", fw.model], ["Installed", fw.current], ["Latest", fw.latest]]) : h("p", { class: "muted" }, fw.message || "Not supported on this device."),
      fw.reboot_required ? h("p", { class: "note warn" }, "A reboot is needed to finish the firmware update (Maintain \u2192 System \u2192 Power).") : null,
      h("div", { class: "btnrow" }, upd, fw.supported ? recheck : null)));
  }
  loadFirmware();

  return () => stops.forEach((s) => s());
}
