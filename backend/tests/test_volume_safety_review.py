"""Volume safety review: caps when leaving Disabled, no silent mute off USB, confirm only when Disabled."""

from __future__ import annotations

import pytest
from app.audio.camilladsp import build_camilladsp_config, usb_safety_mute_needed
from app.config import AudioOutputConfig, VolumeConfig
from app.main import app
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app, follow_redirects=False) as c:
        yield c


def _usb(monkeypatch, value: bool) -> None:
    monkeypatch.setattr("app.audio.camilladsp.is_usb_audio_device", lambda *_a, **_k: value)


def test_non_usb_output_is_not_muted_by_the_usb_safety(monkeypatch) -> None:
    _usb(monkeypatch, False)
    cfg = build_camilladsp_config(AudioOutputConfig(), VolumeConfig(mode="disabled"), use_alsa_cdsp=True)
    assert "safety_mute" not in cfg["filters"]
    assert not usb_safety_mute_needed(AudioOutputConfig(), VolumeConfig(mode="disabled"))


def test_usb_output_stays_muted_until_confirmed(monkeypatch) -> None:
    _usb(monkeypatch, True)
    vol = VolumeConfig(mode="disabled", usb_disabled_confirmed=False)
    assert usb_safety_mute_needed(AudioOutputConfig(), vol)
    assert "safety_mute" in build_camilladsp_config(AudioOutputConfig(), vol, use_alsa_cdsp=True)["filters"]
    vol.usb_disabled_confirmed = True
    assert not usb_safety_mute_needed(AudioOutputConfig(), vol)


@pytest.mark.parametrize("target", ["hardware", "software"])
def test_leaving_disabled_applies_the_safe_cap(client, target) -> None:
    assert client.put("/api/config/volume", json={"mode": "disabled", "max_volume": 100}).status_code == 200
    res = client.put("/api/config/volume", json={"mode": target, "max_volume": 100})
    assert res.status_code == 200
    # a hardware mixer that is missing falls back to software, which has the same cap
    assert res.json()["volume"]["max_volume"] <= 70


def test_confirm_usb_disabled_is_rejected_outside_disabled_mode(client) -> None:
    assert client.put("/api/config/volume", json={"mode": "software", "max_volume": 50}).status_code == 200
    res = client.post("/api/volume/confirm-usb-disabled")
    assert res.status_code == 409


def test_renderer_settings_can_be_saved(client) -> None:
    body = client.get("/api/v2/config").json()["renderers"]
    assert client.put("/api/config/renderers", json=body).status_code == 200
