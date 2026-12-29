"""Example systems for the Audio Path Check, and how Hydra Sound would start CamillaDSP on them."""

from __future__ import annotations

import os
from pathlib import Path

import measure_sim as sim
import numpy as np
import yaml
from app.audio import camilladsp as cdsp
from app.audio import mimo_play
from app.audio import multichannel as mc
from app.audio.eq import _write_float32_wav
from app.config import EQBand, EQPreset, HydraConfig, MimoFilter, SpeakerEQ
from app.output import engine
from app.system import dsp_check

LR24 = {"enabled": True, "kind": "LinkwitzRiley", "order": 4}


def fir(path: Path, taps: int, peak: int, rate: int = 96000, bass: float = 0.0, seed: int = 0) -> str:
    """An impulse with its peak at ``peak``, a little uneven, and ``bass`` as an extra slow part."""
    x = np.zeros(taps)
    x[peak] = 1.0
    rng = np.random.default_rng(seed)
    n = min(200, taps - peak - 1)
    x[peak + 1 : peak + 1 + n] += rng.normal(0, 0.02, n) * np.exp(-np.arange(n) / 50)
    if bass:
        t = (np.arange(taps) - peak) / rate
        x += bass * np.cos(2 * np.pi * 45 * t) * np.exp(-((t / 0.03) ** 2)) * 2 * np.pi * 45 / rate
    _write_float32_wav(path, x, rate)
    return str(path)


def preset(folder: Path, **over) -> EQPreset:
    data = {
        "id": "room", "name": "Room",
        "bands": [EQBand(freq=42, gain=-5, q=4), EQBand(freq=70, gain=2, q=1.5, channel="left"), EQBand(type="LowShelf", freq=120, gain=2, q=0.7), EQBand(type="HighShelf", freq=6000, gain=-1.5, q=0.7)],
        "right_delay_ms": 0.35,
    }  # fmt: skip
    return EQPreset(**{**data, **over})


def with_fir(folder: Path, taps: int = 16384, peak: int = 5000, **over) -> EQPreset:
    left, right = fir(folder / "l.wav", taps, peak, seed=1), fir(folder / "r.wav", taps, peak, seed=2)
    return preset(folder, id="fir", name="FIR", bands=[], right_delay_ms=0.0, left_impulse_path=left, right_impulse_path=right, impulse_sample_rate=96000, impulse_taps=taps, impulse_peak_gain_db=1.5, **over)


def plain(**volume) -> HydraConfig:
    cfg = HydraConfig()
    cfg.audio.device_id = "hw:1,0"
    cfg.volume.mode = "software"
    cfg.volume.current_volume = 25
    for k, v in volume.items():
        setattr(cfg.volume, k, v)
    return cfg


def two_16i16(folder: Path, room: bool = True, **over) -> HydraConfig:
    """The planned system: woofers, SVS, tweeters, HSU and the feed of the rear DBA box."""
    cfg = sim.settings(**over)
    cfg.volume.current_volume = 40
    cfg.outputs[0].xo_highpass.freq = 65
    cfg.outputs[1].trim_db, cfg.outputs[1].delay_ms = -4.5, 2.4
    cfg.outputs[3].polarity_inverted = True
    if room:
        cfg.eq_presets = [with_fir(folder)]
        for i in (0, 2):
            cfg.outputs[i].eq_enabled, cfg.outputs[i].eq_preset_id = True, "fir"
    return HydraConfig.model_validate(cfg.model_dump())


def mimo(folder: Path) -> HydraConfig:
    cfg = two_16i16(folder, room=False)
    rows = [("bus2", "left"), ("bus2", "right"), ("bus4", "left"), ("bus4", "right"), ("rear", "both")]
    cfg.mimo.filters = [
        MimoFilter(output=o, side=s, left_path=fir(folder / f"m{i}l.wav", 8192, 2880, bass=0.8 if s != "right" else -0.2, seed=i), right_path=fir(folder / f"m{i}r.wav", 8192, 2880, bass=0.7 if s != "left" else 0.15, seed=9 + i), peak_db=13.5)
        for i, (o, s) in enumerate(rows)
    ]  # fmt: skip
    cfg.mimo.enabled, cfg.mimo.lead_ms = True, 30.0
    cfg.mimo.sound_id = mimo_play.sound_id(cfg, ["bus2", "bus4", "rear"])
    assert not mimo_play.problem(cfg)
    return cfg


def dba_master(folder: Path) -> HydraConfig:
    """One stereo output with a FIR and a rear DBA box: the DAC gets a copy at the link's rate."""
    cfg = plain()
    cfg = HydraConfig.model_validate({**cfg.model_dump(), "system": {"node_role": "master"}, "dba": {"enabled": True, "paired_slave_ip": "10.0.0.9"}})
    cfg.eq_presets = [with_fir(folder)]
    cfg.outputs[0].eq_enabled, cfg.outputs[0].eq_preset_id = True, "fir"
    return cfg


def with_network_subs(folder: Path) -> HydraConfig:
    """Two of the outputs go to other boxes over AES67, and one is muted by hand."""
    cfg = two_16i16(folder, room=False)
    cfg.system.node_role, cfg.dba.enabled = "standalone", False
    for i, group in ((1, "239.69.1.1"), (3, "239.69.1.2")):
        cfg.outputs[i].transport, cfg.outputs[i].aes67_multicast_group = "aes67", group
    cfg.outputs[2].muted = True
    return cfg


def interface_as_dac(folder: Path) -> HydraConfig:
    """Plain stereo on an interface that only opens with all of its channels."""
    cfg = plain()
    cfg.eq_presets = [preset(folder)]
    cfg.outputs[0].eq_enabled, cfg.outputs[0].eq_preset_id = True, "room"
    mc._wide_modes[cfg.audio.device_id] = [(18, {44100, 48000}), (14, {88200, 96000}), (10, {176400, 192000})]
    wide = mc.as_stereo_output(cfg)
    mc._wide_modes.clear()
    assert wide is not None and wide.multichannel.device_channels == 14
    return wide


def rear_box(**dba) -> HydraConfig:
    data = {"enabled": True, "rear_delay_ms": 15.08, "absorption_trim_db": 3.0, "polarity_inverted": True, "lowpass_hz": 50, "peq_bands": [{"freq": 38, "gain": -4, "q": 5}], "rear_limiter_enabled": True, **dba}
    cfg = HydraConfig.model_validate({"system": {"node_role": "slave_dba"}, "dba": data})
    cfg.audio.device_id = "hw:1,0"
    cfg.volume.mode, cfg.volume.current_volume = "software", 40
    return cfg


def speaker_eq() -> SpeakerEQ:
    return SpeakerEQ(enabled=True, low_cut={"enabled": True, "kind": "Butterworth", "order": 3, "freq": 15}, bands=[EQBand(freq=18, gain=6.5, q=1.3)], right_delay_ms=1.65)


class Bench:
    """Starts CamillaDSP the way this version of Hydra Sound does, then runs the check on it."""

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "box" / "config.json"))
        (tmp_path / "box").mkdir()
        self.folder, self.patch = tmp_path, monkeypatch
        self.camilla = os.environ.get("CAMILLADSP_BIN") or sim.CAMILLA

    def check(self, cfg: HydraConfig, change=None, volume: str | None = "", told: HydraConfig | None = None, hold: bool = False) -> dsp_check.DspCheck:
        """``change`` edits the CamillaDSP config that Hydra wrote. ``told``: the settings the check goes by."""
        self.patch.setattr(cdsp, "_config_provider", lambda: cfg)
        self.patch.setattr(mc, "dba_tap_active", mc.dba_tap_wanted)
        many = cfg.multichannel.enabled
        rear = cfg.system.node_role == "slave_dba"
        manager = engine.CamillaDSPManager()
        if rear:
            engine.prepare_rear_engine(cfg, 96000, 1024)
            source = manager.config_path.read_text(encoding="utf-8")
        else:
            source = manager.render_cdsp_template(cfg.audio, cfg.volume, eq_cfg=cfg.eq)
        if change is not None:
            source = change(source) if isinstance(change(source), str) else source
        if volume == "":
            manager.write_start_volume(cdsp.percent_to_db(cfg.volume.current_volume, cfg.volume.curve), cfg.volume.muted)
            volume = manager.volume_path.read_text(encoding="utf-8")
        self.volume = volume
        told = told or cfg
        self.patch.setattr(cdsp, "_config_provider", lambda: told)
        self.hold = hold
        return dsp_check.DspCheck(
            told, dsp_check.BoxPath(source, self.folder, self.camilla), kind="rear" if rear else "multichannel" if many else "stereo",
            mimo=mimo_play.active(cfg, "input_a") is not None, tap=mc.dba_tap_active(cfg) if many else False,
        )  # fmt: skip

    def run(self, cfg: HydraConfig, rates=None, **how) -> dsp_check.Report:
        check = self.check(cfg, **how)
        return check.run(rates or ((96000,) if check.kind == "rear" else (44100, 96000)), self.volume, self.hold)


def edit(fn):
    """A change to the config as data; the placeholders for the stream stay as they are."""

    def change(source: str) -> str:
        head = "".join(line + "\n" for line in source.splitlines() if line.startswith("# "))
        conf = yaml.safe_load(source)
        fn(conf)
        text = yaml.safe_dump(conf, sort_keys=False)
        for t in ("$samplerate$", "$channels$", "$format$", "$chunksize$"):
            text = text.replace(f"'{t}'", t)
        return head + text

    return change
