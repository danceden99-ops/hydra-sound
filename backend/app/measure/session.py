"""One subwoofer tuning session: the steps on the page, from holding the music to giving it back.

Hydra's saved settings are only changed by Apply and Undo. Everything else a session touches (the
16i16's microphone input and recording channels, what was playing, the rear sub's running
settings) is put back at the end, by STOP plus "Resume music", or at the next start after a crash.

While a session is open no player, line input or profile switch can start sound
(``orchestrator.locked_by``), and only the session talks to the rear box (``dba_discovery.hold_rear``).
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from app.audio import interfaces, mimo_play, rew_link, room_plan
from app.audio import multichannel as mc_mod
from app.audio import profiles as dsp_profiles
from app.audio.dba_optimizer import Impulse, check_timing, decode_impulse
from app.audio.eq import _write_float32_wav, default_impulses_dir
from app.config import CrossoverFilter, EQBand, HydraConfig, MimoConfig, MimoFilter
from app.measure import mic as mics
from app.measure import mimo, mimo_job
from app.measure import optimizer as opt
from app.measure import plan as plans
from app.measure import sweep as sw
from app.measure.mic import Calibration, Microphone
from app.measure.plan import REAR
from app.measure.rig import Halted, Rig, Watch
from app.network import dba_discovery
from app.system.confidence import AudioHold
from app.system.safe_file import write_safely

logger = logging.getLogger(__name__)

SETTINGS, SWEEPS, REAR_FILE = "measure_settings.json", "measure_sweeps.npz", "measure_rear.json"
MIMO_FILE = "measure_mimo.npz"  # the filters that were found and not switched on yet
BACKEND = Path(__file__).resolve().parents[2]
MIMO_CHECK_HZ = (22.0, 80.0)  # where all subs play together with the filters
# The word a REW sweep's name starts with, for each microphone place. The first one is the one to type.
REW_PLACES = {
    "seat": ("seat", "main seat", "mlp"), "left": ("left",), "right": ("right",), "second": ("second", "second seat"), "front": ("front",), "back": ("back",),
    "up": ("up", "higher"), "down": ("down", "lower"), "sofa_left": ("sofa left",), "sofa_right": ("sofa right",),
}  # fmt: skip
LFE_PORTS = {j.id for i in interfaces.CATALOG for j in i.inputs if j.lfe}
# Every place the microphone can be. The later ones are for MIMO-EQ, which needs more of them; Subwoofer
# Tuning itself never counts them.
POSITIONS = ("seat", "left", "right", "second", "check", "front", "back", "up", "down", "sofa_left", "sofa_right")
MUSIC_CLOUD = ("seat", "left", "right", "front", "back", "up", "down")  # all around one listener
MOVIE_CLOUD = ("seat", "second", "sofa_left", "sofa_right")  # along the sofa
AROUND = ("seat", "left", "right")  # one listener: the main seat counts double, the places beside it once
TWO_SEATS = ("seat", "second")  # two listeners who count the same
POSITION_NAMES = {
    "seat": "main seat", "left": "a little to the left", "right": "a little to the right", "second": "second seat", "check": "check seat",
    "front": "a little to the front", "back": "a little to the back", "up": "a little higher", "down": "a little lower", "sofa_left": "left end of the sofa", "sofa_right": "right end of the sofa",
}  # fmt: skip
TARGET_SPL = 75.0
LIMIT_SPL = 90.0
LOWEST_SPL = 60.0
START_DRIVE, STEP_DB, LAST_DRIVE = -60.0, 6.0, -24.0
PAGE_GONE_S = 15.0
IDLE_S = 30 * 60.0
REAR_SETTLE_S = 5.0
NOISE_LIMIT_S = 5 * 60.0  # noise that nobody touches any more
JOB_LIMIT_S = 15 * 60.0  # all sweeps of one position take about 5 minutes
PATH_CHECK_S = 5  # how often the routing inside the interface is looked at while something plays
SUSPICIOUS_DB, IMPOSSIBLE_DB = 6.0, 10.0  # the user's meter against the microphone's own file
LFE_WIDE_HZ = 100.0  # an LFE low-pass from here up leaves the range to 80 Hz alone
MAINS_RANGE_HZ = (20.5, 200.0)  # what a REW sweep of a main speaker must cover at least
OLD_TOP_HZ = 200.0  # where Hydra's own sweeps ended up to v8.3
JOIN_OK_MS, JOIN_MAX_MS = 0.2, 1.0  # timing left over after joining REW's sweeps with Hydra's
TWO_JOINS_MS = 0.1  # two subs measured both ways must give the same delay
QUIETEST_ROOM = 20.0  # dB C; no room and no measurement microphone is quieter
LOUDER_DB = 1.0  # a change of everything's loudness that the user has to agree to
KEEP_UNDO = 5
MAX_SPOTS = 4  # other positions of one sub that can be compared
SPOT_CLEARLY = 0.3  # points a position must gain to be worth moving the sub
KEEP_CUTS = 30
PAIR_DB = 1.0  # left and right of a pair should be this close
ROOM_ABOVE_DB, FAR_ABOVE_DB = 3.0, 15.0  # how much louder than the anchor another sub should be able to play
NOT_BETTER = "At places that were left out of the search, these filters are not better than your normal tuning. So Hydra does not offer them. Try another delay of the main speakers, more places, or stay with the normal tuning."
FLASH = "Subwoofer tuning"
OPEN = "Subwoofer Tuning is open. Press Resume music there first."
SUB_FIELDS = ("polarity_inverted", "left_delay_ms", "right_delay_ms", "cuts")  # shared by the profiles, or a profile's own
EQ_FIELDS = ("enabled", "low_cut", "bands")  # the speaker's: the same in every profile
REAR_FIELDS = ("rear_delay_ms", "absorption_trim_db", "polarity_inverted", "peq_bands")


class Refused(ValueError):
    """The request cannot be done now; the text says why."""


def _now() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def _band_key(b) -> tuple:
    return (b.type, round(b.freq, 1), round(b.gain, 2), round(b.q, 2), b.channel)


class Session:
    def __init__(self, state, launch=None) -> None:
        self.state = state
        self.folder: Path = state.config_store.path.parent
        self._launch = launch  # tests put a simulated room here
        self.stage = "idle"  # idle | starting | ready | noise | sweeping | stopped | ending
        self.message = ""
        self.error = ""
        self.progress: list[dict] = []
        self.plan: plans.Plan | None = None
        self.rig: Rig | None = None
        self._rigs: list = []  # everything opened and not yet closed, so that STOP can never miss one
        self.mic: Microphone | None = None
        self.hold: AudioHold | None = None
        self.noise: dict | None = None
        self.rear_note = ""
        self._task: asyncio.Task | None = None
        self._watch: asyncio.Task | None = None
        self._seen = self._used = time.monotonic()
        self._turn = self._job_turn = 0  # every stop is a new turn; a step of an older turn may not go on
        self._job = ""
        self._job_began = 0.0
        self.page = ""  # the page that started the sound; when it is gone, the sound ends
        self._rear_lock = asyncio.Lock()
        self._path_seen = 0.0
        self._rig_changed = False  # the rig (or the rear box) has other settings than a sweep needs
        saved = self._load_json(SETTINGS)
        self.settings: dict[str, Any] = {
            "calibration": "", "calibration_name": "", "gain": mics.START_GAIN, "meter_delta_db": None, "target_spl": TARGET_SPL,
            "rew_url": "", "own_cuts": [], "applied": None, "rew_uuids": [], "check": None, "check_softer_db": 0.0, "result": None, "levels": {}, "wiring": "", "history": [], "mimo": None, "spots": None, "mimo_check": None, **saved,
        }  # fmt: skip
        try:
            self.cal = Calibration(self.settings["calibration"])
        except ValueError:
            self.cal = Calibration()
            self.settings.update(calibration="", calibration_name="", meter_delta_db=None)
        self.sweeps: dict[str, dict[str, Impulse]] = {}
        self.mains: dict[str, dict[str, Impulse]] = {}
        self.spots: dict[str, dict[str, Impulse]] = {}  # another position of one sub: its name -> microphone place -> sweep
        self.meta: dict[str, Any] = {}
        self._load_sweeps()
        self.search: dict | None = None  # the search for MIMO-EQ filters that runs now, or how the last one failed
        self._search_task: asyncio.Task | None = None

    # ---------------------------------------------------------------- files
    def _load_json(self, name: str) -> dict:
        try:
            data = json.loads((self.folder / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self) -> None:
        write_safely(self.folder / SETTINGS, json.dumps(self.settings))

    def _save_sweeps(self) -> None:
        arrays: dict[str, Any] = {"meta": np.array(json.dumps(self.meta))}
        for kind, table in (("sub", self.sweeps), ("main", self.mains), ("spot", self.spots)):
            for pos, row in table.items():
                for name, ir in row.items():
                    arrays[f"{kind}|{pos}|{name}"] = ir.data.astype(np.float32)
                    arrays[f"time|{kind}|{pos}|{name}"] = np.array([ir.fs, ir.t0])
        buf = io.BytesIO()
        np.savez_compressed(buf, **arrays)
        write_safely(self.folder / SWEEPS, buf.getvalue())

    def _load_sweeps(self) -> None:
        try:
            with np.load(self.folder / SWEEPS, allow_pickle=False) as z:
                self.meta = json.loads(str(z["meta"]))
                for key in z.files:
                    kind, *rest = key.split("|")
                    if kind in ("sub", "main", "spot"):
                        fs, t0 = z[f"time|{key}"]
                        table = {"sub": self.sweeps, "main": self.mains, "spot": self.spots}[kind]
                        table.setdefault(rest[0], {})[rest[1]] = Impulse(z[key].astype(np.float64), float(fs), float(t0))
        except FileNotFoundError:
            return
        except (OSError, KeyError, ValueError):
            logger.warning("%s: the saved sweeps could not be read", FLASH)
            self.sweeps, self.mains, self.spots, self.meta = {}, {}, {}, {}

    # ---------------------------------------------------------------- settings as the sweeps see them
    @property
    def cfg(self) -> HydraConfig:
        return self.state.config_store.get()

    def _without_own_cuts(self, cfg: HydraConfig) -> HydraConfig:
        """The subs without room cuts (an earlier tuning's), so that a new one starts clean."""
        c = cfg.model_copy(deep=True)
        self._mark_own_cuts(c)
        for b in c.outputs:
            if b.crossover_role == "subwoofer":
                b.speaker_eq.bands = [x for x in b.speaker_eq.bands if not x.room_cut]
        c.dba.peq_bands = [x for x in c.dba.peq_bands if not x.room_cut]
        return c

    def _mark_own_cuts(self, cfg: HydraConfig) -> None:
        """Cuts from v8.1 and earlier, and rear cuts that came back through an older page, carry no mark."""
        own = {_band_key(EQBand.model_validate(b)) for b in self.settings["own_cuts"]}
        if not own:
            return
        rears = [cfg.dba, *(p.dba_rear for p in cfg.profiles.profiles if p.dba_rear is not None)]
        for bands in [*(b.speaker_eq.bands for b in cfg.outputs if b.crossover_role == "subwoofer"), *(r.peq_bands for r in rears)]:
            for x in bands:
                x.room_cut = x.room_cut or (_band_key(x) in own and x.type == "Peaking" and x.gain <= 0)

    def _cuts_in_use(self, cfg: HydraConfig) -> list[dict]:
        """The room cuts that play now. Every sub has the same ones."""
        c = cfg.model_copy(deep=True)
        self._mark_own_cuts(c)
        eq = next((b.speaker_eq for b in c.outputs if b.id == self.meta.get("anchor")), None)
        return [{k: getattr(b, k) for k in ("freq", "gain", "q")} for b in eq.bands if b.room_cut and b.enabled] if eq and eq.enabled else []

    def _low_passes(self, cfg: HydraConfig, lfe: set[str] = frozenset()) -> dict[str, CrossoverFilter]:
        """The low-pass each sub plays with. ``lfe``: outputs that play the LFE channel, with that one's."""
        out = {b.id: CrossoverFilter(enabled=True, order=4, freq=b.lfe_lowpass_hz) if b.id in lfe else b.xo_lowpass for b in cfg.outputs if b.crossover_role == "subwoofer"}
        return out | {REAR: plans.rear_low_pass(cfg.dba)}

    def _low_pass_note(self, cfg: HydraConfig) -> dict:
        return {k: v.model_dump() for k, v in self._low_passes(cfg).items()}

    def _open(self) -> bool:
        """Every saved sweep was made with the low-pass opened, so a change of crossover needs no new ones."""
        at = self.meta.get("settings_at", {})
        return all("low_pass" in at.get(p, {}) for p in self.sweeps)

    def _note_low_pass(self, cfg: HydraConfig) -> None:
        """Sweeps of an older version were made through the crossover in use. Write down which one it was,
        so that they go on counting next to new ones."""
        if not self.sweeps or self._open() or self.meta.get("sound_id") != self._sound_id(cfg):
            return
        at = self.meta.setdefault("settings_at", {})
        for p in self.sweeps:
            at[p] = {"low_pass": {k: v.model_dump() for k, v in self._low_passes(cfg).items()}, "top_hz": OLD_TOP_HZ, **self._measured_at(p)}
        self.meta["sound_id"] = self._sound_id(cfg)

    def top_hz(self, position: str) -> float:
        """How far up this place's sweeps go."""
        return float(self.meta.get("settings_at", {}).get(position, {}).get("top_hz", OLD_TOP_HZ))

    def _crossed(self, position: str, target: str, ir: Impulse, wanted: dict[str, CrossoverFilter]) -> Impulse:
        """A saved sweep, as that sub sounds with the low-pass ``wanted``."""
        key = next(t["bus_id"] or REAR for t in self.meta["targets"] if t["id"] == target)
        then = self.meta.get("settings_at", {}).get(position, {}).get("low_pass", {}).get(key)
        was = CrossoverFilter.model_validate(then) if then else self._low_passes(self.cfg).get(key)
        now = wanted.get(key)
        return ir if was is None or now is None else opt.other_low_pass(ir, was, now, self.top_hz(position))

    def _sound_id(self, cfg: HydraConfig, crossed: bool | None = None) -> str:
        """Changes when something changes that the saved sweeps depend on. ``crossed``: the low-pass is one
        of those things (only for sweeps of older versions)."""
        crossed = not self._open() if crossed is None else crossed
        c = self._without_own_cuts(cfg)
        parts = []
        for b in c.outputs:
            if b.crossover_role == "subwoofer":
                eq = b.speaker_eq
                bands = [x.model_dump(exclude={"room_cut"}) for x in eq.bands if x.enabled] if eq.enabled else []
                parts.append([b.id, b.channel_offset, b.mono, b.xo_highpass.model_dump(), *([b.xo_lowpass.model_dump()] if crossed else []), eq.low_cut.model_dump() if eq.enabled and eq.low_cut.enabled else None, bands])
        d = c.dba
        if d.enabled:
            parts.append(["rear", *([d.lowpass_hz, d.lowpass_slope] if crossed else []), d.subsonic_hpf_enabled, d.subsonic_hpf_hz, [x.model_dump(exclude={"room_cut"}) for x in d.peq_bands if x.enabled]])
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:16]

    # ---------------------------------------------------------------- level
    def full_scale(self) -> float:
        gain = self.mic.gain if self.mic else self.settings["gain"]
        return self.cal.full_scale_spl(gain) + (self.settings["meter_delta_db"] or 0.0)

    def loudness_known(self) -> bool:
        return self.cal.sensitivity is not None or self.settings["meter_delta_db"] is not None

    def _set_limit(self) -> None:
        if self.rig is not None:
            self.rig.limit_dbfs = LIMIT_SPL - self.full_scale()

    # ---------------------------------------------------------------- the rear box
    async def _push_rear(self, **changes) -> dict:
        """Give the rear box settings without saving them here."""
        cfg = self.cfg
        data = {**cfg.dba.model_dump(), **changes}
        res = await dba_discovery.push_slave_command(cfg.dba.paired_slave_ip, 8000, "PUT", dba_discovery.REAR_PROFILE, data, own=True)
        echoed = res.get("dba") if isinstance(res, dict) else None
        if changes.get("rear_muted") and isinstance(echoed, dict) and not echoed.get("rear_muted"):
            raise RuntimeError("the rear box cannot mute; update it")
        return echoed or {}

    async def _rear_bare(self, cfg: HydraConfig) -> None:
        bare = self._without_own_cuts(cfg)
        async with self._rear_lock:
            await self._push_rear(rear_muted=False, peq_bands=[b.model_dump() for b in bare.dba.peq_bands], lowpass_hz=plans.WIDE_REAR_HZ, lowpass_slope=plans.WIDE_REAR_SLOPE)

    async def _mute_rear(self) -> None:
        async with self._rear_lock:  # never after the settings were given back
            if self.stage != "stopped" or not self._has_rear:
                return
            try:
                await self._push_rear(rear_muted=True)
            except Exception as exc:
                self.rear_note = f"The rear sub gets no more sound, but it could not be muted ({exc})."
                logger.warning("%s: %s", FLASH, self.rear_note)

    @property
    def _has_rear(self) -> bool:
        return self.plan is not None and any(t.id == REAR for t in self.plan.targets)

    async def _rear_back(self) -> None:
        """The saved settings, also when somebody changed them while the session was open."""
        cfg = self.cfg
        missed = dba_discovery.rear_missed and cfg.dba.paired_slave_ip and cfg.system.node_role == "master"
        if not ((self.folder / REAR_FILE).is_file() or missed):
            return
        async with self._rear_lock:
            await self._push_rear()
        (self.folder / REAR_FILE).unlink(missing_ok=True)

    # ---------------------------------------------------------------- what the page shows
    def label(self, target: str) -> str:
        labels = {t["id"]: t["label"] for t in self.meta.get("targets", [])}
        if self.plan:
            labels |= {t.id: t.label for t in self.plan.targets}
        return labels.get(target, target)

    def view(self, page: bool | str = True) -> dict[str, Any]:
        """``page``: which open page asks. Only the one that started the sound keeps it going."""
        if page is True or page == self.page:
            self._seen = time.monotonic()
        cfg = self.cfg
        rig = self.rig if self.rig is not None and self.rig.alive else None
        gain = self.mic.gain if self.mic else self.settings["gain"]
        out: dict[str, Any] = {
            "stage": self.stage, "message": self.message, "error": self.error, "progress": self.progress,
            "problems": plans.problems(cfg) if self.stage == "idle" else [],
            "running": self.stage in ("starting", "sweeping", "noise", "ending"),
            "holding": self.hold is not None,
            "wiring_heard": self.settings["wiring"] == plans.wiring_id(cfg), "no_low_cut": plans.without_low_cut(cfg) if self.stage == "idle" else [],
            "max_drive_db": round(plans.max_drive_db(cfg), 1),
            "rear_note": self.rear_note,
            "microphone": {
                "gain": gain, "min": mics.GAIN_RANGE[0], "max": mics.GAIN_RANGE[1], "file": self.settings["calibration_name"], "sensitivity": self.cal.sensitivity,
                "meter_delta_db": self.settings["meter_delta_db"], "full_scale_spl": round(self.full_scale(), 1), "loudness_known": self.loudness_known(),
            },
            "target_spl": self.settings["target_spl"], "limit_spl": LIMIT_SPL,
            "targets": [{"id": t.id, "label": t.label} for t in self.plan.targets] if self.plan else self.meta.get("targets", []),
            "noise": self.noise, "anchor": self.plan.anchor if self.plan else self.meta.get("anchor"),
            "positions": [{"id": p, "label": POSITION_NAMES[p], "done": p in self.sweeps, "cloud": [name for name, places in (("music", MUSIC_CLOUD), ("movies", MOVIE_CLOUD)) if p in places], "top_hz": self.top_hz(p) if p in self.sweeps else None, "sweeps": self._sweep_view(p), "place": self.place_of(p)} for p in POSITIONS],
            "room": room_plan.revision(self.folder),
            "saved_at": self.meta.get("saved_at"), "match": self.match_view(),
            "stale": bool(self.sweeps) and self.meta.get("sound_id") != self._sound_id(cfg),
            "mains": sorted(self.mains), "mains_old": [p for p in self.mains if not self._mains_fit(cfg, p)], "mains_before_sweeps": [p for p in self.mains if self.meta.get("mains_at", {}).get(p, {}).get("older")], "bridge": self.meta.get("bridge"),
            "result": self.settings["result"], "applied": self.settings["applied"], "can_undo": bool(self.settings["history"]), "undo_steps": len(self.settings["history"]), "apply_problem": self.apply_problem(), "check": self.settings["check"],
            "mimo": self.mimo_view(cfg), "rew_names": self.rew_names(), "spots": self.spots_view(),
            "rew_url": self.settings["rew_url"], "rew_sent": len(self.settings["rew_uuids"]),
            "profiles": [{"id": p.id, "name": p.name, "active": p.id == cfg.profiles.active_id, "music": p.id == cfg.profiles.default_id, "own_subs": p.own_subs} for p in cfg.profiles.profiles] if cfg.profiles.enabled else [],
            "main_speakers": [b.name for b in cfg.outputs if b.crossover_role not in ("subwoofer",)],
        }  # fmt: skip
        if rig is not None:
            heard = rig.recent()
            peak = 20 * math.log10(float(np.abs(heard).max()) + 1e-10)
            spl = mics.meter_c(heard, self.plan.rate, self.cal) + self.full_scale()
            advice = mics.gain_advice(peak, gain) if self.stage == "noise" else None
            if advice and advice["state"] == "warn" and peak < -30 and self.loudness_known() and spl < 68:
                advice = {"state": "warn", "text": "The noise is still quiet. Press Louder first.", "gain": None}
            out["meter"] = {
                "peak_dbfs": round(peak, 1),
                "spl_c": round(spl, 1),
                "advice": advice,
            }
        return out

    def _sweep_view(self, pos: str) -> list[dict]:
        return [{"id": t, "label": self.label(t), **self.meta.get("quality", {}).get(f"{pos}|{t}", {})} for t in self.sweeps.get(pos, {})]

    def _drive(self, position: str, target: str) -> float:
        """The level a sweep was played at."""
        own = self.meta.get("quality", {}).get(f"{position}|{target}", {})
        return own.get("level_db", self.meta.get("level_db", {}).get(target, -20.0))

    def curves(self) -> dict[str, Any]:
        """Each sub at each position, dB SPL at the sweep level, for the graph."""
        out: dict[str, Any] = {"freqs_hz": [], "lines": []}
        played = self._low_passes(self.cfg)  # shown as the subs play, crossover included
        for pos, row in self.sweeps.items():
            for t, ir in row.items():
                freqs, db = sw.curve(self._crossed(pos, t, ir, played))
                db = [v if f <= self.top_hz(pos) else None for f, v in zip(freqs, db, strict=True)]
                level = 94.0 + self._drive(pos, t)
                out["freqs_hz"] = freqs
                out["lines"].append({"position": pos, "id": t, "label": self.label(t), "db": [None if v is None else round(v + level, 1) for v in db]})
        return out

    # ---------------------------------------------------------------- one job at a time
    def _busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def _run(self, stage: str, job, name: str = "") -> None:
        if self._busy():
            job.close()
            raise Refused("Something is still running. Press STOP first.")
        if self._searching():
            job.close()
            raise Refused("Hydra is still searching MIMO-EQ filters. Wait until it is done, or press Cancel there.")
        self.stage, self.error, self._job = stage, "", name or stage
        self._used = self._seen = self._job_began = time.monotonic()
        self._job_turn = self._turn
        self._task = asyncio.create_task(self._guarded(job))

    def _go_on(self) -> None:
        """Called before every step that could make a sound."""
        if self._turn != self._job_turn:
            raise Halted("Stopped by you.")

    async def _guarded(self, job) -> None:
        try:
            await job
            if self._turn == self._job_turn and self.stage not in ("stopped", "idle"):
                self.stage = "ready"
        except Halted as exc:
            if self._turn == self._job_turn:  # else whoever stopped it does the rest
                await self._stopped(self._too_loud(str(exc)))
        except Exception as exc:
            if self._turn == self._job_turn:
                logger.exception("%s failed", FLASH)
                await self._stopped(str(exc) or type(exc).__name__)
            else:
                logger.info("%s: the step that was stopped ended with: %s", FLASH, exc)

    def _too_loud(self, why: str) -> str:
        """After the loudness stop the next try is quieter."""
        if "too loud" not in why:
            return why
        if self._job == "check":
            self.settings["check_softer_db"] += 5.0
            why += " All subs add up at some frequency. The next check is 5 dB quieter: press Start again."
        elif self._job == "sweeping" and self.settings["target_spl"] > LOWEST_SPL:
            self.settings["target_spl"] = max(LOWEST_SPL, self.settings["target_spl"] - 5)
            why += f" A room resonance probably did that. The next sweeps are quieter ({self.settings['target_spl']:.0f} dB): press Start again."
        else:
            return why
        try:
            self._save()
        except OSError:
            logger.warning("%s: the settings could not be saved", FLASH, exc_info=True)
        return why

    def _halt(self, why: str = "") -> None:
        """Every sound of this session ends now, and no step that is under way can start another."""
        self._turn += 1
        for rig in list(self._rigs):
            rig.kill(why)

    async def _close_rigs(self) -> None:
        self.rig = None
        for rig in list(self._rigs):
            await asyncio.to_thread(rig.close)
            if rig in self._rigs:
                self._rigs.remove(rig)

    async def _stopped(self, why: str) -> None:
        """Silence, everywhere. The music stays off until the user asks for it."""
        self._halt(why)
        self.rig = None
        self.noise, self.error = None, why
        if self.hold is None:
            self.stage = "idle"
            return
        self.stage = "stopped"
        await self._mute_rear()
        await self._close_rigs()

    async def stop(self, why: str = "Stopped by you.") -> None:
        """The STOP button. The sound ends before anything else is done."""
        self._halt(why)
        if self.stage in ("idle", "stopped", "ending"):
            return
        await self._stopped(why)
        if self._busy() and self._task is not asyncio.current_task():
            await asyncio.wait([self._task], timeout=15)
        await self._close_rigs()
        if self.hold is not None and self.stage != "ending":
            self.stage, self.error, self.noise = "stopped", why, None
        logger.info("%s: %s", FLASH, why)

    # ---------------------------------------------------------------- start and end
    def _other_test(self) -> str:
        for name in ("confidence_runner", "latency_test"):
            other = getattr(self.state, name, None)
            if other is not None and other.running:
                return "Another test is running. Wait for it, or stop it."
        return ""

    def start(self, heard: bool = False) -> None:
        """``heard``: the user says that every output plays on its own speaker."""
        cfg = self.cfg
        if self.hold is not None and self.stage != "stopped":
            raise Refused("The session is already open.")
        from app import calibration as cal

        if any(e["key"].startswith("dba.") for e in cal.store_for(self.state.config_store.path).ledger()):
            raise Refused("The rear sub's settings are temporarily changed. Put them back on the Calibration Plan page first.")
        if why := self._other_test() or next(iter(plans.problems(cfg)), ""):
            raise Refused(why)
        wiring = plans.wiring_id(cfg)
        if self.settings["wiring"] != wiring:
            if not heard:
                raise Refused("First listen to every output with Calibrate, Test Signals, one amplifier at a time. Hydra cannot see a swapped cable, and would send the sweeps to a woofer or tweeter.")
            self.settings["wiring"] = wiring
            self._save()
        self._run("starting", self._begin())

    async def _begin(self) -> None:
        self.progress, self.rear_note = [], ""
        self.message = "Checking the interface"
        self.plan = plans.make(self.cfg)
        if wrong := await asyncio.to_thread(plans.check_wiring, self.plan):
            raise RuntimeError(wrong[0])
        self._go_on()
        if self.hold is None:
            self.message = "Pausing the music"
            self.hold = AudioHold(self.state, "subwoofer tuning", lock=OPEN)
            dba_discovery.hold_rear(OPEN)
            await self.hold.hold()
        if self._watch is None or self._watch.done():
            self._watch = asyncio.create_task(self._watcher())
        self._go_on()
        cfg = self.cfg  # leaving a line input can have switched the profile
        self.plan = plans.make(cfg)
        if self._has_rear and not cfg.dba.paired_slave_ip:
            self._drop_rear("The rear box is not paired, so only the other subs are measured.")
        if self._has_rear:
            self.message = "Asking the rear sub"
            write_safely(self.folder / REAR_FILE, "{}")
            try:
                await self._rear_bare(cfg)
            except Exception as exc:
                logger.warning("%s: rear box: %s", FLASH, exc)
                self._drop_rear("The rear box does not answer, so only the other subs are measured.")
        self._go_on()
        self.message = "Setting up the microphone input"
        self.mic = Microphone(self.plan.device, self.folder)
        await asyncio.to_thread(self.mic.set_up, self.plan.record)
        self._go_on()
        self.message = "Checking the guard of the main speakers"
        await self._with_rig(Watch(self.plan, self._launch), lambda w: w.run(), keep=False)
        self.message = "Setting up the microphone input"
        await asyncio.to_thread(self.mic.power)
        await asyncio.to_thread(self.mic.set_gain, self.settings["gain"])
        await self._open_rig()
        self._rig_changed = False
        self.message = "Ready. Nothing is playing."

    def _drop_rear(self, note: str) -> None:
        self.rear_note = note
        self.plan.targets = [t for t in self.plan.targets if t.id != REAR]

    async def _with_rig(self, rig, work, keep: bool = True):
        """Open one player and recorder. It is on the list before it can make a sound, and leaves the
        list only when it is closed."""
        self._go_on()
        self._rigs.append(rig)
        done = False
        try:
            await asyncio.to_thread(work, rig)
            self._go_on()
            done = True
        finally:
            if not (done and keep):
                rig.kill()
                await asyncio.to_thread(rig.close)
                if rig in self._rigs:
                    self._rigs.remove(rig)
                if self.rig is rig:
                    self.rig = None

    def _same_outputs(self) -> bool:
        """The plan was made at Start. An output that got other channels since then must not be played."""
        now = plans.make(self.cfg)
        ids = {t.id for t in self.plan.targets}
        now.targets = [t for t in now.targets if t.id in ids]
        return now == self.plan

    async def _open_rig(self, as_set: bool = False, filtered: HydraConfig | None = None) -> None:
        """``filtered``: settings whose MIMO-EQ filters are in the test setup too."""
        self._go_on()
        old, self.rig = self.rig, None
        if old is not None:
            old.kill()
        await self._close_rigs()
        self._go_on()
        if not await asyncio.to_thread(self._same_outputs):
            raise RuntimeError("The outputs were changed after Start. Press Start again.")
        self.message = "Silent check of every output"
        cfg = self.cfg if as_set else self._without_own_cuts(self.cfg)
        self._go_on()
        rig = self.rig = Rig(self.plan, filtered or cfg, self.folder, as_set, self._launch, mimo=filtered is not None)
        self._set_limit()

        def work(r: Rig) -> None:
            r.open()
            r.quiet(REAR_SETTLE_S if self._has_rear else 0.5)
            r.self_test()

        await self._with_rig(rig, work)

    async def end(self) -> None:
        """Resume music: microphone input off, rear sub and playback as before."""
        if self.stage in ("idle", "ending"):
            return
        if self._busy():
            await self.stop()
        self.stage, self.message, self.error = "ending", "Putting everything back", ""
        self._halt()
        if self._busy():  # it still has the controls in its hands
            await asyncio.wait([self._task], timeout=15)
        problems = await self._controls_back()
        try:
            await self._rear_back()
        except Exception as exc:
            problems.append(f"The rear box did not take its settings back ({exc}). Press Unmute on the DBA page.")
        dba_discovery.hold_rear("")
        if self.hold is not None:
            await self.hold.release()
            self.hold = None
        self.stage, self.noise = "idle", None
        self.message = "The music is back."
        self.error = " ".join(problems)
        for p in problems:
            logger.warning("%s: %s", FLASH, p)
        logger.info("%s: session ended", FLASH)

    async def _controls_back(self) -> list[str]:
        problems = []
        await self._close_rigs()
        if self.mic is not None:
            try:
                if note := await asyncio.to_thread(self.mic.restore):
                    problems.append(note)
            except Exception as exc:
                problems.append(str(exc))
            self.mic = None
        return problems

    async def _watcher(self) -> None:
        while self.hold is not None:
            await asyncio.sleep(1)
            try:
                await self._look()
            except Exception:
                logger.exception("%s: the watcher failed once", FLASH)

    async def _look(self) -> None:
        """Once a second: is somebody there, and is everything still as it was when the sound started?"""
        now = time.monotonic()
        playing = self.stage in ("noise", "sweeping")
        if playing and now - self._seen > PAGE_GONE_S:
            await self.stop("Stopped, because the page was closed or lost its connection.")
        elif self.stage == "noise" and self.rig is not None and not self.rig.alive:
            await self._stopped(self._too_loud(self.rig.reason or "The sound stopped."))
        elif self.stage == "noise" and now - self._used > NOISE_LIMIT_S:
            self.set_noise(None)
            self.message = "The noise was switched off after 5 minutes. Nothing is playing."
        elif self.stage == "sweeping" and now - self._job_began > JOB_LIMIT_S:
            await self.stop("Stopped, because this step took far too long.")
        elif playing and self.mic is not None:
            turn, full = self._turn, now - self._path_seen > PATH_CHECK_S
            why = await asyncio.to_thread(self._path_problem, full)
            if why and turn == self._turn and self.stage in ("noise", "sweeping"):
                await self.stop(why)
        elif self.stage in ("ready", "stopped") and self.mic is not None and now - self._used > IDLE_S:
            logger.info("%s: not used for 30 minutes", FLASH)
            await self.stop("Not used for 30 minutes.")
            problems = await self._controls_back()
            self.error = " ".join(["Not used for 30 minutes, so the microphone input was switched off. The music stays off until you press Resume music.", *problems])

    def _path_problem(self, full: bool = True) -> str:
        """Is the gain as set, and does each jack and each recording channel still carry its own signal?"""
        mic, plan = self.mic, self.plan
        try:
            mic.check()
            if full:
                self._path_seen = time.monotonic()
                return mic.moved(plan.record) or next(iter(plans.check_wiring(plan)), "")
        except RuntimeError as exc:
            return str(exc)
        return ""

    def _check_path(self) -> None:
        if why := self._path_problem():
            raise Halted(why)

    async def shutdown(self) -> None:
        self._halt("Hydra Sound is closing.")
        await self.mimo_cancel()
        if self.hold is not None:
            await self.end()

    # ---------------------------------------------------------------- microphone and loudness
    def _need(self, *stages: str) -> None:
        self._used = time.monotonic()
        if self.stage not in stages or self.rig is None or not self.rig.alive:
            raise Refused("Press Start first." if self.stage in ("idle", "stopped") else "Wait until the current step is finished.")

    def set_calibration(self, text: str, name: str = "") -> None:
        if self.stage == "sweeping":
            raise Refused("Wait until the sweeps are finished.")
        self.cal = Calibration(text)
        self.settings.update(calibration=text, calibration_name=name[:80] if text else "", meter_delta_db=None, target_spl=TARGET_SPL)
        self._set_limit()
        self._save()

    async def set_gain(self, gain: int) -> None:
        self._need("ready", "noise")
        await asyncio.to_thread(self.mic.set_gain, gain)
        self.settings["gain"] = self.mic.gain
        self._set_limit()
        self._save()

    def set_noise(self, target: str | None, drive_db: float | None = None) -> None:
        """Steady 40-80 Hz noise from one sub. None: off."""
        self._need("ready", "noise")
        if target is None:
            self.rig.set_noise(None)
            self.stage, self.noise, self.message = "ready", None, "Ready. Nothing is playing."
            return
        if target not in {t.id for t in self.plan.targets}:
            raise Refused("Choose one of the subwoofers.")
        same = self.noise is not None and self.noise["target"] == target
        level = drive_db if drive_db is not None else (self.noise["drive_db"] if same else -42.0)
        if same and level > self.noise["drive_db"] + STEP_DB + 0.01:
            level = self.noise["drive_db"] + STEP_DB  # never a big jump
        last = self._last_drive()
        level = max(-70.0, min(last, level if same else min(level, -42.0)))
        self.rig.set_noise(target, level, None if same else sw.noise(self.plan.rate))
        self._seen = time.monotonic()
        self.stage, self.error = "noise", ""
        self.noise = {"target": target, "drive_db": round(level, 1), "at_limit": level >= last}
        self.message = f"Noise on {self.label(target)}"

    def _last_drive(self) -> float:
        """The strongest noise: its peaks stay below what the maximum volume allows."""
        return min(LAST_DRIVE, self.rig.max_drive_db + mics.level_db(sw.noise(self.plan.rate)))

    def set_meter(self, value: float, sure: bool = False) -> dict:
        """The user read ``value`` dB (C, Slow) next to the microphone."""
        self._need("noise")
        heard = mics.meter_c(self.rig.recent(), self.plan.rate, self.cal)
        delta = value - heard - self.cal.full_scale_spl(self.mic.gain)
        known = self.cal.sensitivity is not None
        if abs(delta) > (IMPOSSIBLE_DB if known else 2 * IMPOSSIBLE_DB):
            raise Refused(f"That cannot be right: the microphone hears about {value - delta:.0f} dB. With a wrong value the loudness stop would not protect you. Is the meter on C and Slow, next to the microphone, and is the right calibration file loaded?")
        if abs(delta) > SUSPICIOUS_DB and not sure:
            source = "The microphone's own file says" if known else "With a usual measurement microphone it would be"
            return {"ok": False, "estimate": round(value - delta, 1), "text": f"{source} about {value - delta:.0f} dB. Check that the meter is on C and Slow and next to the microphone, and read it again."}
        self.settings.update(meter_delta_db=round(delta, 2), target_spl=TARGET_SPL)
        self._set_limit()
        self._save()
        logger.info("%s: meter %.1f dB C, microphone file alone %.1f dB", FLASH, value, value - delta)
        return {"ok": True, "delta_db": round(delta, 1)}

    # ---------------------------------------------------------------- sweeps
    def sweep(self, position: str) -> None:
        if position not in POSITIONS:
            raise Refused("Unknown microphone position.")
        self._need("ready", "noise")
        if not self.loudness_known():
            raise Refused("Hydra does not know how loud it is yet. Load the microphone's calibration file, or type what the sound level meter shows.")
        if self.noise is not None:
            self.set_noise(None)
        self._run("sweeping", self._sweep_all(position))

    async def _sweep_all(self, position: str) -> None:
        cfg = self.cfg
        if self._rig_changed:
            if self._has_rear:
                await self._rear_bare(cfg)
            await self._open_rig()
            self._rig_changed = False
        self._note_low_pass(cfg)
        sound_id = self._sound_id(cfg, crossed=False)
        if self.meta.get("sound_id") != sound_id or [t["id"] for t in self.meta.get("targets", [])] != [t.id for t in self.plan.targets]:
            self.sweeps, self.mains, self.spots, self.meta = {}, {}, {}, {}  # they no longer fit the subs' settings
        self.progress = [{"id": t.id, "label": t.label, "state": "waiting"} for t in self.plan.targets]
        row: dict[str, Impulse] = {}
        quality: dict[str, dict] = {}
        drives = {}
        for step, t in zip(self.progress, list(self.plan.targets), strict=True):
            self._go_on()
            step["state"] = "running"
            row[t.id], quality[f"{position}|{t.id}"] = await asyncio.to_thread(self._measure, t.id, position)
            drives[t.id] = quality[f"{position}|{t.id}"]["level_db"]
            step.update(state="done", **quality[f"{position}|{t.id}"])
        self._go_on()
        # Each place keeps the settings it was measured with: an Apply in between changes them.
        at = self.meta.setdefault("settings_at", {})
        for done in self.sweeps:
            at.setdefault(done, self._measured_at(done))
        at[position] = self._settings_now(cfg)
        self.sweeps[position] = row
        self._forget_spots(position)
        if position in self.mains:
            self.meta.setdefault("mains_at", {}).setdefault(position, {})["older"] = True
        self.meta.update(
            targets=[{"id": t.id, "label": t.label, "bus_id": t.bus_id, "side": t.side, "left": t.left, "right": t.right} for t in self.plan.targets],
            anchor=self.plan.anchor, sound_id=sound_id, saved_at=_now(),
        )  # fmt: skip
        self.meta.setdefault("quality", {}).update(quality)
        self.meta["level_db"] = {**self.meta.get("level_db", {}), **drives}
        self._note_places()
        self.settings.update(result=None, check_softer_db=0.0)
        self._save()
        await asyncio.to_thread(self._save_sweeps)
        self.message = f"All subs are measured at the {POSITION_NAMES[position]}." if position == "seat" else f"Measured: {POSITION_NAMES[position]}."

    def _settings_now(self, cfg: HydraConfig) -> dict:
        """What a sweep that is made now depends on."""
        return {
            "trims": {b.id: b.trim_db for b in cfg.outputs},
            "rear": {"delay_ms": cfg.dba.rear_delay_ms, "trim_db": cfg.dba.absorption_trim_db, "inverted": cfg.dba.polarity_inverted},
            "low_pass": {b: plans.WIDE_LOW_PASS.model_dump() for b in self.plan.buses()} | {REAR: CrossoverFilter(enabled=True, order=plans.WIDE_REAR_SLOPE // 6, freq=plans.WIDE_REAR_HZ).model_dump()},
            "top_hz": sw.F_HIGH,
        }

    # ---------------------------------------------------------------- another position for one sub
    def sweep_spot(self, target: str, name: str, position: str) -> None:
        """Measure only this sub, which now stands somewhere else. All other sweeps stay as they are."""
        name = " ".join(name.replace("|", " ").split())[:30]
        self._need("ready", "noise")
        if not name:
            raise Refused("Give this position of the subwoofer a name, for example 1 ft back.")
        if position not in self.sweeps:
            raise Refused("First measure all subs with the microphone at this place, with the subwoofer where it was.")
        if target not in self.sweeps[position] or target not in [t.id for t in self.plan.targets]:
            raise Refused("Choose the subwoofer that was moved.")
        if not self._open() or self._sound_id(self.cfg) != self.meta.get("sound_id"):
            raise Refused("A subwoofer's filters were changed after the sweeps. Measure all subs again first.")
        others = {n: x["target"] for n, x in self.meta.get("spots", {}).items()}
        if any(t != target for t in others.values()):
            raise Refused("Only one subwoofer can be tried at other positions at a time. Delete the tried positions first.")
        if name not in others and len(others) >= MAX_SPOTS:
            raise Refused(f"{MAX_SPOTS} positions are the most. Delete the tried positions first.")
        if self.noise is not None:
            self.set_noise(None)
        self._run("sweeping", self._sweep_spot(target, name, position))

    async def _sweep_spot(self, target: str, name: str, position: str) -> None:
        cfg = self.cfg
        if self._rig_changed:
            if self._has_rear:
                await self._rear_bare(cfg)
            await self._open_rig()
            self._rig_changed = False
        self.progress = [{"id": target, "label": f"{self.label(target)}, {name}", "state": "running"}]
        ir, quality = await asyncio.to_thread(self._measure, target, position)
        self._go_on()
        self.progress[0].update(state="done", **quality)
        t = next(t for t in self.meta["targets"] if t["id"] == target)
        key = t["bus_id"] or REAR
        # Kept as if it had been measured together with the others at that place.
        ir = self._moved(ir, t["side"], self._measured_group(key, self._measured_at(position)), self._measured_group(key, self._settings_now(cfg)))
        spot = self.meta.setdefault("spots", {}).setdefault(name, {"target": target, "good": {}})
        spot["good"][position] = bool(quality["good"])
        self.spots.setdefault(name, {})[position] = ir
        self.settings["spots"] = None
        self._save()
        await asyncio.to_thread(self._save_sweeps)
        self.message = f"Measured: {self.label(target)}, {name}, at the {POSITION_NAMES[position]}."

    def _forget_spots(self, position: str) -> None:
        """New sweeps of all subs at this place: what was tried there belongs to the old ones."""
        for name in list(self.spots):
            self.spots[name].pop(position, None)
            if not self.spots[name]:
                del self.spots[name]
                self.meta.get("spots", {}).pop(name, None)
        self.settings["spots"] = None

    def spots_view(self) -> dict[str, Any]:
        spots = self.meta.get("spots", {})
        return {
            "target": next((x["target"] for x in spots.values()), ""), "most": MAX_SPOTS,
            "tried": [{"name": n, "places": [{"id": p, "name": self.seat_name(p), "good": x["good"].get(p, True)} for p in self.spots.get(n, {})]} for n, x in spots.items()],
            "result": self.settings["spots"],
        }  # fmt: skip

    def compare_spots(self) -> dict:
        """The best tuning for every position of the moved sub, each with its own delays and levels."""
        if self.stage == "sweeping":
            raise Refused("Wait until the sweeps are finished.")
        if not self.spots:
            raise Refused("Measure the subwoofer at another position first.")
        cfg = self.cfg
        if self._sound_id(cfg) != self.meta.get("sound_id"):
            raise Refused("A subwoofer's filters were changed after the sweeps. Measure all subs again first.")
        target = self.spots_view()["target"]
        places = [p for p in AROUND if p in self.sweeps and all(p in row for row in self.spots.values())]
        if "seat" not in places:
            raise Refused("Measure every position of the subwoofer with the microphone at the main seat.")
        groups = self._groups(cfg, {t["bus_id"] or REAR for t in self.meta["targets"]})
        counted = ["seat", *places] if len(places) > 1 else places
        rows = []
        for name, spot in [("", {}), *self.spots.items()]:
            model = self._model(counted, cfg=cfg, other={p: {target: ir} for p, ir in spot.items()})
            score, best = opt.search(model, groups, guesses=1000, seeds=(1, 2))
            rows.append({"name": name, "score": score, **{k: round(v, 2) for k, v in opt.metrics(model, best).items()}})
        first = min(rows, key=lambda r: r["score"])
        rows.sort(key=lambda r: r["name"] != "")
        clear = rows[0]["score"] - first["score"] >= SPOT_CLEARLY
        out = {"target": target, "label": self.label(target), "rows": rows, "best": first["name"] if clear else "", "clear": clear, "places": [self.seat_name(p) for p in places], "made_at": _now()}
        self.settings["spots"] = json.loads(json.dumps(out, default=float))
        self._save()
        logger.info("%s: positions of %s: %s", FLASH, out["label"], {r["name"] or "where it was": (r["unevenness"], r["late_db"]) for r in rows})
        return self.settings["spots"]

    def use_spot(self, name: str) -> dict:
        """The sub stays at this position (or, without a name, where it was)."""
        if self.stage == "sweeping":
            raise Refused("Wait until the sweeps are finished.")
        gone: list[str] = []
        if name:
            if name not in self.spots:
                raise Refused("That position was not measured.")
            target, row = self.meta["spots"][name]["target"], self.spots[name]
            if "seat" not in row:
                raise Refused("Measure that position with the microphone at the main seat first.")
            gone = [p for p in self.sweeps if p not in row]
            for p in gone:  # the other sweeps there were made with the sub where it was
                self.sweeps.pop(p)
                self.mains.pop(p, None)
                self.meta.get("mains_at", {}).pop(p, None)
                self.meta.get("settings_at", {}).pop(p, None)
            for p, ir in row.items():
                self.sweeps[p][target] = ir
            self.meta["saved_at"] = _now()
            self.settings.update(result=None, check_softer_db=0.0)
        self.spots = {}
        self.meta.pop("spots", None)
        self.settings["spots"] = None
        self._save()
        self._save_sweeps()
        return {"forgotten": [self.seat_name(p) for p in gone]}

    # ---------------------------------------------------------------- what a place was measured with
    def _measured_at(self, position: str) -> dict:
        """The sub levels and rear settings during this place's sweeps. Older files have one set for all."""
        if found := self.meta.get("settings_at", {}).get(position):
            return found
        return {"trims": self.meta["measured_trims"], "rear": self.meta["rear"]}

    def _reference(self) -> dict:
        """The settings every place is converted to before they are compared: the main seat's."""
        return self._measured_at("seat" if "seat" in self.sweeps else next(iter(self.sweeps), "seat"))

    def _measured_group(self, key: str, at: dict) -> opt.Group:
        if key == REAR:
            rear = at["rear"]
            return opt.Group(REAR, rear["delay_ms"], rear["delay_ms"], rear["trim_db"], rear["inverted"])
        return opt.Group(key, trim_db=float(at["trims"].get(key, 0.0)))

    @staticmethod
    def _moved(ir: Impulse, side: str, now: opt.Group, then: opt.Group) -> Impulse:
        """A sweep made with the settings ``then``, as it would have been with ``now``."""
        ms = (now.right_ms - then.right_ms) if side == "right" else (now.left_ms - then.left_ms)
        sign = -1.0 if now.inverted != then.inverted else 1.0
        gain = now.trim_db - then.trim_db
        if not ms and sign > 0 and not gain:
            return ir
        return Impulse(ir.data * sign * sw.amplitude(gain), ir.fs, ir.t0 + ms / 1000)

    def _row(self, position: str, ref: dict, low_pass: dict[str, CrossoverFilter], other: dict[str, Impulse] | None = None) -> dict[str, Impulse]:
        """One place's sweeps, all as if measured with the settings ``ref`` and these crossovers. ``other``:
        sweeps to take instead of the saved ones."""
        then, out = self._measured_at(position), {}
        row = {**self.sweeps[position], **(other or {})}
        for t in self.meta["targets"]:
            if t["id"] in row:
                key = t["bus_id"] or REAR
                ir = self._crossed(position, t["id"], row[t["id"]], low_pass)
                out[t["id"]] = self._moved(ir, t["side"], self._measured_group(key, ref), self._measured_group(key, then))
        return out

    # ---------------------------------------------------------------- where the microphone was
    def place_of(self, position: str) -> dict | None:
        """What the user clicked on the floor plan for this position. A note; no calculation uses it."""
        noted = (self.settings.get("places") or {}).get(position)
        room = room_plan.load(self.folder)
        if noted or room is None:
            return noted
        seat = room.main_seat if position == "seat" else None
        return {"x": seat.x, "y": seat.y, "spot": seat.id, "name": seat.name} if seat else None

    def set_place(self, position: str, mic: dict | None) -> None:
        if position not in POSITIONS:
            raise Refused("Unknown microphone position.")
        if self.stage == "sweeping":
            raise Refused("Wait until the sweeps are finished.")
        places = dict(self.settings.get("places") or {})
        if mic is None:
            places.pop(position, None)
        else:
            room = room_plan.load(self.folder)
            if room is None:
                raise Refused("There is no floor plan.")
            _, text, at = room_plan.locate(room, "other", "", mic)
            seat = room.seat(at["spot"]) if at["spot"] else None
            places[position] = {**at, "name": seat.name if seat else text}
        self.settings["places"] = places
        self._save()
        if position in self.sweeps:
            self._note_places()
            self._save_sweeps()

    def _note_places(self) -> None:
        """Keep the plan positions with the sweeps: microphone per position, speaker per sub."""
        room = room_plan.load(self.folder)
        if room is None:
            return
        names = rew_link.speakers(self.cfg)
        ids = {t["id"]: REAR if t["id"] == REAR else f"sub:{t['bus_id']}:{t['side']}" for t in self.meta.get("targets", [])}
        self.meta["places"] = {p: at for p in self.sweeps if (at := self.place_of(p))}
        self.meta["speakers_at"] = {t: at for t, key in ids.items() if (at := room_plan.speaker_at(room, key, names))}
        self.meta["plan_unit"] = room.unit

    # ---------------------------------------------------------------- matching the knobs
    def match(self, targets: list[str] | None = None) -> None:
        """Play noise on each sub and compare how loud they are. For setting amplifier knobs."""
        self._need("ready", "noise")
        if not self.loudness_known():
            raise Refused("Load the microphone's calibration file or set the loudness first.")
        known = [t.id for t in self.plan.targets]
        chosen = [t for t in known if targets is None or t in targets]
        if not chosen:
            raise Refused("Choose one of the subwoofers.")
        if self.noise is not None:
            self.set_noise(None)
        self._run("sweeping", self._match_all(chosen), "match")

    async def _match_all(self, chosen: list[str]) -> None:
        cfg = self.cfg
        if self._rig_changed:
            if self._has_rear:
                await self._rear_bare(cfg)
            await self._open_rig()
            self._rig_changed = False
        self.progress = [{"id": t, "label": self.label(t), "state": "waiting"} for t in chosen]
        known = {t.id for t in self.plan.targets}
        levels = {k: v for k, v in self.settings["levels"].items() if k in known}
        for step in self.progress:
            step["state"] = "running"
            self._go_on()
            self.message = f"Noise on {step['label']}"
            await asyncio.to_thread(self._find_drive, step["id"], levels)
            bus = next(t.bus_id for t in self.plan.targets if t.id == step["id"])
            trim = cfg.dba.absorption_trim_db if not bus else next(b.trim_db for b in cfg.outputs if b.id == bus)
            levels[step["id"]]["trim_db"] = trim
            step["state"] = "done"
        self.settings["levels"] = levels
        self._save()
        self.message = "The sub levels are compared."
        logger.info("%s: levels %s", FLASH, levels)

    def match_view(self) -> dict[str, Any] | None:
        """Each sub's loudness next to the anchor's, and what to turn."""
        levels = self.settings["levels"]
        targets = [{"id": t.id, "label": t.label, "bus_id": t.bus_id} for t in self.plan.targets] if self.plan else self.meta.get("targets", [])
        anchor = self.plan.anchor if self.plan else self.meta.get("anchor")
        base = [levels[t["id"]]["level_db"] for t in targets if t["bus_id"] == anchor and t["id"] in levels]
        if not base:
            return None
        mean = sum(base) / len(base)
        rows, advice = [], []
        by_bus: dict[str, list[tuple[dict, dict]]] = {}
        for t in targets:
            if t["id"] in levels:
                rows.append({"id": t["id"], "label": t["label"], "level_db": round(levels[t["id"]]["level_db"] - mean, 1)})
                by_bus.setdefault(t["bus_id"], []).append((t, levels[t["id"]]))
        for bus, pair in by_bus.items():
            name = pair[0][0]["label"].removesuffix(" left").removesuffix(" right")
            if len(pair) == 2 and abs(diff := pair[0][1]["level_db"] - pair[1][1]["level_db"]) > PAIR_DB:
                loud = pair[0 if diff > 0 else 1][0]["label"]
                advice.append(f"{loud} is {abs(diff):.1f} dB louder than the other one. Turn its gain down until both are the same.")
            if bus == anchor:
                continue
            most = sum(v["level_db"] - v["trim_db"] for _t, v in pair) / len(pair) - mean  # with Hydra's own level at 0 dB
            if not bus:
                if abs(most) > 6:
                    advice.append(f"{name} is {abs(most):.0f} dB {'louder' if most > 0 else 'quieter'} than the front subs. Hydra can only change it by 6 dB, so check its amplifier and its DAC's volume.")
            elif most < ROOM_ABOVE_DB:
                advice.append(f"{name} cannot play loud enough for Hydra to choose freely. Turn {'both of its gains' if len(pair) == 2 else 'its gain'} up by about {ROOM_ABOVE_DB - most:.0f} dB.")
            elif most > FAR_ABOVE_DB:
                advice.append(f"{name} is far louder than needed. Turn {'both of its gains' if len(pair) == 2 else 'its gain'} down by about {most - 9:.0f} dB.")
        return {"rows": rows, "advice": advice, "complete": len(rows) == len(targets)}

    def _rig_now(self) -> Rig:
        """For the steps that run in a thread: STOP can take the rig away at any time."""
        self._go_on()
        rig = self.rig
        if rig is None:
            raise Halted("Stopped by you.")
        return rig

    def _find_drive(self, target: str, levels: dict | None = None) -> tuple[float, float]:
        """How strong the sweep must be for the wanted loudness. Raises when nothing is heard.
        ``levels``: also note exactly how loud this sub is for the same signal."""
        rig, rate = self._rig_now(), self.plan.rate
        want, last = self.settings["target_spl"], self._last_drive()
        self._check_path()
        rig.settled(2.0)  # the last sub's sound has to die away, and one second is listened to
        room = mics.meter_c(rig.recent(), rate, self.cal) + self.full_scale()
        if room < QUIETEST_ROOM:
            raise Halted(f"The microphone reads {room:.0f} dB in the quiet room, less than any room has. The loudness setting, the calibration file or the gain is wrong, or the microphone is not connected.")
        data, drive, less = sw.noise(rate), min(START_DRIVE, last), 0.0
        if levels is not None:  # how loud it is in music, so with its crossover, which is open now
            plain, data = data, self._as_crossed(target, data)
            less = min(0.0, mics.level_db(data) - mics.level_db(plain))
        rig.set_noise(target, drive + less, data)
        spl = room
        while True:
            rig.settled(1.5)
            spl = mics.meter_c(rig.recent(), rate, self.cal) + self.full_scale()
            if spl >= want - STEP_DB or drive >= last:
                break
            drive = min(last, drive + STEP_DB)
            rig.set_noise(target, drive + less)
        if levels is not None and spl >= room + 6:  # the noise repeats after 4 s, so all of it counts
            heard = mics.meter_c(rig.listen(len(data) / rate), rate, self.cal) + self.full_scale()
            clean = max(1.0, 10 ** (heard / 10) - 10 ** (room / 10))
            levels[target] = {"level_db": round(10 * math.log10(clean) - drive, 2)}
        rig.set_noise(None)
        rig.settled(0.3)
        if spl < room + 6:
            text = f"No sound from {self.label(target)}. Is its amplifier on, and the microphone in place?"
            rig.kill(text)
            raise Halted(text)
        return min(rig.max_drive_db, max(-60.0, drive + want - spl)), room

    def _as_crossed(self, target: str, data: np.ndarray) -> np.ndarray:
        """Test noise, filtered so that an opened sub plays it as it would with its own crossover."""
        bus = next(t.bus_id for t in self.plan.targets if t.id == target)
        was = plans.WIDE_LOW_PASS if bus else CrossoverFilter(enabled=True, order=plans.WIDE_REAR_SLOPE // 6, freq=plans.WIDE_REAR_HZ)
        f = np.fft.rfftfreq(len(data), 1 / self.plan.rate)
        h = opt.low_pass_response(f, self._low_passes(self.cfg)[bus or REAR]) / opt.low_pass_response(f, was)
        out = np.fft.irfft(np.fft.rfft(data) * np.where(f < 500, h, 0), len(data))
        return out

    def _measure(self, target: str, position: str) -> tuple[Impulse, dict]:
        rate, rig = self.plan.rate, self._rig_now()
        self.message = f"{self.label(target)}: finding the level"
        drive, room = self._find_drive(target)
        x = sw.ess(rate)
        unit = sw.amplitude(self.full_scale() - 94.0)  # so that a changed gain changes nothing
        takes: list[Impulse] = []
        best: tuple[float, dict, Impulse] | None = None
        limit_ms = 0.2 if target == REAR else 0.1
        tries = lost = 0
        while tries < 4:
            self.message = f"{self.label(target)}: sweep {tries + 1}"
            try:
                rec, start = rig.play({target: sw.amplitude(drive)}, x)
            except ValueError as exc:
                lost += 1
                if lost > 3:
                    raise RuntimeError("Samples keep getting lost. Check the 16i16's USB cable and that nothing else uses this box heavily.") from exc
                logger.warning("%s: %s: %s", FLASH, self.label(target), exc)
                continue
            tries += 1
            ir = sw.response(rec[:, 0] / 2147483647.0 * unit, rec[start : start + len(x), 1] / 2147483647.0, start, rate, drive + rig.common_db, self.cal)
            for old in takes:
                diff = sw.compare(old, ir)
                worst = max(abs(diff["level_db"]) / 0.2, abs(diff["delay_ms"]) / limit_ms, 1 + (diff["residual_db"] + 20) / 20)
                if best is None or worst < best[0]:
                    best = (worst, diff, sw.average([old, ir]))
            takes.append(ir)
            if best is not None and best[0] <= 1:
                break
        self._check_path()
        _worst, diff, ir = best
        quality = {
            "drive_db": round(drive, 1), "level_db": round(drive + rig.common_db, 1), "sweeps": tries, "level_diff_db": diff["level_db"], "delay_diff_ms": diff["delay_ms"], "residual_db": diff["residual_db"],
            "good": best[0] <= 1, "room_spl": round(room, 1),
        }  # fmt: skip
        logger.info("%s: %s at %s: %s", FLASH, self.label(target), position, quality)
        return ir, quality

    def forget(self, position: str | None) -> None:
        if self.stage == "sweeping":
            raise Refused("Wait until the sweeps are finished.")
        if position is None:
            self.sweeps, self.mains, self.spots, self.meta = {}, {}, {}, {}
            self.settings.update(places={}, mimo=None, spots=None)
            (self.folder / SWEEPS).unlink(missing_ok=True)
        else:
            self.sweeps.pop(position, None)
            self._forget_spots(position)
            self.mains.pop(position, None)
            self.meta.get("mains_at", {}).pop(position, None)
            (self.settings.get("places") or {}).pop(position, None)
            self.meta.get("settings_at", {}).pop(position, None)
            self._save_sweeps()
        self.settings["result"] = None
        self._save()

    # ---------------------------------------------------------------- the main speakers' own settings
    @staticmethod
    def _woofers(cfg: HydraConfig):
        """The output that plays the main speakers' bass."""
        fronts = [b for b in cfg.outputs if b.crossover_role not in ("subwoofer", "tweeter")]
        return next((b for b in fronts if b.crossover_role == "woofer"), fronts[0] if fronts else None)

    def _mains_now(self, cfg: HydraConfig) -> dict:
        b = self._woofers(cfg)
        if b is None:
            return {}
        sound = [b.id, b.mono, b.xo_highpass.model_dump(), b.xo_lowpass.model_dump(), b.speaker_eq.model_dump()]
        return {"sound": hashlib.sha256(json.dumps(sound, sort_keys=True).encode()).hexdigest()[:16], "delay_ms": b.delay_ms, "trim_db": b.trim_db, "inverted": b.polarity_inverted}

    def _mains_fit(self, cfg: HydraConfig, position: str) -> bool:
        """False: the woofers' crossover or EQ was changed after the REW sweeps."""
        then = self.meta.get("mains_at", {}).get(position, {}).get("sound")
        return then is None or then == self._mains_now(cfg).get("sound")

    def _mains_row(self, cfg: HydraConfig, position: str) -> dict[str, Impulse]:
        """The main speakers at one place, with the delay, level and polarity they have in ``cfg``."""
        then, now = self.meta.get("mains_at", {}).get(position, {}), self._mains_now(cfg)
        if "sound" not in then or not now:
            return self.mains.get(position, {})
        a = opt.Group("mains", now["delay_ms"], now["delay_ms"], now["trim_db"], now["inverted"])
        b = opt.Group("mains", then["delay_ms"], then["delay_ms"], then["trim_db"], then["inverted"])
        return {side: self._moved(ir, side, a, b) for side, ir in self.mains.get(position, {}).items()}

    # ---------------------------------------------------------------- finding the best settings
    def _lfe_buses(self, cfg: HydraConfig, profile_id: str) -> set[str]:
        """Subs that play only the LFE channel while this profile is used (movies over the line input)."""
        pc, line = cfg.profiles, cfg.renderers.usb_input
        if not pc.enabled or (profile_id or pc.active_id) == pc.default_id or line.input_port not in LFE_PORTS:
            return set()
        return {b.id for b in cfg.outputs if b.lfe and b.crossover_role == "subwoofer"}

    @staticmethod
    def _target_profile(cfg: HydraConfig, profile_id: str = "") -> str:
        """The profile whose own settings are meant, or "" with profiles off."""
        return (profile_id or cfg.profiles.active_id) if cfg.profiles.enabled else ""

    def _movies(self, cfg: HydraConfig, profile_id: str = "") -> bool:
        """Another profile than the one for music. It leaves polarity, left and right delays and EQ cuts
        alone, unless it has its own: the music profile and all others share theirs."""
        target = self._target_profile(cfg, profile_id)
        return bool(target) and target != cfg.profiles.default_id

    def _groups(self, cfg: HydraConfig, tune: set[str] = frozenset(), keep_shared: bool = False, movies: bool = False) -> dict[str, opt.Group]:
        """The settings in use, and which of them may be searched. In ``movies`` the rear sub may be a
        plain sub: either polarity."""
        ids = {t["bus_id"] for t in self.meta["targets"] if t["bus_id"]}
        out = {}
        for b in cfg.outputs:
            if b.id not in ids or b.muted:
                continue
            eq = b.speaker_eq
            left, right = (eq.left_delay_ms, eq.right_delay_ms) if eq.enabled else (0.0, 0.0)
            free = b.id in tune and b.id != self.meta["anchor"]
            top = 0.0 if not free else min(0.0, float(self._reference()["trims"].get(b.id, 0.0)) + 12)
            out[b.id] = opt.Group(b.id, b.delay_ms + left, b.delay_ms + right, b.trim_db, b.polarity_inverted, free, not keep_shared, not keep_shared, (max(-40.0, min(b.trim_db, top) - 12), top), left if keep_shared else 0.0)
        if any(t["id"] == REAR for t in self.meta["targets"]) and cfg.dba.rear_output_enabled:
            d = cfg.dba
            out[REAR] = opt.Group(REAR, d.rear_delay_ms, d.rear_delay_ms, d.absorption_trim_db, d.polarity_inverted, REAR in tune, False, movies, (min(opt.REAR_TRIM_DB[0], d.absorption_trim_db), opt.REAR_TRIM_DB[1]))
        return out

    def _model(self, positions: list[str] | None = None, mains: bool = True, lfe: set[str] = frozenset(), cfg: HydraConfig | None = None, other: dict[str, dict[str, Impulse]] | None = None) -> opt.Model:
        names = [p for p in (positions or AROUND) if p in self.sweeps]
        if positions is None and len(names) > 1 and "seat" in names:
            names.insert(0, "seat")  # the main seat counts double
        meta, ref = self.meta, self._reference()
        measured = {(key := t["bus_id"] or REAR): self._measured_group(key, ref) for t in meta["targets"]}
        measured.setdefault(REAR, self._measured_group(REAR, ref))
        cfg = cfg or self.cfg
        usable = {p for p in names if mains and p in self.mains and self._mains_fit(cfg, p)}
        shares: dict[str, tuple[float, ...]] = {t["id"]: (t["left"], t["right"]) for t in meta["targets"]}
        sweeps = [self._row(p, ref, self._low_passes(cfg, lfe), (other or {}).get(p)) for p in names]
        if lfe:
            # Four sounds: left, right, the LFE channel alone, and all three at once.
            only = {t["id"]: t["bus_id"] in lfe for t in meta["targets"]}
            shares = {t: (0.0, 0.0, 1.0, 1.0) if only[t] else (a, b, 0.0, a + b) for t, (a, b) in shares.items()}
        model = opt.build(
            sweeps,
            shares,
            {t["id"]: (t["bus_id"] or REAR, t["side"]) for t in meta["targets"]},
            measured,
            [self._mains_row(cfg, p) if p in usable else {} for p in names] if usable else None,
        )
        # The LFE channel alone never reaches the woofers, so nothing is missing from it.
        lfe_wide = bool(lfe) and all(b.lfe_lowpass_hz >= LFE_WIDE_HZ for b in cfg.outputs if b.id in lfe)
        model.wide = [p in usable or (lfe_wide and k == 2) for p in names for k in range(model.sounds)]
        if lfe:
            model.main_shares = {"left": (1.0, 0.0, 0.0, 1.0), "right": (0.0, 1.0, 0.0, 1.0)}
        return model

    def _profile_cfg(self, profile_id: str, own: bool | None = None) -> tuple[HydraConfig, bool]:
        """The settings of a DSP profile. True: it is not the one in use. ``own``: as if it had its own
        subwoofer settings, or shared them. None: as it is."""
        cfg = self.cfg.model_copy(deep=True)
        if own is not None and cfg.profiles.enabled:
            dsp_profiles.set_own_subs(cfg, profile_id or cfg.profiles.active_id, own)
        if not profile_id or not cfg.profiles.enabled or profile_id == cfg.profiles.active_id:
            return cfg, False
        prof = next((p for p in cfg.profiles.profiles if p.id == profile_id), None)
        if prof is None or not prof.captured:
            raise Refused("Use that profile once before tuning it, so that Hydra knows its settings.")
        dsp_profiles.apply(cfg, prof)
        return cfg, True

    def seat_name(self, position: str) -> str:
        place = self.place_of(position)
        return (place or {}).get("name") or POSITION_NAMES[position]

    def optimize(self, tune: list[str], cuts: bool = True, profile_id: str = "", use_mains: bool = True, own: bool | None = None, seats: str = "main", bass_db: float | None = None) -> dict:
        """``own``: a movie profile gets its own polarity, left/right delays and EQ cuts for the subs (None:
        as it is now). ``seats``: "main" for one listener, "two" for the main and the second seat alike.
        ``bass_db``: set the subs' level so that the bass is this far above the main speakers (needs their
        REW sweeps). None: the levels stay as the search leaves them."""
        if "seat" not in self.sweeps:
            raise Refused("Measure at the main seat first.")
        if seats == "two" and "second" not in self.sweeps:
            raise Refused("Measure at the second seat first, or choose one listener.")
        if self.stage == "sweeping":
            raise Refused("Wait until the sweeps are finished.")
        movies = self._movies(self.cfg, profile_id)
        if movies and own is None:
            own = self.cfg.profiles.get(self._target_profile(self.cfg, profile_id)).own_subs
        own = own if movies else None
        cfg, other = self._profile_cfg(profile_id, own)
        bare = self._without_own_cuts(cfg)
        if self._sound_id(cfg) != self.meta.get("sound_id"):
            raise Refused("A subwoofer's crossover, speaker EQ or filter was changed after the sweeps. Measure again.")
        keep = movies and not own
        groups = self._groups(cfg, set(tune), keep, movies)
        if self.meta["anchor"] not in groups:
            raise Refused("The subwoofers that are lined up with the main speakers are muted in this profile. Unmute them first.")
        if not any(g.free for g in groups.values()):
            raise Refused("Choose at least one subwoofer to tune.")
        names = {b.id: b.name for b in cfg.outputs} | {REAR: "Rear DBA sub"}
        room = {b.name: 10 - len(b.speaker_eq.bands) for b in bare.outputs if b.id in groups}
        if REAR in groups:
            room[names[REAR]] = 3 - len(bare.dba.peq_bands)
        want_cuts = cuts and not keep
        lfe = self._lfe_buses(cfg, profile_id)
        for gid in lfe & set(groups):  # its loudness is set with the receiver's test tone, not here
            groups[gid] = replace(groups[gid], trim_range=(groups[gid].trim_db, groups[gid].trim_db))
        count = max(0, min(opt.MAX_CUTS, *room.values())) if want_cuts else 0
        counted = [p for p in (TWO_SEATS if seats == "two" else AROUND) if p in self.sweeps]
        measured = [p for p in POSITIONS if p in self.sweeps]
        have_mains = [p for p in counted if p in self.mains and self._mains_fit(cfg, p)]
        # With the main speakers at one of two equal seats only, the two could not be compared.
        with_mains = bool(use_mains and have_mains and (seats != "two" or len(have_mains) == len(counted)))

        def model(positions: list[str] | None) -> opt.Model:
            return self._model(positions, mains=with_mains, lfe=lfe & set(groups), cfg=cfg)

        each = {p: model([p]) for p in measured}
        result = opt.optimize(
            model(counted if seats == "two" else None), groups, self.meta["anchor"], count, any_rear_polarity=movies,
            in_use=self._cuts_in_use(cfg), keep_cuts=not want_cuts, seats=each, check=each.get("check") if movies or seats == "two" else None,
            bass_db=bass_db if with_mains else None, bass_ids=[g for g in groups if g not in lfe], pairs=not lfe,
        )  # fmt: skip
        result["warnings"] = [w.format_map(names) for w in result["warnings"]]
        result["advice"] = [self._pair_text(x) for x in result.pop("pairs")]
        rows = result.pop("seats")
        result["seats"] = [{"id": p, "name": self.seat_name(p), "counts": p in counted, **rows[p]} for p in measured]
        result["seats_mode"] = seats
        for p in counted:
            if worse := [w for w in opt.got_worse(**rows[p]) if w.startswith(("a hole", "a peak"))]:
                name = self.seat_name(p)
                result["warnings"].append(f"{name[0].upper()}{name[1:]} gets {' and '.join(worse)}, although the result as a whole is better. Look at the table and listen there.")
        result["check_note"] = ""
        if "check" in rows:
            worse, name = opt.got_worse(**rows["check"]), self.seat_name("check")
            if worse:
                result["check_note"] = f"{name} gets worse: {', and '.join(worse)}. It does not count in the search. Listen there before you keep these settings."
            else:
                result["check_note"] = f"{name} does not get clearly worse."
            result["check_ok"] = not worse
        if use_mains and have_mains and not with_mains:
            result["warnings"].append("The main speaker sweeps are left out, because only one of the two seats has them.")
        if use_mains and (old := [p for p in counted if p in self.mains and p not in have_mains]):
            result["warnings"].append(f"The main speaker sweeps at {' and '.join(self.seat_name(p) for p in old)} are left out: the woofers' crossover or EQ was changed after them. Take them again.")
        whole = with_mains and len(have_mains) == len(counted)
        wide = model(["seat"]).wide
        result["tuned_to"] = {"front_hz": opt.WIDE_HZ[1] if whole else opt.BAND_HZ[1], "lfe_hz": (opt.WIDE_HZ[1] if wide[2] else opt.BAND_HZ[1]) if lfe & set(groups) else None}
        result["mains_missing"] = [] if whole else [{"id": p, "name": self.seat_name(p)} for p in counted if p not in have_mains]
        if bass_db is not None and not with_mains:
            result["warnings"].append("The level against the main speakers was not set: it needs their REW sweeps.")
        if (balance := result["bass_vs_mains"]) and balance["short_db"]:
            short = balance["short_db"]
            result["warnings"].append(f"The bass is {abs(short):.1f} dB {'short of' if short > 0 else 'above'} the level you chose: Hydra cannot turn every sub that far. Turn every sub amplifier's gain {'up' if short > 0 else 'down'} by the same amount, then measure the subs again.")
        bad = [q for q in self._bad_sweeps()]
        if bad:
            result["warnings"].insert(0, f"The two sweeps of {bad[0]} differ. Measure again in a quieter room.")
        if lfe & set(groups):
            result["warnings"].append(f"In this profile {' and '.join(names[b] for b in sorted(lfe & set(groups)))} plays only the LFE channel, so its level is left alone. Set that with the receiver's test tone.")
        if keep:
            result["warnings"].append(f"{self._profile_name(cfg, cfg.profiles.default_id)} uses the same polarity, difference between left and right delays, and EQ cuts. They stay as they are here.")
        if own and lfe & set(groups) and result["cuts"]:
            result["warnings"].append("The EQ cuts also make the LFE a little quieter. Check the subwoofer's level with the receiver's test tone after Apply.")
        full = [n for n, places in room.items() if places <= 0]
        if want_cuts and full:
            result["warnings"].append(f"No EQ cuts can be proposed: {' and '.join(full)} already has all of its filters in use, and every sub needs the same cuts.")
        elif want_cuts and count < opt.MAX_CUTS:
            result["warnings"].append(f"Only {count} EQ cut(s) could be proposed: the other filter places are in use.")
        result.update(cuts_possible=not full, for_profile=self._target_profile(cfg, profile_id), low_pass=self._low_pass_note(cfg), sound_id=self.meta.get("sound_id"), saved_at=self.meta.get("saved_at"))
        result.update(names=names, profile_id=profile_id if other else "", tuned=[g for g, x in groups.items() if x.free], positions=counted, cuts_asked=bool(want_cuts), made_at=_now(), with_mains=with_mains, own_subs=own)
        now = self.cfg
        result["loudness_db"] = round(self._mains_db(self._applied(now, result), result["for_profile"]) - self._mains_db(now, result["for_profile"]), 1)
        self.settings["result"] = result
        self._save()
        logger.info("%s: found %s, cuts %s; unevenness %s", FLASH, result["settings"], result["cuts"], {k: v["unevenness"] for k, v in result["metrics"].items()})
        return result

    def _pair_text(self, x: dict) -> str:
        """What only the user's hands can change: Hydra sets both subs of a pair alike."""
        gain = f"unevenness {x['now']['unevenness']:.1f} → {x['then']['unevenness']:.1f}, late bass {x['now']['late_db']:.0f} → {x['then']['late_db']:.0f} dB"
        name = self.label(x["target"])
        if x["kind"] == "wires":
            return f"{name} would fit better the other way round ({gain}). Switch its amplifier off, then swap + and − on its speaker wire, or on an active sub set the phase switch to 180. If they are swapped now, put them back. Then measure all subs again."
        return f"{name} would fit better about {opt.PAIR_STEP_DB:.0f} dB quieter than the other one of its pair ({gain}). Turn its amplifier's gain down, then measure all subs again."

    def _bad_sweeps(self) -> list[str]:
        return [f"{self.label(k.split('|')[1])} ({POSITION_NAMES[k.split('|')[0]]})" for k, q in self.meta.get("quality", {}).items() if not q.get("good") and k.split("|")[0] in self.sweeps]

    # ---------------------------------------------------------------- apply and undo
    @staticmethod
    def _stored(cfg: HydraConfig, profile: str):
        """Where a profile's own values are: None for the live settings, else its stored copy."""
        if not profile or not cfg.profiles.enabled or profile == cfg.profiles.active_id:
            return None
        return next((p for p in cfg.profiles.profiles if p.id == profile), False)

    def _values(self, cfg: HydraConfig, profile: str, subs: set[str] | None = None) -> dict[str, Any]:
        """Everything that Apply may change, one entry each."""
        if subs is None:
            subs = {t["bus_id"] for t in self.meta.get("targets", []) if t["bus_id"]}
        stored, out = self._stored(cfg, profile), {}
        prof = cfg.profiles.get(profile) if cfg.profiles.enabled and profile else None
        if prof is not None:
            out["mode||own_subs"] = prof.own_subs
        tuned = dsp_profiles.subs_of(cfg, profile)
        for b in cfg.outputs:
            if b.id not in subs:
                continue
            own = b if stored is None else stored.buses.get(b.id) if stored else None
            if own is not None:
                out |= {f"own|{b.id}|{k}": getattr(own, k) for k in ("delay_ms", "trim_db")}
            if b.id in tuned:
                fit = tuned[b.id].model_dump()
                out |= {f"sub|{b.id}|{k}": fit[k] for k in SUB_FIELDS}
            eq = b.speaker_eq.model_dump()
            eq["bands"] = [x for x in eq["bands"] if not x["room_cut"]]
            out |= {f"eq|{b.id}|{k}": eq[k] for k in EQ_FIELDS}
        rear = cfg.dba if stored is None else stored.dba_rear if stored else None
        if rear is not None:
            data = rear.model_dump()
            out |= {f"rear||{k}": data[k] for k in REAR_FIELDS}
        return out

    def _put(self, cfg: HydraConfig, profile: str, key: str, value) -> None:
        kind, bus_id, name = key.split("|")
        stored = self._stored(cfg, profile)
        if kind == "mode":
            dsp_profiles.set_own_subs(cfg, profile, value)
            return
        if name in ("bands", "cuts", "peq_bands"):
            value = [EQBand.model_validate(b) for b in value]
        if kind == "sub":
            tuned = dsp_profiles.subs_of(cfg, profile)
            setattr(tuned[bus_id], name, value)
            dsp_profiles.set_subs(cfg, profile, tuned)
            return
        if kind == "rear":
            target = cfg.dba if stored is None else stored.dba_rear
        elif kind == "own":
            target = next(b for b in cfg.outputs if b.id == bus_id) if stored is None else stored.buses[bus_id]
        else:
            target = next(b for b in cfg.outputs if b.id == bus_id).speaker_eq
            if name == "bands":
                value = [*value, *(b for b in target.bands if b.room_cut)]
            elif name == "low_cut":
                value = type(target.low_cut).model_validate(value)
        setattr(target, name, value)

    def _applied(self, cfg: HydraConfig, res: dict) -> HydraConfig:
        """The settings with a result in them. ``cfg`` stays as it is."""
        new = cfg.model_copy(deep=True)
        self._mark_own_cuts(new)
        self._put_result(new, res)
        return HydraConfig.model_validate(new.model_dump())

    def _mains_db(self, cfg: HydraConfig, profile: str = "") -> float:
        """How much the outputs are turned down together so that no EQ boost can clip. It is the same for
        every output, the main speakers included, and depends on the subs' level and EQ."""
        c = cfg.model_copy(deep=True)
        if stored := self._stored(c, profile):
            dsp_profiles.apply(c, stored)
        built = mc_mod.build_multichannel_camilladsp_config(c, "input_a", capture_rate=int(mc_mod.fixed_rate(c) or 96000))["filters"]
        routed = mc_mod.routed_bus_ids(c, "input_a")
        bus = next((b.id for b in c.outputs if b.id in routed), "")
        return sum(float(built[f]["parameters"]["gain"]) for n in ("dsp_headroom", "eq_headroom", "spk_headroom", "balance") if (f := f"{bus}_{n}") in built)

    @staticmethod
    def _louder(change: float, what: str) -> dict:
        return {"ok": False, "louder_db": change, "text": f"{what} makes everything {change:.1f} dB louder, the main speakers and movies too. Turn the volume down first."}

    def apply_problem(self) -> str:
        """Why the result on the page may not be applied (any more), or ""."""
        res = self.settings["result"]
        if not res:
            return ""
        cfg = self.cfg
        if "for_profile" not in res:
            return "This result is from an older version. Press Find the best settings again."
        if not res["profile_id"] and res["for_profile"] != self._target_profile(cfg):
            return f"This result was found for the profile {self._profile_name(cfg, res['for_profile'])}, and another one is in use now. Switch back, or press Find the best settings again."
        if res["profile_id"] and res["profile_id"] == self._target_profile(cfg):
            return "The profile was changed after this result was found. Press Find the best settings again."
        try:
            now = self._profile_cfg(res["profile_id"], res.get("own_subs"))[0]
        except Refused as exc:
            return str(exc)
        if not self.sweeps or res["saved_at"] != self.meta.get("saved_at") or self._sound_id(now) != res["sound_id"] or res.get("low_pass", self._low_pass_note(now)) != self._low_pass_note(now):
            return "The sweeps or a subwoofer's filters changed after this result was found. Measure again, or press Find the best settings again."
        return ""

    @staticmethod
    def _profile_name(cfg: HydraConfig, profile_id: str) -> str:
        return next((p.name for p in cfg.profiles.profiles if p.id == profile_id), profile_id or "without profiles")

    async def apply(self, sure: bool = False) -> dict:
        """``sure``: the user knows that everything gets louder."""
        res = self.settings["result"]
        if not res:
            raise Refused("There is no result to apply.")
        if self.stage in ("sweeping", "noise", "starting", "ending"):
            raise Refused("Wait until the current step is finished, or press STOP.")
        if why := self.apply_problem():
            raise Refused(why)
        old, profile = self.cfg, res["for_profile"]
        cfg = self._applied(old, res)
        louder = round(self._mains_db(cfg, profile) - self._mains_db(old, profile), 1)
        if louder > LOUDER_DB and not sure:
            return self._louder(louder, "Apply")
        before, after = self._values(old, profile), self._values(cfg, profile)
        changes = {k: [v, after[k]] for k, v in before.items() if after.get(k) != v}
        notes = []
        if not res["profile_id"] and REAR in res["settings"] and not self._movies(cfg):
            self._mark_plan(cfg)
        if cfg.profiles.enabled and not res.get("own_subs"):
            others = [p.name for p in cfg.profiles.profiles if p.captured and p.id != profile and not p.own_subs]
            if others and any(k.startswith("sub|") and not k.endswith("|cuts") for k in changes):
                notes.append(f"{' and '.join(others)} uses the same polarity and left/right delays. Tune it again after this one.")
        if changes:  # pressed twice: the settings from before the first time stay in the list
            entry = {"at": _now(), "profile": profile, "changes": changes, "own_cuts": self.settings["own_cuts"], "applied": self.settings["applied"], "loudness_db": louder}
            self.settings["history"] = [*self.settings["history"], entry][-KEEP_UNDO:]
        self.settings.update(applied={"at": _now(), "settings": res["settings"], "cuts": res["cuts"], "profile_id": res["profile_id"], "loudness_db": louder, "notes": notes}, check=None)
        if res["cuts_asked"]:  # known for good: an older page can send them back without their mark
            made = [EQBand(type="Peaking", room_cut=True, **c).model_dump() for c in res["cuts"]]
            self.settings["own_cuts"] = [*(b for b in self.settings["own_cuts"] if b not in made), *made][-KEEP_CUTS:]
        return await self._take_effect(cfg, "applied")

    def _mark_plan(self, cfg: HydraConfig) -> None:
        """The rear sub is calibrated now: Calibration Plan, step 1."""
        from app import calibration as cal

        cal.store_for(self.state.config_store.path).mark("dba_calibrated", cal.dba_alignment(cfg))

    def _put_result(self, cfg: HydraConfig, res: dict) -> None:
        """Write a result where its profile keeps its values: live, or in the profile's stored copy."""
        target, stored = res["for_profile"], self._stored(cfg, res["for_profile"])
        if (own := res.get("own_subs")) is not None:
            dsp_profiles.set_own_subs(cfg, target, own)
        keep = self._movies(cfg, target) and not own
        cuts = [EQBand(type="Peaking", room_cut=True, **c) for c in res["cuts"]]
        measured = {t["bus_id"] for t in self.meta["targets"] if t["bus_id"]}
        for b in cfg.outputs:
            level = b if stored is None else stored.buses.get(b.id)
            if b.id not in measured or level is None:
                continue
            eq, s = b.speaker_eq, res["settings"].get(b.id) if b.id != self.meta["anchor"] else None
            tuned = dsp_profiles.subs_of(cfg, target)
            if keep:
                if s:
                    level.delay_ms, level.trim_db = round(max(0.0, s["left_ms"] - (tuned[b.id].left_delay_ms if eq.enabled else 0.0)), 2), s["trim_db"]
                continue
            if not eq.enabled and (cuts or (s and s["left_ms"] != s["right_ms"])):
                self._wake(cfg, b)
                tuned = dsp_profiles.subs_of(cfg, target)
            fit = tuned[b.id]
            if s:
                base = min(s["left_ms"], s["right_ms"])
                level.delay_ms, level.trim_db, fit.polarity_inverted = round(base, 2), s["trim_db"], s["inverted"]
                fit.left_delay_ms, fit.right_delay_ms = round(s["left_ms"] - base, 2), round(s["right_ms"] - base, 2)
            if res["cuts_asked"]:
                fit.cuts = [c.model_copy() for c in cuts]
            dsp_profiles.set_subs(cfg, target, tuned)
        levels = (res.get("bass_vs_mains") or {}).get("levels") or {}
        for b in cfg.outputs:
            level = b if stored is None else stored.buses.get(b.id)
            if b.id in levels and level is not None:
                level.trim_db = levels[b.id]
        rear = cfg.dba if stored is None else stored.dba_rear
        if rear is None:
            return
        if REAR in levels:
            rear.absorption_trim_db = levels[REAR]
        if s := res["settings"].get(REAR):
            rear.rear_delay_ms, rear.absorption_trim_db, rear.polarity_inverted = s["left_ms"], s["trim_db"], s["inverted"]
        if res["cuts_asked"] and any(t["id"] == REAR for t in self.meta["targets"]):
            bands = [*(b for b in rear.peq_bands if not b.room_cut), *cuts]
            if len(bands) <= 3:  # more only when the rear sub is off here, so its places were not counted
                rear.peq_bands = bands

    @staticmethod
    def _wake(cfg: HydraConfig, bus) -> None:
        """Switch a speaker EQ on that was off with old values in it: those must not come alive, in any profile."""
        eq = bus.speaker_eq
        eq.enabled, eq.left_delay_ms, eq.right_delay_ms, eq.low_cut.enabled = True, 0.0, 0.0, False
        eq.bands = [b for b in eq.bands if not b.room_cut]
        for band in eq.bands:
            band.enabled = False
        for kept in [cfg.profiles.shared_subs, *(p.subs for p in cfg.profiles.profiles)]:
            if bus.id in kept:
                kept[bus.id] = kept[bus.id].model_copy(update={"left_delay_ms": 0.0, "right_delay_ms": 0.0, "cuts": []})

    def _undone(self, cfg: HydraConfig, entry: dict) -> tuple[HydraConfig, int]:
        """The settings without one Apply, and how many values were left alone because the user changed
        them since. The values are put back where they are now: live, or in the profile's stored copy."""
        new = cfg.model_copy(deep=True)
        changes = dict(entry["changes"])
        subs = {k.split("|")[1] for k in changes}  # the sweeps may be deleted by now
        now, kept = self._values(new, entry["profile"], subs), 0
        if (mode := changes.pop("mode||own_subs", None)) and now.get("mode||own_subs") == mode[1]:
            self._put(new, entry["profile"], "mode||own_subs", mode[0])
            if not mode[0]:  # back to the shared ones, which Apply never touched
                changes = {k: v for k, v in changes.items() if not k.startswith("sub|")}
        for key, (old, applied) in changes.items():
            if key not in now:
                kept += 1
            elif now[key] == applied:
                self._put(new, entry["profile"], key, old)
            elif key.endswith(("bands", "cuts")):  # filters added by hand since then stay
                added = [b for b in applied if b not in old]
                bands = [b for b in now[key] if b not in added]
                self._put(new, entry["profile"], key, [*bands, *(b for b in old if b not in applied and b not in bands)])
            elif now[key] != old:
                kept += 1
        return HydraConfig.model_validate(new.model_dump()), kept

    async def undo(self, sure: bool = False) -> dict:
        if not self.settings["history"]:
            raise Refused("There is nothing to undo.")
        if self.stage in ("sweeping", "noise", "starting", "ending"):
            raise Refused("Wait until the current step is finished, or press STOP.")
        entry, old = self.settings["history"][-1], self.cfg
        cfg, kept = self._undone(old, entry)
        louder = round(self._mains_db(cfg, entry["profile"]) - self._mains_db(old, entry["profile"]), 1)
        if louder > LOUDER_DB and not sure:
            return self._louder(louder, "Undo")
        self.settings.update(history=self.settings["history"][:-1], own_cuts=entry["own_cuts"], applied=entry["applied"], check=None)
        res = await self._take_effect(cfg, "undone")
        if kept and not res["warning"]:
            res["warning"] = f"The old settings are back, except {kept} that you changed after Apply. Those stay as you set them."
        return res

    async def _take_effect(self, cfg: HydraConfig, word: str) -> dict:
        if found := mc_mod.problems(cfg):
            raise Refused(found[0])
        self.state.config_store.save(cfg)
        self._save()
        logger.info("%s: %s", FLASH, word)
        warning = ""
        if self.hold is None:
            switcher = getattr(self.state, "profile_switcher", None)
            if switcher is not None:
                await switcher.apply_live_fields("subwoofer tuning")
        elif self.rig is not None:
            self._rig_changed = True  # built from the old settings; opened again for the next step
        if cfg.dba.enabled and cfg.dba.paired_slave_ip and cfg.system.node_role == "master":
            try:
                async with self._rear_lock:
                    took = await self._push_rear(**({"rear_muted": True} if self.stage == "stopped" else {}))
                if abs(took.get("absorption_trim_db", cfg.dba.absorption_trim_db) - cfg.dba.absorption_trim_db) > 0.05:
                    warning = f"The rear box has its own level limit and plays at {took['absorption_trim_db']:+.1f} dB, not {cfg.dba.absorption_trim_db:+.1f} dB. Raise its amplifier instead, then measure again."
            except Exception as exc:
                warning = f"Saved, but the rear box did not answer ({exc}). It gets the settings when you press Apply again."
                logger.warning("%s: %s", FLASH, warning)
        return {"ok": True, "warning": warning}

    # ---------------------------------------------------------------- MIMO-EQ
    def _mimo_place(self, cfg: HydraConfig, p: str) -> str:
        """Why this place cannot count for MIMO-EQ, or ""."""
        if "low_pass" not in self.meta.get("settings_at", {}).get(p, {}) or self.top_hz(p) < mimo.MIN_TOP_HZ:
            return "measured with an older version, up to 200 Hz only. Measure all subs there again"
        if p not in self.mains:
            return "needs the REW sweeps of your main speakers"
        if not self._mains_fit(cfg, p):
            return "needs new REW sweeps of your main speakers: their crossover or EQ was changed"
        at = self.meta.get("mains_at", {}).get(p, {})
        if at.get("older"):
            return "needs new REW sweeps of your main speakers: the subs were measured again after them"
        if not at.get("timing_ok"):
            return "needs new REW sweeps of your main speakers: their timing does not fit well enough"
        return ""

    def _mimo_problem(self, cfg: HydraConfig) -> str:
        if not mimo_play.is_music(cfg):
            return f"MIMO-EQ is for streamed music. Switch to the DSP profile {self._profile_name(cfg, cfg.profiles.default_id)} first."
        if "seat" not in self.sweeps:
            return "Measure at the main seat first."
        if self._sound_id(cfg) != self.meta.get("sound_id"):
            return "A subwoofer's speaker EQ or filter was changed after the sweeps. Measure again."
        if cfg.audio.latency_mode != "standard":
            return "MIMO-EQ needs the Standard latency setting."
        if any(t["id"] == REAR for t in self.meta["targets"]) and cfg.dba.stereo_dba:
            return "MIMO-EQ does not work with a stereo rear array."
        if why := self._mimo_place(cfg, "seat"):
            return f"The main seat {why}." if why.startswith("needs") else f"The main seat was {why}."
        return ""

    def mimo_view(self, cfg: HydraConfig) -> dict[str, Any]:
        found = self.settings["mimo"]
        return {
            "problem": self._mimo_problem(cfg),
            "search": self._search_view(),
            "check": self.settings["mimo_check"], "check_problem": self._mimo_check_problem(cfg),
            "room_eq": cfg.mimo.room_eq, "room_eq_outputs": self._room_eq_outputs(cfg), "presets": [{"id": p.id, "name": p.name} for p in cfg.eq_presets],
            "places": [{"id": p, "name": self.seat_name(p), "done": p in self.sweeps, "problem": self._mimo_place(cfg, p) if p in self.sweeps else ""} for p in MUSIC_CLOUD],
            "result": found,
            "result_old": bool(found) and (found["saved_at"] != self.meta.get("saved_at") or found["sound_id"] != mimo_play.sound_id(cfg, found["used"])),
            "made": bool(cfg.mimo.filters), "made_at": cfg.mimo.made_at,
            "on": cfg.mimo.enabled, "plays": mimo_play.active(cfg, "input_a") is not None,
            "why_not": mimo_play.problem(cfg) if cfg.mimo.filters else "",
            "outputs": [{"id": b.id, "name": b.name} for b in cfg.outputs if any(t["bus_id"] == b.id for t in self.meta.get("targets", []))] + ([{"id": REAR, "name": "Rear DBA sub"}] if any(t["id"] == REAR for t in self.meta.get("targets", [])) else []),
        }  # fmt: skip

    def _mimo_input(self, cfg: HydraConfig, used: list[str], positions: list[str], mains: bool = True) -> tuple[opt.Grid, list[mimo.Place], list[mimo.Source], dict[str, dict]]:
        """What every place hears from each sub alone, and from everything that is not filtered.
        ``mains`` False: only the subs, as in a check sweep."""
        grid = opt.Grid(next(iter(self.sweeps["seat"].values())).fs)
        f, groups, cuts = grid.f, self._groups(cfg), self._cuts_in_use(cfg)
        marked = cfg.model_copy(deep=True)
        self._mark_own_cuts(marked)
        rear_cuts = opt.cut_response(f, [{k: getattr(b, k) for k in ("freq", "gain", "q")} for b in marked.dba.peq_bands if b.room_cut and b.enabled])
        targets = {t["id"]: t for t in self.meta["targets"] if (t["bus_id"] or REAR) in groups}
        filtered = {i: t for i, t in targets.items() if (t["bus_id"] or REAR) in used}
        low_pass = self._low_passes(cfg)
        cut = opt.cut_response(f, cuts) if cuts else np.ones(len(f))
        places = []
        for p in positions:
            model = self._model([p], mains, cfg=cfg).with_cuts(cuts)
            now = model.sides(groups)
            others = model.sides({k: g for k, g in groups.items() if k not in used})
            alone = [model.mains[0][side] if mains else np.zeros(len(f), complex) for side in ("left", "right")]
            subs = {}
            for i, t in filtered.items():
                key, then = t["bus_id"] or REAR, self._measured_at(p)
                if key == REAR:  # its box goes on doing what it does now; it plays half of either channel
                    ir = self._moved(self._crossed(p, i, self.sweeps[p][i], low_pass), "both", groups[REAR], self._measured_group(REAR, then))
                    subs[i] = grid.spectrum(ir) * 0.5 * rear_cuts
                else:
                    trim = opt.Group(key, trim_db=groups[key].trim_db)
                    subs[i] = grid.spectrum(self._moved(self.sweeps[p][i], t["side"], trim, self._measured_group(key, then)))
            places.append(mimo.Place(p, 2.0 if p == "seat" else 1.0, subs, tuple(others), tuple(alone), tuple(now)))
        sources = []
        for i, t in filtered.items():
            stereo = t["left"] != t["right"]
            if t["id"] == REAR:
                sources.append(mimo.Source(i, 1.0, 1.0, boost_db=0.0, now=np.ones((2, len(f)), complex)))
                continue
            g = groups[t["bus_id"]]
            ms = g.right_ms if t["side"] == "right" else g.left_ms
            open_ = opt.low_pass_response(f, CrossoverFilter.model_validate(self._measured_at("seat")["low_pass"][g.id]))
            today = opt.low_pass_response(f, low_pass[g.id]) / open_ * cut * np.exp(-2j * np.pi * f * ms / 1000) * (-1 if g.inverted else 1)
            sources.append(mimo.Source(i, t["left"], t["right"], t["side"] if stereo else "", now=np.array([t["left"] * today, t["right"] * today])))
        return grid, places, sources, filtered

    def mimo_find(self, used: list[str], lead_ms: float = 30.0, strength: str = "normal", bass_db: float = 0.0) -> dict:
        """Work out the filters, and wait for them. Nothing plays differently until ``mimo_switch``."""
        ask = self._mimo_ask(used, lead_ms, strength, bass_db)
        return self._mimo_found(ask, mimo.solve(*ask["input"]))

    def _search_view(self) -> dict | None:
        """``quiet_s``: how long the search has not made a step. It normally makes several a second."""
        s = self.search
        if s is None:
            return None
        now = time.monotonic()
        return {**s, "seconds": round(s["seconds"] if s["error"] else now - s["seconds"]), "heard": None, "quiet_s": 0 if s["error"] else round(now - s["heard"])}

    def _searching(self) -> bool:
        return self.search is not None and not self.search["error"]

    async def mimo_start(self, used: list[str], lead_ms: float = 30.0, strength: str = "normal", bass_db: float = 0.0) -> None:
        """The same in a process of its own, with progress in ``view()``, and ``mimo_cancel``."""
        if self._searching():
            raise Refused("Hydra is searching already.")
        self.search = {"part": 0, "parts": 0, "done": 0.0, "seconds": time.monotonic(), "heard": time.monotonic(), "error": ""}
        try:
            ask = await asyncio.to_thread(self._mimo_ask, used, lead_ms, strength, bass_db)
        except BaseException:
            self.search = None
            raise
        self._search_task = asyncio.create_task(self._mimo_search(ask))

    async def _mimo_search(self, ask: dict) -> None:
        proc, began = None, self.search["seconds"]
        with tempfile.TemporaryDirectory(prefix="hydra_mimo_") as tmp:
            folder = Path(tmp)
            try:
                await asyncio.to_thread(mimo_job.pack, folder / "in.npz", *ask["input"])
                threads = dict.fromkeys(("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"), str(mimo_job.CORES))
                errors = folder / "errors.txt"
                with errors.open("wb") as err:
                    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "app.measure.mimo_job", tmp, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=err, cwd=BACKEND, env={**os.environ, **threads})
                    async for line in proc.stdout:
                        self.search.update({k: v for k, v in json.loads(line).items() if k in ("part", "parts", "done")} | {"heard": time.monotonic()})
                    code = await proc.wait()
                if code:
                    logger.error("%s: the search for MIMO-EQ filters ended with %s: %s", FLASH, code, errors.read_text(errors="replace")[-2000:])
                    raise RuntimeError("The search ended with an error. See the log.")
                res = await asyncio.to_thread(mimo_job.load, folder / "out.npz")
                await asyncio.to_thread(self._mimo_found, ask, res)
                logger.info("%s: the search took %.0f s", FLASH, time.monotonic() - began)
                self.search = None
            except asyncio.CancelledError:
                self.search = None
                logger.info("%s: the search for MIMO-EQ filters was cancelled after %.0f s", FLASH, time.monotonic() - began)
                raise
            except Exception as exc:
                logger.exception("%s: the search for MIMO-EQ filters failed", FLASH)
                self.search.update(error=str(exc) or type(exc).__name__, seconds=time.monotonic() - began)
            finally:
                if proc is not None and proc.returncode is None:
                    proc.kill()
                    await proc.wait()

    async def mimo_cancel(self) -> None:
        """Whatever was found before stays."""
        task, self._search_task = self._search_task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait([task])
        self.search = None

    def _mimo_ask(self, used: list[str], lead_ms: float, strength: str, bass_db: float) -> dict:
        """Everything the search needs, as it is now."""
        if self.stage == "sweeping":
            raise Refused("Wait until the sweeps are finished.")
        cfg = self.cfg
        if why := self._mimo_problem(cfg):
            raise Refused(why)
        groups = self._groups(cfg)
        used = [i for i in dict.fromkeys(used) if i in groups]
        if not used:
            raise Refused("Choose at least one subwoofer.")
        positions = [p for p in MUSIC_CLOUD if p in self.sweeps and not self._mimo_place(cfg, p)]
        grid, places, sources, targets = self._mimo_input(cfg, used, positions)
        return {
            "input": (grid, places, sources, lead_ms, strength, bass_db), "cfg": cfg, "used": used, "positions": positions, "targets": targets,
            "saved_at": self.meta.get("saved_at"),
        }  # fmt: skip

    def _mimo_found(self, ask: dict, res: mimo.Result) -> dict:
        _grid, _places, sources, lead_ms, strength, bass_db = ask["input"]
        cfg, used, positions, targets = ask["cfg"], ask["used"], ask["positions"], ask["targets"]
        report, warnings = res.report, []
        if len(positions) < 3:
            warnings.append("Only measured at " + ("one place" if len(positions) == 1 else "two places") + ", so the filters can fit that spot and be wrong a foot away, and Hydra cannot test that. Five to seven places around your head are much better.")
        elif not report["better"]:
            warnings.append(NOT_BETTER)
        if report["early_db"]["then"] > max(-15.0, report["early_db"]["now"] + 3.0):
            warnings.append("Some bass would be heard before the main speakers (pre-echo). Choose a shorter delay of the main speakers, or Gentle.")
        for t, db in report["drive_db"].items():
            limit = next(s.boost_db for s in sources if s.id == t)
            if db > limit - 0.2:
                report.setdefault("at_limit", []).append(self.label(t))
        peaks = self._mimo_peaks(cfg, res, targets)
        found = {
            **report, "used": used, "positions": [{"id": p, "name": self.seat_name(p)} for p in positions], "lead_ms": lead_ms, "strength": strength, "bass_db": bass_db, "peaks": peaks,
            "names": {t: self.label(t) for t in targets}, "warnings": warnings, "saved_at": ask["saved_at"], "sound_id": mimo_play.sound_id(cfg, used), "made_at": _now(),
        }  # fmt: skip
        buf = io.BytesIO()
        np.savez_compressed(buf, first=res.first, step=res.step_hz, **{f"taps|{k}": v for k, v in res.taps.items()})
        write_safely(self.folder / MIMO_FILE, buf.getvalue())
        self.settings["mimo"] = json.loads(json.dumps(found, default=float))
        self._save()
        logger.info("%s: MIMO-EQ filters for %s from %d place(s): now %s, then %s, untested %s", FLASH, used, len(positions), report["now"], report["then"], report["untested"])
        return self.settings["mimo"]

    @staticmethod
    def _mimo_peaks(cfg: HydraConfig, res: mimo.Result, targets: dict[str, dict]) -> dict[str, float]:
        """The strongest signal each output can get, through filters, speaker EQ and level (dB)."""
        f = np.arange(1.0, 500.0, 1.0)
        out = {}
        for i, t in targets.items():
            h = np.abs(mimo.response(res, i, f))
            if not t["bus_id"]:
                out[i] = float(20 * np.log10(h.max() + 1e-6))
                continue
            b = next(x for x in cfg.outputs if x.id == t["bus_id"])
            boost = np.zeros(len(f))
            for x in b.speaker_eq.bands if b.speaker_eq.enabled else []:
                if x.enabled and not x.room_cut and x.channel in ("both", t["side"]):
                    boost += np.array(opt.biquad_magnitude_db(x.type, x.freq, x.gain, x.q, f))
            out[i] = float((20 * np.log10(h.sum(axis=0) + 1e-6) + boost).max() + min(0.0, b.trim_db))
        return {k: round(v, 2) for k, v in out.items()}

    async def mimo_switch(self, on: bool, sure: bool = False) -> dict:
        """Play the filters that were found (or the ones in use before), or the normal tuning again."""
        if self.stage in ("sweeping", "noise", "starting", "ending"):
            raise Refused("Wait until the current step is finished, or press STOP.")
        old = self.cfg
        cfg, found = old.model_copy(deep=True), self.settings["mimo"]
        if on:
            if found and found["made_at"] != old.mimo.made_at:
                if found.get("better") is False:
                    raise Refused(NOT_BETTER)
                self._mimo_fresh(old, found)
                cfg.mimo = await asyncio.to_thread(self._mimo_files, old, found)
            cfg.mimo.enabled = True
            if why := mimo_play.problem(cfg):
                raise Refused(why)
        else:
            cfg.mimo.enabled = False
        louder = round(self._mains_db(cfg) - self._mains_db(old), 1)
        if louder > LOUDER_DB and not sure:
            return self._louder(louder, "This")
        res = await self._take_effect(cfg, f"MIMO-EQ {'on' if on else 'off'}")
        keep = {Path(p).name for f in cfg.mimo.filters for p in (f.left_path, f.right_path)}
        for path in default_impulses_dir().glob("mimo_*.wav"):
            if path.name not in keep:
                path.unlink(missing_ok=True)
        return {**res, "loudness_db": louder}

    def _mimo_fresh(self, cfg: HydraConfig, found: dict) -> None:
        if found["sound_id"] != mimo_play.sound_id(cfg, found["used"]) or found["saved_at"] != self.meta.get("saved_at"):
            raise Refused("The sweeps or a speaker setting changed after these filters were found. Press Find the filters again.")

    @staticmethod
    def _room_eq_outputs(cfg: HydraConfig) -> list[dict]:
        """The outputs that play streamed music, and what Room EQ each has with the normal tuning."""
        names, routed = {p.id: p.name for p in cfg.eq_presets}, mc_mod.routed_bus_ids(cfg, "input_a")
        return [{"id": b.id, "name": b.name, "normal": names.get(b.eq_preset_id or "", "") if b.eq_enabled else ""} for b in cfg.outputs if b.id in routed and b.transport == "local"]

    async def mimo_room_eq(self, chosen: dict[str, str]) -> dict:
        """Room EQ while MIMO-EQ plays: output -> "" (as with the normal tuning), "off" or a preset."""
        if self.stage in ("sweeping", "noise", "starting", "ending"):
            raise Refused("Wait until the current step is finished, or press STOP.")
        cfg = self.cfg.model_copy(deep=True)
        known, presets = {o["id"] for o in self._room_eq_outputs(cfg)}, {p.id for p in cfg.eq_presets}
        if unknown := [k for k, v in chosen.items() if k not in known or (v not in ("", "off") and v not in presets)]:
            raise Refused(f"That output or Room EQ preset does not exist any more ({unknown[0]}). Load the page again.")
        cfg.mimo.room_eq = {k: v for k, v in {**cfg.mimo.room_eq, **chosen}.items() if v and k in known}
        if cfg.mimo.room_eq == self.cfg.mimo.room_eq:
            return {"ok": True}
        return await self._take_effect(cfg, "Room EQ for MIMO-EQ")

    def _mimo_files(self, cfg: HydraConfig, found: dict) -> MimoConfig:
        try:
            with np.load(self.folder / MIMO_FILE, allow_pickle=False) as z:
                res = mimo.Result(float(z["step"]), {k.split("|")[1]: z[k] for k in z.files if k.startswith("taps|")}, int(z["first"]), found["lead_ms"])
        except (OSError, KeyError, ValueError) as exc:
            raise Refused("The filters cannot be read. Press Find the filters again.") from exc
        rate, stamp, filters = int(mc_mod.fixed_rate(cfg) or 96000), hashlib.sha256(found["made_at"].encode()).hexdigest()[:8], []
        for t in self.meta["targets"]:
            if t["id"] not in res.taps:
                continue
            paths = [default_impulses_dir() / f"mimo_{stamp}_{t['id']}_{side}.wav" for side in ("left", "right")]
            for path, data in zip(paths, mimo.render(res, t["id"], rate), strict=True):
                _write_float32_wav(path, data, rate)
            filters.append(MimoFilter(output=t["bus_id"] or REAR, side=t["side"], left_path=str(paths[0]), right_path=str(paths[1]), peak_db=found["peaks"][t["id"]]))
        return MimoConfig(filters=filters, lead_ms=found["lead_ms"], sample_rate=rate, sound_id=found["sound_id"], made_at=found["made_at"], room_eq=cfg.mimo.room_eq)

    # ---------------------------------------------------------------- check sweep
    def check(self) -> None:
        """All subs together, with the saved settings, against what was worked out."""
        self._need("ready")
        if "seat" not in self.sweeps:
            raise Refused("Measure at the main seat first.")
        if self._sound_id(self.cfg) != self.meta.get("sound_id"):
            raise Refused("A subwoofer's filters were changed after the sweeps. Measure again.")
        self._run("sweeping", self._check_all(), "check")

    def _mimo_check_problem(self, cfg: HydraConfig) -> str:
        """Why the subs cannot be checked with the MIMO-EQ filters, or ""."""
        if "seat" not in self.sweeps:
            return "Measure at the main seat first."
        if self._sound_id(cfg) != self.meta.get("sound_id"):
            return "A subwoofer's filters were changed after the sweeps. Measure again."
        if "low_pass" not in self._measured_at("seat") or self.top_hz("seat") < mimo.MIN_TOP_HZ:
            return "The main seat was measured with an older version. Measure all subs there again."
        found = self.settings["mimo"]
        if found and found["made_at"] != cfg.mimo.made_at:
            return "" if found["sound_id"] == mimo_play.sound_id(cfg, found["used"]) and found["saved_at"] == self.meta.get("saved_at") else "The sweeps or a speaker setting changed after these filters were found. Press Find the filters again."
        return mimo_play.problem(cfg)

    def mimo_check(self) -> None:
        """All subs together through the MIMO-EQ filters: the ones just found, else the ones in use.
        They need not be switched on."""
        self._need("ready")
        if why := self._mimo_check_problem(self.cfg):
            raise Refused(why)
        self._run("sweeping", self._check_all(filtered=True), "check")

    def _with_filters(self, cfg: HydraConfig) -> HydraConfig:
        found, cfg = self.settings["mimo"], cfg.model_copy(deep=True)
        if found and found["made_at"] != cfg.mimo.made_at:
            cfg.mimo = self._mimo_files(cfg, found)
        cfg.mimo.enabled = True
        return cfg

    def _mimo_expected(self, cfg: HydraConfig) -> tuple[opt.Grid, dict[str, np.ndarray], float]:
        """What the microphone at the main seat should get from all subs through the filter files, for a left
        and a right sound, and how much louder than plain music a sub can be driven (dB)."""
        grid, (place,), sources, targets = self._mimo_input(cfg, mimo_play.used_outputs(cfg.mimo), ["seat"], mains=False)
        plain = {s.id: s.left + s.right for s in sources}
        early, most = np.exp(2j * np.pi * grid.f * cfg.mimo.lead_ms / 1000), 0.0
        sums = list(place.fixed)
        for m in cfg.mimo.filters:
            key = next(i for i, t in targets.items() if (t["bus_id"] or REAR) == m.output and (m.output == REAR or t["side"] == m.side))
            answers = [mimo.file_response(p, grid.f) for p in (m.left_path, m.right_path)]
            most = max(most, float(sum(np.abs(a) for a in answers).max()) / max(plain[key], 1e-6))
            sums = [s + early * place.subs[key] * a for s, a in zip(sums, answers, strict=True)]
        return grid, dict(zip(("left", "right"), sums, strict=True)), max(0.0, 20 * math.log10(most + 1e-9))

    async def _check_all(self, filtered: bool = False) -> None:
        cfg = await asyncio.to_thread(self._with_filters, self.cfg) if filtered else self.cfg
        self.progress = [{"id": s, "label": f"All subs, {s} sound", "state": "waiting"} for s in ("left", "right")]
        if self._has_rear:
            async with self._rear_lock:
                self._go_on()
                await self._push_rear(rear_muted=False)
        self._rig_changed = True
        await self._open_rig(as_set=True, filtered=cfg if filtered else None)
        groups, louder = self._groups(cfg), 0.0
        if not self._has_rear:
            groups.pop(REAR, None)
        if filtered:
            grid, expected, louder = await asyncio.to_thread(self._mimo_expected, cfg)
        else:
            model, cuts = self._model(["seat"], mains=False), self._cuts_in_use(cfg)
            grid, expected = model.grid, {side: opt.predict(model, groups, cuts, side) for side in ("left", "right")}
        rig = self._rig_now()
        drive = min(rig.max_drive_db, *(self.meta["level_db"][t.id] - rig.common_db for t in self.plan.targets)) - 6 - louder - self.settings["check_softer_db"]
        x = sw.ess(self.plan.rate)
        unit = sw.amplitude(self.full_scale() - 94.0)
        out: dict[str, Any] = {"at": _now()}
        for step in self.progress:
            side = step["id"]
            step["state"], self.message = "running", step["label"]
            if filtered:  # the first two inputs of the test setup are left and right
                feed = {self.plan.targets[side == "right"].id: sw.amplitude(drive)}
            else:
                feed = {t.id: sw.amplitude(drive) * (t.left if side == "left" else t.right) for t in self.plan.targets if (t.bus_id or REAR) in groups}
            await asyncio.to_thread(self._check_path)
            for _try in range(3):
                self._go_on()
                try:
                    rec, start = await asyncio.to_thread(rig.play, feed, x)
                    break
                except ValueError as exc:
                    logger.warning("%s: check sweep: %s", FLASH, exc)
            else:
                raise RuntimeError("Samples keep getting lost. Check the 16i16's USB cable.")
            ir = sw.response(rec[:, 0] / 2147483647.0 * unit, rec[start : start + len(x), 1] / 2147483647.0, start, self.plan.rate, drive + rig.common_db, self.cal)
            out[side] = await asyncio.to_thread(opt.check, grid, expected[side], ir, MIMO_CHECK_HZ if filtered else opt.BAND_HZ)
            step.update(state="done", good=out[side]["matches"])
        out["matches"] = out["left"]["matches"] and out["right"]["matches"]
        if filtered:
            out["made_at"] = cfg.mimo.made_at
        self.settings["mimo_check" if filtered else "check"] = out
        self._save()
        self.message = "The check matches." if out["matches"] else "The check does not match what was worked out."
        logger.info("%s: check sweep%s %s", FLASH, " with the MIMO-EQ filters" if filtered else "", out)

    # ---------------------------------------------------------------- REW
    async def send_to_rew(self, url: str) -> dict:
        from app.audio.rew_client import REWClient, normalize_rew_base_url

        if not self.sweeps:
            raise Refused("There are no sweeps to send.")
        client = REWClient(normalize_rew_base_url(url))
        gone, played = 0, self._low_passes(self.cfg)
        for uuid in self.settings["rew_uuids"]:
            gone += bool(await client.delete_own(uuid))
        self.settings.update(rew_url=url, rew_uuids=[])
        for pos, row in self.sweeps.items():
            for t, ir in row.items():
                level = 94.0 + self._drive(pos, t)
                ir = self._crossed(pos, t, ir, played)
                self.settings["rew_uuids"].append(await client.import_impulse_response(f"Hydra {self.label(t)} ({POSITION_NAMES[pos]})", ir.data, ir.fs, ir.t0, level))
        self._save()
        logger.info("%s: %d sweep(s) sent to REW, %d older one(s) replaced", FLASH, len(self.settings["rew_uuids"]), gone)
        return {"ok": True, "sent": len(self.settings["rew_uuids"]), "replaced": gone}

    async def _from_rew(self, url: str, wanted: dict[str, str]) -> tuple[dict[str, Impulse], list[str]]:
        from app.audio.rew_link import source

        client = source(self.state, url)
        payloads = {name: await client.get_impulse_response(uuid) for name, uuid in wanted.items()}
        self.settings["rew_url"] = url
        self._save()
        warnings = check_timing({n: {k: v for k, v in p.items() if k != "data"} for n, p in payloads.items()}) if len(wanted) > 1 else []
        return {n: await asyncio.to_thread(decode_impulse, p) for n, p in payloads.items()}, warnings

    def _as_played(self, target: str, position: str) -> Impulse:
        """A sub's sweep with the delay, level and polarity that music gets now."""
        if target not in self.sweeps.get(position, {}):
            raise Refused("Measure this sub at that position first.")
        ir = self._crossed(position, target, self.sweeps[position][target], self._low_passes(self.cfg))
        t = next(x for x in self.meta["targets"] if x["id"] == target)
        g = self._groups(self.cfg).get(t["bus_id"] or REAR)
        m = self._measured_group(t["bus_id"] or REAR, self._measured_at(position))
        if g is None:
            raise Refused("This sub is muted in the profile in use.")
        return self._moved(ir, t["side"], g, m)

    async def compare_rew(self, url: str, uuid: str, target: str, position: str = "seat") -> dict:
        """The same sub measured by hand in REW: is the shape the same? (Level and time may differ.)"""
        ours = self._as_played(target, position)
        rew, _w = await self._from_rew(url, {"rew": uuid})
        return await asyncio.to_thread(self._shape, ours, rew["rew"])

    @staticmethod
    def _shape(ours: Impulse, rew: Impulse) -> dict:
        b = opt.bridge(ours, rew)
        moved = opt.resample(opt.through_bridge(rew, b), ours.fs, ours.t0, len(ours.data))
        freqs, a = sw.curve(ours, 20.0, 100.0, 12)
        _f, c = sw.curve(moved, 20.0, 100.0, 12)
        shift = float(np.median(np.array(c) - np.array(a)))
        diff = [round(y - x - shift, 2) for x, y in zip(a, c, strict=True)]
        worst = max(abs(d) for d in diff)
        b["timing_ms"] = opt.timing_error_ms(ours, moved, 150.0)
        return {**b, "freqs_hz": freqs, "difference_db": diff, "worst_db": round(worst, 2), "matches": worst <= 1.0}

    async def _check_range(self, url: str, wanted: dict[str, str]) -> None:
        """REW says what a sweep covers. One that stops too early would look like a hole."""
        from app.audio.rew_link import source

        rows = await source(self.state, url).ranges(list(wanted.values()))
        low, high = MAINS_RANGE_HZ
        for name, uuid in wanted.items():
            start, end = rows.get(uuid, (None, None))
            if (start is not None and start > low) or (end is not None and end < high):
                raise Refused(f"The REW sweep of the {name} covers {start or 0:.0f} to {end or 0:.0f} Hz. Sweep from 15 to 300 Hz.")

    async def add_mains(self, url: str, left: str, right: str, sub: str, target: str, position: str = "seat", sub2: str = "", target2: str = "") -> dict:
        """Join main speaker sweeps made by hand in REW, through a sub that was measured both ways.
        ``sub2``, ``target2``: another sub measured both ways, which only checks the timing."""
        if len({left, right, sub}) != 3 or (sub2 and sub2 in (left, right, sub)):
            raise Refused("Choose different REW sweeps.")
        if sub2 and target2 == target:
            raise Refused("The second sub must be another one than the first.")
        ours = self._as_played(target, position)
        await self._check_range(url, {"left main speaker": left, "right main speaker": right})
        rew, warnings = await self._from_rew(url, {"left": left, "right": right, "sub": sub, **({"sub2": sub2} if sub2 else {})})
        shape = await asyncio.to_thread(self._shape, ours, rew["sub"])
        if shape["worst_db"] > 3.0:
            raise Refused(f"REW's sweep of {self.label(target)} does not look like Hydra's (up to {shape['worst_db']:.1f} dB apart). Same microphone place, Room EQ off, only this sub playing?")
        if not shape["matches"]:
            warnings.append(f"The two sweeps of {self.label(target)} differ by up to {shape['worst_db']:.1f} dB, so the join is less exact.")
        if abs(shape["timing_ms"]) > JOIN_MAX_MS:
            raise Refused(f"The timing of REW's sweep of {self.label(target)} does not fit Hydra's: {abs(shape['timing_ms']):.1f} ms apart at some frequencies. Use the same timing reference for all three sweeps and do not move the microphone, then take them again.")
        if abs(shape["timing_ms"]) > JOIN_OK_MS:
            warnings.append(f"The timing of the two sweeps of {self.label(target)} differs by up to {abs(shape['timing_ms']):.1f} ms. That is good enough for Subwoofer Tuning, but not for MIMO-EQ.")
        join = {k: shape[k] for k in ("level_db", "delay_ms", "inverted")}
        second = None
        if sub2:
            other = await asyncio.to_thread(self._shape, self._as_played(target2, position), rew["sub2"])
            second = round(other["delay_ms"] - shape["delay_ms"], 2)
            if other["inverted"] != shape["inverted"] or abs(second) > JOIN_MAX_MS:
                raise Refused(f"{self.label(target)} and {self.label(target2)} do not give the same timing ({abs(second):.1f} ms apart). Are the two REW sweeps the ones of these subs, with the same timing reference?")
            if abs(second) > TWO_JOINS_MS:
                warnings.append(f"The two subs give a timing that differs by {abs(second):.2f} ms. Up to {TWO_JOINS_MS:g} ms is good for MIMO-EQ.")
        good = abs(shape["timing_ms"]) <= JOIN_OK_MS and (second is None or abs(second) <= TWO_JOINS_MS)
        self.mains[position] = {s: await asyncio.to_thread(opt.resample, opt.through_bridge(rew[s], join), ours.fs, ours.t0, len(ours.data)) for s in ("left", "right")}
        self.meta.setdefault("mains_at", {})[position] = {**self._mains_now(self.cfg), "timing_ok": good}
        self.meta["bridge"] = {**join, "timing_ms": shape["timing_ms"], "second_ms": second, "worst_db": shape["worst_db"], "target": target, "position": position, "at": _now()}
        self.settings["result"] = None
        self._save()
        await asyncio.to_thread(self._save_sweeps)
        logger.info("%s: main speaker sweeps joined at %s: %s", FLASH, position, self.meta["bridge"])
        return {"ok": True, "bridge": self.meta["bridge"], "warnings": warnings}


    # Many REW sweeps at once, found by their names: "seat - main left", "left - SVS right".
    def rew_names(self) -> list[dict]:
        """How to name the REW sweeps of each measured place. Two subs away from the network play each time the
        same way, so those come first."""
        out = []
        for p in POSITIONS:
            if p not in self.sweeps or p == "check":
                continue
            subs = sorted(self.sweeps[p], key=lambda t: t == REAR)[:2]
            word = REW_PLACES[p][0]
            out.append({"position": p, "name": self.seat_name(p), "names": [f"{word} - main left", f"{word} - main right", *(f"{word} - {self.label(t)}" for t in subs)]})
        return out

    def _rew_read(self, title: str) -> tuple[str, str] | None:
        """(place, "left" | "right" | a sub's id) from a sweep's name, or None: it is another sweep."""
        words = [w for w in re.findall(r"[a-z0-9]+", title.lower()) if not re.fullmatch(r"t\d+", w)]
        for place, starts in REW_PLACES.items():
            for start in starts:
                n = len(start.split())
                if words[:n] != start.split():
                    continue
                rest = [w for w in words[n:] if w not in ("sub", "only", "alone")]
                if sorted(rest) in (["left", "main"], ["main", "right"]):
                    return place, "left" if "left" in rest else "right"
                for t in self.sweeps.get(place, {}):
                    if rest and sorted(rest) == sorted(w for w in re.findall(r"[a-z0-9]+", self.label(t).lower()) if w != "sub"):
                        return place, t
        return None

    def _label_read(self, label: dict) -> tuple[str, str] | None:
        """The same from what the user chose on the page REW Sweeps. A click on the floor plan means the
        measured place whose own note is nearest. Higher and lower look alike there, so they need a name."""
        what = str(label.get("speaker") or "")
        what = {"left_main": "left", "right_main": "right", "rear": REAR}.get(what) or ("_".join(what.split(":")[1:]) if what.startswith("sub:") else "")
        place, mic = str(label.get("position") or ""), label.get("mic")
        if place == "other" and mic:
            room, near = room_plan.load(self.folder), []
            for p in self.sweeps:
                if p not in ("up", "down") and (at := self.place_of(p)):
                    near.append((math.dist((mic["x"], mic["y"]), (at["x"], at["y"])), p))
            place = min(near)[1] if near and min(near)[0] <= (6 if room is None or room.unit == "in" else 15) else ""
        if not what or place not in REW_PLACES or label.get("fir"):
            return None
        return (place, what) if what in ("left", "right") or what in self.sweeps.get(place, {}) else None

    async def rew_find(self, url: str) -> dict:
        """What REW has for each place, by what the user said on the page REW Sweeps, else by the names.
        Of two sweeps with the same meaning the newer one counts."""
        from app.audio.rew_link import source

        found: dict[str, dict[str, dict]] = {}
        for m in await source(self.state, url).list_measurements():
            label = m.get("label") or {}
            # A label cannot say higher or lower, and in a list of sweeps it stays at the last place: the name wins.
            named = None if label.get("fir") else self._rew_read(str(m.get("title") or ""))
            hit = named if named and named[0] in ("up", "down") else self._label_read(label) if label.get("position") else None
            if hit is None and (not label.get("position") or label["position"] == "other") and not label.get("fir"):
                hit = self._rew_read(str(m.get("title") or ""))
            if hit:
                found.setdefault(hit[0], {})[hit[1]] = {"uuid": str(m.get("uuid")), "title": str(m.get("title"))}
        places = []
        for row in self.rew_names():
            has = found.get(row["position"], {})
            subs = sorted((t for t in has if t not in ("left", "right")), key=lambda t: t == REAR)[:2]
            missing = [n for key, n in zip(("left", "right"), row["names"], strict=False) if key not in has]
            missing += [n for n in row["names"][2:] if self._rew_read(n)[1] not in subs][: 2 - len(subs)]
            places.append({**row, "found": [has[k]["title"] for k in ("left", "right", *subs) if k in has], "missing": missing, "ready": "left" in has and "right" in has and bool(subs), "use": {k: has[k]["uuid"] for k in ("left", "right", *subs) if k in has}, "subs": subs})
        self.settings["rew_url"] = url
        self._save()
        return {"places": places}

    async def add_all_mains(self, url: str) -> dict:
        """Join every place whose sweeps are there. One that does not fit does not stop the others."""
        rows = []
        for p in (await self.rew_find(url))["places"]:
            row = {"position": p["position"], "name": p["name"], "ok": False, "text": ""}
            rows.append(row)
            if not p["ready"]:
                row["text"] = "Missing in REW: " + ", ".join(f"\u201c{n}\u201d" for n in p["missing"])
                continue
            subs, use = p["subs"], p["use"]
            try:
                res = await self.add_mains(url, use["left"], use["right"], use[subs[0]], subs[0], p["position"], *((use[subs[1]], subs[1]) if len(subs) > 1 else ()))
            except (Refused, ValueError) as exc:
                row["text"] = str(exc)
                continue
            notes = list(res["warnings"])
            if len(subs) < 2:
                notes.append("Only one subwoofer was found, so the timing is not proven for MIMO-EQ.")
            row.update(ok=True, text=" ".join(notes))
        return {"ok": all(r["ok"] for r in rows), "rows": rows}


async def recover(state, tries: int = 40, pause: float = 3.0) -> None:
    """At start-up: put back what an interrupted session left (playback is AudioHold's part)."""
    folder = state.config_store.path.parent
    mic, rear = folder / mics.RESTORE, folder / REAR_FILE
    if not (mic.is_file() or rear.is_file()):
        return
    logger.warning("%s: a session was interrupted; putting the microphone input and the rear sub back", FLASH)
    session = get(state)

    async def mic_back() -> None:
        if note := await asyncio.to_thread(mics.put_back, mic, session.cfg.multichannel.device_id):
            session.error = note
            logger.warning("%s: %s", FLASH, note)

    # Each by itself: one that fails must not keep the other from being put back.
    waiting = {"the microphone input": mic_back, "the rear sub": session._rear_back}
    for attempt in range(tries):
        await asyncio.sleep(pause)
        if session.hold is not None:
            return  # a new session is open, and puts everything back at its end
        for name, work in list(waiting.items()):
            try:
                await work()
                del waiting[name]
            except Exception as exc:
                logger.log(logging.WARNING if attempt % 10 == 0 else logging.DEBUG, "%s: %s: not restored yet: %s", FLASH, name, exc)
        if not waiting:
            return
    logger.error("%s: %s could not be put back. Check the 16i16 and the rear box, then restart Hydra Sound.", FLASH, " and ".join(waiting))


def get(state) -> Session:
    if getattr(state, "measure_session", None) is None:
        state.measure_session = Session(state)
    return state.measure_session
