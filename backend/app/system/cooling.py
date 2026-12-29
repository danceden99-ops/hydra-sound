"""CPU temperature and fan speed over time, for the log (made for comparing coolers).

One line every five minutes, from a reading every two seconds, and a summary per run in the log header.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

logger = logging.getLogger("app.cooling")

LOG_EVERY_S = 300.0
HOT_C = (60, 70, 80)
SYS = Path("/sys")


def _number(path: Path) -> float | None:
    try:
        return float(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def read_fan(sys: Path = SYS) -> dict[str, float]:
    """rpm, power (percent) and level / levels of the fan on the board's fan connector; empty without one."""
    out: dict[str, float] = {}
    for mon in sorted((sys / "class/hwmon").glob("hwmon*")):
        rpm, pwm = _number(mon / "fan1_input"), _number(mon / "pwm1")
        if rpm is None and "fan" not in _text(mon / "name"):
            continue
        if rpm is not None:
            out["rpm"] = rpm
        if pwm is not None:
            out["power"] = pwm / 255 * 100
        if out:
            break
    if out:
        for dev in sorted((sys / "class/thermal").glob("cooling_device*")):
            if "fan" in _text(dev / "type"):
                level, top = _number(dev / "cur_state"), _number(dev / "max_state")
                if level is not None and top is not None:
                    out["level"], out["levels"] = level, top
                break
    return out


def read_clock_mhz(sys: Path = SYS) -> float | None:
    khz = _number(sys / "devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
    return None if khz is None else khz / 1000


def read_board_c(sys: Path = SYS) -> float | None:
    """The Pi 5's RP1 chip, which sits next to the CPU on the board."""
    for mon in sorted((sys / "class/hwmon").glob("hwmon*")):
        if _text(mon / "name") == "rp1_adc":
            milli = _number(mon / "temp1_input")
            return None if milli is None else milli / 1000
    return None


class _Range:
    def __init__(self) -> None:
        self.n, self.total, self.low, self.high = 0, 0.0, 0.0, 0.0

    def add(self, value: float | None) -> None:
        if value is None:
            return
        self.low = value if not self.n else min(self.low, value)
        self.high = value if not self.n else max(self.high, value)
        self.n += 1
        self.total += value

    def text(self, digits: int = 0) -> str:
        return f"{self.total / self.n:.{digits}f} ({self.low:.{digits}f} to {self.high:.{digits}f})"


class _Period:
    def __init__(self, now: float) -> None:
        self.start = now
        self.temp, self.cpu, self.clock, self.board = _Range(), _Range(), _Range(), _Range()
        self.rpm, self.power, self.playing = _Range(), _Range(), _Range()
        self.hot = dict.fromkeys(HOT_C, 0.0)

    def text(self) -> str:
        parts = [f"CPU {self.temp.text(1)} C"]
        if self.cpu.n:
            parts.append(f"CPU use {self.cpu.text()}%")
        if self.clock.n:
            parts.append(f"clock {self.clock.text()} MHz")
        if self.rpm.n or self.power.n:
            fan = [f"{self.rpm.text()} rpm"] if self.rpm.n else []
            fan += [f"power {self.power.text()}%"] if self.power.n else []
            parts.append("fan " + ", ".join(fan))
        else:
            parts.append("no fan reading")
        if self.board.n:
            parts.append(f"RP1 chip {self.board.text(1)} C")
        if self.playing.n:
            parts.append(f"music playing {self.playing.total / self.playing.n * 100:.0f}% of the time")
        return "; ".join(parts)


class CoolingLog:
    def __init__(self, sys: Path = SYS) -> None:
        self._sys = sys
        self._lock = threading.Lock()
        self._run: _Period | None = None
        self._period: _Period | None = None
        self._last = 0.0
        self._since = ""
        self._fan: dict[str, float] = {}

    def sample(self, temp_c: float | None, cpu_percent: float | None, playing: bool | None, now: float | None = None) -> None:
        """One reading; writes the log line when a period is over."""
        if temp_c is None:
            return
        now = time.monotonic() if now is None else now
        fan, clock, board = read_fan(self._sys), read_clock_mhz(self._sys), read_board_c(self._sys)
        with self._lock:
            if self._run is None or self._period is None:
                self._run, self._period, self._last = _Period(now), _Period(now), now
                self._since = time.strftime("%Y-%m-%d %H:%M")
            step, self._last, self._fan = min(now - self._last, 10.0), now, fan
            for p in (self._run, self._period):
                p.temp.add(temp_c)
                p.cpu.add(cpu_percent)
                p.clock.add(clock)
                p.board.add(board)
                p.rpm.add(fan.get("rpm"))
                p.power.add(fan.get("power"))
                p.playing.add(None if playing is None else float(playing))
                for limit in HOT_C:
                    p.hot[limit] += step if temp_c >= limit else 0.0
            if now - self._period.start < LOG_EVERY_S:
                return
            done, self._period = self._period, _Period(now)
        level = f"; fan level now {fan['level']:.0f} of {fan['levels']:.0f}" if "level" in fan else ""
        logger.info("[cooling] last %.0f min, average (lowest to highest): %s%s", (now - done.start) / 60, done.text(), level)

    def summary(self) -> list[str]:
        """For the log header: this run of Hydra Sound as a whole."""
        with self._lock:
            if self._run is None:
                return []
            hot = ", ".join(f"{limit} C or more for {self._run.hot[limit] / 60:.0f} min" for limit in HOT_C)
            return [f"cooling since {self._since}, average (lowest to highest): {self._run.text()}", f"cooling: CPU at {hot}"]


COOLING = CoolingLog()
