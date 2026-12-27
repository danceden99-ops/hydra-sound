"""Runs the display program while a display is plugged into this box, and only then."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import psutil

from app.config import HydraConfig
from app.kiosk import drm, source

logger = logging.getLogger(__name__)

LOOK_S = 3.0
RETRY_S = (5, 15, 60, 300)
MEASURE_ON_S, MEASURE_OFF_S = 20.0, 6.0  # memory is read when the program has settled, or is really gone
MB = 1024 * 1024
BACKEND = Path(__file__).resolve().parents[2]


def _env() -> dict[str, str]:
    return {**os.environ, "PYTHONPATH": str(BACKEND), "OMP_NUM_THREADS": "1"}


def used_memory() -> tuple[int, int]:
    """(used, total) of this box in MB, counted like ``free``: what programs cannot get back."""
    vm = psutil.virtual_memory()
    return round((vm.total - vm.available) / MB), round(vm.total / MB)


def program_memory(pid: int) -> int:
    """What the display program itself takes, in MB."""
    mem = psutil.Process(pid).memory_full_info()
    return round((getattr(mem, "pss", 0) or mem.rss) / MB)


def render_preview(screen: dict, cover: bytes = b"") -> bytes:
    """One picture, drawn by the same program, so that the drawing code never stays in this process."""
    data = json.dumps({"screen": screen, "cover": base64.b64encode(cover).decode()}).encode()
    res = subprocess.run([sys.executable, "-m", "app.kiosk.display", "--png"], input=data, capture_output=True, timeout=40, check=False, cwd=BACKEND, env=_env())
    if res.returncode or not res.stdout.startswith(b"\x89PNG"):
        raise RuntimeError(res.stderr.decode(errors="replace").strip()[-300:] or "no picture")
    return res.stdout


def _hdmi_audio_plays(state, cfg: HydraConfig) -> bool:
    """Sound over HDMI drops out for a moment when a picture starts there, so that waits for a pause."""
    names = f"{cfg.audio.device_name} {cfg.audio.device_id} {cfg.audio.alsa_card_id}".lower()
    return ("hdmi" in names or "vc4" in names) and state.orchestrator.stream.state == "playing"


class DisplaySupervisor:
    def __init__(self, port: int = 8000) -> None:
        self.port = port
        self.showing: dict | None = None
        self.error = ""
        self.sockets: list[dict] = []
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._fails = 0
        self._not_before = 0.0
        self._looked = False
        self._shown = False  # a picture was there and its end is not in the log yet
        self._starts = 0  # pictures since Hydra started
        self._picture = ""  # its size, "1920x1080"
        self._on_mb: int | None = None  # memory in use while it ran
        self._report: tuple[float, str] | None = None  # when to write the memory line, and why it is off ("": it is on)

    def summary(self, cfg: HydraConfig) -> str:
        """One line for the head of a downloaded log."""
        if self.running and self.showing:
            return f"active on {self.showing['name']} ({self._picture or 'starting'}), uses {self._own_mb()} MB"
        return f"not active ({self._why_off(cfg)})"

    def _why_off(self, cfg: HydraConfig) -> str:
        if not self.sockets:
            return "this box has no display output that Hydra can use"
        if not any(s["connected"] for s in self.sockets):
            return "no display plugged in"
        if not cfg.system.status_display:
            return "switched off in the settings"
        return self.error or "waits for a pause in the HDMI sound"

    def _own_mb(self) -> int:
        """The program and the picture that the graphics driver keeps for it."""
        try:
            own = program_memory(self._proc.pid)
        except (psutil.Error, OSError, AttributeError):
            return 0
        w, _, h = self._picture.partition("x")
        return own + (round(int(w) * int(h) * 4 / MB) if w.isdigit() and h.isdigit() else 0)

    def _log_memory(self, now: float) -> None:
        if self._report is None or now < self._report[0]:
            return
        why, self._report = self._report[1], None
        used, total = used_memory()
        if why:
            before = f", {self._on_mb} MB while it was on" if self._on_mb else ""
            logger.info("[display] HDMI status screen: not active (%s). Memory: %d of %d MB used%s.", why, used, total, before)
            self._on_mb = None
        elif self.running and self.showing:
            own, self._on_mb = self._own_mb(), used
            logger.info("[display] HDMI status screen: active on %s (%s). Memory: %d of %d MB used with it on, about %d MB without it (it uses %d MB).", self.showing["name"], self._picture, used, total, used - own, own)

    def view(self, state) -> dict:
        cfg: HydraConfig = state.config_store.get()
        main = source.main_box(state, cfg)
        return {
            "enabled": cfg.system.status_display,
            "supported": bool(self.sockets),
            "connected": any(s["connected"] for s in self.sockets),
            "showing": self.showing["name"] if self.showing and self.running else "",
            "error": self.error,
            "shows": "" if main is None else main[0],
            "found": main is None or bool(main[1]),
        }

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def run_shown(self) -> int:
        """The number of the start that shows a picture now, or 0."""
        return self._starts if self.running and self._shown else 0

    async def run(self, state) -> None:
        try:
            while True:
                try:
                    await self.look(state)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("[display] %s", exc)
                await asyncio.sleep(LOOK_S)
        finally:
            await self.stop()

    async def look(self, state) -> None:
        cfg: HydraConfig = state.config_store.get()
        self.sockets = await asyncio.to_thread(drm.connectors)
        plugged = [s for s in self.sockets if s["connected"]]
        now = asyncio.get_running_loop().time()
        first, self._looked = not self._looked, True
        self._log_memory(now)
        if not cfg.system.status_display or not plugged:
            if self.running or self._shown:  # it may have seen the unplugging first and be gone already
                await self.stop()
                if self._shown:
                    self._shown, self._report = False, (now + MEASURE_OFF_S, self._why_off(cfg))
            elif first:
                self._report = (now, self._why_off(cfg))
                self._log_memory(now)
            self.error, self._fails, self._not_before = "", 0, 0.0
            return
        if self.running:
            if self.showing in plugged:
                return
            await self.stop()  # moved to the other socket
        if now < self._not_before or _hdmi_audio_plays(state, cfg):
            return
        await self._start(plugged[0])

    async def _start(self, socket: dict) -> None:
        self.showing, self.error = socket, ""
        self._proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.kiosk.display", "--url", f"http://127.0.0.1:{self.port}", "--card", socket["card"], "--connector", socket["name"],
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL, cwd=BACKEND, env=_env(),
        )  # fmt: skip
        self._reader = asyncio.create_task(self._read(self._proc, socket))

    async def _read(self, proc, socket: dict) -> None:
        last = ""
        async for raw in proc.stdout:
            text = raw.decode(errors="replace").strip()
            if text.startswith("showing "):
                self._fails, self._shown, self._starts = 0, True, self._starts + 1
                self._picture = text.removeprefix("showing ")
                self._report = (asyncio.get_running_loop().time() + MEASURE_ON_S, "")
                logger.info("[display] %s shows the status screen (%s)", socket["name"], self._picture)
            elif text.startswith(("event: ", "problem: ")):  # what it did, not why it ended
                kind, _, what = text.partition(": ")
                logger.log(logging.WARNING if kind == "problem" else logging.INFO, "[display] %s: %s", socket["name"], what[:200])
            elif text:
                last = text
        code = await proc.wait()
        if code in (0, 3, -15):  # asked to stop, or unplugged
            return
        self.error = last.removeprefix("error: ")[:200] or f"The display program ended (code {code})."
        self._report = (asyncio.get_running_loop().time() + MEASURE_OFF_S, self.error.rstrip(".")) if self._shown else None
        self._shown = False
        wait = RETRY_S[min(self._fails, len(RETRY_S) - 1)]
        self._fails += 1
        self._not_before = asyncio.get_running_loop().time() + wait
        logger.warning("[display] %s: %s Next try in %d s.", socket["name"], self.error, wait)

    async def stop(self) -> None:
        proc, self._proc, self.showing, self._report = self._proc, None, None, None
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=4)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        if self._reader is not None:
            await asyncio.wait([self._reader], timeout=2)
            self._reader = None
