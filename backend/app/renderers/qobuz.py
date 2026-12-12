"""Qobuz Connect adapter powered by pibuz."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

from app.audio.alsa import format_named_alsa_device
from app.config import HydraConfig
from app.renderers.base import RendererAdapter, RendererMetadata
from app.system.os_tuning import (
    PIBUZ_CACHE_HOME,
    PIBUZ_DISK_CACHE_MB,
    ensure_runtime_dirs,
)

_STREAM_INFO_RE = re.compile(r"(\d+)Hz,\s*\d+\s*(?:ch|channels?),\s*(\d+)-bit")
_VOLUME_RE = re.compile(r"Renderer updated:.*?volume=Some\((\d+)\)")


def _post_qobuz_event(payload: dict) -> None:
    def _send() -> None:
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:8000/api/internal/event",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=2):
                pass
        except Exception:
            pass

    threading.Thread(target=_send, daemon=True).start()


def _get_pibuz_toml_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "pibuz" / "pibuz.toml"
    etc_dir = Path("/etc/hydrasound")
    if etc_dir.exists() and os.access(etc_dir, os.W_OK):
        return etc_dir / "pibuz" / "pibuz.toml"
    return Path(__file__).resolve().parents[2] / "data" / "pibuz" / "pibuz.toml"


def _write_pibuz_toml() -> None:
    """Restrict pibuz control plane to loopback (127.0.0.1) so LAN clients cannot bypass Hydra."""
    toml_path = _get_pibuz_toml_path()
    try:
        toml_path.parent.mkdir(parents=True, exist_ok=True)
        toml_path.write_text('[server]\nbind = "127.0.0.1"\n', encoding="utf-8")
    except Exception:
        pass


class QobuzRenderer(RendererAdapter):
    meta = RendererMetadata(
        id="qobuz",
        display_name="Qobuz Connect",
        binary_name="pibuz",
        github_repo="PhilipVinc/pibuz",
        update_script="scripts/modules/update_pibuz.sh",
        quality_note=(
            "Supports bit-perfect Hi-Res FLAC up to 24-bit/192 kHz. "
            "Requires an active Qobuz subscription."
        ),
    )

    def __init__(self) -> None:
        super().__init__()
        self._last_rate: int | None = None
        self._last_bits: int | None = None
        self._on_client_volume: Callable[[int], None] | None = None
        self._last_pushed_at: float = 0.0
        self._last_reported_vol: int | None = None
        self._pending_settings: list[tuple[str, str]] = []

    def set_volume_callback(self, cb: Callable[[int], None] | None) -> None:
        """Register callback invoked when the Qobuz app changes volume."""
        self._on_client_volume = cb

    def set_client_volume(self, volume_percent: int, muted: bool) -> None:
        """Push Hydra volume/mute state to pibuz so the Qobuz app slider stays in sync."""
        if not self.is_running():
            return
        self._last_pushed_at = time.monotonic()
        target = max(0, min(100, int(volume_percent)))
        self._last_reported_vol = target
        payload = json.dumps(
            {"volume": round(target / 100.0, 4), "mute": bool(muted)}
        ).encode("utf-8")

        def _send() -> None:
            try:
                req = urllib.request.Request(
                    "http://127.0.0.1:8182/api/playback/volume",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=2):
                    pass
            except Exception:
                pass

        threading.Thread(target=_send, daemon=True).start()

    def is_enabled(self, cfg: HydraConfig) -> bool:
        return cfg.renderers.qobuz.enabled

    # pibuz logs every protocol message at INFO. These repeat every second or two while
    # a track plays (or carry the whole play queue on one line) and bury the useful lines
    # in the rolling log. WARN/ERROR lines are never dropped.
    _NOISY_INFO = (
        "[QConnect/Decode]",
        "[QConnect/Transport]",
        "[QConnect] Session management:",
        "Renderer command applied:",
        "MESSAGE_TYPE_SRVR_CTRL_RENDERER_STATE_UPDATED",  # position tick, ~every 2 s
        "MESSAGE_TYPE_SRVR_CTRL_QUEUE_STATE",  # whole queue (KBs) per event
        "MESSAGE_TYPE_SRVR_CTRL_VOLUME_CHANGED",  # echo of "Reporting volume"
        "MESSAGE_TYPE_SRVR_RNDR_SET_STATE",
        "Streaming feeder resumed",
        "Streaming feeder PARKED",
        "Renderer updated: playing_state",
        "[QConnect/Report] SetState report",
        "align_queue_cursor",
        "materialize_remote_queue",
        "queue fill-in",
    )

    def _should_log_line(self, line: str) -> bool:
        if " INFO " not in line:
            return True
        if "Renderer updated: playing_state" in line and "volume=Some(" in line:
            return True  # a volume change is worth keeping
        if "[QConnect/STREAMING] Track" in line and ("%" in line or "complete:" in line):
            return False  # download progress/completion; the "Track N - 33 MB, 44100Hz" start line stays
        return not any(n in line for n in self._NOISY_INFO)

    def _update_connection_state(self, line: str) -> None:
        super()._update_connection_state(line)
        if "control api listening on" in line.lower() and self._pending_settings:
            pairs = list(self._pending_settings)
            self._pending_settings = []

            def _apply() -> None:
                time.sleep(1.0)
                for key, value in pairs:
                    try:
                        subprocess.run(
                            ["pibuz", "settings", "set", key, value],
                            capture_output=True,
                            timeout=3,
                            check=False,
                        )
                    except Exception:
                        pass

            threading.Thread(target=_apply, daemon=True).start()
        if "FILE_AUDIO_QUALITY_CHANGED" in line and "payload=" in line:
            try:
                payload = json.loads(line.split("payload=", 1)[1].strip())
                rate = payload.get("sampling_rate")
                bits = payload.get("bit_depth")
                if isinstance(rate, int):
                    self._last_rate = rate
                if isinstance(bits, int):
                    self._last_bits = bits
                _post_qobuz_event(
                    {
                        "source": "qobuz",
                        "event": "metadata",
                        "incoming_format": "FLAC",
                        "incoming_rate": self._last_rate,
                        "incoming_bit_depth": self._last_bits,
                    }
                )
            except Exception:
                pass
            return

        m = _STREAM_INFO_RE.search(line)
        if m:
            self._last_rate = int(m.group(1))
            self._last_bits = int(m.group(2))

        if "Audio thread: playing track" in line or "Audio thread: resumed" in line:
            self.connection_status = "connected"
            self.connection_detail = "Connected & playing"
            _post_qobuz_event(
                {
                    "source": "qobuz",
                    "event": "play",
                    "incoming_format": "FLAC",
                    "incoming_rate": self._last_rate,
                    "incoming_bit_depth": self._last_bits,
                }
            )
        elif "Audio thread: paused" in line:
            self.connection_status = "connected"
            self.connection_detail = "Paused"
            _post_qobuz_event({"source": "qobuz", "event": "pause"})
        elif "Audio thread: suspended" in line:
            self.connection_status = "advertising"
            self.connection_detail = "Discoverable on LAN"
            _post_qobuz_event({"source": "qobuz", "event": "stop"})

        vol_match = _VOLUME_RE.search(line)
        if vol_match:
            vol = max(0, min(100, int(vol_match.group(1))))
            if (
                self._on_client_volume is not None
                and vol != self._last_reported_vol
                and (time.monotonic() - self._last_pushed_at) > 0.5
            ):
                self._last_reported_vol = vol
                self._on_client_volume(vol)

    def extra_env(self, cfg: HydraConfig) -> dict[str, str]:
        ensure_runtime_dirs()
        return {"XDG_CACHE_HOME": str(PIBUZ_CACHE_HOME)}

    def build_command(self, cfg: HydraConfig, alsa_device: str) -> list[str]:
        qc = cfg.renderers.qobuz
        if alsa_device == "camilladsp":
            alsa_plugin = "hw"
            target_device = "camilladsp"
        else:
            is_loopback = "loopback" in alsa_device.lower()
            is_hdmi = "hdmi" in cfg.audio.device_name.lower()
            target_device = format_named_alsa_device(alsa_device, is_hdmi=is_hdmi)
            alsa_plugin = "plughw" if is_loopback else "hw"

        _write_pibuz_toml()
        # Queue device name, volume mode & ALSA settings; applied once pibuz control API is listening
        volume_mode = "locked" if cfg.volume.mode == "disabled" else "external"
        self._pending_settings = [
            ("qconnect.device_name", qc.device_name),
            ("qconnect.volume_mode", volume_mode),
            ("audio.backend", "alsa"),
            ("audio.alsa_plugin", alsa_plugin),
            # Keep pibuz's loudness normalisation off (its default) so samples stay
            # bit-perfect; pinned so a pibuz update or settings reset can't enable it.
            ("audio.normalization_enabled", "false"),
            ("audio.device", target_device),
            # Smaller L2 cache, kept in RAM via XDG_CACHE_HOME (see extra_env); its files
            # don't survive a pibuz restart anyway, so the SD card gains nothing from them.
            ("audio.disk_cache_mb", str(PIBUZ_DISK_CACHE_MB)),
        ]
        return ["pibuz", "run"]
