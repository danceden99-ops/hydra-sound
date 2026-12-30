"""The low-delay rear receiver: clock fit, sample ring, playout position, Master feed."""

from __future__ import annotations

import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Self

import numpy as np
import pytest
from app.audio import camilladsp as cdsp
from app.audio import native
from app.config import DBAConfig, HydraConfig, PTPConfig
from app.output import engine
from app.renderers import aes67_tx, rear_engine, rear_receiver
from app.renderers.aes67 import AES67Renderer
from app.renderers.rear_engine import (
    ClockLine,
    Engine,
    EngineConfig,
    SampleRing,
    decode,
    unwrap,
)
from app.system.dac_status import DacStatus

RATE = 96000


def test_clock_line_finds_offset_and_drift_through_noise() -> None:
    line = ClockLine(RATE, 20.0)
    rng = np.random.default_rng(3)
    true = lambda n: 1.5 + n / RATE * (1 + 60e-6)
    for i in range(1200):
        n = i * RATE * 0.05
        line.add(n, true(n) + rng.uniform(-2e-4, 2e-4))
    n = 1201 * RATE * 0.05
    assert line.time_of(n) == pytest.approx(true(n), abs=3e-4)
    assert line.slope * RATE * 1e6 == pytest.approx(60, abs=50)
    assert line.frames_at(line.time_of(n)) == pytest.approx(n, abs=0.01)


def test_clock_line_ignores_one_bad_reading_but_follows_a_jump() -> None:
    line = ClockLine(RATE, 20.0)
    for i in range(50):
        line.add(i * 4800, i * 0.05)
    assert line.add(50 * 4800, 2.5 + 0.02) is False
    assert line.time_of(50 * 4800) == pytest.approx(2.5, abs=1e-6)
    results = [line.add(i * 4800, i * 0.05 + 0.1) for i in range(51, 131)]
    assert results.count(True) == 1
    assert line.time_of(130 * 4800) == pytest.approx(6.6, abs=1e-6)


def test_ring_reads_what_was_written_and_silence_elsewhere() -> None:
    ring = SampleRing()
    ring.reset(-50)
    ramp = np.repeat(np.arange(1, 201, dtype=np.int32)[:, None] * 1000, 2, axis=1)
    assert ring.write(-50, ramp) == 0
    out = np.frombuffer(ring.read(-50.0, 1.0, 100).tobytes(), "<i4").reshape(-1, 2)
    assert np.array_equal(out, ramp[:100])
    half = ring.read(-49.5, 1.0, 4)
    assert half[:, 0].tolist() == [1500, 2500, 3500, 4500]
    ring.clear_before(0)
    assert not ring.read(-50.0, 1.0, 49).any()
    assert ring.write(-10, ramp[:20]) == 10  # half of it is too late
    assert ring.end == 150


def test_decode_and_unwrap() -> None:
    l24 = bytes([0x12, 0x34, 0x56, 0xFF, 0xFF, 0xFF])
    assert decode(l24, 24, 2, 0).tolist() == [[0x12345600, -256]]
    assert decode(b"\x7f\xff", 16, 1, 0).tolist() == [[0x7FFF0000, 0x7FFF0000]]
    assert unwrap(5, (1 << 32) - 3) == (1 << 32) + 5
    assert unwrap((1 << 32) - 3, 5) == -3


def _engine(events: list, **kw) -> Engine:
    cfg = EngineConfig(
        group="239.1.1.1", port=5004, rate=RATE, bits=24, channels=2, device="hw:9,0", camilla=["x"], chunk=1024, **kw
    )
    eng = Engine(cfg, emit=lambda **ev: events.append(ev), clock_ns=lambda: 1_800_000_000_000_000_000)
    eng.next_adapt = eng.next_report = eng.next_level = eng.stream_t0 = 0.0
    return eng


def test_each_sample_is_placed_by_the_front_dac_clock() -> None:
    """The front plays timestamp n at 0.2 s + n/rate; the rear must hand over what belongs 3 ms later."""
    events: list = []
    eng = _engine(events)
    ramp = np.arange(1, 40001, dtype=np.int64) << 8
    pcm = b"".join(int(v >> 8).to_bytes(3, "big") * 2 for v in ramp)
    eng._store(0, pcm, now=0.0)
    for i in range(20):
        eng.front.add(i * 960, 0.2 + i * 0.01)
    out = np.frombuffer(eng._next_block(0.2 + 0.003 + 0.1, 8), "<i4").reshape(-1, 2)
    assert out[0, 0] / 256 == pytest.approx(9601, abs=0.5)
    assert events[0]["ev"] == "start"


def test_audio_that_is_always_late_first_shrinks_blocks_then_plays_later() -> None:
    events: list = []
    eng = _engine(events)
    eng.streaming = True
    now = 0.0

    def half_second(late: int) -> None:
        nonlocal now
        now += 0.51
        eng.late_now, eng.slack_now = late, -0.010 if late else 0.0
        eng._adapt(now)
        if eng.switch_to:
            eng.cfg.chunk, eng.switch_to = eng.switch_to, 0

    for _ in range(3 * rear_engine.LATE_TIMES):
        half_second(RATE // 50)
    assert [e["ev"] for e in events] == ["blocks", "blocks", "late"]
    assert eng.cfg.chunk == rear_engine.MIN_CHUNK
    assert eng.extra == pytest.approx(0.014)
    for _ in range(130):  # a minute without trouble
        half_second(0)
    assert eng.extra == 0.0


def test_one_hiccup_of_the_sender_changes_nothing() -> None:
    events: list = []
    eng = _engine(events)
    eng.streaming = True
    for i in range(1, 100):
        eng.late_now, eng.slack_now = (RATE // 20, -0.05) if i % 25 == 0 else (0, 0.0)
        eng._adapt(i * 0.51)
    assert events == [] and eng.extra == 0.0 and eng.switch_to == 0


def test_large_blocks_after_dropouts_are_given_up_again() -> None:
    """Dropouts raise the block size; if the audio is then late, smaller ones are tried after a minute."""
    events: list = []
    eng = _engine(events)
    eng.streaming = True
    eng.cfg.chunk = eng.chunk_floor = 2048
    eng.xruns.append(10.0)
    for i in range(1, 60):  # up to 30 s: too soon after the dropout
        eng.late_now, eng.slack_now = RATE // 100, -0.01
        eng._adapt(10.0 + i * 0.51)
    assert eng.switch_to == 0
    for i in range(8):
        eng.late_now, eng.slack_now = RATE // 100, -0.01
        eng._adapt(80.0 + i * 0.51)
        if eng.switch_to:
            break
    assert eng.switch_to == 1024
    eng.cfg.chunk, eng.switch_to = 2048, 0
    eng.last_rx = 100.0
    eng._end_if_idle(110.0)
    assert eng.switch_to == eng.start_chunk == 1024


def test_chunk_size_is_changed_in_the_config_file(tmp_path) -> None:
    path = tmp_path / "camilladsp.yml"
    path.write_text("devices:\n  samplerate: 96000\n  chunksize: 1024\n  target_level: 1024\nfilters: {}\n")
    eng = _engine([])
    eng.cfg.camilla = ["camilladsp", str(path)]
    eng._use_chunk(512)
    assert "  chunksize: 512\n  target_level: 512\n" in path.read_text()


def test_sender_report_carries_the_play_time() -> None:
    sr = aes67_tx.build_sender_report(7, 0x1_0000_0005, 1_800_000_000_250_000_000, 3, 4)
    b0, pt, length, ssrc, sec, frac, ts, _p, _o = struct.unpack("!BBHIIIIII", sr)
    assert (b0, pt, length, ssrc, ts) == (0x80, 200, 6, 7, 5)
    assert sec - rear_engine.NTP_EPOCH == 1_800_000_000
    assert frac / 2**32 == pytest.approx(0.25)


def test_fast_tee_audio_is_stamped_by_dac_position_and_timed(tmp_path, monkeypatch) -> None:
    """A block lost on the way leaves a hole; everything else keeps its place."""
    monkeypatch.setattr(cdsp, "DBA_TEE_SOCKET", tmp_path / "tee.sock")
    cfg = HydraConfig()
    monkeypatch.setattr(aes67_tx, "dba_tee_config", lambda: cfg)
    dac = DacStatus(True, hw_ptr=100, appl_ptr=960, trigger_time="1", delay=880, rate=RATE)
    monkeypatch.setattr(aes67_tx, "read_dac_status", lambda _d: dac)
    rtp, rtcp = (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2))
    for port in range(45000, 45100, 2):
        try:
            rtp.bind(("127.0.0.1", port))
            rtcp.bind(("127.0.0.1", port + 1))
            break
        except OSError:
            continue
    rtp.settimeout(2)
    rtcp.settimeout(2)
    tx = aes67_tx.AES67Transmitter()
    dba = DBAConfig(aes67_multicast_group="127.0.0.1", aes67_port=port)
    assert tx.start(dba, PTPConfig(), capture_device=aes67_tx.TEE_SOURCE)
    try:
        out = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        for pos in (0, 960, 2880):  # the block at 1920 is missing
            msg = b"B" + aes67_tx._FAST_HDR.pack(RATE, 2, 32, 8, 77, pos) + bytes(960 * 8)
            out.sendto(msg, str(tmp_path / "tee.sock"))
        stamps = [struct.unpack_from("!I", rtp.recv(2000), 4)[0] for _ in range(30)]
        report = rtcp.recv(200)
    finally:
        tx.stop()
    rel = [(s - stamps[0]) & 0xFFFFFFFF for s in stamps]
    assert rel == [*range(0, 1920, 96), *range(2880, 3840, 96)]
    # 880 of 960 frames are still to be played: the DAC has played 80, not the 100 of hw_ptr.
    assert (struct.unpack_from("!I", report, 16)[0] - stamps[0]) & 0xFFFFFFFF == 80


def test_played_uses_the_delay_only_when_it_makes_sense() -> None:
    assert DacStatus(True, 1000, 3000, "", delay=2100).played == 900
    assert DacStatus(True, 1000, 3000, "", delay=None).played == 1000
    assert DacStatus(True, 1000, 3000, "", delay=1500).played == 1000


def test_plugin_build_failure_is_reported_not_raised(tmp_path, monkeypatch) -> None:
    src = tmp_path / "bad.c"
    src.write_text("this is not C")
    path, why = native.build_tee_plugin(tmp_path, src)
    assert path is None
    assert why
    monkeypatch.setenv("HYDRA_DISABLE_FAST_TEE", "1")
    assert native.build_tee_plugin(tmp_path)[0] is None


@pytest.mark.skipif(
    not (shutil.which("gcc") and shutil.which("aplay") and Path("/usr/include/alsa/pcm_external.h").exists()),
    reason="needs gcc, the ALSA headers and aplay",
)
def test_real_plugin_copies_every_frame(tmp_path) -> None:
    plugin, why = native.build_tee_plugin(tmp_path / "native")
    assert plugin, why
    sock = tmp_path / "t.sock"
    conf = cdsp.render_fast_tee_pcm("null", plugin, sock)
    (tmp_path / ".asoundrc").write_text(conf)
    rx = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    rx.bind(str(sock))
    rx.settimeout(1.0)
    pcm = np.random.default_rng(1).integers(-(2**31), 2**31, (RATE // 4, 2), dtype=np.int64).astype("<i4").tobytes()
    got: list[tuple[int, bytes]] = []

    def collect() -> None:
        try:
            while True:
                msg = rx.recv(1 << 18)
                got.append((aes67_tx._FAST_HDR.unpack_from(msg, 1)[5], msg[1 + aes67_tx._FAST_HDR.size :]))
        except TimeoutError:
            pass

    t = threading.Thread(target=collect)
    t.start()
    res = subprocess.run(
        ["aplay", "-q", "-D", cdsp.DBA_TEE_PCM, "-t", "raw", "-f", "S32_LE", "-r", str(RATE), "-c", "2", "-"],
        input=pcm, env={**os.environ, "HOME": str(tmp_path)}, capture_output=True, timeout=20, check=False,
    )  # fmt: skip
    t.join()
    if res.returncode:
        pytest.skip(f"this ALSA cannot run the test: {res.stderr.decode()[-200:]}")
    pos = 0
    for first, block in got:
        assert first == pos
        pos += len(block) // 8
    assert b"".join(b for _p, b in got)[: len(pcm)] == pcm


def _slave_cfg() -> HydraConfig:
    cfg = HydraConfig()
    cfg.system.node_role = "slave_dba"
    cfg.renderers.aes67.enabled = True
    cfg.renderers.aes67.ptp_synced = True
    return cfg


def test_renderer_uses_the_engine_and_falls_back(monkeypatch) -> None:
    started: list[str] = []

    class FakeReceiver:
        streaming = False

        def __init__(self, cfg, stream, on_event, read_clock) -> None:
            self.on_event = on_event

        def start(self) -> None:
            started.append("engine")

        def stop(self) -> None:
            started.append("stopped")

        def alive(self) -> bool:
            return True

    monkeypatch.setattr("app.renderers.aes67.RearReceiver", FakeReceiver)
    monkeypatch.setattr("app.renderers.netaudio.NetworkAudioRenderer.start", lambda *_a: started.append("old") or True)
    monkeypatch.setattr("app.renderers.aes67.engine_available", lambda _c: "")
    r = AES67Renderer()
    r._start_sap = lambda _rc: None
    posted: list = []
    r._post_async = posted.append
    assert r.start(_slave_cfg(), "camilladsp")
    assert started == ["engine"]
    r._on_engine_event("start")
    assert r.connection_status == "connected"
    r._on_engine_event("end")
    assert [p["event"] for p in posted] == ["play", "stop"]
    assert r.suspend()
    r.resume()
    assert started == ["engine", "stopped", "engine"]
    r._on_engine_event("gave_up")
    assert started[-1] == "old"
    started.clear()
    standalone = _slave_cfg()
    standalone.system.node_role = "standalone"
    AES67Renderer().start(standalone, "camilladsp")
    assert started == ["old"]


def test_engine_is_not_used_without_a_readable_dac(monkeypatch) -> None:
    monkeypatch.setattr(rear_receiver.shutil, "which", lambda _n: "/usr/bin/camilladsp")
    monkeypatch.setattr(rear_receiver, "card_dir", lambda _d: None)
    assert "cannot be read" in rear_receiver.engine_available(_slave_cfg())
    monkeypatch.setattr(rear_receiver, "card_dir", lambda _d: Path("/"))
    assert rear_receiver.engine_available(_slave_cfg()) == ""


def test_unchanged_settings_do_not_rewrite_files(tmp_path, monkeypatch) -> None:
    import asyncio

    cfg = _slave_cfg()
    monkeypatch.setattr(cdsp, "_config_provider", lambda: cfg)
    monkeypatch.setattr(cdsp, "CAMILLA_WS_PORT", 1)
    mgr = engine.CamillaDSPManager(config_path=tmp_path / "camilladsp.yml")
    writes: list[int] = []

    def configure(audio, volume, **_k) -> None:
        writes.append(1)
        mgr.template_path.write_text(mgr.render_cdsp_template(audio, volume))

    monkeypatch.setattr(mgr, "configure_alsa_cdsp", configure)
    apply = lambda: asyncio.run(mgr.apply_rear_dba_live(cfg.audio, cfg.volume))
    assert [apply(), apply()] == ["idle", "unchanged"]
    cfg.dba.rear_delay_ms += 1
    assert apply() == "idle"
    assert len(writes) == 2


def test_engine_config_survives_the_trip_through_json(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    cfg = _slave_cfg()
    rec = rear_receiver.RearReceiver(cfg, cfg.renderers.aes67.stream(), lambda _k: None, lambda: {"port_state": "SLAVE", "offset_ns": -4668.0, "mean_path_delay_ns": 150371.0})
    parsed = EngineConfig(**json.loads(rec._args()))
    assert parsed.chunk == rear_receiver.start_chunk(parsed.rate)
    assert parsed.camilla[-1] == str(tmp_path / "camilladsp.yml")
    text = (tmp_path / "camilladsp.yml").read_text()
    assert f"chunksize: {parsed.chunk}" in text
    assert "$" not in text



@pytest.mark.parametrize(
    ("data", "text", "bad"),
    [
        ({"port_state": "SLAVE", "offset_ns": -4668.0, "mean_path_delay_ns": 150371.0}, "-4.7 us, path delay 150 us", False),
        ({"port_state": "SLAVE", "offset_ns": 900000.0}, "+900.0 us", True),
        ({"port_state": "LISTENING"}, "not locked on this box (state LISTENING)", True),
        ({}, "could not be read", False),
        (None, "not running", True),
    ],
)
def test_timing_line_reports_the_ptp_clock(data, text, bad) -> None:
    cfg = _slave_cfg()
    rec = rear_receiver.RearReceiver(cfg, cfg.renderers.aes67.stream(), lambda _k: None, lambda: data)
    note, warn = rec._clock_note()
    assert text in note
    assert warn is bad


def test_clock_line_reports_how_noisy_its_readings_were() -> None:
    line = ClockLine(RATE, 20.0)
    for i in range(10):
        line.add(i * RATE, float(i))
    line.take_noise()
    line.add(10 * RATE, 10.002)  # 2 ms off, still accepted
    line.add(11 * RATE, 11.010)  # 10 ms off, refused
    worst, refused = line.take_noise()
    assert worst == pytest.approx(0.010, abs=0.001)
    assert refused == 1
    assert line.take_noise() == (0.0, 0)


def test_timing_line_describes_jumps() -> None:
    ev = {"jump_ms": [1.4, -1.2], "front_noise_ms": 0.8, "dac_noise_ms": 0.3,
          "front_refused": 1, "dac_refused": 0, "clock_ppm": -12.0}
    note = rear_receiver._jump_note(ev)
    assert "jump sizes +1.40, -1.20 ms" in note
    assert "Master reports 0.80 ms (1 refused)" in note
    assert "-12 ppm" in note
    assert rear_receiver._jump_note({}) == ""


def _sub_cfg(**mc) -> HydraConfig:
    cfg = HydraConfig()
    cfg.renderers.aes67.enabled = cfg.renderers.aes67.sub_receiver = True
    cfg.renderers.aes67.sample_rate = 48000
    cfg.audio.device_id = "hw:0,0"
    if mc:
        cfg = HydraConfig.model_validate({**cfg.model_dump(), **mc})
    return cfg


def test_sub_receiver_has_no_dba_filters(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    cfg = _sub_cfg()
    monkeypatch.setattr(cdsp, "_config_provider", lambda: cfg)
    cfg.audio.resample_enabled = True
    cfg.volume.mode = "software"
    rec = rear_receiver.RearReceiver(cfg, cfg.renderers.aes67.stream(), lambda _k: None, dict)
    args = EngineConfig(**json.loads(rec._args()))
    assert args.need_reports and args.device == "hw:0,0" and args.rate == 48000
    text = (tmp_path / "camilladsp.yml").read_text()
    assert "dba_" not in text and "$" not in text
    assert "resampler" not in text and "capture_samplerate" not in text and "samplerate: 48000" in text
    assert "master_volume" in text


def test_sub_receiver_plays_to_a_pair_of_a_multichannel_interface(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(rear_receiver.shutil, "which", lambda _n: "/usr/bin/camilladsp")
    monkeypatch.setattr(rear_receiver, "card_dir", lambda _d: Path("/"))
    cfg = _sub_cfg(
        multichannel={"enabled": True, "device_id": "hw:4,0", "device_channels": 6, "matrix": {"input_a": ["bus1"], "input_b": []}},
        outputs=[{"id": "bus1", "channel_offset": 2}],
    )
    monkeypatch.setattr(cdsp, "_config_provider", lambda: cfg)
    assert rear_receiver.engine_available(cfg) == ""
    rec = rear_receiver.RearReceiver(cfg, cfg.renderers.aes67.stream(), lambda _k: None, dict)
    assert EngineConfig(**json.loads(rec._args())).device == "hw:4,0"
    text = (tmp_path / "camilladsp.yml").read_text()
    assert "channels: 6" in text and "dest: 2" in text and "dest: 3" in text and "dest: 0" not in text
    cfg.outputs[0].transport = "aes67"
    assert "sends AES67 too" in rear_receiver.engine_available(cfg)


def test_sub_receiver_gives_up_without_play_time_reports() -> None:
    said: list[dict] = []
    eng = Engine(
        EngineConfig("239.1.1.1", 5004, 48000, 24, 2, "x", ["c"], 512, need_reports=True), emit=lambda **ev: said.append(ev)
    )
    eng.streaming = True
    eng.stream_t0 = 0.0
    eng._check_reports(4.0)
    assert not said
    eng.wrong_clock = 40.0  # PTP has not set the clock yet: wait, do not give up
    eng._check_reports(6.0)
    assert not said  # the warning about the clocks has its own place, see test_clock_step.py
    eng.wrong_clock = None
    eng._check_reports(12.0)
    assert said[-1]["ev"] == "no_reports"
    said.clear()
    eng._check_reports(20.0)
    assert not said


def test_only_a_standalone_box_is_a_sub_receiver(monkeypatch) -> None:
    started: list[str] = []
    monkeypatch.setattr("app.renderers.netaudio.NetworkAudioRenderer.start", lambda *_a: started.append("old") or True)
    cfg = _sub_cfg()
    cfg.system.node_role = "master"
    AES67Renderer().start(cfg, "camilladsp")
    assert started == ["old"]


def test_clock_line_is_not_moved_by_a_driver_that_reports_other_places_for_seconds() -> None:
    """As an ODROID-C2 does (log of 2026-12-24): a few ms of noise, and 3-5 ms off for seconds at a time."""
    rng = np.random.default_rng(3)
    line = ClockLine(RATE, 60.0)
    until, off, worst, moved, step, last = 0.0, 0.0, 0.0, 0, 0.0, None
    for i in range(46000):  # ten minutes
        t = i * 0.013
        if t > until:  # about a third of the time off
            off = 0.0 if off else rng.uniform(0.003, 0.0055)
            until = t + (rng.uniform(2, 10) if off else rng.uniform(5, 20))
        true = t * RATE * (1 - 50e-6)
        moved += line.add(true - (off + rng.uniform(0, 0.0026)) * RATE, t)
        if i % 20 == 0:
            err = line.time_of(true) - t
            if t > 300.0:
                worst = max(worst, abs(err - 0.0013))
                step = max(step, abs(err - last))
            last = err
    assert moved == 0
    assert worst < 0.0015
    assert step < 0.001


def test_the_queue_is_whole_chunks() -> None:
    """Part of a chunk left in CamillaDSP is filled up with silence when the next bytes are late."""
    eng = Engine(EngineConfig(group="239.69.10.1", port=5004, rate=96000, bits=24, channels=2, device="hw:2,0", camilla=["x"], chunk=1024), emit=lambda **_k: None)
    for chunk in (128, 256, 512, 1024, 2048):
        eng.cfg.chunk = chunk
        for buffer in (0, chunk, 2 * chunk, 4 * chunk, 4608, 5000, 32768):
            eng.dac_buffer = buffer
            assert eng.queue >= chunk and eng.queue % chunk == 0


# ------------------------------------------------------------------ CamillaDSP pauses the DAC when no audio comes


def _ramp(ts: int, n: int) -> bytes:
    """Every sample says which one it is."""
    return np.repeat((np.arange(ts, ts + n) % (1 << 22)).astype(">u4"), 2).view(np.uint8).reshape(-1, 4)[:, 1:].tobytes()


def _played_wrong(log: str, origin: float, lead: float) -> list[tuple[float, float]]:
    """(when, error in ms) of every block the DAC played."""
    out, runs, blocks = [], [], []
    for line in Path(log).read_text().splitlines():
        kind, *rest = line.split()
        if kind == "start":
            runs.append([int(rest[0]), float(rest[1]), None])
        elif kind == "stop":
            runs[-1][2] = int(rest[0])
        else:
            blocks.append((int(rest[0]), int(rest[1]) >> 8, len(runs), float(rest[2])))
    for at, value, run, handed in blocks:
        for start, t, end in runs[max(0, run - 2) : run + 2]:
            if value > 0 and at >= start and (end is None or at < end) and t <= handed + 0.2:
                when = t + (at - start) / RATE - origin
                off = ((when - lead - 0.003) * RATE - value + (1 << 21)) % (1 << 22) - (1 << 21)
                out.append((when, off / RATE * 1000))
                break
    return out


def _busy_run(folder: Path, patch: pytest.MonkeyPatch, chunk: int, stalls: dict[float, float]) -> None:
    """One run of the receiver with those stalls, against the fake CamillaDSP and DAC, in real time."""
    import fake_camilla

    state, config = str(folder / "dac"), folder / "c.yml"
    config.write_text(f"devices:\n  samplerate: {RATE}\n  chunksize: {chunk}\n  target_level: {chunk}\n")
    patch.setattr(rear_engine, "read_dac_status", lambda _dev: fake_camilla.status(state))
    events, lead, rate = [], 0.080, RATE
    command = [sys.executable, fake_camilla.__file__, state, str(config)]
    e = Engine(EngineConfig(group="", port=1, rate=rate, bits=24, channels=2, device="hw:9", camilla=command, chunk=chunk), emit=lambda **ev: events.append(ev), clock_ns=time.monotonic_ns)
    e.parent = os.getppid()
    e.next_adapt = e.next_report = e.next_level = e.stream_t0 = 0.0
    origin, began, todo = time.monotonic() - e.now(), e.now() + 0.8, dict(stalls)
    sent = reported = int(began * rate)

    def receive(*_a) -> None:
        nonlocal sent, reported
        now = e.now()
        while sent + 960 <= now * rate:
            e._store(sent, _ramp(sent, 960), now)
            sent += 960
        if e.streaming and sent - reported > rate // 5:
            reported = sent
            e.reports += 1
            e.front.add(sent, sent / rate + lead)
        for at in [at for at in todo if now >= at]:
            time.sleep(todo.pop(at))

    real = rear_engine.select.select
    patch.setattr(rear_engine.select, "select", lambda r, w, x, t: (time.sleep(min(t, 0.004)), ([1], [], []))[1] if r else real(r, w, x, t))
    e._receive = receive
    threading.Timer(9.0, lambda: setattr(e, "stop", True)).start()
    why = e._run_dsp([None])
    e._kill_dsp()
    assert why == "" and not todo
    assert not [x for x in events if x["ev"] in ("xrun", "blocks", "dsp_stopped", "note")], events
    assert e.pauses <= len(stalls)
    said = [x for x in events if x["ev"] == "stall"]
    assert len(said) == e.pauses and all("while taking in packets" in x["why"] for x in said), said
    score = [sum(c) for c in zip(*(x["score_s"] for x in events if x["ev"] == "timing"), strict=True)]
    assert not score or score[0] >= score[3] >= score[2] >= score[1]
    wrong = _played_wrong(state + ".log", origin, lead)
    after = [t for t in stalls if t]
    bad = [(round(t, 3), round(off, 2)) for t, off in wrong if t > 3 and abs(off) > 0.5 and not any(-0.05 < t - s < stalls[s] + 0.25 for s in after)]
    assert len(wrong) > 7 * rate / chunk and not bad, bad[:10]


class _StallWatch:
    """The longest time this machine itself stood still (a sleeping thread woke that much too late)."""

    def __enter__(self) -> Self:
        self.worst, self._stop = 0.0, threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()
        return self

    def _watch(self) -> None:
        last = time.monotonic()
        while not self._stop.wait(0.002):
            now = time.monotonic()
            self.worst, last = max(self.worst, now - last - 0.002), now

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        self._thread.join()


ATTEMPTS = 4
MACHINE_STALL_S = 0.008  # a stall of its own this long can make the fake DAC run dry


@pytest.mark.parametrize(("chunk", "stalls"), [(1024, {4.0: 0.015, 5.5: 0.03, 7.0: 0.045}), (1024, {4.0: 0.12}), (2048, {4.0: 0.03, 5.5: 0.06})])
def test_a_busy_moment_costs_only_that_moment(tmp_path, chunk, stalls) -> None:
    """The ODROID stands still for a few hundredths of a second now and then. CamillaDSP then pauses the DAC. This was
    taken for a dropout with counters that start again, and cost two seconds and often a chain of more dropouts.

    The run is in real time, so a loaded test machine can cause dropouts of its own. A run that fails is tried again;
    if every try fails and the machine itself stood still in each, the test cannot judge and is skipped."""
    stalled = []
    for attempt in range(ATTEMPTS):
        folder = tmp_path / str(attempt)
        folder.mkdir()
        with pytest.MonkeyPatch.context() as patch, _StallWatch() as watch:
            try:
                _busy_run(folder, patch, chunk, stalls)
                return
            except AssertionError as failed:
                error = failed
        stalled.append(watch.worst)
    if min(stalled) > MACHINE_STALL_S:
        pytest.skip(f"this machine stood still for up to {max(stalled) * 1000:.0f} ms during every try")
    raise error


@pytest.mark.parametrize(("seq_step", "lost"), [(1, 0), (41, 40)])
def test_a_gap_says_whether_packets_were_lost_or_never_sent(seq_step, lost) -> None:
    events: list = []
    eng = _engine(events)

    def packet(seq: int, ts: int, value: int) -> bytes:
        sample = value.to_bytes(3, "big", signed=True)
        return struct.pack("!BBHII", 0x80, 96, seq & 0xFFFF, ts & 0xFFFFFFFF, 1) + sample * 2 * 960

    class Sock:
        def __init__(self, packets=()) -> None:
            self.packets = list(packets)

        def recvfrom(self, _n):
            if not self.packets:
                raise BlockingIOError
            return self.packets.pop(0), ("192.0.2.1", 5004)

    ts, gap = eng._ts_now(eng.now()), RATE // 10
    first = packet(65535, ts, 0)
    second = packet(65535 + seq_step, ts + 960 + gap, 1 << 22)  # 100 ms later, half of full scale
    eng._receive(Sock([first, second]), Sock())
    gaps = [e for e in events if e["ev"] == "gap"]
    assert gaps == [{"ev": "gap", "ms": 100.0, "packets_lost": lost, "before_db": -200.0, "after_db": -6.0}]


def test_gap_line_in_the_log(caplog) -> None:
    receiver = rear_receiver.RearReceiver.__new__(rear_receiver.RearReceiver)
    receiver.name = "rear"
    with caplog.at_level("INFO"):
        receiver._handle({"ev": "gap", "ms": 186.0, "packets_lost": 0, "before_db": -200.0, "after_db": -12.3})
    assert "rear audio gap: 186.0 ms missing; no packet was lost" in caplog.text
    assert "just before silence, just after -12.3 dBFS" in caplog.text
    assert caplog.records[-1].levelname == "INFO"


@pytest.mark.parametrize(
    ("change", "key"),
    [
        ({"gap": 0.012}, "player"),
        ({"queued": 0.011}, "cpu"),
        ({"woke": 0.012}, "woke"),
        ({"audio": 0.012, "cpu": 0.012}, "own"),
        ({"write": 0.012}, "full"),
        ({"status": 0.012}, "driver"),
        ({"network": 0.012}, "held"),
    ],
)
def test_the_cause_of_a_stall(change, key) -> None:
    parts = dict.fromkeys(("asleep", "woke", "status", "audio", "write", "network", "other"), 0.0) | {"asleep": 0.0107}
    parts |= {k: v for k, v in change.items() if k in parts}
    block = {"gap": 0.023, "cpu": 0.0005, "queued": 0.0, "parts": parts} | {k: v for k, v in change.items() if k not in parts}
    assert rear_engine.stall_cause(block, 1024 / 96000)[0] == key


def test_the_loop_watch_tells_sleep_from_waking_late() -> None:
    watch = rear_engine.LoopWatch()
    time.sleep(0.03)
    watch.lap("asleep", 0.01)
    watch.block()
    block = watch.worst()
    assert block["parts"]["asleep"] == pytest.approx(0.01) and block["parts"]["woke"] >= 0.019
    assert block["cpu"] < 0.02


def test_how_close_the_sound_was() -> None:
    eng = _engine([])
    for off, seconds in ((0.0001, 8.0), (0.0008, 1.0), (0.002, 0.5), (0.0, 0.5)):
        eng._judge(off, seconds)
    assert eng.st["score"] == [10.0, 8.5, 8.5, 9.5] and eng.st["spells"] == [1.5]


def test_stall_line_in_the_log(caplog) -> None:
    receiver = rear_receiver.RearReceiver.__new__(rear_receiver.RearReceiver)
    receiver.name, receiver._proc = "rear", None
    parts = {"asleep": 10.6, "woke": 12.1, "status": 0.4, "audio": 0.9, "write": 0.1, "network": 0.0, "other": 0.0}
    with caplog.at_level("INFO"):
        receiver._handle({"ev": "stall", "why": "the system woke the receiver too late", "gap_ms": 24.0, "limit_ms": 21.3, "cpu_ms": 1.4, "queued_ms": 0.1, "core": 0, "parts": parts})
    assert "rear stall: 24.0 ms between two blocks of audio (two blocks are 21.3 ms); the system woke" in caplog.text
    assert "[ms: planned wait 10.6, woken late by 12.1, audio 0.9; computing 1.4, waiting for a core 0.1; on core 0]" in caplog.text


_MEMORY_PROBE = """
import json, mmap, re
from app.renderers import rear_engine as r

unused = mmap.mmap(-1, 300 << 20)  # stands for the work areas numpy's math library reserves on ARM64
ring = r.SampleRing()
r._stay_ready()
status = dict(line.split(":", 1) for line in open("/proc/self/status"))
code = []  # (size, in memory) of every mapped program file
for block in re.split(r"(?m)^(?=[0-9a-f]+-[0-9a-f]+ )", open("/proc/self/smaps").read())[1:]:
    head = block.split("\\n", 1)[0].split(maxsplit=5)
    if len(head) == 6 and head[1] == "r-xp" and head[5].startswith("/"):
        kb = {k: int(v) for k, v in re.findall(r"(?m)^(Size|Rss):\\s+(\\d+)", block)}
        code.append((kb["Size"], kb["Rss"]))
start = ring.buf.ctypes.data
pages = open("/proc/self/pagemap", "rb")
pages.seek(start // mmap.PAGESIZE * 8)
table = pages.read(ring.buf.nbytes // mmap.PAGESIZE * 8)
present = [table[i + 7] >> 7 for i in range(0, len(table), 8)]
print(json.dumps({"locked": int(status["VmLck"].split()[0]), "rss": int(status["VmRSS"].split()[0]),
                  "code": code, "ring": min(present)}))
"""


def test_only_memory_in_use_is_locked() -> None:
    env = {**os.environ, "OPENBLAS_NUM_THREADS": "1"}
    out = subprocess.run(
        [sys.executable, "-c", _MEMORY_PROBE], cwd=Path(__file__).parents[1], env=env, capture_output=True, text=True, check=False
    )
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    if not got["locked"]:
        pytest.skip("this user may not lock memory")
    assert got["rss"] < 200_000, got["rss"]  # the 300 MB nothing uses stayed out
    assert got["ring"] == 1  # the audio ring is there before the music
    assert got["code"] and all(size == rss for size, rss in got["code"])  # no code left on the card
