"""Tests for the Weekly Health & Utilization Digest (reporting package + secrets)."""

from __future__ import annotations

from types import SimpleNamespace

from app.config import ClusterFollowerRecord, ConfigStore
from app.reporting.alerts import AlertManager
from app.reporting.collector import UsageCollector
from app.reporting.delivery import SMTP_PASSWORD_KEY, send_smtp
from app.reporting.digest import (
    _deduplicate_warnings,
    build_digest,
    evaluate_status,
    load_cached_digest,
    save_cached_digest,
)
from app.reporting.probes import maintenance_reminders, probe_partitions
from app.reporting.scheduler import SAFE_AUTO_TESTS, stale_safe_tests
from app.system.secrets import get_secret, set_secret


def test_secrets_roundtrip_and_clear(tmp_path) -> None:
    assert get_secret(tmp_path, SMTP_PASSWORD_KEY) == ""
    set_secret(tmp_path, SMTP_PASSWORD_KEY, "app-pw-123")
    assert get_secret(tmp_path, SMTP_PASSWORD_KEY) == "app-pw-123"
    set_secret(tmp_path, SMTP_PASSWORD_KEY, None)
    assert get_secret(tmp_path, SMTP_PASSWORD_KEY) == ""


def test_evaluate_status_rollup() -> None:
    st, reasons = evaluate_status(
        xruns_total=0,
        undervoltage_events=0,
        thermal_throttle_events=0,
        output_check_stops=0,
        offline_followers=[],
        backup_age_days=2.0,
        backup_stale_days=14,
        version_mismatches=[],
        updates_available=0,
    )
    assert st == "GREEN"
    assert reasons == []

    st_y, _ = evaluate_status(
        xruns_total=6,
        undervoltage_events=0,
        thermal_throttle_events=0,
        output_check_stops=0,
        offline_followers=[],
        backup_age_days=20.0,
        backup_stale_days=14,
        version_mismatches=[],
        updates_available=1,
    )
    assert st_y == "YELLOW"

    st_r, _ = evaluate_status(
        xruns_total=0,
        undervoltage_events=1,
        thermal_throttle_events=0,
        output_check_stops=0,
        offline_followers=[],
        backup_age_days=1.0,
        backup_stale_days=14,
        version_mismatches=[],
        updates_available=0,
    )
    assert st_r == "RED"


def test_collector_tick_flush_and_reload(tmp_path) -> None:
    col = UsageCollector(tmp_path)
    col._last_tick_mono = 0.0
    col.tick(playing=True, source="qobuz", profile="music", sample_rate=96000, volume_pct=45, max_volume_pct=50, now_mono=10.0)
    col.tick(playing=True, source="qobuz", profile="music", sample_rate=96000, volume_pct=40, max_volume_pct=50, now_mono=40.0)
    col.record_xrun("alsa", 2)
    col.record_clipped(3)
    col.tick(playing=False, throttled_hex="0x50000", health_status="bad", now_mono=50.0)
    col.flush()

    reloaded = UsageCollector(tmp_path).snapshot()
    assert reloaded["listening_s_by_source"]["qobuz"] == 40.0
    assert reloaded["xruns_total"] == 2
    assert reloaded["clipped_samples"] == 3
    assert reloaded["undervoltage_events"] == 1
    assert reloaded["volume_near_cap_count"] == 1
    assert len(reloaded["health_transitions"]) == 1


def test_build_and_cache_digest(tmp_path) -> None:
    cfg = ConfigStore(tmp_path / "config.json").get()
    col = UsageCollector(tmp_path)
    col.tick(playing=True, source="spotify", profile="music", sample_rate=44100, volume_pct=30, now_mono=100.0)
    col.tick(playing=True, source="spotify", profile="music", sample_rate=44100, volume_pct=30, now_mono=160.0)
    built = build_digest(
        cfg,
        config_dir=tmp_path,
        stats=col.snapshot(),
        master_version="v9.4.0",
        updates_available=1,
        auto_test_notes=["ptp with rear: PASS"],
    )
    assert "[Hydra Sound] Weekly Digest:" in built["subject"]
    assert "ptp with rear: PASS" in built["text"]
    assert "ptp with rear: PASS" in built["html"]
    save_cached_digest(tmp_path, built)
    loaded = load_cached_digest(tmp_path)
    assert loaded is not None
    assert loaded["payload"]["subject"] == built["subject"]


def test_stale_safe_tests_never_includes_adat(tmp_path) -> None:
    assert "adat" not in SAFE_AUTO_TESTS
    cfg = ConfigStore(tmp_path / "config.json").get()
    cfg.cluster.role = "leader"
    cfg.cluster.known_followers = [
        ClusterFollowerRecord(uuid="u1", name="rear", ip="192.168.121.112", status="online")
    ]
    cfg.reporting.auto_confidence_tests = True
    due = stale_safe_tests(cfg, tmp_path)
    tests = {name for name, _ in due}
    assert tests == {"ptp", "aes67"}


def test_send_smtp_uses_secrets_and_sends(tmp_path, monkeypatch) -> None:
    cfg = ConfigStore(tmp_path / "config.json").get()
    cfg.reporting.smtp_host = "smtp.example.com"
    cfg.reporting.smtp_port = 587
    cfg.reporting.smtp_tls = "starttls"
    cfg.reporting.smtp_user = "hydra@example.com"
    cfg.reporting.smtp_to = "admin@example.com"
    set_secret(tmp_path, SMTP_PASSWORD_KEY, "secret-pw")

    sent: dict = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=15):
            sent["host"], sent["port"] = host, port

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def starttls(self, context=None):
            sent["tls"] = True

        def login(self, user, pw):
            sent["login"] = (user, pw)

        def send_message(self, msg):
            sent["subject"] = msg["Subject"]

    monkeypatch.setattr("app.reporting.delivery.smtplib.SMTP", FakeSMTP)
    built = {"subject": "Test Digest", "text": "hello", "html": "<p>hello</p>"}
    send_smtp(cfg, tmp_path, built)
    assert sent["host"] == "smtp.example.com"
    assert sent["tls"] is True
    assert sent["login"] == ("hydra@example.com", "secret-pw")
    assert sent["subject"] == "Test Digest"
    # Verify SimpleNamespace import stays clean if needed later
    assert SimpleNamespace(ok=True).ok


def test_deduplicate_warnings_filters_benign_and_groups() -> None:
    lines = [
        "2026-12-29 10:00:01 [WARNING] app.renderers.aes67: late packet by 5 ms",
        "2026-12-29 10:01:02 [WARNING] app.renderers.aes67: late packet by 7 ms",
        "2026-12-29 10:02:03 [WARNING] app.avahi: mDNS unregister during switch",
    ]
    groups = _deduplicate_warnings(lines)
    assert len(groups) == 1
    assert groups[0]["count"] == 2
    assert groups[0]["subsystem"] == "app.renderers.aes67"


def test_alerts_rate_limit_and_recovery(tmp_path) -> None:
    import asyncio

    cfg = ConfigStore(tmp_path / "config.json").get()
    cfg.reporting.alert_undervoltage = True
    cfg.reporting.delivery = "preview_only"
    mgr = AlertManager(cooldown_s=3600.0)

    ev1 = asyncio.run(mgr.check_and_notify(cfg, tmp_path, {"undervoltage_events": 1}, now=100.0))
    ev2 = asyncio.run(mgr.check_and_notify(cfg, tmp_path, {"undervoltage_events": 1}, now=200.0))
    ev3 = asyncio.run(mgr.check_and_notify(cfg, tmp_path, {"undervoltage_events": 0}, now=300.0))
    assert ev1 == ["alert:undervoltage"]
    assert ev2 == []  # rate-limited within cooldown
    assert ev3 == ["recovered:undervoltage"]


def test_probes_and_reminders() -> None:
    assert isinstance(probe_partitions(), list)
    rem = maintenance_reminders([])
    assert len(rem) == 2
    assert any("ADAT" in r for r in rem)
