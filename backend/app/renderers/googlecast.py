"""Optional Google Cast adapter powered by shanocast (disabled by default)."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

import httpx

from app.audio.alsa import format_named_alsa_device
from app.config import HydraConfig
from app.renderers.base import RendererAdapter, RendererMetadata

logger = logging.getLogger(__name__)

SHANOCAST_VERSION_FILE = Path("/usr/local/bin/shanocast.version")
SHANOCAST_COMMIT_URL = "https://api.github.com/repos/rgerganov/shanocast/commits/HEAD"


class GoogleCastRenderer(RendererAdapter):
    meta = RendererMetadata(
        id="googlecast",
        display_name="Google Cast (Experimental)",
        binary_name="shanocast",
        github_repo="rgerganov/shanocast",
        update_script="scripts/modules/update_shanocast.sh",
        quality_note=(
            "Disabled by default. Google Cast requires Google-signed hardware DRM "
            "certificates; native mobile apps often reject unofficial receivers. "
            "Best-effort for desktop Chrome tab casting."
        ),
    )

    def is_enabled(self, cfg: HydraConfig) -> bool:
        return cfg.renderers.googlecast.enabled

    def get_installed_version(self) -> str | None:
        if shutil.which(self.meta.binary_name) is None:
            return None
        if SHANOCAST_VERSION_FILE.is_file():
            ver = SHANOCAST_VERSION_FILE.read_text(encoding="utf-8").strip()
            if ver:
                return ver
        return "installed (unknown commit)"

    async def check_upstream(self, installed: str | None) -> tuple[str, bool] | None:
        latest: str | None = None
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(
                    SHANOCAST_COMMIT_URL,
                    headers={"Accept": "application/vnd.github+json"},
                )
                if resp.status_code == 200:
                    sha = str(resp.json().get("sha") or "").strip()
                    if sha:
                        latest = sha[:7]
        except Exception as exc:
            logger.debug("shanocast upstream check failed: %s", exc)
        if not latest:
            return "Unknown", False
        return latest, (not installed or latest not in installed)

    def extra_env(self, cfg: HydraConfig) -> dict[str, str]:
        alsa_device = self._last_alsa_device or cfg.audio.device_id
        if alsa_device != "camilladsp" and "loopback" not in alsa_device.lower():
            is_hdmi = "hdmi" in cfg.audio.device_name.lower()
            alsa_device = format_named_alsa_device(alsa_device, is_hdmi=is_hdmi)
        return {
            "SDL_AUDIODRIVER": "alsa",
            "AUDIODEV": alsa_device,
        }

    def build_command(self, cfg: HydraConfig, alsa_device: str) -> list[str]:
        return [
            "shanocast",
            cfg.network.interface,
        ]
