"""`/api/rew/link`: REW's sweeps on the page Calibrate -> REW Sweeps. Reads from REW, never writes to it.
Only the list of sweeps (mutes) and the alignment (delays, on Apply) change settings of Hydra."""

from __future__ import annotations

from typing import Literal

from app.audio import rew_align, rew_link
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


def _view(request: Request) -> dict:
    return {**rew_link.get(request.app.state).view(), "align_last": rew_align.last(request.app.state)}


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
    return _view(request)


# async: the link belongs to the event loop.
@router.get("")
async def get_link(request: Request) -> dict:
    return _view(request)


@router.put("")
async def set_link(body: LinkRequest, request: Request) -> dict:
    """Switch the link on or off, or change REW's address."""
    return _do(request, "configure", enabled=body.enabled, url=body.url)


@router.post("/check")
async def check_link(body: LinkRequest) -> dict:
    """Probe the given REW API address (read-only) and return whether REW responded."""
    from app.audio.rew_client import REWClient, normalize_rew_base_url

    raw = (body.url or "").strip()
    if not raw:
        return {"ok": False, "url": "", "error": "Enter the IP address of the PC running REW."}
    try:
        base = normalize_rew_base_url(raw)
    except ValueError as exc:
        return {"ok": False, "url": raw, "error": str(exc)}
    alive = await REWClient(base, timeout=3.0).is_alive()
    if alive:
        return {"ok": True, "url": base, "message": f"Connected to REW API at {base}."}
    return {
        "ok": False,
        "url": base,
        "error": f"No REW server responded at {base}. Check the IP address, confirm REW is open with its API started (-api -host 0.0.0.0), and check the firewall for port 4735.",
    }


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


# ------------------------------------------------------------------ one sweep after the other


class GuideRequest(BaseModel):
    set: str = Field(max_length=20)
    mute: bool = True


async def _guide(request: Request, name: str, *args) -> dict:
    link = rew_link.get(request.app.state)
    try:
        await getattr(link.guide, name)(*args)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _view(request)


@router.post("/guide/start")
async def start_guide(body: GuideRequest, request: Request) -> dict:
    return await _guide(request, "start", body.set, body.mute)


@router.post("/guide/{step}")
async def guide_step(step: Literal["again", "skip", "stop"], request: Request) -> dict:
    return await _guide(request, step)


# ------------------------------------------------------------------ two sweeps, and the Alignment Tool


@router.get("/compare")
async def compare_sweeps(earlier: str, later: str, request: Request) -> dict:
    link = rew_link.get(request.app.state)
    try:
        found = await link.compare(earlier, later)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="This sweep is not on the list any more.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {**found, "note": rew_link.repeat_note(found)}


class AlignRequest(BaseModel):
    uuid: str = Field(max_length=80)
    outputs: list[str] = Field(default_factory=list, max_length=8)  # what played in sweep B; empty: guess from its name
    side: Literal["both", "left", "right"] = "both"
    profiles: bool = True  # the same in the other DSP profiles
    apply: bool = False
    sure: bool = False


@router.post("/align")
async def align(body: AlignRequest, request: Request) -> dict:
    """What an aligned sum of REW's Alignment Tool means for the delays; with ``apply`` it is set."""
    call = rew_align.apply if body.apply else rew_align.look
    args = (body.sure,) if body.apply else ()
    try:
        out = await call(request.app.state, body.uuid, body.outputs, body.side, body.profiles, *args)
    except rew_align.Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    cfg = request.app.state.config_store.get()
    return {**out, "last": rew_align.last(request.app.state), "outputs": [{"id": b.id, "name": b.name} for b in cfg.outputs] if cfg.multichannel.enabled else [], "other_profiles": [p.name for p in cfg.profiles.profiles if cfg.profiles.enabled and p.captured and p.id != cfg.profiles.active_id]}


@router.post("/align/undo")
async def undo_align(request: Request) -> dict:
    try:
        await rew_align.undo(request.app.state)
    except rew_align.Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True, "last": rew_align.last(request.app.state)}
