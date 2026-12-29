"""The loop tests as the user runs them: what is offered, cable steps, muted outputs, stopping, and a crash."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import dsp_systems as systems
import loop_sim
import measure_sim as sim
import pytest
from app.api import confidence as api
from app.audio import camilladsp as cdsp
from app.audio import equipment
from app.audio import multichannel as mc
from app.config import ConfigStore
from app.renderers import usb_input
from app.system import confidence, dsp_job, loop_check, loop_tests, loop_unit
from fastapi import HTTPException
from test_loop_check import Bench, needs_sound


class Box:
    """Hydra with a simulated 16i16. The test process is replaced: ``plays`` notes what was on at that moment."""

    def __init__(self, tmp_path, monkeypatch, cfg) -> None:
        self.folder, self.cfg = tmp_path, cfg
        self.card = loop_sim.Card(monkeypatch, tmp_path)
        monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
        store = ConfigStore(tmp_path / "config.json")
        store.save(cfg)
        monkeypatch.setattr(cdsp, "_config_provider", store.get)
        monkeypatch.setattr(mc, "dba_tap_active", mc.dba_tap_wanted)
        monkeypatch.setattr(usb_input, "list_capture_devices", list)
        monkeypatch.setattr(loop_tests, "active_transmitter_status", dict)
        self.state = SimpleNamespace(
            config_store=store, measure_session=None, pipeline=SimpleNamespace(requires_dsp=lambda *_a: True), ptp_scan=[],
            orchestrator=SimpleNamespace(renderers={"usb_input": usb_input.USBInputRenderer()}, locked_by=""),
        )  # fmt: skip
        self.events: list = []
        box = self

        class Hold:
            def __init__(self, _state, _what="", lock="") -> None:
                assert lock

            async def hold(self) -> None:
                box.events.append("music off")

            async def release(self) -> None:
                assert box.card.now == box.before, "the music came back before the outputs"
                box.events.append("music on")

        monkeypatch.setattr(confidence, "AudioHold", Hold)
        self.before = dict(self.card.now)
        self.cable_ok = True

        async def process(module, ask, stop, _tell, _limit=0.0):
            on = {p for p in [f"Analogue {n}" for n in range(1, 9)] + ["S/PDIF 1", "S/PDIF 2"] + [f"ADAT {n}" for n in range(1, 9)] if self.card.output(p) not in ("Off", f"PCM {self.quiet}")}
            self.events.append((ask.get("do", "line"), tuple(sorted(on)), tuple(ask.get("what", ()))))
            if stop.is_set():
                return None
            if ask.get("do") == "socket" and not self.cable_ok:
                self.cable_ok = True
                return {"grade": "pass", "checks": [], "data": {"cable": "The quiet test tone did not come back."}}
            return {"grade": "pass", "checks": [{"id": "x", "name": "Test", "grade": "pass", "text": "good"}], "data": {}}

        self.quiet = loop_unit.quiet_channel(loop_unit.find(cfg))
        monkeypatch.setattr(dsp_job, "process", process)
        self.runner = confidence.ConfidenceRunner(self.state)
        self.state.confidence_runner = self.runner

    async def run(self, *tests: str, answers=None) -> dict:
        """``answers``: what the user says at each step; "go" when there are no more."""
        self.steps, answers = [], list(answers or [])
        await api.start_confidence(api.StartRequest(test="loop", tests=list(tests)), SimpleNamespace(app=SimpleNamespace(state=self.state)))
        while self.runner.running:
            await asyncio.sleep(0.02)
            view = self.runner.view()
            if view["ask"] and (not self.steps or view["ask"] is not self.steps[-1]):
                self.steps.append(view["ask"])
                assert self.on() == set(), "an output is on while the user handles cables"
                assert view["muted"]
                what = answers.pop(0) if answers else "go"
                if what == "stop":
                    await self.runner.stop()
                else:
                    self.runner.answer(what)
        return self.runner.view()["result"]

    def on(self) -> set[str]:
        return {p for p in [f"Analogue {n}" for n in range(1, 9)] + ["S/PDIF 1"] if self.card.output(p) not in ("Off", f"PCM {self.quiet}")}


@pytest.fixture
def box(tmp_path, monkeypatch):
    return lambda cfg: Box(tmp_path, monkeypatch, cfg)


def _offered(b) -> dict:
    return {t["id"]: t for t in loop_tests.offer(b.state)["tests"]}


# ---------------------------------------------------------------- the offer
def test_what_is_offered_for_the_planned_system(box, tmp_path) -> None:
    b = box(systems.two_16i16(tmp_path))
    o = loop_tests.offer(b.state)
    t = _offered(b)
    assert [i for i in t if t[i]["why"]] == ["line"]  # its line input is off
    assert "Line output 3 (back): SVS left" in o["muted"] and "S/PDIF output (back, RCA): Tweeters left" in o["muted"]
    assert not t["live"]["cables"] and not t["rates"]["cables"]
    assert [c["from"] for c in t["spdif"]["cables"]] == ["S/PDIF output (back, RCA)"] and "Tweeters left and Tweeters right" in t["spdif"]["cables"][0]["unplug"]
    assert [c["from"] for c in t["sockets"]["cables"]] == ["S/PDIF output (back, RCA)"] + [f"Line output {n} (back)" for n in (1, 2, 3, 4)]
    assert {c["to"] for c in t["analog"]["cables"]} == {"Line input 5 (back)"} and "SVS left" in t["analog"]["cables"][2]["unplug"]
    assert "rear amplifier" in t["rear"]["cables"][0]["note"]
    assert b.card.now == b.before and not o["borrowed"]


def test_what_is_offered_while_the_16i16_only_hangs_on_the_unit(box) -> None:
    b = box(systems.plain())
    t = _offered(b)
    assert loop_tests.offer(b.state)["borrowed"]
    assert "own clocks" in t["rear"]["why"] or "no rear" in t["rear"]["why"]
    assert not any(t[i]["why"] for i in ("live", "rates", "spdif", "sockets", "analog"))
    assert "anything that is in" in t["spdif"]["cables"][0]["unplug"]


def test_reasons(box, tmp_path, monkeypatch) -> None:
    b = box(systems.two_16i16(tmp_path))
    monkeypatch.setattr(loop_tests, "active_transmitter_status", lambda: None)
    b.card.now["Digital I/O Mode Capture Enum"] = "Optical S/PDIF"
    t = _offered(b)
    assert "must be ADAT" in t["spdif"]["why"] and "sender" in t["rear"]["why"]
    monkeypatch.setattr(equipment, "find_card", lambda *_a: None)
    assert all("No Scarlett" in v["why"] for i, v in _offered(b).items() if i != "line")


# ---------------------------------------------------------------- a run
@pytest.mark.asyncio
async def test_only_the_picked_tests_run_and_only_one_socket_is_on(box, tmp_path) -> None:
    b = box(systems.two_16i16(tmp_path))
    result = await b.run("rear", "analog", "sockets", "live")
    assert result["grade"] == "pass", result
    one = lambda n: ("socket", (f"Analogue {n}",), ("sockets", "analog"))
    assert b.events == [
        "music off", ("live", (), ()), ("socket", ("S/PDIF 1", "S/PDIF 2"), ("sockets",)), one(1), one(2), one(3), one(4), ("rear", (), ()), "music on",
    ]  # fmt: skip
    assert [s["kind"] for s in b.steps] == ["cable"] * 6 + ["finish"] and "Put your own cables back" in b.steps[-1]["title"]
    assert b.card.now == b.before and not (tmp_path / loop_unit.RESTORE).exists()
    log = "\n".join(confidence.result_lines(tmp_path))
    assert "Line output 3 (back): SVS left" in log and "Loop inside the 16i16" in log
    assert any("Muted for these tests: Line output 1 (back): Woofers left" in x for x in b.runner.lines)


@pytest.mark.asyncio
async def test_a_missing_cable_is_asked_for_again_and_a_step_can_be_left_out(box, tmp_path) -> None:
    b = box(systems.two_16i16(tmp_path))
    b.cable_ok = False
    result = await b.run("analog", answers=["go", "go", "skip", "skip", "skip"])
    assert "did not come back" in b.steps[1]["problem"] and b.steps[1]["title"] == b.steps[0]["title"] and not b.steps[2]["problem"]
    assert result["grade"] == "warn" and [c["name"] for c in result["checks"]].count("Skipped") == 3
    b.events.clear()
    result = await b.run("analog", answers=["skip"] * 4)
    assert b.events == ["music off", "music on"] and [s["kind"] for s in b.steps] == ["cable"] * 4  # no cable was moved


@pytest.mark.asyncio
async def test_stop_during_a_cable_step(box, tmp_path, monkeypatch) -> None:
    b = box(systems.two_16i16(tmp_path))
    result = await b.run("live", "analog", answers=["go", "stop"])
    assert result["summary"].startswith("Stopped before the end.") and result["checks"]
    assert b.events[-1] == "music on" and b.card.now == b.before
    monkeypatch.setattr(loop_tests, "ANSWER_S", 0.0)
    await api.start_confidence(api.StartRequest(test="loop", tests=["analog"]), SimpleNamespace(app=SimpleNamespace(state=b.state)))
    while b.runner.running:
        await asyncio.sleep(0.02)
    assert "Nobody answered" in b.runner.view()["result"]["summary"] and b.card.now == b.before


@pytest.mark.asyncio
async def test_an_output_that_cannot_be_muted_stops_everything(box, tmp_path) -> None:
    b = box(systems.two_16i16(tmp_path))
    b.card.stuck = {"Analogue 3 Playback Enum"}
    result = await b.run("live", "analog")
    assert result["grade"] == "fail" and "Nothing was played" in result["summary"]
    assert b.events == ["music off", "music on"] and b.steps == []


@pytest.mark.asyncio
async def test_line_input_alone_mutes_nothing(box, monkeypatch) -> None:
    b = box(systems.plain())
    monkeypatch.setattr(dsp_job, "line_job", lambda _s: {"about": "Analog input at 48 kHz"})
    result = await b.run("line")
    assert result["grade"] == "pass" and [e[0] for e in b.events] == ["line"] and not b.steps


@pytest.mark.asyncio
async def test_after_a_power_cut(box, tmp_path, monkeypatch) -> None:
    b = box(systems.two_16i16(tmp_path))
    unit = loop_unit.find(b.cfg)
    guard = loop_unit.Guard(unit, tmp_path)
    guard.silence()
    guard.open_only(unit.sockets[2])
    assert equipment.test_running(b.state)
    monkeypatch.setattr(confidence, "AudioHold", lambda _s: SimpleNamespace(file=lambda: tmp_path / "nothing.json"))
    await confidence.recover(b.state, tries=1, pause=0.0)
    assert b.card.now == b.before and not equipment.test_running(b.state)


@pytest.mark.asyncio
async def test_what_the_api_refuses(box, tmp_path) -> None:
    b = box(systems.two_16i16(tmp_path))
    request = SimpleNamespace(app=SimpleNamespace(state=b.state))
    for tests, code in (([], 422), (["nonsense"], 422), (["line"], 409)):
        with pytest.raises(HTTPException) as err:
            await api.start_confidence(api.StartRequest(test="loop", tests=tests), request)
        assert err.value.status_code == code
    with pytest.raises(HTTPException) as err:
        await api.answer_step(api.AnswerRequest(answer="go"), request)
    assert err.value.status_code == 409


# ---------------------------------------------------------------- the runner and the real test process
@needs_sound
@pytest.mark.asyncio
async def test_a_run_with_the_real_test(tmp_path, monkeypatch) -> None:
    """The job that the runner writes is one that ``loop_check`` can do."""
    b = Box(tmp_path, monkeypatch, systems.plain())
    (tmp_path / "sim").mkdir()
    bench = Bench(tmp_path / "sim", monkeypatch)  # a new card, with the same settings
    b.card = bench.card
    b.before = dict(bench.card.now)
    bench.card.cables = {"S/PDIF 1": "S/PDIF 1", "S/PDIF 2": "S/PDIF 2", "Analogue 5": "Analogue 1"}

    async def process(module, ask, _stop, tell, _limit=0.0):
        assert module == "app.system.loop_check"
        folder = tmp_path / f"job{len(b.events)}"
        b.events.append(ask["do"])
        (folder / "box").mkdir(parents=True)
        ask = json.loads(json.dumps(ask)) | {"camilla": str(bench.card.wrapper), "offline": sim.CAMILLA}
        check = loop_check.LoopCheck(ask, folder, tell, bench.recorder)
        report = await asyncio.to_thread(check.run)
        return {"grade": report.grade, "checks": [vars(c) for c in report.checks], "data": check.data}

    monkeypatch.setattr(dsp_job, "process", process)
    b.on = set
    result = await b.run("spdif", "analog", answers=["go", "go", "skip", "go"])
    names = {(c["part"], c["name"], c["grade"]) for c in result["checks"]}
    assert ("S/PDIF output", "S/PDIF, bit by bit", "pass") in names and ("Line output 1 (back): Main left", "Line output 1 (back): noise", "pass") in names, result
    assert not [c for c in result["checks"] if c["grade"] == "fail"], result
    assert bench.card.now == b.before
