"""Bounded rolling log file handler for Hydra Sound with SD-card-friendly batching."""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from collections import deque
from pathlib import Path


def default_log_path() -> Path:
    cfg_env = os.environ.get("HYDRA_CONFIG_PATH")
    if cfg_env:
        return Path(cfg_env).parent / "hydrasound.log"
    etc_dir = Path("/etc/hydrasound")
    if etc_dir.exists() and os.access(etc_dir, os.W_OK):
        return etc_dir / "hydrasound.log"
    return Path(__file__).resolve().parents[2] / "data" / "hydrasound.log"


# How much log is kept, by the board's RAM. A 1 GB box (Lite, or a follower) keeps 2000 lines in at most
# 1 MiB of text; a bigger board keeps 10000 lines in at most 4 MiB. The text cap matters because one
# renderer line can be several thousand characters long.
SMALL_BOARD_RAM = 1536 * 1024**2
SMALL_LOG = (2000, 1024**2)
LARGE_LOG = (10000, 4 * 1024**2)


def total_ram_bytes(meminfo: Path = Path("/proc/meminfo")) -> int | None:
    try:
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def log_limits(ram_bytes: int | None) -> tuple[int, int]:
    """(lines, characters) to keep. An unknown amount of RAM counts as a small board."""
    return LARGE_LOG if ram_bytes is not None and ram_bytes > SMALL_BOARD_RAM else SMALL_LOG


def _to_disk(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def system_is_stopping() -> bool:
    """The whole box is going down or rebooting, whoever asked for it (also ``sudo reboot``)."""
    try:
        res = subprocess.run(["systemctl", "is-system-running"], capture_output=True, text=True, timeout=3, check=False)
        return str(res.stdout).strip() == "stopping"
    except Exception:  # asked while Hydra closes: whatever goes wrong here must not disturb that
        return False


class Rolling500FileHandler(logging.Handler):
    """Keeps the last `max_entries` log lines (and at most `max_chars` of text) in memory, always.

    With `persistent` on they are also kept in a file that survives a restart, using batched appends
    and periodic compaction so the SD card is written only a few times a minute. With it off nothing
    is written to disk, except by ``save_for_restart`` when the box reboots or shuts down.
    """

    def __init__(
        self,
        log_path: Path | None = None,
        max_entries: int = 2000,
        persistent: bool = False,
        flush_batch: int = 25,
        flush_interval: float = 2.0,
        compact_slack: int = 500,
        max_chars: int = SMALL_LOG[1],
    ) -> None:
        super().__init__()
        self.log_path = log_path or default_log_path()
        self.max_entries = max_entries
        self.max_chars = max_chars
        self._chars = 0
        self._flush_batch = max(1, flush_batch)
        self._flush_interval = max(0.1, flush_interval)
        self._compact_slack = max(0, compact_slack)
        self._lock = threading.Lock()
        self._persistent = persistent
        self._lines: deque[str] = deque()
        self._pending: list[str] = []
        self._written_lines = 0
        self._last_flush = time.monotonic()
        if self._persistent:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self._load_existing()

    def is_persistent(self) -> bool:
        with self._lock:
            return self._persistent

    def set_persistent(self, persistent: bool) -> None:
        """Switching on writes what is in memory now to the file; switching off stops writing (the file stays)."""
        with self._lock:
            if persistent == self._persistent:
                return
            if not persistent:
                self._flush_locked()
                self._persistent = False
                return
            self._persistent = True
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self._write_locked()

    @property
    def last_run_path(self) -> Path:
        """The log in memory as it was at the last reboot or shutdown from Hydra's own page."""
        return self.log_path.with_name("hydrasound-last-run.log")

    def save_for_restart(self, extra: list[str] | None = None) -> Path | None:
        """Put the log in memory on disk and make sure it is really there: the power may go next. ``extra``:
        lines of other logs in RAM. One file, replaced each time. With ``persistent`` on the normal file is
        brought up to date instead, and None is returned. Raises OSError when it cannot be written."""
        with self._lock:
            persistent, lines = self._persistent, list(self._lines)
            if persistent:
                self._flush_locked()
        if persistent:
            if self.log_path.exists():
                _to_disk(self.log_path)
            return None
        path, new = self.last_run_path, self.last_run_path.with_suffix(".new")
        path.parent.mkdir(parents=True, exist_ok=True)
        new.write_text("".join(f"{line}\n" for line in [*lines, *(extra or [])]), encoding="utf-8")
        _to_disk(new)
        new.replace(path)
        _to_disk(path.parent)
        return path

    def last_run_time(self) -> float | None:
        try:
            return self.last_run_path.stat().st_mtime
        except OSError:
            return None

    def _load_existing(self) -> None:
        if self.log_path.exists():
            try:
                existing = self.log_path.read_text(encoding="utf-8").splitlines()
                self._written_lines = len(existing)
                for line in existing[-self.max_entries :]:
                    self._keep(line)
            except Exception:
                pass

    def _keep(self, line: str) -> None:
        self._lines.append(line)
        self._chars += len(line)
        while len(self._lines) > self.max_entries or (self._chars > self.max_chars and len(self._lines) > 1):
            self._chars -= len(self._lines.popleft())

    def emit(self, record: logging.LogRecord) -> None:
        try:
            with self._lock:
                msg = self.format(record)
                self._keep(msg)
                if not self._persistent:
                    return
                self._pending.append(msg)
                now = time.monotonic()
                if (
                    len(self._pending) >= self._flush_batch
                    or record.levelno >= logging.ERROR
                    or (now - self._last_flush) >= self._flush_interval
                ):
                    self._flush_locked()
        except Exception:
            self.handleError(record)

    def _flush_locked(self) -> None:
        if not self._pending:
            return
        if self._written_lines + len(self._pending) > self.max_entries + self._compact_slack:
            self._write_locked()
        else:
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(self._pending) + "\n")
            self._written_lines += len(self._pending)
            self._pending.clear()
        self._last_flush = time.monotonic()

    def _write_locked(self) -> None:
        content = "\n".join(self._lines) + ("\n" if self._lines else "")
        self.log_path.write_text(content, encoding="utf-8")
        self._pending.clear()
        self._written_lines = len(self._lines)

    def flush(self) -> None:
        with self._lock:
            if self._persistent:
                self._flush_locked()

    def compact(self) -> None:
        """Trim the on-disk log file down to `max_entries`."""
        with self._lock:
            if self._persistent:
                self._pending.clear()
                self._write_locked()

    def close(self) -> None:
        try:
            self.flush()
        finally:
            super().close()

    def get_lines(self) -> list[str]:
        with self._lock:
            return list(self._lines)

    def clear(self) -> None:
        with self._lock:
            self._lines.clear()
            self._chars = 0
            self._pending.clear()
            if self._persistent:
                self._write_locked()
