"""Live loop tests with a Scarlett 16i16: Hydra plays, and the unit's own recording says what came out.

A private copy of everything a stream needs is made with Hydra's own code: ALSA configuration, CamillaDSP template
and volume file. So ALSA, Hydra's plugins, the start script and CamillaDSP all run for real on the real sound card,
while the box's own files and volume are not touched. The feeds to other boxes (rear DBA, AES67) end in this process:
no other box hears a test.

The unit's outputs were switched off before by ``loop_unit.Guard``. ``python -m app.system.loop_check FOLDER`` reads
``job.json`` and writes ``result.json``, like ``dsp_check``.
"""

from __future__ import annotations

import itertools
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

import numpy as np
import yaml
from app.config import HydraConfig
from app.system.dsp_check import (
    FAIL,
    FULL,
    PASS,
    TWEETER_BASS_HZ,
    TWEETER_DOWN_DB,
    VOLUME,
    WARN,
    BoxPath,
    CheckError,
    DspCheck,
    Report,
    _db,
    _graded,
    _sweep,
    _tones,
    _volume_text,
)
from app.system.loop_unit import channels_at

ALSA_CONF = Path("/usr/share/alsa/alsa.conf")
SETTLE_S = 2.6  # a 16i16 is silent for about 2 s after its rate changed
PROBE_DB = -50.0  # how loud the first tone is, before it is known that the cable is in
GAP_S = (3.0, 8.0)
ANALOG = {"thd": (-80.0, -60.0), "noise": (-90.0, -70.0), "hum": (-80.0, -60.0), "off": (0.5, 1.5)}  # (pass, warn), dB
REAR_MS = (0.3, 1.0)  # how far the rear may wander from its middle
_TAP_HDR = 23


class Cable(CheckError):
    """The test tone did not come back through the cable."""


# ---------------------------------------------------------------- the sound card
class Recorder:
    """Records all channels of the unit until ``stop``."""

    def __init__(self, card: int, folder: Path) -> None:
        self.card, self.folder = card, folder

    def start(self, rate: int) -> None:
        self.channels, self.path = channels_at(rate), self.folder / "rec.raw"
        self.path.unlink(missing_ok=True)
        cmd = ["arecord", "-q", "-D", f"hw:{self.card},0", "-t", "raw", "-f", "S32_LE", "-c", str(self.channels), "-r", str(rate), "--buffer-time=500000", "--period-time=20000", str(self.path)]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
        end = time.monotonic() + 5
        while not (self.path.exists() and self.path.stat().st_size):
            if self.proc.poll() is not None or time.monotonic() > end:
                self.proc.kill()
                raise CheckError(f"The 16i16 did not record: {self.proc.stderr.read().decode(errors='replace').strip()[-200:]}")
            time.sleep(0.02)

    def stop(self) -> tuple[np.ndarray, str]:
        """(frames x channels, what went wrong)"""
        self.proc.send_signal(signal.SIGINT)
        try:
            said = self.proc.communicate(timeout=5)[1].decode(errors="replace")
        except subprocess.TimeoutExpired:
            self.proc.kill()
            said = self.proc.communicate()[1].decode(errors="replace")
        raw = np.fromfile(self.path, "<i4")
        self.path.unlink(missing_ok=True)
        return raw[: len(raw) // self.channels * self.channels].reshape(-1, self.channels), "overrun" if "overrun" in said else ""


class Tap:
    """Takes the place of a sender to another box: keeps what the tee plugin gives it."""

    def __init__(self, path: str) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
        self.sock.bind(path)
        self.sock.settimeout(0.2)
        self.got: list[tuple[int, int, bytes]] = []
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self) -> None:
        while not self.done.is_set():
            try:
                m = self.sock.recv(1 << 18)
            except TimeoutError:
                continue
            except OSError:
                return
            if len(m) > _TAP_HDR and m[:1] == b"B":
                self.got.append((int.from_bytes(m[11:15], "little"), int.from_bytes(m[15:23], "little"), m[_TAP_HDR:]))

    def close(self) -> None:
        self.done.set()
        self.thread.join(2)
        self.sock.close()

    def samples(self) -> np.ndarray:
        if not self.got:
            return np.zeros((0, 2), "<i4")
        stream = self.got[-1][0]
        parts = [(pos, np.frombuffer(b, "<i4").reshape(-1, 2)) for s, pos, b in self.got if s == stream]
        out = np.zeros((max(p + len(b) for p, b in parts), 2), "<i4")
        for pos, b in parts:
            out[pos : pos + len(b)] = b
        return out


class LiveOutput:
    """What came out, in the form of ``dsp_check.Output``."""

    def __init__(self, data: np.ndarray, rate: int, channels: int) -> None:
        self.data, self.rate, self.channels, self.fmt = data, rate, channels, "S32_LE"

    def __len__(self) -> int:
        return len(self.data)

    def __getitem__(self, ch: int) -> np.ndarray:
        return self.data[:, ch] / FULL if ch < self.data.shape[1] else np.zeros(len(self.data))


def _without_hooks(text: str) -> str:
    """ALSA's own settings without the part that reads /etc/asound.conf: that is the playing system."""
    at = text.find("@hooks")
    if at < 0:
        return text
    depth, end = 0, text.index("[", at)
    while end < len(text):
        depth += {"[": 1, "]": -1}.get(text[end], 0)
        end += 1
        if depth == 0:
            break
    return text[:at] + text[end:]


class LivePath(BoxPath):
    """``BoxPath`` that plays through the sound card."""

    def __init__(self, folder: Path, cfg: HydraConfig, card: int, camilla: str, recorder=None, real_feeds: bool = False) -> None:
        from app.output import engine
        from app.system.os_tuning import RUNTIME_DIR

        self.box = folder / "box"
        self.box.mkdir(exist_ok=True)
        self.card, self.cfg, self.rec = card, cfg, recorder or Recorder(card, folder)
        self.conf = folder / "alsa.conf"
        base = _without_hooks(ALSA_CONF.read_text(encoding="utf-8"))
        # First with the files as they are, for the tests Hydra makes itself when it writes them.
        self.conf.write_text(f"{base}\n<{self.box / 'asound.conf'}>\n", encoding="utf-8")
        (self.box / "asound.conf").write_text("")
        os.environ["ALSA_CONFIG_PATH"] = str(self.conf)
        self.manager = engine.CamillaDSPManager(config_path=self.box / "camilladsp.yml")
        self.manager.configure_alsa_cdsp(cfg.audio, cfg.volume, asound_conf_path=self.box / "asound.conf", eq_cfg=cfg.eq)
        text = (self.box / "asound.conf").read_text(encoding="utf-8")
        if "Loopback" in text:
            raise CheckError("The sound for other boxes goes through ALSA's loopback here, so a test could be heard there. It needs Hydra's own ALSA plugin.")
        self.taps: list[str] = []
        if not real_feeds:
            text = text.replace(str(RUNTIME_DIR) + "/", str(self.box) + "/")
            self.taps = re.findall(r'"([^"]+\.sock)"', text)
        # Its own port would let Hydra's volume control reach this CamillaDSP.
        text = re.sub(r"cargs \[.*?\]", f'cargs [ -s "{self.manager.statefile_path}" -o "{self.box / "camilladsp.log"}" ]', text, flags=re.DOTALL)
        text = text.replace("/usr/local/bin/camilladsp", camilla)
        self.conf.write_text(f"{base}\n{text}", encoding="utf-8")
        self.last_rate, self.faults, self.short = 0, [], 0.0
        self.extra: np.ndarray | None = None
        self.offline = camilla  # for a run in memory
        self.slots: list[int] = []  # recording channels (from 0) that carry something else than their own playback
        super().__init__(self.manager.template_path.read_text(encoding="utf-8"), folder, camilla)

    @property
    def device_channels(self) -> int:
        mc = self.cfg.multichannel
        return mc.device_channels if mc.enabled else 2

    def use(self, template: str) -> None:
        self.source = template
        self.manager.template_path.write_text(template, encoding="utf-8")

    def _player(self, rate: int) -> list[str]:
        return ["aplay", "-q", "-D", "camilladsp", "-t", "raw", "-f", "S32_LE", "-c", "2", "-r", str(rate), "-"]

    def stream(self, x: np.ndarray, rate: int, volume: str, *, after_start: Callable[[], None] | None = None) -> None:
        """One track, as a player would play it.

        When ``after_start`` is given, it runs ~0.3 s after launching ``aplay`` so CamillaDSP opens
        the 16i16 playback stream (``0x01``) *before* ``arecord`` opens capture (``0x81``). On the
        Scarlett 16i16 4th Gen (``Implicit Feedback Mode: Yes``), opening ``arecord`` first causes
        CamillaDSP 4.1.3 to stall every ~42 ms and drop the rest of the track.
        """
        (self.box / VOLUME).write_text(volume, encoding="utf-8")
        env = {**os.environ, "HYDRA_CONFIG_PATH": str(self.box / "config.json")}
        pcm = np.clip(np.rint(x * FULL), -FULL, FULL - 1).astype("<i4").tobytes()
        duration = len(x) / rate
        began = time.monotonic()
        try:
            if after_start is None:
                res = subprocess.run(self._player(rate), input=pcm, env=env, capture_output=True, timeout=duration + 30, check=False)
                rc, said = res.returncode, res.stderr.decode(errors="replace")
            else:
                proc = subprocess.Popen(self._player(rate), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)
                timer = threading.Timer(0.3, after_start)
                timer.start()
                try:
                    _out, err = proc.communicate(input=pcm, timeout=duration + 30)
                finally:
                    timer.cancel()
                if not timer.finished.is_set():
                    after_start()
                rc, said = proc.returncode, (err or b"").decode(errors="replace")
        except subprocess.TimeoutExpired as exc:
            raise CheckError("The player did not finish: the sound card or CamillaDSP stands still.") from exc
        if rc:
            raise CheckError(f"The player could not play: {said.strip()[-300:]}")
        if "underrun" in said:
            self.faults.append("the player ran dry")
        if isinstance(self.rec, Recorder):
            remaining = duration - (time.monotonic() - began)
            if remaining > 0:
                time.sleep(remaining)

    def listen(self, rate: int) -> None:
        self.rec.start(rate)
        time.sleep(SETTLE_S if rate != self.last_rate else 0.3)
        self.last_rate = rate

    def play(self, x: np.ndarray, rate: int, *, volume: str, limit_db: float | None, fmt: str = "") -> LiveOutput:
        self.short = 0.0
        out_rate = self.output_rate(rate, volume, limit_db)
        conf = yaml.safe_load(self.source.replace("$", ""))
        self.ceiling = next((float(f["parameters"].get("limit", 50.0)) for f in (conf.get("filters") or {}).values() if f.get("type") == "Volume"), None)
        channels = int(conf["devices"]["playback"]["channels"])
        feeds = self.taps if channels > self.device_channels else []  # a plain test signal goes to the card only
        for path in feeds:
            Path(path).unlink(missing_ok=True)
        taps = [Tap(p) for p in feeds]
        real_rec = isinstance(self.rec, Recorder)
        play_x = x
        if real_rec:
            pad = np.zeros((int(0.6 * rate), x.shape[1]), dtype=x.dtype)
            tail = np.zeros((int(0.25 * rate), x.shape[1]), dtype=x.dtype)
            play_x = np.concatenate([pad, x, tail])
            started = threading.Event()
            start_err: list[Exception] = []

            def _start_rec() -> None:
                if started.is_set():
                    return
                started.set()
                try:
                    self.rec.start(out_rate)
                    self.last_rate = out_rate
                except Exception as exc:
                    start_err.append(exc)

            try:
                self.stream(play_x, rate, volume, after_start=_start_rec)
                if start_err:
                    raise start_err[0]
                time.sleep(0.8)
            finally:
                data, fault = self.rec.stop() if started.is_set() else (np.zeros((0, channels), "<i4"), "")
                for t in taps:
                    t.close()
        else:
            self.listen(out_rate)
            try:
                self.stream(x, rate, volume)
                time.sleep(0.4)
            finally:
                data, fault = self.rec.stop()
                for t in taps:
                    t.close()
        if fault:
            self.faults.append("the recording lost samples")
        own = [c for c in range(min(channels, data.shape[1])) if c not in self.slots]
        loud = np.flatnonzero(data[:, own].any(axis=1))
        if not len(loud):
            raise CheckError("Nothing came back inside the 16i16, so nothing reached it over USB.")
        first, last = int(loud[0]), int(loud[-1])
        want = len(x) * out_rate / rate
        if last - first + 1 < want - 0.02 * out_rate:
            self.short = max(self.short, (want - (last - first + 1)) / out_rate)
        body = data[first:]
        self.extra = body[:, self.slots] / FULL if self.slots else None
        if self.slots:
            body = body.copy()
            body[:, self.slots] = 0
        if taps:
            # The plugin gives card and feeds the same frames, and the feeds are counted from the first one. Not from
            # their first sound: that is a matter of luck with dither, and of their delay without.
            begin = self._silent_start(play_x, rate, volume, limit_db, conf, own)
            columns = [body[:, : self.device_channels]]
            for t in taps:
                s = t.samples()[begin:]
                pad = np.zeros((len(body), 2), "<i4")
                pad[: min(len(s), len(body))] = s[: len(body)]
                columns.append(pad)
            body = np.concatenate(columns, axis=1)
        self.last = LiveOutput(body, out_rate, channels)
        return self.last

    def _silent_start(self, x: np.ndarray, rate: int, volume: str, limit_db: float | None, conf: dict, own: list[int]) -> int:
        """How many frames the card plays before the first one that is not all zeros."""
        if any(f.get("type") == "Dither" for f in (conf.get("filters") or {}).values()):
            return 0
        for n in (rate, len(x)):
            out = BoxPath(self.source, self.folder, self.offline).play(x[:n], rate, volume=volume, limit_db=limit_db, fmt="S32_LE")
            at = [int(np.argmax(out[c] != 0)) for c in own if out[c].any()]
            if at:
                return min(at)
        return 0


def straight(card: int, channels: int, to: dict[int, int]) -> str:
    """A CamillaDSP template that changes nothing: input side -> output channels (from 0)."""
    mapping = [{"dest": ch, "sources": [{"channel": src, "gain": 0.0, "inverted": False}]} for ch, src in to.items()]
    conf = {
        "devices": {
            "samplerate": "$samplerate$", "chunksize": "$chunksize$", "enable_rate_adjust": False,
            "capture": {"type": "Stdin", "channels": "$channels$", "format": "$format$"},
            "playback": {"type": "Alsa", "channels": channels, "device": f"hw:{card},0", "format": "S32_LE"},
        },
        "mixers": {"straight": {"channels": {"in": 2, "out": channels}, "mapping": mapping}},
        "filters": {}, "pipeline": [{"type": "Mixer", "name": "straight"}],
    }  # fmt: skip
    text = yaml.safe_dump(conf, sort_keys=False)
    for t in ("$samplerate$", "$channels$", "$format$", "$chunksize$"):
        text = text.replace(f"'{t}'", t)
    return text


# ---------------------------------------------------------------- the tests
class LoopCheck:
    def __init__(self, job: dict, folder: Path, tell: Callable[[float, str], None], recorder=None) -> None:
        from app.audio import camilladsp as cdsp
        from app.audio import mimo_play
        from app.audio import multichannel as mc

        self.job, self.tell, self.report = job, tell, Report()
        self.cfg = cfg = HydraConfig.model_validate(job["config"])
        cdsp.set_config_provider(lambda: cfg)
        self.card = int(job["card"])
        self.path = LivePath(folder, cfg, self.card, job["camilla"], recorder, real_feeds=job["do"] == "rear")
        self.path.slots = [n - 1 for n in job.get("slots") or []]
        self.path.offline = job.get("offline") or job["camilla"]
        many = cfg.multichannel.enabled
        self.check = DspCheck(cfg, self.path, kind="multichannel" if many else "stereo", mimo=many and mimo_play.active(cfg, "input_a") is not None, tap=many and mc.dba_tap_active(cfg))
        self.check.live, self.check.report = True, self.report
        self.own = self.path.source
        fixed = mc.fixed_rate(cfg) if many else None
        self.rate = fixed or 96000  # what the unit runs at for the plain signals
        self.fixed = fixed is not None
        self.data: dict = {}

    def run(self) -> Report:
        try:
            {"live": self.live, "rates": self.rates, "socket": self.socket, "rear": self.rear}[self.job["do"]]()
        except Cable as exc:
            self.data["cable"] = str(exc)
        except CheckError as exc:
            self.report.add("run", "Test run", FAIL, str(exc))
        return self.report

    # ------------------------------------------------------------ inside the 16i16
    def exact(self) -> None:
        """5 seconds of 24 bit noise over USB and back. The outputs are off, so its level does not matter."""
        n = self.rate * 5
        sent = np.random.default_rng(3).integers(-(2**23), 2**23, (n, 2))
        sent[0] = [1, -1]
        self.path.use(straight(self.card, channels_at(self.rate), {0: 0, 1: 1}))
        try:
            got = self.path.play(sent / 2**23, self.rate, volume=_volume_text(0, False), limit_db=None).data
        finally:
            self.path.use(self.own)
        got = got[:n, :2] >> 8
        if len(got) == n and (got == sent).all():
            self.report.add("exact", "USB both ways", PASS, f"{n:,} samples at {self.rate / 1000:g} kHz came back unchanged, all 24 bits")
            return
        same = got == sent[: len(got)]
        wrong = int((~same.all(axis=1)).sum()) + n - len(got)
        at = int(np.argmax(~same.all(axis=1))) / self.rate if len(got) and not same.all() else len(got) / self.rate
        self.report.add("exact", "USB both ways", FAIL, f"{wrong:,} of {n:,} samples changed or missing, the first after {at:.2f} s")

    def live(self) -> None:
        self.tell(0.05, "USB both ways, sample by sample")
        self.exact()
        self.check.rate_in = 44100
        self.tell(0.25, "Your settings at 44.1 kHz")
        self.check.response(44100)
        self.tell(0.45, "Your settings at 96 kHz")
        self.check.response(96000, main=False)
        if hasattr(self.check, "plan_now"):
            self.tell(0.65, "Noise and distortion")
            self.check.noise(44100)
            self.tell(0.8, "Start of a stream")
            v = self.cfg.volume
            self.check.start(44100, _volume_text(self.check.now_db, v.muted))
            self.tell(0.9, "Live sound against the calculation")
            self._same()

    def _same(self, rate: int = 44100, seconds: float = 10.0) -> None:
        """Dense sound, live and worked out in memory: every sample on every channel must be the same, but for dither.
        A gap shows here even where dither fills it."""
        rng = np.random.default_rng(6)
        x = rng.normal(0, 0.05, (int(rate * seconds), 2))
        how = {"volume": self.check.loudest, "limit_db": self.check.limit_db}
        live = self.path.play(x, rate, **how)
        calm = BoxPath(self.own, self.path.folder, self.path.offline).play(x, rate, fmt="S32_LE", **how)
        a = np.stack([live[c] for c in range(live.channels)], 1)
        b = np.stack([calm[c] for c in range(calm.channels)], 1)
        # Card and feeds each by themselves: with dither the first frame or two can be all zeros on one of them only.
        # How they lie against each other is what the delay check looks at.
        edges = [0, *range(min(self.path.device_channels, live.channels), live.channels + 1, 2)]
        tol = 6 * 2.0 ** (1 - self.check.bits)
        bad_edges: list[tuple[float, float]] = []
        edge_notes: list[str] = []
        for lo, hi in itertools.pairwise(edges):
            hits = _compare(a[:, lo:hi], b[:, lo:hi], tol, live.rate)
            if hits:
                bad_edges.extend(hits)
                edge_notes.append(f"ch {lo + 1}-{hi}: len live={len(a)} calm={len(b)}")
        found = sorted(bad_edges)
        if found or self.path.short or self.path.faults:
            said = [f"{abs(ms):.1f} ms {'of silence or repeated sound put in' if ms > 0 else 'missing'} after {at:.1f} s" if ms else f"wrong samples after {at:.1f} s" for at, ms in found[:3]]
            said += edge_notes
            said += [f"{self.path.short * 1000:.0f} ms missing at the end"] * bool(self.path.short) + list(dict.fromkeys(self.path.faults))
            self.report.add("same", "Live sound", FAIL, "; ".join(said))
        else:
            self.report.add("same", "Live sound", PASS, f"{seconds:.0f} s on {live.channels} channels are the same as worked out in memory, sample by sample. No gap")

    # ------------------------------------------------------------ changes of the sample rate
    def rates(self) -> None:
        """Many tracks in a row, each with another rate and volume. Between some of them mute goes on and off."""
        rates = [44100, 96000, 44100, 48000, 88200, 192000, 44100, 176400, 96000, 48000, 192000, 44100]
        check, seconds = self.check, 2.0
        check.rate_in = 44100
        g = _grid(self.rate if self.fixed else 44100)
        check.plan_now, check.grid = check.plan(g), g
        tones, level = check._test_tones()
        if not tones or check.held:
            self.report.add("changes", "Sample rate changes", WARN, check.held or "No output plays anything")
            return
        top = check.limit_db if check.software else 0.0
        steps = [top - d for d in (6.0, 14.0, 10.0, 20.0)] if check.software else [0.0]
        volumes = [steps[i % len(steps)] for i in range(len(rates))]
        found = self._in_one(rates, volumes, tones, level, seconds) if self.fixed else self._one_by_one(rates, volumes, tones, level, seconds)
        loudest = max((f["db"] - v for f, v in zip(found, volumes, strict=True) if f), default=0.0)
        silent = [i for i, f in enumerate(found) if f is None or f["db"] - volumes[i] < loudest - 40]
        name = "Sample rate changes"
        if silent:
            i = silent[0]
            self.report.add("changes", name, FAIL, f"{len(silent)} of {len(rates)} tracks were silent, the first one track {i + 1} ({rates[i] / 1000:g} kHz)")
            return
        off = [f["db"] - found[0]["db"] - (volumes[i] - volumes[0]) for i, f in enumerate(found)]
        worst = max(range(len(off)), key=lambda i: abs(off[i]))
        self.report.add("changes", name, PASS, f"All {len(rates)} tracks played, from 44.1 to 192 kHz in mixed order")
        self.report.add("levels", "Volume after each change", _graded(abs(off[worst]), (0.3, 1.0)), "Every track started at the volume set just before it" if abs(off[worst]) <= 0.3 else f"Track {worst + 1} was {abs(off[worst]):.1f} dB too {'loud' if off[worst] > 0 else 'quiet'}")
        short = min(f["s"] for f in found)
        self.report.add("whole", "Whole tracks", PASS if short >= seconds - 0.05 else FAIL, "No track lost its beginning or end" if short >= seconds - 0.05 else f"A track played {(seconds - short) * 1000:.0f} ms too short")
        gaps = [f["gap"] for f in found if f.get("gap") is not None]
        if gaps:
            what = "Silence between tracks" if self.fixed else "Time until a track is heard"
            more = "" if self.fixed else ". The 16i16 itself is silent for about 2 s after a change of rate"
            self.report.add("gaps", what, _graded(max(gaps), GAP_S), f"{np.median(gaps):.1f} s typically, {max(gaps):.1f} s at most{more}")

    def _in_one(self, rates, volumes, tones, level, seconds) -> list[dict | None]:
        if isinstance(self.path.rec, Recorder):
            # On the Scarlett 16i16 4th Gen (Implicit Feedback Mode: Yes), every new CamillaDSP
            # launch must open playback before arecord opens capture, so record each track with
            # the same start order as LivePath.play().
            out: list[dict | None] = []
            for i, (rate, db) in enumerate(zip(rates, volumes, strict=True)):
                self.tell(0.05 + 0.85 * i / len(rates), f"Track {i + 1} of {len(rates)}: {rate / 1000:g} kHz")
                started = threading.Event()
                start_err: list[Exception] = []

                def _start_rec(started=started, start_err=start_err) -> None:
                    if started.is_set():
                        return
                    started.set()
                    try:
                        self.path.rec.start(self.rate)
                        self.path.last_rate = self.rate
                    except Exception as exc:
                        start_err.append(exc)

                try:
                    self._track(i, rate, db, tones, level, seconds, lead_s=0.6, after_start=_start_rec)
                    if start_err:
                        raise start_err[0]
                    time.sleep(0.8)
                finally:
                    data, fault = self.path.rec.stop() if started.is_set() else (np.zeros((0, channels_at(self.rate)), "<i4"), "")
                if fault:
                    raise CheckError("The recording lost samples, so this test says nothing. Run it again.")
                own = [c for c in range(min(self.path.device_channels, data.shape[1])) if c not in self.path.slots]
                busy = np.flatnonzero(data[:, own].any(axis=1))
                if not len(busy):
                    out.append(None)
                    continue
                a, b = int(busy[0]), int(busy[-1]) + 1
                db_got = _db(math.sqrt(float(np.mean((data[a:b][:, own].astype(float) / FULL) ** 2))) + 1e-12)
                out.append(None if db_got < -125 else {"db": db_got, "s": (b - a) / self.rate, "gap": None})
            return out
        self.path.listen(self.rate)
        try:
            for i, (rate, db) in enumerate(zip(rates, volumes, strict=True)):
                self.tell(0.05 + 0.85 * i / len(rates), f"Track {i + 1} of {len(rates)}: {rate / 1000:g} kHz")
                self._track(i, rate, db, tones, level, seconds)
            time.sleep(0.4)
        finally:
            data, fault = self.path.rec.stop()
        if fault:
            raise CheckError("The recording lost samples, so this test says nothing. Run it again.")
        own = [c for c in range(min(self.path.device_channels, data.shape[1])) if c not in self.path.slots]
        busy = data[:, own].any(axis=1)
        parts = _parts(busy, self.rate // 10)
        parts = [(a, b) for a, b in parts if b - a > 0.2 * self.rate]
        out = []
        for i in range(len(rates)):
            if i >= len(parts):
                out.append(None)
                continue
            a, b = parts[i]
            db = _db(math.sqrt(float(np.mean((data[a:b][:, own].astype(float) / FULL) ** 2))) + 1e-12)
            quiet = db < -125
            out.append(None if quiet else {"db": db, "s": (b - a) / self.rate, "gap": (a - parts[i - 1][1]) / self.rate if i else None})
        return out

    def _one_by_one(self, rates, volumes, tones, level, seconds) -> list[dict | None]:
        out: list[dict | None] = []
        for i, (rate, db) in enumerate(zip(rates, volumes, strict=True)):
            self.tell(0.05 + 0.85 * i / len(rates), f"Track {i + 1} of {len(rates)}: {rate / 1000:g} kHz")
            self.path.rec.start(rate)
            began = time.monotonic()
            self._track(i, rate, db, tones, level, seconds + SETTLE_S)
            time.sleep(0.4)
            took = time.monotonic() - began
            data, _fault = self.path.rec.stop()
            busy = np.flatnonzero(data[:, :2].any(axis=1))
            if not len(busy):
                out.append(None)
                continue
            a, b = int(busy[0]), int(busy[-1]) + 1
            tail = data[max(a, b - rate) : b, :2].astype(float) / FULL
            out.append({"db": _db(math.sqrt(float(np.mean(tail**2))) + 1e-12), "s": seconds if b - a > seconds * rate else (b - a) / rate, "gap": max(0.0, a / rate - max(0.0, len(data) / rate - took))})
        return out

    def _track(self, i: int, rate: int, db: float, tones, level: float, seconds: float, *, lead_s: float = 0.0, after_start: Callable[[], None] | None = None) -> None:
        if i % 4 == 2:  # muted between two tracks, and off again before the next one
            (self.path.box / VOLUME).write_text(_volume_text(db, True), encoding="utf-8")
        usable = [t for t in tones if t[0] < 0.4 * rate]
        sig = _tones(rate, seconds, usable, level, fade=0.005)
        if lead_s > 0:
            sig = np.concatenate([np.zeros((int(lead_s * rate), sig.shape[1]), dtype=sig.dtype), sig])
        self.path.stream(sig, rate, _volume_text(db, False), after_start=after_start)

    # ------------------------------------------------------------ a cable from one socket to a spare input
    def socket(self) -> None:
        self.tell(0.05, "Looking for the cable")
        ways = [int(c) - 1 for c in self.job["channels"]]
        gain = self._probe(ways)
        self.data["gain_db"] = [round(g, 2) for g in gain]
        if "spdif" in self.job["what"]:
            self.tell(0.1, "Exact data through the cable")
            self._through_spdif(ways)
        if "sockets" in self.job["what"]:
            self.tell(0.2, "Your settings through this socket")
            self._as_set(ways)
        if "analog" in self.job["what"] and self.job["kind"] == "analog":
            self.tell(0.6, "Sound quality of the analog output")
            self._quality(ways[0], gain[0])

    def _through_spdif(self, ways: list[int]) -> None:
        """24 bit noise out of the S/PDIF output and in again. A plug that carries it back goes to no loudspeaker."""
        n = self.rate * 5
        sent = np.random.default_rng(5).integers(-(2**23), 2**23, (n, 2))
        self._straight(sent / 2**23, {c: i for i, c in enumerate(ways)})
        back = np.rint(self.path.extra * 2**23).astype(np.int64)
        at = next((i for i in range(max(0, min(4096, len(back) - 8))) if (back[i : i + 8] == sent[:8]).all()), None)
        rate = f"{self.rate / 1000:g} kHz"
        if at is None or len(back) - at < n:
            self.report.add("spdif", "S/PDIF, bit by bit", FAIL, f"What came back at {rate} is not what was sent. Something changes the sound, or samples are missing at the start")
            return
        wrong = (back[at : at + n] != sent).any(axis=1)
        self.report.add("spdif", "S/PDIF, bit by bit", FAIL if wrong.any() else PASS, f"{int(wrong.sum()):,} of {n:,} samples at {rate} are wrong, the first after {int(np.argmax(wrong)) / self.rate:.2f} s" if wrong.any() else f"{n:,} samples at {rate} came back unchanged, all 24 bits")

    def _straight(self, x: np.ndarray, to: dict[int, int]) -> LiveOutput:
        self.path.use(straight(self.card, channels_at(self.rate), to))
        try:
            return self.path.play(x, self.rate, volume=_volume_text(0, False), limit_db=None)
        finally:
            self.path.use(self.own)

    def _probe(self, ways: list[int]) -> list[float]:
        """A quiet tone first: only when it comes back through the cable may anything louder be played."""
        x = _tones(self.rate, 1.2, [(1000.0, 0.0, 0.0)], 10 ** (PROBE_DB / 20))
        inside = self._straight(x, {c: i for i, c in enumerate(ways)})
        n = self.rate // 2
        a, w = self.rate // 4, np.hanning(n)
        bin_ = lambda y, hz=1000: abs(np.dot(y[a : a + n] * w, np.exp(-2j * np.pi * hz * np.arange(n) / self.rate))) * 2 / w.sum()
        out = []
        for i, c in enumerate(ways):
            back, sent = self.path.extra[:, i], inside[c]
            tone = bin_(back)
            if tone < 10 ** ((PROBE_DB - 40) / 20) or tone < 8 * max(bin_(back, hz) for hz in (870, 940, 1070, 1140)):
                knob = f" Is {self.job['cable']['knob']} on the front turned up?" if self.job["cable"].get("knob") else ""
                raise Cable(f"The quiet test tone did not come back. Is the cable in {self.job['cable']['from']} and in {self.job['cable']['to']}?{knob}")
            out.append(_db(tone) - _db(bin_(sent)))
        return out

    def _as_set(self, ways: list[int]) -> None:
        """With the box's own settings: right sound at this socket, and for a tweeter no bass."""
        before = len(self.report.checks)
        self.check.response(self.rate)
        bad = [c for c in self.report.checks[before:] if c.grade == FAIL]
        self.report.checks[before:] = bad  # what is inside has its own test; here only if it is wrong
        for i, c in enumerate(ways):
            o = next((o for o in self.check.plan_now.outs if o.channel == c), None)
            if o is None:
                continue
            sent, back = self.path.last[c], self.path.extra[:, i]
            if self.job["kind"] == "spdif":
                self._digital(o.name, sent, back)
            else:
                self._analog(o, sent, back)

    def _digital(self, name: str, sent: np.ndarray, back: np.ndarray) -> None:
        n = min(len(sent), len(back), 6 * self.rate)
        lag = int(np.argmax(np.abs(np.fft.irfft(np.fft.rfft(back[:n], 2 * n) * np.conj(np.fft.rfft(sent[:n], 2 * n))))))
        lag = lag if lag < n else lag - 2 * n
        a, b = (sent[: n - lag], back[lag:n]) if lag >= 0 else (sent[-lag:n], back[: n + lag])
        wrong = int((np.abs(a - b) > 2**-23).sum())
        self.report.add("socket", f"S/PDIF output: {name}", PASS if not wrong else FAIL, f"{len(a):,} samples through the cable, {f'{wrong:,} of them wrong' if wrong else 'all as they should be'}")

    def _analog(self, o, sent: np.ndarray, back: np.ndarray) -> None:
        where = self.job["cable"]["from"]
        if np.abs(back).max() > 0.985:
            self.report.add("socket", f"{where}: {o.name}", FAIL, "The input is overloaded. Turn its gain down, or the output level, and run it again")
            return
        t = _transfer(sent, back, self.rate)
        sign = -t["sign"] if self.job.get("turned") else t["sign"]
        grade = _graded(t["off_db"], ANALOG["off"])
        text = f"Plays {o.name} as set, within {t['off_db']:.1f} dB up to {t['top_hz'] / 1000:.0f} kHz" if grade == PASS else f"{o.name} is {t['off_db']:.1f} dB off at {t['off_hz']:.0f} Hz"
        self.report.add("socket", f"{where}: {o.name}", grade, text)
        if sign < 0:
            self.report.add("polarity", f"{where}: polarity", FAIL, "Turned around between Hydra and the input: check the cable")
        if o.role == "tweeter":
            down = _bass_down(back, self.rate)
            grade = PASS if down >= TWEETER_DOWN_DB[0] else WARN if down >= TWEETER_DOWN_DB[1] else FAIL
            self.report.add("tweeter", f"{where}: tweeter safety", grade, f"Bass up to {TWEETER_BASS_HZ:.0f} Hz at this socket is {down:.0f} dB down" + ("" if grade == PASS else ". Do not connect a tweeter to it"))

    def _quality(self, way: int, gain: float) -> None:
        """Without any filter: how clean this output and the input are together."""
        where, rate = self.job["cable"]["from"], self.rate
        level = min(-1.0, -4.0 - gain)
        silence = np.zeros((2 * rate, 2))
        silence[0] = 2**-20  # so that the start is found
        tone = _tones(rate, 3.0, [(1000.0, 0.0, 0.0)], 10 ** (level / 20))
        sweep = _sweep(rate, 3) * 10 ** ((level - 6) / 20)
        self._straight(np.concatenate([silence, tone, np.stack([sweep, sweep], 1)]), {way: 0})
        back, sent = self.path.extra[:, 0], self.path.last[way]
        quiet = back[rate // 2 : rate // 2 + rate]
        s, f = _spectrum(quiet, rate)
        band = (f >= 20) & (f <= 20000)
        noise = 10 * math.log10(s[band].sum() + 1e-30) + 3.01
        hums = {hz: 10 * math.log10(max(s[np.abs(f - k * hz) <= 2].sum() for k in (1, 2, 3)) + 1e-30) + 3.01 for hz in (50, 60)}
        hz = max(hums, key=hums.get)
        s, f = _spectrum(back[2 * rate + rate : 2 * rate + 2 * rate], rate)
        near = np.abs(f - 1000) <= 5
        band = (f >= 20) & (f <= 20000)
        thd = 10 * math.log10(s[band & ~near].sum() / s[near].sum())
        t = _transfer(sent[5 * rate :], back[5 * rate :], rate)
        add = self.report.add
        add("noise", f"{where}: noise", _graded(noise, ANALOG["noise"]), f"{-noise:.0f} dB below full scale with nothing playing")
        add("hum", f"{where}: hum", _graded(hums[hz], ANALOG["hum"]), f"{hz} Hz and its multiples are {-hums[hz]:.0f} dB below full scale" + ("" if hums[hz] <= ANALOG["hum"][0] else ". Look for a ground loop or a power supply next to the cable"))
        add("thd", f"{where}: distortion and noise", _graded(thd, ANALOG["thd"]), f"{-thd:.0f} dB below a 1 kHz tone ({100 * 10 ** (thd / 20):.4f} %)")
        add("flat", f"{where}: frequency response", _graded(t["off_db"], ANALOG["off"]), f"Even within {t['off_db']:.2f} dB from 20 Hz to {t['top_hz'] / 1000:.0f} kHz" if t["off_db"] <= ANALOG["off"][0] else f"{t['off_db']:.1f} dB off at {t['off_hz']:.0f} Hz")
        self.data["level_db"] = round(gain, 2)

    # ------------------------------------------------------------ the rear box, by cable
    def rear(self) -> None:
        """Bass noise to the rear box over the real network link. Its DAC comes back by cable, and the front is
        recorded inside: how much later the rear plays, twice a second."""
        from app.audio import mimo_play
        from app.system import dsp_expected

        seconds, rate, low = int(self.job["seconds"]), self.rate, 960  # 960 a second is plenty for bass
        g = dsp_expected.Grid(rate, 4, 200.0)
        plan, rear = self.check.plan(g), dsp_expected.rear(self.cfg, g).outs[0]
        feed = [o.left + o.right for o in plan.outs if o.bus == mimo_play.REAR]
        if len(feed) != 2:
            raise CheckError("The rear box gets no sound from the present settings.")
        hr = rear.left * feed[0] + rear.right * feed[1]
        use = (g.f >= 18) & (np.abs(hr) > np.abs(hr).max() * 0.2)
        front = max((o for o in plan.outs if o.channel < self.path.device_channels), key=lambda o: float(np.min(np.abs(o.left + o.right)[use])))
        hf = front.left + front.right
        if np.min(np.abs(hf)[use]) < 1e-4:
            raise CheckError("No front output plays the bass that the rear box plays, so there is nothing to compare with.")
        want = np.where(use, hr / np.where(hf == 0, 1, hf), 0)
        volume = _volume_text(self.check.now_db, False)
        loop = (rear_noise(rate) * FULL).astype("<i4")
        n, both = len(loop), np.stack([loop, loop], 1)
        (self.path.box / VOLUME).write_text(volume, encoding="utf-8")
        env = {**os.environ, "HYDRA_CONFIG_PATH": str(self.path.box / "config.json")}
        self.path.rec.start(rate)
        player = subprocess.Popen(self.path._player(rate), stdin=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        stop = threading.Event()

        def feed() -> None:
            try:
                while not stop.is_set():
                    for i in range(0, n, rate // 4):
                        if stop.is_set():
                            break
                        player.stdin.write(both[i : i + rate // 4].tobytes())
            except OSError:
                pass

        threading.Thread(target=feed, daemon=True).start()
        rows = self._follow(player, front.channel, rate, low, seconds, want, g)
        stop.set()
        player.kill()
        self.path.rec.stop()
        self._rear_result(rows, seconds)

    def _follow(self, player, front: int, rate: int, low: int, seconds: int, want: np.ndarray, g) -> list[tuple[float, float, float, float]]:
        """(second, ms late against the settings, level, its quietest tenth of a second) twice a second, over the last
        four seconds each time. Reads the growing recording."""
        rec, step, width = self.path.rec, rate // low, 4 * low
        a = np.zeros(0)
        b = np.zeros(0)
        rows: list[tuple[float, float, float, float]] = []
        began, at, done = time.monotonic(), 0, 0
        slot = self.path.slots[0]
        while time.monotonic() - began < seconds + 8:
            time.sleep(0.5)
            if player.poll() is not None:
                raise CheckError(f"The player stopped: {player.stderr.read().decode(errors='replace').strip()[-200:]}")
            with rec.path.open("rb") as fh:
                fh.seek(at * rec.channels * 4)
                raw = np.fromfile(fh, "<i4")
            frames = len(raw) // rec.channels // step * step
            if not frames:
                continue
            block = raw[: frames * rec.channels].reshape(-1, rec.channels)
            at += frames
            a = np.concatenate([a, block[:, front].reshape(-1, step).mean(axis=1) / FULL])
            b = np.concatenate([b, block[:, slot].reshape(-1, step).mean(axis=1) / FULL])
            while len(a) - done >= width:
                x, y = a[done : done + width], b[done : done + width]
                if np.abs(x).max() > 1e-6:
                    dips = y[-low // 2 :].reshape(5, -1).std(axis=1)
                    rows.append(((done + width) / low, *_late(x, y, low, want, g), _db(float(dips.min()) + 1e-12)))
                    if rows[-1][0] - rows[0][0] > 8 and max(r[2] for r in rows) < -110:
                        raise Cable(f"The rear box's sound did not come back. Is its DAC on, and the cable in {self.job['cable']['to']}?")
                done += low // 2
            self.tell(min(0.99, (time.monotonic() - began) / (seconds + 8)), "Following the rear box")
        return rows

    def _rear_result(self, rows: list[tuple[float, float, float, float]], seconds: int) -> None:
        if len(rows) < 10:
            raise CheckError("Too little was recorded.")
        level = np.array([r[2] for r in rows])
        good = (level > np.median(level) - 10) & (np.array([r[3] for r in rows]) > np.median(level) - 30)
        ms, when = np.array([r[1] for r in rows]), np.array([r[0] for r in rows])
        start = when[0]
        steady = good & (when > start + 5)
        middle = float(np.median(ms[steady]))
        far = np.abs(ms[steady] - middle)
        worst = int(np.argmax(far))
        add = self.report.add
        add("steady", "Rear timing", _graded(float(far.max()), REAR_MS), f"Within {far.max():.2f} ms of its middle for {seconds} s, typically {np.median(far):.3f} ms" if far.max() <= REAR_MS[0] else f"Up to {far.max():.2f} ms off, {when[steady][worst] - start:.0f} s after the start; {int((far > REAR_MS[0]).sum())} of {int(steady.sum())} half seconds are more than {REAR_MS[0]:g} ms off")
        early = good & (when <= start + 5)
        if early.any():
            add("first", "First 5 seconds of a stream", _graded(float(np.abs(ms[early] - middle).max()), REAR_MS), f"Up to {np.abs(ms[early] - middle).max():.2f} ms off its later middle")
        lost = int((~good).sum())
        add("lost", "Rear dropouts", FAIL if lost else PASS, f"The rear was silent for a moment or too quiet in {lost} of {len(rows)} half seconds" if lost else "None")
        add("late", "Rear DAC and cable", PASS, f"The rear comes {middle:+.2f} ms against its setting. That is the way through its DAC, the 16i16's input and the network link, and is not an error")
        self.data["rear_ms"] = round(middle, 3)


def rear_noise(rate: int) -> np.ndarray:
    """8 seconds of bass, 15 to 120 Hz, that can be repeated without a seam."""
    rng, n = np.random.default_rng(8), rate * 8
    f = np.fft.rfftfreq(n, 1 / rate)
    loop = np.fft.irfft(np.where((f >= 15) & (f <= 120), np.exp(2j * np.pi * rng.random(len(f))), 0), n)
    return loop / np.abs(loop).max() * 0.2


def _compare(a: np.ndarray, b: np.ndarray, most: float, rate: int) -> list[tuple[float, float]]:
    """Where ``a`` leaves ``b``: [(second, ms put in (+) or missing (-), 0 for other differences)]."""
    k = int(np.argmax(np.mean(b**2, axis=0)))  # the loudest channel finds the place
    size, found = 4096, []
    begin_a = int(np.argmax(np.abs(a[:, k]) > np.abs(a[:, k]).max() / 10)) if a[:, k].any() else 0
    begin_b = int(np.argmax(np.abs(b[:, k]) > np.abs(b[:, k]).max() / 10)) if b[:, k].any() else 0
    lag = _shift(a[:, k], b[:, k], begin_a, size, begin_a - begin_b, 512)
    for i in range(max(0, lag), min(len(a), len(b) + lag) - 2 * size, size):
        j = i - lag
        if j < 0 or j + size > len(b) or i + size > len(a):
            continue
        if np.abs(a[i : i + size] - b[j : j + size]).max() <= most:
            continue
        new = _shift(a[:, k], b[:, k], i + size, size, lag, rate)
        found.append((i / rate, (new - lag) * 1000.0 / rate))
        if len(found) > 20:
            break
        lag = new
    return found


def _shift(a: np.ndarray, b: np.ndarray, i: int, size: int, near: int, reach: int) -> int:
    """By how many samples ``a`` is later than ``b`` around sample ``i``."""
    part = a[i : i + size]
    lo = max(0, i - near - reach)
    look = b[lo : i - near + size + reach]
    if len(part) < size or len(look) < size:
        return near
    n = 1 << math.ceil(math.log2(len(look) + size))
    c = np.fft.irfft(np.fft.rfft(look, n) * np.conj(np.fft.rfft(part, n)), n)[: len(look) - size + 1]
    return i - (lo + int(np.argmax(c)))


def _grid(rate: int):
    from app.system import dsp_expected

    return dsp_expected.Grid(rate, 4, min(0.42 * rate, 40000.0))


def _parts(busy: np.ndarray, gap: int) -> list[tuple[int, int]]:
    """Stretches of ``busy``, where holes shorter than ``gap`` do not count."""
    at = np.flatnonzero(busy)
    if not len(at):
        return []
    cut = np.flatnonzero(np.diff(at) > gap)
    starts, ends = np.concatenate([[at[0]], at[cut + 1]]), np.concatenate([at[cut], [at[-1]]])
    return [(int(a), int(b) + 1) for a, b in zip(starts, ends, strict=True)]


def _spectrum(y: np.ndarray, rate: int) -> tuple[np.ndarray, np.ndarray]:
    """(power per bin, such that a tone adds up to its mean square; Hz)"""
    w = np.kaiser(len(y), 14.0)
    s = 2 * np.abs(np.fft.rfft(y * w)) ** 2 / len(y) / np.sum(w**2)
    return s, np.fft.rfftfreq(len(y), 1 / rate)


def _transfer(sent: np.ndarray, back: np.ndarray, rate: int) -> dict:
    """What lies between two recordings of the same sound, where there is sound: evenness and polarity."""
    n = min(len(sent), len(back))
    a, b, f = np.fft.rfft(sent[:n]), np.fft.rfft(back[:n]), np.fft.rfftfreq(n, 1 / rate)
    line = np.fft.irfft(b * np.conj(a))
    sign = 1 if line[int(np.argmax(np.abs(line)))] >= 0 else -1
    edges = np.append(20.0 * 2 ** (np.arange(0, 60) / 6), 20000.0)
    rows = []
    for lo, hi in itertools.pairwise(edges):
        k = (f >= lo) & (f < hi)
        if k.sum() >= 4:
            rows.append((math.sqrt(lo * hi), float(np.sum(np.abs(a[k]) ** 2) / k.sum()), float(np.abs(np.sum(np.abs(a[k]) * np.abs(b[k]))) / np.sum(np.abs(a[k]) ** 2 + 1e-30))))
    top = max(r[1] for r in rows)
    rows = [r for r in rows if r[1] > top * 10**-3]  # 30 dB below its loudest there is little to compare
    db = np.array([_db(r[2]) for r in rows])
    middle = float(np.median(db))
    k = int(np.argmax(np.abs(db - middle)))
    return {"gain_db": middle, "sign": sign, "off_db": float(abs(db[k] - middle)), "off_hz": rows[k][0], "top_hz": rows[-1][0]}


def _bass_down(y: np.ndarray, rate: int) -> float:
    """How far everything up to 100 Hz is below the loudest part, in bands of a sixth of an octave."""
    s, f = np.abs(np.fft.rfft(y)) ** 2, np.fft.rfftfreq(len(y), 1 / rate)
    band = lambda hz: float(np.mean(s[(f >= hz / 1.06) & (f < hz * 1.06)]))
    low = max(band(hz) for hz in 12.0 * 2 ** (np.arange(19) / 6) if hz <= TWEETER_BASS_HZ)
    high = max(band(hz) for hz in 300.0 * 2 ** (np.arange(37) / 6) if hz < 0.4 * rate)
    return 10 * math.log10(high / (low + 1e-30))


def _late(x: np.ndarray, y: np.ndarray, rate: int, want: np.ndarray, g) -> tuple[float, float]:
    """(ms that ``y`` comes later than the settings say, its level in dB)"""
    n = len(x)
    w = np.hanning(n)
    f = np.fft.rfftfreq(n, 1 / rate)
    c = np.fft.rfft(y * w) * np.conj(np.fft.rfft(x * w)) * np.conj(np.interp(f, g.f, want.real) + 1j * np.interp(f, g.f, want.imag))
    m = 16 * n
    line = np.fft.irfft(c, m)
    k = int(np.argmax(np.abs(line)))
    p, q, r = (abs(line[(k + d) % m]) for d in (-1, 0, 1))
    k += 0.5 * (p - r) / (p - 2 * q + r) if p - 2 * q + r else 0.0
    k = k if k < m / 2 else k - m
    return k * n / m / rate * 1000.0, _db(float(np.std(y)))


# ---------------------------------------------------------------- the process
def main(folder: Path) -> None:
    job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    tell = lambda done, step: print(json.dumps({"done": round(done, 3), "step": step}), flush=True)
    native = Path(job.get("native") or "/nonexistent")
    (folder / "box").mkdir(exist_ok=True)
    if native.is_dir():
        shutil.copytree(native, folder / "box" / "native", dirs_exist_ok=True)
    os.environ["HYDRA_CONFIG_PATH"] = str(folder / "box" / "config.json")
    run = LoopCheck(job, folder, tell)
    report = run.run()
    (folder / "result.json").write_text(json.dumps({"grade": report.grade, "checks": [asdict(c) for c in report.checks], "data": run.data}), encoding="utf-8")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
