"""One subwoofer tuning session: the steps on the page, from holding the music to giving it back.

Hydra's saved settings are only changed by Apply and Undo. Everything else a session touches (the
16i16's microphone input and recording channels, what was playing, the rear sub's running
settings) is put back at the end, by STOP plus "Resume music", or at the next start after a crash.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import math
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from app.audio import interfaces
from app.audio import profiles as dsp_profiles
from app.audio.dba_optimizer import Impulse, check_timing, decode_impulse
from app.config import EQBand, HydraConfig
from app.measure import mic as mics
from app.measure import optimizer as opt
from app.measure import plan as plans
from app.measure import sweep as sw
from app.measure.mic import Calibration, Microphone
from app.measure.plan import REAR
from app.measure.rig import Halted, Rig
from app.system.confidence import AudioHold

logger = logging.getLogger(__name__)

SETTINGS, SWEEPS, REAR_FILE = "measure_settings.json", "measure_sweeps.npz", "measure_rear.json"
LFE_PORTS = {j.id for i in interfaces.CATALOG for j in i.inputs if j.lfe}
POSITIONS = ("seat", "left", "right")
POSITION_NAMES = {"seat": "main seat", "left": "a little to the left", "right": "a little to the right"}
TARGET_SPL = 75.0
LIMIT_SPL = 90.0
LOWEST_SPL = 60.0
START_DRIVE, STEP_DB, LAST_DRIVE = -60.0, 6.0, -24.0
PAGE_GONE_S = 15.0
IDLE_S = 30 * 60.0
REAR_SETTLE_S = 5.0
SUSPICIOUS_DB = 6.0
PAIR_DB = 1.0  # left and right of a pair should be this close
ROOM_ABOVE_DB, FAR_ABOVE_DB = 3.0, 15.0  # how much louder than the anchor another sub should be able to play
FLASH = "Subwoofer tuning"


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
        self.mic: Microphone | None = None
        self.hold: AudioHold | None = None
        self.noise: dict | None = None
        self.rear_note = ""
        self._task: asyncio.Task | None = None
        self._watch: asyncio.Task | None = None
        self._seen = self._used = time.monotonic()
        self._stopping = False
        self._rig_changed = False  # the rig (or the rear box) has other settings than a sweep needs
        saved = self._load_json(SETTINGS)
        self.settings: dict[str, Any] = {
            "calibration": "", "calibration_name": "", "gain": mics.START_GAIN, "meter_delta_db": None, "target_spl": TARGET_SPL,
            "rew_url": "", "own_cuts": [], "undo": None, "applied": None, "rew_uuids": [], "check": None, "result": None, "levels": {}, **saved,
        }  # fmt: skip
        try:
            self.cal = Calibration(self.settings["calibration"])
        except ValueError:
            self.cal = Calibration()
        self.sweeps: dict[str, dict[str, Impulse]] = {}
        self.mains: dict[str, dict[str, Impulse]] = {}
        self.meta: dict[str, Any] = {}
        self._load_sweeps()

    # ---------------------------------------------------------------- files
    def _load_json(self, name: str) -> dict:
        try:
            data = json.loads((self.folder / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self) -> None:
        tmp = self.folder / (SETTINGS + ".tmp")
        tmp.write_text(json.dumps(self.settings), encoding="utf-8")
        tmp.replace(self.folder / SETTINGS)

    def _save_sweeps(self) -> None:
        arrays: dict[str, Any] = {"meta": np.array(json.dumps(self.meta))}
        for kind, table in (("sub", self.sweeps), ("main", self.mains)):
            for pos, row in table.items():
                for name, ir in row.items():
                    arrays[f"{kind}|{pos}|{name}"] = ir.data.astype(np.float32)
                    arrays[f"time|{kind}|{pos}|{name}"] = np.array([ir.fs, ir.t0])
        buf = io.BytesIO()
        np.savez_compressed(buf, **arrays)
        tmp = self.folder / (SWEEPS + ".tmp")
        tmp.write_bytes(buf.getvalue())
        tmp.replace(self.folder / SWEEPS)

    def _load_sweeps(self) -> None:
        try:
            with np.load(self.folder / SWEEPS, allow_pickle=False) as z:
                self.meta = json.loads(str(z["meta"]))
                for key in z.files:
                    kind, *rest = key.split("|")
                    if kind in ("sub", "main"):
                        fs, t0 = z[f"time|{key}"]
                        table = self.sweeps if kind == "sub" else self.mains
                        table.setdefault(rest[0], {})[rest[1]] = Impulse(z[key].astype(np.float64), float(fs), float(t0))
        except FileNotFoundError:
            return
        except (OSError, KeyError, ValueError):
            logger.warning("%s: the saved sweeps could not be read", FLASH)
            self.sweeps, self.mains, self.meta = {}, {}, {}

    # ---------------------------------------------------------------- settings as the sweeps see them
    @property
    def cfg(self) -> HydraConfig:
        return self.state.config_store.get()

    def _without_own_cuts(self, cfg: HydraConfig) -> HydraConfig:
        """The subs without the EQ cuts an earlier tuning added, so that a new one starts clean."""
        c = cfg.model_copy(deep=True)
        own = {_band_key(EQBand.model_validate(b)) for b in self.settings["own_cuts"]}
        if own:
            for b in c.outputs:
                if b.crossover_role == "subwoofer":
                    b.speaker_eq.bands = [x for x in b.speaker_eq.bands if _band_key(x) not in own]
            c.dba.peq_bands = [x for x in c.dba.peq_bands if _band_key(x) not in own]
        return c

    def _sound_id(self, cfg: HydraConfig) -> str:
        """Changes when something changes that the saved sweeps depend on."""
        c = self._without_own_cuts(cfg)
        parts = []
        for b in c.outputs:
            if b.crossover_role == "subwoofer":
                eq = b.speaker_eq
                bands = [x.model_dump() for x in eq.bands if x.enabled] if eq.enabled else []
                parts.append([b.id, b.channel_offset, b.mono, b.xo_highpass.model_dump(), b.xo_lowpass.model_dump(), eq.low_cut.model_dump() if eq.enabled else None, bands])
        d = c.dba
        if d.enabled:
            parts.append(["rear", d.lowpass_hz, d.lowpass_slope, d.subsonic_hpf_enabled, d.subsonic_hpf_hz, [x.model_dump() for x in d.peq_bands if x.enabled]])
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
        from app.network.dba_discovery import push_slave_command

        cfg = self.cfg
        data = {**cfg.dba.model_dump(), **changes}
        res = await push_slave_command(cfg.dba.paired_slave_ip, 8000, "PUT", "/api/dba/profile", data)
        echoed = res.get("dba") if isinstance(res, dict) else None
        if changes.get("rear_muted") and isinstance(echoed, dict) and not echoed.get("rear_muted"):
            raise RuntimeError("the rear box cannot mute; update it")
        return echoed or {}

    async def _rear_bare(self, cfg: HydraConfig) -> None:
        bare = self._without_own_cuts(cfg)
        await self._push_rear(rear_muted=False, peq_bands=[b.model_dump() for b in bare.dba.peq_bands])

    @property
    def _has_rear(self) -> bool:
        return self.plan is not None and any(t.id == REAR for t in self.plan.targets)

    async def _rear_back(self) -> None:
        if not (self.folder / REAR_FILE).is_file():
            return
        await self._push_rear()
        (self.folder / REAR_FILE).unlink(missing_ok=True)

    # ---------------------------------------------------------------- what the page shows
    def label(self, target: str) -> str:
        labels = {t["id"]: t["label"] for t in self.meta.get("targets", [])}
        if self.plan:
            labels |= {t.id: t.label for t in self.plan.targets}
        return labels.get(target, target)

    def view(self, page: bool = True) -> dict[str, Any]:
        if page:
            self._seen = time.monotonic()
        cfg = self.cfg
        rig = self.rig if self.rig is not None and self.rig.alive else None
        gain = self.mic.gain if self.mic else self.settings["gain"]
        out: dict[str, Any] = {
            "stage": self.stage, "message": self.message, "error": self.error, "progress": self.progress,
            "problems": plans.problems(cfg) if self.stage == "idle" else [],
            "running": self.stage in ("starting", "sweeping", "noise", "ending"),
            "holding": self.hold is not None,
            "rear_note": self.rear_note,
            "microphone": {
                "gain": gain, "min": mics.GAIN_RANGE[0], "max": mics.GAIN_RANGE[1], "file": self.settings["calibration_name"], "sensitivity": self.cal.sensitivity,
                "meter_delta_db": self.settings["meter_delta_db"], "full_scale_spl": round(self.full_scale(), 1), "loudness_known": self.loudness_known(),
            },
            "target_spl": self.settings["target_spl"], "limit_spl": LIMIT_SPL,
            "targets": [{"id": t.id, "label": t.label} for t in self.plan.targets] if self.plan else self.meta.get("targets", []),
            "noise": self.noise, "anchor": self.plan.anchor if self.plan else self.meta.get("anchor"),
            "positions": [{"id": p, "label": POSITION_NAMES[p], "done": p in self.sweeps, "sweeps": self._sweep_view(p)} for p in POSITIONS],
            "saved_at": self.meta.get("saved_at"), "match": self.match_view(),
            "stale": bool(self.sweeps) and self.meta.get("sound_id") != self._sound_id(cfg),
            "mains": sorted(self.mains), "bridge": self.meta.get("bridge"),
            "result": self.settings["result"], "applied": self.settings["applied"], "can_undo": self.settings["undo"] is not None, "check": self.settings["check"],
            "rew_url": self.settings["rew_url"], "rew_sent": len(self.settings["rew_uuids"]),
            "profiles": [{"id": p.id, "name": p.name, "active": p.id == cfg.profiles.active_id} for p in cfg.profiles.profiles] if cfg.profiles.enabled else [],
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

    def curves(self) -> dict[str, Any]:
        """Each sub at each position, dB SPL at the sweep level, for the graph."""
        out: dict[str, Any] = {"freqs_hz": [], "lines": []}
        for pos, row in self.sweeps.items():
            for t, ir in row.items():
                freqs, db = sw.curve(ir)
                level = 94.0 + self.meta.get("level_db", {}).get(t, -20.0)
                out["freqs_hz"] = freqs
                out["lines"].append({"position": pos, "id": t, "label": self.label(t), "db": [None if v is None else round(v + level, 1) for v in db]})
        return out

    # ---------------------------------------------------------------- one job at a time
    def _busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def _run(self, stage: str, job) -> None:
        if self._busy():
            raise Refused("Something is still running. Press STOP first.")
        self.stage, self.error = stage, ""
        self._used = self._seen = time.monotonic()
        self._task = asyncio.create_task(self._guarded(job))

    async def _guarded(self, job) -> None:
        try:
            await job
            if self.stage not in ("stopped", "idle"):
                self.stage = "ready"
        except Halted as exc:
            why = str(exc)
            if self.stage == "sweeping" and "too loud" in why and self.settings["target_spl"] > LOWEST_SPL:
                self.settings["target_spl"] = max(LOWEST_SPL, self.settings["target_spl"] - 5)
                self._save()
                why += f" A room resonance probably did that. The next sweeps are quieter ({self.settings['target_spl']:.0f} dB): press Start again."
            if not self._stopping:
                await self._stopped(why)
        except Exception as exc:
            logger.exception("%s failed", FLASH)
            await self._stopped(str(exc) or type(exc).__name__)

    async def _stopped(self, why: str) -> None:
        """Silence, everywhere. The music stays off until the user asks for it."""
        if self.rig is not None:
            self.rig.kill(why)
        self.noise, self.error = None, why
        if self.hold is None:
            self.stage = "idle"
            return
        self.stage = "stopped"
        if self._has_rear:
            try:
                await self._push_rear(rear_muted=True)
            except Exception as exc:
                self.rear_note = f"The rear sub gets no more sound, but it could not be muted ({exc})."
                logger.warning("%s: %s", FLASH, self.rear_note)
        if self.rig is not None:
            await asyncio.to_thread(self.rig.close)
            self.rig = None

    async def stop(self, why: str = "Stopped by you.") -> None:
        """The STOP button. The sound ends before anything else is done."""
        if self.rig is not None:
            self.rig.kill(why)
        if self.stage in ("idle", "stopped", "ending"):
            return
        self._stopping = True
        try:
            await self._stopped(why)
            if self._busy() and self._task is not asyncio.current_task():
                await asyncio.wait([self._task], timeout=15)
            if self.rig is not None:  # opened while the button was pressed
                await asyncio.to_thread(self.rig.close)
                self.rig = None
            if self.hold is not None:
                self.stage, self.error, self.noise = "stopped", why, None
        finally:
            self._stopping = False
        logger.info("%s: %s", FLASH, why)

    # ---------------------------------------------------------------- start and end
    def _other_test(self) -> str:
        for name in ("confidence_runner", "latency_test"):
            other = getattr(self.state, name, None)
            if other is not None and other.running:
                return "Another test is running. Wait for it, or stop it."
        return ""

    def start(self) -> None:
        cfg = self.cfg
        if self.hold is not None and self.stage != "stopped":
            raise Refused("The session is already open.")
        from app import calibration as cal

        if any(e["key"].startswith("dba.") for e in cal.store_for(self.state.config_store.path).ledger()):
            raise Refused("The rear sub's settings are temporarily changed. Put them back on the Calibration Plan page first.")
        if why := self._other_test() or next(iter(plans.problems(cfg)), ""):
            raise Refused(why)
        self._run("starting", self._begin())

    async def _begin(self) -> None:
        self.progress, self.rear_note = [], ""
        cfg = self.cfg
        self.plan = plans.make(cfg)
        self.message = "Checking the interface"
        if wrong := await asyncio.to_thread(plans.check_wiring, self.plan):
            raise RuntimeError(wrong[0])
        if self._has_rear and not cfg.dba.paired_slave_ip:
            self._drop_rear("The rear box is not paired, so only the other subs are measured.")
        if self.hold is None:
            self.message = "Pausing the music"
            hold = AudioHold(self.state, "subwoofer tuning")
            self.hold = hold
            await hold.hold()
        if self._watch is None or self._watch.done():
            self._watch = asyncio.create_task(self._watcher())
        if self._has_rear:
            self.message = "Asking the rear sub"
            (self.folder / REAR_FILE).write_text("{}", encoding="utf-8")
            try:
                await self._rear_bare(cfg)
            except Exception as exc:
                logger.warning("%s: rear box: %s", FLASH, exc)
                self._drop_rear("The rear box does not answer, so only the other subs are measured.")
        self._go_on()
        self.message = "Setting up the microphone input"
        self.mic = Microphone(self.plan.device, self.folder)
        await asyncio.to_thread(self.mic.set_up, self.plan.record)
        await asyncio.to_thread(self.mic.power)
        await asyncio.to_thread(self.mic.set_gain, self.settings["gain"])
        await self._open_rig()
        self._rig_changed = False
        self.message = "Ready. Nothing is playing."

    def _drop_rear(self, note: str) -> None:
        self.rear_note = note
        self.plan.targets = [t for t in self.plan.targets if t.id != REAR]

    def _go_on(self) -> None:
        if self._stopping or self.stage == "stopped":
            raise Halted("Stopped by you.")

    async def _open_rig(self, as_set: bool = False) -> None:
        self._go_on()
        if self.rig is not None:
            await asyncio.to_thread(self.rig.close)
        self.message = "Silent check of every output"
        cfg = self.cfg if as_set else self._without_own_cuts(self.cfg)
        rig = self.rig = Rig(self.plan, cfg, self.folder, as_set, self._launch)
        self._set_limit()
        await asyncio.to_thread(rig.open)
        await asyncio.to_thread(rig.quiet, REAR_SETTLE_S if self._has_rear else 0.5)
        await asyncio.to_thread(rig.self_test)

    async def end(self) -> None:
        """Resume music: microphone input off, rear sub and playback as before."""
        if self.stage in ("idle", "ending"):
            return
        if self._busy():
            await self.stop()
        self.stage, self.message, self.error = "ending", "Putting everything back", ""
        problems = []
        if self.rig is not None:
            await asyncio.to_thread(self.rig.close)
            self.rig = None
        if self.mic is not None:
            try:
                await asyncio.to_thread(self.mic.restore)
            except Exception as exc:
                problems.append(str(exc))
            self.mic = None
        try:
            await self._rear_back()
        except Exception as exc:
            problems.append(f"The rear box did not take its settings back ({exc}). Press Unmute on the DBA page.")
        if self.hold is not None:
            await self.hold.release()
            self.hold = None
        self.stage, self.noise = "idle", None
        self.message = "The music is back."
        self.error = " ".join(problems)
        for p in problems:
            logger.warning("%s: %s", FLASH, p)
        logger.info("%s: session ended", FLASH)

    async def _watcher(self) -> None:
        """Nobody at the page while something plays: stop. Forgotten session: give the music back."""
        while self.hold is not None:
            await asyncio.sleep(1)
            now = time.monotonic()
            if self.stage in ("noise", "sweeping") and now - self._seen > PAGE_GONE_S:
                await self.stop("Stopped, because the page was closed or lost its connection.")
            if self.stage == "noise" and self.rig is not None and not self.rig.alive and not self._stopping:
                await self._stopped(self.rig.reason or "The sound stopped.")
            if self.stage in ("ready", "stopped") and now - self._used > IDLE_S:
                logger.info("%s: not used for 30 minutes", FLASH)
                await self.end()

    async def shutdown(self) -> None:
        if self.rig is not None:
            self.rig.kill("Hydra Sound is closing.")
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
        level = max(-70.0, min(LAST_DRIVE, level if same else min(level, -42.0)))
        self.rig.set_noise(target, level, None if same else sw.noise(self.plan.rate))
        self.stage, self.error = "noise", ""
        self.noise = {"target": target, "drive_db": round(level, 1), "at_limit": level >= LAST_DRIVE}
        self.message = f"Noise on {self.label(target)}"

    def set_meter(self, value: float, sure: bool = False) -> dict:
        """The user read ``value`` dB (C, Slow) next to the microphone."""
        self._need("noise")
        heard = mics.meter_c(self.rig.recent(), self.plan.rate, self.cal)
        delta = value - heard - self.cal.full_scale_spl(self.mic.gain)
        if self.cal.sensitivity is not None and abs(delta) > SUSPICIOUS_DB and not sure:
            return {"ok": False, "estimate": round(value - delta, 1), "text": f"The microphone's own file says about {value - delta:.0f} dB. Check that the meter is on C and Slow and next to the microphone, and read it again."}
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
        sound_id = self._sound_id(cfg)
        if self.meta.get("sound_id") != sound_id or [t["id"] for t in self.meta.get("targets", [])] != [t.id for t in self.plan.targets]:
            self.sweeps, self.mains, self.meta = {}, {}, {}  # they no longer fit the subs' settings
        self.progress = [{"id": t.id, "label": t.label, "state": "waiting"} for t in self.plan.targets]
        row: dict[str, Impulse] = {}
        quality: dict[str, dict] = {}
        drives = {}
        for step, t in zip(self.progress, self.plan.targets, strict=True):
            step["state"] = "running"
            row[t.id], quality[f"{position}|{t.id}"] = await asyncio.to_thread(self._measure, t.id, position)
            drives[t.id] = quality[f"{position}|{t.id}"]["level_db"]
            step.update(state="done", **quality[f"{position}|{t.id}"])
        self.sweeps[position] = row
        self.meta.update(
            targets=[{"id": t.id, "label": t.label, "bus_id": t.bus_id, "side": t.side, "left": t.left, "right": t.right} for t in self.plan.targets],
            anchor=self.plan.anchor, sound_id=sound_id, saved_at=_now(),
            measured_trims={b.id: b.trim_db for b in cfg.outputs}, rear={"delay_ms": cfg.dba.rear_delay_ms, "trim_db": cfg.dba.absorption_trim_db, "inverted": cfg.dba.polarity_inverted},
        )  # fmt: skip
        self.meta.setdefault("quality", {}).update(quality)
        self.meta["level_db"] = {**self.meta.get("level_db", {}), **drives}
        self.settings["result"] = None
        self._save()
        await asyncio.to_thread(self._save_sweeps)
        self.message = f"All subs are measured at the {POSITION_NAMES[position]}." if position == "seat" else f"Measured: {POSITION_NAMES[position]}."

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
        self._run("sweeping", self._match_all(chosen))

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

    def _find_drive(self, target: str, levels: dict | None = None) -> tuple[float, float]:
        """How strong the sweep must be for the wanted loudness. Raises when nothing is heard.
        ``levels``: also note exactly how loud this sub is for the same signal."""
        rig, rate = self.rig, self.plan.rate
        want = self.settings["target_spl"]
        rig.settled(2.0)  # the last sub's sound has to die away, and one second is listened to
        room = mics.meter_c(rig.recent(), rate, self.cal) + self.full_scale()
        data, drive = sw.noise(rate), START_DRIVE
        rig.set_noise(target, drive, data)
        spl = room
        while True:
            rig.settled(1.5)
            spl = mics.meter_c(rig.recent(), rate, self.cal) + self.full_scale()
            if spl >= want - STEP_DB or drive >= LAST_DRIVE:
                break
            drive = min(LAST_DRIVE, drive + STEP_DB)
            rig.set_noise(target, drive)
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
        return max(-60.0, min(-12.0, drive + want - spl)), room

    def _measure(self, target: str, position: str) -> tuple[Impulse, dict]:
        rate, rig = self.plan.rate, self.rig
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
        self.mic.check()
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
            self.sweeps, self.mains, self.meta = {}, {}, {}
            (self.folder / SWEEPS).unlink(missing_ok=True)
        else:
            self.sweeps.pop(position, None)
            self.mains.pop(position, None)
            self._save_sweeps()
        self.settings["result"] = None
        self._save()

    # ---------------------------------------------------------------- finding the best settings
    def _lfe_buses(self, cfg: HydraConfig, profile_id: str) -> set[str]:
        """Subs that play only the LFE channel while this profile is used (movies over the line input)."""
        pc, line = cfg.profiles, cfg.renderers.usb_input
        if not pc.enabled or (profile_id or pc.active_id) == pc.default_id or line.input_port not in LFE_PORTS:
            return set()
        return {b.id for b in cfg.outputs if b.lfe and b.crossover_role == "subwoofer"}

    def _groups(self, cfg: HydraConfig, tune: set[str] = frozenset(), other_profile: bool = False) -> dict[str, opt.Group]:
        """The settings in use, and which of them may be searched."""
        ids = {t["bus_id"] for t in self.meta["targets"] if t["bus_id"]}
        out = {}
        for b in cfg.outputs:
            if b.id not in ids or b.muted:
                continue
            eq = b.speaker_eq
            left, right = (eq.left_delay_ms, eq.right_delay_ms) if eq.enabled else (0.0, 0.0)
            free = b.id in tune and b.id != self.meta["anchor"]
            top = 0.0 if not free else min(0.0, float(self.meta["measured_trims"].get(b.id, 0.0)) + 12)
            out[b.id] = opt.Group(b.id, b.delay_ms + left, b.delay_ms + right, b.trim_db, b.polarity_inverted, free, not other_profile, not other_profile, (max(-40.0, min(b.trim_db, top) - 12), top))
        if any(t["id"] == REAR for t in self.meta["targets"]) and cfg.dba.rear_output_enabled:
            d = cfg.dba
            out[REAR] = opt.Group(REAR, d.rear_delay_ms, d.rear_delay_ms, d.absorption_trim_db, d.polarity_inverted, REAR in tune, False, other_profile, (min(opt.REAR_TRIM_DB[0], d.absorption_trim_db), opt.REAR_TRIM_DB[1]))
        return out

    def _model(self, positions: list[str] | None = None, mains: bool = True, lfe: set[str] = frozenset(), cfg: HydraConfig | None = None) -> opt.Model:
        names = [p for p in (positions or POSITIONS) if p in self.sweeps]
        if len(names) > 1 and "seat" in names:
            names.insert(0, "seat")  # the main seat counts double
        meta = self.meta
        rear = meta["rear"]
        measured = {t["bus_id"]: opt.Group(t["bus_id"], trim_db=float(meta["measured_trims"].get(t["bus_id"], 0.0))) for t in meta["targets"] if t["bus_id"]}
        measured[REAR] = opt.Group(REAR, rear["delay_ms"], rear["delay_ms"], rear["trim_db"], rear["inverted"])
        with_mains = mains and any(p in self.mains for p in names)
        shares: dict[str, tuple[float, ...]] = {t["id"]: (t["left"], t["right"]) for t in meta["targets"]}
        sweeps = [self.sweeps[p] for p in names]
        if lfe:
            # Four sounds: left, right, the LFE channel alone, and all three at once.
            only = {t["id"]: t["bus_id"] in lfe for t in meta["targets"]}
            shares = {t: (0.0, 0.0, 1.0, 1.0) if only[t] else (a, b, 0.0, a + b) for t, (a, b) in shares.items()}
            bus = {t["id"]: next(b for b in cfg.outputs if b.id == t["bus_id"]) for t in meta["targets"] if only[t["id"]]}
            sweeps = [{t: opt.other_low_pass(ir, bus[t].xo_lowpass, bus[t].lfe_lowpass_hz) if only[t] else ir for t, ir in row.items()} for row in sweeps]
        model = opt.build(
            sweeps,
            shares,
            {t["id"]: (t["bus_id"] or REAR, t["side"]) for t in meta["targets"]},
            measured,
            [self.mains.get(p, {}) for p in names] if with_mains else None,
        )
        if lfe:
            model.main_shares = {"left": (1.0, 0.0, 0.0, 1.0), "right": (0.0, 1.0, 0.0, 1.0)}
        return model

    def _profile_cfg(self, profile_id: str) -> tuple[HydraConfig, bool]:
        """The settings of a DSP profile. True: it is not the one in use."""
        cfg = self.cfg.model_copy(deep=True)
        if not profile_id or not cfg.profiles.enabled or profile_id == cfg.profiles.active_id:
            return cfg, False
        prof = next((p for p in cfg.profiles.profiles if p.id == profile_id), None)
        if prof is None or not prof.captured:
            raise Refused("Use that profile once before tuning it, so that Hydra knows its settings.")
        dsp_profiles.apply(cfg, prof)
        return cfg, True

    def optimize(self, tune: list[str], cuts: bool = True, profile_id: str = "", use_mains: bool = True) -> dict:
        if "seat" not in self.sweeps:
            raise Refused("Measure at the main seat first.")
        if self.stage == "sweeping":
            raise Refused("Wait until the sweeps are finished.")
        cfg, other = self._profile_cfg(profile_id)
        bare = self._without_own_cuts(cfg)
        if self._sound_id(cfg) != self.meta.get("sound_id"):
            raise Refused("A subwoofer's crossover, speaker EQ or filter was changed after the sweeps. Measure again.")
        groups = self._groups(cfg, set(tune), other)
        if not any(g.free for g in groups.values()):
            raise Refused("Choose at least one subwoofer to tune.")
        room = [10 - len(b.speaker_eq.bands) for b in bare.outputs if b.id in groups]
        if REAR in groups:
            room.append(3 - len(bare.dba.peq_bands))
        lfe = self._lfe_buses(cfg, profile_id)
        for gid in lfe & set(groups):  # its loudness is set with the receiver's test tone, not here
            groups[gid] = replace(groups[gid], trim_range=(groups[gid].trim_db, groups[gid].trim_db))
        count = max(0, min(opt.MAX_CUTS, *room)) if cuts and not other else 0
        result = opt.optimize(self._model(mains=use_mains, lfe=lfe & set(groups), cfg=cfg), groups, self.meta["anchor"], count, any_rear_polarity=other)
        names = {b.id: b.name for b in cfg.outputs} | {REAR: "Rear DBA sub"}
        result["warnings"] = [w.format_map(names) for w in result["warnings"]]
        bad = [q for q in self._bad_sweeps()]
        if bad:
            result["warnings"].insert(0, f"The two sweeps of {bad[0]} differ. Measure again in a quieter room.")
        if lfe & set(groups):
            result["warnings"].append(f"In this profile {' and '.join(names[b] for b in sorted(lfe & set(groups)))} plays only the LFE channel, so its level is left alone. Set that with the receiver's test tone.")
        if cuts and other:
            result["warnings"].append("EQ cuts belong to the speakers, not to a profile, so none are proposed here.")
        result.update(names=names, profile_id=profile_id if other else "", tuned=[g for g, x in groups.items() if x.free], positions=[p for p in POSITIONS if p in self.sweeps], cuts_asked=bool(cuts and not other), made_at=_now(), with_mains=bool(use_mains and any(p in self.mains for p in self.sweeps)))
        self.settings["result"] = result
        self._save()
        logger.info("%s: found %s, cuts %s; unevenness %s", FLASH, result["settings"], result["cuts"], {k: v["unevenness"] for k, v in result["metrics"].items()})
        return result

    def _bad_sweeps(self) -> list[str]:
        return [f"{self.label(k.split('|')[1])} ({POSITION_NAMES[k.split('|')[0]]})" for k, q in self.meta.get("quality", {}).items() if not q.get("good") and k.split("|")[0] in self.sweeps]

    # ---------------------------------------------------------------- apply and undo
    def _snapshot(self, cfg: HydraConfig, profile_id: str) -> dict:
        subs = {t["bus_id"] for t in self.meta["targets"] if t["bus_id"]}
        prof = next((p for p in cfg.profiles.profiles if p.id == profile_id), None) if profile_id else None
        return {
            "outputs": {b.id: {"delay_ms": b.delay_ms, "trim_db": b.trim_db, "polarity_inverted": b.polarity_inverted, "speaker_eq": b.speaker_eq.model_dump()} for b in cfg.outputs if b.id in subs},
            "dba": {k: v for k, v in cfg.dba.model_dump().items() if k in ("rear_delay_ms", "absorption_trim_db", "polarity_inverted", "peq_bands")},
            "profile": prof.model_dump() if prof else None, "own_cuts": self.settings["own_cuts"], "applied": self.settings["applied"], "active_profile": cfg.profiles.active_id if cfg.profiles.enabled else "",
        }  # fmt: skip

    async def apply(self) -> dict:
        res = self.settings["result"]
        if not res:
            raise Refused("There is no result to apply.")
        if self.stage in ("sweeping", "noise", "starting", "ending"):
            raise Refused("Wait until the current step is finished, or press STOP.")
        cfg = self.cfg.model_copy(deep=True)
        undo = self._snapshot(cfg, res["profile_id"])
        if res["profile_id"]:
            self._apply_to_profile(cfg, res)
        else:
            self._apply_live(cfg, res)
        cfg = HydraConfig.model_validate(cfg.model_dump())
        if REAR in res["settings"] and not res["profile_id"]:
            self._mark_plan(cfg)
        self.settings.update(undo=undo, applied={"at": _now(), "settings": res["settings"], "cuts": res["cuts"], "profile_id": res["profile_id"]}, check=None)
        if not res["profile_id"] and res["cuts_asked"]:
            self.settings["own_cuts"] = [EQBand(type="Peaking", **c).model_dump() for c in res["cuts"]]
        return await self._take_effect(cfg, "applied")

    def _mark_plan(self, cfg: HydraConfig) -> None:
        """The rear sub is calibrated now: Calibration Plan, step 1."""
        from app import calibration as cal

        cal.store_for(self.state.config_store.path).mark("dba_calibrated", cal.dba_alignment(cfg))

    def _apply_live(self, cfg: HydraConfig, res: dict) -> None:
        subs = {t["bus_id"] for t in self.meta["targets"] if t["bus_id"]}
        for b in cfg.outputs:
            s = res["settings"].get(b.id)
            if b.id not in subs:
                continue
            eq = b.speaker_eq
            if not eq.enabled and (res["cuts"] or (s and s["left_ms"] != s["right_ms"])):
                # Switched off with old values in it: those must not come alive now.
                eq.enabled, eq.bands, eq.left_delay_ms, eq.right_delay_ms, eq.low_cut.enabled = True, [], 0.0, 0.0, False
            if s and b.id != self.meta["anchor"]:
                base = min(s["left_ms"], s["right_ms"])
                b.delay_ms, b.trim_db, b.polarity_inverted = round(base, 2), s["trim_db"], s["inverted"]
                eq.left_delay_ms, eq.right_delay_ms = round(s["left_ms"] - base, 2), round(s["right_ms"] - base, 2)
        if REAR in res["settings"]:
            s = res["settings"][REAR]
            cfg.dba.rear_delay_ms, cfg.dba.absorption_trim_db, cfg.dba.polarity_inverted = s["left_ms"], s["trim_db"], s["inverted"]
        if res["cuts_asked"]:
            clean = self._without_own_cuts(cfg)
            new = [EQBand(type="Peaking", **c) for c in res["cuts"]]
            for b, bare in zip(cfg.outputs, clean.outputs, strict=True):
                if b.id in subs:
                    b.speaker_eq.bands = [*bare.speaker_eq.bands, *new]
            if any(t["id"] == REAR for t in self.meta["targets"]):
                cfg.dba.peq_bands = [*clean.dba.peq_bands, *new]

    def _apply_to_profile(self, cfg: HydraConfig, res: dict) -> None:
        prof = next(p for p in cfg.profiles.profiles if p.id == res["profile_id"])
        for b in cfg.outputs:
            s = res["settings"].get(b.id)
            if s and b.id in prof.buses:
                own = b.speaker_eq.left_delay_ms if b.speaker_eq.enabled else 0.0
                prof.buses[b.id].delay_ms, prof.buses[b.id].trim_db = round(max(0.0, s["left_ms"] - own), 2), s["trim_db"]
        if REAR in res["settings"] and prof.dba_rear is not None:
            s, r = res["settings"][REAR], prof.dba_rear
            r.rear_delay_ms, r.absorption_trim_db, r.polarity_inverted = s["left_ms"], s["trim_db"], s["inverted"]

    async def undo(self) -> dict:
        old = self.settings["undo"]
        if not old:
            raise Refused("There is nothing to undo.")
        if self.stage in ("sweeping", "noise", "starting", "ending"):
            raise Refused("Wait until the current step is finished, or press STOP.")
        data = self.cfg.model_dump()
        if old["active_profile"] and data["profiles"]["active_id"] != old["active_profile"] and not old["profile"]:
            raise Refused("Switch to the profile that was tuned first; its settings are the ones to put back.")
        if old["profile"]:
            data["profiles"]["profiles"] = [old["profile"] if p["id"] == old["profile"]["id"] else p for p in data["profiles"]["profiles"]]
        else:
            for b in data["outputs"]:
                b.update(old["outputs"].get(b["id"], {}))
            data["dba"].update(old["dba"])
        cfg = HydraConfig.model_validate(data)
        self.settings.update(undo=None, own_cuts=old["own_cuts"], applied=old["applied"], check=None)
        return await self._take_effect(cfg, "undone")

    async def _take_effect(self, cfg: HydraConfig, word: str) -> dict:
        from app.audio import multichannel as mc

        if found := mc.problems(cfg):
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
                took = await self._push_rear(**({"rear_muted": True} if self.stage == "stopped" else {}))
                if abs(took.get("absorption_trim_db", cfg.dba.absorption_trim_db) - cfg.dba.absorption_trim_db) > 0.05:
                    warning = f"The rear box has its own level limit and plays at {took['absorption_trim_db']:+.1f} dB, not {cfg.dba.absorption_trim_db:+.1f} dB. Raise its amplifier instead, then measure again."
            except Exception as exc:
                warning = f"Saved, but the rear box did not answer ({exc}). It gets the settings when you press Apply again."
                logger.warning("%s: %s", FLASH, warning)
        return {"ok": True, "warning": warning}

    # ---------------------------------------------------------------- check sweep
    def check(self) -> None:
        """All subs together, with the saved settings, against what was worked out."""
        self._need("ready")
        if "seat" not in self.sweeps:
            raise Refused("Measure at the main seat first.")
        if self._sound_id(self.cfg) != self.meta.get("sound_id"):
            raise Refused("A subwoofer's filters were changed after the sweeps. Measure again.")
        self._run("sweeping", self._check_all())

    async def _check_all(self) -> None:
        cfg = self.cfg
        self.progress = [{"id": s, "label": f"All subs, {s} sound", "state": "waiting"} for s in ("left", "right")]
        if self._has_rear:
            await self._push_rear(rear_muted=False)
        self._rig_changed = True
        await self._open_rig(as_set=True)
        model = self._model(["seat"], mains=False)
        groups = self._groups(cfg)
        if not self._has_rear:
            groups.pop(REAR, None)
        cuts = [{k: b[k] for k in ("freq", "gain", "q")} for b in self.settings["own_cuts"]]
        drive = min(-12.0, *(self.meta["level_db"][t.id] - self.rig.common_db for t in self.plan.targets)) - 6
        x = sw.ess(self.plan.rate)
        unit = sw.amplitude(self.full_scale() - 94.0)
        out: dict[str, Any] = {"at": _now()}
        for step in self.progress:
            side = step["id"]
            step["state"], self.message = "running", step["label"]
            feed = {t.id: sw.amplitude(drive) * (t.left if side == "left" else t.right) for t in self.plan.targets if (t.bus_id or REAR) in groups}
            for _try in range(3):
                try:
                    rec, start = await asyncio.to_thread(self.rig.play, feed, x)
                    break
                except ValueError as exc:
                    logger.warning("%s: check sweep: %s", FLASH, exc)
            else:
                raise RuntimeError("Samples keep getting lost. Check the 16i16's USB cable.")
            ir = sw.response(rec[:, 0] / 2147483647.0 * unit, rec[start : start + len(x), 1] / 2147483647.0, start, self.plan.rate, drive + self.rig.common_db, self.cal)
            out[side] = await asyncio.to_thread(opt.check, model, opt.predict(model, groups, cuts, side), ir)
            step.update(state="done", good=out[side]["matches"])
        out["matches"] = out["left"]["matches"] and out["right"]["matches"]
        self.settings["check"] = out
        self._save()
        self.message = "The check matches." if out["matches"] else "The check does not match what was worked out."
        logger.info("%s: check sweep %s", FLASH, out)

    # ---------------------------------------------------------------- REW
    async def send_to_rew(self, url: str) -> dict:
        from app.audio.rew_client import REWClient, normalize_rew_base_url

        if not self.sweeps:
            raise Refused("There are no sweeps to send.")
        client = REWClient(normalize_rew_base_url(url))
        gone = 0
        for uuid in self.settings["rew_uuids"]:
            gone += bool(await client.delete_own(uuid))
        self.settings.update(rew_url=url, rew_uuids=[])
        for pos, row in self.sweeps.items():
            for t, ir in row.items():
                level = 94.0 + self.meta.get("level_db", {}).get(t, -20.0)
                self.settings["rew_uuids"].append(await client.import_impulse_response(f"Hydra {self.label(t)} ({POSITION_NAMES[pos]})", ir.data, ir.fs, ir.t0, level))
        self._save()
        logger.info("%s: %d sweep(s) sent to REW, %d older one(s) replaced", FLASH, len(self.settings["rew_uuids"]), gone)
        return {"ok": True, "sent": len(self.settings["rew_uuids"]), "replaced": gone}

    async def _from_rew(self, url: str, wanted: dict[str, str]) -> tuple[dict[str, Impulse], list[str]]:
        from app.audio.rew_client import REWClient, normalize_rew_base_url

        client = REWClient(normalize_rew_base_url(url))
        payloads = {name: await client.get_impulse_response(uuid) for name, uuid in wanted.items()}
        self.settings["rew_url"] = url
        self._save()
        warnings = check_timing({n: {k: v for k, v in p.items() if k != "data"} for n, p in payloads.items()}) if len(wanted) > 1 else []
        return {n: await asyncio.to_thread(decode_impulse, p) for n, p in payloads.items()}, warnings

    def _as_played(self, target: str, position: str) -> Impulse:
        """A sub's sweep with the delay, level and polarity that music gets now."""
        if target not in self.sweeps.get(position, {}):
            raise Refused("Measure this sub at that position first.")
        ir = self.sweeps[position][target]
        t = next(x for x in self.meta["targets"] if x["id"] == target)
        g = self._groups(self.cfg).get(t["bus_id"] or REAR)
        m = self._model([position]).measured[t["bus_id"] or REAR]
        if g is None:
            raise Refused("This sub is muted in the profile in use.")
        ms = (g.right_ms - m.right_ms) if t["side"] == "right" else (g.left_ms - m.left_ms)
        sign = -1.0 if g.inverted != m.inverted else 1.0
        return Impulse(ir.data * sign * sw.amplitude(g.trim_db - m.trim_db), ir.fs, ir.t0 + ms / 1000)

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
        return {**b, "freqs_hz": freqs, "difference_db": diff, "worst_db": round(worst, 2), "matches": worst <= 1.0}

    async def add_mains(self, url: str, left: str, right: str, sub: str, target: str, position: str = "seat") -> dict:
        """Join main speaker sweeps made by hand in REW, through a sub that was measured both ways."""
        if len({left, right, sub}) != 3:
            raise Refused("Choose three different REW sweeps.")
        ours = self._as_played(target, position)
        rew, warnings = await self._from_rew(url, {"left": left, "right": right, "sub": sub})
        shape = await asyncio.to_thread(self._shape, ours, rew["sub"])
        if shape["worst_db"] > 3.0:
            raise Refused(f"REW's sweep of {self.label(target)} does not look like Hydra's (up to {shape['worst_db']:.1f} dB apart). Same microphone place, Room EQ off, only this sub playing?")
        if not shape["matches"]:
            warnings.append(f"The two sweeps of {self.label(target)} differ by up to {shape['worst_db']:.1f} dB, so the join is less exact.")
        join = {k: shape[k] for k in ("level_db", "delay_ms", "inverted")}
        self.mains[position] = {s: await asyncio.to_thread(opt.resample, opt.through_bridge(rew[s], join), ours.fs, ours.t0, len(ours.data)) for s in ("left", "right")}
        self.meta["bridge"] = {**join, "worst_db": shape["worst_db"], "target": target, "position": position, "at": _now()}
        self.settings["result"] = None
        self._save()
        await asyncio.to_thread(self._save_sweeps)
        logger.info("%s: main speaker sweeps joined at %s: %s", FLASH, position, self.meta["bridge"])
        return {"ok": True, "bridge": self.meta["bridge"], "warnings": warnings}


async def recover(state, tries: int = 40, pause: float = 3.0) -> None:
    """At start-up: put back what an interrupted session left (playback is AudioHold's part)."""
    folder = state.config_store.path.parent
    mic, rear = folder / mics.RESTORE, folder / REAR_FILE
    if not (mic.is_file() or rear.is_file()):
        return
    logger.warning("%s: a session was interrupted; putting the microphone input and the rear sub back", FLASH)
    session = get(state)
    for attempt in range(tries):
        await asyncio.sleep(pause)
        try:
            await asyncio.to_thread(mics.put_back, mic)
            await session._rear_back()
            return
        except Exception as exc:
            logger.log(logging.WARNING if attempt % 10 == 0 else logging.DEBUG, "%s: not restored yet: %s", FLASH, exc)
    logger.error("%s: the microphone input or the rear sub could not be put back. Check the 16i16 and the rear box, then restart Hydra Sound.", FLASH)


def get(state) -> Session:
    if getattr(state, "measure_session", None) is None:
        state.measure_session = Session(state)
    return state.measure_session
