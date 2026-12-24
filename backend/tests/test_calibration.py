"""Phase 4: temporary-settings ledger, calibration plan and rear-delay budget."""

from __future__ import annotations

import pytest
from app import calibration as cal
from app.api import calibration as cal_api
from app.config import HydraConfig
from app.main import app
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app, follow_redirects=False) as c:
        yield c
    app.state.calibration_store = None


def _cfg(client) -> dict:
    return client.get("/api/v2/config").json()


def _cal(client) -> dict:
    res = client.get("/api/v2/calibration")
    assert res.status_code == 200, res.text
    return res.json()


def _dba(client, **values) -> None:
    assert client.post("/api/dba/nudge", json=values).status_code == 200


def _master(client) -> None:
    res = client.put("/api/dba/config", json={"node_role": "master"})
    assert res.status_code == 200, res.text


# ------------------------------------------------------------------ ledger: DBA values


def test_temporary_rear_values_are_recorded_and_restored(client) -> None:
    _dba(client, rear_delay_ms=14.49, absorption_trim_db=-3.0, polarity_inverted=True)
    for key, value in (("dba.rear_delay_ms", 0), ("dba.absorption_trim_db", 0), ("dba.polarity_inverted", False)):
        res = client.post("/api/v2/calibration/temp", json={"key": key, "value": value, "step": "dba/measure"})
        assert res.status_code == 200 and res.json()["ok"], res.text
    d = _cfg(client)["dba"]
    assert (d["rear_delay_ms"], d["absorption_trim_db"], d["polarity_inverted"]) == (0.0, 0.0, False)
    ledger = {e["key"]: e for e in _cal(client)["ledger"]}
    assert ledger["dba.polarity_inverted"]["normal_text"] == "inverted"
    assert ledger["dba.rear_delay_ms"]["normal_text"] == "14.49 ms"
    assert ledger["dba.rear_delay_ms"]["step"] == "dba/measure"

    res = client.post("/api/v2/calibration/restore", json={})
    assert res.json()["ok"] is True
    assert {r["status"] for r in res.json()["results"]} == {"restored"}
    d = _cfg(client)["dba"]
    assert (d["rear_delay_ms"], d["absorption_trim_db"], d["polarity_inverted"]) == (14.49, -3.0, True)
    assert _cal(client)["ledger"] == []


def test_the_first_normal_value_is_kept(client) -> None:
    _dba(client, absorption_trim_db=-3.0)
    client.post("/api/v2/calibration/temp", json={"key": "dba.absorption_trim_db", "value": 0})
    client.post("/api/v2/calibration/temp", json={"key": "dba.absorption_trim_db", "value": 2})
    assert _cfg(client)["dba"]["absorption_trim_db"] == 2.0
    client.post("/api/v2/calibration/restore", json={"keys": ["dba.absorption_trim_db"]})
    assert _cfg(client)["dba"]["absorption_trim_db"] == -3.0


def test_rear_delay_restore_follows_the_fir_compensation() -> None:
    """Room EQ on/off moves rear_delay_ms by the FIR latency; a restore must land right either way."""
    cfg = HydraConfig()
    cfg.dba.front_extra_latency_ms = 100.0
    cfg.dba.rear_delay_ms = 114.49
    normal = cal.normal_for(cfg, "dba.rear_delay_ms")
    assert normal == {"alignment_ms": 14.49, "rear_delay_ms": 114.49}
    cfg.dba.front_extra_latency_ms = 0.0  # Room EQ bypassed after the delay was set to 0
    assert cal.restore_value(cfg, "dba.rear_delay_ms", normal) == 14.49
    cfg.dba.front_extra_latency_ms = 100.0  # FIR back on before the delay is restored
    assert cal.restore_value(cfg, "dba.rear_delay_ms", normal) == 114.49


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("dba.rear_delay_ms", 601),
        ("dba.absorption_trim_db", "loud"),
        ("dba.polarity_inverted", "yes"),
        ("volume.current_volume", 101),
        ("eq.bypass", False),
        ("system.node_role", "slave_dba"),
    ],
)
def test_bad_temporary_values_are_refused(client, key, value) -> None:
    res = client.post("/api/v2/calibration/temp", json={"key": key, "value": value})
    assert res.status_code == 422
    assert _cal(client)["ledger"] == []


# ------------------------------------------------------------------ ledger: Room EQ and volume


def _eq_on(client) -> None:
    preset = {"id": "room", "name": "Room", "bands": [{"type": "Peaking", "freq": 50, "gain": -4, "q": 4}]}
    res = client.put("/api/eq", json={"enabled": True, "active_preset_id": "room", "presets": [preset]})
    assert res.status_code == 200, res.text


def test_room_eq_bypass_is_restored_with_its_preset(client) -> None:
    _eq_on(client)
    res = client.post("/api/v2/calibration/temp", json={"key": "eq.bypass", "value": True, "step": "dba/prepare"})
    assert res.json()["changed"] is True
    bus = _cfg(client)["outputs"][0]
    assert bus["eq_enabled"] is False and bus["eq_preset_id"] == "room"
    assert _cal(client)["ledger"][0]["normal_text"] == "on"
    client.post("/api/v2/calibration/restore", json={})
    bus = _cfg(client)["outputs"][0]
    assert bus["eq_enabled"] is True and bus["eq_preset_id"] == "room"


def test_bypassing_room_eq_that_is_already_off_records_nothing(client) -> None:
    res = client.post("/api/v2/calibration/temp", json={"key": "eq.bypass", "value": True})
    assert res.json()["changed"] is False
    assert _cal(client)["ledger"] == []


def test_measurement_volume_is_restored(client) -> None:
    client.put("/api/config/volume", json={"mode": "software"})
    client.post("/api/volume/set", json={"volume": 30})
    client.post("/api/v2/calibration/temp", json={"key": "volume.current_volume", "value": 65})
    assert _cfg(client)["outputs"][0]["volume"]["current_volume"] == 65
    client.post("/api/v2/calibration/restore", json={})
    assert _cfg(client)["outputs"][0]["volume"]["current_volume"] == 30


# ------------------------------------------------------------------ manual steps, order, failures


def test_manual_steps_stay_until_the_user_confirms(client) -> None:
    res = client.post("/api/v2/calibration/manual", json={"key": "manual.right_main", "label": "Right main amp input disconnected", "step": "dba/measure"})
    assert res.json()["added"] is True
    assert client.post("/api/v2/calibration/manual", json={"key": "fronts", "label": "x"}).status_code == 422
    res = client.post("/api/v2/calibration/restore", json={})
    assert res.json()["results"] == [{"key": "manual.right_main", "status": "manual", "label": "Right main amp input disconnected"}]
    assert [e["key"] for e in _cal(client)["ledger"]] == ["manual.right_main"]
    client.post("/api/v2/calibration/manual/done", json={"keys": ["manual.right_main"]})
    assert _cal(client)["ledger"] == []


def test_a_failed_group_keeps_its_entries_and_the_others_are_restored(client, monkeypatch) -> None:
    _dba(client, absorption_trim_db=-3.0)
    client.put("/api/config/volume", json={"mode": "software"})
    client.post("/api/volume/set", json={"volume": 30})
    client.post("/api/v2/calibration/temp", json={"key": "dba.absorption_trim_db", "value": 0})
    client.post("/api/v2/calibration/temp", json={"key": "volume.current_volume", "value": 60})

    async def unreachable(*a, **k):
        return {"ok": True, "slave": {"ok": False, "error": "timed out"}}

    monkeypatch.setattr(cal_api.classic, "nudge_dba_params", unreachable)
    res = client.post("/api/v2/calibration/restore", json={}).json()
    assert res["ok"] is False
    by = {r["key"]: r for r in res["results"]}
    assert by["dba.absorption_trim_db"]["status"] == "failed" and "rear node" in by["dba.absorption_trim_db"]["error"]
    assert by["volume.current_volume"]["status"] == "restored"
    assert [e["key"] for e in _cal(client)["ledger"]] == ["dba.absorption_trim_db"]
    monkeypatch.undo()
    assert client.post("/api/v2/calibration/restore", json={}).json()["ok"] is True
    assert _cfg(client)["dba"]["absorption_trim_db"] == -3.0


def test_restore_order_is_rear_then_room_eq_then_volume(client, monkeypatch) -> None:
    seen: list[str] = []
    real = cal_api._apply_group

    async def spy(request, group, values):
        seen.append(group)
        await real(request, group, values)

    _eq_on(client)
    client.put("/api/config/volume", json={"mode": "software"})
    for key, value in (("volume.current_volume", 50), ("eq.bypass", True), ("dba.polarity_inverted", False)):
        client.post("/api/v2/calibration/temp", json={"key": key, "value": value})
    monkeypatch.setattr(cal_api, "_apply_group", spy)
    client.post("/api/v2/calibration/restore", json={})
    assert seen == ["dba", "eq", "volume"]


def test_commit_keeps_the_current_value(client) -> None:
    _dba(client, rear_delay_ms=14.49)
    client.post("/api/v2/calibration/temp", json={"key": "dba.rear_delay_ms", "value": 0})
    _dba(client, rear_delay_ms=16.2)  # e.g. the analyzer's value was accepted
    client.post("/api/v2/calibration/commit", json={"keys": ["dba.rear_delay_ms"]})
    assert _cal(client)["ledger"] == []
    assert _cfg(client)["dba"]["rear_delay_ms"] == 16.2


def test_ledger_survives_a_restart_and_is_in_the_status_feed(client, tmp_path) -> None:
    client.post("/api/v2/calibration/temp", json={"key": "dba.polarity_inverted", "value": False})
    again = cal.store_for(tmp_path / "config.json")
    assert [e["key"] for e in again.ledger()] == ["dba.polarity_inverted"]
    with client.websocket_connect("/ws/status") as ws:
        frame = ws.receive_json()
    assert [e["key"] for e in frame["calibration_ledger"]] == ["dba.polarity_inverted"]
    assert frame["calibration_ledger"][0]["normal_text"] == "inverted"


def test_corrupt_state_file_starts_empty(tmp_path) -> None:
    (tmp_path / cal.STATE_FILENAME).write_text("{not json")
    store = cal.store_for(tmp_path / "config.json")
    assert store.ledger() == [] and store.marks() == {}


# ------------------------------------------------------------------ plan


def _stages(client) -> dict:
    return {s["id"]: s for s in _cal(client)["plan"]["stages"]}


def test_standalone_skips_the_dba_stage(client) -> None:
    st = _stages(client)
    assert st["dba"]["status"] == "skipped"
    assert st["measure"]["status"] == "todo" and st["fir"]["status"] == "todo"
    assert _cal(client)["budget"] is None


def test_plan_on_a_master_tracks_order_and_staleness(client) -> None:
    _master(client)
    client.put("/api/dba/config", json={"dba": {**_cfg(client)["dba"], "enabled": True}})
    st = _stages(client)
    assert st["dba"]["status"] == "todo"
    checks = {c["id"]: c for c in st["dba"]["checks"]}
    assert checks["role"]["ok"] is True and checks["paired"]["ok"] is False
    assert _cal(client)["plan"]["current"] == "dba"

    assert client.post("/api/v2/calibration/mark", json={"event": "dba_calibrated"}).status_code == 200
    assert client.post("/api/v2/calibration/mark", json={"event": "fir_measured"}).status_code == 200
    st = _stages(client)
    assert st["dba"]["status"] == "done" and st["measure"]["status"] == "done"
    assert st["backup"]["status"] == "todo"

    _dba(client, rear_delay_ms=_cfg(client)["dba"]["rear_delay_ms"] + 0.5)  # re-nulled after measuring
    st = _stages(client)
    assert st["measure"]["status"] == "out_of_date" and "DBA changed" in st["measure"]["reason"]
    assert st["dba"]["reason"]  # changed since marked done


def test_marking_dba_done_needs_the_temporary_rear_values_resolved(client) -> None:
    _master(client)
    client.post("/api/v2/calibration/temp", json={"key": "dba.polarity_inverted", "value": False})
    assert client.post("/api/v2/calibration/mark", json={"event": "dba_calibrated"}).status_code == 409
    client.post("/api/v2/calibration/restore", json={})
    assert client.post("/api/v2/calibration/mark", json={"event": "dba_calibrated"}).status_code == 200
    assert client.post("/api/v2/calibration/mark", json={"event": "bogus"}).status_code == 422


def test_backup_stage_follows_server_backups(client) -> None:
    client.post("/api/v2/calibration/mark", json={"event": "fir_measured"})
    assert _stages(client)["backup"]["status"] == "todo"
    assert client.post("/api/system/backups/create").json().get("ok") is not False
    st = _stages(client)
    assert st["backup"]["status"] == "done"
    client.post("/api/v2/calibration/temp", json={"key": "dba.polarity_inverted", "value": False})
    checks = {c["id"]: c for c in _stages(client)["backup"]["checks"]}
    assert checks["restored"]["ok"] is False


def test_analyzer_overwrite_flag(client) -> None:
    _master(client)
    assert _cal(client)["live_nulled_since_analysis"] is False
    client.post("/api/v2/calibration/mark", json={"event": "dba_analysis_applied"})
    assert _cal(client)["live_nulled_since_analysis"] is False
    _dba(client, absorption_trim_db=_cfg(client)["dba"]["absorption_trim_db"] - 1.0)
    assert _cal(client)["live_nulled_since_analysis"] is True


# ------------------------------------------------------------------ budget


def test_rear_delay_budget_adds_up() -> None:
    cfg = HydraConfig()
    cfg.dba.room_length_m = 6.0
    cfg.dba.front_extra_latency_ms = 85.0
    cfg.dba.aes67_link_offset_ms = 3.0
    cfg.dba.rear_dac_latency_ms = 0.5
    cfg.dba.rear_delay_ms = 99.5
    b = cal.rear_delay_budget(cfg)
    assert round(sum(t["ms"] for t in b["terms"]), 2) == b["baseline_ms"] == 98.99
    assert b["adjustment_ms"] == 0.51
    assert {t["id"]: t["source"] for t in b["terms"]} == {"transit": "configured", "front_fir": "automatic", "link_offset": "configured", "rear_dac": "configured"}
    cfg.dba.rear_delay_ms = 600.0
    assert any("limit" in w for w in cal.rear_delay_budget(cfg)["warnings"])


def test_rear_trim_that_can_clip_is_reported() -> None:
    cfg = HydraConfig()
    cfg.system.node_role = "master"
    cfg.volume.mode, cfg.volume.max_volume, cfg.dba.absorption_trim_db = "software", 70, 3.0
    assert not any("clip" in w for w in cal.rear_delay_budget(cfg)["warnings"])  # -10.9 dB + 3 dB
    cfg.volume.max_volume = 100
    assert any("clip" in w for w in cal.rear_delay_budget(cfg)["warnings"])


# ------------------------------------------------------------------ DBA wizard: accept analysis

REC = {
    "rear_delay_ms": 16.2,
    "absorption_trim_db": -2.5,
    "polarity_inverted": True,
    "lowpass_hz": 70.0,
    "lowpass_slope": 24,
    "subsonic_hpf_enabled": True,
    "subsonic_hpf_hz": 22.0,
    "peq_bands": [{"type": "Peaking", "freq": 41.0, "gain": -3.0, "q": 4.0}],
}


def test_accepting_an_analysis_applies_commits_and_marks(client) -> None:
    _master(client)
    before = _cfg(client)["dba"]
    for key, value in (("dba.rear_delay_ms", 0), ("dba.absorption_trim_db", 0), ("dba.polarity_inverted", False)):
        client.post("/api/v2/calibration/temp", json={"key": key, "value": value, "step": "dba/measure"})
    res = client.post("/api/v2/calibration/dba/accept-analysis", json=REC)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True and "No rear node" in body["warning"]
    d = _cfg(client)["dba"]
    assert (d["rear_delay_ms"], d["absorption_trim_db"], d["polarity_inverted"], d["lowpass_hz"]) == (16.2, -2.5, True, 70.0)
    assert d["enabled"] is True and d["peq_bands"][0]["freq"] == 41.0
    assert d["aes67_multicast_group"] == before["aes67_multicast_group"], "other DBA settings are kept"
    assert _cal(client)["ledger"] == [], "the measuring values are replaced, not restored later"
    assert "dba_analysis_applied" in _cal(client)["marks"]


def test_accepting_again_after_live_nulling_needs_confirmation(client) -> None:
    _master(client)
    assert client.post("/api/v2/calibration/dba/accept-analysis", json=REC).status_code == 200
    _dba(client, rear_delay_ms=16.6)  # live null
    assert _cal(client)["live_nulled_since_analysis"] is True
    res = client.post("/api/v2/calibration/dba/accept-analysis", json=REC)
    assert res.status_code == 409 and "live-nulled" in res.json()["detail"]
    assert _cfg(client)["dba"]["rear_delay_ms"] == 16.6
    res = client.post("/api/v2/calibration/dba/accept-analysis", json={**REC, "confirm_overwrite": True})
    assert res.status_code == 200 and _cfg(client)["dba"]["rear_delay_ms"] == 16.2


def test_only_a_master_accepts_an_analysis(client) -> None:
    assert client.post("/api/v2/calibration/dba/accept-analysis", json=REC).status_code == 409
    assert client.post("/api/v2/calibration/dba/accept-analysis", json={**REC, "lowpass_hz": 5}).status_code == 422


def test_marking_the_fir_measurement_is_refused_while_room_eq_is_on(client) -> None:
    _eq_on(client)
    res = client.post("/api/v2/calibration/mark", json={"event": "fir_measured"})
    assert res.status_code == 409 and "double EQ" in res.json()["detail"]
    client.post("/api/v2/calibration/temp", json={"key": "eq.bypass", "value": True, "step": "eq/measure"})
    assert client.post("/api/v2/calibration/mark", json={"event": "fir_measured"}).status_code == 200


def test_rear_node_checks_say_what_to_do() -> None:
    from app.calibration import _rear_node_checks

    waiting = _rear_node_checks({"online": True, "ptp_lock_state": "ACQUIRING", "aes67_status": "advertising"})
    assert [c["ok"] for c in waiting] == [True, False, False]
    assert "ACQUIRING" in waiting[1]["detail"] and "Play music" in waiting[2]["detail"]
    assert [c["ok"] for c in _rear_node_checks({})] == [False, None, None]
    ready = _rear_node_checks({"online": True, "ptp_lock_state": "SLAVE_LOCKED", "aes67_status": "connected"})
    assert all(c["ok"] and not c["detail"] for c in ready)
