"""DBA delay / trim / polarity optimizer from three impulse responses.

The bass at the seat with the DBA on is the front sweep plus the rear sweep. So the rear sweep
can be delayed, scaled and inverted in software, added to each front sweep, and every setting
scored without measuring it. All three sweeps need the same acoustic timing reference and the
same volume, or the sum means nothing.

A setting is scored on two things at the seat, both averaged over the left and right front:

* how uneven the bass is (standard deviation of the 1/6-octave level, lower is better), and
* how much 20-60 Hz energy is still there after the direct sound, compared with the rear subs
  off (lower is better). Two windows count equally, 0.1-0.25 s and 0.25-0.6 s: more rear level
  keeps improving the first while it makes the second worse.
"""

from __future__ import annotations

import base64
import io
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

SEGMENT_S = (-0.5, 2.0)  # part of each impulse response that is used, around REW's time zero
BAND_HZ = (22.0, 55.0)  # where evenness is scored
DECAY_HZ = (20.0, 60.0)
DECAY_WINDOWS_S = ((0.1, 0.25), (0.25, 0.6))
HF_HZ = (500.0, 5000.0)  # a sub has next to nothing here; a main speaker does
TOP_HZ = 500.0
MIN_RATE = 1200.0  # enough for TOP_HZ
HF_RATE = 8000.0  # below this the sweep stops too early to tell a sub from a main speaker
DECAY_WEIGHT = 0.3  # score points per dB of late energy
BOOST_PENALTY = 0.02  # score points per dB of rear trim above 0 dB (excursion and headroom)
DELAY_RANGE_MS = (0.0, 45.0)
TRIM_RANGE_DB = (-6.0, 6.0)
LOW_SNR_DB = 15.0  # REW's own figure; good sweeps in a quiet room gave 23-26 dB
NEAR_SCORE = 0.1  # delays within this much of the best are "about as good"


@dataclass
class Impulse:
    """One REW impulse response: samples, rate and the time of the first sample (seconds)."""

    data: np.ndarray
    fs: float
    t0: float


def decode_impulse(payload: dict[str, Any]) -> Impulse:
    """REW's ``/impulse-response`` object: Base64 big-endian floats plus timing."""
    try:
        raw = base64.b64decode(payload["data"], validate=True)
        fs = float(payload["sampleRate"])
        t0 = float(payload["startTime"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"REW did not return an impulse response ({exc})") from exc
    if not raw or len(raw) % 4:
        raise ValueError("REW returned an empty or damaged impulse response")
    return trim_impulse(Impulse(np.frombuffer(raw, ">f4").astype(np.float64), fs, t0))


def _no_timing(label: str) -> bool:
    """REW's words for a sweep without a timing reference: "None", "No timing reference"."""
    text = label.strip().lower()
    return text in ("", "none") or text.startswith("no ")


def check_timing(payloads: dict[str, dict[str, Any]]) -> list[str]:
    """Refuse sweeps whose arrival times mean nothing (ValueError); returns warnings.

    Without a timing reference REW puts time zero at each sweep's own peak, so the rear delay
    found from such sweeps is wrong and nothing in the result shows it.
    """
    labels = {n: str(p["timingReference"] or "") for n, p in payloads.items() if "timingReference" in p}
    bad = [n for n, label in labels.items() if _no_timing(label)]
    if bad:
        which = " and ".join([", ".join(bad[:-1]), bad[-1]] if len(bad) > 1 else bad)
        raise ValueError(
            f"REW made the {which} sweep{'s' if len(bad) > 1 else ''} without a timing reference, so the rear delay "
            "cannot be worked out. In REW's Measure window set the timing to the acoustic timing reference, "
            "then take all three sweeps again."
        )
    if len(labels) < len(payloads):
        return ["This REW version does not say whether the sweeps have a timing reference. Check that all three do."]
    warnings = []
    if len({label.strip().lower() for label in labels.values()}) > 1:
        listed = ", ".join(f"{n}: {label}" for n, label in labels.items())
        warnings.append(f"The sweeps use different timing references ({listed}). Take all three with the same one.")
    offsets = [float(p.get("timingOffset") or 0.0) for p in payloads.values()]
    if max(offsets) - min(offsets) > 1e-6:
        warnings.append("The sweeps were taken with different timing offsets in REW. Take all three with the same one.")
    return warnings


def check_noise(measurements: list[dict[str, Any]], wanted: dict[str, str]) -> list[str]:
    """Warn about sweeps REW itself calls noisy. ``wanted``: sweep name -> measurement uuid."""
    warnings = []
    for name, uuid in wanted.items():
        row = next((m for m in measurements if m.get("uuid") == uuid), {})
        snr = row.get("signalToNoisedB")
        if isinstance(snr, (int, float)) and snr < LOW_SNR_DB:
            warnings.append(
                f"The {name} sweep is noisy ({snr:.0f} dB signal to noise, good ones are above 20). "
                "Sweep again in a quieter room, or a little louder."
            )
    return warnings


def trim_impulse(ir: Impulse) -> Impulse:
    # REW lowers the rate to fit the end of the sweep: 3000 Hz gave 24 kHz, 250 Hz gives far less.
    if not (MIN_RATE <= ir.fs <= 768000):
        raise ValueError(f"The sweep does not go high enough (REW gives it at {ir.fs:g} samples a second). Sweep to 250 Hz or higher")
    first = max(0, math.ceil((SEGMENT_S[0] - ir.t0) * ir.fs))
    last = min(len(ir.data), int((SEGMENT_S[1] - ir.t0) * ir.fs))
    if last - first < ir.fs * 0.6:
        raise ValueError("The impulse response is too short around REW's time zero")
    data = ir.data[first:last]
    if not np.all(np.isfinite(data)) or not np.any(data):
        raise ValueError("The impulse response is silent or not a number")
    return Impulse(np.array(data), ir.fs, ir.t0 + first / ir.fs)


class _Grid:
    """Shared low-frequency axis, smoothing and decay windows."""

    def __init__(self, fs: float):
        self.n = 1 << math.ceil(math.log2(fs * (SEGMENT_S[1] - SEGMENT_S[0] + 0.5)))
        self.fs = fs
        self.period = self.n / fs
        k = int(TOP_HZ * self.period) + 1
        self.f = np.arange(k) / self.period
        self.m = 1 << math.ceil(math.log2(4 * k))  # time signal at >= 2 kHz is plenty
        self.dt = self.period / self.m
        f_safe = np.maximum(self.f, 1e-6)
        lo, hi = DECAY_HZ
        # Zero-phase 4th-order Butterworth band-pass (magnitude squared, as filtfilt gives).
        self.decay_weight = 1.0 / (1.0 + ((f_safe**2 - lo * hi) / (f_safe * (hi - lo))) ** 8)
        self.score_bins, self.smooth = self._smoothing(*BAND_HZ, per_octave=24)

    def _smoothing(self, lo: float, hi: float, per_octave: int) -> tuple[np.ndarray, np.ndarray]:
        centres = lo * 2 ** (np.arange(0, math.log2(hi / lo), 1 / per_octave))
        matrix = np.array(
            [((self.f >= c * 2 ** (-1 / 12)) & (self.f < c * 2 ** (1 / 12))).astype(float) for c in centres]
        )
        used = np.flatnonzero(matrix.any(axis=0))
        matrix = matrix[:, used]
        return used, matrix / np.maximum(matrix.sum(axis=1, keepdims=True), 1)

    def spectrum(self, ir: Impulse) -> np.ndarray:
        if abs(ir.fs - self.fs) > 0.5:
            raise ValueError("The sweeps go up to different frequencies. Use the same range in REW for all of them")
        full = np.fft.rfft(ir.data, self.n)[: len(self.f)]
        return full * np.exp(-2j * np.pi * self.f * ir.t0)

    def unevenness(self, s: np.ndarray) -> float:
        power = self.smooth @ (np.abs(s[self.score_bins]) ** 2)
        return float(np.std(10 * np.log10(power + 1e-30)))

    def late_db(self, s: np.ndarray) -> float:
        """Late energy relative to the direct sound, dB, averaged over both decay windows."""
        y = np.fft.irfft(s * self.decay_weight, self.m)
        e = y**2
        pre = int(0.05 / self.dt)
        e = np.roll(e, pre - int(np.argmax(e)))  # the peak sits at index `pre`
        direct = e[: pre + int(0.1 / self.dt)].sum()
        windows = [
            10 * np.log10((e[pre + int(a / self.dt) : pre + int(b / self.dt)].sum() + 1e-30) / (direct + 1e-30))
            for a, b in DECAY_WINDOWS_S
        ]
        return float(np.mean(windows))


def _rear_factor(grid: _Grid, delay_ms: float, trim_db: float, inverted: bool, ref: dict) -> np.ndarray:
    """What turns the measured rear sweep into the rear sweep at these settings."""
    gain = 10 ** ((trim_db - ref["trim_db"]) / 20)
    sign = -1.0 if bool(inverted) != bool(ref["inverted"]) else 1.0
    tau = (delay_ms - ref["delay_ms"]) / 1000.0
    return sign * gain * np.exp(-2j * np.pi * grid.f * tau)


def _metrics(grid: _Grid, fronts: dict[str, np.ndarray], rear: np.ndarray | None) -> dict[str, float]:
    out: dict[str, float] = {}
    for side, front in fronts.items():
        s = front if rear is None else front + rear
        out[f"unevenness_{side}"] = grid.unevenness(s)
        out[f"late_{side}"] = grid.late_db(s)
    out["unevenness"] = (out["unevenness_left"] + out["unevenness_right"]) / 2
    out["late_db"] = (out["late_left"] + out["late_right"]) / 2
    return out


def _score(m: dict[str, float], off: dict[str, float], trim_db: float) -> float:
    return m["unevenness"] + DECAY_WEIGHT * (m["late_db"] - off["late_db"]) + BOOST_PENALTY * max(0.0, trim_db)


def _hf_db(ir: Impulse) -> float:
    spectrum = np.fft.rfft(ir.data)
    f = np.fft.rfftfreq(len(ir.data), 1 / ir.fs)
    band = (f >= HF_HZ[0]) & (f < HF_HZ[1])
    return float(10 * np.log10(np.sum(np.abs(spectrum[band]) ** 2) + 1e-30))


def _level_db(grid: _Grid, s: np.ndarray) -> float:
    return float(10 * np.log10(np.mean(np.abs(s[grid.score_bins]) ** 2) + 1e-30))


def _curve(grid: _Grid, spectra: list[np.ndarray], bins: np.ndarray, smooth: np.ndarray) -> list[float]:
    power = sum(smooth @ (np.abs(s[bins]) ** 2) for s in spectra) / len(spectra)
    return [round(float(v), 2) for v in 10 * np.log10(power + 1e-30)]


def optimize(left: Impulse, right: Impulse, rear: Impulse, ref: dict) -> dict[str, Any]:
    """Find the best rear delay, trim and polarity.

    ``ref`` holds the rear settings that were active while ``rear`` was measured:
    ``delay_ms``, ``trim_db``, ``inverted``.
    """
    grid = _Grid(left.fs)
    fronts = {"left": grid.spectrum(left), "right": grid.spectrum(right)}
    rear_s = grid.spectrum(rear)
    off = _metrics(grid, fronts, None)

    delays = np.round(np.arange(DELAY_RANGE_MS[0], DELAY_RANGE_MS[1] + 1e-9, 0.25), 2)
    trims = np.round(np.arange(TRIM_RANGE_DB[0], TRIM_RANGE_DB[1] + 1e-9, 1.5), 1)
    # A DBA rear array is inverted. Normal polarity is searched too, only to say so when it
    # would score clearly better.
    scores: dict[bool, np.ndarray] = {}
    for inverted in (True, False):
        table = np.empty((len(delays), len(trims)))
        for j, trim in enumerate(trims):
            for i, delay in enumerate(delays):
                m = _metrics(grid, fronts, rear_s * _rear_factor(grid, delay, trim, inverted, ref))
                table[i, j] = _score(m, off, trim)
        scores[inverted] = table

    def best_of(inverted: bool) -> tuple[int, int, float]:
        i, j = np.unravel_index(int(np.argmin(scores[inverted])), scores[inverted].shape)
        return int(i), int(j), float(scores[inverted][i, j])

    bi, bj, best = best_of(True)
    near = scores[True][:, bj] <= best + NEAR_SCORE
    lo = hi = bi
    while lo > 0 and near[lo - 1]:
        lo -= 1
    while hi < len(delays) - 1 and near[hi + 1]:
        hi += 1

    rec = {"rear_delay_ms": float(delays[bi]), "absorption_trim_db": float(trims[bj]), "polarity_inverted": True}
    rec_rear = rear_s * _rear_factor(grid, rec["rear_delay_ms"], rec["absorption_trim_db"], True, ref)
    ref_rear = rear_s * _rear_factor(grid, ref["delay_ms"], ref["trim_db"], ref["inverted"], ref)

    warnings: list[str] = []
    if rear.fs >= HF_RATE and _hf_db(rear) > min(_hf_db(left), _hf_db(right)) - 10:
        warnings.append(
            "The rear sweep also has a main speaker in it (strong sound above 500 Hz). Mute the mains "
            "for the rear sweep; the timing-reference speaker should only play REW's chirp."
        )
    for side, front in fronts.items():
        diff = _level_db(grid, rear_s) - _level_db(grid, front)
        if abs(diff) > 12:
            warnings.append(
                f"The rear sweep is {abs(diff):.0f} dB {'louder' if diff > 0 else 'quieter'} than the {side} "
                "front sweep. Check the volume was the same and the right speakers were muted."
            )
            break
    if bi in (0, len(delays) - 1):
        warnings.append("The best delay is at the edge of the range searched. Check the sweeps before using it.")
    if bj in (0, len(trims) - 1):
        warnings.append(
            f"The best trim is at the {'bottom' if bj == 0 else 'top'} of the range searched "
            f"({trims[bj]:+.1f} dB). Check the rear sub's own level."
        )
    if best_of(True)[2] >= -1e-9 + off["unevenness"]:
        warnings.append("No rear setting scores better than leaving the rear subs off at this seat.")

    ni, nj, normal_best = best_of(False)
    alternative = None
    if normal_best < best - 0.2:
        alternative = {
            "rear_delay_ms": float(delays[ni]),
            "absorption_trim_db": float(trims[nj]),
            "polarity_inverted": False,
        }

    bins, smooth = grid._smoothing(20.0, 120.0, per_octave=12)
    both = list(fronts.values())
    curves = {
        "freqs_hz": [round(float(20.0 * 2 ** (i / 12)), 1) for i in range(smooth.shape[0])],
        "off": _curve(grid, both, bins, smooth),
        "reference": _curve(grid, [s + ref_rear for s in both], bins, smooth),
        "predicted": _curve(grid, [s + rec_rear for s in both], bins, smooth),
    }

    def rounded(m: dict[str, float]) -> dict[str, float]:
        return {k: round(v, 2) for k, v in m.items()}

    return {
        "recommended": rec,
        "delay_range_ms": [float(delays[lo]), float(delays[hi])],
        "metrics": {
            "off": rounded(off),
            "reference": rounded(_metrics(grid, fronts, ref_rear)),
            "predicted": rounded(_metrics(grid, fronts, rec_rear)),
        },
        "reference": dict(ref),
        "alternative_normal_polarity": alternative,
        "curves": curves,
        "warnings": warnings,
    }


def verify(front: Impulse, rear: Impulse, measured: Impulse, ref: dict, applied: dict) -> dict[str, Any]:
    """Compare a sweep taken with the DBA on against what was predicted for those settings."""
    grid = _Grid(front.fs)
    f = grid.spectrum(front)
    rear_s = grid.spectrum(rear) * _rear_factor(grid, applied["delay_ms"], applied["trim_db"], applied["inverted"], ref)
    predicted = f + rear_s
    got = grid.spectrum(measured)
    bins, smooth = grid._smoothing(*BAND_HZ, per_octave=12)
    a = np.array(_curve(grid, [predicted], bins, smooth))
    b = np.array(_curve(grid, [got], bins, smooth))
    difference = float(np.sqrt(np.mean((a - b) ** 2)))
    return {
        "difference_db": round(difference, 2),
        "matches": difference <= 2.0,
        "measured": {"unevenness": round(grid.unevenness(got), 2), "late_db": round(grid.late_db(got), 2)},
        "predicted": {"unevenness": round(grid.unevenness(predicted), 2), "late_db": round(grid.late_db(predicted), 2)},
    }


# ---------------------------------------------------------------------------- saved sweeps


def save_sweeps(path: Path, sweeps: dict[str, Impulse], meta: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    arrays: dict[str, Any] = {"meta": np.array(json.dumps(meta))}
    for name, ir in sweeps.items():
        arrays[f"{name}_data"] = ir.data.astype(np.float32)
        arrays[f"{name}_time"] = np.array([ir.fs, ir.t0])
    buf = io.BytesIO()
    np.savez_compressed(buf, **arrays)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(buf.getvalue())
    tmp.replace(path)


def load_sweeps(path: Path) -> tuple[dict[str, Impulse], dict[str, Any]] | None:
    if not path.is_file():
        return None
    try:
        with np.load(path, allow_pickle=False) as z:
            meta = json.loads(str(z["meta"]))
            sweeps = {
                name: Impulse(z[f"{name}_data"].astype(np.float64), float(z[f"{name}_time"][0]), float(z[f"{name}_time"][1]))
                for name in ("left", "right", "rear")
            }
    except (OSError, KeyError, ValueError):
        return None
    return sweeps, meta
