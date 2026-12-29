"""What each output should play, worked out from the settings alone (the prediction of the Audio Path Check).

This is a second opinion on ``camilladsp.py``, ``multichannel.py``, ``dba_pipeline.py`` and ``mimo_play.py``: it
must not call the code that builds the CamillaDSP config, or a mistake there would approve itself. Filters are
written as the analogue prototypes that CamillaDSP's biquads are made from, not as its coefficients.

Not predicted: the headroom Hydra takes off. It has to be the same on every output, which the check measures.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
from app.audio import mimo_play, speaker
from app.audio.eq import _parse_wav_bytes
from app.config import CrossoverFilter, EQBand, EQPreset, HydraConfig, OutputBusConfig

BASS_ROLES = ("subwoofer", "woofer")


@dataclass
class Out:
    """One output channel: its response from the left and from the right input, on the grid."""

    channel: int
    bus: str
    name: str
    role: str
    left: np.ndarray
    right: np.ndarray
    boost_db: float = 0.0  # the most its filters can add, simply added up
    lfe: np.ndarray | None = None  # from the LFE input, for a line input that has one

    @property
    def size(self) -> np.ndarray:
        """How loud it can get at each frequency, with all inputs at full level."""
        return np.abs(self.left) + np.abs(self.right) + (0.0 if self.lfe is None else np.abs(self.lfe))


@dataclass
class Plan:
    outs: list[Out]
    channels: int
    quiet: dict[str, str] = field(default_factory=dict)  # output name -> why Hydra keeps it silent
    notes: list[str] = field(default_factory=list)


class Grid:
    """Frequencies ``k / seconds`` up to ``top`` Hz, for filters that run at ``rate``."""

    def __init__(self, rate: int, seconds: int, top: float) -> None:
        self.rate, self.seconds = rate, seconds
        self.f = np.arange(int(top * seconds) + 1) / seconds
        self._tan = np.tan(np.pi * np.minimum(self.f, 0.4999 * rate) / rate)

    def ones(self) -> np.ndarray:
        return np.ones(len(self.f), complex)

    def s(self, freq: float) -> np.ndarray:
        """The analogue frequency, with ``freq`` at 1 (bilinear transform, exact at ``freq``)."""
        return 1j * self._tan / math.tan(math.pi * freq / self.rate)

    def delay(self, ms: float) -> np.ndarray:
        return np.exp(-2j * np.pi * self.f * ms / 1000.0)

    # ------------------------------------------------------------ filters
    def slope(self, kind: str, order: int, freq: float, high: bool) -> np.ndarray:
        """Butterworth, or two of half the order for Linkwitz-Riley."""
        s = self.s(freq)
        if high:
            s = 1.0 / np.where(s == 0, 1e-30j, s)
        n, times = (order // 2, 2) if kind == "LinkwitzRiley" else (order, 1)
        h = self.ones()
        for k in range(n // 2):
            h /= s * s + 2 * math.sin(math.pi * (2 * k + 1) / (2 * n)) * s + 1
        if n % 2:
            h /= s + 1
        return h**times

    def band(self, b: EQBand, gain: float | None = None) -> np.ndarray:
        s, q = self.s(b.freq), b.q
        a = 10 ** ((b.gain if gain is None else gain) / 40)
        root = math.sqrt(a) / q
        if b.type == "Lowpass":
            return 1 / (s * s + s / q + 1)
        if b.type == "Highpass":
            return s * s / (s * s + s / q + 1)
        if b.type == "LowShelf":
            return a * (s * s + root * s + a) / (a * s * s + root * s + 1)
        if b.type == "HighShelf":
            return a * (a * s * s + root * s + 1) / (s * s + root * s + a)
        return (s * s + s * a / q + 1) / (s * s + s / (a * q) + 1)

    def fir(self, path: str, rate: int) -> np.ndarray:
        """At the rate the file was made for: played at another rate it does something else, and that must show."""
        taps = _fir(path)
        n = max(rate * self.seconds, 1)
        whole = np.zeros(n)
        for i in range(0, len(taps), n):
            part = taps[i : i + n]
            whole[: len(part)] += part
        h = np.fft.rfft(whole)
        return np.concatenate([h, np.zeros(max(0, len(self.f) - len(h)))])[: len(self.f)]


def _fir(path: str) -> np.ndarray:
    with open(path, "rb") as fh:
        return np.asarray(_parse_wav_bytes(fh.read(), channel_idx=0)[0], float)


def _boost(bands: list[EQBand]) -> float:
    return sum(max(0.0, b.gain) for b in bands if b.enabled and b.type not in ("Lowpass", "Highpass"))


# ---------------------------------------------------------------- the parts of an output
def _fir_ms(p: EQPreset | None) -> float:
    """When a preset's FIR lets the sound through: the peak of the impulse (the mean of left and right)."""
    if p is None:
        return 0.0
    at = [int(np.argmax(np.abs(_fir(x)))) for x in (p.left_impulse_path, p.right_impulse_path) if x]
    return 1000.0 * sum(at) / len(at) / p.impulse_sample_rate if at and p.impulse_sample_rate else 0.0


def _room(g: Grid, p: EQPreset | None, side: str) -> np.ndarray:
    h = g.ones()
    if p is None:
        return h
    for b in p.bands:
        if b.enabled and b.channel in ("both", side):
            h = h * g.band(b)
    h = h * g.delay(p.left_delay_ms if side == "left" else p.right_delay_ms)
    own, other = (p.left_impulse_path, p.right_impulse_path)[:: 1 if side == "left" else -1]
    if own:
        h = h * g.fir(own, p.impulse_sample_rate or g.rate)
    elif other:
        h = h * g.delay(_fir_ms(p))  # the side without a filter waits for the other
    return h


def _cross(g: Grid, f: CrossoverFilter, high: bool) -> np.ndarray:
    return g.slope(f.kind, f.order, f.freq, high) if f.enabled else g.ones()


def _speaker(g: Grid, bus: OutputBusConfig, side: str, delays: bool = True, room_cuts: bool = True) -> np.ndarray:
    eq = bus.speaker_eq
    if not eq.enabled:
        return g.ones()
    h = _cross(g, eq.low_cut, True)
    for b in eq.bands:
        if b.enabled and b.channel in ("both", side) and (room_cuts or not b.room_cut):
            h = h * g.band(b)
    return h * g.delay(eq.left_delay_ms if side == "left" else eq.right_delay_ms) if delays else h


def _preset(cfg: HydraConfig, bus: OutputBusConfig) -> EQPreset | None:
    found = next((p for p in cfg.eq_presets if p.id == bus.eq_preset_id), None) if bus.eq_enabled else None
    return found


# ---------------------------------------------------------------- whole boxes
def stereo(cfg: HydraConfig, g: Grid) -> Plan:
    """One stereo output (Multichannel off)."""
    bus = cfg.outputs[0]
    preset = _preset(cfg, bus)
    outs = []
    for ch, side in enumerate(("left", "right")):
        h = _room(g, preset, side) * _speaker(g, bus, side)
        zero = np.zeros_like(h)
        left, right = (h / 2, h / 2) if bus.mono else ((h, zero) if side == "left" else (zero, h))
        boost = _boost([*(preset.bands if preset else []), *bus.speaker_eq.bands]) + max(0.0, preset.impulse_peak_gain_db if preset else 0.0)
        outs.append(Out(ch, bus.id, f"{bus.name} {side}", "", left, right, boost))
    quiet = {bus.name: why} if (why := speaker.low_cut_problem(bus)) else {}
    return Plan(outs, 2, quiet)


def multichannel(cfg: HydraConfig, g: Grid, *, mimo: bool = False, tap: bool = False, source: str = "input_a", lfe: bool = False) -> Plan:
    """Multichannel on. ``mimo``: the MIMO-EQ filters play. ``tap``: the rear DBA sub has its own pair. ``source``: streamed
    music (input_a) or the line input (input_b), which can have an LFE channel for the subs that want it."""
    from app.audio.multichannel import (
        crossover_safety,  # which outputs must stay silent, not how they sound
    )

    m = cfg.mimo
    if mimo:
        cfg = mimo_play.with_room_eq(cfg, m)
    mc = cfg.multichannel
    why = {s["bus_id"]: s["reason"] for s in crossover_safety(cfg)}
    playing = [b for b in cfg.outputs if b.id in mc.matrix.get(source, [])]
    heard = [b for b in playing if b.id not in why]
    wait = {b.id: _fir_ms(_preset(cfg, b)) for b in heard}
    slowest = max(wait.values(), default=0.0)
    lead = m.lead_ms if mimo else 0.0
    filters = {(f.output, f.side): f for f in m.filters} if mimo else {}
    outs: list[Out] = []
    remote = 0
    for bus in cfg.outputs:
        first = bus.channel_offset
        if bus.transport == "aes67":
            first, remote = mc.device_channels + 2 * remote, remote + 1
        if bus not in heard:
            continue
        preset = _preset(cfg, bus)
        level = 0.0 if bus.muted else 10 ** (bus.trim_db / 20)
        boost = _boost([*(preset.bands if preset else []), *bus.speaker_eq.bands]) + max(0.0, preset.impulse_peak_gain_db if preset else 0.0)
        for ch, side in enumerate(("left", "right")):
            hp = _cross(g, bus.xo_highpass, True) if bus.crossover_role != "none" else g.ones()
            h = level * hp * _room(g, preset, side) * g.delay(slowest - wait[bus.id])
            f = filters.get((bus.id, side))
            if f is not None:  # its low-pass, delays, polarity and room cuts are in the filters
                h = h * _cross(g, speaker.WIDE_LOW_PASS, False) * _speaker(g, bus, side, delays=False, room_cuts=False)
                left, right = (h * g.fir(p, m.sample_rate) for p in (f.left_path, f.right_path))
                boost = max(boost, f.peak_db)
            elif lfe and bus.lfe and bus.crossover_role == "subwoofer":
                low = CrossoverFilter(enabled=True, order=4, freq=bus.lfe_lowpass_hz)
                h = h * _cross(g, low, False) * _speaker(g, bus, side) * g.delay(bus.delay_ms) * (-1 if bus.polarity_inverted else 1)
                zero = np.zeros_like(h)
                outs.append(Out(first + ch, bus.id, f"{bus.name} {side}", bus.crossover_role, zero, zero, boost, h))
                continue
            else:
                if bus.crossover_role != "none":
                    h = h * _cross(g, bus.xo_lowpass, False)
                h = h * _speaker(g, bus, side) * g.delay(bus.delay_ms + lead) * (-1 if bus.polarity_inverted else 1)
                zero = np.zeros_like(h)
                left, right = (h / 2, h / 2) if bus.mono else ((h, zero) if side == "left" else (zero, h))
            outs.append(Out(first + ch, bus.id, f"{bus.name} {side}", bus.crossover_role, left, right, boost))
    channels = mc.device_channels + 2 * remote
    if tap and heard:
        # The rear box has its own low-pass, so it gets everything, with the Room EQ of the front bass.
        ref = next((b for role in BASS_ROLES for b in heard if b.crossover_role == role), None) or next((b for b in heard if b.crossover_role == "none"), heard[0])
        preset = _preset(cfg, ref)
        f = filters.get((mimo_play.REAR, "both"))
        for ch, side in enumerate(("left", "right")):
            h = _room(g, preset, side) * g.delay(slowest - wait[ref.id] + (0.0 if f else lead))
            if f:
                h = h * g.fir(f.left_path if side == "left" else f.right_path, m.sample_rate)
            zero = np.zeros_like(h)
            boost = max(_boost(preset.bands) + max(0.0, preset.impulse_peak_gain_db) if preset else 0.0, f.peak_db if f else 0.0)
            outs.append(Out(channels + ch, mimo_play.REAR, f"Rear feed {side}", "", *((h, zero) if side == "left" else (zero, h)), boost))
    if tap:  # its channels are there, silent, also when no output may play
        channels += 2
    return Plan(outs, channels, {b.name: why[b.id] for b in playing if b.id in why})


def rear(cfg: HydraConfig, g: Grid) -> Plan:
    """A DBA rear box."""
    d = cfg.dba
    n = d.lowpass_slope // 6
    h = g.slope("LinkwitzRiley", n, d.lowpass_hz, False) * g.delay(d.rear_delay_ms)
    if d.subsonic_hpf_enabled:
        h = h * g.slope("LinkwitzRiley", 4, d.subsonic_hpf_hz, True)
    for b in d.peq_bands[:3]:
        if b.enabled:
            h = h * g.band(b, min(0.0, b.gain))
    h = h * (0.0 if d.rear_muted else 10 ** (d.absorption_trim_db / 20)) * (-1 if d.polarity_inverted else 1)
    zero = np.zeros_like(h)
    pairs = ((h, zero), (zero, h)) if d.stereo_dba else ((h / 2, h / 2), (h / 2, h / 2))
    return Plan([Out(ch, "rear", f"Rear sub {side}", "subwoofer", *pairs[ch], max(0.0, d.absorption_trim_db)) for ch, side in enumerate(("left", "right"))], 2)
