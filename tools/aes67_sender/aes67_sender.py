"""Hydra AES67 Test Sender.

A small Windows (and Linux/macOS) tool for testing the AES67 receiver in Hydra
Sound. It is NOT a virtual sound card: it only sends a test tone, pink noise or
a WAV file as an AES67 / RTP multicast stream, and shows the SDP to paste into
Hydra's AES67 settings (or announces the stream with SAP so Hydra can find it).

Two ways to send:
  * Built-in sender - pure Python, no dependencies, nothing to install.
  * FFmpeg          - uses an installed ffmpeg (asks for its folder if not found).

There is no PTP clock: packets are paced by the PC's own clock, which is all the
Hydra receiver needs (it uses a jitter buffer, not a PTP lock).

GUI by default; `--cli` runs headless (see --help).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

APP_NAME = "Hydra AES67 Test Sender"
SAP_GROUP = "224.2.127.254"
SAP_PORT = 9875
SAP_INTERVAL_S = 10.0
RATES = (44100, 48000, 88200, 96000)
PAYLOAD_TYPE = 97
TONE_LEVEL = 0.1  # -20 dBFS
PTIMES_MS = ("1", "0.25", "0.5", "2", "4")
SOURCES = ("Tone 1 kHz", "Pink noise", "WAV file")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def is_multicast(ip: str) -> bool:
    try:
        return 224 <= int(ip.split(".")[0]) <= 239
    except (ValueError, IndexError):
        return False


def local_ips() -> list[str]:
    """IPv4 addresses of this PC, the one with a default route first."""
    ips: list[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))  # no packet is sent; just picks the route
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except OSError:
        pass
    return ips or ["127.0.0.1"]


def config_path() -> Path:
    base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(base) / "HydraAES67Sender" / "config.json"


def load_config() -> dict:
    try:
        return json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    try:
        p = config_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except OSError:
        pass


def build_sdp(
    *,
    name: str,
    dest: str,
    port: int,
    rate: int,
    bits: int,
    channels: int,
    ptime_ms: float,
    ttl: int,
    origin_ip: str,
    session_id: int,
) -> str:
    enc = "L24" if bits == 24 else "L16"
    conn = f"{dest}/{ttl}" if is_multicast(dest) else dest
    ptime = f"{ptime_ms:g}"
    lines = [
        "v=0",
        f"o=- {session_id} {session_id} IN IP4 {origin_ip}",
        f"s={name}",
        f"c=IN IP4 {conn}",
        "t=0 0",
        f"m=audio {port} RTP/AVP {PAYLOAD_TYPE}",
        f"a=rtpmap:{PAYLOAD_TYPE} {enc}/{rate}/{channels}",
        f"a=ptime:{ptime}",
        f"a=source-filter: incl IN IP4 {dest} {origin_ip}",
        "a=sendonly",
    ]
    return "\r\n".join(lines) + "\r\n"


def sap_packet(sdp: str, origin_ip: str, msg_id: int, delete: bool = False) -> bytes:
    flags = 0x20 | (0x04 if delete else 0)  # SAP v1, IPv4, announce/delete
    head = struct.pack("!BBH4s", flags, 0, msg_id, socket.inet_aton(origin_ip))
    return head + b"application/sdp\x00" + sdp.encode("utf-8")


# --------------------------------------------------------------------------
# Audio sources (all return big-endian PCM bytes for N frames)
# --------------------------------------------------------------------------
def pack_pcm(values: list[int], bits: int) -> bytes:
    """Pack signed ints (already scaled to `bits`) as big-endian L16 / L24."""
    if bits == 16:
        return struct.pack(f">{len(values)}h", *values)
    raw = struct.pack(f">{len(values)}I", *[(v << 8) & 0xFFFFFFFF for v in values])
    out = bytearray(len(values) * 3)
    out[0::3] = raw[0::4]
    out[1::3] = raw[1::4]
    out[2::3] = raw[2::4]
    return bytes(out)


class ToneSource:
    def __init__(self, rate: int, channels: int, bits: int, freq: float = 1000.0):
        self.rate, self.channels, self.bits = rate, channels, bits
        self.step = 2 * math.pi * freq / rate
        self.phase = 0.0
        self.full = (1 << (bits - 1)) - 1

    def read(self, frames: int) -> bytes:
        vals: list[int] = []
        amp = TONE_LEVEL * self.full
        for _ in range(frames):
            v = int(math.sin(self.phase) * amp)
            self.phase += self.step
            vals.extend([v] * self.channels)
        if self.phase > 2 * math.pi * 1000:
            self.phase %= 2 * math.pi
        return pack_pcm(vals, self.bits)


class PinkSource:
    """Pink noise (Paul Kellet's filter), independent noise per channel."""

    def __init__(self, rate: int, channels: int, bits: int):
        self.channels, self.bits = channels, bits
        self.full = (1 << (bits - 1)) - 1
        self.state = [[0.0] * 7 for _ in range(channels)]

    def read(self, frames: int) -> bytes:
        rnd = random.random
        amp = self.full * 0.25  # roughly -12 dBFS peaks after filter gain
        vals: list[int] = []
        for _ in range(frames):
            for st in self.state:
                w = rnd() * 2 - 1
                st[0] = 0.99886 * st[0] + w * 0.0555179
                st[1] = 0.99332 * st[1] + w * 0.0750759
                st[2] = 0.96900 * st[2] + w * 0.1538520
                st[3] = 0.86650 * st[3] + w * 0.3104856
                st[4] = 0.55000 * st[4] + w * 0.5329522
                st[5] = -0.7616 * st[5] - w * 0.0168980
                pink = st[0] + st[1] + st[2] + st[3] + st[4] + st[5] + st[6] + w * 0.5362
                st[6] = w * 0.115926
                vals.append(int(pink * 0.11 * amp * 4))
        return pack_pcm(vals, self.bits)


class WavError(Exception):
    pass


class WavSource:
    """Streams a PCM WAV file (8/16/24/32-bit int, incl. REW's extensible WAVs), looping."""

    def __init__(self, path: str, bits_out: int):
        self.f = open(path, "rb")  # noqa: SIM115 - closed in close()
        self.bits_out = bits_out
        self._parse()

    def _parse(self) -> None:
        f = self.f
        head = f.read(12)
        if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            raise WavError("Not a WAV file")
        fmt = None
        self.data_start = self.data_len = 0
        while True:
            ch = f.read(8)
            if len(ch) < 8:
                break
            cid, size = ch[:4], struct.unpack("<I", ch[4:])[0]
            if cid == b"fmt ":
                fmt = f.read(size)
            elif cid == b"data":
                self.data_start = f.tell()
                self.data_len = size
                break
            else:
                f.seek(size + (size & 1), 1)
        if fmt is None or not self.data_start:
            raise WavError("WAV file has no fmt/data chunk")
        tag, self.channels, self.rate, _, _, self.bits_in = struct.unpack("<HHIIHH", fmt[:16])
        if tag == 0xFFFE and len(fmt) >= 26:
            tag = struct.unpack("<H", fmt[24:26])[0]
        if tag != 1 or self.bits_in not in (16, 24, 32):
            raise WavError("Only 16/24/32-bit integer PCM WAV files are supported")
        file_size = os.fstat(f.fileno()).st_size
        self.data_len = min(self.data_len, file_size - self.data_start)
        self.bps = self.bits_in // 8
        self.frame_bytes = self.bps * self.channels
        self.data_len -= self.data_len % self.frame_bytes
        if self.data_len <= 0:
            raise WavError("WAV file contains no audio")
        self.pos = 0
        f.seek(self.data_start)

    def read(self, frames: int) -> bytes:
        need = frames * self.frame_bytes
        raw = bytearray()
        while len(raw) < need:
            take = min(need - len(raw), self.data_len - self.pos)
            raw += self.f.read(take)
            self.pos += take
            if self.pos >= self.data_len:  # loop
                self.f.seek(self.data_start)
                self.pos = 0
        return self._convert(bytes(raw), frames * self.channels)

    def _convert(self, raw: bytes, n: int) -> bytes:
        """Little-endian PCM -> big-endian L16/L24 by moving bytes (no per-sample math)."""
        bps, out_b = self.bps, self.bits_out // 8
        out = bytearray(n * out_b)
        # most-significant byte first
        for k in range(out_b):
            src = bps - 1 - k  # index of k-th most significant byte in the input
            out[k::out_b] = raw[src::bps] if src >= 0 else bytes(n)
        return bytes(out)

    def close(self) -> None:
        self.f.close()


# --------------------------------------------------------------------------
# Built-in RTP sender
# --------------------------------------------------------------------------
class RtpSender:
    def __init__(self, log):
        self.log = log
        self.thread: threading.Thread | None = None
        self.stop_evt = threading.Event()
        self.packets = 0
        self.error = ""

    def start(self, *, source, dest, port, rate, bits, channels, ptime_ms, ttl, iface) -> None:
        self.stop_evt.clear()
        self.packets = 0
        self.error = ""
        self.thread = threading.Thread(
            target=self._run,
            args=(source, dest, port, rate, bits, channels, ptime_ms, ttl, iface),
            daemon=True,
        )
        self.thread.start()

    def stop(self) -> None:
        self.stop_evt.set()
        if self.thread:
            self.thread.join(timeout=2)
            self.thread = None

    @property
    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def _run(self, source, dest, port, rate, bits, channels, ptime_ms, ttl, iface) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        winmm = None
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, ttl)
            if iface:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(iface))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0x2E << 2)  # DSCP EF (best effort)
            try:  # 1 ms Windows timer so the pacing loop can sleep instead of spinning
                import ctypes

                winmm = ctypes.windll.winmm  # type: ignore[attr-defined]
                winmm.timeBeginPeriod(1)
            except (AttributeError, OSError, ImportError):
                winmm = None
            frames = max(1, round(rate * ptime_ms / 1000.0))
            period = frames / rate
            ssrc = random.getrandbits(32)
            seq = random.getrandbits(16)
            ts = random.getrandbits(32)
            addr = (dest, port)
            nxt = time.perf_counter()
            while not self.stop_evt.is_set():
                payload = source.read(frames)
                hdr = struct.pack("!BBHII", 0x80, PAYLOAD_TYPE, seq, ts, ssrc)
                sock.sendto(hdr + payload, addr)
                self.packets += 1
                seq = (seq + 1) & 0xFFFF
                ts = (ts + frames) & 0xFFFFFFFF
                nxt += period
                while True:
                    left = nxt - time.perf_counter()
                    if left <= 0:
                        break
                    if left > 0.002:
                        time.sleep(left - 0.0015)
                    else:
                        time.sleep(0)
                if time.perf_counter() - nxt > 0.25:  # PC stalled: don't burst to catch up
                    nxt = time.perf_counter()
        except OSError as e:
            self.error = str(e)
            self.log(f"Send error: {e}")
        finally:
            sock.close()
            if winmm:
                winmm.timeEndPeriod(1)


class SapAnnouncer:
    def __init__(self, iface: str):
        self.iface = iface
        self.stop_evt = threading.Event()
        self.thread: threading.Thread | None = None
        self.msg_id = random.getrandbits(16)

    def start(self, sdp: str) -> None:
        self.stop_evt.clear()
        self.thread = threading.Thread(target=self._run, args=(sdp,), daemon=True)
        self.thread.start()

    def _sock(self) -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 16)
        if self.iface:
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self.iface))
        return s

    def _run(self, sdp: str) -> None:
        origin = self.iface or "127.0.0.1"
        s = self._sock()
        try:
            while True:
                s.sendto(sap_packet(sdp, origin, self.msg_id), (SAP_GROUP, SAP_PORT))
                if self.stop_evt.wait(SAP_INTERVAL_S):
                    break
            s.sendto(sap_packet(sdp, origin, self.msg_id, delete=True), (SAP_GROUP, SAP_PORT))
        except OSError:
            pass
        finally:
            s.close()

    def stop(self) -> None:
        self.stop_evt.set()
        if self.thread:
            self.thread.join(timeout=2)
            self.thread = None


# --------------------------------------------------------------------------
# FFmpeg sender
# --------------------------------------------------------------------------
def _ffmpeg_candidates() -> list[str]:
    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    out = []
    here = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
    out += [str(here / exe), str(here / "bin" / exe)]
    if os.name == "nt":
        env = os.environ
        for base in (r"C:\ffmpeg\bin", r"C:\Program Files\ffmpeg\bin", r"C:\ProgramData\chocolatey\bin"):
            out.append(os.path.join(base, exe))
        out.append(os.path.join(env.get("USERPROFILE", ""), "scoop", "shims", exe))
        wg = Path(env.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
        if wg.is_dir():
            out += [str(p) for p in wg.glob(f"*FFmpeg*/**/bin/{exe}")]
    return out


def find_ffmpeg(saved: str = "") -> str:
    """Return a path to a working ffmpeg or ''."""
    for cand in [saved, shutil.which("ffmpeg") or "", *_ffmpeg_candidates()]:
        if cand and os.path.isfile(cand):
            return cand
    return ""


_SKIP_DIRS = {"windows", "$recycle.bin", "system volume information", "node_modules", ".git", "appdata"}


def _search_roots() -> list[tuple[str, int]]:
    """(folder, max depth) pairs to search, most likely places first."""
    roots: list[tuple[str, int]] = []
    home = os.path.expanduser("~")
    if os.name == "nt":
        env = os.environ
        for key, depth in (("USERPROFILE", 5), ("ProgramFiles", 4), ("ProgramFiles(x86)", 4), ("ProgramData", 4)):
            if env.get(key):
                roots.append((env[key], depth))
        for letter in "CDEFGHIJ":  # every other fixed/removable drive, shallow
            roots.append((f"{letter}:\\", 4))
        local = env.get("LOCALAPPDATA")
        if local:  # WinGet / scoop installs (AppData is skipped in the user-profile walk)
            roots.append((os.path.join(local, "Microsoft", "WinGet"), 6))
    else:
        roots += [(home, 5), ("/usr/local", 4), ("/opt", 4), ("/usr/bin", 1)]
    return roots


def search_for_ffmpeg(roots=None, cancel: threading.Event | None = None, time_limit_s: float = 90.0) -> str:
    """Walk likely folders (depth-limited, time-limited) for ffmpeg; '' if not found."""
    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    deadline = time.monotonic() + time_limit_s
    seen: set[str] = set()
    for root, max_depth in roots if roots is not None else _search_roots():
        if not os.path.isdir(root) or root in seen:
            continue
        seen.add(root)
        base_depth = root.rstrip("\\/").count(os.sep)
        for dirpath, dirnames, filenames in os.walk(root):
            if (cancel and cancel.is_set()) or time.monotonic() > deadline:
                return ""
            if dirpath.rstrip("\\/").count(os.sep) - base_depth >= max_depth:
                dirnames[:] = []
            else:
                dirnames[:] = [d for d in dirnames if d.lower() not in _SKIP_DIRS]
            if exe in filenames:
                return os.path.join(dirpath, exe)
    return ""


def ffmpeg_in_dir(folder: str) -> str:
    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    for cand in (os.path.join(folder, exe), os.path.join(folder, "bin", exe)):
        if os.path.isfile(cand):
            return cand
    return ""


def ffmpeg_command(
    ffmpeg: str, *, source: str, path: str, dest, port, rate, bits, channels, ptime_ms, ttl, iface, sdp_file, name="Hydra AES67 test"
) -> list[str]:
    codec = "pcm_s24be" if bits == 24 else "pcm_s16be"
    frames = max(1, round(rate * ptime_ms / 1000.0))
    pkt = 12 + frames * channels * (bits // 8)
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "info", "-nostdin", "-re"]
    if source == "WAV file":
        cmd += ["-stream_loop", "-1", "-i", path]
        af = None
    elif source == "Pink noise":
        cmd += ["-f", "lavfi", "-i", f"anoisesrc=color=pink:amplitude=0.25:sample_rate={rate}"]
        af = None
    else:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=1000:sample_rate={rate}"]
        af = f"volume={TONE_LEVEL}"
    cmd += ["-vn"]
    if af:
        cmd += ["-af", af]
    cmd += ["-metadata", f"title={name}", "-ar", str(rate), "-ac", str(channels), "-c:a", codec, "-f", "rtp", "-sdp_file", sdp_file]
    q = f"?ttl={ttl}&pkt_size={pkt}" + (f"&localaddr={iface}" if iface else "")
    cmd.append(f"rtp://{dest}:{port}{q}")
    return cmd


class FfmpegSender:
    def __init__(self, log):
        self.log = log
        self.proc: subprocess.Popen | None = None
        self.sdp_file = ""
        self.sdp = ""

    @property
    def running(self) -> bool:
        return bool(self.proc and self.proc.poll() is None)

    def start(self, cmd: list[str], sdp_file: str) -> None:
        self.sdp_file, self.sdp = sdp_file, ""
        try:
            os.remove(sdp_file)
        except OSError:
            pass
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=flags, text=True, errors="replace"
        )
        threading.Thread(target=self._drain, daemon=True).start()

    def _drain(self) -> None:
        proc = self.proc
        assert proc and proc.stderr
        for line in proc.stderr:
            line = line.rstrip()
            if line and not line.startswith(("size=", "video:", "frame=")) and "time=" not in line[:20]:
                self.log("ffmpeg: " + line)

    def read_sdp(self) -> str:
        if not self.sdp:
            try:
                self.sdp = Path(self.sdp_file).read_text(encoding="utf-8").strip() + "\r\n"
            except OSError:
                pass
        return self.sdp

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
def run_gui() -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    cfg = load_config()
    root = tk.Tk()
    root.title(APP_NAME)
    root.minsize(640, 640)

    v = {
        "mode": tk.StringVar(value=cfg.get("mode", "builtin")),
        "source": tk.StringVar(value=cfg.get("source", SOURCES[0])),
        "wav": tk.StringVar(value=cfg.get("wav", "")),
        "dest": tk.StringVar(value=cfg.get("dest", "239.69.1.1")),
        "port": tk.StringVar(value=str(cfg.get("port", 5004))),
        "rate": tk.StringVar(value=str(cfg.get("rate", 48000))),
        "bits": tk.StringVar(value=str(cfg.get("bits", 24))),
        "channels": tk.StringVar(value=str(cfg.get("channels", 2))),
        "ptime": tk.StringVar(value=str(cfg.get("ptime", "1"))),
        "ttl": tk.StringVar(value=str(cfg.get("ttl", 16))),
        "iface": tk.StringVar(value=cfg.get("iface", "") or local_ips()[0]),
        "name": tk.StringVar(value=cfg.get("name", "Hydra AES67 test")),
        "sap": tk.BooleanVar(value=cfg.get("sap", True)),
    }
    state = {"ffmpeg": cfg.get("ffmpeg", ""), "sdp": "", "tmp": ""}
    rtp = RtpSender(lambda m: log(m))
    ff = FfmpegSender(lambda m: log(m))
    sap = SapAnnouncer("")

    pad = {"padx": 6, "pady": 3}
    frm = ttk.Frame(root, padding=8)
    frm.pack(fill="both", expand=True)

    def row(label, widget, r, c=0, span=1):
        ttk.Label(frm, text=label).grid(row=r, column=c, sticky="w", **pad)
        widget.grid(row=r, column=c + 1, columnspan=span, sticky="ew", **pad)

    ttk.Label(frm, text="Sender:").grid(row=0, column=0, sticky="w", **pad)
    modes = ttk.Frame(frm)
    ttk.Radiobutton(modes, text="Built-in sender (no install needed)", variable=v["mode"], value="builtin").pack(
        side="left"
    )
    ttk.Radiobutton(modes, text="FFmpeg", variable=v["mode"], value="ffmpeg").pack(side="left", padx=12)
    modes.grid(row=0, column=1, columnspan=3, sticky="w", **pad)

    row("Audio:", ttk.Combobox(frm, textvariable=v["source"], values=SOURCES, state="readonly"), 1)
    wavrow = ttk.Frame(frm)
    ttk.Entry(wavrow, textvariable=v["wav"]).pack(side="left", fill="x", expand=True)

    def browse_wav():
        p = filedialog.askopenfilename(title="Choose a WAV file", filetypes=[("WAV audio", "*.wav"), ("All", "*.*")])
        if p:
            v["wav"].set(p)
            v["source"].set("WAV file")

    ttk.Button(wavrow, text="Browse…", command=browse_wav).pack(side="left", padx=4)
    row("WAV file:", wavrow, 2, span=3)

    row("Destination IP:", ttk.Entry(frm, textvariable=v["dest"]), 3)
    ttk.Label(frm, text="Port:").grid(row=3, column=2, sticky="e", **pad)
    ttk.Entry(frm, textvariable=v["port"], width=8).grid(row=3, column=3, sticky="w", **pad)

    row("Send from (your PC's IP):", ttk.Combobox(frm, textvariable=v["iface"], values=local_ips()), 4)
    ttk.Label(frm, text="TTL:").grid(row=4, column=2, sticky="e", **pad)
    ttk.Entry(frm, textvariable=v["ttl"], width=8).grid(row=4, column=3, sticky="w", **pad)

    fmt = ttk.Frame(frm)
    ttk.Combobox(fmt, textvariable=v["rate"], values=[str(r) for r in RATES], width=7, state="readonly").pack(
        side="left"
    )
    ttk.Label(fmt, text="Hz  ").pack(side="left")
    ttk.Combobox(fmt, textvariable=v["bits"], values=["16", "24"], width=4, state="readonly").pack(side="left")
    ttk.Label(fmt, text="bit  ").pack(side="left")
    ttk.Combobox(fmt, textvariable=v["channels"], values=["1", "2", "4", "8"], width=3, state="readonly").pack(
        side="left"
    )
    ttk.Label(fmt, text="ch  packet").pack(side="left")
    ttk.Combobox(fmt, textvariable=v["ptime"], values=PTIMES_MS, width=5, state="readonly").pack(side="left")
    ttk.Label(fmt, text="ms").pack(side="left")
    row("Format:", fmt, 5, span=3)

    row("Stream name:", ttk.Entry(frm, textvariable=v["name"]), 6, span=3)
    ttk.Checkbutton(frm, text="Announce with SAP (lets Hydra find it in the dropdown)", variable=v["sap"]).grid(
        row=7, column=1, columnspan=3, sticky="w", **pad
    )

    ffrow = ttk.Frame(frm)
    ff_label = ttk.Label(ffrow, text="")
    ff_label.pack(side="left")

    def ffmpeg_label():
        ff_label.config(text=("FFmpeg: " + state["ffmpeg"]) if state["ffmpeg"] else "FFmpeg: not located yet")

    def choose_ffmpeg() -> bool:
        """Manual route: the user picks the folder that contains ffmpeg.exe."""
        messagebox.showinfo(
            APP_NAME,
            "Choose the folder that contains ffmpeg.exe (often the 'bin' folder of your FFmpeg download).",
        )
        folder = filedialog.askdirectory(title="Folder containing ffmpeg.exe")
        if not folder:
            return False
        found = ffmpeg_in_dir(folder)
        if not found:
            messagebox.showerror(APP_NAME, "ffmpeg.exe was not found in that folder (or its 'bin' subfolder).")
            return False
        state["ffmpeg"] = found
        ffmpeg_label()
        return True

    cancel_search = threading.Event()

    def search_ffmpeg(then=None) -> None:
        """Search the PC in the background; then=callback runs (on the GUI thread) when found."""
        cancel_search.clear()
        status.config(text="Searching for ffmpeg… (this can take a minute)")
        log("Searching for ffmpeg in Program Files, your user folder and other drives…")

        def work():
            found = search_for_ffmpeg(cancel=cancel_search)
            root.after(0, lambda: done(found))

        def done(found: str):
            if found:
                state["ffmpeg"] = found
                ffmpeg_label()
                log("Found ffmpeg: " + found)
                status.config(text="ffmpeg found")
                if then:
                    then()
            else:
                status.config(text="ffmpeg not found")
                pick = not cancel_search.is_set() and messagebox.askyesno(
                    APP_NAME, "ffmpeg was not found. Do you want to pick its folder yourself?"
                )
                if pick and choose_ffmpeg() and then:
                    then()

        threading.Thread(target=work, daemon=True).start()

    ttk.Button(ffrow, text="Search PC…", command=search_ffmpeg).pack(side="left", padx=6)
    ttk.Button(ffrow, text="Browse…", command=choose_ffmpeg).pack(side="left")
    ffrow.grid(row=8, column=0, columnspan=4, sticky="w", **pad)

    btns = ttk.Frame(frm)
    start_btn = ttk.Button(btns, text="Start sending")
    stop_btn = ttk.Button(btns, text="Stop", state="disabled")
    start_btn.pack(side="left")
    stop_btn.pack(side="left", padx=6)
    status = ttk.Label(btns, text="Stopped")
    status.pack(side="left", padx=12)
    btns.grid(row=9, column=0, columnspan=4, sticky="w", **pad)

    ttk.Label(frm, text="SDP (paste into the SDP box in Hydra AES67 settings):").grid(
        row=10, column=0, columnspan=4, sticky="w", **pad
    )
    sdp_box = scrolledtext.ScrolledText(frm, height=9, width=70, font=("Consolas", 9))
    sdp_box.grid(row=11, column=0, columnspan=4, sticky="nsew", **pad)
    sdp_btns = ttk.Frame(frm)

    def copy_sdp():
        root.clipboard_clear()
        root.clipboard_append(state["sdp"])
        status.config(text="SDP copied to clipboard")

    def save_sdp():
        p = filedialog.asksaveasfilename(defaultextension=".sdp", initialfile="hydra-test.sdp")
        if p:
            Path(p).write_text(state["sdp"], encoding="utf-8")

    ttk.Button(sdp_btns, text="Copy SDP", command=copy_sdp).pack(side="left")
    ttk.Button(sdp_btns, text="Save SDP…", command=save_sdp).pack(side="left", padx=6)
    sdp_btns.grid(row=12, column=0, columnspan=4, sticky="w", **pad)

    ttk.Label(frm, text="Log:").grid(row=13, column=0, sticky="w", **pad)
    logbox = scrolledtext.ScrolledText(frm, height=7, width=70, font=("Consolas", 9), state="disabled")
    logbox.grid(row=14, column=0, columnspan=4, sticky="nsew", **pad)
    frm.columnconfigure(1, weight=1)
    frm.rowconfigure(11, weight=1)
    frm.rowconfigure(14, weight=1)

    def log(msg: str) -> None:
        def _w():
            logbox.config(state="normal")
            logbox.insert("end", time.strftime("%H:%M:%S ") + msg + "\n")
            logbox.see("end")
            logbox.config(state="disabled")

        try:
            root.after(0, _w)
        except RuntimeError:
            pass

    def set_sdp(text: str) -> None:
        state["sdp"] = text
        sdp_box.delete("1.0", "end")
        sdp_box.insert("1.0", text.replace("\r", ""))

    def params() -> dict | None:
        try:
            p = {
                "dest": v["dest"].get().strip(),
                "port": int(v["port"].get()),
                "rate": int(v["rate"].get()),
                "bits": int(v["bits"].get()),
                "channels": int(v["channels"].get()),
                "ptime_ms": float(v["ptime"].get()),
                "ttl": int(v["ttl"].get()),
                "iface": v["iface"].get().strip(),
            }
            socket.inet_aton(p["dest"])
        except (ValueError, OSError):
            messagebox.showerror(APP_NAME, "Check the destination IP, port, TTL and format fields.")
            return None
        if not 1 <= p["port"] <= 65535:
            messagebox.showerror(APP_NAME, "Port must be 1-65535.")
            return None
        return p

    def persist():
        d = {k: x.get() for k, x in v.items()}
        d["ffmpeg"] = state["ffmpeg"]
        save_config(d)

    def set_running(on: bool):
        start_btn.config(state="disabled" if on else "normal")
        stop_btn.config(state="normal" if on else "disabled")

    def start():
        p = params()
        if not p:
            return
        persist()
        src_name = v["source"].get()
        origin = p["iface"] or "127.0.0.1"
        sdp = build_sdp(
            name=v["name"].get() or "Hydra test",
            dest=p["dest"],
            port=p["port"],
            rate=p["rate"],
            bits=p["bits"],
            channels=p["channels"],
            ptime_ms=p["ptime_ms"],
            ttl=p["ttl"],
            origin_ip=origin,
            session_id=int(time.time()),
        )
        if v["mode"].get() == "builtin":
            try:
                if src_name == "WAV file":
                    if not v["wav"].get():
                        messagebox.showerror(APP_NAME, "Choose a WAV file first.")
                        return
                    src = WavSource(v["wav"].get(), p["bits"])
                    if src.rate not in RATES:
                        messagebox.showerror(APP_NAME, f"WAV sample rate {src.rate} Hz is not supported (use 44.1/48/88.2/96 kHz).")
                        return
                    # the stream takes the file's own rate and channel count
                    p["rate"], p["channels"] = src.rate, src.channels
                    v["rate"].set(str(src.rate))
                    v["channels"].set(str(src.channels))
                    sdp = build_sdp(
                        name=v["name"].get() or "Hydra test", dest=p["dest"], port=p["port"], rate=p["rate"],
                        bits=p["bits"], channels=p["channels"], ptime_ms=p["ptime_ms"], ttl=p["ttl"],
                        origin_ip=origin, session_id=int(time.time()),
                    )
                elif src_name == "Pink noise":
                    src = PinkSource(p["rate"], p["channels"], p["bits"])
                else:
                    src = ToneSource(p["rate"], p["channels"], p["bits"])
            except (OSError, WavError) as e:
                messagebox.showerror(APP_NAME, f"Could not open the audio source: {e}")
                return
            rtp.start(source=src, **p)
            log(f"Built-in sender -> {p['dest']}:{p['port']} {p['bits']}-bit {p['rate']} Hz {p['channels']} ch")
        else:
            if not state["ffmpeg"] or not os.path.isfile(state["ffmpeg"]):
                state["ffmpeg"] = find_ffmpeg(state["ffmpeg"])  # PATH + the usual install folders
                ffmpeg_label()
            if not state["ffmpeg"]:
                answer = messagebox.askyesnocancel(
                    APP_NAME,
                    "ffmpeg was not found in the usual places.\n\n"
                    "Yes = search this PC for it\nNo = pick the folder yourself\nCancel = stop",
                )
                if answer is None:
                    return
                if answer:
                    search_ffmpeg(then=start)
                elif choose_ffmpeg():
                    start()
                return
            if src_name == "WAV file" and not v["wav"].get():
                messagebox.showerror(APP_NAME, "Choose a WAV file first.")
                return
            state["tmp"] = os.path.join(tempfile.gettempdir(), f"hydra_aes67_{os.getpid()}.sdp")
            cmd = ffmpeg_command(
                state["ffmpeg"], source=src_name, path=v["wav"].get(), sdp_file=state["tmp"], name=v["name"].get() or "Hydra test", **p
            )
            log("Running: " + " ".join(f'"{c}"' if " " in c else c for c in cmd))
            try:
                ff.start(cmd, state["tmp"])
            except OSError as e:
                messagebox.showerror(APP_NAME, f"Could not start ffmpeg: {e}")
                return
            sdp = ""  # ffmpeg writes its own SDP; shown once it appears
        set_sdp(sdp)
        set_running(True)
        status.config(text="Starting…")
        if v["sap"].get() and sdp:
            sap.iface = origin
            sap.start(sdp)
            log("Announcing with SAP")
        tick()

    def stop():
        sap.stop()
        rtp.stop()
        ff.stop()
        set_running(False)
        status.config(text="Stopped")
        log("Stopped")

    def tick():
        if v["mode"].get() == "builtin":
            alive = rtp.running
            if alive:
                status.config(text=f"Sending… {rtp.packets} packets")
        else:
            alive = ff.running
            if alive:
                if not ff.sdp and ff.read_sdp():
                    set_sdp(ff.sdp)
                    if v["sap"].get():
                        sap.iface = v["iface"].get().strip() or "127.0.0.1"
                        sap.start(ff.sdp)
                        log("Announcing with SAP")
                status.config(text="Sending (ffmpeg)…")
        if alive:
            root.after(500, tick)
        elif start_btn.cget("state") == "disabled":
            sap.stop()
            set_running(False)
            status.config(text="Stopped" + (f" ({rtp.error})" if rtp.error else ""))
            if v["mode"].get() == "ffmpeg":
                log("ffmpeg exited")

    start_btn.config(command=start)
    stop_btn.config(command=stop)

    def on_close():
        stop()
        persist()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    state["ffmpeg"] = find_ffmpeg(state["ffmpeg"]) if v["mode"].get() == "ffmpeg" else state["ffmpeg"]
    ffmpeg_label()
    log("Ready. Start sending, then paste the SDP into Hydra's AES67 settings (or pick it from the SAP list).")
    root.mainloop()


# --------------------------------------------------------------------------
# CLI (headless; also used by the tests)
# --------------------------------------------------------------------------
def run_cli(argv: list[str]) -> int:
    if sys.stdout is None:  # windowed exe has no console
        sys.stdout = sys.stderr = open(os.devnull, "w")  # noqa: SIM115
    ap = argparse.ArgumentParser(description=APP_NAME + " (headless mode)")
    ap.add_argument("--cli", action="store_true")
    ap.add_argument("--source", choices=["tone", "pink", "wav"], default="tone")
    ap.add_argument("--wav", default="")
    ap.add_argument("--dest", default="239.69.1.1")
    ap.add_argument("--port", type=int, default=5004)
    ap.add_argument("--rate", type=int, default=48000, choices=RATES)
    ap.add_argument("--bits", type=int, default=24, choices=(16, 24))
    ap.add_argument("--channels", type=int, default=2)
    ap.add_argument("--ptime", type=float, default=1.0)
    ap.add_argument("--ttl", type=int, default=16)
    ap.add_argument("--iface", default="")
    ap.add_argument("--name", default="Hydra AES67 test")
    ap.add_argument("--seconds", type=float, default=0, help="stop after N seconds (0 = until Ctrl+C)")
    ap.add_argument("--sap", action="store_true")
    ap.add_argument("--ffmpeg", default="", help="use this ffmpeg instead of the built-in sender")
    ap.add_argument("--sdp-out", default="")
    a = ap.parse_args(argv)

    iface = a.iface or local_ips()[0]
    rate, channels = a.rate, a.channels
    src = None
    if a.ffmpeg == "":
        if a.source == "wav":
            src = WavSource(a.wav, a.bits)
            rate, channels = src.rate, src.channels
        elif a.source == "pink":
            src = PinkSource(rate, channels, a.bits)
        else:
            src = ToneSource(rate, channels, a.bits)
    sdp = build_sdp(
        name=a.name, dest=a.dest, port=a.port, rate=rate, bits=a.bits, channels=channels,
        ptime_ms=a.ptime, ttl=a.ttl, origin_ip=iface, session_id=int(time.time()),
    )
    sender: RtpSender | FfmpegSender
    if a.ffmpeg:
        sdp_file = os.path.join(tempfile.gettempdir(), f"hydra_aes67_{os.getpid()}.sdp")
        name = {"tone": "Tone 1 kHz", "pink": "Pink noise", "wav": "WAV file"}[a.source]
        cmd = ffmpeg_command(
            a.ffmpeg, source=name, path=a.wav, dest=a.dest, port=a.port, rate=rate, bits=a.bits,
            channels=channels, ptime_ms=a.ptime, ttl=a.ttl, iface=iface, sdp_file=sdp_file, name=a.name,
        )
        sender = FfmpegSender(print)
        sender.start(cmd, sdp_file)
        for _ in range(50):
            if sender.read_sdp():
                break
            time.sleep(0.1)
        sdp = sender.sdp or sdp
    else:
        sender = RtpSender(print)
        sender.start(
            source=src, dest=a.dest, port=a.port, rate=rate, bits=a.bits, channels=channels,
            ptime_ms=a.ptime, ttl=a.ttl, iface=iface,
        )
    print(sdp)
    if a.sdp_out:
        Path(a.sdp_out).write_text(sdp, encoding="utf-8")
    announcer = None
    if a.sap:
        announcer = SapAnnouncer(iface)
        announcer.start(sdp)
    try:
        t0 = time.time()
        while sender.running and (not a.seconds or time.time() - t0 < a.seconds):
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        if announcer:
            announcer.stop()
        sender.stop()
    if isinstance(sender, RtpSender):
        print(f"sent {sender.packets} packets")
    return 0


if __name__ == "__main__":
    if "--cli" in sys.argv:
        raise SystemExit(run_cli(sys.argv[1:]))
    run_gui()
