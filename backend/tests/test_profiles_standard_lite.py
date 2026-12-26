"""The Standard and Lite install profiles."""

import json

import pytest
from app.config import HydraConfig
from app.features import build_manifest
from app.main import app
from app.system import monitor
from fastapi.testclient import TestClient

LITE_STREAMERS = ("spotify", "qobuz", "airplay", "dlna", "bluetooth", "aes67")
LITE_OFF = ("slimproto", "googlecast", "vban", "usb_input")


def _cfg(profile, **extra):
    return HydraConfig.model_validate({"system": {"install_profile": profile}, **extra})


def _available(profile):
    return {f["id"] for f in build_manifest(_cfg(profile))["features"] if f["available"]}


def test_standard_is_full_without_the_interface_features():
    missing = _available("full") - _available("standard")
    assert missing == {"audio_setup", "focusrite", "multichannel", "latency_test", "sub_tuning"}


def test_lite_features():
    have = _available("lite")
    assert set(LITE_STREAMERS) | {"room_eq", "volume", "ir", "home_assistant", "test_signals"} <= have
    off = set(LITE_OFF) | {"dba", "cluster", "confidence", "multichannel", "focusrite", "latency_test", "room_eq_wizard"}
    assert not off & have


def test_lite_forces_settings_off():
    renderers = {rid: {"enabled": True} for rid in (*LITE_OFF, "spotify")}
    cfg = _cfg("lite", renderers=renderers, multichannel={"enabled": True})
    assert cfg.system.node_role == "standalone"
    assert cfg.renderers.spotify.enabled and not cfg.multichannel.enabled
    assert not any(getattr(cfg.renderers, rid).enabled for rid in LITE_OFF)


def test_standard_keeps_sources_but_not_multichannel():
    cfg = _cfg("standard", renderers={"slimproto": {"enabled": True}}, multichannel={"enabled": True})
    assert cfg.renderers.slimproto.enabled and not cfg.multichannel.enabled


@pytest.mark.parametrize("profile", ["standard", "lite"])
def test_api_refuses_what_the_profile_leaves_out(tmp_path, monkeypatch, profile):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"system": {"install_profile": profile}}))
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(path))
    with TestClient(app) as client:
        assert client.get("/api/v2/focusrite/status").status_code == 404
        assert client.get("/api/v2/interfaces").json() == {"interfaces": []}
        assert client.post("/api/v2/interfaces/set-up", json={"device_id": "hw:1,0"}).status_code == 404
        body = {"step": "baseline", "meter": "a", "tested": "b"}
        assert client.post("/api/v2/latency-test", json=body).status_code == 404
        mc = client.get("/api/v2/multichannel").json()
        assert mc
        assert client.get("/api/confidence").status_code == (404 if profile == "lite" else 200)


@pytest.mark.parametrize("profile", ["standard", "lite"])
def test_updater_refuses_releases_older_than_the_profile(profile):
    res = monitor.install_github_release("a/b", "v7.3.0", profile)
    assert not res["ok"] and "v7.4" in res["error"]


def test_release_bundle_names():
    assert monitor._RELEASE_BUNDLES["lite"] == "arm64-lite"
    assert "standard" not in monitor._RELEASE_BUNDLES


def test_modules_left_out_are_not_offered():
    lite, standard = _cfg("lite"), _cfg("standard")
    for module in ("slimproto", "googlecast", "scarlett2", "fcp"):
        assert not monitor.module_offered(lite, module)
    assert monitor.module_offered(lite, "qobuz") and monitor.module_offered(lite, "camilladsp")
    assert monitor.module_offered(standard, "slimproto") and not monitor.module_offered(standard, "fcp")
