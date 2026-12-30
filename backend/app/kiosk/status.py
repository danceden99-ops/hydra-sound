"""What the main box shows on every status screen, as a small JSON answer.

The main box also decides when the screen saver starts, so all displays change together: after
``IDLE_S`` with nothing playing and nobody using it (a web page, a remote, Home Assistant).
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import time
from urllib.parse import urlsplit

import httpx

from app.audio import mimo_play, path_view, profiles
from app.audio import multichannel as mc
from app.audio.camilladsp import CAMILLA_WS_PORT
from app.config import HydraConfig
from app.network.cluster import get_unit_name
from app.network.output_status import output_status

logger = logging.getLogger(__name__)

IDLE_S = 10 * 60.0
TICK_S = 5.0
SOUND_DBFS = -70.0  # a line input below this carries nothing but its own noise
SAVER_TEXT = "no active hydrasound sessions"
MAX_ART = 6 * 1024 * 1024
MAX_BOXES = 5

SOURCES = {
    "spotify": "Spotify Connect", "qobuz": "Qobuz Connect", "airplay": "AirPlay", "dlna": "DLNA / UPnP", "slimproto": "Slimproto",
    "googlecast": "Google Cast", "bluetooth": "Bluetooth", "vban": "VBAN", "aes67": "AES67", "usb_input": "Line input",
}  # fmt: skip
SHORT = {**SOURCES, "spotify": "Spotify", "qobuz": "Qobuz"}
LOSSY = {"spotify", "bluetooth", "airplay", "googlecast"}

# The health page's problems in a few words: these must fit in the corner, and stay the same from second to second.
PROBLEMS = {
    ("xrun", "red"): "Audio dropout just now", "xrun": "Audio dropout a few minutes ago", "dsp_load": "Sound processing is near its limit",
    "dsp_clipping": "The sound was too loud and clipped", ("power", "red"): "Too little power or too hot", "power": "Low power or heat since the last start",
    "temperature": "The box is hot", "cpu": "The processor is very busy", "line_rate": "The line input loses sound", "dsp_loopback": "Sound processing uses its fallback",
    "rear_clock": "The rear box has the wrong time", "output_check": "Muted: unsafe speaker setup", "clock_sync": "The clock is not synced",
}  # fmt: skip


# ------------------------------------------------------------------ is anything going on?


class Idle:
    """Since when nothing plays and nobody does anything."""

    def __init__(self, now=time.monotonic) -> None:
        self._now = now
        self._since = now()
        self._seen: object = None

    def touch(self) -> None:
        """Somebody uses the web page."""
        self._since = self._now()

    def tick(self, active: bool, controls: object = None) -> None:
        """``controls``: volume, mute and profile. A change means that somebody used a remote."""
        if active or (self._seen is not None and controls != self._seen):
            self._since = self._now()
        self._seen = controls

    @property
    def saver(self) -> bool:
        return self._now() - self._since >= IDLE_S


async def line_peak_db(port: int = CAMILLA_WS_PORT) -> float | None:
    """The line input's level now. None: it cannot be read (no CamillaDSP in the path)."""
    import websockets

    async def ask() -> float | None:
        async with websockets.connect(f"ws://127.0.0.1:{port}", open_timeout=0.5) as ws:
            await ws.send('"GetCaptureSignalPeak"')
            value = json.loads(await ws.recv()).get("GetCaptureSignalPeak", {}).get("value")
            return max(float(v) for v in value) if value else None

    try:
        return await asyncio.wait_for(ask(), timeout=1.5)
    except Exception:
        return None


async def is_active(state) -> bool:
    """Is there an audio session? A line input that is switched on but silent is none."""
    stream = state.orchestrator.stream
    if getattr(state.orchestrator, "locked_by", ""):
        return True  # Subwoofer Tuning is open
    if stream.active_source == "usb_input" and stream.state != "idle":
        peak = await line_peak_db()
        return peak is None or peak > SOUND_DBFS
    return bool(stream.active_source) and stream.state in ("playing", "paused")


def _controls(cfg: HydraConfig) -> tuple:
    return (cfg.volume.current_volume, cfg.volume.muted, cfg.volume.mode, cfg.profiles.active_id)


async def tick(state) -> None:
    state.kiosk_idle.tick(await is_active(state), _controls(state.config_store.get()))


async def watch(state) -> None:
    """Also when no display asks: a display that is plugged in later must know how long it has been quiet."""
    while True:
        try:
            await tick(state)
            from app.kiosk import rest  # here: rest builds on this module

            await rest.keep_time(state)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("status screen: %s", exc)
        await asyncio.sleep(TICK_S)


# ------------------------------------------------------------------ words


def _rate(hz: int | None) -> str:
    return f"{hz / 1000:.1f}".removesuffix(".0") + " kHz" if hz else ""


def _format(stream, which: str) -> str:
    bits = getattr(stream, f"{which}_bit_depth")
    parts = [getattr(stream, f"{which}_format"), _rate(getattr(stream, f"{which}_rate")), f"{bits}-bit" if bits else ""]
    return ", ".join(str(p) for p in parts if p)


def _playing_buses(cfg: HydraConfig, source: str | None) -> list:
    if not cfg.multichannel.enabled:
        return [cfg.outputs[0]]
    routed = mc.routed_bus_ids(cfg, "input_b" if source == "usb_input" else "input_a")
    return [b for b in cfg.outputs if b.id in routed and not b.muted]


def _names(items: list[str]) -> str:
    return ", ".join(dict.fromkeys(items))


def eq_node(cfg: HydraConfig, source: str | None, dsp: bool) -> dict:
    """The Room EQ box: with a FIR filter in use, its name."""
    buses = _playing_buses(cfg, source)
    fir = [(b, p) for b in buses if (p := mc.bus_preset(cfg, b)) and mc.bus_has_fir(cfg, b)]
    iir = [p for b in buses if (p := mc.bus_preset(cfg, b)) and not mc.bus_has_fir(cfg, b)]
    if fir:
        names = _names([p.name for _b, p in fir])
        some = f", {len(fir)} of {len(buses)} outputs" if len(fir) < len(buses) else ""
        return {"title": "FIR filters" if "," in names else "FIR filter", "line": names, "detail": f"Room EQ on{some}", "tone": "dsp"}
    if iir:
        return {"title": "Room EQ", "line": _names([p.name for p in iir]), "detail": "On, no FIR", "tone": "dsp"}
    if dsp:
        return {"title": "Room EQ", "line": "Off", "detail": "No FIR", "tone": ""}
    return {"title": "Processing", "line": "None", "detail": "" if source in LOSSY or not source else "Bit-perfect", "tone": ""}


def _boxes(state, cfg: HydraConfig, renderers: dict) -> tuple[list[dict], bool]:
    """Every box and whether it is all right. The flag: the rear sub is missing."""
    out = output_status(cfg, renderers) or {}
    bad = out.get("status") == "error"
    boxes = [{"name": get_unit_name(cfg), "ok": not bad, "text": "output not connected" if bad else "ready"}]
    rear_ip, rear_gone = "", False
    if cfg.system.node_role == "master" and cfg.dba.enabled and cfg.dba.paired_slave_ip:
        rear_ip = cfg.dba.paired_slave_ip
        online = bool(state.slave_health.get_status().get("online"))
        rear_gone = not online
        boxes.append({"name": cfg.dba.paired_slave_hostname or "Rear box", "ok": online, "text": "ready" if online else "offline"})
    if cfg.cluster.role == "leader":
        for f in cfg.cluster.known_followers:
            if f.ip == rear_ip:
                continue
            ok = f.status == "online" and f.output_status != "error"
            boxes.append({"name": f.name or f.ip, "ok": ok, "text": "ready" if ok else "offline" if f.status != "online" else "output not connected"})
    if len(boxes) > MAX_BOXES:  # what is wrong comes first
        boxes = [boxes[0], *sorted(boxes[1:], key=lambda b: b["ok"])][:MAX_BOXES]
    return boxes, rear_gone


def _notice(cfg: HydraConfig, health: dict, rear_silent: bool, hw_error: str | None) -> dict:
    """The one sentence at the bottom right."""
    if state_error := next(iter(mc.crossover_safety(cfg)), None):
        return {"text": f"{state_error['name']} is muted by its protection", "level": "bad"}
    if rear_silent:
        return {"text": "The rear sub is silent", "level": "bad"}
    if hw_error:
        return {"text": "The volume control has a problem", "level": "bad"}
    issues = sorted((health.get("overall") or {}).get("issues") or [], key=lambda i: i.get("level") != "red")
    if issues:
        first, level = issues[0], issues[0].get("level")
        text = PROBLEMS.get((first["key"], level)) or PROBLEMS.get(first["key"])
        if not text and first["key"].startswith("renderer:"):
            text = f"{SHORT.get(first['key'][9:], first['key'][9:])} has a problem"
        return {"text": text or "Needs attention, see the web page", "level": "bad" if level == "red" else "warn"}
    return {"text": "No audio problems", "level": ""}


def art_id(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:16] if _fetchable(url) else ""


def build(state, health: dict) -> dict:
    """The whole picture as text and numbers. Changes nothing."""
    cfg: HydraConfig = state.config_store.get()
    orch = state.orchestrator
    orch.refresh_outgoing_format(cfg)
    s, vol = orch.stream, cfg.volume
    renderers = orch.get_renderers_status(cfg)
    dsp = bool(state.pipeline.requires_dsp(cfg.audio, vol, cfg.eq)) or cfg.multichannel.enabled
    source = s.active_source if s.state != "idle" else None
    line = source == "usb_input"
    pc = cfg.profiles
    active = pc.get(pc.active_id) if pc.enabled else None
    fixed = profiles.fixed_level(cfg) is not None
    boxes, rear_gone = _boxes(state, cfg, renderers)
    rear = cfg.system.node_role == "master" and cfg.dba.enabled and cfg.dba.rear_output_enabled and not cfg.dba.rear_muted
    rear_silent = rear and rear_gone

    title = s.title or (SOURCES.get(source, source) if source else "Nothing playing")
    artist, album = s.artist, s.album
    if line:
        jack = path_view._line_jack(cfg)
        title, artist, album = active.name if active else "Line input", jack.label if jack else cfg.renderers.usb_input.device_name, ""
    buses = _playing_buses(cfg, source)
    if cfg.multichannel.enabled:
        n = len(buses)
        where = f"{n} output{'' if n == 1 else 's'}"
    else:
        where = cfg.audio.device_name or "No output chosen"
    if rear:
        where += ", no rear sub" if rear_silent else " and rear sub"
    broken = rear_silent or not boxes[0]["ok"]
    nodes = [
        {"title": "Source", "line": SHORT.get(source, source or "None"), "detail": _format(s, "incoming") if source else "", "tone": "on" if s.state == "playing" and source else ""},
        eq_node(mimo_play.as_played(cfg, "input_b" if line else "input_a") if cfg.multichannel.enabled else cfg, source, dsp),
        {
            "title": "Volume",
            "line": {"software": "Software", "hardware": "In the DAC"}.get(vol.mode, "Not used"),  # how loud is shown much bigger above
            "detail": "Fixed for this profile" if fixed else "" if vol.mode in ("software", "hardware") else "Full level",
            "tone": "dsp" if vol.mode == "software" else "",
        },
        {"title": "Outputs" if cfg.multichannel.enabled else "Output", "line": where, "detail": _format(s, "outgoing") if source else "", "tone": "bad" if broken else "on" if s.state == "playing" and source else ""},
    ]
    return {
        "v": 1,
        "mode": "status",
        "name": get_unit_name(cfg),
        "profile": active.name if active else "",
        "state": s.state if source else "idle",
        "heading": f"{SOURCES.get(source, source)}, {s.state}" if source else "Ready",
        "title": title,
        "artist": artist,
        "album": album,
        "art": art_id(s.artwork_url) if source and not line else "",
        "volume": None if vol.mode == "disabled" else {"percent": vol.current_volume, "muted": bool(vol.muted), "label": "Fixed volume" if fixed else "Volume"},
        "nodes": nodes,
        "boxes": boxes,
        "notice": _notice(cfg, health, rear_silent, state.volume_controller.hardware_error),
        "saver": state.kiosk_idle.saver,
        "saver_text": SAVER_TEXT,
    }


# ------------------------------------------------------------------ the album cover


def _fetchable(url: str) -> bool:
    """A cover on the internet or on a music server, never something on this box itself."""
    try:
        parts = urlsplit(url or "")
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host or host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return not (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast)


class Cover:
    """The cover of what plays now, fetched once."""

    def __init__(self) -> None:
        self._id, self._data = "", b""
        self._lock = asyncio.Lock()

    async def get(self, url: str) -> bytes:
        wanted = art_id(url)
        async with self._lock:
            if wanted and wanted != self._id:
                self._id, self._data = wanted, await self._fetch(url)
            return self._data if wanted else b""

    async def _fetch(self, url: str) -> bytes:
        try:
            async with httpx.AsyncClient(timeout=6.0, follow_redirects=False) as client:
                for _hop in range(3):
                    async with client.stream("GET", url) as res:
                        if res.is_redirect:
                            url = str(res.url.join(res.headers.get("location", "")))
                            if not _fetchable(url):
                                return b""
                            continue
                        if res.status_code != 200 or not res.headers.get("content-type", "").startswith("image/"):
                            return b""
                        data = b""
                        async for part in res.aiter_bytes():
                            data += part
                            if len(data) > MAX_ART:
                                return b""
                        return data
        except (httpx.HTTPError, ValueError) as exc:
            logger.debug("status screen: no cover: %s", exc)
        return b""
