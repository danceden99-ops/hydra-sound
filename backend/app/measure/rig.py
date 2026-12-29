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
from app.measure.plan import (
    REAR,
    Plan,
    common_gain_db,
    max_drive_db,
    test_config,
)
from app.output import watch

logger = logging.getLogger(__name__)

BLOCK = 1024
FULL = 2147483647.0
CLIP = 0.985
LOUD_S = 0.125  # like a meter on Fast
STALL_S = 0.5  # the buffers in between hold about 0.35 s, so a busy moment does not trip it
LEAD_S = 0.05
MARK = 1024  # step of the marker in the reference channel (see set_noise)
F_SETPIPE_SZ = 1031  # Linux


class Halted(RuntimeError):
    """The guard or the user ended the sound."""


class _Pair:
    """A player and a recorder that end together."""

    def __init__(self, plan: Plan, launch=None) -> None:
        self.plan = plan
        self._launch = launch or launch_real
        self._player = self._recorder = None
        self._dead = threading.Event()
        self._news = threading.Condition()
        self.reason = ""

    @property
    def alive(self) -> bool:
        return self._player is not None and not self._dead.is_set()

    def _start(self, path: Path | None) -> None:
        self._check()
        self._player, self._recorder = self._launch(self.plan, path)
        if self._dead.is_set():  # STOP while the programs were starting
            self.kill()
            self._check()

    def _check(self) -> None:
        if self._dead.is_set():
            raise Halted(self.reason or "Stopped.")

    def kill(self, reason: str = "") -> None:
        """Silence now. Safe to call from any thread, and more than once."""
        first = not self._dead.is_set()
        if first:
            self.reason = reason
        self._dead.set()
        for proc in (self._player, self._recorder):
            if proc is not None and proc.poll() is None:
                proc.kill()
        if first and reason:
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

    def _read(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            part = self._recorder.stdout.read(size - len(data))
            if not part:
                return b""
            data += part
        return data


class Watch(_Pair):
    """Proves that the guard sees the woofer and tweeter channels, before anything can be heard.

    A few samples of -126 dBFS, far below the noise of any amplifier, go to each of those channels in
    turn. Each has to come back on its own recording channel, and only there. No other setup of this
    module can reach these channels, and this one cannot play anything but these fixed samples.
    """

    LEVEL = 1024  # of 2147483647
    STEP = 4096

    def run(self) -> None:
        names = list(self.plan.protected.values())
        if not names:
            return
        width, rate = self.plan.device_channels, self.plan.rate
        lead = math.ceil(0.4 * rate / self.STEP)
        out = np.zeros(((lead + len(names) + 1) * self.STEP, width), "<i4")
        for i, channel in enumerate(self.plan.protected):
            at = (lead + i) * self.STEP
            out[at : at + self.STEP // 2, channel] = np.where(np.arange(self.STEP // 2) // 48 % 2, -self.LEVEL, self.LEVEL)
        self._start(None)
        end = threading.Timer(12.0, self.kill, ("The 16i16 did not record its own channels.",))
        end.daemon = True
        end.start()
        threading.Thread(target=self._feed, args=(out.tobytes(), bytes(self.STEP * width * 4)), daemon=True).start()
        seen: list[int | None] = [None] * len(names)
        frames = 0
        try:
            while None in seen and frames < len(out) + 4 * rate:
                raw = self._read(BLOCK * width * 4)
                if not raw:
                    self._check()
                    raise Halted("The 16i16 did not record its own channels.")
                block = np.frombuffer(raw, "<i4").reshape(BLOCK, width)[:, 2 : 2 + len(names)]
                for i in np.flatnonzero(block.any(axis=0)):
                    if np.abs(block[:, i].astype(np.int64)).max() > 2 * self.LEVEL:
                        raise Halted(f"Something played on {names[i]}. Only the subwoofers may play.")
                    if seen[i] is None:
                        seen[i] = frames + int(np.flatnonzero(block[:, i])[0])
                frames += BLOCK
        except (OSError, ValueError) as exc:
            self._check()
            raise Halted("The 16i16 did not record its own channels.") from exc
        finally:
            end.cancel()
        for i, at in enumerate(seen):
            if at is None or abs(at - seen[0] - i * self.STEP) > self.STEP // 4:
                raise Halted(f"The guard does not see what plays on {names[i]}, so nothing is played. Set the interface up again on Output & DSP.")

    def _feed(self, data: bytes, silence: bytes) -> None:
        try:
            self._player.stdin.write(data)
            while not self._dead.is_set():
                self._player.stdin.write(silence)
        except (OSError, ValueError):
            pass


class Rig(_Pair):
    def __init__(self, plan: Plan, cfg, folder: Path, as_set: bool = False, launch=None, mimo: bool = False) -> None:
        super().__init__(plan, launch)
        self.folder = folder
        self.mimo = mimo
        self.config = test_config(cfg, plan, as_set, mimo)
        if refused := watch.measure(self.config, cfg, plan):
            raise Halted(f"The output checker stopped the test setup: {refused}.")
        self.common_db = common_gain_db(self.config, plan)
        self.max_drive_db = max_drive_db(cfg)
        self.ceiling_db = self.config["filters"]["measure_ceiling"]["parameters"]["clip_limit"]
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
        self._last_block = 0.0
        self.peak = self.level = -200.0
        self.limit_dbfs = 0.0  # microphone level (Fast) at which the sound is stopped; set by the session
        self.blocks = 0

    # ---------------------------------------------------------------- running
    def open(self) -> None:
        path = self.folder / "measure_camilladsp.yml"
        path.write_text(yaml.safe_dump(self.config, sort_keys=False), encoding="utf-8")
        self._start(path)
        for work in (self._feed, self._listen):
            threading.Thread(target=work, daemon=True, name=f"measure{work.__name__}").start()
        end = time.monotonic() + 8
        while self.blocks < 20:
            if self._dead.is_set() or time.monotonic() > end:
                self.kill("The 16i16 did not start recording.")
                self._check()
            time.sleep(0.02)
        threading.Thread(target=self._watchdog, daemon=True, name="measure_watchdog").start()

    def _watchdog(self) -> None:
        """Without recordings the guard and the loudness stop are blind, so nothing may play."""
        while not self._dead.wait(0.05):
            if time.monotonic() - self._last_block > STALL_S:
                self.kill("The recording froze, so Hydra could not hear or guard anything. Check the 16i16's USB cable.")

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
        except Exception:  # whatever it is: this thread must never end while the sound goes on
            if not self._dead.is_set():
                logger.debug("the test player ended", exc_info=True)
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
            self._loop_gain = min(sw.amplitude(level - level_db(self._loop[0])), sw.amplitude(self.max_drive_db) / peak)

    def _enqueue(self, signals: dict[int, np.ndarray]) -> None:
        n = max(len(s) for s in signals.values())
        out = np.zeros((math.ceil(n / BLOCK) * BLOCK, self.plan.inputs), np.int32)
        for column, s in signals.items():
            out[: len(s), column] = np.clip(s, -1, 1) * FULL
        with self._lock:
            self._queue.extend(out[i : i + BLOCK] for i in range(0, len(out), BLOCK))

    # ---------------------------------------------------------------- listening
    def _listen(self) -> None:
        width = self.plan.device_channels
        fast: deque = deque(maxlen=max(1, math.ceil(LOUD_S * self.plan.rate / BLOCK)))
        guards = slice(2, 2 + len(self.plan.protected))
        names = list(self.plan.protected.values())
        subs = slice(2 + len(names), sum(1 for r in self.plan.record if r != "Off"))
        ceiling = sw.amplitude(self.ceiling_db + 0.5) * FULL
        try:
            while not self._dead.is_set():
                raw = self._read(BLOCK * width * 4)
                if not raw:
                    return self.kill("The recording stopped. Check the 16i16's USB cable.") if not self._dead.is_set() else None
                self._last_block = time.monotonic()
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
        except Exception:  # without this thread there is no guard
            if not self._dead.is_set():
                logger.debug("the recorder ended", exc_info=True)
                self.kill("The recording stopped. Check the 16i16's USB cable.")

    def recent(self) -> np.ndarray:
        """The last second at the microphone."""
        with self._news:
            return np.concatenate(self._recent) if self._recent else np.zeros(BLOCK)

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
            columns[self.plan.input_of(target)] = signal * max(-sw.amplitude(self.max_drive_db), min(sw.amplitude(self.max_drive_db), gain))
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
        if self.mimo:  # every sub plays both sides, so only this is known: something plays, and no main speaker
            subs = [recorded[f"PCM {t.channels[0] + 1}"] for t in self.plan.targets if t.id != REAR and f"PCM {t.channels[0] + 1}" in recorded]
            for name, carrier in zip(("left", "right"), self.plan.targets, strict=False):
                self.quiet(0.6)
                rec, _start = self.play({carrier.id: sw.amplitude(-72)}, tone, tail_s=0.4)
                if subs and np.abs(rec[:, subs].astype(np.int64)).max() / FULL < sw.amplitude(-72 + self.common_db - 40):
                    self.kill(f"The silent check found no signal on any subwoofer for the {name} side.")
                    raise Halted(self.reason)
            return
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


def launch_real(plan: Plan, config: Path | None):
    """The real thing: CamillaDSP to the interface, and arecord from it. Without a config: aplay, for ``Watch``."""
    camilla = shutil.which("camilladsp") or "/usr/local/bin/camilladsp"
    log = (config.parent / "measure_player.log").open("wb") if config else subprocess.DEVNULL
    stream = ["-q", "-D", plan.device, "-t", "raw", "-f", "S32_LE", "-c", str(plan.device_channels), "-r", str(plan.rate), "--period-size=1024", "--buffer-size=16384"]
    play = [camilla, str(config)] if config else ["aplay", *stream]
    recorder = subprocess.Popen(
        ["arecord", *stream],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log,
    )  # fmt: skip
    try:
        player = subprocess.Popen(play, stdin=subprocess.PIPE, stdout=log, stderr=log)
    except OSError:
        recorder.kill()
        raise
    finally:
        if config:
            log.close()
    for pipe, size in ((player.stdin, 1 << 19), (recorder.stdout, 1 << 20)):
        try:  # room for a moment in which Python is busy; the default holds only 12 ms
            fcntl.fcntl(pipe, F_SETPIPE_SZ, size)
        except OSError:
            pass
    return player, recorder
