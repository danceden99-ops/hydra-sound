"""The measurement microphone on input 1 of a Scarlett 16i16 (4th Gen).

Sets 48 V, gain and the recording channels, and puts every control back afterwards. The old values
are in a file from before the first change until they are back, for a crash or a power cut.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from pathlib import Path

import numpy as np

from app.audio import focusrite as fr
from app.audio import interfaces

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

NOISE_DBFS = -60.0


class Microphone:
    def __init__(self, device: str, folder: Path) -> None:
        self.card = interfaces.card_number(device)
        self.path = folder / RESTORE
        self.gain = 0

    def _read(self) -> dict[str, str]:
        values = {c["name"]: c["value"] for c in interfaces._simple_controls(self.card)}
        if GAIN not in values:
            raise RuntimeError("The 16i16's microphone input cannot be read. Unplug it, plug it in again, and try once more.")
        return values

    def _write(self, name: str, value: str) -> None:
        res = fr.set_focusrite_control(self.card, name, value, quiet=True)
        if not res.get("ok"):
            raise RuntimeError(f"The 16i16 did not accept '{name}' = {value}: {res.get('error')}")

    def set_up(self, record: list[str]) -> None:
        """Record these sources on channels 1, 2, ... and make input 1 a microphone input."""
        now = self._read()
        numbered = {m.group(1): n for n in now if (m := re.match(r"^PCM 0*(\d+) Capture Enum$", n))}
        want = {numbered[str(i + 1)]: src for i, src in enumerate(record) if str(i + 1) in numbered}
        if len(want) < len(record):
            raise RuntimeError("The 16i16 does not show all its recording channels.")
        want |= {k: v for k, v in PLAIN.items() if k in now}
        if not self.path.is_file():  # an older file holds the good values
            old = {k: now[k] for k in (*want, GAIN, PHANTOM) if k in now}
            self.path.write_text(json.dumps({"card": self.card, "controls": old}), encoding="utf-8")
        self._write(GAIN, "0")
        for name, value in want.items():
            if now[name] != value:
                self._write(name, value)
        after = self._read()
        wrong = [k for k, v in want.items() if after.get(k) != v]
        if wrong:
            raise RuntimeError(f"The 16i16 did not keep '{wrong[0]}' = {want[wrong[0]]}.")

    def power(self) -> None:
        self._write(PHANTOM, "on")
        time.sleep(SETTLE_S)

    def set_gain(self, gain: int) -> None:
        gain = max(GAIN_RANGE[0], min(GAIN_RANGE[1], int(gain)))
        self._write(GAIN, str(gain))
        self.gain = gain

    def check(self) -> None:
        """The knob on the front of the interface changes the same gain."""
        now = self._read()
        if now[GAIN] != str(self.gain) or now.get(PHANTOM) != "on":
            raise RuntimeError("The gain or 48V of input 1 was changed at the 16i16 during the sweeps. Press Start again; Hydra sets it back.")

    def restore(self) -> None:
        put_back(self.path)


def put_back(path: Path) -> None:
    """Every control as it was. Gain goes down before 48 V goes off, so nothing thumps."""
    if not path.is_file():
        return
    saved = json.loads(path.read_text(encoding="utf-8"))
    card, old = saved["card"], saved["controls"]
    failed = []
    fr.set_focusrite_control(card, GAIN, "0", quiet=True)
    for name in (PHANTOM, *(n for n in old if n not in (PHANTOM, GAIN)), GAIN):
        if name in old and not fr.set_focusrite_control(card, name, old[name], quiet=True).get("ok"):
            failed.append(name)
    if failed:
        raise RuntimeError(f"The 16i16 did not take back {len(failed)} setting(s), such as '{failed[0]}'.")
    path.unlink()
    logger.info("Subwoofer tuning: the 16i16's microphone input and recording channels are as before")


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
