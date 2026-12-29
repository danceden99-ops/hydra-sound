"""The Scarlett 16i16 as a test instrument: what is connected to it, which tests that allows, which cable goes
where, and the speaker outputs switched off for as long as a test runs.

Safety, in this order:
1. Hydra's own playback is held (``confidence.AudioHold``).
2. Every output of the unit is switched off, twice over: its source is taken away and, for line outputs, its own
   mute switch is set. The ADAT outputs too, because a second 16i16 can have speakers behind them.
3. Both are read back. If any output is not off, nothing is played.
4. A test with a cable switches on the one socket it names, and nothing else.
What was changed is on disk before the first change, so a crash or a power cut is put right at the next start.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from app.audio import equipment, interfaces
from app.audio import multichannel as mc
from app.audio.interface_watch import used_ports
from app.config import AudioOutputConfig, HydraConfig
from app.system.safe_file import write_safely

logger = logging.getLogger(__name__)

RESTORE = equipment.LOOP_RESTORE
UNIT = "16i16-4g"
_SOURCE_RE = re.compile(r"^(?:(?:Analogue|S/PDIF|ADAT) 0*(\d+) Playback Enum|(?:Main|Alt) Group Output (\d+) Source Playback Enum)$")
_MUTE_RE = re.compile(r"^Line 0*(\d+) Mute Playback Switch$")
_CAPTURE_RE = re.compile(r"^PCM 0*(\d+) Capture Enum$")
CHANNELS = ((48000, 18), (96000, 14), (192000, 10))  # what the unit offers up to each rate


class Unsafe(RuntimeError):
    """The unit did not do what it was told, so nothing may be played."""


def channels_at(rate: int) -> int:
    return next(n for top, n in CHANNELS if rate <= top)


@dataclass(frozen=True)
class Socket:
    """One output socket that Hydra plays on."""

    port: str  # the unit's own name, "Analogue 3"
    label: str  # as printed on the box
    channel: int  # USB channel, from 1
    plays: str  # "SVS left"
    kind: str  # analog | spdif | adat


@dataclass
class Unit:
    card: int
    device_id: str
    cfg: HydraConfig  # the settings as they play through this unit
    own: bool  # False: Hydra plays through another device, and the tests only borrow this one
    controls: dict[str, str]
    sockets: list[Socket] = field(default_factory=list)

    @property
    def optical_adat(self) -> bool:
        return self.controls.get("Digital I/O Mode Capture Enum", "ADAT") == "ADAT"


def socket_label(port: str) -> str:
    n = int(port.split()[-1])
    if port.startswith("Analogue"):
        if n <= 4:
            return f"Line output {n} (back)"
        phones = 1 if n <= 6 else 2
        return f"Headphone output {phones} (front), {'left' if n % 2 else 'right'}"
    return "S/PDIF output (back, RCA)" if port.startswith("S/PDIF") else f"Optical output, ADAT {n}"


def input_label(port: str) -> str:
    n = int(port.split()[-1])
    if port.startswith("S/PDIF"):
        return "S/PDIF input (back, RCA)"
    return f"Line input {n} (front)" if n <= 2 else f"Line input {n} (back)"


def find(cfg: HydraConfig) -> Unit | str:
    """The connected 16i16 with everything the tests need to know, or why there is none."""
    card = equipment.find_card()
    if card is None:
        return "No Scarlett 16i16 (4th Gen) is connected to this unit."
    device = f"hw:{card},0"
    itf = interfaces.identify(device)
    if itf is None or itf.id != UNIT:
        return "The Scarlett 16i16 could not be recognised."
    controls = equipment.read_controls(card)
    if not any(_SOURCE_RE.match(c) for c in controls) or not any(_CAPTURE_RE.match(c) for c in controls):
        return "The 16i16's settings cannot be read. Install Focusrite 4th Gen FCP under Maintain → Updates."
    own, plays = True, cfg
    if cfg.multichannel.enabled:
        if interfaces.card_number(cfg.multichannel.device_id) != card:
            own, plays = False, _plain(cfg, device)
    elif interfaces.card_number(cfg.audio.device_id) == card:
        plays = mc.as_stereo_output(cfg) or cfg
    else:
        own, plays = False, _plain(cfg, device)
    unit = Unit(card, device, plays, own, controls)
    names = {b.channel_offset + i + 1: f"{b.name} {side}" for b in plays.outputs if b.transport == "local" for i, side in enumerate(("left", "right"))}
    for port, channel in used_ports(plays, itf).items():
        kind = "analog" if port.startswith("Analogue") else "spdif" if port.startswith("S/PDIF") else "adat"
        unit.sockets.append(Socket(port, socket_label(port), channel, names[channel], kind))
    return unit


def _plain(cfg: HydraConfig, device: str) -> HydraConfig:
    """Hydra plays through something else: its main output as it is, on this unit's first two outputs."""
    new = cfg.model_copy(deep=True)
    new.multichannel.enabled = False
    new.dba.enabled = False  # the rear box must not hear any of it
    bus = new.outputs[0].model_copy(update={"device": AudioOutputConfig(device_id=device, device_name="Scarlett 16i16"), "transport": "local", "crossover_role": "none"})
    new.outputs = [bus]
    return mc.as_stereo_output(new) or new


# ---------------------------------------------------------------- where cables go
def spare_inputs(unit: Unit) -> list[str]:
    """Analog inputs that Hydra does not use, the best first: the back ones have no gain to set."""
    line = unit.cfg.renderers.usb_input
    taken: tuple[str, ...] = ()
    if line.enabled and line.input_port and interfaces.card_number(line.device_id) == unit.card:
        jack = interfaces.input_jack(line.device_id, line.input_port)
        taken = jack.ports if jack else ()
    return [p for p in ("Analogue 5", "Analogue 6", "Analogue 3", "Analogue 4", "Analogue 2", "Analogue 1") if p not in taken]


def cable(socket: Socket, into: str) -> dict:
    """What to plug where, in the words printed on the unit."""
    if socket.kind == "spdif":
        return {"kind": "Coax digital cable (RCA to RCA, 75 ohm)", "from": "S/PDIF output (back, RCA)", "to": "S/PDIF input (back, RCA)"}
    if "Headphone" in socket.label:
        # One side at a time is switched on, so a balanced input hears left as it is and right turned around.
        return {
            "kind": "1/4″ balanced (TRS) patch cable", "from": socket.label.split(",")[0], "to": input_label(into),
            "note": "It must be a TRS cable (two rings on the plug). One cable measures both sides, so leave it in.", "knob": "the headphone knob",
        }  # fmt: skip
    plug = {"kind": "1/4″ patch cable (balanced TRS, or plain TS)", "from": socket.label, "to": input_label(into)}
    return plug | ({"note": "The big Output knob on the front changes this output. Leave it where you listen.", "knob": "the Output knob"} if socket.port in ("Analogue 1", "Analogue 2") else {})


def turned(socket: Socket) -> bool:
    """The cable of ``cable`` turns this socket's polarity around."""
    return "Headphone" in socket.label and "right" in socket.label


# ---------------------------------------------------------------- off and back
def free_channels(unit: Unit) -> list[int]:
    """USB channels (from 1) that no output of Hydra plays on, at any rate."""
    used = {s.channel for s in unit.sockets} | {b.channel_offset + i + 1 for b in unit.cfg.outputs if b.transport == "local" for i in (0, 1)}
    fixed = mc.fixed_rate(unit.cfg) if unit.cfg.multichannel.enabled else None
    return [n for n in range(channels_at(fixed or 192000), 0, -1) if n not in used]


def quiet_channel(unit: Unit) -> int:
    """The monitor groups cannot be switched off, so they are given a channel that nothing plays on."""
    free = free_channels(unit)
    if not free:
        raise Unsafe("Hydra uses every channel of the 16i16, so its monitor group could not be kept silent.")
    return free[0]


def off_plan(unit: Unit, now: dict[str, str]) -> dict[str, str]:
    """Every output of the unit without a source, and the line outputs muted as well."""
    silent = f"PCM {quiet_channel(unit)}"
    plan = {c: silent if " Group Output " in c else "Off" for c in now if _SOURCE_RE.match(c)}
    return plan | {c: "on" for c in now if _MUTE_RE.match(c)}


def capture_plan(unit: Unit, now: dict[str, str], extra: dict[int, str] | None = None) -> dict[str, str]:
    """Record what each USB channel plays, inside the unit. ``extra``: recording channel -> another source."""
    plan = {c: f"PCM {int(m[1])}" for c in now if (m := _CAPTURE_RE.match(c))}
    for n, source in (extra or {}).items():
        plan |= {c: source for c in now if (m := _CAPTURE_RE.match(c)) and int(m[1]) == n}
    if "Clock Source Clock Source" in now:
        plan["Clock Source Clock Source"] = "Internal"
    return plan


def muted_names(unit: Unit) -> list[str]:
    """For the warning: every output that plays something of Hydra's, with what is behind it."""
    out = [f"{s.label}: {s.plays}" for s in unit.sockets]
    others = [p for p in ("Analogue 1", "Analogue 3", "Analogue 5", "Analogue 7", "S/PDIF 1", "ADAT 1") if p not in {s.port for s in unit.sockets}]
    if others:
        out.append("All other outputs of the 16i16, although Hydra does not use them")
    return out


class Guard:
    """Holds the unit's settings for the tests and gives them back."""

    def __init__(self, unit: Unit, folder: Path) -> None:
        self.unit, self.file = unit, folder / RESTORE

    def _apply(self, want: dict[str, str]) -> dict[str, str]:
        now = equipment.read_controls(self.unit.card)
        equipment._write(self.unit.card, now, want)
        return equipment.read_controls(self.unit.card)

    def silence(self) -> None:
        """Everything off, and proven off."""
        now = equipment.read_controls(self.unit.card)
        want = off_plan(self.unit, now)
        if not any(_SOURCE_RE.match(c) for c in want):
            raise Unsafe("The 16i16's outputs cannot be read.")
        if not self.file.exists():
            keep = {c: now[c] for c in {**want, **capture_plan(self.unit, now)}}
            write_safely(self.file, json.dumps({"controls": keep}))
        after = self._apply(want)
        self._must(after, want, "could not be switched off")
        self.muted = True

    def _must(self, now: dict[str, str], want: dict[str, str], what: str) -> None:
        wrong = [c for c, v in want.items() if now.get(c) != v]
        if wrong:
            raise Unsafe(f"An output of the 16i16 {what} ({wrong[0]}). Nothing was played.")

    def record(self, extra: dict[int, str] | None = None) -> None:
        want = capture_plan(self.unit, equipment.read_controls(self.unit.card), extra)
        after = self._apply(want)
        self._must(after, want, "test setting was not accepted")

    def open_only(self, socket: Socket) -> None:
        """Switch one socket on. Everything else is switched off, and read back, first."""
        self.silence()
        now = equipment.read_controls(self.unit.card)
        n = int(socket.port.split()[-1])
        on = {c: f"PCM {socket.channel}" for c in sources_of(socket.port, now)}
        if not on:
            raise Unsafe(f"{socket.label} cannot be switched on.")
        on |= {c: "off" for c in now if socket.kind == "analog" and (m := _MUTE_RE.match(c)) and int(m[1]) == n}
        if socket.kind == "spdif":  # a pair: both sides go through the one plug
            other = f"S/PDIF {3 - n}"
            on |= {c: f"PCM {socket.channel + (1 if n == 1 else -1)}" for c in sources_of(other, now)}
        after = self._apply(on)
        self._must(after, {**off_plan(self.unit, after), **on}, "did not take its test setting")

    def close(self) -> None:
        self.silence()

    def restore(self) -> list[str]:
        """Returns what did not come back."""
        return put_back(self.unit.card, self.file)


def sources_of(port: str, now: dict[str, str]) -> list[str]:
    """The controls that decide what a socket plays: its monitor group's, if it is in one, and its own."""
    n = int(port.split()[-1])
    own = [c for c in now if re.match(rf"^{re.escape(port.split()[0])} 0*{n} Playback Enum$", c)]
    if port.startswith("Analogue"):
        own += [f"{g} Group Output {n} Source Playback Enum" for g in ("Main", "Alt") if now.get(f"{g} Group Output {n} Playback Switch") == "on" and f"{g} Group Output {n} Source Playback Enum" in now]
    return own


def put_back(card: int, path: Path) -> list[str]:
    """The settings from before the tests: first everything that is not an output, the outputs last."""
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))["controls"]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [f"the saved settings cannot be read ({exc})"]
    now = equipment.read_controls(card)
    if not now:
        return ["the 16i16 cannot be read"]
    outputs = {c: v for c, v in saved.items() if _SOURCE_RE.match(c)}
    mutes = {c: v for c, v in saved.items() if _MUTE_RE.match(c)}
    rest = {c: v for c, v in saved.items() if c not in outputs and c not in mutes}
    for part in (rest, outputs, mutes):
        equipment._write(card, equipment.read_controls(card), part)
    after = equipment.read_controls(card)
    wrong = [c for c, v in saved.items() if after.get(c) != v]
    if not wrong:
        path.unlink()
    return wrong
