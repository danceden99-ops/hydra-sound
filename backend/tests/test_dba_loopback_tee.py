"""DBA Master feeds the AES67 sender's loopback; DBA Slave runs the rear filters in CamillaDSP."""

from __future__ import annotations

import pytest
from app.audio import camilladsp as cdsp
from app.audio.multichannel_runtime import ensure_loopback_clock
from app.audio.pipeline import AudioPipelineManager
from app.config import HydraConfig


def _cfg(role: str, dba: bool = True) -> HydraConfig:
    cfg = HydraConfig()
    cfg.system.node_role = role
    cfg.dba.enabled = dba
    cfg.audio.device_id = "hw:1,0"
    cfg.audio.resample_enabled = False
    cfg.volume.mode = "hardware"
    return cfg


def _use(monkeypatch, cfg) -> None:
    monkeypatch.setattr(cdsp, "_config_provider", lambda: cfg)


def test_master_with_dba_plays_to_the_tee_at_the_aes67_rate(monkeypatch) -> None:
    cfg = _cfg("master")
    _use(monkeypatch, cfg)
    data = cdsp.build_camilladsp_config(cfg.audio, cfg.volume, use_alsa_cdsp=True)
    assert data["devices"]["playback"]["device"] == cdsp.DBA_TEE_PCM
    assert data["devices"]["samplerate"] == cfg.dba.aes67_sample_rate
    assert "resampler" in data["devices"]


@pytest.mark.parametrize("role,dba", [("master", False), ("standalone", True), ("slave_dba", True)])
def test_no_tee_unless_master_with_dba(monkeypatch, role, dba) -> None:
    cfg = _cfg(role, dba)
    _use(monkeypatch, cfg)
    data = cdsp.build_camilladsp_config(cfg.audio, cfg.volume, use_alsa_cdsp=True)
    assert data["devices"]["playback"]["device"] != cdsp.DBA_TEE_PCM


def test_tee_pcm_copies_left_and_right_to_dac_and_loopback() -> None:
    text = cdsp.render_dba_tee_pcm("hw:1,0")
    assert 'slaves.dac.pcm "hw:1,0"' in text
    assert 'slaves.lb.pcm "hw:Loopback,0,1"' in text
    for line in ("ttable.0.0 1", "ttable.1.1 1", "ttable.0.2 1", "ttable.1.3 1"):
        assert line in text


def test_master_with_dba_always_runs_dsp(monkeypatch) -> None:
    cfg = _cfg("master")
    _use(monkeypatch, cfg)
    assert AudioPipelineManager.requires_dsp(cfg.audio, cfg.volume, None)
    _use(monkeypatch, _cfg("standalone", False))
    assert not AudioPipelineManager.requires_dsp(cfg.audio, cfg.volume, None)


def test_configure_alsa_cdsp_writes_the_tee_pcm(monkeypatch, tmp_path) -> None:
    cfg = _cfg("master")
    _use(monkeypatch, cfg)
    mgr = cdsp.CamillaDSPManager(config_path=tmp_path / "camilladsp.yml")
    monkeypatch.setattr(cdsp, "ensure_runtime_dirs", lambda: None)
    asound = tmp_path / "asound.conf"
    mgr.configure_alsa_cdsp(cfg.audio, cfg.volume, asound_conf_path=asound)
    body = asound.read_text()
    assert f"pcm.{cdsp.DBA_TEE_PCM} {{" in body
    assert "pcm.camilladsp {" in body


def test_slave_runs_the_rear_filters_in_camilladsp(monkeypatch) -> None:
    cfg = _cfg("slave_dba")
    cfg.dba.rear_delay_ms = 105.45
    _use(monkeypatch, cfg)
    assert AudioPipelineManager.requires_dsp(cfg.audio, cfg.volume, None)
    data = cdsp.build_camilladsp_config(cfg.audio, cfg.volume, use_alsa_cdsp=True)
    assert data["devices"]["capture"]["type"] == "Stdin"
    assert data["filters"]["dba_delay"]["parameters"]["delay"] == 105.45
    assert data["devices"]["samplerate"] == cfg.dba.aes67_sample_rate


def test_loopback_clock_follows_the_dac_on_a_dba_master(monkeypatch, tmp_path) -> None:
    cfg = _cfg("master")
    cfg.audio.device_id = "hw:CARD=AUDIO,DEV=0"
    _use(monkeypatch, cfg)
    conf = tmp_path / "hydra-aloop.conf"
    param = tmp_path / "timer_source"
    param.write_text("")
    out = ensure_loopback_clock(cfg, conf_path=conf, param_path=param)
    assert out["needed"] and out["reboot_needed"]
    assert "timer_source=AUDIO" in conf.read_text()
