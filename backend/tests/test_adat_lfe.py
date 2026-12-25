"""The ADAT input from a second 16i16, and its LFE channel."""

from app.audio import interfaces, multichannel
from app.config import CrossoverFilter, HydraConfig, MultichannelConfig, OutputBusConfig

ITF = next(i for i in interfaces.CATALOG if i.id == "16i16-4g")
JACK = next(j for j in ITF.inputs if j.id == "adat_1_3")


def _cfg(monkeypatch, lfe=True):
    monkeypatch.setattr(multichannel, "input_jack", lambda device, port: JACK if port == "adat_1_3" else None)
    sub = OutputBusConfig(
        id="bus2",
        name="HSU",
        channel_offset=10,
        crossover_role="subwoofer",
        lfe=lfe,
        xo_highpass=CrossoverFilter(enabled=True, freq=20),
        xo_lowpass=CrossoverFilter(enabled=True, freq=65),
    )
    cfg = HydraConfig(outputs=[OutputBusConfig(id="bus1", name="Mains"), sub])
    cfg.multichannel = MultichannelConfig(enabled=True, device_id="hw:2,0", device_channels=14, matrix={"input_a": ["bus1", "bus2"], "input_b": ["bus1", "bus2"]})
    cfg.renderers.usb_input.input_port = "adat_1_3"
    return cfg


def _build(cfg, input_id, **kw):
    return multichannel.build_multichannel_camilladsp_config(cfg, input_id, capture_rate=96000, **kw)


def _sources(data, dest):
    return [m["sources"][0]["channel"] for m in data["mixers"][multichannel.MIXER]["mapping"] if m["dest"] == dest]


def test_the_lfe_output_plays_the_third_channel_without_the_low_pass(monkeypatch):
    data = _build(_cfg(monkeypatch), "input_b", bridge=True, capture_device="hw:2,0", capture_channel_count=14, capture_first=10)
    assert _sources(data, 0) == [10] and _sources(data, 1) == [11]
    assert _sources(data, 10) == [12] and _sources(data, 11) == [12]
    assert "bus2_xo_hp" in data["filters"] and "bus2_xo_lp" not in data["filters"]


def test_music_and_unticked_outputs_keep_left_and_right(monkeypatch):
    music = _build(_cfg(monkeypatch), "input_a")
    plain = _build(_cfg(monkeypatch, lfe=False), "input_b", bridge=True, capture_device="hw:2,0", capture_channel_count=14, capture_first=10)
    for data in (music, plain):
        assert "bus2_xo_lp" in data["filters"]
        assert _sources(data, 11) != [12]


def test_catalog():
    assert JACK.channel == 10 and JACK.lfe == "ADAT 3" and JACK.kind == "adat"
    assert any(j.id == "adat_out_1_2" and j.channel == 10 for j in ITF.outputs)
