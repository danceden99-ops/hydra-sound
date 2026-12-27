"""`/api/room-plan`: the floor plan on which sweeps are placed. A picture and notes; no audio setting."""

from __future__ import annotations

from app.audio import rew_link, room_plan
from app.features import feature_available
from fastapi import APIRouter, Depends, HTTPException, Request


def _offered(request: Request) -> None:
    cfg = request.app.state.config_store.get()
    if not (feature_available(cfg, "rew_link") or feature_available(cfg, "sub_tuning")):
        raise HTTPException(status_code=404, detail="The floor plan is not available in this install profile.")


router = APIRouter(prefix="/api/room-plan", tags=["room-plan"], dependencies=[Depends(_offered)])


def _folder(request: Request):
    return request.app.state.config_store.path.parent


@router.get("")
def get_plan(request: Request) -> dict:
    """The plan, and for each speaker on it the sweeps it can be chosen for."""
    room = room_plan.load(_folder(request))
    names = rew_link.speakers(request.app.state.config_store.get())
    return {
        "plan": room.model_dump() if room else None,
        "plays": {s.id: room_plan.matches(s, names) for s in room.spots if s.kind == "speaker"} if room else {},
        "also": {s.id: room_plan.matches(s, names, s.also) for s in room.spots if s.kind == "speaker" and s.also} if room else {},
        "speakers": [{"id": k, "name": v} for k, v in names.items()],
        "revision": room_plan.revision(_folder(request)),
    }


@router.put("")
async def put_plan(request: Request) -> dict:
    """Save an imported or changed plan."""
    raw = await request.body()
    if len(raw) > room_plan.MAX_BYTES:
        raise HTTPException(status_code=413, detail="This file is too large for a floor plan.")
    try:
        room = room_plan.parse(await request.json())
    except room_plan.RoomPlanError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="This is not a floor plan file.") from exc
    try:
        room_plan.save(_folder(request), room)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Not saved: {exc}") from exc
    return get_plan(request)


@router.delete("")
def delete_plan(request: Request) -> dict:
    """The labels on sweeps stay."""
    (_folder(request) / room_plan.FILE).unlink(missing_ok=True)
    return get_plan(request)
