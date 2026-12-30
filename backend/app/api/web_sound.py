"""Web addresses: playing, volume, audio settings, test tones, players and remote control."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import asdict
from pathlib import Path
from typing import Literal

from app.api.web_common import _background_tasks, _mark_log
from app.audio.alsa import (
    get_device_capabilities,
    invalidate_usb_cache,
    list_audio_devices,
    list_capture_devices,
)
from app.audio.camilladsp import (
    CAMILLA_WS_PORT,
    enforce_software_volume,
    get_effective_max_volume,
    get_hard_max_volume,
    safe_max_volume,
)
from app.audio.hotplug import describe_output, forget_identity, remember_identity
from app.audio.interfaces import set_up_if_new
from app.audio.pipeline import has_alsa_cdsp
from app.audio.profiles import status as dsp_profile_status
from app.audio.testtones import (
    MAX_TONE_BYTES,
    MAX_TONE_FILES,
    ToneLibrary,
    ToneLibraryError,
)
from app.config import (
    AudioOutputConfig,
    HydraConfig,
    IRConfig,
    RenderersConfig,
    SystemConfig,
    VolumeConfig,
    is_sub_receiver,
)
from app.features import (
    renderer_conflict,
)
from app.output import test_signal
from app.output import watch as output_check
from app.system import time_sync
from app.system.diagnostics import (
    XRUNS,
    CamillaLogWatcher,
    get_camilla_runtime,
    get_throttled,
)
from app.system.health import PEAKS, evaluate_health
from app.system.monitor import (
    get_cpu_temperature_c,
    get_system_metrics,
)
from app.system.os_tuning import CAMILLA_LOG_PATH
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

router = APIRouter()
logger = logging.getLogger("app.api.routes")


_camilla_log_watcher = CamillaLogWatcher(CAMILLA_LOG_PATH)


class VolumeSetRequest(BaseModel):
    volume: int


class RendererEventRequest(BaseModel):
    source: str
    event: str  # play | pause | stop | metadata | disconnect
    artist: str = ""
    title: str = ""
    album: str = ""
    artwork_url: str = ""
    incoming_format: str = ""
    incoming_rate: int | None = None
    incoming_bit_depth: int | None = None


class FlircLearnRequest(BaseModel):
    action: str  # vol_up | vol_down | mute
    mode: str | None = None  # optional override: flirc | gpio


class IRClearRequest(BaseModel):
    mode: str | None = None


@router.get("/status")
async def get_status(request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    state.orchestrator.refresh_outgoing_format(cfg)
    return {
        "stream": asdict(state.orchestrator.stream),
        "volume": cfg.volume.model_dump(),
        "effective_max_volume": get_effective_max_volume(cfg.volume),
        "hard_max_volume": get_hard_max_volume(),
        "audio": cfg.audio.model_dump(),
        "install_profile": cfg.system.install_profile,
        "system": get_system_metrics(),
        "network": state.network_manager.get_status(cfg.network),
        "dsp_active": state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq),
        "eq": cfg.eq.model_dump(),
        "usb_safety_muted": state.pipeline.requires_usb_safety_mute(cfg.audio, cfg.volume),
        "crossover_safety": _crossover_safety(cfg),
        "dsp_profile": dsp_profile_status(cfg),
        "hardware_volume_error": state.volume_controller.hardware_error,
        "volume_fallback_notice": state.volume_controller.fallback_notice,
        "test_tone_active": _is_test_tone_running(state),
        "test_tone_file": get_active_test_tone_file(state),
        "renderers": state.orchestrator.get_renderers_status(cfg),
        "bluetooth": state.orchestrator.renderers["bluetooth"].get_status(),
        "usb_input": state.orchestrator.renderers["usb_input"].get_status(cfg),
        "audio_health": await get_audio_health(state, cfg),
    }


_camilla_runtime_cache: dict = {"at": 0.0, "value": {"state": "not_running"}}


_proc_stat_prev: tuple[int, int] | None = None


_cpu_last: float | None = None


# Shortest span a CPU reading may cover, in /proc/stat ticks (100 per second per core).
_CPU_MIN_TICKS = 50 * (os.cpu_count() or 1)


def _read_private_cpu_percent() -> float | None:
    """Compute system CPU % from /proc/stat using a private baseline.

    Avoids psutil.cpu_percent(interval=None), whose module-global state gets
    reset by other callers (e.g. /api/system/metrics), causing bogus 100% spikes.
    """
    global _proc_stat_prev, _cpu_last
    try:
        with open("/proc/stat", encoding="ascii") as fh:
            first = fh.readline()
        if not first.startswith("cpu "):
            return None
        parts = [int(x) for x in first.split()[1:]]
        if len(parts) < 4:
            return None
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        total = sum(parts)
    except (OSError, ValueError):
        return None
    if _proc_stat_prev is None:
        _proc_stat_prev = (total, idle)
        return None
    prev_total, prev_idle = _proc_stat_prev
    dt = total - prev_total
    di = idle - prev_idle
    if dt < _CPU_MIN_TICKS:
        # Several readers (status page tabs, the health watch) can call milliseconds apart, where
        # one busy tick would read as 100%. Keep the last value until enough time has passed.
        return _cpu_last
    _proc_stat_prev = (total, idle)
    pct = (1.0 - max(0, di) / dt) * 100.0
    _cpu_last = round(max(0.0, min(100.0, pct)), 1)
    return _cpu_last


_line_slow_since: float | None = None


def _line_rate(state, camilla) -> dict | None:
    """The line input's real rate while it is far from the set one for 5 s, else None.

    Seen with two USB interfaces running at once on a Raspberry Pi 5: every second packet was lost.
    """
    global _line_slow_since
    line = state.orchestrator.renderers.get("usb_input")
    want = int(getattr(line, "active_capture_rate", 0) or 0) if getattr(line, "active_mode", "") == "dsp_bridge" else 0
    now = camilla.get("capture_rate") if isinstance(camilla, dict) else None
    if not want or not isinstance(now, (int, float)) or now <= 0 or abs(now / want - 1) < 0.1:
        _line_slow_since = None
        return None
    _line_slow_since = _line_slow_since or time.monotonic()
    return {"is": int(now), "set": want} if time.monotonic() - _line_slow_since >= 5 else None


async def get_audio_health(state=None, cfg: HydraConfig | None = None) -> dict:
    """XRUN tally, CamillaDSP load, Pi throttling flags and the overall green/yellow/red grade."""
    import time

    _camilla_log_watcher.poll()
    # Shared across /api/status and every open /ws/status tab: query CamillaDSP at most ~1/s.
    now = time.monotonic()
    if now - _camilla_runtime_cache["at"] >= 0.9:
        _camilla_runtime_cache["at"] = now
        _camilla_runtime_cache["value"] = await get_camilla_runtime(CAMILLA_WS_PORT)
    temp_c = get_cpu_temperature_c()
    cpu_pct = _read_private_cpu_percent()
    cam_val = _camilla_runtime_cache["value"]
    peaks = PEAKS.update(
        dsp_load=cam_val.get("processing_load") if isinstance(cam_val, dict) else None,
        temp_c=temp_c,
        cpu_pct=cpu_pct,
    )
    health = {
        "xruns": XRUNS.snapshot(),
        "camilladsp": cam_val,
        "throttled": await asyncio.to_thread(get_throttled),
        "peaks": peaks,
        "cpu_percent": cpu_pct,
        "temperature_c": temp_c,
    }
    if state is not None and cfg is not None:
        health["line_rate"] = _line_rate(state, cam_val)
        health["overall"] = evaluate_health(
            health,
            {"temperature_c": temp_c, "cpu_percent": cpu_pct},
            state.orchestrator.get_renderers_status(cfg),
            state.volume_controller.hardware_error or state.volume_controller.fallback_notice,
            loopback_fallback=_dsp_uses_loopback(state, cfg),
            rear_clock_off_s=state.slave_health.get_status().get("clock_off_s") if hasattr(state, "slave_health") else None,
            output_stopped=output_check.problem(cfg, state.pipeline.camilla.template_path),
            clock_unsynced=await asyncio.to_thread(_clock_unsynced, state),
        )
    return health


def _clock_unsynced(state) -> bool:
    """A rear or sub box gets its time from PTP, so network time says nothing there."""
    return not getattr(getattr(state, "ptp_manager", None), "ptp_sets_clock", False) and time_sync.unsynced()


def _dsp_uses_loopback(state, cfg: HydraConfig) -> bool:
    """True when DSP is required but alsa_cdsp is missing (Loopback fallback)."""
    from app.audio.camilladsp import has_alsa_cdsp

    if has_alsa_cdsp():  # cheap file check first; the normal case
        return False
    return bool(state.orchestrator.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq))


@router.post("/diagnostics/xruns/reset")
async def reset_xrun_counter() -> dict:
    _camilla_log_watcher.poll()
    XRUNS.reset()
    return {"ok": True}


@router.get("/config")
async def get_config(request: Request) -> dict:
    cfg: HydraConfig = request.app.state.config_store.get()
    data = cfg.legacy_dict()  # classic shape; the v2 shape is GET /api/v2/config
    # Mask passwords in GET response
    if data["renderers"]["spotify"]["password"]:
        data["renderers"]["spotify"]["password"] = "********"
    if data["renderers"]["qobuz"]["password"]:
        data["renderers"]["qobuz"]["password"] = "********"
    if data["network"]["wifi_password"]:
        data["network"]["wifi_password"] = "********"
    from app.system.os_tuning import get_os_optimization_status

    data["os_optimizations"] = get_os_optimization_status(cfg)
    return data


@router.get("/audio/devices")
async def get_audio_devices() -> list[dict]:
    return [asdict(d) for d in list_audio_devices()]


@router.get("/audio/capture-devices")
async def get_audio_capture_devices() -> dict:
    """List attached USB Audio capture interfaces (including Audinate Dante AVIO USB)."""
    devices = list_capture_devices()
    return {"status": "ok", "count": len(devices), "devices": devices}


def _crossover_safety(cfg: HydraConfig) -> list[dict]:
    from app.audio.multichannel import crossover_safety

    return crossover_safety(cfg)


def _is_test_tone_running(state) -> bool:
    proc = getattr(state, "test_tone_proc", None)
    return proc is not None and proc.poll() is None


def get_active_test_tone_file(state) -> str | None:
    """Name of the uploaded file being played, or None (built-in sine / nothing playing)."""
    if not _is_test_tone_running(state):
        return None
    return getattr(state, "test_tone_file", None)


def _stop_test_tone(state) -> None:
    import subprocess

    proc = getattr(state, "test_tone_proc", None)
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
    state.test_tone_proc = None
    state.test_tone_file = None


def _tone_library(request: Request) -> ToneLibrary:
    store = request.app.state.config_store
    return ToneLibrary(Path(store.path).parent / "test_tones")


# Seconds to wait after launching aplay so an immediate failure (bad device, busy,
# unsupported rate) is reported to the user instead of silently doing nothing.
_TONE_START_CHECK_S = 0.5


class TonePlayRequest(BaseModel):
    file: str | None = None  # uploaded WAV name; None = built-in 440 Hz sine
    # False (default): test volume is capped at 50 %. True: the cap is lifted and only
    # the max safety volume (max_volume / HYDRA_HARD_MAX_VOLUME) limits it.
    override_test_cap: bool = False
    mode: Literal["default", "sine", "pink_noise"] = "default"
    freq_hz: float | None = Field(default=None, ge=15.0, le=500.0)
    low_hz: float = Field(default=30.0, ge=15.0, le=200.0)
    high_hz: float = Field(default=80.0, ge=20.0, le=400.0)


class ToneUploadRequest(BaseModel):
    filename: str
    content_b64: str


@router.get("/audio/capabilities")
async def get_audio_capabilities(device_id: str) -> dict:
    return get_device_capabilities(device_id)


def _tone_library_payload(request: Request) -> dict:
    return {
        "files": _tone_library(request).list(),
        "max_files": MAX_TONE_FILES,
        "max_bytes": MAX_TONE_BYTES,
    }


@router.get("/audio/test-tones")
async def list_test_tones(request: Request) -> dict:
    return _tone_library_payload(request)


@router.post("/audio/test-tones")
async def upload_test_tone(payload: ToneUploadRequest, request: Request) -> dict:
    import base64
    import binascii

    # Reject oversized payloads before decoding them into memory.
    if len(payload.content_b64) > (MAX_TONE_BYTES * 4) // 3 + 8:
        raise HTTPException(
            status_code=413,
            detail=f"File too large (max {MAX_TONE_BYTES // (1024 * 1024)} MB).",
        )
    try:
        raw = base64.b64decode(payload.content_b64, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid base64 payload") from exc
    try:
        saved = await asyncio.to_thread(_tone_library(request).save, payload.filename, raw)
    except ToneLibraryError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"ok": True, "uploaded": saved, **_tone_library_payload(request)}


@router.delete("/audio/test-tones/{name}")
async def delete_test_tone(name: str, request: Request) -> dict:
    state = request.app.state
    lib = _tone_library(request)
    try:
        lib.resolve(name)
        if get_active_test_tone_file(state) == name:
            _stop_test_tone(state)
        lib.delete(name)
    except ToneLibraryError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"ok": True, **_tone_library_payload(request)}


@router.post("/audio/test-tone")
async def toggle_test_tone(request: Request, payload: TonePlayRequest | None = None) -> dict:
    """Start/stop the test signal: built-in 440 Hz sine or an uploaded WAV file.

    Both go through the normal renderer ALSA target, so resampling, software/hardware
    volume (and its max-volume cap), Room EQ and USB speaker protection all apply. The rules are in
    app.output.test_signal.
    """
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()

    if _is_test_tone_running(state):
        logger.info("test tone: stopped (%s)", get_active_test_tone_file(state) or "tone")
        _stop_test_tone(state)
        return {"ok": True, "playing": False, "file": None, "volume": cfg.volume.model_dump()}
    if locked := state.orchestrator.locked_by:
        raise HTTPException(status_code=409, detail=locked)

    tone_path: Path | None = None
    tone_name: str | None = None
    if payload is not None and payload.file:
        try:
            tone_path = _tone_library(request).resolve(payload.file)
        except ToneLibraryError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        tone_name = tone_path.name

    override = bool(payload is not None and payload.override_test_cap)
    try:
        quiet = test_signal.allowed(cfg, state.pipeline, state.volume_controller, override, whole_file=tone_path is not None)
    except test_signal.Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if cfg.volume.mode != "disabled":
        # set_volume() always clamps to the effective max (config max_volume and the OS-level
        # HYDRA_HARD_MAX_VOLUME), so test playback can never exceed the safety limit,
        # even when the 50 % test cap is overridden.
        await state.volume_controller.set_volume(
            test_signal.volume(cfg, override), cfg.audio, cfg.volume, unmute=True
        )
        state.config_store.save(cfg)

    target = test_signal.target(cfg, state.pipeline)
    if tone_path is not None:
        cmd = test_signal.file_command(target, tone_path)
    elif payload is not None and payload.mode == "pink_noise":
        cmd = test_signal.file_command(target, test_signal.pink_noise(cfg, payload.low_hz, payload.high_hz, quiet, _tone_library(request).dir))
        tone_name = f"Pink Noise ({payload.low_hz:g}-{payload.high_hz:g} Hz)"
    elif payload is not None and payload.mode == "sine" and payload.freq_hz is not None:
        cmd = test_signal.sine_command(cfg, target, payload.freq_hz, quiet)
        tone_name = f"Sine {payload.freq_hz:g} Hz"
    else:
        cmd = test_signal.sine_command(cfg, target, 440, quiet)
    # The rear node's low-delay receiver keeps the DAC open: free it for the length of the test.
    receiver = state.orchestrator.renderers.get("aes67")
    paused = await asyncio.to_thread(receiver.suspend) if hasattr(receiver, "suspend") else False
    try:
        state.test_tone_proc = await asyncio.to_thread(test_signal.start, cmd)
    except FileNotFoundError:
        if paused:
            receiver.resume()
        pkg = "aplay" if tone_path is not None else "speaker-test"
        raise HTTPException(status_code=500, detail=f"{pkg} (alsa-utils) is not installed")
    state.test_tone_file = tone_name
    logger.info("test tone: started %s on %s", tone_name or "440 Hz sine", target)
    run_name = tone_name or "440 Hz sine"
    await _mark_log(state, cfg, f"TEST RUN start: {run_name}{_test_run_context(cfg)}")
    watcher = asyncio.create_task(_watch_test_run(state, cfg, state.test_tone_proc, run_name, receiver if paused else None))
    _background_tasks.add(watcher)
    watcher.add_done_callback(_background_tasks.discard)

    if tone_path is not None:
        await asyncio.sleep(_TONE_START_CHECK_S)
        proc = state.test_tone_proc
        if proc.poll() is not None and proc.returncode != 0:
            err = ""
            try:
                err = (proc.stderr.read() or b"").decode("utf-8", "replace").strip()
            except Exception:
                pass
            state.test_tone_proc = None
            state.test_tone_file = None
            logger.warning("test tone: playback of %s failed: %s", tone_name, err or "aplay exited with an error")
            raise HTTPException(
                status_code=500,
                detail=f"Test tone playback failed: {err or 'aplay exited with an error'}",
            )
    return {"ok": True, "playing": True, "file": tone_name, "volume": cfg.volume.model_dump()}


@router.put("/config/audio")
async def update_audio_config(payload: AudioOutputConfig, request: Request) -> dict:
    state = request.app.state
    async with state.volume_controller._lock:
        cfg: HydraConfig = state.config_store.get()
        device_changed = (
            cfg.audio.device_id != payload.device_id
            or cfg.audio.device_name != payload.device_name
        )
        if device_changed:
            listed = await asyncio.to_thread(list_audio_devices)
            here = next((d.name for d in listed if d.id == payload.device_id), "")
            if here and payload.device_name != here and any(d.name == payload.device_name for d in listed):
                raise HTTPException(
                    status_code=409,
                    detail=f"The list of outputs is out of date: {payload.device_id} is now {here}. "
                    "Press 'Scan devices & capabilities' and choose the output again.",
                )
        # Which box this is comes from the box itself, never from the page: it may still hold
        # what it read about the DAC chosen before.
        previous = describe_output(cfg.audio)
        if device_changed:
            forget_identity(payload)
        else:
            payload.alsa_card_id, payload.usb_serial = cfg.audio.alsa_card_id, cfg.audio.usb_serial
        cfg.audio = payload
        if payload.device_id.startswith("hw:"):
            try:
                from app.audio.hotplug import disable_usb_audio_autosuspend

                card_idx = payload.device_id.split(":", 1)[1].split(",", 1)[0]
                await asyncio.to_thread(disable_usb_audio_autosuspend, int(card_idx))
                if device_changed or not cfg.audio.alsa_card_id:
                    remember_identity(cfg.audio)
            except Exception:
                pass
        if device_changed:
            logger.info("Output changed from %s to %s", previous, describe_output(cfg.audio))
            invalidate_usb_cache()
            await asyncio.to_thread(set_up_if_new, payload.device_id, state.config_store.path.parent / "focusrite_snapshots")
            cfg.volume.usb_disabled_confirmed = False
            cfg.volume.current_volume = state.volume_controller.clamp_volume(
                cfg.volume.power_on_volume, cfg.volume
            )
        state.config_store.save(cfg)
        if cfg.volume.mode == "hardware":
            await state.volume_controller._apply_locked(cfg.audio, cfg.volume)
        state.orchestrator.start_enabled_renderers(cfg)
        if cfg.volume.mode != "hardware":
            await state.volume_controller._apply_locked(cfg.audio, cfg.volume)
    return {
        "ok": True,
        "audio": cfg.audio.model_dump(),
        "usb_safety_muted": state.pipeline.requires_usb_safety_mute(cfg.audio, cfg.volume),
    }


@router.put("/config/volume")
async def update_volume_config(payload: VolumeConfig, request: Request) -> dict:
    state = request.app.state
    async with state.volume_controller._lock:
        cfg: HydraConfig = state.config_store.get()
        prev_mode = cfg.volume.mode
        # A request may carry only the changed fields: the others hold the model's defaults and
        # must not be compared, or setting the maximum would look like a mode change and cap it.
        sent = payload.model_fields_set
        mode_changed = "mode" in sent and prev_mode != payload.mode
        if "mode" in payload.model_fields_set:
            state.volume_controller.fallback_notice = None  # the user chose a mode again
        max_changed = "max_volume" in sent and cfg.volume.max_volume != payload.max_volume
        curve_changed = "curve" in sent and cfg.volume.curve != payload.curve
        if "mode" in payload.model_fields_set and payload.mode != "disabled":
            cfg.volume.usb_disabled_confirmed = False
        for field_name in payload.model_fields_set - {"usb_disabled_confirmed"}:  # has its own button
            if field_name in type(payload).model_fields:
                setattr(cfg.volume, field_name, getattr(payload, field_name))
        # Entering hardware or software control from any other mode starts from a safe ceiling. This
        # includes leaving "disabled", where the maximum is greyed out and may still read 100%.
        if mode_changed and cfg.volume.mode in ("hardware", "software"):
            safe_cap = 25 if cfg.volume.curve == "linear" else 70
            if cfg.volume.max_volume > safe_cap:
                cfg.volume.max_volume = safe_cap
                max_changed = True
        if curve_changed and cfg.volume.curve == "linear" and cfg.volume.max_volume > 25:
            cfg.volume.max_volume = 25
            max_changed = True
        cfg.volume.power_on_volume = state.volume_controller.clamp_volume(
            cfg.volume.power_on_volume, cfg.volume
        )
        cfg.volume.current_volume = state.volume_controller.clamp_volume(
            cfg.volume.current_volume, cfg.volume
        )
        fallback_error: str | None = enforce_software_volume(cfg) or None
        state.config_store.save(cfg)

        if cfg.volume.mode == "hardware":
            await state.volume_controller._apply_locked(cfg.audio, cfg.volume)
            if state.volume_controller.hardware_error:
                fallback_error = state.volume_controller.hardware_error
                logger.warning(
                    "Hardware mixer unavailable (%s); falling back to Software (CamillaDSP) volume control.",
                    fallback_error,
                )
                cfg.volume.mode = "software"
                state.config_store.save(cfg)
                mode_changed = True
        if (
            mode_changed
            or state.pipeline.requires_usb_safety_mute(cfg.audio, cfg.volume)
            or (cfg.volume.mode == "software" and has_alsa_cdsp() and (max_changed or curve_changed))
        ):
            state.orchestrator.start_enabled_renderers(cfg)
        elif cfg.volume.mode == "software" and (max_changed or curve_changed):
            state.orchestrator.pipeline.apply(
                cfg.audio,
                cfg.volume,
                capture_rate=state.orchestrator._active_capture_rate,
                eq_cfg=cfg.eq,
            )
        if cfg.volume.mode != "hardware":
            await state.volume_controller._apply_locked(cfg.audio, cfg.volume)
    return {
        "ok": True,
        "volume": cfg.volume.model_dump(),
        "usb_safety_muted": state.pipeline.requires_usb_safety_mute(cfg.audio, cfg.volume),
        "fallback_to_software": fallback_error is not None,
        "hardware_error": fallback_error,
    }


@router.post("/volume/confirm-usb-disabled")
async def confirm_usb_disabled(request: Request) -> dict:
    state = request.app.state
    async with state.volume_controller._lock:
        cfg: HydraConfig = state.config_store.get()
        if cfg.volume.mode != "disabled":
            raise HTTPException(status_code=409, detail="Volume is not set to Disabled, so there is nothing to confirm.")
        cfg.volume.usb_disabled_confirmed = True
        state.config_store.save(cfg)
        logger.info(
            "USB DAC speaker protection confirmed by user; enabling 0 dB bit-perfect pass-through on %s.",
            cfg.audio.device_id,
        )
        state.orchestrator.start_enabled_renderers(cfg)
        await state.volume_controller._apply_locked(cfg.audio, cfg.volume)
    return {
        "ok": True,
        "volume": cfg.volume.model_dump(),
        "usb_safety_muted": state.pipeline.requires_usb_safety_mute(cfg.audio, cfg.volume),
    }


@router.post("/volume/set")
async def set_volume(payload: VolumeSetRequest, request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    await state.volume_controller.set_volume(payload.volume, cfg.audio, cfg.volume)
    state.config_store.save(cfg)
    return {"ok": True, "volume": cfg.volume.model_dump()}


@router.post("/volume/mute")
async def toggle_mute(request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    await state.volume_controller.toggle_mute(cfg.audio, cfg.volume)
    state.config_store.save(cfg)
    return {"ok": True, "volume": cfg.volume.model_dump()}


@router.put("/config/renderers")
async def update_renderers_config(payload: RenderersConfig, request: Request) -> dict:
    state = request.app.state
    async with state.volume_controller._lock:
        return await _update_renderers_locked(payload, state)


async def _update_renderers_locked(payload: RenderersConfig, state) -> dict:
    cfg: HydraConfig = state.config_store.get()
    # Preserve existing passwords if masked placeholder is sent back
    if payload.spotify.password == "********":
        payload.spotify.password = cfg.renderers.spotify.password
    if payload.qobuz.password == "********":
        payload.qobuz.password = cfg.renderers.qobuz.password
    # Single source of truth: propagate Network name (hostname) to all renderers
    name = (cfg.network.hostname or "").strip() or "hydrasound"
    payload.device_name = name
    payload.spotify.device_name = name
    payload.qobuz.device_name = name
    payload.airplay.device_name = name
    payload.dlna.device_name = name
    payload.slimproto.device_name = name
    payload.googlecast.device_name = name
    payload.bluetooth.device_name = name
    previous_renderers = cfg.renderers.model_copy(deep=True)
    was_sub = is_sub_receiver(cfg)
    cfg.renderers = payload
    state.config_store.save(cfg)
    # Only restart the renderers whose own settings changed (others keep playing).
    if was_sub and not is_sub_receiver(cfg):
        # As a subwoofer receiver this box plays at 100% (the sender sets the volume). Now it plays
        # other sources itself again.
        cfg.volume.max_volume = min(cfg.volume.max_volume, safe_max_volume(cfg.volume))
        cfg.volume.current_volume = state.volume_controller.clamp_volume(min(cfg.volume.current_volume, cfg.volume.power_on_volume), cfg.volume)
        state.config_store.save(cfg)
        logger.info("No longer a subwoofer receiver: maximum volume set to %d%%, volume to %d%%.", cfg.volume.max_volume, cfg.volume.current_volume)
    if is_sub_receiver(cfg) != was_sub:
        await asyncio.to_thread(state.ptp_manager.sync, cfg)
        previous_renderers = None  # other sources and the DSP path change too
    state.orchestrator.start_enabled_renderers(cfg, previous_renderers=previous_renderers)
    await state.volume_controller._apply_locked(cfg.audio, cfg.volume, notify_client=False)
    return {"ok": True}


REMOTE_ACTIONS = (
    "vol_up", "vol_down", "mute", "mute_on", "mute_off",
    "input_select", "input_release", "input_toggle",
    "profile_music", "profile_home_theater", "profile_custom", "profile_cycle",
)


@router.post("/remote/{action}")
async def remote_button(action: str, request: Request) -> dict:
    """Press a remote-control button over the network: the same code as the IR key, no body needed."""
    if action not in REMOTE_ACTIONS:
        raise HTTPException(status_code=404, detail=f"Unknown action. Use one of: {', '.join(REMOTE_ACTIONS)}.")
    res = await request.app.state.remote_action(action, "Network")
    if not res.get("ok"):
        raise HTTPException(status_code=409, detail=res.get("error") or "The action failed.")
    return {**res, "action": action}


@router.post("/stream/release")
async def release_stream_lock(request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    state.orchestrator.force_release_lock(cfg)
    # A released line input must not leave its fixed movie level behind.
    await state.volume_controller.apply(cfg.audio, cfg.volume, notify_client=False)
    state.config_store.save(cfg)
    return {"ok": True}


@router.post("/internal/event")
async def internal_renderer_event(payload: RendererEventRequest, request: Request) -> dict:
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise HTTPException(status_code=403, detail="Internal events restricted to loopback")
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    return await state.orchestrator.handle_renderer_event(
        source=payload.source,
        event=payload.event,
        cfg=cfg,
        artist=payload.artist,
        title=payload.title,
        album=payload.album,
        artwork_url=payload.artwork_url,
        incoming_format=payload.incoming_format,
        incoming_rate=payload.incoming_rate,
        incoming_bit_depth=payload.incoming_bit_depth,
    )


@router.get("/internal/stream-lock")
async def internal_stream_lock(request: Request) -> dict:
    """Who holds the stream lock (loopback only). Lets network receivers (VBAN) wait politely."""
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise HTTPException(status_code=403, detail="Internal endpoint restricted to loopback")
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    return {
        "active_source": state.orchestrator.stream.active_source,
        "state": state.orchestrator.stream.state,
        "lock_mode": cfg.renderers.lock_mode,
    }


@router.get("/ir/status")
async def get_ir_status(request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    return {
        "config": cfg.ir.model_dump(),
        "flirc": state.ir_manager.get_flirc_status(),
        "gpio": state.ir_manager.get_gpio_status(cfg.ir),
        "activity": state.ir_manager.get_activity_log(),
    }


@router.put("/config/ir")
async def update_ir_config(payload: IRConfig, request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    if "gpio_keymap" not in payload.model_fields_set:
        payload.gpio_keymap = cfg.ir.gpio_keymap
    cfg.ir = payload
    state.config_store.save(cfg)
    gpio_res = state.ir_manager.apply_gpio_overlay(cfg.ir)
    return {"ok": True, "ir": cfg.ir.model_dump(), "gpio": gpio_res}


@router.post("/ir/learn")
async def learn_ir(payload: FlircLearnRequest, request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    mode = payload.mode or cfg.ir.mode
    if mode == "gpio":
        res = await asyncio.to_thread(
            state.ir_manager.learn_gpio_command,
            payload.action,
            cfg.ir.gpio_keymap,
        )
        if res.get("ok") and "scancode" in res:
            cfg.ir.gpio_keymap[payload.action] = int(res["scancode"])
            state.config_store.save(cfg)
        return res
    if mode == "flirc":
        return await asyncio.to_thread(state.ir_manager.learn_flirc_command, payload.action)
    return {"ok": False, "error": "Enable FLIRC or GPIO IR mode and save before learning."}


@router.post("/ir/clear")
async def clear_ir(request: Request, payload: IRClearRequest | None = None) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    mode = (payload.mode if payload else None) or cfg.ir.mode
    if mode == "gpio":
        cfg.ir.gpio_keymap = {}
        state.config_store.save(cfg)
        return {"ok": True, "message": "GPIO learned IR keys cleared."}
    if mode == "flirc":
        return await asyncio.to_thread(state.ir_manager.clear_flirc)
    return {"ok": False, "error": "Enable FLIRC or GPIO IR mode first."}


@router.post("/ir/flirc/learn")
async def learn_flirc_ir(payload: FlircLearnRequest, request: Request) -> dict:
    return await asyncio.to_thread(request.app.state.ir_manager.learn_flirc_command, payload.action)


@router.post("/ir/flirc/clear")
async def clear_flirc_ir(request: Request) -> dict:
    return await asyncio.to_thread(request.app.state.ir_manager.clear_flirc)


def _test_run_context(cfg: HydraConfig) -> str:
    if cfg.system.node_role != "master":
        return ""
    if not cfg.dba.enabled:
        return ", DBA OFF"
    return f", DBA ON (rear delay {cfg.dba.rear_delay_ms:.2f} ms, trim {cfg.dba.absorption_trim_db:+.1f} dB)"


async def _watch_test_run(state, cfg: HydraConfig, proc, name: str, paused_receiver=None) -> None:
    """Mark the end of a test signal, whether it finished by itself or was stopped."""
    started = time.monotonic()
    while proc.poll() is None:
        await asyncio.sleep(0.25)
    if paused_receiver is not None and not _is_test_tone_running(state):
        await asyncio.to_thread(paused_receiver.resume)
    await _mark_log(state, cfg, f"TEST RUN end: {name} after {time.monotonic() - started:.1f} s")


@router.put("/config/system")
async def update_system_config(payload: SystemConfig, request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    updates = payload.model_dump(exclude_unset=True)
    if "ui_preference" in updates:
        updates["ui_preference_chosen"] = True
    if updates:
        cfg.system = cfg.system.model_copy(update=updates)
    state.config_store.save(cfg)
    handler = getattr(state, "log_handler", None)
    if handler:
        handler.set_persistent(cfg.system.logging_enabled)
    return {"ok": True, "system": cfg.system.model_dump()}


class USBInputToggleRequest(BaseModel):
    active: bool


@router.get("/inputs/usb/status")
async def get_usb_input_status(request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    usb_in = state.orchestrator.renderers.get("usb_input")
    if usb_in is None:
        return {"enabled": False, "routing": False, "priority_locked": False}
    st = usb_in.get_status(cfg)
    st["priority_locked"] = bool(state.orchestrator.input_priority_locked)
    return st


@router.post("/inputs/usb/toggle")
async def toggle_usb_input_routing(payload: USBInputToggleRequest, request: Request) -> dict:
    """Activate (with priority lock) or release the Line / S/PDIF / USB / Dante AVIO input."""
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    usb_in = state.orchestrator.renderers.get("usb_input")
    if usb_in is None:
        raise HTTPException(status_code=404, detail="Input adapter unavailable")
    if payload.active and (conflict := renderer_conflict(cfg.system.install_profile, "usb_input")):
        raise HTTPException(status_code=409, detail=conflict)
    if payload.active:
        net_st = await asyncio.to_thread(state.network_manager.get_status, cfg.network)
        origin_ip = str(net_st.get("ip_address") or "127.0.0.1")
        ptp_st = state.ptp_manager.get_status_dict().get("status", {})
        gm_id = str(ptp_st.get("gm_id") or cfg.dba.ptp_gm_id or "")
        res = await usb_in.activate_routing(
            cfg,
            state.orchestrator,
            origin_ip=origin_ip,
            ptp_gm_id=gm_id,
            priority=True,
        )
        if not res.get("ok"):
            raise HTTPException(status_code=409, detail=str(res.get("error") or "Routing failed"))
        return {"status": "ok", **res}
    res = await usb_in.deactivate_routing(cfg, state.orchestrator)
    return {"status": "ok", **res}
