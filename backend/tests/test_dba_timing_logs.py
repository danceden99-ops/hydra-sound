"""Rear settings reach the running DSP, and the DBA timing / dropout logs."""

from __future__ import annotations

import logging
import time

from app.audio.dba_pipeline import (
    build_rear_dba_camilladsp_config,
    rear_dsp_differences,
)
from app.config import HydraConfig
from app.renderers import rear_monitor
from app.system import dac_status
from app.system.health import HealthMonitor
from app.system.rollup import EventRollup


def _rear(cfg: HydraConfig) -> dict:
    return build_rear_dba_camilladsp_config(cfg.dba, cfg.audio, cfg.volume, sample_rate=96000, use_alsa_cdsp=True)


def test_differences_ignore_extra_defaults_and_name_the_stale_value() -> None:
    cfg = HydraConfig()
    saved = _rear(cfg)
    running = _rear(cfg)
    running["filters"]["dba_delay"]["description"] = None
    assert rear_dsp_differences(saved, running) == []
    cfg.dba.rear_delay_ms += 0.42
    diffs = rear_dsp_differences(_rear(cfg), running)
    assert len(diffs) == 1
    assert diffs[0].startswith("filters.dba_delay.parameters.delay")


def test_differences_report_a_filter_that_should_be_gone() -> None:
    cfg = HydraConfig()
    cfg.dba.subsonic_hpf_enabled = True
    running = _rear(cfg)
    cfg.dba.subsonic_hpf_enabled = False
    assert any("dba_hpf_0" in d for d in rear_dsp_differences(_rear(cfg), running))


def test_rollup_reports_first_event_at_once_then_sums() -> None:
    r = EventRollup(interval_s=10.0)
    r.add("buffer ran dry", 20.0)
    assert r.due(now=100.0).startswith("1 x buffer ran dry (20 ms")
    r.add("buffer ran dry", 5.0)
    r.add("buffer ran dry", 30.0)
    assert r.due(now=105.0) == ""
    assert r.due(now=110.0) == "2 x buffer ran dry (35 ms total, longest 30 ms)"
    assert r.due(now=130.0) == ""


def test_read_dac_status(tmp_path, monkeypatch) -> None:
    sub = tmp_path / "card2" / "pcm0p" / "sub0"
    sub.mkdir(parents=True)
    (sub / "status").write_text(
        "state: RUNNING\nowner_pid   : 5\ntrigger_time: 12.000000001\n-----\nhw_ptr      : 960\nappl_ptr    : 9600\n"
    )
    (sub / "hw_params").write_text("rate: 96000 (96000/1)\nperiod_size: 1024\nbuffer_size: 4096\n")
    monkeypatch.setattr(dac_status, "PROC_ASOUND", tmp_path)
    st = dac_status.read_dac_status("hw:2,0")
    assert st is not None and st.running
    assert (st.hw_ptr, st.appl_ptr, st.rate, st.period_size) == (960, 9600, 96000, 1024)
    (sub / "status").write_text("closed\n")
    assert dac_status.read_dac_status("hw:2,0") is None
    assert dac_status.read_dac_status("camilladsp") is None


def test_rear_delay_is_age_plus_frames_not_yet_played(monkeypatch, caplog) -> None:
    rate = 96000
    now_ns = 1_700_000_000 * 1_000_000_000
    monkeypatch.setattr(rear_monitor.time, "clock_gettime_ns", lambda _c: now_ns)
    st = dac_status.DacStatus(True, hw_ptr=9600, appl_ptr=14400, trigger_time="1", rate=rate)
    monkeypatch.setattr(rear_monitor, "read_dac_status", lambda _d: st)
    next_ts = ((now_ns * rate) // 1_000_000_000 - rate // 10) & 0xFFFFFFFF  # 100 ms old

    class Session:
        def timing_snapshot(self):
            return next_ts, 9600 + rate // 5, 960, False  # 200 ms still to be played

    mon = rear_monitor.RearTimingMonitor("aes67", rate, "hw:2,0", 20.0)
    with caplog.at_level(logging.INFO, logger=rear_monitor.logger.name):
        mon.tick(time.monotonic() + 1.0, Session(), EventRollup())
    assert "leaves this DAC 300.0 ms after" in caplog.text
    assert "DAC buffer 50.0" in caplog.text


def test_ongoing_dropouts_become_one_health_line(monkeypatch, caplog) -> None:
    monkeypatch.setattr("app.system.health.build_snapshot", lambda _c: [])
    clock = [1000.0]
    monkeypatch.setattr("app.system.health.time.monotonic", lambda: clock[0])
    mon = HealthMonitor(lambda: True)
    report = {"level": "red", "issues": [{"key": "xrun", "level": "red", "message": "Audio dropout"}]}
    with caplog.at_level(logging.WARNING, logger="app.system.health"):
        for tick in range(31):
            mon.process(report, {"audio_health": {"xruns": {"total": 200 * (tick + 1)}}})
            clock[0] += 2.0
    lines = [r.getMessage() for r in caplog.records if "Status RED" in r.getMessage()]
    assert len(lines) == 3  # first, then one per 30 s
    assert "+3000 new XRUNs" in lines[1]


def test_mark_and_test_run_lines_reach_the_log(tmp_path, monkeypatch, caplog) -> None:
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    from app.main import app
    from fastapi.testclient import TestClient

    with TestClient(app) as client, caplog.at_level(logging.INFO, logger="app.api.routes"):
        assert client.post("/api/system/logs/mark", json={"note": "left  sweep,\nDBA on"}).status_code == 200
    assert "===== MARK: left sweep, DBA on =====" in caplog.text


def test_slave_profile_is_applied_to_running_audio(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    from app.api import routes
    from app.main import app
    from fastapi.testclient import TestClient

    calls = []

    async def fake_apply(audio_cfg, volume_cfg):
        calls.append(audio_cfg.device_id)
        return "applied"

    with TestClient(app) as client:
        cfg = client.app.state.config_store.get()
        cfg.system.node_role = "slave_dba"
        client.app.state.config_store.save(cfg)
        monkeypatch.setattr(routes, "has_alsa_cdsp", lambda: True)
        monkeypatch.setattr(client.app.state.pipeline.camilla, "apply_rear_dba_live", fake_apply)
        dba = cfg.dba.model_dump()
        dba["rear_delay_ms"] = 20.88
        resp = client.put("/api/dba/profile", json=dba)
        assert resp.status_code == 200
        assert resp.json()["live"] == "applied"
        resp = client.post("/api/dba/slave-max-trim", json={"max_trim_db": -6.0})
        assert resp.status_code == 200
    assert len(calls) == 2
