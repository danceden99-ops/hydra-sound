"""From measured starts to a delay, or to the plain statement that no delay is enough.

All offsets: positive = sound early. A delay on the sound moves every start down by that much, so a start that is
late already can only be helped by a later picture, or by a player that can send its sound earlier.

No delay can be set for a single start: the scatter between starts stays. So the whole range is judged.
"""

from __future__ import annotations

from dataclasses import dataclass, field

EARLY_MS, LATE_MS = 45.0, 125.0  # ITU-R BT.1359: what most viewers do not notice
GOAL_MS = 25.0
MOST_MS = 500  # the largest Lip Sync value of a Yamaha
CLOSE_MS = 10.0  # nearer to a limit than this is worth a remark


@dataclass
class Group:
    """Every measured start with the same player, frame rate and sound, as it would be without any delay."""

    player: str
    rate: str
    sound: str
    own_delay: bool  # the player can delay its sound or send it earlier
    starts: list[float] = field(default_factory=list)

    @property
    def average(self) -> float:
        return sum(self.starts) / len(self.starts)

    @property
    def middle(self) -> float:
        return (min(self.starts) + max(self.starts)) / 2


def verdict(starts: list[float], delay: float = 0.0) -> str:
    """good: all within the goal, ok: all within the limits, bad: not."""
    left = [s - delay for s in starts]
    if max(left) > EARLY_MS or min(left) < -LATE_MS:
        return "bad"
    return "good" if max(abs(x) for x in left) <= GOAL_MS else "ok"


def _delay_range(groups: list[Group]) -> tuple[float, float]:
    """Delays with which every start stays within the limits; the first is larger when there is none."""
    return max(0.0, max(max(g.starts) for g in groups) - EARLY_MS), min(float(MOST_MS), min(min(g.starts) for g in groups) + LATE_MS)


def best_delay(groups: list[Group]) -> int | None:
    """One value for all of them, as near to the middle as the limits allow. None: there is no such value."""
    low, high = _delay_range(groups)
    lowest, highest = -int(-low // 1), int(high // 1)
    if lowest > highest:
        return None
    middle = (max(max(g.starts) for g in groups) + min(min(g.starts) for g in groups)) / 2
    return int(min(max(round(middle), lowest), highest))


def _row(g: Group, delay: float) -> dict:
    left = [s - delay for s in g.starts]
    return {"early": round(max(left), 1), "late": round(min(left), 1), "average": round(sum(left) / len(left), 1), "verdict": verdict(g.starts, delay)}


def advise(groups: list[Group], avr_ms: float | None) -> dict:
    """``avr_ms``: what the AV receiver is set to now, None when that is not known."""
    avr_only = [g for g in groups if not g.own_delay]
    notes: list[dict] = []

    def note(kind: str, text: str) -> None:
        notes.append({"kind": kind, "text": text})

    best = best_delay(avr_only) if avr_only else None
    base = best if best is not None else (avr_ms or 0.0)
    if avr_only and best is None:
        early = max(avr_only, key=lambda g: max(g.starts))
        late = min(avr_only, key=lambda g: min(g.starts))
        if min(late.starts) + LATE_MS < 0:
            note("bad", f"{_name(late)}: the sound is already too late without any delay. Delaying the sound only makes that worse. What helps: a slower picture setting on the projector or TV, another player, or another sound format.")
        if early is late:
            note("bad", f"{_name(early)}: its starts are too far apart for any single value.")
        elif max(early.starts) - min(late.starts) > EARLY_MS + LATE_MS:
            note("bad", f"No single value fits both {_name(early)} and {_name(late)}. They are {max(early.starts) - min(late.starts):.0f} ms apart; the limits allow {EARLY_MS + LATE_MS:.0f} ms. Use one value for each sound format (table below), or play one of them on another player.")
    elif best is not None:
        low, high = _delay_range(avr_only)
        if high - low < 2 * CLOSE_MS:
            note("warn", f"Only {low:.0f} to {high:.0f} ms works, so there is little room. Measure again after you have set it.")

    rows = []
    for g in groups:
        own = None
        if g.own_delay:
            own = round(g.middle - base)
            rest = _row(g, base + own)
        else:
            rest = _row(g, base)
        single = max(0, round(g.middle))
        rows.append({
            "player": g.player, "rate": g.rate, "sound": g.sound, "own_delay": g.own_delay, "count": len(g.starts), "player_ms": own, "with_best": rest,
            "single_ms": None if g.own_delay else min(single, MOST_MS), "with_single": None if g.own_delay else _row(g, min(single, MOST_MS)),
            "without_delay": _row(g, 0.0), "now": None if avr_ms is None else _row(g, avr_ms),
        })  # fmt: skip
        if len(g.starts) < 3:
            note("warn", f"{_name(g)}: only {len(g.starts)} start{'s' if len(g.starts) > 1 else ''}. Record at least 3, because every start is a little different.")
    return {
        "avr_ms": best, "avr_now_ms": avr_ms, "used_ms": base, "rows": rows, "notes": notes,
        "limits": {"early": EARLY_MS, "late": LATE_MS, "goal": GOAL_MS},
    }  # fmt: skip


def _name(g: Group) -> str:
    return f"{g.player}, {g.sound} at {g.rate}"
