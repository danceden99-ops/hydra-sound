"""Unit tests for Hydra Sound core pipeline, volume curves, orchestrator, and API."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.audio.camilladsp import build_camilladsp_config
from app.audio.pipeline import (
    LOOPBACK_PLAYBACK_DEVICE,
    AudioPipelineManager,
)
from app.config import AudioOutputConfig, HydraConfig, VolumeConfig
from app.main import app
from app.orchestrator.manager import StreamOrchestrator
from app.output.engine import CamillaDSPManager
from app.output.volume import VolumeController, percent_to_db
from app.system.logger import Rolling500FileHandler


def test_dynamic_bypass_bit_perfect_vs_dsp(tmp_path: Path) -> None:
    camilla = CamillaDSPManager(config_path=tmp_path / "camilla.yml")
    pipeline = AudioPipelineManager(camilla)

    audio = AudioOutputConfig(device_id="hw:1,0", resample_enabled=False)
    vol_disabled = VolumeConfig(mode="disabled")
    assert pipeline.requires_dsp(audio, vol_disabled) is False
    assert pipeline.get_renderer_alsa_device(audio, vol_disabled) == "hw:1,0"

    vol_hw = VolumeConfig(mode="hardware")
    assert pipeline.requires_dsp(audio, vol_hw) is False

    vol_sw = VolumeConfig(mode="software")
    assert pipeline.requires_dsp(audio, vol_sw) is True
    assert pipeline.get_renderer_alsa_device(audio, vol_sw) == LOOPBACK_PLAYBACK_DEVICE

    audio_resample = AudioOutputConfig(device_id="hw:1,0", resample_enabled=True)
    assert pipeline.requires_dsp(audio_resample, vol_disabled) is True


def test_camilladsp_config_generation() -> None:
    audio = AudioOutputConfig(
        device_id="hw:2,0",
        resample_enabled=True,
        resample_rate=96000,
        resample_bit_depth=24,
        resample_algorithm="SincVeryHigh",
    )
    vol = VolumeConfig(mode="software")
    cfg = build_camilladsp_config(audio, vol)
    assert cfg["devices"]["samplerate"] == 96000
    assert cfg["devices"]["playback"]["device"] == "hw:2,0"
    assert cfg["devices"]["playback"]["format"] == "S24_3_LE"
    assert cfg["devices"]["resampler"]["profile"] == "Accurate"
    assert "master_volume" in cfg["filters"]


def test_volume_curves_and_limits() -> None:
    assert percent_to_db(100, "logarithmic") == 0.0
    assert percent_to_db(0, "logarithmic") == -80.0
    assert percent_to_db(50, "linear") < 0.0

    ctrl = VolumeController(CamillaDSPManager())
    vol_cfg = VolumeConfig(mode="software", max_volume=75, power_on_volume=90)
    assert ctrl.clamp_volume(90, vol_cfg) == 75
    assert ctrl.clamp_volume(-5, vol_cfg) == 0


@pytest.mark.asyncio
async def test_volume_max_limit_enforced_across_all_paths() -> None:
    ctrl = VolumeController(CamillaDSPManager())
    audio = AudioOutputConfig(device_id="hw:1,0")
    vol_cfg = VolumeConfig(mode="software", max_volume=60, power_on_volume=95, current_volume=90)

    await ctrl.apply_power_on(audio, vol_cfg)
    assert vol_cfg.power_on_volume == 60
    assert vol_cfg.current_volume == 60

    await ctrl.set_volume(100, audio, vol_cfg)
    assert vol_cfg.current_volume == 60

    await ctrl.step_volume(1, audio, vol_cfg)
    assert vol_cfg.current_volume == 60

    # Even if mutated directly, apply() clamps before dispatching
    vol_cfg.current_volume = 100
    await ctrl.apply(audio, vol_cfg)
    assert vol_cfg.current_volume == 60


@pytest.mark.asyncio
async def test_stream_orchestrator_lock_and_pause_timeout() -> None:
    cfg = HydraConfig()
    cfg.renderers.pause_timeout_seconds = 1
    cfg.renderers.lock_mode = "strict"
    pipeline = AudioPipelineManager(CamillaDSPManager())
    orch = StreamOrchestrator(pipeline)

    # Strict mode: Spotify acquires lock and blocks Qobuz even when paused
    res1 = await orch.handle_renderer_event("spotify", "play", cfg, title="Track A")
    assert res1["accepted"] is True
    assert orch.stream.active_source == "spotify"

    res2 = await orch.handle_renderer_event("qobuz", "play", cfg, title="Track B")
    assert res2["accepted"] is False
    assert res2["reason"] == "locked"

    await orch.handle_renderer_event("spotify", "pause", cfg)
    assert orch.stream.state == "paused"
    res2_paused = await orch.handle_renderer_event("qobuz", "play", cfg, title="Track B")
    assert res2_paused["accepted"] is False

    # After pause timeout, lock soft-releases
    await asyncio.sleep(1.3)
    assert orch.stream.active_source is None
    assert orch.stream.state == "idle"

    # Preempt-when-paused (default): blocks while playing, switches immediately when paused
    cfg.renderers.lock_mode = "preempt_paused"
    res3 = await orch.handle_renderer_event("qobuz", "play", cfg, title="Track B")
    assert res3["accepted"] is True
    assert (await orch.handle_renderer_event("spotify", "play", cfg))["accepted"] is False
    await orch.handle_renderer_event("qobuz", "pause", cfg)
    res4 = await orch.handle_renderer_event("spotify", "play", cfg, title="Track C")
    assert res4["accepted"] is True
    assert orch.stream.active_source == "spotify"

    # Last-wins: switches immediately even while playing
    cfg.renderers.lock_mode = "last_wins"
    res5 = await orch.handle_renderer_event("qobuz", "play", cfg, title="Track D")
    assert res5["accepted"] is True
    assert orch.stream.active_source == "qobuz"
    await orch.handle_renderer_event("qobuz", "stop", cfg)
    assert orch.stream.active_source is None


def test_api_defaults_and_googlecast_disabled(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app) as client:
        cfg_resp = client.get("/api/config")
        assert cfg_resp.status_code == 200
        data = cfg_resp.json()
        assert data["renderers"]["googlecast"]["enabled"] is False
        assert data["renderers"]["airplay"]["version"] == "1"
        assert data["audio"]["bit_perfect"] is True

        status_resp = client.get("/api/status")
        assert status_resp.status_code == 200
        status_data = status_resp.json()
        assert status_data["dsp_active"] is False
        assert "ip_address" in status_data["network"]
        assert "cidr" in status_data["network"]
        assert "mode" in status_data["network"]

        # Verify custom advertised device name propagates to all renderers
        renderers_payload = data["renderers"]
        net = data["network"] | {"hostname": "Living Room HiFi"}
        assert client.put("/api/config/network", json=net).status_code == 200
        renderers_payload["device_name"] = "ignored"
        put_resp = client.put("/api/config/renderers", json=renderers_payload)
        assert put_resp.status_code == 200
        updated = client.get("/api/config").json()["renderers"]
        assert updated["device_name"] == "living-room-hifi"  # the hostname form
        assert updated["spotify"]["device_name"] == "living-room-hifi"
        assert updated["qobuz"]["device_name"] == "living-room-hifi"
        assert updated["airplay"]["device_name"] == "living-room-hifi"
        assert updated["dlna"]["device_name"] == "living-room-hifi"
        assert updated["googlecast"]["device_name"] == "living-room-hifi"

        # Verify version endpoint & power action validation
        ver_resp = client.get("/api/system/version")
        assert ver_resp.status_code == 200
        assert bool(ver_resp.json()["app_version"])

        bad_power = client.post("/api/system/power", json={"action": "sleep"})
        assert bad_power.status_code == 400

        # Verify GitHub repo config & release tag validation
        sys_put = client.put("/api/config/system", json={"github_repo": "example/hydra-sound"})
        assert sys_put.status_code == 200
        assert client.get("/api/config").json()["system"]["github_repo"] == "example/hydra-sound"

        bad_tag = client.post("/api/system/install-release", json={"tag": "v1.0.0; rm -rf /"})
        assert bad_tag.status_code == 400

        logs_resp = client.get("/api/system/logs")
        assert logs_resp.status_code == 200
        assert "lines" in logs_resp.json()


def test_rolling_500_log_handler(tmp_path: Path) -> None:
    import logging

    log_file = tmp_path / "hydrasound.log"
    handler = Rolling500FileHandler(log_path=log_file, max_entries=500, persistent=True, compact_slack=0)
    handler.setFormatter(logging.Formatter("%(message)s"))
    test_logger = logging.getLogger("hydra_test_500")
    test_logger.setLevel(logging.INFO)
    test_logger.addHandler(handler)
    try:
        for i in range(600):
            test_logger.info("entry-%d", i)
        handler.flush()
        lines = log_file.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 500
        assert lines[0] == "entry-100"
        assert lines[-1] == "entry-599"
    finally:
        test_logger.removeHandler(handler)


def test_log_is_kept_in_memory_and_only_optionally_on_disk(tmp_path: Path) -> None:
    import logging

    log_file = tmp_path / "hydrasound.log"
    handler = Rolling500FileHandler(log_path=log_file, max_entries=100)  # default: memory only
    handler.setFormatter(logging.Formatter("%(message)s"))
    lg = logging.getLogger("hydra_test_memory")
    lg.setLevel(logging.INFO)
    lg.addHandler(handler)
    try:
        for i in range(150):
            lg.info("line-%d", i)
        handler.flush()
        assert not handler.is_persistent()
        assert not log_file.exists()  # nothing written to disk
        assert handler.get_lines()[0] == "line-50" and handler.get_lines()[-1] == "line-149"

        handler.set_persistent(True)  # what is in memory goes to the file, new lines follow
        lg.info("line-150")
        handler.flush()
        assert log_file.read_text(encoding="utf-8").splitlines()[-2:] == ["line-149", "line-150"]
        assert len(log_file.read_text(encoding="utf-8").splitlines()) == 101  # trimmed later, as before

        handler.set_persistent(False)  # stops writing, memory goes on
        lg.info("line-151")
        handler.flush()
        assert "line-151" not in log_file.read_text(encoding="utf-8")
        assert handler.get_lines()[-1] == "line-151"

        handler.clear()  # memory only: the file is left alone
        assert handler.get_lines() == []
        assert "line-150" in log_file.read_text(encoding="utf-8")
    finally:
        lg.removeHandler(handler)
        handler.close()


def test_persistent_log_is_read_back_at_start(tmp_path: Path) -> None:
    log_file = tmp_path / "hydrasound.log"
    log_file.write_text("old-1\nold-2\n", encoding="utf-8")
    assert Rolling500FileHandler(log_path=log_file).get_lines() == []  # memory only: the file is not read
    assert Rolling500FileHandler(log_path=log_file, persistent=True).get_lines() == ["old-1", "old-2"]


def test_log_page_data_without_enabling_anything(tmp_path: Path, monkeypatch) -> None:
    import logging

    from app.main import app

    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app) as client:
        logging.getLogger("app.test_marker").warning("kept without a file")
        res = client.get("/api/system/logs").json()
        assert res["persistent"] is False
        assert any("kept without a file" in ln for ln in res["lines"])
        assert not (tmp_path / "hydrasound.log").exists()
        client.put("/api/config/system", json={"logging_enabled": True})
        assert client.get("/api/system/logs").json()["persistent"] is True
        assert "kept without a file" in (tmp_path / "hydrasound.log").read_text(encoding="utf-8")


def test_usb_identity_reconciliation(monkeypatch) -> None:
    from app.audio import alsa, hotplug

    fake_devices = [
        alsa.AudioDevice(
            id="hw:5,0",
            card=5,
            device=0,
            name="SMSL USB AUDIO",
            description="SMSL USB AUDIO — USB Audio (hw:5,0)",
            device_type="usb",
            mixers=["SMSL USB AUDIO "],
        )
    ]
    monkeypatch.setattr(alsa, "list_audio_devices", lambda: fake_devices)
    monkeypatch.setattr(alsa, "get_usb_device_identity", lambda c: ("AUDIO", "SMSL-SER-123"))
    monkeypatch.setattr(alsa, "resolve_card_id", lambda c: "AUDIO" if str(c) == "5" else str(c))
    monkeypatch.setattr(hotplug, "get_usb_device_identity", lambda c: ("AUDIO", "SMSL-SER-123"))

    cfg = HydraConfig()
    cfg.audio.device_id = "hw:4,0"
    cfg.audio.device_name = "SMSL USB AUDIO"
    cfg.audio.alsa_card_id = "AUDIO"
    cfg.audio.usb_serial = "SMSL-SER-123"

    changed = hotplug.reconcile_audio_device_identity(cfg)
    assert changed is True
    assert cfg.audio.device_id == "hw:5,0"


def test_spotify_go_librespot_and_fallback(tmp_path: Path, monkeypatch) -> None:
    from app.renderers import spotify as sp_mod

    monkeypatch.setattr(sp_mod, "GO_LIBRESPOT_CONFIG_DIR", tmp_path / "go-librespot")
    renderer = sp_mod.SpotifyRenderer()
    cfg = HydraConfig()

    # Fallback to librespot when go-librespot binary is absent
    monkeypatch.setattr(sp_mod.shutil, "which", lambda name: None)
    cmd_fallback = renderer.build_command(cfg, "hw:1,0")
    assert cmd_fallback[0] == "librespot"

    # Primary go-librespot mode when binary is present
    monkeypatch.setattr(
        sp_mod.shutil, "which", lambda name: "/usr/local/bin/go-librespot" if name == "go-librespot" else None
    )
    # _has_go_librespot() also runs `go-librespot -h` to confirm the binary starts;
    # fake a healthy run so the test does not depend on a real install.
    class _OkRun:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(sp_mod.subprocess, "run", lambda *a, **k: _OkRun())
    renderer._go_librespot_ok = None  # drop the cached "absent" result from the fallback check
    cmd_go = renderer.build_command(cfg, "hw:4,0")
    assert cmd_go[0] == "go-librespot"
    assert (tmp_path / "go-librespot" / "config.yml").is_file()

    # Bidirectional volume event from Spotify app
    received: list[int] = []
    renderer.set_volume_callback(lambda pct: received.append(pct))
    renderer._handle_ws_event({"type": "volume", "data": {"value": 42, "max": 100}})
    assert received == [42]


@pytest.mark.asyncio
async def test_orchestrator_stores_artwork_url() -> None:
    cfg = HydraConfig()
    orch = StreamOrchestrator(AudioPipelineManager(CamillaDSPManager()))
    res = await orch.handle_renderer_event(
        "spotify",
        "metadata",
        cfg,
        title="Track X",
        artist="Artist Y",
        artwork_url="https://i.scdn.co/image/test123",
    )
    assert res["accepted"] is True
    assert orch.stream.artwork_url == "https://i.scdn.co/image/test123"


def test_percent_to_db_monotonic_and_camilladsp_limit() -> None:
    for curve in ("logarithmic", "linear"):
        prev = -999.0
        for p in range(0, 101, 5):
            db = percent_to_db(p, curve)
            assert db >= prev
            assert db <= 0.0
            prev = db

    audio = AudioOutputConfig(device_id="hw:1,0")
    vol = VolumeConfig(mode="software", max_volume=60, curve="logarithmic")
    cfg = build_camilladsp_config(audio, vol)
    assert cfg["filters"]["master_volume"]["parameters"]["fader"] == "Aux1"
    assert cfg["filters"]["master_volume"]["parameters"]["limit"] == round(
        percent_to_db(60, "logarithmic"), 2
    )

    # Resampling adds Dither (for 16/24-bit), no hard Limiter, and preserves capture_rate
    audio_res = AudioOutputConfig(
        device_id="hw:1,0",
        resample_enabled=True,
        resample_rate=192000,
        resample_bit_depth=24,
    )
    cfg_res = build_camilladsp_config(audio_res, vol, capture_rate=96000)
    assert cfg_res["devices"]["capture_samplerate"] == 96000
    assert "dsp_limiter" not in cfg_res["filters"]
    assert "dsp_dither" in cfg_res["filters"]


@pytest.mark.asyncio
async def test_hardware_mode_missing_mixer_sets_error(monkeypatch) -> None:
    from app.output import volume as vol_mod

    monkeypatch.setattr(vol_mod, "list_mixers", lambda card: [])
    ctrl = VolumeController(CamillaDSPManager())
    audio = AudioOutputConfig(device_id="hw:1,0", device_name="HDMI")
    vol = VolumeConfig(mode="hardware", max_volume=60, power_on_volume=40)
    await ctrl._apply_locked(audio, vol)  # the settings-save path reads the error itself
    assert ctrl.hardware_error is not None and vol.mode == "hardware"
    # a run-time apply hands the volume to Software (CamillaDSP) and says so
    await ctrl.apply(audio, vol)
    assert vol.mode == "software" and ctrl.fallback_notice and ctrl.hardware_error is None


def test_stream0_playback_parsing_and_hdmi_format(monkeypatch) -> None:
    from app.audio import alsa

    sample_stream0 = (
        "Playback:\n"
        "  Interface 1\n"
        "    Format: S24_3LE\n"
        "Capture:\n"
        "  Interface 2\n"
        "    Format: S32_LE\n"
    )
    assert "S32_LE" not in alsa._extract_stream0_playback_section(sample_stream0)
    assert "S24_3LE" in alsa._extract_stream0_playback_section(sample_stream0)

    monkeypatch.setattr(alsa, "resolve_card_id", lambda c: "vc4hdmi0")
    assert alsa.format_named_alsa_device("hw:1,0", is_hdmi=True) == "hdmi:CARD=vc4hdmi0,DEV=0"

    # When capture_rate == resample_rate, resampler is omitted
    audio_same = AudioOutputConfig(
        device_id="hw:1,0",
        resample_enabled=True,
        resample_rate=96000,
        resample_bit_depth=32,
    )
    vol = VolumeConfig(mode="software", max_volume=70)
    cfg_same = build_camilladsp_config(audio_same, vol, capture_rate=96000)
    assert "resampler" not in cfg_same["devices"]

    # HYDRA_HARD_MAX_VOLUME is reflected in YAML limit
    monkeypatch.setenv("HYDRA_HARD_MAX_VOLUME", "50")
    cfg_capped = build_camilladsp_config(AudioOutputConfig(device_id="hw:1,0"), vol)
    assert cfg_capped["filters"]["master_volume"]["parameters"]["limit"] == round(
        percent_to_db(50, "logarithmic"), 2
    )


@pytest.mark.asyncio
async def test_alsa_cdsp_template_and_statefile_volume_limits(
    tmp_path: Path, monkeypatch
) -> None:
    import yaml
    from app.audio import camilladsp as cdsp_mod
    from app.audio import pipeline as pipe_mod

    monkeypatch.setenv("HYDRA_HARD_MAX_VOLUME", "65")
    camilla = CamillaDSPManager(config_path=tmp_path / "camilladsp.yml")
    audio = AudioOutputConfig(
        device_id="hw:4,0",
        resample_enabled=True,
        resample_rate=96000,
        resample_bit_depth=24,
    )
    vol = VolumeConfig(mode="software", max_volume=80, power_on_volume=90, current_volume=90)

    asound_conf = tmp_path / "asound.conf"
    camilla.configure_alsa_cdsp(audio, vol, asound_conf_path=asound_conf)
    asound_txt = asound_conf.read_text(encoding="utf-8")
    assert "type cdsp" in asound_txt
    assert "config_cmd" in asound_txt
    assert "channels 2" in asound_txt
    assert "rates = [" in asound_txt

    tmpl_text = camilla.template_path.read_text(encoding="utf-8")
    assert "channels: $channels$" in tmpl_text
    assert "capture_samplerate: $samplerate$" in tmpl_text
    assert "type: Stdin" in tmpl_text

    # Test statefile volume & max-limit enforcement
    ctrl = VolumeController(camilla)
    await ctrl.apply_power_on(audio, vol)
    assert vol.current_volume == 65  # Clamped to HYDRA_HARD_MAX_VOLUME
    state_data = yaml.safe_load(camilla.volume_path.read_text(encoding="utf-8"))
    assert state_data["mute"][1] is False
    assert state_data["volume"][1] == round(percent_to_db(65, "logarithmic"), 2)

    monkeypatch.setattr(pipe_mod, "has_alsa_cdsp", lambda: True)
    monkeypatch.setattr(cdsp_mod, "has_alsa_cdsp", lambda: True)
    pipeline = AudioPipelineManager(camilla)
    assert pipeline.get_renderer_alsa_device(audio, vol) == "camilladsp"


def test_parse_playback_capabilities_xmos() -> None:
    from app.audio.alsa import parse_playback_capabilities

    xmos_stream0 = (
        "Playback:\n"
        "  Interface 1\n"
        "    Altset 1\n"
        "    Format: S32_LE\n"
        "    Rates: 44100, 48000, 88200, 96000, 176400, 192000, 352800, 384000\n"
        "  Interface 1\n"
        "    Altset 2\n"
        "    Format: S16_LE\n"
        "    Rates: 44100, 48000, 88200, 96000, 176400, 192000\n"
    )
    caps = parse_playback_capabilities("", xmos_stream0)
    assert caps["supported_bit_depths"] == [16, 32]
    assert caps["recommended_bit_depth"] == 32
    assert caps["recommended_rate"] == 192000
    assert 96000 in caps["supported_rates"]


def test_24bit_spdif_dither_option() -> None:
    audio = AudioOutputConfig(
        device_id="hw:4,0",
        resample_enabled=True,
        resample_rate=96000,
        resample_bit_depth=32,
        dither_24bit_spdif=True,
    )
    vol = VolumeConfig(mode="software", max_volume=70)
    cfg = build_camilladsp_config(audio, vol, capture_rate=44100)
    assert cfg["devices"]["playback"]["format"] == "S32_LE"
    assert cfg["filters"]["dsp_dither"]["parameters"]["bits"] == 24


def test_qobuz_volume_sync_and_debounce() -> None:
    from app.renderers.qobuz import QobuzRenderer

    renderer = QobuzRenderer()
    received: list[int] = []
    renderer.set_volume_callback(received.append)

    renderer._update_connection_state(
        "pibuz::qconnect::sink [QConnect] Renderer updated: playing_state=Some(Playing) volume=Some(55) position=Some(1234)"
    )
    assert received == [55]

    # Simulate an immediate echo after Hydra pushes volume back to pibuz
    renderer._last_pushed_at = 1e18
    renderer._last_reported_vol = 60
    renderer._update_connection_state(
        "pibuz::qconnect::sink [QConnect] Renderer updated: playing_state=Some(Playing) volume=Some(65) position=Some(1235)"
    )
    assert received == [55]

    assert renderer._should_log_line("2026-11-26 21:03:06.105 INFO  qconnect_transport_ws::transport [QConnect/Decode] Decoding QConnectBatch: 21 bytes") is False
    assert renderer._should_log_line("2026-11-26 21:03:06.105 INFO  pibuz::qconnect::sink [QConnect] Renderer updated: playing_state=Some(3) volume=Some(33)") is True


def test_qobuz_set_client_volume_normalized_scale(monkeypatch) -> None:
    import json

    from app.renderers import qobuz as qobuz_mod
    from app.renderers.qobuz import QobuzRenderer

    captured: list[dict] = []

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _fake_urlopen(req, timeout=2):
        captured.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp()

    class _ImmediateThread:
        def __init__(self, target=None, daemon=None):
            self._target = target

        def start(self):
            self._target()

    monkeypatch.setattr(qobuz_mod.urllib.request, "urlopen", _fake_urlopen)
    monkeypatch.setattr(qobuz_mod.threading, "Thread", _ImmediateThread)

    renderer = QobuzRenderer()
    monkeypatch.setattr(renderer, "is_running", lambda: True)
    renderer.set_client_volume(25, True)
    assert captured == [{"volume": 0.25, "mute": True}]


def test_partial_volume_config_preserves_live_volume_and_mute() -> None:
    with TestClient(app) as client:
        client.put("/api/config/volume", json={"mode": "software", "max_volume": 80})
        client.post("/api/volume/set", json={"volume": 12})
        client.post("/api/volume/mute")
        res = client.put("/api/config/volume", json={"mode": "software", "max_volume": 65})
        assert res.status_code == 200
        vol = res.json()["volume"]
        assert vol["current_volume"] == 12
        assert vol["muted"] is True


def test_fir_rate_precedence_over_resample_and_skew_comp() -> None:
    from app.audio.camilladsp import build_camilladsp_config
    from app.config import EQPreset, RoomEQConfig

    preset = EQPreset(
        id="fir_test",
        name="FIR Test",
        left_impulse_path="/tmp/left.wav",
        impulse_sample_rate=48000,
        impulse_taps=4800,
    )
    eq_cfg = RoomEQConfig(enabled=True, active_preset_id="fir_test", presets=[preset])
    audio_cfg = AudioOutputConfig(device_id="hw:1,0", resample_enabled=True, resample_rate=192000)
    vol_cfg = VolumeConfig(mode="software")

    cfg = build_camilladsp_config(audio_cfg, vol_cfg, capture_rate=44100, eq_cfg=eq_cfg)
    assert cfg["devices"]["samplerate"] == 48000
    assert "eq_fir_skew_comp" in cfg["filters"]
    assert cfg["filters"]["eq_fir_skew_comp"]["parameters"]["delay"] == 50.0


def test_compute_max_boost_db_hits_high_q_center() -> None:
    from app.audio.eq import compute_max_boost_db
    from app.config import EQBand

    bands = [EQBand(enabled=True, channel="both", type="Peaking", freq=137.0, gain=6.0, q=18.0)]
    assert compute_max_boost_db(bands, "both") >= 5.95


def test_bit_depth_24_resolves_s24_4_rj_le_and_format_cache_clears(monkeypatch) -> None:
    from app.audio import alsa as alsa_mod
    from app.audio import camilladsp as cdsp_mod
    from app.audio import camilladsp_levels as cdsp_levels

    monkeypatch.setattr(cdsp_levels, "supported_camilla_formats", lambda dev: ("S24_4_RJ_LE", "S16_LE"))
    assert cdsp_mod.bit_depth_to_alsa_format(24, "hw:1,0") == "S24_4_RJ_LE"

    alsa_mod._FORMAT_CACHE["hw:1,0"] = (999999999.0, "S32_LE")
    alsa_mod.invalidate_usb_cache()
    assert "hw:1,0" not in alsa_mod._FORMAT_CACHE


def test_room_eq_default_off_and_rew_parsers_and_dsp(tmp_path: Path) -> None:
    from app.audio.eq import (
        auto_eq_from_measurement,
        import_rephase_impulse,
        parse_rew_camilladsp_yaml,
        parse_rew_filter_text,
        parse_rew_measurement,
    )
    from app.config import EQPreset, RoomEQConfig

    default_cfg = HydraConfig()
    assert default_cfg.eq.enabled is False
    assert default_cfg.eq.has_active_processing() is False

    pipeline = AudioPipelineManager(CamillaDSPManager(config_path=tmp_path / "camilla.yml"))
    assert pipeline.requires_dsp(
        AudioOutputConfig(device_id="hw:1,0", resample_enabled=False),
        VolumeConfig(mode="disabled"),
        default_cfg.eq,
    ) is False

    rew_txt = (
        "Filter  1: ON  PK       Fc   63.5 Hz  Gain  -6.5 dB  Q  4.20\n"
        "Filter  2: ON  LS       Fc  100.0 Hz  Gain   3.0 dB  Q  0.71\n"
        "Filter  3: OFF PK       Fc  500.0 Hz  Gain  -2.0 dB  Q  2.00\n"
    )
    bands = parse_rew_filter_text(rew_txt, channel="left")
    assert len(bands) == 3
    assert bands[0].type == "Peaking" and bands[0].freq == 63.5 and bands[0].gain == -6.5
    assert bands[1].type == "LowShelf" and bands[1].channel == "left"
    assert bands[2].enabled is False

    rew_yaml = (
        "filters:\n"
        "  f1:\n"
        "    type: Biquad\n"
        "    parameters:\n"
        "      type: Peaking\n"
        "      freq: 120.0\n"
        "      gain: 4.0\n"
        "      q: 2.5\n"
    )
    ybands = parse_rew_camilladsp_yaml(rew_yaml)
    assert len(ybands) == 1 and ybands[0].gain == 4.0

    # Measurement + Auto-EQ cut-biased, null-safe check
    meas_lines = ["* REW export"]
    for f in (25, 40, 63, 80, 100, 200, 500, 1000, 2000, 5000, 10000, 16000):
        spl = 85.0 if f == 63 else (60.0 if f == 200 else 75.0)
        meas_lines.append(f"{f} {spl} 0.0")
    mf, ms = parse_rew_measurement("\n".join(meas_lines))
    auto_bands, _, _ = auto_eq_from_measurement(mf, ms, target_curve="flat")
    assert all(b.gain <= 3.0 for b in auto_bands)

    # rePhase FIR import + CamillaDSP headroom & Conv check
    taps_txt = "\n".join(["0.0"] * 15 + ["1.0"] + ["0.0"] * 16)
    imp_path, sr, taps, _ = import_rephase_impulse(
        taps_txt.encode("utf-8"),
        "speaker.txt",
        "p1",
        "left",
        sample_rate=48000,
        impulses_dir=tmp_path / "impulses",
    )
    assert imp_path.exists() and sr == 48000 and taps == 32

    eq_cfg = RoomEQConfig(
        enabled=True,
        active_preset_id="p1",
        presets=[
            EQPreset(
                id="p1",
                name="Test EQ",
                bands=ybands,
                left_delay_ms=0.5,
                left_impulse_path=str(imp_path),
                impulse_sample_rate=48000,
                impulse_taps=32,
            )
        ],
    )
    assert pipeline.requires_dsp(
        AudioOutputConfig(device_id="hw:1,0", resample_enabled=False),
        VolumeConfig(mode="disabled"),
        eq_cfg,
    ) is True
    cdsp = build_camilladsp_config(
        AudioOutputConfig(device_id="hw:1,0", resample_enabled=False),
        VolumeConfig(mode="disabled", usb_disabled_confirmed=True),
        capture_rate=44100,
        eq_cfg=eq_cfg,
    )
    assert "eq_headroom" in cdsp["filters"]
    assert cdsp["filters"]["eq_headroom"]["parameters"]["gain"] < 0
    assert "eq_fir_l" in cdsp["filters"]
    assert cdsp["devices"]["samplerate"] == 48000
    assert cdsp["devices"]["resampler"]["type"] == "AsyncSinc"


def test_hardware_mode_falls_back_to_software_on_missing_mixer(monkeypatch) -> None:
    from app.output import volume as vol_mod

    monkeypatch.setattr(vol_mod, "list_mixers", lambda card: [])
    with TestClient(app) as client:
        res = client.put("/api/config/volume", json={"mode": "hardware"})
        assert res.status_code == 200
        body = res.json()
        assert body["volume"]["mode"] == "software"
        assert body["fallback_to_software"] is True
        assert body["hardware_error"] is not None









# --- Audio health diagnostics -------------------------------------------------


def test_xrun_line_detection():
    from app.system.diagnostics import is_xrun_line

    assert is_xrun_line("CDSP Plugin ERROR: XRUN OCCURRED!")
    assert is_xrun_line("WARN  PB: Prepare playback after buffer underrun")
    assert not is_xrun_line("INFO  qbz_player::player Audio thread ready")
    assert not is_xrun_line("Overrunning")


def test_xrun_counter_and_camilla_log_watcher(tmp_path):
    from app.system.diagnostics import XRUNS, CamillaLogWatcher

    XRUNS.reset()
    log = tmp_path / "camilladsp.log"
    log.write_text("old underrun before app start\n", encoding="utf-8")
    watcher = CamillaLogWatcher(log)
    watcher.poll()  # first poll skips existing history
    assert XRUNS.snapshot()["total"] == 0

    with log.open("a", encoding="utf-8") as fh:
        fh.write("INFO Playback started\nWARN PB: Prepare playback after buffer underrun\n")
    watcher.poll()
    XRUNS.record("airplay")
    snap = XRUNS.snapshot()
    assert snap["by_source"] == {"camilladsp": 1, "airplay": 1}
    assert snap["total"] == 2

    # New camilladsp spawn recreates a shorter file: rescan from the start.
    log.write_text("buffer underrun\n", encoding="utf-8")
    watcher.poll()
    assert XRUNS.snapshot()["by_source"]["camilladsp"] == 2

    XRUNS.reset()
    assert XRUNS.snapshot()["total"] == 0


def test_decode_throttled_flags():
    from app.system.diagnostics import decode_throttled

    ok = decode_throttled(0x0)
    assert ok["ok"] and not ok["active_problem"]

    past = decode_throttled(0x50000)
    assert past["undervoltage_occurred"] and past["throttled_occurred"]
    assert not past["ok"] and not past["active_problem"]

    now = decode_throttled(0x50005)
    assert now["undervoltage_now"] and now["throttled_now"] and now["active_problem"]


def test_pibuz_cache_is_smaller_on_lite():
    from app.system.os_tuning import pibuz_disk_cache_mb

    assert pibuz_disk_cache_mb("lite") == 64
    for profile in ("full", "dba_slave", "aes67_bridge"):
        assert pibuz_disk_cache_mb(profile) == 256


def test_status_includes_audio_health():
    with TestClient(app) as client:
        data = client.get("/api/status").json()
        health = data["audio_health"]
        assert "total" in health["xruns"]
        assert health["camilladsp"]["state"] == "not_running"
        assert "available" in health["throttled"]
        assert client.post("/api/diagnostics/xruns/reset").json() == {"ok": True}


def test_pibuz_cache_settings_and_env():
    from app.renderers.qobuz import QobuzRenderer
    from app.system.os_tuning import PIBUZ_CACHE_HOME, PIBUZ_DISK_CACHE_MB

    r = QobuzRenderer()
    cfg = HydraConfig()
    r.build_command(cfg, "camilladsp")
    assert ("audio.disk_cache_mb", str(PIBUZ_DISK_CACHE_MB)) in r._pending_settings
    assert r.extra_env(cfg) == {"XDG_CACHE_HOME": str(PIBUZ_CACHE_HOME)}


def test_journald_policy_skipped_without_systemd(monkeypatch, tmp_path):
    from app.system import os_tuning

    dropin = tmp_path / "90-hydrasound.conf"
    monkeypatch.setattr(os_tuning, "JOURNALD_DROPIN", dropin)
    real_path = os_tuning.Path

    class FakePath(type(real_path())):
        def is_dir(self):
            if str(self) == "/run/systemd/system":
                return False
            return super().is_dir()

    monkeypatch.setattr(os_tuning, "Path", FakePath)
    os_tuning.apply_journald_policy(True)
    assert not dropin.exists()


# --- Overall health grading and event logging -----------------------------------


def _ah(**kw):
    base = {
        "xruns": {"total": 0, "by_source": {}, "last_at": None, "last_source": None},
        "camilladsp": {"state": "not_running"},
        "throttled": {"available": True, "raw": "0x0"},
    }
    base.update(kw)
    return base


def test_evaluate_health_levels():
    from app.system.health import evaluate_health

    now = 1_000_000.0
    assert evaluate_health(_ah(), {"temperature_c": 55.0}, now=now)["level"] == "green"

    # Past throttling -> yellow; active undervoltage -> red.
    past = _ah(throttled={"available": True, "undervoltage_occurred": True})
    assert evaluate_health(past, {}, now=now)["level"] == "yellow"
    active = _ah(throttled={"available": True, "undervoltage_now": True})
    assert evaluate_health(active, {}, now=now)["level"] == "red"

    # XRUN: red within a minute, yellow within 10 minutes, then green again.
    def xr(age):
        return _ah(xruns={"total": 1, "by_source": {"airplay": 1}, "last_at": now - age, "last_source": "airplay"})

    assert evaluate_health(xr(5), {}, now=now)["level"] == "red"
    assert evaluate_health(xr(300), {}, now=now)["level"] == "yellow"
    assert evaluate_health(xr(900), {}, now=now)["level"] == "green"

    # DSP load / clipping / temperature / renderer error.
    assert evaluate_health(_ah(camilladsp={"processing_load": 60.0}), {}, now=now)["level"] == "yellow"
    assert evaluate_health(_ah(camilladsp={"processing_load": 90.0}), {}, now=now)["level"] == "red"
    assert evaluate_health(_ah(camilladsp={"clipped_samples": 3}), {}, now=now)["level"] == "yellow"
    assert evaluate_health(_ah(), {"temperature_c": 84.0}, now=now)["level"] == "red"
    rend = {"airplay": {"enabled": True, "status": "error", "display_name": "AirPlay", "detail": "boom"}}
    rep = evaluate_health(_ah(), {}, rend, now=now)
    assert rep["level"] == "yellow" and rep["issues"][0]["readout"] == "system"


def test_health_monitor_logs_only_when_enabled(caplog):
    import logging

    from app.system import health as h

    enabled = {"on": False}
    mon = h.HealthMonitor(is_log_enabled=lambda: enabled["on"])
    red = {"level": "red", "issues": [{"key": "xrun", "readout": "xrun", "level": "red", "message": "dropout"}]}
    ctx = {"audio_health": {"xruns": {"total": 1}}, "stream": {}, "pipeline": {}, "system": {}, "renderers": {}}

    with caplog.at_level(logging.INFO, logger="app.health"):
        assert mon.process(red, ctx) is None  # log disabled: nothing written
        assert not caplog.records

        enabled["on"] = True
        ctx2 = dict(ctx, audio_health={"xruns": {"total": 2}})
        seq = mon.process(red, ctx2)  # one new XRUN while red -> event + snapshot
        assert seq == 1
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "[health#1] Status RED" in text
        assert "stream:" in text and "top processes:" in text

        caplog.clear()
        assert mon.process(red, ctx2) is None  # unchanged: no repeat
        assert not caplog.records

        mon.process({"level": "green", "issues": []}, ctx2)
        assert "Recovered" in caplog.records[-1].getMessage()


def test_status_includes_overall_health():
    with TestClient(app) as client:
        overall = client.get("/api/status").json()["audio_health"]["overall"]
        assert overall["level"] in ("green", "yellow", "red")
        assert isinstance(overall["issues"], list)


def test_speedtest_stats_and_verdict() -> None:
    from app.system.speedtest import build_verdict, latency_stats, throughput_stats

    steady = latency_stats([20.0, 21.0, 20.5, 20.0, 21.5, 20.0])
    assert steady["loss_pct"] == 0 and steady["jitter_ms"] < 2
    lossy = latency_stats([20.0, None, 20.0, None])
    assert lossy["loss_pct"] == 50.0

    good = build_verdict(steady, throughput_stats([300.0] * 20), throughput_stats([50.0] * 20),
                         latency_stats([25.0, 26.0, 25.0]), None)
    assert good["grade"] == "Excellent"
    assert all(f["status"] == "ok" for f in good["formats"])

    bad = build_verdict(latency_stats([30.0, 150.0, None, 20.0, 200.0]), throughput_stats([3.0] * 20), None,
                        latency_stats([400.0, 500.0]), {"interface": "wlan0", "signal_dbm": -82})
    assert bad["grade"] == "Poor"
    assert {f["id"]: f["status"] for f in bad["formats"]}["hires192"] == "fail"


def test_speedtest_api_endpoints(monkeypatch) -> None:
    import app.system.speedtest as st

    async def fake_run(iface=None) -> None:
        st._state["running"] = False

    monkeypatch.setattr(st, "_run_test", fake_run)
    with TestClient(app) as client:
        assert client.post("/api/system/speedtest").json()["ok"] is True
        status = client.get("/api/system/speedtest/status").json()
        assert "running" in status and "phase" in status


def test_speedtest_interface_listing_prefers_ethernet(monkeypatch) -> None:
    import socket
    from types import SimpleNamespace

    import app.system.speedtest as st

    def addr(ip):
        return [SimpleNamespace(family=socket.AF_INET, address=ip)]

    monkeypatch.setattr(st.psutil, "net_if_addrs", lambda: {
        "lo": addr("127.0.0.1"), "wlan0": addr("192.168.1.20"), "eth0": addr("192.168.1.10"),
        "eth1": addr("169.254.3.3")})
    up = SimpleNamespace(isup=True, speed=1000)
    monkeypatch.setattr(st.psutil, "net_if_stats", lambda: {"lo": up, "wlan0": up, "eth0": up, "eth1": up})
    monkeypatch.setattr(st, "_is_wifi", lambda n: n.startswith("wl"))
    info = st.list_test_interfaces()
    assert [i["name"] for i in info["interfaces"]] == ["eth0", "wlan0"]
    assert info["default"] == "eth0"
    assert st._resolve_interface("wlan0")["type"] == "wifi"
    with pytest.raises(ValueError):
        st._resolve_interface("eth9")


def test_speedtest_verdict_weights_internet_latency_lightly() -> None:
    from app.system.speedtest import build_verdict, latency_stats, throughput_stats

    steady = throughput_stats([300.0] * 20)
    # Far-away server (50 ms, 14 ms jitter) on a clean wired link is still Excellent.
    far = latency_stats([40.0, 50.0, 62.0, 45.0, 55.0, 48.0])
    local = {"gateway": "192.168.1.1", "loss_pct": 0.0, "avg_ms": 1.2, "jitter_ms": 0.4}
    v = build_verdict(far, steady, throughput_stats([200.0] * 20), latency_stats([55.0, 60.0]), None, local, "ethernet")
    assert v["grade"] == "Excellent"
    # Very high internet latency only lowers the grade to Fair.
    v = build_verdict(latency_stats([300.0, 320.0, 310.0]), steady, None, latency_stats([310.0, 320.0]), None, local, "ethernet")
    assert v["grade"] == "Fair"
    # A flaky wired link to the router gives wired-specific advice, not "use Ethernet".
    bad_local = {"gateway": "192.168.1.1", "loss_pct": 5.0, "avg_ms": 30.0, "jitter_ms": 25.0}
    v = build_verdict(latency_stats([10.0, 11.0, 10.0]), steady, None, latency_stats([12.0, 11.0]), None, bad_local, "ethernet")
    assert v["grade"] == "Poor"
    assert any("cable" in t for t in v["tips"])


@pytest.mark.asyncio
async def test_speedtest_tcp_rtt_local_listener() -> None:
    import app.system.speedtest as st

    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    rtt = await st._tcp_rtt("127.0.0.1", None, port)
    server.close()
    assert rtt is not None and 0 <= rtt < 100
    # Nothing listening: returns None instead of raising.
    assert await st._tcp_rtt("127.0.0.1", None, port) is None


def test_wifi_power_save_get_set_and_persist(tmp_path: Path, monkeypatch) -> None:
    import app.network.manager as nm
    from app.config import NetworkConfig

    mgr = nm.NetworkManager()
    state = {"ps": "on"}
    calls: list[list[str]] = []

    class R:
        def __init__(self, out: str = "", rc: int = 0) -> None:
            self.stdout, self.stderr, self.returncode = out, "", rc

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        c = [x for x in cmd if x != "sudo" and x != "-n"]
        if c[:2] == ["iw", "dev"] and "get" in c:
            return R(f"Power save: {state['ps']}\n")
        if c[:2] == ["iw", "dev"] and "set" in c:
            state["ps"] = c[-1]
            return R()
        return R()

    monkeypatch.setattr(nm.subprocess, "run", fake_run)
    monkeypatch.setattr(nm.shutil, "which", lambda n: f"/usr/bin/{n}")
    monkeypatch.setattr(nm.NetworkManager, "find_wifi_interface", staticmethod(lambda: "wlan0"))
    monkeypatch.setattr(nm.NetworkManager, "_find_nm_connection", staticmethod(lambda i: "borgnet2"))
    monkeypatch.setattr(nm.NetworkManager, "NM_POWERSAVE_CONF", tmp_path / "99-hydrasound-wifi-powersave.conf")

    cfg = NetworkConfig()
    st = mgr.get_wifi_power_save(cfg)
    assert st["available"] and st["enabled"] is True and st["persisted"] == "unset"

    res = mgr.set_wifi_power_save(False)
    assert res["ok"] and res["persisted_nm"]
    assert "wifi.powersave = 2" in (tmp_path / "99-hydrasound-wifi-powersave.conf").read_text()
    assert mgr.get_wifi_power_save(cfg)["enabled"] is False
    assert any("802-11-wireless.powersave" in c for c in calls)

    # Saved preference is re-applied at startup.
    state["ps"] = "on"
    cfg.wifi_power_save = "off"
    mgr.apply_saved_wifi_power_save(cfg)
    assert state["ps"] == "off"
    cfg.wifi_power_save = "unset"
    state["ps"] = "on"
    mgr.apply_saved_wifi_power_save(cfg)
    assert state["ps"] == "on"  # untouched when no preference saved


def test_wifi_router_latency_limit_is_looser_on_wifi() -> None:
    from app.system.speedtest import build_verdict, latency_stats, throughput_stats

    idle = latency_stats([10.0, 11.0, 10.5, 10.0])
    down = throughput_stats([90.0] * 20)
    local = {"gateway": "192.168.1.1", "loss_pct": 0.0, "avg_ms": 6.0, "jitter_ms": 1.5}
    wifi_v = build_verdict(idle, down, None, latency_stats([12.0, 13.0]), None, local, "wifi")
    eth_v = build_verdict(idle, down, None, latency_stats([12.0, 13.0]), None, local, "ethernet")
    level = lambda v: next(c["level"] for c in v["checks"] if c["name"] == "Router latency")
    assert level(wifi_v) == "good" and level(eth_v) == "warn"
    ps = build_verdict(idle, down, None, latency_stats([12.0, 13.0]),
                       {"interface": "wlan0", "signal_dbm": -50, "power_save": True}, local, "wifi")
    assert any("power saving" in t for t in ps["tips"])


def test_speedtest_results_written_to_log(tmp_path: Path) -> None:
    import logging

    from app.system.logger import Rolling500FileHandler
    from app.system.speedtest import (
        build_verdict,
        latency_stats,
        log_result_summary,
        throughput_stats,
    )

    handler = Rolling500FileHandler(log_path=tmp_path / "hydrasound.log", max_entries=50)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        idle = latency_stats([6.0, 6.5, 6.2, 7.0])
        down, up = throughput_stats([300.0] * 20), throughput_stats([120.0] * 20)
        loaded = latency_stats([15.0, 16.0])
        wifi = {"interface": "wlan0", "signal_dbm": -46, "link_mbps": 433.3, "power_save": True}
        local = {"gateway": "192.168.1.1", "loss_pct": 0.0, "avg_ms": 5.0, "jitter_ms": 1.7}
        verdict = build_verdict(idle, down, up, loaded, wifi, local, "wifi")
        log_result_summary({"interface": {"name": "wlan0", "type": "wifi"}, "latency": idle, "download": down,
                            "upload": up, "latency_under_load": loaded, "local": local, "wifi": wifi,
                            "verdict": verdict})
        handler.flush()
        text = "\n".join(handler.get_lines())
        assert "Network test complete" in text and "interface=wlan0" in text and "power_save=on" in text
    finally:
        root.removeHandler(handler)
        handler.close()
