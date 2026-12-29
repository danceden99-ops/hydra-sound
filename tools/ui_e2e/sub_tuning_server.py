"""Hydra Sound with a simulated 16i16, rear box and listening room, for sub-tuning.mjs.

Usage: python sub_tuning_server.py <port> <scratch folder>   (needs camilladsp on the PATH)
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

PORT, FOLDER = int(sys.argv[1]), Path(sys.argv[2])
os.environ["HYDRA_CONFIG_PATH"] = str(FOLDER / "config.json")
BACKEND = Path(__file__).resolve().parents[2] / "backend"
sys.path[:0] = [str(BACKEND), str(BACKEND / "tests")]

import measure_sim as sim
import uvicorn
from app.audio import interfaces
from app.audio import multichannel as mc
from app.main import app
from app.measure import mic, sweep
from app.measure import session as sessions
from app.output import scarlett

cfg = sim.settings()
cfg.volume.mode = "software"
cfg.profiles.enabled = True
(FOLDER / "config.json").write_text(cfg.storage_json(), encoding="utf-8")
room = sim.planned_room()
controls = {f"PCM {i} Capture Enum": f"S/PDIF {i}" for i in range(1, 19)} | {mic.GAIN: "0", mic.PHANTOM: "off"} | dict.fromkeys(mic.PLAIN, "off")


def write(_card, name, value, quiet=False, reason=""):
    controls[name] = value
    room.gain = 10 ** ((float(controls[mic.GAIN]) - 45) / 20) * 0.05
    return {"ok": True}


async def push(_ip, _port, _method, _path, data=None, **_k):
    if data and "rear_delay_ms" in data:
        room.rear = data
    return {"ok": True, "dba": data}


async def nothing(*_a, **_k):
    return {}


scarlett.set_control = write
interfaces._simple_controls = lambda _c: [{"name": k, "value": v} for k, v in controls.items()]
interfaces.read_controls = lambda _c, names: {n: controls[n] for n in names}
interfaces.identify = lambda dev: interfaces.CATALOG[0] if dev == sim.DEV else None
interfaces.card_number = lambda _d: 4
sessions.plans.check_wiring = lambda _p: []
mc.dba_tap_active = mc.dba_tap_wanted
sessions.get = lambda state: state.measure_session if getattr(state, "measure_session", None) else setattr(state, "measure_session", sessions.Session(state, sim.launcher(room))) or state.measure_session
import app.network.dba_discovery as discovery
from app import main

discovery.push_slave_command = push
main.sync_multichannel_runtime = nothing
mic.SETTLE_S = 0.2
sessions.REAR_SETTLE_S = 0.5
ess = sweep.ess
sweep.ess = lambda rate, seconds=2.5: ess(rate, seconds)



@app.post("/api/test/mains")
async def mains() -> dict:
    """As if the user had added REW sweeps of the main speakers at every measured place."""
    import test_mimo as t

    s, bus = app.state.measure_session, app.state.config_store.get().outputs[0]
    unit = t._unit(s, {"irs": room.irs})
    for name, row in s.sweeps.items():
        s.mains[name] = {side: t._heard(room.irs[ch], bus, unit, row["bus2_left"]) for ch, side in enumerate(("left", "right"))}
        s.meta.setdefault("mains_at", {})[name] = {**s._mains_now(s.cfg), "timing_ok": True}
    return {"places": list(s.mains)}


uvicorn.run(app, port=PORT, log_level="warning")
