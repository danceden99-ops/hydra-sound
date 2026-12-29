"""v6.5.3 DBA Master tee: ALSA file plugin -> dba_tee_sink.py -> AES67 sender (no loopback)."""

from __future__ import annotations

import importlib.util
import itertools
import logging
import os
import shutil
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path

import numpy as np
import pytest
from app.audio import camilladsp as cdsp
from app.config import DBAConfig, HydraConfig, PTPConfig
from app.output import engine
from app.renderers import aes67_tx as tx

SINK = Path(__file__).resolve().parents[2] / "scripts" / "dba_tee_sink.py"


def _load_sink():
    spec = importlib.util.spec_from_file_location("dba_tee_sink", SINK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _wav_header(rate=96000, ch=2, bits=32) -> bytes:
    align = ch * bits // 8
    fmt = struct.pack("<HHIIHH", 1, ch, rate, rate * align, align, bits)
    return b"RIFF" + struct.pack("<I", 0x24) + b"WAVE" + b"fmt " + struct.pack("<I", 16) + fmt + b"data" + b"\0\0\0\0"


def _short_dir() -> Path:
    # Unix socket paths are limited to ~107 bytes; pytest's tmp_path can be longer.
    import tempfile

    return Path(tempfile.mkdtemp(prefix="tee", dir="/tmp"))


def test_sink_parses_the_alsa_wav_header() -> None:
    sink = _load_sink()
    hdr = _wav_header(96000, 2, 32)
    assert sink.parse_wav_header(hdr[:30]) is None  # not complete yet
    assert sink.parse_wav_header(hdr) == (96000, 2, 32, 8, 44)
    with pytest.raises(ValueError):
        sink.parse_wav_header(b"JUNKJUNKJUNKJUNK")


def _run_sink(sock_path: Path, payload: bytes) -> None:
    sink = _load_sink()
    r, w = os.pipe()
    t = threading.Thread(target=sink.run, args=(str(sock_path), r))
    t.start()
    for i in range(0, len(payload), 5000):  # odd chunk sizes: frames split across reads
        os.write(w, payload[i : i + 5000])
    os.close(w)
    t.join(5)
    os.close(r)
    assert not t.is_alive()


def test_sink_forwards_whole_frames_with_their_format() -> None:
    d = _short_dir()
    path = d / "s.sock"
    rx = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    rx.bind(str(path))
    rx.settimeout(0.5)
    audio = os.urandom(8 * 20000)
    got, logs = bytearray(), []
    done = threading.Event()

    def recv():
        while not done.is_set():
            try:
                m = rx.recv(1 << 18)
            except TimeoutError:
                continue
            if m[:1] == b"A":
                rate, ch, bits, fb = struct.unpack_from("<IHHH", m, 1)
                assert (rate, ch, bits, fb) == (96000, 2, 32, 8)
                assert (len(m) - 11) % 8 == 0
                got.extend(m[11:])
            elif m[:1] == b"L":
                logs.append(m[1:].decode())

    th = threading.Thread(target=recv)
    th.start()
    _run_sink(path, _wav_header() + audio)
    time.sleep(0.3)
    done.set()
    th.join()
    rx.close()
    shutil.rmtree(d)
    assert bytes(got) == audio
    assert any("tee open: 96000 Hz, 2 ch, 32-bit" in ln for ln in logs)
    assert any("tee closed" in ln and "dropped 0.00s" in ln for ln in logs)


def test_sink_never_blocks_or_fails_without_a_sender(capfd) -> None:
    d = _short_dir()
    t0 = time.monotonic()
    _run_sink(d / "nobody.sock", _wav_header() + os.urandom(8 * 50000))
    assert time.monotonic() - t0 < 3
    shutil.rmtree(d)
    assert "tee closed" in capfd.readouterr().err  # logged to stderr when the sender is absent


def test_sink_keeps_draining_after_bad_input(capfd) -> None:
    d = _short_dir()
    _run_sink(d / "x.sock", b"not a wav header at all" * 1000)  # must still read to EOF
    shutil.rmtree(d)
    assert "stopped forwarding" in capfd.readouterr().err


@pytest.mark.parametrize(
    "width,bits,make",
    [
        (4, 32, lambda v: v.astype("<i4").tobytes()),
        (4, 24, lambda v: (v >> 8).astype("<i4").tobytes()),
        (3, 24, lambda v: b"".join(int(x >> 8).to_bytes(3, "little", signed=True) for x in v)),
        (2, 16, lambda v: (v >> 16).astype("<i2").tobytes()),
    ],
)
def test_tee_pcm_is_converted_to_left_justified_s32(width, bits, make) -> None:
    v = np.array([0x12345600, -0x7F000000, 0x40000000, -256], dtype=np.int64) & ~0xFFFF  # exact in 16 bit too
    out = np.frombuffer(tx.tee_pcm_to_s32(make(v), 2, bits, 2 * width), dtype="<i4")
    assert out.tolist() == v.astype(np.int32).tolist()


def test_tee_pcm_mono_is_doubled_and_extra_channels_dropped() -> None:
    mono = np.array([1 << 20, -(1 << 20)], dtype="<i4").tobytes()
    assert np.frombuffer(tx.tee_pcm_to_s32(mono, 1, 32, 4), "<i4").tolist() == [1 << 20, 1 << 20, -(1 << 20), -(1 << 20)]
    four = np.arange(8, dtype="<i4").tobytes()
    assert np.frombuffer(tx.tee_pcm_to_s32(four, 4, 32, 16), "<i4").tolist() == [0, 1, 4, 5]


def _tx_with_tee(monkeypatch):
    d = _short_dir()
    monkeypatch.setattr(cdsp, "DBA_TEE_SOCKET", d / "dba_tee.sock")
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
    rx.bind(("127.0.0.1", 0))
    rx.settimeout(0.3)
    dba = DBAConfig()
    dba.aes67_multicast_group = "127.0.0.1"
    dba.aes67_port = rx.getsockname()[1]
    t = tx.AES67Transmitter()
    assert t.start(dba, PTPConfig(), tx.TEE_SOURCE, "127.0.0.1", "")
    return t, rx, d


def _packets(rx) -> list[bytes]:
    out = []
    while True:
        try:
            out.append(rx.recv(4096))
        except TimeoutError:
            return out


def test_sender_turns_tee_audio_into_rtp_and_logs_the_stream(monkeypatch, caplog) -> None:
    t, rx, d = _tx_with_tee(monkeypatch)
    try:
        send = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        hdr = b"A" + struct.pack("<IHHH", 96000, 2, 32, 8)
        frames = np.zeros((960, 2), dtype="<i4")
        frames[:, 0] = np.arange(960) << 8  # 24-bit exact: passes the L24 conversion bit exactly
        with caplog.at_level(logging.INFO, logger="app.renderers.aes67_tx"):
            send.sendto(b"L" + b"hydra-dba-tee[1]: tee open: test", str(cdsp.DBA_TEE_SOCKET))
            send.sendto(hdr + frames.tobytes(), str(cdsp.DBA_TEE_SOCKET))
            pkts = _packets(rx)
            time.sleep(tx.TEE_GAP_S + 0.4)  # the stream ends after the gap
        assert len(pkts) == 10  # 960 frames / 96 per 1 ms packet
        ts = [struct.unpack_from("!I", p, 4)[0] for p in pkts]
        assert all((b - a) & 0xFFFFFFFF == 96 for a, b in itertools.pairwise(ts))
        first = pkts[0][12:]
        left1 = int.from_bytes(first[6:9], "big", signed=True)  # second frame, left channel
        assert left1 == 1
        text = caplog.text
        assert "tee open: test" in text and "audio started (96000 Hz" in text and "audio stopped" in text
        st = t.get_status()
        assert st["source"].startswith("tee ") and st["tee"]["streams"] == 1
        assert tx.active_transmitter_status() is not None
    finally:
        t.stop()
        rx.close()
        shutil.rmtree(d, ignore_errors=True)
    assert tx.active_transmitter_status() is None


def test_sender_refuses_a_rate_that_is_not_the_aes67_rate(monkeypatch, caplog) -> None:
    t, rx, d = _tx_with_tee(monkeypatch)
    try:
        send = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        with caplog.at_level(logging.WARNING, logger="app.renderers.aes67_tx"):
            for _ in range(3):
                send.sendto(b"A" + struct.pack("<IHHH", 44100, 2, 32, 8) + bytes(8 * 441), str(cdsp.DBA_TEE_SOCKET))
            assert _packets(rx) == []
        assert caplog.text.count("NOT sent") == 1  # warned once, not per chunk
        assert t.get_status()["tee"]["dropped_format"] == 3
    finally:
        t.stop()
        rx.close()
        shutil.rmtree(d, ignore_errors=True)


def _master(monkeypatch):
    cfg = HydraConfig()
    cfg.system.node_role = "master"
    cfg.dba.enabled = True
    monkeypatch.setattr(cdsp, "_config_provider", lambda: cfg)
    monkeypatch.setattr(cdsp, "_tee_watch", {"offset": None, "head": b""})
    return cfg


def test_watchdog_spots_camilladsp_giving_up_on_the_tee(monkeypatch, tmp_path) -> None:
    _master(monkeypatch)
    log = tmp_path / "camilladsp.log"
    log.write_text("[camilladsp] 02:49:29 INFO CamillaDSP version 4.1.3\nold run\n")
    assert cdsp.check_dba_tee_runtime(log) == ""  # first look skips history
    log.write_text(
        "[camilladsp] 02:50:00 INFO CamillaDSP version 4.1.3\n"
        "[camilladsp] 02:50:27 ERROR Playback error: Aborting playback after too many write attempts\n"
    )  # a new spawn rewrote the log
    assert "Aborting playback" in cdsp.check_dba_tee_runtime(log)
    assert cdsp.check_dba_tee_runtime(log) == ""  # reported once


def test_watchdog_reads_the_first_spawn_in_full_when_the_log_did_not_exist(monkeypatch, tmp_path) -> None:
    _master(monkeypatch)
    log = tmp_path / "camilladsp.log"
    assert cdsp.check_dba_tee_runtime(log) == ""
    log.write_text("x\nERROR Playback error: Aborting playback after too many write attempts\n")
    assert cdsp.check_dba_tee_runtime(log)


def test_watchdog_is_off_without_a_tee(monkeypatch, tmp_path) -> None:
    cfg = _master(monkeypatch)
    cfg.dba.enabled = False
    log = tmp_path / "camilladsp.log"
    log.write_text("Aborting playback after too many write attempts\n")
    assert cdsp.check_dba_tee_runtime(log) == ""


def test_a_runtime_failure_keeps_the_tee_off_across_reconfigures(monkeypatch, tmp_path, caplog) -> None:
    _master(monkeypatch)
    monkeypatch.setattr(cdsp, "tee_runtime_failure", "")
    monkeypatch.setattr(engine, "ensure_runtime_dirs", lambda: None)
    probes = []
    monkeypatch.setattr(cdsp, "probe_dba_tee", lambda: probes.append(1) or "")
    with caplog.at_level(logging.WARNING):
        cdsp.disable_dba_tee_at_runtime("Aborting playback after too many write attempts")
    assert cdsp.dba_tee_config() is None and cdsp.dba_tee_config(include_failed=True) is not None
    mgr = engine.CamillaDSPManager(config_path=tmp_path / "camilladsp.yml")
    cfg = cdsp._config_provider()
    mgr.configure_alsa_cdsp(cfg.audio, cfg.volume, asound_conf_path=tmp_path / "asound.conf")
    assert cdsp.DBA_TEE_PCM not in (tmp_path / "asound.conf").read_text()
    assert probes == []  # no tee test while it is switched off
    assert "Switching to the DAC only" in caplog.text


def _real_aplay() -> str | None:
    path = shutil.which("aplay")
    if not path or not Path("/usr/share/alsa/alsa.conf").exists():
        return None
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=3, check=False).stdout
    except Exception:
        return None
    return path if "version" in out else None


@pytest.mark.skipif(_real_aplay() is None, reason="real alsa-utils aplay not installed")
def test_end_to_end_alsa_file_tee_feeds_the_sender(monkeypatch) -> None:
    """aplay -> plug -> file(null) -> dba_tee_sink.py -> AES67Transmitter -> RTP, at real-time pace."""
    t, rx, d = _tx_with_tee(monkeypatch)
    try:
        conf = d / "asound.conf"
        cmd = cdsp.tee_sink_command(sock=cdsp.DBA_TEE_SOCKET)
        conf.write_text("</usr/share/alsa/alsa.conf>\n" + cdsp.render_dba_tee_pcm("null", cmd))
        env = dict(os.environ, ALSA_CONFIG_PATH=str(conf))
        p = subprocess.Popen(
            [_real_aplay(), "-q", "-D", cdsp.DBA_TEE_PCM, "-t", "raw", "-f", "S32_LE", "-r", "96000", "-c", "2", "-"],
            env=env,
            stdin=subprocess.PIPE,
        )
        chunk = bytes(960 * 8)
        t0 = time.monotonic()
        for i in range(100):  # 1 s of audio at real-time pace
            p.stdin.write(chunk)
            p.stdin.flush()
            time.sleep(max(0.0, t0 + (i + 1) * 0.01 - time.monotonic()))
        p.stdin.close()
        assert p.wait(10) == 0
        pkts = _packets(rx)
        assert len(pkts) >= 1000  # every frame arrived (plus the plugin's drain padding)
        assert t.get_status()["tee"]["streams"] == 1
    finally:
        t.stop()
        rx.close()
        shutil.rmtree(d, ignore_errors=True)
