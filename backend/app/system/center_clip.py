"""The clip for "Center against front" (``latency_steps``): the same noise on front left, center and front right.

One file with a black picture and a few words, so that every player shows it. Made once for each sound format, kept beside the settings.
"""

from __future__ import annotations

import os
import tempfile
import wave
from pathlib import Path

import numpy as np
from app.lipsync import tools
from app.lipsync.clips import SOUNDS, SR, ClipError, _ffmpeg, _font

FOLDER = "latency_clips"
LENGTH_S = 120
PEAK = 0.1  # -20 dBFS


def noise() -> np.ndarray:
    """5.1, ffmpeg's order (FL FR FC LFE BL BR). 200 to 8000 Hz, with its level going up and down so that nobody takes it for a fault."""
    n = SR * LENGTH_S
    rng = np.random.default_rng(7)
    f = np.fft.rfftfreq(n, 1 / SR)
    y = np.fft.irfft(np.where((f > 200) & (f < 8000), 1 / np.sqrt(np.maximum(f, 1)), 0) * np.exp(2j * np.pi * rng.random(len(f))), n)
    y *= 0.6 + 0.4 * np.cos(2 * np.pi * np.arange(n) / SR / 4)
    y *= PEAK / np.abs(y).max()
    out = np.zeros((n, 6))
    out[:, 0] = out[:, 1] = out[:, 2] = y
    return out


def _card(path: Path, label: str) -> None:
    from app.kiosk.draw import REGULAR
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (1920, 1080), "black")
    d = ImageDraw.Draw(img)
    for text, size, y in (("Hydra Sound: center against front", 80, 400), (f"The same noise on front left, center and front right. {label}", 44, 540), ("Receiver on Straight. Keep it playing until Hydra says it is done.", 44, 610)):
        font = _font(size, REGULAR)
        d.text(((1920 - font.getlength(text)) / 2, y), text, font=font, fill="white")
    img.save(path)


def make(folder: Path, sound: str) -> Path:
    """Takes some seconds the first time. Raises ``ClipError`` with the reason."""
    label, encode = SOUNDS[sound]
    target = folder / FOLDER / f"hydra-center-front-{sound}.mkv"
    if target.is_file():
        return target
    if tools.missing():
        raise ClipError("The program ffmpeg is missing. Install it on the page Lip Sync (iPhone).")
    target.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="clip_", dir=target.parent) as tmp:
        work = Path(tmp)
        _card(work / "card.png", label)
        with wave.open(str(work / "a.wav"), "wb") as w:
            w.setnchannels(6)
            w.setsampwidth(2)
            w.setframerate(SR)
            w.writeframes((noise() * 32767).round().astype("<i2").tobytes())
        _ffmpeg(
            "-loop", "1", "-framerate", "24000/1001", "-i", str(work / "card.png"), "-i", str(work / "a.wav"), "-map", "0:v", "-map", "1:a",
            "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p", *encode, "-metadata:s:a:0", "language=eng", "-t", str(LENGTH_S), out=work / "out.mkv",
        )  # fmt: skip
        os.replace(work / "out.mkv", target)
    return target
