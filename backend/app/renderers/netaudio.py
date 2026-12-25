"""Shared machinery for network PCM receivers (VBAN, AES67).

A receiver turns a stream of network packets into audio on the same ALSA target every
other renderer uses, so resampling, software/hardware volume (max-volume limit), Room EQ
and USB speaker protection apply exactly as for Spotify etc.

Audio path: UDP -> protocol parser -> jitter buffer -> ``aplay`` (raw PCM on stdin). The
player is opened only while a stream is active and closed after ``IDLE_TIMEOUT_S`` of
silence on the wire, which frees the DAC for the other renderers. Stream start/stop is
reported to the orchestrator over loopback HTTP, which enforces the stream lock.

Protocol specifics (packet parsing, loss detection, stream selection) live in the
subclasses; see ``app/renderers/vban.py`` and ``app/renderers/aes67.py``.

Sender and DAC clocks differ by tens of ppm, so the jitter buffer slowly fills or drains.
``ratematch.RateMatcher`` handles that: audio is passed bit-exact while the buffer level is
steady, and only while the level has drifted is it played up to 1000 ppm faster/slower. The
overflow-drop and silence-fill below stay as the last resort (bursts, lost packets, stalls).
Not used for PTP-locked AES67 playout (the clocks are already shared) or with ``rate_match`` off.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import urllib.request

from app.audio.alsa import format_named_alsa_device, plug_wrap_device
from app.audio.camilladsp import reap_orphan_camilladsp
from app.audio.signal_monitor import SignalMonitor
from app.config import HydraConfig
from app.renderers.base import RendererAdapter
from app.renderers.ratematch import RateMatcher
from app.system.diagnostics import XRUNS, is_xrun_line
from app.system.rollup import EventRollup

logger = logging.getLogger(__name__)

EVENT_URL = "http://127.0.0.1:8000/api/internal/event"
LOCK_URL = "http://127.0.0.1:8000/api/internal/stream-lock"

IDLE_TIMEOUT_S = 3.0  # no valid packets for this long -> stream ended
RETRY_INTERVAL_S = 1.0  # how often a blocked stream re-checks the stream lock
REAP_INTERVAL_S = 30.0  # at most one orphan-CamillaDSP scan per this many seconds
FAIL_COOLDOWN_S = 5.0  # pause after the player fails to start
MAX_LOSS_FILL_PACKETS = 64  # lost packets replaced by silence (keeps timing)
SAME_COUNTER_LIMIT = 3  # identical counters in a row => sender does not count frames
WRITE_BLOCK_S = 0.02  # audio handed to aplay per write
SILENCE_CHUNK_S = 0.01  # silence written when the jitter buffer runs dry
RECV_BYTES = 65535  # largest UDP datagram we will read

_SAMPLE_BYTES = {"S8": 1, "S16_LE": 2, "S24_3LE": 3, "S32_LE": 4}

# F_SETPIPE_SZ (Linux): keep the pipe to aplay tiny so latency stays in our jitter buffer.
_F_SETPIPE_SZ = 1031


class PlayerSession:
    """One ``aplay`` process fed from a bounded jitter buffer by a writer thread."""

    def __init__(
        self,
        cmd: list[str],
        fmt: tuple[int, int, str],
        latency_ms: int,
        tag: str,
        rate_match: bool = False,
        rate_match_eps_max: float = 1e-3,
        rate_match_linear: bool = False,
    ) -> None:
        self.fmt = fmt
        rate, channels, alsa_fmt = fmt
        # Clock-drift compensation (see ratematch.py): off for formats it cannot handle.
        self._matcher = (
            RateMatcher(
                rate,
                channels,
                alsa_fmt,
                latency_ms,
                tag=tag,
                eps_max=rate_match_eps_max,
                linear=rate_match_linear,
            )
            if rate_match and RateMatcher.supports(alsa_fmt)
            else None
        )
        self.rate = rate
        self.sample_bytes = _SAMPLE_BYTES[alsa_fmt]
        self.frame_bytes = channels * self.sample_bytes
        # Packets that keep arriving with nothing in them: the sender is transmitting zeros.
        self.signal = SignalMonitor(
            f"[{tag}] received audio",
            warn_after_s=30.0,
            hint=(
                "The packets arrive but carry no audio. Check that the sender is fed: on a "
                "DBA master, look for its 'AES67 TX (DBA link)' log lines."
            ),
        )
        self.target_frames = max(1, rate * latency_ms // 1000)
        self.max_frames = self.target_frames * 2
        # Hand aplay whole blocks (~20 ms): tiny writes need many Python thread wakeups
        # per ALSA period, which a busy interpreter cannot deliver on time (XRUN storm).
        self.write_bytes = max(1, int(rate * WRITE_BLOCK_S)) * self.frame_bytes
        self.tag = tag
        self.dropped_frames = 0
        self.starved = 0  # starvation episodes (buffer ran dry), not silence ticks
        self._starving = False
        self._starve_started = 0.0
        self.failed = False
        self.events = EventRollup()  # dropouts, logged by the receive thread
        self.frames_handed = 0  # frames passed to the player (incl. silence), for timing logs
        self.end_ts: int | None = None  # RTP timestamp following the last queued frame
        self._chunks: list[bytes] = []
        self._buffered = 0  # frames
        self._cond = threading.Condition()
        self._closed = False
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        # Elevate aplay above uvicorn (FIFO/50 when PTP RT tuning is active) so HTTP/GC
        # bursts cannot preempt the ALSA writer and cause ring-buffer underruns.
        try:
            if hasattr(os, "sched_setscheduler") and hasattr(os, "SCHED_FIFO"):
                os.sched_setscheduler(self._proc.pid, os.SCHED_FIFO, os.sched_param(60))
        except (OSError, PermissionError, AttributeError):
            pass
        try:
            import fcntl

            # ~2 write blocks: keeps latency in our jitter buffer, not in the pipe.
            pipe_bytes = 4096
            while pipe_bytes < 2 * self.write_bytes and pipe_bytes < 65536:
                pipe_bytes *= 2
            fcntl.fcntl(self._proc.stdin.fileno(), _F_SETPIPE_SZ, pipe_bytes)
        except Exception:
            pass  # not Linux / not permitted: only costs a little extra latency
        # Python's default 5 ms thread switch interval delays the writer under load.
        if sys.getswitchinterval() > 0.001:
            sys.setswitchinterval(0.001)
        self._writer = threading.Thread(target=self._write_loop, daemon=True)
        self._writer.start()
        threading.Thread(target=self._drain_stderr, daemon=True).start()

    # -- producer side ---------------------------------------------------

    def timing_snapshot(self) -> tuple[int | None, int, int, bool]:
        """(RTP timestamp of the next frame to hand over, frames handed, frames queued, starving)."""
        with self._cond:
            next_ts = None if self.end_ts is None else (self.end_ts - self._buffered) & 0xFFFFFFFF
            return next_ts, self.frames_handed, self._buffered, self._starving

    def feed(self, data: bytes, measure: bool = True, end_ts: int | None = None) -> None:
        if measure:
            self.signal.feed(data, self.sample_bytes)
        frames = len(data) // self.frame_bytes
        with self._cond:
            self._chunks.append(data)
            self._buffered += frames
            if end_ts is not None:
                self.end_ts = end_ts
            # Sender clock faster than the DAC (or a burst): drop the oldest audio so
            # latency stays bounded instead of growing until the socket overflows.
            while self._buffered > self.max_frames and len(self._chunks) > 1:
                old = self._chunks.pop(0)
                n = len(old) // self.frame_bytes
                self._buffered -= n
                self.dropped_frames += n
                self.events.add("overrun, audio dropped", n * 1000.0 / self.rate)
            self._cond.notify()

    def feed_silence(self, frames: int) -> None:
        self.feed(b"\x00" * (frames * self.frame_bytes), measure=False)  # gap fill, not the sender's audio

    # -- consumer side ---------------------------------------------------

    def _write_loop(self) -> None:
        silence = b"\x00" * (max(1, int(self.rate * SILENCE_CHUNK_S)) * self.frame_bytes)
        with self._cond:  # pre-buffer (bounded wait) before the first write
            self._cond.wait_for(
                lambda: self._closed or self._buffered >= self.target_frames, timeout=2.0
            )
            # Startup burst drain: if packets piled up while aplay/camilladsp opened,
            # trim oldest queued chunks back to target_frames before the first write so
            # we start aligned instead of logging a big startup jitter-buffer overrun.
            trimmed = 0
            while (
                not self._closed
                and len(self._chunks) > 1
                and self._buffered - len(self._chunks[0]) // self.frame_bytes >= self.target_frames
            ):
                old = self._chunks.pop(0)
                n = len(old) // self.frame_bytes
                self._buffered -= n
                trimmed += n
            if trimmed > 0:
                logger.info(
                    "[%s] startup drain: trimmed %d ms queued while opening player",
                    self.tag,
                    trimmed * 1000 // max(1, self.rate),
                )
        while not self._closed:
            chunk = None
            level = 0
            with self._cond:
                if not self._chunks:
                    # Wait only briefly: while starved we must top the pipe up with
                    # silence at real-time rate or aplay underruns (XRUN at stream end).
                    self._cond.wait(timeout=0.002)
                if self._chunks:
                    level = self._buffered
                    parts = [self._chunks.pop(0)]
                    size = len(parts[0])
                    while self._chunks and size < self.write_bytes:
                        parts.append(self._chunks.pop(0))
                        size += len(parts[-1])
                    chunk = parts[0] if len(parts) == 1 else b"".join(parts)
                    self._buffered -= size // self.frame_bytes
                    self.frames_handed += size // self.frame_bytes  # same lock: see timing_snapshot
            if chunk is None:
                if self._closed:
                    break
                chunk = silence  # keep the DAC fed; avoids an ALSA underrun
                if not self._starving:
                    self._starving = True
                    self._starve_started = time.monotonic()
                    self.starved += 1
                if self._matcher is not None:
                    chunk = self._matcher.flush() + chunk
                    self._matcher.reset_reference()  # the level baseline changed
                with self._cond:
                    self.frames_handed += len(chunk) // self.frame_bytes
            else:
                if self._starving:  # audio is back: it was a dropout, not the end of the stream
                    self.events.add("buffer ran dry", (time.monotonic() - self._starve_started) * 1000.0)
                self._starving = False
                if self._matcher is not None:
                    chunk = self._matcher.process(chunk, level)
                    if not chunk:
                        continue
            try:
                self._proc.stdin.write(chunk)
            except (BrokenPipeError, OSError, ValueError):
                if not self._closed:
                    self.failed = True
                break

    def _drain_stderr(self) -> None:
        try:
            for raw in self._proc.stderr:
                line = raw.decode("utf-8", "replace").strip()
                if not line or line.startswith("Playing raw data"):
                    continue
                if is_xrun_line(line):
                    XRUNS.record(self.tag)
                else:
                    logger.warning("[%s] player: %s", self.tag, line)
        except Exception:
            pass

    def alive(self) -> bool:
        return not self.failed and self._proc.poll() is None

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        try:
            self._proc.terminate()
            # aplay sits in read(stdin) after SIGTERM; EOF lets it exit immediately.
            try:
                self._proc.stdin.close()
            except Exception:
                pass
            try:
                self._proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        except Exception:
            pass
        self._writer.join(timeout=1.0)


class NetworkAudioRenderer(RendererAdapter):
    SOURCE = ""  # renderer id; also the tag in logs, XRUN accounting and event posts
    LABEL = ""  # human name used in Now Playing

    def __init__(self) -> None:
        super().__init__()
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None
        self._stop_evt = threading.Event()
        self._events: queue.Queue[dict] = queue.Queue()
        self._sender: threading.Thread | None = None
        self._sender_lock = threading.Lock()
        self._reset_stream_state()
        self.packets_lost = 0

    # ------------------------------------------------------------------
    # Protocol hooks (implemented by the subclasses)
    # ------------------------------------------------------------------

    def _rcfg(self, cfg: HydraConfig):
        """This renderer's section of the config (has ``enabled`` and ``latency_ms``)."""
        raise NotImplementedError

    def _open_socket(self, cfg: HydraConfig) -> tuple[socket.socket, str]:
        """Create the listening socket; returns it and the idle status text. Raises OSError."""
        raise NotImplementedError

    def _handle_datagram(
        self, data: bytes, sender: str, now: float, cfg: HydraConfig, alsa_device: str
    ) -> None:
        raise NotImplementedError

    def signal_status(self) -> dict | None:
        """Level of the audio actually received in the current session, if any."""
        session = self._session
        return session.signal.status() if session is not None else None

    def _rate_match_enabled(self, cfg: HydraConfig) -> bool:
        """Compensate sender/DAC clock drift in the jitter buffer (see ratematch.py)."""
        return bool(getattr(self._rcfg(cfg), "rate_match", False))

    def _session_rate_match(self, cfg: HydraConfig) -> tuple[bool, float, bool]:
        """Return (enabled, eps_max, linear) for PlayerSession clock-drift compensation."""
        return self._rate_match_enabled(cfg), 1e-3, False

    def _feed(self, pkt) -> None:
        raise NotImplementedError

    def _timing_monitor(self, cfg: HydraConfig, fmt: tuple[int, int, str]):
        """A per-stream timing logger (see rear_monitor.py), or None."""
        return

    def timing_text(self) -> str:
        """How late this box plays the stream, from its timing logger ("" when not measured)."""
        monitor = getattr(self, "_monitor", None)
        if monitor is None or not getattr(self, "_active", False):
            return ""
        return getattr(monitor, "last_text", "")

    def _reset_protocol_state(self) -> None:
        """Forget sequence tracking (new stream / new player)."""

    def _format_fields(self, pkt, event: str, sender: str = "") -> dict:
        raise NotImplementedError

    def _describe(self, pkt, sender: str) -> str:
        raise NotImplementedError

    def _housekeeping_extra(self, now: float) -> None:
        """Per-protocol periodic work (called from the receive thread)."""

    # ------------------------------------------------------------------
    # RendererAdapter interface
    # ------------------------------------------------------------------

    def is_enabled(self, cfg: HydraConfig) -> bool:
        return self._rcfg(cfg).enabled

    def build_command(
        self,
        cfg: HydraConfig,
        alsa_device: str,
        fmt: tuple[int, int, str] = (48000, 2, "S32_LE"),
    ) -> list[str]:
        """aplay command that plays raw PCM from stdin on the live pipeline target."""
        rate, channels, alsa_fmt = fmt
        target = alsa_device
        if target != "camilladsp" and "loopback" not in target.lower():
            is_hdmi = "hdmi" in cfg.audio.device_name.lower()
            target = format_named_alsa_device(target, is_hdmi=is_hdmi)
        buffer_us = max(40, self._rcfg(cfg).latency_ms // 2) * 1000
        period_us = buffer_us // 4
        if target == "camilladsp":
            # alsa_cdsp hands audio to CamillaDSP in whole chunks (see
            # scripts/camilla_cdsp_config.sh). A period shorter than one chunk makes the
            # plugin XRUN continuously and leaves CamillaDSP stalled, so size the
            # period to a chunk and the buffer to four of them.
            chunk = 1024 if rate <= 48000 else 4096 if rate > 96000 else 2048
            period_us = max(period_us, chunk * 1_000_000 // rate)
            buffer_us = max(buffer_us, period_us * 4)
        return [
            "aplay",
            "-D", plug_wrap_device(target),
            "-t", "raw",
            "-f", alsa_fmt,
            "-r", str(rate),
            "-c", str(channels),
            "--buffer-time", str(buffer_us),
            "--period-time", str(period_us),
        ]  # fmt: skip

    def start(self, cfg: HydraConfig, alsa_device: str) -> bool:
        self.stop()
        self._stopping = False
        self._last_cfg = cfg
        self._last_alsa_device = alsa_device
        if not self.is_enabled(cfg):
            self.connection_status = "disabled"
            self.connection_detail = "Disabled"
            return False
        try:
            sock, idle_detail = self._open_socket(cfg)
        except OSError as exc:
            self.connection_status = "error"
            self.connection_detail = f"Cannot listen: {exc.strerror or exc}"
            logger.error("[%s] %s", self.SOURCE, self.connection_detail)
            return False
        self._sock = sock
        self._stop_evt.clear()
        self._reset_stream_state()
        self._idle_detail = idle_detail
        self.connection_status = "advertising"
        self.connection_detail = self._idle_detail
        self._thread = threading.Thread(
            target=self._run,
            args=(sock, cfg, alsa_device),
            daemon=True,
            name=f"{self.SOURCE}-rx",
        )
        self._thread.start()
        logger.info("[%s] %s", self.SOURCE, self.connection_detail)
        return True

    def stop(self) -> None:
        self._stop_evt.set()
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            # Bounded: the thread may be inside an HTTP call back to this very process.
            thread.join(timeout=1.5)
        super().stop()

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------
    # Receive loop
    # ------------------------------------------------------------------

    def _reset_stream_state(self) -> None:
        self._session: PlayerSession | None = None
        self._active = False  # we hold the orchestrator's stream lock
        self._blocked = False  # a stream is arriving but the lock is held elsewhere
        self._next_try = 0.0
        self._fail_until = 0.0
        self._next_reap = 0.0
        self._last_rx = 0.0
        self._idle_detail = "Listening"
        self._monitor = None
        self._reset_protocol_state()

    def _run(self, sock: socket.socket, cfg: HydraConfig, alsa_device: str) -> None:
        try:
            while not self._stop_evt.is_set():
                try:
                    data, addr = sock.recvfrom(RECV_BYTES)
                except TimeoutError:
                    data, addr = None, None
                except OSError:
                    break  # socket closed by stop()
                now = time.monotonic()
                if data is not None:
                    self._handle_datagram(data, addr[0], now, cfg, alsa_device)
                self._housekeeping(now)
        except Exception:
            logger.exception("[%s] receiver crashed", self.SOURCE)
            self.connection_status = "error"
            self.connection_detail = "Receiver crashed (see log)"
        finally:
            self._end_stream(report=True, detail=None)

    def _reap_stale_dsp(self, now: float) -> None:
        """After a player failure, remove an orphaned CamillaDSP that may be blocking the DAC."""
        if now < self._next_reap:
            return
        self._next_reap = now + REAP_INTERVAL_S
        try:
            reap_orphan_camilladsp()
        except Exception:
            logger.debug("[%s] orphan CamillaDSP check failed", self.SOURCE, exc_info=True)

    def _accept_packet(
        self,
        pkt,
        sender: str,
        now: float,
        cfg: HydraConfig,
        alsa_device: str,
    ) -> bool:
        """Shared stream handling for a valid, filtered packet; True if it should be fed."""
        self._last_rx = now
        if now < self._fail_until:
            return False

        if self._session is not None and not self._session.alive():
            logger.warning("[%s] player stopped unexpectedly; restarting it", self.SOURCE)
            self._close_session()
            self._reap_stale_dsp(now)
            self._fail_until = now + FAIL_COOLDOWN_S
            return False

        if self._session is None:
            if self._blocked:
                if now < self._next_try:
                    return False
                self._next_try = now + RETRY_INTERVAL_S
                if not self._lock_available():
                    return False
            if not self._acquire(pkt, sender, now):
                return False
            if not self._open_session(pkt, sender, cfg, alsa_device, now):
                return False
        elif pkt.player_format != self._session.fmt:
            logger.info("[%s] stream format changed to %s", self.SOURCE, pkt.player_format)
            self._close_session()
            self._post_async(self._format_fields(pkt, "metadata"))
            if not self._open_session(pkt, sender, cfg, alsa_device, now):
                return False
        return True

    # ------------------------------------------------------------------
    # Stream lifecycle
    # ------------------------------------------------------------------

    def _acquire(self, pkt, sender: str, now: float) -> bool:
        """Ask the orchestrator for the stream lock; False if another source holds it."""
        if self._active:
            return True
        self._flush_events()
        resp = self._post_sync(self._format_fields(pkt, "play", sender))
        if resp is not None and resp.get("accepted"):
            self._active = True
            self._blocked = False
            return True
        holder = (resp or {}).get("active_source") or "the Hydra API"
        if not self._blocked:
            logger.info(
                "[%s] stream from %s waiting: output in use by %s", self.SOURCE, sender, holder
            )
        self._blocked = True
        self._next_try = now + RETRY_INTERVAL_S
        self.connection_status = "advertising"
        self.connection_detail = f"Stream from {sender} waiting - output in use by {holder}"
        return False

    def _open_session(
        self,
        pkt,
        sender: str,
        cfg: HydraConfig,
        alsa_device: str,
        now: float,
    ) -> bool:
        fmt = pkt.player_format
        rm_on, rm_eps, rm_linear = self._session_rate_match(cfg)
        try:
            self._session = PlayerSession(
                self.build_command(cfg, alsa_device, fmt),
                fmt,
                self._rcfg(cfg).latency_ms,
                self.SOURCE,
                rate_match=rm_on,
                rate_match_eps_max=rm_eps,
                rate_match_linear=rm_linear,
            )
        except FileNotFoundError:
            self.connection_status = "not_installed"
            self.connection_detail = "aplay (alsa-utils) is not installed"
            logger.error("[%s] %s", self.SOURCE, self.connection_detail)
            self._fail_until = now + FAIL_COOLDOWN_S
            self._end_stream(report=True, detail=None, keep_status=True)
            return False
        except OSError as exc:
            self.connection_status = "error"
            self.connection_detail = f"Cannot start player: {exc}"
            logger.error("[%s] %s", self.SOURCE, self.connection_detail)
            self._fail_until = now + FAIL_COOLDOWN_S
            self._end_stream(report=True, detail=None, keep_status=True)
            return False
        self._reset_protocol_state()
        self._monitor = self._timing_monitor(cfg, fmt)
        self.connection_status = "connected"
        self.connection_detail = self._describe(pkt, sender)
        logger.info("[%s] %s", self.SOURCE, self.connection_detail)
        return True

    def _close_session(self) -> None:
        session, self._session = self._session, None
        if session is None:
            return
        session.close()
        self._monitor = None
        line = session.events.due(force=True)
        if line:
            logger.warning("[%s] dropouts: %s", self.SOURCE, line)
        matcher = getattr(session, "_matcher", None)
        if matcher is not None and (matcher.episodes or matcher.disabled):
            logger.info("[%s] rate matching: %s", self.SOURCE, matcher.stats())
        if session.dropped_frames or session.starved or self.packets_lost:
            logger.info(
                "[%s] session ended: %d packets lost, %d ms dropped (overrun), %d buffer underruns",
                self.SOURCE,
                self.packets_lost,
                session.dropped_frames * 1000 // max(1, session.rate),
                session.starved,
            )
        self.packets_lost = 0

    def _end_stream(self, report: bool, detail: str | None, keep_status: bool = False) -> None:
        """Release the player and, if we held it, the orchestrator's stream lock."""
        self._close_session()
        was_active = self._active
        self._active = False
        self._blocked = False
        self._reset_protocol_state()
        self._last_rx = 0.0
        if was_active and report:
            self._post_async({"event": "stop"})
        if not keep_status and not self._stop_evt.is_set():
            self.connection_status = "advertising"
            self.connection_detail = detail or self._idle_detail

    def _housekeeping(self, now: float) -> None:
        self._housekeeping_extra(now)
        if self._last_rx and now - self._last_rx > IDLE_TIMEOUT_S:
            logger.info("[%s] stream ended (no packets for %.0fs)", self.SOURCE, IDLE_TIMEOUT_S)
            self._end_stream(report=True, detail=None)
            return
        session = self._session
        if session is None:
            return
        line = session.events.due(now)
        if line:
            logger.warning("[%s] dropouts: %s", self.SOURCE, line)
        if self._monitor is not None:
            try:
                self._monitor.tick(now, session, session.events)
            except Exception:
                logger.debug("[%s] timing log failed", self.SOURCE, exc_info=True)
                self._monitor = None

    # ------------------------------------------------------------------
    # Hydra API (loopback HTTP, same mechanism as the DLNA adapter)
    # ------------------------------------------------------------------

    def _post_sync(self, payload: dict) -> dict | None:
        try:
            req = urllib.request.Request(
                EVENT_URL,
                data=json.dumps({"source": self.SOURCE, **payload}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            logger.debug("[%s] event post failed: %s", self.SOURCE, exc)
            return None

    def _get_lock(self) -> dict | None:
        try:
            with urllib.request.urlopen(LOCK_URL, timeout=3) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            return None

    def _lock_available(self) -> bool:
        """True when a blocked stream may ask for the lock again without stealing it."""
        info = self._get_lock()
        if info is None:
            return False
        holder = info.get("active_source")
        if holder in (None, self.SOURCE):
            return True
        return info.get("state") == "paused" and info.get("lock_mode") in (
            "preempt_paused",
            "last_wins",
        )

    def _post_async(self, payload: dict) -> None:
        self._events.put({"source": self.SOURCE, **payload})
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
            try:
                req = urllib.request.Request(
                    EVENT_URL,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5):
                    pass
            except Exception:
                pass
            finally:
                self._events.task_done()

    def _flush_events(self, timeout: float = 1.0) -> None:
        """Let queued stop/metadata events reach the orchestrator before a new 'play'."""
        deadline = time.monotonic() + timeout
        while self._events.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.02)
