"""Reads a finished CamillaDSP setup and says what in it is unsafe for the speakers.

Works on the setup itself, whoever made it. It must not call the code that builds setups (``camilladsp.py``,
``multichannel.py``, ``dba_pipeline.py``), or a mistake there would approve itself. What your settings ask for comes
from ``dsp_expected.py``, the prediction of the Audio Path Check, which keeps to the same rule.

Pure: no files are written, nothing is sent, nothing is logged. ``watch.py`` runs it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from types import SimpleNamespace

import numpy as np
import yaml

from app.config import CrossoverFilter, HydraConfig
from app.system import dsp_expected

FADER = "Aux1"  # the volume fader that Hydra moves; nobody moves the others
OUTPUT_PCM, TEE_PCM = "hydra_out", "hydra_dba_out"  # Hydra's own names for "the DAC and a copy for the network"
SILENT = 10 ** (-100 / 20)
LOOSE_DB = 3.0  # an output may be this much over its filters
FLOOR_DB = -70.0  # below its loudest part; quieter than this is not worth an alarm
BOOST_DB = 0.5
LOWEST_HZ = 10  # there is no music below it
LEVEL_DB = 1.5  # between outputs
TWEETER_BASS_HZ, TWEETER_BASS_DB = 100, -12.0  # whatever the settings say
MEASURE_CEILING_DB = -10.0
STREAM_RATE = 44100  # for a setup that follows the rate of the music


@dataclass(frozen=True)
class Finding:
    rule: str  # volume | boost | level | filters | silent | device | start | bypass | measure | unreadable
    text: str


@dataclass(frozen=True)
class Facts:
    """What this box is set to, at the moment the setup was made."""

    cfg: HydraConfig
    kind: str  # stereo | multichannel | rear
    limit_db: float | None = None  # the maximum volume, with software volume
    source: str = "input_a"
    mimo: bool = False
    tap: bool = False  # the rear DBA box has its own pair of channels
    lfe: bool = False


@dataclass
class Setup:
    """What a setup does, worked out from the setup alone."""

    rate: int
    f: np.ndarray
    h: np.ndarray  # outputs x inputs x frequencies
    limit: list[float | None]  # the volume limit each output passes, in dB
    ceiling: list[float | None]  # the hard limiter each output passes, in dB
    device: str
    findings: list[Finding] = field(default_factory=list)

    @property
    def size(self) -> np.ndarray:
        """The loudest each output can get at each frequency, with everything at full level on all inputs."""
        return np.abs(self.h).sum(axis=1)


class _Grid(dsp_expected.Grid):
    """Whole Hz, closer together in the bass. Any FIR is exact at a whole Hz, at every sample rate."""

    def __init__(self, rate: int) -> None:
        top = min(20000, int(0.45 * rate))
        self.rate, self.seconds = rate, 1
        self.f = np.unique(np.round(np.geomspace(5, top, 500))).astype(int)
        self._tan = np.tan(np.pi * self.f / rate)
        self._firs: dict[tuple[str, int], np.ndarray] = {}

    def fir(self, path: str, rate: int) -> np.ndarray:
        if (path, rate) not in self._firs:
            taps = dsp_expected._fir(path)
            whole = np.resize(np.concatenate([taps, np.zeros(-len(taps) % rate)]), (max(1, -(-len(taps) // rate)), rate)).sum(axis=0)
            h = np.fft.rfft(whole)
            self._firs[path, rate] = np.where(self.f < len(h), h[np.minimum(self.f, len(h) - 1)], 0)
        return self._firs[path, rate]


def _db(x: float) -> float:
    return 20 * math.log10(max(float(x), 1e-12))


def _hz(f: float) -> str:
    return f"{f / 1000:.3g} kHz" if f >= 1000 else f"{f:.0f} Hz"


# ---------------------------------------------------------------- from the setup to what it plays
class _Unknown(ValueError):
    pass


_SHELVES = {"Lowshelf": "LowShelf", "Highshelf": "HighShelf"}


def _response(g: _Grid, kind: str, p: dict) -> np.ndarray | None:
    """A filter that only shapes the sound, or None for one that does nothing to the level."""
    if kind == "Gain":
        if p.get("mute"):
            return g.ones() * 0.0
        gain = float(p.get("gain", 0.0))
        size = gain if p.get("scale") == "linear" else 10 ** (gain / 20)
        return g.ones() * (-size if p.get("inverted") else size)
    if kind == "Biquad" and p.get("type") in ("Lowpass", "Highpass", "Peaking", *_SHELVES) and "q" in p:
        return g.band(SimpleNamespace(type=_SHELVES.get(p["type"], p["type"]), freq=float(p["freq"]), gain=float(p.get("gain", 0.0)), q=float(p["q"])))
    if kind == "BiquadCombo":
        for name in ("Butterworth", "LinkwitzRiley"):
            for way in ("Highpass", "Lowpass"):
                if p.get("type") == name + way:
                    return g.slope(name, int(p["order"]), float(p["freq"]), way == "Highpass")
    if kind == "Conv" and p.get("type") == "Wav":
        return g.fir(str(p["filename"]), g.rate)
    if kind == "Delay" and p.get("unit", "ms") in ("ms", "samples"):
        return g.delay(float(p["delay"]) * (1.0 if p.get("unit", "ms") == "ms" else 1000.0 / g.rate))
    if kind == "Dither":
        return None
    raise _Unknown(f"{kind} {p.get('type', '')}".strip())


def _said(x):
    """Without what is left open: a running CamillaDSP names every value, with nothing in the ones that were not set."""
    if isinstance(x, dict):
        return {k: _said(v) for k, v in x.items() if v is not None}
    return [_said(v) for v in x] if isinstance(x, list) else x


def read(conf: dict) -> Setup:
    """Follow the sound through the setup."""
    conf = _said(conf)
    dev = conf["devices"]
    rate = dev.get("samplerate")
    rate = rate if isinstance(rate, int) else STREAM_RATE
    count = dev["capture"].get("channels")
    count = count if isinstance(count, int) else 2
    g = _Grid(rate)
    h = np.zeros((count, count, len(g.f)), complex)
    for i in range(count):
        h[i, i] = 1.0
    limit: list[float | None] = [None] * count
    ceiling: list[float | None] = [None] * count
    out = Setup(rate, g.f, h, limit, ceiling, str(dev["playback"].get("device", "")))
    filters, mixers, processors = (conf.get(k) or {} for k in ("filters", "mixers", "processors"))
    said: set[str] = set()

    def unreadable(text: str) -> None:
        if text not in said:
            said.add(text)
            out.findings.append(Finding("unreadable", text))

    for step in conf.get("pipeline") or []:
        if step.get("bypassed"):
            continue
        kind = step.get("type")
        if kind == "Mixer":
            m = mixers[step["name"]]
            if m["channels"]["in"] != len(out.h):
                raise ValueError(f"the mixer {step['name']} takes {m['channels']['in']} channels, not {len(out.h)}")
            wide = int(m["channels"]["out"])
            new = np.zeros((wide, count, len(g.f)), complex)
            limit, ceiling = [None] * wide, [None] * wide
            for row in m.get("mapping") or []:
                if row.get("mute"):
                    continue
                came = []
                for s in row.get("sources") or []:
                    if s.get("mute"):
                        continue
                    gain = float(s.get("gain") or 0.0)
                    size = gain if s.get("scale") == "linear" else 10 ** (gain / 20)
                    new[row["dest"]] += out.h[s["channel"]] * (-size if s.get("inverted") else size)
                    came.append((s["channel"], _db(size)))
                for have, now in ((out.limit, limit), (out.ceiling, ceiling)):
                    if came and all(have[c] is not None for c, _g in came):
                        now[row["dest"]] = max(have[c] + gain for c, gain in came)
            out.h, out.limit, out.ceiling = new, limit, ceiling
        elif kind == "Filter":
            channels = step.get("channels")
            for name in step.get("names") or []:
                f = filters[name]
                p = f.get("parameters") or {}
                for ch in range(len(out.h)) if channels is None else channels:
                    if f["type"] == "Volume":
                        if p.get("fader", "Main") == FADER:
                            top = float(p.get("limit", 50.0))
                            out.limit[ch] = top + (out.limit[ch] or 0.0)
                    elif f["type"] == "Limiter":
                        out.ceiling[ch] = float(p["clip_limit"])
                    else:
                        try:
                            r = _response(g, f["type"], p)
                        except _Unknown as exc:
                            unreadable(f"the filter {name} ({exc}) is of a kind the checker does not know")
                            continue
                        except OSError:
                            unreadable(f"the FIR file of {name} cannot be read")
                            continue
                        if r is None:
                            continue
                        out.h[ch] = out.h[ch] * r
                        if out.ceiling[ch] is not None:  # what comes after a limiter can add to it again
                            out.ceiling[ch] += _db(np.abs(r).max())
        elif kind == "Processor":
            p = processors[step["name"]]
            q = p.get("parameters") or {}
            if p.get("type") != "Compressor":
                unreadable(f"the processor {step['name']} ({p.get('type')}) is of a kind the checker does not know")
                continue
            for ch in q.get("process_channels") or range(len(out.h)):
                out.h[ch] = out.h[ch] * 10 ** (float(q.get("makeup_gain") or 0.0) / 20)
                if q.get("clip_limit") is not None:
                    out.ceiling[ch] = float(q["clip_limit"])
        else:
            unreadable(f"the step {kind} is of a kind the checker does not know")
    want = dev["playback"].get("channels")
    if want != len(out.h):
        raise ValueError(f"it makes {len(out.h)} channels for a device that is opened with {want}")
    return out


# ---------------------------------------------------------------- the rules
def _plan(facts: Facts, g: _Grid) -> dsp_expected.Plan:
    if facts.kind == "rear":
        return dsp_expected.rear(facts.cfg, g)
    if facts.kind == "multichannel":
        return dsp_expected.multichannel(facts.cfg, g, mimo=facts.mimo, tap=facts.tap, source=facts.source, lfe=facts.lfe)
    return dsp_expected.stereo(facts.cfg, g)


def _names(facts: Facts, plan: dsp_expected.Plan) -> dict[int, str]:
    names = {}
    if facts.kind == "multichannel":
        for b in facts.cfg.outputs:
            if b.transport == "local":
                names |= {b.channel_offset + i: f"{b.name} {side}" for i, side in enumerate(("left", "right"))}
    return {**names, **{o.channel: o.name for o in plan.outs}}


def _devices(facts: Facts) -> set[str]:
    cfg = facts.cfg
    if facts.kind == "multichannel":
        copies = facts.tap or any(b.transport == "aes67" for b in cfg.outputs)
        return {OUTPUT_PCM} if copies else {cfg.multichannel.device_id}
    own = cfg.audio.device_id
    found = {own}
    if own.startswith("hw:") and "hdmi" in cfg.audio.device_name.lower():
        card, _, dev = own[3:].partition(",")
        found.add(f"hdmi:CARD={card},DEV={dev}")
    if facts.kind == "stereo" and cfg.system.node_role == "master" and cfg.dba.enabled:
        found.add(TEE_PCM)
    return found


def _level(got: np.ndarray, want: np.ndarray) -> float:
    """How loud an output is against its settings, in the range it is meant for."""
    range_ = want > want.max() * 10 ** (-20 / 20)
    return float(np.median(got[range_] / want[range_]))


def _too_loud_somewhere(got: np.ndarray, want: np.ndarray, level: float) -> tuple[int, float] | None:
    """Where an output is louder than its filters allow, against its own level: (index of the frequency, dB over)."""
    allowed = np.maximum(want * 10 ** (LOOSE_DB / 20), want.max() * 10 ** (FLOOR_DB / 20)) * max(level, 1e-9)
    k = int(np.argmax(got / allowed))
    return (k, _db(got[k] / allowed[k]) + LOOSE_DB) if got[k] > allowed[k] else None


def check(conf: dict | str, facts: Facts) -> list[Finding]:
    """Every rule that this setup breaks. An empty list: safe to play."""
    if isinstance(conf, str):
        conf = yaml.safe_load(conf)
    try:
        s = read(conf)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
        return [Finding("unreadable", f"the setup makes no sense: {type(exc).__name__}: {exc}")]
    out = list(s.findings)
    g = _Grid(s.rate)
    plan = _plan(facts, g)
    names = _names(facts, plan)
    name = lambda ch: names.get(ch, f"Channel {ch + 1}")
    if s.device not in _devices(facts):
        out.append(Finding("device", f"it plays to {s.device or 'no device'}, the settings say {' or '.join(sorted(_devices(facts)))}"))
    if len(s.h) != plan.channels:
        out.append(Finding("device", f"it plays {len(s.h)} channels, the settings need {plan.channels}"))
    asked = {o.channel: o for o in plan.outs}
    allowed_boost = max(0.0, facts.cfg.dba.absorption_trim_db) if facts.kind == "rear" else 0.0
    size = s.size
    levels = {ch: _level(size[ch], o.size) for ch, o in asked.items() if ch < len(size) and np.any(o.size) and np.any(size[ch])}
    # What is taken off so that no EQ can clip is the same on every output, or their balance would change.
    usual = float(np.median(list(levels.values()))) if levels else 1.0
    for ch, got in enumerate(size):
        top = float(got.max())
        if top < SILENT:
            continue  # silence is always safe
        o = asked.get(ch)
        if o is None or not np.any(o.size):
            bus = name(ch).rsplit(" ", 1)[0]
            why = plan.quiet.get(bus) or ("no speaker is set on it" if ch not in names else "it is muted or not connected")
            out.append(Finding("silent", f"{name(ch)} plays, but must be silent: {why}"))
            continue
        if facts.limit_db is not None:
            if s.limit[ch] is None:
                out.append(Finding("volume", f"{name(ch)} does not pass the volume control"))
            elif s.limit[ch] > facts.limit_db + 0.011:
                out.append(Finding("volume", f"{name(ch)} can play {s.limit[ch] - facts.limit_db:.1f} dB louder than the maximum volume"))
        heard = np.where(s.f >= LOWEST_HZ, got, 0.0)
        if _db(heard.max()) > allowed_boost + BOOST_DB:
            out.append(Finding("boost", f"{name(ch)} is raised by {_db(heard.max()):.1f} dB at {_hz(s.f[int(heard.argmax())])}, so it can get louder than the maximum volume"))
        if _db(levels[ch] / max(usual, 1e-9)) > LEVEL_DB:
            out.append(Finding("level", f"{name(ch)} is {_db(levels[ch] / max(usual, 1e-9)):.1f} dB louder than set, against the other outputs"))
        over = _too_loud_somewhere(got, o.size, levels[ch])
        low = got[s.f <= TWEETER_BASS_HZ]
        if o.role == "tweeter" and _db(low.max() / top) > TWEETER_BASS_DB:
            out.append(Finding("filters", f"{name(ch)} gets bass at only {_db(low.max() / top):.0f} dB: its high-pass is missing, too weak or undone by a boost"))
        elif over is not None:
            k, db = over
            loudest = s.f[int(o.size.argmax())]
            missing = "high-pass or low cut" if s.f[k] < loudest else "low-pass"
            text = f"{name(ch)} is {db:.0f} dB louder than set at {_hz(s.f[k])}"
            out.append(Finding("filters", text + (f": its {missing} is missing or wrong" if o.size[k] < o.size.max() * 0.5 else "")))
    return out


def check_bypass(cfg: HydraConfig) -> list[Finding]:
    """Music goes straight to the DAC, without CamillaDSP: is anything lost that was set?"""
    bus, why = cfg.outputs[0], []
    eq = bus.speaker_eq
    if cfg.volume.mode == "software":
        why.append("the volume is set in software")
    if cfg.multichannel.enabled:
        why.append("Multichannel is on")
    if cfg.system.node_role == "slave_dba":
        why.append("this box plays the rear subwoofer")
    if bus.crossover_role == "tweeter":
        why.append(f"{bus.name} is a tweeter")
    if eq.require_low_cut or (eq.enabled and eq.low_cut.enabled):
        why.append(f"{bus.name} has a low cut")
    if eq.enabled and any(b.enabled for b in eq.bands):
        why.append(f"{bus.name} has a speaker EQ")
    return [Finding("bypass", f"music goes straight to the DAC, although {' and '.join(why)}")] if why else []


def check_start(db: float, muted: bool, limit_db: float | None) -> list[Finding]:
    """The volume the next stream starts with."""
    if muted or limit_db is None or db <= limit_db + 0.011:
        return []
    return [Finding("start", f"the next stream would start at {db:.1f} dB, above the maximum volume of {limit_db:.1f} dB")]


def check_measure(conf: dict, *, targets: dict[int, str], protected: dict[int, str], free: set[int], limit_db: float | None, cuts: dict[int, CrossoverFilter]) -> list[Finding]:
    """The setup of Subwoofer Tuning: only subs play, each through its limiter and with its low cut.

    ``targets``, ``protected``: output channel -> name. ``free``: channels without a speaker that carry the timing signal.
    ``cuts``: the low cut that a sub must keep.
    """
    try:
        s = read(conf)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
        return [Finding("unreadable", f"the test setup makes no sense: {type(exc).__name__}: {exc}")]
    out = list(s.findings)
    top = min(MEASURE_CEILING_DB, (0.0 if limit_db is None else limit_db) + 2.0)
    g = _Grid(s.rate)
    for ch, got in enumerate(s.size):
        if got.max() < SILENT or (ch in free and ch not in protected):
            continue
        if ch not in targets:
            out.append(Finding("measure", f"{protected.get(ch, f'Channel {ch + 1}')} would play during the test"))
            continue
        if s.ceiling[ch] is None or s.ceiling[ch] > top + 0.011:
            out.append(Finding("measure", f"{targets[ch]} has no test limiter at {top:.1f} dB"))
        cut = cuts.get(ch)
        if cut is not None:
            k = int(np.searchsorted(s.f, max(5, cut.freq / 2)))
            should = np.abs(g.slope(cut.kind, cut.order, cut.freq, True))[k]
            if got[k] > got.max() * should * 10 ** (9 / 20):
                out.append(Finding("measure", f"{targets[ch]} has lost its low cut at {_hz(cut.freq)}"))
    return out
