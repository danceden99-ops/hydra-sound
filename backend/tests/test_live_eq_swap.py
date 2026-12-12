"""Seamless EQ/FIR change: fade out, swap filters in the running CamillaDSP, fade in."""

from __future__ import annotations

import json
import socket

import pytest
import websockets
from app.audio import camilladsp as cdsp
from app.audio.camilladsp import CamillaDSPManager, HotSwapError
from app.config import AudioOutputConfig, EQBand, EQPreset, RoomEQConfig, VolumeConfig


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class FakeCamilla:
    """Minimal CamillaDSP websocket: records commands, keeps a config, can misbehave."""

    def __init__(self, states=("Running",), fail_on=None):
        self.cmds: list = []
        self.states = list(states)
        self.fail_on = fail_on
        self.config = {
            "devices": {"samplerate": 96000, "chunksize": 2048, "capture": {"type": "Stdin"}},
            "filters": {"old": {"type": "Gain", "parameters": {"gain": -1}}},
            "pipeline": [{"type": "Filter", "channels": [0, 1], "names": ["old"]}],
        }

    async def handler(self, ws):
        async for raw in ws:
            cmd = json.loads(raw)
            name = cmd if isinstance(cmd, str) else next(iter(cmd))
            self.cmds.append(cmd)
            if self.fail_on == name:
                await ws.send(json.dumps({name: {"result": "Error", "value": "boom"}}))
                continue
            value = None
            if name == "GetState":
                value = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            elif name == "GetConfigJson":
                value = json.dumps(self.config)
            elif name == "SetConfigJson":
                self.config = json.loads(cmd[name])
            body = {"result": "Ok"}
            if value is not None:
                body["value"] = value
            await ws.send(json.dumps({name: body}))


def _eq(gain=3.0):
    preset = EQPreset(id="p1", name="p", bands=[EQBand(freq=100, gain=gain, q=1.0)])
    return RoomEQConfig(enabled=True, active_preset_id="p1", presets=[preset])


@pytest.fixture
def mgr(tmp_path, monkeypatch):
    m = CamillaDSPManager(config_path=tmp_path / "camilladsp.yml")
    monkeypatch.setattr(m, "configure_alsa_cdsp", lambda *a, **k: None)
    return m


async def _serve(fake, monkeypatch):
    port = _free_port()
    monkeypatch.setattr(cdsp, "CAMILLA_WS_PORT", port)
    return await websockets.serve(fake.handler, "127.0.0.1", port)


def _names(fake):
    return [c if isinstance(c, str) else next(iter(c)) for c in fake.cmds]


@pytest.mark.asyncio
async def test_swap_fades_replaces_only_filters_and_waits(mgr, monkeypatch) -> None:
    fake = FakeCamilla(states=("Running", "Starting", "Running"))
    server = await _serve(fake, monkeypatch)
    try:
        ok = await mgr.swap_dsp_config_live(
            AudioOutputConfig(), VolumeConfig(mode="software"), _eq(), fade_s=0.01
        )
    finally:
        server.close()
        await server.wait_closed()
    assert ok is True
    names = _names(fake)
    # mute + -80 dB first, then read/replace config, then mute again, then poll state
    assert names[:4] == ["GetState", "SetFaderMute", "SetFaderVolume", "GetConfigJson"]
    assert names[4] == "SetConfigJson"
    assert fake.cmds[1] == {"SetFaderMute": [1, True]}
    assert fake.cmds[2] == {"SetFaderVolume": [1, -80.0]}
    assert names.index("SetFaderMute", 5) > names.index("SetConfigJson")
    assert names[-1] == "GetState"
    # devices untouched; filters/pipeline come from the new EQ
    assert fake.config["devices"]["samplerate"] == 96000
    assert "old" not in fake.config["filters"]
    assert any(k.startswith("eq_band_") for k in fake.config["filters"])
    # the swap itself never un-mutes: that is the caller's (ramped) volume restore
    assert {"SetFaderMute": [1, False]} not in fake.cmds


@pytest.mark.asyncio
async def test_no_running_camilla_returns_false(mgr, monkeypatch) -> None:
    monkeypatch.setattr(cdsp, "CAMILLA_WS_PORT", _free_port())  # nothing listening
    ok = await mgr.swap_dsp_config_live(
        AudioOutputConfig(), VolumeConfig(mode="software"), _eq(), fade_s=0.01
    )
    assert ok is False


@pytest.mark.asyncio
async def test_inactive_state_returns_false_without_muting(mgr, monkeypatch) -> None:
    fake = FakeCamilla(states=("Inactive",))
    server = await _serve(fake, monkeypatch)
    try:
        ok = await mgr.swap_dsp_config_live(
            AudioOutputConfig(), VolumeConfig(mode="software"), _eq(), fade_s=0.01
        )
    finally:
        server.close()
        await server.wait_closed()
    assert ok is False and _names(fake) == ["GetState"]


@pytest.mark.asyncio
async def test_error_reply_raises_hotswaperror(mgr, monkeypatch) -> None:
    fake = FakeCamilla(fail_on="SetConfigJson")
    server = await _serve(fake, monkeypatch)
    try:
        with pytest.raises(HotSwapError):
            await mgr.swap_dsp_config_live(
                AudioOutputConfig(), VolumeConfig(mode="software"), _eq(), fade_s=0.01
            )
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_stuck_state_times_out(mgr, monkeypatch) -> None:
    fake = FakeCamilla(states=("Running", "Stalled"))
    server = await _serve(fake, monkeypatch)
    try:
        with pytest.raises(HotSwapError, match="did not resume"):
            await mgr.swap_dsp_config_live(
                AudioOutputConfig(), VolumeConfig(mode="software"), _eq(),
                fade_s=0.01, settle_timeout_s=0.3,
            )
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_hardware_volume_mode_is_refused(mgr) -> None:
    with pytest.raises(HotSwapError):
        await mgr.swap_dsp_config_live(AudioOutputConfig(), VolumeConfig(mode="hardware"), _eq())


# --- route-level behaviour -------------------------------------------------

class _Cam:
    def __init__(self, result):
        self.result, self.calls = result, 0

    async def swap_dsp_config_live(self, *a, **k):
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class _State:
    def __init__(self, result):
        from app.config import HydraConfig  # noqa: F401

        self.restarts = 0
        self.volume_applied = 0
        outer = self

        class Pipe:
            camilla = _Cam(result)

            def requires_dsp(self, *a, **k):
                return True

            def apply(self, *a, **k):
                return "camilladsp"

        class Store:
            def save(self, cfg):
                pass

        class Orch:
            pipeline = Pipe()
            _active_capture_rate = 44100

            def start_enabled_renderers(self, cfg):
                outer.restarts += 1

        class Vol:
            async def _apply_locked(self, *a, **k):
                outer.volume_applied += 1

        self.pipeline, self.config_store = Orch.pipeline, Store()
        self.orchestrator, self.volume_controller = Orch(), Vol()


@pytest.mark.parametrize(
    ("result", "restarts"),
    [(True, 0), (False, 1), (HotSwapError("x"), 1), (RuntimeError("y"), 1)],
)
@pytest.mark.asyncio
async def test_route_uses_live_swap_and_falls_back(monkeypatch, result, restarts) -> None:
    from app.api import routes
    from app.config import HydraConfig

    monkeypatch.setattr(routes, "has_alsa_cdsp", lambda: True)
    cfg = HydraConfig()
    cfg.volume.mode = "software"
    state = _State(result)
    await routes._apply_eq_change_locked(state, cfg, True)
    assert state.pipeline.camilla.calls == 1
    assert state.restarts == restarts
    assert state.volume_applied == 1  # volume (un-mute) is always restored afterwards


@pytest.mark.asyncio
async def test_route_skips_live_swap_for_hardware_volume(monkeypatch) -> None:
    from app.api import routes
    from app.config import HydraConfig

    monkeypatch.setattr(routes, "has_alsa_cdsp", lambda: True)
    cfg = HydraConfig()
    cfg.volume.mode = "hardware"
    state = _State(True)
    await routes._apply_eq_change_locked(state, cfg, True)
    assert state.pipeline.camilla.calls == 0 and state.restarts == 1
