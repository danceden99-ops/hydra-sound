"""The DBA delay optimizer: finds a known rear delay from impulse responses."""

from __future__ import annotations

import base64

import numpy as np
import pytest
from app.audio import dba_optimizer as opt
from app.audio.rew_client import REWClient
from app.main import app
from fastapi.testclient import TestClient

FS = 12000.0
T0 = -0.5
MODE_HZ = 32.0


def _impulse(parts: list[tuple[float, float, float]], *, click: float = 0.0) -> opt.Impulse:
    """A room with one bass mode. ``parts``: (arrival seconds, direct level, ringing level)."""
    t = T0 + np.arange(int(FS * 2.5)) / FS
    data = np.zeros_like(t)
    for arrival, direct, ringing in parts:
        data[round((arrival - T0) * FS)] += direct
        after = np.clip(t - arrival, 0, None)
        data += ringing * 0.02 * np.exp(-after / 0.25) * np.sin(2 * np.pi * MODE_HZ * after) * (t >= arrival)
    if click:
        data[round(-T0 * FS)] += click
    return opt.Impulse(data, FS, T0)


def _room(delay_ms: float = 14.0) -> tuple[opt.Impulse, opt.Impulse, opt.Impulse]:
    """Rear sweep taken at 0 ms, normal polarity: inverted and ``delay_ms`` later it cancels the
    ringing and hardly touches the direct sound."""
    left = _impulse([(0.010, 1.0, 1.0)])
    right = _impulse([(0.011, 1.0, 1.0)])
    rear = _impulse([(0.0105 - delay_ms / 1000, 0.1, 0.8)])
    return left, right, rear


REF = {"delay_ms": 0.0, "trim_db": 0.0, "inverted": False}


def _payload(ir: opt.Impulse) -> dict:
    return {
        "sampleRate": ir.fs,
        "startTime": ir.t0,
        "data": base64.b64encode(ir.data.astype(">f4").tobytes()).decode(),
    }


def test_finds_the_delay_that_cancels_the_mode() -> None:
    res = opt.optimize(*_room(14.0), REF)
    assert res["recommended"]["rear_delay_ms"] == pytest.approx(14.0, abs=1.0)
    assert res["recommended"]["polarity_inverted"] is True
    assert res["metrics"]["predicted"]["unevenness"] < res["metrics"]["off"]["unevenness"]
    assert res["metrics"]["predicted"]["late_db"] < res["metrics"]["off"]["late_db"] - 3
    lo, hi = res["delay_range_ms"]
    assert lo <= res["recommended"]["rear_delay_ms"] <= hi
    assert len(res["curves"]["freqs_hz"]) == len(res["curves"]["predicted"])
    assert not any("main speaker" in w for w in res["warnings"])


@pytest.mark.parametrize("rate", [2000.0, 3000.0])
def test_sweeps_that_stop_at_250_hz(rate: float) -> None:
    """REW gives such sweeps at a low rate. The answer is the same and no main speaker is suspected."""

    def lower(ir: opt.Impulse) -> opt.Impulse:
        n = len(ir.data)
        m = round(n * rate / FS)
        h = np.fft.rfft(ir.data)[: m // 2 + 1] * (m / n)
        return opt.decode_impulse(_payload(opt.Impulse(np.fft.irfft(h, m), rate, T0)))

    full, low = opt.optimize(*_room(14.0), REF), opt.optimize(*map(lower, _room(14.0)), REF)
    assert low["recommended"]["rear_delay_ms"] == pytest.approx(full["recommended"]["rear_delay_ms"], abs=0.5)
    assert not any("main speaker" in w for w in low["warnings"])
    with pytest.raises(ValueError, match="does not go high enough"):
        opt.decode_impulse({**_payload(_room()[0]), "sampleRate": 600})
    with pytest.raises(ValueError, match="same range"):
        opt.optimize(_room()[0], lower(_room()[1]), _room()[2], REF)


def test_answer_does_not_depend_on_the_settings_used_for_the_rear_sweep() -> None:
    left, right, _ = _room()
    # The same rear sub, swept at 20 ms, +3 dB and inverted.
    swept = _impulse([(0.0105 - 0.014 + 0.020, -0.1 * 10 ** (3 / 20), -0.8 * 10 ** (3 / 20))])
    other = opt.optimize(left, right, swept, {"delay_ms": 20.0, "trim_db": 3.0, "inverted": True})
    assert other["recommended"] == opt.optimize(left, right, _room()[2], REF)["recommended"]


def test_warns_when_a_main_speaker_was_left_playing() -> None:
    left, right, rear = _room()
    left, right = (opt.Impulse(x.data + _impulse([], click=1.0).data, FS, T0) for x in (left, right))
    leaky = opt.Impulse(rear.data + _impulse([], click=1.0).data, FS, T0)
    assert any("main speaker" in w for w in opt.optimize(left, right, leaky, REF)["warnings"])


def test_check_sweep_matches_or_not() -> None:
    left, _, rear = _room()
    applied = {"delay_ms": 14.0, "trim_db": 0.0, "inverted": True}
    shifted = np.roll(rear.data, round(0.014 * FS))
    good = opt.Impulse(left.data - shifted, FS, T0)
    assert opt.verify(left, rear, good, REF, applied)["matches"]
    assert not opt.verify(left, rear, left, REF, applied)["matches"]


@pytest.mark.parametrize("broken", [{}, {"data": "AAA", "sampleRate": FS, "startTime": 0}])
def test_bad_rew_answer_is_refused(broken: dict) -> None:
    with pytest.raises(ValueError):
        opt.decode_impulse(broken)


def test_api_optimize_save_rerun_and_check(tmp_path, monkeypatch) -> None:
    left, right, rear = _room()
    shifted = np.roll(rear.data, round(0.014 * FS))
    sweeps = {"a": left, "b": right, "c": rear, "d": opt.Impulse(left.data - shifted, FS, T0)}

    async def fake_ir(self, uuid: str) -> dict:
        return _payload(sweeps[uuid])

    monkeypatch.setattr(REWClient, "get_impulse_response", fake_ir)
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app) as client:
        assert client.get("/api/dba/optimize/saved").json() == {"saved": None}
        assert client.post("/api/dba/optimize", json={"use_saved": True}).status_code == 400
        same = {"left_uuid": "a", "right_uuid": "a", "rear_uuid": "c"}
        assert client.post("/api/dba/optimize", json=same).status_code == 400
        assert client.post("/api/dba/optimize/verify", json={"uuid": "d"}).status_code == 400

        body = {"left_uuid": "a", "right_uuid": "b", "rear_uuid": "c"}
        first = client.post("/api/dba/optimize", json=body)
        assert first.status_code == 200, first.text
        rec = first.json()["result"]["recommended"]
        again = client.post("/api/dba/optimize", json={"use_saved": True}).json()
        assert again["result"]["recommended"] == rec

        cfg = app.state.config_store.get()
        cfg.dba.rear_delay_ms, cfg.dba.absorption_trim_db, cfg.dba.polarity_inverted = 14.0, 0.0, True
        app.state.config_store.save(cfg)
        check = client.post("/api/dba/optimize/verify", json={"uuid": "d", "side": "left"})
        assert check.status_code == 200, check.text
        assert check.json()["result"]["matches"]


@pytest.mark.parametrize("label", ["None", "No timing reference", "", None])
def test_sweeps_without_a_timing_reference_are_refused(label) -> None:
    good = {"timingReference": "Acoustic reference"}
    with pytest.raises(ValueError, match="REW made the right and rear sweeps without a timing reference"):
        opt.check_timing({"left": good, "right": {"timingReference": label}, "rear": {"timingReference": label}})
    assert opt.check_timing({"left": good, "right": good, "rear": good}) == []


def test_mixed_or_unknown_timing_is_a_warning() -> None:
    a, b = {"timingReference": "Acoustic reference"}, {"timingReference": "Loopback"}
    assert "different timing references" in opt.check_timing({"left": a, "right": a, "rear": b})[0]
    assert "different timing offsets" in opt.check_timing({"left": a, "right": a, "rear": {**a, "timingOffset": 0.001}})[0]
    assert "does not say" in opt.check_timing({"left": a, "right": a, "rear": {}})[0]


def test_api_refuses_untimed_sweeps_and_keeps_the_saved_ones(tmp_path, monkeypatch) -> None:
    sweeps, label = dict(zip("abc", _room())), {"now": "Acoustic reference"}

    async def fake_ir(self, uuid: str) -> dict:
        return {**_payload(sweeps[uuid]), "timingReference": label["now"], "timingOffset": 0.0}

    async def fake_list(self) -> list:
        return [{"uuid": "a", "signalToNoisedB": 23.4}, {"uuid": "b", "signalToNoisedB": 26.0}, {"uuid": "c", "signalToNoisedB": 8.2}]

    monkeypatch.setattr(REWClient, "get_impulse_response", fake_ir)
    monkeypatch.setattr(REWClient, "list_measurements", fake_list)
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    body = {"left_uuid": "a", "right_uuid": "b", "rear_uuid": "c"}
    with TestClient(app) as client:
        first = client.post("/api/dba/optimize", json=body).json()
        assert first["saved"]["timing"] == {"left": "Acoustic reference", "right": "Acoustic reference", "rear": "Acoustic reference"}
        noisy = [w for w in first["result"]["warnings"] if "noisy" in w]
        assert len(noisy) == 1 and "rear sweep is noisy (8 dB" in noisy[0]
        again = client.post("/api/dba/optimize", json={"use_saved": True}).json()
        assert noisy[0] in again["result"]["warnings"]
        label["now"] = "None"
        refused = client.post("/api/dba/optimize", json=body)
        assert refused.status_code == 400 and "acoustic timing reference" in refused.json()["detail"]
        assert client.get("/api/dba/optimize/saved").json()["saved"] == first["saved"]
