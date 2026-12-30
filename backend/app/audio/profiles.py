"""DSP profiles (Music, Home Theater, ...): what they hold and how a switch rewrites the settings.

Model: the live settings are always the *active* profile's settings. Switching captures the
live DSP settings into the profile being left, then writes the target profile's settings into
the live config. So whatever the user changes while a profile is active stays with it, and the
normal settings pages are the profile editor.

A profile holds DSP choices only: per-bus Room EQ preset, trim, delay and mute (outputs on/off,
AES67 buses included), the multichannel routing matrix, resampling, the latency mode, whether
the DBA rear subwoofer gets audio and, on a DBA Master, the rear sub's own DSP (delay, trim,
polarity, low/high-pass, PEQ), so one sub can be a DBA sub for music and a plain sub for video. With
``own_subs`` it also has its own polarity, left/right delays and room cuts for the subwoofer outputs
(SubTuning); otherwise all profiles share those. It never holds crossover roles or filters, low cuts,
boosts, bus destinations or devices, so speaker protection can not change with a switch
(app.audio.multichannel still enforces it on every config build).

Pure functions on HydraConfig; the async side (saving, re-applying audio, DBA) is
app.audio.profile_switch.
"""

from __future__ import annotations

from app.audio.camilladsp import get_effective_max_volume
from app.audio.latency import describe
from app.config import (
    DBA_REAR_PROFILE_FIELDS,
    PROFILE_INPUTS,
    DspProfile,
    DspProfileBus,
    DspProfileRear,
    HydraConfig,
    SubTuning,
)

MAX_SPEAKER_BANDS = 10


# ------------------------------------------------------------------ the subwoofers' own settings


def _live_subs(cfg: HydraConfig) -> dict[str, SubTuning]:
    return {
        b.id: SubTuning(
            polarity_inverted=b.polarity_inverted,
            left_delay_ms=b.speaker_eq.left_delay_ms,
            right_delay_ms=b.speaker_eq.right_delay_ms,
            cuts=[x.model_copy() for x in b.speaker_eq.bands if x.room_cut],
        )
        for b in cfg.outputs
        if b.crossover_role == "subwoofer"
    }


def _play_subs(cfg: HydraConfig, subs: dict[str, SubTuning]) -> list[str]:
    """Put these into the live settings. Subwoofer outputs only, whatever was stored."""
    changes = []
    for b in cfg.outputs:
        s = subs.get(b.id)
        if s is None or b.crossover_role != "subwoofer":
            continue
        eq, before = b.speaker_eq, _live_subs(cfg)[b.id]
        shared = [x for x in eq.bands if not x.room_cut]
        eq.bands = [*shared, *(x.model_copy() for x in s.cuts)][: max(MAX_SPEAKER_BANDS, len(shared))]
        b.polarity_inverted, eq.left_delay_ms, eq.right_delay_ms = s.polarity_inverted, s.left_delay_ms, s.right_delay_ms
        now = _live_subs(cfg)[b.id]
        if now != before:
            changes.append(
                f"{b.id}.sub inverted {before.polarity_inverted} -> {now.polarity_inverted}, "
                f"left/right {before.left_delay_ms}/{before.right_delay_ms} -> {now.left_delay_ms}/{now.right_delay_ms} ms, "
                f"room cuts {len(before.cuts)} -> {len(now.cuts)}"
            )
    return changes


def _is_active(cfg: HydraConfig, profile_id: str) -> bool:
    return not cfg.profiles.enabled or not profile_id or profile_id == cfg.profiles.active_id


def _shared_is_live(cfg: HydraConfig) -> bool:
    active = cfg.profiles.get(cfg.profiles.active_id)
    return active is None or not active.own_subs


def subs_of(cfg: HydraConfig, profile_id: str) -> dict[str, SubTuning]:
    """The subwoofer settings that play in a profile (copies), wherever they are kept now."""
    live, p = _live_subs(cfg), cfg.profiles.get(profile_id)
    if _is_active(cfg, profile_id) or p is None:
        return live
    kept = p.subs if p.own_subs else {} if _shared_is_live(cfg) else cfg.profiles.shared_subs
    return {i: (kept.get(i) or s).model_copy(deep=True) for i, s in live.items()}


def set_subs(cfg: HydraConfig, profile_id: str, subs: dict[str, SubTuning]) -> None:
    """Write them back to where ``subs_of`` found them (in place)."""
    p = cfg.profiles.get(profile_id)
    subs = {i: s.model_copy(deep=True) for i, s in subs.items()}
    if _is_active(cfg, profile_id) or p is None or (not p.own_subs and _shared_is_live(cfg)):
        _play_subs(cfg, subs)
    elif p.own_subs:
        p.subs = subs
    else:
        cfg.profiles.shared_subs = subs


def set_own_subs(cfg: HydraConfig, profile_id: str, own: bool) -> None:
    """Give a profile its own subwoofer settings (it starts with the shared ones), or let it share again
    (its own are dropped). In place."""
    pc, p = cfg.profiles, cfg.profiles.get(profile_id)
    if p is None or p.own_subs == own:
        return
    if _is_active(cfg, profile_id):
        if own:
            pc.shared_subs = _live_subs(cfg)
        else:
            _play_subs(cfg, pc.shared_subs)
            pc.shared_subs = {}
        p.own_subs, p.subs = own, {}
        return
    start = subs_of(cfg, profile_id) if own else {}
    p.own_subs, p.subs = own, start


def forget_bus(cfg: HydraConfig, bus_id: str) -> None:
    """The output has another speaker now: nothing kept for the old one may come back."""
    for p in cfg.profiles.profiles:
        p.buses.pop(bus_id, None)
        p.subs.pop(bus_id, None)
    cfg.profiles.shared_subs.pop(bus_id, None)


def capture(cfg: HydraConfig, profile: DspProfile) -> DspProfile:
    """``profile`` updated with the live DSP settings (the profile that is being left)."""
    p = profile.model_copy(deep=True)
    p.latency_mode = cfg.audio.latency_mode
    p.resample_enabled = cfg.audio.resample_enabled
    p.resample_rate = cfg.audio.resample_rate
    p.dba_rear_enabled = cfg.dba.rear_output_enabled
    p.buses = {
        b.id: DspProfileBus(
            eq_enabled=b.eq_enabled,
            eq_preset_id=b.eq_preset_id,
            trim_db=b.trim_db,
            delay_ms=b.delay_ms,
            muted=b.muted,
        )
        for b in cfg.outputs
    }
    p.matrix = {k: list(v) for k, v in cfg.multichannel.matrix.items()} if cfg.multichannel.enabled else p.matrix
    if _dba_master(cfg):
        p.dba_rear = DspProfileRear.model_validate({f: getattr(cfg.dba, f) for f in DBA_REAR_PROFILE_FIELDS})
    p.subs = _live_subs(cfg) if p.own_subs else {}
    p.captured = True
    return p


def apply(cfg: HydraConfig, profile: DspProfile) -> list[str]:
    """Write ``profile`` into the live settings of ``cfg`` (in place). Returns what changed, for the log.
    ``cfg.profiles.active_id`` is still the profile that is being left."""
    changes: list[str] = []
    changes += _switch_subs(cfg, profile)
    a = cfg.audio

    def note(label: str, old, new) -> None:
        if old != new:
            changes.append(f"{label} {old} -> {new}")

    note("latency", a.latency_mode, profile.latency_mode)
    a.latency_mode = profile.latency_mode
    if profile.resample_enabled is not None:
        note("resample", a.resample_enabled, profile.resample_enabled)
        a.resample_enabled = profile.resample_enabled
    if profile.resample_rate:
        note("resample_rate", a.resample_rate, profile.resample_rate)
        a.resample_rate = profile.resample_rate
    note("dba_rear", cfg.dba.rear_output_enabled, profile.dba_rear_enabled)
    cfg.dba.rear_output_enabled = profile.dba_rear_enabled

    known_presets = {p.id for p in cfg.eq_presets}
    for bus in cfg.outputs:
        snap = profile.buses.get(bus.id) if profile.captured else None
        if snap is None:
            continue  # a bus added after the profile was stored keeps its settings
        preset = snap.eq_preset_id if snap.eq_preset_id in known_presets else None
        eq_on = snap.eq_enabled and preset is not None
        note(f"{bus.id}.eq", _eq_label(cfg, bus.eq_enabled, bus.eq_preset_id), _eq_label(cfg, eq_on, preset))
        bus.eq_enabled, bus.eq_preset_id = eq_on, preset
        note(f"{bus.id}.trim_db", bus.trim_db, snap.trim_db)
        note(f"{bus.id}.delay_ms", bus.delay_ms, snap.delay_ms)
        note(f"{bus.id}.muted", bus.muted, snap.muted)
        bus.trim_db, bus.delay_ms, bus.muted = snap.trim_db, snap.delay_ms, snap.muted
    if profile.captured and profile.matrix is not None and cfg.multichannel.enabled:
        ids = {b.id for b in cfg.outputs}
        matrix = {k: [b for b in v if b in ids] for k, v in profile.matrix.items()}
        note("matrix", cfg.multichannel.matrix, matrix)
        cfg.multichannel.matrix = matrix
    if profile.captured and profile.dba_rear is not None and _dba_master(cfg):
        for f in DBA_REAR_PROFILE_FIELDS:
            old, new = getattr(cfg.dba, f), getattr(profile.dba_rear, f)
            if f == "peq_bands":
                if [b.model_dump() for b in old] != [b.model_dump() for b in new]:
                    changes.append(f"dba.peq_bands {len(old)} -> {len(new)} band(s)")
                cfg.dba.peq_bands = [b.model_copy() for b in new]
            else:
                note(f"dba.{f}", old, new)
                setattr(cfg.dba, f, new)
    return changes


def _switch_subs(cfg: HydraConfig, profile: DspProfile) -> list[str]:
    pc = cfg.profiles
    if profile.id == pc.active_id:
        return []
    if profile.own_subs and profile.subs:
        if _shared_is_live(cfg):
            pc.shared_subs = _live_subs(cfg)
        return _play_subs(cfg, profile.subs)
    if not profile.own_subs and not _shared_is_live(cfg):
        shared, pc.shared_subs = pc.shared_subs, {}
        return _play_subs(cfg, shared)
    return []


def _dba_master(cfg: HydraConfig) -> bool:
    return cfg.system.node_role == "master" and cfg.dba.enabled


def _eq_label(cfg: HydraConfig, enabled: bool, preset_id: str | None) -> str:
    if not enabled or not preset_id:
        return "off"
    p = next((x for x in cfg.eq_presets if x.id == preset_id), None)
    if p is None:
        return f"'{preset_id}' (missing)"
    fir = " FIR" if (p.left_impulse_path or p.right_impulse_path) else ""
    return f"'{p.name}'{fir}"


def movie_profile(cfg: HydraConfig) -> bool:
    pc = cfg.profiles
    movies = (set(pc.input_map.values()) | {"home_theater"}) - {pc.default_id}
    return pc.enabled and pc.active_id in movies


def fixed_level(cfg: HydraConfig) -> int | None:
    """The volume (percent) in force now because the active profile fixes it, else None."""
    pc = cfg.profiles
    if not pc.enabled or pc.own_volume is None:
        return None
    p = pc.get(pc.active_id)
    if p is None or p.fixed_volume is None or cfg.volume.mode == "disabled":
        return None
    return min(p.fixed_volume, get_effective_max_volume(cfg.volume))


def hold_fixed_volume(cfg: HydraConfig) -> None:
    level = fixed_level(cfg)
    if level is not None:
        cfg.volume.current_volume = level


def set_input_live(cfg: HydraConfig, live: bool) -> bool:
    """Put the fixed volume in force, or give the user's volume back (in place). True if changed.

    It is in force only while the line input plays in a profile that has one, so streaming can
    never start at the movie level.
    """
    pc = cfg.profiles
    p = pc.get(pc.active_id)
    before = (pc.own_volume, cfg.volume.current_volume)
    if live and pc.enabled and p is not None and p.fixed_volume is not None and cfg.volume.mode != "disabled":
        if pc.own_volume is None:
            pc.own_volume = cfg.volume.current_volume
        hold_fixed_volume(cfg)
    elif pc.own_volume is not None:
        cfg.volume.current_volume = min(pc.own_volume, get_effective_max_volume(cfg.volume))
        pc.own_volume = None
    return (pc.own_volume, cfg.volume.current_volume) != before


def switch(cfg: HydraConfig, target_id: str) -> tuple[HydraConfig, list[str]]:
    """A new config with ``target_id`` active (the current settings captured into the old profile)."""
    pc = cfg.profiles
    target = pc.get(target_id)
    if target is None:
        raise ValueError(f"unknown DSP profile '{target_id}'")
    new = cfg.model_copy(deep=True)
    current = pc.get(pc.active_id)
    if current is not None:
        captured = capture(new, current)
        new.profiles.profiles = [captured if p.id == current.id else p for p in new.profiles.profiles]
    changes = apply(new, target)
    new.profiles.active_id = target_id
    return new, changes


def profile_for_input(cfg: HydraConfig, input_type: str) -> str:
    """Profile a selected line input loads: the input map, else the default profile."""
    pc = cfg.profiles
    if input_type in PROFILE_INPUTS and input_type in pc.input_map:
        return pc.input_map[input_type]
    return pc.default_id


def next_profile_id(cfg: HydraConfig) -> str:
    ids = [p.id for p in cfg.profiles.profiles]
    i = ids.index(cfg.profiles.active_id) if cfg.profiles.active_id in ids else -1
    return ids[(i + 1) % len(ids)]


def warnings(cfg: HydraConfig) -> list[str]:
    """Plain-language problems with the active profile (FIR with short blocks, ...)."""
    out: list[str] = []
    active = cfg.profiles.get(cfg.profiles.active_id)
    if active is not None and active.fixed_volume is not None:
        if cfg.volume.mode == "disabled":
            out.append(f"'{active.name}' has a fixed volume, but Volume is Disabled, so Hydra cannot set it.")
        elif active.fixed_volume > get_effective_max_volume(cfg.volume):
            out.append(
                f"'{active.name}' has a fixed volume of {active.fixed_volume}%, above the maximum volume: "
                f"{get_effective_max_volume(cfg.volume)}% is used."
            )
    mode = cfg.audio.latency_mode
    if mode != "standard":
        for bus in cfg.outputs:
            p = next((x for x in cfg.eq_presets if x.id == bus.eq_preset_id), None) if bus.eq_enabled else None
            if p is not None and (p.left_impulse_path or p.right_impulse_path):
                out.append(
                    f"{bus.name}: FIR preset '{p.name}' with the {mode} latency setting. The FIR's own delay "
                    "(half its length) still applies and short blocks cost much more CPU; use an IIR preset for video."
                )
    return out


def summary(cfg: HydraConfig, rate: int = 48000) -> str:
    """One line for logs: active profile, latency, outputs."""
    pc = cfg.profiles
    p = pc.get(pc.active_id)
    muted = [b.id for b in cfg.outputs if b.muted]
    return (
        f"profile '{p.name if p else pc.active_id}' ({pc.active_id}); latency {describe(cfg.audio.latency_mode, rate)}; "
        f"resample {'on ' + str(cfg.audio.resample_rate) + ' Hz' if cfg.audio.resample_enabled else 'off'}; "
        f"dba rear {'on' if cfg.dba.rear_output_enabled else 'off'}; muted buses: {', '.join(muted) or 'none'}"
    )


def status(cfg: HydraConfig) -> dict:
    """Compact profile state for /api/status and /ws/status (the Listen page selector)."""
    pc = cfg.profiles
    p = pc.get(pc.active_id)
    return {
        "enabled": pc.enabled,
        "active_id": pc.active_id,
        "name": p.name if p else pc.active_id,
        "latency_mode": cfg.audio.latency_mode,
        "fixed_volume": fixed_level(cfg),
        "profiles": [{"id": x.id, "name": x.name} for x in pc.profiles],
        "warnings": warnings(cfg) if pc.enabled else [],
    }
