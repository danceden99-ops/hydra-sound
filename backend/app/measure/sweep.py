"""Bass sweeps and what is worked out from their recordings.

The recording holds two channels: the microphone, and the sweep itself recorded back inside the
interface. Dividing one by the other gives the sub's response with its true arrival time, whatever
delay the software adds.
"""

from __future__ import annotations

import math

import numpy as np

from app.audio.dba_optimizer import Impulse

F_LOW, F_HIGH = 15.0, 300.0  # as far as the REW sweeps of the main speakers, so that one set serves every kind of tuning
SWEEP_S, TAIL_S = 8.0, 1.6
REF_DB = -12.0
PRE_S = 0.5  # the stored impulse response starts this long before time zero
LENGTH_S = 2.5
OUT_RATE = 12000  # plenty for bass
MATCH_BAND = (22.0, 100.0)


def ess(rate: int, seconds: float = SWEEP_S, lo: float = F_LOW, hi: float = F_HIGH) -> np.ndarray:
    """A sweep that rises evenly per octave, peak 1.0, faded at both ends."""
    n = round(rate * seconds)
    t = np.arange(n) / rate
    k = math.log(hi / lo)
    x = np.sin(2 * math.pi * lo * seconds / k * (np.exp(t * k / seconds) - 1))
    for length, part in ((min(0.4, seconds / 8), slice(None)), (min(0.06, seconds / 20), slice(None, None, -1))):
        m = round(rate * length)
        x[part][:m] *= 0.5 - 0.5 * np.cos(np.pi * np.arange(m) / m)
    return x


def noise(rate: int, seconds: float = 4.0, lo: float = 40.0, hi: float = 80.0, seed: int = 7) -> np.ndarray:
    """Steady noise between two frequencies that loops without a click, peak 1.0."""
    n = round(rate * seconds)
    f = np.fft.rfftfreq(n, 1 / rate)
    band = (f >= lo) & (f <= hi)
    spec = np.zeros(len(f), complex)
    spec[band] = np.exp(2j * np.pi * np.random.default_rng(seed).random(int(band.sum())))
    x = np.fft.irfft(spec, n)
    return x / np.abs(x).max()


def amplitude(db: float) -> float:
    return 10 ** (db / 20)


def find_start(ref: np.ndarray, sent: np.ndarray) -> int:
    """Where the reference begins in the recording. Raises when it is missing or not clean.

    The path is digital, so what comes back must be the numbers that were sent. A lost block would
    shift the rest of the sweep and spoil the result without a sign; here it shows.
    """
    n = 1 << math.ceil(math.log2(len(ref) + len(sent)))
    corr = np.fft.irfft(np.fft.rfft(ref, n) * np.conj(np.fft.rfft(sent, n)), n)[: len(ref)]
    start = int(np.argmax(corr))
    back = ref[start : start + len(sent)]
    if len(back) < len(sent):
        raise ValueError("The recording ended before the sweep did.")
    if np.abs(back - sent).max() > 1e-5:
        raise ValueError("Samples were lost during the sweep. It is measured again.")
    return start


def response(mic: np.ndarray, sent: np.ndarray, start: int, rate: int, level_db: float, correction=None) -> Impulse:
    """The sub's impulse response: microphone full scale per playback full scale.

    ``sent``: the reference as recorded back, at REF_DB. ``level_db``: how loud the sub was driven.
    ``correction``: dB to take off at each frequency (the microphone's calibration).
    """
    want = len(sent) + round(TAIL_S * rate)
    part = mic[start : start + want]
    factor = max(1, rate // OUT_RATE)
    n = 1 << math.ceil(math.log2(want + rate))
    n -= n % factor
    m, r = np.fft.rfft(part - part.mean(), n), np.fft.rfft(sent, n)
    f = np.fft.rfftfreq(n, 1 / rate)
    keep = n // factor // 2 + 1
    m, r, f = m[:keep], r[:keep], f[:keep]
    power = np.abs(r) ** 2
    h = m * np.conj(r) / (power + 1e-5 * power.max())
    # Only what the sweep contained; the rest would be divided noise.
    fade_in = np.clip((f - 0.7 * F_LOW) / (0.25 * F_LOW), 0, 1)
    fade_out = np.clip((1.3 * F_HIGH - f) / (0.3 * F_HIGH), 0, 1)
    h *= np.sin(np.pi / 2 * fade_in) ** 2 * np.sin(np.pi / 2 * fade_out) ** 2
    h *= amplitude(REF_DB - level_db)
    if correction is not None:
        h *= 10 ** (-correction(f) / 20)
    fs = rate / factor
    ir = np.fft.irfft(h * factor, n // factor) / factor
    ir = np.roll(ir, round(PRE_S * fs))[: round(LENGTH_S * fs)]
    return Impulse(ir, fs, -PRE_S)


def spectrum(ir: Impulse) -> tuple[np.ndarray, np.ndarray]:
    n = 1 << math.ceil(math.log2(len(ir.data) * 2))
    f = np.fft.rfftfreq(n, 1 / ir.fs)
    keep = f <= 500
    return f[keep], np.fft.rfft(ir.data, n)[keep] * np.exp(-2j * np.pi * f[keep] * ir.t0)


def compare(a: Impulse, b: Impulse, band: tuple[float, float] = MATCH_BAND) -> dict[str, float]:
    """How far two sweeps of the same sub differ: level (dB), time (ms), and what is left (dB below)."""
    f, ha = spectrum(a)
    _f, hb = spectrum(b)
    use = (f >= band[0]) & (f <= band[1])
    f, ha, hb = f[use], ha[use], hb[use]
    cross = hb * np.conj(ha)
    level = 10 * math.log10(float(np.sum(np.abs(hb) ** 2) / np.sum(np.abs(ha) ** 2)))
    taus = np.arange(-20.0, 20.001, 0.02)
    best = float(taus[int(np.argmax([np.real(np.sum(cross * np.exp(2j * np.pi * f * t / 1000))) for t in taus]))])
    left = hb * np.exp(2j * np.pi * f * best / 1000) / amplitude(level) - ha
    residual = 10 * math.log10(float(np.sum(np.abs(left) ** 2) / np.sum(np.abs(ha) ** 2)) + 1e-12)
    return {"level_db": round(level, 3), "delay_ms": round(best, 3), "residual_db": round(residual, 1)}


def average(sweeps: list[Impulse]) -> Impulse:
    return Impulse(np.mean([s.data for s in sweeps], axis=0), sweeps[0].fs, sweeps[0].t0)


def curve(ir: Impulse, lo: float = 15.0, hi: float = F_HIGH, per_octave: int = 24) -> tuple[list[float], list[float]]:
    """1/12-octave level curve for a graph (dB)."""
    f, h = spectrum(ir)
    centres = lo * 2 ** (np.arange(0, math.log2(hi / lo) + 1e-9, 1 / per_octave))
    out = []
    for c in centres:
        use = (f >= c * 2 ** (-1 / 24)) & (f < c * 2 ** (1 / 24))
        out.append(round(10 * math.log10(float(np.mean(np.abs(h[use]) ** 2)) + 1e-30), 2) if use.any() else None)
    return [round(float(c), 1) for c in centres], out
