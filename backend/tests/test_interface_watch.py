"""The 16i16 that Hydra plays through forgets its settings: they come back, with the sound held, and the
log says so. Also: saved levels, loading a snapshot, and snapshots in the backup."""

import asyncio
import io
import json
import logging
import re
import zipfile
from types import SimpleNamespace

import pytest
from app.audio import equipment, interface_watch, interfaces
from app.audio import focusrite as fr
from app.config import ConfigStore, HydraConfig
from app.main import app
from app.system import backup
from fastapi.testclient import TestClient

SOURCES = ["Off", *(f"Analogue {n}" for n in range(1, 7)), "S/PDIF 1", "S/PDIF 2", *(f"ADAT {n}" for n in range(1, 9)), *(f"PCM {n}" for n in range(1, 19)), "Mix A", "Mix B"]


def factory() -> dict[str, tuple[list[str], str]]:
    """The control names and the kind of values of a real 16i16 (4th Gen) after a reset."""
    v: dict[str, tuple[list[str], str]] = {}
    for n in range(1, 17):
        v[f"PCM {n} Capture Enum"] = (SOURCES, f"Analogue {n}" if n <= 6 else f"S/PDIF {n - 8}" if n in (9, 10) else f"ADAT {n - 10}" if n > 10 else "Off")
    for n in range(1, 9):
        v[f"Analogue {n} Playback Enum"] = (SOURCES, {3: "PCM 3", 4: "PCM 4"}.get(n, "Mix A" if n % 2 else "Mix B"))
        v[f"Analogue {n} Playback Volume"] = ([], "0")
        v[f"ADAT {n} Playback Enum"] = (SOURCES, f"PCM {n + 6}")
        v[f"Main Group Output {n} Playback Switch"] = ([], "on" if n < 3 else "off")
        v[f"Main Group Output {n} Source Playback Enum"] = (SOURCES[1:], {1: "Mix A", 2: "Mix B"}.get(n, "PCM 1"))
        v[f"Main Group Output {n} Trim Playback Volume"] = ([], "0")
    for n in (1, 2):
        v[f"S/PDIF {n} Playback Enum"] = (SOURCES, f"PCM {n + 4}")
        v[f"Line In {n} Level Capture Enum"] = (["Line", "Inst"], "Line")
        v[f"Line In {n} Gain Capture Volume"] = ([], "0")
        v[f"Line In {n} Phantom Power Capture Switch"] = ([], "off")
    v["Master Playback Volume"] = ([], "0")
    v["Clock Source Clock Source"] = (["Internal", "S/PDIF", "ADAT"], "Internal")
    v["Digital I/O Mode Capture Enum"] = (["ADAT", "Optical S/PDIF"], "ADAT")
    v["Sync Status"] = (["Unlocked", "Locked"], "Locked")
    return v


class Unit:
    def __init__(self) -> None:
        self.v = factory()
        self.writes: list[tuple[str, str]] = []
        self.refuse: set[str] = set()
        self.readable = True
        self.on_write = lambda: None

    def text(self) -> str:
        out = []
        for i, (name, (items, value)) in enumerate(self.v.items(), 1):
            out.append(f"numid={i},iface=MIXER,name='{name}'")
            kind = f"ENUMERATED,access=rw------,values=1,items={len(items)}" if items else "BOOLEAN,access=rw------,values=1" if value in ("on", "off") else "INTEGER,access=rw------,values=1,min=-127,max=70,step=1"
            out.append(f"  ; type={kind}")
            out += [f"  ; Item #{n} '{x}'" for n, x in enumerate(items)]
            out.append(f"  : values={items.index(value) if items else value}")
        return "\n".join(out)

    def run(self, cmd, **_k):
        if cmd[0] != "amixer":
            return SimpleNamespace(stdout="", stderr="", returncode=1)
        if cmd[3] == "contents":
            return SimpleNamespace(stdout=self.text() if self.readable else "", stderr="", returncode=0)
        if cmd[3] != "cset":
            return SimpleNamespace(stdout="", stderr="no", returncode=1)
        name, rest = re.search(r"name='(.*)'", cmd[4]).group(1), cmd[5:]
        # Like the real amixer: a value that starts with "-" is an option, unless "--" comes first.
        value = rest[1] if rest[0] == "--" else rest[0]
        items = self.v[name][0]
        if name in self.refuse or (rest[0] != "--" and value.startswith("-")) or (items and value not in items):
            return SimpleNamespace(stdout="", stderr="refused", returncode=1)
        self.on_write()
        self.v[name] = (items, value)
        self.writes.append((name, value))
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    def __getitem__(self, name: str) -> str:
        return self.v[name][1]

    def __setitem__(self, name: str, value: str) -> None:
        self.v[name] = (self.v[name][0], value)


class Volume:
    def __init__(self) -> None:
        self.held, self.holds = False, 0

    async def begin_change(self, *_a) -> None:
        self.held, self.holds = True, self.holds + 1

    async def end_change(self, *_a) -> None:
        self.held = False


@pytest.fixture
def unit(monkeypatch) -> Unit:
    u = Unit()
    monkeypatch.setattr(fr.subprocess, "run", u.run)
    monkeypatch.setattr(fr, "_get_usb_vid_pid", lambda n: ("1235", "821b", "Scarlett 16i16 4th Gen") if n == 4 else ("", "", ""))
    monkeypatch.setattr(interface_watch, "WATCH", interface_watch.Watch())
    monkeypatch.setattr(equipment, "MONITOR", equipment.Monitor())
    return u


CONFIG = {
    "multichannel": {"enabled": True, "device_id": "hw:4,0", "device_channels": 14, "matrix": {"input_a": ["bus1", "bus2", "bus3", "bus4"], "input_b": []}},
    "renderers": {"usb_input": {"enabled": True, "device_id": "hw:4,0", "input_port": "adat_1_3"}},
    "outputs": [
        {"id": "bus1", "name": "Woofers", "channel_offset": 0},
        {"id": "bus2", "name": "Tweeters", "channel_offset": 8},
        {"id": "bus3", "name": "SVS", "channel_offset": 2},
        {"id": "bus4", "name": "HSU", "channel_offset": 10},
    ],
}
RIGHT = {
    "Main Group Output 1 Source Playback Enum": "PCM 1",
    "Main Group Output 2 Source Playback Enum": "PCM 2",
    "Analogue 3 Playback Enum": "PCM 3",
    "Analogue 4 Playback Enum": "PCM 4",
    "S/PDIF 1 Playback Enum": "PCM 9",
    "S/PDIF 2 Playback Enum": "PCM 10",
    "ADAT 1 Playback Enum": "PCM 11",
    "ADAT 2 Playback Enum": "PCM 12",
}


@pytest.fixture
def state(tmp_path, unit):
    (tmp_path / "config.json").write_text(json.dumps(CONFIG))
    vol = Volume()
    return SimpleNamespace(config_store=ConfigStore(tmp_path / "config.json"), volume_controller=vol, orchestrator=SimpleNamespace(locked_by=""))


def look(state):
    return asyncio.run(interface_watch.WATCH.run_once(state))


def test_a_reset_unit_gets_every_used_output_back_with_the_sound_held(unit, state, caplog) -> None:
    unheard = []
    unit.on_write = lambda: unheard.append(state.volume_controller.held)
    unit["Clock Source Clock Source"] = "ADAT"
    headphones = unit["Analogue 5 Playback Enum"]
    with caplog.at_level(logging.INFO):
        res = look(state)
    assert res["ok"] and {n: unit[n] for n in RIGHT} == RIGHT
    assert unit["Clock Source Clock Source"] == "Internal"
    assert unit["Analogue 5 Playback Enum"] == headphones  # Hydra does not use it
    assert unheard and all(unheard) and not state.volume_controller.held
    first = next(i for i, w in enumerate(unit.writes) if w[0] == "Clock Source Clock Source")
    assert ("S/PDIF 1 Playback Enum", "Off") in unit.writes[:first]  # the tweeters are off before anything changes
    assert "S/PDIF 1 Playback Enum: PCM 5 -> PCM 9" in caplog.text and "after it was away or restarted" in caplog.text
    unit.writes.clear()
    caplog.clear()
    assert look(state)["ok"] and not unit.writes and not caplog.text
    unit["S/PDIF 1 Playback Enum"] = "PCM 1"  # forgets one thing by itself
    look(state)
    assert unit["S/PDIF 1 Playback Enum"] == "PCM 9" and "while it was running" in caplog.text
    assert interface_watch.WATCH.view(state.config_store.get())["restores"] == 2


def test_a_unit_that_kept_its_settings_is_not_touched(unit, state, caplog) -> None:
    for n, v in RIGHT.items():
        unit[n] = v
    for n in (1, 2):
        unit[f"Analogue {n} Playback Enum"] = f"PCM {n}"
    with caplog.at_level(logging.INFO):
        assert look(state)["ok"]
    assert not unit.writes and state.volume_controller.holds == 0 and "had kept all its settings" in caplog.text


def test_the_users_choice_not_to_repair(unit, state) -> None:
    state.config_store.get().interface_watch.auto_restore = False
    res = look(state)
    assert not res["ok"] and not unit.writes and state.volume_controller.holds == 0


def test_an_output_that_refuses_leaves_all_of_them_off_and_hydra_gives_up(unit, state) -> None:
    unit.refuse = {"S/PDIF 1 Playback Enum"}
    unit["S/PDIF 1 Playback Enum"] = "Mix A"
    for _ in range(6):
        res = look(state)
    assert "outputs are off" in res["problems"][0]
    assert unit["Analogue 3 Playback Enum"] == unit["S/PDIF 2 Playback Enum"] == "Off"
    assert state.volume_controller.holds == interface_watch.MAX_TRIES


def test_a_refused_clock_does_not_silence_the_speakers(unit, state) -> None:
    unit["Clock Source Clock Source"] = "ADAT"
    unit.refuse = {"Clock Source Clock Source"}
    for _ in range(5):
        res = look(state)
    assert not res["ok"] and "Clock Source" in res["problems"][0]
    assert {n: unit[n] for n in RIGHT} == RIGHT
    assert state.volume_controller.holds == interface_watch.MAX_TRIES


def test_stands_aside_for_a_measurement(unit, state, tmp_path) -> None:
    (tmp_path / "measure_restore.json").write_text("{}")
    assert look(state) is None and not unit.writes
    (tmp_path / "measure_restore.json").unlink()
    state.orchestrator.locked_by = "Subwoofer Tuning is open"
    assert look(state) is None and not unit.writes


def test_only_with_multichannel(unit, state) -> None:
    state.config_store.get().multichannel.enabled = False
    assert look(state) is None and not unit.writes


def test_the_players_wait_until_the_unit_can_be_read(unit, state, monkeypatch) -> None:
    unit.readable = False
    asyncio.run(interface_watch.before_sound(state))  # no driver: it will not appear, so no waiting
    monkeypatch.setattr(fr, "get_fcp_version", lambda: "1.0")
    waits = []

    async def sleep(s):
        waits.append(s)
        unit.readable = len(waits) >= 3

    monkeypatch.setattr(interface_watch.asyncio, "sleep", sleep)
    asyncio.run(interface_watch.before_sound(state))
    assert len(waits) == 3 and {n: unit[n] for n in RIGHT} == RIGHT


def test_saved_levels(unit, state, caplog) -> None:
    look(state)
    cfg = state.config_store.get()
    unit["Master Playback Volume"], unit["Analogue 3 Playback Volume"] = "-20", "-6"
    saved = asyncio.run(interface_watch.WATCH.remember(cfg))
    # The line input is ADAT, so the gains of the front inputs do not matter (a microphone may use them).
    assert saved["Master Playback Volume"] == "-20" and saved["Analogue 3 Playback Volume"] == "-6"
    assert not any("Gain" in n or n == "Analogue 1 Playback Volume" for n in saved)
    # The knob was turned by hand: said, not undone.
    unit["Master Playback Volume"] = "-10"
    unit.writes.clear()
    with caplog.at_level(logging.INFO):
        res = look(state)
        assert res["ok"] and res["notes"] == ["Output knob is -10, saved -20"] and not unit.writes
        assert "changed at the unit" in caplog.text
        assert asyncio.run(interface_watch.WATCH.put_levels_back(cfg)) == [] and unit["Master Playback Volume"] == "-20"
        # A reset takes routing and levels: both come back.
        unit.v = factory()
        assert look(state)["ok"]
    assert unit["Master Playback Volume"] == "-20" and unit["Analogue 3 Playback Volume"] == "-6"
    assert "Master Playback Volume: 0 -> -20" in caplog.text


def test_a_power_cut_that_only_loses_a_level(unit, state) -> None:
    look(state)
    unit["Master Playback Volume"] = "-20"
    asyncio.run(interface_watch.WATCH.remember(state.config_store.get()))
    unit["Master Playback Volume"] = "0"
    interface_watch.gone()
    look(state)
    assert unit["Master Playback Volume"] == "-20"


def test_an_analog_line_input_gets_its_channels_and_line_level_back(unit, state) -> None:
    state.config_store.get().renderers.usb_input.input_port = "front_1_2"
    unit["PCM 1 Capture Enum"], unit["Line In 1 Level Capture Enum"], unit["Line In 1 Phantom Power Capture Switch"] = "Off", "Inst", "on"
    assert look(state)["ok"]
    assert unit["PCM 1 Capture Enum"] == "Analogue 1" and unit["Line In 1 Level Capture Enum"] == "Line" and unit["Line In 1 Phantom Power Capture Switch"] == "off"


# ------------------------------------------------------------------ snapshots


def test_a_snapshot_loads_with_the_outputs_off_and_negative_levels(unit, state, tmp_path, caplog) -> None:
    folder = tmp_path / "focusrite_snapshots"
    unit["Analogue 3 Playback Volume"], unit["Line In 1 Gain Capture Volume"] = "-12", "20"
    unit["Analogue 1 Playback Enum"] = "S/PDIF 1"
    with caplog.at_level(logging.INFO):
        assert fr.save_focusrite_snapshot(4, "Good", folder)["ok"]
        assert "saved as snapshot 'Good' (saved by the user)" in caplog.text
        unit.v = factory()
        res = asyncio.run(interface_watch.load_snapshot(state, 4, "Good", folder))
    assert res["ok"] and not res["errors"] and res["changed_count"] == 3
    assert (unit["Analogue 3 Playback Volume"], unit["Line In 1 Gain Capture Volume"], unit["Analogue 1 Playback Enum"]) == ("-12", "20", "S/PDIF 1")
    level = unit.writes.index(("Analogue 3 Playback Volume", "-12"))
    off = {n for n, v in unit.writes[:level] if v in ("Off", "PCM 1") and "Playback Enum" in n}
    assert {"Analogue 3 Playback Enum", "S/PDIF 1 Playback Enum", "Main Group Output 1 Source Playback Enum"} <= off
    assert state.volume_controller.holds == 1 and "loaded by the user, 3 setting(s) changed, 0 not accepted" in caplog.text
    unit.writes.clear()
    asyncio.run(interface_watch.load_snapshot(state, 4, "Good", folder))
    assert not unit.writes  # nothing to change: no gap


def test_a_refused_setting_is_named_and_the_outputs_come_back(unit, tmp_path) -> None:
    unit["Line In 1 Gain Capture Volume"] = "20"
    fr.save_focusrite_snapshot(4, "Good", tmp_path)
    unit.v = factory()
    unit["S/PDIF 1 Playback Enum"] = "Mix A"
    unit.refuse = {"Line In 1 Gain Capture Volume"}
    res = fr.load_focusrite_snapshot(4, "Good", tmp_path)
    assert res["ok"] and res["errors"] == ["Line In 1 Gain Capture Volume: no"]
    assert unit["S/PDIF 1 Playback Enum"] == "PCM 5" and unit["Analogue 3 Playback Enum"] == "PCM 3"


def test_a_snapshot_of_another_model_is_refused(unit, tmp_path) -> None:
    (tmp_path / "old.json").write_text(json.dumps({"name": "old", "model": "Scarlett 6i6 USB", "controls": [{"name": "Analogue 3 Playback Enum", "value": "Off"}]}))
    res = fr.load_focusrite_snapshot(4, "old", tmp_path)
    assert not res["ok"] and "6i6" in res["error"] and not unit.writes


def test_the_backup_carries_the_snapshots(unit, tmp_path, caplog) -> None:
    store = ConfigStore(tmp_path / "a" / "config.json")
    fr.save_focusrite_snapshot(4, "Swap day", tmp_path / "a" / "focusrite_snapshots")
    with caplog.at_level(logging.INFO):
        _name, data = backup.create_backup_bytes(store, "v9")
    assert "1 interface snapshot(s): Swap day" in caplog.text
    raw = io.BytesIO(data)
    with zipfile.ZipFile(raw, "a") as zf:
        zf.writestr("focusrite_snapshots/../../evil.json", json.dumps({"controls": []}))
        zf.writestr("focusrite_snapshots/broken.json", "no json")
    other = ConfigStore(tmp_path / "b" / "config.json")
    unit.writes.clear()
    res = backup.restore_backup_bytes(raw.getvalue(), other, "v9")
    assert res["ok"] and res["restored_snapshots"] == 2 and not unit.writes
    assert sorted(p.name for p in (tmp_path / "b" / "focusrite_snapshots").iterdir()) == ["Swap day.json", "evil.json"]
    assert not (tmp_path / "evil.json").exists() and not (tmp_path / "b" / "evil.json").exists()


# ------------------------------------------------------------------ the web interface


@pytest.fixture
def client(tmp_path, monkeypatch, unit):
    (tmp_path / "config.json").write_text(json.dumps(CONFIG))
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app) as c:
        yield c


def test_api(client, unit) -> None:
    assert {n: unit[n] for n in RIGHT} == RIGHT  # right before the first sound
    row = client.get("/api/v2/interfaces").json()["interfaces"][0]
    assert row["watch"]["ok"] and row["watch"]["auto_restore"] and row["watch"]["levels"] == ""
    unit["Master Playback Volume"] = "-20"
    watch = client.post("/api/v2/interfaces/levels", json={"action": "remember"}).json()["watch"]
    assert "Output knob -20" in watch["levels"]
    unit["Master Playback Volume"] = "-3"
    assert client.post("/api/v2/interfaces/check").json()["watch"]["notes"]
    assert client.post("/api/v2/interfaces/levels", json={"action": "put_back"}).json()["watch"]["notes"] == []
    assert unit["Master Playback Volume"] == "-20"
    assert client.post("/api/v2/interfaces/levels", json={"action": "forget"}).json()["watch"]["levels"] == ""
    assert client.post("/api/v2/focusrite/snapshots/save", json={"card": 4, "name": "x"}).status_code == 200
    assert client.post("/api/v2/focusrite/snapshots/load", json={"card": 4, "name": "x"}).json()["errors"] == []
    # Undo brings the old settings back, so Hydra must not put its own in again.
    client.post("/api/v2/interfaces/set-up", json={"device_id": "hw:4,0"})
    assert client.post("/api/v2/interfaces/undo", json={"device_id": "hw:4,0"}).status_code == 200
    assert client.get("/api/v2/interfaces").json()["interfaces"][0]["watch"]["auto_restore"] is False
    assert client.put("/api/v2/interfaces/watch", json={"auto_restore": True}).json()["watch"]["ok"]


def test_config_defaults() -> None:
    cfg = HydraConfig()
    assert cfg.interface_watch.auto_restore and cfg.interface_watch.levels == {} and cfg.equipment_monitor.levels == {}
    assert interfaces.CATALOG[0].routable
