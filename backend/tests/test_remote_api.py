"""POST /api/remote/{action}: the IR remote's buttons over the network."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest
from app.api.routes import REMOTE_ACTIONS
from app.main import app
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app) as c:
        yield c


def test_every_ir_action_has_a_network_address() -> None:
    from app.ir import controller

    keys = next(v for v in vars(controller).values() if isinstance(v, dict) and "profile_music" in v)
    assert set(keys) <= set(REMOTE_ACTIONS)


def test_volume_and_mute(client) -> None:
    cfg = app.state.config_store.get()
    cfg.volume.mode = "software"
    cfg.volume.current_volume = 30
    step = cfg.volume.step_size

    assert client.post("/api/remote/vol_up").json()["volume"] == 30 + step
    assert client.post("/api/remote/vol_down").json()["volume"] == 30
    assert client.post("/api/remote/mute_on").json()["muted"] is True
    assert client.post("/api/remote/mute_on").json()["muted"] is True  # not a toggle
    assert client.post("/api/remote/mute_off").json()["muted"] is False
    assert client.post("/api/remote/mute").json()["muted"] is True


def test_refusals_say_why(client) -> None:
    assert client.post("/api/remote/nonsense").status_code == 404
    res = client.post("/api/remote/profile_home_theater")  # profiles are off by default
    assert res.status_code == 409 and "profiles are off" in res.json()["detail"]
    app.state.config_store.get().volume.mode = "disabled"
    res = client.post("/api/remote/vol_up")
    assert res.status_code == 409 and "Disabled" in res.json()["detail"]


def test_profile_button_switches(client) -> None:
    app.state.config_store.get().profiles.enabled = True
    res = client.post("/api/remote/profile_home_theater")
    assert res.status_code == 200 and res.json()["active_id"] == "home_theater"
    assert client.post("/api/remote/profile_music").json()["active_id"] == "music"


def test_buttons_sent_together_run_one_at_a_time(client) -> None:
    """An IR and a network "input on" from one macro must not start the input twice at once."""
    running: list[int] = [0, 0]  # now, most

    class _Input:
        active_routing = False

        async def activate_routing(self, *_args, **_kwargs):
            running[0] += 1
            running[1] = max(running)
            await asyncio.sleep(0.05)
            running[0] -= 1
            return {"ok": True}

        async def deactivate_routing(self, *_args):
            return {"ok": True}

    real = app.state.orchestrator.renderers["usb_input"]
    app.state.orchestrator.renderers["usb_input"] = _Input()
    try:
        with ThreadPoolExecutor(2) as pool:
            codes = list(pool.map(lambda _: client.post("/api/remote/input_select").status_code, range(2)))
    finally:
        app.state.orchestrator.renderers["usb_input"] = real
    assert codes == [200, 200] and running[1] == 1
