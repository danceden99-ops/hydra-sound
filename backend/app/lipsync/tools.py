"""The only place where Lip Sync starts ffmpeg. It reads files and writes files, or hands the data back:
it never gets a sound device, so nothing here can reach the speakers."""

from __future__ import annotations

import shutil
from itertools import pairwise
from pathlib import Path

PIPE = "pipe:1"  # back to Hydra
MADE_UP = "lavfi"  # the one input that is not a file: a black picture
THREADS = "2"  # leaves two of a Pi's four cores to the music


def missing() -> bool:
    return not (shutil.which("ffmpeg") and shutil.which("ffprobe"))


def command(*args: str, out: Path | str) -> list[str]:
    """An ffmpeg command that ends in a file or in the pipe. Anything else is refused."""
    if out != PIPE and not (isinstance(out, Path) and out.is_absolute() and out.suffix in (".mkv", ".mka")):
        raise ValueError(f"ffmpeg may not write to {out}")
    for flag, value in pairwise(args):
        if flag == "-f" and value not in (MADE_UP, "f32le", "rawvideo"):
            raise ValueError(f"ffmpeg may not use {value}")
        if flag == "-i" and value.split("=", 1)[0] != "color" and not Path(value).is_absolute():
            raise ValueError(f"ffmpeg may not read {value}")
    return ["ffmpeg", "-nostdin", "-y", "-v", "error", *args, str(out)]
