"""A hardware volume mixer that fails while playing hands over to Software (CamillaDSP) volume."""

from __future__ import annotations

import asyncio
import logging

from app.config import AudioOutputConfig, VolumeConfig
from app.volume.controller import VolumeController


class _Camilla:
    def __init__(self) -> None:
        self.calls: list[tuple[float, bool]] = []

    async def set_volume_db(self, db: float, muted: bool = False) -> None:
        self.calls.append((db, muted))


def _controller(monkeypatch, fail: bool = True):
    camilla = _Camilla()
    ctl = VolumeController(camilla=camilla)

    def fake_hw(self, device_id, vol_cfg):
        self.hardware_error = "mixer gone" if fail else None

    monkeypatch.setattr(VolumeController, "_apply_hardware_alsa", fake_hw)
    monkeypatch.setattr(VolumeController, "_reset_hardware_mixer_unity", lambda *_a, **_k: None)
    return ctl, camilla


def _run(coro):
    return asyncio.run(coro)


def test_runtime_failure_switches_to_software_logs_and_notifies(monkeypatch, caplog) -> None:
    ctl, camilla = _controller(monkeypatch)
    restarts: list[str] = []
    ctl.on_mode_fallback = lambda v: restarts.append(v.mode)
    vol = VolumeConfig(mode="hardware", max_volume=100, current_volume=60)
    with caplog.at_level(logging.WARNING):
        _run(ctl.set_volume(55, AudioOutputConfig(), vol))
    assert vol.mode == "software" and vol.max_volume == 70
    assert restarts == ["software"]
    assert "mixer gone" in ctl.fallback_notice and "software" in ctl.fallback_notice.lower()
    assert ctl.hardware_error is None
    assert any("switching to Software" in r.message for r in caplog.records)
    assert camilla.calls and camilla.calls[-1][1] is False  # software volume applied, not the old mute-only no-op


def test_linear_curve_uses_the_lower_cap(monkeypatch) -> None:
    ctl, _ = _controller(monkeypatch)
    vol = VolumeConfig(mode="hardware", curve="linear", max_volume=25, current_volume=20)
    vol.max_volume = 25
    _run(ctl.toggle_mute(AudioOutputConfig(), vol))
    assert vol.mode == "software" and vol.max_volume <= 25


def test_working_mixer_does_not_fall_back(monkeypatch) -> None:
    ctl, _ = _controller(monkeypatch, fail=False)
    vol = VolumeConfig(mode="hardware", max_volume=50, current_volume=30)
    _run(ctl.set_volume(40, AudioOutputConfig(), vol))
    assert vol.mode == "hardware" and ctl.fallback_notice is None


def test_settings_save_path_keeps_its_own_fallback(monkeypatch) -> None:
    """The volume settings route reads hardware_error itself, so a plain apply must not switch modes."""
    ctl, _ = _controller(monkeypatch)
    vol = VolumeConfig(mode="hardware", max_volume=50, current_volume=30)
    _run(ctl._apply_locked(AudioOutputConfig(), vol))
    assert vol.mode == "hardware" and ctl.hardware_error == "mixer gone"
