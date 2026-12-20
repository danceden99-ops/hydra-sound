"""`/api/v2/*`: new shapes for the v2 UI. Additive only; classic `/api/*` is unchanged.

Phase 2 added the read-only views. Phase 3c adds `POST /api/v2/apply`, which applies several
settings sections in one request by calling the classic handlers, so classic behaviour (device
change volume reset, USB safety mute, EQ live swap, renderer restarts...) is shared, not copied.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from app.api import routes as classic
from app.audio.bus import bus_mode, bus_view, get_bus, render_bus_camilladsp_yaml
from app.config import HydraConfig
from app.settings_index import settings_index
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ValidationError

router = APIRouter(prefix="/api/v2", tags=["v2"])
logger = logging.getLogger(__name__)

_MASK = "********"
# Rear DBA configs are rendered at 96 kHz by the DBA endpoints; keep the view consistent.
_REAR_DBA_DEFAULT_RATE = 96000


def _masked(data: dict) -> dict:
    renderers = data.get("renderers", {})
    for rid in ("spotify", "qobuz"):
        section = renderers.get(rid) or {}
        if section.get("password"):
            section["password"] = _MASK
    network = data.get("network", {})
    if network.get("wifi_password"):
        network["wifi_password"] = _MASK
    ha = data.get("home_assistant", {})
    if ha.get("token"):
        ha["token"] = _MASK
    return data


def _default_rate(request: Request, cfg: HydraConfig, bus_id: str) -> int:
    bus = get_bus(cfg, bus_id)
    if bus is not None and bus_mode(cfg, bus) == "rear_dba":
        return _REAR_DBA_DEFAULT_RATE
    stream = getattr(getattr(request.app.state, "orchestrator", None), "stream", None)
    return int(getattr(stream, "incoming_rate", None) or 44100)


def _bus_or_404(cfg: HydraConfig, bus_id: str):
    bus = get_bus(cfg, bus_id)
    if bus is None:
        raise HTTPException(status_code=404, detail=f"No output bus '{bus_id}'.")
    return bus


@router.get("/config")
async def get_config_v2(request: Request) -> dict:
    """The config in its v2 shape, with each bus's derived DBA role and DSP chain."""
    cfg: HydraConfig = request.app.state.config_store.get()
    data = _masked(cfg.model_dump())
    data["outputs"] = [bus_view(cfg, b, capture_rate=_default_rate(request, cfg, b.id)) for b in cfg.outputs]
    return data


@router.get("/settings")
async def get_settings_index(request: Request) -> dict:
    """Every simple setting with its page and edit kind (settings search, generated forms)."""
    return settings_index(request.app.state.config_store.get())


@router.get("/outputs")
async def list_outputs(request: Request) -> dict:
    cfg: HydraConfig = request.app.state.config_store.get()
    return {"outputs": [bus_view(cfg, b, capture_rate=_default_rate(request, cfg, b.id)) for b in cfg.outputs]}


@router.get("/outputs/{bus_id}")
async def get_output(bus_id: str, request: Request) -> dict:
    cfg: HydraConfig = request.app.state.config_store.get()
    bus = _bus_or_404(cfg, bus_id)
    return bus_view(cfg, bus, capture_rate=_default_rate(request, cfg, bus_id))


@router.get("/outputs/{bus_id}/camilladsp.yml", response_class=PlainTextResponse)
async def get_output_yaml(
    bus_id: str,
    request: Request,
    rate: int | None = Query(default=None, ge=8000, le=768000, description="Capture sample rate"),
) -> PlainTextResponse:
    """Read-only "View generated CamillaDSP YAML" for one bus, from the current settings.

    This is what the settings generate; while CamillaDSP is bypassed (bit-perfect) it is
    not running. The live config is at GET /api/audio/camilladsp/inspect.
    """
    cfg: HydraConfig = request.app.state.config_store.get()
    bus = _bus_or_404(cfg, bus_id)
    capture_rate = rate or _default_rate(request, cfg, bus_id)
    text = render_bus_camilladsp_yaml(cfg, bus, capture_rate=capture_rate)
    header = f"# Hydra Sound — {bus.name} ({bus.id}), {bus_mode(cfg, bus)} mode, capture {capture_rate} Hz\n"
    return PlainTextResponse(header + text, media_type="text/yaml")


# --------------------------------------------------------------------------- batch apply

SectionName = Literal["device", "volume", "eq", "renderers", "sync", "system", "ir", "home_assistant", "network"]

# section -> (request model, classic handler). The order is the order they are applied in:
# audio first, the network last so a dropped connection cannot strand the others.
_SECTIONS: dict[str, tuple[type[BaseModel], Any]] = {
    "device": (classic.AudioOutputConfig, classic.update_audio_config),
    "volume": (classic.VolumeConfig, classic.update_volume_config),
    "eq": (classic.RoomEQConfig, classic.update_eq_config),
    "renderers": (classic.RenderersConfig, classic.update_renderers_config),
    "sync": (classic.DBAConfigUpdateRequest, classic.update_dba_config),
    "system": (classic.SystemConfig, classic.update_system_config),
    "ir": (classic.IRConfig, classic.update_ir_config),
    "home_assistant": (classic.HomeAssistantUpdateRequest, classic.update_home_assistant_config),
    "network": (classic.NetworkConfig, classic.update_network_config),
}


class ApplySection(BaseModel):
    section: SectionName
    payload: dict[str, Any]


class ApplyRequest(BaseModel):
    sections: list[ApplySection]


@router.post("/apply")
async def apply_sections(body: ApplyRequest, request: Request) -> dict:
    """Apply several settings sections in one request.

    Every section is validated first; if any is invalid nothing is applied (422 naming the
    section). Valid sections are then applied in a fixed order through the classic handlers.
    The first failure stops the run: later sections are reported as skipped, earlier ones stay
    applied. The reply always says which is which, so a UI can keep only the unapplied edits.
    """
    seen: set[str] = set()
    parsed: dict[str, BaseModel] = {}
    problems: list[dict] = []
    for item in body.sections:
        if item.section in seen:
            problems.append({"loc": ["body", item.section], "msg": "Section sent twice."})
            continue
        seen.add(item.section)
        model_cls = _SECTIONS[item.section][0]
        try:
            parsed[item.section] = model_cls(**item.payload)
        except ValidationError as exc:
            for err in exc.errors():
                problems.append(
                    {"loc": ["body", item.section, *[str(p) for p in err["loc"]]], "msg": str(err["msg"]).removeprefix("Value error, ")}
                )
    if problems:
        # Field paths and messages only: never the submitted values (they can hold credentials).
        logger.warning(
            "v2 apply rejected, nothing applied: %s",
            "; ".join(f"{'.'.join(str(p) for p in pr['loc'][1:])}: {pr['msg']}" for pr in problems),
        )
        raise HTTPException(status_code=422, detail=problems)
    logger.info(
        "v2 apply: %s",
        ", ".join(f"{i.section}[{','.join(sorted(i.payload))}]" for i in body.sections),
    )

    results: list[dict] = []
    failed = False
    for name, (_, handler) in _SECTIONS.items():
        if name not in parsed:
            continue
        if failed:
            results.append({"section": name, "status": "skipped"})
            continue
        try:
            res = await handler(parsed[name], request)
            results.append({"section": name, "status": "applied", "result": res})
            if isinstance(res, dict) and res.get("ok") is False:
                results[-1]["status"] = "failed"
                results[-1]["error"] = str(res.get("error") or res.get("details") or "The change was saved but could not be applied.")
                failed = True
        except HTTPException as exc:
            failed = True
            logger.warning("v2 apply: section %s failed: %s", name, exc.detail)
            results.append({"section": name, "status": "failed", "error": str(exc.detail)})
        except Exception as exc:  # a handler bug must not hide what was already applied
            failed = True
            logger.exception("v2 apply: section %s crashed", name)
            results.append({"section": name, "status": "failed", "error": f"{type(exc).__name__}: {exc}"})
    logger.log(
        logging.WARNING if failed else logging.INFO,
        "v2 apply done: %s",
        ", ".join(f"{r['section']}={r['status']}" for r in results),
    )
    return {"ok": not failed, "results": results}
