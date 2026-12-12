"""Diagnostic header on downloaded logs, and the log-line length cap."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi.testclient import TestClient

from app.config import HydraConfig
from app.orchestrator.manager import StreamOrchestrator
from app.system.logheader import build_log_header

NOW = datetime(2026, 12, 12, 18, 0, 0, tzinfo=UTC)
VERSION = {"app_version": "3.0.0", "git_tag": "v3.0.0", "git_commit": "abc1234"}
MODULES = {"spotify": "go-librespot v0.10.8", "slimproto": "2.0.0-1613", "camilladsp": "CamillaDSP 4.1.3"}


def _renderers():
    from app.audio.camilladsp import CamillaDSPManager
    from app.audio.pipeline import AudioPipelineManager

    return StreamOrchestrator(AudioPipelineManager(CamillaDSPManager())).renderers


def test_header_lists_versions_modules_and_enabled_renderers():
    cfg = HydraConfig()
    cfg.renderers.slimproto.enabled = True
    cfg.renderers.slimproto.server = "lms.local:3483"
    header = build_log_header(
        cfg,
        _renderers(),
        VERSION,
        MODULES,
        slimproto_build_options=["LINUX", "ALSA", "DSD"],
        pi_model="Raspberry Pi 5 Model B",
        now=NOW,
    )
    text = "\n".join(header)
    assert all(line.startswith("#") for line in header)
    assert "version=3.0.0 tag=v3.0.0 commit=abc1234" in text
    assert "Raspberry Pi 5 Model B" in text
    assert "slimproto: 2.0.0-1613" in text
    assert "squeezelite build options: LINUX ALSA DSD" in text
    assert "slimproto: enabled" in text
    assert "server = 'lms.local:3483'" in text
    assert "dsd = 'off'" in text
    assert "2026-12-12T18:00:00+00:00" in text


def test_header_never_contains_credentials():
    cfg = HydraConfig()
    cfg.renderers.spotify.enabled = True
    cfg.renderers.spotify.password = "hunter2-secret"
    cfg.renderers.spotify.username = "someone@example.com"
    cfg.renderers.qobuz.enabled = True
    cfg.renderers.qobuz.password = "qobuz-secret"
    text = "\n".join(build_log_header(cfg, _renderers(), VERSION, MODULES, now=NOW))
    assert "hunter2-secret" not in text and "qobuz-secret" not in text
    assert "someone@example.com" not in text
    assert "spotify: enabled" in text  # enabled state is shown, nothing else


def test_header_hides_settings_of_disabled_renderers():
    text = "\n".join(build_log_header(HydraConfig(), _renderers(), VERSION, MODULES, now=NOW))
    assert "slimproto: disabled" in text
    assert "idle_close_seconds" not in text


def test_download_starts_with_header_and_keeps_log_lines(tmp_path, monkeypatch):
    from app.main import app

    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))

    with TestClient(app) as client:
        handler = app.state.log_handler
        handler.set_enabled(True)
        import logging

        logging.getLogger("app.test_marker").warning("marker line for download")
        res = client.get("/api/system/logs/download")
    assert res.status_code == 200
    body = res.text
    assert body.startswith("# ===== Hydra Sound log =====")
    assert "# renderers:" in body
    assert "slimproto" in body
    assert "marker line for download" in body
    assert body.index("# ===========================") < body.index("marker line for download")
