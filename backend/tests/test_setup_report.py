"""The "Setup" section of the downloaded log and the AES67 timing followers send to the Leader."""

from __future__ import annotations

from types import SimpleNamespace

from app.config import ConfigStore, HydraConfig
from app.main import app
from app.network.cluster import ClusterManager, build_self_summary
from app.renderers.rear_monitor import RearTimingMonitor
from app.renderers.rear_receiver import RearReceiver
from app.system.setup_report import setup_lines
from fastapi.testclient import TestClient

TIMING = {
    "after_front_ms": 2.9, "locked": True, "queue_ms": 32.0, "lost_ms": 0.0, "late_ms": 0.0, "jumps": 0,
}
TEXT = "sub plays 2.90 ms after the front DAC, locked, queue 32 ms, lost 0 ms, late 0 ms, jumps 0"


def _cfg(tmp_path) -> HydraConfig:
    return ConfigStore(tmp_path / "config.json").get()


def test_the_receiver_says_its_timing_only_while_it_has_one() -> None:
    fake = SimpleNamespace(timing={}, name="sub")
    assert RearReceiver.timing_text(fake) == ""
    fake.timing = TIMING
    assert RearReceiver.timing_text(fake) == TEXT
    assert RearTimingMonitor("aes67", 48000, "hw:1,0", 13.25).last_text == ""


def test_a_follower_sends_its_timing_and_the_leader_keeps_it_for_a_while(tmp_path) -> None:
    cfg = _cfg(tmp_path)
    assert "sub_timing" not in build_self_summary(cfg, renderers={"aes67": {"enabled": True}})
    summary = build_self_summary(cfg, renderers={"aes67": {"enabled": True, "timing": TEXT}})
    assert summary["sub_timing"] == TEXT

    cm = ClusterManager(ConfigStore(tmp_path / "leader.json"))
    cm.note_timing({"uuid": "a", "name": "closet", "sub_timing": TEXT}, now=100.0)
    assert cm.follower_timings(now=110.0) == [("closet", TEXT)]
    assert cm.follower_timings(now=200.0) == []
    cm.note_timing({"uuid": "a", "name": "closet", "sub_timing": TEXT}, now=300.0)
    cm.note_timing({"uuid": "a", "name": "closet"}, now=301.0)  # nothing plays any more
    assert cm.follower_timings(now=302.0) == []


def test_setup_lines(tmp_path) -> None:
    cfg = _cfg(tmp_path)
    cfg.network.extra_networks = "10.8.0.0/24"
    cfg.dba.enabled, cfg.dba.rear_limiter_enabled = True, True
    cfg.home_assistant.enabled, cfg.home_assistant.token = True, "super-secret-token"
    cfg.home_assistant.url = "http://ha.local:8123"
    text = "\n".join(
        setup_lines(
            cfg,
            renderers={},
            follower_timings=[("closet", TEXT)],
            follower_logs=[
                ("closet (192.168.121.188:8000)", ["INFO monitor ready"]),
                ("rear (192.168.121.112:8000)", "did not respond (timeout)"),
            ],
            folder=tmp_path,
            recent_actions=["2026-12-28 04:40:00  PUT /api/v2/multichannel -> 200 (18 ms)"],
        )
    )
    assert "also allowed: 10.8.0.0/24" in text
    assert "line input: off" in text
    assert "DSP profiles: off" in text
    assert "MIMO-EQ: off" in text
    assert "multichannel: off" in text
    assert "DBA rear limiter: on at -2.5 dB" in text
    assert "16i16 monitor: off" in text
    assert "REW Sweeps: off" in text
    assert "floor plan: none" in text
    assert "Subwoofer Tuning: no saved session" in text
    assert "AVR helper:" in text
    assert "IR remote: disabled" in text
    assert "Home Assistant: on" in text
    assert "super-secret-token" not in text
    assert "follower/slave log closet (192.168.121.188:8000) (last 1 lines):" in text
    assert "INFO monitor ready" in text
    assert "follower/slave log rear (192.168.121.112:8000): did not respond (timeout)" in text
    assert "recent GUI actions (last 1, newest first):" in text
    assert "PUT /api/v2/multichannel -> 200" in text
    assert f"follower closet: {TEXT}" in text
    assert "unavailable" not in text
    assert all(line.startswith("#") for line in text.splitlines())


def test_the_downloaded_log_has_the_setup_section(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app) as client:
        text = client.get("/api/system/logs/download").text
    assert "# ===== Setup =====" in text
    assert "web access: own networks" in text
    assert "# (setup diagnostics unavailable" not in text and "(line input unavailable" not in text
