"""When the display on this box is bright, dimmed or asleep.

Each box decides for its own display:

* The main box (Master, leader or a single box), music: awake while something streams, the line input
  carries sound or somebody uses it; asleep after ``MUSIC_IDLE_S`` without that.
* The main box, movie profile: ``MOVIE_BRIGHT_S`` bright, ``MOVIE_DIM_S`` dimmed, then asleep, whatever
  plays. A change of the settings or use of the web page starts this again; the volume does not.
* A follower or rear box: awake while sound passes through it or somebody uses its page or the main box's;
  asleep after ``FOLLOWER_IDLE_S``.

A monitor that is playing this box's sound over HDMI is never dimmed or put to sleep.
"""

from __future__ import annotations

import hashlib
import json
import time

from app.config import HydraConfig
from app.kiosk import source, status
from app.kiosk.supervisor import _hdmi_audio_plays

MUSIC_IDLE_S = 10 * 60.0
MOVIE_BRIGHT_S = 2 * 60.0
MOVIE_DIM_S = 5 * 60.0
FOLLOWER_IDLE_S = 60.0
BROWSING_S = 60.0  # the web page reports use at most every 30 seconds
LONG_AGO = 10**9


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

    def touch(self) -> None:
        """Somebody uses this box's web page."""
        self._touched = self._busy = self._cycle = self._now()

    def browsed_s(self) -> int:
        return LONG_AGO if self._touched is None else round(self._now() - self._touched)

    def try_out(self, panel: dict, seconds: float) -> None:
        """Show one look for a moment, so that it can be judged in front of the display."""
        self._try = (self._now() + seconds, panel)

    def main_stage(self, *, sound: bool, movie: bool, mark: str, controls: object) -> str:
        now = self._now()
        changed = self._movie is not None and movie != self._movie or bool(self._mark) and mark != self._mark
        if changed:
            self._busy = self._cycle = now
        elif controls != self._controls and self._controls is not None and not movie:
            self._busy = now
        self._movie, self._mark, self._controls = movie, mark, controls
        if sound:
            self._busy = now
        if movie:
            age = now - self._cycle
            return "bright" if age < MOVIE_BRIGHT_S else "dim" if age < MOVIE_BRIGHT_S + MOVIE_DIM_S else "sleep"
        return "bright" if now - self._busy < MUSIC_IDLE_S else "sleep"

    def follower_stage(self, *, sound: bool, main_browsed_s: int, lost: bool) -> str:
        now = self._now()
        if sound or main_browsed_s < BROWSING_S:
            self._busy = now
        # A message that the main box is missing stays long enough to be read.
        return "bright" if now - self._busy < (MUSIC_IDLE_S if lost else FOLLOWER_IDLE_S) else "sleep"

    def panel(self, cfg: HydraConfig, stage: str) -> dict:
        s = cfg.system
        out = {"stage": stage, "sleep": s.screen_sleep, "look": s.screen_dim_look, "backlight": s.screen_backlight, "dim_backlight": s.screen_dim_backlight}
        if self._try and self._now() < self._try[0]:
            out.update(self._try[1])
        return out


async def has_sound(state, main: bool) -> bool:
    """Does sound pass through this box now? Paused music does not count."""
    stream = state.orchestrator.stream
    if getattr(state.orchestrator, "locked_by", ""):
        return True  # Subwoofer Tuning is open
    line = stream.active_source == "usb_input"
    if not stream.active_source or stream.state == "idle" or (not line and stream.state != "playing"):
        return False
    if main and not line:
        return True  # a quiet passage is still music
    # A line input, and a box fed by the network, may run on with nothing in it.
    peak = await status.line_peak_db()
    return peak is None or peak > status.SOUND_DBFS


async def keep_time(state) -> None:
    """The main box's timers run also while no display asks. A follower's need no such help, and must
    not be fed an old answer from the main box."""
    if source.main_box(state, state.config_store.get()) is None:
        await update(state)


async def update(state, answer: dict | None = None) -> dict:
    """The panel block for this box's display. ``answer``: what the main box said, if this is not it."""
    cfg: HydraConfig = state.config_store.get()
    rest: Rest = state.kiosk_rest
    main = source.main_box(state, cfg) is None
    sound = await has_sound(state, main)
    if main:
        stage = rest.main_stage(sound=sound, movie=movie_profile(cfg), mark=settings_mark(cfg), controls=(cfg.volume.current_volume, cfg.volume.muted))
    else:
        answer = answer or {}
        stage = rest.follower_stage(sound=sound, main_browsed_s=int(answer.get("browsed_s", LONG_AGO)), lost=answer.get("mode") == "message")
    if _hdmi_audio_plays(state, cfg):
        stage = "bright"
    return rest.panel(cfg, stage)
