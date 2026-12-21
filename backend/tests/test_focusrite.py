"""Unit tests for Focusrite Scarlett (2nd/3rd/4th Gen) & FCP (16i16/18i16/18i20) integration."""

from __future__ import annotations

from app.audio.focusrite import (
    infer_scarlett_generation,
    is_fcp_model,
    parse_amixer_controls_output,
    set_focusrite_control,
)


def test_infer_generation_and_fcp_detection() -> None:
    assert infer_scarlett_generation("Scarlett 6i6 USB") == "2nd Gen"
    assert infer_scarlett_generation("Scarlett 2i2 USB", "Line In 1 Air Capture Switch") == "3rd/4th Gen"
    assert infer_scarlett_generation("Scarlett 16i16 4th Gen") == "4th Gen"
    assert is_fcp_model("Scarlett 16i16 4th Gen", "4th Gen") is True
    assert is_fcp_model("Scarlett 18i20 4th Gen", "4th Gen") is True
    assert is_fcp_model("Scarlett 6i6 USB", "2nd Gen") is False
    assert is_fcp_model("Scarlett 2i2 4th Gen", "4th Gen") is False


def test_parse_amixer_controls_output() -> None:
    sample = """
numid=1,iface=MIXER,name='Clock Source'
  ; type=ENUMERATED,access=rw------,values=1,items=2
  ; Item #0 'Internal'
  ; Item #1 'S/PDIF'
  : values=1
numid=2,iface=MIXER,name='Sync Status'
  ; type=ENUMERATED,access=r-------,values=1,items=2
  ; Item #0 'Unlocked'
  ; Item #1 'Locked'
  : values=1
numid=3,iface=MIXER,name='MSD Mode'
  ; type=BOOLEAN,access=rw------,values=1
  : values=off
numid=4,iface=MIXER,name='Line In 1 Phantom Power Capture Switch'
  ; type=BOOLEAN,access=rw------,values=1
  : values=on
numid=5,iface=MIXER,name='Line In 1 Level Capture Enum'
  ; type=ENUMERATED,access=rw------,values=1,items=2
  ; Item #0 'Line'
  ; Item #1 'Inst'
  : values=0
"""
    parsed = parse_amixer_controls_output(sample)
    assert parsed["clock_source"] == "S/PDIF"
    assert parsed["clock_choices"] == ["Internal", "S/PDIF"]
    assert parsed["sync_status"] == "Locked"
    assert parsed["msd_mode"] is False
    names = [c["name"] for c in parsed["controls"]]
    assert "Line In 1 Phantom Power Capture Switch" in names
    assert "Line In 1 Level Capture Enum" in names


def test_set_focusrite_control_rejects_injection() -> None:
    assert set_focusrite_control(1, "Clock Source; rm -rf /", "Internal")["ok"] is False
    assert set_focusrite_control(1, "Clock Source", "Internal && whoami")["ok"] is False


def test_parse_writable_controls_for_snapshot() -> None:
    from app.audio.focusrite import parse_writable_controls_for_snapshot

    sample = """
numid=1,iface=MIXER,name='Clock Source'
  ; type=ENUMERATED,access=rw------,values=1,items=2
  ; Item #0 'Internal'
  ; Item #1 'S/PDIF'
  : values=1
numid=2,iface=MIXER,name='Sync Status'
  ; type=ENUMERATED,access=r-------,values=1,items=2
  ; Item #0 'Unlocked'
  ; Item #1 'Locked'
  : values=1
numid=3,iface=MIXER,name='PCM 01 Capture Enum'
  ; type=ENUMERATED,access=rw------,values=1,items=2
  ; Item #0 'Off'
  ; Item #1 'Analogue 1'
  : values=1
"""
    ctrls = parse_writable_controls_for_snapshot(sample)
    assert len(ctrls) == 2
    assert ctrls[0] == {"name": "Clock Source", "type": "ENUMERATED", "value": "S/PDIF"}
    assert ctrls[1] == {"name": "PCM 01 Capture Enum", "type": "ENUMERATED", "value": "Analogue 1"}


def test_parse_routing_graph() -> None:
    from app.audio.focusrite import parse_routing_graph

    sample = """
numid=1,iface=MIXER,name='PCM 01 Capture Enum'
  ; type=ENUMERATED,access=rw------,values=1,items=2
  ; Item #0 'Off'
  ; Item #1 'Analogue 1'
  : values=1
numid=2,iface=MIXER,name='Analogue Output 01 Playback Enum'
  ; type=ENUMERATED,access=rw------,values=1,items=2
  ; Item #0 'Off'
  ; Item #1 'PCM 1'
  : values=1
"""
    g = parse_routing_graph(sample)
    assert g["sources"]["hw_in"] == ["Analogue 1"]
    assert g["sources"]["pcm_out"] == ["PCM 1"]
    assert g["sinks"]["pcm_in"] == ["PCM 1"]
    assert g["sinks"]["hw_out"] == ["Analogue 1"]
    assert len(g["connections"]) == 2


def test_build_device_profile_models() -> None:
    from app.audio.focusrite import build_device_profile

    solo = build_device_profile("Scarlett Solo USB", "3rd Gen")
    assert solo["profile_id"] == "solo-3g"
    assert solo["has_routing"] is False
    assert solo["has_mixer"] is False
    assert solo["has_direct_monitor_switch"] is True

    six = build_device_profile("Scarlett 6i6 USB", "2nd Gen")
    assert six["profile_id"] == "6i6-2g"
    assert six["has_routing"] is True
    assert six["has_mixer"] is True

    big = build_device_profile("Scarlett 16i16 4th Gen", "4th Gen")
    assert big["profile_id"] == "16i16-4g"
    assert big["has_routing"] is True
    assert big["has_mixer"] is True
    assert big["has_monitor_groups"] is True
    assert "Autogain" in big["input_features"]
    assert "Safe" in big["input_features"]


def test_parse_full_mixer_state() -> None:
    from app.audio.focusrite import parse_full_mixer_state

    sample = """
numid=1,iface=MIXER,name='Clock Source'
  ; type=ENUMERATED,access=rw------,values=1,items=2
  ; Item #0 'Internal'
  ; Item #1 'S/PDIF'
  : values=1
numid=2,iface=MIXER,name='Sync Status'
  ; type=ENUMERATED,access=r-------,values=1,items=2
  ; Item #0 'Unlocked'
  ; Item #1 'Locked'
  : values=1
numid=3,iface=MIXER,name='PCM 01 Capture Enum'
  ; type=ENUMERATED,access=rw------,values=1,items=2
  ; Item #0 'Off'
  ; Item #1 'Analogue 1'
  : values=0
numid=4,iface=MIXER,name='Mix A Input 01 Playback Volume'
  ; type=INTEGER,access=rw---R--,values=1,min=0,max=160,step=1
  : values=120
numid=5,iface=MIXER,name='Line In 1 Phantom Power Capture Switch'
  ; type=BOOLEAN,access=rw------,values=1
  : values=on
numid=6,iface=MIXER,name='Line In 1 Air Capture Switch'
  ; type=BOOLEAN,access=rw------,values=1
  : values=off
numid=7,iface=MIXER,name='Line Out 1 Playback Volume'
  ; type=INTEGER,access=rw---R--,values=1,min=0,max=127,step=1
  : values=100
"""
    st = parse_full_mixer_state(sample)
    assert st["meta"]["clock_source"] == "S/PDIF"
    assert st["meta"]["sync_status"] == "Locked"
    assert len(st["routing"]["all_sinks"]) == 1
    assert st["routing"]["all_sinks"][0]["label"] == "PCM 1"
    assert st["mixer"]["mixes"] == ["A"]
    assert st["mixer"]["inputs"] == ["In 1"]
    assert st["mixer"]["cells"][0]["volume"]["value"] == "120"
    assert st["mixer"]["cells"][0]["volume"]["max"] == 160
    assert len(st["input_strips"]) == 1
    assert len(st["input_strips"][0]["controls"]) == 2
    assert len(st["output_strips"]) == 1
    assert any(p["id"] == "spdif_clock" for p in st["presets"])


def test_parse_level_meters() -> None:
    from app.audio.focusrite import parse_level_meters

    sample = """
numid=99,iface=MIXER,name='Level Meter'
  ; type=INTEGER,access=r-------,values=3,min=0,max=4095,step=0
  : values=0,2048,4095
"""
    res = parse_level_meters(sample)
    assert res["count"] == 3
    assert res["meters"][0]["db"] == -96.0
    assert res["meters"][0]["clip"] is False
    assert 49.0 <= res["meters"][1]["pct"] <= 51.0
    assert res["meters"][2]["clip"] is True



