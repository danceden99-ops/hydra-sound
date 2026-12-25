"""The rear mute button: it reaches the rear DSP, is sent to the rear box, and survives profile fields."""

import pytest
from app.audio.dba_pipeline import (
    build_rear_dba_camilladsp_config,
    rear_dsp_differences,
)
from app.config import DBA_REAR_PROFILE_FIELDS, HydraConfig
from app.main import app
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app, follow_redirects=False) as c:
        yield c


def _mute(cfg: HydraConfig) -> dict:
    return build_rear_dba_camilladsp_config(cfg.dba, cfg.audio, cfg.volume, sample_rate=96000)


def test_mute_reaches_the_rear_dsp_and_is_seen_as_a_change() -> None:
    cfg = HydraConfig()
    playing = _mute(cfg)
    assert playing["filters"]["dba_trim_polarity"]["parameters"]["mute"] is False
    cfg.dba.rear_muted = True
    muted = _mute(cfg)
    assert muted["filters"]["dba_trim_polarity"]["parameters"]["mute"] is True
    assert rear_dsp_differences(muted, playing)


def test_a_profile_switch_does_not_unmute() -> None:
    assert "rear_muted" not in DBA_REAR_PROFILE_FIELDS


def test_nudge_mutes_and_unmutes(client, monkeypatch) -> None:
    sent: list[dict] = []
    reply: dict = {"dba": {}}  # an older rear box: no rear_muted in its answer

    async def push(ip, port, method, path, payload=None, timeout_s=3.0):
        sent.append(payload)
        return reply

    monkeypatch.setattr("app.network.dba_discovery.push_slave_command", push)
    store = client.app.state.config_store
    cfg = store.get()
    cfg.system.node_role = "master"
    cfg.dba.paired_slave_ip = "192.0.2.10"
    store.save(cfg)

    old = client.post("/api/dba/nudge", json={"rear_muted": True}).json()
    assert old["dba"]["rear_muted"] is True and sent[-1]["rear_muted"] is True
    assert old["slave"]["ok"] is False

    reply = {"dba": {"rear_muted": True}}
    assert client.post("/api/dba/nudge", json={"rear_muted": True}).json()["slave"] == reply
    assert client.post("/api/dba/nudge", json={"rear_muted": False}).json()["dba"]["rear_muted"] is False
