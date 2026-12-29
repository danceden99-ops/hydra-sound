"""Persistent configuration management for Hydra Sound."""

from __future__ import annotations

import inspect
import ipaddress
import json
import logging
import os
import re
from dataclasses import replace
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.features import InstallProfile, UiPreference, apply_profile_to_config

LatencyMode = Literal["standard", "low", "lowest"]


class AudioOutputConfig(BaseModel):
    device_id: str = "hw:0,0"
    device_name: str = "Default Audio Device"
    alsa_card_id: str = ""
    usb_serial: str = ""
    bit_perfect: bool = True
    resample_enabled: bool = False
    resample_rate: int = 96000
    resample_bit_depth: Literal[16, 24, 32] = 24
    resample_algorithm: Literal[
        "SincVeryHigh",
        "SincHigh",
        "SincMedium",
        "SincFast",
    ] = "SincVeryHigh"
    # On by default: S/PDIF and Toslink carry at most 24 bits, and 24-bit TPDF
    # dither (~-141 dBFS) is inaudible on true 32-bit DACs. Only used in DSP mode.
    dither_24bit_spdif: bool = True
    # Digital headroom (dB) kept free when resampling or EQ/FIR is active, so
    # inter-sample overs aren't clipped. Folded into the Software volume max limit.
    dsp_headroom_db: float = Field(default=3.0, ge=0.0, le=12.0)
    # CamillaDSP block size (see app.audio.latency): "standard" ~21 ms blocks (best for FIR),
    # "low" ~11 ms and "lowest" ~5 ms for video lip-sync (IIR EQ / crossovers, no long FIR).
    latency_mode: LatencyMode = "standard"


class VolumeConfig(BaseModel):
    mode: Literal["disabled", "hardware", "software"] = "disabled"
    curve: Literal["logarithmic", "linear"] = "logarithmic"
    power_on_volume: int = Field(default=35, ge=0, le=100)
    max_volume: int = Field(default=70, ge=1, le=100)
    step_size: int = Field(default=2, ge=1, le=20)
    current_volume: int = Field(default=35, ge=0, le=100)
    muted: bool = False
    hardware_mixer_name: str = "PCM"
    usb_disabled_confirmed: bool = False


class IRConfig(BaseModel):
    mode: Literal["disabled", "flirc", "gpio"] = "disabled"
    gpio_pin: int = Field(default=17, ge=2, le=27)
    flirc_key_vol_up: str = "KEY_VOLUMEUP"
    flirc_key_vol_down: str = "KEY_VOLUMEDOWN"
    flirc_key_mute: str = "KEY_MUTE"
    flirc_key_mute_on: str = "KEY_F7"
    flirc_key_mute_off: str = "KEY_F8"
    flirc_key_input_select: str = "KEY_F10"
    flirc_key_input_release: str = "KEY_F11"
    flirc_key_input_toggle: str = "KEY_F12"
    flirc_key_profile_cycle: str = "KEY_F9"
    flirc_key_profile_music: str = "KEY_F4"
    flirc_key_profile_home_theater: str = "KEY_F5"
    flirc_key_profile_custom: str = "KEY_F6"
    custom_profile_id: str = ""
    gpio_keymap: dict[str, int] = Field(default_factory=dict)


class NetworkConfig(BaseModel):
    hostname: str = "hydrasound"
    interface: str = "eth0"
    mode: Literal["dhcp", "static"] = "dhcp"
    static_ip: str = ""
    subnet_mask: str = "24"
    gateway: str = ""
    dns: str = "1.1.1.1,8.8.8.8"
    wifi_ssid: str = ""
    wifi_password: str = ""
    wifi_country: str = "US"
    wifi_enabled: bool = True
    wifi_band: Literal["auto", "2.4ghz", "5ghz"] = "auto"
    # Wi-Fi power saving: "unset" leaves the OS default; "on"/"off" are enforced at boot.
    wifi_power_save: Literal["unset", "on", "off"] = "unset"
    # The web interface answers this box's own subnet only (app.network.lan_guard). Other networks
    # that may use it, for example a VPN: "10.8.0.0/24, 192.168.5.0/24".
    extra_networks: str = ""

    @field_validator("extra_networks")
    @classmethod
    def _check_networks(cls, v: str) -> str:
        from app.network.lan_guard import parse_networks

        return ", ".join(str(n) for n in parse_networks(v))


class SpotifyConfig(BaseModel):
    enabled: bool = True
    device_name: str = "Hydra Sound"
    auth_mode: Literal["zeroconf", "credentials"] = "zeroconf"
    username: str = ""
    password: str = ""
    bitrate: int = 320
    # Spotify loudness normalisation (per-track gain inside the renderer). Off keeps
    # tracks at their mastered level; Hydra's max-volume limit still caps output.
    normalisation: bool = False


class QobuzConfig(BaseModel):
    enabled: bool = True
    device_name: str = "Hydra Sound"
    auth_mode: Literal["zeroconf", "credentials"] = "zeroconf"
    email: str = ""
    password: str = ""


class AirPlayConfig(BaseModel):
    enabled: bool = True
    device_name: str = "Hydra Sound"
    version: Literal["1", "2"] = "1"


class DLNAConfig(BaseModel):
    enabled: bool = True
    device_name: str = "Hydra Sound"


class SlimprotoConfig(BaseModel):
    """Slimproto player (squeezelite) for Lyrion Music Server, Music Assistant, swyh-rs."""

    enabled: bool = False
    device_name: str = "Hydra Sound"
    # Server to connect to as "host" or "host:port". Empty = discover it on the LAN.
    server: str = ""
    # DSD over PCM (DoP): lets the server send DSD files to a DoP-capable DAC.
    dsd: Literal["off", "dop"] = "off"
    # Release the DAC after this many seconds without playback.
    idle_close_seconds: int = Field(default=5, ge=1, le=600)
    # Log everything squeezelite prints (for bug reports); off keeps the log readable.
    debug_log: bool = False

    @field_validator("server")
    @classmethod
    def _validate_server(cls, v: str) -> str:
        v = v.strip()
        if not v:
            return ""
        if not re.fullmatch(r"[A-Za-z0-9._\-\[\]:]{1,253}", v) or v.startswith("-"):
            raise ValueError("server must be a host name or IP, optionally with :port")
        return v


class GoogleCastConfig(BaseModel):
    enabled: bool = False  # Disabled by default due to proprietary DRM/cert limits
    device_name: str = "Hydra Sound"


class BluetoothConfig(BaseModel):
    """Configuration model for BlueZ / BlueALSA A2DP Sink."""

    enabled: bool = False
    device_name: str = "Hydra Sound"
    auto_trust: bool = True
    enable_sbc_xq: bool = True
    enable_aptx: bool = True
    enable_aptx_hd: bool = True
    enable_aac: bool = True


class USBInputConfig(BaseModel):
    """Configuration model for Analog Line, S/PDIF Digital, Dante AVIO, and UAC capture inputs."""

    enabled: bool = False
    input_type: Literal["auto", "analog", "spdif"] = "auto"
    device_id: str = ""
    device_name: str = "Line / S/PDIF / USB Input"
    alsa_card_id: str = ""
    usb_serial: str = ""
    # Which jacks of a known interface to play (a Jack id from app.audio.interfaces); "" = the first pair.
    input_port: str = Field(default="", max_length=24, pattern=r"^[a-z0-9_]*$")
    sample_rate: int = Field(default=48000, ge=8000, le=384000)
    bit_depth: Literal[16, 24, 32] = 24
    channels: int = Field(default=2, ge=1, le=2)
    route_to_output: bool = True
    forward_aes67: bool = False
    aes67_multicast_group: str = "239.69.20.1"
    aes67_port: int = Field(default=5004, ge=1024, le=65535)
    aes67_encoding: Literal["L16", "L24"] = "L24"
    aes67_ptime_ms: float = Field(default=1.0, ge=0.25, le=4.0)
    aes67_stream_name: str = "Hydra Sound Input"
    auto_detect_signal: bool = False
    signal_threshold_db: float = Field(default=-60.0, ge=-100.0, le=-10.0)

    @field_validator("aes67_multicast_group")
    @classmethod
    def _check_input_aes67_group(cls, v: str) -> str:
        v = v.strip() or "239.69.20.1"
        try:
            return str(ipaddress.IPv4Address(v))
        except ValueError as exc:
            raise ValueError("AES67 multicast group must be a valid IPv4 address") from exc


class VBANConfig(BaseModel):
    """VBAN network audio receiver (VB-Audio protocol, UDP). Off by default."""

    enabled: bool = False
    port: int = Field(default=6980, ge=1024, le=65535)
    # VBAN stream name to accept (max 16 ASCII chars). Empty accepts any stream name.
    stream_name: str = "Stream1"
    # Only accept packets from this sender IP. Empty accepts any sender on the network.
    sender_ip: str = ""
    # Jitter buffer: audio queued before/while playing, absorbs network timing jitter.
    latency_ms: int = Field(default=100, ge=20, le=1000)
    # Follow the sender's clock: when the jitter buffer drifts away from its starting level the
    # audio is played a few hundred ppm faster/slower instead of dropping or repeating audio.
    # Untouched (bit exact) while the buffer is steady. Turn off to always pass audio unchanged.
    rate_match: bool = True

    @field_validator("stream_name")
    @classmethod
    def _check_stream_name(cls, v: str) -> str:
        v = v.strip()
        if len(v) > 16 or not v.isascii() or not v.isprintable():
            raise ValueError("VBAN stream name must be at most 16 printable ASCII characters")
        return v

    @field_validator("sender_ip")
    @classmethod
    def _check_sender_ip(cls, v: str) -> str:
        v = v.strip()
        if v:
            try:
                return str(ipaddress.IPv4Address(v))
            except ValueError as exc:
                raise ValueError("Sender IP must be a valid IPv4 address (or empty)") from exc
        return v


class AES67Config(BaseModel):
    """AES67 (RTP audio-over-IP) receiver. Off by default.

    The stream is described either by pasting its SDP (``sdp``) or by the manual fields.
    """

    enabled: bool = False
    # SDP text of the stream to receive (from the sender's web UI/Dante Controller export or
    # picked from SAP-announced streams). When set it overrides the manual fields below.
    sdp: str = Field(default="", max_length=8000)
    multicast_group: str = "239.69.1.1"
    port: int = Field(default=5004, ge=1024, le=65535)
    encoding: Literal["L16", "L24"] = "L24"
    sample_rate: int = 48000
    channels: int = Field(default=2, ge=1, le=64)
    # Only accept packets from this sender IP. Empty accepts any sender of the stream.
    source_ip: str = ""
    # Local IPv4 address of the NIC to join the multicast group on (empty = system default).
    interface_ip: str = ""
    # First channel of the stereo pair to play when the stream has more than two channels.
    channel_offset: int = Field(default=0, ge=0, le=62)
    # Listen for SAP announcements (224.2.127.254) so streams can be picked from a list.
    sap_discovery: bool = True
    # Jitter buffer: absorbs network jitter and clock drift (no PTP lock is attempted).
    latency_ms: int = Field(default=50, ge=10, le=1000)
    # Deterministic PTP playout mode (used by DBA Slave or PTP-locked AES67).
    ptp_synced: bool = False
    ptp_link_offset_ms: float = Field(default=3.0, ge=0.5, le=50.0)
    # Low-delay subwoofer receiver: this box only plays this stream, keeps its output open and plays
    # ``ptp_link_offset_ms`` after the sending Hydra's own speakers (see renderers/rear_engine.py).
    sub_receiver: bool = False
    # Follow the sender's clock in jitter-buffer mode (see VBANConfig.rate_match). Never used
    # while playout is PTP-locked: there the sample clocks are already shared.
    rate_match: bool = True

    @field_validator("multicast_group", "source_ip", "interface_ip")
    @classmethod
    def _check_ipv4(cls, v: str) -> str:
        v = v.strip()
        if v:
            try:
                return str(ipaddress.IPv4Address(v))
            except ValueError as exc:
                raise ValueError("Must be a valid IPv4 address (or empty)") from exc
        return v

    @field_validator("sdp")
    @classmethod
    def _check_sdp(cls, v: str) -> str:
        if v.strip():
            from app.audio.aes67 import SDPError, parse_sdp

            try:
                parse_sdp(v)
            except SDPError as exc:
                raise ValueError(f"SDP not usable: {exc}") from exc
        return v

    @model_validator(mode="after")
    def _check_manual_stream(self) -> AES67Config:
        if not self.sdp.strip():
            from app.audio.aes67 import SDPError, validate_stream

            try:
                validate_stream(self.stream())
            except SDPError as exc:
                raise ValueError(str(exc)) from exc
        return self

    def stream(self):
        """The stream to receive: parsed from the SDP when given, else the manual fields."""
        from app.audio.aes67 import AES67Stream, parse_sdp

        if self.sdp.strip():
            stream = parse_sdp(self.sdp)
            if self.source_ip:  # an explicit filter in the settings wins over the SDP's
                stream = replace(stream, source_ip=self.source_ip)
            return stream
        return AES67Stream(
            name="AES67 stream",
            group=self.multicast_group,
            port=self.port,
            encoding=self.encoding,
            sample_rate=self.sample_rate,
            channels=self.channels,
            source_ip=self.source_ip,
        )


class RenderersConfig(BaseModel):
    device_name: str = "Hydra Sound"
    lock_mode: Literal["preempt_paused", "strict", "last_wins"] = "preempt_paused"
    pause_timeout_seconds: int = Field(default=60, ge=5, le=3600)
    spotify: SpotifyConfig = Field(default_factory=SpotifyConfig)
    qobuz: QobuzConfig = Field(default_factory=QobuzConfig)
    airplay: AirPlayConfig = Field(default_factory=AirPlayConfig)
    dlna: DLNAConfig = Field(default_factory=DLNAConfig)
    slimproto: SlimprotoConfig = Field(default_factory=SlimprotoConfig)
    googlecast: GoogleCastConfig = Field(default_factory=GoogleCastConfig)
    bluetooth: BluetoothConfig = Field(default_factory=BluetoothConfig)
    usb_input: USBInputConfig = Field(default_factory=USBInputConfig)
    vban: VBANConfig = Field(default_factory=VBANConfig)
    aes67: AES67Config = Field(default_factory=AES67Config)


class SystemConfig(BaseModel):
    github_repo: str = "danceden99-ops/hydra-sound"
    # Stored name kept for saved configs. Meaning: also keep the program log in a file on disk.
    # The latest lines are always kept in memory, whatever this says.
    logging_enabled: bool = False
    # Keep the systemd journal in RAM (Storage=volatile) to avoid SD writes during playback.
    volatile_journal: bool = True
    node_role: Literal["standalone", "master", "slave_dba"] = "standalone"
    install_profile: InstallProfile = "full"
    # Unused since v6.3.0 removed the classic interface ("/" always opens /v2/). Kept so older
    # config files load and a rollback to v6.2.x still finds its setting.
    ui_preference: UiPreference = "new"
    ui_preference_chosen: bool = False
    node_uuid: str = ""
    disable_wifi_bt: bool = False
    zram_enabled: bool = False
    headless_gpu_mem: bool = False
    # A display plugged into this box's HDMI shows the status screen (app.kiosk).
    status_display: bool = True
    # That display: sleep when idle (else a moving sentence), the colours and backlight of the dimmed
    # stage, and the backlight in percent for the bright one (0 = as set on the monitor). See app.kiosk.rest.
    screen_sleep: bool = True
    screen_dim_look: Literal["warm", "grey", "half", "quarter", "full"] = "warm"
    screen_dim_backlight: int = Field(default=50, ge=0, le=100)
    screen_backlight: int = Field(default=0, ge=0, le=100)
    # Unit for lengths typed and shown in the interface (the DBA wizard's room dimensions).
    # Everything is stored in metres; this only changes what the page shows.
    length_unit: Literal["ft", "m"] = "ft"
    # Local-only safety ceiling for rear DBA absorption trim (dB). Stored outside DBAConfig so
    # Master pushes to PUT /api/dba/profile can never override or raise it.
    dba_slave_max_trim_db: float = Field(default=6.0, ge=-30.0, le=6.0)


class PTPConfig(BaseModel):
    """IEEE 1588v2 Precision Time Protocol (linuxptp) configuration."""

    enabled: bool = False
    interface: str = "eth0"
    domain: int = Field(default=0, ge=0, le=127)
    priority1: int = Field(default=120, ge=0, le=255)
    dscp_event: int = Field(default=46, ge=0, le=63)
    dscp_general: int = Field(default=34, ge=0, le=63)
    disable_eee: bool = True
    os_ptp_tuning_enabled: bool = False
    disable_wifi_bt_overlays: bool = False

    @field_validator("interface")
    @classmethod
    def _validate_iface(cls, v: str) -> str:
        v = v.strip() or "eth0"
        if not re.fullmatch(r"[A-Za-z0-9_.\-]{1,32}", v):
            raise ValueError("Invalid network interface name")
        return v


class DBAConfig(BaseModel):
    """Double Bass Array (DBA) Master/Slave topology, room acoustics, and DSP settings."""

    enabled: bool = False
    # Master only: send the audio to the rear DBA slave (a DSP profile can switch it off; the
    # slave then idles). Off also lets the Master run at the source rate, not the AES67 rate.
    rear_output_enabled: bool = True
    # The mute button on Network & DBA: the rear node keeps running and plays silence.
    rear_muted: bool = False
    # Pairing metadata
    paired_slave_ip: str = ""
    paired_slave_hostname: str = ""
    paired_slave_uuid: str = ""
    paired_master_ip: str = ""
    paired_master_uuid: str = ""
    ptp_gm_id: str = ""
    # AES67 multicast transport between Master and Rear DBA Slave
    aes67_multicast_group: str = "239.69.10.1"
    aes67_port: int = Field(default=5004, ge=1024, le=65535)
    aes67_sample_rate: int = Field(default=96000, ge=44100, le=192000)
    aes67_encoding: Literal["L16", "L24"] = "L24"
    aes67_ptime_ms: float = Field(default=1.0, ge=0.25, le=4.0)
    aes67_link_offset_ms: float = Field(default=3.0, ge=0.5, le=50.0)
    # Physical room dimensions & rear array geometry
    room_length_m: float = Field(default=6.0, ge=1.0, le=30.0)
    room_width_m: float = Field(default=4.5, ge=1.0, le=30.0)
    room_height_m: float = Field(default=2.4, ge=1.5, le=10.0)
    rear_sub_count: Literal[1, 2, 4] = 1
    stereo_dba: bool = False
    asymmetric_rear_sub: bool = False
    # Rear DBA DSP parameters
    rear_delay_ms: float = Field(default=14.49, ge=0.0, le=600.0)
    front_extra_latency_ms: float = Field(default=0.0, ge=0.0, le=500.0)
    rear_dac_latency_ms: float = Field(default=0.5, ge=0.0, le=50.0)
    polarity_inverted: bool = True
    absorption_trim_db: float = Field(default=-3.0, ge=-30.0, le=6.0)
    lowpass_hz: float = Field(default=80.0, ge=30.0, le=200.0)
    lowpass_slope: Literal[12, 24, 48] = 24
    subsonic_hpf_enabled: bool = True
    subsonic_hpf_hz: float = Field(default=22.0, ge=10.0, le=40.0)
    follow_master_volume: bool = True
    # Holds back rear peaks above this level (dBFS), for an amplifier that clips before the DAC does.
    rear_limiter_enabled: bool = False
    rear_limiter_db: float = Field(default=-2.5, ge=-20.0, le=0.0)
    peq_bands: list[EQBand] = Field(default_factory=list)
    rew_left_filename: str = ""
    rew_right_filename: str = ""
    rew_rear_filename: str = ""


class EQBand(BaseModel):
    channel: Literal["both", "left", "right"] = "both"
    type: Literal["Peaking", "LowShelf", "HighShelf", "Lowpass", "Highpass"] = "Peaking"
    freq: float = Field(default=1000.0, ge=10.0, le=24000.0)
    gain: float = Field(default=0.0, ge=-24.0, le=12.0)
    q: float = Field(default=1.0, ge=0.1, le=25.0)
    enabled: bool = True
    # A cut for this room, not something the speaker needs. Subwoofer Tuning makes and replaces these,
    # and a DSP profile may have its own (SubTuning). Only a cut can be one: a boost always stays shared.
    room_cut: bool = False

    @model_validator(mode="after")
    def _only_cuts(self) -> EQBand:
        if self.room_cut and (self.type != "Peaking" or self.gain > 0):
            self.room_cut = False
        return self


class EQPreset(BaseModel):
    id: str
    name: str
    source_type: Literal["manual", "rew_filters", "rew_measurement_auto", "rephase_fir"] = "manual"
    target_curve: Literal["harman", "flat"] = "harman"
    bands: list[EQBand] = Field(default_factory=list)
    left_delay_ms: float = Field(default=0.0, ge=0.0, le=100.0)
    right_delay_ms: float = Field(default=0.0, ge=0.0, le=100.0)
    left_impulse_path: str | None = None
    right_impulse_path: str | None = None
    # Original file names the impulses were imported from (the stored copy is renamed).
    left_impulse_source: str | None = None
    right_impulse_source: str | None = None
    impulse_sample_rate: int | None = None
    impulse_taps: int | None = None
    impulse_peak_gain_db: float = 0.0
    measurement_freqs: list[float] = Field(default_factory=list)
    measurement_spl: list[float] = Field(default_factory=list)


class RoomEQConfig(BaseModel):
    enabled: bool = False
    active_preset_id: str | None = None
    presets: list[EQPreset] = Field(default_factory=list)

    def get_active_preset(self) -> EQPreset | None:
        if not self.enabled or not self.active_preset_id:
            return None
        for p in self.presets:
            if p.id == self.active_preset_id:
                return p
        return None

    def has_active_processing(self) -> bool:
        preset = self.get_active_preset()
        if preset is None:
            return False
        has_bands = any(
            b.enabled and (b.type in ("Lowpass", "Highpass") or abs(b.gain) > 1e-4)
            for b in preset.bands
        )
        has_delay = preset.left_delay_ms > 0.0 or preset.right_delay_ms > 0.0
        has_fir = bool(preset.left_impulse_path or preset.right_impulse_path)
        return has_bands or has_delay or has_fir


class AvrConfig(BaseModel):
    """Read-only AVR calibration helper config (never writes to the receiver)."""

    brand: Literal["yamaha", "denon_marantz"] = "yamaha"
    ip: str = ""
    pattern: Literal["Pattern_1", "Pattern_2"] = "Pattern_2"
    baseline: dict | None = None
    last_read: dict | None = None


class ClusterProfileLink(BaseModel):
    """Maps a Leader profile change to a Follower profile switch."""

    leader_profile_id: str
    follower_uuid: str = "*"  # "*" = all followers, or a specific follower node UUID
    follower_profile_id: str


class ClusterFollowerRecord(BaseModel):
    """Persisted metadata for a discovered follower so offline units stay visible until deleted."""

    uuid: str
    name: str = ""
    ip: str = ""
    port: int = 8000
    app_version: str = ""
    git_tag: str = ""
    available_profiles: list[dict[str, str]] = Field(default_factory=list)
    active_profile_id: str = ""
    status: Literal["online", "offline"] = "offline"
    last_seen: float = 0.0
    # The follower's audio output (empty from a follower too old to report it).
    output_name: str = ""
    output_device: str = ""
    output_status: Literal["", "ready", "error"] = ""
    output_detail: str = ""


class ClusterConfig(BaseModel):
    """Multi-unit LAN Leader / Follower role, naming, discovery, and profile linkage."""

    role: Literal["standalone", "leader", "follower"] = "standalone"
    unit_name: str = ""
    port: int = Field(default=8000, ge=1, le=65535)
    profile_links: list[ClusterProfileLink] = Field(default_factory=list)
    known_followers: list[ClusterFollowerRecord] = Field(default_factory=list)


class HomeAssistantConfig(BaseModel):
    """Home Assistant REST API push integration."""

    enabled: bool = False
    url: str = ""
    token: str = ""
    entity_prefix: str = "hydrasound"
    push_interval_s: int = Field(default=10, ge=2, le=300)
    verify_ssl: bool = True


CONFIG_VERSION = 2
# Classic (v1) top-level sections that now live on Bus 1 / the shared preset library.
LEGACY_BUS_KEYS = ("audio", "volume", "eq")
_SECTION_ORDER = (
    "audio",
    "volume",
    "eq",
    "ir",
    "network",
    "renderers",
    "system",
    "ptp",
    "dba",
    "home_assistant",
)


BusTransport = Literal["local", "aes67"]
MULTICHANNEL_MAX_BUSES = 6  # AES67 buses use loopback substreams 2..7 (snd-aloop has 8)
MULTICHANNEL_RATES = (44100, 48000, 88200, 96000, 176400, 192000)


def _check_ipv4_multicast(v: str, what: str) -> str:
    v = v.strip()
    if not v:
        return v
    try:
        addr = ipaddress.IPv4Address(v)
    except ValueError as exc:
        raise ValueError(f"{what} must be a valid IPv4 address") from exc
    if not addr.is_multicast:
        raise ValueError(f"{what} must be a multicast address (224.0.0.0/4)")
    return v


CrossoverRole = Literal["none", "tweeter", "midrange", "woofer", "subwoofer"]
# A tweeter's high-pass must be at least this high to count as protection (lower is close to
# full range for a tweeter).
TWEETER_MIN_HPF_HZ = 500.0


class CrossoverFilter(BaseModel):
    """One crossover slope, generated as a CamillaDSP BiquadCombo filter."""

    enabled: bool = False
    kind: Literal["LinkwitzRiley", "Butterworth"] = "LinkwitzRiley"
    # Butterworth 1-8; Linkwitz-Riley even orders only (2, 4, 6, 8).
    order: int = Field(default=4, ge=1, le=8)
    freq: float = Field(default=2000.0, ge=10.0, le=20000.0)

    @model_validator(mode="after")
    def _lr_even(self) -> CrossoverFilter:
        if self.kind == "LinkwitzRiley" and self.order % 2:
            raise ValueError("Linkwitz-Riley crossovers have even orders only (2, 4, 6, 8)")
        return self


# What counts as the low cut a speaker must not play without: at least this high and this steep
# (the HSU TN1220HO's Bass Optimizer: 15 Hz, 18 dB/oct).
LOW_CUT_MIN_HZ = 15.0
LOW_CUT_MIN_ORDER = 3
# A speaker EQ boost of at least this much below this frequency needs the low cut.
DEEP_BOOST_DB = 3.0
DEEP_BOOST_BELOW_HZ = 40.0


def _default_low_cut() -> CrossoverFilter:
    return CrossoverFilter(kind="Butterworth", order=3, freq=LOW_CUT_MIN_HZ)


class SpeakerEQ(BaseModel):
    """What the speaker on an output needs, whatever the room sounds like.

    Kept apart from Room EQ on purpose: switching Room EQ off, changing its preset or switching a
    DSP profile never touches these.
    """

    enabled: bool = False
    low_cut: CrossoverFilter = Field(default_factory=_default_low_cut)
    bands: list[EQBand] = Field(default_factory=list, max_length=10)
    left_delay_ms: float = Field(default=0.0, ge=0.0, le=100.0)
    right_delay_ms: float = Field(default=0.0, ge=0.0, le=100.0)
    # A passive sub: stay silent unless the low cut is on (also when this speaker EQ is off).
    require_low_cut: bool = False


class OutputBusConfig(BaseModel):
    """One output bus: its device, volume settings and Room EQ selection.

    Names follow docs/Hydra Sound Multichannel Enhancement Architecture.md. Without
    multichannel there is exactly one active bus, ``bus1`` ("Main"). With multichannel on
    (``HydraConfig.multichannel``) up to six buses are used; ``bus1``'s device and volume
    settings then act as the master settings (resampling, headroom, master volume) and the
    per-bus fields below choose where the bus goes and how it is trimmed. The DSP chain is
    derived from these settings (see ``app.audio.bus`` / ``app.audio.multichannel``).
    """

    id: str = "bus1"
    name: str = Field(default="Main", min_length=1, max_length=40)
    device: AudioOutputConfig = Field(default_factory=AudioOutputConfig)
    volume: VolumeConfig = Field(default_factory=VolumeConfig)
    eq_enabled: bool = False
    # References an entry in HydraConfig.eq_presets (the shared library).
    eq_preset_id: str | None = None
    # ---- multichannel only (ignored while HydraConfig.multichannel.enabled is false)
    # "local": a channel pair on the multichannel device; "aes67": a stereo AES67 stream to a
    # remote Hydra node, which plays it (and may run its own processing, like the DBA slave).
    transport: BusTransport = "local"
    # First channel of the pair on the multichannel device (0, 2, 4, ...).
    channel_offset: int = Field(default=0, ge=0, le=62)
    trim_db: float = Field(default=0.0, ge=-40.0, le=0.0)
    delay_ms: float = Field(default=0.0, ge=0.0, le=500.0)
    polarity_inverted: bool = False
    muted: bool = False
    aes67_multicast_group: str = ""
    aes67_port: int = Field(default=5004, ge=1024, le=65535)
    aes67_stream_name: str = Field(default="", max_length=40)
    # Active crossover: which driver this bus feeds. A bus with a role is muted by default and
    # plays only once it is unmuted and has its crossover filter (a tweeter: a high-pass at or
    # above TWEETER_MIN_HPF_HZ). See app.audio.multichannel.crossover_safety.
    crossover_role: CrossoverRole = "none"
    xo_highpass: CrossoverFilter = Field(default_factory=CrossoverFilter)
    xo_lowpass: CrossoverFilter = Field(default_factory=CrossoverFilter)
    # Optional physical series protection capacitor (uF) and nominal driver impedance (ohms)
    # for tweeter/midrange crossover interaction calculations. Does NOT bypass TWEETER_MIN_HPF_HZ.
    safety_cap_uf: float = Field(default=0.0, ge=0.0, le=2000.0)
    driver_impedance_ohms: float = Field(default=4.0, ge=1.0, le=32.0)
    # ---- the speaker on this output (also used with multichannel off, on bus1)
    # Play (left + right) / 2 on both channels of the pair.
    mono: bool = False
    speaker_eq: SpeakerEQ = Field(default_factory=SpeakerEQ)
    # Subwoofer outputs only: while the line input brings an LFE channel, play that instead of the
    # bass of left and right, with a low-pass of its own instead of the crossover's.
    lfe: bool = False
    lfe_lowpass_hz: float = Field(default=120.0, ge=40.0, le=200.0)  # Linkwitz-Riley 24 dB/oct

    @field_validator("aes67_multicast_group")
    @classmethod
    def _check_bus_group(cls, v: str) -> str:
        return _check_ipv4_multicast(v, "AES67 multicast group")

    @field_validator("channel_offset")
    @classmethod
    def _even_offset(cls, v: int) -> int:
        if v % 2:
            raise ValueError("the first channel of a stereo pair must be even (0, 2, 4, ...)")
        return v


MultichannelInput = Literal["input_a", "input_b"]
ClockSource = Literal["follow_active", "input_a", "input_b"]


class MultichannelConfig(BaseModel):
    """2 stereo inputs / up to 6 stereo output buses (off by default: 1 in / 1 out).

    Input A is the streaming sources (Spotify, Qobuz, AirPlay, ...); Input B is the
    Line / S/PDIF / USB / Dante input. One input plays at a time (the normal stream lock);
    ``matrix`` says which buses each input feeds.
    """

    enabled: bool = False
    # The multichannel interface, e.g. "hw:CARD=DigifaceUSB,DEV=0" (RME Digiface USB in
    # class-compliant mode). Local buses are channel pairs on it.
    device_id: str = ""
    device_name: str = ""
    # Which box that is: card numbers can change at every start (filled in by Hydra).
    alsa_card_id: str = ""
    usb_serial: str = ""
    # Channels the device is opened with. On the RME Digiface this depends on the rate
    # (ADAT carries 8 channels per port at 44.1/48 kHz, 4 at 88.2/96 kHz).
    device_channels: int = Field(default=8, ge=2, le=64)
    # CamillaDSP sample format names (S24_3_LE = packed 3 bytes, S24_4_LE = 24 bits in 4 bytes).
    output_format: Literal["S16_LE", "S24_3_LE", "S24_4_LE", "S32_LE"] = "S32_LE"
    # follow_active: the outputs run at the playing input's rate. input_a / input_b: the
    # outputs always run at that input's rate and the other input is resampled to it
    # (keeps an interface like the Digiface from switching rate and channel count).
    clock_source: ClockSource = "follow_active"
    # Fixed rate used for the streaming sources when clock_source is input_a. Input B's rate
    # is renderers.usb_input.sample_rate.
    input_a_rate: int = 96000
    matrix: dict[str, list[str]] = Field(default_factory=lambda: {"input_a": ["bus1"], "input_b": ["bus1"]})
    aes67_encoding: Literal["L16", "L24"] = "L24"
    aes67_ptime_ms: float = Field(default=1.0, ge=0.25, le=4.0)

    @field_validator("input_a_rate")
    @classmethod
    def _check_rate(cls, v: int) -> int:
        if v not in MULTICHANNEL_RATES:
            raise ValueError(f"rate must be one of {', '.join(str(r) for r in MULTICHANNEL_RATES)}")
        return v

    @field_validator("matrix")
    @classmethod
    def _check_matrix(cls, v: dict[str, list[str]]) -> dict[str, list[str]]:
        bad = [k for k in v if k not in ("input_a", "input_b")]
        if bad:
            raise ValueError(f"unknown input(s) in matrix: {', '.join(bad)}")
        out = {"input_a": [], "input_b": []}
        for k, ids in v.items():
            out[k] = list(dict.fromkeys(ids))  # keep order, drop repeats
        return out


class RoomEQView:
    """Classic ``cfg.eq`` adapter: Bus 1's EQ selection plus the shared preset library.

    Reads and writes go straight through to the v2 storage, so the ~70 classic call
    sites (``cfg.eq.enabled = ...``, ``cfg.eq.presets.append(...)``) keep working.
    Anything that needs a real model gets ``snapshot()`` (a RoomEQConfig).
    """

    __slots__ = ("_cfg",)

    def __init__(self, cfg: HydraConfig) -> None:
        self._cfg = cfg

    @property
    def enabled(self) -> bool:
        return self._cfg.outputs[0].eq_enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._cfg.outputs[0].eq_enabled = bool(value)

    @property
    def active_preset_id(self) -> str | None:
        return self._cfg.outputs[0].eq_preset_id

    @active_preset_id.setter
    def active_preset_id(self, value: str | None) -> None:
        self._cfg.outputs[0].eq_preset_id = value

    @property
    def presets(self) -> list[EQPreset]:
        return self._cfg.eq_presets

    @presets.setter
    def presets(self, value: list[EQPreset]) -> None:
        self._cfg.eq_presets = list(value)

    def snapshot(self) -> RoomEQConfig:
        return RoomEQConfig.model_construct(
            enabled=self.enabled,
            active_preset_id=self.active_preset_id,
            presets=list(self.presets),
        )

    def get_active_preset(self) -> EQPreset | None:
        return self.snapshot().get_active_preset()

    def has_active_processing(self) -> bool:
        return self.snapshot().has_active_processing()

    def model_dump(self, **kwargs) -> dict:
        return self.snapshot().model_dump(**kwargs)

    def model_dump_json(self, **kwargs) -> str:
        return self.snapshot().model_dump_json(**kwargs)

    def model_copy(self, *, update: dict | None = None, deep: bool = False) -> RoomEQConfig:
        return self.snapshot().model_copy(update=update, deep=deep)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, RoomEQView):
            other = other.snapshot()
        if isinstance(other, RoomEQConfig):
            return self.model_dump() == other.model_dump()
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return f"RoomEQView({self.snapshot()!r})"


def _eq_parts(eq: object) -> dict:
    """Read a classic eq section given as a dict, RoomEQConfig or RoomEQView."""
    if eq is None:
        return {}
    if isinstance(eq, dict):
        return eq
    return {
        "enabled": getattr(eq, "enabled", False),
        "active_preset_id": getattr(eq, "active_preset_id", None),
        "presets": list(getattr(eq, "presets", [])),
    }


def migrate_config_dict(data: object) -> object:
    """Bring a raw config (v1 or v2) into the v2 shape. Pure; does not touch disk.

    v1 → v2: ``audio`` → ``outputs[0].device``, ``volume`` → ``outputs[0].volume``,
    ``eq.enabled``/``eq.active_preset_id`` → ``outputs[0].eq_enabled``/``eq_preset_id``,
    ``eq.presets`` → ``eq_presets``. Every other section is unchanged.
    v2 files also carry the classic keys as a downgrade mirror; ``outputs`` wins and
    the mirror is dropped on load.
    """
    if not isinstance(data, dict):
        return data
    data = dict(data)
    system = data.get("system")
    if isinstance(system, dict) and "ui_preference_chosen" not in system:
        # Stage B (v6): the new interface becomes the default for boxes that never chose.
        data["system"] = {**system, "ui_preference": "new"}
    version = data.get("config_version")
    if "outputs" in data or (isinstance(version, int) and version >= 2):
        for key in LEGACY_BUS_KEYS:
            data.pop(key, None)
        data.setdefault("config_version", CONFIG_VERSION)
        return data
    audio = data.pop("audio", None)
    volume = data.pop("volume", None)
    eq = _eq_parts(data.pop("eq", None))
    bus: dict = {"id": "bus1", "name": "Main"}
    if audio is not None:
        bus["device"] = audio
    if volume is not None:
        bus["volume"] = volume
    bus["eq_enabled"] = eq.get("enabled", False)
    bus["eq_preset_id"] = eq.get("active_preset_id")
    data["outputs"] = [bus]
    data["eq_presets"] = eq.get("presets", [])
    data["config_version"] = CONFIG_VERSION
    return data


def is_legacy_config_dict(data: object) -> bool:
    return isinstance(data, dict) and "outputs" not in data and not (
        isinstance(data.get("config_version"), int) and data["config_version"] >= 2
    )


PROFILE_INPUTS = ("analog", "spdif")


class DspProfileBus(BaseModel):
    """What a DSP profile remembers for one output bus (never its crossover or destination)."""

    eq_enabled: bool = False
    eq_preset_id: str | None = None
    trim_db: float = Field(default=0.0, ge=-40.0, le=0.0)
    delay_ms: float = Field(default=0.0, ge=0.0, le=500.0)
    muted: bool = False


class SubTuning(BaseModel):
    """How one subwoofer output is fitted to the room: all that a profile may have of its own.

    The low cut, boosts, crossover and protection are not here, so no profile can change them.
    """

    polarity_inverted: bool = False
    left_delay_ms: float = Field(default=0.0, ge=0.0, le=100.0)
    right_delay_ms: float = Field(default=0.0, ge=0.0, le=100.0)
    cuts: list[EQBand] = Field(default_factory=list, max_length=10)

    @field_validator("cuts")
    @classmethod
    def _cuts_only(cls, v: list[EQBand]) -> list[EQBand]:
        return [b.model_copy(update={"room_cut": True}) for b in v if b.type == "Peaking" and b.gain <= 0]


class DspProfileRear(BaseModel):
    """The DBA rear subwoofer's DSP for one profile (run on the Slave; pushed on a switch).

    Music can keep the DBA settings (inverted, absorption trim, modal PEQ) and Home Theater use
    the same sub as a plain subwoofer (normal polarity, its own delay and PEQ).
    """

    rear_delay_ms: float = Field(default=14.49, ge=0.0, le=600.0)
    front_extra_latency_ms: float = Field(default=0.0, ge=0.0, le=500.0)
    absorption_trim_db: float = Field(default=-3.0, ge=-30.0, le=6.0)
    polarity_inverted: bool = True
    lowpass_hz: float = Field(default=80.0, ge=30.0, le=200.0)
    lowpass_slope: Literal[12, 24, 48] = 24
    subsonic_hpf_enabled: bool = True
    subsonic_hpf_hz: float = Field(default=22.0, ge=10.0, le=40.0)
    peq_bands: list[EQBand] = Field(default_factory=list)


DBA_REAR_PROFILE_FIELDS = tuple(DspProfileRear.model_fields)


class MimoFilter(BaseModel):
    """What one subwoofer plays: a FIR filter from left plus one from right."""

    output: str = Field(max_length=16)  # bus id, or "rear"
    side: Literal["left", "right", "both"]
    left_path: str
    right_path: str
    # The strongest signal behind the filters, speaker EQ and level of this sub (dB above full scale).
    peak_db: float = Field(default=0.0, ge=-120.0, le=40.0)


class MimoConfig(BaseModel):
    """MIMO-EQ for streamed music (app.audio.mimo_play plays it, app.measure.mimo finds it)."""

    enabled: bool = False
    filters: list[MimoFilter] = Field(default_factory=list, max_length=16)
    lead_ms: float = Field(default=0.0, ge=0.0, le=100.0)  # how much later everything else plays
    # Room EQ while the filters play: output id -> "off" or a preset's id. An output that is not named
    # keeps its own. Whenever the normal tuning plays, so does the normal Room EQ.
    room_eq: dict[str, str] = Field(default_factory=dict, max_length=16)
    sample_rate: int = 96000
    sound_id: str = ""  # the settings the filters were made for
    made_at: str = ""


class EquipmentMonitorConfig(BaseModel):
    """Watch a Scarlett 16i16 that works on its own next to this box (app.audio.equipment)."""

    enabled: bool = False
    auto_restore: bool = True
    interval_s: int = Field(default=60, ge=10, le=3600)
    # The Master's output rate: what ADAT carries depends on it, so the unit is kept at the same one.
    sample_rate: Literal[44100, 48000, 88200, 96000] = 96000
    # Input gains and output levels the user pressed "Remember" for: ALSA control -> value.
    levels: dict[str, str] = Field(default_factory=dict, max_length=32)


class InterfaceWatchConfig(BaseModel):
    """Keep the settings of the interface this box plays through right (app.audio.interface_watch).
    Only with Multichannel on: then a wrong connection can send bass to a tweeter."""

    auto_restore: bool = True
    interval_s: int = Field(default=60, ge=10, le=3600)
    levels: dict[str, str] = Field(default_factory=dict, max_length=32)  # as above


class OutputCheckConfig(BaseModel):
    """The output checker (app.output). It always reports. ``stop_unsafe``: also refuse what it finds unsafe.

    scripts/camilla_cdsp_config.sh and app/output/stamp.py look for this name in the settings file."""

    stop_unsafe: bool = False


class DspProfile(BaseModel):
    """A named set of DSP settings (Music, Home Theater, ...); see app.audio.profiles.

    ``captured`` is False until the profile has been active once: an uncaptured profile only
    applies its latency / resampling / DBA fields and leaves the per-bus settings as they are.
    """

    id: str = Field(min_length=1, max_length=32, pattern=r"^[a-z0-9_]+$")
    name: str = Field(min_length=1, max_length=40)
    latency_mode: LatencyMode = "standard"
    resample_enabled: bool | None = None  # None: leave as is
    resample_rate: int | None = None
    dba_rear_enabled: bool = True
    captured: bool = False
    buses: dict[str, DspProfileBus] = Field(default_factory=dict)
    # While the line input plays in this profile, the volume stays here (percent): the calibrated
    # movie level. None: the volume is the user's, as usual.
    fixed_volume: int | None = Field(default=None, ge=0, le=100)
    matrix: dict[str, list[str]] | None = None  # multichannel routing (input -> buses)
    dba_rear: DspProfileRear | None = None  # DBA rear sub DSP (Master with DBA only)
    # Subwoofer outputs: own polarity, left/right delays and room cuts, kept in ``subs`` while another
    # profile is active. False: the ones all other profiles share.
    own_subs: bool = False
    subs: dict[str, SubTuning] = Field(default_factory=dict)


def _default_profiles() -> list[DspProfile]:
    return [
        DspProfile(id="music", name="Music", latency_mode="standard"),
        DspProfile(id="home_theater", name="Home Theater", latency_mode="low", resample_enabled=False),
    ]


class ProfilesConfig(BaseModel):
    """DSP profiles and when they switch (off by default: settings behave as before)."""

    enabled: bool = False
    active_id: str = "music"
    # Used whenever no line input is selected (streaming sources) and after an input is released.
    default_id: str = "music"
    # Which profile a selected line input loads ("analog" / "spdif" -> profile id).
    input_map: dict[str, str] = Field(default_factory=lambda: {"analog": "home_theater", "spdif": "home_theater"})
    profiles: list[DspProfile] = Field(default_factory=_default_profiles)
    # Set only while a fixed volume is in force: the user's own volume, to come back to.
    own_volume: int | None = Field(default=None, ge=0, le=100)
    # The shared subwoofer settings, kept here while a profile with its own is active.
    shared_subs: dict[str, SubTuning] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_refs(self) -> ProfilesConfig:
        ids = [p.id for p in self.profiles]
        if not ids:
            raise ValueError("at least one DSP profile is needed")
        if len(set(ids)) != len(ids):
            raise ValueError("DSP profile ids must be unique")
        if len(ids) > 8:
            raise ValueError("at most 8 DSP profiles")
        for ref in (self.active_id, self.default_id, *self.input_map.values()):
            if ref not in ids:
                raise ValueError(f"unknown DSP profile '{ref}'")
        bad = set(self.input_map) - set(PROFILE_INPUTS)
        if bad:
            raise ValueError(f"unknown input(s) in the profile map: {', '.join(sorted(bad))}")
        return self

    def get(self, pid: str) -> DspProfile | None:
        return next((p for p in self.profiles if p.id == pid), None)


class HydraConfig(BaseModel):
    config_version: int = CONFIG_VERSION
    # Bus 1 ("Main") always; up to six buses with multichannel (see MultichannelConfig).
    outputs: list[OutputBusConfig] = Field(default_factory=lambda: [OutputBusConfig()])
    multichannel: MultichannelConfig = Field(default_factory=MultichannelConfig)
    equipment_monitor: EquipmentMonitorConfig = Field(default_factory=EquipmentMonitorConfig)
    interface_watch: InterfaceWatchConfig = Field(default_factory=InterfaceWatchConfig)
    output_check: OutputCheckConfig = Field(default_factory=OutputCheckConfig)
    # Shared Room EQ / FIR preset library; a bus references one by id.
    eq_presets: list[EQPreset] = Field(default_factory=list)
    ir: IRConfig = Field(default_factory=IRConfig)
    network: NetworkConfig = Field(default_factory=NetworkConfig)
    renderers: RenderersConfig = Field(default_factory=RenderersConfig)
    system: SystemConfig = Field(default_factory=SystemConfig)
    ptp: PTPConfig = Field(default_factory=PTPConfig)
    # DBA settings keep their storage; Bus 1's DBA role is derived from node_role.
    dba: DBAConfig = Field(default_factory=DBAConfig)
    cluster: ClusterConfig = Field(default_factory=ClusterConfig)
    avr: AvrConfig = Field(default_factory=AvrConfig)
    home_assistant: HomeAssistantConfig = Field(default_factory=HomeAssistantConfig)
    profiles: ProfilesConfig = Field(default_factory=ProfilesConfig)
    mimo: MimoConfig = Field(default_factory=MimoConfig)

    @model_validator(mode="before")
    @classmethod
    def _migrate(cls, data: object) -> object:
        return migrate_config_dict(data)

    @field_validator("outputs")
    @classmethod
    def _bus_ids(cls, value: list[OutputBusConfig]) -> list[OutputBusConfig]:
        if not 1 <= len(value) <= MULTICHANNEL_MAX_BUSES:
            raise ValueError(f"between 1 and {MULTICHANNEL_MAX_BUSES} output buses are supported")
        if value[0].id != "bus1":
            raise ValueError("the first output bus id must be 'bus1'")
        ids = [b.id for b in value]
        allowed = {f"bus{i}" for i in range(1, MULTICHANNEL_MAX_BUSES + 1)}
        if len(set(ids)) != len(ids) or not set(ids) <= allowed:
            raise ValueError(f"bus ids must be unique and one of bus1..bus{MULTICHANNEL_MAX_BUSES}")
        return value

    @model_validator(mode="after")
    def _enforce_install_profile(self) -> HydraConfig:
        apply_profile_to_config(self)
        return self

    # ------------------------------------------------- classic adapters (Bus 1)

    @property
    def bus1(self) -> OutputBusConfig:
        return self.outputs[0]

    @property
    def audio(self) -> AudioOutputConfig:
        return self.outputs[0].device

    @audio.setter
    def audio(self, value: AudioOutputConfig) -> None:
        self.outputs[0].device = AudioOutputConfig.model_validate(value)

    @property
    def volume(self) -> VolumeConfig:
        return self.outputs[0].volume

    @volume.setter
    def volume(self, value: VolumeConfig) -> None:
        self.outputs[0].volume = VolumeConfig.model_validate(value)

    @property
    def eq(self) -> RoomEQView:
        return RoomEQView(self)

    @eq.setter
    def eq(self, value: RoomEQConfig | RoomEQView | dict) -> None:
        parts = _eq_parts(value)
        validated = RoomEQConfig.model_validate(parts)
        self.outputs[0].eq_enabled = validated.enabled
        self.outputs[0].eq_preset_id = validated.active_preset_id
        self.eq_presets = list(validated.presets)

    # ------------------------------------------------- serialisation

    def legacy_dict(self, **kwargs) -> dict:
        """The classic (v1) shape, for GET /api/config and the classic UI."""
        data = self.model_dump(**kwargs)
        sections = {
            "audio": self.audio.model_dump(**kwargs),
            "volume": self.volume.model_dump(**kwargs),
            "eq": self.eq.model_dump(**kwargs),
        }
        return {key: sections[key] if key in sections else data[key] for key in _SECTION_ORDER}

    def storage_dict(self) -> dict:
        """What is written to config.json: v2, plus the classic sections as a mirror
        so a rollback to a pre-v2 release keeps the sound settings. Ignored on load."""
        data = self.model_dump(mode="json")
        legacy = self.legacy_dict(mode="json")
        for key in LEGACY_BUS_KEYS:
            data[key] = legacy[key]
        return data

    def storage_json(self) -> str:
        return json.dumps(self.storage_dict(), indent=2)


def _dba_snapshot(cfg: HydraConfig) -> dict:
    """The DBA values whose changes are worth a log line (who changed what, and when it hit the disk)."""
    d = cfg.dba
    return {
        "rear_delay_ms": d.rear_delay_ms,
        "front_extra_latency_ms": d.front_extra_latency_ms,
        "trim_db": d.absorption_trim_db,
        "polarity_inverted": d.polarity_inverted,
        "lowpass_hz": d.lowpass_hz,
        "subsonic_hpf": d.subsonic_hpf_enabled,
        "room_length_m": d.room_length_m,
        "peq": [(b.type, b.freq, b.gain, b.q) for b in d.peq_bands if b.enabled],
    }


class ConfigStore:
    """Thread-safe JSON-backed configuration store."""

    def __init__(self, path: Path | None = None) -> None:
        default_path = Path(
            os.environ.get("HYDRA_CONFIG_PATH", "/etc/hydrasound/config.json")
        )
        if not default_path.parent.exists() and not os.environ.get("HYDRA_CONFIG_PATH"):
            default_path = Path(__file__).resolve().parents[2] / "data" / "config.json"
        self.path = path or default_path
        self.load_problem = ""  # shown in the web interface
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._config = self._load()
        self._saved_node_role = self._config.system.node_role
        self._saved_dba = _dba_snapshot(self._config)

    def _load(self) -> HydraConfig:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                cfg = HydraConfig.model_validate(raw)
                if is_legacy_config_dict(raw):
                    self._migrate_file_to_v2(cfg)
                self._keep_good_copy(cfg)
                return cfg
            except Exception as exc:
                logging.getLogger(__name__).error(
                    "Failed to parse %s (%s).",
                    self.path,
                    exc,
                )
                try:
                    corrupt_path = self.path.with_name(f"{self.path.name}.invalid")
                    corrupt_path.write_text(
                        self.path.read_text(encoding="utf-8"),
                        encoding="utf-8",
                    )
                except Exception:
                    pass
                return self._load_good_copy()
        cfg = HydraConfig()
        self._saved_node_role = cfg.system.node_role
        self.save(cfg)
        return cfg

    def _good_copy(self) -> Path:
        return self.path.with_name(f"{self.path.name}.good")

    def _keep_good_copy(self, cfg: HydraConfig) -> None:
        """The settings this start came up with, for when the file is damaged later."""
        try:
            tmp = self.path.with_name(f".{self.path.name}.good.tmp")
            tmp.write_text(cfg.storage_json(), encoding="utf-8")
            os.replace(tmp, self._good_copy())
        except OSError as exc:
            logging.getLogger(__name__).warning("No copy of the settings could be kept: %s", exc)

    def _load_good_copy(self) -> HydraConfig:
        """After a damaged settings file: the copy from the last good start, or a quiet fresh start."""
        log = logging.getLogger(__name__)
        try:
            cfg = HydraConfig.model_validate(json.loads(self._good_copy().read_text(encoding="utf-8")))
            self.load_problem = "The settings file was damaged. The settings from the last start are used; later changes are lost."
        except Exception:
            cfg = HydraConfig()
            # Volume control on, at a moderate level: an output without speaker protection (HDMI)
            # would otherwise play at full level.
            cfg.volume.mode = "software"
            self.load_problem = "The settings file was damaged and could not be recovered. Hydra Sound started with its default settings: set up the outputs again, or restore a backup."
        log.error("%s The damaged file is kept as %s.invalid.", self.load_problem, self.path.name)
        self._saved_node_role = cfg.system.node_role
        self.save(cfg)
        return cfg

    def _migrate_file_to_v2(self, cfg: HydraConfig) -> None:
        """Keep a one-time copy of the v1 file, then rewrite it in the v2 shape."""
        log = logging.getLogger(__name__)
        backup = self.path.with_name(f"{self.path.name}.v1.bak")
        try:
            if not backup.exists():
                backup.write_text(self.path.read_text(encoding="utf-8"), encoding="utf-8")
            self._write(cfg)
            log.info("Migrated %s to config_version %d (v1 copy: %s).", self.path, CONFIG_VERSION, backup)
        except Exception as exc:
            log.warning("Config migration to v%d not written (%s); will retry on next save.", CONFIG_VERSION, exc)

    def _write(self, config: HydraConfig) -> None:
        tmp_path = self.path.with_name(f".{self.path.name}.tmp")
        tmp_path.write_text(config.storage_json(), encoding="utf-8")
        os.replace(tmp_path, self.path)

    def get(self) -> HydraConfig:
        return self._config

    def undo_eq(self) -> None:
        """Back to the Room EQ that was saved last, after a change that was refused."""
        saved = HydraConfig.model_validate(json.loads(self.path.read_text(encoding="utf-8")))
        self._config.eq = saved.eq

    def save(self, config: HydraConfig) -> HydraConfig:
        prev_role = getattr(self, "_saved_node_role", config.system.node_role)
        new_role = config.system.node_role
        if new_role != prev_role:
            frame = inspect.currentframe()
            caller = frame.f_back.f_code.co_name if frame and frame.f_back else "unknown"
            logging.getLogger(__name__).warning(
                "Node role transition: %s -> %s (caller=%s)",
                prev_role,
                new_role,
                caller,
            )
        self._saved_node_role = new_role
        new_dba = _dba_snapshot(config)
        old_dba = getattr(self, "_saved_dba", None)
        if old_dba is not None and new_dba != old_dba:
            changes = [f"{k} {old_dba.get(k)} -> {v}" for k, v in new_dba.items() if old_dba.get(k) != v]
            frame = inspect.currentframe()
            caller = "/".join(
                f.f_code.co_name for f in (frame.f_back, frame.f_back.f_back if frame and frame.f_back else None) if f
            ) if frame and frame.f_back else "unknown"
            logging.getLogger(__name__).info(
                "DBA config saved to disk (caller=%s, role=%s): %s", caller, new_role, "; ".join(changes)
            )
        self._saved_dba = new_dba
        try:
            import time as _time
            from collections import deque as _deque

            prev_dump = getattr(self, "_last_saved_dump", None)
            new_dump = config.model_dump()
            if prev_dump is not None:
                _secrets = ("token", "password", "secret", "key", "auth", "cookie", "credential")
                diffs: list[str] = []

                def _walk(a, b, prefix: str = "") -> None:
                    if len(diffs) >= 12 or a == b:
                        return
                    if isinstance(a, dict) and isinstance(b, dict):
                        for k in sorted(set(a) | set(b)):
                            if k == "last_seen":
                                continue
                            path = f"{prefix}.{k}" if prefix else str(k)
                            if any(s in k.lower() for s in _secrets):
                                if a.get(k) != b.get(k):
                                    diffs.append(f"{path}: <redacted>")
                            else:
                                _walk(a.get(k), b.get(k), path)
                    elif isinstance(a, list) and isinstance(b, list):
                        if len(a) != len(b):
                            diffs.append(f"{prefix}: len {len(a)}->{len(b)}")
                        else:
                            for i, (x, y) in enumerate(zip(a, b)):
                                _walk(x, y, f"{prefix}[{i}]")
                    else:
                        sa, sb = repr(a), repr(b)
                        if len(sa) > 40:
                            sa = sa[:37] + "..."
                        if len(sb) > 40:
                            sb = sb[:37] + "..."
                        diffs.append(f"{prefix}: {sa}->{sb}")

                _walk(prev_dump, new_dump)
                if diffs:
                    buf = getattr(self, "recent_diffs", None)
                    if buf is None:
                        buf = self.recent_diffs = _deque(maxlen=15)
                    buf.append(f"{_time.strftime('%Y-%m-%d %H:%M:%S')}  " + "; ".join(diffs))
            self._last_saved_dump = new_dump
        except Exception:
            pass
        from app.audio.profiles import hold_fixed_volume

        hold_fixed_volume(config)  # no settings write can move a fixed movie level
        self._config = config
        self._write(config)
        return self._config


def is_sub_receiver(cfg) -> bool:
    """This box is a low-delay AES67 subwoofer receiver (a DBA rear node or Master never is)."""
    rc = getattr(getattr(cfg, "renderers", None), "aes67", None)
    return bool(
        rc is not None
        and getattr(rc, "enabled", False)
        and getattr(rc, "sub_receiver", False)
        and getattr(getattr(cfg, "system", None), "node_role", "") == "standalone"
    )
