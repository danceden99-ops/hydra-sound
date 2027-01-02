"""Watches an HDFury (Vertex2 and alike) during a measurement: read only, over its own web pages.

It tells what really went to the screen: resolution, frame rate, HDR, and whether the signal was lost.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time

import httpx

from app.lipsync.clips import RATES

logger = logging.getLogger(__name__)

EVERY_S = 1.0
LIMIT_S = 20 * 60.0
KEEP = 200
LLDV = "46:d0:00"  # Dolby's number in the vendor data of a low-latency Dolby Vision signal


def parse(text: str) -> dict:
    """The device's page is JSON with line breaks in the wrong places."""
    try:
        data = json.loads(re.sub(r"\s+", " ", text))
    except ValueError as exc:
        raise ValueError("This does not answer like an HDFury.") from exc
    if not isinstance(data, dict) or "RX0" not in data:
        raise ValueError("This does not answer like an HDFury.")
    return data


def signal(info: dict, hdr: dict | None = None) -> str:
    """"4K 23.976 BT2020 10b HDR" for the picture that comes in, "" for none."""
    port = "RX1" if str(info.get("portseltx1", "0")) == "1" else "RX0"
    text = " ".join(str(info.get(port) or "").split())
    if not text:
        return ""
    text = re.sub(r"\s*\d+MHz.*$", "", text)
    if hdr and LLDV in str(hdr.get("VSI") or "").lower():
        text = re.sub(r"\b(HDR|SDR)\b", "", text).strip() + " Dolby Vision (LLDV)"
    return " ".join(text.split())


def fps_of(text: str) -> float | None:
    """The HDFury writes 4K23.975, 1080p59.940 or 4K30."""
    m = re.match(r"^\s*(?:\d+[Kk]|\d+[pi])\s*(\d+(?:\.\d+)?)", text)
    return float(m.group(1)) if m else None


def fits(picture_fps: float, clip_fps: float) -> bool:
    """A screen at the clip's rate, or at a whole multiple of it, shows every picture equally long."""
    times = picture_fps / clip_fps
    return times > 0.9 and abs(times - round(times)) < 0.004 * max(1, round(times))


async def read(host: str, client: httpx.AsyncClient) -> str:
    info = parse((await client.get(f"http://{host}/ssi/infopage.ssi")).raise_for_status().text)
    try:
        hdr = json.loads(re.sub(r"\s+", " ", (await client.get(f"http://{host}/ssi/hdrpage.ssi")).raise_for_status().text))
    except (httpx.HTTPError, ValueError):
        hdr = None
    return signal(info, hdr if isinstance(hdr, dict) else None)


async def check(host: str) -> dict:
    """Does an HDFury answer at this address? ``{"ok", "text"}``"""
    try:
        async with new_client() as client:
            now = await read(host, client)
    except httpx.TimeoutException:
        text = f"No answer from {host} within 3 seconds. Check the IP address, and that the HDFury is on and connected to the network."
    except httpx.ConnectError as exc:
        unknown = "name" in str(exc).lower()
        text = f"The name {host} is not known on this network. Use the HDFury's IP address." if unknown else f"Nothing answers at {host}. Check the IP address, and that the HDFury is on and connected to the network."
    except (httpx.HTTPError, ValueError):
        text = f"Something answers at {host}, but not like an HDFury. Check the IP address."
    else:
        return {"ok": True, "text": f"Connected to the HDFury at {host}. " + (f"It sees: {now}." if now else "It sees no picture now.")}
    return {"ok": False, "text": text}


def new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=3.0)


class Watch:
    """Keeps every change of the picture with its time."""

    def __init__(self) -> None:
        self.host = ""
        self.changes: list[dict] = []
        self.failed = 0
        self.began = 0.0
        self.ended = 0.0
        self._task: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def view(self) -> dict:
        return {"running": self.running, "host": self.host, "now": self.changes[-1]["signal"] if self.changes else None, "changes": self.changes[-12:], "failed": self.failed}

    def start(self, host: str) -> None:
        self.stop()
        self.host, self.changes, self.failed, self.began, self.ended = host, [], 0, time.time(), 0.0
        self._task = asyncio.create_task(self._run())

    def stop(self) -> None:
        if self.running:
            self._task.cancel()
            self.ended = time.time()

    async def _run(self) -> None:
        end = time.monotonic() + LIMIT_S
        async with new_client() as client:
            while time.monotonic() < end:
                try:
                    now = await read(self.host, client)
                    if not self.changes or self.changes[-1]["signal"] != now:
                        self.changes = [*self.changes, {"t": round(time.time(), 1), "at": time.strftime("%H:%M:%S"), "signal": now}][-KEEP:]
                        logger.info("[lipsync] HDFury: %s", now or "no signal")
                except (httpx.HTTPError, ValueError) as exc:
                    self.failed += 1
                    if self.failed == 1:
                        logger.warning("[lipsync] HDFury %s: %s", self.host, exc or type(exc).__name__)
                await asyncio.sleep(EVERY_S)
        self.ended = time.time()

    def summary(self, rate: str) -> dict | None:
        """What was on the screen while the clip of this frame rate played. None: nothing was seen."""
        if not self.changes:
            return None
        end = self.ended or time.time()
        spans = [(c["signal"], (self.changes[i + 1]["t"] if i + 1 < len(self.changes) else end) - c["t"]) for i, c in enumerate(self.changes)]
        shown: dict[str, float] = {}
        for text, seconds in spans:
            if text:
                shown[text] = shown.get(text, 0.0) + seconds
        if not shown:
            return {"picture": "", "others": [], "warnings": ["The HDFury saw no picture at all."]}
        clip = RATES[rate]
        good = {k: v for k, v in shown.items() if (f := fps_of(k)) and fits(f, clip.fps)}
        picture = max(good or shown, key=(good or shown).get)
        warnings = []
        if not good:
            warnings.append(f"The screen got {picture}, but the clip has {clip.label}. Switch on the player's frame rate matching, and measure again.")
        if len(good) > 1:
            warnings.append(f"The picture format changed between starts: {' / '.join(good)}. Measure each one by itself.")
        return {"picture": picture, "others": [k for k in shown if k != picture][:6], "warnings": warnings}
