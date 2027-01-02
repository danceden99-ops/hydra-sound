"""Hydra's front delay: measured where there is a Latency Test, otherwise a fair estimate, and always labelled."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from app import calibration as cal
from app.audio import interfaces
from app.audio.avr_reader import compute_avr_calibration
from app.audio.latency import estimate_ms
from app.config import EQPreset, HydraConfig
from app.system import latency_report
from app.system.dba_diag import front_delay_summary

REAL = {"standard": 71.7, "low": 40.6, "lowest": 22.7}  # Raspberry Pi 5, Scarlett 16i16, 2026-12-24


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A box that plays through a 16i16, with a saved Latency Test."""
    cfg = HydraConfig()
    cfg.audio.latency_mode, cfg.audio.resample_enabled, cfg.audio.resample_rate = "low", True, 48000
    cfg.avr.baseline = {"distances_ft": {"Front_L": 14.0, "Front_R": 15.2, "Center": 12.8}, "lipsync_ms": 90, "lipsync_mode": "Auto"}
    monkeypatch.setattr(interfaces, "identify", lambda dev: SimpleNamespace(name="Scarlett 16i16"))
    results = [{"mode": m, "ok": True, "ms": ms} for m, ms in REAL.items()]
    latency_report.save_results(tmp_path, version="v7.0.1", interface="Scarlett 16i16", baseline_ms=1.08, results=results)
    return SimpleNamespace(cfg=cfg, folder=tmp_path)


def budget(box, **kw):
    return cal.front_delay_budget(box.cfg, dsp_active=True, measured=latency_report.last_test(box.cfg, box.folder), **kw)


@pytest.mark.parametrize("rate", [44100, 48000, 96000, 192000])
@pytest.mark.parametrize("mode", list(REAL))
def test_the_estimate_is_close_to_what_was_measured(mode, rate) -> None:
    assert sum(estimate_ms(rate, mode)) == pytest.approx(REAL[mode], abs=1.5 if rate != 44100 else 6)


def test_without_a_latency_test_the_delay_is_marked_as_estimated(box) -> None:
    (box.folder / latency_report.RESULTS_FILE).unlink()
    b = budget(box)
    assert b["total_ms"] == pytest.approx(40.0) and b["total_source"] == "estimated"
    assert "not measured" in b["basis"]


def test_a_latency_test_replaces_the_estimate(box) -> None:
    b = budget(box)
    assert (b["total_ms"], b["total_source"]) == (40.6, "measured")
    assert b["terms"][0]["source"] == "measured" and "Scarlett 16i16" in b["basis"]
    assert b["avr"]["suggested_lipsync_ms"] == 49
    assert "total=40.60ms(measured)" in front_delay_summary(box.cfg, box.folder)


def test_a_latency_test_with_another_interface_is_only_an_estimate(box, monkeypatch) -> None:
    monkeypatch.setattr(interfaces, "identify", lambda dev: None)
    b = budget(box)
    assert (b["total_ms"], b["total_source"]) == (40.6, "estimated")
    assert "another output" in b["basis"]


def test_a_mode_without_a_result_is_estimated(box) -> None:
    path = box.folder / latency_report.RESULTS_FILE
    data = json.loads(path.read_text())
    data["results"] = [r if r["mode"] != "low" else {"mode": "low", "ok": False, "error": "silent"} for r in data["results"]]
    path.write_text(json.dumps(data))
    assert budget(box)["total_source"] == "estimated"


def test_delays_from_the_settings_come_on_top(box) -> None:
    box.cfg.eq_presets = [EQPreset(id="p", name="P", left_delay_ms=2.0, right_delay_ms=0.0)]
    box.cfg.outputs[0].eq_enabled, box.cfg.outputs[0].eq_preset_id = True, "p"
    b = budget(box)
    assert (b["total_ms"], b["total_source"]) == (42.6, "measured_plus")


@pytest.mark.parametrize("text", ["", "{", "[]", '{"results": [{"mode": "low", "ok": true, "ms": "x"}]}', '{"results": [{"ok": true, "ms": 4}]}', '{"results": 5}'])
def test_a_broken_result_file_is_ignored(box, text) -> None:
    (box.folder / latency_report.RESULTS_FILE).write_text(text)
    assert latency_report.last_test(box.cfg, box.folder) is None


def test_the_avr_helper_says_where_hydras_delay_comes_from(box) -> None:
    base = box.cfg.avr.baseline
    unknown = compute_avr_calibration(baseline=base, after=None)
    assert unknown["hydra_delay_source"] == "none" and any("not known yet" in w for w in unknown["warnings"])
    entered = compute_avr_calibration(baseline=base, after=None, manual_hydra_ms=40.6)
    assert entered["hydra_delay_source"] == "entered" and not any("not known yet" in w for w in entered["warnings"])
    after = {"distances_ft": {"Front_L": 59.7, "Front_R": 60.9, "Center": 12.8}}
    assert compute_avr_calibration(baseline=base, after=after)["hydra_delay_source"] == "avr_sweep"
