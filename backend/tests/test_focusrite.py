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





class _Fake16i16:
    """Stand-in for `amixer` on a 16i16 4th Gen, with control names as fcp-server creates them."""

    MIXES = tuple(f"Mix {c}" for c in "ABCDEFGHIJKL")
    HW = (*(f"Analogue {n}" for n in range(1, 7)), "S/PDIF 1", "S/PDIF 2")

    def __init__(self, main_group: tuple[int, ...] = ()) -> None:
        pcm = [f"PCM {n}" for n in range(1, 19)]
        choices = ["Off", *self.HW, *pcm, *self.MIXES]
        self.enums: dict[str, list] = {}
        for n in range(1, 9):
            self.enums[f"Analogue {n} Playback Enum"] = [choices, "Off"]
        self.enums["S/PDIF 1 Playback Enum"] = [choices, "Off"]
        for n in range(1, 19):
            self.enums[f"PCM {n} Capture Enum"] = [choices, "Off"]
        # Hard-wired and locked on the real device: 1-18 carry PCM 1-18, then the hardware inputs.
        wired = [*pcm, *self.HW]
        for n in range(1, 35):
            self.enums[f"Mixer {n} Capture Enum"] = [choices, wired[n - 1] if n <= len(wired) else "Off"]
        for n in (1, 2):
            self.enums[f"Main Group Output {n} Source Playback Enum"] = [["PCM 1", "PCM 2", "Mix A", "Mix B"], "PCM 1"]
        self.volumes = {f"Mix {m} Input {n:02d} Playback Volume": 0 for m in "ABC" for n in (1, 2, 3)}
        self.volumes.update({f"Mix {m} Input {n} Playback Volume": 0 for m in "ABC" for n in (19, 20)})
        self.volumes["Mix C Input 03 Playback Volume"] = 8192
        self.main_group = main_group
        self.writes: list[str] = []

    def contents(self) -> str:
        out = []
        for name, (items, value) in self.enums.items():
            out.append(f"numid=1,iface=MIXER,name='{name}'")
            access = "rw--l-W-" if name.startswith("Mixer ") else "rw------"
            out.append(f"  ; type=ENUMERATED,access={access},values=1,items={len(items)}")
            out += [f"  ; Item #{i} '{item}'" for i, item in enumerate(items)]
            out.append(f"  : values={items.index(value)}")
        for name, value in self.volumes.items():
            out.append(f"numid=2,iface=MIXER,name='{name}'")
            out.append("  ; type=INTEGER,access=rw---R--,values=1,min=0,max=32613,step=0")
            out.append(f"  : values={value}")
            out.append("  | dBlinear-min=-9999999dB,max=12.00dB")
        for n in (1, 2):
            out.append(f"numid=3,iface=MIXER,name='Main Group Output {n} Playback Switch'")
            out.append("  ; type=BOOLEAN,access=rw------,values=1")
            out.append(f"  : values={'on' if n in self.main_group else 'off'}")
        return "\n".join(out)

    def run(self, argv, **_kwargs):
        import subprocess

        if argv[3] == "cset":
            name, value = argv[4][len("name='"):-1], argv[5]
            self.writes.append(name)
            if name.startswith("Mixer "):
                return subprocess.CompletedProcess(argv, 1, "", "amixer: Unable to find simple control")
            if name in self.enums:
                assert value in self.enums[name][0], (name, value)
                self.enums[name][1] = value
            else:
                self.volumes[name] = int(value)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, self.contents(), "")


def _fake(monkeypatch, **kwargs) -> _Fake16i16:
    import app.audio.focusrite as fr

    fake = _Fake16i16(**kwargs)
    monkeypatch.setattr(fr.subprocess, "run", fake.run)
    return fake


def test_16i16_outputs_and_mixer_inputs_appear_in_routing(monkeypatch) -> None:
    from app.audio.focusrite import get_focusrite_mixer

    _fake(monkeypatch)
    sinks = get_focusrite_mixer(4)["routing"]["sinks"]
    assert sinks["hw_out"] == [*(f"Analogue {n}" for n in range(1, 9)), "Main Group 1", "Main Group 2", "S/PDIF 1"]
    assert len(sinks["mix_in"]) == 34


def test_spdif_source_can_be_routed(monkeypatch) -> None:
    fake = _fake(monkeypatch)
    assert set_focusrite_control(4, "Analogue 1 Playback Enum", "S/PDIF 1")["ok"] is True
    assert fake.enums["Analogue 1 Playback Enum"][1] == "S/PDIF 1"


def test_16i16_transparent_passthrough(monkeypatch) -> None:
    from app.audio.focusrite import apply_focusrite_preset

    fake = _fake(monkeypatch, main_group=(1,))
    res = apply_focusrite_preset(4, "transparent")
    assert res["ok"] and not res["errors"]
    for n in range(1, 9):
        assert fake.enums[f"Analogue {n} Playback Enum"][1] == f"PCM {n}"
    assert fake.enums["PCM 1 Capture Enum"][1] == "Analogue 1"
    assert fake.enums["PCM 7 Capture Enum"][1] == "Off"  # there is no analogue input 7
    assert set(fake.volumes.values()) == {0}
    assert "Main Group Output 2 Source Playback Enum" not in fake.writes  # not in the group
    assert apply_focusrite_preset(4, "transparent")["applied_count"] == 0  # nothing left to change


def test_16i16_direct_monitor(monkeypatch, caplog) -> None:
    import logging

    from app.audio.focusrite import apply_focusrite_preset

    fake = _fake(monkeypatch, main_group=(2,))
    with caplog.at_level(logging.INFO, logger="app.audio.focusrite"):
        res = apply_focusrite_preset(4, "direct_monitor")
    assert res["ok"] and not res["errors"]
    assert not [w for w in fake.writes if w.startswith("Mixer ")]  # locked: never written
    assert fake.enums["Analogue 1 Playback Enum"][1] == "Mix A"
    assert fake.enums["Analogue 2 Playback Enum"][1] == "Mix B"
    assert fake.enums["Main Group Output 2 Source Playback Enum"][1] == "Mix B"
    assert fake.volumes["Mix A Input 19 Playback Volume"] == 2058  # Analogue 1 at -12 dB
    assert fake.volumes["Mix B Input 20 Playback Volume"] == 2058  # Analogue 2
    assert fake.volumes["Mix A Input 01 Playback Volume"] == 0  # Pi playback stays out of the monitor mix
    assert fake.volumes["Mix A Input 20 Playback Volume"] == 0
    assert fake.volumes["Mix C Input 03 Playback Volume"] == 8192  # other mixes untouched
    assert len(caplog.records) == 1  # one summary line, not one per control


def test_raw_for_db_scales() -> None:
    from app.audio.focusrite import _raw_for_db

    fcp = {"min": 0, "max": 32613, "db": "dBlinear-min=-9999999dB,max=12.00dB"}
    scarlett2 = {"min": 0, "max": 172, "db": "dBscale-min=-80.00dB,step=0.50dB,mute=1"}
    assert _raw_for_db(fcp, 0.0) == 8192
    assert _raw_for_db(scarlett2, 0.0) == 160
    assert _raw_for_db({"min": 0, "max": 100, "db": ""}, -12.0) is None


def test_16i16_clock_control_and_output_strips(monkeypatch) -> None:
    import app.audio.focusrite as fr

    sample = "\n".join(
        f"numid=1,iface=MIXER,name='{name}'\n  ; type={kind},access=rw------,values=1{extra}"
        for name, kind, extra in [
            ("Clock Source Clock Source", "ENUMERATED", ",items=2\n  ; Item #0 'Internal'\n  ; Item #1 'S/PDIF'\n  : values=0"),
            ("Analogue 1 Playback Volume", "INTEGER", ",min=-127,max=0,step=1\n  : values=0"),
            ("Line 1 Mute Playback Switch", "BOOLEAN", "\n  : values=off"),
            ("Line In 1 Gain Capture Volume", "INTEGER", ",min=0,max=70,step=1\n  : values=0"),
            ("Master Playback Volume", "INTEGER", ",min=-127,max=0,step=1\n  : values=0"),
        ]
    )
    state = fr.parse_full_mixer_state(sample)
    assert state["meta"]["clock_control"] == "Clock Source Clock Source"
    assert fr.parse_amixer_controls_output(sample)["clock_control"] == "Clock Source Clock Source"
    assert [(s["label"], [c["short_label"] for c in s["controls"]]) for s in state["output_strips"]] == [
        ("Analogue 1", ["Volume", "Mute"])
    ]
    assert [s["label"] for s in state["input_strips"]] == ["Line In 1"]
    assert [c["name"] for c in state["monitor_controls"]] == ["Master Playback Volume"]

    sent: list[str] = []

    def run(argv, **_kwargs):
        import subprocess

        if argv[3] == "cset":
            sent.append(argv[4])
        return subprocess.CompletedProcess(argv, 0, sample, "")

    monkeypatch.setattr(fr.subprocess, "run", run)
    assert fr.apply_focusrite_preset(4, "spdif_clock")["ok"]
    assert sent == ["name='Clock Source Clock Source'"]


def test_6i6_output_volumes_and_dbminmax_levels() -> None:
    from app.audio.focusrite import _raw_for_db, parse_full_mixer_state

    sample = """
numid=8,iface=MIXER,name='Line 01 (Headphones 1 L) Playback Volume'
  ; type=INTEGER,access=rw---R--,values=1,min=0,max=127,step=1
  : values=127
  | dBminmax-min=-127.00dB,max=0.00dB
numid=9,iface=MIXER,name='Line 01 Mute Playback Switch'
  ; type=BOOLEAN,access=rw------,values=1
  : values=off
numid=50,iface=MIXER,name='Mix A Input 01 Playback Volume'
  ; type=INTEGER,access=rw---R--,values=1,min=0,max=184,step=1
  : values=154
  | dBminmax-min=-80.00dB,max=12.00dB
"""
    state = parse_full_mixer_state(sample)
    assert [(s["label"], [c["short_label"] for c in s["controls"]]) for s in state["output_strips"]] == [
        ("Analogue 1", ["Volume (Headphones 1 L)", "Mute"])
    ]
    volume = state["mixer"]["cells"][0]["volume"]
    assert _raw_for_db(volume, -12.0) == 136
    assert _raw_for_db(volume, 0.0) == 160


def test_16i16_locked_mixer_inputs_are_read_only(monkeypatch) -> None:
    from app.audio.focusrite import (
        parse_full_mixer_state,
        parse_writable_controls_for_snapshot,
    )

    text = _fake(monkeypatch).contents()
    sinks = parse_full_mixer_state(text)["routing"]["all_sinks"]
    assert not any(s["writable"] for s in sinks if s["group"] == "mix_in")
    assert all(s["writable"] for s in sinks if s["group"] != "mix_in")
    assert not [c for c in parse_writable_controls_for_snapshot(text) if c["name"].startswith("Mixer ")]
