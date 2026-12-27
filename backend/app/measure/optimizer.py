"""Finds subwoofer delays, levels, polarity and EQ cuts from one measurement of each sub.

Every sub was measured by itself, so the bass at the seat for any settings is a sum that can be
worked out: each sub's response, moved, scaled and turned around in software. The settings are
scored the way the DBA optimizer does it: how even the bass is, and how much of it still rings after
the direct sound. The output that is lined up with the main speakers (the anchor) never moves.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np

from app.audio.dba_optimizer import BAND_HZ, DECAY_WEIGHT, Impulse, _curve, _Grid
from app.audio.eq import biquad_magnitude_db

WIDE_HZ = (22.0, 80.0)  # for a sound where nothing is missing up there: see Model.wide
DELAY_MAX_MS = 45.0
SUB_TRIM_DB = (-12.0, 0.0)  # relative to the level it was measured at
REAR_TRIM_DB = (-6.0, 6.0)
LEVEL_REWARD = 0.04  # score points per dB of bass level, so that no sub is simply turned down
LOSS_FREE_DB = 4.0  # evenness may cost this much bass level
LOSS_COST = 0.3  # score points per dB beyond that: subs that cancel each other are even, but useless
SEEDS = (1, 2, 3)  # the search starts from three different sets of guesses
CUT_Q = (2.0, 3.0, 4.0, 5.0)  # narrower ones fit one point of the room only
CUT_APART = 2 ** (1 / 3)  # two cuts closer than this are one deep cut
PAIR_STEP_DB = 4.0  # tried: one sub of a pair quieter by this much
PAIR_CLEARLY = 0.3  # what turning a knob or a wire must gain to be worth telling
CLEARLY = 0.2  # normal rear polarity must be this much better to be mentioned
NEAR = 0.1
# Bass against the main speakers: the average level of each, in dB, over these ranges
BASS_HZ = (25.0, 80.0)  # the subs and the woofers together
ABOVE_HZ = (100.0, 250.0)  # the main speakers alone; a REW sweep to 300 Hz covers it
REAR_ID = "rear"
SAME_DB = (3.0, -10.0, 8.0)  # the check seat: how much worse a hole or peak may get, and from where it matters
WORST_WEIGHT = 0.5  # with several subs to set: how much the worst seat or side counts extra
CUT_RANGE_HZ = (22.0, 75.0)
MAX_CUTS = 3
MAX_CUT_DB = 9.0


@dataclass(frozen=True)
class Group:
    """What can be set for one sub output (or the rear sub)."""

    id: str
    left_ms: float = 0.0  # delay of its left (or only) speaker
    right_ms: float = 0.0
    trim_db: float = 0.0
    inverted: bool = False
    # What may be searched. ``split``: left and right each have their own delay.
    free: bool = False
    split: bool = True
    turn: bool = True  # polarity may be changed
    trim_range: tuple[float, float] = SUB_TRIM_DB
    floor_ms: float = 0.0  # the left delay cannot go below this (a part of it is fixed elsewhere)


class Grid(_Grid):
    def __init__(self, fs: float):
        super().__init__(fs)
        self.wide_bins, self.wide_smooth = self._smoothing(*WIDE_HZ, per_octave=24)


@dataclass
class Model:
    """Measured spectra and how they add up."""

    grid: Grid
    spectra: list[dict[str, np.ndarray]]  # per microphone position: target -> spectrum
    shares: dict[str, tuple[float, ...]]  # target -> its part of each sound: left, right, and more if there are any
    owner: dict[str, tuple[str, str]]  # target -> (group, side)
    measured: dict[str, Group]  # the settings each group was measured with
    mains: list[dict[str, np.ndarray]] = field(default_factory=list)  # per position: side -> spectrum
    main_shares: dict[str, tuple[float, ...]] = field(default_factory=lambda: {"left": (1.0, 0.0), "right": (0.0, 1.0)})

    floor_db: float | None = None  # below this bass level a guess costs extra
    filter: np.ndarray | None = None  # room cuts, the same on every sub (the main speakers do not get them)

    # Per sum of ``sides``: scored up to 80 Hz instead of 55. The woofers play up there as well, so that
    # makes sense only when they are in the sum, or for the LFE channel, which they never play.
    wide: list[bool] = field(default_factory=list)

    def is_wide(self, i: int) -> bool:
        return i < len(self.wide) and self.wide[i]

    def unevenness(self, i: int, s: np.ndarray) -> float:
        """Of sum number ``i``; ``s`` can be the whole spectrum or only ``wide_bins``."""
        g = self.grid
        bins, smooth = (g.wide_bins, g.wide_smooth) if self.is_wide(i) else (g.score_bins, g.smooth)
        part = s[bins] if len(s) == len(g.f) else s[: len(bins)]  # both ranges start at the same bin
        return float(np.std(10 * np.log10(smooth @ (np.abs(part) ** 2) + 1e-30)))

    def with_cuts(self, cuts: list[dict]) -> Model:
        return replace(self, floor_db=None, filter=cut_response(self.grid.f, cuts) if cuts else None)

    @property
    def sounds(self) -> int:
        return len(next(iter(self.shares.values())))

    def sides(self, groups: dict[str, Group], bins=None) -> list[np.ndarray]:
        f = self.grid.f if bins is None else self.grid.f[bins]
        factor = {}
        for t, (gid, side) in self.owner.items():
            g, m = groups.get(gid), self.measured[gid]
            if g is None:
                continue
            ms = (g.right_ms - m.right_ms) if side == "right" else (g.left_ms - m.left_ms)
            sign = -1.0 if g.inverted != m.inverted else 1.0
            factor[t] = sign * 10 ** ((g.trim_db - m.trim_db) / 20) * np.exp(-2j * np.pi * f * ms / 1000)
        out = []
        for i, at in enumerate(self.spectra):
            for s in range(self.sounds):
                total = np.zeros(len(f), complex)
                for t, fac in factor.items():
                    if t in at:
                        total += self.shares[t][s] * fac * (at[t] if bins is None else at[t][bins])
                if self.filter is not None:
                    total *= self.filter if bins is None else self.filter[bins]
                for side, main in self.mains[i].items() if i < len(self.mains) else ():
                    if part := self.main_shares[side][s]:
                        total += part * (main if bins is None else main[bins])
                out.append(total)
        return out


def build(positions: list[dict[str, Impulse]], shares, owner, measured, mains: list[dict[str, Impulse]] | None = None) -> Model:
    fs = next(iter(positions[0].values())).fs
    grid = Grid(fs)
    return Model(
        grid,
        [{t: grid.spectrum(ir) for t, ir in p.items()} for p in positions],
        shares,
        owner,
        measured,
        [{s: grid.spectrum(ir) for s, ir in p.items()} for p in mains or []],
    )


def _level(grid: _Grid, s: np.ndarray) -> float:
    return float(10 * np.log10(np.mean(np.abs(s) ** 2) + 1e-30))


def metrics(model: Model, groups: dict[str, Group]) -> dict[str, float]:
    sums = model.sides(groups)
    grid = model.grid
    uneven = [model.unevenness(i, s) for i, s in enumerate(sums)]
    return {
        "unevenness": float(np.mean(uneven)),
        "worst": float(np.max(uneven)),
        "late_db": float(np.mean([grid.late_db(s) for s in sums])),
        "level_db": float(np.mean([_level(grid, s[grid.score_bins]) for s in sums])),
    }


def _loss(model: Model, groups: dict[str, Group], level: float) -> float:
    if model.floor_db is None or not _worst(groups):
        return 0.0
    return LOSS_COST * max(0.0, model.floor_db - level)


def _boost(groups: dict[str, Group]) -> float:
    return sum(max(0.0, g.trim_db) for g in groups.values()) * 0.02


def _quick(model: Model, groups: dict[str, Group]) -> float:
    """Unevenness and level only: fast enough for thousands of guesses."""
    grid = model.grid
    sums = model.sides(groups, grid.wide_bins if any(model.wide) else grid.score_bins)
    uneven = [model.unevenness(i, s) for i, s in enumerate(sums)]
    level = sum(_level(grid, s[: len(grid.score_bins)]) for s in sums) / len(sums)
    mean = sum(uneven) / len(uneven)
    return mean + _worst(groups) * (max(uneven) - mean) - LEVEL_REWARD * level + _loss(model, groups, level) + _boost(groups)


def _worst(groups: dict[str, Group]) -> float:
    """The rear sub alone is searched exactly as the DBA optimizer does it."""
    return WORST_WEIGHT if any(g.free and gid != "rear" for gid, g in groups.items()) else 0.0


def _full(model: Model, groups: dict[str, Group]) -> float:
    m = metrics(model, groups)
    return m["unevenness"] + _worst(groups) * (m["worst"] - m["unevenness"]) + DECAY_WEIGHT * m["late_db"] - LEVEL_REWARD * m["level_db"] + _loss(model, groups, m["level_db"]) + _boost(groups)


def _moves(g: Group, ms: float, db: float) -> list[Group]:
    """Small changes to one group that stay inside its limits."""
    out = []
    for d in (-ms, ms):
        out.append(replace(g, left_ms=g.left_ms + d, right_ms=g.right_ms + d))
        if g.split:
            out += [replace(g, left_ms=g.left_ms + d), replace(g, right_ms=g.right_ms + d)]
    out += [replace(g, trim_db=g.trim_db + d) for d in (-db, db)]
    if g.turn:
        out.append(replace(g, inverted=not g.inverted))
    return [x for x in out if _allowed(x)]


def _allowed(g: Group) -> bool:
    lo, hi = g.trim_range
    return 0.0 <= min(g.left_ms, g.right_ms) and g.left_ms >= g.floor_ms - 1e-9 and max(g.left_ms, g.right_ms) <= DELAY_MAX_MS and lo - 1e-9 <= g.trim_db <= hi + 1e-9


def _guess(g: Group, rng: np.random.Generator) -> Group:
    left = float(rng.uniform(g.floor_ms, DELAY_MAX_MS))
    right = float(np.clip(left + rng.normal(0, 6), 0, DELAY_MAX_MS)) if g.split else left + g.right_ms - g.left_ms
    if not 0 <= right <= DELAY_MAX_MS:
        left, right = g.left_ms, g.right_ms
    lo, hi = g.trim_range
    return replace(g, left_ms=left, right_ms=right, trim_db=float(rng.uniform(max(lo, hi - 8), hi)), inverted=bool(rng.integers(2)) if g.turn else g.inverted)


def _refine(model: Model, groups: dict[str, Group], score, steps) -> tuple[float, dict[str, Group]]:
    best, now = score(model, groups), dict(groups)
    for ms, db in steps:
        for _round in range(60):
            tries = [(gid, x) for gid, g in now.items() if g.free for x in _moves(g, ms, db)]
            scored = [(score(model, {**now, gid: x}), i) for i, (gid, x) in enumerate(tries)]
            if not scored or min(scored)[0] >= best - 1e-4:
                break
            best, i = min(scored)
            now[tries[i][0]] = tries[i][1]
    return best, now


def search(model: Model, groups: dict[str, Group], guesses: int = 3000, seeds: tuple[int, ...] = SEEDS) -> tuple[float, dict[str, Group]]:
    """The best settings found for the groups marked ``free``. ``groups`` is the starting point."""
    return min((r for s in seeds for r in _search_once(model, groups, guesses, s)), key=lambda r: r[0])


def spare(model: Model, check: Model, found: list[tuple[float, dict[str, Group]]]) -> tuple[float, dict[str, Group]]:
    """Of the settings that are nearly the best, the ones that are kindest to one more seat. That seat
    never makes the result for the others noticeably worse."""
    found = sorted(found, key=lambda r: r[0])
    allowed = found[0][0] + NEAR

    def kind(_model: Model, g: dict[str, Group]) -> float:
        return _full(check, g) + 100 * max(0.0, _full(model, g) - allowed)

    starts: list[dict[str, Group]] = []
    for score, g in found:
        if (score <= allowed and g not in starts) or not starts:
            starts.append(g)
    _value, best = min((_refine(model, g, kind, ((1.0, 1.0), (0.25, 0.5))) for g in starts[:3]), key=lambda r: r[0])
    return _full(model, best), best


def _search_once(model: Model, groups: dict[str, Group], guesses: int, seed: int) -> list[tuple[float, dict[str, Group]]]:
    """Every good place this seed led to."""
    free = [gid for gid, g in groups.items() if g.free]
    if not free:
        return [(_full(model, groups), dict(groups))]
    rng = np.random.default_rng(seed)
    pool = [groups] + [{**groups, **{gid: _guess(groups[gid], rng) for gid in free}} for _ in range(guesses)]
    scores = [_quick(model, p) for p in pool]
    ranked = sorted(range(len(pool)), key=scores.__getitem__)
    starts = [pool[i] for i in dict.fromkeys([0, *ranked[:10]])]
    rough = sorted((_refine(model, s, _quick, ((2.0, 2.0), (0.5, 1.0))) for s in starts), key=lambda r: r[0])
    return [_refine(model, s, _full, ((1.0, 1.0), (0.25, 0.5))) for s in [groups, *(r[1] for r in rough[:4])]]


def _tidy(g: Group, floor_trim: float) -> Group:
    return replace(g, left_ms=round(g.left_ms, 2), right_ms=round(g.right_ms, 2), trim_db=round(max(floor_trim, g.trim_db) * 2) / 2) if g.free else g


def delay_range(model: Model, groups: dict[str, Group], gid: str) -> list[float]:
    """How far this group's delay can move with nearly the same result."""
    g, best = groups[gid], _full(model, groups)
    ends = []
    for step in (-0.25, 0.25):
        shift = 0.0
        while abs(shift) < 8:
            x = replace(g, left_ms=g.left_ms + shift + step, right_ms=g.right_ms + shift + step)
            if not _allowed(x) or _full(model, {**groups, gid: x}) > best + NEAR:
                break
            shift += step
        ends.append(round(g.left_ms + shift, 2))
    return ends


# ------------------------------------------------------------------ EQ cuts


def find_cuts(model: Model, groups: dict[str, Group], count: int) -> list[dict[str, float]]:
    """Up to ``count`` cuts for peaks that every seat and side has. The same cuts go on every sub, so the
    sum changes by exactly the cut and the timing stays right."""
    grid = model.grid
    centres = CUT_RANGE_HZ[0] * 2 ** np.arange(0, math.log2(CUT_RANGE_HZ[1] / CUT_RANGE_HZ[0]), 1 / 24)
    sums = model.sides(groups)
    curves = np.array([[10 * np.log10(np.mean(np.abs(s[(grid.f >= c / 2 ** (1 / 24)) & (grid.f < c * 2 ** (1 / 24))]) ** 2) + 1e-30) for c in centres] for s in sums])
    # Cut only what is a peak everywhere: the average, but no more than the least affected seat needs.
    ref = np.median(curves, axis=1, keepdims=True)
    over = np.minimum((curves - ref).mean(axis=0), (curves - ref).min(axis=0) + 3.0)
    cuts: list[dict[str, float]] = []
    open_ = np.ones(len(centres), bool)
    for _ in range(count):
        if not open_.any():
            break
        i = int(np.argmax(np.where(open_, over, -np.inf)))
        if over[i] < 2.5:
            break
        depth = -round(min(MAX_CUT_DB, over[i] - 0.5) * 2) / 2
        q = min(CUT_Q, key=lambda q, i=i, d=depth: float(np.sum(np.maximum(over + _bell(centres, centres[i], d, q), 0) ** 2 + 2 * np.minimum(over + _bell(centres, centres[i], d, q) - np.minimum(over, 0), 0) ** 2)))
        cuts.append({"freq": round(float(centres[i]), 1), "gain": depth, "q": q})
        over = over + _bell(centres, centres[i], depth, q)
        open_ &= np.maximum(centres / centres[i], centres[i] / centres) >= CUT_APART
    return cuts


def _bell(f: np.ndarray, centre: float, gain: float, q: float) -> np.ndarray:
    return np.array(biquad_magnitude_db("Peaking", float(centre), gain, q, f))


def cut_response(f: np.ndarray, cuts: list[dict], fs: float = 96000.0) -> np.ndarray:
    """The cuts as a complex factor (what CamillaDSP's biquads do)."""
    z = np.exp(-2j * np.pi * f / fs)
    h = np.ones(len(f), complex)
    for c in cuts:
        a, w = 10 ** (c["gain"] / 40), 2 * math.pi * c["freq"] / fs
        alpha = math.sin(w) / (2 * c["q"])
        num = (1 + alpha * a) - 2 * math.cos(w) * z + (1 - alpha * a) * z**2
        den = (1 + alpha / a) - 2 * math.cos(w) * z + (1 - alpha / a) * z**2
        h *= num / den
    return h


def crossover_response(f: np.ndarray, kind: str, order: int, freq: float) -> np.ndarray:
    """A low-pass as CamillaDSP builds it (Butterworth, or two of them for Linkwitz-Riley)."""
    s = 1j * f / freq
    n, twice = (order // 2, 2) if kind == "LinkwitzRiley" else (order, 1)
    h = np.ones(len(f), complex)
    for k in range(n // 2):
        h /= s * s + 2 * math.sin(math.pi * (2 * k + 1) / (2 * n)) * s + 1
    if n % 2:
        h /= s + 1
    return h**twice


def low_pass_response(f: np.ndarray, p) -> np.ndarray:
    return crossover_response(f, p.kind, p.order, p.freq) if p is not None and p.enabled else np.ones(len(f), complex)


def other_low_pass(ir: Impulse, measured, wanted, top_hz: float = 200.0) -> Impulse:
    """A sub that was measured with one low-pass, as it is with another. ``top_hz``: where the sweep ended."""
    same = ("enabled", "kind", "order", "freq")
    if all(getattr(measured, k) == getattr(wanted, k) for k in same):
        return ir
    n = 1 << math.ceil(math.log2(len(ir.data) * 2))
    f = np.fft.rfftfreq(n, 1 / ir.fs)
    h = np.fft.rfft(ir.data, n) * low_pass_response(f, wanted) / low_pass_response(f, measured)
    h *= np.clip((1.25 * top_hz - f) / (0.25 * top_hz), 0, 1)  # above the sweep there is only noise
    return Impulse(np.fft.irfft(h, n)[: len(ir.data)], ir.fs, ir.t0)


# ------------------------------------------------------------------ one seat at a time


def seat_view(model: Model, groups: dict[str, Group]) -> dict[str, float]:
    """The bass at one seat (20 to 80 Hz for holes and peaks): the worst of all sounds, against that
    sound's own average. ``hole_sure``: False when the woofers play there too and are not in the sum."""
    grid = model.grid
    sums = model.sides(groups)
    bins, smooth = grid._smoothing(20.0, 80.0, per_octave=24)
    centres = 20.0 * 2 ** (np.arange(smooth.shape[0]) / 24)
    hole, peak, sure = (0.0, 0.0), (0.0, 0.0), True
    for i, s in enumerate(sums):
        line = 10 * np.log10(smooth @ (np.abs(s[bins]) ** 2) + 1e-30)
        line = line - _level(grid, s[bins])
        low, high = int(np.argmin(line)), int(np.argmax(line))
        if line[low] < hole[0]:
            hole, sure = (float(line[low]), float(centres[low])), model.is_wide(i) or centres[low] <= BAND_HZ[1]
        peak = max(peak, (float(line[high]), float(centres[high])))
    return _rounded(
        {
            "unevenness": float(np.mean([model.unevenness(i, s) for i, s in enumerate(sums)])),
            "hole_db": hole[0],
            "hole_hz": hole[1],
            "peak_db": peak[0],
            "peak_hz": peak[1],
            "level_db": float(np.mean([_level(grid, s[grid.score_bins]) for s in sums])),
        }
    ) | {"hole_sure": bool(sure)}


def got_worse(now: dict[str, float], then: dict[str, float]) -> list[str]:
    """What became clearly worse at a seat, in words. Empty: nothing did."""
    more, hole, peak = SAME_DB
    out = []
    if then["hole_db"] < min(hole, now["hole_db"] - more):
        out.append(f"a hole of {-then['hole_db']:.0f} dB at {then['hole_hz']:.0f} Hz (now {-now['hole_db']:.0f} dB)" + ("" if then.get("hole_sure", True) else " in the subwoofers alone, which the woofers may fill"))
    if then["peak_db"] > max(peak, now["peak_db"] + more):
        out.append(f"a peak of {then['peak_db']:.0f} dB at {then['peak_hz']:.0f} Hz (now {now['peak_db']:.0f} dB)")
    if then["unevenness"] > now["unevenness"] + 1.0:
        out.append(f"less even bass ({then['unevenness']:.1f}, now {now['unevenness']:.1f})")
    if abs(change := then["level_db"] - now["level_db"]) > 5.0:
        out.append(f"{abs(change):.0f} dB {'more' if change > 0 else 'less'} bass on average")
    return out


# ------------------------------------------------------------------ bass against the main speakers


def bass_balance(model: Model, groups: dict[str, Group]) -> float | None:
    """How much louder the bass at the seat is than the main speakers above it, in dB, averaged over
    the left and right sounds and the places that have main speaker sweeps. None without them."""
    grid = model.grid
    sums = model.sides(groups)

    def level(s: np.ndarray, span: tuple[float, float]) -> float:
        bins, smooth = grid._smoothing(*span, per_octave=24)
        return float(np.mean(10 * np.log10(smooth @ (np.abs(s[bins]) ** 2) + 1e-30)))

    out = []
    for i, mains in enumerate(model.mains):
        for k, side in enumerate(("left", "right")):
            if side in mains:
                out.append(level(sums[model.sounds * i + k], BASS_HZ) - level(mains[side], ABOVE_HZ))
    return float(np.mean(out)) if out else None


def shift_levels(model: Model, groups: dict[str, Group], ids: list[str], target_db: float) -> tuple[dict[str, Group], dict[str, float]]:
    """Every sub in ``ids`` louder or quieter by the same amount, so that the bass lands ``target_db``
    above the main speakers. Hydra cannot go past a sub's own top level: ``short_db`` is what is left
    for the amplifiers' gain knobs."""

    def moved(db: float) -> dict[str, Group]:
        return {gid: replace(g, trim_db=g.trim_db + db) if gid in ids else g for gid, g in groups.items()}

    low, high = -30.0, 30.0
    for _ in range(40):
        mid = (low + high) / 2
        low, high = (low, mid) if bass_balance(model, moved(mid)) > target_db else (mid, high)
    wanted = (low + high) / 2
    top = min((REAR_TRIM_DB[1] if gid == REAR_ID else 0.0) - groups[gid].trim_db for gid in ids)
    bottom = max((REAR_TRIM_DB[0] if gid == REAR_ID else -40.0) - groups[gid].trim_db for gid in ids)
    shift = min(round(min(top, max(bottom, wanted)) * 2) / 2, math.floor(top * 2 + 1e-9) / 2)
    return moved(shift), {"shift_db": shift, "short_db": round(wanted - shift, 1) if abs(wanted - shift) >= 0.75 else 0.0}


# ------------------------------------------------------------------ one sub of a pair


def pair_advice(model: Model, best: dict[str, Group]) -> list[dict[str, Any]]:
    """Hydra sets level and polarity for both subs of a pair together. Would the result be clearly better with
    one of them turned around (its speaker wires swapped) or quieter (its amplifier's gain)? For every free
    pair the best such change, or nothing. A swapped wire is only a change of sign, so no new sweep is needed
    to know."""
    out = []
    here = _full(model, best)
    pairs = [[t for t, (owner, _side) in model.owner.items() if owner == gid] for gid, g in best.items() if g.free and g.turn]
    for two in pairs:
        if len(two) != 2 or model.shares[two[0]] != model.shares[two[1]]:
            continue
        found = []
        for target, kind, factor in ((two[1], "wires", -1.0), *((t, "gain", 10 ** (-PAIR_STEP_DB / 20)) for t in two)):
            changed = replace(model, spectra=[{**at, target: at[target] * factor} if target in at else at for at in model.spectra])
            score, groups = search(changed, best, guesses=500, seeds=(1,))
            found.append((score, kind, target, metrics(changed, groups)))
        score, kind, target, then = min(found, key=lambda x: x[0])
        if score < here - PAIR_CLEARLY:
            out.append({"target": target, "kind": kind, "now": _rounded(metrics(model, best)), "then": _rounded(then)})
    return out


# ------------------------------------------------------------------ the whole job


def _fit(model: Model, now: dict[str, Group], anchor: str, start: list[dict], cuts: int, seeds: tuple[int, ...]) -> tuple[Model, list[tuple[float, dict[str, Group]]], list[dict]]:
    """Delays, levels and cuts from one starting point: the model with the cuts, the good settings (best
    first) and the cuts."""

    def ready(chosen: list[dict]) -> Model:
        # Never much quieter than now, nor than the anchor alone: more subs should not give less bass.
        m = model.with_cuts(chosen)
        m.floor_db = max(metrics(m, now)["level_db"] - LOSS_FREE_DB, metrics(m, {anchor: now[anchor]})["level_db"] - 1.0)
        return m

    m = ready(start)
    found = sorted((r for s in seeds for r in _search_once(m, now, 3000, s)), key=lambda r: r[0])
    if cuts <= 0:
        return m, found, start
    chosen, best = list(start), found[0][1]
    even = metrics(m, best)["unevenness"]
    for cut in find_cuts(m, best, cuts - len(chosen)):
        value = metrics(model.with_cuts([*chosen, cut]), best)["unevenness"]
        if value < even - 0.1 and all(max(cut["freq"] / c["freq"], c["freq"] / cut["freq"]) >= CUT_APART for c in chosen):
            chosen, even = [*chosen, cut], value  # keep only what really helps
    for cut in list(chosen) if start else []:
        fewer = [c for c in chosen if c != cut]
        if (value := metrics(model.with_cuts(fewer), best)["unevenness"]) < even + 0.1:
            chosen, even = fewer, value
    if chosen == start:
        return m, found, chosen
    m = ready(chosen)
    again = [_refine(m, g, _full, ((1.0, 1.0), (0.25, 0.5))) for _score, g in found[:3]]
    return m, sorted(again, key=lambda r: r[0]), chosen


def optimize(
    model: Model,
    now: dict[str, Group],
    anchor: str,
    cuts: int = MAX_CUTS,
    any_rear_polarity: bool = False,
    in_use: list[dict] | None = None,
    keep_cuts: bool = False,
    seats: dict[str, Model] | None = None,
    check: Model | None = None,
    bass_db: float | None = None,
    bass_ids: list[str] | None = None,
    pairs: bool = False,
) -> dict[str, Any]:
    """``now``: the settings in use; groups marked ``free`` are searched. ``in_use``: the room cuts that
    play now; ``keep_cuts``: they stay. ``seats``: one model per place, for the table. ``check``: a seat
    that only decides between settings that are nearly equal for the others. ``bass_db``: after the
    search, move the subs in ``bass_ids`` together so that the bass is this far above the main speakers.
    ``pairs``: also say if one sub of a pair should be turned around or down by hand."""
    in_use = in_use or []
    warnings: list[str] = []
    # The cuts and the timing depend on each other. So the search starts without cuts, and once more with
    # the ones in use: a new result is never worse than new delays with the old cuts.
    starts = [in_use] if keep_cuts else [[], in_use] if in_use and len(in_use) <= cuts else [[]]
    tries = [_fit(model, now, anchor, start, 0 if keep_cuts else cuts, SEEDS if i == 0 else SEEDS[:1]) for i, start in enumerate(starts)]
    fitted, found_all, after_cuts = min(tries, key=lambda t: t[1][0][0])
    best_score, best = spare(fitted, check.with_cuts(after_cuts), found_all) if check else found_all[0]
    best = {gid: _tidy(g, g.trim_range[0]) for gid, g in best.items()}
    alternative = None
    rear = now.get("rear")
    if rear is not None and rear.free and not any_rear_polarity:
        other_score, other = search(fitted, {**best, "rear": replace(best["rear"], inverted=not best["rear"].inverted)}, guesses=600, seeds=(1,))
        if other_score < best_score - CLEARLY:
            alternative = _view(_tidy(other["rear"], REAR_TRIM_DB[0]))
    playing = model.with_cuts(in_use)
    before, final = metrics(playing, now), metrics(fitted, best)
    if _full(playing, now) <= _full(replace(fitted, floor_db=None), best) + 0.02:
        warnings.append("The settings in use are already about as good as the best that was found.")
    for gid, g in best.items():
        if not g.free:
            continue
        if (min(g.left_ms, g.right_ms) <= 0.01 or g.left_ms <= g.floor_ms + 0.01) and gid != "rear":
            warnings.append(f"{{{gid}}} would need to play earlier than it can (its delay is as short as possible).")
        if g.trim_db in g.trim_range and g.trim_range[0] < g.trim_range[1]:
            top = g.trim_db == g.trim_range[1]
            if gid == "rear" or not top:
                warnings.append(f"{{{gid}}}: the best level is at the {'top' if top else 'bottom'} of the range searched.")
    balance = None
    before_db = bass_balance(playing, now)
    if before_db is not None:
        balance = {"now_db": round(before_db, 1), "target_db": bass_db, "shift_db": 0.0, "short_db": 0.0, "levels": {}}
        ids = [gid for gid in bass_ids or [] if gid in best]
        if bass_db is not None and ids:
            best, moved = shift_levels(fitted, best, ids, bass_db)
            balance.update(moved, levels={gid: best[gid].trim_db for gid in ids if not best[gid].free})
            final = metrics(fitted, best)
        balance["then_db"] = round(bass_balance(fitted, best), 1)
    grid = model.grid
    alone = {anchor: now[anchor]}
    bins, smooth = grid._smoothing(16.0, 150.0, per_octave=24)
    lines = {
        "freqs_hz": [round(float(16.0 * 2 ** (i / 24)), 1) for i in range(smooth.shape[0])],
        "anchor": _curve(grid, model.sides(alone), bins, smooth),
        "now": _curve(grid, playing.sides(now), bins, smooth),
        "predicted": _curve(grid, fitted.sides(best), bins, smooth),
    }
    lost = before["level_db"] - final["level_db"]
    if lost > LOSS_FREE_DB:
        warnings.append(f"The bass gets {lost:.0f} dB quieter on average. Look at the graph: if whole parts go down and not only peaks, choose fewer subwoofers or leave out the EQ cuts.")
    return {
        "settings": {gid: {**_view(g), "delay_range_ms": delay_range(fitted, best, gid)} for gid, g in best.items() if g.free},
        "cuts": [] if keep_cuts else after_cuts,
        "metrics": {
            "anchor": _rounded(metrics(model, alone)),
            "now": _rounded(before),
            "timing": _rounded(metrics(model.with_cuts([]), best)),
            "predicted": _rounded(final),
        },
        "seats": {p: {"now": seat_view(m.with_cuts(in_use), now), "then": seat_view(m.with_cuts(after_cuts), best)} for p, m in (seats or {}).items()},
        "alternative_rear": alternative,
        "curves": lines,
        "warnings": warnings,
        "bass_vs_mains": balance,
        "pairs": pair_advice(fitted, best) if pairs else [],
        "band_hz": list(BAND_HZ),
    }


def _view(g: Group) -> dict[str, Any]:
    return {"left_ms": g.left_ms, "right_ms": g.right_ms, "trim_db": g.trim_db, "inverted": g.inverted}


def _rounded(m: dict[str, float]) -> dict[str, float]:
    return {k: round(v, 2) for k, v in m.items()}


def predict(model: Model, groups: dict[str, Group], cuts: list[dict], side: str, position: int = 0) -> np.ndarray:
    """The expected spectrum at one seat for a left or right sound."""
    return model.sides(groups)[model.sounds * position + (side == "right")] * cut_response(model.grid.f, cuts)


def check(grid: _Grid, expected: np.ndarray, measured: Impulse, band: tuple[float, float] = BAND_HZ) -> dict[str, Any]:
    """Does a sweep of all subs together match what was worked out? In dB, over ``band``."""
    got = grid.spectrum(measured)
    bins, smooth = grid._smoothing(*band, per_octave=12)
    a, b = np.array(_curve(grid, [expected], bins, smooth)), np.array(_curve(grid, [got], bins, smooth))
    diff = float(np.sqrt(np.mean((a - b) ** 2)))
    return {"difference_db": round(diff, 2), "matches": diff <= 2.0, "unevenness": round(grid.unevenness(got), 2), "expected_unevenness": round(grid.unevenness(expected), 2)}


# ------------------------------------------------------------------ joining with REW sweeps


def bridge(ours: Impulse, rew: Impulse, band: tuple[float, float] = (30.0, 90.0)) -> dict[str, float]:
    """The same sub measured by Hydra and by REW: how REW's time and level relate to Hydra's."""
    from app.measure.sweep import spectrum

    f, a = spectrum(ours)
    f2, b = spectrum(rew)
    b = np.interp(f, f2, b.real) + 1j * np.interp(f, f2, b.imag)
    use = (f >= band[0]) & (f <= band[1])
    f, a, b = f[use], a[use], b[use]
    level = 10 * math.log10(float(np.sum(np.abs(b) ** 2) / np.sum(np.abs(a) ** 2)))
    taus = np.arange(-250.0, 250.0, 0.05)
    cross = b * np.conj(a)
    fits = np.real(np.exp(2j * np.pi * np.outer(taus / 1000, f)) @ cross) / np.sum(np.abs(cross))
    i = int(np.argmax(np.abs(fits)))
    return {"level_db": round(level, 3), "delay_ms": round(float(taus[i]), 2), "inverted": bool(fits[i] < 0), "match": round(float(abs(fits[i])), 3)}


def timing_error_ms(ours: Impulse, moved: Impulse, top_hz: float) -> float:
    """After joining: how far the two still differ in time, in the half-octave where it differs most.

    One delay fitted over the deep bass can look right and still be off higher up, where the same
    error turns the phase much further. Only parts where the sub is really heard are used.
    """
    from app.measure.sweep import spectrum

    f, a = spectrum(ours)
    f2, b = spectrum(moved)
    b = np.interp(f, f2, b.real) + 1j * np.interp(f, f2, b.imag)
    loud = 10 * np.log10(np.mean(np.abs(a[(f >= 30) & (f <= 90)]) ** 2)) - 15
    worst, low = 0.0, 40.0
    while low * 2**0.5 <= top_hz * 1.001:
        use = (f >= low) & (f < low * 2**0.5)
        if 10 * np.log10(np.mean(np.abs(a[use]) ** 2) + 1e-30) >= loud:
            turn = float(np.angle(np.sum(b[use] * np.conj(a[use]))))
            ms = -turn / (2 * math.pi * low * 2**0.25) * 1000
            worst = ms if abs(ms) > abs(worst) else worst
        low *= 2**0.5
    return round(worst, 2)


def through_bridge(rew: Impulse, b: dict[str, float]) -> Impulse:
    """A REW sweep moved to Hydra's time and level."""
    sign = -1.0 if b["inverted"] else 1.0
    return Impulse(rew.data * sign * 10 ** (-b["level_db"] / 20), rew.fs, rew.t0 - b["delay_ms"] / 1000)


def resample(ir: Impulse, fs: float, t0: float, length: int) -> Impulse:
    """An impulse response at another rate and start time, bass only (nothing above 0.45 of the new rate)."""
    n = 1 << math.ceil(math.log2(max(len(ir.data), length * ir.fs / fs) * 1.5))
    f = np.fft.rfftfreq(n, 1 / ir.fs)
    top = 0.45 * fs
    keep = f <= top
    h = np.fft.rfft(ir.data, n)[keep] * np.exp(-2j * np.pi * f[keep] * ir.t0)
    m = 1 << math.ceil(math.log2(length * 1.5))
    g = np.fft.rfftfreq(m, 1 / fs)
    # Interpolate around the pulse, not around time zero, or fast phase turns would be lost.
    peak = ir.t0 + int(np.argmax(np.abs(ir.data))) / ir.fs
    h = h * np.exp(2j * np.pi * f[keep] * peak)
    out = np.interp(g, f[keep], h.real, right=0) + 1j * np.interp(g, f[keep], h.imag, right=0)
    out *= np.clip((top - g) / (0.1 * top), 0, 1) * np.exp(-2j * np.pi * g * (peak - t0))
    return Impulse(np.fft.irfft(out, m)[:length], fs, t0)
