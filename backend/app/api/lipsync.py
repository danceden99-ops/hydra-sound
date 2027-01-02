"""`/api/lipsync`: lip sync measured with a phone. Nothing here changes the AV receiver, a player or the sound."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Literal

from app.features import feature_available
from app.lipsync import analyze, clips, hdfury, jellyfin, mpv, store
from app.lipsync.runner import Refused, Runner, movie_latency, runner_for, setup_name
from app.system.secrets import get_secret, set_secret
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field, ValidationError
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
        **_live(run),
        "jellyfin": {"url": cfg.lipsync.jellyfin_url, "key_set": bool(get_secret(run.results_folder, jellyfin.KEY))},
        "hdfury_ip": cfg.lipsync.hdfury_ip,
        "mpv_check": cfg.lipsync.mpv_check,
        **store.view(run.results_folder, avr_ms),
    }


def _live(run: Runner) -> dict:
    return {"cast": run.cast.view(), "watch": run.watch.view(), "asked": run.mpv.asked}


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


# ------------------------------------------------------------------------------ devices that Hydra may ask


class Devices(BaseModel):
    jellyfin_url: str | None = Field(default=None, max_length=200)
    hdfury_ip: str | None = Field(default=None, max_length=80)
    mpv_check: bool | None = None


@router.put("/devices")
def put_devices(body: Devices, request: Request) -> dict:
    from app.config import LipSyncConfig

    config = request.app.state.config_store
    cfg = config.get()
    try:
        cfg.lipsync = LipSyncConfig(**{**cfg.lipsync.model_dump(), **body.model_dump(exclude_none=True)})
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc.errors()[0]["msg"]).removeprefix("Value error, ")) from exc
    config.save(cfg)
    return _view(request)


class ApiKey(BaseModel):
    key: str = Field(max_length=200)


@router.put("/jellyfin-key")
def put_jellyfin_key(body: ApiKey, request: Request) -> dict:
    """Kept in secrets.json, never sent back and never in a backup. Empty: forget it."""
    key = body.key.strip()
    if key and not key.isalnum():
        raise HTTPException(status_code=422, detail="This does not look like an API key from Jellyfin (letters and digits only).")
    set_secret(_runner(request).results_folder, jellyfin.KEY, key)
    return _view(request)


class JellyfinAsk(BaseModel):
    url: str = Field(max_length=200)
    key: str = Field(default="", max_length=200)  # empty: the saved one


@router.post("/jellyfin-test")
async def test_jellyfin(body: JellyfinAsk, request: Request) -> dict:
    """Try an address and a key before or after they are saved. Changes nothing."""
    from app.config import LipSyncConfig

    try:
        url = LipSyncConfig(jellyfin_url=body.url).jellyfin_url
    except ValidationError as exc:
        return {"ok": False, "what": "address", "text": str(exc.errors()[0]["msg"]).removeprefix("Value error, ")}
    if not url:
        return {"ok": False, "what": "address", "text": "Enter the address of the server first, such as http://192.168.1.10:8096"}
    key = body.key.strip()
    if key and not key.isalnum():
        return {"ok": False, "what": "key", "text": "This does not look like an API key from Jellyfin (letters and digits only)."}
    got = await jellyfin.check(url, key or get_secret(_runner(request).results_folder, jellyfin.KEY) or "")
    logger.log(logging.INFO if got["ok"] else logging.WARNING, "[lipsync] Jellyfin test: %s", got["text"])
    return got


@router.get("/live")
async def get_live(request: Request) -> dict:
    return _live(_runner(request))


@router.post("/players")
async def find_players(request: Request) -> dict:
    """The Jellyfin players that can be controlled now, and which clips are in a library."""
    run = _runner(request)
    try:
        url, key = run.jellyfin_access()
        async with jellyfin.new_client(url, key) as client:
            return {"players": await jellyfin.players(client), "clips": sorted(await jellyfin.find_clips(client, clips.listed(run.folder)))}
    except Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except jellyfin.JellyfinError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


class CastAsk(BaseModel):
    session: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9-]+$")
    clip: str = Field(max_length=60)
    starts: int = Field(default=3, ge=1, le=10)


@router.post("/cast")
async def start_cast(body: CastAsk, request: Request) -> dict:
    return _call(request, _runner(request).start_cast, body.session, body.clip, body.starts)


@router.post("/cast/stop")
async def stop_cast(request: Request) -> dict:
    await _runner(request).cast.cancel()
    return _view(request)


class HdfuryAsk(BaseModel):
    ip: str = Field(max_length=80)


@router.post("/hdfury-test")
async def test_hdfury(body: HdfuryAsk, request: Request) -> dict:
    """Try an address before or after it is saved. Read only."""
    from app.config import LipSyncConfig

    try:
        host = LipSyncConfig(hdfury_ip=body.ip).hdfury_ip
    except ValidationError as exc:
        return {"ok": False, "text": str(exc.errors()[0]["msg"]).removeprefix("Value error, ")}
    if not host:
        return {"ok": False, "text": "Enter the HDFury's IP address first."}
    got = await hdfury.check(host)
    logger.log(logging.INFO if got["ok"] else logging.WARNING, "[lipsync] HDFury test: %s", got["text"])
    return got


@router.post("/watch")
async def start_watch(request: Request) -> dict:
    return _call(request, _runner(request).start_watch)


@router.post("/watch/stop")
async def stop_watch(request: Request) -> dict:
    _runner(request).watch.stop()
    return _view(request)


# ------------------------------------------------------------------------------------------- asked by mpv


@router.get("/mpv")
def ask_for_mpv(
    request: Request, fps: float | None = Query(default=None, ge=0, le=1000, allow_inf_nan=False), codec: str = Query(default="", max_length=60), profile: str = Query(default="", max_length=120),
    title: str = Query(default="", max_length=300), bitstream: str = Query(default="yes", max_length=5), name: str = Query(default="", max_length=400), media: str = Query(default="", max_length=400),
) -> dict:  # fmt: skip
    """The delay for what mpv is about to play. 0 for everything that was not measured."""
    cfg = request.app.state.config_store.get()
    run = _runner(request)
    return run.mpv.answer(
        run.results_folder, ip=cfg.avr.ip if cfg.avr.brand == "yamaha" else "", check=cfg.lipsync.mpv_check, fps=fps, codec=codec, profile=profile, title=title,
        bitstream=bitstream.lower() not in ("no", "0", "false"), name=f"{name} {media}",
    )  # fmt: skip


@router.get("/mpv/table")
def mpv_table(request: Request, avr_ms: float = Query(default=0, ge=0, le=500)) -> dict:
    """Every measured delay at once, for other programs."""
    return {"ok": True, "avr_ms": avr_ms, "delays": mpv.table(_runner(request).results_folder, avr_ms)}


@router.get("/mpv/hydra_lipsync.lua")
def mpv_script(request: Request) -> PlainTextResponse:
    """The script with this box's address in it, as the browser reached it."""
    host = re.sub(r"[^A-Za-z0-9.:\[\]-]", "", request.headers.get("host") or "hydrasound.local")
    return PlainTextResponse(mpv.script(f"http://{host}"), headers={"Content-Disposition": 'attachment; filename="hydra_lipsync.lua"'})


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
