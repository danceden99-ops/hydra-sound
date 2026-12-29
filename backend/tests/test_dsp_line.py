"""The line input (TV, AVR) through the same check as streamed music: its own routing, profile and LFE channel."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import dsp_systems as systems
import measure_sim as sim
import pytest
import yaml
from app.audio import alsa, interfaces
from app.audio import camilladsp as cdsp
from app.audio import multichannel as mc
from app.renderers import usb_input
from app.system import dsp_job
from test_dsp_job import Box

JACK = next(j for i in interfaces.CATALOG if i.id == "16i16-4g" for j in i.inputs if j.id == "adat_1_3")
needs_camilla = pytest.mark.skipif(sim.CAMILLA is None, reason="camilladsp is not installed")


@pytest.fixture
def line(tmp_path, monkeypatch):
    def make(cfg, port: str = "", channels: int = 2, rate: int = 96000):
        uc = cfg.renderers.usb_input
        uc.enabled, uc.device_id, uc.input_port, uc.sample_rate = True, "hw:4,0", port, rate
        found = {"id": "hw:4,0", "alsa_device": "hw:4,0", "input_kind": "analog", "formats": ["S32_LE"], "sample_rates": [44100, 48000, 96000]}
        monkeypatch.setattr(usb_input, "list_capture_devices", lambda: [found])
        monkeypatch.setattr(interfaces, "input_jack", lambda _d, p: JACK if p == JACK.id else None)
        monkeypatch.setattr(mc, "input_jack", interfaces.input_jack)
        monkeypatch.setattr(interfaces, "capture_channel", lambda _d, jack: jack.channel)
        monkeypatch.setattr(alsa, "capture_channels", lambda *_a: channels)
        monkeypatch.setattr(cdsp, "capture_channels", lambda *_a: channels)
        box = Box(tmp_path, monkeypatch, cfg)
        box.state.orchestrator = SimpleNamespace(renderers={"usb_input": usb_input.USBInputRenderer()})
        return box.state

    return make


async def _check(ask: dict) -> dict:
    return await dsp_job.process("app.system.dsp_check", ask, threading.Event(), lambda *_a: None)


def _lines(result) -> str:
    return "\n".join(f"{c['grade']} {c['name']}: {c['text']}" for c in result["checks"])


def _movies(tmp_path):
    cfg = systems.two_16i16(tmp_path)
    cfg.outputs[3].lfe, cfg.outputs[3].lfe_lowpass_hz = True, 100.0
    cfg.outputs[3].speaker_eq.low_cut.enabled = True
    return cfg


@needs_camilla
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["stereo", "movies with LFE", "another profile"])
async def test_a_healthy_line_input(tmp_path, line, kind) -> None:
    if kind == "stereo":
        state = line(systems.plain())
    elif kind == "movies with LFE":
        state = line(_movies(tmp_path), JACK.id, 14)
    else:
        cfg = systems.two_16i16(tmp_path)
        cfg.profiles.enabled, cfg.profiles.input_map = True, {"analog": "home_theater"}
        state = line(cfg, rate=48000)
    before = state.config_store.get().model_dump_json()
    ask = dsp_job.line_job(state)
    assert isinstance(ask, dict), ask
    assert ("profile Home Theater" in ask["about"]) == (kind == "another profile") and ("LFE" in ask["about"]) == (kind == "movies with LFE")
    result = await _check(ask)
    assert result["grade"] == "pass", _lines(result)
    assert state.config_store.get().model_dump_json() == before


@needs_camilla
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "check"),
    [("the LFE goes to the wrong channel", "routing"), ("the LFE low-pass is off", "response"), ("a sub is late", "delay")],
)
async def test_faults_of_the_line_input(tmp_path, line, fault, check) -> None:
    ask = dsp_job.line_job(line(_movies(tmp_path), JACK.id, 14))
    conf = yaml.safe_load(ask["source"])
    if "wrong channel" in fault:
        for m in conf["mixers"][mc.MIXER]["mapping"]:
            m["sources"] = [{**s, "channel": 10 if s["channel"] == 12 else s["channel"]} for s in m["sources"]]
    elif "low-pass" in fault:
        conf["filters"]["bus4_lfe_lp"]["parameters"]["freq"] = 160.0
    else:
        conf["filters"]["bus2_delay"]["parameters"]["delay"] += 0.4
    result = await _check({**ask, "source": yaml.safe_dump(conf)})
    assert next(c for c in result["checks"] if c["id"].startswith(check))["grade"] == "fail", _lines(result)


def test_reasons(tmp_path, line) -> None:
    state = line(systems.plain())
    cfg = state.config_store.get()
    cfg.renderers.usb_input.forward_aes67 = True
    state.config_store.save(cfg)
    assert "AES67" in dsp_job.line_job(state)
    cfg.renderers.usb_input.enabled = False
    state.config_store.save(cfg)
    assert "is off" in dsp_job.line_job(state)
