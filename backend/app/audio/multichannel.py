"""Multichannel routing: 2 stereo inputs, up to 6 stereo output buses (one input at a time).

Off by default (``HydraConfig.multichannel.enabled``); everything here is only used when it
is on. One CamillaDSP config does all of it:

    capture (2 ch: the playing input)
      -> Mixer "hydra_matrix" (copies the input to every bus the routing grid selects)
      -> USB safety mute (all outputs)
      -> per bus: DSP headroom, Room EQ / FIR, trim / mute / polarity, delay,
                  FIR alignment (every bus waits for the slowest FIR)
      -> master volume (Aux1 fader, all outputs) -> dither
      -> playback: the multichannel device, or "hydra_out" when AES67 buses exist

Each bus's EQ / FIR / headroom stages come from the existing stereo builder
(``build_camilladsp_config``) and are renamed and moved onto the bus's channels, so a bus
sounds exactly like the single-output path with the same preset.

Output channel layout: local buses use their pair on the device (``channel_offset``); every
AES67 bus gets two extra channels after the device's channels. With AES67 buses the playback
device is ``hydra_out``: Hydra's tee plugin (scripts/native/pcm_hydratee.c), which plays the
device's channels and hands each bus's pair to that bus's AES67 sender at once. Where the plugin
cannot be used, ``hydra_out`` is an ALSA ``multi`` PCM instead: the device plus one loopback
substream per AES67 bus (``hw:Loopback,0,N``), recorded by the sender (``hw:Loopback,1,N``). That
way adds an unknown delay, so a remote subwoofer cannot be lined up with this box's speakers.

DBA Master: no output carries the whole signal once a crossover is on, so the rear DBA node gets a
pair of its own after the AES67 pairs (``dba_tap_active``): the playing input before the crossover,
with the Room EQ of the bass output and the master volume. It only exists with the tee plugin and
when the outputs run at the DBA link's rate.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from pathlib import Path

from app.audio import mimo_play, speaker
from app.audio.alsa import probe_playback_device
from app.audio.camilladsp import (
    DBA_TEE_SOCKET,
    RESAMPLER_PROFILES,
    build_camilladsp_config,
    multichannel_tee_error,
    multichannel_tee_plugin,
    usb_safety_mute_needed,
)
from app.audio.eq import get_active_eq_fir_latency_ms
from app.audio.interfaces import input_jack, same_card
from app.audio.latency import chunk_frames
from app.config import (
    TWEETER_MIN_HPF_HZ,
    AudioOutputConfig,
    CrossoverFilter,
    EQPreset,
    HydraConfig,
    MultichannelConfig,
    OutputBusConfig,
    RoomEQConfig,
)
from app.system.os_tuning import RUNTIME_DIR

INPUTS = ("input_a", "input_b")
INPUT_LABELS = {"input_a": "Streaming sources", "input_b": "Line / S/PDIF / USB input"}
MIXER = "hydra_matrix"
OUTPUT_PCM = "hydra_out"
# Loopback substreams 0 and 1 are taken (DSP fallback, DBA monitor tap); AES67 buses use 2+.
AES67_FIRST_LOOPBACK_SUBDEVICE = 2
# Global stages the per-bus stereo build also emits; the multichannel config adds them once.
_GLOBAL_FILTERS = {"master_volume", "dsp_dither", "safety_mute"}


def enabled(cfg: HydraConfig | None) -> bool:
    return bool(cfg is not None and cfg.multichannel.enabled)


_wide_modes: dict[str, list[tuple[int, set[int]]]] = {}  # last known, so an unplugged device keeps its kind


def as_stereo_output(cfg: HydraConfig | None, rate: int | None = None) -> HydraConfig | None:
    """The settings for plain stereo on an interface that only opens with all of its channels
    (a Scarlett 16i16: 18, 14 or 10 by rate), or None where the device plays stereo as it is.

    Hydra runs one bus on the first two channels by itself: nothing to set up, Multichannel stays
    off in the user's settings. The channel count depends on the rate, so the rate is fixed: the
    DBA link's, the FIR's, the chosen resampling rate, a digital input's on the same interface, or 96 kHz.
    """
    if cfg is None or cfg.multichannel.enabled or cfg.system.node_role == "slave_dba":
        return None
    dev = cfg.audio
    modes = probe_playback_device(dev.device_id)[1]
    if modes:
        _wide_modes[dev.device_id] = modes
    modes = modes or _wide_modes.get(dev.device_id, [])
    if not modes or min(ch for ch, _rates in modes) <= 2:
        return None
    by_rate: dict[int, int] = {}
    for channels, rates in modes:
        for r in rates:
            by_rate[r] = max(channels, by_rate.get(r, 0))
    line = cfg.renderers.usb_input
    preset = bus_preset(cfg, cfg.outputs[0])
    fixed = rate
    if fixed is None and cfg.system.node_role == "master" and cfg.dba.enabled and cfg.dba.rear_output_enabled:
        fixed = int(cfg.dba.aes67_sample_rate)
    if fixed is None and preset is not None and bus_has_fir(cfg, cfg.outputs[0]) and preset.impulse_sample_rate:
        fixed = int(preset.impulse_sample_rate)
    if fixed is None and line.enabled and line.input_port.startswith("spdif") and same_card(line.device_id, dev.device_id):
        fixed = int(line.sample_rate)
    if fixed is None and dev.resample_enabled:
        fixed = int(dev.resample_rate)
    if fixed is None and len(set(by_rate.values())) > 1:
        fixed = 96000
    if fixed is not None and fixed not in by_rate:
        fixed = 96000 if 96000 in by_rate else max(by_rate)
    channels = by_rate[fixed] if fixed is not None else max(by_rate.values())
    mc = MultichannelConfig(
        enabled=True,
        device_id=dev.device_id,
        device_name=dev.device_name,
        device_channels=channels,
        clock_source="input_a" if fixed is not None else "follow_active",
        input_a_rate=fixed or 96000,
        output_format="S32_LE",
    )
    main = cfg.outputs[0].model_copy(
        update={
            "transport": "local",
            "channel_offset": 0,
            "trim_db": 0.0,
            "delay_ms": 0.0,
            "polarity_inverted": False,
            "muted": False,
            "crossover_role": "none",
        }
    )
    return cfg.model_copy(update={"outputs": [main], "multichannel": mc})


@dataclass(frozen=True)
class BusSlot:
    bus: OutputBusConfig
    channels: tuple[int, int]
    loopback_subdevice: int | None = None  # AES67 buses only


def bus_preset(cfg: HydraConfig, bus: OutputBusConfig) -> EQPreset | None:
    if not bus.eq_enabled or not bus.eq_preset_id:
        return None
    return next((p for p in cfg.eq_presets if p.id == bus.eq_preset_id), None)


def bus_has_fir(cfg: HydraConfig, bus: OutputBusConfig) -> bool:
    p = bus_preset(cfg, bus)
    return bool(p and (p.left_impulse_path or p.right_impulse_path))


def fir_latency_ms(preset: EQPreset | None) -> float:
    """How much a preset's FIR delays the sound: where its impulse peaks, measured in the file.
    Where the file cannot be read, taps / 2 / rate, which is right for a linear-phase FIR only."""
    if not preset or not (preset.left_impulse_path or preset.right_impulse_path):
        return 0.0
    ms, kind = get_active_eq_fir_latency_ms(RoomEQConfig.model_construct(enabled=True, active_preset_id=preset.id, presets=[preset]))
    if kind not in ("none", "unknown"):
        return ms
    if preset.impulse_taps <= 0 or preset.impulse_sample_rate <= 0:
        return 0.0
    return round(preset.impulse_taps / (2.0 * preset.impulse_sample_rate) * 1000.0, 4)


def dba_tap_wanted(cfg: HydraConfig) -> bool:
    """This box is a DBA Master whose rear node must be fed while Multichannel is on."""
    return enabled(cfg) and cfg.system.node_role == "master" and cfg.dba.enabled and cfg.dba.rear_output_enabled


def dba_tap_problem(cfg: HydraConfig) -> str:
    """Why the settings do not allow the rear DBA feed, or ""."""
    link, rate = int(cfg.dba.aes67_sample_rate), fixed_rate(cfg)
    if rate == link:
        return ""
    now = "the outputs follow the music's own rate" if rate is None else f"the outputs run at {_khz([rate])}"
    return f"the DBA link runs at {_khz([link])}, but {now}. Set the clock source to Input A at {_khz([link])}"


def dba_tap_active(cfg: HydraConfig) -> bool:
    """The rear DBA node has its own pair in the output (see the module text)."""
    return dba_tap_wanted(cfg) and not dba_tap_problem(cfg) and multichannel_tee_plugin(cfg) is not None


def dba_reference_bus(cfg: HydraConfig, routed: list[str]) -> OutputBusConfig | None:
    """The output whose Room EQ the rear DBA node shares: the one that plays the front bass."""
    buses = [b for b in cfg.outputs if b.id in routed]
    for role in ("subwoofer", "woofer"):
        for b in buses:
            if b.crossover_role == role:
                return b
    return next((b for b in buses if b.crossover_role == "none"), buses[0] if buses else None)


def slowest_fir_ms(cfg: HydraConfig, bus_ids: list[str]) -> float:
    """The largest FIR latency among these buses: what all of them are lined up to."""
    return max((fir_latency_ms(bus_preset(cfg, b)) for b in cfg.outputs if b.id in bus_ids), default=0.0)


def layout(cfg: HydraConfig) -> tuple[list[BusSlot], int]:
    """Every bus's output channels, and the total channel count CamillaDSP plays (the rear DBA
    node's pair, if there is one, is the last)."""
    mc = cfg.multichannel
    slots: list[BusSlot] = []
    extra = 0
    for bus in cfg.outputs:
        if bus.transport == "aes67":
            first = mc.device_channels + 2 * extra
            slots.append(BusSlot(bus, (first, first + 1), AES67_FIRST_LOOPBACK_SUBDEVICE + extra))
            extra += 1
        else:
            slots.append(BusSlot(bus, (bus.channel_offset, bus.channel_offset + 1)))
    return slots, mc.device_channels + 2 * (extra + dba_tap_active(cfg))


def routed_bus_ids(cfg: HydraConfig, input_id: str) -> list[str]:
    known = {b.id for b in cfg.outputs}
    return [b for b in cfg.multichannel.matrix.get(input_id, []) if b in known]


def fixed_rate(cfg: HydraConfig) -> int | None:
    """The output rate when the clock is pinned to one input, else None (follows the input)."""
    mc = cfg.multichannel
    if mc.clock_source == "input_a":
        return int(mc.input_a_rate)
    if mc.clock_source == "input_b":
        return int(cfg.renderers.usb_input.sample_rate)
    return None


ROLE_LABELS = {"tweeter": "tweeter", "midrange": "midrange", "woofer": "woofer", "subwoofer": "subwoofer"}


def crossover_safety(cfg: HydraConfig) -> list[dict]:
    """Buses that must not play, and why. Their channels are left out of the mixer
    (they output zeros) whatever else is set.

    Any bus whose speaker needs a low cut and has none is listed (``kind`` "low_cut"); with
    multichannel off that is Bus 1, which the single-output path then mutes.

    A tweeter needs an enabled high-pass at or above TWEETER_MIN_HPF_HZ; any other crossover
    bus needs at least one enabled crossover filter. Buses not in a crossover are not checked.
    """
    if cfg is None:
        return []
    if not cfg.multichannel.enabled:
        reason = speaker.low_cut_problem(cfg.outputs[0])
        return [_low_cut_entry(cfg.outputs[0], reason)] if reason else []
    out = []
    for b in cfg.outputs:
        if b.crossover_role == "none":
            if speaker.low_cut_problem(b):
                out.append(_low_cut_entry(b, speaker.low_cut_problem(b)))
            continue
        hp, lp = b.xo_highpass, b.xo_lowpass
        reason = ""
        if b.crossover_role == "tweeter":
            if not hp.enabled:
                reason = "no high-pass filter"
            elif hp.freq < TWEETER_MIN_HPF_HZ:
                reason = f"high-pass at {hp.freq:g} Hz is below {TWEETER_MIN_HPF_HZ:g} Hz"
        elif not (hp.enabled or lp.enabled):
            reason = "no crossover filter"
        if reason:
            out.append({"bus_id": b.id, "name": b.name, "role": b.crossover_role, "reason": reason})
        elif speaker.low_cut_problem(b):
            out.append(_low_cut_entry(b, speaker.low_cut_problem(b)))
    return out


def _low_cut_entry(bus: OutputBusConfig, reason: str) -> dict:
    role = bus.crossover_role if bus.crossover_role != "none" else "speaker"
    return {"bus_id": bus.id, "name": bus.name, "role": role, "reason": reason, "kind": "low_cut"}


def _xo_filter(f: CrossoverFilter, high: bool) -> dict:
    kind = f"{f.kind}{'Highpass' if high else 'Lowpass'}"
    return {"type": "BiquadCombo", "parameters": {"type": kind, "freq": float(f.freq), "order": int(f.order)}}


def problems(cfg: HydraConfig) -> list[str]:
    """Settings that cannot be generated or played. Empty when the setup is usable.

    Checked before multichannel settings are saved (the API answers 422 with these), and
    again before a config is generated.
    """
    mc = cfg.multichannel
    out: list[str] = []
    if not mc.enabled:
        return out
    if not mc.device_id.strip() and any(b.transport == "local" for b in cfg.outputs):
        out.append("Choose the multichannel output device.")
    slots, _ = layout(cfg)
    used: dict[int, str] = {}
    for slot in slots:
        b = slot.bus
        if b.transport == "local":
            if slot.channels[1] >= mc.device_channels:
                out.append(f"{b.name}: channels {slot.channels[0] + 1}-{slot.channels[1] + 1} are beyond the device's {mc.device_channels} channels.")
            for ch in slot.channels:
                if ch in used:
                    out.append(f"{b.name} and {used[ch]} both use channel {ch + 1}.")
                used[ch] = b.name
        else:
            if not b.aes67_multicast_group:
                out.append(f"{b.name}: set the AES67 multicast group of the remote node.")
    groups = [(b.aes67_multicast_group, b.aes67_port) for b in cfg.outputs if b.transport == "aes67" and b.aes67_multicast_group]
    if len(groups) != len(set(groups)):
        out.append("Two AES67 buses use the same multicast group and port.")
    dba_group = (cfg.dba.aes67_multicast_group, cfg.dba.aes67_port)
    if cfg.dba.enabled and dba_group in groups:
        out.append("An AES67 bus uses the DBA link's multicast group and port.")
    if any(b.transport == "aes67" for b in cfg.outputs) and mc.clock_source == "follow_active":
        out.append("AES67 buses need a fixed rate: set the clock source to Input A or Input B.")
    fir_buses = [b for b in cfg.outputs if bus_has_fir(cfg, b)]
    rate = fixed_rate(cfg)
    made_for = {p.impulse_sample_rate for b in fir_buses if (p := bus_preset(cfg, b)) and p.impulse_sample_rate}
    if rate is None and len(made_for) > 1:
        out.append(f"The FIR presets are made for different rates ({_khz(made_for)}). Use presets made for one rate.")
    for b in fir_buses:
        p = bus_preset(cfg, b)
        if rate is not None and p and p.impulse_sample_rate and p.impulse_sample_rate != rate:
            out.append(f"{b.name}: the FIR preset is made for {p.impulse_sample_rate} Hz but the outputs run at {rate} Hz.")
    known = {b.id for b in cfg.outputs}
    for inp, ids in mc.matrix.items():
        missing = [i for i in ids if i not in known]
        if missing:
            out.append(f"{INPUT_LABELS.get(inp, inp)} is routed to a bus that does not exist ({', '.join(missing)}).")
    if not any(routed_bus_ids(cfg, i) for i in INPUTS):
        out.append("Route at least one input to a bus.")
    for b in cfg.outputs:
        hp, lp = b.xo_highpass, b.xo_lowpass
        if b.crossover_role != "none" and hp.enabled and lp.enabled and hp.freq >= lp.freq:
            out.append(f"{b.name}: the high-pass ({hp.freq:g} Hz) must be below the low-pass ({lp.freq:g} Hz).")
    return out


def _remap(stereo: dict, prefix: str, channels: tuple[int, int]) -> tuple[dict, list[dict]]:
    filters = {f"{prefix}{name}": f for name, f in stereo["filters"].items() if name not in _GLOBAL_FILTERS}
    steps = []
    for step in stereo["pipeline"]:
        names = [n for n in step.get("names", []) if n not in _GLOBAL_FILTERS]
        if step.get("type") != "Filter" or not names:
            continue
        steps.append({"type": "Filter", "channels": [channels[c] for c in step["channels"]], "names": [f"{prefix}{n}" for n in names]})
    return filters, steps


def _target_rate(cfg: HydraConfig, input_id: str, capture_rate: int | None) -> int | None:
    """None = follow the capture rate (alsa_cdsp fills it in per stream)."""
    rate = fixed_rate(cfg)
    if rate is not None:
        return rate
    for bus_id in routed_bus_ids(cfg, input_id):
        bus = next(b for b in cfg.outputs if b.id == bus_id)
        p = bus_preset(cfg, bus)
        if bus_has_fir(cfg, bus) and p and p.impulse_sample_rate:
            return int(p.impulse_sample_rate)
    master = cfg.bus1.device
    if master.resample_enabled:
        return int(master.resample_rate)
    return capture_rate


def lfe_channel(cfg: HydraConfig, capture_device: str, capture_first: int, count: int) -> int | None:
    """The captured channel that carries the LFE, or None where the line input has none."""
    port = cfg.renderers.usb_input.input_port
    jack = input_jack(capture_device, port) if port else None
    if jack is None or not jack.lfe or count <= capture_first + 2:
        return None
    return capture_first + 2


def build_multichannel_camilladsp_config(
    cfg: HydraConfig,
    input_id: str = "input_a",
    *,
    capture_rate: int = 48000,
    use_alsa_cdsp: bool = False,
    capture_device: str = "hw:Loopback,1,0",
    capture_format: str = "S32_LE",
    bridge: bool = False,
    capture_channel_count: int = 2,
    capture_first: int = 0,
) -> dict:
    """CamillaDSP config for the playing input.

    use_alsa_cdsp: streaming sources through the alsa_cdsp plugin (Stdin capture, rate and
    format filled in per stream). bridge: Input B captured straight from its ALSA device
    (async resampling with rate adjust, as the stereo bridge does). Otherwise ALSA capture
    from ``capture_device`` (the loopback fallback, or Input B relayed into the loopback).
    """
    if input_id not in INPUTS:
        raise ValueError(f"unknown input {input_id!r}")
    mimo = None if bridge else mimo_play.active(cfg, input_id)
    if mimo:
        cfg = mimo_play.with_room_eq(cfg, mimo)
    mc = cfg.multichannel
    master_dev: AudioOutputConfig = cfg.bus1.device
    master_vol = cfg.bus1.volume
    slots, total = layout(cfg)
    # Tweeter / crossover protection: an unprotected crossover bus is not routed at all.
    blocked = {s["bus_id"] for s in crossover_safety(cfg)}
    routed = [b for b in routed_bus_ids(cfg, input_id) if b not in blocked]
    target = _target_rate(cfg, input_id, None if use_alsa_cdsp else capture_rate)
    tap = (total - 2, total - 1) if dba_tap_active(cfg) else None
    playback_device = OUTPUT_PCM if tap or any(s.loopback_subdevice is not None for s in slots) else mc.device_id

    # ---------------------------------------------------------------- devices
    if use_alsa_cdsp:
        rate_val: int | str = target if target is not None else "$samplerate$"
        devices: dict = {
            "samplerate": rate_val,
            "chunksize": _chunksize(rate_val, master_dev.latency_mode),
            "enable_rate_adjust": False,
            "capture": {"type": "Stdin", "channels": "$channels$", "format": "$format$"},
        }
        if target is not None:
            devices["resampler"] = {"type": "Synchronous"}
            devices["capture_samplerate"] = "$samplerate$"
    else:
        rate_i = int(target if target is not None else capture_rate)
        devices = {
            "samplerate": rate_i,
            "chunksize": _chunksize(rate_i, master_dev.latency_mode),
            "enable_rate_adjust": True,
            "capture": {"type": "Alsa", "channels": capture_channel_count, "device": capture_device, "format": capture_format},
        }
        profile = RESAMPLER_PROFILES.get(master_dev.resample_algorithm, RESAMPLER_PROFILES["SincVeryHigh"])
        if bridge:
            devices.update({"queuelimit": 4, "adjust_period": 10, "target_level": devices["chunksize"] * 2})
            devices["resampler"] = {"type": "AsyncSinc", "profile": profile["profile"]}
            devices["capture_samplerate"] = int(capture_rate)
        elif rate_i != capture_rate:
            devices["resampler"] = {"type": "AsyncSinc", "profile": profile["profile"]}
            devices["capture_samplerate"] = int(capture_rate)
    # CamillaDSP has two kinds of 24 bits in 4 bytes and wants to know which; ALSA's S24_LE is the "right justified" one.
    out_format = "S24_4_RJ_LE" if mc.output_format == "S24_4_LE" else mc.output_format
    devices["playback"] = {"type": "Alsa", "channels": total, "device": playback_device, "format": out_format}

    # ---------------------------------------------------------------- mixer (routing grid)
    lfe = lfe_channel(cfg, capture_device, capture_first, capture_channel_count) if bridge else None
    lfe_buses = {s.bus.id for s in slots if lfe is not None and s.bus.lfe and s.bus.crossover_role == "subwoofer" and s.bus.id in routed}
    mapping = []
    filtered = {(f.output, f.side): f for f in mimo.filters} if mimo else {}
    in_mimo = {output for output, _side in filtered}
    for slot in slots:
        if slot.bus.id not in routed:
            continue  # channels left out of the mapping are silent
        if slot.bus.id in in_mimo:
            continue
        if slot.bus.id in lfe_buses:
            mapping += [{"dest": dest, "sources": [{"channel": lfe, "gain": 0.0, "inverted": False}]} for dest in slot.channels]
            continue
        if slot.bus.mono:
            mapping += speaker.mono_mapping(slot.channels, capture_first)
            continue
        for src, dest in enumerate(slot.channels):
            mapping.append({"dest": dest, "sources": [{"channel": capture_first + src, "gain": 0.0, "inverted": False}]})
    reference = dba_reference_bus(cfg, routed) if tap else None
    if reference is not None:
        mapping += [{"dest": dest, "sources": [{"channel": capture_first + src, "gain": 0.0, "inverted": False}]} for src, dest in enumerate(tap)]
    filters: dict = {}
    pipeline: list[dict] = [{"type": "Mixer", "name": MIXER}]
    wide = total
    if mimo:
        channel = {(s.bus.id, side): ch for s in slots for side, ch in zip(("left", "right"), s.channels, strict=True)}
        more, convs, steps, sums = mimo_play.stages([(f, channel[key]) for key, f in filtered.items() if key[0] != mimo_play.REAR], total, capture_first)
        mapping += more
        wide += len(more)
        filters.update(convs)
        pipeline += steps
        if (mimo_play.REAR, "both") in filtered:
            convs, steps = mimo_play.rear_stages(filtered[mimo_play.REAR, "both"], tap)
            filters.update(convs)
            pipeline += steps
    mixers = {MIXER: {"description": f"{INPUT_LABELS[input_id]} -> buses", "channels": {"in": 2 if use_alsa_cdsp else capture_channel_count, "out": wide}, "mapping": mapping}}
    if wide > total:
        mixers[mimo_play.MIXER] = sums
    every = list(range(total))

    # USB speaker protection: the whole output stays muted until 0 dB pass-through is confirmed.
    if usb_safety_mute_needed(master_dev, master_vol):
        filters["safety_mute"] = {"type": "Gain", "parameters": {"gain": -80.0, "mute": True}}
        pipeline.append({"type": "Filter", "channels": every, "names": ["safety_mute"]})

    # ---------------------------------------------------------------- per bus
    align_ms = slowest_fir_ms(cfg, routed)
    for slot in slots:
        bus = slot.bus
        if bus.id not in routed:
            continue
        lead = mimo.lead_ms if mimo else 0.0
        if bus.id in in_mimo:
            bus, lead = mimo_play.bare(bus), 0.0
        prefix = f"{bus.id}_"
        ch = list(slot.channels)
        # Crossover first, straight after the routing mixer.
        if bus.crossover_role != "none":
            for name, f, high in (("xo_hp", bus.xo_highpass, True), ("xo_lp", bus.xo_lowpass, False)):
                if f.enabled and not (name == "xo_lp" and bus.id in lfe_buses):
                    filters[f"{prefix}{name}"] = _xo_filter(f, high)
                    pipeline.append({"type": "Filter", "channels": ch, "names": [f"{prefix}{name}"]})
            if bus.id in lfe_buses:
                filters[f"{prefix}lfe_lp"] = _xo_filter(CrossoverFilter(enabled=True, order=4, freq=bus.lfe_lowpass_hz), False)
                pipeline.append({"type": "Filter", "channels": ch, "names": [f"{prefix}lfe_lp"]})
        eq = RoomEQConfig.model_construct(enabled=bus.eq_enabled, active_preset_id=bus.eq_preset_id, presets=list(cfg.eq_presets))
        stereo = build_camilladsp_config(master_dev, master_vol, capture_rate=capture_rate, eq_cfg=eq, apply_speaker=False)
        f, steps = _remap(stereo, prefix, slot.channels)
        filters.update(f)
        pipeline.extend(steps)
        preset = bus_preset(cfg, bus)
        reserved = f.get(f"{prefix}eq_headroom", {}).get("parameters", {}).get("gain", 0.0)
        extra = speaker.headroom_db(
            bus,
            preset.bands if preset else [],
            preset.impulse_peak_gain_db if preset else 0.0,
            reserved_db=-reserved,
            trim_db=bus.trim_db,
        )
        if bus.id in in_mimo:  # filters, speaker EQ and level together, worked out when they were made
            need = max(f.peak_db for (output, _side), f in filtered.items() if output == bus.id) + 0.1 + reserved
            extra = -round(need, 2) if need > 0.005 else 0.0
        if extra < 0.0:
            filters[f"{prefix}spk_headroom"] = {"type": "Gain", "parameters": {"gain": extra, "mute": False}}
            pipeline.append({"type": "Filter", "channels": ch, "names": [f"{prefix}spk_headroom"]})
        for name, filt, pair in speaker.stages(bus):
            filters[f"{prefix}{name}"] = filt
            pipeline.append({"type": "Filter", "channels": [ch[c] for c in pair], "names": [f"{prefix}{name}"]})
        if bus.trim_db < 0.0 or bus.muted or bus.polarity_inverted:
            filters[f"{prefix}trim"] = {
                "type": "Gain",
                "parameters": {"gain": float(bus.trim_db), "inverted": bool(bus.polarity_inverted), "mute": bool(bus.muted)},
            }
            pipeline.append({"type": "Filter", "channels": ch, "names": [f"{prefix}trim"]})
        delay = float(bus.delay_ms) + lead + max(0.0, align_ms - fir_latency_ms(bus_preset(cfg, bus)))
        if delay > 0.0:
            filters[f"{prefix}delay"] = {"type": "Delay", "parameters": {"delay": round(delay, 4), "unit": "ms", "subsample": True}}
            pipeline.append({"type": "Filter", "channels": ch, "names": [f"{prefix}delay"]})

    # ---------------------------------------------------------------- rear DBA feed
    if reference is not None:
        # Full range (the rear node has its own low-pass), with the Room EQ of the front bass, FIR
        # included, and as late as the other outputs.
        eq = RoomEQConfig.model_construct(enabled=reference.eq_enabled, active_preset_id=reference.eq_preset_id, presets=list(cfg.eq_presets))
        stereo = build_camilladsp_config(master_dev, master_vol, capture_rate=capture_rate, eq_cfg=eq, apply_speaker=False)
        f, steps = _remap(stereo, "dba_", tap)
        filters.update(f)
        pipeline.extend(steps)
        wait = align_ms - fir_latency_ms(bus_preset(cfg, reference))
        if mimo and mimo_play.REAR not in in_mimo:
            wait += mimo.lead_ms
        elif mimo:
            need = filtered[mimo_play.REAR, "both"].peak_db + 0.1 + f.get("dba_eq_headroom", {}).get("parameters", {}).get("gain", 0.0)
            if need > 0.005:
                filters["dba_spk_headroom"] = {"type": "Gain", "parameters": {"gain": -round(need, 2), "mute": False}}
                pipeline.append({"type": "Filter", "channels": list(tap), "names": ["dba_spk_headroom"]})
        if wait > 0.0:
            filters["dba_delay"] = {"type": "Delay", "parameters": {"delay": round(wait, 4), "unit": "ms", "subsample": True}}
            pipeline.append({"type": "Filter", "channels": list(tap), "names": ["dba_delay"]})

    # ---------------------------------------------------------------- equal headroom
    # A boosting EQ or FIR lowers its own bus so that it cannot clip. All buses get the lowest level
    # of any of them, or the balance between tweeter, woofer and subwoofer would change with a preset.
    groups = [(f"{s.bus.id}_", s.channels) for s in slots if s.bus.id in routed] + ([("dba_", tap)] if reference is not None else [])
    own = {p: sum(float(filters[f"{p}{n}"]["parameters"]["gain"]) for n in ("dsp_headroom", "eq_headroom", "spk_headroom") if f"{p}{n}" in filters) for p, _c in groups}
    lowest = min(own.values(), default=0.0)
    for prefix, channels in groups:
        if own[prefix] - lowest > 0.005:
            filters[f"{prefix}balance"] = {"type": "Gain", "parameters": {"gain": round(lowest - own[prefix], 2), "mute": False}}
            pipeline.append({"type": "Filter", "channels": list(channels), "names": [f"{prefix}balance"]})

    # ---------------------------------------------------------------- master volume, dither
    if master_vol.mode == "software":
        stereo = build_camilladsp_config(master_dev, master_vol, capture_rate=capture_rate, apply_speaker=False)
        filters["master_volume"] = stereo["filters"]["master_volume"]
        pipeline.append({"type": "Filter", "channels": every, "names": ["master_volume"]})
    bits = {"S16_LE": 16, "S24_3_LE": 24, "S24_4_LE": 24}.get(mc.output_format, 24 if master_dev.dither_24bit_spdif else None)
    if bits is not None:
        filters["dsp_dither"] = {"type": "Dither", "parameters": {"type": "Flat", "bits": bits, "amplitude": 2.0}}
        pipeline.append({"type": "Filter", "channels": every, "names": ["dsp_dither"]})

    return {"devices": devices, "mixers": mixers, "filters": filters, "pipeline": pipeline}


def _chunksize(rate: int | str, mode: str = "standard") -> int | str:
    if not isinstance(rate, int):
        return "$chunksize$"
    return chunk_frames(rate, mode)


# --------------------------------------------------------------------------- ALSA

_CARD_RE = re.compile(r"^(?:plug)?hw:(?:CARD=)?([^,]+)")


def device_card(device_id: str) -> str:
    """ALSA card name or number of a device string ("hw:CARD=DigifaceUSB,DEV=0" -> "DigifaceUSB")."""
    m = _CARD_RE.match(device_id.strip())
    return m.group(1) if m else ""


def tee_socket(bus_id: str) -> str:
    """Where the tee plugin leaves an AES67 bus's audio for its sender."""
    return str(RUNTIME_DIR / f"mc_{re.sub(r'[^A-Za-z0-9_-]', '_', bus_id)[:40]}.sock")


def render_output_pcm(cfg: HydraConfig, plugin: Path | None = None) -> str:
    """asound.conf section for ``hydra_out`` (only needed when AES67 buses or a rear DBA feed exist).

    With ``plugin`` (Hydra's tee) the remote pairs go straight to their senders. Without it, a ``multi`` PCM: the multichannel device plus one loopback substream per AES67 bus. The
    loopback must be clocked by the same card (snd-aloop ``timer_source``; see
    ``loopback_timer_conf``), or the two drift apart and the output glitches.
    """
    slots, _ = layout(cfg)
    aes = [s for s in slots if s.loopback_subdevice is not None]
    mc = cfg.multichannel
    paths = [tee_socket(s.bus.id) for s in aes] + ([str(DBA_TEE_SOCKET)] if dba_tap_active(cfg) else [])
    if plugin is not None and paths:
        sockets = "\n".join(f'        {i} "{path}"' for i, path in enumerate(paths))
        return (
            f'pcm_type.hydratee {{ lib "{plugin}" }}\n'
            f"pcm.{OUTPUT_PCM} {{\n"
            "    type plug\n"
            f'    slave.pcm "{OUTPUT_PCM}_tee"\n'
            "}\n"
            f"pcm.{OUTPUT_PCM}_tee {{\n"
            "    type hydratee\n"
            f'    slave.pcm "{mc.device_id}"\n'
            f"    slave_channels {mc.device_channels}\n"
            f"    sockets {{\n{sockets}\n    }}\n"
            "}\n"
        )
    if not aes:
        return ""
    lines = [
        f"pcm.{OUTPUT_PCM} {{",
        "    type plug",
        f'    slave.pcm "{OUTPUT_PCM}_multi"',
        "}",
        f"pcm.{OUTPUT_PCM}_multi {{",
        "    type multi",
        f'    slaves.dev.pcm "{mc.device_id}"',
        f"    slaves.dev.channels {mc.device_channels}",
    ]
    for s in aes:
        lines += [f'    slaves.{s.bus.id}.pcm "hw:Loopback,0,{s.loopback_subdevice}"', f"    slaves.{s.bus.id}.channels 2"]
    for ch in range(mc.device_channels):
        lines += [f"    bindings.{ch}.slave dev", f"    bindings.{ch}.channel {ch}"]
    for s in aes:
        for i, ch in enumerate(s.channels):
            lines += [f"    bindings.{ch}.slave {s.bus.id}", f"    bindings.{ch}.channel {i}"]
    lines.append("}")
    return "\n".join(lines) + "\n"


def loopback_timer_conf(cfg: HydraConfig) -> str:
    """modprobe options that clock the ALSA loopback from the multichannel card."""
    card = device_card(cfg.multichannel.device_id)
    if not card:
        return ""
    return f"# Written by Hydra Sound (multichannel AES67 buses): clock the loopback from the output card.\noptions snd-aloop timer_source={card}\n"


def aes67_targets(cfg: HydraConfig, fast: bool = False) -> list[dict]:
    """One AES67 sender per AES67 bus: where its audio comes from and where it sends.

    ``fast``: ``hydra_out`` uses the tee plugin, else the sender records the loopback.
    """
    if not enabled(cfg):
        return []
    rate = fixed_rate(cfg)
    slots, _ = layout(cfg)
    out = []
    for s in slots:
        b = s.bus
        if s.loopback_subdevice is None or not b.aes67_multicast_group or rate is None:
            continue
        ipaddress.IPv4Address(b.aes67_multicast_group)
        out.append(
            {
                "bus_id": b.id,
                "capture_device": "tee" if fast else f"hw:Loopback,1,{s.loopback_subdevice}",
                **({"tee_socket": tee_socket(b.id), "dac_device": cfg.multichannel.device_id, "label": b.name} if fast else {}),
                "multicast_group": b.aes67_multicast_group,
                "port": b.aes67_port,
                "stream_name": b.aes67_stream_name or f"Hydra Sound {b.name}",
                "sample_rate": rate,
                "encoding": cfg.multichannel.aes67_encoding,
                "ptime_ms": cfg.multichannel.aes67_ptime_ms,
            }
        )
    return out


def has_crossover(cfg: HydraConfig) -> bool:
    """Any bus marked as a crossover driver (tweeter, midrange, woofer, subwoofer)."""
    return any(b.crossover_role != "none" for b in cfg.outputs)


def _xo_text(f: CrossoverFilter) -> str:
    name = "LR" if f.kind == "LinkwitzRiley" else "BW"
    return f"{name}{f.order} {f.freq:g} Hz"


def test_signal_routing(cfg: HydraConfig) -> list[dict]:
    """Where a test signal goes. Test signals play like a streaming source (Input A) through
    CamillaDSP, so they follow Input A's routing, the crossover filters and the protection."""
    if not enabled(cfg):
        return []
    protected = {
        s["bus_id"]: ("speaker" if s.get("kind") == "low_cut" else "crossover") + f" protection: {s['reason']}"
        for s in crossover_safety(cfg)
    }
    routed = set(routed_bus_ids(cfg, "input_a"))
    slots, _ = layout(cfg)
    out = []
    for s in slots:
        b = s.bus
        filters = []
        if b.mono:
            filters.append("mono L+R")
        if b.speaker_eq.enabled:
            filters.append("speaker EQ")
        if b.crossover_role != "none":
            if b.xo_highpass.enabled:
                filters.append(f"high-pass {_xo_text(b.xo_highpass)}")
            if b.xo_lowpass.enabled:
                filters.append(f"low-pass {_xo_text(b.xo_lowpass)}")
        if b.id not in routed:
            state, why = "not_routed", "Input A is not routed to it"
        elif b.id in protected:
            state, why = "protected", f"muted by {protected[b.id]}"
        elif b.muted:
            state, why = "muted", "muted"
        else:
            state, why = "plays", ""
        out.append(
            {
                "bus_id": b.id,
                "name": b.name,
                "role": b.crossover_role,
                "where": f"AES67 {b.aes67_multicast_group}" if b.transport == "aes67" else f"ch {s.channels[0] + 1}\u2013{s.channels[1] + 1}",
                "filters": filters,
                "state": state,
                "detail": why,
            }
        )
    return out


def _khz(rates) -> str:
    return "/".join(f"{r / 1000:g}" for r in sorted(rates)) + " kHz"


def setup_warnings(cfg: HydraConfig, present: bool = True, modes: list[tuple[int, set[int]]] | None = None) -> list[dict]:
    """Setups in which streaming music cannot play ("error") or plays in a non-ideal way ("warn").

    ``present`` and ``modes`` describe the multichannel device (``alsa.probe_playback_device``).
    Nothing is reported with multichannel off, and nothing is changed.
    """
    if not enabled(cfg):
        return []
    mc = cfg.multichannel
    name = mc.device_name or mc.device_id or "The output device"
    off = "or turn Multichannel off"
    out: list[dict] = []

    def add(level: str, text: str) -> None:
        out.append({"level": level, "text": text})

    rate = fixed_rate(cfg)
    wanted = mc.device_channels
    if mc.device_id and not present:
        add("error", f"{name} is not connected, so nothing can play. Reconnect it, choose another device, {off}.")
    elif modes:
        by_rate: dict[int, set[int]] = {}
        for channels, rates in modes:
            for r in rates:
                by_rate.setdefault(r, set()).add(channels)
        offered = "; ".join(f"{ch} at {_khz(rates)}" for ch, rates in modes)
        bad = [r for r, chans in by_rate.items() if wanted not in chans]
        if rate is not None and rate not in by_rate:
            add("error", f"{name} does not run at {_khz([rate])}, so nothing can play. Choose another rate {off}.")
        elif rate is not None and wanted not in by_rate[rate]:
            add("error", f"{name} cannot open {wanted} channels at {_khz([rate])}, so nothing can play. Set Device channels to {max(by_rate[rate])} {off}.")
        elif rate is None and len(bad) == len(by_rate):
            add("error", f"{name} cannot open {wanted} channels, so nothing can play. It offers {offered}. Change Device channels {off}.")
        elif rate is None and bad:
            add("warn", f"Music at {_khz(bad)} will not play: {name} has no {wanted}-channel mode there (it offers {offered}). Set the clock source to Input A at a rate that has {wanted} channels.")

    if not routed_bus_ids(cfg, "input_a"):
        add("error", "Streaming sources are not routed to any output, so streaming music will be silent. Check the routing grid.")
    rear = dba_feed(cfg)
    if rear["reason"]:
        add("warn", f"The rear DBA subwoofers get no audio: {rear['reason']}.")
    remote = rear["active"] or any(b.transport == "aes67" for b in cfg.outputs)
    if remote and cfg.system.node_role == "master" and not cfg.ptp.enabled:
        add("warn", "PTP is off, so remote subwoofers cannot play in time with this box. Turn PTP on under Network & sync.")
    if remote and cfg.bus1.device.latency_mode == "lowest":
        add("warn", "The Lowest latency mode leaves too little time to send audio to remote subwoofers, so they may drop out. Use Low.")
    if len(cfg.outputs) == 1 and cfg.outputs[0].crossover_role == "none":
        add("warn", "Multichannel is on with only one stereo output. You don't need it for that: choose the interface under Output device and turn Multichannel off.")
    if mc.clock_source != "follow_active" and rate is not None:
        add("warn", f"All streaming music is converted to {_khz([rate])}, whatever the track's own rate.")
    return out


def dba_feed(cfg: HydraConfig) -> dict:
    """The rear DBA feed with Multichannel on: wanted, active, and why not."""
    wanted, active = dba_tap_wanted(cfg), dba_tap_active(cfg)
    reason = ""
    if wanted and not active:
        reason = dba_tap_problem(cfg) or f"Hydra's audio plugin cannot be used ({multichannel_tee_error()})"
    return {"wanted": wanted, "active": active, "reason": reason}


def summary(cfg: HydraConfig) -> dict:
    """What the API and UI show: layout, routing and any problems."""
    slots, total = layout(cfg)
    return {
        "enabled": cfg.multichannel.enabled,
        "total_channels": total,
        "fixed_rate": fixed_rate(cfg),
        "dba_feed": dba_feed(cfg),
        "buses": [
            {
                "id": s.bus.id,
                "name": s.bus.name,
                "transport": s.bus.transport,
                "channels": [c + 1 for c in s.channels],
                "loopback": f"hw:Loopback,0,{s.loopback_subdevice}" if s.loopback_subdevice is not None else None,
                "fir": bus_has_fir(cfg, s.bus),
                "fir_latency_ms": fir_latency_ms(bus_preset(cfg, s.bus)),
                "inputs": [i for i in INPUTS if s.bus.id in routed_bus_ids(cfg, i)],
                "crossover_role": s.bus.crossover_role,
            }
            for s in slots
        ],
        "problems": problems(cfg),
        "crossover_safety": crossover_safety(cfg),
        "test_signal_routing": test_signal_routing(cfg) if has_crossover(cfg) else [],
    }
