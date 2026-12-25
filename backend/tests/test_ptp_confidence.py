"""The PTP clock confidence test (no linuxptp: both clocks are faked)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from app.main import app
from app.network.ptp import parse_pmc_output
from app.system import confidence, ptp_test
from fastapi.testclient import TestClient

GM = "b827eb.fffe.123456"


def _reading(state="SLAVE", offset=400.0, hardware=True, gm=GM, running=True) -> dict:
    return {
        "running": running, "port_state": state, "offset_ns": offset, "mean_path_delay_ns": 5000.0,
        "grandmaster": gm, "hardware": hardware,
    }


def _judge(*theirs: dict) -> tuple[bool, str]:
    samples = ptp_test.Samples()
    for t in theirs:
        samples.add(_reading("MASTER", 0.0), t)
    return samples.verdict()


def test_grandmaster_is_read_from_pmc() -> None:
    out = "grandmasterPriority2 128\n grandmasterIdentity b827eb.fffe.123456\n portState SLAVE\n"
    assert parse_pmc_output(out)["grandmaster"] == GM
    assert "gm_id" not in parse_pmc_output(out)  # what the stream announcements use is unchanged


def test_verdicts() -> None:
    ok, text = _judge(*[_reading(offset=-400.0)] * 30)
    assert ok and text.startswith("PASS:") and "0.4 us" in text
    assert _judge(*[_reading(offset=2000.0)] * 30)[1].startswith("PASS with caution")
    assert not _judge(*[_reading(offset=8000.0)] * 30)[0]
    # software timestamping is judged more loosely
    assert _judge(*[_reading(offset=60_000.0, hardware=False)] * 30)[1].startswith("PASS:")
    # one late sample in 30 does not decide, a lost lock or another clock does
    assert _judge(*[_reading()] * 29, _reading(offset=900_000.0))[0]
    assert "lost its lock" in _judge(*[_reading()] * 29, _reading("UNCALIBRATED"))[1]
    assert "different PTP clocks" in _judge(_reading(gm="aaaaaa.fffe.000000"))[1]
    assert "never locked" in _judge(_reading("LISTENING"))[1]
    assert "did not report" in _judge({"running": False})[1]


def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    return TestClient(app)


def test_scan_choose_and_run(tmp_path, monkeypatch) -> None:
    units = [
        {"name": "rear", "ip": "192.168.1.20", "port": 8000},
        {"name": "closet", "ip": "192.168.1.21", "port": 8000},
    ]

    async def ask(_client, base: str) -> dict:
        return {**_reading(), "name": "odroid"} if ".20:" in base else {"running": False, "problem": "needs a Hydra Sound update"}

    async def candidates(_state, search: bool) -> list[dict]:
        return units

    monkeypatch.setattr(ptp_test, "ask", ask)
    monkeypatch.setattr(ptp_test, "reading", lambda state: _reading("MASTER", 0.0))
    monkeypatch.setattr("app.api.confidence._ptp_candidates", candidates)
    monkeypatch.setattr(confidence, "DURATIONS", (0.3,))
    monkeypatch.setattr("app.api.confidence.DURATIONS", (1,))
    with _client(tmp_path, monkeypatch) as client:
        start = {"test": "ptp", "address": "192.168.1.20", "seconds": 1}
        assert client.post("/api/confidence/start", json=start).status_code == 409  # not scanned yet
        found = client.get("/api/confidence/ptp/scan").json()
        assert [(u["name"], u["running"]) for u in found["units"]] == [("odroid", True), ("closet", False)]
        assert client.post("/api/confidence/start", json={**start, "address": "192.168.1.21"}).status_code == 409
        assert client.post("/api/confidence/start", json=start).status_code == 200
        for _ in range(60):
            view = client.get("/api/confidence").json()
            if not view["running"]:
                break
            client.portal.call(asyncio.sleep, 0.1)
        assert view["result"]["ok"] and view["result"]["test"] == "ptp" and "PASS" in view["result"]["summary"]


@pytest.mark.parametrize("profile", ["full", "dba_slave"])
def test_every_profile_answers_the_question(tmp_path, monkeypatch, profile) -> None:
    with _client(tmp_path, monkeypatch) as client:
        cfg = client.app.state.config_store.get()
        cfg.system.install_profile = profile
        client.app.state.ptp_manager = SimpleNamespace(read_clock=lambda: None, stop=lambda: None)
        got = client.get("/api/confidence/peer/ptp").json()
    assert got["running"] is False and got["name"]
