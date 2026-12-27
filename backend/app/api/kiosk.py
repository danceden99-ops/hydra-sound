"""`/api/kiosk/*`: the status screen on HDMI. Display only: nothing here changes the sound."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Literal

from app.api.routes import get_audio_health
from app.kiosk import rest, source, status
from app.kiosk.supervisor import render_preview
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/kiosk", tags=["kiosk"])
_own: dict = {"at": 0.0, "value": None}


async def _own_screen(state) -> dict:
    """Once a second at most, however many displays ask."""
    now = time.monotonic()
    if _own["value"] is None or now - _own["at"] >= 0.8 or _own.get("state") is not state:
        await status.tick(state)
        _own.update(value=status.build(state, await get_audio_health(state, state.config_store.get())), at=now, state=state)
    return _own["value"]


@router.get("/screen")
async def get_screen(request: Request, hops: int = Query(0, ge=0, le=8)) -> dict:
    """What a display on this box shows: the main box's status."""
    state = request.app.state
    found = await state.kiosk_main.screen(state, state.config_store.get(), hops)
    if found is None:
        found = {**await _own_screen(state), "browsed_s": state.kiosk_rest.browsed_s()}
    # Sleep and dimming are for the display on this box; another box that asks decides for its own.
    return found if hops else {**found, "panel": await rest.update(state, found)}


@router.get("/volume")
async def get_volume(request: Request) -> dict:
    """Only the volume, for a display that asks often. ``ask``: another box's volume is shown; it is there."""
    state = request.app.state
    cfg = state.config_store.get()
    if (main := source.main_box(state, cfg)) is not None:
        return {"ask": state.kiosk_main.answered or main[1]}
    return {"percent": cfg.volume.current_volume, "muted": bool(cfg.volume.muted)}


class TryScreen(BaseModel):
    stage: Literal["bright", "dim"] = "dim"
    look: Literal["warm", "grey", "half", "quarter", "full"] = "warm"
    backlight: int = Field(default=0, ge=0, le=100)
    dim_backlight: int = Field(default=50, ge=0, le=100)
    seconds: int = Field(default=30, ge=5, le=120)


@router.post("/try")
async def try_screen(body: TryScreen, request: Request) -> dict:
    """Show a look on this box's display for a moment. Saves nothing."""
    request.app.state.kiosk_rest.try_out(body.model_dump(exclude={"seconds"}), body.seconds)
    return {"ok": True}


@router.get("/art/{art}")
async def get_art(art: str, request: Request, hops: int = Query(0, ge=0, le=8)) -> Response:
    """The cover of what plays now. Only that one, whatever is asked for."""
    if len(art) != 16 or not art.isalnum():
        raise HTTPException(status_code=404, detail="No such cover.")
    state = request.app.state
    data = await state.kiosk_main.art(state, state.config_store.get(), art, hops)
    if data is None:
        url = state.orchestrator.stream.artwork_url
        data = await state.kiosk_cover.get(url) if status.art_id(url) == art else b""
    if not data:
        raise HTTPException(status_code=404, detail="No such cover.")
    return Response(data, media_type="application/octet-stream", headers={"X-Content-Type-Options": "nosniff"})


@router.post("/activity")
async def activity(request: Request) -> dict:
    """Somebody uses this box's web page: no screen saver for the next minutes."""
    request.app.state.kiosk_idle.touch()
    request.app.state.kiosk_rest.touch()
    return {"ok": True}


@router.get("/display")
async def get_display(request: Request) -> dict:
    """Is a display connected to this box, and does it show the status?"""
    return request.app.state.kiosk_display.view(request.app.state)


@router.get("/preview.png")
async def preview(request: Request, saver: bool = False, look: str = Query("", max_length=8)) -> Response:
    """The picture as a display on this box would show it now, for a look without one."""
    screen = {**await get_screen(request, 0)}
    screen["saver"] = saver
    screen["panel"] = {"stage": "dim" if look else "bright", "look": look}
    try:
        cover = (await get_art(screen["art"], request, 0)).body if screen.get("art") else b""
    except HTTPException:
        cover = b""
    try:
        png = await asyncio.to_thread(render_preview, screen, bytes(cover))
    except Exception as exc:
        logging.getLogger(__name__).warning("status screen: no preview: %s", exc)
        raise HTTPException(status_code=500, detail="The picture could not be drawn. See the log.") from exc
    return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})
