"""Watch the interface this box plays through (a Scarlett 16i16 on the Master).

An interface can forget its settings, after a power cut or by itself. With an active crossover that
is more than silence: an output may then play the wrong thing. This module knows which source each
used output must have, puts a wrong one back with the sound held, and writes it to the log. It only
works with Multichannel on, and only looks after what Hydra uses: unused outputs, the internal mixer
and the front inputs (unless they are the line input) stay the user's own.

``app.audio.equipment`` does the same for a unit that works on its own in the equipment room.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from pathlib import Path

from app.audio import equipment, interfaces
from app.audio import focusrite as fr
from app.config import HydraConfig
from app.features import feature_available

logger = logging.getLogger(__name__)

# While one of these files exists, a test or measurement has the unit's settings (and puts them back).
BORROWED = ("measure_restore.json", "loop_test_restore.json", "adat_test_restore.json", "adat_echo_restore.json", "latency_test_restore.json")
MAX_TRIES = 3  # each try is a short gap in the sound
START_WAIT_S = 8.0  # how long the players wait for a unit whose controls are not there yet
_CAPTURE_RE = re.compile(r"^PCM\s+0*(\d+)\s+Capture Enum$")
_PLAYBACK_RE = re.compile(r"^(?:(?:Analogue|Line)\s+Output\s+|Analogue\s+)0*(\d+)\s+Playback Enum$")


def watched(cfg: HydraConfig) -> tuple[interfaces.Interface, int] | None:
    """The interface that Hydra plays through and may look after, with its card number."""
    if not cfg.multichannel.enabled or not feature_available(cfg, "focusrite"):
        return None
    card = interfaces.card_number(cfg.multichannel.device_id)
    itf = interfaces.identify(cfg.multichannel.device_id)
    return (itf, card) if itf is not None and itf.routable and card is not None else None


def _line_jack(cfg: HydraConfig) -> interfaces.Jack | None:
    uc = cfg.renderers.usb_input
    if not (uc.enabled and uc.input_port and interfaces.same_card(uc.device_id, cfg.multichannel.device_id)):
        return None
    return interfaces.input_jack(uc.device_id, uc.input_port)


def used_ports(cfg: HydraConfig, itf: interfaces.Interface) -> dict[str, int]:
    """Output ports that Hydra plays on -> the USB channel they must play."""
    used = {b.channel_offset + i + 1 for b in cfg.outputs if b.transport == "local" for i in (0, 1)}
    ports = {p: j.channel + i + 1 for j in itf.outputs for i, p in enumerate(j.ports)}
    return {p: ch for p, ch in ports.items() if ch in used}


def _sinks_of(port: str, now: dict[str, str]) -> list[str]:
    """The controls that decide what a port plays."""
    n = int(port.split()[-1])
    if port.startswith(("S/PDIF", "ADAT")):
        kind = port.split()[0]
        return [c for c in now if re.match(rf"^{kind}\s+(?:Output\s+)?0*{n}\s+Playback Enum$", c)]
    out = [c for c in now if (m := _PLAYBACK_RE.match(c)) and int(m.group(1)) == n]
    return out + [f"{g} Group Output {n} Source Playback Enum" for g in ("Main", "Alt") if _grouped(g, n, now)]


def _grouped(group: str, n: int, now: dict[str, str]) -> bool:
    return now.get(f"{group} Group Output {n} Playback Switch") == "on" and f"{group} Group Output {n} Source Playback Enum" in now


def wanted(cfg: HydraConfig, itf: interfaces.Interface, now: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """(settings, output sources) as they must be, for the controls this unit has."""
    ports, jack = used_ports(cfg, itf), _line_jack(cfg)
    outputs = {c: f"PCM {ch}" for port, ch in ports.items() for c in _sinks_of(port, now)}
    settings: dict[str, str] = {}
    adat = any(p.startswith("ADAT") for p in ports) or (jack is not None and jack.kind == "adat")
    if adat:  # a second unit follows this one's clock
        settings["Digital I/O Mode Capture Enum"] = "ADAT"
        if jack is None or jack.kind != "spdif":
            settings["Clock Source Clock Source"] = "Internal"
    if jack is not None:
        carried = {v: int(m.group(1)) for c, v in now.items() if (m := _CAPTURE_RE.match(c))}
        need = (*jack.ports, jack.lfe) if jack.lfe else jack.ports
        first = carried.get(need[0])
        if first is None or any(carried.get(p) != first + i for i, p in enumerate(need)):
            for i, p in enumerate(need):
                settings |= {c: p for c in now if (m := _CAPTURE_RE.match(c)) and int(m.group(1)) == jack.channel + i + 1}
        if jack.kind == "analog" and jack.ports[0] == "Analogue 1":
            settings |= {f"Line In {n} Level Capture Enum": "Line" for n in (1, 2)}
            settings |= {c: "off" for c in now if c.startswith("Line In") and "Phantom Power Capture Switch" in c}
    return {c: v for c, v in settings.items() if c in now}, outputs


def level_controls(cfg: HydraConfig, itf: interfaces.Interface, now: dict[str, str]) -> list[str]:
    """Levels that change how loud Hydra's outputs (and its line input) are. An output in the Main
    group follows the front knob, so the knob counts, not the output's own level."""
    out: list[str] = []
    for port in used_ports(cfg, itf):
        if not port.startswith("Analogue"):
            continue
        n = int(port.split()[-1])
        if _grouped("Main", n, now):
            out += ["Master Playback Volume", f"Main Group Output {n} Trim Playback Volume"]
        else:
            out += [c for c in now if (m := re.match(r"^(?:Analogue|Line) 0*(\d+) (?:\(.*\) )?Playback Volume$", c)) and int(m.group(1)) == n]
    jack = _line_jack(cfg)
    if jack is not None and jack.ports[0] == "Analogue 1":
        out += [f"Line In {n} Gain Capture Volume" for n in (1, 2)]
    return [c for c in dict.fromkeys(out) if c in now]


def _repair(cfg: HydraConfig, itf: interfaces.Interface, card: int, now: dict[str, str], levels: dict[str, str]) -> tuple[list[str], list[str]]:
    """Used outputs off, settings, levels, then the outputs. Returns (outputs that did not take: all of
    them then stay off, settings and levels that did not take). The caller holds Hydra's sound."""
    equipment._write(card, now, {c: fr.silent_source(c) for c in wanted(cfg, itf, now)[1]})
    mid = equipment.read_controls(card)
    equipment._write(card, mid, wanted(cfg, itf, mid)[0])
    mid = equipment.read_controls(card)
    equipment._write(card, mid, equipment.off_level(mid, levels))
    mid = equipment.read_controls(card)
    outputs = wanted(cfg, itf, mid)[1]
    equipment._write(card, mid, outputs)
    after = equipment.read_controls(card)
    settings = wanted(cfg, itf, after)[0]
    refused = [c for c, v in settings.items() if after[c] != v] + [equipment.level_name(c) for c in equipment.off_level(after, levels)]
    failed = [c for c, v in outputs.items() if after.get(c) != v]
    if failed or not outputs:
        equipment._write(card, after, {c: fr.silent_source(c) for c in outputs})
        failed = failed or ["its controls are missing"]
    return failed, refused


def look(cfg: HydraConfig, itf: interfaces.Interface, card: int) -> tuple[dict, dict[str, str], list[str]]:
    """(result, controls, what is wrong). Changes nothing."""
    now = equipment.read_controls(card)
    settings, outputs = wanted(cfg, itf, now)
    if not outputs:
        why = f"The settings of the {itf.name} cannot be read." + (" Is Focusrite 4th Gen FCP installed?" if itf.id == "16i16-4g" else "")
        return {"ok": False, "problems": [why], "restored": [], "notes": [], "soon": True, "driver": itf.id != "16i16-4g" or bool(fr.get_fcp_version())}, now, []
    wrong = [c for c, v in {**settings, **outputs}.items() if now[c] != v]
    problems = [f"{len(wrong)} setting(s) are not as they should be, for example '{wrong[0]}' is '{now[wrong[0]]}'."] if wrong else []
    return {"ok": not wrong, "problems": problems, "restored": [], "notes": equipment.level_text(now, cfg.interface_watch.levels)}, now, wrong


class Watch:
    def __init__(self) -> None:
        self.result: dict | None = None
        self.restores = 0
        self.last_restore = ""
        self.tries = 0  # repairs in a row that did not work
        self.new = True  # not looked at since it appeared (or since Hydra started)
        self.lock = asyncio.Lock()  # held while the unit's settings are changed

    async def run_once(self, state) -> dict | None:
        cfg: HydraConfig = state.config_store.get()
        unit = await asyncio.to_thread(watched, cfg)
        if unit is None:
            self.result, self.new = None, True
            return None
        if borrowed(state):
            return self.result
        itf, card = unit
        async with self.lock:
            res, now, wrong = await asyncio.to_thread(look, cfg, itf, card)
            levels, arrived = cfg.interface_watch.levels, self.new
            names = [*wrong, *(equipment.off_level(now, levels) if wrong or arrived else {})]
            if arrived or not names:
                self.tries = 0
            if names and cfg.interface_watch.auto_restore and not res.get("soon"):
                if self.tries < MAX_TRIES:
                    res = await self._put_back(state, cfg, itf, card, now, names)
                elif self.result:
                    res = self.result
        equipment.log_look("interface", itf.name, res, self.result, arrived)
        self.new = arrived and bool(res.get("soon"))
        self.result = res
        return res

    async def _put_back(self, state, cfg: HydraConfig, itf: interfaces.Interface, card: int, now: dict[str, str], names: list[str]) -> dict:
        volume = state.volume_controller
        await volume.begin_change(cfg.audio, cfg.volume)
        try:
            failed, refused = await asyncio.to_thread(_repair, cfg, itf, card, now, cfg.interface_watch.levels)
        finally:
            cur: HydraConfig = state.config_store.get()
            await volume.end_change(cur.audio, cur.volume)
        after = await asyncio.to_thread(equipment.read_controls, card)
        notes = equipment.level_text(after, cfg.interface_watch.levels)
        self.tries = self.tries + 1 if failed or refused else 0
        if failed:
            return {"ok": False, "problems": [f"Its settings could not be put back, so its outputs are off ('{failed[0]}' did not take)."], "restored": [], "notes": notes}
        self.restores += 1
        self.last_restore = datetime.now(UTC).astimezone().strftime("%Y-%m-%d %H:%M")
        problems = [f"{len(refused)} setting(s) could not be put back, for example '{refused[0]}'."] if refused else []
        done = [n for n in names if after.get(n) != now[n]]
        return {"ok": not problems, "problems": problems, "restored": equipment.changes(now, after, done), "notes": notes}

    def view(self, cfg: HydraConfig) -> dict:
        return {
            **(self.result or {"ok": None, "problems": [], "restored": [], "notes": []}),
            "restores": self.restores,
            "last_restore": self.last_restore,
            "auto_restore": cfg.interface_watch.auto_restore,
            "levels": equipment.levels_line(cfg.interface_watch.levels),
        }

    async def remember(self, cfg: HydraConfig) -> dict[str, str]:
        """The levels as they are now become the ones to put back."""
        unit = await asyncio.to_thread(watched, cfg)
        if unit is None:
            return {}
        itf, card = unit
        async with self.lock:
            now = await asyncio.to_thread(equipment.read_controls, card)
        cfg.interface_watch.levels = {c: now[c] for c in level_controls(cfg, itf, now)}
        if cfg.interface_watch.levels:
            logger.info("[interface] levels of the %s saved by the user: %s", itf.name, equipment.levels_line(cfg.interface_watch.levels))
        return cfg.interface_watch.levels

    async def put_levels_back(self, cfg: HydraConfig) -> list[str]:
        unit = await asyncio.to_thread(watched, cfg)
        if unit is None:
            return ["The interface is not connected."]
        itf, card = unit
        async with self.lock:
            now = await asyncio.to_thread(equipment.read_controls, card)
            text = equipment.level_text(now, cfg.interface_watch.levels)
            errors = await asyncio.to_thread(equipment._write, card, now, equipment.off_level(now, cfg.interface_watch.levels))
        logger.info("[interface] levels of the %s put back by the user: %s", itf.name, "; ".join(errors or text) or "nothing had changed")
        return errors


WATCH = Watch()


def borrowed(state) -> bool:
    """A test or a measurement is using the unit. It looks at files, which are still there after a restart."""
    folder: Path = state.config_store.path.parent
    return bool(getattr(state.orchestrator, "locked_by", "")) or equipment.test_starting(state) or any((folder / f).is_file() for f in BORROWED)


def gone() -> None:
    """The unit was unplugged or switched off."""
    WATCH.new = True


async def before_sound(state) -> None:
    """Before the players start: the unit just appeared, so nothing may play until it has been looked at."""
    end = asyncio.get_running_loop().time() + START_WAIT_S
    try:
        while (res := await WATCH.run_once(state)) is not None and res.get("soon") and res["driver"] and asyncio.get_running_loop().time() < end:
            await asyncio.sleep(1.0)
    except Exception:
        logger.exception("[interface] the check before the start failed")


async def run(state) -> None:
    """Look at the chosen interval, and at once when the unit comes back."""
    waited, there = 0.0, None
    while True:
        await asyncio.sleep(5)
        waited += 5
        try:
            cfg = state.config_store.get()
            was, there = there, await asyncio.to_thread(watched, cfg) is not None
            if not there:
                WATCH.new = True
            due = was != there or (WATCH.result is not None and WATCH.result.get("soon"))
            if due or waited >= cfg.interface_watch.interval_s:
                waited = 0.0
                await WATCH.run_once(state)
        except Exception:
            logger.exception("[interface] check failed")


async def load_snapshot(state, card: int, name: str, folder: Path) -> dict:
    """Load a snapshot into the unit, with Hydra's sound held and the watchers waiting."""
    if borrowed(state):
        return {"ok": False, "error": "A test or measurement is using the interface. Finish it first."}
    cfg: HydraConfig = state.config_store.get()
    volume = state.volume_controller
    async with WATCH.lock, equipment.MONITOR.lock:
        await volume.begin_change(cfg.audio, cfg.volume)
        try:
            return await asyncio.to_thread(fr.load_focusrite_snapshot, card, name, folder)
        finally:
            cur: HydraConfig = state.config_store.get()
            await volume.end_change(cur.audio, cur.volume)
