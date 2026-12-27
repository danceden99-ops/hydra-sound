"""How long does a box need for MIMO-EQ? Plays nothing and changes nothing; music can go on.

1. Finds filters for an invented room, once with 3 and once with 7 microphone places, in the same
   low-priority process that Hydra uses.
2. Runs CamillaDSP by itself, from memory to memory, with the planned outputs at 96 kHz: without and with the
   MIMO-EQ filters. The processor time it takes says how much of one core it needs while music plays.

Run on the box: sudo /opt/hydrasound/venv/bin/python /opt/hydrasound/scripts/mimo_speed_test.py
"""

from __future__ import annotations

import json
import os
import resource
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

import numpy as np
import yaml

RATE, SECONDS = 96000, 30
FIR_TAPS, MIMO_TAPS = 65536, 28800  # a long Room EQ; 300 ms for MIMO-EQ


def room(places: int):
    """Five subs and two main speakers with room modes that differ from place to place."""
    from app.measure import mimo
    from app.measure.optimizer import Grid

    grid, rng = Grid(12000.0), np.random.default_rng(5)
    f = grid.f

    def speaker(ms: float, gain: float, top: float, turn) -> np.ndarray:
        h = np.exp(-2j * np.pi * f * ms / 1000)
        for mode, tau, strength in ((22.0, 0.4, 0.4), (31.0, 0.35, 0.5), (44.0, 0.3, -0.4), (66.0, 0.2, 0.3)):
            w = 1 / tau
            h = h + strength * turn[int(mode) % 7] * h * (mode * w) / (mode**2 - f**2 + 1j * f * w)
        return gain * h / (1 + (1j * f / top) ** 4)

    names, out = ("svs_left", "svs_right", "hsu_left", "hsu_right", "rear"), []
    for i in range(places):
        turn = 1 + 0.5 * rng.standard_normal(7) * (i > 0)
        subs = {n: speaker(8 + k + 0.3 * i, 1.0, 400.0, np.roll(turn, k)) for k, n in enumerate(names)}
        mains = tuple(speaker(8 + 0.2 * i, 1.0, 1e4, np.roll(turn, 5 + c)) * (1j * f / 80) ** 4 / (1 + (1j * f / 80) ** 4) for c in (0, 1))
        low = 1 / (1 + (1j * f / 80) ** 4)
        now = tuple(mains[c] + low * sum(subs[n] * (0.5 if n == "rear" else 0.7) for n in names) for c in (0, 1))
        out.append(mimo.Place(f"p{i}", 2.0 if i == 0 else 1.0, subs, mains, mains, now))
    half = lambda n: (0.5, 0.5) if n == "rear" else (0.7, 0.7) if n.startswith("hsu") else (1.0, 0.0) if n.endswith("left") else (0.0, 1.0)
    sources = [mimo.Source(n, *half(n), side=n[4:] if n.startswith("svs") else "", boost_db=0.0 if n == "rear" else 3.0, now=np.array([part * low for part in half(n)])) for n in names]
    return grid, out, sources


def search(places: int) -> None:
    from app.measure import mimo_job

    with tempfile.TemporaryDirectory() as tmp:
        mimo_job.pack(Path(tmp) / "in.npz", *room(places), 30.0, "normal", 0.0)
        threads = dict.fromkeys(("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS"), str(mimo_job.CORES))
        began, shown = time.monotonic(), -1
        with subprocess.Popen([sys.executable, "-m", "app.measure.mimo_job", tmp], stdout=subprocess.PIPE, cwd=BACKEND, env={**os.environ, **threads}, text=True) as proc:
            for line in proc.stdout:
                done = int(100 * json.loads(line)["done"])
                if done // 10 > shown:
                    shown = done // 10
                    print(f"   {done:3d}% after {time.monotonic() - began:4.0f} s", flush=True)
        if proc.returncode:
            sys.exit("The search ended with an error (above).")
        print(f"   {places} places: {time.monotonic() - began:.0f} seconds", flush=True)


def camilla(folder: Path, mimo: bool) -> float:
    """Processor seconds for each second of music."""
    conv = lambda name: {"type": "Conv", "parameters": {"type": "Wav", "filename": str(folder / name), "channel": 0}}
    outs, spare = 14, 14
    straight = [{"dest": ch, "sources": [{"channel": ch % 2, "gain": 0, "inverted": False}]} for ch in range(outs)]
    filters = {"room": conv("room.wav"), "low": {"type": "BiquadCombo", "parameters": {"type": "LinkwitzRileyLowpass", "order": 4, "freq": 80}}}
    filters |= {f"eq{i}": {"type": "Biquad", "parameters": {"type": "Peaking", "freq": 40 + 20 * i, "gain": -2, "q": 3}} for i in range(5)}
    pipeline = [{"type": "Mixer", "name": "route"}]
    mixers = {"route": {"channels": {"in": 2, "out": outs}, "mapping": straight}}
    if mimo:
        wide = outs + 8  # four front subs, each from left and right; the rear one's two are on its own channels
        mixers["route"] = {"channels": {"in": 2, "out": wide}, "mapping": straight + [{"dest": spare + i, "sources": [{"channel": i % 2, "gain": 0, "inverted": False}]} for i in range(8)]}
        filters["mimo"] = conv("mimo.wav")
        pipeline += [{"type": "Filter", "channels": [ch], "names": ["mimo"]} for ch in (*range(spare, wide), 12, 13)]
        sums = [{"dest": ch, "sources": [{"channel": c, "gain": 0, "inverted": False} for c in ((spare + 2 * (ch - 2), spare + 2 * (ch - 2) + 1) if 2 <= ch < 6 else (ch,))]} for ch in range(outs)]
        mixers["sum"] = {"channels": {"in": wide, "out": outs}, "mapping": sums}
        pipeline.append({"type": "Mixer", "name": "sum"})
    for ch in range(8):
        pipeline.append({"type": "Filter", "channels": [ch], "names": ["room", "low", *(f"eq{i}" for i in range(5))]})
    config = {
        "devices": {"samplerate": RATE, "chunksize": 2048, "capture": {"type": "Stdin", "channels": 2, "format": "S32_LE"}, "playback": {"type": "Stdout", "channels": outs, "format": "S32_LE"}},
        "mixers": mixers, "filters": filters, "pipeline": pipeline,
    }  # fmt: skip
    path = folder / "config.yml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    with (folder / "music.raw").open("rb") as music:
        res = subprocess.run([find(), "-l", "error", str(path)], stdin=music, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False, preexec_fn=lambda: os.nice(10))
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    if res.returncode:
        sys.exit(f"CamillaDSP ended with an error: {res.stderr.decode(errors='replace')[-800:]}")
    return (after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime) / SECONDS


def find() -> str:
    found = shutil.which("camilladsp") or next((p for p in ("/usr/local/bin/camilladsp", "/opt/hydrasound/bin/camilladsp") if Path(p).is_file()), "")
    return found or sys.exit("camilladsp was not found.")


def main() -> None:
    from app.audio.eq import _write_float32_wav

    model = Path("/proc/device-tree/model")
    print(f"MIMO-EQ speed test on {model.read_text().strip(chr(0)) if model.is_file() else 'this computer'}. Nothing is played.\n")
    print("1. Load while music plays (CamillaDSP by itself)", flush=True)
    rng = np.random.default_rng(1)
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (rng.standard_normal((RATE * SECONDS, 2)) * 2**26).astype("<i4").tofile(folder / "music.raw")
        for name, taps in (("room.wav", FIR_TAPS), ("mimo.wav", MIMO_TAPS)):
            _write_float32_wav(folder / name, rng.standard_normal(taps) * np.exp(-np.arange(taps) / 4000) * 0.01, RATE)
        plain, filtered = camilla(folder, False), camilla(folder, True)
    print(f"   without MIMO-EQ: {plain:.1%} of one core\n   with MIMO-EQ:    {filtered:.1%} of one core\n")
    print("2. Finding the filters", flush=True)
    for places in (3, 7):
        search(places)
    print("\nDone. Copy everything above into the chat.")


if __name__ == "__main__":
    main()
