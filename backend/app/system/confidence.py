"""Confidence tests between the cluster Leader and one Follower.

* ``ptp``: compares this unit's PTP clock with a follower or DBA slave (app.system.ptp_test).
* ``aes67``: the Leader sends a multicast RTP stream like the one for the rear box (96 kHz / 24-bit / 1 ms, with
  the same priority mark), the Follower sends every packet back on a second group, the Leader counts losses and late
  packets and times the round trip. It tests the network only and leaves the audio alone.
* ``adat``: needs Optical Out -> Optical In in both directions between two Scarlett interfaces. The
  Follower passes ADAT in to ADAT out; the Leader runs ``scripts/adat_loopback_test.py``. Both stop
  playing for the test and put routing, line input and profile back. No setting is changed.
* ``usb``: the same script on one unit without the optical link (``--inside-only``): USB and the Pi, no cable.
* ``stress``: the tests above that need no cable of their own, all at once. Also does ``usb`` when the optical link
  is not there. A part that could not run is "not tested" (``skip``), never passed.
* ``dsp``: the Audio Path Check. Test signals through this box's own CamillaDSP settings into memory, no sound
  (app.system.dsp_check). Runs on this unit, or on another one that is asked to.
* ``loop``: the tests with a 16i16 on this unit that the user picked, some of them through a cable
  (app.system.loop_tests). All outputs of the 16i16 are off for as long as they run.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import re
import socket
import struct
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
from app.audio import equipment, interface_watch
from app.system import dsp_job, fir_stress, loop_tests, loop_unit, ptp_test
from app.system.safe_file import read_dict, set_aside, write_safely

logger = logging.getLogger(__name__)

DURATIONS = (30, 300, 3600)
USB_DURATIONS = (300, 3600, 28800)
OUT_GROUP, BACK_GROUP, PORT = "239.69.10.250", "239.69.10.251", 5362
PTIME_S = 0.001
RATE_KHZ = 96
PAYLOAD = RATE_KHZ * 2 * 3  # 1 ms of 96 kHz stereo L24, as the rear box gets it
DSCP = 34  # the mark that Hydra's own AES67 sender uses, unless the PTP settings say otherwise
LATE_MS = 32.0  # the rear box keeps this much sound in hand: what comes later is missed
LATE_SHARE = 1e-4  # more late packets than this is a failure, fewer a warning
STALL_MS = 20.0  # this far behind its schedule, the sender counts as held up
SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "adat_loopback_test.py"
FOLLOWER_RESTORE = equipment.FOLLOWER_RESTORE
# The Leader stops its (full-scale) test signal 1 s after the loop is gone. Speaker outputs only come
# back after this, unless the Leader itself said that it has stopped.
LEADER_STOPS_S = 3.0
RESULTS_FILE = "confidence_results.json"  # the latest results, oldest first
KEEP_RESULTS = 20
RUNS_FOLDER = "confidence_runs"  # every stress and USB test in full, with all numbers
KEEP_RUNS = 50
HOLD_FILE = "confidence_hold.json"  # what was playing, kept on disk until it is back
LEADER_RESTORE = "adat_test_restore.json"  # written by the script


# ---------------------------------------------------------------- network loop
def _join(group: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 21)
    sock.bind((group, port))
    mreq = struct.pack("4s4s", socket.inet_aton(group), socket.inet_aton("0.0.0.0"))
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    sock.settimeout(0.2)
    return sock


def _sender(dscp: int = DSCP) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, dscp << 2)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    return sock


class Echo:
    """Follower side: send back whatever arrives on the test group, for a limited time."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, seconds: float) -> None:
        self.stop()
        receive, send = _join(OUT_GROUP, PORT), _sender()
        self._stop = stop = threading.Event()

        def loop() -> None:
            end = time.monotonic() + seconds
            try:
                while not stop.is_set() and time.monotonic() < end:
                    try:
                        send.sendto(receive.recv(2048), (BACK_GROUP, PORT))
                    except TimeoutError:
                        continue
                    except OSError:
                        break
            finally:
                receive.close()
                send.close()

        self._thread = threading.Thread(target=loop, daemon=True, name="confidence-echo")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        self._thread = None


def _pattern(n: int) -> bytes:
    return bytes((n * 7 + i * 13) & 0xFF for i in range(PAYLOAD - 12))


_PATTERNS = [_pattern(n) for n in range(256)]


def packet(seq: int, now_ns: int) -> bytes:
    """RTP header, then our full sequence number, send time and a known pattern."""
    rtp = struct.pack("!BBHII", 0x80, 96, seq & 0xFFFF, (seq * RATE_KHZ) & 0xFFFFFFFF, 0x48594452)
    return rtp + struct.pack("!IQ", seq, now_ns) + _PATTERNS[seq % 256]


class LoopStats:
    def __init__(self, expected: int) -> None:
        self.seen = bytearray(expected + 1)
        self.sent = self.received = self.duplicates = self.reordered = self.damaged = 0
        self.highest = -1
        self.hist = [0] * 10001  # round trip in 0.1 ms steps, last bucket = 1 s or more
        self.max_ms = 0.0
        self.late = 0
        self.stalls, self.stall_ms = 0, 0.0  # the sender on this box, not the network

    def feed(self, data: bytes, now_ns: int) -> None:
        if len(data) != 12 + PAYLOAD:
            self.damaged += 1
            return
        seq, sent_ns = struct.unpack_from("!IQ", data, 12)
        if seq >= len(self.seen) or data[24:] != _PATTERNS[seq % 256]:
            self.damaged += 1
            return
        if self.seen[seq]:
            self.duplicates += 1
            return
        self.seen[seq] = 1
        self.received += 1
        if seq < self.highest:
            self.reordered += 1
        self.highest = max(self.highest, seq)
        ms = max(0.0, (now_ns - sent_ns) / 1e6)
        self.max_ms = max(self.max_ms, ms)
        self.late += ms > LATE_MS
        self.hist[min(int(ms * 10), 10000)] += 1

    def percentile(self, p: float) -> float:
        target, total = self.received * p, 0
        for i, n in enumerate(self.hist):
            total += n
            if total >= target and total:
                return (i + 1) / 10
        return 0.0

    @property
    def lost(self) -> int:
        return max(0, self.sent - self.received)

    def line(self) -> str:
        return (
            f"sent {self.sent}, back {self.received}, lost {self.lost}, damaged {self.damaged}, "
            f"out of order {self.reordered}, duplicates {self.duplicates} | round trip: half under "
            f"{self.percentile(0.5):.1f} ms, 99.9% under {self.percentile(0.999):.1f} ms, worst {self.max_ms:.1f} ms, "
            f"{self.late} later than {LATE_MS:.0f} ms | sender held up {self.stalls} times, longest {self.stall_ms:.0f} ms"
        )

    def grade(self) -> tuple[str, str]:
        if not self.received:
            return "fail", "Nothing came back. Check that the switches pass multicast between the two units."
        if self.lost or self.damaged:
            return "fail", f"FAIL: {self.lost} packets lost and {self.damaged} damaged out of {self.sent}."
        late = f"{self.late} of {self.sent} packets came back later than {LATE_MS:.0f} ms (worst {self.max_ms:.0f} ms), too late for the rear box"
        if self.late > self.sent * LATE_SHARE:
            return "fail", f"FAIL: {late}."
        found = [late] if self.late else []
        if self.stall_ms > LATE_MS:
            found.append(f"this unit's test sender was held up {self.stalls} times, the longest {self.stall_ms:.0f} ms")
        if found:
            return "warn", f"WARNING: no packet was lost, but {'; '.join(found)}."
        return "pass", f"PASS: all {self.sent} packets came back intact and in time, the slowest after {self.max_ms:.1f} ms."

    def verdict(self) -> tuple[bool, str]:
        grade, text = self.grade()
        return grade != "fail", text

    def numbers(self) -> dict:
        return {
            "sent": self.sent, "received": self.received, "lost": self.lost, "damaged": self.damaged, "late": self.late, "reordered": self.reordered,
            "duplicates": self.duplicates, "median_ms": self.percentile(0.5), "p999_ms": self.percentile(0.999), "worst_ms": round(self.max_ms, 1),
            "sender_stalls": self.stalls, "sender_longest_ms": round(self.stall_ms, 1),
        }  # fmt: skip


# Sent wrong on purpose before a stress test, by packet number: the same counting must find them.
FAULTS = {50: "missing", 100: "damaged", 150: "late"}


def faults_found(stats: LoopStats) -> str:
    """"" when all planned faults were seen, else which were not."""
    missed = [name for name, ok in (("a missing", stats.lost >= 2), ("a damaged", stats.damaged >= 1), ("a late", stats.late >= 1)) if not ok]
    return " and ".join(missed)


def run_loop(stats: LoopStats, seconds: float, stop: threading.Event, dscp: int = DSCP, faults: dict[int, str] | None = None) -> None:
    """Send one packet per millisecond and collect what returns (two threads, blocking). ``faults``: packets to get wrong."""
    receive, send = _join(BACK_GROUP, PORT), _sender(dscp)
    done = threading.Event()

    def collect() -> None:
        while not done.is_set():
            try:
                data = receive.recv(2048)
            except TimeoutError:
                continue
            except OSError:
                break
            stats.feed(data, time.monotonic_ns())

    reader = threading.Thread(target=collect, daemon=True, name="confidence-rx")
    reader.start()
    try:
        due, total, held = time.monotonic(), len(stats.seen) - 1, False
        while stats.sent < total and not stop.is_set():
            data, fault = packet(stats.sent, time.monotonic_ns()), (faults or {}).get(stats.sent)
            if fault == "damaged":
                data = data[:-1] + bytes([data[-1] ^ 1])
            elif fault == "late":  # says that it was sent long ago
                data = packet(stats.sent, time.monotonic_ns() - int(3 * LATE_MS * 1e6))
            if fault != "missing":
                send.sendto(data, (OUT_GROUP, PORT))
            stats.sent += 1
            due += PTIME_S
            wait = due - time.monotonic()
            behind = -wait * 1000
            if behind > STALL_MS:
                stats.stalls += not held  # catching up is still the same one
                stats.stall_ms = max(stats.stall_ms, behind)
            held = behind > STALL_MS or (held and behind > 1.0)
            if wait > 0:
                time.sleep(wait)
            elif wait < -0.1:
                due = time.monotonic()  # this box stalled: do not send a burst
        time.sleep(0.5)  # the last packets on their way back
    finally:
        done.set()
        reader.join(timeout=2)
        receive.close()
        send.close()


# ---------------------------------------------------------------- audio: hold and give back
class AudioHold:
    """Stops playback for a test and puts it back. Settings are not touched."""

    def __init__(self, state, what: str = "a confidence test", lock: str = "") -> None:
        self.state = state
        self.what = what
        self.lock = lock  # not only stopped once: nothing may start again until the release. The text says why.
        self.held = False

    def file(self) -> Path:
        return self.state.config_store.path.parent / HOLD_FILE

    def _request(self):
        return SimpleNamespace(app=SimpleNamespace(state=self.state))

    async def hold(self, follower_url: str = "") -> None:
        from app.api import routes
        from app.audio.profile_switch import followers_left_alone

        cfg = self.state.config_store.get()
        line = self.state.orchestrator.renderers.get("usb_input")
        line_on = bool(line is not None and getattr(line, "active_routing", False))
        # On disk before anything changes, for a crash or power cut. An older file that was never
        # put back holds the good state, so it is not overwritten.
        if read_dict(self.file()) is None:
            profile = cfg.profiles.active_id if cfg.profiles.enabled else ""
            write_safely(self.file(), json.dumps({"line_on": line_on, "profile": profile, "follower_url": follower_url}))
        self.held = True
        if line_on:
            with followers_left_alone(self.state):
                await routes.toggle_usb_input_routing(routes.USBInputToggleRequest(active=False), self._request())
        if self.lock:
            self.state.orchestrator.locked_by = self.lock
            routes._stop_test_tone(self.state)
        await asyncio.to_thread(self.state.orchestrator.stop_all)

    async def put_back(self) -> None:
        """Line input and profile as the file says; the file goes once they are back."""
        from app.api import routes
        from app.audio.profile_switch import followers_left_alone

        saved = read_dict(self.file())
        if saved is None:
            set_aside(self.file())
            return
        if saved.get("line_on"):
            with followers_left_alone(self.state):
                await routes.toggle_usb_input_routing(routes.USBInputToggleRequest(active=True), self._request())
        if saved.get("profile") and self.state.config_store.get().profiles.active_id != saved["profile"]:
            await self.state.profile_switcher.activate(saved["profile"], f"after {self.what}")
        self.file().unlink()

    async def release(self) -> None:
        if not self.held:
            return
        from app.main import sync_multichannel_runtime

        self.held = False
        if self.lock:
            self.state.orchestrator.locked_by = ""
        try:
            cfg = self.state.config_store.get()
            self.state.orchestrator.start_enabled_renderers(cfg)
            await self.state.volume_controller.apply(cfg.audio, cfg.volume, notify_client=False)
            if cfg.multichannel.enabled:
                await sync_multichannel_runtime(self.state, cfg)
            await self.put_back()
            logger.info("Playback is back after %s", self.what)
        except Exception:
            logger.exception("Playback could not be restarted after %s; restart Hydra Sound", self.what)


# ---------------------------------------------------------------- ADAT
def _adat_script():
    spec = importlib.util.spec_from_file_location("hydra_adat_loopback", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def adat_ready(cards: Path = Path("/proc/asound/cards")) -> dict:
    """Can this unit take part in an ADAT loop? ``{ok, card, reason}``."""
    try:
        text = cards.read_text(encoding="utf-8")
    except OSError:
        return {"ok": False, "card": None, "reason": "No sound cards can be read on this unit."}
    m = re.search(r"^\s*(\d+)\s+\[.*?\]:.*16i16", text, re.MULTILINE)
    if not m:
        return {"ok": False, "card": None, "reason": "No Scarlett 16i16 (4th Gen) is connected to this unit."}
    card = int(m.group(1))
    now = _adat_script().Settings(card).read()
    mode = now.get("Digital I/O Mode Capture Enum", {}).get("value")
    if mode != "ADAT":
        return {"ok": False, "card": card, "reason": f"The 16i16's optical port is set to '{mode or 'unknown'}', not ADAT."}
    return {"ok": True, "card": card, "reason": ""}


def echo_plan(now: dict[str, dict]) -> dict[str, str]:
    """Follower routing: ADAT in 1-4 straight to ADAT out 1-4, clock from ADAT, every speaker output off."""
    want = {"Clock Source Clock Source": "ADAT"}
    want.update({f"ADAT {i} Playback Enum": f"ADAT {i}" for i in range(1, 5)})
    missing = [n for n in want if n not in now]
    if missing:
        raise RuntimeError(f"This 16i16 does not show the control '{missing[0]}'.")
    want.update(_adat_script().silenced(now))  # this unit plays only zeros during the test
    return {n: v for n, v in want.items() if now[n]["value"] != v}


class AdatEcho:
    """Follower side of the ADAT loop. Gives everything back by itself when the time is up."""

    def __init__(self, state) -> None:
        self.state = state
        self.hold = AudioHold(state)
        self._stream: asyncio.subprocess.Process | None = None
        self._timer: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    def _restore_file(self) -> Path:
        return self.state.config_store.path.parent / FOLLOWER_RESTORE

    async def start(self, seconds: float) -> str:
        """Returns why it cannot, or an empty string."""
        await self.stop()
        ready = await asyncio.to_thread(adat_ready)
        if not ready["ok"]:
            return ready["reason"]
        async with self._lock:
            try:
                await self.hold.hold()
                async with equipment.MONITOR.lock:
                    await asyncio.to_thread(self._route, ready["card"])
                # An open stream keeps the 16i16 at 96 kHz; it plays silence to nowhere.
                self._stream = await asyncio.create_subprocess_exec(
                    "aplay", "-q", "-D", f"hw:{ready['card']},0", "-f", "S32_LE", "-r", "96000", "-c", "14", "/dev/zero"
                )
                await asyncio.sleep(1.0)
                if self._stream.returncode is not None:
                    raise RuntimeError("The 16i16 could not be opened at 96 kHz.")
            except Exception as exc:
                await self._give_back()
                logger.warning("Confidence test: the ADAT loop could not start: %s", exc)
                return str(exc)
        self._timer = asyncio.create_task(self._expire(seconds))
        logger.info("Confidence test: passing ADAT in to ADAT out for the Leader (%.0f s)", seconds)
        return ""

    def _route(self, card: int) -> None:
        if self._restore_file().is_file():
            raise RuntimeError("The routing from an earlier test is not back yet. Restart Hydra Sound on this unit.")
        script = _adat_script()
        settings = script.Settings(card)
        now = settings.read()
        changes = echo_plan(now)
        self._restore_file().write_text(json.dumps({n: now[n]["value"] for n in changes}), encoding="utf-8")
        for name in sorted(changes, key=lambda n: not script.SPEAKER.match(n)):  # speakers first
            settings.write(now, name, changes[name])

    def restore_routing(self, wait_s: float = LEADER_STOPS_S) -> bool:
        """Everything but the speaker outputs, which ends the loop; ``wait_s`` later the speakers."""
        path = self._restore_file()
        if not path.is_file():
            return False
        saved = json.loads(path.read_text(encoding="utf-8"))
        script = _adat_script()
        settings = script.Settings(script.find_card())
        now = settings.read()
        speakers = [n for n in saved if script.SPEAKER.match(n)]
        for name in saved:
            if name not in speakers:
                settings.write(now, name, saved[name])
        if speakers and wait_s:
            time.sleep(wait_s)
        for name in speakers:
            settings.write(now, name, saved[name])
        path.unlink()
        return True

    async def _expire(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        self._timer = None
        await self.stop()

    async def _give_back(self, wait_s: float = LEADER_STOPS_S) -> None:
        if self._stream and self._stream.returncode is None:
            self._stream.terminate()
            await self._stream.wait()
        self._stream = None
        try:
            async with equipment.MONITOR.lock:
                await asyncio.to_thread(self.restore_routing, wait_s)
        except Exception as exc:
            logger.error("Confidence test: the 16i16 routing could not be put back: %s", exc)
        await self.hold.release()

    async def stop(self, leader_done: bool = False) -> None:
        """``leader_done``: the Leader asked for it, after its signal ended."""
        timer, self._timer = self._timer, None
        if timer and timer is not asyncio.current_task():
            timer.cancel()
        async with self._lock:
            await self._give_back(0.0 if leader_done else LEADER_STOPS_S)


# ---------------------------------------------------------------- after a crash or power cut
def _restore_leader(path: Path) -> None:
    script = _adat_script()
    script.RESTORE = path
    script.Settings(script.find_card()).restore()


async def recover(state, tries: int = 40, pause: float = 3.0) -> None:
    """At startup: put back whatever an interrupted ADAT test left. Retries while the 16i16 comes up."""
    folder = state.config_store.path.parent
    leader, follower, held = folder / LEADER_RESTORE, folder / FOLLOWER_RESTORE, AudioHold(state)
    loop = folder / loop_unit.RESTORE
    if not (loop.is_file() or leader.is_file() or follower.is_file() or held.file().is_file()):
        return
    logger.warning("A test was interrupted; putting your setup back")
    for attempt in range(tries):
        await asyncio.sleep(pause)
        try:
            if loop.is_file():
                card = await asyncio.to_thread(equipment.find_card)
                if card is None:
                    raise RuntimeError("the 16i16 is not connected")
                async with equipment.MONITOR.lock:
                    wrong = await asyncio.to_thread(loop_unit.put_back, card, loop)
                if wrong:
                    raise RuntimeError(f"these did not come back: {', '.join(wrong[:3])}")
            if leader.is_file():
                await asyncio.to_thread(_restore_leader, leader)
            if follower.is_file():
                async with equipment.MONITOR.lock:
                    await asyncio.to_thread(AdatEcho(state).restore_routing)
            if held.file().is_file():
                url = (read_dict(held.file()) or {}).get("follower_url")
                if url:  # best effort: it also lets go by itself
                    try:
                        async with httpx.AsyncClient(timeout=5.0) as client:
                            await client.delete(url)
                    except httpx.HTTPError:
                        pass
                await held.put_back()
            logger.info("Confidence test: routing, line input and profile are back")
            return
        except (Exception, SystemExit) as exc:  # find_card() exits while the card is not there yet
            logger.log(logging.WARNING if attempt % 10 == 0 else logging.DEBUG, "Confidence test: not restored yet: %s", exc)
    logger.error("Confidence test: your setup could not be put back. Check the 16i16, then restart Hydra Sound.")


# ---------------------------------------------------------------- results
def keep_run(folder: Path, result: dict) -> None:
    """One file per run with every number, to compare later runs with."""
    runs = folder / RUNS_FOLDER
    runs.mkdir(exist_ok=True)
    stamp = re.sub(r"[^0-9T]", "", result["when"][:19]).replace("T", "_")
    write_safely(runs / f"{result['test']}_{stamp}.json", json.dumps(result, indent=1))
    for old in sorted(runs.glob("*.json"), key=lambda f: f.name.split("_", 1)[1])[:-KEEP_RUNS]:
        old.unlink(missing_ok=True)


def length(seconds: float) -> str:
    """For people: 45 seconds, 12 minutes, 1 hour."""
    n, unit = (round(seconds), "second") if seconds < 60 else (int(seconds // 60), "minute") if seconds < 3600 else (round(seconds / 3600, 1), "hour")
    return f"{n:g} {unit}{'' if n == 1 else 's'}"


def load_results(folder: Path) -> list[dict]:
    try:
        data = json.loads((folder / RESULTS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def result_lines(folder: Path) -> list[str]:
    """The section for the downloaded log."""
    results = load_results(folder)
    lines = [f"# Confidence tests (last {KEEP_RESULTS} kept, newest first)"]
    if not results:
        return [*lines, "#   none run yet"]
    for r in reversed(results):
        lines.append(f"#   {r.get('when')}  {r.get('test')}  with {r.get('follower')}, {r.get('seconds')} s: {r.get('summary')}")
        part = ""
        for c in r.get("checks") or []:
            if c.get("part", "") != part:
                part = c.get("part", "")
                lines.append(f"#     {part}")
            word = {"skip": "NOT TESTED", "stop": "STOPPED"}.get(c.get("grade"), str(c.get("grade", "")).upper())
            lines.append(f"#       {word:4}  {c.get('name')}: {c.get('text')}")
            if c.get("detail"):
                lines.append(f"#             {c['detail']}")
        if r.get("counts"):
            lines.append(f"#       {r['counts']}")
    return lines


# ---------------------------------------------------------------- the Leader's test runner
class ConfidenceRunner:
    def __init__(self, state) -> None:
        self.state = state
        self._task: asyncio.Task | None = None
        self._stop = threading.Event()
        self._proc: asyncio.subprocess.Process | None = None
        self._started = 0.0
        self.lines: deque[str] = deque(maxlen=60)
        self.info: dict = {"test": "", "follower": "", "seconds": 0, "message": "", "result": None, "progress": 0.0}
        self._answer = ""
        self._muted: list[str] = []  # the outputs that are off for the loop tests now

    @property
    def has_16i16(self) -> bool:
        """A test owns the 16i16's routing, or is about to: nothing else may put it right now."""
        return self.running and self.info["test"] in ("adat", "usb", "stress")

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def view(self) -> dict:
        elapsed = min(time.monotonic() - self._started, self.info["seconds"]) if self.running else 0
        result = self.info["result"]
        if result is None and not self.running:
            result = next(reversed(load_results(self.state.config_store.path.parent)), None)
        return {**self.info, "result": result, "running": self.running, "elapsed": int(elapsed), "ask": self.info.get("ask"), "muted": self._muted if self.running else [], "lines": list(self.lines)}

    def _say(self, text: str, level: int = logging.INFO) -> None:
        self.info["message"] = text
        self.lines.append(f"{datetime.now().astimezone():%H:%M:%S}  {text}")
        logger.log(level, "Confidence test (%s, %s): %s", self.info["test"], self.info["follower"], text)

    def _finish(self, ok: bool, summary: str, counts: str = "", **more) -> None:
        version = str((getattr(self.state, "cluster_version_info", None) or {}).get("app_version") or "")
        result = {
            "ok": ok, "version": version, "summary": summary, "counts": counts, "test": self.info["test"], "follower": self.info["follower"],
            "seconds": self.info["seconds"], "when": datetime.now().astimezone().isoformat(timespec="seconds"),
            **more,
        }  # fmt: skip
        self.info["result"] = result
        self._say(summary, logging.INFO if ok else logging.WARNING)
        try:
            folder = self.state.config_store.path.parent
            kept = [*load_results(folder), result][-KEEP_RESULTS:]
            (folder / RESULTS_FILE).write_text(json.dumps(kept), encoding="utf-8")
            if self.info["test"] in ("stress", "usb"):
                keep_run(folder, result)
        except OSError as exc:
            logger.warning("Confidence test: the result could not be saved: %s", exc)

    def start(self, test: str, follower, seconds: int, tests: list[str] | None = None) -> None:
        """``follower``: anything with ``name``, ``ip`` and ``port``. ``tests``: what was picked for ``loop``."""
        if self.running:
            raise RuntimeError("A confidence test is already running.")
        measure = getattr(self.state, "measure_session", None)
        if test in ("adat", "usb", "dsp", "loop", "latency", "fir", "stress") and measure is not None and measure.hold is not None:
            raise RuntimeError("Subwoofer Tuning is open. Press Resume music there first.")
        self._stop = threading.Event()
        self._started = time.monotonic()
        self.lines.clear()
        self.info = {"test": test, "follower": follower.name or follower.ip, "seconds": seconds, "message": "", "result": None, "progress": 0.0}
        self._answer = ""
        run = {
            "aes67": self._network,
            "adat": self._adat,
            "usb": self._usb,
            "ptp": self._ptp,
            "dsp": self._dsp,
            "loop": lambda _u, _s: self._loop(tests or []),
            "latency": lambda _u, _s: self._latency(tests or []),
            "fir": self._fir,
            "stress": self._stress,
        }[test]
        base = f"http://{follower.ip}:{follower.port}"
        url = {"ptp": base, "dsp": f"{base}/api/confidence/peer/dsp" if follower.ip else "", "fir": "", "usb": "", "stress": base if follower.ip else ""}.get(test, f"{base}/api/confidence/follower")
        self._task = asyncio.create_task(self._guard(run, url, seconds))

    async def _guard(self, run, url: str, seconds: int) -> None:
        self._say(f"Starting, {seconds} seconds" if seconds else "Starting")
        try:
            await run(url, seconds)
        except Exception as exc:
            logger.exception("Confidence test failed")
            self._finish(False, f"The test could not run: {exc or type(exc).__name__}")

    async def stop(self) -> None:
        self._stop.set()
        if self._proc and self._proc.returncode is None:
            self._proc.terminate()  # the script puts its routing back and reports
        if self._task:
            await asyncio.wait([self._task], timeout=20)

    async def _ask(self, method: str, url: str, **kwargs) -> dict | None:
        async with httpx.AsyncClient(timeout=15.0) as client:
            res = await client.request(method, url, **kwargs)
        if res.status_code == 404:
            raise RuntimeError("The follower's Hydra Sound is too old for this test. Update it first.")
        if res.status_code != 200:
            detail = res.json().get("detail") if "json" in res.headers.get("content-type", "") else res.text[:120]
            raise RuntimeError(f"Follower: {detail}")
        return res.json() if "json" in res.headers.get("content-type", "") else None

    async def _release_follower(self, url: str) -> None:
        try:
            await self._ask("DELETE", url)
        except Exception as exc:
            self._say(f"The follower could not be told to stop ({exc}); it stops by itself.", logging.WARNING)

    async def _follower_ready(self, url: str) -> None:
        """Say what the follower sees wrong on its side. Never stops a test by itself."""
        try:
            info = await self._ask("GET", f"{url}/ready")
        except Exception:
            self._say("The follower could not report its readiness; is it on an older version?", logging.WARNING)
            return
        if not info:
            return
        mine = str((getattr(self.state, "cluster_version_info", None) or {}).get("app_version") or "")
        if info.get("version") and mine and info["version"] != mine:
            self._say(f"Versions differ: this unit {mine}, follower {info['version']}.", logging.WARNING)
        for problem in info.get("problems") or []:
            self._say(f"Follower: {problem}", logging.WARNING)

    async def _network(self, url: str, seconds: int) -> None:
        await self._follower_ready(url)
        await self._ask("POST", f"{url}/echo", json={"seconds": seconds})
        stats = LoopStats(int(seconds / PTIME_S))
        worker = asyncio.create_task(asyncio.to_thread(run_loop, stats, seconds, self._stop, self._dscp()))
        try:
            self._say("Sending packets; playback is not touched")
            every, last = (10 if seconds <= 30 else 60), time.monotonic()
            while not worker.done():
                await asyncio.wait([worker], timeout=1)
                if time.monotonic() - last >= every and not worker.done():
                    last = time.monotonic()
                    self._say(stats.line())
            await worker
        finally:
            stopped = self._stop.is_set()
            self._stop.set()
            await self._release_follower(f"{url}/echo")
        self._say(stats.line())
        grade, summary = stats.grade()
        self._finish(grade != "fail", ("Stopped early. " if stopped else "") + summary, stats.line(), grade="stop" if stopped and grade != "fail" else grade, numbers=stats.numbers())

    def _dscp(self) -> int:
        return self.state.config_store.get().ptp.dscp_general

    async def _adat(self, url: str, seconds: int) -> None:
        local = await asyncio.to_thread(adat_ready)
        if not local["ok"]:
            raise RuntimeError(f"This unit: {local['reason']}")
        hold = AudioHold(self.state)
        try:
            # Ask first: if the follower cannot, nothing is interrupted.
            await self._ask("GET", f"{url}/adat")
            await self._follower_ready(url)
            # This unit before the follower: stopping line input can change the profile on both.
            await hold.hold(f"{url}/adat")
            await self._ask("POST", f"{url}/adat", json={"seconds": seconds + 90})
            self._say("Playback stopped on both units")
            got = await self._sound_loop(seconds, "--stop-on-loss", tell=self._say)
        finally:
            await self._release_follower(f"{url}/adat")
            await hold.release()
        self._sound_result(got, "The ADAT test ended without a result; see the log.")

    async def _usb(self, _url: str, seconds: int) -> None:
        """USB and the Pi, sample by sample, on the way inside the 16i16. No cable, no follower."""
        local = await asyncio.to_thread(adat_ready)
        if local["card"] is None:
            raise RuntimeError(f"This unit: {local['reason']}")
        hold = AudioHold(self.state, "the USB test")
        try:
            await hold.hold()
            self._say("Playback stopped; all outputs of the 16i16 and its optical output are off")
            got = await self._sound_loop(seconds, "--inside-only", tell=self._say)
        finally:
            await hold.release()
        self._sound_result(got, "The USB test ended without a result; see the log.")

    def _sound_result(self, got: dict, nothing: str) -> None:
        grade = "stop" if self._stop.is_set() and got["grade"] != "fail" else got["grade"]
        ended = "Stopped early. " if self._stop.is_set() else ""
        self._finish(grade in ("pass", "warn", "stop"), ended + (got["text"] or nothing), got["totals"], grade=grade, numbers=got["data"])

    async def _sound_loop(self, seconds: int, *options: str, tell: Callable[[str], None]) -> dict:
        """Run the script with the test numbers on this unit's 16i16, and wait until its settings are back.

        ``{"grade", "text", "totals", "data"}``; ``grade`` is "skip" when nothing could be tested."""
        folder = self.state.config_store.path.parent
        text, totals, data, code = "", "", {}, 2
        for watcher in (equipment.MONITOR, interface_watch.WATCH):
            async with watcher.lock:  # a look that is under way ends first; the next ones see ``has_16i16``
                pass
        if self._stop.is_set():
            return {"grade": "skip", "text": "Stopped before it began.", "totals": "", "data": {}}
        self._proc = proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", str(SCRIPT), "--seconds", str(seconds), "--state-dir", str(folder), *options,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, limit=1 << 20,
        )  # fmt: skip
        try:
            if self._stop.is_set():  # pressed in the meantime
                proc.terminate()
            while raw := await proc.stdout.readline():
                if not (line := raw.decode(errors="replace").strip()):
                    continue
                if line.startswith("DATA "):
                    data = json.loads(line[5:])
                    continue
                line = re.sub(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\s+", "", line)
                if line.startswith(("RESULT:", "NOT TESTED:", "STOPPED:")) or "is in use" in line:
                    text = line
                if line.startswith("TOTAL"):
                    totals = line.split(":", 1)[1].strip()
                tell(line)
            code = await proc.wait()
        finally:
            if proc.returncode is None:
                proc.terminate()  # the signal must have ended before any speaker returns
                await proc.wait()
            self._proc = None
            if (folder / LEADER_RESTORE).is_file():  # it was killed, or the 16i16 did not take its settings
                try:
                    await asyncio.to_thread(_restore_leader, folder / LEADER_RESTORE)
                    logger.warning("Confidence test: the 16i16's settings were put back after the test program ended badly")
                except (Exception, SystemExit) as exc:
                    logger.error("Confidence test: the 16i16's settings are not back (%s). Restart Hydra Sound.", exc)
        untested = text.startswith("NOT TESTED:") or "is in use" in text or (self._stop.is_set() and code != 1)
        grade = data.get("grade") or {0: "pass", 1: "fail", 3: "warn"}.get(code, "skip" if untested else "fail")
        return {"grade": grade, "text": text, "totals": totals, "data": data}

    async def _ptp(self, base: str, seconds: int) -> None:
        if not (await asyncio.to_thread(ptp_test.reading, self.state))["running"]:
            raise RuntimeError("PTP is not running on this unit.")
        self._say("Reading both PTP clocks; playback is not touched")
        samples = ptp_test.Samples()
        gap = 1.0 if seconds <= 300 else 5.0
        every, said = (10 if seconds <= 30 else 60), time.monotonic()
        end = time.monotonic() + seconds
        async with httpx.AsyncClient(timeout=6.0) as client:
            while time.monotonic() < end and not self._stop.is_set():
                began = time.monotonic()
                mine, theirs = await asyncio.gather(
                    asyncio.to_thread(ptp_test.reading, self.state), ptp_test.ask(client, base)
                )
                samples.add(mine, theirs)
                if time.monotonic() - said >= every:
                    said = time.monotonic()
                    self._say(samples.line())
                wait = max(0.0, min(gap - (time.monotonic() - began), end - time.monotonic()))
                await asyncio.to_thread(self._stop.wait, wait)
        self._say(samples.line())
        ok, summary = samples.verdict()
        stopped = self._stop.is_set()
        self._finish(ok, ("Stopped early. " if stopped else "") + summary, samples.line(), grade="stop" if stopped and ok else samples.grade())

    # ------------------------------------------------------------ the Audio Path Check
    async def _dsp(self, url: str, _seconds: int) -> None:
        result = await (self._dsp_there(url) if url else dsp_job.run(self.state, self._stop, self._step))
        if result is None:
            self._finish(False, "Stopped before the end.")
            return
        self._graded(result["checks"], result["grade"], result.get("summary") or f"The sound leaves CamillaDSP as set. {len(result['checks'])} checks passed.")

    def _graded(self, checks: list[dict], grade: str, good: str, ended: str = "") -> None:
        bad = [c for c in checks if c["grade"] == ("fail" if grade == "fail" else "warn")]
        if bad:
            summary = "; ".join(f"{c['name']}: {c['text']}" for c in bad[:3]) + (f"; and {len(bad) - 3} more" if len(bad) > 3 else "")
        else:
            summary = good
        self._finish(grade != "fail", f"{ended} {summary}".strip(), grade=grade, checks=checks)

    # ------------------------------------------------------------ the loop tests, and the Latency Test with a 16i16
    async def _latency(self, tests: list[str]) -> None:
        from app.system.latency_steps import LatencyRun

        run = LatencyRun(self.state, tests, self._stop, self._say, self._step, self._ask_user)
        ended = await self._with_16i16(run)
        rows = await asyncio.to_thread(run.finish)
        if not rows and not run.checks:
            self._finish(False, ended or "Nothing was measured.")
            return
        bad = [c for c in run.checks if c["grade"] == "fail"]
        text = f"{len(rows)} figures measured." + (f" {len(bad)} problem{'s' if len(bad) > 1 else ''}: {bad[0]['text']}" if bad else "")
        self._finish(bool(rows) and not bad, f"{ended} {text}".strip(), grade="fail" if bad else "warn" if ended else "pass", checks=run.checks, rows=rows)

    async def _with_16i16(self, run) -> str:
        """Returns why it ended early, or ""."""
        self._muted = run.muted  # filled by the run
        try:
            await run.run()
        except loop_tests.Halted as exc:
            return str(exc)
        except loop_unit.Unsafe as exc:
            run.checks.append({"id": "unsafe", "name": "Safety stop", "grade": "fail", "text": str(exc), "part": "Safety"})
        finally:
            self._muted = []
        return ""

    async def _loop(self, tests: list[str]) -> None:
        run = loop_tests.LoopRun(self.state, tests, self._stop, self._say, self._step, self._ask_user)
        ended = await self._with_16i16(run)
        grades = {c["grade"] for c in run.checks}
        grade = "fail" if "fail" in grades else "warn" if ended or "warn" in grades else "pass"
        if ended and not run.checks:
            self._finish(False, ended)
            return
        self._graded(run.checks, grade, f"{len(run.checks)} checks passed.", ended)

    async def _ask_user(self, step: dict) -> str:
        """Show a step of the loop tests and wait for "go" or "skip"."""
        self._answer = ""
        self.info["ask"] = step
        self._say(step["title"])
        end = time.monotonic() + loop_tests.ANSWER_S
        try:
            while not self._answer:
                if self._stop.is_set():
                    raise loop_tests.Halted("Stopped before the end.")
                if time.monotonic() > end:
                    raise loop_tests.Halted(f"Nobody answered for {loop_tests.ANSWER_S / 60:.0f} minutes, so the tests ended.")
                await asyncio.sleep(0.2)
            return self._answer
        finally:
            self.info["ask"] = None

    def answer(self, what: str) -> None:
        if not self.info.get("ask"):
            raise RuntimeError("No step is waiting for an answer.")
        self._answer = what

    def _step(self, done: float, step: str) -> None:
        self.info["progress"] = done
        if step and self.info["message"] != step:
            self._say(step)

    async def _dsp_there(self, url: str) -> dict | None:
        """Ask another unit to check itself, and wait for its result."""
        await self._ask("POST", url)
        misses = 0
        while not self._stop.is_set():
            await asyncio.sleep(1.0)
            try:
                view = await self._ask("GET", url)
                misses = 0
            except (httpx.HTTPError, RuntimeError):
                misses += 1
                if misses > 10:
                    raise
                continue
            if view["running"]:
                self._step(view.get("progress") or 0.0, view["message"])
                continue
            result = view["result"] or {}
            if not result.get("checks"):
                raise RuntimeError(result.get("summary") or "The unit gave no result.")
            return {"grade": result["grade"], "checks": result["checks"], "summary": result["summary"]}
        await self._ask("DELETE", url)
        return None

    # ------------------------------------------------------------ FIR load & thermal test
    def _live_result(self, summary: str, checks: list[dict], grade: str = "pass", counts: str = "") -> None:
        self.info["result"] = {
            "ok": grade != "fail",
            "grade": grade,
            "summary": summary,
            "counts": counts,
            "test": self.info["test"],
            "follower": self.info["follower"],
            "seconds": self.info["seconds"],
            "when": datetime.now().astimezone().isoformat(timespec="seconds"),
            "checks": list(checks),
        }

    async def _fir(self, _url: str, seconds: int) -> None:
        hold = AudioHold(self.state, "the FIR load test")
        checks: list[dict] = [{"id": "fir", "part": "FIR load & thermals", "name": "FIR convolution", "grade": "running", "text": "Starting…"}]
        self._live_result(f"Running 65,536-tap FIR load test ({seconds} s) with speakers muted…", checks, "running")
        try:
            await hold.hold()
            self._say(f"Speakers muted; running 65,536-tap FIR convolution for {seconds} s")
            last_log = [0.0]

            def on_sample(stats: fir_stress.FirStats, snap: dict) -> None:
                line = fir_stress.format_thermal_line(snap)
                now = time.monotonic()
                checks[0] = {
                    "id": "fir",
                    "part": "FIR load & thermals",
                    "name": "FIR convolution",
                    "grade": "fail" if snap.get("throttle_now") or (snap.get("cpu_c") or 0) >= fir_stress.FAIL_TEMP_C else "warn" if (snap.get("cpu_c") or 0) >= fir_stress.WARN_TEMP_C else "pass",
                    "text": f"{stats.blocks:,} blocks ({stats.blocks_per_s:.0f}/s) · {line}",
                }
                self._live_result(f"Running FIR load test ({int(stats.elapsed)}/{seconds} s): {line}", checks, checks[0]["grade"])
                if now - last_log[0] >= (10.0 if seconds <= 60 else 30.0):
                    last_log[0] = now
                    self._say(f"FIR {stats.blocks:,} blocks ({stats.blocks_per_s:.0f}/s) — {line}")

            stats = await asyncio.to_thread(fir_stress.run_fir_load, seconds, self._stop, on_sample)
        finally:
            await hold.release()
        grade, summary = stats.grade_and_summary()
        if self._stop.is_set():
            summary = f"Stopped early. {summary}"
        checks[0] = {"id": "fir", "part": "FIR load & thermals", "name": "FIR convolution", "grade": grade, "text": summary}
        self._graded(checks, grade, f"FIR load test OK: {summary}")

    # ------------------------------------------------------------ combined Stress Test
    async def _stress(self, base: str, seconds: int) -> None:
        hold = AudioHold(self.state, "the stress test")
        rows = {
            i: {"id": i, "part": part, "name": name, "grade": "running", "text": "Waiting\u2026"}
            for i, part, name in (
                ("dsp", "Audio & DSP", "Audio Path Check"),
                ("fir", "FIR load & thermals", "FIR convolution"),
                ("aes67", "Network & clocks", "AES67 network loop"),
                ("ptp", "Network & clocks", "PTP clock"),
                ("usb", "16i16", "USB to the 16i16"),
                ("adat", "16i16", "ADAT optical link"),
            )
        }
        began = time.monotonic()
        peer = f"{base}/api/confidence/follower" if base else ""
        ptp_here = (await asyncio.to_thread(ptp_test.reading, self.state))["running"]
        local = await asyncio.to_thread(adat_ready)

        def show(i: str, grade: str, text: str, **more) -> None:
            rows[i] = {**rows[i], "grade": grade, "text": text, **more}
            self._live_result(f"Stress test running ({length(seconds)}): updating live\u2026", list(rows.values()), _overall(rows.values(), False))

        def done(i: str, grade: str, text: str, **more) -> None:
            show(i, grade, text, **more)
            word = {"skip": "NOT TESTED", "warn": "WARNING"}.get(grade, grade.upper())
            self._say(f"[stress] {rows[i]['name']}: {word} \u2014 {text}" + (f" | {more['detail']}" if more.get("detail") else ""), logging.WARNING if grade in ("fail", "warn") else logging.INFO)

        async def dsp() -> None:
            show("dsp", "running", "Running\u2026")
            res = await dsp_job.run(self.state, self._stop, lambda _p, _m: None)
            if res is None:
                done("dsp", "skip", "Stopped before it ended.")
                return
            bad = "; ".join(f"{c['name']}: {c['text']}" for c in res["checks"] if c["grade"] in ("fail", "warn"))
            done("dsp", res["grade"], bad or res.get("summary") or f"{len(res['checks'])} checks passed.")

        async def fir() -> None:
            last_log = [0.0]

            def on_sample(stats: fir_stress.FirStats, snap: dict) -> None:
                line = fir_stress.format_thermal_line(snap)
                g = "fail" if snap.get("throttle_now") or (snap.get("cpu_c") or 0) >= fir_stress.FAIL_TEMP_C else "warn" if (snap.get("cpu_c") or 0) >= fir_stress.WARN_TEMP_C else "running"
                show("fir", g, f"{stats.blocks:,} blocks ({stats.blocks_per_s:.0f}/s) \u00b7 {line}")
                if time.monotonic() - last_log[0] >= (15.0 if seconds <= 60 else 60.0):
                    last_log[0] = time.monotonic()
                    self._say(f"[stress] FIR {stats.blocks:,} blocks ({stats.blocks_per_s:.0f}/s) \u2014 {line}")

            stats = await asyncio.to_thread(fir_stress.run_fir_load, seconds, self._stop, on_sample)
            g, summary = stats.grade_and_summary()
            done("fir", g, summary, numbers=stats.numbers())

        async def aes67() -> None:
            if not peer:
                done("aes67", "skip", "No online follower was chosen.")
                return
            await self._ask("POST", f"{peer}/echo", json={"seconds": seconds + 20})
            try:
                trial = LoopStats(200)
                await asyncio.to_thread(run_loop, trial, 0.2, self._stop, self._dscp(), FAULTS)
                if self._stop.is_set():
                    done("aes67", "skip", "Stopped before it began.")
                    return
                if trial.received and (missed := faults_found(trial)):
                    done("aes67", "fail", f"The test did not notice {missed} packet that was sent on purpose, so it cannot be trusted.", detail=trial.line())
                    return
                if trial.received:
                    self._say("[stress] AES67 network loop: a missing, a damaged and a late packet were sent on purpose, and all were found")
                stats = LoopStats(int(seconds / PTIME_S))
                worker = asyncio.create_task(asyncio.to_thread(run_loop, stats, seconds, self._stop, self._dscp()))
                while not worker.done():
                    await asyncio.wait([worker], timeout=2)
                    show("aes67", "fail" if stats.damaged or stats.lost > 250 else "running", stats.line())
                await worker
                done("aes67", *stats.grade(), detail=stats.line(), numbers=stats.numbers())
            finally:
                await self._release_follower(f"{peer}/echo")

        async def ptp() -> None:
            if not (peer and ptp_here):
                done("ptp", "skip", "No online follower was chosen." if ptp_here else "PTP is not running on this unit.")
                return
            samples, gap, end = ptp_test.Samples(), 1.0 if seconds <= 300 else 5.0, time.monotonic() + seconds
            async with httpx.AsyncClient(timeout=6.0) as client:
                while time.monotonic() < end and not self._stop.is_set():
                    at = time.monotonic()
                    samples.add(*await asyncio.gather(asyncio.to_thread(ptp_test.reading, self.state), ptp_test.ask(client, base)))
                    show("ptp", "running", samples.line())
                    await asyncio.to_thread(self._stop.wait, max(0.0, min(gap - (time.monotonic() - at), end - time.monotonic())))
            if not samples.total:
                done("ptp", "skip", "Stopped before it began.")
                return
            done("ptp", samples.grade(), samples.verdict()[1], detail=samples.line(), numbers=samples.numbers())

        async def sound_16i16() -> None:
            """Both rows of the 16i16. Without the optical link the USB way is still tested."""
            if local["card"] is None:
                done("usb", "skip", local["reason"])
                done("adat", "skip", local["reason"])
                return

            def tell(line: str) -> None:
                for i in ("usb", "adat"):
                    if rows[i]["grade"] == "running":
                        show(i, "running", line)
                if line.startswith(("USB/Pi", "CABLE", "HOURLY", "TOTAL", "Proof", "NOT TESTED", "STOPPED", "it happened", "at that moment")) or " frames, " in line:
                    self._say(f"[stress] 16i16: {line}")

            why = "" if local["ok"] else local["reason"]
            if not why and not peer:
                why = "No online follower was chosen."
            if not why:
                try:
                    await self._ask("GET", f"{peer}/adat")
                    await self._ask("POST", f"{peer}/adat", json={"seconds": seconds + 90})
                except (RuntimeError, httpx.HTTPError) as exc:
                    why = str(exc) or "The follower did not answer."
                    await self._release_follower(f"{peer}/adat")  # it may have started all the same
            if not why:
                try:
                    got = await self._sound_loop(seconds, "--stop-on-loss", tell=tell)
                finally:
                    await self._release_follower(f"{peer}/adat")
                if "grade" in got["data"] or got["data"].get("why") != "optical":
                    self._two_rows(got, done)
                    return
                why = "No signal arrives at Optical In. Are both optical cables connected?"
            done("adat", "skip", why)
            left = max(10, int(seconds - (time.monotonic() - began)))
            got = await self._sound_loop(left, "--inside-only", tell=tell)
            self._two_rows(got, lambda i, *a, **k: done(i, *a, **k) if i == "usb" else None)

        async def part(names: tuple[str, ...], work) -> None:
            """A part that breaks is a failure of that part. The others go on, and playback waits for all of them."""
            try:
                await work()
            except Exception as exc:
                logger.exception("Confidence test: a part of the stress test broke")
                for i in names:
                    if rows[i]["grade"] == "running":
                        done(i, "fail", f"This part could not run: {exc or type(exc).__name__}")

        self._say(f"Stress test starting ({length(seconds)}): playback stops, nothing is sent to a speaker")
        try:
            await hold.hold(f"{peer}/adat" if peer and local["ok"] else "")
            await asyncio.gather(part(("dsp",), dsp), part(("fir",), fir), part(("aes67",), aes67), part(("ptp",), ptp), part(("usb", "adat"), sound_16i16))
            stopped = self._stop.is_set()
        finally:
            self._stop.set()
            await hold.release()
        checks = list(rows.values())
        grade = _overall(checks, stopped)
        self._finish(grade in ("pass", "warn", "stop"), _stress_summary(checks, seconds, time.monotonic() - began if stopped else None), grade=grade, checks=checks)

    @staticmethod
    def _two_rows(got: dict, done) -> None:
        """One run of the script is the result of two rows: USB, and the optical link."""
        data, text = got["data"], got["text"] or "It ended without a result; see the log."
        if "usb" not in data:  # nothing was measured
            broken = got["grade"] == "fail" or data.get("why") in ("inside", "stream", "proof")
            done("usb", "fail" if broken else "skip", text)
            done("adat", "skip", "Not reached: " + text if broken else text)
            return
        numbers = {k: v for k, v in data.items() if k not in ("cable_errors", "optical")}
        ended = " The test ended before the time was up." if data.get("cut") else ""
        hours = f"{data['hours']:.2f} hours"
        usb = f"{data['usb_errors']} error(s) in {hours}, the longest {data['usb_longest_ms']:.2f} ms." if data["usb_errors"] else f"{hours} without a single wrong sample."
        done("usb", data["usb"], usb, detail=" \u00b7 ".join(_error_text(e) for e in data["details"][:5]), numbers=numbers)
        cable = data["cable_errors"]
        done("adat", data["cable"], (f"{cable['events']} error(s) on the optical link in {hours}." if cable["events"] else f"No error in {hours}.") + ended, detail=data["totals"], numbers=cable)

    async def shutdown(self) -> None:
        if self.running:
            await self.stop()


def _overall(rows, stopped: bool) -> str:
    """One grade for all parts. Anything that was not tested keeps it from being a clean pass."""
    grades = {r["grade"] for r in rows}
    if "fail" in grades:
        return "fail"
    if stopped:
        return "stop"
    if "running" in grades:
        return "running"
    return "warn" if grades & {"warn", "skip"} else "pass"


def _error_text(e: dict) -> str:
    what = f"{e['samples']} wrong samples, {e.get('ms', 0):.2f} ms" if e["kind"] == "wrong" else f"jump of {abs(e['samples'])} samples" if e["kind"] == "slip" else f"signal lost for {e.get('ms', 0):.0f} ms"
    return f"{e['when'][11:]}: {what}" + (f", {e['side']}" if e.get("side") else "") + (f" ({e['around']})" if e.get("around") else "")


def _stress_summary(rows: list[dict], seconds: int, after: float | None) -> str:
    """``after``: seconds until the user stopped it, None when it ran to the end."""
    of = {g: [r for r in rows if r["grade"] == g] for g in ("pass", "warn", "fail", "skip")}
    say = lambda rows: "; ".join(f"{r['name']}: {r['text']}" for r in rows)
    out = f"Stress test ({length(seconds)}): " if after is None else f"Stopped by you after {length(after)} of {length(seconds)}. Until then: "
    out += f"all {len(rows)} parts passed." if len(of["pass"]) == len(rows) else f"{len(of['pass'])} of {len(rows)} parts passed."
    for grade, word in (("fail", "Failed"), ("warn", "Warning"), ("skip", "Not tested")):
        if of[grade]:
            text = say(of[grade])
            out += f" {word}: {text}" + ("" if text.endswith(".") else ".")
    return out
