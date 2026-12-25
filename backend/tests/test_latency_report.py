"""The latency section of the downloaded log."""

from __future__ import annotations

from app.config import EQPreset, HydraConfig
from app.system import dac_status, latency_report


def test_measured_results_are_kept_and_reported(tmp_path) -> None:
    cfg = HydraConfig()
    assert "no Latency Test saved" in "\n".join(latency_report.latency_lines(cfg, tmp_path))
    latency_report.save_results(
        tmp_path,
        version="v7.2.0",
        interface="Scarlett 16i16",
        baseline_ms=3.1,
        results=[
            {"mode": "standard", "ok": True, "ms": 71.7, "feet": 80.8, "plus_minus_ms": 0.1, "note": ""},
            {"mode": "lowest", "ok": False, "error": "no chirps"},
        ],
    )
    text = "\n".join(latency_report.latency_lines(cfg, tmp_path))
    assert "Hydra v7.2.0, Scarlett 16i16" in text
    assert "standard: 71.70 ms = 80.8 ft, +/- 0.1 ms" in text
    assert "lowest: no result (no chirps)" in text


def test_live_output_and_delays(tmp_path, monkeypatch) -> None:
    proc = tmp_path / "proc"
    sub = proc / "card1" / "pcm0p" / "sub0"
    sub.mkdir(parents=True)
    monkeypatch.setattr(dac_status, "PROC_ASOUND", proc)
    cfg = HydraConfig()
    cfg.audio.device_id = "hw:1,0"
    cfg.eq_presets = [EQPreset(id="p1", name="Room", left_delay_ms=1.5)]
    cfg.outputs[0].eq_preset_id, cfg.outputs[0].eq_enabled = "p1", True
    cfg.dba.enabled = True

    (sub / "hw_params").write_text("closed\n", encoding="utf-8")
    assert "not playing at the moment" in "\n".join(latency_report.latency_lines(cfg, tmp_path))

    (sub / "hw_params").write_text(
        "access: MMAP_INTERLEAVED\nformat: S32_LE\nchannels: 2\nrate: 96000 (96000/1)\nperiod_size: 960\nbuffer_size: 3840\n",
        encoding="utf-8",
    )
    text = "\n".join(latency_report.latency_lines(cfg, tmp_path))
    assert "96000 Hz S32_LE 2 ch, period 960 frames (10.0 ms), buffer 3840 frames (40.0 ms)" in text
    assert "Main: Room EQ delay L 1.50 / R 0.00 ms" in text
    assert f"DBA rear: {cfg.dba.rear_delay_ms:.2f} ms" in text
