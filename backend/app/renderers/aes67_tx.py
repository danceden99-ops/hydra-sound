"""PTP-synchronized AES67 L16/L24 RTP multicast transmitter & SDP generator (Master node)."""

from __future__ import annotations

import logging
import os
import random
import shutil
import socket
import struct
import subprocess
import threading
import time

import numpy as np
from app.audio.camilladsp import dba_tee_config, multichannel_config
from app.audio.signal_monitor import SignalMonitor
from app.config import DBAConfig, PTPConfig
from app.system.dac_status import read_dac_status

logger = logging.getLogger(__name__)

SAP_GROUP = "224.2.127.254"
SAP_PORT = 9875

_L24_MIN, _L24_MAX = -(1 << 23), (1 << 23) - 1
_dither_local = threading.local()


def _dither_rng() -> np.random.Generator:
    """Per-thread generator: numpy generators are not safe to share between threads."""
    rng = getattr(_dither_local, "rng", None)
    if rng is None:
        rng = _dither_local.rng = np.random.default_rng()
    return rng


def s32_to_l24_be(pcm_le: bytes, rng: np.random.Generator | None = None) -> bytes:
    """S32_LE -> big-endian L24, rounding to 24 bits with TPDF dither.

    Plain truncation of the low 8 bits is correlated with the signal (distortion on quiet
    passages and fades). The sample is instead rounded to nearest after adding triangular dither
    of +/-1 LSB (24-bit), which makes the error signal-independent noise at about -144 dBFS.
    Audio that is already 24-bit (the low byte of every sample is zero) is passed through bit
    exactly, with no dither, so digital silence stays digital silence.
    """
    x = np.frombuffer(pcm_le, dtype="<i4")
    out = np.empty(x.size * 3, dtype=np.uint8)
    if not (x & 0xFF).any():
        v = x >> 8
    else:
        r = rng if rng is not None else _dither_rng()
        # Sum of two uniform 0..255 draws, centred: triangular, +/-255 (= +/-1 LSB of 24 bit).
        d = r.integers(0, 256, x.size) + r.integers(0, 256, x.size) - 255
        v = np.clip((x.astype(np.int64) + d + 128) >> 8, _L24_MIN, _L24_MAX)
    out[0::3] = (v >> 16) & 0xFF
    out[1::3] = (v >> 8) & 0xFF
    out[2::3] = v & 0xFF
    return out.tobytes()


def build_aes67_sdp(
    stream_name: str,
    origin_ip: str,
    multicast_group: str,
    port: int,
    sample_rate: int = 96000,
    channels: int = 2,
    encoding: str = "L24",
    ptime_ms: float = 1.0,
    payload_type: int = 96,
    ptp_gm_id: str = "00-00-00-00-00-00-00-00",
    ptp_domain: int = 0,
    ttl: int = 32,
) -> str:
    """Build an AES67 / RFC 7273 SDP description with IEEE 1588-2008 PTP reference."""
    sess_id = int(time.time())
    gm = ptp_gm_id or "00-00-00-00-00-00-00-00"
    ptime_str = f"{ptime_ms:g}"
    lines = [
        "v=0",
        f"o=- {sess_id} {sess_id} IN IP4 {origin_ip}",
        f"s={stream_name}",
        f"c=IN IP4 {multicast_group}/{ttl}",
        "t=0 0",
        f"a=clock-domain:PTPv2 {ptp_domain}",
        f"m=audio {port} RTP/AVP {payload_type}",
        f"a=rtpmap:{payload_type} {encoding}/{sample_rate}/{channels}",
        f"a=ptime:{ptime_str}",
        f"a=ts-refclk:ptp=IEEE1588-2008:{gm}:{ptp_domain}",
        "a=mediaclk:direct=0",
    ]
    return "\r\n".join(lines) + "\r\n"


def build_rtp_packet(
    payload_type: int,
    sequence: int,
    timestamp: int,
    ssrc: int,
    payload: bytes,
    marker: bool = False,
) -> bytes:
    """Pack a 12-byte RFC 3550 RTP v2 header + PCM payload."""
    b0 = 0x80  # V=2, P=0, X=0, CC=0
    b1 = (0x80 if marker else 0x00) | (payload_type & 0x7F)
    header = struct.pack(
        "!BBHII",
        b0,
        b1,
        sequence & 0xFFFF,
        timestamp & 0xFFFFFFFF,
        ssrc & 0xFFFFFFFF,
    )
    return header + payload


def encode_pcm_to_aes67(
    pcm_le: bytes,
    in_sample_bytes: int = 3,
    encoding: str = "L24",
) -> bytes:
    """Convert little-endian PCM (S16_LE / S24_3LE / S32_LE) to big-endian AES67 L16/L24.

    S32_LE to L24 is dithered (see ``s32_to_l24_be``); every other conversion is bit exact.
    """
    if encoding == "L16":
        if in_sample_bytes != 2:
            raise ValueError("L16 encoding expects 2-byte S16_LE input")
        out = bytearray(len(pcm_le))
        out[0::2] = pcm_le[1::2]
        out[1::2] = pcm_le[0::2]
        return bytes(out)

    # L24 output (3 bytes big-endian per sample)
    if in_sample_bytes == 3:
        out = bytearray(len(pcm_le))
        out[0::3] = pcm_le[2::3]
        out[1::3] = pcm_le[1::3]
        out[2::3] = pcm_le[0::3]
        return bytes(out)
    if in_sample_bytes == 4:
        return s32_to_l24_be(pcm_le[: len(pcm_le) // 4 * 4])
    raise ValueError(f"Unsupported input sample width: {in_sample_bytes}")


def ptp_rtp_timestamp(sample_rate: int, clock_ns: int | None = None) -> int:
    """Compute 32-bit RTP timestamp locked to PTP wall-clock nanoseconds."""
    ns = clock_ns if clock_ns is not None else time.clock_gettime_ns(time.CLOCK_REALTIME)
    return ((ns * sample_rate) // 1_000_000_000) & 0xFFFFFFFF


# ``capture_device`` value that selects the DBA Master tee (ALSA file plugin -> dba_tee_sink.py ->
# Unix datagram socket) instead of recording an ALSA device with arecord.
TEE_SOURCE = "tee"
TEE_GAP_S = 0.3  # no audio for this long = the stream paused/stopped; the next audio re-stamps from PTP
TEE_STATS_EVERY_S = 600.0
_TEE_HDR = struct.Struct("<IHHH")
# Fast tee (scripts/native/pcm_hydratee.c): the same, plus a stream id and the DAC frame position.
_FAST_HDR = struct.Struct("<IHHHIQ")
SR_EVERY_S = 0.05  # how often the rear is told when the front DAC plays which sample
_NTP_EPOCH = 2_208_988_800  # seconds from 1900 to 1970


def build_sender_report(ssrc: int, rtp_timestamp: int, clock_ns: int, packets: int, octets: int) -> bytes:
    """RTCP sender report (RFC 3550): the sample ``rtp_timestamp`` is played at ``clock_ns``.

    ``clock_ns`` is the PTP-disciplined wall clock. Other AES67 receivers ignore or accept it.
    """
    sec, ns = divmod(clock_ns, 1_000_000_000)
    return struct.pack(
        "!BBHIIIIII",
        0x80,
        200,
        6,
        ssrc,
        (sec + _NTP_EPOCH) & 0xFFFFFFFF,
        (ns << 32) // 1_000_000_000,
        rtp_timestamp & 0xFFFFFFFF,
        packets & 0xFFFFFFFF,
        octets & 0xFFFFFFFF,
    )

_bus_txs: dict[str, AES67Transmitter] = {}  # Multichannel output name -> running sender
_active_tx: AES67Transmitter | None = None  # the DBA link's sender


class _BusLog(logging.LoggerAdapter):
    """Says which Multichannel output a sender's log lines are about."""

    def process(self, msg, kwargs):
        text = str(msg).replace("sent to the rear", "sent to the remote box").replace("the rear gets", "the remote box gets")
        return f"[{self.extra['label']}] {text}", kwargs


def active_transmitter_status() -> dict | None:
    """Status of the running DBA AES67 sender (for the log header), or None."""
    tx = _active_tx
    return tx.get_status() if tx is not None and tx._running else None


def bus_transmitter_status() -> dict[str, dict]:
    """Status of the running Multichannel AES67 senders (for the log header)."""
    return {label: tx.get_status() for label, tx in list(_bus_txs.items()) if tx._running}


def tee_pcm_to_s32(pcm: bytes, channels: int, bits: int, frame_bytes: int) -> bytes:
    """Little-endian PCM from the tee (16-, 24- or 32-bit) -> stereo S32_LE, left-justified."""
    if channels <= 0 or frame_bytes % channels:
        raise ValueError(f"bad tee format: {channels} ch, {frame_bytes} B/frame")
    width = frame_bytes // channels
    n = len(pcm) // frame_bytes
    if width == 4:
        x = np.frombuffer(pcm[: n * frame_bytes], dtype="<i4")
        if bits == 24:
            x = x << 8  # S24_LE: 24 valid bits in the low bytes
    elif width == 3:
        b = np.frombuffer(pcm[: n * frame_bytes], dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        x = (b[:, 0] << 8) | (b[:, 1] << 16) | (b[:, 2] << 24)
    elif width == 2:
        x = np.frombuffer(pcm[: n * frame_bytes], dtype="<i2").astype(np.int32) << 16
    else:
        raise ValueError(f"unsupported tee sample width: {width} bytes")
    x = x.reshape(n, channels)
    if channels == 1:
        x = np.repeat(x, 2, axis=1)
    elif channels > 2:
        x = x[:, :2]
    return np.ascontiguousarray(x, dtype="<i4").tobytes()


class AES67Transmitter:
    """Captures post-FIR stereo monitor audio and streams PTP-stamped AES67 multicast."""

    def __init__(self) -> None:
        # Set by main.py: returns e.g. "spotify is playing" when the master is playing, else "".
        self.expect_audio = lambda: ""
        self.signal = SignalMonitor(
            "AES67 TX (DBA link)",
            warn_after_s=10.0,
            expect_audio=lambda: self.expect_audio(),
            hint=(
                "The sender records the Master's post-DSP audio from the ALSA loopback "
                "(hw:Loopback,1,1); nothing is writing into hw:Loopback,0,1, so the rear DBA "
                "slave receives silence."
            ),
        )
        self._lock = threading.Lock()
        self._running = False
        self._stop_event = threading.Event()
        self._tx_thread: threading.Thread | None = None
        self._sap_thread: threading.Thread | None = None
        self._arecord_proc: subprocess.Popen | None = None
        self._sock: socket.socket | None = None
        self._tee_rx: socket.socket | None = None
        self._tee_path = ""
        self._label = ""  # Multichannel output this sender belongs to; "" = the DBA link
        self._dac_device = ""  # Multichannel: the DAC whose play times are reported
        self._source = ""
        self._tee_stats: dict = {}
        self._ssrc = random.randint(1, 0xFFFFFFFF)
        self._seq = 0
        self._packets_sent = 0
        self._bytes_sent = 0
        self._last_sdp = ""
        self._last_error = ""

    def start(
        self,
        dba_cfg: DBAConfig,
        ptp_cfg: PTPConfig,
        capture_device: str = "hw:Loopback,1,1",
        origin_ip: str = "127.0.0.1",
        ptp_gm_id: str = "",
        stream_name: str = "Hydra Sound DBA Master",
        *,
        tee_socket: str = "",
        dac_device: str = "",
        label: str = "",
    ) -> bool:
        """Start streaming the Master's post-DSP audio as AES67 multicast.

        ``capture_device="tee"`` (the DBA Master default) receives the copy of the DAC stream
        from the ALSA tee (scripts/dba_tee_sink.py); any other value is an ALSA capture device
        recorded with arecord. A Multichannel output passes its own ``tee_socket``, the DAC of
        this box (``dac_device``) and a ``label`` for the log.
        """
        self.stop()
        self._label = label
        self._dac_device = dac_device
        self.signal.label = f"AES67 TX ({label or 'DBA link'})"
        if label:
            _bus_txs[label] = self
        use_tee = capture_device == TEE_SOURCE
        arecord_bin = shutil.which("arecord")
        if not use_tee and not arecord_bin:
            with self._lock:
                self._last_error = "arecord not found; AES67 TX inactive."
            logger.warning(self._last_error)
            return False

        rate = dba_cfg.aes67_sample_rate
        encoding = dba_cfg.aes67_encoding
        channels = 2
        alsa_fmt = "S16_LE" if encoding == "L16" else "S32_LE"
        in_sample_bytes = 2 if encoding == "L16" else 4
        frames_per_pkt = max(1, round(rate * dba_cfg.aes67_ptime_ms / 1000.0))
        read_bytes = frames_per_pkt * channels * in_sample_bytes

        sdp = build_aes67_sdp(
            stream_name=stream_name,
            origin_ip=origin_ip,
            multicast_group=dba_cfg.aes67_multicast_group,
            port=dba_cfg.aes67_port,
            sample_rate=rate,
            channels=channels,
            encoding=encoding,
            ptime_ms=dba_cfg.aes67_ptime_ms,
            ptp_gm_id=ptp_gm_id or dba_cfg.ptp_gm_id,
            ptp_domain=ptp_cfg.domain,
        )

        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 32)
            # DSCP 34 (AF41) for AES67 audio -> TOS = 34 << 2 = 136
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, ptp_cfg.dscp_general << 2)
            except OSError:
                pass
            if origin_ip and origin_ip != "127.0.0.1":
                try:
                    sock.setsockopt(
                        socket.IPPROTO_IP,
                        socket.IP_MULTICAST_IF,
                        socket.inet_aton(origin_ip),
                    )
                except OSError:
                    pass
        except OSError as exc:
            with self._lock:
                self._last_error = f"AES67 TX socket error: {exc}"
            logger.warning(self._last_error)
            return False

        if use_tee:
            return self._start_tee(sock, dba_cfg, rate, frames_per_pkt, encoding, sdp, origin_ip, tee_socket)

        try:
            proc = subprocess.Popen(
                [
                    arecord_bin,
                    "-D",
                    capture_device,
                    "-f",
                    alsa_fmt,
                    "-r",
                    str(rate),
                    "-c",
                    str(channels),
                    "--period-time=4000",
                    "--buffer-time=16000",
                    "-t",
                    "raw",
                    "-q",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except Exception as exc:
            sock.close()
            with self._lock:
                self._last_error = f"arecord failed: {exc}"
            logger.warning(self._last_error)
            return False

        self._stop_event.clear()
        self.signal.reset()
        global _active_tx
        if not label:
            _active_tx = self
        with self._lock:
            self._source = f"arecord {capture_device}"
            self._sock = sock
            self._arecord_proc = proc
            self._last_sdp = sdp
            self._last_error = ""
            self._running = True
            self._packets_sent = 0
            self._bytes_sent = 0

        dest = (dba_cfg.aes67_multicast_group, dba_cfg.aes67_port)
        self._tx_thread = threading.Thread(
            target=self._tx_loop,
            args=(proc, sock, dest, rate, frames_per_pkt, read_bytes, in_sample_bytes, encoding),
            daemon=True,
            name="aes67-tx",
        )
        self._tx_thread.start()

        self._sap_thread = threading.Thread(
            target=self._sap_loop,
            args=(origin_ip, sdp),
            daemon=True,
            name="aes67-tx-sap",
        )
        self._sap_thread.start()
        logger.info(
            "AES67 TX started -> %s:%d (%d Hz, %s, %.2f ms ptime)",
            dest[0],
            dest[1],
            rate,
            encoding,
            dba_cfg.aes67_ptime_ms,
        )
        return True

    def _tx_loop(
        self,
        proc: subprocess.Popen,
        sock: socket.socket,
        dest: tuple[str, int],
        rate: int,
        frames_per_pkt: int,
        read_bytes: int,
        in_sample_bytes: int,
        encoding: str,
    ) -> None:
        assert proc.stdout is not None
        ts = ptp_rtp_timestamp(rate)
        while not self._stop_event.is_set():
            raw = proc.stdout.read(read_bytes)
            if not raw or len(raw) < read_bytes:
                if proc.poll() is not None:
                    err = ""
                    try:
                        err = (proc.stderr.read() or b"").decode("utf-8", "replace") if proc.stderr else ""
                    except Exception:
                        pass
                    msg = f"arecord exited (rc={proc.returncode}): {err.strip().replace(chr(10), ' | ')[:300] or 'no message'}"
                    with self._lock:
                        self._last_error = msg
                    logger.warning("AES67 TX: %s; nothing is sent until the sender is restarted.", msg)
                    break
                continue
            self.signal.feed(raw, in_sample_bytes)  # before encoding: TX dither is never silent
            payload = encode_pcm_to_aes67(raw, in_sample_bytes=in_sample_bytes, encoding=encoding)
            pkt = build_rtp_packet(
                payload_type=96,
                sequence=self._seq,
                timestamp=ts,
                ssrc=self._ssrc,
                payload=payload,
            )
            try:
                sock.sendto(pkt, dest)
                self._packets_sent += 1
                self._bytes_sent += len(pkt)
            except OSError:
                break
            self._seq = (self._seq + 1) & 0xFFFF
            ts = (ts + frames_per_pkt) & 0xFFFFFFFF

    def _start_tee(
        self,
        sock: socket.socket,
        dba_cfg: DBAConfig,
        rate: int,
        frames_per_pkt: int,
        encoding: str,
        sdp: str,
        origin_ip: str,
        tee_socket: str = "",
    ) -> bool:
        from app.audio.camilladsp import DBA_TEE_SOCKET

        path = tee_socket or str(DBA_TEE_SOCKET)
        log = _BusLog(logger, {"label": self._label}) if self._label else logger
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            rx = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            try:
                rx.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
            except OSError:
                pass
            rx.bind(path)
            os.chmod(path, 0o666)  # the tee sink runs inside CamillaDSP, started by each renderer's user
            rx.settimeout(0.25)
        except OSError as exc:
            sock.close()
            with self._lock:
                self._last_error = f"AES67 TX tee socket {path}: {exc}"
            logger.warning(self._last_error)
            return False
        self._stop_event.clear()
        self.signal.reset()
        global _active_tx
        if self._label:
            self.signal.hint = (
                f"No audio reaches the sender of the Multichannel output '{self._label}' ({path}). Check that the "
                "playing input is routed to it."
            )
        else:
            self.signal.hint = (
                "The sender receives the Master's post-DSP audio from the DAC tee (hydra_dba_out -> "
                f"{path}); no audio is arriving, so the rear DBA slave receives nothing. Check the "
                "'DBA Master tee' and 'AES67 TX tee' log lines."
            )
            _active_tx = self
        with self._lock:
            self._sock = sock
            self._tee_rx = rx
            self._tee_path = path
            self._source = f"tee {path}"
            self._last_sdp = sdp
            self._last_error = ""
            self._running = True
            self._packets_sent = 0
            self._bytes_sent = 0
            self._tee_stats = {"streams": 0, "datagrams": 0, "dropped_format": 0, "state": "waiting for audio"}
        dest = (dba_cfg.aes67_multicast_group, dba_cfg.aes67_port)
        self._tx_thread = threading.Thread(
            target=self._tee_loop,
            args=(rx, sock, dest, rate, frames_per_pkt, encoding),
            daemon=True,
            name="aes67-tx-tee",
        )
        self._tx_thread.start()
        self._sap_thread = threading.Thread(target=self._sap_loop, args=(origin_ip, sdp), daemon=True, name="aes67-tx-sap")
        self._sap_thread.start()
        log.info(
            "AES67 TX started -> %s:%d (%d Hz, %s, %.2f ms ptime), source: DAC tee via %s",
            dest[0],
            dest[1],
            rate,
            encoding,
            dba_cfg.aes67_ptime_ms,
            path,
        )
        return True

    def _front_dac(self) -> str:
        """The DAC that plays this box's own speakers."""
        if self._dac_device:
            return self._dac_device
        mc = multichannel_config()
        if mc is not None:
            return mc.multichannel.device_id
        cfg = dba_tee_config()
        return cfg.audio.device_id if cfg is not None else ""

    def _tee_loop(
        self,
        rx: socket.socket,
        sock: socket.socket,
        dest: tuple[str, int],
        rate: int,
        frames_per_pkt: int,
        encoding: str,
        clock=time.monotonic,
    ) -> None:
        """Receive the DAC copy from the tee sink and send it as RTP, re-stamping each new stream from PTP."""
        log = _BusLog(logger, {"label": self._label}) if self._label else logger
        pkt_bytes = frames_per_pkt * 2 * 4  # stereo S32_LE
        buf = bytearray()
        ts = 0
        streaming = False
        last_rx = 0.0
        warned_formats: set[tuple] = set()
        st: dict = {}
        next_stats = 0.0
        fresh_tee = False  # the next audio is frame 0 of a newly opened DAC
        lag = None  # {"t0", "next", "last"} while the tee lag can be measured

        def log_lag(now: float) -> None:
            device = self._front_dac()
            dac = read_dac_status(device) if device else None
            if dac is None or not dac.running or dac.rate != rate:
                return
            lag["samples"].append((lag["t0"] - clock()) * 1000.0 + dac.hw_ptr * 1000.0 / rate)
            if len(lag["samples"]) < 25:
                return
            ms = sorted(lag["samples"])[len(lag["samples"]) // 2]  # median: single readings jitter
            lag["samples"].clear()
            if not -500.0 < ms < 2000.0:
                return
            changed = lag["last"] is not None and abs(ms - lag["last"]) > 5.0 and now >= lag["said"] + 5.0
            if lag["last"] is None or changed or now >= lag["next"]:
                lag["said"] = now
                lag["next"] = now + TEE_STATS_EVERY_S
                lag["last"] = ms
                log.info(
                    "AES67 TX tee timing: the timestamps sent to the rear are %.1f ms behind the front DAC "
                    "(tee block %d frames; DAC period %d, buffer %d frames)",
                    ms,
                    st.get("block", 0),
                    dac.period_size,
                    dac.buffer_size,
                )

        # Fast tee: RTP timestamp = base + DAC frame position, for as long as the DAC keeps running.
        fast: dict = {"id": None, "base": 0, "next": 0, "device": "", "next_sr": 0.0, "ahead": None, "holes": 0}

        def report_front_dac() -> None:
            """Tell the rear when the front DAC plays which sample, and note how far ahead it is fed."""
            t1 = time.clock_gettime_ns(time.CLOCK_REALTIME)
            dac = read_dac_status(fast["device"])
            t2 = time.clock_gettime_ns(time.CLOCK_REALTIME)
            if dac is None or not dac.running or dac.rate != rate or not 0 < dac.played <= fast["next"]:
                return
            sr = build_sender_report(
                self._ssrc, fast["base"] + dac.played, (t1 + t2) // 2, self._packets_sent, self._bytes_sent
            )
            try:
                sock.sendto(sr, (dest[0], dest[1] + 1))
            except OSError:
                return
            ahead = (fast["next"] - dac.played) * 1000.0 / rate
            if clock() - st["t0"] > 1.0 and (fast["ahead"] is None or ahead < fast["ahead"] - 5.0):
                fast["ahead"] = ahead
                log.info(
                    "AES67 TX tee timing: the rear gets the audio %.0f ms before the front DAC plays it "
                    "(tee block %d frames; DAC period %d, buffer %d frames)",
                    ahead,
                    st.get("block", 0),
                    dac.period_size,
                    dac.buffer_size,
                )

        def end_stream(why: str) -> None:
            nonlocal streaming
            if not streaming:
                return
            streaming = False
            dur = clock() - st["t0"]
            cur_peak = self.signal.status().get("peak_dbfs")
            max_peak = st.get("max_peak_dbfs")
            if isinstance(cur_peak, (int, float)) and (max_peak is None or cur_peak > max_peak):
                max_peak = cur_peak
            log.info(
                "AES67 TX tee: audio stopped (%s) after %.1fs: %d packets, %.1fs of audio, largest gap between "
                "tee chunks %.0f ms, %d chunks, peak %s dBFS (session max %s dBFS)",
                why,
                dur,
                st["packets"],
                st["frames"] / rate,
                st["max_gap_s"] * 1000,
                st["datagrams"],
                cur_peak,
                f"{max_peak:.1f}" if isinstance(max_peak, (int, float)) else None,
            )
            if fast["holes"]:
                log.warning("AES67 TX tee: %d time(s) the sender was too slow and lost a block", fast["holes"])
                fast["holes"] = 0
            with self._lock:
                self._tee_stats["state"] = f"idle ({why})"
            buf.clear()

        while not self._stop_event.is_set():
            try:
                data = rx.recv(1 << 18)
            except TimeoutError:
                data = None
            except OSError as exc:
                if not self._stop_event.is_set():
                    log.warning("AES67 TX tee: receive failed: %s", exc)
                break
            now = clock()
            if data is None or not data:
                if streaming and now - last_rx > TEE_GAP_S:
                    end_stream("no tee audio")
                continue
            kind = data[:1]
            if kind == b"L":
                text = data[1:].decode("utf-8", "replace")
                log.info("AES67 TX tee: %s", text)
                if "tee open" in text:
                    fresh_tee, lag = True, None
                continue
            hdr = _FAST_HDR if kind == b"B" else _TEE_HDR
            if kind not in (b"A", b"B") or len(data) < 1 + hdr.size:
                continue
            in_rate, ch, bits, frame_bytes, *where = hdr.unpack_from(data, 1)
            pcm = data[1 + hdr.size :]
            with self._lock:
                self._tee_stats["datagrams"] += 1
                self._tee_stats["format"] = f"{in_rate} Hz {ch} ch {bits}-bit"
            if in_rate != rate:
                with self._lock:
                    self._tee_stats["dropped_format"] += 1
                key = (in_rate, ch, bits, frame_bytes)
                if key not in warned_formats:
                    warned_formats.add(key)
                    log.warning(
                        "AES67 TX tee: the DAC plays %d Hz but the AES67 link is %d Hz; this audio is NOT sent "
                        "(the Master DSP should resample to %d Hz).",
                        in_rate,
                        rate,
                        rate,
                    )
                continue
            try:
                s32 = tee_pcm_to_s32(pcm, ch, bits, frame_bytes)
            except ValueError as exc:
                key = ("bad", in_rate, ch, bits, frame_bytes)
                if key not in warned_formats:
                    warned_formats.add(key)
                    log.warning("AES67 TX tee: cannot use this audio: %s", exc)
                continue
            restarted = bool(where) and where[0] != fast["id"]
            if streaming and (restarted or now - last_rx > TEE_GAP_S):
                end_stream("the DAC was restarted" if restarted else f"gap of {(now - last_rx) * 1000:.0f} ms")
            if not streaming:
                streaming = True
                ts = ptp_rtp_timestamp(rate)
                buf.clear()
                if where:
                    if restarted:
                        fast.update(
                            id=where[0],
                            base=ts - where[1],
                            next=where[1],
                            device=self._front_dac(),
                            next_sr=0.0,
                            ahead=None,
                            holes=0,
                        )
                    ts = (fast["base"] + where[1]) & 0xFFFFFFFF
                    fast["next"] = where[1]
                lag = {"t0": now, "next": now + 1.0, "last": None, "said": now, "samples": []} if fresh_tee else None
                fresh_tee = False
                st = {
                    "t0": now,
                    "packets": 0,
                    "frames": 0,
                    "max_gap_s": 0.0,
                    "datagrams": 0,
                    "max_peak_dbfs": None,
                    "next_peak_check": now + 1.0,
                }
                next_stats = now + TEE_STATS_EVERY_S
                with self._lock:
                    self._tee_stats["streams"] += 1
                    self._tee_stats["state"] = "streaming"
                log.info(
                    "AES67 TX tee: audio started (%d Hz, %d ch, %d-bit from the DAC tee) -> %s:%d, RTP ts from PTP",
                    in_rate,
                    ch,
                    bits,
                    dest[0],
                    dest[1],
                )
            else:
                st["max_gap_s"] = max(st["max_gap_s"], now - last_rx)
            last_rx = now
            st["datagrams"] += 1
            st["block"] = len(s32) // 8
            if where:
                if where[1] != fast["next"]:  # copies were dropped: leave a hole, keep every other sample in place
                    fast["holes"] += 1
                    buf.clear()
                    ts = (fast["base"] + where[1]) & 0xFFFFFFFF
                fast["next"] = where[1] + len(s32) // 8
            buf += s32
            while len(buf) >= pkt_bytes:
                raw = bytes(buf[:pkt_bytes])
                del buf[:pkt_bytes]
                self.signal.feed(raw, 4)
                pkt = build_rtp_packet(
                    payload_type=96,
                    sequence=self._seq,
                    timestamp=ts,
                    ssrc=self._ssrc,
                    payload=encode_pcm_to_aes67(raw, in_sample_bytes=4, encoding=encoding),
                )
                try:
                    sock.sendto(pkt, dest)
                    self._packets_sent += 1
                    self._bytes_sent += len(pkt)
                    st["packets"] += 1
                except OSError as exc:
                    with self._lock:
                        self._last_error = f"send failed: {exc}"
                self._seq = (self._seq + 1) & 0xFFFF
                ts = (ts + frames_per_pkt) & 0xFFFFFFFF
                st["frames"] += frames_per_pkt
            if where and now >= fast["next_sr"]:
                fast["next_sr"] = now + SR_EVERY_S
                report_front_dac()
            if lag is not None and now >= lag["t0"] + 1.0:
                log_lag(now)
            if now >= st.get("next_peak_check", 0.0):
                st["next_peak_check"] = now + 1.0
                p = self.signal.status().get("peak_dbfs")
                if isinstance(p, (int, float)) and (st["max_peak_dbfs"] is None or p > st["max_peak_dbfs"]):
                    st["max_peak_dbfs"] = float(p)
            if now >= next_stats:
                next_stats = now + TEE_STATS_EVERY_S
                cur_peak = self.signal.status().get("peak_dbfs")
                max_peak = st.get("max_peak_dbfs")
                log.info(
                    "AES67 TX tee: streaming %.0fs: %d packets, %.1fs of audio, largest gap between tee chunks "
                    "%.0f ms, peak %s dBFS (session max %s dBFS)",
                    now - st["t0"],
                    st["packets"],
                    st["frames"] / rate,
                    st["max_gap_s"] * 1000,
                    cur_peak,
                    f"{max_peak:.1f}" if isinstance(max_peak, (int, float)) else None,
                )
        end_stream("sender stopped")

    def _sap_loop(self, origin_ip: str, sdp: str) -> None:
        try:
            sap_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sap_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 32)
            msg_hash = os.getpid() & 0xFFFF
            ip_bytes = socket.inet_aton(origin_ip if origin_ip else "127.0.0.1")
            hdr = struct.pack("!BBH4s", 0x20, 0x00, msg_hash, ip_bytes)
            sap_pkt = hdr + b"application/sdp\x00" + sdp.encode("utf-8")
            while not self._stop_event.is_set():
                try:
                    sap_sock.sendto(sap_pkt, (SAP_GROUP, SAP_PORT))
                except OSError:
                    pass
                self._stop_event.wait(5.0)
            sap_sock.close()
        except OSError:
            pass

    def stop(self) -> None:
        self._stop_event.set()
        if self._arecord_proc is not None and self._arecord_proc.poll() is None:
            try:
                self._arecord_proc.terminate()
                self._arecord_proc.wait(timeout=2)
            except Exception:
                try:
                    self._arecord_proc.kill()
                except Exception:
                    pass
        self._arecord_proc = None
        if self._tee_rx is not None:
            try:
                self._tee_rx.close()
            except OSError:
                pass
            self._tee_rx = None
        if self._tee_path:
            try:
                os.unlink(self._tee_path)
            except OSError:
                pass
            self._tee_path = ""
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        for t in (self._tx_thread, self._sap_thread):
            if t is not None and t.is_alive():
                t.join(timeout=1.5)
        self._tx_thread = None
        self._sap_thread = None
        global _active_tx
        if _active_tx is self:
            _active_tx = None
        if _bus_txs.get(self._label) is self:
            del _bus_txs[self._label]
        with self._lock:
            self._running = False

    def get_status(self) -> dict:
        with self._lock:
            return {
                "running": self._running,
                "packets_sent": self._packets_sent,
                "bytes_sent": self._bytes_sent,
                "sdp": self._last_sdp,
                "error": self._last_error,
                "source": self._source,
                "tee": dict(self._tee_stats) if self._tee_path else None,
                "signal": self.signal.status() if self._running else None,
            }
