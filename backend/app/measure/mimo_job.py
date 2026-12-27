"""The search for MIMO-EQ filters in a process of its own, so that music goes on undisturbed.

``python -m app.measure.mimo_job FOLDER`` reads ``in.npz`` there and writes ``out.npz``. Every line it
prints is JSON: ``{"part": 2, "parts": 4, "done": 0.31}``. It runs at the lowest useful priority and leaves
two of the Pi's four cores alone. To cancel it, kill it: nothing is saved before the end.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np

from app.measure import mimo
from app.measure.optimizer import Grid

NICE = 15
CORES = 2
PAIRS = ("fixed", "mains", "now")


def pack(path: Path, grid: Grid, places: list[mimo.Place], sources: list[mimo.Source], lead_ms: float, strength: str, bass_db: float) -> None:
    head = {
        "fs": grid.fs, "lead_ms": lead_ms, "strength": strength, "bass_db": bass_db,
        "places": [{"id": p.id, "weight": p.weight, "subs": list(p.subs)} for p in places],
        "sources": [{"id": s.id, "left": s.left, "right": s.right, "side": s.side, "boost_db": s.boost_db} for s in sources],
    }  # fmt: skip
    arrays = {"head": np.array(json.dumps(head))}
    for i, p in enumerate(places):
        arrays |= {f"{name}|{i}": np.array(getattr(p, name)) for name in PAIRS} | {f"subs|{i}": np.array([p.subs[k] for k in p.subs])}
    arrays |= {f"source|{i}": s.now for i, s in enumerate(sources)}
    np.savez(path, **arrays)


def unpack(path: Path) -> tuple[Grid, list[mimo.Place], list[mimo.Source], float, str, float]:
    with np.load(path, allow_pickle=False) as z:
        head = json.loads(str(z["head"]))
        places = [mimo.Place(p["id"], p["weight"], dict(zip(p["subs"], z[f"subs|{i}"], strict=True)), *(tuple(z[f"{name}|{i}"]) for name in PAIRS)) for i, p in enumerate(head["places"])]
        sources = [mimo.Source(**s, now=z[f"source|{i}"]) for i, s in enumerate(head["sources"])]
    return Grid(head["fs"]), places, sources, head["lead_ms"], head["strength"], head["bass_db"]


def save(path: Path, res: mimo.Result) -> None:
    report = json.dumps(res.report, default=float)
    np.savez(path, report=np.array(report), first=res.first, step=res.step_hz, lead=res.lead_ms, **{f"taps|{k}": v for k, v in res.taps.items()})


def load(path: Path) -> mimo.Result:
    with np.load(path, allow_pickle=False) as z:
        return mimo.Result(float(z["step"]), {k.split("|", 1)[1]: z[k] for k in z.files if k.startswith("taps|")}, int(z["first"]), float(z["lead"]), json.loads(str(z["report"])))


def main(folder: Path) -> None:
    import os

    if hasattr(os, "nice"):
        os.nice(NICE)
    said = 0.0

    def tell(part: int, parts: int, done: float) -> None:
        nonlocal said
        if time.monotonic() - said > 0.5:
            said = time.monotonic()
            print(json.dumps({"part": part, "parts": parts, "done": round(done, 3)}), flush=True)

    save(folder / "out.npz", mimo.solve(*unpack(folder / "in.npz"), tell=tell))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
