"""The floor plan: where the microphone was and which speaker, as notes on a sweep."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest
from app.audio import room_plan
from app.audio.rew_link import RewLink
from app.main import app
from app.system import backup
from fastapi.testclient import TestClient
from rew_mock import sweep
from test_rew_link import link, master, poll, rew  # noqa: F401  (rew is a fixture)

PLAN = json.loads((Path(__file__).resolve().parents[2] / "tools" / "ui_e2e" / "room.json").read_text(encoding="utf-8"))


def put_plan(folder: Path, plan: dict = PLAN) -> room_plan.Room:
    room = room_plan.parse(plan)
    room_plan.save(folder, room)
    return room


def test_a_click_near_a_seat_means_that_seat() -> None:
    room = room_plan.parse(PLAN)
    assert room_plan.locate(room, "other", "", {"x": 112, "y": 58}) == ("seat", "", {"x": 110, "y": 60, "spot": "mlp"})
    assert room_plan.locate(room, "seat", "", {"x": 109, "y": 31}) == ("other", "Front 2", {"x": 110, "y": 30, "spot": "front2"})
    assert room_plan.locate(room, "spot:front2")[:2] == ("other", "Front 2")
    assert room_plan.locate(room, "seat")[2]["spot"] == "mlp"
    position, place, mic = room_plan.locate(room, "other", "", {"x": 110, "y": 100})
    assert (position, place, mic) == ("other", "about 3.3 ft from MLP", {"x": 110, "y": 100, "spot": ""})
    assert room_plan.locate(room, "left") == ("left", "", None)
    with pytest.raises(ValueError, match="outside"):
        room_plan.locate(room, "other", "", {"x": 900, "y": 10})
    with pytest.raises(ValueError, match="not on the floor plan"):
        room_plan.locate(room, "spot:gone")


def test_a_speaker_stands_for_its_sweep_choices() -> None:
    names = {"left_subs": "Left speaker + subs", "sub:a1:left": "SVS subs left alone", "sub:b2:left": "HSU subs left alone", "sub:b2:right": "HSU subs right alone"}
    spot = room_plan.Spot(id="x", kind="speaker", name="x", x=0, y=0, plays=["left_subs", "rear", "sub:hsu:right"])
    assert room_plan.matches(spot, names) == ["left_subs", "sub:b2:right"]
    room = room_plan.parse(PLAN)
    assert room_plan.speaker_at(room, "rear", {"rear": "Rear DBA sub alone"}) == {"x": 20, "y": 30, "spot": "dba"}
    assert room_plan.speaker_at(room, "center", names) is None


def test_a_sub_can_sound_in_a_sweep_it_is_not_about() -> None:
    names = {"left_subs": "Left speaker + subs", "sub:b2:left": "HSU subs left alone"}
    spot = room_plan.Spot(id="x", kind="speaker", name="x", x=0, y=0, plays=["sub:hsu:left"], also=["left_subs", "right_subs"])
    assert room_plan.matches(spot, names) == ["sub:b2:left"]
    assert room_plan.matches(spot, names, spot.also) == ["left_subs"]
    room = room_plan.parse({**PLAN, "spots": [*PLAN["spots"], spot.model_dump()]})
    assert room_plan.speaker_at(room, "left_subs", names)["spot"] != "x", "the distance stays to the main speaker"


@pytest.mark.parametrize(
    "change,words",
    [
        ({"outline": [[0, 0], [1, 1]]}, "outline"),
        ({"spots": [PLAN["spots"][0], PLAN["spots"][0]]}, "same id"),
        ({"spots": [{**PLAN["spots"][2], "main": True}]}, "main seat"),
        ({"shapes": [{"kind": "cat"}]}, "kind"),
        ({"outline": [[0, 0], [1e9, 0], [1e9, 10]]}, "less than or equal"),
        ({"script": "x"}, "Extra"),
    ],
)
def test_a_bad_plan_says_what_is_wrong(change, words) -> None:
    with pytest.raises(room_plan.RoomPlanError, match=words):
        room_plan.parse({**PLAN, **change})


def test_clicks_label_sweeps_and_go_into_hydras_copy(tmp_path, rew) -> None:  # noqa: F811
    put_plan(tmp_path)
    x = link(tmp_path, rew, master())
    poll(x)
    x.set_next("left_subs", "other", mic={"x": 111, "y": 31})
    v = x.view()
    assert v["next"]["position_id"] == "spot:front2" and v["next"]["distance"] == "8.8 ft"
    assert [p["id"] for p in v["positions"]] == ["seat", "left", "right", "spot:front2", "other"]
    rew.rows.append(sweep("One"))
    v = poll(x)
    s = v["sweeps"][0]
    assert (s["speaker"], s["position"], s["place"], s["position_id"], s["distance"]) == ("left_subs", "other", "Front 2", "spot:front2", "8.8 ft")
    uuid = s["uuid"]
    saved = json.loads(gzip.decompress(x._file(uuid).read_bytes()))["label"]
    assert saved["mic"] == {"x": 110, "y": 30, "spot": "front2"} and saved["speaker_at"]["spot"] == "left" and saved["unit"] == "in"
    x.label(uuid, "rear", "seat", dba=True, fir=False)
    saved = json.loads(gzip.decompress(x._file(uuid).read_bytes()))["label"]
    assert saved["speaker_name"] == "Rear DBA sub alone" and saved["mic"]["spot"] == "mlp" and saved["speaker_at"]["spot"] == "dba"
    assert x.stored(uuid)["ir"]["data"]  # the sweep itself is as it was
    # The plan taken away: the labels stay readable.
    (tmp_path / room_plan.FILE).unlink()
    s = x.view()["sweeps"][0]
    assert s["position"] == "seat" and s["mic"] is None and s["distance"] == ""
    assert RewLink(tmp_path, lambda: master()).sweeps[uuid]["speaker"] == "rear"


def test_the_plan_over_the_web_and_in_backups(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app) as client:
        store = app.state.config_store
        store.save(master())
        assert client.get("/api/room-plan").json()["plan"] is None
        assert client.put("/api/room-plan", json={**PLAN, "outline": []}).status_code == 422
        assert client.put("/api/room-plan", content=b"{nope").status_code == 422
        assert client.put("/api/room-plan", content=b" " * (room_plan.MAX_BYTES + 1)).status_code == 413
        got = client.put("/api/room-plan", json=PLAN).json()
        assert got["plan"]["name"] == "Test room" and got["plays"]["left"] == ["left_subs", "left_main"] and got["revision"]
        _, data = backup.create_backup_bytes(store, "v8.1.0")
        assert client.delete("/api/room-plan").json()["plan"] is None
        backup.restore_backup_bytes(data, store, "v8.1.0")
        assert client.get("/api/room-plan").json()["plan"]["name"] == "Test room"
