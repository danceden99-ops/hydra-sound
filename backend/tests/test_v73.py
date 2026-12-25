"""v7.3: mono per output, speaker EQ apart from Room EQ, the low-cut mute, fixed movie level.

With CAMILLADSP_BIN set, the signal tests run audio through the real CamillaDSP.
"""

from __future__ import annotations

import asyncio
import math
import os
import shutil
import struct
import subprocess
from types import SimpleNamespace

import pytest
import yaml
from app.audio import camilladsp as cdsp
from app.audio import multichannel as mc
from app.audio import profiles as prof
from app.audio import speaker
from app.audio.pipeline import AudioPipelineManager
from app.audio.profile_switch import ProfileSwitcher
from app.config import (
    ConfigStore,
    CrossoverFilter,
    EQBand,
    EQPreset,
    HydraConfig,
    OutputBusConfig,
    SpeakerEQ,
)
from app.volume import controller as volume_mod
from app.volume.controller import VolumeController

BIN = os.environ.get("CAMILLADSP_BIN", "")
needs_bin = pytest.mark.skipif(not BIN or not shutil.which(BIN), reason="set CAMILLADSP_BIN to run audio through camilladsp")


def _hsu(low_cut: bool = True, enabled: bool = True) -> SpeakerEQ:
    return SpeakerEQ(
        enabled=enabled,
        low_cut=CrossoverFilter(enabled=low_cut, kind="Butterworth", order=3, freq=15),
        bands=[EQBand(type="Peaking", freq=18, gain=6.5, q=1.3)],
        right_delay_ms=1.65,
    )


def _plain(**bus) -> HydraConfig:
    cfg = HydraConfig()
    cfg.volume.mode = "disabled"
    cfg.audio.resample_enabled = False
    cfg.outputs[0] = OutputBusConfig.model_validate({**cfg.outputs[0].model_dump(), **bus})
    return cfg


@pytest.fixture
def provide(monkeypatch):
    def use(cfg: HydraConfig) -> HydraConfig:
        monkeypatch.setattr(cdsp, "_config_provider", lambda: cfg)
        monkeypatch.setattr(cdsp, "_wide_stereo", lambda c, rate=None: None)
        return cfg

    return use


def _build(cfg: HydraConfig, **kwargs) -> dict:
    return cdsp.build_camilladsp_config(cfg.audio, cfg.volume, eq_cfg=cfg.eq, **kwargs)


# ----------------------------------------------------------------- settings


def test_nothing_changes_until_a_speaker_setting_is_made(provide) -> None:
    cfg = provide(_plain())
    built = _build(cfg)
    assert "mixers" not in built and not [n for n in built["filters"] if n.startswith("spk_")]
    assert AudioPipelineManager.requires_dsp(cfg.audio, cfg.volume, cfg.eq) is False


@pytest.mark.parametrize("bus", [{"mono": True}, {"speaker_eq": {"enabled": True}}, {"speaker_eq": {"require_low_cut": True}}])
def test_a_speaker_setting_keeps_the_output_in_the_dsp(provide, bus) -> None:
    cfg = provide(_plain(**bus))
    assert AudioPipelineManager.requires_dsp(cfg.audio, cfg.volume, cfg.eq) is True


def test_speaker_eq_survives_room_eq_off_and_a_profile_switch(provide) -> None:
    cfg = provide(_plain(speaker_eq=_hsu().model_dump(), mono=True))
    cfg.profiles.enabled = True
    new, _ = prof.switch(cfg, "home_theater")
    provide(new)
    assert new.outputs[0].mono and new.outputs[0].speaker_eq == _hsu()
    assert "spk_low_cut" in _build(new)["filters"]


# ----------------------------------------------------------------- low-cut protection


@pytest.mark.parametrize(
    "bus,muted",
    [
        ({"speaker_eq": _hsu().model_dump()}, False),
        ({"speaker_eq": _hsu(low_cut=False).model_dump()}, True),
        ({"speaker_eq": {**_hsu().model_dump(), "low_cut": {"enabled": True, "kind": "Butterworth", "order": 2, "freq": 15}}}, True),
        ({"speaker_eq": {**_hsu().model_dump(), "low_cut": {"enabled": True, "kind": "Butterworth", "order": 3, "freq": 12}}}, True),
        ({"speaker_eq": {"require_low_cut": True}}, True),  # speaker EQ off altogether
        ({"speaker_eq": _hsu(enabled=False).model_dump()}, False),  # no boost is played either
        ({"speaker_eq": {"enabled": True, "bands": [{"type": "LowShelf", "freq": 80, "gain": 4, "q": 0.7}]}}, True),
        ({"speaker_eq": {"enabled": True, "bands": [{"type": "Peaking", "freq": 200, "gain": 6, "q": 1}]}}, False),
    ],
)
def test_output_is_muted_without_its_low_cut(provide, bus, muted) -> None:
    cfg = provide(_plain(**bus))
    assert ("spk_protect" in _build(cfg)["filters"]) is muted
    assert [s["bus_id"] for s in mc.crossover_safety(cfg)] == (["bus1"] if muted else [])


def test_a_multichannel_bus_without_its_low_cut_is_not_routed() -> None:
    cfg = HydraConfig()
    cfg.audio.device_id = "hw:1,0"
    cfg.outputs.append(OutputBusConfig(id="bus2", name="HSU", channel_offset=2, mono=True, speaker_eq=_hsu(low_cut=False)))
    cfg.multichannel.enabled = True
    cfg.multichannel.device_id = "hw:1,0"
    cfg.multichannel.device_channels = 4
    cfg.multichannel.matrix = {"input_a": ["bus1", "bus2"], "input_b": []}
    built = mc.build_multichannel_camilladsp_config(cfg, "input_a", capture_rate=48000)
    assert sorted(m["dest"] for m in built["mixers"][mc.MIXER]["mapping"]) == [0, 1]
    entry = mc.crossover_safety(cfg)[0]
    assert entry["bus_id"] == "bus2" and entry["kind"] == "low_cut" and "low cut" in entry["reason"]


def test_multichannel_mono_eq_delay_and_equal_headroom() -> None:
    cfg = HydraConfig()
    cfg.audio.device_id = "hw:1,0"
    cfg.outputs.append(OutputBusConfig(id="bus2", name="HSU", channel_offset=2, mono=True, speaker_eq=_hsu()))
    cfg.multichannel.enabled = True
    cfg.multichannel.device_id = "hw:1,0"
    cfg.multichannel.device_channels = 4
    cfg.multichannel.matrix = {"input_a": ["bus1", "bus2"], "input_b": []}
    built = mc.build_multichannel_camilladsp_config(cfg, "input_a", capture_rate=48000)
    mapping = {m["dest"]: [s["channel"] for s in m["sources"]] for m in built["mixers"][mc.MIXER]["mapping"]}
    assert mapping == {0: [0], 1: [1], 2: [0, 1], 3: [0, 1]}
    f = built["filters"]
    assert "bus1_spk_low_cut" not in f and f["bus2_spk_delay_r"]["parameters"]["delay"] == 1.65
    boost = f["bus2_spk_headroom"]["parameters"]["gain"]
    assert -7.0 < boost < -6.0 and f["bus1_balance"]["parameters"]["gain"] == boost

    cfg.outputs[1].trim_db = -9.0  # turned down further than it boosts: nothing to take from anyone
    built = mc.build_multichannel_camilladsp_config(cfg, "input_a", capture_rate=48000)
    assert not [n for n in built["filters"] if n.endswith(("spk_headroom", "balance"))]


def test_room_eq_headroom_is_not_taken_twice() -> None:
    room = [EQBand(freq=18, gain=3, q=1.3)]
    bus = OutputBusConfig(id="bus1", name="HSU", speaker_eq=_hsu())
    extra = speaker.headroom_db(bus, room, reserved_db=3.1)
    assert -6.7 < extra < -6.3


# ----------------------------------------------------------------- audio through CamillaDSP

RATE = 48000


def _run(tmp_path, built: dict, left, right, channels_out: int = 2) -> list[list[float]]:
    n = len(left)
    (tmp_path / "in.raw").write_bytes(
        b"".join(struct.pack("<ii", int(a * 2147483000), int(b * 2147483000)) for a, b in zip(left, right))
    )
    built = dict(built)
    built["devices"] = {
        "samplerate": RATE,
        "chunksize": 1024,
        "capture": {"type": "RawFile", "filename": str(tmp_path / "in.raw"), "channels": 2, "format": "S32_LE"},
        "playback": {"type": "File", "filename": str(tmp_path / "out.raw"), "channels": channels_out, "format": "S32_LE"},
    }
    (tmp_path / "c.yml").write_text(yaml.safe_dump(built, sort_keys=False))
    r = subprocess.run([BIN, str(tmp_path / "c.yml")], capture_output=True, text=True, timeout=60, check=False)
    raw = (tmp_path / "out.raw").read_bytes()
    assert raw, r.stdout + r.stderr
    values = struct.unpack(f"<{len(raw) // 4}i", raw)
    return [[v / 2147483648 for v in values[c::channels_out]][:n] for c in range(channels_out)]


def _sine(freq: float, level: float = 0.2, seconds: float = 3.0) -> list[float]:
    return [level * math.sin(2 * math.pi * freq * i / RATE) for i in range(int(RATE * seconds))]


def _db(out: list[float], ref: list[float]) -> float:
    tail = slice(len(out) // 2, len(out))  # after the filters have settled
    rms = lambda x: math.sqrt(sum(v * v for v in x[tail]) / len(x[tail]))
    return 20 * math.log10(max(rms(out), 1e-12) / rms(ref))


@needs_bin
def test_mono_is_the_average_of_left_and_right(tmp_path, provide) -> None:
    cfg = provide(_plain(mono=True))
    tone, silence = _sine(100), [0.0] * int(RATE * 3)
    left, right = _run(tmp_path, _build(cfg), tone, silence)
    assert _db(left, tone) == pytest.approx(-6.02, abs=0.1) and left == pytest.approx(right, abs=1e-5)  # dither
    out = _run(tmp_path, _build(cfg), tone, [-v for v in tone])
    assert max(abs(v) for v in out[0][1000:]) < 1e-4


@needs_bin
def test_the_hsu_curve_and_the_protection_as_heard(tmp_path, provide) -> None:
    ok = _build(provide(_plain(speaker_eq=_hsu().model_dump())))
    gain = ok["filters"]["spk_headroom"]["parameters"]["gain"]
    levels = {}
    for freq in (5, 18, 100):
        tone = _sine(freq, seconds=6.0)
        levels[freq] = _db(_run(tmp_path, ok, tone, tone)[0], tone) - gain
    assert levels[100] == pytest.approx(0.0, abs=0.3)
    assert levels[18] == pytest.approx(6.5 - 1.3, abs=0.8)  # the boost, less the low cut's own slope
    assert levels[5] < -25.0

    bad = _build(provide(_plain(speaker_eq=_hsu(low_cut=False).model_dump())))
    tone = _sine(100)
    out = _run(tmp_path, bad, tone, tone)
    assert max(abs(v) for channel in out for v in channel) < 1e-4


@needs_bin
def test_configs_with_everything_pass_camilladsp_check(tmp_path, provide) -> None:
    cfg = provide(_plain(mono=True, speaker_eq=_hsu().model_dump()))
    cfg.volume.mode = "software"
    cfg.eq_presets = [EQPreset(id="p", name="p", bands=[EQBand(freq=40, gain=3, q=2)])]
    cfg.outputs[0].eq_enabled, cfg.outputs[0].eq_preset_id = True, "p"
    bridge = cdsp.build_camilladsp_bridge_config(cfg.audio, cfg.volume, capture_device="hw:2,0", eq_cfg=cfg.eq)
    path = tmp_path / "c.yml"
    path.write_text(yaml.safe_dump(bridge, sort_keys=False))
    r = subprocess.run([BIN, "--check", str(path)], capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stdout + r.stderr


# ----------------------------------------------------------------- fixed movie level


class _Camilla:
    def __init__(self) -> None:
        self.hold_mute = False
        self.sent: list[tuple[float, bool]] = []

    async def set_volume_db(self, db: float, muted: bool = False) -> bool:
        if self.hold_mute:
            db, muted = -80.0, True
        self.sent.append((round(db, 1), muted))
        return True

    async def is_listening(self) -> bool:
        return True


def _movie(tmp_path, monkeypatch, fixed: int | None = 80, volume: int = 30):
    monkeypatch.setattr(volume_mod, "MUTE_SETTLE_S", 0.0)
    monkeypatch.setattr(volume_mod, "FADE_STEP_S", 0.0)
    cfg = HydraConfig()
    cfg.volume.mode = "software"
    cfg.volume.max_volume = 90
    cfg.volume.current_volume = volume
    cfg.profiles.enabled = True
    cfg.profiles.get("home_theater").fixed_volume = fixed
    store = ConfigStore(tmp_path / "config.json")
    store.save(cfg)
    camilla = _Camilla()
    controller = VolumeController(camilla)
    usb = SimpleNamespace(active_routing=False)
    orch = SimpleNamespace(
        pipeline=SimpleNamespace(apply=lambda a, v, eq_cfg=None: None),
        renderers={"usb_input": usb},
        start_enabled_renderers=lambda c: None,
    )
    state = SimpleNamespace(config_store=store, orchestrator=orch, volume_controller=controller)
    return ProfileSwitcher(state), store, controller, camilla, usb


async def _select(sw, store, usb) -> None:
    await sw.on_input("input", "spdif", store.get())
    usb.active_routing = True
    await sw.on_input("settled", None, store.get())


async def _release(sw, store, usb) -> None:
    await sw.on_input("release", None, store.get())
    usb.active_routing = False
    await sw.on_input("settled", None, store.get())


def test_movie_level_holds_and_the_music_volume_returns(tmp_path, monkeypatch) -> None:
    sw, store, vol, camilla, usb = _movie(tmp_path, monkeypatch)

    async def run() -> None:
        cfg = store.get()
        await sw.on_input("input", "spdif", cfg)
        assert camilla.hold_mute and camilla.sent[-1] == (-80.0, True)
        sent = len(camilla.sent)
        await vol.apply(store.get().audio, store.get().volume)  # a renderer asks mid-change
        assert all(x == (-80.0, True) for x in camilla.sent[sent:])
        usb.active_routing = True
        await sw.on_input("settled", None, store.get())
        cfg = store.get()
        assert not camilla.hold_mute and cfg.volume.current_volume == 80 and cfg.profiles.own_volume == 30
        fade = [db for db, muted in camilla.sent[sent:] if not muted]
        assert len(fade) == len(volume_mod.FADE_STEPS_DB) + 1 and fade == sorted(fade)

        await vol.set_volume(10, cfg.audio, cfg.volume)  # the Hydra remote does not move it
        await vol.step_volume(-5, cfg.audio, cfg.volume)
        assert store.get().volume.current_volume == 80 and camilla.sent[-1][0] == fade[-1]
        await vol.set_mute(True, cfg.audio, cfg.volume)  # mute still works
        assert camilla.sent[-1][1] is True
        await vol.set_mute(False, cfg.audio, cfg.volume)
        assert prof.status(cfg)["fixed_volume"] == 80

        await _release(sw, store, usb)
        cfg = store.get()
        assert cfg.volume.current_volume == 30 and cfg.profiles.own_volume is None
        assert prof.status(cfg)["fixed_volume"] is None and not camilla.hold_mute

    asyncio.run(run())


def test_settings_saved_during_a_movie_cannot_move_the_level(tmp_path, monkeypatch) -> None:
    sw, store, _vol, _camilla, usb = _movie(tmp_path, monkeypatch)
    asyncio.run(_select(sw, store, usb))
    cfg = store.get().model_copy(deep=True)
    cfg.volume.current_volume = 5
    store.save(cfg)
    assert store.get().volume.current_volume == 80


def test_the_fixed_level_never_passes_the_maximum(tmp_path, monkeypatch) -> None:
    sw, store, _vol, _camilla, usb = _movie(tmp_path, monkeypatch, fixed=100)
    asyncio.run(_select(sw, store, usb))
    assert store.get().volume.current_volume == 90


def test_streaming_never_starts_at_the_movie_level(tmp_path, monkeypatch) -> None:
    sw, store, vol, camilla, usb = _movie(tmp_path, monkeypatch)

    async def run() -> None:
        await sw.activate("home_theater", "web UI")  # chosen by hand, nothing on the line input
        assert store.get().volume.current_volume == 30
        await sw.activate("music", "web UI")
        await _select(sw, store, usb)
        assert store.get().volume.current_volume == 80
        usb.active_routing = False  # lock released / input unplugged: no release event
        cfg = store.get()
        await vol.apply(cfg.audio, cfg.volume)
        assert store.get().volume.current_volume == 30 and camilla.sent[-1][0] < -20

    asyncio.run(run())


def test_an_input_that_fails_to_start_gets_the_music_volume_back(tmp_path, monkeypatch) -> None:
    sw, store, _vol, camilla, _usb = _movie(tmp_path, monkeypatch)

    async def run() -> None:
        await sw.on_input("input", "spdif", store.get())
        await sw.on_input("settled", None, store.get())  # the input never became active

    asyncio.run(run())
    assert store.get().volume.current_volume == 30 and not camilla.hold_mute


def test_without_a_fixed_level_the_switch_still_fades_and_keeps_the_volume(tmp_path, monkeypatch) -> None:
    sw, store, _vol, camilla, usb = _movie(tmp_path, monkeypatch, fixed=None)
    asyncio.run(_select(sw, store, usb))
    assert store.get().volume.current_volume == 30 and store.get().profiles.own_volume is None
    assert (-80.0, True) in camilla.sent and camilla.sent[-1][1] is False and not camilla.hold_mute


def test_the_usb_input_reports_settled_even_when_it_fails() -> None:
    from app.renderers.usb_input import USBInputRenderer

    events: list[str] = []

    async def hook(event, *_args):
        events.append(event)

    class Broken(USBInputRenderer):
        def __init__(self) -> None:
            pass

        async def _activate_routing(self, *_args):
            raise RuntimeError("no device")

    with pytest.raises(RuntimeError):
        asyncio.run(Broken().activate_routing(HydraConfig(), SimpleNamespace(profile_hook=hook)))
    assert events == ["settled"]


def test_streaming_after_a_silent_input_loss_gets_the_music_volume_first(tmp_path, monkeypatch) -> None:
    sw, store, _vol, camilla, usb = _movie(tmp_path, monkeypatch)

    async def run() -> None:
        await _select(sw, store, usb)
        usb.active_routing = False  # stopped without a release
        await sw.on_input("settled", None, store.get())  # what a streaming "play" sends first

    asyncio.run(run())
    assert store.get().volume.current_volume == 30 and not camilla.hold_mute
    assert camilla.sent[-1][1] is False


def test_a_failed_save_during_a_switch_does_not_leave_the_output_muted(tmp_path, monkeypatch) -> None:
    sw, store, _vol, camilla, _usb = _movie(tmp_path, monkeypatch)

    def broken(_cfg):
        raise OSError("disk full")

    async def run() -> None:
        monkeypatch.setattr(store, "save", broken)
        with pytest.raises(OSError):
            await sw.activate("home_theater", "web UI")

    asyncio.run(run())
    assert not camilla.hold_mute
