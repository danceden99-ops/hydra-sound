"""Which audio output this box plays to, and whether it is there (reported to the cluster Leader).

Only reads /proc/asound, so it is cheap enough for every beacon and never touches the audio.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from app.audio import equipment
from app.config import HydraConfig

PROC_ASOUND = Path("/proc/asound")
# " 2 [AUDIO          ]: USB-Audio - SMSL USB AUDIO"
_CARD_RE = re.compile(r"^\s*(\d+)\s+\[(.*?)\s*\]:\s*(?:.*? - )?(.*?)\s*$")


def _cards(proc: Path) -> dict[str, tuple[str, str]]:
    """{card number: (card id, card name)}."""
    out: dict[str, tuple[str, str]] = {}
    for line in (proc / "cards").read_text(encoding="utf-8", errors="replace").splitlines():
        if m := _CARD_RE.match(line):
            out[m.group(1)] = (m.group(2), m.group(3))
    return out


def output_status(
    cfg: HydraConfig,
    renderers: dict[str, dict] | None = None,
    proc: Path = PROC_ASOUND,
) -> dict[str, str] | None:
    """``{name, device, status: ready|error, detail}``, or None when this host cannot tell (no ALSA).

    "ready" means the chosen output is connected and the network receiver feeding it (if on) has no
    error. It cannot see whether the amplifier or a DAC's analog side is switched on.
    """
    if equipment.active(cfg):  # this box watches an interface instead of playing
        return equipment.MONITOR.report()
    multi = cfg.multichannel.enabled
    device = (cfg.multichannel.device_id if multi else cfg.audio.device_id).strip()
    chosen = (cfg.multichannel.device_name if multi else cfg.audio.device_name) or device
    try:
        cards = _cards(proc)
    except OSError:
        return None

    card = None
    m = re.match(r"^(?:plughw|hw|hdmi):(?:CARD=)?([^,]+)", device)
    if device and not m:
        return None  # a name such as "default": cannot tell from /proc/asound
    if m:
        key = m.group(1)
        card = cards.get(key) or next((c for c in cards.values() if c[0] == key), None)

    error = ""
    if not device:
        error = "No output device is chosen."
    elif card is None:
        error = "Not connected."
    else:
        # Card numbers can move: another card may now sit where the chosen one was.
        want = "" if multi else cfg.audio.alsa_card_id
        a, b = chosen.lower(), card[1].lower()
        if want and card[0] != want and a not in b and b not in a:
            error = f"Not connected ({device} is now {card[1]})."

    if not error:
        rx = (renderers or {}).get("aes67") or {}
        if rx.get("enabled") and rx.get("status") in ("error", "not_installed"):
            error = f"AES67 receiver: {rx.get('detail') or rx.get('status')}"

    name = chosen if error or card is None else card[1]
    return {
        "name": name[:80],
        "device": device[:40],
        "status": "error" if error else "ready",
        "detail": error[:120],
    }


def describe_output(rec: Any) -> str:
    """One phrase for the Leader's log and log header."""
    if not rec.output_status:
        return "output=not reported"
    text = f"output='{rec.output_name}' ({rec.output_device}) {rec.output_status}"
    return f"{text}: {rec.output_detail}" if rec.output_detail else text
