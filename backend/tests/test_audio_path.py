"""Audio Path, "What plays" (v8.1): the picture says what the settings do, and changes nothing."""

from __future__ import annotations

import json

import measure_sim as sim
import pytest
from app.audio import focusrite, interfaces, multichannel, path_view, profiles
from app.config import HydraConfig
from app.features import build_manifest
from app.layouts import LayoutStore, builtin_layouts
from app.main import app
from app.output import scarlett
from fastapi.testclient import TestClient

DEV = sim.DEV
PLANNED = next(x for x in builtin_layouts() if x.id == "planned-16i16")
ITF = interfaces.CATALOG[0]


class Box:
    """A 16i16 that sends every USB channel to its own socket, as Hydra sets it up."""

    def __init__(self) -> None:
        self.plays = {f"Analogue {n}": n for n in range(1, 9)} | {f"S/PDIF {n}": 8 + n for n in (1, 2)} | {f"ADAT {n}": 10 + n for n in range(1, 9)}

    def state(self, _card):
        return {"routing": {"all_sinks": [{"control": f"{k} Playback Enum", "value": v if isinstance(v, str) else f"PCM {v}"} for k, v in self.plays.items()]}}


@pytest.fixture
def box(monkeypatch) -> Box:
    b = Box()
    monkeypatch.setattr(interfaces, "identify", lambda dev: ITF if dev == DEV else None)
    monkeypatch.setattr(interfaces, "card_number", lambda dev: 4 if dev == DEV else None)
    monkeypatch.setattr(interfaces, "_state", b.state)
    monkeypatch.setattr(focusrite, "_grouped_outputs", lambda _s: set())
    return b


def planned(**changes) -> HydraConfig:
    cfg = sim.settings()
    cfg.volume.mode = "software"
    line = cfg.renderers.usb_input
    line.device_id, line.device_name, line.input_port = DEV, "Scarlett 16i16 4th Gen", "adat_1_3"
    for bus_id, values in changes.items():
        bus = next(b for b in cfg.outputs if b.id == bus_id)
        for k, v in values.items():
            setattr(bus, k, v)
    return HydraConfig.model_validate(cfg.model_dump())


def rows(view: dict) -> dict[str, dict]:
    return {o["id"]: o for o in view["outputs"]}


def value(view: dict, output: str, label: str, source: str = "input_a") -> str:
    return dict(rows(view)[output]["paths"][source]["rows"])[label]


# ------------------------------------------------------------------ the words match the sound


def test_every_output_with_its_socket_filters_and_level(box) -> None:
    v = path_view.describe(planned(bus1={"trim_db": -4.0}, bus4={"trim_db": -9.0}))
    o = rows(v)
    assert [(x["channels"], x["jack"]) for x in v["outputs"][:4]] == [
        ("Channels 1\u20132", "Line outputs 1\u20132"),
        ("Channels 3\u20134", "Line outputs 3\u20134"),
        ("Channels 9\u201310", "S/PDIF output"),
        ("Channels 11\u201312", "ADAT 1\u20132, to a second 16i16"),
    ]
    assert value(v, "bus1", "Crossover") == "High-pass 120 Hz, 24 dB/oct. Low-pass 2500 Hz, 24 dB/oct"
    assert value(v, "bus1", "Level and delay") == "-4 dB, no delay"
    assert value(v, "bus2", "Level and delay") == "0 dB, no delay, right 9 ms later"
    assert value(v, "bus4", "Speaker EQ") == "Low cut 15 Hz, 18 dB/oct. 18 Hz +6.5 dB"
    assert value(v, "bus4", "Plays") == "Left + right, mixed to mono"
    assert value(v, "dba_rear", "Level and delay") == "+3 dB, 15.08 ms delay, inverted"
    assert o["dba_rear"]["kind"] == "dba" and v["warnings"] == [] and v["device"]["routing_read"]


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"bus1": {"muted": True}},
        {"bus3": {"xo_highpass": {"enabled": False}}},  # a tweeter without its high-pass
        {"bus4": {"lfe": True}},
        {"bus4": {"lfe": True, "speaker_eq": {"enabled": False}}},  # LFE without a low cut
        {"bus2": {"mono": True, "trim_db": -6.0, "polarity_inverted": True}},
    ],
)
@pytest.mark.parametrize("matrix", [None, {"input_a": ["bus1", "bus3"], "input_b": ["bus2", "bus4"]}])
def test_the_picture_agrees_with_what_camilladsp_gets(box, changes, matrix) -> None:
    cfg = planned(**changes)
    if matrix:
        cfg.multichannel.matrix = matrix
    view = path_view.describe(cfg)
    for source in multichannel.INPUTS:
        dsp = multichannel.build_multichannel_camilladsp_config(
            cfg, source, capture_rate=96000, bridge=source == "input_b", capture_device=DEV, capture_channel_count=18 if source == "input_b" else 2, capture_first=10 if source == "input_b" else 0
        )
        mixed = {m["dest"]: [s["channel"] for s in m["sources"]] for m in dsp["mixers"][multichannel.MIXER]["mapping"]}
        for bus in cfg.outputs:
            path = rows(view)[bus.id]["paths"][source]
            sources = mixed.get(bus.channel_offset)
            trim = dsp["filters"].get(f"{bus.id}_trim", {}).get("parameters", {})
            assert (path["state"] == "plays") == (sources is not None and not trim.get("mute", False)), (bus.id, source, path)
            if path["state"] == "plays":
                assert (path["plays"] == "LFE only") == (sources == [12]), (bus.id, source)
                assert ("mono" in path["plays"]) == (len(sources) == 2)
                assert ("(for the LFE)" in value(view, bus.id, "Crossover", source)) == (f"{bus.id}_lfe_lp" in dsp["filters"])
                assert ("inverted" in value(view, bus.id, "Level and delay", source)) == bool(trim.get("inverted"))


def test_a_silent_output_says_why(box) -> None:
    v = path_view.describe(planned(bus1={"muted": True}, bus3={"xo_highpass": {"enabled": False}}))
    assert rows(v)["bus1"]["paths"]["input_a"]["state"] == "muted"
    tweeter = rows(v)["bus3"]["paths"]["input_a"]
    assert tweeter["state"] == "protected" and "no high-pass filter" in tweeter["plays"]


def test_the_rear_sub_follows_its_switches(box) -> None:
    cfg = planned()
    cfg.dba.rear_muted = True
    assert rows(path_view.describe(cfg))["dba_rear"]["paths"]["input_a"]["state"] == "muted"
    cfg.dba.rear_output_enabled = False
    assert rows(path_view.describe(cfg))["dba_rear"]["paths"]["input_a"]["state"] == "off"
    cfg.dba.rear_output_enabled, cfg.dba.rear_muted, cfg.multichannel.input_a_rate = True, False, 48000
    assert "the DBA link runs at" in value(path_view.describe(cfg), "dba_rear", "Plays")
    cfg.system.node_role = "standalone"
    assert "dba_rear" not in rows(path_view.describe(cfg))


# ------------------------------------------------------------------ sockets


def test_the_socket_comes_from_the_interfaces_own_routing(box) -> None:
    box.plays["Analogue 1"], box.plays["Analogue 2"], box.plays["Analogue 3"], box.plays["Analogue 4"] = 3, 4, 1, 2
    v = path_view.describe(planned())
    assert rows(v)["bus1"]["jack"] == "Line outputs 3\u20134" and rows(v)["bus2"]["jack"] == "Line outputs 1\u20132"
    assert "sends channels 1\u20132 to Line outputs 3\u20134, not to Line outputs 1\u20132" in v["warnings"][0]["text"]


def test_swapped_split_and_missing_sockets(box) -> None:
    box.plays["Analogue 1"], box.plays["Analogue 2"] = 2, 1
    box.plays["Analogue 4"] = "Mix B"
    box.plays["S/PDIF 1"] = box.plays["S/PDIF 2"] = "Analogue 1"
    text = {w["output"]: w["text"] for w in path_view.describe(planned())["warnings"]}
    assert "left and right are swapped" in text["bus1"] and "only part of channels 3\u20134" in text["bus2"] and "to no socket" in text["bus3"]
    assert rows(path_view.describe(planned()))["bus3"]["jack"] == "No socket"


def test_an_unplugged_interface_keeps_its_picture(box, monkeypatch) -> None:
    monkeypatch.setattr(interfaces, "identify", lambda _d: None)
    monkeypatch.setattr(interfaces, "card_number", lambda _d: None)
    cfg = planned()
    cfg.multichannel.device_name = "Scarlett 16i16 4th Gen \u2014 USB Audio (hw:CARD=Gen,DEV=0)"
    v = path_view.describe(cfg)
    assert rows(v)["bus3"]["jack"] == "S/PDIF output" and v["device"]["routing_read"] is False
    cfg.multichannel.device_name = "Digiface USB"
    v = path_view.describe(cfg)
    assert v["device"]["panel"] is None and rows(v)["bus3"]["jack"] == "Digiface USB" and rows(v)["bus3"]["channels"] == "Channels 9\u201310"


def test_a_plain_stereo_dac(box) -> None:
    cfg = HydraConfig()
    cfg.audio.device_name = "SMSL DO100"
    v = path_view.describe(cfg)
    assert len(v["outputs"]) == 1 and v["outputs"][0]["jack"] == "SMSL DO100" and v["outputs"][0]["channels"] == ""
    assert [s["id"] for s in v["sources"]] == ["input_a"] and v["warnings"] == []


# ------------------------------------------------------------------ the wiring list


def test_the_planned_layout_matches_the_planned_settings(box) -> None:
    v = path_view.describe(planned(), PLANNED)
    o = rows(v)
    assert v["warnings"] == []
    assert (o["bus1"]["cables"], o["bus2"]["cables"], o["bus3"]["cables"]) == ([3, 4], [5, 6], [2])
    assert o["bus4"]["cables"] == [14] and o["bus4"]["cables_after"] == [11, 12] and o["bus4"]["speaker"] == "HSU front and HSU rear"


def test_a_tweeter_on_another_socket_is_a_red_warning(box) -> None:
    warnings = path_view.describe(planned(bus1={"channel_offset": 8}, bus3={"channel_offset": 0}), PLANNED)["warnings"]
    bad = {w["output"]: w["text"] for w in warnings if w["level"] == "bad"}
    assert set(bad) == {"bus1", "bus3"}
    assert "is set up as a tweeter and plays on Line outputs 1\u20132, but your wiring list has the Woofers there" in bad["bus3"]


def test_full_range_sound_on_the_tweeter_socket_is_a_red_warning(box) -> None:
    v = path_view.describe(planned(bus3={"crossover_role": "none"}), PLANNED)
    assert [(w["level"], w["output"]) for w in v["warnings"]] == [("bad", "bus3")] and "has no crossover" in v["warnings"][0]["text"]


def test_two_subs_exchanged_are_noticed_by_name(box) -> None:
    v = path_view.describe(planned(bus2={"channel_offset": 10}, bus4={"channel_offset": 2}), PLANNED)
    assert {w["output"] for w in v["warnings"]} == {"bus2", "bus4"}
    assert "has the HSU front and HSU rear there and the SVS subs on Line outputs 3\u20134" in v["warnings"][0]["text"]
    # Names Hydra cannot match are not guessed at.
    assert path_view.describe(planned(bus2={"name": "Front bass"}, bus4={"name": "Big ones"}), PLANNED)["warnings"] == []


def test_a_speaker_nobody_plays_and_an_output_without_a_speaker(box) -> None:
    texts = [w["text"] for w in path_view.describe(planned(bus2={"channel_offset": 4}), PLANNED)["warnings"]]
    assert any("Headphones 1, but your wiring list has no speaker there" in t for t in texts)
    assert any("has the SVS subs on Line outputs 3\u20134, but no output plays there" in t for t in texts)


def test_a_wiring_list_for_another_interface_is_not_compared(box, monkeypatch) -> None:
    monkeypatch.setattr(interfaces, "identify", lambda dev: interfaces.CATALOG[1] if dev == DEV else None)
    v = path_view.describe(planned(), PLANNED)
    assert any("is for a different interface" in w["text"] for w in v["warnings"]) and rows(v)["bus1"]["cables"] == []


def test_built_in_layouts_name_real_jacks() -> None:
    jacks = {j.id for i in interfaces.CATALOG for j in i.outputs}
    assert {s.output for s in PLANNED.speakers if s.output} <= jacks & set(path_view.JACK_PORTS)
    assert all(s.role for s in PLANNED.speakers if s.output)


# ------------------------------------------------------------------ profiles


def test_a_preview_is_what_a_switch_would_give(box) -> None:
    cfg = planned(bus1={"trim_db": -4.0})
    cfg.profiles.enabled = True
    movies, _ = profiles.switch(cfg, "home_theater")
    movies.outputs[0].trim_db = -10.0
    movies.outputs[1].muted = True
    cfg, _ = profiles.switch(movies, "music")
    cfg.outputs[0].trim_db = -4.0
    saved = cfg.model_dump()
    now, then = path_view.for_profile(cfg, None), path_view.for_profile(cfg, "home_theater")
    assert cfg.model_dump() == saved
    assert value(now, "bus1", "Level and delay") == "-4 dB, no delay" and value(then, "bus1", "Level and delay") == "-10 dB, no delay"
    assert rows(then)["bus2"]["paths"]["input_b"]["state"] == "muted"
    assert (then["profiles"]["active"], then["profiles"]["shown"], then["source"], now["source"]) == ("music", "home_theater", "input_b", "input_a")
    assert then["profiles"]["note"] == ""
    assert value(now, "bus1", "Crossover") == value(then, "bus1", "Crossover")


def test_profiles_off_or_never_used(box) -> None:
    cfg = planned()
    v = path_view.for_profile(cfg, "home_theater")
    assert v["profiles"]["list"] == [] and v["profiles"]["shown"] == cfg.profiles.active_id
    cfg.profiles.enabled = True
    assert "has not been used yet" in path_view.for_profile(cfg, "home_theater")["profiles"]["note"]
    with pytest.raises(KeyError):
        path_view.for_profile(cfg, "party")


# ------------------------------------------------------------------ the API


@pytest.fixture
def client(tmp_path, monkeypatch, box):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    (tmp_path / "config.json").write_text(planned().storage_json(), encoding="utf-8")
    with TestClient(app) as c:
        yield c


def test_nothing_here_changes_the_config_or_the_interface(client, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(scarlett, "set_control", lambda *_a, **_k: pytest.fail("the interface was written to"))
    before = (tmp_path / "config.json").read_bytes()
    draft = {"multichannel": client.get("/api/v2/config").json()["multichannel"], "buses": client.get("/api/v2/config").json()["outputs"]}
    draft["buses"][0]["trim_db"] = -12
    res = client.post("/api/v2/audio-path/draft", json=draft).json()
    assert value(res, "bus1", "Level and delay") == "-12 dB, no delay"
    assert value(client.get("/api/v2/audio-path").json(), "bus1", "Level and delay") == "0 dB, no delay"
    draft["buses"][0]["channel_offset"] = 2
    assert "both use channel 3" in client.post("/api/v2/audio-path/draft", json=draft).json()["problems"][0]
    assert client.get("/api/v2/audio-path?profile=nope").status_code == 200  # profiles are off
    assert client.put("/api/v2/audio-path/wiring", json={"layout": "planned-16i16"}).status_code == 200
    assert client.put("/api/v2/audio-path/visibility", json={"always": True}).json()["always"] is True
    assert (tmp_path / "config.json").read_bytes() == before


def test_a_role_change_is_drawn_muted_as_apply_would_make_it(client) -> None:
    cfg = client.get("/api/v2/config").json()
    draft = {"multichannel": cfg["multichannel"], "buses": cfg["outputs"]}
    draft["buses"][1]["crossover_role"] = "woofer"
    assert rows(client.post("/api/v2/audio-path/draft", json=draft).json())["bus2"]["paths"]["input_a"]["state"] == "muted"


def test_the_wiring_list_is_kept_backed_up_and_forgotten(client, tmp_path) -> None:
    put = lambda layout: client.put("/api/v2/audio-path/wiring", json={"layout": layout})
    assert put("current").status_code == 422 and put("nope").status_code == 404
    file = client.get("/api/v2/layouts/planned-16i16/export").json()
    new = client.post("/api/v2/layouts/import", json=file).json()["id"]
    assert put(new).status_code == 200 and client.get("/api/v2/layouts").json()["wiring"] == new
    assert rows(client.get("/api/v2/audio-path").json())["bus1"]["cables"] == [3, 4]
    store = LayoutStore(tmp_path)
    text = store.backup_text()
    client.delete(f"/api/v2/layouts/{new}")
    assert client.get("/api/v2/layouts").json()["wiring"] is None
    store.restore_text(text)
    assert store.wiring().id == new
    store.restore_text(json.dumps({"version": 1}))  # a backup from before v8.1
    assert store.wiring() is None and store.always_show() is False
    client.put("/api/v2/audio-path/visibility", json={"always": True})
    put("planned-16i16")
    put(None)
    assert client.get("/api/v2/layouts").json()["wiring"] is None and LayoutStore(tmp_path).always_show()


# ------------------------------------------------------------------ who sees the page


def _in_menu(client) -> bool:
    pages = [p for m in client.get("/api/ui/manifest").json()["navigation"] for p in m["pages"] if p["id"] == "configure/setup"]
    listed = "configure/setup" in [p["id"] for p in client.get("/api/v2/settings").json()["pages"]]
    assert listed == pages[0]["available"]
    return pages[0]["available"]


def test_only_boxes_with_several_outputs_see_the_page(client, monkeypatch) -> None:
    assert _in_menu(client)  # Multichannel is on, plugged in or not
    cfg = app.state.config_store.get()
    cfg.multichannel.enabled = False
    app.state.config_store.save(cfg)
    monkeypatch.setattr(focusrite, "_list_alsa_cards", lambda: [(0, "vc4hdmi"), (1, "SMSL")])
    monkeypatch.setattr(interfaces, "identify", lambda _d: None)
    assert not _in_menu(client)
    assert client.get("/api/v2/layouts").status_code == 200  # only the menu changes
    client.put("/api/v2/audio-path/visibility", json={"always": True})
    assert _in_menu(client)
    client.put("/api/v2/audio-path/visibility", json={"always": False})
    solo = interfaces.CATALOG[2]
    monkeypatch.setattr(interfaces, "identify", lambda dev: solo if dev == "hw:1,0" else None)
    assert not _in_menu(client)  # one stereo output
    monkeypatch.setattr(interfaces, "identify", lambda dev: ITF if dev == "hw:1,0" else None)
    assert _in_menu(client)


@pytest.mark.parametrize("profile", ["standard", "lite", "dba_slave", "aes67_bridge"])
def test_other_builds_never_offer_it(client, profile) -> None:
    cfg = HydraConfig.model_validate({"system": {"install_profile": profile}})
    assert path_view.visibility(cfg, True)["shown"] is False
    assert next(f for f in build_manifest(cfg)["features"] if f["id"] == "audio_setup")["available"] is False
    app.state.config_store.save(cfg)
    assert client.get("/api/v2/audio-path").status_code == 404
