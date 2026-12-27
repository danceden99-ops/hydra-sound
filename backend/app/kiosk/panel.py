"""The monitor's own backlight, set over the HDMI cable (DDC/CI). Many monitors do not offer it; then
nothing here does anything, and dimming is left to darker colours.

The level found before the first change is kept in a small file, so that it comes back even after the
box was restarted while the screen was dimmed.
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import time
from pathlib import Path

from app.kiosk.drm import SYS

BRIGHTNESS = 0x10
SILENT = 5
I2C_SLAVE, DDC_ADDRESS = 0x0703, 0x37


class Ddc:
    def __init__(self, card: str, connector: str, sys: Path = SYS) -> None:
        self.fd = -1
        try:
            bus = os.path.basename(os.path.realpath(sys / f"{card}-{connector}" / "ddc"))
            if not bus.startswith("i2c-"):
                return
            subprocess.run(["modprobe", "i2c-dev"], capture_output=True, check=False, timeout=10)
            self.fd = os.open(f"/dev/{bus}", os.O_RDWR | os.O_CLOEXEC)
            fcntl.ioctl(self.fd, I2C_SLAVE, DDC_ADDRESS)
        except (OSError, subprocess.SubprocessError):
            self.close()

    def _send(self, body: list[int]) -> None:
        check = DDC_ADDRESS << 1
        for byte in body:
            check ^= byte
        os.write(self.fd, bytes([*body, check]))

    def read(self, code: int = BRIGHTNESS) -> tuple[int, int] | None:
        """(value, largest value), or None if the monitor does not answer."""
        if self.fd < 0:
            return None
        for _ in range(3):
            try:
                self._send([0x51, 0x82, 0x01, code])
                time.sleep(0.05)
                r = os.read(self.fd, 11)
                if len(r) == 11 and r[2] == 0x02 and r[3] == 0 and r[4] == code:
                    return r[8] << 8 | r[9], r[6] << 8 | r[7]
            except OSError:
                pass
            time.sleep(0.1)
        return None

    def write(self, value: int, code: int = BRIGHTNESS) -> None:
        if self.fd < 0:
            return
        try:
            self._send([0x51, 0x84, 0x03, code, value >> 8, value & 0xFF])
            time.sleep(0.1)
        except OSError:
            pass

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
        self.fd = -1


class Backlight:
    """``set`` asks for a level for a stage; it writes only when what is asked for changes.
    ``tell(text, bad)`` hears of every change, for the log."""

    def __init__(self, ddc, store: Path, tell=lambda text, bad=False: None) -> None:
        self.ddc, self.store, self.tell = ddc, store, tell
        self.asked: tuple | None = None
        self._silent = 0  # unanswered questions in a row

    def _kept(self) -> int | None:
        try:
            return int(self.store.read_text(encoding="ascii"))
        except (OSError, ValueError):
            return None

    def set(self, full: int, percent: int) -> None:
        """``full``: the level in percent for the bright picture, 0 = as set on the monitor.
        ``percent``: of that, for now (100 = the bright picture)."""
        if (full, percent) == self.asked:
            return
        now = self.ddc.read()
        if now is None:  # no answer (yet): tried again the next time
            self._silent += 1
            if self._silent == SILENT:  # a monitor may need some seconds after it wakes
                self.tell("the monitor does not answer over DDC/CI, so its backlight stays as it is", True)
            return
        self._silent = 0
        kept = self._kept()
        own = now[0] if kept is None else kept
        base = round(now[1] * full / 100) if full else own
        level = round(base * percent / 100)
        if level == own:
            self._change(own, now, "the monitor's own level is back" if kept is not None else "the monitor's own level")
            self.store.unlink(missing_ok=True)
        else:
            if kept is None:
                try:
                    self.store.write_text(str(own), encoding="ascii")
                except OSError:
                    return  # without the note the old level could be lost, so leave it alone
            self._change(level, now, f"{percent}% of the bright picture" if percent != 100 else "the bright picture")
        self.asked = (full, percent)

    def _change(self, level: int, before: tuple[int, int] | None, what: str) -> None:
        after = self._write(level)
        if before is not None and before[0] == level and after == level:
            return  # it was there already
        self.tell(f"backlight: asked for {level}{f' of {before[1]}' if before else ''} ({what}), the monitor reports {'nothing' if after is None else after}", after != level)

    def _write(self, level: int) -> int | None:
        """What the monitor reports afterwards."""
        now = None
        for _ in range(3):
            self.ddc.write(level)
            now = self.ddc.read()
            if now is None or now[0] == level:
                break
        return now[0] if now else None

    def restore(self) -> None:
        kept = self._kept()
        if kept is not None:
            self._change(kept, None, "the monitor's own level is back")
            self.store.unlink(missing_ok=True)
        self.asked = None
