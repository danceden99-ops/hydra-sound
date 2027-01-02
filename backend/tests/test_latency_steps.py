"""The Latency Test with a 16i16 as the user runs it: what is offered, the cables, one socket at a time, and the result."""

from __future__ import annotations

import asyncio
import json
import shutil
from types import SimpleNamespace

import dsp_systems as systems
import measure_sim as sim
import pytest
from app.api import confidence as api
from app.audio import multichannel as mc
from app.config import DspProfile
from app.system import (
    center_clip,
    dsp_job,
    latency_loop,
    latency_report,
    latency_steps,
    loop_unit,
)
from fastapi import HTTPException
from test_latency_loop import needs_sound, plugin  # noqa: F401
from test_loop_tests import Box

WIDE = [(18, {44100, 48000}), (14, {88200, 96000}), (10, {176400, 192000})]
RUN = {"starts": [38.4, 39.4, 38.9], "settled": None, "rate": 96000, "outputs": [{"name": "Woofers left", "channel": 0, "set_ms": 52.08, "off_ms": 0.01}]}


class Bench(Box):
    """``answers``: what each measurement finds. ``seen``: what was recorded from where, and which sockets were on."""

    def __init__(self, tmp_path, monkeypatch, cfg, **answers) -> None:
        super().__init__(tmp_path, monkeypatch, cfg)
        self.seen: list[tuple] = []
        found = {"converters": 1.2, "tweeter": 4.7, "optical": 0.4, "movie_subs": 2.9, "movie_front": 3.1} | answers

        async def process(module, ask, stop, _tell, _limit=0.0):
            if module.endswith("loop_check"):
                self.seen.append(("rear", self.on()))
                return {"grade": "pass", "checks": [{"id": "steady", "name": "Rear timing", "grade": "pass", "text": "good"}], "data": {"rear_ms": 1.4}}
            r = ask["runs"][0]
            slot = self.card.now[f"PCM {r['line'] + 1} Capture Enum"]
            inside = self.card.now[f"PCM {r['ref'] + 1} Capture Enum"] == f"PCM {r['ref'] + 1}"
            on = {p for p in [f"Analogue {n}" for n in range(1, 9)] + ["S/PDIF 1", "ADAT 1", "ADAT 2"] if self.card.output(p) not in ("Off", f"PCM {self.quiet}")}
            self.seen.append((ask["do"], slot, inside, on, {self.card.output(p) for p in on} == {f"PCM {r['ref'] + 1}"}))
            if ask["do"] == "inside":
                data = {"runs": [{"id": x["id"], **RUN} for x in ask["runs"][:-1]] + [{"id": "long", **RUN, "settled": 36.1}]}
            elif ask["do"] == "center":
                data = answers.get("center") or {"front_after_center_ms": 5.0, "avr_ms": -40.0, "wander_ms": 0.1}
            else:
                name = next(k for k, v in latency_steps.NAMES.items() if v in self.steps[-1]["title"])
                data = found[name] if isinstance(found[name], dict) else {"extra_ms": found[name], "wander_ms": 0.0, "round_ms": 40.0}
            return {"grade": "pass", "checks": [], "data": data}

        monkeypatch.setattr(dsp_job, "process", process)

    async def measure(self, *tests: str, answers=None) -> dict:
        self.steps, answers = [], list(answers or [])
        await api.start_confidence(api.StartRequest(test="latency", tests=list(tests)), SimpleNamespace(app=SimpleNamespace(state=self.state)))
        while self.runner.running:
            await asyncio.sleep(0.01)
            view = self.runner.view()
            if view["ask"] and (not self.steps or view["ask"] is not self.steps[-1]):
                self.steps.append(view["ask"])
                assert self.on() == set(), "an output is on while the user handles cables"
                self.runner.answer(answers.pop(0) if answers else "go")
        return self.runner.view()["result"]


def _offered(b) -> dict:
    return {t["id"]: t for t in latency_steps.offer(b.state)["tests"]}


# ---------------------------------------------------------------- the offer
def test_what_is_offered_for_the_planned_system(tmp_path, monkeypatch) -> None:
    b = Bench(tmp_path, monkeypatch, systems.two_16i16(tmp_path))
    t = _offered(b)
    assert not [i for i in t if t[i]["why"]], t
    assert not t["inside"]["cables"] and not t["inside"]["needs_cable"]
    assert [c["from"] for c in t["tweeter"]["cables"]] == ["Line output 3 (back)", "S/PDIF output (back, RCA)"]  # its own yardstick first
    assert t["tweeter"]["cables"][1]["more"][0]["to"] == "Line input 5 (back)"
    subs = t["movie_subs"]["cables"][0]
    assert [subs["kind"], *[c["kind"] for c in subs["more"]]].count(latency_steps.TOSLINK) == 2 and "Line input 1" in subs["more"][1]["to"]
    center = t["center"]["cables"][0]
    assert center["from"].endswith("Front Left pre-out") and center["more"][1]["from"] == "Line output 1 (back)"  # the woofers, not the SVS
    assert b.card.now == b.before


def test_reasons(tmp_path, monkeypatch) -> None:
    b = Bench(tmp_path, monkeypatch, systems.plain())
    assert "how many channels" in _offered(b)["inside"]["why"]
    monkeypatch.setitem(mc._wide_modes, "hw:4,0", WIDE)
    t = _offered(b)
    assert not t["inside"]["why"] and not t["center"]["why"] and t["rear"]["why"]
    assert latency_steps.offer(b.state)["borrowed"]
    b.card.now["Digital I/O Mode Capture Enum"] = "Optical S/PDIF"
    t = _offered(b)
    assert "must be ADAT" in t["tweeter"]["why"] and "must be ADAT" in t["movie_subs"]["why"] and not t["converters"]["why"]


# ---------------------------------------------------------------- a run
@pytest.mark.asyncio
async def test_every_step_opens_one_socket_and_records_the_right_input(tmp_path, monkeypatch) -> None:
    cfg = systems.two_16i16(tmp_path)
    cfg.audio.latency_mode = "low"
    b = Bench(tmp_path, monkeypatch, cfg)
    result = await b.measure(*reversed(latency_steps.NAMES))
    assert result["grade"] == "pass", result
    ref = f"PCM {latency_steps._reference(loop_unit.find(cfg))}"
    assert b.seen == [
        ("inside", ref, True, set(), False),
        ("through", "Analogue 5", True, {"Analogue 3"}, True),
        ("through", "Analogue 5", True, {"S/PDIF 1"}, True),
        ("rear", set()),
        ("through", "ADAT 1", True, {"ADAT 1"}, True),
        ("through", "ADAT 1", True, {"ADAT 1"}, True),
        ("through", "ADAT 1", True, {"Analogue 3"}, True),
        ("center", "Analogue 1", True, {"Analogue 1"}, False),  # the woofers' own sound
    ]  # fmt: skip
    assert [s["kind"] for s in b.steps] == ["cable"] * 7 + ["finish"] and "Center against front" in b.steps[6]["then"]
    assert b.card.now == b.before and not (tmp_path / loop_unit.RESTORE).exists() and b.events == ["music off", "music on"]
    rows = {r["name"]: r for r in result["rows"]}
    assert rows["Hydra, Your settings, Low"]["value"] == "38.9 ms ± 0.5"
    assert rows["The same, after 45 seconds"]["ms"] == 36.1
    assert rows["Input to Woofers left"]["ms"] == pytest.approx(90.99)
    assert rows["Converters, out and in"]["ms"] == 1.2 and "takes 40.1 ms" in rows["Converters, out and in"]["note"]
    assert rows["S/PDIF DAC after the line outputs"]["value"] == "+3.50 ms"
    assert rows["AV receiver to front speakers"]["ms"] == pytest.approx(42.0)
    assert rows["Rear DAC against its setting"]["value"] == "+1.40 ms"


@pytest.mark.asyncio
async def test_the_delay_budget_uses_it(tmp_path, monkeypatch) -> None:
    cfg = systems.two_16i16(tmp_path)
    cfg.audio.latency_mode = "low"
    b = Bench(tmp_path, monkeypatch, cfg)
    await b.measure("inside")
    test = latency_report.last_test(cfg, tmp_path)
    assert test["ms"] == {"low": 38.9, "standard": 38.9, "lowest": 38.9} and "without the converters" in test["how"]
    await b.measure("converters")
    assert latency_report.last_test(cfg, tmp_path)["ms"]["low"] == 40.1  # both measurements count, also from two runs
    kept = latency_steps.load(tmp_path)["rows"]
    assert {r["test"] for r in kept} == {"inside", "converters"} and kept[0]["test"] == "inside"


@pytest.mark.asyncio
async def test_a_cable_that_is_not_in(tmp_path, monkeypatch) -> None:
    b = Bench(tmp_path, monkeypatch, systems.two_16i16(tmp_path), optical={"cable": "The quiet test noise did not come back."})
    result = await b.measure("optical", answers=["go", "skip"])
    assert "click in" in b.steps[1]["problem"]
    assert not result["ok"] and b.card.now == b.before


@pytest.mark.asyncio
async def test_what_the_api_refuses(tmp_path, monkeypatch) -> None:
    b = Bench(tmp_path, monkeypatch, systems.plain())
    for tests, code in (([], 422), (["live"], 422), (["inside"], 409)):
        with pytest.raises(HTTPException) as err:
            await api.start_confidence(api.StartRequest(test="latency", tests=tests), SimpleNamespace(app=SimpleNamespace(state=b.state)))
        assert err.value.status_code == code


def test_profiles_and_latency_modes(tmp_path) -> None:
    cfg = systems.two_16i16(tmp_path)
    cfg.audio.latency_mode = "standard"
    cfg.profiles.enabled = True
    cfg.profiles.profiles = [DspProfile(id="music", name="Music", latency_mode="standard"), DspProfile(id="home_theater", name="Home Theater", latency_mode="low")]
    cfg.profiles.active_id, cfg.profiles.default_id, cfg.profiles.input_map = "music", "music", {"analog": "home_theater"}
    found = [(n, c.audio.latency_mode) for _i, n, c in latency_steps._variants(cfg)]
    assert found == [("Home Theater", "low"), ("Music", "standard"), ("Home Theater", "standard"), ("Home Theater", "lowest")]


# ---------------------------------------------------------------- center against front
@pytest.mark.parametrize(("late", "words"), [(-1.1, "That fits"), (3.9, "5.0 ms too late: set the center 5.6 ft nearer"), (-6.1, "5.0 ms too early: set the center 5.7 ft farther")])
def test_what_to_do_about_the_center(tmp_path, late, words) -> None:
    cfg = systems.two_16i16(tmp_path)
    cfg.avr.baseline = {"distances_ft": {"Front_L": 14.0, "Center": 12.8}}
    row = latency_steps._center_row({"front_after_center_ms": late, "avr_ms": -40.0}, cfg)
    assert words in row["note"] and "40.0 ms before the center" in row["note"]
    cfg.avr.baseline = None
    assert "distances" not in latency_steps._center_row({"front_after_center_ms": late, "avr_ms": 1.0}, cfg)["note"]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_the_center_clip(tmp_path, monkeypatch) -> None:
    from app.lipsync.clips import sound_tracks

    monkeypatch.setattr(center_clip, "LENGTH_S", 4)
    path = center_clip.make(tmp_path, "dd")
    assert [(t["name"], t["channels"]) for t in sound_tracks(path)] == [("Dolby Digital", 6)]
    assert center_clip.make(tmp_path, "dd") == path and len(list(path.parent.iterdir())) == 1
    y = center_clip.noise()
    assert (y[:, 0] == y[:, 2]).all() and not y[:, 3:].any()


# ---------------------------------------------------------------- the runner, the measuring process and the sound card together
@needs_sound
@pytest.mark.asyncio
async def test_a_run_with_the_real_measurement(tmp_path, monkeypatch, plugin) -> None:  # noqa: F811
    """The simulated card follows the 16i16's routing as Hydra set it at that moment, and the cables."""
    cfg = systems.two_16i16(tmp_path)
    cfg.audio.latency_mode = "low"
    b = Bench(tmp_path, monkeypatch, cfg)
    monkeypatch.setattr(latency_steps, "STARTS", 1)
    monkeypatch.setattr(latency_steps, "LONG_S", 5)
    monkeypatch.setattr(latency_steps, "MODES", ("low",))
    monkeypatch.setattr(latency_steps, "SECONDS", 4)
    # input socket: (output socket, frames, gain)
    plugged = {"Analogue 5": ("Analogue 3", 96, 0.7), "ADAT 1": ("ADAT 1", 40, 1.0)}

    def routes() -> str:
        out = []
        for c in range(14):
            source, late, gain = b.card.now[f"PCM {c + 1} Capture Enum"], 0, 1.0
            if source in plugged:
                socket, late, gain = plugged[source]
                source = b.card.output(socket)
            if source.startswith("PCM "):
                out.append(f"{c}:{int(source[4:]) - 1}:{late}:{gain}")
        return ",".join(out)

    async def process(module, ask, _stop, tell, _limit=0.0):
        assert module == "app.system.latency_loop"
        folder = tmp_path / f"job{len(b.seen)}"
        folder.mkdir()
        b.seen.append(ask["do"])
        ask = json.loads(json.dumps(ask)) | {"camilla": sim.CAMILLA, "pcm": "type simcard channels 14", "alsa": f'pcm_type.simcard {{ lib "{plugin}" }}', "env": {"SIM_ROUTE": routes()}}
        return {"grade": "pass", "checks": [], "data": await asyncio.to_thread(latency_loop.Latency(ask, folder, tell).run)}

    monkeypatch.setattr(dsp_job, "process", process)
    result = await b.measure("inside", "converters", "optical")
    assert result["ok"], result
    rows = {r["name"]: r for r in result["rows"]}
    assert rows["Converters, out and in"]["ms"] == pytest.approx(1.0, abs=0.01)
    assert rows["Optical link, one trip out and in"]["ms"] == pytest.approx(40 / 96, abs=0.01)
    assert 30 < rows["Hydra, Your settings, Low"]["ms"] < 50
    assert b.card.now == b.before


@needs_sound
@pytest.mark.parametrize("same", [True, False])
def test_center_against_front_with_the_real_engine(tmp_path, monkeypatch, plugin, same) -> None:  # noqa: F811
    """The 'receiver' is Hydra's own noise here: it reaches the center input 20 ms after the line input."""
    b = Bench(tmp_path, monkeypatch, systems.two_16i16(tmp_path))
    cfg = b.cfg.model_copy(deep=True)
    cfg.audio.latency_mode = "low"
    for o in cfg.outputs:
        o.eq_enabled = False
    run = latency_steps.setup(cfg) | {"seconds": 12, "center": 6, "front": 7, "front_channel": 0}
    # One output carries plain noise, which stands for what the receiver plays.
    wired = latency_loop.wire(run["setup"], run["ref"], run["line"])
    wired["filters"]["lat_noise"]["parameters"]["amplitude"] = 8.0
    run["setup"] = wired
    line, ref = run["line"], run["ref"]
    route = f"{line}:{ref}:0:1.0,6:{ref if same else 3}:1920:1.0,7:0:0:1.0"
    job = {"do": "center", "card": 4, "camilla": sim.CAMILLA, "runs": [run], "pcm": "type simcard channels 14", "alsa": f'pcm_type.simcard {{ lib "{plugin}" }}', "env": {"SIM_ROUTE": route}}
    data = latency_loop.Latency(job, tmp_path, lambda *_a: None).run()
    if not same:
        assert "cable" in data
        return
    # Input to output is 0 here as both come from the same moment of playing; the center is 20 ms behind.
    assert data["avr_ms"] == pytest.approx(-20.0, abs=0.05) and data["front_after_center_ms"] == pytest.approx(-20.0, abs=0.3), data
