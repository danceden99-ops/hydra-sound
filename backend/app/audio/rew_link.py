"""The live link to REW (page Calibrate -> REW Sweeps). Off unless the user switches it on.

While on, Hydra looks at REW every few seconds: new sweeps appear in Hydra by themselves, and REW's
Measure settings are checked before the user presses Start. It only reads. It never changes, starts or
deletes anything in REW, and a sweep is never used for tuning until the user presses a button there.

REW does not know which speaker is being measured or where the microphone stands. The user says so,
before the sweep ("next") or afterwards in the list. Words in the sweep's name are only a suggestion.
New and labelled sweeps are copied to this box (folder rew_sweeps), so the wizards can use them later, also
when REW is closed. Whether the DBA and Room EQ / FIR were on is filled in from Hydra's own settings; the user can correct it.
"""

from __future__ import annotations

import asyncio
import calendar
import gzip
import hashlib
import json
import logging
import re
import time
import zlib
from pathlib import Path
from typing import Any

import httpx
from app.audio import multichannel, room_plan, sweep_compare
from app.audio.dba_optimizer import LOW_SNR_DB, _no_timing, decode_impulse
from app.audio.rew_client import REWClient, normalize_rew_base_url
from app.config import HydraConfig, OutputBusConfig
from app.features import feature_available
from app.system.safe_file import read_dict, set_aside, write_safely

logger = logging.getLogger(__name__)

FILE = "rew_link.json"
FAST_S, SLOW_S, LOST_S = 3.0, 10.0, 15.0  # page open, page closed, REW not answering
WATCHED_S = 12.0  # a page asked for the view this recently
KEEP = 300  # sweeps remembered
FOLDER = "rew_sweeps"
MAX_STORED = 100
MAX_BYTES = 40_000_000  # one sweep, unpacked: far more than a 20 kHz sweep needs
REUSE_HZ = 300  # a bass sweep this far up serves every kind of tuning
ROOM_EQ_HZ = 3000  # well above what Room EQ corrects, and kind to ribbon tweeters
TRIES = 3  # to copy a sweep from REW
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
OWN_TITLE = "Hydra "  # what Subwoofer Tuning sends to REW

CLOCK_JUMP_PPM = 3.0  # REW's clock correction moves by about 1 ppm in an afternoon
REAR_OFF_MS = 0.3  # the rear sub during a sweep; a repeat of a front speaker is within 0.01 ms
SAME_SPOT = 3.0  # inches; clicks this close mean the same place of the microphone

POSITIONS = {"seat": "Main seat (MLP)", "left": "A little left of the main seat", "right": "A little right of the main seat", "other": "Somewhere else"}

_FIXED = {
    "left_subs": "Left speaker + subs",
    "right_subs": "Right speaker + subs",
    "left_main": "Left speaker without subs",
    "right_main": "Right speaker without subs",
    "rear": "Rear DBA sub alone",
}


def _front_subs(cfg: HydraConfig) -> list[OutputBusConfig]:
    if not cfg.multichannel.enabled:
        return []
    return [b for b in cfg.outputs if b.crossover_role == "subwoofer"]


def _has_rear(cfg: HydraConfig) -> bool:
    return cfg.system.node_role == "master" and cfg.dba.enabled


def _rear_on(cfg: HydraConfig) -> bool:
    return _has_rear(cfg) and cfg.dba.rear_output_enabled and not cfg.dba.rear_muted


def _eq_on(cfg: HydraConfig) -> bool:
    buses = cfg.outputs if cfg.multichannel.enabled else cfg.outputs[:1]
    return any(multichannel.bus_preset(cfg, b) for b in buses)


def speakers(cfg: HydraConfig) -> dict[str, str]:
    """What can be measured in this system: id -> name."""
    out = {k: v for k, v in _FIXED.items() if k != "rear" or _has_rear(cfg)}
    for b in _front_subs(cfg):
        for side in ("left", "right"):
            out[f"sub:{b.id}:{side}"] = f"{b.name} {side} alone"
    return out


# ------------------------------------------------------------------ a suggestion from the name


def suggest(title: str, cfg: HydraConfig) -> dict[str, Any]:
    """What the sweep's name points to. Only clear cases; "" or None otherwise."""
    text = re.sub(r"\b(left|right|l|r)[ _-]*ref(erence)?\b( cal\b)?", " ", title.lower().replace("_", " "))
    words = set(re.findall(r"[a-z0-9]+", text))
    left, right = bool(words & {"left", "l"}), bool(words & {"right", "r"})
    side = "left" if left and not right else "right" if right and not left else ""
    position = "seat" if words & {"mlp", "sweetspot"} or re.search(r"\b(main|sweet) (seat|spot|listening)", text) else ""
    speaker = ""
    for b in _front_subs(cfg):
        name = set(re.findall(r"[a-z0-9]+", b.name.lower())) - {"sub", "subs", "left", "right"}
        if side and name and name <= words:
            speaker = f"sub:{b.id}:{side}"
    rear = _has_rear(cfg) and bool(words & {"rear", "dba"})
    if not speaker:
        if rear and not side and words & {"only", "alone", "raw", "solo"}:
            speaker = "rear"
        elif side and re.search(r"\b(no|without|w/o) (the )?subs?\b", text):
            speaker = f"{side}_main"
        elif side and (re.search(r"(\+|with|and|plus) *(the )?(front )?subs?\b", text) or _switch(text, "dba") is not None):
            speaker = f"{side}_subs"
    fir = _switch(text, r"(?:fir|room ?eq|eq)")
    return {"speaker": speaker, "position": position, "dba": _switch(text, "dba") if _has_rear(cfg) else None, "fir": fir}


def _switch(text: str, name: str) -> bool | None:
    """"dba on" or "dba off" in a sweep's name."""
    m = re.search(rf"\b{name}\W*(?:is |was )?(on|off|muted|bypassed)\b", text)
    return None if m is None else m.group(1) == "on"


# ------------------------------------------------------------------ is REW set up right?


def _note(level: str, text: str) -> dict[str, str]:
    return {"level": level, "text": text}


def _range_notes(speaker: str, start: float | None, end: float | None, past: bool, dba: bool | None = None) -> list[dict]:
    if not speaker or start is None or end is None:
        return []
    verb = "covers" if past else "is set to"
    rng = f"The sweep {verb} {start:.0f} to {end:.0f} Hz."
    if start > 20.5:
        return [_note("warn", f"{rng} Start at 20 Hz or lower for bass; 15 Hz is best.")]
    need = 120 if speaker == "rear" or speaker.startswith("sub:") else 250
    if end < need * 0.98:
        return [_note("warn", f"{rng} It needs to go up to at least {need} Hz.")]
    if end < REUSE_HZ * 0.98:
        return [_note("info", f"{rng} That is enough here. Up to {REUSE_HZ} Hz takes no more time, and the sweep can then be used for MIMO-EQ as well.")]
    if speaker.endswith("_subs") and dba and end < ROOM_EQ_HZ * 0.98:
        return [_note("info", f"{rng} That is enough for bass. For a Room EQ or FIR filter, sweep up to {ROOM_EQ_HZ} Hz.")]
    return []


def check_setup(settings: dict[str, Any], speaker: str, dba: bool | None = None) -> list[dict]:
    """What to change in REW before Start. ``settings``: REW's own answers; a missing one is skipped."""
    out: list[dict] = []
    ref = settings.get("timing")
    if isinstance(ref, str) and _no_timing(ref):
        out.append(_note("bad", "REW has no timing reference. Hydra cannot work out delays from such a sweep. In REW, Measure, Timing: choose \u201cUse acoustic timing reference\u201d."))
    offset = settings.get("offset")
    if isinstance(offset, (int, float)) and abs(offset) > 1e-9:
        out.append(_note("warn", f"REW adds a timing offset of {offset * 1000:g} ms. Set it to 0, or use the same one for every sweep."))
    sweep = settings.get("sweep")
    if isinstance(sweep, dict):
        start, end = sweep.get("startFrequency"), sweep.get("endFrequency")
        if isinstance(start, (int, float)) and isinstance(end, (int, float)):
            out += _range_notes(speaker, float(start), float(end), past=False, dba=dba)
        if sweep.get("length") in ("64k", "128k"):
            out.append(_note("info", f"The sweep length is {sweep['length']}. 256k or longer is cleaner in the bass."))
    level = settings.get("level")
    if isinstance(level, dict) and level.get("unit") == "dBFS" and isinstance(level.get("value"), (int, float)) and level["value"] > -6:
        out.append(_note("warn", f"The sweep level is high ({level['value']:g} dBFS). -12 dBFS is a safer start."))
    guard = settings.get("protection")
    if isinstance(guard, dict):
        limit = guard.get("dBSPLLimit")
        if guard.get("splLimitAbort") is False:
            out.append(_note("warn", "REW\u2019s loudness stop is off. In REW, Measure, Protection: switch on the SPL limit, for example at 95 dB."))
        elif isinstance(limit, (int, float)) and limit > 100:
            out.append(_note("warn", f"REW\u2019s loudness stop is at {limit:g} dB. 95 dB protects the speakers better."))
        if guard.get("clippingAbort") is False:
            out.append(_note("warn", "REW does not stop when the microphone input overloads. Switch that on under Protection."))
    if isinstance(settings.get("mode"), str) and settings["mode"] != "Single":
        out.append(_note("info", f"REW\u2019s measurement mode is {settings['mode']}, so one Start can make several sweeps. Hydra then asks you to name them afterwards."))
    return out


def check_hydra(cfg: HydraConfig, speaker: str, dba: bool | None = None, fir: bool | None = None) -> list[dict]:
    """Whether Hydra itself is set for this sweep. Counts only when the sweep plays through Hydra.
    ``dba`` and ``fir``: what the user wants for it; None: as it is now."""
    out: list[dict] = []
    rear = _rear_on(cfg)
    if _has_rear(cfg):
        wanted_rear = True if speaker == "rear" else False if speaker and not speaker.endswith("_subs") else dba
        if wanted_rear is True and not rear:
            out.append(_note("warn", "The rear sub is muted in Hydra, but this sweep needs it."))
        if wanted_rear is False and rear:
            out.append(_note("warn", "The rear sub is still on in Hydra. Mute it for this sweep (Mute rear)."))
    if fir is not None and fir != _eq_on(cfg):
        out.append(_note("warn", f"Room EQ / FIR is {'on' if _eq_on(cfg) else 'off'} in Hydra, but you ticked it {'on' if fir else 'off'} for this sweep."))
    if not speaker:
        return out
    if cfg.multichannel.enabled:
        # A tweeter plays REW's timing chirp, so it is never in this list.
        def silent(b: OutputBusConfig) -> bool:
            if b.muted or b.crossover_role == "tweeter":
                return True
            sub = b.crossover_role == "subwoofer"
            if speaker == "rear":
                return False
            if speaker.startswith("sub:"):
                return b.id == speaker.split(":")[1]
            return not sub if speaker.endswith("_main") else True

        loud = [b.name for b in cfg.outputs if not silent(b)]
        if loud:
            out.append(_note("warn", f"Not muted in Hydra: {', '.join(loud)}. Mute them, or switch their amplifiers off."))
        wanted = next((b for b in cfg.outputs if speaker.startswith("sub:") and b.id == speaker.split(":")[1]), None)
        if wanted is not None and wanted.muted:
            out.append(_note("warn", f"{wanted.name} is muted in Hydra, but this sweep needs it."))
    if fir is None and _eq_on(cfg):
        out.append(_note("info", "Room EQ / FIR is on in Hydra, so the sweep includes it. Switch it off for DBA, alignment and new Room EQ sweeps."))
    return out


def when(row: dict) -> float:
    """Seconds, from REW's date ("2026-Dec-27 13:48:22"); 0 when it cannot be read."""
    m = re.match(r"(\d{4})-([A-Za-z]{3})[a-z]*-(\d{1,2}) (\d{1,2}):(\d\d):(\d\d)", str(row.get("date") or ""))
    if not m or m.group(2).title() not in MONTHS:
        return 0.0
    return calendar.timegm((int(m.group(1)), MONTHS.index(m.group(2).title()) + 1, int(m.group(3)), int(m.group(4)), int(m.group(5)), int(m.group(6)), 0, 0, 0))


def _against_earlier(row: dict, before: list[dict]) -> list[dict]:
    """A microphone file or a clock that is not the one of the sweeps before it (the newest last)."""
    out = []
    cal = next((b["cal_file"] for b in reversed(before) if b.get("cal_file")), "")
    if row.get("cal_file") and cal and row["cal_file"].lower() != cal.lower():
        out.append(_note("warn", f"Made with the microphone file {row['cal_file']}. The sweep before it used {cal}."))
    ppm = sorted(b["ppm"] for b in before[-3:] if isinstance(b.get("ppm"), (int, float)))
    if isinstance(row.get("ppm"), (int, float)) and len(ppm) >= 2 and abs(row["ppm"] - ppm[len(ppm) // 2]) > CLOCK_JUMP_PPM:
        out.append(_note("warn", f"REW corrected the clock by {row['ppm']:g} ppm, against {ppm[len(ppm) // 2]:g} ppm in the sweeps before. If you did not change how the sweep is played, a USB or sound fault is likely: take it again."))
    return out


def _rear_notes(row: dict) -> list[dict]:
    """How well the rear box kept time, for a sweep in which the rear sub played."""
    t = row.get("rear_timing")
    if not isinstance(t, dict) or not (row.get("speaker") == "rear" or row.get("dba")):
        return []
    start = f" Its sound had started only {t['started_s']:.0f} s before that." if isinstance(t.get("started_s"), (int, float)) and t["worst_ms"] > REAR_OFF_MS else ""
    if t["breaks"]:
        return [_note("warn", f"The rear sub had {t['breaks']} short break(s) during this sweep. Take it again.")]
    if t["worst_ms"] > REAR_OFF_MS:
        return [_note("warn", f"The rear sub was up to {t['worst_ms']:.1f} ms off during this sweep, {t['last_ms']:.1f} ms at the end.{start} A sweep begins with the bass, so take it again, or check it with a repeat.")]
    return [_note("info", f"The rear sub kept time during this sweep: at most {t['worst_ms']:.2f} ms off.")]


def repeat_note(r: dict) -> dict[str, str]:
    """The repeat check in words."""
    who = f"\u201c{r['title']}\u201d"
    if not r["same"]:
        return _note("warn", f"Nothing like {who}, which has the same speaker and microphone place. One of the two failed, or something else was playing. Take it once more: two that agree are the good ones.")
    if r["inverted"]:
        return _note("warn", f"Inverted against {who}: same speaker, same place. Was a wire or a polarity changed?")
    size = f"{abs(r['ms']):.2f} ms and {abs(r['db']):.1f} dB apart, the curve by {r['shape_db']:.1f} dB"
    if r["good"]:
        return _note("good", f"Repeats {who}: {size}.")
    what = [w for bad, w in ((abs(r["ms"]) > sweep_compare.REPEAT_MS, f"{abs(r['ms']):.2f} ms {'later' if r['ms'] > 0 else 'earlier'}"), (abs(r["db"]) > sweep_compare.REPEAT_DB, f"{abs(r['db']):.1f} dB {'louder' if r['db'] > 0 else 'quieter'}"), (r["shape_db"] > sweep_compare.REPEAT_SHAPE_DB, f"another curve (by {r['shape_db']:.1f} dB)")) if bad]
    return _note("warn", f"Does not repeat {who} well: {', '.join(what)}. Something moved or changed in between.")


def check_sweep(row: dict, speaker: str, hint: dict[str, Any], names: dict[str, str], before: list[dict] | None = None) -> list[dict]:
    """What is wrong with a finished sweep, from what REW says about it. ``before``: the sweeps made earlier."""
    out: list[dict] = []
    label = row.get("timing")
    if label is None:
        out.append(_note("info", "Not a sweep: REW gives no timing for it (imported or calculated)."))
        return out
    if _no_timing(str(label)):
        out.append(_note("bad", "No timing reference: do not use it for delays."))
    snr = row.get("snr_db")
    if isinstance(snr, (int, float)) and snr < LOW_SNR_DB:
        out.append(_note("warn", f"Noisy: {snr:.0f} dB signal to noise. Good sweeps have more than 20."))
    if row.get("mic_cal") is False:
        out.append(_note("warn", "Made without a microphone calibration file."))
    if row.get("changed"):
        out.append(_note("info", "Inverted or shifted in REW after the sweep."))
    out += _against_earlier(row, before or [])
    out += _rear_notes(row)
    if isinstance(row.get("repeat"), dict):
        out.append(repeat_note(row["repeat"]))
    out += _range_notes(speaker, row.get("start_hz"), row.get("end_hz"), past=True, dba=row.get("dba"))
    if speaker and hint["speaker"] and hint["speaker"] != speaker:
        out.append(_note("warn", f"Its name in REW sounds like \u201c{names.get(hint['speaker'], hint['speaker'])}\u201d. Check the speaker."))
    for key, name in (("dba", "DBA"), ("fir", "FIR / Room EQ")):
        if hint[key] is not None and row.get(key) is not None and hint[key] != row[key]:
            out.append(_note("warn", f"Its name in REW says {name} {'on' if hint[key] else 'off'}, but the box says {'on' if row[key] else 'off'}."))
    return out


# ------------------------------------------------------------------ what REW says about a measurement


def alignment(notes: str) -> dict[str, Any] | None:
    """What REW wrote in the notes of an "Aligned sum" of its Alignment Tool. A delay of zero has no line."""
    if not re.match(r"\s*align\w*( tool)? sum\b", notes, re.IGNORECASE):
        return None
    a, b = (re.search(rf"^\s*{x} = (.+?)\s*$", notes, re.MULTILINE) for x in "AB")
    if not a or not b:
        return None
    delay = re.search(r"^\s*B was delayed by (-?[\d.,]+) ms", notes, re.MULTILINE)
    flips = [bool(re.search(rf"^\s*{x}\b.*\binverted", notes, re.MULTILINE | re.IGNORECASE)) for x in "AB"]
    return {"a": a.group(1)[:200], "b": b.group(1)[:200], "delay_ms": float(delay.group(1).replace(",", "")) if delay else 0.0, "inverted": flips[0] != flips[1]}


def outputs_now(cfg: HydraConfig) -> dict[str, list]:
    """Delay (ms), polarity and left and right delay of each output."""
    if not cfg.multichannel.enabled:
        return {}
    return {b.id: [b.delay_ms, b.polarity_inverted, b.speaker_eq.left_delay_ms, b.speaker_eq.right_delay_ms] for b in cfg.outputs}


def sweep_seconds(settings: dict[str, Any]) -> float:
    """How long REW's sweep lasts, at most ("512k", "1M" samples)."""
    sweep = settings.get("sweep") if isinstance(settings.get("sweep"), dict) else {}
    m = re.match(r"(\d+)([kKmM])", str(sweep.get("length") or ""))
    samples = int(m.group(1)) * (1024 if m.group(2) in "kK" else 1024 * 1024) if m else 1024 * 1024
    return min(samples / 44100, 120.0)


def rear_summary(rows: list, seconds: float) -> dict[str, Any] | None:
    """The rear box's timing during a sweep. ``rows``: [seconds ago, ms off or None where a stream began, breaks]."""
    rows = sorted((r for r in rows if isinstance(r, list) and len(r) == 3 and r[0] <= seconds), key=lambda r: -r[0])
    starts = [r[0] for r in rows if r[1] is None]
    off = [(r[0], abs(float(r[1])), int(r[2])) for r in rows if r[1] is not None and (not starts or r[0] <= starts[-1])]
    if len(off) < 5:
        return None  # the rear sub got no sound
    return {"worst_ms": round(max(o[1] for o in off), 2), "last_ms": round(max(o[1] for o in off[-5:]), 2), "breaks": sum(o[2] for o in off), "started_s": round(starts[-1] - off[0][0], 1) if starts else None, "seconds": len(off)}


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def digest(row: dict) -> dict:
    """The few facts Hydra keeps about a measurement."""
    cal = row.get("micCalPath")
    return {
        "title": str(row.get("title") or "")[:200],
        "date": str(row.get("date") or "")[:40],
        "file": str(row.get("containingFileName") or "")[:200],
        "start_hz": _number(row.get("startFreq")),
        "end_hz": _number(row.get("endFreq")),
        "snr_db": _number(row.get("signalToNoisedB")),
        "timing": str(row["timingReference"] or "")[:60] if "timingReference" in row else "" if _number(row.get("signalToNoisedB")) is not None else None,
        "ppm": _number(row.get("clockAdjustmentPPM")),
        "cal_file": re.split(r"[\\/]", str(cal).strip())[-1][:80] if cal and not str(cal).lower().startswith("no ") else "",
        "align": alignment(str(row.get("notes") or "")),
        "mic_cal": None if cal is None else bool(str(cal).strip()) and not str(cal).lower().startswith("no "),
        "edit": json.dumps([bool(row.get("inverted")), _number(row.get("cumulativeIRShiftSeconds")) or 0.0, _number(row.get("alignSPLOffsetdB")) or 0.0, _number(row.get("timingOffset")) or 0.0]),
        "changed": bool(row.get("inverted") or _number(row.get("cumulativeIRShiftSeconds")) or _number(row.get("alignSPLOffsetdB"))),
    }


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def snapshot(cfg: HydraConfig) -> str:
    """Hydra's settings when a sweep arrived, in one line."""
    parts = []
    if cfg.profiles.enabled:
        p = cfg.profiles.get(cfg.profiles.active_id)
        parts.append(p.name if p else cfg.profiles.active_id)
    parts.append(f"Room EQ / FIR {'on' if _eq_on(cfg) else 'off'}")
    if _has_rear(cfg):
        d = cfg.dba
        if _rear_on(cfg):
            parts.append(f"rear sub on ({d.rear_delay_ms:g} ms, {d.absorption_trim_db:+g} dB{', inverted' if d.polarity_inverted else ''})")
        else:
            parts.append("rear sub muted")
    if cfg.multichannel.enabled and (muted := [b.name for b in cfg.outputs if b.muted]):
        parts.append(f"muted: {', '.join(muted)}")
    return ", ".join(parts)


def _position_id(room: room_plan.Room | None, position: str, mic: dict | None) -> str:
    """The entry in the list of positions: a seat on the floor plan has its own."""
    seat = room.seat(mic["spot"]) if room and mic and mic["spot"] and position == "other" else None
    return f"{room_plan.SPOT}{seat.id}" if seat else position


def _mic_of(room: room_plan.Room | None, position: str, mic: dict | None) -> dict | None:
    """Where to draw the microphone. "Main seat" needs no click."""
    if room is None:
        return None
    if mic:
        return mic
    seat = room.main_seat if position == "seat" else None
    return {"x": seat.x, "y": seat.y, "spot": seat.id} if seat else None


def positions(room: room_plan.Room | None) -> list[dict[str, str]]:
    seats = [{"id": f"{room_plan.SPOT}{s.id}", "name": s.name} for s in room.spots if s.kind == "seat" and not s.main] if room else []
    out = [{"id": k, "name": v} for k, v in POSITIONS.items()]
    return [*out[:-1], *seats, out[-1]]


# ------------------------------------------------------------------ the link


class RewLink:
    def __init__(self, folder: Path, get_config) -> None:
        self.path = folder / FILE
        self.home = folder
        self._config = get_config
        self.folder = folder / FOLDER
        self._tries: dict[str, int] = {}
        self._arrived: list[str] = []  # new sweeps since the last look
        self._pairs: dict[str, str] = {}  # compared, or found impossible to compare: sweep -> earlier one
        self.guide = None  # app.audio.rew_guide.Guide
        self._wake = asyncio.Event()
        self._viewed = float("-inf")
        self._seen: set[str] | None = None  # uuids REW had before; None until the first good answer
        self._open: list[str] = []  # uuids REW has now, in its order
        self._rows: dict[str, dict] = {}  # facts about those
        self._settings: dict[str, Any] = {}
        self._error = ""
        self._ok = False
        self._told = ""  # last connection state in the log
        self.revision = 0
        saved = read_dict(self.path)
        if saved is None:
            if self.path.exists():
                set_aside(self.path)
            saved = {}
        self.enabled = saved.get("enabled") is True
        self.url = saved["url"] if isinstance(saved.get("url"), str) else ""
        nxt = saved.get("next") if isinstance(saved.get("next"), dict) else {}
        self.next = {"speaker": str(nxt.get("speaker") or ""), "position": nxt.get("position") if nxt.get("position") in POSITIONS else "seat", "place": str(nxt.get("place") or "")[:60], "dba": _flag(nxt.get("dba")), "fir": _flag(nxt.get("fir")), "mic": room_plan.clean_point(nxt.get("mic")), "speaker_at": room_plan.clean_point(nxt.get("speaker_at"))}
        sweeps = saved.get("sweeps") if isinstance(saved.get("sweeps"), dict) else {}
        self.sweeps: dict[str, dict] = {str(k): v for k, v in sweeps.items() if isinstance(v, dict)}
        removed = saved.get("removed")
        self.removed: list[str] = [str(x) for x in removed] if isinstance(removed, list) else []

    # -------------------------------------------------------------- saving

    def _save(self) -> None:
        for uuid in list(self.sweeps)[:-KEEP]:
            self._file(uuid).unlink(missing_ok=True)
            del self.sweeps[uuid]
        self.removed = self.removed[-KEEP:]
        self.revision += 1
        write_safely(self.path, json.dumps({"version": 1, "enabled": self.enabled, "url": self.url, "next": self.next, "sweeps": self.sweeps, "removed": self.removed}, indent=1))

    # -------------------------------------------------------------- what the user does

    def configure(self, enabled: bool | None = None, url: str | None = None) -> None:
        if url is not None:
            url = url.strip()
            base = normalize_rew_base_url(url) if url else ""  # ValueError for a bad port
            if base != (normalize_rew_base_url(self.url) if self.url else ""):
                self._forget_connection()
            self.url = url
        if enabled is not None:
            if enabled and not self.url:
                raise ValueError("Enter the address of the PC that runs REW first.")
            if enabled != self.enabled:
                self._forget_connection()
                logger.info("REW link: switched %s", "on" if enabled else "off")
            self.enabled = enabled
        self._save()
        self._wake.set()

    def _forget_connection(self) -> None:
        self._seen, self._open, self._rows, self._settings = None, [], {}, {}
        self._ok, self._error, self._told = False, "", ""

    def _checked(self, speaker: str, position: str, place: str, mic: dict | None) -> dict:
        """The part of a label that says what was measured, and where."""
        if speaker and speaker not in speakers(self._config()):
            raise ValueError("This system has no such speaker.")
        room = room_plan.load(self.home)
        position, place, mic = room_plan.locate(room, position, place, mic)
        if position and position not in POSITIONS:
            raise ValueError("Unknown microphone position.")
        return {"speaker": speaker, "position": position, "place": place.strip()[:60] if position == "other" else "", "mic": mic, "speaker_at": room_plan.speaker_at(room, speaker, speakers(self._config()))}

    def set_next(self, speaker: str, position: str, place: str = "", dba: bool | None = None, fir: bool | None = None, mic: dict | None = None) -> None:
        self.next = {**self._checked(speaker, position or "seat", place, mic), "dba": dba, "fir": fir}
        self._save()

    def label(self, uuid: str, speaker: str, position: str, place: str = "", dba: bool | None = None, fir: bool | None = None, mic: dict | None = None) -> None:
        label = self._checked(speaker, position, place, mic)
        if uuid not in self._rows and uuid not in self.sweeps:
            raise KeyError(uuid)
        entry = self.sweeps.get(uuid, {})
        entry.update(self._rows.get(uuid, {}), **label, dba=dba, fir=fir)
        entry["new"] = False
        self.sweeps[uuid] = entry
        self._tries.pop(uuid, None)
        self._write_label(uuid)
        self._save()
        self._wake.set()  # copy it to this box

    def remove(self, uuid: str) -> None:
        """Off Hydra's list, with Hydra's copy. The measurement stays in REW."""
        if uuid not in self._rows and uuid not in self.sweeps:
            raise KeyError(uuid)
        self.sweeps.pop(uuid, None)
        if uuid not in self.removed:
            self.removed.append(uuid)
        self._file(uuid).unlink(missing_ok=True)
        self._save()

    def restore_removed(self) -> None:
        self.removed = []
        self._save()

    # -------------------------------------------------------------- Hydra's own copies

    def _file(self, uuid: str) -> Path:
        return self.folder / f"{hashlib.sha256(uuid.encode()).hexdigest()[:32]}.json.gz"

    def stored(self, uuid: str) -> dict | None:
        """Hydra's copy of a sweep: ``{"ir": REW's impulse response object, "fr": {freqs, spl, phase}}``."""
        if not self.sweeps.get(uuid, {}).get("stored"):
            return None
        try:
            data = json.loads(gzip.decompress(self._file(uuid).read_bytes()))
            return data if data["uuid"] == uuid and data["ir"]["data"] and data["fr"]["freqs"] else None
        except (OSError, EOFError, ValueError, KeyError, TypeError, zlib.error) as exc:
            logger.warning("REW link: the copy of %r cannot be read (%s)", self.sweeps[uuid].get("title"), exc)
            return None

    def _write_label(self, uuid: str) -> None:
        """What the user said about the sweep, inside Hydra's copy of it, so the file explains itself."""
        data, entry = self.stored(uuid), self.sweeps.get(uuid, {})
        if data is None:
            return
        names = speakers(self._config())
        room = room_plan.load(self.home)
        data["label"] = {k: entry.get(k) for k in ("title", "date", "speaker", "position", "place", "mic", "speaker_at", "dba", "fir")}
        data["label"].update(speaker_name=names.get(entry.get("speaker") or "", ""), unit=room.unit if room else None)
        try:
            write_safely(self._file(uuid), gzip.compress(json.dumps(data).encode(), 6))
        except OSError as exc:
            logger.warning("REW link: the label of %r was not added to its file (%s)", entry.get("title"), exc)

    async def _copy_one(self, client: REWClient) -> None:
        """Copy one sweep that is on the list and open in REW."""
        uuid = next((u for u, e in self.sweeps.items() if u in self._rows and not e.get("stored") and e.get("timing") is not None and self._tries.get(u, 0) < TRIES), None)
        if uuid is None:
            return
        entry = self.sweeps[uuid]
        self._tries[uuid] = self._tries.get(uuid, 0) + 1
        problem = ""
        try:
            if sum(bool(e.get("stored")) for e in self.sweeps.values()) >= MAX_STORED:
                self._tries[uuid] = TRIES
                raise ValueError(f"Hydra already keeps {MAX_STORED} sweeps. Remove some first.")
            ir = await client.get_impulse_response(uuid)
            fr = await client.get_frequency_response(uuid, 1.0, 24000.0)
            if self.sweeps.get(uuid) is not entry or not self.enabled:
                return  # removed or switched off meanwhile
            await asyncio.to_thread(self._write_copy, uuid, ir, fr)
            if self.sweeps.get(uuid) is not entry:
                self._file(uuid).unlink(missing_ok=True)
                return
            entry["stored"] = True
            self._write_label(uuid)
            logger.info("REW link: copied %r to this box", entry["title"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            problem = str(exc) or type(exc).__name__
        except OSError as exc:
            problem = f"This box could not save it: {exc.strerror or exc}"
        entry["store_problem"] = problem
        if problem:
            logger.warning("REW link: %r was not copied: %s", entry["title"], problem)
        self._save()
        if not problem:
            self._wake.set()  # the next one

    def _write_copy(self, uuid: str, ir: dict, fr: dict) -> None:
        decode_impulse(ir)  # ValueError when it is not one
        raw = json.dumps({"version": 1, "uuid": uuid, "ir": ir, "fr": fr}).encode()
        if len(raw) > MAX_BYTES:
            raise ValueError("The sweep is too large to keep.")
        self.folder.mkdir(exist_ok=True)
        write_safely(self._file(uuid), gzip.compress(raw, 6))

    # -------------------------------------------------------------- looking at REW

    def watched(self) -> bool:
        return time.monotonic() - self._viewed < WATCHED_S

    async def run(self) -> None:
        while True:
            pause: float | None = None
            if self.guide is not None:
                await self._mind_guide()
            if self.enabled:
                await self.poll()
                pause = (FAST_S if self.watched() else SLOW_S) if self._ok else (FAST_S if self.watched() else LOST_S)
            try:
                await asyncio.wait_for(self._wake.wait(), pause)
            except TimeoutError:
                pass
            self._wake.clear()

    async def _mind_guide(self) -> None:
        try:
            if not self.enabled:
                await self.guide.stop("Follow REW was switched off.")
            await self.guide.tick()
        except Exception:
            logger.exception("REW guide: the outputs could not be given back")

    async def poll(self) -> None:
        url = self.url
        client = REWClient(url)
        try:
            rows = await client.list_measurements()
            settings = await client.measure_settings() if self.watched() or not self._settings else self._settings
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError) as exc:
            if self.enabled and url == self.url:
                self._lost(exc)
            return
        except Exception:
            logger.exception("REW link: unexpected answer")
            if self.enabled and url == self.url:
                self._lost(ValueError("unexpected answer"))
            return
        if self.enabled and url == self.url:  # not switched off or moved meanwhile
            self._take(rows, settings)
            arrived, self._arrived = self._arrived, []
            if arrived:
                await self._ask_rear(arrived)
                if self.guide is not None:
                    await self.guide.arrived(arrived)
            await self._copy_one(client)
            await self._compare_one()

    async def _ask_rear(self, uuids: list[str]) -> None:
        """How well did the rear box keep time while these sweeps were made? An older one does not say."""
        cfg = self._config()
        if not _has_rear(cfg) or not cfg.dba.paired_slave_ip or len(uuids) != 1:
            return
        from app.network.dba_discovery import push_slave_command

        window = sweep_seconds(self._settings) + 15.0  # REW's own time to work it out, and ours to notice
        try:
            res = await push_slave_command(cfg.dba.paired_slave_ip, 8000, "GET", f"/api/dba/rear-timing?seconds={window:.0f}")
        except Exception as exc:
            logger.info("REW link: the rear box did not say how it kept time (%s)", exc)
            return
        entry = self.sweeps.get(uuids[0])
        found = rear_summary(res.get("seconds") or [], window) if isinstance(res, dict) and res.get("ok") else None
        if entry is not None and found:
            entry["rear_timing"] = found
            logger.info("REW link: rear sub during %r: at most %.2f ms off, %.2f ms at the end, %d break(s)", entry["title"], found["worst_ms"], found["last_ms"], found["breaks"])
            self._save()

    # -------------------------------------------------------------- the same sweep twice

    def _earlier_twin(self, uuid: str) -> str:
        """The newest earlier sweep of the same speaker at the same place with the same settings, or ""."""
        e = self.sweeps[uuid]
        if not e.get("stored") or not e.get("speaker") or not e.get("position") or not when(e):
            return ""

        def same(o: dict) -> bool:
            if not o.get("stored") or not 0 < when(o) < when(e) or any(o.get(k) != e.get(k) for k in ("speaker", "position", "place", "dba", "fir")):
                return False
            a, b = o.get("mic"), e.get("mic")
            if a and b and max(abs(a["x"] - b["x"]), abs(a["y"] - b["y"])) > SAME_SPOT:
                return False
            return all(not o.get(k) or not e.get(k) or o[k] == e[k] for k in ("hydra", "outs"))

        found = [u for u, o in self.sweeps.items() if u != uuid and same(o)]
        return max(found, key=lambda u: when(self.sweeps[u]), default="")

    async def _compare_one(self) -> None:
        for uuid, e in self.sweeps.items():
            twin = self._earlier_twin(uuid)
            if not twin:
                self._pairs.pop(uuid, None)
                if e.pop("repeat", None):
                    self._save()
                    return
                continue
            key = f"{twin} {e.get('edit')} {self.sweeps[twin].get('edit')}"
            if self._pairs.get(uuid) == key or (e.get("repeat") or {}).get("key") == key:
                continue
            self._pairs[uuid] = key
            try:
                found = await self.compare(twin, uuid)
            except (ValueError, KeyError) as exc:
                logger.info("REW link: %r was not compared: %s", e.get("title"), exc)
                continue
            if self.sweeps.get(uuid) is e:
                e["repeat"] = {**found, "key": key}
                logger.info("REW link: %r: %s", e.get("title"), repeat_note(found)["text"])
                self._save()
            return  # one per look: it takes a moment on a small box

    async def compare(self, earlier: str, later: str) -> dict[str, Any]:
        """Two of Hydra's copies against each other."""
        a, b = self.sweeps[earlier], self.sweeps[later]
        lo = max(20.0, 1.2 * max(a.get("start_hz") or 0.0, b.get("start_hz") or 0.0))
        hi = min(0.85 * min(a.get("end_hz") or 1e6, b.get("end_hz") or 1e6), 500.0 if lo < 70 else 2500.0)

        def work() -> dict[str, Any]:
            both = [self.stored(u) for u in (earlier, later)]
            if None in both:
                raise ValueError("Hydra has no copy of one of the sweeps.")
            return sweep_compare.repeat(*(decode_impulse(x["ir"]) for x in both), lo, hi)

        return {**await asyncio.to_thread(work), "title": a.get("title") or "", "with": earlier}

    def _lost(self, exc: Exception) -> None:
        self._error = "REW answered, but not as expected." if isinstance(exc, (httpx.HTTPStatusError, ValueError, KeyError)) and not isinstance(exc, httpx.InvalidURL) else "REW does not answer. Is it open with its API started, and does the PC\u2019s firewall let this box in?"
        self._ok = False
        self._open, self._rows = [], {}
        if self._told != "lost":
            self._told = "lost"
            self.revision += 1
            logger.info("REW link: no connection to %s (%s)", self.url, exc or type(exc).__name__)

    def _take(self, rows: list[dict], settings: dict) -> None:
        now = {str(r["uuid"]): digest(r) for r in rows if r.get("uuid")}
        if not self._ok:
            self.revision += 1
        self._ok, self._error = True, ""
        if self._told != "ok":
            self._told = "ok"
            logger.info("REW link: connected to %s, %d measurement(s) open", self.url, len(now))
        if self._settings != settings:
            self.revision += 1
        self._settings = settings
        fresh = [] if self._seen is None else [u for u in now if u not in self._seen]
        if now != self._rows or list(now) != self._open:
            self.revision += 1
        self._seen = (self._seen or set()) | set(now)
        self._open, self._rows = list(now), now
        changed = False
        for uuid, entry in self.sweeps.items():  # renamed or saved in REW since
            if uuid in now and any(entry.get(k) != v for k, v in now[uuid].items()):
                if entry.get("edit") != now[uuid]["edit"]:  # shifted or inverted there: copy it again
                    entry["stored"] = False
                    self._tries.pop(uuid, None)
                entry.update(now[uuid])
                changed = True
        # Loaded files, imports, Hydra's own and calculated curves are not sweeps the user just made.
        made = [u for u in fresh if now[u]["timing"] is not None and not now[u]["file"] and not now[u]["title"].startswith(OWN_TITLE) and not now[u]["align"] and u not in self.sweeps]
        self._arrived = made
        cfg = self._config()
        dba, fir = self.next["dba"], self.next["fir"]
        if dba is None and _has_rear(cfg):
            dba = _rear_on(cfg)
        fir = _eq_on(cfg) if fir is None else fir
        for uuid in made:
            known = len(made) == 1 and self.next["speaker"] in speakers(cfg)
            self.sweeps[uuid] = {
                **now[uuid],
                "speaker": self.next["speaker"] if known else "",
                "position": self.next["position"] if len(made) == 1 else "",
                "place": self.next["place"] if len(made) == 1 else "",
                "mic": self.next["mic"] if len(made) == 1 else None,
                "speaker_at": self.next["speaker_at"] if known else None,
                "dba": dba,
                "fir": fir,
                "new": True,
                "hydra": snapshot(cfg),
                "outs": outputs_now(cfg),
                "rear": {"delay_ms": cfg.dba.rear_delay_ms, "trim_db": cfg.dba.absorption_trim_db, "inverted": cfg.dba.polarity_inverted} if _has_rear(cfg) else None,
            }
            logger.info("REW link: new sweep %r, speaker %s, microphone %s", now[uuid]["title"], self.sweeps[uuid]["speaker"] or "not chosen", self.sweeps[uuid]["position"] or "not chosen")
        if made:
            # The next sweep is usually another speaker: no label is better than a wrong one.
            self.next = {**self.next, "speaker": "", "speaker_at": None, "dba": None, "fir": None}
        if made or changed:
            self._save()

    # -------------------------------------------------------------- the page

    def _next_view(self, room: room_plan.Room | None, names: dict[str, str]) -> dict:
        n = self.next
        mic = _mic_of(room, n["position"], n["mic"])
        speaker = n["speaker"] if n["speaker"] in names else ""
        return {**n, "speaker": speaker, "mic": mic, "position_id": _position_id(room, n["position"], mic), "distance": room_plan.distance(room, mic, room_plan.speaker_at(room, speaker, names))}

    def view(self) -> dict:
        self._viewed = time.monotonic()
        cfg = self._config()
        names = speakers(cfg)
        room = room_plan.load(self.home)
        rows = []
        made = sorted((e for e in ({**self.sweeps.get(u, {}), **self._rows.get(u, {})} for u in {*self.sweeps, *self._rows}) if e.get("timing") and when(e)), key=when)
        order = [*(u for u in self.sweeps if u not in self._rows), *self._open]  # REW's order, newest last
        for uuid in order:
            if uuid in self.removed:
                continue
            entry = {**self.sweeps.get(uuid, {}), **self._rows.get(uuid, {})}
            if uuid not in self._rows and not self.enabled and not entry.get("stored"):
                continue
            if entry.get("title", "").startswith(OWN_TITLE) and entry.get("timing") is None:
                continue
            speaker = entry.get("speaker") or ""
            hint = suggest(entry.get("title", ""), cfg)
            position = entry.get("position") or ""
            place = entry.get("place") or ""
            mic = _mic_of(room, position, entry.get("mic"))
            speaker_at = room_plan.speaker_at(room, speaker, names)
            rows.append({
                **{k: entry.get(k) for k in ("title", "date", "file", "start_hz", "end_hz", "snr_db", "timing", "mic_cal")},
                "uuid": uuid,
                "in_rew": uuid in self._rows,
                "stored": bool(entry.get("stored")),
                "store_problem": entry.get("store_problem") or "",
                "rear": entry.get("rear"),
                "new": bool(entry.get("new")),
                "speaker": speaker,
                "speaker_name": names.get(speaker, "A speaker this system no longer has" if speaker else ""),
                "position": position,
                "position_name": (place or POSITIONS["other"]) if position == "other" else POSITIONS.get(position, ""),
                "place": place,
                "position_id": _position_id(room, position, mic),
                "mic": mic,
                "distance": room_plan.distance(room, mic, speaker_at),
                "dba": entry.get("dba"),
                "fir": entry.get("fir"),
                "suggest": hint,
                "hydra": entry.get("hydra") or "",
                "notes": check_sweep(entry, speaker, hint, names, [m for m in made if when(m) < when(entry)][-3:]),
                "align": entry.get("align"),
            })
        rows.reverse()
        return {
            "enabled": self.enabled,
            "url": self.url,
            "base_url": normalize_rew_base_url(self.url) if self.url else "",
            "state": "off" if not self.enabled else "connected" if self._ok else "lost" if self._error else "connecting",
            "error": self._error if self.enabled else "",
            "revision": self.revision,
            "next": self._next_view(room, names),
            "room": room_plan.revision(self.home),
            "has_dba": _has_rear(cfg),
            "now": {"dba": _rear_on(cfg), "fir": _eq_on(cfg)},  # what the boxes for the next sweep start with
            "speakers": [{"id": k, "name": v} for k, v in names.items()],
            "positions": positions(room),
            "settings": self._settings if self._ok else {},
            "setup": check_setup(self._settings, self.next["speaker"], _rear_on(cfg) if self.next["dba"] is None else self.next["dba"]) if self._ok else [],
            "hydra_setup": check_hydra(cfg, self.next["speaker"], self.next["dba"], self.next["fir"]) if self.enabled else [],
            "sweeps": rows,
            "removed": len(self.removed),
            "guide": self.guide.view() if self.guide is not None and self.enabled else None,
        }


def get(state) -> RewLink:
    link = getattr(state, "rew_link", None)
    if link is None:
        from app.audio.rew_guide import Guide

        link = state.rew_link = RewLink(state.config_store.path.parent, state.config_store.get)
        link.guide = Guide(state, link)
    return link


class Sweeps:
    """Sweeps for the wizards, by uuid: Hydra's own copy when there is one, otherwise straight from REW."""

    def __init__(self, link: RewLink | None, url: str) -> None:
        self._link = link
        self._rew = REWClient(normalize_rew_base_url(url))

    async def _copy(self, uuid: str) -> dict | None:
        return await asyncio.to_thread(self._link.stored, uuid) if self._link else None

    async def list_measurements(self) -> list[dict[str, Any]]:
        """Names of all sweeps, the newest last: what REW has open, and before that Hydra's own copies of others.
        ``label``: what the user said about a sweep on the page REW Sweeps (speaker, position, mic, fir)."""
        link = self._link
        said = {u: {k: e.get(k) for k in ("speaker", "position", "mic", "fir")} for u, e in link.sweeps.items() if u not in link.removed and e.get("speaker")} if link else {}
        kept = [{"uuid": u, "title": e.get("title") or "", "label": said.get(u)} for u, e in (link.sweeps.items() if link else ()) if e.get("stored") and u not in link.removed]
        try:
            rows = await self._rew.list_measurements()
        except httpx.HTTPError:
            if not kept:
                raise
            return kept  # REW is closed; the copies are enough
        there = {str(r.get("uuid")) for r in rows}
        return [*(k for k in kept if k["uuid"] not in there), *({**r, "label": said.get(str(r.get("uuid")))} for r in rows)]

    async def get_impulse_response(self, uuid: str) -> dict[str, Any]:
        copy = await self._copy(uuid)
        return copy["ir"] if copy else await self._rew.get_impulse_response(uuid)

    async def get_frequency_response(self, uuid: str, f_start: float = 15.0, f_end: float = 20000.0) -> dict[str, list[float]]:
        copy = await self._copy(uuid)
        if copy is None:
            return await self._rew.get_frequency_response(uuid, f_start, f_end)
        fr = copy["fr"]
        keep = [i for i, f in enumerate(fr["freqs"]) if f_start <= f <= f_end]
        if not keep:
            raise ValueError(f"This sweep has no data between {f_start:g} and {f_end:g} Hz")
        return {k: [fr[k][i] for i in keep] for k in ("freqs", "spl", "phase")}

    async def ranges(self, uuids: list[str]) -> dict[str, tuple[float | None, float | None]]:
        """Start and end frequency of these sweeps, as far as they are known."""
        out = {u: (e.get("start_hz"), e.get("end_hz")) for u, e in (self._link.sweeps.items() if self._link else ()) if u in uuids}
        if len(out) < len(set(uuids)):
            out = {str(r.get("uuid")): (_number(r.get("startFreq")), _number(r.get("endFreq"))) for r in await self._rew.list_measurements() if str(r.get("uuid")) in uuids} | out
        return out

    async def noise_rows(self, uuids: list[str]) -> list[dict]:
        """What ``check_noise`` needs about these sweeps. REW is asked only for those Hydra does not keep."""
        own = [{"uuid": u, "signalToNoisedB": e.get("snr_db")} for u, e in (self._link.sweeps.items() if self._link else ()) if u in uuids and e.get("stored")]
        if len(own) == len(set(uuids)):
            return own
        return [*own, *await self._rew.list_measurements()]


def source(state, url: str) -> Sweeps:
    return Sweeps(get(state) if feature_available(state.config_store.get(), "rew_link") else None, url)
