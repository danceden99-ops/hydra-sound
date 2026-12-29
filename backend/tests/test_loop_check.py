"""The live loop tests on a simulated 16i16, with the real ALSA, plugin, start script and CamillaDSP."""

from __future__ import annotations

import shutil
from pathlib import Path

import dsp_systems as systems
import loop_sim
import measure_sim as sim
import numpy as np
import pytest
import test_dsp_check
from app.audio import camilladsp as cdsp
from app.audio import multichannel as mc
from app.system import dsp_check, loop_check, loop_unit

needs_sound = pytest.mark.skipif(
    not (sim.CAMILLA and shutil.which("gcc") and shutil.which("aplay") and Path("/usr/include/alsa/pcm_external.h").exists()),
    reason="needs camilladsp, gcc, the ALSA headers and aplay",
)


class Bench:
    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.folder, self.card = tmp_path, loop_sim.Card(monkeypatch, tmp_path)
        self.recorder = loop_sim.SimRecorder(self.card)
        loop_sim.SimTap.recorder = self.recorder
        monkeypatch.setattr(loop_check, "Tap", loop_sim.SimTap)
        monkeypatch.setattr(loop_check, "SETTLE_S", 0.0)
        monkeypatch.setattr(cdsp, "has_alsa_cdsp", lambda: True)
        monkeypatch.setattr(cdsp, "_config_provider", None)
        monkeypatch.setattr(mc, "dba_tap_active", mc.dba_tap_wanted)
        monkeypatch.setenv("ALSA_CONFIG_PATH", "/usr/share/alsa/alsa.conf")
        monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "box" / "config.json"))

    def unit(self, cfg) -> loop_unit.Unit:
        unit = loop_unit.find(cfg)
        assert isinstance(unit, loop_unit.Unit), unit
        return unit

    def run(self, cfg, do: str, *, slots: dict[int, str] | None = None, opened: loop_unit.Socket | None = None, **job):
        unit = self.unit(cfg)
        guard = loop_unit.Guard(unit, self.folder)
        guard.silence()
        guard.record(slots)
        if opened:
            guard.open_only(opened)
        (self.folder / "box").mkdir(exist_ok=True)
        self.check = loop_check.LoopCheck(
            {"config": unit.cfg.model_dump(mode="json"), "card": 4, "camilla": str(self.card.wrapper), "offline": sim.CAMILLA, "do": do, "slots": sorted(slots or {}), **job}, self.folder, lambda *_a: None, self.recorder,
        )  # fmt: skip
        report = self.check.run()
        assert guard.restore() == []
        return report


@pytest.fixture
def bench(tmp_path, monkeypatch) -> Bench:
    return Bench(tmp_path, monkeypatch)


def _lines(report) -> str:
    return "\n".join(f"{c.grade} {c.name}: {c.text}" for c in report.checks)


@needs_sound
@pytest.mark.parametrize("system", ["two", "plain"])
def test_inside_the_16i16(bench, tmp_path, system) -> None:
    before = dict(bench.card.now)
    report = bench.run(systems.two_16i16(tmp_path) if system == "two" else systems.plain(), "live")
    assert report.grade == "pass", _lines(report)
    assert {"exact", "routing", "response", "level", "polarity", "delay", "noise", "start", "same"} <= {c.id for c in report.checks}, _lines(report)
    assert bench.card.heard == []  # no output socket ever carried anything
    assert bench.card.now == before


@needs_sound
@pytest.mark.parametrize("dither", [True, False])
def test_the_rear_feed_is_lined_up_with_the_card(bench, tmp_path, dither) -> None:
    """The card's channels are delayed and the feed is not, or the other way round: neither may move the other."""
    cfg = systems.two_16i16(tmp_path)
    cfg.multichannel.output_format = "S32_LE"
    for b in cfg.outputs:
        b.device.dither_24bit_spdif = dither
        b.delay_ms += 3.0
    unit = bench.unit(cfg)
    guard = loop_unit.Guard(unit, tmp_path)
    guard.silence()
    guard.record()
    (tmp_path / "box").mkdir()
    check = loop_check.LoopCheck({"config": unit.cfg.model_dump(mode="json"), "card": 4, "camilla": str(bench.card.wrapper), "offline": sim.CAMILLA, "do": "live", "slots": []}, tmp_path, lambda *_a: None, bench.recorder)
    assert ("Dither" in check.own) == dither
    noise = np.random.default_rng(9).normal(0, 0.05, (48000, 2))
    how = {"volume": check.check.loudest, "limit_db": check.check.limit_db}
    for _ in range(3):
        live = check.path.play(noise, 96000, **how)
        calm = dsp_check.BoxPath(check.own, tmp_path, sim.CAMILLA).play(noise, 96000, fmt="S32_LE", **how)
        begin = 0 if dither else min(int(np.argmax(calm[c] != 0)) for c in range(14) if calm[c].any())
        for c, room in ((0, 2), (2, 2), (14, 0), (15, 0)):  # with dither the card may miss a frame of zeros, the feed not
            off = [float(np.abs(live[c][100:40000] - calm[c][begin + d + 100 : begin + d + 40000]).max()) for d in range(room + 1)]
            assert min(off) < 6 * 2.0**-23, (c, off)


# ---------------------------------------------------------------- faults that must be found
@needs_sound
def test_lost_usb_data_is_found(bench) -> None:
    bench.card.lose = 48
    found = {c.id: c for c in bench.run(systems.plain(), "live").checks}
    assert found["exact"].grade == found["same"].grade == "fail"
    assert "missing" in found["same"].text and "1.1 ms" in found["same"].text


@needs_sound
@pytest.mark.parametrize("system", ["two", "plain"])
def test_sample_rate_changes(bench, tmp_path, system) -> None:
    report = bench.run(systems.two_16i16(tmp_path) if system == "two" else systems.plain(), "rates")
    assert report.grade == "pass", _lines(report)
    assert {"changes", "levels", "whole", "gaps"} <= {c.id for c in report.checks}
    assert bench.card.heard == []


@needs_sound
def test_a_silent_track_after_a_rate_change_is_found(bench, monkeypatch) -> None:
    """As on 2026-12-29: mute before a change of the rate, and the new track stays silent."""
    real = loop_check.LoopCheck._track

    def track(self, i, rate, db, *rest):
        real(self, i, rate, -150.0 if i == 6 else db, *rest)

    monkeypatch.setattr(loop_check.LoopCheck, "_track", track)
    report = bench.run(systems.plain(), "rates")
    assert report.grade == "fail" and "track 7" in _lines(report), _lines(report)


# ---------------------------------------------------------------- a cable
def _socket(bench, cfg, port: str) -> loop_unit.Socket:
    return next(s for s in bench.unit(cfg).sockets if s.port == port)


def _through(bench, cfg, port: str, what=("sockets", "analog"), into: str = "Analogue 5", plug: bool = True):
    unit, socket = bench.unit(cfg), _socket(bench, cfg, port)
    free = loop_unit.free_channels(unit)
    if socket.kind == "spdif":
        slots, channels = {free[1]: "S/PDIF 1", free[0]: "S/PDIF 2"}, [socket.channel, socket.channel + 1]
        cables = {"S/PDIF 1": "S/PDIF 1", "S/PDIF 2": "S/PDIF 2"}
    else:
        slots, channels, cables = {free[0]: into}, [socket.channel], {into: port}
    bench.card.cables = cables if plug else {}
    return bench.run(cfg, "socket", slots=slots, opened=socket, channels=channels, what=list(what), kind=socket.kind, cable=loop_unit.cable(socket, into), turned=loop_unit.turned(socket))


@needs_sound
@pytest.mark.parametrize("port", ["Analogue 1", "Analogue 3", "S/PDIF 1"])
def test_a_socket_through_a_cable(bench, tmp_path, port) -> None:
    before = dict(bench.card.now)
    report = _through(bench, systems.two_16i16(tmp_path), port)
    assert report.grade == "pass" and any(c.id == "socket" for c in report.checks), _lines(report)
    assert {p.split()[0] + p.split()[1] for p, _ in bench.card.heard} <= {port.replace(" ", ""), "S/PDIF2" if "PDIF" in port else ""}
    assert bench.card.now == before


@needs_sound
def test_without_the_cable_only_a_quiet_tone_was_played(bench, tmp_path) -> None:
    report = _through(bench, systems.two_16i16(tmp_path), "Analogue 3", plug=False)
    assert "did not come back" in bench.check.data["cable"] and not report.checks
    assert max(level for _p, level in bench.card.heard) < 10 ** (-49 / 20)


@needs_sound
@pytest.mark.parametrize(
    ("fault", "check"),
    [({"hum": 0.01}, "hum"), ({"noise": 0.003}, "noise"), ({"bend": 0.05}, "thd"), ({"invert": True}, "polarity")],
)
def test_a_bad_analog_output_is_found(bench, fault, check) -> None:
    for k, v in fault.items():
        setattr(bench.card, k, v)
    report = _through(bench, systems.plain(), "Analogue 1")
    assert next(c for c in report.checks if c.id == check).grade != "pass", _lines(report)


# ---------------------------------------------------------------- the rear box by cable
@needs_sound
@pytest.mark.parametrize(("fault", "bad"), [("", ""), ("wanders", "steady"), ("drops out", "lost"), ("no cable", "cable")])
def test_the_rear_box_by_cable(bench, tmp_path, fault, bad) -> None:
    """The rear box's own CamillaDSP makes its sound from the feed that the Master's CamillaDSP gives it."""
    rear_cfg = systems.rear_box(rear_delay_ms=15.08)
    cfg = systems.two_16i16(tmp_path)
    cfg.dba = rear_cfg.dba.model_copy(update={"paired_slave_ip": cfg.dba.paired_slave_ip})
    unit = bench.unit(cfg)
    slot = loop_unit.free_channels(unit)[0]
    (tmp_path / "box").mkdir()
    job = {"config": unit.cfg.model_dump(mode="json"), "card": 4, "camilla": str(bench.card.wrapper), "do": "rear", "slots": [slot], "seconds": 14, "cable": {"from": "the rear box's DAC", "to": "Line input 5 (back)"}}
    check = loop_check.LoopCheck(job, tmp_path, lambda *_a: None, None)
    rate = check.rate
    noise = np.tile(loop_check.rear_noise(rate), 3)
    played = dsp_check.BoxPath(check.own, tmp_path, sim.CAMILLA).play(np.stack([noise, noise], 1), rate, volume=dsp_check._volume_text(check.check.now_db, False), limit_db=check.check.limit_db)
    feed = np.stack([played[14], played[15]], 1)
    front = played[2]
    monkey = pytest.MonkeyPatch()
    try:
        other = tmp_path / "rear"
        other.mkdir()
        rear = test_dsp_check.Bench(other, monkey).check(rear_cfg).path.play(feed, rate, volume=dsp_check._volume_text(0.0, False), limit_db=None)[0]
    finally:
        monkey.undo()
    late = rate * 60 // 1000  # its DAC and the link
    rear = np.concatenate([np.zeros(late), rear[:-late]])[: len(front)] * 0.5
    if fault == "wanders":
        rear[rate * 11 :] = rear[rate * 11 - rate // 500 : -(rate // 500)]
    elif fault == "drops out":
        rear[rate * 10 : rate * 10 + rate // 4] = 0
    elif fault == "no cable":
        rear[:] = 0
    check.path.rec = loop_sim.RearRecorder(tmp_path, front[: len(rear)], 2, rear, slot - 1)
    report = check.run()
    if bad == "cable":
        assert "did not come back" in check.data["cable"]
        return
    grades = {c.id: c.grade for c in report.checks}
    if bad:
        assert grades[bad] == "fail", _lines(report)
    else:
        assert report.grade == "pass" and abs(check.data["rear_ms"] - 60) < 0.3, _lines(report)
