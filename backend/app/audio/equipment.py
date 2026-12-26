"""Equipment-room monitor: a Hydra box that watches a Scarlett 16i16 standing next to it.

That 16i16 does its work with no help from the computer: it sends what the AV receiver puts on its
analog inputs to the Master over ADAT, and plays what the Master sends back on two line outputs.
The routing is the same for music and movies (the Master chooses what it plays), so there is one
right state. This module reads the unit's controls, puts them back if the unit forgot them, and
reports to the cluster Leader through the follower's output status.

Outputs are switched off before anything is changed and only come back once everything else reads
back right.
"""

from __future__ import annotations

import asyncio
import logging
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from app.audio import focusrite as fr
from app.audio import interfaces
from app.config import HydraConfig
from app.features import feature_available

logger = logging.getLogger(__name__)

CARDS = Path("/proc/asound/cards")
NAME = "Scarlett 16i16 monitor"
# Analog inputs sent to the Master: ADAT channel -> input (front left, front right, subwoofer/LFE).
TO_MASTER = {1: "Analogue 1", 2: "Analogue 2", 3: "Analogue 3"}
# Line outputs that play what the Master sends back: output -> ADAT channel. Outputs 1-2 are left
# off: the front Output knob changes them.
FROM_MASTER = {3: "ADAT 1", 4: "ADAT 2"}
_OUTPUT_RE = re.compile(r"^(?:(?:Analogue|Line)\s+Output\s+|Analogue\s+|S/PDIF\s+|(?:Main|Alt) Group Output\s+)0*(\d+)\s+(?:Source\s+)?Playback Enum$")
# Exists while an ADAT confidence test has this unit's routing (app.system.confidence).
FOLLOWER_RESTORE = "adat_echo_restore.json"
_NO_CLOCK = "No ADAT clock from the Master. Check that it is on and the optical cable."


def find_card(cards: Path | None = None) -> int | None:
    try:
        text = (cards or CARDS).read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r"^\s*(\d+)\s+\[.*?\]:.*16i16", text, re.MULTILINE)
    return int(m.group(1)) if m else None


def read_controls(card: int) -> dict[str, str]:
    return {c["name"]: c["value"] for c in interfaces._simple_controls(card)}


def wanted(now: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """(settings, speaker outputs) as they should be, for the controls this unit has."""
    settings = {
        "Clock Source Clock Source": "ADAT",
        "Digital I/O Mode Capture Enum": "ADAT",
        "Standalone Switch": "on",
        "Mute Playback Switch": "off",
        **{f"Line {n} Mute Playback Switch": "off" for n in FROM_MASTER},
        **{f"Line In {n} Level Capture Enum": "Line" for n in (1, 2)},
        **{f"Line In {n} Phantom Power Capture Switch": "off" for n in (1, 2)},
        **{f"ADAT {n} Playback Enum": TO_MASTER.get(n, "Off") for n in range(1, 9)},
    }
    outputs = {}
    for name in now:
        if m := _OUTPUT_RE.match(name):
            outputs[name] = "Off" if name.startswith("S/PDIF") else FROM_MASTER.get(int(m.group(1)), silent(name))
    return {n: v for n, v in settings.items() if n in now}, outputs


def silent(name: str) -> str:
    """What makes an output silent. The monitor groups have no "Off"; they get PCM 1, and nothing
    plays into this unit over USB (``check`` refuses to run when Hydra here plays through it)."""
    return "PCM 1" if " Group Output " in name else "Off"


def missing(now: dict[str, str]) -> list[str]:
    """Controls without which the routing can not be made."""
    need = ["Clock Source Clock Source", *[f"ADAT {n} Playback Enum" for n in TO_MASTER]]
    out = [n for n in need if n not in now]
    found = {int(m.group(1)) for name in now if not name.startswith("S/PDIF") and (m := _OUTPUT_RE.match(name))}
    return out + [f"line output {n}" for n in FROM_MASTER if n not in found]


def differences(now: dict[str, str]) -> list[str]:
    settings, outputs = wanted(now)
    return [n for n, v in {**settings, **outputs}.items() if now[n] != v]


def _write(card: int, now: dict[str, str], want: dict[str, str]) -> list[str]:
    errors = []
    for name, value in want.items():
        if now.get(name) != value:
            res = fr.set_focusrite_control(card, name, value, quiet=True)
            if not res["ok"]:
                errors.append(f"{name}: {res['error']}")
    return errors


def set_rate(card: int, rate: int) -> str:
    """Put the unit at the Master's rate by recording a moment at it (nothing is heard). "" or why not."""
    cmd = ["arecord", "-q", "-D", f"plughw:{card},0", "-r", str(rate), "-c", "2", "-f", "S32_LE", "-d", "1", "/dev/null"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    return "" if res.returncode == 0 else (res.stderr.strip().splitlines() or ["arecord failed"])[-1]


def restore(card: int, now: dict[str, str], rate: int | None = None) -> list[str]:
    """Outputs off, settings, sample rate, check, then outputs. Returns what failed (the outputs then stay off)."""
    _settings, outputs = wanted(now)
    errors = _write(card, now, {n: silent(n) for n in outputs})
    after = read_controls(card)
    errors += _write(card, after, wanted(after)[0])
    if rate and (why := set_rate(card, rate)):
        errors.append(f"it could not be put at {rate} Hz: {why[:60]}")
    after = read_controls(card)
    settings, outputs = wanted(after)
    errors += [f"{n} did not take" for n, v in settings.items() if after[n] != v]
    if errors or missing(after):
        return errors or ["controls are missing"]
    errors = _write(card, after, outputs)
    after = read_controls(card)
    errors += [f"{n} did not take" for n, v in outputs.items() if after.get(n) != v]
    if errors:
        _write(card, after, {n: silent(n) for n in outputs})
    return errors


def check(cfg: HydraConfig, fix: bool, cards: Path | None = None, rate_due: bool = False) -> dict:
    """One look at the unit (and a repair when ``fix``): {ok, problems, restored}.

    ``rate_due``: the unit is new to this run (or was away), so its rate is set as well."""
    card = find_card(cards)
    if card is None:
        return {"ok": False, "problems": ["No Scarlett 16i16 is connected (check its power and USB cable)."], "restored": []}
    now = read_controls(card)
    if not now:
        return {"ok": False, "problems": ["The 16i16's settings cannot be read. Is Focusrite 4th Gen FCP installed?"], "restored": []}
    if gone := missing(now):
        return {"ok": False, "problems": [f"The 16i16 does not show '{gone[0]}'."], "restored": []}
    out_device = cfg.multichannel.device_id if cfg.multichannel.enabled else cfg.audio.device_id
    if interfaces.card_number(out_device) == card:
        return {"ok": False, "problems": ["Hydra on this box plays through the 16i16. Choose another output device here."], "restored": []}
    restored, problems = differences(now), []
    if fix and (restored or rate_due):
        errors = restore(card, now, cfg.equipment_monitor.sample_rate if rate_due else None)
        if errors:
            problems.append(f"The settings could not be put back; outputs are off ({errors[0]}).")
            restored = []
        now = read_controls(card)
    elif restored:
        problems.append(f"{len(restored)} setting(s) are not as they should be, for example '{restored[0]}'.")
        restored = []
    if now.get("Sync Status", "Locked") != "Locked":
        problems.append(_NO_CLOCK)
    return {"ok": not problems, "problems": problems, "restored": restored}


class Monitor:
    def __init__(self) -> None:
        self.result: dict | None = None
        self.restores = 0
        self.last_restore = ""
        self.rate_set: int | None = None  # the rate this unit was put at
        self.lock = asyncio.Lock()  # held while the unit's controls are read or changed

    async def run_once(self, cfg: HydraConfig, busy: bool = False, fix: bool | None = None) -> dict | None:
        if busy:  # a confidence test owns the routing
            if self.result is None:
                self.result = {"ok": False, "problems": ["An ADAT confidence test is using the 16i16."], "restored": []}
            return self.result
        fix = cfg.equipment_monitor.auto_restore if fix is None else fix
        rate = cfg.equipment_monitor.sample_rate
        async with self.lock:
            res = await asyncio.to_thread(check, cfg, fix, None, self.rate_set != rate)
        if res["ok"] or res["problems"] == [_NO_CLOCK]:
            self.rate_set = rate if fix else self.rate_set
        else:  # away or not repaired: a unit that was switched off starts at its own rate
            self.rate_set = None
        if res["restored"]:
            self.restores += 1
            self.last_restore = datetime.now(UTC).astimezone().strftime("%Y-%m-%d %H:%M")
            logger.warning("[monitor] the 16i16 had %d wrong setting(s), put back: %s", len(res["restored"]), ", ".join(res["restored"][:6]))
        before = (self.result or {}).get("problems")
        if res["problems"] != before:
            if res["problems"]:
                logger.warning("[monitor] %s", " ".join(res["problems"]))
            else:
                logger.info("[monitor] the 16i16 is ready")
        self.result = res
        return res

    def view(self) -> dict:
        return {**(self.result or {"ok": None, "problems": [], "restored": []}), "restores": self.restores, "last_restore": self.last_restore}

    def report(self) -> dict[str, str]:
        """For the cluster Leader, in the shape of ``output_status``."""
        res = self.result
        name = NAME + (f" (restored {self.restores}x, last {self.last_restore})" if self.restores else "")
        if res is None:
            return {"name": name, "device": "", "status": "error", "detail": "Not checked yet."}
        return {"name": name[:80], "device": "", "status": "ready" if res["ok"] else "error", "detail": " ".join(res["problems"])[:120]}


MONITOR = Monitor()


def active(cfg: HydraConfig) -> bool:
    return cfg.equipment_monitor.enabled and feature_available(cfg, "focusrite")


def test_running(state) -> bool:
    """Looks at the file, not at the test's object: after a restart only the file is there."""
    return (state.config_store.path.parent / FOLLOWER_RESTORE).is_file()


async def run(state) -> None:
    """Check at the chosen interval for as long as Hydra runs."""
    waited = 0.0
    while True:
        await asyncio.sleep(5)
        waited += 5
        try:
            cfg = state.config_store.get()
            if not active(cfg):
                MONITOR.result = None
                continue
            if MONITOR.result is None or waited >= cfg.equipment_monitor.interval_s:
                waited = 0.0
                await MONITOR.run_once(cfg, busy=test_running(state))
        except Exception:
            logger.exception("[monitor] check failed")
