"""Web addresses: reading measurements from REW."""

from __future__ import annotations

import logging
from typing import Literal

from app.api.web_common import DBAAnalyzeRequest, EQMeasurementImportRequest
from app.api.web_dba import analyze_dba_rew
from app.api.web_eq import import_eq_measurement
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

router = APIRouter()
logger = logging.getLogger("app.api.routes")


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
