"""REST API for the Weekly Health & Utilization Digest (`/api/v2/reporting`)."""

from __future__ import annotations

from typing import Literal

from app.config import HydraConfig
from app.reporting.delivery import SMTP_PASSWORD_KEY
from app.reporting.digest import load_cached_digest
from app.system.secrets import get_secret, set_secret
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/v2/reporting", tags=["v2-reporting"])


class ReportingUpdate(BaseModel):
    enabled: bool | None = None
    day_of_week: int | None = Field(default=None, ge=0, le=6)
    hour: int | None = Field(default=None, ge=0, le=23)
    minute: int | None = Field(default=None, ge=0, le=59)
    defer_while_playing: bool | None = None
    delivery: Literal["smtp", "home_assistant", "preview_only"] | None = None
    smtp_host: str | None = None
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_tls: Literal["none", "starttls", "ssl"] | None = None
    smtp_user: str | None = None
    smtp_from: str | None = None
    smtp_to: str | None = None
    smtp_password: str | None = None  # stored in secrets.json (mode 0600), never in config.json
    clear_smtp_password: bool = False
    backup_stale_days: int | None = Field(default=None, ge=1, le=365)
    auto_confidence_tests: bool | None = None
    confidence_max_age_days: int | None = Field(default=None, ge=1, le=90)
    confidence_test_seconds: int | None = Field(default=None, ge=10, le=300)
    alert_follower_offline: bool | None = None
    alert_undervoltage: bool | None = None
    alert_output_check_stop: bool | None = None
    alert_xrun_storm: bool | None = None


def _view(request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    config_dir = state.config_store.path.parent
    sched = getattr(state, "reporting_scheduler", None)
    cached = load_cached_digest(config_dir)
    return {
        "config": cfg.reporting.model_dump(),
        "has_smtp_password": bool(get_secret(config_dir, SMTP_PASSWORD_KEY)),
        "scheduler": {
            "last_run_week": sched.last_run_week if sched else "",
            "last_delivery_status": sched.last_delivery_status if sched else "",
            "last_error": sched.last_error if sched else "",
            "deferred": bool(sched.deferred) if sched else False,
        },
        "last_digest": cached["payload"] if cached else None,
    }


@router.get("")
def get_reporting(request: Request) -> dict:
    return _view(request)


@router.put("")
def update_reporting(payload: ReportingUpdate, request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    config_dir = state.config_store.path.parent
    updates = payload.model_dump(exclude_unset=True)
    new_pw = updates.pop("smtp_password", None)
    clear_pw = updates.pop("clear_smtp_password", False)
    if clear_pw:
        set_secret(config_dir, SMTP_PASSWORD_KEY, None)
    elif new_pw is not None and new_pw != "":
        set_secret(config_dir, SMTP_PASSWORD_KEY, new_pw)
    if updates:
        cfg.reporting = cfg.reporting.model_copy(update=updates)
        state.config_store.save(cfg)
    return _view(request)


@router.get("/last")
def get_last_digest(request: Request) -> dict:
    cached = load_cached_digest(request.app.state.config_store.path.parent)
    if cached is None:
        raise HTTPException(status_code=404, detail="No digest has been generated yet.")
    return cached


@router.post("/generate")
async def generate_digest(request: Request) -> dict:
    sched = getattr(request.app.state, "reporting_scheduler", None)
    if sched is None:
        raise HTTPException(status_code=503, detail="Reporting scheduler is not running.")
    cfg: HydraConfig = request.app.state.config_store.get()
    try:
        built = await sched.generate_and_cache(
            run_auto_tests=cfg.reporting.auto_confidence_tests,
            deliver_now=False,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"ok": True, "subject": built["subject"], "payload": built["payload"]}


@router.post("/send-now")
async def send_report_now(request: Request) -> dict:
    sched = getattr(request.app.state, "reporting_scheduler", None)
    if sched is None:
        raise HTTPException(status_code=503, detail="Reporting scheduler is not running.")
    cfg: HydraConfig = request.app.state.config_store.get()
    try:
        built = await sched.generate_and_cache(
            run_auto_tests=cfg.reporting.auto_confidence_tests,
            deliver_now=True,
            kind="immediate",
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "ok": True,
        "status": sched.last_delivery_status,
        "subject": built["subject"],
        "payload": built["payload"],
    }


@router.post("/test")
async def send_test_digest(request: Request) -> dict:
    sched = getattr(request.app.state, "reporting_scheduler", None)
    if sched is None:
        raise HTTPException(status_code=503, detail="Reporting scheduler is not running.")
    try:
        built = await sched.generate_and_cache(run_auto_tests=False, deliver_now=True, kind="test")
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "ok": True,
        "status": sched.last_delivery_status,
        "subject": built["subject"],
    }
