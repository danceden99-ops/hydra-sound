"""UI v2 phase 2: config_version 2 (output buses), migration, Bus 1 adapters, /api/v2.

The golden files in fixtures/ were produced by the pre-v2 code (commit 0f00c7f, v5.0.2)
from the samples in camilladsp_snapshot_cases.py:
  - fixtures/camilladsp_snapshots/*.yml  generated CamillaDSP YAML
  - fixtures/config_v1/*.json            HydraConfig.model_dump(mode="json") (= GET /api/config)
Matching them proves an upgraded install sounds and reads exactly as before.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from app.audio.bus import (
    build_bus_camilladsp_config,
    bus_dba_role,
    derive_chain,
    render_bus_camilladsp_yaml,
)
from app.config import (
    CONFIG_VERSION,
    AudioOutputConfig,
    ConfigStore,
    EQPreset,
    HydraConfig,
    RoomEQConfig,
    migrate_config_dict,
)
from app.main import app
from camilladsp_snapshot_cases import SAMPLES, render_all
from fastapi.testclient import TestClient

FIXTURES = Path(__file__).parent / "fixtures"
SNAPSHOTS = FIXTURES / "camilladsp_snapshots"


@pytest.fixture(autouse=True)
def _snapshots_were_taken_on_a_usb_dac(monkeypatch):
    """The golden YAML includes the USB speaker-protection mute, so keep the device USB here."""
    monkeypatch.setattr("app.audio.camilladsp.is_usb_audio_device", lambda *_a, **_k: True)

V1_DUMPS = FIXTURES / "config_v1"
# Keys added since the goldens were made (additive; old files simply get the default).
ADDED_KEYS = {
    "system": {"ui_preference", "ui_preference_chosen", "length_unit", "dba_slave_max_trim_db", "status_display",
               "screen_sleep", "screen_dim_look", "screen_dim_backlight", "screen_backlight"},
    "renderers.vban": {"rate_match"},
    "renderers.usb_input": {"input_port"},
    "renderers.aes67": {"rate_match", "sub_receiver"},
    # v6.6.0 DSP profiles
    "audio": {"latency_mode"},
    "dba": {"rear_output_enabled", "rear_limiter_enabled", "rear_limiter_db", "rear_muted"},
    "ptp": {"follow_grandmaster"},
    "network": {"extra_networks"},
    "home_assistant": {
        "mqtt_enabled", "mqtt_host", "mqtt_port", "mqtt_user", "mqtt_tls", "mqtt_discovery_prefix",
    },
    "ir": {
        "flirc_key_profile_cycle", "custom_profile_id", "flirc_key_mute_off", "flirc_key_mute_on",
        "flirc_key_profile_custom", "flirc_key_profile_home_theater", "flirc_key_profile_music",
    },
}


def _without_added_keys(data: dict) -> dict:
    out = json.loads(json.dumps(data))
    for path, keys in ADDED_KEYS.items():
        section = out
        for part in path.split("."):
            section = section.get(part, {})
        for key in keys:
            section.pop(key, None)
    # v8.2.0: every EQ filter says whether it is a room cut (off in old files).
    for band in [*out.get("dba", {}).get("peq_bands", []), *(b for p in out.get("eq", {}).get("presets", []) for b in p["bands"])]:
        assert band.pop("room_cut", False) is False
    return out


# ------------------------------------------------------------------ no change in sound


def test_snapshot_fixtures_cover_every_sample() -> None:
    assert len(list(SNAPSHOTS.glob("*.yml"))) == len(SAMPLES) * 5
    assert {p.stem for p in V1_DUMPS.glob("*.json")} == set(SAMPLES)


def test_classic_code_path_yaml_is_unchanged() -> None:
    rendered = render_all(HydraConfig.model_validate)
    for fname, text in rendered.items():
        assert text == (SNAPSHOTS / fname).read_text(encoding="utf-8"), fname


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_bus_code_path_yaml_is_unchanged(name: str) -> None:
    cfg = HydraConfig.model_validate(SAMPLES[name])
    bus = cfg.outputs[0]
    if cfg.system.node_role == "slave_dba":
        text = render_bus_camilladsp_yaml(cfg, bus, capture_rate=96000)
        assert text == (SNAPSHOTS / f"{name}.rear_dba.yml").read_text(encoding="utf-8")
        return
    for rate in (44100, 96000):
        text = render_bus_camilladsp_yaml(cfg, bus, capture_rate=rate)
        assert text == (SNAPSHOTS / f"{name}.main_{rate}.yml").read_text(encoding="utf-8")
    alsa = yaml.safe_dump(build_bus_camilladsp_config(cfg, bus, use_alsa_cdsp=True), sort_keys=False)
    assert alsa == (SNAPSHOTS / f"{name}.alsa_cdsp.yml").read_text(encoding="utf-8")


# ------------------------------------------------------------------ no change in settings


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_legacy_view_matches_pre_v2_config(name: str) -> None:
    expected = json.loads((V1_DUMPS / f"{name}.json").read_text(encoding="utf-8"))
    cfg = HydraConfig.model_validate(SAMPLES[name])
    legacy = cfg.legacy_dict(mode="json")
    assert _without_added_keys(legacy) == expected
    # Stage B (v6): a box that never chose an interface gets the new one.
    assert legacy["system"]["ui_preference"] == "new"
    assert list(legacy) == list(expected)  # same section order as before


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_v1_file_written_by_old_release_migrates_losslessly(name: str) -> None:
    old_file = json.loads((V1_DUMPS / f"{name}.json").read_text(encoding="utf-8"))
    cfg = HydraConfig.model_validate(old_file)
    assert cfg.config_version == CONFIG_VERSION
    assert _without_added_keys(cfg.legacy_dict(mode="json")) == old_file
    # and a v2 round trip through storage keeps everything
    again = HydraConfig.model_validate(json.loads(cfg.storage_json()))
    assert again.model_dump() == cfg.model_dump()


def test_migration_moves_sections_onto_bus1() -> None:
    raw = {
        "audio": {"device_id": "hw:CARD=D90,DEV=0", "resample_enabled": True},
        "volume": {"mode": "software", "current_volume": 61},
        "eq": {"enabled": True, "active_preset_id": "p1", "presets": [{"id": "p1", "name": "One"}]},
        "ir": {"mode": "flirc"},
    }
    out = migrate_config_dict(raw)
    assert "audio" not in out and "volume" not in out and "eq" not in out
    assert out["config_version"] == CONFIG_VERSION
    bus = out["outputs"][0]
    assert bus["id"] == "bus1" and bus["name"] == "Main"
    assert bus["device"]["device_id"] == "hw:CARD=D90,DEV=0"
    assert bus["volume"]["current_volume"] == 61
    assert bus["eq_enabled"] is True and bus["eq_preset_id"] == "p1"
    assert out["eq_presets"][0]["id"] == "p1"
    assert out["ir"] == {"mode": "flirc"}
    assert raw["audio"]  # input not mutated


def test_v2_file_ignores_downgrade_mirror() -> None:
    cfg = HydraConfig.model_validate(SAMPLES["room_eq_peq"])
    stored = json.loads(cfg.storage_json())
    assert stored["config_version"] == CONFIG_VERSION
    # The mirror lets a pre-v2 release read the same sound settings...
    assert stored["audio"] == stored["outputs"][0]["device"]
    assert stored["volume"] == stored["outputs"][0]["volume"]
    assert stored["eq"]["presets"] == stored["eq_presets"]
    assert stored["eq"]["active_preset_id"] == stored["outputs"][0]["eq_preset_id"]
    # ...but outputs is authoritative when a v2 release loads the file.
    stored["audio"]["device_id"] = "hw:stale"
    stored["eq"]["enabled"] = False
    loaded = HydraConfig.model_validate(stored)
    assert loaded.audio.device_id == "hw:CARD=D90,DEV=0"
    assert loaded.eq.enabled is True


def test_config_store_rewrites_v1_file_once_and_keeps_backup(tmp_path) -> None:
    path = tmp_path / "config.json"
    original = (V1_DUMPS / "room_eq_fir.json").read_text(encoding="utf-8")
    path.write_text(original, encoding="utf-8")
    store = ConfigStore(path)
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["config_version"] == CONFIG_VERSION and len(on_disk["outputs"]) == 1
    backup = tmp_path / "config.json.v1.bak"
    assert backup.read_text(encoding="utf-8") == original
    assert _without_added_keys(store.get().legacy_dict(mode="json")) == json.loads(original)
    # Later loads and saves never overwrite the v1 copy.
    cfg = store.get()
    cfg.volume.current_volume = 12
    store.save(cfg)
    ConfigStore(path)
    assert backup.read_text(encoding="utf-8") == original
    assert json.loads(path.read_text(encoding="utf-8"))["outputs"][0]["volume"]["current_volume"] == 12


def test_fresh_install_writes_v2(tmp_path) -> None:
    path = tmp_path / "config.json"
    ConfigStore(path)
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["config_version"] == CONFIG_VERSION
    assert not (tmp_path / "config.json.v1.bak").exists()


# ------------------------------------------------------------------ Bus 1 adapters


def test_classic_attributes_read_and_write_bus1() -> None:
    cfg = HydraConfig()
    bus = cfg.outputs[0]
    assert cfg.audio is bus.device and cfg.volume is bus.volume and cfg.bus1 is bus

    cfg.volume.current_volume = 44
    assert bus.volume.current_volume == 44
    cfg.audio = AudioOutputConfig(device_id="hw:5,0")
    assert bus.device.device_id == "hw:5,0" and cfg.audio is bus.device

    preset = EQPreset(id="a", name="A")
    cfg.eq.presets.append(preset)
    cfg.eq.active_preset_id = "a"
    cfg.eq.enabled = True
    assert cfg.eq_presets == [preset]
    assert bus.eq_preset_id == "a" and bus.eq_enabled is True
    assert cfg.eq.get_active_preset() is preset

    cfg.eq.presets = []
    assert cfg.eq_presets == []

    cfg.eq = RoomEQConfig(enabled=False, active_preset_id="b", presets=[EQPreset(id="b", name="B")])
    assert bus.eq_enabled is False and bus.eq_preset_id == "b" and [p.id for p in cfg.eq_presets] == ["b"]
    assert cfg.eq == RoomEQConfig(enabled=False, active_preset_id="b", presets=[EQPreset(id="b", name="B")])
    assert cfg.eq.model_dump() == {"enabled": False, "active_preset_id": "b", "presets": [cfg.eq_presets[0].model_dump()]}


def test_classic_constructor_keywords_still_work() -> None:
    cfg = HydraConfig(audio=AudioOutputConfig(device_id="hw:7,0"), eq=RoomEQConfig(enabled=True))
    assert cfg.outputs[0].device.device_id == "hw:7,0"
    assert cfg.outputs[0].eq_enabled is True


def test_bus_list_rules() -> None:
    # Up to six buses (multichannel); bus1 first, unique ids bus1..bus6.
    assert len(HydraConfig.model_validate({"outputs": [{"id": "bus1"}, {"id": "bus2"}]}).outputs) == 2
    with pytest.raises(ValueError):
        HydraConfig.model_validate({"outputs": [{"id": f"bus{i}"} for i in range(1, 8)]})
    with pytest.raises(ValueError):
        HydraConfig.model_validate({"outputs": [{"id": "bus1"}, {"id": "bus1"}]})
    with pytest.raises(ValueError):
        HydraConfig.model_validate({"outputs": [{"id": "bus2"}]})
    with pytest.raises(ValueError):
        HydraConfig.model_validate({"outputs": [{"id": "main"}]})
    with pytest.raises(ValueError):
        HydraConfig.model_validate({"outputs": []})


def test_profile_rules_still_apply_through_adapters() -> None:
    cfg = HydraConfig.model_validate(SAMPLES["aes67_bridge_profile"])
    assert cfg.outputs[0].eq_enabled is False and cfg.outputs[0].eq_preset_id is None
    assert [p.id for p in cfg.eq_presets] == ["living"]  # library kept


# ------------------------------------------------------------------ derived bus data


def test_dba_role_is_derived_from_node_role() -> None:
    assert bus_dba_role(HydraConfig(), HydraConfig().outputs[0]) == "none"
    slave = HydraConfig.model_validate({"system": {"install_profile": "dba_slave"}})
    assert bus_dba_role(slave, slave.outputs[0]) == "rear"
    master = HydraConfig.model_validate({"system": {"node_role": "master"}, "dba": {"enabled": True}})
    assert bus_dba_role(master, master.outputs[0]) == "front"
    master.dba.enabled = False
    assert bus_dba_role(master, master.outputs[0]) == "none"


def _kinds(name: str, rate: int = 44100) -> list[str]:
    cfg = HydraConfig.model_validate(SAMPLES[name])
    return [b["kind"] for b in derive_chain(build_bus_camilladsp_config(cfg, cfg.outputs[0], capture_rate=rate))]


def test_chain_follows_generated_pipeline() -> None:
    peq = _kinds("room_eq_peq")
    assert peq.index("room_eq") < peq.index("delay") < peq.index("volume") < peq.index("dither")
    fir = _kinds("room_eq_fir")
    assert "fir" in fir and fir.index("fir") < fir.index("volume")
    assert _kinds("software_volume_resample")[0] == "resample"
    assert "dba" in _kinds("dba_slave_rear", 96000)
    assert "room_eq" not in _kinds("room_eq_disabled_preset_kept")


def test_chain_groups_filters_of_one_block() -> None:
    cfg = HydraConfig.model_validate(SAMPLES["room_eq_peq"])
    chain = derive_chain(build_bus_camilladsp_config(cfg, cfg.outputs[0]))
    peq = next(b for b in chain if b["kind"] == "room_eq")
    assert peq["filters"] == ["eq_band_0", "eq_band_1", "eq_band_2"]


# ------------------------------------------------------------------ API


def _client(tmp_path, monkeypatch, config: dict | None = None) -> TestClient:
    path = tmp_path / "config.json"
    if config is not None:
        path.write_text(json.dumps(config))
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(path))
    return TestClient(app)


def test_classic_get_config_keeps_v1_shape(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as c:
        data = c.get("/api/config").json()
    assert {"audio", "volume", "eq"} <= set(data)
    assert not {"outputs", "eq_presets", "config_version"} & set(data)


def test_classic_writes_show_up_on_bus1(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as c:
        audio = c.get("/api/config").json()["audio"]
        audio["dsp_headroom_db"] = 5.5
        assert c.put("/api/config/audio", json=audio).status_code == 200
        eq = c.get("/api/eq").json()
        eq["presets"] = [{"id": "x", "name": "X"}]
        eq["active_preset_id"] = "x"
        assert c.put("/api/eq", json=eq).status_code == 200
        v2 = c.get("/api/v2/config").json()
    bus = v2["outputs"][0]
    assert v2["config_version"] == CONFIG_VERSION
    assert bus["device"]["dsp_headroom_db"] == 5.5
    assert bus["eq_preset_id"] == "x" and [p["id"] for p in v2["eq_presets"]] == ["x"]
    assert {"chain", "dba_role", "mode"} <= set(bus)
    on_disk = json.loads((tmp_path / "config.json").read_text())
    assert on_disk["outputs"][0]["device"]["dsp_headroom_db"] == 5.5


def test_v2_config_masks_secrets(tmp_path, monkeypatch) -> None:
    secrets = {
        "renderers": {"spotify": {"password": "hunter2"}},
        "network": {"wifi_password": "wifi-secret"},
        "home_assistant": {"token": "ha-token"},
    }
    with _client(tmp_path, monkeypatch, secrets) as c:
        text = c.get("/api/v2/config").text
    for secret in ("hunter2", "wifi-secret", "ha-token"):
        assert secret not in text


def test_v2_outputs_and_yaml_endpoints(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch, SAMPLES["room_eq_peq"]) as c:
        outputs = c.get("/api/v2/outputs").json()["outputs"]
        assert [o["id"] for o in outputs] == ["bus1"]
        assert c.get("/api/v2/outputs/bus1").json()["name"] == "Main"
        assert c.get("/api/v2/outputs/bus2").status_code == 404
        res = c.get("/api/v2/outputs/bus1/camilladsp.yml", params={"rate": 96000})
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("text/yaml")
        body = res.text.split("\n", 1)
        assert body[0].startswith("# Hydra Sound — Main (bus1), main mode, capture 96000 Hz")
        assert body[1] == (SNAPSHOTS / "room_eq_peq.main_96000.yml").read_text(encoding="utf-8")
        assert c.get("/api/v2/outputs/bus1/camilladsp.yml", params={"rate": 1}).status_code == 422
        assert c.get("/api/v2/outputs/nope/camilladsp.yml").status_code == 404


def test_v2_yaml_on_dba_slave_is_rear_config(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch, SAMPLES["dba_slave_rear"]) as c:
        res = c.get("/api/v2/outputs/bus1/camilladsp.yml")
        assert c.get("/api/v2/outputs/bus1").json()["dba_role"] == "rear"
    assert "rear_dba mode, capture 96000 Hz" in res.text.split("\n", 1)[0]
    assert res.text.split("\n", 1)[1] == (SNAPSHOTS / "dba_slave_rear.rear_dba.yml").read_text(encoding="utf-8")


def test_backup_archive_uses_storage_format() -> None:
    import inspect

    from app.system import backup

    assert "storage_json()" in inspect.getsource(backup)
