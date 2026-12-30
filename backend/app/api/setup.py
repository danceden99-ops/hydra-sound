"""`/api/v2/*`: the line input as one switch, the interface status box and the guided latency test."""

from __future__ import annotations

import asyncio
import logging
from typing import Literal

from app.api import routes as classic
from app.audio import equipment, interface_watch, interfaces
from app.audio.alsa import list_capture_devices
from app.audio.camilladsp import multichannel_config
from app.audio.multichannel import fixed_rate
from app.config import HydraConfig
from app.features import feature_available
from app.system.latency_run import LatencyTest, devices
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/v2", tags=["v2"])
logger = logging.getLogger(__name__)

RATES = (44100, 48000, 88200, 96000, 176400, 192000, 352800, 384000)
SNAPSHOT = "before-hydra-setup"


def _snapshots(request: Request):
    return request.app.state.config_store.path.parent / "focusrite_snapshots"


# --------------------------------------------------------------------------- line input


class LineInputRequest(BaseModel):
    on: bool | None = None
    device_id: str | None = None
    port: str | None = Field(default=None, max_length=24, pattern=r"^[a-z0-9_]*$")
    sample_rate: int | None = Field(default=None, ge=8000, le=384000)


def _device_view(d: dict) -> dict:
    itf = interfaces.identify(d["alsa_device"])
    rates = [r for r in RATES if r in (d.get("sample_rates") or RATES[:6])]
    return {
        "id": d["alsa_device"],
        "name": itf.name if itf else d.get("model_name") or d.get("name") or d["alsa_device"],
        "usb_serial": d.get("usb_serial") or "",
        "ports": [{"id": j.id, "label": j.label, "kind": j.kind, "hint": j.hint} for j in itf.inputs] if itf else [],
        "rates": rates,
    }


def line_input_view(state, found: list[dict]) -> dict:
    cfg: HydraConfig = state.config_store.get()
    uc = cfg.renderers.usb_input
    line = state.orchestrator.renderers.get("usb_input")
    on = bool(line is not None and getattr(line, "active_routing", False))
    devs = [_device_view(d) for d in found]
    cur = next((d for d in devs if d["id"] == uc.device_id), None) or (devs[0] if devs and not uc.device_id else None)
    port = next((p for p in (cur or {}).get("ports", []) if p["id"] == uc.input_port), None) or next(iter((cur or {}).get("ports", [])), None)
    rate, locked = int(uc.sample_rate), ""
    mc = multichannel_config()
    if cur and mc is not None and interfaces.same_card(cur["id"], mc.multichannel.device_id):
        out = fixed_rate(mc)
        if out and out != uc.sample_rate or (out and not (port and port["kind"] == "spdif" and not cfg.dba.enabled)):
            rate, locked = out, "Same as the output: one interface runs at one rate."
    if not devs:
        text = "No sound card with an input is connected."
    elif cur is None:
        text = f"{uc.device_name or uc.device_id} is not connected."
    elif on:
        text = f"Playing {port['label'] if port else cur['name']} at {rate / 1000:g} kHz. Streaming is paused."
    else:
        text = "Off. Streaming plays as usual."
    return {
        "on": on,
        "available": bool(cur),
        "text": text,
        "device_id": cur["id"] if cur else uc.device_id,
        "port": port["id"] if port else "",
        "sample_rate": rate,
        "rate_locked": locked,
        "devices": devs,
    }


@router.get("/line-input")
async def get_line_input(request: Request) -> dict:
    return line_input_view(request.app.state, await asyncio.to_thread(list_capture_devices))


@router.post("/line-input")
async def set_line_input(body: LineInputRequest, request: Request) -> dict:
    """Choose what is connected and switch it on or off. Takes effect at once."""
    state = request.app.state
    found = await asyncio.to_thread(list_capture_devices)
    cfg: HydraConfig = state.config_store.get()
    uc = cfg.renderers.usb_input
    before = line_input_view(state, found)
    want_on = before["on"] if body.on is None else body.on
    device_id = body.device_id if body.device_id is not None else before["device_id"]
    dev = next((_device_view(d) for d in found if d["alsa_device"] == device_id), None)
    if dev is None and (want_on or body.device_id):
        raise HTTPException(status_code=409, detail="That input is not connected. Plug it in and try again.")
    if before["on"]:
        await classic.toggle_usb_input_routing(classic.USBInputToggleRequest(active=False), request)
    cfg = state.config_store.get()
    uc = cfg.renderers.usb_input
    if dev is not None:
        new_device = uc.device_id != dev["id"]
        ports = {p["id"]: p for p in dev["ports"]}
        port = body.port if body.port is not None else uc.input_port
        uc.device_id, uc.device_name, uc.usb_serial = dev["id"], dev["name"], dev["usb_serial"]
        uc.input_port = port if port in ports else next(iter(ports), "")
        uc.input_type = ("spdif" if ports[uc.input_port]["kind"] == "spdif" else "analog") if uc.input_port else uc.input_type
        rate = body.sample_rate or uc.sample_rate
        uc.sample_rate = rate if rate in dev["rates"] or not dev["rates"] else (96000 if 96000 in dev["rates"] else dev["rates"][-1])
        if new_device and body.device_id:
            await asyncio.to_thread(interfaces.set_up_if_new, dev["id"], _snapshots(request))
    if want_on:
        uc.enabled = True
        if not uc.forward_aes67:
            uc.route_to_output = True
    state.config_store.save(cfg)
    if want_on and interfaces.same_card(uc.device_id, cfg.audio.device_id):
        # The output's rate can depend on the chosen input: rebuild it before the input starts.
        state.orchestrator.start_enabled_renderers(cfg, previous_renderers=cfg.renderers)
    error = ""
    if want_on:
        try:
            await classic.toggle_usb_input_routing(classic.USBInputToggleRequest(active=True), request)
        except HTTPException as exc:
            error = str(exc.detail)
            logger.warning("Line input could not be switched on: %s", error)
    return {**line_input_view(state, found), "error": error}


# --------------------------------------------------------------------------- interfaces


class InterfaceRequest(BaseModel):
    device_id: str = Field(min_length=1, max_length=80)


def _in_use(cfg: HydraConfig) -> list[tuple[str, bool, object]]:
    """(device, plays, input jack) for the devices this box uses."""
    out_dev = cfg.multichannel.device_id if cfg.multichannel.enabled else cfg.audio.device_id
    uc = cfg.renderers.usb_input
    jack = interfaces.input_jack(uc.device_id, uc.input_port) if uc.device_id and uc.input_port else None
    used = [(out_dev, True, jack if interfaces.same_card(out_dev, uc.device_id) else None)]
    if uc.enabled and uc.device_id and not interfaces.same_card(out_dev, uc.device_id):
        used.append((uc.device_id, False, jack))
    return used


def _interfaces_offered(request: Request) -> bool:
    return feature_available(request.app.state.config_store.get(), "focusrite")


@router.get("/interfaces")
async def get_interfaces(request: Request) -> dict:
    """The interfaces this box plays or records through: ready, or what is wrong."""
    cfg: HydraConfig = request.app.state.config_store.get()
    if not _interfaces_offered(request):
        return {"interfaces": []}

    def read() -> list[dict]:
        used = {b.channel_offset for b in cfg.outputs if b.transport == "local"} if cfg.multichannel.enabled else set()
        rows = [interfaces.status(dev, output=plays, jack=jack, channels=used) for dev, plays, jack in _in_use(cfg)]
        return [r for r in rows if r]

    rows = await asyncio.to_thread(read)
    if equipment.active(cfg):  # the monitored unit is wired on purpose: no "Set up for Hydra" for it
        rows = [r for r in rows if r["id"] != "16i16-4g"]
    saved = (_snapshots(request) / f"{SNAPSHOT}.json").is_file()
    watch = await asyncio.to_thread(_watch_view, cfg)
    mine = cfg.multichannel.device_id
    return {"interfaces": [{**r, "can_undo": saved and r["id"] != "solo-3g", "watch": watch if watch and interfaces.same_card(r["device_id"], mine) else None} for r in rows]}


@router.post("/interfaces/set-up")
async def set_up_interface(body: InterfaceRequest, request: Request) -> dict:
    if not _interfaces_offered(request):
        raise HTTPException(status_code=404, detail="Interface setup is not available in this install profile.")
    from app.audio.focusrite import save_focusrite_snapshot

    card = interfaces.card_number(body.device_id)
    if card is not None:
        await asyncio.to_thread(save_focusrite_snapshot, card, SNAPSHOT, _snapshots(request), why="before Hydra set it up")
    async with interface_watch.WATCH.lock:
        res = await asyncio.to_thread(interfaces.set_up, body.device_id)
    if not res.get("ok"):
        raise HTTPException(status_code=409, detail=str(res.get("error") or "The interface could not be set up."))
    return res


@router.post("/interfaces/undo")
async def undo_interface(body: InterfaceRequest, request: Request) -> dict:
    if not _interfaces_offered(request):
        raise HTTPException(status_code=404, detail="Interface setup is not available in this install profile.")
    card = interfaces.card_number(body.device_id)
    if card is None:
        raise HTTPException(status_code=409, detail="The interface is not connected.")
    cfg: HydraConfig = request.app.state.config_store.get()
    if cfg.interface_watch.auto_restore and interface_watch.watched(cfg) and interfaces.same_card(body.device_id, cfg.multichannel.device_id):
        cfg.interface_watch.auto_restore = False  # it would undo the undo
        request.app.state.config_store.save(cfg)
        logger.info("[interface] putting wrong settings back is switched off, because Hydra's setup was undone")
    res = await interface_watch.load_snapshot(request.app.state, card, SNAPSHOT, _snapshots(request))
    if not res.get("ok"):
        raise HTTPException(status_code=409, detail=str(res.get("error") or "The old settings could not be loaded."))
    return res


class WatchRequest(BaseModel):
    auto_restore: bool


class LevelsRequest(BaseModel):
    action: Literal["remember", "put_back", "forget"]


def _watch_view(cfg: HydraConfig) -> dict | None:
    return interface_watch.WATCH.view(cfg) if interface_watch.watched(cfg) else None


async def _levels(request: Request, action: str, keeper, section) -> None:
    """``keeper``: the Watch or the Monitor; ``section``: its settings."""
    cfg: HydraConfig = request.app.state.config_store.get()
    if interface_watch.borrowed(request.app.state):
        raise HTTPException(status_code=409, detail="A test or measurement is using the interface. Finish it first.")
    if action == "remember" and not await keeper.remember(cfg):
        raise HTTPException(status_code=409, detail="The levels of the interface cannot be read.")
    if action == "forget":
        section.levels = {}
        logger.info("[interface] the saved levels were deleted by the user")
    if action == "put_back" and (errors := await keeper.put_levels_back(cfg)):
        raise HTTPException(status_code=409, detail=f"Not every level could be put back: {errors[0]}")
    request.app.state.config_store.save(cfg)


@router.put("/interfaces/watch")
async def put_interface_watch(body: WatchRequest, request: Request) -> dict:
    cfg: HydraConfig = request.app.state.config_store.get()
    if not _interfaces_offered(request):
        raise HTTPException(status_code=404, detail="Interface setup is not available in this install profile.")
    cfg.interface_watch.auto_restore = body.auto_restore
    request.app.state.config_store.save(cfg)
    logger.info("[interface] putting wrong settings back: %s", "on" if body.auto_restore else "off")
    return await check_interface(request)


@router.post("/interfaces/check")
async def check_interface(request: Request) -> dict:
    interface_watch.WATCH.tries = 0
    await interface_watch.WATCH.run_once(request.app.state)
    return {"watch": _watch_view(request.app.state.config_store.get())}


@router.post("/interfaces/levels")
async def interface_levels(body: LevelsRequest, request: Request) -> dict:
    cfg: HydraConfig = request.app.state.config_store.get()
    await _levels(request, body.action, interface_watch.WATCH, cfg.interface_watch)
    return await check_interface(request)


# --------------------------------------------------------------------------- equipment-room monitor


class MonitorRequest(BaseModel):
    enabled: bool
    auto_restore: bool = True
    interval_s: int = Field(default=60, ge=10, le=3600)
    sample_rate: Literal[44100, 48000, 88200, 96000] = 96000
    copy_to_1_2: bool | None = None  # None: leave as it is


def _monitor_view(cfg: HydraConfig) -> dict:
    mon = cfg.equipment_monitor
    return {"config": mon.model_dump(), "status": {**equipment.MONITOR.view(), "levels": equipment.levels_line(mon.levels)} if mon.enabled else None}


def _monitor_cfg(request: Request) -> HydraConfig:
    if not _interfaces_offered(request):
        raise HTTPException(status_code=404, detail="The monitor is not available in this install profile.")
    return request.app.state.config_store.get()


@router.get("/equipment")
async def get_equipment(request: Request) -> dict:
    return _monitor_view(_monitor_cfg(request))


@router.put("/equipment")
async def put_equipment(body: MonitorRequest, request: Request) -> dict:
    cfg = _monitor_cfg(request)
    cfg.equipment_monitor.enabled = body.enabled
    cfg.equipment_monitor.auto_restore = body.auto_restore
    cfg.equipment_monitor.interval_s = body.interval_s
    cfg.equipment_monitor.sample_rate = body.sample_rate
    was_copying = cfg.equipment_monitor.copy_to_1_2
    if body.copy_to_1_2 is not None:
        cfg.equipment_monitor.copy_to_1_2 = body.copy_to_1_2
    request.app.state.config_store.save(cfg)
    equipment.MONITOR.result = None
    equipment.MONITOR.movie = equipment.master_in_movies(request.app.state)
    if was_copying and not cfg.equipment_monitor.copy_to_1_2 and not equipment.test_running(request.app.state):
        await equipment.MONITOR.copy_off()
    if body.enabled:
        await equipment.MONITOR.run_once(cfg, busy=equipment.test_running(request.app.state))
    return _monitor_view(cfg)


@router.post("/equipment/levels")
async def equipment_levels(body: LevelsRequest, request: Request) -> dict:
    cfg = _monitor_cfg(request)
    await _levels(request, body.action, equipment.MONITOR, cfg.equipment_monitor)
    return await check_equipment(request)


@router.post("/equipment/check")
async def check_equipment(request: Request) -> dict:
    cfg = _monitor_cfg(request)
    if cfg.equipment_monitor.enabled:
        await equipment.MONITOR.run_once(cfg, busy=equipment.test_running(request.app.state))
    return _monitor_view(cfg)


# --------------------------------------------------------------------------- latency test


class LatencyRequest(BaseModel):
    step: Literal["baseline", "hydra"]
    meter: str
    tested: str


def _test(state) -> LatencyTest:
    if getattr(state, "latency_test", None) is None:
        state.latency_test = LatencyTest(state)
    return state.latency_test


@router.get("/latency-test")
async def get_latency_test(request: Request) -> dict:
    test = _test(request.app.state)
    # Listing devices opens sound cards; leave them alone while measuring.
    return {**test.view(), "devices": [] if test.running else await asyncio.to_thread(devices)}


@router.post("/latency-test")
async def start_latency_test(body: LatencyRequest, request: Request) -> dict:
    if not feature_available(request.app.state.config_store.get(), "latency_test"):
        raise HTTPException(status_code=404, detail="The Latency Test is not available in this install profile.")
    test = _test(request.app.state)
    found = {d["device_id"]: d for d in await asyncio.to_thread(devices)} if not test.running else {}
    problem = "" if test.running else test.problem(found.get(body.meter), found.get(body.tested))
    if problem:
        raise HTTPException(status_code=409, detail=problem)
    if body.step == "hydra" and not test.status["baseline"]:
        raise HTTPException(status_code=409, detail="Measure the cable first.")
    try:
        test.start(body.step, found.get(body.meter), found.get(body.tested))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return test.view()


@router.post("/latency-test/stop")
async def stop_latency_test(request: Request) -> dict:
    test = _test(request.app.state)
    await test.stop()
    return test.view()
