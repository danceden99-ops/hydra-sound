"""Two calculations on REW sweeps, without REW and without Hydra's settings:

``repeat``: do two sweeps of the same thing agree? REW's sweeps of 2026-12-27 repeat within 0.01 ms and
0.1 dB when nothing moves. The rear sub over the network moved by 0.44 ms once, and one sweep had failed.

``aligned``: which delay, polarity and level did REW's Alignment Tool give measurement B? Read from the sum
that the tool made, not from its number: |S|\u00b2 = p|A|\u00b2 + q|B|\u00b2 + 2r Re(A* B e^-jwt) holds for one delay only, so the
sum proves unit, sign and polarity. (REW 5.40 beta was seen writing another delay in the notes than the user typed.)
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from app.audio.dba_optimizer import Impulse

POINTS = 1200
LOUD_DB = 25.0  # parts further below the loudest are noise
REPEAT_MS, REPEAT_DB, REPEAT_SHAPE_DB = 0.1, 0.5, 1.5
SAME_THING = 0.9  # how alike two sweeps of the same speaker are at least
REACH_MS = 60.0  # the largest delay looked for in an aligned sum
PROVEN_DB = -40.0  # REW calculates the sum, so the right delay fits it far better than any other sweep would
CLOSE_DB = -25.0  # enough when the notes name the same delay


def spectrum_at(ir: Impulse, f: np.ndarray) -> np.ndarray:
    n = 1 << math.ceil(math.log2(len(ir.data) * 2))
    grid = np.fft.rfftfreq(n, 1 / ir.fs)
    peak = ir.t0 + int(np.argmax(np.abs(ir.data))) / ir.fs  # around the pulse the phase turns slowly
    h = np.fft.rfft(ir.data, n) * np.exp(-2j * np.pi * grid * (ir.t0 - peak))
    return (np.interp(f, grid, h.real) + 1j * np.interp(f, grid, h.imag)) * np.exp(-2j * np.pi * f * peak)


def _db(x: float) -> float:
    return 10 * math.log10(max(x, 1e-30))


def repeat(a: Impulse, b: Impulse, lo: float, hi: float) -> dict[str, Any]:
    """``b`` against the earlier ``a``: later by ms, louder by dB, and how far the curves differ in shape."""
    if hi < lo * 1.5:
        raise ValueError("The two sweeps have too little in common.")
    f = np.geomspace(lo, hi, POINTS)
    x, y = spectrum_at(a, f), spectrum_at(b, f)
    cross = y * np.conj(x)
    size = float(np.sum(np.abs(cross))) or 1e-30

    def fit(taus: np.ndarray) -> tuple[float, float]:
        v = np.real(np.exp(2j * np.pi * np.outer(taus / 1000, f)) @ cross) / size
        i = int(np.argmax(np.abs(v)))
        return float(taus[i]), float(v[i])

    coarse, _ = fit(np.arange(-20.0, 20.001, 0.02))
    ms, like = fit(coarse + np.arange(-0.03, 0.0301, 0.001))
    level = _db(float(np.mean(np.abs(y) ** 2) / np.mean(np.abs(x) ** 2)))
    centres = np.geomspace(lo * 1.06, hi / 1.06, max(6, int(12 * math.log2(hi / lo))))
    bands = [(f > c / 1.03) & (f < c * 1.03) for c in centres]
    pa = np.array([_db(float(np.mean(np.abs(x[u]) ** 2))) for u in bands])
    pb = np.array([_db(float(np.mean(np.abs(y[u]) ** 2))) for u in bands])
    apart = np.abs(pb - pa - level)[pa > pa.max() - LOUD_DB]
    shape = float(np.percentile(apart, 90))
    return {
        "ms": round(ms, 3),
        "db": round(level, 2),
        "shape_db": round(shape, 2),
        "inverted": like < 0,
        "same": abs(like) >= SAME_THING,
        "good": like >= SAME_THING and abs(ms) <= REPEAT_MS and abs(level) <= REPEAT_DB and shape <= REPEAT_SHAPE_DB,
    }


def aligned(a: Impulse, b: Impulse, total: Impulse, lo: float, hi: float) -> dict[str, Any]:
    """The delay (ms, positive: later), polarity and level that B has in ``total`` = A + B, against A."""
    if hi < lo * 1.5:
        raise ValueError("The two sweeps have too little in common.")
    f = np.geomspace(lo, hi, POINTS)
    x, y, s = (spectrum_at(ir, f) for ir in (a, b, total))
    weight = 1 / (np.abs(x) ** 2 + np.abs(y) ** 2 + 1e-30)
    p, q, want = np.abs(x) ** 2 * weight, np.abs(y) ** 2 * weight, np.abs(s) ** 2 * weight
    cross = 2 * np.conj(x) * y * weight
    # p and q do not depend on the delay: take them out once, then each delay is one projection.
    base, _ = np.linalg.qr(np.stack([p, q], axis=1))
    rest = want - base @ (base.T @ want)

    def left(taus: np.ndarray) -> np.ndarray:
        out = np.empty(len(taus))
        for k in range(0, len(taus), 500):
            c = np.real(cross * np.exp(-2j * np.pi * np.outer(taus[k : k + 500] / 1000, f)))
            c -= (c @ base) @ base.T
            power = np.sum(c**2, axis=1) + 1e-30
            out[k : k + 500] = np.sum(rest**2) - (c @ rest) ** 2 / power
        return np.maximum(out, 0.0) / float(np.sum(want**2))

    step = min(0.05, 100.0 / hi)  # ms; a tenth of the shortest period
    taus = np.arange(-REACH_MS, REACH_MS + step / 2, step)
    error = left(taus)
    best = taus[int(np.argmin(error))]
    for width in (step, step / 20, step / 400):
        fine = best + np.linspace(-width, width, 81)
        e = left(fine)
        best = float(fine[int(np.argmin(e))])
    miss = _db(float(e.min()))
    c = np.real(cross * np.exp(-2j * np.pi * f * best / 1000))
    (pa, pb, r), *_ = np.linalg.lstsq(np.stack([p, q, c], axis=1), want, rcond=None)
    fair = pa > 0 and pb > 0 and abs(abs(r) / math.sqrt(max(pa * pb, 1e-30)) - 1) < 0.05
    return {
        "delay_ms": round(best, 3) + 0.0,
        "inverted": bool(r < 0),
        "gain_db": round(_db(float(pb / pa)), 2) + 0.0 if fair else None,
        "miss_db": round(miss, 1),
        "proven": bool(fair and miss <= PROVEN_DB),
        "close": bool(fair and miss <= CLOSE_DB),
    }
