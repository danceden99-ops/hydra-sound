"""Audio health diagnostics: XRUN counting, CamillaDSP load, and Pi throttling flags."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# Matches renderer/alsa_cdsp lines such as "CDSP Plugin ERROR: XRUN OCCURRED!" and
# CamillaDSP's own "PB: Prepare playback after buffer underrun".
XRUN_RE = re.compile(r"\bxrun\b|\bunderrun\b", re.IGNORECASE)


def is_xrun_line(line: str) -> bool:
    return bool(XRUN_RE.search(line))


class XrunCounter:
    """Thread-safe per-source XRUN tally since app start (or last reset)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}
        self._last_at: float | None = None
        self._last_source: str | None = None
        self._since: float = time.time()

    def record(self, source: str, count: int = 1) -> None:
        if count <= 0:
            return
        with self._lock:
            self._counts[source] = self._counts.get(source, 0) + count
            self._last_at = time.time()
            self._last_source = source

    def reset(self) -> None:
        with self._lock:
            self._counts = {}
            self._last_at = None
            self._last_source = None
            self._since = time.time()

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "total": sum(self._counts.values()),
                "by_source": dict(self._counts),
                "last_at": self._last_at,
                "last_source": self._last_source,
                "since": self._since,
            }


XRUNS = XrunCounter()


XRUN_DETAIL_CONTEXT = 4  # CamillaDSP lines shown before the XRUN line
XRUN_DETAIL_MAX = 3  # XRUN lines explained per poll, so a storm cannot flood the log
_LOG_TIME_RE = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+)")
_last_drain_at: datetime | None = None
# An underrun this soon after the player started draining, in a CamillaDSP that had been playing
# for a while, is the old track running out before a sample-rate change: not a dropout.
TRACK_END_WINDOW_S = 1.0
TRACK_END_MIN_RUNNING_S = 5.0


def note_player_drain() -> None:
    """Remember when a player last started draining (end of track)."""
    global _last_drain_at
    # Local wall-clock time without a zone, like CamillaDSP's log lines.
    _last_drain_at = datetime.now(UTC).astimezone().replace(tzinfo=None)


def _is_track_end(started: datetime | None, at: datetime | None) -> bool:
    if not started or not at or not _last_drain_at:
        return False
    since_drain = (at - _last_drain_at).total_seconds()
    running = (at - started).total_seconds()
    return 0 <= since_drain <= TRACK_END_WINDOW_S and running >= TRACK_END_MIN_RUNNING_S


def _log_time(line: str) -> datetime | None:
    found = _LOG_TIME_RE.search(line)
    if not found:
        return None
    try:
        return datetime.fromisoformat(found.group(1))
    except ValueError:
        return None


class CamillaLogWatcher:
    """Incrementally scans the CamillaDSP log file for playback underruns."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._offset: int | None = None
        self._lock = threading.Lock()

    def poll(self) -> None:
        with self._lock:
            try:
                size = self.path.stat().st_size
            except OSError:
                self._offset = 0
                return
            if self._offset is None:
                # First look: skip history from before this app run.
                self._offset = size
                return
            if size < self._offset:
                # File was recreated/truncated (new camilladsp spawn); rescan from start.
                self._offset = 0
            if size == self._offset:
                return
            try:
                with self.path.open("rb") as fh:
                    fh.seek(self._offset)
                    chunk = fh.read(min(size - self._offset, 1_000_000))
                    self._offset += len(chunk)
            except OSError:
                return
            text = chunk.decode("utf-8", errors="replace")
            lines = text.splitlines()
            found = [i for i, ln in enumerate(lines) if is_xrun_line(ln)]
            if not found:
                return
            started = self._started_at()
            counted = []
            for i in found:
                if _is_track_end(started, _log_time(lines[i])):
                    logger.info("End-of-track underrun in CamillaDSP (not counted): %s", lines[i][:300])
                else:
                    counted.append(i)
            XRUNS.record("camilladsp", len(counted))
            if counted:
                self._explain(lines, counted, started)

    def _started_at(self) -> datetime | None:
        """When this CamillaDSP started: the time on the first line of its log."""
        try:
            with self.path.open("rb") as fh:
                head = fh.readline(500).decode("utf-8", errors="replace")
        except OSError:
            return None
        return _log_time(head)

    def _explain(self, lines: list[str], found: list[int], started: datetime | None) -> None:
        """Log what CamillaDSP wrote, and when, so a counted XRUN can be judged later."""
        for i in found[:XRUN_DETAIL_MAX]:
            at = _log_time(lines[i])
            age = f"{(at - started).total_seconds():.2f} s" if at and started else "unknown"
            drain = "none seen"
            if at and _last_drain_at:
                drain = f"{(at - _last_drain_at).total_seconds():+.2f} s"
            logger.warning(
                "XRUN detail: CamillaDSP had been running %s; time from the player's last drain: %s",
                age,
                drain,
            )
            for ln in lines[max(0, i - XRUN_DETAIL_CONTEXT) : i + 1]:
                logger.warning("XRUN detail:   %s", ln[:300])


# --- vcgencmd get_throttled -------------------------------------------------

_THROTTLE_BITS = {
    0: "undervoltage_now",
    1: "freq_capped_now",
    2: "throttled_now",
    3: "soft_temp_limit_now",
    16: "undervoltage_occurred",
    17: "freq_capped_occurred",
    18: "throttled_occurred",
    19: "soft_temp_limit_occurred",
}

_throttle_cache: dict[str, object] = {}
_throttle_cache_at: float = 0.0
_THROTTLE_TTL_S = 5.0


def decode_throttled(value: int) -> dict[str, object]:
    flags = {name: bool(value & (1 << bit)) for bit, name in _THROTTLE_BITS.items()}
    now_bad = any(flags[n] for n in ("undervoltage_now", "freq_capped_now", "throttled_now", "soft_temp_limit_now"))
    past_bad = any(
        flags[n]
        for n in ("undervoltage_occurred", "freq_capped_occurred", "throttled_occurred", "soft_temp_limit_occurred")
    )
    return {
        "available": True,
        "raw": f"0x{value:x}",
        "ok": not now_bad and not past_bad,
        "active_problem": now_bad,
        **flags,
    }


def get_throttled() -> dict[str, object]:
    """Return decoded `vcgencmd get_throttled` flags (cached for a few seconds)."""
    global _throttle_cache, _throttle_cache_at
    now = time.monotonic()
    if _throttle_cache and now - _throttle_cache_at < _THROTTLE_TTL_S:
        return _throttle_cache
    result: dict[str, object] = {"available": False}
    try:
        res = subprocess.run(
            ["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=2,
            check=False,
        )
        m = re.search(r"throttled=(0x[0-9a-fA-F]+)", res.stdout or "")
        if m:
            result = decode_throttled(int(m.group(1), 16))
    except Exception:
        pass
    _throttle_cache = result
    _throttle_cache_at = now
    return result


# --- CamillaDSP runtime stats over WebSocket -----------------------------------


async def get_camilla_runtime(port: int, timeout: float = 0.3) -> dict[str, object]:
    """Query CamillaDSP for state, processing load and clipped samples.

    With alsa_cdsp, CamillaDSP only runs while a stream is open, so "not_running"
    is the normal idle answer.
    """
    try:
        import websockets

        async def _query() -> dict[str, object]:
            out: dict[str, object] = {"state": "unknown"}
            async with websockets.connect(f"ws://127.0.0.1:{port}", open_timeout=timeout) as ws:
                for cmd, key in (
                    ("GetState", "state"),
                    ("GetProcessingLoad", "processing_load"),
                    ("GetCaptureRate", "capture_rate"),
                    ("GetClippedSamples", "clipped_samples"),
                ):
                    await ws.send(json.dumps(cmd))
                    reply = json.loads(await ws.recv())
                    body = reply.get(cmd, {}) if isinstance(reply, dict) else {}
                    if body.get("result") == "Ok":
                        out[key] = body.get("value")
            load = out.get("processing_load")
            if isinstance(load, (int, float)):
                out["processing_load"] = round(float(load), 1)
            return out

        return await asyncio.wait_for(_query(), timeout=timeout * 4)
    except Exception:
        return {"state": "not_running"}
