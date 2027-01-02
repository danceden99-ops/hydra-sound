"""Settings index for the v2 UI: every simple setting, where it lives, and how to edit it.

Built from the config models' JSON Schema, so a field added to a model shows up in the v2
settings search and as a generated form field without any frontend change. Each entry:

    {"path": "renderers.slimproto.idle_close_seconds", "section": "renderers.slimproto",
     "page": "configure/sources", "group": "Slimproto", "label": "Idle close seconds",
     "kind": "int", "min": 1, "max": 600, "form": true, ...}

``kind`` is one of bool, int, number, string, enum, secret. ``form: false`` marks a setting that
has its own UI elsewhere (Wi-Fi card, OS tuning, interface switch...) and must not be generated;
it is still searchable. Internal fields are left out entirely.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from pydantic import BaseModel

from app.config import (
    AES67Config,
    AirPlayConfig,
    AudioOutputConfig,
    BluetoothConfig,
    DLNAConfig,
    GoogleCastConfig,
    HomeAssistantConfig,
    HydraConfig,
    IRConfig,
    NetworkConfig,
    PTPConfig,
    QobuzConfig,
    RenderersConfig,
    SlimprotoConfig,
    SpotifyConfig,
    SystemConfig,
    USBInputConfig,
    VBANConfig,
    VolumeConfig,
)
from app.features import build_manifest


@dataclass(frozen=True)
class Section:
    path: str  # config path prefix
    model: type[BaseModel]
    page: str
    group: str  # heading shown in search results
    feature: str  # manifest feature that must be available


SECTIONS: tuple[Section, ...] = (
    Section("renderers", RenderersConfig, "configure/sources", "Sources", "sources"),
    Section("renderers.spotify", SpotifyConfig, "configure/sources", "Spotify Connect", "spotify"),
    Section("renderers.qobuz", QobuzConfig, "configure/sources", "Qobuz Connect", "qobuz"),
    Section("renderers.airplay", AirPlayConfig, "configure/sources", "AirPlay", "airplay"),
    Section("renderers.dlna", DLNAConfig, "configure/sources", "DLNA / UPnP", "dlna"),
    Section("renderers.slimproto", SlimprotoConfig, "configure/sources", "Slimproto", "slimproto"),
    Section("renderers.googlecast", GoogleCastConfig, "configure/sources", "Google Cast", "googlecast"),
    Section("renderers.bluetooth", BluetoothConfig, "configure/sources", "Bluetooth", "bluetooth"),
    Section("renderers.vban", VBANConfig, "configure/sources", "VBAN", "vban"),
    Section("renderers.aes67", AES67Config, "configure/sources", "AES67 receiver", "aes67"),
    Section("renderers.usb_input", USBInputConfig, "configure/sources", "Line / USB input", "usb_input"),
    Section("outputs.bus1.device", AudioOutputConfig, "configure/output", "Output device", "output_dsp"),
    Section("outputs.bus1.volume", VolumeConfig, "configure/output", "Volume", "volume"),
    Section("ptp", PTPConfig, "configure/network", "PTP clock", "network_sync"),
    Section("network", NetworkConfig, "configure/network", "LAN", "network_sync"),
    Section("ir", IRConfig, "configure/remote", "IR remote", "ir"),
    Section("home_assistant", HomeAssistantConfig, "configure/remote", "Home Assistant", "home_assistant"),
    Section("system", SystemConfig, "maintain/system", "System", "system"),
)

# Never listed: identifiers and values the box manages itself.
INTERNAL = {
    "renderers.usb_input.alsa_card_id",
    "renderers.usb_input.usb_serial",
    "outputs.bus1.device.alsa_card_id",
    "outputs.bus1.device.usb_serial",
    "outputs.bus1.device.bit_perfect",
    "outputs.bus1.volume.current_volume",
    "outputs.bus1.volume.muted",
    "outputs.bus1.volume.usb_disabled_confirmed",
    "system.node_uuid",
    "system.ui_preference",  # unused since the classic interface was removed (kept for old config files)
    "system.ui_preference_chosen",
    "system.install_profile",
}
INTERNAL_PATTERNS = (re.compile(r"^renderers\.[a-z_0-9]+\.device_name$"),)  # set from renderers.device_name

# Searchable, but edited by their own UI (not generated as plain fields). Page overrides too.
NO_FORM: dict[str, str | None] = {
    "outputs.bus1.device.device_id": None,
    "outputs.bus1.device.device_name": None,
    "renderers.usb_input.device_id": None,
    "renderers.usb_input.device_name": None,
    "network.wifi_ssid": None,
    "network.wifi_password": None,
    "network.wifi_country": None,
    "network.wifi_enabled": None,
    "network.wifi_band": None,
    "network.wifi_power_save": None,
    "ptp.os_ptp_tuning_enabled": None,
    "ptp.disable_wifi_bt_overlays": None,
    "system.node_role": "configure/network",
    "system.disable_wifi_bt": None,
    "system.zram_enabled": None,
    "system.headless_gpu_mem": None,
    "system.logging_enabled": "maintain/logs",
    "system.length_unit": None,  # drawn by hand on Maintain -> System
}
# Labels (and help) matching the hand-written forms, so search finds what the page shows.
# Fields not listed get a label generated from their name.
LABELS: dict[str, tuple[str, str]] = {
    "renderers.device_name": ("Advertised name", "The name AirPlay, Spotify, DLNA, Cast and Bluetooth show for this box."),
    "renderers.lock_mode": ("When two sources play (lock policy)", ""),
    "renderers.pause_timeout_seconds": ("Paused source keeps the output for", ""),
    "renderers.spotify.auth_mode": ("Spotify sign-in", ""),
    "renderers.spotify.normalisation": ("Spotify loudness normalisation", ""),
    "renderers.qobuz.auth_mode": ("Qobuz sign-in", ""),
    "renderers.airplay.version": ("AirPlay protocol", ""),
    "renderers.slimproto.server": ("Slimproto server", "Lyrion / Music Assistant server, host or host:port."),
    "renderers.slimproto.idle_close_seconds": ("Release the DAC after", ""),
    "renderers.slimproto.debug_log": ("Slimproto verbose log", ""),
    "renderers.bluetooth.auto_trust": ("Trust Bluetooth devices after pairing", ""),
    "renderers.vban.sender_ip": ("VBAN: only accept from IP", ""),
    "renderers.vban.latency_ms": ("VBAN jitter buffer", ""),
    "renderers.vban.rate_match": ("VBAN: follow the sender's clock", "Plays a few hundred ppm faster/slower only while the buffer drifts, instead of dropping audio. Off = always unchanged."),
    "renderers.aes67.sdp": ("AES67 stream description (SDP)", ""),
    "renderers.aes67.latency_ms": ("AES67 jitter buffer", ""),
    "renderers.aes67.rate_match": ("AES67: follow the sender's clock", "Plays a few hundred ppm faster/slower only while the buffer drifts. Not used when locked to PTP."),
    "renderers.aes67.ptp_synced": ("Lock AES67 playout to PTP", ""),
    "renderers.aes67.sub_receiver": ("AES67 subwoofer receiver (low delay)", "Plays a few ms after the sending Hydra Sound box's own speakers. This box then plays nothing else."),
    "renderers.aes67.ptp_link_offset_ms": ("AES67: play after the front speakers by", ""),
    "renderers.usb_input.route_to_output": ("Play the input through this box's output", ""),
    "renderers.usb_input.forward_aes67": ("Send the input to the network as AES67", ""),
    "outputs.bus1.device.device_id": ("Output device (DAC)", ""),
    "outputs.bus1.device.resample_enabled": ("Resampling", "Off keeps playback bit-perfect."),
    "outputs.bus1.device.resample_rate": ("Resample rate", ""),
    "outputs.bus1.device.resample_bit_depth": ("Resample bit depth", ""),
    "outputs.bus1.device.resample_algorithm": ("Resampler algorithm", ""),
    "outputs.bus1.device.dither_24bit_spdif": ("24-bit dither for S/PDIF and Toslink", ""),
    "outputs.bus1.device.dsp_headroom_db": ("DSP headroom", ""),
    "outputs.bus1.volume.mode": ("Volume control", "Disabled (0 dB), hardware mixer or software."),
    "outputs.bus1.volume.curve": ("Volume curve", ""),
    "outputs.bus1.volume.power_on_volume": ("Power-on volume", ""),
    "outputs.bus1.volume.max_volume": ("Maximum volume", ""),
    "outputs.bus1.volume.step_size": ("Volume step size", ""),
    "outputs.bus1.volume.hardware_mixer_name": ("Hardware mixer name", ""),
    "ptp.enabled": ("Run PTP", ""),
    "ptp.follow_grandmaster": ("Follow grandmaster clock (standalone)", "Keeps this standalone box's system clock locked to the PTP grandmaster without enabling DBA slave mode or changing audio routing."),
    "ptp.interface": ("PTP network interface", ""),
    "ptp.domain": ("PTP domain", ""),
    "ptp.priority1": ("PTP priority 1", ""),
    "ptp.disable_eee": ("Turn off Energy-Efficient Ethernet", ""),
    "network.hostname": ("Host name", ""),
    "network.mode": ("Address (DHCP or fixed)", ""),
    "network.static_ip": ("Fixed IP address", ""),
    "network.wifi_ssid": ("Wi-Fi network", ""),
    "network.wifi_password": ("Wi-Fi password", ""),
    "network.wifi_power_save": ("Wi-Fi power saving", ""),
    "network.wifi_band": ("Wi-Fi band", ""),
    "ir.mode": ("IR receiver", "Off, FLIRC USB receiver or GPIO receiver."),
    "ir.gpio_pin": ("IR GPIO pin", ""),
    "home_assistant.enabled": ("Push status to Home Assistant", ""),
    "home_assistant.url": ("Home Assistant URL", ""),
    "home_assistant.token": ("Home Assistant access token", ""),
    "home_assistant.push_interval_s": ("Home Assistant push interval", ""),
    "home_assistant.verify_ssl": ("Verify the Home Assistant TLS certificate", ""),
    "system.github_repo": ("Software source (GitHub repository)", ""),
    "system.logging_enabled": ("Keep the log on disk", ""),
    "system.volatile_journal": ("Keep the system journal in RAM", "Spares the SD card; the journal is lost on reboot. Applies after a reboot."),
    "system.node_role": ("Node role (standalone, master, rear slave)", ""),
    "system.disable_wifi_bt": ("Turn off Wi-Fi and Bluetooth", ""),
    "system.zram_enabled": ("Compressed swap in RAM (zram)", ""),
    "system.headless_gpu_mem": ("Minimal GPU memory", ""),
    "system.status_display": ("Status screen on HDMI", "A display plugged into this box shows what plays."),
    "system.screen_sleep": ("Put the display to sleep when idle", "Off: a moving sentence is shown instead."),
    "system.screen_dim_look": ("Colours of the dimmed screen", "Used in a movie profile after the first 2 minutes."),
    "system.screen_dim_backlight": ("Backlight of the dimmed screen", "Percent of the bright level. Only monitors that allow it over HDMI."),
    "system.screen_backlight": ("Backlight of the bright screen", "Percent; 0 leaves it as set on the monitor."),
    "system.length_unit": ("Length unit (feet or meters)", "Used for the room dimensions in the DBA wizard. Feet is the default; values are stored in meters."),
}
# Panels and tools that are not settings, so that search finds them too:
# (page, start of the panel's heading, other words people would type).
# tools/ui_e2e/smoke.mjs fails when a heading on a page cannot be found.
PANELS: tuple[tuple[str, str, str], ...] = (
    ("configure/sources", "Network name and lock policy", "advertised device name priority pause"),
    ("configure/output", "Room EQ / FIR", "filter impulse response rephase equalizer correction upload"),
    ("configure/output", "DSP profiles", "music movie home theater low latency camilladsp crossover"),
    ("configure/output", "Multichannel", "crossover subwoofer channels routing 16i16 6i6 lfe"),
    ("configure/output", "Speaker on the output", "tweeter protection high pass crossover"),
    ("configure/output", "Equipment-room 16i16 monitor", "scarlett focusrite mixer"),
    ("configure/network", "PTP clock", "ieee 1588 sync grandmaster"),
    ("configure/network", "Master / slave link", "rear box pair dba"),
    ("configure/network", "PTP operating-system tuning", "timestamp"),
    ("configure/cluster", "This unit", "cluster role master rear closet"),
    ("configure/cluster", "Discovered followers", "cluster boxes find"),
    ("configure/cluster", "Profile linkage", "cluster music movie follow"),
    ("configure/network", "Link to the master", "rear box pair dba slave"),
    ("configure/network", "Rear trim", "rear sub level gain delay dba"),
    ("configure/network", "Slave rear trim", "rear sub level gain delay dba"),
    ("configure/network", "Pairing", "rear box pair slave master"),
    ("configure/network", "DBA actions", "mute rear test dba"),
    ("configure/network", "Rear delay budget", "latency ms distance dba"),
    ("configure/setup", "Where the sound comes from", "sources wizard"),
    ("configure/setup", "Speakers", "wizard layout subwoofer"),
    ("configure/setup", "Cables and ports", "wiring 16i16 6i6 scarlett inputs outputs"),
    ("configure/remote", "Teach the remote", "ir infrared learn buttons"),
    ("calibrate/plan", "Rear delay budget", "latency ms distance dba"),
    ("maintain/reporting", "Last Generated Digest", "report weekly email"),
    ("calibrate/plan", "1. Calibrate the rear DBA", "double bass array subwoofer"),
    ("calibrate/plan", "2. Measure for the FIR", "room eq rew sweep"),
    ("calibrate/plan", "3. Load the FIR and verify", "room eq filter"),
    ("calibrate/plan", "4. Save a backup", "calibration"),
    ("calibrate/plan", "Front delay budget", "latency ms distance"),
    ("calibrate/plan", "AVR calibration helper", "yamaha denon marantz receiver ypao audyssey lip sync lipsync speaker distance"),
    ("calibrate/sub-tuning", "1. Get ready", "subwoofer tuning"),
    ("calibrate/sub-tuning", "2. Microphone", "mic calibration file umik"),
    ("calibrate/sub-tuning", "3. Loudness", "level noise spl volume"),
    ("calibrate/sub-tuning", "4. Match the sub levels", "subwoofer gain"),
    ("calibrate/sub-tuning", "5. Sweeps", "measure subwoofer position"),
    ("calibrate/sub-tuning", "6. Result", "apply optimize delay polarity undo"),
    ("calibrate/sub-tuning", "8. MIMO-EQ for music", "mimo bass"),
    ("calibrate/sub-tuning", "Places around the main seat", "room plan microphone position mlp"),
    ("calibrate/test-signals", "Sine tone", "generator frequency"),
    ("calibrate/test-signals", "Band-limited pink noise", "generator speaker level"),
    ("calibrate/test-signals", "Your WAV files", "upload play"),
    ("calibrate/test-signals", "Level", "test volume"),
    ("calibrate/latency", "With a Scarlett 16i16", "delay latency 16i16 loopback cable center front tweeter dac optical adat"),
    ("calibrate/latency", "Before you start", "delay measure lip sync line input loopback"),
    ("calibrate/lipsync", "1. Test clips", "lip sync lipsync iphone phone video flash clip atmos dts"),
    ("calibrate/lipsync", "2. Film the screen", "lip sync iphone camera 60 fps recording"),
    ("calibrate/lipsync", "3. Send the recording", "lip sync upload video analyze avr yamaha delay"),
    ("calibrate/lipsync", "4. Result", "lip sync delay audio video offset mpv audio-delay avr yamaha roku"),
    ("calibrate/lipsync", "Connections (optional)", "jellyfin api key test connection server address hdfury vertex2 ip lip sync"),
    ("calibrate/lipsync", "Play and watch from here", "cast jellyfin roku mpv shim test clip hdfury lip sync"),
    ("calibrate/lipsync", "5. Let mpv ask for the delay", "mpv lua script audio-delay json jellyfin shim lip sync"),
    ("calibrate/lipsync", "Measurements", "lip sync results history"),
    ("maintain/updates", "Hydra Sound", "software version upgrade release"),
    ("maintain/updates", "Operating system packages", "apt upgrade linux"),
    ("maintain/updates", "Raspberry Pi firmware", "eeprom bootloader"),
    ("maintain/backup", "This box", "create backup restore settings"),
    ("maintain/backup", "Saved backups", "restore download"),
    ("maintain/logs", "This box", "health cpu temperature fan memory"),
    ("maintain/logs", "Active DSP", "camilladsp yaml"),
    ("maintain/logs", "Delay budget", "latency ms"),
    ("maintain/logs", "Network test", "speed lan"),
    ("maintain/logs", "Program log", "errors debug download"),
    ("maintain/confidence", "Output checker", "safety test"),
    ("maintain/confidence", "Audio Path Check", "signal test channels"),
    ("maintain/confidence", "FIR load & thermal test", "cpu load temperature fan stress benchmark"),
    ("maintain/confidence", "Stress test", "combined soak load fir aes67 ptp adat usb"),
    ("maintain/confidence", "USB test with the 16i16", "scarlett soak samples errors dropout click"),
    ("maintain/confidence", "16i16 loop tests", "scarlett loopback cable"),
    ("maintain/confidence", "PTP clock", "sync offset"),
    ("maintain/confidence", "AES67 network loop", "test stream"),
    ("maintain/confidence", "ADAT loop", "optical test"),
    ("maintain/reporting", "Schedule & Idle Confidence Tests", "report automatic nightly"),
    ("maintain/reporting", "Delivery", "report email send"),
    ("maintain/system", "Software source and system", "github repository"),
    ("maintain/system", "Operating-system tuning", "zram gpu wifi bluetooth"),
    ("maintain/system", "SSH access", "remote login key"),
    ("maintain/system", "Power", "reboot restart shutdown"),
)

SECRET = re.compile(r"(^|_)(password|token)$")

LABEL_FIXES = {
    "Dsd": "DSD",
    "Ip": "IP",
    "Ssl": "SSL",
    "Gpio": "GPIO",
    "Flirc": "FLIRC",
    "Ptp": "PTP",
    "Aes67": "AES67",
    "Dscp": "DSCP",
    "Eee": "EEE",
    "Hpf": "HPF",
    "Sdp": "SDP",
    "Sap": "SAP",
    "Dns": "DNS",
    "Db": "dB",
    "Ms": "ms",
    "Hz": "Hz",
    "Spdif": "S/PDIF",
    "Url": "URL",
    "Sbc": "SBC",
    "Xq": "XQ",
    "Aptx": "aptX",
    "Hd": "HD",
    "Aac": "AAC",
    "Gpu": "GPU",
    "Zram": "zram",
    "Wifi": "Wi-Fi",
    "Bt": "Bluetooth",
}


def _label(name: str) -> str:
    words = [LABEL_FIXES.get(w.capitalize(), w) for w in name.split("_")]
    text = " ".join(words)
    return text[0].upper() + text[1:] if text else name


def _kind(path: str, prop: dict) -> dict | None:
    """Edit kind for a JSON-Schema property, or None for anything not a plain value."""
    if "enum" in prop:
        return {"kind": "enum", "options": list(prop["enum"])}
    types = prop.get("type")
    if isinstance(types, list) or "anyOf" in prop or "$ref" in prop:
        return None
    if types == "boolean":
        return {"kind": "bool"}
    if types in ("integer", "number"):
        out: dict = {"kind": "int" if types == "integer" else "number"}
        for src, dst in (("minimum", "min"), ("maximum", "max"), ("exclusiveMinimum", "min"), ("exclusiveMaximum", "max")):
            if src in prop:
                out[dst] = prop[src]
        return out
    if types == "string":
        return {"kind": "secret" if SECRET.search(path.rsplit(".", 1)[1]) else "string", **({"max_length": prop["maxLength"]} if "maxLength" in prop else {})}
    return None


def settings_index(cfg: HydraConfig, hidden: dict[str, str] | None = None) -> dict:
    """Every setting available in this install profile, with its page and edit kind."""
    manifest = build_manifest(cfg, hidden)
    available = {f["id"] for f in manifest["features"] if f.get("available")}
    fields: list[dict] = []
    for sec in SECTIONS:
        if sec.feature not in available:
            continue
        schema = sec.model.model_json_schema()
        for name, prop in schema.get("properties", {}).items():
            path = f"{sec.path}.{name}"
            if path in INTERNAL or any(p.match(path) for p in INTERNAL_PATTERNS):
                continue
            kind = _kind(path, prop)
            if kind is None:
                continue  # nested sections, lists, dicts: they have their own sections or UI
            label, help_text = LABELS.get(path, (_label(name), ""))
            entry = {
                "path": path,
                "section": sec.path,
                "page": sec.page,
                "group": sec.group,
                "label": label,
                "help": help_text or prop.get("description", ""),
                "form": path not in NO_FORM,
                **kind,
            }
            if NO_FORM.get(path):
                entry["page"] = NO_FORM[path]
            fields.append(entry)
    pages = [
        {"id": p["id"], "label": p["label"], "mode": m["label"]}
        for m in manifest["navigation"]
        for p in m["pages"]
        if p["available"]
    ]
    shown = {p["id"] for p in pages}
    panels = [{"page": page, "label": label, "keywords": words} for page, label, words in PANELS if page in shown]
    return {"fields": fields, "pages": pages, "panels": panels}
