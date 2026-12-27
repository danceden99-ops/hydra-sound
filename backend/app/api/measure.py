"""`/api/measure/*`: subwoofer tuning with a microphone on the 16i16 (page Calibrate -> Subwoofer Tuning)."""

from __future__ import annotations

import asyncio
import logging
from typing import Literal

import httpx
from app.features import feature_available
from app.measure import session as sessions
from app.measure.rig import Halted
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/measure", tags=["measure"])
logger = logging.getLogger(__name__)

Position = Literal["seat", "left", "right", "second", "check", "front", "back", "up", "down", "sofa_left", "sofa_right"]


def _session(request: Request) -> sessions.Session:
    if not feature_available(request.app.state.config_store.get(), "sub_tuning"):
        raise HTTPException(status_code=404, detail="Subwoofer Tuning is part of the Full build, on the box that plays the front subwoofers.")
    return sessions.get(request.app.state)


async def _do(work):
    """Run one step; what the user can solve becomes a readable answer."""
    try:
        return await work if asyncio.iscoroutine(work) else work
    except (sessions.Refused, Halted) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"REW did not answer ({exc or type(exc).__name__}). Is REW open, with its API started (Preferences, API)?") from exc
    except (ValueError, KeyError, OverflowError, httpx.InvalidURL) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


async def _call(request: Request, fn, *args, **kwargs) -> dict:
    s = _session(request)

    async def step():
        res = fn(s, *args, **kwargs)
        return await res if asyncio.iscoroutine(res) else res

    out = await _do(step())
    return {**(out if isinstance(out, dict) else {}), "view": s.view(_page(request))}


def _page(request: Request) -> str:
    """Each open page gives itself a name."""
    return request.query_params.get("page", "")[:40]


async def _sound(request: Request, fn, *args) -> dict:
    """A step that plays something. The sound ends when the page that asked for it is gone."""
    s, page = _session(request), _page(request)
    before, s.page = s.page, page
    try:
        out = await _call(request, fn, *args)
    except HTTPException:  # refused: whoever plays something now goes on
        s.page = before
        raise
    return {**out, "view": s.view(page)}


@router.get("")
async def get_view(request: Request) -> dict:
    return _session(request).view(_page(request))


@router.get("/curves")
async def get_curves(request: Request) -> dict:
    return await asyncio.to_thread(_session(request).curves)


class Start(BaseModel):
    heard: bool = False  # the user has heard every output on its own speaker


@router.post("/start")
async def start(request: Request, body: Start | None = None) -> dict:
    return await _call(request, sessions.Session.start, bool(body and body.heard))


@router.post("/stop")
async def stop(request: Request) -> dict:
    """The STOP button. Never refused, whatever the build or the step."""
    s = getattr(request.app.state, "measure_session", None)
    if s is not None:
        await s.stop()
    return {"ok": True, "view": s.view(_page(request)) if s is not None else None}


@router.post("/end")
async def end(request: Request) -> dict:
    return await _call(request, sessions.Session.end)


class CalibrationFile(BaseModel):
    text: str = Field(max_length=400_000)
    name: str = Field(default="", max_length=200)


@router.post("/calibration-file")
async def calibration_file(body: CalibrationFile, request: Request) -> dict:
    return await _call(request, sessions.Session.set_calibration, body.text, body.name)


class Gain(BaseModel):
    gain: int = Field(ge=0, le=69)


@router.post("/gain")
async def gain(body: Gain, request: Request) -> dict:
    return await _call(request, sessions.Session.set_gain, body.gain)


class Noise(BaseModel):
    target: str | None = Field(default=None, max_length=40)
    drive_db: float | None = Field(default=None, ge=-70, le=0)


@router.post("/noise")
async def noise(body: Noise, request: Request) -> dict:
    return await _sound(request, sessions.Session.set_noise, body.target, body.drive_db)


class Meter(BaseModel):
    value: float = Field(ge=40, le=100)
    sure: bool = False


@router.post("/meter")
async def meter(body: Meter, request: Request) -> dict:
    return await _call(request, sessions.Session.set_meter, body.value, body.sure)


class Match(BaseModel):
    targets: list[str] | None = Field(default=None, max_length=12)


@router.post("/match")
async def match(body: Match, request: Request) -> dict:
    return await _sound(request, sessions.Session.match, body.targets)


class Sweep(BaseModel):
    position: Position = "seat"


@router.post("/sweep")
async def sweep(body: Sweep, request: Request) -> dict:
    return await _sound(request, sessions.Session.sweep, body.position)


class Spot(BaseModel):
    name: str = Field(max_length=60)


class SpotSweep(Spot):
    target: str = Field(max_length=40)
    position: Position = "seat"


@router.post("/spot/sweep")
async def spot_sweep(body: SpotSweep, request: Request) -> dict:
    """Only one sub, which was moved. All other sweeps stay."""
    return await _sound(request, sessions.Session.sweep_spot, body.target, body.name, body.position)


@router.post("/spot/compare")
async def spot_compare(request: Request) -> dict:
    s = _session(request)
    result = await _do(asyncio.to_thread(s.compare_spots))
    return {"result": result, "view": s.view(_page(request))}


@router.post("/spot/use")
async def spot_use(body: Spot, request: Request) -> dict:
    """The sub stays there. An empty name: it goes back to where it was."""
    return await _call(request, sessions.Session.use_spot, body.name)


class Point(BaseModel):
    x: float = Field(allow_inf_nan=False)
    y: float = Field(allow_inf_nan=False)


class Place(BaseModel):
    position: Position = "seat"
    mic: Point | None = None  # a click on the floor plan; None: take the note away


@router.post("/place")
async def place(body: Place, request: Request) -> dict:
    return await _call(request, sessions.Session.set_place, body.position, body.mic.model_dump() if body.mic else None)


class Forget(BaseModel):
    position: Position | None = None


@router.post("/forget")
async def forget(body: Forget, request: Request) -> dict:
    return await _call(request, sessions.Session.forget, body.position)


class Optimize(BaseModel):
    tune: list[str] = Field(max_length=8)
    cuts: bool = True
    profile_id: str = Field(default="", max_length=32)
    use_mains: bool = True
    own_subs: bool | None = None  # a movie profile gets its own polarity, left/right delays and EQ cuts
    seats: Literal["main", "two"] = "main"
    bass_db: float | None = Field(default=None, ge=-6, le=12)  # bass above the main speakers; None: leave the levels


@router.post("/optimize")
async def optimize(body: Optimize, request: Request) -> dict:
    s = _session(request)
    result = await _do(asyncio.to_thread(s.optimize, body.tune, body.cuts, body.profile_id, body.use_mains, body.own_subs, body.seats, body.bass_db))
    return {"result": result, "view": s.view(_page(request))}


class Sure(BaseModel):
    sure: bool = False  # everything gets louder, and the user knows it


@router.post("/apply")
async def apply(request: Request, body: Sure | None = None) -> dict:
    return await _call(request, sessions.Session.apply, bool(body and body.sure))


@router.post("/undo")
async def undo(request: Request, body: Sure | None = None) -> dict:
    return await _call(request, sessions.Session.undo, bool(body and body.sure))


class MimoFind(BaseModel):
    use: list[str] = Field(max_length=8)  # bus ids, and "rear"
    lead_ms: float = Field(default=30.0, ge=10, le=60)
    strength: Literal["gentle", "normal", "strong"] = "normal"
    bass_db: float = Field(default=0.0, ge=-6, le=6)


@router.post("/mimo/find")
async def mimo_find(body: MimoFind, request: Request) -> dict:
    """Starts the search. How far it is, and what it found, is in the view."""
    return await _call(request, sessions.Session.mimo_start, body.use, body.lead_ms, body.strength, body.bass_db)


@router.post("/mimo/cancel")
async def mimo_cancel(request: Request) -> dict:
    return await _call(request, sessions.Session.mimo_cancel)


class MimoRoomEq(BaseModel):
    room_eq: dict[str, str] = Field(max_length=16)  # output -> "", "off" or a preset


@router.post("/mimo/room-eq")
async def mimo_room_eq(body: MimoRoomEq, request: Request) -> dict:
    return await _call(request, sessions.Session.mimo_room_eq, body.room_eq)


@router.post("/mimo/check")
async def mimo_check(request: Request) -> dict:
    return await _sound(request, sessions.Session.mimo_check)


class MimoSwitch(Sure):
    on: bool


@router.post("/mimo/switch")
async def mimo_switch(body: MimoSwitch, request: Request) -> dict:
    return await _call(request, sessions.Session.mimo_switch, body.on, body.sure)


@router.post("/check")
async def check(request: Request) -> dict:
    return await _sound(request, sessions.Session.check)


class Rew(BaseModel):
    rew_url: str = Field(min_length=1, max_length=200)


@router.post("/rew/list")
async def rew_list(body: Rew, request: Request) -> dict:
    from app.audio.rew_client import REWClient

    _session(request)

    async def fetch():
        return await REWClient(body.rew_url).list_measurements()

    rows = await _do(fetch())
    return {"measurements": [{"uuid": str(m.get("uuid")), "title": str(m.get("title") or "")} for m in rows]}


@router.post("/rew/send")
async def rew_send(body: Rew, request: Request) -> dict:
    return await _call(request, sessions.Session.send_to_rew, body.rew_url)


class RewCompare(Rew):
    uuid: str = Field(max_length=80)
    target: str = Field(max_length=40)
    position: Position = "seat"


@router.post("/rew/compare")
async def rew_compare(body: RewCompare, request: Request) -> dict:
    return await _call(request, sessions.Session.compare_rew, body.rew_url, body.uuid, body.target, body.position)


class RewMains(Rew):
    left: str = Field(max_length=80)
    right: str = Field(max_length=80)
    sub: str = Field(max_length=80)
    target: str = Field(max_length=40)
    position: Position = "seat"
    sub2: str = Field(default="", max_length=80)  # a second sub measured both ways, to check the timing
    target2: str = Field(default="", max_length=40)


@router.post("/rew/mains")
async def rew_mains(body: RewMains, request: Request) -> dict:
    return await _call(request, sessions.Session.add_mains, body.rew_url, body.left, body.right, body.sub, body.target, body.position, body.sub2, body.target2)


@router.post("/rew/find")
async def rew_find(body: Rew, request: Request) -> dict:
    """Which sweeps of the main speakers REW has for each microphone place, by their names."""
    return await _call(request, sessions.Session.rew_find, body.rew_url)


@router.post("/rew/mains-all")
async def rew_mains_all(body: Rew, request: Request) -> dict:
    return await _call(request, sessions.Session.add_all_mains, body.rew_url)
