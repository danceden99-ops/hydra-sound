"""The measurement microphone on input 1 of a Scarlett 16i16 (4th Gen).

Sets 48 V, gain and the recording channels, and puts every control back afterwards. The old values
are in a file from before the first change until they are back, for a crash or a power cut.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from pathlib import Path

import numpy as np

from app.audio import interfaces
from app.audio.alsa import find_device_by_identity, get_usb_device_identity
from app.measure.plan import MIC_INTERFACES
from app.output import scarlett
from app.system.safe_file import read_dict, set_aside, write_safely

logger = logging.getLogger(__name__)

RESTORE = "measure_restore.json"
GAIN, PHANTOM = "Line In 1 Gain Capture Volume", "Line In 1 Phantom Power Capture Switch"
GAIN_RANGE = (0, 69)
START_GAIN = 45
SETTLE_S = 4.0  # 48 V charges the microphone's capacitors with a slow thump
# Input 1 as a plain microphone input: no instrument level, no treble lift, nothing automatic.
PLAIN = {
    "Line In 1 Level Capture Enum": "Line",
    "Line In 1 Air Capture Enum": "Off",
    "Line In 1 Safe Capture Switch": "off",
    "Line In 1 Autogain Capture Switch": "off",
    "Line In 1 Link Capture Switch": "off",
    "Line In 1 Mute Capture Switch": "off",
}
MAX_INPUT_DBV = 13.8  # +16 dBu, the 16i16's largest microphone signal at 0 dB gain
TYPICAL_SENSITIVITY_DB = -40.0  # dB re 1 V/Pa, when there is no calibration file

SENSITIVITY_RANGE = (-60.0, -20.0)  # measurement microphones; anything else is a slip, such as a lost minus sign
_PCM_RE = re.compile(r"^PCM 0*(\d+) Capture Enum$")


class Microphone:
    def __init__(self, device: str, folder: Path) -> None:
        self.device = device
        self.card = interfaces.card_number(device)
        self.path = folder / RESTORE
        self.gain = 0
        self._lock = threading.Lock()  # the gain is never compared while it is being set
        self._unread = 0

    def _read(self) -> dict[str, str]:
        values = {c["name"]: c["value"] for c in interfaces._simple_controls(self.card)}
        if GAIN not in values:
            raise RuntimeError("The 16i16's microphone input cannot be read. Unplug it, plug it in again, and try once more.")
        return values

    def _write(self, name: str, value: str) -> None:
        res = scarlett.set_control(self.card, name, value, reason="measuring", quiet=True)
        if not res.get("ok"):
            raise RuntimeError(f"The 16i16 did not accept '{name}' = {value}: {res.get('error')}")

    def _sources(self, now: dict[str, str], record: list[str]) -> dict[str, str]:
        numbered = {m.group(1): n for n in now if (m := _PCM_RE.match(n))}
        return {numbered[str(i + 1)]: src for i, src in enumerate(record) if str(i + 1) in numbered}

    def set_up(self, record: list[str]) -> None:
        """Record these sources on channels 1, 2, ... and make input 1 a microphone input."""
        now = self._read()
        want = self._sources(now, record)
        if len(want) < len(record):
            raise RuntimeError("The 16i16 does not show all its recording channels.")
        want |= {k: v for k, v in PLAIN.items() if k in now}
        if self.path.is_file() and not _usable(read_dict(self.path)):
            put_back(self.path, self.device)  # damaged: safe values first, which then count as the old ones
            now = self._read()
        if not self.path.is_file():  # an older file holds the good values
            old = {k: now[k] for k in (*want, GAIN, PHANTOM) if k in now}
            card_id, serial = get_usb_device_identity(self.card)
            write_safely(self.path, json.dumps({"device": self.device, "card_id": card_id, "serial": serial, "controls": old}))
        self._write(GAIN, "0")
        for name, value in want.items():
            if now[name] != value:
                self._write(name, value)
        if wrong := self.moved(record):
            raise RuntimeError(wrong)

    def moved(self, record: list[str]) -> str:
        """Does each recording channel still carry what the guard expects? What is wrong, or ""."""
        now = self._read()
        want = self._sources(now, record) | {k: v for k, v in PLAIN.items() if k in now}
        wrong = [k for k, v in want.items() if now.get(k) != v]
        return f"The 16i16's setting '{wrong[0]}' is '{now[wrong[0]]}', not '{want[wrong[0]]}'. Something else changed it." if wrong else ""

    def power(self) -> None:
        self._write(PHANTOM, "on")
        time.sleep(SETTLE_S)

    def set_gain(self, gain: int) -> None:
        gain = max(GAIN_RANGE[0], min(GAIN_RANGE[1], int(gain)))
        with self._lock:
            self._write(GAIN, str(gain))
            self.gain = gain

    def check(self) -> None:
        """The knob on the front of the interface changes the same gain."""
        with self._lock:
            now = interfaces.read_controls(self.card, (GAIN, PHANTOM))
            if len(now) < 2:
                self._unread += 1
                if self._unread < 3:
                    return
                raise RuntimeError("The gain and 48V of input 1 cannot be read any more. Check the 16i16's USB cable.")
            self._unread = 0
            if now[GAIN] != str(self.gain) or now[PHANTOM] != "on":
                raise RuntimeError("The gain or 48V of input 1 was changed at the 16i16 while it was measuring. Press Start again; Hydra sets it back.")

    def restore(self) -> str:
        return put_back(self.path, self.device)


def _usable(saved: dict | None) -> bool:
    return bool(saved) and isinstance(saved.get("controls"), dict) and PHANTOM in saved["controls"]


def _find_card(saved: dict, device: str) -> int:
    """The 16i16 the values belong to. Card numbers can change with every restart, so they are not used."""
    found = None
    if saved.get("serial") or saved.get("card_id"):
        found = find_device_by_identity(str(saved.get("card_id") or ""), str(saved.get("serial") or ""))
    found = found or device or str(saved.get("device") or "")
    itf, card = interfaces.identify(found), interfaces.card_number(found)
    if itf is None or itf.id not in MIC_INTERFACES or card is None:
        raise RuntimeError("The 16i16 is not connected.")
    return card


def _usual(card: int) -> dict[str, str]:
    """For a damaged file: everything off, and each input on its usual recording channel."""
    now = {c["name"]: c["value"] for c in interfaces._simple_controls(card)}
    itf = next(i for i in interfaces.CATALOG if i.id in MIC_INTERFACES)
    ports = {j.channel + i + 1: p for j in itf.inputs for i, p in enumerate((*j.ports, j.lfe) if j.lfe else j.ports)}
    old = {n: ports[int(m.group(1))] for n in now if (m := _PCM_RE.match(n)) and int(m.group(1)) in ports}
    return {**old, PHANTOM: "off", GAIN: "0"}


def put_back(path: Path, device: str = "") -> str:
    """Every control as it was. Gain goes down before 48 V goes off, so nothing thumps. Returns what the
    user should know, or ""."""
    if not path.is_file():
        return ""
    saved = read_dict(path)
    damaged = not _usable(saved)
    card = _find_card({} if damaged else saved, device)
    old = _usual(card) if damaged else saved["controls"]
    failed = []
    scarlett.set_control(card, GAIN, "0", reason="measuring", quiet=True)
    for name in (PHANTOM, *(n for n in old if n not in (PHANTOM, GAIN)), GAIN):
        if name in old and not scarlett.set_control(card, name, old[name], reason="measuring", quiet=True).get("ok"):
            failed.append(name)
    if failed:
        raise RuntimeError(f"The 16i16 did not take back {len(failed)} setting(s), such as '{failed[0]}'.")
    if damaged:
        set_aside(path)
        return "The old settings of the 16i16's inputs were lost. 48V is off, the gain of input 1 is 0 and the inputs are on their usual channels. Check them if you use input 1."
    path.unlink()
    logger.info("Subwoofer tuning: the 16i16's microphone input and recording channels are as before")
    return ""


# ------------------------------------------------------------------ calibration file


class Calibration:
    """A microphone calibration file: "*1000Hz <dB>" for the sensitivity, then "freq dB" lines."""

    def __init__(self, text: str = "") -> None:
        self.sensitivity: float | None = None
        rows = []
        for line in text.replace("\r", "\n").splitlines():
            s = line.strip()
            if m := re.match(r"^\*?\s*1000\s*Hz\s+(-?\d+(?:\.\d+)?)$", s, re.IGNORECASE):
                self.sensitivity = float(m.group(1))
                continue
            parts = re.split(r"[\s,;]+", s)
            try:
                rows.append((float(parts[0]), float(parts[1])))
            except (ValueError, IndexError):
                continue
        rows = sorted(r for r in rows if r[0] > 0 and all(map(math.isfinite, r)))
        if text and (len(rows) < 5 or max(abs(r[1]) for r in rows) > 30):
            raise ValueError("This is not a microphone calibration file (lines with a frequency and a dB value).")
        lo, hi = SENSITIVITY_RANGE
        if self.sensitivity is not None and not lo <= self.sensitivity <= hi:
            raise ValueError(f"The file gives a sensitivity of {self.sensitivity:g} dB at 1000 Hz. A measurement microphone has between {lo:g} and {hi:g} dB. Is a minus sign missing?")
        if any(abs(g) > 12 for f, g in rows if 20 <= f <= 200):
            raise ValueError("The file corrects the bass by more than 12 dB. That is not right for a measurement microphone.")
        self.freqs, self.gains = [r[0] for r in rows], [r[1] for r in rows]

    def __call__(self, freqs: np.ndarray) -> np.ndarray:
        """The microphone's own error in dB. Outside the file: its first or last value."""
        if not self.freqs:
            return np.zeros(len(freqs))
        return np.interp(np.log10(np.maximum(freqs, 1e-3)), np.log10(self.freqs), self.gains)

    def full_scale_spl(self, gain: float) -> float:
        """The loudness that fills the recording at this gain (a sine wave's level, dB)."""
        sensitivity = TYPICAL_SENSITIVITY_DB if self.sensitivity is None else self.sensitivity
        return 94.0 - sensitivity + MAX_INPUT_DBV - gain


def c_weighting(f: np.ndarray) -> np.ndarray:
    """What a sound level meter on C takes off, dB."""
    f2 = np.maximum(np.asarray(f, float), 1e-3) ** 2
    return 20 * np.log10(12194.0**2 * f2 / ((f2 + 20.6**2) * (f2 + 12194.0**2))) + 0.06


def level_db(x: np.ndarray) -> float:
    """RMS level in dB where a full-scale sine wave is 0."""
    return 10 * math.log10(2 * float(np.mean(np.square(x - x.mean()))) + 1e-20) if len(x) else -200.0


def meter_c(x: np.ndarray, rate: int, cal: Calibration) -> float:
    """The level (as ``level_db``) a C-weighted meter would show, with the microphone's error removed."""
    f = np.fft.rfftfreq(len(x), 1 / rate)
    p = np.abs(np.fft.rfft(x - x.mean()) / len(x)) ** 2 * 2
    return 10 * math.log10(2 * float(np.sum(p * 10 ** ((c_weighting(f) - cal(f)) / 10))) + 1e-20)


def gain_advice(peak_dbfs: float, gain: int) -> dict:
    """Is the gain right while the test noise plays? ``{state, text, gain}``."""
    middle = max(GAIN_RANGE[0], min(GAIN_RANGE[1], round(gain - 20 - peak_dbfs)))
    if peak_dbfs > -6:
        return {"state": "bad", "text": "Too high: turn it down.", "gain": middle}
    if peak_dbfs > -10:
        return {"state": "warn", "text": "A bit high.", "gain": middle}
    if peak_dbfs >= -30:
        return {"state": "good", "text": "Good.", "gain": gain}
    return {"state": "warn", "text": "Low: turn it up." if peak_dbfs < -35 else "A bit low.", "gain": middle}
