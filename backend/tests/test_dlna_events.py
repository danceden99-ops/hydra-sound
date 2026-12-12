"""DLNA playback detection: gmediarender log lines -> orchestrator play/pause/stop events."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.audio.camilladsp import CamillaDSPManager
from app.audio.pipeline import AudioPipelineManager
from app.config import HydraConfig
from app.orchestrator.manager import StreamOrchestrator
from app.renderers.dlna import DLNARenderer, format_from_uri, parse_track_metadata

TS = "2026-12-11 16:08:51.123456"


def _info(category: str, message: str) -> str:
    """A line as gmediarender prints it with --logfile=stdout (after Hydra strips it)."""
    return f"INFO  [{TS} | {category}] {message}"


@pytest.fixture
def dlna(monkeypatch: pytest.MonkeyPatch) -> tuple[DLNARenderer, list[dict]]:
    renderer = DLNARenderer()
    sent: list[dict] = []
    monkeypatch.setattr(renderer, "_post", lambda payload: sent.append(payload))
    return renderer, sent


def test_format_from_uri() -> None:
    assert format_from_uri("http://192.168.121.222:5901/stream/swyh.flac") == "FLAC"
    assert format_from_uri("http://pc:5901/stream/swyh.wav?bd=16") == "WAV (PCM)"
    assert format_from_uri("http://pc/track.MP3") == "MP3"
    assert format_from_uri("http://pc/stream") == "DLNA stream"
    assert format_from_uri("") == ""


def test_parse_track_metadata_raw_and_escaped() -> None:
    raw = (
        '<DIDL-Lite><item><dc:title>Fatal &amp; Co</dc:title>'
        "<upnp:artist>Some Band</upnp:artist></item></DIDL-Lite>"
    )
    assert parse_track_metadata(raw) == ("Fatal & Co", "Some Band")
    escaped = raw.replace("<", "&lt;").replace(">", "&gt;")
    assert parse_track_metadata(escaped) == ("Fatal & Co", "Some Band")
    assert parse_track_metadata("") == ("", "")


def test_play_pause_resume_stop_sequence(dlna) -> None:
    renderer, sent = dlna
    renderer._update_connection_state(
        _info("gstreamer", "Set uri to 'http://192.168.121.222:5901/stream/swyh.flac'")
    )
    renderer._update_connection_state(_info("transport", "TransportState: TRANSITIONING"))
    assert sent == []  # buffering phase is not "playing" yet

    renderer._update_connection_state(_info("transport", "TransportState: PLAYING"))
    assert [e["event"] for e in sent] == ["play"]
    assert sent[0]["incoming_format"] == "FLAC"
    assert renderer.connection_status == "connected"

    # Repeated state lines must not produce duplicate events.
    renderer._update_connection_state(_info("transport", "TransportState: PLAYING"))
    renderer._update_connection_state(_info("transport", "TransportState: PAUSED_PLAYBACK"))
    renderer._update_connection_state(_info("transport", "TransportState: PLAYING"))
    renderer._update_connection_state(_info("transport", "TransportState: STOPPED"))
    assert [e["event"] for e in sent] == ["play", "pause", "play", "stop"]
    assert renderer.connection_status == "advertising"


def test_stop_without_play_is_ignored(dlna) -> None:
    renderer, sent = dlna
    renderer._update_connection_state(_info("transport", "TransportState: STOPPED"))
    assert sent == []


def test_metadata_after_play_is_forwarded_and_titles_do_not_flag_errors(dlna) -> None:
    renderer, sent = dlna
    renderer._update_connection_state(_info("transport", "TransportState: PLAYING"))
    renderer._update_connection_state(
        _info(
            "transport",
            "CurrentTrackMetaData: <DIDL-Lite><dc:title>Fatal ERROR: Live</dc:title>"
            "<upnp:artist>Band</upnp:artist></DIDL-Lite>",
        )
    )
    assert sent[-1] == {"event": "metadata", "title": "Fatal ERROR: Live", "artist": "Band"}
    assert renderer.connection_status == "connected"  # title text did not trip error state


def test_info_lines_are_not_logged_but_errors_are(dlna) -> None:
    renderer, _ = dlna
    assert renderer._should_log_line(_info("gstreamer", "Query volume fraction: 1.0")) is False
    assert renderer._should_log_line("ERROR [x | gstreamer] Can't typefind stream") is True
    assert renderer._should_log_line("Ready for rendering ('Hydra Sound')") is True


def test_adapter_stop_releases_lock_when_playing(dlna) -> None:
    renderer, sent = dlna
    renderer._update_connection_state(_info("transport", "TransportState: PLAYING"))
    renderer.stop()
    assert [e["event"] for e in sent] == ["play", "stop"]
    renderer.stop()  # idempotent: nothing further to report
    assert [e["event"] for e in sent] == ["play", "stop"]


def test_build_command_enables_stdout_logging() -> None:
    cfg = HydraConfig()
    cmd = DLNARenderer().build_command(cfg, "hw:0,0")
    assert "--logfile=stdout" in cmd
    assert cmd[0] == "gmediarender"


def test_real_session_lines_from_swyh_rs_stream(dlna) -> None:
    """Condensed from the log of a swyh-rs -> Hydra Sound FLAC session."""
    renderer, sent = dlna
    lines = [
        "gmediarender 0.3 started [ gmediarender 0.3 (libupnp-17.2.0) ].",
        _info("main", "Ready for rendering ('Hydra Sound'; uuid=GMediaRender-1_0-000-000-002)."),
        _info("gstreamer", "Set uri to 'http://192.168.121.222:5901/stream/swyh.flac'"),
        _info("transport", "TransportState: TRANSITIONING"),
        _info("transport", "TransportState: PLAYING"),
        _info("control", "Volume: 100"),
        _info("transport", "TransportState: STOPPED"),
    ]
    for line in lines:
        renderer._update_connection_state(line)
    assert [e["event"] for e in sent] == ["play", "stop"]


@pytest.mark.asyncio
async def test_dlna_events_drive_the_orchestrator_display() -> None:
    cfg = HydraConfig()
    orch = StreamOrchestrator(AudioPipelineManager(CamillaDSPManager()))

    res = await orch.handle_renderer_event(
        "dlna", "play", cfg, incoming_format="FLAC", title="Song", artist="Band"
    )
    assert res["accepted"] is True
    assert orch.stream.active_source == "dlna"
    assert orch.stream.state == "playing"
    assert orch.stream.incoming_format == "FLAC"

    await orch.handle_renderer_event("dlna", "pause", cfg)
    assert orch.stream.state == "paused"
    await orch.handle_renderer_event("dlna", "play", cfg, incoming_format="FLAC")
    assert orch.stream.state == "playing"
    await orch.handle_renderer_event("dlna", "stop", cfg)
    assert orch.stream.active_source is None
    assert orch.stream.state == "idle"


def test_upnp_event_xml_dump_is_not_logged(dlna) -> None:
    renderer, _ = dlna
    for line in (
        '<Event xmlns="urn:schemas-upnp-org:metadata-1-0/AVT/">',
        '<InstanceID val="0">',
        '<TransportState val="STOPPED"></TransportState>',
        "</Event>",
    ):
        assert renderer._should_log_line(line) is False
    assert renderer._should_log_line("ERROR [x | upnp] something <b>broke</b>") is True
