"""Network time follows the PTP role: off only while PTP sets the box's clock."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.config import HydraConfig
from app.network import ptp
from app.system import os_tuning, time_sync
from app.system.health import evaluate_health

REAL_MANAGED = time_sync._managed


@pytest.fixture
def commands(monkeypatch):
    """A box that is managed; records every command instead of running it."""
    run: list[list[str]] = []

    def fake(cmd, **kwargs):
        run.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="no\n", stderr="")

    monkeypatch.setattr(time_sync, "_managed", lambda: True)
    monkeypatch.setattr(time_sync.subprocess, "run", fake)
    return run


@pytest.fixture
def linuxptp(monkeypatch, tmp_path):
    """ptp4l and phc2sys that "start" and stay."""

    class Proc:
        def __init__(self, args, **kwargs):
            self.args = args

        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(ptp.subprocess, "Popen", Proc)
    monkeypatch.setattr(ptp, "_find_bin", lambda name: None if name == "ethtool" else f"/usr/sbin/{name}")
    monkeypatch.setattr(ptp, "PTP_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(ptp.time, "sleep", lambda s: None)


def _masked(run):
    return [c for c in run if c[1] == "mask"]


def test_a_ptp_slave_has_network_time_off_until_the_next_boot(commands, linuxptp):
    manager = ptp.PTPManager()
    assert manager.start(HydraConfig().ptp.model_copy(update={"enabled": True}), "slave_dba")
    assert manager.ptp_sets_clock
    assert _masked(commands) == [["systemctl", "mask", "--runtime", "--now", s] for s in time_sync.SERVICES]


@pytest.mark.parametrize("role", ["master", "standalone"])
def test_every_other_box_has_network_time_on_and_old_masks_are_removed(commands, linuxptp, role):
    manager = ptp.PTPManager()
    manager.start(HydraConfig().ptp.model_copy(update={"enabled": True}), role)
    assert not _masked(commands)
    for service in time_sync.SERVICES:
        assert ["systemctl", "unmask", service] in commands
        assert ["systemctl", "start", "--no-block", service] in commands


def test_a_box_that_stops_being_a_slave_gets_network_time_back(commands, linuxptp):
    manager = ptp.PTPManager()
    cfg = HydraConfig()
    manager.start(cfg.ptp.model_copy(update={"enabled": True}), "slave_dba")
    commands.clear()
    manager.sync(cfg)  # standalone now
    assert not manager.ptp_sets_clock
    assert ["systemctl", "unmask", "--runtime", "systemd-timesyncd"] in commands
    commands.clear()
    manager.sync(cfg)
    assert commands == [], "nothing changed, so nothing to do"


def test_a_box_left_masked_is_repaired_at_the_first_start(commands):
    ptp.PTPManager().sync(HydraConfig())
    assert ["systemctl", "unmask", "systemd-timesyncd"] in commands


def test_a_slave_without_linuxptp_keeps_network_time(commands, monkeypatch):
    monkeypatch.setattr(ptp, "_find_bin", lambda name: None)
    manager = ptp.PTPManager()
    assert not manager.start(HydraConfig().ptp.model_copy(update={"enabled": True}), "slave_dba")
    assert not _masked(commands)


def test_the_tuning_no_longer_touches_network_time(monkeypatch, tmp_path):
    run: list[list[str]] = []
    monkeypatch.setattr(os_tuning.subprocess, "run", lambda cmd, **k: run.append(list(cmd)))
    for name in ("EEE_SERVICE_PATH", "CPU_GOVERNOR_SERVICE_PATH", "RT_LIMITS_PATH", "SYSCTL_AUDIO_PATH", "HYDRA_RT_OVERRIDE_PATH"):
        monkeypatch.setattr(os_tuning, name, tmp_path / name)
    monkeypatch.setattr(os_tuning.Path, "is_dir", lambda self: True)
    for enabled in (True, False):
        assert os_tuning.apply_ptp_os_tuning(enabled, "eth0", False)["applied"]
    assert run and not [c for c in run if "systemd-timesyncd" in c or "chrony" in c]


def test_an_unsynced_clock_is_reported_after_a_while(commands, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time_sync.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time_sync, "_checked_at", None)
    monkeypatch.setattr(time_sync, "_unsynced_since", None)
    assert not time_sync.unsynced(), "a box that has just booted is still syncing"
    now[0] += time_sync.WARN_AFTER_S
    assert time_sync.unsynced()
    report = evaluate_health({}, {}, clock_unsynced=True)
    assert report["level"] == "yellow" and report["issues"][0]["key"] == "clock_sync"


def test_a_machine_that_is_not_an_installed_box_is_left_alone(monkeypatch):
    monkeypatch.setattr(time_sync.os, "geteuid", lambda: 1000)
    assert not REAL_MANAGED()
