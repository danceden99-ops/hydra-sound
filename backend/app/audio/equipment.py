"""Equipment-room monitor: a Hydra box that watches a Scarlett 16i16 standing next to it.

That 16i16 does its work with no help from the computer: it sends what the AV receiver puts on its
analog inputs to the Master over ADAT, and plays what the Master sends back on two line outputs.
The routing is the same for music and movies (the Master chooses what it plays), with one optional
exception: outputs 1 and 2 can copy outputs 3 and 4 while the Master is in a movie profile. This
module reads the unit's controls, puts them back if the unit forgot them, and reports to the cluster
Leader through the follower's output status.

Outputs are switched off before anything is changed and only come back once everything else reads
back right.
"""

from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

from app.audio import focusrite as fr
from app.audio import interfaces
from app.config import HydraConfig
from app.features import feature_available
from app.output import scarlett

logger = logging.getLogger(__name__)

CARDS = Path("/proc/asound/cards")
NAME = "Scarlett 16i16 monitor"
# Analog inputs sent to the Master: ADAT channel -> input (front left, front right, subwoofer/LFE).
TO_MASTER = {1: "Analogue 1", 2: "Analogue 2", 3: "Analogue 3"}
# Line outputs that play what the Master sends back: output -> ADAT channel. Outputs 1-2 are off
# (the front Output knob changes them), unless they copy 3 and 4 in movie mode.
FROM_MASTER = {3: "ADAT 1", 4: "ADAT 2"}
COPY = {1: FROM_MASTER[3], 2: FROM_MASTER[4]}
LEADER_HEARD_S = 15.0  # a Master not heard for this long counts as not in movie mode
# Levels the unit has to remember by itself: the user presses "Remember" once they are right.
LEVELS = ("Line In 1 Gain Capture Volume", "Line In 2 Gain Capture Volume", *(f"Analogue {n} Playback Volume" for n in FROM_MASTER))
_OUTPUT_RE = re.compile(r"^(?:(?:Analogue|Line)\s+Output\s+|Analogue\s+|S/PDIF\s+|(?:Main|Alt) Group Output\s+)0*(\d+)\s+(?:Source\s+)?Playback Enum$")
# Exists while an ADAT confidence test has this unit's routing (app.system.confidence).
FOLLOWER_RESTORE = "adat_echo_restore.json"
LOOP_RESTORE = "loop_test_restore.json"  # and this one during the loop tests (app.system.loop_unit)
SCRIPT_RESTORE = "adat_test_restore.json"  # and this one during the ADAT and USB tests on this box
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


def wanted(now: dict[str, str], copy: bool = False, movie: bool = False) -> tuple[dict[str, str], dict[str, str]]:
    """(settings, speaker outputs) as they should be, for the controls this unit has. ``copy``:
    outputs 1 and 2 are in use; ``movie``: they play now."""
    settings = {
        "Clock Source Clock Source": "ADAT",
        "Digital I/O Mode Capture Enum": "ADAT",
        "Standalone Switch": "on",
        "Mute Playback Switch": "off",
        **{f"Line {n} Mute Playback Switch": "off" for n in (*FROM_MASTER, *(COPY if copy else ()))},
        **{f"Line In {n} Level Capture Enum": "Line" for n in (1, 2)},
        **{f"Line In {n} Phantom Power Capture Switch": "off" for n in (1, 2)},
        **{f"ADAT {n} Playback Enum": TO_MASTER.get(n, "Off") for n in range(1, 9)},
    }
    plays = {**FROM_MASTER, **(COPY if copy and movie else {})}
    outputs = {}
    for name in now:
        if m := _OUTPUT_RE.match(name):
            outputs[name] = "Off" if name.startswith("S/PDIF") else plays.get(int(m.group(1)), silent(name))
    return {n: v for n, v in settings.items() if n in now}, outputs


def silent(name: str) -> str:
    """Nothing plays into this unit over USB (``check`` refuses to run when Hydra here plays through it)."""
    return fr.silent_source(name)


def missing(now: dict[str, str]) -> list[str]:
    """Controls without which the routing can not be made."""
    need = ["Clock Source Clock Source", *[f"ADAT {n} Playback Enum" for n in TO_MASTER]]
    out = [n for n in need if n not in now]
    found = {int(m.group(1)) for name in now if not name.startswith("S/PDIF") and (m := _OUTPUT_RE.match(name))}
    return out + [f"line output {n}" for n in FROM_MASTER if n not in found]


def copy_outputs(now: dict[str, str]) -> set[str]:
    """The source controls of outputs 1 and 2."""
    return {n for n in now if not n.startswith("S/PDIF") and (m := _OUTPUT_RE.match(n)) and int(m.group(1)) in COPY}


def differences(now: dict[str, str], copy: bool = False, movie: bool = False) -> list[str]:
    settings, outputs = wanted(now, copy, movie)
    return [n for n, v in {**settings, **outputs}.items() if now[n] != v]


def off_level(now: dict[str, str], levels: dict[str, str]) -> dict[str, str]:
    """Remembered levels that the unit does not have now."""
    return {n: v for n, v in levels.items() if n in now and now[n] != v}


def louder(now: str, want: str) -> bool:
    try:
        return int(now) > int(want)
    except ValueError:
        return True


def level_text(now: dict[str, str], levels: dict[str, str]) -> list[str]:
    return [f"{level_name(n)} is {now[n]}, saved {v}" for n, v in off_level(now, levels).items()]


def levels_line(levels: dict[str, str]) -> str:
    return ", ".join(f"{level_name(n)} {v}" for n, v in levels.items())


def level_name(control: str) -> str:
    """'Line In 1 Gain Capture Volume' -> 'Input 1 gain'."""
    if m := re.match(r"^Line In (\d+) Gain", control):
        return f"Input {m.group(1)} gain"
    if m := re.match(r"^(?:Analogue|Line) 0*(\d+) .*Playback Volume$", control):
        return f"Output {m.group(1)} level"
    if m := re.match(r"^(Main|Alt) Group Output (\d+) Trim", control):
        return f"Output {m.group(2)} trim"
    return "Output knob" if control == "Master Playback Volume" else control


def _write(card: int, now: dict[str, str], want: dict[str, str]) -> list[str]:
    errors = []
    for name, value in want.items():
        if now.get(name) != value:
            res = scarlett.set_control(card, name, value, reason="16i16 monitor", quiet=True)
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


def restore(card: int, now: dict[str, str], rate: int | None = None, levels: dict[str, str] | None = None, copy: bool = False, movie: bool = False) -> list[str]:
    """Outputs off, settings, levels, sample rate, check, then outputs. Returns what failed (the outputs then stay off)."""
    _settings, outputs = wanted(now, copy, movie)
    errors = _write(card, now, {n: silent(n) for n in outputs})
    after = read_controls(card)
    errors += _write(card, after, wanted(after, copy, movie)[0])
    mid = read_controls(card)
    _write(card, mid, off_level(mid, levels or {}))  # after Line/Inst, which can move the gain
    if rate and (why := set_rate(card, rate)):
        errors.append(f"it could not be put at {rate} Hz: {why[:60]}")
    after = read_controls(card)
    settings, outputs = wanted(after, copy, movie)
    errors += [f"{n} did not take" for n, v in settings.items() if after[n] != v]
    errors += [f"{level_name(n)} did not take" for n, v in off_level(after, levels or {}).items() if louder(after[n], v)]
    if errors or missing(after):
        return errors or ["controls are missing"]
    errors = _write(card, after, outputs)
    after = read_controls(card)
    errors += [f"{n} did not take" for n, v in outputs.items() if after.get(n) != v]
    if errors:
        _write(card, after, {n: silent(n) for n in outputs})
    return errors


def changes(before: dict[str, str], after: dict[str, str], names: list[str]) -> list[str]:
    """For the log: "name: old -> new"."""
    return [f"{n}: {before[n]} -> {after.get(n, '?')}" for n in names]


def check(cfg: HydraConfig, fix: bool, cards: Path | None = None, rate_due: bool = False, movie: bool = False) -> dict:
    """One look at the unit (and a repair when ``fix``): {ok, problems, restored, notes}.

    ``rate_due``: the unit is new to this run (or was away), so its rate is set as well. Remembered
    levels are put back then too, and whenever it forgot something else. A level that is off while
    all the rest is right was changed by hand: that is only a note. ``soon``: its controls are not
    there (yet), look again at once."""
    card = find_card(cards)
    if card is None:
        return {"ok": False, "problems": ["No Scarlett 16i16 is connected (check its power and USB cable)."], "restored": []}
    now = read_controls(card)
    if not now:
        return {"ok": False, "problems": ["The 16i16's settings cannot be read. Is Focusrite 4th Gen FCP installed?"], "restored": [], "soon": True}
    if gone := missing(now):
        return {"ok": False, "problems": [f"The 16i16 does not show '{gone[0]}'."], "restored": [], "soon": True}
    out_device = cfg.multichannel.device_id if cfg.multichannel.enabled else cfg.audio.device_id
    if interfaces.card_number(out_device) == card:
        return {"ok": False, "problems": ["Hydra on this box plays through the 16i16. Choose another output device here."], "restored": []}
    levels = cfg.equipment_monitor.levels
    copy = cfg.equipment_monitor.copy_to_1_2
    wrong, problems, restored, notes = differences(now, copy, movie), [], [], []
    # Outputs 1 and 2 follow the Master's mode on their own, so that 3 and 4 play on undisturbed.
    # Silencing them is always done; letting them play only when all the rest is right.
    ones = [n for n in wrong if n in copy_outputs(now)]
    if copy and ones and not rate_due and (not movie or set(wrong) == set(ones)):
        want = wanted(now, copy, movie)[1]
        errors = _write(card, now, {n: want[n] for n in ones})
        now = read_controls(card)
        errors += [f"{n} did not take" for n in ones if not errors and now.get(n) != want[n]]
        wrong = differences(now, copy, movie)
        if errors:
            problems.append(f"Outputs 1 and 2 could not be switched ({errors[0]}).")
        else:
            logger.info("[monitor] outputs 1 and 2 %s", "now play a copy of 3 and 4 (movie mode)" if movie else "are off (the Master is not in movie mode)")
    if fix and (wrong or rate_due):
        names = [*wrong, *off_level(now, levels)]
        errors = restore(card, now, cfg.equipment_monitor.sample_rate if rate_due else None, levels, copy, movie)
        before, now = now, read_controls(card)
        if errors:
            problems.append(f"The settings could not be put back; outputs are off ({errors[0]}).")
        else:
            restored = changes(before, now, names)
    elif wrong:
        problems.append(f"{len(wrong)} setting(s) are not as they should be, for example '{wrong[0]}'.")
    notes = level_text(now, levels)
    if now.get("Sync Status", "Locked") != "Locked":
        problems.append(_NO_CLOCK)
    return {"ok": not problems, "problems": problems, "restored": restored, "notes": notes}


def log_look(tag: str, unit: str, res: dict, before: dict | None, arrived: bool) -> None:
    """What the log should say about a look at the unit. ``arrived``: it was away, or Hydra just started."""
    before = before or {}
    if res["restored"]:
        when = "after it was away or restarted" if arrived else "while it was running"
        logger.warning("[%s] the %s had %d wrong setting(s) %s; put back: %s", tag, unit, len(res["restored"]), when, "; ".join(res["restored"]))
    if res["problems"] and res["problems"] != before.get("problems"):
        logger.warning("[%s] the %s: %s", tag, unit, " ".join(res["problems"]))
    if res["ok"] and (arrived or not before.get("ok")):
        logger.info("[%s] the %s is ready%s", tag, unit, "" if res["restored"] else ", it had kept all its settings")
    if res.get("notes") and res["notes"] != before.get("notes"):
        logger.warning("[%s] a level of the %s was changed at the unit: %s", tag, unit, "; ".join(res["notes"]))


class Monitor:
    def __init__(self) -> None:
        self.result: dict | None = None
        self.restores = 0
        self.last_restore = ""
        self.rate_set: int | None = None  # the rate this unit was put at
        self.lock = asyncio.Lock()  # held while the unit's controls are read or changed
        self.movie = False  # the Master is in a movie profile
        self.applied = False  # the mode the unit was last looked at with

    async def run_once(self, cfg: HydraConfig, busy: bool = False, fix: bool | None = None) -> dict | None:
        if busy:  # a confidence test owns the routing
            if self.result is None:
                self.result = {"ok": False, "problems": ["A confidence test is using the 16i16."], "restored": []}
            return self.result
        fix = cfg.equipment_monitor.auto_restore if fix is None else fix
        rate = cfg.equipment_monitor.sample_rate
        async with self.lock:
            arrived = self.rate_set != rate
            self.applied = self.movie
            res = await asyncio.to_thread(check, cfg, fix, None, arrived, self.movie)
        if res["ok"] or res["problems"] == [_NO_CLOCK]:
            self.rate_set = rate if fix else self.rate_set
        else:  # away or not repaired: a unit that was switched off starts at its own rate
            self.rate_set = None
        if res["restored"]:
            self.restores += 1
            self.last_restore = datetime.now(UTC).astimezone().strftime("%Y-%m-%d %H:%M")
        log_look("monitor", "equipment-room 16i16", res, self.result, arrived and fix)
        self.result = res
        return res

    async def copy_off(self) -> None:
        """Outputs 1 and 2 go quiet when the user switches the copy off, also with auto restore off."""
        async with self.lock:
            card = find_card()
            if card is not None:
                now = await asyncio.to_thread(read_controls, card)
                want = wanted(now)[1]
                await asyncio.to_thread(_write, card, now, {n: want[n] for n in copy_outputs(now)})

    async def remember(self, cfg: HydraConfig) -> dict[str, str]:
        """The levels as they are now become the ones to put back."""
        async with self.lock:
            card = find_card()
            now = await asyncio.to_thread(read_controls, card) if card is not None else {}
        cfg.equipment_monitor.levels = {n: now[n] for n in LEVELS if n in now}
        if cfg.equipment_monitor.levels:
            logger.info("[monitor] levels of the equipment-room 16i16 saved by the user: %s", levels_line(cfg.equipment_monitor.levels))
        return cfg.equipment_monitor.levels

    async def put_levels_back(self, cfg: HydraConfig) -> list[str]:
        async with self.lock:
            card = find_card()
            if card is None:
                return ["The 16i16 is not connected."]
            now = await asyncio.to_thread(read_controls, card)
            text = level_text(now, cfg.equipment_monitor.levels)
            errors = await asyncio.to_thread(_write, card, now, off_level(now, cfg.equipment_monitor.levels))
        logger.info("[monitor] levels of the equipment-room 16i16 put back by the user: %s", "; ".join(errors or text) or "nothing had changed")
        return errors

    def view(self) -> dict:
        base = self.result or {"ok": None, "problems": [], "restored": []}
        return {**base, "restores": self.restores, "last_restore": self.last_restore, "movie": self.movie}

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


def master_in_movies(state, now: float | None = None) -> bool:
    """What the Master said last. No Master heard lately: no."""
    cluster = getattr(state, "cluster_manager", None)
    found = cluster.current_leader() if cluster is not None else None
    if not found or (time.time() if now is None else now) - float(found.get("last_seen", 0.0)) > LEADER_HEARD_S:
        return False
    return bool(found.get("movie_mode"))


def test_running(state) -> bool:
    """Looks at the file: after a restart only the file is there. Also at the test, which takes the unit a moment before."""
    folder = state.config_store.path.parent
    return test_starting(state) or any((folder / name).is_file() for name in (FOLLOWER_RESTORE, LOOP_RESTORE, SCRIPT_RESTORE))


def test_starting(state) -> bool:
    return bool(getattr(getattr(state, "confidence_runner", None), "has_16i16", False))


async def run(state) -> None:
    """Check at the chosen interval for as long as Hydra runs, and at once when the unit comes or goes."""
    waited, there = 0.0, None
    while True:
        await asyncio.sleep(2)
        waited += 2
        try:
            cfg = state.config_store.get()
            if not active(cfg):
                MONITOR.result, there = None, None
                continue
            MONITOR.movie = master_in_movies(state)
            switched = cfg.equipment_monitor.copy_to_1_2 and MONITOR.movie != MONITOR.applied
            was, there = there, find_card() is not None
            due = MONITOR.result is None or MONITOR.result.get("soon") or was != there or switched
            if due or waited >= cfg.equipment_monitor.interval_s:
                waited = 0.0
                await MONITOR.run_once(cfg, busy=test_running(state))
        except Exception:
            logger.exception("[monitor] check failed")
