"""Detect digital silence in a PCM stream and log it.

Used on both ends of the DBA AES67 link:
- Master (AES67 sender): what it records from the loopback before encoding. If that is
  silence while a source plays, nothing is feeding the sender, so the rear sub gets nothing.
- Slave (network receivers): what arrives in the packets. Packets that keep arriving but
  carry only silence mean the sender is transmitting zeros.

The check is cheap: one block is measured at most every ``measure_every_s`` (the rest are
skipped), and the logs only change when the state changes.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable

import numpy as np

logger = logging.getLogger(__name__)

# While the silence lasts, the error is repeated this often (the log keeps only its last
# 500 lines, so a single line could scroll out before anyone saves the log).
REPEAT_S = 300.0
# Anything quieter than a 16-bit LSB counts as silence. TPDF dither on a 24-bit link
# (about -138 dBFS) stays well below it.
SILENCE_DBFS = -96.0
_FULL_SCALE = {1: 128.0, 2: 32768.0, 3: 8388608.0, 4: 2147483648.0}


def peak_dbfs(pcm: bytes, sample_bytes: int) -> float:
    """Peak level of little-endian signed PCM, in dBFS (-inf for all zeros)."""
    n = len(pcm) - len(pcm) % sample_bytes
    if n <= 0:
        return -math.inf
    if sample_bytes == 1:
        a = np.frombuffer(pcm, dtype=np.int8, count=n)
    elif sample_bytes == 2:
        a = np.frombuffer(pcm, dtype="<i2", count=n // 2)
    elif sample_bytes == 4:
        a = np.frombuffer(pcm, dtype="<i4", count=n // 4)
    elif sample_bytes == 3:
        b = np.frombuffer(pcm, dtype=np.uint8, count=n).reshape(-1, 3).astype(np.int32)
        a = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        a = np.where(a >= 1 << 23, a - (1 << 24), a)
    else:
        raise ValueError(f"unsupported sample size {sample_bytes}")
    peak = int(np.max(np.abs(a.astype(np.int64)))) if a.size else 0
    if peak == 0:
        return -math.inf
    return 20.0 * math.log10(peak / _FULL_SCALE[sample_bytes])


class SignalMonitor:
    """Tracks whether a stream carries audio and logs silence that should not be there.

    ``expect_audio`` returns a short description of why audio is expected (e.g. the
    playing source), or "" when silence is normal; the warning is only logged when it
    returns something. Only silence since audio became expected counts, not the idle time before
    a track starts. ``hint`` is appended to the warning to name the likely cause.
    """

    def __init__(
        self,
        label: str,
        *,
        warn_after_s: float,
        expect_audio: Callable[[], str] | None = None,
        hint: str = "",
        measure_every_s: float = 0.1,
        clock: Callable[[], float] = time.monotonic,
        log: logging.Logger = logger,
    ) -> None:
        self.label = label
        self.warn_after_s = warn_after_s
        self.expect_audio = expect_audio or (lambda: "receiving packets")
        self.hint = hint
        self.measure_every_s = measure_every_s
        self._clock = clock
        self._log = log
        self._lock = threading.Lock()
        self._next_measure = 0.0
        self._silent_since: float | None = None
        self._missing_since: float | None = None  # silent although audio is expected
        self._warned = False
        self._next_repeat = 0.0
        self._ever_signal = False
        self.peak_dbfs = -math.inf  # latest measured block
        self.window_peak_dbfs = -math.inf  # loudest since the last status read

    def feed(self, pcm: bytes, sample_bytes: int) -> None:
        now = self._clock()
        if now < self._next_measure:
            return
        self._next_measure = now + self.measure_every_s
        try:
            level = peak_dbfs(pcm, sample_bytes)
        except ValueError:
            return
        with self._lock:
            self.peak_dbfs = level
            self.window_peak_dbfs = max(self.window_peak_dbfs, level)
            if level > SILENCE_DBFS:
                if self._warned:
                    self._log.info(
                        "%s: audio present again (peak %.1f dBFS) after %.0f s of silence.",
                        self.label,
                        level,
                        now - (self._missing_since or self._silent_since or now),
                    )
                elif not self._ever_signal:
                    self._log.info("%s: audio present (peak %.1f dBFS).", self.label, level)
                self._ever_signal = True
                self._silent_since = None
                self._missing_since = None
                self._warned = False
                return
            if self._silent_since is None:
                self._silent_since = now
            why = self.expect_audio()
            if not why:
                self._missing_since = None
                return
            if self._missing_since is None:
                self._missing_since = now
            due = not self._warned or now >= self._next_repeat
            if due and now - self._missing_since >= self.warn_after_s:
                self._warned = True
                self._next_repeat = now + REPEAT_S
                self._log.error(
                    "%s: only digital silence for %.0f s while %s.%s",
                    self.label,
                    now - self._missing_since,
                    why,
                    f" {self.hint}" if self.hint else "",
                )

    def reset(self) -> None:
        with self._lock:
            self._silent_since = None
            self._missing_since = None
            self._warned = False
            self._ever_signal = False
            self.peak_dbfs = -math.inf
            self.window_peak_dbfs = -math.inf
            self._next_measure = 0.0

    def status(self) -> dict:
        with self._lock:
            silent_for = 0.0 if self._silent_since is None else self._clock() - self._silent_since
            peak = self.window_peak_dbfs
            self.window_peak_dbfs = self.peak_dbfs
        return {
            "peak_dbfs": None if math.isinf(peak) else round(peak, 1),
            "silent": self._silent_since is not None,
            "silent_for_s": round(silent_for, 1),
        }
