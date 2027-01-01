"""The Audio Path Check: test signals through the real CamillaDSP with this box's settings, without any sound.

The box's own template (or ``camilladsp.yml`` on a rear box) runs on a private copy: the real start script, the real
volume file, the real CamillaDSP. Only the first and the last device become files. What comes out is compared with
``dsp_expected``, which works out from the settings what should.

``python -m app.system.dsp_check FOLDER`` reads ``job.json`` there and writes ``result.json``. It runs at low priority
in a process of its own, so that music goes on. Every line it prints is JSON: ``{"done": 0.4, "step": "..."}``.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np
import yaml
from app.config import HydraConfig
from app.output.start_volume import put_start_volume
from app.system import dsp_expected

NICE = 15
SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "camilla_cdsp_config.sh"
TEMPLATE, LIVE, VOLUME, STATE = "camilladsp_in.yml", "camilladsp.yml", "hydra_volume.yml", "camilladsp_state.yml"
PASS, WARN, FAIL = "pass", "warn", "fail"
RANK = {PASS: 0, WARN: 1, FAIL: 2}

SWEEP_S, SWEEP_LEVEL = 1.5, 0.25
SILENT_DB = -100.0
RESPONSE_DB, LEVEL_DB, DELAY_MS = (0.2, 1.0), (0.1, 0.5), (0.02, 0.1)  # (pass, warn)
TWEETER_BASS_HZ = 100.0
TWEETER_DOWN_DB = (40.0, 24.0)  # whatever the settings say
NOISE_OVER_DB = (3.0, 12.0)  # above what the bit depth allows
FALSE_TONE_DB = (-100.0, -80.0)
FULL = 2147483648.0


class CheckError(RuntimeError):
    """The check itself could not run (CamillaDSP refused the config, for one)."""


@dataclass
class Check:
    id: str
    name: str
    grade: str
    text: str


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)

    def add(self, id_: str, name: str, grade: str, text: str) -> None:
        self.checks.append(Check(id_, name, grade, text))

    @property
    def grade(self) -> str:
        return max((c.grade for c in self.checks), key=RANK.get, default=PASS)

    def get(self, id_: str) -> Check:
        """The worst line with this id."""
        return max((c for c in self.checks if c.id == id_), key=lambda c: RANK[c.grade])


def _db(x: float) -> float:
    return 20 * math.log10(max(float(x), 1e-12))


def _graded(value: float, limits: tuple[float, float]) -> str:
    return PASS if value <= limits[0] else WARN if value <= limits[1] else FAIL


# ---------------------------------------------------------------- one run of CamillaDSP
class Output:
    """The samples that came out, one channel at a time."""

    def __init__(self, path: Path, fmt: str, channels: int, rate: int) -> None:
        self.fmt, self.channels, self.rate = fmt, channels, rate
        kind = {"S16_LE": "<i2", "S24_3_LE": "u1", "F32_LE": "<f4", "F64_LE": "<f8"}.get(fmt, "<i4")
        raw = np.fromfile(path, dtype=kind)
        width = channels * (3 if fmt == "S24_3_LE" else 1)
        self._raw = raw[: len(raw) // width * width].reshape(-1, width)

    def __len__(self) -> int:
        return len(self._raw)

    def __getitem__(self, ch: int) -> np.ndarray:
        if self.fmt == "S24_3_LE":
            b = self._raw[:, 3 * ch : 3 * ch + 3].astype(np.int32)
            return (((b[:, 0] | b[:, 1] << 8 | b[:, 2] << 16) << 8) >> 8) / 8388608.0
        x = self._raw[:, ch].astype(float)
        if self.fmt == "S24_4_RJ_LE":
            return (((x.astype(np.int64) & 0xFFFFFF) ^ 0x800000) - 0x800000) / 8388608.0
        return x / {"S16_LE": 32768.0, "F32_LE": 1.0, "F64_LE": 1.0}.get(self.fmt, FULL)


def _volume_text(db: float, muted: bool) -> str:
    return yaml.safe_dump({"config_path": LIVE, "mute": [False, muted, False, False, False], "volume": [0.0, round(db, 2), 0.0, 0.0, 0.0]}, sort_keys=False)


@dataclass
class BoxPath:
    """How this box starts CamillaDSP: ``source`` is the text of its config."""

    source: str
    folder: Path
    camilla: str = "camilladsp"
    ceiling: float | None = None  # the volume limit inside the config that ran last
    inputs: tuple[int, ...] = (0, 1)  # the captured channels that carry left, right and, if there is one, LFE

    @property
    def template(self) -> bool:
        return "$format$" in self.source or "$samplerate$" in self.source

    def config(self, rate: int, volume: str, limit_db: float | None) -> dict:
        """The config as a stream at ``rate`` gets it, with the start volume in place."""
        run = self.folder / "run"
        shutil.rmtree(run, ignore_errors=True)
        run.mkdir()
        (run / VOLUME).write_text(volume, encoding="utf-8")
        if self.template:
            (run / TEMPLATE).write_text(self.source, encoding="utf-8")
            env = {**os.environ, "HYDRA_CONFIG_PATH": str(run / "config.json")}
            res = subprocess.run(["bash", str(SCRIPT), "S32_LE", str(rate), "2"], env=env, capture_output=True, text=True, timeout=30, check=False)
            if res.returncode:
                raise CheckError(f"The start script failed: {res.stderr.strip()[-300:]}")
        else:
            (run / LIVE).write_text(self.source, encoding="utf-8")
            put_start_volume(str(run / VOLUME), str(run / STATE), str(run / LIVE), limit_db)
        return yaml.safe_load((run / LIVE).read_text(encoding="utf-8"))

    def output_rate(self, rate: int, volume: str, limit_db: float | None) -> int:
        """The rate the outputs run at while a stream at ``rate`` plays."""
        found = int(self.config(rate, volume, limit_db)["devices"]["samplerate"])
        shutil.rmtree(self.folder / "run", ignore_errors=True)
        return found

    def play(self, x: np.ndarray, rate: int, *, volume: str, limit_db: float | None, fmt: str = "") -> Output:
        """``x``: frames x 2, or x 3 with LFE (else it gets what the left channel gets). Full scale is 1. ``fmt``: another sample format than the box's own."""
        conf = self.config(rate, volume, limit_db)
        self.ceiling = next((float(f["parameters"].get("limit", 50.0)) for f in (conf.get("filters") or {}).values() if f.get("type") == "Volume"), None)
        run = self.folder / "run"
        dev = conf["devices"]
        if not self.template and dev.get("capture_samplerate"):
            dev["capture_samplerate"] = rate
        first, out = int(dev["capture"].get("channels") or 2), dev["playback"]
        samples = np.zeros((len(x), first), "<i4")
        for i, ch in enumerate(self.inputs):
            samples[:, ch] = np.clip(np.rint(x[:, i if i < x.shape[1] else 0] * FULL), -FULL, FULL - 1)
        samples.tofile(run / "in.raw")
        fmt = fmt or out["format"]
        channels = int(out["channels"])
        for key in ("enable_rate_adjust", "target_level", "adjust_period"):
            dev.pop(key, None)  # they need a sound card
        dev["capture"] = {"type": "RawFile", "filename": str(run / "in.raw"), "channels": first, "format": "S32_LE"}
        dev["playback"] = {"type": "File", "filename": str(run / "out.raw"), "channels": channels, "format": fmt}
        (run / "check.yml").write_text(yaml.safe_dump(conf, sort_keys=False), encoding="utf-8")
        # No port: the CamillaDSP that is playing now has it.
        cmd = [self.camilla, "-s", str(run / STATE), str(run / "check.yml")]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CheckError(f"CamillaDSP could not run: {exc}") from exc
        if res.returncode or not (run / "out.raw").exists():
            said = [line for line in (res.stdout + res.stderr).splitlines() if line.strip() and " INFO " not in line and "[" not in line[:1]]
            raise CheckError(f"CamillaDSP refused these settings: {' '.join(said)[-300:] or res.returncode}")
        got = Output(run / "out.raw", fmt, channels, int(dev["samplerate"]))
        shutil.rmtree(run, ignore_errors=True)
        return got


# ---------------------------------------------------------------- signals
def _sweep(rate: int, seconds: int) -> np.ndarray:
    """From 0 Hz to the top at a steady pace, then silence."""
    t = np.arange(int(rate * SWEEP_S)) / rate
    x = np.zeros(rate * seconds)
    x[: len(t)] = np.sin(np.pi * (rate / 2) / SWEEP_S * t * t)
    return x


def _tones(rate: int, seconds: float, tones: list[tuple[float, float, float]], level: float, fade: float = 0.1) -> np.ndarray:
    """``(Hz, phase of left, phase of right)`` added up, with soft ends."""
    t = np.arange(int(rate * seconds)) / rate
    n = int(rate * fade)
    edge = np.ones(len(t))
    ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(n) / n)
    edge[:n], edge[-n:] = ramp, ramp[::-1]
    out = np.zeros((len(t), 2))
    for f, left, right in tones:
        for ch, phase in enumerate((left, right)):
            out[:, ch] += level * np.sin(2 * np.pi * f * t + phase)
    return out * edge[:, None]


def _loud(rate: int, seconds: float) -> np.ndarray:
    """Dense and full range, like a loud modern master: pink noise pushed into full scale."""
    rng = np.random.default_rng(5)
    n = int(rate * seconds)
    f = np.fft.rfftfreq(n, 1 / rate)
    shape = np.where((f > 20) & (f < min(20000, 0.45 * rate)), 1 / np.sqrt(np.maximum(f, 1)), 0)
    both = np.fft.irfft(np.fft.rfft(rng.standard_normal(n)) * shape, n)
    x = np.stack([both + 0.5 * np.fft.irfft(np.fft.rfft(rng.standard_normal(n)) * shape, n) for _ in (0, 1)], 1)
    return np.clip(x / x.std() * 0.5, -0.98, 0.98)


# ---------------------------------------------------------------- the check
class DspCheck:
    def __init__(self, cfg: HydraConfig, path: BoxPath, *, kind: str = "stereo", mimo: bool = False, tap: bool = False, tell: Callable[[float, str], None] | None = None) -> None:
        from app.audio.camilladsp import get_effective_max_volume, percent_to_db

        self.cfg, self.path, self.kind, self.mimo, self.tap = cfg, path, kind, mimo, tap
        self.tell = tell or (lambda done, step: None)
        self.report = Report()
        v = cfg.volume
        self.software = v.mode == "software"
        self.limit_db = percent_to_db(get_effective_max_volume(v), v.curve) if self.software else None
        self.now_db = percent_to_db(min(int(v.current_volume), get_effective_max_volume(v)), v.curve) if self.software else 0.0
        self.bits = self._bits()
        self.live = False  # when it starts is not known: recorded while it plays (loop_check), or resampled all the time
        self.source, self.lfe = "input_a", False

    def _bits(self) -> int:
        """The bit depth the settings ask for."""
        if self.kind == "multichannel":
            return 16 if self.cfg.multichannel.output_format == "S16_LE" else 24
        a = self.cfg.audio
        fmt = yaml.safe_load(self.path.source.replace("$", ""))["devices"]["playback"]["format"]
        return 16 if fmt == "S16_LE" or (a.resample_enabled and a.resample_bit_depth == 16) else 24

    # ------------------------------------------------------------ helpers
    @property
    def loudest(self) -> str:
        return _volume_text(self.limit_db if self.software else 0.0, False)

    def _play(self, x: np.ndarray, rate: int, fmt: str = "", volume: str | None = None) -> Output:
        return self.path.play(x, rate, volume=volume or self.loudest, limit_db=self.limit_db, fmt=fmt)

    def plan(self, g: dsp_expected.Grid) -> dsp_expected.Plan:
        if self.kind == "rear":
            return dsp_expected.rear(self.cfg, g)
        if self.kind == "multichannel":
            return dsp_expected.multichannel(self.cfg, g, mimo=self.mimo, tap=self.tap, source=self.source, lfe=self.lfe)
        return dsp_expected.stereo(self.cfg, g)

    @property
    def held(self) -> str:
        """Why the whole box is silent on purpose, or ""."""
        from app.audio.camilladsp import usb_safety_mute_needed

        return "USB speaker protection: 0 dB has not been confirmed yet" if self.kind != "rear" and usb_safety_mute_needed(self.cfg.audio, self.cfg.volume) else ""

    def noise_floor(self, rate: int, top: float = 20000.0) -> float:
        """Noise of flat dither from 20 Hz to ``top``, in dB below a full-scale tone."""
        step = 2.0 ** (1 - self.bits)
        return 20 * math.log10(step / 2 * math.sqrt(2)) + 10 * math.log10(min(1.0, top / (rate / 2)))

    # ------------------------------------------------------------ the program itself
    def program(self) -> None:
        """CamillaDSP without any filter must not change a 24 bit sample."""
        n = 48000
        whole = np.random.default_rng(1).integers(-(2**23), 2**23, (n, 2))
        whole[:4] = [[2**23 - 1, -(2**23)], [1, -1], [0, 0], [-(2**23), 2**23 - 1]]
        plain = {"devices": {"samplerate": 96000, "chunksize": 2048, "capture": {"channels": 2}, "playback": {"channels": 2, "format": "S32_LE"}}, "filters": {}, "pipeline": []}
        out = BoxPath(yaml.safe_dump(plain), self.path.folder, self.path.camilla).play(whole / 2**23, 96000, volume=_volume_text(0, False), limit_db=None)
        got = np.stack([out[0], out[1]], 1)[:n] * 2**23
        wrong = n - len(got) if len(got) < n else int((got != whole).any(axis=1).sum())
        self.report.add("program", "CamillaDSP program", FAIL if wrong else PASS, f"{wrong} of {n} samples changed" if wrong else "24 bits come out unchanged")

    # ------------------------------------------------------------ response, level, delay, polarity
    def response(self, rate: int, main: bool = True) -> None:
        seconds = 4 + self._extra_seconds()
        amp = SWEEP_LEVEL * self._under_limiter()
        sweep = _sweep(rate, seconds)
        sides = ("left", "right", "lfe")[: 3 if self.lfe else 2]
        x = np.zeros((len(sweep) * len(sides), len(sides)))
        for i in range(len(sides)):
            x[i * len(sweep) : (i + 1) * len(sweep), i] = sweep * amp
        x = np.concatenate([x, np.zeros((rate // 4, len(sides)))])  # a resampler keeps the last samples
        out = self._play(x, rate, "S32_LE")
        top = min(0.42 * rate, 0.45 * out.rate, 40000.0)
        g = dsp_expected.Grid(out.rate, seconds, top)
        plan = self.plan(g)
        label = f" at {rate / 1000:g} kHz"
        if out.channels != plan.channels:
            self.report.add("routing", "Outputs" + label, FAIL, f"{out.channels} channels are played, the settings need {plan.channels}")
            return
        sent = np.fft.rfft(sweep * amp)[: len(g.f)] / rate
        n = out.rate * seconds
        # What the output's own noise looks like in the measured response (28 dB: the length of the sweep, less of it at the lowest tones, and some room).
        noise = self.noise_floor(out.rate, out.rate / 2) + 28 - _db(amp / SWEEP_LEVEL)
        self.floor = max(SILENT_DB, noise)
        silent_box = self.held
        by_channel = {o.channel: o for o in plan.outs}
        fits, leaks, missing = [], [], []
        for ch in range(out.channels):
            y = out[ch]
            o = by_channel.get(ch)
            for i, side in enumerate(sides):
                part = y[i * n : (i + 1) * n]
                want = None if o is None or silent_box else getattr(o, side)
                if want is None and not part.any():
                    continue
                h = np.fft.rfft(part, n)[: len(g.f)] / out.rate / sent
                power = 20 * math.log10(np.sqrt(np.mean(np.abs(h) ** 2)) + 1e-12)
                name = o.name if o else f"channel {ch + 1}"
                if want is None or not np.any(want):
                    if power > self.floor:
                        leaks.append((power, f"{name} plays {side} ({power:.0f} dB)"))
                    continue
                fit = self._fit(g, o, side, h, want, 10 ** (noise / 20))
                if fit["gain_db"] < (self.limit_db or 0.0) - 60:
                    missing.append(name)
                    continue
                fits.append(fit)
                if o.role == "tweeter":
                    fits[-1]["bass"] = self._bass(g, h, want, 10 ** (noise / 20), 10 ** (fit["gain_db"] / 20))
        self.fits = fits
        self._grade_response(label, plan, fits, leaks, missing, resampled=rate != out.rate)
        if main:
            self.plan_now, self.grid, self.gain_db, self.rate_out = plan, g, self._common(fits), out.rate

    def _extra_seconds(self) -> int:
        paths = [p for e in self.cfg.eq_presets for p in (e.left_impulse_path, e.right_impulse_path) if p]
        return 2 if any(Path(p).is_file() and Path(p).stat().st_size > 4 * 80000 for p in paths) else 0

    def _under_limiter(self) -> float:
        """How far the test signals must stay down so that the rear limiter does not work."""
        d = self.cfg.dba
        if self.kind != "rear" or not d.rear_limiter_enabled:
            return 1.0
        loud = (self.limit_db or 0.0) + max(0.0, d.absorption_trim_db) + _db(SWEEP_LEVEL)
        return 10 ** (min(0.0, d.rear_limiter_db - 9.0 - loud) / 20)

    @staticmethod
    def _bass(g: dsp_expected.Grid, h: np.ndarray, want: np.ndarray, noise: float, gain: float) -> float:
        low = (g.f >= 10) & (g.f <= TWEETER_BASS_HZ)
        size = np.sqrt(np.convolve(np.abs(h[low]) ** 2, np.ones(9) / 9, "same"))
        size = np.where(size > 2 * noise, size, np.abs(want[low]) * gain)  # lost in the output's noise: as predicted
        return _db(size.max()) - _db(np.abs(want).max() * gain)

    @staticmethod
    def _fit(g: dsp_expected.Grid, o: dsp_expected.Out, side: str, h: np.ndarray, want: np.ndarray, floor: float) -> dict:
        size = np.abs(want)
        use = (g.f >= 10) & (size > size.max() * 10 ** (-30 / 20))
        near = use & (g.f <= g.rate / 8)  # above it, parts of a sample are not exact in CamillaDSP
        if near.sum() < 8:
            near = use
        # Time and polarity: the peak of what is left when the wanted response is taken out, then its slope.
        left = np.where(near, h * np.conj(want), 0)
        n = 2 ** math.ceil(math.log2(2 * len(left)))
        line = np.fft.irfft(left, n)
        at = int(np.argmax(np.abs(line)))
        sign = 1 if line[at] >= 0 else -1
        step = g.seconds * 1000.0 / n  # ms per point of ``line``
        ms = (at if at < n // 2 else at - n) * step
        ratio = left * np.exp(2j * np.pi * g.f * ms / 1000) * sign
        weight = np.abs(left[near])
        total = np.sum(ratio[near])
        if abs(total) > 0 and float(np.sum(weight)) > 0:
            phase = np.angle(ratio[near] / total * abs(total))
            w = 2 * np.pi * g.f[near] / 1000
            base = np.average(w, weights=weight)
            spread = np.average((w - base) ** 2, weights=weight)
            ms -= float(np.average((w - base) * phase, weights=weight) / spread) if spread > 0 else 0.0
        denom = float(np.sum(size[use] ** 2))
        gain = float(np.sum(np.abs(h[use]) * size[use]) / denom) if denom > 0 else 0.0
        if gain <= 0:
            return {"out": o, "side": side, "gain_db": -200.0, "sign": sign, "ms": float(ms), "off_db": 0.0, "off_hz": 0.0, "over_db": 0.0, "over_hz": 0.0}
        # With 16 bits, or a very low maximum volume, the output's own noise shows. Where each frequency stands far
        # above it, each is compared by itself. Where hardly any does, they are compared as averages over their
        # neighbours, which the noise does not move: down to one frequency there would be nothing left to check.
        clear = use & (size > 100 * floor / gain)
        if clear.sum() >= 8:
            use = clear
            off = 20 * np.log10(np.abs(h[use]) / size[use] / gain + 1e-12)
        else:
            heard = use & (size > 10 * floor / gain)
            use = heard if heard.sum() >= 8 else use & (size > size[use].max() / 2)
            mean = np.ones(33) / 33
            got, wanted = (np.convolve(v**2, mean, "same")[use] for v in (np.abs(h), size * gain))
            off = 10 * np.log10(got / wanted + 1e-24)
        worst = int(np.argmax(np.abs(off)))
        # Where nothing should come through, little may: 3 dB over the prediction, or far down.
        stop = (g.f >= 10) & (size < size.max() * 10 ** (-30 / 20))
        over, over_hz = 0.0, 0.0
        if stop.any():
            smooth = np.sqrt(np.convolve(np.abs(h) ** 2, np.ones(9) / 9, "same"))[stop] / gain
            allowed = np.maximum(size[stop] * 10 ** (3 / 20), max(size.max() * 10 ** (-70 / 20), floor / gain))
            k = int(np.argmax(smooth / allowed))
            over, over_hz = max(0.0, _db(smooth[k] / allowed[k])), float(g.f[stop][k])
        return {"out": o, "side": side, "gain_db": _db(gain), "sign": sign, "ms": float(ms), "off_db": float(abs(off[worst])), "off_hz": float(g.f[use][worst]), "over_db": over, "over_hz": over_hz}

    @staticmethod
    def _common(fits: list[dict]) -> float:
        return float(np.median([f["gain_db"] for f in fits])) if fits else -200.0

    def _grade_response(self, label: str, plan: dsp_expected.Plan, fits: list[dict], leaks: list, missing: list[str], resampled: bool) -> None:
        add, held = self.report.add, self.held
        if held:
            add("routing", "Outputs" + label, FAIL if leaks else WARN, f"Something plays although it must not: {max(leaks)[1]}" if leaks else f"Everything is silent. {held}")
            return
        if leaks:
            add("routing", "Outputs" + label, FAIL, f"Sound where none belongs: {', '.join(t for _p, t in sorted(leaks, reverse=True)[:3])}")
        elif missing:
            add("routing", "Outputs" + label, FAIL, f"Silent, but should play: {', '.join(dict.fromkeys(missing))}")
        else:
            add("routing", "Outputs" + label, PASS, f"{len({f['out'].channel for f in fits})} channels play the right input, all others are silent")
        for name, why in plan.quiet.items():
            add("protection", "Protection" + label, WARN, f"{name} is kept silent: {why}")
        if not fits:
            return
        who = lambda f: f["out"].name
        f = max(fits, key=lambda f: max(f["off_db"], f["over_db"]))
        if f["over_db"] > f["off_db"]:
            add("response", "Response" + label, _graded(f["over_db"], RESPONSE_DB), f"{who(f)} lets through {f['over_db']:.1f} dB too much at {f['over_hz']:.0f} Hz")
        else:
            add("response", "Response" + label, _graded(f["off_db"], RESPONSE_DB), f"Crossover, EQ and FIR as set. Largest difference {f['off_db']:.2f} dB ({who(f)}, {f['off_hz']:.0f} Hz)" if f["off_db"] <= RESPONSE_DB[0] else f"{who(f)} is {f['off_db']:.1f} dB off at {f['off_hz']:.0f} Hz")
        common = self._common(fits)
        f = max(fits, key=lambda f: abs(f["gain_db"] - common))
        off = f["gain_db"] - common
        add("level", "Level between outputs" + label, _graded(abs(off), LEVEL_DB), f"As set, within {abs(off):.2f} dB" if abs(off) <= LEVEL_DB[0] else f"{who(f)} is {abs(off):.1f} dB too {'loud' if off > 0 else 'quiet'}")
        top = self.limit_db or 0.0
        room = common - top
        most = self.cfg.audio.dsp_headroom_db + max((o.boost_db for o in plan.outs), default=0.0) + 1.0
        ceiling = self.path.ceiling
        if self.software and (ceiling is None or ceiling > top + 0.01):
            add("volume", "Maximum volume" + label, FAIL, "CamillaDSP has no volume control" if ceiling is None else f"CamillaDSP would allow {ceiling:.1f} dB, the maximum is {top:.1f} dB")
            room = most = 0.0
        text = f"At the maximum volume the outputs are at {common:.1f} dB: {top:.1f} dB set, {max(0.0, -room):.1f} dB kept free for the filters"
        add("volume", "Maximum volume" + label, FAIL if room > 0.1 else WARN if -room > most else PASS, f"{room:.1f} dB louder than the maximum volume allows" if room > 0.1 else text)
        wrong = list(dict.fromkeys(who(f) for f in fits if f["sign"] < 0))
        add("polarity", "Polarity" + label, FAIL if wrong else PASS, f"Turned around: {', '.join(wrong)}" if wrong else "As set")
        # The resampler's own time, or the way to the sound card and back: the same for all.
        shared = float(np.median([f["ms"] for f in fits])) if resampled or self.live else 0.0
        f = max(fits, key=lambda f: abs(f["ms"] - shared))
        off = f["ms"] - shared
        add("delay", "Delays" + label, _graded(abs(off), DELAY_MS), f"As set, within {abs(off):.3f} ms" if abs(off) <= DELAY_MS[0] else f"{who(f)} plays {abs(off):.2f} ms too {'late' if off > 0 else 'early'}")
        bass = [f for f in fits if "bass" in f]
        if bass:
            f = max(bass, key=lambda f: f["bass"])
            down = -f["bass"]
            grade = PASS if down >= TWEETER_DOWN_DB[0] else WARN if down >= TWEETER_DOWN_DB[1] else FAIL
            add("tweeter", "Tweeter safety" + label, grade, f"Bass up to {TWEETER_BASS_HZ:.0f} Hz is {down:.0f} dB down ({who(f)})" + ("" if grade == PASS else ". That is little protection: use a steeper or higher high-pass"))

    # ------------------------------------------------------------ noise, distortion, clipping
    def _peaks(self) -> list[tuple[dsp_expected.Out, float, float, float]]:
        """Per output channel: the frequency where it is loudest, and the phases that make left and right add up."""
        g, found = self.grid, []
        ok = (g.f >= 15) & (g.f <= min(18000.0, 0.4 * self.rate_in))
        for o in self.plan_now.outs:
            size = np.where(ok, o.size, 0)
            if size.max() <= 0:
                continue
            k = int(np.argmax(size > size.max() * 0.9999))
            found.append((o, float(g.f[k]), float(-np.angle(o.left[k])), float(-np.angle(o.right[k]))))
        return found

    def _test_tones(self) -> tuple[list[tuple[float, float, float]], float]:
        """One tone per output, all together, each where that output plays well."""
        g, tones = self.grid, {}
        for o in self.plan_now.outs:
            size = o.size
            ok = (g.f >= 25) & (g.f <= min(15000.0, 0.35 * self.rate_in)) & (size > size.max() * 0.7)
            if not ok.any():
                continue
            low, high = g.f[ok][0], g.f[ok][-1]
            f = round(float(np.clip(math.sqrt(low * high), 25, 15000)))
            if not any(abs(f - x) < 15 for x in tones):
                tones[f] = (float(f), 0.0, 0.0)
        level = 0.1 * self._under_limiter() / max(1, len(tones)) ** 0.5
        return list(tones.values()), level

    def noise(self, rate: int) -> None:
        tones, level = self._test_tones()
        if not tones or self.held:
            return
        out = self._play(_tones(rate, 4.0, tones, level), rate)
        n = 2 * out.rate
        window = np.kaiser(n, 20.0)
        f = np.arange(n // 2 + 1) / 2
        keep = (f >= 20) & (f <= min(20000.0, out.rate / 2))
        for hz, _l, _r in tones:
            keep &= np.abs(f - hz) > 6
        worst, name = -999.0, ""
        for o in self.plan_now.outs:
            y = out[o.channel][out.rate : out.rate + n]
            if len(y) < n:
                self.report.add(
                    "noise",
                    "Noise and distortion",
                    FAIL,
                    f"Recorded output was too short ({len(out) / out.rate:.2f} s of 4.0 s expected)",
                )
                return
            s = np.abs(np.fft.rfft(y * window)) ** 2
            rms = math.sqrt(2 * s[keep].sum() / n / np.sum(window**2))
            if (level_db := _db(rms * math.sqrt(2))) > worst:
                worst, name = level_db, o.name
        floor = self.noise_floor(out.rate)
        over = worst - floor
        bits = (-worst + (floor + 6.02 * self.bits)) / 6.02
        text = f"{worst:.0f} dB below full scale at worst ({name}): like {bits:.1f} bits, {self.bits} are set".replace("-", "", 1)
        self.report.add("noise", "Noise and distortion", _graded(over, NOISE_OVER_DB), text)

    def clipping(self, rate: int) -> None:
        if self.held:
            return
        parts, seen, gap = [], [], np.zeros((int(rate * 0.4), 2))
        for _o, hz, left, right in self._peaks():
            if not any(abs(hz - a) < 0.6 and math.cos(right - left - b) > 0.99 for a, b in seen):
                seen.append((hz, right - left))
                parts += [_tones(rate, 1.0, [(hz, left, right)], 0.9999, fade=0.3), gap]
        if not parts:
            return
        out = self._play(np.concatenate(parts), rate, "F32_LE")
        worst, count, name = 0.0, 0, ""
        for o in self.plan_now.outs:
            y = np.abs(out[o.channel])
            count += int((y > 1.0).sum())
            if y.max() > worst:
                worst, name = float(y.max()), o.name
        if count:
            self.report.add("clipping", "Clipping", FAIL, f"{count} samples clip at the maximum volume, {_db(worst):.1f} dB over ({name})")
        else:
            self.report.add("clipping", "Clipping", PASS, f"None at the maximum volume; {-_db(worst):.1f} dB left ({name})")
        out = self._play(np.concatenate([_loud(rate, 3.0), gap]), rate, "F32_LE")
        worst, name = max((float(np.abs(out[o.channel]).max()), o.name) for o in self.plan_now.outs)
        db = _db(worst)
        self.report.add("loud", "Loud music", WARN if worst > 1.0 else PASS, f"At the maximum volume it goes {db:.1f} dB over ({name}): lower the maximum volume or raise DSP Headroom by that much" if worst > 1.0 else f"{-db:.1f} dB left at the maximum volume ({name})")

    def conversion(self, rate: int, level: float = 0.3) -> None:
        """False tones made by a change of sample rate."""
        if self.held:
            return
        up = self.rate_out > rate
        tones = [0.431 * rate, 0.4535 * rate] if up else [0.47 * rate]
        if not up and tones[0] < 0.52 * self.rate_out:
            return
        out = self._play(_tones(rate, 4.0, [(f, 0.0, 0.0) for f in tones], level / len(tones)), rate)
        n = 2 * out.rate
        window = np.kaiser(n, 20.0)
        f = np.arange(n // 2 + 1) / 2
        look = f > rate / 2 + 200 if up else f > 20
        worst = max(np.abs(np.fft.rfft(out[o.channel][out.rate : out.rate + n] * window))[look].max() * 2 / window.sum() for o in self.plan_now.outs)
        db = _db(worst / level) - self.gain_db
        noise = self.noise_floor(out.rate, out.rate / 2) - 30 - _db(level) - self.gain_db  # what flat dither alone can look like
        self.report.add("conversion", f"Conversion {rate / 1000:g} to {out.rate / 1000:g} kHz", _graded(db, (max(FALSE_TONE_DB[0], noise), FALSE_TONE_DB[1])), f"False tones {-db:.0f} dB down")

    # ------------------------------------------------------------ the start of a stream
    def start(self, rate: int, volume: str, hold: bool = False) -> None:
        """With the box's own volume file: as loud as set from the first sample, and not muted."""
        if not self.software or self.held:
            return
        tones, level = self._test_tones()
        if not tones:
            return
        x = _tones(rate, 1.5, tones, level, fade=0.005)
        now, top = self._play(x, rate, volume=volume), self._play(x, rate)
        loud = max(self.plan_now.outs, key=lambda o: float(np.sqrt(np.mean(top[o.channel] ** 2)))).channel
        top_y, now_y = top[loud], now[loud]
        b0 = int(np.argmax(np.abs(top_y) > np.abs(top_y).max() / 10)) if np.abs(top_y).max() > 0 else 0
        a0 = int(np.argmax(np.abs(now_y) > np.abs(now_y).max() / 10)) if np.abs(now_y).max() > 1e-4 else b0
        size = lambda y, o, a, b: float(np.sqrt(np.mean(y[o + int(a * now.rate) : o + int(b * now.rate)] ** 2)))
        first = _db(size(now_y, a0, 0, 0.35)) - _db(size(top_y, b0, 0, 0.35)) + self.limit_db
        later = _db(size(now_y, a0, 0.7, 1.2)) - _db(size(top_y, b0, 0.7, 1.2)) + self.limit_db
        name, add = "Start of a stream", self.report.add
        muted = later < min(self.limit_db, self.now_db) - 40 and later < -75
        if max(first, later) > self.limit_db + 0.1:
            add("start", name, FAIL, f"Starts at {max(first, later):.1f} dB, above the maximum of {self.limit_db:.1f} dB")
        elif hold:
            add("start", name, WARN if muted else FAIL, "Held muted for a moment by a change of profile or a measurement. Run the check again" if muted else "Should be held muted now, but is not")
        elif muted and not self.cfg.volume.muted and self.now_db > -75:
            add("start", name, FAIL, "The next stream starts muted, although mute is off")
        elif self.cfg.volume.muted:
            add("start", name, PASS if muted else FAIL, "Muted, as set" if muted else "The next stream starts with sound, although mute is on")
        elif abs(later - self.now_db) > 0.5 or abs(first - self.now_db) > 1.0:
            if abs(later - self.now_db) > 0.5:
                add("start", name, WARN, f"The next stream starts at {later:.1f} dB, the volume is set to {self.now_db:.1f} dB")
            else:
                add("start", name, WARN, f"The next stream starts at {first:.1f} dB (settles to {later:.1f} dB), the volume is set to {self.now_db:.1f} dB")
        else:
            add("start", name, PASS, f"{later:.1f} dB from the first moment, as set")

    # ------------------------------------------------------------ everything
    def run(self, rates: tuple[int, ...] = (44100, 96000), volume: str | None = None, hold: bool = False) -> Report:
        steps: list[tuple[str, Callable[[], None]]] = [("CamillaDSP program", self.program)]
        self.rate_in = rates[0]
        for i, rate in enumerate(rates):
            steps.append((f"Response at {rate / 1000:g} kHz", lambda r=rate, m=i == 0: self.response(r, m)))
        steps += [("Noise and distortion", lambda: self.noise(rates[0])), ("Clipping", lambda: self.clipping(rates[0])), ("Conversion", lambda: self._conversions(rates))]
        if volume is not None:
            steps.append(("Start of a stream", lambda: self.start(rates[0], volume, hold)))
        for i, (name, step) in enumerate(steps):
            self.tell(i / len(steps), name)
            try:
                step()
            except CheckError as exc:
                self.report.add("run", name, FAIL, str(exc))
                break
            if name.startswith("Response") and not hasattr(self, "plan_now"):
                break  # the wrong number of channels: nothing else can be judged
        self.tell(1.0, "Done")
        return self.report

    def _conversions(self, rates: tuple[int, ...]) -> None:
        for rate in dict.fromkeys((*rates, 192000)):
            if self.path.template and self.kind != "rear" and self.path.output_rate(rate, self.loudest, self.limit_db) != rate:
                self.conversion(rate)


# ---------------------------------------------------------------- the process
def main(folder: Path) -> None:
    if hasattr(os, "nice"):
        os.nice(NICE)
    from app.audio import camilladsp

    job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    cfg = HydraConfig.model_validate(job["config"])
    camilladsp.set_config_provider(lambda: cfg)
    tell = lambda done, step: print(json.dumps({"done": round(done, 3), "step": step}), flush=True)
    check = DspCheck(cfg, BoxPath(job["source"], folder, job["camilla"]), kind=job["kind"], mimo=job["mimo"], tap=job["tap"], tell=tell)
    if line := job.get("line"):  # CamillaDSP records by itself and always resamples, to follow both clocks
        check.source, check.lfe, check.live, check.path.inputs = "input_b", len(line) > 2, True, tuple(line)
    report = check.run(tuple(job["rates"]), job["volume"], job["hold"])
    (folder / "result.json").write_text(json.dumps({"grade": report.grade, "checks": [asdict(c) for c in report.checks]}), encoding="utf-8")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
