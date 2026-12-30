"""Network time on a box: on, except where PTP sets the system clock (a rear or sub box).

A Pi without a battery clock that has no network time falls further behind with every restart, and then
cannot update itself. So this follows the box's PTP role by itself; there is nothing to switch.
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from pathlib import Path

logger = logging.getLogger(__name__)

SERVICES = ("systemd-timesyncd", "chrony")  # a box has one of the two
WARN_AFTER_S = 300.0  # after a boot the first sync takes a while
_CHECK_EVERY_S = 60.0

_checked_at: float | None = None
_unsynced_since: float | None = None


def _managed() -> bool:
    """Only an installed box: Hydra runs as root under systemd."""
    return Path("/run/systemd/system").is_dir() and os.geteuid() == 0


def _systemctl(*args: str) -> bool:
    try:
        return subprocess.run(["systemctl", *args], capture_output=True, timeout=10, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("systemctl %s failed: %s", " ".join(args), exc)
        return False


def follow(ptp_sets_clock: bool) -> None:
    """Switch network time off while PTP sets this box's clock, on otherwise.

    The mask is ``--runtime``, so a reboot removes it. Unmasking also removes the lasting mask that
    the PTP tuning of v9.2.2 and earlier left behind.
    """
    if not _managed():
        return
    if ptp_sets_clock:
        for service in SERVICES:
            _systemctl("mask", "--runtime", "--now", service)
        logger.info("[time] network time off: PTP sets this box's clock")
        return
    started = False
    for service in SERVICES:
        _systemctl("unmask", service)
        _systemctl("unmask", "--runtime", service)
        started = _systemctl("start", "--no-block", service) or started
    if started:
        logger.info("[time] network time on")
    else:
        logger.warning("[time] could not start network time (systemd-timesyncd or chrony)")


def unsynced() -> bool:
    """True when the system clock has not been synced for a while. Asks the system once a minute."""
    global _checked_at, _unsynced_since
    if not _managed():
        return False
    now = time.monotonic()
    if _checked_at is None or now - _checked_at >= _CHECK_EVERY_S:
        _checked_at = now
        try:
            out = subprocess.run(
                ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                capture_output=True, text=True, timeout=5, check=False,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            out = ""
        if out != "no":
            _unsynced_since = None
        elif _unsynced_since is None:
            _unsynced_since = now
    return _unsynced_since is not None and now - _unsynced_since >= WARN_AFTER_S
