"""`/api/confidence/*`: Leader -> Follower confidence tests (see app/system/confidence.py)."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Literal

from app.audio import equipment
from app.features import feature_available
from app.lipsync.clips import ClipError
from app.output import watch
from app.system import fir_stress, latency_steps, loop_tests, ptp_test
from app.system.confidence import (
    DURATIONS,
    USB_DURATIONS,
    AdatEcho,
    ConfidenceRunner,
    Echo,
    adat_ready,
)
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


def _offered(request: Request) -> None:
    if not feature_available(request.app.state.config_store.get(), "confidence"):
        raise HTTPException(status_code=404, detail="Confidence Tests are not available in this install profile.")


router = APIRouter(prefix="/api/confidence", tags=["confidence"], dependencies=[Depends(_offered)])
# What another box asks of this one. Every install profile answers (a DBA slave has no test page).
peer_router = APIRouter(prefix="/api/confidence/peer", tags=["confidence"])


class StartRequest(BaseModel):
    test: Literal["aes67", "adat", "usb", "ptp", "dsp", "loop", "latency", "fir", "stress"]
    follower_uuid: str = ""
    address: str = ""  # ptp: the address of a unit found by the scan. dsp: another unit, "" is this one
    seconds: int = 30
    tests: list[str] = Field(default_factory=list, max_length=10)  # loop and latency: the ones the user picked


class AnswerRequest(BaseModel):
    answer: Literal["go", "skip"]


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
        "output_check": watch.view(),
        "output_stop": cfg.output_check.stop_unsafe,
        "output_problem": watch.problem(cfg, state.pipeline.camilla.template_path),
        "followers": [
            {"uuid": f.uuid, "name": f.name or f.ip, "online": f.status == "online"}
            for f in (cfg.cluster.known_followers if leader else [])
        ],
        "durations": list(DURATIONS),
        "fir_durations": list(fir_stress.FIR_DURATIONS),
        "stress_durations": list(fir_stress.STRESS_DURATIONS),
        "usb_durations": list(USB_DURATIONS),
        "units": [{"name": u["name"], "ip": u["ip"]} for u in await _other_units(state, search=False)],
        # Reading the mixer while a test runs would get in its way.
        "adat": None if runner.running else await asyncio.to_thread(adat_ready),
    }


async def _other_units(state, search: bool) -> list[dict]:
    """The other boxes this one works with: cluster followers, the paired DBA slave and DBA slaves heard on the network."""
    cfg = state.config_store.get()
    found: dict[str, dict] = {}
    discovery = getattr(state, "dba_discovery", None)
    if discovery is not None:
        if search:
            await asyncio.to_thread(discovery.scan_once)
        for node in discovery.get_discovered_nodes():
            if node.get("role") == "slave_dba":
                found[node["ip"]] = {"name": node.get("hostname") or node["ip"], "ip": node["ip"], "port": node.get("port") or 8000}
    if ip := cfg.dba.paired_slave_ip:
        found.setdefault(ip, {"name": cfg.dba.paired_slave_hostname or ip, "ip": ip, "port": 8000})
    if cfg.cluster.role == "leader":
        for f in cfg.cluster.known_followers:
            found[f.ip] = {"name": f.name or f.ip, "ip": f.ip, "port": f.port}
    return sorted(found.values(), key=lambda u: u["name"].lower())


@router.get("/ptp/scan")
async def scan_ptp(request: Request) -> dict:
    state = request.app.state
    here = await asyncio.to_thread(ptp_test.reading, state)
    units = await ptp_test.scan(await _other_units(state, search=True))
    state.ptp_scan = units
    return {"this_unit": {"running": here["running"], "state": here.get("port_state", "")}, "units": units}


class OutputCheckRequest(BaseModel):
    stop: bool


@router.put("/output-check")
async def set_output_check(body: OutputCheckRequest, request: Request) -> dict:
    """Turn "stop unsafe setups" on or off."""
    state = request.app.state
    camilla = state.pipeline.camilla
    refused = ""
    async with state.volume_controller._lock:
        cfg = state.config_store.get()
        if body.stop and not cfg.output_check.stop_unsafe:
            new = cfg.model_copy(deep=True)
            new.output_check.stop_unsafe = True
            refused = await asyncio.to_thread(camilla.look_again, new)  # the stamp first, then the switch
        cfg.output_check.stop_unsafe = body.stop
        state.config_store.save(cfg)
        if not body.stop:
            await camilla.release_main()
            if cfg.volume.mode != "hardware":
                await state.volume_controller._apply_locked(cfg.audio, cfg.volume)  # the refused stream began muted
    logger.info("[output check] stop unsafe setups: %s", "on" if body.stop else "off, report only")
    return {"ok": True, "stop": body.stop, "refused": refused}


@peer_router.get("/ptp")
async def peer_ptp(request: Request) -> dict:
    state = request.app.state
    cfg = state.config_store.get()
    return {**await asyncio.to_thread(ptp_test.reading, state), "name": cfg.network.hostname}


@router.post("/start")
async def start_confidence(body: StartRequest, request: Request) -> dict:
    state = request.app.state
    cfg = state.config_store.get()
    if body.test == "fir":
        if body.seconds not in fir_stress.FIR_DURATIONS:
            raise HTTPException(status_code=422, detail=f"seconds must be one of {fir_stress.FIR_DURATIONS}")
        return _start(state, "fir", _this_unit(cfg), body.seconds)
    if body.test in ("stress", "usb"):
        _not_busy(state)
    if body.test == "usb":
        if body.seconds not in USB_DURATIONS:
            raise HTTPException(status_code=422, detail=f"seconds must be one of {USB_DURATIONS}")
        ready = await asyncio.to_thread(adat_ready)
        if ready["card"] is None:
            raise HTTPException(status_code=409, detail=ready["reason"])
        return _start(state, "usb", _this_unit(cfg), body.seconds)
    if body.test == "stress":
        if body.seconds not in fir_stress.STRESS_DURATIONS:
            raise HTTPException(status_code=422, detail=f"seconds must be one of {fir_stress.STRESS_DURATIONS}")
        follower = None
        if cfg.cluster.role == "leader":
            online = [f for f in cfg.cluster.known_followers if f.status == "online"]
            if body.follower_uuid:
                follower = next((f for f in online if f.uuid == body.follower_uuid), None)
            elif online:
                follower = online[0]
        return _start(state, "stress", follower or _this_unit(cfg), body.seconds)
    if body.seconds not in DURATIONS:
        raise HTTPException(status_code=422, detail=f"seconds must be one of {DURATIONS}")
    if body.test == "ptp":
        # Only a unit the scan found: this box does not call whatever address it is given.
        unit = next((u for u in getattr(state, "ptp_scan", []) if u["ip"] == body.address and u["running"]), None)
        if unit is None:
            raise HTTPException(status_code=409, detail="Scan first, then choose a unit that runs PTP.")
        return _start(state, "ptp", SimpleNamespace(**unit), body.seconds)
    if body.test == "dsp":
        if not body.address:
            return _start(state, "dsp", _this_unit(cfg), 0)
        unit = next((u for u in await _other_units(state, search=False) if u["ip"] == body.address), None)
        if unit is None:
            raise HTTPException(status_code=409, detail="This unit does not know that box.")
        return _start(state, "dsp", SimpleNamespace(**unit), 0)
    if body.test == "loop":
        return await _start_loop(state, cfg, "loop", loop_tests.offer, list(dict.fromkeys(body.tests)))
    if body.test == "latency":
        return await _start_loop(state, cfg, "latency", latency_steps.offer, list(dict.fromkeys(body.tests)))
    if cfg.cluster.role != "leader":
        raise HTTPException(status_code=409, detail="Run confidence tests from the cluster Leader.")
    follower = next((f for f in cfg.cluster.known_followers if f.uuid == body.follower_uuid), None)
    if follower is None or follower.status != "online":
        raise HTTPException(status_code=409, detail="Choose a follower that is online.")
    latency = getattr(state, "latency_test", None)
    if body.test == "adat" and latency is not None and latency.running:
        raise HTTPException(status_code=409, detail="The Latency Test is running. Wait for it to finish.")
    return _start(state, body.test, follower, body.seconds)


def _not_busy(state) -> None:
    if _runner(state).running:
        raise HTTPException(status_code=409, detail="A confidence test is already running.")
    latency, echo = getattr(state, "latency_test", None), getattr(state, "confidence_adat_echo", None)
    if (latency is not None and latency.running) or (echo is not None and echo.hold.held):
        raise HTTPException(status_code=409, detail="Another test is using this unit. Wait for it to finish.")


async def _start_loop(state, cfg, kind: str, offer, tests: list[str]) -> dict:
    _not_busy(state)
    offered = {t["id"]: t for t in (await asyncio.to_thread(offer, state))["tests"]}
    if not tests or any(t not in offered for t in tests):
        raise HTTPException(status_code=422, detail="Choose at least one test.")
    if why := next((f"{offered[t]['name']}: {offered[t]['why']}" for t in tests if offered[t]["why"]), ""):
        raise HTTPException(status_code=409, detail=why)
    return _start(state, kind, _this_unit(cfg), 0, tests)


@router.get("/loop")
async def get_loop_tests(request: Request) -> dict:
    """The loop tests of this unit: possible or not, the cables they need, and what they mute."""
    if _runner(request.app.state).running:
        raise HTTPException(status_code=409, detail="A test is running.")
    return await asyncio.to_thread(loop_tests.offer, request.app.state)


@router.get("/latency")
async def get_latency_steps(request: Request) -> dict:
    """The Latency Test with a 16i16: what can be measured now, the cables, and the last results."""
    if _runner(request.app.state).running:
        raise HTTPException(status_code=409, detail="A test is running.")
    return await asyncio.to_thread(latency_steps.offer, request.app.state)


@router.get("/latency/clip/{sound}")
async def get_center_clip(sound: Literal["dd", "ddp", "pcm"], request: Request) -> FileResponse:
    """The clip that the AV receiver plays for "Center against front"."""
    try:
        path = await latency_steps.clip(request.app.state.config_store.path.parent, sound)
    except (ClipError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return FileResponse(path, media_type="video/x-matroska", filename=path.name)


@router.post("/answer")
async def answer_step(body: AnswerRequest, request: Request) -> dict:
    """The user did what the step says ("go"), or leaves it out ("skip")."""
    try:
        _runner(request.app.state).answer(body.answer)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True}


def _this_unit(cfg) -> SimpleNamespace:
    return SimpleNamespace(name=cfg.network.hostname or "this unit", ip="", port=0)


@peer_router.post("/dsp")
async def peer_dsp_start(request: Request) -> dict:
    """The Audio Path Check of this box, asked for by another one."""
    state = request.app.state
    return _start(state, "dsp", _this_unit(state.config_store.get()), 0)


@peer_router.get("/dsp")
async def peer_dsp(request: Request) -> dict:
    view = _runner(request.app.state).view()
    return {k: view.get(k) for k in ("running", "progress", "message")} | {"result": view["result"] if (view["result"] or {}).get("test") == "dsp" else None}


@peer_router.delete("/dsp")
async def peer_dsp_stop(request: Request) -> dict:
    runner = _runner(request.app.state)
    if runner.info["test"] == "dsp":
        await runner.stop()
    return {"ok": True}


def _start(state, test: str, unit, seconds: int, tests: list[str] | None = None) -> dict:
    runner = _runner(state)
    try:
        runner.start(test, unit, seconds, tests)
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
    if _runner(request.app.state).running:
        raise HTTPException(status_code=409, detail="A confidence test is running on that unit.")
    problem = await _adat_echo(request.app.state).start(body.seconds)
    if problem:
        raise HTTPException(status_code=409, detail=problem)
    return {"ok": True}


@router.delete("/follower/adat")
async def follower_adat_stop(request: Request) -> dict:
    await _adat_echo(request.app.state).stop(leader_done=True)
    return {"ok": True}
