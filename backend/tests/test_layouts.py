"""Audio Setup (v7.1): layouts are shown and saved, and no audio setting is touched."""

from __future__ import annotations

import base64
import copy
import io
import json
import re
import zipfile

import pytest
from app.layouts import BUILTIN, MAX_IMPORTED, builtin_layouts, catalog
from app.main import app
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app) as c:
        yield c


def _layouts(client) -> dict:
    res = client.get("/api/v2/layouts")
    assert res.status_code == 200
    return {x["id"]: x for x in res.json()["layouts"]}


def _export(client, layout_id: str) -> dict:
    res = client.get(f"/api/v2/layouts/{layout_id}/export")
    assert res.status_code == 200
    assert "attachment" in res.headers["content-disposition"]
    return res.json()


def test_built_in_layouts_are_current_and_planned(client) -> None:
    rows = _layouts(client)
    assert list(rows) == list(BUILTIN)
    assert [rows[k]["name"] for k in rows] == ["Current", "Planned 16i16"]
    assert rows["planned-16i16"]["chosen"] == {"lfe": "hsu", "rear": "sub"}
    assert all(r["builtin"] and r["checked"] == [] for r in rows.values())


def test_every_cable_number_has_both_ends_or_leaves_the_drawn_boxes() -> None:
    """Numbers shared by two boxes are the two ends of one cable."""
    for layout in builtin_layouts():
        ends: dict[int, list[str]] = {}
        for cable in layout.cables:
            ends.setdefault(cable.number, []).append(cable.box)
        assert sorted(ends) == list(range(1, max(ends) + 1)), layout.id
        assert all(len(set(boxes)) == len(boxes) <= 2 for boxes in ends.values()), layout.id


def test_catalog_port_positions_are_on_the_panel() -> None:
    for name, device in catalog()["devices"].items():
        ids = [p[3] for panel in device["panels"] for p in panel["ports"] if len(p) > 3]
        assert len(ids) == len(set(ids)), name
        for panel in device["panels"]:
            assert all(0 <= p[1] <= 100 and 0 <= p[2] <= 100 for p in panel["ports"]), name


def test_no_request_changes_a_setting(client, tmp_path) -> None:
    config = tmp_path / "config.json"
    before = (config.read_bytes(), config.stat().st_mtime_ns)
    live = app.state.config_store.get().model_dump()
    _layouts(client)
    assert client.put("/api/v2/layouts/current/checked", json={"cable": "nano:1", "checked": True}).status_code == 200
    for choice, option in (("lfe", "all"), ("rear", "dba")):
        assert client.put("/api/v2/layouts/planned-16i16/chosen", json={"choice": choice, "option": option}).status_code == 200
    new = client.post("/api/v2/layouts/import", json=_export(client, "planned-16i16")).json()["id"]
    assert client.delete(f"/api/v2/layouts/{new}").status_code == 200
    assert (config.read_bytes(), config.stat().st_mtime_ns) == before
    assert app.state.config_store.get().model_dump() == live


def test_ticks_and_choices_are_kept(client, tmp_path) -> None:
    client.put("/api/v2/layouts/current/checked", json={"cable": "i6:1", "checked": True})
    client.put("/api/v2/layouts/current/checked", json={"cable": "nano:1", "checked": True})
    client.put("/api/v2/layouts/current/checked", json={"cable": "i6:1", "checked": False})
    client.put("/api/v2/layouts/planned-16i16/chosen", json={"choice": "rear", "option": "off"})
    rows = _layouts(client)
    assert rows["current"]["checked"] == ["nano:1"]
    assert rows["planned-16i16"]["checked"] == []  # each layout has its own ticks
    assert rows["planned-16i16"]["chosen"]["rear"] == "off"
    assert json.loads((tmp_path / "layouts.json").read_text())["checked"]["current"] == ["nano:1"]


def test_unknown_things_are_refused(client) -> None:
    assert client.put("/api/v2/layouts/nope/checked", json={"cable": "nano:1", "checked": True}).status_code == 404
    assert client.put("/api/v2/layouts/current/checked", json={"cable": "nano:99", "checked": True}).status_code == 422
    assert client.put("/api/v2/layouts/current/chosen", json={"choice": "lfe", "option": "hsu"}).status_code == 422
    assert client.get("/api/v2/layouts/nope/export").status_code == 404
    assert client.delete("/api/v2/layouts/current").status_code == 422
    assert client.delete("/api/v2/layouts/nope").status_code == 404


def test_export_leaves_out_room_tuning_and_identifiers(client) -> None:
    client.put("/api/v2/layouts/current/checked", json={"cable": "nano:2", "checked": True})
    for layout_id in BUILTIN:
        data = _export(client, layout_id)
        for speaker in data["speakers"]:
            for row in (speaker, *speaker["variants"]):
                assert "room_eq" not in row and "level" not in row
            assert speaker["speaker_eq"]  # speaker EQ is part of the layout
        text = json.dumps(data)
        assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", text)  # no network addresses
        assert not re.search(r"password|serial", text, re.IGNORECASE)
        assert "41 Hz" not in text and "15.08" not in text
    assert _export(client, "current")["checked"] == ["nano:2"]


def test_import_adds_a_copy_and_never_replaces(client) -> None:
    client.put("/api/v2/layouts/current/checked", json={"cable": "nano:2", "checked": True})
    exported = _export(client, "current")
    first = client.post("/api/v2/layouts/import", json=exported).json()["id"]
    second = client.post("/api/v2/layouts/import", json=exported).json()["id"]
    rows = _layouts(client)
    assert rows[first]["name"] == "Current (imported)" and rows[second]["name"] == "Current (imported 2)"
    assert rows[first]["checked"] == ["nano:2"] and rows[first]["builtin"] is False
    assert rows["current"]["speakers"][0]["level"] == "-2 dB, no delay"  # the original is untouched
    assert rows[first]["speakers"][0]["level"] is None


@pytest.mark.parametrize(
    "spoil",
    [
        lambda d: d.update(version=2),
        lambda d: d.update(format="something-else"),
        lambda d: d.update(password="x"),
        lambda d: d["boxes"][0].update(device="unknown-box"),
        lambda d: d["cables"][0].update(port="nowhere"),
        lambda d: d["cables"].append(copy.deepcopy(d["cables"][0])),
        lambda d: d["speakers"][0].update(cables=[77]),
        lambda d: d.update(name="x" * 500),
    ],
)
def test_a_bad_file_is_refused_with_a_reason(client, spoil) -> None:
    data = _export(client, "current")
    spoil(data)
    res = client.post("/api/v2/layouts/import", json=data)
    assert res.status_code == 422
    assert "Not a Hydra layout file" in res.json()["detail"]
    assert list(_layouts(client)) == list(BUILTIN)


def test_imports_are_limited(client) -> None:
    data = _export(client, "current")
    for _ in range(MAX_IMPORTED):
        assert client.post("/api/v2/layouts/import", json=data).status_code == 200
    assert client.post("/api/v2/layouts/import", json=data).status_code == 422


def test_a_damaged_file_is_kept_aside(client, tmp_path) -> None:
    (tmp_path / "layouts.json").write_text("{not json")
    assert list(_layouts(client)) == list(BUILTIN)
    client.put("/api/v2/layouts/current/checked", json={"cable": "nano:1", "checked": True})
    assert (tmp_path / "layouts.json.invalid").read_text() == "{not json"
    assert _layouts(client)["current"]["checked"] == ["nano:1"]


def test_the_rear_values_shown_are_the_saved_ones(client) -> None:
    assert client.get("/api/v2/layouts").json()["live"] == {}
    dba = app.state.config_store.get().dba
    before = (dba.enabled, dba.absorption_trim_db, dba.rear_delay_ms, dba.polarity_inverted)
    dba.enabled, dba.absorption_trim_db, dba.rear_delay_ms, dba.polarity_inverted = True, 3.0, 15.08, True
    try:
        assert client.get("/api/v2/layouts").json()["live"] == {"dba": "+3.0 dB, 15.08 ms, inverted"}
    finally:
        dba.enabled, dba.absorption_trim_db, dba.rear_delay_ms, dba.polarity_inverted = before


@pytest.mark.parametrize("profile", ["dba_slave", "aes67_bridge"])
def test_followers_do_not_offer_the_page(tmp_path, monkeypatch, profile) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"system": {"install_profile": profile}}))
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(path))
    with TestClient(app) as c:
        assert c.get("/api/v2/layouts").status_code == 404
        pages = [p for m in c.get("/api/ui/manifest").json()["navigation"] for p in m["pages"] if p["available"]]
        assert "configure/setup" not in [p["id"] for p in pages]


# ---------------------------------------------------------------- backup and restore


def _zip_of(client) -> bytes:
    res = client.get("/api/system/backups/download")
    assert res.status_code == 200
    return res.content


def _restore(client, data: bytes) -> dict:
    body = {"content_b64": base64.b64encode(data).decode(), "force": True}
    return client.post("/api/system/backups/restore-upload", json=body).json()


def test_backup_carries_the_layouts(client) -> None:
    layout = builtin_layouts()[0]
    cable = min(layout.cable_keys())
    assert client.put(f"/api/v2/layouts/{layout.id}/checked", json={"cable": cable, "checked": True}).status_code == 200
    imported = client.post("/api/v2/layouts/import", json=_export(client, layout.id)).json()["id"]
    data = _zip_of(client)
    assert "layouts.json" in zipfile.ZipFile(io.BytesIO(data)).namelist()

    client.delete(f"/api/v2/layouts/{imported}")
    client.put(f"/api/v2/layouts/{layout.id}/checked", json={"cable": cable, "checked": False})
    res = _restore(client, data)
    assert res["ok"] and res["restored_layouts"] and not res["layouts_error"]
    rows = _layouts(client)
    assert imported in rows and cable in rows[layout.id]["checked"]


def test_a_backup_without_usable_layouts_leaves_them_alone(client) -> None:
    layout = builtin_layouts()[0]
    cable = min(layout.cable_keys())
    old = _zip_of(client)  # nothing saved yet: no layouts.json in it
    assert "layouts.json" not in zipfile.ZipFile(io.BytesIO(old)).namelist()
    client.put(f"/api/v2/layouts/{layout.id}/checked", json={"cable": cable, "checked": True})
    res = _restore(client, old)
    assert res["ok"] and not res["restored_layouts"] and not res["layouts_error"]
    assert cable in _layouts(client)[layout.id]["checked"]

    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(old)) as src, zipfile.ZipFile(buf, "w") as dst:
        for name in src.namelist():
            dst.writestr(name, src.read(name))
        dst.writestr("layouts.json", '{"checked": 5}')
    res = _restore(client, buf.getvalue())
    assert res["ok"] and not res["restored_layouts"] and "damaged" in res["layouts_error"]
    assert cable in _layouts(client)[layout.id]["checked"]
