"""The clocks after the Master restarts. A Raspberry Pi starts with an old time and NTP corrects it by a jump.

Seen on 2026-12-29: the rear box was set back 51 minutes, its receiver stopped looking at its DAC (all its timers
were in the future), the Master's network clock crawled after the jump at 6.4 %, and the rear sub was silent.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from collections import deque
from itertools import pairwise
from types import SimpleNamespace

import fake_camilla
import pytest
from app.network import dba_discovery, ptp
from app.renderers import aes67_tx, rear_engine, rear_receiver
from app.renderers.rear_engine import Engine, EngineConfig
from app.system import dba_diag
from app.system.health import evaluate_health
from test_rear_engine import (
    ATTEMPTS,
    MACHINE_STALL_S,
    RATE,
    _played_wrong,
    _ramp,
    _StallWatch,
)

EPOCH = 1_800_000_000.0
LEAD = 0.080  # the rear gets the audio this long before the front DAC plays it


@pytest.mark.parametrize("role", ["master", "slave_dba"])
def test_the_network_clock_follows_a_jump_of_the_system_clock(role) -> None:
    cmd = ptp.phc2sys_command("phc2sys", role, "eth0")
    assert float(cmd[cmd.index("-S") + 1]) == 0.1
    assert cmd[cmd.index("-O") + 1] == ("37" if role == "master" else "-37")


class _Inbox:
    """A socket that hands out what was put into it."""

    def __init__(self) -> None:
        self.waiting: deque[bytes] = deque()

    def recvfrom(self, _n: int):
        if not self.waiting:
            raise BlockingIOError
        return self.waiting.popleft(), ("10.0.0.1", 5004)


def _run(folder, patch, streams, steps, seconds):
    """The receiver in real time, with real packets and reports, against the fake CamillaDSP and DAC.

    ``streams``: (from, to) in seconds. ``steps``: (when, which clock, by how much). Returns events and per stream the
    (when, error in ms) of every block that was played."""
    state, config = str(folder / "dac"), folder / "c.yml"
    config.write_text(f"devices:\n  samplerate: {RATE}\n  chunksize: 1024\n  target_level: 1024\n")
    patch.setattr(rear_engine, "read_dac_status", lambda _dev: fake_camilla.status(state))
    zero, events = time.monotonic(), []

    def clock_ns(which: str) -> int:
        t = time.monotonic()
        return int((EPOCH + t + sum(by for at, who, by in steps if who == which and t - zero >= at)) * 1e9)

    command = [sys.executable, fake_camilla.__file__, state, str(config)]
    e = Engine(
        EngineConfig(group="", port=1, rate=RATE, bits=24, channels=2, device="hw:9", camilla=command, chunk=1024),
        emit=lambda **ev: events.append({"at": time.monotonic() - zero, **ev}),
        clock_ns=lambda: clock_ns("rear"),
        steady_ns=time.monotonic_ns,
    )
    e.parent = os.getppid()
    e.next_adapt = e.next_report = e.next_level = e.stream_t0 = 0.0
    rtp, rtcp = _Inbox(), _Inbox()
    todo, now_on, seq, starts = list(streams), None, 0, []

    def master() -> None:  # what the Master's sender does (aes67_tx: the stamps follow the DAC, the reports the clock)
        nonlocal now_on, seq
        t = time.monotonic() - zero
        if now_on is None and todo and t >= todo[0][0]:
            starts.append(t)
            now_on = {"from": t, "to": todo.pop(0)[1], "base": clock_ns("master") * RATE // 10**9, "sent": 0, "said": 0.0}
        if now_on is None:
            return
        s = now_on
        while s["sent"] + 960 <= (t - s["from"]) * RATE:
            head = bytes([0x80, 98]) + seq.to_bytes(2, "big") + ((s["base"] + s["sent"]) & 0xFFFFFFFF).to_bytes(4, "big") + bytes(4)
            rtp.waiting.append(head + _ramp(s["sent"], 960))
            s["sent"], seq = s["sent"] + 960, (seq + 1) & 0xFFFF
        played = int((t - s["from"] - LEAD) * RATE)
        if played > 0 and t >= s["said"]:
            s["said"] = t + 0.05
            at = clock_ns("master") + int((s["from"] + LEAD + played / RATE - (time.monotonic() - zero)) * 1e9)
            rtcp.waiting.append(aes67_tx.build_sender_report(1, s["base"] + played, at, 0, 0))
        if t >= s["to"]:
            now_on = None

    real = rear_engine.select.select

    def select(r, w, x, t):
        if not r:
            return real(r, w, x, t)
        time.sleep(min(t, 0.004))
        master()
        return [1] if rtp.waiting or rtcp.waiting else [], [], []

    patch.setattr(rear_engine.select, "select", select)
    timer = threading.Timer(seconds, lambda: setattr(e, "stop", True))
    timer.start()
    why = e._run_dsp([rtp, rtcp])
    timer.cancel()
    e._kill_dsp()
    out = []
    for (_at, end), start, after in zip(streams, starts, [*starts[1:], 1e9], strict=True):
        blocks = [b for b in _played_wrong(state + ".log", zero + start, LEAD) if 0 <= b[0] < min(end, after) - start]
        out.append(blocks)
    return why, events, out


def _tries(tmp_path, check) -> None:
    """In real time, so a loaded machine can spoil a run: try again, and skip only if the machine itself stood still."""
    stalled = []
    for attempt in range(ATTEMPTS):
        folder = tmp_path / str(attempt)
        folder.mkdir()
        with pytest.MonkeyPatch.context() as patch, _StallWatch() as watch:
            try:
                return check(folder, patch)
            except AssertionError as failed:
                error = failed
        stalled.append(watch.worst)
    if min(stalled) > MACHINE_STALL_S:
        pytest.skip(f"this machine stood still for up to {max(stalled) * 1000:.0f} ms during every try")
    raise error


def _in_place(blocks, since: float, until: float = 1e9) -> None:
    part = [(t, off) for t, off in blocks if since < t < until]
    bad = [(round(t, 3), round(off, 2)) for t, off in part if abs(off) > 0.5]
    assert part and not bad, (len(part), bad[:10])


@pytest.mark.parametrize("by", [3027.8, -3069.0, 2.0, -0.4])
def test_music_goes_on_when_both_clocks_are_set_while_it_plays(tmp_path, by) -> None:
    """The Master's clock jumps; PTP sets the rear's 2.5 s later. Nothing of it may be heard."""

    def check(folder, patch) -> None:
        why, events, (blocks,) = _run(folder, patch, [(0.8, 99)], [(4.0, "master", by), (6.5, "rear", by)], 9.5)
        assert why == ""
        assert not [e for e in events if e["ev"] in ("xrun", "dsp_stopped", "stall")], events
        _in_place(blocks, 1.5)
        assert len(blocks) > 6 * RATE / 1024  # no silence either
        gaps = [round(b[0] - a[0], 3) for a, b in pairwise(blocks) if a[0] > 1.5 and b[0] - a[0] > 0.02]
        assert not gaps, gaps
        assert [e["by_s"] for e in events if e["ev"] == "clock_set"] == [pytest.approx(by, abs=0.01)]

    _tries(tmp_path, check)


@pytest.mark.parametrize("by", [-3069.0, 3027.8, 90000.0])
def test_music_after_the_master_came_back_with_an_old_time(tmp_path, by) -> None:
    """What happened: music, the Master restarts, the rear is set back, music again."""

    def check(folder, patch) -> None:
        why, _events, (_first, second) = _run(
            folder, patch, [(0.8, 2.0), (4.0, 99)], [(3.0, "master", by), (3.2, "rear", by)], 8.0
        )
        assert why == ""
        _in_place(second, 1.0)
        assert len(second) > 2.5 * RATE / 1024

    _tries(tmp_path, check)


def test_refused_reports_are_a_warning_with_the_seconds(tmp_path, caplog) -> None:
    """The fault as the rear saw it: the clocks stay apart."""

    def check(folder, patch) -> None:
        _why, events, _blocks = _run(folder, patch, [(0.8, 99)], [(0.0, "master", 3027.8)], 8.0)
        off = [e for e in events if e["ev"] == "clock_off"]
        assert len(off) == 1 and off[0]["by_s"] == pytest.approx(3027.8, abs=0.1) and off[0]["by_last"] is False
        timing = [e for e in events if e["ev"] == "timing"]
        assert timing and timing[-1]["clock_off_s"] == pytest.approx(3027.8, abs=0.1) and not timing[-1]["locked"]

        rec = rear_receiver.RearReceiver.__new__(rear_receiver.RearReceiver)
        rec.name = "rear"
        rec.timing, rec.sub, rec._last_timing_log = {}, False, 0.0
        rec.cfg = SimpleNamespace(dba=SimpleNamespace(rear_delay_ms=13.28))
        rec.read_clock = lambda: {"port_state": "SLAVE", "offset_ns": 20900.0}
        caplog.clear()
        with caplog.at_level(logging.INFO):
            rec._handle(off[0])
            rec._handle(timing[-1])
        said = [(r.levelno, r.getMessage()) for r in caplog.records]
        assert all(level == logging.WARNING for level, _ in said), said
        assert "3027.8 s behind the Master's" in said[0][1] and "SILENT" in said[0][1]
        assert "refused, because the two clocks are 3027.8 s apart" in said[1][1] and "sends no DAC timing" not in said[1][1]

    _tries(tmp_path, check)


def test_the_timing_line_says_which_of_the_three_it_is() -> None:
    assert rear_receiver._lock_text({"locked": True}) == "locked to the front DAC"
    assert "sends no DAC timing" in rear_receiver._lock_text({"locked": False, "reports": 0, "clock_off_s": None})
    assert "still learning" in rear_receiver._lock_text({"locked": False, "reports": 2, "clock_off_s": None})


def test_a_long_wait_between_two_readings_is_not_a_clock_that_was_set() -> None:
    said, t = [], [0]
    late = [0]

    def steady() -> int:
        t[0] += 1000
        value = t[0]
        t[0] += late[0]  # this box did something else for that long, right after the reading
        return value

    cfg = EngineConfig("239.1.1.1", 5004, RATE, 24, 2, "x", ["c"], 1024)
    eng = Engine(cfg, emit=lambda **ev: said.append(ev), clock_ns=lambda: 10**18 + t[0], steady_ns=steady)
    late[0] = 300_000_000
    eng.now()
    late[0] = 0
    eng.now()
    assert not said


def _answers(monkeypatch, *values) -> dba_discovery.SlaveHealthMonitor:
    queue = list(values)
    monkeypatch.setattr(dba_discovery, "measure_peer_clock", lambda _ip: queue.pop(0))
    return dba_discovery.SlaveHealthMonitor(None)


def test_the_master_shows_a_rear_clock_that_stays_wrong(monkeypatch, caplog) -> None:
    mon = _answers(monkeypatch, (0.002, 0.009), (-3027.8, 0.01), (-3027.7, 0.01), (-3027.6, 0.01), (-1500.0, 2.0), (0.001, 0.01))
    seen = []
    with caplog.at_level(logging.INFO):
        for _ in range(6):
            mon._check_clock("10.0.0.2")
            seen.append(mon.get_status()["clock_off_s"])
    assert seen == [None, None, -3027.7, -3027.6, -3027.6, None]  # one bad reading says nothing; a slow answer neither
    assert [r.levelno for r in caplog.records] == [logging.WARNING, logging.INFO]
    health = evaluate_health({}, {}, rear_clock_off_s=-3027.7)
    assert health["level"] == "red" and "3028 s behind" in health["issues"][0]["message"]
    assert evaluate_health({}, {}, rear_clock_off_s=None)["level"] == "green"


def test_an_unreachable_rear_is_not_called_a_wrong_clock(monkeypatch) -> None:
    def fail(_ip):
        raise OSError("no route")

    monkeypatch.setattr(dba_discovery, "measure_peer_clock", fail)
    mon = dba_discovery.SlaveHealthMonitor(None)
    mon._check_clock("10.0.0.2")
    mon._check_clock("10.0.0.2")
    assert mon.get_status()["clock_off_s"] is None


def test_peer_clock_is_measured_from_the_middle_of_the_request() -> None:
    off, trip = dba_diag.measure_peer_clock("10.0.0.2", fetch=lambda _u: f'{{"utc_epoch_s": {time.time() - 100}}}'.encode())
    assert off == pytest.approx(-100, abs=0.1) and trip < 0.5
