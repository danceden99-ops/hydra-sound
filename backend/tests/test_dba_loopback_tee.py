"""DBA Master feeds the AES67 sender's loopback; DBA Slave runs the rear filters in CamillaDSP."""

from __future__ import annotations

import pytest
from app.audio import camilladsp as cdsp
from app.audio.multichannel_runtime import ensure_loopback_clock
from app.audio.pipeline import AudioPipelineManager
from app.config import HydraConfig
from app.output import engine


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


def test_tee_pcm_is_the_dac_with_a_file_plugin_copy() -> None:
    text = cdsp.render_dba_tee_pcm("hw:1,0", "exec /usr/bin/python3 -I -S /x/dba_tee_sink.py /run/hydrasound/dba_tee.sock")
    assert f"pcm.{cdsp.DBA_TEE_PCM} {{" in text and "type plug" in text
    assert "type file" in text and 'slave.pcm "hw:1,0"' in text and 'format "wav"' in text
    assert 'file "|exec /usr/bin/python3 -I -S /x/dba_tee_sink.py /run/hydrasound/dba_tee.sock"' in text
    assert "Loopback" not in text and "type multi" not in text


def test_master_with_dba_always_runs_dsp(monkeypatch) -> None:
    cfg = _cfg("master")
    _use(monkeypatch, cfg)
    assert AudioPipelineManager.requires_dsp(cfg.audio, cfg.volume, None)
    _use(monkeypatch, _cfg("standalone", False))
    assert not AudioPipelineManager.requires_dsp(cfg.audio, cfg.volume, None)


def test_configure_alsa_cdsp_writes_the_tee_pcm(monkeypatch, tmp_path) -> None:
    cfg = _cfg("master")
    _use(monkeypatch, cfg)
    mgr = engine.CamillaDSPManager(config_path=tmp_path / "camilladsp.yml")
    monkeypatch.setattr(engine, "ensure_runtime_dirs", lambda: None)
    monkeypatch.setattr(cdsp, "probe_dba_tee", lambda: "")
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


def test_dba_master_no_longer_clocks_the_loopback_and_removes_the_old_file(monkeypatch, tmp_path) -> None:
    cfg = _cfg("master")
    cfg.audio.device_id = "hw:CARD=AUDIO,DEV=0"
    _use(monkeypatch, cfg)
    conf = tmp_path / "hydra-aloop.conf"
    conf.write_text("# Written by Hydra Sound (DBA Master): clock the loopback from the output card.\noptions snd-aloop timer_source=AUDIO\n")
    param = tmp_path / "timer_source"
    param.write_text("AUDIO" + ",(null)" * 31 + "\n")
    out = ensure_loopback_clock(cfg, conf_path=conf, param_path=param)
    assert not out["needed"] and not out["reboot_needed"]
    assert not conf.exists()


def test_loopback_clock_cleanup_leaves_other_files_alone(monkeypatch, tmp_path) -> None:
    cfg = _cfg("master")
    _use(monkeypatch, cfg)
    conf = tmp_path / "hydra-aloop.conf"
    conf.write_text("options snd-aloop timer_source=hw:2\n")  # not written by the DBA code
    ensure_loopback_clock(cfg, conf_path=conf, param_path=tmp_path / "timer_source")
    assert conf.exists()


def test_delay_summary_splits_alignment_and_front_fir() -> None:
    from app.system.dba_diag import delay_summary

    cfg = _cfg("master")
    cfg.dba.rear_delay_ms = 105.45
    cfg.dba.front_extra_latency_ms = 85.0
    text = delay_summary(cfg.dba)
    assert "rear_delay=105.45ms (alignment 20.45 + front_fir 85.00)" in text


def test_profile_push_logs_before_and_after_delay(monkeypatch, tmp_path, caplog) -> None:
    import logging

    from app.main import app
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app, follow_redirects=False) as c:
        dba = c.get("/api/dba/config").json().get("dba") or {}
        dba = {**dba, "rear_delay_ms": 20.88, "front_extra_latency_ms": 0.0}
        with caplog.at_level(logging.INFO):
            assert c.put("/api/dba/profile", json=dba).status_code == 200
    assert any("DBA delay [profile received" in r.message and "-> 20.88ms" in r.message for r in caplog.records)


def test_camilla_diag_lists_active_dba_filters(tmp_path, monkeypatch) -> None:
    from app.system import dba_diag

    (tmp_path / "camilladsp.yml").write_text(
        "devices: {samplerate: 96000}\nfilters:\n  dba_delay:\n    type: Delay\n    parameters: {delay: 20.88, unit: ms}\npipeline: []\n"
    )
    monkeypatch.setattr("app.audio.camilladsp._default_camilla_config_path", lambda: tmp_path / "camilladsp.yml")
    text = "\n".join(dba_diag._camilla_section())
    assert "dba_delay: Delay" in text and "20.88" in text


def test_tee_falls_back_to_the_dac_alone_when_it_cannot_be_opened(monkeypatch, tmp_path) -> None:
    cfg = _cfg("master")
    _use(monkeypatch, cfg)
    monkeypatch.setattr(engine, "ensure_runtime_dirs", lambda: None)
    monkeypatch.setattr(cdsp, "probe_dba_tee", lambda: "aplay failed: No such device")
    mgr = engine.CamillaDSPManager(config_path=tmp_path / "camilladsp.yml")
    try:
        mgr.configure_alsa_cdsp(cfg.audio, cfg.volume, asound_conf_path=tmp_path / "asound.conf")
        text = (mgr.template_path).read_text()
        assert cdsp.DBA_TEE_PCM not in text
        assert "hw:1,0" in text
        assert "No such device" in cdsp.tee_failure
    finally:
        cdsp.tee_failure = ""


def test_tee_probe_treats_a_busy_dac_as_ok(monkeypatch) -> None:
    import subprocess

    def fake(*a, **k):
        return subprocess.CompletedProcess(a, 1, "", "aplay: main:831: audio open error: Device or resource busy")

    monkeypatch.setattr(cdsp.subprocess, "run", fake)
    assert cdsp.probe_dba_tee() == ""


def test_loopback_clock_uses_the_card_id_not_the_shifting_number(tmp_path) -> None:
    from app.audio.multichannel_runtime import _stable_card_id

    (tmp_path / "card3").mkdir()
    (tmp_path / "card3" / "id").write_text("AUDIO\n")
    assert _stable_card_id("3", proc=tmp_path) == "AUDIO"
    assert _stable_card_id("AUDIO", proc=tmp_path) == "AUDIO"


def test_loopback_clock_lines_compare_live_and_configured(tmp_path) -> None:
    from app.system.dba_diag import loopback_clock_lines

    (tmp_path / "card3").mkdir()
    (tmp_path / "card3" / "id").write_text("AUDIO\n")
    param, conf = tmp_path / "timer_source", tmp_path / "hydra-aloop.conf"
    conf.write_text("# x\noptions snd-aloop timer_source=3\n")
    assert "reboot" in " ".join(loopback_clock_lines(param, conf, tmp_path))
    param.write_text("3\n")
    assert "matches the configured card" in " ".join(loopback_clock_lines(param, conf, tmp_path))


def test_config_save_logs_dba_changes_with_caller(tmp_path, caplog) -> None:
    from app.config import ConfigStore

    store = ConfigStore(tmp_path / "config.json")
    cfg = store.get()
    cfg.dba.rear_delay_ms = 20.88
    cfg.dba.absorption_trim_db = -4.5
    with caplog.at_level("INFO"):
        store.save(cfg)
        store.save(cfg)
    lines = [r.message for r in caplog.records if "DBA config saved" in r.message]
    assert len(lines) == 1
    assert "rear_delay_ms" in lines[0] and "20.88" in lines[0] and "trim_db" in lines[0]
    assert "caller=test_config_save_logs_dba_changes_with_caller" in lines[0]


def test_loopback_clock_reads_the_first_instance_of_the_module_parameter(tmp_path) -> None:
    from app.system.dba_diag import loopback_clock_lines

    (tmp_path / "card1").mkdir()
    (tmp_path / "card1" / "id").write_text("AUDIO\n")
    (tmp_path / "card3").mkdir()
    (tmp_path / "card3" / "id").write_text("vc4hdmi1\n")
    param, conf = tmp_path / "timer_source", tmp_path / "hydra-aloop.conf"
    conf.write_text("options snd-aloop timer_source=AUDIO\n")
    param.write_text("1" + ",(null)" * 31 + "\n")
    assert "matches the configured card" in " ".join(loopback_clock_lines(param, conf, tmp_path))
    param.write_text("3" + ",(null)" * 31 + "\n")  # a stale card number that now belongs to HDMI
    assert "NOT active" in " ".join(loopback_clock_lines(param, conf, tmp_path))
