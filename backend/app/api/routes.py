"""FastAPI REST & internal hook routes for Hydra Sound."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from app.api.layouts import hidden_features
from app.audio.alsa import (
    format_named_alsa_device,
    get_device_capabilities,
    get_usb_device_identity,
    invalidate_usb_cache,
    list_audio_devices,
    list_capture_devices,
    plug_wrap_device,
    select_best_pcm_format,
)
from app.audio.camilladsp import (
    CAMILLA_WS_PORT,
    enforce_software_volume,
    get_effective_max_volume,
    get_hard_max_volume,
    safe_max_volume,
)
from app.audio.dba_analyzer import analyze_rew_dba, build_dba_filter_package_zip
from app.audio.dba_pipeline import (
    compute_rear_dba_delay_ms,
    compute_room_acoustics,
    drop_front_fir_compensation,
    rear_full_level_percent,
    render_rear_dba_camilladsp_yaml,
)
from app.audio.eq import (
    analyze_impulse_import,
    auto_eq_from_measurement,
    compute_max_boost_db,
    evaluate_bands_db,
    import_rephase_impulse,
    parse_rew_camilladsp_yaml,
    parse_rew_filter_text,
    parse_rew_measurement,
    target_curve_db,
)
from app.audio.interfaces import set_up_if_new
from app.audio.pipeline import has_alsa_cdsp
from app.audio.profiles import status as dsp_profile_status
from app.audio.testtones import (
    MAX_TONE_BYTES,
    MAX_TONE_FILES,
    ToneLibrary,
    ToneLibraryError,
    generate_bandlimited_pink_noise_wav_bytes,
)
from app.audio.vban import REVIEWED_UPSTREAM_VERSION, UPSTREAM_REPO
from app.config import (
    AudioOutputConfig,
    DBAConfig,
    EQBand,
    EQPreset,
    HydraConfig,
    IRConfig,
    NetworkConfig,
    PTPConfig,
    RenderersConfig,
    RoomEQConfig,
    SystemConfig,
    VolumeConfig,
    is_sub_receiver,
)
from app.features import (
    build_manifest,
    node_role_conflict,
    renderer_conflict,
    room_eq_conflict,
)
from app.renderers.aes67_tx import TEE_SOURCE
from app.system.backup import (
    create_backup_bytes,
    list_server_backups,
    resolve_server_backup,
    restore_backup_bytes,
    save_backup_to_server,
)
from app.system.confidence import result_lines
from app.system.dba_diag import clock_snapshot, collect_dba_diagnostics, delay_summary
from app.system.diagnostics import (
    XRUNS,
    CamillaLogWatcher,
    get_camilla_runtime,
    get_throttled,
)
from app.system.health import PEAKS, evaluate_health
from app.system.latency_report import latency_lines
from app.system.logheader import build_log_header
from app.system.monitor import (
    check_all_module_updates,
    get_app_version_info,
    get_cpu_temperature_c,
    get_installed_module_versions,
    get_module_update_status,
    get_os_package_update_status,
    get_pi_firmware_info,
    get_pi_hardware_info,
    get_ssh_status,
    get_system_metrics,
    get_upstream_review_status,
    install_github_release,
    list_github_releases,
    module_offered,
    set_ssh_credentials,
    set_ssh_enabled,
    start_module_update,
    start_os_package_update,
    update_pi_firmware,
)
from app.system.os_tuning import CAMILLA_LOG_PATH
from app.system.setup_report import setup_lines
from app.system.speedtest import (
    get_speed_test_status,
    list_test_interfaces,
    start_speed_test,
)
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api")
_background_tasks: set = set()  # keeps fire-and-forget tasks alive until they finish
logger = logging.getLogger(__name__)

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


class WiFiConnectRequest(BaseModel):
    ssid: str
    password: str = ""
    country: str = "US"


class SystemPowerRequest(BaseModel):
    action: str  # reboot | shutdown


class InstallReleaseRequest(BaseModel):
    tag: str


@router.get("/ui/manifest")
async def get_ui_manifest(request: Request) -> dict:
    """Feature manifest: profile + hardware + enabled state, for the v2 navigation."""
    return build_manifest(request.app.state.config_store.get(), hidden_features(request))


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
        )
    return health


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
QUIET_TONE_DB = -20.0  # about what the 50 % test cap does with volume control on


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
    volume (and its max-volume cap), Room EQ and USB speaker protection all apply.
    """
    import subprocess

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

    if state.pipeline.requires_usb_safety_mute(cfg.audio, cfg.volume):
        raise HTTPException(
            status_code=409,
            detail="Output is muted by USB speaker protection. Confirm 0 dB pass-through first.",
        )
    from app.audio import multichannel as mc_audio

    if mc_audio.has_crossover(cfg):
        # A crossover is set up: the signal must go through CamillaDSP (routing grid, crossover
        # filters, tweeter protection). Never straight to the DAC.
        if not cfg.multichannel.enabled or not state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq):
            raise HTTPException(
                status_code=409,
                detail="A speaker crossover is set up but multichannel processing is off: test signals are blocked so they cannot reach the drivers unfiltered.",
            )
        route = mc_audio.test_signal_routing(cfg)
        logger.info(
            "Test signal with crossover loaded, through CamillaDSP (Input A routing): %s",
            "; ".join(
                f"{r['name']} [{r['role']}] {r['where']}: {r['state']}"
                + (f" ({', '.join(r['filters'])})" if r["filters"] else "")
                + (f" - {r['detail']}" if r["detail"] and r["state"] != "plays" else "")
                for r in route
            ),
        )
    if cfg.volume.mode == "hardware" and state.volume_controller.hardware_error:
        raise HTTPException(status_code=409, detail=state.volume_controller.hardware_error)

    if cfg.volume.mode != "disabled":
        # set_volume() always clamps to the effective max (config max_volume and the OS-level
        # HYDRA_HARD_MAX_VOLUME), so test playback can never exceed the safety limit,
        # even when the 50 % test cap is overridden.
        override = bool(payload is not None and payload.override_test_cap)
        safe_vol = cfg.volume.current_volume if override else min(cfg.volume.current_volume, 50)
        await state.volume_controller.set_volume(
            safe_vol, cfg.audio, cfg.volume, unmute=True
        )
        state.config_store.save(cfg)

    # Volume Disabled: nothing turns the signal down, so the signal itself is made quieter.
    quiet = cfg.volume.mode == "disabled" and not (payload is not None and payload.override_test_cap)
    if quiet and tone_path is not None:
        raise HTTPException(
            status_code=409,
            detail="Volume control is Disabled, so this file would play at its full level. Turn the amplifier down, tick 'Allow above 50 %' and play it again.",
        )

    target = state.pipeline.get_renderer_alsa_device(cfg.audio, cfg.volume, cfg.eq)
    is_hdmi = "hdmi" in cfg.audio.device_name.lower()
    if target not in ("camilladsp",) and "loopback" not in target.lower():
        target = format_named_alsa_device(target, is_hdmi=is_hdmi)

    scale = ["-S", str(round(80 * 10 ** (QUIET_TONE_DB / 20)))] if quiet else []  # speaker-test's own level is 80 %
    if tone_path is not None:
        cmd = ["aplay", "-q", "-D", plug_wrap_device(target), str(tone_path)]
        stderr = subprocess.PIPE
    elif payload is not None and payload.mode == "pink_noise":
        from app.system.os_tuning import RUNTIME_DIR, ensure_runtime_dirs

        ensure_runtime_dirs()
        pink_rate = cfg.dba.aes67_sample_rate if cfg.system.node_role == "slave_dba" else 48000
        wav_bytes = generate_bandlimited_pink_noise_wav_bytes(
            low_hz=payload.low_hz,
            high_hz=payload.high_hz,
            duration_s=15.0,
            sample_rate=pink_rate,
            amplitude_db=-6.0 + (QUIET_TONE_DB if quiet else 0.0),
        )
        tmp_dir = RUNTIME_DIR if RUNTIME_DIR.is_dir() else _tone_library(request).dir
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_wav = tmp_dir / "dba_pink_noise.wav"
        tmp_wav.write_bytes(wav_bytes)
        cmd = ["aplay", "-q", "-D", plug_wrap_device(target), str(tmp_wav)]
        stderr = subprocess.PIPE
        tone_name = f"Pink Noise ({payload.low_hz:g}-{payload.high_hz:g} Hz)"
    elif payload is not None and payload.mode == "sine" and payload.freq_hz is not None:
        fmt = select_best_pcm_format(cfg.audio.device_id)
        if fmt == "S24_4_RJ_LE":
            fmt = "S24_LE"
        elif fmt not in ("S16_LE", "S24_3_LE", "S32_LE"):
            fmt = "S32_LE"
        cmd = ["speaker-test", "-D", target, "-c", "2", "-t", "sine", "-f", f"{payload.freq_hz:g}", "-F", fmt, *scale]
        stderr = subprocess.DEVNULL
        tone_name = f"Sine {payload.freq_hz:g} Hz"
    else:
        fmt = select_best_pcm_format(cfg.audio.device_id)
        if fmt == "S24_4_RJ_LE":
            fmt = "S24_LE"
        elif fmt not in ("S16_LE", "S24_3_LE", "S32_LE"):
            fmt = "S32_LE"
        cmd = ["speaker-test", "-D", target, "-c", "2", "-t", "sine", "-f", "440", "-F", fmt, *scale]
        stderr = subprocess.DEVNULL
    # The rear node's low-delay receiver keeps the DAC open: free it for the length of the test.
    receiver = state.orchestrator.renderers.get("aes67")
    paused = await asyncio.to_thread(receiver.suspend) if hasattr(receiver, "suspend") else False
    try:
        state.test_tone_proc = await asyncio.to_thread(
            subprocess.Popen,
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=stderr,
        )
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
        cfg.audio = payload
        if payload.device_id.startswith("hw:"):
            try:
                from app.audio.hotplug import disable_usb_audio_autosuspend

                card_idx = payload.device_id.split(":", 1)[1].split(",", 1)[0]
                await asyncio.to_thread(disable_usb_audio_autosuspend, int(card_idx))
                card_id, serial = get_usb_device_identity(card_idx)
                if card_id and not cfg.audio.alsa_card_id:
                    cfg.audio.alsa_card_id = card_id
                if serial and not cfg.audio.usb_serial:
                    cfg.audio.usb_serial = serial
            except Exception:
                pass
        if device_changed:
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
                logging.getLogger(__name__).warning(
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
        logging.getLogger(__name__).info(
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


@router.put("/config/network")
async def update_network_config(payload: NetworkConfig, request: Request) -> dict:
    import re

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    if payload.wifi_password == "********":
        payload.wifi_password = cfg.network.wifi_password
    payload.wifi_power_save = cfg.network.wifi_power_save  # only changed via its own endpoint
    payload.wifi_enabled = cfg.network.wifi_enabled
    payload.wifi_band = cfg.network.wifi_band
    # Normalize single consolidated Network name (RFC-1123: lowercase, digits, hyphens)
    raw_name = (payload.hostname or "").strip().lower()
    clean_name = re.sub(r"[^a-z0-9-]+", "-", raw_name).strip("-") or "hydrasound"
    payload.hostname = clean_name
    cfg.network = payload
    # Keep streaming renderers and Cluster Manager synced to the single Network name
    prev_renderers = cfg.renderers.model_copy(deep=True)
    name_changed = (
        cfg.renderers.device_name != clean_name
        or cfg.cluster.unit_name != clean_name
    )
    cfg.renderers.device_name = clean_name
    cfg.renderers.spotify.device_name = clean_name
    cfg.renderers.qobuz.device_name = clean_name
    cfg.renderers.airplay.device_name = clean_name
    cfg.renderers.dlna.device_name = clean_name
    cfg.renderers.slimproto.device_name = clean_name
    cfg.renderers.googlecast.device_name = clean_name
    cfg.renderers.bluetooth.device_name = clean_name
    cfg.cluster.unit_name = clean_name
    state.config_store.save(cfg)
    if name_changed:
        state.orchestrator.start_enabled_renderers(cfg, previous_renderers=prev_renderers)
    res = state.network_manager.apply(cfg.network)
    return {"ok": res["ok"], "details": res}


@router.get("/network/wifi/scan")
async def scan_wifi_networks(request: Request, country: str = "") -> list[dict]:
    cfg: HydraConfig = request.app.state.config_store.get()
    cc = (country or cfg.network.wifi_country or "US").strip().upper()
    return request.app.state.network_manager.scan_wifi(country=cc)


class WifiPowerSaveRequest(BaseModel):
    enabled: bool


class WifiBandRequest(BaseModel):
    band: Literal["auto", "2.4ghz", "5ghz"]


@router.get("/network/wifi/radio")
async def get_wifi_radio(request: Request) -> dict:
    cfg: HydraConfig = request.app.state.config_store.get()
    return await asyncio.to_thread(request.app.state.network_manager.get_wifi_radio_status, cfg.network)


@router.post("/network/wifi/radio")
async def set_wifi_radio(payload: WifiPowerSaveRequest, request: Request) -> dict:
    state = request.app.state
    res = await asyncio.to_thread(state.network_manager.set_wifi_radio, payload.enabled)
    if res.get("ok"):
        cfg: HydraConfig = state.config_store.get()
        cfg.network.wifi_enabled = payload.enabled
        state.config_store.save(cfg)
        res["status"] = await asyncio.to_thread(state.network_manager.get_wifi_radio_status, cfg.network)
    return res


@router.post("/network/wifi/band")
async def set_wifi_band(payload: WifiBandRequest, request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    res = await asyncio.to_thread(
        state.network_manager.set_wifi_band, payload.band, cfg.network.wifi_ssid
    )
    if res.get("ok"):
        cfg.network.wifi_band = payload.band
        state.config_store.save(cfg)
        res["status"] = await asyncio.to_thread(state.network_manager.get_wifi_radio_status, cfg.network)
    return res


@router.get("/network/wifi/power-save")
async def get_wifi_power_save(request: Request) -> dict:
    cfg: HydraConfig = request.app.state.config_store.get()
    return await asyncio.to_thread(request.app.state.network_manager.get_wifi_power_save, cfg.network)


@router.post("/network/wifi/power-save")
async def set_wifi_power_save(payload: WifiPowerSaveRequest, request: Request) -> dict:
    state = request.app.state
    res = await asyncio.to_thread(state.network_manager.set_wifi_power_save, payload.enabled)
    if res.get("ok"):
        cfg: HydraConfig = state.config_store.get()
        cfg.network.wifi_power_save = "on" if payload.enabled else "off"
        state.config_store.save(cfg)
        res["status"] = await asyncio.to_thread(state.network_manager.get_wifi_power_save, cfg.network)
    return res


@router.post("/network/wifi/connect")
async def connect_wifi_network(payload: WiFiConnectRequest, request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    password = (
        cfg.network.wifi_password
        if payload.password == "********"
        else payload.password
    )
    cfg.network.wifi_ssid = payload.ssid
    cfg.network.wifi_password = password
    cfg.network.wifi_country = (payload.country or "US").strip().upper()
    cfg.network.wifi_enabled = True
    state.config_store.save(cfg)
    return state.network_manager.connect_wifi(
        payload.ssid,
        password,
        country=cfg.network.wifi_country,
        band=cfg.network.wifi_band,
    )


@router.get("/system/version")
async def get_system_version(request: Request) -> dict:
    cfg: HydraConfig = request.app.state.config_store.get()
    return await get_app_version_info(
        request.app.version, configured_repo=cfg.system.github_repo
    )


def _read_camilladsp_log_lines(limit: int = 100) -> list[str]:

    cam_log = CAMILLA_LOG_PATH
    if not cam_log.is_file():
        return []
    try:
        raw_lines = [
            ln for ln in cam_log.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()
        ]
        return [f"[camilladsp] {ln}" for ln in raw_lines[-limit:]]
    except Exception:
        return []


def camilladsp_log_lines() -> list[str]:
    return _read_camilladsp_log_lines(limit=250)


@router.get("/system/logs")
async def get_system_logs(request: Request, limit: int = Query(2000, ge=1, le=20000)) -> dict:
    """The newest lines for the log page, which asks every few seconds. The download has them all."""
    cfg: HydraConfig = request.app.state.config_store.get()
    handler = getattr(request.app.state, "log_handler", None)
    cam_lines = _read_camilladsp_log_lines()
    if not handler:
        return {
            "lines": cam_lines,
            "count": len(cam_lines),
            "path": "",
            "persistent": cfg.system.logging_enabled,
        }
    lines = handler.get_lines()[-limit:] + cam_lines
    return {
        "lines": lines,
        "count": len(lines),
        "max_entries": handler.max_entries,
        "path": str(handler.log_path),
        "persistent": handler.is_persistent(),
        # The log in memory as it was at the last reboot or shutdown (seconds since 1970), if it was saved.
        "last_run": handler.last_run_time(),
    }


@router.get("/system/logs/last-run")
async def download_last_run(request: Request) -> FileResponse:
    handler = getattr(request.app.state, "log_handler", None)
    if handler is None or handler.last_run_time() is None:
        raise HTTPException(status_code=404, detail="No log was saved at the last reboot or shutdown.")
    return FileResponse(handler.last_run_path, media_type="text/plain", filename="hydrasound-last-run.log")


class LogMarkRequest(BaseModel):
    note: str = Field(default="", max_length=200)
    forward: bool = True  # also mark the paired rear node's log


async def _mark_log(state, cfg: HydraConfig, text: str, forward: bool = True) -> None:
    """Write a marker line, on a DBA Master also into the rear node's log so both line up."""
    text = " ".join(text.split())
    logging.getLogger(__name__).info("===== %s =====", text)
    if not (forward and cfg.system.node_role == "master" and cfg.dba.enabled and cfg.dba.paired_slave_ip):
        return
    from app.network.dba_discovery import push_slave_command

    async def send() -> None:
        try:
            await push_slave_command(
                cfg.dba.paired_slave_ip, 8000, "POST", "/api/system/logs/mark",
                {"note": f"(from Master) {text}"[:200], "forward": False},
                timeout_s=2.0,
            )  # fmt: skip
        except Exception as exc:
            logging.getLogger(__name__).debug("log marker not sent to the rear node: %s", exc)

    task = asyncio.create_task(send())  # never delays the test signal
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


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


@router.post("/system/logs/mark")
async def mark_system_log(payload: LogMarkRequest, request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    note = payload.note.strip() or "marked by the user"
    await _mark_log(state, cfg, f"MARK: {note}", forward=payload.forward)
    return {"ok": True}


@router.post("/system/logs/clear")
async def clear_system_logs(request: Request) -> dict:

    handler = getattr(request.app.state, "log_handler", None)
    if handler:
        handler.clear()
    cam_log = CAMILLA_LOG_PATH
    if cam_log.is_file():
        try:
            cam_log.write_text("", encoding="utf-8")
        except Exception:
            pass
    return {"ok": True}


async def _fetch_peer_logs(cfg: HydraConfig, tail: int = 10) -> tuple[list[tuple[str, list[str] | str]], list[tuple[str, str]]]:
    """Ask each known follower and paired rear DBA slave for its last ``tail`` log lines and a health line."""
    import asyncio

    import httpx

    targets: list[tuple[str, str, int]] = []
    seen_ips: set[str] = set()
    if cfg.cluster.role == "leader":
        for f in cfg.cluster.known_followers:
            ip = (f.ip or "").strip()
            if ip and ip not in seen_ips:
                seen_ips.add(ip)
                targets.append((f"{f.name or ip} ({ip}:{f.port})", ip, f.port))
    slave_ip = (cfg.dba.paired_slave_ip or "").strip()
    if cfg.system.node_role == "master" and slave_ip and slave_ip not in seen_ips:
        targets.append((f"rear DBA slave ({slave_ip}:8000)", slave_ip, 8000))
    if not targets:
        return [], []

    async def _one(label: str, ip: str, port: int) -> tuple[tuple[str, list[str] | str], tuple[str, str]]:
        log_entry: list[str] | str = "did not respond"
        health_entry = "did not respond"
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                res_log, res_st = await asyncio.gather(
                    client.get(f"http://{ip}:{port}/api/system/logs", params={"limit": tail}),
                    client.get(f"http://{ip}:{port}/api/status"),
                    return_exceptions=True,
                )
                if isinstance(res_log, httpx.Response):
                    if res_log.status_code != 200:
                        log_entry = f"did not respond (HTTP {res_log.status_code})"
                    else:
                        data = res_log.json()
                        raw_lines = data.get("lines") if isinstance(data, dict) else None
                        log_entry = [str(ln) for ln in raw_lines[-tail:]] if isinstance(raw_lines, list) else "did not respond (unexpected reply)"
                elif isinstance(res_log, httpx.TimeoutException):
                    log_entry = "did not respond (timeout)"
                if isinstance(res_st, httpx.Response) and res_st.status_code == 200:
                    st = res_st.json()
                    h = st.get("health") if isinstance(st, dict) else None
                    if isinstance(h, dict):
                        bits = []
                        if h.get("overall"):
                            ov = h["overall"]
                            bits.append(f"health={ov.get('status') if isinstance(ov, dict) else ov}")
                        if h.get("cpu_percent") is not None:
                            bits.append(f"cpu={h['cpu_percent']}%")
                        if h.get("temperature_c") is not None:
                            bits.append(f"temp={h['temperature_c']}C")
                        if h.get("throttled"):
                            bits.append(f"throttled={h['throttled']}")
                        health_entry = ", ".join(bits) or "online"
                    else:
                        health_entry = "online"
                elif isinstance(res_st, httpx.Response):
                    health_entry = f"did not respond (HTTP {res_st.status_code})"
                elif isinstance(res_st, httpx.TimeoutException):
                    health_entry = "did not respond (timeout)"
        except Exception:
            pass
        return (label, log_entry), (label, health_entry)

    results = await asyncio.gather(*(_one(lbl, ip, port) for lbl, ip, port in targets))
    return [r[0] for r in results], [r[1] for r in results]


@router.get("/system/logs/download")
async def download_system_logs(request: Request) -> PlainTextResponse:
    import asyncio

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    handler = getattr(state, "log_handler", None)
    lines = (handler.get_lines() if handler else []) + _read_camilladsp_log_lines(limit=250)
    version_info: dict = {}
    try:
        renderers = state.orchestrator.renderers
        version_info = await get_app_version_info(request.app.version, configured_repo=cfg.system.github_repo)
        header = build_log_header(
            cfg,
            renderers,
            version_info,
            await asyncio.to_thread(get_installed_module_versions, renderers),
            slimproto_build_options=renderers["slimproto"].get_build_options()
            if "slimproto" in renderers
            else None,
            pi_model=str(get_pi_hardware_info().get("model", "")),
            status_screen=state.kiosk_display.summary(cfg),
            screen_state=state.kiosk_rest.summary(cfg),
        )
    except Exception as exc:  # never let a diagnostics problem block the log download
        header = [f"# (diagnostic header unavailable: {exc})"]
    try:
        header = [*header, *await asyncio.to_thread(latency_lines, cfg, state.config_store.path.parent)]
    except Exception as exc:
        header = [*header, f"# (latency diagnostics unavailable: {exc})"]
    try:
        header = [*header, *result_lines(state.config_store.path.parent)]
    except Exception as exc:
        header = [*header, f"# (confidence test results unavailable: {exc})"]
    try:
        cluster = getattr(state, "cluster_manager", None)
        rew = getattr(state, "rew_link", None)
        rew_state = None
        if rew is not None:
            try:
                rew_state = rew.view()
            except Exception:
                rew_state = None
        ms = getattr(state, "measure_session", None)
        measure_info = None
        if ms is not None:
            try:
                measure_info = ms.view()
            except Exception:
                measure_info = None
        recent_actions = list(getattr(state, "recent_actions", ()))
        recent_warnings = [
            ln for ln in lines if any(tag in ln for tag in (" WARNING ", " ERROR ", " CRITICAL "))
        ][-10:]
        log_marks = [ln for ln in lines if "MARK:" in ln or "TEST RUN " in ln][-5:]
        config_diffs = list(getattr(state.config_store, "recent_diffs", ()))
        path_warnings: list[str] = []
        try:
            from app.audio import path_view

            pv = path_view.build(cfg, None)
            path_warnings = [f"[{w.get('level', 'warn')}] {w.get('text', '')}" for w in (pv.get("warnings") or [])]
        except Exception:
            pass
        follower_logs, follower_health = await _fetch_peer_logs(cfg, tail=10)
        header = [
            *header,
            *await asyncio.to_thread(
                setup_lines,
                cfg,
                renderers=state.orchestrator.renderers,
                follower_timings=cluster.follower_timings() if cluster else [],
                follower_logs=follower_logs,
                follower_health=follower_health,
                folder=state.config_store.path.parent,
                rew_link_state=rew_state,
                measure_info=measure_info,
                recent_actions=recent_actions,
                recent_warnings=recent_warnings,
                log_marks=log_marks,
                config_diffs=config_diffs,
                path_warnings=path_warnings,
                version_info=version_info,
            ),
        ]
    except Exception as exc:
        header = [*header, f"# (setup diagnostics unavailable: {exc})"]
    try:
        header = [*header, *await asyncio.to_thread(collect_dba_diagnostics, cfg)]
    except Exception as exc:
        header = [*header, f"# (DBA diagnostics unavailable: {exc})"]
    lines = [*header, "", *lines]
    content = "\n".join(lines) + "\n"
    return PlainTextResponse(
        content=content,
        media_type="text/plain",
        headers={"Content-Disposition": 'attachment; filename="hydrasound.log"'},
    )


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


@router.get("/system/releases")
async def get_system_releases(request: Request) -> list[dict]:
    cfg: HydraConfig = request.app.state.config_store.get()
    if not cfg.system.github_repo.strip():
        return []
    return await list_github_releases(cfg.system.github_repo)


@router.post("/system/install-release")
async def install_system_release(payload: InstallReleaseRequest, request: Request) -> dict:
    import asyncio
    import subprocess

    cfg: HydraConfig = request.app.state.config_store.get()
    repo = cfg.system.github_repo.strip()
    if not repo:
        raise HTTPException(status_code=400, detail="GitHub repository is not configured.")
    # git fetch/checkout can take minutes (2 x 180 s timeout); run it off the event loop so the API,
    # DBA heartbeat and WebSocket keep answering while a release installs.
    res = await asyncio.to_thread(install_github_release, repo, payload.tag, cfg.system.install_profile)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "Install failed"))

    async def _delayed_restart() -> None:
        await asyncio.sleep(0.5)
        try:
            await asyncio.to_thread(subprocess.Popen, ["systemctl", "restart", "hydrasound.service"])
        except Exception:
            pass

    asyncio.create_task(_delayed_restart())
    return res


@router.get("/system/hardware")
async def get_system_hardware() -> dict:
    import asyncio

    return await asyncio.to_thread(get_pi_hardware_info)


@router.get("/system/firmware")
async def get_system_firmware(refresh: bool = False) -> dict:
    import asyncio

    return await asyncio.to_thread(get_pi_firmware_info, refresh)


@router.post("/system/firmware/update")
async def update_system_firmware() -> dict:
    import asyncio

    return await asyncio.to_thread(update_pi_firmware)


@router.post("/system/os-update")
async def update_system_os() -> dict:
    return start_os_package_update()


@router.get("/system/os-update/status")
async def get_system_os_update_status() -> dict:
    return get_os_package_update_status()


class SpeedTestRequest(BaseModel):
    interface: str | None = None


@router.get("/system/speedtest/interfaces")
async def get_system_speedtest_interfaces() -> dict:
    return list_test_interfaces()


@router.post("/system/speedtest")
async def run_system_speedtest(req: SpeedTestRequest | None = None) -> dict:
    return await start_speed_test(req.interface if req else None)


@router.get("/system/speedtest/status")
async def get_system_speedtest_status() -> dict:
    return get_speed_test_status()


class SshToggleRequest(BaseModel):
    enabled: bool


class SshCredentialsRequest(BaseModel):
    username: str
    password: str


@router.get("/system/ssh")
async def get_system_ssh() -> dict:
    import asyncio

    return await asyncio.to_thread(get_ssh_status)


@router.post("/system/ssh/toggle")
async def toggle_system_ssh(payload: SshToggleRequest) -> dict:
    import asyncio

    return await asyncio.to_thread(set_ssh_enabled, payload.enabled)


@router.post("/system/ssh/credentials")
async def set_system_ssh_credentials(payload: SshCredentialsRequest) -> dict:
    import asyncio

    return await asyncio.to_thread(set_ssh_credentials, payload.username, payload.password)


class BackupRestoreRequest(BaseModel):
    force: bool = False


class BackupUploadRestoreRequest(BaseModel):
    filename: str = "backup.zip"
    content_b64: str
    force: bool = False


def _start_restored_volume_safely(current: HydraConfig, restored: HydraConfig) -> None:
    """A backup never makes this box louder: the lower of both limits, the power-on volume, and full
    level (volume Disabled) only where it is confirmed for this device now."""
    now, v = current.volume, restored.volume
    if v.mode != "disabled":
        v.max_volume = min(v.max_volume, get_effective_max_volume(now) if now.mode != "disabled" else safe_max_volume(v))
        if v.curve == "linear" and now.curve != "linear":
            v.max_volume = min(v.max_volume, safe_max_volume(v))
    v.power_on_volume = min(v.power_on_volume, get_effective_max_volume(v))
    v.current_volume = v.power_on_volume
    restored.profiles.own_volume = None

    def output(c: HydraConfig) -> tuple[bool, str]:
        return (True, c.multichannel.device_id) if c.multichannel.enabled else (False, c.audio.device_id)

    v.usb_disabled_confirmed = bool(now.mode == "disabled" and now.usb_disabled_confirmed and output(current) == output(restored))


async def _restore_backup(state, data: bytes, force: bool) -> dict:
    """Mute, put the backup in place, fade in at a safe volume."""
    cfg: HydraConfig = state.config_store.get()
    before = cfg.model_copy(deep=True)
    ver = await get_app_version_info(configured_repo=cfg.system.github_repo)
    volume = state.volume_controller
    await volume.begin_change(cfg.audio, cfg.volume)
    try:
        res = restore_backup_bytes(
            data,
            state.config_store,
            current_version=str(ver.get("app_version") or "unknown"),
            force=force,
            prepare=lambda c: _start_restored_volume_safely(before, c),
        )
        if res.get("ok"):
            line = state.orchestrator.renderers.get("usb_input")
            if line is not None and getattr(line, "active_routing", False):
                await line.deactivate_routing(before, state.orchestrator)
            restored_cfg = res.pop("config")
            state.config_store.save(restored_cfg)
            await _apply_restored_config(state, restored_cfg)
            v = restored_cfg.volume
            if v.mode != "disabled":
                res["volume_note"] = f"Volume starts at {v.current_volume}%, with a maximum of {v.max_volume}%."
        return res
    finally:
        cur: HydraConfig = state.config_store.get()
        await volume.end_change(cur.audio, cur.volume)


async def _apply_restored_config(state, restored_cfg: HydraConfig) -> None:
    handler = getattr(state, "log_handler", None)
    if handler:
        handler.set_persistent(restored_cfg.system.logging_enabled)
    if restored_cfg.system.node_role == "standalone":
        await asyncio.to_thread(state.ptp_manager.sync, restored_cfg)
    state.orchestrator.start_enabled_renderers(restored_cfg)
    await state.volume_controller.apply(restored_cfg.audio, restored_cfg.volume)
    if restored_cfg.multichannel.enabled:  # the senders of remote outputs, which used to wait for a restart
        from app.main import sync_multichannel_runtime

        await sync_multichannel_runtime(state, restored_cfg)


@router.get("/system/backups")
async def get_system_backups(request: Request) -> list[dict]:
    return list_server_backups(request.app.state.config_store)


@router.post("/system/backups/create")
async def create_system_backup(request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    ver = await get_app_version_info(configured_repo=cfg.system.github_repo)
    return save_backup_to_server(
        state.config_store,
        app_version=str(ver.get("app_version") or "unknown"),
        git_tag=str(ver.get("git_tag") or ""),
    )


@router.get("/system/backups/download")
async def download_current_system_backup(request: Request) -> Response:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    ver = await get_app_version_info(configured_repo=cfg.system.github_repo)
    filename, data = create_backup_bytes(
        state.config_store,
        app_version=str(ver.get("app_version") or "unknown"),
        git_tag=str(ver.get("git_tag") or ""),
    )
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/system/backups/{filename}/download")
async def download_server_system_backup(filename: str, request: Request) -> Response:
    try:
        target = resolve_server_backup(request.app.state.config_store, filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(
        content=target.read_bytes(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{target.name}"'},
    )


@router.delete("/system/backups/{filename}")
async def delete_server_system_backup(filename: str, request: Request) -> dict:
    try:
        target = resolve_server_backup(request.app.state.config_store, filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    target.unlink()
    return {"ok": True, "filename": target.name}


@router.post("/system/backups/{filename}/restore")
async def restore_server_system_backup(
    filename: str, payload: BackupRestoreRequest, request: Request
) -> dict:
    state = request.app.state
    try:
        target = resolve_server_backup(state.config_store, filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return await _restore_backup(state, target.read_bytes(), payload.force)


@router.post("/system/backups/restore-upload")
async def restore_uploaded_system_backup(
    payload: BackupUploadRestoreRequest, request: Request
) -> dict:
    import base64

    state = request.app.state
    try:
        raw_bytes = base64.b64decode(payload.content_b64)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid base64 backup payload") from exc

    return await _restore_backup(state, raw_bytes, payload.force)


@router.post("/system/power")
async def system_power_action(payload: SystemPowerRequest, request: Request) -> dict:
    import asyncio
    import subprocess

    if payload.action not in ("reboot", "shutdown"):
        raise HTTPException(status_code=400, detail="Action must be 'reboot' or 'shutdown'")

    cmd = ["systemctl", "reboot"] if payload.action == "reboot" else ["systemctl", "poweroff"]

    # A log that is only in RAM goes to disk now, and once more when Hydra closes, with the last lines.
    # A full or broken card must not stop the reboot: the user is told instead.
    log_saved, handler = True, getattr(request.app.state, "log_handler", None)
    logger.info("The user asked for a %s.", payload.action)
    if handler is not None:
        try:
            await asyncio.wait_for(asyncio.to_thread(handler.save_for_restart, camilladsp_log_lines()), timeout=10)
        except (OSError, TimeoutError) as exc:
            log_saved = False
            logger.warning("The log could not be saved before the %s: %s", payload.action, exc)
    request.app.state.powering_off = True

    async def _delayed_power() -> None:
        await asyncio.sleep(0.5)
        try:
            await asyncio.to_thread(subprocess.Popen, cmd)
        except Exception:
            request.app.state.powering_off = False

    asyncio.create_task(_delayed_power())
    return {"ok": True, "action": payload.action, "log_saved": log_saved}


@router.get("/modules/updates")
async def get_module_updates(request: Request) -> list[dict]:
    state = request.app.state
    return await check_all_module_updates(state.orchestrator.renderers, state.config_store.get())


@router.get("/modules/vban-upstream")
async def get_vban_upstream_status() -> dict:
    """Is there a VBAN release newer than the one the built-in receiver was reviewed against?"""
    return await get_upstream_review_status(UPSTREAM_REPO, REVIEWED_UPSTREAM_VERSION)


@router.get("/aes67/streams")
async def get_aes67_streams(request: Request) -> dict:
    """AES67 streams heard via SAP announcements while the AES67 receiver is running."""
    renderer = request.app.state.orchestrator.renderers.get("aes67")
    streams = renderer.get_discovered() if renderer is not None else []
    return {"streams": streams}


class USBInputToggleRequest(BaseModel):
    active: bool


@router.get("/bluetooth/status")
async def get_bluetooth_status(request: Request) -> dict:
    bt = request.app.state.orchestrator.renderers.get("bluetooth")
    return bt.get_status() if bt is not None else {"installed": False, "running": False}


@router.post("/bluetooth/pair")
async def trigger_bluetooth_pairing(request: Request, timeout_sec: int = 60) -> dict:
    """Open a discoverable Bluetooth pairing window for inbound A2DP connections."""
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    bt = state.orchestrator.renderers.get("bluetooth")
    if bt is None or not bt.is_enabled(cfg):
        raise HTTPException(
            status_code=409, detail="Enable Bluetooth (A2DP) in Services before pairing."
        )
    res = await bt.trigger_pairing_window(
        duration_sec=max(10, min(300, timeout_sec)),
        auto_trust=cfg.renderers.bluetooth.auto_trust,
    )
    if not res.get("ok"):
        raise HTTPException(
            status_code=500, detail=str(res.get("error") or "Bluetooth pairing failed")
        )
    return {"status": "ok", "message": f"Pairing mode enabled for {timeout_sec} seconds.", **res}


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


@router.get("/modules/update/status")
async def get_module_update_progress() -> dict:
    return get_module_update_status()


@router.post("/modules/{module_id}/update")
async def trigger_module_update(module_id: str, request: Request) -> dict:
    import asyncio

    state = request.app.state
    loop = asyncio.get_running_loop()

    if not module_offered(state.config_store.get(), module_id):
        raise HTTPException(status_code=404, detail="Not available in this install profile")
    if module_id == "camilladsp":
        state.pipeline.camilla.stop()

        def _finish_camilla(_ok: bool) -> None:
            async def _restore() -> None:
                cur_cfg: HydraConfig = state.config_store.get()
                state.orchestrator.start_enabled_renderers(cur_cfg)
                await state.volume_controller.apply(cur_cfg.audio, cur_cfg.volume)

            asyncio.run_coroutine_threadsafe(_restore(), loop)

        return start_module_update(
            "camilladsp",
            "scripts/modules/update_camilladsp.sh",
            display_name="CamillaDSP (64-bit DSP Engine)",
            on_complete=_finish_camilla,
        )

    if module_id == "scarlett2":
        return start_module_update(
            "scarlett2",
            "scripts/modules/update_scarlett2.sh",
            display_name="Focusrite Scarlett2 CLI",
        )

    if module_id == "fcp":
        return start_module_update(
            "fcp",
            "scripts/modules/update_fcp.sh",
            display_name="Focusrite 4th Gen FCP (16i16 / 18i16 / 18i20)",
        )

    renderers = state.orchestrator.renderers
    if module_id not in renderers:
        raise HTTPException(status_code=404, detail="Unknown module")
    adapter = renderers[module_id]
    if adapter.meta.builtin:
        raise HTTPException(
            status_code=400, detail=f"{adapter.meta.display_name} is built in and has no separate update"
        )
    adapter.stop()

    def _finish_renderer(_ok: bool) -> None:
        cur_cfg: HydraConfig = state.config_store.get()
        if adapter.is_enabled(cur_cfg) and not state.orchestrator.locked_by:
            adapter.start(cur_cfg, state.orchestrator._current_alsa_device)

    return start_module_update(
        module_id,
        adapter.meta.update_script,
        display_name=adapter.meta.display_name,
        on_complete=_finish_renderer,
    )


class EQFilterImportRequest(BaseModel):
    preset_id: str | None = None
    preset_name: str = "REW EQ"
    channel: str = "both"  # both | left | right
    content: str
    replace_channel: bool = True


class EQMeasurementImportRequest(BaseModel):
    preset_id: str | None = None
    preset_name: str = "REW Auto-EQ"
    channel: str = "both"
    target_curve: str = "harman"  # harman | flat
    content: str


class EQImpulseImportRequest(BaseModel):
    preset_id: str | None = None
    preset_name: str = "FIR Impulse"
    side: str = "stereo"  # stereo | left | right
    filename: str
    content_b64: str
    sample_rate: int = 44100


class EQPreviewRequest(BaseModel):
    bands: list[EQBand] = []
    target_curve: str = "harman"
    impulse_peak_gain_db: float = 0.0


def _impulse_source_name(filename: str) -> str:
    """File name (no folders, no control characters) to show for an imported impulse."""
    name = Path(filename.replace("\\", "/")).name
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    return name[:200] or "unknown"


def _slugify_preset_id(name: str) -> str:
    import re
    import uuid

    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return f"{slug or 'preset'}-{uuid.uuid4().hex[:6]}"


async def _drop_front_fir_from_rear_delay(state, cfg: HydraConfig, push_to_slave: bool = True) -> None:
    """Take the front FIR's latency out of a rear delay saved by v6.8.25 or older (see dba_pipeline)."""
    from app.network.dba_discovery import push_slave_command

    before = delay_summary(cfg.dba)
    if not drop_front_fir_compensation(cfg.dba):
        return
    state.config_store.save(cfg)
    logger.info("DBA delay: the rear copy already contains the front FIR, so its latency is no longer added. Before: %s; now: %s", before, delay_summary(cfg.dba))
    if push_to_slave and cfg.system.node_role == "master" and cfg.dba.enabled and cfg.dba.paired_slave_ip:
        try:
            await push_slave_command(
                cfg.dba.paired_slave_ip,
                8000,
                "PUT",
                "/api/dba/profile",
                cfg.dba.model_dump(),
            )
        except Exception as exc:
            logger.warning("DBA rear delay push to Slave %s failed: %s", cfg.dba.paired_slave_ip, exc)


async def _apply_eq_change_locked(state, cfg: HydraConfig, was_dsp: bool) -> None:
    state.config_store.save(cfg)
    now_dsp = state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
    swapped_live = False
    if was_dsp == now_dsp and now_dsp and has_alsa_cdsp() and cfg.volume.mode == "software":
        # Fade out, swap only the EQ/FIR filters inside the running CamillaDSP, fade back
        # in: the stream (e.g. a Qobuz cast) keeps playing. Any failure falls back to the
        # full restart below, which also restores the volume.
        try:
            swapped_live = await state.pipeline.camilla.swap_dsp_config_live(
                cfg.audio, cfg.volume, cfg.eq
            )
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Live EQ swap failed (%s); restarting the renderers instead.", exc
            )
    if not swapped_live and (was_dsp != now_dsp or (now_dsp and has_alsa_cdsp())):
        state.orchestrator.start_enabled_renderers(cfg)
    elif not swapped_live and now_dsp:
        state.orchestrator.pipeline.apply(
            cfg.audio,
            cfg.volume,
            capture_rate=state.orchestrator._active_capture_rate,
            eq_cfg=cfg.eq,
        )
    if cfg.volume.mode != "hardware":
        await state.volume_controller._apply_locked(cfg.audio, cfg.volume)
    await _drop_front_fir_from_rear_delay(state, cfg)


@router.get("/eq")
async def get_eq_config(request: Request) -> dict:
    cfg: HydraConfig = request.app.state.config_store.get()
    return cfg.eq.model_dump()


@router.put("/eq")
async def update_eq_config(payload: RoomEQConfig, request: Request) -> dict:
    state = request.app.state
    async with state.volume_controller._lock:
        cfg: HydraConfig = state.config_store.get()
        if (conflict := room_eq_conflict(cfg.system.install_profile)) is not None:
            raise HTTPException(status_code=400, detail=conflict)
        was_dsp = state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
        cfg.eq = payload
        await _apply_eq_change_locked(state, cfg, was_dsp)
    return {
        "ok": True,
        "eq": cfg.eq.model_dump(),
        "dsp_active": state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq),
    }


@router.post("/eq/presets")
async def save_eq_preset(payload: EQPreset, request: Request) -> dict:
    state = request.app.state
    async with state.volume_controller._lock:
        cfg: HydraConfig = state.config_store.get()
        was_dsp = state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
        if not payload.id:
            payload.id = _slugify_preset_id(payload.name)
        idx = next((i for i, p in enumerate(cfg.eq.presets) if p.id == payload.id), None)
        if idx is not None:
            cfg.eq.presets[idx] = payload
        else:
            cfg.eq.presets.append(payload)
        cfg.eq.active_preset_id = payload.id
        await _apply_eq_change_locked(state, cfg, was_dsp)
    return {"ok": True, "preset": payload.model_dump(), "eq": cfg.eq.model_dump()}


@router.delete("/eq/presets/{preset_id}")
async def delete_eq_preset(preset_id: str, request: Request) -> dict:
    from pathlib import Path

    state = request.app.state
    async with state.volume_controller._lock:
        cfg: HydraConfig = state.config_store.get()
        was_dsp = state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
        target = next((p for p in cfg.eq.presets if p.id == preset_id), None)
        if target is None:
            raise HTTPException(status_code=404, detail="Preset not found")
        for imp in (target.left_impulse_path, target.right_impulse_path):
            if imp:
                try:
                    Path(imp).unlink(missing_ok=True)
                except Exception:
                    pass
        cfg.eq.presets = [p for p in cfg.eq.presets if p.id != preset_id]
        if cfg.eq.active_preset_id == preset_id:
            cfg.eq.active_preset_id = cfg.eq.presets[0].id if cfg.eq.presets else None
            if not cfg.eq.active_preset_id:
                cfg.eq.enabled = False
        await _apply_eq_change_locked(state, cfg, was_dsp)
    return {"ok": True, "eq": cfg.eq.model_dump()}


@router.post("/eq/import/filters")
async def import_eq_filters(payload: EQFilterImportRequest, request: Request) -> dict:
    channel = payload.channel if payload.channel in ("both", "left", "right") else "both"
    bands = parse_rew_filter_text(payload.content, channel=channel)
    if not bands:
        try:
            bands = parse_rew_camilladsp_yaml(payload.content, channel=channel)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid YAML filter file: {exc}") from exc
    if not bands:
        raise HTTPException(
            status_code=400,
            detail="No valid REW Filter text or CamillaDSP Biquad YAML filters found.",
        )

    state = request.app.state
    async with state.volume_controller._lock:
        cfg: HydraConfig = state.config_store.get()
        was_dsp = state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
        preset = next((p for p in cfg.eq.presets if p.id == payload.preset_id), None) if payload.preset_id else None
        if preset is None:
            preset = EQPreset(
                id=_slugify_preset_id(payload.preset_name),
                name=payload.preset_name.strip() or "REW EQ",
                source_type="rew_filters",
                bands=bands[:24],
            )
            cfg.eq.presets.append(preset)
        else:
            preset.source_type = "rew_filters"
            if payload.replace_channel:
                kept = [b for b in preset.bands if b.channel != channel]
                preset.bands = (kept + bands)[:24]
            else:
                preset.bands = (preset.bands + bands)[:24]
        cfg.eq.active_preset_id = preset.id
        await _apply_eq_change_locked(state, cfg, was_dsp)
    return {"ok": True, "imported_count": len(bands), "preset": preset.model_dump(), "eq": cfg.eq.model_dump()}


@router.post("/eq/import/measurement")
async def import_eq_measurement(payload: EQMeasurementImportRequest, request: Request) -> dict:
    channel = payload.channel if payload.channel in ("both", "left", "right") else "both"
    target_curve = "flat" if payload.target_curve == "flat" else "harman"
    try:
        freqs, spl = parse_rew_measurement(payload.content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    bands, prev_f, prev_s = auto_eq_from_measurement(
        freqs, spl, target_curve=target_curve, channel=channel, max_bands=10
    )
    state = request.app.state
    async with state.volume_controller._lock:
        cfg: HydraConfig = state.config_store.get()
        was_dsp = state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
        preset = next((p for p in cfg.eq.presets if p.id == payload.preset_id), None) if payload.preset_id else None
        if preset is None:
            preset = EQPreset(
                id=_slugify_preset_id(payload.preset_name),
                name=payload.preset_name.strip() or "REW Auto-EQ",
                source_type="rew_measurement_auto",
                target_curve=target_curve,
                bands=bands,
                measurement_freqs=prev_f,
                measurement_spl=prev_s,
            )
            cfg.eq.presets.append(preset)
        else:
            preset.source_type = "rew_measurement_auto"
            preset.target_curve = target_curve
            kept = [b for b in preset.bands if b.channel != channel]
            preset.bands = (kept + bands)[:24]
            preset.measurement_freqs = prev_f
            preset.measurement_spl = prev_s
        cfg.eq.active_preset_id = preset.id
        await _apply_eq_change_locked(state, cfg, was_dsp)
    return {"ok": True, "imported_count": len(bands), "preset": preset.model_dump(), "eq": cfg.eq.model_dump()}


def _find_fir_preset(cfg: HydraConfig, payload: EQImpulseImportRequest) -> EQPreset | None:
    """Locate the preset a FIR import belongs to: by id, else by identical FIR preset name.

    Matching by name lets the user import the Left file and then the Right file into
    one preset instead of creating two one-sided presets.
    """
    if payload.preset_id:
        return next((p for p in cfg.eq.presets if p.id == payload.preset_id), None)
    name = payload.preset_name.strip().lower()
    if not name:
        return None
    return next(
        (p for p in cfg.eq.presets if p.source_type == "rephase_fir" and p.name.strip().lower() == name),
        None,
    )


def _analyze_fir_payload(payload: EQImpulseImportRequest, raw: bytes, cfg: HydraConfig,
                         preset: EQPreset | None) -> dict:
    """Run the FIR compatibility checks for every channel this import would touch."""
    from pathlib import Path

    output_rate = cfg.audio.resample_rate if cfg.audio.resample_enabled else None
    if payload.side == "stereo":
        runs = [{"channel_idx": 0, "stereo_request": True}, {"channel_idx": 1, "stereo_request": True}]
    else:
        # A stereo file imported as "right" uses its right channel; mono files fall back to channel 0.
        idx = 1 if payload.side == "right" else 0
        other_side = None
        if preset is not None:
            other_path = preset.right_impulse_path if payload.side == "left" else preset.left_impulse_path
            if other_path and Path(other_path).exists():
                other_side = (Path(other_path), preset.impulse_sample_rate)
        runs = [{"channel_idx": idx, "other_side": other_side}]

    merged: dict = {"ok": True, "issues": [], "summary": {}}
    seen: set = set()
    for run in runs:
        rep = analyze_impulse_import(
            raw, payload.filename, sample_rate=payload.sample_rate, output_rate=output_rate, **run
        )
        merged["summary"] = merged["summary"] or rep["summary"]
        for issue in rep["issues"]:
            key = (issue["code"], issue["detail"])
            if key not in seen:
                seen.add(key)
                merged["issues"].append(issue)
        merged["ok"] = merged["ok"] and rep["ok"]
    merged["issues"].sort(key=lambda i: {"error": 0, "warning": 1, "info": 2}[i["level"]])
    return merged


@router.post("/eq/import/impulse/check")
async def check_eq_impulse(payload: EQImpulseImportRequest, request: Request) -> dict:
    """Dry run: report FIR file compatibility problems without importing anything."""
    import base64

    try:
        raw = base64.b64decode(payload.content_b64)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid base64 impulse payload") from exc
    cfg: HydraConfig = request.app.state.config_store.get()
    report = _analyze_fir_payload(payload, raw, cfg, _find_fir_preset(cfg, payload))
    return {"ok": True, "report": report}


@router.post("/eq/import/impulse")
async def import_eq_impulse(payload: EQImpulseImportRequest, request: Request) -> dict:
    import base64

    try:
        raw = base64.b64decode(payload.content_b64)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid base64 impulse payload") from exc

    state = request.app.state
    async with state.volume_controller._lock:
        cfg: HydraConfig = state.config_store.get()
        was_dsp = state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
        preset = _find_fir_preset(cfg, payload)

        report = _analyze_fir_payload(payload, raw, cfg, preset)
        if not report["ok"]:
            first = next(i for i in report["issues"] if i["level"] == "error")
            raise HTTPException(
                status_code=400,
                detail={
                    "message": f"{first['title']}: {first['detail']} {first['fix']}".strip(),
                    "report": report,
                },
            )

        if preset is None:
            preset = EQPreset(
                id=_slugify_preset_id(payload.preset_name),
                name=payload.preset_name.strip() or "FIR Impulse",
                source_type="rephase_fir",
            )
            cfg.eq.presets.append(preset)
        else:
            preset.source_type = "rephase_fir"

        source_name = _impulse_source_name(payload.filename)
        try:
            if payload.side == "stereo":
                lp, sr, taps, peak_l = import_rephase_impulse(
                    raw, payload.filename, preset.id, "left", sample_rate=payload.sample_rate, channel_idx=0
                )
                rp, _, _, peak_r = import_rephase_impulse(
                    raw, payload.filename, preset.id, "right", sample_rate=payload.sample_rate, channel_idx=1
                )
                preset.left_impulse_path = str(lp)
                preset.right_impulse_path = str(rp)
                preset.left_impulse_source = source_name
                preset.right_impulse_source = source_name
                preset.impulse_sample_rate = sr
                preset.impulse_taps = taps
                preset.impulse_peak_gain_db = max(peak_l, peak_r)
            elif payload.side == "left":
                lp, sr, taps, peak_l = import_rephase_impulse(
                    raw, payload.filename, preset.id, "left", sample_rate=payload.sample_rate, channel_idx=0
                )
                preset.left_impulse_path = str(lp)
                preset.left_impulse_source = source_name
                preset.impulse_sample_rate = sr
                preset.impulse_taps = taps
                preset.impulse_peak_gain_db = max(preset.impulse_peak_gain_db, peak_l)
            else:
                rp, sr, taps, peak_r = import_rephase_impulse(
                    raw, payload.filename, preset.id, "right", sample_rate=payload.sample_rate, channel_idx=1
                )
                preset.right_impulse_path = str(rp)
                preset.right_impulse_source = source_name
                preset.impulse_sample_rate = sr
                preset.impulse_taps = taps
                preset.impulse_peak_gain_db = max(preset.impulse_peak_gain_db, peak_r)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        cfg.eq.active_preset_id = preset.id
        await _apply_eq_change_locked(state, cfg, was_dsp)
    return {"ok": True, "preset": preset.model_dump(), "eq": cfg.eq.model_dump(), "impulse_report": report}


@router.post("/eq/preview")
async def preview_eq_response(payload: EQPreviewRequest) -> dict:
    grid = [20.0 * (1000.0 ** (i / 159.0)) for i in range(160)]
    left = evaluate_bands_db(payload.bands, "left", grid)
    right = evaluate_bands_db(payload.bands, "right", grid)
    tgt = target_curve_db(grid, payload.target_curve)
    headroom = max(
        compute_max_boost_db(payload.bands, "left", payload.impulse_peak_gain_db),
        compute_max_boost_db(payload.bands, "right", payload.impulse_peak_gain_db),
    )
    return {
        "freqs": [round(float(x), 2) for x in grid],
        "biquad_left": [round(float(x), 2) for x in left],
        "biquad_right": [round(float(x), 2) for x in right],
        "target": [round(float(x), 2) for x in tgt],
        "headroom_db": headroom,
    }


# ---------------------------------------------------------------------------
# Double Bass Array (DBA) & IEEE 1588v2 PTP Endpoints
# ---------------------------------------------------------------------------


class DBAConfigUpdateRequest(BaseModel):
    node_role: Literal["standalone", "master", "slave_dba"] | None = None
    ptp: PTPConfig | None = None
    dba: DBAConfig | None = None
    recompute_delay: bool = False


class DBAOSTuningRequest(BaseModel):
    enabled: bool
    interface: str = "eth0"
    disable_wifi_bt: bool = False


class OSOptimizationsRequest(BaseModel):
    disable_wifi_bt: bool = False
    zram_enabled: bool = False
    headless_gpu_mem: bool = False


class DBAPairRequest(BaseModel):
    # Master -> initiate pairing with target_ip
    target_ip: str | None = None
    target_port: int = 8000
    # Slave <- receive pairing from Master
    master_ip: str | None = None
    master_uuid: str | None = None
    ptp_gm_id: str = ""
    ptp_domain: int = 0
    aes67_multicast_group: str = "239.69.10.1"
    aes67_port: int = 5004
    aes67_sample_rate: int = 96000
    aes67_encoding: Literal["L16", "L24"] = "L24"
    aes67_link_offset_ms: float = 3.0


class DBAAnalyzeRequest(BaseModel):
    left_txt: str = ""
    right_txt: str = ""
    rear_txt: str | None = None
    left_filename: str = "Left_with_Subs.txt"
    right_filename: str = "Right_with_Subs.txt"
    rear_filename: str = ""
    use_saved: bool = False
    room_length_m: float = Field(default=6.0, ge=1.0, le=30.0)
    room_width_m: float = Field(default=4.5, ge=1.0, le=30.0)
    room_height_m: float = Field(default=2.4, ge=1.5, le=10.0)
    rear_sub_count: Literal[1, 2, 4] = 1
    asymmetric_rear_sub: bool = False


def _dba_sweeps_dir(state) -> Path:
    return state.config_store.path.parent / "dba_sweeps"


def _has_saved_dba_sweeps(state) -> bool:
    sdir = _dba_sweeps_dir(state)
    return (sdir / "left.txt").is_file() and (sdir / "right.txt").is_file()


class DBANudgeRequest(BaseModel):
    rear_delay_ms: float | None = Field(default=None, ge=0.0, le=600.0)
    absorption_trim_db: float | None = Field(default=None, ge=-30.0, le=6.0)
    polarity_inverted: bool | None = None
    rear_limiter_enabled: bool | None = None
    rear_limiter_db: float | None = Field(default=None, ge=-20.0, le=0.0)
    rear_muted: bool | None = None


class DBAAcousticsRequest(BaseModel):
    room_length_m: float = Field(default=6.0, ge=1.0, le=30.0)
    room_width_m: float = Field(default=4.5, ge=1.0, le=30.0)
    room_height_m: float = Field(default=2.4, ge=1.5, le=10.0)
    rear_sub_count: Literal[1, 2, 4] = 1
    asymmetric_rear_sub: bool = False


@router.get("/dba/status")
async def get_dba_status(request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    ptp_status = await asyncio.to_thread(state.ptp_manager.poll_status)
    ptp_dict = state.ptp_manager.get_status_dict()
    ptp_dict["status"] = asdict(ptp_status)
    acoustics = compute_room_acoustics(
        room_length_m=cfg.dba.room_length_m,
        room_width_m=cfg.dba.room_width_m,
        room_height_m=cfg.dba.room_height_m,
        rear_sub_count=cfg.dba.rear_sub_count,
        asymmetric_rear_sub=cfg.dba.asymmetric_rear_sub,
    )
    return {
        "node_role": cfg.system.node_role,
        "install_profile": cfg.system.install_profile,
        "ptp": ptp_dict,
        "dba": cfg.dba.model_dump(),
        "aes67_tx": state.aes67_tx.get_status(),
        "slave_health": state.slave_health.get_status(),
        "discovered_nodes": state.dba_discovery.get_discovered_nodes(),
        "acoustics": acoustics,
        "has_valid_filters": _has_valid_dba_filters(cfg.dba),
        "has_saved_sweeps": _has_saved_dba_sweeps(state),
        "rear_full_level_percent": rear_full_level_percent(cfg.dba, cfg.volume.curve),
        "max_volume_percent": get_effective_max_volume(cfg.volume) if cfg.volume.mode != "disabled" else 100,
    }


@router.put("/dba/config")
async def update_dba_config(payload: DBAConfigUpdateRequest, request: Request) -> dict:
    state = request.app.state
    try:
        cfg: HydraConfig = state.config_store.get()
        prev_role = cfg.system.node_role
        if payload.node_role is not None:
            if (conflict := node_role_conflict(cfg.system.install_profile, payload.node_role)) is not None:
                raise HTTPException(status_code=400, detail=conflict)
            cfg.system.node_role = payload.node_role
        if payload.ptp is not None:
            cfg.ptp = payload.ptp
        if payload.dba is not None:
            prev_dba = cfg.dba
            new_dba = payload.dba
            for field_name in (
                "paired_slave_ip",
                "paired_slave_uuid",
                "paired_slave_hostname",
                "paired_master_ip",
                "paired_master_uuid",
                "ptp_gm_id",
                "rew_left_filename",
                "rew_right_filename",
                "rew_rear_filename",
            ):
                if not getattr(new_dba, field_name) and getattr(prev_dba, field_name):
                    setattr(new_dba, field_name, getattr(prev_dba, field_name))
            cfg.dba = new_dba
        if payload.recompute_delay:
            cfg.dba.front_extra_latency_ms = 0.0
            cfg.dba.rear_delay_ms = compute_rear_dba_delay_ms(
                room_length_m=cfg.dba.room_length_m,
                front_extra_latency_ms=cfg.dba.front_extra_latency_ms,
                aes67_link_offset_ms=cfg.dba.aes67_link_offset_ms,
                rear_dac_latency_ms=cfg.dba.rear_dac_latency_ms,
            )
            logger.info("DBA delay [recompute from room size]: %s", delay_summary(cfg.dba))
        elif payload.dba is not None:
            drop_front_fir_compensation(cfg.dba)
        state.config_store.save(cfg)
        logger.info(
            "DBA config updated: node_role=%s (was=%s), ptp_enabled=%s, interface=%s; %s",
            cfg.system.node_role,
            prev_role,
            cfg.ptp.enabled,
            cfg.ptp.interface,
            delay_summary(cfg.dba),
        )

        if cfg.ptp.enabled and cfg.system.node_role in ("master", "slave_dba"):
            await asyncio.to_thread(state.ptp_manager.start, cfg.ptp, cfg.system.node_role)
        else:
            await asyncio.to_thread(state.ptp_manager.stop)
            await asyncio.to_thread(state.ptp_manager.sync, cfg)  # Multichannel or a subwoofer receiver may need it

        ptp_dict = state.ptp_manager.get_status_dict()
        await asyncio.to_thread(
            state.dba_discovery.start_advertising,
            cfg,
            ptp_dict["capabilities"].get("hw_ptp_ready", False),
            ptp_dict["status"].get("lock_state") == "SLAVE_LOCKED",
            ptp_dict["status"].get("gm_id", "") or cfg.dba.ptp_gm_id,
        )
        if cfg.system.node_role == "master":
            state.dba_discovery.start_background_scan()
            state.slave_health.start()
        else:
            state.dba_discovery.stop_background_scan()
            state.slave_health.stop()

        if payload.node_role is not None:
            state.orchestrator.start_enabled_renderers(cfg)
            if cfg.system.node_role == "slave_dba":
                state.ir_manager.stop_listener()

        return {"ok": True, "node_role": cfg.system.node_role, "ptp": ptp_dict, "dba": cfg.dba.model_dump()}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("PUT /api/dba/config failed")
        raise HTTPException(status_code=500, detail=f"DBA config error: {exc}") from exc


@router.post("/dba/os-tuning")
async def configure_dba_os_tuning(payload: DBAOSTuningRequest, request: Request) -> dict:
    from app.system.os_tuning import apply_ptp_os_tuning

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    result = await asyncio.to_thread(
        apply_ptp_os_tuning,
        payload.enabled,
        payload.interface,
        payload.disable_wifi_bt,
    )
    cfg.ptp.os_ptp_tuning_enabled = payload.enabled
    cfg.ptp.disable_wifi_bt_overlays = payload.disable_wifi_bt
    state.config_store.save(cfg)
    return {"ok": True, **result}


@router.put("/system/os-optimizations")
async def update_os_optimizations(payload: OSOptimizationsRequest, request: Request) -> dict:
    from app.system.os_tuning import (
        apply_headless_gpu_mem,
        apply_wifi_bt_policy,
        apply_zram_policy,
        get_os_optimization_status,
    )

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    wifi_res = await asyncio.to_thread(apply_wifi_bt_policy, payload.disable_wifi_bt)
    zram_res = await asyncio.to_thread(apply_zram_policy, payload.zram_enabled)
    gpu_res = await asyncio.to_thread(apply_headless_gpu_mem, payload.headless_gpu_mem)

    if wifi_res.get("ok"):
        cfg.system.disable_wifi_bt = payload.disable_wifi_bt
    if zram_res.get("ok"):
        cfg.system.zram_enabled = payload.zram_enabled
    if gpu_res.get("ok"):
        cfg.system.headless_gpu_mem = payload.headless_gpu_mem
    state.config_store.save(cfg)

    changes = (wifi_res.get("changes") or []) + (zram_res.get("changes") or []) + (gpu_res.get("changes") or [])
    warnings = (wifi_res.get("warnings") or []) + (zram_res.get("warnings") or []) + (gpu_res.get("warnings") or [])
    reboot_required = bool(gpu_res.get("reboot_required"))
    logger.info("OS optimizations updated: %s (warnings=%s)", changes, warnings)
    return {
        "ok": wifi_res.get("ok", True) and zram_res.get("ok", True) and gpu_res.get("ok", True),
        "os_optimizations": get_os_optimization_status(cfg),
        "changes": changes,
        "warnings": warnings,
        "reboot_required": reboot_required,
    }


@router.post("/dba/switch-full-mode")
async def switch_slave_to_full_mode(request: Request) -> dict:
    """Exit Minimal Slave Runtime Mode, switch to standalone, and restart the service."""
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    if node_role_conflict(cfg.system.install_profile, "standalone") is not None:
        raise HTTPException(
            status_code=400,
            detail="Standalone mode is disabled in the dba_slave profile.",
        )
    cfg.system.node_role = "standalone"
    cfg.ptp.enabled = False
    cfg.dba.enabled = False
    state.config_store.save(cfg)
    await asyncio.to_thread(state.ptp_manager.stop)
    state.dba_discovery.stop_advertising()
    logger.info("Switching from Slave mode to Full Mode (standalone) and restarting hydrasound service.")

    async def _delayed_restart() -> None:
        import os

        await asyncio.sleep(0.6)
        try:
            await asyncio.create_subprocess_exec("systemctl", "restart", "hydrasound")
        except Exception:
            os._exit(0)

    asyncio.create_task(_delayed_restart())
    return {"ok": True, "node_role": "standalone", "restarting": True}


@router.post("/dba/ptp/probe")
async def probe_ptp_hardware(request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    caps = await asyncio.to_thread(state.ptp_manager.probe_hardware_timestamping, cfg.ptp.interface)
    return {"ok": True, "capabilities": caps.to_dict()}


@router.post("/dba/discovery/scan")
async def scan_dba_nodes(request: Request) -> dict:
    from app.network.dba_discovery import MASTER_SERVICE_TYPE, SLAVE_SERVICE_TYPE

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    svc = MASTER_SERVICE_TYPE if cfg.system.node_role == "slave_dba" else SLAVE_SERVICE_TYPE
    await asyncio.to_thread(state.dba_discovery.scan_once, svc)
    return {"ok": True, "nodes": state.dba_discovery.get_discovered_nodes()}


@router.post("/dba/pair")
async def pair_dba_node(payload: DBAPairRequest, request: Request) -> dict:
    from app.network.dba_discovery import get_node_uuid, pair_with_slave_node

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()

    if payload.target_ip:
        if cfg.system.node_role == "slave_dba":
            logger.warning("Rejected outgoing DBA pair from Slave node toward %s:%s.", payload.target_ip, payload.target_port)
            raise HTTPException(
                status_code=409,
                detail="This node is in Rear DBA Slave mode. Initiate pairing from the Master node UI only.",
            )
        # Master initiating pairing with a discovered Slave
        logger.info("DBA pair initiated from Master (%s) toward Slave %s:%s.", cfg.system.node_role, payload.target_ip, payload.target_port)
        ptp_dict = state.ptp_manager.get_status_dict()
        net_status = await asyncio.to_thread(state.network_manager.get_status, cfg.network)
        req_body = {
            "master_ip": net_status.get("ip_address") or "",
            "master_uuid": get_node_uuid(cfg.system.node_uuid),
            "ptp_gm_id": ptp_dict["status"].get("gm_id") or ptp_dict["status"].get("local_clock_id") or cfg.dba.ptp_gm_id,
            "ptp_domain": cfg.ptp.domain,
            "aes67_multicast_group": cfg.dba.aes67_multicast_group,
            "aes67_port": cfg.dba.aes67_port,
            "aes67_sample_rate": cfg.dba.aes67_sample_rate,
            "aes67_encoding": cfg.dba.aes67_encoding,
            "aes67_link_offset_ms": cfg.dba.aes67_link_offset_ms,
        }
        try:
            slave_resp = await pair_with_slave_node(payload.target_ip, payload.target_port, req_body)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed to pair with Slave {payload.target_ip}: {exc}") from exc

        cfg.dba.paired_slave_ip = payload.target_ip
        cfg.dba.paired_slave_uuid = slave_resp.get("slave_uuid", "")
        cfg.dba.paired_slave_hostname = slave_resp.get("hostname", "")
        state.config_store.save(cfg)
        logger.info(
            "DBA pair succeeded: Slave %s (%s, uuid=%s) paired.",
            payload.target_ip,
            cfg.dba.paired_slave_hostname,
            cfg.dba.paired_slave_uuid,
        )
        auto_applied = False
        apply_res = None
        if cfg.system.node_role == "master":
            state.slave_health.start()
            await asyncio.to_thread(state.slave_health.poll_once)
            if _has_valid_dba_filters(cfg.dba):
                apply_res = await _apply_dba_master_and_slave(state, cfg)
                auto_applied = True
        return {
            "ok": True,
            "role": "master",
            "paired_slave": slave_resp,
            "auto_applied": auto_applied,
            "needs_filter_setup": not auto_applied,
            "apply": apply_res,
        }

    # Slave receiving pairing from Master
    if cfg.system.node_role == "master":
        logger.warning("Rejected incoming DBA pair request on Master node (from %s).", payload.master_ip)
        raise HTTPException(
            status_code=409,
            detail="This node is configured as Master. Initiate pairing from the Master UI toward the Slave IP.",
        )
    cfg.system.node_role = "slave_dba"
    cfg.dba.enabled = True
    cfg.dba.paired_master_ip = payload.master_ip or ""
    cfg.dba.paired_master_uuid = payload.master_uuid or ""
    cfg.dba.ptp_gm_id = payload.ptp_gm_id
    cfg.dba.aes67_multicast_group = payload.aes67_multicast_group
    cfg.dba.aes67_port = payload.aes67_port
    cfg.dba.aes67_sample_rate = payload.aes67_sample_rate
    cfg.dba.aes67_encoding = payload.aes67_encoding
    cfg.dba.aes67_link_offset_ms = payload.aes67_link_offset_ms
    cfg.ptp.enabled = True
    cfg.ptp.domain = payload.ptp_domain
    cfg.renderers.aes67.enabled = True
    cfg.renderers.aes67.multicast_group = payload.aes67_multicast_group
    cfg.renderers.aes67.port = payload.aes67_port
    cfg.renderers.aes67.sample_rate = payload.aes67_sample_rate
    cfg.renderers.aes67.encoding = payload.aes67_encoding
    cfg.renderers.aes67.ptp_synced = True
    cfg.renderers.aes67.ptp_link_offset_ms = payload.aes67_link_offset_ms
    state.config_store.save(cfg)

    await asyncio.to_thread(state.ptp_manager.start, cfg.ptp, "slave_dba")
    state.orchestrator.start_enabled_renderers(cfg)
    logger.info(
        "DBA Slave paired with Master %s (GM=%s, AES67=%s:%s @ %sHz, offset=%sms).",
        payload.master_ip,
        payload.ptp_gm_id,
        payload.aes67_multicast_group,
        payload.aes67_port,
        payload.aes67_sample_rate,
        payload.aes67_link_offset_ms,
    )
    return {
        "ok": True,
        "role": "slave_dba",
        "slave_uuid": get_node_uuid(cfg.system.node_uuid),
        "hostname": f"{cfg.network.hostname}.local",
    }


@router.get("/dba/clock")
async def get_dba_clock() -> dict:
    """This box's clock, so a paired box can log how far apart the two are (diagnostics only)."""
    return clock_snapshot()


@router.get("/dba/sweeps")
async def get_dba_saved_sweeps(request: Request) -> dict:
    """The REW sweeps kept on this box, so the DBA wizard can analyze them without measuring again."""
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    sdir = _dba_sweeps_dir(state)
    saved = _has_saved_dba_sweeps(state)
    has_rear = saved and (sdir / "rear.txt").is_file()
    saved_at = None
    if saved:
        saved_at = datetime.fromtimestamp(max((sdir / "left.txt").stat().st_mtime, (sdir / "right.txt").stat().st_mtime), tz=UTC).isoformat()
    return {
        "has_saved_sweeps": saved,
        "left_filename": (cfg.dba.rew_left_filename or "left.txt") if saved else "",
        "right_filename": (cfg.dba.rew_right_filename or "right.txt") if saved else "",
        "rear_filename": (cfg.dba.rew_rear_filename or "rear.txt") if has_rear else "",
        "saved_at": saved_at,
    }


@router.post("/dba/analyze")
async def analyze_dba_rew(payload: DBAAnalyzeRequest, request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    sdir = _dba_sweeps_dir(state)
    left_txt = payload.left_txt
    right_txt = payload.right_txt
    rear_txt = payload.rear_txt
    left_name = payload.left_filename
    right_name = payload.right_filename
    rear_name = payload.rear_filename

    sweep_source = "uploaded"
    if not left_txt or not right_txt:
        sweep_source = "stored"
        if not _has_saved_dba_sweeps(state):
            raise HTTPException(
                status_code=400,
                detail="Please select both Left and Right REW .txt files (no saved sweeps on server).",
            )
        left_txt = (sdir / "left.txt").read_text(encoding="utf-8")
        right_txt = (sdir / "right.txt").read_text(encoding="utf-8")
        rear_path = sdir / "rear.txt"
        rear_txt = rear_path.read_text(encoding="utf-8") if rear_path.is_file() else None
        left_name = cfg.dba.rew_left_filename or left_name
        right_name = cfg.dba.rew_right_filename or right_name
        rear_name = cfg.dba.rew_rear_filename if rear_txt else ""

    import hashlib

    def _fp(txt: str | None) -> str:
        return f"{len(txt.encode('utf-8'))}B/{hashlib.sha1(txt.encode('utf-8')).hexdigest()[:8]}" if txt else "none"

    logger.info(
        "DBA REW analysis input (%s): left=%s [%s] right=%s [%s] rear=%s [%s]",
        sweep_source, left_name or "?", _fp(left_txt), right_name or "?", _fp(right_txt),
        rear_name or "none", _fp(rear_txt),
    )
    if left_txt.strip() == right_txt.strip():
        logger.warning(
            "DBA REW analysis refused: the Left and Right sweeps have identical content (%s). "
            "Choose two different measurements%s.",
            _fp(left_txt),
            "; clear the stored sweeps first" if sweep_source == "stored" else "",
        )
        raise HTTPException(
            status_code=400,
            detail="The Left and Right sweep files have identical content. Choose the Left+subs and Right+subs "
            "measurements separately" + (" (the stored sweeps are identical too: clear them first)." if sweep_source == "stored" else "."),
        )

    drop_front_fir_compensation(cfg.dba)
    try:
        analysis = await asyncio.to_thread(
            analyze_rew_dba,
            left_txt,
            right_txt,
            rear_txt,
            payload.room_length_m,
            payload.room_width_m,
            payload.room_height_m,
            payload.rear_sub_count,
            payload.asymmetric_rear_sub,
            cfg.dba.front_extra_latency_ms,
            cfg.dba.aes67_link_offset_ms,
            cfg.dba.rear_dac_latency_ms,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if payload.left_txt and payload.right_txt:
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "left.txt").write_text(left_txt, encoding="utf-8")
        (sdir / "right.txt").write_text(right_txt, encoding="utf-8")
        rear_path = sdir / "rear.txt"
        if rear_txt:
            rear_path.write_text(rear_txt, encoding="utf-8")
        elif rear_path.exists():
            rear_path.unlink()

    cfg.dba.rew_left_filename = left_name
    cfg.dba.rew_right_filename = right_name
    cfg.dba.rew_rear_filename = rear_name if rear_txt else ""
    state.config_store.save(cfg)
    state.dba_last_analysis = analysis
    logger.info(
        "DBA REW analysis complete: files=[%s, %s, %s] room=(%.2fm x %.2fm x %.2fm) "
        "recommended: delay=%.2fms trim=%.1fdB polarity_inv=%s lowpass=%.0fHz peq_bands=%d.",
        cfg.dba.rew_left_filename,
        cfg.dba.rew_right_filename,
        cfg.dba.rew_rear_filename or "none",
        payload.room_length_m,
        payload.room_width_m,
        payload.room_height_m,
        float((analysis.get("recommended") or {}).get("rear_delay_ms", 0.0)),
        float((analysis.get("recommended") or {}).get("absorption_trim_db", 0.0)),
        bool((analysis.get("recommended") or {}).get("polarity_inverted", False)),
        float((analysis.get("recommended") or {}).get("lowpass_hz", 0.0)),
        len((analysis.get("recommended") or {}).get("peq_bands", [])),
    )
    return {"ok": True, "analysis": analysis, "dba": cfg.dba.model_dump()}


@router.get("/dba/package")
async def download_dba_package(request: Request) -> Response:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    zip_bytes = build_dba_filter_package_zip(
        cfg.dba,
        cfg.audio,
        cfg.volume,
        analysis=getattr(state, "dba_last_analysis", None),
    )
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="hydrasound_dba_package.zip"'},
    )


async def _apply_rear_dsp(state, cfg: HydraConfig, changed: bool) -> str | None:
    """On the DBA Slave, make the saved rear settings take effect in the running audio."""
    if cfg.system.node_role != "slave_dba":
        return None
    log = logging.getLogger(__name__)
    async with state.volume_controller._lock:
        faded = False
        if has_alsa_cdsp():
            try:
                result = await state.pipeline.camilla.apply_rear_dba_live(cfg.audio, cfg.volume)
                faded = result == "applied"  # it muted the running audio
            except Exception as exc:
                log.warning("DBA rear: live update failed (%s); restarting the receiver instead.", exc)
                state.orchestrator.start_enabled_renderers(cfg)
                result = "restarted"
        elif changed:
            state.orchestrator.start_enabled_renderers(cfg)
            result = "restarted"
        else:
            result = "unchanged"
        if result in ("applied", "restarted") and cfg.volume.mode != "hardware":
            if faded:
                await state.volume_controller.fade_in_locked(cfg.audio, cfg.volume)
            else:
                await state.volume_controller._apply_locked(cfg.audio, cfg.volume)
    if result != "unchanged":
        log.info("DBA rear: saved settings %s", {
            "applied": "applied to the running audio",
            "idle": "stored; they are used when the next stream starts",
            "restarted": "applied by restarting the receiver",
        }.get(result, result))
    return result


@router.put("/dba/profile")
async def apply_dba_slave_profile(payload: DBAConfig, request: Request) -> dict:
    """Apply Rear DBA DSP profile locally (used by Master push or Slave GUI)."""
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    before = cfg.dba
    local_cap = float(getattr(cfg.system, "dba_slave_max_trim_db", 6.0))
    clamped = False
    requested_trim = float(payload.absorption_trim_db)
    warning = ""
    if requested_trim > local_cap:
        clamped = True
        payload = payload.model_copy(update={"absorption_trim_db": local_cap})
        warning = (
            f"Rear slave clamped absorption trim from {requested_trim:+.1f} dB "
            f"to its local safety limit of {local_cap:+.1f} dB. "
            "Check the max level setting locally on the slave."
        )
        logger.warning("DBA rear slave safety limit: %s", warning)
    changed = before.model_dump() != payload.model_dump()
    cfg.dba = payload
    state.config_store.save(cfg)
    log_fn = logger.info if changed else logger.debug
    log_fn(
        "DBA delay [profile received, role=%s]: rear_delay %.2fms -> %.2fms, front_fir %.2fms -> %.2fms, trim %.1f -> %.1fdB; %s",
        cfg.system.node_role,
        before.rear_delay_ms,
        payload.rear_delay_ms,
        before.front_extra_latency_ms,
        payload.front_extra_latency_ms,
        before.absorption_trim_db,
        payload.absorption_trim_db,
        delay_summary(payload),
    )
    yaml_text = render_rear_dba_camilladsp_yaml(
        cfg.dba, cfg.audio, cfg.volume, sample_rate=cfg.dba.aes67_sample_rate
    )
    log_fn(
        "DBA Rear profile updated (role=%s, enabled=%s, delay=%.2fms, trim=%.1fdB, lpf=%sHz, peq_bands=%d, polarity_inv=%s).",
        cfg.system.node_role,
        cfg.dba.enabled,
        cfg.dba.rear_delay_ms,
        cfg.dba.absorption_trim_db,
        cfg.dba.lowpass_hz,
        len(cfg.dba.peq_bands),
        cfg.dba.polarity_inverted,
    )
    out: dict = {"ok": True, "dba": cfg.dba.model_dump(), "camilladsp_yaml": yaml_text}
    applied = await _apply_rear_dsp(state, cfg, changed)
    if applied:
        out["live"] = applied
    if clamped:
        out.update(
            {
                "clamped": True,
                "requested_trim_db": requested_trim,
                "max_trim_db": local_cap,
                "warning": warning,
            }
        )
    return out


class SlaveMaxTrimRequest(BaseModel):
    max_trim_db: float = Field(ge=-30.0, le=6.0)


@router.post("/dba/slave-max-trim")
async def set_slave_max_trim(payload: SlaveMaxTrimRequest, request: Request) -> dict:
    """Set the local-only rear DBA max trim safety ceiling (never overridden by Master)."""
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    cap = round(float(payload.max_trim_db), 1)
    cfg.system.dba_slave_max_trim_db = cap
    clamped_now = False
    if cfg.dba.absorption_trim_db > cap:
        logger.warning(
            "DBA rear slave safety limit lowered to %+.1f dB; clamping active trim %+.1f -> %+.1f dB",
            cap,
            cfg.dba.absorption_trim_db,
            cap,
        )
        cfg.dba.absorption_trim_db = cap
        clamped_now = True
    state.config_store.save(cfg)
    await _apply_rear_dsp(state, cfg, clamped_now)
    return {
        "ok": True,
        "max_trim_db": cap,
        "absorption_trim_db": cfg.dba.absorption_trim_db,
        "clamped_now": clamped_now,
    }


def _has_valid_dba_filters(dba: DBAConfig) -> bool:
    """Return True when DBA has saved REW sweeps, PEQ bands, or was already enabled."""
    return bool(
        dba.enabled
        or dba.peq_bands
        or (dba.rew_left_filename and dba.rew_right_filename)
    )


async def _apply_dba_master_and_slave(state, cfg: HydraConfig) -> dict:
    """Enable DBA, start Master AES67 TX, and push the DBA profile to the paired Slave."""
    from app.network.dba_discovery import push_slave_command

    cfg.dba.enabled = True
    state.config_store.save(cfg)

    tx_started = False
    if cfg.system.node_role == "master":
        net_status = await asyncio.to_thread(state.network_manager.get_status, cfg.network)
        origin_ip = str(net_status.get("ip_address") or "127.0.0.1")
        ptp_dict = state.ptp_manager.get_status_dict()
        tx_started = await asyncio.to_thread(
            state.aes67_tx.start,
            cfg.dba,
            cfg.ptp,
            TEE_SOURCE,  # the copy of the DAC stream from the DBA tee
            origin_ip,
            ptp_dict["status"].get("gm_id") or cfg.dba.ptp_gm_id,
        )

    slave_result = None
    if cfg.dba.paired_slave_ip:
        try:
            slave_result = await push_slave_command(
                cfg.dba.paired_slave_ip,
                8000,
                "PUT",
                "/api/dba/profile",
                cfg.dba.model_dump(),
            )
        except Exception as exc:
            slave_result = {"ok": False, "error": str(exc)}
            logger.warning("DBA Apply push to Slave %s failed: %s", cfg.dba.paired_slave_ip, exc)

    logger.info(
        "DBA Apply completed (role=%s, delay=%.2fms [%s], trim=%.1fdB, lpf=%sHz, peq_bands=%d, aes67_tx_started=%s, slave_ip=%s, slave_ok=%s).",
        cfg.system.node_role,
        cfg.dba.rear_delay_ms,
        delay_summary(cfg.dba),
        cfg.dba.absorption_trim_db,
        cfg.dba.lowpass_hz,
        len(cfg.dba.peq_bands),
        tx_started,
        cfg.dba.paired_slave_ip or "none",
        slave_result.get("ok") if isinstance(slave_result, dict) else None,
    )
    return {"ok": True, "aes67_tx_started": tx_started, "slave": slave_result}


@router.post("/dba/apply")
async def apply_dba_master_and_slave(request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    return await _apply_dba_master_and_slave(state, cfg)


@router.post("/dba/clear")
async def clear_dba_filters(request: Request) -> dict:
    """Disable DBA mode and clear DBA DSP filters for normal non-DBA listening."""
    from app.network.dba_discovery import push_slave_command

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    cfg.dba.enabled = False
    cfg.dba.peq_bands = []
    cfg.dba.rew_left_filename = ""
    cfg.dba.rew_right_filename = ""
    cfg.dba.rew_rear_filename = ""
    state.dba_last_analysis = None
    sdir = _dba_sweeps_dir(state)
    for fname in ("left.txt", "right.txt", "rear.txt"):
        p = sdir / fname
        if p.exists():
            p.unlink()
    state.config_store.save(cfg)

    if cfg.system.node_role == "master":
        await asyncio.to_thread(state.aes67_tx.stop)

    slave_result = None
    if cfg.system.node_role == "master" and cfg.dba.paired_slave_ip:
        try:
            slave_result = await push_slave_command(
                cfg.dba.paired_slave_ip,
                8000,
                "PUT",
                "/api/dba/profile",
                cfg.dba.model_dump(),
            )
        except Exception as exc:
            slave_result = {"ok": False, "error": str(exc)}
            logger.warning("DBA Clear push to Slave %s failed: %s", cfg.dba.paired_slave_ip, exc)

    logger.info(
        "DBA DSP filters cleared and DBA mode disabled (role=%s, slave_ip=%s, slave_ok=%s).",
        cfg.system.node_role,
        cfg.dba.paired_slave_ip or "none",
        slave_result.get("ok") if isinstance(slave_result, dict) else None,
    )
    return {"ok": True, "dba": cfg.dba.model_dump(), "slave": slave_result}


@router.post("/dba/clear-eq")
async def clear_rear_eq(request: Request) -> dict:
    """Remove the rear sub's EQ cuts, in the live settings and in every DSP profile. Nothing else changes."""
    from app.network.dba_discovery import push_slave_command

    state = request.app.state
    if locked := state.orchestrator.locked_by:  # Subwoofer Tuning or a test holds the settings
        raise HTTPException(status_code=409, detail=locked)
    cfg: HydraConfig = state.config_store.get()
    removed = list(cfg.dba.peq_bands)
    stored = [p.dba_rear for p in cfg.profiles.profiles if p.dba_rear is not None and p.dba_rear.peq_bands]
    if not removed and not stored:
        return {"ok": True, "removed": [], "slave": None}
    cfg.dba.peq_bands = []
    for rear in stored:
        rear.peq_bands = []
    state.config_store.save(cfg)
    logger.info(
        "DBA rear EQ cuts cleared (%s); also in %d DSP profile(s).",
        ", ".join(f"{b.freq:g} Hz {b.gain:+g} dB Q{b.q:g}" for b in removed) or "none live",
        len(stored),
    )
    await _apply_rear_dsp(state, cfg, True)
    slave_result = None
    if cfg.system.node_role == "master" and cfg.dba.paired_slave_ip:
        try:
            slave_result = await push_slave_command(
                cfg.dba.paired_slave_ip, 8000, "PUT", "/api/dba/profile", cfg.dba.model_dump()
            )
        except Exception as exc:
            slave_result = {"ok": False, "error": str(exc)}
            logger.warning("DBA rear EQ clear: push to Slave %s failed: %s", cfg.dba.paired_slave_ip, exc)
    return {"ok": True, "removed": [b.model_dump() for b in removed], "slave": slave_result}


def _summarize_camilla_filter(name: str, spec: dict) -> dict:
    ftype = spec.get("type", "Unknown")
    params = spec.get("parameters", {})
    if ftype == "Delay":
        detail = f"{params.get('delay')} {params.get('unit', 'ms')} (subsample={params.get('subsample', False)})"
    elif ftype == "Gain":
        detail = f"{params.get('gain')} dB (inverted={params.get('inverted', False)}, mute={params.get('mute', False)})"
    elif ftype == "Biquad":
        btype = params.get("type", "")
        freq = params.get("freq", "")
        gain = params.get("gain")
        q = params.get("q")
        parts = [btype, f"{freq} Hz" if freq != "" else ""]
        if gain is not None:
            parts.append(f"{gain} dB")
        if q is not None:
            parts.append(f"Q={q}")
        detail = ", ".join(p for p in parts if p)
    elif ftype == "Conv":
        detail = f"FIR {params.get('type', '')} ({params.get('filename', '')})"
    elif ftype == "Volume":
        detail = f"fader={params.get('fader', 'Main')}, limit={params.get('limit', 0)} dB"
    elif ftype == "Dither":
        detail = f"{params.get('type', '')} {params.get('bits', '')}-bit"
    else:
        detail = str(params)
    return {"name": name, "type": ftype, "detail": detail}


@router.get("/audio/camilladsp/inspect")
async def inspect_camilladsp(request: Request) -> dict:
    """Inspect active CamillaDSP configuration, filters, and pipeline stages."""
    import json

    import websockets
    import yaml

    try:
        state = request.app.state
        cfg: HydraConfig = state.config_store.get()
        dsp_active = state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
        running = bool(getattr(state.camilla, "running", False))

        cdsp_dict: dict | None = None
        source = "none"
        try:
            async with websockets.connect(
                f"ws://127.0.0.1:{CAMILLA_WS_PORT}", open_timeout=0.5, close_timeout=0.5
            ) as ws:
                await ws.send('"GetConfigJson"')
                raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                parsed = json.loads(raw)
                val = parsed.get("GetConfigJson", {}).get("value")
                if isinstance(val, str):
                    cdsp_dict = json.loads(val)
                    source = "live_websocket"
                    running = True
                elif isinstance(val, dict):
                    cdsp_dict = val
                    source = "live_websocket"
                    running = True
        except Exception:
            pass

        if cdsp_dict is None and cfg.system.node_role == "slave_dba" and cfg.dba.enabled:
            cdsp_dict = yaml.safe_load(
                render_rear_dba_camilladsp_yaml(
                    cfg.dba, cfg.audio, cfg.volume, sample_rate=cfg.dba.aes67_sample_rate
                )
            )
            source = "dba_profile"
        elif cdsp_dict is None and state.camilla.config_path.is_file():
            try:
                cdsp_dict = yaml.safe_load(state.camilla.config_path.read_text(encoding="utf-8"))
                source = "config_file"
            except Exception:
                cdsp_dict = None

        filters_out: list[dict] = []
        pipeline_out: list[str] = []
        devices_summary: dict = {}
        if isinstance(cdsp_dict, dict):
            raw_filters = cdsp_dict.get("filters") or {}
            for fname, fspec in raw_filters.items():
                if isinstance(fspec, dict):
                    filters_out.append(_summarize_camilla_filter(fname, fspec))
            for step in cdsp_dict.get("pipeline") or []:
                if isinstance(step, dict):
                    stype = step.get("type", "")
                    if stype == "Filter":
                        names = ", ".join(step.get("names") or [])
                        pipeline_out.append(f"Filter ch{step.get('channels')}: [{names}]")
                    else:
                        pipeline_out.append(f"{stype}: {step.get('name', '')}")
            devs = cdsp_dict.get("devices") or {}
            devices_summary = {
                "samplerate": devs.get("samplerate"),
                "chunksize": devs.get("chunksize"),
                "enable_rate_adjust": devs.get("enable_rate_adjust", False),
                "playback_device": (devs.get("playback") or {}).get("device"),
                "playback_format": (devs.get("playback") or {}).get("format"),
            }

        return {
            "ok": True,
            "running": running,
            "dsp_active": dsp_active,
            "node_role": cfg.system.node_role,
            "dba_enabled": cfg.dba.enabled,
            "eq_active": cfg.eq.has_active_processing(),
            "volume_mode": cfg.volume.mode,
            "volume_percent": cfg.volume.current_volume,
            "volume_muted": cfg.volume.muted,
            "resample_enabled": cfg.audio.resample_enabled,
            "resample_rate": cfg.audio.resample_rate,
            "resample_bit_depth": cfg.audio.resample_bit_depth,
            "resample_algorithm": cfg.audio.resample_algorithm,
            "source": source,
            "devices": devices_summary,
            "filters": filters_out,
            "pipeline": pipeline_out,
        }
    except Exception as exc:
        logger.exception("GET /api/audio/camilladsp/inspect failed")
        raise HTTPException(status_code=500, detail=f"Inspect error: {exc}") from exc


@router.post("/dba/nudge")
async def nudge_dba_params(payload: DBANudgeRequest, request: Request) -> dict:
    from app.network.dba_discovery import push_slave_command

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    if payload.rear_delay_ms is not None:
        logger.info("DBA delay [nudge]: rear_delay %.2fms -> %.2fms", cfg.dba.rear_delay_ms, payload.rear_delay_ms)
        cfg.dba.rear_delay_ms = round(payload.rear_delay_ms, 2)
    if payload.absorption_trim_db is not None:
        cfg.dba.absorption_trim_db = round(payload.absorption_trim_db, 2)
    if payload.polarity_inverted is not None:
        cfg.dba.polarity_inverted = payload.polarity_inverted
    if payload.rear_limiter_enabled is not None:
        cfg.dba.rear_limiter_enabled = payload.rear_limiter_enabled
    if payload.rear_limiter_db is not None:
        cfg.dba.rear_limiter_db = round(payload.rear_limiter_db, 1)
    if payload.rear_limiter_enabled is not None or payload.rear_limiter_db is not None:
        logger.info(
            "DBA rear limiter [nudge]: %s at %.1f dB",
            "on" if cfg.dba.rear_limiter_enabled else "off",
            cfg.dba.rear_limiter_db,
        )
    if payload.rear_muted is not None:
        cfg.dba.rear_muted = payload.rear_muted
        logger.info("DBA rear [nudge]: %s", "muted" if cfg.dba.rear_muted else "unmuted")
    state.config_store.save(cfg)
    if cfg.system.node_role == "slave_dba":
        await _apply_rear_dsp(state, cfg, True)

    slave_result = None
    warning = ""
    if cfg.system.node_role == "master" and cfg.dba.paired_slave_ip:
        try:
            slave_result = await push_slave_command(
                cfg.dba.paired_slave_ip,
                8000,
                "PUT",
                "/api/dba/profile",
                cfg.dba.model_dump(),
            )
            if isinstance(slave_result, dict) and slave_result.get("warning"):
                warning = str(slave_result["warning"])
                logger.warning("DBA nudge: %s", warning)
            # A rear box on an older version accepts the settings and drops the mute without a word.
            echoed = slave_result.get("dba") if isinstance(slave_result, dict) else None
            if payload.rear_muted and isinstance(echoed, dict) and not echoed.get("rear_muted"):
                slave_result = {"ok": False, "error": "It cannot mute. Update the rear box."}
                logger.warning("DBA nudge: the rear box cannot mute; update it.")
        except Exception as exc:
            slave_result = {"ok": False, "error": str(exc)}

    out = {"ok": True, "dba": cfg.dba.model_dump(), "slave": slave_result}
    if warning:
        out["warning"] = warning
    return out


@router.post("/dba/acoustics")
async def calculate_dba_acoustics(payload: DBAAcousticsRequest) -> dict:
    return {
        "ok": True,
        "acoustics": compute_room_acoustics(
            room_length_m=payload.room_length_m,
            room_width_m=payload.room_width_m,
            room_height_m=payload.room_height_m,
            rear_sub_count=payload.rear_sub_count,
            asymmetric_rear_sub=payload.asymmetric_rear_sub,
        ),
    }


class DBAConfidenceTestRequest(BaseModel):
    target_ip: str | None = None
    target_port: int = Field(default=8000, ge=1, le=65535)
    samples: int = Field(default=10, ge=3, le=50)


@router.get("/dba/confidence-check")
async def dba_confidence_probe(
    request: Request, quick: bool = False, heartbeat: bool = False
) -> dict:
    """Lightweight probe endpoint called by Master during PTP confidence testing."""
    import time

    if quick:
        return {"ok": True, "server_time_ns": time.time_ns()}

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    caps = (
        state.ptp_manager.get_capabilities()
        if heartbeat and hasattr(state.ptp_manager, "get_capabilities")
        else await asyncio.to_thread(state.ptp_manager.probe_hardware_timestamping, cfg.ptp.interface)
    )
    ptp_status = await asyncio.to_thread(state.ptp_manager.poll_status)
    aes67_renderer = state.orchestrator.renderers.get("aes67")
    return {
        "ok": True,
        "server_time_ns": time.time_ns(),
        "node_role": cfg.system.node_role,
        "dba_enabled": cfg.dba.enabled,
        "ptp": {
            "capabilities": caps.to_dict() if hasattr(caps, "to_dict") else caps,
            "status": asdict(ptp_status),
        },
        "aes67": {
            "status": aes67_renderer.connection_status if aes67_renderer else "stopped",
            "detail": aes67_renderer.connection_detail if aes67_renderer else "",
            "signal": aes67_renderer.signal_status() if aes67_renderer else None,
        },
    }


@router.get("/dba/rear-timing")
async def get_rear_timing(request: Request, seconds: float = Query(default=60.0, ge=1.0, le=900.0)) -> dict:
    """On the rear box: how far its sound was from the right time, for the last seconds. The Master asks after
    each REW sweep."""
    adapter = request.app.state.orchestrator.renderers.get("aes67")
    history = getattr(adapter, "timing_history", lambda _s: None)(seconds)
    return {"ok": history is not None, **(history or {})}


@router.post("/dba/confidence-test")
async def run_dba_confidence_test(payload: DBAConfidenceTestRequest, request: Request) -> dict:
    """Run a Master <-> Slave network & PTP readiness confidence test."""
    import time

    import httpx
    from app.network.ptp import evaluate_ptp_confidence

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    target_ip = (payload.target_ip or cfg.dba.paired_slave_ip or "").strip()
    if not target_ip:
        raise HTTPException(
            status_code=400,
            detail="No target Slave IP provided or paired. Scan and select a Slave node first.",
        )

    master_caps = await asyncio.to_thread(
        state.ptp_manager.probe_hardware_timestamping, cfg.ptp.interface
    )
    master_status = await asyncio.to_thread(state.ptp_manager.poll_status)
    master_ptp = {
        "capabilities": master_caps.to_dict(),
        "status": asdict(master_status),
    }

    base_url = f"http://{target_ip}:{payload.target_port}/api/dba/confidence-check"
    rtts: list[float] = []
    failed = 0
    slave_ptp: dict = {}

    async with httpx.AsyncClient(timeout=2.5) as client:
        # Probe 0: fetch full Slave PTP capabilities + pmc lock state (not included in RTT)
        try:
            resp0 = await client.get(base_url)
            resp0.raise_for_status()
            data0 = resp0.json()
            if "ptp" in data0:
                slave_ptp = data0["ptp"]
        except Exception:
            failed += 1

        # Remaining probes: ?quick=true measures pure network RTT & jitter without subprocess overhead
        for _ in range(payload.samples):
            t0 = time.perf_counter()
            try:
                resp = await client.get(f"{base_url}?quick=true")
                resp.raise_for_status()
                rtts.append((time.perf_counter() - t0) * 1000.0)
            except Exception:
                failed += 1

    report = evaluate_ptp_confidence(master_ptp, slave_ptp, rtts, failed_probes=failed)
    logger.info(
        "DBA confidence test -> %s:%d verdict=%s metrics=%s",
        target_ip,
        payload.target_port,
        report.get("verdict"),
        report.get("metrics"),
    )
    return {
        "ok": True,
        "target_ip": target_ip,
        "target_port": payload.target_port,
        **report,
    }


class HomeAssistantUpdateRequest(BaseModel):
    enabled: bool = False
    url: str = ""
    token: str = ""
    entity_prefix: str = "hydrasound"
    push_interval_s: int = Field(default=10, ge=2, le=300)
    verify_ssl: bool = True


@router.get("/system/home-assistant")
async def get_home_assistant_config(request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    ha = cfg.home_assistant
    pusher = getattr(state, "ha_pusher", None)
    return {
        "enabled": ha.enabled,
        "url": ha.url,
        "token_set": bool(ha.token),
        "entity_prefix": ha.entity_prefix,
        "push_interval_s": ha.push_interval_s,
        "verify_ssl": ha.verify_ssl,
        "status": pusher.get_status() if pusher else {},
    }


@router.put("/system/home-assistant")
async def update_home_assistant_config(payload: HomeAssistantUpdateRequest, request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    ha = cfg.home_assistant
    ha.enabled = payload.enabled
    ha.url = payload.url.strip().rstrip("/")
    if payload.token.strip():
        ha.token = payload.token.strip()
    ha.entity_prefix = payload.entity_prefix.strip() or "hydrasound"
    ha.push_interval_s = payload.push_interval_s
    ha.verify_ssl = payload.verify_ssl
    state.config_store.save(cfg)

    pusher = getattr(state, "ha_pusher", None)
    if pusher:
        pusher.trigger_now()
    logger.info(
        "Home Assistant config updated (enabled=%s, url=%s, prefix=%s).",
        ha.enabled,
        ha.url or "unset",
        ha.entity_prefix,
    )
    return {
        "ok": True,
        "enabled": ha.enabled,
        "url": ha.url,
        "token_set": bool(ha.token),
        "entity_prefix": ha.entity_prefix,
        "push_interval_s": ha.push_interval_s,
        "verify_ssl": ha.verify_ssl,
    }


@router.post("/system/home-assistant/test")
async def test_home_assistant_push(request: Request) -> dict:
    from app.network.home_assistant import test_home_assistant_connection

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    ha = cfg.home_assistant
    conn = await test_home_assistant_connection(ha.url, ha.token, ha.verify_ssl)
    if not conn.get("ok"):
        return conn
    pusher = getattr(state, "ha_pusher", None)
    if pusher and ha.enabled:
        push_res = await pusher.push_once(force=True)
        return {**conn, "push": push_res}
    return conn


# ---------------------------------------------------------------------------
# REW Web Services REST API integration (port 4735)
# ---------------------------------------------------------------------------


class REWDbaAnalyzeRequest(BaseModel):
    rew_url: str = "http://localhost:4735"
    left_uuid: str
    right_uuid: str
    rear_uuid: str | None = None
    left_title: str = ""
    right_title: str = ""
    rear_title: str = ""
    room_length_m: float = Field(default=6.0, ge=1.0, le=30.0)
    room_width_m: float = Field(default=4.5, ge=1.0, le=30.0)
    room_height_m: float = Field(default=2.4, ge=1.5, le=10.0)
    rear_sub_count: Literal[1, 2, 4] = 1
    asymmetric_rear_sub: bool = False


class REWEqImportRequest(BaseModel):
    rew_url: str = "http://localhost:4735"
    uuid: str
    title: str = ""
    preset_id: str | None = None
    preset_name: str = "REW Auto-EQ"
    channel: str = "both"
    target_curve: str = "harman"  # harman | flat


@router.get("/rew/measurements")
async def list_rew_measurements(url: str = "http://localhost:4735") -> dict:
    """Connect to a REW Web Services instance and return its open measurements."""
    import httpx
    from app.audio.rew_client import REWClient, normalize_rew_base_url

    base_url = normalize_rew_base_url(url)
    client = REWClient(base_url)
    if not await client.is_alive():
        raise HTTPException(
            status_code=502,
            detail=(
                f"Could not reach REW Web Services at {base_url}. "
                "In REW, open Preferences -> API -> Start Web Services (port 4735) "
                "and verify the host/IP is reachable from Hydra Sound."
            ),
        )
    try:
        measurements = await client.list_measurements()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"REW API error at {base_url}: {exc}") from exc
    return {"ok": True, "base_url": base_url, "measurements": measurements}


@router.post("/rew/dba/analyze")
async def analyze_dba_from_rew_api(payload: REWDbaAnalyzeRequest, request: Request) -> dict:
    """Fetch Left, Right (and optional Rear) sweeps from REW API and run DBA analysis."""
    import httpx
    from app.audio.rew_client import fr_to_rew_txt
    from app.audio.rew_link import source

    if not payload.left_uuid or not payload.right_uuid:
        raise HTTPException(status_code=400, detail="Choose a Left and a Right sweep.")
    if payload.left_uuid == payload.right_uuid:
        raise HTTPException(
            status_code=400,
            detail="Left and Right measurements must be different REW entries.",
        )

    client = source(request.app.state, payload.rew_url)
    try:
        left_fr = await client.get_frequency_response(payload.left_uuid, f_start=15.0, f_end=250.0)
        right_fr = await client.get_frequency_response(payload.right_uuid, f_start=15.0, f_end=250.0)
        rear_fr = (
            await client.get_frequency_response(payload.rear_uuid, f_start=15.0, f_end=250.0)
            if payload.rear_uuid
            else None
        )
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=f"Failed to fetch sweeps from REW API: {exc}") from exc

    left_txt = fr_to_rew_txt(left_fr["freqs"], left_fr["spl"], left_fr["phase"], payload.left_title)
    right_txt = fr_to_rew_txt(right_fr["freqs"], right_fr["spl"], right_fr["phase"], payload.right_title)
    rear_txt = (
        fr_to_rew_txt(rear_fr["freqs"], rear_fr["spl"], rear_fr["phase"], payload.rear_title)
        if rear_fr is not None
        else None
    )

    dba_payload = DBAAnalyzeRequest(
        left_txt=left_txt,
        right_txt=right_txt,
        rear_txt=rear_txt,
        left_filename=f"REW:{payload.left_title or payload.left_uuid}",
        right_filename=f"REW:{payload.right_title or payload.right_uuid}",
        rear_filename=f"REW:{payload.rear_title or payload.rear_uuid}" if rear_txt else "",
        room_length_m=payload.room_length_m,
        room_width_m=payload.room_width_m,
        room_height_m=payload.room_height_m,
        rear_sub_count=payload.rear_sub_count,
        asymmetric_rear_sub=payload.asymmetric_rear_sub,
    )
    return await analyze_dba_rew(dba_payload, request)


# ---------------------------------------------------------------------------
# DBA delay optimizer: delay / trim / polarity from the impulse responses of three sweeps
# ---------------------------------------------------------------------------


class DBAOptimizeRequest(BaseModel):
    rew_url: str = "http://localhost:4735"
    left_uuid: str = ""
    right_uuid: str = ""
    rear_uuid: str = ""
    left_title: str = ""
    right_title: str = ""
    rear_title: str = ""
    use_saved: bool = False
    # The rear settings that were active while the rear sub was swept alone.
    rear_delay_ms: float = Field(default=0.0, ge=0.0, le=600.0)
    rear_trim_db: float = Field(default=0.0, ge=-30.0, le=6.0)
    rear_inverted: bool = False


class DBAOptimizeVerifyRequest(BaseModel):
    rew_url: str = "http://localhost:4735"
    uuid: str
    side: Literal["left", "right"] = "left"


def _dba_optimizer_path(state) -> Path:
    return _dba_sweeps_dir(state) / "optimizer.npz"


async def _fetch_impulses(state, rew_url: str, wanted: dict[str, str]) -> tuple[dict, dict]:
    """The sweeps' impulse responses, and what else REW says about each (timing reference)."""
    import httpx
    from app.audio.dba_optimizer import decode_impulse
    from app.audio.rew_link import source

    client = source(state, rew_url)
    out, info = {}, {}
    for name, uuid in wanted.items():
        try:
            payload = await client.get_impulse_response(uuid)
            out[name] = await asyncio.to_thread(decode_impulse, payload)
            info[name] = {k: v for k, v in payload.items() if k != "data"}
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise HTTPException(
                status_code=502, detail=f"Could not get the {name} sweep's impulse response from REW: {exc}"
            ) from exc
    return out, info


@router.get("/dba/optimize/saved")
async def get_dba_optimizer_saved(request: Request) -> dict:
    from app.audio.dba_optimizer import load_sweeps

    saved = await asyncio.to_thread(load_sweeps, _dba_optimizer_path(request.app.state))
    return {"saved": saved[1] if saved else None}


@router.post("/dba/optimize")
async def optimize_dba(payload: DBAOptimizeRequest, request: Request) -> dict:
    """Search rear delay, trim and polarity using front-left, front-right and rear-only sweeps."""
    import httpx
    from app.audio.dba_optimizer import (
        check_noise,
        check_timing,
        load_sweeps,
        optimize,
        save_sweeps,
    )
    from app.audio.rew_link import source

    state = request.app.state
    path = _dba_optimizer_path(state)
    if payload.use_saved:
        saved = await asyncio.to_thread(load_sweeps, path)
        if not saved:
            raise HTTPException(status_code=400, detail="No optimizer sweeps are saved on Hydra Sound yet.")
        sweeps, meta = saved
    else:
        ids = {"left": payload.left_uuid, "right": payload.right_uuid, "rear": payload.rear_uuid}
        if not all(ids.values()) or len(set(ids.values())) != 3:
            raise HTTPException(status_code=400, detail="Choose three different sweeps: left, right and rear sub alone.")
        sweeps, info = await _fetch_impulses(state, payload.rew_url, ids)
        try:
            sweep_warnings = check_timing(info)
        except ValueError as exc:
            logger.warning("DBA optimizer: sweeps refused: %s", exc)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            sweep_warnings += check_noise(await source(state, payload.rew_url).noise_rows(list(ids.values())), ids)
        except (httpx.HTTPError, ValueError) as exc:
            logger.info("DBA optimizer: REW gave no noise figures: %s", exc)
        meta = {
            "timing": {name: str(d.get("timingReference", "")) for name, d in info.items()},
            "sweep_warnings": sweep_warnings,
            "titles": {"left": payload.left_title, "right": payload.right_title, "rear": payload.rear_title},
            "reference": {
                "delay_ms": payload.rear_delay_ms,
                "trim_db": payload.rear_trim_db,
                "inverted": payload.rear_inverted,
            },
            "saved_at": datetime.now(tz=UTC).isoformat(),
        }
    try:
        result = await asyncio.to_thread(optimize, sweeps["left"], sweeps["right"], sweeps["rear"], meta["reference"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result["warnings"] = [*meta.get("sweep_warnings", []), *result["warnings"]]
    if not payload.use_saved:
        await asyncio.to_thread(save_sweeps, path, sweeps, meta)
    logger.info(
        "DBA optimizer: sweeps=%s timing=%s rear measured at delay=%.2fms trim=%+.1fdB inverted=%s -> "
        "recommended delay=%.2fms (%.2f-%.2f about as good) trim=%+.1fdB inverted=%s; unevenness off=%.2f now=%.2f predicted=%.2f%s",
        meta["titles"],
        meta.get("timing", "unknown"),
        meta["reference"]["delay_ms"],
        meta["reference"]["trim_db"],
        meta["reference"]["inverted"],
        result["recommended"]["rear_delay_ms"],
        *result["delay_range_ms"],
        result["recommended"]["absorption_trim_db"],
        result["recommended"]["polarity_inverted"],
        result["metrics"]["off"]["unevenness"],
        result["metrics"]["reference"]["unevenness"],
        result["metrics"]["predicted"]["unevenness"],
        f"; warnings: {' | '.join(result['warnings'])}" if result["warnings"] else "",
    )
    return {"ok": True, "result": result, "saved": meta}


@router.post("/dba/optimize/verify")
async def verify_dba_optimizer(payload: DBAOptimizeVerifyRequest, request: Request) -> dict:
    """Compare a new DBA-on sweep with the prediction for the settings in use now."""
    from app.audio.dba_optimizer import load_sweeps, verify

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    saved = await asyncio.to_thread(load_sweeps, _dba_optimizer_path(state))
    if not saved:
        raise HTTPException(status_code=400, detail="Run the optimizer first.")
    sweeps, meta = saved
    measured = (await _fetch_impulses(state, payload.rew_url, {"check": payload.uuid}))[0]["check"]
    applied = {
        "delay_ms": cfg.dba.rear_delay_ms,
        "trim_db": cfg.dba.absorption_trim_db,
        "inverted": cfg.dba.polarity_inverted,
    }
    try:
        result = await asyncio.to_thread(
            verify, sweeps[payload.side], sweeps["rear"], measured, meta["reference"], applied
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info(
        "DBA optimizer check (%s): delay=%.2fms trim=%+.1fdB inverted=%s difference=%.2f dB (%s)",
        payload.side,
        applied["delay_ms"],
        applied["trim_db"],
        applied["inverted"],
        result["difference_db"],
        "matches" if result["matches"] else "does NOT match",
    )
    return {"ok": True, "result": result, "applied": applied}


@router.post("/rew/eq/import-measurement")
async def import_eq_measurement_from_rew_api(payload: REWEqImportRequest, request: Request) -> dict:
    """Fetch a full-range measurement from REW API and run Auto-EQ synthesis."""
    import httpx
    from app.audio.rew_client import fr_to_rew_txt
    from app.audio.rew_link import source

    client = source(request.app.state, payload.rew_url)
    try:
        fr = await client.get_frequency_response(payload.uuid, f_start=15.0, f_end=20000.0)
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=f"Failed to fetch measurement from REW API: {exc}") from exc

    txt = fr_to_rew_txt(fr["freqs"], fr["spl"], fr["phase"], payload.title)
    eq_payload = EQMeasurementImportRequest(
        preset_id=payload.preset_id,
        preset_name=payload.preset_name,
        channel=payload.channel,
        target_curve=payload.target_curve,
        content=txt,
    )
    return await import_eq_measurement(eq_payload, request)
