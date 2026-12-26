"""The program that keeps one display up to date. Started by ``supervisor`` while a display is plugged in.

    python -m app.kiosk.display --url http://127.0.0.1:8000 --card card1 --connector HDMI-A-1
    python -m app.kiosk.display --png < {"screen": ..., "cover": base64}     (one picture, for the preview)
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import json
import os
import signal
import sys
import time
import urllib.error
import urllib.request

SHIFTS = [(0, 0), (6, 3), (8, 8), (2, 9), (-5, 6), (-8, 0), (-6, -6), (0, -9), (7, -5)]
SHIFT_S = 120  # a still picture burns into some displays, so it moves a few pixels now and then
FRAME_S = 0.05
SPEED = 40.0  # screen saver: pixels a second
GONE, TROUBLE = 3, 4  # exit codes


def _humble() -> None:
    """Never in the way of the music: last in line for the processor, first to go when memory runs out,
    and gone when Hydra is gone."""
    try:
        os.nice(19)
        with open("/proc/self/oom_score_adj", "w", encoding="ascii") as fh:
            fh.write("1000")
    except OSError:
        pass
    try:
        ctypes.CDLL(None).prctl(1, signal.SIGTERM, 0, 0, 0)
    except (OSError, AttributeError):
        pass


def _get(url: str, timeout: float = 6.0) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as res:
        return res.read(8 * 1024 * 1024)


def png() -> None:
    from app.kiosk import draw

    data = json.load(sys.stdin)
    screen = data["screen"]
    if screen.get("saver"):
        image = draw.Image.new("RGB", (draw.WIDTH, draw.HEIGHT), "black")
        strip = draw.saver_text(screen["saver_text"])
        image.paste(strip, ((draw.WIDTH - strip.width) // 2, (draw.HEIGHT - strip.height) // 2))
    else:
        image = draw.status_picture(screen, base64.b64decode(data.get("cover") or ""))
    image.save(sys.stdout.buffer, "PNG")


class Bouncer:
    """The sentence drifts slowly and turns at the edges."""

    def __init__(self, width: int, height: int, w: int, h: int) -> None:
        self.room = max(1, width - w), max(1, height - h)
        self.at = [self.room[0] * 0.3, self.room[1] * 0.4]
        self.way = [SPEED, SPEED * 0.7]

    def step(self, seconds: float) -> tuple[int, int]:
        for i in (0, 1):
            self.at[i] += self.way[i] * seconds
            if not 0 <= self.at[i] <= self.room[i]:
                self.at[i] = min(max(self.at[i], 0.0), float(self.room[i]))
                self.way[i] = -self.way[i]
        return round(self.at[0]), round(self.at[1])


class Screen:
    def __init__(self, display, url: str, fetch=_get, clock=time.monotonic) -> None:
        self.display, self.url, self.fetch, self.clock = display, url, fetch, clock
        self.shown: object = None
        self.cover_id, self.cover, self.cover_tried = "", b"", 0.0
        self.data: dict | None = None
        self.failed_since: float | None = None
        self.saver = None  # (pixels, width, height, bouncer)

    def ask(self) -> None:
        try:
            self.data = json.loads(self.fetch(f"{self.url}/api/kiosk/screen"))
            self.failed_since = None
        except (OSError, ValueError, urllib.error.URLError):
            self.failed_since = self.failed_since or self.clock()
            if self.data is None or self.clock() - self.failed_since > 15:
                self.data = {"v": 1, "mode": "message", "name": "", "title": "Hydra Sound is starting", "detail": "", "saver": False, "saver_text": "Hydra Sound is starting"}
        art = self.data.get("art") or ""
        if art != self.cover_id or (art and not self.cover and self.clock() - self.cover_tried > 30):
            self.cover_id, self.cover, self.cover_tried = art, b"", self.clock()
            if art:
                try:
                    self.cover = self.fetch(f"{self.url}/api/kiosk/art/{art}")
                except (OSError, urllib.error.URLError):
                    pass

    def paint(self) -> None:
        """Draw only what is new."""
        from app.kiosk import draw

        d, data = self.display, self.data
        if data.get("saver"):
            key = ("saver", data["saver_text"])
            if key != self.shown:
                strip = draw.saver_text(data["saver_text"], d.width, d.height)
                d.draw(bytes(d.width * d.height * 4), 0, 0, d.width, d.height)
                self.saver = (draw.pixels(strip), strip.width, strip.height, Bouncer(d.width, d.height, strip.width, strip.height))
                self.shown = key
                d.changed()
            return
        self.saver = None
        shift = SHIFTS[int(self.clock() // SHIFT_S) % len(SHIFTS)]
        key = (json.dumps(data, sort_keys=True), bool(self.cover), shift)
        if key != self.shown:
            image = draw.status_picture(data, self.cover, d.width, d.height, shift)
            d.draw(draw.pixels(image), 0, 0, d.width, d.height)
            self.shown = key
            d.changed()

    def move(self, seconds: float) -> None:
        if self.saver:
            pixels, w, h, bouncer = self.saver
            x, y = bouncer.step(min(seconds, 0.2))
            self.display.draw(pixels, x, y, w, h)
            self.display.changed()


def run(url: str, card: str, connector: str) -> int:
    from app.kiosk import drm

    try:
        display = drm.Display(card, connector)
    except drm.DisplayError as exc:
        print(f"error: {exc}", flush=True)
        return TROUBLE
    print(f"showing {display.width}x{display.height}", flush=True)
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    screen = Screen(display, url)
    asked, last = -1e9, time.monotonic()
    try:
        while not stop:
            now = time.monotonic()
            if now - asked >= 1.0:
                asked = now
                if not any(x["connected"] for x in drm.connectors() if (x["card"], x["name"]) == (card, connector)):
                    return GONE
                screen.ask()
                screen.paint()
            screen.move(now - last)
            last = now
            time.sleep(FRAME_S if screen.saver else 0.25)
    finally:
        display.close()
    return 0


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--png", action="store_true")
    p.add_argument("--url", default="http://127.0.0.1:8000")
    p.add_argument("--card", default="card0")
    p.add_argument("--connector", default="HDMI-A-1")
    a = p.parse_args()
    if a.png:
        png()
        return 0
    _humble()
    return run(a.url, a.card, a.connector)


if __name__ == "__main__":
    sys.exit(main())
