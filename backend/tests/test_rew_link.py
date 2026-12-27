"""REW Sweeps: sweeps appear by themselves, get a label, and REW is only read."""

from __future__ import annotations

import asyncio

import pytest
from app.audio import rew_link
from app.audio.rew_link import RewLink, check_hydra, check_setup, suggest
from app.config import HydraConfig
from app.main import app
from fastapi.testclient import TestClient
from rew_mock import Rew, sweep


def master(**dba) -> HydraConfig:
    cfg = HydraConfig()
    cfg.system.node_role = "master"
    cfg.dba.enabled = cfg.dba.rear_output_enabled = True
    for k, v in dba.items():
        setattr(cfg.dba, k, v)
    return cfg


@pytest.fixture
def rew():
    r = Rew()
    yield r
    r.close()


def link(tmp_path, rew, cfg=None, on=True) -> RewLink:
    cfg = cfg or master()
    out = RewLink(tmp_path, lambda: cfg)
    if on:
        out.configure(enabled=True, url=rew.url)
    return out


def poll(x: RewLink) -> dict:
    asyncio.run(x.poll())
    return x.view()


def levels(notes) -> list[str]:
    return [n["level"] for n in notes]


# ------------------------------------------------------------------ new sweeps


def test_off_by_default_and_silent(tmp_path, rew) -> None:
    x = link(tmp_path, rew, on=False)
    assert x.view()["state"] == "off" and x.view()["sweeps"] == []

    async def run() -> None:
        task = asyncio.create_task(x.run())
        await asyncio.sleep(0.2)
        task.cancel()

    asyncio.run(run())
    assert rew.calls == []
    with pytest.raises(ValueError, match="address"):
        x.configure(enabled=True)


def test_a_new_sweep_gets_the_label_chosen_before(tmp_path, rew) -> None:
    rew.rows.append(sweep("Old one"))
    x = link(tmp_path, rew, master(rear_muted=True))
    x.set_next("left_subs", "seat")
    v = poll(x)
    assert [(s["title"], s["new"], s["speaker"]) for s in v["sweeps"]] == [("Old one", False, "")]
    rew.rows.append(sweep("Dec 26 09:10"))
    v = poll(x)
    s = v["sweeps"][0]
    assert (s["title"], s["new"], s["speaker"], s["position"], s["dba"], s["fir"]) == ("Dec 26 09:10", True, "left_subs", "seat", False, False)
    assert "rear sub muted" in s["hydra"] and s["date"] == "2026-Dec-26 09:10:00"
    # The choice is used once. The microphone usually stays.
    assert v["next"]["speaker"] == "" and v["next"]["position"] == "seat"
    rew.rows.append(sweep("Next"))
    assert poll(x)["sweeps"][0]["speaker"] == ""


def test_dba_and_fir_boxes(tmp_path, rew) -> None:
    x = link(tmp_path, rew)
    v = poll(x)
    assert v["now"] == {"dba": True, "fir": False} and v["has_dba"]
    x.set_next("left_subs", "seat", dba=False, fir=True)
    rew.rows.append(sweep("One"))
    s = poll(x)["sweeps"][0]
    assert (s["dba"], s["fir"]) == (False, True)
    assert x.view()["next"]["dba"] is None  # back to what Hydra is set to
    x.label(s["uuid"], "left_subs", "seat", dba=True, fir=False)
    assert (x.view()["sweeps"][0]["dba"], x.view()["sweeps"][0]["fir"]) == (True, False)
    alone = RewLink(tmp_path / "x", HydraConfig)
    assert alone.view()["has_dba"] is False and "rear" not in {q["id"] for q in alone.view()["speakers"]}


def test_two_sweeps_at_once_are_not_guessed(tmp_path, rew) -> None:
    x = link(tmp_path, rew)
    poll(x)
    x.set_next("rear", "seat")
    rew.rows += [sweep("A"), sweep("B")]
    assert [s["speaker"] for s in poll(x)["sweeps"]] == ["", ""]


def test_files_imports_and_hydras_own_do_not_take_the_label(tmp_path, rew) -> None:
    x = link(tmp_path, rew)
    poll(x)
    x.set_next("rear", "seat")
    imported = sweep("Import")
    del imported["timingReference"], imported["signalToNoisedB"]
    own = {**imported, "title": "Hydra SVS left (main seat)", "uuid": "own"}
    rew.rows += [sweep("From a file", containingFileName="old.mdat"), imported, own]
    v = poll(x)
    assert [s["title"] for s in v["sweeps"]] == ["Import", "From a file"]
    assert not any(s["new"] or s["speaker"] for s in v["sweeps"]) and v["next"]["speaker"] == "rear"
    assert "Not a sweep" in v["sweeps"][0]["notes"][0]["text"] and v["sweeps"][1]["file"] == "old.mdat"


def test_labels_survive_a_restart_and_a_closed_rew(tmp_path, rew) -> None:
    rew.rows.append(sweep("One"))
    x = link(tmp_path, rew)
    uuid = poll(x)["sweeps"][0]["uuid"]
    x.label(uuid, "rear", "other", "  back row ")
    y = RewLink(tmp_path, master)
    s = y.view()["sweeps"][0]
    assert y.enabled and (s["speaker"], s["position_name"], s["in_rew"]) == ("rear", "back row", False)
    rew.rows[0]["title"], rew.rows[0]["containingFileName"] = "Renamed", "today.mdat"
    s = poll(y)["sweeps"][0]
    assert (s["title"], s["file"], s["speaker"], s["in_rew"]) == ("Renamed", "today.mdat", "rear", True)


def test_remove_takes_it_off_the_list_only(tmp_path, rew) -> None:
    rew.rows += [sweep("One"), sweep("Two")]
    x = link(tmp_path, rew)
    x.remove(poll(x)["sweeps"][0]["uuid"])
    v = poll(x)
    assert [s["title"] for s in v["sweeps"]] == ["One"] and v["removed"] == 1
    assert len(rew.rows) == 2 and rew.writes == []
    x.restore_removed()
    assert len(poll(x)["sweeps"]) == 2
    with pytest.raises(KeyError):
        x.remove("nope")


def test_rew_goes_away_and_comes_back(tmp_path, rew) -> None:
    rew.rows.append(sweep("One"))
    x = link(tmp_path, rew)
    poll(x)
    url = x.url
    x.url = "127.0.0.1:9"
    v = poll(x)
    assert v["state"] == "lost" and "does not answer" in v["error"] and v["setup"] == []
    x.url = url
    x.set_next("left_main", "seat")
    rew.rows.append(sweep("Two"))  # made while Hydra could not see REW
    v = poll(x)
    assert v["state"] == "connected" and v["sweeps"][0]["speaker"] == "left_main"


def test_switching_off_forgets_the_connection(tmp_path, rew) -> None:
    rew.rows.append(sweep("One"))
    x = link(tmp_path, rew)
    poll(x)
    x.configure(enabled=False)
    rew.rows.append(sweep("My own business"))
    assert x.view()["sweeps"] == []
    x.configure(enabled=True)
    assert not any(s["new"] for s in poll(x)["sweeps"])  # made while off: not taken as a new sweep


def test_a_damaged_file_and_a_bad_address(tmp_path, rew) -> None:
    (tmp_path / rew_link.FILE).write_text("{oops")
    x = link(tmp_path, rew)
    assert (tmp_path / f"{rew_link.FILE}.damaged").exists() and x.enabled
    with pytest.raises(ValueError):
        x.configure(url="1.2.3.4:99999")
    assert x.url == rew.url


# ------------------------------------------------------------------ is REW set up right?


def good() -> dict:
    return {"timing": "Acoustic", "offset": 0.0, "sweep": {"startFrequency": 15, "endFrequency": 300, "length": "512k"}, "level": {"value": -12.0, "unit": "dBFS"}, "protection": {"splLimitAbort": True, "clippingAbort": True, "dBSPLLimit": 95}, "mode": "Single"}


def test_a_good_setup_has_no_remarks() -> None:
    assert check_setup(good(), "left_subs") == [] and check_setup({}, "rear") == []


@pytest.mark.parametrize(
    ("change", "speaker", "level", "words"),
    [
        ({"timing": "None"}, "rear", "bad", "no timing reference"),
        ({"offset": 0.001}, "rear", "warn", "offset of 1 ms"),
        ({"sweep": {"startFrequency": 30, "endFrequency": 250, "length": "512k"}}, "rear", "warn", "Start at 20 Hz"),
        ({"sweep": {"startFrequency": 15, "endFrequency": 150, "length": "512k"}}, "left_subs", "warn", "at least 250 Hz"),
        ({"sweep": {"startFrequency": 15, "endFrequency": 300, "length": "128k"}}, "rear", "info", "256k or longer"),
        ({"level": {"value": -3.0, "unit": "dBFS"}}, "rear", "warn", "high (-3 dBFS)"),
        ({"protection": {"splLimitAbort": False, "clippingAbort": True, "dBSPLLimit": 100}}, "rear", "warn", "loudness stop is off"),
        ({"protection": {"splLimitAbort": True, "clippingAbort": False, "dBSPLLimit": 95}}, "rear", "warn", "input overloads"),
        ({"mode": "Repeated"}, "rear", "info", "Repeated"),
    ],
)
def test_each_wrong_setting_is_named(change, speaker, level, words) -> None:
    (note,) = check_setup({**good(), **change}, speaker)
    assert note["level"] == level and words in note["text"]


def test_a_rear_sweep_to_150_hz_is_fine_and_full_range_is_mentioned_after_the_dba() -> None:
    s = {**good(), "sweep": {"startFrequency": 15, "endFrequency": 150, "length": "512k"}}
    (note,) = check_setup(s, "rear")
    assert note["level"] == "info" and "enough here" in note["text"] and "300 Hz" in note["text"]
    assert "3000 Hz" in check_setup(good(), "left_subs", dba=True)[0]["text"]


def test_settings_are_read_as_text_or_json(tmp_path, rew) -> None:
    rew.settings["/measure/timing/reference"] = "None"
    for plain in (True, False):
        rew.plain = plain
        (tmp_path / str(plain)).mkdir()
        x = link(tmp_path / str(plain), rew)
        assert levels(poll(x)["setup"]) == ["bad"]
    del rew.settings["/measure/level"]  # an older REW without it
    assert poll(x)["state"] == "connected"


def test_hydras_own_settings_for_the_sweep() -> None:
    assert "still on" in check_hydra(master(), "left_main")[0]["text"]
    assert "needs it" in check_hydra(master(rear_muted=True), "rear")[0]["text"]
    assert check_hydra(master(rear_muted=True), "left_main") == [] and check_hydra(master(), "left_subs") == []
    assert "needs it" in check_hydra(master(rear_muted=True), "left_subs", dba=True)[0]["text"]
    assert "still on" in check_hydra(master(), "left_subs", dba=False)[0]["text"]
    assert "off in Hydra" in check_hydra(master(), "left_subs", fir=True)[0]["text"]


def test_other_outputs_that_would_play_along() -> None:
    import measure_sim as sim

    cfg = sim.settings()
    names = {b.name: b.id for b in cfg.outputs}
    cfg.dba.rear_muted = True
    sub = f"sub:{names['SVS']}:left"
    assert rew_link.speakers(cfg)[sub] == "SVS left alone"
    text = check_hydra(cfg, sub)[0]["text"]
    assert "Woofers" in text and "HSU" in text and "SVS" not in text and "Tweeters" not in text  # the chirp needs a tweeter
    assert "Woofers" not in check_hydra(cfg, "left_main")[0]["text"]
    assert suggest("svs right mlp", cfg) == {"speaker": f"sub:{names['SVS']}:right", "position": "seat", "dba": None, "fir": None}


# ------------------------------------------------------------------ names and finished sweeps


@pytest.mark.parametrize(
    ("title", "speaker", "dba"),
    [  # the user's sweeps of 2026-12-24
        ("DBA only with Left Ref (tweeter on) Dec 24", "rear", None),
        ("Left with DBA ON with Left Ref Dec 24", "left_subs", True),
        ("Right with DBA OFF with Right Ref Dec 24", "right_subs", False),
        ("LEFT DBA ON 15.08ms +3db  with Left Ref Dec 24", "left_subs", True),
        ("Dec 26 09:10", "", None),
        ("Left and right", "", None),
        ("Left", "", None),
        ("R no subs", "right_main", None),
    ],
)
def test_names_give_a_hint(title, speaker, dba) -> None:
    hint = suggest(title, master())
    assert (hint["speaker"], hint["dba"]) == (speaker, dba)


def test_a_finished_sweep_is_checked(tmp_path, rew) -> None:
    rew.rows += [
        sweep("Right DBA off", signalToNoisedB=9.0, micCalPath="No cal file"),
        sweep("No ref", timingReference="None"),
        sweep("Shifted", cumulativeIRShiftSeconds=0.001),
    ]
    x = link(tmp_path, rew)
    v = poll(x)
    uuid = v["sweeps"][2]["uuid"]
    x.label(uuid, "left_subs", "seat", dba=True)
    shifted, no_ref, right = x.view()["sweeps"]
    text = " ".join(n["text"] for n in right["notes"])
    assert "Noisy: 9 dB" in text and "calibration file" in text and "Right speaker + subs" in text and "says DBA off" in text
    assert levels(no_ref["notes"]) == ["bad"] and "shifted" in shifted["notes"][0]["text"]


# ------------------------------------------------------------------ the API


def test_the_whole_way(tmp_path, monkeypatch, rew) -> None:
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(rew_link, "FAST_S", 0.05)
    rew.rows.append(sweep("Old"))
    with TestClient(app) as c:
        before = (tmp_path / "config.json").read_bytes() if (tmp_path / "config.json").exists() else b""
        assert c.put("/api/rew/link", json={"enabled": True}).status_code == 422
        assert c.put("/api/rew/link", json={"enabled": True, "url": rew.url}).json()["enabled"]

        def wait(ok) -> dict:
            import time

            for _ in range(100):
                v = c.get("/api/rew/link").json()
                if ok(v):
                    return v
                time.sleep(0.05)
            raise AssertionError(v)

        wait(lambda v: v["state"] == "connected")
        assert c.put("/api/rew/link/next", json={"speaker": "left_main", "position": "seat"}).status_code == 200
        assert c.put("/api/rew/link/next", json={"speaker": "nobody", "position": "seat"}).status_code == 422
        rew.rows.append(sweep("New"))
        v = wait(lambda v: len(v["sweeps"]) == 2)
        assert v["sweeps"][0]["speaker"] == "left_main"
        uuid = v["sweeps"][0]["uuid"]
        assert c.put(f"/api/rew/link/sweeps/{uuid}", json={"speaker": "right_main", "position": "left"}).json()["sweeps"][0]["speaker"] == "right_main"
        assert c.delete(f"/api/rew/link/sweeps/{uuid}").json()["removed"] == 1
        assert c.delete("/api/rew/link/sweeps/nope").status_code == 404
        assert c.post("/api/rew/link/removed/restore").json()["removed"] == 0
        assert not c.put("/api/rew/link", json={"enabled": False}).json()["enabled"]
        after = (tmp_path / "config.json").read_bytes() if (tmp_path / "config.json").exists() else b""
        assert after == before
        cfg = app.state.config_store.get()
        cfg.system.install_profile = "lite"
        app.state.config_store.save(HydraConfig.model_validate(cfg.model_dump()))
        assert c.get("/api/rew/link").status_code == 404
    assert rew.writes == []  # REW was only read


# ------------------------------------------------------------------ Hydra's own copies


def test_new_and_labelled_sweeps_are_kept_and_work_without_rew(tmp_path, rew) -> None:
    rew.rows += [sweep("Old"), sweep("Other")]
    x = link(tmp_path, rew)
    old = poll(x)["sweeps"][1]["uuid"]
    assert not any(s["stored"] for s in x.view()["sweeps"])  # not everything REW happens to have open
    x.label(old, "rear", "seat")
    rew.rows.append(sweep("New"))
    poll(x)
    v = poll(x)
    kept = {s["title"]: s for s in v["sweeps"] if s["stored"]}
    assert set(kept) == {"Old", "New"} and kept["New"]["rear"]["trim_db"] == master().dba.absorption_trim_db
    x.configure(enabled=False)
    assert {s["title"] for s in x.view()["sweeps"]} == {"Old", "New"}

    calls = len(rew.calls)
    src = rew_link.Sweeps(RewLink(tmp_path, master), "127.0.0.1:9")  # after a restart, REW closed
    ir = asyncio.run(src.get_impulse_response(old))
    assert ir["sampleRate"] == 6000.0 and ir["timingReference"] == "Acoustic reference"
    fr = asyncio.run(src.get_frequency_response(old, 20.0, 100.0))
    assert fr["freqs"][0] >= 20 and fr["freqs"][-1] <= 100 and len(fr["freqs"]) == len(fr["spl"]) == len(fr["phase"])
    assert asyncio.run(src.noise_rows([old])) == [{"uuid": old, "signalToNoisedB": 24.3}]
    assert len(rew.calls) == calls


def test_deleting_removes_the_copy(tmp_path, rew) -> None:
    x = link(tmp_path, rew)
    poll(x)
    rew.rows.append(sweep("New"))
    uuid = poll(x)["sweeps"][0]["uuid"]
    assert len(list(x.folder.iterdir())) == 1
    x.remove(uuid)
    assert list(x.folder.iterdir()) == [] and x.stored(uuid) is None and rew.writes == []


def test_a_sweep_shifted_in_rew_is_copied_again(tmp_path, rew) -> None:
    x = link(tmp_path, rew)
    poll(x)
    rew.rows.append(sweep("New"))
    poll(x)
    fetched = lambda: sum(p.endswith("impulse-response") for _m, p in rew.calls)
    poll(x)
    assert fetched() == 1
    rew.rows[0]["cumulativeIRShiftSeconds"] = 0.002
    assert poll(x)["sweeps"][0]["stored"] and fetched() == 2


def test_a_sweep_that_cannot_be_copied_says_so_and_gives_up(tmp_path, rew, monkeypatch) -> None:
    x = link(tmp_path, rew)
    poll(x)
    rew.bad_ir = True
    rew.rows.append(sweep("New"))
    for _ in range(6):
        v = poll(x)
    assert v["sweeps"][0]["store_problem"] and not v["sweeps"][0]["stored"]
    assert sum(p.endswith("impulse-response") for _m, p in rew.calls) == rew_link.TRIES
    rew.bad_ir = False
    monkeypatch.setattr(rew_link, "MAX_STORED", 0)
    x.label(v["sweeps"][0]["uuid"], "rear", "seat")
    assert "Remove some first" in poll(x)["sweeps"][0]["store_problem"]


def test_a_damaged_copy_is_not_used(tmp_path, rew) -> None:
    x = link(tmp_path, rew)
    poll(x)
    rew.rows.append(sweep("New"))
    uuid = poll(x)["sweeps"][0]["uuid"]
    next(x.folder.iterdir()).write_bytes(b"\x1f\x8bnope")
    assert x.stored(uuid) is None
    assert asyncio.run(rew_link.Sweeps(x, rew.url).get_impulse_response(uuid))["sampleRate"] == 6000.0  # from REW then


def test_the_optimizer_runs_on_kept_sweeps_without_rew(tmp_path, monkeypatch, rew) -> None:
    """Swept once, then REW is closed: the DBA optimizer gives the same answer as with REW open."""
    import test_dba_optimizer as t

    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    x = link(tmp_path, rew)
    poll(x)
    ids = []
    for name, ir in zip(("Left", "Right", "Rear"), t._room(), strict=True):
        payload = t._payload(ir)
        rew.rows.append(sweep(name, _ir=payload["data"]))
        rew.ir_facts = {k: v for k, v in payload.items() if k != "data"}
        ids.append(poll(x)["sweeps"][0]["uuid"])
    body = dict(zip(("left_uuid", "right_uuid", "rear_uuid"), ids, strict=True))
    x.configure(enabled=False)
    with TestClient(app) as c:
        live = c.post("/api/dba/optimize", json={**body, "rew_url": rew.url}).json()["result"]["recommended"]
        calls = len(rew.calls)
        rew.close()
        res = c.post("/api/dba/optimize", json={**body, "rew_url": "127.0.0.1:9"})
        assert res.status_code == 200, res.text
        assert res.json()["result"]["recommended"] == live and len(rew.calls) == calls
        assert c.post("/api/rew/dba/analyze", json={**body, "rew_url": "127.0.0.1:9"}).status_code != 502
        gone = c.post("/api/dba/optimize", json={**body, "rear_uuid": "unknown", "rew_url": "127.0.0.1:9"})
        assert gone.status_code == 502  # not kept, and REW is closed
