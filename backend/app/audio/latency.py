"""CamillaDSP block size per latency mode (DSP profiles: Music vs Home Theater).

CamillaDSP processes audio in blocks (``chunksize``) and keeps about two blocks queued
(``target_level``), so the block length sets most of Hydra's own delay. "standard" keeps the
long blocks that FIR convolution needs to run efficiently; "low" / "lowest" halve / quarter them
for lip-sync with video (use IIR Room EQ and crossovers there, not a long FIR).
"""

from __future__ import annotations

LATENCY_MODES = ("standard", "low", "lowest")
_DIVISOR = {"standard": 1, "low": 2, "lowest": 4}
MIN_CHUNK = 64
SOUND_CARD_MS = 8.0  # converters and USB buffers, in and out


def divisor(mode: str) -> int:
    return _DIVISOR.get(mode, 1)


def chunk_frames(rate: int, mode: str = "standard") -> int:
    """Frames per CamillaDSP block: ~21.3 ms ("standard"), ~10.7 ms ("low"), ~5.3 ms ("lowest")."""
    base = 1024 if rate <= 48000 else (2048 if rate <= 96000 else 4096)
    return max(MIN_CHUNK, base // divisor(mode))


def block_ms(rate: int, mode: str = "standard") -> float:
    return chunk_frames(rate, mode) * 1000.0 / rate


def estimate_ms(rate: int, mode: str = "standard") -> tuple[float, float]:
    """(CamillaDSP, sound card) in ms from line input to line output, for a box without a Latency Test result.

    Two blocks are queued and a third is on its way. Together with about 8 ms for the sound card this comes
    within 1.5 ms of the Latency Test in all three modes (Raspberry Pi 5, Scarlett 16i16: 71.7 / 40.6 / 22.7 ms).
    """
    return round(3 * block_ms(rate, mode), 2), SOUND_CARD_MS


def describe(mode: str, rate: int = 48000) -> str:
    """'low: 512-frame blocks at 48000 Hz (10.7 ms, ~21 ms queued)' for logs."""
    n = chunk_frames(rate, mode)
    return f"{mode}: {n}-frame blocks at {rate} Hz ({block_ms(rate, mode):.1f} ms, ~{2 * block_ms(rate, mode):.0f} ms queued)"
