"""What the USB DAC is being sent, for the log: connected, playing or idle, format, rate, USB power.

A DAC that shows the wrong mode (DSD on its display while Hydra plays PCM) or comes up noisy after
a power cycle leaves no trace in the playback log. This records each change of the USB side. It only
reads /proc and /sys. It cannot see the DAC's own display.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from pathlib import Path

from app.audio.hotplug import active_output
from app.config import HydraConfig
from app.system.dac_status import PROC_ASOUND, card_dir

logger = logging.getLogger(__name__)

SYS_SOUND = Path("/sys/class/sound")
POLL_S = 2.0


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def parse_stream(text: str) -> dict:
    """The playback part of /proc/asound/cardN/stream0: running, altset and the format of that altset."""
    playback = text.split("Playback:", 1)[1].split("Capture:", 1)[0] if "Playback:" in text else ""
    head, *blocks = re.split(r"^\s*Interface \d+\s*$", playback, flags=re.MULTILINE)
    running = bool(re.search(r"Status:\s*Running", head))
    now = re.search(r"Altset\s*=\s*(\d+)", head)
    formats = {}
    for block in blocks:
        alt, fmt = re.search(r"Altset (\d+)", block), re.search(r"Format:\s*(.+)", block)
        if alt and fmt:
            formats[alt.group(1)] = fmt.group(1).strip()
    altset = now.group(1) if running and now else ""
    return {"running": running, "altset": altset, "usb_format": formats.get(altset, "")}


def state(device_id: str, proc: Path = PROC_ASOUND, sys_sound: Path = SYS_SOUND) -> dict | None:
    """The USB DAC behind ``hw:N,0``: None when this is not a USB device name, {present: False} when gone."""
    m = re.match(r"^(?:plug)?hw:(\d+)", device_id or "")
    if not m:
        return None
    card = f"card{m.group(1)}"
    usbid = _read(proc / card / "usbid")
    if not usbid:
        return None if (proc / card).is_dir() else {"present": False}
    out = {"present": True, "usbid": usbid, "name": _read(proc / card / "id"), **parse_stream(_read(proc / card / "stream0"))}
    base = card_dir(device_id)
    hw = _read(base / "hw_params") if base else ""
    out["format"] = found.group(1) if (found := re.search(r"^format:\s*(\S+)", hw, re.MULTILINE)) else ""
    out["rate"] = int(found.group(1)) if (found := re.search(r"^rate:\s*(\d+)", hw, re.MULTILINE)) else 0
    power = (sys_sound / card / "device").resolve().parent / "power"
    out["power"] = _read(power / "control")
    out["asleep"] = _read(power / "runtime_status") == "suspended"
    return out


def is_dsd(info: dict) -> bool:
    return "DSD" in (info.get("usb_format", "") + info.get("format", "")).upper()


def describe(info: dict) -> str:
    if not info.get("present"):
        return "not connected"
    who = f"{info.get('name') or 'USB DAC'} ({info['usbid']})"
    power = f"USB power control {info.get('power') or 'unknown'}{', ASLEEP' if info.get('asleep') else ''}"
    if not info.get("running"):
        return f"{who}: connected but idle, nothing is being sent to it; {power}"
    return (
        f"{who}: playing {info.get('usb_format') or info.get('format') or '?'} at {info.get('rate') or '?'} Hz "
        f"(USB altset {info.get('altset') or '?'}); {power}"
    )


class Watch:
    def __init__(self) -> None:
        self.last: str | None = None

    def look(self, info: dict | None) -> None:
        """Log ``info`` if it differs from the last look."""
        if info is None:
            self.last = None
            return
        line = describe(info)
        if line == self.last:
            return
        self.last = line
        if is_dsd(info):
            logger.error("[dac] %s. Hydra Sound never sends DSD: switch the amplifier off and check the DAC.", line)
        elif not info.get("present") or info.get("asleep"):
            logger.warning("[dac] %s", line)
        else:
            logger.info("[dac] %s", line)


async def run(get_cfg: Callable[[], HydraConfig]) -> None:
    watch = Watch()
    while True:
        try:
            watch.look(await asyncio.to_thread(state, active_output(get_cfg()).device_id))
        except Exception:
            logger.debug("[dac] could not be read", exc_info=True)
        await asyncio.sleep(POLL_S)
