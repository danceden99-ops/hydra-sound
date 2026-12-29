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


# ---- audit 2026-12-24: the maximum volume holds in every setup


def _script(tmp_path, state: str | None, limit: str = "      limit: -10.93\n") -> list[float]:
    import subprocess
    from pathlib import Path

    import yaml

    (tmp_path / "camilladsp_in.yml").write_text(f"devices:\n  samplerate: $samplerate$\nfilters:\n  master_volume:\n    parameters:\n      fader: Aux1\n{limit}")
    path = tmp_path / "camilladsp_state.yml"
    path.unlink(missing_ok=True)
    wanted = tmp_path / "hydra_volume.yml"
    wanted.unlink(missing_ok=True)
    if state is not None:
        wanted.write_text(state)
    script = Path(__file__).resolve().parents[2] / "scripts" / "camilla_cdsp_config.sh"
    subprocess.run(["bash", str(script), "S32_LE", "96000", "2"], check=True, env={"PATH": "/usr/bin:/bin", "HYDRA_CONFIG_PATH": str(tmp_path / "config.json")})
    if not path.exists():
        return []
    data = yaml.safe_load(path.read_text())
    return [data["volume"][1], data["mute"][1]]


def _state(db: float) -> str:
    return f"config_path: x\nmute:\n- false\n- false\n- false\n- false\n- false\nvolume:\n- 0.0\n- {db}\n- 0.0\n- 0.0\n- 0.0\n"


def test_a_stream_never_starts_above_the_limit(tmp_path) -> None:
    """CamillaDSP starts at its state file's volume (0 dB without one) and ignores its limit until the ramp is over."""
    assert _script(tmp_path, _state(-30.5)) == [-30.5, False]  # untouched
    assert _script(tmp_path, _state(-10.93)) == [-10.93, False]
    for bad in (None, "", "volume: [", _state(0.0), _state(-10.5)):
        assert _script(tmp_path, bad) == [-80.0, True]
    assert _script(tmp_path, None, limit="") == []  # no software volume: nothing to do


def _master(**mc) -> object:
    from app.config import HydraConfig

    return HydraConfig.model_validate(
        {
            "system": {"node_role": "master"},
            "outputs": [{"id": "bus1", "volume": {"mode": "hardware", "max_volume": 100, "current_volume": 90}}],
            "multichannel": {"device_id": "hw:4,0", **mc},
        }
    )


def test_the_dacs_own_volume_is_not_used_where_it_cannot_reach_every_output() -> None:
    from app.audio import camilladsp as cdsp

    cfg = _master()
    assert cdsp.enforce_software_volume(cfg) == "" and cfg.volume.mode == "hardware"
    cfg.dba.enabled = True  # the rear gets a copy taken before the DAC's volume control
    assert "rear DBA" in cdsp.enforce_software_volume(cfg)
    assert (cfg.volume.mode, cfg.volume.max_volume, cfg.volume.current_volume) == ("software", 70, 70)
    cfg = _master(enabled=True)
    assert "Multichannel" in cdsp.enforce_software_volume(cfg) and cfg.volume.mode == "software"


def test_choosing_the_dacs_volume_is_refused_with_the_dba_on(client) -> None:
    cfg = client.app.state.config_store.get()
    cfg.system.node_role, cfg.dba.enabled = "master", True
    r = client.put("/api/config/volume", json={"mode": "hardware"}).json()
    assert r["volume"]["mode"] == "software" and r["fallback_to_software"] and "rear DBA" in r["hardware_error"]


def test_full_level_must_be_confirmed_for_the_multichannel_device_itself(monkeypatch) -> None:
    from app.audio import camilladsp as cdsp
    from app.config import AudioOutputConfig, VolumeConfig

    cfg = _master(enabled=True)
    monkeypatch.setattr(cdsp, "_config_provider", lambda: cfg)
    monkeypatch.setattr("app.audio.camilladsp.is_usb_audio_device", lambda dev, *_a: dev == "hw:4,0")
    vol = VolumeConfig(mode="disabled", usb_disabled_confirmed=False)
    assert cdsp.usb_safety_mute_needed(AudioOutputConfig(device_id="hw:0,0"), vol)


def test_leaving_the_subwoofer_receiver_mode_lowers_the_volume(client) -> None:
    cfg = client.app.state.config_store.get()
    cfg.volume.mode = "software"
    body = cfg.renderers.model_dump()
    body["aes67"].update(enabled=True, sub_receiver=True)
    client.put("/api/config/renderers", json=body)
    cfg.volume.max_volume = cfg.volume.current_volume = 100
    cfg.volume.power_on_volume = 30
    body["aes67"].update(sub_receiver=False)
    client.put("/api/config/renderers", json=body)
    assert (cfg.volume.max_volume, cfg.volume.current_volume) == (70, 30)


def test_the_maximum_can_be_raised_and_stays_raised(client) -> None:
    """The settings page sends only the changed fields. They must not read as a mode or curve change."""
    cfg = client.app.state.config_store.get()

    def apply(payload: dict) -> None:
        r = client.post("/api/v2/apply", json={"sections": [{"section": "volume", "payload": payload}]})
        assert r.status_code == 200 and r.json()["ok"], r.text

    cfg.volume.mode, cfg.volume.curve, cfg.volume.max_volume, cfg.volume.current_volume = "software", "logarithmic", 70, 70
    apply({"max_volume": 100})
    assert (cfg.volume.mode, cfg.volume.max_volume, cfg.volume.current_volume) == ("software", 100, 70)
    for payload in ({"power_on_volume": 40}, {"step_size": 5}, {"max_volume": 90}):
        apply(payload)
    assert (cfg.volume.max_volume, cfg.volume.power_on_volume) == (90, 40)
    cfg.volume.curve, cfg.volume.max_volume = "linear", 25
    apply({"max_volume": 60})
    assert cfg.volume.max_volume == 60
    cfg.volume.mode, cfg.volume.curve, cfg.volume.max_volume = "disabled", "logarithmic", 100
    apply({"mode": "software"})  # turning volume control on still starts from the safe value
    assert cfg.volume.max_volume == 70


def test_a_directly_started_camilladsp_is_only_muted_where_hydra_unmutes_it(tmp_path, monkeypatch) -> None:
    """The line input was silent with software volume: the main volume was muted and never released."""
    import subprocess

    from app.audio import camilladsp as cdsp
    from app.config import VolumeConfig

    seen = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **_k: seen.append(cmd) or type("P", (), {"poll": lambda _s: None, "stdout": None})())
    data = build_camilladsp_config(AudioOutputConfig(), VolumeConfig(mode="software"))
    assert data["filters"]["master_volume"]["parameters"]["fader"] == "Aux1"
    cdsp.CamillaDSPManager(tmp_path / "c.yml")._launch_camilla_process(data, AudioOutputConfig(), VolumeConfig(mode="software"), "test")
    assert "--mute1" in seen[0] and "--gain1=-80.0" in seen[0]
    assert "--mute" not in seen[0] and "--gain=-80.0" not in seen[0]
