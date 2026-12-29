"""Starts the Audio Path Check (dsp_check) for this box, in a process of its own."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path

import yaml
from app.audio import camilladsp, mimo_play
from app.audio import multichannel as mc
from app.config import HydraConfig, is_sub_receiver
from app.renderers import rear_receiver

logger = logging.getLogger(__name__)

BACKEND = Path(__file__).resolve().parents[2]
LIMIT_S = 900.0
ROOM_BYTES = 400_000_000  # the samples of the largest system
RATES = (44100, 96000)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _receiver_config(cfg: HydraConfig, text: str) -> str:
    """``camilladsp.yml`` if it is the one that the low-delay receiver starts CamillaDSP with, else ""."""
    if not (cfg.system.node_role == "slave_dba" or is_sub_receiver(cfg)) or rear_receiver.engine_available(cfg):
        return ""
    try:
        devices = (yaml.safe_load(text) or {}).get("devices") or {}
    except (yaml.YAMLError, AttributeError):
        return ""
    return text if (devices.get("capture") or {}).get("type") == "Stdin" else ""


def job(state) -> dict | None:
    """What the check needs to know about this box, or None when music does not go through CamillaDSP."""
    cfg = state.config_store.get()
    pipeline = state.pipeline
    if not pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq):
        return None
    manager = pipeline.camilla
    many = camilladsp.multichannel_config()  # also plain stereo on an interface with many channels
    rear = cfg.system.node_role == "slave_dba"
    plugin = camilladsp.has_alsa_cdsp()
    source = _receiver_config(cfg, _read(manager.config_path))
    rates = RATES
    if source:
        rates = (int(yaml.safe_load(source)["devices"]["samplerate"]),)
    else:
        source = _read(manager.template_path if plugin else manager.config_path) or manager.render_cdsp_template(cfg.audio, cfg.volume, eq_cfg=cfg.eq)
        if rear:
            rates = (int(cfg.dba.aes67_sample_rate),)
    played = many if many is not None and not rear else cfg
    return {
        "config": played.model_dump(mode="json"),
        "source": source,
        "volume": _read(manager.volume_path) if plugin else None,
        "hold": bool(manager.hold_mute),
        "kind": "rear" if rear else "multichannel" if played.multichannel.enabled else "stereo",
        "mimo": played.multichannel.enabled and mimo_play.active(played, "input_a") is not None,
        "tap": played.multichannel.enabled and mc.dba_tap_active(played),
        "rates": rates,
        "camilla": shutil.which("camilladsp") or "/usr/local/bin/camilladsp",
    }


def notes(state) -> list[dict]:
    """Things that are switched on in the settings and do not play now."""
    cfg, out = state.config_store.get(), []
    many = camilladsp.multichannel_config()
    if cfg.mimo.enabled and mimo_play.is_music(cfg) and (why := mimo_play.problem(cfg)):
        out.append({"id": "mimo", "name": "MIMO-EQ", "grade": "warn", "text": f"Switched on, but the normal tuning plays: {why}"})
    if many is not None and mc.dba_tap_wanted(many) and not mc.dba_tap_active(many):
        out.append({"id": "tap", "name": "Rear DBA feed", "grade": "warn", "text": f"The rear subwoofer gets no sound: {mc.dba_tap_problem(many) or 'the ALSA plugin for it is not available'}"})
    return out


def reasons(cfg: HydraConfig) -> str:
    """Why music goes through CamillaDSP."""
    found = [
        ("Multichannel", cfg.multichannel.enabled), ("software volume", cfg.volume.mode == "software"), ("sample rate conversion", cfg.audio.resample_enabled),
        ("Room EQ", cfg.eq.has_active_processing()), ("speaker EQ or mono", camilladsp.output_speaker() is not None),
        ("the rear DBA box" if cfg.system.node_role == "slave_dba" else "DBA", cfg.system.node_role == "slave_dba" or (cfg.system.node_role == "master" and cfg.dba.enabled)),
    ]  # fmt: skip
    return ", ".join(name for name, on in found if on) or "a safety function"


def _folder() -> str | None:
    """In memory where there is room, so that the SD card is spared."""
    shm = Path("/dev/shm")
    try:
        if os.access(shm, os.W_OK) and shutil.disk_usage(shm).free > ROOM_BYTES:
            return str(shm)
    except OSError:
        pass
    return None


async def run(state, stop: threading.Event, tell: Callable[[float, str], None]) -> dict | None:
    """``{"grade", "checks"}``, or None when it was stopped."""
    ask = await asyncio.to_thread(job, state)
    if ask is None:
        text = "DSP is not in use: music goes to the output device unchanged"
        return {"grade": "pass", "summary": f"Bit-perfect. {text}.", "checks": [{"id": "direct", "name": "Bit-perfect", "grade": "pass", "text": text}]}
    cfg = state.config_store.get()
    first = [{"id": "why", "name": "DSP in use", "grade": "pass", "text": f"Because of: {reasons(cfg)}"}]
    extra = await asyncio.to_thread(notes, state)
    with tempfile.TemporaryDirectory(prefix="hydra_dsp_", dir=_folder()) as tmp:
        folder = Path(tmp)
        (folder / "job.json").write_text(json.dumps(ask), encoding="utf-8")
        threads = dict.fromkeys(("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"), "1")
        errors = folder / "errors.txt"
        proc = None
        try:
            with errors.open("wb") as err:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "app.system.dsp_check", tmp, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                    stderr=err, cwd=BACKEND, env={**os.environ, **threads}, start_new_session=True,
                )  # fmt: skip
                await asyncio.wait_for(_follow(proc, stop, tell), LIMIT_S)
            if stop.is_set():
                return None
            if await proc.wait() or not (folder / "result.json").exists():
                logger.error("Audio Path Check ended with %s: %s", proc.returncode, errors.read_text(errors="replace")[-2000:])
                raise RuntimeError("The check ended with an error. See the log.")
            result = json.loads((folder / "result.json").read_text(encoding="utf-8"))
        except TimeoutError as exc:
            raise RuntimeError(f"The check took longer than {LIMIT_S / 60:.0f} minutes.") from exc
        finally:
            if proc is not None and proc.returncode is None:
                os.killpg(proc.pid, signal.SIGKILL)  # and the CamillaDSP it started
                await proc.wait()
    if extra and result["grade"] == "pass":
        result["grade"] = "warn"
    result["checks"] = [*first, *result["checks"], *extra]
    return result


async def _follow(proc, stop: threading.Event, tell: Callable[[float, str], None]) -> None:
    line = asyncio.ensure_future(proc.stdout.readline())
    try:
        while not stop.is_set():
            done, _ = await asyncio.wait([line], timeout=0.3)
            if not done:
                continue
            if not (raw := line.result()):
                return
            try:
                said = json.loads(raw)
                tell(float(said["done"]), str(said["step"]))
            except (ValueError, KeyError, TypeError):
                pass
            line = asyncio.ensure_future(proc.stdout.readline())
    finally:
        line.cancel()
