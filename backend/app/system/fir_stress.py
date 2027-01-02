"""In-memory FIR convolution load & thermal stress test helper for Confidence Tests.

Runs continuous 65,536-tap FFT FIR convolution purely in memory (zero audio device access)
while sampling CPU load, CPU temperature, RP1 chip temperature, fan speed/power, and firmware
throttling flags via ``app.system.cooling`` and ``app.system.diagnostics``.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np
from app.system import cooling

FIR_DURATIONS = (60, 300)
STRESS_DURATIONS = (60, 300, 3600)
TAPS = 65536
BLOCK = 2048
CHANNELS = 2
SAMPLE_INTERVAL_S = 2.0
WARN_TEMP_C = 75.0
FAIL_TEMP_C = 82.0


def _c_to_f(c: float | None) -> float | None:
    return None if c is None else (c * 9.0 / 5.0 + 32.0)


def sample_thermals() -> dict:
    """Single best-effort snapshot of CPU load, temperatures, fan, clock, and throttling."""
    import psutil
    from app.system.diagnostics import get_throttled
    from app.system.monitor import get_cpu_temperature_c

    cpu_pct = float(psutil.cpu_percent(interval=None))
    cpu_c = get_cpu_temperature_c()
    rp1_c = cooling.read_board_c()
    clock_mhz = cooling.read_clock_mhz()
    fan = cooling.read_fan()
    th = get_throttled() if _has_throttled() else {}
    now_flags = [k for k, v in th.items() if v is True and k.endswith("_now")]
    return {
        "cpu_pct": round(cpu_pct, 1),
        "cpu_c": None if cpu_c is None else round(cpu_c, 1),
        "rp1_c": None if rp1_c is None else round(rp1_c, 1),
        "clock_mhz": None if clock_mhz is None else round(clock_mhz, 0),
        "fan_rpm": None if "rpm" not in fan else round(fan["rpm"], 0),
        "fan_pct": None if "power" not in fan else round(fan["power"], 0),
        "throttle_now": now_flags,
        "throttle_raw": th.get("raw", ""),
    }


def _has_throttled() -> bool:
    try:
        from app.system.diagnostics import get_throttled

        return bool(get_throttled().get("available"))
    except Exception:
        return False


def format_thermal_line(snap: dict) -> str:
    parts = [f"CPU {snap['cpu_pct']:.0f}%"]
    if snap.get("cpu_c") is not None:
        parts.append(f"temp {snap['cpu_c']:.1f} C ({_c_to_f(snap['cpu_c']):.1f} F)")
    if snap.get("rp1_c") is not None:
        parts.append(f"RP1 {snap['rp1_c']:.1f} C ({_c_to_f(snap['rp1_c']):.1f} F)")
    if snap.get("fan_rpm") is not None:
        fan_txt = f"fan {snap['fan_rpm']:.0f} rpm"
        if snap.get("fan_pct") is not None:
            fan_txt += f" ({snap['fan_pct']:.0f}%)"
        parts.append(fan_txt)
    if snap.get("clock_mhz") is not None:
        parts.append(f"{snap['clock_mhz']:.0f} MHz")
    if snap.get("throttle_now"):
        parts.append(f"THROTTLING: {', '.join(snap['throttle_now'])}")
    return " | ".join(parts)


@dataclass
class FirStats:
    seconds: int
    elapsed: float = 0.0
    blocks: int = 0
    cpu_sum: float = 0.0
    cpu_max: float = 0.0
    cpu_samples: int = 0
    cpu_c_sum: float = 0.0
    cpu_c_max: float | None = None
    cpu_c_samples: int = 0
    rp1_c_max: float | None = None
    fan_rpm_max: float | None = None
    fan_pct_max: float | None = None
    throttle_seen: list[str] = field(default_factory=list)
    last_snap: dict = field(default_factory=dict)

    def add_sample(self, snap: dict) -> None:
        self.last_snap = snap
        self.cpu_sum += snap["cpu_pct"]
        self.cpu_max = max(self.cpu_max, snap["cpu_pct"])
        self.cpu_samples += 1
        if snap.get("cpu_c") is not None:
            c = snap["cpu_c"]
            self.cpu_c_sum += c
            self.cpu_c_max = c if self.cpu_c_max is None else max(self.cpu_c_max, c)
            self.cpu_c_samples += 1
        if snap.get("rp1_c") is not None:
            r = snap["rp1_c"]
            self.rp1_c_max = r if self.rp1_c_max is None else max(self.rp1_c_max, r)
        if snap.get("fan_rpm") is not None:
            f = snap["fan_rpm"]
            self.fan_rpm_max = f if self.fan_rpm_max is None else max(self.fan_rpm_max, f)
        if snap.get("fan_pct") is not None:
            fp = snap["fan_pct"]
            self.fan_pct_max = fp if self.fan_pct_max is None else max(self.fan_pct_max, fp)
        for flag in snap.get("throttle_now") or []:
            if flag not in self.throttle_seen:
                self.throttle_seen.append(flag)

    @property
    def blocks_per_s(self) -> float:
        return self.blocks / self.elapsed if self.elapsed > 0 else 0.0

    @property
    def cpu_avg(self) -> float:
        return self.cpu_sum / self.cpu_samples if self.cpu_samples else 0.0

    @property
    def cpu_c_avg(self) -> float | None:
        return self.cpu_c_sum / self.cpu_c_samples if self.cpu_c_samples else None

    def numbers(self) -> dict:
        return {
            "blocks": self.blocks, "blocks_per_s": round(self.blocks_per_s, 1), "cpu_avg_pct": round(self.cpu_avg, 1), "cpu_max_pct": self.cpu_max,
            "cpu_avg_c": None if self.cpu_c_avg is None else round(self.cpu_c_avg, 1), "cpu_max_c": self.cpu_c_max, "rp1_max_c": self.rp1_c_max,
            "fan_max_rpm": self.fan_rpm_max, "throttling": list(self.throttle_seen),
        }  # fmt: skip

    def grade_and_summary(self) -> tuple[str, str]:
        grade = "pass"
        if self.throttle_seen or (self.cpu_c_max is not None and self.cpu_c_max >= FAIL_TEMP_C):
            grade = "fail"
        elif self.cpu_c_max is not None and self.cpu_c_max >= WARN_TEMP_C:
            grade = "warn"
        bits = [
            f"{self.blocks:,} blocks ({self.blocks_per_s:.0f}/s, {TAPS:,}-tap FFT)",
            f"CPU {self.cpu_avg:.0f}% avg / {self.cpu_max:.0f}% peak",
        ]
        if self.cpu_c_max is not None:
            avg_txt = f"{self.cpu_c_avg:.1f} C avg / " if self.cpu_c_avg is not None else ""
            bits.append(f"CPU temp {avg_txt}{self.cpu_c_max:.1f} C ({_c_to_f(self.cpu_c_max):.1f} F) max")
        if self.rp1_c_max is not None:
            bits.append(f"RP1 {self.rp1_c_max:.1f} C ({_c_to_f(self.rp1_c_max):.1f} F) max")
        if self.fan_rpm_max is not None:
            fan_txt = f"fan {self.fan_rpm_max:.0f} rpm max"
            if self.fan_pct_max is not None:
                fan_txt += f" ({self.fan_pct_max:.0f}%)"
            bits.append(fan_txt)
        if self.throttle_seen:
            bits.append(f"throttling: {', '.join(self.throttle_seen)}")
        else:
            bits.append("no throttling")
        return grade, "; ".join(bits)


def run_fir_load(
    seconds: int,
    stop: threading.Event,
    on_sample: Callable[[FirStats, dict], None] | None = None,
) -> FirStats:
    """Run real 2-channel 65,536-tap FFT overlap-save FIR convolution in memory for ``seconds``."""
    fft_n = TAPS + BLOCK
    rng = np.random.default_rng(42)
    h_spec = [np.fft.rfft(rng.normal(0.0, 1e-3, TAPS), n=fft_n) for _ in range(CHANNELS)]
    buf = [np.zeros(fft_n, dtype=np.float64) for _ in range(CHANNELS)]
    # Prime psutil baseline before the timed loop.
    sample_thermals()
    stats = FirStats(seconds=seconds)
    start = time.monotonic()
    next_sample = start
    end = start + seconds
    while not stop.is_set():
        now = time.monotonic()
        if now >= end:
            break
        for ch in range(CHANNELS):
            x = rng.normal(0.0, 0.1, BLOCK)
            buf[ch][:-BLOCK] = buf[ch][BLOCK:]
            buf[ch][-BLOCK:] = x
            y = np.fft.irfft(np.fft.rfft(buf[ch]) * h_spec[ch], n=fft_n)[-BLOCK:]
            _ = float(y[0])
        stats.blocks += 1
        stats.elapsed = now - start
        if now >= next_sample:
            snap = sample_thermals()
            stats.add_sample(snap)
            if on_sample is not None:
                on_sample(stats, snap)
            next_sample = now + SAMPLE_INTERVAL_S
    stats.elapsed = max(time.monotonic() - start, 0.001)
    snap = sample_thermals()
    stats.add_sample(snap)
    if on_sample is not None:
        on_sample(stats, snap)
    return stats
