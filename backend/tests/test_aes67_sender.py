"""The Windows AES67 test sender (tools/aes67_sender) against Hydra's own receiver code."""

from __future__ import annotations

import importlib.util
import itertools
import random
import shutil
import socket
import struct
import sys
import time
from pathlib import Path

import numpy as np
import pytest
from app.audio.aes67 import convert_payload, parse_rtp, parse_sap, parse_sdp

_PATH = Path(__file__).resolve().parents[2] / "tools" / "aes67_sender" / "aes67_sender.py"
_spec = importlib.util.spec_from_file_location("aes67_sender", _PATH)
sender = importlib.util.module_from_spec(_spec)
sys.modules["aes67_sender"] = sender
_spec.loader.exec_module(sender)


def _free_udp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _sdp(**kw):
    base = {
        "name": "t", "dest": "239.69.1.1", "port": 5004, "rate": 48000, "bits": 24, "channels": 2,
        "ptime_ms": 1.0, "ttl": 16, "origin_ip": "192.168.1.9", "session_id": 1,
    }
    return sender.build_sdp(**{**base, **kw})


def _write_wav(path, data: bytes, rate=48000, ch=2, bits=24, extensible=False):
    if extensible:
        fmt = struct.pack("<HHIIHHHHIH14s", 0xFFFE, ch, rate, rate * ch * bits // 8, ch * bits // 8, bits,
                          22, bits, 3, 1, b"\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71")
    else:
        fmt = struct.pack("<HHIIHH", 1, ch, rate, rate * ch * bits // 8, ch * bits // 8, bits)
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(data)) + data
    Path(path).write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)


def test_sdp_is_accepted_by_the_receiver_parser():
    s = parse_sdp(_sdp())
    assert (s.group, s.port, s.encoding, s.sample_rate, s.channels) == ("239.69.1.1", 5004, "L24", 48000, 2)
    assert s.source_ip == "192.168.1.9"
    assert parse_sdp(_sdp(bits=16, rate=96000, channels=8, ptime_ms=0.25)).encoding == "L16"


def test_unicast_sdp_has_no_ttl():
    sdp = _sdp(dest="192.168.1.20")
    assert "c=IN IP4 192.168.1.20\r\n" in sdp
    assert parse_sdp(sdp).group == "192.168.1.20"


def test_sap_packet_round_trips_through_receiver_parser():
    sdp = _sdp()
    ann = parse_sap(sender.sap_packet(sdp, "192.168.1.9", 1234))
    assert ann and ann.sdp == sdp and ann.origin == "192.168.1.9" and not ann.deleted
    assert parse_sap(sender.sap_packet(sdp, "192.168.1.9", 1234, delete=True)).deleted


def test_pack_pcm_l24_and_l16():
    assert sender.pack_pcm([1, -1, 0x7FFFFF], 24) == b"\x00\x00\x01\xff\xff\xff\x7f\xff\xff"
    assert sender.pack_pcm([1, -2], 16) == b"\x00\x01\xff\xfe"


@pytest.mark.parametrize("bits_in,bits_out", [(16, 16), (16, 24), (24, 24), (24, 16), (32, 24)])
@pytest.mark.parametrize("extensible", [False, True])
def test_wav_conversion_keeps_sample_values(tmp_path, bits_in, bits_out, extensible):
    def scale(x):
        return x << (bits_in - 24) if bits_in > 24 else x >> (24 - bits_in)

    vals = [0, 1000, -1000, scale(123456), scale(-123456), (1 << (bits_in - 1)) - 1]
    raw = b"".join(int(v).to_bytes(bits_in // 8, "little", signed=True) for v in vals)
    p = tmp_path / "t.wav"
    _write_wav(p, raw, ch=2, bits=bits_in, extensible=extensible)
    src = sender.WavSource(str(p), bits_out)
    assert (src.rate, src.channels) == (48000, 2)
    out = src.read(3)  # 3 frames x 2 ch
    src.close()
    got = [int.from_bytes(out[i:i + bits_out // 8], "big", signed=True) for i in range(0, len(out), bits_out // 8)]
    want = [v << (bits_out - bits_in) if bits_out >= bits_in else v >> (bits_in - bits_out) for v in vals]
    assert got == want


def test_wav_loops(tmp_path):
    p = tmp_path / "t.wav"
    _write_wav(p, struct.pack("<4h", 1, 2, 3, 4), bits=16)  # 2 frames
    src = sender.WavSource(str(p), 16)
    out = src.read(5)
    assert struct.unpack(">10h", out) == (1, 2, 3, 4, 1, 2, 3, 4, 1, 2)
    src.close()


def test_wav_rejects_garbage(tmp_path):
    p = tmp_path / "x.wav"
    p.write_bytes(b"not a wav file at all")
    with pytest.raises(sender.WavError):
        sender.WavSource(str(p), 24)


def _receive(port, seconds):
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.bind(("127.0.0.1", port))
    rx.settimeout(0.2)
    pkts = []
    end = time.time() + seconds
    while time.time() < end:
        try:
            pkt = parse_rtp(rx.recvfrom(2000)[0])
        except TimeoutError:
            continue
        if pkt:
            pkts.append(pkt)
    rx.close()
    return pkts


def test_builtin_sender_stream_is_valid_and_paced():
    port = _free_udp_port()
    rate, bits, ch = 48000, 24, 2
    snd = sender.RtpSender(print)
    snd.start(source=sender.ToneSource(rate, ch, bits), dest="127.0.0.1", port=port, rate=rate,
              bits=bits, channels=ch, ptime_ms=1.0, ttl=1, iface="")
    pkts = _receive(port, 1.5)
    snd.stop()
    assert not snd.error
    # ~1000 packets/s of 48 frames; allow a loaded CI box to be slow, but never fast
    assert 600 < len(pkts) < 1700
    assert {p.payload_type for p in pkts} == {sender.PAYLOAD_TYPE}
    assert len({p.ssrc for p in pkts}) == 1
    for a, b in itertools.pairwise(pkts):
        assert (b.sequence - a.sequence) & 0xFFFF == 1
        assert (b.timestamp - a.timestamp) & 0xFFFFFFFF == 48
    assert all(len(p.payload) == 48 * 2 * 3 for p in pkts)
    # the payload decodes through the receiver's own converter to a -20 dBFS 1 kHz sine
    stream = parse_sdp(_sdp(origin_ip="127.0.0.1"))
    out = convert_payload(stream, pkts[5].payload)
    assert out is not None and len(out) == 48 * 2 * 3


def test_tone_amplitude_and_frequency():
    src = sender.ToneSource(48000, 1, 16)
    pcm = np.frombuffer(src.read(4800), dtype=">i2").astype(float) / 32767
    assert abs(pcm.max() - sender.TONE_LEVEL) < 0.002
    spec = np.abs(np.fft.rfft(pcm))
    assert abs(np.argmax(spec) * 10 - 1000) <= 10


def test_pink_noise_is_pink_and_in_range():
    # PinkSource draws from the global `random`; unseeded, the peak occasionally exceeded 0.9.
    random.seed(20261220)
    src = sender.PinkSource(48000, 1, 24)
    pcm = np.frombuffer(b"".join(src.read(9600) for _ in range(5)), dtype=np.uint8)
    b = pcm.reshape(-1, 3).astype(np.int64)
    v = (b[:, 0] << 16) | (b[:, 1] << 8) | b[:, 2]
    v = np.where(v >= 1 << 23, v - (1 << 24), v) / (1 << 23)
    assert np.abs(v).max() < 0.9 and v.std() > 0.01
    p = np.abs(np.fft.rfft(v)) ** 2
    f = np.fft.rfftfreq(v.size, 1 / 48000)
    lo, hi = p[(f > 100) & (f < 200)].mean(), p[(f > 3200) & (f < 6400)].mean()
    assert lo / hi > 10  # pink: far more energy per Hz at low frequencies than white would give


def test_sap_announcer_sends_and_withdraws(monkeypatch):
    sent = []

    class FakeSock:
        def setsockopt(self, *a): pass
        def sendto(self, data, addr): sent.append((data, addr))
        def close(self): pass

    monkeypatch.setattr(sender.socket, "socket", lambda *a, **k: FakeSock())
    ann = sender.SapAnnouncer("192.168.1.9")
    ann.start(_sdp())
    time.sleep(0.1)
    ann.stop()
    assert parse_sap(sent[0][0]) and sent[0][1] == (sender.SAP_GROUP, sender.SAP_PORT)
    assert parse_sap(sent[-1][0]).deleted


def test_find_ffmpeg_folder_helper(tmp_path):
    exe = tmp_path / "bin" / ("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
    exe.parent.mkdir()
    exe.write_text("x")
    assert sender.ffmpeg_in_dir(str(tmp_path)) == str(exe)
    assert sender.ffmpeg_in_dir(str(tmp_path / "nope")) == ""
    assert sender.find_ffmpeg(str(exe)) == str(exe)


def test_ffmpeg_command_shape():
    cmd = sender.ffmpeg_command(
        "ffmpeg", source="Tone 1 kHz", path="", dest="239.69.1.1", port=5004, rate=48000, bits=24,
        channels=2, ptime_ms=1.0, ttl=16, iface="192.168.1.9", sdp_file="x.sdp",
    )
    assert "pcm_s24be" in cmd and "-re" in cmd
    assert cmd[-1] == "rtp://239.69.1.1:5004?ttl=16&pkt_size=300&localaddr=192.168.1.9"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
@pytest.mark.parametrize("source,bits", [("Tone 1 kHz", 24), ("Pink noise", 16)])
def test_ffmpeg_sender_produces_stream_hydra_accepts(tmp_path, source, bits):
    port = _free_udp_port()
    sdp_file = str(tmp_path / "s.sdp")
    cmd = sender.ffmpeg_command(
        shutil.which("ffmpeg"), source=source, path="", dest="127.0.0.1", port=port, rate=48000,
        bits=bits, channels=2, ptime_ms=1.0, ttl=1, iface="", sdp_file=sdp_file,
    )
    ff = sender.FfmpegSender(lambda m: None)
    ff.start(cmd, sdp_file)
    try:
        for _ in range(50):
            if ff.read_sdp():
                break
            time.sleep(0.1)
        stream = parse_sdp(ff.sdp)
        assert (stream.sample_rate, stream.channels, stream.encoding) == (48000, 2, f"L{bits}")
        pkts = _receive(port, 1.5)
    finally:
        ff.stop()
    assert len(pkts) > 100
    assert {p.payload_type for p in pkts} == {stream.payload_type}
    assert convert_payload(stream, pkts[10].payload) is not None


def test_search_for_ffmpeg_finds_it_within_depth_and_skips_junk(tmp_path):
    exe = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    deep = tmp_path / "a" / "b" / "c" / "d" / "e"
    deep.mkdir(parents=True)
    (deep / exe).write_text("x")
    skipped = tmp_path / "node_modules"
    skipped.mkdir()
    (skipped / exe).write_text("x")
    near = tmp_path / "tools" / "ffmpeg-7" / "bin"
    near.mkdir(parents=True)
    (near / exe).write_text("x")
    # os.walk order is filesystem dependent, so either copy within depth may be found first
    assert sender.search_for_ffmpeg([(str(tmp_path), 5)]) in {str(near / exe), str(deep / exe)}
    assert sender.search_for_ffmpeg([(str(tmp_path / "a"), 2)]) == ""  # too deep
    assert sender.search_for_ffmpeg([(str(tmp_path / "missing"), 3)]) == ""
    assert sender.search_for_ffmpeg([(str(skipped), 1)]) == str(skipped / exe)  # explicit root is searched


def test_search_for_ffmpeg_can_be_cancelled(tmp_path):
    (tmp_path / "x").mkdir()
    cancel = sender.threading.Event()
    cancel.set()
    assert sender.search_for_ffmpeg([(str(tmp_path), 3)], cancel=cancel) == ""


# --- S32 -> L24 conversion on the Master's AES67 transmitter ---------------------------------


def _l24_values(b: bytes) -> np.ndarray:
    u = np.frombuffer(b, dtype=np.uint8).reshape(-1, 3).astype(np.int64)
    v = (u[:, 0] << 16) | (u[:, 1] << 8) | u[:, 2]
    return np.where(v >= 1 << 23, v - (1 << 24), v)


def test_s32_to_l24_is_bit_exact_for_audio_that_is_already_24_bit():
    from app.renderers.aes67_tx import encode_pcm_to_aes67

    v24 = np.array([0, 1, -1, 123456, -123456, 8388607, -8388608], dtype=np.int64)
    pcm = (v24 << 8).astype("<i4").tobytes()
    assert (_l24_values(encode_pcm_to_aes67(pcm, in_sample_bytes=4, encoding="L24")) == v24).all()


def test_s32_to_l24_dither_keeps_sub_lsb_information():
    from app.renderers.aes67_tx import encode_pcm_to_aes67

    # A constant half-LSB (24-bit) offset: truncation would turn it into exactly 0.
    pcm = np.full(200_000, 128, dtype="<i4").tobytes()
    v = _l24_values(encode_pcm_to_aes67(pcm, in_sample_bytes=4, encoding="L24"))
    assert abs(v.mean() - 0.5) < 0.02
    assert set(np.unique(v)) <= {-1, 0, 1, 2}  # noise stays within +/-1 LSB of the true value


def test_s32_to_l24_error_is_small_and_never_wraps_at_full_scale():
    from app.renderers.aes67_tx import encode_pcm_to_aes67

    rng = np.random.default_rng(1)
    x = rng.integers(-(1 << 31), 1 << 31, 50_000, dtype=np.int64)
    x[:2] = [(1 << 31) - 1, -(1 << 31)]
    v = _l24_values(encode_pcm_to_aes67(x.astype("<i4").tobytes(), in_sample_bytes=4, encoding="L24"))
    # dither may nudge a full-scale sample by one step, but it must clip, never wrap
    assert v[0] >= (1 << 23) - 2 and v[1] <= -(1 << 23) + 1 and v.min() >= -(1 << 23)
    assert v.max() <= (1 << 23) - 1
    assert np.abs(v - (x / 256.0)).max() <= 2.0


def test_s32_to_l24_dither_is_independent_of_the_signal():
    from app.renderers.aes67_tx import encode_pcm_to_aes67

    # A slow quiet ramp: truncation error would be a sawtooth locked to the signal.
    x = (np.arange(100_000) * 3 + 5).astype("<i4")
    v = _l24_values(encode_pcm_to_aes67(x.tobytes(), in_sample_bytes=4, encoding="L24"))
    err = v - x / 256.0
    assert abs(err.mean()) < 0.02
    assert abs(np.corrcoef(err, x)[0, 1]) < 0.02
