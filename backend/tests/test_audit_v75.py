"""Fixes from the v7.5 audit (docs/code-audit-prompt.md): one test per finding."""

import asyncio
import base64
import io
import json
import shutil
import subprocess
import zipfile
from ipaddress import ip_network
from types import SimpleNamespace

import pytest
import yaml
from app.audio import (
    camilladsp,
    equipment,
    focusrite,
    hotplug,
    interfaces,
    multichannel,
    speaker,
)
from app.audio.dba_pipeline import (
    build_rear_dba_camilladsp_config,
    rear_dsp_differences,
    rear_full_level_percent,
)
from app.config import (
    AudioOutputConfig,
    ConfigStore,
    CrossoverFilter,
    DBAConfig,
    DspProfileBus,
    EQBand,
    EQPreset,
    HydraConfig,
    MultichannelConfig,
    OutputBusConfig,
    RoomEQConfig,
    SpeakerEQ,
    VolumeConfig,
)
from app.main import app
from app.network import lan_guard
from app.system import confidence
from app.system.latency_run import test_settings as latency_settings
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    cfg = HydraConfig()
    cfg.audio.device_id, cfg.audio.device_name = "hw:2,0", "USB DAC"
    cfg.volume.mode, cfg.volume.max_volume, cfg.volume.current_volume, cfg.volume.power_on_volume = "software", 40, 20, 20
    path = tmp_path / "config.json"
    path.write_text(cfg.storage_json())
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(path))
    monkeypatch.setattr(camilladsp, "is_usb_audio_device", lambda *a, **k: True)
    monkeypatch.setattr("app.volume.controller.MUTE_SETTLE_S", 0)
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------- who may connect
LAN = [ip_network("192.168.121.0/24"), ip_network("fd00:1::/64")]


@pytest.mark.parametrize(
    "address,extra,ok",
    [
        ("192.168.121.50", "", True),
        ("127.0.0.1", "", True),
        ("::1", "", True),
        ("::ffff:192.168.121.9", "", True),
        ("fd00:1::5", "", True),
        ("192.168.1.50", "", False),
        ("10.8.0.2", "", False),
        ("203.0.113.7", "", False),
        ("10.8.0.2", "10.8.0.0/24", True),
    ],
)
def test_only_the_local_subnet_is_answered(monkeypatch, address, extra, ok):
    monkeypatch.setattr(lan_guard, "local_networks", lambda: LAN)
    assert lan_guard.address_allowed(address, extra) is ok


def test_subnet_is_read_from_the_network_card_not_from_a_tunnel(monkeypatch, tmp_path):
    import socket

    def addr(ip, mask):
        return [SimpleNamespace(family=socket.AF_INET, address=ip, netmask=mask)]

    monkeypatch.setattr(lan_guard.psutil, "net_if_addrs", lambda: {"lo": addr("127.0.0.1", "255.0.0.0"), "end0": addr("192.168.121.112", "255.255.255.0"), "wg0": addr("10.8.0.1", "255.255.255.0"), "docker0": addr("172.17.0.1", "255.255.0.0")})
    (tmp_path / "end0" / "device").mkdir(parents=True)
    assert lan_guard.interface_networks(tmp_path) == [ip_network("192.168.121.0/24")]


def test_other_networks_and_other_websites_are_refused(client, monkeypatch):
    monkeypatch.setattr(lan_guard, "local_networks", lambda: LAN)
    level = lambda: client.app.state.config_store.get().volume.current_volume
    before = level()
    evil = {"Origin": "http://evil.example", "Content-Type": "text/plain"}
    assert client.post("/api/remote/vol_up", headers=evil).status_code == 403
    assert client.post("/api/remote/vol_up", headers={"Origin": "null"}).status_code == 403
    assert client.post("/api/volume/confirm-usb-disabled", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get("/api/status", headers={"Host": "evil.example"}).status_code == 403
    assert level() == before
    # the web interface itself, other boxes and remotes
    assert client.post("/api/remote/vol_up", headers={"Origin": "http://192.168.121.158:8000", "Host": "192.168.121.158:8000"}).status_code == 200
    assert client.post("/api/remote/vol_up", headers={"Host": "hydrasound.local:8000"}).status_code == 200
    with TestClient(app, client=("192.168.1.9", 5000)) as outside:
        res = outside.get("/api/status")
        assert res.status_code == 403 and "192.168.121.0/24" in res.json()["detail"]


def test_websocket_from_another_website_is_refused(client):
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/ws/status", headers={"Origin": "http://evil.example"}):
        pass


def test_extra_networks_are_checked():
    assert HydraConfig(network={"extra_networks": "10.8.0.5/24"}).network.extra_networks == "10.8.0.0/24"
    with pytest.raises(ValueError, match="not a network"):
        HydraConfig(network={"extra_networks": "home"})


# ---------------------------------------------------------------- volume
def _backup(cfg: HydraConfig) -> dict:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("config.json", cfg.storage_json())
    return {"content_b64": base64.b64encode(buf.getvalue()).decode()}


def test_a_restored_backup_is_never_louder(client):
    store = client.app.state.config_store
    loud = store.get().model_copy(deep=True)
    loud.volume.max_volume = loud.volume.current_volume = 100
    res = client.post("/api/system/backups/restore-upload", json=_backup(loud)).json()
    v = store.get().volume
    assert res["ok"] and (v.max_volume, v.current_volume) == (40, 20) and "20%" in res["volume_note"]
    assert not client.app.state.volume_controller.held
    loud.volume.mode, loud.volume.usb_disabled_confirmed = "disabled", True
    client.post("/api/system/backups/restore-upload", json=_backup(loud))
    cfg = store.get()
    assert client.app.state.pipeline.requires_usb_safety_mute(cfg.audio, cfg.volume)


def test_full_level_is_only_confirmed_by_its_own_button(client):
    res = client.put("/api/config/volume", json={"mode": "disabled", "usb_disabled_confirmed": True}).json()
    assert res["usb_safety_muted"]


def test_test_tone_is_quiet_with_volume_disabled(client, monkeypatch):
    client.put("/api/config/volume", json={"mode": "disabled"})
    client.post("/api/volume/confirm-usb-disabled")
    seen = []

    class Proc:
        returncode, stderr = None, None

        def __init__(self, cmd, **_k):
            seen.append(cmd)

        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(subprocess, "Popen", Proc)
    client.post("/api/audio/test-tone", json={"mode": "sine", "freq_hz": 50})
    assert seen[-1][-2:] == ["-S", "8"]
    client.post("/api/audio/test-tone")
    client.post("/api/audio/test-tone", json={"mode": "sine", "freq_hz": 50, "override_test_cap": True})
    assert "-S" not in seen[-1]
    client.app.state.test_tone_proc = None


def test_latency_test_keeps_the_users_limit():
    cfg = HydraConfig()
    cfg.volume.mode, cfg.volume.max_volume = "software", 40
    dev = {"device_id": "hw:2,0", "name": "x", "capture_id": "hw:2,0", "inputs": []}
    assert latency_settings(cfg, dev, "low").volume.current_volume == 40
    cfg.volume.max_volume = 100
    assert latency_settings(cfg, dev, "low").volume.current_volume == 70


# ---------------------------------------------------------------- crossover roles and LFE
def _mc(**bus2) -> HydraConfig:
    cfg = HydraConfig(outputs=[OutputBusConfig(id="bus1", name="Main"), OutputBusConfig(id="bus2", name="Two", channel_offset=2, **bus2)])
    cfg.multichannel = MultichannelConfig(enabled=True, device_id="hw:2,0", device_channels=14, matrix={"input_a": ["bus1", "bus2"], "input_b": ["bus1", "bus2"]})
    return cfg


def _put(client, cfg):
    return client.put("/api/v2/multichannel", json={"multichannel": cfg.multichannel.model_dump(), "buses": [b.model_dump(exclude={"device", "volume"}) for b in cfg.outputs]})


def test_a_changed_role_is_muted_and_no_profile_unmutes_it(client):
    store = client.app.state.config_store
    hp = CrossoverFilter(enabled=True, freq=2000)
    assert _put(client, _mc()).status_code == 200
    cfg = store.get()
    for p in cfg.profiles.profiles:
        p.captured, p.buses = True, {b.id: DspProfileBus() for b in cfg.outputs}
    assert _put(client, _mc(crossover_role="tweeter", xo_highpass=hp)).status_code == 200
    cfg = store.get()
    assert cfg.outputs[1].muted
    from app.audio import profiles

    assert profiles.switch(cfg, "home_theater")[0].outputs[1].muted
    cfg.outputs[1].muted = False
    assert _put(client, _mc(crossover_role="none", xo_highpass=hp)).status_code == 200
    assert store.get().outputs[1].muted  # its high-pass no longer runs


def test_lfe_has_its_own_low_pass_and_needs_a_low_cut(monkeypatch):
    jack = next(j for i in interfaces.CATALOG for j in i.inputs if j.lfe)
    monkeypatch.setattr(multichannel, "input_jack", lambda *_a: jack)
    cfg = _mc(crossover_role="subwoofer", lfe=True, lfe_lowpass_hz=100, xo_lowpass=CrossoverFilter(enabled=True, freq=65), speaker_eq=SpeakerEQ(enabled=True, low_cut=CrossoverFilter(enabled=True, kind="Butterworth", order=3, freq=15)))
    cfg.renderers.usb_input.input_port = jack.id
    data = multichannel.build_multichannel_camilladsp_config(cfg, "input_b", capture_rate=96000, bridge=True, capture_device="hw:2,0", capture_channel_count=14, capture_first=10)
    assert data["filters"]["bus2_lfe_lp"]["parameters"] == {"type": "LinkwitzRileyLowpass", "freq": 100.0, "order": 4}
    assert "bus2_xo_lp" not in data["filters"]
    cfg.outputs[1].speaker_eq = SpeakerEQ()
    assert "plays the LFE" in speaker.low_cut_problem(cfg.outputs[1])
    assert [s["bus_id"] for s in multichannel.crossover_safety(cfg)] == ["bus2"]


# ---------------------------------------------------------------- shelf filters
def _all_shelf_configs():
    a, v = AudioOutputConfig(device_id="hw:9,0"), VolumeConfig(mode="software")
    bands = [EQBand(type=t, freq=100, gain=2, q=0.7) for t in ("LowShelf", "HighShelf")]
    eq = RoomEQConfig(enabled=True, active_preset_id="a", presets=[EQPreset(id="a", name="a", bands=bands)])
    yield camilladsp.build_camilladsp_config(a, v, capture_rate=48000, eq_cfg=eq)
    yield multichannel.build_multichannel_camilladsp_config(_mc(speaker_eq=SpeakerEQ(enabled=True, bands=bands)), "input_a", capture_rate=48000)
    yield build_rear_dba_camilladsp_config(DBAConfig(enabled=True, peq_bands=bands, rear_limiter_enabled=True), a, v)


def test_shelf_filters_use_camilladsps_names(tmp_path):
    for i, data in enumerate(_all_shelf_configs()):
        kinds = {f["parameters"].get("type") for f in data["filters"].values()}
        assert {"Lowshelf", "Highshelf"} <= kinds
        if binary := shutil.which("camilladsp"):
            path = tmp_path / f"{i}.yml"
            path.write_text(yaml.safe_dump(data))
            res = subprocess.run([binary, "-c", str(path)], capture_output=True, text=True, check=False)
            assert res.returncode == 0, res.stdout + res.stderr


def test_shelves_from_a_camilladsp_export_are_kept():
    from app.audio.eq import parse_rew_camilladsp_yaml

    text = "filters:\n  a:\n    type: Biquad\n    parameters: {type: Lowshelf, freq: 80, gain: 3, q: 0.7}\n"
    assert parse_rew_camilladsp_yaml(text)[0].type == "LowShelf"


# ---------------------------------------------------------------- rear limiter
def test_rear_limiter():
    a, v = AudioOutputConfig(device_id="hw:9,0"), VolumeConfig(mode="software")
    off = build_rear_dba_camilladsp_config(DBAConfig(), a, v)
    on = build_rear_dba_camilladsp_config(DBAConfig(rear_limiter_enabled=True), a, v)
    assert "processors" not in off
    p = on["processors"]["rear_limiter"]["parameters"]
    assert p["clip_limit"] == -2.5 and p["threshold"] == -2.8 and p["monitor_channels"] == [0]
    # after the volume, before the dither
    assert on["pipeline"][1]["names"][-1] == "dba_master_volume"
    assert on["pipeline"][2] == {"type": "Processor", "name": "rear_limiter"}
    assert on["pipeline"][3]["names"] == ["output_dither"]
    assert rear_dsp_differences(off, {**off, "processors": None}) == []
    assert rear_dsp_differences(on, off) and rear_dsp_differences(off, on)
    stereo = build_rear_dba_camilladsp_config(DBAConfig(rear_limiter_enabled=True, stereo_dba=True), a, v)
    assert set(stereo["processors"]) == {"rear_limiter_l", "rear_limiter_r"}


def test_volume_at_which_the_rear_reaches_full_level():
    assert 93 <= rear_full_level_percent(DBAConfig(absorption_trim_db=3.0)) <= 95  # measured with CamillaDSP: 94
    assert rear_full_level_percent(DBAConfig(absorption_trim_db=0.0)) == 100


# ---------------------------------------------------------------- the equipment-room unit
def test_monitor_stands_aside_after_a_restart_during_a_test(tmp_path):
    state = SimpleNamespace(config_store=SimpleNamespace(path=tmp_path / "config.json"))
    assert not equipment.test_running(state)
    (tmp_path / confidence.FOLLOWER_RESTORE).write_text("{}")
    assert equipment.test_running(state)


def test_speakers_come_back_only_after_the_leader_has_stopped(tmp_path, monkeypatch):
    log = []
    now = {"ADAT 1 Playback Enum": {"value": "ADAT 1"}, "Analogue 3 Playback Enum": {"value": "Off"}, "Clock Source Clock Source": {"value": "ADAT"}}

    class Settings:
        def __init__(self, card):
            pass

        def read(self):
            return now

        def write(self, _now, name, value):
            log.append(name)

    speaker = confidence._adat_script().SPEAKER
    monkeypatch.setattr(confidence, "_adat_script", lambda: SimpleNamespace(Settings=Settings, find_card=lambda: 2, SPEAKER=speaker))
    monkeypatch.setattr(confidence.time, "sleep", lambda s: log.append(s))
    echo = confidence.AdatEcho(SimpleNamespace(config_store=SimpleNamespace(path=tmp_path / "config.json")))
    saved = json.dumps({"Analogue 3 Playback Enum": "ADAT 1", "ADAT 1 Playback Enum": "Analogue 1"})
    echo._restore_file().write_text(saved)
    echo.restore_routing()
    assert log == ["ADAT 1 Playback Enum", confidence.LEADER_STOPS_S, "Analogue 3 Playback Enum"]
    log.clear()
    echo._restore_file().write_text(saved)
    echo.restore_routing(0)  # the Leader said it has stopped
    assert log == ["ADAT 1 Playback Enum", "Analogue 3 Playback Enum"]


def test_monitor_sets_the_rate_with_the_outputs_off(tmp_path, monkeypatch):
    c = {"Clock Source Clock Source": "Internal", **{f"ADAT {n} Playback Enum": "Off" for n in range(1, 9)}, **{f"Analogue {n} Playback Enum": "Off" for n in range(1, 9)}}
    order = []
    (tmp_path / "cards").write_text(" 2 [Gen            ]: USB-Audio - Scarlett 16i16 4th Gen\n")
    monkeypatch.setattr(equipment, "CARDS", tmp_path / "cards")
    monkeypatch.setattr(interfaces, "_simple_controls", lambda card: [{"name": n, "value": v} for n, v in c.items()])
    monkeypatch.setattr(focusrite, "set_focusrite_control", lambda card, name, value, quiet=False: (c.update({name: value}), order.append((name, value)), {"ok": True})[2])
    monkeypatch.setattr(equipment, "set_rate", lambda card, rate: order.append(("rate", rate)) or "")
    cfg = HydraConfig(equipment_monitor={"enabled": True, "auto_restore": False})
    cfg.audio.device_id = "hw:0,0"
    m = equipment.Monitor()
    asyncio.run(m.run_once(cfg))
    assert not order
    cfg.equipment_monitor.auto_restore = True
    asyncio.run(m.run_once(cfg))
    assert order.index(("rate", 96000)) < order.index(("Analogue 3 Playback Enum", "ADAT 1"))
    order.clear()
    cfg.equipment_monitor.sample_rate = 48000
    asyncio.run(m.run_once(cfg))
    off, rate, on = (order.index(x) for x in (("Analogue 3 Playback Enum", "Off"), ("rate", 48000), ("Analogue 3 Playback Enum", "ADAT 1")))
    assert off < rate < on
    order.clear()
    asyncio.run(m.run_once(cfg))
    assert not order


# ---------------------------------------------------------------- devices and the settings file
def test_multichannel_follows_its_interface(monkeypatch):
    cfg = _mc()
    cfg.multichannel.usb_serial = "S1"
    monkeypatch.setattr(hotplug, "find_device_by_identity", lambda **k: "hw:3,0" if k["usb_serial"] == "S1" else None)
    monkeypatch.setattr(hotplug, "get_usb_device_identity", lambda c: ("Gen", "S1"))
    assert hotplug.reconcile_audio_device_identity(cfg)
    assert cfg.multichannel.device_id == "hw:3,0" and hotplug.active_output(cfg) is cfg.multichannel


def test_a_damaged_settings_file_brings_the_last_good_settings_back(tmp_path):
    path = tmp_path / "config.json"
    cfg = _mc()
    cfg.volume.max_volume = 55
    path.write_text(cfg.storage_json())
    assert ConfigStore(path).load_problem == ""
    path.write_text('{"outputs": [')
    store = ConfigStore(path)
    assert store.get().multichannel.enabled and store.get().volume.max_volume == 55 and "damaged" in store.load_problem
    path.write_text("")
    (tmp_path / "config.json.good").unlink()
    store = ConfigStore(path)
    assert store.get().volume.mode == "software" and "default settings" in store.load_problem
