"""Read the position of a playing ALSA hardware DAC from /proc/asound (used for timing logs only)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

PROC_ASOUND = Path("/proc/asound")


@dataclass(frozen=True)
class DacStatus:
    running: bool
    hw_ptr: int  # frames the DAC has played since it was started
    appl_ptr: int  # frames the player has handed to the driver
    trigger_time: str  # changes when the DAC is restarted (underrun)
    rate: int = 0
    period_size: int = 0
    buffer_size: int = 0


def _fields(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition(":")
        if sep:
            out[key.strip()] = value.strip()
    return out


def read_dac_status(device_id: str) -> DacStatus | None:
    """Status of ``hw:2,0`` / ``hw:CARD=name,DEV=0``; None when it is not open or cannot be read."""
    m = re.match(r"^(?:plug)?hw:(?:CARD=)?([A-Za-z0-9_]+)(?:,(?:DEV=)?(\d+))?", device_id or "")
    if not m:
        return None
    card = f"card{m.group(1)}" if m.group(1).isdigit() else m.group(1)
    base = PROC_ASOUND / card / f"pcm{m.group(2) or 0}p" / "sub0"
    try:
        st = _fields(base / "status")
        if "hw_ptr" not in st:
            return None  # "closed"
        hw = _fields(base / "hw_params")
        return DacStatus(
            running=st.get("state") == "RUNNING",
            hw_ptr=int(st["hw_ptr"]),
            appl_ptr=int(st["appl_ptr"]),
            trigger_time=st.get("trigger_time", ""),
            rate=int(hw.get("rate", "0").split()[0]),
            period_size=int(hw.get("period_size", "0")),
            buffer_size=int(hw.get("buffer_size", "0")),
        )
    except (OSError, ValueError, KeyError, IndexError):
        return None
