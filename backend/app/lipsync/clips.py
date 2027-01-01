"""The test clips: a white card, then 12 white flashes with a sound on each.

The flashes come at steps of about 1.9 s that are not whole pictures of a 60 Hz phone, so that each one starts
at another moment within the phone's pictures (see ``analyze.py``).

Hydra makes its own sound (chirps, front left and center in turn) in formats it can encode. Atmos, TrueHD and
DTS cannot be encoded here: for those the user gives a sound file, and its track is copied in untouched.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from app.lipsync import tools
from app.system.safe_file import write_safely

logger = logging.getLogger(__name__)

SR = 48000
FLASHES = 12
CARD_S, FIRST_S, AFTER_S = 16, 18, 3  # the white card, the first flash, what follows the last flash
MAX_CLIPS = 24


@dataclass(frozen=True)
class Rate:
    id: str
    label: str
    exact: str  # for ffmpeg
    fps: float
    hold: int  # pictures a flash lasts
    steps: tuple[int, int]  # pictures from flash to flash, in turn

    def flash_frames(self) -> list[int]:
        frames = [round(FIRST_S * self.fps)]
        for i in range(FLASHES - 1):
            frames.append(frames[-1] + self.steps[i % 2])
        return frames

    def flash_times(self) -> list[float]:
        return [f / self.fps for f in self.flash_frames()]

    @property
    def hold_s(self) -> float:
        return self.hold / self.fps

    @property
    def frames(self) -> int:
        return self.flash_frames()[-1] + int(AFTER_S * self.fps)

    @property
    def length_s(self) -> float:
        return self.frames / self.fps


RATES = {
    "24": Rate("24", "23.976 fps", "24000/1001", 24000 / 1001, 2, (45, 46)),
    "30": Rate("30", "29.97 fps", "30000/1001", 30000 / 1001, 2, (57, 58)),
    "60": Rate("60", "59.94 fps", "60000/1001", 60000 / 1001, 5, (113, 114)),
}
# What Hydra can encode itself: label, ffmpeg options.
SOUNDS = {
    "dd": ("Dolby Digital", ["-c:a", "ac3", "-b:a", "448k"]),
    "ddp": ("Dolby Digital Plus", ["-c:a", "eac3", "-b:a", "640k"]),
    "pcm": ("PCM", ["-c:a", "pcm_s16le"]),
}


class ClipError(ValueError):
    """The clip cannot be made; the text says why."""


missing_tools = tools.missing


def chirp(up: bool = True, seconds: float = 0.03, peak: float = 0.125) -> np.ndarray:
    """A short sweep between 500 and 3000 Hz, at most -18 dBFS."""
    n = int(SR * seconds)
    t, k = np.arange(n) / SR, math.log(3000 / 500) / seconds
    tone = peak * np.sin(2 * math.pi * 500 * (np.exp(k * t) - 1) / k) * 0.5 * (1 - np.cos(2 * math.pi * np.arange(n) / (n - 1)))
    return tone if up else tone[::-1]


def own_sound(rate: Rate) -> np.ndarray:
    """5.1: flashes 1, 3, 5... from front left, 2, 4, 6... from the center."""
    a = np.zeros((int(rate.length_s * SR) + SR, 6))
    for i, at in enumerate(rate.flash_times()):
        tone, s = chirp(i % 2 == 0), round(at * SR)
        a[s : s + len(tone), 0 if i % 2 == 0 else 2] += tone
    return a


def card(path: Path, title: str, rate: Rate, sound: str) -> None:
    """The white picture at the start: the phone settles its brightness on it."""
    from PIL import Image, ImageDraw

    from app.kiosk.draw import BOLD, REGULAR

    img = Image.new("RGB", (1920, 1080), "white")
    d = ImageDraw.Draw(img)
    lines = [
        (title, 120, BOLD, 130), ("LOCK THE PHONE NOW", 96, BOLD, 390), ("Press and hold on this white picture", 56, REGULAR, 540),
        ("until AE/AF LOCK shows", 56, REGULAR, 615), (f"Hydra Sound lip-sync test    {rate.label}    {sound}", 46, REGULAR, 800),
    ]  # fmt: skip
    for text, size, weight, y in lines:
        font = _font(size, weight)
        while font.getlength(text) > 1800 and size > 20:
            size -= 4
            font = _font(size, weight)
        d.text(((1920 - font.getlength(text)) / 2, y), text, font=font, fill="black")
    img.save(path)


def _font(size: int, weight: str):
    from PIL import ImageFont

    from app.kiosk.draw import FONTS

    return ImageFont.truetype(str(FONTS / f"IBMPlexSans-{weight}.ttf"), size, layout_engine=ImageFont.Layout.BASIC)


def _ffmpeg(*args: str, out: Path) -> None:
    done = subprocess.run(tools.command(*args, out=out), capture_output=True, text=True, check=False)
    if done.returncode:
        logger.error("[lipsync] ffmpeg: %s", done.stderr.strip()[-1500:])
        raise ClipError(f"ffmpeg reported: {(done.stderr.strip().splitlines() or ['no reason'])[-1][:200]}")


def picture(out: Path, folder: Path, rate: Rate, title: str, sound: str, length_s: float) -> None:
    """The picture without sound: 1080p, H.264, which every player can show."""
    card(folder / "card.png", title, rate, sound)
    on = "+".join(f"between(n,{f},{f + rate.hold - 1})" for f in rate.flash_frames())
    graph = (
        f"[0:v][1:v]overlay=enable='lt(n,{round(CARD_S * rate.fps)})':format=yuv420,"
        f"drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:enable='{on}',format=yuv420p[v]"
    )
    _ffmpeg(
        "-f", "lavfi", "-i", f"color=c=black:s=1920x1080:r={rate.exact}:d={length_s:.4f}", "-loop", "1", "-framerate", rate.exact, "-i", str(folder / "card.png"),
        "-filter_complex", graph, "-map", "[v]", "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-profile:v", "high", "-level", "4.2", "-crf", "16", "-g", "24",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-t", f"{length_s:.4f}", out=out,
    )  # fmt: skip


def sound_name(stream: dict) -> str:
    """What the AV receiver will show for this track."""
    codec, profile = str(stream.get("codec_name") or ""), str(stream.get("profile") or "")
    low = profile.lower()
    if codec == "truehd":
        return "TrueHD Atmos" if "atmos" in low else "TrueHD"
    if codec == "eac3":
        return "DD+ Atmos" if "atmos" in low else "Dolby Digital Plus"
    if codec == "ac3":
        return "Dolby Digital"
    if codec == "dts":
        return "DTS:X" if "dts:x" in low or "dts-x" in low else profile or "DTS"
    if codec.startswith("pcm_"):
        return "PCM"
    return codec.upper() or "Unknown"


def sound_tracks(path: Path) -> list[dict]:
    from app.lipsync.analyze import probe

    return [
        {"index": int(s["index"]), "name": sound_name(s), "channels": int(s.get("channels") or 0), "language": (s.get("tags") or {}).get("language", "")}
        for s in probe(path).get("streams", []) if s.get("codec_type") == "audio" and s.get("codec_name") not in (None, "unknown")
    ]  # fmt: skip


def _save(made: Path, folder: Path, about: dict) -> dict:
    """Into the clip folder, under a name that says what it is."""
    words = re.sub(r"[^a-z0-9]+", "-", f"{about['rate']}-{about['sound']}".lower().replace("+", " plus").replace(":", "")).strip("-")
    clip_id, n = words, 1
    while (folder / f"{clip_id}.json").exists():
        n += 1
        clip_id = f"{words}-{n}"
    target = folder / f"{clip_id}.mkv"
    shutil.copyfile(made, target.with_suffix(".part"))
    os.replace(target.with_suffix(".part"), target)
    about = {"id": clip_id, "file": f"hydra-lipsync-{clip_id}.mkv", **about, "made_at": time.strftime("%Y-%m-%d %H:%M"), "bytes": target.stat().st_size}
    write_safely(folder / f"{clip_id}.json", json.dumps(about, indent=1))
    return about


def make(folder: Path, rate: Rate, sound: str) -> dict:
    """A clip with Hydra's own chirps."""
    label, encode = SOUNDS[sound]
    with tempfile.TemporaryDirectory(prefix="clip_", dir=folder) as tmp:
        work = Path(tmp)
        picture(work / "v.mkv", work, rate, label, label, rate.length_s)
        with wave.open(str(work / "a.wav"), "wb") as w:
            w.setnchannels(6)
            w.setsampwidth(2)
            w.setframerate(SR)
            w.writeframes((own_sound(rate) * 32767).round().astype("<i2").tobytes())
        _ffmpeg("-i", str(work / "v.mkv"), "-i", str(work / "a.wav"), "-map", "0:v", "-map", "1:a", "-c:v", "copy", *encode, "-metadata:s:a:0", "language=eng", "-t", f"{rate.length_s:.4f}", out=work / "out.mkv")
        return _save(work / "out.mkv", folder, {"rate": rate.id, "sound": label, "own": True})


def make_from(folder: Path, rate: Rate, source: Path, track: int | None, begin_s: float) -> dict:
    """A clip with a track of the user's own file, not re-encoded."""
    from app.lipsync.analyze import AnalysisError, load_clip, suitable

    try:
        tracks = sound_tracks(source)
    except AnalysisError as exc:
        raise ClipError(str(exc)) from exc
    chosen = next((t for t in tracks if track is None or t["index"] == track), None)
    if chosen is None:
        raise ClipError("There is no sound track in this file that Hydra can read.")
    name = chosen["name"]
    with tempfile.TemporaryDirectory(prefix="clip_", dir=folder) as tmp:
        work = Path(tmp)
        seek, src = ["-ss", f"{begin_s:.3f}"] if begin_s > 0 else [], ["-i", str(source)]
        # Jumping ahead in DTS loses the lossless part; reading up to the place does not.
        _ffmpeg(*(src + seek if name.startswith("DTS") else seek + src), "-map", f"0:{chosen['index']}", "-c", "copy", "-t", f"{rate.length_s:.3f}", "-map_metadata", "-1", "-map_chapters", "-1", out=work / "a.mka")
        try:
            ref = load_clip(work / "a.mka")
        except AnalysisError as exc:
            raise ClipError("There is no sound at this place in the file. Choose an earlier start.") from exc
        if len(ref) < (rate.flash_times()[-1] + 0.9) * SR:
            raise ClipError(f"The sound is too short: {len(ref) / SR:.0f} s. It needs {math.ceil(rate.length_s)} s after the chosen start.")
        if not suitable(ref, rate):
            raise ClipError("This sound cannot be used for timing: it is silent, or it repeats itself. Steady noise works best. Try another place in the file.")
        picture(work / "v.mkv", work, rate, name, name, rate.length_s)
        _ffmpeg("-i", str(work / "v.mkv"), "-i", str(work / "a.mka"), "-map", "0:v", "-map", "1:a", "-c", "copy", "-disposition:a:0", "default", "-metadata:s:a:0", "language=eng", "-metadata:s:a:0", f"title={name}", out=work / "out.mkv")
        return _save(work / "out.mkv", folder, {"rate": rate.id, "sound": name, "own": False})


def take_finished(folder: Path, source: Path) -> dict | None:
    """Add a finished test clip as it is. None: this file is not one."""
    from app.lipsync.analyze import load_clip, recognise, suitable

    rate = recognise(source)
    if rate is None:
        return None
    tracks = sound_tracks(source)
    if not tracks or not suitable(load_clip(source), rate):
        return None
    for have in listed(folder):
        if (have["rate"], have["sound"], have["bytes"]) == (rate.id, tracks[0]["name"], source.stat().st_size):
            return have  # the same one again
    if len(listed(folder)) >= MAX_CLIPS:
        raise ClipError("There are too many clips on the box. Delete one first.")
    return _save(source, folder, {"rate": rate.id, "sound": tracks[0]["name"], "own": False})


def listed(folder: Path) -> list[dict]:
    found = []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            about = json.loads(path.read_text(encoding="utf-8"))
            if about["rate"] in RATES and (folder / f"{about['id']}.mkv").is_file() and path.stem == about["id"]:
                found.append(about)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return found


def get(folder: Path, clip_id: str) -> tuple[dict, Path]:
    about = next((c for c in listed(folder) if c["id"] == clip_id), None)
    if about is None:
        raise ClipError("This clip is not on the box any more.")
    return about, folder / f"{about['id']}.mkv"


def delete(folder: Path, clip_id: str) -> None:
    about, path = get(folder, clip_id)
    (folder / f"{about['id']}.json").unlink(missing_ok=True)
    path.unlink(missing_ok=True)
