"""For all tests."""

from __future__ import annotations

import sys

import pytest


@pytest.fixture(autouse=True)
def _leave_the_machines_time_sync_alone(monkeypatch):
    from app.system import time_sync

    monkeypatch.setattr(time_sync, "_managed", lambda: False)


@pytest.fixture(autouse=True)
def _no_simulated_players_left():
    yield
    if (sim := sys.modules.get("measure_sim")) is not None:
        sim.stop_all()
