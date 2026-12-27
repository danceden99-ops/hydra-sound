"""The receiver's EQ next to Hydra's, for movies: what a sound that goes through both gets.

The receiver's front pre-outs feed Hydra's main speakers, subwoofers and rear sub; its subwoofer
pre-out feeds the outputs that play the LFE. Only EQ is compared: crossovers, levels and delays are
not. Nothing here changes a setting.
"""

from __future__ import annotations

from typing import Any

from app.audio import interfaces, multichannel
from app.audio import profiles as dsp_profiles
from app.audio.eq import biquad_magnitude_db
from app.config import EQBand, EQPreset, HydraConfig

LINE_INPUT = "input_b"
LFE_PORTS = {j.id for i in interfaces.CATALOG for j in i.inputs if j.lfe}
PER_OCTAVE = 12
FREQS = [round(20.0 * 2 ** (i / PER_OCTAVE), 1) for i in range(int(PER_OCTAVE * 9.97) + 1)]  # 20 Hz to 20 kHz
NOTICE_DB = 1.0  # smaller than this is not worth a line


def response(bands: list[dict]) -> list[float]:
    total = [0.0] * len(FREQS)
    for b in bands:
        one = biquad_magnitude_db(b.get("type", "Peaking"), b["freq"], b["gain"], b["q"], FREQS, fs=96000.0)
        total = [a + v for a, v in zip(total, one, strict=True)]
    return [round(v, 2) for v in total]


def overlaps(first: list[float], second: list[float]) -> list[dict[str, Any]]:
    """Ranges where both change the level by ``NOTICE_DB`` or more: the same way ("add up") or
    against each other ("oppose")."""
    out: list[dict[str, Any]] = []
    open_: dict[str, Any] | None = None
    for f, a, b in zip(FREQS, first, second, strict=True):
        kind = None
        if abs(a) >= NOTICE_DB and abs(b) >= NOTICE_DB:
            kind = "add" if a * b > 0 else "oppose"
        if open_ and open_["kind"] != kind:
            open_ = None
        if kind is None:
            continue
        if open_ is None:
            open_ = {"kind": kind, "from_hz": f, "to_hz": f, "first_db": a, "second_db": b}
            out.append(open_)
        open_["to_hz"] = f
        if abs(a + b if kind == "add" else a - b) > abs(open_["first_db"] + open_["second_db"] if kind == "add" else open_["first_db"] - open_["second_db"]):
            open_["first_db"], open_["second_db"] = a, b
    return out


def _bands(bands: list[EQBand], channel: str) -> list[dict]:
    return [
        {"type": b.type, "freq": b.freq, "gain": b.gain, "q": b.q}
        for b in bands
        if b.enabled and b.channel in ("both", channel) and b.type in ("Peaking", "LowShelf", "HighShelf") and abs(b.gain) > 0.05
    ]


def _is_fir(preset: EQPreset | None) -> bool:
    return bool(preset and (preset.left_impulse_path or preset.right_impulse_path))


def _output(name: str, speaker: list[EQBand], preset: EQPreset | None) -> list[dict]:
    """One entry, or two where left and right differ."""
    fir = _is_fir(preset)
    room = [] if preset is None or fir else preset.bands
    sides = {s: _bands(speaker, s) + _bands(room, s) for s in ("left", "right")}
    note = f"FIR filter {preset.name}: not part of the numbers or the graph." if fir else ""
    pairs = [(name, sides["left"])] if sides["left"] == sides["right"] else [(f"{name}, left", sides["left"]), (f"{name}, right", sides["right"])]
    return [{"name": n, "bands": b, "response": response(b), "note": note} for n, b in pairs]


def movie_settings(cfg: HydraConfig) -> tuple[HydraConfig, str, list[str]]:
    """The settings the movie profile plays with, its name, and what to know about them."""
    live = cfg.model_copy(deep=True)
    pc = live.profiles
    if not pc.enabled:
        return live, "", ["DSP profiles are off, so Hydra's EQ is the same for music and movies."]
    others = [p for p in pc.profiles if p.id != pc.default_id]
    active = next((p for p in others if p.id == pc.active_id), None)
    if active:
        return live, active.name, []
    stored = next((p for p in others if p.captured), None)
    if stored is None:
        return live, "", ["No movie profile has been used yet, so these are the settings in use now."]
    dsp_profiles.apply(live, stored)
    return live, stored.name, []


def build(cfg: HydraConfig, ypao: dict[str, Any]) -> dict[str, Any]:
    c, profile, notes = movie_settings(cfg)
    line = c.renderers.usb_input
    front: list[dict] = []
    lfe: list[dict] = []
    if c.multichannel.enabled:
        routed = set(multichannel.routed_bus_ids(c, LINE_INPUT)) or {b.id for b in c.outputs}
        has_lfe = line.input_port in LFE_PORTS
        for bus in c.outputs:
            if bus.id not in routed or bus.muted or bus.crossover_role == "tweeter":
                continue
            speaker = bus.speaker_eq.bands if bus.speaker_eq.enabled else []
            plays_lfe = has_lfe and bus.lfe and bus.crossover_role == "subwoofer"
            (lfe if plays_lfe else front).extend(_output(bus.name, speaker, multichannel.bus_preset(c, bus)))
    else:
        front.extend(_output("Main output", [], c.eq.get_active_preset()))
    if c.dba.enabled and c.dba.rear_output_enabled:
        front.extend(_output("Rear DBA sub", c.dba.peq_bands, None))
    if not line.enabled:
        notes.append("Hydra's line input is off, so the receiver's sound does not go through Hydra now. The numbers show what would happen if it did.")

    channels = ypao.get("channels") or {}

    def path(pid: str, label: str, receiver: list[tuple[str, str]], outputs: list[dict]) -> dict:
        theirs = [{"name": name, "bands": channels[ch], "response": response(channels[ch])} for ch, name in receiver if ch in channels]
        found = []
        for y in theirs:
            for o in outputs:
                for r in overlaps(y["response"], o["response"]):
                    found.append({"receiver": y["name"], "output": o["name"], **r})
        return {"id": pid, "label": label, "receiver": theirs, "hydra": outputs, "overlaps": found}

    paths = [path("front", "Front left and right", [("Front_L", "Receiver front left"), ("Front_R", "Receiver front right")], front)]
    if lfe:
        paths.append(path("lfe", "LFE (subwoofer pre-out)", [("Subwoofer_1", "Receiver subwoofer")], lfe))

    warnings = []
    if ypao.get("eq_type") == "Manual":
        warnings.append("The receiver's EQ type is Manual. If you meant to keep YPAO's result with no EQ on the front speakers, choose Front.")
    if ypao.get("ypao_volume") not in ("", None, "Off"):
        warnings.append("YPAO Volume is on. It changes the bass with the volume setting: switch it off while you measure or compare.")
    for key, label in (("adaptive_drc", "Adaptive DRC"), ("extra_bass", "Extra Bass")):
        if ypao.get(key) not in ("", None, "Off"):
            warnings.append(f"{label} is on. Switch it off for calibration.")
    if lfe and ypao.get("subwoofer_1") == "None":
        warnings.append("Hydra has outputs that play the LFE, but the receiver's Subwoofer 1 is set to None in this pattern, so there is no LFE.")
    if ypao.get("front_size") == "Small":
        warnings.append("The receiver's front speakers are set to Small, so their bass goes to the subwoofer output. Set them to Large.")
    return {"profile": profile, "freqs_hz": FREQS, "paths": paths, "warnings": warnings, "notes": notes}
