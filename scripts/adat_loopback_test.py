"""Long-running test of an ADAT (Toslink) loop on a Scarlett 16i16 4th Gen connected to a Raspberry Pi.

    16i16 Optical Out -> cable 1 -> coupler -> cable 2 -> 16i16 Optical In

It plays known 24-bit numbers on ADAT 1-4 at 96 kHz and checks that every one comes back unchanged.
The same numbers also return inside the 16i16, without the cable. An error on both ways is a USB or
Raspberry Pi problem; an error on the ADAT way alone is the optical link.

With --inside-only the optical link is left out (and switched off): only USB and the Pi are tested, no cable needed.

Nothing is played on the analog outputs or S/PDIF. The 16i16's routing is changed for the test and put back.

    sudo /opt/hydrasound/venv/bin/python adat_loopback_test.py --check       (30 seconds, on screen)
    sudo /opt/hydrasound/venv/bin/python adat_loopback_test.py --hours 10    (overnight)
    sudo /opt/hydrasound/venv/bin/python adat_loopback_test.py --inside-only --hours 8
    sudo /opt/hydrasound/venv/bin/python adat_loopback_test.py --restore     (after a power cut)

Ends with 0 = pass, 1 = fail, 2 = not tested, 3 = warning.
"""

import argparse
import ctypes as C
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import numpy as np

RATE, CH = 96000, 14  # what the 16i16 offers at 96 kHz
BLOCK = 4800  # frames checked at a time: 50 ms
LENGTH = 96000  # the test numbers repeat after this many frames
TAIL = 64  # frames used to find the place in the sequence
ADAT = slice(10, 14)  # USB channels 11-14
INSIDE = slice(8, 10)  # USB channels 9-10: the way back without the cable
MAX_LINES = 300  # single errors written per hour, then only counted
MAX_DETAILS = 40  # errors kept with all their details
SHORT_MS = 1.0  # a USB or Pi error up to this long, at most once an hour, is a warning and not a failure
SIDE_BLOCKS = 5  # after this many blocks it is known whether the optical way had the same error
HERE = Path(__file__).resolve().parent
RESTORE = HERE / "adat_test_restore.json"
OPTICAL = re.compile(r"ADAT \d+ Playback Enum$")
SPEAKER = re.compile(r"(Analogue|S/PDIF) \d+ Playback Enum$|(Main|Alt) Group Output \d+ Source Playback Enum$")


def silenced(now: dict[str, dict]) -> dict[str, str]:
    """Every speaker and headphone output, and the source that makes it silent.

    The monitor groups have no "Off". They get PCM 1, which carries only zeros in this test.
    """
    out = {}
    for name, c in now.items():
        if SPEAKER.match(name):
            out[name] = "Off" if "Off" in c["items"] or not c["items"] else "PCM 1"
    return out


def make_numbers() -> np.ndarray:
    """LENGTH frames x 4 channels of 24-bit numbers. Each occurs once per channel, so any few of them
    show the exact place. Channels 1 and 3 are loud, 2 and 4 quiet (long runs of equal bits)."""
    rng = np.random.default_rng(16161)
    cols = []
    for c in range(4):
        half = 2**23 if c % 2 == 0 else 2**17
        pool = np.unique(rng.integers(-half, half, LENGTH * 3 if c % 2 == 0 else half * 4))
        pool = pool[pool != 0]
        cols.append(rng.permutation(pool)[:LENGTH])
    return np.stack(cols, axis=1).astype(np.int32)


class Path24:
    """Follows one way back (inside or ADAT) and reports what is wrong with it."""

    def __init__(self, numbers: np.ndarray) -> None:
        self.n = numbers
        self.long = np.concatenate([numbers, numbers[:BLOCK]])
        self.order = np.argsort(numbers, axis=0)
        self.sorted = np.take_along_axis(numbers, self.order, axis=0)
        self.pos: int | None = None
        self.lost_blocks = 0

    def find(self, got: np.ndarray) -> int | None:
        """Place in the sequence of the block's first frame, from its last frames."""
        tail, first = got[-TAIL:], len(got) - TAIL
        for c in range(tail.shape[1]):
            i = np.minimum(np.searchsorted(self.sorted[:, c], tail[:, c]), LENGTH - 1)
            hit = self.sorted[i, c] == tail[:, c]
            if hit.sum() < TAIL // 2:
                continue
            place = (self.order[i, c] - np.arange(TAIL) - first)[hit] % LENGTH
            values, counts = np.unique(place, return_counts=True)
            if counts.max() >= TAIL // 2:
                return int(values[counts.argmax()])
        return None

    def check(self, got: np.ndarray) -> dict | None:
        """One block in, at most one event out."""
        size, event = len(got), None
        if self.pos is None:
            place = self.find(got)
            if place is None:
                self.lost_blocks += 1
                return None
            self.pos = (place + size) % LENGTH
            event = {"kind": "back", "seconds": (self.lost_blocks + 1) * size / RATE}
            self.lost_blocks = 0
            return event
        diff = got ^ self.long[self.pos : self.pos + size]
        if diff.any():
            bad = diff != 0
            frames = bad.any(axis=1)
            place = self.pos
            if frames[-TAIL:].mean() > 0.5:
                place = self.find(got)
            if place is None:
                silent = not got[-TAIL:].any()
                self.pos, self.lost_blocks = None, 0
                return {"kind": "lost", "silent": silent, "first": int(frames.argmax())}
            if place != self.pos:
                jump = (place - self.pos + LENGTH // 2) % LENGTH - LENGTH // 2
                event = {"kind": "slip", "samples": int(jump), "first": int(frames.argmax())}
                self.pos = place
            else:
                raw = (diff[bad] & 0xFFFFFF).astype(np.uint32)
                bits = int(np.unpackbits(raw.view(np.uint8)).sum())
                at = np.flatnonzero(frames)
                want = got ^ diff
                event = {
                    "kind": "wrong", "samples": int(bad.sum()), "bits": bits, "first": int(at[0]), "last": int(at[-1]),
                    "ways": [int(c) for c in np.flatnonzero(bad.any(axis=0))], "zero": not got[bad].any(),
                    "sent": [int(v) for v in want[bad][:6]], "came": [int(v) for v in got[bad][:6]],
                }  # fmt: skip
        self.pos = (self.pos + size) % LENGTH
        return event


def describe(e: dict) -> str:
    if e["kind"] == "wrong":
        return f"{e['samples']} wrong samples ({e['bits']} wrong bits)"
    if e["kind"] == "slip":
        n = e["samples"]
        return f"jump: {abs(n)} samples {'missing' if n > 0 else 'repeated'}"
    if e["kind"] == "lost":
        return "signal lost: " + ("silence" if e["silent"] else "unreadable data")
    return f"signal back after about {e['seconds']:.2f} s"


def length_ms(e: dict) -> float:
    """How much sound one error touched."""
    if e["kind"] == "wrong":
        return (e["last"] - e["first"] + 1) / RATE * 1000
    return abs(e["samples"]) / RATE * 1000 if e["kind"] == "slip" else 0.0


class Judge:
    """Compares both ways back and keeps the counts. ``optical`` False: only the way inside the 16i16.

    ``noticed`` is called with each new USB/Pi error, for what else the Pi knows about that moment.
    """

    def __init__(self, numbers: np.ndarray, log, optical: bool = True, noticed=None) -> None:
        self.inside, self.adat = Path24(numbers[:, :2]), Path24(numbers)
        self.optical, self.noticed = optical, noticed
        self.pi = {"samples": 0, "jumps": 0, "losses": 0, "restarts": 0, "longest_ms": 0.0}
        self.details: list[dict] = []
        self.open: deque = deque()  # USB/Pi errors whose side is not known yet
        self.same: deque = deque(maxlen=20)  # errors on the optical way that belong to one of them
        self.last: dict | None = None
        self.cut = False  # ended by itself before the time was up
        self.proved = ""
        self.log = log
        self.cable = {"events": 0, "samples": 0, "bits": 0, "jumps": 0, "losses": 0, "seconds": 0.0}
        self.pi_events = 0
        self.blocks = 0
        self.waiting: deque = deque()
        self.last_inside = -99
        self.lines_left = MAX_LINES
        self.fault_open: str | None = None
        self.delay: int | None = None
        self.block_no = 0

    @property
    def ready(self) -> bool:
        return self.inside.pos is not None and (not self.optical or self.adat.pos is not None)

    def restart(self) -> None:
        """The USB stream was reopened: find the place again without blaming anyone."""
        self.flush(force=True)
        for p in (self.inside, self.adat):
            p.pos, p.lost_blocks = None, 0
        self.fault_open = None
        self.last_inside = -99

    def _line(self, text: str) -> None:
        if self.lines_left > 0:
            self.log(text)
        elif self.lines_left == 0:
            self.log("(many errors: only counting until the next hourly line)")
        self.lines_left -= 1

    def feed(self, block: np.ndarray) -> None:
        got = block >> 8  # 24 bits in a 32-bit word
        self.block_no += 1
        a, b = self.inside.check(got[:, INSIDE]), self.adat.check(got[:, ADAT]) if self.optical else None
        self.blocks += 1
        if a:
            self.last_inside = self.block_no
            self._pi(a)
        if b:
            self.waiting.append((self.block_no, datetime.now(), b))
        self.flush()
        if self.optical and self.ready and not self.waiting:
            d = (self.inside.pos - self.adat.pos) % LENGTH
            if d != self.delay:
                if d < LENGTH // 2:
                    self.log(f"The ADAT loop takes {d} samples ({d / RATE * 1000:.2f} ms) longer than the way inside the 16i16.")
                self.delay = d

    def _pi(self, e: dict) -> None:
        """One error on the way inside the 16i16, which has no cable: USB or the Pi."""
        if e["kind"] == "back":
            if self.last:
                self.last["ms"] = e["seconds"] * 1000
                self.pi["longest_ms"] = max(self.pi["longest_ms"], self.last["ms"])
            self._line("USB/Pi : " + describe(e))
            return
        start = (self.block_no - 1) * BLOCK
        new = {**e, "first": start + e["first"], "last": start + e.get("last", e["first"]), "block": self.block_no}
        old = self.last
        if old and old["kind"] == new["kind"] == "wrong" and new["first"] == old["last"] + 1:  # goes on over the edge of a block
            old.update(last=new["last"], samples=old["samples"] + new["samples"], bits=old["bits"] + new["bits"], zero=old["zero"] and new["zero"])
            self.pi["samples"] += new["samples"]
            self._line("USB/Pi : ... and " + describe(e) + " right after it")
            new = old
        else:
            self.pi_events += 1
            self.pi["samples"] += e["samples"] if e["kind"] == "wrong" else 0
            self.pi["jumps"] += e["kind"] == "slip"
            self.pi["losses"] += e["kind"] == "lost"
            new["when"] = f"{datetime.now():%Y-%m-%d %H:%M:%S}"
            self.last = new
            self.open.append(new)
            if len(self.details) < MAX_DETAILS:
                self.details.append(new)
            self._line("USB/Pi : " + describe(e))
            if self.noticed:
                self.noticed(new)
        new["ms"] = length_ms(new)
        self.pi["longest_ms"] = max(self.pi["longest_ms"], new["ms"])

    def _side(self, e: dict) -> str:
        """On the way out or on the way in? Both ways back are recorded together, and the optical one is longer: an
        error made while recording hits the same frames of both, one made while playing comes back later there."""
        if not self.optical or self.delay is None:
            return ""
        there = [x["first"] - e["first"] for x in self.same if abs(x["block"] - e["block"]) <= 2]
        if not there:
            return "only on the way inside the 16i16; the optical way was right"
        if any(abs(d - self.delay) <= 1 for d in there):
            return "on the way out to the 16i16 (playing)"
        return "on the way in from the 16i16 (recording)" if any(abs(d) <= 1 for d in there) else "on both ways, at different moments"

    def _explain(self, e: dict) -> None:
        e["side"] = self._side(e)
        if e["kind"] == "wrong":
            what = "silence in their place" if e["zero"] else f"sent {e['sent'][:3]}, came back {e['came'][:3]}"
            n = e["last"] - e["first"] + 1
            self._line(f"         {n} frames, {e['ms']:.2f} ms, {e['first'] / RATE:.3f} s into the recording; {what}")
        if e["side"]:
            self._line("         it happened " + e["side"])

    def flush(self, force: bool = False) -> None:
        """An ADAT error is only judged two blocks later: the same fault can show inside a moment after."""
        while self.waiting and (force or self.block_no - self.waiting[0][0] >= 2):
            number, when, e = self.waiting.popleft()
            stamp = f"[{when:%H:%M:%S}] "
            if e["kind"] == "back":
                owner, self.fault_open = self.fault_open, None
                if owner == "cable":
                    self.cable["seconds"] += e["seconds"]
                    self._line("CABLE  : " + stamp + describe(e))
                continue
            owner = "pi" if abs(self.last_inside - number) <= 2 else "cable"
            if e["kind"] == "lost":
                self.fault_open = owner
            if owner == "pi":  # already written as a USB/Pi line
                self.same.append({"block": number, "first": (number - 1) * BLOCK + e["first"]})
                continue
            c = self.cable
            c["events"] += 1
            if e["kind"] == "wrong":
                c["samples"] += e["samples"]
                c["bits"] += e["bits"]
            c["jumps"] += e["kind"] == "slip"
            c["losses"] += e["kind"] == "lost"
            self._line("CABLE  : " + stamp + describe(e))
        while self.open and (force or self.block_no - self.open[0]["block"] >= SIDE_BLOCKS):
            self._explain(self.open.popleft())

    def totals(self) -> str:
        c, p = self.cable, self.pi
        pi = f"USB/Pi errors: {self.pi_events}"
        if self.pi_events:
            pi += f" (wrong samples {p['samples']}, jumps {p['jumps']}, signal lost {p['losses']}x, stream restarts {p['restarts']}, longest {p['longest_ms']:.2f} ms)"
        if not self.optical:
            return f"checked {self.blocks * BLOCK / RATE / 3600:.2f} h | optical link not tested | {pi}"
        lost = c["seconds"] + (self.adat.lost_blocks * BLOCK / RATE if self.fault_open == "cable" else 0)
        return (
            f"checked {self.blocks * BLOCK / RATE / 3600:.2f} h | CABLE errors: {c['events']} "
            f"(wrong samples {c['samples']}, jumps {c['jumps']}, signal lost {c['losses']}x / {lost:.1f} s) | {pi}"
        )


# ---------------------------------------------------------------- the 16i16's settings
class Settings:
    def __init__(self, card: int) -> None:
        self.card = card

    def read(self) -> dict[str, dict]:
        text = subprocess.run(["amixer", "-c", str(self.card), "contents"], capture_output=True, text=True, timeout=30, check=False).stdout
        out: dict[str, dict] = {}
        cur: dict = {}
        for line in text.splitlines():
            line = line.strip()
            if m := re.match(r"numid=\d+,iface=(\w+),name='([^']+)'", line):
                cur = out[m.group(2)] = {"items": [], "value": ""}
            elif m := re.match(r"; Item #\d+ '(.*)'", line):
                cur["items"].append(m.group(1))
            elif line.startswith(": values="):
                raw = line.split("=", 1)[1]
                cur["value"] = cur["items"][int(raw)] if cur["items"] and raw.isdigit() else raw
        return out

    def write(self, now: dict[str, dict], name: str, value: str) -> None:
        # By number: "PCM 1" is also the start of "PCM 11"
        number = now[name]["items"].index(value)
        r = subprocess.run(["amixer", "-c", str(self.card), "cset", f"name='{name}'", str(number)], capture_output=True, text=True, timeout=30, check=False)
        if r.returncode:
            raise RuntimeError(f"The 16i16 did not accept {name} = {value}: {r.stderr.strip()}")

    @staticmethod
    def plan(now: dict[str, dict], inside_only: bool = False) -> dict[str, str]:
        """Which controls must change, and to what."""
        want = {"Clock Source Clock Source": "Internal"}
        if inside_only:  # nothing may reach another unit over the optical link
            want.update({n: "Off" if "Off" in c["items"] or not c["items"] else "PCM 1" for n, c in now.items() if OPTICAL.match(n)})
        for i in () if inside_only else range(1, 5):
            want[f"ADAT {i} Playback Enum"] = f"PCM {10 + i}"
            want[f"PCM {10 + i} Capture Enum"] = f"ADAT {i}"
        want["PCM 9 Capture Enum"], want["PCM 10 Capture Enum"] = "PCM 11", "PCM 12"
        missing = [n for n in want if n not in now]
        if missing:
            raise RuntimeError(f"This 16i16 does not show the control '{missing[0]}'. Is fcp-server running?")
        # The test numbers are loud noise. Every speaker and headphone output is switched off, whatever feeds it.
        want.update(silenced(now))
        return {n: v for n, v in want.items() if now[n]["value"] != v}

    def prepare(self, inside_only: bool = False) -> int:
        now = self.read()
        mode = now.get("Digital I/O Mode Capture Enum", {}).get("value")
        if mode != "ADAT" and not inside_only:
            raise RuntimeError(f"The 16i16's optical port is set to '{mode}', not ADAT. Change that first.")
        changes = self.plan(now, inside_only)
        RESTORE.write_text(json.dumps({n: now[n]["value"] for n in changes}), encoding="utf-8")
        # Speaker outputs first, and with them what goes to another unit
        for name in sorted(changes, key=lambda n: not (SPEAKER.match(n) or (inside_only and OPTICAL.match(n)))):
            self.write(now, name, changes[name])
        time.sleep(0.5)
        left = self.plan(self.read(), inside_only)
        if left:
            raise RuntimeError("The 16i16 did not keep these settings: " + ", ".join(left))
        return len(changes)

    def restore(self) -> bool:
        if not RESTORE.exists():
            return False
        now = self.read()
        # Speaker outputs last
        old = json.loads(RESTORE.read_text(encoding="utf-8"))
        for name in sorted(old, key=lambda n: bool(SPEAKER.match(n))):
            self.write(now, name, old[name])
        RESTORE.unlink()
        return True


def find_card(name: str = "16i16") -> int:
    text = Path("/proc/asound/cards").read_text()
    for line in text.splitlines():
        m = re.match(r"\s*(\d+)\s+\[.*?\]:\s*(.*)", line)
        if m and name.lower() in m.group(2).lower():
            return int(m.group(1))
    sys.exit("No Scarlett 16i16 found. Sound cards:\n" + text)


def in_use(card: int) -> bool:
    return any(p.read_text().strip() != "closed" for p in Path(f"/proc/asound/card{card}").glob("pcm*/sub*/status"))


def other_usb_running(card: int) -> list[str]:
    out = []
    for p in Path("/proc/asound").glob("card*/stream*"):
        text = p.read_text()
        if p.parent.name != f"card{card}" and "Status: Running" in text:
            out.append(text.splitlines()[0].split(" at usb")[0])
    return out


def with_a_fault(block: np.ndarray) -> np.ndarray:
    """A copy with the last bit of one sample turned, the smallest fault there is."""
    block = block.copy()
    block[BLOCK // 3, ADAT.start] ^= 1 << 8
    return block


# ---------------------------------------------------------------- sound in and out
class StreamError(Exception):
    pass


class Sound:
    """Plays the numbers without a break and returns what is recorded, block by block."""

    def __init__(self, device: str, numbers: np.ndarray) -> None:
        out = np.zeros((LENGTH, CH), dtype=np.int32)
        out[:, ADAT] = numbers << 8
        self.out = np.ascontiguousarray(out)
        self.device = device
        a = self.a = C.CDLL("libasound.so.2")
        a.snd_strerror.restype = C.c_char_p
        for f in (a.snd_pcm_writei, a.snd_pcm_readi):
            f.restype, f.argtypes = C.c_long, [C.c_void_p, C.c_void_p, C.c_ulong]
        self.play, self.cap = C.c_void_p(), C.c_void_p()
        self.stop, self.failed, self.thread = threading.Event(), "", None
        self.plant = threading.Event()  # set: the next block goes out with one wrong bit

    def _ok(self, code: int, what: str) -> int:
        if code < 0:
            raise StreamError(f"{what}: {self.a.snd_strerror(int(code)).decode()}")
        return code

    def open(self) -> None:
        a = self.a
        for handle, stream in ((self.play, 0), (self.cap, 1)):
            self._ok(a.snd_pcm_open(C.byref(handle), self.device.encode(), stream, 0), "open")
            # S32_LE, interleaved, no resampling, 0.5 s buffer
            self._ok(a.snd_pcm_set_params(handle, 10, 3, CH, RATE, 0, 500000), "setup")
        self.at = 0
        for _ in range(4):
            self._write()
        self._ok(a.snd_pcm_start(self.cap), "start recording")
        if a.snd_pcm_state(self.play) != 3:
            self._ok(a.snd_pcm_start(self.play), "start playback")
        self.thread = threading.Thread(target=self._feed, daemon=True)
        self.thread.start()

    def running_at(self) -> str:
        """What the sound driver really uses, both directions."""
        card, out = self.device.split(":")[1].split(",")[0], []
        for way, label in (("p", "out"), ("c", "in")):
            f = Path(f"/proc/asound/card{card}/pcm0{way}/sub0/hw_params")
            got = dict(x.split(": ", 1) for x in f.read_text().splitlines() if ": " in x) if f.exists() else {}
            out.append(f"{label} {got.get('rate', '?').split(' ')[0]} Hz, {got.get('channels', '?')} channels")
        return "16i16 really running at: " + "; ".join(out) + ". 96 kHz over ADAT is S/MUX, 4 channels of 24 bit."

    def _write(self) -> None:
        start, end, block = self.at, self.at + BLOCK, self.out[self.at : self.at + BLOCK]
        if self.plant.is_set():
            self.plant.clear()
            block = with_a_fault(block)
        while self.at < end:
            n = self._ok(self.a.snd_pcm_writei(self.play, block[self.at - start :].ctypes.data_as(C.c_void_p), end - self.at), "playback")
            self.at += n
        self.at %= LENGTH

    def _feed(self) -> None:
        try:
            while not self.stop.is_set():
                self._write()
        except StreamError as exc:
            self.failed = str(exc)

    def read(self) -> np.ndarray:
        block, got = np.empty((BLOCK, CH), dtype=np.int32), 0
        while got < BLOCK:
            if self.failed:
                raise StreamError(self.failed)
            got += self._ok(self.a.snd_pcm_readi(self.cap, block[got:].ctypes.data_as(C.c_void_p), BLOCK - got), "recording")
        return block

    def close(self) -> None:
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=3)
        for handle in (self.play, self.cap):
            if handle:
                self.a.snd_pcm_close(handle)
        self.play, self.cap = C.c_void_p(), C.c_void_p()


# ---------------------------------------------------------------- the test
def proof(sound, judge: Judge, stopping: threading.Event) -> bool | None:
    """Send one wrong bit on purpose: a test that does not find it cannot be trusted. None: stopped."""
    trial = Judge(np.asarray(judge.adat.n), lambda _t: None, judge.optical)
    quiet = 0
    while quiet < 4:  # both ways are followed without an error
        if stopping.is_set():
            return None
        before = (trial.pi_events, trial.cable["events"])
        trial.feed(sound.read())
        quiet = quiet + 1 if trial.ready and before == (trial.pi_events, trial.cable["events"]) else 0
        if trial.block_no > 100:
            return False
    seen = len(trial.details)
    sound.plant.set()
    for _ in range(60):  # both buffers together hold less than 2 s
        if stopping.is_set():
            return None
        trial.feed(sound.read())
        if len(trial.details) > seen and trial.block_no - trial.details[seen]["block"] >= SIDE_BLOCKS + 1:
            e = trial.details[seen]
            judge.proved = e.get("side", "")
            return e["kind"] == "wrong" and e["bits"] == 1 and (not judge.optical or "playing" in e["side"])
    return False


def run(make_sound, judge: Judge, seconds: float, log, stopping: threading.Event, clock=time.monotonic, wait=time.sleep, stop_on_loss: bool = False, prove: bool = False) -> tuple[str, str]:
    """Returns why it could not test, as (what, text), or two empty strings. ``what``: optical, inside, stream or proof."""
    end, next_line, restarts, started = clock() + seconds, clock() + 3600, 0, False
    while clock() < end and not stopping.is_set():
        sound = make_sound()
        try:
            sound.open()
            opened, searching = clock(), True
            if not started:
                log(sound.running_at())
            while clock() < end and not stopping.is_set():
                block = sound.read()
                if searching:
                    # The 16i16 is silent for about 2 s after a rate change
                    got = block >> 8
                    for p, ch in ((judge.inside, INSIDE), (judge.adat, ADAT)):
                        p.pos = None
                        p.check(got[:, ch])
                        p.lost_blocks = 0
                    if judge.ready:
                        if prove and not started:
                            found = proof(sound, judge, stopping)
                            if found is None:
                                break
                            if not found:
                                return "proof", "One wrong bit was sent on purpose, and it was not found as it should. The test cannot be trusted."
                            log("Proof: one wrong bit was sent on purpose, and it was found.")
                            prove = False
                            continue
                        if not started:
                            log(("Both ways found." if judge.optical else "Signal found.") + " Checking every sample now.")
                        started, searching = True, False
                    elif clock() - opened > 15:
                        if judge.inside.pos is None:
                            why = "inside", "The test signal did not even return inside the 16i16. This is not a cable problem."
                        else:
                            why = "optical", "No readable signal on Optical In."
                        if not started:
                            return why
                        if judge.inside.pos is None:
                            raise StreamError("no signal inside the 16i16")
                        searching, judge.fault_open = False, "cable"  # it was fine before the restart
                        judge.cable["events"] += 1
                        judge.cable["losses"] += 1
                        log("CABLE  : signal lost, and still missing after a restart")
                    continue
                judge.feed(block)
                # With another unit at the far end: never keep sending noise into a loop that is gone.
                if stop_on_loss and judge.optical and judge.adat.pos is None and judge.adat.lost_blocks >= 20:
                    log("CABLE  : no signal back for 1 s; the test stops here")
                    judge.cut = True
                    stopping.set()
                if clock() >= next_line:
                    next_line += 3600
                    log("HOURLY : " + judge.totals())
                    judge.lines_left = MAX_LINES
        except StreamError as exc:
            if not started and restarts >= 2:
                return "stream", f"The sound stream does not run ({exc})."
            restarts += 1
            if started:
                judge.pi_events += 1
                judge.pi["restarts"] += 1
                if stop_on_loss:
                    judge.cut = True
                    log(f"USB/Pi : stream stopped ({exc}); the test stops here")
                    break
            judge._line(f"USB/Pi : stream stopped ({exc}); starting it again")
            sound.close()
            judge.restart()
            wait(min(2 * restarts, 30))
        finally:
            sound.close()
    judge.flush(force=True)
    return "", ""


def grade_pi(j: Judge) -> str:
    """pass, warn or fail for USB and the Pi. One very short error an hour is worth a warning, more is a failure."""
    if not j.pi_events:
        return "pass"
    p, hours = j.pi, j.blocks * BLOCK / RATE / 3600
    short = not (p["jumps"] or p["losses"] or p["restarts"]) and p["longest_ms"] <= SHORT_MS
    return "warn" if short and j.pi_events <= max(1.0, hours) else "fail"


def grade(j: Judge) -> str:
    return "fail" if j.cable["events"] else grade_pi(j)


def verdict(j: Judge) -> str:
    hours = j.blocks * BLOCK / RATE / 3600
    n = j.pi_events
    pi = f"{n} error{'s' if n != 1 else ''} on USB or the Pi, the longest {j.pi['longest_ms']:.2f} ms"
    word = {"pass": "PASS.", "warn": "WARNING.", "fail": "FAIL."}[grade(j)]
    if j.cable["events"]:
        return f"RESULT: {word} {j.cable['events']} errors on the optical link in {hours:.2f} hours" + (f", and {pi}." if n else ".")
    if n:
        return f"RESULT: {word} {pi[0].upper() + pi[1:]}, in {hours:.2f} hours." + (" The optical link had no errors." if j.optical else "")
    return f"RESULT: {word} {hours:.2f} hours without a single wrong sample."


def kernel_said(since: float, text: str | None = None) -> str:
    """What the kernel wrote since ``since`` (seconds after the start of the system)."""
    if text is None:
        try:
            res = subprocess.run(["dmesg"], capture_output=True, text=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return "the kernel's messages could not be read"
        if res.returncode:
            return "the kernel's messages could not be read"
        text = res.stdout
    new = [m[2] for line in text.splitlines() if (m := re.match(r"\[\s*(\d+\.\d+)\]\s*(.*)", line)) and float(m[1]) >= since]
    return f"kernel: {' / '.join(new[-3:])[:400]}" if new else "no message from the kernel"


def look_around(log, max_looks: int = 20):
    """For each new USB/Pi error: what the Pi knows about that moment. In a thread, so that the sound goes on."""
    left = [max_looks]

    def look(error: dict) -> None:
        if left[0] <= 0:
            return
        left[0] -= 1
        at = time.clock_gettime(time.CLOCK_MONOTONIC) - 3

        def later() -> None:
            time.sleep(1.0)
            error["around"] = f"{kernel_said(at)}; load {os.getloadavg()[0]:.1f}"
            log(f"         at that moment ({error['when'][11:]}): {error['around']}")

        threading.Thread(target=later, daemon=True).start()

    return look


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--hours", type=float, default=10.0, help="how long to test (default: 10)")
    p.add_argument("--check", action="store_true", help="30 seconds only, to see that the cabling works")
    p.add_argument("--restore", action="store_true", help="only put the 16i16's settings back")
    p.add_argument("--seconds", type=int, help="how long to test, in seconds (instead of --hours)")
    p.add_argument("--state-dir", type=Path, default=HERE, help="where the results and the saved settings go")
    p.add_argument("--stop-on-loss", action="store_true", help="stop for good if the signal is lost (another unit is at the far end)")
    p.add_argument("--inside-only", action="store_true", help="only USB and the Pi, without the optical link; no cable needed")
    args = p.parse_args()
    global RESTORE
    RESTORE = args.state_dir / RESTORE.name
    card = find_card()
    settings = Settings(card)
    if args.restore:
        print("Settings are back." if settings.restore() else "Nothing to put back.")
        return 0
    if in_use(card):
        print("The 16i16 is in use by another program (Hydra's output or line input?). Nothing was changed.")
        return 2

    path = args.state_dir / f"adat_test_{datetime.now():%Y-%m-%d_%H%M}.txt"
    file = path.open("a", encoding="utf-8")
    path.chmod(0o644)

    writing = threading.Lock()

    def log(text: str) -> None:
        line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {text}"
        with writing:
            if file.closed:
                return
            print(line, flush=True)
            file.write(line + "\n")
            file.flush()
            os.fsync(file.fileno())

    stopping, asked = threading.Event(), threading.Event()

    def stop(*_args) -> None:
        asked.set()
        stopping.set()

    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, stop)
    try:
        os.nice(-10)
    except OSError:
        pass

    seconds = 30 if args.check else args.seconds or args.hours * 3600
    how_long = "30 seconds" if args.check else f"{args.seconds} seconds" if args.seconds else f"{args.hours:g} hours"
    if args.inside_only:
        log(f"USB test inside the 16i16 on card {card}, 24 bit / 96 kHz, no cable, {how_long}")
    else:
        log(f"ADAT loop test: 16i16 on card {card}, 24 bit / 96 kHz (S/MUX), all 4 channels, {how_long}")
    log(f"Results file: {path}")
    if others := other_usb_running(card):
        log("NOTE: another USB sound card is running (" + ", ".join(others) + "). That can cause USB errors on a Pi 5; stop it if you can.")
    judge = Judge(make_numbers(), log, optical=not args.inside_only, noticed=look_around(log))
    code, data = 0, {"file": str(path), "optical": judge.optical}
    try:
        if settings.restore():
            log("An earlier test was cut short; its settings are back.")
        log(f"16i16 routing set for the test ({settings.prepare(args.inside_only)} changes).")
        what, problem = run(lambda: Sound(f"hw:{card},0", judge.adat.n), judge, seconds, log, stopping, stop_on_loss=args.stop_on_loss, prove=True)
        if problem or not judge.blocks:
            data["why"] = what or "stopped"
            log("NOT TESTED: " + (problem or "It was stopped before the first sample was checked."))
            if what == "optical":
                clock = settings.read().get("ADAT Validity", {}).get("value", "unknown")
                log(f"Check that the cable goes from Optical OUT to Optical IN, that both plugs click in, and that red light comes out of the far end. (ADAT Validity: {clock})")
            code = 2
        else:
            log("TOTAL  : " + judge.totals())
            if stopping.is_set():
                log("Stopped early.")
            log(verdict(judge))
            code = {"pass": 0, "fail": 1, "warn": 3}[grade(judge)]
            data |= {"grade": grade(judge), "usb": grade_pi(judge), "cable": "fail" if judge.cable["events"] else "pass"}
    except Exception as exc:
        log(f"STOPPED: {exc}")
        code, data["why"] = 2, "error"
    finally:
        try:
            if settings.restore():
                log("The 16i16's settings are back.")
        except Exception as exc:
            log(f"The 16i16's settings could not be put back ({exc}). Run this script again with --restore.")
        data |= {
            "hours": judge.blocks * BLOCK / RATE / 3600, "stopped": asked.is_set(), "cut": judge.cut, "totals": judge.totals(),
            "usb_errors": judge.pi_events, **{f"usb_{k}": v for k, v in judge.pi.items()}, "cable_errors": judge.cable, "details": [dict(d) for d in judge.details],  # a copy: the last one may still be completed
        }  # fmt: skip
        with writing:
            print("DATA " + json.dumps(data), flush=True)  # for Hydra Sound
            file.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
