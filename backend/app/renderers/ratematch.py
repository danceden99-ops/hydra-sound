"""Clock-drift compensation for the network PCM receivers (VBAN, standalone AES67).

The sender and the DAC run on different clocks. Without compensation the jitter buffer slowly
fills or empties; at the limit the receiver drops the oldest audio or writes silence, which is
an audible click. ``RateMatcher`` removes the drift instead: it watches the buffer level and, only
when the level has wandered away from where it started, plays the audio a few hundred ppm faster
or slower with a windowed-sinc interpolator until the level is back.

* While the level is close to its reference the audio is passed through untouched (bit exact).
* While correcting, samples are interpolated (32-tap Kaiser-windowed sinc, flat to 0.40 of
  the sample rate), at most +/-1000 ppm (1.7 cents).
* Returning to pass-through waits for the interpolator to sit within 0.1 sample of a whole sample
  and then hands over the frames still held, so nothing is dropped or repeated.

The controller is a PI loop on the low-pass filtered level error. All of this runs in the player's
writer thread; nothing here is thread-safe on its own.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable

import numpy as np

logger = logging.getLogger(__name__)

HALF = 16  # interpolation kernel half width (input samples)
TAPS = 2 * HALF
PHASES = 512  # fractional-position table resolution (coefficients are also interpolated)
KAISER_BETA = 10.0
CUTOFF = 0.47  # kernel cutoff, cycles per input sample

EPS_MAX = 1e-3  # largest correction (1000 ppm)
KP = 0.30  # 1/s: correction per second of buffer error
KI = 0.0225  # 1/s^2
LEVEL_TAU_S = 1.0  # smoothing of the level measurement (packets arrive in lumps)
EXIT_HOLD_S = 3.0  # level must stay near the reference this long before pass-through resumes
SNAP_MAX = 0.1  # sample: allowed phase error when handing back to pass-through
SNAP_TIMEOUT_S = 3.0  # hand back anyway after waiting this long for a good phase

SUPPORTED_FORMATS = ("S16_LE", "S24_3LE", "S32_LE")

# Give up (back to plain pass-through for the rest of the session) if correcting costs more
# than this share of real time, averaged over LOAD_TAU_S: a slow CPU must not starve the player.
MAX_LOAD = 0.40
LOAD_TAU_S = 2.0
LOAD_MIN_BLOCKS = 50


def _build_table() -> np.ndarray:
    """coef[p, k]: weight of input sample ``i - (HALF-1) + k`` for an output at ``i + p/PHASES``."""
    frac = np.arange(PHASES + 1) / PHASES
    x = np.arange(TAPS)[None, :] - (HALF - 1) - frac[:, None]
    inside = np.clip(1.0 - (x / HALF) ** 2, 0.0, None)
    window = np.i0(KAISER_BETA * np.sqrt(inside)) / np.i0(KAISER_BETA)
    h = 2 * CUTOFF * np.sinc(2 * CUTOFF * x) * window
    return h / h.sum(axis=1, keepdims=True)  # unity gain at DC for every phase


_TABLE = _build_table()
_TAP_OFFSETS = np.arange(TAPS) - (HALF - 1)


class SincInterpolator:
    """Streaming variable-ratio interpolator. ``run(x, ratio)`` reads the input ``ratio`` times
    faster than it writes (``ratio > 1`` consumes input faster). Float in, float out."""

    def __init__(self, channels: int, history: np.ndarray | None = None) -> None:
        self.channels = channels
        self.restart(history)

    def restart(self, history: np.ndarray | None = None) -> None:
        """Start at the frame after ``history`` (the last HALF-1 frames already played)."""
        hist = np.zeros((HALF - 1, self.channels))
        if history is not None and len(history):
            h = history[-(HALF - 1) :]
            hist[HALF - 1 - len(h) :] = h
        self.buf = hist
        self.pos = float(HALF - 1)

    def run(self, x: np.ndarray, ratio: float) -> np.ndarray:
        buf = np.concatenate([self.buf, x]) if len(x) else self.buf
        limit = len(buf) - HALF  # an output at p needs input up to floor(p) + HALF
        count = max(0, math.ceil((limit - self.pos) / ratio))
        p = self.pos + np.arange(count) * ratio
        p = p[p < limit]
        count = len(p)
        i = np.floor(p).astype(np.int64)
        ph = (p - i) * PHASES
        p0 = ph.astype(np.int64)
        w = (ph - p0)[:, None]
        coef = _TABLE[p0] * (1.0 - w) + _TABLE[p0 + 1] * w
        taps = buf[i[:, None] + _TAP_OFFSETS[None, :]]  # (count, TAPS, channels)
        y = np.einsum("mk,mkc->mc", coef, taps)
        nxt = self.pos + count * ratio
        drop = math.floor(nxt) - (HALF - 1)
        if drop > 0:
            buf = buf[drop:]
            nxt -= drop
        self.buf, self.pos = buf, nxt
        return y

    def pending(self) -> np.ndarray:
        """Input frames received but not yet played (from the nearest whole position)."""
        return self.buf[min(len(self.buf), round(self.pos)) :]

    @property
    def phase_error(self) -> float:
        return abs(self.pos - round(self.pos))


class LinearInterpolator:
    """Fast 2-tap streaming linear interpolator for low-CPU drift tracking (e.g. DBA rear sub).

    At 96 kHz, error below 100 Hz is < -100 dB while cutting CPU by ~10-15x vs 32-tap sinc.
    """

    def __init__(self, channels: int, history: np.ndarray | None = None) -> None:
        self.channels = channels
        self.restart(history)

    def restart(self, history: np.ndarray | None = None) -> None:
        hist = np.zeros((1, self.channels))
        if history is not None and len(history):
            hist[0] = history[-1]
        self.buf = hist
        self.pos = 1.0

    def run(self, x: np.ndarray, ratio: float) -> np.ndarray:
        buf = np.concatenate([self.buf, x]) if len(x) else self.buf
        limit = len(buf) - 1  # output at p needs buf[i] and buf[i + 1]
        count = max(0, math.ceil((limit - self.pos) / ratio))
        p = self.pos + np.arange(count) * ratio
        p = p[p < limit]
        count = len(p)
        if count:
            i = np.floor(p).astype(np.int64)
            w = (p - i)[:, None]
            y = buf[i] * (1.0 - w) + buf[i + 1] * w
        else:
            y = np.empty((0, self.channels), dtype=np.float64)
        nxt = self.pos + count * ratio
        drop = math.floor(nxt) - 1
        if drop > 0:
            buf = buf[drop:]
            nxt -= drop
        self.buf, self.pos = buf, nxt
        return y

    def pending(self) -> np.ndarray:
        return self.buf[min(len(self.buf), round(self.pos)) :]

    @property
    def phase_error(self) -> float:
        return abs(self.pos - round(self.pos))


class RateMatcher:
    """Keeps a receiver's jitter-buffer level near where it started (see module docstring)."""

    def __init__(
        self,
        rate: int,
        channels: int,
        alsa_fmt: str,
        latency_ms: int,
        *,
        tag: str = "",
        clock: Callable[[], float] = time.monotonic,
        cost_clock: Callable[[], float] = time.perf_counter,
        rng: np.random.Generator | None = None,
        eps_max: float = EPS_MAX,
        linear: bool = False,
    ) -> None:
        if alsa_fmt not in SUPPORTED_FORMATS:
            raise ValueError(f"rate matching does not support {alsa_fmt}")
        self.rate = rate
        self.channels = channels
        self.fmt = alsa_fmt
        self.sample_bytes = {"S16_LE": 2, "S24_3LE": 3, "S32_LE": 4}[alsa_fmt]
        self.frame_bytes = channels * self.sample_bytes
        self.tag = tag
        self._clock = clock
        self._cost_clock = cost_clock
        self._rng = rng if rng is not None else np.random.default_rng()
        self._eps_max = max(1e-6, min(EPS_MAX, float(eps_max)))
        self._linear = bool(linear)
        latency_s = latency_ms / 1000.0
        self.enter_s = min(max(0.25 * latency_s, 0.003), 0.05)
        self.exit_s = self.enter_s / 4.0
        self._interp = LinearInterpolator(channels) if self._linear else SincInterpolator(channels)
        self.tracking = False
        self.eps = 0.0
        self.episodes = 0
        self.tracking_seconds = 0.0
        self.disabled = False  # gave up because correcting was too expensive for this CPU
        self.load = 0.0  # share of real time spent correcting (smoothed), while tracking
        self.peak_load = 0.0
        self._blocks = 0
        self.last_snap = 0.0  # phase error (samples) at the last return to pass-through
        self._tail = b""  # last HALF-1 frames passed through
        self._ref: int | None = None
        self.reset_reference()

    # -- public ----------------------------------------------------------------------------

    @staticmethod
    def supports(alsa_fmt: str) -> bool:
        return alsa_fmt in SUPPORTED_FORMATS

    @property
    def ppm(self) -> float:
        return self.eps * 1e6 if self.tracking else 0.0

    def reset_reference(self) -> None:
        """Take the next level reading as the target (call after a restart or underrun)."""
        self._ref = None
        self._ef = 0.0
        self._integral = 0.0
        self._calm = 0.0
        self._exit_wait = None
        self._last_t = None

    def process(self, data: bytes, buffered_frames: int) -> bytes:
        """``data``: the next whole-frame block; ``buffered_frames``: jitter-buffer level just
        before it was taken. Returns the block to play (a different length while correcting)."""
        if self.disabled:
            return data
        now = self._clock()
        if self._ref is None:
            self._ref = buffered_frames
            self._last_t = now
        dt = min(max(now - (self._last_t if self._last_t is not None else now), 0.0), 0.5)
        self._last_t = now
        err = (buffered_frames - self._ref) / self.rate
        self._ef += (err - self._ef) * min(1.0, dt / LEVEL_TAU_S)

        if not self.tracking:
            if abs(self._ef) > self.enter_s:
                self._start_tracking(data)
            else:
                self._remember(data)
                return data
        t0 = self._cost_clock()
        out = self._track(data, dt, now)
        self._account(self._cost_clock() - t0, len(data) // self.frame_bytes)
        if self.disabled:  # _account switched correction off: also hand back the frames still held
            return out + self.flush()
        return out

    def _account(self, spent: float, frames: int) -> None:
        if frames <= 0:
            return
        block_s = frames / self.rate
        a = min(1.0, block_s / LOAD_TAU_S)
        self.load += (spent / block_s - self.load) * a
        self.peak_load = max(self.peak_load, self.load)
        self._blocks += 1
        if self._blocks >= LOAD_MIN_BLOCKS and self.load > MAX_LOAD:
            self.disabled = True
            logger.warning(
                "[%s] rate matching switched off for this stream: it needs %.0f%% of real time "
                "on this CPU (limit %.0f%%)",
                self.tag,
                self.load * 100,
                MAX_LOAD * 100,
            )

    def stats(self) -> str:
        return (
            f"{self.episodes} correction episode(s), {self.tracking_seconds:.0f} s correcting, "
            f"peak load {self.peak_load * 100:.0f}%"
        )

    def flush(self) -> bytes:
        """Leave correction mode now; returns the frames still held (whole samples, exact)."""
        if not self.tracking:
            return b""
        pending = self._interp.pending()
        self.last_snap = self._interp.phase_error
        self.tracking = False
        self._exit_wait = None
        out = self._encode(pending, dither=False)
        self._tail = self._encode(self._interp.buf[-(HALF - 1) :], dither=False)
        logger.info("[%s] rate matching off (snap %.2f sample)", self.tag, self.last_snap)
        return out

    # -- internals -------------------------------------------------------------------------

    def _start_tracking(self, data: bytes) -> None:
        self.tracking = True
        self.episodes += 1
        self._integral = 0.0
        self._calm = 0.0
        self._exit_wait = None
        self._interp.restart(self._decode(self._tail) if self._tail else None)
        logger.info(
            "[%s] rate matching on: buffer %+.1f ms from its starting level",
            self.tag,
            self._ef * 1000,
        )

    def _track(self, data: bytes, dt: float, now: float) -> bytes:
        ef = self._ef
        self.tracking_seconds += dt
        if abs(ef) < self.exit_s:
            self._calm += dt
        else:
            self._calm = 0.0
            self._exit_wait = None
        if self._calm >= EXIT_HOLD_S:
            if self._exit_wait is None:
                self._exit_wait = now
            if self._interp.phase_error <= SNAP_MAX or now - self._exit_wait >= SNAP_TIMEOUT_S:
                head = self.flush()
                self._remember(data)
                return head + data
        raw = KP * ef + self._integral
        if abs(raw) < self._eps_max:  # integrate only while not saturated (no wind-up)
            self._integral += KI * ef * dt
        self.eps = max(-self._eps_max, min(self._eps_max, KP * ef + self._integral))
        y = self._interp.run(self._decode(data), 1.0 + self.eps)
        return self._encode(y, dither=True)

    def _remember(self, data: bytes) -> None:
        keep = (HALF - 1) * self.frame_bytes
        self._tail = (self._tail + data)[-keep:]

    def _decode(self, data: bytes) -> np.ndarray:
        n = len(data) // self.frame_bytes * self.frame_bytes
        data = data[:n]
        if self.fmt == "S16_LE":
            a = np.frombuffer(data, dtype="<i2").astype(np.float64)
        elif self.fmt == "S32_LE":
            a = np.frombuffer(data, dtype="<i4").astype(np.float64)
        else:
            u = np.frombuffer(data, dtype=np.uint8).reshape(-1, 3).astype(np.int64)
            v = u[:, 0] | (u[:, 1] << 8) | (u[:, 2] << 16)
            a = np.where(v >= 1 << 23, v - (1 << 24), v).astype(np.float64)
        return a.reshape(-1, self.channels)

    def _encode(self, y: np.ndarray, dither: bool) -> bytes:
        if not len(y):
            return b""
        if self.fmt == "S16_LE":
            if dither:  # TPDF, +/-1 LSB, so the re-quantisation error is not signal correlated
                y = y + self._rng.random(y.shape) - self._rng.random(y.shape)
            return np.clip(np.rint(y), -32768, 32767).astype("<i2").tobytes()
        if self.fmt == "S32_LE":
            return np.clip(np.rint(y), -(2**31), 2**31 - 1).astype("<i4").tobytes()
        v = np.clip(np.rint(y), -(1 << 23), (1 << 23) - 1).astype(np.int64).reshape(-1)
        out = np.empty(v.size * 3, dtype=np.uint8)
        out[0::3] = v & 0xFF
        out[1::3] = (v >> 8) & 0xFF
        out[2::3] = (v >> 16) & 0xFF
        return out.tobytes()
