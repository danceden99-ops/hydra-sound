"""Writes the settings of a Focusrite Scarlett interface. Nothing else in Hydra Sound does.

``set_control`` is for Hydra's own code, which says why. ``by_hand`` is for the expert panel: every control can be set, but
one that is dangerous for the speakers, or possibly wrong, comes back as a question first (``Doubt``).
"""

from __future__ import annotations

import logging
import math
import re
import subprocess
from typing import Any

logger = logging.getLogger("app.audio.focusrite")

_CONTROL_NAME_RE = re.compile(r"^[A-Za-z0-9 _\-+()./]+$")
_VALUE_RE = re.compile(r"^[A-Za-z0-9 _\-+%./]+$")

LOUDER_DB = 6.0  # more than this at once is asked about
_OUTPUT = re.compile(r"^(?:Analogue|Line)(?: Output)? 0*(\d+) Playback Enum$|^(?:Main|Alt) Group Output 0*(\d+) Source Playback Enum$")
_DIGITAL_OUT = re.compile(r"^(ADAT|S/PDIF)(?: Output)? 0*(\d+) Playback Enum$")
_LEVEL = re.compile(r"Playback Volume$")
# These do not change what a speaker plays, or only make it quieter or silent.
_HARMLESS = re.compile(
    r"^(Line In \d+ .*|Input Select .*|PCM \d+ Capture Enum|Mixer(?: Input)? \d+ (?:Capture )?Enum|.*Mute.*Switch|Dim .*|Standalone Switch"
    r"|(?:Main|Alt) Group Output \d+ Playback Switch|Speaker Switching .*|Phantom Power Persistence .*|MSD Mode.*|.*(?:Air|Pad|Safe|Autogain).*)$"
)


class Doubt(ValueError):
    """Something the user should confirm first."""


def set_control(card: int, control_name: str, value: str, *, reason: str = "", quiet: bool = False) -> dict[str, Any]:
    """Set one control. ``reason``: why Hydra does it, for the log."""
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
        logger.log(logging.DEBUG if quiet else logging.INFO, "[focusrite] control set: card=%s '%s'=%s%s", card, name, val, f" ({reason})" if reason else "")
        return {"ok": True, "card": int(card), "control": name, "value": val}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


# ---------------------------------------------------------------- the expert panel
def describe(card: int, name: str) -> dict[str, Any] | None:
    """What the interface says about one control: value, choices, lowest and highest. None when it has no such control."""
    if not _CONTROL_NAME_RE.match(name):
        return None
    try:
        res = subprocess.run(["amixer", "-c", str(int(card)), "cget", f"name='{name}'"], capture_output=True, text=True, timeout=3, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = res.stdout or ""
    if res.returncode != 0 or ": values=" not in text:
        return None
    items = [m[1] for m in re.finditer(r"; Item #\d+ '([^']*)'", text)]
    raw = text.split(": values=", 1)[1].splitlines()[0].split(",")[0].strip()
    info: dict[str, Any] = {"items": items, "value": items[int(raw)] if items and raw.isdigit() and int(raw) < len(items) else raw}
    if m := re.search(r"type=INTEGER.*min=(-?\d+),max=(-?\d+)", text):
        info["min"], info["max"] = int(m[1]), int(m[2])
        info["linear"] = "dBlinear" in text
    return info


def _louder_by(info: dict[str, Any], value: str) -> float:
    """How many dB louder ``value`` is than what is set now."""
    try:
        new, old = int(value), int(info["value"])
    except ValueError:
        return 0.0
    if not info.get("linear"):
        return float(new - old)  # one step is one dB
    return 20.0 * math.log10(max(new, 1) / max(old, 1))


def doubt(name: str, value: str, info: dict[str, Any] | None) -> str:
    """Why the user should confirm this change, or ""."""
    name, value = name.strip(), str(value).strip()
    if info is None:
        return f"The interface does not know a control called '{name}'."
    if info["items"] and value not in info["items"] and not (value.isdigit() and int(value) < len(info["items"])):
        return f"'{value}' is not one of the choices of '{name}'."
    if "min" in info and re.fullmatch(r"-?\d+", value) and not info["min"] <= int(value) <= info["max"]:
        return f"{value} is outside the range of '{name}' ({info['min']} to {info['max']})."
    if value == info["value"]:
        return ""
    if m := _OUTPUT.match(name) or _DIGITAL_OUT.match(name):
        out = f"line output {m[1] or m[2]}" if m.re is _OUTPUT else f"{m[1]} output {m[2]}"
        if value.lower() in ("off", "0"):
            return ""
        return f"This changes what {out} plays, from '{info['value']}' to '{value}'. A wrong source can send bass to a tweeter, or sound that does not follow the volume."
    if _LEVEL.search(name):
        db = _louder_by(info, value)
        return f"This makes '{name}' {'much' if db > 40 else f'{db:.0f} dB'} louder at once." if db > LOUDER_DB else ""
    if "Phantom" in name and "Persistence" not in name:
        return "48 V phantom power can damage some microphones and equipment on this input." if value.lower() in ("on", "1") else ""
    if name.startswith("Clock Source"):
        return f"With the clock on '{value}', the interface stops playing until it gets that signal."
    if name.startswith("Digital I/O Mode"):
        return "This changes the number of digital channels. Links to other boxes over ADAT or S/PDIF can stop, and the interface may restart."
    if _HARMLESS.match(name):
        return ""
    return f"Hydra does not know what '{name}' does to the speakers."


def by_hand(card: int, name: str, value: str, confirmed: bool = False) -> dict[str, Any]:
    """The expert panel. Raises ``Doubt`` with the question, unless the user has confirmed it."""
    why = doubt(name, value, describe(card, name.strip()))
    if why and not confirmed:
        logger.info("[focusrite] asked before setting card=%s '%s'=%s: %s", card, name, value, why)
        raise Doubt(why)
    if why:
        logger.warning("[focusrite] set by the user after a warning: card=%s '%s'=%s. The warning: %s", card, name, value, why)
    return set_control(card, name, value, reason="expert panel")
