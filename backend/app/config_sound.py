"""The settings that decide what the speakers get. ``app.config`` offers all of them too."""

from __future__ import annotations

import ipaddress
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

if TYPE_CHECKING:
    from app.config import HydraConfig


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
