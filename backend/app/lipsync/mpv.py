"""The delay for what mpv is about to play, and the script with which mpv asks for it.

Only what was measured counts: the same sound format at the same frame rate. Anything else gets 0, never a guess.
"""

from __future__ import annotations

import time
from pathlib import Path

from app.lipsync import store
from app.lipsync.clips import RATES, sound_name

SCRIPT = Path(__file__).with_name("hydra_lipsync.lua")
AVR_KEEP_S = 20.0  # a new film asks several times
CLIP_NAMES = ("hydra-lipsync", "lipsync_test")
KEEP_ASKED = 12


def rate_of(fps: float | None) -> str | None:
    """23.976 and 24, 29.97 and 30, 59.94 and 60 are the same to us. 25 and 50 are not measured."""
    return next((r.id for r in RATES.values() if fps and abs(fps / r.fps - 1) < 0.003), None)


def sound_of(codec: str, profile: str, title: str, bitstream: bool) -> str:
    """The same names as the clips have. ``bitstream``: mpv hands the format to the receiver; otherwise it decodes."""
    if not bitstream:
        return "PCM"
    codec = codec.lower().split(",")[0].strip()
    codec = {"dca": "dts", "ac-3": "ac3", "e-ac-3": "eac3", "dts-hd": "dts"}.get(codec, codec)
    low = f"{profile} {title}".lower()
    if codec in ("truehd", "eac3") and "atmos" in low:
        profile = "atmos"  # older players do not report the profile, but the track's title often says it
    if codec == "dts" and not profile:
        profile = "DTS:X" if "dts:x" in low or "dts-x" in low else "DTS-HD MA" if "hd ma" in low or "master" in low or "hd-ma" in low else ""
    return sound_name({"codec_name": codec, "profile": profile})


def is_clip(name: str) -> bool:
    return any(part in name.lower() for part in CLIP_NAMES)


def player_group(results: list[store.Record], sound: str, rate: str | None):
    """The newest setup's results of a player with its own delay, for this sound and frame rate."""
    if not results or rate is None:
        return None
    return next((g for g in store.groups(results, results[-1].setup) if g.own_delay and g.sound == sound and g.rate == RATES[rate].label), None)


class Service:
    """Remembers the receiver's value for a moment, and what was asked."""

    def __init__(self) -> None:
        self.asked: list[dict] = []
        self._avr: tuple[float, str, float] | None = None  # when, address, ms

    def _avr_now(self, ip: str, results: list[store.Record]) -> tuple[float, str]:
        """(ms, where from). A receiver that does not answer keeps the value of the newest measurement."""
        now = time.monotonic()
        if ip:
            if self._avr and self._avr[1] == ip and now - self._avr[0] < AVR_KEEP_S:
                return self._avr[2], "read"
            from app.audio.avr_reader import read_yamaha_lipsync

            try:
                ms = float(read_yamaha_lipsync(ip, timeout=1.5)["lipsync_ms"])
                self._avr = (now, ip, ms)
                return ms, "read"
            except RuntimeError:
                pass
        return (results[-1].avr_ms if results else 0.0), "last measurement"

    def answer(self, folder: Path, *, ip: str, check: bool, fps: float | None, codec: str, profile: str, title: str, bitstream: bool, name: str) -> dict:
        rate, sound = rate_of(fps), sound_of(codec, profile, title, bitstream)
        results = store.load(folder).results
        group = player_group(results, sound, rate)
        clip = is_clip(name)
        avr_ms, source = self._avr_now(ip, results) if group else (None, "")
        ms, reason = 0, "ok"
        if group is None:
            reason = "not measured"
        elif clip and not check:
            reason = "test clip"  # measured without a delay
        else:
            ms = round(group.middle - avr_ms)
        res = {
            "ok": True, "found": group is not None, "delay": ms / 1000, "delay_ms": ms, "reason": reason, "sound": sound,
            "rate": RATES[rate].label if rate else (f"{fps:.3f} fps" if fps else ""), "avr_ms": avr_ms, "avr_from": source,
        }  # fmt: skip
        entry = {**res, "at": time.strftime("%H:%M:%S"), "clip": clip}
        if not self.asked or any(self.asked[0].get(k) != entry[k] for k in ("sound", "rate", "delay_ms", "reason", "clip")):
            self.asked = [entry, *self.asked][:KEEP_ASKED]
        else:
            self.asked[0] = entry
        return res

    def last_for_clip(self, sound: str, rate: str) -> float | None:
        """The delay with which a test clip was played last, to fill in the form."""
        return next((a["delay_ms"] for a in self.asked if a["clip"] and a["sound"] == sound and a["rate"] == RATES[rate].label), None)


def table(folder: Path, avr_ms: float) -> list[dict]:
    """Every measured delay for a player with its own delay."""
    results = store.load(folder).results
    return [{"sound": g.sound, "rate": g.rate, "delay_ms": round(g.middle - avr_ms), "starts": len(g.starts)} for g in store.groups(results, results[-1].setup) if g.own_delay] if results else []


def script(address: str) -> str:
    return SCRIPT.read_text(encoding="utf-8").replace("http://hydrasound.local:8000", address, 1)


