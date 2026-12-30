"""Step 3 of the output safety design: with "stop unsafe setups" on, nothing unsafe or unchecked can be heard."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import dsp_systems as systems
import numpy as np
import pytest
import yaml
from app.api import web_eq
from app.audio import camilladsp as cdsp
from app.audio import pipeline as pipe
from app.config import ConfigStore, EQBand, EQPreset, RoomEQConfig
from app.main import app
from app.measure import rig
from app.output import checker, engine, stamp, watch
from app.output.start_volume import put_start_volume
from app.renderers import rear_engine
from app.system.health import evaluate_health
from fastapi import HTTPException
from fastapi.testclient import TestClient

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "camilla_cdsp_config.sh"
BIN = os.environ.get("CAMILLADSP_BIN") or shutil.which("camilladsp")


class Box:
    """One Hydra Sound box with software volume and the switch on."""

    def __init__(self, folder: Path, monkeypatch, cfg=None, stop: bool = True) -> None:
        self.folder = folder
        monkeypatch.setenv("HYDRA_CONFIG_PATH", str(folder / "config.json"))
        self.store = ConfigStore(folder / "config.json")
        self.cfg = cfg or systems.plain()
        self.cfg.volume.mode = "software"
        self.cfg.output_check.stop_unsafe = stop
        self.store._config = self.cfg
        self.store.save(self.cfg)
        monkeypatch.setattr(cdsp, "_config_provider", self.store.get)
        self.manager = engine.CamillaDSPManager(folder / "camilladsp.yml")
        monkeypatch.setattr(self.manager, "_write_asound_conf", lambda *a: None)
        monkeypatch.setattr(self.manager, "stop", lambda: None)
        self.break_it = None
        real = self.manager.render_cdsp_template
        monkeypatch.setattr(self.manager, "render_cdsp_template", lambda *a, **k: self.break_it(real(*a, **k)) if self.break_it else real(*a, **k))

    def configure(self) -> None:
        cfg = self.store.get()
        self.manager.configure_alsa_cdsp(cfg.audio, cfg.volume, eq_cfg=cfg.eq)

    def start(self, rate: int = 44100) -> tuple[bool, bool, str]:
        """(main volume muted, Hydra's volume muted, what the script said): how the next stream starts."""
        res = subprocess.run(["bash", str(SCRIPT), "S32LE", str(rate), "2"], check=True, capture_output=True, text=True)
        mute = yaml.safe_load(self.manager.statefile_path.read_text())["mute"]
        return mute[0], mute[1], res.stderr


def _no_limit(text: str) -> str:
    """The volume control has gone from the setup: full level, whatever the volume says."""
    conf = yaml.safe_load(text)
    for step in conf["pipeline"]:
        step["names"] = [n for n in step.get("names", []) if n != "master_volume"]
    conf["pipeline"] = [s for s in conf["pipeline"] if s.get("names")]
    out = yaml.safe_dump(conf, sort_keys=False)
    for token in ("$samplerate$", "$channels$", "$format$", "$chunksize$"):
        out = out.replace(f"'{token}'", token)
    return out


@pytest.fixture
def box(tmp_path, monkeypatch):
    watch.WATCH.forget()
    yield Box(tmp_path, monkeypatch)
    watch.WATCH.forget()


def test_an_approved_setup_starts_as_always(box) -> None:
    box.configure()
    for rate in (44100, 96000, 192000):
        assert box.start(rate) == (False, False, "")
    assert watch.problem(box.cfg, box.manager.template_path) == ""


def test_an_unsafe_setup_starts_muted_and_says_why(box, caplog) -> None:
    box.break_it = _no_limit
    box.configure()
    main, _own, said = box.start()
    assert main and "has not approved" in said and "starts muted" in said
    why = watch.problem(box.cfg, box.manager.template_path)
    assert why.startswith("Players: ") and "volume" in why
    assert "STOPPED: the sound starts muted" in caplog.text and "Report only" not in caplog.text
    health = evaluate_health({}, {}, output_stopped=why)
    assert health["level"] == "red" and "muted by the output checker" in health["issues"][0]["message"]
    assert watch.view()[0]["stopped"] and "STOPPED" in "\n".join(watch.header_lines(True))
    box.break_it = None  # the setting is corrected
    box.configure()
    assert box.start()[0] is False and watch.problem(box.cfg, box.manager.template_path) == ""


def test_with_the_switch_off_it_only_reports(tmp_path, monkeypatch, caplog) -> None:
    watch.WATCH.forget()
    box = Box(tmp_path, monkeypatch, stop=False)
    box.break_it = _no_limit
    box.configure()
    watch.WATCH.wait()
    assert box.start()[0] is False
    assert "Report only: it was not stopped" in caplog.text and "STOPPED" not in caplog.text
    assert not stamp.file_of(box.manager.template_path).exists() and watch.problem(box.cfg) == ""


# What can happen to the files while Hydra Sound does not run.
def _by_hand(box) -> None:
    path = box.manager.template_path
    path.write_text(re.sub(r"limit: .*", "limit: 0.0", path.read_text()))


def _lost(box) -> None:
    stamp.file_of(box.manager.template_path).unlink()


def _emptied(box) -> None:  # a power cut can leave a file empty
    stamp.file_of(box.manager.template_path).write_text("")


def _old_version(box) -> None:  # an older Hydra Sound wrote the setup and knows no stamps
    box.manager.template_path.write_text(box.manager.template_path.read_text() + "# older\n")


@pytest.mark.parametrize("change", [_by_hand, _lost, _emptied, _old_version])
def test_a_setup_that_nobody_checked_starts_muted(box, change) -> None:
    box.configure()
    assert box.start()[0] is False
    change(box)
    assert box.start()[0] is True
    assert "was changed and not checked" in watch.problem(box.cfg, box.manager.template_path)
    box.configure()  # Hydra Sound starts again
    assert box.start()[0] is False


def test_a_crash_while_the_setup_is_written(box, monkeypatch) -> None:
    """At any moment the old setup or the new one plays, or nothing. Never one that was not approved."""
    box.configure()
    path, old = box.manager.template_path, box.manager.template_path.read_text()
    bad, good = _no_limit(old), old + "# new\n"
    real = os.replace
    for text, approved in ((good, True), (bad, False)):
        for crash_at in (1, 2, 3):
            stamp.put(path, old, True)
            count = [0]

            def replace(a, b, n=crash_at, count=count):
                count[0] += 1
                if count[0] == n:
                    raise KeyboardInterrupt
                real(a, b)

            monkeypatch.setattr(stamp.os, "replace", replace)
            with pytest.raises(KeyboardInterrupt):
                stamp.put(path, text, approved)
            monkeypatch.setattr(stamp.os, "replace", real)
            now = path.read_text()
            assert box.start()[0] is (now == bad), (approved, crash_at)


@pytest.mark.parametrize("change", ["file", "gone"])
def test_a_fir_file_counts_as_part_of_the_setup(box, change) -> None:
    """A new import replaces the file under the same name."""
    wav = box.folder / "p1_left.wav"
    wav.write_bytes(b"RIFF old")
    box.break_it = lambda text: text + f"# files\nx:\n    filename: {wav}\n"
    path = box.manager.template_path
    stamp.put(path, box.manager.render_cdsp_template(box.cfg.audio, box.cfg.volume, eq_cfg=box.cfg.eq), True)
    box.manager.write_start_volume(-30.0, False)
    assert box.start()[0] is False
    if change == "file":
        wav.write_bytes(b"RIFF new")
    else:
        wav.unlink()
    assert box.start()[0] is True and not stamp.good(path)


@pytest.mark.skipif(not BIN, reason="needs the real CamillaDSP")
def test_the_real_camilladsp_stays_silent_whatever_the_volume_buttons_do(box, monkeypatch) -> None:
    """The setup has no volume control at all, so only CamillaDSP's main volume can silence it."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(cdsp, "CAMILLA_WS_PORT", port)
    out = box.folder / "out.raw"

    def play(refused: bool, release: bool = False) -> np.ndarray:
        box.break_it = _no_limit
        box.configure()
        if not refused:
            stamp.mark(box.manager.template_path, True)
        box.start(48000)
        conf = yaml.safe_load(box.manager.config_path.read_text())
        conf["devices"] = {"samplerate": 48000, "chunksize": 1024, "capture": {"type": "Stdin", "channels": 2, "format": "S32_LE"}, "playback": {"type": "File", "channels": 2, "format": "S32_LE", "filename": str(out)}}
        box.manager.config_path.write_text(yaml.safe_dump(conf))
        proc = subprocess.Popen([BIN, "-p", str(port), "-a", "127.0.0.1", "-s", str(box.manager.statefile_path), str(box.manager.config_path)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        loud = np.full((4800, 2), 2**29, "<i4").tobytes()
        try:
            for i in range(20):
                proc.stdin.write(loud)
                proc.stdin.flush()
                if i == 5:
                    asyncio.run(box.manager.set_volume_db(-10.0, False))  # somebody turns the volume up
                if i == 12 and release:
                    asyncio.run(box.manager.release_main())
            proc.stdin.close()
            proc.wait(10)
        finally:
            proc.kill()
            proc.wait()
        return np.abs(np.fromfile(out, "<i4").astype(float))

    assert play(refused=False).max() > 2**28  # it would have been loud
    held = play(refused=True)
    assert len(held) > 100_000 and held.max() < 1024  # dither noise at -138 dB, which CamillaDSP adds at the very end
    assert play(refused=True, release=True).max() > 2**28  # the switch turned off


def test_camilladsp_started_by_hydra_itself(box, monkeypatch) -> None:
    """The line input: Hydra starts CamillaDSP, not the start script."""
    started = []
    monkeypatch.setattr(cdsp.subprocess, "Popen", lambda cmd, **k: started.append(cmd) or SimpleNamespace(poll=lambda: None, args=cmd))
    cfg = box.cfg
    box.manager.start_bridge(cfg.audio, cfg.volume, "hw:9,0", 48000)
    real = cdsp.build_camilladsp_bridge_config

    def broken(*a, **k):
        return yaml.safe_load(_no_limit(yaml.safe_dump(real(*a, **k))))

    monkeypatch.setattr(cdsp, "build_camilladsp_bridge_config", broken)
    box.manager.start_bridge(cfg.audio, cfg.volume, "hw:9,0", 48000)
    assert ["--mute" in cmd for cmd in started] == [False, True]
    assert watch.problem(cfg).startswith("Line input: ")


def test_a_live_change_is_refused_before_anything_is_touched(box, monkeypatch) -> None:
    box.configure()
    before = box.manager.template_path.read_text()
    real = cdsp.build_camilladsp_config
    monkeypatch.setattr(cdsp, "build_camilladsp_config", lambda *a, **k: yaml.safe_load(_no_limit(yaml.safe_dump(real(*a, **k)))))
    monkeypatch.setattr(engine.websockets, "connect", lambda *a, **k: pytest.fail("CamillaDSP must not be asked for anything"))
    with pytest.raises(watch.OutputRefused, match="volume"):
        asyncio.run(box.manager.swap_dsp_config_live(box.cfg.audio, box.cfg.volume, box.cfg.eq))
    assert box.manager.template_path.read_text() == before and box.start()[0] is False
    assert watch.problem(box.cfg, box.manager.template_path) == ""  # the speakers are not muted


def _loud_eq() -> RoomEQConfig:
    return RoomEQConfig(enabled=True, active_preset_id="p", presets=[EQPreset(id="p", name="p", bands=[EQBand(freq=60, gain=12, q=1)])])


def test_an_unsafe_room_eq_is_not_taken_over(box, monkeypatch) -> None:
    box.configure()
    box.cfg.volume.current_volume = 33  # changed since the settings were saved, and not to be undone
    monkeypatch.setattr(checker, "check", lambda conf, about: [checker.Finding("boost", "Main left is 9 dB over")] if "60" in str(conf) and about.cfg.eq.enabled else [])
    state = SimpleNamespace(
        config_store=box.store,
        pipeline=SimpleNamespace(camilla=box.manager, requires_dsp=lambda *a: True),
    )
    box.cfg.eq = _loud_eq()
    with pytest.raises(HTTPException) as err:
        asyncio.run(web_eq._apply_eq_change_locked(state, box.cfg, True))
    assert err.value.status_code == 409 and "Main left is 9 dB over" in err.value.detail
    assert not box.store.get().eq.enabled and box.store.get().volume.current_volume == 33
    assert not json.loads(box.store.path.read_text())["outputs"][0]["eq_enabled"]


def test_the_rear_box_checks_before_every_start(box) -> None:
    """Its receiver starts CamillaDSP by itself, also while Hydra Sound is busy or gone."""
    cfg = box.cfg
    cfg.system.node_role = "slave_dba"
    box.store.save(cfg)
    engine.prepare_rear_engine(cfg, 96000, 1024)
    box.manager.write_start_volume(-20.0, False)
    args = engine.rear_start_volume(cfg)
    state = Path(args["state"])
    assert put_start_volume(**args) == "" and yaml.safe_load(state.read_text())["mute"][0] is False
    eng = rear_engine.Engine(rear_engine.EngineConfig("", 1, 96000, 24, 2, "x", ["camilladsp", args["config"]], 1024), emit=lambda **ev: None)
    eng._use_chunk(512)  # the receiver changes the block size by itself: allowed
    assert "chunksize: 512" in Path(args["config"]).read_text() and put_start_volume(**args) == ""
    conf = Path(args["config"])
    conf.write_text(conf.read_text().replace("limit: ", "limit: 9"))
    assert "has not approved" in put_start_volume(**args)
    assert yaml.safe_load(state.read_text())["mute"][0] is True


def test_subwoofer_tuning_does_not_start_with_an_unsafe_setup(box, monkeypatch) -> None:
    monkeypatch.setattr(rig, "test_config", lambda *a: {"filters": {}})
    monkeypatch.setattr(rig.watch, "measure", lambda *a: "the test limiter is missing")
    monkeypatch.setattr(rig._Pair, "__init__", lambda self, plan, launch: None)
    with pytest.raises(rig.Halted, match="test limiter is missing"):
        rig.Rig(None, box.cfg, box.folder)


def test_players_do_not_get_the_dac_itself_when_that_is_unsafe(box, monkeypatch) -> None:
    monkeypatch.setattr(pipe, "has_alsa_cdsp", lambda: True)
    monkeypatch.setattr(pipe.AudioPipelineManager, "requires_dsp", lambda *a: False)  # the fault
    manager = pipe.AudioPipelineManager(box.manager)
    cfg = box.cfg
    assert manager.apply(cfg.audio, cfg.volume, eq_cfg=cfg.eq) == pipe.ALSA_CDSP_DEVICE
    assert box.start()[0] is False  # and that way it is safe
    cfg.output_check.stop_unsafe = False
    assert manager.apply(cfg.audio, cfg.volume, eq_cfg=cfg.eq) == cfg.audio.device_id


def test_a_volume_above_the_limit_becomes_muted(box) -> None:
    box.manager.write_start_volume(6.0, False)
    saved = yaml.safe_load(box.manager.volume_path.read_text())
    assert (saved["volume"][1], saved["mute"][1]) == (-80.0, True)
    top = cdsp.percent_to_db(cdsp.get_effective_max_volume(box.cfg.volume), box.cfg.volume.curve)
    for db in (-30.0, top):  # the maximum itself is fine
        box.manager.write_start_volume(db, False)
        saved = yaml.safe_load(box.manager.volume_path.read_text())
        assert saved["volume"][1] == pytest.approx(db, abs=0.01) and saved["mute"][1] is False


def test_a_setup_that_cannot_be_checked_is_not_played(box, monkeypatch, caplog) -> None:
    monkeypatch.setattr(checker, "check", lambda *a: 1 / 0)
    box.configure()
    assert box.start()[0] is True and "could not be checked" in watch.problem(box.cfg)
    assert "STOPPED" in caplog.text


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app) as c:
        yield c
    watch.WATCH.forget()


def test_the_switch_on_the_page(site, tmp_path, caplog) -> None:
    assert site.get("/api/confidence").json()["output_stop"] is False
    path = app.state.pipeline.camilla.template_path
    path.write_text(_no_limit(engine.CamillaDSPManager(path).render_cdsp_template(app.state.config_store.get().audio, app.state.config_store.get().volume)))
    app.state.config_store.get().volume.mode = "software"
    with caplog.at_level(logging.INFO):
        res = site.put("/api/confidence/output-check", json={"stop": True}).json()
    assert res["stop"] and "volume" in res["refused"]
    assert stamp.on(tmp_path / "config.json") and not stamp.good(path)
    view = site.get("/api/confidence").json()
    assert view["output_stop"] and view["output_problem"].startswith("Players: ")
    assert site.put("/api/confidence/output-check", json={"stop": False}).json()["stop"] is False
    assert not stamp.on(tmp_path / "config.json") and site.get("/api/confidence").json()["output_problem"] == ""


def test_checking_first_does_not_hold_up_a_stream(box) -> None:
    """The start of a stream only compares checksums."""
    box.configure()
    took = []
    for _ in range(5):
        t0 = time.perf_counter()
        box.start()
        took.append(time.perf_counter() - t0)
    box.store.get().output_check.stop_unsafe = False
    box.store.save(box.store.get())
    without = []
    for _ in range(5):
        t0 = time.perf_counter()
        box.start()
        without.append(time.perf_counter() - t0)
    assert min(took) - min(without) < 0.1
