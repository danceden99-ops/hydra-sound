"""Draws on a display through the kernel's own display driver (DRM/KMS). No desktop, no libraries.

A plain memory buffer ("dumb buffer") is put on the connector once; after that the picture changes by
writing into it. When the program ends the kernel shows the text console again.
"""

from __future__ import annotations

import ctypes as c
import fcntl
import mmap
import os
import re
from pathlib import Path

SYS = Path("/sys/class/drm")
CONNECTOR_TYPES = {"HDMI-A": 11, "HDMI-B": 12, "DVI-D": 3, "DP": 10, "Virtual": 15}
BEST = (1920, 1080)
CONNECTED = 1


class DisplayError(RuntimeError):
    """The display cannot be used; the text says why."""


u16, u32, u64, i32 = c.c_uint16, c.c_uint32, c.c_uint64, c.c_int32


class ModeInfo(c.Structure):
    _fields_ = [
        ("clock", u32), ("hdisplay", u16), ("hsync_start", u16), ("hsync_end", u16), ("htotal", u16), ("hskew", u16),
        ("vdisplay", u16), ("vsync_start", u16), ("vsync_end", u16), ("vtotal", u16), ("vscan", u16),
        ("vrefresh", u32), ("flags", u32), ("type", u32), ("name", c.c_char * 32),
    ]  # fmt: skip


class CardRes(c.Structure):
    _fields_ = [
        ("fb_id_ptr", u64), ("crtc_id_ptr", u64), ("connector_id_ptr", u64), ("encoder_id_ptr", u64), ("count_fbs", u32), ("count_crtcs", u32),
        ("count_connectors", u32), ("count_encoders", u32), ("min_width", u32), ("max_width", u32), ("min_height", u32), ("max_height", u32),
    ]  # fmt: skip


class GetConnector(c.Structure):
    _fields_ = [
        ("encoders_ptr", u64), ("modes_ptr", u64), ("props_ptr", u64), ("prop_values_ptr", u64), ("count_modes", u32), ("count_props", u32),
        ("count_encoders", u32), ("encoder_id", u32), ("connector_id", u32), ("connector_type", u32), ("connector_type_id", u32),
        ("connection", u32), ("mm_width", u32), ("mm_height", u32), ("subpixel", u32), ("pad", u32),
    ]  # fmt: skip


class GetEncoder(c.Structure):
    _fields_ = [("encoder_id", u32), ("encoder_type", u32), ("crtc_id", u32), ("possible_crtcs", u32), ("possible_clones", u32)]


class Crtc(c.Structure):
    _fields_ = [
        ("set_connectors_ptr", u64), ("count_connectors", u32), ("crtc_id", u32), ("fb_id", u32), ("x", u32), ("y", u32),
        ("gamma_size", u32), ("mode_valid", u32), ("mode", ModeInfo),
    ]  # fmt: skip


class CreateDumb(c.Structure):
    _fields_ = [("height", u32), ("width", u32), ("bpp", u32), ("flags", u32), ("handle", u32), ("pitch", u32), ("size", u64)]


class MapDumb(c.Structure):
    _fields_ = [("handle", u32), ("pad", u32), ("offset", u64)]


class FbCmd(c.Structure):
    _fields_ = [("fb_id", u32), ("width", u32), ("height", u32), ("pitch", u32), ("bpp", u32), ("depth", u32), ("handle", u32)]


class GetProperty(c.Structure):
    _fields_ = [("values_ptr", u64), ("enum_blob_ptr", u64), ("prop_id", u32), ("flags", u32), ("name", c.c_char * 32), ("count_values", u32), ("count_enum_blobs", u32)]


class SetProperty(c.Structure):
    _fields_ = [("value", u64), ("prop_id", u32), ("connector_id", u32)]


class DirtyFb(c.Structure):
    _fields_ = [("fb_id", u32), ("flags", u32), ("color", u32), ("num_clips", u32), ("clips_ptr", u64)]


def _iowr(nr: int, kind) -> int:
    return (3 << 30) | (c.sizeof(kind) << 16) | (ord("d") << 8) | nr


SET_MASTER = (ord("d") << 8) | 0x1E
GET_RESOURCES, SET_CRTC = _iowr(0xA0, CardRes), _iowr(0xA2, Crtc)
GET_ENCODER, GET_CONNECTOR = _iowr(0xA6, GetEncoder), _iowr(0xA7, GetConnector)
ADD_FB, DIRTY_FB = _iowr(0xAE, FbCmd), _iowr(0xB1, DirtyFb)
CREATE_DUMB, MAP_DUMB = _iowr(0xB2, CreateDumb), _iowr(0xB3, MapDumb)
GET_PROPERTY, SET_PROPERTY = _iowr(0xAA, GetProperty), _iowr(0xAB, SetProperty)
DPMS_ON, DPMS_OFF = 0, 3


# ------------------------------------------------------------------ what is plugged in


def connectors(sys: Path = SYS) -> list[dict]:
    """Every display socket: ``{"card", "name", "connected"}``. Reads what the kernel already knows."""
    out = []
    for folder in sorted(sys.glob("card*-*")):
        m = re.match(r"^(card\d+)-(.+)-(\d+)$", folder.name)
        if not m or m.group(2) not in CONNECTOR_TYPES:
            continue
        try:
            status = (folder / "status").read_text(encoding="ascii").strip()
        except OSError:
            continue
        out.append({"card": m.group(1), "name": f"{m.group(2)}-{m.group(3)}", "connected": status == "connected"})
    return out


def choose_mode(modes: list[ModeInfo]) -> ModeInfo:
    """1920 x 1080 if the display has it (more would only cost memory), else the largest that is smaller,
    else its smallest. Among equals the display's own favourite, then the usual 60 Hz."""
    if not modes:
        raise DisplayError("The display does not say which pictures it can show.")

    def rank(m: ModeInfo) -> tuple:
        w, h = m.hdisplay, m.vdisplay
        fits = w <= BEST[0] and h <= BEST[1]
        interlaced = bool(m.flags & 0x10)
        return (not interlaced, fits, w * h if fits else -w * h, bool(m.type & 8), 50 <= m.vrefresh <= 60, m.vrefresh == 60)

    return max(modes, key=rank)


# ------------------------------------------------------------------ the display


class Display:
    """One connector showing one buffer of 32-bit pixels (blue, green, red, unused)."""

    def __init__(self, card: str, connector: str) -> None:
        kind, number = connector.rsplit("-", 1)
        self._map: mmap.mmap | None = None
        try:
            self._fd = os.open(f"/dev/dri/{card}", os.O_RDWR | os.O_CLOEXEC)
        except OSError as exc:
            raise DisplayError(f"The display driver cannot be opened ({exc.strerror}).") from exc
        try:
            try:
                fcntl.ioctl(self._fd, SET_MASTER, 0)
            except OSError as exc:
                raise DisplayError("Another program uses the display (a desktop?).") from exc
            self._show(CONNECTOR_TYPES[kind], int(number))
        except OSError as exc:
            self.close()
            raise DisplayError(f"The display driver refused ({exc.strerror}).") from exc
        except DisplayError:
            self.close()
            raise

    def _call(self, request: int, data):
        fcntl.ioctl(self._fd, request, data)
        return data

    def _show(self, kind: int, number: int) -> None:
        res = self._call(GET_RESOURCES, CardRes())
        crtcs, conns = (u32 * res.count_crtcs)(), (u32 * res.count_connectors)()
        wanted = CardRes(crtc_id_ptr=c.addressof(crtcs), connector_id_ptr=c.addressof(conns), count_crtcs=len(crtcs), count_connectors=len(conns))
        self._call(GET_RESOURCES, wanted)
        for cid in conns:
            conn = self._call(GET_CONNECTOR, GetConnector(connector_id=cid))  # also asks the display again
            if (conn.connector_type, conn.connector_type_id) == (kind, number):
                break
        else:
            raise DisplayError("That display socket does not exist.")
        if conn.connection != CONNECTED:
            raise DisplayError("No display is connected.")
        self._connector = cid
        modes, encoders = (ModeInfo * conn.count_modes)(), (u32 * conn.count_encoders)()
        self._call(GET_CONNECTOR, GetConnector(connector_id=cid, modes_ptr=c.addressof(modes), count_modes=len(modes), encoders_ptr=c.addressof(encoders), count_encoders=len(encoders)))
        mode = choose_mode(list(modes))
        crtc = self._crtc_for(conn.encoder_id, list(encoders), list(crtcs))
        self.width, self.height = mode.hdisplay, mode.vdisplay

        buf = self._call(CREATE_DUMB, CreateDumb(width=self.width, height=self.height, bpp=32))
        self.pitch = buf.pitch
        self._fb = self._call(ADD_FB, FbCmd(width=self.width, height=self.height, pitch=buf.pitch, bpp=32, depth=24, handle=buf.handle)).fb_id
        where = self._call(MAP_DUMB, MapDumb(handle=buf.handle))
        self._map = mmap.mmap(self._fd, buf.size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE, offset=where.offset)
        self._map[:] = bytes(buf.size)  # black, not what was in that memory
        ids = (u32 * 1)(cid)
        self._call(SET_CRTC, Crtc(crtc_id=crtc, fb_id=self._fb, set_connectors_ptr=c.addressof(ids), count_connectors=1, mode=mode, mode_valid=1))
        self.changed()

    def _crtc_for(self, current: int, encoders: list[int], crtcs: list[int]) -> int:
        for eid in ([current] if current else []) + encoders:
            enc = self._call(GET_ENCODER, GetEncoder(encoder_id=eid))
            if enc.crtc_id in crtcs:
                return enc.crtc_id
            for i, crtc in enumerate(crtcs):
                if enc.possible_crtcs & (1 << i):
                    return crtc
        raise DisplayError("The display driver has no free output.")

    def draw(self, pixels: bytes, x: int, y: int, width: int, height: int) -> None:
        """A rectangle of pixels at (x, y). Parts outside the picture are left out."""
        row = width * 4
        left, right = max(0, x), min(self.width, x + width)
        if right <= left:
            return
        skip, size = (left - x) * 4, (right - left) * 4
        for i in range(max(0, -y), min(height, self.height - y)):
            to, start = (y + i) * self.pitch + left * 4, i * row + skip
            self._map[to : to + size] = pixels[start : start + size]

    def power(self, on: bool) -> None:
        """Sleep and wake, with the display driver's power control (DPMS). OSError if it cannot."""
        count = self._call(GET_CONNECTOR, GetConnector(connector_id=self._connector))
        ids, values = (u32 * count.count_props)(), (u64 * count.count_props)()
        modes, encoders = (ModeInfo * max(1, count.count_modes))(), (u32 * max(1, count.count_encoders))()
        self._call(GET_CONNECTOR, GetConnector(connector_id=self._connector, props_ptr=c.addressof(ids), prop_values_ptr=c.addressof(values), count_props=len(ids),
                                               modes_ptr=c.addressof(modes), count_modes=len(modes), encoders_ptr=c.addressof(encoders), count_encoders=len(encoders)))  # fmt: skip
        for pid in ids:
            if self._call(GET_PROPERTY, GetProperty(prop_id=pid)).name == b"DPMS":
                self._call(SET_PROPERTY, SetProperty(value=DPMS_ON if on else DPMS_OFF, prop_id=pid, connector_id=self._connector))
                return
        raise OSError("this display driver has no power control")

    def changed(self) -> None:
        """Some drivers copy the buffer and must be told; the others do not know the question."""
        try:
            self._call(DIRTY_FB, DirtyFb(fb_id=self._fb))
        except OSError:
            pass

    def close(self) -> None:
        if self._map is not None:
            self._map.close()
            self._map = None
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1
