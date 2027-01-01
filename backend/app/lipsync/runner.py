"""One upload and one piece of slow work at a time, and where their files are."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path

from app.config import HydraConfig
from app.lipsync import clips, hdfury, jellyfin, mpv, store
from app.system.secrets import get_secret

logger = logging.getLogger(__name__)

BACKEND = Path(__file__).resolve().parents[2]
MAX_UPLOAD = 2_000_000_000
KEEP_FREE = 500_000_000  # the box needs some room for itself
JOB_LIMIT_S = 60 * 60.0
THREADS = dict.fromkeys(("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"), "2")


class Refused(RuntimeError):
    """Not now; the text says why."""


def movie_latency(cfg: HydraConfig) -> str:
    """The latency mode that movie sound through the line input gets."""
    pc = cfg.profiles
    if pc.enabled:
        wanted = [i for i in pc.input_map.values() if i != pc.default_id] + ["home_theater"]
        for profile_id in wanted:
            if (p := pc.get(profile_id)) is not None:
                return p.latency_mode
    return cfg.audio.latency_mode


def setup_name(cfg: HydraConfig, through_hydra: bool) -> str:
    """Results are only comparable within the same one."""
    return f"Movie sound through Hydra, {movie_latency(cfg)} latency" if through_hydra else "Movie sound not through Hydra"


class Runner:
    def __init__(self, state) -> None:
        self.state = state
        self.folder: Path = state.config_store.path.parent / "lipsync"
        self.folder.mkdir(parents=True, exist_ok=True)
        for old in (*self.folder.glob("upload-*"), *self.folder.glob("clip_*"), *self.folder.glob("*.part"), *self.folder.glob("ask-*")):
            shutil.rmtree(old, ignore_errors=True) if old.is_dir() else old.unlink(missing_ok=True)  # left by a power cut
        self.upload: dict | None = None  # the file that waits to be used
        self._receiving = False
        self._task: asyncio.Task | None = None
        self.job: dict = {"what": "", "step": "", "done": 0.0, "error": "", "result": None}
        self.cast = jellyfin.Cast()
        self.watch = hdfury.Watch()
        self.mpv = mpv.Service()
        self.screens: dict[str, dict] = {}  # clip -> what the HDFury saw while it was cast
        self._watch_used = True  # the watch the user started by hand belongs to the next recording

    @property
    def results_folder(self) -> Path:
        return self.folder.parent

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def view(self) -> dict:
        return {
            "job": {**self.job, "running": self.running},
            "upload": {k: v for k, v in self.upload.items() if k != "path"} if self.upload else None,
            "clips": clips.listed(self.folder),
        }

    # ---------------------------------------------------------------------------- playing and watching

    def jellyfin_access(self) -> tuple[str, str]:
        url = self.state.config_store.get().lipsync.jellyfin_url
        key = get_secret(self.results_folder, jellyfin.KEY)
        if not (url and key):
            raise Refused("Enter Jellyfin's address and an API key first.")
        return url, key

    def start_cast(self, session_id: str, clip_id: str, starts: int) -> None:
        url, key = self.jellyfin_access()
        about, _ = clips.get(self.folder, clip_id)
        if self.cast.running:
            raise Refused("A clip is being cast already.")
        rate = clips.RATES[about["rate"]]
        host = self.state.config_store.get().lipsync.hdfury_ip
        self.screens.pop(clip_id, None)
        if host:
            self.watch.start(host)
            self._watch_used = True

        def ended() -> None:
            if host:
                self.watch.stop()
                if (seen := self.watch.summary(about["rate"])) is not None and self.cast.status["step"] == "done":
                    self.screens[clip_id] = seen

        self.cast.start(url, key, session_id, about, rate.length_s, starts, ended)

    def start_watch(self) -> None:
        host = self.state.config_store.get().lipsync.hdfury_ip
        if not host:
            raise Refused("Enter the HDFury's IP address first.")
        if self.cast.running:
            raise Refused("The HDFury is being watched already.")
        self.watch.start(host)
        self._watch_used = False

    def _screen(self, clip_id: str, rate: str) -> dict | None:
        if clip_id in self.screens:
            return self.screens.pop(clip_id)
        if self._watch_used:
            return None
        self.watch.stop()
        self._watch_used = True
        return self.watch.summary(rate)

    def _other_test(self) -> str:
        for name in ("confidence_runner", "latency_test"):
            other = getattr(self.state, name, None)
            if other is not None and other.running:
                return "Another test is running. Wait for it, or stop it."
        measure = getattr(self.state, "measure_session", None)
        if measure is not None and measure.hold is not None:
            return "Subwoofer Tuning is open. Press Resume music there first."
        return ""

    def _free(self) -> int:
        return shutil.disk_usage(self.folder).free

    # ---------------------------------------------------------------------------------------- uploads

    async def receive(self, kind: str, chunks: AsyncIterator[bytes], size: int) -> dict:
        """Straight to the disk: a recording is larger than some boxes' memory. It replaces the last one."""
        if self._receiving:
            raise Refused("Another file is still coming in.")
        if self.running:
            raise Refused("Wait until the present work is done, or cancel it.")
        if size > MAX_UPLOAD:
            raise Refused(f"This file is too large. The limit is {MAX_UPLOAD // 1_000_000_000} GB: make a shorter recording.")
        self.forget_upload()
        if size + KEEP_FREE > self._free():
            raise Refused("There is not enough free space on the box for this file.")
        self._receiving = True
        token = uuid.uuid4().hex[:12]
        path, got = self.folder / f"upload-{token}", 0
        try:
            with path.open("wb") as fh:
                checked = 0
                async for block in chunks:
                    got += len(block)
                    if got > MAX_UPLOAD:
                        raise Refused("This file is too large.")
                    if got - checked > 50_000_000:
                        checked = got
                        if self._free() < KEEP_FREE:
                            raise Refused("The box has run out of free space.")
                    await asyncio.to_thread(fh.write, block)
            if size and got != size:
                raise Refused("The file did not arrive completely. Try again.")
            if not got:
                raise Refused("This file is empty.")
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        finally:
            self._receiving = False
        self.upload = {"token": token, "kind": kind, "bytes": got, "path": str(path)}
        logger.info("[lipsync] %s received, %.0f MB", kind, got / 1e6)
        return {k: v for k, v in self.upload.items() if k != "path"}

    def waiting(self, token: str, kind: str) -> Path:
        if self.upload is None or self.upload["token"] != token or self.upload["kind"] != kind:
            raise Refused("This file is not on the box any more. Send it again.")
        return Path(self.upload["path"])

    def forget_upload(self) -> None:
        if self.upload is not None:
            Path(self.upload["path"]).unlink(missing_ok=True)
            self.upload = None

    # ------------------------------------------------------------------------------------------- work

    def start(self, what: str, ask: dict, then: Callable[[dict], dict | None] | None = None) -> None:
        """``then`` gets the result and may turn it into another one. Called only when all went well."""
        if self.running:
            raise Refused("Wait until the present work is done, or cancel it.")
        if clips.missing_tools():
            raise Refused("The program ffmpeg is not installed on this box. Install it on this page first.")
        if why := self._other_test():
            raise Refused(why)
        if self._free() < KEEP_FREE:
            raise Refused("There is not enough free space on the box.")
        self.job = {"what": what, "step": "starting", "done": 0.0, "error": "", "result": None}
        self._task = asyncio.create_task(self._work(ask, then))

    async def _work(self, ask: dict, then) -> None:
        began, proc = time.monotonic(), None
        file = self.folder / f"ask-{uuid.uuid4().hex[:8]}.json"
        errors = file.with_suffix(".txt")
        try:
            file.write_text(json.dumps(ask), encoding="utf-8")
            result, error = None, ""
            with errors.open("wb") as err:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "app.lipsync.job", str(file), stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=err,
                    cwd=BACKEND, env={**os.environ, **THREADS}, start_new_session=True, limit=2**20,
                )  # fmt: skip
                async with asyncio.timeout(JOB_LIMIT_S):
                    async for line in proc.stdout:
                        said = json.loads(line)
                        result, error = said.get("result", result), said.get("error", error)
                        self.job.update({k: v for k, v in said.items() if k in ("step", "done")})
                    code = await proc.wait()
            if error:
                logger.warning("[lipsync] %s: %s", self.job["what"], error)
            elif code or result is None:
                logger.error("[lipsync] %s ended with %s: %s", self.job["what"], code, errors.read_text(errors="replace")[-2000:])
                error = "This ended with an error. See the log."
            else:
                if then is not None:
                    result = then(result) or result
                logger.info("[lipsync] %s done in %.0f s", self.job["what"], time.monotonic() - began)
            self.job.update(error=error, result=None if error else result, done=1.0)
        except asyncio.CancelledError:
            self.job.update(what="", step="", error="", result=None)
            logger.info("[lipsync] cancelled after %.0f s", time.monotonic() - began)
            raise
        except TimeoutError:
            self.job.update(error="This took longer than an hour and was stopped. Make a shorter recording.")
            logger.error("[lipsync] stopped after %.0f s", time.monotonic() - began)
        except Exception as exc:
            logger.exception("[lipsync] %s failed", self.job["what"])
            self.job.update(error=str(exc) or type(exc).__name__)
        finally:
            if proc is not None and proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)  # ffmpeg too
                except ProcessLookupError:
                    pass
                await proc.wait()
            for left in (file, errors, *self.folder.glob("clip_*")):
                shutil.rmtree(left, ignore_errors=True) if left.is_dir() else left.unlink(missing_ok=True)

    async def cancel(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait([task])

    async def shutdown(self) -> None:
        self.watch.stop()
        await self.cast.cancel()
        await self.cancel()
        self.forget_upload()

    # ------------------------------------------------------------------------------------------ orders

    def make_clip(self, rate: str, sound: str) -> None:
        if len(clips.listed(self.folder)) >= clips.MAX_CLIPS:
            raise Refused("There are too many clips on the box. Delete one first.")
        self.start("clip", {"what": "make", "folder": str(self.folder), "rate": rate, "sound": sound})

    def make_clip_from(self, token: str, rate: str, track: int | None, begin_s: float) -> None:
        source = self.waiting(token, "sound")
        if len(clips.listed(self.folder)) >= clips.MAX_CLIPS:
            raise Refused("There are too many clips on the box. Delete one first.")
        self.start("clip", {"what": "make_from", "folder": str(self.folder), "rate": rate, "source": str(source), "track": track, "begin_s": begin_s})

    def analyze(self, token: str, taken: store.Taken) -> None:
        recording = self.waiting(token, "recording")
        about, clip = clips.get(self.folder, taken.clip)
        setup = setup_name(self.state.config_store.get(), taken.through_hydra)

        def keep(res: dict) -> dict:
            starts = res["starts"]
            screen = self._screen(taken.clip, about["rate"]) or {"picture": "", "warnings": []}
            sides = {k: [s[k] for s in starts if s[k] is not None] for k in ("front_ms", "center_ms")}
            record = store.Record(
                **taken.model_dump(), id=store.new_id(), at=time.strftime("%Y-%m-%d %H:%M"), rate=about["rate"], sound=about["sound"], setup=setup,
                starts=[round(s["ms"] - taken.phone_ms, 1) for s in starts], plus_minus_ms=res["plus_minus_ms"], warnings=[*res["warnings"], *screen["warnings"]][:10], picture=screen["picture"][:120],
                **{k: round(sum(v) / len(v) - taken.phone_ms, 1) if v else None for k, v in sides.items()},
            )  # fmt: skip
            store.add(self.results_folder, record)
            self.forget_upload()
            logger.info(
                "[lipsync] %s, %s, %s: starts %s ms (+ = sound early), +/-%.1f ms, AVR %.0f ms (%s), player %.0f ms, %s; video %.2f fps, %d left out, exposure %.1f ms, spread in a start %s ms; screen %s",
                record.player, record.sound, clips.RATES[record.rate].label, ", ".join(f"{s:+.0f}" for s in record.starts), record.plus_minus_ms, taken.avr_ms, "read" if taken.avr_read else "typed",
                taken.player_ms, setup, res["fps"], res["dropped"], res["exposure_ms"], "/".join(f"{s['spread_ms']:.1f}" for s in starts), record.picture or "not watched",
            )  # fmt: skip
            return {"record": record.id, **res}

        self.start("analysis", {"what": "analyze", "recording": str(recording), "clip": str(clip), "rate": about["rate"], "own": about.get("own", False)}, keep)


def runner_for(state) -> Runner:
    if getattr(state, "lipsync_runner", None) is None:
        state.lipsync_runner = Runner(state)
    return state.lipsync_runner
