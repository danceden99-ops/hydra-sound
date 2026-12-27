"""One set of sweeps for every kind of tuning: open low-pass, 300 Hz, older sweeps, and the join with REW."""

from __future__ import annotations

import asyncio

import measure_sim as sim
import numpy as np
import pytest
from app.audio.dba_optimizer import Impulse
from app.config import CrossoverFilter
from app.measure import optimizer as opt
from app.measure import session as sessions
from app.measure import sweep as sw
from test_measure_session import _measured, _started, needs_camilla, world

__all__ = ["world"]


def _opened(s: sessions.Session) -> sessions.Session:
    """As new sweeps are: made with the low-pass open, and noted so."""
    wide = {"bus2": sessions.plans.WIDE_LOW_PASS, "bus4": sessions.plans.WIDE_LOW_PASS, "rear": CrossoverFilter(enabled=True, order=4, freq=200.0)}
    s.meta["settings_at"] = {p: {**s._measured_at(p), "low_pass": {k: v.model_dump() for k, v in wide.items()}, "top_hz": 300.0} for p in s.sweeps}
    s.meta["sound_id"] = s._sound_id(s.cfg)
    return s


def _set(world, change) -> None:
    cfg = world.state.config_store.get()
    change(cfg)
    world.state.config_store.save(cfg)


def test_another_crossover_needs_no_new_sweeps(world) -> None:
    s = _opened(_measured(world))
    before = s._as_played("bus4_left", "seat")
    _set(world, lambda c: setattr(c.outputs[3].xo_lowpass, "freq", 80.0))
    assert not s.view()["stale"]
    f, a = sw.spectrum(before)
    _f, b = sw.spectrum(s._as_played("bus4_left", "seat"))
    use = (f > 20) & (f < 140)
    want = opt.crossover_response(f, "Butterworth", 4, 80.0) / opt.crossover_response(f, "Butterworth", 4, 65.0)
    assert np.abs(b[use] / a[use] - want[use]).max() < 0.05 * np.abs(want[use]).max()
    _set(world, lambda c: setattr(c.outputs[3].speaker_eq.bands[0], "gain", 4.0))  # this one does change what was measured
    assert s.view()["stale"]


@pytest.mark.asyncio
async def test_a_result_is_for_the_crossover_it_was_found_with(world) -> None:
    s = _opened(_measured(world))
    await asyncio.to_thread(s.optimize, ["rear"], False)
    assert s.apply_problem() == ""
    _set(world, lambda c: setattr(c.dba, "lowpass_hz", 60.0))
    assert "changed after this result" in s.apply_problem()


def test_older_sweeps_go_on_counting(world) -> None:
    """Made through the crossover, up to 200 Hz. The first new sweep writes down which crossover that was."""
    s = _measured(world)
    old = s._as_played("bus4_left", "seat")
    assert not s._open() and s.top_hz("seat") == 200.0
    s._note_low_pass(s.cfg)
    assert s._open() and not s.view()["stale"] and s.top_hz("seat") == 200.0
    assert np.array_equal(s._as_played("bus4_left", "seat").data, old.data)
    assert "older version" in s._mimo_place(s.cfg, "seat")
    # Changed settings: they do not fit any more, and must not be taken for ones that do.
    s = _measured(world)
    _set(world, lambda c: setattr(c.outputs[3].xo_lowpass, "freq", 90.0))
    s._note_low_pass(s.cfg)
    assert not s._open() and s.view()["stale"]


@needs_camilla
@pytest.mark.asyncio
async def test_a_sweep_is_open_and_the_rear_gets_its_low_pass_back(world) -> None:
    s = await _started(world)
    assert world.room.rear["lowpass_hz"] == 200.0 and s.rig.config["filters"]["bus4_xo_lp"]["parameters"]["freq"] == 600.0
    assert "bus4_spk_low_cut" in s.rig.config["filters"]  # protection stays
    s.sweep("front")
    await world.done()
    assert s.stage == "ready", s.error
    assert s.top_hz("front") == 300.0 and s._open()
    f, h = sw.spectrum(s.sweeps["front"]["bus4_left"])
    assert abs(h[np.argmin(abs(f - 250))]) > 0.3 * abs(h[np.argmin(abs(f - 90))])  # heard far above its 65 Hz crossover
    saved = world.state.config_store.get().dba.lowpass_hz
    await s.end()
    assert world.room.rear["lowpass_hz"] == saved != 200.0


@pytest.mark.asyncio
async def test_the_join_with_rew_looks_at_timing_too(world, monkeypatch) -> None:
    s = _opened(_measured(world))
    ours = {t: s._as_played(t, "seat") for t in ("bus2_left", "bus2_right")}
    late = {"sub": 0.0, "sub2": 0.0}
    bend = {"on": 0.0}

    def rew(ir: Impulse, extra_ms: float = 0.0) -> Impulse:
        n = 1 << 17
        f = np.fft.rfftfreq(n, 1 / ir.fs)
        h = np.fft.rfft(ir.data, n) * np.exp(-2j * np.pi * f * bend["on"] / 1000 * np.clip((f - 70) / 30, 0, 1))
        return Impulse(np.fft.irfft(h, n)[: len(ir.data)] * 0.3, ir.fs, ir.t0 + 0.0123 + extra_ms / 1000)

    async def fetch(_url, wanted):
        rows = {"left": ours["bus2_left"], "right": ours["bus2_right"], "sub": ours["bus2_left"], "sub2": ours["bus2_right"]}
        return {k: rew(rows[k], late.get(k, 0.0)) for k in wanted}, []

    async def no_check(*_a):
        return None

    monkeypatch.setattr(s, "_from_rew", fetch)
    monkeypatch.setattr(s, "_check_range", no_check)

    async def join(second: bool = True) -> dict:
        return await s.add_mains("x", "a", "b", "c", "bus2_left", "seat", *(("d", "bus2_right") if second else ()))

    out = await join()
    assert out["warnings"] == [] and abs(out["bridge"]["timing_ms"]) < 0.05 and abs(out["bridge"]["second_ms"]) <= 0.05
    assert s._mimo_place(s.cfg, "seat") == ""

    late["sub2"] = 0.3
    out = await join()
    assert "differs by 0.3" in out["warnings"][0] and "timing" in s._mimo_place(s.cfg, "seat")
    late["sub2"] = 3.0
    with pytest.raises(sessions.Refused, match="do not give the same timing"):
        await join()
    late["sub2"] = 0.0

    bend["on"] = 0.5  # right in the deep bass, wrong above it: loudness alone would never show it
    out = await join(second=False)
    assert "not for MIMO-EQ" in out["warnings"][0] and "timing" in s._mimo_place(s.cfg, "seat")
    bend["on"] = 2.5
    with pytest.raises(sessions.Refused, match="timing of REW"):
        await join(second=False)
    with pytest.raises(sessions.Refused, match="another one"):
        await s.add_mains("x", "a", "b", "c", "bus2_left", "seat", "d", "bus2_left")


def test_mimo_says_what_is_missing(world) -> None:
    s = _measured(world)
    assert "measured with an older version" in s.view()["mimo"]["problem"]
    _opened(s)
    assert "REW sweeps of your main speakers" in s.view()["mimo"]["problem"]
    with pytest.raises(sessions.Refused, match="REW sweeps"):
        s.mimo_find(["bus2"])
    s.mains["seat"] = {"left": s.sweeps["seat"]["bus2_left"], "right": s.sweeps["seat"]["bus2_right"]}
    s.meta["mains_at"] = {"seat": {**s._mains_now(s.cfg), "timing_ok": True}}
    assert s.view()["mimo"]["problem"] == ""
    _set(world, lambda c: (setattr(c.profiles, "enabled", True), setattr(c.profiles, "active_id", "home_theater")))
    assert "streamed music" in s.view()["mimo"]["problem"]


def test_the_simulated_rear_box_has_a_low_pass() -> None:
    room = sim.planned_room()
    f = np.fft.rfftfreq(len(room.rear_ir), 1 / sim.RATE)
    k = int(np.argmin(abs(f - 150)))
    room.rear["lowpass_hz"] = 200.0
    wide = abs(np.fft.rfft(room.rear_now())[k])
    room.rear["lowpass_hz"] = 50.0
    assert abs(np.fft.rfft(room.rear_now())[k]) < 0.1 * wide
