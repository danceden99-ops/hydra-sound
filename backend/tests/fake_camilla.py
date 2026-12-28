"""A stand-in for CamillaDSP and a USB DAC, for the rear receiver's tests (no sound card needed).

It follows CamillaDSP 4.1.3 (file_backend/filereader_nonblock.rs, alsa_backend/device.rs) in what matters here:

* it reads whole chunks from stdin; when none has come for two chunk times, it pauses the DAC (USB DACs can
  pause) and goes on when there is audio again. The DAC's counters go on from where they were;
* when the DAC really ran dry it is prepared again, and its counters start at 0;
* before the first sound of a DAC that stands still it sleeps for one chunk.

The state of the DAC is a small file; ``status`` works out from it what /proc/asound would say.
Usage: python fake_camilla.py STATE_FILE CONFIG
"""

from __future__ import annotations

import json
import os
import re
import select
import sys
import time


def hw(st: dict, now: float) -> int:
    if st["state"] != "RUNNING":
        return st["hw"]
    return min(st["appl"], st["hw"] + int((now - st["at"]) * st["rate"]))


def load(path: str) -> dict | None:
    for _ in range(5):
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            time.sleep(0.0005)
    return None


def status(path: str):
    """What read_dac_status would return now."""
    from app.system.dac_status import DacStatus

    st = load(path)
    if st is None or st["state"] == "OPEN":
        return None
    now = time.monotonic()
    at = hw(st, now)
    dry = st["state"] == "RUNNING" and at >= st["appl"]
    state = "XRUN" if dry else st["state"]
    trigger = str(st["trigger"]) + ("x" if dry else "")
    return DacStatus(running=state == "RUNNING", hw_ptr=at, appl_ptr=st["appl"], trigger_time=trigger, delay=st["appl"] - at, rate=st["rate"], period_size=st["chunk"] // 2, buffer_size=st["buffer"], state=state)


def main() -> None:
    path, config = sys.argv[1], sys.argv[2]
    with open(config, encoding="utf-8") as fh:
        text = fh.read()
    chunk, rate = int(re.search(r"chunksize: (\d+)", text)[1]), int(re.search(r"samplerate: (\d+)", text)[1])
    st = {"state": "PREPARED", "hw": 0, "appl": 0, "at": 0.0, "trigger": 0.0, "rate": rate, "chunk": chunk, "buffer": 4 * chunk, "pauses": 0, "xruns": 0, "filled": 0}

    log = open(path + ".log", "a", encoding="utf-8")  # noqa: SIM115 - what was played when, for the test

    def save() -> None:
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(st, fh)
        os.replace(path + ".tmp", path)

    def settle(now: float, stop: str = "") -> None:
        """A DAC that has played everything stands still; so does one that is to ``stop``."""
        if st["state"] == "RUNNING" and (stop or hw(st, now) >= st["appl"]):
            dry = hw(st, now) >= st["appl"]
            st["hw"], st["state"], st["trigger"] = hw(st, now), "XRUN" if dry else stop, now
            st["xruns" if dry else "pauses"] += 1
            print("stop", st["hw"], now, file=log, flush=True)

    def start(now: float) -> None:
        st["state"], st["at"], st["trigger"] = "RUNNING", now, now
        print("start", st["hw"], now, file=log, flush=True)

    save()
    fd = sys.stdin.fileno()
    limit, need = 2 * chunk / rate, chunk * 8
    while True:
        data = b""
        began = time.monotonic()
        while len(data) < need:
            if not select.select([fd], [], [], limit)[0]:
                break
            part = os.read(fd, need - len(data))
            if not part:
                return
            data += part
            if time.monotonic() - began > limit:
                break
        now = time.monotonic()
        settle(now)
        if not data:
            settle(now, "PAUSED")
            save()
            continue
        st["filled"] += len(data) < need  # the rest of the chunk becomes silence
        if st["state"] == "XRUN":
            st["hw"] = st["appl"] = 0
            st["state"] = "PREPARED"
        if st["state"] == "PREPARED":
            time.sleep(chunk / rate)
        now = time.monotonic()
        if st["state"] == "PAUSED":
            start(now)
        while True:  # room for a chunk?
            settle(time.monotonic())
            if st["appl"] - hw(st, time.monotonic()) + chunk <= st["buffer"] or st["state"] == "XRUN":
                break
            time.sleep(0.001)
        if st["state"] == "XRUN":
            st["hw"] = st["appl"] = 0
            st["state"] = "PREPARED"
        print("chunk", st["appl"], int.from_bytes(data[:4], "little", signed=True), time.monotonic(), file=log, flush=True)
        st["appl"] += chunk
        if st["state"] == "PREPARED":
            start(time.monotonic())
        save()


if __name__ == "__main__":
    main()
