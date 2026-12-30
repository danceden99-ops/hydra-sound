"""Volume levels and output word formats. Worked out from the settings only; nothing here starts or sends anything."""

from __future__ import annotations

import logging
import math
import os

from app.audio.alsa import (
    select_best_pcm_format,
    supported_camilla_formats,
)
from app.config import AudioOutputConfig, VolumeConfig

logger = logging.getLogger("app.audio.camilladsp")


def safe_max_volume(volume_cfg: VolumeConfig) -> int:
    """The highest maximum volume Hydra sets by itself, when it has to take the volume over."""
    return 25 if volume_cfg.curve == "linear" else 70


def bit_depth_to_alsa_format(bit_depth: int, device_id: str = "") -> str:
    """Pick the CamillaDSP output format for a requested bit depth.

    If the device can't take a native container for the requested depth (e.g. a
    USB-to-S/PDIF bridge that only accepts S32_LE), use its best format instead;
    `resolve_output_format` then dithers to the requested depth inside it.
    """
    supported = supported_camilla_formats(device_id) if device_id else ()
    if bit_depth == 24 and supported:
        for fmt in supported:  # best first
            if fmt in ("S24_3_LE", "S24_4_RJ_LE"):
                return fmt
        return supported[0]
    if bit_depth == 16 and supported:
        return "S16_LE" if "S16_LE" in supported else supported[0]
    if bit_depth == 32 and supported:
        return "S32_LE" if "S32_LE" in supported else supported[0]
    return {
        16: "S16_LE",
        24: "S24_3_LE",
        32: "S32_LE",
    }.get(bit_depth, "S32_LE")


_FORMAT_BITS = {"S16_LE": 16, "S24_3_LE": 24, "S24_4_RJ_LE": 24, "S32_LE": 32}


def resolve_output_format(audio_cfg: AudioOutputConfig) -> tuple[str, int | None]:
    """Return (CamillaDSP playback format, dither bits or None) for DSP mode.

    Dither is applied whenever the output word is shorter than the 64-bit float
    pipeline: always for 16/24-bit containers, for a 32-bit container when a
    16/24-bit target had to be carried in S32_LE, and when the 24-bit
    digital-link dither is enabled (S/PDIF and Toslink carry at most 24 bits).
    """
    if audio_cfg.resample_enabled:
        requested: int | None = audio_cfg.resample_bit_depth
        fmt = bit_depth_to_alsa_format(audio_cfg.resample_bit_depth, audio_cfg.device_id)
    else:
        requested = None
        fmt = select_best_pcm_format(audio_cfg.device_id)

    container_bits = _FORMAT_BITS.get(fmt, 32)
    if container_bits < 32:
        return fmt, container_bits
    if requested is not None and requested < 32:
        return fmt, requested
    if audio_cfg.dither_24bit_spdif:
        return fmt, 24
    return fmt, None


def percent_to_db(percent: int, curve: str = "logarithmic", min_db: float = -80.0) -> float:
    """Convert 0-100% volume to dB using logarithmic (perceptual) or linear scaling."""
    clamped = max(0, min(100, int(percent)))
    if clamped == 0:
        return min_db
    ratio = clamped / 100.0
    if curve == "logarithmic":
        # Perceptually smooth exponential amplitude -> dB
        # 100% -> 0 dB, 50% -> ~-20.8 dB, 1% -> ~-77.1 dB
        return round(min_db * (1.0 - math.log10(1.0 + 9.0 * ratio)), 2)
    db = 20.0 * math.log10(ratio)
    return round(max(min_db, db), 2)


def get_hard_max_volume() -> int | None:
    """Return optional OS-level HYDRA_HARD_MAX_VOLUME (0..100), or None if unset."""
    hard_cap_env = os.environ.get("HYDRA_HARD_MAX_VOLUME")
    if hard_cap_env is None:
        return None
    try:
        return max(0, min(100, int(hard_cap_env)))
    except ValueError:
        return None


def get_effective_max_volume(vol_cfg: VolumeConfig) -> int:
    """Return effective max_volume (0..100) respecting HYDRA_HARD_MAX_VOLUME."""
    max_allowed = max(0, min(100, int(vol_cfg.max_volume)))
    hard_cap = get_hard_max_volume()
    if hard_cap is not None:
        max_allowed = min(max_allowed, hard_cap)
    return max_allowed


def compute_dsp_headroom_gain_db(
    audio_cfg: AudioOutputConfig,
    volume_cfg: VolumeConfig,
    eq_active: bool = False,
    fir_rate: int | None = None,
) -> float:
    """Return the extra (always <= 0 dB) gain that keeps resampler/EQ overs below 0 dBFS.

    Resampling and EQ can create peaks above the source's 0 dBFS. In Software
    volume mode the fader's max limit already attenuates by |max_db| at the top
    of its range, so only the shortfall is added; at typical max settings
    (e.g. 70% log = about -10.9 dB) nothing is added. This never raises level.
    """
    if not (audio_cfg.resample_enabled or eq_active or fir_rate is not None):
        return 0.0
    wanted = -max(0.0, float(audio_cfg.dsp_headroom_db))
    if wanted >= 0.0:
        return 0.0
    already = 0.0
    if volume_cfg.mode == "software":
        already = min(0.0, percent_to_db(get_effective_max_volume(volume_cfg), volume_cfg.curve))
    return round(min(0.0, wanted - already), 2)
