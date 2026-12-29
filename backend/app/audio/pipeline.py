"""Dynamic Bypass Audio Pipeline Manager.

Routes renderers directly to ALSA `hw:X,Y` for true bit-perfect playback when
resampling is disabled and volume is Disabled or Hardware. Automatically engages
ALSA Loopback -> CamillaDSP -> ALSA `hw:X,Y` when 32-bit Software Volume or
Resampling is enabled.
"""

from __future__ import annotations

import logging

from app.audio.camilladsp import (
    aes67_sub_config,
    dba_slave_config,
    dba_tee_config,
    enforce_current_software_volume,
    has_alsa_cdsp,
    multichannel_config,
    output_speaker,
    settings_now,
    usb_safety_mute_needed,
)
from app.config import AudioOutputConfig, RoomEQConfig, VolumeConfig
from app.output import watch
from app.output.engine import CamillaDSPManager

logger = logging.getLogger(__name__)

LOOPBACK_PLAYBACK_DEVICE = "plughw:CARD=Loopback,DEV=0"
ALSA_CDSP_DEVICE = "camilladsp"


class AudioPipelineManager:
    """Coordinates dynamic bypass vs DSP routing."""

    def __init__(self, camilla: CamillaDSPManager) -> None:
        self.camilla = camilla
        self.usb_bridge_active = False

    @staticmethod
    def requires_usb_safety_mute(
        audio_cfg: AudioOutputConfig, volume_cfg: VolumeConfig
    ) -> bool:
        return usb_safety_mute_needed(audio_cfg, volume_cfg)

    @staticmethod
    def requires_dsp(
        audio_cfg: AudioOutputConfig,
        volume_cfg: VolumeConfig,
        eq_cfg: RoomEQConfig | None = None,
    ) -> bool:
        if multichannel_config() is not None:
            return True  # the routing matrix always runs in CamillaDSP
        if dba_slave_config() is not None:
            return True  # the rear DBA filters (delay, trim, low-pass, PEQ) run in CamillaDSP
        if aes67_sub_config() is not None:
            return True  # the low-delay receiver always plays through CamillaDSP
        if dba_tee_config() is not None:
            return True  # the DBA Master copies its output to the AES67 sender's loopback
        return bool(
            audio_cfg.resample_enabled
            or volume_cfg.mode == "software"
            or AudioPipelineManager.requires_usb_safety_mute(audio_cfg, volume_cfg)
            or (eq_cfg is not None and eq_cfg.has_active_processing())
            or output_speaker() is not None  # mono, speaker EQ and the low-cut mute
        )

    def get_renderer_alsa_device(
        self,
        audio_cfg: AudioOutputConfig,
        volume_cfg: VolumeConfig,
        eq_cfg: RoomEQConfig | None = None,
    ) -> str:
        if self.requires_dsp(audio_cfg, volume_cfg, eq_cfg):
            return ALSA_CDSP_DEVICE if has_alsa_cdsp() else LOOPBACK_PLAYBACK_DEVICE
        return audio_cfg.device_id

    def apply(
        self,
        audio_cfg: AudioOutputConfig,
        volume_cfg: VolumeConfig,
        capture_rate: int = 44100,
        eq_cfg: RoomEQConfig | None = None,
    ) -> str:
        """Apply current audio & volume config; return ALSA device for renderers."""
        enforce_current_software_volume()
        if self.requires_dsp(audio_cfg, volume_cfg, eq_cfg):
            if has_alsa_cdsp():
                logger.info(
                    "DSP mode active via alsa_cdsp (software_vol=%s, resample=%s -> %sHz/%sbit, eq=%s)",
                    volume_cfg.mode == "software",
                    audio_cfg.resample_enabled,
                    audio_cfg.resample_rate,
                    audio_cfg.resample_bit_depth,
                    bool(eq_cfg and eq_cfg.has_active_processing()),
                )
                self.camilla.configure_alsa_cdsp(audio_cfg, volume_cfg, eq_cfg=eq_cfg)
                return ALSA_CDSP_DEVICE

            logger.info(
                "DSP mode active via Loopback (software_vol=%s, resample=%s -> %sHz/%sbit, eq=%s, capture=%sHz)",
                volume_cfg.mode == "software",
                audio_cfg.resample_enabled,
                audio_cfg.resample_rate,
                audio_cfg.resample_bit_depth,
                bool(eq_cfg and eq_cfg.has_active_processing()),
                capture_rate,
            )
            self.camilla.start(audio_cfg, volume_cfg, capture_rate=capture_rate, eq_cfg=eq_cfg)
            return LOOPBACK_PLAYBACK_DEVICE

        if watch.bypass(settings_now()) and has_alsa_cdsp():
            self.camilla.configure_alsa_cdsp(audio_cfg, volume_cfg, eq_cfg=eq_cfg)  # which is checked in turn
            return ALSA_CDSP_DEVICE
        logger.info("Bit-perfect bypass active -> %s", audio_cfg.device_id)
        self.camilla.stop()
        return audio_cfg.device_id

    def start_usb_bridge(
        self,
        audio_cfg: AudioOutputConfig,
        volume_cfg: VolumeConfig,
        capture_device: str,
        capture_rate: int = 48000,
        capture_format: str = "S32_LE",
        eq_cfg: RoomEQConfig | None = None,
        capture_first: int = 0,
    ) -> bool:
        """Start CamillaDSP in ALSA capture-to-playback bridge mode for USB/Dante AVIO input."""
        enforce_current_software_volume()
        logger.info(
            "Starting USB/Dante capture bridge: %s (%d Hz/%s) -> %s",
            capture_device,
            capture_rate,
            capture_format,
            audio_cfg.device_id,
        )
        ok = self.camilla.start_bridge(
            audio_cfg,
            volume_cfg,
            capture_device=capture_device,
            capture_rate=capture_rate,
            capture_format=capture_format,
            eq_cfg=eq_cfg,
            capture_first=capture_first,
        )
        self.usb_bridge_active = ok
        return ok

    def stop_usb_bridge(
        self,
        audio_cfg: AudioOutputConfig,
        volume_cfg: VolumeConfig,
        capture_rate: int = 44100,
        eq_cfg: RoomEQConfig | None = None,
    ) -> str:
        """Stop the USB/Dante capture bridge and restore the normal renderer pipeline."""
        if self.usb_bridge_active:
            self.usb_bridge_active = False
            self.camilla.stop()
        return self.apply(audio_cfg, volume_cfg, capture_rate=capture_rate, eq_cfg=eq_cfg)
