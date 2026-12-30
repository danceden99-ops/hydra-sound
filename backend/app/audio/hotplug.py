"""USB DAC hotplug monitor using pyudev with stable identity resolution."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from app.audio.alsa import (
    find_device_by_identity,
    get_usb_device_identity,
    invalidate_usb_cache,
    list_audio_devices,
)
from app.config import HydraConfig

logger = logging.getLogger(__name__)

_CARD_NUM_RE = re.compile(r"(?:card|controlC)(\d+)$")
# A DAC that was just switched on is still starting up when Linux announces it.
USB_SETTLE_S = 3.0
PROC_ASOUND = Path("/proc/asound")


def _extract_card_index(device_id: str) -> int | None:
    if not device_id.startswith("hw:"):
        return None
    try:
        return int(device_id.split(":", 1)[1].split(",", 1)[0])
    except (ValueError, IndexError):
        return None


def _extract_dev_index(device_id: str) -> int:
    if not device_id.startswith("hw:"):
        return 0
    try:
        return int(device_id.split(":", 1)[1].split(",", 1)[1])
    except (ValueError, IndexError):
        return 0


class USBHotplugMonitor:
    """Watches Linux udev sound subsystem events for USB DAC unplug/replug."""

    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.usb_disconnected: bool = False

    def start(
        self,
        loop: asyncio.AbstractEventLoop,
        get_cfg: Callable[[], HydraConfig],
        on_disconnect: Callable[[HydraConfig], Awaitable[None]],
        on_reconnect: Callable[[HydraConfig, str], Awaitable[None]],
    ) -> bool:
        """Start background udev monitor thread. Returns False if pyudev/libudev is unavailable."""
        self.stop()
        try:
            import pyudev  # type: ignore

            context = pyudev.Context()
            monitor = pyudev.Monitor.from_netlink(context)
            monitor.filter_by(subsystem="sound")
        except Exception as exc:
            logger.info("USB hotplug monitor unavailable (%s); continuing without udev.", exc)
            return False

        self._stop_event.clear()
        # Switched off while Hydra started: without this, its arrival later would restore nothing.
        out = active_output(get_cfg())
        card = _extract_card_index(out.device_id)
        if card is not None and PROC_ASOUND.is_dir() and not (PROC_ASOUND / f"card{card}").is_dir():
            self.usb_disconnected = True
            logger.warning("Active audio device %s is not there at startup; it will be restored when it appears.", out.device_id)

        def _watch() -> None:
            logger.info("USB DAC hotplug monitor started (pyudev sound subsystem).")
            while not self._stop_event.is_set():
                try:
                    device = monitor.poll(timeout=0.5)
                except Exception as exc:
                    if not self._stop_event.is_set():
                        logger.warning("USB hotplug poll error: %s", exc)
                    break
                if device is None:
                    continue
                action = getattr(device, "action", None)
                sys_name = getattr(device, "sys_name", "") or ""
                m = _CARD_NUM_RE.search(sys_name)
                if not m:
                    continue
                card_idx = int(m.group(1))

                if action == "remove":
                    invalidate_usb_cache()
                    cfg = get_cfg()
                    out = active_output(cfg)
                    active_card = _extract_card_index(out.device_id)
                    if active_card is not None and active_card == card_idx and not self.usb_disconnected:
                        self.usb_disconnected = True
                        logger.warning(
                            "Active audio device %s (card %d) unplugged; muting and stopping renderers.",
                            out.device_id,
                            card_idx,
                        )
                        asyncio.run_coroutine_threadsafe(on_disconnect(cfg), loop)
                elif action == "add":
                    invalidate_usb_cache()
                    # Wait briefly for ALSA /proc/asound and mixer controls to initialize
                    time.sleep(0.5)
                    disable_usb_audio_autosuspend(card_idx)
                    cfg = get_cfg()
                    out = active_output(cfg)
                    pref_dev = _extract_dev_index(out.device_id)
                    matched_id = find_device_by_identity(
                        alsa_card_id=out.alsa_card_id,
                        usb_serial=out.usb_serial,
                        device_name=out.device_name,
                        preferred_dev=pref_dev,
                    )
                    known = out.alsa_card_id or out.usb_serial  # then only that DAC may come back
                    if matched_id is None and not known and _extract_card_index(out.device_id) == card_idx:
                        matched_id = out.device_id

                    if matched_id and (self.usb_disconnected or matched_id != out.device_id):
                        self.usb_disconnected = False
                        logger.info(
                            "USB audio device detected on %s (was %s); restoring pipeline.",
                            matched_id,
                            out.device_id,
                        )
                        if USB_SETTLE_S:
                            logger.info("Giving the DAC %.0f s to finish starting before opening it.", USB_SETTLE_S)
                            if self._stop_event.wait(USB_SETTLE_S):
                                break
                        asyncio.run_coroutine_threadsafe(on_reconnect(cfg, matched_id), loop)

        self._thread = threading.Thread(target=_watch, daemon=True, name="usb-hotplug")
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None


def active_output(cfg: HydraConfig):
    """The settings of the device that plays: the multichannel one while Multichannel is on."""
    return cfg.multichannel if cfg.multichannel.enabled else cfg.audio


def remember_identity(dev) -> bool:
    """Store which box ``dev`` is (card name, USB serial). True when something changed."""
    changed = False
    card_idx = _extract_card_index(dev.device_id)
    if card_idx is not None:
        card_id, serial = get_usb_device_identity(card_idx)
        # Both together: keeping one DAC's serial beside another's card name would send the
        # output back to the old DAC at the next start.
        if card_id and (card_id, serial) != (dev.alsa_card_id, dev.usb_serial):
            dev.alsa_card_id, dev.usb_serial = card_id, serial
            changed = True
    return changed


def forget_identity(dev) -> None:
    """Drop what is stored about the old box before another one is chosen."""
    dev.alsa_card_id = ""
    dev.usb_serial = ""


def describe_output(dev) -> str:
    """One output for the log: name, card number and what it is recognised by."""
    return (
        f"{dev.device_name or 'unnamed'} ({dev.device_id}, card id {dev.alsa_card_id or 'none'}, "
        f"serial {dev.usb_serial or 'none'})"
    )


def reconcile_audio_device_identity(cfg: HydraConfig) -> bool:
    """Resolve the output device ids via stable card_id/serial if card numbers shifted.

    Returns True if ``cfg`` was updated.
    """
    changed = False
    for dev in (cfg.audio, *([cfg.multichannel] if cfg.multichannel.enabled else [])):
        if dev.usb_serial or dev.alsa_card_id:
            resolved = find_device_by_identity(
                alsa_card_id=dev.alsa_card_id,
                usb_serial=dev.usb_serial,
                device_name=dev.device_name,
                preferred_dev=_extract_dev_index(dev.device_id),
            )
            if resolved and resolved != dev.device_id:
                logger.info(
                    "Reconciled shifted audio device %s: %s -> %s (card_id=%s, serial=%s)",
                    dev.device_name,
                    dev.device_id,
                    resolved,
                    dev.alsa_card_id,
                    dev.usb_serial,
                )
                dev.device_id = resolved
                changed = True
            if not resolved:
                now = next((d.name for d in list_audio_devices() if d.id == dev.device_id), "")
                logger.warning(
                    "Chosen output is not there: %s. %s",
                    describe_output(dev),
                    f"Its card number now belongs to {now}." if now else "Nothing has its card number.",
                )
                continue  # switched off: whatever has its card number now is not this DAC
            name = next((d.name for d in list_audio_devices() if d.id == resolved), "")
            if name and name != dev.device_name:
                dev.device_name = name
                changed = True
        changed = remember_identity(dev) or changed
    logger.info("Output in use: %s", describe_output(active_output(cfg)))
    return changed


def disable_usb_audio_autosuspend(
    card_idx: int | None = None,
    *,
    sys_sound_dir: Path = Path("/sys/class/sound"),
    usbcore_autosuspend_path: Path = Path("/sys/module/usbcore/parameters/autosuspend"),
) -> list[str]:
    """Disable Linux USB autosuspend for USB audio devices and their parent hubs.

    Writes ``on`` to ``power/control`` along the USB sysfs parent chain and sets
    ``usbcore.autosuspend=-1`` when writable so DACs like the SMSL DO100 do not
    sleep or re-enumerate while idle.
    """
    updated: list[str] = []
    try:
        if usbcore_autosuspend_path.is_file():
            cur = usbcore_autosuspend_path.read_text(encoding="utf-8").strip()
            if cur != "-1":
                usbcore_autosuspend_path.write_text("-1\n", encoding="utf-8")
                updated.append(str(usbcore_autosuspend_path))
    except OSError:
        pass

    if not sys_sound_dir.is_dir():
        return updated

    cards = (
        [sys_sound_dir / f"card{card_idx}"]
        if card_idx is not None
        else sorted(sys_sound_dir.glob("card[0-9]*"))
    )
    seen_dirs: set[Path] = set()
    for card_dir in cards:
        dev_link = card_dir / "device"
        if not dev_link.exists():
            continue
        try:
            cur_dir = dev_link.resolve()
        except OSError:
            continue
        # Walk up USB sysfs ancestors (interface -> USB device -> hub -> root)
        for _ in range(8):
            if cur_dir in seen_dirs:
                break
            seen_dirs.add(cur_dir)
            if cur_dir.name == "usb" or cur_dir == cur_dir.parent:
                break
            power_ctrl = cur_dir / "power" / "control"
            if power_ctrl.is_file() and "usb" in str(cur_dir):
                try:
                    if power_ctrl.read_text(encoding="utf-8").strip() != "on":
                        power_ctrl.write_text("on\n", encoding="utf-8")
                        updated.append(str(power_ctrl))
                except OSError:
                    pass
            cur_dir = cur_dir.parent

    if updated:
        logger.info("Disabled USB autosuspend on %d sysfs path(s): %s", len(updated), ", ".join(updated[:4]))
    return updated
