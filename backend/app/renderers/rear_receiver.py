"""Runs the low-delay receiver (rear_engine.py) as a child process and reports what it does."""

from __future__ import annotations

import json
import logging
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path

from app.audio.camilladsp import reap_orphan_camilladsp
from app.audio.signal_monitor import SignalMonitor
from app.config import HydraConfig, is_sub_receiver
from app.output.engine import prepare_rear_engine, rear_start_volume
from app.system.dac_status import card_dir
from app.system.diagnostics import XRUNS
from app.system.rear_stats import REAR_STATS, SAMPLE_S

logger = logging.getLogger(__name__)

BACKEND = Path(__file__).resolve().parents[2]
PTP_OFFSET_WARN_US = 500.0  # about 14 degrees at 80 Hz
HISTORY_S = 900  # seconds of timing kept, for REW sweeps
TIMING_LOG_S = 60.0  # the first timing line of a stream is logged at once, then one per minute


def output_device(cfg: HydraConfig) -> str:
    """The DAC the receiver plays to."""
    return cfg.multichannel.device_id if cfg.multichannel.enabled else cfg.audio.device_id


def engine_available(cfg: HydraConfig) -> str:
    """"" when the low-delay receiver can run here, else the reason it cannot."""
    if os.environ.get("HYDRA_REAR_ENGINE") == "0":
        return "switched off with HYDRA_REAR_ENGINE=0"
    if cfg.multichannel.enabled:
        if not is_sub_receiver(cfg):
            return "Multichannel is on"
        if any(b.transport == "aes67" for b in cfg.outputs):
            return "this box's own Multichannel setup sends AES67 too"
    if not shutil.which("camilladsp"):
        return "CamillaDSP is not installed"
    if card_dir(output_device(cfg)) is None:
        return f"the position of {output_device(cfg)} cannot be read"
    return ""


def start_chunk(rate: int) -> int:
    return 512 if rate <= 48000 else 1024 if rate <= 96000 else 2048


PART_NAMES = {
    "asleep": "planned wait",
    "woke": "woken late by",
    "status": "DAC position",
    "audio": "audio",
    "write": "handing over",
    "network": "packets",
    "other": "other",
}


def _level(db: float) -> str:
    return "silence" if db <= -100 else f"{db:.1f} dBFS"


def _lock_text(ev: dict) -> str:
    if ev["locked"]:
        return "locked to the front DAC"
    if (off := ev.get("clock_off_s")) is not None:
        return f"NOT locked: the Master's DAC timing is refused, because the two clocks are {abs(off):.1f} s apart"
    if ev.get("reports"):
        return "not locked yet: still learning the Master's DAC timing"
    return "NOT locked: the Master sends no DAC timing, so PTP time is used"


def _jump_note(ev: dict) -> str:
    """Where a jump may come from: each side's timing noise, and how hard PTP is pushing this box's clock."""
    if "front_noise_ms" not in ev:
        return ""
    sizes = ", ".join(f"{v:+.2f}" for v in ev["jump_ms"])
    ppm = ev["clock_ppm"]
    held = f"; the DAC was paused {ev['pauses']} time(s), because this box was busy for up to {ev['wait_ms']:.0f} ms" if ev.get("pauses") else ""
    return held + (
        (f"; jump sizes {sizes} ms" if sizes else "")
        + f"; timing noise: Master reports {ev['front_noise_ms']:.2f} ms ({ev['front_refused']} refused), "
        + f"this DAC {ev['dac_noise_ms']:.2f} ms ({ev['dac_refused']} refused)"
        + ("" if ppm is None else f"; system clock {ppm:+.0f} ppm from its crystal")
    )


class RearReceiver:
    """One engine process. ``on_event`` gets "start", "end" and "gave_up"."""

    def __init__(self, cfg: HydraConfig, stream, on_event: Callable[[str], None], read_clock: Callable[[], dict | None]) -> None:
        self.cfg = cfg
        self.stream = stream
        self.on_event = on_event
        self.read_clock = read_clock
        self.sub = is_sub_receiver(cfg)
        self.name = "sub" if self.sub else "rear"
        self.timing: dict = {}
        self._history: deque[tuple[float, float | None, int]] = deque(maxlen=HISTORY_S)  # one entry per second
        self.streaming = False
        self.signal = SignalMonitor(
            "[aes67] received audio",
            warn_after_s=30.0,
            hint="The packets arrive but carry no audio. Look for the Master's 'AES67 TX (DBA link)' log lines.",
        )
        self._proc: subprocess.Popen | None = None
        self._stop = threading.Event()
        self._crashes: list[float] = []
        self._dsp_failures = 0
        self._last_timing_log = 0.0
        self._thread = threading.Thread(target=self._supervise, daemon=True, name="rear-receiver")

    def start(self) -> None:
        self._thread.start()
        threading.Thread(target=self._watch_system, daemon=True, name="rear-stats").start()

    def _watch_system(self) -> None:
        """Read the system's counters now and then while audio plays, for the statistics."""
        while not self._stop.wait(SAMPLE_S):
            if not self.streaming:
                REAR_STATS.idle()
                continue
            try:
                pcm = card_dir(output_device(self.cfg))
                REAR_STATS.sample(None if pcm is None else pcm.parents[1])
            except Exception as exc:  # only statistics
                logger.debug("[rear stats] reading failed: %s", exc)

    def alive(self) -> bool:
        return self._thread.is_alive() and not self._stop.is_set()

    def stop(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        if self._thread is not threading.current_thread() and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def timing_history(self, seconds: float) -> dict:
        """How well this box kept time lately, second by second: ``[seconds ago, ms off, breaks]``. ``None`` for the
        time off marks where a stream began."""
        now = time.monotonic()
        rows = [[round(now - t, 1), off, breaks] for t, off, breaks in list(self._history) if now - t <= seconds]
        return {"streaming": self.streaming, "locked": bool(self.timing.get("locked")), "seconds": rows}

    def timing_text(self) -> str:
        """The last timing report of the playing stream in one phrase ("" when nothing plays)."""
        ev = self.timing
        if not ev:
            return ""
        return (
            f"{self.name} plays {ev['after_front_ms']:.2f} ms after the front DAC, "
            f"{'locked' if ev['locked'] else 'NOT locked'}, queue {ev['queue_ms']:.0f} ms, "
            f"lost {ev['lost_ms']:.0f} ms, late {ev['late_ms']:.0f} ms, jumps {ev['jumps']}"
        )

    def _args(self) -> str:
        rc, s = self.cfg.renderers.aes67, self.stream
        chunk = start_chunk(s.sample_rate)
        return json.dumps(
            {
                "group": s.group,
                "port": s.port,
                "rate": s.sample_rate,
                "bits": s.bit_depth,
                "channels": s.channels,
                "device": output_device(self.cfg),
                "need_reports": self.sub,
                "camilla": prepare_rear_engine(self.cfg, s.sample_rate, chunk),
                "chunk": chunk,
                "start_volume": rear_start_volume(self.cfg),
                "offset_ms": rc.ptp_link_offset_ms,
                "payload_type": s.payload_type,
                "source_ip": s.source_ip,
                "interface_ip": rc.interface_ip,
                "channel_offset": rc.channel_offset,
            }
        )

    def _supervise(self) -> None:
        while not self._stop.is_set():
            try:
                reap_orphan_camilladsp()
                self._proc = subprocess.Popen(
                    [sys.executable, "-m", "app.renderers.rear_engine", self._args()],
                    cwd=str(BACKEND),
                    env={**os.environ, "OPENBLAS_NUM_THREADS": "1"},  # it gives numpy's math library no work
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                tail: list[str] = []
                err = threading.Thread(target=self._read_errors, args=(self._proc, tail), daemon=True)
                err.start()
                for line in self._proc.stdout:
                    try:
                        self._handle(json.loads(line))
                    except Exception:
                        logger.debug("[aes67] low-delay receiver said: %s", line.strip(), exc_info=True)
                code = self._proc.wait()
                err.join(timeout=1.0)
            except OSError as exc:
                code, tail = -1, [str(exc)]
            if self._stop.is_set():
                break
            if self.streaming:
                self._handle({"ev": "end"})
            now = time.monotonic()
            self._crashes = [t for t in self._crashes if now - t < 120.0] + [now]
            logger.error(
                "[aes67] the low-delay receiver stopped (exit code %s)%s", code, f": {tail[-1]}" if tail else ""
            )
            if len(self._crashes) >= 3:
                self._give_up("it stopped three times in two minutes")
                break
            self._stop.wait(2.0)

    @staticmethod
    def _read_errors(proc: subprocess.Popen, tail: list[str]) -> None:
        for line in proc.stderr:
            if line.strip():
                tail.append(line.strip()[:300])
                del tail[:-5]

    def _give_up(self, why: str) -> None:
        logger.error("[aes67] going back to the older receiver, which plays late, until Hydra Sound restarts: %s", why)
        self._stop.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
        threading.Thread(target=self.on_event, args=("gave_up",), daemon=True).start()

    def _handle(self, ev: dict) -> None:
        kind = ev.get("ev")
        if kind == "level":
            self.signal.feed(struct.pack("<i", min(int(ev["peak"]), 2**31 - 1)), 4)
            if self.streaming and ev.get("off_ms") is not None:
                self._history.append((time.monotonic(), float(ev["off_ms"]), int(ev.get("breaks") or 0)))
        elif kind == "timing":
            self._timing(ev)
        elif kind == "start":
            self.streaming = True
            self._last_timing_log = 0.0
            self._history.append((time.monotonic(), None, 0))
            self.signal.reset()
            self.on_event("start")
        elif kind == "end":
            self.streaming = False
            self.timing = {}
            self.on_event("end")
        elif kind == "gap":
            lost = ev["packets_lost"]
            logger.log(
                logging.WARNING if lost else logging.INFO,
                "[aes67] %s audio gap: %.1f ms missing; %s; peak level just before %s, just after %s",
                self.name,
                ev["ms"],
                f"{lost} packet(s) lost on the way" if lost else "no packet was lost: the sender sent nothing for that time",
                _level(ev["before_db"]),
                _level(ev["after_db"]),
            )
        elif kind == "stall":
            proc = self._proc
            gap = "" if ev["gap_ms"] is None else f": {ev['gap_ms']:.1f} ms between two blocks of audio (two blocks are {ev['limit_ms']:.1f} ms)"
            spent = ", ".join(f"{PART_NAMES[k]} {v:.1f}" for k, v in ev["parts"].items() if v >= 0.5)
            logger.info(
                "[aes67] %s stall%s; %s%s%s",
                self.name,
                gap,
                ev["why"],
                f" [ms: {spent}; computing {ev['cpu_ms']:.1f}, waiting for a core {ev['queued_ms']:.1f}; on core {ev['core']}]" if spent else "",
                REAR_STATS.busiest({proc.pid} if proc is not None else set()),
            )
        elif kind == "dac":
            self._dsp_failures = 0
            logger.info(
                "[aes67] low-delay receiver: DAC running and kept open (rate %s Hz, period %s, buffer %s frames)",
                ev["rate"], ev["period"], ev["buffer"],
            )
        elif kind == "xrun":
            XRUNS.record("aes67")
            if self.streaming:
                REAR_STATS.dropout()
            logger.warning("[aes67] low-delay receiver: the DAC ran dry (dropout); lining up again")
        elif kind == "late":
            logger.warning(
                "[aes67] low-delay receiver: the audio reaches this box too late, so it now plays %.1f ms later than set. "
                "Look at the Master's 'tee timing' line.",
                ev["extra_ms"],
            )
        elif kind == "blocks":
            logger.info("[aes67] low-delay receiver: using %s-frame blocks because %s", ev["chunk"], ev["why"])
        elif kind == "dsp_stopped":
            self._dsp_failures += 1
            logger.warning("[aes67] low-delay receiver: %s; trying again in %.0f s", ev["why"], ev["retry_s"])
            if self._dsp_failures >= 5 and card_dir(output_device(self.cfg)) is not None:
                self._give_up(ev["why"])
        elif kind == "no_reports":
            self._give_up(
                "the sender does not say when its own speakers play. It must be a Hydra Sound box with this release, "
                "sending from a Multichannel AES67 output"
            )
        elif kind == "clock_set":
            logger.info(
                "[aes67] low-delay receiver: this box's clock was set %s by %.1f s%s",
                "forward" if ev["by_s"] > 0 else "back",
                abs(ev["by_s"]),
                "; the sound goes on" if ev["playing"] else "",
            )
        elif kind == "clock_off":
            logger.warning(
                "[aes67] %s: the Master says when its speakers play, but that is refused because this box's clock is %.1f s "
                "%s the Master's. %s PTP should set this clock within seconds. If this line comes back, restart Hydra "
                "Sound on the Master.",
                self.name,
                abs(ev["by_s"]),
                "behind" if ev["by_s"] > 0 else "ahead of",
                "It plays by the last good timing." if ev["by_last"] else "It is probably SILENT.",
            )
        elif kind == "clock_ok":
            logger.info("[aes67] %s: the clocks agree again after %.0f s", self.name, ev["after_s"])
        elif kind == "note":
            logger.info("[aes67] low-delay receiver: %s", ev["text"])

    def _clock_note(self) -> tuple[str, bool]:
        """This box's PTP clock for the timing line, and whether it deserves a warning."""
        try:
            data = self.read_clock()
        except Exception as exc:
            logger.debug("[aes67] PTP read failed: %s", exc)
            data = {}
        if data is None:
            return "; PTP is not running on this box", True
        state = data.get("port_state")
        offset = data.get("offset_ns")
        if state and state != "SLAVE":
            return f"; PTP is not locked on this box (state {state})", True
        if offset is None:
            return "; PTP clock offset could not be read", False
        delay = data.get("mean_path_delay_ns")
        REAR_STATS.ptp(offset, delay)
        path = "" if delay is None else f", path delay {delay / 1000.0:.0f} us"
        return f"; PTP clock offset {offset / 1000.0:+.1f} us{path}", abs(offset) / 1000.0 > PTP_OFFSET_WARN_US

    def _timing(self, ev: dict) -> None:
        self.timing = ev
        REAR_STATS.timing(ev)
        now = time.monotonic()
        trouble = ev["late_ms"] or ev["lost_ms"] or ev["jumps"] or ev.get("pauses")
        if now - self._last_timing_log < TIMING_LOG_S and self._last_timing_log and not trouble:
            return
        self._last_timing_log = now
        delay = "" if self.sub else f", plus the {self.cfg.dba.rear_delay_ms:.2f} ms DBA delay setting"
        clock, clock_bad = self._clock_note()
        logger.log(
            logging.WARNING if trouble or clock_bad or ev.get("clock_off_s") is not None else logging.INFO,
            "[aes67] %s timing: plays %.2f ms after the front DAC%s (%s; off by at "
            "most %.2f ms); spare time %s ms; queue %.0f ms; clock difference %.0f ppm; lost %.0f ms, late %.0f ms, "
            "jumps %d%s%s",
            self.name,
            ev["after_front_ms"],
            delay,
            _lock_text(ev),
            ev["err_ms"],
            "?" if ev["slack_ms"] is None else ev["slack_ms"],
            ev["queue_ms"],
            ev["drift_ppm"],
            ev["lost_ms"],
            ev["late_ms"],
            ev["jumps"],
            clock,
            _jump_note(ev),
        )
