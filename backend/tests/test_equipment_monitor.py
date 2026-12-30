"""The equipment-room 16i16 monitor, against a simulated unit."""

import asyncio
import json

import pytest
from app.audio import equipment, interfaces
from app.config import HydraConfig
from app.main import app
from app.network.output_status import output_status
from app.output import scarlett
from fastapi.testclient import TestClient


class Unit:
    """A 16i16 that forgot its settings: everything at factory-like values."""

    def __init__(self, monkeypatch, tmp_path, refuse=()):
        self.c = {
            "Clock Source Clock Source": "Internal",
            "Digital I/O Mode Capture Enum": "ADAT",
            "Standalone Switch": "on",
            "Sync Status": "Locked",
            "Line In 1 Level Capture Enum": "Inst",
            **{f"ADAT {n} Playback Enum": f"PCM {n}" for n in range(1, 9)},
            **{f"Analogue {n} Playback Enum": f"PCM {n}" for n in range(1, 9)},
            **{f"S/PDIF {n} Playback Enum": "Off" for n in (1, 2)},
            **{f"{g} Group Output {n} Source Playback Enum": "Mix A" for g in ("Main", "Alt") for n in (1, 3)},
        }
        self.writes = []
        self.refuse = set(refuse)
        cards = tmp_path / "cards"
        cards.write_text(" 2 [Gen            ]: USB-Audio - Scarlett 16i16 4th Gen\n")
        monkeypatch.setattr(equipment, "CARDS", cards)
        monkeypatch.setattr(interfaces, "_simple_controls", lambda card: [{"name": n, "value": v} for n, v in self.c.items()])
        monkeypatch.setattr(scarlett, "set_control", self.set)
        self.rates = []
        monkeypatch.setattr(equipment, "set_rate", lambda card, rate: self.rates.append(rate) or "")

    def set(self, card, name, value, quiet=False, reason=""):
        self.writes.append((name, value))
        if name in self.refuse or (" Group Output " in name and value == "Off"):  # the real unit has no "Off" there
            return {"ok": False, "error": "refused"}
        self.c[name] = value
        return {"ok": True}


def _cfg(**monitor):
    return HydraConfig.model_validate({"equipment_monitor": {"enabled": True, **monitor}, "outputs": [{"id": "bus1", "name": "Main", "device": {"device_id": "hw:0,0"}}]})


def test_restores_the_routing_with_the_outputs_off_first(monkeypatch, tmp_path):
    unit = Unit(monkeypatch, tmp_path)
    res = equipment.check(_cfg(), fix=True)
    assert res["ok"] and res["restored"]
    c = unit.c
    assert c["Clock Source Clock Source"] == "ADAT" and c["Line In 1 Level Capture Enum"] == "Line"
    assert [c[f"ADAT {n} Playback Enum"] for n in (1, 2, 3, 4)] == ["Analogue 1", "Analogue 2", "Analogue 3", "Off"]
    assert [c[f"Analogue {n} Playback Enum"] for n in (1, 2, 3, 4, 5)] == ["Off", "Off", "ADAT 1", "ADAT 2", "Off"]
    assert c["Main Group Output 3 Source Playback Enum"] == c["Alt Group Output 3 Source Playback Enum"] == "ADAT 1"
    assert c["Main Group Output 1 Source Playback Enum"] == c["Alt Group Output 1 Source Playback Enum"] == "PCM 1"
    first_setting = next(i for i, (n, _) in enumerate(unit.writes) if n == "Clock Source Clock Source")
    assert all(v == ("PCM 1" if "Group" in n else "Off") for n, v in unit.writes[:first_setting])
    assert ("Analogue 3 Playback Enum", "Off") in unit.writes[:first_setting]
    assert equipment.check(_cfg(), fix=True)["restored"] == []


def test_outputs_stay_off_when_a_setting_is_refused(monkeypatch, tmp_path):
    unit = Unit(monkeypatch, tmp_path, refuse=["ADAT 3 Playback Enum"])
    res = equipment.check(_cfg(), fix=True)
    assert not res["ok"] and "outputs are off" in res["problems"][0]
    assert {unit.c[f"Analogue {n} Playback Enum"] for n in range(1, 9)} == {"Off"}


def test_report_only_changes_nothing(monkeypatch, tmp_path):
    unit = Unit(monkeypatch, tmp_path)
    res = equipment.check(_cfg(), fix=False)
    assert not res["ok"] and not unit.writes


def test_missing_clock_and_missing_unit(monkeypatch, tmp_path):
    unit = Unit(monkeypatch, tmp_path)
    unit.c["Sync Status"] = "Unlocked"
    assert any("ADAT clock" in p for p in equipment.check(_cfg(), fix=True)["problems"])
    monkeypatch.setattr(equipment, "CARDS", tmp_path / "none")
    assert "No Scarlett" in equipment.check(_cfg(), fix=True)["problems"][0]


def test_reported_to_the_leader_and_stands_aside_for_a_test(monkeypatch, tmp_path):
    unit = Unit(monkeypatch, tmp_path)
    monitor = equipment.Monitor()
    monkeypatch.setattr(equipment, "MONITOR", monitor)
    asyncio.run(monitor.run_once(_cfg(), busy=True))
    assert not unit.writes and "confidence test" in monitor.result["problems"][0]
    asyncio.run(monitor.run_once(_cfg()))
    asyncio.run(monitor.run_once(_cfg()))
    assert unit.rates == [96000]  # set when first seen, not at every check
    out = output_status(_cfg(), proc=tmp_path)
    assert out["status"] == "ready" and "restored 1x" in out["name"]


def test_input_gains_come_back_after_a_power_cut_but_a_turned_knob_is_only_told(monkeypatch, tmp_path, caplog):
    unit = Unit(monkeypatch, tmp_path)
    unit.c |= {"Line In 1 Gain Capture Volume": "0", "Line In 2 Gain Capture Volume": "0", "Analogue 3 Playback Volume": "0"}
    monitor, cfg = equipment.Monitor(), _cfg()
    caplog.set_level("INFO")
    asyncio.run(monitor.run_once(cfg))
    assert "Analogue 3 Playback Enum: PCM 3 -> ADAT 1" in caplog.text
    unit.c |= {"Line In 1 Gain Capture Volume": "12", "Line In 2 Gain Capture Volume": "12"}
    asyncio.run(monitor.remember(cfg))
    assert cfg.equipment_monitor.levels == {"Line In 1 Gain Capture Volume": "12", "Line In 2 Gain Capture Volume": "12", "Analogue 3 Playback Volume": "0"}
    unit.c["Line In 1 Gain Capture Volume"] = "15"
    res = asyncio.run(monitor.run_once(cfg))
    assert res["ok"] and res["notes"] == ["Input 1 gain is 15, saved 12"] and unit.c["Line In 1 Gain Capture Volume"] == "15"
    assert asyncio.run(monitor.put_levels_back(cfg)) == [] and unit.c["Line In 1 Gain Capture Volume"] == "12"
    # A power cut: the routing is kept, a gain is not.
    cards = equipment.CARDS
    monkeypatch.setattr(equipment, "CARDS", tmp_path / "none")
    asyncio.run(monitor.run_once(cfg))
    monkeypatch.setattr(equipment, "CARDS", cards)
    unit.c["Line In 1 Gain Capture Volume"] = "0"
    caplog.clear()
    res = asyncio.run(monitor.run_once(cfg))
    assert res["ok"] and unit.c["Line In 1 Gain Capture Volume"] == "12"
    assert "after it was away or restarted; put back: Line In 1 Gain Capture Volume: 0 -> 12" in caplog.text


def test_outputs_stay_off_while_a_gain_is_too_high(monkeypatch, tmp_path):
    unit = Unit(monkeypatch, tmp_path, refuse=["Line In 1 Gain Capture Volume"])
    unit.c["Line In 1 Gain Capture Volume"] = "40"
    res = equipment.check(_cfg(levels={"Line In 1 Gain Capture Volume": "12"}), fix=True)
    assert not res["ok"] and "Input 1 gain" in res["problems"][0] and unit.c["Analogue 3 Playback Enum"] == "Off"


@pytest.mark.parametrize("profile,code", [("full", 200), ("standard", 404), ("lite", 404)])
def test_api(monkeypatch, tmp_path, profile, code):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"system": {"install_profile": profile}}))
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(path))
    monkeypatch.setattr(equipment, "MONITOR", equipment.Monitor())
    with TestClient(app) as client:
        assert client.get("/api/v2/equipment").status_code == code
        ready = client.get("/api/confidence/follower/ready")
        assert ready.status_code == (404 if profile == "lite" else 200)


def _ones(unit):
    return [unit.c[f"Analogue {n} Playback Enum"] for n in (1, 2)]


def test_outputs_1_and_2_copy_3_and_4_in_movie_mode_only(monkeypatch, tmp_path):
    unit = Unit(monkeypatch, tmp_path)
    cfg = _cfg(copy_to_1_2=True)
    assert equipment.check(cfg, fix=True)["ok"]
    assert _ones(unit) == ["Off", "Off"]
    unit.writes.clear()
    res = equipment.check(cfg, fix=True, movie=True)
    assert res["ok"] and res["restored"] == []
    assert _ones(unit) == ["ADAT 1", "ADAT 2"]
    assert unit.c["Main Group Output 1 Source Playback Enum"] == unit.c["Alt Group Output 1 Source Playback Enum"] == "ADAT 1"
    assert all(n in equipment.copy_outputs(unit.c) for n, _ in unit.writes)  # 3 and 4 are not touched
    assert equipment.check(cfg, fix=False)["ok"]  # back to music, also with auto restore off
    assert _ones(unit) == ["Off", "Off"]


def test_no_copy_unless_asked_for(monkeypatch, tmp_path):
    unit = Unit(monkeypatch, tmp_path)
    assert equipment.check(_cfg(), fix=True, movie=True)["ok"]
    assert _ones(unit) == ["Off", "Off"]


def test_no_copy_while_another_setting_is_wrong_and_not_put_back(monkeypatch, tmp_path):
    unit = Unit(monkeypatch, tmp_path)
    assert not equipment.check(_cfg(copy_to_1_2=True), fix=False, movie=True)["ok"]
    assert not unit.writes


def test_movie_mode_is_what_the_master_said_lately():
    class Cluster:
        found = None

        def current_leader(self):
            return self.found

    state = type("S", (), {"cluster_manager": Cluster()})()
    assert not equipment.master_in_movies(state, now=100)
    state.cluster_manager.found = {"movie_mode": True, "last_seen": 90}
    assert equipment.master_in_movies(state, now=100)
    assert not equipment.master_in_movies(state, now=106)


def test_the_master_says_when_it_is_in_movie_mode():
    from app.network.cluster import build_self_summary

    cfg = HydraConfig()
    cfg.profiles.enabled, cfg.profiles.active_id = True, "home_theater"
    assert build_self_summary(cfg)["movie_mode"] is True
    cfg.profiles.active_id = cfg.profiles.default_id
    assert build_self_summary(cfg)["movie_mode"] is False


def test_switching_the_copy_off_silences_1_and_2_without_auto_restore(monkeypatch, tmp_path):
    unit = Unit(monkeypatch, tmp_path)
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"system": {"install_profile": "full"}}))
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(path))
    monkeypatch.setattr(equipment, "MONITOR", equipment.Monitor())
    monkeypatch.setattr(equipment, "master_in_movies", lambda state: True)
    body = {"enabled": True, "auto_restore": True, "copy_to_1_2": True}
    with TestClient(app) as client:
        assert client.put("/api/v2/equipment", json=body).json()["config"]["copy_to_1_2"]
        assert _ones(unit) == ["ADAT 1", "ADAT 2"]
        client.put("/api/v2/equipment", json={**body, "auto_restore": False, "copy_to_1_2": False})
        assert _ones(unit) == ["Off", "Off"]
