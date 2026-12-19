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
    flirc_key_input_select: str = "KEY_F10"
    flirc_key_input_release: str = "KEY_F11"
    flirc_key_input_toggle: str = "KEY_F12"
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
    logging_enabled: bool = False
    # Keep the systemd journal in RAM (Storage=volatile) to avoid SD writes during playback.
    volatile_journal: bool = True
    node_role: Literal["standalone", "master", "slave_dba"] = "standalone"
    install_profile: Literal["full", "dba_slave", "aes67_bridge"] = "full"
    node_uuid: str = ""
    disable_wifi_bt: bool = False
    zram_enabled: bool = False
    headless_gpu_mem: bool = False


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


class HomeAssistantConfig(BaseModel):
    """Home Assistant REST API push integration."""

    enabled: bool = False
    url: str = ""
    token: str = ""
    entity_prefix: str = "hydrasound"
    push_interval_s: int = Field(default=10, ge=2, le=300)
    verify_ssl: bool = True


class HydraConfig(BaseModel):
    audio: AudioOutputConfig = Field(default_factory=AudioOutputConfig)
    volume: VolumeConfig = Field(default_factory=VolumeConfig)
    eq: RoomEQConfig = Field(default_factory=RoomEQConfig)
    ir: IRConfig = Field(default_factory=IRConfig)
    network: NetworkConfig = Field(default_factory=NetworkConfig)
    renderers: RenderersConfig = Field(default_factory=RenderersConfig)
    system: SystemConfig = Field(default_factory=SystemConfig)
    ptp: PTPConfig = Field(default_factory=PTPConfig)
    dba: DBAConfig = Field(default_factory=DBAConfig)
    home_assistant: HomeAssistantConfig = Field(default_factory=HomeAssistantConfig)

    @model_validator(mode="after")
    def _enforce_install_profile(self) -> HydraConfig:
        if self.system.install_profile == "dba_slave":
            self.system.node_role = "slave_dba"
        elif self.system.install_profile == "aes67_bridge":
            self.system.node_role = "standalone"
            self.eq.enabled = False
            self.eq.active_preset_id = None
            for rid in (
                "spotify",
                "qobuz",
                "airplay",
                "dlna",
                "slimproto",
                "googlecast",
                "bluetooth",
                "vban",
            ):
                section = getattr(self.renderers, rid, None)
                if section is not None and hasattr(section, "enabled"):
                    section.enabled = False
        return self


class ConfigStore:
    """Thread-safe JSON-backed configuration store."""

    def __init__(self, path: Path | None = None) -> None:
        default_path = Path(
            os.environ.get("HYDRA_CONFIG_PATH", "/etc/hydrasound/config.json")
        )
        if not default_path.parent.exists() and not os.environ.get("HYDRA_CONFIG_PATH"):
            default_path = Path(__file__).resolve().parents[2] / "data" / "config.json"
        self.path = path or default_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._config = self._load()
        self._saved_node_role = self._config.system.node_role

    def _load(self) -> HydraConfig:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                return HydraConfig.model_validate(raw)
            except Exception as exc:
                logging.getLogger(__name__).error(
                    "Failed to parse %s (%s); resetting to default HydraConfig (node_role=standalone).",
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
        cfg = HydraConfig()
        self._saved_node_role = cfg.system.node_role
        self.save(cfg)
        return cfg

    def get(self) -> HydraConfig:
        return self._config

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
        self._config = config
        tmp_path = self.path.with_name(f".{self.path.name}.tmp")
        tmp_path.write_text(
            config.model_dump_json(indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, self.path)
        return self._config
