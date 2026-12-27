"""The speaker on an output: mono sum, speaker EQ and the low-cut protection.

Speaker EQ is what a speaker needs in any room (a ported sub's Bass Optimizer curve, a tweeter's
correction for its series capacitor, delays between a pair of speakers). It is separate from Room
EQ: Room EQ, its presets and the DSP profiles never touch it.
"""

from __future__ import annotations

from app.audio.eq import cdsp_biquad, compute_max_boost_db
from app.config import (
    DEEP_BOOST_BELOW_HZ,
    DEEP_BOOST_DB,
    LOW_CUT_MIN_HZ,
    LOW_CUT_MIN_ORDER,
    CrossoverFilter,
    EQBand,
    OutputBusConfig,
)

MIXER = "hydra_mono"
# On a sub while its real low-pass is worked in elsewhere (sweeps, MIMO-EQ): high enough to leave the bass
# alone, low enough that no treble ever gets there.
WIDE_LOW_PASS = CrossoverFilter(enabled=True, kind="LinkwitzRiley", order=4, freq=600.0)
MONO_GAIN_DB = -6.0206  # (left + right) / 2: a full-scale signal on both can not clip


def _has_deep_boost(bus: OutputBusConfig) -> bool:
    eq = bus.speaker_eq
    return eq.enabled and any(
        b.enabled
        and b.gain >= DEEP_BOOST_DB
        and (b.type == "LowShelf" or (b.type == "Peaking" and b.freq < DEEP_BOOST_BELOW_HZ))
        for b in eq.bands
    )


def needs_low_cut(bus: OutputBusConfig) -> bool:
    return bus.speaker_eq.require_low_cut or _has_deep_boost(bus) or (bus.lfe and bus.crossover_role == "subwoofer")


def _cuts_low(f: CrossoverFilter) -> bool:
    return f.enabled and f.freq >= LOW_CUT_MIN_HZ and f.order >= LOW_CUT_MIN_ORDER


def low_cut_problem(bus: OutputBusConfig) -> str:
    """Why this output must stay silent, or "": it needs a low cut and has none that will do."""
    if not needs_low_cut(bus):
        return ""
    if bus.speaker_eq.enabled and _cuts_low(bus.speaker_eq.low_cut):
        return ""
    if bus.crossover_role != "none" and _cuts_low(bus.xo_highpass):
        return ""
    if bus.speaker_eq.require_low_cut:
        why = "it is marked as needing one"
    else:
        why = "its speaker EQ boosts the deep bass" if _has_deep_boost(bus) else "it plays the LFE"
    return (
        f"no low cut at {LOW_CUT_MIN_HZ:g} Hz or above, {LOW_CUT_MIN_ORDER * 6} dB/oct or steeper, "
        f"and {why}"
    )


def active(bus: OutputBusConfig | None) -> bool:
    """This output's speaker settings change the sound (so it must run through CamillaDSP)."""
    return bus is not None and (bus.mono or bus.speaker_eq.enabled or needs_low_cut(bus))


def mono_mapping(dests: tuple[int, int], first_source: int = 0) -> list[dict]:
    """Mixer mapping that puts (left + right) / 2 on both channels of a pair."""
    return [
        {
            "dest": dest,
            "sources": [{"channel": first_source + s, "gain": MONO_GAIN_DB, "inverted": False} for s in (0, 1)],
        }
        for dest in dests
    ]


def headroom_db(
    bus: OutputBusConfig,
    room_bands: list[EQBand],
    impulse_peak_db: float = 0.0,
    reserved_db: float = 0.0,
    trim_db: float = 0.0,
) -> float:
    """Extra attenuation (<= 0 dB) so that the speaker EQ's boost can not clip.

    ``reserved_db`` is what Room EQ already took; a bus that is turned down (``trim_db``) has
    that much room of its own.
    """
    eq = bus.speaker_eq
    if not eq.enabled or not any(b.enabled and b.gain > 0.0 for b in eq.bands):
        return 0.0
    bands = [*room_bands, *eq.bands]
    boost = max(compute_max_boost_db(bands, side, impulse_peak_db) for side in ("left", "right"))
    need = boost + 0.1 + min(0.0, trim_db) - reserved_db
    return -round(need, 2) if boost > 0.0 and need > 0.005 else 0.0


def stages(bus: OutputBusConfig) -> list[tuple[str, dict, list[int]]]:
    """The speaker's filters in order, as (name, CamillaDSP filter, channels of the pair)."""
    out: list[tuple[str, dict, list[int]]] = []
    eq = bus.speaker_eq
    if eq.enabled:
        f = eq.low_cut
        if f.enabled:
            params = {"type": f"{f.kind}Highpass", "freq": float(f.freq), "order": int(f.order)}
            out.append(("spk_low_cut", {"type": "BiquadCombo", "parameters": params}, [0, 1]))
        for idx, band in enumerate(eq.bands):
            gained = band.type not in ("Lowpass", "Highpass")
            if not band.enabled or (gained and abs(band.gain) < 1e-4):
                continue
            params = {"type": cdsp_biquad(band.type), "freq": float(band.freq), "q": float(band.q)}
            if gained:
                params["gain"] = float(band.gain)
            chans = [0, 1] if band.channel == "both" else ([0] if band.channel == "left" else [1])
            out.append((f"spk_band_{idx}", {"type": "Biquad", "parameters": params}, chans))
        for name, ms, ch in (("spk_delay_l", eq.left_delay_ms, 0), ("spk_delay_r", eq.right_delay_ms, 1)):
            if ms > 0.0:
                params = {"delay": float(ms), "unit": "ms", "subsample": True}
                out.append((name, {"type": "Delay", "parameters": params}, [ch]))
    if low_cut_problem(bus):
        out.append(("spk_protect", {"type": "Gain", "parameters": {"gain": -80.0, "mute": True}}, [0, 1]))
    return out
