"""DLNA/UPnP adapter powered by gmrender-resurrect."""

from __future__ import annotations

import html
import json
import logging
import queue
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import unquote, urlparse

from app.audio.alsa import format_named_alsa_device
from app.config import HydraConfig
from app.renderers.base import RendererAdapter, RendererMetadata

logger = logging.getLogger(__name__)

# GStreamer audio sink bin used when gmediarender supports --gstout-audiopipe.
# Both converters are passthrough when the device accepts the stream as-is, so
# bit-perfect playback is unaffected. When a resample is unavoidable (the DAC
# can't take the stream's rate) it runs at quality=10, the best GStreamer offers
# (playbin's default is 4). audioconvert keeps its default TPDF dither, which only
# applies when reducing bit depth; integer upscaling (S16 -> S32) stays exact.
AUDIO_PIPE_TEMPLATE = (
    'audioconvert ! audioresample quality=10 ! alsasink device="{device}"'
)

EVENT_URL = "http://127.0.0.1:8000/api/internal/event"

# Events are posted to the orchestrator over loopback. A lost "stop" would leave the
# stream lock held (display stuck on DLNA), so a failed post is retried briefly.
EVENT_POST_ATTEMPTS = 4
EVENT_POST_BACKOFF_S = 0.25  # 0.25 s, 0.5 s, 0.75 s between attempts

MACHINE_ID_PATH = Path("/etc/machine-id")
_UUID_NAMESPACE = uuid.UUID("5c1a7f0e-6b0d-4f4f-9a53-2d1b1f3c9e11")  # fixed, Hydra-specific


def device_uuid(machine_id_path: Path = MACHINE_ID_PATH) -> str | None:
    """A UUID that is unique to this device and identical across restarts.

    gmediarender advertises one built-in static id unless told otherwise, so two Hydra
    units (or Hydra and any other gmediarender) on one LAN look like the same renderer
    to control points. It is derived from the machine id, not the friendly name, so
    renaming the device does not change its identity. Returns None when no stable
    identifier exists (the renderer then keeps gmediarender's built-in id).
    """
    seed = ""
    try:
        seed = machine_id_path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    if not seed:
        node = uuid.getnode()
        if node & (1 << 40):  # multicast bit set: Python made up a random id
            return None
        seed = f"{node:012x}"
    return str(uuid.uuid5(_UUID_NAMESPACE, seed))

# gmediarender (started with --logfile=stdout) logs every UPnP state change as
#   INFO  [2026-12-11 16:08:51.123456 | transport] TransportState: PLAYING
# TransportState is one of STOPPED, PLAYING, TRANSITIONING, PAUSED_PLAYBACK.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_INFO_LINE_RE = re.compile(r"^INFO\s+\[")
# gmediarender also dumps its UPnP LastChange event as XML, one tag per line.
_XML_LINE_RE = re.compile(r"^</?[A-Za-z][^>]*>.*$")
_TRANSPORT_STATE_RE = re.compile(r"\|\s*transport\]\s*TransportState:\s*([A-Z_]+)")
_TRACK_META_RE = re.compile(r"\|\s*transport\]\s*CurrentTrackMetaData:\s*(.*)")
_SET_URI_RE = re.compile(r"\|\s*gstreamer\]\s*Set uri to '([^']*)'")
_TITLE_RE = re.compile(r"<dc:title>(.*?)</dc:title>", re.DOTALL)
_ARTIST_RE = re.compile(r"<upnp:artist[^>]*>(.*?)</upnp:artist>", re.DOTALL)
_CREATOR_RE = re.compile(r"<dc:creator>(.*?)</dc:creator>", re.DOTALL)

# File extension of the stream URL -> label for the "Incoming Stream" display.
# gmediarender does not log the decoded sample rate or bit depth, so only the
# container/codec can be reported for DLNA.
_FORMAT_BY_EXT = {
    "flac": "FLAC",
    "wav": "WAV (PCM)",
    "rf64": "WAV (PCM)",
    "raw": "LPCM",
    "l16": "LPCM",
    "mp3": "MP3",
    "aac": "AAC",
    "m4a": "AAC",
    "ogg": "Ogg Vorbis",
    "opus": "Opus",
}


def format_from_uri(uri: str) -> str:
    """Best-effort codec label from a DLNA stream URL (e.g. .../swyh.flac -> FLAC)."""
    if not uri:
        return ""
    path = unquote(urlparse(uri).path)
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    return _FORMAT_BY_EXT.get(ext, "DLNA stream")


def parse_track_metadata(didl: str) -> tuple[str, str]:
    """Extract (title, artist) from a DIDL-Lite fragment; empty strings if absent."""
    text = html.unescape(didl) if "&lt;" in didl else didl
    title = _TITLE_RE.search(text)
    artist = _ARTIST_RE.search(text) or _CREATOR_RE.search(text)
    return (
        html.unescape(title.group(1)).strip() if title else "",
        html.unescape(artist.group(1)).strip() if artist else "",
    )


class DLNARenderer(RendererAdapter):
    meta = RendererMetadata(
        id="dlna",
        display_name="DLNA / UPnP",
        binary_name="gmediarender",
        github_repo="hzeller/gmrender-resurrect",
        update_script="scripts/modules/update_dlna.sh",
        quality_note="Open standard supporting bit-perfect Hi-Res PCM/FLAC up to DAC limits.",
    )

    def __init__(self) -> None:
        super().__init__()
        self._help_cache: tuple[float, str] | None = None
        # Playback tracking: gmediarender cannot run a hook script, so Hydra reads
        # its transport-state log lines instead and reports them to the orchestrator.
        self._transport_state = "STOPPED"
        self._reported: str | None = None  # last event sent: play | pause | stop
        self._track_uri = ""
        self._title = ""
        self._artist = ""
        self._events: queue.Queue[dict] = queue.Queue()
        self._sender: threading.Thread | None = None
        self._sender_lock = threading.Lock()

    def is_enabled(self, cfg: HydraConfig) -> bool:
        return cfg.renderers.dlna.enabled

    def _help_text(self) -> str:
        """gmediarender's --help-all output (cached 60s); empty if it is not installed."""
        now = time.monotonic()
        if self._help_cache and now - self._help_cache[0] < 60.0:
            return self._help_cache[1]
        text = ""
        if shutil.which(self.meta.binary_name):
            try:
                res = subprocess.run(
                    [self.meta.binary_name, "--help-all"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                text = (res.stdout or "") + (res.stderr or "")
            except (OSError, subprocess.SubprocessError) as exc:
                logger.info("gmediarender option check failed (%s); using defaults.", exc)
        self._help_cache = (now, text)
        return text

    def _supports_option(self, option: str) -> bool:
        """Return True if the installed gmediarender lists ``option`` (e.g. ``--uuid``)."""
        return option in self._help_text()

    def _supports_audiopipe(self) -> bool:
        """Return True if the installed gmediarender has --gstout-audiopipe."""
        return self._supports_option("gstout-audiopipe")

    def build_command(self, cfg: HydraConfig, alsa_device: str) -> list[str]:
        dc = cfg.renderers.dlna
        is_hdmi = "hdmi" in cfg.audio.device_name.lower()
        target_device = format_named_alsa_device(alsa_device, is_hdmi=is_hdmi)
        cmd = ["gmediarender", "--friendly-name", dc.device_name]
        uid = device_uuid()
        if uid and self._supports_option("--uuid"):
            cmd += ["--uuid", uid]
            logger.info("[dlna] advertising as '%s' with device uuid %s", dc.device_name, uid)
        else:
            logger.info(
                "[dlna] advertising as '%s' with gmediarender's built-in uuid "
                "(%s)",
                dc.device_name,
                "no stable device id" if not uid else "--uuid not supported by this build",
            )
        if self._supports_audiopipe():
            cmd += ["--gstout-audiopipe", AUDIO_PIPE_TEMPLATE.format(device=target_device)]
        else:
            cmd += [
                "--gstout-audiosink",
                "alsasink",
                "--gstout-audiodevice",
                target_device,
            ]
        # 0 dB = unity: gmrender only applies a negative initial dB, so playbin's
        # software volume stays at 1.0 (passthrough) unless a DLNA app moves it.
        cmd += ["--gstout-initial-volume-db", "0"]
        # Log to stdout so Hydra can see play/pause/stop (see _update_connection_state).
        cmd += ["--logfile=stdout"]
        return cmd

    # ------------------------------------------------------------------
    # Playback detection
    # ------------------------------------------------------------------

    def _is_output_failure(self, line: str) -> bool:
        return "device has been disconnected" in line.lower()

    def _should_log_line(self, line: str) -> bool:
        # --logfile=stdout makes gmediarender print every UPnP variable change at
        # INFO level; keep those out of the Hydra log. Errors and banners still show.
        clean = _ANSI_RE.sub("", line).strip()
        return not (_INFO_LINE_RE.match(clean) or _XML_LINE_RE.match(clean))

    def _update_connection_state(self, line: str) -> None:
        clean = _ANSI_RE.sub("", line)

        match = _TRANSPORT_STATE_RE.search(clean)
        if match:
            self._on_transport_state(match.group(1))
            return
        match = _SET_URI_RE.search(clean)
        if match:
            self._track_uri = match.group(1)
            return
        match = _TRACK_META_RE.search(clean)
        if match:
            title, artist = parse_track_metadata(match.group(1))
            if title or artist:
                self._title, self._artist = title, artist
                if self._reported == "play":
                    self._post({"event": "metadata", "title": title, "artist": artist})
            return
        if _INFO_LINE_RE.match(clean) or clean.lstrip().startswith("<"):
            # Other variable-change noise or wrapped DIDL XML: not a status signal,
            # and a track title must not trip the base class's "fatal"/"ERROR" checks.
            return
        super()._update_connection_state(clean)

    def _on_transport_state(self, state: str) -> None:
        if state == self._transport_state:
            return
        self._transport_state = state
        logger.info("[dlna] transport state: %s", state)
        if state == "PLAYING":
            self.connection_status = "connected"
            self.connection_detail = "Streaming"
            self._report_play()
        elif state == "PAUSED_PLAYBACK":
            self._report("pause")
        elif state == "STOPPED":
            if self.connection_status in ("connected", "error"):
                self.connection_status = "advertising"
                self.connection_detail = "Discoverable on LAN"
            self._report("stop")
        # TRANSITIONING is the brief buffering phase between Play and PLAYING.

    def _report_play(self) -> None:
        if self._reported == "play":
            return
        self._reported = "play"
        self._post(
            {
                "event": "play",
                "incoming_format": format_from_uri(self._track_uri),
                "title": self._title,
                "artist": self._artist,
            }
        )

    def _report(self, event: str) -> None:
        # Only report stop/pause when a play was reported, and never twice in a row.
        if self._reported is None or self._reported == event:
            return
        self._reported = event
        self._post({"event": event})

    def _post(self, payload: dict) -> None:
        """Queue an event for the orchestrator (one sender thread keeps them ordered)."""
        self._events.put({"source": "dlna", **payload})
        with self._sender_lock:
            if self._sender is None or not self._sender.is_alive():
                self._sender = threading.Thread(target=self._send_loop, daemon=True)
                self._sender.start()

    def _send_loop(self) -> None:
        while True:
            try:
                payload = self._events.get(timeout=30)
            except queue.Empty:
                return
            self._post_event(payload)

    def _post_event(self, payload: dict) -> bool:
        """POST one event to the orchestrator, retrying transient failures.

        Retries only connection errors and 5xx answers; a 4xx means the orchestrator
        understood and refused, which a repeat will not change.
        """
        data = json.dumps(payload).encode("utf-8")
        for attempt in range(1, EVENT_POST_ATTEMPTS + 1):
            try:
                req = urllib.request.Request(
                    EVENT_URL,
                    data=data,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5):
                    pass
                return True
            except urllib.error.HTTPError as exc:
                if exc.code < 500:
                    logger.warning("[dlna] event %s refused (HTTP %s)", payload.get("event"), exc.code)
                    return False
                err: Exception = exc
            except Exception as exc:  # connection refused, timeout, ...
                err = exc
            if attempt < EVENT_POST_ATTEMPTS:
                time.sleep(EVENT_POST_BACKOFF_S * attempt)
            else:
                logger.warning(
                    "[dlna] could not deliver %s event after %d attempts: %s",
                    payload.get("event"),
                    EVENT_POST_ATTEMPTS,
                    err,
                )
        return False

    def stop(self) -> None:
        # If gmediarender goes away mid-stream (restart, crash, config change),
        # release the orchestrator's stream lock so the display does not stay stuck.
        was_active = self._reported in ("play", "pause")
        super().stop()
        self._transport_state = "STOPPED"
        self._track_uri = ""
        self._title = self._artist = ""
        if was_active:
            self._reported = "stop"
            self._post({"event": "stop"})
        else:
            self._reported = None
