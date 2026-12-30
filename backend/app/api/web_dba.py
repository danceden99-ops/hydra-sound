"""Web addresses: the DBA rear sub, its analysis and optimizer, and the CamillaDSP view."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from app.api.web_common import DBAAnalyzeRequest
from app.audio.camilladsp import (
    CAMILLA_WS_PORT,
    get_effective_max_volume,
)
from app.audio.dba_analyzer import analyze_rew_dba, build_dba_filter_package_zip
from app.audio.dba_pipeline import (
    compute_rear_dba_delay_ms,
    compute_room_acoustics,
    drop_front_fir_compensation,
    rear_full_level_percent,
    render_rear_dba_camilladsp_yaml,
)
from app.audio.pipeline import has_alsa_cdsp
from app.config import (
    DBAConfig,
    HydraConfig,
    PTPConfig,
)
from app.features import (
    node_role_conflict,
)
from app.output import watch as output_check
from app.renderers.aes67_tx import TEE_SOURCE
from app.system.dba_diag import clock_snapshot, delay_summary
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

router = APIRouter()
logger = logging.getLogger("app.api.routes")


class DBAConfigUpdateRequest(BaseModel):
    node_role: Literal["standalone", "master", "slave_dba"] | None = None
    ptp: PTPConfig | None = None
    dba: DBAConfig | None = None
    recompute_delay: bool = False


class DBAOSTuningRequest(BaseModel):
    enabled: bool
    interface: str = "eth0"
    disable_wifi_bt: bool = False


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
    log = logger
    async with state.volume_controller._lock:
        faded = False
        if has_alsa_cdsp():
            try:
                result = await state.pipeline.camilla.apply_rear_dba_live(cfg.audio, cfg.volume)
                faded = result == "applied"  # it muted the running audio
            except output_check.OutputRefused as exc:
                log.warning("DBA rear: the new settings are saved but not used, the old ones play on: %s", exc)
                return "refused"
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
