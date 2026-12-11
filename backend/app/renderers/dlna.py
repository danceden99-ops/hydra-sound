"""DLNA/UPnP adapter powered by gmrender-resurrect."""

from __future__ import annotations

import logging
import shutil
import subprocess
import time

from app.audio.alsa import format_named_alsa_device
from app.config import HydraConfig
from app.renderers.base import RendererAdapter, RendererMetadata

logger = logging.getLogger(__name__)

# GStreamer audio sink bin used when gmediarender supports --gstout-audiopipe.
# Both converters are passthrough when the device accepts the stream as-is, so
# bit-perfect playback is unaffected. When a resample is unavoidable (the DAC
# can't take the stream's rate) it runs at quality=10, the best GStreamer offers
# (playbin's default is 4). audioconvert keeps its default TPDF dither, which only
# applies when reducing bit depth; integer upscaling (S16 -> S32) stays exact.
AUDIO_PIPE_TEMPLATE = (
    'audioconvert ! audioresample quality=10 ! alsasink device="{device}"'
)


class DLNARenderer(RendererAdapter):
    meta = RendererMetadata(
        id="dlna",
        display_name="DLNA / UPnP",
        binary_name="gmediarender",
        github_repo="hzeller/gmrender-resurrect",
        update_script="scripts/modules/update_dlna.sh",
        quality_note="Open standard supporting bit-perfect Hi-Res PCM/FLAC up to DAC limits.",
    )

    def __init__(self) -> None:
        super().__init__()
        self._audiopipe_ok: tuple[float, bool] | None = None

    def is_enabled(self, cfg: HydraConfig) -> bool:
        return cfg.renderers.dlna.enabled

    def _supports_audiopipe(self) -> bool:
        """Return True if the installed gmediarender has --gstout-audiopipe (cached 60s)."""
        now = time.monotonic()
        if self._audiopipe_ok and now - self._audiopipe_ok[0] < 60.0:
            return self._audiopipe_ok[1]
        ok = False
        if shutil.which(self.meta.binary_name):
            try:
                res = subprocess.run(
                    [self.meta.binary_name, "--help-all"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                ok = "gstout-audiopipe" in ((res.stdout or "") + (res.stderr or ""))
            except (OSError, subprocess.SubprocessError) as exc:
                logger.info("gmediarender option check failed (%s); using plain alsasink.", exc)
        self._audiopipe_ok = (now, ok)
        return ok

    def build_command(self, cfg: HydraConfig, alsa_device: str) -> list[str]:
        dc = cfg.renderers.dlna
        is_hdmi = "hdmi" in cfg.audio.device_name.lower()
        target_device = format_named_alsa_device(alsa_device, is_hdmi=is_hdmi)
        cmd = ["gmediarender", "--friendly-name", dc.device_name]
        if self._supports_audiopipe():
            cmd += ["--gstout-audiopipe", AUDIO_PIPE_TEMPLATE.format(device=target_device)]
        else:
            cmd += [
                "--gstout-audiosink",
                "alsasink",
                "--gstout-audiodevice",
                target_device,
            ]
        # 0 dB = unity: gmrender only applies a negative initial dB, so playbin's
        # software volume stays at 1.0 (passthrough) unless a DLNA app moves it.
        cmd += ["--gstout-initial-volume-db", "0"]
        return cmd
