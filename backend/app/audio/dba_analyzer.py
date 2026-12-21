"""REW .txt sweep parser, longitudinal room-mode analyzer, and DBA filter packager."""

from __future__ import annotations

import io
import math
import zipfile

import yaml
from app.audio.dba_pipeline import (
    SPEED_OF_SOUND_M_S,
    compute_rear_dba_delay_ms,
    compute_room_acoustics,
    render_rear_dba_camilladsp_yaml,
)
from app.config import AudioOutputConfig, DBAConfig, VolumeConfig


def parse_rew_txt(text: str) -> tuple[list[float], list[float], list[float]]:
    """Parse a REW ``Export measurement as text`` file into (freqs, spl_db, phase_deg)."""
    freqs: list[float] = []
    spls: list[float] = []
    phases: list[float] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("*"):
            continue
        parts = line.replace(",", " ").split()
        if len(parts) < 2:
            continue
        try:
            f = float(parts[0])
            spl = float(parts[1])
            ph = float(parts[2]) if len(parts) >= 3 else 0.0
        except ValueError:
            continue
        if f > 0:
            freqs.append(f)
            spls.append(spl)
            phases.append(ph)
    if not freqs:
        raise ValueError("No valid frequency/SPL data found in REW .txt file.")
    return freqs, spls, phases


def _interp_spl(freqs: list[float], vals: list[float], target_f: float) -> float:
    """Linearly interpolate a curve at ``target_f``."""
    if target_f <= freqs[0]:
        return vals[0]
    if target_f >= freqs[-1]:
        return vals[-1]
    lo, hi = 0, len(freqs) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if freqs[mid] <= target_f:
            lo = mid
        else:
            hi = mid
    f0, f1 = freqs[lo], freqs[hi]
    if f1 == f0:
        return vals[lo]
    t = (target_f - f0) / (f1 - f0)
    return vals[lo] + t * (vals[hi] - vals[lo])


def find_modal_peaks(
    freqs: list[float],
    spls: list[float],
    f_min: float = 18.0,
    f_max: float = 160.0,
    min_prominence_db: float = 2.5,
) -> list[dict]:
    """Identify local SPL peaks in the modal bass band."""
    band = [(f, s) for f, s in zip(freqs, spls) if f_min <= f <= f_max]
    if len(band) < 5:
        return []
    avg_spl = sum(s for _, s in band) / len(band)
    peaks: list[dict] = []
    for i in range(1, len(band) - 1):
        f_cur, s_cur = band[i]
        if s_cur > band[i - 1][1] and s_cur >= band[i + 1][1]:
            # Estimate local neighborhood baseline within +/- 25% frequency
            nbrs = [s for f, s in band if 0.75 * f_cur <= f <= 1.25 * f_cur]
            local_min = min(nbrs) if nbrs else avg_spl
            prominence = s_cur - local_min
            if prominence >= min_prominence_db:
                peaks.append(
                    {
                        "freq_hz": round(f_cur, 2),
                        "spl_db": round(s_cur, 2),
                        "prominence_db": round(prominence, 2),
                    }
                )
    peaks.sort(key=lambda p: p["prominence_db"], reverse=True)
    return peaks


def analyze_rew_dba(
    left_txt: str,
    right_txt: str,
    rear_txt: str | None = None,
    room_length_m: float = 6.0,
    room_width_m: float = 4.5,
    room_height_m: float = 2.4,
    rear_sub_count: int = 1,
    asymmetric_rear_sub: bool = False,
    front_extra_latency_ms: float = 0.0,
    aes67_link_offset_ms: float = 3.0,
    rear_dac_latency_ms: float = 0.5,
) -> dict:
    """Analyze REW L+R (+ optional Rear) sweeps and synthesize Rear DBA filter settings."""
    lf, lspl, lph = parse_rew_txt(left_txt)
    rf, rspl, rph = parse_rew_txt(right_txt)

    # Common frequency grid across 15 Hz - 250 Hz
    grid_freqs = [f for f in lf if 15.0 <= f <= 250.0]
    if not grid_freqs:
        grid_freqs = [float(f) for f in range(15, 251)]

    combined_spl: list[float] = []
    for f in grid_freqs:
        sl = _interp_spl(lf, lspl, f)
        sr = _interp_spl(rf, rspl, f)
        pl = math.radians(_interp_spl(lf, lph, f))
        pr = math.radians(_interp_spl(rf, rph, f))
        al = 10.0 ** (sl / 20.0)
        ar = 10.0 ** (sr / 20.0)
        cx = al * math.cos(pl) + ar * math.cos(pr)
        cy = al * math.sin(pl) + ar * math.sin(pr)
        mag = math.hypot(cx, cy) / 2.0
        combined_spl.append(round(20.0 * math.log10(max(mag, 1e-6)), 2))

    peaks = find_modal_peaks(grid_freqs, combined_spl)
    acoustics = compute_room_acoustics(
        room_length_m=room_length_m,
        room_width_m=room_width_m,
        room_height_m=room_height_m,
        rear_sub_count=rear_sub_count,
        asymmetric_rear_sub=asymmetric_rear_sub,
    )
    nominal_f1 = acoustics["longitudinal_modes_hz"]["f1"]

    # Cross-check nominal f1 against detected peaks within +/- 20%
    matched_f1 = nominal_f1
    for p in peaks:
        if abs(p["freq_hz"] - nominal_f1) / nominal_f1 <= 0.20:
            matched_f1 = p["freq_hz"]
            break

    inferred_length_m = round(SPEED_OF_SOUND_M_S / (2.0 * matched_f1), 3)
    rear_delay_ms = compute_rear_dba_delay_ms(
        room_length_m=inferred_length_m,
        front_extra_latency_ms=front_extra_latency_ms,
        aes67_link_offset_ms=aes67_link_offset_ms,
        rear_dac_latency_ms=rear_dac_latency_ms,
    )

    # Estimate absorption trim (-1.5 dB to -4.5 dB) from modal prominence & optional rear sweep
    top_prom = peaks[0]["prominence_db"] if peaks else 6.0
    absorption_trim_db = round(max(-4.5, min(-1.5, -1.5 - 0.25 * max(0.0, top_prom - 3.0))), 2)
    if rear_txt:
        rear_f, rear_spl, _ = parse_rew_txt(rear_txt)
        front_band = [s for f, s in zip(grid_freqs, combined_spl) if 30.0 <= f <= 80.0]
        rear_band = [s for f, s in zip(rear_f, rear_spl) if 30.0 <= f <= 80.0]
        if front_band and rear_band:
            front_avg = sum(front_band) / len(front_band)
            rear_avg = sum(rear_band) / len(rear_band)
            # Match rear to ~2.5 dB below front
            raw_diff = (front_avg - 2.5) - rear_avg
            absorption_trim_db = round(max(-12.0, min(3.0, raw_diff)), 2)

    lowpass_hz = acoustics["recommended_lowpass_hz"]

    # Up to 3 cut-only PEQ filters for residual non-axial peaks above f1
    peq_recommendations: list[dict] = []
    for p in peaks:
        if abs(p["freq_hz"] - matched_f1) > 4.0 and p["freq_hz"] <= lowpass_hz * 1.5:
            peq_recommendations.append(
                {
                    "channel": "both",
                    "type": "Peaking",
                    "freq": p["freq_hz"],
                    "gain": round(-min(8.0, p["prominence_db"] * 0.65), 1),
                    "q": 4.0,
                    "enabled": True,
                }
            )
        if len(peq_recommendations) >= 3:
            break

    # Predicted DBA Active response curve (attenuates longitudinal modes below lowpass_hz
    # around the bass passband baseline, preserving intentional front-sub shelf level)
    passband_vals = [s for f, s in zip(grid_freqs, combined_spl) if 20.0 <= f <= lowpass_hz]
    mean_spl = (
        (sum(passband_vals) / len(passband_vals)) - 1.5
        if passband_vals
        else (sum(combined_spl) / len(combined_spl))
    )
    predicted_spl: list[float] = []
    for f, s in zip(grid_freqs, combined_spl):
        if f <= lowpass_hz:
            # Smooth modal peaks toward the passband mean
            excess = s - mean_spl
            if excess > 0:
                predicted_spl.append(round(mean_spl + excess * 0.22, 2))
            else:
                predicted_spl.append(round(s + min(3.0, abs(s - mean_spl) * 0.35), 2))
        else:
            predicted_spl.append(s)

    # Modeled Rear DBA Sub output curve (incorporating LPF, Subsonic HPF, and Trim)
    hpf_enabled = asymmetric_rear_sub or rear_sub_count == 1
    hpf_hz = 22.0
    rear_dba_spl: list[float] = []
    rear_parsed = parse_rew_txt(rear_txt) if rear_txt else None
    for f in grid_freqs:
        base_spl = _interp_spl(rear_parsed[0], rear_parsed[1], f) if rear_parsed else mean_spl
        lpf_db = -10.0 * math.log10((1.0 + (f / lowpass_hz) ** 4) ** 2)
        hpf_db = -10.0 * math.log10((1.0 + (hpf_hz / f) ** 4) ** 2) if hpf_enabled else 0.0
        rear_dba_spl.append(round(base_spl + absorption_trim_db + lpf_db + hpf_db, 2))

    return {
        "freqs_hz": [round(f, 2) for f in grid_freqs],
        "front_combined_spl_db": combined_spl,
        "rear_dba_spl_db": rear_dba_spl,
        "predicted_dba_spl_db": predicted_spl,
        "detected_peaks": peaks[:8],
        "nominal_f1_hz": nominal_f1,
        "matched_f1_hz": matched_f1,
        "inferred_room_length_m": inferred_length_m,
        "recommended": {
            "rear_delay_ms": rear_delay_ms,
            "polarity_inverted": True,
            "absorption_trim_db": absorption_trim_db,
            "lowpass_hz": lowpass_hz,
            "lowpass_slope": 24,
            "subsonic_hpf_enabled": asymmetric_rear_sub or rear_sub_count == 1,
            "subsonic_hpf_hz": 22.0,
            "peq_bands": peq_recommendations,
        },
        "acoustics": acoustics,
    }


def build_dba_filter_package_zip(
    dba_cfg: DBAConfig,
    audio_cfg: AudioOutputConfig,
    volume_cfg: VolumeConfig,
    analysis: dict | None = None,
) -> bytes:
    """Build downloadable ZIP containing Slave CamillaDSP YAML, Master tap YAML, and summary."""
    slave_yml = render_rear_dba_camilladsp_yaml(
        dba_cfg,
        audio_cfg,
        volume_cfg,
        sample_rate=dba_cfg.aes67_sample_rate,
    )
    master_tap = {
        "description": "Hydra Sound Master Post-FIR AES67 Monitor Tap",
        "aes67_multicast": f"{dba_cfg.aes67_multicast_group}:{dba_cfg.aes67_port}",
        "sample_rate": dba_cfg.aes67_sample_rate,
        "encoding": dba_cfg.aes67_encoding,
        "ptime_ms": dba_cfg.aes67_ptime_ms,
        "capture_device": "DAC tee (hydra_dba_out -> /run/hydrasound/dba_tee.sock)",
    }
    master_yml = yaml.safe_dump(master_tap, sort_keys=False)

    summary_lines = [
        "Hydra Sound — Double Bass Array (DBA) Filter & Calibration Summary",
        "=" * 64,
        f"Room Dimensions (L x W x H): {dba_cfg.room_length_m}m x {dba_cfg.room_width_m}m x {dba_cfg.room_height_m}m",
        f"Rear Sub Count: {dba_cfg.rear_sub_count} ({'Asymmetric/Mode Absorber' if dba_cfg.asymmetric_rear_sub else 'Planar Array'})",
        f"Rear Delay: {dba_cfg.rear_delay_ms} ms (subsample: true)",
        f"Polarity: {'Inverted (180 deg)' if dba_cfg.polarity_inverted else 'Normal (0 deg)'}",
        f"Absorption Trim: {dba_cfg.absorption_trim_db} dB",
        f"Low-Pass Filter: {dba_cfg.lowpass_hz} Hz ({dba_cfg.lowpass_slope} dB/oct)",
        f"Subsonic HPF: {'ON @ ' + str(dba_cfg.subsonic_hpf_hz) + ' Hz' if dba_cfg.subsonic_hpf_enabled else 'OFF'}",
        f"AES67 Link: {dba_cfg.aes67_multicast_group}:{dba_cfg.aes67_port} ({dba_cfg.aes67_sample_rate} Hz {dba_cfg.aes67_encoding})",
    ]
    if analysis:
        summary_lines.extend([
            f"Matched Fundamental f1: {analysis.get('matched_f1_hz')} Hz",
            f"Inferred Acoustic Length: {analysis.get('inferred_room_length_m')} m",
        ])

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("hydrasound_dba_slave_camilladsp.yml", slave_yml)
        zf.writestr("hydrasound_dba_master_tap.yml", master_yml)
        zf.writestr("dba_recommendation_summary.txt", "\n".join(summary_lines) + "\n")
    return buf.getvalue()
