"""When the display is bright, dimmed or asleep, and what the display program then does."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from app.config import HydraConfig
from app.kiosk import display, looks, panel, rest
from PIL import Image


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _main(r, clock, after=0.0, sound=False, movie=False, mark="a", controls=(30, False)) -> str:
    clock.t += after
    return r.main_stage(sound=sound, movie=movie, mark=mark, controls=controls)


def test_music_sleeps_after_ten_idle_minutes_and_wakes() -> None:
    clock = Clock()
    r = rest.Rest(clock)
    assert _main(r, clock) == "bright"
    assert _main(r, clock, 500, sound=True) == "bright"
    assert _main(r, clock, 599) == "bright"
    assert _main(r, clock, 2) == "sleep"
    assert _main(r, clock, 1, sound=True) == "bright"
    assert _main(r, clock, 700) == "sleep"
    assert _main(r, clock, 1, controls=(31, False)) == "bright"  # a remote
    assert _main(r, clock, 700, controls=(31, False)) == "sleep"
    r.touch()
    assert _main(r, clock, controls=(31, False)) == "bright"


def test_movies_are_bright_then_dim_then_asleep() -> None:
    clock = Clock()
    r = rest.Rest(clock)
    _main(r, clock)
    movie = {"movie": True, "sound": True}
    assert _main(r, clock, 5, **movie) == "bright"
    assert _main(r, clock, 119, **movie) == "bright"
    assert _main(r, clock, 2, **movie) == "dim"
    assert _main(r, clock, 297, **movie) == "dim"
    assert _main(r, clock, 3, **movie) == "sleep"
    assert _main(r, clock, 1, controls=(50, True), **movie) == "sleep"  # volume and mute do not wake
    assert _main(r, clock, 1, mark="b", **movie) == "bright"  # a setting does
    assert _main(r, clock, 500, mark="b", **movie) == "sleep"
    r.touch()  # so does the web page
    assert _main(r, clock, mark="b", **movie) == "bright"
    # leaving the movie profile: music rules from here
    assert _main(r, clock, 500, mark="c") == "bright"
    assert _main(r, clock, 599, mark="c") == "bright"
    assert _main(r, clock, 2, mark="c") == "sleep"


def test_a_follower_sleeps_a_minute_after_the_sound() -> None:
    clock = Clock()
    r = rest.Rest(clock)

    def ask(after=0.0, sound=False, browsed=rest.LONG_AGO, lost=False) -> str:
        clock.t += after
        return r.follower_stage(sound=sound, main_browsed_s=browsed, lost=lost)

    assert ask(sound=True) == "bright"
    assert ask(59) == "bright"
    assert ask(2) == "sleep"
    assert ask(1, browsed=10) == "bright"  # somebody uses the main box's page
    assert ask(61) == "sleep"
    r.touch()
    assert ask() == "bright"
    assert ask(61) == "sleep"
    assert ask(lost=True) == "bright"  # "the master does not answer" stays readable


def test_which_profiles_are_movies_and_what_counts_as_a_change() -> None:
    cfg = HydraConfig()
    cfg.profiles.enabled = True
    assert not rest.movie_profile(cfg)
    cfg.profiles.active_id = "home_theater"
    assert rest.movie_profile(cfg)
    before = rest.settings_mark(cfg)
    cfg.volume.current_volume += 5
    cfg.volume.muted = True
    assert rest.settings_mark(cfg) == before
    cfg.profiles.active_id = "music"
    assert rest.settings_mark(cfg) != before


@pytest.mark.parametrize(
    ("source", "state", "peak", "main", "expected"),
    [
        (None, "idle", None, True, False),
        ("spotify", "playing", -120.0, True, True),
        ("spotify", "paused", None, True, False),
        ("aes67", "playing", -120.0, False, False),
        ("aes67", "playing", -30.0, False, True),
        ("usb_input", "playing", -90.0, True, False),
        ("usb_input", "playing", -20.0, True, True),
    ],
)
def test_what_counts_as_sound(monkeypatch, source, state, peak, main, expected) -> None:
    async def level():
        return peak

    monkeypatch.setattr("app.kiosk.status.line_peak_db", level)
    app = SimpleNamespace(orchestrator=SimpleNamespace(locked_by="", stream=SimpleNamespace(active_source=source, state=state)))
    assert asyncio.run(rest.has_sound(app, main)) is expected


class Monitor:
    """A display and its backlight, as far as the program can tell."""

    width, height = 640, 360

    def __init__(self) -> None:
        self.on, self.level, self.drawn = True, 6, 0

    def power(self, on: bool) -> None:
        self.on = on

    def draw(self, *_a) -> None:
        self.drawn += 1

    def changed(self) -> None:
        pass

    def read(self, _code=0x10):
        return self.level, 100

    def write(self, value: int, _code=0x10) -> None:
        self.level = value


def test_the_display_program_sleeps_dims_and_puts_the_backlight_back(tmp_path) -> None:
    monitor = Monitor()
    light = panel.Backlight(monitor, tmp_path / "note")
    screen = display.Screen(monitor, "http://x", backlight=light)

    def show(stage: str, **more) -> None:
        screen.data = {"v": 1, "mode": "message", "name": "", "title": "t", "detail": "", "saver": False, "saver_text": "quiet",
                       "panel": {"stage": stage, "sleep": True, "look": "warm", "backlight": 0, "dim_backlight": 50, **more}}  # fmt: skip
        screen.paint()

    show("bright")
    assert monitor.on and monitor.level == 6 and monitor.drawn == 1
    show("dim")
    assert monitor.level == 3 and monitor.drawn == 2 and (tmp_path / "note").read_text() == "6"
    show("sleep")
    assert not monitor.on and monitor.drawn == 2
    show("sleep")
    assert monitor.drawn == 2
    show("bright")
    assert monitor.on and monitor.level == 6 and monitor.drawn == 3 and not (tmp_path / "note").exists()
    show("bright", backlight=80)
    assert monitor.level == 80
    show("dim", backlight=80)
    assert monitor.level == 40
    screen.wake()
    assert monitor.level == 6 and not (tmp_path / "note").exists()

    # a restart while dimmed: the note brings the own level back
    show("dim")
    again = panel.Backlight(monitor, tmp_path / "note")
    again.set(0, 100)
    assert monitor.level == 6

    # sleeping switched off: the moving sentence instead
    show("sleep", sleep=False)
    assert monitor.on and screen.saver is not None


def test_a_display_that_cannot_sleep_shows_the_sentence() -> None:
    class Stubborn(Monitor):
        def power(self, on: bool) -> None:
            raise OSError("no")

    screen = display.Screen(Stubborn(), "http://x")
    screen.data = {"saver_text": "quiet", "panel": {"stage": "sleep", "sleep": True}}
    screen.paint()
    assert screen.saver is not None and not screen.asleep


def test_the_dim_colours() -> None:
    white = Image.new("RGB", (1, 1), (200, 200, 200))
    assert looks.apply(white, "warm").getpixel((0, 0)) == (80, 48, 0)
    assert looks.apply(white, "grey").getpixel((0, 0)) == (70, 70, 70)
    assert looks.apply(white, "half").getpixel((0, 0)) == (100, 100, 100)
    assert looks.apply(white, "quarter").getpixel((0, 0)) == (50, 50, 50)
    assert looks.apply(white, "full") is white


def test_the_page_answers(tmp_path, monkeypatch) -> None:
    from app.main import app
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app) as client:
        shown = client.get("/api/kiosk/screen").json()
        assert shown["panel"]["stage"] == "bright" and shown["panel"]["look"] == "warm"
        other = client.get("/api/kiosk/screen", params={"hops": 1}).json()
        assert "panel" not in other and other["browsed_s"] > 1000
        client.post("/api/kiosk/activity")
        assert client.get("/api/kiosk/screen", params={"hops": 1}).json()["browsed_s"] < 5
        assert client.post("/api/kiosk/try", json={"look": "grey"}).status_code == 200
        assert client.get("/api/kiosk/screen").json()["panel"]["look"] == "grey"
        assert client.post("/api/kiosk/try", json={"look": "pink"}).status_code == 422
        assert client.get("/api/kiosk/preview.png", params={"look": "warm"}).content.startswith(b"\x89PNG")
