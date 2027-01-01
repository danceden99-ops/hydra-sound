"""Unit tests for the FIR load & thermal confidence test helper."""

from __future__ import annotations

import threading

from app.system import fir_stress


def test_durations() -> None:
    assert fir_stress.FIR_DURATIONS == (60, 300)
    assert fir_stress.STRESS_DURATIONS == (60, 300, 3600)


def test_fir_stats_grading() -> None:
    s = fir_stress.FirStats(seconds=60, elapsed=60.0, blocks=600)
    s.add_sample({"cpu_pct": 55.0, "cpu_c": 52.0, "rp1_c": 54.0, "fan_rpm": 1200.0, "fan_pct": 30.0, "throttle_now": []})
    grade, summary = s.grade_and_summary()
    assert grade == "pass"
    assert "600 blocks" in summary
    assert "52.0 C" in summary
    assert "fan 1200 rpm max" in summary
    assert "no throttling" in summary

    s.add_sample({"cpu_pct": 70.0, "cpu_c": 76.0, "rp1_c": 58.0, "fan_rpm": 2500.0, "fan_pct": 60.0, "throttle_now": []})
    assert s.grade_and_summary()[0] == "warn"

    s.add_sample({"cpu_pct": 85.0, "cpu_c": 83.0, "rp1_c": 62.0, "fan_rpm": 4000.0, "fan_pct": 100.0, "throttle_now": []})
    assert s.grade_and_summary()[0] == "fail"

    t = fir_stress.FirStats(seconds=60, elapsed=10.0, blocks=100)
    t.add_sample({"cpu_pct": 50.0, "cpu_c": 45.0, "throttle_now": ["undervoltage_now"]})
    grade, summary = t.grade_and_summary()
    assert grade == "fail"
    assert "undervoltage_now" in summary


def test_format_thermal_line() -> None:
    line = fir_stress.format_thermal_line(
        {"cpu_pct": 42.0, "cpu_c": 50.0, "rp1_c": 52.0, "fan_rpm": 900.0, "fan_pct": 25.0, "clock_mhz": 2400.0, "throttle_now": []}
    )
    assert "CPU 42%" in line
    assert "50.0 C (122.0 F)" in line
    assert "RP1 52.0 C (125.6 F)" in line
    assert "fan 900 rpm (25%)" in line
    assert "2400 MHz" in line


def test_sample_thermals_real() -> None:
    snap = fir_stress.sample_thermals()
    for key in ("cpu_pct", "cpu_c", "rp1_c", "clock_mhz", "fan_rpm", "fan_pct", "throttle_now", "throttle_raw"):
        assert key in snap
    assert isinstance(snap["cpu_pct"], float)
    assert isinstance(snap["throttle_now"], list)


def test_run_fir_load_stops_promptly(monkeypatch) -> None:
    monkeypatch.setattr(
        fir_stress,
        "sample_thermals",
        lambda: {"cpu_pct": 40.0, "cpu_c": 48.0, "rp1_c": 50.0, "fan_rpm": 0.0, "fan_pct": 0.0, "clock_mhz": 2400.0, "throttle_now": []},
    )
    stop = threading.Event()
    seen: list[int] = []

    def on_sample(stats: fir_stress.FirStats, _snap: dict) -> None:
        seen.append(stats.blocks)
        if stats.blocks >= 2:
            stop.set()

    stats = fir_stress.run_fir_load(60, stop, on_sample)
    assert stats.blocks >= 1
    assert seen
    assert stats.grade_and_summary()[0] == "pass"
