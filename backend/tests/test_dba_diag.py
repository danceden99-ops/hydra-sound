"""The DBA / PTP diagnostics block in the log header."""

from __future__ import annotations

import json

import pytest
from app.config import HydraConfig
from app.main import app
from app.system import dba_diag
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app, follow_redirects=False) as c:
        yield c


def test_clock_endpoint_reports_utc_and_tai_offset(client) -> None:
    body = client.get("/api/dba/clock").json()
    assert body["utc_epoch_s"] > 1_700_000_000
    assert "tai_minus_utc_s" in body


def test_peer_clock_delta_is_signed_and_survives_a_dead_peer(monkeypatch) -> None:
    now = 1_800_000_000.0
    monkeypatch.setattr(dba_diag.time, "time", lambda: now)
    text = dba_diag.peer_clock_delta("10.0.0.2", fetch=lambda _u: json.dumps({"utc_epoch_s": now - 37}).encode())
    assert "-37.000 s" in text
    assert "unreachable" in dba_diag.peer_clock_delta("10.0.0.2", fetch=lambda _u: (_ for _ in ()).throw(OSError("down")))


def test_diagnostics_lines_are_comments_and_never_raise() -> None:
    lines = dba_diag.collect_dba_diagnostics(HydraConfig())
    assert lines[0].startswith("# =====") and all(ln.startswith("#") for ln in lines)
    text = "\n".join(lines)
    assert "# clock: utc_epoch_s=" in text and "--- ptp ---" in text and "--- loopback ---" in text


def test_log_download_carries_the_diagnostics(client) -> None:
    body = client.get("/api/system/logs/download").text
    assert "DBA / PTP diagnostics" in body
