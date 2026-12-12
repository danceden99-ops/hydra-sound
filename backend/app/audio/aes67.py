"""AES67 / RTP audio-over-IP parsing (receive side).

AES67 (AES standard for high-performance streaming audio-over-IP interoperability) carries
linear PCM in RTP (RFC 3550) packets, normally IPv4 multicast, described by an SDP file
(RFC 4566 / RFC 7273) that devices announce with SAP (RFC 2974) or publish via NMOS/RTSP.

This module is pure parsing and format conversion with no I/O, so it is easy to test.
Hydra does not run a PTP (IEEE 1588) clock: it plays the stream through a jitter buffer
like any other network source, which is right for listening but is not sample-accurate
synchronisation with other AES67 devices.

Supported payloads: L16 and L24 (the two AES67 requires) at 44.1/48/88.2/96/176.4/192 kHz,
1-64 channels. Other encodings (AM824/L32/compressed) are rejected with a clear message.
"""

from __future__ import annotations

import ipaddress
import struct
from dataclasses import dataclass

import numpy as np

RTP_VERSION = 2
RTP_MIN_HEADER = 12
MAX_PACKET_SIZE = 9000  # jumbo frame upper bound; AES67 packets are normally <= 1440 bytes
SUPPORTED_RATES = (44100, 48000, 88200, 96000, 176400, 192000)
MAX_CHANNELS = 64
SAP_GROUP = "224.2.127.254"
SAP_PORT = 9875

# Static RTP payload types that need no rtpmap line (RFC 3551): name, rate, channels.
_STATIC_PAYLOADS = {10: ("L16", 44100, 2), 11: ("L16", 44100, 1)}
# Encoding -> (bytes per sample, ALSA format of the little-endian player stream, bit depth)
_ENCODINGS = {"L16": (2, "S16_LE", 16), "L24": (3, "S24_3LE", 24)}


class SDPError(ValueError):
    """The SDP is not an AES67 stream Hydra can receive (message is shown to the user)."""


@dataclass(frozen=True)
class RTPPacket:
    payload_type: int
    marker: bool
    sequence: int
    timestamp: int
    ssrc: int
    payload: bytes


def parse_rtp(data: bytes) -> RTPPacket | None:
    """Return the RTP packet, or None if it is not a well-formed RTP v2 packet."""
    n = len(data)
    if n < RTP_MIN_HEADER or n > MAX_PACKET_SIZE:
        return None
    b0, b1 = data[0], data[1]
    if b0 >> 6 != RTP_VERSION:
        return None
    padding = bool(b0 & 0x20)
    extension = bool(b0 & 0x10)
    csrc = b0 & 0x0F
    offset = RTP_MIN_HEADER + 4 * csrc
    if extension:
        if n < offset + 4:
            return None
        offset += 4 + 4 * struct.unpack("!H", data[offset + 2 : offset + 4])[0]
    end = n
    if padding:
        if n == 0 or data[-1] == 0 or data[-1] > n - offset:
            return None
        end = n - data[-1]
    if offset >= end:
        return None
    seq, ts, ssrc = struct.unpack("!HII", data[2:12])
    return RTPPacket(
        payload_type=b1 & 0x7F,
        marker=bool(b1 & 0x80),
        sequence=seq,
        timestamp=ts,
        ssrc=ssrc,
        payload=data[offset:end],
    )


def signed_diff(received: int, expected: int, bits: int) -> int:
    """Signed distance of ``received`` from ``expected`` in a ``bits``-wide wrapping counter."""
    mod = 1 << bits
    diff = (received - expected) & (mod - 1)
    return diff - mod if diff >= mod >> 1 else diff


@dataclass(frozen=True)
class AES67Stream:
    """What the receiver needs to know about one stream (from SDP or manual settings)."""

    name: str
    group: str  # multicast group (or the unicast address the sender targets)
    port: int
    encoding: str  # "L16" | "L24"
    sample_rate: int
    channels: int
    payload_type: int | None = None  # None = accept any
    ptime_ms: float | None = None
    source_ip: str = ""  # sender filter (from a=source-filter / manual), "" = any
    ttl: int = 32

    @property
    def is_multicast(self) -> bool:
        try:
            return ipaddress.ip_address(self.group).is_multicast
        except ValueError:
            return False

    @property
    def sample_bytes(self) -> int:
        return _ENCODINGS[self.encoding][0]

    @property
    def alsa_format(self) -> str:
        return _ENCODINGS[self.encoding][1]

    @property
    def bit_depth(self) -> int:
        return _ENCODINGS[self.encoding][2]

    def out_channels(self) -> int:
        """Channels handed to the player: mono stays mono, anything else is a stereo pair."""
        return 1 if self.channels == 1 else 2

    def player_format(self) -> tuple[int, int, str]:
        return (self.sample_rate, self.out_channels(), self.alsa_format)

    def describe(self) -> str:
        return (
            f"{self.group}:{self.port} {self.encoding} {self.sample_rate / 1000:g} kHz "
            f"{self.channels} ch"
        )


def validate_stream(stream: AES67Stream) -> AES67Stream:
    """Raise SDPError unless Hydra can play this stream; returns it for chaining."""
    if stream.encoding not in _ENCODINGS:
        raise SDPError(
            f"Unsupported encoding {stream.encoding!r}: only L16 and L24 PCM are supported"
        )
    if stream.sample_rate not in SUPPORTED_RATES:
        raise SDPError(f"Unsupported sample rate {stream.sample_rate} Hz")
    if not 1 <= stream.channels <= MAX_CHANNELS:
        raise SDPError(f"Unsupported channel count {stream.channels}")
    if not 1024 <= stream.port <= 65535:
        raise SDPError(f"Port {stream.port} is outside 1024-65535")
    try:
        addr = ipaddress.IPv4Address(stream.group)
    except ValueError as exc:
        raise SDPError(f"Only IPv4 streams are supported (got {stream.group!r})") from exc
    if addr.is_unspecified:
        raise SDPError("Invalid stream address")
    return stream


def _strip_ttl(address: str) -> tuple[str, int]:
    """'239.69.1.1/32' -> ('239.69.1.1', 32); a trailing '/<n>' address count is ignored."""
    parts = address.split("/")
    ttl = 32
    if len(parts) > 1 and parts[1].isdigit():
        ttl = int(parts[1])
    return parts[0], ttl


def parse_sdp(text: str) -> AES67Stream:
    """Parse an SDP description of an AES67 audio stream (first audio media section).

    Raises SDPError with a user-readable message if the stream cannot be received.
    """
    session_name = ""
    session_conn: tuple[str, int] | None = None
    media: dict | None = None
    for raw in text.replace("\r", "").split("\n"):
        line = raw.strip()
        if len(line) < 2 or line[1] != "=":
            continue
        key, value = line[0], line[2:].strip()
        if key == "s" and media is None:
            session_name = value
        elif key == "c":
            fields = value.split()
            if len(fields) >= 3 and fields[0] == "IN" and fields[1] == "IP4":
                conn = _strip_ttl(fields[2])
                if media is None:
                    session_conn = conn
                elif media["conn"] is None:
                    media["conn"] = conn
        elif key == "m":
            if media is not None and media["kind"] == "audio":
                break  # only the first audio section
            fields = value.split()
            if len(fields) >= 4:
                try:
                    port = int(fields[1])
                except ValueError:
                    port = 0
                media = {
                    "kind": fields[0],
                    "port": port,
                    "proto": fields[2],
                    "pts": [int(p) for p in fields[3:] if p.isdigit()],
                    "conn": None,
                    "rtpmap": {},
                    "ptime": None,
                    "source": "",
                }
        elif key == "a" and media is not None:
            if value.startswith("rtpmap:"):
                body = value[len("rtpmap:") :].split(None, 1)
                if len(body) == 2 and body[0].isdigit():
                    media["rtpmap"][int(body[0])] = body[1].strip()
            elif value.startswith("ptime:"):
                try:
                    media["ptime"] = float(value[len("ptime:") :])
                except ValueError:
                    pass
            elif value.startswith("source-filter:"):
                fields = value[len("source-filter:") :].split()
                # " incl IN IP4 <dest> <src> [<src>...]"
                if len(fields) >= 5 and fields[0] == "incl" and fields[2] == "IP4":
                    media["source"] = fields[4]

    if media is None or media["kind"] != "audio":
        raise SDPError("The SDP has no audio stream (no 'm=audio' line)")
    if "RTP/AVP" not in media["proto"]:
        raise SDPError(f"Unsupported transport {media['proto']!r}: need RTP/AVP")
    conn = media["conn"] or session_conn
    if conn is None:
        raise SDPError("The SDP has no connection address ('c=IN IP4 ...' line)")
    if not media["pts"]:
        raise SDPError("The SDP lists no RTP payload type")

    # Pick the first payload type we understand.
    chosen: tuple[int, str, int, int] | None = None
    last_error = "no supported payload"
    for pt in media["pts"]:
        if pt in media["rtpmap"]:
            fields = media["rtpmap"][pt].split("/")
            enc = fields[0].upper()
            try:
                rate = int(fields[1])
                channels = int(fields[2]) if len(fields) > 2 else 1
            except (IndexError, ValueError):
                last_error = f"bad rtpmap for payload type {pt}"
                continue
        elif pt in _STATIC_PAYLOADS:
            enc, rate, channels = _STATIC_PAYLOADS[pt]
        else:
            last_error = f"payload type {pt} has no rtpmap"
            continue
        if enc not in _ENCODINGS:
            last_error = f"unsupported encoding {enc} (only L16 and L24 PCM)"
            continue
        chosen = (pt, enc, rate, channels)
        break
    if chosen is None:
        raise SDPError(f"No playable stream: {last_error}")
    pt, enc, rate, channels = chosen

    # Sender filter only from an explicit a=source-filter: the o= address is often a
    # controller, not the sender, and would silently block a valid stream.
    source = media["source"]
    stream = AES67Stream(
        name=session_name or "AES67 stream",
        group=conn[0],
        port=media["port"],
        encoding=enc,
        sample_rate=rate,
        channels=channels,
        payload_type=pt,
        ptime_ms=media["ptime"],
        source_ip=source,
        ttl=conn[1],
    )
    return validate_stream(stream)


def convert_payload(stream: AES67Stream, payload: bytes, channel_offset: int = 0) -> bytes | None:
    """Convert a big-endian RTP payload to interleaved little-endian ``player_format`` PCM.

    For multichannel streams the stereo pair starting at ``channel_offset`` is played
    (clamped so a pair always exists). Returns None when the payload is not a whole
    number of frames.
    """
    width = stream.sample_bytes
    frame_bytes = width * stream.channels
    if not payload or len(payload) % frame_bytes:
        return None
    frames = len(payload) // frame_bytes
    arr = np.frombuffer(payload, dtype=np.uint8).reshape(frames, stream.channels, width)
    out = stream.out_channels()
    if stream.channels > out:
        start = max(0, min(channel_offset, stream.channels - out))
        arr = arr[:, start : start + out, :]
    return np.ascontiguousarray(arr[:, :, ::-1]).tobytes()  # network byte order -> LE


# --- SAP (Session Announcement Protocol, RFC 2974) --------------------------------------


@dataclass(frozen=True)
class SAPAnnouncement:
    msg_id: int
    origin: str
    deleted: bool
    sdp: str


def parse_sap(data: bytes) -> SAPAnnouncement | None:
    """Parse a SAP packet carrying an SDP payload; None for anything else."""
    if len(data) < 8:
        return None
    b0 = data[0]
    if b0 >> 5 != 1:  # SAP version 1
        return None
    ipv6 = bool(b0 & 0x10)
    deleted = bool(b0 & 0x04)
    if b0 & 0x03:  # encrypted or compressed payload: not supported
        return None
    auth_len = data[1] * 4
    msg_id = struct.unpack("!H", data[2:4])[0]
    addr_len = 16 if ipv6 else 4
    pos = 4 + addr_len
    if len(data) < pos + auth_len:
        return None
    try:
        origin = str(ipaddress.ip_address(data[4:pos]))
    except ValueError:
        return None
    pos += auth_len
    payload = data[pos:]
    if payload.startswith(b"v=0"):
        body = payload
    else:  # optional MIME type string, NUL terminated
        nul = payload.find(b"\x00")
        if nul < 0 or payload[:nul].strip() != b"application/sdp":
            return None
        body = payload[nul + 1 :]
    try:
        sdp = body.decode("utf-8", "replace")
    except Exception:
        return None
    return SAPAnnouncement(msg_id=msg_id, origin=origin, deleted=deleted, sdp=sdp)
