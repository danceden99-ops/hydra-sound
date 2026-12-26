"""Clear the rear sub's EQ cuts: only the cuts, in the live settings and in every DSP profile."""

import pytest
from app.config import DspProfileRear, EQBand
from app.main import app
from fastapi.testclient import TestClient

CUTS = [EQBand(type="Peaking", freq=58.23, gain=-8, q=4), EQBand(type="Peaking", freq=65.19, gain=-5.3, q=4)]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app, follow_redirects=False) as c:
        yield c


def _master_with_cuts(client, monkeypatch, reply):
    sent: list[dict] = []

    async def push(ip, port, method, path, payload=None, timeout_s=3.0, own=False):
        sent.append(payload)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr("app.network.dba_discovery.push_slave_command", push)
    store = client.app.state.config_store
    cfg = store.get()
    cfg.system.node_role = "master"
    cfg.dba.enabled = True
    cfg.dba.paired_slave_ip = "192.0.2.10"
    cfg.dba.rear_delay_ms, cfg.dba.absorption_trim_db = 15.08, 3.0
    cfg.dba.peq_bands = [b.model_copy() for b in CUTS]
    for profile in cfg.profiles.profiles:
        profile.dba_rear = DspProfileRear(rear_delay_ms=7.0, peq_bands=[b.model_copy() for b in CUTS])
    store.save(cfg)
    return store, sent


def test_only_the_cuts_go_and_the_rear_box_gets_them(client, monkeypatch):
    store, sent = _master_with_cuts(client, monkeypatch, {"ok": True})
    res = client.post("/api/dba/clear-eq").json()
    cfg = store.get()
    assert [b["freq"] for b in res["removed"]] == [58.23, 65.19]
    assert cfg.dba.peq_bands == [] and sent[-1]["peq_bands"] == []
    assert (cfg.dba.enabled, cfg.dba.rear_delay_ms, cfg.dba.absorption_trim_db) == (True, 15.08, 3.0)
    for profile in cfg.profiles.profiles:
        assert profile.dba_rear.peq_bands == [] and profile.dba_rear.rear_delay_ms == 7.0


def test_a_rear_box_that_does_not_answer_is_reported(client, monkeypatch):
    store, _ = _master_with_cuts(client, monkeypatch, RuntimeError("unreachable"))
    assert client.post("/api/dba/clear-eq").json()["slave"] == {"ok": False, "error": "unreachable"}
    assert store.get().dba.peq_bands == []


def test_refused_while_tuning_holds_the_settings(client, monkeypatch):
    store, sent = _master_with_cuts(client, monkeypatch, {"ok": True})
    monkeypatch.setattr(client.app.state.orchestrator, "locked_by", "Subwoofer tuning is running")
    assert client.post("/api/dba/clear-eq").status_code == 409
    assert len(store.get().dba.peq_bands) == 2 and not sent
