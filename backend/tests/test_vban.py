"""Tests for the built-in VBAN receiver (protocol, receiver behaviour, config/API wiring)."""

from __future__ import annotations

import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.audio.vban import (
    HEADER_SIZE,
    SR_LIST,
    convert_payload,
    counter_gap,
    parse_packet,
)
from app.config import HydraConfig, VBANConfig
from app.main import app
from app.renderers import netaudio as vban_mod
from app.renderers.vban import VBANRenderer

SR_INDEX = {rate: i for i, rate in enumerate(SR_LIST)}
BYTES_PER = {0: 1, 1: 2, 2: 3, 3: 4, 4: 4, 5: 8}


def make_packet(
    payload: bytes | None = None,
    *,
    name: str = "Test",
    rate: int = 48000,
    frames: int = 64,
    channels: int = 2,
    fmt: int = 1,
    counter: int = 0,
    sr_byte_extra: int = 0,
    bit_byte_extra: int = 0,
    fill: int = 1,
) -> bytes:
    if payload is None:
        payload = bytes([fill]) * (frames * channels * BYTES_PER.get(fmt, 1))
    header = (
        b"VBAN"
        + bytes([SR_INDEX[rate] | sr_byte_extra, frames - 1, channels - 1, fmt | bit_byte_extra])
        + name.encode("ascii").ljust(16, b"\x00")
        + struct.pack("<I", counter)
    )
    return header + payload


# ---------------------------------------------------------------- protocol


def test_parse_valid_packet() -> None:
    pkt = parse_packet(make_packet(name="Stream1", rate=44100, frames=32, fmt=2, counter=77))
    assert pkt is not None
    assert (pkt.sample_rate, pkt.channels, pkt.frames) == (44100, 2, 32)
    assert pkt.stream_name == "Stream1" and pkt.counter == 77
    assert pkt.player_format == (44100, 2, "S24_3LE")
    assert pkt.format_label == "24-bit" and pkt.bit_depth == 24
    assert len(pkt.payload) == 32 * 2 * 3


def test_parse_rejects_invalid_packets() -> None:
    good = make_packet()
    assert parse_packet(good) is not None
    bad = {
        "magic": b"VBAX" + good[4:],
        "short": good[: HEADER_SIZE - 1],
        "payload size": good[:-1],
        "text protocol": make_packet(sr_byte_extra=0x40),
        "serial protocol": make_packet(sr_byte_extra=0x20),
        "reserved bit": make_packet(bit_byte_extra=0x08),
        "vbca codec": make_packet(bit_byte_extra=0x10),
        "12-bit": make_packet(payload=b"\x00" * 128, fmt=6),
        "bad sr index": good[:4] + bytes([0x1F]) + good[5:],
        "oversize": good + b"\x00" * 2000,
    }
    for label, data in bad.items():
        assert parse_packet(data) is None, label


def test_counter_gap_wraparound() -> None:
    assert counter_gap(5, 5) == 0
    assert counter_gap(5, 8) == 3
    assert counter_gap(5, 3) == -2
    assert counter_gap(0xFFFFFFFF, 1) == 2  # wraps forward
    assert counter_gap(0, 0xFFFFFFFE) == -2  # wraps backward


def test_convert_passthrough_and_channel_reduction() -> None:
    stereo = parse_packet(make_packet(frames=4, fmt=1, fill=7))
    assert convert_payload(stereo) == stereo.payload  # bit-exact, untouched

    # 4-channel 24-bit: keep the first two channels of every frame
    frames = 3
    payload = bytes(range(frames * 4 * 3))
    quad = parse_packet(make_packet(payload=payload, frames=frames, channels=4, fmt=2))
    out = convert_payload(quad)
    expected = b"".join(payload[i * 12 : i * 12 + 6] for i in range(frames))
    assert out == expected and quad.player_format == (48000, 2, "S24_3LE")

    mono = parse_packet(make_packet(frames=4, channels=1, fmt=1))
    assert mono.player_format == (48000, 1, "S16_LE")
    assert convert_payload(mono) == mono.payload


def test_convert_float_to_s32() -> None:
    samples = np.array([0.0, 0.5, -0.5, 1.0, -1.0, 2.0, np.nan, 0.25], dtype="<f4")
    pkt = parse_packet(make_packet(payload=samples.tobytes(), frames=4, channels=2, fmt=4))
    out = np.frombuffer(convert_payload(pkt), dtype="<i4")
    assert pkt.player_format == (48000, 2, "S32_LE")
    assert out[0] == 0 and out[1] == 1 << 30 and out[2] == -(1 << 30)
    assert out[3] == 2147483647 and out[4] == -2147483648  # +1.0 clips to max
    assert out[5] == 2147483647  # over-range clips, never wraps
    assert out[6] == 0  # NaN -> silence
    assert out[7] == 1 << 29

    d64 = np.array([0.5, -0.5], dtype="<f8")
    pkt64 = parse_packet(make_packet(payload=d64.tobytes(), frames=1, channels=2, fmt=5))
    assert list(np.frombuffer(convert_payload(pkt64), dtype="<i4")) == [1 << 30, -(1 << 30)]


# ------------------------------------------------------------------ config


def test_vban_config_validation() -> None:
    assert VBANConfig().enabled is False  # off by default
    assert VBANConfig(stream_name="  Hydra  ").stream_name == "Hydra"
    assert VBANConfig(sender_ip=" 192.168.1.20 ").sender_ip == "192.168.1.20"
    for bad in (
        {"stream_name": "x" * 17},
        {"stream_name": "café"},
        {"sender_ip": "not-an-ip"},
        {"sender_ip": "::1"},
        {"port": 80},
        {"port": 70000},
        {"latency_ms": 5},
    ):
        with pytest.raises(ValidationError):
            VBANConfig(**bad)
    # configs saved before VBAN existed still load
    assert HydraConfig.model_validate({"renderers": {}}).renderers.vban.port == 6980


# ---------------------------------------------------------------- receiver


def free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(cond, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


class Harness:
    """VBANRenderer on a real UDP socket with `cat` standing in for aplay."""

    def __init__(self, tmp_path: Path, monkeypatch, **vban_cfg) -> None:
        self.out = tmp_path / "player.raw"
        self.port = free_udp_port()
        self.cfg = HydraConfig()
        self.cfg.renderers.vban = VBANConfig(
            **{"enabled": True, "port": self.port, "stream_name": "Test", "latency_ms": 20, **vban_cfg}
        )
        self.events: list[dict] = []
        self.formats: list[tuple] = []
        self.play_response: dict = {"accepted": True}
        self.lock_info: dict | None = {"active_source": None}
        self.r = VBANRenderer()
        monkeypatch.setattr(vban_mod, "IDLE_TIMEOUT_S", 0.5)
        monkeypatch.setattr(vban_mod, "RETRY_INTERVAL_S", 0.05)
        monkeypatch.setattr(vban_mod, "FAIL_COOLDOWN_S", 0.2)
        monkeypatch.setattr(self.r, "build_command", self._command)
        monkeypatch.setattr(self.r, "_post_sync", self._post_sync)
        monkeypatch.setattr(self.r, "_post_async", self.events.append)
        monkeypatch.setattr(self.r, "_get_lock", lambda: self.lock_info)
        self.player_cmd = ["sh", "-c", f"cat >> {self.out}"]

    def _command(self, cfg, device, fmt=(48000, 2, "S32_LE")):
        self.formats.append(fmt)
        return self.player_cmd

    def _post_sync(self, payload: dict):
        self.events.append(payload)
        return self.play_response

    def start(self) -> None:
        assert self.r.start(self.cfg, "camilladsp") is True

    def send(self, data: bytes) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(data, ("127.0.0.1", self.port))

    def stream(self, counters, **kw) -> None:
        for c in counters:
            self.send(make_packet(counter=c, fill=(c % 200) + 1, **{"frames": 256, **kw}))
            time.sleep(0.004)  # slower than the player drains; real time is ~1.3 ms/packet

    def output(self) -> bytes:
        return self.out.read_bytes() if self.out.exists() else b""

    def kinds(self) -> list[str]:
        return [e["event"] for e in self.events]


@pytest.fixture
def harness(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch)
    yield h
    h.r.stop()


def nonzero_fills(data: bytes) -> list[int]:
    """Fill byte of each packet's audio, in playback order (silence = 0 is skipped)."""
    out: list[int] = []
    for b in data:
        if b and (not out or out[-1] != b):
            out.append(b)
    return out


def test_stream_plays_through_player_and_reports_lifecycle(harness) -> None:
    harness.start()
    assert harness.r.is_running() and harness.r.connection_status == "advertising"
    harness.stream(range(10))
    assert wait_for(lambda: len(harness.output()) >= 10 * 256 * 4)

    play = harness.events[0]
    assert play["event"] == "play"
    assert play["incoming_rate"] == 48000 and play["incoming_bit_depth"] == 16
    assert play["title"] == "VBAN stream 'Test'" and play["artist"] == "127.0.0.1"
    assert harness.r.connection_status == "connected"
    assert "48 kHz" in harness.r.connection_detail and "Test" in harness.r.connection_detail
    assert harness.formats == [(48000, 2, "S16_LE")]
    assert nonzero_fills(harness.output()) == [c + 1 for c in range(10)]  # in order, bit-exact

    # Sender goes quiet -> stream ends, lock released, status back to listening
    assert wait_for(lambda: "stop" in harness.kinds(), timeout=3)
    assert harness.r.connection_status == "advertising"


def test_lost_packets_become_silence_to_keep_timing(tmp_path, monkeypatch) -> None:
    # A 30 ms target is only passed by the last packets, so the startup drain has nothing to trim.
    harness = Harness(tmp_path, monkeypatch, latency_ms=30)
    harness.start()
    harness.stream([0, 1, 2, 5, 6])  # 3 and 4 lost
    assert wait_for(lambda: len(harness.output()) >= 7 * 256 * 4)
    data = harness.output()
    assert nonzero_fills(data) == [1, 2, 3, 6, 7]
    assert data.count(b"\x00") >= 2 * 256 * 4  # two packets' worth of silence inserted


def test_late_and_duplicate_packets_are_dropped(harness) -> None:
    harness.start()
    harness.stream([0, 1, 2, 2, 1, 3])
    assert wait_for(lambda: len(harness.output()) >= 4 * 256 * 4)
    assert nonzero_fills(harness.output()) == [1, 2, 3, 4]


def test_sender_that_never_advances_counter_still_plays(harness) -> None:
    harness.start()
    for _ in range(20):
        harness.send(make_packet(counter=0, fill=9, frames=256))
        time.sleep(0.004)
    assert wait_for(lambda: harness.output().count(b"\x09") >= 12 * 256 * 4)


def test_sender_restart_resyncs(harness) -> None:
    harness.start()
    harness.stream([500, 501, 502])
    harness.stream([0, 1, 2])  # counter reset: new sender session
    assert wait_for(lambda: len(harness.output()) >= 6 * 256 * 4)
    assert nonzero_fills(harness.output()) == [101, 102, 103, 1, 2, 3]


def test_stream_name_and_sender_filters(tmp_path, monkeypatch) -> None:
    h = Harness(tmp_path, monkeypatch)
    try:
        h.start()
        h.send(make_packet(name="Other"))
        assert wait_for(lambda: "Other" in h.r.connection_detail)
        h.send(b"VBAN garbage")
        h.send(b"not vban at all")
        time.sleep(0.1)
        assert h.events == [] and h.output() == b""
    finally:
        h.r.stop()

    h2 = Harness(tmp_path, monkeypatch, sender_ip="10.9.9.9")
    try:
        h2.start()
        h2.stream(range(3))  # from 127.0.0.1, not the configured sender
        time.sleep(0.1)
        assert h2.events == [] and h2.output() == b""
    finally:
        h2.r.stop()


def test_empty_stream_name_accepts_any(tmp_path, monkeypatch) -> None:
    h = Harness(tmp_path, monkeypatch)
    h.cfg.renderers.vban.stream_name = ""
    try:
        h.start()
        h.stream(range(4), name="Anything")
        assert wait_for(lambda: len(h.output()) >= 4 * 256 * 4)
    finally:
        h.r.stop()


def test_stream_lock_blocks_then_acquires_when_free(harness) -> None:
    harness.play_response = {"accepted": False, "active_source": "spotify"}
    harness.lock_info = {"active_source": "spotify", "state": "playing", "lock_mode": "strict"}
    harness.start()
    harness.stream(range(5))
    assert wait_for(lambda: "spotify" in harness.r.connection_detail)
    assert harness.output() == b"" and harness.formats == []  # no player, DAC untouched
    assert harness.kinds().count("play") == 1  # does not hammer the orchestrator

    # Spotify released the lock: the running stream is picked up
    harness.play_response = {"accepted": True}
    harness.lock_info = {"active_source": None, "state": "idle", "lock_mode": "strict"}
    harness.stream(range(5, 25))
    assert wait_for(lambda: len(harness.output()) > 0)
    assert harness.r.connection_status == "connected"


def test_blocked_stream_does_not_steal_from_playing_source(harness) -> None:
    harness.play_response = {"accepted": False, "active_source": "qobuz"}
    harness.lock_info = {"active_source": "qobuz", "state": "playing", "lock_mode": "last_wins"}
    harness.start()
    harness.stream(range(30))
    assert harness.kinds().count("play") == 1  # last_wins must not cause a retry ping-pong
    assert harness.output() == b""


def test_format_change_restarts_player_and_reports(harness) -> None:
    harness.start()
    harness.stream(range(4))
    assert wait_for(lambda: len(harness.output()) >= 4 * 256 * 4)
    harness.stream(range(4, 8), rate=96000, fmt=2, frames=128)
    assert wait_for(lambda: len(harness.formats) == 2)
    assert harness.formats == [(48000, 2, "S16_LE"), (96000, 2, "S24_3LE")]
    meta = [e for e in harness.events if e["event"] == "metadata"]
    assert meta and meta[0]["incoming_rate"] == 96000 and meta[0]["incoming_bit_depth"] == 24


def test_missing_player_reports_not_installed(harness) -> None:
    harness.player_cmd = ["definitely-not-installed-aplay"]
    harness.start()
    harness.stream(range(3))
    assert wait_for(lambda: harness.r.connection_status == "not_installed")
    assert "stop" in harness.kinds()  # lock acquired for 'play' is handed back


def test_port_in_use_reports_error(tmp_path, monkeypatch) -> None:
    h = Harness(tmp_path, monkeypatch)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as blocker:
        blocker.bind(("", h.port))
        assert h.r.start(h.cfg, "camilladsp") is False
    assert h.r.connection_status == "error" and str(h.port) in h.r.connection_detail
    assert not h.r.is_running()


def test_disabled_and_restart(harness) -> None:
    harness.cfg.renderers.vban.enabled = False
    assert harness.r.start(harness.cfg, "camilladsp") is False
    assert harness.r.connection_status == "disabled"
    harness.cfg.renderers.vban.enabled = True
    harness.start()
    harness.start()  # restart on config change must rebind the same port cleanly
    assert harness.r.is_running()
    harness.r.stop()
    assert not harness.r.is_running() and harness.r.connection_status == "stopped"


def test_stop_during_stream_releases_lock(harness) -> None:
    harness.start()
    harness.stream(range(5))
    assert wait_for(lambda: "play" in harness.kinds())
    harness.r.stop()
    assert wait_for(lambda: "stop" in harness.kinds())


def test_player_command_uses_live_target_and_rate() -> None:
    cfg = HydraConfig()
    cfg.renderers.vban.latency_ms = 200
    cmd = VBANRenderer().build_command(cfg, "camilladsp", (96000, 2, "S24_3LE"))
    assert cmd[:3] == ["aplay", "-D", "plug:'camilladsp'"]
    assert cmd[cmd.index("-f") + 1] == "S24_3LE" and cmd[cmd.index("-r") + 1] == "96000"
    assert cmd[cmd.index("-t") + 1] == "raw" and cmd[cmd.index("-c") + 1] == "2"
    assert cmd[cmd.index("--buffer-time") + 1] == "100000"
    loop = VBANRenderer().build_command(cfg, "plughw:CARD=Loopback,DEV=0")
    assert loop[2] == "plughw:CARD=Loopback,DEV=0"


@pytest.mark.parametrize(
    ("rate", "chunk"), [(44100, 1024), (48000, 1024), (96000, 2048), (192000, 4096)]
)
def test_camilladsp_period_covers_one_cdsp_chunk(rate: int, chunk: int) -> None:
    """A period shorter than the alsa_cdsp chunk XRUNs continuously (seen on a Pi)."""
    cfg = HydraConfig()  # default 100 ms latency -> 50 ms buffer / 12.5 ms period
    cmd = VBANRenderer().build_command(cfg, "camilladsp", (rate, 2, "S16_LE"))
    period = int(cmd[cmd.index("--period-time") + 1])
    buffer = int(cmd[cmd.index("--buffer-time") + 1])
    assert period * rate // 1_000_000 >= chunk - 1
    assert buffer >= 4 * period
    # Non-camilladsp targets keep the small low-latency buffer.
    hw = VBANRenderer().build_command(cfg, "plughw:CARD=Loopback,DEV=0", (96000, 2, "S16_LE"))
    assert int(hw[hw.index("--period-time") + 1]) == 12500


@pytest.mark.skipif(
    shutil.which("aplay") is None or shutil.which("pgrep") is None,
    reason="alsa-utils (aplay) / pgrep not installed",
)
def test_real_aplay_on_null_device(tmp_path, monkeypatch) -> None:
    """Runs the real player command line (flags, stdin pipe, shutdown) against ALSA's null PCM."""
    h = Harness(tmp_path, monkeypatch)
    monkeypatch.setattr(h.r, "build_command", VBANRenderer().build_command.__get__(h.r))
    monkeypatch.setattr(vban_mod, "IDLE_TIMEOUT_S", 0.6)

    def aplay_count() -> int:
        out = subprocess.run(["pgrep", "-fc", "aplay -D plug"], check=False, capture_output=True, text=True
        )
        return int(out.stdout.strip() or 0)

    try:
        assert h.r.start(h.cfg, "null")
        for rate, fmt, ch in ((48000, 2, 2), (96000, 4, 2), (44100, 1, 1)):
            frames = 128
            h.stream(range(40), rate=rate, fmt=fmt, channels=ch, frames=frames)
            assert h.r.connection_status == "connected" and aplay_count() == 1
        assert wait_for(lambda: h.r.connection_status == "advertising", timeout=3)
        assert wait_for(lambda: aplay_count() == 0, timeout=2)  # DAC released on silence
        assert h.kinds() == ["play", "metadata", "metadata", "stop"]
    finally:
        h.r.stop()


# --------------------------------------------------------------------- API


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app) as c:
        yield c


def test_api_config_status_lock_and_modules(client) -> None:
    port = free_udp_port()
    cfg = client.get("/api/config").json()
    assert cfg["renderers"]["vban"]["enabled"] is False
    assert client.get("/api/status").json()["renderers"]["vban"]["status"] == "disabled"

    renderers = cfg["renderers"]
    renderers["vban"].update(enabled=True, port=port, stream_name="Hydra", sender_ip="192.168.1.5")
    assert client.put("/api/config/renderers", json=renderers).status_code == 200
    try:
        saved = client.get("/api/config").json()["renderers"]["vban"]
        assert saved["port"] == port and saved["stream_name"] == "Hydra"
        st = client.get("/api/status").json()["renderers"]["vban"]
        assert st["enabled"] and st["running"] and st["status"] == "advertising"
        assert str(port) in st["detail"]
    finally:
        renderers["vban"]["enabled"] = False
        client.put("/api/config/renderers", json=renderers)

    bad = dict(renderers, vban=dict(renderers["vban"], sender_ip="nope"))
    assert client.put("/api/config/renderers", json=bad).status_code == 422

    lock = client.get("/api/internal/stream-lock").json()
    assert lock["active_source"] is None and lock["lock_mode"] == "preempt_paused"

    # built in: not listed as an installable module and cannot be "updated"
    from app.system.monitor import get_installed_module_versions

    assert "vban" not in get_installed_module_versions(client.app.state.orchestrator.renderers)
    assert client.post("/api/modules/vban/update").status_code == 400


def test_orchestrator_accepts_vban_events(client) -> None:
    ev = {
        "source": "vban",
        "event": "play",
        "title": "VBAN stream 'Hydra'",
        "artist": "192.168.1.5",
        "incoming_format": "VBAN",
        "incoming_rate": 48000,
        "incoming_bit_depth": 24,
    }
    assert client.post("/api/internal/event", json=ev).json()["accepted"] is True
    stream = client.get("/api/status").json()["stream"]
    assert stream["active_source"] == "vban" and stream["incoming_rate"] == 48000
    assert client.post("/api/internal/event", json={"source": "vban", "event": "stop"}).json()[
        "state"
    ] == "idle"
