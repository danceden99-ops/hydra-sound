"""Lip sync measured with a phone: simulated recordings with a known offset, the advice, and the web addresses."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import time
import zipfile

import numpy as np
import pytest
from app.lipsync import advice, analyze, clips, runner, store, tools
from app.lipsync.advice import Group
from fastapi.testclient import TestClient

R24, SR = clips.RATES["24"], clips.SR
FFMPEG = pytest.mark.skipif(clips.missing_tools(), reason="ffmpeg not installed")


def film(rate=R24, offsets=(-12.0, 45.0, -90.0), *, fps=60.0, exposure=0.6, gain=1.8, tail=0.004, seed=1, ref=None, noise=0.0015, screen=None):
    """A phone's view of some starts of the clip: times, picture, sound (both phone properties and room are made up)."""
    rng = np.random.default_rng(seed)
    length = rate.length_s + 5
    n = int((len(offsets) * length + 1) * fps)
    t = np.arange(n) / fps
    fine = t[:, None] + (np.arange(30) + 0.5) / 30 * exposure / fps
    z, sound = np.zeros(n), rng.normal(0, noise, int((len(offsets) * length + 2) * SR))
    for p, off in enumerate(offsets):
        begin = 0.5 + p * length + rng.uniform(0, 0.05)
        for at, hold in [(0.0, float(clips.CARD_S))] + [(f, rate.hold_s) for f in rate.flash_times()]:
            s = begin + at
            if screen:  # a screen that runs at another rate shows a new picture only at its own moments
                s = np.ceil(s * screen) / screen
            x = fine - s
            z += np.where(x < 0, 0, np.where(x < hold, 1, np.clip(1 - (x - hold) / tail, 0, 1))).mean(1)
        for delay, level in ((0, 1), (0.0052, -0.5), (0.009, 0.35), (0.019, 0.3), (0.04, 0.2)):  # the room
            k = round((begin - off / 1000 + delay) * SR)
            piece = ref[max(0, -k) : len(sound) - max(k, 0)]
            sound[max(k, 0) : max(k, 0) + len(piece)] += level * piece
    y = 0.06 + 0.85 * np.minimum(1, gain * z) ** (1 / 2.2) + rng.normal(0, 0.003, n)
    return t, np.round(np.clip(y, 0, 1) * 1023) / 1023, sound


@pytest.fixture(scope="module")
def chirps():
    return clips.own_sound(R24)[:, :3].sum(1)


@pytest.fixture(scope="module")
def noise():
    return np.random.default_rng(9).normal(0, 0.05, int(R24.length_s * SR))


@pytest.mark.parametrize(("fps", "exposure", "gain", "tail"), [(60.0, 0.5, 1.0, 0.002), (60.0, 1.0, 1.6, 0.006), (59.94, 0.25, 3.0, 0.003), (59.94, 0.8, 2.0, 0.004), (60.0, 0.05, 1.0, 0.004)])
def test_known_offsets_are_found(chirps, fps, exposure, gain, tail):
    res = analyze.measure(*film(ref=chirps, fps=fps, exposure=exposure, gain=gain, tail=tail), chirps, R24, own=True)
    assert [s.ms for s in res.starts] == pytest.approx([-12, 45, -90], abs=4)
    assert all(s.flashes >= 11 and s.spread_ms < 1.5 for s in res.starts)
    assert all(abs(s.front_ms - s.center_ms) < 1.5 for s in res.starts)
    assert not res.warnings


def test_any_steady_noise_will_do(noise):
    res = analyze.measure(*film(ref=noise, offsets=(-124.0, 60.0)), noise, R24)
    assert [s.ms for s in res.starts] == pytest.approx([-124, 60], abs=4)
    assert res.starts[0].front_ms is None


@pytest.mark.parametrize("rate", ["30", "60"])
def test_the_other_frame_rates(rate):
    r = clips.RATES[rate]
    ref = clips.own_sound(r)[:, :3].sum(1)
    res = analyze.measure(*film(r, (-31.0, 20.0, 5.0), ref=ref), ref, r, own=True)
    assert [s.ms for s in res.starts] == pytest.approx([-31, 20, 5], abs=4)


def test_a_screen_at_another_frame_rate_is_noticed(chirps):
    res = analyze.measure(*film(ref=chirps, screen=30000 / 1001), chirps, R24, own=True)
    assert any("frame rate" in w for w in res.warnings)
    assert [s.ms for s in res.starts] == pytest.approx([-12 + 16, 45 + 16, -90 + 16], abs=12)  # shown up to a picture later


def test_recordings_that_cannot_be_used_say_why(chirps, noise):
    with pytest.raises(analyze.AnalysisError, match="30 pictures a second"):
        analyze.measure(*film(ref=chirps, fps=30.0, offsets=(0.0,)), chirps, R24)
    t, y, sound = film(ref=chirps, offsets=(0.0,))
    with pytest.raises(analyze.AnalysisError, match="No white flashes"):
        analyze.measure(t, np.full(len(y), 0.1), sound, chirps, R24)
    with pytest.raises(analyze.AnalysisError, match="not the sound of this clip"):
        analyze.measure(t, y, sound, noise, R24)
    with pytest.raises(analyze.AnalysisError, match="23.976"):
        analyze.measure(t, y, sound, chirps, clips.RATES["30"])
    with pytest.raises(analyze.AnalysisError, match="too short"):
        analyze.measure(t[:50], y[:50], sound, chirps, R24)


def test_a_start_cut_short_is_left_out_and_noises_do_no_harm(chirps):
    t, y, sound = film(ref=chirps, offsets=(10.0, 30.0))
    at = round((0.5 + R24.flash_times()[4]) * SR)
    sound[at : at + 4000] += np.random.default_rng(0).normal(0, 0.5, 4000)  # someone coughs
    end = np.searchsorted(t, 0.5 + R24.length_s + 5 + R24.flash_times()[3])
    res = analyze.measure(t[:end], y[:end], sound[: int(t[end] * SR)], chirps, R24)
    assert [s.ms for s in res.starts] == pytest.approx([10], abs=4)


def test_sound_that_repeats_itself_is_refused(noise):
    assert analyze.suitable(noise, R24)
    assert not analyze.suitable(np.zeros(len(noise)), R24)
    beat = np.tile(np.random.default_rng(1).normal(0, 0.05, SR // 8), 8 * 50)[: len(noise)]
    assert not analyze.suitable(beat, R24)
    assert not analyze.suitable(0.1 * np.sin(2 * np.pi * 1000 * np.arange(len(noise)) / SR), R24)


# ------------------------------------------------------------------------------------------------ advice


def group(player, sound, starts, own=False):
    return Group(player, "23.976 fps", sound, own, list(starts))


def test_the_limits_and_the_goal():
    assert advice.verdict([-25, 25]) == "good"
    assert advice.verdict([-125, 45]) == "ok"
    assert advice.verdict([46]) == "bad"
    assert advice.verdict([-126]) == "bad"
    assert advice.verdict([60, 90], 75) == "good"


def test_one_value_goes_to_the_middle_but_never_over_a_limit():
    assert advice.best_delay([group("Roku", "DD", [20, 60])]) == 40
    assert advice.best_delay([group("Roku", "DD", [-20, -60])]) == 0  # a receiver cannot send the sound earlier
    wide = advice.best_delay([group("Roku", "DD", [-60, 100])])
    assert wide == 55  # 20 would be the middle, but leaves 80 ms early


def test_the_users_own_measurements():
    """Roku and mpv on 2027-01-01, as measured with no delay set."""
    roku = [group("Roku", "Dolby Digital", [59, 40, 43, 20, 17]), group("Roku", "DD+ Atmos", [-124, -104])]
    pc = [group("PC", "Dolby Digital", [50, 39, 26], True), group("PC", "TrueHD Atmos", [-68, -46, -44, -40], True)]
    res = advice.advise(roku + pc, 0)
    assert res["avr_ms"] is None
    assert any("No single value fits both" in n["text"] and "183 ms apart" in n["text"] for n in res["notes"])
    rows = {(r["player"], r["sound"]): r for r in res["rows"]}
    assert rows["Roku", "Dolby Digital"]["single_ms"] == 38
    assert rows["Roku", "DD+ Atmos"]["single_ms"] == 0
    assert rows["PC", "Dolby Digital"]["player_ms"] == 38
    assert rows["PC", "TrueHD Atmos"]["player_ms"] == -54
    assert all(rows["PC", s]["with_best"]["verdict"] == "good" for s in ("Dolby Digital", "TrueHD Atmos"))
    assert any("only 2 starts" in n["text"] for n in res["notes"])


def test_sound_that_is_too_late_already_cannot_be_helped_by_a_delay():
    res = advice.advise([group("Roku", "DD+ Atmos", [-165, -140, -150])], 0)
    assert res["avr_ms"] is None
    assert any("only makes that worse" in n["text"] for n in res["notes"])


def test_a_player_with_its_own_delay_follows_the_receivers_value():
    res = advice.advise([group("Roku", "DD", [50, 60, 70]), group("PC", "DD", [90, 100, 110], True)], 0)
    assert res["avr_ms"] == 60
    assert next(r for r in res["rows"] if r["player"] == "PC")["player_ms"] == 40


# ----------------------------------------------------------------------------------------------- storage


def record(**more):
    base = {"id": "a", "at": "2027-01-01 16:00", "clip": "c", "player": "Roku", "avr_ms": 0, "rate": "24", "sound": "Dolby Digital", "setup": "x", "starts": [10, 20, 30]}
    return store.Record(**{**base, **more})


def test_delays_during_the_recording_are_taken_out_and_old_setups_left_out(tmp_path):
    store.add(tmp_path, record(id="1", setup="before the change", starts=[500]))
    store.add(tmp_path, record(id="2", avr_ms=40, player_ms=5))
    store.add(tmp_path, record(id="3", player="roku", starts=[60]))
    view = store.view(tmp_path, 40)
    (row,) = view["advice"]["rows"]
    assert row["count"] == 4
    assert row["without_delay"] == {"early": 75, "late": 55, "average": 63.8, "verdict": "bad"}
    assert row["now"]["early"] == 35
    assert [r["id"] for r in view["results"]] == ["3", "2", "1"]
    assert [r["current"] for r in view["results"]] == [True, True, False]
    assert store.remove(tmp_path, "3")
    assert not store.remove(tmp_path, "3")


def test_a_damaged_file_is_no_reason_to_fail(tmp_path):
    (tmp_path / store.FILE).write_text('{"results": [{"id": 1}]}')
    assert store.view(tmp_path) == {"results": [], "setup": "", "advice": None}


# --------------------------------------------------------------------------------------------------- web


@pytest.fixture
def box(tmp_path, monkeypatch):
    from app.main import app

    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app) as c:
        app.state.lipsync_runner = None
        yield c
        app.state.lipsync_runner = None


def wait(c, limit=240):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        job = c.get("/api/lipsync/job").json()
        if not job["running"]:
            return job
        time.sleep(0.2)
    raise AssertionError("the job did not end")


def test_hidden_where_there_is_nothing_to_measure(box):
    from app.main import app

    assert box.get("/api/lipsync").status_code == 200
    cfg = app.state.config_store.get()
    cfg.system.install_profile = "lite"
    app.state.config_store.save(cfg)
    assert box.get("/api/lipsync").status_code == 404


def test_without_ffmpeg_the_page_still_works(box, monkeypatch):
    monkeypatch.setattr(clips, "missing_tools", lambda: True)
    assert box.get("/api/lipsync").json()["tools"] is False
    res = box.post("/api/lipsync/clips", json={"rate": "24", "sound": "dd"})
    assert res.status_code == 409
    assert "ffmpeg" in res.json()["detail"]


def test_uploads_are_limited_and_cleaned_up(box, monkeypatch):
    folder = runner.runner_for(box.app.state).folder
    assert box.put("/api/lipsync/upload/recording", content=b"").status_code == 409
    one = box.put("/api/lipsync/upload/recording", content=b"x" * 1000).json()
    two = box.put("/api/lipsync/upload/recording", content=b"y" * 1000).json()
    assert [p.name for p in folder.glob("upload-*")] == [f"upload-{two['token']}"]
    taken = {"clip": "none", "player": "Roku", "avr_ms": 0}
    assert box.post("/api/lipsync/analyze", json={"upload": one["token"], "taken": taken}).status_code == 409
    monkeypatch.setattr(runner, "MAX_UPLOAD", 500)
    assert "too large" in box.put("/api/lipsync/upload/recording", content=b"z" * 1000).json()["detail"]
    monkeypatch.setattr(runner, "MAX_UPLOAD", 10**9)
    monkeypatch.setattr(runner.Runner, "_free", lambda self: 1000)
    assert "free space" in box.put("/api/lipsync/upload/recording", content=b"z" * 1000).json()["detail"]
    assert box.put("/api/lipsync/upload/other", content=b"z").status_code == 422


def test_left_overs_of_a_power_cut_are_removed(box):
    state = box.app.state
    folder = runner.runner_for(state).folder
    (folder / "upload-abc").write_bytes(b"x")
    (folder / "clip_tmp").mkdir()
    state.lipsync_runner = None
    runner.runner_for(state)
    assert not list(folder.iterdir())


def test_a_receiver_that_does_not_answer_is_not_zero(box, monkeypatch):
    from app.audio import avr_reader

    def xml(body):
        return f'<YAMAHA_AV rsp="GET" RC="0"><System><Sound_Video><Lipsync>{body}</Lipsync></Sound_Video></System></YAMAHA_AV>'

    answers = {"Current": xml("<Current><Total_Delay><Val>65</Val><Exp>0</Exp><Unit>ms</Unit></Total_Delay></Current>"), "Mode": xml("<Mode>Manual</Mode>")}
    monkeypatch.setattr(avr_reader, "_yamaha_get_xml", lambda ip, body, timeout=4.0: answers["Current" if "Current" in body else "Mode"])
    got = box.post("/api/lipsync/avr", json={"ip": "192.168.1.9"}).json()
    assert (got["lipsync_ms"], got["lipsync_mode"]) == (65, "Manual")
    assert box.get("/api/lipsync").json()["avr"]["ip"] == "192.168.1.9"
    answers["Current"] = xml("<Current></Current>")
    assert box.post("/api/lipsync/avr", json={"ip": "192.168.1.9"}).status_code == 502
    monkeypatch.setattr(avr_reader, "_yamaha_get_xml", lambda *a, **k: (_ for _ in ()).throw(OSError("timed out")))
    assert box.post("/api/lipsync/avr", json={"ip": "192.168.1.9"}).status_code == 502


@FFMPEG
def test_from_the_clip_to_the_result(box, tmp_path):
    """The whole way with real files, at a small picture size."""
    assert box.post("/api/lipsync/clips", json={"rate": "24", "sound": "ddp"}).status_code == 200
    assert box.post("/api/lipsync/clips", json={"rate": "24", "sound": "dd"}).status_code == 409  # one at a time
    assert wait(box)["error"] == ""
    (clip,) = box.get("/api/lipsync").json()["clips"]
    assert (clip["sound"], clip["own"]) == ("Dolby Digital Plus", True)
    got = box.get(f"/api/lipsync/clips/{clip['id']}/file")
    assert "hydra-lipsync-24-dolby-digital-plus.mkv" in got.headers["content-disposition"]
    path = tmp_path / "clip.mkv"
    path.write_bytes(got.content)
    frames = subprocess.run(["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v", "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True)
    assert int(frames.stdout.strip(",\n")) == R24.frames

    _, y, sound = film(ref=analyze.load_clip(path), offsets=(33.0, -47.0))
    (tmp_path / "v.raw").write_bytes(np.repeat((y * 255).round().astype(np.uint8), 64 * 64).tobytes())
    (tmp_path / "a.raw").write_bytes(sound.astype("<f4").tobytes())
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "gray", "-s", "64x64", "-r", "60", "-i", str(tmp_path / "v.raw"), "-f", "f32le", "-ar", "48000", "-ac", "1", "-i", str(tmp_path / "a.raw"),
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "14", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", str(tmp_path / "phone.mov")], check=True)  # fmt: skip
    up = box.put("/api/lipsync/upload/recording", content=(tmp_path / "phone.mov").read_bytes()).json()
    taken = {"clip": clip["id"], "player": " PC  with mpv ", "own_delay": True, "avr_ms": 20, "player_ms": 10, "phone_ms": 3}
    assert box.post("/api/lipsync/analyze", json={"upload": up["token"], "taken": taken}).status_code == 200
    assert wait(box)["error"] == ""
    view = box.get("/api/lipsync").json()
    (res,) = view["results"]
    assert res["player"] == "PC with mpv"
    assert res["starts"] == pytest.approx([30, -50], abs=5)
    (row,) = view["advice"]["rows"]
    assert row["without_delay"]["early"] == pytest.approx(60, abs=5)
    assert row["player_ms"] == pytest.approx(20, abs=5)
    assert view["upload"] is None  # the video is not kept
    assert not list(runner.runner_for(box.app.state).folder.glob("upload-*"))

    # The same clip again changes nothing; on a box without it, it is added as it is.
    assert box.put("/api/lipsync/upload/sound", content=path.read_bytes()).json()["clip"]["id"] == clip["id"]
    box.delete(f"/api/lipsync/clips/{clip['id']}")
    back = box.put("/api/lipsync/upload/sound", content=path.read_bytes()).json()["clip"]
    assert (back["rate"], back["sound"], back["own"]) == ("24", "Dolby Digital Plus", False)
    assert box.get(f"/api/lipsync/clips/{back['id']}/file").content == path.read_bytes()
    assert box.get("/api/lipsync").json()["upload"] is None

    # A clip from someone else's sound file: here the clip just made, without its picture.
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(path), "-map", "0:a", "-c", "copy", str(tmp_path / "sound.mka")], check=True)
    up = box.put("/api/lipsync/upload/sound", content=(tmp_path / "sound.mka").read_bytes()).json()
    assert up["tracks"][0]["name"] == "Dolby Digital Plus"
    box.post("/api/lipsync/clips/from", json={"upload": up["token"], "rate": "24", "begin_s": 20})
    assert "too short" in wait(box)["error"]
    box.post("/api/lipsync/clips/from", json={"upload": up["token"], "rate": "24"})
    assert wait(box)["error"] == ""
    assert {c["id"] for c in box.get("/api/lipsync").json()["clips"]} == {"24-dolby-digital-plus", "24-dolby-digital-plus-2"}
    box.delete("/api/lipsync/clips/24-dolby-digital-plus-2")
    assert len(box.get("/api/lipsync").json()["clips"]) == 1
    assert box.delete(f"/api/lipsync/results/{res['id']}").json()["results"] == []
    assert box.delete(f"/api/lipsync/results/{res['id']}").status_code == 404


@FFMPEG
def test_cancel_ends_ffmpeg_too(box):
    box.post("/api/lipsync/clips", json={"rate": "60", "sound": "pcm"})
    time.sleep(2)
    box.post("/api/lipsync/cancel")
    assert not wait(box)["running"]
    time.sleep(0.3)
    folder = runner.runner_for(box.app.state).folder
    assert not list(folder.glob("*"))
    if shutil.which("pgrep"):
        assert str(folder) not in subprocess.run(["pgrep", "-af", "ffmpeg"], capture_output=True, text=True, check=False).stdout


@FFMPEG
def test_a_file_that_is_no_video_says_so(box):
    assert box.put("/api/lipsync/upload/sound", content=b"not a sound" * 100).status_code == 409
    folder = runner.runner_for(box.app.state).folder
    assert not list(folder.glob("upload-*"))


@pytest.mark.parametrize(("args", "out"), [
    (["-i", "/a.wav", "-f", "alsa"], tools.PIPE), (["-i", "/a.wav"], "hw:1,0"), (["-i", "/a.wav"], "default"), (["-i", "/a.wav", "-f", "pulse"], tools.PIPE),
    (["-f", "alsa", "-i", "hw:0"], tools.PIPE), (["-i", "hw:0"], tools.PIPE), (["-i", "/a.wav"], "/dev/snd/pcmC0D0p"),
])  # fmt: skip
def test_ffmpeg_can_never_reach_a_sound_device(args, out):
    with pytest.raises(ValueError, match="may not"):
        tools.command(*args, out=out)


def test_ffmpeg_starts_in_one_place_only():
    for path in (runner.BACKEND / "app" / "lipsync").glob("*.py"):
        if path.name != "tools.py":
            assert '"ffmpeg"' not in path.read_text(encoding="utf-8"), path.name


def test_names_of_sound_tracks():
    for codec, profile, name in (
        ("truehd", "Dolby TrueHD + Dolby Atmos", "TrueHD Atmos"), ("truehd", "", "TrueHD"), ("eac3", "Dolby Digital Plus + Dolby Atmos", "DD+ Atmos"), ("eac3", "", "Dolby Digital Plus"),
        ("dts", "DTS-HD MA", "DTS-HD MA"), ("dts", "DTS-HD MA + DTS:X", "DTS:X"), ("ac3", "", "Dolby Digital"), ("pcm_s24le", "", "PCM"),
    ):  # fmt: skip
        assert clips.sound_name({"codec_name": codec, "profile": profile}) == name


def test_results_are_in_the_backup(tmp_path):
    from app.config import ConfigStore
    from app.system import backup

    config = ConfigStore(tmp_path / "config.json")
    store.add(tmp_path, record())
    _, raw = backup.create_backup_bytes(config, "v10.0.0")
    assert json.loads(zipfile.ZipFile(io.BytesIO(raw)).read(store.FILE))["results"][0]["player"] == "Roku"


def test_the_setup_names_the_movie_latency():
    from app.config import HydraConfig

    cfg = HydraConfig()
    assert runner.setup_name(cfg, False) == "Movie sound not through Hydra"
    cfg.profiles.enabled = False
    cfg.audio.latency_mode = "low"
    assert "low latency" in runner.setup_name(cfg, True)
