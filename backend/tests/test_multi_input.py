"""Line input from a many-channel interface, the CPU reading, and the latency test script."""

import importlib.util
from pathlib import Path

import numpy as np
import pytest
from app.api import web_sound
from app.audio import alsa, camilladsp, multichannel
from app.config import AudioOutputConfig, HydraConfig, VolumeConfig
from app.renderers.usb_input import first_channels

STREAM = """
  Interface 2
    Altset 1
    Format: S32_LE
    Channels: 18
    Rates: 44100, 48000
  Interface 2
    Altset 2
    Format: S32_LE
    Channels: 14
    Rates: 88200, 96000
"""


def test_channel_count_follows_the_rate() -> None:
    assert alsa._stream_channels(STREAM, 48000) == [18]
    assert alsa._stream_channels(STREAM, 96000) == [14]
    assert alsa._stream_channels("Channels: 2\n Rates: 8000 - 96000 (continuous)", 48000) == [2]
    assert alsa.capture_channels("hw:CARD=Nothing,DEV=0", 48000) == 2
    assert alsa.capture_channels("default", 48000) == 2


def test_the_first_two_channels_are_passed_on() -> None:
    frames = np.arange(3 * 14, dtype=np.int32).reshape(3, 14)
    out = np.frombuffer(first_channels(frames.tobytes(), 4, 14, 2), np.int32)
    assert out.tolist() == [0, 1, 14, 15, 28, 29]


def test_the_bridge_records_all_channels_and_takes_inputs_1_and_2(monkeypatch) -> None:
    monkeypatch.setattr(camilladsp, "capture_channels", lambda dev, rate: 14)
    c = camilladsp.build_camilladsp_bridge_config(
        AudioOutputConfig(device_id="hw:0,0"), VolumeConfig(mode="software"), "hw:CARD=Gen,DEV=0", capture_rate=96000
    )
    assert c["devices"]["capture"]["channels"] == 14
    assert c["pipeline"][0] == {"type": "Mixer", "name": "input_pair"}
    assert c["mixers"]["input_pair"]["channels"] == {"in": 14, "out": 2}
    cfg = HydraConfig.model_validate({"multichannel": {"enabled": True, "device_id": "hw:4,0"}})
    m = multichannel.build_multichannel_camilladsp_config(
        cfg, "input_b", capture_rate=96000, capture_device="hw:CARD=Gen,DEV=0", bridge=True, capture_channel_count=14
    )
    assert m["devices"]["capture"]["channels"] == m["mixers"][multichannel.MIXER]["channels"]["in"] == 14


def test_cpu_reading_ignores_calls_milliseconds_apart(monkeypatch) -> None:
    ticks = [(0, 0)]

    class Stat:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def readline(self):
            total, idle = ticks[-1]
            return f"cpu  {total - idle} 0 0 {idle} 0\n"

    monkeypatch.setattr("builtins.open", lambda *_a, **_k: Stat())
    monkeypatch.setattr(web_sound, "_proc_stat_prev", None)
    monkeypatch.setattr(web_sound, "_cpu_last", None)
    ticks.append((10_000, 9_000))
    web_sound._read_private_cpu_percent()
    ticks.append((20_000, 18_000))
    assert web_sound._read_private_cpu_percent() == 10.0
    ticks.append((20_003, 18_000))  # three busy ticks right after: not "100 %"
    assert web_sound._read_private_cpu_percent() == 10.0


def test_latency_script_finds_the_delay() -> None:
    path = Path(__file__).resolve().parents[2] / "scripts" / "latency_test.py"
    spec = importlib.util.spec_from_file_location("latency_test", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    out, shift = script.stimulus(-20), script.RATE // 10
    rec = np.zeros_like(out)
    rec[shift:, 1] = out[:-shift, 0]
    ms, peak, channel, lost = script.analyse(rec)
    assert (round(ms, 2), channel, lost) == (100.0, 1, 0) and -21 < peak < -19
    # The first chirp is lost and only a faint early echo of it is there: noted, not a failure.
    second = int(1.5 * script.RATE)
    rec[:second, 1] = 0
    rec[48:second, 1] = out[: second - 48, 0] // 30000
    ms, _peak, _channel, lost = script.analyse(rec)
    assert (round(ms, 2), lost) == (100.0, 1)
    rec[: 4 * script.RATE] = 0
    with pytest.raises(RuntimeError, match="did not come back"):
        script.analyse(rec)
