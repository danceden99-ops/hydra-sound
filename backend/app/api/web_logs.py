"""Web addresses: the program log."""

from __future__ import annotations

import asyncio
import logging

from app.api.web_common import _mark_log, _read_camilladsp_log_lines
from app.config import (
    HydraConfig,
)
from app.output import watch as output_check
from app.system.confidence import result_lines
from app.system.dba_diag import collect_dba_diagnostics
from app.system.latency_report import latency_lines
from app.system.logheader import build_log_header
from app.system.monitor import (
    get_app_version_info,
    get_installed_module_versions,
    get_pi_hardware_info,
)
from app.system.os_tuning import CAMILLA_LOG_PATH
from app.system.setup_report import setup_lines
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field

router = APIRouter()
logger = logging.getLogger("app.api.routes")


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
    header = [*header, *output_check.header_lines(output_check.stops(cfg))]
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
        header = [*header, *await asyncio.to_thread(collect_dba_diagnostics, cfg, request.app.state.config_store.path.parent)]
    except Exception as exc:
        header = [*header, f"# (DBA diagnostics unavailable: {exc})"]
    lines = [*header, "", *lines]
    content = "\n".join(lines) + "\n"
    return PlainTextResponse(
        content=content,
        media_type="text/plain",
        headers={"Content-Disposition": 'attachment; filename="hydrasound.log"'},
    )
