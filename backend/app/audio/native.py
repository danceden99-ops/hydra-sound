"""Build the small ALSA tee plugin (scripts/native/pcm_hydratee.c) on the box that uses it.

The compiler and the ALSA headers are installed by scripts/install.sh. The result is kept next to
the configuration and named after the source's checksum, so it is rebuilt only when it changes.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

TEE_SOURCE_FILE = Path(__file__).resolve().parents[3] / "scripts" / "native" / "pcm_hydratee.c"
_failed: dict[str, str] = {}  # checksum -> reason; do not retry a failing build on every reconfigure


def build_tee_plugin(out_dir: Path, source: Path = TEE_SOURCE_FILE) -> tuple[Path | None, str]:
    """Return ``(plugin path, "")``, or ``(None, reason)`` when it cannot be built here."""
    if os.environ.get("HYDRA_DISABLE_FAST_TEE") == "1":
        return None, "switched off with HYDRA_DISABLE_FAST_TEE"
    try:
        tag = hashlib.sha256(source.read_bytes()).hexdigest()[:12]
    except OSError as exc:
        return None, f"source not readable: {exc}"
    out = out_dir / f"libasound_module_pcm_hydratee-{tag}.so"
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
                [cc, "-shared", "-fPIC", "-DPIC", "-O2", "-o", str(tmp), str(source), "-lasound"],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if res.returncode:
                reason = "build failed: " + (res.stderr.strip().splitlines() or ["unknown error"])[0][:200]
            else:
                tmp.chmod(0o755)
                tmp.replace(out)  # a running CamillaDSP keeps the old file
                for old in out_dir.glob("libasound_module_pcm_hydratee-*.so"):
                    if old != out:
                        old.unlink(missing_ok=True)
        except (OSError, subprocess.TimeoutExpired) as exc:
            reason = f"build failed: {exc}"
        finally:
            tmp.unlink(missing_ok=True)
    if reason:
        _failed[tag] = reason
        return None, reason
    logger.info("DBA Master: built the fast ALSA tee plugin (%s)", out)
    return out, ""
