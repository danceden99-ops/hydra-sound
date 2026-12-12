"""VBAN (VB-Audio Network) audio sub-protocol: packet parsing and sample conversion.

Layout and validity rules follow the VBAN specification as implemented by the
reference receiver https://github.com/quiniouben/vban (src/vban/vban.h, packet.c):

    4 bytes  'VBAN'
    1 byte   format_SR   bits 0-4 sample-rate index, bits 5-7 sub-protocol (0 = audio)
    1 byte   format_nbs  samples per frame - 1
    1 byte   format_nbc  channels - 1
    1 byte   format_bit  bits 0-2 sample format, bit 3 reserved (must be 0), bits 4-7 codec (0 = PCM)
    16 bytes stream name (NUL padded)
    4 bytes  frame counter (little endian, increments per packet)
    ...      interleaved PCM payload

Only the PCM audio sub-protocol is handled; text/serial sub-protocols and the
VBCA/VBCV codecs are ignored. This module is pure (no sockets, no ALSA) so it can be
unit tested directly.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

import numpy as np

# Upstream project this implementation follows, and the release it was last checked
# against. Bump REVIEWED_UPSTREAM_VERSION after reviewing a newer upstream release
# (the Services tab flags newer releases until you do).
UPSTREAM_REPO = "quiniouben/vban"
REVIEWED_UPSTREAM_VERSION = "v2.2.0"

HEADER_SIZE = 28
MAX_PACKET_SIZE = 1464
STREAM_NAME_SIZE = 16
DEFAULT_PORT = 6980

SR_LIST = (
    6000, 12000, 24000, 48000, 96000, 192000, 384000,
    8000, 16000, 32000, 64000, 128000, 256000, 512000,
    11025, 22050, 44100, 88200, 176400, 352800, 705600,
)  # fmt: skip

# format_bit & 7 -> (label, bytes per sample, ALSA format sent to the player, PCM bits)
# 12/10-bit packed integers (indices 6, 7) are not supported.
# 8-bit is treated as signed (S8), matching the reference receiver's ALSA backend.
_FORMATS = {
    0: ("8-bit", 1, "S8", 8),
    1: ("16-bit", 2, "S16_LE", 16),
    2: ("24-bit", 3, "S24_3LE", 24),
    3: ("32-bit", 4, "S32_LE", 32),
    4: ("32-bit float", 4, "S32_LE", 32),  # converted to 32-bit integer
    5: ("64-bit float", 8, "S32_LE", 32),  # converted to 32-bit integer
}

_SAMPLE_RATE_MASK = 0x1F
_PROTOCOL_MASK = 0xE0
_RESERVED_MASK = 0x08
_CODEC_MASK = 0xF0
_FORMAT_MASK = 0x07


@dataclass(frozen=True)
class VBANPacket:
    sample_rate: int
    channels: int  # channels in the packet (1-256)
    frames: int  # samples per channel in this packet
    bit_format: int  # raw format index (0-5)
    stream_name: str
    counter: int
    payload: bytes

    @property
    def format_label(self) -> str:
        return _FORMATS[self.bit_format][0]

    @property
    def bit_depth(self) -> int:
        return _FORMATS[self.bit_format][3]

    @property
    def out_channels(self) -> int:
        """Channels handed to the player: mono stays mono, >2 keeps the first two."""
        return 1 if self.channels == 1 else 2

    @property
    def player_format(self) -> tuple[int, int, str]:
        """(sample_rate, channels, ALSA format) the player must be opened with."""
        return (self.sample_rate, self.out_channels, _FORMATS[self.bit_format][2])


def parse_packet(data: bytes) -> VBANPacket | None:
    """Return the packet if it is a valid, supported VBAN PCM audio packet, else None."""
    if len(data) < HEADER_SIZE or len(data) > MAX_PACKET_SIZE or data[:4] != b"VBAN":
        return None
    sr_byte, nbs, nbc, bit_byte = data[4], data[5], data[6], data[7]
    if sr_byte & _PROTOCOL_MASK != 0:  # not the audio sub-protocol
        return None
    if bit_byte & _RESERVED_MASK or bit_byte & _CODEC_MASK:  # reserved bit / non-PCM codec
        return None
    sr_index = sr_byte & _SAMPLE_RATE_MASK
    fmt = bit_byte & _FORMAT_MASK
    if sr_index >= len(SR_LIST) or fmt not in _FORMATS:
        return None
    frames = nbs + 1
    channels = nbc + 1
    if frames * channels * _FORMATS[fmt][1] != len(data) - HEADER_SIZE:
        return None
    raw_name = data[8:24].split(b"\x00", 1)[0]
    try:
        name = raw_name.decode("ascii")
    except UnicodeDecodeError:
        name = raw_name.decode("latin-1")
    return VBANPacket(
        sample_rate=SR_LIST[sr_index],
        channels=channels,
        frames=frames,
        bit_format=fmt,
        stream_name=name,
        counter=struct.unpack("<I", data[24:28])[0],
        payload=data[HEADER_SIZE:],
    )


def convert_payload(pkt: VBANPacket) -> bytes:
    """Interleaved PCM bytes in ``pkt.player_format`` (extra channels dropped, floats -> S32)."""
    width = _FORMATS[pkt.bit_format][1]
    raw = np.frombuffer(pkt.payload, dtype=np.uint8)
    if pkt.bit_format in (4, 5):
        arr = np.frombuffer(pkt.payload, dtype="<f4" if pkt.bit_format == 4 else "<f8")
        arr = arr.reshape(pkt.frames, pkt.channels)[:, : pkt.out_channels]
        scaled = np.nan_to_num(arr.astype(np.float64), nan=0.0) * 2147483648.0
        clipped = np.clip(np.rint(scaled), -2147483648.0, 2147483647.0)
        return clipped.astype("<i4").tobytes()
    if pkt.channels == pkt.out_channels:
        return pkt.payload  # already in player format; nothing to copy or change
    frames = raw.reshape(pkt.frames, pkt.channels, width)[:, : pkt.out_channels, :]
    return frames.tobytes()


def counter_gap(expected: int, received: int) -> int:
    """Signed distance (in packets) from the expected to the received frame counter."""
    diff = (received - expected) & 0xFFFFFFFF
    return diff - 0x100000000 if diff >= 0x80000000 else diff
