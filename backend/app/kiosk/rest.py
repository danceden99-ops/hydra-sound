"""When the display on this box is bright, dimmed or asleep.

Each box decides for its own display:

* The main box (Master, leader or a single box), music: awake while something streams, the line input
  carries sound or somebody uses it; asleep after ``MUSIC_IDLE_S`` without that.
* The main box, movie profile: ``MOVIE_BRIGHT_S`` bright, ``MOVIE_DIM_S`` dimmed, then asleep, whatever
  plays. A change of the settings or use of the web page starts this again; the volume does not.
* A follower or rear box: awake while sound passes through it or somebody uses its page or the main box's;
  asleep after ``FOLLOWER_IDLE_S``.

A monitor that is playing this box's sound over HDMI is never dimmed or put to sleep.

While a display is on, every change is written to the log once, with its reason. In a movie profile that
gives the whole timeline: bright at the start, dimmed two minutes later, asleep five minutes after that.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import datetime

from app.config import HydraConfig
from app.kiosk import source, status
from app.kiosk.supervisor import _hdmi_audio_plays

logger = logging.getLogger(__name__)

MUSIC_IDLE_S = 10 * 60.0
MOVIE_BRIGHT_S = 2 * 60.0
MOVIE_DIM_S = 5 * 60.0
FOLLOWER_IDLE_S = 60.0
BROWSING_S = 60.0  # the web page reports use at most every 30 seconds
LONG_AGO = 10**9
SETTINGS = ("status_display", "screen_sleep", "screen_dim_look", "screen_dim_backlight", "screen_backlight")


def movie_profile(cfg: HydraConfig) -> bool:
    pc = cfg.profiles
    movies = (set(pc.input_map.values()) | {"home_theater"}) - {pc.default_id}
    return pc.enabled and pc.active_id in movies


def settings_mark(cfg: HydraConfig) -> str:
    """Changes when what the box does changes. The volume is left out on purpose."""
    parts = {"audio", "eq", "multichannel", "outputs", "dba"}
    data = cfg.model_dump(mode="json", include=parts, exclude={"outputs": {"__all__": {"volume"}}})  # each output repeats it
    data["profile"] = cfg.profiles.active_id
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _minutes(seconds: float) -> str:
    n = round(seconds / 60)
    return f"{n} minute{'' if n == 1 else 's'}"


def setting_words(cfg: HydraConfig) -> dict[str, str]:
    """The settings of the status screen, as the log shows them."""
    s = cfg.system
    return {
        "status_display": "on" if s.status_display else "off",
        "screen_sleep": "on" if s.screen_sleep else "off",
        "screen_dim_look": s.screen_dim_look,
        "screen_dim_backlight": f"{s.screen_dim_backlight}%",
        "screen_backlight": f"{s.screen_backlight}%" if s.screen_backlight else "0 (as set on the monitor)",
    }


class Rest:
    def __init__(self, now=time.monotonic) -> None:
        self._now = now
        self._busy = now()  # last moment with a reason to be awake
        self._cycle = now()  # start of the movie cycle
        self._movie: bool | None = None
        self._mark = ""
        self._controls: object = None
        self._touched: float | None = None
        self._try: tuple[float, dict] | None = None
        self.why = ""  # the reason for the stage that was decided last
        self._busy_why = self._cycle_why = "Hydra started"  # what set _busy and _cycle
        self._tried = False
        self._logged: tuple[int, str, bool] | None = None  # what is in the log: see note()
        self._logged_text = ""
        self._settings: dict[str, str] | None = None

    def touch(self) -> None:
        """Somebody uses this box's web page."""
        self._touched = self._busy = self._cycle = self._now()
        self._busy_why = self._cycle_why = "web page used"

    def browsed_s(self) -> int:
        return LONG_AGO if self._touched is None else round(self._now() - self._touched)

    def try_out(self, panel: dict, seconds: float) -> None:
        """Show one look for a moment, so that it can be judged in front of the display."""
        self._try = (self._now() + seconds, panel)

    def main_stage(self, *, sound: str | bool, movie: bool, mark: str, controls: object) -> str:
        """``sound``: what plays, in words, or nothing."""
        now = self._now()
        switched = self._movie is not None and movie != self._movie
        if switched or (self._mark and mark != self._mark):
            self._busy = self._cycle = now
            self._busy_why = self._cycle_why = ("movie profile started" if movie else "movie profile ended") if switched else "setting changed"
        elif controls != self._controls and self._controls is not None and not movie:
            self._busy, self._busy_why = now, "volume or mute changed"
        self._movie, self._mark, self._controls = movie, mark, controls
        if sound:
            self._busy = now
            if not switched:
                self._busy_why = str(sound) if sound is not True else "music playing"
        if movie:
            age = now - self._cycle
            if age < MOVIE_BRIGHT_S:
                self.why = self._cycle_why
                return "bright"
            stage, timer = ("dim", MOVIE_BRIGHT_S) if age < MOVIE_BRIGHT_S + MOVIE_DIM_S else ("sleep", MOVIE_BRIGHT_S + MOVIE_DIM_S)
            self.why = f"movie timer, {_minutes(timer)} after: {self._cycle_why}"
            return stage
        if now - self._busy < MUSIC_IDLE_S:
            self.why = self._busy_why
            return "bright"
        self.why = f"idle timeout, {_minutes(MUSIC_IDLE_S)} after: {self._busy_why}"
        return "sleep"

    def follower_stage(self, *, sound: str | bool, main_browsed_s: int, lost: bool) -> str:
        now = self._now()
        if sound:
            self._busy, self._busy_why = now, "sound playing"
        elif main_browsed_s < BROWSING_S:
            self._busy, self._busy_why = now, "the main box's web page used"
        idle = now - self._busy
        if idle < FOLLOWER_IDLE_S:
            self.why = self._busy_why
            return "bright"
        # A message that the main box is missing stays long enough to be read.
        if lost and idle < MUSIC_IDLE_S:
            self.why = "main box unreachable"
            return "bright"
        over = "sound stopped" if self._busy_why == "sound playing" else f"idle timeout after: {self._busy_why}"
        self.why = f"{over}, {_minutes(MUSIC_IDLE_S if lost else FOLLOWER_IDLE_S)} ago" + (", main box unreachable" if lost else "")
        return "sleep"

    def panel(self, cfg: HydraConfig, stage: str) -> dict:
        s = cfg.system
        out = {"stage": stage, "sleep": s.screen_sleep, "look": s.screen_dim_look, "backlight": s.screen_backlight, "dim_backlight": s.screen_dim_backlight}
        if self._try and self._now() < self._try[0]:
            out.update(self._try[1])
            self.why, self._tried = "try-out button", True
        elif self._tried:
            self.why, self._tried = f"try-out ended; {self.why}", False
        return out

    # ---------------------------------------------------------------- the log
    def note(self, stage: str, run: int, sleep: bool = True) -> None:
        """Write a change of the display's state to the log, once. ``run``: which start of the display
        program shows it, 0 = none. ``sleep``: False if the user does not want the monitor to sleep."""
        if not run:
            self._logged, self._logged_text = None, ""
            return
        # The start and end of a movie profile are worth a line even if the screen stays bright.
        key = (run, stage, bool(self._movie))
        old, self._logged = self._logged, key
        if key == old:
            return
        text = stage if stage != "sleep" or sleep else "sleep (switched off in the settings: the moving sentence)"
        was = f"{old[1]} -> " if old and old[0] == run and old[1] != stage else ""
        logger.info("[display] Screen: %s%s (%s)", was, text, self.why)
        self._logged_text = f"{text} since {datetime.now().astimezone():%Y-%m-%d %H:%M:%S} ({self.why})"

    def note_settings(self, cfg: HydraConfig) -> None:
        """Write the new values when a setting of the status screen changed."""
        new = setting_words(cfg)
        old, self._settings = self._settings, new
        if changed := [f"{k} {old[k]} -> {new[k]}" for k in SETTINGS if old and old[k] != new[k]]:
            logger.info("[display] Screen settings: %s", ", ".join(changed))

    def summary(self, cfg: HydraConfig) -> str:
        """For the head of a downloaded log: the settings, and the state if a display is on."""
        words = setting_words(cfg)
        settings = ", ".join(f"{k} {words[k]}" for k in SETTINGS)
        return f"{settings} | state: {self._logged_text or 'no display is on'}"


async def has_sound(state, main: bool) -> bool:
    return bool(await what_plays(state, main))


async def what_plays(state, main: bool) -> str:
    """What sound passes through this box now, in words, or "". Paused music does not count."""
    stream = state.orchestrator.stream
    if getattr(state.orchestrator, "locked_by", ""):
        return "Subwoofer Tuning is open"
    line = stream.active_source == "usb_input"
    if not stream.active_source or stream.state == "idle" or (not line and stream.state != "playing"):
        return ""
    if main and not line:
        return "music playing"  # a quiet passage is still music
    # A line input, and a box fed by the network, may run on with nothing in it.
    peak = await status.line_peak_db()
    return ("line input" if line else "sound playing") if peak is None or peak > status.SOUND_DBFS else ""


async def keep_time(state) -> None:
    """The main box's timers run also while no display asks. A follower's need no such help, and must
    not be fed an old answer from the main box."""
    cfg = state.config_store.get()
    state.kiosk_rest.note_settings(cfg)
    if source.main_box(state, cfg) is None:
        await update(state)


async def update(state, answer: dict | None = None) -> dict:
    """The panel block for this box's display. ``answer``: what the main box said, if this is not it."""
    cfg: HydraConfig = state.config_store.get()
    rest: Rest = state.kiosk_rest
    main = source.main_box(state, cfg) is None
    sound = await what_plays(state, main)
    if main:
        stage = rest.main_stage(sound=sound, movie=movie_profile(cfg), mark=settings_mark(cfg), controls=(cfg.volume.current_volume, cfg.volume.muted))
    else:
        answer = answer or {}
        stage = rest.follower_stage(sound=sound, main_browsed_s=int(answer.get("browsed_s", LONG_AGO)), lost=answer.get("mode") == "message")
    if _hdmi_audio_plays(state, cfg):
        if stage != "bright":
            rest.why = "sound plays over HDMI"
        stage = "bright"
    panel = rest.panel(cfg, stage)
    rest.note(panel["stage"], state.kiosk_display.run_shown, panel["sleep"])
    return panel
