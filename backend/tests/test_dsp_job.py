"""The Audio Path Check in the app: what it is given, the process it runs in, its result, and another box."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import dsp_systems as systems
import measure_sim as sim
import pytest
from app.audio import camilladsp as cdsp
from app.audio import multichannel as mc
from app.config import ConfigStore
from app.output import engine
from app.system import confidence, dsp_job

needs_camilla = pytest.mark.skipif(sim.CAMILLA is None, reason="camilladsp is not installed")


class Box:
    def __init__(self, tmp_path: Path, monkeypatch, cfg) -> None:
        from app.audio.pipeline import AudioPipelineManager

        monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
        store = ConfigStore(tmp_path / "config.json")
        store.save(cfg)
        monkeypatch.setattr(cdsp, "_config_provider", store.get)
        monkeypatch.setattr(cdsp, "has_alsa_cdsp", lambda: True)
        monkeypatch.setattr(mc, "dba_tap_active", mc.dba_tap_wanted)
        self.camilla = engine.CamillaDSPManager()
        self.state = SimpleNamespace(config_store=store, pipeline=AudioPipelineManager(self.camilla), measure_session=None)
        self.apply()

    def apply(self) -> None:
        cfg = self.state.config_store.get()
        self.camilla.template_path.write_text(self.camilla.render_cdsp_template(cfg.audio, cfg.volume, eq_cfg=cfg.eq), encoding="utf-8")
        self.camilla.write_start_volume(cdsp.percent_to_db(cfg.volume.current_volume, cfg.volume.curve), cfg.volume.muted)

    async def check(self) -> dict:
        runner = confidence.ConfidenceRunner(self.state)
        runner.start("dsp", SimpleNamespace(name="box", ip="", port=0), 0)
        while runner.running:
            await asyncio.sleep(0.05)
        self.runner = runner
        return runner.view()["result"]


@needs_camilla
@pytest.mark.asyncio
async def test_a_healthy_box_and_what_is_logged(tmp_path, monkeypatch) -> None:
    box = Box(tmp_path, monkeypatch, systems.two_16i16(tmp_path))
    files = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    result = await box.check()
    assert result["ok"] and result["grade"] == "pass", result
    assert "Multichannel, software volume" in result["checks"][0]["text"]
    assert box.runner.view()["progress"] == 1.0
    after = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    after.pop(confidence.RESULTS_FILE)
    assert after == files  # nothing of the box itself is touched
    log = "\n".join(confidence.result_lines(tmp_path))
    assert "dsp  with box" in log and "PASS  Tweeter safety at 44.1 kHz" in log


@needs_camilla
@pytest.mark.asyncio
async def test_faults_of_a_box(tmp_path, monkeypatch) -> None:
    box = Box(tmp_path, monkeypatch, systems.plain())
    cfg = box.state.config_store.get()
    box.camilla.write_start_volume(-39.05, True)  # the mute that stayed behind on 2026-12-29
    result = await box.check()
    assert not result["ok"] and result["summary"] == "Start of a stream: The next stream starts muted, although mute is off"

    cfg.volume.max_volume = 50  # saved, but CamillaDSP's file was not written again
    box.state.config_store.save(cfg)
    result = await box.check()
    assert result["grade"] == "fail" and "Maximum volume" in result["summary"]
    box.apply()
    assert (await box.check())["grade"] == "pass"

    box.camilla.template_path.write_text("devices: nonsense $format$\n", encoding="utf-8")
    result = await box.check()
    assert not result["ok"] and "could not run" in result["summary"]


@pytest.mark.asyncio
async def test_bit_perfect_needs_no_camilladsp(tmp_path, monkeypatch) -> None:
    cfg = systems.plain()
    cfg.volume.mode, cfg.volume.usb_disabled_confirmed = "disabled", True
    box = Box(tmp_path, monkeypatch, cfg)
    result = await box.check()
    assert result["grade"] == "pass" and result["summary"].startswith("Bit-perfect")


@needs_camilla
@pytest.mark.asyncio
async def test_mimo_eq_that_does_not_play_is_said(tmp_path, monkeypatch) -> None:
    cfg = systems.mimo(tmp_path)
    cfg.outputs[1].trim_db = -6.0
    box = Box(tmp_path, monkeypatch, cfg)
    result = await box.check()
    assert result["ok"] and result["grade"] == "warn" and "Make them again" in result["summary"]


@needs_camilla
def test_what_a_rear_box_is_checked_with(tmp_path, monkeypatch) -> None:
    box = Box(tmp_path, monkeypatch, systems.rear_box())
    ask = dsp_job.job(box.state)
    assert ask["kind"] == "rear" and ask["rates"] == (96000,) and "$samplerate$" not in ask["source"].split("capture_samplerate")[0].split("samplerate:")[1][:10]
    monkeypatch.setattr(dsp_job.rear_receiver, "engine_available", lambda _cfg: "")
    engine.prepare_rear_engine(box.state.config_store.get(), 96000, 1024)
    assert dsp_job.job(box.state)["source"] == box.camilla.config_path.read_text(encoding="utf-8")  # what the receiver uses


@needs_camilla
@pytest.mark.asyncio
async def test_stop_ends_camilladsp_too(tmp_path, monkeypatch) -> None:
    box = Box(tmp_path, monkeypatch, systems.two_16i16(tmp_path, room=False))
    stop, seen = threading.Event(), []

    def tell(done: float, step: str) -> None:
        seen.append(step)
        if step.startswith("Response"):
            stop.set()

    began = time.monotonic()
    assert await dsp_job.run(box.state, stop, tell) is None
    assert time.monotonic() - began < 20 and seen
    assert not list(Path("/dev/shm").glob("hydra_dsp_*"))


def test_not_during_subwoofer_tuning(tmp_path) -> None:
    state = SimpleNamespace(measure_session=SimpleNamespace(hold=object()))
    with pytest.raises(RuntimeError, match="Subwoofer Tuning is open"):
        confidence.ConfidenceRunner(state).start("dsp", SimpleNamespace(name="x", ip="", port=0), 0)


@pytest.mark.asyncio
async def test_another_box_is_asked_and_waited_for(tmp_path, monkeypatch) -> None:
    checks = [{"id": "delay", "name": "Delays", "grade": "warn", "text": "Rear sub left plays 0.05 ms too late"}]
    answers = [{"running": True, "progress": 0.5, "message": "Clipping", "result": None}, {"running": False, "progress": 1.0, "message": "", "result": {"test": "dsp", "grade": "warn", "summary": "x", "checks": checks}}]
    asked = []

    async def ask(self, method, url, **_kw):
        asked.append((method, url))
        return answers.pop(0) if method == "GET" else {}

    monkeypatch.setattr(confidence.ConfidenceRunner, "_ask", ask)
    runner = confidence.ConfidenceRunner(SimpleNamespace(config_store=ConfigStore(tmp_path / "config.json")))
    runner.start("dsp", SimpleNamespace(name="odroid", ip="10.0.0.9", port=8000), 0)
    while runner.running:
        await asyncio.sleep(0.05)
    result = runner.view()["result"]
    assert result["ok"] and result["grade"] == "warn" and result["checks"] == checks and result["follower"] == "odroid"
    assert asked[0] == ("POST", "http://10.0.0.9:8000/api/confidence/peer/dsp") and "Clipping" in " ".join(runner.lines)


def test_the_api(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    from app.main import app
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        app.state.confidence_runner = None
        assert client.get("/api/confidence").json()["units"] == []
        assert client.post("/api/confidence/start", json={"test": "dsp", "address": "10.9.9.9"}).status_code == 409  # not one of ours
        assert client.get("/api/confidence/peer/dsp").json()["result"] is None
        assert client.post("/api/confidence/peer/dsp").json()["test"] == "dsp"
        for _ in range(100):
            if not (view := client.get("/api/confidence/peer/dsp").json())["running"]:
                break
            time.sleep(0.1)
        assert view["result"]["grade"] == "pass" and view["result"]["checks"][0]["id"] == "direct"  # a fresh box is bit-perfect
