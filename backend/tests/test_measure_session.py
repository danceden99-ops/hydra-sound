"""Subwoofer tuning from Start to Resume music, in a simulated room."""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import measure_sim as sim
import numpy as np
import pytest
from app.audio import interfaces, room_plan
from app.audio import multichannel as mc
from app.config import ConfigStore
from app.measure import mic as mics
from app.measure import optimizer as opt
from app.measure import rig as rigs
from app.measure import session as sessions
from app.measure import sweep as sw

needs_camilla = pytest.mark.skipif(sim.CAMILLA is None, reason="camilladsp is not installed")
CAL = "*1000Hz\t-40.4\r\n\r\n" + "\r\n".join(f"{f}\t{v}" for f, v in [(20, 0.8), (25, 0.5), (40, 0.1), (100, 0.0), (1000, 0.0), (10000, 1.5), (20000, 2.0)])


class World:
    """The 16i16's controls, the rear box and the player."""

    def __init__(self, tmp_path, monkeypatch) -> None:
        self.controls = {f"PCM {i} Capture Enum": f"S/PDIF {i}" for i in range(1, 19)} | {
            mics.GAIN: "0", mics.PHANTOM: "off", "Line In 1 Level Capture Enum": "Inst", "Line In 1 Air Capture Enum": "Presence", "Line In 1 Safe Capture Switch": "on",
            "Line In 1 Autogain Capture Switch": "off", "Line In 1 Link Capture Switch": "off", "Line In 1 Mute Capture Switch": "off",
        }  # fmt: skip
        self.before = dict(self.controls)
        self.wiring = []
        self.log: list[str] = []
        self.rear_online = True
        self.rear_pushes: list[dict] = []
        self.room = sim.planned_room()
        store = ConfigStore(tmp_path / "config.json")
        store.save(sim.settings())

        async def nothing(*_a, **_k):
            return None

        orchestrator = SimpleNamespace(renderers={}, stop_all=lambda: self.log.append("stop"), start_enabled_renderers=lambda _c: self.log.append("start"))
        self.state = SimpleNamespace(config_store=store, orchestrator=orchestrator, volume_controller=SimpleNamespace(apply=nothing))

        def write(_card, name, value, quiet=False, reason=""):
            self.controls[name] = value
            self.room.gain = 10 ** ((float(self.controls[mics.GAIN]) - 45) / 20) * 0.05
            return {"ok": True}

        async def push(_ip, _port, _method, _path, data, **_k):
            if not self.rear_online:
                raise httpx.ConnectError("no route")
            self.rear_pushes.append(data)
            self.room.rear = {k: data[k] for k in ("rear_delay_ms", "absorption_trim_db", "polarity_inverted", "rear_muted", "peq_bands", "lowpass_hz", "lowpass_slope")}
            return {"ok": True, "dba": data}

        from app.output import scarlett

        monkeypatch.setattr(scarlett, "set_control", write)
        monkeypatch.setattr(interfaces, "_simple_controls", lambda _c: [{"name": k, "value": v} for k, v in self.controls.items()])
        monkeypatch.setattr(interfaces, "read_controls", lambda _c, names: {n: self.controls[n] for n in names if n in self.controls})
        monkeypatch.setattr("app.network.dba_discovery.rear_held_by", "")
        monkeypatch.setattr("app.network.dba_discovery.rear_missed", False)
        monkeypatch.setattr(interfaces, "identify", lambda dev: interfaces.CATALOG[0] if dev == sim.DEV else None)
        monkeypatch.setattr(interfaces, "card_number", lambda _d: 4)
        monkeypatch.setattr(sessions.plans, "check_wiring", lambda _p: self.wiring)
        monkeypatch.setattr(mc, "dba_tap_active", mc.dba_tap_wanted)
        monkeypatch.setattr("app.network.dba_discovery.push_slave_command", push)
        monkeypatch.setattr("app.main.sync_multichannel_runtime", nothing)
        monkeypatch.setattr(mics, "SETTLE_S", 0.0)
        monkeypatch.setattr(sessions, "REAR_SETTLE_S", 0.1)
        ess = sw.ess
        monkeypatch.setattr(sw, "ess", lambda rate, seconds=2.5: ess(rate, seconds))
        self.s = sessions.Session(self.state, sim.launcher(self.room))
        self.s.set_calibration(CAL, "2832.txt")
        self.s.settings["wiring"] = sessions.plans.wiring_id(sim.settings())  # every output was heard

    async def done(self) -> None:
        while self.s._busy():
            self.s.view()
            await asyncio.sleep(0.02)


@pytest.fixture
def world(tmp_path, monkeypatch) -> World:
    # A busy test machine can hold the simulated recording up for longer than the real limit (0.5 s), which stops the
    # sound. That the limit works is tested in test_audit_v80.py (a frozen recording), not here.
    monkeypatch.setattr(rigs, "STALL_S", 3.0)
    return World(tmp_path, monkeypatch)


async def _started(w: World) -> sessions.Session:
    w.s.start()
    await w.done()
    assert w.s.stage == "ready", w.s.error
    return w.s


@needs_camilla
@pytest.mark.asyncio
async def test_the_whole_way(world) -> None:
    s = await _started(world)
    assert world.log == ["stop"] and world.controls[mics.PHANTOM] == "on" and world.controls[mics.GAIN] == "45"
    assert world.controls["PCM 1 Capture Enum"] == "Analogue 1" and world.controls["PCM 3 Capture Enum"] == "PCM 1"
    saved = world.state.config_store.path.read_text(encoding="utf-8")

    s.set_noise("bus2_left")
    await asyncio.to_thread(s.rig.quiet, 2.0)
    view = s.view()
    assert view["meter"]["advice"]["state"] in ("good", "warn") and 30 < view["meter"]["spl_c"] < 90
    spl = view["meter"]["spl_c"]
    assert s.set_meter(spl + 8)["ok"] is False  # a slip of the pen
    with pytest.raises(sessions.Refused, match="cannot be right"):
        s.set_meter(spl + 20, sure=True)
    assert s.set_meter(spl + 2)["ok"] and s.view()["meter"]["spl_c"] == pytest.approx(spl + 2, abs=0.7)
    s.set_noise(None)

    s.sweep("seat")
    await world.done()
    assert s.stage == "ready", s.error
    rows = s.view()["positions"][0]["sweeps"]
    assert [r["id"] for r in rows] == ["bus2_left", "bus2_right", "bus4_left", "bus4_right", "rear"] and all(r["good"] for r in rows), rows
    assert world.state.config_store.path.read_text(encoding="utf-8") == saved  # nothing of Hydra's own settings changed
    assert len(s.curves()["lines"]) == 5

    result = await asyncio.to_thread(s.optimize, ["bus2", "bus4", "rear"], True)
    assert set(result["settings"]) == {"bus4", "rear"}  # the SVS pair is lined up with the main speakers and stays
    m = result["metrics"]
    assert m["predicted"]["unevenness"] < m["now"]["unevenness"] - 0.5
    if result["loudness_db"] > 1:
        assert (await s.apply())["ok"] is False and world.state.config_store.path.read_text(encoding="utf-8") == saved
    await s.apply(sure=True)
    cfg = world.state.config_store.get()
    hsu, svs = cfg.outputs[3], cfg.outputs[1]
    want = result["settings"]["bus4"]
    assert hsu.delay_ms + hsu.speaker_eq.left_delay_ms == pytest.approx(want["left_ms"], abs=0.02)
    assert hsu.delay_ms + hsu.speaker_eq.right_delay_ms == pytest.approx(want["right_ms"], abs=0.02)
    assert svs.delay_ms == 0 and svs.speaker_eq.right_delay_ms == 9.0
    assert cfg.dba.rear_delay_ms == result["settings"]["rear"]["left_ms"] == world.room.rear["rear_delay_ms"]
    assert hsu.speaker_eq.bands[0].gain == 6.5 and len(hsu.speaker_eq.bands) == 1 + len(result["cuts"])
    assert [b.freq for b in cfg.dba.peq_bands] == [c["freq"] for c in result["cuts"]]

    s.check()
    await world.done()
    assert s.stage == "ready", s.error
    assert s.settings["check"]["matches"], s.settings["check"]

    await s.undo(sure=True)
    assert json.loads(world.state.config_store.path.read_text(encoding="utf-8")) == json.loads(saved)
    assert world.room.rear["rear_delay_ms"] == 15.08
    await s.end()
    assert s.stage == "idle" and world.log == ["stop", "start"] and world.controls == world.before
    assert not list(world.state.config_store.path.parent.glob("*restore*")) and not list(world.state.config_store.path.parent.glob("*hold*"))
    again = sessions.Session(world.state)
    assert set(again.sweeps["seat"]) == {r["id"] for r in rows} and again.view()["stale"] is False


@needs_camilla
@pytest.mark.asyncio
async def test_stop_silences_at_once_and_waits_for_the_user(world) -> None:
    s = await _started(world)
    s.sweep("seat")
    await asyncio.sleep(1.0)
    rig, began = s.rig, time.monotonic()
    await s.stop()
    assert rig._player.poll() is not None and time.monotonic() - began < 3
    assert s.stage == "stopped" and s.error == "Stopped by you." and world.rear_pushes[-1]["rear_muted"]
    assert world.log == ["stop"] and not s.sweeps  # no music yet
    with pytest.raises(sessions.Refused, match="Start"):
        s.sweep("seat")
    await _started(world)  # start again from the stopped state
    assert not world.rear_pushes[-1]["rear_muted"]
    await s.stop()
    await s.end()
    assert world.log == ["stop", "start"] and world.controls == world.before and not world.rear_pushes[-1]["rear_muted"]


@needs_camilla
@pytest.mark.asyncio
async def test_stop_during_start(world) -> None:
    world.s.start()
    await asyncio.sleep(0.05)
    await world.s.stop()
    await world.done()
    assert world.s.stage in ("stopped", "idle") and world.s.rig is None
    await world.s.end()
    assert world.controls == world.before


@needs_camilla
@pytest.mark.asyncio
async def test_a_silent_sub_a_leak_and_a_closed_page(world, monkeypatch) -> None:
    s = await _started(world)
    world.room.irs[3] = world.room.irs[3] * 0  # one amplifier is off
    s.launch = None
    await s.stop()
    s = await _started(world)
    s.sweep("seat")
    await world.done()
    assert s.stage == "stopped" and "No sound from SVS right" in s.error
    await _started(world)
    s.set_noise("bus2_left")
    world.room.leak = (9, 3)
    for _ in range(100):
        await asyncio.sleep(0.05)
        if s.stage == "stopped":
            break
    assert s.stage == "stopped" and "Tweeters right" in s.error
    world.room.leak = None
    monkeypatch.setattr(sessions, "PAGE_GONE_S", 0.3)
    await _started(world)
    s.set_noise("bus2_left")
    await asyncio.sleep(2.5)
    assert s.stage == "stopped" and "page" in s.error
    await s.end()


@needs_camilla
@pytest.mark.asyncio
async def test_a_turned_gain_knob_is_noticed(world) -> None:
    s = await _started(world)
    s.sweep("seat")
    await asyncio.sleep(0.5)
    world.controls[mics.GAIN] = "40"
    await world.done()
    assert s.stage == "stopped" and "changed at the 16i16" in s.error and not s.sweeps
    await s.end()


@needs_camilla
@pytest.mark.asyncio
async def test_too_loud_makes_the_next_try_quieter(world, monkeypatch) -> None:
    monkeypatch.setattr(sessions, "LIMIT_SPL", 72.0)
    s = await _started(world)
    s.sweep("seat")
    await world.done()
    assert s.stage == "stopped" and "press Start again" in s.error and s.settings["target_spl"] == 70
    await s.end()


@needs_camilla
@pytest.mark.asyncio
async def test_without_the_rear_box_the_others_are_measured(world) -> None:
    world.rear_online = False
    s = await _started(world)
    assert "rear" not in {t.id for t in s.plan.targets} and "does not answer" in s.rear_note
    world.rear_online = True
    await s.end()


@pytest.mark.asyncio
async def test_wrong_wiring_is_found_before_anything_changes(world) -> None:
    world.wiring = ["Line outputs 1-2, Analogue 1, plays 'Mix A'."]
    world.s.start()
    await world.done()
    assert world.s.stage == "idle" and "Mix A" in world.s.error and world.log == [] and world.controls == world.before


@needs_camilla
@pytest.mark.asyncio
async def test_after_a_crash_everything_comes_back(world) -> None:
    s = await _started(world)
    s.rig.close()
    s._watch.cancel()
    world.state.measure_session = None
    await sessions.recover(world.state, tries=2, pause=0.01)
    assert world.controls == world.before and not world.rear_pushes[-1]["rear_muted"]


def _found(s, **over) -> dict:
    """A result as ``optimize`` leaves it."""
    res = {"profile_id": "", "settings": {}, "cuts": [], "cuts_asked": True, "for_profile": s._target_profile(s.cfg), "sound_id": s.meta["sound_id"], "saved_at": s.meta.get("saved_at"), **over}
    s.settings["result"] = res
    return res


def _measured(world, positions=("seat",)) -> sessions.Session:
    """Sweeps straight from the simulated room, without playing them."""
    s = world.s
    p = sessions.plans.make(s.cfg)
    x = sw.ess(sim.RATE)
    level = sw.amplitude(sw.REF_DB)
    for pos in positions:
        for t in p.targets:
            ir = world.room.rear_now() if t.id == "rear" else world.room.irs[t.channels[0]]
            n = 1 << 20
            heard = np.fft.irfft(np.fft.rfft(x, n) * np.fft.rfft(ir, n), n)[: len(x) + 2 * sim.RATE]
            s.sweeps.setdefault(pos, {})[t.id] = sw.response(heard, x * level, 0, sim.RATE, 0.0)
    s.meta = {
        "targets": [{"id": t.id, "label": t.label, "bus_id": t.bus_id, "side": t.side, "left": t.left, "right": t.right} for t in p.targets],
        "anchor": p.anchor, "sound_id": s._sound_id(s.cfg), "measured_trims": {b.id: b.trim_db for b in s.cfg.outputs},
        "rear": {"delay_ms": 15.08, "trim_db": 3.0, "inverted": True}, "level_db": {}, "quality": {},
    }  # fmt: skip
    return s


@pytest.mark.asyncio
async def test_a_second_tuning_replaces_the_first_ones_cuts(world, monkeypatch) -> None:
    s = _measured(world)
    _found(s, cuts=[{"freq": 41.0, "gain": -5.0, "q": 4.0}])
    await s.apply()
    assert all(41.0 in [b.freq for b in o.speaker_eq.bands] for o in s.cfg.outputs if o.crossover_role == "subwoofer")
    assert s.view()["stale"] is False and "Woofers" in s.cfg.outputs[0].name and s.cfg.outputs[0].speaker_eq.bands == []
    _found(s, cuts=[{"freq": 31.0, "gain": -3.0, "q": 4.0}])
    await s.apply()
    assert [b.freq for b in s.cfg.outputs[3].speaker_eq.bands] == [18.0, 31.0] and [b.freq for b in s.cfg.dba.peq_bands] == [31.0]
    cfg = s.cfg
    cfg.outputs[1].xo_lowpass.freq = 100
    world.state.config_store.save(cfg)
    assert s.view()["stale"]
    with pytest.raises(sessions.Refused, match="Measure again"):
        s.optimize(["rear"])


@pytest.mark.asyncio
async def test_a_profile_gets_its_own_settings(world) -> None:
    from app.audio import profiles

    s = _measured(world)
    cfg = s.cfg
    cfg.profiles.enabled = True
    prof = next(p for p in cfg.profiles.profiles if p.id == "home_theater")
    with pytest.raises(sessions.Refused, match="once"):
        s.optimize(["rear"], profile_id="home_theater")
    cfg.profiles.profiles = [profiles.capture(cfg, p) if p.id == prof.id else p for p in cfg.profiles.profiles]
    world.state.config_store.save(cfg)
    before = s.cfg.model_dump()
    result = await asyncio.to_thread(s.optimize, ["bus4", "rear"], True, "home_theater")
    assert result["cuts"] == []
    await s.apply()
    after = s.cfg.model_dump()
    assert after["outputs"] == before["outputs"] and after["dba"] == before["dba"]
    prof = next(p for p in s.cfg.profiles.profiles if p.id == "home_theater")
    assert prof.dba_rear.rear_delay_ms == result["settings"]["rear"]["left_ms"]
    await s.undo()
    assert s.cfg.model_dump() == before


@pytest.mark.asyncio
async def test_main_speaker_sweeps_from_rew_are_joined(world, monkeypatch) -> None:
    from app.audio.dba_optimizer import Impulse

    s = _measured(world)
    ours = s._as_played("bus2_right", "seat")

    def as_rew(ir):  # another time zero, level, and rate
        moved = sessions.opt.resample(ir, 48000.0, -0.5, 96000)
        return Impulse(moved.data * 0.3, 48000.0, -0.5 + 0.0123)

    woofer = Impulse(ours.data * 0.5, ours.fs, ours.t0 + 0.004)

    async def fetch(_url, wanted):
        return {k: as_rew(ours if k in ("sub", "rew") else woofer) for k in wanted}, []

    covers = {"a": (15.0, 300.0), "b": (15.0, 300.0)}

    async def ranges(_self, uuids):
        return {u: covers.get(u, (None, None)) for u in uuids}

    monkeypatch.setattr("app.audio.rew_link.Sweeps.ranges", ranges)
    monkeypatch.setattr(s, "_from_rew", fetch)
    same = await s.compare_rew("x", "u", "bus2_right")
    assert same["matches"] and same["worst_db"] < 0.3 and same["delay_ms"] == pytest.approx(12.3, abs=0.1)
    out = await s.add_mains("x", "a", "b", "c", "bus2_right")
    assert out["ok"] and s.mains["seat"]["left"].fs == ours.fs
    back = sw.compare(woofer, s.mains["seat"]["left"])
    assert abs(back["level_db"]) < 0.1 and abs(back["delay_ms"]) < 0.1 and back["residual_db"] < -30
    result = await asyncio.to_thread(s.optimize, ["rear"], False)
    assert result["with_mains"] and result["tuned_to"] == {"front_hz": 80.0, "lfe_hz": None} and result["mains_missing"] == []
    # the subs' level against the main speakers: all of them move together, the anchor too
    found = result["bass_vs_mains"]
    assert found["shift_db"] == 0 and found["levels"] == {}
    target = found["now_db"] - 4
    lower = await asyncio.to_thread(lambda: s.optimize(["rear"], False, bass_db=target))
    moved = lower["bass_vs_mains"]
    assert moved["shift_db"] < -2 and moved["short_db"] == 0 and abs(moved["then_db"] - target) < 0.6
    anchor = s.meta["anchor"]
    was = next(b.trim_db for b in s.cfg.outputs if b.id == anchor)
    applied = s._applied(s.cfg, lower)
    assert next(b.trim_db for b in applied.outputs if b.id == anchor) == pytest.approx(was + moved["shift_db"])
    assert anchor in moved["levels"] and anchor not in lower["settings"]
    louder = await asyncio.to_thread(lambda: s.optimize(["rear"], False, bass_db=found["now_db"] + 12))
    assert louder["bass_vs_mains"]["short_db"] > 0 and any("gain up" in w for w in louder["warnings"])
    assert max(t for g, t in louder["bass_vs_mains"]["levels"].items() if g != "rear") <= 0

    s.sweeps["left"] = s.sweeps["seat"]  # main speakers were only measured at the seat: still used there
    model = s._model()
    assert [bool(m) for m in model.mains] == [True, True, False]
    seat, side = model.sides(s._groups(s.cfg))[0], model.sides(s._groups(s.cfg))[4]
    assert np.abs(seat - side).max() > 0
    s.sweeps.pop("left")

    async def other(_url, wanted):
        return {k: as_rew(s.sweeps["seat"]["rear"]) for k in wanted}, []

    monkeypatch.setattr(s, "_from_rew", other)
    covers["b"] = (15.0, 120.0)
    with pytest.raises(sessions.Refused, match="right main speaker covers 15 to 120 Hz. Sweep from 15 to 300 Hz"):
        await s.add_mains("x", "a", "b", "c", "bus2_right")
    covers["b"] = (15.0, 250.0)
    with pytest.raises(sessions.Refused, match="does not look like"):
        await s.add_mains("x", "a", "b", "c", "bus2_right")


def test_calibration_file_and_gain_advice() -> None:
    cal = mics.Calibration(CAL)
    assert cal.sensitivity == -40.4 and cal.full_scale_spl(45) == pytest.approx(103.2)
    assert cal(np.array([10.0, 20.0, 1000.0])).tolist() == pytest.approx([0.8, 0.8, 0.0])
    with pytest.raises(ValueError, match="calibration file"):
        mics.Calibration("hello\nworld")
    assert mics.gain_advice(-3, 45)["state"] == "bad" and mics.gain_advice(-3, 45)["gain"] == 28
    assert mics.gain_advice(-20, 45)["state"] == "good" and "up" in mics.gain_advice(-50, 30)["text"]
    assert mics.c_weighting(np.array([1000.0]))[0] == pytest.approx(0, abs=0.05) and mics.c_weighting(np.array([31.5]))[0] == pytest.approx(-3.0, abs=0.1)


@pytest.mark.asyncio
async def test_rew_gets_the_sweeps_and_only_own_ones_are_deleted(monkeypatch) -> None:
    from app.audio.rew_client import REWClient

    table = {"1": {"title": "My sweep"}, "2": {"title": "Hydra SVS left (main seat)"}}
    calls = []

    def answer(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        if req.method == "POST":
            table["3"] = {"title": json.loads(req.content)["identifier"]}
        if req.method == "DELETE":
            table.pop(re.search(r"(\w+)$", req.url.path).group(1))
        return httpx.Response(200, json=table)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(answer), **k))
    c = REWClient("pc")
    assert await c.import_impulse_response("Hydra HSU left (main seat)", [0.0, 1.0], 12000, -0.5) == "3"
    assert not await c.delete_own("1") and await c.delete_own("2") and set(table) == {"1", "3"}
    assert not any("sweep" in p or "command" in p for _m, p in calls)


def test_the_page_is_part_of_the_full_build_only() -> None:
    from app.config import HydraConfig
    from app.features import feature_available

    for build in ("full", "standard", "lite", "dba_slave", "aes67_bridge"):
        cfg = HydraConfig.model_validate({"system": {"install_profile": build}})
        assert feature_available(cfg, "sub_tuning") is (build == "full"), build
    rear = HydraConfig.model_validate({"system": {"install_profile": "full", "node_role": "slave_dba"}})
    assert not feature_available(rear, "sub_tuning")


@needs_camilla
@pytest.mark.asyncio
async def test_a_box_without_a_rear_sub(world) -> None:
    cfg = sim.settings(system={"node_role": "standalone"}, dba={"enabled": False})
    world.state.config_store.save(cfg)
    world.room.rear_ir = None
    s = await _started(world)
    s.sweep("seat")
    await world.done()
    assert s.stage == "ready" and len(s.sweeps["seat"]) == 4, s.error
    result = await asyncio.to_thread(s.optimize, ["bus4"])
    assert set(result["settings"]) == {"bus4"}
    await s.apply()
    s.check()
    await world.done()
    assert s.settings["check"]["matches"], s.settings["check"]
    await s.end()
    assert world.controls == world.before and world.rear_pushes == []


def test_the_main_seat_counts_double(world) -> None:
    s = _measured(world, ("seat", "left", "right"))
    model = s._model()
    assert len(model.spectra) == 4 and np.array_equal(model.spectra[0]["rear"], model.spectra[1]["rear"])
    assert len(s._model(["seat"]).spectra) == 1


@needs_camilla
@pytest.mark.asyncio
async def test_levels_are_matched_before_the_sweeps(world) -> None:
    s = await _started(world)
    world.room.irs[3] = world.room.irs[2] * 10 ** (4 / 20)  # one gain knob is 4 dB higher
    world.room.irs[11] = world.room.irs[10]
    await s.stop()
    s = await _started(world)
    s.match()
    await world.done()
    assert s.stage == "ready", s.error
    m = s.view()["match"]
    level = {r["id"]: r["level_db"] for r in m["rows"]}
    assert m["complete"] and level["bus2_right"] - level["bus2_left"] == pytest.approx(4, abs=0.3)
    assert any(a.startswith("SVS right is 4") and "down" in a for a in m["advice"]) and not any("HSU left is" in a or "HSU right is" in a for a in m["advice"])
    world.room.irs[3] = world.room.irs[2]
    await s.stop()
    s = await _started(world)
    s.match(["bus2_right"])
    await world.done()
    assert not any("SVS" in a for a in s.view()["match"]["advice"])
    await s.end()


def test_level_advice(world) -> None:
    s = _measured(world)

    def advice(hsu: float, trim: float, rear: float) -> list[str]:
        level = {"bus2_left": (0, -3), "bus2_right": (0.5, -3), "bus4_left": (hsu, trim), "bus4_right": (hsu, trim), "rear": (rear, 3)}
        s.settings["levels"] = {k: {"level_db": 100 + a, "trim_db": b} for k, (a, b) in level.items()}
        return s.match_view()["advice"]

    assert advice(0, -9, 0) == []  # 9 dB in hand
    assert "HSU cannot play loud enough" in advice(0, 0, 0)[0] and "up by about 3 dB" in advice(0, 0, 0)[0]
    assert "down by about 9 dB" in advice(9, -9, 0)[0]
    assert "Rear DBA sub is 11 dB quieter" in advice(0, -9, -8)[0]


def test_in_movies_the_lfe_subs_play_only_the_lfe(world) -> None:
    from app.audio import profiles

    s = _measured(world)
    cfg = s.cfg
    cfg.outputs[3].lfe = True
    cfg.renderers.usb_input.input_port = "adat_1_3"
    cfg.profiles.enabled = True
    cfg.profiles.profiles = [profiles.capture(cfg, p) if p.id == "home_theater" else p for p in cfg.profiles.profiles]
    world.state.config_store.save(cfg)
    assert s._lfe_buses(cfg, "") == set() and s._lfe_buses(cfg, "home_theater") == {"bus4"}
    model = s._model(lfe={"bus4"}, cfg=cfg)
    groups = s._groups(cfg)
    left, _right, lfe, everything = model.sides(groups)
    no_hsu = s._model().sides({k: g for k, g in groups.items() if k != "bus4"})
    assert np.allclose(left, no_hsu[0])  # front bass does not reach the HSU pair
    assert np.allclose(everything, left + _right + lfe)
    # The LFE has a 120 Hz low-pass there instead of the 65 Hz one that was measured.
    both = s._model().sides({"bus4": groups["bus4"]})[0] * 2
    f = model.grid.f
    at = int(np.argmin(np.abs(f - 65)))
    want = opt_db(sessions.opt.crossover_response(f[at : at + 1], "LinkwitzRiley", 4, 120)) - opt_db(sessions.opt.crossover_response(f[at : at + 1], "Butterworth", 4, 65))
    assert 20 * np.log10(abs(lfe[at] / both[at])) == pytest.approx(want, abs=0.1)
    res = s.optimize(["bus4", "rear"], True, "home_theater")
    assert res["settings"]["bus4"]["trim_db"] == cfg.outputs[3].trim_db and any("only the LFE" in w for w in res["warnings"])
    assert not any("bottom" in w and "HSU" in w for w in res["warnings"])
    assert not any("LFE" in w for w in s.optimize(["bus4"], False)["warnings"])  # music: as before


def opt_db(h) -> float:
    return float(20 * np.log10(np.abs(h[0])))


def test_the_microphones_place_on_the_floor_plan_is_kept_with_the_sweeps(world) -> None:
    plan = json.loads((Path(__file__).resolve().parents[2] / "tools" / "ui_e2e" / "room.json").read_text(encoding="utf-8"))
    s = world.s
    with pytest.raises(sessions.Refused, match="no floor plan"):
        s.set_place("left", {"x": 110, "y": 30})
    assert s.view()["positions"][0]["place"] is None and s.view()["room"] == 0
    room_plan.save(s.folder, room_plan.parse(plan))
    assert s.view()["positions"][0]["place"]["name"] == "MLP"  # the main seat needs no click
    s.set_place("left", {"x": 111, "y": 31})
    assert s.view()["positions"][1]["place"] == {"x": 110, "y": 30, "spot": "front2", "name": "Front 2"}
    _measured(world, ("seat", "left"))
    s.set_place("left", {"x": 110, "y": 100})
    assert s.view()["positions"][1]["place"]["name"] == "about 3.3 ft from MLP"
    again = sessions.Session(world.state, sim.launcher(world.room))
    assert again.meta["places"]["left"]["y"] == 100 and again.meta["places"]["seat"]["spot"] == "mlp" and again.meta["plan_unit"] == "in"
    assert set(again.meta["speakers_at"]) <= {t["id"] for t in again.meta["targets"]}
    s.set_place("left", None)
    assert s.view()["positions"][1]["place"] is None
    s.forget(None)
    assert not s.settings["places"]


def test_switching_on_an_empty_speaker_eq_keeps_the_sweeps(world) -> None:
    """Apply switches a sub's Speaker EQ on, with the low cut and old filters off, to set left and right delays."""
    s = world.s
    cfg = s.cfg
    eq = next(b for b in cfg.outputs if b.crossover_role == "subwoofer").speaker_eq
    eq.enabled, eq.bands = False, []
    before = s._sound_id(cfg)
    eq.enabled, eq.low_cut.enabled = True, False
    assert s._sound_id(cfg) == before
    eq.low_cut.enabled = True
    assert s._sound_id(cfg) != before


@needs_camilla
@pytest.mark.asyncio
async def test_sweeps_from_before_and_after_apply_fit_together(world) -> None:
    """The microphone does not move, so both places must hear the same, whatever Apply changed in between."""
    s = await _started(world)
    s.sweep("seat")
    await world.done()
    assert s.message.startswith("All subs are measured"), s.error
    cfg = s.cfg
    sub = next(b for b in cfg.outputs if b.crossover_role == "subwoofer" and b.id != s.meta["anchor"])
    settings = {
        sub.id: {"left_ms": 2.0, "right_ms": 2.0, "trim_db": sub.trim_db - 4.0, "inverted": True},
        "rear": {"left_ms": 11.0, "right_ms": 11.0, "trim_db": -2.0, "inverted": False},
    }
    _found(s, settings=settings, cuts=[{"freq": 41.0, "gain": -5.0, "q": 4.0}])
    assert (await s.apply(sure=True))["ok"]
    assert s.cfg.dba.rear_delay_ms == 11.0, "Apply must really change the settings"
    s.sweep("left")
    await world.done()
    assert s.message.startswith("Measured"), s.error
    assert not s.view()["stale"] and "seat" in s.sweeps, "the first sweeps must be kept"
    model = s._model()
    heard = model.sides(s._groups(s.cfg))
    sounds = model.sounds
    seat, left = heard[:sounds], heard[-sounds:]
    band = (model.grid.f >= 22) & (model.grid.f <= 90)
    for a, b in zip(seat, left, strict=True):
        assert np.abs(a[band] - b[band]).max() / np.abs(a[band]).max() < 0.05
    for t in s.sweeps["seat"]:
        a, b = s._as_played(t, "seat"), s._as_played(t, "left")
        diff = sw.compare(a, b)
        assert abs(diff["level_db"]) < 0.3 and abs(diff["delay_ms"]) < 0.3, (t, diff)


@needs_camilla
@pytest.mark.asyncio
async def test_one_sub_is_tried_at_another_position(world) -> None:
    s = await _started(world)
    with pytest.raises(sessions.Refused, match="First measure all subs"):
        s.sweep_spot("bus4_right", "1 ft back", "seat")
    s.sweep("seat")
    await world.done()
    before = dict(s.sweeps["seat"])
    was = world.room.irs[11]
    world.room.irs[11] = sim.speaker_ir(8.35, 1.4, ((31.0, 0.35, -0.1), (47.0, 0.3, 0.1)))  # hardly rings there
    world.s._rig_changed = True  # the simulated room is read when the player starts
    s.sweep_spot("bus4_right", " 1 ft|back ", "seat")
    await world.done()
    assert s.stage == "ready" and s.message.startswith("Measured"), s.error
    view = s.view()["spots"]
    assert view["target"] == "bus4_right" and [t["name"] for t in view["tried"]] == ["1 ft back"]
    assert s.sweeps["seat"] == before  # nothing else is touched
    with pytest.raises(sessions.Refused, match="Only one subwoofer"):
        s.sweep_spot("bus4_left", "elsewhere", "seat")

    found = await asyncio.to_thread(s.compare_spots)
    assert [r["name"] for r in found["rows"]] == ["", "1 ft back"] and found["places"] == ["main seat"]
    old, new = (r["score"] for r in found["rows"])
    assert old != new and found["clear"] is (new < old - sessions.SPOT_CLEARLY) and found["best"] == ("1 ft back" if found["clear"] else "")
    again = sessions.Session(world.state)  # it is still there after a restart
    assert set(again.spots["1 ft back"]) == {"seat"} and again.view()["spots"]["result"]["label"] == found["label"]

    assert s.use_spot("1 ft back") == {"forgotten": []}
    assert s.spots == {} and s.view()["spots"]["tried"] == []
    moved = s.sweeps["seat"]
    assert moved["bus4_right"] is not before["bus4_right"] and all(moved[t] is before[t] for t in before if t != "bus4_right")
    # The same as if all subs had been measured again.
    s.sweep("left")
    await world.done()
    diff = sw.compare(s.sweeps["left"]["bus4_right"], moved["bus4_right"])
    assert abs(diff["level_db"]) < 0.3 and abs(diff["delay_ms"]) < 0.2
    world.room.irs[11] = was


def test_a_position_that_not_every_place_knows(world) -> None:
    """Kept: the places where the moved sub was measured. The others were made with the sub where it was."""
    s = _measured(world, ("seat", "left"))
    s.spots = {"back": {"seat": s.sweeps["seat"]["rear"]}}
    s.meta["spots"] = {"back": {"target": "rear", "good": {"seat": True}}}
    assert len(s.use_spot("back")["forgotten"]) == 1 and set(s.sweeps) == {"seat"}
    s.spots = {"back": {"seat": s.sweeps["seat"]["rear"]}}
    s.meta["spots"] = {"back": {"target": "rear", "good": {"seat": True}}}
    s._forget_spots("seat")  # measured again there
    assert s.spots == {} and s.view()["spots"]["target"] == ""


def test_one_sub_of_a_pair_the_other_way_round() -> None:
    """Hydra turns both subs of a pair together, so it can only say that a wire should be swapped."""
    room = lambda ms, gain, a, b: sim.speaker_ir(ms, gain, ((31.0, 0.35, a), (47.0, 0.3, b)))
    at = {"svs": room(8, 1.0, 0.3, 0.2), "hsu_left": room(8, 0.9, -0.2, -0.1), "hsu_right": room(8.2, 0.9, -0.15, -0.15)}
    irs = {k: opt.Impulse(v, sim.RATE, 0.0) for k, v in at.items()}
    owner = {"svs": ("svs", "both"), "hsu_left": ("hsu", "left"), "hsu_right": ("hsu", "right")}
    shares = {k: (0.5, 0.5) for k in at}
    groups = {"svs": opt.Group("svs"), "hsu": opt.Group("hsu", free=True)}
    right = opt.build([irs], shares, owner, groups)
    wrong = opt.build([irs | {"hsu_right": opt.Impulse(-at["hsu_right"], sim.RATE, 0.0)}], shares, owner, groups)
    for model, expected in ((right, []), (wrong, [("hsu_right", "wires")])):
        found = opt.pair_advice(model, opt.search(model, groups, guesses=500, seeds=(1,))[1])
        assert [(x["target"], x["kind"]) for x in found] == expected
    assert found[0]["then"]["unevenness"] < found[0]["now"]["unevenness"]
