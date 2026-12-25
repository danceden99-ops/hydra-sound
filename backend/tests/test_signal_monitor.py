"""Silence detection on the DBA AES67 link (master sender, slave receiver, master's view of the slave)."""

from __future__ import annotations

import logging
import math

import numpy as np
import pytest
from app.audio.signal_monitor import SILENCE_DBFS, SignalMonitor, peak_dbfs
from app.network.dba_discovery import SlaveHealthMonitor


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def _pcm(peak: float, sample_bytes: int, n: int = 192) -> bytes:
    full = {2: 32767, 3: 8388607, 4: 2147483647}[sample_bytes]
    a = (np.sin(np.linspace(0, 20, n)) * peak * full).astype(np.int64)
    if sample_bytes == 2:
        return a.astype("<i2").tobytes()
    if sample_bytes == 4:
        return a.astype("<i4").tobytes()
    u = (a & 0xFFFFFF).astype(np.uint32)
    return np.stack([u & 0xFF, (u >> 8) & 0xFF, (u >> 16) & 0xFF], axis=1).astype(np.uint8).tobytes()


@pytest.mark.parametrize("sb", [2, 3, 4])
def test_peak_dbfs_formats(sb) -> None:
    assert peak_dbfs(b"\x00" * sb * 64, sb) == -math.inf
    assert peak_dbfs(_pcm(0.5, sb), sb) == pytest.approx(-6.0, abs=0.2)
    neg = _pcm(-0.25, sb)  # negative peaks are read as signed
    assert peak_dbfs(neg, sb) == pytest.approx(-12.0, abs=0.2)


def test_dither_level_counts_as_silence() -> None:
    lsb24 = (np.array([1, -1, 1, 0], dtype=np.int64) << 8).astype("<i4").tobytes()  # +-1 LSB of 24 bit, in S32
    assert peak_dbfs(lsb24, 4) < SILENCE_DBFS


def _monitor(clock, playing="spotify is playing", warn=10.0):
    state = {"why": playing}
    m = SignalMonitor("AES67 TX (DBA link)", warn_after_s=warn, expect_audio=lambda: state["why"], hint="HINT", clock=clock)
    return m, state


def test_logs_error_when_silent_while_playing_repeats_and_logs_recovery(caplog) -> None:
    clock = Clock()
    m, _ = _monitor(clock)
    caplog.set_level(logging.INFO, logger="app.audio.signal_monitor")
    for _ in range(120):  # 12 s of zeros, measured every 0.1 s
        m.feed(b"\x00" * 768, 4)
        clock.t += 0.1
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "only digital silence for 10 s while spotify is playing" in errors[0].getMessage()
    assert "HINT" in errors[0].getMessage()
    assert m.status()["silent"] is True and m.status()["silent_for_s"] >= 10
    for _ in range(3000):  # 5 more minutes of zeros: logged once more
        m.feed(b"\x00" * 768, 4)
        clock.t += 0.1
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 2
    m.feed(_pcm(0.5, 4), 4)
    assert "audio present again" in caplog.records[-1].getMessage()
    assert m.status()["silent"] is False


def test_no_warning_when_nothing_is_playing(caplog) -> None:
    clock = Clock()
    m, _ = _monitor(clock, playing="")
    caplog.set_level(logging.INFO, logger="app.audio.signal_monitor")
    for _ in range(300):
        m.feed(b"\x00" * 768, 4)
        clock.t += 0.1
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_measures_at_most_every_100_ms() -> None:
    clock = Clock()
    m, _ = _monitor(clock)
    m.feed(_pcm(0.5, 4), 4)
    m.feed(b"\x00" * 768, 4)  # same instant: skipped, level stays
    assert m.peak_dbfs == pytest.approx(-6.0, abs=0.2)


def test_receiver_session_measures_packets_but_not_gap_fill(monkeypatch) -> None:
    from app.renderers import netaudio

    class FakeProc:
        stdin = None
        stderr = None
        pid = 1

    monkeypatch.setattr(netaudio.subprocess, "Popen", lambda *a, **k: FakeProc())
    monkeypatch.setattr(netaudio.os, "sched_setscheduler", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(netaudio.threading, "Thread", lambda *a, **k: type("T", (), {"start": lambda self: None})())
    s = netaudio.PlayerSession(["aplay"], (96000, 2, "S24_3LE"), 20, "aes67")
    s.feed(_pcm(0.5, 3))
    assert s.signal.peak_dbfs == pytest.approx(-6.0, abs=0.2)
    s.signal._next_measure = 0.0
    s.feed_silence(96)  # lost-packet padding is not the sender's audio
    assert s.signal.peak_dbfs == pytest.approx(-6.0, abs=0.2)


def test_master_logs_when_slave_receives_silence(caplog) -> None:
    mon = SlaveHealthMonitor.__new__(SlaveHealthMonitor)
    mon._rx_silence_warned = False
    mon._rx_silence_next = 0.0
    caplog.set_level(logging.INFO, logger="app.network.dba_discovery")
    quiet = {"status": "connected", "signal": {"peak_dbfs": None, "silent": True, "silent_for_s": 45.0}}
    mon._log_rx_signal("192.168.121.112", quiet)
    mon._log_rx_signal("192.168.121.112", quiet)
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "digital silence (45 s)" in errors[0].getMessage()
    mon._log_rx_signal("192.168.121.112", {"status": "connected", "signal": {"peak_dbfs": -14.2, "silent": False, "silent_for_s": 0}})
    assert "receives audio again (peak -14.2 dBFS)" in caplog.records[-1].getMessage()
    # older slaves without the level report: no log
    mon._log_rx_signal("192.168.121.112", {"status": "connected"})


def test_transmitter_reports_signal_status() -> None:
    from app.renderers.aes67_tx import AES67Transmitter

    tx = AES67Transmitter()
    assert tx.get_status()["signal"] is None  # not running
    tx._running = True
    tx.signal.feed(_pcm(0.5, 4), 4)
    assert tx.get_status()["signal"]["peak_dbfs"] == pytest.approx(-6.0, abs=0.2)


def test_slave_receiving_status_matches_what_slaves_report() -> None:
    """Slaves report "connected" while receiving; the plan's link check used to look for "RX"."""
    from app.calibration import aes67_receiving

    assert aes67_receiving("connected") and aes67_receiving("RX active")
    assert not any(aes67_receiving(s) for s in ("advertising", "error", "", None))


def test_idle_time_before_a_track_is_not_silence(caplog) -> None:
    """Log of 2026-12-25: "only digital silence for 3251 s" the moment Qobuz started."""
    clock = Clock()
    m, state = _monitor(clock, playing="")
    caplog.set_level(logging.INFO, logger="app.audio.signal_monitor")

    def silence(seconds: int) -> None:
        for _ in range(seconds * 10):
            m.feed(b"\x00" * 768, 4)
            clock.t += 0.1

    silence(600)
    state["why"] = "qobuz is playing"
    silence(5)
    m.feed(_pcm(0.5, 4), 4)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    # Paused, then playing without any sound: that is still reported, counted from play.
    state["why"] = ""
    clock.t += 0.1
    silence(600)
    state["why"] = "qobuz is playing"
    silence(12)
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "only digital silence for 10 s while qobuz is playing" in errors[0]
