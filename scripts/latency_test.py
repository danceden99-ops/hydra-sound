"""Measure Hydra Sound's line-in to line-out delay with a second USB interface (a Scarlett Solo).

The Solo plays short chirps and records them. First through one cable (Solo out -> Solo input),
then through Hydra (Solo out -> Hydra input, Hydra output -> Solo input). The difference is Hydra's delay.

Run on the box: sudo /opt/hydrasound/venv/bin/python /opt/hydrasound/scripts/latency_test.py
"""

import argparse
import ctypes as C
import json
import re
import sys
import threading
import time
from pathlib import Path

import numpy as np

# 48 kHz: with two USB interfaces running at once, a Raspberry Pi 5 lost every second USB packet of a
# Scarlett 16i16 at 96 kHz. Hydra's delay in milliseconds is the same at both rates.
RATE, CH, PERIOD = 48000, 2, 480
FIRST, GAP, COUNT, SEARCH = 1.0, 1.0, 6, 0.8  # seconds; chirps and how far after each to look
RUNS = 5


def chirp() -> np.ndarray:
    n = int(0.03 * RATE)
    t = np.arange(n) / RATE
    x = np.sin(2 * np.pi * (300 * t + (6000 - 300) / (2 * 0.03) * t * t))
    fade = int(0.002 * RATE)
    ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(fade) / fade)
    x[:fade] *= ramp
    x[-fade:] *= ramp[::-1]
    return x


def stimulus(level_db: float) -> np.ndarray:
    out = np.zeros((int((FIRST + GAP * COUNT) * RATE), CH), dtype=np.int32)
    burst = (chirp() * 10 ** (level_db / 20) * (2**31 - 1)).astype(np.int32)
    for i in range(COUNT):
        p = int((FIRST + GAP * i) * RATE)
        out[p : p + len(burst)] = burst[:, None]  # both outputs, so either cable works
    return out


def find_card(name: str) -> str:
    cards = Path("/proc/asound/cards").read_text()
    for line in cards.splitlines():
        m = re.match(r"\s*(\d+)\s+\[.*?\]:\s*(.*)", line)
        if m and name.lower() in m.group(2).lower():
            return f"hw:{m.group(1)},0"
    sys.exit(f"No sound card with '{name}' in its name. Cards:\n" + cards)


def play_and_record(device: str, out: np.ndarray) -> np.ndarray:
    a = C.CDLL("libasound.so.2")
    a.snd_strerror.restype = C.c_char_p
    for f in (a.snd_pcm_writei, a.snd_pcm_readi):
        f.restype = C.c_long
        f.argtypes = [C.c_void_p, C.c_void_p, C.c_ulong]

    def check(code: int, what: str) -> int:
        if code < 0:
            raise RuntimeError(f"{what}: {a.snd_strerror(int(code)).decode()}")
        return code

    play, cap = C.c_void_p(), C.c_void_p()
    try:
        for handle, stream in ((play, 0), (cap, 1)):
            check(a.snd_pcm_open(C.byref(handle), device.encode(), stream, 0), "open " + device)
            # S32_LE, interleaved, no resampling, 0.5 s buffer
            check(a.snd_pcm_set_params(handle, 10, 3, CH, RATE, 0, 500000), "setup " + device)
        data = np.ascontiguousarray(out)
        rec = np.zeros_like(data)
        sent = [0]

        def write(limit: int) -> None:
            while sent[0] < limit:
                n = min(PERIOD, limit - sent[0])
                done = check(a.snd_pcm_writei(play, data[sent[0] :].ctypes.data_as(C.c_void_p), n), "playback")
                sent[0] += done

        write(PERIOD * 10)  # fill 0.1 s before the start
        # Started one straight after the other. The small difference shows up as the spread between runs.
        check(a.snd_pcm_start(cap), "start recording")
        if a.snd_pcm_state(play) != 3:  # not already running
            check(a.snd_pcm_start(play), "start playback")
        failed = []

        def feed() -> None:
            try:
                write(len(data))
            except RuntimeError as exc:
                failed.append(exc)

        t = threading.Thread(target=feed)
        t.start()
        got = 0
        try:
            while got < len(rec):
                done = a.snd_pcm_readi(cap, rec[got:].ctypes.data_as(C.c_void_p), min(PERIOD, len(rec) - got))
                if done < 0:
                    time.sleep(0.05)  # let a playback error arrive first
                    why = f"; playback also failed ({failed[0]})" if failed else ""
                    check(done, f"recording stopped after {got / RATE:.2f} s (state {a.snd_pcm_state(cap)}){why}")
                got += done
        finally:
            t.join()
        if failed:
            raise failed[0]
        return rec
    finally:
        for handle in (play, cap):
            if handle:
                a.snd_pcm_close(handle)


def analyse(rec: np.ndarray) -> tuple[float, float, int, int]:
    """Delay in ms (median over the chirps), the recorded peak in dBFS, the input used, and how many
    chirps were lost. A chirp far quieter than the others is a lost one: what is left in its place is
    the measuring interface faintly hearing itself."""
    x = rec.astype(np.float64) / 2**31
    channel = int(np.argmax(np.abs(x).max(axis=0)))
    y = x[:, channel]
    peak = 20 * np.log10(np.abs(y).max() + 1e-12)
    ref = chirp()
    size = 1 << int(np.ceil(np.log2(len(y) + len(ref))))
    corr = np.abs(np.fft.irfft(np.fft.rfft(y, size) * np.conj(np.fft.rfft(ref, size)), size))
    found = []
    for i in range(COUNT):
        p = int((FIRST + GAP * i) * RATE)
        window = corr[p : p + int(SEARCH * RATE)]
        best = int(np.argmax(window))
        if window[best] > 12 * np.sqrt(np.mean(window**2)):
            found.append((window[best], best / RATE * 1000))
    loudest = max((level for level, _ms in found), default=0.0)
    delays = [ms for level, ms in found if level > loudest / 10]  # within 20 dB
    if peak < -70 or len(delays) < COUNT - 2:
        raise RuntimeError(f"the chirps did not come back ({len(delays)} of {COUNT}, recorded peak {peak:.0f} dBFS). Check the cables, gains and Hydra's input and output.")
    if max(delays) - min(delays) > 2:
        raise RuntimeError(f"the delay changed during one run ({min(delays):.2f} to {max(delays):.2f} ms)")
    return float(np.median(delays)), float(peak), channel, COUNT - len(delays)


def measure(device: str, level: float, label: str) -> tuple[float, float] | None:
    out, results = stimulus(level), []
    for run in range(1, RUNS + 1):
        try:
            ms, peak, channel, lost = analyse(play_and_record(device, out))
        except RuntimeError as exc:
            print(f"  run {run}: {exc}")
            continue
        note = "  <- CLIPPING: turn the input gain down" if peak > -1 else "  <- very low: turn the input gain up" if peak < -45 else ""
        print(f"  run {run}: {ms:7.2f} ms   (input {channel + 1}, peak {peak:.0f} dBFS){f', {lost} chirps lost' if lost else ''}{note}")
        results.append(ms)
    if len(results) < 3:
        print(f"  Not enough good runs for '{label}'.")
        return None
    return float(np.median(results)), max(results) - min(results)


def measure_json(device: str, level: float) -> dict:
    out, runs, peaks, error, lost = stimulus(level), [], [], "", 0
    for _run in range(RUNS):
        try:
            ms, peak, _channel, missing = analyse(play_and_record(device, out))
            lost += missing
            runs.append(round(ms, 2))
            peaks.append(round(peak, 1))
        except RuntimeError as exc:
            error = str(exc)
            if not runs and _run >= 1:
                break  # wrong cable or no sound: no use trying five times
    if len(runs) < 3:
        return {"ok": False, "error": error or "not enough good measurements", "runs": runs}
    return {"ok": True, "ms": float(np.median(runs)), "spread_ms": round(max(runs) - min(runs), 2), "peak_db": max(peaks), "runs": runs, "lost": lost}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--card", default="Solo", help="part of the measuring card's name (default: Solo)")
    p.add_argument("--level", type=float, default=-20.0, help="chirp level in dBFS (default: -20)")
    p.add_argument("--json", metavar="DEVICE", help="one measurement on this ALSA device, printed as JSON (used by the web page)")
    args = p.parse_args()
    level = min(args.level, -6.0)
    if args.json:
        print(json.dumps(measure_json(args.json, level)))
        return
    device = find_card(args.card)
    print(f"Measuring with {device}, chirps at {level:.0f} dBFS.\n")
    input("STEP 1 (baseline): connect one cable from a Solo OUTPUT to the Solo's 1/4\" INPUT. Press Enter. ")
    base = None
    while base is None:
        base = measure(device, level, "baseline")
        if base is None and input("Fix it and press Enter to retry, or q to quit: ") == "q":
            return
    print(f"  Baseline {base[0]:.2f} ms (runs differ by {base[1]:.2f} ms)\n")
    print("STEP 2: Solo OUTPUT -> Hydra INPUT, and Hydra OUTPUT -> Solo 1/4\" INPUT.")
    summary = []
    while True:
        label = input("\nSet Hydra's latency mode, type a name for this test (e.g. standard), or q to quit: ").strip()
        if label.lower() == "q":
            break
        res = measure(device, level, label)
        if res:
            line = f"{label}: Hydra adds {res[0] - base[0]:.2f} ms  (about +/- {(res[1] + base[1]) / 2 + 0.05:.2f} ms)"
            summary.append(line)
            print("  " + line)
    print("\nResults\n" + "\n".join(summary or ["(none)"]))


if __name__ == "__main__":
    main()
