"""Confidence tests between the cluster Leader and one Follower.

* ``ptp``: compares this unit's PTP clock with a follower or DBA slave (app.system.ptp_test).
* ``aes67``: the Leader sends a 48 kHz / 24-bit / 1 ms multicast RTP stream, the Follower sends
  every packet back on a second group, the Leader counts losses and times the round trip. It tests
  the network only and leaves the audio alone.
* ``adat``: needs Optical Out -> Optical In in both directions between two Scarlett interfaces. The
  Follower passes ADAT in to ADAT out; the Leader runs ``scripts/adat_loopback_test.py``. Both stop
  playing for the test and put routing, line input and profile back. No setting is changed.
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
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
from app.audio import equipment
from app.system import dsp_job, fir_stress, loop_tests, loop_unit, ptp_test
from app.system.safe_file import read_dict, set_aside, write_safely

logger = logging.getLogger(__name__)

DURATIONS = (30, 300, 3600)
OUT_GROUP, BACK_GROUP, PORT = "239.69.10.250", "239.69.10.251", 5362
PTIME_S = 0.001
PAYLOAD = 48 * 2 * 3  # 1 ms of 48 kHz stereo L24
SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "adat_loopback_test.py"
FOLLOWER_RESTORE = equipment.FOLLOWER_RESTORE
# The Leader stops its (full-scale) test signal 1 s after the loop is gone. Speaker outputs only come
# back after this, unless the Leader itself said that it has stopped.
LEADER_STOPS_S = 3.0
RESULTS_FILE = "confidence_results.json"  # the latest results, oldest first
KEEP_RESULTS = 20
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


def _sender() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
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
    rtp = struct.pack("!BBHII", 0x80, 96, seq & 0xFFFF, (seq * 48) & 0xFFFFFFFF, 0x48594452)
    return rtp + struct.pack("!IQ", seq, now_ns) + _PATTERNS[seq % 256]


class LoopStats:
    def __init__(self, expected: int) -> None:
        self.seen = bytearray(expected + 1)
        self.sent = self.received = self.duplicates = self.reordered = self.damaged = 0
        self.highest = -1
        self.hist = [0] * 10001  # round trip in 0.1 ms steps, last bucket = 1 s or more
        self.max_ms = 0.0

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
            f"{self.percentile(0.5):.1f} ms, 99.9% under {self.percentile(0.999):.1f} ms, worst {self.max_ms:.1f} ms"
        )

    def verdict(self) -> tuple[bool, str]:
        if not self.received:
            return False, "Nothing came back. Check that the switches pass multicast between the two units."
        if self.lost or self.damaged:
            return False, f"FAIL: {self.lost} packets lost and {self.damaged} damaged out of {self.sent}."
        return True, f"PASS: all {self.sent} packets came back intact."


def run_loop(stats: LoopStats, seconds: float, stop: threading.Event) -> None:
    """Send one packet per millisecond and collect what returns (two threads, blocking)."""
    receive, send = _join(BACK_GROUP, PORT), _sender()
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
        due, total = time.monotonic(), len(stats.seen) - 1
        while stats.sent < total and not stop.is_set():
            send.sendto(packet(stats.sent, time.monotonic_ns()), (OUT_GROUP, PORT))
            stats.sent += 1
            due += PTIME_S
            wait = due - time.monotonic()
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
            lines.append(f"#       {c.get('grade', '').upper():4}  {c.get('name')}: {c.get('text')}")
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
        result = {
            "ok": ok, "summary": summary, "counts": counts, "test": self.info["test"], "follower": self.info["follower"],
            "seconds": self.info["seconds"], "when": datetime.now().astimezone().isoformat(timespec="seconds"),
            **more,
        }  # fmt: skip
        self.info["result"] = result
        self._say(summary, logging.INFO if ok else logging.WARNING)
        try:
            folder = self.state.config_store.path.parent
            kept = [*load_results(folder), result][-KEEP_RESULTS:]
            (folder / RESULTS_FILE).write_text(json.dumps(kept), encoding="utf-8")
        except OSError as exc:
            logger.warning("Confidence test: the result could not be saved: %s", exc)

    def start(self, test: str, follower, seconds: int, tests: list[str] | None = None) -> None:
        """``follower``: anything with ``name``, ``ip`` and ``port``. ``tests``: what was picked for ``loop``."""
        if self.running:
            raise RuntimeError("A confidence test is already running.")
        measure = getattr(self.state, "measure_session", None)
        if test in ("adat", "dsp", "loop", "fir", "stress") and measure is not None and measure.hold is not None:
            raise RuntimeError("Subwoofer Tuning is open. Press Resume music there first.")
        self._stop = threading.Event()
        self._started = time.monotonic()
        self.lines.clear()
        self.info = {"test": test, "follower": follower.name or follower.ip, "seconds": seconds, "message": "", "result": None, "progress": 0.0}
        self._answer = ""
        run = {
            "aes67": self._network,
            "adat": self._adat,
            "ptp": self._ptp,
            "dsp": self._dsp,
            "loop": lambda _u, _s: self._loop(tests or []),
            "fir": self._fir,
            "stress": self._stress,
        }[test]
        base = f"http://{follower.ip}:{follower.port}"
        url = {"ptp": base, "dsp": f"{base}/api/confidence/peer/dsp" if follower.ip else "", "fir": "", "stress": base if follower.ip else ""}.get(test, f"{base}/api/confidence/follower")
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
        worker = asyncio.create_task(asyncio.to_thread(run_loop, stats, seconds, self._stop))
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
            self._stop.set()
            await self._release_follower(f"{url}/echo")
        self._say(stats.line())
        ok, summary = stats.verdict()
        self._finish(ok, ("Stopped early. " if stats.sent < len(stats.seen) - 1 else "") + summary, stats.line())

    async def _adat(self, url: str, seconds: int) -> None:
        local = await asyncio.to_thread(adat_ready)
        if not local["ok"]:
            raise RuntimeError(f"This unit: {local['reason']}")
        folder = self.state.config_store.path.parent
        hold = AudioHold(self.state)
        verdict, counts, code = "", "", 2
        try:
            # Ask first: if the follower cannot, nothing is interrupted.
            await self._ask("GET", f"{url}/adat")
            await self._follower_ready(url)
            # This unit before the follower: stopping line input can change the profile on both.
            await hold.hold(f"{url}/adat")
            await self._ask("POST", f"{url}/adat", json={"seconds": seconds + 90})
            self._say("Playback stopped on both units")
            self._proc = await asyncio.create_subprocess_exec(
                sys.executable, "-u", str(SCRIPT), "--seconds", str(seconds), "--state-dir", str(folder), "--stop-on-loss",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )  # fmt: skip
            while raw := await self._proc.stdout.readline():
                if not (line := raw.decode(errors="replace").strip()):
                    continue
                text = re.sub(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\s+", "", line)
                if text.startswith(("RESULT:", "NOT TESTED:", "STOPPED:")) or "is in use" in text:
                    verdict = text
                if text.startswith("TOTAL"):
                    counts = text.split(":", 1)[1].strip()
                self._say(text)
            code = await self._proc.wait()
        finally:
            if self._proc is not None and self._proc.returncode is None:
                self._proc.terminate()  # the signal must have ended before the follower's speakers return
                await self._proc.wait()
            self._proc = None
            await self._release_follower(f"{url}/adat")
            await hold.release()
        self._finish(code == 0, verdict or "The ADAT test ended without a result; see the log.", counts)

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
        self._finish(ok, ("Stopped early. " if self._stop.is_set() else "") + summary, samples.line())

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

    # ------------------------------------------------------------ the loop tests
    async def _loop(self, tests: list[str]) -> None:
        run = loop_tests.LoopRun(self.state, tests, self._stop, self._say, self._step, self._ask_user)
        self._muted = run.muted  # filled by the run
        ended = ""
        try:
            await run.run()
        except loop_tests.Halted as exc:
            ended = str(exc)
        except loop_unit.Unsafe as exc:
            run.checks.append({"id": "unsafe", "name": "Safety stop", "grade": "fail", "text": str(exc), "part": "Safety"})
        finally:
            self._muted = []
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
        checks: dict[str, dict] = {
            "dsp": {"id": "dsp", "part": "Audio & DSP", "name": "Audio Path Check", "grade": "running", "text": "Waiting…"},
            "fir": {"id": "fir", "part": "FIR load & thermals", "name": "FIR convolution", "grade": "running", "text": "Waiting…"},
            "aes67": {"id": "aes67", "part": "Network & clocks", "name": "AES67 network loop", "grade": "running", "text": "Waiting…"},
            "ptp": {"id": "ptp", "part": "Network & clocks", "name": "PTP clock", "grade": "running", "text": "Waiting…"},
            "adat": {"id": "adat", "part": "Optical link", "name": "ADAT loop", "grade": "running", "text": "Waiting…"},
        }

        def publish(summary: str | None = None) -> None:
            rows = list(checks.values())
            grades = {r["grade"] for r in rows}
            g = "fail" if "fail" in grades else "warn" if "warn" in grades else "running" if "running" in grades else "pass"
            self._live_result(summary or f"Stress test running ({seconds} s): updating live…", rows, g)

        publish()
        self._say(f"Stress test starting ({seconds} s): speakers muted during combined load")
        peer_url = f"{base}/api/confidence/follower" if base else ""
        has_peer = bool(base)
        ptp_here = (await asyncio.to_thread(ptp_test.reading, self.state))["running"]
        local_adat = await asyncio.to_thread(adat_ready)
        echo_started = False
        adat_started = False
        adat_proc: asyncio.subprocess.Process | None = None

        async def run_dsp_part() -> None:
            checks["dsp"]["text"] = "Running…"
            publish()
            try:
                res = await dsp_job.run(self.state, self._stop, lambda _p, m: None)
                if res is None:
                    checks["dsp"] = {**checks["dsp"], "grade": "warn", "text": "Stopped early."}
                else:
                    checks["dsp"] = {**checks["dsp"], "grade": res["grade"], "text": res.get("summary") or f"{len(res['checks'])} checks passed."}
                self._say(f"[stress] Audio Path Check: {checks['dsp']['grade'].upper()} — {checks['dsp']['text']}", logging.INFO if checks["dsp"]["grade"] != "fail" else logging.WARNING)
            except Exception as exc:
                checks["dsp"] = {**checks["dsp"], "grade": "fail", "text": str(exc)}
                self._say(f"[stress] Audio Path Check failed: {exc}", logging.WARNING)
            publish()

        async def run_fir_part() -> None:
            last_log = [0.0]

            def on_sample(stats: fir_stress.FirStats, snap: dict) -> None:
                line = fir_stress.format_thermal_line(snap)
                g = "fail" if snap.get("throttle_now") or (snap.get("cpu_c") or 0) >= fir_stress.FAIL_TEMP_C else "warn" if (snap.get("cpu_c") or 0) >= fir_stress.WARN_TEMP_C else "pass"
                checks["fir"] = {**checks["fir"], "grade": g, "text": f"{stats.blocks:,} blocks ({stats.blocks_per_s:.0f}/s) · {line}"}
                publish()
                if time.monotonic() - last_log[0] >= (15.0 if seconds <= 60 else 60.0):
                    last_log[0] = time.monotonic()
                    self._say(f"[stress] FIR {stats.blocks:,} blocks ({stats.blocks_per_s:.0f}/s) — {line}")

            stats = await asyncio.to_thread(fir_stress.run_fir_load, seconds, self._stop, on_sample)
            g, summary = stats.grade_and_summary()
            checks["fir"] = {**checks["fir"], "grade": g, "text": summary}
            self._say(f"[stress] FIR: {g.upper()} — {summary}", logging.INFO if g != "fail" else logging.WARNING)
            publish()

        async def run_aes67_part() -> None:
            nonlocal echo_started
            if not has_peer:
                checks["aes67"] = {**checks["aes67"], "grade": "warn", "text": "Skipped: no online follower selected."}
                publish()
                return
            try:
                await self._ask("POST", f"{peer_url}/echo", json={"seconds": seconds + 15})
                echo_started = True
                stats = LoopStats(int(seconds / PTIME_S))
                worker = asyncio.create_task(asyncio.to_thread(run_loop, stats, seconds, self._stop))
                while not worker.done():
                    await asyncio.wait([worker], timeout=2)
                    checks["aes67"] = {**checks["aes67"], "grade": "fail" if stats.damaged or stats.lost > 25 else "running", "text": stats.line()}
                    publish()
                await worker
                ok, summary = stats.verdict()
                checks["aes67"] = {**checks["aes67"], "grade": "pass" if ok else "fail", "text": summary}
                self._say(f"[stress] AES67: {'PASS' if ok else 'FAIL'} — {summary}", logging.INFO if ok else logging.WARNING)
            except Exception as exc:
                checks["aes67"] = {**checks["aes67"], "grade": "fail", "text": str(exc)}
                self._say(f"[stress] AES67 failed: {exc}", logging.WARNING)
            publish()

        async def run_ptp_part() -> None:
            if not (has_peer and ptp_here):
                why = "PTP is not running on this unit." if not ptp_here else "no online follower selected."
                checks["ptp"] = {**checks["ptp"], "grade": "warn", "text": f"Skipped: {why}"}
                publish()
                return
            try:
                samples = ptp_test.Samples()
                gap = 1.0 if seconds <= 300 else 5.0
                end = time.monotonic() + seconds
                async with httpx.AsyncClient(timeout=6.0) as client:
                    while time.monotonic() < end and not self._stop.is_set():
                        began = time.monotonic()
                        mine, theirs = await asyncio.gather(
                            asyncio.to_thread(ptp_test.reading, self.state), ptp_test.ask(client, base)
                        )
                        samples.add(mine, theirs)
                        checks["ptp"] = {**checks["ptp"], "grade": "pass", "text": samples.line()}
                        publish()
                        wait = max(0.0, min(gap - (time.monotonic() - began), end - time.monotonic()))
                        await asyncio.to_thread(self._stop.wait, wait)
                ok, summary = samples.verdict()
                checks["ptp"] = {**checks["ptp"], "grade": "pass" if ok else "fail", "text": summary}
                self._say(f"[stress] PTP: {'PASS' if ok else 'FAIL'} — {summary}", logging.INFO if ok else logging.WARNING)
            except Exception as exc:
                checks["ptp"] = {**checks["ptp"], "grade": "fail", "text": str(exc)}
                self._say(f"[stress] PTP failed: {exc}", logging.WARNING)
            publish()

        async def run_adat_part() -> None:
            nonlocal adat_started, adat_proc
            if not has_peer:
                checks["adat"] = {**checks["adat"], "grade": "warn", "text": "Skipped: no online follower selected."}
                publish()
                return
            if not local_adat["ok"]:
                checks["adat"] = {**checks["adat"], "grade": "warn", "text": f"Skipped: {local_adat['reason']}"}
                publish()
                return
            try:
                await self._ask("GET", f"{peer_url}/adat")
                await self._ask("POST", f"{peer_url}/adat", json={"seconds": seconds + 90})
                adat_started = True
                folder = self.state.config_store.path.parent
                adat_proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-u", str(SCRIPT), "--seconds", str(seconds), "--state-dir", str(folder), "--stop-on-loss",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                )
                verdict = ""
                while raw := await adat_proc.stdout.readline():
                    if not (line := raw.decode(errors="replace").strip()):
                        continue
                    text = re.sub(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\s+", "", line)
                    if text.startswith(("RESULT:", "NOT TESTED:", "STOPPED:")) or "is in use" in text:
                        verdict = text
                    checks["adat"] = {**checks["adat"], "text": text}
                    publish()
                code = await adat_proc.wait()
                checks["adat"] = {**checks["adat"], "grade": "pass" if code == 0 else "fail", "text": verdict or f"Exited with code {code}"}
                self._say(f"[stress] ADAT: {'PASS' if code == 0 else 'FAIL'} — {checks['adat']['text']}", logging.INFO if code == 0 else logging.WARNING)
            except Exception as exc:
                checks["adat"] = {**checks["adat"], "grade": "warn", "text": f"Skipped / unavailable: {exc}"}
                self._say(f"[stress] ADAT skipped: {exc}", logging.WARNING)
            publish()

        try:
            await hold.hold(f"{peer_url}/adat" if has_peer and local_adat["ok"] else "")
            await asyncio.gather(run_dsp_part(), run_fir_part(), run_aes67_part(), run_ptp_part(), run_adat_part())
        finally:
            self._stop.set()
            if adat_proc is not None and adat_proc.returncode is None:
                adat_proc.terminate()
                await adat_proc.wait()
            if adat_started:
                await self._release_follower(f"{peer_url}/adat")
            if echo_started:
                await self._release_follower(f"{peer_url}/echo")
            await hold.release()
        rows = list(checks.values())
        grades = {r["grade"] for r in rows}
        overall = "fail" if "fail" in grades else "warn" if "warn" in grades else "pass"
        passed = sum(1 for r in rows if r["grade"] == "pass")
        ended = "Stopped early. " if self._stop.is_set() and overall != "pass" else ""
        self._graded(rows, overall, f"Stress test ({seconds} s): {passed}/{len(rows)} passed.", ended)

    async def shutdown(self) -> None:
        if self.running:
            await self.stop()
