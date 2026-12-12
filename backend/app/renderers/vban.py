"""VBAN network audio receiver (VB-Audio protocol) built into Hydra Sound.

Protocol reference: https://github.com/quiniouben/vban (VBAN audio sub-protocol, PCM).
This is a native implementation rather than a wrapper around ``vban_receptor``:
Hydra needs to see when a stream starts/stops (stream lock, Now Playing, DSP sample
rate), to release the DAC when the sender goes quiet, and to accept any sender/stream
name - none of which the stock receiver exposes.

The shared audio path (jitter buffer, ``aplay`` player, stream lock) lives in
``app.renderers.netaudio``; this module adds VBAN packet handling and loss detection.
"""

from __future__ import annotations

import socket

from app.audio.vban import (
    REVIEWED_UPSTREAM_VERSION,
    UPSTREAM_REPO,
    VBANPacket,
    convert_payload,
    counter_gap,
    parse_packet,
)
from app.config import HydraConfig, VBANConfig
from app.renderers.base import RendererMetadata
from app.renderers.netaudio import (
    MAX_LOSS_FILL_PACKETS,
    SAME_COUNTER_LIMIT,
    NetworkAudioRenderer,
)

_SOURCE_BITS = {0: 8, 1: 16, 2: 24, 3: 32, 4: 32, 5: 64}


class VBANRenderer(NetworkAudioRenderer):
    SOURCE = "vban"
    LABEL = "VBAN"
    meta = RendererMetadata(
        id="vban",
        display_name="VBAN",
        binary_name="aplay",
        github_repo=UPSTREAM_REPO,
        update_script="",
        quality_note=(
            "Network PCM from VB-Audio apps (Voicemeeter, VBAN emitters). "
            "Uncompressed 8-32-bit integer or float; no sample-rate lock to the sender."
        ),
        builtin=True,
    )

    reviewed_upstream = REVIEWED_UPSTREAM_VERSION

    def get_installed_version(self) -> str | None:
        return f"built in (VBAN protocol, reviewed against upstream {self.reviewed_upstream})"

    # ------------------------------------------------------------------
    # NetworkAudioRenderer hooks
    # ------------------------------------------------------------------

    def _rcfg(self, cfg: HydraConfig) -> VBANConfig:
        return cfg.renderers.vban

    def _open_socket(self, cfg: HydraConfig) -> tuple[socket.socket, str]:
        vc = cfg.renderers.vban
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
            except OSError:
                pass
            sock.bind(("", vc.port))
            sock.settimeout(0.25)
        except OSError as exc:
            sock.close()
            raise OSError(exc.errno, f"UDP {vc.port}: {exc.strerror or exc}") from exc
        return sock, f"Listening on UDP {vc.port} for stream '{vc.stream_name or '*'}'"

    def _reset_protocol_state(self) -> None:
        self._expected: int | None = None
        self._last_counter = -1
        self._same_run = 0
        self._seq_valid = True
        self._other_stream = ""

    def _handle_datagram(
        self, data: bytes, sender: str, now: float, cfg: HydraConfig, alsa_device: str
    ) -> None:
        vc = cfg.renderers.vban
        if vc.sender_ip and sender != vc.sender_ip:
            return
        pkt = parse_packet(data)
        if pkt is None:
            return
        if vc.stream_name and pkt.stream_name != vc.stream_name:
            if pkt.stream_name != self._other_stream and not self._active:
                self._other_stream = pkt.stream_name
                self.connection_detail = (
                    f"{self._idle_detail} - ignoring stream '{pkt.stream_name}' from {sender}"
                )
            return
        if self._accept_packet(pkt, sender, now, cfg, alsa_device):
            self._feed(pkt)

    def _feed(self, pkt: VBANPacket) -> None:
        session = self._session
        if session is None:
            return
        if self._expected is not None and self._seq_valid:
            if pkt.counter == self._last_counter:
                # One repeat is a network duplicate. Several in a row mean the sender does
                # not count frames at all: stop tracking loss/ordering for this stream.
                self._same_run += 1
                if self._same_run < SAME_COUNTER_LIMIT:
                    return
                self._seq_valid = False
            else:
                self._same_run = 0
                gap = counter_gap(self._expected, pkt.counter)
                if -MAX_LOSS_FILL_PACKETS < gap < 0:
                    return  # late / reordered packet: its slot was already played
                if 0 < gap <= MAX_LOSS_FILL_PACKETS:
                    self.packets_lost += gap
                    session.feed_silence(gap * pkt.frames)  # keep timing across the loss
                # gap == 0: in order. Bigger jumps (sender restarted): resync, no fill.
        self._last_counter = pkt.counter
        self._expected = (pkt.counter + 1) & 0xFFFFFFFF
        session.feed(convert_payload(pkt))

    def _format_fields(self, pkt: VBANPacket, event: str, sender: str = "") -> dict:
        fields = {
            "event": event,
            "incoming_format": "VBAN",
            "incoming_rate": pkt.sample_rate,
            "incoming_bit_depth": _SOURCE_BITS[pkt.bit_format],
        }
        if sender:
            fields["title"] = f"VBAN stream '{pkt.stream_name}'"
            fields["artist"] = sender
        return fields

    def _describe(self, pkt: VBANPacket, sender: str) -> str:
        return (
            f"Receiving '{pkt.stream_name}' from {sender}: {pkt.sample_rate / 1000:g} kHz, "
            f"{pkt.format_label}, {pkt.channels} ch"
        )
