"""The slow work in a process of its own, so that music goes on undisturbed.

``python -m app.lipsync.job ask.json`` prints JSON lines: ``{"step": "picture", "done": 0.4}`` and at the end
``{"result": {...}}`` or ``{"error": "..."}``. To cancel it, kill its process group: nothing is saved before the end.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

NICE = 15


def run(ask: dict, tell=None) -> dict:
    from app.lipsync import analyze, clips

    rate = clips.RATES[ask["rate"]]
    if ask["what"] == "make":
        return clips.make(Path(ask["folder"]), rate, ask["sound"])
    if ask["what"] == "make_from":
        return clips.make_from(Path(ask["folder"]), rate, Path(ask["source"]), ask.get("track"), float(ask.get("begin_s") or 0))
    return asdict(analyze.analyze(Path(ask["recording"]), Path(ask["clip"]), rate, own=bool(ask.get("own")), tell=tell))


def main(path: str) -> int:
    from app.lipsync.analyze import AnalysisError
    from app.lipsync.clips import ClipError

    if hasattr(os, "nice"):
        os.nice(NICE)

    def say(**what) -> None:
        print(json.dumps(what), flush=True)

    try:
        say(result=run(json.loads(Path(path).read_text(encoding="utf-8")), lambda step, done: say(step=step, done=round(done, 3))))
    except (AnalysisError, ClipError) as exc:
        say(error=str(exc))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
