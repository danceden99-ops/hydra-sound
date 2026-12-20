"""Phase 5: the settings index behind the v2 settings search and generated forms."""

from __future__ import annotations

from typing import Literal

import pytest
from app import settings_index as si
from app.config import HydraConfig, SlimprotoConfig
from app.main import app
from fastapi.testclient import TestClient
from pydantic import Field


def _index(**system) -> dict:
    cfg = HydraConfig()
    for k, v in system.items():
        setattr(cfg.system, k, v)
    return si.settings_index(cfg)


def _by_path(index: dict) -> dict:
    return {f["path"]: f for f in index["fields"]}


def test_every_entry_has_a_page_a_label_and_an_edit_kind() -> None:
    idx = _index()
    pages = {p["id"] for p in idx["pages"]}
    assert len(idx["fields"]) > 80
    for f in idx["fields"]:
        assert f["kind"] in {"bool", "int", "number", "string", "enum", "secret"}, f
        assert f["page"] in pages, f
        assert f["label"] and f["group"], f
        if f["kind"] == "enum":
            assert f["options"], f


def test_constraints_and_kinds_come_from_the_models() -> None:
    f = _by_path(_index())
    assert {k: f["renderers.slimproto.idle_close_seconds"][k] for k in ("kind", "min", "max")} == {"kind": "int", "min": 1, "max": 600}
    assert f["renderers.slimproto.dsd"]["options"] == ["off", "dop"]
    assert f["renderers.spotify.password"]["kind"] == "secret"
    assert f["home_assistant.token"]["kind"] == "secret"
    assert f["outputs.bus1.volume.max_volume"]["page"] == "configure/output"
    assert f["renderers.slimproto.server"]["label"] == "Slimproto server"


def test_internal_fields_are_left_out_and_own_ui_fields_are_not_generated() -> None:
    f = _by_path(_index())
    for internal in ("system.node_uuid", "system.install_profile", "system.ui_preference_chosen", "outputs.bus1.volume.current_volume", "renderers.spotify.device_name"):
        assert internal not in f
    assert f["network.wifi_password"]["form"] is False
    assert f["system.node_role"]["form"] is False and f["system.node_role"]["page"] == "configure/network"
    assert f["system.logging_enabled"]["page"] == "maintain/logs"
    assert f["system.volatile_journal"]["form"] is True  # no hand-written UI: generated
    assert f["renderers.usb_input.channels"]["form"] is True


def test_profiles_only_list_what_they_have() -> None:
    bridge = _by_path(_index(install_profile="aes67_bridge"))
    assert not any(p.startswith("renderers.spotify.") for p in bridge)
    assert "renderers.aes67.sdp" in bridge
    slave = _by_path(_index(install_profile="dba_slave", node_role="slave_dba"))
    assert not any(p.startswith("renderers.") for p in slave)
    assert not any(p.startswith("outputs.bus1.volume.") for p in slave)


def test_every_hand_written_label_names_a_real_field() -> None:
    paths = set(_by_path(_index()))
    assert [k for k in si.LABELS if k not in paths] == []


def test_a_new_model_field_appears_without_frontend_changes(monkeypatch) -> None:
    class SlimprotoWithNewOption(SlimprotoConfig):
        crossfade_seconds: int = Field(default=0, ge=0, le=12)
        resampler: Literal["fast", "best"] = "best"

    sections = tuple(
        si.Section(s.path, SlimprotoWithNewOption, s.page, s.group, s.feature) if s.path == "renderers.slimproto" else s
        for s in si.SECTIONS
    )
    monkeypatch.setattr(si, "SECTIONS", sections)
    f = _by_path(_index())
    new = f["renderers.slimproto.crossfade_seconds"]
    assert {k: new[k] for k in ("kind", "min", "max", "form", "page")} == {"kind": "int", "min": 0, "max": 12, "form": True, "page": "configure/sources"}
    assert f["renderers.slimproto.crossfade_seconds"]["label"] == "Crossfade seconds"
    assert f["renderers.slimproto.resampler"]["options"] == ["fast", "best"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app) as c:
        yield c


def test_endpoint(client) -> None:
    res = client.get("/api/v2/settings")
    assert res.status_code == 200
    body = res.json()
    assert {"fields", "pages"} <= set(body)
    assert any(p["id"] == "calibrate/dba" for p in body["pages"])
