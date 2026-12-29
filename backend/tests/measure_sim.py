"""A simulated listening room for the subwoofer tuning tests.

The real CamillaDSP runs with the real test setup; only the 16i16, the speakers, the rear box and the
air are replaced: its output is fed through one response per output channel to a microphone,
and comes back as the 14-channel recording the interface would give.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import threading

import numpy as np
import yaml
from app.config import HydraConfig
from app.measure.optimizer import crossover_response, cut_response

RATE = 96000
HOP = 8192
DEV = "hw:4,0"
CAMILLA = shutil.which("camilladsp")
_running: list[tuple] = []  # what the launchers started: (player, recorder)


def stop_all() -> None:
    """End the players a test left behind. They run as fast as they can and would slow down every later test."""
    while _running:
        player, recorder = _running.pop()
        recorder.kill()
        if player.poll() is None:
            player.kill()
            player.wait()


def settings(**over) -> HydraConfig:
    """The planned layout: woofers 1-2, SVS 3-4, tweeters 9-10 (S/PDIF), HSU 11-12 (ADAT)."""
    lr24 = {"enabled": True, "kind": "LinkwitzRiley", "order": 4}
    data = {
        "system": {"node_role": "master"},
        "dba": {"enabled": True, "paired_slave_ip": "10.0.0.9", "rear_delay_ms": 15.08, "absorption_trim_db": 3.0, "polarity_inverted": True},
        "outputs": [
            {"id": "bus1", "name": "Woofers", "volume": {"mode": "software"}, "crossover_role": "woofer", "xo_highpass": {**lr24, "freq": 120}, "xo_lowpass": {**lr24, "freq": 2500}},
            {"id": "bus2", "name": "SVS", "channel_offset": 2, "crossover_role": "subwoofer", "xo_lowpass": {**lr24, "freq": 120}, "speaker_eq": {"enabled": True, "right_delay_ms": 9.0}},
            {"id": "bus3", "name": "Tweeters", "channel_offset": 8, "crossover_role": "tweeter", "xo_highpass": {**lr24, "freq": 2500}},
            {
                "id": "bus4", "name": "HSU", "channel_offset": 10, "crossover_role": "subwoofer", "mono": True, "xo_lowpass": {"enabled": True, "kind": "Butterworth", "order": 4, "freq": 65},
                "speaker_eq": {"enabled": True, "right_delay_ms": 1.65, "low_cut": {"enabled": True, "kind": "Butterworth", "order": 3, "freq": 15}, "bands": [{"freq": 18, "gain": 6.5, "q": 1.4}]},
            },
        ],
        "multichannel": {
            "enabled": True, "device_id": DEV, "device_channels": 14, "clock_source": "input_a", "input_a_rate": RATE, "output_format": "S32_LE",
            "matrix": {"input_a": ["bus1", "bus2", "bus3", "bus4"], "input_b": ["bus1", "bus2", "bus3", "bus4"]},
        },
    }  # fmt: skip
    data.update(over)
    return HydraConfig.model_validate(data)


def speaker_ir(delay_ms: float, gain: float, modes=((31.0, 0.35, 0.5), (47.0, 0.3, -0.4)), seconds: float = 0.9) -> np.ndarray:
    """A direct sound plus room modes (Hz, decay seconds, strength)."""
    n = round(RATE * seconds)
    ir = np.zeros(n)
    at = delay_ms / 1000 * RATE
    i, part = int(at), at % 1
    ir[i], ir[i + 1] = 1 - part, part
    t = np.arange(n - i) / RATE
    for f, tau, strength in modes:
        ir[i:] += strength * np.sin(2 * np.pi * f * t) * np.exp(-t / tau) * 2 * np.pi * f / RATE
    return ir * gain


class Room:
    def __init__(self, channels: dict[int, np.ndarray], rear: np.ndarray | None = None, noise_db: float = -75.0) -> None:
        self.irs = dict(channels)
        self.rear_ir = rear
        self.noise_db = noise_db
        self.gain = 0.05  # playback full scale to microphone full scale
        self.rear = {"rear_delay_ms": 15.08, "absorption_trim_db": 3.0, "polarity_inverted": True, "rear_muted": False}
        self.leak = None  # (channel, value): something plays where it must not
        self.drop = 0  # lose this many frames once, in the middle of a signal
        self.break_mic = False
        self.blind = None  # a channel whose playback is not recorded
        self.freeze = False  # the recorder is there but sends nothing

    def response(self, channel: int) -> np.ndarray:
        return self.irs[channel]

    def rear_now(self) -> np.ndarray:
        r = self.rear
        shift = np.fft.rfftfreq(len(self.rear_ir) * 2, 1 / RATE)
        h = np.fft.rfft(self.rear_ir, len(self.rear_ir) * 2) * np.exp(-2j * np.pi * shift * r["rear_delay_ms"] / 1000)
        sign = -1 if r["polarity_inverted"] else 1
        cuts = [{k: b[k] for k in ("freq", "gain", "q")} for b in r.get("peq_bands", []) if b["enabled"]]
        h = h * cut_response(shift, cuts, RATE) * crossover_response(shift, "LinkwitzRiley", int(r.get("lowpass_slope", 24)) // 6, r.get("lowpass_hz", 80.0))
        return np.fft.irfft(h)[: len(self.rear_ir)] * sign * 10 ** (r["absorption_trim_db"] / 20) * (0 if r["rear_muted"] else 1)


class _Recorder:
    def __init__(self, stdout) -> None:
        self.stdout, self.stdin, self.returncode = stdout, None, None

    def poll(self):
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


def launcher(room: Room):
    def launch(plan, path):
        if path is None:  # the check of the guard: samples go straight from the player to the interface
            width = plan.device_channels
            player = subprocess.Popen(["cat"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        else:
            player, width = camilla(path)
        return record(plan, player, width)

    def camilla(path):
        conf = yaml.safe_load(path.read_text(encoding="utf-8"))
        conf["devices"]["playback"] = {"type": "Stdout", "channels": conf["devices"]["playback"]["channels"], "format": "S32_LE"}
        path.write_text(yaml.safe_dump(conf), encoding="utf-8")
        player = subprocess.Popen([CAMILLA, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return player, conf["devices"]["playback"]["channels"]

    def record(plan, player, width):
        r, w = os.pipe()
        recorder = _Recorder(os.fdopen(r, "rb"))
        out = os.fdopen(w, "wb", buffering=0)

        def work() -> None:
            size = 1 << math.ceil(math.log2(RATE * 0.9 + HOP))
            spectra = {c: np.fft.rfft(ir, size) for c, ir in room.irs.items()}
            tail = np.zeros(size)
            rng = np.random.default_rng(3)
            full = 2147483647.0
            try:
                while True:
                    raw = b""
                    while len(raw) < HOP * width * 4:
                        part = player.stdout.read(HOP * width * 4 - len(raw))
                        if not part or recorder.returncode is not None:
                            return
                        raw += part
                    x = np.frombuffer(raw, "<i4").reshape(HOP, width)
                    mix = np.zeros(size // 2 + 1, complex)
                    for c, h in spectra.items():
                        if x[:, c].any():
                            mix += np.fft.rfft(x[:, c] / full, size) * h
                    if room.rear_ir is not None and width > plan.device_channels:
                        both = (x[:, -2] / full + x[:, -1] / full) / 2
                        if both.any():
                            mix += np.fft.rfft(both, size) * np.fft.rfft(room.rear_now(), size)
                    if mix.any():
                        tail += np.fft.irfft(mix, size)
                    mic = tail[:HOP] * room.gain + rng.standard_normal(HOP) * 10 ** (room.noise_db / 20)
                    if room.break_mic:
                        mic[:] = 0
                    tail = np.concatenate([tail[HOP:], np.zeros(HOP)])
                    rec = np.zeros((HOP, plan.device_channels), "<i4")
                    for i, src in enumerate(plan.record):
                        if src == "Analogue 1":
                            rec[:, i] = np.clip(mic, -1, 1) * full
                        elif src.startswith("PCM "):
                            rec[:, i] = x[:, int(src[4:]) - 1]
                            if room.leak and room.leak[0] == int(src[4:]) - 1:
                                rec[100, i] = room.leak[1]
                            if room.blind == int(src[4:]) - 1:
                                rec[:, i] = 0
                    if room.freeze:
                        continue
                    if room.drop and rec[: HOP // 4, 1].any() and rec[-HOP // 4 :, 1].any():  # in the middle of a signal
                        rec, room.drop = np.concatenate([rec[: HOP // 2], rec[HOP // 2 + room.drop :]]), 0
                    out.write(rec.tobytes())
            except (OSError, ValueError):
                pass
            finally:
                try:
                    out.close()
                except OSError:
                    pass

        threading.Thread(target=work, daemon=True).start()
        _running.append((player, recorder))
        return player, recorder

    return launch


def planned_room(**kw) -> Room:
    return Room(
        {
            0: speaker_ir(8, 1), 1: speaker_ir(8, 1), 8: speaker_ir(8, 1), 9: speaker_ir(8, 1),
            2: speaker_ir(17.0, 1.0),
            3: speaker_ir(8.0, 1.0, ((31.0, 0.35, 0.45), (47.0, 0.3, 0.4))),
            10: speaker_ir(10.0, 1.4, ((31.0, 0.35, 0.5), (47.0, 0.3, -0.2))),
            11: speaker_ir(8.35, 1.4, ((31.0, 0.35, -0.5), (47.0, 0.3, 0.3))),
        },
        speaker_ir(9.0, 0.7, ((31.0, 0.35, -0.6), (47.0, 0.3, 0.3))),
        **kw,
    )  # fmt: skip
