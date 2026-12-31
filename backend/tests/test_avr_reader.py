"""Unit tests for the strictly read-only AVR calibration reader."""

from __future__ import annotations

from app.audio import eq_overlap
from app.audio.avr_reader import (
    _yamaha_get_xml,
    compute_avr_calibration,
    parse_denon_distance_xml,
    parse_yamaha_distance_xml,
    parse_yamaha_lipsync_xml,
    read_yamaha_eq,
)
from app.config import EQBand, EQPreset, HydraConfig

# Exact live XML captured read-only from the Yamaha RX-A3060 (Pattern_2)
SAMPLE_RX_A3060_DIST = (
    '<YAMAHA_AV rsp="GET" RC="0"><System><Speaker_Preout><Pattern_2><Distance>'
    '<Unit_of_Distance>Feet</Unit_of_Distance>'
    '<Meter><Front_L><Val>425</Val><Exp>2</Exp><Unit>m</Unit></Front_L>'
    '<Front_R><Val>460</Val><Exp>2</Exp><Unit>m</Unit></Front_R>'
    '<Center><Val>385</Val><Exp>2</Exp><Unit>m</Unit></Center>'
    '<Rear_Presence_L><Val>205</Val><Exp>2</Exp><Unit>m</Unit></Rear_Presence_L></Meter>'
    '<Feet><Front_L><Val>140</Val><Exp>1</Exp><Unit>ft</Unit></Front_L>'
    '<Front_R><Val>152</Val><Exp>1</Exp><Unit>ft</Unit></Front_R>'
    '<Center><Val>128</Val><Exp>1</Exp><Unit>ft</Unit></Center>'
    '<Sur_L><Val>138</Val><Exp>1</Exp><Unit>ft</Unit></Sur_L>'
    '<Sur_R><Val>138</Val><Exp>1</Exp><Unit>ft</Unit></Sur_R>'
    '<Sur_Back_L><Val>100</Val><Exp>1</Exp><Unit>ft</Unit></Sur_Back_L>'
    '<Sur_Back_R><Val>100</Val><Exp>1</Exp><Unit>ft</Unit></Sur_Back_R>'
    '<Front_Presence_L><Val>82</Val><Exp>1</Exp><Unit>ft</Unit></Front_Presence_L>'
    '<Front_Presence_R><Val>138</Val><Exp>1</Exp><Unit>ft</Unit></Front_Presence_R>'
    '<Rear_Presence_L><Val>68</Val><Exp>1</Exp><Unit>ft</Unit></Rear_Presence_L>'
    '<Rear_Presence_R><Val>104</Val><Exp>1</Exp><Unit>ft</Unit></Rear_Presence_R>'
    '<Subwoofer_1><Val>100</Val><Exp>1</Exp><Unit>ft</Unit></Subwoofer_1>'
    '<Subwoofer_2><Val>100</Val><Exp>1</Exp><Unit>ft</Unit></Subwoofer_2></Feet>'
    '</Distance></Pattern_2></Speaker_Preout></System></YAMAHA_AV>'
)

SAMPLE_RX_A3060_LIP_CUR = (
    '<YAMAHA_AV rsp="GET" RC="0"><System><Sound_Video><Lipsync><Current><Info>'
    '<Total_Delay_Info><Val>90</Val><Exp>0</Exp><Unit>ms</Unit></Total_Delay_Info>'
    '<Input_Enable>Enable</Input_Enable><Sel>HDMI OUT 1 Auto</Sel>'
    '</Info></Current></Lipsync></Sound_Video></System></YAMAHA_AV>'
)

SAMPLE_RX_A3060_LIP_MODE = (
    '<YAMAHA_AV rsp="GET" RC="0"><System><Sound_Video><Lipsync>'
    '<Mode>Auto</Mode></Lipsync></Sound_Video></System></YAMAHA_AV>'
)


def test_parse_yamaha_distance_and_lipsync() -> None:
    d = parse_yamaha_distance_xml(SAMPLE_RX_A3060_DIST)
    assert d["unit"] == "Feet"
    assert d["distances_ft"]["Front_L"] == 14.0
    assert d["distances_ft"]["Front_R"] == 15.2
    assert d["distances_ft"]["Center"] == 12.8
    assert d["distances_ft"]["Rear_Presence_L"] == 6.8

    lip = parse_yamaha_lipsync_xml(SAMPLE_RX_A3060_LIP_CUR, SAMPLE_RX_A3060_LIP_MODE)
    assert lip["lipsync_ms"] == 90
    assert lip["lipsync_mode"] == "Auto"


def test_yamaha_refuses_non_get() -> None:
    try:
        _yamaha_get_xml("127.0.0.1", '<YAMAHA_AV cmd="PUT"><Main_Zone/></YAMAHA_AV>')
        raise AssertionError("Should have rejected PUT command")
    except ValueError as exc:
        assert "read-only" in str(exc).lower()


def test_compute_avr_calibration_low_mode_and_clipping() -> None:
    d = parse_yamaha_distance_xml(SAMPLE_RX_A3060_DIST)
    lip = parse_yamaha_lipsync_xml(SAMPLE_RX_A3060_LIP_CUR, SAMPLE_RX_A3060_LIP_MODE)
    baseline = {**d, **lip}

    # Simulated YPAO sweep after adding 35 ms (39.4 ft) Hydra low-mode delay on Front L/R
    after = {
        "distances_ft": {
            "Front_L": 14.0 + 39.4,
            "Front_R": 15.2 + 39.4,
        }
    }
    res = compute_avr_calibration(baseline, after=after)
    assert 34.8 <= res["measured_delta_ms"] <= 35.2
    assert res["suggested_lipsync_ms"] == 55
    by_ch = {r["channel"]: r for r in res["rows"]}
    assert by_ch["Front_R"]["suggested_ft"] == 80.0
    assert by_ch["Front_L"]["suggested_ft"] == 78.8
    assert by_ch["Center"]["suggested_ft"] == 38.2
    assert by_ch["Rear_Presence_L"]["suggested_ft"] == 32.2
    assert not by_ch["Rear_Presence_L"]["clipped"]
    assert any("Auto" in w for w in res["warnings"])

    # The subwoofer is only listed when its signal goes through Hydra; then it leaves with the fronts.
    assert "Subwoofer_1" not in by_ch
    res_sub = compute_avr_calibration(baseline, after=after, subwoofer_through_hydra=True)
    row = next(r for r in res_sub["rows"] if r["channel"] == "Subwoofer_1")
    assert row["before_ft"] == 10.0 and row["suggested_ft"] == 79.4
    assert any("Front = Large" in w for w in res_sub["warnings"]) and len(res_sub["rows"]) == len(res["rows"]) + 1

    # Standard/FIR mode (75 ms) should flag Rear_Presence_L as clipped
    res_clip = compute_avr_calibration(baseline, manual_hydra_ms=75.0)
    by_ch_clip = {r["channel"]: r for r in res_clip["rows"]}
    assert by_ch_clip["Rear_Presence_L"]["clipped"] is True


def test_parse_denon_distance_xml() -> None:
    xml = "<rx><FL>14.0 ft</FL><FR>15.2 ft</FR><C>12.8 ft</C><AudioDelay>90 ms</AudioDelay></rx>"
    d = parse_denon_distance_xml(xml)
    assert d["distances_ft"]["Front_L"] == 14.0
    assert d["distances_ft"]["Center"] == 12.8
    assert d["lipsync_ms"] == 90


def test_parse_yamaha_pattern_sel_xml() -> None:
    from app.audio.avr_reader import parse_yamaha_pattern_sel_xml

    xml = '<YAMAHA_AV rsp="GET" RC="0"><System><Speaker_Preout><Pattern_Sel>Pattern 2</Pattern_Sel></Speaker_Preout></System></YAMAHA_AV>'
    assert parse_yamaha_pattern_sel_xml(xml) == "Pattern 2"



def _peq(*bands: tuple[str, int, str], rc: str = "0") -> str:
    inner = "".join(f"<Band_{i}><Freq>{f}</Freq><Gain><Val>{g}</Val><Exp>1</Exp><Unit>dB</Unit></Gain><Q>{q}</Q></Band_{i}>" for i, (f, g, q) in enumerate(bands, 1))
    return f'<YAMAHA_AV rsp="GET" RC="{rc}"><System><Speaker_Preout><Pattern_2><PEQ><Front_Data><X>{inner}</X></Front_Data></PEQ></Pattern_2></Speaker_Preout></System></YAMAHA_AV>'


def _fake_receiver(monkeypatch, eq_type: str = "Front") -> list[str]:
    """Answers the way the RX-A3060 did; returns every request that was sent."""
    sent: list[str] = []

    def reply(value: str) -> str:
        return f'<YAMAHA_AV rsp="GET" RC="0">{value}</YAMAHA_AV>'

    def get(_ip, body, timeout=4.0):
        sent.append(body)
        if "Pattern_Sel" in body:
            return reply("<System><Speaker_Preout><Pattern_Sel>Pattern 2</Pattern_Sel></Speaker_Preout></System>")
        if "<Sel>GetParam</Sel>" in body:
            return reply(f"<System><PEQ><Sel>{eq_type}</Sel></PEQ></System>")
        if "Subwoofer_1></" in body or "<Subwoofer_1>GetParam" in body:
            return _peq(("49.6 Hz", -5, "1.260"), ("250.0 Hz", 40, "0.630"), ("1.00 kHz", 0, "1.000"))
        if "<Subwoofer_2>GetParam" in body:
            return _peq(("49.6 Hz", 0, "1.260"), rc="2")
        if "_Data>" in body:
            return _peq(("62.5 Hz", 0, "1.000"), ("1.00 kHz", 0, "1.000"))
        if "YPAO_Volume" in body:
            return reply("<Main_Zone><Sound_Video><YPAO_Volume>Auto</YPAO_Volume></Sound_Video></Main_Zone>")
        if "<Subwoofer>GetParam" in body:
            return reply("<Config><Subwoofer><Subwoofer_1><Type>Use</Type></Subwoofer_1></Subwoofer></Config>")
        return reply("")

    monkeypatch.setattr("app.audio.avr_reader._yamaha_get_xml", get)
    return sent


def test_yamaha_eq_is_read_from_the_pattern_in_use_and_only_read(monkeypatch) -> None:
    sent = _fake_receiver(monkeypatch)
    out = read_yamaha_eq("1.2.3.4", pattern="Pattern_1")
    assert out["pattern"] == "Pattern_2" and out["eq_type"] == "Front" and out["ypao_volume"] == "Auto" and out["subwoofer_1"] == "Use"
    assert out["channels"]["Front_L"] == [] and "Subwoofer_2" not in out["channels"]
    assert out["channels"]["Subwoofer_1"] == [{"freq": 49.6, "gain": -0.5, "q": 1.26}, {"freq": 250.0, "gain": 4.0, "q": 0.63}]
    assert all(b.startswith('<YAMAHA_AV cmd="GET">') and "PUT" not in b for b in sent)


def test_yamaha_eq_through_has_no_bands(monkeypatch) -> None:
    sent = _fake_receiver(monkeypatch, "Through")
    out = read_yamaha_eq("1.2.3.4")
    assert all(v == [] for v in out["channels"].values()) and not any("_Data>" in b for b in sent)


def test_movie_eq_overlap(monkeypatch) -> None:
    cfg = HydraConfig()
    cfg.eq_presets = [EQPreset(id="p", name="Room", bands=[EQBand(freq=50.0, gain=-6.0, q=2.0)])]
    cfg.outputs[0].eq_enabled, cfg.outputs[0].eq_preset_id = True, "p"
    cfg.profiles.enabled = False
    ypao = {"eq_type": "Manual", "ypao_volume": "Auto", "adaptive_drc": "Off", "channels": {"Front_L": [{"freq": 50.0, "gain": -4.0, "q": 1.26}], "Front_R": [{"freq": 50.0, "gain": 4.0, "q": 1.26}]}}
    out = eq_overlap.build(cfg, ypao)
    found = {o["receiver"]: o for o in out["paths"][0]["overlaps"]}
    assert found["Receiver front left"]["kind"] == "add" and found["Receiver front right"]["kind"] == "oppose"
    assert 25 < found["Receiver front left"]["from_hz"] < 50 < found["Receiver front left"]["to_hz"] < 90
    assert len(out["paths"]) == 1 and len(out["warnings"]) == 2 and any("line input is off" in n for n in out["notes"])


def test_current_settings_uses_the_pattern_in_use_and_reports_lipsync(monkeypatch) -> None:
    from app.audio import avr_reader

    def fake(ip, body, timeout=4.0):
        assert 'cmd="GET"' in body
        if "Pattern_Sel" in body:
            return '<YAMAHA_AV RC="0"><System><Speaker_Preout><Pattern_Sel>Pattern 2</Pattern_Sel></Speaker_Preout></System></YAMAHA_AV>'
        if "<Distance>" in body:
            return SAMPLE_RX_A3060_DIST
        if "<Current>" in body:
            return SAMPLE_RX_A3060_LIP_CUR
        if "<Mode>" in body:
            return SAMPLE_RX_A3060_LIP_MODE
        raise OSError("not offered")

    monkeypatch.setattr(avr_reader, "_yamaha_get_xml", fake)
    res = avr_reader.read_current_settings("yamaha", "192.0.2.1", pattern="Pattern_1")
    assert (res["pattern"], res["lipsync_mode"], res["lipsync_ms"], res["lipsync_enabled"]) == ("Pattern_2", "Auto", 90, "Enable")
    assert res["distances_ft"]["Center"] == 12.8
    assert res["ypao"] is None and res["ypao_error"]  # the EQ could not be read; the rest is still shown


def test_current_endpoint_keeps_baseline_and_last_read(monkeypatch, tmp_path) -> None:
    import asyncio
    from types import SimpleNamespace

    from app.api import v2
    from app.audio import avr_reader

    cfg = HydraConfig()
    cfg.avr.baseline, cfg.avr.last_read = {"a": 1}, {"b": 2}
    saved = []
    store = SimpleNamespace(get=lambda: cfg, save=saved.append)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(config_store=store)))
    monkeypatch.setattr(avr_reader, "read_current_settings", lambda *a: {"lipsync_ms": 90, "lipsync_mode": "Auto"})
    out = asyncio.run(v2.current_avr_endpoint(v2.AvrReadRequest(ip="192.0.2.1"), request))
    assert out["current"]["lipsync_ms"] == 90 and saved
    assert (cfg.avr.baseline, cfg.avr.last_read, cfg.avr.ip) == ({"a": 1}, {"b": 2}, "192.0.2.1")


def test_search_lists_the_avr_helper_panel() -> None:
    from app.settings_index import settings_index

    panels = {p["label"]: p["keywords"] for p in settings_index(HydraConfig())["panels"]}
    assert {"avr", "yamaha", "lipsync"} <= set(f"{panels['AVR calibration helper']} avr".split())
