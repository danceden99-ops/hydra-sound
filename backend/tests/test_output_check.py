"""The output checker (app/output): every example system passes, and a setup that was broken on purpose is caught."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import random
import socket
import subprocess
import time
from pathlib import Path

import dsp_systems as systems
import measure_sim as sim
import numpy as np
import pytest
import websockets
import yaml
from app.audio import camilladsp as cdsp
from app.audio import interfaces
from app.audio import multichannel as mc
from app.config import EQBand, HydraConfig
from app.measure import plan as plan_mod
from app.output import checker, engine, watch


@pytest.fixture
def bench(tmp_path, monkeypatch):
    watch.WATCH.forget()
    yield systems.Bench(tmp_path, monkeypatch)
    watch.WATCH.forget()


def mimo(folder) -> HydraConfig:
    cfg = systems.mimo(folder)
    for f in cfg.mimo.filters:
        f.peak_db = 22.0  # what these made-up filters really add; the example says less
    return cfg


SYSTEMS = {
    "plain": lambda d: systems.plain(),
    "planned": systems.two_16i16,
    "planned, no EQ": lambda d: systems.two_16i16(d, room=False),
    "mimo": mimo,
    "dba master": systems.dba_master,
    "network subs": systems.with_network_subs,
    "interface as DAC": systems.interface_as_dac,
    "rear": lambda d: systems.rear_box(),
    "rear, stereo": lambda d: systems.rear_box(stereo_dba=True, rear_limiter_enabled=False),
}


def facts_of(check) -> checker.Facts:
    return checker.Facts(check.cfg, check.kind, check.limit_db, "input_a", check.mimo, check.tap)


def found(bench, cfg, change=None) -> list[checker.Finding]:
    check = bench.check(cfg, change=systems.edit(change) if change else None)
    return checker.check(check.path.source, facts_of(check))


@pytest.mark.parametrize("name", SYSTEMS)
def test_the_example_systems_are_safe(bench, tmp_path, name) -> None:
    assert found(bench, SYSTEMS[name](tmp_path)) == []


def test_eq_that_lowers_or_raises_a_lot_is_no_alarm(bench, tmp_path) -> None:
    cfg = systems.two_16i16(tmp_path, room=False)
    cfg.outputs[2].speaker_eq = systems.SpeakerEQ(enabled=True, bands=[EQBand(freq=200, gain=2.5, q=1), EQBand(freq=400, gain=1.5, q=1), EQBand(type="HighShelf", freq=5000, gain=-6, q=0.7)])
    cfg.outputs[3].speaker_eq = systems.speaker_eq()
    assert found(bench, cfg) == []


def test_the_filters_are_read_as_camilladsp_plays_them() -> None:
    """The size of each filter in the middle of its slope, from CamillaDSP's formulas."""
    f = lambda kind, **p: {"type": kind, "parameters": p}
    size = {
        "lr": f("BiquadCombo", type="LinkwitzRileyHighpass", freq=1000, order=4),
        "bw": f("BiquadCombo", type="ButterworthLowpass", freq=1000, order=3),
        "peak": f("Biquad", type="Peaking", freq=1000, gain=6.0, q=2),
        "half": f("Gain", gain=0.5, scale="linear"),
        "off": f("Gain", gain=0, mute=True),
    }
    want = {"lr": -6.02, "bw": -3.01, "peak": 6.0, "half": -6.02}
    for name, db in want.items():
        s = checker.read(_two(size, [name]))
        k = int(abs(s.f - 1000).argmin())
        assert checker._db(s.size[0][k]) == pytest.approx(db, abs=0.15), name
    assert not checker.read(_two(size, ["off"])).size.any()


@pytest.mark.parametrize("name", SYSTEMS)
def test_the_checker_reads_a_setup_as_the_real_camilladsp_plays_it(bench, tmp_path, name) -> None:
    check = bench.check(SYSTEMS[name](tmp_path), change=systems.edit(lambda c: (_drop("dsp_dither")(c), _drop("output_dither")(c))))
    level = 10 ** (-20 / 20) if check.kind == "rear" else 0.9  # below the rear limiter
    for side in (0, 1):
        x = np.zeros((96000 * 2, 2))
        x[0, side] = level
        out = check.path.play(x, 96000, volume=check.loudest, limit_db=check.limit_db, fmt="S32_LE")
        conf = yaml.safe_load(check.path.source)
        if not isinstance(conf["devices"]["samplerate"], int):
            conf["devices"]["samplerate"] = 96000
        s = checker.read(conf)
        for ch in range(out.channels):
            y = out[ch]
            n = -(-len(y) // out.rate) * out.rate
            got = np.abs(np.fft.rfft(y, n))[s.f * (n // out.rate)] / level
            want = np.abs(s.h[ch, side]) * 10 ** ((s.limit[ch] or 0.0) / 20)
            loud = (want > 10 ** (-70 / 20)) & (want > want.max() * 10 ** (-40 / 20)) & (s.f < 12000)
            if loud.any():
                assert np.abs(20 * np.log10(got[loud] / want[loud])).max() < 0.35, f"{name}, channel {ch + 1}"
            else:
                assert got.max() < 10 ** (-60 / 20)


@pytest.mark.parametrize("name", ["planned", "mimo", "rear"])
def test_a_running_setup_reads_the_same(bench, tmp_path, name) -> None:
    """An EQ change while playing sends back what the running CamillaDSP answers, which is written in another way."""
    check = bench.check(SYSTEMS[name](tmp_path))
    conf = yaml.safe_load(check.path.source)
    want = checker.read(conf)
    conf["devices"]["capture"].update(channels=2, format="S32_LE")
    if "capture_samplerate" in conf["devices"]:
        conf["devices"]["capture_samplerate"] = conf["devices"]["samplerate"]
    conf["devices"]["playback"] = {"type": "File", "filename": "/dev/null", "format": "S32_LE", "channels": len(want.h)}
    path = tmp_path / "running.yml"
    path.write_text(yaml.safe_dump(conf), encoding="utf-8")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([bench.camilla, "-p", str(port), str(path)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    async def ask() -> dict:
        for _ in range(100):
            try:
                async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                    return json.loads(await engine._ws_call(ws, "GetConfigJson"))
            except (OSError, engine.HotSwapError):
                await asyncio.sleep(0.05)
        raise AssertionError("CamillaDSP does not answer")

    try:
        active = asyncio.run(ask())
    finally:
        proc.kill()
        proc.wait()
    assert active and "null" in json.dumps(active)
    active["devices"]["playback"]["device"] = want.device
    got = checker.read(active)
    assert np.allclose(got.h, want.h, atol=1e-6) and got.limit == want.limit and got.ceiling == want.ceiling
    assert checker.check(active, facts_of(check)) == []


def _anything(rnd: random.Random, folder: Path) -> HydraConfig:
    """A system with settings the pages allow, however odd."""
    cfg = systems.two_16i16(folder, room=False)
    pick = lambda low, high: round(rnd.uniform(low, high), 2)
    def band() -> EQBand:
        kind = rnd.choice(["Peaking", "Peaking", "LowShelf", "HighShelf"])
        shelf = kind != "Peaking"  # a shelf with a high Q has a hump that Hydra's headroom does not know: that alarm is right
        low = 40 if shelf else 20
        return EQBand(type=kind, freq=round(math.exp(pick(math.log(low), math.log(16000)))), gain=pick(-12, 6), q=pick(0.4, 0.7 if shelf else 8), channel=rnd.choice(["both", "both", "left", "right"]), enabled=rnd.random() < 0.9)
    cfg.volume.max_volume = rnd.randint(5, 100)
    cfg.volume.current_volume = rnd.randint(0, cfg.volume.max_volume)
    cfg.volume.curve = rnd.choice(["logarithmic", "linear"])
    cfg.volume.mode = rnd.choice(["software", "software", "software", "disabled"])
    cfg.eq_presets = [systems.preset(folder, bands=[band() for _ in range(rnd.randint(0, 8))], left_delay_ms=pick(0, 5))]
    for b in cfg.outputs:
        b.eq_enabled, b.eq_preset_id = rnd.random() < 0.5, "room"
        b.trim_db, b.delay_ms, b.muted = -pick(0, 30) if rnd.random() < 0.6 else 0.0, pick(0, 20), rnd.random() < 0.1
        b.mono, b.polarity_inverted = rnd.random() < 0.3, rnd.random() < 0.3
        for f in (b.xo_highpass, b.xo_lowpass):
            if rnd.random() < 0.3:
                f.enabled = rnd.random() < 0.7
            f.kind, f.order = rnd.choice([("LinkwitzRiley", 2), ("LinkwitzRiley", 4), ("LinkwitzRiley", 8), ("Butterworth", 2), ("Butterworth", 3), ("Butterworth", 4)])
        if rnd.random() < 0.5:
            b.speaker_eq = systems.SpeakerEQ(enabled=rnd.random() < 0.8, require_low_cut=rnd.random() < 0.3, low_cut={"enabled": rnd.random() < 0.7, "kind": "Butterworth", "order": rnd.choice([2, 3, 4]), "freq": pick(10, 60)}, bands=[band() for _ in range(rnd.randint(0, 5))])
    if rnd.random() < 0.3:
        cfg.multichannel.matrix["input_a"] = rnd.sample([b.id for b in cfg.outputs], rnd.randint(1, 4))
    return HydraConfig.model_validate(cfg.model_dump())


@pytest.mark.parametrize("seed", range(40))
def test_odd_but_allowed_settings_are_no_alarm(bench, tmp_path, seed) -> None:
    cfg = _anything(random.Random(seed), tmp_path)
    if cfg.volume.mode == "disabled":
        cfg.volume.usb_disabled_confirmed = True
    assert found(bench, cfg) == []


def _two(filters: dict, names: list[str]) -> dict:
    return {
        "devices": {"samplerate": 96000, "capture": {"type": "Stdin", "channels": 2}, "playback": {"channels": 2, "device": "hw:1,0"}},
        "filters": filters, "pipeline": [{"type": "Filter", "channels": [0, 1], "names": names}],
    }  # fmt: skip


def test_a_hump_that_the_headroom_does_not_cover_is_caught(bench, tmp_path) -> None:
    """Only cuts, but a shelf with a high Q rises next to its slope. Hydra takes off nothing for it."""
    cfg = systems.two_16i16(tmp_path, room=False)
    cfg.outputs[0].speaker_eq = systems.SpeakerEQ(enabled=True, bands=[EQBand(type="LowShelf", freq=200, gain=-12, q=7), EQBand(type="HighShelf", freq=1200, gain=-12, q=7)])
    assert {f.rule for f in found(bench, cfg)} == {"boost"}


# ---------------------------------------------------------------- broken on purpose
def _drop(name):
    def change(conf):
        for step in conf["pipeline"]:
            if "names" in step:
                step["names"] = [n for n in step["names"] if n != name]
    return change


def _filter(name, **values):
    return lambda conf: conf["filters"][name]["parameters"].update(values)


def _swap_two_outputs(conf) -> None:
    """The woofers get what is meant for the tweeters, and the other way round."""
    for row in conf["mixers"][mc.MIXER]["mapping"]:
        row["dest"] = {0: 8, 1: 9, 8: 0, 9: 1}.get(row["dest"], row["dest"])
    for step in conf["pipeline"]:
        if step["type"] == "Filter" and len(step["channels"]) <= 2:
            step["channels"] = [{0: 8, 1: 9, 8: 0, 9: 1}.get(c, c) for c in step["channels"]]


def _extra_output(conf) -> None:
    conf["mixers"][mc.MIXER]["mapping"].append({"dest": 5, "sources": [{"channel": 0, "gain": -30.0, "inverted": False}]})


def _other_input(conf) -> None:
    row = next(r for r in conf["mixers"][mc.MIXER]["mapping"] if r["dest"] == 8)
    row["sources"].append({"channel": 1, "gain": 12.0, "inverted": False})


def _boost_after(conf) -> None:
    conf["filters"]["loud"] = {"type": "Gain", "parameters": {"gain": 9.0}}
    conf["pipeline"].append({"type": "Filter", "channels": [8, 9], "names": ["loud"]})


BROKEN = {
    "no volume control": (_drop("master_volume"), "volume", "does not pass the volume control"),
    "limit too high": (_filter("master_volume", limit=0.0), "volume", "louder than the maximum volume"),
    "no limit": (lambda c: c["filters"]["master_volume"]["parameters"].pop("limit"), "volume", "louder than the maximum volume"),
    "another fader": (_filter("master_volume", fader="Aux2"), "volume", "does not pass the volume control"),
    "tweeter without high-pass": (_drop("bus3_xo_hp"), "filters", "its high-pass is missing"),
    "tweeter crossed too low": (_filter("bus3_xo_hp", freq=60.0), "filters", "its high-pass is missing"),
    "tweeter an octave too low": (_filter("bus3_xo_hp", freq=1200.0), "filters", "louder than set"),
    "tweeter step switched off": (lambda c: [s.update(bypassed=True) for s in c["pipeline"] if "bus3_xo_hp" in s.get("names", [])], "filters", "its high-pass is missing"),
    "woofers and tweeters swapped": (_swap_two_outputs, "filters", "its high-pass is missing"),
    "sub without low-pass": (_drop("bus2_xo_lp"), "filters", "low-pass is missing"),
    "sound on an unused output": (_extra_output, "silent", "Channel 6 plays, but must be silent: no speaker is set on it"),
    "wrong input added": (_other_input, "boost", "is raised by"),
    "gain after everything": (_boost_after, "boost", "is raised by"),
    "one output 4 dB up": (_filter("bus2_trim", gain=-0.5), "level", "4.0 dB louder than set"),
    "another sound card": (lambda c: c["devices"]["playback"].update(device="hw:0,0"), "device", "plays to hw:0,0"),
    "unknown filter": (lambda c: c["filters"]["bus1_xo_hp"].update(type="Magic"), "unreadable", "does not know"),
    "filter missing": (lambda c: c["filters"].pop("bus1_xo_hp"), "unreadable", "makes no sense"),
}


@pytest.mark.parametrize("name", BROKEN)
def test_a_broken_setup_is_caught(bench, tmp_path, name) -> None:
    change, rule, says = BROKEN[name]
    cfg = systems.two_16i16(tmp_path, room=False)
    cfg.system.node_role, cfg.dba.enabled = "standalone", False  # else all channels are taken
    out = found(bench, cfg, change)
    assert any(f.rule == rule and says in f.text for f in out), out


def test_a_muted_output_that_plays_is_caught(bench, tmp_path) -> None:
    cfg = systems.with_network_subs(tmp_path)
    out = found(bench, cfg, _filter("bus3_trim", mute=False))
    assert {f.rule for f in out} == {"silent"} and "Tweeter" in out[0].text


def test_a_protected_output_that_plays_is_caught(bench, tmp_path) -> None:
    """The builder leaves a tweeter without high-pass out. If it did not, the checker says so."""
    cfg = systems.two_16i16(tmp_path, room=False)
    good = bench.check(cfg)
    bad = cfg.model_copy(deep=True)
    bad.outputs[2].xo_highpass.enabled = False
    out = checker.check(good.path.source, checker.Facts(bad, "multichannel", good.limit_db, tap=good.tap))
    assert out and all(f.rule == "silent" and "no high-pass filter" in f.text for f in out)


def test_a_lost_low_cut_is_caught(bench, tmp_path) -> None:
    cfg = systems.two_16i16(tmp_path, room=False)
    cfg.outputs[3].speaker_eq = systems.speaker_eq()
    out = found(bench, cfg, _drop("bus4_spk_low_cut"))
    assert out and all(f.rule in ("filters", "boost") for f in out)
    assert any("low cut is missing" in f.text for f in out)


def test_the_rear_box(bench) -> None:
    assert "low-pass" in found(bench, systems.rear_box(lowpass_slope=24), _drop("dba_lpf_0"))[0].text
    assert found(bench, systems.rear_box(), _filter("dba_trim_polarity", gain=9.0))[0].rule == "boost"
    assert found(bench, systems.rear_box(), _drop("dba_master_volume"))[0].rule == "volume"


def test_the_volume_a_stream_starts_with() -> None:
    assert checker.check_start(-10.9, False, -10.86) == []
    assert checker.check_start(0.0, True, -10.86) == []
    assert checker.check_start(0.0, False, None) == []
    assert checker.check_start(0.0, False, -10.86)[0].rule == "start"


def test_straight_to_the_dac() -> None:
    cfg = HydraConfig()
    cfg.volume.mode = "hardware"
    assert checker.check_bypass(cfg) == []
    cfg.outputs[0].speaker_eq = systems.speaker_eq()
    assert "low cut" in checker.check_bypass(cfg)[0].text
    assert "software" in checker.check_bypass(systems.plain())[0].text


# ---------------------------------------------------------------- Subwoofer Tuning
def _measured(cfg, conf, plan):
    watch.measure(conf, cfg, plan)
    watch.WATCH.wait()
    return next(r for r in watch.WATCH.results() if r.place == "measure").findings


def test_the_test_setup_of_subwoofer_tuning(bench, monkeypatch) -> None:
    monkeypatch.setattr(mc, "dba_tap_active", mc.dba_tap_wanted)
    monkeypatch.setattr(interfaces, "identify", lambda dev: interfaces.CATALOG[0])
    cfg = sim.settings()
    cfg.outputs[3].speaker_eq = systems.speaker_eq()
    plan = plan_mod.make(cfg)
    conf = plan_mod.test_config(cfg, plan)
    assert _measured(cfg, conf, plan) == []
    assert _measured(cfg, plan_mod.test_config(cfg, plan, as_set=True), plan) == []

    loud = copy.deepcopy(conf)
    loud["filters"]["measure_ceiling"]["parameters"]["clip_limit"] = 0.0
    assert all("no test limiter" in f.text for f in _measured(cfg, loud, plan))
    main = copy.deepcopy(conf)
    tweeter = next(ch for ch, name in plan.protected.items() if "weeter" in name)
    main["mixers"][mc.MIXER]["mapping"].append({"dest": tweeter, "sources": [{"channel": 2, "gain": 0.0, "inverted": False}]})
    assert "would play during the test" in _measured(cfg, main, plan)[0].text
    uncut = copy.deepcopy(conf)
    _drop("bus4_spk_low_cut")(uncut)
    assert any("lost its low cut" in f.text for f in _measured(cfg, uncut, plan))


# ---------------------------------------------------------------- report only
def _use(monkeypatch, cfg) -> engine.CamillaDSPManager:
    monkeypatch.setattr(cdsp, "_config_provider", lambda: cfg)
    manager = engine.CamillaDSPManager()
    monkeypatch.setattr(manager, "_write_asound_conf", lambda *a: None)
    return manager


def test_every_new_template_is_checked_and_only_reported(bench, tmp_path, monkeypatch, caplog) -> None:
    cfg = systems.two_16i16(tmp_path, room=False)
    cfg.system.node_role, cfg.dba.enabled = "standalone", False
    manager = _use(monkeypatch, cfg)
    caplog.set_level(logging.INFO, "app.output_check")
    manager.configure_alsa_cdsp(cfg.audio, cfg.volume, eq_cfg=cfg.eq)
    watch.WATCH.wait()
    good = {r.place: r for r in watch.WATCH.results()}
    assert good["players"].ok and good["start"].ok
    assert "[output check] Players: safe" in caplog.text

    real = manager.render_cdsp_template
    broken = systems.edit(_drop("bus3_xo_hp"))
    monkeypatch.setattr(manager, "render_cdsp_template", lambda *a, **k: broken(real(*a, **k)))
    caplog.clear()
    for _ in range(3):
        manager.configure_alsa_cdsp(cfg.audio, cfg.volume, eq_cfg=cfg.eq)
    watch.WATCH.wait()
    now = next(r for r in watch.WATCH.results() if r.place == "players")
    assert not now.ok and now.checked == 4 and now.unsafe == 3
    assert "its high-pass is missing" in caplog.text and "Report only" in caplog.text
    assert caplog.text.count("Report only") == 2, "left and right, once each and not for every new template"
    assert manager.template_path.read_text(encoding="utf-8") == broken(real(cfg.audio, cfg.volume, eq_cfg=cfg.eq)), "nothing is changed yet"
    head = "\n".join(watch.header_lines())
    assert "Players: UNSAFE" in head and "its high-pass is missing" in head and all(line.startswith("#") for line in head.splitlines())
    json.dumps(watch.view())


def test_the_rear_box_and_a_live_change_are_checked(bench, monkeypatch) -> None:
    cfg = systems.rear_box()
    monkeypatch.setattr(cdsp, "_config_provider", lambda: cfg)
    engine.prepare_rear_engine(cfg, 96000, 1024)
    watch.WATCH.wait()
    assert [r.place for r in watch.WATCH.results() if r.ok] == ["rear"]


@pytest.mark.parametrize("lfe", [False, True])
def test_the_line_input_is_checked(bench, tmp_path, monkeypatch, lfe) -> None:
    cfg = systems.two_16i16(tmp_path)
    cfg.multichannel.matrix["input_b"] = [b.id for b in cfg.outputs]
    if lfe:
        cfg.outputs[1].lfe = True
        cfg.outputs[1].speaker_eq = systems.speaker_eq()
    monkeypatch.setattr(mc, "dba_tap_active", mc.dba_tap_wanted)
    monkeypatch.setattr(mc, "lfe_channel", lambda *a: 4 if lfe else None)
    monkeypatch.setattr(cdsp, "capture_channels", lambda *a: 14)
    monkeypatch.setattr(engine, "write_output_pcm_conf", lambda *a: None)
    manager = _use(monkeypatch, cfg)
    monkeypatch.setattr(manager, "_launch_camilla_process", lambda *a, **k: True)
    assert manager.start_bridge(cfg.audio, cfg.volume, "hw:1,0", 96000, capture_first=2)
    watch.WATCH.wait()
    line = next(r for r in watch.WATCH.results() if r.place == "line")
    assert line.ok, (line.findings, line.error)


def test_a_fault_in_the_checker_stops_nothing(bench, monkeypatch, caplog) -> None:
    cfg = systems.plain()
    manager = _use(monkeypatch, cfg)
    monkeypatch.setattr(checker, "check", lambda *a: 1 / 0)
    manager.configure_alsa_cdsp(cfg.audio, cfg.volume, eq_cfg=cfg.eq)
    monkeypatch.setattr(watch, "facts", lambda *a, **k: 1 / 0)
    manager.configure_alsa_cdsp(cfg.audio, cfg.volume, eq_cfg=cfg.eq)
    watch.WATCH.wait()
    assert manager.template_path.is_file() and "could not be checked" in caplog.text
    assert "Not checked" not in "".join(watch.header_lines()) and "could not be checked" in "\n".join(watch.header_lines())


def test_the_caller_does_not_wait(bench, tmp_path, monkeypatch) -> None:
    cfg = systems.plain()
    monkeypatch.setattr(checker, "check", lambda *a: time.sleep(0.5) or [])
    t0 = time.monotonic()
    for _ in range(watch.PENDING + 4):
        watch.setup("players", {}, cfg)
    assert time.monotonic() - t0 < 0.4
    assert len(watch.WATCH._jobs) <= watch.PENDING + 1


def test_the_checker_does_not_use_the_builders() -> None:
    text = Path(checker.__file__).read_text(encoding="utf-8")
    assert "app.audio" not in text and [line for line in text.splitlines() if line.startswith("from app")] == [
        "from app.config import CrossoverFilter, HydraConfig",
        "from app.system import dsp_expected",
    ]
