"""Web addresses: backups and restoring them."""

from __future__ import annotations

import asyncio
import logging

from app.audio.camilladsp import (
    get_effective_max_volume,
    safe_max_volume,
)
from app.config import (
    HydraConfig,
)
from app.system.backup import (
    create_backup_bytes,
    list_server_backups,
    resolve_server_backup,
    restore_backup_bytes,
    save_backup_to_server,
)
from app.system.monitor import (
    get_app_version_info,
)
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

router = APIRouter()
logger = logging.getLogger("app.api.routes")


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
