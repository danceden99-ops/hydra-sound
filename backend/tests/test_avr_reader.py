"""Unit tests for the strictly read-only AVR calibration reader."""

from __future__ import annotations

from app.audio.avr_reader import (
    _yamaha_get_xml,
    compute_avr_calibration,
    parse_denon_distance_xml,
    parse_yamaha_distance_xml,
    parse_yamaha_lipsync_xml,
)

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

