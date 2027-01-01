"""`/api/lipsync`: lip sync measured with a phone. Nothing here changes the AV receiver, a player or the sound."""

from __future__ import annotations

import asyncio
import logging
from typing import Literal

from app.features import feature_available
from app.lipsync import analyze, clips, store
from app.lipsync.runner import Refused, Runner, movie_latency, runner_for, setup_name
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.requests import ClientDisconnect

logger = logging.getLogger(__name__)


def _offered(request: Request) -> None:
    if not feature_available(request.app.state.config_store.get(), "lip_sync"):
        raise HTTPException(status_code=404, detail="Lip Sync is not available in this install profile.")


router = APIRouter(prefix="/api/lipsync", tags=["lipsync"], dependencies=[Depends(_offered)])


def _runner(request: Request) -> Runner:
    return runner_for(request.app.state)


def _view(request: Request, avr_ms: float | None = None) -> dict:
    cfg = request.app.state.config_store.get()
    run = _runner(request)
    return {
        **run.view(),
        "tools": not clips.missing_tools(),
        "rates": [{"id": r.id, "label": r.label} for r in clips.RATES.values()],
        "sounds": [{"id": k, "label": v[0]} for k, v in clips.SOUNDS.items()],
        "length_s": round(clips.RATES["24"].length_s),
        "avr": {"brand": cfg.avr.brand, "ip": cfg.avr.ip},
        "phone_ms": store.PHONE_MS,
        "movie_latency": movie_latency(cfg),
        "setups": {"through": setup_name(cfg, True), "past": setup_name(cfg, False)},
        **store.view(run.results_folder, avr_ms),
    }


@router.get("")
def get_view(request: Request, avr_ms: float | None = None) -> dict:
    return _view(request, avr_ms if avr_ms is not None and 0 <= avr_ms <= 500 else None)


@router.get("/job")
async def get_job(request: Request) -> dict:
    run = _runner(request)
    return {**run.job, "running": run.running}


@router.post("/cancel")
async def cancel(request: Request) -> dict:
    await _runner(request).cancel()
    return _view(request)


@router.put("/upload/{kind}")
async def upload(kind: Literal["recording", "sound"], request: Request) -> dict:
    """The file itself is the request's body."""
    run = _runner(request)
    try:
        size = int(request.headers.get("content-length") or 0)
        got = await run.receive(kind, request.stream(), size)
        if kind == "sound":
            if clips.missing_tools():
                raise Refused("The program ffmpeg is not installed on this box. Install it on this page first.")
            source = run.waiting(got["token"], kind)
            finished = await asyncio.to_thread(clips.take_finished, run.folder, source)
            if finished is not None:
                run.forget_upload()
                logger.info("[lipsync] finished clip added: %s, %s", finished["sound"], clips.RATES[finished["rate"]].label)
                return {"clip": finished}
            tracks = await asyncio.to_thread(clips.sound_tracks, source)
            if not tracks:
                raise Refused("There is no sound track in this file that Hydra can read.")
            run.upload["tracks"] = got["tracks"] = tracks
        return got
    except ClientDisconnect as exc:
        raise HTTPException(status_code=400, detail="The file did not arrive completely.") from exc
    except OSError as exc:
        raise HTTPException(status_code=507, detail=f"The file could not be saved: {exc}") from exc
    except (Refused, clips.ClipError, analyze.AnalysisError) as exc:
        if kind == "sound" and run.upload is not None:
            run.forget_upload()
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class ClipAsk(BaseModel):
    rate: Literal["24", "30", "60"]
    sound: Literal["dd", "ddp", "pcm"]


class ClipFromAsk(BaseModel):
    rate: Literal["24", "30", "60"]
    upload: str = Field(max_length=40)
    track: int | None = None
    begin_s: float = Field(default=0.0, ge=0, le=20_000, allow_inf_nan=False)


def _call(request: Request, fn, *args) -> dict:
    try:
        fn(*args)
    except (Refused, clips.ClipError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _view(request)


@router.post("/clips")
async def make_clip(body: ClipAsk, request: Request) -> dict:
    return _call(request, _runner(request).make_clip, body.rate, body.sound)


@router.post("/clips/from")
async def make_clip_from(body: ClipFromAsk, request: Request) -> dict:
    return _call(request, _runner(request).make_clip_from, body.upload, body.rate, body.track, body.begin_s)


@router.get("/clips/{clip_id}/file")
def clip_file(clip_id: str, request: Request) -> FileResponse:
    try:
        about, path = clips.get(_runner(request).folder, clip_id)
    except clips.ClipError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(path, media_type="video/x-matroska", filename=about["file"])


@router.delete("/clips/{clip_id}")
async def delete_clip(clip_id: str, request: Request) -> dict:
    run = _runner(request)
    if run.running:
        raise HTTPException(status_code=409, detail="Wait until the present work is done, or cancel it.")
    return _call(request, clips.delete, run.folder, clip_id)


class AnalyzeAsk(BaseModel):
    upload: str = Field(max_length=40)
    taken: store.Taken


@router.post("/analyze")
async def analyze_recording(body: AnalyzeAsk, request: Request) -> dict:
    return _call(request, _runner(request).analyze, body.upload, body.taken)


@router.delete("/results/{record_id}")
def delete_result(record_id: str, request: Request) -> dict:
    if not store.remove(_runner(request).results_folder, record_id):
        raise HTTPException(status_code=404, detail="This result is not there any more.")
    return _view(request)


class AvrAsk(BaseModel):
    ip: str = Field(min_length=1, max_length=80)


@router.post("/avr")
async def read_avr(body: AvrAsk, request: Request) -> dict:
    """The Lip Sync value of a Yamaha now. Read only."""
    from app.audio.avr_reader import read_yamaha_lipsync

    try:
        found = await asyncio.to_thread(read_yamaha_lipsync, body.ip)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    store_ = request.app.state.config_store
    cfg = store_.get()
    if cfg.avr.ip != body.ip.strip():
        cfg.avr.brand, cfg.avr.ip = "yamaha", body.ip.strip()
        store_.save(cfg)
    logger.info("[lipsync] read-only Yamaha %s: lipsync=%s ms (%s)", body.ip.strip(), found["lipsync_ms"], found["lipsync_mode"] or "?")
    return found
