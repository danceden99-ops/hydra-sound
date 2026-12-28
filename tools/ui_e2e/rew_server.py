"""Hydra Sound as a DBA Master, with a stand-in for REW on the next port, for rew.mjs.

Usage: python rew_server.py <port> <scratch folder> [multi]
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

PORT, FOLDER = int(sys.argv[1]), Path(sys.argv[2])
MULTI = "multi" in sys.argv[3:]  # with separate outputs, for rew-align.mjs
os.environ["HYDRA_CONFIG_PATH"] = str(FOLDER / "config.json")
BACKEND = Path(__file__).resolve().parents[2] / "backend"
sys.path[:0] = [str(BACKEND), str(BACKEND / "tests")]

import uvicorn
from app.config import HydraConfig
from app.main import app
from rew_mock import Rew, impulse, sweep

cfg = HydraConfig()
cfg.system.node_role = "master"
cfg.dba.enabled = cfg.dba.rear_output_enabled = True
cfg.dba.rear_delay_ms, cfg.dba.absorption_trim_db = 13.28, 1.5
if MULTI:
    from test_rew_guide_align import config

    cfg = config()
(FOLDER / "config.json").write_text(cfg.storage_json(), encoding="utf-8")

rew = Rew(PORT + 1)
rew.rows.append(sweep("LEFT with DBA OFF with Left Ref Dec 24", containingFileName="hydra dba testing.mdat", date="2026-Dec-24 06:46:07"))
if MULTI:
    rew.rows = [sweep("W", date="2026-Dec-28 10:00:00", endFreq=3000.0, **impulse(seed=1)), sweep("T", date="2026-Dec-28 10:01:00", endFreq=3000.0, **impulse(seed=2))]
    notes = "Alignment tool sum\nA = W\nB = T\nB was delayed by -0.6000 ms (0 m, 0 in)"
    rew.rows.append({k: v for k, v in sweep("Aligned sum", notes=notes, **impulse(parts=[(0, 1, 1, 0), (-0.6, 1, 2, 0)])).items() if k not in ("timingReference", "signalToNoisedB")})
else:
    rew.settings["/measure/timing/reference"] = "None"

uvicorn.run(app, port=PORT, log_level="warning")
