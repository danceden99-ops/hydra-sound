"""Sample configs and a renderer for CamillaDSP YAML snapshot tests.

`render_all()` uses only the classic config API (`cfg.audio`, `cfg.volume`, `cfg.eq`,
`cfg.dba`), so the same file runs against the pre-v2 code to produce the golden
snapshots in ``fixtures/camilladsp_snapshots/`` and against the current code to check
that the config_version 2 migration changes nothing in the generated YAML.

Regenerate the goldens (only from a commit *before* a deliberate YAML change):
    PYTHONPATH=<repo>/backend python backend/tests/camilladsp_snapshot_cases.py <out_dir>
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

PEQ_PRESET = {
    "id": "living",
    "name": "Living room",
    "source_type": "manual",
    "bands": [
        {"type": "Peaking", "freq": 42.0, "gain": -6.5, "q": 4.0},
        {"type": "LowShelf", "freq": 105.0, "gain": 2.0, "q": 0.7, "channel": "left"},
        {"type": "Highpass", "freq": 18.0, "q": 0.707},
        {"type": "Peaking", "freq": 3000.0, "gain": -2.0, "q": 1.0, "enabled": False},
    ],
    "left_delay_ms": 0.35,
}
FIR_PRESET = {
    "id": "fir96",
    "name": "rePhase 96k",
    "source_type": "rephase_fir",
    "left_impulse_path": "/var/lib/hydrasound/fir/left.wav",
    "right_impulse_path": "/var/lib/hydrasound/fir/right.wav",
    "impulse_sample_rate": 96000,
    "impulse_taps": 65536,
    "impulse_peak_gain_db": -1.5,
}
USB_DAC = {"device_id": "hw:CARD=D90,DEV=0", "device_name": "Topping D90", "alsa_card_id": "D90"}

SAMPLES: dict[str, dict] = {
    "default": {},
    "bitperfect_usb_hw_volume": {
        "audio": USB_DAC,
        "volume": {"mode": "hardware", "hardware_mixer_name": "D90", "current_volume": 50},
    },
    "software_volume_resample": {
        "audio": {**USB_DAC, "bit_perfect": False, "resample_enabled": True, "resample_rate": 192000,
                  "resample_bit_depth": 32, "resample_algorithm": "SincHigh", "dsp_headroom_db": 4.5},
        "volume": {"mode": "software", "curve": "linear", "max_volume": 85, "current_volume": 60, "muted": True},
    },
    "room_eq_peq": {
        "audio": {**USB_DAC, "bit_perfect": False},
        "volume": {"mode": "software", "current_volume": 40},
        "eq": {"enabled": True, "active_preset_id": "living", "presets": [PEQ_PRESET, FIR_PRESET]},
    },
    "room_eq_fir": {
        "audio": {**USB_DAC, "bit_perfect": False, "resample_enabled": True, "resample_rate": 48000},
        "volume": {"mode": "software"},
        "eq": {"enabled": True, "active_preset_id": "fir96", "presets": [PEQ_PRESET, FIR_PRESET]},
    },
    "room_eq_disabled_preset_kept": {
        "eq": {"enabled": False, "active_preset_id": "living", "presets": [PEQ_PRESET]},
    },
    "hdmi_spdif_dither": {
        "audio": {"device_id": "hw:1,0", "device_name": "vc4-hdmi-0 HDMI", "bit_perfect": False,
                  "resample_enabled": True, "resample_rate": 96000, "resample_bit_depth": 24,
                  "dither_24bit_spdif": True},
        "volume": {"mode": "software", "current_volume": 20},
    },
    "aes67_bridge_profile": {
        "system": {"install_profile": "aes67_bridge"},
        "audio": USB_DAC,
        "volume": {"mode": "software"},
        "eq": {"enabled": True, "active_preset_id": "living", "presets": [PEQ_PRESET]},
    },
    "dba_slave_rear": {
        "system": {"install_profile": "dba_slave"},
        "audio": {"device_id": "hw:CARD=Amp,DEV=0", "device_name": "Rear sub amp"},
        "volume": {"mode": "software", "current_volume": 55},
        "dba": {"enabled": True, "rear_delay_ms": 21.3, "absorption_trim_db": -4.5, "lowpass_hz": 90.0,
                "lowpass_slope": 48, "stereo_dba": True, "rear_sub_count": 2,
                "peq_bands": [{"type": "Peaking", "freq": 38.0, "gain": -5.0, "q": 5.0}]},
    },
}


def render_all(validate) -> dict[str, str]:
    """Render every sample with `validate(dict) -> HydraConfig`; returns {filename: yaml}."""
    from app.audio.camilladsp import (
        build_camilladsp_bridge_config,
        build_camilladsp_config,
    )
    from app.audio.dba_pipeline import render_rear_dba_camilladsp_yaml

    out: dict[str, str] = {}
    for name, raw in SAMPLES.items():
        cfg = validate(raw)
        for rate in (44100, 96000):
            data = build_camilladsp_config(cfg.audio, cfg.volume, capture_rate=rate, eq_cfg=cfg.eq)
            out[f"{name}.main_{rate}.yml"] = yaml.safe_dump(data, sort_keys=False)
        data = build_camilladsp_config(cfg.audio, cfg.volume, use_alsa_cdsp=True, eq_cfg=cfg.eq)
        out[f"{name}.alsa_cdsp.yml"] = yaml.safe_dump(data, sort_keys=False)
        data = build_camilladsp_bridge_config(
            cfg.audio, cfg.volume, capture_device="hw:CARD=AVIO,DEV=0", capture_rate=48000, eq_cfg=cfg.eq
        )
        out[f"{name}.bridge.yml"] = yaml.safe_dump(data, sort_keys=False)
        out[f"{name}.rear_dba.yml"] = render_rear_dba_camilladsp_yaml(cfg.dba, cfg.audio, cfg.volume)
    return out


if __name__ == "__main__":
    from app.config import HydraConfig

    target = Path(sys.argv[1])
    target.mkdir(parents=True, exist_ok=True)
    for fname, text in render_all(HydraConfig.model_validate).items():
        (target / fname).write_text(text, encoding="utf-8")
    print(f"wrote {len(list(target.iterdir()))} files to {target}")
