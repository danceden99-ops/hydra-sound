"""DLNA playback detection: gmediarender log lines -> orchestrator play/pause/stop events."""

from __future__ import annotations

import sys
import urllib.error
import uuid
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.audio.camilladsp import CamillaDSPManager
from app.audio.pipeline import AudioPipelineManager
from app.config import HydraConfig
from app.orchestrator.manager import StreamOrchestrator
from app.renderers import dlna as dlna_module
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


# ---------------------------------------------------------------------------
# Hardening: per-device identity and reliable event delivery
# ---------------------------------------------------------------------------


def test_device_uuid_is_stable_valid_and_per_machine(tmp_path: Path) -> None:
    a = tmp_path / "id-a"
    b = tmp_path / "id-b"
    a.write_text("0123456789abcdef0123456789abcdef\n")
    b.write_text("fedcba9876543210fedcba9876543210\n")

    first = dlna_module.device_uuid(a)
    assert first == dlna_module.device_uuid(a)  # identical across restarts
    assert first != dlna_module.device_uuid(b)  # different units never collide
    assert str(uuid.UUID(first)) == first  # a real UUID, not an ad-hoc string


def test_device_uuid_falls_back_to_mac_then_to_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "no-machine-id"
    monkeypatch.setattr(dlna_module.uuid, "getnode", lambda: 0x021A2B3C4D5E)
    assert dlna_module.device_uuid(missing) == dlna_module.device_uuid(missing)
    assert dlna_module.device_uuid(missing) is not None

    # Python invents a random id (multicast bit set) when it finds no MAC: unusable.
    monkeypatch.setattr(dlna_module.uuid, "getnode", lambda: 0x021A2B3C4D5E | (1 << 40))
    assert dlna_module.device_uuid(missing) is None


def test_build_command_passes_uuid_only_when_supported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dlna_module, "device_uuid", lambda *a, **k: "fixed-uuid")
    renderer = DLNARenderer()

    monkeypatch.setattr(renderer, "_supports_option", lambda opt: True)
    cmd = renderer.build_command(HydraConfig(), "hw:0,0")
    assert cmd[cmd.index("--uuid") + 1] == "fixed-uuid"

    monkeypatch.setattr(renderer, "_supports_option", lambda opt: False)  # old gmediarender
    assert "--uuid" not in renderer.build_command(HydraConfig(), "hw:0,0")

    monkeypatch.setattr(renderer, "_supports_option", lambda opt: True)
    monkeypatch.setattr(dlna_module, "device_uuid", lambda *a, **k: None)  # no stable id
    assert "--uuid" not in renderer.build_command(HydraConfig(), "hw:0,0")


def test_option_detection_reads_help_once_and_handles_missing_binary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    renderer = DLNARenderer()
    monkeypatch.setattr(dlna_module.shutil, "which", lambda name: None)
    assert renderer._supports_option("--uuid") is False  # not installed

    renderer = DLNARenderer()
    calls: list[list[str]] = []

    class Result:
        stdout = "  -u, --uuid=UUID   UUID to advertise\n  --gstout-audiopipe=PIPE\n"
        stderr = ""

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return Result()

    monkeypatch.setattr(dlna_module.shutil, "which", lambda name: "/usr/bin/gmediarender")
    monkeypatch.setattr(dlna_module.subprocess, "run", fake_run)
    assert renderer._supports_option("--uuid") is True
    assert renderer._supports_audiopipe() is True
    assert renderer._supports_option("--no-such-flag") is False
    assert len(calls) == 1  # cached


class _OkResponse:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_event_post_retries_transient_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    renderer = DLNARenderer()
    monkeypatch.setattr(dlna_module.time, "sleep", lambda s: None)
    attempts: list[int] = []

    def flaky(req, timeout=0):
        attempts.append(1)
        if len(attempts) < 3:
            raise urllib.error.URLError("connection refused")
        return _OkResponse()

    monkeypatch.setattr(dlna_module.urllib.request, "urlopen", flaky)
    assert renderer._post_event({"source": "dlna", "event": "stop"}) is True
    assert len(attempts) == 3  # a lost "stop" would leave the stream lock stuck


def test_event_post_gives_up_and_does_not_retry_refusals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    renderer = DLNARenderer()
    monkeypatch.setattr(dlna_module.time, "sleep", lambda s: None)
    attempts: list[int] = []

    def down(req, timeout=0):
        attempts.append(1)
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(dlna_module.urllib.request, "urlopen", down)
    assert renderer._post_event({"event": "play"}) is False
    assert len(attempts) == dlna_module.EVENT_POST_ATTEMPTS

    attempts.clear()

    def refused(req, timeout=0):
        attempts.append(1)
        raise urllib.error.HTTPError(req.full_url, 422, "bad", {}, None)

    monkeypatch.setattr(dlna_module.urllib.request, "urlopen", refused)
    assert renderer._post_event({"event": "play"}) is False
    assert len(attempts) == 1  # the orchestrator answered; repeating cannot help
