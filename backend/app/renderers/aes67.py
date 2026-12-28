"""AES67 (RTP audio-over-IP) receiver built into Hydra Sound.

Receive-only and kernel-module free: it joins the stream's multicast group, reassembles the
L16/L24 RTP audio and plays it through the shared network-audio path (jitter buffer ->
``aplay`` on the live pipeline target), so resampling, software volume (max-volume limit),
Room EQ and USB speaker protection apply as for every other source.

Hydra does not run a PTP clock. Playback timing comes from the DAC; the jitter buffer
absorbs network jitter and, over minutes, the small clock difference to the sender (an
overfull buffer drops the oldest audio, an empty one is padded with silence). That is the
right trade-off for listening. It is not sample-accurate synchronisation with other AES67
devices, which would need PTP and a kernel driver.

Streams are selected by SDP (pasted, or picked from SAP announcements heard on the
network) or by manual group/port/encoding settings. See ``app.audio.aes67``.
"""

from __future__ import annotations

import logging
import socket
import struct
import threading
import time
from dataclasses import dataclass

from app.audio.aes67 import (
    SAP_GROUP,
    SAP_PORT,
    AES67Stream,
    RTPPacket,
    SDPError,
    convert_payload,
    parse_rtp,
    parse_sap,
    parse_sdp,
    signed_diff,
)
from app.config import AES67Config, HydraConfig, is_sub_receiver
from app.network.ptp import read_local_clock
from app.renderers.base import RendererMetadata
from app.renderers.netaudio import MAX_LOSS_FILL_PACKETS, NetworkAudioRenderer
from app.renderers.rear_monitor import RearTimingMonitor, check_running_rear_dsp
from app.renderers.rear_receiver import RearReceiver, engine_available

logger = logging.getLogger(__name__)

SAP_EXPIRY_S = 600.0  # forget announcements not refreshed for this long
SSRC_SWITCH_S = 0.5  # a second sender is ignored while the first one is this recently heard


@dataclass(frozen=True)
class _RxPacket:
    """A validated RTP packet plus the stream it belongs to (what the base class sees)."""

    stream: AES67Stream
    rtp: RTPPacket

    @property
    def player_format(self) -> tuple[int, int, str]:
        return self.stream.player_format()


class PTPPlayoutScheduler:
    """Deterministic PTP RTP playout offset calculator (with jitter-buffer fallback)."""

    def __init__(self, link_offset_ms: float = 3.0) -> None:
        self.link_offset_ms = link_offset_ms
        self.ptp_locked = False
        self._initial_aligned = False

    def reset(self) -> None:
        self._initial_aligned = False

    def compute_initial_pad_frames(
        self,
        rtp_timestamp: int,
        sample_rate: int,
        now_ns: int | None = None,
    ) -> int:
        """Compute silence frames needed so playout aligns to ``t_rtp + link_offset_ms``."""
        if not self.ptp_locked or self._initial_aligned:
            return 0
        self._initial_aligned = True
        ns = now_ns if now_ns is not None else time.clock_gettime_ns(time.CLOCK_REALTIME)
        now_rtp = ((ns * sample_rate) // 1_000_000_000) & 0xFFFFFFFF
        # Age of packet in samples since it was stamped at Master
        age_samples = signed_diff(now_rtp, rtp_timestamp, 32)
        target_samples = round(self.link_offset_ms * sample_rate / 1000.0)
        pad = target_samples - age_samples
        return max(0, min(pad, sample_rate // 10))


class AES67Renderer(NetworkAudioRenderer):
    SOURCE = "aes67"
    LABEL = "AES67"
    meta = RendererMetadata(
        id="aes67",
        display_name="AES67",
        binary_name="aplay",
        github_repo="",
        update_script="",
        quality_note=(
            "AES67 / RTP network audio (L16/L24 PCM, 44.1-192 kHz). Receive only, no PTP clock "
            "lock: a jitter buffer absorbs network timing, so it is not sample-synchronous "
            "with other AES67 devices."
        ),
        builtin=True,
    )

    def __init__(self) -> None:
        self._stream: AES67Stream | None = None
        self._channel_offset = 0
        self._sap_sock: socket.socket | None = None
        self._sap_thread: threading.Thread | None = None
        self._discovered: dict[tuple[str, int], dict] = {}
        self._discovered_lock = threading.Lock()
        self._ptp_scheduler = PTPPlayoutScheduler()
        self._ptp_synced = False
        self._engine: RearReceiver | None = None
        self._engine_failed = False
        self._suspended = False
        super().__init__()

    def set_ptp_lock_state(self, locked: bool, link_offset_ms: float | None = None) -> None:
        """Update PTP lock state from ``PTPManager`` for deterministic playout."""
        self._ptp_scheduler.ptp_locked = locked
        if link_offset_ms is not None:
            self._ptp_scheduler.link_offset_ms = link_offset_ms

    @property
    def timing_mode(self) -> str:
        if self._ptp_synced and self._ptp_scheduler.ptp_locked:
            return "PTP Deterministic"
        return "Jitter Buffer Fallback"

    def get_installed_version(self) -> str | None:
        return "built in (AES67 / RTP L16-L24 receive, no PTP)"

    # ------------------------------------------------------------------
    # NetworkAudioRenderer hooks
    # ------------------------------------------------------------------

    def _rcfg(self, cfg: HydraConfig) -> AES67Config:
        return cfg.renderers.aes67

    def _open_socket(self, cfg: HydraConfig) -> tuple[socket.socket, str]:
        rc = cfg.renderers.aes67
        try:
            stream = rc.stream()
        except SDPError as exc:
            raise OSError(0, f"stream settings invalid: {exc}") from exc
        sock = _make_rtp_socket(stream, rc.interface_ip)
        self._stream = stream
        self._start_sap(rc)
        label = stream.name if rc.sdp.strip() else stream.group
        self._channel_offset = rc.channel_offset
        self._ptp_synced = rc.ptp_synced
        self._ptp_scheduler.link_offset_ms = rc.ptp_link_offset_ms
        self._ptp_scheduler.reset()
        return sock, f"Listening for AES67 stream '{label}' ({stream.describe()})"

    def _rate_match_enabled(self, cfg: HydraConfig) -> bool:
        rc = cfg.renderers.aes67
        # A PTP-synced node (DBA Slave) keeps its playout alignment to the Master, so it never
        # follows the stream's clock, and not only once PTP has locked: at boot the lock comes
        # tens of seconds after the stream starts, and the decision is made when it opens.
        return rc.rate_match and not rc.ptp_synced and not self._ptp_synced

    def _session_rate_match(self, cfg: HydraConfig) -> tuple[bool, float, bool]:
        """Standalone AES67 uses full ±1000 ppm sinc matching; DBA slave uses fast linear ±100 ppm.

        The ODROID-C2 Cortex-A53 hits ~40% CPU with 32-tap sinc @ 96 kHz, so DBA slaves use a
        2-tap linear interpolator (< -100 dB error below 100 Hz, ~10-15x faster) capped at ±100 ppm.
        """
        rc = cfg.renderers.aes67
        if self._rate_match_enabled(cfg):
            return True, 1e-3, False
        if rc.rate_match and cfg.system.node_role == "slave_dba":
            return True, 1e-4, True  # +/- 100 ppm, fast linear
        return False, 1e-3, False

    def _timing_monitor(self, cfg: HydraConfig, fmt: tuple[int, int, str]):
        if cfg.system.node_role != "slave_dba" or not cfg.renderers.aes67.ptp_synced:
            return None
        return RearTimingMonitor(
            self.SOURCE,
            fmt[0],
            cfg.audio.device_id,
            float(cfg.dba.rear_delay_ms),
            check_dsp=lambda: check_running_rear_dsp(cfg),
        )

    def _reset_protocol_state(self) -> None:
        self._ssrc: int | None = None
        self._expected_ts: int | None = None
        self._ptp_scheduler.reset()

    def _handle_datagram(
        self, data: bytes, sender: str, now: float, cfg: HydraConfig, alsa_device: str
    ) -> None:
        stream = self._stream
        if stream is None:
            return
        if stream.source_ip and sender != stream.source_ip:
            return
        rtp = parse_rtp(data)
        if rtp is None:
            return
        if stream.payload_type is not None and rtp.payload_type != stream.payload_type:
            return
        if len(rtp.payload) % (stream.sample_bytes * stream.channels):
            return  # not whole frames of this stream
        if self._ssrc is not None and rtp.ssrc != self._ssrc:
            if now - self._last_rx < SSRC_SWITCH_S:
                return  # another sender on the same group while the first is active
            self._expected_ts = None  # the sender restarted: resync, keep the player
        pkt = _RxPacket(stream=stream, rtp=rtp)
        if self._accept_packet(pkt, sender, now, cfg, alsa_device):
            self._ssrc = rtp.ssrc
            self._feed(pkt)

    def _feed(self, pkt: _RxPacket) -> None:
        session = self._session
        if session is None:
            return
        stream, rtp = pkt.stream, pkt.rtp
        frames = len(rtp.payload) // (stream.sample_bytes * stream.channels)
        if self._expected_ts is not None:
            diff = signed_diff(rtp.timestamp, self._expected_ts, 32)
            if diff < 0 and diff > -MAX_LOSS_FILL_PACKETS * frames:
                return  # duplicate / late packet: its slot was already played
            if 0 < diff <= MAX_LOSS_FILL_PACKETS * frames:
                self.packets_lost += -(-diff // frames)
                session.events.add("lost packets replaced by silence", diff * 1000.0 / stream.sample_rate)
                session.feed_silence(diff)  # keep timing across the loss
            # diff == 0: in order. Larger jumps (sender restarted): resync, no fill.
        else:
            if self._ptp_synced and self._ptp_scheduler.ptp_locked:
                pad_frames = self._ptp_scheduler.compute_initial_pad_frames(
                    rtp.timestamp, stream.sample_rate
                )
                if pad_frames > 0:
                    session.feed_silence(pad_frames)
        self._expected_ts = (rtp.timestamp + frames) & 0xFFFFFFFF
        if self._monitor is not None:
            self._monitor.on_packet(rtp.timestamp)
        pcm = convert_payload(stream, rtp.payload, self._channel_offset)
        if pcm:
            session.feed(pcm, end_ts=self._expected_ts)

    def _format_fields(self, pkt: _RxPacket, event: str, sender: str = "") -> dict:
        fields = {
            "event": event,
            "incoming_format": "AES67",
            "incoming_rate": pkt.stream.sample_rate,
            "incoming_bit_depth": pkt.stream.bit_depth,
        }
        if sender:
            fields["title"] = f"AES67 stream '{pkt.stream.name}'"
            fields["artist"] = sender
        return fields

    def _describe(self, pkt: _RxPacket, sender: str) -> str:
        s = pkt.stream
        return (
            f"Receiving '{s.name}' from {sender}: {s.sample_rate / 1000:g} kHz, "
            f"{s.bit_depth}-bit, {s.channels} ch"
        )

    # ------------------------------------------------------------------
    # SAP discovery (streams announced on the network, for the settings UI)
    # ------------------------------------------------------------------

    def _start_sap(self, rc: AES67Config) -> None:
        self._stop_sap()
        if not rc.sap_discovery:
            return
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            sock.bind(("", SAP_PORT))
            _join_group(sock, SAP_GROUP, rc.interface_ip)
            sock.settimeout(0.5)
        except OSError as exc:
            logger.info("[aes67] SAP discovery unavailable: %s", exc.strerror or exc)
            return
        self._sap_sock = sock
        self._sap_thread = threading.Thread(
            target=self._sap_loop, args=(sock,), daemon=True, name="aes67-sap"
        )
        self._sap_thread.start()

    def _stop_sap(self) -> None:
        sock, self._sap_sock = self._sap_sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        thread, self._sap_thread = self._sap_thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.5)

    def _sap_loop(self, sock: socket.socket) -> None:
        while self._sap_sock is sock:
            try:
                data, _addr = sock.recvfrom(4096)
            except TimeoutError:
                continue
            except OSError:
                return
            ann = parse_sap(data)
            if ann is None:
                continue
            key = (ann.origin, ann.msg_id)
            with self._discovered_lock:
                if ann.deleted:
                    self._discovered.pop(key, None)
                    continue
            try:
                stream = parse_sdp(ann.sdp)
            except SDPError:
                continue  # not a stream we can play (other encoding, IPv6, ...)
            entry = {
                "name": stream.name,
                "group": stream.group,
                "port": stream.port,
                "encoding": stream.encoding,
                "sample_rate": stream.sample_rate,
                "channels": stream.channels,
                "origin": ann.origin,
                "sdp": ann.sdp,
                "last_seen": time.monotonic(),
            }
            with self._discovered_lock:
                self._discovered[key] = entry

    def get_discovered(self) -> list[dict]:
        """Streams announced via SAP recently (for the settings page), newest names first."""
        cutoff = time.monotonic() - SAP_EXPIRY_S
        with self._discovered_lock:
            for key in [k for k, v in self._discovered.items() if v["last_seen"] < cutoff]:
                del self._discovered[key]
            items = [
                {k: v for k, v in e.items() if k != "last_seen"} for e in self._discovered.values()
            ]
        return sorted(items, key=lambda e: (e["name"].lower(), e["group"]))

    # ------------------------------------------------------------------
    # Low-delay receiver (DBA rear node or subwoofer receiver), see rear_engine.py
    # ------------------------------------------------------------------

    def start(self, cfg: HydraConfig, alsa_device: str) -> bool:
        rc = cfg.renderers.aes67
        self._suspended = False
        rear = rc.enabled and rc.ptp_synced and cfg.system.node_role == "slave_dba"
        if not (rear or is_sub_receiver(cfg)) or self._engine_failed:
            if rc.enabled and rc.sub_receiver and cfg.system.node_role == "master":
                logger.warning("[aes67] a DBA Master cannot also be a subwoofer receiver; using the normal receiver")
            return super().start(cfg, alsa_device)
        why = engine_available(cfg)
        try:
            stream = rc.stream()
        except SDPError as exc:
            why = f"stream settings invalid: {exc}"
        if why:
            logger.warning("[aes67] using the older receiver, which plays late: %s", why)
            return super().start(cfg, alsa_device)
        self.stop()
        self._stopping = False
        self._last_cfg = cfg
        self._last_alsa_device = alsa_device
        self._stream = stream
        self._ptp_synced = True
        self._start_sap(rc)
        label = stream.name if rc.sdp.strip() else stream.group
        self._idle_detail = f"Listening for AES67 stream '{label}' ({stream.describe()})"
        self.connection_status = "advertising"
        self.connection_detail = self._idle_detail
        self._engine = RearReceiver(cfg, stream, self._on_engine_event, read_local_clock)
        self._engine.start()
        logger.info("[aes67] %s, low-delay receiver", self._idle_detail)
        return True

    def _on_engine_event(self, kind: str) -> None:
        stream, cfg = self._stream, self._last_cfg
        if stream is None or cfg is None or self._stopping:
            return
        if kind == "start":
            self.connection_status = "connected"
            self.connection_detail = (
                f"Receiving '{stream.name}': {stream.sample_rate / 1000:g} kHz, {stream.bit_depth}-bit, {stream.channels} ch"
            )
            logger.info("[aes67] %s", self.connection_detail)
            self._post_async(
                {
                    "event": "play",
                    "incoming_format": "AES67",
                    "incoming_rate": stream.sample_rate,
                    "incoming_bit_depth": stream.bit_depth,
                    "title": f"AES67 stream '{stream.name}'",
                }
            )
            if cfg.system.node_role == "slave_dba":
                check = threading.Timer(3.0, check_running_rear_dsp, args=(cfg,))
                check.daemon = True
                check.start()
        elif kind == "end":
            logger.info("[aes67] stream ended")
            self._post_async({"event": "stop"})
            self.connection_status = "advertising"
            self.connection_detail = self._idle_detail
        elif kind == "gave_up":
            self._engine_failed = True  # until Hydra Sound restarts
            self.start(cfg, self._last_alsa_device)

    def suspend(self) -> bool:
        """Free the DAC (a test signal on this box needs it); True when ``resume`` must follow."""
        engine, self._engine = self._engine, None
        if engine is not None:
            self._suspended = True
            engine.stop()
        return self._suspended

    def resume(self) -> None:
        if self._suspended and self._last_cfg is not None and not self._stopping:
            self.start(self._last_cfg, self._last_alsa_device)

    def is_running(self) -> bool:
        return self._engine.alive() if self._engine is not None else super().is_running()

    def timing_text(self) -> str:
        if self._engine is None:
            return super().timing_text()
        return self._engine.timing_text() if self._engine.streaming else ""

    def timing_history(self, seconds: float) -> dict | None:
        return self._engine.timing_history(seconds) if self._engine is not None else None

    def signal_status(self) -> dict | None:
        if self._engine is None:
            return super().signal_status()
        return self._engine.signal.status() if self._engine.streaming else None

    def stop(self) -> None:
        engine, self._engine = self._engine, None
        if engine is not None:
            engine.stop()
        self._stop_sap()
        with self._discovered_lock:
            self._discovered.clear()
        super().stop()


def _join_group(sock: socket.socket, group: str, interface_ip: str) -> None:
    mreq = struct.pack("4s4s", socket.inet_aton(group), socket.inet_aton(interface_ip or "0.0.0.0"))
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)


def _make_rtp_socket(stream: AES67Stream, interface_ip: str) -> socket.socket:
    """UDP socket receiving ``stream`` (joined to its group when multicast). Raises OSError."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 << 20)
        except OSError:
            pass
        if stream.is_multicast:
            # Binding to the group address makes the kernel deliver only this group's traffic.
            sock.bind((stream.group, stream.port))
            _join_group(sock, stream.group, interface_ip)
        else:
            sock.bind(("", stream.port))
        sock.settimeout(0.25)
    except OSError as exc:
        sock.close()
        raise OSError(exc.errno, f"{stream.group}:{stream.port}: {exc.strerror or exc}") from exc
    return sock
