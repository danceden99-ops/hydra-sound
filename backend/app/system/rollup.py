"""Collapse repeating audio dropouts into one log line with a count."""

from __future__ import annotations

import threading
import time


class EventRollup:
    """``add`` is cheap and safe on the audio thread; ``due`` returns the line to log, if any.

    The first event after a quiet period is reported at once, later ones are summed and
    reported at most once per ``interval_s``.
    """

    def __init__(self, interval_s: float = 10.0) -> None:
        self.interval_s = interval_s
        self._lock = threading.Lock()
        self._pending: dict[str, list[float]] = {}  # kind -> [count, total_ms, longest_ms]
        self._last_emit = float("-inf")

    def add(self, kind: str, ms: float) -> None:
        with self._lock:
            row = self._pending.setdefault(kind, [0, 0.0, 0.0])
            row[0] += 1
            row[1] += ms
            row[2] = max(row[2], ms)

    def due(self, now: float | None = None, force: bool = False) -> str:
        now = time.monotonic() if now is None else now
        with self._lock:
            if not self._pending or (not force and now - self._last_emit < self.interval_s):
                return ""
            parts = [
                f"{int(n)} x {kind} ({total:.0f} ms total, longest {longest:.0f} ms)"
                for kind, (n, total, longest) in self._pending.items()
            ]
            self._pending.clear()
            self._last_emit = now
        return "; ".join(parts)
