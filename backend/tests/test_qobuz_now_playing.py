"""Qobuz (pibuz) now-playing info: title/artist/album/artwork come from pibuz's /api/now-playing."""

from __future__ import annotations

import io
import json
import time
import urllib.error

import pytest
from app.renderers import qobuz as qobuz_mod
from app.renderers.qobuz import QobuzRenderer

TRACK = {
    "id": 371707420,
    "title": "Bird on a Wire",
    "version": "Digitally Remastered",
    "artist": "Leonard Cohen",
    "album": "Songs from a Room",
    "artwork_url": "https://static.qobuz.com/images/covers/ab/cd/abcd_600.jpg",
    "duration_secs": 272,
}

# Real pibuz 2.8.1 log lines (from a Hydra log), as Hydra's adapter sees them.
LINE_STARTING = "2026-11-27 18:31:23.821 INFO  qbz_player::player Audio thread: starting streaming playback for track 371707420 (44100Hz, 2 channels, 272s, start=0s)"
LINE_RESUMED = "2026-11-27 18:31:24.303 INFO  qbz_player::player Audio thread: resumed"
LINE_PAUSED = "2026-11-27 18:31:30.097 INFO  qbz_player::player Audio thread: paused at 5s"
LINE_GAPLESS = "2026-11-27 18:35:00.001 INFO  qbz_player::player::playback_engine [ALSA Direct Engine] Gapless transition to the next source"


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def pibuz(monkeypatch):
    """A fake pibuz control API plus a capture of the events sent to Hydra."""
    state = {"reply": {"playback": {"is_playing": True}, "track": dict(TRACK)}, "fail": False, "urls": []}
    events: list[dict] = []

    def fake_urlopen(req, timeout=2):
        url = req if isinstance(req, str) else req.full_url
        state["urls"].append(url)
        if state["fail"]:
            raise urllib.error.URLError("connection refused")
        return _Resp(json.dumps(state["reply"]).encode())

    monkeypatch.setattr(qobuz_mod.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(qobuz_mod, "_post_qobuz_event", events.append)
    state["events"] = events
    return state


def _wait_for(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_fetch_reads_track_fields_and_joins_the_version(pibuz) -> None:
    info = QobuzRenderer.fetch_now_playing()
    assert info == {
        "track_id": 371707420,
        "title": "Bird on a Wire (Digitally Remastered)",
        "artist": "Leonard Cohen",
        "album": "Songs from a Room",
        "artwork_url": TRACK["artwork_url"],
    }
    assert pibuz["urls"] == ["http://127.0.0.1:8182/api/now-playing"]


def test_version_already_in_title_is_not_repeated(pibuz) -> None:
    pibuz["reply"]["track"]["title"] = "Bird on a Wire (Digitally Remastered)"
    assert QobuzRenderer.fetch_now_playing()["title"] == "Bird on a Wire (Digitally Remastered)"


@pytest.mark.parametrize(
    "reply",
    [
        {"playback": {}, "track": None},  # nothing loaded
        {"playback": {}, "track": {"id": 1, "title": "", "artist": ""}},  # no usable text
        ["not", "a", "dict"],
    ],
)
def test_no_track_gives_none(pibuz, reply) -> None:
    pibuz["reply"] = reply
    assert QobuzRenderer.fetch_now_playing() is None


def test_unreachable_api_gives_none_and_sends_nothing(pibuz) -> None:
    pibuz["fail"] = True
    r = QobuzRenderer()
    assert QobuzRenderer.fetch_now_playing() is None
    assert r.refresh_metadata() is False
    assert pibuz["events"] == []


def test_refresh_sends_a_metadata_event_once_per_track(pibuz) -> None:
    r = QobuzRenderer()
    assert r.refresh_metadata() is True
    assert pibuz["events"] == [
        {
            "source": "qobuz",
            "event": "metadata",
            "title": "Bird on a Wire (Digitally Remastered)",
            "artist": "Leonard Cohen",
            "album": "Songs from a Room",
            "artwork_url": TRACK["artwork_url"],
        }
    ]
    assert r.refresh_metadata() is False, "same track must not be re-sent"
    assert r.refresh_metadata(force=True) is True
    pibuz["reply"]["track"] = {**TRACK, "id": 371713260, "title": "Famous Blue Raincoat", "version": None}
    assert r.refresh_metadata() is True
    assert pibuz["events"][-1]["title"] == "Famous Blue Raincoat"


def test_empty_fields_are_left_out_of_the_event(pibuz) -> None:
    pibuz["reply"]["track"] = {"id": 5, "title": "Untitled", "artist": "", "album": "", "artwork_url": None}
    QobuzRenderer().refresh_metadata()
    assert pibuz["events"] == [{"source": "qobuz", "event": "metadata", "title": "Untitled"}]


def test_play_line_triggers_a_lookup_after_the_play_event(pibuz) -> None:
    r = QobuzRenderer()
    try:
        r._update_connection_state(LINE_RESUMED)
        assert pibuz["events"][0]["event"] == "play"
        assert _wait_for(lambda: any(e["event"] == "metadata" for e in pibuz["events"]))
        meta = [e for e in pibuz["events"] if e["event"] == "metadata"]
        assert meta[0]["artist"] == "Leonard Cohen"
        assert r._playing.is_set()
    finally:
        r.stop()


def test_track_start_and_gapless_lines_trigger_a_lookup(pibuz) -> None:
    for line in (LINE_STARTING, LINE_GAPLESS):
        pibuz["events"].clear()
        r = QobuzRenderer()
        r._update_connection_state(line)
        assert _wait_for(lambda: any(e["event"] == "metadata" for e in pibuz["events"])), line
        r.stop()


def test_pause_and_stop_end_the_poll(pibuz, monkeypatch) -> None:
    monkeypatch.setattr(qobuz_mod, "NOW_PLAYING_POLL_S", 0.05)
    r = QobuzRenderer()
    r._update_connection_state(LINE_RESUMED)
    assert r._playing.is_set()
    # the poll picks up a gapless change with no log line at all
    pibuz["reply"]["track"] = {**TRACK, "id": 2, "title": "Next Song", "version": None}
    assert _wait_for(lambda: any(e.get("title") == "Next Song" for e in pibuz["events"]))
    r._update_connection_state(LINE_PAUSED)
    assert not r._playing.is_set()
    assert _wait_for(lambda: not r._poller.is_alive(), timeout=1.0)
    r._update_connection_state(LINE_RESUMED)
    assert r._playing.is_set()
    r.stop()
    assert not r._playing.is_set() and r._last_meta is None


def test_metadata_event_updates_the_now_playing_state() -> None:
    """End to end through the orchestrator: what the adapter sends shows up as stream info."""
    import asyncio

    from app.audio.camilladsp import CamillaDSPManager
    from app.audio.pipeline import AudioPipelineManager
    from app.config import HydraConfig
    from app.orchestrator.manager import StreamOrchestrator

    cfg = HydraConfig()
    orch = StreamOrchestrator(AudioPipelineManager(CamillaDSPManager()))

    async def run() -> None:
        await orch.handle_renderer_event("qobuz", "play", cfg)
        await orch.handle_renderer_event(
            "qobuz", "metadata", cfg, title="Bird on a Wire", artist="Leonard Cohen", album="Songs from a Room", artwork_url=TRACK["artwork_url"]
        )

    asyncio.run(run())
    assert orch.stream.active_source == "qobuz"
    assert (orch.stream.title, orch.stream.artist, orch.stream.album) == ("Bird on a Wire", "Leonard Cohen", "Songs from a Room")
    assert orch.stream.artwork_url == TRACK["artwork_url"]
