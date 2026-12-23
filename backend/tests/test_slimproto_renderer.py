"""Slimproto adapter: command line, log-driven playback events, filtering, versions.

The log lines below were captured from a real squeezelite 2.0.0-1613 run
(-d slimproto=debug -d output=info -d stream=info -d decode=info).
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import pytest
from app.config import HydraConfig, SlimprotoConfig
from app.renderers import slimproto as sp
from app.renderers.base import MAX_LOG_LINE, truncate_log_line
from app.renderers.slimproto import SlimprotoRenderer
from pydantic import ValidationError


def L(func: str, msg: str, n: int = 100) -> str:
    return f"[15:06:48.257072] {func}:{n} {msg}"


CONNECTING = L("slimproto", "connecting to 127.0.0.1:3483", 903)
CONNECTED = L("slimproto", "connected", 942)
UNABLE = L("slimproto", "unable to connect to server 0", 928)
STRM_Q = L("process_strm", "strm command q", 281)
STRM_F = L("process_strm", "strm command f", 281)
STRM_S = L("process_strm", "strm command s", 281)
STRM_P = L("process_strm", "strm command p", 281)
STRM_U = L("process_strm", "strm command u", 281)
STAT_S = L("sendSTAT", "STAT: STMs", 195)
STAT_P = L("sendSTAT", "STAT: STMp", 195)
STAT_R = L("sendSTAT", "STAT: STMr", 195)
STAT_U = L("sendSTAT", "STAT: STMu", 195)
CODEC_FLAC = L("codec_open", "codec open: 'f'", 278)
RATE_96 = L("_output_frames", "track start sample rate: 96000 replay_gain: 0", 153)
RATE_44 = L("_output_frames", "track start sample rate: 44100 replay_gain: 0", 153)


@pytest.fixture
def renderer(monkeypatch):
    monkeypatch.setattr(sp, "STOP_DEBOUNCE_S", 0.05)
    r = SlimprotoRenderer()
    r.events = []
    monkeypatch.setattr(r._events, "post", r.events.append)
    return r


def feed(r, *lines):
    for line in lines:
        r._update_connection_state(line)


def wait_for_stop(r):
    time.sleep(0.2)


# --- command line ---------------------------------------------------------------


def test_default_config_is_off_and_valid():
    cfg = HydraConfig()
    assert cfg.renderers.slimproto.enabled is False
    assert cfg.renderers.slimproto.dsd == "off"


def test_build_command_defaults(monkeypatch, tmp_path):
    monkeypatch.setattr(sp, "MACHINE_ID_PATH", tmp_path / "none")
    cfg = HydraConfig()
    cfg.renderers.slimproto.enabled = True
    cmd = SlimprotoRenderer().build_command(cfg, "camilladsp")
    assert cmd[0] == "squeezelite"
    assert cmd[cmd.index("-n") + 1] == "Hydra Sound"
    assert cmd[cmd.index("-o") + 1] == "camilladsp"
    assert cmd[cmd.index("-C") + 1] == "5"
    assert "-s" not in cmd and "-D" not in cmd and "-m" not in cmd
    assert "slimproto=debug" in cmd and "all=debug" not in cmd


def test_build_command_options(monkeypatch, tmp_path):
    mid = tmp_path / "machine-id"
    mid.write_text("abc123\n")
    monkeypatch.setattr(sp, "MACHINE_ID_PATH", mid)
    real = sp.device_mac
    monkeypatch.setattr(sp, "device_mac", lambda: real(mid))
    cfg = HydraConfig()
    s = cfg.renderers.slimproto
    s.server, s.dsd, s.debug_log, s.idle_close_seconds = "lms.local:9090", "dop", True, 20
    cmd = SlimprotoRenderer().build_command(cfg, "hw:1,0")
    assert cmd[cmd.index("-s") + 1] == "lms.local:9090"
    assert "-D" in cmd
    assert cmd[cmd.index("-C") + 1] == "20"
    assert cmd[cmd.index("-d") + 1] == "all=debug"
    assert cmd[cmd.index("-o") + 1].startswith("hw:CARD=") or cmd[cmd.index("-o") + 1] == "hw:1,0"
    assert len(cmd[cmd.index("-m") + 1].split(":")) == 6


def test_device_mac_stable_unique_and_local(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_text("aaaa\n")
    b.write_text("bbbb\n")
    mac = sp.device_mac(a)
    assert mac == sp.device_mac(a)
    assert mac != sp.device_mac(b)
    first = int(mac.split(":")[0], 16)
    assert first & 0x02 and not first & 0x01  # locally administered, unicast
    assert sp.device_mac(tmp_path / "missing") is None
    empty = tmp_path / "e"
    empty.write_text("\n")
    assert sp.device_mac(empty) is None


@pytest.mark.parametrize("bad", ["-s evil", "a b", "host;rm", "-x", "h" * 300])
def test_server_validation_rejects_unsafe(bad):
    with pytest.raises(ValidationError):
        SlimprotoConfig(server=bad)


@pytest.mark.parametrize("good", ["", "lms", "192.168.1.5", "lms.local:9090", "[fe80::1]:3483"])
def test_server_validation_accepts(good):
    assert SlimprotoConfig(server=good).server == good


# --- versions -------------------------------------------------------------------


def test_parse_version_and_build_options():
    banner = "Squeezelite 2.0.0-1613, Copyright 2012-2015 Adrian Smith, 2015-2026 Ralph Irving.\n"
    assert sp.parse_version(banner) == "2.0.0-1613"
    assert sp.parse_version("nothing") is None
    opts = "Build options: LINUX ALSA EVENTFD RESAMPLE FFMPEG OPUS VISEXPORT DSD SSL\n"
    assert sp.parse_build_options(opts)[-2:] == ["DSD", "SSL"]
    assert sp.parse_build_options("") == []
    assert sp.build_number("2.0.0-1613") == 1613
    assert sp.build_number("2.0.0") is None and sp.build_number(None) is None


def test_gain_percent():
    assert sp.gain_percent(65536) == 100
    assert sp.gain_percent(32768) == 50


# --- playback events ------------------------------------------------------------


def test_play_event_carries_codec_and_rate(renderer):
    feed(renderer, CONNECTED, CODEC_FLAC, RATE_96, STRM_S, STAT_S)
    assert renderer.events == [
        {"event": "play", "incoming_format": "FLAC", "incoming_rate": 96000}
    ]
    assert renderer.connection_status == "connected"
    assert renderer.connection_detail == "Streaming"


def test_pause_resume_stop(renderer):
    feed(renderer, CODEC_FLAC, RATE_44, STAT_S, STAT_P)
    assert [e["event"] for e in renderer.events] == ["play", "pause"]
    feed(renderer, STRM_U, STAT_R)
    assert [e["event"] for e in renderer.events] == ["play", "pause", "play"]
    feed(renderer, STRM_Q)
    wait_for_stop(renderer)
    assert [e["event"] for e in renderer.events][-1] == "stop"


def test_track_change_flush_then_start_is_not_a_stop(renderer):
    feed(renderer, CODEC_FLAC, RATE_96, STAT_S)
    # next track: server flushes, stops, then starts a new stream
    feed(renderer, STRM_F, STRM_Q, STRM_S)
    wait_for_stop(renderer)
    assert [e["event"] for e in renderer.events] == ["play"]


def test_end_of_audio_underrun_stops_after_debounce(renderer):
    feed(renderer, CODEC_FLAC, RATE_96, STAT_S, STAT_U)
    assert [e["event"] for e in renderer.events] == ["play"]
    wait_for_stop(renderer)
    assert [e["event"] for e in renderer.events] == ["play", "stop"]


def test_gapless_rate_change_posts_metadata_not_second_play(renderer):
    feed(renderer, CODEC_FLAC, RATE_96, STAT_S)
    feed(renderer, RATE_44)
    assert [e["event"] for e in renderer.events] == ["play", "metadata"]
    assert renderer.events[1]["incoming_rate"] == 44100
    feed(renderer, RATE_44)  # same format again: nothing new
    assert len(renderer.events) == 2


def test_stop_without_play_reports_nothing(renderer):
    feed(renderer, STRM_Q)
    wait_for_stop(renderer)
    assert renderer.events == []


def test_pause_when_not_playing_ignored(renderer):
    feed(renderer, STAT_P)
    assert renderer.events == []


def test_stop_after_stop_not_repeated(renderer):
    feed(renderer, STAT_S, STRM_Q)
    wait_for_stop(renderer)
    feed(renderer, STRM_Q)
    wait_for_stop(renderer)
    assert [e["event"] for e in renderer.events] == ["play", "stop"]


def test_dsd_label_uses_dop_setting(renderer):
    cfg = HydraConfig()
    cfg.renderers.slimproto.dsd = "dop"
    renderer._last_cfg = cfg
    feed(renderer, L("codec_open", "codec open: 'd'"), L("_output_frames", "track start sample rate: 176400 replay_gain: 0"), STAT_S)
    assert renderer.events[0]["incoming_format"] == "DSD (DoP)"


def test_stop_releases_lock_only_if_playing(renderer):
    renderer.stop()
    assert renderer.events == []
    feed(renderer, STAT_S)
    renderer.stop()
    assert [e["event"] for e in renderer.events] == ["play", "stop"]


# --- server connection state ----------------------------------------------------


def test_connection_state_follows_server_link(renderer):
    feed(renderer, CONNECTING, UNABLE)
    assert renderer.connection_status == "advertising"
    assert "Waiting" in renderer.connection_detail
    feed(renderer, CONNECTED)
    assert renderer.connection_status == "connected"
    assert "127.0.0.1:3483" in renderer.connection_detail


# --- logging --------------------------------------------------------------------


def test_normal_log_filter_keeps_signal_drops_chatter(renderer):
    keep = [
        CONNECTING,
        CONNECTED,
        L("alsa_open", "opened device null using format: S32_LE sample rate: 96000 mmap: 1"),
        L("output_thread", "open output device: null"),
        L("output_thread", "disabling output"),
        L("slimproto_run", "error reading from socket: closed"),
        "ALSA lib pcm.c: Unknown error",
    ]
    drop = [
        STRM_S,
        STAT_S,
        CODEC_FLAC,
        RATE_96,
        L("output_init_common", "idle timeout: 5000"),
        L("process", "strm"),
        L("process_audg", "audg gainL: 65536 gainR: 65536 adjust: 1"),
        "Content-type: audio/flac",
    ]
    assert all(renderer._should_log_line(x) for x in keep)
    assert not any(renderer._should_log_line(x) for x in drop)


def test_unable_to_connect_logged_once_per_outage(renderer):
    feed(renderer, UNABLE)
    assert renderer._should_log_line(UNABLE)
    feed(renderer, UNABLE)
    assert not renderer._should_log_line(UNABLE)
    feed(renderer, CONNECTED, UNABLE)
    assert renderer._should_log_line(UNABLE)


def test_raw_mode_logs_everything_except_keepalive(renderer):
    renderer._raw = True
    assert renderer._should_log_line(STRM_S)
    assert renderer._should_log_line("Content-type: audio/flac")
    assert renderer._should_log_line(L("sendSTAT", "STAT: STMs", 195))
    assert renderer._should_log_line(L("sendSTAT", "STAT: STMo", 195))  # underrun stays visible
    assert not renderer._should_log_line(L("sendSTAT", "STAT: STMt", 195))
    assert not renderer._should_log_line(L("process_strm", "strm command t", 281))
    assert not renderer._should_log_line(L("process", "strm", 533))
    assert not renderer._should_log_line(L("process", "audg", 533))
    assert not renderer._should_log_line(L("discover_server", "sending discovery", 800))
    assert renderer._should_log_line(L("process_strm", "strm command s", 281))


def test_first_track_start_is_logged_once(renderer, caplog):
    caplog.set_level(logging.INFO, logger="app.renderers.slimproto")
    feed(
        renderer,
        L("process_strm", "strm command s", 281),
        L("codec_open", "codec open: 'f'", 278),
        L("_output_frames", "track start sample rate: 96000 replay_gain: 0", 153),
    )
    assert caplog.text.count("track start: FLAC 96000 Hz") == 1
    assert "stream format changed" not in caplog.text
    feed(renderer, L("_output_frames", "track start sample rate: 44100 replay_gain: 0", 153))
    assert "stream format changed" in caplog.text


def test_stream_source_logged_without_query_string(renderer, caplog):
    caplog.set_level(logging.INFO, logger="app.renderers.slimproto")
    feed(
        renderer,
        L("stream_sock", "header: GET /stream.flac?player=02:00:00:00:00:01&token=secret HTTP/1.0", 929),
        "Host: 192.168.1.20:9000",
    )
    text = caplog.text
    assert "http://192.168.1.20:9000/stream.flac" in text
    assert "secret" not in text and "player=" not in text


def test_lifecycle_lines_are_logged(renderer, caplog):
    caplog.set_level(logging.INFO, logger="app.renderers.slimproto")
    feed(renderer, CONNECTING, CONNECTED, CODEC_FLAC, RATE_96, STAT_S, STAT_P, STRM_Q)
    wait_for_stop(renderer)
    text = caplog.text
    for needle in (
        "connected to server 127.0.0.1:3483",
        "track start: FLAC 96000 Hz",
        "state: playing",
        "state: paused",
        "state: stopped",
    ):
        assert needle in text


def test_server_volume_below_unity_warns(renderer, caplog):
    caplog.set_level(logging.INFO, logger="app.renderers.slimproto")
    feed(renderer, L("process_audg", "audg gainL: 32768 gainR: 32768 adjust: 1", 445))
    assert any(r.levelno == logging.WARNING and "50%" in r.message for r in caplog.records)
    caplog.clear()
    feed(renderer, L("process_audg", "audg gainL: 32768 gainR: 32768 adjust: 1", 445))
    assert not caplog.records  # same value is not repeated
    feed(renderer, L("process_audg", "audg gainL: 65536 gainR: 65536 adjust: 1", 445))
    assert any(r.levelno == logging.INFO and "unity" in r.message for r in caplog.records)


def test_truncate_log_line():
    assert truncate_log_line("short") == "short"
    long = "x" * (MAX_LOG_LINE + 50)
    out = truncate_log_line(long)
    assert out.startswith("x" * MAX_LOG_LINE) and "+50 chars truncated" in out


def test_start_logs_summary_and_dsd_warning(monkeypatch, caplog, tmp_path):
    monkeypatch.setattr(sp, "MACHINE_ID_PATH", tmp_path / "none")
    r = SlimprotoRenderer()
    monkeypatch.setattr(r, "_probe", lambda: ("2.0.0-1500", ["LINUX", "ALSA"]))
    monkeypatch.setattr("app.renderers.base.RendererAdapter.start", lambda self, cfg, dev: True)
    cfg = HydraConfig()
    cfg.renderers.slimproto.enabled = True
    cfg.renderers.slimproto.dsd = "dop"
    caplog.set_level(logging.INFO, logger="app.renderers.slimproto")
    assert r.start(cfg, "camilladsp")
    assert "squeezelite 2.0.0-1500 (LINUX ALSA)" in caplog.text
    assert "no DSD" in caplog.text or "no DSD support" in caplog.text
    assert "server=auto-discover" in caplog.text
    assert r.connection_detail == "Waiting for a Slimproto server"


def test_event_sender_retries_then_gives_up(monkeypatch):
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise OSError("refused")

    monkeypatch.setattr(sp.urllib.request, "urlopen", boom)
    monkeypatch.setattr(sp, "EVENT_POST_BACKOFF_S", 0)
    assert sp._EventSender("slimproto").deliver({"event": "stop"}) is False
    assert len(calls) == sp.EVENT_POST_ATTEMPTS


# --- upstream version tracking (squeezelite has no GitHub releases) ---------------

HEADER = """
#define MAJOR_VERSION "2.0"
#define MINOR_VERSION "0"
#define MICRO_VERSION "1650"
"""


def test_parse_upstream_header():
    assert sp.parse_upstream_header(HEADER) == "2.0.0-1650"
    assert sp.parse_upstream_header("#define MAJOR_VERSION \"2.0\"") is None
    assert sp.parse_upstream_header("") is None


class _FakeClient:
    status = 200
    text = HEADER
    boom = False

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url):
        if self.boom:
            raise OSError("offline")

        class R:
            status_code = _FakeClient.status
            text = _FakeClient.text

        return R()


@pytest.mark.parametrize(
    ("installed", "expected"),
    [
        ("2.0.0-1613", ("2.0.0-1650", True)),
        ("2.0.0-1650", ("2.0.0-1650", False)),
        ("2.0.0-1700", ("2.0.0-1650", False)),
        (None, ("2.0.0-1650", True)),
    ],
)
def test_check_upstream_compares_build_numbers(monkeypatch, installed, expected):
    import asyncio

    monkeypatch.setattr(sp.httpx, "AsyncClient", _FakeClient)
    assert asyncio.run(SlimprotoRenderer().check_upstream(installed)) == expected


def test_check_upstream_unknown_when_lookup_fails(monkeypatch):
    import asyncio

    monkeypatch.setattr(sp.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(_FakeClient, "boom", True)
    assert asyncio.run(SlimprotoRenderer().check_upstream("2.0.0-1613")) == ("Unknown", False)
    monkeypatch.setattr(_FakeClient, "boom", False)
    monkeypatch.setattr(_FakeClient, "status", 404)
    assert asyncio.run(SlimprotoRenderer().check_upstream("2.0.0-1613")) == ("Unknown", False)


def test_module_update_list_uses_upstream_build_check(monkeypatch):
    import asyncio

    from app.system import monitor

    r = SlimprotoRenderer()
    monkeypatch.setattr(r, "get_installed_version", lambda: "2.0.0-1613")
    monkeypatch.setattr(sp.httpx, "AsyncClient", _FakeClient)

    async def no_release(repo):
        raise AssertionError("the GitHub-release lookup must not be used for squeezelite")

    # camilladsp is looked up through the same function; give it its own answer
    async def fake_release(repo):
        if "squeezelite" in repo:
            return await no_release(repo)
        return None  # other modules (CamillaDSP, Scarlett2, FCP) do publish releases

    monkeypatch.setattr(monitor, "check_github_latest_release", fake_release)
    rows = asyncio.run(monitor.check_all_module_updates({"slimproto": r}))
    row = next(x for x in rows if x["id"] == "slimproto")
    assert row["installed_version"] == "2.0.0-1613"
    assert row["latest_version"] == "2.0.0-1650"
    assert row["update_available"] is True
    assert row["update_script"] == "scripts/modules/update_squeezelite.sh"


# --- scripts --------------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[2]


def test_update_script_and_pin_are_consistent():
    script = (ROOT / "scripts/modules/update_squeezelite.sh").read_text()
    pin = (ROOT / "scripts/modules/squeezelite.pin").read_text()
    assert "SQUEEZELITE_COMMIT=" in pin and "SQUEEZELITE_VERSION=" in pin
    assert "-DDSD" in script  # DSD must be in the source-build options
    assert "squeezelite.prev" in script or '${BIN}.prev' in script
    release = (ROOT / ".github/workflows/release.yml").read_text()
    assert "scripts/modules/squeezelite.pin" in release
    assert "-DDSD" in release and "squeezelite" in release.split("tar -czvf")[1].split("\n")[0]
    assert (ROOT / ".github/workflows/squeezelite-upstream.yml").exists()


def test_update_script_syntax():
    import shutil
    import subprocess

    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not available")
    path = ROOT / "scripts/modules/update_squeezelite.sh"
    text = path.read_text().replace("\r\n", "\n")
    res = subprocess.run([bash, "-n"], input=text, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr


# --- Qobuz log noise (lines taken from a real hydrasound.log) ---------------------


def test_qobuz_filter_drops_repeating_info_keeps_signal():
    from app.renderers.qobuz import QobuzRenderer

    q = QobuzRenderer()
    t = "[qobuz] 2026-12-12 18:47:40.243 INFO  "
    noisy = [
        t + 'qconnect_app::app [QConnect] <-- Inbound queue event: MESSAGE_TYPE_SRVR_CTRL_RENDERER_STATE_UPDATED payload={"player_state":{}}',
        t + 'qconnect_app::app [QConnect] <-- Inbound queue event: MESSAGE_TYPE_SRVR_CTRL_QUEUE_STATE payload={"tracks":[' + "x" * 3000 + "]}",
        t + "qbz_player::player::streaming_source Streaming feeder PARKED: 4207877 bytes contiguous",
        t + "qbz_player::player::streaming_source Streaming feeder resumed: 3126533 bytes",
        t + "pibuz::qconnect::remote_stream [QConnect/STREAMING] Track 47590347 15.1% (4.99/33.05 MB) @ 0.54 MB/s",
        t + "pibuz::qconnect::sink [QConnect] Renderer updated: playing_state=Some(2) volume=None position=Some(0)",
    ]
    keep = [
        t + "pibuz::qconnect::remote_stream [QConnect/STREAMING] Track 47590347 - 33.05 MB, 44100Hz, 2 ch, 24-bit, 0.7 MB/s",
        t + "qbz_player::player Player: Starting dynamic streaming for track 47590347 (44100Hz, 2ch, 24-bit)",
        t + "qbz_audio::alsa_direct [ALSA Direct] Hardware configured: 44100 Hz, 2 ch, S32LE",
        t + "pibuz::qconnect::publish [QConnect] Reporting volume 41% (changed locally)",
        "[qobuz] 2026-12-12 18:47:40.348 WARN  qbz_qobuz::client [API] get_track(1) returned 404",
        "[qobuz] 2026-12-12 18:47:40.348 ERROR something broke MESSAGE_TYPE_SRVR_CTRL_QUEUE_STATE",
    ]
    assert not any(q._should_log_line(x) for x in noisy)
    assert all(q._should_log_line(x) for x in keep)
