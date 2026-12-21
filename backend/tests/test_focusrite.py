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

