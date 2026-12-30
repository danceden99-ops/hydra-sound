"""Known interfaces: setup, S/PDIF input and clock, stereo on a many-channel device, line input, latency test."""

import json
import re
import subprocess
from types import SimpleNamespace

import pytest
from app.audio import camilladsp, focusrite, interfaces, multichannel
from app.config import ConfigStore, HydraConfig
from app.main import app
from app.system import latency_run
from fastapi.testclient import TestClient

SOURCES = ["Off", *(f"Analogue {n}" for n in range(1, 7)), "S/PDIF 1", "S/PDIF 2", *(f"PCM {n}" for n in range(1, 19)), "Mix A", "Mix B"]
MODES_16I16 = [(18, {44100, 48000}), (14, {88200, 96000}), (10, {176400, 192000})]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app, follow_redirects=False) as c:
        yield c


class Card:
    """An interface as ``amixer contents`` shows it."""

    def __init__(self) -> None:
        self.v: dict[str, tuple[list[str], str]] = {}
        for n in range(1, 19):
            self.v[f"PCM {n} Capture Enum"] = (SOURCES, f"Analogue {n}" if n <= 6 else {9: "S/PDIF 1", 10: "S/PDIF 2"}.get(n, "Off"))
        for n in range(1, 9):
            self.v[f"Analogue {n} Playback Enum"] = (SOURCES, "Mix A" if n % 2 else "Mix B")
        for n in (1, 2):
            self.v[f"S/PDIF {n} Playback Enum"] = (SOURCES, f"PCM {n + 4}")
            self.v[f"Line In {n} Level Capture Enum"] = (["Line", "Inst"], "Inst")
        self.v["Line In 1 Phantom Power Capture Switch"] = ([], "on")
        self.v["Clock Source Clock Source"] = (["Internal", "S/PDIF", "ADAT"], "Internal")
        self.v["Digital I/O Mode Capture Enum"] = (["ADAT", "Optical S/PDIF"], "ADAT")
        self.v["Sync Status"] = (["Unlocked", "Locked"], "Locked")
        self.writes: list[tuple[str, str]] = []
        self.lock_on_spdif = True

    def text(self) -> str:
        out = []
        for i, (name, (items, value)) in enumerate(self.v.items(), 1):
            out.append(f"numid={i},iface=MIXER,name='{name}'")
            if items:
                out.append(f"  ; type=ENUMERATED,access=rw------,values=1,items={len(items)}")
                out += [f"  ; Item #{n} '{x}'" for n, x in enumerate(items)]
                out.append(f"  : values={items.index(value)}")
            else:
                out += ["  ; type=BOOLEAN,access=rw------,values=1", f"  : values={value}"]
        return "\n".join(out)

    def set(self, name: str, value: str) -> None:
        self.v[name] = (self.v[name][0], value)
        self.writes.append((name, value))
        if name.startswith("Clock Source"):
            self.v["Sync Status"] = (self.v["Sync Status"][0], "Locked" if value == "Internal" or self.lock_on_spdif else "Unlocked")


@pytest.fixture
def card(monkeypatch) -> Card:
    c = Card()

    def run(cmd, **_k):
        if cmd[3] == "cset":
            c.set(re.search(r"name='(.*)'", cmd[4]).group(1), cmd[5])
        return SimpleNamespace(stdout=c.text() if cmd[3] == "contents" else "", stderr="", returncode=0)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(focusrite, "_get_usb_vid_pid", lambda n: ("1235", "821b", "Scarlett 16i16 4th Gen") if n == 4 else ("", "", ""))
    return c


def test_set_up_connects_every_jack_to_hydra(card) -> None:
    assert interfaces.identify("hw:1,0") is None and interfaces.status("hw:1,0", output=True) is None
    jack = interfaces.input_jack("hw:4,0", "front_1_2")
    before = interfaces.status("hw:4,0", output=True, jack=jack)
    assert not before["ready"] and before["can_set_up"]
    assert any("mixer" in p for p in before["problems"]) and any("Inst" in p for p in before["problems"]) and any("48V" in p for p in before["problems"])
    assert interfaces.set_up("hw:4,0")["ok"]
    assert interfaces.status("hw:4,0", output=True, jack=jack)["ready"]
    assert card.v["Analogue 3 Playback Enum"][1] == "PCM 3" and card.v["S/PDIF 1 Playback Enum"][1] == "PCM 9"
    assert not any("Gain" in name for name, _v in card.writes)
    card.writes.clear()
    interfaces.set_up("hw:4,0")
    assert card.writes == []


def test_an_interface_that_passes_inputs_through_is_left_alone(card, tmp_path) -> None:
    card.v["Analogue 1 Playback Enum"] = (SOURCES, "S/PDIF 1")
    assert interfaces.set_up_if_new("hw:4,0", tmp_path) == "left" and card.writes == []
    # Input to S/PDIF output feeds another box: kept, also when the user asks for the setup.
    card.v["S/PDIF 1 Playback Enum"] = (SOURCES, "Analogue 1")
    card.v["S/PDIF 2 Playback Enum"] = (SOURCES, "Analogue 2")
    interfaces.set_up("hw:4,0")
    assert card.v["Analogue 1 Playback Enum"][1] == "PCM 1" and card.v["S/PDIF 1 Playback Enum"][1] == "Analogue 1"


def test_input_channels_come_from_the_interfaces_own_routing(card) -> None:
    spdif = interfaces.input_jack("hw:4,0", "spdif_coax")
    assert interfaces.capture_channel("hw:4,0", spdif) == 8
    card.v["PCM 1 Capture Enum"], card.v["PCM 2 Capture Enum"] = (SOURCES, "S/PDIF 1"), (SOURCES, "S/PDIF 2")
    assert interfaces.capture_channel("hw:4,0", spdif) == 0


def test_the_clock_follows_a_digital_input_and_goes_back(card, tmp_path) -> None:
    coax, optical = (interfaces.input_jack("hw:4,0", p) for p in ("spdif_coax", "spdif_optical"))
    assert interfaces.clock_to_input("hw:4,0", interfaces.input_jack("hw:4,0", "back_3_4"), tmp_path) == "" and card.writes == []
    assert interfaces.clock_to_input("hw:4,0", coax, tmp_path, 0.1) == "" and card.v["Clock Source Clock Source"][1] == "S/PDIF"
    interfaces.clock_restore(tmp_path)
    assert card.v["Clock Source Clock Source"][1] == "Internal" and list(tmp_path.iterdir()) == []
    card.lock_on_spdif = False
    assert "No signal" in interfaces.clock_to_input("hw:4,0", coax, tmp_path, 0.1)
    assert card.v["Clock Source Clock Source"][1] == "Internal"  # music plays on
    assert "off and on" in interfaces.clock_to_input("hw:4,0", optical, tmp_path, 0.1)


# ------------------------------------------------------------------ stereo on a many-channel device


@pytest.fixture
def wide(monkeypatch) -> HydraConfig:
    monkeypatch.setattr(multichannel, "probe_playback_device", lambda dev, *_a: (True, MODES_16I16 if dev == "hw:4,0" else []))
    monkeypatch.setattr(multichannel, "_wide_modes", {})
    cfg = HydraConfig()
    cfg.audio.device_id, cfg.volume.mode = "hw:4,0", "software"
    monkeypatch.setattr(camilladsp, "_config_provider", lambda: cfg)
    return cfg


def test_a_16i16_plays_stereo_without_multichannel(wide) -> None:
    eff = camilladsp.multichannel_config()
    assert (eff.multichannel.device_channels, multichannel.fixed_rate(eff)) == (14, 96000)
    assert not wide.multichannel.enabled and multichannel.problems(eff) == []
    c = multichannel.build_multichannel_camilladsp_config(eff, "input_a", use_alsa_cdsp=True)
    assert c["devices"]["playback"]["channels"] == 14 and [m["dest"] for m in c["mixers"][multichannel.MIXER]["mapping"]] == [0, 1]
    assert "limit" in c["filters"]["master_volume"]["parameters"]
    wide.audio.resample_enabled, wide.audio.resample_rate = True, 48000
    assert camilladsp.multichannel_config().multichannel.device_channels == 18
    wide.audio.device_id = "hw:1,0"  # a stereo DAC: as before
    assert camilladsp.multichannel_config() is None


def test_a_wide_interface_keeps_the_dba_feed_and_software_volume(wide, monkeypatch) -> None:
    wide.system.node_role, wide.dba.enabled, wide.dba.aes67_sample_rate = "master", True, 96000
    eff = camilladsp.multichannel_config()
    assert multichannel.dba_tap_wanted(eff) and multichannel.dba_tap_problem(eff) == ""
    assert camilladsp.dba_tee_config() is None
    wide.system.node_role, wide.dba.enabled, wide.volume.mode = "standalone", False, "hardware"
    assert "volume control" in camilladsp.enforce_software_volume(wide) and wide.volume.mode == "software"


def test_the_chosen_pair_is_taken_from_the_recording(wide) -> None:
    eff = camilladsp.multichannel_config()
    c = multichannel.build_multichannel_camilladsp_config(eff, "input_b", capture_rate=96000, capture_device="hw:4,0", bridge=True, capture_channel_count=14, capture_first=8)
    assert [m["sources"][0]["channel"] for m in c["mixers"][multichannel.MIXER]["mapping"]] == [8, 9]


# ------------------------------------------------------------------ line input


def test_the_line_input_is_one_switch(client, card, monkeypatch) -> None:
    from app.api import routes, setup

    dev = {"alsa_device": "hw:4,0", "name": "Scarlett", "usb_serial": "x", "sample_rates": [44100, 48000, 96000], "card_index": 4, "is_usb": True}
    monkeypatch.setattr(setup, "list_capture_devices", lambda: [dev])
    line = client.app.state.orchestrator.renderers["usb_input"]
    calls = []

    async def toggle(payload, _request):
        calls.append(payload.active)
        line.active_routing = payload.active
        return {}

    monkeypatch.setattr(routes, "toggle_usb_input_routing", toggle)
    v = client.get("/api/v2/line-input").json()
    assert not v["on"] and v["devices"][0]["rates"] == [44100, 48000, 96000] and v["devices"][0]["ports"][3]["id"] == "spdif_coax"
    r = client.post("/api/v2/line-input", json={"device_id": "hw:4,0", "port": "spdif_coax", "sample_rate": 96000, "on": True}).json()
    uc = client.app.state.config_store.get().renderers.usb_input
    assert r["on"] and r["error"] == "" and calls == [True]
    assert (uc.enabled, uc.input_port, uc.input_type, uc.sample_rate) == (True, "spdif_coax", "spdif", 96000)
    client.post("/api/v2/line-input", json={"port": "back_3_4"})  # changed while playing: restarted
    assert calls == [True, False, True] and uc.input_type == "analog"
    assert not client.post("/api/v2/line-input", json={"on": False}).json()["on"]
    assert client.post("/api/v2/line-input", json={"device_id": "hw:9,0"}).status_code == 409
    line.active_routing = False


# ------------------------------------------------------------------ latency test


def _state(tmp_path):
    store = ConfigStore(tmp_path / "config.json")
    return SimpleNamespace(config_store=store, orchestrator=SimpleNamespace(renderers={}))


SOLO = {"device_id": "hw:5,0", "capture_id": "hw:CARD=USB,DEV=0", "name": "Solo", "inputs": []}
BIG = {"device_id": "hw:4,0", "capture_id": "hw:CARD=Gen,DEV=0", "name": "16i16", "inputs": [{"id": "front_1_2", "label": "x"}]}


@pytest.mark.asyncio
async def test_the_latency_test_puts_every_setting_back(tmp_path, monkeypatch) -> None:
    state = _state(tmp_path)
    store = state.config_store
    cfg = store.get()
    cfg.audio.device_id, cfg.volume.mode, cfg.volume.max_volume, cfg.dba.enabled = "hw:1,0", "software", 85, True
    store.save(cfg)
    saved = store.get().model_dump()
    test = latency_run.LatencyTest(state)
    used, answers = [], iter([{"ok": True, "ms": 0.56, "spread_ms": 0.0, "peak_db": -18.0, "runs": [0.56]}, *({"ok": True, "ms": m, "spread_ms": 0.1, "peak_db": -18.0, "runs": [m]} for m in (90.56, 45.56)), {"ok": False, "error": "x"}])

    async def use(c, line_on):
        store.save(c)
        used.append((c.audio.device_id, c.audio.latency_mode, line_on, (tmp_path / latency_run.RESTORE).exists()))

    async def measure(_meter):
        return next(answers)

    monkeypatch.setattr(test, "_use", use)
    monkeypatch.setattr(test, "_measure", measure)
    monkeypatch.setattr(latency_run.asyncio, "sleep", lambda _s: _done())
    test.start("baseline", SOLO, BIG)
    await test._task
    assert test.view()["step"] == "ready"
    test.start("hydra", SOLO, BIG)
    await test._task
    v = test.view()
    assert v["step"] == "done" and [r.get("ms") for r in v["results"]] == [90.0, 45.0, None]
    assert used == [*(("hw:4,0", m, True, True) for m in latency_run.MODES), ("hw:1,0", "standard", False, True)]
    assert store.get().model_dump() == saved and not (tmp_path / latency_run.RESTORE).exists()
    kept = json.loads((tmp_path / "latency_results.json").read_text(encoding="utf-8"))
    assert [r["ms"] for r in kept["results"]] == [90.0, 45.0, None] and kept["interface"] == BIG["name"]


async def _done() -> None:
    return None


def test_the_test_setup_is_quiet_and_plain(tmp_path) -> None:
    cfg = HydraConfig()
    cfg.dba.enabled, cfg.dba.rear_output_enabled, cfg.volume.max_volume = True, True, 100
    t = latency_run.test_settings(cfg, BIG, "low")
    assert (t.volume.max_volume, t.volume.current_volume, t.dba.rear_output_enabled) == (70, 70, False)
    assert t.renderers.usb_input.input_port == "front_1_2" and cfg.volume.max_volume == 100


def test_an_interrupted_latency_test_is_undone_at_the_next_start(tmp_path) -> None:
    store = ConfigStore(tmp_path / "config.json")
    before = store.get().model_copy(deep=True)
    before.volume.max_volume = 61
    (tmp_path / latency_run.RESTORE).write_text(json.dumps(before.model_dump(mode="json")))
    assert latency_run.restore_after_crash(store) and store.get().volume.max_volume == 61
    assert not latency_run.restore_after_crash(store)


def test_the_latency_test_never_plays_into_a_crossover(tmp_path) -> None:
    state = _state(tmp_path)
    test = latency_run.LatencyTest(state)
    assert "two USB" in test.problem(SOLO, SOLO) and test.problem(SOLO, BIG) == ""
    state.config_store.get().outputs[0].crossover_role = "tweeter"
    assert "crossover" in test.problem(SOLO, BIG)


def test_a_failed_latency_test_says_which_cable_to_check() -> None:
    explain = latency_run.LatencyTest.explain
    assert "cable 1" in explain({"in_db": -70.0, "out_db": -80.0, "rate": 48000}, "Solo", "16i16")
    assert "did not play it" in explain({"in_db": -10.0, "out_db": -138.0, "rate": 48000}, "Solo", "16i16")
    assert "cable 2" in explain({"in_db": -10.0, "out_db": -21.0, "rate": 48000}, "Solo", "16i16")


def test_the_latency_test_runs_a_16i16_at_48_khz(wide) -> None:
    wide.system.node_role, wide.dba.enabled, wide.dba.aes67_sample_rate = "master", True, 96000
    eff = multichannel.as_stereo_output(latency_run.test_settings(wide, BIG, "low"))
    assert (eff.multichannel.device_channels, multichannel.fixed_rate(eff)) == (18, 48000)


def test_a_line_input_that_loses_sound_is_reported(monkeypatch) -> None:
    from app.api import web_sound
    from app.system.health import evaluate_health

    line = SimpleNamespace(active_mode="dsp_bridge", active_capture_rate=96000)
    state = SimpleNamespace(orchestrator=SimpleNamespace(renderers={"usb_input": line}))
    clock = [100.0]
    monkeypatch.setattr(web_sound.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(web_sound, "_line_slow_since", None)
    assert web_sound._line_rate(state, {"capture_rate": 47998}) is None  # may still be settling
    clock[0] += 6
    slow = web_sound._line_rate(state, {"capture_rate": 47998})
    assert slow == {"is": 47998, "set": 96000}
    assert any("48.0 kHz instead of 96" in i["message"] for i in evaluate_health({"line_rate": slow}, {}, {})["issues"])
    assert web_sound._line_rate(state, {"capture_rate": 96010}) is None
