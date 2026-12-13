"""USB Audio / Audinate Dante AVIO USB capture-to-playback input adapter."""

from __future__ import annotations

import logging
import time

from app.audio.alsa import list_capture_devices
from app.config import HydraConfig
from app.renderers.base import RendererAdapter, RendererMetadata

logger = logging.getLogger(__name__)

_PROBE_TTL_S = 5.0


class USBInputRenderer(RendererAdapter):
    """Routes a physical USB / Dante AVIO capture device through CamillaDSP AsyncSinc bridge."""

    meta = RendererMetadata(
        id="usb_input",
        display_name="Dante AVIO / USB In",
        binary_name="camilladsp",
        github_repo="",
        update_script="",
        quality_note=(
            "Hardware PTP-locked Dante/AES67 or USB Audio capture bridged to the DAC "
            "through CamillaDSP AsyncSinc clock-domain decoupling."
        ),
        builtin=True,
    )

    def __init__(self) -> None:
        super().__init__()
        self.active_routing: bool = False
        self.active_capture_device: str = ""
        self.active_capture_rate: int = 48000
        self.active_capture_format: str = "S32_LE"
        self._hw_cache: tuple[float, dict | None] | None = None

    def is_enabled(self, cfg: HydraConfig) -> bool:
        return cfg.renderers.usb_input.enabled

    def build_command(self, cfg: HydraConfig, alsa_device: str) -> list[str]:
        return []

    def is_running(self) -> bool:
        return bool(self._last_cfg is not None and self.is_enabled(self._last_cfg))

    def _probe_hardware(self, cfg: HydraConfig, force: bool = False) -> dict | None:
        """Return matching capture device dict if attached, else None (cached briefly)."""
        now = time.monotonic()
        if not force and self._hw_cache and (now - self._hw_cache[0]) < _PROBE_TTL_S:
            return self._hw_cache[1]
        uc = cfg.renderers.usb_input
        devices = list_capture_devices()
        matched = None
        if uc.usb_serial:
            matched = next((d for d in devices if d.get("usb_serial") == uc.usb_serial), None)
        if matched is None and uc.device_id:
            matched = next(
                (
                    d
                    for d in devices
                    if d.get("alsa_device") == uc.device_id or d.get("id") == uc.device_id
                ),
                None,
            )
        if matched is None and not uc.device_id:
            # Auto-detect requires an actual Audinate Dante AVIO USB adapter
            matched = next((d for d in devices if d.get("is_dante_avio")), None)
        self._hw_cache = (now, matched)
        return matched

    def _refresh_idle_status(self, cfg: HydraConfig, force: bool = False) -> dict | None:
        matched = self._probe_hardware(cfg, force=force)
        if not self.is_enabled(cfg):
            self.connection_status = "disabled"
            self.connection_detail = "Disabled"
            return matched
        if self.active_routing:
            return matched
        if matched is not None:
            label = matched.get("model_name") or matched.get("name") or "Dante AVIO USB"
            self.connection_status = "advertising"
            self.connection_detail = f"Ready ({label})"
        else:
            self.connection_status = "not_installed"
            self.connection_detail = "No Dante AVIO / USB capture hardware detected"
        return matched

    def start(self, cfg: HydraConfig, alsa_device: str) -> bool:
        self._stopping = False
        self._last_cfg = cfg
        self._last_alsa_device = alsa_device
        if not self.is_enabled(cfg):
            self.active_routing = False
            self.connection_status = "disabled"
            self.connection_detail = "Disabled"
            return False
        if self.active_routing:
            self.connection_status = "connected"
            self.connection_detail = (
                f"Routing {self.active_capture_device} ({self.active_capture_rate} Hz)"
            )
        else:
            self._refresh_idle_status(cfg, force=True)
        return True

    def stop(self) -> None:
        self._stopping = True
        self.active_routing = False
        self.connection_status = "stopped"
        self.connection_detail = "Stopped"

    def get_installed_version(self) -> str | None:
        return "built in (USB / Dante AVIO ALSA capture bridge)"

    @staticmethod
    def resolve_capture_target(cfg: HydraConfig) -> tuple[str, str, int, str]:
        """Return (alsa_device, label, sample_rate, camilla_format) for the configured USB input."""
        uc = cfg.renderers.usb_input
        devices = list_capture_devices()
        matched = None
        if uc.usb_serial:
            matched = next((d for d in devices if d.get("usb_serial") == uc.usb_serial), None)
        if matched is None and uc.device_id:
            matched = next(
                (
                    d
                    for d in devices
                    if d.get("alsa_device") == uc.device_id or d.get("id") == uc.device_id
                ),
                None,
            )
        if matched is None and not uc.device_id:
            matched = next((d for d in devices if d.get("is_dante_avio")), None) or (
                devices[0] if devices else None
            )

        if matched is not None:
            dev_id = str(matched["alsa_device"])
            label = str(matched.get("model_name") or uc.device_name or "USB Audio Input")
            rate = int(uc.sample_rate or matched.get("preferred_rate") or 48000)
            fmt = str(matched.get("preferred_format") or "S32_LE")
            return dev_id, label, rate, fmt

        dev_id = uc.device_id or "hw:CARD=AVIOUSB,DEV=0"
        label = uc.device_name or "Dante AVIO USB"
        return dev_id, label, int(uc.sample_rate or 48000), "S32_LE"

    async def activate_routing(self, cfg: HydraConfig, orchestrator) -> dict[str, object]:
        """Acquire orchestrator lock and start CamillaDSP capture-to-playback bridge."""
        if not self.is_enabled(cfg):
            return {"ok": False, "error": "USB / Dante AVIO input is disabled in Services."}
        if self.active_routing:
            return {"ok": True, "routing": True, "device": self.active_capture_device}

        matched = self._probe_hardware(cfg, force=True)
        if matched is None:
            self._refresh_idle_status(cfg, force=False)
            return {
                "ok": False,
                "error": "No recognized Dante AVIO / USB capture hardware detected.",
            }

        cap_dev, label, rate, fmt = self.resolve_capture_target(cfg)
        bit_depth = 16 if fmt == "S16_LE" else (24 if "24" in fmt else 32)
        ev_res = await orchestrator.handle_renderer_event(
            source="usb_input",
            event="play",
            cfg=cfg,
            title=label,
            artist="Hardware USB / Dante PTP Input",
            incoming_format="Dante AVIO USB" if "avio" in label.lower() or "dante" in label.lower() else "USB Audio In",
            incoming_rate=rate,
            incoming_bit_depth=bit_depth,
        )
        if not ev_res.get("accepted"):
            return {
                "ok": False,
                "error": f"Output busy (locked by {ev_res.get('active_source') or 'another source'}).",
            }

        ok = orchestrator.pipeline.start_usb_bridge(
            cfg.audio,
            cfg.volume,
            capture_device=cap_dev,
            capture_rate=rate,
            capture_format=fmt,
            eq_cfg=cfg.eq,
        )
        if not ok:
            await orchestrator.handle_renderer_event(source="usb_input", event="stop", cfg=cfg)
            return {"ok": False, "error": "Failed to start CamillaDSP capture bridge."}

        self.active_routing = True
        self.active_capture_device = cap_dev
        self.active_capture_rate = rate
        self.active_capture_format = fmt
        self.connection_status = "connected"
        self.connection_detail = f"Routing {label} ({rate} Hz)"
        logger.info(
            "[usb_input] state: routing (%s, device=%s, %d Hz, %s)",
            label,
            cap_dev,
            rate,
            fmt,
        )
        if orchestrator._on_pipeline_restarted:
            await orchestrator._on_pipeline_restarted(cfg)
        orchestrator.refresh_outgoing_format(cfg)
        return {
            "ok": True,
            "routing": True,
            "device": cap_dev,
            "label": label,
            "sample_rate": rate,
            "format": fmt,
        }

    async def deactivate_routing(self, cfg: HydraConfig, orchestrator) -> dict[str, object]:
        """Stop the capture bridge and release the orchestrator stream lock."""
        was_active = self.active_routing
        self.active_routing = False
        if was_active:
            logger.info("[usb_input] state: stopped (device=%s)", self.active_capture_device)
        orchestrator.pipeline.stop_usb_bridge(
            cfg.audio,
            cfg.volume,
            capture_rate=orchestrator._active_capture_rate,
            eq_cfg=cfg.eq,
        )
        if orchestrator._on_pipeline_restarted:
            await orchestrator._on_pipeline_restarted(cfg)
        if was_active and orchestrator.stream.active_source == "usb_input":
            await orchestrator.handle_renderer_event(source="usb_input", event="stop", cfg=cfg)
        if self.is_enabled(cfg):
            self._refresh_idle_status(cfg, force=True)
        return {"ok": True, "routing": False}

    def get_status(self, cfg: HydraConfig) -> dict[str, object]:
        matched = self._refresh_idle_status(cfg) if self.is_enabled(cfg) else None
        return {
            "enabled": self.is_enabled(cfg),
            "hardware_present": matched is not None,
            "detected_device": (
                matched.get("model_name") or matched.get("name") if matched else None
            ),
            "routing": self.active_routing,
            "capture_device": self.active_capture_device or cfg.renderers.usb_input.device_id,
            "sample_rate": self.active_capture_rate if self.active_routing else cfg.renderers.usb_input.sample_rate,
            "format": self.active_capture_format if self.active_routing else None,
        }
