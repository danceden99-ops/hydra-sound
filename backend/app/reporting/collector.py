"""RAM-first telemetry accumulator for the Weekly Health & Utilization Digest.

All counters live in memory and are flushed to a compact JSON file next to ``config.json``
at most once every 24 hours and during clean shutdown. Works even when persistent file
logging is disabled.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.system.safe_file import write_safely

STATE_FILE = "reporting_stats.json"
FLUSH_INTERVAL_S = 24 * 3600


def _empty_state(started_at: str | None = None) -> dict[str, Any]:
    now = started_at or datetime.now(UTC).isoformat(timespec="seconds")
    return {
        "period_start": now,
        "last_flush": now,
        "listening_s_by_source": {},
        "listening_s_by_profile": {},
        "listening_s_by_rate": {},
        "volume_samples": 0,
        "volume_sum_pct": 0.0,
        "volume_peak_pct": 0,
        "volume_near_cap_count": 0,
        "xruns_total": 0,
        "xruns_by_kind": {},
        "clipped_samples": 0,
        "undervoltage_events": 0,
        "thermal_throttle_events": 0,
        "output_check_stops": 0,
        "health_transitions": [],
        "auto_confidence_runs": [],
    }


class UsageCollector:
    """Thread-safe in-memory weekly telemetry collector."""

    def __init__(self, config_dir: Path) -> None:
        self.path = config_dir / STATE_FILE
        self._lock = threading.Lock()
        self._last_flush_mono = time.monotonic()
        self._last_tick_mono = time.monotonic()
        self._last_health = "ok"
        self._data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return _empty_state()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                base = _empty_state(raw.get("period_start"))
                base.update(raw)
                return base
        except (OSError, ValueError):
            pass
        return _empty_state()

    def tick(
        self,
        *,
        playing: bool,
        source: str = "",
        profile: str = "",
        sample_rate: int = 0,
        volume_pct: int = 0,
        max_volume_pct: int = 100,
        health_status: str = "ok",
        throttled_hex: str = "0x0",
        now_mono: float | None = None,
    ) -> None:
        now = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            dt = max(0.0, min(60.0, now - self._last_tick_mono))
            self._last_tick_mono = now
            if playing and dt > 0:
                src = source or "unknown"
                prof = profile or "default"
                rate = f"{sample_rate} Hz" if sample_rate else "unknown"
                by_src = self._data["listening_s_by_source"]
                by_prof = self._data["listening_s_by_profile"]
                by_rate = self._data["listening_s_by_rate"]
                by_src[src] = round(by_src.get(src, 0.0) + dt, 2)
                by_prof[prof] = round(by_prof.get(prof, 0.0) + dt, 2)
                by_rate[rate] = round(by_rate.get(rate, 0.0) + dt, 2)
                self._data["volume_samples"] += 1
                self._data["volume_sum_pct"] += float(volume_pct)
                if volume_pct > self._data["volume_peak_pct"]:
                    self._data["volume_peak_pct"] = int(volume_pct)
                if max_volume_pct > 0 and volume_pct >= max_volume_pct - 5:
                    self._data["volume_near_cap_count"] += 1

            # Track Pi firmware throttle flags (vcgencmd get_throttled).
            try:
                bits = int(throttled_hex, 16) if isinstance(throttled_hex, str) else int(throttled_hex or 0)
            except ValueError:
                bits = 0
            if bits & (0x1 | 0x10000):
                self._data["undervoltage_events"] += 1
            if bits & (0x2 | 0x4 | 0x20000 | 0x40000 | 0x8 | 0x80000):
                self._data["thermal_throttle_events"] += 1

            # Track health transitions (YELLOW / RED entries).
            norm = (health_status or "ok").lower()
            if norm != self._last_health and norm in ("warn", "warning", "yellow", "bad", "error", "red"):
                transitions = self._data["health_transitions"]
                transitions.append(
                    {
                        "when": datetime.now(UTC).isoformat(timespec="seconds"),
                        "from": self._last_health,
                        "to": norm,
                        "source": source or "idle",
                        "profile": profile or "-",
                        "rate": sample_rate or 0,
                    }
                )
                if len(transitions) > 40:
                    del transitions[:-40]
            self._last_health = norm

            if now - self._last_flush_mono >= FLUSH_INTERVAL_S:
                self._flush_unlocked()

    def record_xrun(self, kind: str = "alsa", count: int = 1) -> None:
        with self._lock:
            self._data["xruns_total"] += int(count)
            by_k = self._data["xruns_by_kind"]
            by_k[kind] = by_k.get(kind, 0) + int(count)

    def record_clipped(self, count: int) -> None:
        if count > 0:
            with self._lock:
                self._data["clipped_samples"] += int(count)

    def record_output_check_stop(self) -> None:
        with self._lock:
            self._data["output_check_stops"] += 1

    def record_confidence_run(self, test: str, follower: str, summary: str) -> None:
        with self._lock:
            runs = self._data["auto_confidence_runs"]
            runs.append(
                {
                    "when": datetime.now(UTC).isoformat(timespec="seconds"),
                    "test": test,
                    "follower": follower,
                    "summary": summary,
                }
            )
            if len(runs) > 25:
                del runs[:-25]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._data))

    def reset_period(self) -> None:
        with self._lock:
            self._data = _empty_state()
            self._flush_unlocked()

    def flush(self) -> None:
        with self._lock:
            self._flush_unlocked()

    def _flush_unlocked(self) -> None:
        self._data["last_flush"] = datetime.now(UTC).isoformat(timespec="seconds")
        self._last_flush_mono = time.monotonic()
        try:
            write_safely(self.path, json.dumps(self._data, indent=2))
        except OSError:
            pass
