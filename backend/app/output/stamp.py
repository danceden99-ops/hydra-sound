"""The stamp of an approved speaker setup: its checksum, in a small file beside it.

``scripts/camilla_cdsp_config.sh`` (players) and ``put_start_volume`` (rear box) compare it before every start of
CamillaDSP, also when Hydra Sound itself is not running. A setup without the right stamp starts muted.

Only the standard library: the low-delay receiver (rear_engine.py) uses this.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

SWITCH = re.compile(r'"stop_unsafe": *true')  # in the settings file; the script looks for the same
# The receiver changes these two by itself (block size). They cannot make anything louder.
_BLOCKS = re.compile(r"(?m)^  (chunksize|target_level): .*\n?")
_FILES = re.compile(r"(?m)^ +filename: (.*)$")


def on(settings: str | Path) -> bool:
    """Is "stop unsafe setups" switched on in this settings file?"""
    try:
        return bool(SWITCH.search(Path(settings).read_text(encoding="utf-8")))
    except OSError:
        return False


def file_of(setup: Path) -> Path:
    return setup.with_suffix(".ok")


def digest(text: str) -> str:
    """Of the setup and of the FIR files it names: a new import replaces a file under the same name.
    ``setup_sum`` in the start script works out the same."""
    out = hashlib.sha256(_BLOCKS.sub("", text).encode())
    for name in _FILES.findall(text):
        try:
            out.update(hashlib.sha256(Path(name.strip("'")).read_bytes()).hexdigest().encode() + b"\n")
        except OSError:
            out.update(b"missing\n")
    return out.hexdigest()


def _write(path: Path, text: str) -> None:
    new = path.with_name(path.name + ".new")
    new.write_text(text, encoding="utf-8")
    os.replace(new, path)


def good(setup: Path) -> bool:
    try:
        return digest(setup.read_text(encoding="utf-8")) in file_of(setup).read_text(encoding="utf-8").split()
    except OSError:
        return False


def put(setup: Path, text: str, approved: bool) -> None:
    """Write a setup and its stamp. A stream may start at any moment in between, so the old stamp counts until the end."""
    setup.parent.mkdir(parents=True, exist_ok=True)
    old = [digest(setup.read_text(encoding="utf-8"))] if good(setup) else []
    _write(file_of(setup), "".join(f"{d}\n" for d in ([digest(text)] if approved else []) + old))
    _write(setup, text)
    mark(setup, approved)


def mark(setup: Path, approved: bool) -> None:
    """Stamp the setup that is there now, or take its stamp away."""
    try:
        text = digest(setup.read_text(encoding="utf-8")) + "\n" if approved else ""
    except OSError:
        text = ""
    _write(file_of(setup), text)
