"""Unit tests for Bluetooth A2DP sink and Dante AVIO / USB Audio capture bridge."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.audio.alsa import _extract_stream0_capture_section, _parse_capture_stream_info
from app.audio.camilladsp import build_camilladsp_bridge_config
from app.audio.pipeline import AudioPipelineManager
from app.config import AudioOutputConfig, HydraConfig, VolumeConfig
from app.main import app
from app.orchestrator.manager import StreamOrchestrator
from app.output.engine import CamillaDSPManager
from app.renderers.bluetooth import BluetoothRenderer, parse_bluealsa_pcm_list
from app.renderers.usb_input import USBInputRenderer


def test_config_defaults_include_bluetooth_and_usb_input() -> None:
    cfg = HydraConfig()
    assert cfg.renderers.bluetooth.enabled is False
    assert cfg.renderers.bluetooth.device_name == "Hydra Sound"
    assert cfg.renderers.bluetooth.auto_trust is True
    assert cfg.renderers.usb_input.enabled is False
    assert cfg.renderers.usb_input.sample_rate == 48000
    assert cfg.renderers.spotify.enabled is True


def test_stream0_capture_parsing() -> None:
    sample_stream0 = """
Audinate Dante AVIO USB at usb-xhci-hcd.0-1, full speed : USB Audio

Playback:
  Status: Stop
  Interface 1
    Altset 1
    Format: S24_3LE
    Channels: 2
    Rates: 48000

Capture:
  Status: Stop
  Interface 2
    Altset 1
    Format: S24_LE
    Channels: 2
    Rates: 48000
"""
    cap = _extract_stream0_capture_section(sample_stream0)
    assert "Format: S24_LE" in cap
    assert "S24_3LE" not in cap
    info = _parse_capture_stream_info(cap)
    assert info["rates"] == [48000]
    assert info["preferred_rate"] == 48000
    assert info["preferred_format"] == "S24_4_RJ_LE"


def test_camilladsp_bridge_config_uses_camilladsp4_schema() -> None:
    audio = AudioOutputConfig(
        device_id="hw:2,0",
        resample_enabled=True,
        resample_rate=96000,
        resample_bit_depth=24,
        resample_algorithm="SincVeryHigh",
    )
    vol = VolumeConfig(mode="software", max_volume=70, curve="logarithmic")
    cfg = build_camilladsp_bridge_config(
        audio,
        vol,
        capture_device="hw:CARD=AVIOUSB,DEV=0",
        capture_rate=48000,
        capture_format="S32_LE",
    )
    devices = cfg["devices"]
    assert devices["samplerate"] == 96000
    assert devices["capture_samplerate"] == 48000
    assert devices["enable_rate_adjust"] is True
    assert devices["resampler"] == {"type": "AsyncSinc", "profile": "Accurate"}
    assert "resampler_type" not in devices
    assert devices["capture"]["type"] == "Alsa"
    assert devices["capture"]["device"] == "hw:CARD=AVIOUSB,DEV=0"
    assert devices["capture"]["format"] == "S32_LE"
    assert devices["playback"]["device"] == "hw:2,0"
    assert devices["playback"]["format"] == "S24_3_LE"
    assert "master_volume" in cfg["filters"]
    assert cfg["filters"]["master_volume"]["parameters"]["fader"] == "Aux1"
    for step in cfg["pipeline"]:
        if step["type"] == "Filter":
            assert step["channels"] == [0, 1]


def test_bluealsa_cli_parser_and_command() -> None:
    sample = """
/org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/a2dpsink/sink
  Device: /org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF
  Sequence: 1
  Transport: A2DP-sink
  Mode: sink
  Format: S24_4LE
  Channels: 2
  Sampling: 48000 Hz
  Codec: aptX-HD
"""
    parsed = parse_bluealsa_pcm_list(sample)
    assert parsed is not None
    assert parsed["codec"] == "aptX-HD"
    assert parsed["rate"] == 48000
    assert parsed["bit_depth"] == 24
    assert parsed["mac"] == "AA:BB:CC:DD:EE:FF"
    assert parsed["running"] is True

    v4_sample = """
/org/bluealsa/hci0/dev_5C_AD_BA_E5_44_B4/a2dpsnk/source
Device: /org/bluez/hci0/dev_5C_AD_BA_E5_44_B4
Sequence: 0
Transport: A2DP-sink
Mode: source
Running: false
Format: S16_LE
Channels: 2
Sampling: 44100 Hz
Available codecs: SBC:211502fa AAC:800104835b60
Selected codec: AAC:800104835b60
"""
    v4_parsed = parse_bluealsa_pcm_list(v4_sample)
    assert v4_parsed is not None
    assert v4_parsed["mac"] == "5C:AD:BA:E5:44:B4"
    assert v4_parsed["codec"] == "AAC"
    assert v4_parsed["rate"] == 44100
    assert v4_parsed["bit_depth"] == 16
    assert v4_parsed["running"] is False

    bt = BluetoothRenderer()
    cfg = HydraConfig()
    cmd_dsp = bt.build_command(cfg, "camilladsp")
    assert cmd_dsp[0] == "bluealsa-aplay"
    assert "--pcm=camilladsp" in cmd_dsp

    cmd_hw = bt.build_command(cfg, "hw:1,0")
    assert any(a.startswith("--pcm=plug:") for a in cmd_hw)


@pytest.mark.asyncio
async def test_usb_input_routing_and_preemption(tmp_path: Path) -> None:
    cfg = HydraConfig()
    cfg.renderers.usb_input.enabled = True
    cfg.renderers.usb_input.device_id = "hw:CARD=AVIOUSB,DEV=0"
    cfg.renderers.lock_mode = "last_wins"
    # Software volume forces the CamillaDSP bridge path. With the default (disabled) volume the
    # route only uses the bridge when hw:0,0 happens to be a USB DAC, i.e. it depends on the host.
    cfg.volume.mode = "software"

    camilla = CamillaDSPManager(config_path=tmp_path / "camilla.yml")
    pipeline = AudioPipelineManager(camilla)
    orch = StreamOrchestrator(pipeline)
    usb_in = orch.renderers["usb_input"]
    assert isinstance(usb_in, USBInputRenderer)

    # Without physical capture hardware, status must not report Ready ("advertising")
    with patch("app.renderers.usb_input.list_capture_devices", return_value=[]):
        usb_in.start(cfg, "hw:0,0")
        assert usb_in.connection_status == "not_installed"
        assert usb_in.get_status(cfg)["hardware_present"] is False
        no_hw = await usb_in.activate_routing(cfg, orch)
        assert no_hw["ok"] is False

    fake_dante = [
        {
            "alsa_device": "hw:CARD=AVIOUSB,DEV=0",
            "id": "hw:2,0",
            "model_name": "Dante AVIO USB",
            "is_dante_avio": True,
            "usb_serial": "AVIO123",
            "preferred_rate": 48000,
            "preferred_format": "S24_4_RJ_LE",
        }
    ]
    with (
        patch("app.renderers.usb_input.list_capture_devices", return_value=fake_dante),
        patch.object(camilla, "start_bridge", return_value=True) as mock_start_bridge,
        patch.object(camilla, "stop") as mock_stop,
    ):
        usb_in.start(cfg, "hw:0,0")
        assert usb_in.connection_status == "advertising"
        # priority=False: a plain route that streaming sources may preempt. (The default,
        # priority=True, takes the exclusive input lock; see the test below.)
        res = await usb_in.activate_routing(cfg, orch, priority=False)
        assert res["ok"] is True
        assert usb_in.active_routing is True
        assert orch.stream.active_source == "usb_input"
        assert pipeline.usb_bridge_active is True
        mock_start_bridge.assert_called_once()

        # Preempt with Spotify in last_wins mode -> bridge should stop
        sp_res = await orch.handle_renderer_event("spotify", "play", cfg, title="Song")
        assert sp_res["accepted"] is True
        assert orch.stream.active_source == "spotify"
        assert pipeline.usb_bridge_active is False
        assert mock_stop.called


@pytest.mark.asyncio
async def test_usb_input_priority_lock_blocks_streaming_sources(tmp_path: Path) -> None:
    cfg = HydraConfig()
    cfg.renderers.usb_input.enabled = True
    cfg.renderers.usb_input.device_id = "hw:CARD=AVIOUSB,DEV=0"
    cfg.renderers.lock_mode = "last_wins"
    cfg.volume.mode = "software"
    camilla = CamillaDSPManager(config_path=tmp_path / "camilla.yml")
    orch = StreamOrchestrator(AudioPipelineManager(camilla))
    usb_in = orch.renderers["usb_input"]
    fake = [
        {
            "alsa_device": "hw:CARD=AVIOUSB,DEV=0",
            "id": "hw:2,0",
            "model_name": "Dante AVIO USB",
            "is_dante_avio": True,
            "usb_serial": "AVIO123",
            "preferred_rate": 48000,
            "preferred_format": "S24_4_RJ_LE",
        }
    ]
    with (
        patch("app.renderers.usb_input.list_capture_devices", return_value=fake),
        patch.object(camilla, "start_bridge", return_value=True),
        patch.object(camilla, "stop"),
    ):
        usb_in.start(cfg, "hw:0,0")
        assert (await usb_in.activate_routing(cfg, orch))["ok"] is True  # default: priority lock
        assert orch.input_priority_locked is True
        sp = await orch.handle_renderer_event("spotify", "play", cfg, title="Song")
        assert sp["accepted"] is False and sp["reason"] == "input_priority_locked"
        assert orch.stream.active_source == "usb_input"
        orch.input_priority_locked = False  # released by the user
        assert (await orch.handle_renderer_event("spotify", "play", cfg, title="Song"))["accepted"] is True


def test_api_capture_and_input_endpoints() -> None:
    with TestClient(app) as client:
        with patch(
            "app.api.web_sound.list_capture_devices",
            return_value=[
                {
                    "alsa_device": "hw:CARD=AVIOUSB,DEV=0",
                    "model_name": "Dante AVIO USB",
                    "is_dante_avio": True,
                    "preferred_rate": 48000,
                    "preferred_format": "S24_4_RJ_LE",
                }
            ],
        ):
            r = client.get("/api/audio/capture-devices")
            assert r.status_code == 200
            data = r.json()
            assert data["count"] == 1
            assert data["devices"][0]["is_dante_avio"] is True

        r_bt = client.get("/api/bluetooth/status")
        assert r_bt.status_code == 200
        assert "running" in r_bt.json()

        r_usb = client.get("/api/inputs/usb/status")
        assert r_usb.status_code == 200
        assert "routing" in r_usb.json()


@pytest.mark.asyncio
async def test_module_updates_tag_fallback_and_googlecast() -> None:
    from unittest.mock import AsyncMock

    from app.renderers.googlecast import GoogleCastRenderer
    from app.system.monitor import check_all_module_updates

    bt = BluetoothRenderer()
    gc = GoogleCastRenderer()
    with (
        # Bluetooth has its own upstream check (4.x tags, network); this test covers the
        # generic tag fallback used when a renderer's check_upstream() returns None.
        patch.object(bt, "check_upstream", new=AsyncMock(return_value=None)),
        patch.object(bt, "get_installed_version", return_value=None),
        patch.object(gc, "get_installed_version", return_value="1b57813"),
        patch.object(gc, "check_upstream", new=AsyncMock(return_value=("1b57813", False))),
        patch("app.system.monitor.check_github_latest_tag", new=AsyncMock(return_value="v5.0.0")),
        patch("app.system.monitor.check_github_latest_release", new=AsyncMock(return_value="v4.0.0")),
    ):
        res = await check_all_module_updates({"bluetooth": bt, "googlecast": gc})
        by_id = {r["id"]: r for r in res}
        assert by_id["bluetooth"]["latest_version"] == "v5.0.0"
        assert by_id["bluetooth"]["update_available"] is True
        assert by_id["googlecast"]["installed_version"] == "1b57813"
        assert by_id["googlecast"]["latest_version"] == "1b57813"
        assert by_id["googlecast"]["update_available"] is False
        assert by_id["googlecast"]["update_script"] == "scripts/modules/update_shanocast.sh"
