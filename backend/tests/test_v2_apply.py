"""POST /api/v2/apply: several settings sections in one request."""

from __future__ import annotations

import pytest
from app.main import app
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app, follow_redirects=False) as c:
        yield c


def _renderers(client) -> dict:
    return client.get("/api/v2/config").json()["renderers"]


def test_applies_sections_in_a_fixed_order_and_reports_each(client) -> None:
    renderers = _renderers(client)
    renderers["slimproto"]["enabled"] = True
    renderers["slimproto"]["server"] = "lms.local:9000"
    ir = client.get("/api/v2/config").json()["ir"]
    ir["mode"] = "disabled"
    # sent in the "wrong" order on purpose
    res = client.post(
        "/api/v2/apply",
        json={"sections": [{"section": "ir", "payload": ir}, {"section": "renderers", "payload": renderers}]},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True
    assert [r["section"] for r in body["results"]] == ["renderers", "ir"]
    assert all(r["status"] == "applied" for r in body["results"])
    cfg = client.get("/api/v2/config").json()
    assert cfg["renderers"]["slimproto"]["server"] == "lms.local:9000"


def test_invalid_section_applies_nothing_and_names_the_section(client) -> None:
    renderers = _renderers(client)
    renderers["slimproto"]["server"] = "lms.local:9000"
    bad_ir = {"mode": "carrier-pigeon"}
    res = client.post(
        "/api/v2/apply",
        json={"sections": [{"section": "renderers", "payload": renderers}, {"section": "ir", "payload": bad_ir}]},
    )
    assert res.status_code == 422
    detail = res.json()["detail"]
    assert detail[0]["loc"][:2] == ["body", "ir"]
    assert _renderers(client)["slimproto"]["server"] == "", "the valid section must not be applied either"


def test_duplicate_section_is_rejected(client) -> None:
    ir = client.get("/api/v2/config").json()["ir"]
    res = client.post("/api/v2/apply", json={"sections": [{"section": "ir", "payload": ir}, {"section": "ir", "payload": ir}]})
    assert res.status_code == 422


def test_failure_stops_the_run_and_marks_the_rest_skipped(client, tmp_path, monkeypatch) -> None:
    # A node role the profile forbids fails in the sync handler (400); network comes later and is skipped.
    client.put("/api/config/system", json={"install_profile": "aes67_bridge"})
    cfg = client.get("/api/v2/config").json()
    res = client.post(
        "/api/v2/apply",
        json={
            "sections": [
                {"section": "network", "payload": cfg["network"]},
                {"section": "sync", "payload": {"node_role": "master"}},
            ]
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is False
    by = {r["section"]: r for r in body["results"]}
    assert by["sync"]["status"] == "failed" and "aes67_bridge" in by["sync"]["error"]
    assert by["network"]["status"] == "skipped"
    assert client.get("/api/v2/config").json()["system"]["node_role"] == "standalone"


def test_partial_system_payload_only_changes_the_given_fields(client) -> None:
    before = client.get("/api/v2/config").json()["system"]
    res = client.post("/api/v2/apply", json={"sections": [{"section": "system", "payload": {"logging_enabled": True}}]})
    assert res.status_code == 200 and res.json()["ok"] is True
    after = client.get("/api/v2/config").json()["system"]
    assert after["logging_enabled"] is True
    assert {k: v for k, v in after.items() if k != "logging_enabled"} == {k: v for k, v in before.items() if k != "logging_enabled"}


def test_partial_volume_payload_keeps_other_fields(client) -> None:
    before = client.get("/api/v2/config").json()["outputs"][0]["volume"]
    res = client.post("/api/v2/apply", json={"sections": [{"section": "volume", "payload": {"power_on_volume": 17}}]})
    assert res.status_code == 200, res.text
    assert res.json()["results"][0]["status"] == "applied"
    after = client.get("/api/v2/config").json()["outputs"][0]["volume"]
    assert after["power_on_volume"] == 17
    assert after["mode"] == before["mode"] and after["max_volume"] == before["max_volume"]
