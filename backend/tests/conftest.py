"""For all tests."""

from __future__ import annotations

import sys

import pytest


@pytest.fixture(autouse=True)
def _no_simulated_players_left():
    yield
    if (sim := sys.modules.get("measure_sim")) is not None:
        sim.stop_all()
