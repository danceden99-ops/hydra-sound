"""A profile with its own subwoofer settings (polarity, left/right delays, room cuts), and tuning for two seats."""

from __future__ import annotations

import asyncio
import random

import measure_sim as sim
import numpy as np
import pytest
from app.audio import profiles as prof
from app.audio import speaker
from app.config import EQBand, HydraConfig, SubTuning
from app.measure import optimizer as opt
from app.measure import session as sessions
from test_measure_session import _measured, world  # noqa: F401
from test_multichannel import client  # noqa: F401

HT = "home_theater"


def _cfg() -> HydraConfig:
    cfg = sim.settings()
    cfg.outputs[3].speaker_eq.require_low_cut = True
    cfg.profiles.enabled = True
    cfg.profiles.profiles = [prof.capture(cfg, p) if p.id == HT else p for p in cfg.profiles.profiles]
    return cfg


def _tuning(n: float, gain: float = -3.0) -> SubTuning:
    return SubTuning(polarity_inverted=n % 2 == 0, left_delay_ms=n, right_delay_ms=n + 1, cuts=[EQBand(freq=30 + n, gain=gain, q=4)])


def _again(cfg: HydraConfig) -> HydraConfig:
    return HydraConfig.model_validate_json(cfg.storage_json())


def test_each_profile_keeps_its_own_and_the_speaker_eq_is_shared() -> None:
    cfg = _cfg()
    prof.set_own_subs(cfg, HT, True)
    prof.set_subs(cfg, HT, {"bus2": _tuning(1), "bus4": _tuning(2)})
    before = [b.model_dump() for b in cfg.outputs]
    movies, _changes = prof.switch(cfg, HT)
    movies = _again(movies)
    hsu, was = movies.outputs[3], cfg.outputs[3]
    assert hsu.polarity_inverted and (hsu.speaker_eq.left_delay_ms, hsu.speaker_eq.right_delay_ms) == (2, 3)
    assert [(b.freq, b.gain, b.room_cut) for b in hsu.speaker_eq.bands] == [(18, 6.5, False), (32, -3, True)]
    assert hsu.speaker_eq.low_cut == was.speaker_eq.low_cut and hsu.speaker_eq.require_low_cut and speaker.low_cut_problem(hsu) == ""
    assert movies.outputs[0] == cfg.outputs[0] and movies.outputs[2] == cfg.outputs[2]  # woofers and tweeters
    # Changed by hand while movies play: only that profile gets it, but the boost is the speaker's.
    movies.outputs[3].speaker_eq.right_delay_ms = 7.0
    movies.outputs[3].speaker_eq.bands[0].gain = 5.0
    music = _again(prof.switch(movies, "music")[0])
    before[3]["speaker_eq"]["bands"][0]["gain"] = 5.0
    assert [b.model_dump() for b in music.outputs] == before
    assert prof.switch(music, HT)[0].outputs[3].speaker_eq.right_delay_ms == 7.0


def test_only_a_cut_can_be_a_room_cut_and_only_a_subwoofer_has_a_tuning() -> None:
    assert not EQBand(gain=2, room_cut=True).room_cut and not EQBand(type="Lowpass", room_cut=True).room_cut
    assert SubTuning(cuts=[EQBand(freq=20, gain=9), EQBand(type="LowShelf", gain=-3), EQBand(freq=40, gain=-2)]).cuts == [EQBand(freq=40, gain=-2, room_cut=True)]
    cfg = _cfg()
    prof.set_own_subs(cfg, HT, True)
    cfg.profiles.get(HT).subs |= {"bus3": _tuning(2), "bus1": _tuning(4)}  # whatever a file says
    movies = prof.switch(cfg, HT)[0]
    assert movies.outputs[2] == cfg.outputs[2] and movies.outputs[0] == cfg.outputs[0]


def test_too_many_filters_never_make_the_settings_unreadable() -> None:
    cfg = _cfg()
    prof.set_own_subs(cfg, HT, True)
    prof.set_subs(cfg, HT, {"bus4": SubTuning(cuts=[EQBand(freq=30 + i, gain=-1) for i in range(3)])})
    cfg.outputs[3].speaker_eq.bands = [EQBand(freq=50 + i, gain=1) for i in range(9)]
    assert len(_again(prof.switch(cfg, HT)[0]).outputs[3].speaker_eq.bands) == 10


def test_any_order_of_changes_keeps_the_profiles_apart() -> None:
    """Against a plain table of what every profile should play."""
    rng = random.Random(4)
    cfg = _cfg()
    cfg.profiles.profiles.append(prof.capture(cfg, cfg.profiles.get(HT)).model_copy(update={"id": "late", "name": "Late"}))
    ids = ["music", HT, "late"]
    shared, own = prof.subs_of(cfg, "music"), {}
    for step in range(400):
        pid, what = rng.choice(ids), rng.choice(["switch", "own", "set", "hand"])
        if what == "switch":
            if pid != cfg.profiles.active_id:
                cfg = _again(prof.switch(cfg, pid)[0])
        elif what == "own" and pid != "music":
            if pid in own:
                del own[pid]
            else:
                own[pid] = shared
            prof.set_own_subs(cfg, pid, pid in own)
        elif what in ("set", "hand"):
            new = {"bus2": _tuning(rng.randrange(40)), "bus4": _tuning(rng.randrange(40))}
            if what == "hand":  # on Output & DSP: the profile in use
                pid = cfg.profiles.active_id
                prof._play_subs(cfg, new)
            else:
                prof.set_subs(cfg, pid, new)
            if pid in own:
                own[pid] = new
            else:
                shared = new
        for i in ids:
            assert prof.subs_of(cfg, i) == own.get(i, shared), (step, what, pid, i)


def _movies(w, active: bool) -> sessions.Session:
    s = _measured(w, ("seat", "second", "check"))
    cfg = _cfg()
    cfg.outputs[3].lfe = True
    cfg.renderers.usb_input.input_port = "adat_1_3"
    if active:
        cfg = prof.switch(cfg, HT)[0]
    w.state.config_store.save(cfg)
    s.meta["sound_id"] = s._sound_id(cfg)
    # Three seats that do not sound the same.
    for pos, later in (("second", 1.7), ("check", 4.0)):
        for i, (t, ir) in enumerate(s.sweeps[pos].items()):
            s.sweeps[pos][t] = opt.Impulse(ir.data * (1 - 0.1 * i), ir.fs, ir.t0 + later * i / 1000)
    return s


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.asyncio
async def test_movies_get_their_own_settings_and_music_stays_as_it_was(world, active) -> None:  # noqa: F811
    s = _movies(world, active)
    start = s.cfg.model_dump()
    music = prof.subs_of(s.cfg, "music")
    res = await asyncio.to_thread(s.optimize, ["bus4", "rear"], True, "" if active else HT, True, True, "two")
    assert res["positions"] == ["seat", "second"] and [(x["id"], x["counts"]) for x in res["seats"]] == [("seat", True), ("second", True), ("check", False)]
    assert res["check_note"].startswith("check seat")
    assert res["settings"]["bus4"]["trim_db"] == s.cfg.outputs[3].trim_db  # the LFE level belongs to the test tone
    res["cuts"] = [{"freq": 41.0, "gain": -4.0, "q": 4.0}]  # whatever this room needs
    res["settings"]["bus4"] |= {"left_ms": 5.0, "right_ms": 3.0, "inverted": True}
    assert (await s.apply(sure=True))["ok"]
    cfg = s.cfg
    assert cfg.profiles.get(HT).own_subs and prof.subs_of(cfg, "music") == music
    movies = cfg if active else prof.switch(cfg, HT)[0]
    hsu = movies.outputs[3]
    assert (hsu.delay_ms, hsu.speaker_eq.left_delay_ms, hsu.speaker_eq.right_delay_ms, hsu.polarity_inverted) == (3.0, 2.0, 0.0, True)
    assert [b.freq for b in hsu.speaker_eq.bands] == [18, 41] and [b.freq for b in movies.outputs[1].speaker_eq.bands] == [41]
    assert movies.outputs[1].speaker_eq.right_delay_ms == 9.0 and hsu.speaker_eq.low_cut.enabled  # SVS timing, HSU protection
    assert [b.freq for b in movies.dba.peq_bands] == [41]
    assert not s.view()["stale"] and s._cuts_in_use(movies) == res["cuts"]
    back = prof.switch(cfg, "music")[0] if active else cfg
    assert prof._live_subs(back) == music and back.outputs[3].delay_ms == 0.0
    await s.undo(sure=True)
    assert s.cfg.model_dump() == start


@pytest.mark.asyncio
async def test_music_can_be_tuned_while_movies_with_own_settings_are_in_use(world) -> None:  # noqa: F811
    s = _movies(world, True)
    cfg = s.cfg
    prof.set_own_subs(cfg, HT, True)
    world.state.config_store.save(cfg)
    live = [b.model_dump() for b in s.cfg.outputs]
    cfg = s.cfg
    cfg.profiles.profiles = [p.model_copy(update={"captured": True}) for p in cfg.profiles.profiles]
    world.state.config_store.save(cfg)
    start = s.cfg.model_dump()
    res = await asyncio.to_thread(s.optimize, ["bus4"], True, "music")
    assert res["own_subs"] is None and res["positions"] == ["seat"]  # the movie seats do not steer the music
    res["cuts"] = [{"freq": 35.0, "gain": -4.0, "q": 4.0}]
    res["settings"]["bus4"] |= {"left_ms": 5.0, "right_ms": 3.0, "inverted": True}
    await s.apply(sure=True)
    assert [b.model_dump() for b in s.cfg.outputs] == live
    music = prof.switch(s.cfg, "music")[0].outputs[3]
    assert music.polarity_inverted and music.speaker_eq.left_delay_ms == 2.0 and [b.freq for b in music.speaker_eq.bands] == [18, 35]
    await s.undo(sure=True)
    assert s.cfg.model_dump() == start


@pytest.mark.asyncio
async def test_a_profile_can_go_back_to_the_shared_settings(world) -> None:  # noqa: F811
    s = _movies(world, False)
    cfg = s.cfg
    prof.set_own_subs(cfg, HT, True)
    prof.set_subs(cfg, HT, {"bus2": _tuning(1), "bus4": _tuning(2)})
    world.state.config_store.save(cfg)
    start = s.cfg.model_dump()
    res = await asyncio.to_thread(s.optimize, ["bus4"], True, HT, True, False)
    assert res["own_subs"] is False and res["cuts"] == [] and any("Music uses the same" in w for w in res["warnings"])
    await s.apply(sure=True)
    assert not s.cfg.profiles.get(HT).own_subs and prof.subs_of(s.cfg, HT) == prof.subs_of(s.cfg, "music")
    await s.undo(sure=True)
    assert s.cfg.model_dump() == start


def test_two_seats_need_the_second_seat(world) -> None:  # noqa: F811
    s = _measured(world, ("seat",))
    with pytest.raises(sessions.Refused, match="second seat"):
        s.optimize(["bus4"], seats="two")


def test_the_check_seat_only_decides_between_equals(world) -> None:  # noqa: F811
    s = _movies(world, False)
    groups = s._groups(s.cfg, {"bus4", "rear"})
    model, check = s._model(["seat", "second"]), s._model(["check"])
    assert len(model.spectra) == 2 and not np.array_equal(model.spectra[0]["rear"], model.spectra[1]["rear"])
    best, plain = opt.search(model, groups)
    score, kind = opt.spare(model, check, [(best, plain)])
    assert score <= best + opt.NEAR + 1e-3
    assert opt._full(check, kind) <= opt._full(check, plain) + 1e-6


def test_what_got_worse_is_said_in_words() -> None:
    now = {"unevenness": 3.0, "hole_db": -9.0, "hole_hz": 40.0, "peak_db": 5.0, "peak_hz": 30.0, "level_db": 80.0}
    assert opt.got_worse(now, now) == []
    assert opt.got_worse(now, {**now, "hole_db": -11.0, "peak_db": 7.5, "unevenness": 3.8}) == []
    out = opt.got_worse(now, {**now, "hole_db": -16.0, "hole_hz": 43.0, "level_db": 74.0})
    assert out == ["a hole of 16 dB at 43 Hz (now 9 dB)", "6 dB less bass on average"]


def test_seat_view_finds_the_hole(world) -> None:  # noqa: F811
    s = _measured(world)
    model, groups = s._model(["seat"]), s._groups(s.cfg)
    plain = opt.seat_view(model, groups)
    cut = opt.seat_view(model.with_cuts([{"freq": 60.0, "gain": -24.0, "q": 3.0}]), groups)
    assert cut["hole_db"] < plain["hole_db"] - 5 and cut["hole_hz"] == pytest.approx(60, abs=3)


def test_the_api_keeps_and_forgets_what_it_should(client) -> None:  # noqa: F811
    store = client.app.state.config_store
    cfg = _cfg()
    cfg.dba.enabled = False
    cfg.multichannel.enabled = False
    prof.set_own_subs(cfg, HT, True)
    prof.set_subs(cfg, HT, {"bus2": _tuning(1), "bus4": _tuning(2)})
    music = prof.subs_of(cfg, "music")
    store.save(prof.switch(cfg, HT)[0])

    def body(**own) -> dict:
        pc = store.get().profiles
        return {"enabled": True, "default_id": "music", "input_map": pc.input_map, "profiles": [{"id": p.id, "name": p.name, **({"own_subs": own[p.id]} if p.id in own else {})} for p in pc.profiles]}

    assert client.put("/api/v2/profiles", json=body()).status_code == 200  # an older page: nothing about the subs
    assert store.get().profiles.get(HT).own_subs and prof.subs_of(store.get(), "music") == music
    client.put("/api/v2/profiles", json=body(music=True))
    assert not store.get().profiles.get("music").own_subs  # the one the others share with
    res = client.put("/api/v2/profiles", json=body(home_theater=False)).json()
    assert res["applied"] and prof._live_subs(store.get()) == music
    # A sub output that becomes something else takes nothing old along.
    cfg = store.get()
    prof.set_own_subs(cfg, HT, True)
    assert "bus4" in cfg.profiles.shared_subs
    prof.forget_bus(cfg, "bus4")
    assert "bus4" not in cfg.profiles.shared_subs and all("bus4" not in p.buses | p.subs for p in cfg.profiles.profiles)


def _mains(s, *places) -> None:
    for p in places:
        ir = s.sweeps[p]["bus2_left"]
        s.mains[p] = {side: opt.Impulse(ir.data * 0.6, ir.fs, ir.t0 + 0.003) for side in ("left", "right")}
        s.meta.setdefault("mains_at", {})[p] = s._mains_now(s.cfg)


def test_only_sounds_with_nothing_missing_are_scored_up_to_80_hz(world) -> None:  # noqa: F811
    s = _movies(world, False)
    cfg = s.cfg
    assert s._model().wide == [False, False]
    movies = s._model(["seat", "second"], lfe={"bus4"}, cfg=cfg)
    assert movies.wide == [False, False, True, False] * 2  # the LFE alone; not together with the front bass
    low = cfg.model_copy(deep=True)
    low.outputs[3].lfe_lowpass_hz = 80
    assert not any(s._model(["seat"], lfe={"bus4"}, cfg=low).wide)
    _mains(s, "seat")
    assert s._model().wide == [True, True] and s._model(["seat", "second"]).wide == [True, True, False, False]
    # What is scored: the same numbers from the whole spectrum and from the part the quick search uses.
    model, groups = s._model(["seat", "second"]), s._groups(cfg)
    whole, part = model.sides(groups), model.sides(groups, model.grid.wide_bins)
    assert np.array_equal(model.grid.wide_bins[: len(model.grid.score_bins)], model.grid.score_bins)
    assert [model.unevenness(i, a) for i, a in enumerate(whole)] == pytest.approx([model.unevenness(i, b) for i, b in enumerate(part)])
    notch = opt.cut_response(model.grid.f, [{"freq": 68.0, "gain": -20.0, "q": 4.0}])
    assert abs(model.unevenness(2, whole[2] * notch) - model.unevenness(2, whole[2])) < 0.5
    assert model.unevenness(0, whole[0] * notch) > model.unevenness(0, whole[0]) + 0.5


def test_two_seats_need_the_main_speakers_at_both(world) -> None:  # noqa: F811
    s = _movies(world, False)
    _mains(s, "seat")
    res = s.optimize(["rear"], False, HT, True, True, "two")
    assert not res["with_mains"] and res["tuned_to"] == {"front_hz": 55.0, "lfe_hz": 80.0}
    assert [m["id"] for m in res["mains_missing"]] == ["second"]
    _mains(s, "second")
    res = s.optimize(["rear"], False, HT, True, True, "two")
    assert res["with_mains"] and res["tuned_to"]["front_hz"] == 80.0 and res["mains_missing"] == []


def test_the_main_speakers_follow_the_profile_and_go_stale(world) -> None:  # noqa: F811
    s = _movies(world, False)
    _mains(s, "seat")
    then, cfg = s.mains["seat"]["left"], s.cfg.model_copy(deep=True)
    assert s._mains_row(cfg, "seat")["left"] is then
    woofers = cfg.outputs[0]
    woofers.delay_ms, woofers.trim_db, woofers.polarity_inverted = 4.0, -6.0, True
    now = s._mains_row(cfg, "seat")["left"]
    assert now.t0 - then.t0 == pytest.approx(0.004) and np.allclose(now.data, -then.data * 10 ** (-6 / 20))
    assert s.view()["mains_old"] == []
    cfg = s.cfg
    cfg.outputs[0].xo_highpass.freq = 80
    world.state.config_store.save(cfg)
    assert s.view()["mains_old"] == ["seat"] and s._model().wide == [False, False]
    res = s.optimize(["rear"], False)
    assert not res["with_mains"] and any("Take them again" in w for w in res["warnings"])


def test_a_hole_that_the_woofers_may_fill_is_called_that() -> None:
    now = {"unevenness": 3.0, "hole_db": -9.0, "hole_hz": 40.0, "peak_db": 5.0, "peak_hz": 30.0, "level_db": 80.0}
    assert opt.got_worse(now, {**now, "hole_db": -20.0, "hole_hz": 70.0, "hole_sure": False}) == ["a hole of 20 dB at 70 Hz (now 9 dB) in the subwoofers alone, which the woofers may fill"]
