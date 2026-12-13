"""Tests for FIR impulse compatibility checks (rePhase / DecayCore imports)."""

from __future__ import annotations

import base64
import struct
import sys
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api.routes import EQImpulseImportRequest, _find_fir_preset
from app.audio.eq import (
    IMPULSE_MAX_TAPS,
    _write_float32_wav,
    analyze_impulse_import,
)
from app.config import EQPreset, HydraConfig
from app.main import app


def make_wav(samples, rate=48000, channels=1, bits=32, fmt=3) -> bytes:
    """Build a WAV with interleaved samples (float for fmt 3, ints for fmt 1)."""
    arr = np.asarray(samples)
    if fmt == 3:
        data = arr.astype("<f4" if bits == 32 else "<f8").tobytes()
    elif bits == 16:
        data = (arr * 32767).astype("<i2").tobytes()
    elif bits == 24:
        ints = (arr * 8388607).astype(np.int32)
        data = b"".join(struct.pack("<i", int(v))[:3] for v in ints)
    else:
        data = (arr * 2147483647).astype("<i4").tobytes()
    block = channels * bits // 8
    fmt_chunk = struct.pack("<HHIIHH", fmt, channels, rate, rate * block, block, bits)
    return (
        b"RIFF" + struct.pack("<I", 4 + 8 + 16 + 8 + len(data)) + b"WAVE"
        + b"fmt " + struct.pack("<I", 16) + fmt_chunk
        + b"data" + struct.pack("<I", len(data)) + data
    )


def good_fir(n=8192, center=None) -> np.ndarray:
    """A short, decaying, DC-ish correction filter that passes every check."""
    t = np.zeros(n)
    c = n // 8 if center is None else center
    t[c] = 1.0
    t[c + 1 : c + 200] = 0.002 * np.exp(-np.arange(199) / 30.0)
    return t


def codes(report: dict) -> set:
    return {i["code"] for i in report["issues"]}


def levels(report: dict, code: str) -> str:
    return next(i["level"] for i in report["issues"] if i["code"] == code)


def test_good_mono_float_wav_is_clean() -> None:
    rep = analyze_impulse_import(make_wav(good_fir()), "left.wav")
    assert rep["ok"] is True
    assert rep["summary"]["taps"] == 8192
    assert rep["summary"]["sample_rate"] == 48000
    assert not [i for i in rep["issues"] if i["level"] in ("error", "warning")]


@pytest.mark.parametrize("bits,fmt", [(16, 1), (24, 1), (32, 1), (32, 3), (64, 3)])
def test_supported_encodings_pass(bits: int, fmt: int) -> None:
    rep = analyze_impulse_import(make_wav(good_fir() * 0.5, bits=bits, fmt=fmt), "x.wav")
    assert rep["ok"] is True


def test_unsupported_bit_depth_gives_fix() -> None:
    rep = analyze_impulse_import(make_wav(good_fir(), bits=8, fmt=1), "x.wav")
    assert rep["ok"] is False
    issue = rep["issues"][0]
    assert issue["code"] == "unsupported_wav_format"
    assert "32-bit float" in issue["fix"]


def test_not_a_wav_and_wrong_extension() -> None:
    assert analyze_impulse_import(b"<html>404</html>", "x.wav")["issues"][0]["code"] == "invalid_wav"
    rep = analyze_impulse_import(b"abc", "filter.flac")
    assert rep["ok"] is False and rep["issues"][0]["code"] == "unsupported_extension"


def test_too_many_taps_suggests_lower_rate() -> None:
    rep = analyze_impulse_import(make_wav(good_fir(n=IMPULSE_MAX_TAPS * 2), rate=96000), "x.wav")
    assert rep["ok"] is False
    issue = next(i for i in rep["issues"] if i["code"] == "too_many_taps")
    assert "131,072" in issue["title"]
    assert "48 kHz" in issue["detail"]  # same duration fits at 48 kHz
    assert "Taps" in issue["fix"]


def test_exactly_max_taps_is_accepted() -> None:
    rep = analyze_impulse_import(make_wav(good_fir(n=IMPULSE_MAX_TAPS)), "x.wav")
    assert "too_many_taps" not in codes(rep)


def test_few_taps_warns() -> None:
    rep = analyze_impulse_import(make_wav(good_fir(n=512, center=64)), "x.wav")
    assert rep["ok"] is True and levels(rep, "few_taps") == "warning"


def test_nan_and_silent_are_errors() -> None:
    bad = good_fir()
    bad[10] = np.nan
    assert analyze_impulse_import(make_wav(bad), "x.wav")["issues"][0]["code"] == "non_finite"
    assert analyze_impulse_import(make_wav(np.zeros(4096)), "x.wav")["issues"][0]["code"] == "silent"


def test_mono_file_as_stereo_warns_and_stereo_file_ok() -> None:
    rep = analyze_impulse_import(make_wav(good_fir()), "x.wav", stereo_request=True)
    assert levels(rep, "mono_for_stereo") == "warning"

    left, right = good_fir(), good_fir(center=1024 + 100)
    inter = np.empty(len(left) * 2)
    inter[0::2], inter[1::2] = left, right
    st = make_wav(inter, channels=2)
    rep = analyze_impulse_import(st, "x.wav", stereo_request=True)
    assert "mono_for_stereo" not in codes(rep)
    assert levels(rep, "lr_timing_mismatch") == "warning"  # peaks differ by > 0.05 ms


def test_stereo_file_single_side_and_multichannel() -> None:
    inter = np.tile(good_fir(n=4096)[:, None], (1, 2)).reshape(-1)
    rep = analyze_impulse_import(make_wav(inter, channels=2), "x.wav", channel_idx=1)
    assert levels(rep, "stereo_file_single_side") == "info"
    inter6 = np.tile(good_fir(n=4096)[:, None], (1, 6)).reshape(-1)
    assert "multichannel" in codes(analyze_impulse_import(make_wav(inter6, channels=6), "x.wav"))


def test_text_files_friendly_errors() -> None:
    ok = "\n".join(f"{v:.8f}" for v in good_fir(n=4096)).encode()
    rep = analyze_impulse_import(ok, "fir.txt", sample_rate=48000)
    assert rep["ok"] is True and levels(rep, "rate_from_dropdown") == "info"

    meas = b"* REW export\n20.0 75.1 0.0\n25.0 76.2 0.0\n"
    rep = analyze_impulse_import(meas, "m.txt")
    assert rep["issues"][0]["code"] == "multi_column_text" and "Path B" in rep["issues"][0]["fix"]

    biquad = b"biquad1,\nb0=1.0,\nb1=0.0,\n"
    assert analyze_impulse_import(biquad, "peq.txt")["issues"][0]["code"] == "not_fir_text"
    rew = b"Filter 1: ON PK Fc 100 Hz Gain -3.0 dB Q 2.0\n"
    rep = analyze_impulse_import(rew, "f.txt")
    assert rep["issues"][0]["code"] == "not_fir_text" and "Path A" in rep["issues"][0]["fix"]

    rep = analyze_impulse_import(b"0.1\n0.2\nhello\n", "x.txt")
    assert rep["issues"][0]["code"] == "bad_text_token" and "hello" in rep["issues"][0]["detail"]


def test_bin_length_and_garbage() -> None:
    assert analyze_impulse_import(b"\x00" * 7, "x.bin")["issues"][0]["code"] == "bad_bin_length"
    ok = good_fir(n=4096).astype("<f4").tobytes()
    assert analyze_impulse_import(ok, "x.bin")["ok"] is True


def test_rate_checks() -> None:
    rep = analyze_impulse_import(make_wav(good_fir(), rate=50000), "x.wav")
    assert levels(rep, "unusual_rate") == "warning"
    rep = analyze_impulse_import(make_wav(good_fir(), rate=192000), "x.wav")
    assert levels(rep, "high_rate_dac") == "info"
    rep = analyze_impulse_import(make_wav(good_fir(), rate=48000), "x.wav", output_rate=96000)
    assert levels(rep, "overrides_resample") == "info"
    rep = analyze_impulse_import(make_wav(good_fir(), rate=48000), "x.wav", output_rate=48000)
    assert "overrides_resample" not in codes(rep)


def test_other_side_rate_and_timing(tmp_path: Path) -> None:
    other = tmp_path / "p_right.wav"
    _write_float32_wav(other, good_fir(), 96000)
    rep = analyze_impulse_import(
        make_wav(good_fir(), rate=48000), "x.wav", other_side=(other, 96000)
    )
    assert rep["ok"] is False
    issue = next(i for i in rep["issues"] if i["code"] == "lr_rate_mismatch")
    assert "96000" in issue["detail"] and "same rate" in issue["fix"]

    # Same rate, different latency -> warning, not error.
    _write_float32_wav(other, good_fir(center=2000), 48000)
    rep = analyze_impulse_import(
        make_wav(good_fir(), rate=48000), "x.wav", other_side=(other, 48000)
    )
    assert rep["ok"] is True and levels(rep, "lr_timing_mismatch") == "warning"

    # Same rate, same latency -> clean.
    _write_float32_wav(other, good_fir(), 48000)
    rep = analyze_impulse_import(
        make_wav(good_fir(), rate=48000), "x.wav", other_side=(other, 48000)
    )
    assert "lr_timing_mismatch" not in codes(rep)


def test_latency_truncation_clipping_boost() -> None:
    # Linear-phase style: peak in the middle of 65,536 taps at 44.1 kHz -> ~743 ms.
    lin = np.zeros(IMPULSE_MAX_TAPS)
    lin[IMPULSE_MAX_TAPS // 2] = 1.0
    rep = analyze_impulse_import(make_wav(lin, rate=44100), "x.wav")
    assert levels(rep, "high_latency") == "warning"
    assert "743" in next(i for i in rep["issues"] if i["code"] == "high_latency")["title"]

    # Energy at the very end -> truncated.
    trunc = good_fir(n=8192)
    trunc[-200:] = 0.3
    assert levels(analyze_impulse_import(make_wav(trunc), "x.wav"), "truncated_tail") == "warning"

    # Full-scale sample in an integer WAV.
    clip = good_fir()
    rep = analyze_impulse_import(make_wav(clip, bits=16, fmt=1), "x.wav")
    assert levels(rep, "pcm_clipping") == "warning"
    assert "pcm_clipping" not in codes(analyze_impulse_import(make_wav(clip), "x.wav"))

    # Big boost: a sine-like filter with a large gain at one frequency.
    boost = good_fir(n=4096)
    boost[:] += 0.5 * np.cos(2 * np.pi * 0.05 * np.arange(4096))
    rep = analyze_impulse_import(make_wav(boost), "x.wav")
    assert "large_boost" in codes(rep) and rep["summary"]["peak_gain_db"] > 12.0


def test_find_fir_preset_reuses_same_named_preset() -> None:
    cfg = HydraConfig()
    cfg.eq.presets.append(EQPreset(id="room-fir-abc123", name="Room FIR", source_type="rephase_fir"))
    cfg.eq.presets.append(EQPreset(id="manual-1", name="Other", source_type="manual"))
    req = lambda **kw: EQImpulseImportRequest(filename="a.wav", content_b64="", **kw)
    assert _find_fir_preset(cfg, req(preset_name=" room fir ")).id == "room-fir-abc123"
    assert _find_fir_preset(cfg, req(preset_name="Other")) is None  # not a FIR preset
    assert _find_fir_preset(cfg, req(preset_id="manual-1", preset_name="x")).id == "manual-1"
    assert _find_fir_preset(cfg, req(preset_name="New one")) is None


def test_api_check_and_blocked_import(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    b64 = lambda b: base64.b64encode(b).decode()
    with TestClient(app) as client:
        good = client.post(
            "/api/eq/import/impulse/check",
            json={"filename": "decaycore_L.wav", "content_b64": b64(make_wav(good_fir())), "side": "left"},
        )
        assert good.status_code == 200
        assert good.json()["report"]["ok"] is True

        too_long = make_wav(good_fir(n=IMPULSE_MAX_TAPS + 1))
        chk = client.post(
            "/api/eq/import/impulse/check",
            json={"filename": "big.wav", "content_b64": b64(too_long), "side": "stereo"},
        ).json()
        assert chk["report"]["ok"] is False

        blocked = client.post(
            "/api/eq/import/impulse",
            json={"filename": "big.wav", "content_b64": b64(too_long), "side": "left"},
        )
        assert blocked.status_code == 400
        detail = blocked.json()["detail"]
        assert "Too many taps" in detail["message"]
        assert detail["report"]["issues"][0]["code"] == "too_many_taps"
        # Nothing was created by the blocked import.
        assert client.get("/api/eq").json()["presets"] == []


def test_import_records_original_file_names(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    b64 = lambda b: base64.b64encode(b).decode()
    wav = b64(make_wav(good_fir()))
    with TestClient(app) as client:
        left = client.post(
            "/api/eq/import/impulse",
            json={"filename": "C:\\rePhase\\room_L_v3.wav", "content_b64": wav, "side": "left",
                  "preset_name": "Room FIR"},
        )
        assert left.status_code == 200, left.text
        preset = left.json()["preset"]
        assert preset["left_impulse_source"] == "room_L_v3.wav"  # folders stripped
        assert preset["right_impulse_source"] is None

        right = client.post(
            "/api/eq/import/impulse",
            json={"filename": "room_R_v3.wav", "content_b64": wav, "side": "right", "preset_name": "Room FIR"},
        )
        preset = right.json()["preset"]
        assert preset["left_impulse_source"] == "room_L_v3.wav"  # kept from the first import
        assert preset["right_impulse_source"] == "room_R_v3.wav"
        # Same data comes back from the stored config.
        stored = client.get("/api/eq").json()["presets"][0]
        assert stored["right_impulse_source"] == "room_R_v3.wav"

        both = client.post(
            "/api/eq/import/impulse",
            json={"filename": "pair.wav", "content_b64": wav, "side": "stereo", "preset_name": "Pair"},
        ).json()["preset"]
        assert both["left_impulse_source"] == both["right_impulse_source"] == "pair.wav"
