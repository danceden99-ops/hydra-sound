"""The loop tests with a Scarlett 16i16: which are possible on this unit now, which cable each one needs, and the run.

The user picks the tests. Those without a cable run first. Then there is one step per cable: every output stays off
until the user says that the cable is in, and only the one socket of that step is switched on, for as long as its
test runs. The sound itself is made and judged by ``loop_check``, in a process of its own.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from app.audio import equipment
from app.audio import multichannel as mc
from app.config import HydraConfig
from app.renderers.aes67_tx import active_transmitter_status
from app.system import dsp_job, loop_unit
from app.system.loop_unit import Guard, Socket, Unit, Unsafe

logger = logging.getLogger(__name__)

ANSWER_S = 900.0  # without an answer the cable step ends and everything is put back
CLOSED_S = 10.0
REAR_SECONDS = 120
JOB_S = 1200.0
LOCK = "The loop tests are running"
NAMES = {
    "live": "Loop inside the 16i16", "rates": "Sample rate changes", "line": "Line input path (TV, movies)",
    "spdif": "S/PDIF loop", "sockets": "Socket check", "analog": "Analog sound quality", "rear": "Rear box timing by cable",
}  # fmt: skip
ABOUT = {
    "live": "Plays through your real settings, ALSA, CamillaDSP and USB. The 16i16 records inside itself what arrives. Finds wrong routing, changed samples and gaps.",
    "rates": "Plays 12 short tracks with other sample rates, volumes and mute in between. Finds tracks that stay silent, lose their start, or begin at the wrong volume.",
    "line": "Checks the way from the line input to the outputs, with the profile it switches to, bass management and LFE. In memory only: nothing is muted or stopped for it.",
    "spdif": "Sends exact data out of the S/PDIF output and back into the S/PDIF input. Every bit must come back.",
    "sockets": "Checks at each output socket that it plays the right speaker channel, and that no bass reaches a tweeter's socket.",
    "analog": "Measures noise, hum, distortion and frequency response of each analog output. It shares the cable steps of the socket check.",
    "rear": "Follows the timing of the rear box's own DAC against the front outputs for 2 minutes. Finds wandering and dropouts.",
}
MINUTES = {"live": 2, "rates": 1.5, "line": 0.5, "spdif": 0.5, "sockets": 0.5, "analog": 0.5, "rear": 2.5}  # per step


@dataclass
class Step:
    """One cable and what is tested through it."""

    title: str
    cable: dict
    sockets: list[Socket]
    tests: list[str]
    into: list[str]  # the input sockets it ends in
    unplug: str
    data: dict = field(default_factory=dict)


# ---------------------------------------------------------------- what is possible
def _spdif_socket(unit: Unit) -> Socket | None:
    """The S/PDIF output as Hydra uses it, else on a pair of channels that nothing uses."""
    for s in unit.sockets:
        if s.port == "S/PDIF 1":
            return s
    free = loop_unit.free_channels(unit)
    pair = next((n for n in free[2:] if n + 1 in free[2:]), None)  # the first two record what comes back
    return Socket("S/PDIF 1", loop_unit.socket_label("S/PDIF 1"), pair, "", "spdif") if pair else None


def steps(unit: Unit, tests: list[str]) -> list[Step]:
    """The cable steps for these tests, in the order of the run."""
    out: list[Step] = []
    spdif = _spdif_socket(unit)
    used = bool(spdif and spdif.plays)
    if spdif and unit.optical_adat and ("spdif" in tests or ("sockets" in tests and used)):
        what = [t for t in ("spdif", "sockets") if t in tests and (t == "spdif" or used)]
        plays = " and ".join(s.plays for s in unit.sockets if s.kind == "spdif")
        out.append(Step("S/PDIF output", loop_unit.cable(spdif, ""), [spdif], what, ["S/PDIF 1", "S/PDIF 2"], f"the cable of {plays} from the S/PDIF output" if plays else "anything that is in the S/PDIF output"))
    into = loop_unit.spare_inputs(unit)
    what = [t for t in ("sockets", "analog") if t in tests]
    if what and into:
        for s in (s for s in unit.sockets if s.kind == "analog"):
            cable = loop_unit.cable(s, into[0])
            same = next((x for x in out if x.cable["from"] == cable["from"]), None)
            if same:  # both sides of a headphone output
                same.sockets.append(s)
                same.title, same.unplug = f"{same.title} and {s.plays}", f"{same.unplug} and {s.plays}"
                continue
            out.append(Step(f"{cable['from']}: {s.plays}", cable, [s], what, [into[0]], f"the cable that is in {cable['from']}. It goes to {s.plays}"))
    if "rear" in tests and into:
        cable = {
            "kind": "A cable from the rear box's DAC to a 1/4″ plug (for example RCA to 1/4″ TS), long enough to reach",
            "from": "the rear box's DAC, left output", "to": loop_unit.input_label(into[0]),
            "note": "Unplug the rear amplifier from the DAC first. The rear box plays bass noise during this test.",
        }  # fmt: skip
        out.append(Step("Rear box", cable, [], ["rear"], [into[0]], "the cable from the rear box's DAC to its amplifier"))
    return out


def _rear_problem(cfg: HydraConfig, unit: Unit) -> str:
    if cfg.system.node_role != "master" or not cfg.dba.enabled:
        return "This unit has no rear DBA box."
    if not unit.own:
        return "Only possible when Hydra plays through the 16i16. Now it plays through another device, and the two have their own clocks."
    if not unit.cfg.multichannel.enabled or not mc.dba_tap_active(unit.cfg):
        return "The rear box gets no feed from the 16i16's output now."
    if active_transmitter_status() is None:
        return "The AES67 sender to the rear box is not running."
    return ""


def offer(state) -> dict:
    """Everything the page shows before a run."""
    cfg = state.config_store.get()
    unit = loop_unit.find(cfg)
    line = dsp_job.line_job(state)
    why = dict.fromkeys(NAMES, unit if isinstance(unit, str) else "")
    why["line"] = line if isinstance(line, str) else ""
    muted: list[str] = []
    if isinstance(unit, Unit):
        muted = loop_unit.muted_names(unit)
        into = loop_unit.spare_inputs(unit)
        needs_channels = len(loop_unit.free_channels(unit))
        if not needs_channels:
            why |= dict.fromkeys(("live", "rates", "spdif", "sockets", "analog", "rear"), "Hydra uses every channel of the 16i16, so its monitor outputs could not be kept silent.")
        if not why["spdif"] and not unit.optical_adat:
            why["spdif"] = f"The 16i16's digital port is set to '{unit.controls.get('Digital I/O Mode Capture Enum')}'. For this test it must be ADAT, so that S/PDIF uses the RCA sockets."
        if not why["spdif"] and (_spdif_socket(unit) is None or needs_channels < 2):
            why["spdif"] = "Two free channels are needed, and Hydra uses them all."
        if not any(s.kind == "analog" for s in unit.sockets):
            why["analog"] = why["analog"] or "Hydra plays nothing through an analog output of the 16i16."
            if not (_spdif_socket(unit) and _spdif_socket(unit).plays and unit.optical_adat):
                why["sockets"] = why["sockets"] or "Hydra plays only through ADAT. Use the ADAT loop test for that."
        elif not into:
            why["sockets"] = why["analog"] = why["sockets"] or "The line input takes every analog input of the 16i16."
        why["rear"] = why["rear"] or _rear_problem(cfg, unit) or ("" if into else "The line input takes every analog input of the 16i16.")
    tests = []
    for t, name in NAMES.items():
        todo = steps(unit, [t]) if isinstance(unit, Unit) and not why[t] else []
        cables = [{"title": s.title, "unplug": s.unplug, **s.cable} for s in todo]
        tests.append({"id": t, "name": name, "about": ABOUT[t], "why": why[t], "cables": cables, "needs_cable": t in ("spdif", "sockets", "analog", "rear"), "minutes": MINUTES[t] * max(1, len(todo)), "mutes": t != "line"})
    extra = {"line_about": "" if isinstance(line, str) else line["about"]}
    return {"unit": "" if isinstance(unit, str) else "Scarlett 16i16 (4th Gen)", "borrowed": isinstance(unit, Unit) and not unit.own, "muted": muted, "tests": tests, **extra}


# ---------------------------------------------------------------- the run
class NotPossible(RuntimeError):
    """Something changed since the page offered the test."""


class Halted(Exception):
    """The user pressed Stop, or nobody answered."""


def _closed(card: int) -> bool:
    try:
        return Path(f"/proc/asound/card{card}/pcm0p/sub0/status").read_text(encoding="utf-8").strip() == "closed"
    except OSError:
        return True


class LoopRun:
    """One run. ``say``: a line for the log and the page. ``ask``: shows a step and returns the user's answer."""

    lock_text = LOCK

    def __init__(self, state, tests: list[str], stop, say: Callable[[str], None], tell: Callable[[float, str], None], ask: Callable) -> None:
        self.state, self.tests, self.stop, self.say, self.tell, self.ask = state, tests, stop, say, tell, ask
        self.checks: list[dict] = []
        self.muted: list[str] = []

    # ------------------------------------------------------------ helpers
    async def _unit(self, work, *args):
        async with equipment.MONITOR.lock:
            return await asyncio.to_thread(work, *args)

    def _keep(self, part: str, checks: list[dict]) -> None:
        self.checks += [{**c, "part": part} for c in checks]

    async def _job(self, part: str, do: str, slots: dict[int, str], **more) -> dict:
        ask = {
            "config": self.unit.cfg.model_dump(mode="json"), "card": self.unit.card, "do": do, "slots": sorted(slots),
            "camilla": shutil.which("camilladsp") or "/usr/local/bin/camilladsp",
            "native": str(self.state.config_store.path.parent / "native"), **more,
        }  # fmt: skip
        try:
            result = await dsp_job.process("app.system.loop_check", ask, self.stop, self.tell, JOB_S)
        except RuntimeError as exc:
            return {"checks": [{"id": "run", "name": "Test run", "grade": "fail", "text": str(exc)}], "data": {}}
        finally:
            await self._wait_closed()
        if result is None:
            raise Halted("Stopped before the end.")
        return result

    async def _wait_closed(self) -> None:
        """No output comes back on while something can still play."""
        end = time.monotonic() + CLOSED_S
        while not _closed(self.unit.card):
            if time.monotonic() > end:
                raise Unsafe("The 16i16 is still playing test sound, so its outputs stay off. Restart Hydra Sound to switch them on again.")
            await asyncio.sleep(0.1)

    # ------------------------------------------------------------ the parts
    async def run(self) -> None:
        from app.system.confidence import AudioHold

        if "line" in self.tests:
            await self._line()
        rest = [t for t in self.tests if t != "line"]
        if not rest or self.stop.is_set():
            return
        unit = await asyncio.to_thread(loop_unit.find, self.state.config_store.get())
        if isinstance(unit, str):
            raise NotPossible(unit)
        self.unit = unit
        self.guard = Guard(unit, self.state.config_store.path.parent)
        hold = AudioHold(self.state, "the loop tests" if self.lock_text == LOCK else "the Latency Test", self.lock_text)
        try:
            await hold.hold()
            await self._wait_closed()
            await self._unit(self.guard.silence)
            self.muted += loop_unit.muted_names(unit)
            self.say("Muted for these tests: " + "; ".join(self.muted))
            await self._inside(rest)
            await self._cables(rest)
        finally:
            await self._give_back(hold)

    async def _give_back(self, hold) -> None:
        try:
            await self._wait_closed()
            wrong = await self._unit(self.guard.restore)
            if wrong:
                self._keep("After the tests", [{"id": "restore", "name": "16i16 settings", "grade": "fail", "text": f"{len(wrong)} did not come back ({', '.join(wrong[:3])}). Restart Hydra Sound to try again"}])
                logger.error("Loop tests: not put back on the 16i16: %s", "; ".join(wrong))
            else:
                self.muted.clear()
                self.say("The 16i16's outputs and settings are back as they were")
        finally:
            await hold.release()

    async def _line(self) -> None:
        ask = await asyncio.to_thread(dsp_job.line_job, self.state)
        if isinstance(ask, str):
            raise NotPossible(ask)
        self.say(f"Line input path: {ask['about']}. In memory, nothing is muted")
        result = await dsp_job.process("app.system.dsp_check", ask, self.stop, self.tell)
        if result is None:
            raise Halted("Stopped before the end.")
        self._keep(NAMES["line"], [{"id": "input", "name": "Checked", "grade": "pass", "text": ask["about"]}, *result["checks"]])

    async def _inside(self, tests: list[str]) -> None:
        for t in ("live", "rates"):
            if t in tests:
                self.say(f"{NAMES[t]}: all outputs are off")
                await self._unit(self.guard.record)
                self._keep(NAMES[t], (await self._job(t, t, {}))["checks"])

    async def _cables(self, tests: list[str]) -> None:
        await self._cable_steps(steps(self.unit, tests))

    async def _cable_steps(self, todo: list[Step]) -> None:
        touched = False
        for i, step in enumerate(todo):
            problem, more = "", True
            while more:
                answer = await self._show(i, len(todo), step, problem)
                if answer == "skip":
                    self._keep(step.title, [{"id": "skipped", "name": "Skipped", "grade": "warn", "text": "Not tested"}])
                    break
                touched, more = True, False
                for s in step.sockets or [None]:
                    problem = await self._through(step, s)
                    if problem:
                        self.say(problem)
                        more = True
                        break
        if touched:
            await self.ask({
                "kind": "finish", "title": "Put your own cables back",
                "text": "Take the test cable out and plug your speaker cables in as they were. All outputs are still off, so nothing can pop. Press Done when that is finished: the outputs come back on.",
            })  # fmt: skip

    async def _show(self, i: int, of: int, step: Step, problem: str) -> str:
        return await self.ask({
            "kind": "cable", "title": f"Cable {i + 1} of {of}: {step.title}", "n": i + 1, "of": of, "cable": step.cable, "problem": problem,
            "unplug": step.unplug, "then": step.data.get("then", ""), "tests": [NAMES.get(t, step.title) for t in step.tests],
        })  # fmt: skip

    async def _through(self, step: Step, s: Socket | None) -> str:
        """Test one socket. Returns what is wrong with the cable, or ""."""
        free = loop_unit.free_channels(self.unit)
        if s is None:  # the rear box
            slots = {free[0]: step.into[0]}
            await self._unit(self.guard.silence)
            await self._unit(self.guard.record, slots)
            result = await self._job("rear", "rear", slots, seconds=REAR_SECONDS, cable=step.cable)
        else:
            if s.kind == "spdif":
                slots, channels = {free[1]: "S/PDIF 1", free[0]: "S/PDIF 2"}, [s.channel, s.channel + 1]
            else:
                slots, channels = {free[0]: step.into[0]}, [s.channel]
            await self._unit(self.guard.record, slots)
            try:
                await self._unit(self.guard.open_only, s)
                result = await self._job(s.label, "socket", slots, channels=channels, what=step.tests, kind=s.kind, cable=step.cable, turned=loop_unit.turned(s))
            finally:
                await self._unit(self.guard.close)
        if problem := result["data"].get("cable"):
            return problem
        self._keep(step.title, result["checks"])
        return ""
