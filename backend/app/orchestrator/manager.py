"""First-come-first-serve Stream Orchestrator.

Enforces single active stream ownership:
- Stop / disconnect immediately releases the lock.
- Pause starts a configurable timeout; when expired, releases the lock.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.audio.alsa import probe_active_hw_params
from app.audio.camilladsp import (
    has_alsa_cdsp,
    output_speaker,
    resolve_output_format,
)
from app.audio.pipeline import AudioPipelineManager
from app.config import HydraConfig, RenderersConfig, is_sub_receiver
from app.renderers.aes67 import AES67Renderer
from app.renderers.airplay import AirPlayRenderer
from app.renderers.base import RendererAdapter
from app.renderers.bluetooth import BluetoothRenderer
from app.renderers.dlna import DLNARenderer
from app.renderers.googlecast import GoogleCastRenderer
from app.renderers.qobuz import QobuzRenderer
from app.renderers.slimproto import SlimprotoRenderer
from app.renderers.spotify import SpotifyRenderer
from app.renderers.usb_input import USBInputRenderer
from app.renderers.vban import VBANRenderer

logger = logging.getLogger(__name__)


@dataclass
class StreamInfo:
    active_source: str | None = None
    state: str = "idle"  # "idle" | "playing" | "paused"
    artist: str = ""
    title: str = ""
    album: str = ""
    artwork_url: str = ""
    incoming_format: str = ""
    incoming_rate: int | None = None
    incoming_bit_depth: int | None = None
    outgoing_format: str = ""
    outgoing_rate: int | None = None
    outgoing_bit_depth: int | None = None
    outgoing_dither_bits: int | None = None
    pause_remaining_seconds: int | None = None


class StreamOrchestrator:
    """Coordinates renderer lifecycles and first-come-first-serve stream locking."""

    def __init__(self, pipeline: AudioPipelineManager) -> None:
        self.pipeline = pipeline
        self.renderers: dict[str, RendererAdapter] = {
            "spotify": SpotifyRenderer(),
            "qobuz": QobuzRenderer(),
            "airplay": AirPlayRenderer(),
            "dlna": DLNARenderer(),
            "slimproto": SlimprotoRenderer(),
            "googlecast": GoogleCastRenderer(),
            "bluetooth": BluetoothRenderer(),
            "usb_input": USBInputRenderer(),
            "vban": VBANRenderer(),
            "aes67": AES67Renderer(),
        }
        self.stream = StreamInfo()
        self.input_priority_locked: bool = False
        self.locked_by: str = ""  # why nothing may play now (Subwoofer Tuning is open), or ""
        self._pause_task: asyncio.Task | None = None
        self._current_alsa_device: str = "hw:0,0"
        self._active_capture_rate: int = 44100
        self._on_pipeline_restarted: Callable[[HydraConfig], Awaitable[None]] | None = None
        # DSP profiles (app.audio.profile_switch): called by the line input when it is selected
        # ("input", type) or released ("release", None); returns the config to continue with.
        self.profile_hook: Callable[[str, str | None, HydraConfig], Awaitable[HydraConfig]] | None = None

    def set_volume_reapply_callback(
        self, cb: Callable[[HydraConfig], Awaitable[None]] | None
    ) -> None:
        """Register async callback to re-apply volume after CamillaDSP rate-change restart."""
        self._on_pipeline_restarted = cb

    def start_enabled_renderers(
        self, cfg: HydraConfig, previous_renderers: RenderersConfig | None = None
    ) -> None:
        """(Re)start the enabled renderers and stop the others.

        Pass ``previous_renderers`` (the renderer settings before this change, with audio
        settings unchanged) to leave running renderers whose own settings did not change
        alone, so saving one renderer's options does not interrupt the others' playback.
        While ``locked_by`` is set nothing is started; whoever set it calls this again at the end.
        """
        if self.locked_by:
            logger.info("Players stay off: %s", self.locked_by)
            return
        old_device = self._current_alsa_device
        usb_in = self.renderers.get("usb_input")
        input_owns_pipeline = bool(usb_in is not None and getattr(usb_in, "active_routing", False))
        if input_owns_pipeline:
            logger.info(
                "Active input (%s) owns the pipeline; skipping pipeline.apply() to preserve live routing.",
                getattr(usb_in, "active_mode", "input"),
            )
        else:
            self._current_alsa_device = self.pipeline.apply(
                cfg.audio, cfg.volume, eq_cfg=cfg.eq
            )
        preset = cfg.eq.get_active_preset() if cfg.eq.has_active_processing() else None
        if (
            preset
            and (preset.left_impulse_path or preset.right_impulse_path)
            and preset.impulse_sample_rate
        ):
            self._active_capture_rate = preset.impulse_sample_rate
        elif cfg.audio.resample_enabled:
            self._active_capture_rate = cfg.audio.resample_rate
        else:
            self._active_capture_rate = 44100
        is_slave_dba = cfg.system.node_role == "slave_dba"
        is_sub = is_sub_receiver(cfg)
        is_aes67_bridge = cfg.system.install_profile == "aes67_bridge"
        if is_slave_dba:
            logger.info("Slave DBA mode active: running AES67 receiver only (non-AES67 renderers stopped).")
        elif is_sub:
            logger.info("AES67 subwoofer receiver: this box plays the AES67 stream only (other sources stopped).")
        elif is_aes67_bridge:
            logger.info("AES67 Bridge profile active: running Line/S/PDIF/USB input and AES67 only.")
        for rid, renderer in self.renderers.items():
            if is_slave_dba or is_sub:
                should_run = rid == "aes67" and renderer.is_enabled(cfg)
            elif is_aes67_bridge:
                should_run = rid in ("usb_input", "aes67") and renderer.is_enabled(cfg)
            else:
                should_run = renderer.is_enabled(cfg)
            if should_run:
                if (
                    previous_renderers is not None
                    and old_device == self._current_alsa_device
                    and renderer.is_running()
                    and self._renderer_section(previous_renderers, rid)
                    == self._renderer_section(cfg.renderers, rid)
                ):
                    renderer._last_cfg = cfg  # keep its restart-on-crash config current
                    continue
                renderer.start(cfg, self._current_alsa_device)
            else:
                renderer.stop()
                if self.stream.active_source == rid:
                    self._release_lock()

    @staticmethod
    def _renderer_section(renderers: RenderersConfig, rid: str) -> dict | None:
        """The settings that decide how renderer ``rid`` runs (None if it has none)."""
        section = getattr(renderers, rid, None)
        return section.model_dump() if section is not None else None

    def stop_all(self) -> None:
        self._cancel_pause_timer()
        for renderer in self.renderers.values():
            renderer.stop()
        self.pipeline.camilla.stop()
        self._release_lock()

    async def handle_renderer_event(
        self,
        source: str,
        event: str,
        cfg: HydraConfig,
        artist: str = "",
        title: str = "",
        album: str = "",
        artwork_url: str = "",
        incoming_format: str = "",
        incoming_rate: int | None = None,
        incoming_bit_depth: int | None = None,
        priority: bool = False,
    ) -> dict:
        """Process play/pause/stop/metadata events from renderer hook scripts."""
        if source not in self.renderers:
            return {"accepted": False, "reason": "unknown_source"}
        if self.locked_by and event in ("play", "playing", "start", "metadata"):
            return {"accepted": False, "reason": "locked", "detail": self.locked_by}

        # Exclusive external input override lock (Line / S/PDIF / USB Input).
        # Once activated by user or IR, block all other streaming renderers until
        # explicitly released by user Web GUI or IR command.
        if (
            self.input_priority_locked
            and source != "usb_input"
            and self.stream.active_source == "usb_input"
        ):
            if event in ("play", "playing", "start", "metadata"):
                logger.info(
                    "Rejected stream request from %s; locked by external input (priority override active).",
                    source,
                )
            return {
                "accepted": False,
                "reason": "input_priority_locked",
                "active_source": "usb_input",
            }

        # A line input that stopped without a release may have left its fixed volume in force:
        # give the user's volume back before anything else plays.
        if (
            source != "usb_input"
            and event in ("play", "playing", "start")
            and cfg.profiles.own_volume is not None
            and self.profile_hook is not None
        ):
            cfg = await self.profile_hook("settled", None, cfg)

        # Stream lock / preemption check
        if (
            self.stream.active_source is not None
            and self.stream.active_source != source
            and self.stream.state in ("playing", "paused")
        ):
            if event not in ("play", "playing", "start", "metadata"):
                return {"accepted": False, "reason": "not_active_source"}

            lock_mode = getattr(cfg.renderers, "lock_mode", "preempt_paused")
            can_preempt = (
                priority
                or lock_mode == "last_wins"
                or (lock_mode == "preempt_paused" and self.stream.state == "paused")
            )
            if not can_preempt:
                logger.info(
                    "Rejected stream request from %s; locked by %s (%s)",
                    source,
                    self.stream.active_source,
                    self.stream.state,
                )
                return {
                    "accepted": False,
                    "reason": "locked",
                    "active_source": self.stream.active_source,
                }

            prev = self.stream.active_source
            logger.info(
                "Preempting %s (%s) in favor of %s (mode=%s, priority=%s)",
                prev,
                self.stream.state,
                source,
                lock_mode,
                priority,
            )
            self._cancel_pause_timer()
            self._release_lock()
            if prev == "usb_input" and self.pipeline.usb_bridge_active:
                self.pipeline.stop_usb_bridge(
                    cfg.audio,
                    cfg.volume,
                    capture_rate=self._active_capture_rate,
                    eq_cfg=cfg.eq,
                )
            if prev in self.renderers and self.renderers[prev].is_enabled(cfg):
                self.renderers[prev].stop()
                await asyncio.sleep(0.4)
                self.renderers[prev].start(cfg, self._current_alsa_device)

        if event in ("play", "playing", "start", "metadata"):
            self._cancel_pause_timer()
            source_changed = self.stream.active_source != source
            if source_changed:
                self.stream = StreamInfo(active_source=source, state="playing")
            elif event != "metadata":
                self.stream.state = "playing"
            self.stream.active_source = source
            if priority and source == "usb_input":
                self.input_priority_locked = True
            if source_changed and cfg.volume.mode != "disabled":
                self.push_volume_to_active_client(
                    cfg.volume.current_volume, cfg.volume.muted
                )
            if (
                event in ("play", "playing", "start")
                and has_alsa_cdsp()
                and self._on_pipeline_restarted
            ):
                await self._on_pipeline_restarted(cfg)
            if artist:
                self.stream.artist = artist
            if title:
                self.stream.title = title
            if album:
                self.stream.album = album
            if artwork_url:
                self.stream.artwork_url = artwork_url
            if incoming_format:
                self.stream.incoming_format = incoming_format
            if incoming_rate:
                self.stream.incoming_rate = incoming_rate
                if (
                    8000 <= incoming_rate <= 768000
                    and incoming_rate != self._active_capture_rate
                    and self.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
                    and not has_alsa_cdsp()
                ):
                    self._active_capture_rate = incoming_rate
                    self.pipeline.apply(
                        cfg.audio,
                        cfg.volume,
                        capture_rate=incoming_rate,
                        eq_cfg=cfg.eq,
                    )
                    if self._on_pipeline_restarted:
                        await self._on_pipeline_restarted(cfg)
            if incoming_bit_depth:
                self.stream.incoming_bit_depth = incoming_bit_depth
            self.refresh_outgoing_format(cfg)
            return {"accepted": True, "state": "playing", "active_source": source}

        if event == "pause" and self.stream.active_source == source:
            self.stream.state = "paused"
            self._start_pause_timer(cfg.renderers.pause_timeout_seconds, cfg)
            return {"accepted": True, "state": "paused", "active_source": source}

        if event in ("stop", "stopped", "disconnect") and self.stream.active_source == source:
            self._cancel_pause_timer()
            self._release_lock()
            return {"accepted": True, "state": "idle", "active_source": None}

        return {"accepted": True, "state": self.stream.state}

    def force_release_lock(self, cfg: HydraConfig) -> None:
        """Manually release lock (e.g. from Web GUI) and restart that renderer cleanly."""
        prev = self.stream.active_source
        self._cancel_pause_timer()
        self._release_lock()
        if prev == "usb_input":
            usb_in = self.renderers.get("usb_input")
            if usb_in is not None:
                usb_in.stop()
            if self.pipeline.usb_bridge_active:
                self.pipeline.stop_usb_bridge(
                    cfg.audio,
                    cfg.volume,
                    capture_rate=self._active_capture_rate,
                    eq_cfg=cfg.eq,
                )
        if prev and prev in self.renderers and self.renderers[prev].is_enabled(cfg):
            self.renderers[prev].start(cfg, self._current_alsa_device)

    def _release_lock(self) -> None:
        self.input_priority_locked = False
        self.stream = StreamInfo()

    def _cancel_pause_timer(self) -> None:
        if self._pause_task and not self._pause_task.done():
            self._pause_task.cancel()
        self._pause_task = None
        self.stream.pause_remaining_seconds = None

    def _start_pause_timer(self, timeout_seconds: int, cfg: HydraConfig) -> None:
        self._cancel_pause_timer()

        async def _countdown() -> None:
            remaining = timeout_seconds
            while remaining > 0:
                self.stream.pause_remaining_seconds = remaining
                await asyncio.sleep(1)
                remaining -= 1
            logger.info(
                "Pause timeout (%ss) expired for %s; soft-releasing stream lock.",
                timeout_seconds,
                self.stream.active_source,
            )
            self._release_lock()

        try:
            loop = asyncio.get_running_loop()
            self._pause_task = loop.create_task(_countdown())
        except RuntimeError:
            pass

    def refresh_outgoing_format(self, cfg: HydraConfig) -> None:
        self.stream.outgoing_dither_bits = None
        processing = (
            cfg.audio.resample_enabled
            or cfg.volume.mode == "software"
            or cfg.eq.has_active_processing()
            or output_speaker() is not None
        )
        if processing:
            self.stream.outgoing_dither_bits = resolve_output_format(cfg.audio)[1]
        hw = probe_active_hw_params(cfg.audio.device_id)
        if hw.rate:
            self.stream.outgoing_rate = hw.rate
            self.stream.outgoing_bit_depth = hw.bit_depth
            self.stream.outgoing_format = hw.format or ""
        elif cfg.audio.resample_enabled:
            self.stream.outgoing_rate = cfg.audio.resample_rate
            self.stream.outgoing_bit_depth = cfg.audio.resample_bit_depth
            self.stream.outgoing_format = f"S{cfg.audio.resample_bit_depth}_LE"
        else:
            self.stream.outgoing_rate = self.stream.incoming_rate
            self.stream.outgoing_bit_depth = self.stream.incoming_bit_depth
            self.stream.outgoing_format = self.stream.incoming_format

    def push_volume_to_active_client(self, volume_percent: int, muted: bool) -> None:
        if self.stream.active_source and self.stream.active_source in self.renderers:
            self.renderers[self.stream.active_source].set_client_volume(
                volume_percent, muted
            )

    def get_renderers_status(self, cfg: HydraConfig) -> dict[str, dict]:
        result: dict[str, dict] = {}
        for rid, adapter in self.renderers.items():
            enabled = adapter.is_enabled(cfg)
            result[rid] = {
                "display_name": adapter.meta.display_name,
                "enabled": enabled,
                "running": adapter.is_running(),
                "status": adapter.connection_status if enabled else "disabled",
                "detail": adapter.connection_detail if enabled else "Disabled",
            }
            timing = getattr(adapter, "timing_text", None)
            if enabled and timing is not None and (text := timing()):
                result[rid]["timing"] = text
        return result
