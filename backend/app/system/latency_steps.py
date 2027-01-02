"""The Latency Test with a Scarlett 16i16: what can be measured on this unit now, the cables for it, the run, and the result.

It runs like the loop tests (``loop_tests``): every output is off and read back first, a cable step switches on the one
socket it names, and everything is put back at the end, also after a crash. ``latency_loop`` does the measuring.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from datetime import datetime
from pathlib import Path

import numpy as np
from app.audio import camilladsp, interfaces
from app.audio import multichannel as mc
from app.audio import profiles as prof
from app.audio.avr_reader import FEET_PER_MS
from app.config import HydraConfig
from app.output import engine
from app.system import dsp_job, latency_report, loop_unit
from app.system.loop_tests import (
    JOB_S,
    REAR_SECONDS,
    Halted,
    LoopRun,
    NotPossible,
    Step,
    steps,
)
from app.system.loop_unit import Socket, Unit
from app.system.safe_file import write_safely

logger = logging.getLogger(__name__)

RESULTS_FILE = "latency_measured.json"
MODES = ("standard", "low", "lowest")
STARTS, SECONDS, LONG_S = 3, 6, 45
CENTER_S = 75
PATCH = "1/4″ patch cable, balanced (TRS) or plain (TS)"
TOSLINK = "Optical cable (Toslink, for ADAT)"
RCA_QUARTER = "RCA to 1/4″ TS cable"
TO_IN5 = loop_unit.input_label("Analogue 5")
TO_IN6 = loop_unit.input_label("Analogue 6")
NAMES = {
    "inside": "Hydra and every output", "converters": "The 16i16's converters", "tweeter": "Tweeter DAC on S/PDIF", "rear": "Rear box's DAC",
    "optical": "Optical link", "movie_subs": "Movie path to the equipment-room subs", "movie_front": "Movie path to the front speakers", "center": "Center against front, from the AV receiver",
}  # fmt: skip
ABOUT = {
    "inside": "Line input to output with your real settings: each DSP profile, and the three latency modes. Also how far each output is behind, compared with its settings.",
    "converters": "What the analog output and the analog input add. Together with the first measurement this is the delay from socket to socket.",
    "tweeter": "How much later the DAC on the S/PDIF output plays (for example a FiiO Warmer) than the 16i16's own line outputs. Needed to line tweeters up with woofers.",
    "rear": "How far the rear box's DAC is from its setting, network and DAC included.",
    "optical": "What one trip out of the optical output and back into the optical input adds.",
    "movie_subs": "From the second 16i16's input (where the AV receiver comes in) through Hydra, and back to the second 16i16's line output 3.",
    "movie_front": "From the second 16i16's input through Hydra to this unit's line output: the front speakers in movies.",
    "center": "The AV receiver plays the same sound on center and front left. Shows whether its distances really make up for Hydra's delay.",
}
MINUTES = {"inside": 4, "converters": 0.5, "tweeter": 0.5, "rear": 2.5, "optical": 0.5, "movie_subs": 0.5, "movie_front": 0.5, "center": 1.5}
SECOND = "the second 16i16"


def _cable(kind: str, start: str, end: str, note: str = "") -> dict:
    return {"kind": kind, "from": start, "to": end, **({"note": note} if note else {})}


def _both_ways() -> list[dict]:
    return [
        _cable(TOSLINK, "this 16i16's Optical Out (ADAT)", f"{SECOND}'s Optical In"),
        _cable(TOSLINK, f"{SECOND}'s Optical Out", "this 16i16's Optical In (ADAT)"),
    ]


# ---------------------------------------------------------------- the setups
def _reference(unit: Unit) -> int:
    """A playing channel (from 1) for the noise. Its neighbour is free too: S/PDIF always plays a pair."""
    free = loop_unit.free_channels(unit)[1:]  # the first one keeps the monitor groups silent
    pair = next((n for n in sorted(free) if n + 1 in free), None)
    if pair is None:
        raise NotPossible("Hydra uses nearly every channel of the 16i16. The test needs two free ones next to each other.")
    return pair


def _variants(cfg: HydraConfig) -> list[tuple[str, str, HydraConfig]]:
    """(id, name, settings): each profile as it is, then the movie profile (or the only settings) in the other latency modes."""
    out: list[tuple[str, str, HydraConfig]] = []
    main, main_name = cfg, "Your settings"
    if cfg.profiles.enabled:
        line = cfg.renderers.usb_input
        movie = prof.profile_for_input(cfg, "spdif" if line.input_type == "spdif" else "analog")
        for p in cfg.profiles.profiles:
            own = cfg if p.id == cfg.profiles.active_id else prof.switch(cfg, p.id)[0]
            out.append((p.id, p.name, own))
            if p.id == movie:
                main, main_name = own, p.name
        out.sort(key=lambda v: v[2] is not main)  # the one that the line input uses comes first
    else:
        out.append(("own", main_name, cfg))
    for mode in MODES:
        if mode != main.audio.latency_mode:
            other = main.model_copy(deep=True)
            other.audio.latency_mode = mode
            out.append((mode, main_name, other))
    return out


def _line_at(cfg: HydraConfig, unit: Unit) -> tuple[int, bool]:
    """(first recording channel of the line input, from 0; is there an LFE)"""
    line = cfg.renderers.usb_input
    if line.enabled and line.input_port and interfaces.card_number(line.device_id) == unit.card:
        jack = interfaces.input_jack(unit.device_id, line.input_port)
        if jack is not None:
            return jack.channel, bool(jack.lfe)
    return 0, False


def setup(cfg: HydraConfig, *, level_db: float | None = None) -> dict:
    """One run for ``latency_loop``: the line input's CamillaDSP setup for these settings, on the 16i16 alone."""
    unit = loop_unit.find(cfg)
    if isinstance(unit, str):
        raise NotPossible(unit)
    played = unit.cfg.model_copy(deep=True)
    if not played.multichannel.enabled:
        raise NotPossible("Hydra could not find out how many channels the 16i16 has. Restart Hydra Sound with the 16i16 connected.")
    # Feeds to other boxes end elsewhere, and take no time from the card's channels.
    played.dba.enabled = False
    played.outputs = [b for b in played.outputs if b.transport == "local"]
    rate = mc.fixed_rate(played) or 96000
    line, lfe = _line_at(played, unit)
    if not lfe:
        played.renderers.usb_input.input_port = ""
    if not played.multichannel.matrix.get("input_b"):
        played.multichannel.matrix["input_b"] = list(played.multichannel.matrix.get("input_a") or [])
    conf = mc.build_multichannel_camilladsp_config(
        played, "input_b", capture_rate=rate, capture_device=unit.device_id, capture_format="S32_LE", bridge=True,
        capture_channel_count=loop_unit.channels_at(rate), capture_first=line,
    )  # fmt: skip
    v = played.volume
    db = camilladsp.percent_to_db(min(int(v.current_volume), camilladsp.get_effective_max_volume(v)), v.curve) if v.mode == "software" else 0.0
    return {
        "setup": conf, "config": played.model_dump(mode="json"), "line": line, "lfe": lfe, "ref": _reference(unit) - 1,
        "volume": engine.state_text(Path("latency.yml"), db if level_db is None else min(db, level_db), False),
        "mode": played.audio.latency_mode, "rate": rate,
    }  # fmt: skip


# ---------------------------------------------------------------- what is possible, and the cables
def _spdif_plays(unit: Unit) -> str:
    return " and ".join(s.plays for s in unit.sockets if s.kind == "spdif")


def _taken_out(unit: Unit, port: str) -> str:
    plays = next((s.plays for s in unit.sockets if s.port == port), "")
    return f"the cable that is in {loop_unit.socket_label(port)}" + (f". It goes to {plays}" if plays else ", if there is one")


def cable_steps(unit: Unit, tests: list[str]) -> list[Step]:
    """In an order that moves as few cables as possible."""
    ref = _reference(unit)
    line3 = Socket("Analogue 3", loop_unit.socket_label("Analogue 3"), ref, "", "analog")
    adat = Socket("ADAT 1", loop_unit.socket_label("ADAT 1"), ref, "", "adat")
    out: list[Step] = []
    # The DAC is compared with the 16i16's own output, so that one is always measured with it.
    if "converters" in tests or "tweeter" in tests:
        out.append(Step(NAMES["converters"], _cable(PATCH, line3.label, TO_IN5), [line3], ["converters"], ["Analogue 5"], _taken_out(unit, "Analogue 3")))
    if "tweeter" in tests:
        spdif = Socket("S/PDIF 1", loop_unit.socket_label("S/PDIF 1"), ref, "", "spdif")
        plays = _spdif_plays(unit)
        cable = _cable("Coax digital cable (RCA to RCA, 75 ohm)", spdif.label, "the DAC's coax input", "Use the DAC's own cable if it is connected already. Its volume at a normal listening level, and its amplifier unplugged or off.")
        cable["more"] = [_cable(RCA_QUARTER, "the DAC's left line output (RCA)", TO_IN5)]
        out.append(Step(NAMES["tweeter"], cable, [spdif], ["tweeter"], ["Analogue 5"], f"the cable from the DAC to the amplifier of {plays}" if plays else "the cable from the DAC to its amplifier"))
    if "rear" in tests:
        out += steps(unit, ["rear"])
    if "optical" in tests:
        cable = _cable(TOSLINK, "this 16i16's Optical Out (ADAT)", "the same 16i16's Optical In (ADAT)", "One short optical cable on the one unit, as a loop.")
        out.append(Step(NAMES["optical"], cable, [adat], ["optical"], ["ADAT 1"], "both optical cables of this 16i16, if there are any"))
    needs = f"{SECOND[0].upper() + SECOND[1:]} must be set up by the Equipment-room 16i16 monitor on its own Hydra box, and that box must be on."
    if "movie_subs" in tests:
        cable = _both_ways()[0] | {"note": needs}
        cable["more"] = [_both_ways()[1], _cable(PATCH, f"{SECOND}'s Line output 3 (back)", f"{SECOND}'s Line input 1 (front)", "Gain knob of input 1 all the way down.")]
        out.append(Step(NAMES["movie_subs"], cable, [adat], ["movie_subs"], ["ADAT 1"], f"the amplifier and receiver cables from {SECOND}"))
    if "movie_front" in tests:
        cable = _both_ways()[0] | {"note": needs}
        cable["more"] = [_both_ways()[1], _cable(PATCH, f"this 16i16's {line3.label}", f"{SECOND}'s Line input 1 (front)", "Gain knob of input 1 all the way down. Both units have to stand close enough for this cable.")]
        out.append(Step(NAMES["movie_front"], cable, [line3], ["movie_front"], ["ADAT 1"], f"the patch cable between {SECOND}'s own sockets, and {_taken_out(unit, 'Analogue 3')}"))
    if "center" in tests and (front := _front(unit)):
        cable = _cable(RCA_QUARTER, "the AV receiver's Front Left pre-out", "Line input 1 (front)", "Gain knob of input 1 all the way down. Receiver: Straight, volume about -20 dB.")
        cable["more"] = [_cable(RCA_QUARTER, "the AV receiver's Center pre-out", TO_IN5), _cable(PATCH, front.label, TO_IN6, "The big Output knob on the front changes this output: turn it to the middle." if front.port in ("Analogue 1", "Analogue 2") else "")]
        out.append(Step(NAMES["center"], cable, [front], ["center"], ["Analogue 5", "Analogue 6"], f"the cables that are in Line inputs 1, 5 and 6, and {_taken_out(unit, front.port)}",
                        data={"then": "Play the clip “Center against front” on the player that is connected to the receiver. It lasts 2 minutes."}))
    return out


def _front(unit: Unit) -> Socket | None:
    """The line output that plays front left: not a subwoofer, and the woofers before the tweeters."""
    roles = {b.channel_offset + 1: b.crossover_role for b in unit.cfg.outputs if b.transport == "local"}
    mine = [s for s in unit.sockets if s.kind == "analog" and "Line output" in s.label and roles.get(s.channel) not in (None, "subwoofer")]
    return next(iter(sorted(mine, key=lambda s: roles[s.channel] == "tweeter")), None)


def offer(state) -> dict:
    """Everything the page shows before a run."""
    from app.system.loop_tests import _rear_problem

    cfg = state.config_store.get()
    unit = loop_unit.find(cfg)
    why = dict.fromkeys(NAMES, unit if isinstance(unit, str) else "")
    if isinstance(unit, Unit):
        try:
            setup(cfg)
        except NotPossible as exc:
            why = dict.fromkeys(NAMES, str(exc))
        if not unit.optical_adat:
            text = f"The 16i16's digital port is set to '{unit.controls.get('Digital I/O Mode Capture Enum')}'. It must be ADAT."
            why |= {t: why[t] or text for t in ("tweeter", "optical", "movie_subs", "movie_front")}
        why["rear"] = why["rear"] or _rear_problem(cfg, unit)
        if _front(unit) is None:
            why["center"] = why["center"] or "Hydra plays no front speaker through a line output of the 16i16."
    tests = []
    for t, name in NAMES.items():
        todo = cable_steps(unit, [t]) if isinstance(unit, Unit) and not why[t] else []
        cables = [{"title": s.title, "unplug": s.unplug, **s.cable} for s in todo]
        tests.append({"id": t, "name": name, "about": ABOUT[t], "why": why[t], "cables": cables, "needs_cable": t != "inside", "minutes": MINUTES[t], "mutes": True})
    return {
        "unit": "" if isinstance(unit, str) else "Scarlett 16i16 (4th Gen)", "borrowed": isinstance(unit, Unit) and not unit.own,
        "muted": loop_unit.muted_names(unit) if isinstance(unit, Unit) else [], "tests": tests, "last": load(state.config_store.path.parent),
    }  # fmt: skip


def load(folder: Path) -> dict | None:
    try:
        data = json.loads((folder / RESULTS_FILE).read_text(encoding="utf-8"))
        return data if isinstance(data.get("rows"), list) else None
    except (OSError, ValueError, AttributeError):
        return None


# ---------------------------------------------------------------- the run
def _spread(starts: list[float]) -> float:
    return round((max(starts) - min(starts)) / 2, 1)


class LatencyRun(LoopRun):
    lock_text = "The Latency Test is running"

    def __init__(self, state, tests: list[str], *rest) -> None:
        super().__init__(state, tests, *rest)
        self.found: dict[str, dict] = {}
        self.variants: list[tuple[str, str, dict]] = []

    async def _measure(self, do: str, runs: list[dict], **more) -> dict:
        ask = {"do": do, "card": self.unit.card, "runs": runs, "camilla": shutil.which("camilladsp") or "/usr/local/bin/camilladsp", **more}
        try:
            result = await dsp_job.process("app.system.latency_loop", ask, self.stop, self.tell, JOB_S)
        except RuntimeError as exc:
            return {"error": str(exc)}
        finally:
            await self._wait_closed()
        if result is None:
            raise Halted("Stopped before the end.")
        return result["data"]

    def _fail(self, part: str, text: str) -> None:
        self._keep(part, [{"id": "run", "name": "Measurement", "grade": "fail", "text": text}])

    async def _inside(self, tests: list[str]) -> None:
        self.variants = [(i, n, setup(c)) for i, n, c in _variants(self.state.config_store.get())]
        if "inside" not in tests:
            return
        self.say("Hydra and every output: the sound goes round inside the 16i16. All outputs are off")
        line = self.variants[0][2]["line"]
        # The reference is recorded inside the unit, and the same again on the line input's channel.
        await self._unit(self.guard.record, {line + 1: f"PCM {self.variants[0][2]['ref'] + 1}"})
        runs = [{**s, "id": i, "name": f"{n}, {s['mode'].capitalize()}", "starts": STARTS, "seconds": SECONDS} for i, n, s in self.variants]
        runs.append({**self.variants[0][2], "id": "long", "name": "A longer look", "starts": 1, "seconds": LONG_S})
        data = await self._measure("inside", runs)
        if why := data.get("error") or data.get("cable"):
            self._fail(NAMES["inside"], why)
            return
        self.found["inside"] = data
        outputs = data["runs"][0]["outputs"]
        wrong = [o for o in outputs if abs(o["off_ms"]) > 0.1]
        text = "; ".join(f"{o['name']} is {abs(o['off_ms']):.2f} ms too {'late' if o['off_ms'] > 0 else 'early'}" for o in wrong) or f"All {len(outputs)} outputs are as far apart as the settings say, within 0.1 ms"
        self._keep(NAMES["inside"], [{"id": "apart", "name": "Outputs against each other", "grade": "fail" if wrong else "pass", "text": text}])

    async def _cables(self, tests: list[str]) -> None:
        self.todo = cable_steps(self.unit, tests)
        await self._cable_steps(self.todo)

    async def _through(self, step: Step, s: Socket | None) -> str:
        test = step.tests[0]
        if test == "rear":
            free = loop_unit.free_channels(self.unit)
            slots = {free[0]: step.into[0]}
            await self._unit(self.guard.silence)
            await self._unit(self.guard.record, slots)
            result = await self._job("rear", "rear", slots, seconds=REAR_SECONDS, cable=step.cable)
            data = result["data"]
            if not data.get("cable"):
                self._keep(step.title, [c for c in result["checks"] if c["id"] != "late"])
        else:
            run = {**self.variants[0][2], "seconds": SECONDS + 4}
            slots, more = {run["line"] + 1: step.into[0]}, {}
            if test == "center":
                free = [n for n in loop_unit.free_channels(self.unit) if n not in (1, 2, 3)]
                slots = {1: "Analogue 1", 2: "Analogue 2", free[0]: step.into[0], free[1]: step.into[1]}
                cfg = self._for_receiver()
                run = {**setup(cfg, level_db=None), "seconds": CENTER_S, "center": free[0] - 1, "front": free[1] - 1, "front_channel": s.channel - 1}
                run["line"] = 0
            await self._unit(self.guard.record, slots)
            try:
                await self._unit(self.guard.open_only, s)
                data = await self._measure("center" if test == "center" else "through", [run], **more)
            finally:
                await self._unit(self.guard.close)
        if problem := data.get("cable"):
            return problem + self._hint(test)
        if why := data.get("error"):
            self._fail(step.title, why)
            return ""
        self.found[test] = data
        return ""

    def _for_receiver(self) -> HydraConfig:
        """The line input's settings, with the receiver on the analog inputs 1 and 2 for this test."""
        cfg = _variants(self.state.config_store.get())[0][2].model_copy(deep=True)
        line = cfg.renderers.usb_input
        line.enabled, line.device_id, line.input_port = True, self.unit.device_id, "front_1_2"
        return cfg

    @staticmethod
    def _hint(test: str) -> str:
        return {
            "tweeter": " Is the DAC on, on its coax input, and not muted?",
            "optical": " Check that both ends of the optical cable click in. The plugs fit only one way round.",
            "movie_subs": " Does the Equipment-room 16i16 monitor say Ready? It needs both optical cables for its clock.",
            "movie_front": " Does the Equipment-room 16i16 monitor say Ready? It needs both optical cables for its clock.",
            "converters": "", "rear": "", "center": "",
        }[test]  # fmt: skip

    # ------------------------------------------------------------ the result
    def finish(self) -> list[dict]:
        """The table, and the checks that go with it. Saved, and given to the delay budget."""
        cfg = self.state.config_store.get()
        rows = result_rows(self.found, self.variants, cfg)
        if not rows:
            return []
        folder = self.state.config_store.path.parent
        version = getattr(self.state, "cluster_version_info", None) or {}
        now = str(version.get("git_tag") or version.get("app_version") or "")
        before = load(folder) or {}
        names = {r["test"] for r in rows}
        kept = [r for r in before.get("rows", []) if r.get("test") not in names]  # other measurements stay, with their date
        when = datetime.now().astimezone().isoformat(timespec="seconds")
        order = list(NAMES)
        rows = sorted([{**r, "when": when, "version": now} for r in rows] + kept, key=lambda r: order.index(r["test"]) if r["test"] in order else 99)
        raw = {**before.get("raw", {}), **self.found}
        write_safely(folder / RESULTS_FILE, json.dumps({"when": when, "version": now, "rows": rows, "raw": raw}))
        self._budget(folder, now, raw)
        for r in rows:
            logger.info("Latency test: %s: %s%s", r["name"], r["value"], f" ({r['note']})" if r.get("note") else "")
        return rows

    def _budget(self, folder: Path, version: str, raw: dict) -> None:
        """What the front delay budget uses: one figure for each latency mode, from socket to socket."""
        if "inside" not in self.found and "converters" not in self.found or "inside" not in raw:
            return
        extra = (raw.get("converters") or {}).get("extra_ms")
        modes: dict[str, dict] = {}
        for (_id, _name, s), r in zip(self.variants, raw["inside"]["runs"], strict=False):
            if s["mode"] not in modes:
                ms = float(np.median(r["starts"])) + (extra or 0.0)
                modes[s["mode"]] = {"mode": s["mode"], "ok": True, "ms": round(ms, 2), "feet": round(ms * FEET_PER_MS, 1), "plus_minus_ms": _spread(r["starts"])}
        how = f"with your settings at {self.variants[0][2]['rate'] / 1000:g} kHz" + ("" if extra is not None else ", without the converters")
        latency_report.save_results(folder, version=version, interface="Scarlett 16i16 (4th Gen)", baseline_ms=0.0, results=[modes[m] for m in MODES if m in modes], how=how)


def _row(test: str, name: str, ms: float | None, note: str = "", spread: float = 0.0) -> dict:
    value = "" if ms is None else f"{ms:.1f} ms" + (f" ± {spread:.1f}" if spread >= 0.05 else "")
    return {"test": test, "name": name, "ms": None if ms is None else round(ms, 2), "value": value, "note": note}


def result_rows(found: dict, variants: list, cfg: HydraConfig) -> list[dict]:
    """The measurements in plain figures. ms: what the row is about."""
    rows: list[dict] = []
    extra = {t: found[t]["extra_ms"] for t in ("converters", "tweeter", "optical", "movie_subs", "movie_front") if t in found}
    own = None
    if "inside" in found:
        runs = found["inside"]["runs"]
        for (_id, name, s), r in zip(variants, runs, strict=False):
            ms = float(np.median(r["starts"]))
            own = ms if own is None else own
            rows.append(_row("inside", f"Hydra, {name}, {s['mode'].capitalize()}", ms, f"At {r['rate'] / 1000:g} kHz, without converters. Starts: {', '.join(f'{x:.1f}' for x in r['starts'])}", _spread(r["starts"])))
        if (settled := runs[-1].get("settled")) is not None:
            rows.append(_row("inside", "The same, after 45 seconds", settled, "Hydra evens out its buffer slowly while it plays"))
        fir = own or 0.0
        for o in runs[0]["outputs"]:
            total = fir + o["set_ms"] + o["off_ms"]
            rows.append(_row("inside", f"Input to {o['name']}", total, f"{o['set_ms'] + o['off_ms']:.2f} ms behind the input. The settings say {o['set_ms']:.2f} ms"))
    if "converters" in extra:
        rows.append(_row("converters", "Converters, out and in", extra["converters"], f"Socket to socket, Hydra takes {own + extra['converters']:.1f} ms" if own is not None else "To add to Hydra's own delay"))
    if "tweeter" in extra and "converters" in extra:
        late = extra["tweeter"] - extra["converters"]
        does = "Delay the other speakers by this much, or leave it to the tweeter alignment in REW" if late > 0.02 else "The tweeters need this much delay" if late < -0.02 else "Nothing to correct"
        rows.append({**_row("tweeter", "S/PDIF DAC after the line outputs", late, does), "value": f"{late:+.2f} ms"})
    if "rear_ms" in found.get("rear", {}):
        d = cfg.dba
        rows.append({**_row("rear", "Rear DAC against its setting", found["rear"]["rear_ms"], f"The way through its DAC, the network link and the 16i16's input. Its setting is {d.rear_delay_ms:.2f} ms"), "value": f"{found['rear']['rear_ms']:+.2f} ms"})
    if "optical" in extra:
        rows.append({**_row("optical", "Optical link, one trip out and in", extra["optical"], "Without converters"), "value": f"{extra['optical']:.2f} ms"})
    for t, name in (("movie_subs", "AV receiver to equipment-room subs"), ("movie_front", "AV receiver to front speakers")):
        if t in extra:
            rows.append(_row(t, name, extra[t] if own is None else own + extra[t], f"Both 16i16s, the optical link and the converters add {extra[t]:.2f} ms to Hydra's own delay" if own is not None else "To add to Hydra's own delay. Measure Hydra as well for the total"))
    if "center" in found:
        rows.append(_center_row(found["center"], cfg))
    return rows


def _center_row(c: dict, cfg: HydraConfig) -> dict:
    late = c["front_after_center_ms"]
    text = f"The receiver itself sends front left {abs(c['avr_ms']):.1f} ms {'after' if c['avr_ms'] > 0 else 'before'} the center"
    d = ((cfg.avr.baseline or {}).get("distances_ft") or {}) if cfg.avr else {}
    if "Front_L" in d and "Center" in d:
        # The nearer speaker has to wait for the other one.
        want = (float(d["Center"]) - float(d["Front_L"])) / FEET_PER_MS
        off = late - want
        text += f". For your distances before Hydra (front left {d['Front_L']:g} ft, center {d['Center']:g} ft) it should be {want:+.1f} ms. "
        text += "That fits" if abs(off) <= 0.5 else f"Front left is {abs(off):.1f} ms too {'late' if off > 0 else 'early'}: set the center {abs(off) * FEET_PER_MS:.1f} ft {'nearer' if off > 0 else 'farther'} in the receiver"
    return {**_row("center", "Front left after the center", late, text), "value": f"{late:+.1f} ms"}


async def clip(folder: Path, sound: str) -> Path:
    from app.system import center_clip

    return await asyncio.to_thread(center_clip.make, folder, sound)
