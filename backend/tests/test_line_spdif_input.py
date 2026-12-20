"""Unit tests for Analog Line / S/PDIF / USB input routing, priority lock, IR, and AES67 TX."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest
from app.audio.alsa import (
    ActiveAlsaFormat,
    _classify_capture_kind,
    select_capture_format_for_depth,
)
from app.config import HydraConfig, IRConfig, USBInputConfig
from app.ir.controller import FLIRC_ACTION_TO_KEY
from app.orchestrator.manager import StreamOrchestrator
from app.renderers.usb_input import USBInputRenderer, _encode_pcm_for_aes67


def test_usb_input_config_defaults_and_validation() -> None:
    cfg = USBInputConfig()
    assert cfg.input_type == "auto"
    assert cfg.bit_depth == 24
    assert cfg.route_to_output is True
    assert cfg.forward_aes67 is False
    assert cfg.aes67_multicast_group == "239.69.20.1"
    with pytest.raises(ValueError):
        USBInputConfig(aes67_multicast_group="not-an-ip")


def test_ir_actions_include_input_commands() -> None:
    ir = IRConfig()
    assert ir.flirc_key_input_select == "KEY_F10"
    assert ir.flirc_key_input_release == "KEY_F11"
    assert ir.flirc_key_input_toggle == "KEY_F12"
    for action in ("input_select", "input_release", "input_toggle"):
        assert action in FLIRC_ACTION_TO_KEY


def test_classify_capture_kind_and_format_selection() -> None:
    assert _classify_capture_kind("snd_rpi_hifiberry_digi wm8804 spdif") == "spdif"
    assert _classify_capture_kind("Audinate Dante AVIO USB") == "dante"
    assert _classify_capture_kind("Focusrite Scarlett 2i2 Line In") == "analog"

    assert select_capture_format_for_depth(["S16_LE", "S24_3_LE", "S32_LE"], 16) == "S16_LE"
    assert select_capture_format_for_depth(["S16_LE", "S24_3_LE", "S32_LE"], 24) == "S24_3_LE"
    assert select_capture_format_for_depth(["S16_LE", "S32_LE"], 24) == "S32_LE"
    assert select_capture_format_for_depth(["S16_LE", "S24_3_LE", "S32_LE"], 32) == "S32_LE"


def test_encode_pcm_for_aes67_all_widths() -> None:
    # S16_LE -> L16
    assert _encode_pcm_for_aes67(bytes([0x34, 0x12]), 2, "L16") == bytes([0x12, 0x34])
    # S16_LE -> L24 (zero-padded LSB)
    assert _encode_pcm_for_aes67(bytes([0x34, 0x12]), 2, "L24") == bytes([0x12, 0x34, 0x00])
    # S24_3LE -> L16 (top 16 bits)
    assert _encode_pcm_for_aes67(bytes([0x56, 0x34, 0x12]), 3, "L16") == bytes([0x12, 0x34])
    # S32_LE -> L16 (top 16 bits)
    assert _encode_pcm_for_aes67(bytes([0x78, 0x56, 0x34, 0x12]), 4, "L16") == bytes([0x12, 0x34])
    # S32_LE -> L24 (top 24 bits, rounded with TPDF dither: the lowest byte may round up)
    out = _encode_pcm_for_aes67(bytes([0x78, 0x56, 0x34, 0x12]), 4, "L24")
    assert out in (bytes([0x12, 0x34, 0x55]), bytes([0x12, 0x34, 0x56]), bytes([0x12, 0x34, 0x57]))
    # 24-bit data in a 32-bit container passes through exactly
    assert _encode_pcm_for_aes67(bytes([0x00, 0x56, 0x34, 0x12]), 4, "L24") == bytes([0x12, 0x34, 0x56])


def test_input_priority_lock_preempts_strict_and_blocks_last_wins() -> None:
    async def _run() -> None:
        cfg = HydraConfig()
        cfg.renderers.lock_mode = "strict"
        cfg.renderers.usb_input.enabled = True
        pipeline = MagicMock()
        pipeline.usb_bridge_active = False
        pipeline.requires_dsp.return_value = False
        orch = StreamOrchestrator(pipeline)
        for r in orch.renderers.values():
            r.stop = MagicMock()
            r.start = MagicMock(return_value=True)

        # Start Spotify playing under strict lock mode
        res = await orch.handle_renderer_event("spotify", "play", cfg, title="Song A")
        assert res["accepted"] is True
        assert orch.stream.active_source == "spotify"

        # External input with priority=True force-preempts Spotify even in strict mode
        res = await orch.handle_renderer_event("usb_input", "play", cfg, title="Line In", priority=True)
        assert res["accepted"] is True
        assert orch.stream.active_source == "usb_input"
        assert orch.input_priority_locked is True

        # Switch lock_mode to last_wins; Qobuz/DLNA/Spotify MUST STILL be blocked
        cfg.renderers.lock_mode = "last_wins"
        for blocked_src in ("qobuz", "spotify", "dlna", "airplay"):
            blk = await orch.handle_renderer_event(blocked_src, "play", cfg, title="Blocked")
            assert blk["accepted"] is False
            assert blk["reason"] == "input_priority_locked"
        assert orch.stream.active_source == "usb_input"

        # Explicit release clears priority lock and allows streaming again
        orch.force_release_lock(cfg)
        assert orch.input_priority_locked is False
        assert orch.stream.active_source is None
        res = await orch.handle_renderer_event("qobuz", "play", cfg, title="Song B")
        assert res["accepted"] is True
        assert orch.stream.active_source == "qobuz"

    asyncio.run(_run())


def test_spdif_preserves_native_format_and_activates_bypass_mode() -> None:
    fake_dev = {
        "alsa_device": "hw:CARD=sndrpihifiberry,DEV=0",
        "id": "hw:2,0",
        "model_name": "HiFiBerry Digi+ S/PDIF",
        "is_dante_avio": False,
        "input_kind": "spdif",
        "formats": ["S16_LE", "S24_3_LE"],
        "sample_rates": [44100, 48000, 96000, 192000],
        "preferred_format": "S24_3_LE",
        "preferred_rate": 48000,
    }
    cfg = HydraConfig()
    cfg.renderers.usb_input.enabled = True
    cfg.renderers.usb_input.input_type = "spdif"
    cfg.renderers.usb_input.sample_rate = 44100  # should be ignored in favor of native 96kHz
    cfg.renderers.usb_input.bit_depth = 16
    cfg.renderers.usb_input.route_to_output = True
    cfg.renderers.usb_input.forward_aes67 = False

    with (
        patch("app.renderers.usb_input.list_capture_devices", return_value=[fake_dev]),
        patch(
            "app.renderers.usb_input.probe_capture_hw_params",
            return_value=ActiveAlsaFormat(format="S24_3LE", rate=96000, channels=2, bit_depth=24),
        ),
    ):
        dev_id, _label, rate, fmt = USBInputRenderer.resolve_capture_target(cfg)
        assert dev_id == "hw:CARD=sndrpihifiberry,DEV=0"
        assert rate == 96000
        assert fmt == "S24_3_LE"

        pipeline = MagicMock()
        pipeline.usb_bridge_active = False
        pipeline.requires_dsp.return_value = False
        orch = StreamOrchestrator(pipeline)
        usb_in = orch.renderers["usb_input"]
        assert isinstance(usb_in, USBInputRenderer)
        with patch.object(usb_in._relay, "start", return_value=(True, "")) as mock_relay:
            res = asyncio.run(usb_in.activate_routing(cfg, orch, priority=True))
            assert res["ok"] is True
            assert res["mode"] == "bypass"
            assert res["sample_rate"] == 96000
            assert res["bit_depth"] == 24
            assert res["priority_locked"] is True
            mock_relay.assert_called_once()
            assert mock_relay.call_args.kwargs["forward_aes67"] is False
            assert mock_relay.call_args.kwargs["output_device"] == cfg.audio.device_id


def test_start_enabled_renderers_preserves_active_input_pipeline() -> None:
    cfg = HydraConfig()
    cfg.renderers.usb_input.enabled = True
    pipeline = MagicMock()
    pipeline.apply.return_value = "camilladsp"
    pipeline.requires_dsp.return_value = True
    orch = StreamOrchestrator(pipeline)
    for r in orch.renderers.values():
        r.stop = MagicMock()
        r.start = MagicMock(return_value=True)
    usb_in = orch.renderers["usb_input"]
    assert isinstance(usb_in, USBInputRenderer)
    usb_in.active_routing = True
    usb_in.active_mode = "relay_dsp"

    orch.start_enabled_renderers(cfg)
    pipeline.apply.assert_not_called()


def test_aes67_bridge_profile_enforces_no_eq_and_only_input_aes67() -> None:
    cfg = HydraConfig(
        system={"install_profile": "aes67_bridge", "node_role": "master"},
        eq={"enabled": True, "active_preset_id": "p1"},
    )
    assert cfg.system.install_profile == "aes67_bridge"
    assert cfg.system.node_role == "standalone"
    assert cfg.eq.enabled is False
    assert cfg.eq.active_preset_id is None
    assert cfg.renderers.spotify.enabled is False
    assert cfg.renderers.qobuz.enabled is False
    assert cfg.renderers.airplay.enabled is False
    assert cfg.renderers.dlna.enabled is False
    assert cfg.renderers.slimproto.enabled is False
    assert cfg.renderers.googlecast.enabled is False
    assert cfg.renderers.bluetooth.enabled is False
    assert cfg.renderers.vban.enabled is False
    # Input & AES67 RX remain configurable
    cfg.renderers.usb_input.enabled = True
    cfg.renderers.aes67.enabled = True
    validated = HydraConfig.model_validate(cfg.model_dump())
    assert validated.renderers.usb_input.enabled is True
    assert validated.renderers.aes67.enabled is True


