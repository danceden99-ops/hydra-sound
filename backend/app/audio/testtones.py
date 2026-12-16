"""Uploaded test-tone WAV library (REW signal-generator files, pink noise, sweeps...).

Files live in a ``test_tones`` folder next to ``config.json``. At most
``MAX_TONE_FILES`` files are kept, each with a unique (case-insensitive) filename.
Only the WAV header is parsed here - playback goes through ``aplay`` on the same
ALSA device the renderers use, so resampling, software volume, the max-volume
limit and Room EQ all apply exactly as they do for normal audio.
"""

from __future__ import annotations

import math
import os
import random
import re
import struct
import threading
import uuid
from pathlib import Path

MAX_TONE_FILES = 10
MAX_TONE_BYTES = 50 * 1024 * 1024  # per file; keeps Pi RAM/SD use sane
MIN_RATE = 8000
MAX_RATE = 384000

_WAVE_FORMAT_PCM = 0x0001
_WAVE_FORMAT_FLOAT = 0x0003
_WAVE_FORMAT_EXTENSIBLE = 0xFFFE

_LOCK = threading.Lock()


class ToneLibraryError(Exception):
    """Library error carrying the HTTP status the API should answer with."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def sanitize_filename(raw: str) -> str:
    """Return a safe ``<name>.wav`` (letters, digits, space and . _ - ( ) only)."""
    base = (raw or "").replace("\\", "/").split("/")[-1].strip()
    if base.lower().endswith(".wav"):
        base = base[:-4]
    base = re.sub(r"[^\w .()\-]", "_", base, flags=re.UNICODE)
    base = re.sub(r"\s+", " ", base).strip(" .")[:80].strip(" .")
    if not base:
        raise ToneLibraryError("Invalid filename.")
    return f"{base}.wav"


def parse_wav_header(path: Path) -> dict:
    """Validate a WAV file and return its format info. Raises ToneLibraryError."""
    try:
        file_size = path.stat().st_size
        with path.open("rb") as f:
            head = f.read(12)
            if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
                raise ToneLibraryError("Not a WAV file (missing RIFF/WAVE header).")
            fmt: tuple | None = None
            data_bytes: int | None = None
            while True:
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                cid, size = struct.unpack("<4sI", hdr)
                if cid == b"fmt ":
                    body = f.read(min(size, 40))
                    if len(body) < 16:
                        raise ToneLibraryError("Corrupt WAV fmt chunk.")
                    tag, ch, rate, _byte_rate, block, bits = struct.unpack("<HHIIHH", body[:16])
                    if tag == _WAVE_FORMAT_EXTENSIBLE and len(body) >= 26:
                        tag = struct.unpack("<H", body[24:26])[0]
                    fmt = (tag, ch, rate, block, bits)
                    f.seek(size - len(body) + (size & 1), os.SEEK_CUR)
                elif cid == b"data":
                    remaining = max(0, file_size - f.tell())
                    # 0 / 0xFFFFFFFF mean "streamed"; fall back to what is on disk.
                    data_bytes = remaining if size in (0, 0xFFFFFFFF) else min(size, remaining)
                    break
                else:
                    f.seek(size + (size & 1), os.SEEK_CUR)
    except OSError as exc:
        raise ToneLibraryError(f"Cannot read WAV file: {exc}") from exc

    if fmt is None or data_bytes is None:
        raise ToneLibraryError("Corrupt WAV file (missing fmt or data chunk).")
    tag, channels, rate, block, bits = fmt
    if tag == _WAVE_FORMAT_PCM and bits in (16, 24, 32):
        kind = f"PCM {bits}-bit"
    elif tag == _WAVE_FORMAT_FLOAT and bits == 32:
        kind = "Float 32-bit"
    else:
        raise ToneLibraryError(
            "Unsupported WAV encoding. Use 16/24/32-bit PCM or 32-bit float "
            "(REW's default 24-bit or 32-bit export works)."
        )
    if channels not in (1, 2):
        raise ToneLibraryError(f"Unsupported channel count ({channels}). Use mono or stereo.")
    if not MIN_RATE <= rate <= MAX_RATE:
        raise ToneLibraryError(f"Unsupported sample rate ({rate} Hz).")
    if block != channels * bits // 8:
        raise ToneLibraryError("Corrupt WAV file (inconsistent block alignment).")
    frames = data_bytes // block
    if frames <= 0:
        raise ToneLibraryError("WAV file contains no audio data.")
    return {
        "sample_rate": rate,
        "bit_depth": bits,
        "channels": channels,
        "format": kind,
        "duration_s": round(frames / rate, 2),
    }


class ToneLibrary:
    """Directory-backed store of uploaded test-tone WAV files."""

    def __init__(self, directory: Path) -> None:
        self.dir = directory

    def _paths(self) -> list[Path]:
        if not self.dir.is_dir():
            return []
        return sorted(
            (p for p in self.dir.iterdir() if p.is_file() and p.suffix.lower() == ".wav"),
            key=lambda p: p.name.lower(),
        )

    def list(self) -> list[dict]:
        out: list[dict] = []
        for p in self._paths():
            try:
                info = parse_wav_header(p)
            except ToneLibraryError:
                continue  # stray/corrupt file: not selectable
            st = p.stat()
            out.append({"name": p.name, "size_bytes": st.st_size, "uploaded_at": st.st_mtime, **info})
        return out

    def save(self, filename: str, data: bytes) -> dict:
        name = sanitize_filename(filename)
        if len(data) > MAX_TONE_BYTES:
            raise ToneLibraryError(
                f"File too large (max {MAX_TONE_BYTES // (1024 * 1024)} MB).", 413
            )
        with _LOCK:
            existing = self._paths()
            if any(p.name.lower() == name.lower() for p in existing):
                raise ToneLibraryError(
                    f'A test tone named "{name}" already exists. Delete it or rename the file.', 409
                )
            if len(existing) >= MAX_TONE_FILES:
                raise ToneLibraryError(
                    f"Test tone library is full ({MAX_TONE_FILES} files). Delete one first.", 409
                )
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self.dir / f".upload-{uuid.uuid4().hex}.tmp"
            try:
                tmp.write_bytes(data)
                info = parse_wav_header(tmp)
                dest = self.dir / name
                os.replace(tmp, dest)
            finally:
                tmp.unlink(missing_ok=True)
            st = dest.stat()
        return {"name": name, "size_bytes": st.st_size, "uploaded_at": st.st_mtime, **info}

    def resolve(self, name: str) -> Path:
        """Return the stored path for ``name`` (exact listed name only; no traversal)."""
        for p in self._paths():
            if p.name == name:
                return p
        raise ToneLibraryError("Test tone file not found.", 404)

    def delete(self, name: str) -> None:
        with _LOCK:
            self.resolve(name).unlink(missing_ok=True)


def _pack_stereo_s16_wav(samples: list[float], sample_rate: int = 48000) -> bytes:
    """Pack mono float [-1.0, 1.0] samples into a stereo 16-bit PCM WAV byte buffer."""
    n = len(samples)
    channels = 2
    bits = 16
    block_align = channels * (bits // 8)
    byte_rate = sample_rate * block_align
    data_size = n * block_align
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits,
        b"data",
        data_size,
    )
    pcm = bytearray(data_size)
    for i, val in enumerate(samples):
        iv = max(-32767, min(32767, int(round(val * 32767.0))))
        struct.pack_into("<hh", pcm, i * 4, iv, iv)
    return header + bytes(pcm)


def generate_sine_wav_bytes(
    freq_hz: float,
    duration_s: float = 5.0,
    sample_rate: int = 48000,
    amplitude_db: float = -18.0,
) -> bytes:
    """Generate a smooth-faded stereo S16_LE WAV sine tone (20-150 Hz modal placement)."""
    freq = max(15.0, min(500.0, float(freq_hz)))
    dur = max(0.2, min(60.0, float(duration_s)))
    amp = 10.0 ** (max(-60.0, min(-3.0, amplitude_db)) / 20.0)
    n = int(round(dur * sample_rate))
    fade = min(n // 4, int(0.02 * sample_rate))
    omega = 2.0 * math.pi * freq / sample_rate
    samples: list[float] = []
    for i in range(n):
        env = 1.0
        if fade > 0:
            if i < fade:
                env = i / fade
            elif i >= n - fade:
                env = (n - 1 - i) / fade
        samples.append(amp * env * math.sin(omega * i))
    return _pack_stereo_s16_wav(samples, sample_rate=sample_rate)


def _biquad_coeffs(kind: str, freq_hz: float, sample_rate: int, q: float = 0.7071) -> tuple[float, float, float, float, float]:
    w0 = 2.0 * math.pi * freq_hz / sample_rate
    alpha = math.sin(w0) / (2.0 * q)
    cos_w0 = math.cos(w0)
    if kind == "lowpass":
        b0 = (1.0 - cos_w0) / 2.0
        b1 = 1.0 - cos_w0
        b2 = (1.0 - cos_w0) / 2.0
    else:  # highpass
        b0 = (1.0 + cos_w0) / 2.0
        b1 = -(1.0 + cos_w0)
        b2 = (1.0 + cos_w0) / 2.0
    a0 = 1.0 + alpha
    a1 = -2.0 * cos_w0
    a2 = 1.0 - alpha
    return b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0


def _apply_biquad(samples: list[float], coeffs: tuple[float, float, float, float, float]) -> list[float]:
    b0, b1, b2, a1, a2 = coeffs
    x1 = x2 = y1 = y2 = 0.0
    out: list[float] = []
    for x in samples:
        y = b0 * x + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        x2, x1 = x1, x
        y2, y1 = y1, y
        out.append(y)
    return out


def generate_bandlimited_pink_noise_wav_bytes(
    low_hz: float = 30.0,
    high_hz: float = 80.0,
    duration_s: float = 5.0,
    sample_rate: int = 48000,
    amplitude_db: float = -18.0,
    seed: int = 42,
) -> bytes:
    """Generate band-limited 30-80 Hz pink noise WAV for DBA front/rear SPL matching."""
    lo = max(15.0, min(200.0, float(low_hz)))
    hi = max(lo + 5.0, min(400.0, float(high_hz)))
    dur = max(0.2, min(60.0, float(duration_s)))
    amp = 10.0 ** (max(-60.0, min(-3.0, amplitude_db)) / 20.0)
    n = int(round(dur * sample_rate))
    rng = random.Random(seed)

    # Paul Kellet economy pinking filter
    b0 = b1 = b2 = b3 = b4 = b5 = b6 = 0.0
    raw: list[float] = []
    for _ in range(n):
        w = rng.uniform(-1.0, 1.0)
        b0 = 0.99886 * b0 + w * 0.0555179
        b1 = 0.99332 * b1 + w * 0.0750759
        b2 = 0.96900 * b2 + w * 0.1538520
        b3 = 0.86650 * b3 + w * 0.3104856
        b4 = 0.55000 * b4 + w * 0.5329522
        b5 = -0.7616 * b5 - w * 0.0168980
        pink = b0 + b1 + b2 + b3 + b4 + b5 + b6 + w * 0.5362
        b6 = w * 0.115926
        raw.append(pink * 0.11)

    filtered = _apply_biquad(raw, _biquad_coeffs("highpass", lo, sample_rate))
    filtered = _apply_biquad(filtered, _biquad_coeffs("lowpass", hi, sample_rate))

    peak = max((abs(s) for s in filtered), default=1.0) or 1.0
    scale = amp / peak
    fade = min(n // 4, int(0.02 * sample_rate))
    out: list[float] = []
    for i, s in enumerate(filtered):
        env = 1.0
        if fade > 0:
            if i < fade:
                env = i / fade
            elif i >= n - fade:
                env = (n - 1 - i) / fade
        out.append(s * scale * env)
    return _pack_stereo_s16_wav(out, sample_rate=sample_rate)
