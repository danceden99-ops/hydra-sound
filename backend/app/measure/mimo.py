"""MIMO-EQ: one filter from the left and one from the right signal into every subwoofer, worked out together.

Each sub was measured by itself at several places, so what the microphone gets there from any set of
filters is a sum that can be worked out. This searches the filters whose sum is best at all places at once,
scored as Subwoofer Tuning scores it: how even the bass is, how much of it still rings after the direct
sound, and how loud it is. It does not ask for one exact waveform. That was tried first; in a real room the
subs could not reach it, and the nearest they could get was quieter and less even than a plain delay.

The search starts from the settings in use and from the best plain delays, levels and polarities, one
set for each single sub. The main speakers are part of the sum and are never filtered here. They only play a
little later (``lead_ms``), so that a sub may start before them.

The filters are impulse responses with a fixed start and length. So a filter can never ask for sound before
the music arrives. What a sub may do is limited per frequency:

* the mono subs and the rear sub fade out from 60 to 80 Hz, where the ear begins to hear where bass comes from,
* so does left signal on right speakers and the other way round,
* a left and a right sub that sit with the main speakers go on up to 120 Hz and fade out by 150 Hz,
* no sub is driven harder than ``boost_db`` above what plain music would ask of it,
* bass that would be heard before the main speakers costs points.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from app.audio.dba_optimizer import DECAY_WEIGHT, DECAY_WINDOWS_S, Impulse, _curve
from app.measure.optimizer import LEVEL_REWARD, Grid

STEP_HZ = 800.0  # filter points per second while solving: enough for bass
LOBES = 6  # half width of the pulse each point stands for
LENGTH_MS = 250.0
SHARED_HZ = (60.0, 80.0)  # all subs help each other up to here, and not at all above
SAME_SIDE_HZ = (120.0, 150.0)
DEEP_HZ = (12.0, 21.0)  # nothing is corrected here: it would only cost the subs excursion
DEEP_MORE_DB = 2.0  # so it may hardly get louder than today
LEADS_MS = (10.0, 60.0)
MIN_TOP_HZ = 300.0  # the sweeps must go at least this far
SCORED_HZ = (22.0, 120.0)  # evenness; above SHARED_HZ it counts less and less
STRENGTHS = {"gentle": 0.3, "normal": 0.06, "strong": 0.015}  # what it costs to move away from plain settings
QUIET = 10 ** (-38 / 10)  # late bass this far below the direct sound is good enough
LEVEL_COST = 0.15  # points per dB² that the bass is off the wanted level
EARLY_COST, EARLY_DB = 0.05, -20.0  # points per dB² of bass before the main speakers, above this
DEEP_COST = 0.05  # points per dB² of bass too loud down there
LIMIT_COSTS = (300.0, 10000.0)  # first find the way, then keep to the limits
STEPS = 200  # of the search at most, for each of these
GUESSES = 3000
BETTER = 0.15  # points that the filters must gain at places they were not made for


@dataclass(frozen=True)
class Source:
    """One loudspeaker that may be filtered."""

    id: str
    left: float  # its part of a plain left signal, 0 to 1: what "0 dB of drive" means
    right: float
    side: str = ""  # "left" or "right" for a sub that belongs to that main speaker; "" for all others
    boost_db: float = 3.0
    now: np.ndarray | None = None  # (2, frequencies): what it does today with a left and a right signal


@dataclass
class Place:
    """What one microphone position hears."""

    id: str
    weight: float
    subs: dict[str, np.ndarray]  # source -> spectrum for a filter that does nothing
    fixed: tuple[np.ndarray, np.ndarray]  # everything that is not filtered: for a left, for a right signal
    mains: tuple[np.ndarray, np.ndarray]  # the main speakers alone
    now: tuple[np.ndarray, np.ndarray]  # all of it with the settings in use, to compare with


@dataclass
class Result:
    step_hz: float
    taps: dict[str, np.ndarray]  # source -> (2, points): from left, from right
    first: int  # number of the first point
    lead_ms: float
    report: dict[str, Any] = field(default_factory=dict)


# ------------------------------------------------------------------ the shape of the filters


def pulse(t: np.ndarray, step_hz: float = STEP_HZ) -> np.ndarray:
    """What one filter point is between the points: a windowed sinc, ``LOBES`` points to either side."""
    x = np.asarray(t) * step_hz
    inside = np.abs(x) < LOBES
    out = np.zeros(len(x))
    out[inside] = np.sinc(x[inside]) * np.i0(6.0 * np.sqrt(1 - (x[inside] / LOBES) ** 2)) / np.i0(6.0)
    return out


def _pulse_spectrum(f: np.ndarray, step_hz: float) -> np.ndarray:
    fine = 32
    t = np.arange(-LOBES * fine, LOBES * fine + 1) / (fine * step_hz)
    return np.cos(2 * np.pi * np.outer(f, t)) @ pulse(t, step_hz) / fine


def _basis(f: np.ndarray, points: np.ndarray, step_hz: float) -> np.ndarray:
    return _pulse_spectrum(f, step_hz)[:, None] * np.exp(-2j * np.pi * np.outer(f, points / step_hz))


def response(res: Result, source: str, f: np.ndarray) -> np.ndarray:
    """(2, frequencies): this sub's filter from left and from right. Time zero is the start of the file."""
    points = res.first + np.arange(res.taps[source].shape[1])
    return res.taps[source] @ _basis(f, points, res.step_hz).T


def file_response(path: str | Path, f: np.ndarray) -> np.ndarray:
    """What a filter file does, as Hydra wrote it (one channel of 32-bit floats). Time zero is its start."""
    raw = Path(path).read_bytes()
    rate, at = int.from_bytes(raw[24:28], "little"), raw.index(b"data") + 8
    x = np.frombuffer(raw[at:], "<f4").astype(float)
    out = np.zeros(len(f), complex)
    for i in range(0, len(x), 4096):
        out += np.exp(-2j * np.pi * np.outer(f, np.arange(i, min(len(x), i + 4096)) / rate)) @ x[i : i + 4096]
    return out


def render(res: Result, source: str, rate: int) -> np.ndarray:
    """(2, samples): the filter as CamillaDSP plays it. It is silent before sample 0 by itself."""
    points = res.first + np.arange(res.taps[source].shape[1])
    n = math.ceil((points[-1] + LOBES) / res.step_hz * rate) + 1
    out = np.zeros((2, n))
    for i, p in enumerate(points):
        a, b = max(0, math.floor((p - LOBES) / res.step_hz * rate)), min(n, math.ceil((p + LOBES) / res.step_hz * rate) + 1)
        out[:, a:b] += res.taps[source][:, i : i + 1] * pulse(np.arange(a, b) / rate - p / res.step_hz, res.step_hz)
    return out * res.step_hz / rate


# ------------------------------------------------------------------ what is allowed and what is wanted


def _fade(f: np.ndarray, span: tuple[float, float]) -> np.ndarray:
    """1 below, 0 above, even per octave in between."""
    x = np.clip(np.log(np.maximum(f, 1e-3) / span[0]) / math.log(span[1] / span[0]), 0, 1)
    return 0.5 + 0.5 * np.cos(np.pi * x)


def allowed(f: np.ndarray, src: Source, signal: str) -> np.ndarray:
    """How much of its drive limit a sub may use for a left or right signal, 0 to 1."""
    return _fade(f, SAME_SIDE_HZ if src.side == signal else SHARED_HZ) * np.clip((f - 8.0) / 7.0, 0, 1)


def _mean_db(f: np.ndarray, s: np.ndarray, span: tuple[float, float]) -> float:
    use = (f >= span[0]) & (f <= span[1])
    return float(10 * np.log10(np.sum(np.abs(s[use]) ** 2 / f[use]) / np.sum(1 / f[use]) + 1e-30))


def _arrival(f: np.ndarray, main: np.ndarray) -> float:
    """When the main speaker is heard, in seconds after its own time zero."""
    use = (f >= 70) & (f <= 290)
    t = np.arange(-0.005, 0.12, 0.0002)
    x = main[use] * np.sin(np.pi * (f[use] - 70) / 220) ** 2
    y = np.abs(np.exp(2j * np.pi * np.outer(t, f[use])) @ x)
    # The first clear pulse: in a lively room a reflection can be stronger than the direct sound.
    tops = [i for i in range(1, len(y) - 1) if y[i] >= y[i - 1] and y[i] > y[i + 1] and y[i] >= 0.5 * y.max()]
    return float(t[tops[0] if tops else int(np.argmax(y))])


def levels(f: np.ndarray, places: list[Place]) -> dict[str, float]:
    """How loud the bass and the range above it are today, on average (dB)."""
    deep = float(np.mean([_mean_db(f, s, (25.0, 70.0)) for p in places for s in p.now]))
    high = float(np.mean([_mean_db(f, s, (90.0, 200.0)) for p in places for s in p.now]))
    return {"deep_db": round(deep, 1), "high_db": round(min(max(high, deep - 6.0), deep + 6.0), 1)}


# ------------------------------------------------------------------ solving


class _Problem:
    """The score of a set of filters at a set of places, and which way it gets better."""

    def __init__(self, grid: Grid, places: list[Place], sources: list[Source], lead_ms: float, bass_db: float, strength: float) -> None:
        self.places, self.sources, self.lead, self.strength = places, sources, lead_ms / 1000, strength
        f = grid.f
        self.first, self.count = LOBES, round(LENGTH_MS / 1000 * STEP_HZ)
        points = self.first + np.arange(self.count)
        # Every second frequency is enough: sound that is over within a second needs no finer steps.
        self.size, self.period = grid.m // 2, grid.period / 2
        use = np.flatnonzero((f >= 8.0) & (f <= 200.0))
        use = use[use % 2 == 0]
        self.at = use // 2
        fb = self.f = f[use]
        self.basis = _basis(fb, points, STEP_HZ)
        early = np.exp(2j * np.pi * fb * self.lead)
        self.subs = np.array([[p.subs[s.id][use] * early for s in sources] for p in places])  # place, sub, frequency
        self.fixed = np.array([[x[use] for x in p.fixed] for p in places])  # place, signal, frequency
        self.weights = np.array([p.weight for p in places]) / sum(p.weight for p in places) / 2
        self.levels = levels(f, places)

        centres = SCORED_HZ[0] * 2 ** np.arange(0, math.log2(SCORED_HZ[1] / SCORED_HZ[0]), 1 / 12)
        self.centres = centres
        self.smooth = self._smoothing(fb, centres)
        deep, high = self.levels["deep_db"] + bass_db, self.levels["high_db"]
        self.wanted = high + (deep - high) * _fade(centres, (60.0, 120.0))
        care = 0.3 + 0.7 * _fade(centres, (SHARED_HZ[1], SCORED_HZ[1]))
        self.care = care / care.sum()
        # The bass itself decides the level; above it the main speakers do most.
        self.deep = np.where(centres <= 70.0, 1.0, 0.0) / np.sum(centres <= 70.0)

        low = DEEP_HZ[0] * 2 ** np.arange(0, math.log2(DEEP_HZ[1] / DEEP_HZ[0]), 1 / 6)
        self.under = self._smoothing(fb, low)
        today = np.array([self.under @ np.abs(p.now[c][use]) ** 2 for p in places for c in (0, 1)])
        self.most_deep = 10 * np.log10(np.maximum(today, today.mean(axis=0)) + 1e-30) + DEEP_MORE_DB

        # In time: the direct sound's peak and the main speakers' arrival, as they are today.
        t = np.arange(self.size) * grid.dt
        self.decay = grid.decay_weight[use]
        self.windows, self.before = [], []
        for p in places:
            for c in (0, 1):
                peak = int(np.argmax(self._wave(p.now[c][use] * self.decay) ** 2)) * grid.dt
                after = (t - peak + 0.05) % self.period - 0.05
                self.windows.append(([(after >= a) & (after < b) for a, b in DECAY_WINDOWS_S], after < 0.1))
                self.before.append((t > self.period / 2) | (t < _arrival(f, p.mains[c]) - 0.02))

        # The limits are watched up to where the pulses themselves end, closely enough that no narrow peak of a
        # filter this long can hide between two of these frequencies.
        self.g = np.concatenate([np.arange(2.0, 160.0, 1.0), np.arange(160.0, STEP_HZ, 2.0)])
        self.reach = _basis(self.g, points, STEP_HZ)
        width = np.gradient(self.g) / np.maximum(self.g, 15.0)
        self.width = width / width.sum()
        most = self.most = np.array([(s.left + s.right) * 10 ** (s.boost_db / 20) for s in sources])
        room = np.array([[np.maximum(allowed(self.g, s, side), 0.01) for side in ("left", "right")] for s in sources])
        self.each = most[:, None, None] * room
        self.both = most[:, None] * room.max(axis=1)
        # A sub that is loud at the seats counts more than one that is hardly heard.
        band = (fb > 25) & (fb < 70)
        size = 10 ** (self.levels["deep_db"] / 20)
        self.loud = np.array([float(np.sqrt(np.mean(np.abs(self.subs[:, i][:, band]) ** 2))) / size for i in range(len(sources))])
        self.tail = np.clip((np.arange(self.count) / self.count - 0.75) / 0.25, 0, 1) ** 2
        self.start = self._fit(np.array([[s.now[c][use] * np.exp(-2j * np.pi * fb * self.lead) * allowed(fb, s, side) for c, side in enumerate(("left", "right"))] for s in sources]))

    @staticmethod
    def _smoothing(f: np.ndarray, centres: np.ndarray) -> np.ndarray:
        """Smoothing over 1/6 octave around each of these frequencies."""
        m = np.array([(f >= c * 2 ** (-1 / 12)) & (f < c * 2 ** (1 / 12)) for c in centres]).astype(float)
        return m / np.maximum(m.sum(axis=1, keepdims=True), 1)

    def _wave(self, part: np.ndarray) -> np.ndarray:
        spectrum = np.zeros(self.size // 2 + 1, complex)
        spectrum[self.at] = part
        return np.fft.irfft(spectrum, self.size)

    def _fit(self, spectra: np.ndarray) -> np.ndarray:
        """The filter points that come closest to these spectra (sub, signal, frequency)."""
        b, above = self.basis, self.reach[self.g > self.f[-1]]
        m = (b.conj().T @ b).real + (above.conj().T @ above).real  # nothing above the range that is given
        m[np.diag_indices_from(m)] += 3e-3 * np.trace(m) / len(m)
        return np.linalg.solve(m, (spectra.conj() @ b).real.reshape(-1, self.count).T).T.reshape(*spectra.shape[:2], self.count)

    # -------------------------------------------------------------- the score
    def score(self, x: np.ndarray, home: np.ndarray, limit_cost: float = LIMIT_COSTS[-1]) -> tuple[float, np.ndarray]:
        """Lower is better. ``home``: the plain settings the search began with."""
        w = x @ self.basis.T
        value, back = 0.0, np.zeros_like(w)
        k = 10 / math.log(10)
        n = self.size
        for i, weight in enumerate(self.weights):
            heard = self.fixed[i] + np.einsum("sf,scf->cf", self.subs[i], w)
            for c in (0, 1):
                s = heard[c]
                power = self.smooth @ np.abs(s) ** 2 + 1e-30
                off = k * np.log(power) - self.wanted
                mean = float(self.care @ off)
                uneven = math.sqrt(float(self.care @ (off - mean) ** 2) + 1e-6)
                loud = float(self.deep @ off)
                value += weight * (uneven + LEVEL_COST * loud**2)
                slope = (self.care * (off - mean) / uneven + 2 * LEVEL_COST * loud * self.deep) * k / power
                g = 2 * (self.smooth.T @ slope) * s
                power = self.under @ np.abs(s) ** 2 + 1e-30
                over = np.maximum(k * np.log(power) - self.most_deep[2 * i + c], 0)
                value += weight * DEEP_COST * float(np.sum(over**2))
                g += 2 * (self.under.T @ (2 * DEEP_COST * over * k / power)) * s

                y = self._wave(s * self.decay)
                e, dy = y**2, np.zeros(n)
                late, direct = self.windows[2 * i + c]
                share = DECAY_WEIGHT / len(late)
                first = e[direct].sum()
                for window in late:
                    rest = e[window].sum()
                    value += weight * share * k * math.log(rest / first + QUIET)
                    slope_e = share * k / (rest / first + QUIET)
                    dy[window] += slope_e * 2 * y[window] / first
                    dy[direct] -= slope_e * 2 * y[direct] * rest / first**2
                before = self.before[2 * i + c]
                a, total = e[before].sum(), e.sum()
                if (over := k * math.log(a / total + 1e-30) - EARLY_DB) > 0:
                    value += weight * EARLY_COST * over**2
                    slope_db = 2 * EARLY_COST * over * k
                    dy[before] += slope_db * 2 * y[before] / a
                    dy -= slope_db * 2 * y / total
                g += (2 / n) * self.decay * np.fft.rfft(dy)[self.at]
                back[:, c] += weight * self.subs[i].conj() * g
        grad = (back.conj() @ self.basis).real

        # Limits: each signal alone, and both together.
        r = x @ self.reach.T
        size = np.abs(r) + 1e-12
        one = np.maximum(size - self.each, 0) / self.most[:, None, None]
        two = np.maximum(size.sum(axis=1) - self.both, 0) / self.most[:, None]
        value += limit_cost * float(((one**2).sum(axis=(0, 1)) + (two**2).sum(axis=0)) @ self.width)
        push = 2 * limit_cost * self.width * (one + two[:, None]) / self.most[:, None, None] * r / size
        grad += (push.conj() @ self.reach).real

        # Not further from plain settings than it is worth, and quiet at the end.
        cost = self.strength * self.loud[:, None, None] ** 2
        away = x - home
        value += float(np.sum(cost * away**2) + np.sum(cost * 10 * self.tail * x**2))
        return value, grad + 2 * cost * away + 20 * cost * self.tail * x

    # -------------------------------------------------------------- the search
    def plain(self, seed: int = 1) -> np.ndarray:
        """The best filters that are only a delay, a level and a polarity more than today's, chosen for every
        single sub. That finds the right neighbourhood, which small steps from today's settings may miss."""
        rng = np.random.default_rng(seed)
        base = self.start @ self.basis.T
        at = np.flatnonzero((self.f >= 20.0) & (self.f <= SCORED_HZ[1] * 1.06))[::2]
        f = self.f[at]
        count = len(self.sources)
        smooth = self._smoothing(f, self.centres)
        parts = np.einsum("psf,scf->pcsf", self.subs[:, :, at], base[:, :, at])
        fixed = self.fixed[:, :, at]
        top = np.array([s.boost_db for s in self.sources])

        def rate(sets: np.ndarray) -> np.ndarray:
            """``sets``: guess, sub, (delay ms, level dB, polarity)."""
            turn = np.exp(-2j * np.pi * sets[:, :, :1] / 1000 * f) * (sets[:, :, 2] * 10 ** (sets[:, :, 1] / 20))[:, :, None]
            total = fixed[None] + np.einsum("gsf,pcsf->gpcf", turn, parts)
            db = 10 * np.log10(np.abs(total) ** 2 @ smooth.T + 1e-30) - self.wanted
            mean = (db @ self.care)[..., None]
            uneven = np.sqrt((db - mean) ** 2 @ self.care)
            loud = db @ self.deep
            cost = np.einsum("gpc,p->g", uneven + LEVEL_COST * loud**2, self.weights)
            return cost + 0.004 * np.abs(sets[:, :, 0]).sum(axis=1)  # the nearer one of two equals

        back = -min(20.0, self.lead * 1000)
        now = np.tile([0.0, 0.0, 1.0], (count, 1))
        guesses = np.stack([rng.uniform(back, 20.0, (GUESSES, count)), np.minimum(rng.uniform(-9, 3, (GUESSES, count)), top), rng.choice([-1.0, 1.0], (GUESSES, count))], axis=2)
        guesses[0] = now
        rates = np.concatenate([rate(part) for part in np.array_split(guesses, 30)])
        best = (np.inf, now)
        for i in np.argsort(rates)[:8]:
            here, value = guesses[i], rates[i]
            for ms, db in ((2.0, 2.0), (0.5, 1.0), (0.25, 0.5)):
                for _ in range(40):
                    tries = np.repeat(here[None], 5 * count, axis=0)
                    for j in range(count):
                        tries[5 * j, j, 0] -= ms
                        tries[5 * j + 1, j, 0] += ms
                        tries[5 * j + 2, j, 1] -= db
                        tries[5 * j + 3, j, 1] += db
                        tries[5 * j + 4, j, 2] *= -1
                    tries[:, :, 0] = np.clip(tries[:, :, 0], back, 30.0)
                    tries[:, :, 1] = np.clip(tries[:, :, 1], -15.0, top)
                    got = rate(tries)
                    if got.min() >= value - 1e-4:
                        break
                    here, value = tries[int(np.argmin(got))], float(got.min())
            if value < best[0]:
                best = (value, here)
        self.best_plain = best[1]
        turn = np.exp(-2j * np.pi * best[1][:, :1] / 1000 * self.f) * (best[1][:, 2] * 10 ** (best[1][:, 1] / 20))[:, None]
        return self._fit(base * turn[:, None])

    def solve(self, steps: int = STEPS, tell: Callable[[float], None] | None = None) -> dict[str, np.ndarray]:
        """``tell`` hears how far it is, 0 to 1."""
        best = (np.inf, self.start)
        rounds = 2 * len(LIMIT_COSTS)
        for i, home in enumerate((self.start, self.plain())):
            x = home
            for k, cost in enumerate(LIMIT_COSTS):
                before = i * len(LIMIT_COSTS) + k
                heard = (lambda step, b=before: tell((b + step / steps) / rounds)) if tell else None
                value, x = _descend(lambda x, h=home, c=cost: self.score(x, h, c), x, steps, tell=heard)
            if value < best[0]:
                best = (value, x)
        out = {}
        for s, taps in zip(self.sources, best[1], strict=True):  # what little is left over the limit
            out[s.id] = taps / max(1.0, float(self.drive(s, taps).max()) / 10 ** (s.boost_db / 20))
        return out

    def drive(self, s: Source, taps: np.ndarray) -> np.ndarray:
        """The strongest signal this sub can get per frequency (left and right alike), 1 = as in plain music.
        Where it has to fade out, the limit fades out with it."""
        both = np.abs(taps @ self.reach.T).sum(axis=0) / max(s.left + s.right, 1e-6)
        most = np.maximum(allowed(self.g, s, "left"), allowed(self.g, s, "right"))
        return both / np.maximum(most, 0.02)

    def heard(self, f: np.ndarray, place: Place, taps: dict[str, np.ndarray]) -> list[np.ndarray]:
        """Left and right signal at a place with these filters, on the main speakers' old time."""
        points = self.first + np.arange(self.count)
        basis = _basis(f, points, STEP_HZ)
        early = np.exp(2j * np.pi * f * self.lead)
        return [place.fixed[c] + early * sum(place.subs[s] * (basis @ t[c]) for s, t in taps.items()) for c in (0, 1)]


def _descend(score, x: np.ndarray, steps: int, memory: int = 12, tell: Callable[[int], None] | None = None) -> tuple[float, np.ndarray]:
    """Downhill in small numbers of steps (L-BFGS), without needing SciPy on the box."""
    value, grad = score(x)
    past: list[tuple[np.ndarray, np.ndarray, float]] = []
    for step in range(steps):
        if tell:
            tell(step)
        q = grad.copy()
        used = []
        for s, y, r in reversed(past):
            a = r * float(np.vdot(s, q))
            q -= a * y
            used.append(a)
        if past:
            s, y, _r = past[-1]
            q *= float(np.vdot(s, y) / np.vdot(y, y))
        else:
            q *= 0.05 / (np.linalg.norm(grad) + 1e-30)
        for (s, y, r), a in zip(past, reversed(used), strict=True):
            q += s * (a - r * float(np.vdot(y, q)))
        slope = -float(np.vdot(grad, q))
        if slope >= 0:
            past, q, slope = [], grad * 0.05 / (np.linalg.norm(grad) + 1e-30), -0.05 * float(np.linalg.norm(grad))
        size = 1.0
        for _ in range(25):
            new = x - size * q
            v, g = score(new)
            if v <= value + 1e-4 * size * slope:
                break
            size *= 0.4
        else:
            if not past:
                break
            past = []  # the picture of the slope was wrong: start it again from here
            continue
        s, y = new - x, g - grad
        if (sy := float(np.vdot(s, y))) > 1e-12 * float(np.vdot(y, y)):
            past = [*past[-(memory - 1) :], (s, y, 1 / sy)]
        done = value - v < 1e-5 and step > 20
        x, value, grad = new, v, g
        if done:
            break
    return value, x


def _numbers(grid: Grid, s: np.ndarray) -> dict[str, float]:
    power = grid.wide_smooth @ (np.abs(s[grid.wide_bins]) ** 2)
    return {"unevenness": float(np.std(10 * np.log10(power + 1e-30))), "late_db": grid.late_db(s), "level_db": float(10 * np.log10(np.mean(power) + 1e-30))}


def _spread(grid: Grid, sums: list[np.ndarray]) -> float:
    """How far the places differ, on average over the bass (dB between the loudest and the quietest)."""
    lines = np.array([10 * np.log10(grid.wide_smooth @ (np.abs(s[grid.wide_bins]) ** 2) + 1e-30) for s in sums])
    return float(np.sqrt(np.mean((lines.max(axis=0) - lines.min(axis=0)) ** 2)))


def _early_db(grid: Grid, s: np.ndarray, start: float) -> float:
    """Bass that is heard before the main speakers, against all of it (dB)."""
    y = np.fft.irfft(s * grid.decay_weight, grid.m) ** 2
    t = np.arange(grid.m) * grid.dt
    before = (t > grid.period / 2) | (t < start - 0.02)
    return float(10 * np.log10(y[before].sum() / y.sum() + 1e-12))


def rating(n: dict[str, float]) -> float:
    """One number for the evenness, ringing and level at a place, as Subwoofer Tuning counts them."""
    return n["unevenness"] + DECAY_WEIGHT * n["late_db"] - LEVEL_REWARD * n["level_db"]


def solve(grid: Grid, places: list[Place], sources: list[Source], lead_ms: float = 30.0, strength: str = "normal", bass_db: float = 0.0, tell: Callable[[int, int, float], None] | None = None) -> Result:
    """The filters, and a report that compares them with the settings in use at every place.
    ``tell``: hears which search runs now, how many there are, and how far all of it is (0 to 1)."""
    if not sources or not places:
        raise ValueError("MIMO-EQ needs at least one subwoofer and one microphone place.")
    if not LEADS_MS[0] <= lead_ms <= LEADS_MS[1]:
        raise ValueError(f"The main speakers' delay must be {LEADS_MS[0]:g} to {LEADS_MS[1]:g} ms.")
    f = grid.f
    problem = _Problem(grid, places, sources, lead_ms, bass_db, STRENGTHS[strength])
    parts = 1 + (len(places) if len(places) >= 3 else 0)

    def part(n: int) -> Callable[[float], None] | None:
        return (lambda x: tell(n, parts, (n - 1 + x) / parts)) if tell else None

    taps = problem.solve(tell=part(1))
    res = Result(STEP_HZ, taps, problem.first, lead_ms)

    def average(rows: list[dict[str, float]]) -> dict[str, float]:
        return {k: round(float(np.mean([r[k] for r in rows])), 2) for k in rows[0]}

    then = [problem.heard(f, p, taps) for p in places]
    rows = []
    for i, p in enumerate(places):
        row = {"id": p.id, "now": average([_numbers(grid, s) for s in p.now]), "then": average([_numbers(grid, s) for s in then[i]]), "untested": None}
        if len(places) >= 3:
            # The honest number: this place's own sweeps are left out while the filters are found.
            other = _Problem(grid, [x for x in places if x is not p], sources, lead_ms, bass_db, STRENGTHS[strength]).solve(tell=part(i + 2))
            row["untested"] = average([_numbers(grid, s) for s in problem.heard(f, p, other)])
        rows.append(row)
    weights = np.array([p.weight for p in places]) / sum(p.weight for p in places)

    def overall(which: str) -> dict[str, float]:
        return {k: round(float(sum(w * r[which][k] for w, r in zip(weights, rows, strict=True))), 2) for k in rows[0][which]}

    turn_at = [_arrival(f, p.mains[c]) for p in places for c in (0, 1)]
    early = max(_early_db(grid, s, turn_at[2 * i + c]) for i, pair in enumerate(then) for c, s in enumerate(pair))
    early_now = max(_early_db(grid, s, turn_at[2 * i + c]) for i, p in enumerate(places) for c, s in enumerate(p.now))
    bins, smooth = grid._smoothing(16.0, 200.0, per_octave=24)
    mid = max(range(len(places)), key=lambda i: places[i].weight)
    res.report = {
        "places": rows,
        "now": overall("now"),
        "then": overall("then"),
        "untested": (untested := overall("untested") if len(places) >= 3 else None),
        "better": None if untested is None else rating(untested) < rating(overall("now")) - BETTER,
        "spread_db": {"now": round(np.mean([_spread(grid, [p.now[c] for p in places]) for c in (0, 1)]), 1), "then": round(np.mean([_spread(grid, [t[c] for t in then]) for c in (0, 1)]), 1)} if len(places) > 1 else None,
        "early_db": {"now": round(early_now, 1), "then": round(early, 1)},
        "drive_db": {s.id: round(float(20 * np.log10(np.abs(taps[s.id] @ problem.reach.T).sum(axis=0).max() / (s.left + s.right) + 1e-6)), 1) for s in sources},
        "peak_db": {s.id: round(float(20 * np.log10(np.abs(taps[s.id] @ problem.reach.T).sum(axis=0).max() + 1e-6)), 2) for s in sources},
        "target": problem.levels,
        "curves": {
            "freqs_hz": [round(float(16.0 * 2 ** (i / 24)), 1) for i in range(smooth.shape[0])],
            "place": places[mid].id,
            **{f"{name}_{side}": _curve(grid, [pair[c]], bins, smooth) for name, pair in (("now", places[mid].now), ("then", then[mid])) for c, side in enumerate(("left", "right"))},
        },
    }
    return res


def spectrum(grid: Grid, ir: Impulse) -> np.ndarray:
    return grid.spectrum(ir)
