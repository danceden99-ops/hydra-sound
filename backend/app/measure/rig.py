"""Plays test signals to one subwoofer at a time and records the microphone.

One CamillaDSP process and one recorder run for the whole session, fed with silence between
signals, so the network link to the rear sub stays locked. The 16i16 also records what each woofer
and tweeter channel plays. Those must be digital zeros in every block; anything else ends the
session at once. ``kill()`` ends the CamillaDSP process, which is the quickest way to silence.
"""

from __future__ import annotations

import fcntl
import logging
import math
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np
import yaml

from app.measure import sweep as sw
from app.measure.mic import level_db
from app.measure.plan import CEILING_DB, REAR, Plan, common_gain_db, test_config

logger = logging.getLogger(__name__)

BLOCK = 1024
FULL = 2147483647.0
CLIP = 0.985
LOUD_S = 0.125  # like a meter on Fast
MAX_DRIVE_DB = -12.0
LEAD_S = 0.05
MARK = 1024  # step of the marker in the reference channel (see set_noise)
F_SETPIPE_SZ = 1031  # Linux


class Halted(RuntimeError):
    """The guard or the user ended the sound."""


class Rig:
    def __init__(self, plan: Plan, cfg, folder: Path, as_set: bool = False, launch=None) -> None:
        self.plan, self.folder = plan, folder
        self.config = test_config(cfg, plan, as_set)
        self.common_db = common_gain_db(self.config, plan)
        self._launch = launch or launch_real
        self._player = self._recorder = None
        self._lock = threading.Lock()
        self._queue: deque = deque()  # blocks still to play, each (frames, inputs) int32
        self._loop: list | None = None
        self._loop_gain = 0.0
        self._loop_now = 0.0
        self._mark = self._mark_heard = 0
        self._kept: list | None = None
        self._kept_frames = 0
        self._ref_since: int | None = None
        self._recent: deque = deque(maxlen=max(1, math.ceil(plan.rate / BLOCK)))
        self._dead = threading.Event()
        self._news = threading.Condition()
        self.reason = ""
        self.peak = self.level = -200.0
        self.limit_dbfs = 0.0  # microphone level (Fast) at which the sound is stopped; set by the session
        self.blocks = 0

    # ---------------------------------------------------------------- running
    @property
    def alive(self) -> bool:
        return self._player is not None and not self._dead.is_set()

    def open(self) -> None:
        path = self.folder / "measure_camilladsp.yml"
        path.write_text(yaml.safe_dump(self.config, sort_keys=False), encoding="utf-8")
        self._player, self._recorder = self._launch(self.plan, path)
        for work in (self._feed, self._listen):
            threading.Thread(target=work, daemon=True, name=f"measure{work.__name__}").start()
        end = time.monotonic() + 8
        while self.blocks < 20:
            if self._dead.is_set() or time.monotonic() > end:
                why = self.reason or "The 16i16 did not start recording."
                self.kill(why)
                raise Halted(why)
            time.sleep(0.02)

    def kill(self, reason: str = "") -> None:
        """Silence now. Safe to call from any thread, and more than once."""
        first = not self._dead.is_set()
        self._dead.set()
        for proc in (self._player, self._recorder):
            if proc is not None and proc.poll() is None:
                proc.kill()
        if first:
            self.reason = reason
            if reason:
                logger.warning("Subwoofer tuning: sound stopped: %s", reason)
        with self._news:
            self._news.notify_all()

    def close(self) -> None:
        self.kill()
        for proc in (self._player, self._recorder):
            if proc is None:
                continue
            for pipe in (proc.stdin, proc.stdout):
                try:
                    if pipe:
                        pipe.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                logger.warning("Subwoofer tuning: a helper program did not end")

    # ---------------------------------------------------------------- playing
    def _next(self) -> np.ndarray:
        with self._lock:
            if self._queue:
                return self._queue.popleft()
            if self._loop is None:
                return np.zeros((BLOCK, self.plan.inputs), np.int32)
            data, pos, column = self._loop
            idx = np.arange(pos, pos + BLOCK) % len(data)
            self._loop[1] = int((pos + BLOCK) % len(data))
            ramp = np.linspace(self._loop_now, self._loop_gain, BLOCK)
            self._loop_now = self._loop_gain
            out = np.zeros((BLOCK, self.plan.inputs), np.int32)
            out[:, column] = data[idx] * ramp * FULL
            if self._loop_gain > 0.0:
                out[:, 0] = self._mark * MARK
            if self._loop_gain == 0.0:
                self._loop = None
            return out

    def _feed(self) -> None:
        try:
            while not self._dead.is_set():
                self._player.stdin.write(self._next().tobytes())
        except (OSError, ValueError):
            if not self._dead.is_set():
                self.kill("The test player ended by itself. See the log.")

    def set_noise(self, target_id: str | None, level: float = -200.0, data: np.ndarray | None = None) -> None:
        """Steady noise into one sub, ``level`` as ``level_db`` measures it. None: fade out.

        Every change puts a new small number in the reference channel, which no speaker plays. When it
        comes back in the recording, the microphone hears the change too: see ``settled``.
        """
        with self._lock:
            if target_id is None:
                self._loop_gain, self._mark = 0.0, 0
                return
            self._mark = self._mark % 250 + 1
            if data is not None or self._loop is None:
                self._loop, self._loop_now = [data, 0, self.plan.input_of(target_id)], 0.0
            peak = float(np.abs(self._loop[0]).max())
            self._loop_gain = min(sw.amplitude(level - level_db(self._loop[0])), sw.amplitude(MAX_DRIVE_DB) / peak)

    def _enqueue(self, signals: dict[int, np.ndarray]) -> None:
        n = max(len(s) for s in signals.values())
        out = np.zeros((math.ceil(n / BLOCK) * BLOCK, self.plan.inputs), np.int32)
        for column, s in signals.items():
            out[: len(s), column] = np.clip(s, -1, 1) * FULL
        with self._lock:
            self._queue.extend(out[i : i + BLOCK] for i in range(0, len(out), BLOCK))

    # ---------------------------------------------------------------- listening
    def _read(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            part = self._recorder.stdout.read(size - len(data))
            if not part:
                return b""
            data += part
        return data

    def _listen(self) -> None:
        width = self.plan.device_channels
        fast: deque = deque(maxlen=max(1, math.ceil(LOUD_S * self.plan.rate / BLOCK)))
        guards = slice(2, 2 + len(self.plan.protected))
        names = list(self.plan.protected.values())
        subs = slice(2 + len(names), sum(1 for r in self.plan.record if r != "Off"))
        ceiling = sw.amplitude(CEILING_DB + 0.5) * FULL
        try:
            while not self._dead.is_set():
                raw = self._read(BLOCK * width * 4)
                if not raw:
                    return self.kill("The recording stopped. Check the 16i16's USB cable.") if not self._dead.is_set() else None
                block = np.frombuffer(raw, "<i4").reshape(BLOCK, width)
                loud = block[:, guards].any(axis=0)
                if loud.any():
                    return self.kill(f"Something played on {names[int(np.argmax(loud))]}. Only the subwoofers may play.")
                if np.abs(block[:, subs].astype(np.int64)).max(initial=0) > ceiling:
                    return self.kill("A subwoofer signal was stronger than allowed.")
                mic = block[:, 0] / FULL
                peak = float(np.abs(mic).max())
                fast.append((float(np.mean(mic)), float(np.mean(mic * mic))))
                mean = sum(a for a, _ in fast) / len(fast)
                self.level = 10 * math.log10(2 * max(0.0, sum(b for _, b in fast) / len(fast) - mean * mean) + 1e-20)
                self.peak = 20 * math.log10(peak + 1e-10)
                playing = bool(self._queue) or self._loop is not None or self._kept is not None
                if playing and peak >= CLIP:
                    return self.kill("The microphone input was overloaded. Lower the microphone gain.")
                if playing and self.level > self.limit_dbfs:
                    return self.kill("It got too loud at the microphone.")
                with self._news:
                    self.blocks += 1
                    self._mark_heard = int(block[-1, 1]) // MARK
                    self._recent.append(mic)
                    if self._kept is not None:
                        self._kept.append(block.copy())
                        if self._ref_since is None and block[:, 1].any():
                            self._ref_since = self._kept_frames
                        self._kept_frames += BLOCK
                    self._news.notify_all()
        except (OSError, ValueError):
            if not self._dead.is_set():
                self.kill("The recording stopped. Check the 16i16's USB cable.")

    def recent(self) -> np.ndarray:
        """The last second at the microphone."""
        with self._news:
            return np.concatenate(self._recent) if self._recent else np.zeros(BLOCK)

    def _check(self) -> None:
        if self._dead.is_set():
            raise Halted(self.reason or "Stopped.")

    def quiet(self, seconds: float) -> None:
        """Let this much silence play."""
        with self._news:
            want = self.blocks + math.ceil(seconds * self.plan.rate / BLOCK)
            while self.blocks < want:
                self._check()
                self._news.wait(1.0)
        self._check()

    def settled(self, seconds: float) -> None:
        """Wait until the last ``set_noise`` is what the microphone hears, then this much longer."""
        with self._news:
            limit = self.blocks + math.ceil(6 * self.plan.rate / BLOCK)
            while self._mark_heard != self._mark:
                self._check()
                if self.blocks > limit:
                    break
                self._news.wait(1.0)
            late = self._mark_heard != self._mark
        if late:
            self.kill("The test signal did not come back through the 16i16.")
        self._check()
        self.quiet(seconds)

    def listen(self, seconds: float) -> np.ndarray:
        """The microphone for exactly this long, without a gap."""
        need = round(seconds * self.plan.rate)
        with self._news:
            self._kept, self._kept_frames, self._ref_since = [], 0, None
            try:
                while self._kept_frames < need:
                    self._check()
                    self._news.wait(1.0)
                blocks = self._kept
            finally:
                self._kept = None
        return np.concatenate([b[:, 0] for b in blocks])[:need] / FULL

    def play(self, drive: dict[str, tuple[float, np.ndarray]] | None, signal: np.ndarray, tail_s: float = sw.TAIL_S) -> tuple[np.ndarray, int]:
        """Play ``signal`` into subs and return the recording and where the signal starts in it.

        ``drive``: target -> gain (linear). The reference always gets the signal at REF_DB.
        """
        self.settled(0.0)
        columns = {0: signal * sw.amplitude(sw.REF_DB)}
        for target, gain in (drive or {}).items():
            columns[self.plan.input_of(target)] = signal * max(-sw.amplitude(MAX_DRIVE_DB), min(sw.amplitude(MAX_DRIVE_DB), gain))
        need = len(signal) + round((tail_s + LEAD_S) * self.plan.rate) + BLOCK
        with self._news:
            self._kept, self._kept_frames, self._ref_since = [], 0, None
        self._enqueue(columns)
        deadline = time.monotonic() + need / self.plan.rate + 10
        try:
            with self._news:
                while self._ref_since is None or self._kept_frames - self._ref_since < need:
                    self._check()
                    if time.monotonic() > deadline:
                        break
                    self._news.wait(1.0)
                blocks = self._kept
        finally:
            with self._news:
                self._kept = None
        self._check()
        rec = np.concatenate(blocks)
        if self._ref_since is None:
            self.kill("The test signal did not come back through the 16i16.")
            raise Halted(self.reason)
        sent = np.round(columns[0] * FULL) / FULL
        return rec, sw.find_start(rec[:, 1] / FULL, sent)

    def self_test(self) -> None:
        """Before anything is audible: does each sub's signal come out on its own channel only?"""
        t = np.arange(round(0.25 * self.plan.rate)) / self.plan.rate
        tone = np.sin(2 * np.pi * 50 * t) * np.sin(np.pi * t / t[-1]) ** 2
        recorded = {r: i for i, r in enumerate(self.plan.record) if r != "Off"}
        for target in self.plan.targets:
            self.quiet(0.3)  # delays and EQ let the last tone ring on
            rec, _start = self.play({target.id: sw.amplitude(-72)}, tone, tail_s=0.15)
            for other in self.plan.targets:
                if other.id == REAR or f"PCM {other.channels[0] + 1}" not in recorded:
                    continue
                peak = np.abs(rec[:, recorded[f"PCM {other.channels[0] + 1}"]].astype(np.int64)).max() / FULL
                heard = peak > sw.amplitude(-72 + self.common_db - 40)
                if heard != (other.id == target.id):
                    self.kill(f"{target.label}: the silent check found the signal on the wrong output." if heard else f"{target.label}: the silent check found no signal on its output.")
                    raise Halted(self.reason)


def launch_real(plan: Plan, config: Path):
    """The real thing: CamillaDSP to the interface, and arecord from it."""
    camilla = shutil.which("camilladsp") or "/usr/local/bin/camilladsp"
    log = (config.parent / "measure_player.log").open("wb")
    recorder = subprocess.Popen(
        ["arecord", "-q", "-D", plan.device, "-t", "raw", "-f", "S32_LE", "-c", str(plan.device_channels), "-r", str(plan.rate), "--period-size=1024", "--buffer-size=16384"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log,
    )  # fmt: skip
    try:
        player = subprocess.Popen([camilla, str(config)], stdin=subprocess.PIPE, stdout=log, stderr=log)
    except OSError:
        recorder.kill()
        raise
    finally:
        log.close()
    for pipe, size in ((player.stdin, 1 << 19), (recorder.stdout, 1 << 20)):
        try:  # room for a moment in which Python is busy; the default holds only 12 ms
            fcntl.fcntl(pipe, F_SETPIPE_SZ, size)
        except OSError:
            pass
    return player, recorder
