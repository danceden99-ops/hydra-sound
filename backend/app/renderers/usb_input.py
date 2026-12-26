"""Analog Line, S/PDIF Digital, USB Audio & Audinate Dante AVIO input adapter.

Supports:
- Direct bit-perfect ALSA bypass (`arecord -> aplay`) when DSP is inactive.
- CamillaDSP 64-bit float routing (Room EQ / FIR / Software Volume / Resampling)
  when DSP is active.
- Optional simultaneous or standalone AES67 RTP multicast forwarding (+ SAP) to
  another Hydra Sound node on the LAN.
- Exclusive priority override lock on the StreamOrchestrator until explicitly
  released by Web GUI or IR command.
"""

from __future__ import annotations

import asyncio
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
from app.audio.alsa import (
    capture_channels,
    list_capture_devices,
    probe_capture_hw_params,
    select_capture_format_for_depth,
)
from app.audio.camilladsp import _default_camilla_config_path, multichannel_config
from app.audio.interfaces import (
    capture_channel,
    clock_restore,
    clock_to_input,
    input_jack,
    same_card,
)
from app.audio.multichannel import fixed_rate
from app.audio.pipeline import LOOPBACK_PLAYBACK_DEVICE
from app.config import HydraConfig
from app.renderers.aes67_tx import (
    SAP_GROUP,
    SAP_PORT,
    build_aes67_sdp,
    build_rtp_packet,
    encode_pcm_to_aes67,
    ptp_rtp_timestamp,
)
from app.renderers.base import RendererAdapter, RendererMetadata

logger = logging.getLogger(__name__)

_PROBE_TTL_S = 5.0

_CAMILLA_TO_ALSA_FMT = {
    "S16_LE": "S16_LE",
    "S24_3_LE": "S24_3LE",
    "S24_4_RJ_LE": "S24_LE",
    "S32_LE": "S32_LE",
}

_FMT_SAMPLE_BYTES = {
    "S16_LE": 2,
    "S24_3LE": 3,
    "S24_3_LE": 3,
    "S24_LE": 4,
    "S24_4_RJ_LE": 4,
    "S32_LE": 4,
}


def camilla_to_alsa_format(fmt: str) -> str:
    """Convert CamillaDSP format token to ALSA arecord/aplay format token."""
    return _CAMILLA_TO_ALSA_FMT.get(fmt, fmt)


def format_to_bit_depth(fmt: str) -> int:
    """Return nominal bit depth (16, 24, or 32) for an ALSA/Camilla format token."""
    if "16" in fmt:
        return 16
    if "24" in fmt:
        return 24
    return 32


def _encode_pcm_for_aes67(raw_le: bytes, in_sample_bytes: int, encoding: str) -> bytes:
    """Encode little-endian PCM (2/3/4 bytes/sample) to big-endian AES67 L16/L24."""
    if encoding == "L16" and in_sample_bytes > 2:
        # Down-truncate top 16 bits in big-endian order
        n_samples = len(raw_le) // in_sample_bytes
        out = bytearray(n_samples * 2)
        if in_sample_bytes == 3:
            out[0::2] = raw_le[2::3]
            out[1::2] = raw_le[1::3]
        else:
            out[0::2] = raw_le[3::4]
            out[1::2] = raw_le[2::4]
        return bytes(out)
    if encoding == "L24" and in_sample_bytes == 2:
        # Zero-pad 16-bit sample into top 16 bits of 24-bit big-endian
        n_samples = len(raw_le) // 2
        out = bytearray(n_samples * 3)
        out[0::3] = raw_le[1::2]
        out[1::3] = raw_le[0::2]
        return bytes(out)
    return encode_pcm_to_aes67(raw_le, in_sample_bytes=in_sample_bytes, encoding=encoding)



def _config_dir():
    return _default_camilla_config_path().parent


def first_channels(raw: bytes, sample_bytes: int, recorded: int, keep: int, first: int = 0) -> bytes:
    """Interleaved audio with ``recorded`` channels, reduced to ``keep`` of them from ``first``."""
    frames = np.frombuffer(raw, np.uint8).reshape(-1, recorded, sample_bytes)
    return frames[:, first : first + keep].tobytes()


class _CaptureRelay:
    """Single-owner `arecord` fan-out to optional `aplay` output and/or AES67 multicast TX."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._sap_thread: threading.Thread | None = None
        self._arecord_proc: subprocess.Popen | None = None
        self._aplay_proc: subprocess.Popen | None = None
        self._sock: socket.socket | None = None
        self._running = False
        self._packets_sent = 0
        self._bytes_sent = 0
        self._last_sdp = ""
        self._last_error = ""
        self._ssrc = random.randint(1, 0xFFFFFFFF)
        self._seq = 0

    def start(
        self,
        capture_device: str,
        rate: int,
        alsa_fmt: str,
        channels: int = 2,
        output_device: str | None = None,
        forward_aes67: bool = False,
        aes67_group: str = "239.69.20.1",
        aes67_port: int = 5004,
        aes67_encoding: str = "L24",
        aes67_ptime_ms: float = 1.0,
        aes67_stream_name: str = "Hydra Sound Input",
        origin_ip: str = "127.0.0.1",
        ptp_gm_id: str = "",
        ptp_domain: int = 0,
        capture_first: int = 0,
    ) -> tuple[bool, str]:
        self.stop()
        arecord_bin = shutil.which("arecord")
        if not arecord_bin:
            err = "arecord not found; cannot capture audio input."
            with self._lock:
                self._last_error = err
            return False, err

        aplay_bin = shutil.which("aplay") if output_device else None
        if output_device and not aplay_bin:
            err = "aplay not found; cannot route audio input to output."
            with self._lock:
                self._last_error = err
            return False, err

        sample_bytes = _FMT_SAMPLE_BYTES.get(alsa_fmt, 4)
        frames_per_pkt = max(1, round(rate * aes67_ptime_ms / 1000.0)) if forward_aes67 else max(256, rate // 100)
        # A many-channel interface is recorded whole; only its first inputs are passed on.
        recorded = max(channels, capture_channels(capture_device, rate))
        self._frame_shape = (recorded, channels, capture_first)
        read_bytes = frames_per_pkt * recorded * sample_bytes

        sock: socket.socket | None = None
        sdp = ""
        if forward_aes67:
            sdp = build_aes67_sdp(
                stream_name=aes67_stream_name or "Hydra Sound Input",
                origin_ip=origin_ip,
                multicast_group=aes67_group,
                port=aes67_port,
                sample_rate=rate,
                channels=channels,
                encoding=aes67_encoding,
                ptime_ms=aes67_ptime_ms,
                ptp_gm_id=ptp_gm_id,
                ptp_domain=ptp_domain,
            )
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 32)
                try:
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 34 << 2)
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
                err = f"AES67 TX socket error: {exc}"
                with self._lock:
                    self._last_error = err
                return False, err

        aplay_proc: subprocess.Popen | None = None
        if output_device and aplay_bin:
            try:
                aplay_proc = subprocess.Popen(
                    [
                        aplay_bin,
                        "-D",
                        output_device,
                        "-f",
                        alsa_fmt,
                        "-r",
                        str(rate),
                        "-c",
                        str(channels),
                        "-t",
                        "raw",
                        "-q",
                    ],
                    stdin=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    bufsize=0,
                )
            except Exception as exc:
                if sock:
                    sock.close()
                err = f"Failed to start aplay on {output_device}: {exc}"
                with self._lock:
                    self._last_error = err
                return False, err

        try:
            arecord_proc = subprocess.Popen(
                [
                    arecord_bin,
                    "-D",
                    capture_device,
                    "-f",
                    alsa_fmt,
                    "-r",
                    str(rate),
                    "-c",
                    str(recorded),
                    "--period-time=4000",
                    "--buffer-time=16000",
                    "-t",
                    "raw",
                    "-q",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        except Exception as exc:
            if aplay_proc and aplay_proc.poll() is None:
                aplay_proc.terminate()
            if sock:
                sock.close()
            err = f"Failed to start arecord on {capture_device}: {exc}"
            with self._lock:
                self._last_error = err
            return False, err

        self._stop_event.clear()
        with self._lock:
            self._arecord_proc = arecord_proc
            self._aplay_proc = aplay_proc
            self._sock = sock
            self._last_sdp = sdp
            self._last_error = ""
            self._packets_sent = 0
            self._bytes_sent = 0
            self._running = True

        dest = (aes67_group, aes67_port)
        self._thread = threading.Thread(
            target=self._relay_loop,
            args=(
                arecord_proc,
                aplay_proc,
                sock,
                dest,
                rate,
                frames_per_pkt,
                read_bytes,
                sample_bytes,
                aes67_encoding,
            ),
            daemon=True,
            name="input-capture-relay",
        )
        self._thread.start()

        if forward_aes67 and sock is not None:
            self._sap_thread = threading.Thread(
                target=self._sap_loop,
                args=(origin_ip, sdp),
                daemon=True,
                name="input-aes67-sap",
            )
            self._sap_thread.start()
        return True, ""

    def _relay_loop(
        self,
        arecord_proc: subprocess.Popen,
        aplay_proc: subprocess.Popen | None,
        sock: socket.socket | None,
        dest: tuple[str, int],
        rate: int,
        frames_per_pkt: int,
        read_bytes: int,
        sample_bytes: int,
        aes67_encoding: str,
    ) -> None:
        assert arecord_proc.stdout is not None
        ts = ptp_rtp_timestamp(rate)
        pending = b""
        recorded, channels, first = self._frame_shape
        while not self._stop_event.is_set():
            chunk = arecord_proc.stdout.read(read_bytes - len(pending))
            if not chunk:
                if arecord_proc.poll() is not None:
                    break
                continue
            pending += chunk  # a pipe can hand over part of a block: keep it, or the channels would shift
            if len(pending) < read_bytes:
                continue
            raw, pending = pending, b""
            if recorded != channels:
                raw = first_channels(raw, sample_bytes, recorded, channels, first)
            if aplay_proc is not None and aplay_proc.stdin is not None:
                try:
                    aplay_proc.stdin.write(raw)
                except OSError:
                    break
            if sock is not None:
                try:
                    payload = _encode_pcm_for_aes67(raw, sample_bytes, aes67_encoding)
                    pkt = build_rtp_packet(
                        payload_type=96,
                        sequence=self._seq,
                        timestamp=ts,
                        ssrc=self._ssrc,
                        payload=payload,
                    )
                    sock.sendto(pkt, dest)
                    self._packets_sent += 1
                    self._bytes_sent += len(pkt)
                    self._seq = (self._seq + 1) & 0xFFFF
                    ts = (ts + frames_per_pkt) & 0xFFFFFFFF
                except OSError:
                    break

    def _sap_loop(self, origin_ip: str, sdp: str) -> None:
        try:
            sap_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sap_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 32)
            msg_hash = (os.getpid() + 17) & 0xFFFF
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
        for proc in (self._arecord_proc, self._aplay_proc):
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        self._arecord_proc = None
        self._aplay_proc = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        for t in (self._thread, self._sap_thread):
            if t is not None and t.is_alive():
                t.join(timeout=1.5)
        self._thread = None
        self._sap_thread = None
        with self._lock:
            self._running = False

    def get_status(self) -> dict[str, object]:
        with self._lock:
            return {
                "running": self._running,
                "packets_sent": self._packets_sent,
                "bytes_sent": self._bytes_sent,
                "sdp": self._last_sdp,
                "error": self._last_error,
            }


class USBInputRenderer(RendererAdapter):
    """Routes Analog Line, S/PDIF Digital, USB, or Dante AVIO input to output and/or AES67 TX."""

    meta = RendererMetadata(
        id="usb_input",
        display_name="Line / S/PDIF / USB In",
        binary_name="camilladsp",
        github_repo="",
        update_script="",
        quality_note=(
            "Analog Line, S/PDIF Digital, USB Audio, or Dante AVIO capture input. "
            "Supports bit-perfect bypass, CamillaDSP Room EQ/FIR routing, and AES67 forwarding."
        ),
        builtin=True,
    )

    def __init__(self) -> None:
        super().__init__()
        self.active_routing: bool = False
        self.active_mode: str = ""  # "bypass" | "dsp_bridge" | "relay_bypass" | "relay_dsp" | "aes67_only"
        self.active_input_type: str = "analog"
        self.active_capture_device: str = ""
        self.active_capture_rate: int = 48000
        self.active_capture_format: str = "S32_LE"
        self.active_aes67_forward: bool = False
        self._relay = _CaptureRelay()
        self._hw_cache: tuple[float, dict | None] | None = None

    def is_enabled(self, cfg: HydraConfig) -> bool:
        return cfg.renderers.usb_input.enabled

    def build_command(self, cfg: HydraConfig, alsa_device: str) -> list[str]:
        return []

    def is_running(self) -> bool:
        return bool(self._last_cfg is not None and self.is_enabled(self._last_cfg))

    def _probe_hardware(self, cfg: HydraConfig, force: bool = False) -> dict | None:
        """Return matching capture device dict if attached, else None (cached briefly)."""
        now = time.monotonic()
        if not force and self._hw_cache and (now - self._hw_cache[0]) < _PROBE_TTL_S:
            return self._hw_cache[1]
        uc = cfg.renderers.usb_input
        devices = list_capture_devices()
        matched = None
        if uc.usb_serial:
            matched = next((d for d in devices if d.get("usb_serial") == uc.usb_serial), None)
        if matched is None and uc.device_id:
            matched = next(
                (
                    d
                    for d in devices
                    if d.get("alsa_device") == uc.device_id or d.get("id") == uc.device_id
                ),
                None,
            )
        if matched is None and not uc.device_id:
            # Auto-detect prefers Dante AVIO, then S/PDIF, then first available capture device
            matched = (
                next((d for d in devices if d.get("is_dante_avio")), None)
                or next((d for d in devices if d.get("input_kind") == "spdif"), None)
                or (devices[0] if devices else None)
            )
        self._hw_cache = (now, matched)
        return matched

    def _refresh_idle_status(self, cfg: HydraConfig, force: bool = False) -> dict | None:
        matched = self._probe_hardware(cfg, force=force)
        if not self.is_enabled(cfg):
            self.connection_status = "disabled"
            self.connection_detail = "Disabled"
            return matched
        if self.active_routing:
            return matched
        if matched is not None:
            label = matched.get("model_name") or matched.get("name") or "Audio Input"
            self.connection_status = "advertising"
            self.connection_detail = f"Ready ({label})"
        else:
            self.connection_status = "not_installed"
            self.connection_detail = "No audio capture hardware detected"
        return matched

    def start(self, cfg: HydraConfig, alsa_device: str) -> bool:
        self._stopping = False
        self._last_cfg = cfg
        self._last_alsa_device = alsa_device
        if not self.active_routing:
            clock_restore(_config_dir())  # Hydra stopped while an interface followed a digital input
        if not self.is_enabled(cfg):
            self._relay.stop()
            self.active_routing = False
            self.connection_status = "disabled"
            self.connection_detail = "Disabled"
            return False
        if self.active_routing:
            self.connection_status = "connected"
            self.connection_detail = (
                f"Routing {self.active_capture_device} ({self.active_capture_rate} Hz)"
            )
        else:
            self._refresh_idle_status(cfg, force=True)
        return True

    def stop(self) -> None:
        self._stopping = True
        self._relay.stop()
        self.active_routing = False
        self.active_mode = ""
        self.active_aes67_forward = False
        self.connection_status = "stopped"
        self.connection_detail = "Stopped"

    def get_installed_version(self) -> str | None:
        return "built in (Analog Line / S/PDIF / USB / Dante AVIO input)"

    @staticmethod
    def _effective_input_type(cfg: HydraConfig, matched: dict | None) -> str:
        port = cfg.renderers.usb_input.input_port
        if port:
            return "spdif" if port.startswith("spdif") else "analog"
        req = cfg.renderers.usb_input.input_type
        if req in ("analog", "spdif"):
            return req
        if matched is not None and matched.get("input_kind") == "spdif":
            return "spdif"
        return "analog"

    @staticmethod
    def resolve_capture_target(cfg: HydraConfig) -> tuple[str, str, int, str]:
        """Return (alsa_device, label, sample_rate, camilla_format) for the configured input."""
        uc = cfg.renderers.usb_input
        devices = list_capture_devices()
        matched = None
        if uc.usb_serial:
            matched = next((d for d in devices if d.get("usb_serial") == uc.usb_serial), None)
        if matched is None and uc.device_id:
            matched = next(
                (
                    d
                    for d in devices
                    if d.get("alsa_device") == uc.device_id or d.get("id") == uc.device_id
                ),
                None,
            )
        if matched is None and not uc.device_id:
            matched = (
                next((d for d in devices if d.get("is_dante_avio")), None)
                or next((d for d in devices if d.get("input_kind") == "spdif"), None)
                or (devices[0] if devices else None)
            )

        if matched is not None:
            dev_id = str(matched["alsa_device"])
            label = str(matched.get("model_name") or uc.device_name or "Audio Input")
            eff_type = USBInputRenderer._effective_input_type(cfg, matched)
            supported_formats: list[str] = list(matched.get("formats") or [])
            supported_rates: list[int] = list(matched.get("sample_rates") or [])

            if eff_type == "spdif" and not uc.input_port:
                # Keep S/PDIF in its native rate and bit depth when detectable.
                hw = probe_capture_hw_params(dev_id)
                rate = int(hw.rate or matched.get("preferred_rate") or uc.sample_rate or 48000)
                if hw.format:
                    fmt = "S24_3_LE" if hw.format == "S24_3LE" else ("S24_4_RJ_LE" if hw.format == "S24_LE" else hw.format)
                else:
                    fmt = str(matched.get("preferred_format") or "S24_3_LE")
                return dev_id, label, rate, fmt

            # Analog / Line-In: honor user-selected sample rate & bit depth up to hardware limits.
            rate = int(uc.sample_rate or matched.get("preferred_rate") or 48000)
            mc = multichannel_config()
            if mc is not None and same_card(dev_id, mc.multichannel.device_id):
                rate = fixed_rate(mc) or rate  # one interface has one clock: it records at the rate it plays
            if supported_rates and rate not in supported_rates:
                # Pick nearest supported rate <= requested, else lowest supported
                lower = [r for r in supported_rates if r <= rate]
                rate = max(lower) if lower else min(supported_rates)
            fmt = select_capture_format_for_depth(supported_formats, int(uc.bit_depth or 24))
            return dev_id, label, rate, fmt

        dev_id = uc.device_id or "hw:CARD=AVIOUSB,DEV=0"
        label = uc.device_name or "Line / S/PDIF / USB Input"
        fallback_fmt = {16: "S16_LE", 24: "S24_3_LE", 32: "S32_LE"}.get(int(uc.bit_depth or 24), "S24_3_LE")
        return dev_id, label, int(uc.sample_rate or 48000), fallback_fmt

    async def activate_routing(
        self,
        cfg: HydraConfig,
        orchestrator,
        origin_ip: str = "127.0.0.1",
        ptp_gm_id: str = "",
        priority: bool = True,
    ) -> dict[str, object]:
        try:
            return await self._activate_routing(cfg, orchestrator, origin_ip, ptp_gm_id, priority)
        finally:
            await self._profile_settled(cfg, orchestrator)

    async def _profile_settled(self, cfg: HydraConfig, orchestrator) -> None:
        """Tell the DSP profiles the input is selected or released, so they can fade back in."""
        if getattr(orchestrator, "profile_hook", None) is not None:
            await orchestrator.profile_hook("settled", None, cfg)

    async def _activate_routing(
        self,
        cfg: HydraConfig,
        orchestrator,
        origin_ip: str,
        ptp_gm_id: str,
        priority: bool,
    ) -> dict[str, object]:
        """Force-preempt streaming renderers and route Line/S/PDIF/USB input to output and/or AES67."""
        uc = cfg.renderers.usb_input
        if locked := getattr(orchestrator, "locked_by", ""):
            return {"ok": False, "error": locked}
        if not self.is_enabled(cfg):
            return {"ok": False, "error": "Line / S/PDIF / USB input is disabled in Services."}
        if not uc.route_to_output and not uc.forward_aes67:
            return {
                "ok": False,
                "error": "Enable 'Route to Output' and/or 'Forward via AES67' in Services.",
            }
        if self.active_routing:
            return {
                "ok": True,
                "routing": True,
                "mode": self.active_mode,
                "device": self.active_capture_device,
                "priority_locked": orchestrator.input_priority_locked,
            }

        matched = self._probe_hardware(cfg, force=True)
        if matched is None:
            self._refresh_idle_status(cfg, force=False)
            return {
                "ok": False,
                "error": "No recognized audio capture hardware detected.",
            }

        cap_dev, label, rate, cam_fmt = self.resolve_capture_target(cfg)
        alsa_fmt = camilla_to_alsa_format(cam_fmt)
        eff_type = self._effective_input_type(cfg, matched)
        bit_depth = format_to_bit_depth(cam_fmt)
        needs_dsp = orchestrator.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
        kind_label = (
            "S/PDIF Digital In"
            if eff_type == "spdif"
            else ("Dante AVIO USB" if matched.get("is_dante_avio") else "Analog Line / USB In")
        )

        # Force-preempt any playing streaming renderer and lock priority until released.
        ev_res = await orchestrator.handle_renderer_event(
            source="usb_input",
            event="play",
            cfg=cfg,
            title=label,
            artist=f"{kind_label} (Priority Active)",
            incoming_format=kind_label,
            incoming_rate=rate,
            incoming_bit_depth=bit_depth,
            priority=priority,
        )
        if not ev_res.get("accepted"):
            return {
                "ok": False,
                "error": f"Output busy (locked by {ev_res.get('active_source') or 'another source'}).",
            }

        if getattr(orchestrator, "profile_hook", None) is not None:
            # DSP profiles: the input type decides the profile (e.g. S/PDIF from the AVR = Home Theater).
            cfg = await orchestrator.profile_hook("input", eff_type, cfg)
            uc = cfg.renderers.usb_input
            needs_dsp = orchestrator.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
            cap_dev, label, rate, cam_fmt = self.resolve_capture_target(cfg)  # the profile can change the rate
            alsa_fmt = camilla_to_alsa_format(cam_fmt)

        # A known interface: which of its channels to play, and for a digital input, whose clock to follow.
        jack = input_jack(cap_dev, uc.input_port) if uc.input_port else None
        first = 0
        if jack is not None:
            error = await asyncio.to_thread(clock_to_input, cap_dev, jack, _config_dir())
            if error:
                await self._give_up(cfg, orchestrator)
                return {"ok": False, "error": error}
            first = await asyncio.to_thread(capture_channel, cap_dev, jack)
        pick = {"capture_first": first} if first else {}

        mode = ""
        if uc.route_to_output and not uc.forward_aes67:
            if needs_dsp:
                ok = orchestrator.pipeline.start_usb_bridge(
                    cfg.audio,
                    cfg.volume,
                    capture_device=cap_dev,
                    capture_rate=rate,
                    capture_format=cam_fmt,
                    eq_cfg=cfg.eq,
                    **pick,
                )
                if not ok:
                    await self._give_up(cfg, orchestrator)
                    return {"ok": False, "error": "Failed to start CamillaDSP capture bridge."}
                mode = "dsp_bridge"
            else:
                orchestrator.pipeline.camilla.stop()
                ok, err = self._relay.start(
                    capture_device=cap_dev,
                    rate=rate,
                    alsa_fmt=alsa_fmt,
                    channels=2,
                    output_device=cfg.audio.device_id,
                    forward_aes67=False,
                    **pick,
                )
                if not ok:
                    await self._give_up(cfg, orchestrator)
                    return {"ok": False, "error": err or "Failed to start bit-perfect input bypass."}
                mode = "bypass"
        elif uc.forward_aes67 and not uc.route_to_output:
            ok, err = self._relay.start(
                capture_device=cap_dev,
                rate=rate,
                alsa_fmt=alsa_fmt,
                channels=2,
                output_device=None,
                forward_aes67=True,
                aes67_group=uc.aes67_multicast_group,
                aes67_port=uc.aes67_port,
                aes67_encoding=uc.aes67_encoding,
                aes67_ptime_ms=uc.aes67_ptime_ms,
                aes67_stream_name=uc.aes67_stream_name,
                origin_ip=origin_ip,
                ptp_gm_id=ptp_gm_id,
                ptp_domain=cfg.ptp.domain,
                **pick,
            )
            if not ok:
                await self._give_up(cfg, orchestrator)
                return {"ok": False, "error": err or "Failed to start AES67 input forwarding."}
            mode = "aes67_only"
        else:
            # Both route_to_output AND forward_aes67 enabled -> single arecord fan-out
            if needs_dsp:
                orchestrator.pipeline.camilla.start(
                    cfg.audio, cfg.volume, capture_rate=rate, eq_cfg=cfg.eq, input_id="input_b"
                )
                out_dev = LOOPBACK_PLAYBACK_DEVICE
                mode = "relay_dsp"
            else:
                orchestrator.pipeline.camilla.stop()
                out_dev = cfg.audio.device_id
                mode = "relay_bypass"
            ok, err = self._relay.start(
                capture_device=cap_dev,
                rate=rate,
                alsa_fmt=alsa_fmt,
                channels=2,
                output_device=out_dev,
                forward_aes67=True,
                aes67_group=uc.aes67_multicast_group,
                aes67_port=uc.aes67_port,
                aes67_encoding=uc.aes67_encoding,
                aes67_ptime_ms=uc.aes67_ptime_ms,
                aes67_stream_name=uc.aes67_stream_name,
                origin_ip=origin_ip,
                ptp_gm_id=ptp_gm_id,
                ptp_domain=cfg.ptp.domain,
                **pick,
            )
            if not ok:
                if needs_dsp:
                    orchestrator.pipeline.apply(cfg.audio, cfg.volume, capture_rate=rate, eq_cfg=cfg.eq)
                await self._give_up(cfg, orchestrator)
                return {"ok": False, "error": err or "Failed to start input output+AES67 relay."}

        self.active_routing = True
        self.active_mode = mode
        self.active_input_type = eff_type
        self.active_capture_device = cap_dev
        self.active_capture_rate = rate
        self.active_capture_format = cam_fmt
        self.active_aes67_forward = bool(uc.forward_aes67)
        self.connection_status = "connected"
        self.connection_detail = f"Active ({mode}, {rate} Hz, {bit_depth}-bit)"
        logger.info(
            "[usb_input] state: routing (%s, type=%s, port=%s, mode=%s, device=%s, %d Hz, %s, aes67=%s, priority_lock=%s)",
            label,
            eff_type,
            uc.input_port or "-",
            mode,
            cap_dev,
            rate,
            cam_fmt,
            uc.forward_aes67,
            orchestrator.input_priority_locked,
        )
        if orchestrator._on_pipeline_restarted:
            await orchestrator._on_pipeline_restarted(cfg)
        orchestrator.refresh_outgoing_format(cfg)
        return {
            "ok": True,
            "routing": True,
            "mode": mode,
            "input_type": eff_type,
            "device": cap_dev,
            "label": label,
            "sample_rate": rate,
            "bit_depth": bit_depth,
            "format": cam_fmt,
            "aes67_forward": bool(uc.forward_aes67),
            "priority_locked": orchestrator.input_priority_locked,
        }

    async def _give_up(self, cfg: HydraConfig, orchestrator) -> None:
        await asyncio.to_thread(clock_restore, _config_dir())
        await orchestrator.handle_renderer_event(source="usb_input", event="stop", cfg=cfg)

    async def deactivate_routing(self, cfg: HydraConfig, orchestrator) -> dict[str, object]:
        """Stop input capture/relay/AES67 TX and release the priority lock back to streaming."""
        try:
            return await self._deactivate_routing(cfg, orchestrator)
        finally:
            await self._profile_settled(cfg, orchestrator)

    async def _deactivate_routing(self, cfg: HydraConfig, orchestrator) -> dict[str, object]:
        was_active = self.active_routing
        if was_active and getattr(orchestrator, "profile_hook", None) is not None:
            cfg = await orchestrator.profile_hook("release", None, cfg)  # back to the default profile
        self._relay.stop()
        await asyncio.to_thread(clock_restore, _config_dir())
        self.active_routing = False
        self.active_mode = ""
        self.active_aes67_forward = False
        if was_active:
            logger.info("[usb_input] state: released back to streaming (device=%s)", self.active_capture_device)
        orchestrator.pipeline.stop_usb_bridge(
            cfg.audio,
            cfg.volume,
            capture_rate=orchestrator._active_capture_rate,
            eq_cfg=cfg.eq,
        )
        if orchestrator._on_pipeline_restarted:
            await orchestrator._on_pipeline_restarted(cfg)
        orchestrator.input_priority_locked = False
        if orchestrator.stream.active_source == "usb_input":
            await orchestrator.handle_renderer_event(source="usb_input", event="stop", cfg=cfg)
        if self.is_enabled(cfg):
            self._refresh_idle_status(cfg, force=True)
        return {"ok": True, "routing": False, "priority_locked": False}

    def get_status(self, cfg: HydraConfig) -> dict[str, object]:
        matched = self._refresh_idle_status(cfg) if self.is_enabled(cfg) else None
        relay_st = self._relay.get_status()
        uc = cfg.renderers.usb_input
        return {
            "enabled": self.is_enabled(cfg),
            "input_type": self.active_input_type if self.active_routing else self._effective_input_type(cfg, matched),
            "hardware_present": matched is not None,
            "detected_device": (
                matched.get("model_name") or matched.get("name") if matched else None
            ),
            "detected_kind": matched.get("input_kind") if matched else None,
            "routing": self.active_routing,
            "mode": self.active_mode,
            "route_to_output": uc.route_to_output,
            "aes67_forward": self.active_aes67_forward if self.active_routing else uc.forward_aes67,
            "aes67_tx": relay_st if self.active_aes67_forward else None,
            "capture_device": self.active_capture_device or uc.device_id,
            "sample_rate": self.active_capture_rate if self.active_routing else uc.sample_rate,
            "bit_depth": format_to_bit_depth(self.active_capture_format) if self.active_routing else uc.bit_depth,
            "format": self.active_capture_format if self.active_routing else None,
        }
