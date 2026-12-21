"""DSP load monitor: CamillaDSP processing load, playback queue, underruns and Pi CPU, per profile.

The latency setting (block size) trades delay for CPU headroom, so this keeps a running record
of how close the Pi is to its limit while audio plays, and writes it to the log:

* one INFO line a few seconds after audio starts, then one every ``SUMMARY_EVERY_S`` seconds;
* a final summary when the audio stops or the profile / latency / sample rate changes;
* an immediate WARNING for each new underrun (XRUN), with the load, queue, CPU and temperature
  at that moment, so a dropout can be tied to a profile and a block size.

Nothing here reads audio or submitted values; it only logs counters and percentages.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from app.audio.latency import chunk_frames

logger = logging.getLogger(__name__)

SUMMARY_EVERY_S = 60.0
FIRST_SUMMARY_S = 15.0  # first look soon after start-up, so a bad setting shows at once
LOAD_WARN = 60.0  # CamillaDSP processing load (% of a block) above which headroom is thin
LOAD_CRITICAL = 80.0
CPU_CORE_WARN = 90.0

_PROC_STAT = Path("/proc/stat")


class CpuSampler:
    """Pi CPU use (total and busiest core) between two calls, from /proc/stat.

    Own counters on purpose: psutil.cpu_percent() shares one global baseline with the GUI's
    metrics, so a second caller would shorten its sampling window.
    """

    def __init__(self, path: Path = _PROC_STAT) -> None:
        self._path = path
        self._prev: dict[str, tuple[int, int]] | None = None

    def _read(self) -> dict[str, tuple[int, int]]:
        out: dict[str, tuple[int, int]] = {}
        for line in self._path.read_text(encoding="utf-8").splitlines():
            if not line.startswith("cpu"):
                continue
            parts = line.split()
            vals = [int(v) for v in parts[1:9]]
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)  # idle + iowait
            out[parts[0]] = (sum(vals), idle)
        return out

    def sample(self) -> dict[str, float] | None:
        """{'total': %, 'max_core': %, 'cores': n} since the previous call; None the first time or on error."""
        try:
            cur = self._read()
        except (OSError, ValueError, IndexError):
            return None
        prev, self._prev = self._prev, cur
        if prev is None or "cpu" not in cur:
            return None

        def pct(key: str) -> float | None:
            if key not in prev:
                return None
            dt = cur[key][0] - prev[key][0]
            di = cur[key][1] - prev[key][1]
            return None if dt <= 0 else max(0.0, min(100.0, 100.0 * (dt - di) / dt))

        total = pct("cpu")
        cores = [v for k in cur if k != "cpu" and k.startswith("cpu") for v in [pct(k)] if v is not None]
        if total is None:
            return None
        return {"total": total, "max_core": max(cores) if cores else total, "cores": float(len(cores))}


@dataclass
class _Window:
    context: str
    started: float
    n: int = 0
    load_sum: float = 0.0
    load_max: float = 0.0
    queue_min: int | None = None
    queue_sum: float = 0.0
    queue_n: int = 0
    cpu_sum: float = 0.0
    cpu_max: float = 0.0
    core_max: float = 0.0
    cpu_n: int = 0
    temp_max: float | None = None
    xruns_start: int = 0
    xruns_end: int = 0
    clipped_start: int | None = None
    clipped_end: int | None = None
    throttled: set[str] = field(default_factory=set)
    last_log: float = 0.0
    logged_first: bool = False

    def add(self, sample: dict) -> None:
        self.n += 1
        load = sample.get("load")
        if isinstance(load, (int, float)):
            self.load_sum += load
            self.load_max = max(self.load_max, float(load))
        q = sample.get("queue")
        if isinstance(q, int):
            self.queue_min = q if self.queue_min is None else min(self.queue_min, q)
            self.queue_sum += q
            self.queue_n += 1
        cpu = sample.get("cpu")
        if cpu:
            self.cpu_sum += cpu["total"]
            self.cpu_max = max(self.cpu_max, cpu["total"])
            self.core_max = max(self.core_max, cpu["max_core"])
            self.cpu_n += 1
        t = sample.get("temp")
        if isinstance(t, (int, float)):
            self.temp_max = float(t) if self.temp_max is None else max(self.temp_max, float(t))
        self.xruns_end = sample.get("xruns", self.xruns_end)
        clipped = sample.get("clipped")
        if isinstance(clipped, int):
            if self.clipped_start is None:
                self.clipped_start = clipped
            self.clipped_end = clipped
        self.throttled.update(sample.get("throttled") or [])

    def stats(self, now: float) -> dict:
        return {
            "context": self.context,
            "seconds": round(now - self.started, 1),
            "samples": self.n,
            "load_avg": round(self.load_sum / self.n, 1) if self.n else None,
            "load_max": round(self.load_max, 1) if self.n else None,
            "queue_min": self.queue_min,
            "queue_avg": round(self.queue_sum / self.queue_n) if self.queue_n else None,
            "cpu_avg": round(self.cpu_sum / self.cpu_n, 1) if self.cpu_n else None,
            "cpu_max": round(self.cpu_max, 1) if self.cpu_n else None,
            "core_max": round(self.core_max, 1) if self.cpu_n else None,
            "xruns": max(0, self.xruns_end - self.xruns_start),
            "clipped": max(0, (self.clipped_end or 0) - (self.clipped_start or 0)),
            "temp_max": self.temp_max,
            "throttled": sorted(self.throttled),
        }


def format_stats(st: dict) -> str:
    """One log line body from window stats."""
    parts = [f"CamillaDSP load avg {st['load_avg']}% max {st['load_max']}%"]
    if st["queue_min"] is not None:
        parts.append(f"queue min {st['queue_min']} avg {st['queue_avg']} frames")
    if st["cpu_avg"] is not None:
        parts.append(f"Pi CPU avg {st['cpu_avg']}% max {st['cpu_max']}% (busiest core max {st['core_max']}%)")
    parts.append(f"underruns +{st['xruns']}")
    parts.append(f"clipped +{st['clipped']}")
    if st["temp_max"] is not None:
        parts.append(f"temp max {st['temp_max']:.1f} C")
    if st["throttled"]:
        parts.append("Pi flags: " + ", ".join(st["throttled"]))
    return "; ".join(parts)


def assess(st: dict) -> str | None:
    """A hint when the window shows thin headroom; None when fine."""
    if st["xruns"]:
        return "underruns while playing: use a longer latency setting, a shorter FIR or lighter filters"
    load = st.get("load_max")
    if isinstance(load, (int, float)):
        if load >= LOAD_CRITICAL:
            return "DSP load is close to the limit for this block size: use a longer latency setting or lighter filters"
        if load >= LOAD_WARN:
            return "DSP headroom is getting thin for this block size; watch for underruns"
    if st.get("core_max") is not None and st["core_max"] >= CPU_CORE_WARN:
        return "one Pi core is nearly saturated; other services may be competing with the DSP"
    return None


class DspLoadMonitor:
    """Fed once per health tick (about every 2 s); decides what to log."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._cpu = CpuSampler()
        self._win: _Window | None = None
        self._last: dict | None = None
        self._stream_started: float | None = None
        self._last_xruns: int | None = None

    # ------------------------------------------------------------------ public
    def tick(self, camilla: dict, xruns_total: int, context_fn: Callable[[int | None], str], *,
             temp: float | None = None, throttled: list[str] | None = None) -> None:
        """Take one sample. ``context_fn(capture_rate)`` names profile + block size for the logs."""
        cpu = self._cpu.sample()
        now = self._clock()
        running = camilla.get("state") == "Running"
        if not running:
            self._close("audio stopped", now)
            self._last_xruns = xruns_total
            return
        rate = camilla.get("capture_rate")
        context = context_fn(rate if isinstance(rate, int) and rate > 0 else None)
        if self._win is not None and self._win.context != context:
            self._close("profile / latency / rate changed", now)
        if self._win is None:
            self._win = _Window(context=context, started=now, xruns_start=xruns_total, last_log=now)
            self._win.xruns_end = xruns_total
            self._stream_started = self._stream_started or now
        sample = {
            "load": camilla.get("processing_load"),
            "queue": camilla.get("buffer_level"),
            "cpu": cpu,
            "temp": temp,
            "xruns": xruns_total,
            "clipped": camilla.get("clipped_samples"),
            "throttled": throttled,
        }
        win = self._win
        win.add(sample)
        new_xruns = xruns_total - (self._last_xruns if self._last_xruns is not None else xruns_total)
        self._last_xruns = xruns_total
        if new_xruns > 0:
            self._log_underrun(win, sample, new_xruns, xruns_total, now)
        due = (not win.logged_first and now - win.started >= FIRST_SUMMARY_S) or (
            win.logged_first and now - win.last_log >= SUMMARY_EVERY_S
        )
        if due:
            win.logged_first = True
            win.last_log = now
            self._log_window(win, "running", now)

    def flush(self, reason: str) -> None:
        """Close the current window now (for example, before an intentional restart)."""
        self._close(reason, self._clock())

    def snapshot(self) -> dict:
        now = self._clock()
        return {
            "running": self._win is not None,
            "current": self._win.stats(now) if self._win else None,
            "last": self._last,
            "assessment": assess(self._win.stats(now)) if self._win and self._win.n >= 3 else None,
        }

    # ------------------------------------------------------------------ logging
    def _log_window(self, win: _Window, why: str, now: float) -> None:
        st = win.stats(now)
        hint = assess(st)
        msg = f"DSP load [{win.context}] {why}, {st['seconds']:.0f}s: {format_stats(st)}"
        if hint:
            logger.warning("%s -- %s", msg, hint)
        else:
            logger.info("%s", msg)

    def _log_underrun(self, win: _Window, sample: dict, new: int, total: int, now: float) -> None:
        cpu = sample.get("cpu")
        cpu_txt = f"Pi CPU {cpu['total']:.0f}% (busiest core {cpu['max_core']:.0f}%)" if cpu else "Pi CPU n/a"
        load = sample.get("load")
        q = sample.get("queue")
        temp = sample.get("temp")
        logger.warning(
            "DSP underrun +%d (total %d) [%s] after %.0fs of audio: CamillaDSP load %s%%, queue %s frames, %s, temp %s%s",
            new,
            total,
            win.context,
            now - win.started,
            "n/a" if load is None else f"{load:.1f}",
            "n/a" if q is None else q,
            cpu_txt,
            "n/a" if temp is None else f"{temp:.1f} C",
            ", Pi flags: " + ", ".join(sample["throttled"]) if sample.get("throttled") else "",
        )

    def _close(self, reason: str, now: float) -> None:
        win, self._win = self._win, None
        if win is None:
            return
        self._stream_started = None
        if win.n >= 2:
            self._log_window(win, f"ended ({reason})", now)
        self._last = win.stats(now)


def context_label(cfg, capture_rate: int | None) -> str:
    """'Home Theater (low), 512-frame blocks = 10.7 ms at 48000 Hz' from the config and the live rate."""
    pc = cfg.profiles
    prof = pc.get(pc.active_id) if pc.enabled else None
    rate = capture_rate or (cfg.audio.resample_rate if cfg.audio.resample_enabled else 48000)
    mode = cfg.audio.latency_mode
    frames = chunk_frames(rate, mode)
    name = prof.name if prof else "profiles off"
    return f"{name}, {mode}, {frames}-frame blocks = {frames * 1000.0 / rate:.1f} ms at {rate} Hz"
