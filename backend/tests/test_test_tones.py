"""Tests for uploaded test-tone WAV files (library + playback API)."""

from __future__ import annotations

import base64
import struct
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api import web_sound
from app.audio.testtones import (
    MAX_TONE_FILES,
    ToneLibrary,
    ToneLibraryError,
    parse_wav_header,
    sanitize_filename,
)
from app.main import app


def make_wav(
    seconds: float = 0.1,
    rate: int = 48000,
    bits: int = 24,
    channels: int = 2,
    tag: int = 1,
    extensible: bool = False,
) -> bytes:
    frames = int(seconds * rate)
    block = channels * bits // 8
    data = b"\x00" * (frames * block)
    if extensible:
        fmt = struct.pack(
            "<HHIIHHHHIH14s",
            0xFFFE, channels, rate, rate * block, block, bits, 22, bits, 3, tag,
            b"\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71",
        )
    else:
        fmt = struct.pack("<HHIIHH", tag, channels, rate, rate * block, block, bits)
    body = (
        b"WAVE"
        + b"fmt " + struct.pack("<I", len(fmt)) + fmt
        + b"LIST" + struct.pack("<I", 4) + b"INFO"
        + b"data" + struct.pack("<I", len(data)) + data
    )
    return b"RIFF" + struct.pack("<I", len(body)) + body


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


# ---------------------------------------------------------------- library


def test_sanitize_filename() -> None:
    assert sanitize_filename("Pink Noise.wav") == "Pink Noise.wav"
    assert sanitize_filename("pink") == "pink.wav"
    assert sanitize_filename("../../etc/passwd.WAV") == "passwd.wav"
    assert sanitize_filename("C:\\tmp\\sweep 1.wav") == "sweep 1.wav"
    assert sanitize_filename("a/b;rm -rf *.wav") == "b_rm -rf _.wav"
    for bad in ("", "   ", ".wav", "...wav"):
        with pytest.raises(ToneLibraryError):
            sanitize_filename(bad)


def test_parse_wav_formats(tmp_path: Path) -> None:
    cases = [
        ({"bits": 16, "rate": 44100}, "PCM 16-bit", 44100),
        ({"bits": 24, "rate": 96000, "extensible": True}, "PCM 24-bit", 96000),
        ({"bits": 32, "tag": 3}, "Float 32-bit", 48000),
        ({"bits": 32, "tag": 3, "extensible": True, "channels": 1}, "Float 32-bit", 48000),
    ]
    for kwargs, kind, rate in cases:
        p = tmp_path / "t.wav"
        p.write_bytes(make_wav(seconds=2.0, **kwargs))
        info = parse_wav_header(p)
        assert info["format"] == kind
        assert info["sample_rate"] == rate
        assert info["duration_s"] == 2.0


def test_parse_wav_rejects_bad_files(tmp_path: Path) -> None:
    p = tmp_path / "t.wav"
    for blob in (
        b"",
        b"not a wav file at all",
        make_wav(channels=6),  # surround
        make_wav(bits=24, rate=1000),  # absurd rate
        make_wav(bits=8),  # unsupported depth
        make_wav(seconds=0.0),  # no audio
        make_wav(bits=64, tag=3),  # 64-bit float
    ):
        p.write_bytes(blob)
        with pytest.raises(ToneLibraryError):
            parse_wav_header(p)


def test_library_unique_names_and_cap(tmp_path: Path) -> None:
    lib = ToneLibrary(tmp_path / "test_tones")
    wav = make_wav()
    assert lib.list() == []

    saved = lib.save("Sweep 20-20k.wav", wav)
    assert saved["name"] == "Sweep 20-20k.wav"
    # duplicate names (case-insensitive) are refused
    with pytest.raises(ToneLibraryError) as exc:
        lib.save("sweep 20-20K.WAV", wav)
    assert exc.value.status_code == 409

    for i in range(MAX_TONE_FILES - 1):
        lib.save(f"tone{i}.wav", wav)
    assert len(lib.list()) == MAX_TONE_FILES
    with pytest.raises(ToneLibraryError) as exc:
        lib.save("one-too-many.wav", wav)
    assert exc.value.status_code == 409

    # deleting frees a slot
    lib.delete("tone0.wav")
    lib.save("one-too-many.wav", wav)
    assert "tone0.wav" not in [f["name"] for f in lib.list()]


def test_library_rejects_invalid_upload_without_leftovers(tmp_path: Path) -> None:
    lib = ToneLibrary(tmp_path / "test_tones")
    with pytest.raises(ToneLibraryError):
        lib.save("junk.wav", b"definitely not audio")
    assert list((tmp_path / "test_tones").iterdir()) == []


def test_library_resolve_blocks_traversal(tmp_path: Path) -> None:
    lib = ToneLibrary(tmp_path / "test_tones")
    lib.save("ok.wav", make_wav())
    (tmp_path / "secret.wav").write_bytes(make_wav())
    assert lib.resolve("ok.wav").name == "ok.wav"
    for name in ("../secret.wav", "/etc/passwd", "missing.wav", ""):
        with pytest.raises(ToneLibraryError) as exc:
            lib.resolve(name)
        assert exc.value.status_code == 404


# -------------------------------------------------------------------- API


class FakeProc:
    def __init__(self, returncode: int | None = None, stderr: bytes = b"") -> None:
        self.returncode = returncode
        self.stderr = type("S", (), {"read": lambda _self: stderr})()
        self.terminated = False

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def wait(self, timeout=None):
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9


@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.delenv("HYDRA_HARD_MAX_VOLUME", raising=False)

    monkeypatch.setattr(web_sound, "_TONE_START_CHECK_S", 0)
    with TestClient(app) as c:
        yield c


def _capture_popen(monkeypatch, proc: FakeProc | None = None):
    import subprocess

    calls: list[list[str]] = []
    real_popen = subprocess.Popen

    def fake_popen(cmd, *args, **kwargs):
        # Only intercept the test-tone players; renderers etc. keep the real Popen.
        if cmd and cmd[0] in ("aplay", "speaker-test"):
            calls.append(list(cmd))
            return proc or FakeProc()
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    return calls


def test_upload_list_delete_api(client) -> None:
    r = client.get("/api/audio/test-tones")
    assert r.status_code == 200
    assert r.json() == {"files": [], "max_files": 10, "max_bytes": 50 * 1024 * 1024}

    up = client.post(
        "/api/audio/test-tones",
        json={"filename": "Pink Noise.wav", "content_b64": b64(make_wav(2.0, 96000, 24))},
    )
    assert up.status_code == 200
    body = up.json()
    assert body["uploaded"]["sample_rate"] == 96000
    assert [f["name"] for f in body["files"]] == ["Pink Noise.wav"]

    dup = client.post(
        "/api/audio/test-tones",
        json={"filename": "pink noise.wav", "content_b64": b64(make_wav())},
    )
    assert dup.status_code == 409

    bad = client.post(
        "/api/audio/test-tones", json={"filename": "x.wav", "content_b64": b64(b"garbage")}
    )
    assert bad.status_code == 400

    gone = client.delete("/api/audio/test-tones/Pink Noise.wav")
    assert gone.status_code == 200 and gone.json()["files"] == []
    assert client.delete("/api/audio/test-tones/Pink Noise.wav").status_code == 404


def test_play_file_uses_renderer_target_and_caps_volume(client, monkeypatch) -> None:
    from app.audio.camilladsp import get_effective_max_volume

    calls = _capture_popen(monkeypatch)
    client.post(
        "/api/audio/test-tones",
        json={"filename": "sweep.wav", "content_b64": b64(make_wav())},
    )

    # Software volume + resampling + volume far above the safety max.
    client.put("/api/config/volume", json={"mode": "software", "max_volume": 40})
    cfg = client.app.state.config_store.get()
    cfg.audio.resample_enabled = True
    # Simulate a stale, too-loud stored volume that bypassed the clamp.
    cfg.volume.current_volume = 95
    client.app.state.config_store.save(cfg)

    res = client.post("/api/audio/test-tone", json={"file": "sweep.wav"})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["playing"] is True and data["file"] == "sweep.wav"

    # Same DSP path the renderers use (resample on -> alsa_cdsp / loopback), never raw hw.
    cmd = calls[-1]
    assert cmd[0] == "aplay" and "-D" in cmd
    device = cmd[cmd.index("-D") + 1]
    assert "camilladsp" in device or "Loopback" in device
    assert cmd[-1].endswith("sweep.wav")

    # Safety max preserved: volume clamped to the configured/effective maximum.
    eff = get_effective_max_volume(client.app.state.config_store.get().volume)
    assert data["volume"]["current_volume"] <= min(eff, 50) <= 40

    status = client.get("/api/status").json()
    assert status["test_tone_active"] is False or status["test_tone_file"] == "sweep.wav"


def test_hard_max_env_caps_test_file_volume(client, monkeypatch) -> None:
    monkeypatch.setenv("HYDRA_HARD_MAX_VOLUME", "20")
    _capture_popen(monkeypatch)
    client.post(
        "/api/audio/test-tones",
        json={"filename": "noise.wav", "content_b64": b64(make_wav())},
    )
    client.put("/api/config/volume", json={"mode": "software", "max_volume": 90})
    cfg = client.app.state.config_store.get()
    cfg.volume.current_volume = 45
    client.app.state.config_store.save(cfg)
    res = client.post("/api/audio/test-tone", json={"file": "noise.wav"})
    assert res.status_code == 200
    assert res.json()["volume"]["current_volume"] <= 20


def test_toggle_stops_and_default_is_sine(client, monkeypatch) -> None:
    proc = FakeProc()
    calls = _capture_popen(monkeypatch, proc)

    # No body => legacy 440 Hz sine via speaker-test (unchanged behaviour)
    client.put("/api/config/volume", json={"mode": "software", "max_volume": 40})
    first = client.post("/api/audio/test-tone")
    assert first.status_code == 200 and first.json()["file"] is None
    assert calls[-1][0] == "speaker-test" and "440" in calls[-1]

    stop = client.post("/api/audio/test-tone")
    assert stop.json()["playing"] is False
    assert proc.terminated


def test_play_unknown_file_404_and_volume_untouched(client, monkeypatch) -> None:
    calls = _capture_popen(monkeypatch)
    client.put("/api/config/volume", json={"mode": "software", "max_volume": 40})
    before = client.get("/api/status").json()["volume"]["current_volume"]
    res = client.post("/api/audio/test-tone", json={"file": "../../etc/passwd"})
    assert res.status_code == 404
    assert calls == []
    assert client.get("/api/status").json()["volume"]["current_volume"] == before


def test_usb_protection_blocks_file_playback(client, monkeypatch) -> None:
    calls = _capture_popen(monkeypatch)
    client.post(
        "/api/audio/test-tones",
        json={"filename": "a.wav", "content_b64": b64(make_wav())},
    )
    monkeypatch.setattr(
        client.app.state.pipeline.__class__,
        "requires_usb_safety_mute",
        staticmethod(lambda *_a, **_k: True),
    )
    res = client.post("/api/audio/test-tone", json={"file": "a.wav"})
    assert res.status_code == 409
    assert calls == []


def test_aplay_failure_is_reported(client, monkeypatch) -> None:
    _capture_popen(monkeypatch, FakeProc(returncode=1, stderr=b"Sample format non available"))
    client.post(
        "/api/audio/test-tones",
        json={"filename": "a.wav", "content_b64": b64(make_wav())},
    )
    client.put("/api/config/volume", json={"mode": "software", "max_volume": 40})
    res = client.post("/api/audio/test-tone", json={"file": "a.wav"})
    assert res.status_code == 500
    assert "Sample format non available" in res.json()["detail"]
    assert client.get("/api/status").json()["test_tone_active"] is False


def test_override_lifts_50_cap_but_not_max_safety(client, monkeypatch) -> None:
    _capture_popen(monkeypatch)
    client.put("/api/config/volume", json={"mode": "software"})
    # leaving Disabled caps the maximum, so raise it afterwards (the cap applies to mode changes only)
    client.put("/api/config/volume", json={"mode": "software", "max_volume": 80})
    cfg = client.app.state.config_store.get()
    cfg.volume.current_volume = 70
    client.app.state.config_store.save(cfg)

    capped = client.post("/api/audio/test-tone", json={})
    assert capped.json()["volume"]["current_volume"] == 50
    client.post("/api/audio/test-tone")  # stop

    cfg.volume.current_volume = 70
    client.app.state.config_store.save(cfg)
    over = client.post("/api/audio/test-tone", json={"override_test_cap": True})
    assert over.json()["volume"]["current_volume"] == 70
    client.post("/api/audio/test-tone")  # stop

    # Stale stored volume above max safety is still clamped with the override on.
    cfg.volume.current_volume = 95
    client.app.state.config_store.save(cfg)
    clamped = client.post("/api/audio/test-tone", json={"override_test_cap": True})
    assert clamped.json()["volume"]["current_volume"] == 80
