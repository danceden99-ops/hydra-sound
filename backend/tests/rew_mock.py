"""A stand-in for REW's API with the answers of the real one (REW 5.40 beta 157, 2026-12-25)."""

from __future__ import annotations

import base64
import json
import struct
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SETTINGS = {
    "/measure/timing/reference": "Acoustic",
    "/measure/timing/offset": 0.0,
    "/measure/sweep/configuration": {"startFrequency": 15, "endFrequency": 250, "length": "512k", "fillSilenceWithDither": False},
    "/measure/level": {"value": -12.0, "unit": "dBFS"},
    "/measure/protection-options": {"splLimitAbort": True, "clippingAbort": True, "dBSPLLimit": 95, "warnForLowLevels": True, "warnForHighDistortion": True, "warnForLowSNR": True},
    "/measure/measurement-mode": "Single",
}


def sweep(title: str, **changes) -> dict:
    return {
        "title": title, "notes": "", "date": "2026-Dec-26 09:10:00", "uuid": str(uuid.uuid4()), "startFreq": 14.6, "endFreq": 250.0, "inverted": False,
        "sampleRate": 6000.0, "rewVersion": "V5.40 beta 157", "timingReference": "Acoustic reference", "delay": -0.00038, "timingOffset": 0.0,
        "signalToNoisedB": 24.3, "splOffsetdB": 108.06, "alignSPLOffsetdB": 0.0, "cumulativeIRShiftSeconds": 0.0, "clockAdjustmentPPM": 18.8,
        "micCalPath": "C:\\cal\\2832.txt", "soundcardCalPath": "No cal file", **changes,
    }


def impulse(ms: float = 0.0, gain: float = 1.0, seed: int = 1, rough: float = 0.0, parts=()) -> dict:
    """The fields of a row whose impulse response is a made-up speaker in a room (or the sum of ``parts``)."""
    import numpy as np

    fs, n, t0 = 6000.0, 8192, -0.3
    f = np.fft.rfftfreq(2 * n, 1 / fs)
    total = np.zeros(len(f), complex)
    for late, size, who, noisy in parts or [(ms, gain, seed, rough)]:
        rng, noise = np.random.default_rng(who), np.random.default_rng(who + 100)
        h = np.exp(-2j * np.pi * f * 0.01)
        for _ in range(12):  # reflections
            h += rng.uniform(-0.5, 0.5) * np.exp(-2j * np.pi * f * (0.01 + rng.uniform(0.002, 0.06)))
        h += noisy * noise.normal(size=len(f))
        total += size * h * np.exp(-2j * np.pi * f * (late / 1000 - t0))
    data = np.fft.irfft(total * np.exp(-((f / 2000) ** 8)), 2 * n)[:n]
    return {"_ir": base64.b64encode(data.astype(">f4").tobytes()).decode(), "_fs": fs, "_t0": t0}


class Rew:
    def __init__(self, port: int = 0) -> None:
        self.rows: list[dict] = []
        self.settings = json.loads(json.dumps(SETTINGS))
        self.plain = True  # words come as text, not JSON
        self.bad_ir = False
        self.ir_facts: dict = {}
        self.calls: list[tuple[str, str]] = []
        rew = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def answer(self, code: int, data) -> None:
                raw = data.encode() if isinstance(data, str) and rew.plain else json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                path = self.path.split("?")[0]
                rew.calls.append(("GET", path))
                if path == "/measurements":
                    return self.answer(200, {str(i + 1): {k: v for k, v in r.items() if k[0] != "_"} for i, r in enumerate(rew.rows)})
                if path in rew.settings:
                    return self.answer(200, rew.settings[path])
                if path.endswith("/impulse-response"):
                    row = next((r for r in rew.rows if r["uuid"] == path.split("/")[2]), {})
                    data = "" if rew.bad_ir else row.get("_ir") or base64.b64encode(struct.pack(">8192f", *[0.0] * 100, 1.0, *[0.0] * 8091)).decode()
                    return self.answer(200, {"unit": "percent", "startTime": row.get("_t0", 0.0), "sampleRate": row.get("_fs", 6000.0), "timingReference": "Acoustic reference", "timingOffset": 0.0, "data": data, **rew.ir_facts})
                if path.endswith("/frequency-response"):
                    n = 480  # 5 octaves from 15 Hz, 96 points each
                    flat = lambda v: base64.b64encode(struct.pack(f">{n}f", *[v] * n)).decode()
                    return self.answer(200, {"unit": "SPL", "smoothing": "None", "startFreq": 15.0, "ppo": 96, "magnitude": flat(75.0), "phase": flat(0.0)})
                return self.answer(400, {"message": "no such thing"})

            def other(self):
                rew.calls.append((self.command, self.path))
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size) or b"{}")
                if self.path == "/test":  # used by the page check to play the user's part in REW
                    if "add" in body:
                        rew.rows.append(sweep(**body["add"]))
                    rew.settings.update(body.get("settings", {}))
                    rew.calls.pop()
                    return self.answer(200, {"writes": [c for c in rew.calls if c[0] != "GET"], "rows": len(rew.rows)})
                return self.answer(200, {})

            do_POST = do_PUT = do_DELETE = other

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.url = f"127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [c for c in self.calls if c[0] != "GET"]
