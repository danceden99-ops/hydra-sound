"""Runs the output checker on every setup Hydra Sound makes, and reports.

With "stop unsafe setups" off (``output_check.stop_unsafe``), the work is done by one thread in the background with a
copy of the settings, so that it can neither delay a stream nor break one: whatever goes wrong in here ends as a line in
the log. With it on, ``setup``, ``bypass``, ``start_volume`` and ``measure`` wait for the answer and return why the
setup is refused ("" = go ahead). A setup that cannot be checked is refused as well. The caller then keeps the old
setup, or starts with CamillaDSP's main volume muted. Hydra never touches that one otherwise, so no volume change
undoes it, and it also silences a setup without any volume control.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime

from app.output import checker, stamp
from app.output.checker import Facts, Finding

logger = logging.getLogger("app.output_check")

# Where a setup is made -> how the log and the page call it.
PLACES = {
    "players": "Players",
    "line": "Line input",
    "live": "EQ change while playing",
    "rear": "Rear or subwoofer box",
    "measure": "Subwoofer Tuning",
    "bypass": "Straight to the DAC",
    "start": "Start volume",
}
STREAMS = ("players", "line", "rear")  # a refused one of these starts muted
PENDING = 6  # with more than this waiting, the oldest of the same place is stale anyway


@dataclass
class Result:
    place: str
    when: datetime
    findings: list[Finding]
    ms: float = 0.0
    error: str = ""
    stopped: bool = False
    checked: int = 1  # setups looked at since the start of Hydra Sound
    unsafe: int = 0

    @property
    def ok(self) -> bool:
        return not self.findings and not self.error

    @property
    def why(self) -> str:
        return f"it could not be checked ({self.error})" if self.error else "; ".join(f.text for f in self.findings)


class OutputRefused(RuntimeError):
    """The output checker does not let this setup play. What plays now goes on."""


class Watch:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pool: ThreadPoolExecutor | None = None
        self._jobs: OrderedDict[int, Future] = OrderedDict()
        self._last: dict[str, Result] = {}
        self._turn = 0
        self._stream = ""  # the kind of setup that plays, or would play next

    # ---------------------------------------------------------------- work
    def _submit(self, place: str, work) -> None:
        with self._lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="output_check")
            for key in [k for k, j in self._jobs.items() if j.done()]:
                del self._jobs[key]
            if len(self._jobs) >= PENDING:
                self._jobs.popitem(last=False)[1].cancel()
            self._turn += 1
            self._jobs[self._turn] = self._pool.submit(self._run, place, work)

    def _run(self, place: str, work, stop: bool = False) -> Result:
        t0, error, findings = time.perf_counter(), "", []
        try:
            findings = work()
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            logger.debug("output check failed", exc_info=True)
        return self.note(place, findings, (time.perf_counter() - t0) * 1000.0, error, stop)

    def look(self, place: str, work, stop: bool) -> str:
        """Check now and return why it is refused, or check in the background and let it pass."""
        if place in STREAMS:
            self._stream = place
        if not stop:
            self._submit(place, work)
            return ""
        self.wait()  # an answer from before the switch was turned must not come after this one
        return self._run(place, work, stop=True).why

    def note(self, place: str, findings: list[Finding], ms: float = 0.0, error: str = "", stop: bool = False) -> Result:
        """Keep a result. The log gets a line when the answer is another one than the last time."""
        with self._lock:
            old = self._last.get(place)
            new = Result(place, datetime.now().astimezone(), list(findings), ms, error, stop and bool(findings or error))
            if old is not None:
                new.checked, new.unsafe = old.checked + 1, old.unsafe
            new.unsafe += bool(findings)
            self._last[place] = new
        if old is not None and (old.findings, old.error, old.stopped) == (new.findings, new.error, new.stopped):
            return new
        name = PLACES.get(place, place)
        if error:
            logger.warning("[output check] %s: could not be checked (%s). %s", name, error, STOPPED.get(place, MUTED) if stop else "Nothing was changed.")
        for f in new.findings:
            logger.warning("[output check] %s: UNSAFE (%s): %s. %s", name, f.rule, f.text, STOPPED.get(place, MUTED) if stop else "Report only: it was not stopped.")
        if new.ok:
            logger.info("[output check] %s: safe (%.0f ms)%s", name, ms, "" if old is None else ", was not before")
        return new

    # ---------------------------------------------------------------- answers
    def wait(self, timeout: float = 10.0) -> None:
        with self._lock:
            jobs = list(self._jobs.values())
        end = time.monotonic() + timeout
        for j in jobs:
            if not j.cancelled():
                j.exception(max(0.0, end - time.monotonic()))

    def results(self) -> list[Result]:
        with self._lock:
            return [self._last[p] for p in PLACES if p in self._last]

    def held(self) -> Result | None:
        """The refused setup that keeps the speakers muted now, or from the next stream on."""
        with self._lock:
            r = self._last.get(self._stream)
        return r if r is not None and r.stopped else None

    def forget(self) -> None:
        self.wait()
        with self._lock:
            self._last.clear()
            self._stream = ""


MUTED = "STOPPED: the sound starts muted"
STOPPED = {"live": "REFUSED: what plays now goes on unchanged", "measure": "STOPPED: no test sound is played", "bypass": "STOPPED: the sound goes through CamillaDSP"}
WATCH = Watch()


# ---------------------------------------------------------------- what the rest of Hydra calls
def facts(cfg, source: str = "input_a", *, bridge: bool = False, lfe: bool = False) -> Facts:
    """This box as it is set now. ``cfg``: the settings that the setup was made from."""
    from app.audio import mimo_play
    from app.audio import multichannel as mc
    from app.audio.camilladsp import get_effective_max_volume, percent_to_db

    v = cfg.volume
    limit = percent_to_db(get_effective_max_volume(v), v.curve) if v.mode == "software" else None
    many = cfg.multichannel.enabled
    if cfg.system.node_role == "slave_dba":
        return Facts(cfg.model_copy(deep=True), "rear", limit)
    return Facts(
        cfg.model_copy(deep=True), "multichannel" if many else "stereo", limit, source,
        mimo=many and not bridge and mimo_play.active(cfg, source) is not None, tap=many and mc.dba_tap_active(cfg), lfe=lfe,
    )  # fmt: skip


def stops(cfg) -> bool:
    """Is "stop unsafe setups" on?"""
    return cfg is not None and cfg.output_check.stop_unsafe


def setup(place: str, conf: dict | str, cfg, source: str = "input_a", *, bridge: bool = False, lfe: bool = False) -> str:
    """A finished setup, about to be used. Returns why it is refused, or "". Never raises."""
    if cfg is None:
        return ""
    try:
        about = facts(cfg, source, bridge=bridge, lfe=lfe)
        return WATCH.look(place, lambda: checker.check(conf, about), stops(cfg))
    except Exception as exc:
        return _failed(place, exc, cfg)


def _failed(place: str, exc: Exception, cfg) -> str:
    r = WATCH.note(place, [], error=f"{type(exc).__name__}: {exc}", stop=stops(cfg))
    return r.why if r.stopped else ""


def bypass(cfg) -> str:
    """Players are about to get the DAC itself."""
    if cfg is None:
        return ""
    try:
        r = WATCH.note("bypass", checker.check_bypass(cfg), stop=stops(cfg))
    except Exception as exc:
        return _failed("bypass", exc, cfg)
    return r.why if r.stopped else ""


def start_volume(db: float, muted: bool, cfg) -> str:
    if cfg is None or cfg.volume.mode != "software":
        return ""
    try:
        from app.audio.camilladsp import get_effective_max_volume, percent_to_db

        limit = percent_to_db(get_effective_max_volume(cfg.volume), cfg.volume.curve)
        r = WATCH.note("start", checker.check_start(db, muted, limit), stop=stops(cfg))
    except Exception as exc:
        return _failed("start", exc, cfg)
    return r.why if r.stopped else ""


def measure(conf: dict, cfg, plan) -> str:
    """The test setup of Subwoofer Tuning."""
    try:
        from app.audio.camilladsp import get_effective_max_volume, percent_to_db

        v = cfg.volume
        buses = {b.id: b for b in cfg.outputs}
        targets = {ch: t.label for t in plan.targets for ch in t.channels}
        cuts = {
            ch: buses[t.bus_id].speaker_eq.low_cut.model_copy()
            for t in plan.targets
            if t.bus_id in buses and buses[t.bus_id].speaker_eq.enabled and buses[t.bus_id].speaker_eq.low_cut.enabled
            for ch in t.channels
        }
        about = {
            "targets": targets, "protected": dict(plan.protected), "cuts": cuts,
            "free": {c for c in (plan.ref_channel, plan.aux_channel) if c is not None},
            "limit_db": percent_to_db(get_effective_max_volume(v), v.curve) if v.mode == "software" else None,
        }  # fmt: skip
        return WATCH.look("measure", lambda: checker.check_measure(conf, **about), stops(cfg))
    except Exception as exc:
        return _failed("measure", exc, cfg)


def problem(cfg, template=None) -> str:
    """Why the speakers are muted by the output checker, for the health status; "" when they are not.

    ``template``: the players' setup file. When somebody changed it by hand, the start script mutes the next stream."""
    if not stops(cfg):
        return ""
    if (r := WATCH.held()) is not None:
        return f"{PLACES[r.place]}: {r.why}"
    if template is not None and WATCH._stream == "players" and template.exists() and not stamp.good(template):
        return f"{PLACES['players']}: the file {template.name} was changed and not checked"
    return ""


def view() -> list[dict]:
    """For the page."""
    return [
        {
            "place": PLACES[r.place], "ok": r.ok, "when": r.when.isoformat(timespec="seconds"), "checked": r.checked, "unsafe": r.unsafe,
            "findings": [f.text for f in r.findings], "error": r.error, "stopped": r.stopped,
        }
        for r in WATCH.results()
    ]  # fmt: skip


def header_lines(stop: bool = False) -> list[str]:
    """For the top of a downloaded log."""
    rows = WATCH.results()
    mode = "unsafe setups are stopped" if stop else "report only, nothing is stopped"
    if not rows:
        return [f"# output check ({mode}): nothing has been checked since Hydra Sound started"]
    out = [f"# output check ({mode}):"]
    for r in rows:
        now = "could not be checked: " + r.error if r.error else "safe" if r.ok else "UNSAFE"
        now += ", STOPPED" if r.stopped else ""
        out.append(f"#   {PLACES[r.place]}: {now} | last {r.when:%Y-%m-%d %H:%M:%S} | {r.checked} checked, {r.unsafe} unsafe" + (f" | {r.ms:.0f} ms" if r.ms else ""))
        out += [f"#       {f.rule}: {f.text}" for f in r.findings]
    return out
