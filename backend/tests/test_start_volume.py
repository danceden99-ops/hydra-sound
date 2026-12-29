"""The volume and mute each new CamillaDSP starts with come from Hydra alone (silence overnight, 2026-12-29)."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
import websockets
import yaml
from app.audio import camilladsp
from app.renderers import rear_engine
from app.system.start_volume import put_start_volume

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "camilla_cdsp_config.sh"
BIN = os.environ.get("CAMILLADSP_BIN") or shutil.which("camilladsp")
TEMPLATE = """devices:
  samplerate: $samplerate$
  chunksize: $chunksize$
  capture: {type: Stdin, channels: 2, format: S32_LE}
  playback: {type: File, channels: 2, format: S32_LE, filename: /dev/null}
filters:
  volume:
    type: Volume
    parameters:
      fader: Aux1
      ramp_time: 100
      limit: -10.93
pipeline:
  - {type: Filter, channels: [0, 1], names: [volume]}
"""


@pytest.fixture
def box(tmp_path, monkeypatch):
    (tmp_path / "camilladsp_in.yml").write_text(TEMPLATE)
    manager = camilladsp.CamillaDSPManager(tmp_path / "camilladsp.yml")
    manager._cdsp_mode = True
    return manager


def _prepare_start(box, rate: int = 44100) -> subprocess.CompletedProcess:
    env = {"PATH": "/usr/bin:/bin", "HYDRA_CONFIG_PATH": str(box.config_path.parent / "config.json")}
    return subprocess.run(["bash", str(SCRIPT), "S32LE", str(rate), "2"], check=True, env=env, capture_output=True, text=True)


def _start_state(box) -> tuple:
    data = yaml.safe_load(box.statefile_path.read_text())
    return data["volume"][1], data["mute"][1]


@pytest.mark.parametrize("left_behind", ["", camilladsp._state_text(Path("x"), -39.05, True), None])
def test_what_camilladsp_left_in_its_state_file_does_not_matter(box, left_behind) -> None:
    box.write_start_volume(-39.05, False)
    if left_behind is not None:
        box.statefile_path.write_text(left_behind)
    assert _prepare_start(box).stderr == ""
    assert _start_state(box) == (-39.05, False)


def test_a_mute_from_hydra_is_kept(box) -> None:
    box.write_start_volume(-39.05, True)
    box.statefile_path.write_text(camilladsp._state_text(Path("x"), -39.05, False))
    _prepare_start(box)
    assert _start_state(box) == (-39.05, True)


def test_a_muted_start_for_safety_is_reported(box) -> None:
    box.write_start_volume(0.0, False)
    assert "this stream starts muted" in _prepare_start(box).stderr
    assert _start_state(box) == (-80.0, True)


@pytest.mark.skipif(not BIN, reason="needs the real CamillaDSP")
def test_a_muted_start_does_not_outlive_a_rate_change(box, monkeypatch) -> None:
    """The real CamillaDSP saves the new volume with the old mute, and the unmute only a second later."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(camilladsp, "CAMILLA_WS_PORT", port)

    class Stream:
        def __init__(self) -> None:
            args = ["-p", str(port), "-a", "127.0.0.1", "-s", str(box.statefile_path), str(box.config_path)]
            self.proc = subprocess.Popen([BIN, *args], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.playing = True
            self.feeder = threading.Thread(target=self.feed, daemon=True)
            self.feeder.start()

        def feed(self) -> None:
            while self.playing:
                self.proc.stdin.write(bytes(882 * 8))
                self.proc.stdin.flush()
                time.sleep(0.02)

        def close(self) -> None:
            self.playing = False
            self.feeder.join()
            self.proc.stdin.close()
            self.proc.wait(timeout=20)

    async def muted() -> bool:
        async for ws in websockets.connect(f"ws://127.0.0.1:{port}"):
            await ws.send(json.dumps({"GetFaderMute": 1}))
            return json.loads(await ws.recv())["GetFaderMute"]["value"][1]

    async def scenario() -> None:
        box.statefile_path.write_text(camilladsp._state_text(box.config_path, -80.0, True))
        shutil.copy(box.config_path.parent / "camilladsp_in.yml", box.config_path)
        box.write_start_volume(-39.05, False)
        _prepare_start(box)
        box.statefile_path.write_text(camilladsp._state_text(box.config_path, -80.0, True))
        old = Stream()
        try:
            assert await asyncio.wait_for(muted(), 10)
            await asyncio.sleep(1.2)
            sending = asyncio.create_task(box.set_volume_db(-39.05, muted=False))
            await asyncio.sleep(0.05)
        finally:
            await asyncio.to_thread(old.close)
        await sending
        _prepare_start(box)
        new = Stream()
        try:
            assert not await asyncio.wait_for(muted(), 10)
        finally:
            await asyncio.to_thread(new.close)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("wanted", "limit", "start", "muted"),
    [
        ((-39.05, False), -10.93, (-39.05, False), False),
        ((-39.05, True), -10.93, (-39.05, True), False),
        ((0.0, False), -10.93, (-80.0, True), True),
        (None, -10.93, (-80.0, True), True),
        (None, None, (0.0, False), False),  # no software volume: CamillaDSP's file is left alone
    ],
)
def test_the_rear_start_volume(tmp_path, wanted, limit, start, muted) -> None:
    source, state = tmp_path / "hydra_volume.yml", tmp_path / "camilladsp_state.yml"
    if wanted:
        source.write_text(camilladsp._state_text(Path("x"), *wanted))
    state.write_text(camilladsp._state_text(Path("x"), 0.0, False))
    assert bool(put_start_volume(str(source), str(state), "c.yml", limit)) is muted
    data = yaml.safe_load(state.read_text())
    assert (data["volume"][1], data["mute"][1]) == start


def test_every_rear_start_takes_hydras_volume(tmp_path, monkeypatch) -> None:
    """Also the restarts the receiver makes by itself, after CamillaDSP left its state file empty."""
    source, state = tmp_path / "hydra_volume.yml", tmp_path / "camilladsp_state.yml"
    source.write_text(camilladsp._state_text(Path("x"), -39.05, False))
    seen = []

    class Stop(Exception):
        pass

    def popen(*_a, **_k):
        seen.append(yaml.safe_load(state.read_text()))
        raise Stop

    monkeypatch.setattr(rear_engine.subprocess, "Popen", popen)
    start = {"wanted": str(source), "state": str(state), "config": "c.yml", "limit_db": -10.93}
    cfg = rear_engine.EngineConfig(group="", port=1, rate=96000, bits=24, channels=2, device="hw:9", camilla=["x"], chunk=1024, start_volume=start)
    engine = rear_engine.Engine(cfg, emit=lambda **_e: None)
    for _ in range(2):
        state.write_text("")
        with pytest.raises(Stop):
            engine._run_dsp([])
    assert [(d["volume"][1], d["mute"][1]) for d in seen] == [(-39.05, False)] * 2


def test_the_receiver_hands_the_limit_to_the_engine(tmp_path, monkeypatch) -> None:
    from app.config import HydraConfig

    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    cfg = HydraConfig()
    cfg.volume.mode = "software"
    got = camilladsp.rear_start_volume(cfg)
    assert got["wanted"] == str(tmp_path / "hydra_volume.yml") and got["limit_db"] < 0.01
    cfg.volume.mode = "hardware"
    assert camilladsp.rear_start_volume(cfg)["limit_db"] is None
