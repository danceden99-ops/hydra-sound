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
from app.audio import camilladsp, mimo_play, profiles
from app.audio import multichannel as mc
from app.config import HydraConfig, is_sub_receiver
from app.output import engine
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


def line_job(state) -> dict | str:
    """The same for the line input (TV, AVR, CD player) with the profile that it switches to, or why there is nothing
    to check. It need not play, and the profile is not changed."""
    from app.audio.alsa import capture_channels
    from app.audio.interfaces import capture_channel, input_jack

    renderer = state.orchestrator.renderers["usb_input"]
    cfg = state.config_store.get()
    line = cfg.renderers.usb_input
    if not line.enabled:
        return "The Line / S/PDIF / USB input is off (Configure → Services)."
    if cfg.system.node_role == "slave_dba" or is_sub_receiver(cfg):
        return "This unit plays only what the Master sends."
    if not line.route_to_output or line.forward_aes67:
        return "The line input is sent on over AES67, which takes another path than this test."
    kind = renderer._effective_input_type(cfg, renderer._probe_hardware(cfg))
    target = profiles.profile_for_input(cfg, kind) if cfg.profiles.enabled else ""
    name = ""
    if target and cfg.profiles.get(target) is not None:
        name = cfg.profiles.get(target).name
        if target != cfg.profiles.active_id:
            cfg, _changes = profiles.switch(cfg, target)
    if not state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq):
        return "The line input goes to the output unchanged, without CamillaDSP."
    line = cfg.renderers.usb_input
    device, _label, rate, fmt = renderer.resolve_capture_target(cfg)
    jack = input_jack(device, line.input_port) if line.input_port else None
    first = capture_channel(device, jack) if jack is not None else 0
    count = capture_channels(device, rate)
    many = cfg if cfg.multichannel.enabled else camilladsp._wide_stereo(cfg)
    inputs, tap = [first, first + 1], False
    if many is not None:
        source = mc.build_multichannel_camilladsp_config(many, "input_b", capture_rate=rate, capture_device=device, capture_format=fmt, bridge=True, capture_channel_count=count, capture_first=first)
        tap = mc.dba_tap_active(many)
        if (lfe := mc.lfe_channel(many, device, first, count)) is not None:
            inputs.append(lfe)
    else:
        source = camilladsp.build_camilladsp_bridge_config(cfg.audio, cfg.volume, capture_device=device, capture_rate=rate, capture_format=fmt, eq_cfg=cfg.eq, capture_first=first)
    played = many or cfg
    v = cfg.volume
    level = camilladsp.percent_to_db(min(int(v.current_volume), camilladsp.get_effective_max_volume(v)), v.curve)
    return {
        "config": played.model_dump(mode="json"),
        "source": yaml.safe_dump(source, sort_keys=False),
        "volume": engine.state_text(Path("camilladsp.yml"), level, v.muted) if v.mode == "software" else None,
        "hold": False,
        "kind": "multichannel" if played.multichannel.enabled else "stereo",
        "mimo": False,
        "tap": tap,
        "rates": (rate,),
        "line": inputs,
        "about": f"{'S/PDIF' if kind == 'spdif' else 'Analog'} input at {rate / 1000:g} kHz" + (f", profile {name}" if name else "") + (", with an LFE channel" if len(inputs) > 2 else ""),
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
    result = await process("app.system.dsp_check", ask, stop, tell)
    if result is None:
        return None
    if extra and result["grade"] == "pass":
        result["grade"] = "warn"
    result["checks"] = [*first, *result["checks"], *extra]
    return result


async def process(module: str, ask: dict, stop: threading.Event, tell: Callable[[float, str], None], limit: float = LIMIT_S) -> dict | None:
    """Run ``module`` on the job ``ask`` in a process of its own, with low priority. None when it was stopped."""
    with tempfile.TemporaryDirectory(prefix="hydra_dsp_", dir=_folder()) as tmp:
        folder = Path(tmp)
        (folder / "job.json").write_text(json.dumps(ask), encoding="utf-8")
        threads = dict.fromkeys(("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"), "1")
        errors = folder / "errors.txt"
        proc = None
        try:
            with errors.open("wb") as err:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", module, tmp, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                    stderr=err, cwd=BACKEND, env={**os.environ, **threads}, start_new_session=True,
                )  # fmt: skip
                await asyncio.wait_for(_follow(proc, stop, tell), limit)
            if stop.is_set():
                return None
            if await proc.wait() or not (folder / "result.json").exists():
                logger.error("%s ended with %s: %s", module, proc.returncode, errors.read_text(errors="replace")[-2000:])
                raise RuntimeError("The check ended with an error. See the log.")
            return json.loads((folder / "result.json").read_text(encoding="utf-8"))
        except TimeoutError as exc:
            raise RuntimeError(f"The check took longer than {limit / 60:.0f} minutes.") from exc
        finally:
            if proc is not None and proc.returncode is None:
                os.killpg(proc.pid, signal.SIGKILL)  # and the CamillaDSP it started
                await proc.wait()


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
