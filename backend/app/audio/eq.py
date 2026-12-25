"""REW & rePhase Parsers, Psychoacoustic Auto-EQ Solver, and FIR Impulse Utilities."""

from __future__ import annotations

import cmath
import math
import os
import re
import struct
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    import numpy as np

from app.config import EQBand

_REW_LINE_RE = re.compile(
    r"Filter\s+\d+\s*:\s*(ON|OFF)\s+(PK|LS|HS|LP|HP|LPQ|HPQ)\s+Fc\s+([\d.,]+)\s*Hz"
    r"(?:\s+Gain\s+([+-]?[\d.,]+)\s*dB)?(?:\s+Q\s+([\d.,]+))?",
    re.IGNORECASE,
)

_REW_TYPE_MAP = {
    "PK": "Peaking",
    "LS": "LowShelf",
    "HS": "HighShelf",
    "LP": "Lowpass",
    "LPQ": "Lowpass",
    "HP": "Highpass",
    "HPQ": "Highpass",
}


# CamillaDSP spells these two differently from Hydra's settings.
_CDSP_TYPES = {"LowShelf": "Lowshelf", "HighShelf": "Highshelf"}
_FROM_CDSP = {v: k for k, v in _CDSP_TYPES.items()}


def cdsp_biquad(band_type: str) -> str:
    """The name of a band's type in a CamillaDSP config."""
    return _CDSP_TYPES.get(band_type, band_type)


def default_impulses_dir() -> Path:
    cfg_env = os.environ.get("HYDRA_CONFIG_PATH")
    if cfg_env:
        return Path(cfg_env).parent / "impulses"
    etc_dir = Path("/etc/hydrasound")
    if etc_dir.exists() and os.access(etc_dir, os.W_OK):
        return etc_dir / "impulses"
    return Path(__file__).resolve().parents[2] / "data" / "impulses"


def _to_float(val: str) -> float:
    return float(val.replace(",", ".").strip())


def parse_rew_filter_text(text: str, channel: str = "both") -> list[EQBand]:
    """Parse REW 'Export filter settings as text' lines into validated EQBand objects."""
    bands: list[EQBand] = []
    for line in text.splitlines():
        m = _REW_LINE_RE.search(line.strip())
        if not m:
            continue
        state, code, freq_s, gain_s, q_s = m.groups()
        btype = _REW_TYPE_MAP.get(code.upper())
        if not btype:
            continue
        freq = max(10.0, min(24000.0, _to_float(freq_s)))
        gain = max(-24.0, min(12.0, _to_float(gain_s))) if gain_s is not None else 0.0
        q = max(0.1, min(25.0, _to_float(q_s))) if q_s is not None else 0.707
        if btype in ("Lowpass", "Highpass"):
            gain = 0.0
        bands.append(
            EQBand(
                channel=channel,  # type: ignore[arg-type]
                type=btype,  # type: ignore[arg-type]
                freq=round(freq, 2),
                gain=round(gain, 2),
                q=round(q, 3),
                enabled=(state.upper() == "ON"),
            )
        )
    return bands


def parse_rew_camilladsp_yaml(text: str, channel: str = "both") -> list[EQBand]:
    """Parse REW CamillaDSP YAML export into validated EQBand objects."""
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        return []
    filters = data.get("filters")
    if not isinstance(filters, dict):
        return []
    bands: list[EQBand] = []
    for fdef in filters.values():
        if not isinstance(fdef, dict) or fdef.get("type") != "Biquad":
            continue
        params = fdef.get("parameters")
        if not isinstance(params, dict):
            continue
        btype = str(params.get("type", ""))
        btype = _FROM_CDSP.get(btype, btype)
        if btype in ("LowpassFO", "Lowpass"):
            btype = "Lowpass"
        elif btype in ("HighpassFO", "Highpass"):
            btype = "Highpass"
        elif btype not in ("Peaking", "LowShelf", "HighShelf"):
            continue
        freq = float(params.get("freq", 1000.0))
        gain = float(params.get("gain", 0.0)) if btype not in ("Lowpass", "Highpass") else 0.0
        q_raw = params.get("q")
        if q_raw is None:
            q_raw = 0.707
        bands.append(
            EQBand(
                channel=channel,  # type: ignore[arg-type]
                type=btype,  # type: ignore[arg-type]
                freq=round(max(10.0, min(24000.0, freq)), 2),
                gain=round(max(-24.0, min(12.0, gain)), 2),
                q=round(max(0.1, min(25.0, float(q_raw))), 3),
                enabled=True,
            )
        )
    return bands


def parse_rew_measurement(text: str) -> tuple[list[float], list[float]]:
    """Parse REW measurement .txt/.frd (Freq SPL [Phase]) skipping * / # comments."""
    pairs: dict[float, float] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("*", "#")):
            continue
        parts = re.split(r"[\s,;]+", line)
        if len(parts) < 2:
            continue
        try:
            f = _to_float(parts[0])
            s = _to_float(parts[1])
        except ValueError:
            continue
        if 10.0 <= f <= 24000.0 and math.isfinite(s) and f not in pairs:
            pairs[f] = s
    if len(pairs) < 8:
        raise ValueError("Measurement file must contain at least 8 valid Frequency/SPL rows.")
    sorted_freqs = sorted(pairs.keys())
    return sorted_freqs, [pairs[f] for f in sorted_freqs]


def downsample_curve_for_preview(
    freqs: Iterable[float], spl: Iterable[float], n_points: int = 160
) -> tuple[list[float], list[float]]:
    """Interpolate a measurement curve onto compact log-spaced points for JSON storage."""
    import numpy as np

    f_arr = np.asarray(list(freqs), dtype=np.float64)
    s_arr = np.asarray(list(spl), dtype=np.float64)
    f_min = max(20.0, float(f_arr[0]))
    f_max = min(20000.0, float(f_arr[-1]))
    if f_max <= f_min:
        f_min, f_max = 20.0, 20000.0
    grid = np.geomspace(f_min, f_max, n_points)
    interp = np.interp(np.log10(grid), np.log10(f_arr), s_arr)
    return [round(float(x), 2) for x in grid], [round(float(y), 2) for y in interp]


def target_curve_db(freqs_hz: Iterable[float], target: str = "harman") -> list[float]:
    """Return relative target response (dB) at freqs_hz."""
    freqs_list = list(freqs_hz)
    if target == "flat":
        return [0.0 for _ in freqs_list]
    out: list[float] = []
    denom = math.log10(20000.0) - math.log10(1000.0)
    for f in freqs_list:
        fc = max(20.0, min(20000.0, float(f)))
        log_f = math.log10(fc)
        bass = 4.5 / (1.0 + math.exp((log_f - math.log10(110.0)) / 0.14))
        t_pos = max(0.0, min(1.0, (log_f - math.log10(1000.0)) / denom))
        out.append(bass - 1.5 * t_pos)
    return out


def _variable_octave_smooth(freqs: np.ndarray, spl: np.ndarray) -> np.ndarray:
    """Apply 1/12-oct (<250 Hz), 1/6-oct (250-2k Hz), and 1/3-oct (>2k Hz) smoothing."""
    import numpy as np

    log2_f = np.log2(freqs)
    out = np.empty_like(spl)
    for i, f in enumerate(freqs):
        if f < 250.0:
            half_bw = 1.0 / 24.0
        elif f <= 2000.0:
            half_bw = 1.0 / 12.0
        else:
            half_bw = 1.0 / 6.0
        weights = np.exp(-0.5 * ((log2_f - log2_f[i]) / half_bw) ** 2)
        out[i] = float(np.sum(weights * spl) / np.sum(weights))
    return out


def biquad_magnitude_db(
    btype: str, freq: float, gain_db: float, q: float, freqs_hz: Iterable[float], fs: float = 48000.0
) -> list[float]:
    """Compute Audio-EQ-Cookbook biquad magnitude response in dB."""
    freqs_list = list(freqs_hz)
    f0 = min(freq, fs * 0.49)
    w0 = 2.0 * math.pi * f0 / fs
    cos_w0 = math.cos(w0)
    sin_w0 = math.sin(w0)
    alpha = sin_w0 / (2.0 * max(0.1, q))
    A = 10.0 ** (gain_db / 40.0)

    if btype == "Peaking":
        b0 = 1.0 + alpha * A
        b1 = -2.0 * cos_w0
        b2 = 1.0 - alpha * A
        a0 = 1.0 + alpha / A
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha / A
    elif btype == "LowShelf":
        two_sqrt_a_alpha = 2.0 * math.sqrt(A) * alpha
        b0 = A * ((A + 1.0) - (A - 1.0) * cos_w0 + two_sqrt_a_alpha)
        b1 = 2.0 * A * ((A - 1.0) - (A + 1.0) * cos_w0)
        b2 = A * ((A + 1.0) - (A - 1.0) * cos_w0 - two_sqrt_a_alpha)
        a0 = (A + 1.0) + (A - 1.0) * cos_w0 + two_sqrt_a_alpha
        a1 = -2.0 * ((A - 1.0) + (A + 1.0) * cos_w0)
        a2 = (A + 1.0) + (A - 1.0) * cos_w0 - two_sqrt_a_alpha
    elif btype == "HighShelf":
        two_sqrt_a_alpha = 2.0 * math.sqrt(A) * alpha
        b0 = A * ((A + 1.0) + (A - 1.0) * cos_w0 + two_sqrt_a_alpha)
        b1 = -2.0 * A * ((A - 1.0) + (A + 1.0) * cos_w0)
        b2 = A * ((A + 1.0) + (A - 1.0) * cos_w0 - two_sqrt_a_alpha)
        a0 = (A + 1.0) - (A - 1.0) * cos_w0 + two_sqrt_a_alpha
        a1 = 2.0 * ((A - 1.0) - (A + 1.0) * cos_w0)
        a2 = (A + 1.0) - (A - 1.0) * cos_w0 - two_sqrt_a_alpha
    elif btype == "Lowpass":
        b0 = (1.0 - cos_w0) / 2.0
        b1 = 1.0 - cos_w0
        b2 = (1.0 - cos_w0) / 2.0
        a0 = 1.0 + alpha
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha
    elif btype == "Highpass":
        b0 = (1.0 + cos_w0) / 2.0
        b1 = -(1.0 + cos_w0)
        b2 = (1.0 + cos_w0) / 2.0
        a0 = 1.0 + alpha
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha
    else:
        return [0.0 for _ in freqs_list]

    out: list[float] = []
    f_cap = fs * 0.495
    for f in freqs_list:
        w = 2.0 * math.pi * max(1.0, min(f_cap, float(f))) / fs
        z_inv = cmath.rect(1.0, -w)
        z_inv2 = z_inv * z_inv
        num = b0 + b1 * z_inv + b2 * z_inv2
        den = a0 + a1 * z_inv + a2 * z_inv2
        mag = max(abs(num / den), 1e-9)
        out.append(20.0 * math.log10(mag))
    return out


def evaluate_bands_db(
    bands: Iterable[EQBand], channel: str, freqs_hz: Iterable[float], fs: float = 48000.0
) -> list[float]:
    """Sum enabled biquad magnitude responses (dB) for a given channel."""
    freqs_list = list(freqs_hz)
    total = [0.0] * len(freqs_list)
    for b in bands:
        if not b.enabled:
            continue
        if b.channel not in ("both", channel):
            continue
        resp = biquad_magnitude_db(b.type, b.freq, b.gain, b.q, freqs_list, fs=fs)
        for i, val in enumerate(resp):
            total[i] += val
    return total


def compute_max_boost_db(
    bands: Iterable[EQBand], channel: str, impulse_peak_db: float = 0.0
) -> float:
    """Return worst-case positive boost (dB) across 20 Hz - 20 kHz for headroom pre-gain."""
    band_list = list(bands)
    grid = [20.0 * (1000.0 ** (i / 399.0)) for i in range(400)]
    for b in band_list:
        if b.enabled and b.channel in ("both", channel) and b.freq > 0.0:
            grid.append(float(b.freq))
    total_db = evaluate_bands_db(band_list, channel, grid)
    biquad_peak = max([0.0] + total_db)
    return round(biquad_peak + max(0.0, float(impulse_peak_db)), 2)


def auto_eq_from_measurement(
    freqs: Iterable[float],
    spl: Iterable[float],
    target_curve: str = "harman",
    channel: str = "both",
    max_bands: int = 10,
) -> tuple[list[EQBand], list[float], list[float]]:
    """Generate cut-biased, null-safe Peaking Biquad filters from a REW measurement."""
    try:
        import numpy as np
    except ImportError as exc:
        raise ValueError(
            "numpy is required for Auto-EQ calculation. Run: /opt/hydrasound/venv/bin/pip install numpy"
        ) from exc

    f_arr = np.asarray(list(freqs), dtype=np.float64)
    s_arr = np.asarray(list(spl), dtype=np.float64)
    grid = np.geomspace(20.0, 20000.0, 220)
    raw_interp = np.interp(np.log10(grid), np.log10(f_arr), s_arr)
    smoothed = _variable_octave_smooth(grid, raw_interp)
    target = np.asarray(target_curve_db(grid, target_curve), dtype=np.float64)

    # Align target to midrange (300 Hz - 2 kHz)
    mid_mask = (grid >= 300.0) & (grid <= 2000.0)
    if np.any(mid_mask):
        offset = float(np.median(smoothed[mid_mask] - target[mid_mask]))
    else:
        offset = float(np.median(smoothed - target))
    aligned_target = target + offset
    residual = smoothed - aligned_target  # positive = peak to cut, negative = dip

    # Mask out narrow deep cancellations (dips deeper than -6 dB)
    active_mask = (grid >= 25.0) & (grid <= 16000.0)
    null_mask = residual < -6.0
    weights = np.where(active_mask & ~null_mask, 1.0, 0.0)
    # Give slightly higher priority to bass/low-mid room modes (25 - 500 Hz)
    weights = np.where(grid <= 500.0, weights * 1.4, weights)

    bands: list[EQBand] = []
    q_candidates = (1.2, 2.0, 3.5, 6.0, 9.0)
    current_err = residual.copy()

    for _ in range(max_bands):
        weighted_err = current_err * weights
        idx = int(np.argmax(np.abs(weighted_err)))
        peak_err = float(current_err[idx])
        if abs(peak_err) < 1.0:
            break
        fc = float(grid[idx])
        if peak_err > 0:
            # Cut resonant peak
            target_gain = max(-12.0, -peak_err)
            q_choices = q_candidates
        else:
            # Cap positive boosts at <= +3.0 dB and Q <= 2.0
            target_gain = min(3.0, -peak_err)
            q_choices = (1.0, 1.5, 2.0)

        best_score = float(np.sum((current_err ** 2) * weights))
        best_band: EQBand | None = None
        best_resp: np.ndarray | None = None

        for q in q_choices:
            resp = np.asarray(biquad_magnitude_db("Peaking", fc, target_gain, q, grid), dtype=np.float64)
            cand_err = current_err + resp
            score = float(np.sum((cand_err ** 2) * weights))
            if score < best_score:
                best_score = score
                best_band = EQBand(
                    channel=channel,  # type: ignore[arg-type]
                    type="Peaking",
                    freq=round(fc, 1),
                    gain=round(target_gain, 2),
                    q=round(q, 2),
                    enabled=True,
                )
                best_resp = resp

        if best_band is None or best_resp is None:
            break
        bands.append(best_band)
        current_err = current_err + best_resp

    bands.sort(key=lambda b: b.freq)
    preview_f, preview_s = downsample_curve_for_preview(grid, smoothed - offset, n_points=160)
    return bands, preview_f, preview_s


def _parse_wav_bytes(raw: bytes, channel_idx: int = 0) -> tuple[np.ndarray, int]:
    """Decode PCM (16/24/32-bit) or IEEE float (32/64-bit) WAV bytes into float64 taps."""
    import numpy as np
    if len(raw) < 44 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise ValueError("Invalid WAV header.")

    pos = 12
    audio_fmt = 1
    channels = 1
    sample_rate = 44100
    bits_per_sample = 32
    data_bytes = b""

    while pos + 8 <= len(raw):
        chunk_id = raw[pos : pos + 4]
        chunk_size = struct.unpack_from("<I", raw, pos + 4)[0]
        pos += 8
        chunk_data = raw[pos : pos + chunk_size]
        pos += chunk_size + (chunk_size & 1)
        if chunk_id == b"fmt " and len(chunk_data) >= 16:
            audio_fmt, channels, sample_rate, _, _, bits_per_sample = struct.unpack_from(
                "<HHIIHH", chunk_data, 0
            )
            if audio_fmt == 0xFFFE and len(chunk_data) >= 26:
                audio_fmt = struct.unpack_from("<H", chunk_data, 24)[0]
        elif chunk_id == b"data":
            data_bytes = chunk_data
            break

    if not data_bytes:
        raise ValueError("WAV file contains no audio data chunk.")

    if audio_fmt == 3:
        if bits_per_sample == 32:
            arr = np.frombuffer(data_bytes, dtype="<f4").astype(np.float64)
        elif bits_per_sample == 64:
            arr = np.frombuffer(data_bytes, dtype="<f8").astype(np.float64)
        else:
            raise ValueError(f"Unsupported float WAV bit depth: {bits_per_sample}")
    elif audio_fmt == 1:
        if bits_per_sample == 16:
            arr = np.frombuffer(data_bytes, dtype="<i2").astype(np.float64) / 32768.0
        elif bits_per_sample == 32:
            arr = np.frombuffer(data_bytes, dtype="<i4").astype(np.float64) / 2147483648.0
        elif bits_per_sample == 24:
            n_samples = len(data_bytes) // 3
            raw_u8 = np.frombuffer(data_bytes[: n_samples * 3], dtype=np.uint8).reshape(-1, 3)
            vals = (
                raw_u8[:, 0].astype(np.int32)
                | (raw_u8[:, 1].astype(np.int32) << 8)
                | (raw_u8[:, 2].astype(np.int32) << 16)
            )
            vals = np.where(vals & 0x800000, vals - 0x1000000, vals)
            arr = vals.astype(np.float64) / 8388608.0
        else:
            raise ValueError(f"Unsupported PCM WAV bit depth: {bits_per_sample}")
    else:
        raise ValueError(f"Unsupported WAV format tag: {audio_fmt}")

    if channels > 1:
        use_ch = min(max(0, channel_idx), channels - 1)
        arr = arr[use_ch::channels]
    return arr, int(sample_rate)


def _write_float32_wav(path: Path, taps: np.ndarray, sample_rate: int) -> None:
    """Write mono 32-bit IEEE float WAV impulse file for CamillaDSP Conv."""
    import numpy as np
    path.parent.mkdir(parents=True, exist_ok=True)
    f32 = np.asarray(taps, dtype="<f4")
    pcm_bytes = f32.tobytes()
    data_size = len(pcm_bytes)
    byte_rate = sample_rate * 4
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        3,  # IEEE float
        1,  # mono
        sample_rate,
        byte_rate,
        4,  # block align
        32,
        b"data",
        data_size,
    )
    path.write_bytes(header + pcm_bytes)


class ImpulseFormatError(ValueError):
    """A FIR impulse file problem with a stable code and a user-facing fix."""

    def __init__(self, code: str, message: str, fix: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.fix = fix


def _parse_text_taps(raw: bytes) -> np.ndarray:
    """Parse a one-tap-per-line text impulse (rePhase / DecayCore / miniDSP style).

    Raises ImpulseFormatError with a readable message instead of a bare float() error.
    """
    import numpy as np

    text = raw.decode("utf-8", errors="replace")
    rows: list[list[str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        s = line.strip()
        if not s or s.startswith(("*", "#")):
            continue
        low = s.lower()
        if re.match(r"filter\s+\d+\s*:", low) or "biquad" in low or re.search(r"\bb0\s*=", low):
            raise ImpulseFormatError(
                "not_fir_text",
                f"Line {lineno} looks like EQ filter text (REW filters or miniDSP biquads), not FIR taps.",
                "Use Path A for REW EQ filter text. For FIR import, choose the FIR .wav file from "
                "the DecayCore / rePhase export, or its FIR .txt (one coefficient per line), "
                "not the PEQ / biquad text.",
            )
        toks = [t for t in re.split(r"[\s,;]+", s) if t]
        rows.append(toks)

    if not rows:
        raise ImpulseFormatError(
            "empty_text", "The text file contains no numbers.",
            "Export the FIR as text again; it should hold one filter coefficient per line.",
        )

    widths = {len(r) for r in rows}
    if len(rows) > 1 and widths != {1}:
        raise ImpulseFormatError(
            "multi_column_text",
            f"The text file has {min(widths)}"
            + (f"-{max(widths)}" if len(widths) > 1 else "")
            + " values per line. A FIR impulse needs exactly one tap per line.",
            "This looks like a measurement (frequency / SPL / phase columns) or a table. "
            "Use Path B for REW measurements, or re-export the FIR impulse as a single-column "
            "text file or, better, as a mono WAV.",
        )

    vals: list[float] = []
    for r in rows:
        for tok in r:
            try:
                vals.append(float(tok))
            except ValueError:
                raise ImpulseFormatError(
                    "bad_text_token",
                    f"Could not read '{tok[:24]}' as a number.",
                    "The file must contain only numbers (one per line); comment lines may start "
                    "with * or #. Check that you picked the FIR export and not a report or log.",
                ) from None
    return np.asarray(vals, dtype=np.float64)


def import_rephase_impulse(
    raw: bytes,
    filename: str,
    preset_id: str,
    side: str,
    sample_rate: int = 44100,
    channel_idx: int = 0,
    impulses_dir: Path | None = None,
) -> tuple[Path, int, int, float]:
    """Validate and save a rePhase / DecayCore FIR impulse (.wav/.txt/.bin) as mono 32-bit float WAV.

    Returns (saved_path, sample_rate, tap_count, peak_gain_db).
    """
    try:
        import numpy as np
    except ImportError as exc:
        raise ValueError(
            "numpy is required for FIR impulse import. Run: /opt/hydrasound/venv/bin/pip install numpy"
        ) from exc

    ext = Path(filename).suffix.lower()
    if ext == ".wav":
        taps, detected_rate = _parse_wav_bytes(raw, channel_idx=channel_idx)
        sr = detected_rate
    elif ext == ".txt":
        taps = _parse_text_taps(raw)
        sr = sample_rate
    elif ext == ".bin":
        if len(raw) % 4 != 0:
            raise ValueError("Raw .bin impulse byte length must be a multiple of 4.")
        taps = np.frombuffer(raw, dtype="<f4").astype(np.float64)
        sr = sample_rate
    else:
        raise ValueError("Unsupported impulse file type. Use .wav, .txt, or .bin.")

    if len(taps) == 0 or len(taps) > 65536:
        raise ValueError(f"Impulse tap count must be between 1 and 65,536 (got {len(taps)}).")
    if not np.all(np.isfinite(taps)):
        raise ValueError("Impulse contains NaN or infinite values.")

    # Compute worst-case frequency-domain boost for clipping protection
    n_fft = max(4096, 1 << (len(taps) - 1).bit_length())
    mag = np.abs(np.fft.rfft(taps, n=n_fft))
    peak_mag = float(np.max(mag)) if len(mag) else 1.0
    peak_gain_db = round(max(0.0, 20.0 * math.log10(max(peak_mag, 1e-9))), 2)

    out_dir = impulses_dir or default_impulses_dir()
    safe_side = "left" if side == "left" else "right"
    out_path = out_dir / f"{preset_id}_{safe_side}.wav"
    _write_float32_wav(out_path, taps, sr)
    return out_path, sr, len(taps), peak_gain_db


# ---------------------------------------------------------------------------
# FIR impulse compatibility analysis (rePhase / DecayCore / other FIR tools)
# ---------------------------------------------------------------------------

IMPULSE_MAX_TAPS = 65536
IMPULSE_COMMON_RATES = (44100, 48000, 88200, 96000, 176400, 192000)
_LEVEL_ORDER = {"error": 0, "warning": 1, "info": 2}


def _wav_info(raw: bytes) -> dict | None:
    """Lenient WAV header walk used for diagnostics. Returns None if not RIFF/WAVE."""
    if len(raw) < 12 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        return None
    info: dict = {
        "has_fmt": False, "fmt_tag": None, "channels": None, "rate": None,
        "bits": None, "data_len": None, "truncated": False,
    }
    pos = 12
    while pos + 8 <= len(raw):
        cid = raw[pos : pos + 4]
        size = struct.unpack_from("<I", raw, pos + 4)[0]
        body = pos + 8
        if cid == b"fmt " and size >= 16 and body + 16 <= len(raw):
            tag, ch, rate, _, _, bits = struct.unpack_from("<HHIIHH", raw, body)
            if tag == 0xFFFE and size >= 26 and body + 26 <= len(raw):
                tag = struct.unpack_from("<H", raw, body + 24)[0]
            info.update(has_fmt=True, fmt_tag=tag, channels=ch, rate=rate, bits=bits)
        elif cid == b"data":
            avail = len(raw) - body
            info["data_len"] = min(size, avail)
            info["truncated"] = size > avail and size != 0xFFFFFFFF
            break
        pos = body + size + (size & 1)
    return info


def _peak_gain_db(taps: np.ndarray) -> float:
    import numpy as np

    n_fft = max(4096, 1 << (len(taps) - 1).bit_length())
    mag = np.abs(np.fft.rfft(taps, n=n_fft))
    peak_mag = float(np.max(mag)) if len(mag) else 1.0
    return round(max(0.0, 20.0 * math.log10(max(peak_mag, 1e-9))), 2)


def _latency_ms(taps: np.ndarray, sample_rate: int) -> float:
    import numpy as np

    return float(int(np.argmax(np.abs(taps))) / max(sample_rate, 1) * 1000.0)


def analyze_impulse_import(
    raw: bytes,
    filename: str,
    sample_rate: int = 44100,
    channel_idx: int = 0,
    *,
    stereo_request: bool = False,
    other_side: tuple[Path, int | None] | None = None,
    output_rate: int | None = None,
) -> dict:
    """Check a rePhase / DecayCore FIR impulse file for Hydra Sound compatibility.

    Nothing is written. Returns::

        {"ok": bool,                      # False if any issue has level "error"
         "issues": [{"level", "code", "title", "detail", "fix"}, ...],
         "summary": {...facts about the file...}}

    stereo_request  - the user is importing this one file as both channels.
    other_side      - (path, sample_rate) of an already-imported opposite side of the
                      same preset, to check rate and timing consistency.
    output_rate     - sample rate the user configured for resampling (Audio tab), if any.
    """
    import numpy as np

    issues: list[dict] = []
    summary: dict = {"filename": filename}

    def add(level: str, code: str, title: str, detail: str, fix: str = "") -> None:
        issues.append({"level": level, "code": code, "title": title, "detail": detail, "fix": fix})

    def finish() -> dict:
        issues.sort(key=lambda i: _LEVEL_ORDER[i["level"]])
        return {"ok": not any(i["level"] == "error" for i in issues), "issues": issues, "summary": summary}

    ext = Path(filename).suffix.lower()
    taps = None
    sr = int(sample_rate)
    file_channels = 1
    is_pcm = False

    try:
        if ext == ".wav":
            info = _wav_info(raw)
            if info is None:
                raise ImpulseFormatError(
                    "invalid_wav", "This is not a valid WAV file (no RIFF/WAVE header).",
                    "Export the FIR as a WAV impulse response. If the file came from a download, "
                    "re-download it; it may be incomplete or an HTML error page.",
                )
            if not info["has_fmt"] or not info["data_len"]:
                raise ImpulseFormatError(
                    "invalid_wav", "The WAV file has no format header or no audio data.",
                    "Re-export the FIR as a standard WAV file.",
                )
            tag, bits = info["fmt_tag"], info["bits"]
            file_channels = int(info["channels"] or 1)
            sr = int(info["rate"])
            is_pcm = tag == 1
            kind = {3: "float", 1: "PCM"}.get(tag, f"format tag {tag}")
            summary["format"] = f"WAV {bits}-bit {kind}, {file_channels} ch, {sr} Hz"
            if not ((tag == 3 and bits in (32, 64)) or (tag == 1 and bits in (16, 24, 32))):
                raise ImpulseFormatError(
                    "unsupported_wav_format",
                    f"WAV encoding not supported: {bits}-bit {kind}.",
                    "Re-export as mono WAV, 32-bit float (best) or 24-bit PCM. "
                    "8-bit, compressed (ADPCM/MP3) and 64-bit integer WAVs cannot be used.",
                )
            if info["truncated"]:
                add("warning", "wav_truncated", "WAV file looks cut short",
                    "The data section is shorter than its header declares, so the filter may be incomplete.",
                    "Re-copy or re-export the file and import it again.")
            frame_bytes = file_channels * (bits // 8)
            if frame_bytes and info["data_len"] % frame_bytes:
                add("warning", "wav_partial_frame", "WAV data ends mid-sample",
                    "The audio data length is not a whole number of samples.",
                    "Re-export the file; the last tap may be damaged.")
            taps, sr = _parse_wav_bytes(raw, channel_idx=channel_idx)
        elif ext == ".txt":
            taps = _parse_text_taps(raw)
            summary["format"] = f"Text, 1 tap per line (rate assumed {sr} Hz)"
        elif ext == ".bin":
            if len(raw) % 4 != 0:
                raise ImpulseFormatError(
                    "bad_bin_length", "Raw .bin size is not a multiple of 4 bytes.",
                    ".bin files must be raw 32-bit little-endian float taps. Export the FIR as WAV instead.",
                )
            taps = np.frombuffer(raw, dtype="<f4").astype(np.float64)
            summary["format"] = f"Raw float32 .bin (rate assumed {sr} Hz)"
        else:
            raise ImpulseFormatError(
                "unsupported_extension", f"Unsupported file type '{ext or filename}'.",
                "Use a .wav (preferred), .txt or .bin FIR impulse from rePhase or DecayCore.",
            )
    except ImpulseFormatError as exc:
        add("error", exc.code, "File cannot be read", str(exc), exc.fix)
        return finish()
    except ValueError as exc:
        add("error", "unreadable", "File cannot be read", str(exc),
            "Re-export the FIR as mono WAV, 32-bit float.")
        return finish()

    n = len(taps)
    summary.update(taps=n, sample_rate=sr, channels=file_channels,
                   duration_ms=round(n / max(sr, 1) * 1000.0, 1))

    # --- Basic sanity ------------------------------------------------------
    if n == 0:
        add("error", "empty", "No taps found", "The file contains no samples.",
            "Re-export the filter; make sure the export finished.")
        return finish()
    if not np.all(np.isfinite(taps)):
        add("error", "non_finite", "Impulse contains NaN or infinite values",
            "The file is corrupt or not a FIR impulse (a raw .bin of the wrong type does this).",
            "Re-export as mono WAV, 32-bit float. For .bin use raw little-endian float32 only.")
        return finish()
    peak_abs = float(np.max(np.abs(taps)))
    if peak_abs < 1e-9:
        add("error", "silent", "Impulse is all zeros", "Convolving with it would mute the channel.",
            "Check that you exported the correction filter, not an empty or failed result.")
        return finish()

    # --- Tap count ---------------------------------------------------------
    if n > IMPULSE_MAX_TAPS:
        fits = [r for r in IMPULSE_COMMON_RATES if n * r / sr <= IMPULSE_MAX_TAPS and r < sr]
        alt = (f" The same {summary['duration_ms']:.0f} ms filter fits at {max(fits)/1000:g} kHz."
               if fits else "")
        add("error", "too_many_taps", f"Too many taps: {n:,} (limit {IMPULSE_MAX_TAPS:,})",
            f"{n:,} taps at {sr} Hz is {summary['duration_ms']:.0f} ms. Hydra Sound accepts up to "
            f"{IMPULSE_MAX_TAPS:,} taps ({IMPULSE_MAX_TAPS / sr * 1000:.0f} ms at {sr} Hz).{alt}",
            f"Re-export with at most {IMPULSE_MAX_TAPS:,} taps at {sr} Hz (DecayCore: Basic tab > Taps, "
            f"and check multi-rate export, which can scale taps up at higher rates; rePhase: reduce "
            f"the filter length), or export at a lower sample rate.")
    elif n < 2048:
        add("warning", "few_taps", f"Only {n:,} taps",
            f"With {n:,} taps at {sr} Hz the filter resolution is about {sr / n:.0f} Hz, "
            f"too coarse to correct bass-room modes.",
            "Fine for a crossover or phase trim. For room correction use 8,192+ taps at 48 kHz "
            "(more at higher rates).")

    # --- Channels ----------------------------------------------------------
    if stereo_request and file_channels == 1:
        add("warning", "mono_for_stereo", "Mono file imported as Stereo",
            "The file has one channel, so the same filter will be used for left and right.",
            "Room correction is normally different per speaker. Import the left file with "
            "Channel = Left and the right file with Channel = Right (same preset name).")
    elif stereo_request and file_channels >= 2:
        ch1, _ = _parse_wav_bytes(raw, channel_idx=1)
        if len(ch1) == n and np.allclose(ch1, taps, atol=1e-9):
            add("info", "identical_channels", "Left and right channels are identical",
                "Both channels of this stereo file hold the same filter.",
                "Expected only if you corrected both speakers with one measurement.")
        elif len(ch1) and abs(_latency_ms(ch1, sr) - _latency_ms(taps, sr)) > 0.05:
            add("warning", "lr_timing_mismatch", "Left and right filters have different latency",
                f"Main impulse peaks differ by {abs(_latency_ms(ch1, sr) - _latency_ms(taps, sr)):.2f} ms, "
                "which shifts the stereo image.",
                "Export both channels with the same filter type, taps and sample rate.")
    if file_channels > 2:
        add("warning", "multichannel", f"File has {file_channels} channels",
            "Only the first one or two channels are used; the rest are ignored.",
            "Export each speaker's filter as its own mono WAV.")
    elif file_channels == 2 and not stereo_request:
        add("info", "stereo_file_single_side", "Stereo file imported as a single channel",
            f"Only channel {min(max(channel_idx, 0), 1) + 1} of the file is used.",
            "To use both channels, set Channel = Stereo.")

    # --- Sample rate -------------------------------------------------------
    if ext in (".txt", ".bin"):
        add("info", "rate_from_dropdown", f"Sample rate assumed: {sr} Hz",
            "Text and raw files carry no sample rate, so the Rate menu is trusted.",
            "Pick the rate the filter was generated for (DecayCore: Basic tab > Sample rate). "
            "A wrong rate shifts every correction frequency. A WAV avoids this.")
    if sr not in IMPULSE_COMMON_RATES:
        add("warning", "unusual_rate", f"Unusual sample rate: {sr} Hz",
            "Hydra Sound would run the whole audio chain at this rate, and most DACs will not accept it.",
            "Re-export at 44.1, 48, 88.2, 96, 176.4 or 192 kHz.")
    if sr > 96000:
        add("info", "high_rate_dac", f"Playback will run at {sr} Hz",
            "The FIR sample rate sets the DSP and output rate. Check that your DAC supports it.",
            "Audio tab > Show Device Capabilities. If unsupported, export the FIR at 48 or 96 kHz.")
    if output_rate and output_rate != sr:
        add("info", "overrides_resample", "FIR rate overrides the resampling setting",
            f"Audio tab resampling is set to {output_rate} Hz, but the output will run at {sr} Hz "
            "while this FIR is active.",
            f"To keep {output_rate} Hz output, export the FIR at {output_rate} Hz.")

    # --- Opposite channel consistency -------------------------------------
    latency = _latency_ms(taps, sr)
    summary["latency_ms"] = round(latency, 2)
    if other_side is not None:
        other_path, other_rate = other_side
        if other_rate and other_rate != sr:
            add("error", "lr_rate_mismatch", "Left and right filters use different sample rates",
                f"This file is {sr} Hz but the other channel in this preset is {other_rate} Hz. "
                "Hydra Sound runs a single sample rate, so one side would be wrong.",
                f"Re-export both channels at the same rate and import them again, or import the "
                f"matching {other_rate} Hz file for this side.")
        else:
            try:
                other_taps, _ = _parse_wav_bytes(Path(other_path).read_bytes())
                diff = abs(_latency_ms(other_taps, sr) - latency)
                if diff > 0.05:
                    add("warning", "lr_timing_mismatch", "Left and right filters have different latency",
                        f"Main impulse peaks differ by {diff:.2f} ms ({len(taps):,} vs "
                        f"{len(other_taps):,} taps), which shifts the stereo image.",
                        "Export both channels with the same filter type, taps and sample rate.")
            except (OSError, ValueError):
                pass

    # --- Latency / truncation / level -------------------------------------
    if latency > 100.0:
        add("warning", "high_latency", f"Filter delays audio by about {latency:.0f} ms",
            "The main peak sits late in the file (typical of linear-phase filters). Audio is delayed by "
            "that much, so video or live monitoring will be out of sync.",
            "Fine for music-only listening. Otherwise regenerate with Minimum or Mixed phase, or fewer taps.")
    if n >= 64:
        tail = taps[int(n * 0.95):]
        energy = float(np.sum(taps * taps))
        if energy > 0 and float(np.sum(tail * tail)) / energy > 1e-3:
            add("warning", "truncated_tail", "Filter seems cut off at the end",
                "The last 5% of taps still carries significant energy, so the filter was probably "
                "truncated and can add ringing or a response error.",
                "Re-export with more taps or a window/taper enabled (DecayCore: increase Taps).")
    peak_db = _peak_gain_db(taps)
    summary["peak_gain_db"] = peak_db
    if is_pcm and peak_abs >= 0.999:
        add("warning", "pcm_clipping", "Samples reach full scale in an integer WAV",
            "A tap at full scale suggests the export clipped or was normalised to maximum.",
            "Re-export as 32-bit float WAV (no clipping), or lower the export gain.")
    if peak_db > 12.0:
        add("warning", "large_boost", f"Filter boosts up to +{peak_db:.1f} dB",
            f"Hydra Sound lowers the digital level by {peak_db:.1f} dB to avoid clipping, "
            "so playback will be much quieter.",
            "Regenerate with a lower maximum boost or a lower target level.")
    elif peak_db > 0.0:
        add("info", "headroom", f"Headroom of {peak_db:.1f} dB will be applied",
            "The filter boosts some frequencies; Hydra Sound lowers the level by that amount automatically.")
    return finish()


def measure_fir_impulse_latency(wav_path: str | Path) -> tuple[float, str]:
    """Return (latency_ms, fir_type) from a stored mono FIR WAV impulse."""
    p = Path(wav_path)
    try:
        st = p.stat()
    except OSError:
        return 0.0, "none"
    return _measure_fir_latency(p, st.st_mtime_ns, st.st_size)


@lru_cache(maxsize=16)
def _measure_fir_latency(p: Path, _mtime_ns: int, _size: int) -> tuple[float, str]:
    try:
        import numpy as np
    except ImportError:
        return 0.0, "unknown"

    if not p.is_file():
        return 0.0, "none"
    try:
        taps, sr = _parse_wav_bytes(p.read_bytes(), channel_idx=0)
    except (OSError, ValueError):
        return 0.0, "unknown"
    if len(taps) == 0 or sr <= 0:
        return 0.0, "none"

    n = len(taps)
    peak_idx = int(np.argmax(np.abs(taps)))
    latency_ms = round((peak_idx / float(sr)) * 1000.0, 2)
    if peak_idx < max(16, int(0.05 * n)):
        fir_type = "minimum_phase"
    elif 0.45 * n <= peak_idx <= 0.55 * n:
        fir_type = "linear_phase"
    else:
        fir_type = "mixed_phase"
    return latency_ms, fir_type


def get_active_eq_fir_latency_ms(eq_cfg: Any) -> tuple[float, str]:
    """Return (avg_latency_ms, fir_type) for the currently active Room EQ preset."""
    preset = eq_cfg.get_active_preset() if eq_cfg is not None else None
    if preset is None:
        return 0.0, "none"

    latencies: list[float] = []
    fir_types: list[str] = []
    for raw_path in (preset.left_impulse_path, preset.right_impulse_path):
        if raw_path:
            lat_ms, ftype = measure_fir_impulse_latency(raw_path)
            if ftype not in ("none", "unknown"):
                latencies.append(lat_ms)
                fir_types.append(ftype)
    if not latencies:
        return 0.0, "none"
    return round(sum(latencies) / len(latencies), 2), fir_types[0]
