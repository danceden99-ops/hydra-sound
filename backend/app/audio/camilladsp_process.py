"""The CamillaDSP program on this box: the ALSA plugin, leftover processes and where its setup file is written."""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path

import psutil

logger = logging.getLogger("app.audio.camilladsp")


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write text via a sibling temp file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _default_camilla_config_path() -> Path:
    cfg_env = os.environ.get("HYDRA_CONFIG_PATH")
    if cfg_env:
        return Path(cfg_env).parent / "camilladsp.yml"
    etc_dir = Path("/etc/hydrasound")
    if etc_dir.exists() and os.access(etc_dir, os.W_OK):
        return etc_dir / "camilladsp.yml"
    return Path(__file__).resolve().parents[2] / "data" / "camilladsp.yml"


CAMILLA_WS_PORT = 1234


def find_orphan_camilladsp() -> list[psutil.Process]:
    """CamillaDSP processes running Hydra's config whose parent has died.

    With alsa_cdsp the plugin spawns CamillaDSP inside whichever program opens the
    ``camilladsp`` ALSA device. If that program dies without closing the stream, the
    CamillaDSP child can be left behind (parent PID 1), still holding the DAC and its
    websocket port, so every later stream fails with "No such device".
    """
    orphans = []
    for proc in psutil.process_iter(["name", "cmdline", "ppid"]):
        try:
            if proc.info["name"] != "camilladsp":
                continue
            args = proc.info["cmdline"] or []
            if not any(os.path.basename(a) == "camilladsp.yml" for a in args):
                continue  # somebody else's CamillaDSP
            if proc.info["ppid"] == 1:
                orphans.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return orphans


def reap_orphan_camilladsp(wait_s: float = 2.0) -> list[int]:
    """Terminate orphaned CamillaDSP processes; return the PIDs that were stopped."""
    stopped: list[int] = []
    orphans = find_orphan_camilladsp()
    for proc in orphans:
        try:
            logger.warning(
                "Stopping orphaned CamillaDSP (pid %s, running for %ds): it was holding the DAC",
                proc.pid,
                int(time.time() - proc.create_time()),
            )
            proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if orphans:
        _gone, alive = psutil.wait_procs(orphans, timeout=wait_s)
        for proc in alive:
            try:
                proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        stopped = [p.pid for p in orphans]
    return stopped


ALSA_CDSP_PLUGIN_PATHS = (
    Path("/usr/lib/aarch64-linux-gnu/alsa-lib/libasound_module_pcm_cdsp.so"),
    Path("/usr/lib/alsa-lib/libasound_module_pcm_cdsp.so"),
)


def has_alsa_cdsp() -> bool:
    """Return True if the alsa_cdsp ALSA PCM plugin is installed and enabled."""
    if os.environ.get("HYDRA_DISABLE_ALSA_CDSP") == "1":
        return False
    return any(p.is_file() for p in ALSA_CDSP_PLUGIN_PATHS)
