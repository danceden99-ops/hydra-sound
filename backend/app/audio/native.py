"""Build Hydra's ALSA plugins (scripts/native) on the box that uses them.

``pcm_hydratee.c`` is the tee for the rear subwoofer; ``pcm_cdsp.c`` is alsa_cdsp, which starts
CamillaDSP for a player, with a fix for the 10 seconds of silence between Qobuz tracks. The compiler and the ALSA headers are installed by scripts/install.sh. The result is kept next to
the configuration and named after the source's checksum, so it is rebuilt only when it changes.
"""

from __future__ import annotations

import ctypes
import hashlib
import logging
import os
import shutil
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

NATIVE_DIR = Path(__file__).resolve().parents[3] / "scripts" / "native"
TEE_SOURCE_FILE = NATIVE_DIR / "pcm_hydratee.c"
CDSP_SOURCE_FILE = NATIVE_DIR / "pcm_cdsp.c"
_failed: dict[str, str] = {}  # checksum -> reason; do not retry a failing build on every reconfigure


def build_tee_plugin(out_dir: Path, source: Path = TEE_SOURCE_FILE) -> tuple[Path | None, str]:
    """Return ``(plugin path, "")``, or ``(None, reason)`` when it cannot be built here."""
    if os.environ.get("HYDRA_DISABLE_FAST_TEE") == "1":
        return None, "switched off with HYDRA_DISABLE_FAST_TEE"
    return _build("hydratee", [source], out_dir)


def build_cdsp_plugin(out_dir: Path, source: Path = CDSP_SOURCE_FILE) -> tuple[Path | None, str]:
    """Hydra's alsa_cdsp. Without it the installed one is used, which works but has the long gap."""
    if os.environ.get("HYDRA_DISABLE_OWN_CDSP") == "1":
        return None, "switched off with HYDRA_DISABLE_OWN_CDSP"
    return _build("cdsp", [source, source.with_name("strrep.h")], out_dir)


def _build(name: str, sources: list[Path], out_dir: Path) -> tuple[Path | None, str]:
    """Compile ``sources[0]``; the others are headers next to it. Named after the checksum of all."""
    try:
        tag = hashlib.sha256(b"".join(p.read_bytes() for p in sources)).hexdigest()[:12]
    except OSError as exc:
        return None, f"source not readable: {exc}"
    out = out_dir / f"libasound_module_pcm_{name}-{tag}.so"
    if out.is_file():
        return out, ""
    if tag in _failed:
        return None, _failed[tag]
    cc = shutil.which("gcc") or shutil.which("cc")
    reason = ""
    tmp = out.with_suffix(f".tmp{os.getpid()}")
    if not cc:
        reason = "no C compiler (install build-essential)"
    else:
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            res = subprocess.run(
                [cc, "-shared", "-fPIC", "-DPIC", "-O2", "-o", str(tmp), str(sources[0]), "-lasound"],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if res.returncode:
                reason = "build failed: " + (res.stderr.strip().splitlines() or ["unknown error"])[0][:200]
            else:
                getattr(ctypes.CDLL(str(tmp)), f"_snd_pcm_{name}_open")  # a plugin that does not load would stop the music
                tmp.chmod(0o755)
                tmp.replace(out)  # a running CamillaDSP keeps the old file
                for old in out_dir.glob(f"libasound_module_pcm_{name}-*.so"):
                    if old != out:
                        old.unlink(missing_ok=True)
        except (OSError, AttributeError, subprocess.TimeoutExpired) as exc:
            reason = f"build failed: {exc}"
        finally:
            tmp.unlink(missing_ok=True)
    if reason:
        _failed[tag] = reason
        return None, reason
    logger.info("Built the ALSA plugin %s (%s)", name, out)
    return out, ""
