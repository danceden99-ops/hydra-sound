"""MIMO-EQ: the check sweep with the filters, Room EQ that follows it, the search in its own process, and the
main speakers' REW sweeps taken over by name."""

from __future__ import annotations

import asyncio
import time

import measure_sim as sim
import numpy as np
import pytest
from app.audio import mimo_play, path_view
from app.audio import multichannel as mc
from app.audio.eq import _write_float32_wav
from app.config import EQPreset
from app.measure import mimo, mimo_job
from app.measure import plan as plans
from app.measure import session as sessions
from test_mimo import (  # noqa: F401
    _measured,
    _places,
    _room,
    _use,
    _with_filters,
    needs_camilla,
    tap,
    world,
)


def _expected_sources(cfg):
    conf = mc.build_multichannel_camilladsp_config(cfg, "input_a", capture_rate=sim.RATE)
    return conf, {m["dest"]: m["sources"] for m in conf["mixers"][mc.MIXER]["mapping"]}


# ------------------------------------------------------------------ the check sweep


def test_the_check_setup_is_what_music_gets_without_the_main_speakers(tmp_path, tap, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(sessions.interfaces, "identify", lambda dev: sessions.interfaces.CATALOG[0])
    cfg = _with_filters(tmp_path)
    p = plans.make(cfg)
    c = plans.test_config(cfg, p, True, mimo=True)
    music, sources = _expected_sources(cfg)
    mapping = {m["dest"]: m["sources"] for m in c["mixers"][mc.MIXER]["mapping"]}
    assert not set(mapping) & set(p.protected)
    for dest, now in mapping.items():
        if dest not in (p.ref_channel, p.aux_channel):
            assert [{**s, "channel": s["channel"] - 2} for s in now] == sources[dest]
    subs = {ch for t in p.targets for ch in t.channels}
    assert subs - set(mapping) <= {m["dest"] for m in music["mixers"][mimo_play.MIXER]["mapping"]}
    # every filter a sub gets in music is there too, with the same numbers
    for step in music["pipeline"]:
        if step["type"] == "Filter" and set(step["channels"]) & subs:
            for name in step["names"]:
                if name not in plans._DROP:
                    assert c["filters"][name] == music["filters"][name]
    assert c["filters"]["measure_ceiling"]["parameters"]["clip_limit"] <= plans.CEILING_DB
    # settings the filters were not made for are never checked
    cfg.outputs[3].trim_db -= 1
    with pytest.raises(ValueError, match="changed after the filters were made"):
        plans.test_config(cfg, p, True, mimo=True)


@needs_camilla
@pytest.mark.asyncio
async def test_a_check_sweep_through_the_filters(world, monkeypatch) -> None:  # noqa: F811
    places = _places(world)
    s = await _measured(world, places)
    assert "No MIMO-EQ" in s.view()["mimo"]["check_problem"]
    await asyncio.to_thread(s.mimo_find, ["bus2", "bus4", "rear"])
    assert s.view()["mimo"]["check_problem"] == ""
    saved = world.state.config_store.path.read_text(encoding="utf-8")
    _use(world, places["seat"])
    with pytest.raises(sessions.Refused, match="Press Start"):
        s.mimo_check()
    s.start()
    await world.done()
    assert s.stage == "ready", s.error
    s.mimo_check()  # before they are switched on
    await world.done()
    assert s.stage == "ready", s.error
    out = s.view()["mimo"]["check"]
    assert out["matches"] and out["left"]["difference_db"] < 0.5 and out["right"]["difference_db"] < 0.5, out
    assert out["made_at"] == s.settings["mimo"]["made_at"] and s.settings["check"] is None
    assert world.state.config_store.path.read_text(encoding="utf-8") == saved  # nothing was switched on
    assert not world.room.rear["rear_muted"] or s.stage == "ready"

    # with other filters than the ones it was worked out for, it says so
    good = s._mimo_expected

    def other(cfg):
        grid, expected, louder = good(cfg)
        return grid, {k: v * np.exp(1.5 * np.sin(grid.f / 6)) for k, v in expected.items()}, louder

    monkeypatch.setattr(s, "_mimo_expected", other)
    s.mimo_check()
    await world.done()
    assert s.stage == "ready" and not s.settings["mimo_check"]["matches"]
    monkeypatch.undo()
    await s.end()


# ------------------------------------------------------------------ Room EQ


def _presets(tmp_path, cfg):
    path = tmp_path / "room.wav"
    _write_float32_wav(path, np.eye(1, 4096, 2000)[0], sim.RATE)
    cfg.eq_presets = [
        EQPreset(id="plain", name="Normal", left_impulse_path=str(path), right_impulse_path=str(path), sample_rate=sim.RATE),
        EQPreset(id="mimo", name="For MIMO", bands=[{"freq": 100, "gain": -3, "q": 2}]),
    ]
    for b in cfg.outputs:
        b.eq_enabled, b.eq_preset_id = True, "plain"
    return cfg


def test_room_eq_follows_mimo_eq(tmp_path, tap) -> None:  # noqa: F811
    cfg = _presets(tmp_path, _with_filters(tmp_path))
    build = lambda c, inp="input_a": mc.build_multichannel_camilladsp_config(c, inp, capture_rate=sim.RATE)
    same = build(cfg)
    line, off = build(cfg, "input_b"), build(cfg.model_copy(update={"mimo": cfg.mimo.model_copy(update={"enabled": False})}))
    cfg.mimo.room_eq = {"bus1": "mimo", "bus3": "off", "bus2": "gone"}
    changed = build(cfg)
    assert changed != same
    fir = lambda c: sorted(k for k, v in c["filters"].items() if v["type"] == "Conv" and not k.startswith("mimo_"))
    assert any(k.startswith("bus4") for k in fir(changed)) and not any(k.startswith(("bus1", "bus2", "bus3")) for k in fir(changed))
    # nobody else hears it: line input, and the normal tuning
    assert build(cfg, "input_b") == line
    cfg.mimo.enabled = False
    assert build(cfg) == off
    cfg.mimo.enabled = True
    # what the pages say
    at = {o["id"]: o for o in ([] if not hasattr(path_view, "_local_output") else [{"id": b.id, **path_view._local_output(cfg, b, {}, False)} for b in cfg.outputs])}
    room = lambda i, inp: dict(at[i][inp]["rows"])["Room EQ"]
    assert room("bus1", "input_a") == "For MIMO" and room("bus1", "input_b") == "Normal (FIR)" and room("bus3", "input_a") == "None"
    assert cfg.outputs[0].eq_preset_id == "plain"


@needs_camilla
@pytest.mark.asyncio
async def test_room_eq_is_chosen_per_output_and_survives_new_filters(world, tmp_path) -> None:  # noqa: F811
    s = sessions.Session(world.state)
    cfg = _presets(tmp_path, s.cfg)
    world.state.config_store.save(cfg)
    assert {o["id"]: o["normal"] for o in s.view()["mimo"]["room_eq_outputs"]} == dict.fromkeys(("bus1", "bus2", "bus3", "bus4"), "Normal")
    assert (await s.mimo_room_eq({"bus1": "mimo", "bus3": "off"}))["ok"]
    assert (await s.mimo_room_eq({"bus3": ""}))["ok"]
    assert s.cfg.mimo.room_eq == {"bus1": "mimo"} == s.view()["mimo"]["room_eq"]
    for bad in ({"bus9": "off"}, {"bus1": "gone"}):
        with pytest.raises(sessions.Refused, match="does not exist"):
            await s.mimo_room_eq(bad)


# ------------------------------------------------------------------ the search


def test_the_search_tells_how_far_it_is(tmp_path) -> None:
    grid, places, sources = _room()
    heard = []
    res = mimo.solve(grid, places, sources, tell=lambda *x: heard.append(x))
    assert [p for p, _n, _d in heard] == sorted(p for p, _n, _d in heard) and {n for _p, n, _d in heard} == {4}
    done = [d for *_x, d in heard]
    assert done == sorted(done) and 0 <= done[0] < 0.05 and 0.7 < done[-1] <= 1
    # there and back through files changes nothing
    mimo_job.pack(tmp_path / "in.npz", grid, places, sources, 30.0, "normal", 0.0)
    g, p, q, *rest = mimo_job.unpack(tmp_path / "in.npz")
    assert g.fs == grid.fs and rest == [30.0, "normal", 0.0] and [x.id for x in p] == [x.id for x in places]
    again = mimo.solve(g, p, q, *rest)
    mimo_job.save(tmp_path / "out.npz", again)
    back = mimo_job.load(tmp_path / "out.npz")
    assert back.first == res.first and back.report["then"] == res.report["then"] and all(np.array_equal(back.taps[k], res.taps[k]) for k in res.taps)


@needs_camilla
@pytest.mark.asyncio
async def test_the_search_runs_beside_the_music_and_can_be_cancelled(world, monkeypatch) -> None:  # noqa: F811
    s = await _measured(world, _places(world))

    async def until(what, seconds=240.0) -> None:
        end = time.monotonic() + seconds
        while not what():
            assert time.monotonic() < end
            await asyncio.sleep(0.05)

    await s.mimo_start(["bus2", "bus4", "rear"])
    with pytest.raises(sessions.Refused, match="already"):
        await s.mimo_start(["bus2"])
    with pytest.raises(sessions.Refused, match="still searching"):
        s.start()
    await until(lambda: s.search["part"] >= 1)
    shown = s.view()["mimo"]["search"]
    assert shown["parts"] == 4 and shown["quiet_s"] <= 5
    s.search["heard"] -= 60
    assert s.view()["mimo"]["search"]["quiet_s"] >= 55 or s.search["heard"] > time.monotonic() - 5
    await s.mimo_cancel()
    assert s.view()["mimo"]["search"] is None and s.settings["mimo"] is None

    await s.mimo_start(["bus2", "bus4", "rear"])
    await until(lambda: s.search is None or s.search["error"])
    assert s.search is None and s.settings["mimo"]["better"] is not None
    kept = s.settings["mimo"]
    assert kept["then"]["unevenness"] < kept["now"]["unevenness"]

    monkeypatch.setattr(mimo_job, "pack", lambda path, *a: path.write_bytes(b"nothing"))
    await s.mimo_start(["bus2"])
    await until(lambda: s.search["error"])
    assert "See the log" in s.view()["mimo"]["search"]["error"] and s.settings["mimo"] == kept
    monkeypatch.undo()
    await s.mimo_cancel()  # also clears the message
    assert s.search is None


# ------------------------------------------------------------------ all REW sweeps at once


@needs_camilla
@pytest.mark.asyncio
async def test_all_rew_sweeps_are_taken_over_by_name(world, monkeypatch) -> None:  # noqa: F811
    from app.audio.dba_optimizer import Impulse
    from app.audio.rew_client import REWClient

    s = await _measured(world, _places(world))
    true = {p: dict(row) for p, row in s.mains.items()}
    s.mains.clear()
    assert s.view()["rew_names"][0]["names"] == ["seat - main left", "seat - main right", "seat - SVS left", "seat - SVS right"]
    assert [r["position"] for r in s.view()["rew_names"]] == ["seat", "left", "right"]

    def as_rew(ir):
        moved = sessions.opt.resample(ir, 48000.0, -0.5, 96000)
        return Impulse(moved.data * 0.3, 48000.0, -0.5 + 0.0123)

    files = {}
    for p in ("seat", "left", "right"):
        files |= {f"{p} - main left": true[p]["left"], f"{p} - main right": true[p]["right"], f"{p} - SVS left": s._as_played("bus2_left", p), f"{p} - SVS right": s._as_played("bus2_right", p)}
    files = {"MLP: main LEFT t1": files["right - main left"], **files, "Left main with subs": files["seat - main left"], "right - Hydra rear": files["seat - main left"]}
    files["MLP: main LEFT t2"] = files.pop("seat - main left")  # the newer take counts
    del files["right - SVS right"]
    names = list(files)

    async def listed(_self):
        return [{"uuid": str(i), "title": n, "startFreq": 15.0, "endFreq": 300.0} for i, n in enumerate(names)]

    async def fetch(_url, wanted):
        return {k: as_rew(files[names[int(u)]]) for k, u in wanted.items()}, []

    monkeypatch.setattr(REWClient, "list_measurements", listed)
    monkeypatch.setattr(s, "_from_rew", fetch)
    places = {p["position"]: p for p in (await s.rew_find("x"))["places"]}
    assert places["seat"]["found"][0] == "MLP: main LEFT t2" and places["seat"]["missing"] == [] and places["left"]["ready"]
    assert places["right"]["missing"] == ["right - SVS right"] and places["right"]["ready"]
    # one place that does not fit is named, and the others are added
    files["left - SVS left"] = s.sweeps["seat"]["rear"]
    out = await s.add_all_mains("x")
    rows = {r["position"]: r for r in out["rows"]}
    assert not out["ok"] and rows["seat"]["ok"] and rows["right"]["ok"] and not rows["left"]["ok"]
    assert "does not look like" in rows["left"]["text"] and "Only one subwoofer" in rows["right"]["text"]
    assert sorted(s.mains) == ["right", "seat"]
    back = sessions.sw.compare(true["seat"]["left"], s.mains["seat"]["left"])
    assert abs(back["level_db"]) < 0.1 and abs(back["delay_ms"]) < 0.1
    names.remove("seat - main right")
    del files["seat - main right"]
    assert "\u201cseat - main right\u201d" in (await s.add_all_mains("x"))["rows"][0]["text"]


def test_sweeps_are_known_by_the_clicks_on_the_floor_plan(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace

    from app.audio import room_plan

    seat = SimpleNamespace(id="front3", kind="seat", name="MLP", main=True, x=168.5, y=66.0)
    room = SimpleNamespace(unit="in", main_seat=seat, spots=[seat])
    monkeypatch.setattr(room_plan, "load", lambda _folder: room)
    cfg = sim.settings()
    s = sessions.Session(SimpleNamespace(config_store=SimpleNamespace(path=tmp_path / "config.json", get=lambda: cfg)))
    s.sweeps = {p: {"bus2_left": None, "bus2_right": None, "rear": None} for p in ("seat", "left", "front", "up")}
    s.settings["places"] = {"left": {"x": 168.5, "y": 54.0, "spot": "", "name": ""}, "front": {"x": 186.5, "y": 66.0, "spot": "", "name": ""}, "up": {"x": 168.5, "y": 66.0, "spot": "", "name": ""}}

    def read(speaker, position, xy=None, **more):
        return s._label_read({"speaker": speaker, "position": position, "mic": xy and {"x": xy[0], "y": xy[1], "spot": ""}, **more})

    assert read("left_main", "seat") == ("seat", "left") and read("right_main", "left") == ("left", "right")
    assert read("sub:bus2:right", "other", (184.0, 68.0)) == ("front", "bus2_right") and read("rear", "seat") == ("seat", "rear")
    assert read("left_main", "other", (168.5, 67.0)) == ("seat", "left")  # never "higher"
    assert read("left_main", "other", (120.0, 66.0)) is None  # nothing was measured there
    assert read("left_subs", "seat") is None and read("sub:bus4:left", "seat") is None and read("left_main", "seat", fir=True) is None

    # the label wins over the name; without one, or somewhere unknown, the name counts
    rows = [
        {"uuid": "1", "title": "take 5", "label": {"speaker": "left_main", "position": "seat", "mic": None, "fir": False}},
        {"uuid": "2", "title": "seat - main right", "label": {"speaker": "right_subs", "position": "seat", "mic": None, "fir": False}},
        {"uuid": "3", "title": "up - main left", "label": {"speaker": "left_main", "position": "other", "mic": {"x": 20.0, "y": 20.0, "spot": ""}, "fir": False}},
        {"uuid": "4", "title": "left - main left", "label": None},
        {"uuid": "5", "title": "left - main right", "label": {"speaker": "right_main", "position": "left", "mic": None, "fir": True}},
        # a list of sweeps keeps the main seat as its place: only the name says that this one was higher up
        {"uuid": "6", "title": "up - main right", "label": {"speaker": "right_main", "position": "seat", "mic": None, "fir": False}},
    ]

    async def listed(_self):
        return rows

    monkeypatch.setattr("app.audio.rew_link.Sweeps.list_measurements", listed)
    s._save = lambda: None
    s.meta = {"targets": [{"id": t, "label": n} for t, n in (("bus2_left", "SVS left"), ("bus2_right", "SVS right"), ("rear", "Rear DBA sub"))]}
    found = {p["position"]: p["use"] for p in asyncio.run(s.rew_find("x"))["places"]}
    assert found == {"seat": {"left": "1"}, "left": {"left": "4"}, "front": {}, "up": {"left": "3", "right": "6"}}
