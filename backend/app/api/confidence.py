"""`/api/confidence/*`: Leader -> Follower confidence tests (see app/system/confidence.py)."""

from __future__ import annotations

import asyncio
from typing import Literal

from app.audio import equipment
from app.features import feature_available
from app.system.confidence import (
    DURATIONS,
    AdatEcho,
    ConfidenceRunner,
    Echo,
    adat_ready,
)
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field


def _offered(request: Request) -> None:
    if not feature_available(request.app.state.config_store.get(), "confidence"):
        raise HTTPException(status_code=404, detail="Confidence Tests are not available in this install profile.")


router = APIRouter(prefix="/api/confidence", tags=["confidence"], dependencies=[Depends(_offered)])


class StartRequest(BaseModel):
    test: Literal["aes67", "adat"]
    follower_uuid: str
    seconds: int = 30


class FollowerRequest(BaseModel):
    seconds: float = Field(ge=1, le=3700)


def _part(state, name: str, make):
    if getattr(state, name, None) is None:
        setattr(state, name, make())
    return getattr(state, name)


def _runner(state) -> ConfidenceRunner:
    return _part(state, "confidence_runner", lambda: ConfidenceRunner(state))


def _echo(state) -> Echo:
    return _part(state, "confidence_echo", Echo)


def _adat_echo(state) -> AdatEcho:
    return _part(state, "confidence_adat_echo", lambda: AdatEcho(state))


@router.get("")
async def get_confidence(request: Request) -> dict:
    state = request.app.state
    cfg = state.config_store.get()
    runner = _runner(state)
    leader = cfg.cluster.role == "leader"
    return {
        **runner.view(),
        "leader": leader,
        "followers": [
            {"uuid": f.uuid, "name": f.name or f.ip, "online": f.status == "online"}
            for f in (cfg.cluster.known_followers if leader else [])
        ],
        "durations": list(DURATIONS),
        # Reading the mixer while a test runs would get in its way.
        "adat": None if runner.running else await asyncio.to_thread(adat_ready),
    }


@router.post("/start")
async def start_confidence(body: StartRequest, request: Request) -> dict:
    state = request.app.state
    cfg = state.config_store.get()
    if cfg.cluster.role != "leader":
        raise HTTPException(status_code=409, detail="Run confidence tests from the cluster Leader.")
    follower = next((f for f in cfg.cluster.known_followers if f.uuid == body.follower_uuid), None)
    if follower is None or follower.status != "online":
        raise HTTPException(status_code=409, detail="Choose a follower that is online.")
    if body.seconds not in DURATIONS:
        raise HTTPException(status_code=422, detail=f"seconds must be one of {DURATIONS}")
    latency = getattr(state, "latency_test", None)
    if body.test == "adat" and latency is not None and latency.running:
        raise HTTPException(status_code=409, detail="The Latency Test is running. Wait for it to finish.")
    runner = _runner(state)
    try:
        runner.start(body.test, follower, body.seconds)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return runner.view()


@router.post("/stop")
async def stop_confidence(request: Request) -> dict:
    runner = _runner(request.app.state)
    await runner.stop()
    return runner.view()


# ---------------------------------------------------------------- what the Leader asks a Follower
@router.get("/follower/ready")
async def follower_ready(request: Request) -> dict:
    """Version, ADAT readiness and anything the equipment monitor sees wrong."""
    cfg = request.app.state.config_store.get()
    problems = []
    if equipment.active(cfg) and equipment.MONITOR.result:
        problems = equipment.MONITOR.result["problems"]
    version = (getattr(request.app.state, "cluster_version_info", None) or {}).get("app_version") or ""
    return {"version": str(version), "adat": await asyncio.to_thread(adat_ready), "problems": problems}


@router.post("/follower/echo")
async def follower_echo(body: FollowerRequest, request: Request) -> dict:
    try:
        _echo(request.app.state).start(body.seconds + 5)
    except OSError as exc:
        raise HTTPException(status_code=409, detail=f"Cannot listen for the test stream: {exc}") from exc
    return {"ok": True}


@router.delete("/follower/echo")
async def follower_echo_stop(request: Request) -> dict:
    await asyncio.to_thread(_echo(request.app.state).stop)
    return {"ok": True}


@router.get("/follower/adat")
async def follower_adat_ready() -> dict:
    ready = await asyncio.to_thread(adat_ready)
    if not ready["ok"]:
        raise HTTPException(status_code=409, detail=ready["reason"])
    return {"ok": True}


@router.post("/follower/adat")
async def follower_adat(body: FollowerRequest, request: Request) -> dict:
    problem = await _adat_echo(request.app.state).start(body.seconds)
    if problem:
        raise HTTPException(status_code=409, detail=problem)
    return {"ok": True}


@router.delete("/follower/adat")
async def follower_adat_stop(request: Request) -> dict:
    await _adat_echo(request.app.state).stop(leader_done=True)
    return {"ok": True}
