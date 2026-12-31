"""Multichannel (2 in / 4 out): config, generated CamillaDSP YAML, ALSA output, runtime, API.

If CAMILLADSP_BIN points at a camilladsp binary, the generated configs are also checked with
``camilladsp --check`` (done when this feature was written, against 4.1.3).
"""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import wave
from typing import ClassVar

import pytest
import yaml
from app.audio import camilladsp as cdsp
from app.audio import multichannel as m
from app.audio.multichannel_runtime import BusSenders, ensure_loopback_clock
from app.config import HydraConfig
from app.output import engine
from fastapi.testclient import TestClient

DEV = "hw:CARD=DigifaceUSB,DEV=0"
PRESETS = [
    {
        "id": "fir",
        "name": "FIR main",
        "source_type": "rephase_fir",
        "left_impulse_path": "/x/l.wav",
        "right_impulse_path": "/x/r.wav",
        "impulse_taps": 65536,
        "impulse_sample_rate": 96000,
    },
    {"id": "fir48", "name": "FIR 48k", "source_type": "rephase_fir", "left_impulse_path": "/x/a.wav", "right_impulse_path": "/x/b.wav", "impulse_taps": 4800, "impulse_sample_rate": 48000},
    {"id": "peq", "name": "Sub PEQ", "bands": [{"type": "Peaking", "freq": 40, "gain": -6, "q": 4}, {"type": "Lowpass", "freq": 80, "q": 0.707}]},
]


def _cfg(**over) -> HydraConfig:
    data = {
        "eq_presets": PRESETS,
        "outputs": [
            {"id": "bus1", "name": "Main", "volume": {"mode": "software"}, "eq_enabled": True, "eq_preset_id": "fir"},
            {"id": "bus2", "name": "Subs", "channel_offset": 2, "trim_db": -3, "polarity_inverted": True, "eq_enabled": True, "eq_preset_id": "peq", "delay_ms": 1.5},
            {"id": "bus3", "name": "Zone 2", "channel_offset": 4},
            {"id": "bus4", "name": "Rear node", "transport": "aes67", "aes67_multicast_group": "239.69.30.4"},
        ],
        "multichannel": {
            "enabled": True,
            "device_id": DEV,
            "device_channels": 8,
            "clock_source": "input_a",
            "input_a_rate": 96000,
            "matrix": {"input_a": ["bus1", "bus2", "bus4"], "input_b": ["bus3", "bus2"]},
        },
    }
    for k, v in over.items():
        data[k] = v
    return HydraConfig.model_validate(data)


def _channels_of(c: dict, name: str) -> list[int]:
    return next(s["channels"] for s in c["pipeline"] if s.get("names") == [name])


# ------------------------------------------------------------------ config


def test_off_by_default_and_old_configs_unchanged() -> None:
    cfg = HydraConfig()
    assert cfg.multichannel.enabled is False
    assert [b.id for b in cfg.outputs] == ["bus1"]
    assert cfg.outputs[0].transport == "local" and cfg.outputs[0].channel_offset == 0
    assert not m.enabled(cfg) and m.problems(cfg) == []


def test_bus_field_rules() -> None:
    with pytest.raises(ValueError):
        HydraConfig.model_validate({"outputs": [{"id": "bus1", "channel_offset": 3}]})
    with pytest.raises(ValueError):
        HydraConfig.model_validate({"outputs": [{"id": "bus1", "aes67_multicast_group": "192.168.1.5"}]})
    with pytest.raises(ValueError):
        HydraConfig.model_validate({"outputs": [{"id": "bus1", "trim_db": 3}]})
    with pytest.raises(ValueError):
        HydraConfig.model_validate({"multichannel": {"input_a_rate": 12345}})
    with pytest.raises(ValueError):
        HydraConfig.model_validate({"multichannel": {"matrix": {"input_c": []}}})


def test_problems_found() -> None:
    assert m.problems(_cfg()) == []
    clash = _cfg(outputs=[{"id": "bus1"}, {"id": "bus2", "channel_offset": 0}])
    assert any("both use channel" in p for p in m.problems(clash))
    beyond = _cfg(outputs=[{"id": "bus1", "channel_offset": 8}])
    assert any("beyond the device" in p for p in m.problems(beyond))
    follow = _cfg(multichannel={**_cfg().multichannel.model_dump(), "clock_source": "follow_active"})
    assert any("fixed rate" in p for p in m.problems(follow))
    two_fir = _cfg(outputs=[{"id": "bus1", "eq_enabled": True, "eq_preset_id": "fir"}, {"id": "bus2", "channel_offset": 2, "eq_enabled": True, "eq_preset_id": "fir"}])
    assert not any("FIR" in p for p in m.problems(two_fir))  # e.g. one FIR on the tweeter and the woofer bus
    wrong_rate = _cfg(multichannel={**_cfg().multichannel.model_dump(), "input_a_rate": 48000})
    assert any("made for 96000 Hz" in p for p in m.problems(wrong_rate))
    no_dev = _cfg(multichannel={**_cfg().multichannel.model_dump(), "device_id": ""})
    assert any("multichannel output device" in p for p in m.problems(no_dev))
    nothing = _cfg(multichannel={**_cfg().multichannel.model_dump(), "matrix": {"input_a": [], "input_b": []}})
    assert any("Route at least one input" in p for p in m.problems(nothing))
    ghost = _cfg(multichannel={**_cfg().multichannel.model_dump(), "matrix": {"input_a": ["bus1", "bus9"], "input_b": []}})
    assert any("does not exist" in p for p in m.problems(ghost))


# ------------------------------------------------------------------ generator


def test_layout_and_mixer_follow_the_routing_grid() -> None:
    cfg = _cfg()
    slots, total = m.layout(cfg)
    assert total == 10
    assert [s.channels for s in slots] == [(0, 1), (2, 3), (4, 5), (8, 9)]
    assert slots[3].loopback_subdevice == 2
    a = m.build_multichannel_camilladsp_config(cfg, "input_a", use_alsa_cdsp=True)
    assert a["pipeline"][0] == {"type": "Mixer", "name": m.MIXER}
    dests = sorted(x["dest"] for x in a["mixers"][m.MIXER]["mapping"])
    assert dests == [0, 1, 2, 3, 8, 9]  # bus3 (ch 5-6) is not routed from A: silent
    assert a["mixers"][m.MIXER]["channels"] == {"in": 2, "out": 10}
    assert a["devices"]["playback"] == {"type": "Alsa", "channels": 10, "device": m.OUTPUT_PCM, "format": "S32_LE"}
    b = m.build_multichannel_camilladsp_config(cfg, "input_b", capture_rate=48000, capture_device="hw:3,0", bridge=True)
    assert sorted(x["dest"] for x in b["mixers"][m.MIXER]["mapping"]) == [2, 3, 4, 5]


def test_per_bus_processing_lands_on_its_channels() -> None:
    c = m.build_multichannel_camilladsp_config(_cfg(), "input_a", use_alsa_cdsp=True)
    assert _channels_of(c, "bus1_eq_fir_l") == [0] and _channels_of(c, "bus1_eq_fir_r") == [1]
    assert _channels_of(c, "bus2_eq_band_0") == [2, 3]
    assert c["filters"]["bus2_trim"]["parameters"] == {"gain": -3.0, "inverted": True, "mute": False}
    assert _channels_of(c, "master_volume") == list(range(10))
    # one master volume, not one per bus
    assert [n for n in c["filters"] if "master_volume" in n] == ["master_volume"]


def test_fir_group_delay_is_added_to_sibling_buses() -> None:
    c = m.build_multichannel_camilladsp_config(_cfg(), "input_a", use_alsa_cdsp=True)
    fir_ms = 65536 / (2 * 96000) * 1000  # 341.33 ms
    assert c["filters"]["bus2_delay"]["parameters"]["delay"] == pytest.approx(1.5 + fir_ms, abs=1e-3)
    assert c["filters"]["bus4_delay"]["parameters"]["delay"] == pytest.approx(fir_ms, abs=1e-3)
    assert "bus1_delay" not in c["filters"]
    # Input B does not feed the FIR bus: no alignment delay there
    b = m.build_multichannel_camilladsp_config(_cfg(), "input_b", capture_rate=96000, capture_device="hw:3,0", bridge=True)
    assert b["filters"]["bus2_delay"]["parameters"]["delay"] == pytest.approx(1.5)


def test_rates_follow_the_clock_source() -> None:
    fixed = m.build_multichannel_camilladsp_config(_cfg(), "input_b", capture_rate=48000, capture_device="hw:3,0", bridge=True)
    assert fixed["devices"]["samplerate"] == 96000 and fixed["devices"]["capture_samplerate"] == 48000
    assert fixed["devices"]["resampler"]["type"] == "AsyncSinc" and fixed["devices"]["enable_rate_adjust"] is True
    base = _cfg().multichannel.model_dump()
    follow = _cfg(
        outputs=[{"id": "bus1"}, {"id": "bus2", "channel_offset": 2}],
        multichannel={**base, "clock_source": "follow_active", "matrix": {"input_a": ["bus1", "bus2"], "input_b": ["bus2"]}},
    )
    t = m.build_multichannel_camilladsp_config(follow, "input_a", use_alsa_cdsp=True)
    assert t["devices"]["samplerate"] == "$samplerate$" and "resampler" not in t["devices"]
    assert t["devices"]["playback"]["device"] == DEV  # no AES67 bus: the device itself
    clock_b = _cfg(multichannel={**base, "clock_source": "input_b"}, renderers={"usb_input": {"sample_rate": 44100}})
    assert m.fixed_rate(clock_b) == 44100


def test_safety_mute_and_dither_cover_every_output(monkeypatch) -> None:
    monkeypatch.setattr("app.audio.camilladsp.is_usb_audio_device", lambda *_a, **_k: True)
    cfg = _cfg(
        outputs=[{"id": "bus1", "volume": {"mode": "disabled"}}, {"id": "bus2", "channel_offset": 2}],
        multichannel={**_cfg().multichannel.model_dump(), "output_format": "S24_3_LE", "matrix": {"input_a": ["bus1", "bus2"], "input_b": []}},
    )
    c = m.build_multichannel_camilladsp_config(cfg, "input_a", use_alsa_cdsp=True)
    assert c["pipeline"][1] == {"type": "Filter", "channels": list(range(8)), "names": ["safety_mute"]}
    assert c["filters"]["dsp_dither"]["parameters"]["bits"] == 24
    assert "master_volume" not in c["filters"]


def test_alsa_output_and_aes67_targets() -> None:
    cfg = _cfg()
    pcm = m.render_output_pcm(cfg)
    assert "type multi" in pcm and f'slaves.dev.pcm "{DEV}"' in pcm and 'slaves.bus4.pcm "hw:Loopback,0,2"' in pcm
    assert "bindings.8.slave bus4" in pcm and "bindings.9.channel 1" in pcm
    assert m.loopback_timer_conf(cfg).strip().endswith("options snd-aloop timer_source=DigifaceUSB")
    assert m.device_card("hw:2,0") == "2" and m.device_card("plughw:CARD=AUDIO,DEV=0") == "AUDIO"
    (t,) = m.aes67_targets(cfg)
    assert t == {
        "bus_id": "bus4",
        "capture_device": "hw:Loopback,1,2",
        "multicast_group": "239.69.30.4",
        "port": 5004,
        "stream_name": "Hydra Sound Rear node",
        "sample_rate": 96000,
        "encoding": "L24",
        "ptime_ms": 1.0,
    }
    local_only = _cfg(outputs=[{"id": "bus1"}])
    assert m.render_output_pcm(local_only) == "" and m.aes67_targets(local_only) == []


@pytest.mark.skipif(not os.environ.get("CAMILLADSP_BIN") or not shutil.which(os.environ.get("CAMILLADSP_BIN", "")), reason="set CAMILLADSP_BIN to check with camilladsp")
def test_generated_configs_pass_camilladsp_check(tmp_path) -> None:
    for f in ("l", "r", "a", "b"):
        with wave.open(str(tmp_path / f"{f}.wav"), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(96000)
            w.writeframes(struct.pack("<4h", 32767, 0, 0, 0))
    presets = json.loads(json.dumps(PRESETS).replace("/x/", f"{tmp_path}/"))
    cfg = _cfg(eq_presets=presets)
    cases = [
        m.build_multichannel_camilladsp_config(cfg, "input_a", use_alsa_cdsp=True),
        m.build_multichannel_camilladsp_config(cfg, "input_a", capture_rate=44100),
        m.build_multichannel_camilladsp_config(cfg, "input_b", capture_rate=48000, capture_device="hw:3,0", bridge=True),
        m.build_multichannel_camilladsp_config(_xo_cfg(), "input_b", capture_rate=48000, capture_device="hw:3,0", bridge=True),
        m.build_multichannel_camilladsp_config(
            _xo_cfg(tweeter={"xo_highpass": {"enabled": True, "kind": "Butterworth", "order": 3, "freq": 2500}}), "input_a", use_alsa_cdsp=True
        ),
    ]
    for i, c in enumerate(cases):
        text = yaml.safe_dump(c, sort_keys=False)
        for tok, val in (("$samplerate$", "44100"), ("$channels$", "2"), ("$format$", "S32_LE"), ("$chunksize$", "1024")):
            text = text.replace(f"'{tok}'", val).replace(tok, val)
        p = tmp_path / f"c{i}.yml"
        p.write_text(text)
        r = subprocess.run([os.environ["CAMILLADSP_BIN"], "--check", str(p)], capture_output=True, text=True, check=False)
        assert r.returncode == 0, r.stdout + r.stderr


# ------------------------------------------------------------------ CamillaDSPManager hooks


def test_manager_uses_multichannel_only_when_enabled(tmp_path, monkeypatch) -> None:
    mgr = engine.CamillaDSPManager(config_path=tmp_path / "camilladsp.yml")
    off = HydraConfig()
    on = _cfg()
    monkeypatch.setattr(cdsp, "_config_provider", lambda: off)
    assert "mixers" not in yaml.safe_load(mgr.render_cdsp_template(off.audio, off.volume))
    monkeypatch.setattr(cdsp, "_config_provider", lambda: on)
    tpl = mgr.render_cdsp_template(on.audio, on.volume)
    assert "$samplerate$" not in tpl or "capture_samplerate: $samplerate$" in tpl
    assert m.MIXER in yaml.safe_load(tpl.replace("$", ""))["mixers"]
    launched = {}
    monkeypatch.setattr(mgr, "_launch_camilla_process", lambda data, *a, **k: launched.setdefault("data", data) or True)
    monkeypatch.setattr(engine, "write_output_pcm_conf", lambda *a, **k: None)
    mgr.start_bridge(on.audio, on.volume, capture_device="hw:3,0", capture_rate=48000)
    assert launched["data"]["devices"]["capture"]["device"] == "hw:3,0"
    assert sorted(x["dest"] for x in launched["data"]["mixers"][m.MIXER]["mapping"]) == [2, 3, 4, 5]


def test_live_eq_swap_is_refused_in_multichannel(monkeypatch) -> None:
    import asyncio

    on = _cfg()
    monkeypatch.setattr(cdsp, "_config_provider", lambda: on)
    with pytest.raises(engine.HotSwapError):
        asyncio.run(engine.CamillaDSPManager().swap_dsp_config_live(on.audio, on.volume, on.eq))


def test_pipeline_always_needs_dsp_in_multichannel(monkeypatch) -> None:
    from app.audio.pipeline import AudioPipelineManager

    off = HydraConfig()
    monkeypatch.setattr(cdsp, "_config_provider", lambda: off)
    assert AudioPipelineManager.requires_dsp(off.audio, off.volume) is False
    on = _cfg(outputs=[{"id": "bus1", "volume": {"mode": "hardware"}}])
    monkeypatch.setattr(cdsp, "_config_provider", lambda: on)
    assert AudioPipelineManager.requires_dsp(on.audio, on.volume) is True


# ------------------------------------------------------------------ runtime


@pytest.fixture(autouse=True)
def _no_tee_plugin(monkeypatch):
    """The loopback path, unless a test asks for the tee plugin (which would be compiled here)."""
    monkeypatch.setattr(cdsp, "build_tee_plugin", lambda *_a, **_k: (None, "not in tests"))


class FakeSender:
    made: ClassVar[list] = []

    def __init__(self) -> None:
        self.started = None
        self.stopped = False
        FakeSender.made.append(self)

    def start(self, stream, ptp, capture, origin, gm, stream_name="", **extra):
        self.extra = extra
        self.started = (stream.aes67_multicast_group, stream.aes67_port, stream.aes67_sample_rate, capture, stream_name)
        return True

    def stop(self) -> None:
        self.stopped = True

    def get_status(self) -> dict:
        return {"running": not self.stopped}


def test_bus_senders_follow_the_settings() -> None:
    FakeSender.made = []
    senders = BusSenders(factory=FakeSender)
    senders.sync(_cfg())
    assert FakeSender.made[0].started == ("239.69.30.4", 5004, 96000, "hw:Loopback,1,2", "Hydra Sound Rear node")
    senders.sync(_cfg())  # unchanged: not restarted
    assert len(FakeSender.made) == 1
    moved = _cfg(outputs=[{"id": "bus1"}, {"id": "bus4", "transport": "aes67", "aes67_multicast_group": "239.69.30.9"}])
    senders.sync(moved)
    assert FakeSender.made[0].stopped and FakeSender.made[1].started[0] == "239.69.30.9"
    senders.sync(HydraConfig())  # multichannel off: everything stops
    assert FakeSender.made[1].stopped and senders.status() == {}


def test_loopback_clock_conf(tmp_path) -> None:
    conf = tmp_path / "hydra-aloop.conf"
    param = tmp_path / "timer_source"
    param.write_text("\n")
    st = ensure_loopback_clock(_cfg(), conf_path=conf, param_path=param)
    assert st == {"needed": True, "configured": True, "active": "", "reboot_needed": True}
    assert "timer_source=DigifaceUSB" in conf.read_text()
    param.write_text("DigifaceUSB\n")
    assert ensure_loopback_clock(_cfg(), conf_path=conf, param_path=param)["reboot_needed"] is False
    assert ensure_loopback_clock(_cfg(outputs=[{"id": "bus1"}]), conf_path=conf, param_path=param)["needed"] is False


# ------------------------------------------------------------------ API


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr("app.audio.multichannel_runtime.AES67Transmitter", FakeSender)
    from app.main import app

    with TestClient(app) as c:
        yield c
    cdsp.set_config_provider(None)


def _body(**mc) -> dict:
    return {
        "multichannel": {"enabled": True, "device_id": DEV, "clock_source": "input_a", "input_a_rate": 48000, "matrix": {"input_a": ["bus1", "bus2"], "input_b": ["bus2"]}, **mc},
        "buses": [{"id": "bus1", "name": "Main"}, {"id": "bus2", "name": "Subs", "channel_offset": 2, "trim_db": -6}],
    }


def test_api_off_by_default(client) -> None:
    g = client.get("/api/v2/multichannel").json()
    assert g["settings"]["enabled"] is False and [b["id"] for b in g["buses"]] == ["bus1"]
    assert "device" not in g["buses"][0]


def test_api_check_and_apply(client) -> None:
    bad = _body()
    bad["buses"][1]["channel_offset"] = 0
    r = client.post("/api/v2/multichannel/check", json=bad).json()
    assert r["ok"] is False and any("both use channel" in p for p in r["problems"])
    assert client.put("/api/v2/multichannel", json=bad).status_code == 422
    r = client.post("/api/v2/multichannel/check", json=_body()).json()
    assert r["ok"] is True and r["summary"]["total_channels"] == 8
    res = client.post("/api/v2/apply", json={"sections": [{"section": "multichannel", "payload": _body()}]}).json()
    assert res["ok"] is True
    cfg = client.get("/api/v2/config").json()
    assert cfg["multichannel"]["enabled"] is True and cfg["outputs"][1]["trim_db"] == -6
    assert client.get("/api/status").json()["dsp_active"] is True
    yml = client.get("/api/v2/multichannel/camilladsp.yml?input=input_b").text
    assert "hydra_matrix" in yml and "bus2_trim" in yml


def test_api_keeps_bus1_device_volume_and_eq(client) -> None:
    client.put("/api/config/volume", json={**client.get("/api/config").json()["volume"], "mode": "software"})
    body = _body()
    body["buses"][0].update({"eq_enabled": True, "eq_preset_id": "nope"})  # ignored for bus1
    client.put("/api/v2/multichannel", json=body)
    bus1 = client.get("/api/v2/config").json()["outputs"][0]
    assert bus1["volume"]["mode"] == "software" and bus1["eq_enabled"] is False


def test_api_turning_off_returns_to_one_output(client) -> None:
    client.put("/api/v2/multichannel", json=_body())
    off = _body(enabled=False)
    assert client.put("/api/v2/multichannel", json=off).json()["ok"] is True
    assert client.get("/api/status").json()["dsp_active"] is False
    assert len(client.get("/api/v2/config").json()["outputs"]) == 2  # kept for next time


# ------------------------------------------------------------------ active crossover + tweeter protection

TW_HP = {"enabled": True, "kind": "LinkwitzRiley", "order": 4, "freq": 2200}
WF_LP = {"enabled": True, "kind": "LinkwitzRiley", "order": 4, "freq": 2200}


def _xo_cfg(tweeter: dict | None = None, woofer: dict | None = None, **mc) -> HydraConfig:
    return HydraConfig.model_validate(
        {
            "outputs": [
                {"id": "bus1", "name": "Tweeters", "crossover_role": "tweeter", **({"xo_highpass": TW_HP} if tweeter is None else tweeter)},
                {"id": "bus2", "name": "Woofers", "channel_offset": 2, "crossover_role": "woofer", **({"xo_lowpass": WF_LP} if woofer is None else woofer)},
            ],
            "multichannel": {"enabled": True, "device_id": DEV, "matrix": {"input_a": ["bus1", "bus2"], "input_b": ["bus1", "bus2"]}, **mc},
        }
    )


def _dests(c: dict) -> list[int]:
    return sorted(x["dest"] for x in c["mixers"][m.MIXER]["mapping"])


def test_crossover_filters_are_camilladsp_biquadcombos_first_on_each_bus() -> None:
    c = m.build_multichannel_camilladsp_config(_xo_cfg(), "input_b", capture_rate=48000, capture_device="hw:3,0", bridge=True)
    assert c["filters"]["bus1_xo_hp"] == {"type": "BiquadCombo", "parameters": {"type": "LinkwitzRileyHighpass", "freq": 2200.0, "order": 4}}
    assert c["filters"]["bus2_xo_lp"]["parameters"]["type"] == "LinkwitzRileyLowpass"
    steps = [s for s in c["pipeline"] if s["type"] == "Filter" and s["channels"] == [0, 1]]
    assert steps[0]["names"] == ["bus1_xo_hp"]  # straight after the mixer
    assert _dests(c) == [0, 1, 2, 3]
    assert m.crossover_safety(_xo_cfg()) == []


def test_crossover_order_rules() -> None:
    with pytest.raises(ValueError):
        _xo_cfg(tweeter={"xo_highpass": {**TW_HP, "order": 3}})
    bw3 = _xo_cfg(tweeter={"xo_highpass": {**TW_HP, "kind": "Butterworth", "order": 3}})
    assert m.build_multichannel_camilladsp_config(bw3, "input_a", use_alsa_cdsp=True)["filters"]["bus1_xo_hp"]["parameters"]["order"] == 3
    crossed = _xo_cfg(woofer={"xo_lowpass": WF_LP, "xo_highpass": {**TW_HP, "freq": 3000}})
    assert any("must be below the low-pass" in p for p in m.problems(crossed))


@pytest.mark.parametrize(
    "tweeter,reason",
    [
        ({}, "no high-pass filter"),
        ({"xo_highpass": {**TW_HP, "enabled": False}}, "no high-pass filter"),
        ({"xo_highpass": {**TW_HP, "freq": 300}}, "below 500 Hz"),
        ({"xo_lowpass": {**WF_LP, "freq": 15000}}, "no high-pass filter"),  # a low-pass does not protect a tweeter
    ],
)
def test_tweeter_without_highpass_gets_no_audio(tweeter, reason) -> None:
    cfg = _xo_cfg(tweeter=tweeter)
    (s,) = m.crossover_safety(cfg)
    assert s["bus_id"] == "bus1" and s["role"] == "tweeter" and reason in s["reason"]
    for c in (
        m.build_multichannel_camilladsp_config(cfg, "input_a", use_alsa_cdsp=True),
        m.build_multichannel_camilladsp_config(cfg, "input_a", capture_rate=44100),
        m.build_multichannel_camilladsp_config(cfg, "input_b", capture_rate=48000, capture_device="hw:3,0", bridge=True),
    ):
        assert _dests(c) == [2, 3]  # the tweeter channels are not fed at all
        assert not [k for k in c["filters"] if k.startswith("bus1_")]


def test_other_crossover_buses_need_a_crossover_filter() -> None:
    cfg = _xo_cfg(woofer={})
    (s,) = m.crossover_safety(cfg)
    assert s["bus_id"] == "bus2" and s["reason"] == "no crossover filter"
    assert _dests(m.build_multichannel_camilladsp_config(cfg, "input_a", use_alsa_cdsp=True)) == [0, 1]
    # buses outside a crossover are never blocked
    plain = HydraConfig.model_validate({"outputs": [{"id": "bus1"}], "multichannel": {"enabled": True, "device_id": DEV}})
    assert m.crossover_safety(plain) == []


def test_protection_is_logged_as_an_error_when_a_config_is_built(caplog, monkeypatch) -> None:
    import logging

    cfg = _xo_cfg(tweeter={})
    monkeypatch.setattr(cdsp, "_config_provider", lambda: cfg)
    caplog.set_level(logging.ERROR, logger="app.audio.camilladsp")
    engine.CamillaDSPManager().render_cdsp_template(cfg.audio, cfg.volume)
    assert any("Crossover protection: Tweeters (tweeter) is MUTED: no high-pass filter" in r.getMessage() for r in caplog.records)


def _xo_body(tweeter: dict | None = None, enabled: bool = True) -> dict:
    return {
        "multichannel": {"enabled": enabled, "device_id": DEV, "matrix": {"input_a": ["bus1", "bus2"], "input_b": ["bus1", "bus2"]}},
        "buses": [
            {"id": "bus1", "name": "Tweeters", "crossover_role": "tweeter", "muted": False, **(tweeter if tweeter is not None else {"xo_highpass": TW_HP})},
            {"id": "bus2", "name": "Woofers", "channel_offset": 2, "crossover_role": "woofer", "muted": False, "xo_lowpass": WF_LP},
        ],
    }


def test_api_joining_a_crossover_starts_muted_then_unmutes(client) -> None:
    r = client.put("/api/v2/multichannel", json=_xo_body()).json()
    outs = client.get("/api/v2/config").json()["outputs"]
    assert [o["muted"] for o in outs] == [True, True]  # client said unmuted: still muted on joining
    assert r["crossover_safety"] == []
    client.put("/api/v2/multichannel", json=_xo_body())  # second save: the user's unmute holds
    assert [o["muted"] for o in client.get("/api/v2/config").json()["outputs"]] == [False, False]


def test_api_reports_protection_in_status_and_reply(client) -> None:
    r = client.put("/api/v2/multichannel", json=_xo_body(tweeter={})).json()
    assert r["ok"] is True and r["crossover_safety"][0]["reason"] == "no high-pass filter"
    st = client.get("/api/status").json()
    assert st["crossover_safety"][0]["bus_id"] == "bus1"
    chk = client.post("/api/v2/multichannel/check", json=_xo_body(tweeter={})).json()
    assert chk["summary"]["crossover_safety"][0]["name"] == "Tweeters"
    yml = client.get("/api/v2/multichannel/camilladsp.yml?input=input_a").text
    assert "bus1_xo_hp" not in yml and "bus2_xo_lp" in yml


def test_api_refuses_turning_multichannel_off_with_crossover_buses(client) -> None:
    client.put("/api/v2/multichannel", json=_xo_body())
    res = client.put("/api/v2/multichannel", json=_xo_body(enabled=False))
    assert res.status_code == 422 and "remove their crossover roles" in json.dumps(res.json())
    assert client.get("/api/v2/config").json()["multichannel"]["enabled"] is True
    body = _xo_body(enabled=False)
    for b in body["buses"]:
        b["crossover_role"] = "none"
    assert client.put("/api/v2/multichannel", json=body).status_code == 200


# ------------------------------------------------------------------ test signals with a crossover


def test_test_signal_routing_describes_every_bus() -> None:
    cfg = _xo_cfg(woofer={})  # woofer has no filter yet -> protected
    cfg.outputs[0].muted = False
    r = {x["bus_id"]: x for x in m.test_signal_routing(cfg)}
    assert r["bus1"]["state"] == "plays" and r["bus1"]["filters"] == ["high-pass LR4 2200 Hz"] and r["bus1"]["where"] == "ch 1\u20132"
    assert r["bus2"]["state"] == "protected" and "no crossover filter" in r["bus2"]["detail"]
    cfg.outputs[0].muted = True
    assert m.test_signal_routing(cfg)[0]["state"] == "muted"
    cfg.multichannel.matrix["input_a"] = ["bus2"]
    assert m.test_signal_routing(cfg)[0]["state"] == "not_routed"
    assert m.summary(cfg)["test_signal_routing"]  # shown only when a crossover exists
    assert m.summary(_cfg())["test_signal_routing"] == []


def test_test_signals_go_through_camilladsp_with_a_crossover(client, monkeypatch, caplog) -> None:
    import logging

    client.put("/api/v2/multichannel", json=_xo_body())
    caplog.set_level(logging.INFO, logger="app.api.routes")
    client.post("/api/audio/test-tone", json={"mode": "sine", "freq_hz": 100})
    msgs = " ".join(r.getMessage() for r in caplog.records)
    assert "Test signal with crossover loaded, through CamillaDSP" in msgs
    assert "Tweeters [tweeter] ch 1" in msgs and "high-pass LR4 2200 Hz" in msgs
    # the player is aimed at the CamillaDSP path, never at the multichannel device
    assert not any("DigifaceUSB" in r.getMessage() and "aplay" in r.getMessage() for r in caplog.records)


def test_test_signals_blocked_if_crossover_without_processing(tmp_path, monkeypatch) -> None:
    from app.main import app

    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "outputs": [{"id": "bus1", "name": "Tweeters", "crossover_role": "tweeter", "xo_highpass": TW_HP}],
                "multichannel": {"enabled": False, "device_id": DEV},
            }
        )
    )
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(path))
    with TestClient(app) as c:
        r = c.post("/api/audio/test-tone", json={"mode": "sine", "freq_hz": 100})
    cdsp.set_config_provider(None)
    assert r.status_code == 409 and "unfiltered" in r.json()["detail"]


SCARLETT_MODES = [(18, {44100, 48000}), (14, {88200, 96000}), (10, {176400, 192000})]


def _warnings(cfg, **kwargs) -> dict[str, str]:
    return {w["text"]: w["level"] for w in m.setup_warnings(cfg, **kwargs)}


def test_setup_warnings_off_means_none() -> None:
    cfg = _cfg()
    cfg.multichannel.enabled = False
    assert m.setup_warnings(cfg, present=False) == []


def test_setup_warnings_channel_count_the_device_cannot_open() -> None:
    cfg = _cfg()
    cfg.multichannel.device_channels = 8
    found = _warnings(cfg, modes=[(2, {44100, 48000, 96000})])
    assert [lvl for t, lvl in found.items() if "nothing can play" in t] == ["error"]


def test_setup_warnings_some_rates_will_not_play() -> None:
    cfg = _cfg()
    cfg.multichannel.clock_source = "follow_active"
    cfg.multichannel.device_channels = 18
    found = _warnings(cfg, modes=SCARLETT_MODES)
    assert any(t.startswith("Music at 88.2/96/176.4/192 kHz will not play") and lvl == "warn" for t, lvl in found.items())


def test_setup_warnings_fixed_rate_with_the_wrong_channel_count() -> None:
    cfg = _cfg()
    cfg.multichannel.clock_source = "input_a"
    cfg.multichannel.input_a_rate = 96000
    cfg.multichannel.device_channels = 18
    found = _warnings(cfg, modes=SCARLETT_MODES)
    assert any("Set Device channels to 14" in t and lvl == "error" for t, lvl in found.items())


def test_setup_warnings_streaming_not_routed_and_missing_device() -> None:
    cfg = _cfg()
    cfg.multichannel.matrix = {"input_a": [], "input_b": ["bus1"]}
    cfg.multichannel.device_id = "hw:9,0"
    found = _warnings(cfg, present=False)
    assert sum(lvl == "error" for lvl in found.values()) == 2


def _dba_cfg(monkeypatch, plugin=True, **over) -> HydraConfig:
    """A DBA Master with an active crossover: tweeter, woofer (FIR-free), subwoofer, no AES67 bus."""
    if plugin:
        monkeypatch.setattr(cdsp, "build_tee_plugin", lambda *_a, **_k: ("/x/tee.so", ""))
    xo = {"enabled": True, "freq": 2000}
    cfg = _cfg(
        outputs=[
            {"id": "bus1", "name": "Tweeters", "volume": {"mode": "software"}, "crossover_role": "tweeter", "xo_highpass": xo},
            {"id": "bus2", "name": "Woofers", "channel_offset": 2, "crossover_role": "woofer", "xo_lowpass": xo},
            {"id": "bus3", "name": "Subs", "channel_offset": 4, "crossover_role": "subwoofer", "xo_lowpass": {"enabled": True, "freq": 80}, "eq_enabled": True, "eq_preset_id": "peq"},
        ]
    )
    cfg.multichannel.matrix = {"input_a": ["bus1", "bus2", "bus3"], "input_b": ["bus1", "bus2", "bus3"]}
    cfg.system.node_role = "master"
    cfg.ptp.enabled = True
    cfg.dba.enabled = True
    for k, v in over.items():
        setattr(cfg.multichannel, k, v)
    return cfg


def _steps_on(c: dict, channel: int) -> list[str]:
    return [n for s in c["pipeline"] if s["type"] == "Filter" and channel in s["channels"] for n in s["names"]]


def test_rear_dba_gets_the_whole_signal_beside_a_crossover(monkeypatch) -> None:
    cfg = _dba_cfg(monkeypatch)
    c = m.build_multichannel_camilladsp_config(cfg, "input_a", use_alsa_cdsp=True)
    assert c["devices"]["playback"]["channels"] == 10 and c["devices"]["playback"]["device"] == "hydra_out"
    fed = {e["dest"]: e["sources"][0]["channel"] for e in c["mixers"][m.MIXER]["mapping"]}
    assert fed[8] == 0 and fed[9] == 1
    steps = _steps_on(c, 8)
    assert not any("xo_" in n for n in steps)  # before the crossover
    assert any(n.startswith("dba_eq_band") for n in steps)  # the subwoofer output's Room EQ
    assert steps[-1] == "master_volume" or "master_volume" in steps
    pcm = m.render_output_pcm(cfg, "/x/tee.so")
    assert "slave_channels 8" in pcm and f'0 "{cdsp.DBA_TEE_SOCKET}"' in pcm
    assert m.dba_feed(cfg) == {"wanted": True, "active": True, "reason": ""}
    assert not any("rear DBA" in t for t in _warnings(cfg))


def test_rear_dba_feed_comes_after_the_aes67_outputs(monkeypatch) -> None:
    cfg = _dba_cfg(monkeypatch)
    cfg.outputs.append(cfg.outputs[2].model_copy(update={"id": "bus4", "name": "HSU", "transport": "aes67", "aes67_multicast_group": "239.69.30.4"}))
    slots, total = m.layout(cfg)
    assert slots[-1].channels == (8, 9) and total == 12
    pcm = m.render_output_pcm(cfg, "/x/tee.so")
    assert f'0 "{m.tee_socket("bus4")}"' in pcm and f'1 "{cdsp.DBA_TEE_SOCKET}"' in pcm


def test_rear_dba_waits_for_a_fir_like_the_other_outputs(monkeypatch) -> None:
    cfg = _dba_cfg(monkeypatch)
    cfg.outputs[1].eq_enabled, cfg.outputs[1].eq_preset_id = True, "fir"
    c = m.build_multichannel_camilladsp_config(cfg, "input_a", use_alsa_cdsp=True)
    assert c["filters"]["dba_delay"]["parameters"]["delay"] == c["filters"]["bus3_delay"]["parameters"]["delay"] > 300
    cfg.outputs[2].eq_preset_id, cfg.outputs[1].eq_enabled = "fir", False  # the FIR on the reference output itself
    c = m.build_multichannel_camilladsp_config(cfg, "input_a", use_alsa_cdsp=True)
    assert "dba_delay" not in c["filters"] and "dba_eq_fir_l" in c["filters"]  # it runs the same FIR instead


def _write_impulse(path, taps: int, peak: int, rate: int = 96000) -> None:
    data = [0.0] * taps
    data[peak] = 0.9
    with open(path, "wb") as fh:
        body = struct.pack(f"<{taps}f", *data)
        fh.write(b"RIFF" + struct.pack("<I", 36 + len(body)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 3, 1, rate, rate * 4, 4, 32))
        fh.write(b"data" + struct.pack("<I", len(body)) + body)


def test_every_bus_waits_for_the_slowest_measured_fir(monkeypatch, tmp_path) -> None:
    cfg = _dba_cfg(monkeypatch)
    presets = []
    for pid, taps, peak in (("mixed", 65536, 8160), ("short", 4096, 1920)):  # 85 ms (not taps / 2) and 20 ms
        _write_impulse(tmp_path / f"{pid}.wav", taps, peak)
        path = str(tmp_path / f"{pid}.wav")
        presets.append({"id": pid, "name": pid, "source_type": "rephase_fir", "left_impulse_path": path, "right_impulse_path": path, "impulse_taps": taps, "impulse_sample_rate": 96000})
    data = cfg.model_dump()
    data["eq_presets"] += presets
    cfg = HydraConfig.model_validate(data)
    for bus, pid in ((cfg.outputs[0], "short"), (cfg.outputs[1], "mixed")):
        bus.eq_enabled, bus.eq_preset_id = True, pid
    assert m.problems(cfg) == []
    f = m.build_multichannel_camilladsp_config(cfg, "input_a", use_alsa_cdsp=True)["filters"]
    assert f["bus1_delay"]["parameters"]["delay"] == 65.0  # tweeters: 85 - 20
    assert "bus2_delay" not in f  # woofers: the slowest FIR
    assert f["bus3_delay"]["parameters"]["delay"] == f["dba_delay"]["parameters"]["delay"] == 85.0
    cfg.outputs[0].eq_preset_id = "mixed"  # one FIR for the whole speaker
    f = m.build_multichannel_camilladsp_config(cfg, "input_a", use_alsa_cdsp=True)["filters"]
    assert "bus1_delay" not in f and {"bus1_eq_fir_l", "bus1_eq_fir_r", "bus2_eq_fir_l", "bus2_eq_fir_r"} <= set(f)


@pytest.mark.parametrize("over", [{"clock_source": "follow_active"}, {"input_a_rate": 48000}])
def test_no_rear_dba_feed_at_another_rate(monkeypatch, over) -> None:
    cfg = _dba_cfg(monkeypatch, **over)
    assert not m.dba_tap_active(cfg) and m.layout(cfg)[1] == 8
    assert m.build_multichannel_camilladsp_config(cfg, "input_a", capture_rate=48000)["devices"]["playback"]["device"] == DEV
    assert any("rear DBA subwoofers get no audio" in t and "96 kHz" in t for t in _warnings(cfg))


def test_no_rear_dba_feed_without_the_plugin_or_when_switched_off(monkeypatch) -> None:
    cfg = _dba_cfg(monkeypatch, plugin=False)
    assert m.layout(cfg)[1] == 8 and m.render_output_pcm(cfg) == ""
    assert any("rear DBA subwoofers get no audio" in t for t in _warnings(cfg))
    cfg = _dba_cfg(monkeypatch)
    cfg.dba.rear_output_enabled = False  # e.g. the Home Theater profile
    assert m.layout(cfg)[1] == 8 and not any("rear DBA" in t for t in _warnings(cfg))


def test_dba_sender_reports_the_multichannel_dac(monkeypatch) -> None:
    from app.renderers.aes67_tx import AES67Transmitter

    cfg = _dba_cfg(monkeypatch)
    cdsp.set_config_provider(lambda: cfg)
    try:
        assert AES67Transmitter()._front_dac() == DEV
    finally:
        cdsp.set_config_provider(None)


def test_channel_count_follows_when_the_plugin_cannot_open(monkeypatch, tmp_path) -> None:
    cfg = _dba_cfg(monkeypatch)
    cdsp.set_config_provider(lambda: cfg)
    monkeypatch.setattr(cdsp, "mc_tee_failure", "")
    monkeypatch.setattr(cdsp, "_mc_tee_tested", "")
    monkeypatch.setattr(cdsp, "_probe_pcm", lambda dev, *_a, **_k: "no such plugin" if dev == "hydra_out" else "")
    try:
        mgr = engine.CamillaDSPManager(tmp_path / "camilladsp.yml")
        mgr.configure_alsa_cdsp(cfg.audio, cfg.volume, tmp_path / "asound.conf", eq_cfg=cfg.eq)
        text = mgr.template_path.read_text()
        assert "channels: 8" in text and DEV in text and "hydra_out" not in text
        assert "hydra_out" not in (tmp_path / "asound.conf").read_text()
    finally:
        cdsp.set_config_provider(None)


def test_an_unplugged_device_does_not_switch_the_plugin_off(monkeypatch, tmp_path) -> None:
    cfg = _dba_cfg(monkeypatch)
    cdsp.set_config_provider(lambda: cfg)
    monkeypatch.setattr(cdsp, "mc_tee_failure", "")
    monkeypatch.setattr(cdsp, "_mc_tee_tested", "")
    monkeypatch.setattr(cdsp, "_probe_pcm", lambda *_a, **_k: "no such device")
    try:
        engine.write_output_pcm_conf(tmp_path / "asound.conf")
        assert cdsp.mc_tee_failure == "" and cdsp._mc_tee_tested == "" and m.dba_tap_active(cfg)
    finally:
        cdsp.set_config_provider(None)


def test_probe_playback_device(tmp_path) -> None:
    from app.audio.alsa import probe_playback_device

    card = tmp_path / "card4"
    card.mkdir()
    (card / "stream0").write_text(
        "Playback:\n  Interface 1\n    Channels: 18\n    Rates: 44100, 48000\nCapture:\n  Channels: 2\n    Rates: 96000\n",
        encoding="utf-8",
    )
    assert probe_playback_device("hw:4,0", proc=tmp_path) == (True, [(18, {44100, 48000})])
    assert probe_playback_device("hw:7,0", proc=tmp_path) == (False, [])
    assert probe_playback_device("default", proc=tmp_path) == (True, [])


# ------------------------------------------------------------------ fast AES67 feed


def test_fast_feed_replaces_the_loopback(monkeypatch, tmp_path) -> None:
    from pathlib import Path

    plugin = Path("/etc/hydrasound/native/tee.so")
    monkeypatch.setattr(cdsp, "build_tee_plugin", lambda *_a, **_k: (plugin, ""))
    monkeypatch.setattr(cdsp, "mc_tee_failure", "")
    cfg = _cfg()
    pcm = m.render_output_pcm(cfg, plugin)
    assert "type hydratee" in pcm and "Loopback" not in pcm
    assert f"slave_channels {cfg.multichannel.device_channels}" in pcm
    assert f'0 "{m.tee_socket("bus4")}"' in pcm
    FakeSender.made = []
    BusSenders(factory=FakeSender).sync(cfg)
    assert FakeSender.made[0].started[3] == "tee"
    assert FakeSender.made[0].extra["dac_device"] == DEV
    assert FakeSender.made[0].extra["tee_socket"] == m.tee_socket("bus4")
    # No loopback, so no loopback clock and no reboot; the old setting is taken away.
    conf = tmp_path / "hydra-aloop.conf"
    conf.write_text(m.loopback_timer_conf(cfg))
    st = ensure_loopback_clock(cfg, conf_path=conf, param_path=tmp_path / "none")
    assert st["needed"] is False and st["reboot_needed"] is False and not conf.exists()


def test_fast_feed_falls_back_when_it_cannot_be_opened(monkeypatch, tmp_path) -> None:
    from pathlib import Path

    monkeypatch.setattr(cdsp, "build_tee_plugin", lambda *_a, **_k: (Path("/x/tee.so"), ""))
    monkeypatch.setattr(cdsp, "mc_tee_failure", "")
    monkeypatch.setattr(cdsp, "_mc_tee_tested", "")
    monkeypatch.setattr(cdsp, "_config_provider", _cfg)
    monkeypatch.setattr(cdsp, "_probe_pcm", lambda dev, *_a, **_k: "cannot open" if dev == "hydra_out" else "")
    conf = tmp_path / "asound.conf"
    engine.write_output_pcm_conf(conf, "# head\n")
    assert "type multi" in conf.read_text() and "hydratee" not in conf.read_text()
    assert cdsp.multichannel_tee_plugin(_cfg()) is None


def test_ptp_role_follows_what_the_box_does() -> None:
    from app.network.ptp import wanted_role

    cfg = HydraConfig()
    assert wanted_role(cfg) == "standalone"
    cfg.renderers.aes67.enabled = cfg.renderers.aes67.sub_receiver = True
    assert wanted_role(cfg) == "slave_dba"
    assert wanted_role(_cfg()) == "master"  # it feeds a remote output
    dba = _cfg()
    dba.system.node_role = "master"
    dba.ptp.enabled = False
    assert wanted_role(dba) == "standalone"  # a DBA box follows its PTP switch
    dba.ptp.enabled = True
    assert wanted_role(dba) == "master"
    standalone = HydraConfig()
    standalone.ptp.follow_grandmaster = True
    assert wanted_role(standalone) == "standalone"  # needs PTP enabled
    standalone.ptp.enabled = True
    assert wanted_role(standalone) == "slave_dba"


def test_a_boosting_preset_does_not_change_the_balance_between_buses(monkeypatch) -> None:
    cfg = _dba_cfg(monkeypatch)
    data = cfg.model_dump()
    data["eq_presets"].append({"id": "boost", "name": "Boost", "bands": [{"type": "Peaking", "freq": 40, "gain": 6, "q": 1}]})
    cfg = HydraConfig.model_validate(data)
    cfg.outputs[1].eq_enabled, cfg.outputs[1].eq_preset_id = True, "boost"
    c = m.build_multichannel_camilladsp_config(cfg, "input_a", use_alsa_cdsp=True)

    def level(channel: int) -> float:
        return round(sum(c["filters"][n]["parameters"]["gain"] for n in _steps_on(c, channel) if c["filters"][n]["type"] == "Gain"), 2)

    assert level(0) == level(2) == level(4) == level(8) <= -6.1
