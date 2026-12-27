"""When the display is bright, dimmed or asleep, and what the display program then does."""

from __future__ import annotations

import asyncio
import logging
import sys
from types import SimpleNamespace

import pytest
from app.config import HydraConfig
from app.kiosk import display, looks, panel, rest, source, status, supervisor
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


# ------------------------------------------------------------------ the log


@pytest.fixture
def box(monkeypatch, caplog):
    """A box whose display is on, with a clock that the test moves. ``tick`` asks as often as the display does."""
    caplog.set_level(logging.INFO)
    cfg, clock = HydraConfig(), Clock()
    cfg.profiles.enabled = True
    stream = SimpleNamespace(active_source=None, state="idle")
    state = SimpleNamespace(
        config_store=SimpleNamespace(get=lambda: cfg), orchestrator=SimpleNamespace(locked_by="", stream=stream),
        kiosk_rest=rest.Rest(clock), kiosk_display=SimpleNamespace(run_shown=1),
    )  # fmt: skip
    main: list = [None]
    monkeypatch.setattr(source, "main_box", lambda *_a: main[0])
    peak: list = [None]

    async def level():
        return peak[0]

    monkeypatch.setattr(status, "line_peak_db", level)

    def tick(seconds: int = 1, answer: dict | None = None) -> list[str]:
        async def go() -> None:
            for i in range(seconds):
                clock.t += 1
                if i % 5 == 0:
                    await rest.keep_time(state)
                await rest.update(state, answer)

        asyncio.run(go())
        found = [r.getMessage().removeprefix("[display] ") for r in caplog.records]
        caplog.clear()
        return found

    return SimpleNamespace(cfg=cfg, state=state, stream=stream, rest=state.kiosk_rest, main=main, peak=peak, tick=tick)


def test_the_log_shows_a_movie_from_start_to_sleep(box) -> None:
    assert box.tick() == ["Screen: bright (Hydra started)"]
    box.stream.active_source, box.stream.state = "usb_input", "playing"
    box.peak[0] = -20.0
    assert box.tick(100) == []  # asked a hundred times, nothing changed
    box.cfg.profiles.active_id = "home_theater"
    assert box.tick() == ["Screen: bright (movie profile started)"]
    assert box.tick(118) == []
    assert box.tick(3) == ["Screen: bright -> dim (movie timer, 2 minutes after: movie profile started)"]
    assert box.tick(296) == []
    assert box.tick(5) == ["Screen: dim -> sleep (movie timer, 7 minutes after: movie profile started)"]
    assert box.tick(3600) == []
    box.cfg.volume.current_volume += 5
    assert box.tick(5) == []
    box.cfg.dba.rear_delay_ms += 1
    assert box.tick(5) == ["Screen: sleep -> bright (setting changed)"]
    box.rest.touch()
    assert box.tick(130) == ["Screen: bright -> dim (movie timer, 2 minutes after: web page used)"]
    box.cfg.profiles.active_id = "music"
    assert box.tick(5) == ["Screen: dim -> bright (movie profile ended)"]


def test_the_log_gives_the_reason_in_music(box) -> None:
    box.tick()
    assert box.tick(601) == ["Screen: bright -> sleep (idle timeout, 10 minutes after: Hydra started)"]
    box.stream.active_source, box.stream.state = "spotify", "playing"
    assert box.tick(900) == ["Screen: sleep -> bright (music playing)"]
    box.stream.state = "paused"
    assert box.tick(1000) == ["Screen: bright -> sleep (idle timeout, 10 minutes after: music playing)"]
    box.stream.active_source, box.stream.state, box.peak[0] = "usb_input", "playing", -90.0
    assert box.tick(20) == []
    box.peak[0] = -20.0
    assert box.tick(20) == ["Screen: sleep -> bright (line input)"]
    box.peak[0] = -90.0
    assert len(box.tick(700)) == 1
    box.rest.touch()
    assert box.tick(5) == ["Screen: sleep -> bright (web page used)"]
    box.rest.try_out({"stage": "dim", "look": "warm", "backlight": 0, "dim_backlight": 50}, 30)
    assert box.tick(40) == ["Screen: bright -> dim (try-out button)", "Screen: dim -> bright (try-out ended; web page used)"]
    box.cfg.audio.device_name, box.stream.state = "vc4-hdmi-0", "idle"
    box.tick(700)
    box.stream.state = "playing"  # a silent line input keeps the HDMI sound open
    assert box.tick(3) == ["Screen: sleep -> bright (sound plays over HDMI)"]


def test_the_log_of_a_follower_and_of_a_box_without_a_display(box) -> None:
    box.main[0] = ("the master", "http://x")
    heard, gone = {"mode": "status", "browsed_s": rest.LONG_AGO}, {"mode": "message"}
    box.stream.active_source, box.stream.state, box.peak[0] = "aes67", "playing", -30.0
    assert box.tick(5, heard) == ["Screen: bright (sound playing)"]
    box.peak[0] = -120.0
    assert box.tick(70, heard) == ["Screen: bright -> sleep (sound stopped, 1 minute ago)"]
    assert box.tick(5, gone) == ["Screen: sleep -> bright (main box unreachable)"]
    assert box.tick(700, gone) == ["Screen: bright -> sleep (sound stopped, 10 minutes ago, main box unreachable)"]
    assert box.tick(5, heard | {"browsed_s": 3}) == ["Screen: sleep -> bright (the main box's web page used)"]
    # Unplugged: silent. Plugged in again: the state once more.
    box.state.kiosk_display.run_shown = 0
    assert box.tick(200, heard) == [] and "state: no display is on" in box.rest.summary(box.cfg)
    box.state.kiosk_display.run_shown = 2
    assert len(box.tick(5, heard)) == 1


def test_the_log_shows_new_settings_with_their_values(box) -> None:
    from app.audio.alsa import list_audio_devices  # noqa: F401  (the header reads it)
    from app.system.logheader import build_log_header

    box.tick()
    box.cfg.system.screen_dim_look, box.cfg.system.screen_backlight = "grey", 80
    assert box.tick(10) == ["Screen settings: screen_dim_look warm -> grey, screen_backlight 0 (as set on the monitor) -> 80%"]
    box.cfg.system.screen_sleep = False
    assert box.tick(10) == ["Screen settings: screen_sleep on -> off"]
    assert box.tick(700) == ["Screen: bright -> sleep (switched off in the settings: the moving sentence) (idle timeout, 10 minutes after: Hydra started)"]
    head = build_log_header(box.cfg, {}, {}, {}, status_screen="active", screen_state=box.rest.summary(box.cfg))
    at = head.index("# hdmi status screen: active")
    assert head[at + 1].startswith("#   screen settings: status_display on, screen_sleep off, screen_dim_look grey, screen_dim_backlight 50%, screen_backlight 80% | state: sleep")


def test_the_display_program_tells_what_the_monitor_did(tmp_path, capsys) -> None:
    monitor = Monitor()
    screen = display.Screen(monitor, "http://x", backlight=panel.Backlight(monitor, tmp_path / "note", display.tell))

    def show(stage: str) -> list[str]:
        screen.data = {"v": 1, "mode": "message", "name": "", "title": "t", "detail": "", "saver": False, "saver_text": "quiet",
                       "panel": {"stage": stage, "sleep": True, "look": "warm", "backlight": 0, "dim_backlight": 50}}  # fmt: skip
        for _ in range(8):
            screen.paint()
        return capsys.readouterr().out.splitlines()

    assert show("bright") == []  # its own level already
    assert show("dim") == ["event: backlight: asked for 3 of 100 (50% of the bright picture), the monitor reports 3"]
    assert show("sleep") == ["event: the monitor is put to sleep"]
    assert show("bright") == ["event: the monitor is awake again", "event: backlight: asked for 6 of 100 (the monitor's own level is back), the monitor reports 6"]
    show("dim")
    screen.wake()
    assert capsys.readouterr().out.splitlines() == ["event: backlight: asked for 6 (the monitor's own level is back), the monitor reports 6"]

    monitor.write = lambda *_a: None  # it answers and does nothing
    assert show("dim") == ["problem: backlight: asked for 3 of 100 (50% of the bright picture), the monitor reports 6"]
    monitor.read = lambda *_a: None
    assert show("bright") == ["problem: the monitor does not answer over DDC/CI, so its backlight stays as it is"]

    def broken(_on: bool) -> None:
        raise OSError("no power control")

    monitor.power = broken
    assert show("sleep") == ["problem: the display cannot be put to sleep: no power control"]
    assert show("sleep") == []


def test_a_monitor_that_cannot_be_woken_is_told_once(capsys) -> None:
    monitor = Monitor()
    screen = display.Screen(monitor, "http://x")
    screen._power(True)

    def broken(_on: bool) -> None:
        raise OSError("stuck")

    monitor.power = broken
    for _ in range(5):
        screen._power(False)
    assert capsys.readouterr().out.splitlines() == ["event: the monitor is put to sleep", "problem: the display cannot be woken: stuck"]


def test_what_the_program_tells_goes_to_the_log(caplog) -> None:
    caplog.set_level(logging.INFO)
    code = "print('showing 1920x1080');print('event: the monitor is put to sleep');print('problem: the display cannot be woken: no');print('error: It broke.');raise SystemExit(4)"

    async def go() -> supervisor.DisplaySupervisor:
        sup = supervisor.DisplaySupervisor()
        proc = await asyncio.create_subprocess_exec(sys.executable, "-c", code, stdout=asyncio.subprocess.PIPE)
        await sup._read(proc, {"name": "HDMI-A-1", "card": "card1"})
        return sup

    sup = asyncio.run(go())
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("INFO", "[display] HDMI-A-1 shows the status screen (1920x1080)"),
        ("INFO", "[display] HDMI-A-1: the monitor is put to sleep"),
        ("WARNING", "[display] HDMI-A-1: the display cannot be woken: no"),
        ("WARNING", "[display] HDMI-A-1: It broke. Next try in 5 s."),
    ]
    assert sup.error == "It broke."


def test_the_display_program_stays_small() -> None:
    """It runs next to the music on boxes with 1 GB."""
    import subprocess

    code = "import sys\nimport app.kiosk.display, app.kiosk.panel, app.kiosk.drm\nprint([m for m in ('app.config', 'pydantic', 'numpy', 'httpx', 'fastapi') if m in sys.modules])"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=supervisor.BACKEND, env=supervisor._env())
    assert out.stdout.strip() == "[]"
