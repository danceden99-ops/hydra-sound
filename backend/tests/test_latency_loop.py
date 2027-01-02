"""The Latency Test with a 16i16: the real CamillaDSP on a simulated sound card that runs in real time."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import dsp_systems as systems
import loop_sim
import measure_sim as sim
import numpy as np
import pytest
from app.audio import camilladsp as cdsp
from app.audio import multichannel as mc
from app.system import dsp_check, latency_loop, latency_steps, loop_unit

needs_sound = pytest.mark.skipif(
    not (sim.CAMILLA and shutil.which("gcc") and Path("/usr/include/alsa/pcm_external.h").exists()), reason="needs camilladsp, gcc and the ALSA headers",
)


@pytest.fixture(scope="session")
def plugin(tmp_path_factory) -> Path:
    lib = tmp_path_factory.mktemp("simcard") / "libasound_module_pcm_simcard.so"
    subprocess.run(["gcc", "-shared", "-fPIC", "-O2", "-DPIC", "-o", str(lib), str(Path(__file__).with_name("simcard.c")), "-lasound"], check=True)
    return lib


@pytest.fixture
def unit_cfg(tmp_path, monkeypatch):
    """The planned system on a simulated 16i16, in Low."""
    loop_sim.Card(monkeypatch, tmp_path)
    monkeypatch.setattr(cdsp, "_config_provider", None)
    monkeypatch.setattr(mc, "dba_tap_active", mc.dba_tap_wanted)
    cfg = systems.two_16i16(tmp_path)
    cfg.audio.latency_mode = "low"
    return cfg


def _job(plugin, do: str, run: dict, route: str) -> dict:
    channels = run["setup"]["devices"]["capture"]["channels"]
    return {
        "do": do, "card": 4, "camilla": sim.CAMILLA, "runs": [run], "pcm": f"type simcard channels {channels}",
        "alsa": f'pcm_type.simcard {{ lib "{plugin}" }}', "env": {"SIM_ROUTE": route},
    }  # fmt: skip


def _measure(plugin, tmp_path, do, run, route) -> dict:
    return latency_loop.Latency(_job(plugin, do, run, route), tmp_path, lambda *_a: None).run()


# ---------------------------------------------------------------- the setup
def test_the_setup_is_the_line_inputs_own_but_for_the_noise(unit_cfg) -> None:
    run = latency_steps.setup(unit_cfg)
    wired = latency_loop.wire(run["setup"], run["ref"], run["line"])
    assert wired["devices"] == run["setup"]["devices"] and wired["devices"]["chunksize"] == 1024
    assert wired["pipeline"][0] == {"type": "Filter", "channels": [run["line"]], "names": ["lat_noise"]}
    assert not any(run["ref"] in s["channels"] for s in wired["pipeline"][1:] if s["type"] == "Filter")  # a plain copy
    before, after = run["setup"]["mixers"]["hydra_matrix"]["mapping"], wired["mixers"]["hydra_matrix"]["mapping"]
    assert [m["dest"] for m in after] == [m["dest"] for m in before] + [run["ref"]]
    assert {s["channel"] for m in after for s in m["sources"]} == {run["line"]}
    unit = loop_unit.find(unit_cfg)
    used = {s.channel - 1 for s in unit.sockets}
    assert run["ref"] not in used and run["ref"] + 1 not in used and run["ref"] + 1 != loop_unit.quiet_channel(unit)


def test_a_channel_in_use_is_refused(unit_cfg) -> None:
    run = latency_steps.setup(unit_cfg)
    with pytest.raises(dsp_check.CheckError, match="in use"):
        latency_loop.wire(run["setup"], 2, 0)


def test_the_delays_that_the_settings_ask_for(unit_cfg) -> None:
    held = latency_loop.set_delays(latency_steps.setup(unit_cfg)["setup"])
    fir = 5000 / 96.0
    assert held[0] == pytest.approx(fir, abs=0.02) and held[2] == pytest.approx(2.4 + fir, abs=0.02)
    assert held[3] == pytest.approx(2.4 + fir + 9.0, abs=0.02)


# ---------------------------------------------------------------- the arithmetic
@pytest.mark.parametrize("ms", [3.0, 22.7, 40.604, 119.3])
def test_the_time_of_a_round(ms) -> None:
    rate, rng = 48000, np.random.default_rng(1)
    lag = round(ms * rate / 1000)
    y = rng.normal(0, 0.01, rate * 6)
    for a in range(lag, len(y), lag):
        b = min(len(y), a + lag)
        y[a:b] += 0.1 * y[a - lag : b - lag]
    found = latency_loop.rounds(y, rate)
    assert all(clear > latency_loop.HEARD for _ms, clear in found)
    assert np.median([m for m, _ in found]) == pytest.approx(lag * 1000 / rate, abs=0.01)
    assert all(clear < latency_loop.HEARD for _ms, clear in latency_loop.rounds(rng.normal(0, 0.01, rate * 6), rate))


@pytest.mark.parametrize("ms", [-2.0, 0.0, 0.31, 12.5])
def test_how_much_later(ms) -> None:
    rate, rng = 96000, np.random.default_rng(2)
    a = rng.normal(0, 0.01, rate * 2)
    f = np.fft.rfftfreq(len(a), 1 / rate)
    b = np.fft.irfft(np.fft.rfft(a) * np.exp(-2j * np.pi * f * ms / 1000), len(a)) * 0.3 + rng.normal(0, 0.0005, len(a))
    got, alike = latency_loop.later(a, b, rate)
    assert got == pytest.approx(ms, abs=0.005) and alike > 0.6
    assert latency_loop.later(a, rng.normal(0, 0.01, len(a)), rate)[1] < 0.05


# ---------------------------------------------------------------- the real thing
@needs_sound
def test_hydra_itself(unit_cfg, plugin, tmp_path) -> None:
    """Nothing but the loop inside: near what the Scarlett Solo measured (40.6 ms with converters), and the outputs as set."""
    run = latency_steps.setup(unit_cfg) | {"id": "own", "name": "x", "starts": 2, "seconds": 5}
    data = _measure(plugin, tmp_path, "inside", run, f"{run['line']}:{run['ref']}:0:1.0")
    assert "error" not in data, data
    r = data["runs"][0]
    assert all(30 < s < 50 for s in r["starts"]), r
    outs = {o["name"]: o for o in r["outputs"]}
    assert len(outs) == 8 and all(abs(o["off_ms"]) < 0.05 for o in outs.values()), outs
    assert outs["SVS right"]["set_ms"] - outs["SVS left"]["set_ms"] == pytest.approx(9.0)


@needs_sound
@pytest.mark.parametrize("extra", [37, 480])
def test_what_a_cable_adds_is_exact_whatever_the_start_was_like(unit_cfg, plugin, tmp_path, extra) -> None:
    run = latency_steps.setup(unit_cfg) | {"id": "own", "name": "x", "seconds": 5}
    data = _measure(plugin, tmp_path, "through", run, f"{run['line']}:{run['ref']}:{extra}:0.5,{run['ref']}:{run['ref']}:0:1.0")
    assert data["extra_ms"] == pytest.approx(extra / 96, abs=0.01), data
    assert data["wander_ms"] < 0.02


@needs_sound
def test_without_a_cable(unit_cfg, plugin, tmp_path) -> None:
    run = latency_steps.setup(unit_cfg) | {"id": "own", "name": "x", "seconds": 4}
    assert "did not come back" in _measure(plugin, tmp_path, "through", run, f"{run['ref']}:{run['ref']}:0:1.0")["cable"]


@needs_sound
def test_a_howl_stops_the_test(unit_cfg, plugin, tmp_path) -> None:
    """Far more gain outside than any cable has."""
    run = latency_steps.setup(unit_cfg) | {"id": "own", "name": "x", "seconds": 20}
    data = _measure(plugin, tmp_path, "through", run, f"{run['line']}:{run['ref']}:5:40.0,{run['ref']}:{run['ref']}:0:1.0")
    assert "too loud" in data["cable"]


@needs_sound
def test_a_setup_that_does_not_start(unit_cfg, plugin, tmp_path) -> None:
    run = latency_steps.setup(unit_cfg) | {"id": "own", "name": "x", "starts": 1, "seconds": 4}
    run["setup"]["devices"]["capture"]["format"] = "S16_LE"
    assert "CamillaDSP stopped" in _measure(plugin, tmp_path, "inside", run, "")["error"]
