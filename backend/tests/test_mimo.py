"""MIMO-EQ: finding the filters, playing them in the real CamillaDSP, and when they must not play."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import measure_sim as sim
import numpy as np
import pytest
import yaml
from app.audio import mimo_play
from app.audio import multichannel as mc
from app.audio.dba_optimizer import Impulse
from app.config import CrossoverFilter, HydraConfig
from app.measure import mimo
from app.measure import optimizer as opt
from app.measure import session as sessions
from app.measure import sweep as sw
from test_measure_session import World, _started

needs_camilla = pytest.mark.skipif(sim.CAMILLA is None, reason="camilladsp is not installed")


@pytest.fixture
def world(tmp_path, monkeypatch) -> World:
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    return World(tmp_path, monkeypatch)


def _places(world: World) -> dict[str, dict]:
    """Three microphone places: the direct sound moves a little, and the room's modes change."""
    out = {}
    for name, ms, turn in (("seat", 0.0, 1.0), ("left", 0.4, 0.7), ("right", -0.4, 1.25)):
        modes = lambda a, b, t=turn: ((31.0, 0.35, a * t), (47.0, 0.3, b / t))
        out[name] = {
            "irs": {
                0: sim.speaker_ir(8 + ms, 1, modes(0.4, 0.3)), 1: sim.speaker_ir(8 - ms, 1, modes(0.35, -0.3)), 8: np.zeros(1000), 9: np.zeros(1000),
                2: sim.speaker_ir(8 + ms, 1.0, modes(0.5, -0.4)), 3: sim.speaker_ir(8 - ms, 1.0, modes(0.45, 0.4)),
                10: sim.speaker_ir(10 - ms, 1.4, modes(0.5, -0.2)), 11: sim.speaker_ir(8.35 + ms, 1.4, modes(-0.5, 0.3)),
            },
            "rear": sim.speaker_ir(9.0, 0.7, modes(-0.6, 0.3)),
        }  # fmt: skip
    return out


def _use(world: World, place: dict) -> None:
    world.room.irs, world.room.rear_ir = place["irs"], place["rear"]


async def _measured(world: World, places: dict) -> sessions.Session:
    cfg = world.state.config_store.get()
    cfg.outputs[0].xo_highpass.freq = 60
    cfg.outputs[1].speaker_eq.right_delay_ms = 0.0
    world.state.config_store.save(cfg)
    world.s.set_calibration("*1000Hz\t-40.4\r\n\r\n" + "\r\n".join(f"{f}\t0.0" for f in (10, 20, 50, 100, 200, 500, 1000, 5000, 10000, 20000)), "flat.txt")  # the simulated microphone is flat
    s = await _started(world)
    for name, place in places.items():
        _use(world, place)
        world.s._rig_changed = True  # the simulated room is read when the player starts
        s.sweep(name)
        await world.done()
        assert s.stage == "ready", s.error
    await s.end()
    # The main speakers' sweeps, as REW would give them, on Hydra's time and level.
    unit = _unit(s, places["seat"])
    for name, place in places.items():
        s.mains[name] = {side: _heard(place["irs"][ch], cfg.outputs[0], unit, s.sweeps[name]["bus2_left"]) for ch, side in enumerate(("left", "right"))}
        s.meta.setdefault("mains_at", {})[name] = {**s._mains_now(cfg), "timing_ok": True}
    return s


def _heard(ir: np.ndarray, bus, unit: float, like: Impulse) -> Impulse:
    n = 1 << 18
    f = np.fft.rfftfreq(n, 1 / sim.RATE)
    h = np.fft.rfft(ir, n) * unit * opt.low_pass_response(f, bus.xo_lowpass)
    if bus.xo_highpass.enabled:
        p = bus.xo_highpass
        h *= (1j * f / p.freq) ** p.order * opt.crossover_response(f, p.kind, p.order, p.freq)
    return opt.resample(Impulse(np.fft.irfft(h, n), sim.RATE, 0.0), like.fs, like.t0, len(like.data))


def _unit(s: sessions.Session, place: dict) -> float:
    f, h = sw.spectrum(s.sweeps["seat"]["bus2_left"])
    use = (f > 30) & (f < 90)
    ir = place["irs"][2]
    true = np.array([np.sum(ir * np.exp(-2j * np.pi * x * np.arange(len(ir)) / sim.RATE)) for x in f[use]]) * opt.low_pass_response(f[use], sessions.plans.WIDE_LOW_PASS)
    return float(np.real(np.vdot(true, h[use]) / np.vdot(true, true)))


def _play(cfg: HydraConfig, tmp_path: Path, side: int) -> np.ndarray:
    """Every output channel's answer to one click on the left or right of streamed music."""
    conf = mc.build_multichannel_camilladsp_config(cfg, "input_a", capture_rate=sim.RATE)
    total = conf["devices"]["playback"]["channels"]
    conf["devices"] = {
        "samplerate": sim.RATE, "chunksize": 2048,
        "capture": {"type": "Stdin", "channels": 2, "format": "F64_LE"},
        "playback": {"type": "Stdout", "channels": total, "format": "F64_LE"},
    }  # fmt: skip
    conf["pipeline"] = [p for p in conf["pipeline"] if p.get("names") not in (["dsp_dither"], ["master_volume"])]  # the volume fades in at the start
    path = tmp_path / "play.yml"
    path.write_text(yaml.safe_dump(conf), encoding="utf-8")
    x = np.zeros((round(1.2 * sim.RATE), 2))
    x[0, side] = 1.0
    res = subprocess.run([sim.CAMILLA, str(path)], input=x.astype("<f8").tobytes(), capture_output=True, timeout=60, check=False)
    assert res.stdout, res.stderr[-2000:]
    return np.frombuffer(res.stdout, "<f8").reshape(-1, total)


def _top(grid: opt.Grid) -> int:
    return int(np.searchsorted(grid.f, 130.0))


def _at_seat(out: np.ndarray, place: dict, cfg: HydraConfig, unit: float, grid: opt.Grid) -> np.ndarray:
    n = 1 << 18
    mix = np.zeros(n // 2 + 1, complex)
    for ch, ir in place["irs"].items():
        mix += np.fft.rfft(out[:, ch], n) * np.fft.rfft(ir, n)
    f, d = np.fft.rfftfreq(n, 1 / sim.RATE), cfg.dba
    rear = np.fft.rfft((out[:, -2] + out[:, -1]) / 2, n) * np.fft.rfft(place["rear"], n) * opt.low_pass_response(f, sessions.plans.rear_low_pass(d))
    mix += rear * np.exp(-2j * np.pi * f * d.rear_delay_ms / 1000) * (-1 if d.polarity_inverted else 1) * 10 ** (d.absorption_trim_db / 20)
    y = np.fft.irfft(mix * unit, n)
    return np.array([np.sum(y * np.exp(-2j * np.pi * x * np.arange(n) / sim.RATE)) for x in grid.f[: _top(grid)]])


@needs_camilla
@pytest.mark.asyncio
async def test_from_the_sweeps_to_the_sound_at_the_seat(world, tmp_path) -> None:
    places = _places(world)
    s = await _measured(world, places)
    view = s.view()["mimo"]
    assert view["problem"] == "" and [p["id"] for p in view["places"] if p["done"] and not p["problem"]] == ["seat", "left", "right"]
    res = await asyncio.to_thread(s.mimo_find, ["bus2", "bus4", "rear"])
    assert res["then"]["unevenness"] < res["now"]["unevenness"] - 0.5
    assert res["untested"]["unevenness"] < res["now"]["unevenness"]
    assert all(db <= limit for db, limit in ((v, 0.05 if k == "rear" else 3.05) for k, v in res["drive_db"].items()))
    # What the search takes for today's filters is what plays today.
    grid, heard, sources, _t = s._mimo_input(s.cfg, ["bus2", "bus4", "rear"], ["seat"])
    for c in (0, 1):
        total = heard[0].fixed[c] + sum(heard[0].subs[x.id] * x.now[c] for x in sources)
        use = (grid.f > 15) & (grid.f < 150)
        assert np.abs(total - heard[0].now[c])[use].max() < 0.02 * np.abs(heard[0].now[c][use]).max()
    before = s.cfg
    assert not before.mimo.enabled and mimo_play.active(before, "input_a") is None  # finding changes nothing
    assert (await s.mimo_switch(True, sure=True))["ok"]
    cfg = s.cfg
    assert mimo_play.problem(cfg) == "" and mimo_play.active(cfg, "input_a") is not None

    # What is worked out against what really comes out of CamillaDSP and the room.
    unit, grid = _unit(s, places["seat"]), opt.Grid(12000)
    for now, wanted in ((before, "now"), (cfg, "then")):
        common = 10 ** (s._mains_db(now) / 20)
        for c, side in enumerate(("left", "right")):
            got = _at_seat(_play(now, tmp_path, c), places["seat"], now, unit, grid) / common
            spectrum = np.concatenate([got, np.zeros(len(grid.f) - len(got))])
            line = np.array(opt._curve(grid, [spectrum], *grid._smoothing(16.0, 200.0, per_octave=24)))
            use = [16 < x < 110 for x in res["curves"]["freqs_hz"]]
            assert np.abs(line - np.array(res["curves"][f"{wanted}_{side}"]))[use].max() < 0.2, (wanted, side)

    # Nothing clips: the loudest signal on any output with full-scale music on both sides at once.
    f = np.arange(5.0, 500.0, 1.0)
    turn = np.exp(-2j * np.pi * np.outer(f, np.arange(round(1.0 * sim.RATE)) / sim.RATE))
    both = [np.abs(turn @ _play(cfg, tmp_path, c)[: turn.shape[1]]) for c in (0, 1)]
    subs = [2, 3, 10, 11]
    assert (both[0] + both[1])[:, subs].max() <= 1.001

    # Filters that are not better at places they were not made for are not offered.
    kept = dict(s.settings["mimo"])
    s.settings["mimo"] = {**kept, "better": False, "made_at": "another"}
    with pytest.raises(sessions.Refused, match="does not offer"):
        await s.mimo_switch(True, sure=True)
    s.settings["mimo"] = kept

    # Back to the normal tuning, and on again without new filters.
    assert (await s.mimo_switch(False, sure=True))["ok"]  # it can be a little louder; the page asks first
    assert mc.build_multichannel_camilladsp_config(s.cfg, "input_a", capture_rate=sim.RATE) == mc.build_multichannel_camilladsp_config(before, "input_a", capture_rate=sim.RATE)
    await s.mimo_switch(True, sure=True)
    assert mimo_play.active(s.cfg, "input_a") is not None


# ------------------------------------------------------------------ when they must not play


def _with_filters(tmp_path: Path, used=("bus2", "bus4", "rear"), **over) -> HydraConfig:
    cfg = sim.settings(**over)
    path = tmp_path / "f.wav"
    path.write_bytes(b"x")
    rows = [(i, side) for i in used if i != "rear" for side in ("left", "right")] + ([("rear", "both")] if "rear" in used else [])
    cfg.mimo.filters = [{"output": i, "side": side, "left_path": str(path), "right_path": str(path), "peak_db": 2.0} for i, side in rows]
    cfg = HydraConfig.model_validate(cfg.model_dump())
    cfg.mimo.enabled, cfg.mimo.lead_ms = True, 30.0
    cfg.mimo.sound_id = mimo_play.sound_id(cfg, list(used))
    return cfg


@pytest.fixture
def tap(monkeypatch):
    monkeypatch.setattr(mc, "dba_tap_active", mc.dba_tap_wanted)


def test_the_filters_play_for_streamed_music_only(tmp_path, tap) -> None:
    cfg = _with_filters(tmp_path)
    c = mc.build_multichannel_camilladsp_config(cfg, "input_a", capture_rate=96000)
    assert mimo_play.MIXER in c["mixers"] and c["mixers"][mc.MIXER]["channels"]["out"] == 16 + 8
    assert c["filters"]["bus1_delay"]["parameters"]["delay"] == c["filters"]["bus3_delay"]["parameters"]["delay"] == 30.0
    for name in ("bus2_delay", "bus4_delay", "dba_delay", "bus2_spk_delay_r", "bus4_spk_delay_r"):
        assert name not in c["filters"]  # the time is in the filters
    assert c["filters"]["bus2_xo_lp"]["parameters"]["freq"] == 600.0
    assert "bus4_spk_low_cut" in c["filters"] and "bus4_spk_band_0" in c["filters"]  # what the speaker needs stays
    gains = {b: sum(c["filters"][f"{b}_{n}"]["parameters"]["gain"] for n in ("spk_headroom", "balance") if f"{b}_{n}" in c["filters"]) for b in ("bus1", "bus2", "bus3", "bus4", "dba")}
    assert max(gains.values()) - min(gains.values()) < 0.02 and gains["bus1"] <= -2.1  # the balance stays, nothing clips

    line = mc.build_multichannel_camilladsp_config(cfg, "input_b", capture_rate=96000)
    off = cfg.model_copy(deep=True)
    off.mimo.enabled = False
    assert line == mc.build_multichannel_camilladsp_config(off, "input_b", capture_rate=96000)
    assert not any(k.startswith("mimo") for k in line["filters"])


def _movies(cfg):
    cfg.profiles.enabled, cfg.profiles.active_id = True, "home_theater"


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda c: setattr(c.outputs[0].device, "latency_mode", "low"), "Standard latency"),
        (lambda c: setattr(c.outputs[3], "trim_db", -3.0), "changed"),
        (lambda c: setattr(c.outputs[0], "delay_ms", 1.0), "changed"),
        (lambda c: setattr(c.outputs[0].xo_highpass, "freq", 80.0), "changed"),
        (lambda c: setattr(c.outputs[3].speaker_eq.low_cut, "freq", 20.0), "changed"),
        (lambda c: setattr(c.outputs[1], "muted", True), "changed"),
        (lambda c: setattr(c.dba, "rear_delay_ms", 14.0), "changed"),
        (lambda c: setattr(c.dba, "rear_output_enabled", False), "changed"),
        (lambda c: setattr(c.multichannel, "input_a_rate", 48000), "96 kHz"),
        (lambda c: Path(c.mimo.filters[0].left_path).unlink(), "missing"),
        (_movies, None),
    ],
)
def test_a_change_brings_the_normal_tuning_back(tmp_path, tap, change, why) -> None:
    cfg = _with_filters(tmp_path)
    assert mimo_play.active(cfg, "input_a") is not None
    change(cfg)
    assert mimo_play.active(cfg, "input_a") is None
    assert why is None or why in mimo_play.problem(cfg)
    off = cfg.model_copy(deep=True)
    off.mimo.enabled = False
    assert mc.build_multichannel_camilladsp_config(cfg, "input_a", capture_rate=96000) == mc.build_multichannel_camilladsp_config(off, "input_a", capture_rate=96000)


def test_what_does_not_matter_does_not_stop_them(tmp_path, tap) -> None:
    """The volume, Room EQ, and what the filters replace."""
    cfg = _with_filters(tmp_path)
    cfg.volume.current_volume = 12
    cfg.outputs[1].xo_lowpass.freq = 90
    cfg.outputs[3].speaker_eq.right_delay_ms = 3.0
    assert mimo_play.active(cfg, "input_a") is not None


def test_the_rear_sub_alone(tmp_path, tap) -> None:
    cfg = _with_filters(tmp_path, used=("rear",))
    c = mc.build_multichannel_camilladsp_config(cfg, "input_a", capture_rate=96000)
    assert mimo_play.MIXER not in c["mixers"] and {k for k in c["filters"] if k.startswith("mimo")} == {"mimo_rear_from_left", "mimo_rear_from_right"}
    steps = {tuple(p["channels"]): p["names"] for p in c["pipeline"] if p.get("names", [""])[0].startswith("mimo")}
    assert steps == {(14,): ["mimo_rear_from_left"], (15,): ["mimo_rear_from_right"]}
    assert c["filters"]["bus2_delay"]["parameters"]["delay"] == 30.0 and c["filters"]["bus4_xo_lp"]["parameters"]["freq"] == 65.0
    # The other way round: only front subs filtered, so the rear waits with the main speakers.
    c = mc.build_multichannel_camilladsp_config(_with_filters(tmp_path, used=("bus2",)), "input_a", capture_rate=96000)
    assert c["filters"]["dba_delay"]["parameters"]["delay"] == 30.0


def test_the_measuring_setup_never_plays_the_filters(tmp_path, tap, monkeypatch) -> None:
    monkeypatch.setattr(sessions.interfaces, "identify", lambda dev: sessions.interfaces.CATALOG[0])
    cfg = _with_filters(tmp_path)
    p = sessions.plans.make(cfg)
    for as_set in (False, True):
        c = sessions.plans.test_config(cfg, p, as_set)
        assert not any(k.startswith("mimo") for k in (*c["filters"], *c["mixers"]))
        assert c["filters"]["bus4_xo_lp"]["parameters"]["freq"] == (65.0 if as_set else 600.0)
        assert "bus4_spk_low_cut" in c["filters"]


# ------------------------------------------------------------------ the solver


def _room(places: int = 3) -> tuple[opt.Grid, list[mimo.Place], list[mimo.Source]]:
    grid = opt.Grid(12000)
    f, rng = grid.f, np.random.default_rng(5)
    cross = CrossoverFilter(enabled=True, order=4, freq=60.0)
    low, wide = opt.low_pass_response(f, cross), opt.low_pass_response(f, sessions.plans.WIDE_LOW_PASS)
    high, plain, none = (1j * f / 60) ** 4 * low, low / wide, np.zeros(len(f), complex)

    def heard(ms: float, i: int) -> np.ndarray:
        h = np.exp(-2j * np.pi * f * ms / 1000)
        for mode, width in ((28.0, 0.8), (43.0, 0.9), (61.0, 1.2), (97.0, 2.0)):
            h = h * (1 + rng.uniform(-0.8, 0.8) * 1j * f * width / (mode**2 - f**2 + 1j * f * width))
        return h

    out = []
    for i in range(places):
        mains = (heard(9 + i * 0.3, i) * high, heard(9 - i * 0.3, i) * high)
        subs = {"L": heard(9 + i * 0.3, i) * wide, "R": heard(9 - i * 0.3, i) * wide, "M": heard(8, i) * wide}
        now = tuple(mains[c] + (subs[s] + 0.5 * subs["M"]) * plain for c, s in enumerate("LR"))
        out.append(mimo.Place(str(i), 1.0, subs, mains, mains, now))
    return grid, out, [
        mimo.Source("L", 1, 0, "left", now=np.array([plain, none])),
        mimo.Source("R", 0, 1, "right", now=np.array([none, plain])),
        mimo.Source("M", 0.5, 0.5, boost_db=0.0, now=np.array([plain, plain]) / 2),
    ]


@pytest.mark.parametrize("lead", [10.0, 30.0])
def test_filters_stay_inside_their_limits(lead) -> None:
    grid, places, sources = _room()
    res = mimo.solve(grid, places, sources, lead)
    f = np.arange(20.0, 400.0, 1.0)
    h = {s.id: np.abs(mimo.response(res, s.id, f)) for s in sources}
    for s in sources:
        assert 20 * np.log10(h[s.id].sum(axis=0).max() / (s.left + s.right)) < s.boost_db + 0.1
    up = f > 100
    assert h["M"][:, up].max() < 0.05  # a mono sub is not heard where it could be located
    assert h["L"][1, up].max() < 0.05 and h["R"][0, up].max() < 0.05  # right music stays out of the left sub
    assert max(x[:, f > 170].max() for x in h.values()) < 0.05
    assert h["L"][0, (f > 80) & (f < 110)].max() > 0.3  # its own side may still play there
    assert res.report["then"]["unevenness"] < res.report["now"]["unevenness"]
    assert res.report["early_db"]["then"] < -15


def test_the_file_is_the_filter() -> None:
    grid, places, sources = _room(1)
    res = mimo.solve(grid, places, sources, 15.0)
    wav = mimo.render(res, "M", 96000)
    assert np.abs(wav[:, 0]).max() < 1e-3 * np.abs(wav).max() and res.report["untested"] is None  # it starts from silence, so nothing is cut off
    f = np.array([22.0, 45.0, 71.0, 120.0])
    out = wav @ np.exp(-2j * np.pi * np.outer(np.arange(wav.shape[1]) / 96000, f))
    assert np.abs(out - mimo.response(res, "M", f)).max() < 2e-3 * np.abs(mimo.response(res, "M", f)).max() + 1e-4


def test_the_search_knows_which_way_is_better() -> None:
    """The slope it follows is the real one, limits and early bass included."""
    grid, places, sources = _room(2)
    problem = mimo._Problem(grid, places, sources, 20.0, 0.0, 0.06)
    rng = np.random.default_rng(1)
    for size in (1e-4, 3e-3):
        x = problem.start + rng.normal(0, size, problem.start.shape)
        way = rng.normal(size=x.shape)
        _value, slope = problem.score(x, problem.start)
        step = 1e-7
        real = (problem.score(x + step * way, problem.start)[0] - problem.score(x - step * way, problem.start)[0]) / (2 * step)
        assert real == pytest.approx(float(np.sum(slope * way)), rel=2e-3)


def test_it_begins_with_the_sound_of_today() -> None:
    grid, places, sources = _room(1)
    problem = mimo._Problem(grid, places, sources, 30.0, 0.0, 0.06)
    heard = problem.heard(grid.f, places[0], {s.id: t for s, t in zip(sources, problem.start, strict=True)})
    use = (grid.f > 22) & (grid.f < 55)  # above, the shared subs already fade out
    for a, b in zip(heard, places[0].now, strict=True):
        assert np.sum(np.abs(a - b)[use] ** 2) < 0.01 * np.sum(np.abs(b[use]) ** 2)


def test_it_keeps_the_level_and_does_not_let_the_bass_ring() -> None:
    grid, places, sources = _room(3)
    rep = mimo.solve(grid, places, sources, 30.0).report
    assert abs(rep["then"]["level_db"] - rep["now"]["level_db"]) < 1.5
    assert rep["then"]["late_db"] < rep["now"]["late_db"] + 0.5
    c = rep["curves"]
    for i, x in enumerate(c["freqs_hz"]):  # below the music, no sub is pushed for nothing
        if x < 19:
            assert max(c["then_left"][i], c["then_right"][i]) < max(c["now_left"][i], c["now_right"][i]) + 4
    assert rep["better"] is (mimo.rating(rep["untested"]) < mimo.rating(rep["now"]) - mimo.BETTER)
    assert mimo.solve(grid, places[:1], sources, 30.0).report["better"] is None  # one place: it cannot be tested


def test_audio_path_and_backup_know_the_filters(tmp_path, tap, monkeypatch) -> None:
    from app.audio import path_view
    from app.config import ConfigStore
    from app.system import backup

    cfg = _with_filters(tmp_path)
    sub = path_view._local_output(cfg, cfg.outputs[1], {}, False)
    woofer = path_view._local_output(cfg, cfg.outputs[0], {}, False)
    assert "MIMO-EQ" in str(sub["input_a"]["rows"]) and "30 ms later" in str(woofer["input_a"]["rows"])
    assert "MIMO-EQ" not in str(sub["input_b"]["rows"]) + str(woofer["input_b"]["rows"])

    home = tmp_path / "box"
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(home / "config.json"))
    (home / "impulses").mkdir(parents=True)
    for i, f in enumerate(cfg.mimo.filters):
        for side in ("left_path", "right_path"):
            path = home / "impulses" / f"mimo_{i}_{side}.wav"
            path.write_bytes(b"x")
            setattr(f, side, str(path))
    store = ConfigStore(home / "config.json")
    store.save(cfg)
    data = next(x for x in backup.create_backup_bytes(store, "test") if isinstance(x, bytes))
    other = tmp_path / "other"
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(other / "config.json"))
    other.mkdir()
    new = ConfigStore(other / "config.json")
    assert backup.restore_backup_bytes(data, new, "test")["ok"]
    back = new.get()
    assert back.mimo.enabled and all(Path(f.left_path).parent == other / "impulses" for f in back.mimo.filters)
    assert mimo_play.problem(back) == ""
