"""Read-only AVR calibration reader (Yamaha RX-A/RX-V, Denon/Marantz).

This module is strictly READ-ONLY. It never sends any command that writes,
changes, or resets settings on the receiver. It gathers speaker distances and
lip-sync delay so Hydra Sound can calculate Before/After recommendations for
the user to enter manually in their AVR setup menu.
"""

from __future__ import annotations

import logging
import ssl
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

logger = logging.getLogger(__name__)

FEET_PER_MS = 1.12533  # speed of sound ~343 m/s = 1125.33 ft/s
METERS_PER_MS = 0.343
YAMAHA_MIN_FT = 1.0
YAMAHA_MAX_FT = 80.0
YAMAHA_STEP_FT = 0.2

_FRONT_CHANNELS = ("Front_L", "Front_R")
_SKIP_DEFAULT = {"Sur_Back_L", "Sur_Back_R", "Subwoofer_1", "Subwoofer_2"}


def _round_step(val: float, step: float = YAMAHA_STEP_FT) -> float:
    return round(round(val / step) * step, 1)


def _val_exp_to_float(elem: ET.Element | None) -> float | None:
    if elem is None:
        return None
    v_el = elem.find("Val")
    e_el = elem.find("Exp")
    if v_el is None or v_el.text is None:
        return None
    try:
        raw = float(v_el.text.strip())
        exp = int(e_el.text.strip()) if (e_el is not None and e_el.text) else 0
        return raw / (10 ** exp)
    except ValueError:
        return None


def parse_yamaha_distance_xml(xml_text: str) -> dict[str, Any]:
    """Parse Yamaha `Distance` GetParam XML response into normalized dicts."""
    root = ET.fromstring(xml_text)
    if root.attrib.get("RC") not in (None, "0"):
        raise ValueError(f"Yamaha returned RC={root.attrib.get('RC')}")
    dist_el = root.find(".//Distance")
    if dist_el is None:
        raise ValueError("No <Distance> element found in Yamaha XML response.")
    unit_el = dist_el.find("Unit_of_Distance")
    unit = (unit_el.text or "Feet").strip() if unit_el is not None else "Feet"

    feet: dict[str, float] = {}
    meters: dict[str, float] = {}
    feet_el = dist_el.find("Feet")
    if feet_el is not None:
        for ch in feet_el:
            v = _val_exp_to_float(ch)
            if v is not None:
                feet[ch.tag] = round(v, 2)
    meter_el = dist_el.find("Meter")
    if meter_el is not None:
        for ch in meter_el:
            v = _val_exp_to_float(ch)
            if v is not None:
                meters[ch.tag] = round(v, 3)

    if not feet and meters:
        feet = {k: round(v * 3.28084, 1) for k, v in meters.items()}
    if not meters and feet:
        meters = {k: round(v / 3.28084, 3) for k, v in feet.items()}

    return {"unit": unit, "distances_ft": feet, "distances_m": meters}


def parse_yamaha_lipsync_xml(current_xml: str, mode_xml: str = "") -> dict[str, Any]:
    """Parse Yamaha `Lipsync/Current` and optional `Lipsync/Mode` XML responses."""
    delay_ms: int | None = None
    enabled = ""
    sel = ""
    mode = ""

    root = ET.fromstring(current_xml)
    if root.attrib.get("RC") in (None, "0"):
        val = _val_exp_to_float(root.find(".//Total_Delay_Info"))
        if val is None:
            val = _val_exp_to_float(root.find(".//Total_Delay"))
        if val is not None:
            delay_ms = round(val)
        sel_el = root.find(".//Sel")
        if sel_el is not None and sel_el.text:
            sel = sel_el.text.strip()
        enabled = (root.findtext(".//Input_Enable") or "").strip()

    if mode_xml:
        try:
            mroot = ET.fromstring(mode_xml)
            m_el = mroot.find(".//Mode")
            if m_el is not None and m_el.text:
                mode = m_el.text.strip()
        except ET.ParseError:
            pass

    return {"lipsync_ms": delay_ms, "lipsync_mode": mode, "lipsync_source": sel, "lipsync_enabled": enabled}


def _yamaha_get_xml(ip: str, body: str, timeout: float = 4.0) -> str:
    """Strictly read-only Yamaha GET query (asserts cmd=\"GET\")."""
    if 'cmd="GET"' not in body:
        raise ValueError("Refused non-GET Yamaha XML request (read-only safety guard).")
    url = f"http://{ip.strip()}/YamahaRemoteControl/ctrl"
    req = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        headers={"Content-Type": "text/xml; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _friendly_avr_error(brand_label: str, ip: str, exc: Exception) -> str:
    """Return a clear, user-facing message when an AVR cannot be reached or parsed."""
    msg = str(exc)
    low = msg.lower()
    fallback = (
        " Newer or different models/firmware may use a changed web API. "
        "You can still enter speaker distances manually using the REW calibration workflow."
    )
    if "timed out" in low or "timeout" in low:
        return (
            f"Timed out trying to reach {brand_label} AVR at {ip}. "
            "Check that the IP address is correct, the AVR is powered on (Network Standby enabled), "
            "and it is on the same LAN/VLAN as Hydra Sound." + fallback
        )
    if "connection refused" in low or "actively refused" in low:
        return (
            f"Connection refused by {brand_label} AVR at {ip}. "
            "The receiver's web/control interface may be disabled or listening on a different port." + fallback
        )
    if "404" in low or "not found" in low:
        return (
            f"The {brand_label} AVR at {ip} responded, but the expected setup endpoint was not found (HTTP 404)."
            + fallback
        )
    if "401" in low or "403" in low or "unauthorized" in low or "forbidden" in low:
        return (
            f"Access denied by {brand_label} AVR at {ip} ({msg}). "
            "Check receiver network control permissions." + fallback
        )
    if "not well-formed" in low or "syntax error" in low or "no <distance>" in low or "rc=" in low:
        return (
            f"Connected to {brand_label} AVR at {ip}, but its response format was not recognized ({msg})."
            + fallback
        )
    return f"Could not read {brand_label} AVR at {ip}: {msg}." + fallback


def parse_yamaha_pattern_sel_xml(xml_text: str) -> str:
    """Parse Yamaha `Speaker_Preout/Pattern_Sel` GetParam XML (e.g. 'Pattern 2')."""
    root = ET.fromstring(xml_text)
    if root.attrib.get("RC") not in (None, "0"):
        return ""
    el = root.find(".//Pattern_Sel")
    return el.text.strip() if (el is not None and el.text) else ""


def read_yamaha_avr(ip: str, pattern: str = "Pattern_2", timeout: float = 4.0) -> dict[str, Any]:
    """Read speaker distances, active pattern, and lip-sync delay from a Yamaha AVR (read-only)."""
    # First check which pattern is currently active on the receiver
    active_pattern = ""
    try:
        pat_body = '<YAMAHA_AV cmd="GET"><System><Speaker_Preout><Pattern_Sel>GetParam</Pattern_Sel></Speaker_Preout></System></YAMAHA_AV>'
        pat_xml = _yamaha_get_xml(ip, pat_body, timeout=timeout)
        active_pattern = parse_yamaha_pattern_sel_xml(pat_xml)
    except Exception as exc:
        logger.debug("Yamaha Pattern_Sel read skipped: %s", exc)

    pat = pattern if pattern in ("Pattern_1", "Pattern_2") else "Pattern_2"
    dist_body = (
        f'<YAMAHA_AV cmd="GET"><System><Speaker_Preout><{pat}>'
        '<Distance>GetParam</Distance>'
        f'</{pat}></Speaker_Preout></System></YAMAHA_AV>'
    )
    lip_cur_body = '<YAMAHA_AV cmd="GET"><System><Sound_Video><Lipsync><Current>GetParam</Current></Lipsync></Sound_Video></System></YAMAHA_AV>'
    lip_mode_body = '<YAMAHA_AV cmd="GET"><System><Sound_Video><Lipsync><Mode>GetParam</Mode></Lipsync></Sound_Video></System></YAMAHA_AV>'

    try:
        dist_xml = _yamaha_get_xml(ip, dist_body, timeout=timeout)
        dist = parse_yamaha_distance_xml(dist_xml)
    except Exception as exc:
        raise RuntimeError(_friendly_avr_error("Yamaha", ip.strip(), exc)) from exc

    lip = {"lipsync_ms": None, "lipsync_mode": "", "lipsync_source": ""}
    try:
        cur_xml = _yamaha_get_xml(ip, lip_cur_body, timeout=timeout)
        mode_xml = _yamaha_get_xml(ip, lip_mode_body, timeout=timeout)
        lip = parse_yamaha_lipsync_xml(cur_xml, mode_xml)
    except Exception as exc:
        logger.debug("Yamaha lipsync read skipped: %s", exc)

    return {
        "ok": True,
        "read_only": True,
        "brand": "yamaha",
        "ip": ip.strip(),
        "pattern": pat,
        "active_pattern": active_pattern,
        "captured_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        **dist,
        **lip,
    }


def read_yamaha_lipsync(ip: str, timeout: float = 4.0) -> dict[str, Any]:
    """Only the lip-sync delay in effect (read-only). A value that cannot be read is an error, never 0."""
    ask = '<YAMAHA_AV cmd="GET"><System><Sound_Video><Lipsync><{0}>GetParam</{0}></Lipsync></Sound_Video></System></YAMAHA_AV>'
    try:
        found = parse_yamaha_lipsync_xml(_yamaha_get_xml(ip, ask.format("Current"), timeout=timeout))
        if found["lipsync_ms"] is None:
            raise ValueError("no <Total_Delay> in the response")
    except Exception as exc:
        raise RuntimeError(_friendly_avr_error("Yamaha", ip.strip(), exc)) from exc
    try:
        found["lipsync_mode"] = parse_yamaha_lipsync_xml("<none/>", _yamaha_get_xml(ip, ask.format("Mode"), timeout=timeout))["lipsync_mode"]
    except Exception as exc:
        logger.debug("Yamaha lipsync mode read skipped: %s", exc)
    return found


# The receiver channels whose signal can go on into Hydra: the front and subwoofer pre-outs.
EQ_CHANNELS = ("Front_L", "Front_R", "Subwoofer_1", "Subwoofer_2")


def _freq_hz(text: str) -> float | None:
    """'62.5 Hz' or '1.00 kHz' as Hz."""
    number = _extract_number(text)
    return None if number is None else number * (1000.0 if "khz" in text.lower() else 1.0)


def parse_yamaha_peq_xml(xml_text: str) -> list[dict[str, float]]:
    """The bands of one channel's parametric EQ, those at 0 dB left out."""
    root = ET.fromstring(xml_text)
    if root.attrib.get("RC") not in (None, "0"):
        raise ValueError(f"Yamaha returned RC={root.attrib.get('RC')}")
    bands, found = [], False
    for el in root.iter():
        if not el.tag.startswith("Band_"):
            continue
        found = True
        freq = _freq_hz((el.findtext("Freq") or "").strip())
        gain = _val_exp_to_float(el.find("Gain"))
        q = _extract_number(el.findtext("Q") or "")
        if freq and q and gain:
            bands.append({"freq": round(freq, 1), "gain": round(gain, 1), "q": q})
    if not found:
        raise ValueError("No EQ bands found in Yamaha XML response.")
    return bands


def read_yamaha_eq(ip: str, pattern: str = "Pattern_2", timeout: float = 4.0) -> dict[str, Any]:
    """The EQ of the speaker pattern that is in use, for the channels that feed Hydra (read-only).
    ``pattern``: used only when the receiver does not say which one is in use."""

    def get(path: str) -> ET.Element:
        tags = path.split("/")
        inner = "GetParam"
        for tag in reversed(tags):
            inner = f"<{tag}>{inner}</{tag}>"
        root = ET.fromstring(_yamaha_get_xml(ip, f'<YAMAHA_AV cmd="GET">{inner}</YAMAHA_AV>', timeout=timeout))
        if root.attrib.get("RC") not in (None, "0"):
            raise ValueError(f"Yamaha returned RC={root.attrib.get('RC')} for {path}")
        return root

    def text(path: str, find: str) -> str:
        """A setting that only adds to the picture: "" where the model does not have it."""
        try:
            return (get(path).findtext(f".//{find}") or "").strip()
        except Exception as exc:
            logger.debug("Yamaha %s read skipped: %s", path, exc)
            return ""

    try:
        active = text("System/Speaker_Preout/Pattern_Sel", "Pattern_Sel")
        pat = active.replace(" ", "_") if active.replace(" ", "_") in ("Pattern_1", "Pattern_2") else pattern
        base = f"System/Speaker_Preout/{pat}"
        sel = (get(f"{base}/PEQ/Sel").findtext(".//Sel") or "").strip()
        if sel not in ("Manual", "Flat", "Front", "Natural", "Through"):
            raise ValueError(f"Unknown EQ type {sel!r}")
        channels: dict[str, list[dict[str, float]]] = {}
        for channel in EQ_CHANNELS:
            if sel == "Through":
                channels[channel] = []
                continue
            try:
                xml = ET.tostring(get(f"{base}/PEQ/{sel}_Data/{channel}"), encoding="unicode")
                channels[channel] = parse_yamaha_peq_xml(xml)
            except ValueError:
                if channel.startswith("Front"):
                    raise  # without the fronts the summary would be wrong
    except Exception as exc:
        raise RuntimeError(_friendly_avr_error("Yamaha", ip.strip(), exc)) from exc

    return {
        "ok": True,
        "read_only": True,
        "ip": ip.strip(),
        "pattern": pat,
        "active_pattern": active,
        "eq_type": sel,
        "channels": channels,
        "front_size": text(f"{base}/Config/Front", "Type"),
        "subwoofer_1": text(f"{base}/Config/Subwoofer", "Subwoofer_1/Type"),
        "subwoofer_2": text(f"{base}/Config/Subwoofer", "Subwoofer_2/Type"),
        "ypao_volume": text("Main_Zone/Sound_Video/YPAO_Volume", "YPAO_Volume"),
        "extra_bass": text("Main_Zone/Sound_Video/Extra_Bass", "Extra_Bass"),
        "adaptive_drc": text("Main_Zone/Sound_Video/Adaptive_DRC", "Adaptive_DRC"),
        "captured_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


# Settings shown by "read current settings"; taken from the same read as the EQ comparison.
_CURRENT_SETTINGS = ("eq_type", "ypao_volume", "adaptive_drc", "extra_bass", "front_size", "subwoofer_1", "subwoofer_2")


def read_current_settings(brand: str, ip: str, pattern: str = "Pattern_2", timeout: float = 4.0) -> dict[str, Any]:
    """What the receiver is set to now, for viewing only (read-only; the caller saves none of it).

    A Yamaha is read from the speaker pattern in use, which may differ from ``pattern``.
    ``ypao`` is None where it cannot be read (Denon/Marantz, or a model without it)."""
    res = read_avr(brand, ip, pattern=pattern, timeout=timeout)
    res["ypao"], res["ypao_error"] = None, ""
    if res["brand"] != "yamaha":
        return res
    active = res.get("active_pattern", "").replace(" ", "_")
    if active in ("Pattern_1", "Pattern_2") and active != res["pattern"]:
        res = {**res, **read_avr(brand, ip, pattern=active, timeout=timeout), "ypao": None, "ypao_error": ""}
    try:
        eq = read_yamaha_eq(ip, res["pattern"], timeout=timeout)
        res["ypao"] = {k: eq.get(k, "") for k in _CURRENT_SETTINGS}
    except (RuntimeError, ValueError) as exc:
        res["ypao_error"] = str(exc)
    return res


def parse_denon_distance_xml(xml_text: str) -> dict[str, Any]:
    """Best-effort parser for Denon/Marantz get_config XML speaker distances & audio delay."""
    root = ET.fromstring(xml_text)
    distances_ft: dict[str, float] = {}
    distances_m: dict[str, float] = {}
    lipsync_ms: int | None = None

    for el in root.iter():
        tag = el.tag.strip()
        txt = (el.text or "").strip()
        if not txt:
            continue
        low = tag.lower()
        if "delay" in low or "lipsync" in low:
            m_num = _extract_number(txt)
            if m_num is not None and 0 <= m_num <= 500:
                lipsync_ms = round(m_num)
        elif any(k in low for k in ("dist", "distance")) or low in ("fl", "fr", "c", "sl", "sr", "sbl", "sbr", "fhl", "fhr", "rhl", "rhr"):
            val = _extract_number(txt)
            if val is None or val <= 0 or val > 100:
                continue
            ch = _normalize_denon_channel(tag)
            if "m" in txt.lower() and "ft" not in txt.lower():
                distances_m[ch] = round(val, 2)
                distances_ft[ch] = round(val * 3.28084, 1)
            else:
                distances_ft[ch] = round(val, 1)
                distances_m[ch] = round(val / 3.28084, 2)

    return {
        "unit": "Feet",
        "distances_ft": distances_ft,
        "distances_m": distances_m,
        "lipsync_ms": lipsync_ms,
        "lipsync_mode": "",
        "lipsync_source": "",
    }


def _extract_number(s: str) -> float | None:
    import re

    m = re.search(r"-?\d+(?:\.\d+)?", s)
    return float(m.group(0)) if m else None


def _normalize_denon_channel(tag: str) -> str:
    m = {
        "fl": "Front_L", "fr": "Front_R", "c": "Center",
        "sl": "Sur_L", "sr": "Sur_R", "sbl": "Sur_Back_L", "sbr": "Sur_Back_R",
        "fhl": "Front_Presence_L", "fhr": "Front_Presence_R",
        "rhl": "Rear_Presence_L", "rhr": "Rear_Presence_R",
    }
    return m.get(tag.lower(), tag)


def read_denon_marantz_avr(ip: str, timeout: float = 4.0) -> dict[str, Any]:
    """Read speaker distance & lip-sync info from Denon/Marantz web API (strictly GET)."""
    clean_ip = ip.strip()
    ts = int(time.time() * 1000)
    urls = [
        f"https://{clean_ip}:10443/ajax/globals/get_config?type=7&_={ts}",
        f"https://{clean_ip}:10443/ajax/audio/get_config?type=4&_={ts}",
        f"http://{clean_ip}/goform/formMainZone_MainZoneXml.xml?_={ts}",
    ]
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    merged_ft: dict[str, float] = {}
    merged_m: dict[str, float] = {}
    lipsync_ms: int | None = None
    last_err = ""

    for url in urls:
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout, context=ctx if url.startswith("https") else None) as resp:
                xml_text = resp.read().decode("utf-8", errors="replace")
            parsed = parse_denon_distance_xml(xml_text)
            merged_ft.update(parsed["distances_ft"])
            merged_m.update(parsed["distances_m"])
            if parsed["lipsync_ms"] is not None:
                lipsync_ms = parsed["lipsync_ms"]
        except Exception as exc:
            last_err = str(exc)

    if not merged_ft and lipsync_ms is None:
        raise RuntimeError(
            _friendly_avr_error(
                "Denon/Marantz",
                clean_ip,
                RuntimeError(last_err or "no speaker distance or delay nodes found in response"),
            )
        )

    return {
        "ok": True,
        "read_only": True,
        "brand": "denon_marantz",
        "ip": clean_ip,
        "pattern": "",
        "captured_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "unit": "Feet",
        "distances_ft": merged_ft,
        "distances_m": merged_m,
        "lipsync_ms": lipsync_ms,
        "lipsync_mode": "",
        "lipsync_source": "",
    }


def read_avr(brand: str, ip: str, pattern: str = "Pattern_2", timeout: float = 4.0) -> dict[str, Any]:
    """Dispatch strictly read-only AVR query by brand."""
    b = (brand or "yamaha").strip().lower()
    if not (ip or "").strip():
        raise ValueError("AVR IP address is required.")
    if b == "yamaha":
        return read_yamaha_avr(ip, pattern=pattern, timeout=timeout)
    if b in ("denon", "marantz", "denon_marantz"):
        return read_denon_marantz_avr(ip, timeout=timeout)
    raise ValueError(f"Unsupported AVR brand: {brand!r}")


def compute_avr_calibration(
    baseline: dict[str, Any],
    after: dict[str, Any] | None = None,
    manual_hydra_ms: float | None = None,
    exclude_channels: set[str] | None = None,
    subwoofer_through_hydra: bool = False,
) -> dict[str, Any]:
    """Compute Before/After speaker distances, estimated Hydra delay, and suggested Lip Sync.

    ``subwoofer_through_hydra``: the AVR's subwoofer output goes through Hydra like the fronts, and Hydra
    itself lines the subwoofers up with them. So the AVR must send it at the same time as the fronts.
    """
    base_ft: dict[str, float] = baseline.get("distances_ft") or {}
    if not base_ft:
        raise ValueError("Baseline has no speaker distances.")

    skip = exclude_channels if exclude_channels is not None else set(_SKIP_DEFAULT)
    warnings: list[str] = []

    measured_delta_ms: float | None = None
    delta_l_ft: float | None = None
    delta_r_ft: float | None = None

    if after and (after.get("distances_ft") or {}):
        aft_ft = after["distances_ft"]
        diffs: list[float] = []
        if "Front_L" in base_ft and "Front_L" in aft_ft:
            delta_l_ft = round(aft_ft["Front_L"] - base_ft["Front_L"], 2)
            diffs.append(delta_l_ft)
        if "Front_R" in base_ft and "Front_R" in aft_ft:
            delta_r_ft = round(aft_ft["Front_R"] - base_ft["Front_R"], 2)
            diffs.append(delta_r_ft)
        if diffs:
            avg_ft = sum(diffs) / len(diffs)
            measured_delta_ms = round(max(0.0, avg_ft / FEET_PER_MS), 2)

    hydra_ms = manual_hydra_ms if manual_hydra_ms is not None else (measured_delta_ms or 0.0)
    hydra_ms = max(0.0, float(hydra_ms))
    source = "entered" if manual_hydra_ms is not None else "avr_sweep" if measured_delta_ms is not None else "none"
    if source == "none":
        warnings.append("Hydra's delay is not known yet, so this table counts it as 0 ms. Enter it by hand, or run the AVR's own sweep and press \u201c3. Read after sweep & compare\u201d.")
    hydra_ft = hydra_ms * FEET_PER_MS

    # Farthest active front speaker becomes the 80.0 ft anchor (earliest firing on Yamaha/most AVRs)
    front_vals = [base_ft[c] for c in _FRONT_CHANNELS if c in base_ft]
    anchor_ft = max(front_vals) if front_vals else max(base_ft.values())
    shift_to_max = YAMAHA_MAX_FT - anchor_ft

    rows: list[dict[str, Any]] = []
    for ch, cur_ft in base_ft.items():
        if ch in skip:
            continue
        is_front = ch in _FRONT_CHANNELS
        if is_front:
            raw_new = cur_ft + shift_to_max
        else:
            raw_new = cur_ft + shift_to_max - hydra_ft
        suggested_ft = _round_step(raw_new, YAMAHA_STEP_FT)
        clipped = suggested_ft < YAMAHA_MIN_FT or suggested_ft > YAMAHA_MAX_FT
        if suggested_ft < YAMAHA_MIN_FT:
            suggested_ft = YAMAHA_MIN_FT
            warnings.append(
                f"{ch} clipped at the {YAMAHA_MIN_FT} ft floor (raw {raw_new:.1f} ft). Switch Hydra to Low/Lowest latency mode or disable FIR for video."
            )
        elif suggested_ft > YAMAHA_MAX_FT:
            suggested_ft = YAMAHA_MAX_FT
            warnings.append(f"{ch} hit the {YAMAHA_MAX_FT} ft ceiling.")
        margin_ft = round(suggested_ft - YAMAHA_MIN_FT, 1)
        rows.append(
            {
                "channel": ch,
                "is_front": is_front,
                "before_ft": round(cur_ft, 1),
                "after_raw_ft": round(after["distances_ft"][ch], 1) if (after and ch in (after.get("distances_ft") or {})) else None,
                "room_delta_vs_front_ft": round(cur_ft - anchor_ft, 1),
                "suggested_ft": suggested_ft,
                "margin_ft": margin_ft,
                "clipped": clipped,
            }
        )

    if subwoofer_through_hydra and front_vals and "Subwoofer_1" in base_ft:
        fronts = [r["suggested_ft"] for r in rows if r["is_front"]]
        suggested_ft = _round_step(sum(fronts) / len(fronts), YAMAHA_STEP_FT)
        cur_ft, after_ft = base_ft["Subwoofer_1"], (after or {}).get("distances_ft") or {}
        rows = [r for r in rows if r["channel"] != "Subwoofer_1"]
        rows.append(
            {
                "channel": "Subwoofer_1",
                "is_front": False,
                "before_ft": round(cur_ft, 1),
                "after_raw_ft": round(after_ft["Subwoofer_1"], 1) if "Subwoofer_1" in after_ft else None,
                "room_delta_vs_front_ft": round(cur_ft - anchor_ft, 1),
                "suggested_ft": suggested_ft,
                "margin_ft": round(suggested_ft - YAMAHA_MIN_FT, 1),
                "clipped": False,
            }
        )
        warnings.append(
            "The subwoofer output goes through Hydra too, so its distance is set like the fronts, whatever the sweep measured. Hydra sets the exact timing of the subs (Subwoofer Tuning)."
        )
        warnings.append(
            "The AVR's own sweep can change speaker sizes. Afterwards check: Front = Large, Subwoofer = Use, Extra Bass = off."
        )

    base_lip = baseline.get("lipsync_ms")
    base_mode = str(baseline.get("lipsync_mode") or "")
    suggested_lip = max(0, round(base_lip - hydra_ms)) if base_lip is not None else None
    if base_mode.lower() == "auto":
        warnings.append(
            "AVR Lip Sync Mode is currently 'Auto'. Switch it to 'Manual' before entering the suggested Lip Sync delay so the AVR doesn't add the full auto delay on top of Hydra Sound."
        )

    pat_used = str(baseline.get("pattern") or "").replace("_", " ")
    active_pat = str(baseline.get("active_pattern") or "")
    if active_pat and pat_used and active_pat.lower() != pat_used.lower():
        warnings.append(
            f"Note: your AVR reports '{active_pat}' is currently active, but these baseline values were read from '{pat_used}'."
        )

    return {
        "read_only": True,
        "pattern": pat_used,
        "active_pattern": active_pat,
        "hydra_delay_ms": round(hydra_ms, 2),
        "hydra_delay_ft": round(hydra_ft, 1),
        "hydra_delay_source": source,
        "measured_delta_ms": measured_delta_ms,
        "delta_front_l_ft": delta_l_ft,
        "delta_front_r_ft": delta_r_ft,
        "baseline_lipsync_ms": base_lip,
        "baseline_lipsync_mode": base_mode,
        "suggested_lipsync_ms": suggested_lip,
        "rows": rows,
        "warnings": warnings,
    }
