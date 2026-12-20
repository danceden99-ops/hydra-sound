"""The v6 interface leaves a trail in the log: what was applied, what is temporary, what failed."""

from __future__ import annotations

import logging

import pytest
from app.main import app
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app, follow_redirects=False) as c:
        yield c
    app.state.calibration_store = None


def _text(caplog, logger_name: str | None = None) -> str:
    return "\n".join(
        r.getMessage() for r in caplog.records if logger_name is None or r.name == logger_name
    )


def test_apply_logs_sections_and_fields_but_never_values(client, caplog) -> None:
    caplog.set_level(logging.INFO)
    renderers = client.get("/api/v2/config").json()["renderers"]
    renderers["slimproto"]["enabled"] = True
    renderers["slimproto"]["server"] = "secret-host-name.example:9000"
    res = client.post("/api/v2/apply", json={"sections": [{"section": "renderers", "payload": renderers}]})
    assert res.status_code == 200, res.text
    text = _text(caplog, "app.api.v2")
    assert "v2 apply: renderers[" in text
    assert "v2 apply done: renderers=applied" in text
    assert "secret-host-name" not in text


def test_rejected_apply_is_logged_without_values(client, caplog) -> None:
    caplog.set_level(logging.INFO)
    res = client.post(
        "/api/v2/apply", json={"sections": [{"section": "ir", "payload": {"mode": "carrier-pigeon"}}]}
    )
    assert res.status_code == 422
    text = _text(caplog, "app.api.v2")
    assert "v2 apply rejected, nothing applied" in text
    assert "carrier-pigeon" not in text


def test_ledger_changes_and_restore_are_logged(client, caplog) -> None:
    caplog.set_level(logging.INFO)
    assert client.post("/api/dba/nudge", json={"rear_delay_ms": 14.49}).status_code == 200
    res = client.post(
        "/api/v2/calibration/temp", json={"key": "dba.rear_delay_ms", "value": 0, "step": "dba/measure"}
    )
    assert res.status_code == 200, res.text
    assert "ledger: temporary dba.rear_delay_ms" in _text(caplog)
    res = client.post("/api/v2/calibration/restore", json={})
    assert res.json()["ok"] is True
    text = _text(caplog)
    assert "restore: dba.rear_delay_ms=restored" in text
    assert "ledger: cleared dba.rear_delay_ms" in text


def test_plan_marks_are_logged(client, caplog) -> None:
    caplog.set_level(logging.INFO)
    res = client.post("/api/v2/calibration/mark", json={"event": "backup_saved", "done": True})
    assert res.status_code == 200, res.text
    text = _text(caplog)
    assert "calibration plan: mark backup_saved requested" in text
    assert "calibration plan: marked backup_saved" in text
