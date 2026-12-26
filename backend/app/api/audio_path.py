"""`/api/v2/audio-path`: what plays where, for the picture on Audio Setup. Changes no audio setting."""

from __future__ import annotations

from app.api.layouts import _do, _offered, _store
from app.api.v2 import MultichannelUpdateRequest, _merge_multichannel
from app.audio import path_view
from app.config import HydraConfig
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/v2/audio-path", tags=["v2-audio-path"], dependencies=[Depends(_offered)])


class WiringRequest(BaseModel):
    layout: str | None = Field(default=None, max_length=40)


class VisibilityRequest(BaseModel):
    always: bool


@router.get("")
def get_path(request: Request, profile: str | None = Query(None, max_length=40)) -> dict:
    """The saved settings as a path, for the active DSP profile or a preview of another one."""
    cfg: HydraConfig = request.app.state.config_store.get()
    try:
        return path_view.for_profile(cfg, profile, _store(request).wiring())
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="There is no DSP profile with that name.") from exc


@router.post("/draft")
def describe_draft(body: MultichannelUpdateRequest, request: Request) -> dict:
    """The same for Multichannel settings that are not applied yet. Nothing is saved."""
    cfg: HydraConfig = request.app.state.config_store.get()
    try:
        new = _merge_multichannel(cfg, body)
    except HTTPException as exc:
        return {"problems": exc.detail if isinstance(exc.detail, list) else [str(exc.detail)]}
    return path_view.for_profile(new, None, _store(request).wiring())


@router.put("/wiring")
def set_wiring(body: WiringRequest, request: Request) -> dict:
    """Choose the layout that lists this system's cables (None: no list)."""
    _do(_store(request).set_wiring, body.layout)
    return {"ok": True}


@router.get("/visibility")
def get_visibility(request: Request) -> dict:
    return path_view.visibility(request.app.state.config_store.get(), _store(request).always_show())


@router.put("/visibility")
def set_visibility(body: VisibilityRequest, request: Request) -> dict:
    """Keep the Audio Setup page in the menu, also without a multi-output interface."""
    _do(_store(request).set_always_show, body.always)
    return get_visibility(request)
