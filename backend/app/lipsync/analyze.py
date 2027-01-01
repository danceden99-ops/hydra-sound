"""From a phone video of the test clip: how early or late the sound is, for every start of the clip.

``offset = flash - sound`` in milliseconds: positive = sound early, negative = sound late.

*The flash.* At 60 frames a second a frame lasts 16.7 ms, which is too coarse. But the flashes come at uneven
steps, so each one begins at another moment within a frame, and the brightness of the first and last frame
says where. Phones overexpose the white screen and the screen fades out slowly, so the phone's exposure time,
the overexposure and the fading are fitted to the recording together.

*The sound.* The recording around each flash is compared with the clip's own sound. Any sound will do that
does not repeat itself within half a second, so an untouched Atmos or DTS track can be used.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from app.lipsync import tools
from app.lipsync.clips import RATES, SR, Rate

LEAST_FPS = 50.0
LEAST_FLASHES = 6  # of the 12 in one start
NEW_START_S = 6.0  # flashes further apart than this belong to two starts
WINDOW_S = 0.75  # sound compared, each side of a flash
SEARCH_S = 0.45  # the largest offset that is found
BAND = (250.0, 400.0, 5000.0, 7000.0)  # Hz: rising edge, falling edge of what is compared
EXPOSURES = (0.03, 0.12, 0.25, 0.37, 0.5, 0.65, 0.8, 1.0)  # of a frame
GAINS = (1.0, 1.25, 1.6, 2.0, 3.0, 5.0, 8.0)  # overexposure
TAILS_MS = (0.0, 2.0, 4.0, 6.0, 9.0, 13.0)  # how long the screen fades out

Tell = Callable[[str, float], None]


class AnalysisError(ValueError):
    """The recording cannot be used; the text says why and what to do."""


@dataclass
class Start:
    """One start of the clip."""

    ms: float
    spread_ms: float  # of the flashes
    flashes: int
    at_s: float  # first flash, in the recording
    front_ms: float | None = None  # Hydra's own clip: front left and center take turns
    center_ms: float | None = None


@dataclass
class Result:
    starts: list[Start]
    fps: float
    dropped: int
    exposure_ms: float
    plus_minus_ms: float  # how well the flashes could be placed
    warnings: list[str] = field(default_factory=list)


def _check_rate(dt: float) -> None:
    if dt <= 0 or 1 / dt < LEAST_FPS:
        raise AnalysisError(f"This video has {1 / dt if dt > 0 else 0:.0f} pictures a second. It must be 60. On the iPhone: Settings, Camera, Record Video, 1080p at 60 fps, and Auto FPS off.")


# ------------------------------------------------------------------------------------------- the picture


def brightness(y: np.ndarray) -> np.ndarray:
    """Picture levels (0 to 1) as light: black = 0, the white of the clip = 1."""
    lo, hi = float(np.percentile(y, 10)), float(np.percentile(y, 99.5))
    if hi - lo < 0.06:
        raise AnalysisError("No white flashes were found. Point the phone so that the screen fills the picture, and record until the last flash.")
    return np.clip((y.astype(float) - lo) / (hi - lo), 0.0, 1.0) ** 2.2


def find_flashes(t: np.ndarray, z: np.ndarray, dt: float, hold: float) -> np.ndarray:
    """Index of the first bright frame of every short flash."""
    up = z > 0.25
    edges = np.flatnonzero(np.diff(up.astype(np.int8)))
    rises = [int(i) + 1 for i in edges if up[i + 1]]
    found = []
    for i in rises:
        k = i
        while k < len(up) and up[k]:
            k += 1
        if (k - i) * dt < 3 * hold and i >= 3 and k < len(up) - 3:
            found.append(i)
    return np.array(found, dtype=int)


def _phone_model(exposure: float, gain: float, tail: float, since: np.ndarray, dt: float, hold: float) -> np.ndarray:
    """Brightness of a frame that begins ``since`` seconds after a flash does."""

    def lit(x):  # light collected up to x after the start of the flash
        on = np.clip(x, 0, hold)
        out = np.clip(x - hold, 0, tail)
        return on + (out - out**2 / (2 * tail) if tail else 0.0)

    e = exposure * dt
    return np.minimum(1.0, gain * (lit(since + e) - lit(since)) / e)


def place_starts(t: np.ndarray, z: np.ndarray, groups: list[tuple[np.ndarray, np.ndarray]], dt: float, hold: float) -> tuple[list[np.ndarray], float, float]:
    """The flashes of every start, when they follow the clip's schedule.

    ``groups``: for each start the rough times of its flashes, and the same flashes in the clip. Only one time is
    looked for per start, and the phone's three properties for all of them: with up to 12 flashes at different
    moments within a frame that leaves little open.
    Returns (flash times per start, exposure time, +/- what stays open), in s."""
    shifts = np.arange(-1.7, 1.7, 0.03) * dt
    views = []
    for rough, clip in groups:
        begin = float(np.median(rough - clip))
        near = np.searchsorted(t, clip + begin)
        idx = np.clip(near[:, None] + np.arange(-4, 6 + int(hold / dt)), 0, len(t) - 1)
        seen = z[idx]
        views.append((begin, t[idx] - (clip + begin)[:, None], np.minimum(1.0, seen / np.maximum(seen.max(1, keepdims=True), 1e-6))))

    def fit(e, gain, tail):
        total, best = 0.0, []
        for begin, since, seen in views:
            q = (_phone_model(e, gain, tail, since[None] - shifts[:, None, None], dt, hold) - seen[None]) ** 2
            worst_out = np.sort(q.sum(2), 1)[:, : max(3, q.shape[1] - 1)].sum(1)  # one spoiled flash does no harm
            k = int(worst_out.argmin())
            total += float(worst_out[k])
            best.append(begin + shifts[k])
        return total, best

    tries = [(*fit(e, g, x / 1000), e, g, x) for e in EXPOSURES for g in GAINS for x in TAILS_MS]
    least = min(x[0] for x in tries)
    cells = sum(v[2].shape[0] for v in views)
    good = [x for x in tries if x[0] <= least * 1.3 + cells * 2e-4]
    weight = np.array([1 / (x[0] + cells * 2e-4) for x in good])
    begins = np.array([x[1] for x in good])
    mean = (begins * weight[:, None]).sum(0) / weight.sum()
    open_s = float(np.abs(begins - mean).mean(1).max())
    return [clip + b for (_, clip), b in zip(groups, mean, strict=True)], float((np.array([x[2] for x in good]) * weight).sum() / weight.sum() * dt), max(0.002, open_s)


# --------------------------------------------------------------------------------------------- the sound


def _weights(n: int) -> np.ndarray:
    f = np.fft.rfftfreq(n, 1 / SR)
    a, b, c, d = BAND
    return np.clip((f - a) / (b - a), 0, 1) * np.clip((d - f) / (d - c), 0, 1)


def compare(piece: np.ndarray, ref: np.ndarray, pad: int) -> tuple[int, float] | None:
    """(where ``ref`` first arrives in ``piece``, how clearly), or None. ``piece`` is ``pad`` longer on both sides."""
    n = 1 << (len(piece) + len(ref)).bit_length()
    c = np.fft.rfft(piece, n) * np.conj(np.fft.rfft(ref, n)) * _weights(n)
    size = np.abs(c)
    if not size.max():
        return None
    c /= np.sqrt(size) + 1e-5 * np.sqrt(size.max())  # every tone counts about the same: a sharper peak
    z = np.zeros(n, complex)
    z[0], z[1 : n // 2] = c[0], 2 * c[1 : n // 2]
    e = np.abs(np.fft.ifft(z))[: 2 * pad]
    peak, floor = float(e.max()), float(np.median(e))
    if peak < 8 * floor:
        return None
    first = np.flatnonzero((e[1:-1] >= e[:-2]) & (e[1:-1] > e[2:]) & (e[1:-1] > 0.6 * peak))  # not a louder echo
    return (int(first[0]) + 1, peak / max(floor, 1e-12)) if len(first) else None


def sound_offset(sound: np.ndarray, ref: np.ndarray, at_ref: float, at: float) -> float | None:
    """ms from the sound that belongs to a flash at ``at_ref`` in the clip to the flash, seen at ``at``."""
    half, pad = int(WINDOW_S * SR), int(SEARCH_S * SR)
    r, c = round(at_ref * SR), round(at * SR)
    a, b = max(0, r - half), min(len(ref), r + half)
    lo, hi = c - (r - a) - pad, c + (b - r) + pad
    if lo < 0 or hi > len(sound) or b - a < half:
        return None
    hit = compare(np.asarray(sound[lo:hi], float), np.asarray(ref[a:b], float), pad)
    if hit is None:
        return None
    return ((r / SR - at_ref) - (hit[0] - pad) / SR - (c / SR - at)) * 1000


def suitable(ref: np.ndarray, rate: Rate) -> bool:
    """Is there sound around the flashes, and can its moments be told apart?"""
    good = 0
    pad, half = int(SEARCH_S * SR), int(WINDOW_S * SR)
    for f in rate.flash_times():
        r = round(f * SR)
        piece = np.asarray(ref[max(0, r - half - pad) : r + half + pad], float)
        if len(piece) < 2 * (half + pad) or np.sqrt(np.mean(piece[pad : pad + 2 * half] ** 2)) < 1e-4:
            continue
        hit = compare(piece, piece[pad : pad + 2 * half], pad)
        good += bool(hit and abs(hit[0] - pad) <= SR // 1000 and hit[1] > 12)
    return good >= 9


# ------------------------------------------------------------------------------------------ one recording


def _match(times: np.ndarray, schedule: np.ndarray) -> tuple[int, float, float]:
    """Lay the clip's schedule over some flashes: (how many fit, where the clip began, rms of the rest in s)."""
    best = (0, 0.0, 1.0)
    for x in times:
        for f in schedule:
            begin = x - f
            away = np.abs(times[:, None] - schedule - begin).min(1)
            fit = away[away < 0.03]
            score = (len(fit), begin, float(np.sqrt(np.mean(fit**2))))
            if score[0] > best[0] or (score[0] == best[0] and score[2] < best[2]):
                best = score
    return best


def measure(t: np.ndarray, y: np.ndarray, sound: np.ndarray, ref: np.ndarray, rate: Rate, *, own: bool = False) -> Result:
    """``t``/``y``: time and brightness of every frame. ``sound``, ``ref``: recording and clip at 48 kHz, both
    starting at time 0. ``own``: Hydra's own clip, where front left and center take turns."""
    if len(t) < 100:
        raise AnalysisError("This video is too short.")
    dt = float(np.median(np.diff(t)))
    _check_rate(dt)
    hold, schedule = rate.hold_s, np.array(rate.flash_times())
    z = brightness(y)
    first = find_flashes(t, z, dt, hold)
    if len(first) < LEAST_FLASHES:
        raise AnalysisError(f"Only {len(first)} flashes were found. Record from the white picture until after the last flash, with the screen filling the picture.")
    groups: list[list[float]] = []
    for x in t[first]:
        if not groups or x - groups[-1][-1] > NEW_START_S:
            groups.append([])
        groups[-1].append(float(x))
    matched, uneven = [], 0
    for group in groups:
        g = np.array(group)
        fits, begin, rms = _match(g, schedule)
        if fits < len(g) or rms > 1.1 * dt / 2:
            for r in RATES.values():
                fits_r, _, rms_r = _match(g, np.array(r.flash_times()))
                if r is not rate and fits_r >= max(fits, LEAST_FLASHES) and rms_r < rms / 2:
                    raise AnalysisError(f"This looks like the {r.label} clip. Choose the clip that was played.")
        if fits < LEAST_FLASHES:
            continue
        uneven += rms > 1.1 * dt / 2
        k = np.abs(g[:, None] - schedule - begin).argmin(1)
        keep = np.abs(schedule[k] + begin - g) < 0.03
        matched.append((g[keep], k[keep]))
    if not matched:
        raise AnalysisError("The flashes do not follow the clip's pattern. Choose the clip that was played, and record until after the last flash.")
    placed, exposure, open_s = place_starts(t, z, [(g, schedule[k]) for g, k in matched], dt, hold)

    starts, silent = [], 0
    for (_, which), times in zip(matched, placed, strict=True):
        values = [(k, v) for k, x in zip(which, times, strict=True) if (v := sound_offset(sound, ref, float(schedule[k]), float(x))) is not None]
        ms = np.array([v for _, v in values])
        if len(ms):  # a passing noise can spoil a flash
            values = [v for v in values if abs(v[1] - np.median(ms)) < 25]
            ms = np.array([v for _, v in values])
        if len(ms) < LEAST_FLASHES:
            silent += 1
            continue
        sides = [[v for k, v in values if k % 2 == s] for s in (0, 1)]
        front, center = (round(float(np.mean(s)), 1) if own and len(s) >= 3 else None for s in sides)
        starts.append(Start(round(float(np.mean(ms)), 1), round(float(np.std(ms)), 1), len(ms), round(float(times[0]), 2), front, center))
    if not starts:
        raise AnalysisError("The flashes are there, but not the sound of this clip. Turn the volume up a little, or choose the clip that was played.")

    res = Result(starts, round(1 / dt, 2), int((np.diff(t) > 1.5 * dt).sum()), round(exposure * 1000, 1), round(open_s * 1000, 1))
    if silent:
        res.warnings.append(f"{silent} of {len(matched)} starts left out: the sound could not be recognised.")
    if uneven:
        res.warnings.append("The flashes came unevenly. The screen probably did not run at the clip's frame rate.")
    if res.dropped > len(t) * 0.01:
        res.warnings.append(f"The phone left out {res.dropped} pictures. Close other apps on it, or let it cool down.")
    return res


# --------------------------------------------------------------------------------------- reading the files


def _run(cmd: list[str]) -> bytes:
    done = subprocess.run(cmd, capture_output=True, check=False)
    if done.returncode:
        raise AnalysisError(f"The file could not be read: {done.stderr.decode(errors='replace').strip().splitlines()[-1:] or ['unknown error']}".replace("['", "").replace("']", ""))
    return done.stdout


def probe(path: Path) -> dict:
    raw = _run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)])
    return json.loads(raw or b"{}")


def _audio(path: Path, index: int, channels: str) -> np.ndarray:
    """One stream as mono at 48 kHz; sample 0 is time 0 of the file."""
    return np.frombuffer(
        _run(tools.command("-threads", tools.THREADS, "-i", str(path), "-map", f"0:{index}", "-af", f"aresample={SR}:first_pts=0,{channels}", "-f", "f32le", out=tools.PIPE)), np.float32
    )


def load_clip(path: Path) -> np.ndarray:
    """The clip's sound: front left, front right and center together."""
    stream = next((s for s in probe(path).get("streams", []) if s["codec_type"] == "audio"), None)
    if stream is None:
        raise AnalysisError("The clip has no sound.")
    n = int(stream.get("channels") or 2)
    mix = "+".join(f"c{i}" for i in range(min(n, 3)))
    return _audio(path, int(stream["index"]), f"pan=mono|c0={mix}")


def load_recording(path: Path, tell: Tell | None = None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(time of every frame, its brightness, the sound). Only the middle of the picture is looked at."""
    info = probe(path)
    streams = info.get("streams", [])
    video = next((s for s in streams if s["codec_type"] == "video"), None)
    # Newer iPhones add a second sound track in a format that ffmpeg does not know.
    audio = next((s for s in streams if s["codec_type"] == "audio" and s.get("codec_name") not in (None, "unknown")), None)
    if video is None or audio is None:
        raise AnalysisError("This is not a video with sound.")
    v = int(video["index"])
    raw = _run(["ffprobe", "-v", "error", "-select_streams", str(v), "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(path)]).decode()
    pts = np.sort(np.array([float(x) for x in raw.replace(",", " ").split() if x != "N/A"]))
    if len(pts) < 100:
        raise AnalysisError("This video is too short.")
    _check_rate(float(np.median(np.diff(pts))))  # before the slow part
    y = _picture(path, v, len(pts), tell)
    n = min(len(pts), len(y))
    # ffmpeg moves everything so that the file starts at 0.
    return pts[:n] - float(info.get("format", {}).get("start_time") or 0), y[:n], _audio(path, int(audio["index"]), "pan=mono|c0=c0")


def _picture(path: Path, index: int, frames: int, tell: Tell | None = None) -> np.ndarray:
    """Brightness of every frame, 0 to 1. Only the middle of the picture is looked at."""
    size = 4 * 4 * 2
    cmd = tools.command("-threads", tools.THREADS, "-i", str(path), "-map", f"0:{index}", "-fps_mode", "passthrough", "-vf", "crop=iw*0.2:ih*0.2,scale=4:4:flags=area,format=gray16le", "-f", "rawvideo", out=tools.PIPE)
    got = bytearray()
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        while block := proc.stdout.read(size * 30):
            got += block
            if tell:
                tell("picture", min(1.0, len(got) / size / frames))
    if proc.returncode or len(got) < size * 100:
        raise AnalysisError("The video could not be read to the end. Copy it from the phone again.")
    return np.frombuffer(bytes(got[: len(got) // size * size]), "<u2").reshape(-1, 16).mean(1) / 65535


def recognise(path: Path) -> Rate | None:
    """The frame rate when this file is a finished test clip, else None. Quick for anything else."""
    video = next((s for s in probe(path).get("streams", []) if s["codec_type"] == "video" and not (s.get("disposition") or {}).get("attached_pic")), None)
    if video is None:
        return None
    up, _, down = str(video.get("avg_frame_rate") or "0/1").partition("/")
    fps = float(up) / float(down or 1) if float(down or 1) else 0.0
    rate = next((r for r in RATES.values() if abs(r.fps - fps) < 0.01), None)
    if rate is None:
        return None
    index = int(video["index"])
    count = len(_run(["ffprobe", "-v", "error", "-select_streams", str(index), "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(path)]).split())
    if abs(count - rate.frames) > 3:
        return None
    lit = _picture(path, index, count) > 0.5
    flashes = [f for f in np.flatnonzero(np.diff(lit.astype(np.int8)) == 1) + 1 if f > rate.fps]
    return rate if [int(f) for f in flashes] == rate.flash_frames() else None


def analyze(recording: Path, clip: Path, rate: Rate, *, own: bool = False, tell: Tell | None = None) -> Result:
    ref = load_clip(clip)
    t, y, sound = load_recording(recording, tell)
    if tell:
        tell("compare", 0.0)
    return measure(t, y, sound, ref, rate, own=own)
