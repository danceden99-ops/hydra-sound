"""Slimproto (Squeezebox / Lyrion Music Server) adapter powered by squeezelite.

squeezelite is the reference Slimproto player. Hydra Sound runs it as a headless
player that Lyrion Music Server, Music Assistant, swyh-rs, ... can pick and play to.
It decodes locally (FLAC/PCM/DSD/...) and writes straight to the ALSA device, so
Hi-Res streams arrive bit-perfect.

squeezelite has no hook-script interface for playback state, so Hydra follows its
own protocol log: `-d slimproto=debug` prints every server command (`strm`) and every
status packet it sends back (`STAT: STMx`). Those lines drive the same play/pause/stop
events that the other renderers report to the orchestrator.
"""

from __future__ import annotations

import hashlib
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
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from app.audio.alsa import format_named_alsa_device
from app.config import HydraConfig
from app.renderers.base import RendererAdapter, RendererMetadata

logger = logging.getLogger(__name__)

EVENT_URL = "http://127.0.0.1:8000/api/internal/event"
EVENT_POST_ATTEMPTS = 4
EVENT_POST_BACKOFF_S = 0.25

MACHINE_ID_PATH = Path("/etc/machine-id")

# A server starting a new track sends flush/stop immediately followed by a start
# command. Only a stop that is still unanswered after this long is a real stop.
STOP_DEBOUNCE_S = 0.75

# Server volume at or above this fraction of unity is treated as "full volume".
UNITY_GAIN = 65536
FULL_VOLUME_FRACTION = 0.99

# Slimproto codec letters (codec_open / `strm s ... codec: x`) -> display label.
CODEC_LABELS = {
    "f": "FLAC",
    "p": "PCM (WAV/AIFF)",
    "m": "MP3",
    "o": "Ogg Vorbis",
    "u": "Opus",
    "a": "AAC",
    "l": "ALAC",
    "w": "WMA",
    "d": "DSD",
}

# squeezelite log lines: "[15:06:47.211919] slimproto:903 connecting to 127.0.0.1:3483"
_LOG_LINE_RE = re.compile(r"^\[\d{2}:\d{2}:\d{2}\.\d+\]\s+(\w+):\d+\s+(.*)$")
_VERSION_RE = re.compile(r"Squeezelite\s+(\d+\.\d+\.\d+-\d+)", re.IGNORECASE)
_BUILD_RE = re.compile(r"Build options:\s*(.*)", re.IGNORECASE)

_CONNECTING_RE = re.compile(r"connecting to (\S+)$")
_STRM_RE = re.compile(r"strm command (\w)$")
_STAT_RE = re.compile(r"STAT: (STM\w)$")
_CODEC_RE = re.compile(r"codec open: '(\w)'")
_RATE_RE = re.compile(r"track start sample rate: (\d+)")
_ALSA_OPEN_RE = re.compile(r"opened device (\S+) using format: (\w+) sample rate: (\d+)")
_GET_RE = re.compile(r"header: (?:GET|POST) (\S+)")
_HOST_RE = re.compile(r"^Host:\s*(\S+)", re.IGNORECASE)
# Pure keepalive traffic: the server polls status every ~10 s ("strm t") and squeezelite
# answers every second (STMt). The strm/audg opcode headers repeat the detail line after them.
_KEEPALIVE = {
    ("sendSTAT", "STAT: STMt"),
    ("process_strm", "strm command t"),
    ("process", "strm"),
    ("process", "audg"),
    ("discover_server", "sending discovery"),  # repeats every 5 s while no server is found
}
_AUDG_RE = re.compile(r"audg gainL: (\d+) gainR: (\d+)")
_PLAYER_NAME_RE = re.compile(r"set playername: (.*)$")
_MAC_RE = re.compile(r"mac: ([0-9a-fA-F:]{17})")

# Lines worth keeping in the Hydra log at normal verbosity. Everything else squeezelite
# prints (init chatter, every strm/STAT packet, HTTP headers) only appears with the
# "raw squeezelite log" option on.
_KEEP_FUNCS = {
    "slimproto",
    "slimproto_run",
    "slimproto_stop",
    "sendHELO",
    "sendSETDName",
    "codec_open",
    "alsa_open",
    "output_thread",
    "_output_frames",
    "stream_sock",
    "connect_socket",
}
_ERROR_HINTS = ("error", "fail", "unable", "cannot", "can't", "underrun", "xrun", "overrun")


def device_mac(machine_id_path: Path | None = None) -> str | None:
    """A stable, locally-administered MAC identifying this player to the server.

    Lyrion keys a player's name, volume and sync settings by MAC. squeezelite normally
    uses the first network interface's MAC, which changes when Ethernet and Wi-Fi swap
    or a dongle is plugged in. Derived from the machine id, it survives all of that and
    is unique per unit. Returns None when no machine id is available (squeezelite then
    picks its own).
    """
    try:
        seed = (machine_id_path or MACHINE_ID_PATH).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not seed:
        return None
    digest = hashlib.sha256(b"hydrasound-slimproto:" + seed.encode()).digest()
    octets = [0x02, *digest[:5]]  # 0x02 = locally administered, unicast
    return ":".join(f"{o:02x}" for o in octets)


def parse_version(text: str) -> str | None:
    """'Squeezelite 2.0.0-1613, Copyright ...' -> '2.0.0-1613'."""
    match = _VERSION_RE.search(text or "")
    return match.group(1) if match else None


def parse_build_options(text: str) -> list[str]:
    """Build options from `squeezelite -?` ('LINUX ALSA ... DSD SSL' -> list)."""
    match = _BUILD_RE.search(text or "")
    return match.group(1).split() if match else []


def build_number(version: str | None) -> int | None:
    """Upstream build counter: '2.0.0-1613' -> 1613 (the git commit count)."""
    if not version or "-" not in version:
        return None
    tail = version.rsplit("-", 1)[1]
    return int(tail) if tail.isdigit() else None


UPSTREAM_HEADER_URL = "https://raw.githubusercontent.com/ralph-irving/squeezelite/master/squeezelite.h"
_HEADER_DEFINE_RE = re.compile(r'^#define (MAJOR|MINOR|MICRO)_VERSION "([^"]*)"', re.MULTILINE)


def parse_upstream_header(header: str) -> str | None:
    """Version of upstream master from squeezelite.h: MAJOR "2.0", MINOR "0", MICRO "1613"
    -> '2.0.0-1613' (the same string `squeezelite -t` prints)."""
    parts = dict(_HEADER_DEFINE_RE.findall(header or ""))
    if not all(parts.get(k) for k in ("MAJOR", "MINOR", "MICRO")):
        return None
    return f"{parts['MAJOR']}.{parts['MINOR']}-{parts['MICRO']}"


def gain_percent(gain: int) -> int:
    """Slimproto gain (16.16 fixed point, 65536 = unity) as a rounded percentage."""
    return round(gain * 100 / UNITY_GAIN)


class _EventSender:
    """Posts renderer events to the orchestrator in order, retrying transient failures."""

    def __init__(self, source: str) -> None:
        self._source = source
        self._events: queue.Queue[dict] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def post(self, payload: dict) -> None:
        self._events.put({"source": self._source, **payload})
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, daemon=True)
                self._thread.start()

    def _loop(self) -> None:
        while True:
            try:
                payload = self._events.get(timeout=30)
            except queue.Empty:
                return
            self.deliver(payload)

    def deliver(self, payload: dict) -> bool:
        """POST one event; retry connection errors and 5xx, never a 4xx."""
        data = json.dumps(payload).encode("utf-8")
        err: Exception | None = None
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
                    logger.warning(
                        "[%s] event %s refused (HTTP %s)", self._source, payload.get("event"), exc.code
                    )
                    return False
                err = exc
            except Exception as exc:  # connection refused, timeout, ...
                err = exc
            if attempt < EVENT_POST_ATTEMPTS:
                time.sleep(EVENT_POST_BACKOFF_S * attempt)
        logger.warning(
            "[%s] could not deliver %s event after %d attempts: %s",
            self._source,
            payload.get("event"),
            EVENT_POST_ATTEMPTS,
            err,
        )
        return False


class SlimprotoRenderer(RendererAdapter):
    meta = RendererMetadata(
        id="slimproto",
        display_name="Slimproto (Lyrion / Squeezebox)",
        binary_name="squeezelite",
        github_repo="ralph-irving/squeezelite",
        update_script="scripts/modules/update_squeezelite.sh",
        quality_note=(
            "Bit-perfect FLAC/PCM up to 32-bit/768 kHz, plus DSD over PCM (DoP). "
            "Needs a Slimproto server: Lyrion Music Server, Music Assistant or swyh-rs."
        ),
    )

    def __init__(self) -> None:
        super().__init__()
        self._events = _EventSender("slimproto")
        self._info_cache: tuple[float, str, list[str]] | None = None
        self._reset_session()
        self._server = ""
        self._server_up = False
        self._connect_failures = 0
        self._stop_timer: threading.Timer | None = None
        self._timer_lock = threading.Lock()
        self._last_gain: int | None = None
        self._raw = False

    # ------------------------------------------------------------------
    # Configuration / command line
    # ------------------------------------------------------------------

    def is_enabled(self, cfg: HydraConfig) -> bool:
        return cfg.renderers.slimproto.enabled

    def _probe(self) -> tuple[str, list[str]]:
        """(version, build options) of the installed squeezelite, cached for a minute."""
        now = time.monotonic()
        if self._info_cache and now - self._info_cache[0] < 60.0:
            return self._info_cache[1], self._info_cache[2]
        version, options = "", []
        if shutil.which(self.meta.binary_name):
            for flag in ("-t", "-?"):
                try:
                    res = subprocess.run(
                        [self.meta.binary_name, flag],
                        capture_output=True,
                        text=True,
                        timeout=3,
                        check=False,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    logger.info("squeezelite %s check failed (%s)", flag, exc)
                    continue
                text = (res.stdout or "") + (res.stderr or "")
                version = version or (parse_version(text) or "")
                options = options or parse_build_options(text)
        self._info_cache = (now, version, options)
        return version, options

    def get_installed_version(self) -> str | None:
        version, _ = self._probe()
        return version or None

    async def check_upstream(self, installed: str | None) -> tuple[str, bool] | None:
        """squeezelite publishes no releases: compare build numbers with upstream master."""
        latest: str | None = None
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(UPSTREAM_HEADER_URL)
                if resp.status_code == 200:
                    latest = parse_upstream_header(resp.text)
        except Exception as exc:
            logger.debug("squeezelite upstream check failed: %s", exc)
        if not latest:
            return "Unknown", False
        have, want = build_number(installed), build_number(latest)
        if want is None:
            return latest, False
        return latest, have is None or want > have

    def get_build_options(self) -> list[str]:
        return self._probe()[1]

    def build_command(self, cfg: HydraConfig, alsa_device: str) -> list[str]:
        sc = cfg.renderers.slimproto
        is_hdmi = "hdmi" in cfg.audio.device_name.lower()
        target_device = format_named_alsa_device(alsa_device, is_hdmi=is_hdmi)
        cmd = ["squeezelite", "-n", sc.device_name, "-o", target_device]
        mac = device_mac()
        if mac:
            cmd += ["-m", mac]
        if sc.server:
            cmd += ["-s", sc.server]
        # Release the DAC when nothing has played for a while, so other renderers and
        # the Hydra API can open it. (squeezelite otherwise holds it while "on".)
        cmd += ["-C", str(sc.idle_close_seconds)]
        if sc.dsd == "dop":
            cmd += ["-D"]
        # Hydra reads playback state from the protocol log; raw mode logs everything.
        if sc.debug_log:
            cmd += ["-d", "all=debug"]
        else:
            cmd += ["-d", "slimproto=debug", "-d", "output=info", "-d", "stream=info", "-d", "decode=info"]
        return cmd

    def start(self, cfg: HydraConfig, alsa_device: str) -> bool:
        sc = cfg.renderers.slimproto
        self._raw = bool(sc.debug_log)
        if sc.enabled:
            version, options = self._probe()
            if version:
                logger.info(
                    "[slimproto] squeezelite %s (%s)", version, " ".join(options) or "no build info"
                )
                if sc.dsd == "dop" and options and "DSD" not in options:
                    logger.warning(
                        "[slimproto] DSD over PCM requested but this squeezelite build has no DSD "
                        "support; update the Slimproto module."
                    )
            logger.info(
                "[slimproto] player '%s' mac=%s server=%s dsd=%s idle_close=%ss raw_log=%s",
                sc.device_name,
                device_mac() or "(squeezelite default)",
                sc.server or "auto-discover",
                sc.dsd,
                sc.idle_close_seconds,
                "on" if sc.debug_log else "off",
            )
        self._server = sc.server
        self._server_up = False
        self._connect_failures = 0
        self._last_gain = None
        started = super().start(cfg, alsa_device)
        if started:
            self.connection_detail = "Waiting for a Slimproto server"
        return started

    # ------------------------------------------------------------------
    # Session state (reset per squeezelite process)
    # ------------------------------------------------------------------

    def _reset_session(self) -> None:
        self._state = "idle"  # idle | playing | paused
        self._reported_play = False
        self._codec = ""
        self._rate: int | None = None
        self._reported_rate: int | None = None
        self._reported_codec = ""
        self._path = ""
        self._host = ""

    # ------------------------------------------------------------------
    # Log parsing
    # ------------------------------------------------------------------

    def _update_connection_state(self, line: str) -> None:
        match = _LOG_LINE_RE.match(line)
        if not match:
            host = _HOST_RE.match(line)
            if host and self._path:
                self._host = host.group(1)
                logger.info("[slimproto] stream source: http://%s%s", self._host, self._path)
                self._path = ""
            return
        func, msg = match.groups()

        if func == "slimproto":
            self._on_server_line(msg)
        elif func == "process_strm":
            self._on_strm(msg)
        elif func == "sendSTAT":
            stat = _STAT_RE.search(msg)
            if stat:
                self._on_stat(stat.group(1))
        elif func == "codec_open":
            codec = _CODEC_RE.search(msg)
            if codec:
                self._codec = codec.group(1)
        elif func == "_output_frames":
            rate = _RATE_RE.search(msg)
            if rate:
                self._on_track_rate(int(rate.group(1)))
        elif func == "stream_sock":
            get = _GET_RE.search(msg)
            if get:
                # The query string can carry player ids or tokens: keep the path only.
                self._path = urlsplit(get.group(1)).path
        elif func == "process_audg":
            self._on_gain(msg)
        elif func in ("slimproto_run", "output_thread") and "output timeout" in msg:
            logger.info("[slimproto] idle: output device released")
        elif func == "sendHELO":
            mac = _MAC_RE.search(msg)
            if mac and not self._raw:
                logger.info("[slimproto] announced to the server as %s", mac.group(1))

    def _on_server_line(self, msg: str) -> None:
        connecting = _CONNECTING_RE.search(msg)
        if connecting:
            self._server = connecting.group(1)
            return
        if msg == "connected":
            self._connect_failures = 0
            self._server_up = True
            self.connection_status = "connected"
            self.connection_detail = f"Connected to {self._server or 'server'}"
            logger.info("[slimproto] connected to server %s", self._server)
        elif msg.startswith("unable to connect"):
            self._connect_failures += 1
            self._server_up = False
            if self.connection_status != "error":
                self.connection_status = "advertising"
                self.connection_detail = "Waiting for a Slimproto server"
        elif msg.startswith("slimproto stop"):
            self._server_up = False

    def _on_strm(self, msg: str) -> None:
        cmd = _STRM_RE.search(msg)
        if not cmd:
            return
        c = cmd.group(1)
        if c == "s":
            self._cancel_stop()
            self._set_playing()
        elif c in ("q", "f"):
            self._schedule_stop()
        elif c == "p":
            self._set_paused()
        elif c == "u":
            self._cancel_stop()
            if self._state == "paused":
                self._set_playing()

    def _on_stat(self, stat: str) -> None:
        if stat == "STMs":
            self._cancel_stop()
            self._set_playing()
        elif stat == "STMp":
            self._set_paused()
        elif stat == "STMr":
            self._cancel_stop()
            self._set_playing()
        elif stat == "STMu":
            self._schedule_stop()

    def _on_track_rate(self, rate: int) -> None:
        self._rate = rate
        logger.info(
            "[slimproto] track start: %s %s Hz", CODEC_LABELS.get(self._codec, self._codec or "?"), rate
        )
        # A track that starts while already playing (gapless) may change format/rate.
        if self._reported_play:
            self._report_format_change()

    def _on_gain(self, msg: str) -> None:
        match = _AUDG_RE.search(msg)
        if not match:
            return
        gain = max(int(match.group(1)), int(match.group(2)))
        if gain == self._last_gain:
            return
        self._last_gain = gain
        pct = gain_percent(gain)
        if gain >= UNITY_GAIN * FULL_VOLUME_FRACTION:
            logger.info("[slimproto] server volume is %d%% (unity)", pct)
        else:
            logger.warning(
                "[slimproto] the server set player volume to %d%%; squeezelite attenuates in "
                "software, which stacks with Hydra's volume. For bit-perfect output set the "
                "player to fixed 100%% volume in the server.",
                pct,
            )

    # ------------------------------------------------------------------
    # State transitions
    # ------------------------------------------------------------------

    def _format_label(self) -> str:
        label = CODEC_LABELS.get(self._codec, "")
        if (
            self._codec == "d"
            and self._last_cfg is not None
            and self._last_cfg.renderers.slimproto.dsd == "dop"
        ):
            label = "DSD (DoP)"
        return label

    def _set_playing(self) -> None:
        was = self._state
        self._state = "playing"
        self.connection_status = "connected"
        self.connection_detail = "Streaming"
        if was == "playing" and self._reported_play:
            return
        logger.info("[slimproto] state: playing (was %s)", was)
        self._reported_play = True
        self._reported_rate = self._rate
        self._reported_codec = self._codec
        payload: dict = {"event": "play", "incoming_format": self._format_label()}
        if self._rate:
            payload["incoming_rate"] = self._rate
        self._events.post(payload)

    def _report_format_change(self) -> None:
        if self._rate == self._reported_rate and self._codec == self._reported_codec:
            return
        if self._reported_rate is not None:  # first rate of a stream is already in "track start"
            logger.info(
                "[slimproto] stream format changed: %s %s Hz", self._format_label() or "?", self._rate
            )
        self._reported_rate, self._reported_codec = self._rate, self._codec
        payload: dict = {"event": "metadata", "incoming_format": self._format_label()}
        if self._rate:
            payload["incoming_rate"] = self._rate
        self._events.post(payload)

    def _set_paused(self) -> None:
        self._cancel_stop()
        if self._state != "playing":
            return
        logger.info("[slimproto] state: paused")
        self._state = "paused"
        self.connection_detail = "Paused"
        self._events.post({"event": "pause"})

    def _schedule_stop(self) -> None:
        with self._timer_lock:
            if self._stop_timer is not None:
                self._stop_timer.cancel()
            self._stop_timer = threading.Timer(STOP_DEBOUNCE_S, self._confirm_stop)
            self._stop_timer.daemon = True
            self._stop_timer.start()

    def _cancel_stop(self) -> None:
        with self._timer_lock:
            if self._stop_timer is not None:
                self._stop_timer.cancel()
                self._stop_timer = None

    def _confirm_stop(self) -> None:
        with self._timer_lock:
            self._stop_timer = None
        if not self._reported_play:
            self._state = "idle"
            return
        logger.info("[slimproto] state: stopped (was %s)", self._state)
        self._state = "idle"
        self._reported_play = False
        self._rate = None
        self._reported_rate = None
        self._codec = self._reported_codec = ""
        if self._server_up:
            self.connection_status = "connected"
            self.connection_detail = f"Connected to {self._server or 'server'}"
        self._events.post({"event": "stop"})

    # ------------------------------------------------------------------
    # Log filtering
    # ------------------------------------------------------------------

    def _should_log_line(self, line: str) -> bool:
        match = _LOG_LINE_RE.match(line)
        if self._raw:
            # "Log everything" still skips the keepalive heartbeat (~95 % of the volume).
            return not (match and (match.group(1), match.group(2)) in _KEEPALIVE)
        if not match:
            low = line.lower()
            return any(h in low for h in _ERROR_HINTS)  # keep wrapped error text
        func, msg = match.groups()
        low = msg.lower()
        if func == "slimproto" and msg.startswith("unable to connect"):
            # squeezelite retries every few seconds: say it once per outage.
            return self._connect_failures == 1
        if func in ("stream_sock", "connect_socket", "sendHELO", "process_strm", "process_audg"):
            # Covered by Hydra's own concise [slimproto] lines (or only useful raw).
            return any(h in low for h in _ERROR_HINTS)
        if func == "_output_frames":
            return False  # reported as "track start" by Hydra
        if func == "codec_open":
            return False
        if func in _KEEP_FUNCS:
            return func != "output_thread" or "open output device" in low or "disabling" in low or any(
                h in low for h in _ERROR_HINTS
            )
        return any(h in low for h in _ERROR_HINTS)

    def _is_output_failure(self, line: str) -> bool:
        low = line.lower()
        return "unable to open" in low and "output" in low

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def stop(self) -> None:
        # If squeezelite goes away mid-stream (restart, update, crash), release the
        # orchestrator's stream lock so the display does not stay stuck on Slimproto.
        self._cancel_stop()
        was_active = self._reported_play
        super().stop()
        self._reset_session()
        self._server_up = False
        if was_active:
            logger.info("[slimproto] stopped while playing; releasing the stream lock")
            self._events.post({"event": "stop"})
