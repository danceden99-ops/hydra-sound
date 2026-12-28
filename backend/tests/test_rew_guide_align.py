"""REW Sweeps: the list of sweeps with its mutes, the repeat check, the rear timing, and delays from REW's
Alignment Tool."""

from __future__ import annotations

import asyncio
import json
import math
from types import SimpleNamespace

import numpy as np
import pytest
from app.audio import rew_align, rew_guide, rew_link, sweep_compare
from app.audio.dba_optimizer import Impulse, decode_impulse
from app.audio.rew_link import alignment, check_sweep, rear_summary, suggest
from app.config import ConfigStore, HydraConfig
from app.main import app
from app.network import dba_discovery
from app.renderers.rear_receiver import RearReceiver
from fastapi.testclient import TestClient
from rew_mock import Rew, impulse, sweep

XO = {"enabled": True, "kind": "LinkwitzRiley", "order": 4}
CONFIG = {
    "multichannel": {"enabled": True, "device_id": "hw:9,0", "device_channels": 14, "matrix": {"input_a": ["bus1", "bus2", "bus3", "bus4"], "input_b": []}},
    "outputs": [
        {"id": "bus1", "name": "Woofers", "channel_offset": 0, "crossover_role": "woofer", "xo_lowpass": {**XO, "freq": 400}},
        {"id": "bus2", "name": "Tweeters", "channel_offset": 8, "crossover_role": "tweeter", "xo_highpass": {**XO, "freq": 1475}},
        {"id": "bus3", "name": "SVS", "channel_offset": 2, "crossover_role": "subwoofer", "xo_lowpass": {**XO, "freq": 120}},
        {"id": "bus4", "name": "HSU", "channel_offset": 10, "crossover_role": "subwoofer", "mono": True, "xo_lowpass": {**XO, "freq": 65}},
    ],
    "profiles": {"enabled": True, "profiles": [{"id": "music", "name": "Music"}, {"id": "home_theater", "name": "Home Theater", "captured": True, "buses": {f"bus{n}": {} for n in range(1, 5)}, "dba_rear": {"rear_delay_ms": 20.0}}]},
}


def config(**dba) -> HydraConfig:
    cfg = HydraConfig.model_validate(json.loads(json.dumps(CONFIG)))
    cfg.system.node_role = "master"
    cfg.dba.enabled = cfg.dba.rear_output_enabled = True
    cfg.dba.rear_delay_ms = 15.0
    for k, v in dba.items():
        setattr(cfg.dba, k, v)
    return cfg


@pytest.fixture
def rew():
    r = Rew()
    yield r
    r.close()


@pytest.fixture
def state(tmp_path, rew):
    (tmp_path / "config.json").write_text(config().storage_json())
    played = []
    s = SimpleNamespace(config_store=ConfigStore(tmp_path / "config.json"), orchestrator=SimpleNamespace(locked_by=""), played=played)

    async def live(_why):
        played.append([b.name for b in s.config_store.get().outputs if b.muted])

    s.profile_switcher = SimpleNamespace(apply_live_fields=live)
    link = rew_link.get(s)
    link.configure(enabled=True, url=rew.url)
    asyncio.run(link.poll())
    return s


def muted(state) -> tuple[list[str], bool]:
    cfg = state.config_store.get()
    return [b.name for b in cfg.outputs if b.muted], cfg.dba.rear_muted


def made(state, rew, title: str, **k) -> dict:
    rew.rows.append(sweep(title, date=f"2026-Dec-28 10:{len(rew.rows):02d}:00", **k))
    asyncio.run(state.rew_link.poll())
    return state.rew_link.sweeps.get(rew.rows[-1]["uuid"], {})


# ------------------------------------------------------------------ the list of sweeps


def test_a_list_labels_mutes_and_puts_everything_back(state, rew) -> None:
    guide = state.rew_link.guide
    assert [s["id"] for s in rew_guide.sets(state.config_store.get())] == ["mains", "dba", "room"]
    asyncio.run(guide.start("mains"))
    assert muted(state) == (["SVS", "HSU"], True) and state.rew_link.next["speaker"] == "left_main"
    assert made(state, rew, "a")["speaker"] == "left_main" and state.rew_link.next["speaker"] == "right_main"
    n = len(state.played)
    made(state, rew, "b")
    assert muted(state) == (["Woofers", "HSU"], True)  # the SVS left alone; the tweeter plays REW's chirp
    e = made(state, rew, "c")
    assert e["speaker"] == "sub:bus3:left" and e["dba"] is False and len(state.played) == n + 1
    assert made(state, rew, "d")["speaker"] == "sub:bus3:right"
    assert muted(state) == ([], False) and guide.data is None and "All sweeps" in guide.note
    assert not guide.path.exists() and rew.writes == []


def test_what_the_user_muted_stays_muted(state) -> None:
    cfg = state.config_store.get()
    cfg.outputs[3].muted = cfg.dba.rear_muted = True
    guide = state.rew_link.guide
    asyncio.run(guide.start("mains"))
    assert muted(state) == (["SVS", "HSU"], True)
    asyncio.run(guide.stop())
    assert muted(state) == (["HSU"], True) and state.rew_link.next["speaker"] == ""


def test_again_skip_and_a_useless_sweep(state, rew) -> None:
    guide = state.rew_link.guide
    asyncio.run(guide.start("dba"))
    assert muted(state) == ([], True)
    made(state, rew, "no reference", timingReference="None")
    assert guide.data["i"] == 0 and "cannot be used" in guide.note and state.rew_link.next["speaker"] == "left_subs"
    made(state, rew, "good")
    assert guide.data["i"] == 1 and guide.note == ""
    asyncio.run(guide.again())
    assert state.rew_link.next["speaker"] == "left_subs"
    asyncio.run(guide.skip())
    asyncio.run(guide.skip())
    assert state.rew_link.next["speaker"] == "rear" and muted(state) == (["Woofers", "SVS", "HSU"], False)
    asyncio.run(guide.stop())
    assert muted(state) == ([], False)
    with pytest.raises(ValueError):
        asyncio.run(guide.skip())


def test_a_power_cut_gives_the_outputs_back(state) -> None:
    asyncio.run(state.rew_link.guide.start("mains"))
    again = ConfigStore(state.config_store.path)
    assert [b.name for b in again.get().outputs if b.muted] == ["SVS", "HSU"]
    rew_guide.recover(again)
    cfg = ConfigStore(state.config_store.path).get()
    assert not any(b.muted for b in cfg.outputs) and not cfg.dba.rear_muted and not state.rew_link.guide.path.exists()


def test_a_profile_switch_and_an_idle_hour_end_the_list(state) -> None:
    guide = state.rew_link.guide
    asyncio.run(guide.start("mains"))
    rew_guide.let_go(state)
    assert muted(state) == ([], False) and "profile" in guide.note
    asyncio.run(guide.start("mains"))
    guide.data["used"] -= rew_guide.IDLE_S + 1
    asyncio.run(guide.tick())
    assert guide.data is None and muted(state) == ([], False)


def test_not_during_subwoofer_tuning_and_muting_by_hand(state) -> None:
    guide = state.rew_link.guide
    asyncio.run(guide.start("mains", mute=False))
    assert muted(state) == ([], False) and guide.view()["active"]["steps"][0]["silent"] == ["SVS", "HSU", "Rear sub"]
    asyncio.run(guide.stop())
    state.orchestrator.locked_by = "Subwoofer Tuning is open."
    with pytest.raises(ValueError, match="Subwoofer Tuning"):
        asyncio.run(guide.start("mains"))


# ------------------------------------------------------------------ the checks after a sweep


def texts(row, before=(), speaker="rear") -> str:
    return " | ".join(f"{n['level']}: {n['text']}" for n in check_sweep({"timing": "Acoustic reference", **row}, speaker, suggest("", HydraConfig()), {}, list(before)))


def test_another_mic_file_and_a_clock_jump() -> None:
    old = [{"cal_file": "2832.txt", "ppm": p} for p in (17.8, 17.6, 17.7)]
    assert texts({"cal_file": "2832.TXT", "ppm": 17.5}, old) == ""
    assert "warn: Made with the microphone file 1111.txt" in texts({"cal_file": "1111.txt", "ppm": 17.5}, old)
    assert "take it again" in texts({"cal_file": "2832.txt", "ppm": 42.0}, old)
    assert texts({"cal_file": "2832.txt", "ppm": 42.0}, old[:1]) == ""  # one sweep is no rule


def test_repeats_are_compared_by_themselves(state, rew) -> None:
    link = state.rew_link

    def one(title, **k):
        link.set_next("left_main", "seat")
        return made(state, rew, title, **k)

    one("t1", **impulse())
    assert one("t2", **impulse())["repeat"]["good"]
    e = one("t3", **impulse(ms=0.44))
    assert not e["repeat"]["good"] and e["repeat"]["ms"] == pytest.approx(0.44, abs=0.01)
    failed = one("t4", **impulse(seed=9))
    assert not failed["repeat"]["same"]
    rows = {s["title"]: s for s in link.view()["sweeps"]}
    assert any(n["level"] == "good" and "Repeats" in n["text"] for n in rows["t2"]["notes"])
    assert any("0.44 ms later" in n["text"] for n in rows["t3"]["notes"]) and any("Nothing like" in n["text"] for n in rows["t4"]["notes"])
    # Another place, or other delays in Hydra: not a repeat.
    link.set_next("left_main", "left")
    assert "repeat" not in made(state, rew, "t5", **impulse())
    state.config_store.get().outputs[0].delay_ms = 2.0
    assert "repeat" not in one("t6", **impulse())


def test_the_rear_boxs_timing_goes_with_the_sweep(state, rew, monkeypatch) -> None:
    asked = []

    async def push(ip, port, method, path, *_a, **_k):
        asked.append((method, path))
        return {"ok": True, "seconds": [[25.0, None, 0], *[[25.0 - t, 0.7 if t < 3 else 0.05, 0] for t in range(1, 25)]]}

    monkeypatch.setattr(dba_discovery, "push_slave_command", push)
    state.config_store.get().dba.paired_slave_ip = "10.0.0.9"
    state.rew_link.set_next("rear", "seat")
    e = made(state, rew, "rear")
    assert asked == [("GET", "/api/dba/rear-timing?seconds=27")]
    assert e["rear_timing"] == {"worst_ms": 0.7, "last_ms": 0.05, "breaks": 0, "started_s": 1.0, "seconds": 24}
    note = next(n for n in state.rew_link.view()["sweeps"][0]["notes"] if "rear sub" in n["text"])
    assert note["level"] == "warn" and "0.7 ms off" in note["text"]


def test_rear_summary() -> None:
    steady = [[t, 0.02, 0] for t in range(60)]
    assert rear_summary(steady, 30) == {"worst_ms": 0.02, "last_ms": 0.02, "breaks": 0, "started_s": None, "seconds": 31}
    assert rear_summary([[50, None, 0], *([t, 0.9, 1] for t in range(40, 50)), [20, None, 0], *([t, 0.1, 0] for t in range(20))], 60)["worst_ms"] == 0.1  # only the last stream
    assert rear_summary([], 30) is None and rear_summary([[1, None, 0]], 30) is None


def test_the_rear_box_remembers_its_timing() -> None:
    rx = RearReceiver(HydraConfig(), None, lambda _e: None, dict)
    rx._handle({"ev": "level", "peak": 1, "off_ms": 5.0})  # nothing plays
    rx._handle({"ev": "start"})
    rx._handle({"ev": "level", "peak": 1, "off_ms": -0.7, "breaks": 1})
    rows = rx.timing_history(10)["seconds"]
    assert [r[1:] for r in rows] == [[None, 0], [-0.7, 1]]
    with TestClient(app) as client:
        assert client.get("/api/dba/rear-timing").json() == {"ok": False}


# ------------------------------------------------------------------ REW's Alignment Tool


def test_reading_the_notes() -> None:
    text = "Alignment tool sum\nPhase alignment at 0 Hz\nA = L Main 92\nB = L Sub 96\nB was delayed by -4.5000 ms (-1.544 m, -(5 ft 0.8 in))"
    assert alignment(text) == {"a": "L Main 92", "b": "L Sub 96", "delay_ms": -4.5, "inverted": False}
    assert alignment("Alignment Sum\nImpulse alignment at 24.3 Hz\nA = One\nB = Two\nB polarity was inverted") == {"a": "One", "b": "Two", "delay_ms": 0.0, "inverted": True}
    assert alignment("Alignment tool sum\nA = x\nB = y\nB was delayed by 1,015.5 ms")["delay_ms"] == 1015.5
    assert alignment("acoustical reference\nDelay -0.4250 ms") is None and alignment("") is None


@pytest.mark.parametrize(("ms", "gain"), [(0.35, 1.0), (-1.23, -1.0), (3.41, 0.5), (-15.77, 1.0), (0.0, 1.0)])
def test_the_sum_proves_delay_sign_and_polarity(ms, gain) -> None:
    ir = lambda **k: decode_impulse({"data": (r := impulse(**k))["_ir"], "sampleRate": r["_fs"], "startTime": r["_t0"]})
    a, b = ir(seed=1), ir(seed=2)
    r = sweep_compare.aligned(a, b, ir(parts=[(0, 1, 1, 0), (ms, gain, 2, 0)]), 20, 1500)
    assert r["proven"] and r["delay_ms"] == pytest.approx(ms, abs=0.005) and r["inverted"] == (gain < 0) and r["gain_db"] == pytest.approx(20 * math.log10(abs(gain)), abs=0.05)
    assert not sweep_compare.aligned(a, ir(seed=3), ir(parts=[(0, 1, 1, 0), (ms, gain, 2, 0)]), 20, 1500)["close"]
    with pytest.raises(ValueError):
        sweep_compare.aligned(a, b, a, 100, 120)


def aligned_sum(state, rew, ms: float, inverted=False, notes_ms: float | None = None, a="W", b="T") -> str:
    said = ms if notes_ms is None else notes_ms
    notes = f"Alignment tool sum\nA = {a}\nB = {b}" + (f"\nB was delayed by {said:.4f} ms (0 m, 0 in)" if said else "") + ("\nB polarity was inverted" if inverted else "")
    row = sweep("Aligned sum", notes=notes, date="2026-Dec-28 11:00:00", **impulse(parts=[(0, 1, 1, 0), (ms, -1 if inverted else 1, 2, 0)]))
    del row["timingReference"], row["signalToNoisedB"]
    rew.rows.append(row)
    asyncio.run(state.rew_link.poll())
    return row["uuid"]


def pair(state, rew) -> None:
    made(state, rew, "W", endFreq=3000.0, **impulse(seed=1))
    made(state, rew, "T", endFreq=3000.0, **impulse(seed=2))


def go(state, uuid, ids=(), side="both", profiles=True, apply=False, **k):
    return asyncio.run((rew_align.apply if apply else rew_align.look)(state, uuid, list(ids), side, profiles, **k))


def delays(state) -> list[float]:
    return [b.delay_ms for b in state.config_store.get().outputs]


def test_a_tweeter_delay_is_taken_over_in_both_profiles_and_undone(state, rew) -> None:
    pair(state, rew)
    uuid = aligned_sum(state, rew, 0.35, inverted=True)
    v = go(state, uuid)
    assert v["ids"] == ["bus2"] and v["known"] and not v["problem"]  # "T" is the tweeter sweep of the alignment guide
    assert v["lines"] == ["Tweeters, delay: 0 to 0.35 ms", "Tweeters, polarity inverted: on", "The same in the profile Home Theater"]
    assert delays(state) == [0, 0, 0, 0]  # looking changes nothing
    go(state, uuid, apply=True)
    cfg = state.config_store.get()
    assert delays(state) == [0, 0.35, 0, 0] and cfg.outputs[1].polarity_inverted and cfg.dba.rear_delay_ms == 15.0
    assert cfg.profiles.get("home_theater").buses["bus2"].delay_ms == 0.35 and len(state.played) == 1
    with pytest.raises(rew_align.Refused, match="already applied"):
        go(state, uuid, apply=True)
    asyncio.run(rew_align.undo(state))
    cfg = state.config_store.get()
    assert delays(state) == [0, 0, 0, 0] and not cfg.outputs[1].polarity_inverted and cfg.profiles.get("home_theater").buses["bus2"].delay_ms == 0
    with pytest.raises(rew_align.Refused, match="nothing to undo"):
        asyncio.run(rew_align.undo(state))
    assert rew.writes == []


def test_a_speaker_that_must_play_earlier_makes_all_others_later(state, rew) -> None:
    pair(state, rew)
    go(state, aligned_sum(state, rew, -1.2), apply=True)
    cfg = state.config_store.get()
    assert delays(state) == [1.2, 0, 1.2, 1.2] and cfg.dba.rear_delay_ms == 16.2
    other = cfg.profiles.get("home_theater")
    assert [other.buses[f"bus{n}"].delay_ms for n in range(1, 5)] == [1.2, 0, 1.2, 1.2] and other.dba_rear.rear_delay_ms == 21.2


def test_one_side_of_the_subs(state, rew) -> None:
    pair(state, rew)
    uuid = aligned_sum(state, rew, 2.5)
    assert "Speaker EQ" in go(state, uuid, ["bus3"], "right")["problem"]
    state.config_store.get().outputs[2].speaker_eq.enabled = True
    v = go(state, uuid, ["bus3"], "right")
    assert v["lines"] == ["SVS, right delay: 0 to 2.5 ms"] and any("Subwoofer Tuning" in r for r in v["remarks"])
    _new, lines, _ = rew_align.plan(state.config_store.get(), ["bus3"], "left", -1.0, False)
    assert lines == ["SVS, right delay: 0 to 1 ms", "Woofers, delay: 0 to 1 ms", "Tweeters, delay: 0 to 1 ms", "HSU, delay: 0 to 1 ms"] or set(lines) >= {"SVS, right delay: 0 to 1 ms", "Woofers, delay: 0 to 1 ms", "Rear sub, delay: 15 to 16 ms"}


def test_it_refuses_what_it_cannot_prove(state, rew) -> None:
    pair(state, rew)
    with pytest.raises(rew_align.Refused, match="its sum was made with"):
        go(state, aligned_sum(state, rew, -4.5, notes_ms=4.0))  # seen in REW 5.40 beta 135
    # Only the sign differs: the sum decides.
    assert go(state, aligned_sum(state, rew, 0.8, notes_ms=-0.8))["found"]["delay_ms"] == pytest.approx(0.8, abs=0.01)
    uuid = aligned_sum(state, rew, 0.5)
    rew.rows[1].update(impulse(seed=5))
    with pytest.raises(rew_align.Refused, match="does not trust"):
        go(state, uuid)
    with pytest.raises(rew_align.Refused, match="not open in REW"):
        go(state, aligned_sum(state, rew, 0.5, b="Gone"))
    with pytest.raises(rew_align.Refused, match="same measurement"):
        go(state, aligned_sum(state, rew, 0.5, b="W"))


def test_it_refuses_when_the_delays_were_changed_after_the_sweeps(state, rew) -> None:
    pair(state, rew)
    uuid = aligned_sum(state, rew, 0.5)
    state.config_store.get().outputs[0].delay_ms = 3.0
    assert "Woofers was changed after these sweeps" in go(state, uuid)["problem"]
    state.config_store.get().outputs[0].delay_ms = 0.0
    for e in state.rew_link.sweeps.values():
        e.pop("outs", None)  # made while Hydra did not look
    with pytest.raises(rew_align.Refused, match="did not see"):
        go(state, uuid, apply=True)
    go(state, uuid, apply=True, sure=True)
    state.config_store.get().outputs[0].delay_ms = 3.0
    with pytest.raises(rew_align.Refused, match="changed since"):
        asyncio.run(rew_align.undo(state))


def test_plan_limits() -> None:
    cfg = config()
    for ids, side, flip, words in (([], "both", False, "Say which"), (["bus1", "bus2", "bus3", "bus4"], "both", False, "every output"), (["bus3"], "left", True, "polarity"), (["nope"], "both", False, "Say which")):
        with pytest.raises(rew_align.Refused, match=words):
            rew_align.plan(cfg, ids, side, 1.0, flip)
    assert any("whole cycle" in r for r in rew_align.plan(cfg, ["bus2"], "both", 2.6, False)[2])
    cfg.profiles.get("home_theater").buses["bus2"].delay_ms = 7.0
    new, _, remarks = rew_align.plan(cfg, ["bus2"], "both", 1.0, False)
    assert new.profiles.get("home_theater").buses["bus2"].delay_ms == 7.0 and any("its own delays" in r for r in remarks)
    cfg.multichannel.enabled = False
    with pytest.raises(rew_align.Refused, match="one output"):
        rew_align.plan(cfg, ["bus1"], "both", 1.0, False)


def test_repeat_needs_common_ground() -> None:
    ir = Impulse(np.eye(1, 4096)[0], 3000.0, 0.0)
    with pytest.raises(ValueError):
        sweep_compare.repeat(ir, ir, 100, 120)


def test_api(tmp_path, monkeypatch, rew) -> None:
    (tmp_path / "config.json").write_text(config().storage_json())
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app) as c:
        link = "/api/rew/link"
        assert c.post(f"{link}/guide/start", json={"set": "mains"}).status_code == 409  # Follow REW is off
        c.put(link, json={"enabled": True, "url": rew.url})
        v = c.post(f"{link}/guide/start", json={"set": "mains"}).json()
        assert v["guide"]["active"]["muted"] == ["SVS", "HSU", "Rear sub"] and v["next"]["speaker"] == "left_main"
        assert c.post(f"{link}/guide/skip").json()["next"]["speaker"] == "right_main"
        assert c.post(f"{link}/guide/stop").json()["guide"]["active"] is None
        assert not any(b["muted"] for b in c.get("/api/v2/config").json()["outputs"])
        assert c.post(f"{link}/guide/bad").status_code == 422 and c.get(f"{link}/compare?earlier=x&later=y").status_code == 404
        assert c.post(f"{link}/align", json={"uuid": "x"}).status_code == 409 and c.post(f"{link}/align/undo").status_code == 409
