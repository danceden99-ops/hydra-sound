"""Leader -> Follower confidence tests (no sound card: the mixer and processes are faked)."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from app.config import ClusterFollowerRecord, ConfigStore, HydraConfig
from app.system import confidence
from app.system.confidence import Echo, LoopStats, packet


def test_loop_stats_counts_lost_damaged_duplicate_and_late_packets() -> None:
    stats = LoopStats(10)
    now = time.monotonic_ns()
    stats.sent = 6
    for seq in (0, 1, 3, 2, 3):  # 4 and 5 never come back
        stats.feed(packet(seq, now), now + 2_000_000)
    bad = bytearray(packet(5, now))
    bad[-1] ^= 1
    stats.feed(bytes(bad), now)
    assert (stats.received, stats.lost, stats.duplicates, stats.reordered, stats.damaged) == (4, 2, 1, 1, 1)
    assert stats.percentile(0.5) == pytest.approx(2.1)
    ok, summary = stats.verdict()
    assert not ok and "2 packets lost and 1 damaged" in summary


def test_packets_go_out_to_the_follower_and_back() -> None:
    echo = Echo()
    try:
        echo.start(10)
        stats = LoopStats(200)
        confidence.run_loop(stats, 0.2, confidence.threading.Event())
    except OSError as exc:
        pytest.skip(f"no multicast here: {exc}")
    finally:
        echo.stop()
    if not stats.received:
        pytest.skip("multicast does not loop back on this machine")
    assert stats.sent == 200 and stats.verdict()[0]


def _mixer(**over) -> dict:
    values = {"Clock Source Clock Source": "Internal", "Analogue 1 Playback Enum": "Mix A", "Analogue 2 Playback Enum": "PCM 2"}
    values.update({f"ADAT {i} Playback Enum": f"PCM {i}" for i in range(1, 5)})
    values.update(over)
    return {n: {"value": v, "items": []} for n, v in values.items()}


def test_follower_routing_passes_adat_through_and_silences_mixes() -> None:
    plan = confidence.echo_plan(_mixer())
    assert plan["Clock Source Clock Source"] == "ADAT"
    assert [plan[f"ADAT {i} Playback Enum"] for i in range(1, 5)] == ["ADAT 1", "ADAT 2", "ADAT 3", "ADAT 4"]
    assert plan["Analogue 1 Playback Enum"] == plan["Analogue 2 Playback Enum"] == "Off"
    with pytest.raises(RuntimeError):
        confidence.echo_plan({})


def test_monitor_groups_without_an_off_choice_get_a_silent_channel() -> None:
    """A real 16i16 lists PCM, inputs and mixes for its monitor groups, but no "Off"."""
    group, out = "Main Group Output 1 Source Playback Enum", "Analogue 1 Playback Enum"
    now = _mixer()
    now[out] = {"value": "Mix A", "items": ["Off", "PCM 1", "Mix A"]}
    now[group] = {"value": "Mix A", "items": ["PCM 1", "PCM 2", "Mix A"]}
    plan = confidence.echo_plan(now)
    assert plan[group] == "PCM 1" and plan[out] == "Off"
    script = confidence._adat_script()
    assert script.silenced(now)[group] == "PCM 1"
    for i in range(1, 15):
        now[f"PCM {i} Capture Enum"] = {"value": "Off", "items": []}
    leader = script.Settings.plan(now)
    assert leader[group] == "PCM 1" and leader[out] == "Off"
    # The Leader's test noise is on PCM 11-14 only, so PCM 1 is silent.
    sound_channels = range(script.ADAT.start + 1, script.ADAT.stop + 1)
    assert 1 not in sound_channels


def test_adat_needs_a_16i16(tmp_path) -> None:
    cards = tmp_path / "cards"
    cards.write_text(" 0 [AUDIO          ]: USB-Audio - SMSL USB AUDIO\n", encoding="utf-8")
    ready = confidence.adat_ready(cards)
    assert ready["ok"] is False and "No Scarlett 16i16" in ready["reason"]


def _state(tmp_path, events: list[str]):
    store = ConfigStore(tmp_path / "config.json")
    cfg = HydraConfig()
    cfg.cluster.role = "leader"
    store.save(cfg)

    async def apply_volume(*_a, **_k):
        events.append("volume")

    orch = SimpleNamespace(
        renderers={}, stop_all=lambda: events.append("stop"), start_enabled_renderers=lambda c: events.append("start")
    )
    return SimpleNamespace(config_store=store, orchestrator=orch, volume_controller=SimpleNamespace(apply=apply_volume))


FOLLOWER = ClusterFollowerRecord(uuid="f", name="Closet", ip="192.0.2.1", status="online")


def test_adat_test_stops_and_returns_playback_and_keeps_the_result(tmp_path, monkeypatch) -> None:
    events: list[str] = []
    state = _state(tmp_path, events)
    saved = state.config_store.get().model_dump()
    script = tmp_path / "fake.py"
    script.write_text("print('2026-01-01 00:00:00  Both ways found.')\nprint('2026-01-01 00:00:30  RESULT: PASS. fine')\n")
    monkeypatch.setattr(confidence, "SCRIPT", script)
    monkeypatch.setattr(confidence, "adat_ready", lambda: {"ok": True, "card": 1, "reason": ""})
    runner = confidence.ConfidenceRunner(state)

    async def ask(method, url, **_kwargs):
        events.append(f"{method} {url.rsplit('/', 1)[1]}")

    monkeypatch.setattr(runner, "_ask", ask)

    async def go():
        runner.start("adat", FOLLOWER, 30)
        await runner._task

    asyncio.run(go())
    assert events == ["GET adat", "GET ready", "stop", "POST adat", "DELETE adat", "start", "volume"]
    view = runner.view()
    assert view["result"]["ok"] is True and view["result"]["summary"] == "RESULT: PASS. fine"
    assert json.loads((tmp_path / confidence.RESULTS_FILE).read_text())[-1]["test"] == "adat"
    assert "RESULT: PASS. fine" in "\n".join(confidence.result_lines(tmp_path))
    assert state.config_store.get().model_dump() == saved


def test_nothing_is_interrupted_when_the_follower_cannot(tmp_path, monkeypatch) -> None:
    events: list[str] = []
    state = _state(tmp_path, events)
    monkeypatch.setattr(confidence, "adat_ready", lambda: {"ok": True, "card": 1, "reason": ""})
    runner = confidence.ConfidenceRunner(state)

    async def ask(method, url, **_kwargs):
        if method == "GET":
            raise RuntimeError("Follower: No Scarlett 16i16 (4th Gen) is connected to this unit.")

    monkeypatch.setattr(runner, "_ask", ask)

    async def go():
        runner.start("adat", FOLLOWER, 30)
        await runner._task

    asyncio.run(go())
    assert events == [] and "No Scarlett 16i16" in runner.view()["result"]["summary"]


def test_api_refuses_unless_leader_with_an_online_follower(tmp_path, monkeypatch) -> None:
    from app.main import app
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    body = {"test": "aes67", "follower_uuid": "nobody", "seconds": 30}
    with TestClient(app) as client:
        assert client.get("/api/confidence").json()["leader"] is False
        assert client.post("/api/confidence/start", json=body).status_code == 409
        app.state.config_store.get().cluster.role = "leader"
        assert "online" in client.post("/api/confidence/start", json=body).json()["detail"]


def test_a_power_cut_during_the_test_is_put_right_at_the_next_start(tmp_path, monkeypatch) -> None:
    events: list[str] = []
    state = _state(tmp_path, events)
    cfg = state.config_store.get()
    cfg.profiles.enabled, cfg.profiles.active_id = True, "music"

    async def activate(profile, why):
        events.append(f"profile {profile}")

    state.profile_switcher = SimpleNamespace(activate=activate)

    async def cut() -> None:  # held, then the power goes: release() never runs
        await confidence.AudioHold(state).hold()

    asyncio.run(cut())
    assert (tmp_path / confidence.HOLD_FILE).is_file()
    cfg.profiles.active_id = "default"  # what the box came back with
    (tmp_path / confidence.LEADER_RESTORE).write_text("{}")
    tries: list[int] = []

    def restore(path):  # the 16i16 is not there on the first try
        tries.append(1)
        if len(tries) == 1:
            raise SystemExit("no card")
        path.unlink()

    monkeypatch.setattr(confidence, "_restore_leader", restore)
    events.clear()
    asyncio.run(confidence.recover(state, pause=0))
    assert len(tries) == 2 and events == ["profile music"]
    assert not (tmp_path / confidence.HOLD_FILE).exists()
