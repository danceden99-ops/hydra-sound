"""One test per finding of the v8.0.0 audit (Subwoofer Tuning)."""

from __future__ import annotations

import asyncio
import copy
import json
import time
from types import SimpleNamespace

import measure_sim as sim
import numpy as np
import pytest
from app.audio import interfaces, profiles
from app.audio import multichannel as mc
from app.config import EQBand
from app.measure import mic as mics
from app.measure import optimizer as opt
from app.measure import plan as plans
from app.measure import session as sessions
from app.measure import sweep as sw
from app.measure.rig import Halted, Rig, Watch
from app.network import dba_discovery
from app.system import confidence, safe_file
from test_measure_session import CAL, World, _found, _measured, _started, needs_camilla

HSU = {"left_ms": 4.0, "right_ms": 7.0, "trim_db": -1.0, "inverted": True}
REAR = {"left_ms": 11.0, "right_ms": 11.0, "trim_db": 2.0, "inverted": True}


@pytest.fixture
def world(tmp_path, monkeypatch) -> World:
    return World(tmp_path, monkeypatch)


def _with_profiles(world, movie_trim: float = -20.0):
    cfg = world.state.config_store.get()
    cfg.profiles.enabled = True
    cfg.outputs[3].trim_db = -9.0
    cfg.profiles.profiles = [profiles.capture(cfg, p) for p in cfg.profiles.profiles]
    cfg.profiles.profiles[1].buses["bus4"].trim_db = movie_trim
    world.state.config_store.save(cfg)


def _switch(world, profile: str) -> None:
    world.state.config_store.save(profiles.switch(world.state.config_store.get(), profile)[0])


# ---------------------------------------------------------------- 1: STOP


@needs_camilla
@pytest.mark.asyncio
@pytest.mark.parametrize("job", ["check", "sweep"])
@pytest.mark.parametrize("delay", [0.0, 0.03, 0.12])
async def test_stop_while_the_setup_is_opened_again(world, monkeypatch, job, delay) -> None:
    s = _measured(world)
    s.meta["level_db"] = {t["id"]: -30.0 for t in s.meta["targets"]}
    await _started(world)
    opened = []
    close, start = Rig.close, Rig._start
    monkeypatch.setattr(Rig, "close", lambda self: (close(self), time.sleep(0.08))[0])  # a USB device takes its time
    monkeypatch.setattr(Rig, "_start", lambda self, path: (opened.append(self), start(self, path))[1])
    s._rig_changed = True
    s.check() if job == "check" else s.sweep("seat")
    await asyncio.sleep(delay)
    began = time.monotonic()
    await s.stop()
    assert time.monotonic() - began < 2 and s.stage == "stopped" and s.rig is None and s._rigs == []
    await asyncio.sleep(0.3)
    # A STOP that came before the programs were started leaves nothing to look at: none may be running.
    assert not s._busy() and all(r._player is None or r._player.poll() is not None for r in opened)
    await s.end()
    assert s.stage == "idle" and world.controls == world.before


# ---------------------------------------------------------------- 2: a wrong idea of the loudness


def test_a_calibration_file_with_a_wrong_sensitivity_is_refused(world) -> None:
    for bad in ("40.4", "0", "-90"):
        with pytest.raises(ValueError, match="sensitivity"):
            world.s.set_calibration(CAL.replace("-40.4", bad))
    with pytest.raises(ValueError, match="12 dB"):
        mics.Calibration(CAL.replace("25\t0.5", "25\t25"))
    assert world.s.cal.sensitivity == -40.4


@needs_camilla
@pytest.mark.asyncio
async def test_a_meter_value_is_checked_without_a_file_too(world) -> None:
    s = await _started(world)
    s.set_calibration("")
    s.set_noise("bus2_left")
    await asyncio.to_thread(s.rig.quiet, 2.0)
    heard = s.view()["meter"]["spl_c"]
    assert s.set_meter(heard + 12)["ok"] is False
    with pytest.raises(sessions.Refused, match="cannot be right"):
        s.set_meter(heard + 25, sure=True)
    await s.stop()
    await s.end()


@needs_camilla
@pytest.mark.asyncio
@pytest.mark.parametrize("control", [(mics.GAIN, "25"), (mics.PHANTOM, "off")])
async def test_a_changed_gain_ends_the_noise_too(world, control) -> None:
    s = await _started(world)
    s.set_noise("bus2_left")
    await asyncio.sleep(0.3)
    world.controls[control[0]] = control[1]
    for _ in range(50):
        s.view()
        await asyncio.sleep(0.1)
        if s.stage == "stopped":
            break
    assert s.stage == "stopped" and "changed at the 16i16" in s.error
    await s.end()


@needs_camilla
@pytest.mark.asyncio
async def test_a_room_that_is_too_quiet_to_be_true(world) -> None:
    s = await _started(world)
    s.settings["meter_delta_db"] = -25.0
    s.sweep("seat")
    await world.done()
    assert s.stage == "stopped" and "less than any room" in s.error
    await s.end()


# ---------------------------------------------------------------- 3: a frozen recording


@needs_camilla
@pytest.mark.asyncio
async def test_a_frozen_recording_ends_the_sound(world) -> None:
    s = await _started(world)
    s.set_noise("bus2_left")
    await asyncio.sleep(0.5)
    rig, began = s.rig, time.monotonic()
    world.room.freeze = True
    while rig.alive and time.monotonic() - began < 5:
        await asyncio.sleep(0.02)
    assert time.monotonic() - began < 2 and "froze" in rig.reason
    await asyncio.sleep(1.3)
    assert s.stage == "stopped"
    await s.end()


@needs_camilla
@pytest.mark.asyncio
async def test_forgotten_noise_ends(world, monkeypatch) -> None:
    monkeypatch.setattr(sessions, "NOISE_LIMIT_S", 1.0)
    s = await _started(world)
    s.set_noise("bus2_left")
    for _ in range(40):
        s.view()
        await asyncio.sleep(0.1)
    assert s.stage == "ready" and s.noise is None and "switched off" in s.message
    await s.stop()
    await s.end()


# ---------------------------------------------------------------- 4: what the guard cannot see


def test_a_muted_sub_is_not_played(world) -> None:
    cfg = sim.settings()
    cfg.outputs[1].muted = True
    assert any("SVS is muted" in p for p in plans.problems(cfg))
    assert "bus2_trim" not in plans.test_config(sim.settings(), plans.make(sim.settings()))["filters"]


@pytest.mark.asyncio
async def test_the_user_has_to_hear_the_outputs_first(world) -> None:
    s = world.s
    s.settings["wiring"] = ""
    assert s.view()["wiring_heard"] is False
    with pytest.raises(sessions.Refused, match="listen to every output"):
        s.start()
    s.settings["wiring"] = plans.wiring_id(s.cfg)
    assert s.view()["wiring_heard"]
    cfg = s.cfg
    cfg.outputs[1].channel_offset, cfg.outputs[2].channel_offset = 8, 2  # SVS and tweeters exchanged
    world.state.config_store.save(cfg)
    assert s.view()["wiring_heard"] is False


@pytest.mark.parametrize("spoil", [None, "blind", "order"])
def test_the_guard_is_proven_first(world, spoil) -> None:
    room, plan = sim.planned_room(), plans.make(sim.settings())
    room.blind = 8 if spoil == "blind" else None
    if spoil == "order":  # the woofer and tweeter recordings are exchanged
        plan.record[2], plan.record[4] = plan.record[4], plan.record[2]
    watch = Watch(plan, sim.launcher(room))
    try:
        if spoil is None:
            watch.run()
        else:
            with pytest.raises(Halted, match="does not see"):
                watch.run()
    finally:
        watch.close()


@needs_camilla
@pytest.mark.asyncio
async def test_routing_that_changes_while_it_plays(world) -> None:
    s = await _started(world)
    s.set_noise("bus2_left")
    await asyncio.sleep(0.2)
    world.controls["PCM 3 Capture Enum"] = "Off"  # the guard of the left woofer goes blind
    for _ in range(80):
        s.view()
        await asyncio.sleep(0.1)
        if s.stage == "stopped":
            break
    assert s.stage == "stopped" and "PCM 3 Capture" in s.error
    await _started(world)
    world.wiring = ["S/PDIF output, S/PDIF 1, plays 'PCM 3' instead of its own channel."]
    s.sweep("seat")
    await world.done()
    assert s.stage == "stopped" and "S/PDIF 1" in s.error
    world.wiring = []
    await s.end()


@needs_camilla
@pytest.mark.asyncio
async def test_outputs_changed_after_start(world) -> None:
    s = await _started(world)
    cfg = s.cfg
    cfg.outputs[1].channel_offset, cfg.outputs[2].channel_offset = 8, 2
    world.state.config_store.save(cfg)
    s._rig_changed = True
    s.sweep("seat")
    await world.done()
    assert s.stage == "stopped" and "changed after Start" in s.error
    await s.end()


# ---------------------------------------------------------------- 5: a result for another profile


@pytest.mark.asyncio
async def test_a_music_result_does_not_go_into_movies(world) -> None:
    _with_profiles(world)
    s = _measured(world)
    _found(s, settings={"bus4": HSU, "rear": REAR})
    assert s.view()["apply_problem"] == ""
    _switch(world, "home_theater")
    before = s.cfg.model_dump()
    with pytest.raises(sessions.Refused, match="found for the profile Music"):
        await s.apply(sure=True)
    assert s.cfg.model_dump() == before
    _switch(world, "music")
    s.cfg.outputs[3].xo_lowpass.freq = 100
    with pytest.raises(sessions.Refused, match="Measure again"):
        await s.apply(sure=True)


# ---------------------------------------------------------------- 6: nothing else plays


@needs_camilla
@pytest.mark.asyncio
async def test_nothing_else_starts_during_a_session(world) -> None:
    from app.audio.profile_switch import ProfileSwitcher
    from app.orchestrator.manager import StreamOrchestrator
    from app.renderers.usb_input import USBInputRenderer

    _with_profiles(world)
    s = await _started(world)
    await s.stop()
    orch = world.state.orchestrator
    assert orch.locked_by == sessions.OPEN
    res = await ProfileSwitcher(world.state).activate("home_theater", "remote")
    assert not res["ok"] and "Resume music" in res["error"] and s.cfg.profiles.active_id == "music"
    res = await USBInputRenderer()._activate_routing(s.cfg, orch, "", "", True)
    assert not res["ok"] and "Resume music" in res["error"]
    real = StreamOrchestrator(SimpleNamespace(apply=lambda *_a, **_k: pytest.fail("it played")))
    real.locked_by = orch.locked_by
    real.start_enabled_renderers(s.cfg)
    assert not (await real.handle_renderer_event("spotify", "play", s.cfg))["accepted"]
    await s.end()
    assert orch.locked_by == "" and world.log == ["stop", "start"]


@needs_camilla
@pytest.mark.asyncio
async def test_after_thirty_minutes_the_controls_are_back_but_nothing_plays(world, monkeypatch) -> None:
    s = await _started(world)
    monkeypatch.setattr(sessions, "IDLE_S", 0.5)
    await asyncio.sleep(3)
    assert s.stage == "stopped" and world.controls == world.before and world.log == ["stop"] and "30 minutes" in s.error
    monkeypatch.setattr(sessions, "IDLE_S", 1800)
    await _started(world)
    await s.stop()
    await s.end()
    assert world.controls == world.before and world.log == ["stop", "start"]


@pytest.mark.asyncio
async def test_only_the_session_talks_to_the_rear_box() -> None:
    dba_discovery.hold_rear("Open.")
    try:
        with pytest.raises(RuntimeError, match="Open"):
            await dba_discovery.push_slave_command("127.0.0.1", 9, "PUT", dba_discovery.REAR_PROFILE, {})
        assert dba_discovery.rear_missed
        dba_discovery.SlaveHealthMonitor(None)._resync_slave("127.0.0.1", None, None, "", True)  # does nothing
    finally:
        dba_discovery.hold_rear("")


# ---------------------------------------------------------------- 7: movies leave the shared settings alone


@pytest.mark.asyncio
@pytest.mark.parametrize("in_use", [True, False])
async def test_tuning_movies_keeps_music_as_it_is(world, in_use) -> None:
    _with_profiles(world, movie_trim=-3.0)
    s = _measured(world)
    s.cfg.outputs[3].speaker_eq.left_delay_ms = 2.0  # both sides have a part that all profiles share
    s.meta["sound_id"] = s._sound_id(s.cfg)
    if in_use:
        _switch(world, "home_theater")
    shared = [(b.polarity_inverted, b.speaker_eq.model_dump()) for b in s.cfg.outputs]
    res = await asyncio.to_thread(s.optimize, ["bus4", "rear"], True, "" if in_use else "home_theater")
    assert res["cuts"] == [] and not res["cuts_asked"] and any("Music uses the same" in w for w in res["warnings"])
    want = res["settings"]["bus4"]
    assert want["left_ms"] >= 2.0 and want["right_ms"] - want["left_ms"] == pytest.approx(-0.35, abs=0.01)
    await s.apply(sure=True)
    assert [(b.polarity_inverted, b.speaker_eq.model_dump()) for b in s.cfg.outputs] == shared
    if not in_use:
        _switch(world, "home_theater")
    hsu = s.cfg.outputs[3]
    assert hsu.delay_ms + 2.0 == pytest.approx(want["left_ms"], abs=0.02) and hsu.trim_db == want["trim_db"]
    assert s.cfg.dba.rear_delay_ms == res["settings"]["rear"]["left_ms"]


# ---------------------------------------------------------------- 8: Undo


@pytest.mark.asyncio
async def test_undo_after_two_applies(world) -> None:
    s = _measured(world)
    before = s.cfg.model_dump()
    _found(s, settings={"bus4": HSU, "rear": REAR}, cuts=[{"freq": 31.0, "gain": -3.0, "q": 4.0}])
    await s.apply(sure=True)
    await s.apply(sure=True)
    assert s.cfg.model_dump() != before and s.view()["undo_steps"] == 1
    await s.undo(sure=True)
    assert s.cfg.model_dump() == before and not s.view()["can_undo"] and s.settings["own_cuts"] == []


@pytest.mark.asyncio
async def test_undo_of_a_profile_that_is_in_use_now(world) -> None:
    _with_profiles(world)
    s = _measured(world)
    _found(s, profile_id="home_theater", for_profile="home_theater", settings={"bus4": {**HSU, "right_ms": 5.65}, "rear": REAR}, cuts_asked=False)
    await s.apply(sure=True)
    _switch(world, "home_theater")
    assert s.cfg.outputs[3].trim_db == -1.0 and s.cfg.dba.rear_delay_ms == 11.0
    s = sessions.Session(world.state)  # also after a restart
    await s.undo(sure=True)
    assert s.cfg.outputs[3].trim_db == -20.0 and s.cfg.outputs[3].delay_ms == 0.0 and s.cfg.dba.rear_delay_ms == 15.08
    _switch(world, "music")
    _switch(world, "home_theater")
    assert s.cfg.outputs[3].trim_db == -20.0


@pytest.mark.asyncio
async def test_undo_keeps_what_the_user_changed_since(world) -> None:
    s = _measured(world)
    _found(s, settings={"bus4": HSU}, cuts=[{"freq": 31.0, "gain": -3.0, "q": 4.0}])
    await s.apply(sure=True)
    cfg = s.cfg
    cfg.outputs[3].speaker_eq.bands.append(EQBand(freq=70, gain=-2, q=2))
    cfg.outputs[3].trim_db = -5.0
    world.state.config_store.save(cfg)
    res = await s.undo(sure=True)
    hsu = s.cfg.outputs[3]
    assert [b.freq for b in hsu.speaker_eq.bands] == [18.0, 70.0] and hsu.trim_db == -5.0 and not hsu.polarity_inverted
    assert "changed after Apply" in res["warning"]


# ---------------------------------------------------------------- 9: everything louder


@pytest.mark.asyncio
async def test_a_louder_apply_or_undo_asks_first(world) -> None:
    s = _measured(world)
    s.cfg.outputs[3].trim_db = 0.0  # the HSU boost costs every output 6.6 dB now
    before = s.cfg.model_dump()
    _found(s, settings={"bus4": {**HSU, "trim_db": -9.0}})

    def mains(cfg) -> float:
        f = mc.build_multichannel_camilladsp_config(cfg, "input_a", capture_rate=sim.RATE)["filters"]
        return sum(v["parameters"]["gain"] for k, v in f.items() if k in ("bus1_balance", "bus1_dsp_headroom"))

    old = mains(s.cfg)
    res = await s.apply()
    assert res["ok"] is False and s.cfg.model_dump() == before
    assert (await s.apply(sure=True))["ok"] and mains(s.cfg) - old == pytest.approx(res["louder_db"], abs=0.1) and res["louder_db"] > 6
    assert (await s.undo())["ok"]  # quieter: no question
    _found(s, settings={"bus4": {**HSU, "trim_db": -9.0}})
    s.cfg.outputs[3].trim_db = -9.0
    _found(s, settings={"bus4": {**HSU, "trim_db": 0.0}})
    assert (await s.apply())["ok"]
    assert (await s.undo())["ok"] is False


# ---------------------------------------------------------------- 10: restore files


def test_a_damaged_restore_file_ends_with_48v_off(world, tmp_path) -> None:
    path = tmp_path / mics.RESTORE
    plan = plans.make(world.s.cfg)
    m = mics.Microphone(sim.DEV, tmp_path)
    m.set_up(plan.record)
    m.power()
    path.write_text("")
    note = m.restore()
    assert "48V is off" in note and world.controls[mics.PHANTOM] == "off" and world.controls[mics.GAIN] == "0"
    assert world.controls["PCM 11 Capture Enum"] == "ADAT 1" and not path.is_file()
    m.set_up(plan.record)  # and the next session has a good file again
    assert json.loads(path.read_text())["controls"][mics.PHANTOM] == "off"


def test_the_card_number_may_change(world, tmp_path, monkeypatch) -> None:
    m = mics.Microphone(sim.DEV, tmp_path)
    monkeypatch.setattr(mics, "get_usb_device_identity", lambda _c: ("Gen", "S123"))
    m.set_up(plans.make(world.s.cfg).record)
    calls = []
    from app.output import scarlett

    monkeypatch.setattr(scarlett, "set_control", lambda card, *_a, **_k: calls.append(card) or {"ok": True})
    monkeypatch.setattr(interfaces, "card_number", lambda dev: 2 if dev == "hw:2,0" else 4)
    monkeypatch.setattr(interfaces, "identify", lambda dev: interfaces.CATALOG[0 if dev == "hw:2,0" else 2])
    monkeypatch.setattr(mics, "find_device_by_identity", lambda _i, _s: None)
    with pytest.raises(RuntimeError, match="not connected"):  # a Solo has the old number: hands off
        mics.put_back(tmp_path / mics.RESTORE, sim.DEV)
    assert calls == []
    monkeypatch.setattr(mics, "find_device_by_identity", lambda i, s: "hw:2,0" if (i, s) == ("Gen", "S123") else None)
    mics.put_back(tmp_path / mics.RESTORE, sim.DEV)
    assert set(calls) == {2}


@pytest.mark.asyncio
async def test_the_rear_sub_comes_back_without_the_16i16(world, tmp_path, monkeypatch) -> None:
    (tmp_path / mics.RESTORE).write_text("{}")
    (tmp_path / sessions.REAR_FILE).write_text("{}")
    monkeypatch.setattr(interfaces, "identify", lambda _d: None)
    world.state.measure_session = None
    await sessions.recover(world.state, tries=2, pause=0.01)
    assert len(world.rear_pushes) == 1 and not (tmp_path / sessions.REAR_FILE).is_file() and (tmp_path / mics.RESTORE).is_file()


@pytest.mark.asyncio
async def test_a_damaged_hold_file(world, tmp_path) -> None:
    hold = confidence.AudioHold(world.state)
    hold.file().write_text("")
    await hold.hold()
    assert json.loads(hold.file().read_text())["line_on"] is False
    hold.file().write_text("{")
    await hold.release()
    assert not hold.file().is_file() and world.log == ["stop", "start"]


def test_a_full_disk_leaves_the_old_file(tmp_path, monkeypatch) -> None:
    path = tmp_path / "x.json"
    safe_file.write_safely(path, "{}")

    def full(_fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(safe_file.os, "fsync", full)
    with pytest.raises(OSError):
        safe_file.write_safely(path, "new")
    assert path.read_text() == "{}" and list(tmp_path.iterdir()) == [path]


# ---------------------------------------------------------------- 11: the maximum volume


@needs_camilla
def test_the_test_is_never_louder_than_the_maximum_volume(world, tmp_path) -> None:
    cfg = sim.settings()
    assert plans.max_drive_db(cfg) == -12.0
    cfg.volume.max_volume = 40
    limit = plans.max_drive_db(cfg)
    assert limit == pytest.approx(-27, abs=0.1)
    room = sim.planned_room()
    rig = Rig(plans.make(cfg), cfg, tmp_path, launch=sim.launcher(room))
    assert rig.ceiling_db == pytest.approx(-25, abs=0.1)
    rig.open()
    rec, _start = rig.play({"bus2_left": 1.0}, sw.ess(sim.RATE, 1.0))
    rig.close()
    assert 20 * np.log10(np.abs(rec[:, 6:].astype(np.int64)).max() / 2147483647) <= limit
    cfg.volume.max_volume = 5
    assert any("maximum volume" in p for p in plans.problems(cfg))


# ---------------------------------------------------------------- 12: odd recommendations


def test_cuts_are_wide_and_apart(world) -> None:
    model, groups = _measured(world)._model(), world.s._groups(world.s.cfg)
    f = model.grid.f
    bump = 10 ** (14 * np.exp(-((np.log2(np.maximum(f, 1) / 57.1) / 0.12) ** 2)) / 20)
    for at in model.spectra:
        for t in at:
            at[t] = at[t] * bump
    cuts = opt.find_cuts(model, groups, 3)
    assert cuts and all(c["q"] <= 5 and c["gain"] >= -opt.MAX_CUT_DB for c in cuts)
    for i, a in enumerate(cuts):
        assert all(max(a["freq"] / b["freq"], b["freq"] / a["freq"]) >= 1.25 for b in cuts[i + 1 :])


def test_bass_is_not_given_away(world) -> None:
    s = _measured(world)
    res = s.optimize(["bus4", "rear"], False)
    m = res["metrics"]
    lost = m["now"]["level_db"] - m["predicted"]["level_db"]
    assert lost < 5 or any("quieter on average" in w for w in res["warnings"])
    model, groups = s._model(), s._groups(s.cfg, {"bus4"})
    model.floor_db = 100.0
    assert opt._full(model, groups) > opt._full(s._model(), groups) + 10


# ---------------------------------------------------------------- 13: smaller points


@needs_camilla
@pytest.mark.asyncio
async def test_only_the_page_that_started_the_sound_keeps_it(world, monkeypatch) -> None:
    monkeypatch.setattr(sessions, "PAGE_GONE_S", 1.0)
    s = await _started(world)
    s.page = "mine"
    s.set_noise("bus2_left")
    for _ in range(35):
        s.view("another")
        await asyncio.sleep(0.1)
    assert s.stage == "stopped" and "page" in s.error
    await s.end()


@needs_camilla
@pytest.mark.asyncio
async def test_a_check_that_was_too_loud_is_quieter_next_time(world, monkeypatch) -> None:
    s = _measured(world)
    s.meta["level_db"] = {t["id"]: -20.0 for t in s.meta["targets"]}
    await _started(world)
    monkeypatch.setattr(sessions, "LIMIT_SPL", 45.0)
    s._rig_changed = True
    s.check()
    await world.done()
    assert s.stage == "stopped" and "next check is 5 dB quieter" in s.error, s.error
    assert s.settings["check_softer_db"] == 5.0 and s.settings["target_spl"] == 75.0
    await s.end()


@pytest.mark.asyncio
async def test_filters_of_a_switched_off_speaker_eq_are_kept(world) -> None:
    s = _measured(world)
    s.cfg.outputs[1].speaker_eq.enabled = False
    s.cfg.outputs[1].speaker_eq.bands = [EQBand(freq=41, gain=-5, q=5)]
    s.meta["sound_id"] = s._sound_id(s.cfg)
    before = copy.deepcopy(s.cfg.model_dump())
    _found(s, cuts=[{"freq": 31.0, "gain": -3.0, "q": 4.0}])
    await s.apply(sure=True)
    assert [(b.freq, b.enabled) for b in s.cfg.outputs[1].speaker_eq.bands] == [(41.0, False), (31.0, True)]
    await s.undo(sure=True)
    assert s.cfg.model_dump() == before


def test_a_sub_without_a_low_cut_is_named(world) -> None:
    assert world.s.view()["no_low_cut"] == ["SVS"]


def test_full_filter_places_are_explained(world) -> None:
    s = _measured(world)
    s.cfg.dba.peq_bands = [EQBand(freq=f, gain=-8, q=4) for f in (58, 61, 65)]
    s.meta["sound_id"] = s._sound_id(s.cfg)
    res = s.optimize(["bus4"])
    assert res["cuts"] == [] and res["cuts_possible"] is False and any("Rear DBA sub already has all" in w for w in res["warnings"])


@pytest.mark.asyncio
async def test_a_slow_rear_box_is_not_muted_after_the_end(world) -> None:
    s = _measured(world)
    s.plan, s.stage = plans.make(s.cfg), "stopped"
    async with s._rear_lock:  # the box is still busy with something
        late = asyncio.create_task(s._mute_rear())
        await asyncio.sleep(0.01)
        s.stage = "idle"
    await late
    assert world.rear_pushes == []


@pytest.mark.asyncio
async def test_an_impossible_rew_address() -> None:
    from app.api import measure as api
    from fastapi import HTTPException

    state = SimpleNamespace(config_store=SimpleNamespace(get=sim.settings))
    request = SimpleNamespace(app=SimpleNamespace(state=state), query_params={})
    import app.measure.session as module

    old, module.get = module.get, lambda _s: None
    try:
        with pytest.raises(HTTPException) as exc:
            await api.rew_list(api.Rew(rew_url="http://pc:99999"), request)
    finally:
        module.get = old
    assert exc.value.status_code == 400
