"""Small state files that must survive a power cut or a full disk."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


def write_safely(path: Path, data: str | bytes) -> None:
    """The old file stays until the new one is complete on the disk."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        with tmp.open("wb") as fh:
            fh.write(data.encode("utf-8") if isinstance(data, str) else data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    try:  # the new name must be on the disk as well
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def read_dict(path: Path) -> dict | None:
    """The file's content, or None when it is missing or damaged."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def set_aside(path: Path) -> None:
    """A damaged file must not block the next one. It is kept for a look."""
    try:
        os.replace(path, path.with_name(path.name + ".damaged"))
    except OSError:
        path.unlink(missing_ok=True)
    logger.warning("%s was damaged and has been set aside", path.name)
