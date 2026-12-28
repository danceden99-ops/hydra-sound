"""Guided sweeps on the page REW Sweeps: one sweep after the other, with the right outputs playing.

For each step Hydra labels the next sweep and mutes what must be silent. When the sweep arrives from REW it
goes on to the next step; at the end everything plays as before. It only ever mutes: an output that the user
had muted stays muted. What it muted is in a file from before the first change until it is back, for a crash
or a power cut. The user still presses Start in REW for every sweep.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.audio import rew_link
from app.config import ConfigStore, HydraConfig
from app.system.safe_file import read_dict, write_safely

logger = logging.getLogger(__name__)

FILE = "rew_guide.json"
IDLE_S = 45 * 60.0  # without a sweep


def _file(folder: Path) -> Path:
    return folder / FILE


def _subs(cfg: HydraConfig) -> list:
    """Subwoofer outputs that play left and right apart (the ones to join REW's sweeps with), else all."""
    subs = rew_link._front_subs(cfg)
    return [b for b in subs if not b.mono and not b.lfe] or subs


def _silent(cfg: HydraConfig, speaker: str) -> list[str]:
    """Outputs that must not play. A tweeter plays REW's timing chirp, so it is never one of them."""
    if not cfg.multichannel.enabled or speaker.endswith("_subs"):
        return []
    out = []
    for b in cfg.outputs:
        if b.crossover_role == "tweeter":
            continue
        sub = b.crossover_role == "subwoofer"
        keep = b.id == speaker.split(":")[1] if speaker.startswith("sub:") else not sub if speaker.endswith("_main") else False
        if not keep:
            out.append(b.id)
    return out


def sets(cfg: HydraConfig) -> list[dict[str, Any]]:
    """The lists of sweeps that this system can use."""
    has_rear, multi = rew_link._has_rear(cfg), cfg.multichannel.enabled
    out = []
    subs = _subs(cfg)
    if multi and subs:
        sub = subs[0]
        steps = [("left_main", False), ("right_main", False), (f"sub:{sub.id}:left", False), (f"sub:{sub.id}:right", False)]
        out.append({"id": "mains", "name": "Main speakers, for Subwoofer Tuning and MIMO-EQ", "text": f"The four sweeps for one place of the microphone. Subwoofer Tuning needs the first three, MIMO-EQ also the {sub.name} on the right. In REW: 15 to 300 Hz.", "steps": steps})
    if has_rear:
        out.append({"id": "dba", "name": "Bass array, for the DBA Wizard", "text": "Both sides without the rear sub, then the rear sub alone. In REW: 15 to 300 Hz.", "steps": [("left_subs", False), ("right_subs", False), ("rear", True)]})
    out.append({"id": "room", "name": "Everything, for Room EQ", "text": "Both sides with all subs, as music plays. Room EQ off. In REW: 15 Hz to 3 kHz.", "steps": [("left_subs", True if has_rear else None), ("right_subs", True if has_rear else None)]})
    if not multi:  # without separate outputs Hydra can only mute the rear sub
        out = [s for s in out if s["id"] != "mains"]
    names = rew_link.speakers(cfg)
    for s in out:
        s["steps"] = [{"speaker": sp, "name": names[sp], "dba": dba, "mute": _silent(cfg, sp)} for sp, dba in s["steps"] if sp in names]
    return out


class Guide:
    def __init__(self, state, link: rew_link.RewLink) -> None:
        self.state = state
        self.link = link
        self.path = _file(link.home)
        self.data: dict[str, Any] | None = None
        self.note = ""  # why it waits, or how it ended
        self.busy = False

    @property
    def _cfg(self) -> HydraConfig:
        return self.state.config_store.get()

    def _steps(self) -> list[dict]:
        wanted = next((s for s in sets(self._cfg) if self.data and s["id"] == self.data["set"]), None)
        return wanted["steps"] if wanted else []

    def _write(self) -> None:
        if self.data is not None:
            write_safely(self.path, json.dumps(self.data, indent=1))
        self.link.revision += 1

    # ---------------------------------------------------------------- what the user does

    async def start(self, set_id: str, mute: bool = True) -> None:
        if self.data is not None:
            await self.stop()
        cfg = self._cfg
        wanted = next((s for s in sets(cfg) if s["id"] == set_id), None)
        if wanted is None or not wanted["steps"]:
            raise ValueError("This system has no such list of sweeps.")
        if not self.link.enabled:
            raise ValueError("Switch on Follow REW first.")
        if locked := getattr(self.state.orchestrator, "locked_by", ""):
            raise ValueError(locked)
        self.data = {"set": set_id, "name": wanted["name"], "i": 0, "mute": mute, "muted": [], "rear": False, "taken": {}, "used": time.time()}
        self.note = ""
        logger.info("REW guide: %s, %d sweeps%s", wanted["name"], len(wanted["steps"]), "" if mute else ", muting by hand")
        await self._go(0)

    async def again(self) -> None:
        if self.data is None:
            raise ValueError("No list is open.")
        self.note = ""
        await self._go(max(0, self.data["i"] - 1))

    async def skip(self) -> None:
        if self.data is None:
            raise ValueError("No list is open.")
        self.note = ""
        await self._go(self.data["i"] + 1)

    async def stop(self, why: str = "Stopped.") -> None:
        if self.data is None:
            return
        await self._play([], None)
        self._forget(why)

    def _forget(self, why: str) -> None:
        logger.info("REW guide: %s The outputs play as before.", why)
        self.data, self.note = None, f"{why} The outputs play as before."
        self.path.unlink(missing_ok=True)
        self.link.next = {**self.link.next, "speaker": "", "speaker_at": None, "dba": None, "fir": None}
        self.link.revision += 1

    # ---------------------------------------------------------------- the steps

    async def _go(self, i: int) -> None:
        steps = self._steps()
        if i >= len(steps):
            await self.stop("All sweeps of this list are done.")
            return
        step = steps[i]
        self.data["i"], self.data["used"] = i, time.time()
        n = self.link.next
        self.link.set_next(step["speaker"], n["position"], n["place"], step["dba"], False if self.data["set"] == "room" else None, n["mic"])
        await self._play(step["mute"], None if step["dba"] is None else not step["dba"])

    async def _play(self, mute: list[str], rear_muted: bool | None) -> None:
        """Mute these outputs, and give back those that this list muted and that may play again."""
        data = self.data
        if not data["mute"]:
            self._write()
            return
        cfg = self._cfg
        ours = set(data["muted"])
        add = [b for b in cfg.outputs if b.id in mute and not b.muted] if cfg.multichannel.enabled else []
        back = [b for b in cfg.outputs if b.id in ours and b.id not in mute]
        rear_add = bool(rear_muted) and rew_link._has_rear(cfg) and not cfg.dba.rear_muted
        rear_back = data["rear"] and not rear_muted
        data["muted"], data["rear"] = sorted(ours | {b.id for b in add}), data["rear"] or rear_add
        self._write()  # before the change: after a crash these are the ones to give back
        self.busy = True
        try:
            for b in add:
                b.muted = True
            for b in back:
                b.muted = False
            if add or back:
                self.state.config_store.save(cfg)
                await self.state.profile_switcher.apply_live_fields("guided REW sweeps")
            if rear_add or rear_back:
                await self._mute_rear(bool(rear_add))
        finally:
            self.busy = False
        data["muted"] = sorted((ours | {b.id for b in add}) - {b.id for b in back})
        data["rear"] = data["rear"] and not rear_back
        if add or back or rear_add or rear_back:
            names = {b.id: b.name for b in self._cfg.outputs}
            logger.info("REW guide: muted now: %s", ", ".join([*(names.get(i, i) for i in data["muted"]), *(["rear sub"] if data["rear"] else [])]) or "nothing")
        self._write()

    async def _mute_rear(self, muted: bool) -> None:
        from app.api import routes

        res = await routes.nudge_dba_params(routes.DBANudgeRequest(rear_muted=muted), SimpleNamespace(app=SimpleNamespace(state=self.state)))
        slave = res.get("slave") or {}
        if slave.get("ok") is False:
            self.note = f"The rear box did not answer ({slave.get('error')}). Switch its amplifier {'off' if muted else 'on'} yourself."
            logger.warning("REW guide: %s", self.note)

    # ---------------------------------------------------------------- from the link

    async def arrived(self, uuids: list[str]) -> None:
        """New sweeps from REW."""
        if self.data is None or self.busy:
            return
        steps, i = self._steps(), self.data["i"]
        if i >= len(steps):
            return
        if len(uuids) != 1:
            self.note = "Several sweeps arrived at once. Say in the list below what each one is, then go on."
            self.link.revision += 1
            return
        entry = self.link.sweeps.get(uuids[0], {})
        if entry.get("speaker") != steps[i]["speaker"]:
            self.note = "The last sweep was labelled as another speaker, so this step is still open."
            self.link.revision += 1
            return
        bad = [n["text"] for n in rew_link.check_sweep(entry, entry["speaker"], rew_link.suggest("", self._cfg), {}) if n["level"] == "bad"]
        if bad:
            self.note = f"This sweep cannot be used: {bad[0]} Take it again."
            self.link.set_next(steps[i]["speaker"], self.link.next["position"], self.link.next["place"], steps[i]["dba"], None, self.link.next["mic"])
            return
        self.note = ""
        self.data["taken"][steps[i]["speaker"]] = uuids[0]
        await self._go(i + 1)

    async def tick(self) -> None:
        if self.data is not None and time.time() - self.data["used"] > IDLE_S:
            await self.stop("No sweep for 45 minutes.")

    def view(self) -> dict[str, Any]:
        cfg = self._cfg
        out: dict[str, Any] = {"sets": [{k: s[k] for k in ("id", "name", "text")} | {"steps": [x["name"] for x in s["steps"]]} for s in sets(cfg)], "can_mute": cfg.multichannel.enabled or rew_link._has_rear(cfg), "note": self.note, "active": None}
        if self.data is not None:
            names = {b.id: b.name for b in cfg.outputs}
            steps = self._steps()
            out["active"] = {
                "name": self.data["name"],
                "i": self.data["i"],
                "busy": self.busy,
                "mute": self.data["mute"],
                "muted": [*(names.get(i, i) for i in self.data["muted"]), *(["Rear sub"] if self.data["rear"] else [])],
                "steps": [
                    {"name": s["name"], "taken": s["speaker"] in self.data["taken"], "silent": [*(names.get(i, i) for i in s["mute"]), *(["Rear sub"] if s["dba"] is False and rew_link._has_rear(cfg) else [])]}
                    for s in steps
                ],
            }
        return out


# ------------------------------------------------------------------ the mutes never outlive the list


def _unmute(cfg: HydraConfig, saved: dict[str, Any]) -> list[str]:
    ids = {str(x) for x in saved.get("muted") or []}
    back = [b for b in cfg.outputs if b.id in ids and b.muted]
    for b in back:
        b.muted = False
    names = [b.name for b in back]
    if saved.get("rear") and cfg.dba.rear_muted:
        cfg.dba.rear_muted = False
        names.append("rear sub")
    return names


def recover(store: ConfigStore) -> None:
    """At startup, before anything plays: a list of sweeps was open when Hydra stopped."""
    path = _file(store.path.parent)
    saved = read_dict(path)
    if saved is None:
        path.unlink(missing_ok=True)
        return
    cfg = store.get()
    names = _unmute(cfg, saved)
    store.save(cfg)
    path.unlink(missing_ok=True)
    logger.warning("REW guide: Hydra stopped during a list of sweeps; not muted any more: %s", ", ".join(names) or "nothing")


def let_go(state) -> None:
    """The DSP profile is about to change, which stores the mutes with the old one: take them off first.
    The switch itself then puts the sound together again."""
    link = getattr(state, "rew_link", None)
    guide = link.guide if link is not None else None
    if guide is None or guide.data is None:
        return
    _unmute(state.config_store.get(), guide.data)
    guide._forget("Stopped, because the DSP profile changed.")
