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


EEE_SERVICE_PATH = Path("/etc/systemd/system/hydrasound-disable-eee.service")
CPU_GOVERNOR_SERVICE_PATH = Path("/etc/systemd/system/hydrasound-cpu-governor.service")
RT_LIMITS_PATH = Path("/etc/security/limits.d/99-hydrasound-audio.conf")
SYSCTL_AUDIO_PATH = Path("/etc/sysctl.d/99-hydrasound-audio.conf")
HYDRA_RT_OVERRIDE_PATH = Path("/etc/systemd/system/hydrasound.service.d/90-ptp-rt.conf")

RT_LIMITS_CONTENT = (
    "# Managed by Hydra Sound (PTP / Real-Time Audio Tuning)\n"
    "@audio - rtprio 95\n"
    "@audio - memlock unlimited\n"
)

SYSCTL_AUDIO_CONTENT = (
    "# Managed by Hydra Sound (PTP / Real-Time Audio Tuning)\n"
    "vm.swappiness=10\n"
    "vm.dirty_background_ratio=5\n"
    "vm.dirty_ratio=10\n"
)

HYDRA_RT_OVERRIDE_CONTENT = (
    "# Managed by Hydra Sound (PTP / Real-Time Audio Tuning)\n"
    "[Service]\n"
    "CPUSchedulingPolicy=fifo\n"
    "CPUSchedulingPriority=50\n"
)


def build_eee_service(interface: str = "eth0") -> str:
    return (
        "[Unit]\n"
        "Description=Hydra Sound Disable Energy-Efficient Ethernet (IEEE 802.3az)\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart=/usr/sbin/ethtool --set-eee {interface} eee off\n"
        "RemainAfterExit=yes\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def build_cpu_governor_service() -> str:
    return (
        "[Unit]\n"
        "Description=Hydra Sound Lock CPU Governor to performance\n"
        "After=multi-user.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        "ExecStart=/bin/sh -c 'for g in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do echo performance > \"$g\" 2>/dev/null || true; done'\n"
        "RemainAfterExit=yes\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def wlan_holds_default_route() -> bool:
    """Return True if wlan0 currently holds the IPv4 default route."""
    try:
        res = subprocess.run(
            ["ip", "route", "show", "default"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return "dev wlan0" in (res.stdout or "")
    except Exception:
        return False


def apply_ptp_os_tuning(
    enabled: bool,
    interface: str = "eth0",
    disable_wifi_bt: bool = False,
) -> dict:
    """Install or remove reversible PTP & real-time audio OS optimizations.

    When not running under systemd (e.g., dev/CI), returns a dry-run report without
    modifying host files.
    """
    changes: list[str] = []
    warnings: list[str] = []
    if not Path("/run/systemd/system").is_dir():
        return {
            "applied": False,
            "simulated": True,
            "enabled": enabled,
            "reboot_required": False,
            "changes": ["Non-systemd environment: OS tuning skipped."],
            "warnings": warnings,
        }

    try:
        if enabled:
            EEE_SERVICE_PATH.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(EEE_SERVICE_PATH, build_eee_service(interface))
            _atomic_write(CPU_GOVERNOR_SERVICE_PATH, build_cpu_governor_service())
            RT_LIMITS_PATH.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(RT_LIMITS_PATH, RT_LIMITS_CONTENT)
            SYSCTL_AUDIO_PATH.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(SYSCTL_AUDIO_PATH, SYSCTL_AUDIO_CONTENT)
            HYDRA_RT_OVERRIDE_PATH.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(HYDRA_RT_OVERRIDE_PATH, HYDRA_RT_OVERRIDE_CONTENT)

            for cmd in (
                ["systemctl", "daemon-reload"],
                ["systemctl", "enable", "--now", "hydrasound-disable-eee.service"],
                ["systemctl", "enable", "--now", "hydrasound-cpu-governor.service"],
                ["sysctl", "-p", str(SYSCTL_AUDIO_PATH)],
                ["systemctl", "mask", "--now", "systemd-timesyncd"],
                ["systemctl", "mask", "--now", "chrony"],
            ):
                subprocess.run(cmd, capture_output=True, timeout=10, check=False)
            changes.extend([
                f"Disabled EEE on {interface}",
                "Enabled performance CPU governor",
                "Configured SCHED_FIFO RT limits and sysctl VM tuning",
                "Masked systemd-timesyncd and chrony to prevent NTP/PTP clock fighting",
            ])
            if disable_wifi_bt:
                if wlan_holds_default_route():
                    warnings.append(
                        "Skipped Wi-Fi disablement because wlan0 holds the active default route."
                    )
                else:
                    warnings.append(
                        "Wi-Fi/BT dtoverlay changes require updating /boot/firmware/config.txt and rebooting."
                    )
        else:
            for unit in ("hydrasound-disable-eee.service", "hydrasound-cpu-governor.service"):
                subprocess.run(
                    ["systemctl", "disable", "--now", unit],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
            for p in (
                EEE_SERVICE_PATH,
                CPU_GOVERNOR_SERVICE_PATH,
                RT_LIMITS_PATH,
                SYSCTL_AUDIO_PATH,
                HYDRA_RT_OVERRIDE_PATH,
            ):
                if p.exists():
                    p.unlink()
            for cmd in (
                ["systemctl", "daemon-reload"],
                ["systemctl", "unmask", "systemd-timesyncd"],
                ["systemctl", "unmask", "chrony"],
                ["systemctl", "start", "systemd-timesyncd"],
            ):
                subprocess.run(cmd, capture_output=True, timeout=10, check=False)
            changes.append("Removed PTP OS tuning units and restored NTP time sync.")
    except OSError as exc:
        logger.warning("PTP OS tuning failed: %s", exc)
        warnings.append(str(exc))
        return {
            "applied": False,
            "simulated": False,
            "enabled": enabled,
            "reboot_required": False,
            "changes": changes,
            "warnings": warnings,
        }

    return {
        "applied": True,
        "simulated": False,
        "enabled": enabled,
        "reboot_required": True,
        "changes": changes,
        "warnings": warnings,
    }
