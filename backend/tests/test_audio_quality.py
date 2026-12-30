"""Tests for audio-quality behaviour: output format/dither, DSP headroom,
max-volume invariants, mixer unity, Loopback warning and renderer settings."""

from __future__ import annotations

import itertools
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.audio import alsa as alsa_mod
from app.audio import camilladsp as cdsp_mod
from app.audio import camilladsp_levels as cdsp_levels
from app.audio.camilladsp import (
    build_camilladsp_config,
    compute_dsp_headroom_gain_db,
    get_effective_max_volume,
    percent_to_db,
    resolve_output_format,
)
from app.config import (
    AudioOutputConfig,
    EQBand,
    EQPreset,
    HydraConfig,
    RoomEQConfig,
    VolumeConfig,
)
from app.output import engine
from app.system.health import evaluate_health

# Playback section of /proc/asound/cardX/stream0 for an SMSL PO100 (XMOS USB->S/PDIF).
PO100_STREAM0 = """
SMSL SMSL USB AUDIO at usb-xhci-hcd.0-2, high speed : USB Audio

Playback:
  Status: Stop
  Interface 1
    Altset 1
    Format: S32_LE
    Channels: 2
    Rates: 44100, 48000, 88200, 96000, 176400, 192000, 352800, 384000, 705600, 768000
    Bits: 32
  Interface 1
    Altset 2
    Format: S32_LE
    Channels: 2
    Rates: 44100, 48000, 88200, 96000, 176400, 192000, 352800, 384000, 705600, 768000
    Bits: 24
  Interface 1
    Altset 3
    Format: SPECIAL DSD_U32_BE
    Channels: 2
    Bits: 32
"""


@pytest.fixture
def po100(monkeypatch):
    """Pretend hw:1,0 is a PO100 (S32_LE only)."""
    formats = alsa_mod.parse_camilla_formats(PO100_STREAM0)
    monkeypatch.setattr(cdsp_levels, "supported_camilla_formats", lambda dev: formats)
    monkeypatch.setattr(cdsp_levels, "select_best_pcm_format", lambda dev: formats[0])
    return formats


# ---------------------------------------------------------------------------
# Item 1: output format and dither
# ---------------------------------------------------------------------------


def test_parse_po100_reports_only_s32():
    assert alsa_mod.parse_camilla_formats(PO100_STREAM0) == ("S32_LE",)


def test_parse_formats_orders_best_first():
    text = "Format: S16_LE\nFormat: S24_3LE\nFormat: S32_LE"
    assert alsa_mod.parse_camilla_formats(text) == ("S32_LE", "S24_3_LE", "S16_LE")


def test_24bit_request_on_s32_only_device_uses_s32_with_24bit_dither(po100):
    audio = AudioOutputConfig(
        device_id="hw:1,0", resample_enabled=True, resample_rate=96000, resample_bit_depth=24,
        dither_24bit_spdif=False,
    )
    assert resolve_output_format(audio) == ("S32_LE", 24)
    cfg = build_camilladsp_config(audio, VolumeConfig(mode="software"), use_alsa_cdsp=True)
    assert cfg["devices"]["playback"]["format"] == "S32_LE"
    assert cfg["filters"]["dsp_dither"]["parameters"]["bits"] == 24


def test_16bit_request_on_s32_only_device_dithers_to_16(po100):
    audio = AudioOutputConfig(device_id="hw:1,0", resample_enabled=True, resample_bit_depth=16)
    assert resolve_output_format(audio) == ("S32_LE", 16)


def test_users_po100_setup_32bit_plus_spdif_dither(po100):
    """96 kHz / 32-bit, software volume, 24-bit S/PDIF dither on (the user's setup)."""
    audio = AudioOutputConfig(
        device_id="hw:1,0", resample_enabled=True, resample_rate=96000, resample_bit_depth=32,
        dither_24bit_spdif=True,
    )
    vol = VolumeConfig(mode="software", max_volume=70)
    cfg = build_camilladsp_config(audio, vol, use_alsa_cdsp=True)
    assert cfg["devices"]["samplerate"] == 96000
    assert cfg["devices"]["playback"]["format"] == "S32_LE"
    assert cfg["filters"]["dsp_dither"]["parameters"] == {"type": "Flat", "bits": 24, "amplitude": 2.0}
    assert "dsp_limiter" not in cfg["filters"]
    # 70% log max is ~-10.9 dB, already more than the 3 dB headroom: no extra gain.
    assert "dsp_headroom" not in cfg["filters"]


def test_true_32bit_output_without_link_dither_is_undithered(po100):
    audio = AudioOutputConfig(
        device_id="hw:1,0", resample_enabled=True, resample_bit_depth=32, dither_24bit_spdif=False
    )
    assert resolve_output_format(audio) == ("S32_LE", None)
    cfg = build_camilladsp_config(audio, VolumeConfig(mode="software"), use_alsa_cdsp=True)
    assert "dsp_dither" not in cfg["filters"]


def test_link_dither_defaults_on():
    assert AudioOutputConfig().dither_24bit_spdif is True
    assert HydraConfig().audio.dither_24bit_spdif is True


def test_stored_config_keeps_explicit_dither_off():
    cfg = HydraConfig.model_validate({"audio": {"dither_24bit_spdif": False}})
    assert cfg.audio.dither_24bit_spdif is False


def test_native_24bit_dac_still_gets_native_container(monkeypatch):
    monkeypatch.setattr(cdsp_levels, "supported_camilla_formats", lambda dev: ("S24_3_LE", "S16_LE"))
    assert cdsp_mod.bit_depth_to_alsa_format(24, "hw:2,0") == "S24_3_LE"
    monkeypatch.setattr(cdsp_levels, "supported_camilla_formats", lambda dev: ("S32_LE", "S24_3_LE"))
    assert cdsp_mod.bit_depth_to_alsa_format(24, "hw:2,0") == "S24_3_LE"


def test_outgoing_status_reports_dither_bits(po100, tmp_path):
    from app.audio.pipeline import AudioPipelineManager
    from app.orchestrator.manager import StreamOrchestrator

    orch = StreamOrchestrator(AudioPipelineManager(engine.CamillaDSPManager(config_path=tmp_path / "c.yml")))
    cfg = HydraConfig()
    cfg.audio.device_id = "hw:1,0"
    cfg.audio.resample_enabled = True
    cfg.audio.resample_bit_depth = 32
    cfg.volume.mode = "software"
    orch.refresh_outgoing_format(cfg)
    assert orch.stream.outgoing_dither_bits == 24

    cfg.audio.resample_enabled = False
    cfg.volume.mode = "disabled"
    orch.refresh_outgoing_format(cfg)
    assert orch.stream.outgoing_dither_bits is None  # bit-perfect bypass: no dither


# ---------------------------------------------------------------------------
# Item 4: headroom replaces the -0.1 dB limiter
# ---------------------------------------------------------------------------


def test_headroom_added_when_resampling_without_software_volume(po100):
    audio = AudioOutputConfig(device_id="hw:1,0", resample_enabled=True)
    cfg = build_camilladsp_config(audio, VolumeConfig(mode="hardware"), use_alsa_cdsp=True)
    assert cfg["filters"]["dsp_headroom"]["parameters"]["gain"] == -3.0
    assert "dsp_limiter" not in cfg["filters"]


def test_headroom_folded_into_software_max():
    audio = AudioOutputConfig(resample_enabled=True, dsp_headroom_db=3.0)
    assert compute_dsp_headroom_gain_db(audio, VolumeConfig(mode="software", max_volume=70)) == 0.0
    assert compute_dsp_headroom_gain_db(audio, VolumeConfig(mode="software", max_volume=100)) == -3.0
    near_max = VolumeConfig(mode="software", max_volume=99)
    expected = round(min(0.0, -3.0 - percent_to_db(99, "logarithmic")), 2)
    assert compute_dsp_headroom_gain_db(audio, near_max) == expected
    assert -3.0 < expected < 0.0


def test_no_headroom_without_resampling_or_eq():
    audio = AudioOutputConfig(resample_enabled=False)
    assert compute_dsp_headroom_gain_db(audio, VolumeConfig(mode="software", max_volume=100)) == 0.0


def test_headroom_can_be_disabled():
    audio = AudioOutputConfig(resample_enabled=True, dsp_headroom_db=0.0)
    assert compute_dsp_headroom_gain_db(audio, VolumeConfig(mode="hardware")) == 0.0


def test_headroom_setting_is_bounded():
    with pytest.raises(ValidationError):
        AudioOutputConfig(dsp_headroom_db=-1.0)
    with pytest.raises(ValidationError):
        AudioOutputConfig(dsp_headroom_db=20.0)


# ---------------------------------------------------------------------------
# Max-volume protection invariants (must hold for every combination)
# ---------------------------------------------------------------------------


def _eq_cfg(boost_db: float) -> RoomEQConfig:
    preset = EQPreset(
        id="p1",
        name="t",
        bands=[EQBand(type="Peaking", freq=100.0, gain=boost_db, q=1.0, channel="both", enabled=True)],
    )
    return RoomEQConfig(enabled=True, active_preset_id="p1", presets=[preset])


@pytest.mark.parametrize(
    "mode,max_volume,curve,resample,bits,eq_boost,headroom,link_dither",
    list(
        itertools.product(
            ["disabled", "hardware", "software"],
            [1, 25, 70, 100],
            ["logarithmic", "linear"],
            [False, True],
            [16, 24, 32],
            [None, -4.0, 6.0],
            [0.0, 3.0, 12.0],
            [False, True],
        )
    ),
)
def test_no_positive_gain_and_volume_limit_preserved(
    po100, monkeypatch, mode, max_volume, curve, resample, bits, eq_boost, headroom, link_dither
):
    monkeypatch.delenv("HYDRA_HARD_MAX_VOLUME", raising=False)
    audio = AudioOutputConfig(
        device_id="hw:1,0",
        resample_enabled=resample,
        resample_bit_depth=bits,
        dsp_headroom_db=headroom,
        dither_24bit_spdif=link_dither,
    )
    vol = VolumeConfig(mode=mode, max_volume=max_volume, curve=curve, usb_disabled_confirmed=True)
    eq = _eq_cfg(eq_boost) if eq_boost is not None else None
    for use_cdsp in (False, True):
        cfg = build_camilladsp_config(audio, vol, use_alsa_cdsp=use_cdsp, eq_cfg=eq)
        filters = cfg["filters"]
        assert "dsp_limiter" not in filters
        for name, f in filters.items():
            if f["type"] == "Gain":
                assert f["parameters"]["gain"] <= 0.0, name
        if mode == "software":
            limit = filters["master_volume"]["parameters"]["limit"]
            assert limit == round(percent_to_db(get_effective_max_volume(vol), curve), 2)
            assert limit <= 0.0
        else:
            assert "master_volume" not in filters


def test_hard_cap_env_still_lowers_volume_limit(monkeypatch):
    monkeypatch.setenv("HYDRA_HARD_MAX_VOLUME", "40")
    audio = AudioOutputConfig(resample_enabled=True)
    vol = VolumeConfig(mode="software", max_volume=100)
    cfg = build_camilladsp_config(audio, vol, use_alsa_cdsp=True)
    assert cfg["filters"]["master_volume"]["parameters"]["limit"] == round(percent_to_db(40), 2)


def test_usb_safety_mute_unchanged(monkeypatch):
    monkeypatch.setattr("app.audio.camilladsp.is_usb_audio_device", lambda *_a, **_k: True)
    audio = AudioOutputConfig(resample_enabled=True)
    vol = VolumeConfig(mode="disabled", usb_disabled_confirmed=False)
    cfg = build_camilladsp_config(audio, vol, use_alsa_cdsp=True)
    assert cfg["filters"]["safety_mute"]["parameters"] == {"gain": -80.0, "mute": True}
    assert cfg["pipeline"][0]["names"] == ["safety_mute"]


# ---------------------------------------------------------------------------
# Item 5: hardware mixer unity / dB handling
# ---------------------------------------------------------------------------


def _fake_amixer(sget_output: str, calls: list):
    def run(cmd, **_kwargs):
        calls.append(cmd)
        if "scontrols" in cmd:
            return SimpleNamespace(returncode=0, stdout="Simple mixer control 'PCM',0\n", stderr="")
        if "sget" in cmd:
            return SimpleNamespace(returncode=0, stdout=sget_output, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return run


ABOVE_ZERO_MIXER = """Simple mixer control 'PCM',0
  Capabilities: pvolume pswitch
  Playback channels: Front Left - Front Right
  Limits: Playback 0 - 255
  Front Left: Playback 255 [100%] [6.00dB] [on]
  Front Right: Playback 255 [100%] [6.00dB] [on]
"""

NO_DB_MIXER = """Simple mixer control 'PCM',0
  Capabilities: pvolume
  Playback channels: Front Left - Front Right
  Limits: Playback 0 - 100
  Front Left: Playback 80 [80%]
"""


def _controller():
    from app.output.volume import VolumeController

    return VolumeController(engine.CamillaDSPManager(config_path=Path("/tmp/hydra-test-c.yml")))


def test_unity_reset_uses_0db_on_mixer_with_positive_gain(monkeypatch):
    from app.audio import alsa
    from app.output import volume as vc

    calls: list = []
    fake = _fake_amixer(ABOVE_ZERO_MIXER, calls)
    monkeypatch.setattr(vc.subprocess, "run", fake)
    monkeypatch.setattr(alsa.subprocess, "run", fake)
    ctrl = _controller()
    ctrl._reset_hardware_mixer_unity("hw:1,0", VolumeConfig(mode="software"))
    sset = [c for c in calls if "sset" in c]
    assert sset and sset[-1][-1] == "0.00dB"
    assert "-M" not in sset[-1]


def test_hardware_volume_never_above_0db_on_positive_gain_mixer(monkeypatch):
    from app.audio import alsa
    from app.output import volume as vc

    calls: list = []
    fake = _fake_amixer(ABOVE_ZERO_MIXER, calls)
    monkeypatch.setattr(vc.subprocess, "run", fake)
    monkeypatch.setattr(alsa.subprocess, "run", fake)
    ctrl = _controller()
    vol = VolumeConfig(mode="hardware", max_volume=100, current_volume=100)
    ctrl._apply_hardware_alsa("hw:1,0", vol)
    target = [c for c in calls if "sset" in c][-1][-1]
    assert target.endswith("dB") and float(target[:-2]) <= 0.0


def test_hardware_volume_clamped_to_max(monkeypatch):
    from app.audio import alsa
    from app.output import volume as vc

    calls: list = []
    fake = _fake_amixer(ABOVE_ZERO_MIXER, calls)
    monkeypatch.setattr(vc.subprocess, "run", fake)
    monkeypatch.setattr(alsa.subprocess, "run", fake)
    ctrl = _controller()
    vol = VolumeConfig(mode="hardware", max_volume=50, current_volume=95)
    ctrl._apply_hardware_alsa("hw:1,0", vol)
    target = [c for c in calls if "sset" in c][-1][-1]
    assert float(target[:-2]) == pytest.approx(percent_to_db(50, "logarithmic"), abs=0.01)


def test_mixer_without_db_scale_still_uses_percent(monkeypatch):
    from app.audio import alsa
    from app.output import volume as vc

    calls: list = []
    fake = _fake_amixer(NO_DB_MIXER, calls)
    monkeypatch.setattr(vc.subprocess, "run", fake)
    monkeypatch.setattr(alsa.subprocess, "run", fake)
    ctrl = _controller()
    ctrl._reset_hardware_mixer_unity("hw:1,0", VolumeConfig(mode="software"))
    sset = [c for c in calls if "sset" in c][-1]
    assert sset[-1] == "100%" and "-M" in sset


# ---------------------------------------------------------------------------
# Item 3: Loopback fallback warning
# ---------------------------------------------------------------------------


def test_loopback_fallback_is_flagged_yellow():
    res = evaluate_health({}, {}, loopback_fallback=True)
    assert res["level"] == "yellow"
    assert any(i["key"] == "dsp_loopback" for i in res["issues"])
    assert evaluate_health({}, {})["level"] == "green"


# ---------------------------------------------------------------------------
# Item 2: renderer-side processing
# ---------------------------------------------------------------------------


def test_go_librespot_normalisation_disabled_by_default(tmp_path, monkeypatch):
    import yaml
    from app.renderers import spotify as sp

    monkeypatch.setattr(sp, "GO_LIBRESPOT_CONFIG_DIR", tmp_path)
    r = sp.SpotifyRenderer()
    cfg = HydraConfig()
    r._write_go_librespot_config(cfg, "camilladsp")
    data = yaml.safe_load((tmp_path / "config.yml").read_text())
    assert data["normalisation_disabled"] is True
    assert data["external_volume"] is True

    cfg.renderers.spotify.normalisation = True
    r._write_go_librespot_config(cfg, "camilladsp")
    data = yaml.safe_load((tmp_path / "config.yml").read_text())
    assert data["normalisation_disabled"] is False


def test_librespot_fallback_normalisation_flag(monkeypatch):
    from app.renderers import spotify as sp

    r = sp.SpotifyRenderer()
    monkeypatch.setattr(r, "_has_go_librespot", lambda: False)
    cfg = HydraConfig()
    assert "--enable-volume-normalisation" not in r.build_command(cfg, "camilladsp")
    cfg.renderers.spotify.normalisation = True
    assert "--enable-volume-normalisation" in r.build_command(cfg, "camilladsp")


def test_dlna_uses_high_quality_audiopipe_when_supported(monkeypatch):
    from app.renderers.dlna import DLNARenderer

    r = DLNARenderer()
    cfg = HydraConfig()
    cfg.audio.device_name = "SMSL USB AUDIO"
    monkeypatch.setattr(r, "_supports_audiopipe", lambda: True)
    cmd = r.build_command(cfg, "camilladsp")
    pipe = cmd[cmd.index("--gstout-audiopipe") + 1]
    assert "audioresample quality=10" in pipe and 'alsasink device="camilladsp"' in pipe
    assert "--gstout-audiosink" not in cmd
    assert cmd[cmd.index("--gstout-initial-volume-db") + 1] == "0"


def test_dlna_falls_back_to_plain_alsasink(monkeypatch):
    from app.renderers.dlna import DLNARenderer

    r = DLNARenderer()
    monkeypatch.setattr(r, "_supports_audiopipe", lambda: False)
    cmd = r.build_command(HydraConfig(), "hw:1,0")
    assert "--gstout-audiopipe" not in cmd
    assert cmd[cmd.index("--gstout-audiosink") + 1] == "alsasink"


def test_dlna_hdmi_device_is_quoted_in_pipe(monkeypatch):
    from app.renderers.dlna import DLNARenderer

    r = DLNARenderer()
    monkeypatch.setattr(r, "_supports_audiopipe", lambda: True)
    monkeypatch.setattr("app.audio.alsa.resolve_card_id", lambda c: "vc4hdmi0")
    cfg = HydraConfig()
    cfg.audio.device_name = "vc4-hdmi-0"
    cmd = r.build_command(cfg, "hw:0,0")
    assert 'device="hdmi:CARD=vc4hdmi0,DEV=0"' in cmd[cmd.index("--gstout-audiopipe") + 1]


def test_pibuz_normalisation_pinned_off_and_volume_not_applied():
    from app.renderers.qobuz import QobuzRenderer

    r = QobuzRenderer()
    cfg = HydraConfig()
    cfg.volume.mode = "software"
    r.build_command(cfg, "camilladsp")
    settings = dict(r._pending_settings)
    assert settings["audio.normalization_enabled"] == "false"
    # "external": pibuz reports the Qobuz app's volume to Hydra but never applies it.
    assert settings["qconnect.volume_mode"] == "external"
    cfg.volume.mode = "disabled"
    r.build_command(cfg, "camilladsp")
    assert dict(r._pending_settings)["qconnect.volume_mode"] == "locked"
