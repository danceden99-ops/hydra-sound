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
    delay: int | None = None  # frames handed over but not played yet, incl. those on the USB bus
    rate: int = 0
    period_size: int = 0
    buffer_size: int = 0
    state: str = ""  # RUNNING, PAUSED, XRUN, ...

    @property
    def played(self) -> int:
        """Frames that have really left the DAC. USB drivers advance ``hw_ptr`` a little early."""
        if self.delay is None or not 0 <= self.appl_ptr - self.delay <= self.hw_ptr:
            return self.hw_ptr
        return self.appl_ptr - self.delay


def _fields(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition(":")
        if sep:
            out[key.strip()] = value.strip()
    return out


def card_dir(device_id: str) -> Path | None:
    """The /proc/asound folder of ``hw:2,0`` / ``hw:CARD=name,DEV=0`` / ``hdmi:CARD=...``, if it exists."""
    m = re.match(r"^(?:(?:plug)?hw|hdmi):(?:CARD=)?([A-Za-z0-9_]+)(?:,(?:DEV=)?(\d+))?", device_id or "")
    if not m:
        return None
    card = f"card{m.group(1)}" if m.group(1).isdigit() else m.group(1)
    base = PROC_ASOUND / card / f"pcm{m.group(2) or 0}p" / "sub0"
    return base if base.is_dir() else None


def read_dac_status(device_id: str) -> DacStatus | None:
    """Position of the DAC; None when it is not open or cannot be read."""
    base = card_dir(device_id)
    if base is None:
        return None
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
            delay=int(st["delay"]) if "delay" in st else None,
            rate=int(hw.get("rate", "0").split()[0]),
            period_size=int(hw.get("period_size", "0")),
            buffer_size=int(hw.get("buffer_size", "0")),
            state=st.get("state", ""),
        )
    except (OSError, ValueError, KeyError, IndexError):
        return None
