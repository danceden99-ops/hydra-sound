"""DSP load monitor: CPU sampling, window summaries, underrun logging and profile-change flushes."""

from __future__ import annotations

import logging

from app.audio import dsp_load as dl


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def cam(load=10.0, queue=900, state="Running", clipped=0, rate=48000):
    return {"state": state, "processing_load": load, "buffer_level": queue, "clipped_samples": clipped, "capture_rate": rate}


def make():
    clock = Clock()
    mon = dl.DspLoadMonitor(clock=clock)
    return mon, clock


def tick(mon, clock, camilla, xruns=0, ctx="Music, standard", dt=2.0):
    clock.t += dt
    mon.tick(camilla, xruns, lambda rate: ctx, temp=50.0, throttled=[])


def test_cpu_sampler_percentages(tmp_path):
    f = tmp_path / "stat"
    f.write_text("cpu 100 0 100 800 0 0 0 0\ncpu0 50 0 50 400 0 0 0 0\ncpu1 50 0 50 400 0 0 0 0\n")
    s = dl.CpuSampler(f)
    assert s.sample() is None  # needs a baseline
    f.write_text("cpu 200 0 200 1000 0 0 0 0\ncpu0 150 0 150 500 0 0 0 0\ncpu1 50 0 50 500 0 0 0 0\n")
    r = s.sample()
    assert round(r["total"]) == 50  # 200 busy of 400
    assert round(r["max_core"]) == 67  # core0: 200 busy of 300
    assert r["cores"] == 2.0


def test_cpu_sampler_missing_file(tmp_path):
    assert dl.CpuSampler(tmp_path / "nope").sample() is None


def test_first_summary_then_periodic(caplog):
    mon, clock = make()
    with caplog.at_level(logging.INFO, logger=dl.logger.name):
        for _ in range(8):  # 14 s of audio: not yet
            tick(mon, clock, cam())
        assert not [r for r in caplog.records if "DSP load [" in r.message]
        tick(mon, clock, cam())  # 16 s of audio: first summary
        first = [r for r in caplog.records if "DSP load [" in r.message]
        assert len(first) == 1 and "load avg 10.0%" in first[0].message and "underruns +0" in first[0].message
        for _ in range(29):  # +58 s: not yet
            tick(mon, clock, cam())
        assert len([r for r in caplog.records if "DSP load [" in r.message]) == 1
        for _ in range(2):
            tick(mon, clock, cam())
        assert len([r for r in caplog.records if "DSP load [" in r.message]) == 2


def test_underrun_warns_immediately_with_context(caplog):
    mon, clock = make()
    with caplog.at_level(logging.INFO, logger=dl.logger.name):
        tick(mon, clock, cam(), xruns=3)
        tick(mon, clock, cam(load=71.5, queue=120), xruns=5)
    msgs = [r for r in caplog.records if "DSP underrun" in r.message]
    assert len(msgs) == 1 and msgs[0].levelno == logging.WARNING
    assert "+2 (total 5)" in msgs[0].message and "load 71.5%" in msgs[0].message and "queue 120 frames" in msgs[0].message
    assert "Music, standard" in msgs[0].message


def test_idle_xruns_do_not_count_as_new(caplog):
    mon, clock = make()
    with caplog.at_level(logging.INFO, logger=dl.logger.name):
        tick(mon, clock, cam(state="not_running"), xruns=4)
        tick(mon, clock, cam(), xruns=4)
        tick(mon, clock, cam(), xruns=4)
    assert not [r for r in caplog.records if "DSP underrun" in r.message]
    assert mon.snapshot()["current"]["xruns"] == 0


def test_profile_change_closes_window_and_starts_new(caplog):
    mon, clock = make()
    with caplog.at_level(logging.INFO, logger=dl.logger.name):
        for _ in range(4):
            tick(mon, clock, cam(), ctx="Music, standard")
        tick(mon, clock, cam(load=30.0), ctx="Home Theater, low")
    ended = [r for r in caplog.records if "ended (profile / latency / rate changed)" in r.message]
    assert len(ended) == 1 and "Music, standard" in ended[0].message
    assert mon.snapshot()["current"]["context"] == "Home Theater, low"
    assert mon.snapshot()["last"]["context"] == "Music, standard"


def test_stop_logs_final_summary_and_keeps_last(caplog):
    mon, clock = make()
    with caplog.at_level(logging.INFO, logger=dl.logger.name):
        for _ in range(3):
            tick(mon, clock, cam(load=20.0))
        tick(mon, clock, {"state": "not_running"})
    assert [r for r in caplog.records if "ended (audio stopped)" in r.message]
    snap = mon.snapshot()
    assert not snap["running"] and snap["current"] is None and snap["last"]["load_max"] == 20.0


def test_flush_and_short_streams_are_quiet(caplog):
    mon, clock = make()
    with caplog.at_level(logging.INFO, logger=dl.logger.name):
        tick(mon, clock, cam())
        mon.flush("profile switch")
    assert not [r for r in caplog.records if "DSP load [" in r.message]  # one sample is not a summary


def test_assess_hints():
    base = {"xruns": 0, "load_max": 20.0, "core_max": 30.0}
    assert dl.assess(base) is None
    assert "thin" in dl.assess({**base, "load_max": 65.0})
    assert "close to the limit" in dl.assess({**base, "load_max": 85.0})
    assert "underruns" in dl.assess({**base, "xruns": 1})
    assert "core" in dl.assess({**base, "core_max": 95.0})


def test_high_load_summary_is_a_warning(caplog):
    mon, clock = make()
    with caplog.at_level(logging.INFO, logger=dl.logger.name):
        for _ in range(9):
            tick(mon, clock, cam(load=85.0))
    rec = [r for r in caplog.records if "DSP load [" in r.message]
    assert rec and rec[0].levelno == logging.WARNING and "longer latency setting" in rec[0].message


def test_context_label_uses_live_rate():
    from app.config import HydraConfig

    cfg = HydraConfig()
    cfg.profiles.enabled = True
    cfg.audio.latency_mode = "low"
    label = dl.context_label(cfg, 96000)
    assert "low" in label and "1024-frame blocks = 10.7 ms at 96000 Hz" in label
    cfg.profiles.enabled = False
    assert dl.context_label(cfg, None).startswith("profiles off")
