"""DBA wizard: analyze the REW sweeps already stored on the box, and the length unit setting."""

from __future__ import annotations

import json

import pytest
from app.config import HydraConfig
from app.main import app
from fastapi.testclient import TestClient

SWEEP = "\n".join(["* REW export"] + [f"{f}.0 {75.0 + (5.0 if f == 29 else 0.0):.2f} 0.0" for f in range(15, 251)])

SWEEP_R = SWEEP.replace("* REW export", "* REW export right")


def _client(tmp_path, monkeypatch, config: dict | None = None) -> TestClient:
    path = tmp_path / "config.json"
    if config is not None:
        path.write_text(json.dumps(config))
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(path))
    return TestClient(app, follow_redirects=False)


@pytest.fixture
def client(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        yield c


# ------------------------------------------------------------------ length unit


def test_length_unit_defaults_to_feet(client) -> None:
    assert HydraConfig().system.length_unit == "ft"
    assert client.get("/api/v2/config").json()["system"]["length_unit"] == "ft"


def test_old_config_without_the_setting_loads_as_feet(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch, {"system": {"github_repo": "owner/repo"}}) as c:
        system = c.get("/api/v2/config").json()["system"]
    assert system["length_unit"] == "ft" and system["github_repo"] == "owner/repo"


def test_length_unit_can_be_switched_and_is_validated(client) -> None:
    assert client.put("/api/config/system", json={"length_unit": "m"}).status_code == 200
    assert client.get("/api/v2/config").json()["system"]["length_unit"] == "m"
    assert client.put("/api/config/system", json={"length_unit": "yd"}).status_code == 422
    assert client.get("/api/v2/config").json()["system"]["length_unit"] == "m"
    # a partial system update (like Check Releases) must not reset the unit
    assert client.put("/api/config/system", json={"github_repo": "owner/repo"}).status_code == 200
    assert client.get("/api/v2/config").json()["system"]["length_unit"] == "m"


def test_length_unit_is_in_the_settings_index(client) -> None:
    fields = {f["path"]: f for f in client.get("/api/v2/settings").json()["fields"]}
    assert fields["system.length_unit"]["kind"] == "enum"
    assert fields["system.length_unit"]["options"] == ["ft", "m"]
    assert fields["system.length_unit"]["page"] == "maintain/system"


# ------------------------------------------------------------------ stored sweeps


def test_no_sweeps_stored_yet(client) -> None:
    body = client.get("/api/dba/sweeps").json()
    assert body == {"has_saved_sweeps": False, "left_filename": "", "right_filename": "", "rear_filename": "", "saved_at": None}


def test_stored_sweeps_are_listed_and_can_be_analyzed_without_uploading_again(client) -> None:
    payload = {"left_txt": SWEEP, "right_txt": SWEEP_R, "left_filename": "L.txt", "right_filename": "R.txt", "room_length_m": 6.0, "room_width_m": 4.5, "room_height_m": 2.4}
    assert client.post("/api/dba/analyze", json=payload).status_code == 200

    stored = client.get("/api/dba/sweeps").json()
    assert stored["has_saved_sweeps"] is True
    assert (stored["left_filename"], stored["right_filename"], stored["rear_filename"]) == ("L.txt", "R.txt", "")
    assert stored["saved_at"]

    again = client.post("/api/dba/analyze", json={"use_saved": True, "room_length_m": 6.0, "room_width_m": 4.5, "room_height_m": 2.4})
    assert again.status_code == 200 and again.json()["ok"] is True
    assert again.json()["dba"]["rew_left_filename"] == "L.txt"


def test_rear_sweep_is_listed_when_stored(client) -> None:
    payload = {"left_txt": SWEEP, "right_txt": SWEEP_R, "rear_txt": SWEEP, "left_filename": "L.txt", "right_filename": "R.txt", "rear_filename": "Rear.txt", "room_length_m": 6.0, "room_width_m": 4.5, "room_height_m": 2.4}
    assert client.post("/api/dba/analyze", json=payload).status_code == 200
    assert client.get("/api/dba/sweeps").json()["rear_filename"] == "Rear.txt"


def test_analyzing_stored_sweeps_with_none_stored_is_a_clear_error(client) -> None:
    res = client.post("/api/dba/analyze", json={"use_saved": True, "room_length_m": 6.0, "room_width_m": 4.5, "room_height_m": 2.4})
    assert res.status_code == 400
    assert "no saved sweeps" in res.json()["detail"].lower()


def test_identical_left_and_right_sweeps_are_refused_and_logged(client, caplog) -> None:
    payload = {"left_txt": SWEEP, "right_txt": SWEEP, "left_filename": "L.txt", "right_filename": "R.txt", "room_length_m": 6.0, "room_width_m": 4.5, "room_height_m": 2.4}
    with caplog.at_level("INFO"):
        res = client.post("/api/dba/analyze", json=payload)
    assert res.status_code == 400 and "identical" in res.json()["detail"]
    assert "DBA REW analysis input (uploaded): left=L.txt" in caplog.text
    assert "refused" in caplog.text


def test_analysis_log_reports_the_recommended_values(client, caplog) -> None:
    payload = {"left_txt": SWEEP, "right_txt": SWEEP_R, "left_filename": "L.txt", "right_filename": "R.txt", "room_length_m": 6.0, "room_width_m": 4.5, "room_height_m": 2.4}
    with caplog.at_level("INFO"):
        body = client.post("/api/dba/analyze", json=payload).json()
    want = f"delay={body['analysis']['recommended']['rear_delay_ms']:.2f}ms"
    assert "recommended:" in caplog.text and want in caplog.text
