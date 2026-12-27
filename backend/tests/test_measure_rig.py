"""Subwoofer tuning: the test setup reaches only the subs, and stops when anything is wrong."""

from __future__ import annotations

import time

import measure_sim as sim
import numpy as np
import pytest
from app.audio import multichannel as mc
from app.config import EQBand
from app.measure import plan as plans
from app.measure import sweep as sw
from app.measure.mic import level_db
from app.measure.rig import Halted, Rig

needs_camilla = pytest.mark.skipif(sim.CAMILLA is None, reason="camilladsp is not installed")


@pytest.fixture(autouse=True)
def interface(monkeypatch):
    """The outputs are on a 16i16, and the network feed for the rear sub works."""
    from app.audio import interfaces

    monkeypatch.setattr(interfaces, "identify", lambda dev: interfaces.CATALOG[0] if dev == sim.DEV else None)
    monkeypatch.setattr(mc, "dba_tap_active", mc.dba_tap_wanted)


def test_the_plan_knows_every_speaker() -> None:
    p = plans.make(sim.settings())
    assert [t.id for t in p.targets] == ["bus2_left", "bus2_right", "bus4_left", "bus4_right", "rear"]
    assert p.anchor == "bus2" and p.ref_channel == 13 and p.aux_channel == 4
    assert set(p.protected) == {0, 1, 8, 9}
    assert p.record[:6] == ["Analogue 1", "PCM 14", "PCM 1", "PCM 2", "PCM 9", "PCM 10"] and len(p.record) == 14
    hsu = p.targets[2]
    assert hsu.left == hsu.right == pytest.approx(0.5, abs=1e-3)


def test_the_main_speakers_are_not_in_the_test_setup() -> None:
    cfg = sim.settings()
    p = plans.make(cfg)
    for as_set in (False, True):
        conf = plans.test_config(cfg, p, as_set)
        assert not {m["dest"] for m in conf["mixers"][mc.MIXER]["mapping"]} & {0, 1, 8, 9}
        assert "master_volume" not in conf["filters"] and "dsp_dither" not in conf["filters"]
        last = conf["pipeline"][-1]
        assert last["names"] == ["measure_ceiling"] and set(last["channels"]) == {2, 3, 10, 11, 14, 15}
    assert "bus2_spk_delay_r" in conf["filters"] and "bus2_spk_delay_r" not in plans.test_config(cfg, p)["filters"]


@pytest.mark.parametrize(
    ("change", "text"),
    [
        (lambda c: setattr(c.multichannel, "enabled", False), "Multichannel is off"),
        (lambda c: setattr(c.multichannel, "clock_source", "follow_active"), "96 kHz"),
        (lambda c: setattr(c.multichannel, "device_id", "hw:1,0"), "16i16"),
        (lambda c: [setattr(b, "crossover_role", "none") for b in c.outputs], "role Subwoofer"),
        (lambda c: c.renderers.usb_input.__dict__.update(enabled=True, device_id=sim.DEV, input_port="front_1_2"), "microphone goes"),
    ],
)
def test_reasons_not_to_start(change, text, monkeypatch) -> None:
    from app.audio import interfaces

    monkeypatch.setattr(interfaces, "same_card", lambda a, b: a == b)
    cfg = sim.settings()
    assert plans.problems(cfg) == []
    change(cfg)
    assert any(text in p for p in plans.problems(cfg))


@needs_camilla
def test_a_sweep_gives_the_true_response(tmp_path) -> None:
    cfg, room = sim.settings(), sim.planned_room()
    rig = Rig(plans.make(cfg), cfg, tmp_path, launch=sim.launcher(room))
    rig.open()
    try:
        rig.self_test()
        assert rig.alive
        x = sw.ess(sim.RATE, 3.0)
        irs = []
        for target in ("bus2_left", "bus2_left", "bus2_right", "rear", "rear"):
            rec, start = rig.play({target: sw.amplitude(-20)}, x)
            sent = rec[start : start + len(x), 1] / 2147483647
            irs.append(sw.response(rec[:, 0] / 2147483647, sent, start, sim.RATE, -20))
    finally:
        rig.close()
    same = sw.compare(irs[0], irs[1])
    assert abs(same["level_db"]) < 0.05 and abs(same["delay_ms"]) <= 0.02 and same["residual_db"] < -35
    # Against the simulated room itself, with the opened low-pass on top (the crossover is worked in later).
    f, h = sw.spectrum(irs[0])
    use = (f > 25) & (f < 280)
    ir = room.response(2) * room.gain
    want = np.array([np.sum(ir * np.exp(-2j * np.pi * fx * np.arange(len(ir)) / sim.RATE)) for fx in f[use]])
    s = 1j * f[use] / 600
    want = want / (s * s + np.sqrt(2) * s + 1) ** 2
    # The HSU's boost lowers every output by the same amount.
    want *= sw.amplitude(rig.config["filters"]["bus2_balance"]["parameters"]["gain"])
    ratio = h[use] / want
    assert np.abs(20 * np.log10(np.abs(ratio))).max() < 0.3
    assert np.abs(np.angle(ratio) / (2 * np.pi * f[use])).max() < 0.0002
    assert sw.compare(irs[3], irs[4])["residual_db"] < -30


@needs_camilla
@pytest.mark.parametrize(
    ("spoil", "text"),
    [
        (lambda r, _rig: setattr(r, "leak", (8, 1)), "Tweeters left"),
        (lambda r, _rig: setattr(r, "leak", (0, -5)), "Woofers left"),
        (lambda _r, rig: setattr(rig, "limit_dbfs", -60.0), "too loud"),
        (lambda r, _rig: setattr(r, "gain", 40.0), "overloaded"),
    ],
)
def test_anything_wrong_ends_the_sound(tmp_path, spoil, text) -> None:
    cfg, room = sim.settings(), sim.planned_room()
    rig = Rig(plans.make(cfg), cfg, tmp_path, launch=sim.launcher(room))
    rig.open()
    spoil(room, rig)
    with pytest.raises(Halted, match=text):
        rig.play({"bus2_left": sw.amplitude(-20)}, sw.ess(sim.RATE, 2.0))
    assert not rig.alive and rig._player.wait(2) is not None
    rig.close()


@needs_camilla
def test_the_silent_check_with_delays_and_narrow_cuts(tmp_path) -> None:
    cfg, room = sim.settings(), sim.planned_room()
    for b in cfg.outputs:
        if b.crossover_role == "subwoofer":
            b.speaker_eq.bands = [*b.speaker_eq.bands, EQBand(freq=25, gain=-9, q=8)]
            b.delay_ms = 10
    rig = Rig(plans.make(cfg), cfg, tmp_path, as_set=True, launch=sim.launcher(room))
    rig.open()
    rig.self_test()
    assert rig.alive
    # A sub that comes out on another sub's channel is found before anything is audible.
    rig.plan.targets[0], rig.plan.targets[1] = rig.plan.targets[1], rig.plan.targets[0]
    with pytest.raises(Halted, match="wrong output|no signal"):
        rig.self_test()
    rig.close()


@needs_camilla
def test_lost_samples_are_noticed(tmp_path) -> None:
    cfg, room = sim.settings(), sim.planned_room()
    rig = Rig(plans.make(cfg), cfg, tmp_path, launch=sim.launcher(room))
    rig.open()
    room.drop = 64
    with pytest.raises(ValueError, match="lost"):
        rig.play({"bus2_left": sw.amplitude(-20)}, sw.ess(sim.RATE, 2.0))
    rig.close()


@needs_camilla
def test_a_change_is_waited_for_not_guessed(tmp_path) -> None:
    """However long sound is under way: after ``settled`` only the new level is in the recording."""
    cfg, room = sim.settings(), sim.planned_room()
    rig = Rig(plans.make(cfg), cfg, tmp_path, launch=sim.launcher(room))
    rig.open()
    noise = sw.noise(sim.RATE, 1.0)
    heard = []
    for level in (-30, -50, -30, None, -30):
        rig.set_noise(None) if level is None else rig.set_noise("bus2_left", level, noise)
        rig.settled(2.5)
        heard.append(level_db(rig.recent()))
    loud, quiet, again, off, last = heard
    assert again == pytest.approx(loud, abs=0.5) == last and loud - quiet > 17 and off < quiet
    rig.play({"bus2_right": sw.amplitude(-30)}, sw.ess(sim.RATE, 1.0))  # straight after noise
    rig.close()


@needs_camilla
def test_stop_is_quick_and_noise_has_the_asked_level(tmp_path) -> None:
    cfg, room = sim.settings(), sim.planned_room()
    rig = Rig(plans.make(cfg), cfg, tmp_path, launch=sim.launcher(room))
    rig.open()
    noise = sw.noise(sim.RATE, 1.0)
    rig.set_noise("bus2_left", -40, noise)
    rig.quiet(3)
    heard = level_db(rig.recent())
    assert -72 < heard < -58  # -40 dB drive, 0.05 (-26 dB) to the microphone
    rig.set_noise("bus2_left", -34)
    rig.quiet(3)
    assert level_db(rig.recent()) - heard == pytest.approx(6, abs=0.7)
    began = time.monotonic()
    rig.kill("Stopped by you.")
    rig._player.wait(1)
    assert time.monotonic() - began < 0.2
    with pytest.raises(Halted, match="by you"):
        rig.quiet(1)
    rig.close()
