"""Clock-drift compensation for the network receivers (app/renderers/ratematch.py)."""

from __future__ import annotations

import numpy as np
import pytest
from app.renderers.ratematch import HALF, RateMatcher, SincInterpolator


def _blocks(x: np.ndarray, sizes: list[int]) -> list[np.ndarray]:
    return np.array_split(x, np.cumsum(sizes)[:-1])


@pytest.mark.parametrize("fr", [0.02, 0.2, 0.3])
def test_interpolator_reproduces_a_sine_at_a_fractional_ratio(fr: float) -> None:
    ratio = 1.0005
    x = np.sin(2 * np.pi * fr * np.arange(6000))[:, None]
    si = SincInterpolator(1)
    y = np.concatenate([si.run(b, ratio) for b in _blocks(x, [333, 667, 700, 801, 799, 2700])])[:, 0]
    ideal = np.sin(2 * np.pi * fr * np.arange(len(y)) * ratio)
    assert np.abs(y - ideal)[2 * HALF :].max() < 3e-5  # about -90 dB


def test_interpolator_is_independent_of_how_the_input_is_chunked() -> None:
    rng = np.random.default_rng(3)
    x = rng.standard_normal((5000, 2))
    whole = SincInterpolator(2).run(x, 0.9996)
    si = SincInterpolator(2)
    parts = np.concatenate([si.run(b, 0.9996) for b in _blocks(x, [1, 17, 999, 2000, 1983])])
    n = min(len(whole), len(parts))
    assert n > 4900
    assert np.allclose(whole[:n], parts[:n], atol=1e-9)


def test_interpolator_at_ratio_one_keeps_the_audio_band_intact() -> None:
    x = (20000 * np.sin(2 * np.pi * 0.1 * np.arange(3000)))[:, None]
    y = SincInterpolator(1).run(x, 1.0)
    assert np.abs(y - x[: len(y)])[2 * HALF :].max() < 1.0  # after the start-up transient


@pytest.mark.parametrize("fmt,dtype", [("S16_LE", "<i2"), ("S32_LE", "<i4")])
def test_passthrough_is_bit_exact_when_the_buffer_level_is_steady(fmt: str, dtype: str) -> None:
    info = np.iinfo(dtype)
    data = np.random.default_rng(5).integers(info.min, info.max, 4800 * 2, dtype=dtype).tobytes()
    t = [0.0]
    rm = RateMatcher(48000, 2, fmt, 50, clock=lambda: t[0])
    out = b""
    for i in range(0, len(data), 960 * 2 * np.dtype(dtype).itemsize):
        t[0] += 0.02
        out += rm.process(data[i : i + 960 * 2 * np.dtype(dtype).itemsize], 2400)
    assert out == data and not rm.tracking


def test_s24_roundtrip_is_exact() -> None:
    rm = RateMatcher(48000, 2, "S24_3LE", 50)
    v = np.array([0, 1, -1, 8388607, -8388608, 123456, -654321, 77], dtype=np.int64).reshape(4, 2)
    raw = bytearray()
    for s in v.reshape(-1):
        raw += int(s & 0xFFFFFF).to_bytes(3, "little")
    assert rm._encode(rm._decode(bytes(raw)), dither=False) == bytes(raw)


def test_unsupported_formats_are_refused() -> None:
    assert not RateMatcher.supports("S8")
    with pytest.raises(ValueError):
        RateMatcher(48000, 2, "S8", 50)


def _simulate(drift_ppm: float, seconds: float, latency_ms: int = 50, level_kick_s: float = 0.0):
    """A sender whose clock is `drift_ppm` fast feeds a DAC-paced writer through the matcher."""
    rate, ch, block = 48000, 2, 960
    t = [0.0]
    rm = RateMatcher(rate, ch, "S32_LE", latency_ms, clock=lambda: t[0])
    sender_rate = rate * (1 + drift_ppm * 1e-6)
    level = float(rate * latency_ms // 1000 + block)  # frames waiting, as after the pre-buffer
    sent = 0  # sender frames consumed so far
    ref = level
    out_chunks: list[bytes] = []
    levels, eps_when_tracking, starved = [], [], 0
    kicked = level_kick_s == 0.0
    while t[0] < seconds:
        if not kicked and t[0] >= level_kick_s:
            level += 0.030 * rate  # a burst: 30 ms of audio arrives at once
            kicked = True
        if level < block:
            starved += 1
            level += block
        n = np.arange(sent, sent + block)
        x = (0.5 * 2**31 * np.sin(2 * np.pi * 1000 * n / sender_rate)).astype("<i4")
        chunk = np.repeat(x[:, None], ch, axis=1).tobytes()
        out = rm.process(chunk, int(level))
        sent += block
        frames_out = len(out) // (4 * ch)
        out_chunks.append(out)
        dt = frames_out / rate  # the DAC takes this long to play it
        t[0] += dt
        level += dt * sender_rate - block
        levels.append(level - ref)
        if rm.tracking:
            eps_when_tracking.append(rm.eps)
    return rm, np.array(levels), eps_when_tracking, starved, b"".join(out_chunks)


def test_a_fast_sender_is_followed_without_dropouts() -> None:
    rm, levels, eps, starved, _ = _simulate(+200, 300)
    assert starved == 0 and rm.episodes >= 1
    assert np.abs(levels).max() < 0.5 * 50 / 1000 * 48000  # never near the buffer's limits
    assert np.mean(eps) > 150e-6  # it speeds the audio up to match the sender
    assert rm.last_snap <= 0.1 + 1e-9


def test_a_slow_sender_is_followed_without_dropouts() -> None:
    rm, levels, eps, starved, _ = _simulate(-150, 300)
    assert starved == 0 and rm.episodes >= 1
    assert np.abs(levels).max() < 0.5 * 50 / 1000 * 48000
    assert np.mean(eps) < -100e-6


def test_no_drift_means_no_correction_at_all() -> None:
    rm, _, _, starved, _ = _simulate(0, 120)
    assert rm.episodes == 0 and not rm.tracking and starved == 0


def test_a_one_off_level_jump_is_absorbed_then_passthrough_resumes() -> None:
    rm, levels, eps, _, _ = _simulate(0, 240, level_kick_s=10.0)
    assert rm.episodes == 1 and not rm.tracking
    assert abs(levels[-1]) < 0.0025 * 48000  # back near the starting level
    assert max(np.abs(eps)) <= 1e-3 + 1e-12  # never beyond +/-1000 ppm
    assert rm.last_snap <= 0.1 + 1e-9


def test_output_stays_a_clean_sine_while_correcting() -> None:
    _, _, _, _, out = _simulate(+200, 120)
    y = np.frombuffer(out, dtype="<i4").reshape(-1, 2)[:, 0].astype(float) / 2**31
    y = y[96000:]  # skip the start-up; at least some of the rest is in correction
    n = 1 << 17
    spec = np.abs(np.fft.rfft(y[:n] * np.hanning(n)))
    k = int(np.argmax(spec))
    peak = spec[k]
    spec[max(0, k - 400) : k + 400] = 0  # the tone itself, slightly smeared by the speed changes
    assert 20 * np.log10(spec.max() / peak) < -85  # no clicks, no images


# ---------------------------------------------------------------- wiring into the receivers


def test_player_session_builds_a_matcher_only_when_asked_and_supported() -> None:
    from app.renderers.netaudio import PlayerSession

    def make(fmt: str, on: bool) -> PlayerSession:
        return PlayerSession(["sh", "-c", "cat >/dev/null"], (48000, 2, fmt), 50, "t", rate_match=on)

    sessions = [make("S32_LE", True), make("S32_LE", False), make("S8", True)]
    try:
        assert sessions[0]._matcher is not None
        assert sessions[1]._matcher is None
        assert sessions[2]._matcher is None
    finally:
        for s in sessions:
            s.close()


def test_aes67_leaves_ptp_locked_playout_alone_and_vban_defaults_on() -> None:
    from app.config import HydraConfig
    from app.renderers.aes67 import AES67Renderer
    from app.renderers.vban import VBANRenderer

    cfg = HydraConfig()
    assert cfg.renderers.vban.rate_match and cfg.renderers.aes67.rate_match
    assert VBANRenderer()._rate_match_enabled(cfg) is True
    r = AES67Renderer()
    assert r._rate_match_enabled(cfg) is True  # jitter-buffer mode
    r._ptp_synced = True
    r._ptp_scheduler.ptp_locked = False  # boot: PTP still acquiring, stream already playing
    assert r._rate_match_enabled(cfg) is False  # a PTP-synced node never follows the stream clock
    r._ptp_scheduler.ptp_locked = True
    assert r._rate_match_enabled(cfg) is False  # DBA / PTP-locked path unchanged
    r._ptp_synced = False
    cfg.renderers.aes67.ptp_synced = True  # configured, not yet running
    assert r._rate_match_enabled(cfg) is False
    cfg.renderers.aes67.ptp_synced = False
    cfg.renderers.aes67.rate_match = False
    r._ptp_scheduler.ptp_locked = False
    assert r._rate_match_enabled(cfg) is False  # kill switch


def test_a_cpu_too_slow_for_correcting_switches_it_off_without_losing_audio() -> None:
    rate, ch, block = 96000, 2, 1920
    t = [0.0]
    cost = [0.0]

    def clock() -> float:
        return t[0]

    def cost_clock() -> float:  # every correcting block "takes" 12 ms of a 20 ms block
        cost[0] += 0.012
        return cost[0]

    rm = RateMatcher(rate, ch, "S32_LE", 50, clock=clock, cost_clock=cost_clock)
    sent = 0
    got = 0
    level = 4800 + block
    for _ in range(400):
        chunk = np.zeros((block, ch), dtype="<i4").tobytes()
        # a 30 ms level offset forces correction on
        out = rm.process(chunk, level + (1440 if t[0] > 1.0 else 0))
        sent += block
        got += len(out) // (4 * ch)
        t[0] += 0.02
        if rm.disabled:
            break
    assert rm.disabled and not rm.tracking
    assert rm.process(b"\x01\x00\x00\x00" * ch * block, 9999) == b"\x01\x00\x00\x00" * ch * block
    # the frames still held when it gave up were handed back (within the interpolator's tail)
    assert abs(sent - got) <= 1e-3 * sent + 2 * 16  # at most the speed-up applied, plus the tail
    assert "peak load" in rm.stats()
