"""The audio interfaces Hydra knows: their jacks, which channels they are, and how to set them up.

One entry per interface (``CATALOG``). Everything that depends on a particular box is data here, so
new hardware is a new entry, not new code. The setup page and the saved layouts build on this list.

An interface is a sound card plus an internal router and mixer meant for recording studios. Hydra
does all mixing itself, so ``set_up`` connects every jack straight to its own USB channel and
silences the internal mixer: sound that takes a short cut inside the box would miss the
crossover, the volume and its limit. Gain knobs are never touched.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path

from app.audio import focusrite as fr
from app.output import scarlett
from app.system.dac_status import PROC_ASOUND

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Jack:
    """A stereo pair of connectors."""

    id: str
    label: str
    channel: int  # its first USB channel, from 0
    ports: tuple[str, str]  # the names inside the interface
    kind: str = "analog"  # analog | spdif | adat
    hint: str = ""
    # S/PDIF over the optical connector instead of coax is a mode of the whole interface.
    optical: bool = False
    # A third input that carries the subwoofer (LFE) channel, on the USB channel after the pair.
    lfe: str = ""


@dataclass(frozen=True)
class Interface:
    id: str
    name: str
    usb_ids: tuple[str, ...]
    inputs: tuple[Jack, ...]
    outputs: tuple[Jack, ...]
    routable: bool = True


CATALOG: tuple[Interface, ...] = (
    Interface(
        "16i16-4g",
        "Scarlett 16i16 (4th Gen)",
        ("1235:821b",),
        inputs=(
            Jack("front_1_2", "Front inputs 1\u20132", 0, ("Analogue 1", "Analogue 2"), hint="1/4\u2033 jacks with gain knobs. Good for RCA equipment."),
            Jack("back_3_4", "Back inputs 3\u20134", 2, ("Analogue 3", "Analogue 4"), hint="1/4\u2033 jacks, no gain to set. Good for balanced equipment."),
            Jack("back_5_6", "Back inputs 5\u20136", 4, ("Analogue 5", "Analogue 6"), hint="1/4\u2033 jacks, no gain to set. Good for balanced equipment."),
            Jack("spdif_coax", "S/PDIF, coax", 8, ("S/PDIF 1", "S/PDIF 2"), "spdif"),
            Jack("spdif_optical", "S/PDIF, optical (Toslink)", 8, ("S/PDIF 1", "S/PDIF 2"), "spdif", optical=True),
            Jack("adat_1_3", "ADAT 1\u20132 and LFE on 3, from a second 16i16", 10, ("ADAT 1", "ADAT 2"), "adat", lfe="ADAT 3"),
        ),
        outputs=(
            Jack("line_1_2", "Line outputs 1\u20132", 0, ("Analogue 1", "Analogue 2")),
            Jack("line_3_4", "Line outputs 3\u20134", 2, ("Analogue 3", "Analogue 4")),
            Jack("phones_1", "Headphones 1", 4, ("Analogue 5", "Analogue 6")),
            Jack("phones_2", "Headphones 2", 6, ("Analogue 7", "Analogue 8")),
            Jack("spdif", "S/PDIF output", 8, ("S/PDIF 1", "S/PDIF 2"), "spdif"),
            Jack("adat_out_1_2", "ADAT 1\u20132, to a second 16i16", 10, ("ADAT 1", "ADAT 2"), "adat"),
        ),
    ),
    Interface(
        "6i6-2g",
        "Scarlett 6i6 (2nd Gen)",
        ("1235:8203",),
        inputs=(
            Jack("front_1_2", "Front inputs 1\u20132", 0, ("Analogue 1", "Analogue 2"), hint="1/4\u2033 jacks with gain knobs."),
            Jack("back_3_4", "Back inputs 3\u20134", 2, ("Analogue 3", "Analogue 4"), hint="1/4\u2033 jacks, no gain to set."),
            Jack("spdif_coax", "S/PDIF, coax", 4, ("S/PDIF 1", "S/PDIF 2"), "spdif"),
        ),
        outputs=(
            Jack("line_1_2", "Line outputs 1\u20132", 0, ("Analogue 1", "Analogue 2")),
            Jack("line_3_4", "Line outputs 3\u20134", 2, ("Analogue 3", "Analogue 4")),
            Jack("spdif", "S/PDIF output", 4, ("S/PDIF 1", "S/PDIF 2"), "spdif"),
        ),
    ),
    Interface(
        "solo-3g",
        "Scarlett Solo (3rd Gen)",
        ("1235:8211",),
        inputs=(Jack("front_1_2", "Mic input and line input", 0, ("Analogue 1", "Analogue 2"), hint="Input 1 is the microphone socket, input 2 the 1/4\u2033 jack."),),
        outputs=(Jack("line_1_2", "Line outputs", 0, ("Analogue 1", "Analogue 2")),),
        routable=False,
    ),
)


def card_number(device_id: str) -> int | None:
    m = re.match(r"^(?:plug)?hw:(?:CARD=)?([A-Za-z0-9_]+)", (device_id or "").strip())
    if not m:
        return None
    if m.group(1).isdigit():
        return int(m.group(1))
    try:  # /proc/asound/<id> is a link to cardN
        found = re.search(r"card(\d+)$", str((PROC_ASOUND / m.group(1)).resolve()))
    except OSError:
        return None
    return int(found.group(1)) if found else None


def same_card(a: str, b: str) -> bool:
    n = card_number(a)
    return n is not None and n == card_number(b)


def identify(device_id: str) -> Interface | None:
    """The catalog entry of a sound card, or None (a plain DAC, or an unknown interface)."""
    card = card_number(device_id)
    if card is None:
        return None
    try:
        vid, pid, _name = fr._get_usb_vid_pid(card)
    except Exception:
        return None
    return next((i for i in CATALOG if f"{vid}:{pid}".lower() in i.usb_ids), None)


def input_jack(device_id: str, port: str) -> Jack | None:
    itf = identify(device_id)
    return next((j for j in itf.inputs if j.id == port), None) if itf else None


# ------------------------------------------------------------------ reading the interface


def _state(card: int) -> dict | None:
    state, error = fr._read_mixer_state(card)
    if state is None:
        logger.warning("[interface] card %d cannot be read: %s", card, error)
    return state


def _sinks(state: dict) -> dict[str, dict]:
    return {s["control"]: s for s in state["routing"]["all_sinks"]}


def _num(name: str) -> int:
    return int(re.findall(r"\d+", name)[-1])


def _source_of_output(state: dict, port: str) -> dict | None:
    """The routing entry that decides what an output port plays (its monitor group's, if it is in one)."""
    sinks = _sinks(state)
    n = _num(port)
    if port.startswith("S/PDIF"):
        names = (f"S/PDIF {n} Playback Enum", f"S/PDIF Output {n} Playback Enum", f"S/PDIF Output {n:02d} Playback Enum")
        return next((sinks[x] for x in names if x in sinks), None)
    if port.startswith("ADAT"):
        return sinks.get(f"ADAT {n} Playback Enum")
    for group, idx in fr._grouped_outputs(state):
        if idx == n and group == "Main":
            return sinks.get(f"Main Group Output {n} Source Playback Enum")
    for name, sink in sinks.items():
        m = fr._ANALOGUE_OUT_RE.match(name)
        if m and int(m.group(1)) == n:
            return sink
    return None


def _is_direct(source: str) -> bool:
    """An input wired straight to an output inside the interface."""
    return source.startswith(("Analogue", "S/PDIF", "ADAT"))


def capture_channel(device_id: str, jack: Jack) -> int:
    """The first USB channel that carries this input: where the interface sends it now, else its usual place."""
    card = card_number(device_id)
    state = _state(card) if card is not None else None
    if state is None:
        return jack.channel
    where = {}
    for name, sink in _sinks(state).items():
        m = fr._PCM_CAPTURE_RE.match(name)
        if m:
            where.setdefault(sink.get("value", ""), int(m.group(1)) - 1)
    first, second = (where.get(p) for p in jack.ports)
    return first if first is not None and second == first + 1 else jack.channel


# ------------------------------------------------------------------ setting it up


def passes_through(device_id: str) -> list[str]:
    """Analog outputs that play an input directly. Someone wired this on purpose, so it is never changed
    unasked. (An input passed on to the S/PDIF output is always kept: it feeds another box, not a speaker.)"""
    itf, card = identify(device_id), card_number(device_id)
    state = _state(card) if itf and itf.routable and card is not None else None
    if itf is None or state is None:
        return []
    out = []
    for jack in itf.outputs:
        sink = _source_of_output(state, jack.ports[0])
        if jack.kind == "analog" and sink and _is_direct(sink.get("value", "")):
            out.append(f"{jack.label} plays {sink['value']} directly")
    return out


def set_up(device_id: str) -> dict:
    """Connect every jack to its own USB channel, silence the internal mixer, line level, 48 V off."""
    itf, card = identify(device_id), card_number(device_id)
    if itf is None or card is None:
        return {"ok": False, "error": "This device needs no setup."}
    if not itf.routable:
        return {"ok": True, "applied_count": 0, "errors": []}
    res = fr.apply_transparent_passthrough(card)
    if not res.get("ok") and not res.get("applied_count"):
        return res
    state = _state(card)
    if state is None:
        return {"ok": False, "error": "The interface cannot be read."}
    applied: list[str] = []
    errors = list(res.get("errors") or [])
    sinks = _sinks(state)
    for jack in itf.inputs:
        for i, port in enumerate((*jack.ports, jack.lfe) if jack.lfe else jack.ports):
            n = jack.channel + i + 1
            sink = sinks.get(f"PCM {n} Capture Enum") or sinks.get(f"PCM {n:02d} Capture Enum")
            if sink and port in (sink.get("choices") or []):
                fr._write_if_changed(card, sink["control"], sink.get("value", ""), port, applied, errors)
    for jack in itf.outputs:
        for i, port in enumerate(jack.ports):
            sink = _source_of_output(state, port)
            target = f"PCM {jack.channel + i + 1}"
            if jack.kind == "spdif" and sink and _is_direct(sink.get("value", "")):
                continue  # passes an input on to another box
            if sink and target in (sink.get("choices") or []):
                fr._write_if_changed(card, sink["control"], sink.get("value", ""), target, applied, errors)
    for ctrl in _simple_controls(card):
        m = re.match(r"^Line In \d+ (Level Capture Enum|Phantom Power Capture Switch)$", ctrl["name"]) or re.match(r"^(Line In .*Phantom Power.*)$", ctrl["name"])
        if m:
            fr._write_if_changed(card, ctrl["name"], ctrl["value"], "Line" if "Level" in ctrl["name"] else "off", applied, errors)
    count = int(res.get("applied_count") or 0) + len(applied)
    logger.info("[interface] %s set up for Hydra (%d changes, %d errors)", itf.name, count, len(errors))
    return {"ok": not errors, "applied_count": count, "errors": errors, "error": errors[0] if errors else ""}


def set_up_if_new(device_id: str, snapshots_dir: Path | None = None) -> str:
    """Set up an interface that was just chosen as a device. Returns what was done, for the log and the UI.

    An interface that passes an input straight to an output is left alone. The old settings are
    saved first, so they can be brought back.
    """
    itf = identify(device_id)
    if itf is None or not itf.routable:
        return ""
    direct = passes_through(device_id)
    if direct:
        logger.info("[interface] %s left as it is: %s", itf.name, "; ".join(direct))
        return "left"
    if snapshots_dir is not None:
        try:
            fr.save_focusrite_snapshot(card_number(device_id), "before-hydra-setup", snapshots_dir, why="before Hydra set it up")
        except Exception as exc:
            logger.warning("[interface] the old settings could not be saved: %s", exc)
    return "done" if set_up(device_id).get("ok") else "failed"


def _simple_controls(card: int) -> list[dict]:
    """Every control with its current value in words: [{name, value}]."""
    import subprocess

    try:
        text = subprocess.run(["amixer", "-c", str(card), "contents"], capture_output=True, text=True, timeout=4, check=False).stdout or ""
    except Exception:
        return []
    return parse_controls(text)


def read_controls(card: int, names: tuple[str, ...]) -> dict[str, str]:
    """A few controls only: quick enough to look every second. What cannot be read is left out."""
    import subprocess

    out: dict[str, str] = {}
    for name in names:
        try:
            res = subprocess.run(["amixer", "-c", str(card), "cget", f"name='{name}'"], capture_output=True, text=True, timeout=2, check=False)
        except Exception:
            continue
        out.update({c["name"]: c["value"] for c in parse_controls(res.stdout or "") if c["name"] == name})
    return out


def parse_controls(text: str) -> list[dict]:
    out: list[dict] = []
    name, items = "", {}
    for line in text.splitlines():
        s = line.strip()
        if m := re.search(r"name='([^']+)'", s):
            name, items = m.group(1), {}
        elif m := re.match(r"; Item #(\d+) '([^']*)'", s):
            items[m.group(1)] = m.group(2)
        elif s.startswith(": values=") and name:
            raw = s.split("=", 1)[1]
            out.append({"name": name, "value": items.get(raw, raw)})
            name = ""
    return out


# ------------------------------------------------------------------ status for the small box


def status(device_id: str, *, output: bool, jack: Jack | None = None, channels: set[int] = frozenset()) -> dict | None:
    """What the web page shows for an interface: ready, or what is wrong in plain words."""
    itf, card = identify(device_id), card_number(device_id)
    if itf is None or card is None:
        return None
    controls = {c["name"]: c["value"] for c in _simple_controls(card)}
    problems: list[str] = []
    can_fix = False
    if not controls:
        problems.append("Its settings cannot be read." + (" Install Focusrite 4th Gen FCP under Maintain \u2192 Updates." if itf.id == "16i16-4g" and not fr.get_fcp_version() else ""))
    elif itf.routable:
        state = _state(card)
        if output and state is not None:
            for j in itf.outputs:
                if j.kind == "adat" and j.channel not in channels:
                    continue  # nothing plays on it
                sink = _source_of_output(state, j.ports[0])
                want = f"PCM {j.channel + 1}"
                now = sink.get("value", "") if sink else want
                if now != want and not (j.kind == "spdif" and _is_direct(now)):
                    can_fix = True
                    if _is_direct(now):
                        problems.append(f"{j.label}: plays an input directly, not Hydra.")
                    elif now.startswith("Mix"):
                        problems.append(f"{j.label}: plays the interface's own mixer, which bypasses Hydra's volume and crossover.")
                    else:
                        problems.append(f"{j.label}: not connected to Hydra.")
        if controls.get("Sync Status", "Locked") not in ("Locked", "1", "on"):
            problems.append("Its clock is not locked. Check the digital cable.")
    if jack is not None and jack.kind == "analog" and jack.ports[0] == "Analogue 1":
        for n in (1, 2):
            if controls.get(f"Line In {n} Level Capture Enum") == "Inst":
                can_fix = can_fix or itf.routable
                problems.append(f"Input {n} is set to Inst (for a guitar). It should be Line.")
    if any("Phantom Power Capture Switch" in k and v == "on" for k, v in controls.items()):
        problems.append("48V is on. It can damage line equipment: switch it off.")
    return {
        "id": itf.id,
        "name": itf.name,
        "device_id": device_id,
        "card": card,
        "ready": not problems,
        "problems": problems,
        "can_set_up": can_fix,
        "clock": controls.get("Clock Source Clock Source", ""),
        "inputs": [{"id": j.id, "label": j.label, "kind": j.kind, "hint": j.hint} for j in itf.inputs],
        "outputs": [{"id": j.id, "label": j.label, "kind": j.kind} for j in itf.outputs],
    }


# ------------------------------------------------------------------ clock


def _clock_file(config_dir: Path) -> Path:
    return config_dir / "interface_clock.json"


def clock_to_input(device_id: str, jack: Jack, config_dir: Path, wait_s: float = 4.0) -> str:
    """Make the interface follow a digital input's clock. Returns why it cannot, or ""."""
    card = card_number(device_id)
    if jack.kind == "analog" or card is None:
        return ""
    now = {c["name"]: c["value"] for c in _simple_controls(card)}
    if jack.kind == "adat":  # this unit stays the clock; the second one follows it
        clock_restore(config_dir)
        for name, want in (("Digital I/O Mode Capture Enum", "ADAT"), ("Clock Source Clock Source", "Internal")):
            if now.get(name, want) != want:
                res = scarlett.set_control(card, name, want, reason="clock")
                if not res["ok"]:
                    return f"The interface did not accept {want} for {name} ({res['error']})."
        return ""
    mode = now.get("Digital I/O Mode Capture Enum")
    if mode is not None:
        want = "Optical S/PDIF" if jack.optical else "ADAT"
        if mode != want:
            res = scarlett.set_control(card, "Digital I/O Mode Capture Enum", want, reason="clock")
            if not res["ok"]:
                return f"The interface did not accept the {'optical' if jack.optical else 'coax'} setting ({res['error']})."
            return "The interface has been switched to this connector. Turn it off and on once, then switch the line input on again."
    clock = now.get("Clock Source Clock Source")
    if clock is None:
        return ""
    if clock != "S/PDIF":
        _clock_file(config_dir).write_text(json.dumps({"device_id": device_id, "clock": clock}), encoding="utf-8")
        res = scarlett.set_control(card, "Clock Source Clock Source", "S/PDIF", reason="clock")
        if not res["ok"]:
            return f"The interface did not accept S/PDIF as its clock ({res['error']})."
        time.sleep(min(0.5, wait_s))  # it needs a moment to lose the old lock
    end = time.monotonic() + wait_s
    while True:
        now = {c["name"]: c["value"] for c in _simple_controls(card)}
        if now.get("Sync Status", "Locked") == "Locked" and now.get("S/PDIF Validity", "on") == "on":
            logger.info("[interface] following the S/PDIF clock")
            return ""
        if time.monotonic() > end:
            clock_restore(config_dir)
            return "No signal on the S/PDIF input. Check that the source is on and the cable is connected."
        time.sleep(0.4)


def clock_restore(config_dir: Path) -> None:
    """Back to the clock from before ``clock_to_input`` (music must play with the digital source off)."""
    path = _clock_file(config_dir)
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    card = card_number(str(saved.get("device_id", "")))
    if card is None:
        return  # unplugged: tried again next time
    if scarlett.set_control(card, "Clock Source Clock Source", str(saved.get("clock") or "Internal"), reason="clock")["ok"]:
        path.unlink(missing_ok=True)
        logger.info("[interface] clock back to %s", saved.get("clock") or "Internal")
