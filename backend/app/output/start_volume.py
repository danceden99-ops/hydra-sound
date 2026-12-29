"""The volume and mute a rear box's CamillaDSP starts with, put in place before every start.

Only the standard library: the low-delay receiver (rear_engine.py) imports this.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from app.output import stamp

MUTED_DB = -80.0


def _aux1_db(text: str) -> float | None:
    """The second entry under ``volume:`` in a CamillaDSP state file."""
    m = re.search(r"(?m)^volume:[ \t]*\n[ \t]*- *\S+[ \t]*\n[ \t]*- *(-?\d+(?:\.\d+)?)[ \t]*$", text)
    return float(m[1]) if m else None


def _muted_state(config: str, main: bool = False) -> str:
    """``main``: CamillaDSP's main volume too, which Hydra never unmutes by a volume change."""
    return (
        f"config_path: {config}\nmute:\n- {str(main).lower()}\n- true\n- false\n- false\n- false\n"
        f"volume:\n- 0.0\n- {MUTED_DB}\n- 0.0\n- 0.0\n- 0.0\n"
    )


def put_start_volume(wanted: str, state: str, config: str, limit_db: float | None, settings: str = "") -> str:
    """Copy Hydra's volume (``wanted``) to CamillaDSP's state file. Returns why the start is muted, or "".

    CamillaDSP starts at the volume in its state file, or at 0 dB without one, and its own limit only takes hold
    after the ramp. So with a limit (software volume) a missing or too loud volume becomes "muted".
    ``scripts/camilla_cdsp_config.sh`` does the same for the streaming sources.
    With "stop unsafe setups" on in the ``settings`` file, a setup without the output checker's stamp starts muted too.
    """
    try:
        with open(wanted, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        text = None
    why = ""
    if limit_db is not None:
        db = None if text is None else _aux1_db(text)
        if db is None or db > limit_db + 0.01:
            why = f"no usable volume in {wanted} (found {db}, limit {limit_db:.2f} dB)"
            text = _muted_state(config)
    if settings and stamp.on(settings) and not stamp.good(Path(config)):
        why = f"the output checker has not approved {config}"
        text = _muted_state(config, main=True)
    if text is None:
        return why
    with open(state + ".new", "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(state + ".new", state)
    return why
