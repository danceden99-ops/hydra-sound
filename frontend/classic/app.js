const $ = (id) => document.getElementById(id);
let currentMuted = false;
let currentVolumeMode = "disabled";
let eqState = { enabled: false, active_preset_id: null, presets: [] };

function showToast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.hidden = false;
  setTimeout(() => { t.hidden = true; }, 3000);
}

async function api(path, method = "GET", body = null) {
  const opts = { method, headers: { "Content-Type": "application/json" } };
  if (body !== null) opts.body = JSON.stringify(body);
  const res = await fetch(path, opts);
  if (res.ok && method !== "GET") clearDirtyForEndpoint(path);
  const text = await res.text();
  try {
    return JSON.parse(text);
  } catch {
    return { ok: false, detail: `HTTP ${res.status}: ${text || res.statusText}` };
  }
}

// Unsaved-changes tracking. A tab is "dirty" once the user edits one of its settings and
// is clean again after the matching save request succeeds. Only real user edits count
// (isTrusted), so values filled in by the app itself never trigger the warning.
const SETTINGS_TABS = {
  audio: { endpoint: "/api/config/audio", ignore: ["test-tone-select", "test-tone-override", "test-tone-file"] },
  volume: { endpoint: "/api/config/volume", ignore: [] },
  services: {
    endpoint: "/api/config/renderers",
    ignore: ["aes67-discovered"],
  },
  ir: { endpoint: "/api/config/ir", ignore: [] },
  network: {
    endpoint: "/api/config/network",
    ignore: ["wifi-scan-list", "wifi-country", "wifi-ssid", "wifi-pass", "wifi-band-select"],
  },
};
const TAB_LABELS = {
  audio: "Audio & DSP", volume: "Volume Settings", services: "Services & Updates",
  ir: "IR Remote", network: "Network",
};
const dirtyTabs = new Set();

function setTabDirty(name, dirty) {
  if (dirty) dirtyTabs.add(name); else dirtyTabs.delete(name);
  const btn = document.querySelector(`.tab[data-tab="${name}"]`);
  if (btn) btn.classList.toggle("unsaved", dirty);
}

function clearDirtyForEndpoint(path) {
  for (const [name, cfg] of Object.entries(SETTINGS_TABS)) {
    if (path === cfg.endpoint) setTabDirty(name, false);
  }
}

function onUserEdit(ev) {
  if (!ev.isTrusted) return;
  const el = ev.target;
  if (!el || !el.closest || el.type === "file") return;
  const panel = el.closest(".tab-panel");
  const name = panel ? panel.id.replace(/^tab-/, "") : "";
  const cfg = SETTINGS_TABS[name];
  if (!cfg || cfg.ignore.includes(el.id)) return;
  if (el.matches("input, select, textarea")) setTabDirty(name, true);
}
document.addEventListener("input", onUserEdit, true);
document.addEventListener("change", onUserEdit, true);

window.addEventListener("beforeunload", (ev) => {
  if (dirtyTabs.size === 0) return;
  ev.preventDefault();
  ev.returnValue = "";  // the browser shows its own "Leave site?" prompt
});

const SLAVE_LOCKED_TABS = new Set(["eq", "volume", "services", "ir"]);
const BRIDGE_LOCKED_TABS = new Set(["eq", "dba"]);
let dbaSlaveLockedMode = false;
let dbaSlaveMasterIp = "";
let aes67BridgeProfileMode = false;

function syncSlaveModeTabs(data) {
  const ptpSt = (data && data.ptp && data.ptp.status) || {};
  const dba = (data && data.dba) || {};
  const isSlaveRole = Boolean(data) && data.node_role === "slave_dba";
  const isDbaSlaveProfile = Boolean(data) && data.install_profile === "dba_slave";
  aes67BridgeProfileMode = Boolean(data) && data.install_profile === "aes67_bridge";
  const isSlaveSynced =
    isSlaveRole &&
    (ptpSt.lock_state === "SLAVE_LOCKED" || Boolean(dba.paired_master_ip));
  dbaSlaveLockedMode = isSlaveRole || isSlaveSynced;
  dbaSlaveMasterIp = dba.paired_master_ip || "";

  document.querySelectorAll(".tab").forEach((btn) => {
    const tab = btn.dataset.tab;
    const hideForSlave = isSlaveRole && SLAVE_LOCKED_TABS.has(tab);
    const hideForBridge = aes67BridgeProfileMode && BRIDGE_LOCKED_TABS.has(tab);
    btn.classList.toggle("tab-slave-hidden", hideForSlave || hideForBridge);
    btn.classList.toggle("tab-slave-disabled", false);
    btn.setAttribute("aria-disabled", hideForSlave || hideForBridge ? "true" : "false");
  });

  if ($("btn-dba-exit-slave")) {
    $("btn-dba-exit-slave").hidden = !isSlaveRole || isDbaSlaveProfile;
  }

  const quickEq = $("quick-eq-select");
  if (quickEq && quickEq.closest(".quick-eq-bar, .row-actions, label")) {
    quickEq.closest(".quick-eq-bar, .row-actions, label").hidden = aes67BridgeProfileMode;
  }

  if (isSlaveRole) {
    const activeTab = document.querySelector(".tab.active");
    if (activeTab && SLAVE_LOCKED_TABS.has(activeTab.dataset.tab)) {
      document.querySelectorAll(".tab, .tab-panel").forEach((el) => el.classList.remove("active"));
      const dbaBtn = document.querySelector('.tab[data-tab="dba"]');
      if (dbaBtn) dbaBtn.classList.add("active");
      if ($("tab-dba")) $("tab-dba").classList.add("active");
    }
  } else if (aes67BridgeProfileMode) {
    const activeTab = document.querySelector(".tab.active");
    if (activeTab && BRIDGE_LOCKED_TABS.has(activeTab.dataset.tab)) {
      document.querySelectorAll(".tab, .tab-panel").forEach((el) => el.classList.remove("active"));
      const audioBtn = document.querySelector('.tab[data-tab="audio"]');
      if (audioBtn) audioBtn.classList.add("active");
      if ($("tab-audio")) $("tab-audio").classList.add("active");
    }
  }
}

// Tabs
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    if (dbaSlaveLockedMode && SLAVE_LOCKED_TABS.has(btn.dataset.tab)) {
      const masterHint = dbaSlaveMasterIp ? ` (${dbaSlaveMasterIp}:8000)` : "";
      window.alert(
        `This node is in synced DBA Slave mode.\n\n` +
        `"${TAB_LABELS[btn.dataset.tab] || btn.dataset.tab}" is managed by the Master node${masterHint}. Please make adjustments on the Master Web GUI.`
      );
      return;
    }
    const current = document.querySelector(".tab.active");
    const from = current ? current.dataset.tab : "";
    if (from && from !== btn.dataset.tab && dirtyTabs.has(from)) {
      const ok = window.confirm(
        `You have unsaved changes on "${TAB_LABELS[from] || from}". Switch tabs without saving?\n\n` +
        "Your edits stay in the form until you reload the page, but they are not applied yet."
      );
      if (!ok) return;
    }
    document.querySelectorAll(".tab, .tab-panel").forEach((el) => el.classList.remove("active"));
    btn.classList.add("active");
    $(`tab-${btn.dataset.tab}`).classList.add("active");
  });
});

function formatStream(rate, bits, fmt) {
  if (!rate && !bits && !fmt) return "—";
  const r = rate ? `${(rate / 1000).toFixed(1)} kHz` : "";
  const b = bits ? `${bits}-bit` : "";
  return [b, r, fmt].filter(Boolean).join(" / ");
}

const THROTTLE_LABELS = {
  undervoltage_now: "undervoltage NOW",
  freq_capped_now: "ARM frequency capped NOW",
  throttled_now: "throttled NOW",
  soft_temp_limit_now: "soft temperature limit NOW",
  undervoltage_occurred: "undervoltage since boot",
  freq_capped_occurred: "frequency capping since boot",
  throttled_occurred: "throttling since boot",
  soft_temp_limit_occurred: "soft temperature limit since boot",
};

const HEALTH_CLASS = { green: "tele-good", yellow: "tele-warn", red: "tele-bad" };
const HEALTH_RANK = { green: 0, yellow: 1, red: 2 };
const READOUT_IDS = { dsp: "dsp-load", xrun: "xrun-count", power: "power-status", temp: "cpu-temp" };

function updateAudioHealth(health) {
  if (!health) return;
  const overall = health.overall || { level: "green", issues: [] };

  // Worst level per readout, from the backend's grading.
  const readoutLevel = {};
  overall.issues.forEach((i) => {
    if ((HEALTH_RANK[i.level] || 0) > (HEALTH_RANK[readoutLevel[i.readout]] || 0)) readoutLevel[i.readout] = i.level;
  });
  const issueText = (readout) => overall.issues.filter((i) => i.readout === readout).map((i) => i.message);

  const cam = health.camilladsp || {};
  const loadEl = $("dsp-load");
  if (typeof cam.processing_load === "number") {
    loadEl.textContent = `${cam.processing_load.toFixed(1)}%`;
    const clipped = cam.clipped_samples ? `, ${cam.clipped_samples} clipped samples` : "";
    loadEl.parentElement.title = `CamillaDSP ${cam.state || ""}${clipped}`;
  } else {
    loadEl.textContent = "idle";
    loadEl.parentElement.title = "CamillaDSP not running (starts with playback in DSP mode)";
  }

  const x = health.xruns || {};
  $("xrun-count").textContent = String(x.total ?? 0);
  const parts = Object.entries(x.by_source || {}).map(([k, v]) => `${k}: ${v}`);
  const last = x.last_at ? ` — last ${new Date(x.last_at * 1000).toLocaleTimeString()}` : "";
  $("xrun-wrap").title = `Audio dropouts since ${new Date((x.since || 0) * 1000).toLocaleString()}`
    + (parts.length ? ` (${parts.join(", ")})${last}` : "") + ". Click to reset.";

  const t = health.throttled || {};
  const pEl = $("power-status");
  if (!t.available) {
    pEl.textContent = "N/A";
    $("power-wrap").title = "vcgencmd get_throttled not available";
  } else {
    const issues = Object.keys(THROTTLE_LABELS).filter((k) => t[k]).map((k) => THROTTLE_LABELS[k]);
    pEl.textContent = t.active_problem ? "PROBLEM" : issues.length ? "WARN" : "OK";
    $("power-wrap").title = `get_throttled=${t.raw}` + (issues.length ? `: ${issues.join(", ")}` : " (no issues)");
  }

  Object.entries(READOUT_IDS).forEach(([readout, id]) => {
    const el = $(id);
    if (el) el.className = HEALTH_CLASS[readoutLevel[readout]] && readoutLevel[readout] !== "green" ? HEALTH_CLASS[readoutLevel[readout]] : "";
  });
  const tempIssues = issueText("temp");
  if (tempIssues.length) $("cpu-temp").parentElement.title = tempIssues.join("; ");

  const bar = $("telemetry-bar");
  bar.classList.remove("health-green", "health-yellow", "health-red");
  bar.classList.add(`health-${overall.level}`);
  const hEl = $("health-status");
  hEl.textContent = { green: "GOOD", yellow: "DEGRADED", red: "PROBLEM" }[overall.level] || "--";
  hEl.className = HEALTH_CLASS[overall.level] || "";
  $("health-wrap").title = overall.issues.length
    ? overall.issues.map((i) => `${i.level.toUpperCase()}: ${i.message}`).join("\n")
    : "All readouts healthy";
}

$("xrun-wrap").addEventListener("click", async () => {
  try {
    await api("/api/diagnostics/xruns/reset", "POST");
    $("xrun-count").textContent = "0";
    $("xrun-count").className = "";
  } catch {}
});

function renderNetworkSummary(netStatus, hostnameFallback = "hydrasound") {
  if (!netStatus) return;
  const host = netStatus.hostname || hostnameFallback;
  const netModeLabel = (netStatus.mode || "dhcp").toUpperCase();
  const netIpDisplay = netStatus.ip_address
    ? `${netStatus.ip_address}/${netStatus.cidr || "24"}`
    : "Unknown";
  const wifiParts = [];
  if (netStatus.wifi_ssid) wifiParts.push(netStatus.wifi_ssid);
  if (typeof netStatus.wifi_signal === "number") {
    const dbm = typeof netStatus.wifi_signal_dbm === "number" ? ` / ${netStatus.wifi_signal_dbm} dBm` : "";
    wifiParts.push(`${netStatus.wifi_signal}%${dbm}`);
  }
  const wifiText = wifiParts.length ? ` | Wi-Fi: ${wifiParts.join(" — ")}` : "";
  $("net-current-summary").textContent =
    `Interface: ${netStatus.interface || "eth0"} | Mode: ${netModeLabel} | IP: ${netIpDisplay} | Gateway: ${netStatus.gateway || "—"} | DNS: ${netStatus.dns || "—"} | mDNS: ${host}.local${wifiText}`;

  const badge = $("wifi-signal-badge");
  if (badge) {
    if (typeof netStatus.wifi_signal === "number") {
      const dbm = typeof netStatus.wifi_signal_dbm === "number" ? ` (${netStatus.wifi_signal_dbm} dBm)` : "";
      badge.textContent = `${netStatus.wifi_ssid ? `${netStatus.wifi_ssid}: ` : "Signal: "}${netStatus.wifi_signal}%${dbm}`;
      badge.className = "badge " + (netStatus.wifi_signal >= 60 ? "badge-success" : netStatus.wifi_signal >= 35 ? "badge-accent" : "badge-danger");
      badge.hidden = false;
    } else {
      badge.hidden = true;
    }
  }
}

// Banner for settings a calibration (new interface) changed for a while. Safety addition: it
// keeps a sub left out of phase or Room EQ left bypassed from going unnoticed in this UI.
let calibBannerKey = "";
function renderCalibBanner(entries) {
  const banner = $("calib-banner");
  if (!banner) return;
  const list = Array.isArray(entries) ? entries : [];
  const key = JSON.stringify(list.map((e) => [e.key, e.temp_text]));
  if (key === calibBannerKey) return;
  calibBannerKey = key;
  banner.hidden = list.length === 0;
  const ul = $("calib-banner-list");
  ul.replaceChildren(
    ...list.map((e) => {
      const li = document.createElement("li");
      li.textContent = e.manual
        ? `${e.label} (undo this yourself)`
        : `${e.label}: ${e.temp_text} now, normally ${e.normal_text}`;
      return li;
    })
  );
  $("btn-calib-restore").hidden = !list.some((e) => !e.manual);
}

$("btn-calib-restore")?.addEventListener("click", async () => {
  const btn = $("btn-calib-restore");
  btn.disabled = true;
  try {
    const res = await api("/api/v2/calibration/restore", "POST", {});
    const failed = (res.results || []).filter((r) => r.status === "failed");
    const manual = (res.results || []).filter((r) => r.status === "manual");
    $("calib-banner-msg").textContent = failed.length
      ? `Could not restore: ${failed.map((r) => `${r.key} (${r.error})`).join("; ")}`
      : manual.length
        ? "Settings restored. Undo the listed physical steps, then confirm them in the calibration plan."
        : "Settings restored.";
    renderCalibBanner(res.ledger || []);
  } catch (err) {
    $("calib-banner-msg").textContent = `Could not restore: ${err.message || err}`;
  } finally {
    btn.disabled = false;
  }
});

function updateLiveUI(data) {
  renderCalibBanner(data.calibration_ledger);
  syncSlaveModeTabs(data);
  const { stream, volume, system, dsp_active } = data;
  if (data.network) {
    latestNetStatus = data.network;
    renderNetworkSummary(data.network, $("net-hostname")?.value || "hydrasound");
  }
  $("cpu-load").textContent = `${system.cpu_percent}%`;
  $("cpu-temp").textContent = system.temperature_c !== null
    ? `${((system.temperature_c * 9) / 5 + 32).toFixed(1)}°F`
    : "N/A";

  updateAudioHealth(data.audio_health);

  const badge = $("pipeline-badge");
  badge.textContent = dsp_active ? "DSP (32-BIT+)" : "BIT-PERFECT";

  const srcBadge = $("stream-source");
  const isDbaSlaveIdle = data.node_role === "slave_dba" && !stream.active_source;
  if (stream.active_source) {
    const pauseInfo = stream.state === "paused" && stream.pause_remaining_seconds !== null
      ? ` (PAUSED ${stream.pause_remaining_seconds}s)`
      : ` (${stream.state.toUpperCase()})`;
    srcBadge.textContent = `${stream.active_source.toUpperCase()}${pauseInfo}`;
    $("btn-release-lock").hidden = false;
  } else if (isDbaSlaveIdle) {
    const ptpSt = (data.ptp && data.ptp.status) || {};
    const locked = ptpSt.lock_state === "SLAVE_LOCKED";
    srcBadge.textContent = locked ? "DBA SLAVE (PTP LOCKED)" : `DBA SLAVE (${ptpSt.lock_state || "LISTENING"})`;
    $("btn-release-lock").hidden = true;
  } else {
    srcBadge.textContent = "IDLE";
    $("btn-release-lock").hidden = true;
  }

  if (isDbaSlaveIdle) {
    const ptpSt = (data.ptp && data.ptp.status) || {};
    const dba = data.dba || {};
    const locked = ptpSt.lock_state === "SLAVE_LOCKED";
    const offStr = ptpSt.offset_ns != null ? `${ptpSt.offset_ns} ns` : "--";
    $("track-title").textContent = locked
      ? "Rear DBA Mode Active — Locked to Master"
      : "Rear DBA Mode — Listening for Master AES67 Stream";
    $("track-artist").textContent = `PTP Offset: ${offStr} | Delay: ${Number(dba.rear_delay_ms ?? 0).toFixed(2)} ms | Trim: ${Number(dba.absorption_trim_db ?? 0).toFixed(1)} dB | LPF: ${dba.lowpass_hz ?? 80} Hz`;
  } else {
    $("track-title").textContent = stream.title || (stream.active_source ? "Streaming Active" : "Waiting for stream…");
    $("track-artist").textContent = [stream.artist, stream.album].filter(Boolean).join(" — ") || "Discoverable on LAN";
  }

  const dbaStrip = $("dba-now-playing-strip");
  if (dbaStrip) {
    const role = data.node_role || "standalone";
    if (role === "standalone") {
      dbaStrip.hidden = true;
    } else {
      const ptpCaps = (data.ptp && data.ptp.capabilities) || {};
      const ptpSt = (data.ptp && data.ptp.status) || {};
      const dba = data.dba || {};
      const tx = data.aes67_tx || {};
      const dbaLabel = dba.enabled ? "ACTIVE" : "STANDBY";
      const ptpLabel = ptpSt.lock_state || (ptpSt.running ? "RUNNING" : "OFF");
      if (role === "master") {
        const sh = data.slave_health || {};
        let slaveStr = "Slave: Unpaired";
        if (dba.paired_slave_ip) {
          if (sh.status === "offline") {
            slaveStr = `Slave: ${dba.paired_slave_ip} (OFFLINE — unreachable!)`;
          } else if (sh.online) {
            const ptpPart = sh.ptp_lock_state || "OK";
            const aesPart =
              sh.aes67_status === "connected"
                ? " · AES67 RX"
                : ` · AES67: ${sh.aes67_status || "not receiving"}`;
            slaveStr = `Slave: ${dba.paired_slave_ip} (ONLINE · ${ptpPart}${aesPart})`;
          } else {
            slaveStr = `Slave: ${dba.paired_slave_ip} (Checking…)`;
          }
        }
        const slaveOk = Boolean(
          dba.paired_slave_ip &&
            sh.online &&
            sh.status !== "offline" &&
            sh.ptp_lock_state === "SLAVE_LOCKED" &&
            sh.aes67_status === "connected"
        );
        const txStr = tx.running ? `AES67 TX: ON (${tx.packets_sent || 0} pkts)` : "AES67 TX: OFF";
        const slaveSpan = document.createElement("span");
        slaveSpan.textContent = slaveStr;
        slaveSpan.style.cssText = slaveOk
          ? "padding:2px 8px; border-radius:999px; font-weight:600; background:rgba(34,197,94,0.18); color:#22c55e; border:1px solid rgba(34,197,94,0.45);"
          : "padding:2px 8px; border-radius:999px; font-weight:600; background:rgba(239,68,68,0.18); color:var(--danger,#ef4444); border:1px solid rgba(239,68,68,0.45);";
        dbaStrip.replaceChildren(
          document.createTextNode(`DBA: ${dbaLabel} | PTP: ${ptpLabel} (${ptpCaps.phc_device || "SW"}) | ${txStr} | `),
          slaveSpan
        );
        dbaStrip.style.color = "";
      } else {
        const offStr = ptpSt.offset_ns != null ? `${ptpSt.offset_ns} ns` : "--";
        dbaStrip.textContent = `DBA: ${dbaLabel} | PTP: ${ptpLabel} (Offset: ${offStr}) | Master: ${dba.paired_master_ip || "--"}`;
        dbaStrip.style.color = "";
      }
      dbaStrip.hidden = false;
    }
  }
  const art = $("track-art");
  if (art) {
    if (stream.artwork_url) {
      art.src = stream.artwork_url;
      art.hidden = false;
    } else {
      art.hidden = true;
      art.removeAttribute("src");
    }
  }

  $("incoming-format").textContent = formatStream(stream.incoming_rate, stream.incoming_bit_depth, stream.incoming_format);
  let outgoing = formatStream(stream.outgoing_rate, stream.outgoing_bit_depth, stream.outgoing_format);
  if (stream.outgoing_dither_bits && outgoing !== "—") outgoing += ` · ${stream.outgoing_dither_bits}-bit dithered`;
  $("outgoing-format").textContent = outgoing;

  $("vol-mode-badge").textContent = data.usb_safety_muted ? "MUTED (USB SAFETY)" : volume.mode.toUpperCase();
  currentVolumeMode = volume.mode;
  const usbBanner = $("usb-safety-banner");
  if (usbBanner) usbBanner.hidden = !data.usb_safety_muted;
  const hwBanner = $("hw-volume-error-banner");
  if (hwBanner) {
    if (data.hardware_volume_error) {
      hwBanner.textContent = data.hardware_volume_error;
      hwBanner.hidden = false;
    } else {
      hwBanner.hidden = true;
    }
  }
  toneActive = Boolean(data.test_tone_active);
  updateToneControls();
  const disabled = volume.mode === "disabled" || dbaSlaveLockedMode;
  $("vol-slider").disabled = disabled;
  $("btn-mute").disabled = disabled;
  const effMax = data.effective_max_volume ?? volume.max_volume;
  $("vol-slider").max = effMax;
  $("vol-slider").value = volume.current_volume;
  $("vol-slider").title =
    data.hard_max_volume != null
      ? `OS hard limit active: ${data.hard_max_volume}% (effective max: ${effMax}%)`
      : "";
  currentMuted = Boolean(volume.muted);
  $("vol-value").textContent = volume.muted ? "MUTED" : `${volume.current_volume}%`;

  const strip = $("renderer-status-strip");
  if (strip && data.renderers) {
    const isSlaveRole = data.node_role === "slave_dba";
    strip.innerHTML = "";
    Object.entries(data.renderers).forEach(([id, r]) => {
      if (!r.enabled) return;
      if (isSlaveRole && id !== "aes67") return;
      const b = document.createElement("span");
      const cls =
        r.status === "connected" ? "badge badge-success" :
        r.status === "error" ? "badge badge-danger" :
        r.status === "advertising" ? "badge badge-accent" : "badge";
      b.className = cls;
      b.title = r.detail || "";
      const label =
        r.status === "connected" ? "Connected" :
        r.status === "advertising" ? "Ready" :
        r.status === "error" ? "Error" :
        r.status === "not_installed" ? "Not Installed" : "Stopped";
      b.textContent = `${r.display_name}: ${label}`;
      strip.appendChild(b);
    });
  }
  updateInputBlocks(data.bluetooth, data.usb_input);
}

function connectWebSocket() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws/status`);
  ws.onmessage = (ev) => updateLiveUI(JSON.parse(ev.data));
  ws.onclose = () => setTimeout(connectWebSocket, 2000);
}

let latestNetStatus = null;

function populateNetworkInterfaces(interfaces, selected) {
  const sel = $("net-iface");
  if (!sel) return;
  const list = Array.isArray(interfaces) && interfaces.length ? [...interfaces] : ["eth0", "wlan0"];
  if (selected && !list.includes(selected)) list.unshift(selected);
  sel.innerHTML = "";
  list.forEach((iface) => {
    const opt = document.createElement("option");
    opt.value = iface;
    const isWifi = iface.startsWith("wl");
    opt.textContent = `${iface} (${isWifi ? "Wi-Fi" : "Ethernet"})`;
    sel.appendChild(opt);
  });
  if (selected) sel.value = selected;
}

function updateStaticIpFieldsState() {
  const isStatic = $("net-mode").value === "static";
  ["net-ip", "net-mask", "net-gw", "net-dns"].forEach((id) => {
    $(id).disabled = !isStatic;
  });
  if (isStatic && latestNetStatus) {
    if (!$("net-ip").value) $("net-ip").value = latestNetStatus.ip_address || "";
    if (!$("net-mask").value) $("net-mask").value = latestNetStatus.cidr || "24";
    if (!$("net-gw").value) $("net-gw").value = latestNetStatus.gateway || "";
    if (!$("net-dns").value) $("net-dns").value = latestNetStatus.dns || "";
  }
}

function formatRateLabel(rate) {
  return `${rate.toLocaleString()} Hz`;
}

async function refreshResampleCapabilities(deviceId) {
  const hint = $("resample-recommendation");
  const rateSel = $("resample-rate");
  const bitsSel = $("resample-bits");
  if (!deviceId || !rateSel || !bitsSel) return;

  try {
    const caps = await api(`/api/audio/capabilities?device_id=${encodeURIComponent(deviceId)}`);
    const rates = caps.supported_rates || [];
    const bits = caps.supported_bit_depths || [];
    const recRate = caps.recommended_rate;
    const recBits = caps.recommended_bit_depth;

    Array.from(rateSel.options).forEach((opt) => {
      const val = Number(opt.value);
      const supported = rates.length === 0 || rates.includes(val);
      opt.disabled = !supported;
      let label = formatRateLabel(val);
      if (!supported) label += " (Unsupported)";
      else if (val === recRate) label += " ★ Recommended";
      opt.textContent = label;
    });

    Array.from(bitsSel.options).forEach((opt) => {
      const val = Number(opt.value);
      const supported = bits.length === 0 || bits.includes(val);
      opt.disabled = !supported;
      let label = `${val}-bit`;
      if (!supported) label += " (Unsupported)";
      else if (val === recBits) label += " ★ Recommended";
      opt.textContent = label;
    });

    if (hint) {
      if (rates.length > 0 || bits.length > 0) {
        const bText = bits.length ? bits.map((b) => `${b}-bit`).join(", ") : "Unknown";
        const rMax = rates.length ? formatRateLabel(Math.max(...rates)) : "Unknown";
        const recText = [recBits ? `${recBits}-bit` : null, recRate ? formatRateLabel(recRate) : null]
          .filter(Boolean)
          .join(" / ");
        hint.textContent = `Detected DAC Playback: ${bText} (up to ${rMax}). Highest-quality choice: ${recText}.`;
      } else {
        hint.textContent = "Could not probe DAC capabilities while idle/busy; all standard rates shown.";
      }
    }
  } catch {
    if (hint) hint.textContent = "";
  }
}

async function loadInitialConfig() {
  const [devices, cfg, irStatus, verInfo, liveStatus] = await Promise.all([
    api("/api/audio/devices"),
    api("/api/config"),
    api("/api/ir/status"),
    api("/api/system/version"),
    api("/api/status"),
  ]);

  const devSel = $("audio-device");
  devSel.innerHTML = "";
  devices.forEach((d) => {
    const opt = document.createElement("option");
    opt.value = d.id;
    opt.textContent = d.description;
    opt.dataset.deviceType = d.device_type || "";
    devSel.appendChild(opt);
  });
  devSel.value = cfg.audio.device_id;

  $("resample-enabled").checked = cfg.audio.resample_enabled;
  $("dither-24bit-spdif").checked = Boolean(cfg.audio.dither_24bit_spdif);
  $("dsp-headroom").value = cfg.audio.dsp_headroom_db ?? 3;
  $("resample-rate").value = cfg.audio.resample_rate;
  $("resample-bits").value = cfg.audio.resample_bit_depth;
  $("resample-algo").value = cfg.audio.resample_algorithm;
  refreshResampleCapabilities(cfg.audio.device_id);

  $("vol-mode").value = cfg.volume.mode;
  $("vol-curve").value = cfg.volume.curve;
  $("vol-power-on").value = cfg.volume.power_on_volume;
  $("vol-max").value = cfg.volume.max_volume;
  $("vol-step").value = cfg.volume.step_size;
  $("vol-hw-mixer").value = cfg.volume.hardware_mixer_name;

  $("renderer-device-name").value = cfg.renderers.device_name || "Hydra Sound";
  $("lock-mode").value = cfg.renderers.lock_mode || "preempt_paused";
  $("pause-timeout").value = cfg.renderers.pause_timeout_seconds;
  $("sp-enabled").checked = cfg.renderers.spotify.enabled;
  $("sp-auth").value = cfg.renderers.spotify.auth_mode;
  $("sp-user").value = cfg.renderers.spotify.username;
  $("sp-pass").value = cfg.renderers.spotify.password;
  $("sp-normalisation").checked = Boolean(cfg.renderers.spotify.normalisation);

  $("qb-enabled").checked = cfg.renderers.qobuz.enabled;
  $("qb-auth").value = cfg.renderers.qobuz.auth_mode || "zeroconf";
  $("qb-email").value = cfg.renderers.qobuz.email;
  $("qb-pass").value = cfg.renderers.qobuz.password;

  $("ap-enabled").checked = cfg.renderers.airplay.enabled;
  $("dlna-enabled").checked = cfg.renderers.dlna.enabled;
  $("gc-enabled").checked = cfg.renderers.googlecast.enabled;
  const bt = cfg.renderers.bluetooth || {};
  $("bt-enabled").checked = Boolean(bt.enabled);
  $("bt-auto-trust").checked = bt.auto_trust !== false;
  const ui = cfg.renderers.usb_input || {};
  $("usb-in-enabled").checked = Boolean(ui.enabled);
  if ($("usb-in-type")) $("usb-in-type").value = ui.input_type || "auto";
  $("usb-in-rate").value = String(ui.sample_rate ?? 48000);
  if ($("usb-in-bits")) $("usb-in-bits").value = String(ui.bit_depth ?? 24);
  if ($("usb-in-route-output")) $("usb-in-route-output").checked = ui.route_to_output !== false;
  if ($("usb-in-forward-aes67")) $("usb-in-forward-aes67").checked = Boolean(ui.forward_aes67);
  if ($("usb-in-aes67-group")) $("usb-in-aes67-group").value = ui.aes67_multicast_group || "239.69.20.1";
  if ($("usb-in-aes67-port")) $("usb-in-aes67-port").value = String(ui.aes67_port ?? 5004);
  if ($("usb-in-aes67-encoding")) $("usb-in-aes67-encoding").value = ui.aes67_encoding || "L24";
  if ($("usb-in-aes67-name")) $("usb-in-aes67-name").value = ui.aes67_stream_name || "Hydra Sound Input";
  syncUsbInFieldVisibility();
  await refreshCaptureDevices(ui.device_id || "");
  updateInputBlocks(liveStatus.bluetooth, liveStatus.usb_input);
  const sl = cfg.renderers.slimproto || {};
  $("slim-enabled").checked = Boolean(sl.enabled);
  $("slim-server").value = sl.server || "";
  $("slim-dsd").value = sl.dsd || "off";
  $("slim-idle").value = sl.idle_close_seconds ?? 5;
  $("slim-debug").checked = Boolean(sl.debug_log);
  const vb = cfg.renderers.vban || {};
  $("vban-enabled").checked = Boolean(vb.enabled);
  $("vban-port").value = vb.port ?? 6980;
  $("vban-stream").value = vb.stream_name ?? "Stream1";
  $("vban-sender").value = vb.sender_ip || "";
  $("vban-latency").value = vb.latency_ms ?? 100;
  const ae = cfg.renderers.aes67 || {};
  $("aes67-enabled").checked = Boolean(ae.enabled);
  $("aes67-sdp").value = ae.sdp || "";
  $("aes67-group").value = ae.multicast_group || "239.69.1.1";
  $("aes67-port").value = ae.port ?? 5004;
  $("aes67-encoding").value = ae.encoding || "L24";
  $("aes67-rate").value = String(ae.sample_rate ?? 48000);
  $("aes67-channels").value = ae.channels ?? 2;
  $("aes67-offset").value = ae.channel_offset ?? 0;
  $("aes67-source").value = ae.source_ip || "";
  $("aes67-iface").value = ae.interface_ip || "";
  $("aes67-latency").value = ae.latency_ms ?? 50;
  $("aes67-sap").checked = ae.sap_discovery !== false;

  $("ir-mode").value = cfg.ir.mode;
  $("ir-gpio-pin").value = cfg.ir.gpio_pin;
  updateIrStatusText(irStatus);

  latestNetStatus = liveStatus.network || {};
  renderNetworkSummary(latestNetStatus, cfg.network.hostname);

  $("net-hostname").value = cfg.network.hostname;
  const targetIface = latestNetStatus.interface || cfg.network.interface;
  populateNetworkInterfaces(latestNetStatus.interfaces, targetIface);
  $("net-mode").value = latestNetStatus.mode || cfg.network.mode;
  $("net-ip").value = cfg.network.static_ip || (latestNetStatus.mode === "static" ? latestNetStatus.ip_address : "");
  $("net-mask").value = cfg.network.subnet_mask || latestNetStatus.cidr || "24";
  $("net-gw").value = cfg.network.gateway || latestNetStatus.gateway || "";
  $("net-dns").value = cfg.network.dns || latestNetStatus.dns || "";
  $("net-host").textContent = `${cfg.network.hostname}.local (${latestNetStatus.ip_address || "—"})`;
  if (cfg.eq) loadEQState(cfg.eq);
  $("wifi-country").value = cfg.network.wifi_country || "US";
  $("wifi-ssid").value = cfg.network.wifi_ssid || "";
  $("wifi-pass").value = cfg.network.wifi_password || "";
  updateStaticIpFieldsState();

  $("sys-github-repo").value = cfg.system?.github_repo || verInfo.github_repo || "";
  const osOpt = cfg.os_optimizations || {};
  if ($("sys-opt-wifi-bt")) $("sys-opt-wifi-bt").checked = Boolean(osOpt.disable_wifi_bt);
  if ($("sys-opt-zram")) $("sys-opt-zram").checked = Boolean(osOpt.zram_enabled || osOpt.zram_active);
  if ($("sys-opt-gpu-mem")) {
    $("sys-opt-gpu-mem").checked = Boolean(osOpt.headless_gpu_mem);
    $("sys-opt-gpu-mem").disabled = osOpt.has_pi_boot_config === false;
  }
  const loggingEnabled = Boolean(cfg.system?.logging_enabled);
  $("sys-logging-enabled").checked = loggingEnabled;
  $("sys-logs-meta").textContent = loggingEnabled
    ? 'File logging is enabled. Click "Refresh Logs" to view the latest entries.'
    : "File logging is disabled (SD card protection).";
  const latestTag = verInfo.latest_github_tag ? ` | Latest GitHub Release: ${verInfo.latest_github_tag}` : "";
  $("sys-version-info").textContent =
    `${verInfo.git_tag} (${verInfo.git_commit})${latestTag} — Python ${verInfo.python_version}`;
  loadHardwareInfo();
  loadFirmwareInfo(false);
  loadSshStatus();
  loadServerBackups();
  pollOsUpdateStatus();
  pollModuleUpdateStatus();
}

// Event bindings
$("vol-slider").addEventListener("change", async (e) => {
  await api("/api/volume/set", "POST", { volume: Number(e.target.value) });
});
$("btn-mute").addEventListener("click", () => api("/api/volume/mute", "POST"));
$("btn-release-lock").addEventListener("click", () => api("/api/stream/release", "POST"));

function isSelectedDeviceUsb() {
  const devSel = $("audio-device");
  const opt = devSel.options[devSel.selectedIndex];
  const dtype = opt?.dataset?.deviceType || "";
  const label = opt?.textContent || "";
  return dtype === "usb" || label.toLowerCase().includes("usb");
}

function promptUsbDisabledConfirm() {
  return confirm(
    "SPEAKER PROTECTION WARNING\n\n" +
    "You are routing to a USB DAC with Volume Mode = Disabled (0 dB / 100% full-scale pass-through with NO max-volume limiter).\n\n" +
    "Until confirmed, output will stay MUTED.\n\n" +
    "Are you sure this is intentional and your downstream amp/DAC volume is safe?"
  );
}

$("save-audio").addEventListener("click", async () => {
  const devSel = $("audio-device");
  const res = await api("/api/config/audio", "PUT", {
    device_id: devSel.value,
    device_name: devSel.options[devSel.selectedIndex]?.textContent || "DAC",
    bit_perfect: !$("resample-enabled").checked,
    resample_enabled: $("resample-enabled").checked,
    dither_24bit_spdif: $("dither-24bit-spdif").checked,
    dsp_headroom_db: Math.min(12, Math.max(0, Number($("dsp-headroom").value) || 0)),
    resample_rate: Number($("resample-rate").value),
    resample_bit_depth: Number($("resample-bits").value),
    resample_algorithm: $("resample-algo").value,
  });
  if (res.usb_safety_muted) {
    if (promptUsbDisabledConfirm()) {
      await api("/api/volume/confirm-usb-disabled", "POST");
      showToast("Audio settings applied (USB 0 dB pass-through confirmed)");
      return;
    }
    showToast("Output muted until USB 0 dB pass-through is confirmed");
    return;
  }
  showToast("Audio settings applied");
});

$("audio-device").addEventListener("change", (e) => {
  refreshResampleCapabilities(e.target.value);
});

$("btn-audio-caps").addEventListener("click", async () => {
  const devId = $("audio-device").value;
  const out = $("audio-caps-output");
  out.hidden = false;
  out.textContent = `Probing capabilities for ${devId}…`;
  const caps = await api(`/api/audio/capabilities?device_id=${encodeURIComponent(devId)}`);
  let text = `Device: ${caps.device_id}\n\n[ALSA Hardware Parameters]\n${caps.hw_params}`;
  if (caps.usb_stream) {
    text += `\n\n[USB Audio Descriptor (/proc/asound/.../stream0)]\n${caps.usb_stream}`;
  }
  out.textContent = text;
});

// ---- Test tone (built-in 440 Hz sine or uploaded WAV files) ----
let toneActive = false;
let toneFiles = [];
const TONE_MAX_BYTES_FALLBACK = 50 * 1024 * 1024;
let toneMaxBytes = TONE_MAX_BYTES_FALLBACK;

function selectedToneFile() {
  return $("test-tone-select")?.value || "";
}

function describeToneFile(f) {
  const ch = f.channels === 1 ? "mono" : "stereo";
  return `${f.name} — ${f.duration_s}s, ${(f.sample_rate / 1000).toFixed(1)} kHz, ${f.format}, ${ch}`;
}

function updateToneControls() {
  const btn = $("btn-test-tone");
  if (!btn) return;
  const file = selectedToneFile();
  btn.textContent = toneActive
    ? "Stop Test Tone"
    : file ? "Play Test File" : "Play Test Tone (440 Hz)";
  btn.classList.toggle("btn-danger", toneActive);
  btn.classList.toggle("btn-outline", !toneActive);
  $("test-tone-select").disabled = toneActive;
  $("btn-test-tone-upload").disabled = toneActive;
  $("test-tone-override").disabled = toneActive;
  $("btn-test-tone-delete").hidden = !file;
  $("btn-test-tone-delete").disabled = toneActive;
}

async function refreshToneLibrary(selectName = null) {
  const select = $("test-tone-select");
  if (!select) return;
  const res = await api("/api/audio/test-tones");
  toneFiles = Array.isArray(res.files) ? res.files : [];
  toneMaxBytes = res.max_bytes || TONE_MAX_BYTES_FALLBACK;
  const keep = selectName ?? select.value;
  select.replaceChildren();
  const builtin = document.createElement("option");
  builtin.value = "";
  builtin.textContent = "440 Hz sine (built-in)";
  select.appendChild(builtin);
  toneFiles.forEach((f) => {
    const opt = document.createElement("option");
    opt.value = f.name;
    opt.textContent = describeToneFile(f);  // textContent: filenames are untrusted
    select.appendChild(opt);
  });
  select.value = toneFiles.some((f) => f.name === keep) ? keep : "";
  const max = res.max_files || 10;
  $("test-tone-max").textContent = String(max);
  $("test-tone-count").textContent = `${toneFiles.length}/${max} files stored`;
  updateToneControls();
}

$("test-tone-select")?.addEventListener("change", updateToneControls);

$("btn-test-tone").addEventListener("click", async () => {
  const file = selectedToneFile();
  if (!toneActive && currentVolumeMode === "disabled") {
    const what = file ? `The test file "${file}"` : "The 440 Hz test tone";
    const ok = window.confirm(
      "Volume Mode is set to Disabled (0 dB full-scale pass-through).\n\n" +
      `${what} will play at the level stored in the signal (up to 0 dBFS). Make sure your downstream amplifier or preamp volume is turned down before continuing.`
    );
    if (!ok) return;
  }
  const res = await api("/api/audio/test-tone", "POST", toneActive ? null : {
    file: file || null,
    override_test_cap: Boolean($("test-tone-override")?.checked),
  });
  if (res.detail) {
    showToast(typeof res.detail === "string" ? res.detail : "Test tone failed");
    return;
  }
  if (res.playing) {
    const name = res.file ? `Playing "${res.file}"` : "Test tone playing";
    const msg = currentVolumeMode === "disabled"
      ? `${name} (0 dB pass-through)`
      : `${name} at ${res.volume.current_volume}% volume`;
    showToast(msg);
  } else {
    showToast("Test tone stopped");
  }
});

$("btn-test-tone-upload")?.addEventListener("click", async () => {
  const input = $("test-tone-file");
  const f = input.files?.[0];
  if (!f) { showToast("Choose a .wav file first"); return; }
  if (!/\.wav$/i.test(f.name)) { showToast("Only .wav files are supported"); return; }
  if (f.size > toneMaxBytes) {
    showToast(`File too large (max ${Math.round(toneMaxBytes / 1048576)} MB)`);
    return;
  }
  const btn = $("btn-test-tone-upload");
  btn.disabled = true;
  try {
    const picked = await readFileAsBase64(input);
    const res = await api("/api/audio/test-tones", "POST", {
      filename: picked.name,
      content_b64: picked.b64,
    });
    if (res.ok) {
      input.value = "";
      await refreshToneLibrary(res.uploaded.name);
      showToast(`Uploaded "${res.uploaded.name}"`);
    } else {
      showToast(typeof res.detail === "string" ? res.detail : "Upload failed");
    }
  } catch (err) {
    showToast("Upload failed");
  } finally {
    btn.disabled = toneActive;
  }
});

$("btn-test-tone-delete")?.addEventListener("click", async () => {
  const file = selectedToneFile();
  if (!file) return;
  if (!window.confirm(`Delete test tone file "${file}"?`)) return;
  const res = await api(`/api/audio/test-tones/${encodeURIComponent(file)}`, "DELETE");
  if (res.ok) {
    await refreshToneLibrary("");
    showToast(`Deleted "${file}"`);
  } else {
    showToast(typeof res.detail === "string" ? res.detail : "Delete failed");
  }
});

$("vol-mode").addEventListener("change", () => {
  const newMode = $("vol-mode").value;
  if (
    (currentVolumeMode === "hardware" && newMode === "software") ||
    (currentVolumeMode === "software" && newMode === "hardware")
  ) {
    const safeDefault = $("vol-curve").value === "linear" ? 25 : 70;
    if (Number($("vol-max").value) > safeDefault) {
      $("vol-max").value = safeDefault;
    }
    if (Number($("vol-power-on").value) > safeDefault) {
      $("vol-power-on").value = safeDefault;
    }
    alert(
      `Volume mode changed: Hardware and Software modes can produce different output levels at the same %.\n\nMax Volume has been reset to a safe default (${safeDefault}%) — please verify it for your system.`
    );
  }
});

$("vol-curve").addEventListener("change", () => {
  const curve = $("vol-curve").value;
  if (curve === "linear") {
    if (Number($("vol-max").value) > 25) {
      $("vol-max").value = 25;
    }
    if (Number($("vol-power-on").value) > 25) {
      $("vol-power-on").value = 25;
    }
    alert(
      "Volume scale changed: Linear mode is much louder at the same % than Logarithmic.\n\nMax Volume has been reset to a safe default (25%) — please verify it for your system."
    );
  } else if (curve === "logarithmic" && Number($("vol-max").value) <= 25) {
    $("vol-max").value = 70;
    alert(
      "Volume scale changed: Logarithmic mode scales gently across the slider compared to Linear.\n\nMax Volume has been reset to 70% — please verify it for your system."
    );
  }
});

$("save-volume").addEventListener("click", async () => {
  const mode = $("vol-mode").value;
  let confirmed = false;
  if (mode === "disabled" && isSelectedDeviceUsb()) {
    confirmed = promptUsbDisabledConfirm();
  }
  const res = await api("/api/config/volume", "PUT", {
    mode,
    curve: $("vol-curve").value,
    power_on_volume: Number($("vol-power-on").value),
    max_volume: Number($("vol-max").value),
    step_size: Number($("vol-step").value),
    hardware_mixer_name: $("vol-hw-mixer").value || "PCM",
    usb_disabled_confirmed: confirmed,
  });
  if (res.volume) {
    $("vol-max").value = res.volume.max_volume;
    $("vol-power-on").value = res.volume.power_on_volume;
  }
  if (res.fallback_to_software) {
    $("vol-mode").value = res.volume?.mode || "software";
    currentVolumeMode = $("vol-mode").value;
    showToast("No hardware mixer available — switched to Software DSP volume control");
    alert(
      `Hardware volume mode is not supported by this audio device:\n\n${res.hardware_error || "No usable ALSA playback mixer found."}\n\nHydra Sound automatically switched to Software DSP (CamillaDSP) volume control so your volume limit remains protected.`
    );
  } else if (res.usb_safety_muted) {
    showToast("Output muted until USB 0 dB pass-through is confirmed");
  } else {
    showToast("Volume settings saved");
  }
});

$("btn-confirm-usb-disabled").addEventListener("click", async () => {
  if (!promptUsbDisabledConfirm()) return;
  await api("/api/volume/confirm-usb-disabled", "POST");
  showToast("USB 0 dB pass-through confirmed and unmuted");
});

$("save-services").addEventListener("click", async () => {
  const devName = $("renderer-device-name").value.trim() || "Hydra Sound";
  const saveRes = await api("/api/config/renderers", "PUT", {
    device_name: devName,
    lock_mode: $("lock-mode").value,
    pause_timeout_seconds: Number($("pause-timeout").value),
    spotify: {
      enabled: $("sp-enabled").checked,
      device_name: devName,
      auth_mode: $("sp-auth").value,
      username: $("sp-user").value,
      password: $("sp-pass").value,
      bitrate: 320,
      normalisation: $("sp-normalisation").checked,
    },
    qobuz: {
      enabled: $("qb-enabled").checked,
      device_name: devName,
      auth_mode: $("qb-auth").value,
      email: $("qb-email").value,
      password: $("qb-pass").value,
    },
    airplay: { enabled: $("ap-enabled").checked, device_name: devName, version: "1" },
    dlna: { enabled: $("dlna-enabled").checked, device_name: devName },
    slimproto: {
      enabled: $("slim-enabled").checked,
      device_name: devName,
      server: $("slim-server").value.trim(),
      dsd: $("slim-dsd").value,
      idle_close_seconds: Number($("slim-idle").value) || 5,
      debug_log: $("slim-debug").checked,
    },
    googlecast: { enabled: $("gc-enabled").checked, device_name: devName },
    bluetooth: {
      enabled: $("bt-enabled").checked,
      device_name: devName,
      auto_trust: $("bt-auto-trust").checked,
    },
    usb_input: {
      enabled: $("usb-in-enabled").checked,
      input_type: $("usb-in-type")?.value || "auto",
      device_id: $("usb-in-device").value,
      device_name: $("usb-in-device").options[$("usb-in-device").selectedIndex]?.textContent || "Line / S/PDIF / USB Input",
      sample_rate: Number($("usb-in-rate").value) || 48000,
      bit_depth: Number($("usb-in-bits")?.value) || 24,
      route_to_output: $("usb-in-route-output") ? $("usb-in-route-output").checked : true,
      forward_aes67: $("usb-in-forward-aes67") ? $("usb-in-forward-aes67").checked : false,
      aes67_multicast_group: $("usb-in-aes67-group")?.value.trim() || "239.69.20.1",
      aes67_port: Number($("usb-in-aes67-port")?.value) || 5004,
      aes67_encoding: $("usb-in-aes67-encoding")?.value || "L24",
      aes67_stream_name: $("usb-in-aes67-name")?.value.trim() || "Hydra Sound Input",
    },
    vban: {
      enabled: $("vban-enabled").checked,
      port: Number($("vban-port").value) || 6980,
      stream_name: $("vban-stream").value.trim(),
      sender_ip: $("vban-sender").value.trim(),
      latency_ms: Number($("vban-latency").value) || 100,
    },
    aes67: {
      enabled: $("aes67-enabled").checked,
      sdp: $("aes67-sdp").value.trim(),
      multicast_group: $("aes67-group").value.trim(),
      port: Number($("aes67-port").value) || 5004,
      encoding: $("aes67-encoding").value,
      sample_rate: Number($("aes67-rate").value) || 48000,
      channels: Number($("aes67-channels").value) || 2,
      channel_offset: Number($("aes67-offset").value) || 0,
      source_ip: $("aes67-source").value.trim(),
      interface_ip: $("aes67-iface").value.trim(),
      latency_ms: Number($("aes67-latency").value) || 50,
      sap_discovery: $("aes67-sap").checked,
    },
  });
  if (saveRes && saveRes.detail) {
    const d = saveRes.detail;
    const msg = Array.isArray(d)
      ? d.map((e) => (e.msg || "").replace(/^Value error, /, "")).filter(Boolean).join("; ")
      : String(d);
    showToast(`Not saved: ${msg || "invalid settings"}`);
    return;
  }
  showToast("Service settings saved");
});

let moduleUpdatePollTimer = null;
let moduleUpdateWasRunning = false;

async function pollModuleUpdateStatus() {
  const statusEl = $("modules-update-status");
  const outEl = $("modules-update-output");
  if (!outEl) return;
  try {
    const st = await api("/api/modules/update/status");
    if (st.output) {
      outEl.textContent = st.output;
      outEl.scrollTop = outEl.scrollHeight;
    }
    if (st.running) {
      moduleUpdateWasRunning = true;
      if (statusEl) statusEl.textContent = `Updating ${st.display_name || st.module_id}…`;
      document.querySelectorAll("#modules-list button").forEach((b) => { b.disabled = true; });
      if (!moduleUpdatePollTimer) {
        moduleUpdatePollTimer = setInterval(pollModuleUpdateStatus, 1000);
      }
    } else {
      if (moduleUpdatePollTimer) {
        clearInterval(moduleUpdatePollTimer);
        moduleUpdatePollTimer = null;
      }
      document.querySelectorAll("#modules-list button").forEach((b) => { b.disabled = false; });
      if (moduleUpdateWasRunning) {
        moduleUpdateWasRunning = false;
        const name = st.display_name || st.module_id || "Module";
        if (st.ok === true) {
          if (statusEl) statusEl.textContent = `${name} updated successfully! Refreshing versions…`;
          showToast(`${name} updated`);
          $("btn-check-updates")?.click();
        } else if (st.ok === false) {
          if (statusEl) statusEl.textContent = `${name} update failed: ${st.error || "see console output below"}`;
          showToast(`Update failed: ${name}`);
        }
      }
    }
  } catch {}
}

$("btn-check-updates").addEventListener("click", async () => {
  const list = $("modules-list");
  list.textContent = "Checking GitHub releases…";
  const mods = await api("/api/modules/updates");
  list.innerHTML = "";
  mods.forEach((m) => {
    const row = document.createElement("div");
    row.className = "module-row";
    if (m.info_only) {
      // Built into Hydra: nothing to install. Flag when upstream is newer than reviewed.
      row.innerHTML = `
        <div>
          <strong></strong>
          <div class="hint"></div>
        </div>
        <span class="badge ${m.update_available ? "badge-accent" : ""}"></span>
      `;
      row.querySelector("strong").textContent = m.display_name;
      row.querySelector(".hint").textContent =
        `Installed: ${m.installed_version} | ${m.latest_version}`;
      row.querySelector(".badge").textContent = m.badge_text
        || (m.update_available ? "Upstream newer - review" : "Up to date");
      list.appendChild(row);
      return;
    }
    row.innerHTML = `
      <div>
        <strong>${m.display_name}</strong>
        <div class="hint">Installed: ${m.installed_version} | Latest: ${m.latest_version}</div>
      </div>
      <button class="btn btn-sm ${m.update_available ? "btn-primary" : "btn-outline"}">
        ${m.update_available ? "Update Available" : "Reinstall / Update"}
      </button>
    `;
    row.querySelector("button").addEventListener("click", async (ev) => {
      const btn = ev.currentTarget;
      btn.disabled = true;
      const statusEl = $("modules-update-status");
      const outEl = $("modules-update-output");
      const compileNote = (m.id === "spotify" || m.id === "qobuz" || m.id === "bluetooth" || m.id === "googlecast")
        ? " Compiling from source on Raspberry Pi can take several minutes; live output below."
        : " Please wait…";
      statusEl.textContent = `Updating ${m.display_name}…${compileNote}`;
      if (outEl) outEl.textContent = `Starting ${m.display_name} update…\n`;
      showToast(`Updating ${m.display_name}…`);
      try {
        const res = await api(`/api/modules/${m.id}/update`, "POST");
        if (res.ok) {
          await pollModuleUpdateStatus();
        } else {
          statusEl.textContent = `${m.display_name} update failed: ${res.error || res.detail || "see logs"}`;
          showToast(`Update failed: ${m.display_name}`);
          btn.disabled = false;
        }
      } catch (err) {
        statusEl.textContent = `${m.display_name} update request failed.`;
        btn.disabled = false;
      }
    });
    list.appendChild(row);
  });
});

function updateIrStatusText(irStatus) {
  const mode = $("ir-mode").value;
  if (mode === "gpio") {
    const g = irStatus.gpio || {};
    const keys = Object.entries(g.keymap || {}).map(([k, v]) => `${k}=${v}`).join(", ");
    $("flirc-status").textContent =
      `GPIO IR Receiver (Pin ${g.gpio_pin || $("ir-gpio-pin").value}): ${g.connected ? "Ready" : "Not detected (save & reboot)"}` +
      (keys ? ` | Learned: ${keys}` : " | No keys learned yet");
  } else if (mode === "flirc") {
    $("flirc-status").textContent = `FLIRC Connected: ${irStatus.flirc.connected ? "Yes" : "No"} (${irStatus.flirc.raw})`;
  } else {
    $("flirc-status").textContent = "IR Receiver is Disabled. Select FLIRC or GPIO and save to learn remote keys.";
  }
  const actEl = $("ir-activity-log");
  if (actEl) {
    const lines = irStatus.activity || [];
    const nextText = lines.length ? lines.join("\n") : "No IR activity recorded yet.";
    if (actEl.textContent !== nextText) {
      actEl.textContent = nextText;
      actEl.scrollTop = actEl.scrollHeight;
    }
  }
}

setInterval(async () => {
  if ($("tab-ir")?.classList.contains("active")) {
    try {
      updateIrStatusText(await api("/api/ir/status"));
    } catch {}
  }
}, 1500);

$("ir-mode").addEventListener("change", async () => {
  try {
    const irStatus = await api("/api/ir/status");
    updateIrStatusText(irStatus);
  } catch {}
});

$("save-ir").addEventListener("click", async () => {
  const res = await api("/api/config/ir", "PUT", {
    mode: $("ir-mode").value,
    gpio_pin: Number($("ir-gpio-pin").value),
  });
  showToast(res.gpio?.message || "IR settings saved");
  try {
    updateIrStatusText(await api("/api/ir/status"));
  } catch {}
});

document.querySelectorAll("[data-learn]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const mode = $("ir-mode").value;
    const learnBtns = document.querySelectorAll("[data-learn], #flirc-clear");
    learnBtns.forEach((b) => { b.disabled = true; });
    $("flirc-learn-msg").textContent = `Point remote at ${mode === "gpio" ? "GPIO IR receiver" : "FLIRC"} and press button for ${btn.dataset.learn}…`;
    const pollId = setInterval(async () => {
      try { updateIrStatusText(await api("/api/ir/status")); } catch {}
    }, 1000);
    try {
      const res = await api("/api/ir/learn", "POST", { action: btn.dataset.learn, mode });
      $("flirc-learn-msg").textContent = res.ok
        ? `Learned ${btn.dataset.learn}${res.hex ? ` (${res.hex})` : ""}!`
        : (res.error || res.output);
    } finally {
      clearInterval(pollId);
      learnBtns.forEach((b) => { b.disabled = false; });
      try { updateIrStatusText(await api("/api/ir/status")); } catch {}
    }
  });
});

$("flirc-clear").addEventListener("click", async () => {
  const mode = $("ir-mode").value;
  const res = await api("/api/ir/clear", "POST", { mode });
  $("flirc-learn-msg").textContent = res.ok ? (res.message || "Learned IR keys cleared.") : res.error;
  try {
    updateIrStatusText(await api("/api/ir/status"));
  } catch {}
});

$("net-mode").addEventListener("change", updateStaticIpFieldsState);

$("save-network").addEventListener("click", async () => {
  await api("/api/config/network", "PUT", {
    hostname: $("net-hostname").value,
    interface: $("net-iface").value,
    mode: $("net-mode").value,
    static_ip: $("net-ip").value,
    subnet_mask: $("net-mask").value,
    gateway: $("net-gw").value,
    dns: $("net-dns").value,
    wifi_ssid: $("wifi-ssid").value,
    wifi_password: $("wifi-pass").value,
    wifi_country: $("wifi-country").value.trim().toUpperCase() || "US",
  });
  showToast("Network configuration applied");
});

$("btn-scan-wifi").addEventListener("click", async () => {
  $("wifi-status-msg").textContent = "Scanning nearby Wi-Fi networks…";
  const country = encodeURIComponent($("wifi-country").value.trim().toUpperCase() || "US");
  const nets = await api(`/api/network/wifi/scan?country=${country}`);
  const sel = $("wifi-scan-list");
  sel.innerHTML = '<option value="">-- Select a Wi-Fi network --</option>';
  nets.forEach((n) => {
    const opt = document.createElement("option");
    opt.value = n.ssid;
    opt.textContent = `${n.ssid} (${n.signal}% / ${n.security})`;
    sel.appendChild(opt);
  });
  $("wifi-status-msg").textContent = nets.length ? `Found ${nets.length} network(s).` : "No Wi-Fi networks found.";
});

$("wifi-scan-list").addEventListener("change", (e) => {
  if (e.target.value) $("wifi-ssid").value = e.target.value;
});

$("btn-connect-wifi").addEventListener("click", async () => {
  const ssid = $("wifi-ssid").value.trim();
  if (!ssid) {
    showToast("Enter or select a Wi-Fi SSID");
    return;
  }
  $("wifi-status-msg").textContent = `Connecting to ${ssid}…`;
  const res = await api("/api/network/wifi/connect", "POST", {
    ssid,
    password: $("wifi-pass").value,
    country: $("wifi-country").value.trim().toUpperCase() || "US",
  });
  $("wifi-status-msg").textContent = res.ok ? `Connected to ${ssid}` : (res.error || res.output || "Connection failed");
  if (res.ok) {
    loadWifiRadio();
    loadWifiPowerSave();
  }
  showToast(res.ok ? `Connected to ${ssid}` : "Wi-Fi connection failed");
});


// Wi-Fi radio, band & power saving
let wifiPowerSaveOn = null;
let wifiRadioEnabled = null;

async function loadWifiRadio() {
  const info = $("wifi-radio-info"), badge = $("wifi-radio-badge"), btn = $("btn-wifi-radio-toggle");
  if (!info || !btn) return;
  try {
    const st = await api("/api/network/wifi/radio");
    renderWifiRadio(st);
  } catch {
    info.textContent = "Could not read Wi-Fi radio status.";
  }
}

function renderWifiRadio(st) {
  const info = $("wifi-radio-info"), badge = $("wifi-radio-badge"), btn = $("btn-wifi-radio-toggle");
  const bandSel = $("wifi-band-select"), bandMsg = $("wifi-band-msg");
  if (!st.available) {
    wifiRadioEnabled = null;
    if (badge) {
      badge.hidden = false;
      badge.textContent = "Wi-Fi N/A";
      badge.className = "badge";
    }
    info.textContent = "No Wi-Fi adapter or NetworkManager detected.";
    btn.disabled = true;
    return;
  }
  wifiRadioEnabled = !!st.wifi_enabled;
  if (badge) {
    badge.hidden = false;
    badge.textContent = wifiRadioEnabled ? "Wi-Fi ON" : "Wi-Fi OFF";
    badge.className = "badge " + (wifiRadioEnabled ? "badge-success" : "badge-accent");
  }
  const liveBand = st.live_band ? ` | Live: ${st.live_band}${st.live_freq_mhz ? ` (${st.live_freq_mhz} MHz)` : ""}` : "";
  info.textContent = `Interface ${st.interface || "wlan0"}: radio ${wifiRadioEnabled ? "ENABLED" : "DISABLED"}${liveBand}`;
  btn.textContent = wifiRadioEnabled ? "Disable Wi-Fi" : "Enable Wi-Fi";
  btn.disabled = false;
  if (bandSel && st.band) {
    bandSel.value = st.band;
  }
  if (bandMsg && !bandMsg.textContent) {
    const label = st.band === "5ghz" ? "5 GHz Only" : st.band === "2.4ghz" ? "2.4 GHz Only" : "Auto (2.4 & 5 GHz)";
    bandMsg.textContent = `Active band policy: ${label}${st.connection_name ? ` (${st.connection_name})` : ""}`;
  }
}

$("btn-wifi-radio-toggle")?.addEventListener("click", async () => {
  if (wifiRadioEnabled === null) return;
  const btn = $("btn-wifi-radio-toggle");
  btn.disabled = true;
  const target = !wifiRadioEnabled;
  const res = await api("/api/network/wifi/radio", "POST", { enabled: target });
  $("wifi-radio-msg").textContent = res.ok
    ? `Wi-Fi ${target ? "enabled" : "disabled"}.`
    : (res.error || "Failed to change Wi-Fi radio state.");
  if (res.ok && res.status) renderWifiRadio(res.status); else await loadWifiRadio();
  await loadWifiPowerSave();
  showToast(res.ok ? `Wi-Fi ${target ? "enabled" : "disabled"}` : "Wi-Fi radio change failed");
});

$("btn-wifi-band-apply")?.addEventListener("click", async () => {
  const bandSel = $("wifi-band-select"), btn = $("btn-wifi-band-apply"), msg = $("wifi-band-msg");
  if (!bandSel || !btn) return;
  const band = bandSel.value || "auto";
  btn.disabled = true;
  if (msg) msg.textContent = `Applying band policy (${band})…`;
  try {
    const res = await api("/api/network/wifi/band", "POST", { band });
    if (msg) {
      msg.textContent = res.ok
        ? (res.message || `Wi-Fi band set to ${band}.`)
        : (res.error || "Failed to set Wi-Fi band.");
    }
    if (res.ok && res.status) renderWifiRadio(res.status); else await loadWifiRadio();
    showToast(res.ok ? "Wi-Fi band updated" : "Wi-Fi band update failed");
  } finally {
    btn.disabled = false;
  }
});

async function loadWifiPowerSave() {
  const info = $("wifi-ps-info"), badge = $("wifi-ps-badge"), btn = $("btn-wifi-ps-toggle");
  if (!info || !btn) return;
  try {
    const st = await api("/api/network/wifi/power-save");
    renderWifiPowerSave(st);
  } catch {
    info.textContent = "Could not read Wi-Fi power-save status.";
  }
}

function renderWifiPowerSave(st) {
  const info = $("wifi-ps-info"), badge = $("wifi-ps-badge"), btn = $("btn-wifi-ps-toggle");
  if (!st.available) {
    wifiPowerSaveOn = null;
    badge.hidden = false;
    badge.textContent = "Unavailable";
    badge.className = "badge";
    info.textContent = st.interface ? `Power-save status is not readable on ${st.interface} (is 'iw' installed?).` : "No Wi-Fi interface detected.";
    btn.disabled = true;
    return;
  }
  wifiPowerSaveOn = !!st.enabled;
  badge.hidden = false;
  badge.textContent = st.enabled ? "Power saving ON" : "Power saving OFF";
  badge.className = "badge " + (st.enabled ? "badge-accent" : "badge-success");
  const saved = st.persisted === "unset" ? "no saved preference (OS default)" : `saved preference: ${st.persisted.toUpperCase()}`;
  info.textContent = `Interface ${st.interface}: currently ${st.enabled ? "ON" : "OFF"}; ${saved}.`;
  btn.textContent = st.enabled ? "Turn Power Saving Off" : "Turn Power Saving On";
  btn.disabled = false;
}

$("btn-wifi-ps-toggle")?.addEventListener("click", async () => {
  if (wifiPowerSaveOn === null) return;
  const btn = $("btn-wifi-ps-toggle");
  btn.disabled = true;
  const res = await api("/api/network/wifi/power-save", "POST", { enabled: !wifiPowerSaveOn });
  $("wifi-ps-msg").textContent = res.ok
    ? (res.persisted_nm ? "Applied and saved for future boots." : "Applied now and will be re-applied by Hydra Sound at startup.")
    : (res.error || "Failed to change Wi-Fi power saving.");
  if (res.ok && res.status) renderWifiPowerSave(res.status); else await loadWifiRadio();
loadWifiPowerSave();
  showToast(res.ok ? "Wi-Fi power saving updated" : "Wi-Fi power saving change failed");
});
loadWifiRadio();
loadWifiPowerSave();

$("btn-save-repo").addEventListener("click", async () => {
  const repo = $("sys-github-repo").value.trim();
  const loggingEnabled = $("sys-logging-enabled").checked;
  await api("/api/config/system", "PUT", { github_repo: repo, logging_enabled: loggingEnabled });
  showToast("GitHub repository saved");
});

$("btn-check-releases").addEventListener("click", async () => {
  const repo = $("sys-github-repo").value.trim();
  if (!repo) {
    showToast("Enter GitHub Repository (owner/repo) first");
    return;
  }
  await api("/api/config/system", "PUT", {
    github_repo: repo,
    logging_enabled: $("sys-logging-enabled").checked,
  });
  $("sys-release-msg").textContent = `Checking GitHub releases for ${repo}…`;
  const releases = await api("/api/system/releases");
  const sel = $("sys-release-select");
  sel.innerHTML = "";
  if (!releases.length) {
    sel.innerHTML = '<option value="">-- No releases found --</option>';
    $("sys-release-msg").textContent = "No GitHub releases found (check repo name or public visibility).";
    return;
  }
  releases.forEach((r, idx) => {
    const opt = document.createElement("option");
    opt.value = r.tag;
    if (r.tag === "main") {
      opt.textContent = "main [Latest Dev / Unreleased Commits] (branch)";
    } else {
      const latestMark = idx === 0 ? " [Latest Release]" : "";
      opt.textContent = `${r.tag}${latestMark} (${r.published_at})`;
    }
    sel.appendChild(opt);
  });
  $("sys-release-msg").textContent = `Found ${releases.length} release(s). Latest: ${releases[0].tag}`;
});

$("btn-install-release").addEventListener("click", async () => {
  const tag = $("sys-release-select").value;
  if (!tag) {
    showToast("Select a release version first");
    return;
  }
  if (!confirm(`Install Hydra Sound release ${tag} and restart service?`)) return;
  $("sys-release-msg").textContent = `Installing release ${tag}…`;
  const res = await api("/api/system/install-release", "POST", { tag });
  if (res.ok) {
    $("sys-release-msg").textContent = `Installed ${tag}. Restarting Hydra Sound…`;
    showToast(`Installed ${tag}; restarting…`);
  } else {
    $("sys-release-msg").textContent = res.detail || res.error || "Install failed";
    showToast("Release install failed");
  }
});

function formatUptime(secs) {
  if (typeof secs !== "number" || secs < 0) return "";
  const d = Math.floor(secs / 86400);
  const h = Math.floor((secs % 86400) / 3600);
  const m = Math.floor((secs % 3600) / 60);
  return [d ? `${d}d` : "", h ? `${h}h` : "", `${m}m`].filter(Boolean).join(" ");
}

async function loadHardwareInfo() {
  const el = $("sys-hw-info");
  if (!el) return;
  try {
    const hw = await api("/api/system/hardware");
    const lines = [
      `Model: ${hw.model || "Unknown"}${hw.revision ? ` (Rev ${hw.revision})` : ""}${hw.serial ? ` | Serial: ${hw.serial}` : ""}`,
      `CPU: ${hw.cpu_cores || "?"} cores (${hw.arch || "unknown"})${hw.cpu_max_mhz ? ` @ ${(hw.cpu_max_mhz / 1000).toFixed(2)} GHz max` : ""} | RAM: ${hw.ram_total_gb ?? "?"} GB (${hw.ram_used_percent ?? "?"}% used)`,
      `Storage (/): ${hw.storage_total_gb ?? "?"} GB total (${hw.storage_used_gb ?? "?"} GB used, ${hw.storage_free_gb ?? "?"} GB free)`,
      `OS: ${hw.os || "Unknown"} | Kernel: ${hw.kernel || "Unknown"}${typeof hw.uptime_seconds === "number" ? ` | Uptime: ${formatUptime(hw.uptime_seconds)}` : ""}`,
    ];
    el.innerHTML = lines.map((l) => `<div>${l}</div>`).join("");
  } catch {
    el.textContent = "Unable to load hardware info.";
  }
}

async function loadFirmwareInfo(refresh = false) {
  const infoEl = $("sys-fw-info");
  const badge = $("sys-fw-badge");
  const btnUpdate = $("btn-update-firmware");
  if (!infoEl) return;
  try {
    const fw = await api(`/api/system/firmware${refresh ? "?refresh=true" : ""}`);
    if (!fw.supported) {
      infoEl.textContent = `${fw.model ? `${fw.model}: ` : ""}${fw.message || "Bootloader EEPROM not supported on this board."}`;
      if (badge) badge.hidden = true;
      if (btnUpdate) btnUpdate.disabled = true;
      return;
    }
    const rel = fw.release ? ` | Release: ${fw.release}` : "";
    infoEl.textContent = `Model: ${fw.model} | Current: ${fw.current} | Latest Official: ${fw.latest}${rel}`;
    if (badge) {
      if (fw.reboot_required) {
        badge.textContent = "Reboot Required";
        badge.className = "badge badge-accent";
      } else if (fw.update_available) {
        badge.textContent = "Update Available";
        badge.className = "badge badge-accent";
      } else {
        badge.textContent = "Up to Date";
        badge.className = "badge badge-success";
      }
      badge.hidden = false;
    }
    if (btnUpdate) {
      btnUpdate.disabled = !fw.supported;
      btnUpdate.textContent = fw.update_available ? "Update Firmware to Latest" : "Reinstall / Update Firmware";
    }
  } catch (err) {
    infoEl.textContent = "Unable to query Raspberry Pi firmware status.";
    if (btnUpdate) btnUpdate.disabled = true;
  }
}

$("btn-check-firmware")?.addEventListener("click", async () => {
  const btn = $("btn-check-firmware");
  btn.disabled = true;
  $("sys-fw-msg").textContent = "Refreshing official rpi-eeprom archive and checking firmware…";
  try {
    await loadFirmwareInfo(true);
    $("sys-fw-msg").textContent = "Firmware check complete.";
  } finally {
    btn.disabled = false;
  }
});

$("btn-update-firmware")?.addEventListener("click", async () => {
  if (!confirm("Stage the latest official Raspberry Pi bootloader firmware update? A reboot will be required to finish.")) return;
  const btn = $("btn-update-firmware");
  btn.disabled = true;
  $("sys-fw-msg").textContent = "Updating rpi-eeprom and staging official bootloader firmware…";
  showToast("Updating Raspberry Pi firmware…");
  try {
    const res = await api("/api/system/firmware/update", "POST");
    if (res.ok) {
      $("sys-fw-msg").textContent = "Firmware update staged! Click 'Reboot Raspberry Pi' below to complete installation.";
      showToast("Firmware staged; reboot required");
      await loadFirmwareInfo(false);
    } else {
      $("sys-fw-msg").textContent = res.error || "Firmware update failed.";
      showToast("Firmware update failed");
    }
  } finally {
    btn.disabled = false;
  }
});

let osUpdatePollTimer = null;

async function pollOsUpdateStatus() {
  const btn = $("btn-os-update");
  const msgEl = $("sys-os-msg");
  const outEl = $("sys-os-output");
  if (!outEl || !msgEl) return;
  try {
    const st = await api("/api/system/os-update/status");
    if (st.output) {
      outEl.textContent = st.output;
      outEl.scrollTop = outEl.scrollHeight;
    }
    if (st.running) {
      if (btn) btn.disabled = true;
      msgEl.textContent = "Running apt-get update && apt-get upgrade -y…";
      if (!osUpdatePollTimer) {
        osUpdatePollTimer = setInterval(pollOsUpdateStatus, 1000);
      }
    } else {
      if (osUpdatePollTimer) {
        clearInterval(osUpdatePollTimer);
        osUpdatePollTimer = null;
      }
      if (btn) btn.disabled = false;
      if (st.ok === true) {
        msgEl.textContent = st.reboot_required
          ? "OS packages updated! A reboot is recommended (click 'Reboot Raspberry Pi' below)."
          : "OS packages updated successfully.";
        loadHardwareInfo();
      } else if (st.ok === false) {
        msgEl.textContent = st.error || "OS package update failed.";
      }
    }
  } catch {}
}

$("btn-os-update")?.addEventListener("click", async () => {
  if (!confirm("Run apt-get update && apt-get upgrade -y to update Raspberry Pi OS packages? This may take several minutes.")) return;
  const btn = $("btn-os-update");
  const msgEl = $("sys-os-msg");
  const outEl = $("sys-os-output");
  btn.disabled = true;
  msgEl.textContent = "Starting apt-get update && apt-get upgrade -y…";
  if (outEl) outEl.textContent = "$ apt-get update && apt-get upgrade -y\n";
  showToast("Updating OS packages…");
  const res = await api("/api/system/os-update", "POST");
  if (!res.ok) {
    msgEl.textContent = res.error || "Failed to start OS package update.";
    btn.disabled = false;
    showToast("OS update failed");
    return;
  }
  await pollOsUpdateStatus();
});


// Network speed & audio quality test
let speedPollTimer = null;

async function loadSpeedInterfaces() {
  const sel = $("sys-speed-iface");
  if (!sel) return;
  try {
    const info = await api("/api/system/speedtest/interfaces");
    const prev = sel.value;
    if (!info.interfaces.length) {
      sel.innerHTML = '<option value="">No connected interface</option>';
      return;
    }
    sel.innerHTML = info.interfaces
      .map((i) => `<option value="${speedEsc(i.name)}">${i.type === "ethernet" ? "Ethernet" : "Wi-Fi"} (${speedEsc(i.name)}, ${speedEsc(i.ip)})</option>`)
      .join("");
    sel.value = info.interfaces.some((i) => i.name === prev) ? prev : info.default;
  } catch {}
}

function speedEsc(v) {
  return String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function renderSpeedResult(r) {
  const el = $("sys-speed-result");
  const badge = $("sys-speed-badge");
  if (!el || !r) return;
  const v = r.verdict;
  const icon = { good: "✔", warn: "⚠", bad: "✖", ok: "✔", marginal: "⚠", fail: "✖" };
  const f = (x, unit) => (x === null || x === undefined ? "—" : `${x} ${unit}`);
  if (badge) {
    badge.hidden = false;
    badge.textContent = v.grade;
    badge.className = "badge " + (v.grade === "Excellent" || v.grade === "Good" ? "badge-success" : v.grade === "Fair" ? "badge-accent" : "badge-danger");
  }
  const rows = [
    ["Interface tested", r.interface ? `${speedEsc(r.interface.name)} (${r.interface.type === "ethernet" ? "Ethernet" : "Wi-Fi"})` : "default route"],
    ["Download (median / sustained)", `${f(r.download.median_mbps, "Mbps")} / ${f(r.download.p10_mbps, "Mbps")}`],
    ["Upload (median)", r.upload ? f(r.upload.median_mbps, "Mbps") : "—"],
    ["Internet latency (min / median / p95)", `${f(r.latency.min_ms, "ms")} / ${f(r.latency.median_ms, "ms")} / ${f(r.latency.p95_ms, "ms")}`],
    ["Internet jitter", f(r.latency.jitter_ms, "ms")],
    ["Packet loss", `${r.latency.loss_pct}%`],
    ["Latency under load (median)", f(r.latency_under_load.median_ms, "ms")],
  ];
  if (r.local && r.local.avg_ms !== null) rows.push(["Router " + speedEsc(r.local.gateway) + " (latency / jitter / loss)", `${f(r.local.avg_ms, "ms")} / ${f(r.local.jitter_ms, "ms")} / ${r.local.loss_pct}%`]);
  if (r.wifi) rows.push(["Wi-Fi", `${speedEsc(r.wifi.ssid)} ${f(r.wifi.signal_dbm, "dBm")} @ ${f(r.wifi.link_mbps, "Mbps")}`]);
  el.innerHTML =
    `<p><strong>${speedEsc(v.summary)}</strong></p>` +
    `<table style="width:100%; border-collapse: collapse; margin: 8px 0;">` +
    rows.map(([k, val]) => `<tr><td style="padding:3px 8px 3px 0;">${k}</td><td><strong>${val}</strong></td></tr>`).join("") +
    `</table>` +
    `<div class="hint"><strong>Checks</strong><br>` +
    v.checks.map((c) => `${icon[c.level]} ${speedEsc(c.name)}: ${speedEsc(c.detail)}`).join("<br>") +
    `</div><div class="hint" style="margin-top:8px;"><strong>Streaming suitability</strong><br>` +
    v.formats.map((x) => `${icon[x.status]} ${speedEsc(x.label)} (needs ~${x.needs_mbps} Mbps)`).join("<br>") +
    `</div><div class="hint" style="margin-top:8px;"><strong>Recommendations</strong><br>` +
    v.tips.map((t) => `• ${speedEsc(t)}`).join("<br>") +
    `</div><div class="hint" style="margin-top:6px;">Server: ${speedEsc(r.server)}</div>`;
  el.hidden = false;
}

async function pollSpeedTest() {
  const btn = $("btn-speedtest");
  const msg = $("sys-speed-msg");
  const bar = $("sys-speed-progress");
  try {
    const st = await api("/api/system/speedtest/status");
    if (st.running) {
      if (btn) btn.disabled = true;
      if (bar) { bar.hidden = false; bar.value = st.progress; }
      if (msg) msg.textContent = st.message;
      if (!speedPollTimer) speedPollTimer = setInterval(pollSpeedTest, 800);
    } else {
      if (speedPollTimer) { clearInterval(speedPollTimer); speedPollTimer = null; }
      if (btn) btn.disabled = false;
      if (bar) bar.hidden = true;
      if (st.error) {
        if (msg) msg.textContent = st.error;
      } else if (st.result) {
        if (msg) msg.textContent = "Test complete.";
        renderSpeedResult(st.result);
      }
    }
  } catch {}
}

$("btn-speedtest")?.addEventListener("click", async () => {
  const btn = $("btn-speedtest");
  btn.disabled = true;
  $("sys-speed-result").hidden = true;
  $("sys-speed-msg").textContent = "Starting network test…";
  const res = await api("/api/system/speedtest", "POST", { interface: $("sys-speed-iface")?.value || null });
  if (!res.ok) {
    $("sys-speed-msg").textContent = res.error || "Could not start the test.";
    btn.disabled = false;
    return;
  }
  await pollSpeedTest();
});
loadSpeedInterfaces();
pollSpeedTest();

let sshCurrentlyEnabled = false;

async function loadSshStatus() {
  const infoEl = $("sys-ssh-info");
  const badge = $("sys-ssh-badge");
  const btnToggle = $("btn-ssh-toggle");
  const btnCreds = $("btn-ssh-creds");
  if (!infoEl) return;
  try {
    const st = await api("/api/system/ssh");
    if (!st.supported) {
      infoEl.textContent = st.message || "SSH management not available on this host.";
      if (badge) badge.hidden = true;
      if (btnToggle) btnToggle.disabled = true;
      if (btnCreds) btnCreds.disabled = true;
      return;
    }
    sshCurrentlyEnabled = Boolean(st.enabled || st.active);
    const usersText = (st.users && st.users.length) ? ` | Available logins: ${st.users.join(", ")}` : "";
    infoEl.textContent = `Service (${st.unit || "ssh"}): ${st.active ? "Running" : "Stopped"} (${st.enabled ? "Enabled at boot" : "Disabled at boot"})${usersText}`;
    if (badge) {
      if (st.active && st.enabled) {
        badge.textContent = "Enabled (Active)";
        badge.className = "badge badge-success";
      } else if (st.active || st.enabled) {
        badge.textContent = st.active ? "Active" : "Enabled";
        badge.className = "badge badge-accent";
      } else {
        badge.textContent = "Disabled";
        badge.className = "badge";
      }
      badge.hidden = false;
    }
    if (btnToggle) {
      btnToggle.disabled = false;
      btnToggle.textContent = sshCurrentlyEnabled ? "Disable SSH" : "Enable SSH";
    }
    if (btnCreds) btnCreds.disabled = false;
    const userInput = $("ssh-username");
    if (userInput && !userInput.value && st.default_user) {
      userInput.value = st.default_user;
    }
  } catch {
    infoEl.textContent = "Unable to query SSH status.";
    if (btnToggle) btnToggle.disabled = true;
    if (btnCreds) btnCreds.disabled = true;
  }
}

$("btn-ssh-toggle")?.addEventListener("click", async () => {
  const nextEnabled = !sshCurrentlyEnabled;
  const actionLabel = nextEnabled ? "Enable" : "Disable";
  if (!confirm(`${actionLabel} SSH remote access on this Raspberry Pi?`)) return;
  const btn = $("btn-ssh-toggle");
  btn.disabled = true;
  $("sys-ssh-msg").textContent = `${nextEnabled ? "Enabling" : "Disabling"} SSH…`;
  try {
    const res = await api("/api/system/ssh/toggle", "POST", { enabled: nextEnabled });
    if (res.ok) {
      $("sys-ssh-msg").textContent = `SSH ${nextEnabled ? "enabled and started" : "disabled and stopped"}.`;
      showToast(`SSH ${nextEnabled ? "enabled" : "disabled"}`);
      await loadSshStatus();
    } else {
      $("sys-ssh-msg").textContent = res.error || "Failed to update SSH state.";
      showToast("SSH update failed");
    }
  } finally {
    btn.disabled = false;
  }
});

$("btn-ssh-creds")?.addEventListener("click", async () => {
  const username = $("ssh-username").value.trim();
  const password = $("ssh-password").value;
  if (!username || !password) {
    showToast("Enter both SSH username and password");
    return;
  }
  const btn = $("btn-ssh-creds");
  btn.disabled = true;
  $("sys-ssh-msg").textContent = `Updating credentials for ${username}…`;
  try {
    const res = await api("/api/system/ssh/credentials", "POST", { username, password });
    if (res.ok) {
      $("ssh-password").value = "";
      $("sys-ssh-msg").textContent = res.created
        ? `Created user '${res.username}' (with sudo) and set SSH password.`
        : `Updated SSH password for '${res.username}'.`;
      showToast(`SSH password set for ${res.username}`);
      await loadSshStatus();
    } else {
      $("sys-ssh-msg").textContent = res.error || "Failed to update SSH credentials.";
      showToast("Failed to set SSH credentials");
    }
  } finally {
    btn.disabled = false;
  }
});

function formatBytes(bytes) {
  if (typeof bytes !== "number") return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function updateSelectedBackupButtons() {
  const sel = $("sys-backup-select");
  const val = sel ? sel.value : "";
  const btnRestore = $("btn-backup-restore-server");
  const btnDel = $("btn-backup-delete-server");
  const linkDl = $("btn-backup-download-selected");
  if (btnRestore) btnRestore.disabled = !val;
  if (btnDel) btnDel.disabled = !val;
  if (linkDl) {
    if (val) {
      linkDl.href = `/api/system/backups/${encodeURIComponent(val)}/download`;
      linkDl.hidden = false;
    } else {
      linkDl.hidden = true;
    }
  }
}

async function loadServerBackups() {
  const sel = $("sys-backup-select");
  if (!sel) return;
  try {
    const items = await api("/api/system/backups");
    sel.innerHTML = "";
    if (!items.length) {
      sel.innerHTML = '<option value="">-- No server backups yet --</option>';
    } else {
      items.forEach((b) => {
        const opt = document.createElement("option");
        opt.value = b.filename;
        const ver = b.app_version ? `v${b.app_version.replace(/^v/, "")} | ` : "";
        opt.textContent = `${b.filename} (${ver}${formatBytes(b.size_bytes)})`;
        sel.appendChild(opt);
      });
    }
  } catch {
    sel.innerHTML = '<option value="">-- Unable to load backups --</option>';
  }
  updateSelectedBackupButtons();
}

$("sys-backup-select")?.addEventListener("change", updateSelectedBackupButtons);

$("sys-backup-file")?.addEventListener("change", (e) => {
  const btn = $("btn-backup-restore-file");
  if (btn) btn.disabled = !(e.target.files && e.target.files.length > 0);
});

$("btn-backup-server")?.addEventListener("click", async () => {
  const btn = $("btn-backup-server");
  btn.disabled = true;
  $("sys-backup-msg").textContent = "Creating backup on server…";
  try {
    const res = await api("/api/system/backups/create", "POST");
    if (res.ok) {
      $("sys-backup-msg").textContent = `Saved backup: ${res.filename} (${formatBytes(res.size_bytes)})`;
      showToast(`Backup saved: ${res.filename}`);
      await loadServerBackups();
    } else {
      $("sys-backup-msg").textContent = res.error || "Backup failed.";
      showToast("Backup failed");
    }
  } finally {
    btn.disabled = false;
  }
});

async function handleRestoreResponse(res, retryFn) {
  if (res.version_mismatch && !res.ok) {
    const okProceed = confirm(
      `${res.warning}\n\nRestoring a backup from a different Hydra Sound version may have incompatible settings. Restore anyway?`
    );
    if (!okProceed) {
      $("sys-backup-msg").textContent = `Restore cancelled (${res.warning})`;
      return;
    }
    const forced = await retryFn();
    return handleRestoreResponse(forced, retryFn);
  }
  if (res.ok) {
    const impNote = res.restored_impulses ? ` (${res.restored_impulses} Room EQ impulse file(s) restored)` : "";
    const verNote = res.version_mismatch ? ` [restored from ${res.backup_version} onto ${res.current_version}]` : "";
    $("sys-backup-msg").textContent = `Settings restored successfully${impNote}${verNote}.`;
    showToast("Settings restored");
    await loadConfig();
  } else {
    $("sys-backup-msg").textContent = res.detail || res.error || "Restore failed.";
    showToast("Restore failed");
  }
}

$("btn-backup-restore-server")?.addEventListener("click", async () => {
  const filename = $("sys-backup-select").value;
  if (!filename) return;
  if (!confirm(`Restore Hydra Sound settings and Room EQ from '${filename}'? Current settings will be overwritten.`)) return;
  const btn = $("btn-backup-restore-server");
  btn.disabled = true;
  $("sys-backup-msg").textContent = `Restoring ${filename}…`;
  try {
    const res = await api(`/api/system/backups/${encodeURIComponent(filename)}/restore`, "POST", { force: false });
    await handleRestoreResponse(res, () =>
      api(`/api/system/backups/${encodeURIComponent(filename)}/restore`, "POST", { force: true })
    );
  } finally {
    btn.disabled = false;
  }
});

$("btn-backup-delete-server")?.addEventListener("click", async () => {
  const filename = $("sys-backup-select").value;
  if (!filename) return;
  if (!confirm(`Delete server backup '${filename}'?`)) return;
  const res = await api(`/api/system/backups/${encodeURIComponent(filename)}`, "DELETE");
  if (res.ok) {
    $("sys-backup-msg").textContent = `Deleted backup ${filename}.`;
    showToast("Backup deleted");
    await loadServerBackups();
  }
});

$("btn-backup-restore-file")?.addEventListener("click", async () => {
  const fileInput = $("sys-backup-file");
  const file = fileInput?.files?.[0];
  if (!file) return;
  if (!confirm(`Upload and restore settings from '${file.name}'? Current settings will be overwritten.`)) return;
  const btn = $("btn-backup-restore-file");
  btn.disabled = true;
  $("sys-backup-msg").textContent = `Uploading and restoring ${file.name}…`;
  try {
    const buf = await file.arrayBuffer();
    const bytes = new Uint8Array(buf);
    let binary = "";
    const chunkSize = 0x8000;
    for (let i = 0; i < bytes.length; i += chunkSize) {
      binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize));
    }
    const b64 = btoa(binary);
    const res = await api("/api/system/backups/restore-upload", "POST", {
      filename: file.name,
      content_b64: b64,
      force: false,
    });
    await handleRestoreResponse(res, () =>
      api("/api/system/backups/restore-upload", "POST", {
        filename: file.name,
        content_b64: b64,
        force: true,
      })
    );
  } finally {
    btn.disabled = false;
  }
});

$("btn-reboot").addEventListener("click", async () => {
  if (!confirm("Reboot the Raspberry Pi now?")) return;
  await api("/api/system/power", "POST", { action: "reboot" });
  showToast("Rebooting Raspberry Pi…");
});

$("btn-shutdown").addEventListener("click", async () => {
  if (!confirm("Shut down the Raspberry Pi now?")) return;
  await api("/api/system/power", "POST", { action: "shutdown" });
  showToast("Shutting down Raspberry Pi…");
});

async function loadSystemLogs() {
  const data = await api("/api/system/logs");
  const statusLabel = data.enabled ? "Enabled" : "Disabled";
  $("sys-logs-meta").textContent =
    `Logging: ${statusLabel} — Showing ${data.count} / ${data.max_entries || 2000} entries (${data.path || "log file"})`;
  const out = $("sys-logs-output");
  out.textContent = data.lines.length ? data.lines.join("\n") : "(Log is empty)";
  out.scrollTop = out.scrollHeight;
}

$("sys-logging-enabled").addEventListener("change", async () => {
  const enabled = $("sys-logging-enabled").checked;
  const repo = $("sys-github-repo").value.trim();
  await api("/api/config/system", "PUT", { github_repo: repo, logging_enabled: enabled });
  showToast(enabled ? "File logging enabled" : "File logging disabled (SD card protection)");
  await loadSystemLogs();
});

$("btn-refresh-logs").addEventListener("click", loadSystemLogs);

$("btn-clear-logs").addEventListener("click", async () => {
  await api("/api/system/logs/clear", "POST");
  await loadSystemLogs();
  showToast("System logs cleared");
});

// ======================== Room & Speaker EQ ========================
function getEditingPreset() {
  const pid = $("eq-preset-select")?.value;
  return (eqState.presets || []).find((p) => p.id === pid) || null;
}

function loadEQState(eq) {
  eqState = eq || { enabled: false, active_preset_id: null, presets: [] };
  if ($("eq-enabled")) $("eq-enabled").checked = Boolean(eqState.enabled);

  const quick = $("eq-quick-select");
  const sel = $("eq-preset-select");
  if (quick) {
    quick.innerHTML = '<option value="off">Off</option>';
    (eqState.presets || []).forEach((p) => {
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.name;
      quick.appendChild(opt);
    });
    quick.value = eqState.enabled && eqState.active_preset_id ? eqState.active_preset_id : "off";
  }
  if ($("eq-quick-note")) {
    $("eq-quick-note").textContent = eqState.enabled && eqState.active_preset_id ? "Active" : "Bypassed";
  }
  if (sel) {
    const prev = sel.value;
    sel.innerHTML = "";
    (eqState.presets || []).forEach((p) => {
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.name;
      sel.appendChild(opt);
    });
    if (eqState.active_preset_id && (eqState.presets || []).some((p) => p.id === eqState.active_preset_id)) {
      sel.value = eqState.active_preset_id;
    } else if (prev && (eqState.presets || []).some((p) => p.id === prev)) {
      sel.value = prev;
    }
  }
  renderSelectedEQPreset();
}

// Show which impulse file each channel's FIR was imported from (the stored copy is renamed).
function renderFirFiles(preset) {
  const el = $("eq-fir-files");
  if (!el) return;
  const side = (path, source) => {
    if (!path) return "none";
    return source || "imported before file names were recorded";
  };
  const hasFir = preset && (preset.left_impulse_path || preset.right_impulse_path);
  el.hidden = !hasFir;
  el.textContent = hasFir
    ? `FIR files — Left: ${side(preset.left_impulse_path, preset.left_impulse_source)} · ` +
      `Right: ${side(preset.right_impulse_path, preset.right_impulse_source)}`
    : "";
}

function renderSelectedEQPreset() {
  const preset = getEditingPreset();
  const tbody = $("eq-bands-body");
  if (!tbody) return;
  tbody.innerHTML = "";
  if (!preset) {
    renderFirFiles(null);
    $("eq-preset-meta").textContent = "No presets yet — click New or import a REW, rePhase or DecayCore file below.";
    $("eq-delay-left").value = 0;
    $("eq-delay-right").value = 0;
    drawEQChart([]);
    return;
  }
  $("eq-target-curve").value = preset.target_curve || "harman";
  $("eq-delay-left").value = preset.left_delay_ms || 0;
  $("eq-delay-right").value = preset.right_delay_ms || 0;

  const firInfo = (preset.left_impulse_path || preset.right_impulse_path)
    ? ` · FIR: ${preset.impulse_taps || "?"} taps @ ${preset.impulse_sample_rate || "?"} Hz`
    : "";
  $("eq-preset-meta").textContent =
    `Source: ${preset.source_type}${firInfo} · Bands: ${(preset.bands || []).length}`;
  renderFirFiles(preset);

  (preset.bands || []).forEach((b, idx) => {
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td><input type="checkbox" class="eq-b-on" ${b.enabled ? "checked" : ""} /></td>
      <td><select class="eq-ch">
        <option value="both" ${b.channel === "both" ? "selected" : ""}>Both</option>
        <option value="left" ${b.channel === "left" ? "selected" : ""}>Left</option>
        <option value="right" ${b.channel === "right" ? "selected" : ""}>Right</option>
      </select></td>
      <td><select class="eq-type">
        <option value="Peaking" ${b.type === "Peaking" ? "selected" : ""}>Peaking</option>
        <option value="LowShelf" ${b.type === "LowShelf" ? "selected" : ""}>LowShelf</option>
        <option value="HighShelf" ${b.type === "HighShelf" ? "selected" : ""}>HighShelf</option>
        <option value="Lowpass" ${b.type === "Lowpass" ? "selected" : ""}>Lowpass</option>
        <option value="Highpass" ${b.type === "Highpass" ? "selected" : ""}>Highpass</option>
      </select></td>
      <td><input type="number" class="eq-freq" min="10" max="24000" step="0.5" value="${b.freq}" /></td>
      <td><input type="number" class="eq-gain" min="-24" max="12" step="0.1" value="${b.gain}" /></td>
      <td><input type="number" class="eq-q" min="0.1" max="25" step="0.05" value="${b.q}" /></td>
      <td><button class="btn btn-sm btn-outline eq-del" data-idx="${idx}">×</button></td>
    `;
    tr.querySelectorAll("input, select").forEach((inp) => {
      inp.addEventListener("change", () => {
        preset.bands = collectBandsFromTable();
        drawEQChart(preset);
      });
    });
    tr.querySelector(".eq-del").addEventListener("click", () => {
      preset.bands.splice(idx, 1);
      renderSelectedEQPreset();
    });
    tbody.appendChild(tr);
  });
  drawEQChart(preset);
}

function collectBandsFromTable() {
  const rows = document.querySelectorAll("#eq-bands-body tr");
  return Array.from(rows).map((tr) => ({
    enabled: tr.querySelector(".eq-b-on").checked,
    channel: tr.querySelector(".eq-ch").value,
    type: tr.querySelector(".eq-type").value,
    freq: Number(tr.querySelector(".eq-freq").value) || 1000,
    gain: Number(tr.querySelector(".eq-gain").value) || 0,
    q: Number(tr.querySelector(".eq-q").value) || 1.0,
  }));
}

async function drawEQChart(preset) {
  const canvas = $("eq-chart");
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  const W = canvas.width;
  const H = canvas.height;
  ctx.clearRect(0, 0, W, H);

  const bands = Array.isArray(preset) ? preset : (preset?.bands || []);
  const targetCurve = (!Array.isArray(preset) && preset?.target_curve) || "harman";
  const peakImp = (!Array.isArray(preset) && preset?.impulse_peak_gain_db) || 0;
  const data = await api("/api/eq/preview", "POST", {
    bands,
    target_curve: targetCurve,
    impulse_peak_gain_db: peakImp,
  });

  const padL = 42, padR = 16, padT = 16, padB = 26;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const minDb = -18, maxDb = 18;
  const xOf = (f) => padL + ((Math.log10(Math.max(20, Math.min(20000, f))) - Math.log10(20)) / 3.0) * plotW;
  const yOf = (db) => padT + ((maxDb - Math.max(minDb, Math.min(maxDb, db))) / (maxDb - minDb)) * plotH;

  // Grid
  ctx.strokeStyle = "#30363d";
  ctx.fillStyle = "#8b949e";
  ctx.font = "11px sans-serif";
  ctx.lineWidth = 1;
  [20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000].forEach((f) => {
    const x = xOf(f);
    ctx.beginPath();
    ctx.moveTo(x, padT);
    ctx.lineTo(x, H - padB);
    ctx.stroke();
    ctx.fillText(f >= 1000 ? `${f / 1000}k` : `${f}`, x - 8, H - 8);
  });
  [-12, -6, 0, 6, 12].forEach((db) => {
    const y = yOf(db);
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(W - padR, y);
    ctx.stroke();
    ctx.fillText(`${db > 0 ? "+" : ""}${db}`, 6, y + 4);
  });

  const plotLine = (freqs, vals, color, width = 2, dash = []) => {
    if (!freqs || !vals || !freqs.length) return;
    ctx.save();
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.setLineDash(dash);
    ctx.beginPath();
    freqs.forEach((f, i) => {
      const x = xOf(f);
      const y = yOf(vals[i]);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();
    ctx.restore();
  };

  plotLine(data.freqs, data.target, "#8b949e", 1.5, [4, 4]);
  if (!Array.isArray(preset) && preset?.measurement_freqs?.length) {
    plotLine(preset.measurement_freqs, preset.measurement_spl, "#f59e0b", 1.5);
    const pred = data.freqs.map((f, i) => {
      const m = preset.measurement_spl[Math.min(i, preset.measurement_spl.length - 1)] || 0;
      return m + (data.biquad_left[i] || 0);
    });
    plotLine(data.freqs, pred, "#3fb950", 2);
  }
  plotLine(data.freqs, data.biquad_left, "#38bdf8", 2);
  if (data.biquad_right.some((v, i) => Math.abs(v - data.biquad_left[i]) > 0.05)) {
    plotLine(data.freqs, data.biquad_right, "#f472b6", 2, [5, 3]);
  }
  if ($("eq-chart-legend")) {
    $("eq-chart-legend").textContent = `Headroom Pre-Gain: -${data.headroom_db > 0 ? (data.headroom_db + 0.1).toFixed(1) : "0.0"} dB`;
  }
}

$("eq-quick-select")?.addEventListener("change", async () => {
  const val = $("eq-quick-select").value;
  const enabled = val !== "off";
  const next = {
    ...eqState,
    enabled,
    active_preset_id: enabled ? val : eqState.active_preset_id,
  };
  const res = await api("/api/eq", "PUT", next);
  if (res.ok) {
    loadEQState(res.eq);
    showToast(enabled ? "Room EQ enabled" : "Room EQ bypassed (Bit-Perfect)");
  }
});

$("eq-enabled")?.addEventListener("change", async () => {
  const enabled = $("eq-enabled").checked;
  const next = { ...eqState, enabled };
  const res = await api("/api/eq", "PUT", next);
  if (res.ok) {
    loadEQState(res.eq);
    showToast(enabled ? "Room EQ enabled" : "Room EQ disabled");
  }
});

$("eq-preset-select")?.addEventListener("change", renderSelectedEQPreset);

$("btn-eq-add-band")?.addEventListener("click", () => {
  const preset = getEditingPreset();
  if (!preset) { showToast("Create or import a preset first"); return; }
  preset.bands = collectBandsFromTable();
  if (preset.bands.length >= 24) { showToast("Maximum 24 bands per preset"); return; }
  preset.bands.push({ channel: "both", type: "Peaking", freq: 1000, gain: 0, q: 1.4, enabled: true });
  renderSelectedEQPreset();
});

$("btn-eq-new")?.addEventListener("click", async () => {
  const name = prompt("New EQ Preset Name:", "Custom Room EQ");
  if (!name) return;
  const res = await api("/api/eq/presets", "POST", {
    id: "",
    name: name.trim(),
    source_type: "manual",
    target_curve: "harman",
    bands: [{ channel: "both", type: "Peaking", freq: 80, gain: -3.0, q: 2.0, enabled: true }],
  });
  if (res.ok) { loadEQState(res.eq); showToast(`Created preset "${name.trim()}"`); }
});

$("btn-eq-rename")?.addEventListener("click", async () => {
  const preset = getEditingPreset();
  if (!preset) return;
  const name = prompt("Rename EQ Preset:", preset.name);
  if (!name) return;
  preset.name = name.trim();
  const res = await api("/api/eq/presets", "POST", preset);
  if (res.ok) { loadEQState(res.eq); showToast("Preset renamed"); }
});

$("btn-eq-delete")?.addEventListener("click", async () => {
  const preset = getEditingPreset();
  if (!preset || !confirm(`Delete preset "${preset.name}"?`)) return;
  const res = await api(`/api/eq/presets/${encodeURIComponent(preset.id)}`, "DELETE");
  if (res.ok) { loadEQState(res.eq); showToast("Preset deleted"); }
});

$("btn-eq-save-preset")?.addEventListener("click", async () => {
  const preset = getEditingPreset();
  if (!preset) return;
  preset.target_curve = $("eq-target-curve").value;
  preset.left_delay_ms = Number($("eq-delay-left").value) || 0;
  preset.right_delay_ms = Number($("eq-delay-right").value) || 0;
  preset.bands = collectBandsFromTable();
  const res = await api("/api/eq/presets", "POST", preset);
  if (res.ok) { loadEQState(res.eq); showToast("EQ preset saved & applied"); }
});

function readFileAsText(input) {
  return new Promise((resolve, reject) => {
    const f = input?.files?.[0];
    if (!f) { resolve(null); return; }
    const r = new FileReader();
    r.onload = () => resolve(String(r.result || ""));
    r.onerror = reject;
    r.readAsText(f);
  });
}

function readFileAsBase64(input) {
  return new Promise((resolve, reject) => {
    const f = input?.files?.[0];
    if (!f) { resolve(null); return; }
    const r = new FileReader();
    r.onload = () => {
      const res = String(r.result || "");
      resolve({ name: f.name, b64: res.includes(",") ? res.split(",", 2)[1] : res });
    };
    r.onerror = reject;
    r.readAsDataURL(f);
  });
}

$("btn-eq-import-filters")?.addEventListener("click", async () => {
  const fileText = await readFileAsText($("eq-imp-flt-file"));
  const content = fileText || $("eq-imp-flt-text").value;
  if (!content.trim()) { showToast("Select a REW filter file or paste filter text"); return; }
  const res = await api("/api/eq/import/filters", "POST", {
    preset_name: $("eq-imp-flt-name").value.trim() || "REW Filters",
    channel: $("eq-imp-flt-ch").value,
    content,
  });
  if (res.ok) { loadEQState(res.eq); showToast(`Imported ${res.imported_count} filter(s)`); }
  else showToast(res.detail || "Filter import failed");
});

$("btn-eq-import-meas")?.addEventListener("click", async () => {
  const fileText = await readFileAsText($("eq-imp-meas-file"));
  const content = fileText || $("eq-imp-meas-text").value;
  if (!content.trim()) { showToast("Select a REW measurement (.txt/.frd) or paste data"); return; }
  const res = await api("/api/eq/import/measurement", "POST", {
    preset_name: $("eq-imp-meas-name").value.trim() || "REW Auto-EQ",
    channel: $("eq-imp-meas-ch").value,
    target_curve: $("eq-imp-meas-target").value,
    content,
  });
  if (res.ok) { loadEQState(res.eq); showToast(`Generated ${res.imported_count} Auto-EQ filter(s)`); }
  else showToast(res.detail || "Measurement import failed");
});

function renderFirReport(report) {
  const box = $("eq-imp-fir-report");
  if (!box) return;
  box.innerHTML = "";
  if (!report) { box.hidden = true; return; }
  const s = report.summary || {};
  const bits = [];
  if (s.format) bits.push(s.format);
  if (s.taps) bits.push(`${s.taps.toLocaleString()} taps`);
  if (s.duration_ms !== undefined) bits.push(`${s.duration_ms} ms`);
  if (s.latency_ms !== undefined) bits.push(`peak at ${s.latency_ms} ms`);
  if (s.peak_gain_db !== undefined) bits.push(`max boost +${s.peak_gain_db} dB`);
  if (bits.length) {
    const sum = document.createElement("div");
    sum.className = "fir-summary";
    sum.textContent = bits.join(" · ");
    box.appendChild(sum);
  }
  const issues = report.issues || [];
  if (!issues.length) {
    const ok = document.createElement("div");
    ok.className = "fir-ok";
    ok.textContent = "No compatibility problems found.";
    box.appendChild(ok);
  }
  issues.forEach((i) => {
    const d = document.createElement("div");
    d.className = `fir-issue fir-${i.level}`;
    const t = document.createElement("strong");
    t.textContent = (i.level === "error" ? "Problem: " : i.level === "warning" ? "Check: " : "Note: ") + i.title;
    d.appendChild(t);
    const body = document.createElement("span");
    body.textContent = i.detail;
    d.appendChild(body);
    if (i.fix) {
      const fix = document.createElement("span");
      fix.className = "fir-fix";
      fix.textContent = "How to fix: " + i.fix;
      d.appendChild(fix);
    }
    box.appendChild(d);
  });
  box.hidden = false;
}

async function buildFirPayload() {
  const f = await readFileAsBase64($("eq-imp-fir-file"));
  if (!f) return null;
  return {
    preset_name: $("eq-imp-fir-name").value.trim() || "Room FIR",
    side: $("eq-imp-fir-side").value,
    filename: f.name,
    content_b64: f.b64,
    sample_rate: Number($("eq-imp-fir-rate").value) || 44100,
  };
}

async function checkFirFile(silent = false) {
  const body = await buildFirPayload();
  if (!body) {
    renderFirReport(null);
    if (!silent) showToast("Select a rePhase or DecayCore .wav, .txt, or .bin file");
    return null;
  }
  const res = await api("/api/eq/import/impulse/check", "POST", body);
  if (res.ok) { renderFirReport(res.report); return res.report; }
  showToast(typeof res.detail === "string" ? res.detail : "FIR check failed");
  return null;
}

["eq-imp-fir-file", "eq-imp-fir-side", "eq-imp-fir-rate", "eq-imp-fir-name"].forEach((id) => {
  $(id)?.addEventListener("change", () => { checkFirFile(true); });
});
$("btn-eq-check-fir")?.addEventListener("click", () => checkFirFile(false));

$("btn-eq-import-fir")?.addEventListener("click", async () => {
  const body = await buildFirPayload();
  if (!body) { showToast("Select a rePhase or DecayCore .wav, .txt, or .bin file"); return; }
  const res = await api("/api/eq/import/impulse", "POST", body);
  if (res.ok) {
    loadEQState(res.eq);
    renderFirReport(res.impulse_report);
    const warns = (res.impulse_report?.issues || []).filter((i) => i.level === "warning").length;
    showToast(warns ? `Imported FIR impulse with ${warns} warning(s) — see details` : "Imported FIR impulse");
    return;
  }
  const d = res.detail;
  if (d && typeof d === "object") {
    renderFirReport(d.report);
    showToast("FIR import blocked — see the problem listed below the file picker");
  } else {
    showToast(d || "FIR import failed");
  }
});

loadInitialConfig().then(connectWebSocket);
refreshToneLibrary();

// AES67: streams announced via SAP while the receiver is running; picking one fills the SDP.
let aes67Streams = [];
async function refreshAes67Streams() {
  const sel = $("aes67-discovered");
  if (!sel) return;
  const res = await api("/api/aes67/streams");
  aes67Streams = (res && res.streams) || [];
  sel.innerHTML = "";
  const first = document.createElement("option");
  first.value = "";
  first.textContent = aes67Streams.length
    ? "Choose a stream..."
    : "(none heard - enable and save the receiver, then refresh)";
  sel.appendChild(first);
  aes67Streams.forEach((st, i) => {
    const o = document.createElement("option");
    o.value = String(i);
    o.textContent =
      `${st.name} - ${st.group}:${st.port} ${st.encoding} ` +
      `${st.sample_rate / 1000} kHz ${st.channels} ch (from ${st.origin})`;
    sel.appendChild(o);
  });
}
$("aes67-refresh")?.addEventListener("click", refreshAes67Streams);
$("aes67-discovered")?.addEventListener("change", (ev) => {
  const st = aes67Streams[Number(ev.target.value)];
  if (st) {
    $("aes67-sdp").value = st.sdp;
    showToast("SDP filled in. Save the services settings to start receiving it.");
  }
});

// Alert when the upstream VBAN project has a release newer than the one Hydra's built-in
// receiver was reviewed against (server caches the GitHub lookup).
async function checkVbanUpstream() {
  const banner = $("vban-upstream-banner");
  if (!banner) return;
  try {
    const res = await api("/api/modules/vban-upstream");
    if (res.newer_available) {
      banner.textContent =
        `VBAN: upstream ${res.repo} has a newer release (${res.latest_version}) than the one ` +
        `Hydra's built-in VBAN receiver was reviewed against (${res.reviewed_version}). ` +
        "Review the upstream changes for protocol updates.";
      banner.hidden = false;
    } else {
      banner.hidden = true;
    }
  } catch (err) {
    banner.hidden = true;
  }
}
checkVbanUpstream();
setInterval(checkVbanUpstream, 6 * 60 * 60 * 1000);

// ---- Bluetooth A2DP & Dante AVIO / USB Audio Capture Input ----
let usbRoutingActive = false;

function updateInputBlocks(bt, usbIn) {
  if (bt) {
    const badge = $("bt-status-badge");
    const txt = $("bt-status-text");
    if (badge) {
      if (bt.streaming) {
        badge.textContent = bt.active_codec ? `${bt.active_codec}` : "Streaming";
        badge.className = "badge badge-success";
        badge.hidden = false;
      } else if (bt.pairing_active) {
        badge.textContent = "Pairing…";
        badge.className = "badge badge-accent";
        badge.hidden = false;
      } else if (bt.running) {
        badge.textContent = "Ready";
        badge.className = "badge badge-accent";
        badge.hidden = false;
      } else {
        badge.hidden = true;
      }
    }
    if (txt) {
      if (bt.streaming) {
        const peer = bt.connected_device_name || bt.connected_device_mac || "Connected";
        const rate = bt.sample_rate ? ` (${(bt.sample_rate / 1000).toFixed(1)} kHz)` : "";
        txt.textContent = `Connected: ${peer}${rate}`;
      } else if (bt.pairing_active) {
        txt.textContent = "Discoverable for pairing…";
      } else if (bt.connected_device_name || bt.connected_device_mac) {
        const peer = bt.connected_device_name || bt.connected_device_mac;
        const codec = bt.active_codec ? ` (${bt.active_codec})` : "";
        txt.textContent = `Connected (idle): ${peer}${codec}`;
      } else {
        txt.textContent = bt.installed === false ? "bluealsa-aplay not installed (run update_bluealsa.sh)" : "";
      }
    }
  }
  if (usbIn) {
    usbRoutingActive = Boolean(usbIn.routing);
    const hwPresent = Boolean(usbIn.hardware_present);
    const badge = $("usb-in-status-badge");
    const btn = $("btn-usb-in-toggle");
    const txt = $("usb-in-status-text");
    if (badge) {
      if (usbRoutingActive) {
        badge.textContent = "Routing";
        badge.className = "badge badge-success";
        badge.hidden = false;
      } else if (usbIn.enabled && hwPresent) {
        badge.textContent = "Ready";
        badge.className = "badge badge-accent";
        badge.hidden = false;
      } else if (usbIn.enabled) {
        badge.textContent = "No Hardware";
        badge.className = "badge";
        badge.hidden = false;
      } else {
        badge.hidden = true;
      }
    }
    if (btn) {
      btn.textContent = usbRoutingActive ? "Release to Streaming" : "Activate Input (Override)";
      btn.className = usbRoutingActive ? "btn btn-sm btn-danger" : "btn btn-sm btn-primary";
      btn.disabled = !usbIn.enabled || (!usbRoutingActive && !hwPresent);
    }
    if (txt) {
      if (usbRoutingActive) {
        const modeMap = {
          bypass: "Bit-Perfect Bypass",
          dsp_bridge: "DSP (Room EQ/FIR)",
          relay_bypass: "Bypass + AES67 TX",
          relay_dsp: "DSP + AES67 TX",
          aes67_only: "AES67 TX Only",
        };
        const mLabel = modeMap[usbIn.mode] || usbIn.mode || "Active";
        const pkts = usbIn.aes67_tx && usbIn.aes67_tx.running ? ` · ${usbIn.aes67_tx.packets_sent} pkts` : "";
        txt.textContent = `${mLabel}: ${usbIn.capture_device || "Input"} @ ${(usbIn.sample_rate / 1000).toFixed(1)} kHz / ${usbIn.bit_depth || 24}-bit${pkts}`;
      } else if (usbIn.enabled && !hwPresent) {
        txt.textContent = "No audio capture hardware detected.";
      } else if (usbIn.enabled && usbIn.detected_device) {
        const kindTag = usbIn.detected_kind === "spdif" ? " [S/PDIF]" : (usbIn.detected_kind === "dante" ? " [Dante]" : "");
        txt.textContent = `Detected: ${usbIn.detected_device}${kindTag}`;
      } else {
        txt.textContent = "";
      }
    }
  }
}

let captureDevicesCache = [];

function syncUsbInFieldVisibility() {
  const aesOpts = $("usb-in-aes67-opts");
  const fwd = $("usb-in-forward-aes67");
  if (aesOpts && fwd) {
    aesOpts.style.display = fwd.checked ? "" : "none";
  }
  const devSel = $("usb-in-device");
  const typeSel = $("usb-in-type");
  if (typeSel) {
    const spdifOpt = Array.from(typeSel.options).find((o) => o.value === "spdif");
    const selectedId = devSel ? devSel.value : "";
    const dev = selectedId
      ? captureDevicesCache.find((d) => d.alsa_device === selectedId)
      : (captureDevicesCache.find((d) => d.is_dante_avio)
          || captureDevicesCache.find((d) => d.input_kind === "spdif")
          || captureDevicesCache[0]
          || null);
    const analogOnly = Boolean(dev && dev.input_kind === "analog");
    if (spdifOpt) {
      spdifOpt.disabled = analogOnly;
      spdifOpt.textContent = analogOnly
        ? "Digital S/PDIF (not detected on this device)"
        : "Digital S/PDIF (preserve native rate & bits)";
    }
    if (analogOnly && typeSel.value === "spdif") {
      typeSel.value = "analog";
    }
  }
  const isSpdif = typeSel && typeSel.value === "spdif";
  if ($("usb-in-rate")) $("usb-in-rate").disabled = Boolean(isSpdif);
  if ($("usb-in-bits")) $("usb-in-bits").disabled = Boolean(isSpdif);
}

$("usb-in-forward-aes67")?.addEventListener("change", syncUsbInFieldVisibility);
$("usb-in-type")?.addEventListener("change", syncUsbInFieldVisibility);
$("usb-in-device")?.addEventListener("change", syncUsbInFieldVisibility);

async function refreshCaptureDevices(selectedId = null) {
  const sel = $("usb-in-device");
  if (!sel) return;
  try {
    const res = await api("/api/audio/capture-devices");
    const devs = (res && res.devices) || [];
    captureDevicesCache = devs;
    const keep = selectedId ?? sel.value;
    sel.replaceChildren();
    const autoOpt = document.createElement("option");
    autoOpt.value = "";
    autoOpt.textContent = devs.some((d) => d.is_dante_avio)
      ? "Auto-detect Dante AVIO USB (detected)"
      : devs.some((d) => d.input_kind === "spdif")
        ? "Auto-detect S/PDIF Capture (detected)"
        : "Auto-detect (Dante / S/PDIF / First Capture)";
    sel.appendChild(autoOpt);
    devs.forEach((d) => {
      const opt = document.createElement("option");
      opt.value = d.alsa_device;
      const prefix = d.is_dante_avio ? "[Dante AVIO] " : (d.input_kind === "spdif" ? "[S/PDIF] " : "");
      opt.textContent = prefix + d.description;
      sel.appendChild(opt);
    });
    if (keep && devs.some((d) => d.alsa_device === keep)) {
      sel.value = keep;
    }
    syncUsbInFieldVisibility();
  } catch {}
}

$("btn-usb-in-refresh")?.addEventListener("click", async () => {
  await refreshCaptureDevices();
  showToast("Capture devices refreshed");
});

$("btn-usb-in-toggle")?.addEventListener("click", async () => {
  const btn = $("btn-usb-in-toggle");
  btn.disabled = true;
  try {
    const res = await api("/api/inputs/usb/toggle", "POST", { active: !usbRoutingActive });
    if (res.status === "ok" || res.ok) {
      showToast(res.routing ? "Input active (streaming preempted until released)" : "Input released back to streaming");
      const st = await api("/api/inputs/usb/status");
      updateInputBlocks(null, st);
    } else {
      showToast(res.detail || res.error || "Could not toggle input");
    }
  } finally {
    btn.disabled = false;
  }
});

$("btn-pair-bt")?.addEventListener("click", async () => {
  const btn = $("btn-pair-bt");
  btn.disabled = true;
  const orig = btn.textContent;
  btn.textContent = "Pairing (60s)…";
  try {
    const res = await api("/api/bluetooth/pair?timeout_sec=60", "POST");
    if (res.status === "ok" || res.ok) {
      showToast("Bluetooth discoverable for 60 seconds");
      setTimeout(() => {
        btn.disabled = false;
        btn.textContent = orig;
      }, 60000);
    } else {
      showToast(res.detail || res.error || "Bluetooth pairing failed");
      btn.disabled = false;
      btn.textContent = orig;
    }
  } catch {
    btn.disabled = false;
    btn.textContent = orig;
  }
});

// ---------------------------------------------------------------------------
// Double Bass Array (DBA) & IEEE 1588v2 PTP Controls
// ---------------------------------------------------------------------------

let dbaLastModes = { f1: 28.58, f2: 57.17, f3: 85.75 };
let dbaDiscoveredNodes = [];
let dbaLastRecommendedPeq = [];

const FEET_TO_METERS = 0.3048;

function getRoomDimensionsMeters() {
  const lFt = parseFloat($("dba-room-l")?.value) || 19.7;
  const wFt = parseFloat($("dba-room-w")?.value) || 14.8;
  const hFt = parseFloat($("dba-room-h")?.value) || 7.9;
  return {
    L: +(lFt * FEET_TO_METERS).toFixed(4),
    W: +(wFt * FEET_TO_METERS).toFixed(4),
    H: +(hFt * FEET_TO_METERS).toFixed(4),
  };
}

function renderDBAWallSvg(acoustics) {
  const svg = $("dba-wall-svg");
  if (!svg || !acoustics) return;
  const wFt = ((acoustics.room_width_m || 4.5) / FEET_TO_METERS).toFixed(1);
  const hFt = ((acoustics.room_height_m || 2.4) / FEET_TO_METERS).toFixed(1);
  const pad = 28;
  const boxW = 360 - pad * 2;
  const boxH = 180 - pad * 2;
  let inner = `<rect x="${pad}" y="${pad}" width="${boxW}" height="${boxH}" fill="none" stroke="#475569" stroke-width="2" />`;
  inner += `<text x="180" y="16" text-anchor="middle" fill="#94a3b8" font-size="11">Rear Wall (${wFt} ft W × ${hFt} ft H) — f_max ≈ ${acoustics.planar_cutoff_hz} Hz</text>`;
  (acoustics.coordinates || []).forEach((c) => {
    const cx = pad + c.x_frac * boxW;
    const cy = pad + (1 - c.y_frac) * boxH;
    const xFt = (c.x_m / FEET_TO_METERS).toFixed(1);
    const yFt = (c.y_m / FEET_TO_METERS).toFixed(1);
    inner += `<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="9" fill="#38bdf8" fill-opacity="0.3" stroke="#38bdf8" stroke-width="2" />`;
    inner += `<text x="${cx.toFixed(1)}" y="${(cy + 20).toFixed(1)}" text-anchor="middle" fill="#e2e8f0" font-size="10">${c.id} (${xFt} ft, ${yFt} ft)</text>`;
  });
  svg.innerHTML = inner;
}

let dbaHasSavedSweeps = false;

function updateDBAUIFromStatus(data) {
  if (!data) return;
  if (typeof data.has_saved_sweeps === "boolean") {
    dbaHasSavedSweeps = data.has_saved_sweeps;
  }
  const role = data.node_role || "standalone";
  const isDbaSlaveProfile = data.install_profile === "dba_slave";
  const roleSel = $("dba-node-role");
  if (roleSel) {
    Array.from(roleSel.options).forEach((opt) => {
      if (opt.value !== "slave_dba") opt.disabled = isDbaSlaveProfile;
    });
    roleSel.disabled = isDbaSlaveProfile;
    roleSel.title = isDbaSlaveProfile
      ? "This node is running the dba_slave release profile (standalone/master disabled)."
      : "";
    if (document.activeElement !== roleSel) {
      roleSel.value = isDbaSlaveProfile ? "slave_dba" : role;
    }
  }
  const ptp = data.ptp || {};
  const caps = ptp.capabilities || {};
  const st = ptp.status || {};
  if ($("dba-ptp-iface") && document.activeElement !== $("dba-ptp-iface") && caps.interface) {
    $("dba-ptp-iface").value = caps.interface;
  }
  const badge = $("dba-ptp-badge");
  if (badge) {
    if (role === "standalone") {
      badge.textContent = "PTP: STANDALONE";
      badge.className = "badge";
    } else if (caps.hw_ptp_ready && caps.eee_disabled !== false) {
      badge.textContent = `HW PTP READY (${caps.phc_device || "/dev/ptp0"} | EEE Off)`;
      badge.className = "badge badge-success";
    } else if (caps.hw_ptp_ready) {
      badge.textContent = "EEE ON — Jitter Risk";
      badge.className = "badge badge-warn";
    } else {
      badge.textContent = caps.error ? `SW TIMESTAMPING ONLY (${caps.error})` : "SW TIMESTAMPING ONLY";
      badge.className = "badge badge-danger";
    }
  }
  if ($("dba-ptp-lock")) $("dba-ptp-lock").textContent = st.lock_state || "--";
  if ($("dba-timing-mode")) $("dba-timing-mode").textContent = st.timing_mode || "--";
  if ($("dba-ptp-offset")) $("dba-ptp-offset").textContent = st.offset_ns != null ? String(st.offset_ns) : "--";
  if ($("dba-ptp-delay")) $("dba-ptp-delay").textContent = st.mean_path_delay_ns != null ? String(st.mean_path_delay_ns) : "--";
  if ($("dba-ptp-gm")) $("dba-ptp-gm").textContent = st.gm_id || "--";

  const dba = data.dba || {};
  if ($("dba-room-l") && dba.room_length_m && document.activeElement !== $("dba-room-l")) {
    $("dba-room-l").value = (dba.room_length_m / FEET_TO_METERS).toFixed(1);
  }
  if ($("dba-room-w") && dba.room_width_m && document.activeElement !== $("dba-room-w")) {
    $("dba-room-w").value = (dba.room_width_m / FEET_TO_METERS).toFixed(1);
  }
  if ($("dba-room-h") && dba.room_height_m && document.activeElement !== $("dba-room-h")) {
    $("dba-room-h").value = (dba.room_height_m / FEET_TO_METERS).toFixed(1);
  }
  if ($("dba-delay-val")) $("dba-delay-val").textContent = Number(dba.rear_delay_ms ?? 14.49).toFixed(2);
  if ($("dba-trim-val")) $("dba-trim-val").textContent = Number(dba.absorption_trim_db ?? -3.0).toFixed(1);
  const loadedSweepsEl = $("dba-loaded-sweeps");
  if (loadedSweepsEl) {
    if (dba.rew_left_filename || dba.rew_right_filename || dba.rew_rear_filename) {
      const parts = [];
      if (dba.rew_left_filename) parts.push(`Left: ${dba.rew_left_filename}`);
      if (dba.rew_right_filename) parts.push(`Right: ${dba.rew_right_filename}`);
      if (dba.rew_rear_filename) parts.push(`Rear: ${dba.rew_rear_filename}`);
      loadedSweepsEl.innerHTML = `<strong>Currently Loaded Sweeps:</strong> ${parts.join(" | ")}`;
    } else if (dba.enabled) {
      loadedSweepsEl.textContent = "Currently Loaded Sweeps: None saved (re-run Analyze REW Sweeps to save sweep filenames).";
    } else {
      loadedSweepsEl.textContent = "Currently Loaded Sweeps: None";
    }
  }
  if ($("dba-analysis-result") && (dba.rew_left_filename || dba.rew_right_filename) && !$("dba-analysis-result").querySelector("ul")) {
    const files = [dba.rew_left_filename, dba.rew_right_filename, dba.rew_rear_filename].filter(Boolean).join(", ");
    $("dba-analysis-result").textContent = `Active REW Sweeps: ${files} — Delay: ${Number(dba.rear_delay_ms ?? 0).toFixed(2)} ms, Trim: ${Number(dba.absorption_trim_db ?? 0).toFixed(1)} dB, LPF: ${dba.lowpass_hz ?? 80} Hz`;
  }
  const filtersTextEl = $("dba-active-filters-text");
  if (filtersTextEl) {
    if (!dba.enabled) {
      filtersTextEl.textContent = "Active DBA Filters: DISABLED (Click 'Apply to Master & Slave' to activate rear DBA DSP filters).";
    } else {
      const peqList = Array.isArray(dba.peq_bands) ? dba.peq_bands : [];
      const lines = [
        `Active DBA Filters (${role === "slave_dba" ? "Rear Slave DSP" : "Pushed to Rear Slave"}):`,
        `  • Delay: ${Number(dba.rear_delay_ms ?? 0).toFixed(2)} ms${Number(dba.front_extra_latency_ms || 0) > 0 ? ` (includes +${Number(dba.front_extra_latency_ms).toFixed(2)} ms Front FIR comp)` : ""}`,
        `  • Gain / Polarity: ${Number(dba.absorption_trim_db ?? 0).toFixed(1)} dB (${dba.polarity_inverted !== false ? "180° Inverted" : "Normal 0°"})`,
        `  • Low-Pass (LR24): ${Number(dba.lowpass_hz ?? 80).toFixed(1)} Hz`,
        dba.subsonic_hpf_enabled !== false
          ? `  • Subsonic HPF (LR24): ${Number(dba.subsonic_hpf_hz ?? 22).toFixed(1)} Hz`
          : "  • Subsonic HPF: OFF",
        `  • Follow Master Volume: ${dba.follow_master_volume !== false ? "ON" : "OFF"}`,
      ];
      if (peqList.length) {
        peqList.forEach((b, idx) => {
          const fHz = b.freq ?? b.freq_hz;
          const gDb = b.gain ?? b.gain_db;
          lines.push(`  • PEQ ${idx + 1}: ${b.type || "Peaking"} ${Number(fHz).toFixed(1)} Hz, ${Number(gDb).toFixed(1)} dB, Q=${Number(b.q).toFixed(2)}`);
        });
      } else {
        lines.push("  • PEQ Bands: None");
      }
      filtersTextEl.textContent = lines.join("\n");
    }
  }
  const isSlave = role === "slave_dba";
  const slaveBanner = $("dba-slave-sync-banner");
  if (slaveBanner) {
    if (isSlave) {
      slaveBanner.hidden = false;
      if (st.lock_state === "SLAVE_LOCKED") {
        slaveBanner.textContent = `PTP Slave Mode Active — Locked to Master (${dba.paired_master_ip || st.gm_id || "GM"}). Awaiting audio/DSP from Master.`;
      } else if (ptp.enabled) {
        slaveBanner.textContent = `PTP Slave Mode Active (${st.lock_state || "ACQUIRING"}) — Awaiting PTP sync and pairing from the Master node.`;
      } else {
        slaveBanner.textContent = "Rear DBA Slave role selected — Enable IEEE 1588v2 PTP Synchronization and click Save Role & PTP Settings to await sync from the Master.";
      }
    } else {
      slaveBanner.hidden = true;
      slaveBanner.textContent = "";
    }
  }
  if ($("dba-slave-pair-lock-notice")) {
    $("dba-slave-pair-lock-notice").hidden = !isSlave;
  }
  ["btn-dba-scan", "btn-dba-confidence-test", "dba-manual-slave-ip", "btn-dba-link-manual", "btn-dba-test-manual"].forEach((id) => {
    if ($(id)) $(id).disabled = isSlave;
  });

  if ($("dba-paired-summary")) {
    if (role === "master" && dba.paired_slave_ip) {
      const sh = data.slave_health || {};
      let healthHtml = "";
      if (sh.status === "offline") {
        healthHtml = ` <span class="badge badge-danger">OFFLINE</span> (${sh.error || "unreachable"})`;
      } else if (sh.online) {
        const badgeCls = sh.status === "online" ? "badge-success" : "badge-warn";
        const offTxt = sh.ptp_offset_ns != null ? `, Offset: ${sh.ptp_offset_ns} ns` : "";
        const aesTxt = sh.aes67_status ? `, AES67: ${sh.aes67_status}` : "";
        const rttTxt = sh.rtt_ms != null ? `, RTT: ${sh.rtt_ms} ms` : "";
        healthHtml = ` <span class="badge ${badgeCls}">${(sh.status || "ONLINE").toUpperCase()}</span> (PTP: ${sh.ptp_lock_state || "--"}${offTxt}${aesTxt}${rttTxt})`;
      }
      $("dba-paired-summary").innerHTML = `Paired Rear DBA Slave: <strong>${dba.paired_slave_hostname || "hydrasound-dba.local"}</strong> — IP: <a href="http://${dba.paired_slave_ip}:8000" target="_blank" rel="noopener"><code>${dba.paired_slave_ip}:8000</code></a>${healthHtml}`;
    } else if (isSlave && dba.paired_master_ip) {
      $("dba-paired-summary").innerHTML = `Paired Master Node: <a href="http://${dba.paired_master_ip}:8000" target="_blank" rel="noopener"><code>${dba.paired_master_ip}:8000</code></a> (GM: ${dba.ptp_gm_id || "--"})`;
    } else if (isSlave) {
      $("dba-paired-summary").textContent = "Awaiting pairing from Master node (pairing is disabled on Slave).";
    } else {
      $("dba-paired-summary").textContent = "No Rear DBA Slave paired yet.";
    }
  }
  const reminderEl = $("dba-apply-reminder");
  if (reminderEl) {
    const txRunning = Boolean(data.aes67_tx && data.aes67_tx.running);
    if (role === "master" && dba.paired_slave_ip && (!dba.enabled || !txRunning)) {
      reminderEl.hidden = false;
      if (data.has_valid_filters) {
        reminderEl.innerHTML = '<strong>Action needed:</strong> Slave is paired, but DBA filters / AES67 TX are not active yet. <button class="btn btn-sm btn-primary" id="btn-dba-reminder-apply" style="margin-left:8px;">Apply Now</button>';
        $("btn-dba-reminder-apply")?.addEventListener("click", () => $("btn-dba-apply-live")?.click());
      } else {
        reminderEl.innerHTML = '<strong>Action needed:</strong> Slave is paired, but no REW sweeps or DBA filters are configured yet. Upload Left/Right REW sweeps and click <strong>Analyze REW Sweeps</strong>, or adjust filters and click <strong>Apply to Master &amp; Slave</strong>. <button class="btn btn-sm btn-outline" id="btn-dba-reminder-jump" style="margin-left:8px;">Go to REW Analyzer</button>';
        $("btn-dba-reminder-jump")?.addEventListener("click", () => $("dba-rew-left")?.scrollIntoView({ behavior: "smooth", block: "center" }));
      }
    } else {
      reminderEl.hidden = true;
      reminderEl.replaceChildren();
    }
  }
  if (data.acoustics) {
    dbaLastModes = data.acoustics.longitudinal_modes_hz || dbaLastModes;
    if ($("dba-planar-badge")) $("dba-planar-badge").textContent = `f_max: ${data.acoustics.planar_cutoff_hz} Hz`;
    if ($("dba-acoustics-info")) {
      $("dba-acoustics-info").textContent = `Longitudinal Modes: f1 = ${dbaLastModes.f1} Hz, 2*f1 = ${dbaLastModes.f2} Hz, 3*f1 = ${dbaLastModes.f3} Hz | Transit: ${data.acoustics.t_transit_ms} ms | Rec. LPF: ${data.acoustics.recommended_lowpass_hz} Hz`;
    }
    renderDBAWallSvg(data.acoustics);
  }
}

async function pairWithSlave(ip, port, label) {
  const res = await api("/api/dba/pair", "POST", { target_ip: ip, target_port: port });
  if (res && res.auto_applied) {
    showToast(`Paired with ${label} — DBA filters & AES67 TX automatically applied`);
  } else {
    showToast(`Paired with ${label} — upload REW sweeps & analyze (or adjust filters) and click Apply to Master & Slave`);
  }
  await refreshDBAStatus();
  if (res && res.needs_filter_setup) {
    $("dba-apply-reminder")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
}

async function refreshDBAStatus() {
  try {
    const res = await api("/api/dba/status");
    updateDBAUIFromStatus(res);
    const list = $("dba-discovered-list");
    const isSlave = (res.node_role || "standalone") === "slave_dba";
    dbaDiscoveredNodes = Array.isArray(res.discovered_nodes) ? res.discovered_nodes : [];
    if (list) {
      list.replaceChildren();
      dbaDiscoveredNodes.forEach((n) => {
        const row = document.createElement("div");
        row.className = "service-item";
        row.innerHTML = `<strong>${n.hostname}</strong> — IP: <a href="http://${n.ip}:${n.port}" target="_blank" rel="noopener"><code>${n.ip}:${n.port}</code></a> — HW PTP: ${n.ptp_hw_capable ? "Yes" : "No"} <button class="btn btn-sm btn-primary" style="margin-left:8px;">Link Rear DBA Node</button> <button class="btn btn-sm btn-outline" style="margin-left:4px;">Test Link</button>`;
        const btns = row.querySelectorAll("button");
        if (isSlave) {
          btns[0].disabled = true;
          btns[0].title = "Initiate pairing from the Master node UI only";
          btns[1].disabled = true;
        } else {
          btns[0].addEventListener("click", () => pairWithSlave(n.ip, n.port, n.hostname));
          btns[1].addEventListener("click", () => runDBAConfidenceTest(n.ip, n.port));
        }
        list.appendChild(row);
      });
    }
  } catch {}
}

$("btn-dba-save-role")?.addEventListener("click", async () => {
  const btn = $("btn-dba-save-role");
  const statusEl = $("dba-role-save-status");
  if (btn) btn.disabled = true;
  if (statusEl) statusEl.textContent = "Saving…";
  try {
    const ptpOn = $("dba-ptp-enabled").checked;
    const res = await api("/api/dba/config", "PUT", {
      node_role: $("dba-node-role").value,
      ptp: {
        enabled: ptpOn,
        interface: $("dba-ptp-iface").value || "eth0",
        os_ptp_tuning_enabled: $("dba-os-tuning-enabled").checked,
      },
    });
    if (res && res.ok) {
      const msg = `Saved (${new Date().toLocaleTimeString()}): Role=${res.node_role}, PTP=${ptpOn ? "ON" : "OFF"}`;
      if (statusEl) statusEl.textContent = msg;
      showToast(msg);
      await refreshDBAStatus();
    } else {
      const errMsg = res?.detail || "Failed to save DBA role & PTP settings";
      if (statusEl) statusEl.textContent = errMsg;
      showToast(errMsg);
    }
  } catch (err) {
    const errMsg = `Save failed: ${err?.message || err}`;
    if (statusEl) statusEl.textContent = errMsg;
    showToast(errMsg);
  } finally {
    if (btn) btn.disabled = false;
  }
});

$("btn-dba-probe-ptp")?.addEventListener("click", async () => {
  try {
    const res = await api("/api/dba/ptp/probe", "POST");
    const caps = res?.capabilities || {};
    showToast(caps.hw_ptp_ready ? `HW PTP Ready (${caps.phc_device})` : (caps.error || "HW PTP unavailable"));
    await refreshDBAStatus();
  } catch (err) {
    showToast(`Probe failed: ${err?.message || err}`);
  }
});

$("btn-dba-apply-os-tuning")?.addEventListener("click", async () => {
  const res = await api("/api/dba/os-tuning", "POST", {
    enabled: $("dba-os-tuning-enabled").checked,
    interface: $("dba-ptp-iface").value || "eth0",
  });
  showToast(res.simulated ? "OS tuning simulated (non-systemd host)" : "PTP OS tuning applied");
});

$("btn-dba-exit-slave")?.addEventListener("click", async () => {
  if (!window.confirm("Switch this node back to Full Standalone Mode and restart Hydra Sound (~3s)?")) return;
  const btn = $("btn-dba-exit-slave");
  if (btn) btn.disabled = true;
  try {
    await api("/api/dba/switch-full-mode", "POST");
    showToast("Switching to Full Mode — restarting service (~3s)…");
    setTimeout(() => location.reload(), 3500);
  } catch (err) {
    if (btn) btn.disabled = false;
    showToast(`Switch failed: ${err?.message || err}`);
  }
});

$("btn-sys-apply-os-opt")?.addEventListener("click", async () => {
  const btn = $("btn-sys-apply-os-opt");
  const statusEl = $("sys-os-opt-status");
  if (btn) btn.disabled = true;
  if (statusEl) statusEl.textContent = "Applying OS optimizations…";
  try {
    const res = await api("/api/system/os-optimizations", "PUT", {
      disable_wifi_bt: Boolean($("sys-opt-wifi-bt")?.checked),
      zram_enabled: Boolean($("sys-opt-zram")?.checked),
      headless_gpu_mem: Boolean($("sys-opt-gpu-mem")?.checked),
    });
    const parts = [...(res.changes || []), ...(res.warnings || [])];
    if (res.reboot_required) parts.push("Reboot required for GPU memory change.");
    const msg = parts.join(" | ") || "OS optimizations updated.";
    if (statusEl) statusEl.textContent = msg;
    showToast(res.ok ? "OS optimizations applied" : "Completed with warnings");
  } catch (err) {
    const errMsg = `Failed: ${err?.message || err}`;
    if (statusEl) statusEl.textContent = errMsg;
    showToast(errMsg);
  } finally {
    if (btn) btn.disabled = false;
  }
});

$("btn-dba-scan")?.addEventListener("click", async () => {
  await api("/api/dba/discovery/scan", "POST");
  await refreshDBAStatus();
  showToast("mDNS scan complete");
});

async function runDBAConfidenceTest(targetIp = null, targetPort = 8000) {
  const box = $("dba-confidence-result");
  if (box) {
    box.hidden = false;
    box.textContent = "Running Master ↔ Slave PTP & network confidence test (10 probes)…";
  }
  const ip = targetIp || (dbaDiscoveredNodes[0] && dbaDiscoveredNodes[0].ip) || null;
  const port = targetIp ? targetPort : (dbaDiscoveredNodes[0] && dbaDiscoveredNodes[0].port) || 8000;
  try {
    const res = await api("/api/dba/confidence-test", "POST", {
      target_ip: ip,
      target_port: port,
      samples: 10,
    });
    if (!box) return;
    const badgeCls = res.verdict === "PASS" ? "badge-success" : res.verdict === "WARN" ? "badge-warn" : "badge-danger";
    const checksHtml = (res.checks || [])
      .map((c) => `<li><strong>[${c.status}] ${c.name}:</strong> ${c.detail}</li>`)
      .join("");
    box.innerHTML = `<div><span class="badge ${badgeCls}">CONFIDENCE TEST: ${res.verdict}</span> Target: <strong>${res.target_ip}:${res.target_port}</strong></div><ul style="margin:6px 0 0 18px;">${checksHtml}</ul>`;
  } catch (err) {
    if (box) box.textContent = `Confidence test failed: ${err?.message || err}`;
  }
}

$("btn-dba-confidence-test")?.addEventListener("click", () => runDBAConfidenceTest());

$("btn-dba-link-manual")?.addEventListener("click", async () => {
  const ip = ($("dba-manual-slave-ip")?.value || "").trim();
  if (!ip) {
    showToast("Enter the Rear DBA Slave IP address first");
    return;
  }
  await pairWithSlave(ip, 8000, ip);
});

$("btn-dba-test-manual")?.addEventListener("click", () => {
  const ip = ($("dba-manual-slave-ip")?.value || "").trim();
  if (!ip) {
    showToast("Enter the Rear DBA Slave IP address first");
    return;
  }
  runDBAConfidenceTest(ip, 8000);
});

$("btn-dba-calc-acoustics")?.addEventListener("click", async () => {
  const { L, W, H } = getRoomDimensionsMeters();
  const count = parseInt($("dba-sub-count").value, 10) || 1;
  const asym = $("dba-asymmetric-sub").checked;
  const res = await api("/api/dba/acoustics", "POST", {
    room_length_m: L,
    room_width_m: W,
    room_height_m: H,
    rear_sub_count: count,
    asymmetric_rear_sub: asym,
  });
  if (res.acoustics) {
    updateDBAUIFromStatus({ acoustics: res.acoustics });
    const delay = Math.max(0, L / 0.343 - 3.5).toFixed(2);
    $("dba-delay-ms").value = delay;
    $("dba-delay-val").textContent = delay;
    $("dba-lpf-hz").value = res.acoustics.recommended_lowpass_hz;
  }
});

async function playDBATone(body) {
  await api("/api/audio/test-tone", "POST", body);
}

$("btn-dba-tone-f1")?.addEventListener("click", () => playDBATone({ mode: "sine", freq_hz: dbaLastModes.f1 }));
$("btn-dba-tone-f2")?.addEventListener("click", () => playDBATone({ mode: "sine", freq_hz: dbaLastModes.f2 }));
$("btn-dba-tone-pink")?.addEventListener("click", () => playDBATone({ mode: "pink_noise", low_hz: 30, high_hz: 80 }));
$("btn-dba-tone-custom")?.addEventListener("click", () => playDBATone({ mode: "sine", freq_hz: parseFloat($("dba-custom-tone-hz").value) || 35 }));
$("btn-dba-stop-tone")?.addEventListener("click", () => playDBATone({}));

async function nudgeDBA(deltaDelay, deltaTrim) {
  const delay = Math.max(0, (parseFloat($("dba-delay-ms").value) || 0) + deltaDelay);
  const trim = Math.max(-30, Math.min(6, (parseFloat($("dba-trim-db").value) || 0) + deltaTrim));
  $("dba-delay-ms").value = delay.toFixed(2);
  $("dba-trim-db").value = trim.toFixed(1);
  $("dba-delay-val").textContent = delay.toFixed(2);
  $("dba-trim-val").textContent = trim.toFixed(1);
  await api("/api/dba/nudge", "POST", {
    rear_delay_ms: delay,
    absorption_trim_db: trim,
    polarity_inverted: $("dba-polarity-inv").checked,
  });
}

$("btn-dba-delay-minus")?.addEventListener("click", () => nudgeDBA(-0.1, 0));
$("btn-dba-delay-plus")?.addEventListener("click", () => nudgeDBA(0.1, 0));
$("btn-dba-trim-minus")?.addEventListener("click", () => nudgeDBA(0, -0.5));
$("btn-dba-trim-plus")?.addEventListener("click", () => nudgeDBA(0, 0.5));

$("btn-dba-apply-live")?.addEventListener("click", async () => {
  const { L, W, H } = getRoomDimensionsMeters();
  await api("/api/dba/config", "PUT", {
    dba: {
      enabled: true,
      room_length_m: L,
      room_width_m: W,
      room_height_m: H,
      rear_sub_count: parseInt($("dba-sub-count").value, 10) || 1,
      asymmetric_rear_sub: $("dba-asymmetric-sub").checked,
      rear_delay_ms: parseFloat($("dba-delay-ms").value) || 14.49,
      absorption_trim_db: parseFloat($("dba-trim-db").value) || -3.0,
      polarity_inverted: $("dba-polarity-inv").checked,
      lowpass_hz: parseFloat($("dba-lpf-hz").value) || 80,
      subsonic_hpf_enabled: $("dba-hpf-enabled").checked,
      subsonic_hpf_hz: parseFloat($("dba-hpf-hz").value) || 22,
      follow_master_volume: $("dba-follow-vol").checked,
      peq_bands: dbaLastRecommendedPeq,
    },
  });
  await api("/api/dba/apply", "POST");
  showToast("Applied DBA configuration to Master & Slave");
  await refreshDBAStatus();
});

$("btn-dba-analyze")?.addEventListener("click", async () => {
  const lf = $("dba-rew-left").files?.[0];
  const rf = $("dba-rew-right").files?.[0];
  if ((!lf || !rf) && !dbaHasSavedSweeps) {
    showToast("Please select both Left and Right REW .txt files");
    return;
  }
  const rearf = $("dba-rew-rear").files?.[0];
  const { L, W, H } = getRoomDimensionsMeters();
  const useSaved = !lf || !rf;
  const res = await api("/api/dba/analyze", "POST", {
    left_txt: useSaved ? "" : await lf.text(),
    right_txt: useSaved ? "" : await rf.text(),
    rear_txt: useSaved ? null : (rearf ? await rearf.text() : null),
    left_filename: lf ? lf.name : undefined,
    right_filename: rf ? rf.name : undefined,
    rear_filename: rearf ? rearf.name : "",
    use_saved: useSaved,
    room_length_m: L,
    room_width_m: W,
    room_height_m: H,
    rear_sub_count: parseInt($("dba-sub-count").value, 10) || 1,
    asymmetric_rear_sub: $("dba-asymmetric-sub").checked,
  });
  if (res.analysis) {
    dbaHasSavedSweeps = true;
    const r = res.analysis.recommended;
    dbaLastRecommendedPeq = Array.isArray(r.peq_bands) ? r.peq_bands : [];
    const inferredFt = (res.analysis.inferred_room_length_m / FEET_TO_METERS).toFixed(2);
    const loadedFiles = res.dba
      ? [res.dba.rew_left_filename, res.dba.rew_right_filename, res.dba.rew_rear_filename].filter(Boolean).join(", ")
      : [lf?.name, rf?.name, rearf?.name].filter(Boolean).join(", ");
    $("dba-delay-ms").value = r.rear_delay_ms;
    $("dba-delay-val").textContent = r.rear_delay_ms;
    $("dba-trim-db").value = r.absorption_trim_db;
    $("dba-trim-val").textContent = r.absorption_trim_db;
    $("dba-lpf-hz").value = r.lowpass_hz;
    if ($("dba-hpf-enabled")) $("dba-hpf-enabled").checked = Boolean(r.subsonic_hpf_enabled);
    if ($("dba-hpf-hz") && r.subsonic_hpf_hz) $("dba-hpf-hz").value = r.subsonic_hpf_hz;

    const peqHtml = dbaLastRecommendedPeq.length
      ? dbaLastRecommendedPeq.map((b) => `<li><code>PEQ</code>: ${b.type} @ ${b.freq} Hz, ${b.gain} dB, Q=${b.q}</li>`).join("")
      : "<li><em>No extra residual PEQ cuts needed</em></li>";
    $("dba-analysis-result").innerHTML =
      `<div><strong>Loaded REW Sweeps:</strong> ${loadedFiles}</div>` +
      `<div><strong>Matched f1:</strong> ${res.analysis.matched_f1_hz} Hz (Inferred Length: ${inferredFt} ft)</div>` +
      `<ul style="margin:6px 0 0 18px;">` +
      `<li><code>Delay</code>: ${r.rear_delay_ms} ms (subsample=true)</li>` +
      `<li><code>Gain / Polarity</code>: ${r.absorption_trim_db} dB, ${r.polarity_inverted ? "180° Inverted" : "Normal"}</li>` +
      `<li><code>Low-Pass</code>: ${r.lowpass_hz} Hz (${r.lowpass_slope || 24} dB/oct Linkwitz-Riley)</li>` +
      `<li><code>Subsonic HPF</code>: ${r.subsonic_hpf_enabled ? `${r.subsonic_hpf_hz} Hz (24 dB/oct)` : "OFF"}</li>` +
      peqHtml +
      `</ul>`;
    renderDBAAnalysisChart(res.analysis);
    showToast("REW DBA analysis complete — click Apply to Master & Slave to engage");
  }
});

function renderDBAAnalysisChart(analysis) {
  const canvas = $("dba-analysis-chart");
  if (!canvas || !analysis.freqs_hz || !analysis.freqs_hz.length) return;
  canvas.hidden = false;
  const ctx = canvas.getContext("2d");
  const w = canvas.width;
  const h = canvas.height;
  ctx.clearRect(0, 0, w, h);

  const freqs = analysis.freqs_hz;
  const frontRaw = analysis.front_combined_spl_db || [];
  const rearRaw = analysis.rear_dba_spl_db || [];
  const predRaw = analysis.predicted_dba_spl_db || [];
  const refSpl = frontRaw.length ? frontRaw.reduce((a, b) => a + b, 0) / frontRaw.length : 0;
  const front = frontRaw.map((v) => v - refSpl);
  const rear = rearRaw.map((v) => v - refSpl);
  const pred = predRaw.map((v) => v - refSpl);

  const allVals = front.concat(pred);
  const minSpl = Math.floor(Math.min(...allVals) - 2);
  const maxSpl = Math.ceil(Math.max(...allVals) + 2);
  const span = Math.max(10, maxSpl - minSpl);
  const pad = { l: 44, r: 14, t: 18, b: 24 };
  const plotW = w - pad.l - pad.r;
  const plotH = h - pad.t - pad.b;

  const xOf = (f) => pad.l + ((Math.log10(f) - Math.log10(15)) / (Math.log10(250) - Math.log10(15))) * plotW;
  const yOf = (s) => pad.t + (1 - (s - minSpl) / span) * plotH;

  ctx.strokeStyle = "#334155";
  ctx.lineWidth = 1;
  ctx.beginPath();
  [20, 30, 50, 80, 120, 200].forEach((f) => {
    const x = xOf(f);
    ctx.moveTo(x, pad.t);
    ctx.lineTo(x, h - pad.b);
  });
  ctx.stroke();

  const dbStep = span > 26 ? 10 : 5;
  ctx.fillStyle = "#94a3b8";
  ctx.font = "10px sans-serif";
  for (let db = Math.ceil(minSpl / dbStep) * dbStep; db <= maxSpl; db += dbStep) {
    const y = yOf(db);
    ctx.strokeStyle = db === 0 ? "#475569" : "#1e293b";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(pad.l, y);
    ctx.lineTo(w - pad.r, y);
    ctx.stroke();
    const label = db > 0 ? `+${db}` : `${db}`;
    ctx.fillText(`${label} dB`, 4, y + 3);
  }

  const drawCurve = (vals, color) => {
    if (!vals.length) return;
    ctx.strokeStyle = color;
    ctx.lineWidth = 2;
    ctx.beginPath();
    vals.forEach((v, i) => {
      const x = xOf(freqs[i]);
      const y = yOf(v);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();
  };
  ctx.save();
  ctx.beginPath();
  ctx.rect(pad.l, pad.t, plotW, plotH);
  ctx.clip();
  drawCurve(front, "#f59e0b");
  drawCurve(rear, "#22c55e");
  drawCurve(pred, "#38bdf8");
  ctx.restore();

  ctx.fillStyle = "#94a3b8";
  ctx.font = "11px sans-serif";
  ctx.fillText("Front L+R (Amber) · DBA Rear (Green) · Predicted Active (Cyan)", pad.l, 12);
  [20, 30, 50, 80, 120, 200].forEach((f) => ctx.fillText(`${f}Hz`, xOf(f) - 10, h - 6));
}

$("btn-dba-clear")?.addEventListener("click", async () => {
  const res = await api("/api/dba/clear", "POST");
  if (res && res.ok) {
    if ($("dba-rew-left")) $("dba-rew-left").value = "";
    if ($("dba-rew-right")) $("dba-rew-right").value = "";
    if ($("dba-rew-rear")) $("dba-rew-rear").value = "";
    if ($("dba-analysis-result")) {
      $("dba-analysis-result").textContent = "DBA DSP filters cleared (returned to normal non-DBA listening).";
    }
    showToast("DBA DSP filters cleared");
    await refreshDBAStatus();
  } else {
    showToast(res?.detail || "Failed to clear DBA filters");
  }
});

document.querySelector('.tab[data-tab="dba"]')?.addEventListener("click", refreshDBAStatus);

async function inspectCamillaDSP() {
  const out = $("cdsp-inspect-output");
  if (!out) return;
  try {
    const res = await api("/api/audio/camilladsp/inspect");
    if (!res || !res.ok) {
      out.textContent = res?.detail || "Could not inspect CamillaDSP.";
      return;
    }
    const mode = res.dsp_active || res.dba_enabled ? "DSP ACTIVE" : "BIT-PERFECT BYPASS (No Filters Active)";
    const runStr = res.running ? "Running" : "Stopped";
    const volStr = res.volume_mode === "software"
      ? `Software (${res.volume_percent}%${res.volume_muted ? ", MUTED" : ""})`
      : `${(res.volume_mode || "disabled").toUpperCase()}`;
    const resStr = res.resample_enabled
      ? `${res.resample_rate} Hz / ${res.resample_bit_depth}-bit (${res.resample_algorithm})`
      : "OFF";
    const header = `<div><strong>Mode:</strong> ${mode} | <strong>CamillaDSP:</strong> ${runStr} (${res.source}) | <strong>Room EQ:</strong> ${res.eq_active ? "ON" : "OFF"} | <strong>DBA:</strong> ${res.dba_enabled ? "ON" : "OFF"} | <strong>Volume:</strong> ${volStr} | <strong>Resample:</strong> ${resStr}</div>`;
    const dev = res.devices || {};
    const devLine = dev.samplerate ? `<div style="margin-top:4px;"><strong>Pipeline:</strong> ${dev.samplerate} Hz, ${dev.playback_format || "--"} → ${dev.playback_device || "--"} (rate_adjust=${Boolean(dev.enable_rate_adjust)})</div>` : "";
    const filters = res.filters || [];
    const filterList = filters.length
      ? `<ul style="margin:6px 0 0 18px;">${filters.map((f) => `<li><code>${f.name}</code> [<strong>${f.type}</strong>]: ${f.detail}</li>`).join("")}</ul>`
      : `<div style="margin-top:6px;"><em>No filters loaded (clean pass-through).</em></div>`;
    out.innerHTML = header + devLine + filterList;
  } catch (err) {
    out.textContent = `Inspect failed: ${err?.message || err}`;
  }
}

$("btn-inspect-cdsp")?.addEventListener("click", inspectCamillaDSP);
document.querySelector('.tab[data-tab="audio"]')?.addEventListener("click", inspectCamillaDSP);

async function loadHomeAssistantConfig() {
  if (!$("sys-ha-enabled")) return;
  try {
    const res = await api("/api/system/home-assistant");
    $("sys-ha-enabled").checked = Boolean(res.enabled);
    if ($("sys-ha-url")) $("sys-ha-url").value = res.url || "";
    if ($("sys-ha-token")) {
      $("sys-ha-token").value = "";
      $("sys-ha-token").placeholder = res.token_set ? "Token saved (leave blank to keep)" : "Paste HA Long-Lived Access Token";
    }
    if ($("sys-ha-prefix")) $("sys-ha-prefix").value = res.entity_prefix || "hydrasound";
    if ($("sys-ha-interval")) $("sys-ha-interval").value = res.push_interval_s || 10;
    if ($("sys-ha-verify-ssl")) $("sys-ha-verify-ssl").checked = res.verify_ssl !== false;
    const st = res.status || {};
    const statusEl = $("sys-ha-status");
    if (statusEl) {
      if (!res.enabled) {
        statusEl.textContent = "Disabled.";
      } else if (st.last_error) {
        statusEl.textContent = `Error: ${st.last_error}`;
      } else if (st.last_push_ts) {
        const dt = new Date(st.last_push_ts * 1000).toLocaleTimeString();
        statusEl.textContent = `Connected — last push at ${dt} (${st.pushed_count || 0} updates sent).`;
      } else {
        statusEl.textContent = "Enabled — awaiting first push…";
      }
    }
  } catch {}
}

$("btn-sys-ha-save")?.addEventListener("click", async () => {
  const payload = {
    enabled: Boolean($("sys-ha-enabled")?.checked),
    url: ($("sys-ha-url")?.value || "").trim(),
    token: ($("sys-ha-token")?.value || "").trim(),
    entity_prefix: ($("sys-ha-prefix")?.value || "hydrasound").trim() || "hydrasound",
    push_interval_s: parseInt($("sys-ha-interval")?.value || "10", 10) || 10,
    verify_ssl: Boolean($("sys-ha-verify-ssl")?.checked),
  };
  const res = await api("/api/system/home-assistant", "PUT", payload);
  if (res && res.ok) {
    showToast("Home Assistant settings saved");
    await loadHomeAssistantConfig();
  }
});

$("btn-sys-ha-test")?.addEventListener("click", async () => {
  const statusEl = $("sys-ha-status");
  if (statusEl) statusEl.textContent = "Testing Home Assistant connection…";
  const res = await api("/api/system/home-assistant/test", "POST");
  if (res && res.ok) {
    const pushed = res.push && res.push.ok ? ` (pushed ${res.push.pushed} entities)` : "";
    if (statusEl) statusEl.textContent = `OK: ${res.message || "API running"}${pushed}`;
    showToast("Home Assistant connection OK");
  } else {
    if (statusEl) statusEl.textContent = `Failed: ${res?.error || res?.detail || "Connection error"}`;
    showToast("Home Assistant test failed");
  }
});

document.querySelector('.tab[data-tab="system"]')?.addEventListener("click", loadHomeAssistantConfig);
loadHomeAssistantConfig();
