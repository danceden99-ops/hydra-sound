"""Base interface for modular streaming renderer adapters."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.config import HydraConfig
from app.system.diagnostics import XRUNS, is_xrun_line, note_player_drain

logger = logging.getLogger(__name__)

_REPEAT_NOISE_RE = re.compile(r"\d+")

# Some renderers print whole queues or payloads as one line (Qobuz's 160-track queue is
# several KB). One such line would push real diagnostics out of the rolling Hydra log.
MAX_LOG_LINE = 600


def truncate_log_line(line: str, limit: int = MAX_LOG_LINE) -> str:
    """Cap an over-long renderer line, saying how much was dropped."""
    if len(line) <= limit:
        return line
    return f"{line[:limit]} ... [+{len(line) - limit} chars truncated]"


# A child's own "this is only information" mark: "2026-12-28 09:41:08.217 INFO  ..." or "level=info".
_CHILD_INFO_RE = re.compile(
    r"^\d{4}-\d\d-\d\d[ T][\d:.]+(?:Z|[+-]\d\d:?\d\d)?\s+(?:TRACE|DEBUG|INFO)\s|\blevel=(?:trace|debug|info)\b"
)
# Harmless Rust mdns_sd shutdown race when stopping pibuz (Qobuz Connect).
_BENIGN_CHILD_RE = re.compile(
    r"mdns_sd::service_daemon\s+(?:exit|unregister):.*sending on a closed channel"
)


def child_log_level(line: str) -> int:
    """The level a renderer's output line is logged at: WARNING unless the line says it is less."""
    if _CHILD_INFO_RE.search(line) or _BENIGN_CHILD_RE.search(line):
        return logging.INFO
    return logging.WARNING


@dataclass
class RendererMetadata:
    id: str
    display_name: str
    binary_name: str
    github_repo: str
    update_script: str
    quality_note: str
    builtin: bool = False  # implemented inside Hydra: nothing to install or update


class RendererAdapter(ABC):
    """Abstract base class so each streaming protocol can be updated independently."""

    meta: RendererMetadata

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._repeat_key = ""
        self._repeat_level = logging.WARNING
        self._repeat_start = 0.0
        self._repeat_count = 0
        self._failure_times: list[float] = []
        self.connection_status: str = "stopped"  # stopped | advertising | connected | error
        self.connection_detail: str = "Not running"
        self._stopping: bool = False
        self._last_cfg: HydraConfig | None = None
        self._last_alsa_device: str = "hw:0,0"
        self._draining_until: float = 0.0

    @abstractmethod
    def is_enabled(self, cfg: HydraConfig) -> bool:
        """Return whether this renderer is enabled in config."""

    @abstractmethod
    def build_command(self, cfg: HydraConfig, alsa_device: str) -> list[str]:
        """Build the CLI command to launch this renderer targeting `alsa_device`."""

    def start(self, cfg: HydraConfig, alsa_device: str) -> bool:
        self.stop()
        self._stopping = False
        self._last_cfg = cfg
        self._last_alsa_device = alsa_device
        if not self.is_enabled(cfg):
            self.connection_status = "disabled"
            self.connection_detail = "Disabled"
            return False
        cmd = self.build_command(cfg, alsa_device)
        env = os.environ.copy()
        env.setdefault("HOME", "/root")
        env.setdefault("XDG_CONFIG_HOME", "/etc/hydrasound")
        env.update(self.extra_env(cfg))
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                env=env,
            )
            self.connection_status = "advertising"
            self.connection_detail = "Discoverable on LAN"
            threading.Thread(
                target=self._drain_stderr,
                args=(self._proc,),
                daemon=True,
            ).start()
            logger.info("Started renderer %s on %s", self.meta.id, alsa_device)
            return True
        except FileNotFoundError:
            self.connection_status = "not_installed"
            self.connection_detail = f"{self.meta.binary_name} not installed"
            logger.warning(
                "Binary '%s' not installed for %s; running in standby/mock mode.",
                self.meta.binary_name,
                self.meta.id,
            )
            return False

    def _drain_stderr(self, proc: subprocess.Popen) -> None:
        stream = proc.stdout or proc.stderr
        if not stream:
            return
        try:
            for line in stream:
                clean = line.strip()
                if clean:
                    low = clean.lower()
                    if "end of stream reached" in low or "draining pcm" in low:
                        self._draining_until = time.monotonic() + 2.0
                        note_player_drain()
                    elif (
                        "opening device:" in low
                        or "streaming playback started" in low
                        or "first source queued" in low
                    ):
                        self._draining_until = 0.0

                    if is_xrun_line(clean):
                        if time.monotonic() <= self._draining_until:
                            logger.info(
                                "[%s] Benign end-of-track drain XRUN (not counted): %s",
                                self.meta.id,
                                clean,
                            )
                            continue
                        XRUNS.record(self.meta.id)
                    else:
                        self._update_connection_state(clean)
                    if self._is_output_failure(clean):
                        self._note_output_failure(proc)
                    if self._should_log_line(clean) and self._allow_repeat(clean):
                        logger.log(child_log_level(clean), "[%s] %s", self.meta.id, truncate_log_line(clean))
        except Exception:
            pass
        if not self._stopping and self._proc is proc and self._last_cfg is not None:
            code = proc.poll()
            logger.warning("[%s] exited (code=%s); restarting in 2s.", self.meta.id, code)
            time.sleep(2.0)
            if not self._stopping and self._proc is proc and self._last_cfg is not None:
                self.start(self._last_cfg, self._last_alsa_device)

    def _should_log_line(self, line: str) -> bool:
        """Return False to suppress noisy INFO-level trace lines from renderer output."""
        return True

    # ------------------------------------------------------------------
    # Error-flood protection
    # ------------------------------------------------------------------

    # A renderer whose output device vanished can print the same error thousands of
    # times a second. Log the first few, summarise the rest, and restart the renderer
    # if the failures keep coming so it can reopen the device.
    REPEAT_FREE = 3
    REPEAT_WINDOW_S = 5.0
    FAILURE_BURST = 20
    FAILURE_WINDOW_S = 5.0

    def _is_output_failure(self, line: str) -> bool:
        """Return True for a line that means the renderer's audio output is broken."""
        return False

    def _allow_repeat(self, line: str) -> bool:
        """Return False once the same message has been logged too often too fast."""
        now = time.monotonic()
        key = _REPEAT_NOISE_RE.sub("#", line)[:160]
        if key != self._repeat_key or now - self._repeat_start > self.REPEAT_WINDOW_S:
            self._flush_repeats()
            self._repeat_key = key
            self._repeat_level = child_log_level(line)
            self._repeat_start = now
            self._repeat_count = 0
        self._repeat_count += 1
        return self._repeat_count <= self.REPEAT_FREE

    def _flush_repeats(self) -> None:
        extra = self._repeat_count - self.REPEAT_FREE
        if extra > 0:
            logger.log(
                self._repeat_level, "[%s] last message repeated %d more times (suppressed).", self.meta.id, extra
            )
        self._repeat_count = 0

    def _note_output_failure(self, proc: subprocess.Popen) -> None:
        now = time.monotonic()
        self._failure_times = [t for t in self._failure_times if now - t <= self.FAILURE_WINDOW_S]
        self._failure_times.append(now)
        if len(self._failure_times) < self.FAILURE_BURST or self._proc is not proc:
            return
        self._failure_times.clear()
        self._flush_repeats()
        logger.error(
            "[%s] audio output keeps failing; restarting the renderer to reopen it.", self.meta.id
        )
        try:
            proc.terminate()
        except Exception:
            pass

    def extra_env(self, cfg: HydraConfig) -> dict[str, str]:
        """Extra environment variables for this renderer's process."""
        return {}

    def _update_connection_state(self, line: str) -> None:
        """Infer live login/pairing/error state from renderer output."""
        low = line.lower()
        if "authenticated as" in low or "lifecycle -> connected" in low or "taking over" in low:
            self.connection_status = "connected"
            self.connection_detail = "Connected & authenticated"
        elif "serving /streamcore" in low or "ready for rendering" in low:
            if self.connection_status != "connected":
                self.connection_status = "advertising"
                self.connection_detail = "Discoverable on LAN"
        elif (
            " ERROR " in line
            or "ERROR:" in line
            or "panicked at" in low
            or "fatal" in low
        ) and "mdns_sd::service_daemon" not in low:
            self.connection_status = "error"
            self.connection_detail = line[:120]

    def stop(self) -> None:
        self._stopping = True
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None
        self.connection_status = "stopped"
        self.connection_detail = "Stopped"

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def set_client_volume(self, volume_percent: int, muted: bool) -> None:
        """Push volume update back to the active streaming client if supported."""
        return

    async def check_upstream(self, installed: str | None) -> tuple[str, bool] | None:
        """Latest upstream version and whether it is newer than ``installed``.

        Override for projects that publish no GitHub Releases (the default lookup would
        report "Unknown"). Return None to use the standard GitHub-release comparison.
        """
        return None

    def get_installed_version(self) -> str | None:
        try:
            res = subprocess.run(
                [self.meta.binary_name, "--version"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            output = (res.stdout or res.stderr).strip()
            return output.splitlines()[0] if output else None
        except Exception:
            return None
