"""Async REW (Room EQ Wizard) Web Services REST API client.

Ported from Active_Bass_Trap's ``rew_io.py`` and adapted to ``httpx.AsyncClient``
so Hydra Sound can fetch measurements directly from a running REW instance
(with Preferences -> API -> Web Services enabled on port 4735).
"""

from __future__ import annotations

import base64
import math
import struct
from typing import Any
from urllib.parse import urlparse


def normalize_rew_base_url(host_or_url: str, default_port: int = 4735) -> str:
    """Normalize a host, host:port, or full URL into ``http(s)://host:port``."""
    raw = (host_or_url or "").strip()
    if not raw:
        return f"http://localhost:{default_port}"
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urlparse(raw)
    scheme = parsed.scheme or "http"
    hostname = parsed.hostname or "localhost"
    port = parsed.port if parsed.port is not None else default_port
    return f"{scheme}://{hostname}:{port}"


def _normalize_measurements_payload(data: Any) -> list[dict[str, Any]]:
    """Normalize REW ``/measurements`` JSON across REW API versions."""
    items: list[dict[str, Any]] = []
    if isinstance(data, list):
        for idx, entry in enumerate(data, start=1):
            if isinstance(entry, dict):
                row = dict(entry)
                row.setdefault("uuid", row.get("id") or str(idx))
                row.setdefault("title", row.get("name") or row.get("label") or f"Measurement {idx}")
                items.append(row)
            elif isinstance(entry, str):
                items.append({"uuid": entry, "title": entry})
    elif isinstance(data, dict):
        if "measurements" in data and data["measurements"] is not data:
            return _normalize_measurements_payload(data["measurements"])
        for k, v in data.items():
            if isinstance(v, dict):
                row = dict(v)
                row.setdefault("uuid", row.get("id") or str(k))
                row.setdefault("title", row.get("name") or row.get("label") or str(k))
                items.append(row)
            else:
                items.append({"uuid": str(k), "title": str(v) if v else str(k)})
    return items


def _decode_floats(value: str) -> list[float]:
    """Decode a REW array: Base64 of big-endian 32-bit floats."""
    raw = base64.b64decode(value, validate=True)
    if len(raw) % 4:
        raise ValueError("REW array length is not a multiple of 4 bytes")
    return list(struct.unpack(f">{len(raw) // 4}f", raw))


def _decode_rew_response(data: dict[str, Any]) -> tuple[list[float], list[float], list[float]] | None:
    """Decode REW's own FrequencyResponse object; None if ``data`` isn't one.

    REW sends no frequency list, only ``startFreq`` with ``ppo`` (log spacing) or
    ``freqStep`` (linear spacing).
    """
    mag = data.get("magnitude") or data.get("magnitudes")
    if not isinstance(mag, str):
        return None
    spl = _decode_floats(mag)
    start = float(data["startFreq"])
    if data.get("ppo"):
        ratio = math.log(2.0) / float(data["ppo"])
        freqs = [start * math.exp(i * ratio) for i in range(len(spl))]
    elif data.get("freqStep"):
        step = float(data["freqStep"])
        freqs = [start + i * step for i in range(len(spl))]
    else:
        raise KeyError("REW response has neither 'ppo' nor 'freqStep'")
    raw_phase = data.get("phase")
    phase = _decode_floats(raw_phase) if isinstance(raw_phase, str) else []
    if len(phase) != len(spl):
        phase = [0.0] * len(spl)  # e.g. imported or averaged data without phase
    return freqs, spl, phase


def _extract_fr_arrays(data: Any) -> tuple[list[float], list[float], list[float]]:
    """Extract ``(freqs, spl, phase)`` from REW frequency-response JSON across API variants."""
    if isinstance(data, dict):
        for wrapper in ("frequencyResponse", "frequency-response", "data", "result"):
            sub = data.get(wrapper)
            if isinstance(sub, dict) and any(
                k in sub for k in ("frequencies", "frequency", "freq", "f", "spl", "magnitude")
            ):
                data = sub
                break

        decoded = _decode_rew_response(data)
        if decoded is not None:
            return decoded

        freq_key = next(
            (k for k in ("frequencies", "frequency", "freq", "f", "hz") if k in data and data[k] is not None),
            None,
        )
        spl_key = next(
            (k for k in ("spl", "magnitude", "mag", "db", "spl_db") if k in data and data[k] is not None),
            None,
        )
        phase_key = next(
            (k for k in ("phase", "phases", "phase_deg", "deg") if k in data and data[k] is not None),
            None,
        )

        if freq_key is not None and spl_key is not None:
            freqs = [float(x) for x in data[freq_key]]
            spl = [float(x) for x in data[spl_key]]
            if phase_key is not None:
                phase = [float(x) for x in data[phase_key]]
            else:
                phase = [0.0] * len(freqs)
            return freqs, spl, phase

    if isinstance(data, list) and len(data) > 0:
        first = data[0]
        if isinstance(first, (list, tuple)) and len(first) >= 2:
            freqs = [float(row[0]) for row in data]
            spl = [float(row[1]) for row in data]
            phase = [float(row[2]) if len(row) >= 3 else 0.0 for row in data]
            return freqs, spl, phase

    keys_info = list(data.keys()) if isinstance(data, dict) else type(data).__name__
    raise KeyError(f"Could not locate frequency/SPL arrays in REW response (keys/type: {keys_info})")


def fr_to_rew_txt(
    freqs: list[float],
    spl: list[float],
    phase: list[float] | None = None,
    title: str = "",
) -> str:
    """Format frequency-response arrays as standard REW exported ``.txt`` lines."""
    lines = ["* REW Web Services API Export"]
    if title:
        lines.append(f"* Measurement: {title}")
    lines.append("* Freq(Hz) SPL(dB) Phase(deg)")
    ph_list = phase if phase is not None and len(phase) == len(freqs) else [0.0] * len(freqs)
    for f, s, p in zip(freqs, spl, ph_list):
        lines.append(f"{f:.6g}\t{s:.4f}\t{p:.4f}")
    return "\n".join(lines) + "\n"


class REWClient:
    """Async client for REW's Web Services REST API (default port 4735)."""

    def __init__(self, base_url: str = "http://localhost:4735", timeout: float = 4.0):
        self.base_url = normalize_rew_base_url(base_url).rstrip("/")
        self.timeout = timeout

    async def is_alive(self) -> bool:
        import httpx

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            for endpoint in ("/measurements", "/application/status"):
                try:
                    res = await client.get(f"{self.base_url}{endpoint}")
                    if res.status_code == 200:
                        return True
                except httpx.RequestError:
                    continue
        return False

    async def list_measurements(self) -> list[dict[str, Any]]:
        import httpx

        async with httpx.AsyncClient(timeout=max(4.0, self.timeout)) as client:
            res = await client.get(f"{self.base_url}/measurements")
            res.raise_for_status()
            return _normalize_measurements_payload(res.json())

    async def get_impulse_response(self, uuid: str) -> dict[str, Any]:
        """REW's ImpulseResponse object (Base64 samples, sampleRate, startTime), unwindowed."""
        import httpx

        async with httpx.AsyncClient(timeout=max(20.0, self.timeout)) as client:
            res = await client.get(
                f"{self.base_url}/measurements/{uuid}/impulse-response",
                params={"windowed": "false", "normalised": "false"},
            )
            res.raise_for_status()
            return res.json()

    async def get_frequency_response(
        self, uuid: str, f_start: float = 15.0, f_end: float = 20000.0
    ) -> dict[str, list[float]]:
        import httpx

        url = f"{self.base_url}/measurements/{uuid}/frequency-response"
        async with httpx.AsyncClient(timeout=max(6.0, self.timeout)) as client:
            res = await client.get(url, params={"smoothing": "None", "unit": "SPL"})
            if res.status_code == 400:  # smoothing name not accepted: use the measurement's own
                res = await client.get(url)
            res.raise_for_status()
            freqs, spl, phase = _extract_fr_arrays(res.json())
        # REW has no range parameters, so trim here.
        keep = [i for i, f in enumerate(freqs) if f_start <= f <= f_end]
        if not keep:
            raise ValueError(f"REW measurement has no data between {f_start:g} and {f_end:g} Hz")
        return {
            "freqs": [freqs[i] for i in keep],
            "spl": [spl[i] for i in keep],
            "phase": [phase[i] for i in keep],
        }

    async def measure_settings(self) -> dict[str, Any]:
        """REW's Measure settings, read only. What this REW does not answer is left out."""
        import httpx

        paths = {
            "timing": "/measure/timing/reference",
            "offset": "/measure/timing/offset",
            "sweep": "/measure/sweep/configuration",
            "level": "/measure/level",
            "protection": "/measure/protection-options",
            "mode": "/measure/measurement-mode",
        }
        out: dict[str, Any] = {}
        async with httpx.AsyncClient(timeout=max(4.0, self.timeout)) as client:
            for key, path in paths.items():
                res = await client.get(f"{self.base_url}{path}")
                if res.status_code != 200:
                    continue
                try:
                    out[key] = res.json()
                except ValueError:  # plain text, such as: Acoustic
                    out[key] = res.text.strip()
        return out

    # ------------------------------------------------------- writing (REW without a Pro licence)
    # Only what is listed here is ever sent. Starting a measurement is a Pro function and is not
    # in the list on purpose; Hydra makes its own sweeps.

    async def import_impulse_response(self, title: str, samples, sample_rate: float, start_time: float, spl_offset: float = 0.0) -> str:
        """Add an impulse response as a new measurement and return its uuid."""
        import asyncio

        import httpx
        import numpy as np

        payload = {
            "identifier": title,
            "startTime": float(start_time),
            "sampleRate": float(sample_rate),
            "splOffset": float(spl_offset),
            "applyCal": False,
            "data": base64.b64encode(np.asarray(samples, ">f4").tobytes()).decode("ascii"),
        }
        before = {str(m.get("uuid")) for m in await self.list_measurements()}
        async with httpx.AsyncClient(timeout=max(30.0, self.timeout)) as client:
            res = await client.post(f"{self.base_url}/import/impulse-response-data", json=payload)
            res.raise_for_status()
        for _ in range(20):  # REW answers before the import is finished
            for m in await self.list_measurements():
                if str(m.get("uuid")) not in before and str(m.get("title")) == title:
                    return str(m["uuid"])
            await asyncio.sleep(0.25)
        raise ValueError("REW accepted the measurement but does not show it")

    async def delete_own(self, uuid: str, title_start: str = "Hydra ") -> bool:
        """Delete a measurement that Hydra sent earlier; anything else is left alone."""
        import httpx

        row = next((m for m in await self.list_measurements() if str(m.get("uuid")) == uuid), None)
        if row is None or not str(row.get("title") or "").startswith(title_start):
            return False
        async with httpx.AsyncClient(timeout=max(6.0, self.timeout)) as client:
            res = await client.delete(f"{self.base_url}/measurements/{uuid}")
            res.raise_for_status()
        return True
