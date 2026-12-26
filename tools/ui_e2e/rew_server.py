"""Hydra Sound as a DBA Master, with a stand-in for REW on the next port, for rew.mjs.

Usage: python rew_server.py <port> <scratch folder>
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

PORT, FOLDER = int(sys.argv[1]), Path(sys.argv[2])
os.environ["HYDRA_CONFIG_PATH"] = str(FOLDER / "config.json")
BACKEND = Path(__file__).resolve().parents[2] / "backend"
sys.path[:0] = [str(BACKEND), str(BACKEND / "tests")]

import uvicorn
from app.config import HydraConfig
from app.main import app
from rew_mock import Rew, sweep

cfg = HydraConfig()
cfg.system.node_role = "master"
cfg.dba.enabled = cfg.dba.rear_output_enabled = True
cfg.dba.rear_delay_ms, cfg.dba.absorption_trim_db = 13.28, 1.5
(FOLDER / "config.json").write_text(cfg.storage_json(), encoding="utf-8")

rew = Rew(PORT + 1)
rew.rows.append(sweep("LEFT with DBA OFF with Left Ref Dec 24", containingFileName="hydra dba testing.mdat", date="2026-Dec-24 06:46:07"))
rew.settings["/measure/timing/reference"] = "None"

uvicorn.run(app, port=PORT, log_level="warning")
