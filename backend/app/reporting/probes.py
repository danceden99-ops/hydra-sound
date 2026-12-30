"""Phase 3: Best-effort hardware wear probes and calibration/loop-test reminders."""

from __future__ import annotations

import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def probe_flash_wear(device: str = "/dev/mmcblk0") -> dict[str, Any] | None:
    """Read eMMC/SD life-time estimates via ``mmc-utils`` when available (read-only)."""
    if not shutil.which("mmc") or not Path(device).exists():
        return None
    try:
        res = subprocess.run(
            ["mmc", "extcsd", "read", device],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if res.returncode != 0:
            return None
        info: dict[str, Any] = {"device": device}
        for line in res.stdout.splitlines():
            low = line.lower()
            if "pre_eol_info" in low or "life_time_est" in low:
                key, _, val = line.partition(":")
                info[key.strip()] = val.strip()
        return info if len(info) > 1 else None
    except Exception:
        return None


def probe_partitions() -> list[dict[str, Any]]:
    """Return free/total GB for ``/`` and ``/boot`` (when present)."""
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for mount in ("/", "/boot"):
        p = Path(mount)
        if not p.exists():
            continue
        try:
            dev = p.stat().st_dev
            if dev in seen:
                continue
            seen.add(dev)
            u = shutil.disk_usage(p)
            out.append(
                {
                    "mount": mount,
                    "free_gb": round(u.free / (1024**3), 1),
                    "total_gb": round(u.total / (1024**3), 1),
                }
            )
        except OSError:
            continue
    return out


def maintenance_reminders(conf_results: list[dict], *, max_days: int = 180) -> list[str]:
    """Generate semi-annual calibration / loop-test reminders from confidence history."""
    reminders: list[str] = []
    now = datetime.now(UTC).timestamp()
    for test_name, label in (
        ("adat", "ADAT optical loopback verification"),
        ("dsp", "Audio Path Check"),
    ):
        newest: float | None = None
        for r in conf_results:
            if r.get("test") != test_name:
                continue
            raw = str(r.get("when") or "")
            try:
                ts = datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            if newest is None or ts > newest:
                newest = ts
        if newest is None:
            reminders.append(f"Reminder: no {label} recorded yet.")
        elif (now - newest) / 86400.0 > max_days:
            age = int((now - newest) / 86400.0)
            reminders.append(f"Reminder: last {label} was {age} days ago (>{max_days}d).")
    return reminders
