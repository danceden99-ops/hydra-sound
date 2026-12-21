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
_VALUE_RE = re.compile(r"^[A-Za-z0-9 _\-+%.]+$")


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
    clock_choices: list[str] = []
    sync_status = ""
    msd_mode = False
    feature_controls: list[dict[str, Any]] = []

    current_name = ""
    current_type = ""
    current_items: list[str] = []
    current_val = ""

    def _flush() -> None:
        nonlocal clock_source, clock_choices, sync_status, msd_mode
        if not current_name:
            return
        low = current_name.lower()
        if "clock source" in low or "sync source" in low:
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
        found.append(
            {
                "card": card,
                "card_id": card_id,
                "alsa_device": f"hw:{card},0",
                "model": model,
                "generation": gen,
                "usb_vid": vid,
                "usb_pid": pid,
                "needs_fcp": needs_fcp,
                "fcp_installed": bool(get_fcp_version()),
                "scarlett2_cli_installed": bool(get_scarlett2_version()),
                **parsed,
            }
        )
    return found


def set_focusrite_control(card: int, control_name: str, value: str) -> dict[str, Any]:
    """Safely set an ALSA simple/contents control on a Focusrite Scarlett card."""
    name = (control_name or "").strip()
    val = str(value).strip()
    if not name or not _CONTROL_NAME_RE.match(name):
        return {"ok": False, "error": f"Invalid control name: {control_name!r}"}
    if not val or not _VALUE_RE.match(val):
        return {"ok": False, "error": f"Invalid control value: {value!r}"}

    try:
        res = subprocess.run(
            ["amixer", "-c", str(int(card)), "cset", f"name='{name}'", val],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if res.returncode != 0:
            # Fallback to simple mixer control
            res = subprocess.run(
                ["amixer", "-c", str(int(card)), "sset", name, val],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        if res.returncode != 0:
            err = (res.stderr or res.stdout).strip()
            return {"ok": False, "error": err or "amixer failed"}
        return {"ok": True, "card": int(card), "control": name, "value": val}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def apply_transparent_passthrough(card: int) -> dict[str, Any]:
    """Configure a Focusrite Scarlett for clean Hydra Sound pass-through routing.

    Maps physical inputs directly to USB PCM capture and USB PCM playback
    directly to hardware line/S/PDIF outputs, bypassing internal mix buses so
    CamillaDSP owns all routing, EQ, crossover, and volume.
    """
    applied: list[str] = []
    errors: list[str] = []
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

    for raw_line in (res.stdout or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("numid="):
            continue
        m_name = re.search(r"name='([^']+)'", line)
        if not m_name:
            continue
        name = m_name.group(1)
        # Direct PCM Capture routing: PCM 01 -> Analogue 1, PCM 02 -> Analogue 2, etc.
        m_pcm = re.match(r"^PCM\s+0*(\d+)\s+Capture\s+Enum$", name)
        if m_pcm:
            idx = int(m_pcm.group(1))
            target = f"Analogue {idx}"
            out = set_focusrite_control(card, name, target)
            if out["ok"]:
                applied.append(f"{name}={target}")
            continue
        # Direct Line Output routing: Analogue Output 01 Playback Enum -> PCM 1, etc.
        m_out = re.match(r"^(?:Analogue|Line)\s+Output\s+0*(\d+)\s+Playback\s+Enum$", name)
        if m_out:
            idx = int(m_out.group(1))
            target = f"PCM {idx}"
            out = set_focusrite_control(card, name, target)
            if out["ok"]:
                applied.append(f"{name}={target}")
            continue
        # Mute internal mixer matrix gains (disable conflicting direct monitoring)
        if re.match(r"^Mix\s+[A-Z]\s+Input\s+\d+\s+Playback\s+Volume$", name):
            out = set_focusrite_control(card, name, "0")
            if out["ok"]:
                applied.append(f"{name}=0")
            else:
                errors.append(f"{name}: {out['error']}")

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
            cur_writable = bool(m_acc and "w" in m_acc.group(1).lower())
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


def save_focusrite_snapshot(
    card: int,
    name: str,
    snapshots_dir: Path,
    model: str = "",
    generation: str = "",
) -> dict[str, Any]:
    import json
    from datetime import datetime, timezone

    safe = _safe_snapshot_name(name)
    if not safe:
        return {"ok": False, "error": "Snapshot name is required (letters, numbers, spaces, - or _)."}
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

    controls = parse_writable_controls_for_snapshot(res.stdout or "")
    if not controls:
        return {"ok": False, "error": "No writable ALSA controls found to snapshot."}

    snapshots_dir.mkdir(parents=True, exist_ok=True)
    snap = {
        "name": safe,
        "model": model,
        "generation": generation,
        "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "controls": controls,
    }
    target = snapshots_dir / f"{safe}.json"
    target.write_text(json.dumps(snap, indent=2), encoding="utf-8")
    logger.info("[focusrite] Saved hardware snapshot '%s' (%d controls) from card %d", safe, len(controls), card)
    return {"ok": True, "name": safe, "control_count": len(controls), "path": str(target)}


def load_focusrite_snapshot(card: int, name: str, snapshots_dir: Path) -> dict[str, Any]:
    import json

    safe = _safe_snapshot_name(name)
    target = snapshots_dir / f"{safe}.json"
    if not safe or not target.is_file():
        return {"ok": False, "error": f"Snapshot '{name}' not found."}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "error": f"Could not read snapshot: {exc}"}

    applied = 0
    errors: list[str] = []
    for ctrl in data.get("controls") or []:
        cname = str(ctrl.get("name") or "")
        cval = str(ctrl.get("value") or "")
        if not cname or cval == "":
            continue
        res = set_focusrite_control(card, cname, cval)
        if res.get("ok"):
            applied += 1
        else:
            errors.append(f"{cname}: {res.get('error')}")
    logger.info(
        "[focusrite] Loaded hardware snapshot '%s' onto card %d (applied=%d, errors=%d)",
        safe,
        card,
        applied,
        len(errors),
    )
    return {
        "ok": applied > 0 or not errors,
        "name": safe,
        "applied_count": applied,
        "errors": errors[:15],
    }


def delete_focusrite_snapshot(name: str, snapshots_dir: Path) -> dict[str, Any]:
    safe = _safe_snapshot_name(name)
    target = snapshots_dir / f"{safe}.json"
    if not safe or not target.is_file():
        return {"ok": False, "error": f"Snapshot '{name}' not found."}
    target.unlink()
    logger.info("[focusrite] Deleted hardware snapshot '%s'", safe)
    return {"ok": True, "name": safe}

