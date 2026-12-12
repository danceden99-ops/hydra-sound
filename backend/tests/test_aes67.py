"""AES67 receiver: RTP/SDP/SAP parsing, config validation and the receive path."""

from __future__ import annotations

import socket
import struct
import time
from pathlib import Path

import pytest
from app.audio.aes67 import (
    AES67Stream,
    SDPError,
    convert_payload,
    parse_rtp,
    parse_sap,
    parse_sdp,
    signed_diff,
)
from app.config import AES67Config, HydraConfig
from app.main import app
from app.renderers import netaudio
from app.renderers.aes67 import AES67Renderer
from fastapi.testclient import TestClient
from pydantic import ValidationError

SDP_L24 = """v=0
o=- 1311738121 1311738121 IN IP4 192.168.1.50
s=Dante-AVIO-2ch
c=IN IP4 239.69.83.171/32
t=0 0
m=audio 5004 RTP/AVP 97
a=rtpmap:97 L24/48000/2
a=ptime:1
a=ts-refclk:ptp=IEEE1588-2008:00-1D-C1-FF-FE-12-34-56:0
a=mediaclk:direct=0
"""


def rtp_packet(
    payload: bytes,
    *,
    seq: int = 0,
    ts: int = 0,
    ssrc: int = 0x1234,
    pt: int = 97,
    marker: bool = False,
    padding: int = 0,
    csrc: int = 0,
    extension: bool = False,
) -> bytes:
    b0 = 0x80 | (0x20 if padding else 0) | (0x10 if extension else 0) | csrc
    b1 = (0x80 if marker else 0) | pt
    hdr = struct.pack("!BBHII", b0, b1, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc) + b"\x00" * 4 * csrc
    if extension:
        hdr += struct.pack("!HH", 0xBEDE, 1) + b"\x00" * 4
    body = payload + (b"\x00" * (padding - 1) + bytes([padding]) if padding else b"")
    return hdr + body


def l16_payload(frames: int, fill: int, channels: int = 2) -> bytes:
    """Big-endian L16 frames whose little-endian bytes are (fill, 0)."""
    return bytes([0, fill]) * frames * channels


# ------------------------------------------------------------------ RTP


def test_parse_rtp_basic_and_options() -> None:
    p = parse_rtp(rtp_packet(b"\x01\x02\x03\x04", seq=65535, ts=0xFFFFFFFF, marker=True))
    assert p is not None
    assert (p.payload_type, p.sequence, p.timestamp, p.ssrc, p.marker) == (
        97,
        65535,
        0xFFFFFFFF,
        0x1234,
        True,
    )
    assert p.payload == b"\x01\x02\x03\x04"
    # CSRC list, header extension and padding are skipped / stripped
    q = parse_rtp(rtp_packet(b"abcd", csrc=2, extension=True, padding=4))
    assert q is not None and q.payload == b"abcd"


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\x80" * 11,  # too short
        b"\x40" + b"\x00" * 20,  # version 1
        rtp_packet(b""),  # no payload
        rtp_packet(b"abcd")[:-1] + b"\x00" if False else b"\x90" + b"\x00" * 13,  # truncated ext
    ],
)
def test_parse_rtp_rejects_invalid(data: bytes) -> None:
    assert parse_rtp(data) is None


def test_parse_rtp_rejects_bad_padding() -> None:
    bad = rtp_packet(b"abcd", padding=4)[:-1] + b"\xff"  # pad length larger than the packet
    assert parse_rtp(bad) is None


def test_signed_diff_wraps() -> None:
    assert signed_diff(5, 3, 32) == 2
    assert signed_diff(3, 5, 32) == -2
    assert signed_diff(2, 0xFFFFFFFE, 32) == 4
    assert signed_diff(0xFFFFFFFE, 2, 32) == -4
    assert signed_diff(1, 65535, 16) == 2


# ------------------------------------------------------------------ SDP


def test_parse_sdp_dante_style() -> None:
    s = parse_sdp(SDP_L24)
    assert (s.name, s.group, s.port) == ("Dante-AVIO-2ch", "239.69.83.171", 5004)
    assert (s.encoding, s.sample_rate, s.channels, s.payload_type) == ("L24", 48000, 2, 97)
    assert s.ptime_ms == 1.0 and s.is_multicast and s.ttl == 32
    assert s.source_ip == ""  # o= is not treated as a sender filter
    assert s.player_format() == (48000, 2, "S24_3LE") and s.bit_depth == 24


def test_parse_sdp_source_filter_session_level_connection_and_crlf() -> None:
    sdp = (
        "v=0\r\ns=Ravenna\r\nc=IN IP4 239.1.2.3/15\r\nm=audio 5004 RTP/AVP 98\r\n"
        "a=rtpmap:98 L16/96000/8\r\na=source-filter: incl IN IP4 239.1.2.3 10.0.0.9\r\n"
    )
    s = parse_sdp(sdp)
    assert (s.group, s.ttl, s.source_ip, s.channels, s.sample_rate) == (
        "239.1.2.3",
        15,
        "10.0.0.9",
        8,
        96000,
    )
    assert s.out_channels() == 2


def test_parse_sdp_static_payload_type() -> None:
    s = parse_sdp("v=0\ns=x\nc=IN IP4 239.1.1.1/8\nm=audio 5004 RTP/AVP 11\n")
    assert (s.encoding, s.sample_rate, s.channels) == ("L16", 44100, 1)
    assert s.player_format() == (44100, 1, "S16_LE")


@pytest.mark.parametrize(
    ("sdp", "fragment"),
    [
        ("v=0\ns=x\n", "no audio"),
        ("v=0\nm=audio 5004 RTP/AVP 97\na=rtpmap:97 L24/48000/2\n", "connection address"),
        ("v=0\nc=IN IP4 239.1.1.1/8\nm=audio 5004 RTP/AVP 97\na=rtpmap:97 AM824/48000/8\n", "AM824"),
        ("v=0\nc=IN IP4 239.1.1.1/8\nm=audio 5004 RTP/AVP 97\n", "no rtpmap"),
        ("v=0\nc=IN IP4 239.1.1.1/8\nm=audio 5004 RTP/AVP 97\na=rtpmap:97 L24/47000/2\n", "47000"),
        ("v=0\nc=IN IP6 ff02::1\nm=audio 5004 RTP/AVP 97\na=rtpmap:97 L24/48000/2\n", "connection"),
        ("v=0\nc=IN IP4 239.1.1.1/8\nm=audio 5004 UDP/TLS/RTP/SAVP 97\n", "RTP/AVP"),
        ("v=0\nc=IN IP4 239.1.1.1/8\nm=audio 80 RTP/AVP 97\na=rtpmap:97 L24/48000/2\n", "Port"),
    ],
)
def test_parse_sdp_rejects(sdp: str, fragment: str) -> None:
    with pytest.raises(SDPError, match=fragment):
        parse_sdp(sdp)


# ------------------------------------------------------------------ payload conversion


def test_convert_l16_swaps_byte_order() -> None:
    s = AES67Stream("x", "239.1.1.1", 5004, "L16", 48000, 2)
    assert convert_payload(s, b"\x12\x34\x56\x78") == b"\x34\x12\x78\x56"


def test_convert_l24_reverses_each_sample() -> None:
    s = AES67Stream("x", "239.1.1.1", 5004, "L24", 48000, 2)
    assert convert_payload(s, bytes(range(1, 13))) == bytes([3, 2, 1, 6, 5, 4, 9, 8, 7, 12, 11, 10])


def test_convert_multichannel_picks_pair_and_clamps_offset() -> None:
    s = AES67Stream("x", "239.1.1.1", 5004, "L16", 48000, 4)
    frame = b"\x00\x01\x00\x02\x00\x03\x00\x04"  # channels 1,2,3,4 (big endian)
    assert convert_payload(s, frame) == b"\x01\x00\x02\x00"
    assert convert_payload(s, frame, 2) == b"\x03\x00\x04\x00"
    assert convert_payload(s, frame, 3) == b"\x03\x00\x04\x00"  # clamped to the last pair
    assert convert_payload(s, frame * 2, 1) == b"\x02\x00\x03\x00" * 2


def test_convert_rejects_partial_frames() -> None:
    s = AES67Stream("x", "239.1.1.1", 5004, "L24", 48000, 2)
    assert convert_payload(s, b"\x00" * 7) is None and convert_payload(s, b"") is None


# ------------------------------------------------------------------ SAP


def sap_packet(sdp: str, *, delete: bool = False, mime: bool = True, flags: int = 0) -> bytes:
    b0 = (1 << 5) | (0x04 if delete else 0) | flags
    body = (b"application/sdp\x00" if mime else b"") + sdp.encode()
    return bytes([b0, 0]) + struct.pack("!H", 0xBEEF) + socket.inet_aton("192.168.1.50") + body


def test_parse_sap_announce_and_delete() -> None:
    a = parse_sap(sap_packet(SDP_L24))
    assert a is not None and not a.deleted
    assert (a.origin, a.msg_id) == ("192.168.1.50", 0xBEEF) and a.sdp.startswith("v=0")
    assert parse_sap(sap_packet(SDP_L24, mime=False)).sdp.startswith("v=0")
    assert parse_sap(sap_packet(SDP_L24, delete=True)).deleted is True


def test_parse_sap_rejects_unsupported() -> None:
    assert parse_sap(sap_packet(SDP_L24, flags=0x01)) is None  # compressed
    assert parse_sap(sap_packet(SDP_L24, flags=0x02)) is None  # encrypted
    assert parse_sap(b"\x40" + b"\x00" * 20) is None  # wrong version
    assert parse_sap(b"\x20\x00\x00") is None
    pkt = bytearray(sap_packet(SDP_L24))
    pkt[8:23] = b"text/plain\x00\x00\x00\x00\x00"
    assert parse_sap(bytes(pkt)) is None


# ------------------------------------------------------------------ config


def test_config_defaults_and_validation() -> None:
    cfg = HydraConfig()
    a = cfg.renderers.aes67
    assert a.enabled is False and a.port == 5004 and a.encoding == "L24"
    assert a.stream().group == "239.69.1.1"
    assert HydraConfig.model_validate({"renderers": {}}).renderers.aes67.enabled is False
    for bad in (
        {"sample_rate": 12345},
        {"multicast_group": "not-an-ip"},
        {"interface_ip": "999.1.1.1"},
        {"sdp": "garbage"},
        {"port": 80},
        {"latency_ms": 5},
        {"encoding": "L32"},
    ):
        with pytest.raises(ValidationError):
            AES67Config(**bad)


def test_config_sdp_overrides_manual_fields_and_source_ip_wins() -> None:
    a = AES67Config(sdp=SDP_L24, multicast_group="239.9.9.9", port=6000, source_ip="10.1.1.1")
    s = a.stream()
    assert (s.group, s.port, s.name, s.source_ip) == ("239.69.83.171", 5004, "Dante-AVIO-2ch", "10.1.1.1")


# ------------------------------------------------------------------ receive path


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


def nonzero_fills(data: bytes) -> list[int]:
    out: list[int] = []
    for b in data:
        if b and (not out or out[-1] != b):
            out.append(b)
    return out


class Harness:
    """AES67Renderer on a real (unicast) UDP socket with ``cat`` standing in for aplay."""

    FRAMES = 240  # 5 ms at 48 kHz; >= the 10 ms jitter-buffer target after two packets

    def __init__(self, tmp_path: Path, monkeypatch, **cfg) -> None:
        self.out = tmp_path / "player.raw"
        self.port = free_udp_port()
        self.cfg = HydraConfig()
        params = {
            "enabled": True,
            "multicast_group": "127.0.0.1",
            "port": self.port,
            "encoding": "L16",
            "sample_rate": 48000,
            "channels": 2,
            "latency_ms": 10,
            "sap_discovery": False,
            **cfg,
        }
        self.cfg.renderers.aes67 = AES67Config(**params)
        self.events: list[dict] = []
        self.formats: list[tuple] = []
        self.lock_info: dict | None = {"active_source": None}
        self.r = AES67Renderer()
        monkeypatch.setattr(netaudio, "IDLE_TIMEOUT_S", 0.5)
        monkeypatch.setattr(netaudio, "RETRY_INTERVAL_S", 0.05)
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
        return {"accepted": True}

    def start(self) -> None:
        assert self.r.start(self.cfg, "camilladsp") is True

    def send(self, data: bytes) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(data, ("127.0.0.1", self.port))

    def stream(self, seqs, **kw) -> None:
        """Send one packet per index; timestamp advances by FRAMES per index."""
        for i in seqs:
            payload = kw.pop("payload", None) or l16_payload(self.FRAMES, (i % 200) + 1)
            self.send(rtp_packet(payload, seq=i, ts=i * self.FRAMES, **kw))
            time.sleep(0.004)

    def output(self) -> bytes:
        return self.out.read_bytes() if self.out.exists() else b""

    def kinds(self) -> list[str]:
        return [e["event"] for e in self.events]


@pytest.fixture
def harness(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch)
    yield h
    h.r.stop()


def test_stream_plays_and_reports_lifecycle(harness) -> None:
    harness.start()
    assert harness.r.is_running() and harness.r.connection_status == "advertising"
    assert "127.0.0.1" in harness.r.connection_detail
    harness.stream(range(10))
    frame = harness.FRAMES * 4
    assert wait_for(lambda: len(harness.output()) >= 10 * frame)

    play = harness.events[0]
    assert play["event"] == "play" and play["incoming_format"] == "AES67"
    assert play["incoming_rate"] == 48000 and play["incoming_bit_depth"] == 16
    assert play["title"] == "AES67 stream 'AES67 stream'" and play["artist"] == "127.0.0.1"
    assert harness.r.connection_status == "connected"
    assert harness.formats == [(48000, 2, "S16_LE")]
    assert nonzero_fills(harness.output()) == [c + 1 for c in range(10)]  # in order, bit-exact
    assert wait_for(lambda: "stop" in harness.kinds(), timeout=3)
    assert harness.r.connection_status == "advertising"


def test_lost_packets_become_silence_by_timestamp(harness) -> None:
    harness.start()
    harness.stream([0, 1, 2, 5, 6])  # 3 and 4 lost
    frame = harness.FRAMES * 4
    assert wait_for(lambda: len(harness.output()) >= 7 * frame)
    data = harness.output()
    assert nonzero_fills(data) == [1, 2, 3, 6, 7]
    assert data.count(b"\x00") >= 2 * frame
    assert harness.r.packets_lost == 2


def test_late_duplicate_and_wrapping_timestamps(harness) -> None:
    harness.start()
    harness.stream([0, 1, 2, 2, 1, 3])
    assert wait_for(lambda: len(harness.output()) >= 4 * harness.FRAMES * 4)
    assert nonzero_fills(harness.output()) == [1, 2, 3, 4]


def test_timestamp_wraparound_is_not_a_loss(tmp_path, monkeypatch) -> None:
    h = Harness(tmp_path, monkeypatch)
    try:
        h.start()
        base = 0xFFFFFFFF - 2 * h.FRAMES  # three packets straddle the 32-bit wrap
        for i in range(4):
            h.send(rtp_packet(l16_payload(h.FRAMES, i + 1), seq=i, ts=base + i * h.FRAMES + 1))
            time.sleep(0.004)
        assert wait_for(lambda: len(h.output()) >= 4 * h.FRAMES * 4)
        assert nonzero_fills(h.output()) == [1, 2, 3, 4] and h.r.packets_lost == 0
    finally:
        h.r.stop()


def test_sender_restart_resyncs(harness) -> None:
    harness.start()
    harness.stream([500, 501, 502])
    harness.stream([0, 1, 2], ssrc=0x9999)  # new SSRC, timestamps restart
    time.sleep(0.6 - 0.0)  # let the first SSRC age past the switch window
    assert wait_for(lambda: len(harness.output()) >= 3 * harness.FRAMES * 4)
    fills = nonzero_fills(harness.output())
    assert fills[:3] == [101, 102, 103]  # (500 % 200) + 1 ...


def test_second_sender_is_ignored_while_first_is_active(harness) -> None:
    harness.start()
    for i in range(6):
        harness.send(rtp_packet(l16_payload(harness.FRAMES, 10), seq=i, ts=i * harness.FRAMES))
        harness.send(
            rtp_packet(l16_payload(harness.FRAMES, 77), seq=i, ts=i * harness.FRAMES, ssrc=0x5555)
        )
        time.sleep(0.004)
    assert wait_for(lambda: len(harness.output()) >= 6 * harness.FRAMES * 4)
    assert 77 not in nonzero_fills(harness.output())


def test_wrong_payload_type_and_partial_frames_are_ignored(tmp_path, monkeypatch) -> None:
    h = Harness(tmp_path, monkeypatch, sdp="")
    h.cfg.renderers.aes67 = AES67Config(
        enabled=True,
        sdp=(
            f"v=0\ns=S\nc=IN IP4 127.0.0.1\nm=audio {h.port} RTP/AVP 97\n"
            "a=rtpmap:97 L16/48000/2\n"
        ),
        latency_ms=10,
        sap_discovery=False,
    )
    try:
        h.start()
        h.send(rtp_packet(l16_payload(h.FRAMES, 9), pt=96))  # wrong payload type
        h.send(rtp_packet(b"\x00\x01\x02", pt=97))  # not whole frames
        time.sleep(0.2)
        assert h.events == []
        h.stream(range(3), pt=97)
        assert wait_for(lambda: "play" in h.kinds())
        assert h.events[0]["title"] == "AES67 stream 'S'"
    finally:
        h.r.stop()


def test_source_ip_filter(tmp_path, monkeypatch) -> None:
    h = Harness(tmp_path, monkeypatch, source_ip="10.9.9.9")
    try:
        h.start()
        h.stream(range(3))  # sent from 127.0.0.1
        time.sleep(0.2)
        assert h.events == [] and h.output() == b""
    finally:
        h.r.stop()


def test_multichannel_plays_selected_pair(tmp_path, monkeypatch) -> None:
    h = Harness(tmp_path, monkeypatch, channels=4, channel_offset=2)
    try:
        h.start()
        frame = b"\x00\x01\x00\x02\x00\x03\x00\x04"  # ch1..ch4, big-endian L16
        for i in range(4):
            h.send(rtp_packet(frame * h.FRAMES, seq=i, ts=i * h.FRAMES))
            time.sleep(0.004)
        assert wait_for(lambda: len(h.output()) >= 4 * h.FRAMES * 4)
        data = h.output()
        assert h.formats == [(48000, 2, "S16_LE")]
        assert data[: 4 * h.FRAMES] == b"\x03\x00\x04\x00" * h.FRAMES
    finally:
        h.r.stop()


def test_waits_for_stream_lock_then_plays(harness) -> None:
    harness.lock_info = {"active_source": "spotify", "state": "playing", "lock_mode": "strict"}
    harness.start()
    harness.r._post_sync = lambda payload: harness.events.append(payload) or {
        "accepted": False,
        "active_source": "spotify",
    }
    harness.stream(range(4))
    assert wait_for(lambda: "waiting" in harness.r.connection_detail)
    assert harness.output() == b""


def test_disabled_restart_and_bind_error(tmp_path, monkeypatch) -> None:
    h = Harness(tmp_path, monkeypatch)
    try:
        h.cfg.renderers.aes67.enabled = False
        assert h.r.start(h.cfg, "camilladsp") is False and h.r.connection_status == "disabled"
        h.cfg.renderers.aes67.enabled = True
        h.start()
        h.start()  # restart must rebind cleanly
        assert h.r.is_running()
        h.r.stop()
        assert not h.r.is_running()
    finally:
        h.r.stop()


def test_multicast_loopback_end_to_end(tmp_path, monkeypatch) -> None:
    """Real IGMP join + multicast delivery on the loopback interface (skipped if unsupported)."""
    group, port = "239.255.42.67", free_udp_port()
    out = tmp_path / "mc.raw"
    cfg = HydraConfig()
    cfg.renderers.aes67 = AES67Config(
        enabled=True,
        multicast_group=group,
        port=port,
        encoding="L16",
        interface_ip="127.0.0.1",
        latency_ms=10,
        sap_discovery=False,
    )
    r = AES67Renderer()
    events: list[dict] = []
    monkeypatch.setattr(netaudio, "IDLE_TIMEOUT_S", 0.5)
    monkeypatch.setattr(r, "build_command", lambda *a, **k: ["sh", "-c", f"cat >> {out}"])
    monkeypatch.setattr(r, "_post_sync", lambda p: events.append(p) or {"accepted": True})
    monkeypatch.setattr(r, "_post_async", events.append)
    if not r.start(cfg, "camilladsp"):
        pytest.skip(f"cannot join multicast group here: {r.connection_detail}")
    try:
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton("127.0.0.1"))
        tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        for i in range(6):
            tx.sendto(rtp_packet(l16_payload(240, i + 1), seq=i, ts=i * 240), (group, port))
            time.sleep(0.004)
        tx.close()
        if not wait_for(lambda: out.exists() and out.stat().st_size >= 6 * 240 * 4):
            pytest.skip("multicast loopback delivery not available in this environment")
        assert nonzero_fills(out.read_bytes()) == [1, 2, 3, 4, 5, 6]
    finally:
        r.stop()


# ------------------------------------------------------------------ SAP discovery


class FakeSock:
    def __init__(self, packets: list[bytes], renderer: AES67Renderer) -> None:
        self.packets = list(packets)
        self.renderer = renderer

    def recvfrom(self, _n: int):
        if self.packets:
            return self.packets.pop(0), ("192.168.1.50", 9875)
        self.renderer._sap_sock = None  # ends the loop
        raise OSError("closed")


def test_sap_discovery_collects_and_expires(monkeypatch) -> None:
    r = AES67Renderer()
    other = SDP_L24.replace("L24/48000/2", "AM824/48000/8")  # unsupported: not listed
    sock = FakeSock([sap_packet(SDP_L24), sap_packet(other).replace(b"\xbe\xef", b"\x00\x01")], r)
    r._sap_sock = sock  # type: ignore[assignment]
    r._sap_loop(sock)  # type: ignore[arg-type]
    streams = r.get_discovered()
    assert [s["name"] for s in streams] == ["Dante-AVIO-2ch"]
    assert streams[0]["group"] == "239.69.83.171" and streams[0]["sdp"].startswith("v=0")
    assert "last_seen" not in streams[0]

    # A later "delete" announcement removes it
    sock2 = FakeSock([sap_packet(SDP_L24, delete=True)], r)
    r._sap_sock = sock2  # type: ignore[assignment]
    r._sap_loop(sock2)  # type: ignore[arg-type]
    assert r.get_discovered() == []

    # Entries not refreshed within the expiry window disappear
    sock3 = FakeSock([sap_packet(SDP_L24)], r)
    r._sap_sock = sock3  # type: ignore[assignment]
    r._sap_loop(sock3)  # type: ignore[arg-type]
    monkeypatch.setattr("app.renderers.aes67.SAP_EXPIRY_S", -1.0)
    assert r.get_discovered() == []


# ------------------------------------------------------------------ API


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app) as c:
        yield c


def test_api_config_validation_status_and_modules(client) -> None:
    cfg = client.get("/api/config").json()
    assert cfg["renderers"]["aes67"]["enabled"] is False
    assert client.get("/api/status").json()["renderers"]["aes67"]["status"] == "disabled"
    assert client.get("/api/aes67/streams").json() == {"streams": []}

    renderers = cfg["renderers"]
    port = free_udp_port()
    renderers["aes67"].update(
        enabled=True,
        multicast_group="127.0.0.1",  # unicast: no multicast support needed to test
        port=port,
        sap_discovery=False,
    )
    assert client.put("/api/config/renderers", json=renderers).status_code == 200
    try:
        st = client.get("/api/status").json()["renderers"]["aes67"]
        assert st["enabled"] and st["running"] and st["status"] == "advertising"
        assert str(port) in st["detail"]
    finally:
        renderers["aes67"]["enabled"] = False
        client.put("/api/config/renderers", json=renderers)

    bad = dict(renderers, aes67=dict(renderers["aes67"], sdp="not an sdp"))
    assert client.put("/api/config/renderers", json=bad).status_code == 422
    bad = dict(renderers, aes67=dict(renderers["aes67"], sample_rate=11111))
    assert client.put("/api/config/renderers", json=bad).status_code == 422

    from app.system.monitor import (
        check_all_module_updates,
        get_installed_module_versions,
    )

    rends = client.app.state.orchestrator.renderers
    assert "aes67" not in get_installed_module_versions(rends)
    assert client.post("/api/modules/aes67/update").status_code == 400
    import asyncio

    rows = asyncio.run(check_all_module_updates(rends))
    assert "aes67" not in [r["id"] for r in rows]  # no upstream project to track


def test_orchestrator_accepts_aes67_events(client) -> None:
    ev = {
        "source": "aes67",
        "event": "play",
        "incoming_format": "AES67",
        "incoming_rate": 48000,
        "incoming_bit_depth": 24,
        "title": "AES67 stream 'x'",
        "artist": "10.0.0.5",
    }
    assert client.post("/api/internal/event", json=ev).json()["accepted"] is True
    assert client.get("/api/internal/stream-lock").json()["active_source"] == "aes67"
    client.post("/api/internal/event", json={"source": "aes67", "event": "stop"})
