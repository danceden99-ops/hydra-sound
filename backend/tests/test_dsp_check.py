"""The Audio Path Check with the real CamillaDSP and the real start script: healthy systems pass, and every check
finds the fault it is there for."""

from __future__ import annotations

import os
import shutil

import dsp_systems as systems
import measure_sim as sim
import pytest
from app.config import EQBand
from dsp_systems import Bench, edit

pytestmark = pytest.mark.skipif(not (sim.CAMILLA or shutil.which(os.environ.get("CAMILLADSP_BIN", ""))), reason="camilladsp is not installed")


@pytest.fixture
def bench(tmp_path, monkeypatch) -> Bench:
    return Bench(tmp_path, monkeypatch)


def _lines(report) -> str:
    return "\n".join(f"{c.grade} {c.name}: {c.text}" for c in report.checks)


def _room(cfg, preset, bus: int = 0):
    cfg.eq_presets = [preset]
    cfg.outputs[bus].eq_enabled, cfg.outputs[bus].eq_preset_id = True, preset.id
    return cfg


def _hsu(tmp_path):
    cfg = _room(systems.plain(max_volume=100), systems.preset(tmp_path))
    cfg.outputs[0].mono, cfg.outputs[0].speaker_eq = True, systems.speaker_eq()
    return cfg


def _hardware(tmp_path):
    cfg = _room(systems.plain(), systems.preset(tmp_path))
    cfg.volume.mode = "hardware"
    return cfg


def _latency(cfg):
    cfg.audio.latency_mode = "lowest"
    return cfg


def _converted(bits: int = 24):
    cfg = systems.plain(max_volume=100)
    cfg.audio.resample_enabled, cfg.audio.resample_rate, cfg.audio.resample_bit_depth = True, 96000, bits
    return cfg


HEALTHY = {
    "software volume": lambda t: systems.plain(),
    "room and speaker EQ, mono, full volume": _hsu,
    "FIR": lambda t: _room(systems.plain(), systems.with_fir(t)),
    "conversion, 16 bits": lambda t: _converted(16),
    "two 16i16s with crossovers": systems.two_16i16,
    "MIMO-EQ": systems.mimo,
    "a DBA Master with a FIR": systems.dba_master,
    "outputs on the network": systems.with_network_subs,
    "a 16i16 as a plain DAC": systems.interface_as_dac,
    "hardware volume and EQ": lambda t: _hardware(t),
    "lowest latency": lambda t: _latency(systems.two_16i16(t, room=False)),
    "rear box": lambda t: systems.rear_box(),
    "rear box, stereo": lambda t: systems.rear_box(stereo_dba=True, lowpass_slope=48, rear_limiter_enabled=False),
    "rear box, 12 dB": lambda t: systems.rear_box(lowpass_slope=12, subsonic_hpf_enabled=False, polarity_inverted=False, rear_limiter_db=-12.0),
}


@pytest.mark.parametrize("name", HEALTHY)
def test_healthy_systems_pass(bench, tmp_path, name) -> None:
    report = bench.run(HEALTHY[name](tmp_path))
    assert report.grade == "pass", _lines(report)
    wanted = {"program", "routing", "response", "level", "volume", "polarity", "delay", "noise", "clipping", "loud", "start"}
    assert wanted - ({"start"} if name.startswith("hardware") else set()) <= {c.id for c in report.checks}
    assert not list(tmp_path.glob("run/*"))  # nothing is left behind


@pytest.mark.parametrize("fmt", ["S16_LE", "S24_3_LE", "S24_4_LE", "S32_LE"])
def test_every_output_format(bench, tmp_path, fmt) -> None:
    cfg = systems.two_16i16(tmp_path, room=False)
    cfg.multichannel.output_format = fmt
    report = bench.run(cfg, rates=(96000,))
    assert report.grade == "pass", _lines(report)
    assert ("like 16" if fmt == "S16_LE" else "like 24") in report.get("noise").text


def test_a_fir_on_one_side_only(bench, tmp_path) -> None:
    """The other side waits for as long as the filter really takes, wherever its peak is."""
    p = systems.with_fir(tmp_path)
    p.right_impulse_path = None
    report = bench.run(_room(systems.plain(), p), rates=(96000,))
    assert report.get("delay").grade == "pass", _lines(report)


# ---------------------------------------------------------------- deliberate faults
def _drop(name: str):
    """Take a filter out of the pipeline."""

    def fn(conf) -> None:
        before = len(conf["pipeline"])
        conf["pipeline"] = [p for p in conf["pipeline"] if name not in p.get("names", [])]
        assert len(conf["pipeline"]) < before

    return edit(fn)


def _set(name: str, **params):
    return edit(lambda conf: conf["filters"][name]["parameters"].update(params))


def _add(channels: list[int], **filt):
    def fn(conf) -> None:
        conf["filters"]["fault"] = filt
        conf["pipeline"].insert(1, {"type": "Filter", "channels": channels, "names": ["fault"]})

    return edit(fn)


def _swap(a: int, b: int):
    def fn(conf) -> None:
        for m in conf["mixers"]["hydra_matrix"]["mapping"]:
            m["dest"] = {a: b, b: a}.get(m["dest"], m["dest"])

    return edit(fn)


def _exchange(conf) -> None:
    for step in conf["pipeline"]:
        if step.get("names", [""])[0].startswith(("bus1_", "bus3_")):
            step["channels"] = [{0: 8, 1: 9, 8: 0, 9: 1}[c] for c in step["channels"]]


FAULTS = {
    "the tweeters' high-pass is missing": ("two", _drop("bus3_xo_hp"), {"tweeter": "fail", "response": "fail"}),
    "a crossover at another frequency": ("two", _set("bus1_xo_lp", freq=2000.0), {"response": "fail"}),
    "a sub's low-pass is missing": ("two", _drop("bus4_xo_lp"), {"response": "fail"}),
    "polarity turned": ("two", _set("bus2_trim", inverted=True), {"polarity": "fail"}),
    "a sub 0.3 ms late": ("two", _set("bus2_delay", delay=2.7 + 52.08), {"delay": "fail"}),
    "a sub 0.05 ms late": ("two", _set("bus2_delay", delay=2.45 + 52.08), {"delay": "warn"}),
    "one output 1.5 dB louder": ("two", _set("bus2_trim", gain=-3.0), {"level": "fail"}),
    "left and right swapped": ("two", _swap(0, 1), {"routing": "fail"}),
    "woofers and tweeters swapped": ("two", edit(_exchange), {"response": "fail", "tweeter": "fail"}),
    "sound on an unused output": ("two", edit(lambda c: c["mixers"]["hydra_matrix"]["mapping"].append({"dest": 6, "sources": [{"channel": 0, "gain": -40.0, "inverted": False}]})), {"routing": "fail"}),
    "an output is silent": ("two", _set("bus4_trim", mute=True), {"routing": "fail"}),
    "the rear feed is missing": ("two", edit(lambda c: c["mixers"]["hydra_matrix"].update(mapping=[m for m in c["mixers"]["hydra_matrix"]["mapping"] if m["dest"] < 14])), {"routing": "fail"}),
    "no headroom for the EQ": ("eq", _drop("spk_headroom"), {"clipping": "fail"}),
    "no headroom at all": ("eq", edit(lambda c: c["filters"].update({n: {"type": "Gain", "parameters": {"gain": 0.0}} for n in ("dsp_headroom", "eq_headroom", "spk_headroom")})), {"clipping": "fail", "loud": "warn"}),
    "16 bits instead of 24": ("plain", _set("dsp_dither", bits=16), {"noise": "fail"}),
    "distortion on one output": ("two", _add([9], type="Limiter", parameters={"clip_limit": -45.0, "soft_clip": True}), {"noise": "fail"}),
    "a maximum volume that is too high": ("plain", _set("master_volume", limit=0.0), {"volume": "fail"}),
    "no volume control": ("plain", _drop("master_volume"), {"volume": "fail"}),
    "a poor resampler": ("convert", edit(lambda c: c["devices"].update(resampler={"type": "AsyncPoly", "interpolation": "Linear"})), {"conversion": "fail"}),
    "the FIR file is gone": ("fir", _set("eq_fir_l", filename="/nowhere/l.wav"), {"run": "fail"}),
    "MIMO-EQ filters of two subs swapped": ("mimo", _set("mimo_bus2_left_from_left", filename="{tmp}/m3l.wav"), {"response": "fail"}),
    "the rear sub's delay": ("rear", _set("dba_delay", delay=13.28), {"delay": "fail"}),
    "the rear sub's polarity": ("rear", _set("dba_trim_polarity", inverted=False), {"polarity": "fail"}),
}  # fmt: skip


@pytest.mark.parametrize("name", FAULTS)
def test_a_fault_is_found(bench, tmp_path, name) -> None:
    kind, change, wanted = FAULTS[name]
    cfg = {
        "two": lambda: systems.two_16i16(tmp_path), "eq": lambda: _hsu(tmp_path), "plain": systems.plain, "convert": _converted,
        "fir": lambda: _room(systems.plain(), systems.with_fir(tmp_path)), "mimo": lambda: systems.mimo(tmp_path), "rear": systems.rear_box,
    }[kind]()  # fmt: skip
    rates = (44100,) if kind == "convert" else (96000,)
    report = bench.run(cfg, rates=rates, change=lambda text: change(text).replace("{tmp}", str(tmp_path)))
    assert report.grade == ("fail" if "fail" in wanted.values() else "warn"), _lines(report)
    for check, grade in wanted.items():
        assert report.get(check).grade == grade, _lines(report)


def test_a_fault_is_found_at_a_very_low_maximum_volume(bench, tmp_path) -> None:
    """The output's own noise is close there; the response is still compared, not one single frequency of it."""
    cfg = systems.two_16i16(tmp_path)
    cfg.volume.max_volume = cfg.volume.current_volume = 3
    bump = _add([0, 1], type="Biquad", parameters={"type": "Peaking", "freq": 150.0, "gain": 4.0, "q": 2.0})
    report = bench.run(cfg, rates=(96000,), change=bump)
    assert report.get("response").grade == "fail", _lines(report)


def test_a_risky_setting_fails_although_camilladsp_does_as_told(bench, tmp_path) -> None:
    cfg = systems.two_16i16(tmp_path, room=False)
    hp = cfg.outputs[2].xo_highpass
    hp.kind, hp.order, hp.freq = "Butterworth", 1, 500.0
    report = bench.run(cfg, rates=(96000,))
    assert report.get("response").grade == "pass" and report.get("tweeter").grade == "fail", _lines(report)
    hp.order = 2
    assert bench.run(cfg, rates=(96000,)).get("tweeter").grade == "warn"


def test_outputs_kept_silent_for_protection(bench, tmp_path) -> None:
    cfg = systems.two_16i16(tmp_path, room=False)
    cfg.outputs[2].xo_highpass.enabled = False
    report = bench.run(cfg, rates=(96000,))
    assert report.grade == "warn" and "no high-pass" in report.get("protection").text, _lines(report)
    told = cfg.model_copy(deep=True)
    cfg.outputs[2].xo_highpass.enabled = True  # it plays, although the settings do not allow it
    assert bench.run(cfg, rates=(96000,), told=told).get("routing").grade == "fail"


def test_a_file_that_was_not_updated_is_found(bench, tmp_path) -> None:
    cfg = systems.two_16i16(tmp_path, room=False)
    told = cfg.model_copy(deep=True)
    told.outputs[1].xo_lowpass.freq = 100.0
    assert bench.run(cfg, rates=(96000,), told=told).get("response").grade == "fail"


def test_usb_protection_is_not_a_fault(bench) -> None:
    cfg = systems.plain()
    cfg.volume.mode, cfg.audio.device_name = "disabled", "USB Audio"
    cfg.audio.resample_enabled = True
    report = bench.run(cfg, rates=(96000,))
    assert report.grade == "warn" and "USB speaker protection" in report.get("routing").text, _lines(report)


# ---------------------------------------------------------------- the start of a stream
def _state(db: float, muted: bool) -> str:
    from app.system.dsp_check import _volume_text

    return _volume_text(db, muted)


@pytest.mark.parametrize(
    ("volume", "muted", "hold", "grade", "says"),
    [
        (_state(-39.05, True), False, False, "fail", "starts muted"),  # the silence of 2026-12-29
        ("", False, False, "fail", "starts muted"),  # an empty file
        (_state(-3.0, False), False, False, "fail", "starts muted"),  # too loud: the start script steps in
        (_state(-39.05, True), True, False, "pass", "Muted, as set"),
        (_state(-39.05, False), True, False, "fail", "although mute is on"),
        (_state(-30.0, False), False, False, "warn", "-30.0 dB"),
        (_state(-80.0, True), False, True, "warn", "Held muted"),
    ],
)
@pytest.mark.parametrize("kind", ["stereo", "rear"])
def test_how_a_stream_starts(bench, kind, volume, muted, hold, grade, says) -> None:
    cfg = systems.plain() if kind == "stereo" else systems.rear_box()
    cfg.volume.current_volume, cfg.volume.muted = 25, muted
    report = bench.run(cfg, rates=(96000,), volume=volume or "\n", hold=hold)
    assert report.get("start").grade == grade and says in report.get("start").text, _lines(report)


def test_the_prediction_knows_the_filters_of_camilladsp(bench) -> None:
    """Every kind of band and slope, steep and close to the top."""
    cfg = systems.plain(max_volume=100)
    kinds = [("Peaking", 15000, 6, 2), ("LowShelf", 60, -8, 0.5), ("HighShelf", 9000, 5, 1.1), ("Highpass", 12, 0, 1.2), ("Lowpass", 17000, 0, 0.6), ("Peaking", 25, -12, 10)]
    preset = systems.preset(bench.folder, bands=[EQBand(type=t, freq=f, gain=g, q=q) for t, f, g, q in kinds], left_delay_ms=1.234)
    report = bench.run(_room(cfg, preset))
    assert report.grade == "pass", _lines(report)


@pytest.mark.parametrize("most", [3, 10])
def test_a_very_low_maximum_volume(bench, tmp_path, most) -> None:
    cfg = systems.two_16i16(tmp_path, room=False)
    cfg.volume.max_volume = cfg.volume.current_volume = most
    report = bench.run(cfg, rates=(96000,))
    assert report.grade == "pass", _lines(report)


def test_noise_reports_fail_on_short_capture() -> None:
    """A short live recording must report FAIL cleanly instead of crashing with ValueError."""
    from types import SimpleNamespace

    import numpy as np
    from app.system import dsp_check

    cfg = systems.plain()
    rate = 96000
    short = np.zeros((int(rate * 1.89), 2))

    class _ShortOut:
        rate = 96000
        channels = 2

        def __len__(self) -> int:
            return len(short)

        def __getitem__(self, ch: int):
            return short[:, ch]

    class _ShortPath:
        source = "devices:\n  playback:\n    format: S32_LE\n"

        def play(self, *_a, **_k):
            return _ShortOut()

    check = dsp_check.DspCheck(cfg, _ShortPath())
    check.kind = "rear"
    check.rate_in = 44100
    check.plan_now = SimpleNamespace(outs=[SimpleNamespace(channel=0, name="Main left")])
    check._test_tones = lambda: ([(1000.0, 0.0, 0.0)], 0.1)
    check.noise(44100)
    res = check.report.get("noise")
    assert res is not None and res.grade == dsp_check.FAIL
    assert "too short" in res.text
