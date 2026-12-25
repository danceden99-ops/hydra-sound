"""Rear DBA CamillaDSP pipeline builder and room-dimension acoustic calculations."""

from __future__ import annotations

import math

import yaml
from app.audio.camilladsp import (
    get_effective_max_volume,
    percent_to_db,
    resolve_output_format,
)
from app.audio.eq import biquad_magnitude_db, cdsp_biquad
from app.config import AudioOutputConfig, DBAConfig, VolumeConfig

SPEED_OF_SOUND_M_S = 343.0


def compute_rear_dba_delay_ms(
    room_length_m: float,
    front_extra_latency_ms: float = 0.0,
    aes67_link_offset_ms: float = 3.0,
    rear_dac_latency_ms: float = 0.5,
) -> float:
    """Compute Rear DBA CamillaDSP delay (ms) from Section 4.2 timing budget."""
    t_transit_ms = (room_length_m / SPEED_OF_SOUND_M_S) * 1000.0
    delay = t_transit_ms + front_extra_latency_ms - aes67_link_offset_ms - rear_dac_latency_ms
    return round(max(0.0, delay), 2)


def drop_front_fir_compensation(dba) -> bool:
    """Take the front FIR's latency out of ``rear_delay_ms``. True when something changed.

    The rear node gets a copy of the audio after the front FIR (and with Multichannel on, a pair
    delayed like the outputs without a FIR), and plays it a set time after the front DAC. The FIR's
    latency is already in it. Up to v6.8.25 it was added a second time.
    """
    extra = float(dba.front_extra_latency_ms or 0.0)
    if extra <= 0.0:
        return False
    dba.rear_delay_ms = round(max(0.0, float(dba.rear_delay_ms) - extra), 2)
    dba.front_extra_latency_ms = 0.0
    return True


def compute_room_acoustics(
    room_length_m: float,
    room_width_m: float,
    room_height_m: float,
    rear_sub_count: int = 1,
    asymmetric_rear_sub: bool = False,
) -> dict:
    """Compute longitudinal modes, planar cutoff f_max, and rear-wall grid coordinates."""
    f1 = SPEED_OF_SOUND_M_S / (2.0 * max(0.5, room_length_m))
    f2 = 2.0 * f1
    f3 = 3.0 * f1
    t_transit_ms = (room_length_m / SPEED_OF_SOUND_M_S) * 1000.0

    if rear_sub_count == 4:
        n_h, n_v = 2, 2
        coords = [
            {"id": "Rear-TL", "x_m": round(0.25 * room_width_m, 3), "y_m": round(0.75 * room_height_m, 3), "x_frac": 0.25, "y_frac": 0.75},
            {"id": "Rear-TR", "x_m": round(0.75 * room_width_m, 3), "y_m": round(0.75 * room_height_m, 3), "x_frac": 0.75, "y_frac": 0.75},
            {"id": "Rear-BL", "x_m": round(0.25 * room_width_m, 3), "y_m": round(0.25 * room_height_m, 3), "x_frac": 0.25, "y_frac": 0.25},
            {"id": "Rear-BR", "x_m": round(0.75 * room_width_m, 3), "y_m": round(0.25 * room_height_m, 3), "x_frac": 0.75, "y_frac": 0.25},
        ]
    elif rear_sub_count == 2:
        n_h, n_v = 2, 1
        coords = [
            {"id": "Rear-L", "x_m": round(0.25 * room_width_m, 3), "y_m": round(0.5 * room_height_m, 3), "x_frac": 0.25, "y_frac": 0.5},
            {"id": "Rear-R", "x_m": round(0.75 * room_width_m, 3), "y_m": round(0.5 * room_height_m, 3), "x_frac": 0.75, "y_frac": 0.5},
        ]
    else:
        n_h, n_v = 1, 1
        coords = [
            {"id": "Rear-C", "x_m": round(0.5 * room_width_m, 3), "y_m": round(0.5 * room_height_m, 3), "x_frac": 0.5, "y_frac": 0.5},
        ]

    dx = room_width_m / n_h
    dy = room_height_m / n_v
    f_max_hz = SPEED_OF_SOUND_M_S / (2.0 * max(dx, dy))

    if asymmetric_rear_sub or rear_sub_count == 1:
        # Target primary longitudinal mode(s) without wasting excursion above planar limit
        rec_lowpass = max(50.0, min(80.0, round(max(f2 * 1.15, f_max_hz), 1)))
    else:
        rec_lowpass = max(50.0, min(150.0, round(f_max_hz * 0.95, 1)))

    return {
        "room_length_m": room_length_m,
        "room_width_m": room_width_m,
        "room_height_m": room_height_m,
        "rear_sub_count": rear_sub_count,
        "t_transit_ms": round(t_transit_ms, 2),
        "longitudinal_modes_hz": {
            "f1": round(f1, 2),
            "f2": round(f2, 2),
            "f3": round(f3, 2),
        },
        "spacing_m": {"dx": round(dx, 3), "dy": round(dy, 3)},
        "planar_cutoff_hz": round(f_max_hz, 1),
        "recommended_lowpass_hz": rec_lowpass,
        "coordinates": coords,
    }


def _butterworth_q_values(order: int) -> list[float]:
    """Return Q values for cascaded 2nd-order Butterworth sections."""
    if order == 2:
        return [1.0 / math.sqrt(2.0)]
    if order == 4:
        return [0.5411961, 1.3065630]
    if order == 8:
        return [0.5097956, 0.6013449, 0.8999762, 2.5629154]
    return [1.0 / math.sqrt(2.0)]


def _lr_q_values(slope_db_oct: int) -> list[float]:
    """Return Q values for Linkwitz-Riley (12/24/48 dB/oct) 2nd-order sections."""
    if slope_db_oct == 12:
        return [0.5]
    if slope_db_oct == 48:
        q4 = _butterworth_q_values(4)
        return q4 + q4
    # 24 dB/oct (LR4 = two cascaded 2nd-order Butterworth sections)
    return [1.0 / math.sqrt(2.0), 1.0 / math.sqrt(2.0)]


def build_rear_dba_camilladsp_config(
    dba_cfg: DBAConfig,
    audio_cfg: AudioOutputConfig,
    volume_cfg: VolumeConfig,
    sample_rate: int = 96000,
    capture_device: str = "hw:Loopback,1,0",
    use_alsa_cdsp: bool = False,
) -> dict:
    """Build the Rear DBA CamillaDSP configuration dictionary (Section 4.1 & 9.1).

    With ``use_alsa_cdsp`` the audio arrives on stdin from the alsa_cdsp plugin (the Slave's
    AES67 player writes to the ``camilladsp`` PCM) instead of from a loopback capture device.
    """
    out_fmt, dither_bits = resolve_output_format(audio_cfg)

    if dba_cfg.stereo_dba:
        mixer_mapping = [
            {"dest": 0, "sources": [{"channel": 0, "gain": 0.0, "inverted": False}]},
            {"dest": 1, "sources": [{"channel": 1, "gain": 0.0, "inverted": False}]},
        ]
    else:
        # Mono bass sum: 0.5*L + 0.5*R (-6.02 dB per channel) routed to both outputs
        mixer_mapping = [
            {
                "dest": 0,
                "sources": [
                    {"channel": 0, "gain": -6.0206, "inverted": False},
                    {"channel": 1, "gain": -6.0206, "inverted": False},
                ],
            },
            {
                "dest": 1,
                "sources": [
                    {"channel": 0, "gain": -6.0206, "inverted": False},
                    {"channel": 1, "gain": -6.0206, "inverted": False},
                ],
            },
        ]

    filters: dict[str, dict] = {
        "dba_delay": {
            "type": "Delay",
            "parameters": {
                "delay": float(dba_cfg.rear_delay_ms),
                "unit": "ms",
                "subsample": True,
            },
        },
        "dba_trim_polarity": {
            "type": "Gain",
            "parameters": {
                "gain": float(dba_cfg.absorption_trim_db),
                "inverted": bool(dba_cfg.polarity_inverted),
                "mute": bool(dba_cfg.rear_muted),
            },
        },
    }

    filter_names_common: list[str] = ["dba_delay", "dba_trim_polarity"]

    # Low-pass crossover (Linkwitz-Riley 12/24/48 dB/oct)
    for idx, q in enumerate(_lr_q_values(dba_cfg.lowpass_slope)):
        fname = f"dba_lpf_{idx}"
        filters[fname] = {
            "type": "Biquad",
            "parameters": {
                "type": "Lowpass",
                "freq": float(dba_cfg.lowpass_hz),
                "q": round(q, 6),
            },
        }
        filter_names_common.append(fname)

    # Subsonic protection HPF (24 dB/oct LR4) for output-limited rear subs
    if dba_cfg.subsonic_hpf_enabled:
        for idx, q in enumerate(_lr_q_values(24)):
            fname = f"dba_hpf_{idx}"
            filters[fname] = {
                "type": "Biquad",
                "parameters": {
                    "type": "Highpass",
                    "freq": float(dba_cfg.subsonic_hpf_hz),
                    "q": round(q, 6),
                },
            }
            filter_names_common.append(fname)

    # Residual non-axial modal PEQ (cut-only)
    for idx, band in enumerate(dba_cfg.peq_bands[:3]):
        if not band.enabled:
            continue
        fname = f"dba_peq_{idx}"
        filters[fname] = {
            "type": "Biquad",
            "parameters": {
                "type": cdsp_biquad(band.type),
                "freq": float(band.freq),
                "gain": float(min(0.0, band.gain)),
                "q": float(band.q),
            },
        }
        filter_names_common.append(fname)

    # Master-tracked volume fader (Aux1) with hard ceiling enforcement
    eff_max_pct = get_effective_max_volume(volume_cfg)
    max_limit_db = percent_to_db(eff_max_pct, volume_cfg.curve)
    if volume_cfg.mode == "software":
        filters["dba_master_volume"] = {
            "type": "Volume",
            "parameters": {
                "ramp_time": 100,
                "fader": "Aux1",
                "limit": round(max_limit_db, 2),
            },
        }
        filter_names_common.append("dba_master_volume")

    before_limiter = list(filter_names_common)
    after_limiter: list[str] = []
    if dither_bits is not None:
        filters["output_dither"] = {
            "type": "Dither",
            "parameters": {
                "type": "Flat",
                "bits": dither_bits,
                "amplitude": 2.0,
            },
        }
        after_limiter.append("output_dither")

    processors = rear_limiters(dba_cfg)
    pipeline: list[dict] = [
        {"type": "Mixer", "name": "dba_bass_mix"},
        {"type": "Filter", "channels": [0, 1], "names": before_limiter + ([] if processors else after_limiter)},
        *({"type": "Processor", "name": name} for name in processors),
    ]
    if processors and after_limiter:
        pipeline.append({"type": "Filter", "channels": [0, 1], "names": after_limiter})

    capture: dict = (
        {"type": "Stdin", "channels": "$channels$", "format": "$format$"}
        if use_alsa_cdsp
        else {"type": "Alsa", "channels": 2, "device": capture_device, "format": "S32_LE"}
    )
    return {
        "devices": {
            "samplerate": sample_rate,
            "chunksize": 2048 if use_alsa_cdsp else 1024,
            "enable_rate_adjust": False,
            "capture": capture,
            "playback": {
                "type": "Alsa",
                "channels": 2,
                "device": audio_cfg.device_id,
                "format": out_fmt,
            },
        },
        "mixers": {
            "dba_bass_mix": {
                "channels": {"in": 2, "out": 2},
                "mapping": mixer_mapping,
            }
        },
        "filters": filters,
        **({"processors": processors} if processors else {}),
        "pipeline": pipeline,
    }


def rear_limiters(dba: DBAConfig) -> dict[str, dict]:
    """Holds back only the peaks above ``rear_limiter_db``; below it nothing is changed or delayed.

    A fast compressor (1 ms) with a slow release, so the bass keeps its shape, and a hard stop at the
    limit for the first millisecond. Checked with CamillaDSP: under 1 % distortion on a 25 Hz tone
    7 dB over the limit, where clipping gives 25 %.
    """
    if not dba.rear_limiter_enabled:
        return {}

    def one(monitor: int, channels: list[int]) -> dict:
        return {
            "type": "Compressor",
            "parameters": {
                "channels": 2,
                "monitor_channels": [monitor],  # CamillaDSP adds the monitored channels up
                "process_channels": channels,
                "attack": 0.001,
                "release": 0.5,
                "threshold": round(dba.rear_limiter_db - 0.3, 2),
                "factor": 50.0,
                "makeup_gain": 0.0,
                "soft_clip": False,
                "clip_limit": float(dba.rear_limiter_db),
            },
        }

    if dba.stereo_dba:
        return {"rear_limiter_l": one(0, [0]), "rear_limiter_r": one(1, [1])}
    return {"rear_limiter": one(0, [0, 1])}  # both channels carry the same sum


def rear_full_level_percent(dba: DBAConfig, curve: str = "logarithmic") -> int:
    """The Master volume from which a full-scale bass tone reaches full scale on the rear output."""
    freqs = [10.0 * 2 ** (i / 12) for i in range(60)]  # 10-300 Hz
    total = [float(dba.absorption_trim_db)] * len(freqs)
    sections = [("Lowpass", dba.lowpass_hz, 0.0, q) for q in _lr_q_values(dba.lowpass_slope)]
    if dba.subsonic_hpf_enabled:
        sections += [("Highpass", dba.subsonic_hpf_hz, 0.0, q) for q in _lr_q_values(24)]
    sections += [(b.type, b.freq, min(0.0, b.gain), b.q) for b in dba.peq_bands[:3] if b.enabled]
    for kind, freq, gain, q in sections:
        total = [a + b for a, b in zip(total, biquad_magnitude_db(kind, freq, gain, q, freqs, 96000.0))]
    return next((p for p in range(100, 0, -1) if percent_to_db(p, curve) + max(total) <= 0.0), 1)


def rear_dsp_differences(saved: dict, running: dict) -> list[str]:
    """Where the running rear CamillaDSP config differs from the one built from the saved settings.

    Only the keys Hydra Sound sets are compared (CamillaDSP adds defaults of its own to the
    config it reports). Returns short readable lines; empty means the settings are in effect.
    """
    diffs: list[str] = []

    def walk(want, have, where: str) -> None:
        if isinstance(want, dict):
            if not isinstance(have, dict):
                diffs.append(f"{where}: saved {want}, running {have}")
                return
            for key, value in want.items():
                walk(value, have.get(key), f"{where}.{key}" if where else str(key))
        elif isinstance(want, list):
            if not isinstance(have, list) or len(want) != len(have):
                diffs.append(f"{where}: saved {want}, running {have}")
                return
            for i, (w, h) in enumerate(zip(want, have)):
                walk(w, h, f"{where}[{i}]")
        elif isinstance(want, (int, float)) and not isinstance(want, bool):
            if not isinstance(have, (int, float)) or abs(float(want) - float(have)) > 1e-4:
                diffs.append(f"{where}: saved {want}, running {have}")
        elif want != have:
            diffs.append(f"{where}: saved {want}, running {have}")

    if (saved.get("processors") or {}) or (running.get("processors") or {}):
        walk(saved.get("processors") or {}, running.get("processors") or {}, "processors")
    for section in ("filters", "mixers", "pipeline"):
        walk(saved.get(section), running.get(section), section)
    for extra in sorted(set(running.get("filters") or {}) - set(saved.get("filters") or {})):
        diffs.append(f"filters.{extra}: not in the saved settings, still running")
    return diffs


def render_rear_dba_camilladsp_yaml(
    dba_cfg: DBAConfig,
    audio_cfg: AudioOutputConfig,
    volume_cfg: VolumeConfig,
    sample_rate: int = 96000,
) -> str:
    """Serialize Rear DBA CamillaDSP configuration to YAML."""
    cfg = build_rear_dba_camilladsp_config(dba_cfg, audio_cfg, volume_cfg, sample_rate=sample_rate)
    return yaml.safe_dump(cfg, sort_keys=False)
