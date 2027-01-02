"""The 16i16 test with known numbers (scripts/adat_loopback_test.py), with a simulated 16i16: what is played comes
back inside the unit, and 49 frames later over the optical link."""

from __future__ import annotations

import threading

import numpy as np
import pytest
from app.system.confidence import _adat_script

A = _adat_script()
NUMBERS = A.make_numbers()
LAG = 49


class Unit:
    """Stands in for ``Sound``. ``out`` and ``back`` change what is played and what is recorded: {block: function}."""

    def __init__(self, out=None, back=None, optical=True, inside=True, deaf=False, dies_at=None) -> None:
        self.out, self.back, self.optical, self.inside, self.deaf, self.dies_at = out or {}, back or {}, optical, inside, deaf, dies_at
        self.plant = threading.Event()
        self.n = self.at = 0
        self.tail = np.zeros((LAG, A.CH), np.int32)

    def open(self) -> None: ...
    def close(self) -> None: ...

    def running_at(self) -> str:
        return "simulated"

    def read(self) -> np.ndarray:
        self.n += 1
        if self.n == self.dies_at:
            raise A.StreamError("recording: Input/output error")
        played = np.zeros((A.BLOCK, A.CH), np.int32)
        played[:, A.ADAT] = NUMBERS[self.at : self.at + A.BLOCK] << 8
        self.at = (self.at + A.BLOCK) % A.LENGTH
        if self.plant.is_set():
            self.plant.clear()
            if not self.deaf:
                played = A.with_a_fault(played)
        if self.n in self.out:
            self.out[self.n](played)
        late = np.concatenate([self.tail, played])
        self.tail = played[-LAG:]
        got = np.zeros_like(played)
        if self.inside:
            got[:, A.INSIDE] = played[:, 10:12]
        if self.optical:
            got[:, A.ADAT] = late[: A.BLOCK][:, A.ADAT]
        if self.n in self.back:
            self.back[self.n](got)
        return got


def silence(first: int, count: int, channels=slice(None)):
    def change(block: np.ndarray) -> None:
        block[first : first + count, channels] = 0

    return change


def go(unit: Unit, blocks: int = 200, prove: bool = False, **judge):
    lines: list[str] = []
    j = A.Judge(NUMBERS, lines.append, **judge)
    time = iter(range(10**9))
    why = A.run(lambda: unit, j, blocks, lines.append, threading.Event(), clock=lambda: next(time) / 2, wait=lambda _s: None, prove=prove)
    return j, lines, why


def test_a_clean_run_passes() -> None:
    j, _lines, why = go(Unit())
    assert why == ("", "") and A.grade(j) == "pass" and "without a single wrong sample" in A.verdict(j)


@pytest.mark.parametrize("edge", [1000, A.BLOCK - 20])  # the second one comes back in the next block over the optical link
def test_an_error_while_playing_is_told_from_one_while_recording(edge) -> None:
    j, lines, _ = go(Unit(out={60: silence(edge, 5)}))
    e = j.details[0]
    assert (j.pi_events, e["samples"], e["zero"], j.cable["events"]) == (1, 10, True, 0)
    assert "playing" in e["side"] and round(e["ms"], 2) == 0.05
    assert any("5 frames, 0.05 ms" in t and "silence" in t for t in lines)
    j, _lines, _ = go(Unit(back={60: silence(edge, 5)}))
    assert j.pi_events == 1 and "recording" in j.details[0]["side"] and j.cable["events"] == 0
    j, _lines, _ = go(Unit(back={60: silence(edge, 5, A.INSIDE)}))
    assert "only on the way inside" in j.details[0]["side"]


def test_an_error_over_the_edge_of_a_block_counts_once() -> None:
    j, _lines, _ = go(Unit(back={60: silence(A.BLOCK - 3, 3), 61: silence(0, 4)}))
    assert j.pi_events == 1 and j.pi["samples"] == 14 and j.details[0]["last"] - j.details[0]["first"] == 6


def test_how_bad_it_is() -> None:
    short, long = silence(100, 5), silence(100, 200)
    assert A.grade(go(Unit(back={60: short}))[0]) == "warn"
    assert A.grade(go(Unit(back={60: long}))[0]) == "fail"  # 2 ms
    assert A.grade(go(Unit(back={60: short, 90: short}))[0]) == "fail"  # two in less than an hour
    j = go(Unit(back={60: silence(100, 5, A.ADAT)}))[0]
    assert A.grade(j) == "fail" and j.pi_events == 0 and "on the optical link" in A.verdict(j)
    j, lines, _ = go(Unit(dies_at=60))
    assert A.grade(j) == "fail" and j.pi["restarts"] == 1 and any("starting it again" in t for t in lines)


def test_without_the_optical_link() -> None:
    j, lines, why = go(Unit(optical=False))
    assert why[0] == "optical" and not j.blocks
    j, lines, why = go(Unit(optical=False, back={60: silence(100, 5)}), optical=False)
    assert why == ("", "") and A.grade(j) == "warn" and "optical link not tested" in j.totals()
    assert j.details[0]["side"] == "" and "optical" not in A.verdict(j).lower() and not any("CABLE" in t for t in lines)
    assert go(Unit(inside=False), optical=False)[2][0] == "inside"


@pytest.mark.parametrize("optical", [True, False])
def test_the_test_proves_that_it_can_fail(optical) -> None:
    j, lines, why = go(Unit(optical=optical), prove=True, optical=optical)
    assert why == ("", "") and any("sent on purpose, and it was found" in t for t in lines)
    assert A.grade(j) == "pass" and j.pi_events == 0  # the planned one does not count
    j, _lines, why = go(Unit(optical=optical, deaf=True), prove=True, optical=optical)
    assert why[0] == "proof" and "cannot be trusted" in why[1] and not j.blocks


def test_the_usb_test_sends_nothing_to_another_unit() -> None:
    items = ["Off", "PCM 1", "PCM 11", "PCM 12", "ADAT 1", "Analogue 1", "Internal", "ADAT"]
    now = {n: {"value": "PCM 11", "items": items} for n in ("Analogue 1 Playback Enum", "S/PDIF 1 Playback Enum", *(f"ADAT {i} Playback Enum" for i in range(1, 9)))}
    now["Main Group Output 1 Source Playback Enum"] = {"value": "PCM 11", "items": items[1:]}
    now |= {f"PCM {i} Capture Enum": {"value": "Analogue 1", "items": items} for i in range(1, 15)}
    now["Clock Source Clock Source"] = {"value": "ADAT", "items": items}
    plan = A.Settings.plan(now, inside_only=True)
    assert all(plan[n] == "Off" for n in now if n.endswith("Playback Enum") and "Group" not in n)
    assert plan["Main Group Output 1 Source Playback Enum"] == "PCM 1"  # silent: the numbers are on 11 to 14
    assert plan["Clock Source Clock Source"] == "Internal" and plan["PCM 9 Capture Enum"] == "PCM 11"
    assert "PCM 11 Capture Enum" not in plan


def test_what_the_kernel_said_at_that_moment() -> None:
    text = "[   10.000000] usb 1-1: old\n[  100.500000] usb 3-1: reset high-speed USB device\nno time\n"
    assert A.kernel_said(99.0, text) == "kernel: usb 3-1: reset high-speed USB device"
    assert A.kernel_said(200.0, text) == "no message from the kernel"
