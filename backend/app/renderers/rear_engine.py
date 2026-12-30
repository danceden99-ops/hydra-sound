"""Low-delay, clock-locked AES67 receiver for a remote subwoofer (runs as its own process).

    AES67 packets -> sample ring (indexed by RTP timestamp) -> CamillaDSP (stdin) -> DAC

The older path (jitter buffer -> aplay -> alsa_cdsp -> CamillaDSP) lets every buffer fill to the
brim, which made the rear play about half a second late. Here nothing fills up by itself:

* CamillaDSP and the DAC run all the time, fed with silence between streams, so nothing has to be
  opened when music starts;
* CamillaDSP is never left without audio for long: after two chunk times it pauses the DAC. If that
  happens all the same, playing goes on from where the DAC stood;
* only three CamillaDSP chunks are ever handed over ahead of the DAC, paced by the DAC's own
  position (``/proc/asound/.../status``);
* which sample to hand over is decided by time, not by arrival. The Master sends RTCP sender
  reports saying when its front DAC plays which sample; from the two clocks this node computes when
  the next frame will leave its own DAC and picks the sample that belongs there. The clocks of the
  two DACs drift, so the audio is resampled by a few ppm to stay on that line.

It is a separate process because Python threads share one interpreter lock: web requests in the
main program would delay the audio. It imports only the standard library, numpy and one small
helper. Start it with one JSON argument (see ``EngineConfig``); it prints one JSON event per line.
"""

from __future__ import annotations

import ctypes
import gc
import json
import math
import os
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass, field

import numpy as np
from app.output.start_volume import put_start_volume
from app.system.dac_status import read_dac_status

RING = 1 << 19  # frames kept by timestamp (5.4 s at 96 kHz)
NTP_EPOCH = 2_208_988_800
SNAP_S = 0.010  # further off than this: jump; closer: glide (inaudible in the bass)
START_SNAP_S = 0.003  # the same in the first seconds of a stream, while the clocks are still being learned
START_S = 5.0
MOVED_S = 3.0  # nearly all readings must be this long ...
MOVED_BY_S = 0.010  # ... and this far off before a clock counts as moved
DRIFT_WINDOW_S = 300.0  # the drift is learned from this much of the past
BIN_S = 0.5  # readings are kept as one median per this long
GLIDE_S = 1.0  # time constant of the glide
MAX_PPM = 1000.0
STREAM_END_S = 3.0
REPORT_S = 10.0
MAX_EXTRA_S = 0.3
MIN_CHUNK, MAX_CHUNK = 256, 2048  # MIN_CHUNK halves at 48 kHz and below: the same time
CLOCK_STEP_S = 0.05  # PTP set this box's clock by more than this: a jump, not steering
WRONG_CLOCK_S = 0.5  # a report is sent the moment it is measured: further off means the two clocks differ
CLOCK_WARN_S = 5.0  # say so after this long ...
CLOCK_WARN_EVERY_S = 60.0  # ... and again
NO_REPORT_S = 5.0  # a subwoofer receiver needs the sender's play-time reports within this time
FEED_CHUNKS = 1.5  # CamillaDSP pauses the DAC after two chunk times without audio; never wait longer than this
QUEUE_CHUNKS = 3  # CamillaDSP's DAC buffer is four chunks; it must never be full (see _run_dsp)
LATE_WINDOW_S = 10.0  # audio arrives too late in this many half seconds of these ten: do something about it
LATE_TIMES = 4
GAP_LINES = 5  # gaps in the received audio described one by one, per report
DRY_MEMORY_S = 60.0  # after this long without a dropout smaller blocks may be tried again
SCORE_S = (0.00025, 0.0005, 0.001)  # how much of the time is the sound this close to its right place?
STALL_LINES = 5  # pauses of the DAC described one by one, per report
SETTLE_S = 0.4  # the start of a stream (DAC buffers still filling) does not count as late


@dataclass
class EngineConfig:
    group: str
    port: int
    rate: int
    bits: int  # 16 or 24
    channels: int
    device: str  # the DAC, for its position
    camilla: list[str]  # command line, config file last; reads S32_LE stereo from stdin
    chunk: int  # CamillaDSP chunk size in its config file, frames
    offset_ms: float = 3.0  # play this long after the front DAC (the DBA delay filter comes on top)
    payload_type: int | None = None
    source_ip: str = ""
    interface_ip: str = ""
    channel_offset: int = 0
    need_reports: bool = False  # subwoofer receiver: without the sender's play times it cannot line up
    env: dict = field(default_factory=dict)
    start_volume: dict = field(default_factory=dict)  # arguments of put_start_volume


class ClockLine:
    """Straight line time = offset + frames / rate * (1 + drift), fitted to noisy readings.

    A DAC's crystal does not jump, but what its driver reports does: an ODROID-C2 gives positions
    3-6 ms off for seconds at a time and then goes back. So every reading counts, over a long time,
    and the line follows the majority (medians, then a least-absolute-error fit). It only starts
    over when nearly all readings are far off for ``MOVED_S``: then the clock really is another one.
    """

    def __init__(self, rate: int, window_s: float, limit_s: float = 0.003) -> None:
        self.rate = rate
        self.window_s = window_s
        self.limit_s = limit_s
        self.worst, self.refused = 0.0, 0
        self.prior = 0.0  # drift learned so far; kept when the line starts over, it is the same crystal
        self.unsure = 1e-4  # how far that may be off (1e-6 = 1 ppm)
        self.reset()

    def reset(self) -> None:
        self.bins: deque[tuple[float, float]] = deque()  # medians of (frames, time - frames / rate)
        self.cur: list[tuple[float, float]] = []  # the readings of the bin being filled
        self.recent: deque[tuple[float, float, bool]] = deque()  # (frames, reading, far off?) of the last MOVED_S
        self.base = 0.0
        self.x0 = 0.0
        self.slope = self.prior  # seconds per frame, on top of 1 / rate
        self.ready = False

    def take_noise(self) -> tuple[float, int]:
        """(furthest reading from the line in seconds, readings beyond ``limit_s``) since the last call."""
        noise = (self.worst, self.refused)
        self.worst, self.refused = 0.0, 0
        return noise

    def add(self, frames: float, t: float) -> bool:
        """Add a reading; True when the line had to start over because the clock moved."""
        res = t - frames / self.rate
        miss = abs(res - self._res(frames)) if self.ready else 0.0
        self.worst = max(self.worst, miss)
        self.refused += miss > self.limit_s
        self.recent.append((frames, res, miss > MOVED_BY_S))
        while frames - self.recent[0][0] > MOVED_S * self.rate:
            self.recent.popleft()
        moved = False
        if miss > MOVED_BY_S and frames - self.recent[0][0] > 0.9 * MOVED_S * self.rate:
            far = [p for p in self.recent if p[2]]
            if len(far) >= 0.95 * len(self.recent):
                self.reset()
                self.cur = [(x, y) for x, y, _far in far[:-1]]
                moved = True
        if self.cur and frames - self.cur[0][0] >= BIN_S * self.rate:
            self.bins.append(self._middle(self.cur))
            self.cur = []
            while frames - self.bins[0][0] > DRIFT_WINDOW_S * self.rate:
                self.bins.popleft()
        self.cur.append((frames, res))
        if moved or len(self.bins) < 2 or len(self.cur) % 8 == 0:
            self._fit()
        return moved

    @staticmethod
    def _middle(pts: list[tuple[float, float]]) -> tuple[float, float]:
        x, y = np.array(pts).T
        return float(x.mean()), float(np.median(y))

    def _fit(self) -> None:
        pts = [*self.bins, self._middle(self.cur)] if self.cur else list(self.bins)
        x, y = np.array(pts).T
        span = float(x[-1] - x[0]) / self.rate
        self.x0 = float(x[-1])
        dx = x - self.x0
        # The drift, weighed by how sure it is: quiet readings show it within seconds, but 5 ms off for
        # some seconds looks like hundreds of ppm, so noisy ones need minutes.
        slope, unsure = self.prior, self.unsure
        if len(x) >= 6:
            limit = 3e-4 / self.rate
            fit, base = slope, float(np.median(y - dx * slope))
            for _ in range(8):  # least absolute error, by reweighting
                w = 1.0 / np.maximum(np.abs(y - base - dx * fit), 1e-5)
                mx, my = float(w @ dx / w.sum()), float(w @ y / w.sum())
                fit = float((w * (dx - mx)) @ (y - my) / ((w * (dx - mx)) @ (dx - mx)))
                fit = max(-limit, min(limit, fit))
                base = my - mx * fit
            fit_unsure = 2.0 * float(np.std(y - base - dx * fit)) / span + 1e-6
            trust = unsure**2 / (unsure**2 + fit_unsure**2)
            slope += trust * (fit - slope)
            unsure = max(5e-6, unsure * fit_unsure / float(np.hypot(unsure, fit_unsure)))
            if span > 60.0:
                self.prior, self.unsure = slope, max(1e-5, unsure)  # a crystal drifts a little with temperature
        # The place: the median over as long as the drift is known well enough for (0.4 ms).
        last = dx > -max(10.0, min(self.window_s, 8e-4 / unsure)) * self.rate
        self.base, self.slope = float(np.median((y - dx * slope)[last])), slope
        self.ready = True

    def _res(self, frames: float) -> float:
        return self.base + (frames - self.x0) * self.slope

    def time_of(self, frames: float) -> float:
        return frames / self.rate + self._res(frames)

    def frames_at(self, t: float) -> float:
        n = (t - self.base) * self.rate
        for _ in range(2):
            n = (t - self._res(n)) * self.rate
        return n


class LoopWatch:
    """Where the time went between two blocks of audio, so that a pause of the DAC can be explained.

    The main loop calls ``lap`` after each of its parts. A sleep is expected to last ``planned`` seconds; what it takes
    longer counts as waking up late. The kernel tells how long this program was ready to run without getting a core
    (second number in schedstat).
    """

    def __init__(self) -> None:
        try:
            self._sched = os.open("/proc/thread-self/schedstat", os.O_RDONLY)
        except OSError:
            self._sched = -1
        try:
            self._core = ctypes.CDLL(None).sched_getcpu
        except (OSError, AttributeError):
            self._core = lambda: -1
        self.blocks: deque[dict] = deque(maxlen=12)
        self._begin()

    def _queued(self) -> float:
        """Seconds spent waiting for a core so far."""
        if self._sched >= 0:
            try:
                return int(os.pread(self._sched, 100, 0).split()[1]) / 1e9
            except (OSError, ValueError, IndexError):
                self._sched = -1
        return 0.0

    def _begin(self) -> None:
        self.parts = dict.fromkeys(("asleep", "woke", "status", "audio", "write", "network", "other"), 0.0)
        self.start = self.mark = time.monotonic()
        self.cpu, self.queued = time.thread_time(), self._queued()

    def lap(self, part: str, planned: float = 0.0) -> None:
        now = time.monotonic()
        took, self.mark = now - self.mark, now
        if part == "asleep":
            self.parts["woke"] += max(0.0, took - planned)
            took = min(took, planned)
        self.parts[part] += took

    def block(self) -> None:
        """A block was handed over."""
        self.lap("write")
        self.blocks.append(
            {
                "at": self.mark,
                "gap": self.mark - self.start,
                "parts": self.parts,
                "cpu": time.thread_time() - self.cpu,
                "queued": self._queued() - self.queued,
                "core": self._core(),
            }
        )
        self._begin()

    def worst(self, within: float = 0.25) -> dict | None:
        """The longest time between two blocks lately."""
        now = time.monotonic()
        return max((b for b in self.blocks if now - b["at"] <= within), key=lambda b: b["gap"], default=None)


OWN_WORK = {
    "status": "reading the DAC's position",
    "audio": "working out the audio",
    "network": "taking in packets",
    "write": "handing over audio",
    "other": "doing its reports",
}


def stall_cause(block: dict | None, chunk_s: float) -> tuple[str, str]:
    """(short key, explanation) for a pause of the DAC; ``block`` is the longest time between two blocks around it."""
    if block is None or block["gap"] < 1.9 * chunk_s:
        return "player", "the audio was handed over in time, so CamillaDSP or the DAC's driver stood still"
    extra, parts = block["gap"] - chunk_s, block["parts"]
    if block["queued"] >= extra / 2:
        return "cpu", "the receiver had to wait for a processor core"
    part = max((p for p in parts if p != "asleep"), key=lambda p: parts[p])
    if part == "woke":
        return "woke", "the system woke the receiver too late (interrupts or a driver held the processor)"
    if block["cpu"] >= 0.6 * (block["gap"] - parts["asleep"]):
        return "own", f"the receiver itself took long ({OWN_WORK[part]})"
    if part == "write":
        return "full", "CamillaDSP did not take the audio"
    if part == "status":
        return "driver", "the sound driver was slow to tell the DAC's position"
    return "held", f"the receiver was held up by interrupts or a driver while {OWN_WORK[part]}"


class SampleRing:
    """Stereo samples stored at their (unwrapped) RTP timestamp; holes read as silence."""

    def __init__(self) -> None:
        self.buf = np.zeros((RING, 2), dtype=np.int32)
        self.buf.fill(0)  # takes the memory now: only memory that was touched is locked (see _lock_memory)
        self.end = 0  # first timestamp not yet received
        self.done = 0  # everything before this was played (and cleared)

    def reset(self, ts: int) -> None:
        self.buf[:] = 0
        self.end = self.done = ts

    def write(self, ts: int, pcm: np.ndarray) -> int:
        """Store frames; returns how many came too late to be played."""
        self.end = max(self.end, ts + len(pcm))
        late = max(0, min(len(pcm), self.done - ts))
        if late:
            pcm = pcm[late:]
            ts += late
        n = len(pcm)
        if n:
            i = ts % RING
            k = min(n, RING - i)
            self.buf[i : i + k] = pcm[:k]
            self.buf[: n - k] = pcm[k:]
        return late

    def read(self, pos: float, step: float, n: int) -> np.ndarray:
        """``n`` frames starting at ``pos`` (fractional), ``step`` apart; linear interpolation.

        Good enough for a subwoofer: below 200 Hz the error is under -100 dB at 96 kHz.
        """
        first = int(np.floor(pos))
        count = int(pos - first + step * (n - 1)) + 2
        seg = self.buf[np.arange(first, first + count) % RING]
        at = pos - first + step * np.arange(n)
        i = at.astype(np.int64)
        f = (at - i)[:, None]
        out = seg[i] * (1.0 - f) + seg[i + 1] * f
        return np.rint(out).astype("<i4")

    def clear_before(self, ts: int) -> None:
        if ts <= self.done:
            return
        n = min(ts - self.done, RING)
        i = (ts - n) % RING
        k = min(n, RING - i)
        self.buf[i : i + k] = 0
        self.buf[: n - k] = 0
        self.done = ts


def decode(payload: bytes, bits: int, channels: int, first: int) -> np.ndarray:
    """Big-endian L16/L24 -> stereo int32, left-justified (mono is doubled)."""
    width = bits // 8
    b = np.frombuffer(payload, dtype=np.uint8).reshape(-1, channels, width)
    first = min(first, channels - 1)
    pick = b[:, [first, min(first + 1, channels - 1)], :]
    out = np.zeros((len(b), 2, 4), dtype=np.uint8)
    out[:, :, 4 - width :] = pick[:, :, ::-1]
    return out.view("<i4").reshape(-1, 2)


def _rtp(data: bytes) -> tuple[int, int, int] | None:
    """(timestamp, payload type, payload offset) of a plain RTP packet."""
    if len(data) < 13 or data[0] >> 6 != 2:
        return None
    off = 12 + 4 * (data[0] & 0x0F)
    if data[0] & 0x10:
        if len(data) < off + 4:
            return None
        off += 4 + 4 * int.from_bytes(data[off + 2 : off + 4], "big")
    if off >= len(data) or data[0] & 0x20:
        return None
    return int.from_bytes(data[4:8], "big"), data[1] & 0x7F, off


def _peak_db(pcm: np.ndarray) -> float:
    """The loudest sample, in dB below full scale (-200 for digital silence)."""
    peak = int(np.abs(pcm.astype(np.int64)).max()) if len(pcm) else 0
    return round(20 * math.log10(peak / 2**31), 1) if peak else -200.0


def unwrap(value: int, near: int) -> int:
    d = (value - near) & 0xFFFFFFFF
    return near + (d - (1 << 32) if d >= 1 << 31 else d)


def _lock_memory() -> None:
    """Keep in memory what this program uses, and nothing that is only reserved.

    numpy's math library reserves about 320 MB on a Raspberry Pi 5 for work this program never gives it (192 MB fixed,
    32 MB for each core). Locking everything that is reserved, as ``mlockall(MCL_CURRENT)`` does, loads all of it. So
    memory is locked as it is touched, and the program code, which would have to be read from the SD card when it first
    runs, is loaded now.
    """
    libc = ctypes.CDLL(None)
    if libc.mlockall(1 | 4):  # MCL_CURRENT | MCL_ONFAULT
        return
    with open("/proc/self/maps") as maps:
        for line in maps.read().splitlines():
            part = line.split(maxsplit=5)
            if len(part) == 6 and part[1].startswith("r") and part[5].startswith("/") and not part[5].startswith("/dev/"):
                low, high = (int(x, 16) for x in part[0].split("-"))
                libc.mlock(ctypes.c_void_p(low), ctypes.c_size_t(high - low))


def _stay_ready() -> None:
    """Nothing may hold this program up for long: keep it in memory, and no clean-up rounds of Python's."""
    try:
        _lock_memory()
    except (OSError, AttributeError):
        pass
    gc.collect()
    gc.freeze()
    gc.disable()


def _child_setup() -> None:
    """In the CamillaDSP child: die with the engine, run ahead of ordinary programs."""
    ctypes.CDLL(None).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    try:
        os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(61))
    except (OSError, AttributeError):
        pass


class Engine:
    def __init__(self, cfg: EngineConfig, emit=None, clock_ns=None, steady_ns=None) -> None:
        self.cfg = cfg
        self.emit = emit or (lambda **ev: print(json.dumps(ev), flush=True))
        self._clock_ns = clock_ns or (lambda: time.clock_gettime_ns(time.CLOCK_REALTIME))
        # Both clocks run at the same rate; the monotonic one is never set. Their distance changes only when
        # the clock is set to another time.
        self._steady_ns = steady_ns or clock_ns or time.monotonic_ns
        self.set_by_ns = 0  # by how much the clock was set since the start
        self.streaming = False
        # Times are seconds since a local origin: float64 keeps far below a sample.
        self.origin_ns = self._clock_ns()
        self.apart_ns = self.origin_ns - self._steady_ns()
        self.ring = SampleRing()
        self.front = ClockLine(cfg.rate, 120.0)
        self.dac = ClockLine(cfg.rate, 120.0)
        self.proc: subprocess.Popen | None = None
        self.stop = False
        self.least_chunk = MIN_CHUNK if cfg.rate > 48000 else MIN_CHUNK // 2
        self.chunk_floor = self.least_chunk  # raised for a while when the DAC ran dry with a smaller one
        self.xruns: deque[float] = deque()  # dropouts while playing
        self.idle_xruns: deque[float] = deque()  # and while waiting for audio, e.g. while the box starts
        self.held = False  # the DAC was paused just now
        self.off, self.breaks = 0.0, 0  # furthest from the right time, and breaks, since the last level event
        self.pauses = 0  # CamillaDSP paused the DAC, because this program did not hand over audio in time
        self.watch = LoopWatch()
        self.spell = 0.0  # seconds the sound has been off by more than half a millisecond without a break
        self.start_chunk = cfg.chunk
        self.dac_buffer = 0  # frames, known once the DAC runs
        self.switch_to = 0  # chunk size to restart CamillaDSP with
        self.extra = 0.0  # added delay when the audio arrives too late to be in time
        self.pos: float | None = None  # next timestamp to hand over
        # Timestamps are counted from the one that belongs to the origin (keeps the numbers small).
        self.ts_ref = ((self.origin_ns * cfg.rate) // 1_000_000_000) & 0xFFFFFFFF
        self.last_rx = 0.0
        self.reports = 0
        self.last_seq: int | None = None  # RTP packet number of the newest packet
        self.last_pcm = np.zeros((0, 2), dtype=np.int32)  # the audio that came last
        self.wrong_clock: float | None = None  # seconds the sender's clock is away from ours
        self.wrong_since: float | None = None
        self.next_clock_warn = 0.0
        self.checked_reports = False
        self.least_slack = 1.0
        self.late_now, self.slack_now = 0, 0.0  # frames too late, and the worst spare time, since the last look
        self.late_marks: deque[float] = deque()  # when audio arrived too late
        self.on_time_since = 0.0
        self._new_stats()

    # -- helpers ----------------------------------------------------------

    def now(self) -> float:
        """Seconds since the origin. This never jumps: when the clock is set, the origin moves with it.

        After the Master restarts, PTP can set this clock back by an hour and forward again. The DAC and all
        timers here know nothing of that. The Master's play times are in the new time as well, so what was
        learned from them still holds and the sound goes on.
        """
        before = self._steady_ns()
        clock = self._clock_ns()
        after = self._steady_ns()
        jump = clock - (before + after) // 2 - self.apart_ns
        if abs(jump) > CLOCK_STEP_S * 1e9 and after - before < 5_000_000:  # else: held up between the readings
            self.apart_ns += jump
            self.origin_ns += jump
            self.set_by_ns += jump
            self.emit(ev="clock_set", by_s=round(jump / 1e9, 3), playing=self.streaming)
        return (clock - self.origin_ns) / 1e9

    def _new_stats(self) -> None:
        self.st = {"packets": 0, "lost": 0, "late": 0, "slack": None, "err": [], "snaps": 0, "jumped": [], "wait": 0.0, "pauses": 0, "gaps": 0}
        self.st |= {"causes": {}, "score": [0.0] * (1 + len(SCORE_S)), "spells": []}
        self.clock_mark = self._clock_pair()

    def _clock_pair(self) -> tuple[int, int]:
        """This box's (PTP-steered clock, untouched crystal clock), to see how much the first is being pushed."""
        raw = getattr(time, "CLOCK_MONOTONIC_RAW", None)
        self.now()  # takes notice when the clock was set
        return self._clock_ns() - self.set_by_ns, time.clock_gettime_ns(raw) if raw is not None else time.monotonic_ns()

    def _clock_ppm(self) -> float | None:
        steered, raw = (a - b for a, b in zip(self._clock_pair(), self.clock_mark, strict=True))
        return round((steered - raw) / raw * 1e6, 1) if raw > 1_000_000_000 else None

    def _open_sockets(self) -> list[socket.socket]:
        socks = []
        for port in (self.cfg.port, self.cfg.port + 1):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
            except OSError:
                pass
            s.bind((self.cfg.group, port))
            iface = socket.inet_aton(self.cfg.interface_ip) if self.cfg.interface_ip else b"\0" * 4
            s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(self.cfg.group) + iface)
            s.setblocking(False)
            socks.append(s)
        return socks

    # -- network ----------------------------------------------------------

    def _receive(self, rtp: socket.socket, rtcp: socket.socket) -> None:
        run: list[bytes] = []
        run_ts = run_end = run_missing = 0
        frame = self.cfg.channels * self.cfg.bits // 8
        now = self.now()

        def store() -> None:
            nonlocal run
            if run:
                self._store(run_ts, b"".join(run), now, run_missing)
                run = []

        while True:
            try:
                data, addr = rtp.recvfrom(9000)
            except (BlockingIOError, InterruptedError):
                break
            if self.cfg.source_ip and addr[0] != self.cfg.source_ip:
                continue
            head = _rtp(data)
            if head is None or (self.cfg.payload_type is not None and head[1] != self.cfg.payload_type):
                continue
            payload = data[head[2] :]
            if len(payload) % frame:
                continue
            ts = unwrap(head[0] - self.ts_ref, run_end if run else self.ring.end if self.streaming else self._ts_now(now))
            self.st["packets"] += 1
            # the packet numbers tell audio lost on the way from audio the sender never sent
            seq = int.from_bytes(data[2:4], "big")
            missing = 0 if self.last_seq is None else (seq - self.last_seq - 1) & 0xFFFF
            if missing < 0x8000:  # else: a packet that was overtaken
                self.last_seq = seq
            else:
                missing = 0
            if run and ts != run_end:
                store()
            if not run:
                run_ts, run_missing = ts, missing
            run.append(payload)
            run_end = ts + len(payload) // frame
        store()
        while True:
            try:
                data, addr = rtcp.recvfrom(1500)
            except (BlockingIOError, InterruptedError):
                break
            if self.cfg.source_ip and addr[0] != self.cfg.source_ip:
                continue
            if len(data) >= 28 and data[0] >> 6 == 2 and data[1] == 200 and self.streaming:
                sec, frac, ts32 = struct.unpack_from("!III", data, 8)
                ns = (sec - NTP_EPOCH) * 1_000_000_000 + ((frac * 1_000_000_000) >> 32)
                t = (ns - self.origin_ns) / 1e9
                if abs(t - now) > WRONG_CLOCK_S:
                    # The two clocks are not synchronised (yet). What was learned before stays in use meanwhile.
                    self.wrong_clock = t - now
                    if self.wrong_since is None:
                        self.wrong_since, self.next_clock_warn = now, now + CLOCK_WARN_S
                    continue
                self.wrong_clock = None
                self.reports += 1
                if self.front.add(unwrap(ts32 - self.ts_ref, self.ring.end), t):
                    self.emit(ev="note", text="the front DAC's timing changed; lining up again")

    def _judge(self, off: float, seconds: float) -> None:
        """Keep count of how close to its right place the sound was, for ``seconds`` of it."""
        off += self.extra
        score = self.st["score"]
        score[0] += seconds
        for i, limit in enumerate(SCORE_S, 1):
            score[i] += seconds if off <= limit else 0.0
        if off > SCORE_S[1]:
            self.spell += seconds
        elif self.spell:
            self.st["spells"].append(round(self.spell, 2))
            self.spell = 0.0

    def _paused(self) -> None:
        """The DAC was paused: count it and say why."""
        self.pauses += 1
        self.st["pauses"] += 1
        self.breaks += 1
        block, chunk_s = self.watch.worst(), self.cfg.chunk / self.cfg.rate
        key, why = stall_cause(block, chunk_s)
        self.st["causes"][key] = self.st["causes"].get(key, 0) + 1
        if self.streaming and self.st["pauses"] <= STALL_LINES:
            ms = {} if block is None else {k: round(1000 * v, 1) for k, v in block["parts"].items()}
            self.emit(
                ev="stall",
                why=why,
                gap_ms=None if block is None else round(1000 * block["gap"], 1),
                limit_ms=round(2000 * chunk_s, 1),
                cpu_ms=None if block is None else round(1000 * block["cpu"], 1),
                queued_ms=None if block is None else round(1000 * block["queued"], 1),
                core=-1 if block is None else block["core"],
                parts=ms,
            )

    def _ts_now(self, now: float) -> int:
        """The timestamp a PTP-stamped stream that begins at ``now`` carries."""
        return int(self._stamp(now))

    def _stamp(self, t: float) -> float:
        return t * self.cfg.rate + self.set_by_ns * self.cfg.rate / 1e9

    def _store(self, ts: int, payload: bytes, now: float, missing: int = 0) -> None:
        pcm = decode(payload, self.cfg.bits, self.cfg.channels, self.cfg.channel_offset)
        jump = ts - self.ring.end
        if not self.streaming or abs(jump) > self.cfg.rate // 5:
            if not self.streaming:
                self.streaming = True
                self._new_stats()
                self.emit(ev="start")
            self.ring.reset(ts)
            self.front.reset()
            self.reports = 0
            self.wrong_clock = None
            self.checked_reports = False
            self.pos = None
            self.spell = 0.0
            self.stream_t0 = now
            self.next_report = now + 3.0
            self.next_level = now
            self.level = 0
            self.least_slack = 1.0
            self.late_now, self.slack_now = 0, 0.0
            self.late_marks.clear()
            self.on_time_since = now
        elif jump > 0:
            self.st["lost"] += jump
            self.st["gaps"] += 1
            if self.st["gaps"] <= GAP_LINES:
                edge = self.cfg.rate // 50  # 20 ms on each side of the gap
                self.emit(
                    ev="gap",
                    ms=round(jump * 1000 / self.cfg.rate, 1),
                    packets_lost=missing,
                    before_db=_peak_db(self.last_pcm[-edge:]),
                    after_db=_peak_db(pcm[:edge]),
                )
        self.last_pcm = pcm
        if self.pos is not None and now - self.stream_t0 > SETTLE_S:
            slack = (ts - self.pos) / self.cfg.rate
            if self.st["slack"] is None or slack < self.st["slack"]:
                self.st["slack"] = slack
            self.slack_now = min(self.slack_now, slack)
        late = self.ring.write(ts, pcm)
        if now - self.stream_t0 > SETTLE_S:
            self.st["late"] += late
            self.late_now += late
        self.level = max(self.level, int(np.abs(pcm.astype(np.int64)).max()))
        self.last_rx = now

    # -- playout ----------------------------------------------------------

    def _wanted(self, t_out: float) -> float:
        """The timestamp that must leave this DAC at ``t_out``."""
        t = t_out - self.cfg.offset_ms / 1000.0 - self.extra
        if self.front.ready:
            return self.front.frames_at(t)
        return self._stamp(t)  # until the first report: stamps follow PTP time

    def _next_block(self, t_out: float, n: int) -> bytes:
        if not self.streaming:
            return bytes(n * 8)
        want = self._wanted(t_out)
        err = 0.0 if self.pos is None else (want - self.pos) / self.cfg.rate
        limit = START_SNAP_S if t_out - self.stream_t0 <= START_S else SNAP_S
        settled = self.front.ready and self.pos is not None and t_out - self.stream_t0 > START_S
        if self.held and settled:  # what was in the queue during the pause plays this much off
            self._judge(abs(err), self.queue / self.cfg.rate)
        if self.held:  # there is a break in the sound already: go to the right place at once, not gliding
            limit, self.held = 0.0, False
        if self.pos is None or abs(err) > limit:
            if self.pos is not None:
                self.st["snaps"] += 1
                self.breaks += 1
                self.st["jumped"].append(round(err * 1000, 2))
            self.pos = want  # when this goes back, played (cleared) frames read as silence: a short pause
            if want < self.ring.done - self.cfg.rate:
                # Not played: the place was a wrong guess, made before the sender's first report. Left like that,
                # all audio up to there would count as too late.
                self.ring.done = int(np.floor(want))
            err = 0.0
        self.st["err"].append(err)
        if settled:
            self._judge(abs(err), n / self.cfg.rate)
        self.off = max(self.off, err, key=abs)
        # Base step from both fitted clocks, plus a gentle pull towards the line.
        nominal = (1.0 + self.dac.slope * self.cfg.rate) / (1.0 + self.front.slope * self.cfg.rate)
        step = nominal + max(-MAX_PPM, min(MAX_PPM, err / GLIDE_S * 1e6)) * 1e-6
        out = self.ring.read(self.pos, step, n)
        self.pos += step * n
        self.ring.clear_before(int(np.floor(self.pos)))
        return out.tobytes()

    def _adapt(self, now: float) -> None:
        """If the audio keeps arriving too late: use smaller blocks, and if that is not enough play later.

        Once is only a hiccup of the sender: that costs a short hole, and playing everything after it
        late would be worse.
        """
        if now < self.next_adapt:
            return
        self.next_adapt = now + 0.5
        late, slack = self.late_now, self.slack_now
        self.late_now, self.slack_now = 0, 0.0
        while self.late_marks and now - self.late_marks[0] > LATE_WINDOW_S:
            self.late_marks.popleft()
        if late < self.cfg.rate // 1000:
            if self.extra and now - self.on_time_since > DRY_MEMORY_S:
                self.extra = 0.0  # try again; if it is still needed it comes back
                self.on_time_since = now
                self.emit(ev="note", text="the audio has been on time for a while: playing at the set time again")
            return
        self.on_time_since = now
        self.late_marks.append(now)
        if len(self.late_marks) < LATE_TIMES:
            return
        self.late_marks.clear()
        if self.xruns and now - self.xruns[-1] > DRY_MEMORY_S:
            self.xruns.clear()
        if not self.xruns:
            self.chunk_floor = self.least_chunk
        if self.cfg.chunk // 2 >= self.chunk_floor:
            self.switch_to = self.cfg.chunk // 2
            self.emit(ev="blocks", chunk=self.switch_to, why="the audio keeps arriving too late")
            return
        self.extra = min(MAX_EXTRA_S, self.extra + 0.004 - slack)
        self.emit(ev="late", extra_ms=round(self.extra * 1000, 1))

    def _time_for_larger(self) -> bool:
        """Blocks twice as large play from a queue twice as long. Without that much time to spare the audio would
        come too late for it, and that is a hole in the sound as well."""
        slack = [s for s in (self.st["slack"], self.least_slack if self.streaming else None) if s is not None]
        return min(slack, default=1.0) > QUEUE_CHUNKS * self.cfg.chunk / self.cfg.rate + 0.002

    @property
    def queue(self) -> int:
        """Frames kept ahead of the DAC: always whole chunks (see _run_dsp)."""
        chunk = self.cfg.chunk
        want = QUEUE_CHUNKS * chunk
        return max(chunk, min(want, self.dac_buffer - chunk) // chunk * chunk) if self.dac_buffer else want

    def _use_chunk(self, chunk: int) -> None:
        """Write another chunk size into CamillaDSP's config file (used at its next start)."""
        path = self.cfg.camilla[-1]
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        text = re.sub(r"(?m)^(\s+chunksize:) .*$", rf"\1 {chunk}", text)
        text = re.sub(r"(?m)^(\s+target_level:) .*$", rf"\1 {chunk}", text)
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(path + ".tmp", path)
        self.cfg.chunk = chunk

    def _check_reports(self, now: float) -> None:
        if self.checked_reports or not self.cfg.need_reports or now - self.stream_t0 < NO_REPORT_S:
            return
        self.checked_reports = True
        if self.reports:
            return
        if self.wrong_clock is not None:
            self.checked_reports = False
            self.stream_t0 = now  # look again: PTP is probably still setting the clock (see _check_clock)
        else:
            self.emit(ev="no_reports")

    def _check_clock(self, now: float) -> None:
        """Say so when the sender's play times are refused because the two clocks differ."""
        if self.wrong_clock is None:
            if self.wrong_since is not None and self.next_clock_warn > self.wrong_since + CLOCK_WARN_S:
                self.emit(ev="clock_ok", after_s=round(now - self.wrong_since, 1))
            self.wrong_since = None
        elif self.wrong_since is not None and now >= self.next_clock_warn:
            self.next_clock_warn = now + CLOCK_WARN_EVERY_S
            self.emit(ev="clock_off", by_s=round(self.wrong_clock, 1), by_last=self.front.ready)

    def _report(self, now: float) -> None:
        if now >= self.next_level:
            self.next_level = now + 1.0
            self.emit(ev="level", peak=self.level, off_ms=round(1000 * self.off, 3), breaks=self.breaks)
            self.level, self.off, self.breaks = 0, 0.0, 0
        if not self.streaming or now < self.next_report:
            return
        self.next_report = now + REPORT_S
        if self.st["slack"] is not None:
            self.least_slack = min(self.least_slack, self.st["slack"])
        err = self.st["err"]
        front_noise, front_refused = self.front.take_noise()
        dac_noise, dac_refused = self.dac.take_noise()
        self.emit(
            ev="timing",
            after_front_ms=round(self.cfg.offset_ms + self.extra * 1000, 2),
            locked=self.front.ready and self.reports > 3 and self.wrong_clock is None,
            reports=self.reports,
            clock_off_s=None if self.wrong_clock is None else round(self.wrong_clock, 1),
            err_ms=round(1000 * max((abs(e) for e in err), default=0.0), 3),
            drift_ppm=round((self.dac.slope - self.front.slope) * self.cfg.rate * 1e6, 1),
            slack_ms=None if self.st["slack"] is None else round(self.st["slack"] * 1000, 1),
            queue_ms=round(self.queue * 1000 / self.cfg.rate, 1),
            packets=self.st["packets"],
            lost_ms=round(self.st["lost"] * 1000 / self.cfg.rate, 1),
            late_ms=round(self.st["late"] * 1000 / self.cfg.rate, 1),
            jumps=self.st["snaps"],
            jump_ms=sorted(self.st["jumped"], key=abs, reverse=True)[:6],
            front_noise_ms=round(front_noise * 1000, 2),
            dac_noise_ms=round(dac_noise * 1000, 2),
            front_refused=front_refused,
            dac_refused=dac_refused,
            clock_ppm=self._clock_ppm(),
            pauses=self.st["pauses"],
            wait_ms=round(self.st["wait"] * 1000, 1),
            causes=self.st["causes"],
            score_s=[round(s, 2) for s in self.st["score"]],
            spells=self.st["spells"][:50],
        )
        self._new_stats()

    def _end_if_idle(self, now: float) -> None:
        if self.streaming and now - self.last_rx > STREAM_END_S:
            self.streaming = False
            self.pos = None
            self.extra = 0.0
            self.emit(ev="end")
            chunk = self.cfg.chunk
            if chunk > self.start_chunk and not (self.xruns and now - self.xruns[-1] < DRY_MEMORY_S):
                self.xruns.clear()
                self.chunk_floor = self.least_chunk
                self.switch_to = self.start_chunk
                self.emit(ev="blocks", chunk=self.switch_to, why="there were no more dropouts")
            elif chunk < self.start_chunk and self.least_slack < 1.0 and self.least_slack > 3 * chunk / self.cfg.rate + 0.006:
                self.switch_to = chunk * 2  # there is time to spare again: go back towards the safer size
                self.emit(ev="blocks", chunk=self.switch_to, why="there is time for larger ones")

    # -- main loop --------------------------------------------------------

    def _write(self, data: bytes) -> bool:
        """Hand bytes to CamillaDSP; False when it stopped or does not take them."""
        fd = self.proc.stdin.fileno()
        view = memoryview(data)
        deadline = time.monotonic() + 1.0
        while view:
            try:
                view = view[os.write(fd, view) :]
            except BlockingIOError:
                if time.monotonic() > deadline or self.stop:
                    return False
                select.select([], [fd], [], 0.05)
            except OSError:
                return False
        return True

    def _run_dsp(self, socks: list[socket.socket]) -> str:
        """Run CamillaDSP and feed it until something fails; returns the reason."""
        cfg = self.cfg
        # Before every start, also the ones this program makes by itself: CamillaDSP's own state file
        # can be empty or behind after it was closed.
        if cfg.start_volume:
            try:
                muted = put_start_volume(**cfg.start_volume)
            except OSError as exc:
                return f"the start volume cannot be written ({exc})"
            if muted:
                self.emit(ev="note", text=f"CamillaDSP starts muted: {muted}")
        self.proc = subprocess.Popen(
            cfg.camilla,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={**os.environ, **cfg.env},
            preexec_fn=_child_setup,  # noqa: PLW1509 - this process has a single thread
        )
        os.set_blocking(self.proc.stdin.fileno(), False)
        written = 0  # frames handed over
        zero = 0  # ``written`` when the DAC's position counter was 0
        trigger = ""
        wrote_at = 0.0  # when the last block was handed over
        slip: list[int] = []
        stood = 0  # its value when the DAC stood still after a dropout
        last_appl = 0  # the DAC's counter of handed over frames, as last seen
        opened = time.monotonic()
        self.dac.reset()
        self.dac_buffer = 0
        state = "prime"
        next_status = 0.0
        watch = self.watch
        while not self.stop:
            if self.switch_to:
                return ""
            if self.proc.poll() is not None:
                return f"CamillaDSP stopped (exit code {self.proc.returncode})"
            now = self.now()
            watch.lap("other")
            if state == "prime":
                # The first frames start the DAC; it then always has ``queue`` frames ahead of it.
                if not self._write(bytes(self.queue * 8)):
                    return "CamillaDSP does not take audio"
                zero = written
                written += self.queue
                self.dac.reset()
                last_appl = 0
                state = "wait"
                opened = time.monotonic()
                wrote_at = self.now()
                watch.block()
            if now >= next_status or state != "run":
                next_status = now + 0.013
                t1 = self.now()
                dac = read_dac_status(cfg.device)
                t2 = self.now()
                watch.lap("status")
                ran_dry = dac is not None and not dac.running and dac.appl_ptr > 0 and time.monotonic() - opened > 1.5
                if state == "wait" and not ran_dry:
                    if dac is not None and dac.running and dac.hw_ptr > 0 and dac.trigger_time != trigger:
                        trigger = dac.trigger_time
                        state = "run"
                        self.dac_buffer = max(dac.buffer_size, 2 * cfg.chunk)
                        if dac.appl_ptr >= stood > MAX_CHUNK * 8:
                            zero -= stood  # it was only held, not prepared again: its counter went on
                        self.emit(ev="dac", rate=dac.rate, period=dac.period_size, buffer=dac.buffer_size)
                        if dac.rate and dac.rate != cfg.rate:
                            return f"the DAC runs at {dac.rate} Hz instead of {cfg.rate} Hz"
                    elif time.monotonic() - opened > 8.0:
                        return "the DAC did not start"
                elif dac is not None and dac.appl_ptr >= last_appl > 0 and (dac.state == "PAUSED" or (dac.running and dac.trigger_time != trigger)):
                    # CamillaDSP got no audio for two chunk times and paused the DAC. Nothing is lost and its
                    # counters go on, so only its clock has moved. The next audio starts it again.
                    if dac.running:
                        trigger = dac.trigger_time
                        self.dac.reset()
                        slip.clear()
                        self.held = True
                        self._paused()
                elif dac is None or not dac.running or dac.trigger_time != trigger:
                    # The DAC ran dry. Let everything in flight drain, then start again from a known point.
                    self.emit(ev="xrun")
                    slip.clear()
                    # A box that is starting up is busy: dropouts without audio do not say much.
                    runs, limit = (self.xruns, 3) if self.streaming else (self.idle_xruns, 6)
                    runs.append(now)
                    while now - runs[0] > 60.0:
                        runs.popleft()
                    if len(runs) >= limit and cfg.chunk < MAX_CHUNK and self._time_for_larger():
                        self.idle_xruns.clear()
                        self.xruns = deque([now])
                        self.chunk_floor = self.switch_to = cfg.chunk * 2
                        self.emit(ev="blocks", chunk=self.switch_to, why="the DAC ran dry three times in a minute")
                    part = written % cfg.chunk
                    if part and not self._write(bytes((cfg.chunk - part) * 8)):
                        return "CamillaDSP does not take audio"
                    written += (cfg.chunk - part) % cfg.chunk
                    self._drain(cfg)
                    dac = read_dac_status(cfg.device)
                    trigger, stood = (dac.trigger_time, dac.appl_ptr) if dac is not None else (trigger, 0)
                    state = "prime"
                    continue
                if dac is not None and state == "run":
                    last_appl = dac.appl_ptr
                if state == "run" and dac is not None and dac.running and (t2 - t1 < 0.002 or not self.dac.ready):
                    self.dac.add(dac.played, (t1 + t2) / 2)
                    # Cross-check the bookkeeping: between blocks CamillaDSP holds nothing, everything
                    # must have reached the DAC (its buffer is never full, because ``queue`` is a chunk
                    # smaller). Frames left over from before an underrun, or silence CamillaDSP added,
                    # show here.
                    if t1 - wrote_at > min(0.0012, 0.2 * cfg.chunk / cfg.rate) and self.queue < dac.buffer_size:
                        slip.append(written - zero - dac.appl_ptr)
                        if len(slip) >= 12:
                            by = max(set(slip), key=slip.count)
                            if by and slip.count(by) >= 9:
                                zero += by
                                self.emit(ev="note", text=f"lined up again: the DAC got {-by:+d} frames more than were sent to CamillaDSP")
                            slip.clear()
            watch.lap("other")
            wait = 0.005
            gap = self.now() - wrote_at
            if state == "wait" and gap >= FEED_CHUNKS * cfg.chunk / cfg.rate and written - zero < self.queue + 2 * cfg.chunk:
                # The DAC takes a moment to start. Without audio meanwhile, CamillaDSP would pause it at once.
                if not self._write(bytes(cfg.chunk * 8)):
                    return "CamillaDSP does not take audio"
                written += cfg.chunk
                wrote_at = self.now()
                watch.block()
            if state == "run" and not self.dac.ready:
                wait = 0.002  # it was paused just now: wait for its new position
                if gap >= cfg.chunk / cfg.rate:
                    if not self._write(self._next_block(self.now() + (written - zero - last_appl + cfg.chunk) / cfg.rate, cfg.chunk)):
                        return "CamillaDSP does not take audio"
                    written += cfg.chunk
                    wrote_at = self.now()
                    watch.block()
            elif state == "run":
                played = self.dac.frames_at(self.now())
                # Whole chunks only: when the next bytes take over about 16 ms, CamillaDSP fills a part
                # of a chunk up with silence, and everything after it would play that much later.
                block = cfg.chunk
                ahead = written - zero - played
                # More in the queue than wanted: it shrinks by itself while blocks are handed over a little
                # slower than they are played. Waiting until it fits would starve CamillaDSP.
                if ahead <= self.queue - block or gap >= FEED_CHUNKS * block / cfg.rate:
                    if ahead < -cfg.rate:
                        return "lost track of the DAC position"
                    n = block * max(1, int((self.queue - ahead) // block))
                    t_out = self.dac.time_of(written - zero)
                    audio = self._next_block(t_out, n)
                    watch.lap("audio")
                    if not self._write(audio):
                        return "CamillaDSP does not take audio"
                    written += n
                    wrote_at = self.now()
                    watch.block()
                    if self.streaming:
                        self.st["wait"] = max(self.st["wait"], gap)
                    wait = 0.0
                else:
                    wait = min((ahead - (self.queue - block)) / cfg.rate, FEED_CHUNKS * block / cfg.rate - gap)
            pause = min(0.02, max(0.0, wait))
            watch.lap("audio")
            ready = select.select(socks, [], [], pause)[0]
            watch.lap("asleep", pause)
            if ready:
                self._receive(*socks)
                watch.lap("network")
                if wait > 0.002:
                    time.sleep(0.001)  # let a burst arrive as a whole
                    watch.lap("asleep", 0.001)
            now = self.now()
            self._end_if_idle(now)
            if os.getppid() != self.parent:
                self.stop = True  # Hydra Sound is gone
            if self.streaming:
                self._adapt(now)
                self._check_reports(now)
                self._check_clock(now)
                self._report(now)
        return ""

    def _drain(self, cfg: EngineConfig) -> None:
        """Wait until the DAC stands still (everything handed over was played or lost)."""
        last, still = None, 0
        for _ in range(100):
            time.sleep(0.02)
            dac = read_dac_status(cfg.device)
            mark = None if dac is None else (dac.running, dac.appl_ptr, dac.trigger_time)
            still = still + 1 if mark == last and (dac is None or not dac.running) else 0
            last = mark
            if still >= 3:
                return

    def run(self) -> int:
        try:
            os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(62))
        except (OSError, AttributeError):
            pass
        self.parent = os.getppid()
        socks = self._open_sockets()
        self.emit(ev="ready")
        self.next_adapt = self.next_report = self.next_level = self.stream_t0 = 0.0
        delay = 1.0
        while not self.stop:
            began = time.monotonic()
            why = self._run_dsp(socks)
            self._kill_dsp()
            if self.stop:
                break
            if self.switch_to:
                self._use_chunk(self.switch_to)
                self.switch_to = 0
                continue
            delay = 1.0 if time.monotonic() - began > 30 else min(delay * 2, 15.0)
            self.emit(ev="dsp_stopped", why=why, retry_s=delay)
            end = time.monotonic() + delay
            while not self.stop and time.monotonic() < end:
                time.sleep(0.05)
            self._receive(*socks)  # drop what queued up meanwhile
        return 0

    def _kill_dsp(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            proc.stdin.close()
        except OSError:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def main() -> int:
    engine = Engine(EngineConfig(**json.loads(sys.argv[1])))

    def on_signal(*_a) -> None:
        engine.stop = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    _stay_ready()
    return engine.run()


if __name__ == "__main__":
    sys.exit(main())
