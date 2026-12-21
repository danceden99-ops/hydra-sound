#!/usr/bin/env python3
"""DBA Master tee sink: the ALSA ``file`` plugin pipes a copy of the DAC stream into this script.

asound.conf (written by Hydra Sound, see ``render_dba_tee_pcm``)::

    pcm.hydra_dba_out_tee { type file  slave.pcm "<DAC>"  format "wav"
                            file "|exec python3 -I -S <this file> <socket>" }

alsa-lib starts this script when CamillaDSP opens the tee and writes every frame that goes to
the DAC into our stdin (a WAV header first, then raw PCM). We forward it, in whole frames, to the
AES67 sender's Unix datagram socket.

Rules, because the DAC stream waits on our stdin:
* never block: the socket is non-blocking; when the sender is absent or busy the chunk is dropped
  (and counted), the DAC keeps playing;
* never die before stdin closes: any error is reported and we keep draining stdin, because a closed
  pipe would turn into a write error inside CamillaDSP and stop the music.

Messages to the socket (first byte = type):
* ``A`` + struct ``<IHHH`` (rate, channels, bits, frame_bytes) + PCM bytes (whole frames)
* ``L`` + UTF-8 text: one log line for the sender to log (start, end, problems)
Only the standard library is used, and nothing is imported that is not needed, so it starts fast.
"""

from __future__ import annotations

import collections
import os
import select
import socket
import struct
import sys
import time

CHUNK_FRAMES = 4096  # at most ~43 ms at 96 kHz per datagram (a Unix datagram queue holds only ~10)
BACKLOG_S = 1.0  # when the sender is briefly busy, hold up to this much audio and retry
_FMT = struct.Struct("<IHHH")


def parse_wav_header(buf: bytes) -> tuple[int, int, int, int, int] | None:
    """Return (rate, channels, bits, frame_bytes, header_len) once a full header is in ``buf``.

    alsa-lib writes the plain 44-byte PCM header (RIFF, 16-byte fmt chunk, data chunk). A longer
    header from another writer is walked chunk by chunk until ``data``.
    """
    if len(buf) < 12:
        return None
    if buf[:4] != b"RIFF" or buf[8:12] != b"WAVE":
        raise ValueError("stream does not start with a RIFF/WAVE header")
    pos = 12
    fmt = None
    while True:
        if len(buf) < pos + 8:
            return None
        cid, size = buf[pos : pos + 4], struct.unpack_from("<I", buf, pos + 4)[0]
        body = pos + 8
        if cid == b"data":
            if fmt is None:
                raise ValueError("WAV data chunk before fmt chunk")
            return (*fmt, body)
        if len(buf) < body + size:
            return None
        if cid == b"fmt ":
            _tag, ch, rate, _bps, align, bits = struct.unpack_from("<HHIIHH", buf, body)
            fmt = (rate, ch, bits, align)
        pos = body + size + (size & 1)


class Sink:
    def __init__(self, sock_path: str) -> None:
        self.sock_path = sock_path
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        self.sent_bytes = 0
        self.dropped_bytes = 0
        self.drop_events = 0
        self.last_drop_reason = ""

    def send(self, msg: bytes) -> bool:
        try:
            self.sock.sendto(msg, self.sock_path)
            return True
        except (BlockingIOError, FileNotFoundError, ConnectionRefusedError, OSError) as exc:
            self.last_drop_reason = type(exc).__name__
            return False

    def log(self, text: str) -> None:
        line = f"hydra-dba-tee[{os.getpid()}]: {text}"
        if not self.send(b"L" + line.encode("utf-8", "replace")[:2000]):
            try:
                sys.stderr.write(line + "\n")
                sys.stderr.flush()
            except Exception:
                pass


def flush(sink: Sink, backlog: collections.deque, prefix: bytes) -> None:
    """Send queued chunks in order until the sender's queue is full."""
    while backlog:
        if not sink.send(prefix + backlog[0]):
            return
        sink.sent_bytes += len(backlog.popleft())


def run(sock_path: str, stdin_fd: int = 0) -> int:
    sink = Sink(sock_path)
    t0 = time.monotonic()
    buf = bytearray()
    header = None
    frame_bytes = 0
    prefix = b""
    total_in = 0
    broken = ""
    backlog: collections.deque[bytes] = collections.deque()
    while True:
        if backlog and not broken:
            # Audio is waiting for the sender: wake up soon to retry, but read stdin as it comes.
            ready, _, _ = select.select([stdin_fd], [], [], 0.005)
            if not ready:
                flush(sink, backlog, prefix)
                continue
        try:
            data = os.read(stdin_fd, 65536)
        except InterruptedError:
            continue
        except OSError as exc:
            broken = broken or f"stdin read failed: {exc}"
            break
        if not data:
            break
        total_in += len(data)
        if broken:
            continue  # keep draining so the writer never sees a closed pipe
        try:
            buf += data
            if header is None:
                header = parse_wav_header(bytes(buf[:4096]))
                if header is None:
                    if len(buf) > 4096:
                        raise ValueError("no WAV data chunk in the first 4 KB")
                    continue
                rate, ch, bits, frame_bytes, hlen = header
                if frame_bytes <= 0 or ch <= 0:
                    raise ValueError(f"bad WAV format: {ch} ch, {frame_bytes} B/frame")
                del buf[:hlen]
                prefix = b"A" + _FMT.pack(rate, ch, bits, frame_bytes)
                sink.log(
                    f"tee open: {rate} Hz, {ch} ch, {bits}-bit ({frame_bytes} B/frame) -> {sock_path}"
                )
            step = CHUNK_FRAMES * frame_bytes
            whole = len(buf) - len(buf) % frame_bytes
            for pos in range(0, whole, step):
                backlog.append(bytes(buf[pos : min(pos + step, whole)]))
            del buf[:whole]
            limit = int(BACKLOG_S * header[0]) * frame_bytes
            while sum(len(c) for c in backlog) > limit:
                old = backlog.popleft()
                sink.dropped_bytes += len(old)
                sink.drop_events += 1
            flush(sink, backlog, prefix)
        except Exception as exc:  # report once, then only drain
            broken = f"{type(exc).__name__}: {exc}"
            sink.log(f"tee stopped forwarding ({broken}); draining the pipe so playback continues")
    deadline = time.monotonic() + 0.2
    while backlog and not broken and time.monotonic() < deadline:
        flush(sink, backlog, prefix)
        if backlog:
            time.sleep(0.005)
    for c in backlog:
        sink.dropped_bytes += len(c)
        sink.drop_events += 1
    secs = time.monotonic() - t0
    if header is not None:
        rate, ch, bits, frame_bytes, _ = header
        audio_s = sink.sent_bytes / (frame_bytes * rate) if rate and frame_bytes else 0.0
        drop_s = sink.dropped_bytes / (frame_bytes * rate) if rate and frame_bytes else 0.0
        sink.log(
            f"tee closed after {secs:.1f}s: forwarded {audio_s:.1f}s of audio, dropped {drop_s:.2f}s "
            f"({sink.drop_events} chunks{', sender ' + sink.last_drop_reason if sink.drop_events else ''}), "
            f"{total_in} bytes in{'; ' + broken if broken else ''}"
        )
    else:
        sink.log(f"tee closed after {secs:.1f}s without audio ({total_in} bytes in){'; ' + broken if broken else ''}")
    return 0


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else "/run/hydrasound/dba_tee.sock"
    try:
        sys.exit(run(path))
    except BaseException:
        # Last resort: never leave the writer with a closed pipe while it still writes.
        try:
            while os.read(0, 65536):
                pass
        except Exception:
            pass
        sys.exit(0)
