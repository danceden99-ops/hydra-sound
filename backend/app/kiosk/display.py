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
from pathlib import Path

SHIFTS = [(0, 0), (6, 3), (8, 8), (2, 9), (-5, 6), (-8, 0), (-6, -6), (0, -9), (7, -5)]
SHIFT_S = 120  # a still picture burns into some displays, so it moves a few pixels now and then
FRAME_S = 0.05
VOLUME_S = 0.25  # how often the volume alone is asked for
FLASH_S = 0.25  # the volume number is bright this long, then faint this long: 2 flashes a second
MUTE_FLASH_S = 0.5  # calmer, because MUTE goes on flashing for as long as the sound is muted
STILL_S = 0.8  # without a change for this long, the number stands still again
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


def tell(text: str, bad: bool = False) -> None:
    """One line for Hydra's log. ``supervisor`` passes on what starts with these words."""
    print(f"{'problem' if bad else 'event'}: {text}", flush=True)


def png() -> None:
    from app.kiosk import draw, looks

    data = json.load(sys.stdin)
    screen = data["screen"]
    if screen.get("saver"):
        image = draw.Image.new("RGB", (draw.WIDTH, draw.HEIGHT), "black")
        strip = draw.saver_text(screen["saver_text"])
        image.paste(strip, ((draw.WIDTH - strip.width) // 2, (draw.HEIGHT - strip.height) // 2))
    else:
        image = draw.status_picture(screen, base64.b64decode(data.get("cover") or ""))
        panel = screen.get("panel") or {}
        if panel.get("stage") == "dim":
            image = looks.apply(image, panel["look"])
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
    def __init__(self, display, url: str, fetch=_get, clock=time.monotonic, backlight=None) -> None:
        self.display, self.url, self.fetch, self.clock = display, url, fetch, clock
        self.backlight = backlight
        self.asleep, self.no_sleep = False, False
        self.trouble = ""  # the last error of the power control, so that it is told once
        self.shown: object = None
        self.cover_id, self.cover, self.cover_tried = "", b"", 0.0
        self.data: dict | None = None
        self.failed_since: float | None = None
        self.saver = None  # (pixels, width, height, bouncer)
        self.volume: dict | None = None  # percent and muted, as last heard
        self.volume_shown: object = None
        self.volume_url, self.volume_at = "", -1e9  # which box knows it, and when it last answered
        self.volume_next = -1e9
        self.flash_from = self.changed_at = -1e9
        self.strips: dict = {}  # the bright and the faint picture of the volume

    def ask(self) -> None:
        try:
            self.data = json.loads(self.fetch(f"{self.url}/api/kiosk/screen"))
            self.failed_since = None
        except (OSError, ValueError, urllib.error.URLError):
            self.failed_since = self.failed_since or self.clock()
            if self.data is None or self.clock() - self.failed_since > 15:
                self.data = {"v": 1, "mode": "message", "name": "", "title": "Hydra Sound is starting", "detail": "", "saver": False, "saver_text": "Hydra Sound is starting"}
        if (found := self.data.get("volume")) and self.clock() - self.volume_at > 3:
            self._heard(found)  # else the quick answers are newer than this one
        art = self.data.get("art") or ""
        if art != self.cover_id or (art and not self.cover and self.clock() - self.cover_tried > 30):
            self.cover_id, self.cover, self.cover_tried = art, b"", self.clock()
            if art:
                try:
                    self.cover = self.fetch(f"{self.url}/api/kiosk/art/{art}")
                except (OSError, urllib.error.URLError):
                    pass

    def ask_volume(self) -> None:
        """Between two questions for the whole picture: only the volume, so that the number follows the remote."""
        now = self.clock()
        if self.asleep or self.saver or now < self.volume_next or not (self.data or {}).get("volume"):
            return
        self.volume_next = now + VOLUME_S
        try:
            found = json.loads(self.fetch(f"{self.volume_url or self.url}/api/kiosk/volume", 1.0))
            if "ask" in found:
                self.volume_url = str(found["ask"])
                self.volume_next = now if self.volume_url else now + 30
                return
            self.volume_at = now
            self._heard(found)
        except (OSError, ValueError, KeyError, TypeError):  # an older box does not know this question
            self.volume_url, self.volume_next = "", now + 30

    def _heard(self, found: dict) -> None:
        now, before = self.clock(), self.volume
        self.volume = {"percent": int(found["percent"]), "muted": bool(found["muted"])}
        if before is None or before == self.volume:
            return
        if not self.flashing or before["muted"] != self.volume["muted"]:
            self.flash_from = now
        if before["percent"] != self.volume["percent"]:
            self.changed_at = now

    @property
    def flashing(self) -> bool:
        """The volume is being changed, or the sound is muted."""
        return self._muted or self.clock() - self.changed_at < STILL_S

    @property
    def _muted(self) -> bool:
        return bool(self.volume and self.volume["muted"])

    def paint_volume(self) -> None:
        """The number and its bar, if they changed. They flash while the volume is being changed."""
        from app.kiosk import draw, looks

        if self.volume_shown is None or self.volume is None or self.asleep or self.saver or not self.data.get("volume"):
            return
        pace = MUTE_FLASH_S if self._muted else FLASH_S
        lit = not self.flashing or int((self.clock() - self.flash_from) / pace) % 2 == (0 if self._muted else 1)
        was, shift, look = self.volume_shown
        now = (*self.volume.values(), lit)
        if now != was:
            d = self.display
            same = (now[:2], shift, look, self.shown)
            if same not in self.strips:
                self.strips = {same: {}}
            if lit not in self.strips[same]:
                strip, x, y = draw.volume_strip(self._with_volume(), lit, d.width, d.height, shift)
                self.strips[same][lit] = draw.pixels(looks.apply(strip, look)), x, y, strip.width, strip.height
            d.draw(*self.strips[same][lit])
            d.changed()
            self.volume_shown = (now, shift, look)

    def _with_volume(self) -> dict:
        return {**self.data, "volume": {**self.data["volume"], **self.volume}} if self.data.get("volume") and self.volume else self.data

    def paint(self) -> None:
        """Draw only what is new."""
        from app.kiosk import draw, looks

        d, data = self.display, self.data
        panel = data.get("panel") or {"stage": "sleep" if data.get("saver") else "bright"}
        stage = panel["stage"]
        if self._power(stage == "sleep" and panel.get("sleep", False)):
            return
        if self.backlight and stage != "sleep":
            self.backlight.set(panel.get("backlight", 0), panel.get("dim_backlight", 100) if stage == "dim" else 100)
        if stage == "sleep":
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
        look = panel["look"] if stage == "dim" else ""
        steady = {k: v for k, v in data.items() if k not in ("panel", "browsed_s", "saver")}  # these change nothing to see
        if data.get("volume") and self.volume:  # drawn by itself, see paint_volume
            steady["volume"] = data["volume"].get("label")
        key = (json.dumps(steady, sort_keys=True), bool(self.cover), shift, look)
        if key != self.shown:
            image = looks.apply(draw.status_picture(self._with_volume(), self.cover, d.width, d.height, shift), look)
            d.draw(draw.pixels(image), 0, 0, d.width, d.height)
            self.shown = key
            self.volume_shown = ((*(self.volume or {}).values(), True), shift, look) if data.get("volume") else None
            d.changed()

    def _power(self, sleep: bool) -> bool:
        """Sleeps or wakes the display as asked. True: it is asleep, nothing is to be drawn."""
        if sleep == self.asleep or (sleep and self.no_sleep):
            return self.asleep
        try:
            self.display.power(not sleep)
        except OSError as exc:
            text = f"the display cannot be {'put to sleep' if sleep else 'woken'}: {exc}"
            if text != self.trouble:
                tell(text, True)
            self.trouble, self.no_sleep = text, True
            return False
        self.asleep, self.saver, self.shown, self.trouble = sleep, None, None, ""
        tell("the monitor is put to sleep" if sleep else "the monitor is awake again")
        if not sleep and self.backlight:
            self.backlight.asked = None  # ask again: some monitors forget while asleep
        return sleep

    def wake(self) -> None:
        """Leave the display as it was found: awake, with its own backlight."""
        self._power(False)
        if self.backlight:
            self.backlight.restore()

    def move(self, seconds: float) -> None:
        if self.saver:
            pixels, w, h, bouncer = self.saver
            x, y = bouncer.step(min(seconds, 0.2))
            self.display.draw(pixels, x, y, w, h)
            self.display.changed()


def _backlight_note() -> Path:
    """Where the monitor's own backlight level is kept while it is changed: beside the settings."""
    note = Path(os.environ.get("HYDRA_CONFIG_PATH", "/etc/hydrasound/config.json")).with_name("screen-backlight")
    return note if note.parent.is_dir() else Path("/tmp/hydra-screen-backlight")


def run(url: str, card: str, connector: str) -> int:
    from app.kiosk import drm, panel

    try:
        display = drm.Display(card, connector)
    except drm.DisplayError as exc:
        print(f"error: {exc}", flush=True)
        return TROUBLE
    print(f"showing {display.width}x{display.height}", flush=True)
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    ddc = panel.Ddc(card, connector)
    screen = Screen(display, url, backlight=panel.Backlight(ddc, _backlight_note(), tell))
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
            screen.ask_volume()
            screen.paint_volume()
            screen.move(now - last)
            last = now
            time.sleep(FRAME_S if screen.saver or (screen.flashing and not screen.asleep) else VOLUME_S)
    finally:
        screen.wake()
        ddc.close()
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
