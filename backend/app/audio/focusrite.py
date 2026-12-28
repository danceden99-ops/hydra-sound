"""Focusrite Scarlett (2nd/3rd/4th Gen) & FCP (4th Gen 16i16/18i16/18i20) integration."""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

FOCUSRITE_USB_VID = "1235"

# Large 4th Gen Scarlett models that use Geoffrey Bennett's FCP user-space server
# alongside the Linux kernel driver for mixer/routing control.
_FCP_MODELS = ("16i16", "18i16", "18i20")

_CONTROL_NAME_RE = re.compile(r"^[A-Za-z0-9 _\-+()./]+$")
_VALUE_RE = re.compile(r"^[A-Za-z0-9 _\-+%./]+$")


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""


def _get_usb_vid_pid(card: int) -> tuple[str, str, str]:
    """Return (idVendor, idProduct, product_name) for an ALSA card if USB."""
    sys_card = Path(f"/sys/class/sound/card{card}/device")
    if not sys_card.exists():
        return "", "", ""
    try:
        resolved = sys_card.resolve()
        for parent in [resolved, *resolved.parents]:
            vid_file = parent / "idVendor"
            if vid_file.is_file():
                vid = _read_text(vid_file).lower()
                pid = _read_text(parent / "idProduct").lower()
                prod = _read_text(parent / "product")
                return vid, pid, prod
            if parent.name == "usb" or parent == Path("/sys"):
                break
    except Exception:
        pass
    return "", "", ""


def _format_bcd_device(raw: str) -> str:
    """Format sysfs bcdDevice (e.g. '0963') as '9.63'."""
    s = (raw or "").strip()
    if len(s) == 4 and all(c in "0123456789abcdefABCDEF" for c in s):
        major = s[:2].lstrip("0") or "0"
        return f"{major}.{s[2:]}"
    return s


def _get_usb_meta(card: int) -> dict[str, str]:
    """Return USB serial number and bcdDevice hardware/protocol revision for an ALSA card."""
    sys_card = Path(f"/sys/class/sound/card{card}/device")
    if not sys_card.exists():
        return {"serial": "", "bcd_device": ""}
    try:
        resolved = sys_card.resolve()
        for parent in [resolved, *resolved.parents]:
            if (parent / "idVendor").is_file():
                serial = _read_text(parent / "serial")
                bcd = _format_bcd_device(_read_text(parent / "bcdDevice"))
                return {"serial": serial, "bcd_device": bcd}
            if parent.name == "usb" or parent == Path("/sys"):
                break
    except Exception:
        pass
    return {"serial": "", "bcd_device": ""}


def infer_scarlett_generation(product_name: str, scontrols_text: str = "") -> str:
    """Best-effort generation string from USB product name / control names."""
    low = (product_name or "").lower()
    if "4th gen" in low or "gen 4" in low or "16i16" in low or "18i16" in low:
        return "4th Gen"
    if "3rd gen" in low or "gen 3" in low:
        return "3rd Gen"
    if "2nd gen" in low or "gen 2" in low or "6i6" in low:
        return "2nd Gen"
    if "1st gen" in low or "gen 1" in low:
        return "1st Gen"
    if "air" in (scontrols_text or "").lower():
        return "3rd/4th Gen"
    return "Unknown Gen"


def is_fcp_model(product_name: str, generation: str) -> bool:
    """Return True if device is a large 4th Gen Scarlett requiring FCP support."""
    low = (product_name or "").lower()
    return ("4th" in generation.lower() or "16i16" in low or "18i16" in low) and any(
        m in low for m in _FCP_MODELS
    )


def parse_amixer_controls_output(text: str) -> dict[str, Any]:
    """Parse `amixer -c <card> contents` or `scontrols` summary for Scarlett controls."""
    clock_source = ""
    clock_control = ""
    clock_choices: list[str] = []
    sync_status = ""
    msd_mode = False
    feature_controls: list[dict[str, Any]] = []

    current_name = ""
    current_type = ""
    current_items: list[str] = []
    current_val = ""

    def _flush() -> None:
        nonlocal clock_source, clock_control, clock_choices, sync_status, msd_mode
        if not current_name:
            return
        low = current_name.lower()
        if "clock source" in low or "sync source" in low:
            clock_control = current_name
            if current_items:
                clock_choices = list(current_items)
            if current_val:
                clock_source = current_val
        elif "sync status" in low:
            sync_status = current_val
        elif "msd mode" in low:
            msd_mode = current_val.lower() in ("on", "true", "1")
        elif any(
            k in low
            for k in ("phantom", "48v", "air", "pad", "line/inst", "level", "gain mode")
        ):
            feature_controls.append(
                {
                    "name": current_name,
                    "type": current_type,
                    "value": current_val,
                    "choices": list(current_items),
                }
            )

    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if line.startswith("numid="):
            _flush()
            m_name = re.search(r"name='([^']+)'", line)
            current_name = m_name.group(1) if m_name else ""
            current_type = ""
            current_items = []
            current_val = ""
        elif line.startswith("; type="):
            m_type = re.search(r"type=([A-Z]+)", line)
            current_type = m_type.group(1) if m_type else ""
        elif line.startswith("; Item #"):
            m_item = re.search(r"Item #\d+\s+'([^']+)'", line)
            if m_item:
                current_items.append(m_item.group(1))
        elif line.startswith(": values="):
            raw_val = line.split("=", 1)[1].strip()
            if current_type == "ENUMERATED" and raw_val.isdigit():
                idx = int(raw_val)
                current_val = current_items[idx] if 0 <= idx < len(current_items) else raw_val
            else:
                current_val = raw_val
    _flush()

    return {
        "clock_source": clock_source,
        "clock_control": clock_control,
        "clock_choices": clock_choices,
        "sync_status": sync_status,
        "msd_mode": msd_mode,
        "controls": feature_controls,
    }


def _list_alsa_cards() -> list[tuple[int, str]]:
    cards_file = Path("/proc/asound/cards")
    if not cards_file.exists():
        return []
    cards: list[tuple[int, str]] = []
    for line in _read_text(cards_file).splitlines():
        m = re.match(r"^\s*(\d+)\s+\[([^\]]+)\]:", line)
        if m:
            cards.append((int(m.group(1)), m.group(2).strip()))
    return cards


def get_scarlett2_version() -> str | None:
    """Return installed `scarlett2` CLI version if present."""
    bin_path = shutil.which("scarlett2")
    if not bin_path:
        fallback = Path("/usr/local/bin/scarlett2")
        bin_path = str(fallback) if fallback.is_file() else None
    if not bin_path:
        return None
    ver_file = Path("/usr/local/bin/scarlett2.version")
    if ver_file.is_file():
        val = _read_text(ver_file)
        if val:
            return val
    try:
        res = subprocess.run(
            [bin_path, "--version"], capture_output=True, text=True, timeout=3, check=False
        )
        out = (res.stdout or res.stderr).strip()
        return out.splitlines()[0].strip() if out else "installed"
    except Exception:
        return "installed"


def get_fcp_version() -> str | None:
    """Return installed `fcp-server` version if present."""
    bin_path = shutil.which("fcp-server")
    if not bin_path:
        fallback = Path("/usr/local/bin/fcp-server")
        bin_path = str(fallback) if fallback.is_file() else None
    if not bin_path:
        return None
    ver_file = Path("/usr/local/bin/fcp-server.version")
    if ver_file.is_file():
        val = _read_text(ver_file)
        if val:
            return val
    try:
        res = subprocess.run(
            [bin_path, "--version"], capture_output=True, text=True, timeout=3, check=False
        )
        out = (res.stdout or res.stderr).strip()
        return out.splitlines()[0].strip() if out else "installed"
    except Exception:
        return "installed"


def is_fcp_service_installed() -> bool:
    """Return True if the `fcp-server@.service` systemd template unit is installed."""
    for base in (
        "/usr/local/lib/systemd/system",
        "/etc/systemd/system",
        "/lib/systemd/system",
        "/usr/lib/systemd/system",
    ):
        if (Path(base) / "fcp-server@.service").is_file():
            return True
    return False


def build_device_profile(model: str, generation: str) -> dict[str, Any]:
    """Return model-specific capability hints for Solo 3rd Gen, 6i6 2nd Gen, and 16i16 4th Gen."""
    low = (model or "").lower()
    if "16i16" in low:
        return {
            "profile_id": "16i16-4g",
            "display_name": "Scarlett 16i16 (4th Gen)",
            "has_routing": True,
            "has_mixer": True,
            "has_direct_monitor_switch": False,
            "has_monitor_groups": True,
            "input_features": ["48V", "Air", "Safe", "Autogain", "Pad", "Line/Inst"],
            "notes": "Uses fcp-server + ALSA controls for full 16i16 routing, mixer matrix, and Main/Alt monitor groups.",
        }
    if "6i6" in low:
        return {
            "profile_id": "6i6-2g",
            "display_name": "Scarlett 6i6 (2nd Gen)",
            "has_routing": True,
            "has_mixer": True,
            "has_direct_monitor_switch": False,
            "has_monitor_groups": False,
            "input_features": ["48V", "Pad", "Line/Inst"],
            "notes": "Uses stock ALSA scarlett2 driver for full Analogue/S/PDIF routing and Mix A-F matrix.",
        }
    if "solo" in low and ("3rd" in (generation or "").lower() or "3rd" in low or "gen 3" in low):
        return {
            "profile_id": "solo-3g",
            "display_name": "Scarlett Solo (3rd Gen)",
            "has_routing": False,
            "has_mixer": False,
            "has_direct_monitor_switch": True,
            "has_monitor_groups": False,
            "input_features": ["48V", "Air", "Line/Inst"],
            "notes": "Compact fixed-routing interface: use I/O Strips for 48V, Air, Line/Inst, and Direct Monitor.",
        }
    return {
        "profile_id": "generic",
        "display_name": model or "Focusrite Scarlett",
        "has_routing": True,
        "has_mixer": True,
        "has_direct_monitor_switch": False,
        "has_monitor_groups": is_fcp_model(model, generation),
        "input_features": ["48V", "Air", "Pad", "Line/Inst"],
        "notes": "",
    }


def detect_focusrite_devices() -> list[dict[str, Any]]:
    """Detect attached Focusrite Scarlett interfaces and inspect ALSA controls."""
    found: list[dict[str, Any]] = []
    for card, card_id in _list_alsa_cards():
        vid, pid, prod = _get_usb_vid_pid(card)
        is_focusrite = vid == FOCUSRITE_USB_VID or any(
            k in f"{card_id} {prod}".lower() for k in ("scarlett", "focusrite", "clarett")
        )
        if not is_focusrite:
            continue

        scontrols = ""
        contents = ""
        try:
            r1 = subprocess.run(
                ["amixer", "-c", str(card), "scontrols"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            scontrols = r1.stdout or ""
            r2 = subprocess.run(
                ["amixer", "-c", str(card), "contents"],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
            contents = r2.stdout or ""
        except Exception as exc:
            logger.debug("Focusrite amixer probe failed on card %d: %s", card, exc)

        model = prod or card_id
        gen = infer_scarlett_generation(model, scontrols)
        needs_fcp = is_fcp_model(model, gen)
        parsed = parse_amixer_controls_output(contents)
        meta = _get_usb_meta(card)
        found.append(
            {
                "card": card,
                "card_id": card_id,
                "alsa_device": f"hw:{card},0",
                "model": model,
                "generation": gen,
                "profile": build_device_profile(model, gen),
                "usb_vid": vid,
                "usb_pid": pid,
                "usb_serial": meta["serial"],
                "usb_bcd_device": meta["bcd_device"],
                "needs_fcp": needs_fcp,
                "fcp_installed": bool(get_fcp_version()),
                "scarlett2_cli_installed": bool(get_scarlett2_version()),
                **parsed,
            }
        )
    return found


def set_focusrite_control(card: int, control_name: str, value: str, *, quiet: bool = False) -> dict[str, Any]:
    """Safely set an ALSA simple/contents control on a Focusrite Scarlett card."""
    name = (control_name or "").strip()
    val = str(value).strip()
    if not name or not _CONTROL_NAME_RE.match(name):
        return {"ok": False, "error": f"Invalid control name: {control_name!r}"}
    if not val or not _VALUE_RE.match(val):
        return {"ok": False, "error": f"Invalid control value: {value!r}"}
    arg = ["--", val] if val.startswith("-") else [val]  # amixer takes "-20" for an option

    try:
        res = subprocess.run(
            ["amixer", "-c", str(int(card)), "cset", f"name='{name}'", *arg],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if res.returncode != 0:
            # Fallback to simple mixer control
            res = subprocess.run(
                ["amixer", "-c", str(int(card)), "sset", name, *arg],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        if res.returncode != 0:
            err = (res.stderr or res.stdout).strip()
            logger.warning("[focusrite] control set failed: card=%s '%s'=%s error=%s", card, name, val, err)
            return {"ok": False, "error": err or "amixer failed"}
        # Bulk callers (presets, snapshots) write hundreds of controls and log one summary instead.
        logger.log(logging.DEBUG if quiet else logging.INFO, "[focusrite] control set: card=%s '%s'=%s", card, name, val)
        return {"ok": True, "card": int(card), "control": name, "value": val}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


# Analogue outputs are "Analogue Output 01" on scarlett2 and "Analogue 1" on 4th Gen FCP.
_ANALOGUE_OUT_RE = re.compile(r"^(?:(?:Analogue|Line)\s+Output|Analogue)\s+0*(\d+)\s+Playback\s+Enum$")
_PCM_CAPTURE_RE = re.compile(r"^PCM\s+0*(\d+)\s+Capture\s+Enum$")
def _access_writable(access: str) -> bool:
    """Writable and not locked. fcp-server locks ("l") the 4th Gen mixer inputs, which are hard-wired."""
    return "w" in access.lower() and "l" not in access


_MIXER_INPUT_RE = re.compile(r"^(?:(?:Mixer|Matrix)\s+Input|Mixer)\s+0*(\d+)\s+(?:Capture\s+)?Enum$")
_GROUP_SOURCE_RE = re.compile(r"^(Main|Alt) Group Output (\d+) Source Playback Enum$")
_GROUP_SWITCH_RE = re.compile(r"^(Main|Alt) Group Output (\d+) Playback Switch$")


def _read_mixer_state(card: int) -> tuple[dict[str, Any] | None, str]:
    try:
        res = subprocess.run(
            ["amixer", "-c", str(int(card)), "contents"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode != 0:
            return None, (res.stderr or res.stdout).strip() or "amixer failed"
    except Exception as exc:
        return None, str(exc)
    return parse_full_mixer_state(res.stdout or ""), ""


def _write_if_changed(
    card: int, name: str, current: str, target: str, applied: list[str], errors: list[str]
) -> None:
    if str(current) == str(target):
        return
    out = set_focusrite_control(card, name, target, quiet=True)
    if out["ok"]:
        applied.append(f"{name}={target}")
    else:
        errors.append(f"{name}: {out['error']}")


def _grouped_outputs(state: dict[str, Any]) -> set[tuple[str, int]]:
    """Return (group, output) pairs assigned to a 4th Gen Main/Alt monitor group."""
    found: set[tuple[str, int]] = set()
    for ctrl in state.get("monitor_controls") or []:
        m = _GROUP_SWITCH_RE.match(ctrl.get("name", ""))
        if m and str(ctrl.get("value", "")).lower() in ("on", "1", "true"):
            found.add((m.group(1), int(m.group(2))))
    return found


def _route_outputs(
    card: int, state: dict[str, Any], wanted: dict[int, str], applied: list[str], errors: list[str]
) -> None:
    """Point analogue output N at ``wanted[N]``, including its monitor-group source if it has one."""
    grouped = _grouped_outputs(state)
    for sink in state["routing"]["all_sinks"]:
        name = sink["control"]
        m_group = _GROUP_SOURCE_RE.match(name)
        m_out = _ANALOGUE_OUT_RE.match(name)
        if m_group:
            idx = int(m_group.group(2))
            if (m_group.group(1), idx) not in grouped:
                continue
        elif m_out:
            idx = int(m_out.group(1))
        else:
            continue
        target = wanted.get(idx)
        if target and target in (sink.get("choices") or []):
            _write_if_changed(card, name, sink.get("value", ""), target, applied, errors)


def apply_transparent_passthrough(card: int) -> dict[str, Any]:
    """Configure a Focusrite Scarlett for clean Hydra Sound pass-through routing.

    Maps physical inputs directly to USB PCM capture and USB PCM playback
    directly to the analogue outputs, and mutes the internal mixer so
    CamillaDSP owns all routing, EQ, crossover, and volume.
    """
    state, error = _read_mixer_state(card)
    if state is None:
        return {"ok": False, "error": error}
    applied: list[str] = []
    errors: list[str] = []

    for sink in state["routing"]["all_sinks"]:
        m_pcm = _PCM_CAPTURE_RE.match(sink["control"])
        if not m_pcm:
            continue
        target = f"Analogue {int(m_pcm.group(1))}"
        if target in (sink.get("choices") or []):
            _write_if_changed(card, sink["control"], sink.get("value", ""), target, applied, errors)

    _route_outputs(card, state, {n: f"PCM {n}" for n in range(1, 33)}, applied, errors)

    for cell in state["mixer"]["cells"]:
        vol = cell.get("volume")
        if vol:
            _write_if_changed(card, vol["name"], vol.get("value", ""), str(vol["min"]), applied, errors)

    logger.info(
        "[focusrite] transparent passthrough applied on card %d (changed=%d, errors=%d)",
        card,
        len(applied),
        len(errors),
    )
    return {
        "ok": len(errors) == 0 or len(applied) > 0,
        "card": int(card),
        "applied_count": len(applied),
        "applied": applied[:40],
        "errors": errors[:10],
    }


def _safe_snapshot_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._\- ]+", "", (name or "").strip()).strip()
    return cleaned[:64]


def parse_writable_controls_for_snapshot(text: str) -> list[dict[str, str]]:
    """Extract writable ALSA controls from `amixer -c <card> contents` for snapshot export."""
    out: list[dict[str, str]] = []
    cur_name = ""
    cur_type = ""
    cur_writable = False
    cur_items: list[str] = []
    cur_val = ""

    def _flush() -> None:
        if cur_name and cur_writable and cur_val != "":
            out.append({"name": cur_name, "type": cur_type, "value": cur_val})

    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if line.startswith("numid="):
            _flush()
            m_name = re.search(r"name='([^']+)'", line)
            cur_name = m_name.group(1) if m_name else ""
            cur_type = ""
            cur_writable = False
            cur_items = []
            cur_val = ""
        elif line.startswith("; type="):
            m_type = re.search(r"type=([A-Z]+)", line)
            cur_type = m_type.group(1) if m_type else ""
            m_acc = re.search(r"access=([A-Za-z\-]+)", line)
            cur_writable = bool(m_acc and _access_writable(m_acc.group(1)))
        elif line.startswith("; Item #"):
            m_item = re.search(r"Item #\d+\s+'([^']+)'", line)
            if m_item:
                cur_items.append(m_item.group(1))
        elif line.startswith(": values="):
            raw_val = line.split("=", 1)[1].strip()
            if cur_type == "ENUMERATED" and raw_val.isdigit():
                idx = int(raw_val)
                cur_val = cur_items[idx] if 0 <= idx < len(cur_items) else raw_val
            else:
                cur_val = raw_val
    _flush()
    return out


def list_focusrite_snapshots(snapshots_dir: Path) -> list[dict[str, Any]]:
    import json

    if not snapshots_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for p in sorted(snapshots_dir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            items.append(
                {
                    "name": str(data.get("name") or p.stem),
                    "model": str(data.get("model") or ""),
                    "generation": str(data.get("generation") or ""),
                    "saved_at": str(data.get("saved_at") or ""),
                    "control_count": len(data.get("controls") or []),
                }
            )
        except Exception:
            continue
    return items


def _contents(card: int) -> tuple[str, str]:
    """(``amixer contents``, why it could not be read)."""
    try:
        res = subprocess.run(
            ["amixer", "-c", str(int(card)), "contents"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception as exc:
        return "", str(exc)
    if res.returncode != 0:
        return "", (res.stderr or res.stdout).strip() or "amixer failed"
    return res.stdout or "", ""


def save_focusrite_snapshot(
    card: int,
    name: str,
    snapshots_dir: Path,
    model: str = "",
    generation: str = "",
    why: str = "saved by the user",
) -> dict[str, Any]:
    import json
    from datetime import UTC, datetime

    safe = _safe_snapshot_name(name)
    if not safe:
        return {"ok": False, "error": "Snapshot name is required (letters, numbers, spaces, - or _)."}
    text, error = _contents(card)
    if error:
        logger.warning("[interface] snapshot '%s' could not be saved: %s", safe, error)
        return {"ok": False, "error": error}

    controls = parse_writable_controls_for_snapshot(text)
    if not controls:
        return {"ok": False, "error": "No writable ALSA controls found to snapshot."}

    model = model or _get_usb_vid_pid(int(card))[2]
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    snap = {
        "name": safe,
        "model": model,
        "generation": generation,
        "saved_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "controls": controls,
    }
    target = snapshots_dir / f"{safe}.json"
    target.write_text(json.dumps(snap, indent=2), encoding="utf-8")
    logger.info("[interface] %s: all %d settings saved as snapshot '%s' (%s)", model or f"card {card}", len(controls), safe, why)
    return {"ok": True, "name": safe, "control_count": len(controls), "path": str(target)}


# Every control that decides what an output plays.
OUTPUT_SOURCE_RE = re.compile(
    r"^(?:(?:Analogue|Line)\s+Output\s+|Analogue\s+|S/PDIF\s+(?:Output\s+)?|ADAT\s+(?:Output\s+)?|(?:Main|Alt) Group Output\s+)0*(\d+)\s+(?:Source\s+)?Playback Enum$"
)


def silent_source(name: str) -> str:
    """What makes an output silent. The 4th Gen monitor groups have no "Off"; they get PCM 1, which is
    silent while Hydra holds its own sound (or when nothing plays into the unit over USB)."""
    return "PCM 1" if " Group Output " in name else "Off"


def load_focusrite_snapshot(card: int, name: str, snapshots_dir: Path) -> dict[str, Any]:
    """Outputs off, all other settings, a check, then the outputs. An output whose own setting is
    refused stays off. The caller holds Hydra's own sound meanwhile."""
    import json

    safe = _safe_snapshot_name(name)
    target = snapshots_dir / f"{safe}.json"
    if not safe or not target.is_file():
        return {"ok": False, "error": f"Snapshot '{name}' not found."}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        want = {str(c["name"]): str(c["value"]) for c in data["controls"] if str(c.get("value", "")) != ""}
    except Exception as exc:
        return {"ok": False, "error": f"Could not read snapshot: {exc}"}
    model, saved_model = _get_usb_vid_pid(int(card))[2], str(data.get("model") or "")
    if model and saved_model and model != saved_model:
        return {"ok": False, "error": f"This snapshot is from a {saved_model}, but a {model} is connected."}

    def read() -> dict[str, str]:
        text, error = _contents(card)
        if error:
            raise RuntimeError(error)
        return {c["name"]: c["value"] for c in parse_writable_controls_for_snapshot(text)}

    try:
        now = read()
        outputs = {n: v for n, v in want.items() if OUTPUT_SOURCE_RE.match(n)}
        settings = {n: v for n, v in want.items() if n not in outputs}
        changed = [n for n, v in want.items() if n in now and now[n] != v]
        gone = [f"{n}: this unit does not have it" for n in want if n not in now]
        errors: dict[str, str] = {}

        def write(values: dict[str, str], have: dict[str, str]) -> None:
            for n, v in values.items():
                if n in have and have[n] != v:
                    res = set_focusrite_control(card, n, v, quiet=True)
                    if not res.get("ok"):
                        errors[n] = str(res.get("error"))

        # Without a change there is nothing to protect anybody from: no gap in the sound.
        if changed:
            write({n: silent_source(n) for n in outputs}, now)
            write(settings, read())
            write(settings, read())  # one setting can change another, such as linked inputs
            write(outputs, read())
            after = read()
            errors = {n: errors.get(n, "did not take") for n, v in want.items() if n in now and after.get(n) != v}
    except (RuntimeError, OSError) as exc:
        logger.error("[interface] snapshot '%s' was not loaded completely: %s", safe, exc)
        return {"ok": False, "error": f"The interface cannot be read: {exc}. Its outputs may be off."}
    listed = [f"{n}: {e}" for n, e in errors.items()]
    logger.log(
        logging.WARNING if listed else logging.INFO,
        "[interface] %s: snapshot '%s' loaded by the user, %d setting(s) changed, %d not accepted%s",
        model or f"card {card}",
        safe,
        max(0, len(changed) - len(errors)),
        len(listed),
        f": {'; '.join(listed[:8])}" if listed else "",
    )
    return {
        "ok": not listed or len(errors) < len(changed),
        "name": safe,
        "applied_count": len(want) - len(gone) - len(errors),
        "changed_count": max(0, len(changed) - len(errors)),
        "errors": [*listed, *gone][:15],
        "error": listed[0] if listed else "",
    }


def delete_focusrite_snapshot(name: str, snapshots_dir: Path) -> dict[str, Any]:
    safe = _safe_snapshot_name(name)
    target = snapshots_dir / f"{safe}.json"
    if not safe or not target.is_file():
        return {"ok": False, "error": f"Snapshot '{name}' not found."}
    target.unlink()
    logger.info("[interface] snapshot '%s' deleted by the user", safe)
    return {"ok": True, "name": safe}


def _sink_group_and_label(control_name: str) -> tuple[str, str] | None:
    """Classify a Focusrite ALSA routing enum control into (sink_group, short_label)."""
    m_pcm = re.match(r"^PCM\s+0*(\d+)\s+Capture\s+Enum$", control_name)
    if m_pcm:
        return "pcm_in", f"PCM {int(m_pcm.group(1))}"
    m_hw = re.match(r"^(Analogue|Line|S/PDIF|SPDIF|ADAT|Headphone)\s+Output\s+0*(\d+)\s+Playback\s+Enum$", control_name)
    if m_hw:
        kind = m_hw.group(1)
        if kind == "SPDIF":
            kind = "S/PDIF"
        return "hw_out", f"{kind} {int(m_hw.group(2))}"
    m_fcp = re.match(r"^(Analogue|S/PDIF|ADAT)\s+0*(\d+)\s+Playback\s+Enum$", control_name)
    if m_fcp:
        return "hw_out", f"{m_fcp.group(1)} {int(m_fcp.group(2))}"
    m_group = _GROUP_SOURCE_RE.match(control_name)
    if m_group:
        return "hw_out", f"{m_group.group(1)} Group {int(m_group.group(2))}"
    m_mix = _MIXER_INPUT_RE.match(control_name)
    if m_mix:
        return "mix_in", f"Mix In {int(m_mix.group(1))}"
    return None


def _source_group_and_label(src_val: str) -> tuple[str, str]:
    low = (src_val or "").strip().lower()
    if low.startswith("pcm"):
        return "pcm_out", src_val.strip()
    if low.startswith("mix"):
        return "mix_out", src_val.strip()
    return "hw_in", src_val.strip()


def parse_routing_graph(text: str) -> dict[str, Any]:
    """Parse Focusrite `amixer -c <card> contents` into a live source->sink routing graph."""
    connections: list[dict[str, Any]] = []
    sources_seen: dict[str, str] = {}  # label -> group
    sinks_seen: dict[str, str] = {}  # label -> group

    cur_name = ""
    cur_type = ""
    cur_items: list[str] = []
    cur_val = ""

    def _flush() -> None:
        if not cur_name or cur_type != "ENUMERATED":
            return
        classified = _sink_group_and_label(cur_name)
        if classified is None:
            return
        sink_group, sink_label = classified
        sinks_seen[sink_label] = sink_group
        src = (cur_val or "").strip()
        if src and src.lower() not in ("off", "none", "mute", "disabled"):
            src_group, src_label = _source_group_and_label(src)
            sources_seen[src_label] = src_group
            connections.append(
                {
                    "from": src_label,
                    "from_group": src_group,
                    "to": sink_label,
                    "to_group": sink_group,
                    "control": cur_name,
                    "choices": list(cur_items),
                }
            )

    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if line.startswith("numid="):
            _flush()
            m_name = re.search(r"name='([^']+)'", line)
            cur_name = m_name.group(1) if m_name else ""
            cur_type = ""
            cur_items = []
            cur_val = ""
        elif line.startswith("; type="):
            m_type = re.search(r"type=([A-Z]+)", line)
            cur_type = m_type.group(1) if m_type else ""
        elif line.startswith("; Item #"):
            m_item = re.search(r"Item #\d+\s+'([^']+)'", line)
            if m_item:
                cur_items.append(m_item.group(1))
        elif line.startswith(": values="):
            raw_val = line.split("=", 1)[1].strip()
            if cur_type == "ENUMERATED" and raw_val.isdigit():
                idx = int(raw_val)
                cur_val = cur_items[idx] if 0 <= idx < len(cur_items) else raw_val
            else:
                cur_val = raw_val
    _flush()

    def _sort_key(lbl: str) -> tuple[str, int]:
        m = re.search(r"(\d+)$", lbl)
        prefix = re.sub(r"\s*\d+$", "", lbl)
        return (prefix, int(m.group(1)) if m else 0)

    def _group(d: dict[str, str], gname: str) -> list[str]:
        return sorted((k for k, g in d.items() if g == gname), key=_sort_key)

    return {
        "sources": {
            "hw_in": _group(sources_seen, "hw_in"),
            "pcm_out": _group(sources_seen, "pcm_out"),
            "mix_out": _group(sources_seen, "mix_out"),
        },
        "sinks": {
            "pcm_in": _group(sinks_seen, "pcm_in"),
            "hw_out": _group(sinks_seen, "hw_out"),
            "mix_in": _group(sinks_seen, "mix_in"),
        },
        "connections": connections,
    }


def get_focusrite_routing(card: int) -> dict[str, Any]:
    """Read live routing matrix graph for a Focusrite Scarlett ALSA card."""
    try:
        res = subprocess.run(
            ["amixer", "-c", str(int(card)), "contents"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode != 0:
            return {"ok": False, "error": (res.stderr or res.stdout).strip() or "amixer failed"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    graph = parse_routing_graph(res.stdout or "")
    return {"ok": True, "card": int(card), **graph}


def _parse_int_range_from_type(line: str) -> tuple[int, int, int]:
    """Extract (min, max, step) from amixer `; values=min=0,max=160,step=1` or `; type=...`."""
    m_min = re.search(r"min=(-?\d+)", line)
    m_max = re.search(r"max=(-?\d+)", line)
    m_step = re.search(r"step=(\d+)", line)
    lo = int(m_min.group(1)) if m_min else 0
    hi = int(m_max.group(1)) if m_max else 100
    step = int(m_step.group(1)) if m_step else 1
    return lo, hi, max(1, step)


def parse_full_mixer_state(text: str) -> dict[str, Any]:
    """Parse `amixer -c <card> contents` into rich GUI state for Focusrite tabs.

    Returns routing (with all sink choices for interactive editing), mixer matrix
    crosspoints, grouped input/output channel strips, clock/sync metadata, and
    supported one-click hardware presets.
    """
    clock_source = ""
    clock_control = ""
    clock_choices: list[str] = []
    sync_status = ""
    sample_rate = ""
    msd_mode = False

    # Routing: preserve every sink even when routed to Off/None
    all_sinks: list[dict[str, Any]] = []
    sources_seen: dict[str, str] = {}
    sinks_seen: dict[str, str] = {}
    connections: list[dict[str, Any]] = []

    # Mixer matrix crosspoints: Mix A Input 01 Playback Volume (or Matrix 01 Mix A)
    mix_cells: dict[str, dict[str, Any]] = {}
    mixes_set: set[str] = set()
    mix_inputs_set: set[str] = set()

    # Channel strips
    input_strips: dict[str, dict[str, Any]] = {}
    output_strips: dict[str, dict[str, Any]] = {}
    monitor_controls: list[dict[str, Any]] = []

    cur_name = ""
    cur_type = ""
    cur_writable = False
    cur_min, cur_max, cur_step = 0, 100, 1
    cur_items: list[str] = []
    cur_val = ""
    cur_db = ""

    def _add_strip_ctrl(
        buckets: dict[str, dict[str, Any]],
        strip_key: str,
        label: str,
        ctrl_dict: dict[str, Any],
    ) -> None:
        bucket = buckets.setdefault(strip_key, {"id": strip_key, "label": label, "controls": []})
        bucket["controls"].append(ctrl_dict)

    def _flush() -> None:
        nonlocal clock_source, clock_control, clock_choices, sync_status, sample_rate, msd_mode
        if not cur_name:
            return
        low = cur_name.lower()
        ctrl_obj = {
            "name": cur_name,
            "type": cur_type,
            "writable": cur_writable,
            "value": cur_val,
            "choices": list(cur_items),
            "min": cur_min,
            "max": cur_max,
            "step": cur_step,
            "db": cur_db,
        }

        if "clock source" in low or "sync source" in low:
            clock_control = cur_name
            if cur_items:
                clock_choices = list(cur_items)
            if cur_val:
                clock_source = cur_val
            return
        if "sync status" in low:
            sync_status = cur_val
            return
        if "sample rate" in low:
            sample_rate = cur_val
            return
        if "msd mode" in low:
            msd_mode = cur_val.lower() in ("on", "true", "1")
            return

        # Routing enums
        if cur_type == "ENUMERATED":
            classified = _sink_group_and_label(cur_name)
            if classified is not None:
                sink_group, sink_label = classified
                sinks_seen[sink_label] = sink_group
                all_sinks.append(
                    {
                        "label": sink_label,
                        "group": sink_group,
                        "control": cur_name,
                        "value": cur_val,
                        "choices": list(cur_items),
                        "writable": cur_writable,
                    }
                )
                src = (cur_val or "").strip()
                if src and src.lower() not in ("off", "none", "mute", "disabled"):
                    src_group, src_label = _source_group_and_label(src)
                    sources_seen[src_label] = src_group
                    connections.append(
                        {
                            "from": src_label,
                            "from_group": src_group,
                            "to": sink_label,
                            "to_group": sink_group,
                            "control": cur_name,
                            "choices": list(cur_items),
                        }
                    )
                else:
                    # Still make non-off choices discoverable for interactive routing
                    for ch in cur_items:
                        ch_s = ch.strip()
                        if ch_s and ch_s.lower() not in ("off", "none", "mute", "disabled"):
                            sg, sl = _source_group_and_label(ch_s)
                            sources_seen.setdefault(sl, sg)
                return

        # Mixer matrix crosspoints
        m_mix = re.match(r"^Mix\s+([A-Z])\s+Input\s+0*(\d+)\s+Playback\s+(Volume|Switch)$", cur_name)
        m_mat = re.match(r"^Matrix\s+0*(\d+)\s+Mix\s+([A-Z])\s+Playback\s+(Volume|Switch)$", cur_name)
        if m_mix or m_mat:
            if m_mix:
                mix_id, in_num, kind = m_mix.group(1), int(m_mix.group(2)), m_mix.group(3)
            else:
                in_num, mix_id, kind = int(m_mat.group(1)), m_mat.group(2), m_mat.group(3)
            in_label = f"In {in_num}"
            mixes_set.add(mix_id)
            mix_inputs_set.add(in_label)
            key = f"{mix_id}:{in_label}"
            cell = mix_cells.setdefault(key, {"mix": mix_id, "input": in_label, "volume": None, "switch": None})
            if kind == "Volume":
                cell["volume"] = ctrl_obj
            else:
                cell["switch"] = ctrl_obj
            return

        # 4th Gen FCP output volume and mute
        m_fcp_out = re.match(r"^Analogue\s+(\d+)\s+Playback\s+(Volume)$", cur_name)
        if m_fcp_out:
            ch_num = int(m_fcp_out.group(1))
            _add_strip_ctrl(
                output_strips,
                f"out-analogue-{ch_num}",
                f"Analogue {ch_num}",
                {**ctrl_obj, "short_label": m_fcp_out.group(2)},
            )
            return

        # scarlett2 2nd Gen output volume and mute, e.g. "Line 01 (Headphones 1 L) Playback Volume"
        m_line = re.match(
            r"^Line\s+(\d+)\s+(?:\(([^)]*)\)\s+)?(?:Playback\s+(Volume)|(Mute)\s+Playback\s+Switch)$", cur_name
        )
        if m_line:
            ch_num = int(m_line.group(1))
            param = m_line.group(3) or m_line.group(4)
            if m_line.group(2):
                param = f"{param} ({m_line.group(2)})"
            _add_strip_ctrl(
                output_strips,
                f"out-analogue-{ch_num}",
                f"Analogue {ch_num}",
                {**ctrl_obj, "short_label": param},
            )
            return

        # Input channel strips
        m_in = re.match(r"^(Line In|Analogue|Mic|Instrument|Input)\s+0*(\d+)\s+(.+)$", cur_name)
        if m_in and not any(k in low for k in ("output", "playback enum", "level meter")):
            prefix = "Line In" if m_in.group(1) in ("Line In", "Analogue") else m_in.group(1)
            ch_num = int(m_in.group(2))
            short_param = re.sub(r"\s+(Capture|Playback)?\s*(Switch|Enum|Volume)$", "", m_in.group(3)).strip()
            _add_strip_ctrl(
                input_strips,
                f"in-{ch_num}",
                f"{prefix} {ch_num}",
                {**ctrl_obj, "short_label": short_param or m_in.group(3)},
            )
            return

        # Output / Monitor / Headphone strips
        m_out = re.match(r"^(Line Out|Analogue Output|Headphone|Monitor|S/PDIF Output|ADAT Output)\s*0*(\d*)\s+(.+)$", cur_name)
        if m_out and "playback enum" not in low:
            kind = m_out.group(1).replace("Analogue Output", "Line Out")
            num = m_out.group(2)
            strip_label = f"{kind} {int(num)}" if num else kind
            strip_key = f"out-{strip_label.lower().replace(' ', '-').replace('/', '')}"
            short_param = re.sub(r"\s+(Playback|Capture)?\s*(Switch|Enum|Volume)$", "", m_out.group(3)).strip()
            _add_strip_ctrl(
                output_strips,
                strip_key,
                strip_label,
                {**ctrl_obj, "short_label": short_param or m_out.group(3)},
            )
            return

        # Monitor group / global hardware switches (dim, mute, direct monitor, etc.)
        if cur_name == "Master Playback Volume" or any(k in low for k in ("dim", "mute", "monitor", "speaker", "alt ", "main group", "phantom", "48v", "air", "pad", "autogain", "safe")) and "level meter" not in low:
            monitor_controls.append(ctrl_obj)

    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if line.startswith("numid="):
            _flush()
            m_name = re.search(r"name='([^']+)'", line)
            cur_name = m_name.group(1) if m_name else ""
            cur_type = ""
            cur_writable = False
            cur_min, cur_max, cur_step = 0, 100, 1
            cur_items = []
            cur_val = ""
            cur_db = ""
        elif line.startswith("; type="):
            m_type = re.search(r"type=([A-Z]+)", line)
            cur_type = m_type.group(1) if m_type else ""
            m_acc = re.search(r"access=([A-Za-z\-]+)", line)
            cur_writable = bool(m_acc and _access_writable(m_acc.group(1)))
            if "min=" in line or "max=" in line:
                cur_min, cur_max, cur_step = _parse_int_range_from_type(line)
        elif line.startswith(("; values=", "; min=")):
            cur_min, cur_max, cur_step = _parse_int_range_from_type(line)
        elif line.startswith("; Item #"):
            m_item = re.search(r"Item #\d+\s+'([^']+)'", line)
            if m_item:
                cur_items.append(m_item.group(1))
        elif line.startswith(": values="):
            raw_val = line.split("=", 1)[1].strip()
            if cur_type == "ENUMERATED" and raw_val.isdigit():
                idx = int(raw_val)
                cur_val = cur_items[idx] if 0 <= idx < len(cur_items) else raw_val
            else:
                cur_val = raw_val.split(",", 1)[0].strip() if "," in raw_val and cur_type == "INTEGER" else raw_val
        elif line.startswith(("| dBscale-", "| dBlinear-", "| dBminmax")):
            cur_db = line.lstrip("| ").strip()
    _flush()

    def _sort_key(lbl: str) -> tuple[str, int]:
        m = re.search(r"(\d+)$", lbl)
        prefix = re.sub(r"\s*\d+$", "", lbl)
        return (prefix, int(m.group(1)) if m else 0)

    def _group(d: dict[str, str], gname: str) -> list[str]:
        return sorted((k for k, g in d.items() if g == gname), key=_sort_key)

    sorted_mixes = sorted(mixes_set)
    sorted_mix_inputs = sorted(mix_inputs_set, key=_sort_key)

    presets = [
        {
            "id": "transparent",
            "label": "Transparent Pass-Through",
            "description": "Maps hardware inputs to USB capture and USB playback to outputs; mutes internal mixer.",
        },
        {
            "id": "direct_monitor",
            "label": "Direct Monitor",
            "description": "Sends inputs 1-2 through Mix A/B to outputs 1-2 at -12 dB. Other mixes are left alone.",
        },
    ]
    if any("s/pdif" in c.lower() or "spdif" in c.lower() for c in clock_choices):
        presets.append(
            {
                "id": "spdif_clock",
                "label": "S/PDIF Clocked",
                "description": "Locks interface sample clock to external S/PDIF input.",
            }
        )

    return {
        "meta": {
            "clock_source": clock_source,
            "clock_control": clock_control,
            "clock_choices": clock_choices,
            "sync_status": sync_status,
            "sample_rate": sample_rate,
            "msd_mode": msd_mode,
        },
        "routing": {
            "sources": {
                "hw_in": _group(sources_seen, "hw_in"),
                "pcm_out": _group(sources_seen, "pcm_out"),
                "mix_out": _group(sources_seen, "mix_out"),
            },
            "sinks": {
                "pcm_in": _group(sinks_seen, "pcm_in"),
                "hw_out": _group(sinks_seen, "hw_out"),
                "mix_in": _group(sinks_seen, "mix_in"),
            },
            "connections": connections,
            "all_sinks": sorted(all_sinks, key=lambda s: _sort_key(s["label"])),
        },
        "mixer": {
            "mixes": sorted_mixes,
            "inputs": sorted_mix_inputs,
            "cells": list(mix_cells.values()),
        },
        "input_strips": sorted(input_strips.values(), key=lambda s: _sort_key(s["label"])),
        "output_strips": sorted(output_strips.values(), key=lambda s: _sort_key(s["label"])),
        "monitor_controls": monitor_controls,
        "presets": presets,
    }


def parse_level_meters(text: str) -> dict[str, Any]:
    """Parse Focusrite `Level Meter` controls from `amixer contents` or `cget`."""
    import math

    meters: list[dict[str, Any]] = []
    cur_name = ""
    cur_max = 4095

    def _push_values(name: str, raw_vals: str, hi: int) -> None:
        if "meter" not in name.lower():
            return
        vals = [v.strip() for v in raw_vals.split(",") if v.strip().lstrip("-").isdigit()]
        max_v = max(1, hi)
        for idx, vs in enumerate(vals, start=1):
            raw = max(0, int(vs))
            ratio = min(1.0, raw / max_v)
            db = -96.0 if raw <= 0 else max(-96.0, round(20.0 * math.log10(ratio), 1))
            label = f"Ch {idx}" if len(vals) > 1 else name
            meters.append(
                {
                    "name": name,
                    "channel": idx,
                    "label": label,
                    "raw": raw,
                    "max": max_v,
                    "pct": round(ratio * 100.0, 1),
                    "db": db,
                    "clip": ratio >= 0.98,
                }
            )

    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if line.startswith("numid="):
            m_name = re.search(r"name='([^']+)'", line)
            cur_name = m_name.group(1) if m_name else ""
            cur_max = 4095
        elif line.startswith(("; type=", "; values=", "; min=")):
            m_max = re.search(r"max=(\d+)", line)
            if m_max:
                cur_max = int(m_max.group(1))
        elif line.startswith(": values="):
            raw_val = line.split("=", 1)[1].strip()
            _push_values(cur_name, raw_val, cur_max)

    return {"meters": meters, "count": len(meters)}


def get_focusrite_mixer(card: int) -> dict[str, Any]:
    """Read full mixer, routing, strip, and preset state for a Focusrite card."""
    try:
        res = subprocess.run(
            ["amixer", "-c", str(int(card)), "contents"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode != 0:
            return {"ok": False, "error": (res.stderr or res.stdout).strip() or "amixer failed"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    state = parse_full_mixer_state(res.stdout or "")
    return {"ok": True, "card": int(card), **state}


def get_focusrite_levels(card: int) -> dict[str, Any]:
    """Poll real-time Focusrite ALSA level meters when exposed by `scarlett2`."""
    try:
        # Try targeted cget on 'Level Meter' first for low overhead
        res = subprocess.run(
            ["amixer", "-c", str(int(card)), "cget", "name='Level Meter'"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if res.returncode == 0 and res.stdout:
            parsed = parse_level_meters(res.stdout)
            if parsed["count"] > 0:
                return {"ok": True, "card": int(card), **parsed}
        # Fallback to scanning all contents for any *Meter* control
        res2 = subprocess.run(
            ["amixer", "-c", str(int(card)), "contents"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if res2.returncode != 0:
            return {"ok": False, "error": (res2.stderr or res2.stdout).strip() or "amixer failed"}
        parsed2 = parse_level_meters(res2.stdout or "")
        return {"ok": True, "card": int(card), **parsed2}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


DIRECT_MONITOR_DB = -12.0


def _raw_for_db(vol: dict[str, Any], db: float) -> int | None:
    """Raw mixer value for ``db``, from the control's TLV range; None if it can't be worked out.

    The same raw number means very different levels on different models, so never guess from the range.
    """
    tlv = vol.get("db") or ""
    lo, hi = int(vol["min"]), int(vol["max"])
    if tlv.startswith("dBlinear"):
        m = re.search(r"max=(-?\d+(?:\.\d+)?)dB", tlv)
        if not m:
            return None
        raw = lo + (hi - lo) * 10 ** ((db - float(m.group(1))) / 20.0)
    elif tlv.startswith("dBscale"):
        m_min = re.search(r"min=(-?\d+(?:\.\d+)?)dB", tlv)
        m_step = re.search(r"step=(\d+(?:\.\d+)?)dB", tlv)
        if not m_min or not m_step or float(m_step.group(1)) <= 0:
            return None
        raw = lo + (db - float(m_min.group(1))) / float(m_step.group(1))
    elif tlv.startswith("dBminmax"):  # also "dBminmaxmute": evenly spaced in dB from min to max
        m_min = re.search(r"min=(-?\d+(?:\.\d+)?)dB", tlv)
        m_max = re.search(r"max=(-?\d+(?:\.\d+)?)dB", tlv)
        if not m_min or not m_max or float(m_max.group(1)) <= float(m_min.group(1)):
            return None
        db_lo, db_hi = float(m_min.group(1)), float(m_max.group(1))
        raw = lo + (hi - lo) * (db - db_lo) / (db_hi - db_lo)
    else:
        return None
    return max(lo, min(hi, round(raw)))


def apply_focusrite_preset(card: int, preset_id: str) -> dict[str, Any]:
    """Apply a named one-click hardware preset on a Focusrite Scarlett card."""
    pid = (preset_id or "").strip().lower()
    if pid == "transparent":
        return apply_transparent_passthrough(card)

    try:
        res = subprocess.run(
            ["amixer", "-c", str(int(card)), "contents"],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        if res.returncode != 0:
            return {"ok": False, "error": (res.stderr or res.stdout).strip() or "amixer failed"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    state = parse_full_mixer_state(res.stdout or "")
    applied: list[str] = []
    errors: list[str] = []

    if pid == "spdif_clock":
        target = next((c for c in state["meta"]["clock_choices"] if "spdif" in c.lower() or "s/pdif" in c.lower()), "")
        if not target:
            return {"ok": False, "error": "This device does not advertise an S/PDIF clock source."}
        out = set_focusrite_control(card, state["meta"]["clock_control"], target)
        if out["ok"]:
            applied.append(f"Clock Source={target}")
        else:
            errors.append(str(out.get("error")))
        return {"ok": bool(applied), "card": int(card), "preset": pid, "applied_count": len(applied), "applied": applied, "errors": errors}

    if pid == "direct_monitor":
        # Analogue 1/2 -> Mix A/B -> outputs 1/2, at DIRECT_MONITOR_DB. Other mixes are left alone.
        sources = {1: "Analogue 1", 2: "Analogue 2"}
        mix_in: dict[int, int] = {}  # analogue input -> mixer input that carries it
        for sink in state["routing"]["all_sinks"]:
            name = sink["control"]
            m_mix = _MIXER_INPUT_RE.match(name)
            if m_mix and not sink.get("writable"):
                # Hard-wired mixer input (4th Gen): find the one that already carries each analogue input.
                for n, source in sources.items():
                    if sink.get("value") == source:
                        mix_in[n] = int(m_mix.group(1))
                continue
            m = _PCM_CAPTURE_RE.match(name) or m_mix
            if not m:
                continue
            n = int(m.group(1))
            target = sources.get(n)
            if target and target in (sink.get("choices") or []):
                _write_if_changed(card, name, sink.get("value", ""), target, applied, errors)
                if m_mix:
                    mix_in[n] = n
        if set(mix_in) != set(sources):
            return {"ok": False, "error": "No mixer inputs carry Analogue 1 and 2 on this device; nothing was changed to its levels."}
        cells = [c for c in state["mixer"]["cells"] if c["mix"] in ("A", "B") and c.get("volume")]
        for cell in cells:
            vol = cell["volume"]
            wanted = (cell["mix"], cell["input"]) in (("A", f"In {mix_in[1]}"), ("B", f"In {mix_in[2]}"))
            raw = _raw_for_db(vol, DIRECT_MONITOR_DB) if wanted else vol["min"]
            if raw is None:
                errors.append(f"{vol['name']}: no dB range reported, level left unchanged")
                continue
            _write_if_changed(card, vol["name"], vol.get("value", ""), str(raw), applied, errors)
        _route_outputs(card, state, {1: "Mix A", 2: "Mix B"}, applied, errors)
        logger.info(
            "[focusrite] preset '%s' applied on card %d (changed=%d, errors=%d)",
            pid,
            card,
            len(applied),
            len(errors),
        )
        return {"ok": bool(applied) or not errors, "card": int(card), "preset": pid, "applied_count": len(applied), "applied": applied[:40], "errors": errors[:10]}

    return {"ok": False, "error": f"Unknown preset: {preset_id!r}"}



