"""OS-level settings Hydra Sound manages to reduce SD-card writes during playback."""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

# RAM-backed locations (cleared on reboot).
RUNTIME_DIR = Path("/run/hydrasound")
CAMILLA_LOG_PATH = RUNTIME_DIR / "camilladsp.log"
# /dev/shm is a larger tmpfs than /run (50% vs ~20% of RAM on Debian), so caches go here.
PIBUZ_CACHE_HOME = Path("/dev/shm/hydrasound-cache")
PIBUZ_DISK_CACHE_MB = 256

JOURNALD_DROPIN = Path("/etc/systemd/journald.conf.d/90-hydrasound.conf")
JOURNALD_CONTENT = (
    "# Managed by Hydra Sound (system.volatile_journal). Keeps the journal in RAM so\n"
    "# renderer log output never writes to the SD card during playback.\n"
    "[Journal]\n"
    "Storage=volatile\n"
    "RuntimeMaxUse=64M\n"
)


def ensure_runtime_dirs() -> None:
    for d in (RUNTIME_DIR, PIBUZ_CACHE_HOME):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.debug("Could not create %s: %s", d, exc)


def _atomic_write(path: Path, content: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def apply_journald_policy(volatile: bool) -> None:
    """Install or remove the journald drop-in; restart journald only when it changed."""
    if not Path("/run/systemd/system").is_dir():
        # Not booted with systemd (dev machine, CI, container): leave the host alone.
        return
    try:
        current = JOURNALD_DROPIN.read_text(encoding="utf-8") if JOURNALD_DROPIN.exists() else None
        if volatile:
            if current == JOURNALD_CONTENT:
                return
            JOURNALD_DROPIN.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(JOURNALD_DROPIN, JOURNALD_CONTENT)
            action = "enabled"
        else:
            if current is None:
                return
            JOURNALD_DROPIN.unlink()
            action = "disabled"
    except OSError as exc:
        logger.info("journald policy not applied (%s)", exc)
        return
    try:
        subprocess.run(
            ["systemctl", "restart", "systemd-journald"], capture_output=True, timeout=10,
            check=False,
        )
        logger.info("RAM-only journal %s (%s).", action, JOURNALD_DROPIN)
    except Exception as exc:
        logger.warning("journald restart failed: %s", exc)
