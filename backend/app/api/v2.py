"""`/api/v2/*`: new shapes for the v2 UI. Additive only; classic `/api/*` is unchanged.

Read-only in phase 2. Writes still go through the classic endpoints (which now act on
Bus 1) until the batch-apply endpoint in phase 3 decides how changes are applied.
"""

from __future__ import annotations

from app.audio.bus import bus_mode, bus_view, get_bus, render_bus_camilladsp_yaml
from app.config import HydraConfig
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

router = APIRouter(prefix="/api/v2", tags=["v2"])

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
