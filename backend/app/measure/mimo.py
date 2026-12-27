"""MIMO-EQ: one filter from the left and one from the right signal into every subwoofer, worked out together.

Each sub was measured by itself at several places, so what the microphone gets there from any set of
filters is a sum that can be worked out. This finds the filters whose sum comes closest to a chosen sound at all
places at once: even bass that arrives with the main speakers and does not ring on.

The main speakers are part of the sum and are never filtered here. They only play a little later
(``lead_ms``), so that a sub may start before them.

The filters are found directly as impulse responses with a fixed start and length. So a filter can never
ask for sound before the music arrives, which a solution per frequency can. What a sub may do is
limited per frequency:

* the mono subs and the rear sub fade out from 60 to 80 Hz, where the ear begins to hear where bass comes from,
* so does left signal on right speakers and the other way round,
* a left and a right sub that sit with the main speakers go on up to 120 Hz and fade out by 150 Hz,
* no sub is driven harder than ``boost_db`` above what plain music would ask of it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from app.audio.dba_optimizer import Impulse, _curve
from app.measure.optimizer import Grid, crossover_response

STEP_HZ = 800.0  # filter points per second while solving: enough for bass
LOBES = 6  # half width of the pulse each point stands for
LENGTH_MS = 250.0
SHARED_HZ = (60.0, 80.0)  # all subs help each other up to here, and not at all above
SAME_SIDE_HZ = (120.0, 150.0)
LOW_HZ = 18.0  # nothing is corrected below
LEADS_MS = (10.0, 60.0)
MIN_TOP_HZ = 300.0  # the sweeps must go at least this far
STRENGTHS = {"gentle": 0.12, "normal": 0.04, "strong": 0.012}
MOST_AIM_DB = 6.0
PASSES = 8  # to bring every sub under its limit
CHUNK = 512


@dataclass(frozen=True)
class Source:
    """One loudspeaker that may be filtered."""

    id: str
    left: float  # its part of a plain left signal, 0 to 1: what "0 dB of drive" means
    right: float
    side: str = ""  # "left" or "right" for a sub that belongs to that main speaker; "" for all others
    boost_db: float = 3.0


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


def _arrival(f: np.ndarray, main: np.ndarray, turn: np.ndarray) -> float:
    """When the main speaker is heard, in seconds after its own time zero."""
    use = (f >= 70) & (f <= 290)
    t = np.arange(-0.005, 0.12, 0.0002)
    x = main[use] * np.conj(turn[use]) * np.sin(np.pi * (f[use] - 70) / 220) ** 2
    y = np.abs(np.exp(2j * np.pi * np.outer(t, f[use])) @ x)
    # The first clear pulse: in a lively room a reflection can be stronger than the direct sound.
    tops = [i for i in range(1, len(y) - 1) if y[i] >= y[i - 1] and y[i] > y[i + 1] and y[i] >= 0.5 * y.max()]
    return float(t[tops[0] if tops else int(np.argmax(y))])


def targets(f: np.ndarray, places: list[Place], crossover, bass_db: float) -> tuple[list[tuple[np.ndarray, np.ndarray]], dict[str, float]]:
    """The wanted sound at each place for a left and a right signal, without the lead.

    The level is that of the bass in use, so that nothing changes but its shape. The phase is the main
    speakers' own: they are not filtered, and a sum that fights their crossover could never be even.
    """
    deep = float(np.mean([_mean_db(f, s, (25.0, 70.0)) for p in places for s in p.now]))
    high = float(np.mean([_mean_db(f, s, (90.0, 200.0)) for p in places for s in p.now]))
    high = min(max(high, deep - 6.0), deep + 6.0)
    level = high + (deep + bass_db - high) * _fade(f, (60.0, 120.0))
    low = np.maximum(f, 1e-3)
    s = 1j * low / 16.0
    roll = s**3 / ((s + 1) * (s * s + s + 1))  # as a good sub rolls off by itself
    turn = np.ones(len(f), complex)
    if crossover is not None and crossover.enabled:
        c = crossover_response(f, crossover.kind, crossover.order, crossover.freq)
        turn = c / np.abs(c)
    shape = 10 ** (level / 20) * roll * turn
    out = [tuple(shape * np.exp(-2j * np.pi * f * _arrival(f, m, turn)) for m in p.mains) for p in places]
    return out, {"deep_db": round(deep, 1), "high_db": round(high, 1)}


# ------------------------------------------------------------------ solving


class _Problem:
    """The sums each place contributes, kept apart so that one place can be left out as a test."""

    def __init__(self, f: np.ndarray, places: list[Place], sources: list[Source], crossover, lead_ms: float, bass_db: float) -> None:
        self.sources, self.places, self.lead = sources, places, lead_ms / 1000
        self.first, self.count = LOBES, round(LENGTH_MS / 1000 * STEP_HZ)
        points = self.first + np.arange(self.count)
        self.full, self.crossover, self.bass_db = f, crossover, bass_db
        self.wanted, self.levels = targets(f, places, crossover, bass_db)
        use = (f >= 12.0) & (f <= SAME_SIDE_HZ[1])
        fb = self.f = f[use]
        later = np.exp(-2j * np.pi * fb * self.lead)
        size = np.abs(self.wanted[0][0][use])
        # Every octave counts the same. Below LOW_HZ and above the shared range it fades out.
        care = np.sqrt(np.gradient(fb) / fb) / size * np.sqrt(np.clip((fb - 14.0) / (LOW_HZ + 4 - 14.0), 0, 1) * _fade(fb, SAME_SIDE_HZ))
        basis = _basis(fb, points, STEP_HZ)
        self.loud = {s.id: float(np.sqrt(np.mean([np.mean(np.abs(p.subs[s.id][use][(fb > 25) & (fb < 70)] / size[(fb > 25) & (fb < 70)]) ** 2) for p in places]))) for s in sources}
        k = len(sources) * self.count
        self.a, self.rows, self.use, self.scale = [], [], use, later * care
        for p in places:
            m = np.concatenate([(p.subs[s.id][use] * care)[:, None] * basis for s in sources], axis=1)
            self.a.append((m.conj().T @ m).real)
            self.rows.append(m.conj().T)
        self._aim(0.0)
        assert self.a[0].shape == (k, k)
        # The limits are watched on a coarser scale, up to where the pulses themselves end.
        self.g = np.concatenate([np.arange(2.0, 160.0, 1.0), np.arange(160.0, STEP_HZ, 4.0)])
        self.width = np.gradient(self.g) / np.maximum(self.g, 15.0)
        self.reach = _basis(self.g, points, STEP_HZ)
        tail = np.clip((np.arange(self.count) / self.count - 0.75) / 0.25, 0, 1) ** 2
        self.tail = tail * float(np.mean([np.trace(a) for a in self.a])) / k

    def _aim(self, extra_db: float) -> None:
        wanted = targets(self.full, self.places, self.crossover, self.bass_db + extra_db)[0]
        self.b = [np.stack([(m @ ((want[c] - p.fixed[c])[self.use] * self.scale)).real for c in (0, 1)]) for m, p, want in zip(self.rows, self.places, wanted, strict=True)]

    def solve(self, strength: float, skip: int | None = None) -> dict[str, np.ndarray]:
        chosen = [i for i in range(len(self.places)) if i != skip]
        total = sum(self.places[i].weight for i in chosen)
        a = sum(self.a[i] * (self.places[i].weight / total) for i in chosen)
        b = sum(self.b[i] * (self.places[i].weight / total) for i in chosen)
        room = {(s.id, c): np.maximum(allowed(self.g, s, side), 1e-3) for s in self.sources for c, side in enumerate(("left", "right"))}
        push = {key: strength / v**2 for key, v in room.items()}
        n, out = self.count, {}
        for _ in range(PASSES):
            for c in (0, 1):
                m = a.copy()
                for i, s in enumerate(self.sources):
                    cost = push[s.id, c] * self.width * self.loud[s.id] ** 2
                    lags = np.cos(2 * np.pi * np.outer(np.arange(n) / STEP_HZ, self.g)) @ (cost * _pulse_spectrum(self.g, STEP_HZ) ** 2)
                    block = slice(i * n, (i + 1) * n)
                    m[block, block] += lags[np.abs(np.subtract.outer(np.arange(n), np.arange(n)))] + np.diag(self.tail)
                m[np.diag_indices_from(m)] += 1e-9 * np.trace(a) / len(a)
                x = np.linalg.solve(m, b[c])
                for i, s in enumerate(self.sources):
                    out.setdefault(s.id, np.zeros((2, n)))[c] = x[i * n : (i + 1) * n]
            worst = 0.0
            for s in self.sources:
                over = self.drive(s, out[s.id]) / 10 ** (s.boost_db / 20)
                worst = max(worst, float(over.max()))
                for c in (0, 1):
                    push[s.id, c] = push[s.id, c] * np.maximum(1.0, over) ** 2.5
            if worst <= 1.03:
                break
        for s in self.sources:  # what little is left over the limit
            out[s.id] = out[s.id] / max(1.0, float(self.drive(s, out[s.id]).max()) / 10 ** (s.boost_db / 20))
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


def solve(grid: Grid, places: list[Place], sources: list[Source], crossover=None, lead_ms: float = 30.0, strength: str = "normal", bass_db: float = 0.0) -> Result:
    """The filters, and a report that compares them with the settings in use at every place."""
    if not sources or not places:
        raise ValueError("MIMO-EQ needs at least one subwoofer and one microphone place.")
    if not LEADS_MS[0] <= lead_ms <= LEADS_MS[1]:
        raise ValueError(f"The main speakers' delay must be {LEADS_MS[0]:g} to {LEADS_MS[1]:g} ms.")
    f = grid.f
    problem = _Problem(f, places, sources, crossover, lead_ms, bass_db)
    # A sum that is only nearly right is always too quiet, so the aim is raised until the level is right.
    extra, taps = 0.0, problem.solve(STRENGTHS[strength])
    for _ in range(3):
        got = np.mean([_mean_db(f, s, (25.0, 70.0)) for p in places for s in problem.heard(f, p, taps)])
        short = problem.levels["deep_db"] + bass_db - float(got)
        if abs(short) < 0.3 or extra >= MOST_AIM_DB:
            break
        extra = min(MOST_AIM_DB, extra + short)
        problem._aim(extra)
        taps = problem.solve(STRENGTHS[strength])
    res = Result(STEP_HZ, taps, problem.first, lead_ms)

    def average(rows: list[dict[str, float]]) -> dict[str, float]:
        return {k: round(float(np.mean([r[k] for r in rows])), 2) for k in rows[0]}

    then = [problem.heard(f, p, taps) for p in places]
    rows = []
    for i, p in enumerate(places):
        row = {"id": p.id, "now": average([_numbers(grid, s) for s in p.now]), "then": average([_numbers(grid, s) for s in then[i]]), "untested": None}
        if len(places) >= 3:
            # The honest number: this place's own sweeps are left out while the filters are found.
            other = problem.solve(STRENGTHS[strength], skip=i)
            row["untested"] = average([_numbers(grid, s) for s in problem.heard(f, p, other)])
        rows.append(row)
    weights = np.array([p.weight for p in places]) / sum(p.weight for p in places)

    def overall(which: str) -> dict[str, float]:
        return {k: round(float(sum(w * r[which][k] for w, r in zip(weights, rows, strict=True))), 2) for k in rows[0][which]}

    turn_at = [_arrival(f, p.mains[c], np.ones(len(f), complex)) for p in places for c in (0, 1)]
    early = max(_early_db(grid, s, turn_at[2 * i + c]) for i, pair in enumerate(then) for c, s in enumerate(pair))
    early_now = max(_early_db(grid, s, turn_at[2 * i + c]) for i, p in enumerate(places) for c, s in enumerate(p.now))
    bins, smooth = grid._smoothing(16.0, 200.0, per_octave=24)
    mid = max(range(len(places)), key=lambda i: places[i].weight)
    res.report = {
        "places": rows,
        "now": overall("now"),
        "then": overall("then"),
        "untested": overall("untested") if len(places) >= 3 else None,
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
