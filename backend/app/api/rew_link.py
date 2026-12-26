"""`/api/rew/link`: REW's sweeps on the page Calibrate -> REW Sweeps. Reads from REW, never writes to it."""

from __future__ import annotations

from app.audio import rew_link
from app.features import feature_available
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field


def _offered(request: Request) -> None:
    if not feature_available(request.app.state.config_store.get(), "rew_link"):
        raise HTTPException(status_code=404, detail="REW Sweeps is not available in this install profile.")


router = APIRouter(prefix="/api/rew/link", tags=["rew-link"], dependencies=[Depends(_offered)])


class LinkRequest(BaseModel):
    enabled: bool | None = None
    url: str | None = Field(default=None, max_length=200)


class Point(BaseModel):
    x: float = Field(allow_inf_nan=False)
    y: float = Field(allow_inf_nan=False)


class LabelRequest(BaseModel):
    speaker: str = Field(default="", max_length=60)
    position: str = Field(default="", max_length=60)  # or "spot:<id>", a seat on the floor plan
    place: str = Field(default="", max_length=60)
    dba: bool | None = None  # was the rear DBA sub on; None: not known (next sweep: as Hydra is then)
    fir: bool | None = None  # was Room EQ / FIR on
    mic: Point | None = None  # a click on the floor plan; decides the position


def _mic(body: LabelRequest) -> dict | None:
    return body.mic.model_dump() if body.mic else None


def _do(request: Request, name: str, *args, **kwargs) -> dict:
    link = rew_link.get(request.app.state)
    try:
        getattr(link, name)(*args, **kwargs)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="This sweep is not on the list any more.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Not saved: {exc}") from exc
    return link.view()


# async: the link belongs to the event loop.
@router.get("")
async def get_link(request: Request) -> dict:
    return rew_link.get(request.app.state).view()


@router.put("")
async def set_link(body: LinkRequest, request: Request) -> dict:
    """Switch the link on or off, or change REW's address."""
    return _do(request, "configure", enabled=body.enabled, url=body.url)


@router.put("/next")
async def set_next(body: LabelRequest, request: Request) -> dict:
    """What the next sweep will measure, and where the microphone is."""
    return _do(request, "set_next", body.speaker, body.position, body.place, body.dba, body.fir, _mic(body))


@router.put("/sweeps/{uuid}")
async def label_sweep(uuid: str, body: LabelRequest, request: Request) -> dict:
    return _do(request, "label", uuid, body.speaker, body.position, body.place, body.dba, body.fir, _mic(body))


@router.delete("/sweeps/{uuid}")
async def remove_sweep(uuid: str, request: Request) -> dict:
    """Off Hydra's list. The measurement stays in REW."""
    return _do(request, "remove", uuid)


@router.post("/removed/restore")
async def restore_removed(request: Request) -> dict:
    return _do(request, "restore_removed")
