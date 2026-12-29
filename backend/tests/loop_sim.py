"""A simulated 16i16 for the loop tests: its settings (named as on a real unit), its routing, and cables between its sockets.

Everything of Hydra runs for real: aplay, ALSA with Hydra's plugin, the start script and CamillaDSP. Only the sound card is
a file, from which the recording is made the way the unit's routing would.
"""

from __future__ import annotations

import re
import sys
import threading
import time
from pathlib import Path

import measure_sim as sim
import numpy as np
from app.audio import equipment, interfaces
from app.output import scarlett
from app.system import loop_unit

WRAPPER = """#!{python}
# In place of CamillaDSP: the real one, and a sound card that takes its audio at the pace of a real one.
import os, subprocess, sys, time, yaml
args = sys.argv[1:]
conf = yaml.safe_load(open(next(a for a in args if a.endswith("camilladsp.yml"))))
n = len([f for f in os.listdir("{folder}") if f.startswith("heard") and f.endswith(".raw")])
p, rate = conf["devices"]["playback"], conf["devices"]["samplerate"]
width = p["channels"]
open("{folder}/heard%d.txt" % n, "w").write("%d %d" % (width, rate))
out = open("{folder}/heard%d.raw" % n, "wb", buffering=0)
conf["devices"]["playback"] = dict(type="Stdout", channels=width, format="S32_LE")
yaml.safe_dump(conf, open("{folder}/play%d.yml" % n, "w"))
dsp = subprocess.Popen(["{camilla}", "-s", args[args.index("-s") + 1], "-o", "{folder}/dsp%d.log" % n, "{folder}/play%d.yml" % n], stdout=subprocess.PIPE)
began, frames = None, 0
while block := dsp.stdout.read(1024 * width * 4):
    began = began or time.monotonic()
    out.write(block)
    frames += len(block) // (width * 4)
    time.sleep(max(0.0, (frames - 8192) / rate - (time.monotonic() - began)))
sys.exit(dsp.wait())
"""


def controls() -> dict[str, str]:
    """As Hydra sets a 16i16 up for the planned system, with outputs 1 and 2 in the monitor group."""
    now = {"Clock Source Clock Source": "Internal", "Digital I/O Mode Capture Enum": "ADAT", "Sync Status": "Locked", "Mute Playback Switch": "off", "Master Playback Volume": "0"}
    for n in range(1, 9):
        now[f"Analogue {n} Playback Enum"] = f"PCM {n}"
        now[f"Line {n} Mute Playback Switch"] = "off"
        now[f"ADAT {n} Playback Enum"] = f"PCM {10 + n}"
        for g in ("Main", "Alt"):
            now[f"{g} Group Output {n} Playback Switch"] = "on" if g == "Main" and n <= 2 else "off"
            now[f"{g} Group Output {n} Source Playback Enum"] = f"PCM {n}"
    now |= {"S/PDIF 1 Playback Enum": "PCM 9", "S/PDIF 2 Playback Enum": "PCM 10"}
    inputs = [f"Analogue {n}" for n in range(1, 7)] + ["PCM 1", "PCM 2", "S/PDIF 1", "S/PDIF 2"] + [f"ADAT {n}" for n in range(1, 9)]
    return now | {f"PCM {i + 1} Capture Enum": s for i, s in enumerate(inputs)}


class Card:
    """The unit: controls, what is plugged where, and faults to put in."""

    def __init__(self, monkeypatch, folder: Path) -> None:
        self.now = controls()
        self.folder = folder
        self.cables: dict[str, str] = {}  # input socket -> output socket
        self.gain, self.noise, self.hum, self.bend, self.invert = 0.5, 1e-6, 0.0, 0.0, False
        self.lose = 0  # frames that USB loses
        self.stuck: set[str] = set()  # controls that ignore what they are told
        self.heard: list[tuple[str, float]] = []  # every output socket that ever carried sound, and how loud
        self.wrapper = folder / "camilladsp"
        self.wrapper.write_text(WRAPPER.format(python=sys.executable, folder=folder, camilla=sim.CAMILLA), encoding="utf-8")
        self.wrapper.chmod(0o755)
        monkeypatch.setattr(equipment, "find_card", lambda *_a: 4)
        monkeypatch.setattr(equipment, "read_controls", lambda _c: dict(self.now))
        monkeypatch.setattr(scarlett, "set_control", self.write)
        monkeypatch.setattr(interfaces, "identify", lambda dev: interfaces.CATALOG[0] if "4" in str(dev) else None)
        monkeypatch.setattr(interfaces, "card_number", lambda d: int(m[1]) if (m := re.search(r"hw:(?:CARD=)?(\d+)", d or "")) else None)

    def write(self, _card, name, value, quiet=False, reason="") -> dict:
        if name in self.stuck:
            return {"ok": False, "error": "refused"}
        assert name in self.now, name
        self.now[name] = value
        return {"ok": True}

    # ------------------------------------------------------------ the sound
    def output(self, port: str) -> str:
        """The source that an output socket plays now."""
        n = int(port.split()[-1])
        if port.startswith("Analogue"):
            if self.now[f"Line {n} Mute Playback Switch"] == "on":
                return "Off"
            if self.now[f"Main Group Output {n} Playback Switch"] == "on":
                return self.now[f"Main Group Output {n} Source Playback Enum"]
        return self.now[f"{port} Playback Enum"]

    def _source(self, name: str, played: np.ndarray, rate: int) -> np.ndarray:
        if name.startswith("PCM "):
            n = int(name[4:]) - 1
            return played[:, n] if n < played.shape[1] else np.zeros(len(played), "<i4")
        out = self.cables.get(name)
        rng = np.random.default_rng(1)
        y = np.zeros(len(played))
        if out:
            y = self._source(self.output(out), played, rate).astype(float)
            if out.startswith("S/PDIF"):
                return np.concatenate([np.zeros(7, "<i4"), y[:-7].astype("<i4")])
            y = np.concatenate([np.zeros(90), y[:-90]]) / 2147483648 * self.gain * (-1 if self.invert else 1)
            y = y + self.bend * y**2
        if name.startswith("Analogue"):
            y = y + rng.standard_normal(len(y)) * self.noise + self.hum * np.sin(2 * np.pi * 60 * np.arange(len(y)) / rate)
        return np.clip(y * 2147483648, -2147483648, 2147483647).astype("<i4")

    def record(self, played: np.ndarray, rate: int, channels: int) -> np.ndarray:
        for port in [f"Analogue {n}" for n in range(1, 9)] + ["S/PDIF 1", "S/PDIF 2"] + [f"ADAT {n}" for n in range(1, 5)]:
            y = self._source(self.output(port), played, rate)
            if y.any():
                self.heard.append((port, float(np.abs(y.astype(float)).max()) / 2147483648))
        return np.stack([self._source(self.now[f"PCM {c + 1} Capture Enum"], played, rate) for c in range(channels)], axis=1)


class SimRecorder:
    """``loop_check.Recorder``: puts together what was played since ``start``."""

    def __init__(self, card: Card) -> None:
        self.card, self.first = card, 0

    def _files(self) -> list[Path]:
        return sorted(self.card.folder.glob("heard*.raw"), key=lambda p: int(p.stem[5:]))

    def start(self, rate: int) -> None:
        self.rate, self.first, self.channels = rate, len(self._files()), loop_unit.channels_at(rate)

    def stop(self):
        parts = [np.zeros((self.rate // 5, self.channels), "<i4")]
        for path in self._files()[self.first :]:
            width, rate = map(int, path.with_suffix(".txt").read_text().split())
            assert rate == self.rate, f"played at {rate} Hz while recording at {self.rate}"
            x = np.fromfile(path, "<i4")
            x = x[: len(x) // width * width].reshape(-1, width)
            if self.card.lose:
                x = np.concatenate([x[: len(x) // 2], x[len(x) // 2 + self.card.lose :]])
            self.tail = x[:, self.channels :]
            wide = np.zeros((len(x), self.channels), "<i4")
            wide[:, : min(width, self.channels)] = x[:, : self.channels]
            parts += [wide, np.zeros((int(0.7 * self.rate), self.channels), "<i4")]
        played = np.concatenate(parts)
        return self.card.record(played, self.rate, self.channels), ""


class SimTap:
    """``loop_check.Tap``: the feed to another box, which the simulated card finds behind its own channels."""

    recorder: SimRecorder
    made = 0

    def __init__(self, _path: str) -> None:
        self.n = SimTap.made
        SimTap.made += 1

    def close(self) -> None:
        SimTap.made = 0

    def samples(self) -> np.ndarray:
        return self.recorder.tail[:, 2 * self.n : 2 * self.n + 2]


class RearRecorder:
    """The recording while the rear box plays: ``front`` on its channel and ``rear`` on ``slot``, growing in real time."""

    def __init__(self, folder: Path, front: np.ndarray, channel: int, rear: np.ndarray, slot: int) -> None:
        self.path, self.front, self.channel, self.rear, self.slot = folder / "rec.raw", front, channel, rear, slot

    def start(self, rate: int) -> None:
        self.channels, self.done = loop_unit.channels_at(rate), threading.Event()
        self.path.write_bytes(b"")

        def write() -> None:
            began, at = time.monotonic(), 0
            with self.path.open("ab", buffering=0) as fh:
                while not self.done.is_set() and at < len(self.front):
                    to = min(len(self.front), int((time.monotonic() - began) * rate))
                    x = np.zeros((to - at, self.channels), "<i4")
                    x[:, self.channel], x[:, self.slot] = self.front[at:to] * 2**31, self.rear[at:to] * 2**31
                    fh.write(x.tobytes())
                    at = to
                    time.sleep(0.13)

        self.thread = threading.Thread(target=write, daemon=True)
        self.thread.start()

    def stop(self):
        self.done.set()
        self.thread.join()
        return np.zeros((0, self.channels), "<i4"), ""
