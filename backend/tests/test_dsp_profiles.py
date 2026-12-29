"""DSP profiles (v6.6.0): Music / Home Theater, latency modes, input triggers, manual switch."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.audio import camilladsp as cdsp
from app.audio import profiles as prof
from app.audio.latency import block_ms, chunk_frames
from app.audio.profile_switch import ProfileSwitcher
from app.config import (
    ConfigStore,
    CrossoverFilter,
    EQBand,
    EQPreset,
    HydraConfig,
    OutputBusConfig,
    ProfilesConfig,
)
from app.output import engine

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "camilla_cdsp_config.sh"


def _cfg() -> HydraConfig:
    cfg = HydraConfig()
    cfg.eq_presets = [
        EQPreset(id="fir", name="DecayCore FIR", left_impulse_path="/x/l.wav", right_impulse_path="/x/r.wav", impulse_taps=16384),
        EQPreset(id="iir", name="HT IIR", bands=[EQBand(freq=40, gain=-4, q=4)]),
    ]
    cfg.outputs[0].eq_enabled = True
    cfg.outputs[0].eq_preset_id = "fir"
    cfg.profiles.enabled = True
    return cfg


# ----------------------------------------------------------------- latency


@pytest.mark.parametrize(
    "rate,mode,frames",
    [(48000, "standard", 1024), (48000, "low", 512), (48000, "lowest", 256), (96000, "low", 1024), (192000, "lowest", 1024)],
)
def test_latency_modes_scale_the_block_size(rate, mode, frames) -> None:
    assert chunk_frames(rate, mode) == frames
    assert round(block_ms(48000, "low"), 1) == 10.7


def test_bridge_config_uses_the_latency_mode() -> None:
    cfg = HydraConfig()
    cfg.audio.latency_mode = "low"
    cfg.audio.device_id = "hw:1,0"
    data = cdsp.build_camilladsp_bridge_config(cfg.audio, cfg.volume, capture_device="hw:2,0", capture_rate=48000)
    assert data["devices"]["chunksize"] == 512 and data["devices"]["target_level"] == 1024


def test_cdsp_template_carries_the_divisor_and_the_script_applies_it(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cdsp, "_config_provider", None)
    cfg = HydraConfig()
    cfg.audio.latency_mode = "lowest"
    cfg.volume.mode = "software"
    mgr = engine.CamillaDSPManager(config_path=tmp_path / "camilladsp.yml")
    text = mgr.render_cdsp_template(cfg.audio, cfg.volume)
    assert text.startswith("# hydra-chunk-divisor: 4\n") and "chunksize: $chunksize$" in text
    (tmp_path / "camilladsp_in.yml").write_text(text)
    (tmp_path / "hydrasound.yml").write_text("")
    env = {"HYDRA_CONFIG_PATH": str(tmp_path / "hydrasound.yml"), "PATH": "/usr/bin:/bin"}
    subprocess.run(["bash", str(SCRIPT), "S32LE", "48000", "2"], check=True, env=env)
    assert "chunksize: 256\n" in (tmp_path / "camilladsp.yml").read_text()
    subprocess.run(["bash", str(SCRIPT), "S32LE", "96000", "2"], check=True, env=env)
    assert "chunksize: 512\n" in (tmp_path / "camilladsp.yml").read_text()


def test_standard_template_has_no_divisor(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cdsp, "_config_provider", None)
    cfg = HydraConfig()
    cfg.volume.mode = "software"
    mgr = engine.CamillaDSPManager(config_path=tmp_path / "camilladsp.yml")
    assert "hydra-chunk-divisor" not in mgr.render_cdsp_template(cfg.audio, cfg.volume)


# ----------------------------------------------------------------- capture / apply / switch


def test_profiles_remember_their_own_eq_and_latency() -> None:
    cfg = _cfg()
    ht, changes = prof.switch(cfg, "home_theater")  # first visit: not captured yet
    assert ht.profiles.active_id == "home_theater" and ht.audio.latency_mode == "low"
    assert ht.outputs[0].eq_preset_id == "fir"  # an uncaptured profile leaves the EQ alone
    assert any(c.startswith("latency standard -> low") for c in changes)
    assert prof.warnings(ht) and "FIR" in prof.warnings(ht)[0]
    ht.outputs[0].eq_preset_id = "iir"  # the user picks an IIR preset while in Home Theater
    music, changes = prof.switch(ht, "music")
    assert music.outputs[0].eq_preset_id == "fir" and music.audio.latency_mode == "standard"
    assert "bus1.eq 'HT IIR' -> 'DecayCore FIR' FIR" in changes
    back, _ = prof.switch(music, "home_theater")
    assert back.outputs[0].eq_preset_id == "iir" and back.audio.latency_mode == "low"
    assert prof.warnings(back) == []


def test_a_switch_never_touches_crossovers_or_destinations() -> None:
    cfg = _cfg()
    cfg.multichannel.enabled = True
    cfg.multichannel.device_id = "hw:CARD=X,DEV=0"
    tw = OutputBusConfig(id="bus2", name="Tweeters", channel_offset=2, crossover_role="tweeter")
    tw.xo_highpass = CrossoverFilter(enabled=True, freq=2000.0)
    cfg.outputs.append(tw)
    ht, _ = prof.switch(cfg, "home_theater")
    ht.outputs[1].xo_highpass.freq = 2500.0  # edited while in HT: crossover is not per profile
    ht.outputs[1].muted = True
    music, _ = prof.switch(ht, "music")
    assert music.outputs[1].xo_highpass.freq == 2500.0 and music.outputs[1].crossover_role == "tweeter"
    assert music.outputs[1].muted is False  # outputs on/off are per profile
    assert prof.switch(music, "home_theater")[0].outputs[1].muted is True


def test_multichannel_matrix_is_per_profile() -> None:
    cfg = _cfg()
    cfg.multichannel.enabled = True
    cfg.multichannel.device_id = "hw:CARD=X,DEV=0"
    cfg.outputs.append(OutputBusConfig(id="bus2", name="Subs", channel_offset=2))
    cfg.multichannel.matrix = {"input_a": ["bus1", "bus2"], "input_b": ["bus1", "bus2"]}
    ht, _ = prof.switch(cfg, "home_theater")
    ht.multichannel.matrix = {"input_a": ["bus1"], "input_b": ["bus2"]}
    music, _ = prof.switch(ht, "music")
    assert music.multichannel.matrix == {"input_a": ["bus1", "bus2"], "input_b": ["bus1", "bus2"]}
    assert prof.switch(music, "home_theater")[0].multichannel.matrix == {"input_a": ["bus1"], "input_b": ["bus2"]}


def test_a_deleted_preset_falls_back_to_no_eq() -> None:
    cfg = _cfg()
    ht, _ = prof.switch(cfg, "home_theater")
    ht.outputs[0].eq_preset_id = "iir"
    music, _ = prof.switch(ht, "music")
    music.eq_presets = [p for p in music.eq_presets if p.id != "iir"]
    back, _ = prof.switch(music, "home_theater")
    assert back.outputs[0].eq_enabled is False and back.outputs[0].eq_preset_id is None


def test_profiles_config_rejects_bad_references() -> None:
    with pytest.raises(ValueError, match="unknown DSP profile"):
        ProfilesConfig(default_id="nope")
    with pytest.raises(ValueError, match="unique"):
        ProfilesConfig(profiles=[{"id": "a", "name": "A"}, {"id": "a", "name": "B"}], active_id="a", default_id="a", input_map={})
    with pytest.raises(ValueError, match="unknown input"):
        ProfilesConfig(input_map={"hdmi": "music"})


def test_input_map_and_cycling() -> None:
    cfg = _cfg()
    cfg.profiles.input_map = {"analog": "music", "spdif": "home_theater"}
    assert prof.profile_for_input(cfg, "spdif") == "home_theater"
    assert prof.profile_for_input(cfg, "analog") == "music"
    assert prof.next_profile_id(cfg) == "home_theater"


def test_rear_dba_off_disables_the_tee(monkeypatch) -> None:
    cfg = HydraConfig()
    cfg.system.node_role = "master"
    cfg.dba.enabled = True
    monkeypatch.setattr(cdsp, "_config_provider", lambda: cfg)
    assert cdsp.dba_tee_config() is not None
    cfg.dba.rear_output_enabled = False
    assert cdsp.dba_tee_config() is None


def test_line_input_bridge_feeds_the_dba_tee_on_a_master(monkeypatch) -> None:
    cfg = HydraConfig()
    cfg.system.node_role = "master"
    cfg.dba.enabled = True
    cfg.audio.device_id = "hw:1,0"
    monkeypatch.setattr(cdsp, "_config_provider", lambda: cfg)
    monkeypatch.setattr(cdsp, "tee_pcm_written", True)
    data = cdsp.build_camilladsp_bridge_config(cfg.audio, cfg.volume, capture_device="hw:2,0", capture_rate=48000)
    assert data["devices"]["playback"]["device"] == cdsp.DBA_TEE_PCM
    assert data["devices"]["samplerate"] == cfg.dba.aes67_sample_rate
    monkeypatch.setattr(cdsp, "tee_pcm_written", False)  # asound.conf has no tee: DAC only
    data = cdsp.build_camilladsp_bridge_config(cfg.audio, cfg.volume, capture_device="hw:2,0", capture_rate=48000)
    assert data["devices"]["playback"]["device"] == "hw:1,0" and data["devices"]["samplerate"] == 48000


# ----------------------------------------------------------------- switcher (line input hooks)


def _switcher(tmp_path, cfg: HydraConfig):
    store = ConfigStore(tmp_path / "config.json")
    store.save(cfg)
    applied = []
    pipeline = SimpleNamespace(apply=lambda a, v, eq_cfg=None: applied.append(a.latency_mode))
    orch = SimpleNamespace(pipeline=pipeline, renderers={}, start_enabled_renderers=lambda c: applied.append("restart"))
    state = SimpleNamespace(config_store=store, orchestrator=orch)
    return ProfileSwitcher(state), store, applied


def test_selecting_an_input_loads_its_profile_and_release_returns_to_music(tmp_path, caplog) -> None:
    sw, store, applied = _switcher(tmp_path, _cfg())
    with caplog.at_level("INFO"):
        new = asyncio.run(sw.on_input("input", "spdif", store.get()))
    assert new.profiles.active_id == "home_theater" and store.get().audio.latency_mode == "low"
    assert applied == ["low"]  # the streaming template / asound.conf rebuilt for the new profile
    assert "DSP profile: music -> home_theater (spdif input selected)" in caplog.text
    back = asyncio.run(sw.on_input("release", None, store.get()))
    assert back.profiles.active_id == "music" and store.get().audio.latency_mode == "standard"


def test_no_switch_when_profiles_are_off_or_while_reactivating(tmp_path) -> None:
    cfg = _cfg()
    cfg.profiles.enabled = False
    sw, store, _ = _switcher(tmp_path, cfg)
    assert asyncio.run(sw.on_input("input", "spdif", store.get())).profiles.active_id == "music"
    cfg.profiles.enabled = True
    store.save(cfg)
    sw._reactivating = True
    assert asyncio.run(sw.on_input("input", "spdif", store.get())).profiles.active_id == "music"


def test_manual_switch_restarts_streaming_and_cycle_wraps(tmp_path) -> None:
    sw, store, applied = _switcher(tmp_path, _cfg())
    store_cfg = store.get()
    store_cfg.volume.mode = "hardware"  # no software volume re-apply in this test
    store.save(store_cfg)
    res = asyncio.run(sw.activate("home_theater", "web UI"))
    assert res == {"ok": True, "active_id": "home_theater", "changed": True} and applied == ["restart"]
    assert asyncio.run(sw.cycle())["active_id"] == "music"
    assert asyncio.run(sw.activate("nope", "web UI"))["ok"] is False


def test_the_same_switch_sent_twice_restarts_the_live_input_once(tmp_path) -> None:
    sw, store, _ = _switcher(tmp_path, _cfg())
    calls: list[str] = []

    async def stop(*_args):
        calls.append("stop")
        await asyncio.sleep(0.05)  # the second command arrives here
        return {"ok": True}

    async def start(_cfg_now):
        calls.append("start")
        return {"ok": True}

    usb_in = SimpleNamespace(active_routing=True, deactivate_routing=stop)
    sw.state.orchestrator.renderers = {"usb_input": usb_in}
    sw._reactivate_input = start

    async def both():
        return await asyncio.gather(
            sw.activate("home_theater", "IR key"), sw.activate("home_theater", "Network key")
        )

    first, second = asyncio.run(both())
    assert first["changed"] is True and second["changed"] is False
    assert calls == ["stop", "start"] and store.get().profiles.active_id == "home_theater"


# ----------------------------------------------------------------- API


@pytest.fixture
def client(tmp_path, monkeypatch):
    from app.main import app
    from fastapi.testclient import TestClient

    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    with TestClient(app, follow_redirects=False) as c:
        yield c


def test_profiles_api_round_trip(client) -> None:
    got = client.get("/api/v2/profiles").json()
    assert got["settings"]["enabled"] is False and got["status"]["active_id"] == "music"
    body = {
        "enabled": True,
        "default_id": "music",
        "input_map": {"analog": "music", "spdif": "home_theater"},
        "profiles": [
            {"id": "music", "name": "Music", "latency_mode": "standard"},
            {"id": "home_theater", "name": "Movies", "latency_mode": "lowest", "dba_rear_enabled": False},
        ],
    }
    res = client.put("/api/v2/profiles", json=body)
    assert res.status_code == 200, res.text
    assert res.json()["settings"]["profiles"][1]["name"] == "Movies"
    assert client.get("/api/status").json()["dsp_profile"]["enabled"] is True
    bad = dict(body, default_id="nope")
    assert client.put("/api/v2/profiles", json=bad).status_code == 422
    assert client.post("/api/v2/profiles/activate", json={"id": "nope"}).status_code == 409


def test_rear_sub_is_a_dba_sub_for_music_and_a_plain_sub_for_video() -> None:
    cfg = _cfg()
    cfg.system.node_role = "master"
    cfg.dba.enabled = True
    cfg.dba.polarity_inverted = True
    cfg.dba.rear_delay_ms = 105.45
    cfg.dba.peq_bands = [EQBand(freq=35.9, gain=-3.2, q=4)]
    ht, _ = prof.switch(cfg, "home_theater")
    assert ht.dba.polarity_inverted is True  # first visit keeps the current rear settings
    ht.dba.polarity_inverted = False  # plain subwoofer for video: own polarity, delay, PEQ
    ht.dba.rear_delay_ms = 12.0
    ht.dba.peq_bands = []
    music, changes = prof.switch(ht, "music")
    assert music.dba.polarity_inverted is True and music.dba.rear_delay_ms == 105.45 and len(music.dba.peq_bands) == 1
    assert "dba.polarity_inverted False -> True" in changes and "dba.peq_bands 0 -> 1 band(s)" in changes
    back, _ = prof.switch(music, "home_theater")
    assert back.dba.polarity_inverted is False and back.dba.rear_delay_ms == 12.0 and back.dba.peq_bands == []


def test_six_output_buses_are_allowed() -> None:
    cfg = HydraConfig()
    cfg.outputs = [OutputBusConfig(id=f"bus{i}", name=f"B{i}", channel_offset=2 * (i - 1)) for i in range(1, 7)]
    assert len(HydraConfig.model_validate(cfg.model_dump()).outputs) == 6
    cfg.outputs.append(OutputBusConfig(id="bus7", name="B7"))
    with pytest.raises(ValueError, match="between 1 and 6"):
        HydraConfig.model_validate(cfg.model_dump())


def test_linked_followers_change_with_the_line_input(tmp_path) -> None:
    from app.audio.profile_switch import followers_left_alone

    sw, store, _ = _switcher(tmp_path, _cfg())
    told = []

    async def propagate(profile_id: str) -> list:
        await asyncio.sleep(0.01)  # the network
        told.append(profile_id)
        return []

    sw.state.cluster_manager = SimpleNamespace(propagate_profile_change=propagate)
    sw.state.profile_switcher = sw

    async def run() -> None:
        await sw.on_input("input", "spdif", store.get())
        assert told == []  # the sound does not wait for the followers
        await sw._follow_task
        assert told == ["home_theater"]
        await sw.on_input("input", "spdif", store.get())  # already there: nothing to tell
        await sw._follow_task
        assert told == ["home_theater"]
        await sw.on_input("release", None, store.get())
        await sw._follow_task
        assert told == ["home_theater", "music"]
        with followers_left_alone(sw.state):  # a latency or confidence test
            await sw.on_input("input", "spdif", store.get())
        await sw._follow_task
        assert told == ["home_theater", "music"]
        assert sw.leave_followers is False

        # Input switched on and off quickly: the followers end where the Leader ends.
        await sw.on_input("release", None, store.get())
        await asyncio.sleep(0)
        await sw.on_input("input", "spdif", store.get())
        await sw.on_input("release", None, store.get())
        await sw._follow_task
        assert told[-1] == "music"

    asyncio.run(run())


def test_a_follower_that_fails_does_not_stop_the_next_switch(tmp_path, caplog) -> None:
    sw, store, _ = _switcher(tmp_path, _cfg())

    async def broken(profile_id: str) -> list:
        raise OSError("no route")

    sw.state.cluster_manager = SimpleNamespace(propagate_profile_change=broken)

    async def run() -> None:
        new = await sw.on_input("input", "spdif", store.get())
        await sw._follow_task
        assert new.profiles.active_id == "home_theater"

    asyncio.run(run())
    assert "after an input change failed: no route" in caplog.text
