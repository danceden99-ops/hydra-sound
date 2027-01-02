"""Latency measurements with a Scarlett 16i16: the sound goes round.

Hydra's line input runs exactly as in use: one CamillaDSP that records from the 16i16 and plays to it, with the settings of
a DSP profile. Three things are added to that setup, and none of them takes time:

* very quiet noise, put on the line input inside CamillaDSP (its dither filter);
* a copy of the input on a channel that nothing else uses (``ref``), 20 dB down. The 16i16 sends this channel back into the
  line input, inside the unit or through the cables and devices of a step. So the noise goes round, 20 dB weaker each time,
  and the time of one round is the delay from line input to output. No second interface is needed;
* ALSA's own "file" plugin around the sound card, which writes down every sample that is recorded and played.

The unit also records ``ref`` inside itself in the same recording. So the delay of a cable, a converter, a DAC or an optical link is
known to a part of a sample, whatever the start of that stream was like.

``python -m app.system.latency_loop FOLDER`` reads ``job.json`` and writes ``result.json``, like ``loop_check``. The run with
its cable steps is in ``latency_steps``.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import yaml
from app.config import HydraConfig
from app.system import dsp_expected
from app.system.dsp_check import FULL, CheckError
from app.system.loop_check import ALSA_CONF, Cable, _without_hooks

REF_DB = -20.0
NOISE = {"type": "Dither", "parameters": {"type": "Flat", "bits": 8, "amplitude": 2.0}}  # about -48 dBFS
SETTLE_S = 3.0  # a 16i16 is silent for about 2 s after its rate changed, and a DAC needs a moment to lock
TOO_LOUD = 10 ** (-6 / 20)  # louder than this is no echo but a howl: stop
ROUND_MS = (1.0, 400.0)
HEARD = 0.03  # how much of the sound has to be the echo (0.1 in the unit itself; chance alone gives under 0.02)
IN, OUT = "hydra_lat_in", "hydra_lat_out"


# ---------------------------------------------------------------- the setup
def wire(conf: dict, ref: int, line: int) -> dict:
    """The line input's setup with noise on ``line`` (recording channel, from 0), the same sound on every input that it
    uses, and ``ref`` (playing channel, from 0) as a copy of the input."""
    conf = json.loads(json.dumps(conf))
    first = conf["pipeline"][0]
    if first["type"] != "Mixer":
        raise CheckError("The line input's setup has an unknown form.")
    mixer = conf["mixers"][first["name"]]
    if any(m["dest"] == ref for m in mixer["mapping"]):
        raise CheckError(f"Channel {ref + 1} is in use, so the test cannot have it.")
    for m in mixer["mapping"]:
        for s in m["sources"]:
            s["channel"] = line
    mixer["mapping"].append({"dest": ref, "sources": [{"channel": line, "gain": REF_DB, "inverted": False}]})
    every = range(int(conf["devices"]["playback"]["channels"]))
    for step in conf["pipeline"][1:]:
        if step["type"] != "Filter":
            raise CheckError("The line input's setup has an unknown form.")
        step["channels"] = [c for c in (step.get("channels") or every) if c != ref]
    conf["pipeline"] = [s for s in conf["pipeline"] if s["type"] != "Filter" or s["channels"]]
    conf.setdefault("filters", {})["lat_noise"] = NOISE
    conf["pipeline"].insert(0, {"type": "Filter", "channels": [line], "names": ["lat_noise"]})
    return conf


def through_files(conf: dict) -> dict:
    conf["devices"]["capture"]["device"], conf["devices"]["playback"]["device"] = IN, OUT
    return conf


def set_delays(conf: dict) -> dict[int, float]:
    """ms that the setup holds each playing channel back: its delays and the peak of its FIR."""
    from app.audio.eq import measure_fir_impulse_latency

    out: dict[int, float] = {}
    for step in conf["pipeline"]:
        for name in step.get("names") or [] if step["type"] == "Filter" else []:
            f = conf["filters"][name]
            p = f.get("parameters") or {}
            ms = 0.0
            if f["type"] == "Delay":
                unit = {"ms": 1.0, "us": 0.001, "samples": 1000.0 / conf["devices"]["samplerate"]}[p.get("unit") or "ms"]
                ms = float(p["delay"]) * unit
            elif f["type"] == "Conv" and p.get("filename"):
                ms = measure_fir_impulse_latency(p["filename"])[0]
            for c in step["channels"]:
                out[c] = out.get(c, 0.0) + ms
    return out


# ---------------------------------------------------------------- listening to the recording
def _peak(line: np.ndarray, lo: int, hi: int) -> tuple[float, float]:
    """(place of the largest value between ``lo`` and ``hi``, to a part of a sample, and its size)"""
    k = lo + int(np.argmax(np.abs(line[lo:hi])))
    p, q, r = (abs(line[(k + d) % len(line)]) for d in (-1, 0, 1))
    return k + (0.5 * (p - r) / (p - 2 * q + r) if p - 2 * q + r else 0.0), q


def _level(data: np.ndarray, ch: int) -> np.ndarray:
    """One channel, 1.0 = full level."""
    return np.asarray(data[:, ch]) / FULL


def rounds(ref: np.ndarray, rate: int) -> list[tuple[float, float]]:
    """(ms of one round, how clear it is) for each second of what was played on ``ref``."""
    out, lo, hi = [], int(ROUND_MS[0] * rate / 1000), int(ROUND_MS[1] * rate / 1000)
    for a in range(0, len(ref) - 2 * rate + 1, rate):
        y = ref[a : a + 2 * rate]  # two seconds, moving on by one
        line = np.fft.irfft(np.abs(np.fft.rfft(y, 2 * len(y))) ** 2)
        if line[0] <= 0:
            out.append((0.0, 0.0))
            continue
        at, size = _peak(line / line[0], lo, hi)
        out.append((at * 1000.0 / rate, size))
    return out


def later(a: np.ndarray, b: np.ndarray, rate: int, want: np.ndarray | None = None, g=None, back_ms: float = 5.0, on_ms: float = 400.0) -> tuple[float, float]:
    """(ms that ``b`` comes after ``a``, how alike they are from 0 to 1). ``want``: what a filter does to ``b`` meanwhile."""
    n = len(a)
    w = np.hanning(n)
    fa, fb = np.fft.rfft(a * w, 2 * n), np.fft.rfft(b * w, 2 * n)
    if want is not None:
        f = np.fft.rfftfreq(2 * n, 1 / rate)
        h = np.interp(f, g.f, want.real, right=0) + 1j * np.interp(f, g.f, want.imag, right=0)
        fa = fa * h
    power = float(np.sqrt(np.sum(np.abs(fa) ** 2) * np.sum(np.abs(fb) ** 2)))
    if power <= 0:
        return 0.0, 0.0
    # ``power`` is over half the spectrum, the line over all of it
    line = np.fft.irfft(fb * np.conj(fa)) * n / power
    back = int(back_ms * rate / 1000)
    at, size = _peak(np.roll(line, back), 0, back + int(on_ms * rate / 1000))
    return (at - back) * 1000.0 / rate, size


# ---------------------------------------------------------------- one start
class Stream:
    """Starts the line input once, and keeps what it recorded and played."""

    def __init__(self, job: dict, folder: Path) -> None:
        self.job, self.folder = job, folder
        pcm = job.get("pcm") or f"type hw card {int(job['card'])} device 0"
        base = _without_hooks(ALSA_CONF.read_text(encoding="utf-8"))
        self.alsa = folder / "latency_alsa.conf"
        self.text = lambda keep: f"{base}\n{job.get('alsa', '')}\n" + "\n".join(
            f'pcm.{n} {{ type file slave.pcm {{ {pcm} }} file "{self.folder / f"{n}.raw" if n in keep else "/dev/null"}" format "raw" }}' for n in (IN, OUT)
        )

    def _raw(self, name: str, channels: int) -> np.ndarray:
        """The file as it is, not read into memory: a minute of 14 channels is 320 MB, and only a few are looked at."""
        path = self.folder / f"{name}.raw"
        frames = path.stat().st_size // (4 * channels) if path.exists() else 0
        return np.memmap(path, "<i4", "r", shape=(frames, channels)) if frames else np.zeros((0, channels), "<i4")

    def _loud(self, name: str, channels: int, line: int, rate: int, limit: float) -> bool:
        path = self.folder / f"{name}.raw"
        frame = 4 * channels
        try:
            with path.open("rb") as fh:
                size = path.stat().st_size // frame
                fh.seek(max(0, size - rate // 2) * frame)
                raw = np.fromfile(fh, "<i4")
        except OSError:
            return False
        raw = raw[: len(raw) // channels * channels].reshape(-1, channels)
        return bool(len(raw)) and float(np.abs(raw[:, line].astype(np.int64)).max()) / FULL > limit

    def run(self, conf: dict, volume: str, seconds: float, line: int, tell=None, ref: int | None = None) -> tuple[np.ndarray, np.ndarray]:
        """(what was recorded, what was played), frames x channels, as the sound card's numbers. With ``ref`` only what was played
        is kept, and that channel is watched: it is a copy of what comes in, 20 dB down."""
        setup, state, log = self.folder / "latency.yml", self.folder / "latency_state.yml", self.folder / "latency.log"
        setup.write_text(yaml.safe_dump(through_files(conf), sort_keys=False), encoding="utf-8")
        state.write_text(volume, encoding="utf-8")
        self.alsa.write_text(self.text((IN, OUT) if ref is None else (OUT,)), encoding="utf-8")
        for n in (IN, OUT):
            (self.folder / f"{n}.raw").unlink(missing_ok=True)
        channels, rate = int(conf["devices"]["capture"]["channels"]), int(conf["devices"]["samplerate"])
        plays = int(conf["devices"]["playback"]["channels"])
        watch = (IN, channels, line, rate, TOO_LOUD) if ref is None else (OUT, plays, ref, rate, TOO_LOUD * 10 ** (REF_DB / 20))
        env = {**os.environ, **self.job.get("env", {}), "ALSA_CONFIG_PATH": str(self.alsa)}
        with log.open("wb") as err:
            proc = subprocess.Popen([self.job["camilla"], "-l", "warn", "-s", str(state), str(setup)], env=env, stdin=subprocess.DEVNULL, stdout=err, stderr=err)
            try:
                end = time.monotonic() + seconds
                while (left := end - time.monotonic()) > 0:
                    time.sleep(min(0.25, left))
                    if proc.poll() is not None:
                        said = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()
                        raise CheckError(f"CamillaDSP stopped: {(said or ['it gave no reason'])[-1][-250:]}")
                    if self._loud(*watch):
                        raise Cable("The sound comes in far too loud, so the test stopped at once. Turn the gain knob of that input all the way down.")
                    if tell:
                        tell(1 - left / seconds)
            finally:
                if proc.poll() is None:
                    proc.send_signal(signal.SIGINT)
                    try:
                        proc.wait(5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
        got, played = self._raw(IN, channels), self._raw(OUT, plays)
        for n in (IN, OUT):
            (self.folder / f"{n}.raw").unlink(missing_ok=True)  # gone from the folder; the arrays above still have it
        return got, played


# ---------------------------------------------------------------- the measurements
class Latency:
    def __init__(self, job: dict, folder: Path, tell) -> None:
        self.job, self.folder, self.tell, self.stream = job, folder, tell, Stream(job, folder)
        self.data: dict = {}

    def run(self) -> dict:
        try:
            {"inside": self.inside, "through": self.through, "center": self.center}[self.job["do"]]()
        except Cable as exc:
            self.data["cable"] = str(exc)
        except CheckError as exc:
            self.data["error"] = str(exc)
        return self.data

    def _start(self, run: dict, seconds: float, tell=None, inside: bool = False) -> tuple[np.ndarray, np.ndarray, int]:
        conf = wire(run["setup"], run["ref"], run["line"])
        rate = int(conf["devices"]["samplerate"])
        got, played = self.stream.run(conf, run["volume"], seconds + SETTLE_S, run["line"], tell, run["ref"] if inside else None)
        skip = int(SETTLE_S * rate)
        return got[skip:], played[skip:], rate

    def _round(self, ref: np.ndarray, rate: int) -> list[float]:
        good = [ms for ms, clear in rounds(ref, rate) if clear > HEARD]
        if len(good) < 2:
            raise Cable("No sound came back.")
        return good

    def inside(self) -> None:
        """Hydra alone, for each of the ``runs``: several starts, then how far each output is behind."""
        runs, out = self.job["runs"], []
        total = sum(r["starts"] * (r["seconds"] + SETTLE_S) for r in runs)
        done = 0.0
        for r in runs:
            starts: list[float] = []
            drift = None
            outputs: list[dict] = []
            for i in range(r["starts"]):
                span = r["seconds"] + SETTLE_S
                _got, played, rate = self._start(r, r["seconds"], lambda x, d=done, i=i, r=r, span=span: self.tell((d + x * span) / total, f"{r['name']}: start {i + 1} of {r['starts']}"), inside=True)
                done += span
                try:
                    ms = self._round(_level(played, r["ref"]), rate)
                except Cable as exc:
                    raise CheckError("The noise did not go round inside the 16i16.") from exc
                starts.append(float(np.median(ms)))
                if r["seconds"] >= 30:
                    drift = float(np.median(ms[-4:]))
                if not outputs:
                    outputs = self._outputs(r, played, rate)
                del played
            out.append({"id": r["id"], "starts": [round(s, 2) for s in starts], "settled": drift and round(drift, 2), "outputs": outputs, "rate": rate})
        self.data["runs"] = out

    def _outputs(self, r: dict, played: np.ndarray, rate: int) -> list[dict]:
        """Each output against the input: what the settings say, and what was found."""
        n = min(len(played), 4 * rate)
        cfg = HydraConfig.model_validate(r["config"])
        g = dsp_expected.Grid(rate, 4, min(20000.0, 0.45 * rate))
        plan = dsp_expected.multichannel(cfg, g, source="input_b", lfe=bool(r.get("lfe")))
        held = set_delays(r["setup"])
        out = []
        for o in plan.outs:
            want = o.left + o.right + (0 if o.lfe is None else o.lfe)
            if o.channel >= played.shape[1] or not np.any(want):
                continue
            off, alike = later(_level(played[:n], r["ref"]), _level(played[:n], o.channel), rate, want, g, 200.0, 200.0)
            if alike > 0.2:
                out.append({"name": o.name, "channel": o.channel, "set_ms": round(held.get(o.channel, 0.0), 2), "off_ms": round(off, 3)})
        return out

    def through(self) -> None:
        """One start with the sound going out and in again through something: how much later than inside the unit."""
        r = self.job["runs"][0]
        got, played, rate = self._start(r, r["seconds"], lambda x: self.tell(x, "Listening to what comes back"))
        n = min(len(got), int(r["seconds"] - 1) * rate)
        found = []
        for a in range(0, n - 2 * rate + 1, rate):
            found.append(later(_level(got[a : a + 2 * rate], r["ref"]), _level(got[a : a + 2 * rate], r["line"]), rate))
        good = [ms for ms, alike in found if alike > 0.3]
        if len(good) < 2:
            loud = 20 * np.log10(float(np.std(_level(got, r["line"]))) + 1e-12)
            raise Cable("The quiet test noise did not come back." + ("" if loud < -100 else f" Something else came back, at {loud:.0f} dB."))
        self.data |= {"extra_ms": round(float(np.median(good)), 3), "wander_ms": round(max(good) - min(good), 3)}
        try:  # with the way through the cables in it
            self.data["round_ms"] = round(float(np.median(self._round(_level(played, r["ref"]), rate))), 2)
        except Cable:
            self.data["round_ms"] = None

    def center(self) -> None:
        """The AV receiver plays the same sound on center and front left. Front left goes through Hydra with the real settings:
        how much later does it leave Hydra than the center leaves the receiver?"""
        r = self.job["runs"][0]
        conf = json.loads(json.dumps(r["setup"]))
        rate = int(conf["devices"]["samplerate"])
        got, _played = self.stream.run(conf, r["volume"], r["seconds"], r["line"], lambda x: self.tell(x, "Play the test clip on the AV receiver now"))
        cfg = HydraConfig.model_validate(r["config"])
        g = dsp_expected.Grid(rate, 4, min(20000.0, 0.45 * rate))
        plan = dsp_expected.multichannel(cfg, g, source="input_b", lfe=bool(r.get("lfe")))
        o = next(x for x in plan.outs if x.channel == r["front_channel"])
        held = set_delays(r["setup"]).get(o.channel, 0.0)
        want = o.left * np.exp(2j * np.pi * g.f * held / 1000.0)  # its filters, but not its delay
        found, heard = [], {"center": -200.0, "front": -200.0, "line": -200.0}
        for a in range(int(SETTLE_S * rate), len(got) - 2 * rate + 1, rate):
            part = {k: _level(got[a : a + 2 * rate], r[k]) for k in ("center", "front", "line")}
            for k, y in part.items():
                heard[k] = max(heard[k], 20 * float(np.log10(np.std(y) + 1e-12)))
            ms, alike = later(part["center"], part["front"], rate, want, g, 100.0, 400.0)
            into, same = later(part["center"], part["line"], rate, None, None, 100.0, 100.0)
            if alike > 0.3 and same > 0.3:
                found.append((ms, into))
        self.data["heard_db"] = {k: round(v) for k, v in heard.items()}
        if len(found) < 3:
            quiet = [n for k, n in (("center", "the center"), ("line", "front left"), ("front", "Hydra's output")) if heard[k] < -75]
            raise Cable(f"No test sound came from {' and '.join(quiet)}." if quiet else "Sound came in, but not the same on center and front left. Play the center test clip with the receiver on Straight.")
        ms = [m for m, _ in found]
        self.data |= {"front_after_center_ms": round(float(np.median(ms)), 2), "wander_ms": round(max(ms) - min(ms), 2), "avr_ms": round(float(np.median([i for _, i in found])), 2)}


def main(folder: Path) -> None:
    job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    tell = lambda done, step: print(json.dumps({"done": round(done, 3), "step": step}), flush=True)
    data = Latency(job, folder, tell).run()
    (folder / "result.json").write_text(json.dumps({"grade": "pass", "checks": [], "data": data}), encoding="utf-8")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
