"""How steadily a rear or subwoofer box plays, in numbers that can be compared between boards.

One line an hour and a summary per run in the log header: stalls and their causes, how close the sound was to its right
place, USB and interrupts, PTP. The receiver process (rear_engine.py) measures the first two; the rest is read here every
few seconds while it plays.
"""

from __future__ import annotations

import logging
import os
import re
import statistics
import threading
import time
from collections import Counter, deque
from pathlib import Path

logger = logging.getLogger("app.rear_stats")

LOG_EVERY_S = 3600.0
SAMPLE_S = 5.0
PTP_EVERY_S = 50.0  # the clock is also read whenever there was trouble; those readings must not weigh more
USB_LINES = 10  # kernel messages about USB written to the log one by one, per period
PROC = Path("/proc")
CAUSES = {
    "cpu": "waited for a core",
    "woke": "woken late by the system",
    "own": "the receiver's own work",
    "full": "CamillaDSP took no audio",
    "driver": "sound driver slow",
    "held": "held up by interrupts or a driver",
    "player": "CamillaDSP or DAC driver",
}
_USB_ROW = re.compile(r"usb|dwc2|dwc3|xhci|ehci|ohci", re.IGNORECASE)
_USB_TROUBLE = re.compile(r"error|reset|disconnect|fail|time[d ]*out|babble|cannot|can't|not accept|over-?current|new \S+ usb device", re.IGNORECASE)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def read_usb_interrupts(proc: Path = PROC) -> list[int]:
    """USB interrupts so far, per core."""
    lines = _read(proc / "interrupts").splitlines()
    cores = len(lines[0].split()) if lines else 0
    out = [0] * cores
    for line in lines[1:]:
        cells = line.split()[1 : cores + 1]
        if _USB_ROW.search(line) and len(cells) == cores and all(c.isdigit() for c in cells):
            out = [a + int(c) for a, c in zip(out, cells, strict=True)]
    return out


def read_core_times(proc: Path = PROC) -> list[tuple[int, int]]:
    """(time spent on interrupts, all time) so far, per core, in clock ticks."""
    out = []
    for line in _read(proc / "stat").splitlines():
        if re.match(r"cpu\d", line):
            t = [int(x) for x in line.split()[1:9]]
            out.append((t[5] + t[6], sum(t)))
    return out


def read_programs(proc: Path = PROC) -> dict[int, tuple[str, int]]:
    """Name and processor time (clock ticks) of every program."""
    out = {}
    try:
        names = os.listdir(proc)
    except OSError:
        return out
    for pid in names:
        if pid.isdigit() and (text := _read(proc / pid / "stat")):
            name, _, rest = text.partition("(")[2].rpartition(")")
            cells = rest.split()
            if len(cells) > 12:
                out[int(pid)] = (name, int(cells[11]) + int(cells[12]))
    return out


def read_dac_rate(card: Path | None) -> int | None:
    """The rate at which the USB DAC asks for audio right now, in Hz."""
    m = re.search(r"Momentary freq = (\d+) Hz", _read(card / "stream0")) if card is not None else None
    return int(m[1]) if m else None


class _Period:
    def __init__(self, now: float) -> None:
        self.start = now
        self.played = 0.0
        self.pauses, self.longest, self.causes = 0, 0.0, Counter()
        self.score = [0.0] * 4
        self.spells, self.spell_max = 0, 0.0
        self.noise: deque[float] = deque(maxlen=20_000)
        self.refused, self.jumps, self.dropouts = 0, 0, 0
        self.lost, self.late = 0.0, 0.0
        self.ptp: deque[float] = deque(maxlen=20_000)
        self.path: deque[float] = deque(maxlen=20_000)
        self.usb: list[int] = []
        self.usb_s = 0.0
        self.cores: list[list[int]] = []
        self.rates: list[int] = []  # lowest and highest
        self.usb_trouble = 0

    def text(self) -> str:
        hours = self.played / 3600
        out = [f"{self.played / 60:.0f} min played"]
        why = ", ".join(f"{CAUSES.get(k, k)} {n}" for k, n in self.causes.most_common())
        out.append(
            f"stalls {self.pauses} ({self.pauses / hours if hours else 0:.1f} per hour played)"
            + (f", longest {self.longest:.0f} ms, cause: {why}" if self.pauses else "")
        )
        total = self.score[0]
        if total:
            near = [100 * s / total for s in self.score[1:]]
            out.append(
                f"in place within 0.25 ms {near[0]:.2f}%, 0.5 ms {near[1]:.2f}%, 1 ms {near[2]:.2f}% of the time; "
                f"more than 0.5 ms off {self.spells} time(s)" + (f", longest {self.spell_max:.1f} s" if self.spells else "")
            )
        if self.noise:
            out.append(f"DAC position readings off by typically {statistics.median(self.noise):.2f} ms, at worst {max(self.noise):.2f} ms ({self.refused} refused)")
        if self.rates:
            out.append(f"DAC asked for {self.rates[0]} to {self.rates[1]} Hz")
        if self.usb_s and self.usb:
            top = max(range(len(self.usb)), key=lambda i: self.usb[i])
            text = f"USB interrupts {sum(self.usb) / self.usb_s:.0f} per second"
            if sum(self.usb) and top < len(self.cores) and self.cores[top][1]:
                busy, ticks = self.cores[top]
                text += f", {100 * self.usb[top] / sum(self.usb):.0f}% of them on core {top}, which spends {100 * busy / ticks:.1f}% of its time on interrupts"
            out.append(text)
        out.append(f"USB errors, resets and reconnects {self.usb_trouble}")
        if self.ptp:
            text = f"PTP clock offset typically {statistics.median(self.ptp):.0f} us, at worst {max(self.ptp):.0f} us"
            out.append(text + (f", path delay {statistics.median(self.path):.0f} us" if self.path else ""))
        out.append(f"dropouts {self.dropouts}, jumps {self.jumps}, lost {self.lost:.0f} ms, late {self.late:.0f} ms")
        return "; ".join(out)


class RearStats:
    def __init__(self, proc: Path = PROC) -> None:
        self._proc = proc
        self._lock = threading.Lock()
        self._run: _Period | None = None
        self._period: _Period | None = None
        self._since = ""
        self._ptp_at = -1e9
        self._last: tuple[float, list[int], list[tuple[int, int]]] | None = None
        self._programs: deque[tuple[float, dict]] = deque(maxlen=2)
        self._kmsg = -1

    def _both(self, now: float) -> tuple[_Period, _Period]:
        if self._run is None:  # not with the hour: the header is about the whole run
            self._run = _Period(now)
            self._since = time.strftime("%Y-%m-%d %H:%M")
        if self._period is None:
            self._period = _Period(now)
        return self._run, self._period

    def timing(self, ev: dict, seconds: float = 10.0, now: float | None = None) -> None:
        """A timing report of the receiver; writes the line when an hour is over."""
        now = time.monotonic() if now is None else now
        with self._lock:
            for p in self._both(now):
                p.played += seconds
                p.pauses += ev.get("pauses") or 0
                if ev.get("pauses"):
                    p.longest = max(p.longest, ev.get("wait_ms") or 0.0)
                p.causes.update(ev.get("causes") or {})
                p.score = [a + b for a, b in zip(p.score, ev.get("score_s") or [0.0] * 4, strict=True)]
                spells = ev.get("spells") or []
                p.spells += len(spells)
                p.spell_max = max([p.spell_max, *spells])
                if ev.get("dac_noise_ms") is not None:
                    p.noise.append(ev["dac_noise_ms"])
                p.refused += ev.get("dac_refused") or 0
                p.jumps += ev.get("jumps") or 0
                p.lost += ev.get("lost_ms") or 0.0
                p.late += ev.get("late_ms") or 0.0
            if now - self._period.start < LOG_EVERY_S:
                return
            done, self._period = self._period, None
        logger.info("[rear stats] last %.0f min: %s", (now - done.start) / 60, done.text())

    def dropout(self) -> None:
        with self._lock:
            for p in self._both(time.monotonic()):
                p.dropouts += 1

    def ptp(self, offset_ns: float, path_ns: float | None, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            if now - self._ptp_at < PTP_EVERY_S:
                return
            self._ptp_at = now
            for p in self._both(now):
                p.ptp.append(abs(offset_ns) / 1000)
                if path_ns is not None:
                    p.path.append(path_ns / 1000)

    def idle(self) -> None:
        """Nothing plays: the next readings must not be compared with the last ones."""
        self._last = None
        self._programs.clear()

    def sample(self, card: Path | None, now: float | None = None) -> None:
        """Read the counters of the system; call it every SAMPLE_S while audio plays."""
        now = time.monotonic() if now is None else now
        usb, cores, rate = read_usb_interrupts(self._proc), read_core_times(self._proc), read_dac_rate(card)
        trouble = self._usb_messages()
        self._programs.append((now, read_programs(self._proc)))
        before, self._last = self._last, (now, usb, cores)
        with self._lock:
            run, period = self._both(now)
            for text in trouble[: max(0, USB_LINES - period.usb_trouble)]:
                logger.warning("[rear stats] USB message from the kernel: %s", text)
            for p in (run, period):
                p.usb_trouble += len(trouble)
                if rate:
                    p.rates = [min([rate, *p.rates]), max([rate, *p.rates])]
                if before is None or len(before[1]) != len(usb) or len(before[2]) != len(cores):
                    continue
                p.usb_s += now - before[0]
                p.usb = [t + a - b for t, a, b in zip(p.usb or [0] * len(usb), usb, before[1], strict=True)]
                p.cores = [
                    [t[0] + a[0] - b[0], t[1] + a[1] - b[1]]
                    for t, a, b in zip(p.cores or [[0, 0]] * len(cores), cores, before[2], strict=True)
                ]

    def _usb_messages(self) -> list[str]:
        """New kernel messages about USB trouble."""
        path = Path("/dev/kmsg")
        if self._proc != PROC or self._kmsg == -2:
            return []
        out: list[str] = []
        try:
            if self._kmsg == -1:
                self._kmsg = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                os.lseek(self._kmsg, 0, os.SEEK_END)
            for _ in range(500):
                try:
                    text = os.read(self._kmsg, 8192).decode("utf-8", "replace")
                except BlockingIOError:
                    break
                except BrokenPipeError:
                    continue  # messages were overwritten before they were read
                text = text.partition(";")[2].partition("\n")[0].strip()
                if is_usb_trouble(text):
                    out.append(text[:200])
        except OSError:
            self._kmsg = -2  # not allowed here
        return out

    def busiest(self, leave_out: set[int], now: float | None = None) -> str:
        """What else kept the processor busy just now, for the line about a stall."""
        now = time.monotonic() if now is None else now
        old = next(((t, p) for t, p in reversed(list(self._programs)) if now - t > 0.5), None)
        if old is None:
            return ""
        tick, seconds = os.sysconf("SC_CLK_TCK"), now - old[0]
        used: Counter = Counter()
        for pid, (name, ticks) in read_programs(self._proc).items():
            if pid not in leave_out:
                used[name] += ticks - old[1].get(pid, (name, 0))[1]
        top = [f"{name} {100 * n / tick / seconds:.0f}%" for name, n in used.most_common(3) if n > 0]
        return f"; busiest others in the {seconds:.1f} s up to now: {', '.join(top)} of one core" if top else ""

    def summary(self) -> list[str]:
        """For the log header: this run of Hydra Sound as a whole; empty on a box that is not a receiver."""
        with self._lock:
            return [] if self._run is None else [f"rear stats since {self._since}: {self._run.text()}"]


def is_usb_trouble(text: str) -> bool:
    return bool(_USB_ROW.search(text) and _USB_TROUBLE.search(text))


REAR_STATS = RearStats()
