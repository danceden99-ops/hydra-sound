"""The whole stress test and the USB test, with stand-ins for the 16i16, the follower and the network."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace

import pytest
from app.api import confidence as confidence_api  # before any stand-in is in place
from app.audio import equipment
from app.config import ConfigStore, HydraConfig
from app.system import confidence, dsp_job, fir_stress, ptp_test

PEER = SimpleNamespace(name="closet", ip="192.0.2.1", port=8000)
ALONE = SimpleNamespace(name="this", ip="", port=0)
CLEAN = {
    "grade": "pass", "usb": "pass", "cable": "pass", "hours": 1.0, "stopped": False, "cut": False, "totals": "checked 1.00 h", "usb_errors": 0,
    "usb_longest_ms": 0.0, "cable_errors": {"events": 0}, "details": [], "optical": True,
}  # fmt: skip
ONE = {**CLEAN, "grade": "warn", "usb": "warn", "usb_errors": 1, "usb_longest_ms": 0.05, "details": [{"kind": "wrong", "samples": 10, "ms": 0.05, "when": "2027-01-01 15:46:23", "side": "on the way out to the 16i16 (playing)"}]}
NO_LIGHT = {**{k: v for k, v in CLEAN.items() if k not in ("grade", "usb", "cable")}, "why": "optical", "hours": 0}


def says(data: dict, code: int, text: str) -> str:
    return f"print('2027-01-01 00:00:00  {text}')\nprint('DATA ' + json.dumps(json.loads({json.dumps(data)!r})))\nsys.exit({code})\n"


class Rig:
    def __init__(self, tmp_path, monkeypatch) -> None:
        self.folder, self.asked, self.events = tmp_path, [], []
        store = ConfigStore(tmp_path / "config.json")
        store.save(HydraConfig())

        async def volume(*_a, **_k):
            self.events.append("volume")

        orch = SimpleNamespace(renderers={}, stop_all=lambda: self.events.append("held"), start_enabled_renderers=lambda _c: self.events.append("back"))
        self.state = SimpleNamespace(config_store=store, orchestrator=orch, volume_controller=SimpleNamespace(apply=volume))
        self.runner = self.state.confidence_runner = confidence.ConfidenceRunner(self.state)
        self.card = {"ok": True, "card": 1, "reason": ""}
        self.net = {}
        self.dsp = {"grade": "pass", "summary": "20 checks passed.", "checks": []}
        self.refuse = ""

        async def ask(method, url, **_k):
            self.asked.append(f"{method} {url.rsplit('/', 1)[1]}")
            if self.refuse and url.endswith("/adat") and method == "GET":
                raise RuntimeError(self.refuse)
            return {}

        async def dsp(_state, _stop, _tell):
            return self.dsp

        def fir(seconds, stop, on_sample):
            st = fir_stress.FirStats(seconds=seconds)
            on_sample(st, {"cpu_pct": 30.0, "cpu_c": 45.0})
            stop.wait(seconds)
            st.add_sample({"cpu_pct": 30.0, "cpu_c": 45.0})
            return st

        def loop(stats, seconds, stop, _dscp=34, faults=None):
            stats.sent = stats.received = 200 if faults else 1000
            if faults:
                stats.received, stats.damaged, stats.late = 198, 1, 1
            else:
                stop.wait(seconds)
            for k, v in self.net.get("trial" if faults else "run", {}).items():
                setattr(stats, k, v)

        async def peer(_client, _base):
            return {"running": True, "port_state": "SLAVE", "grandmaster": "g", "offset_ns": 200, "hardware": True}

        monkeypatch.setattr(self.runner, "_ask", ask)
        monkeypatch.setattr(dsp_job, "run", dsp)
        monkeypatch.setattr(fir_stress, "run_fir_load", fir)
        monkeypatch.setattr(confidence, "run_loop", loop)
        monkeypatch.setattr(confidence, "adat_ready", lambda: self.card)
        monkeypatch.setattr(ptp_test, "reading", lambda _s: {"running": True, "grandmaster": "g", "hardware": True})
        monkeypatch.setattr(ptp_test, "ask", peer)
        monkeypatch.setattr(confidence, "SCRIPT", tmp_path / "script.py")
        self.script(says(CLEAN, 0, "RESULT: PASS."))

    def script(self, loop: str, inside: str = "") -> None:
        head = "import json, signal, sys, time\n"
        (self.folder / "script.py").write_text(head + f"if '--inside-only' in sys.argv:\n    open({str(self.folder / 'inside')!r}, 'w').close()\n" + "".join(f"    {t}\n" for t in (inside or loop).splitlines()) + loop)

    def go(self, test="stress", seconds=1, peer=PEER, stop_after=None) -> dict:
        async def run():
            self.runner.start(test, peer, seconds)
            if stop_after is not None:
                await asyncio.sleep(stop_after)
                began = time.monotonic()
                await self.runner.stop()
                self.stopped_in = time.monotonic() - began
                self.still = self.runner.running
            await self.runner._task

        asyncio.run(run())
        r = self.runner.info["result"]
        self.rows = {c["id"]: c for c in r.get("checks", [])}
        return r


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


def test_everything_passes_and_the_numbers_are_kept(rig) -> None:
    r = rig.go()
    assert r["grade"] == "pass" and r["ok"] and "all 6 parts passed" in r["summary"], r["summary"]
    assert rig.rows["aes67"]["numbers"]["sent"] == 1000 and rig.rows["ptp"]["numbers"]["p95_us"] == 0.2
    kept = json.loads(next((rig.folder / confidence.RUNS_FOLDER).glob("stress_*.json")).read_text())
    assert kept["checks"] == r["checks"]
    assert rig.events == ["held", "back", "volume"] and {"DELETE echo", "DELETE adat"} <= set(rig.asked)
    assert "round trip" in "\n".join(confidence.result_lines(rig.folder))


def test_one_short_usb_error_is_a_warning_that_says_what_it_was(rig) -> None:
    rig.script(says(ONE, 3, "RESULT: WARNING. 1 error"))
    r = rig.go()
    assert r["grade"] == "warn" and "Warning: USB to the 16i16: 1 error(s)" in r["summary"] and "5 of 6" in r["summary"]
    assert rig.rows["adat"]["grade"] == "pass" and "15:46:23: 10 wrong samples, 0.05 ms, on the way out" in rig.rows["usb"]["detail"]


def test_stop_ends_the_16i16_part_too(rig) -> None:
    rig.script("stop = []\nsignal.signal(signal.SIGTERM, lambda *_: stop.append(1))\nprint('x  ready', flush=True)\nwhile not stop:\n    time.sleep(0.05)\n" + says({**CLEAN, "stopped": True}, 0, "RESULT: PASS."))
    r = rig.go(seconds=3600, stop_after=1.5)
    assert rig.stopped_in < 5 and not rig.still
    assert r["grade"] == "stop" and r["summary"].startswith("Stopped by you after") and "of 1 hour" in r["summary"]
    assert rig.events[-2:] == ["back", "volume"]


def test_a_full_run_with_a_warning_does_not_say_stopped(rig) -> None:
    rig.net["run"] = {"late": 1, "max_ms": 50.0, "received": 20000, "sent": 20000}
    r = rig.go()
    assert r["grade"] == "warn" and "topped" not in r["summary"] and "later than 32 ms" in rig.rows["aes67"]["text"]


def test_without_optical_cables_usb_is_still_tested(rig) -> None:
    rig.script(says(NO_LIGHT, 2, "NOT TESTED: No readable signal on Optical In."), says({**CLEAN, "optical": False}, 0, "RESULT: PASS."))
    r = rig.go()
    assert rig.rows["adat"]["grade"] == "skip" and "optical cables" in rig.rows["adat"]["text"]
    assert rig.rows["usb"]["grade"] == "pass" and (rig.folder / "inside").exists()
    assert r["grade"] == "warn" and r["ok"] and "Not tested: ADAT optical link" in r["summary"]


def test_a_box_on_its_own(rig) -> None:
    r = rig.go(peer=ALONE)
    assert {i: c["grade"] for i, c in rig.rows.items()} == {"dsp": "pass", "fir": "pass", "aes67": "skip", "ptp": "skip", "usb": "pass", "adat": "skip"}
    assert r["grade"] == "warn" and rig.asked == []
    rig.card = {"ok": False, "card": None, "reason": "No Scarlett 16i16 (4th Gen) is connected to this unit."}
    rig.go(peer=ALONE)
    assert rig.rows["usb"]["grade"] == rig.rows["adat"]["grade"] == "skip"


def test_a_follower_that_cannot_do_adat(rig) -> None:
    rig.refuse = "Follower: No Scarlett 16i16 (4th Gen) is connected to this unit."
    rig.go()
    assert rig.rows["adat"]["grade"] == "skip" and "Follower" in rig.rows["adat"]["text"] and rig.rows["usb"]["grade"] == "pass"


def test_a_part_that_breaks_fails_alone_and_playback_waits_for_the_others(rig, monkeypatch) -> None:
    def broken(*_a):
        raise ImportError("cannot import name 'read_cpu_temp_c'")

    monkeypatch.setattr(fir_stress, "run_fir_load", broken)
    rig.script(f"time.sleep(1)\nopen({str(rig.folder / 'ended')!r}, 'w').close()\n" + says(CLEAN, 0, "RESULT: PASS."))
    back = rig.state.orchestrator.start_enabled_renderers
    rig.state.orchestrator.start_enabled_renderers = lambda c: (rig.events.append(f"ended {(rig.folder / 'ended').exists()}"), back(c))
    r = rig.go()
    assert r["grade"] == "fail" and not r["ok"] and rig.rows["fir"]["grade"] == "fail" and rig.rows["usb"]["grade"] == "pass"
    assert "ended True" in rig.events  # no noise on the 16i16 any more when the players come back


@pytest.mark.parametrize(("why", "text"), [("inside", "did not even return inside"), ("proof", "cannot be trusted")])
def test_no_usb_signal_is_a_failure(rig, why, text) -> None:
    rig.script(says({**NO_LIGHT, "why": why}, 2, f"NOT TESTED: {text}"))
    r = rig.go()
    assert r["grade"] == "fail" and rig.rows["usb"]["grade"] == "fail" and rig.rows["adat"]["grade"] == "skip"


def test_a_test_that_misses_the_planned_faults_is_not_trusted(rig) -> None:
    rig.net["trial"] = {"late": 0}
    rig.go()
    assert rig.rows["aes67"]["grade"] == "fail" and "a late packet" in rig.rows["aes67"]["text"]


def test_the_usb_test(rig) -> None:
    rig.script(says({}, 1, "wrong mode"), says({**ONE, "optical": False}, 3, "RESULT: WARNING. 1 error on USB or the Pi"))
    r = rig.go("usb", 300, ALONE)
    assert r["grade"] == "warn" and r["ok"] and "1 error on USB" in r["summary"] and rig.asked == []
    assert rig.events == ["held", "back", "volume"] and list((rig.folder / confidence.RUNS_FOLDER).glob("usb_*.json"))


def test_the_watchers_leave_the_16i16_alone(rig) -> None:
    from app.audio import interface_watch

    seen = []

    async def work(_url, _seconds):
        seen.append((equipment.test_running(rig.state), interface_watch.borrowed(rig.state)))

    async def run() -> None:
        rig.runner._usb = work
        rig.runner.start("usb", ALONE, 300)
        await rig.runner._task

    asyncio.run(run())
    assert seen == [(True, True)] and not equipment.test_running(rig.state)
    (rig.folder / confidence.LEADER_RESTORE).write_text("{}")  # after a power cut only the file is there
    assert equipment.test_running(rig.state) and interface_watch.borrowed(rig.state)


def test_settings_come_back_when_the_program_dies(rig, monkeypatch) -> None:
    put = []
    monkeypatch.setattr(confidence, "_restore_leader", lambda path: (put.append(path.name), path.unlink()))
    rig.script(f"open({str(rig.folder / confidence.LEADER_RESTORE)!r}, 'w').write('{{}}')\nsys.exit(9)\n")
    r = rig.go("usb", 300, ALONE)
    assert put == [confidence.LEADER_RESTORE] and r["grade"] == "fail"


def test_grades_of_the_network_loop() -> None:
    s = confidence.LoopStats(20000)
    now = 10**12
    for i in range(20000):
        s.sent += 1
        s.feed(confidence.packet(i, now), now + (400_000_000 if i < 1 else 1_000_000))
    assert s.grade()[0] == "warn" and s.late == 1
    s.late = 20
    assert s.grade()[0] == "fail"
    s.late, s.stall_ms, s.stalls = 0, 300.0, 1
    assert s.grade()[0] == "warn" and "held up" in s.grade()[1]


def test_a_held_up_sender_is_counted(monkeypatch) -> None:
    class Sock:
        n = 0

        def sendto(self, *_a):
            Sock.n += 1
            if Sock.n == 50:
                time.sleep(0.15)

        def recv(self, _n):
            time.sleep(0.01)
            raise TimeoutError

        def close(self): ...

    monkeypatch.setattr(confidence, "_sender", lambda _d=34: Sock())
    monkeypatch.setattr(confidence, "_join", lambda *_a: Sock())
    s = confidence.LoopStats(300)
    confidence.run_loop(s, 0.3, threading.Event())
    assert s.stalls >= 1 and s.stall_ms >= 140


def test_length_in_words() -> None:
    assert [confidence.length(s) for s in (1, 45, 60, 725, 3600, 28800)] == ["1 second", "45 seconds", "1 minute", "12 minutes", "1 hour", "8 hours"]


def test_api(tmp_path, monkeypatch) -> None:
    from app.main import app
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(confidence_api, "adat_ready", lambda: {"ok": False, "card": None, "reason": "No Scarlett 16i16 (4th Gen) is connected to this unit."})
    with TestClient(app) as client:
        assert client.get("/api/confidence").json()["usb_durations"] == [300, 3600, 28800]
        assert client.post("/api/confidence/start", json={"test": "usb", "seconds": 30}).status_code == 422
        res = client.post("/api/confidence/start", json={"test": "usb", "seconds": 300})
        assert res.status_code == 409 and "16i16" in res.json()["detail"]
