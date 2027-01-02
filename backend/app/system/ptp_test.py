"""PTP clock confidence test: is a follower or DBA slave locked to the same clock as this unit,
and how closely? It only reads ``ptp4l`` on both boxes: no audio is stopped, muted or changed.
"""

from __future__ import annotations

import asyncio
import statistics

import httpx

PEER_PATH = "/api/confidence/peer/ptp"
# Follower offset from the grandmaster in microseconds: (pass below, fail from).
# Hardware timestamping on both units, and software timestamping on either (as the DBA Wizard does).
LIMITS_US = {True: (1.0, 5.0), False: (100.0, 500.0)}
MAX_UNANSWERED = 0.05  # share of the samples that may go missing


def reading(state) -> dict:
    """This box's PTP state now. ``running`` False when ``ptp4l`` is not running."""
    manager = getattr(state, "ptp_manager", None)
    clock = manager.read_clock() if manager is not None else None
    if clock is None:
        return {"running": False}
    caps = manager.get_capabilities()
    return {
        "running": True,
        "port_state": clock.get("port_state", "UNKNOWN"),
        "offset_ns": clock.get("offset_ns"),
        "mean_path_delay_ns": clock.get("mean_path_delay_ns"),
        "grandmaster": clock.get("grandmaster", ""),
        "hardware": bool(caps.hw_ptp_ready),
    }


async def ask(client: httpx.AsyncClient, base: str) -> dict:
    """The other box's reading; ``problem`` says why there is none."""
    try:
        res = await client.get(f"{base}{PEER_PATH}")
    except httpx.HTTPError:
        return {"running": False, "problem": "does not answer"}
    if res.status_code == 404:
        return {"running": False, "problem": "needs a Hydra Sound update"}
    try:
        data = res.json()
    except ValueError:
        data = None
    if res.status_code != 200 or not isinstance(data, dict):
        return {"running": False, "problem": f"answered with an error ({res.status_code})"}
    return data


async def scan(candidates: list[dict]) -> list[dict]:
    """``candidates``: {name, ip, port}. Returns them with ``running``, ``state`` and ``note``."""
    async with httpx.AsyncClient(timeout=6.0) as client:
        answers = await asyncio.gather(*(ask(client, f"http://{c['ip']}:{c['port']}") for c in candidates))
    out = []
    for unit, got in zip(candidates, answers):
        note = got.get("problem") or ("" if got.get("running") else "PTP is not running there")
        out.append(
            {
                **unit,
                "name": str(got.get("name") or unit["name"])[:80],
                "running": bool(got.get("running")),
                "state": str(got.get("port_state") or ""),
                "note": note,
            }
        )
    return out


class Samples:
    def __init__(self) -> None:
        self.total = self.unanswered = self.unlocked = self.other_clock = 0
        self.offsets_us: list[float] = []
        self.delay_us: float | None = None
        self.hardware = True
        self.states: set[str] = set()

    def add(self, mine: dict, theirs: dict) -> None:
        self.total += 1
        if not theirs.get("running"):
            self.unanswered += 1
            return
        self.hardware = self.hardware and bool(mine.get("hardware")) and bool(theirs.get("hardware"))
        state = str(theirs.get("port_state") or "UNKNOWN")
        self.states.add(state)
        if state != "SLAVE":
            self.unlocked += 1
            return
        here, there = mine.get("grandmaster"), theirs.get("grandmaster")
        if here and there and here != there:
            self.other_clock += 1
        if theirs.get("offset_ns") is not None:
            self.offsets_us.append(abs(float(theirs["offset_ns"])) / 1000.0)
        if theirs.get("mean_path_delay_ns") is not None:
            self.delay_us = float(theirs["mean_path_delay_ns"]) / 1000.0

    def typical(self) -> float:
        """The offset 95 % of the samples are within, so that one late packet does not decide."""
        ordered = sorted(self.offsets_us)
        return ordered[max(0, -(-len(ordered) * 95 // 100) - 1)]

    def line(self) -> str:
        if not self.offsets_us:
            return f"samples {self.total}, no offset yet, unanswered {self.unanswered}, states {', '.join(sorted(self.states)) or 'none'}"
        delay = "" if self.delay_us is None else f", path delay {self.delay_us:.1f} us"
        return (
            f"samples {self.total}, offset median {statistics.median(self.offsets_us):.1f} us, "
            f"95% under {self.typical():.1f} us, worst {max(self.offsets_us):.1f} us{delay}, "
            f"not locked {self.unlocked}, unanswered {self.unanswered}, "
            f"{'hardware' if self.hardware else 'software'} timestamping"
        )

    def numbers(self) -> dict:
        return {
            "samples": self.total, "unanswered": self.unanswered, "not_locked": self.unlocked, "hardware": self.hardware,
            **({"median_us": round(statistics.median(self.offsets_us), 2), "p95_us": round(self.typical(), 2), "worst_us": round(max(self.offsets_us), 2)} if self.offsets_us else {}),
        }  # fmt: skip

    def grade(self) -> str:
        ok, text = self.verdict()
        return "fail" if not ok else "warn" if "caution" in text else "pass"

    def verdict(self) -> tuple[bool, str]:
        if not self.total or self.unanswered == self.total:
            return False, "FAIL: the other unit did not report its PTP clock."
        if self.other_clock:
            return False, "FAIL: the two units follow different PTP clocks. Check that both use the same PTP domain."
        if not self.offsets_us:
            return False, f"FAIL: the other unit never locked to a PTP clock (state {', '.join(sorted(self.states)) or 'unknown'})."
        if self.unlocked:
            return False, f"FAIL: the other unit lost its lock in {self.unlocked} of {self.total} samples."
        if self.unanswered > self.total * MAX_UNANSWERED:
            return False, f"FAIL: {self.unanswered} of {self.total} samples got no answer."
        good, bad = LIMITS_US[self.hardware]
        off = self.typical()
        if off >= bad:
            return False, f"FAIL: the clock is {off:.1f} us off (95% of samples); it should be under {good:g} us."
        if off >= good:
            return True, f"PASS with caution: locked, but {off:.1f} us off (95% of samples); under {good:g} us is normal."
        return True, f"PASS: locked to the same clock, within {off:.1f} us (95% of samples)."
