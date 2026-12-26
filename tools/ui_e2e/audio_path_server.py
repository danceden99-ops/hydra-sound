"""Hydra Sound with a simulated 16i16 and the planned speakers, for audio-path.mjs.

Usage: python audio_path_server.py <port> <scratch folder>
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
from app import main
from app.audio import focusrite, interfaces
from app.main import app

SOURCES = ["Off", *(f"Analogue {n}" for n in range(1, 7)), "S/PDIF 1", "S/PDIF 2", *(f"PCM {n}" for n in range(1, 19))]
plays = {f"Analogue {n} Playback Enum": n for n in range(1, 9)} | {"S/PDIF 1 Playback Enum": 9, "S/PDIF 2 Playback Enum": 10} | {f"ADAT {n} Playback Enum": 10 + n for n in range(1, 9)}


async def nothing(*_a, **_k):
    return {}


cfg = sim.settings()
cfg.volume.mode = "software"
cfg.profiles.enabled = True
next(b for b in cfg.outputs if b.name == "HSU").lfe = True
line = cfg.renderers.usb_input
line.device_id, line.device_name, line.input_port = sim.DEV, "Scarlett 16i16 4th Gen", "adat_1_3"
cfg.multichannel.device_name = "Scarlett 16i16 4th Gen"
(FOLDER / "config.json").write_text(cfg.storage_json(), encoding="utf-8")

sinks = [{"control": name, "value": f"PCM {ch}", "choices": SOURCES} for name, ch in plays.items()]
interfaces._state = lambda _c: {"routing": {"all_sinks": sinks}}
focusrite._grouped_outputs = lambda _s: set()
interfaces._simple_controls = lambda _c: []
interfaces.identify = lambda dev: interfaces.CATALOG[0] if dev == sim.DEV else None
interfaces.card_number = lambda dev: 4 if dev == sim.DEV else None
main.sync_multichannel_runtime = nothing

uvicorn.run(app, port=PORT, log_level="warning")
