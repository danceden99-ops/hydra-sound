"""Playing MIMO-EQ filters (found by app.measure.mimo) inside the multichannel config.

Streamed music only, with the music profile and the standard latency setting. Every filtered sub channel
gets a sum of two FIR filters, one fed from left and one from right:

    left, right -> Mixer "hydra_matrix" -> two spare channels per sub channel -> FIR each
                -> Mixer "mimo_sum" -> the outputs, with their speaker EQ, level and protection as always

In place of the filters go that sub's own low-pass, delays, polarity and room cuts: all of that is in the
filters. The rear DBA box adds left and right by itself, so its pair carries one filter on each
channel, and its own settings stay as they are. All other outputs play ``lead_ms`` later.

If any setting the filters were made for has changed, they are not played, and the subs play with their
normal tuning (``problem`` says why).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from app.audio import speaker
from app.config import HydraConfig, MimoConfig, MimoFilter, OutputBusConfig

MIXER = "mimo_sum"
REAR = "rear"


def sound_id(cfg: HydraConfig, used: list[str]) -> str:
    """Changes with every setting that the sum at the seat depends on."""
    parts: list = [cfg.multichannel.input_a_rate, sorted(used)]
    for b in cfg.outputs:
        eq = b.speaker_eq
        bands = [x.model_dump(exclude={"room_cut"}) for x in eq.bands if x.enabled and not (b.id in used and x.room_cut)] if eq.enabled else []
        own = [b.id, b.channel_offset, b.crossover_role, b.trim_db, b.muted, b.xo_highpass.model_dump(), eq.low_cut.model_dump() if eq.enabled and eq.low_cut.enabled else None, bands]
        if b.id not in used:
            own += [b.mono, b.delay_ms, b.polarity_inverted, b.xo_lowpass.model_dump(), [eq.left_delay_ms, eq.right_delay_ms] if eq.enabled else None]
        parts.append(own)
    d = cfg.dba
    if d.enabled and d.rear_output_enabled:
        parts.append([d.rear_delay_ms, d.absorption_trim_db, d.polarity_inverted, d.lowpass_hz, d.lowpass_slope, d.subsonic_hpf_enabled, d.subsonic_hpf_hz, d.stereo_dba, [x.model_dump(exclude={"room_cut"}) for x in d.peq_bands if x.enabled]])
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:16]


def used_outputs(m: MimoConfig) -> list[str]:
    return list(dict.fromkeys(f.output for f in m.filters))


def is_music(cfg: HydraConfig) -> bool:
    return not cfg.profiles.enabled or cfg.profiles.active_id == cfg.profiles.default_id


def problem(cfg: HydraConfig) -> str:
    """Why the filters cannot be played with these settings, or ""."""
    from app.audio import multichannel as mc

    m = cfg.mimo
    if not m.filters:
        return "No MIMO-EQ filters have been made yet."
    if not mc.enabled(cfg):
        return "Multichannel is off."
    if mc.fixed_rate(cfg) != m.sample_rate or cfg.multichannel.clock_source != "input_a":
        return f"The filters are made for outputs that always run at {m.sample_rate / 1000:g} kHz (clock source Input A)."
    if cfg.audio.latency_mode != "standard":
        return "MIMO-EQ needs the Standard latency setting."
    used = used_outputs(m)
    if m.sound_id != sound_id(cfg, used):
        return "A speaker or subwoofer setting was changed after the filters were made. Make them again."
    routed = mc.routed_bus_ids(cfg, "input_a")
    blocked = {s["bus_id"] for s in mc.crossover_safety(cfg)}
    known = {b.id: b for b in cfg.outputs}
    for i in used:
        if i == REAR:
            if not mc.dba_tap_active(cfg):
                return "The rear DBA sub gets no sound of its own from this box now."
        elif i not in known or i not in routed or i in blocked or known[i].transport != "local" or known[i].crossover_role != "subwoofer":
            return "One of the filtered subwoofers is not playing now."
    if any(not Path(p).is_file() for f in m.filters for p in (f.left_path, f.right_path)):
        return "The filter files are missing. Make the filters again."
    return ""


def active(cfg: HydraConfig, input_id: str) -> MimoConfig | None:
    if not cfg.mimo.enabled or input_id != "input_a" or not is_music(cfg) or problem(cfg):
        return None
    return cfg.mimo


def with_room_eq(cfg: HydraConfig, m: MimoConfig) -> HydraConfig:
    """The settings with the Room EQ that was chosen for MIMO-EQ. A preset that is gone counts as "off":
    one that was made for the normal tuning would be wrong in the bass."""
    if not m.room_eq:
        return cfg
    known, outputs = {p.id for p in cfg.eq_presets}, []
    for b in cfg.outputs:
        if chosen := m.room_eq.get(b.id):
            on = chosen in known
            b = b.model_copy(update={"eq_enabled": on, "eq_preset_id": chosen if on else b.eq_preset_id})
        outputs.append(b)
    return cfg.model_copy(update={"outputs": outputs})


def as_played(cfg: HydraConfig, input_id: str) -> HydraConfig:
    """The settings with the Room EQ that this input gets now."""
    m = active(cfg, input_id)
    return with_room_eq(cfg, m) if m else cfg


def bare(bus: OutputBusConfig) -> OutputBusConfig:
    """A filtered output without what its filters do: only what the speaker itself needs is left, and the
    wide low-pass it was measured with."""
    eq = bus.speaker_eq.model_copy(update={"left_delay_ms": 0.0, "right_delay_ms": 0.0, "bands": [b for b in bus.speaker_eq.bands if not b.room_cut]})
    return bus.model_copy(update={"xo_lowpass": speaker.WIDE_LOW_PASS, "delay_ms": 0.0, "polarity_inverted": False, "mono": False, "speaker_eq": eq})


def _conv(path: str) -> dict:
    return {"type": "Conv", "parameters": {"type": "Wav", "filename": path, "channel": 0}}


def stages(filters: list[tuple[MimoFilter, int]], total: int, first_input: int) -> tuple[list[dict], dict, list[dict], dict | None]:
    """For the front subs, as (filter, output channel): what the routing mixer has to add, the FIR filters, the
    pipeline steps after that mixer, and the mixer that puts the sums on the outputs."""
    mapping, convs, steps = [], {}, []
    sums = {ch: [{"channel": ch, "gain": 0.0, "inverted": False}] for ch in range(total)}
    spare = total
    for f, channel in filters:
        sums[channel] = []
        for src, path in enumerate((f.left_path, f.right_path)):
            name = f"mimo_{f.output}_{f.side}_from_{'right' if src else 'left'}"
            mapping.append({"dest": spare, "sources": [{"channel": first_input + src, "gain": 0.0, "inverted": False}]})
            convs[name] = _conv(path)
            steps.append({"type": "Filter", "channels": [spare], "names": [name]})
            sums[channel].append({"channel": spare, "gain": 0.0, "inverted": False})
            spare += 1
    if spare == total:
        return [], {}, [], None
    mixer = {"description": "MIMO-EQ: left and right filters added per subwoofer", "channels": {"in": spare, "out": total}, "mapping": [{"dest": ch, "sources": s} for ch, s in sums.items()]}
    return mapping, convs, [*steps, {"type": "Mixer", "name": MIXER}], mixer


def rear_stages(f: MimoFilter, tap: tuple[int, int]) -> tuple[dict, list[dict]]:
    convs = {f"mimo_rear_from_{side}": _conv(path) for side, path in (("left", f.left_path), ("right", f.right_path))}
    return convs, [{"type": "Filter", "channels": [ch], "names": [name]} for ch, name in zip(tap, convs, strict=True)]
