"""Bluetooth A2DP Sink adapter powered by BlueZ and bluez-alsa (bluealsa-aplay)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import subprocess
import threading
import time
import urllib.request

import httpx

from app.audio.alsa import format_named_alsa_device, plug_wrap_device
from app.config import HydraConfig
from app.renderers.base import RendererAdapter, RendererMetadata

logger = logging.getLogger(__name__)

EVENT_URL = "http://127.0.0.1:8000/api/internal/event"

_CODEC_LINE_RE = re.compile(r"(?:Selected\s+)?Codec:\s*([A-Za-z0-9_-]+)", re.IGNORECASE)
_RATE_LINE_RE = re.compile(r"Sampling:\s*(\d+)\s*Hz", re.IGNORECASE)
_FORMAT_LINE_RE = re.compile(r"Format:\s*([A-Za-z0-9_]+)", re.IGNORECASE)
_RUNNING_LINE_RE = re.compile(r"Running:\s*(true|false)", re.IGNORECASE)
_MAC_RE = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")
_DEV_MAC_RE = re.compile(r"dev_([0-9A-Fa-f]{2}(?:_[0-9A-Fa-f]{2}){5})")
_V4_TAG_RE = re.compile(r"^v?(4(?:\.\d+)*)$")


def _post_bt_event(payload: dict) -> None:
    try:
        req = urllib.request.Request(
            EVENT_URL,
            data=json.dumps({"source": "bluetooth", **payload}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2):
            pass
    except Exception:
        pass


def parse_bluealsa_pcm_list(output: str) -> dict | None:
    """Parse ``bluealsa-cli list`` / ``status`` output for an active A2DP sink PCM.

    Returns ``{"mac": ..., "codec": ..., "rate": ..., "bit_depth": ...}`` or None.
    """
    if not output or not output.strip():
        return None
    blocks = re.split(r"\n\s*\n", output.strip())
    for block in blocks:
        if "a2dp" not in block.lower() and "sink" not in block.lower():
            continue
        mac_m = _MAC_RE.search(block)
        dev_mac_m = _DEV_MAC_RE.search(block) if not mac_m else None
        mac = (
            mac_m.group(1).upper()
            if mac_m
            else (dev_mac_m.group(1).replace("_", ":").upper() if dev_mac_m else "")
        )
        codec_m = _CODEC_LINE_RE.search(block)
        rate_m = _RATE_LINE_RE.search(block)
        fmt_m = _FORMAT_LINE_RE.search(block)
        running_m = _RUNNING_LINE_RE.search(block)
        codec = codec_m.group(1) if codec_m else "SBC"
        rate = int(rate_m.group(1)) if rate_m else 44100
        fmt = (fmt_m.group(1) if fmt_m else "").upper()
        bit_depth = 24 if ("24" in fmt or "aptx-hd" in codec.lower() or "aptx_hd" in codec.lower()) else 16
        running = running_m.group(1).lower() != "false" if running_m else True
        return {
            "mac": mac,
            "codec": codec,
            "rate": rate,
            "bit_depth": bit_depth,
            "running": running,
        }
    return None


class BluetoothRenderer(RendererAdapter):
    meta = RendererMetadata(
        id="bluetooth",
        display_name="Bluetooth (A2DP)",
        binary_name="bluealsa-aplay",
        github_repo="Arkq/bluez-alsa",
        update_script="scripts/modules/update_bluealsa.sh",
        quality_note=(
            "Local Bluetooth A2DP sink via BlueZ + bluez-alsa (SBC, SBC-XQ, aptX, aptX HD, AAC). "
            "Uses Dynamic Bypass when DSP is off."
        ),
    )

    def __init__(self) -> None:
        super().__init__()
        self.active_codec: str = ""
        self.connected_device_mac: str = ""
        self.connected_device_name: str = ""
        self.sample_rate: int | None = None
        self.bit_depth: int | None = None
        self.pairing_active: bool = False
        self._pairing_task: asyncio.Task | None = None
        self._mon_stop = threading.Event()
        self._mon_thread: threading.Thread | None = None
        self._streaming: bool = False

    def is_enabled(self, cfg: HydraConfig) -> bool:
        return cfg.renderers.bluetooth.enabled

    def get_installed_version(self) -> str | None:
        for cmd in (["bluealsa", "--version"], ["bluealsa-aplay", "--version"]):
            try:
                res = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=2, check=False
                )
                out = (res.stdout or res.stderr).strip()
                if out:
                    return out.splitlines()[0]
            except Exception:
                continue
        return None

    async def check_upstream(self, installed: str | None) -> tuple[str, bool] | None:
        """Track only bluez-alsa 4.x tags; 5.x changed daemon/CLI names (bluealsad/bluealsactl)."""
        latest: str | None = None
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(
                    "https://api.github.com/repos/Arkq/bluez-alsa/tags",
                    params={"per_page": 50},
                    headers={"Accept": "application/vnd.github+json"},
                )
                if resp.status_code == 200:
                    candidates: list[tuple[tuple[int, ...], str]] = []
                    for item in resp.json():
                        name = str(item.get("name") or "").strip()
                        match = _V4_TAG_RE.match(name)
                        if match:
                            ver = tuple(int(x) for x in match.group(1).split("."))
                            candidates.append((ver, name))
                    if candidates:
                        latest = max(candidates, key=lambda pair: pair[0])[1]
        except Exception as exc:
            logger.debug("bluez-alsa upstream check failed: %s", exc)
        if not latest:
            return "Unknown", False
        return latest, (not installed or latest.lstrip("v") not in installed)

    def build_command(self, cfg: HydraConfig, alsa_device: str) -> list[str]:
        target = alsa_device
        if target != "camilladsp" and "loopback" not in target.lower():
            is_hdmi = "hdmi" in cfg.audio.device_name.lower()
            target = format_named_alsa_device(target, is_hdmi=is_hdmi)
            target = plug_wrap_device(target)
        return [
            "bluealsa-aplay",
            f"--pcm={target}",
            "--pcm-buffer-time=200000",
            "--pcm-period-time=25000",
            "--volume=software",
            "-v",
        ]

    def start(self, cfg: HydraConfig, alsa_device: str) -> bool:
        if cfg.renderers.bluetooth.enabled and shutil.which("systemctl"):
            try:
                active = subprocess.run(
                    ["systemctl", "is-active", "--quiet", "bluealsa.service"],
                    capture_output=True,
                    timeout=3,
                    check=False,
                )
                if active.returncode != 0:
                    subprocess.run(
                        ["systemctl", "start", "bluealsa.service"],
                        capture_output=True,
                        timeout=5,
                        check=False,
                    )
            except Exception:
                pass
        if cfg.renderers.bluetooth.enabled and shutil.which("bluetoothctl"):
            try:
                subprocess.run(
                    ["bluetoothctl", "system-alias", cfg.renderers.bluetooth.device_name],
                    capture_output=True,
                    timeout=3,
                    check=False,
                )
            except Exception:
                pass
        started = super().start(cfg, alsa_device)
        if started:
            self._start_monitor()
        return started

    def stop(self) -> None:
        self._mon_stop.set()
        if self._mon_thread and self._mon_thread.is_alive():
            self._mon_thread.join(timeout=1.5)
        self._mon_thread = None
        was_streaming = self._streaming
        self._streaming = False
        self.active_codec = ""
        self.connected_device_mac = ""
        self.connected_device_name = ""
        self.sample_rate = None
        self.bit_depth = None
        super().stop()
        if was_streaming:
            threading.Thread(
                target=_post_bt_event, args=({"event": "stop"},), daemon=True
            ).start()

    def _start_monitor(self) -> None:
        self._mon_stop.clear()
        if self._mon_thread and self._mon_thread.is_alive():
            return

        def _poll() -> None:
            while not self._mon_stop.is_set() and self.is_running():
                info = self._query_active_pcm()
                if info:
                    mac = info["mac"]
                    codec = info["codec"]
                    rate = info["rate"]
                    bits = info["bit_depth"]
                    is_running = info.get("running", True)
                    if self.pairing_active:
                        self.pairing_active = False
                    if mac and mac != self.connected_device_mac:
                        self.connected_device_mac = mac
                        self.connected_device_name = self._resolve_peer_name(mac)
                    if is_running:
                        changed = (
                            not self._streaming
                            or codec != self.active_codec
                            or rate != self.sample_rate
                            or mac != self.connected_device_mac
                        )
                        self.active_codec = codec
                        self.sample_rate = rate
                        self.bit_depth = bits
                        self.connection_status = "connected"
                        self.connection_detail = (
                            f"Streaming {codec} ({self.connected_device_name or mac or 'Bluetooth'})"
                        )
                        if not self._streaming:
                            self._streaming = True
                            logger.info(
                                "[bluetooth] state: playing (peer=%s, codec=%s, rate=%d Hz, %d-bit)",
                                self.connected_device_name or mac or "unknown",
                                codec,
                                rate,
                                bits,
                            )
                            _post_bt_event(
                                {
                                    "event": "play",
                                    "title": f"Bluetooth Audio ({codec})",
                                    "artist": self.connected_device_name or mac or "Bluetooth Device",
                                    "incoming_format": f"Bluetooth {codec}",
                                    "incoming_rate": rate,
                                    "incoming_bit_depth": bits,
                                }
                            )
                        elif changed:
                            logger.info(
                                "[bluetooth] stream changed: peer=%s, codec=%s, rate=%d Hz, %d-bit",
                                self.connected_device_name or mac or "unknown",
                                codec,
                                rate,
                                bits,
                            )
                            _post_bt_event(
                                {
                                    "event": "metadata",
                                    "title": f"Bluetooth Audio ({codec})",
                                    "artist": self.connected_device_name or mac or "Bluetooth Device",
                                    "incoming_format": f"Bluetooth {codec}",
                                    "incoming_rate": rate,
                                    "incoming_bit_depth": bits,
                                }
                            )
                    else:
                        self.active_codec = codec
                        self.sample_rate = rate
                        self.bit_depth = bits
                        if self._streaming:
                            self._streaming = False
                            logger.info("[bluetooth] state: stopped")
                            _post_bt_event({"event": "stop"})
                        self.connection_status = "connected"
                        self.connection_detail = (
                            f"Connected ({self.connected_device_name or mac or 'Bluetooth'}, {codec})"
                        )
                elif self._streaming or self.connected_device_mac:
                    was_streaming = self._streaming
                    self._streaming = False
                    if was_streaming:
                        logger.info("[bluetooth] state: stopped")
                        _post_bt_event({"event": "stop"})
                    self.active_codec = ""
                    self.connected_device_mac = ""
                    self.connected_device_name = ""
                    self.sample_rate = None
                    self.bit_depth = None
                    self.connection_status = "advertising"
                    self.connection_detail = "Discoverable on LAN"
                self._mon_stop.wait(1.0)

        self._mon_thread = threading.Thread(
            target=_poll, daemon=True, name="bluealsa-monitor"
        )
        self._mon_thread.start()

    @staticmethod
    def _query_active_pcm() -> dict | None:
        if not shutil.which("bluealsa-cli"):
            return None
        try:
            res = subprocess.run(
                ["bluealsa-cli", "--verbose", "list-pcms"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if res.returncode != 0:
                return None
            return parse_bluealsa_pcm_list(res.stdout)
        except Exception:
            return None

    @staticmethod
    def _resolve_peer_name(mac: str) -> str:
        if not mac or not shutil.which("bluetoothctl"):
            return ""
        try:
            res = subprocess.run(
                ["bluetoothctl", "info", mac],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            for line in (res.stdout or "").splitlines():
                s = line.strip()
                if s.startswith("Name:") or s.startswith("Alias:"):
                    return s.split(":", 1)[1].strip()
        except Exception:
            pass
        return ""

    async def trigger_pairing_window(
        self, duration_sec: int = 60, auto_trust: bool = True
    ) -> dict[str, object]:
        """Put BlueZ into discoverable + pairable mode for ``duration_sec`` seconds."""
        if not shutil.which("bluetoothctl"):
            return {"ok": False, "error": "bluetoothctl (bluez) is not installed."}

        def _open_window() -> tuple[bool, str]:
            cmds = [
                ["bluetoothctl", "power", "on"],
                ["bluetoothctl", "pairable", "on"],
                ["bluetoothctl", "discoverable-timeout", str(max(10, min(300, duration_sec)))],
                ["bluetoothctl", "discoverable", "on"],
            ]
            for cmd in cmds:
                res = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=3, check=False
                )
                if res.returncode != 0:
                    err = (res.stderr or res.stdout or "bluetoothctl failed").strip()
                    return False, err
            return True, ""

        ok, err = await asyncio.to_thread(_open_window)
        if not ok:
            logger.error("Failed to open Bluetooth pairing window: %s", err)
            return {"ok": False, "error": err}

        self.pairing_active = True
        if self._pairing_task and not self._pairing_task.done():
            self._pairing_task.cancel()

        async def _close_later() -> None:
            try:
                await asyncio.sleep(duration_sec)
                if auto_trust:
                    await asyncio.to_thread(self._trust_connected_devices)
                await asyncio.to_thread(
                    subprocess.run,
                    ["bluetoothctl", "discoverable", "off"],
                    capture_output=True,
                    timeout=3,
                    check=False,
                )
            except asyncio.CancelledError:
                return
            finally:
                self.pairing_active = False

        self._pairing_task = asyncio.create_task(_close_later())
        logger.info("Bluetooth pairing window opened for %ds", duration_sec)
        return {"ok": True, "duration_sec": duration_sec}

    @staticmethod
    def _trust_connected_devices() -> None:
        if not shutil.which("bluetoothctl"):
            return
        try:
            res = subprocess.run(
                ["bluetoothctl", "devices", "Connected"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            for line in (res.stdout or "").splitlines():
                m = _MAC_RE.search(line)
                if m:
                    subprocess.run(
                        ["bluetoothctl", "trust", m.group(1)],
                        capture_output=True,
                        timeout=3,
                        check=False,
                    )
        except Exception:
            pass

    def get_status(self) -> dict[str, object]:
        return {
            "installed": shutil.which("bluealsa-aplay") is not None,
            "running": self.is_running(),
            "streaming": self._streaming,
            "active_codec": self.active_codec or None,
            "sample_rate": self.sample_rate,
            "bit_depth": self.bit_depth,
            "connected_device_mac": self.connected_device_mac or None,
            "connected_device_name": self.connected_device_name or None,
            "pairing_active": self.pairing_active,
        }
