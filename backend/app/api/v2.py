"""`/api/v2/*`: new shapes for the v2 UI. Additive only; classic `/api/*` is unchanged.

Phase 2 added the read-only views. Phase 3c adds `POST /api/v2/apply`, which applies several
settings sections in one request by calling the classic handlers, so classic behaviour (device
change volume reset, USB safety mute, EQ live swap, renderer restarts...) is shared, not copied.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC
from typing import Any, Literal

from app.api import routes as classic
from app.api.layouts import hidden_features
from app.audio import multichannel as mc_audio
from app.audio import profiles as dsp_profiles
from app.audio.alsa import probe_playback_device
from app.audio.bus import bus_mode, bus_view, get_bus, render_bus_camilladsp_yaml
from app.audio.camilladsp import enforce_software_volume
from app.audio.hotplug import describe_output, remember_identity
from app.audio.interfaces import set_up_if_new
from app.config import (
    CrossoverFilter,
    CrossoverRole,
    HydraConfig,
    MultichannelConfig,
    OutputBusConfig,
    SpeakerEQ,
)
from app.features import feature_available, multichannel_conflict
from app.settings_index import settings_index
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, ValidationError


def _focusrite_offered(request: Request) -> None:
    if request.url.path.startswith("/api/v2/focusrite/") and not feature_available(
        request.app.state.config_store.get(), "focusrite"
    ):
        raise HTTPException(status_code=404, detail="Focusrite setup is not available in this install profile.")


router = APIRouter(prefix="/api/v2", tags=["v2"], dependencies=[Depends(_focusrite_offered)])
logger = logging.getLogger(__name__)

_MASK = "********"
# Rear DBA configs are rendered at 96 kHz by the DBA endpoints; keep the view consistent.
_REAR_DBA_DEFAULT_RATE = 96000


def _masked(data: dict) -> dict:
    renderers = data.get("renderers", {})
    for rid in ("spotify", "qobuz"):
        section = renderers.get(rid) or {}
        if section.get("password"):
            section["password"] = _MASK
    network = data.get("network", {})
    if network.get("wifi_password"):
        network["wifi_password"] = _MASK
    ha = data.get("home_assistant", {})
    if ha.get("token"):
        ha["token"] = _MASK
    return data


def _default_rate(request: Request, cfg: HydraConfig, bus_id: str) -> int:
    bus = get_bus(cfg, bus_id)
    if bus is not None and bus_mode(cfg, bus) == "rear_dba":
        return _REAR_DBA_DEFAULT_RATE
    stream = getattr(getattr(request.app.state, "orchestrator", None), "stream", None)
    return int(getattr(stream, "incoming_rate", None) or 44100)


def _bus_or_404(cfg: HydraConfig, bus_id: str):
    bus = get_bus(cfg, bus_id)
    if bus is None:
        raise HTTPException(status_code=404, detail=f"No output bus '{bus_id}'.")
    return bus


@router.get("/config")
async def get_config_v2(request: Request) -> dict:
    """The config in its v2 shape, with each bus's derived DBA role and DSP chain."""
    cfg: HydraConfig = request.app.state.config_store.get()
    data = _masked(cfg.model_dump())
    data["outputs"] = [bus_view(cfg, b, capture_rate=_default_rate(request, cfg, b.id)) for b in cfg.outputs]
    return data


@router.get("/settings")
async def get_settings_index(request: Request) -> dict:
    """Every simple setting with its page and edit kind (settings search, generated forms)."""
    return settings_index(request.app.state.config_store.get(), hidden_features(request))


@router.get("/outputs")
async def list_outputs(request: Request) -> dict:
    cfg: HydraConfig = request.app.state.config_store.get()
    return {"outputs": [bus_view(cfg, b, capture_rate=_default_rate(request, cfg, b.id)) for b in cfg.outputs]}


@router.get("/outputs/{bus_id}")
async def get_output(bus_id: str, request: Request) -> dict:
    cfg: HydraConfig = request.app.state.config_store.get()
    bus = _bus_or_404(cfg, bus_id)
    return bus_view(cfg, bus, capture_rate=_default_rate(request, cfg, bus_id))


@router.get("/outputs/{bus_id}/camilladsp.yml", response_class=PlainTextResponse)
async def get_output_yaml(
    bus_id: str,
    request: Request,
    rate: int | None = Query(default=None, ge=8000, le=768000, description="Capture sample rate"),
) -> PlainTextResponse:
    """Read-only "View generated CamillaDSP YAML" for one bus, from the current settings.

    This is what the settings generate; while CamillaDSP is bypassed (bit-perfect) it is
    not running. The live config is at GET /api/audio/camilladsp/inspect.
    """
    cfg: HydraConfig = request.app.state.config_store.get()
    bus = _bus_or_404(cfg, bus_id)
    capture_rate = rate or _default_rate(request, cfg, bus_id)
    text = render_bus_camilladsp_yaml(cfg, bus, capture_rate=capture_rate)
    header = f"# Hydra Sound — {bus.name} ({bus.id}), {bus_mode(cfg, bus)} mode, capture {capture_rate} Hz\n"
    return PlainTextResponse(header + text, media_type="text/yaml")


# --------------------------------------------------------------------------- focusrite scarlett


class FocusriteControlRequest(BaseModel):
    card: int
    control: str
    value: str
    confirmed: bool = False  # the user has seen the warning


class FocusritePassthroughRequest(BaseModel):
    card: int


class FocusriteSnapshotRequest(BaseModel):
    card: int
    name: str


def _focusrite_snapshots_dir(request: Request):
    return request.app.state.config_store.path.parent / "focusrite_snapshots"


@router.get("/focusrite/snapshots")
async def get_focusrite_snapshots(request: Request) -> dict:
    from app.audio.focusrite import list_focusrite_snapshots

    return {"snapshots": list_focusrite_snapshots(_focusrite_snapshots_dir(request))}


@router.post("/focusrite/snapshots/save")
async def save_focusrite_snapshot_endpoint(
    payload: FocusriteSnapshotRequest, request: Request
) -> dict:
    import asyncio

    from app.audio.focusrite import detect_focusrite_devices, save_focusrite_snapshot

    devs = await asyncio.to_thread(detect_focusrite_devices)
    hit = next((d for d in devs if d.get("card") == payload.card), {})
    res = await asyncio.to_thread(
        save_focusrite_snapshot,
        payload.card,
        payload.name,
        _focusrite_snapshots_dir(request),
        str(hit.get("model") or ""),
        str(hit.get("generation") or ""),
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=str(res.get("error") or "Snapshot save failed"))
    return res


@router.post("/focusrite/snapshots/load")
async def load_focusrite_snapshot_endpoint(
    payload: FocusriteSnapshotRequest, request: Request
) -> dict:
    from app.audio.interface_watch import load_snapshot

    res = await load_snapshot(request.app.state, payload.card, payload.name, _focusrite_snapshots_dir(request))
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=str(res.get("error") or "Snapshot load failed"))
    return res


@router.delete("/focusrite/snapshots/{name}")
async def delete_focusrite_snapshot_endpoint(name: str, request: Request) -> dict:
    from app.audio.focusrite import delete_focusrite_snapshot

    res = delete_focusrite_snapshot(name, _focusrite_snapshots_dir(request))
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=str(res.get("error") or "Snapshot not found"))
    return res


@router.get("/focusrite/snapshots/{name}/download")
async def download_focusrite_snapshot_endpoint(name: str, request: Request):
    from app.audio.focusrite import _safe_snapshot_name
    from fastapi.responses import FileResponse

    safe = _safe_snapshot_name(name)
    target = _focusrite_snapshots_dir(request) / f"{safe}.json"
    if not safe or not target.is_file():
        raise HTTPException(status_code=404, detail=f"Snapshot '{name}' not found.")
    logger.info("[interface] snapshot '%s' downloaded by the user", safe)
    return FileResponse(
        path=str(target),
        media_type="application/json",
        filename=f"{safe}.json",
    )


@router.post("/focusrite/snapshots/upload")
async def upload_focusrite_snapshot_endpoint(payload: dict, request: Request) -> dict:
    import json
    from datetime import datetime

    from app.audio.focusrite import _safe_snapshot_name

    controls = payload.get("controls")
    if not isinstance(controls, list) or not controls:
        raise HTTPException(status_code=400, detail="Snapshot JSON must include a non-empty 'controls' list.")
    safe = _safe_snapshot_name(str(payload.get("name") or "imported"))
    if not safe:
        raise HTTPException(status_code=400, detail="Invalid snapshot name.")
    snaps_dir = _focusrite_snapshots_dir(request)
    snaps_dir.mkdir(parents=True, exist_ok=True)
    snap = {
        "name": safe,
        "model": str(payload.get("model") or ""),
        "generation": str(payload.get("generation") or ""),
        "saved_at": str(payload.get("saved_at") or datetime.now(UTC).isoformat(timespec="seconds")),
        "controls": controls,
    }
    (snaps_dir / f"{safe}.json").write_text(json.dumps(snap, indent=2), encoding="utf-8")
    logger.info("[interface] snapshot '%s' uploaded by the user (%d settings)", safe, len(controls))
    return {"ok": True, "name": safe, "control_count": len(controls)}


@router.get("/focusrite/status")
async def get_focusrite_status() -> dict:
    """Detect attached Focusrite Scarlett interfaces and expose clock/routing/input controls."""
    import asyncio

    from app.audio.focusrite import (
        detect_focusrite_devices,
        get_fcp_version,
        get_scarlett2_version,
    )

    devices = await asyncio.to_thread(detect_focusrite_devices)
    return {
        "devices": devices,
        "scarlett2_cli": get_scarlett2_version(),
        "fcp_server": get_fcp_version(),
    }


@router.post("/focusrite/control")
async def update_focusrite_control(payload: FocusriteControlRequest) -> dict:
    """Set a single Focusrite Scarlett ALSA control (clock source, phantom, Air, Pad, etc.)."""
    import asyncio

    from app.output import scarlett

    try:
        res = await asyncio.to_thread(scarlett.by_hand, payload.card, payload.control, payload.value, payload.confirmed)
    except scarlett.Doubt as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=str(res.get("error") or "Control update failed"))
    return res


@router.post("/focusrite/apply-passthrough")
async def apply_focusrite_passthrough(payload: FocusritePassthroughRequest) -> dict:
    """Apply transparent Hydra pass-through routing on a Focusrite Scarlett interface."""
    import asyncio

    from app.audio.focusrite import apply_transparent_passthrough

    res = await asyncio.to_thread(apply_transparent_passthrough, payload.card)
    if not res.get("ok"):
        raise HTTPException(status_code=500, detail=str(res.get("error") or "Passthrough failed"))
    return res


@router.get("/focusrite/routing")
async def get_focusrite_routing_endpoint(card: int = Query(..., ge=0)) -> dict:
    """Return live source->sink routing graph for a Focusrite Scarlett interface."""
    import asyncio

    from app.audio.focusrite import get_focusrite_routing

    res = await asyncio.to_thread(get_focusrite_routing, card)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=str(res.get("error") or "Could not read routing"))
    return res


class FocusritePresetRequest(BaseModel):
    card: int
    preset: str


@router.get("/focusrite/mixer")
async def get_focusrite_mixer_endpoint(card: int = Query(..., ge=0)) -> dict:
    """Return full Focusrite Scarlett mixer, routing, I/O strips, and preset state."""
    import asyncio

    from app.audio.focusrite import get_focusrite_mixer

    res = await asyncio.to_thread(get_focusrite_mixer, card)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=str(res.get("error") or "Could not read mixer state"))
    return res


@router.get("/focusrite/levels")
async def get_focusrite_levels_endpoint(card: int = Query(..., ge=0)) -> dict:
    """Return live Focusrite Scarlett ALSA peak level meters when supported."""
    import asyncio

    from app.audio.focusrite import get_focusrite_levels

    res = await asyncio.to_thread(get_focusrite_levels, card)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=str(res.get("error") or "Could not read level meters"))
    return res


@router.post("/focusrite/preset")
async def apply_focusrite_preset_endpoint(payload: FocusritePresetRequest) -> dict:
    """Apply a named one-click hardware preset on a Focusrite Scarlett interface."""
    import asyncio

    from app.audio.focusrite import apply_focusrite_preset

    res = await asyncio.to_thread(apply_focusrite_preset, payload.card, payload.preset)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=str(res.get("error") or "Preset failed"))
    return res


# --------------------------------------------------------------------------- multichannel

# Bus fields the multichannel settings own. Bus 1's Room EQ stays with the Room EQ settings, and
# every bus's device / volume are left alone (Bus 1's are the master settings).
_MC_BUS_FIELDS = (
    "name", "transport", "channel_offset", "trim_db", "delay_ms", "polarity_inverted", "muted",
    "aes67_multicast_group", "aes67_port", "aes67_stream_name",
    "crossover_role", "xo_highpass", "xo_lowpass",
    "safety_cap_uf", "driver_impedance_ohms",
)
_MC_EQ_FIELDS = ("eq_enabled", "eq_preset_id")


class MultichannelBusUpdate(BaseModel):
    id: str
    name: str = "Bus"
    eq_enabled: bool = False
    eq_preset_id: str | None = None
    transport: str = "local"
    channel_offset: int = 0
    trim_db: float = 0.0
    delay_ms: float = 0.0
    polarity_inverted: bool = False
    muted: bool = False
    aes67_multicast_group: str = ""
    aes67_port: int = 5004
    aes67_stream_name: str = ""
    crossover_role: CrossoverRole = "none"
    xo_highpass: CrossoverFilter = CrossoverFilter()
    xo_lowpass: CrossoverFilter = CrossoverFilter()
    safety_cap_uf: float = 0.0
    driver_impedance_ohms: float = 4.0
    mono: bool = False
    speaker_eq: SpeakerEQ = Field(default_factory=SpeakerEQ)
    lfe: bool = False
    lfe_lowpass_hz: float = Field(default=120.0, ge=40.0, le=200.0)


class MultichannelUpdateRequest(BaseModel):
    multichannel: MultichannelConfig
    buses: list[MultichannelBusUpdate]


def _role_changes(cfg: HydraConfig, body: MultichannelUpdateRequest) -> set[str]:
    was = {b.id: b.crossover_role for b in cfg.outputs}
    return {u.id for u in body.buses if u.crossover_role != was.get(u.id, "none")}


def _merge_multichannel(cfg: HydraConfig, body: MultichannelUpdateRequest) -> HydraConfig:
    """The config with the multichannel settings applied, fully validated (422 on errors)."""
    current = {b.id: b for b in cfg.outputs}
    if not body.buses or body.buses[0].id != "bus1":
        raise HTTPException(status_code=422, detail=["The bus list must start with bus1 (Main)."])
    outputs = []
    for upd in body.buses:
        base = current.get(upd.id) or OutputBusConfig(id=upd.id, name=upd.name)
        data = base.model_dump()
        fields = _MC_BUS_FIELDS + (() if upd.id == "bus1" else _MC_EQ_FIELDS)
        data.update({k: getattr(upd, k) for k in fields})
        for k in ("xo_highpass", "xo_lowpass"):
            data[k] = getattr(upd, k).model_dump()
        # The speaker's own settings: a client that does not send them leaves them as saved.
        if "mono" in upd.model_fields_set:
            data["mono"] = upd.mono
        if "lfe" in upd.model_fields_set:
            data["lfe"] = upd.lfe
        if "lfe_lowpass_hz" in upd.model_fields_set:
            data["lfe_lowpass_hz"] = upd.lfe_lowpass_hz
        if "speaker_eq" in upd.model_fields_set:
            data["speaker_eq"] = upd.speaker_eq.model_dump()
        # A bus whose crossover role changed starts muted: the user unmutes it once its filter is
        # set (and the drivers are wired), whatever the client sent. Leaving a crossover too: its
        # filters no longer run, so a tweeter would get the full range.
        if upd.id in _role_changes(cfg, body):
            data["muted"] = True
        outputs.append(data)
    data = cfg.model_dump()
    data["outputs"] = outputs
    data["multichannel"] = body.multichannel.model_dump()
    try:
        new = HydraConfig.model_validate(data)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=[f"{'.'.join(str(p) for p in e['loc'])}: {str(e['msg']).removeprefix('Value error, ')}" for e in exc.errors()],
        ) from exc
    found = mc_audio.problems(new)
    if not new.multichannel.enabled and any(b.crossover_role != "none" for b in new.outputs):
        # With multichannel off, Bus 1 plays full range to the normal output: no crossover runs.
        found.append(
            "Crossover buses are set up: remove their crossover roles before turning multichannel off "
            "(with it off nothing would filter the drivers)."
        )
    if found:
        raise HTTPException(status_code=422, detail=found)
    return new


def _setup_warnings(cfg: HydraConfig) -> list[dict]:
    present, modes = probe_playback_device(cfg.multichannel.device_id) if cfg.multichannel.device_id else (True, [])
    return mc_audio.setup_warnings(cfg, present, modes)


async def update_multichannel_config(body: MultichannelUpdateRequest, request: Request) -> dict:
    """Save the multichannel settings and rebuild the audio path (one restart of the output)."""
    from app.main import sync_multichannel_runtime

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    was_on = cfg.multichannel.enabled
    wants_on = bool(body.multichannel and body.multichannel.enabled)
    if wants_on and (conflict := multichannel_conflict(cfg.system.install_profile)):
        raise HTTPException(status_code=409, detail=conflict)
    new = _merge_multichannel(cfg, body)
    usb_in = state.orchestrator.renderers.get("usb_input")
    input_b_live = bool(usb_in is not None and getattr(usb_in, "active_routing", False))
    if input_b_live:
        await classic.toggle_usb_input_routing(classic.USBInputToggleRequest(active=False), request)
    if new.multichannel.enabled and (not was_on or new.multichannel.device_id != cfg.multichannel.device_id):
        new.volume.usb_disabled_confirmed = False  # full level was confirmed for another device
        await asyncio.to_thread(set_up_if_new, new.multichannel.device_id, state.config_store.path.parent / "focusrite_snapshots")
    gone = {b.id for b in cfg.outputs} - {b.id for b in new.outputs}
    for bus_id in _role_changes(cfg, body) | gone:
        dsp_profiles.forget_bus(cfg, bus_id)  # stored for another driver; it could also unmute this one
    previous, previous_id = describe_output(cfg.multichannel), cfg.multichannel.device_id
    cfg.outputs = new.outputs
    cfg.multichannel = new.multichannel
    remember_identity(cfg.multichannel)
    if wants_on and (not was_on or cfg.multichannel.device_id != previous_id):
        logger.info("Multichannel output changed from %s to %s", previous, describe_output(cfg.multichannel))
    enforce_software_volume(cfg)
    state.config_store.save(cfg)
    logger.info(
        "Multichannel %s: %d bus(es), clock %s, routing A->%s B->%s",
        "on" if cfg.multichannel.enabled else "off",
        len(cfg.outputs),
        cfg.multichannel.clock_source,
        ",".join(cfg.multichannel.matrix.get("input_a", [])) or "-",
        ",".join(cfg.multichannel.matrix.get("input_b", [])) or "-",
    )
    state.orchestrator.start_enabled_renderers(cfg)
    if cfg.volume.mode != "hardware":
        await state.volume_controller._apply_locked(cfg.audio, cfg.volume)
    if input_b_live:
        await classic.toggle_usb_input_routing(classic.USBInputToggleRequest(active=True), request)
    clock = await sync_multichannel_runtime(state, cfg) if (cfg.multichannel.enabled or was_on) else {}
    safety = mc_audio.crossover_safety(cfg)
    for s in safety:
        what = "Speaker" if s.get("kind") == "low_cut" else "Crossover"
        logger.error("%s protection: %s (%s) is MUTED: %s.", what, s["name"], s["role"], s["reason"])
    for w in _setup_warnings(cfg):
        logger.log(logging.ERROR if w["level"] == "error" else logging.WARNING, "Multichannel setup: %s", w["text"])
    return {"ok": True, "multichannel": mc_audio.summary(cfg), "loopback_clock": clock, "crossover_safety": safety}


@router.get("/multichannel")
async def get_multichannel(request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    senders = getattr(state, "bus_senders", None)
    return {
        "settings": cfg.multichannel.model_dump(),
        "buses": [b.model_dump(exclude={"device", "volume"}) for b in cfg.outputs],
        "inputs": mc_audio.INPUT_LABELS,
        "summary": mc_audio.summary(cfg),
        "loopback_clock": getattr(state, "loopback_clock", {}),
        "senders": senders.status() if senders else {},
        "warnings": _setup_warnings(cfg),
    }


@router.post("/multichannel/check")
async def check_multichannel(body: MultichannelUpdateRequest, request: Request) -> dict:
    """Validate unsaved multichannel settings: the problems, and the layout they would give."""
    cfg: HydraConfig = request.app.state.config_store.get()
    try:
        new = _merge_multichannel(cfg, body)
    except HTTPException as exc:
        return {"ok": False, "problems": exc.detail if isinstance(exc.detail, list) else [str(exc.detail)]}
    return {"ok": True, "problems": [], "summary": mc_audio.summary(new), "warnings": _setup_warnings(new)}


@router.put("/multichannel")
async def put_multichannel(body: MultichannelUpdateRequest, request: Request) -> dict:
    return await update_multichannel_config(body, request)


@router.get("/multichannel/camilladsp.yml", response_class=PlainTextResponse)
async def get_multichannel_yaml(
    request: Request,
    input: Literal["input_a", "input_b"] = Query("input_a"),
    rate: int = Query(48000, ge=8000, le=768000),
) -> PlainTextResponse:
    """The CamillaDSP config multichannel generates for one input (also when it is off, as a preview)."""
    import yaml

    cfg: HydraConfig = request.app.state.config_store.get()
    data = mc_audio.build_multichannel_camilladsp_config(cfg, input, capture_rate=rate, bridge=input == "input_b", capture_device="hw:Loopback,1,0" if input == "input_a" else (cfg.renderers.usb_input.device_id or "hw:0,0"))
    head = f"# Hydra Sound multichannel - {mc_audio.INPUT_LABELS[input]}, capture {rate} Hz ({'on' if cfg.multichannel.enabled else 'off: preview only'})\n"
    probs = mc_audio.problems(cfg)
    if probs:
        head += "".join(f"# problem: {p}\n" for p in probs)
    return PlainTextResponse(head + yaml.safe_dump(data, sort_keys=False), media_type="text/yaml")


# --------------------------------------------------------------------------- batch apply

SectionName = Literal["device", "volume", "eq", "multichannel", "renderers", "sync", "system", "ir", "home_assistant", "network"]

# section -> (request model, classic handler). The order is the order they are applied in:
# audio first, the network last so a dropped connection cannot strand the others.
_SECTIONS: dict[str, tuple[type[BaseModel], Any]] = {
    "device": (classic.AudioOutputConfig, classic.update_audio_config),
    "volume": (classic.VolumeConfig, classic.update_volume_config),
    "eq": (classic.RoomEQConfig, classic.update_eq_config),
    "multichannel": (MultichannelUpdateRequest, update_multichannel_config),
    "renderers": (classic.RenderersConfig, classic.update_renderers_config),
    "sync": (classic.DBAConfigUpdateRequest, classic.update_dba_config),
    "system": (classic.SystemConfig, classic.update_system_config),
    "ir": (classic.IRConfig, classic.update_ir_config),
    "home_assistant": (classic.HomeAssistantUpdateRequest, classic.update_home_assistant_config),
    "network": (classic.NetworkConfig, classic.update_network_config),
}


class ApplySection(BaseModel):
    section: SectionName
    payload: dict[str, Any]


class ApplyRequest(BaseModel):
    sections: list[ApplySection]


@router.post("/apply")
async def apply_sections(body: ApplyRequest, request: Request) -> dict:
    """Apply several settings sections in one request.

    Every section is validated first; if any is invalid nothing is applied (422 naming the
    section). Valid sections are then applied in a fixed order through the classic handlers.
    The first failure stops the run: later sections are reported as skipped, earlier ones stay
    applied. The reply always says which is which, so a UI can keep only the unapplied edits.
    """
    seen: set[str] = set()
    parsed: dict[str, BaseModel] = {}
    problems: list[dict] = []
    for item in body.sections:
        if item.section in seen:
            problems.append({"loc": ["body", item.section], "msg": "Section sent twice."})
            continue
        seen.add(item.section)
        model_cls = _SECTIONS[item.section][0]
        try:
            parsed[item.section] = model_cls(**item.payload)
        except ValidationError as exc:
            for err in exc.errors():
                problems.append(
                    {"loc": ["body", item.section, *[str(p) for p in err["loc"]]], "msg": str(err["msg"]).removeprefix("Value error, ")}
                )
    if problems:
        # Field paths and messages only: never the submitted values (they can hold credentials).
        logger.warning(
            "v2 apply rejected, nothing applied: %s",
            "; ".join(f"{'.'.join(str(p) for p in pr['loc'][1:])}: {pr['msg']}" for pr in problems),
        )
        raise HTTPException(status_code=422, detail=problems)
    logger.info(
        "v2 apply: %s",
        ", ".join(f"{i.section}[{','.join(sorted(i.payload))}]" for i in body.sections),
    )

    results: list[dict] = []
    failed = False
    for name, (_, handler) in _SECTIONS.items():
        if name not in parsed:
            continue
        if failed:
            results.append({"section": name, "status": "skipped"})
            continue
        try:
            res = await handler(parsed[name], request)
            results.append({"section": name, "status": "applied", "result": res})
            if isinstance(res, dict) and res.get("ok") is False:
                results[-1]["status"] = "failed"
                results[-1]["error"] = str(res.get("error") or res.get("details") or "The change was saved but could not be applied.")
                failed = True
        except HTTPException as exc:
            failed = True
            logger.warning("v2 apply: section %s failed: %s", name, exc.detail)
            results.append({"section": name, "status": "failed", "error": str(exc.detail)})
        except Exception as exc:  # a handler bug must not hide what was already applied
            failed = True
            logger.exception("v2 apply: section %s crashed", name)
            results.append({"section": name, "status": "failed", "error": f"{type(exc).__name__}: {exc}"})
    logger.log(
        logging.WARNING if failed else logging.INFO,
        "v2 apply done: %s",
        ", ".join(f"{r['section']}={r['status']}" for r in results),
    )
    return {"ok": not failed, "results": results}


# --------------------------------------------------------------------------- DSP profiles


class ProfileEdit(BaseModel):
    id: str
    name: str
    latency_mode: Literal["standard", "low", "lowest"] = "standard"
    resample_enabled: bool | None = None
    resample_rate: int | None = None
    dba_rear_enabled: bool = True
    fixed_volume: int | None = Field(default=None, ge=0, le=100)
    own_subs: bool | None = None  # own subwoofer polarity, left/right delays and room cuts


class ProfilesUpdate(BaseModel):
    enabled: bool
    default_id: str
    input_map: dict[str, str]
    profiles: list[ProfileEdit]


@router.get("/profiles")
async def get_profiles(request: Request) -> dict:
    from app.audio import profiles as prof

    cfg: HydraConfig = request.app.state.config_store.get()
    sw = getattr(request.app.state, "profile_switcher", None)
    return {
        "settings": cfg.profiles.model_dump(),
        "status": prof.status(cfg),
        "summary": prof.summary(cfg),
        "inputs": {"analog": "Analog line in", "spdif": "S/PDIF in"},
        "last_reason": sw.last_reason if sw else "",
    }


@router.put("/profiles")
async def put_profiles(body: ProfilesUpdate, request: Request) -> dict:
    """Save the profile list, names, per-profile latency/resampling/rear-sub and the input map.

    Per-bus settings are not edited here: they are captured from the normal settings while a
    profile is active. Changes to the active profile's own fields take effect immediately.
    """
    from app.audio import profiles as prof
    from app.config import DspProfile, ProfilesConfig

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    old = {p.id: p for p in cfg.profiles.profiles}
    merged: list[DspProfile] = []
    for e in body.profiles:
        base = old.get(e.id)
        data = base.model_dump() if base else {"id": e.id}
        # A client that does not send the fixed volume leaves it as saved.
        data.update(e.model_dump(exclude={"own_subs"} | (set() if "fixed_volume" in e.model_fields_set else {"fixed_volume"})))
        merged.append(DspProfile.model_validate(data))
    try:
        new_pc = ProfilesConfig(
            enabled=body.enabled,
            active_id=cfg.profiles.active_id,
            default_id=body.default_id,
            input_map=body.input_map,
            profiles=merged,
            own_volume=cfg.profiles.own_volume,
            shared_subs=cfg.profiles.shared_subs,
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=[str(e["msg"]).removeprefix("Value error, ") for e in exc.errors()]) from exc
    active = new_pc.get(new_pc.active_id)
    live_changes: list[str] = []
    if new_pc.enabled and active is not None:
        a = cfg.audio
        if a.latency_mode != active.latency_mode:
            live_changes.append(f"latency {a.latency_mode} -> {active.latency_mode}")
            a.latency_mode = active.latency_mode
        if active.resample_enabled is not None and a.resample_enabled != active.resample_enabled:
            live_changes.append(f"resample {a.resample_enabled} -> {active.resample_enabled}")
            a.resample_enabled = active.resample_enabled
        if active.resample_rate and a.resample_rate != active.resample_rate:
            live_changes.append(f"resample_rate {a.resample_rate} -> {active.resample_rate}")
            a.resample_rate = active.resample_rate
        if cfg.dba.rear_output_enabled != active.dba_rear_enabled:
            live_changes.append(f"dba_rear {cfg.dba.rear_output_enabled} -> {active.dba_rear_enabled}")
            cfg.dba.rear_output_enabled = active.dba_rear_enabled
    was_enabled = cfg.profiles.enabled
    before = old.get(cfg.profiles.active_id)
    level_changed = was_enabled != new_pc.enabled or (before and before.fixed_volume) != (active and active.fixed_volume)
    cfg.profiles = new_pc
    for e in body.profiles:
        # The default profile is the one the others share with.
        if e.own_subs is None or (e.own_subs and e.id == new_pc.default_id) or not new_pc.enabled:
            continue
        was = [b.model_dump() for b in cfg.outputs]
        dsp_profiles.set_own_subs(cfg, e.id, e.own_subs)
        if was != [b.model_dump() for b in cfg.outputs]:
            live_changes.append("the subwoofers' shared settings")
    state.config_store.save(cfg)
    logger.info(
        "DSP profiles saved: %s, default=%s, inputs %s, profiles %s%s",
        "on" if new_pc.enabled else "off",
        new_pc.default_id,
        ", ".join(f"{k}->{v}" for k, v in new_pc.input_map.items()),
        ", ".join(f"{p.id}({p.latency_mode}{'' if p.dba_rear_enabled else ', rear off'})" for p in new_pc.profiles),
        f"; active profile changed live: {'; '.join(live_changes)}" if live_changes else "",
    )
    if not was_enabled and new_pc.enabled:
        logger.info("DSP profiles turned on; the current settings belong to '%s'.", new_pc.active_id)
    if live_changes and getattr(state, "profile_switcher", None) is not None:
        await state.profile_switcher.apply_live_fields("profiles page edit")
    elif level_changed and getattr(state, "profile_switcher", None) is not None:
        await state.profile_switcher.refresh_level()
    cur = state.config_store.get()
    return {"ok": True, "settings": cur.profiles.model_dump(), "status": prof.status(cur), "applied": live_changes}


class ProfileActivate(BaseModel):
    id: str


@router.post("/profiles/activate")
async def activate_profile(body: ProfileActivate, request: Request) -> dict:
    from app.audio import profiles as prof

    sw = request.app.state.profile_switcher
    res = await sw.activate(body.id, "web UI")
    if not res.get("ok"):
        raise HTTPException(status_code=409, detail=res.get("error") or "Switch failed")
    cm = getattr(request.app.state, "cluster_manager", None)
    cluster_results = []
    if cm is not None:
        try:
            cluster_results = await cm.propagate_profile_change(body.id)
        except Exception as exc:
            logger.warning("Cluster profile propagation failed: %s", exc)
    return {
        **res,
        "status": prof.status(request.app.state.config_store.get()),
        "cluster_profile_switches": cluster_results,
    }


# --------------------------------------------------------------------------- cluster (leader / follower)


class ClusterProfileLinkPayload(BaseModel):
    leader_profile_id: str
    follower_uuid: str = "*"
    follower_profile_id: str


class ClusterConfigUpdate(BaseModel):
    role: Literal["standalone", "leader", "follower"]
    unit_name: str = ""
    profile_links: list[ClusterProfileLinkPayload] | None = None


class FollowerProfileSwitchRequest(BaseModel):
    profile_id: str


class FollowerUpdateRequest(BaseModel):
    tag: str = ""


@router.get("/cluster/self")
async def get_cluster_self(request: Request) -> dict:
    """Compact summary of this node (polled by the LAN Leader)."""
    from app.network.cluster import build_self_summary

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    cm = getattr(state, "cluster_manager", None)
    if cm is not None:
        return cm.self_summary(cfg)
    return build_self_summary(cfg, getattr(state, "cluster_version_info", {}) or {})


@router.get("/cluster/status")
async def get_cluster_status(request: Request) -> dict:
    cm = getattr(request.app.state, "cluster_manager", None)
    if cm is None:
        raise HTTPException(status_code=503, detail="Cluster manager unavailable.")
    return cm.get_status()


@router.put("/cluster/config")
async def update_cluster_config(body: ClusterConfigUpdate, request: Request) -> dict:
    from app.config import ClusterProfileLink

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    cm = getattr(state, "cluster_manager", None)
    if body.role == "leader" and cm is not None:
        conflicts = cm.get_conflicting_leaders()
        if conflicts:
            other = conflicts[0]
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Another Leader is already active on the LAN: "
                    f"{other.get('name') or other.get('ip')} ({other.get('ip')}). "
                    "Only one unit can be Leader."
                ),
            )
    cfg.cluster.role = body.role
    cfg.cluster.unit_name = (cfg.network.hostname or "").strip() or "hydrasound"
    if body.profile_links is not None:
        cfg.cluster.profile_links = [
            ClusterProfileLink(
                leader_profile_id=lnk.leader_profile_id.strip(),
                follower_uuid=(lnk.follower_uuid or "*").strip() or "*",
                follower_profile_id=lnk.follower_profile_id.strip(),
            )
            for lnk in body.profile_links
            if lnk.leader_profile_id.strip() and lnk.follower_profile_id.strip()
        ]
    state.config_store.save(cfg)
    logger.info(
        "[cluster] config saved: role=%s, name='%s', profile_links=%d",
        cfg.cluster.role,
        cfg.cluster.unit_name or cfg.renderers.device_name,
        len(cfg.cluster.profile_links),
    )
    return {"ok": True, **(cm.get_status() if cm is not None else {})}


@router.post("/cluster/refresh")
async def refresh_cluster_followers(request: Request) -> dict:
    cm = getattr(request.app.state, "cluster_manager", None)
    if cm is None:
        raise HTTPException(status_code=503, detail="Cluster manager unavailable.")
    await cm.poll_followers_once()
    return cm.get_status()


@router.delete("/cluster/followers/{follower_uuid}")
async def delete_cluster_follower(follower_uuid: str, request: Request) -> dict:
    cm = getattr(request.app.state, "cluster_manager", None)
    if cm is None:
        raise HTTPException(status_code=503, detail="Cluster manager unavailable.")
    removed = cm.delete_follower(follower_uuid)
    if not removed:
        raise HTTPException(status_code=404, detail="Follower not found.")
    return {"ok": True, **cm.get_status()}


@router.post("/cluster/followers/{follower_uuid}/update")
async def update_cluster_follower(
    follower_uuid: str,
    request: Request,
    body: FollowerUpdateRequest | None = None,
) -> dict:
    cm = getattr(request.app.state, "cluster_manager", None)
    if cm is None:
        raise HTTPException(status_code=503, detail="Cluster manager unavailable.")
    tag = body.tag if body is not None else ""
    res = await cm.trigger_follower_update(follower_uuid, tag=tag)
    if not res.get("ok"):
        raise HTTPException(status_code=502, detail=str(res.get("error") or "Update failed."))
    return res


@router.post("/cluster/followers/{follower_uuid}/profile")
async def switch_cluster_follower_profile(
    follower_uuid: str,
    body: FollowerProfileSwitchRequest,
    request: Request,
) -> dict:
    cm = getattr(request.app.state, "cluster_manager", None)
    if cm is None:
        raise HTTPException(status_code=503, detail="Cluster manager unavailable.")
    res = await cm.switch_follower_profile(follower_uuid, body.profile_id)
    if not res.get("ok"):
        raise HTTPException(status_code=502, detail=str(res.get("error") or "Profile switch failed."))
    return res


# --------------------------------------------------------------------------- AVR calibration helper (read-only)


class AvrReadRequest(BaseModel):
    brand: Literal["yamaha", "denon_marantz"] = "yamaha"
    ip: str
    pattern: Literal["Pattern_1", "Pattern_2"] = "Pattern_2"
    save_baseline: bool = False


class AvrCompareRequest(BaseModel):
    manual_hydra_ms: float | None = None
    exclude_channels: list[str] | None = None


@router.get("/avr/config")
async def get_avr_config(request: Request) -> dict:
    """Return saved read-only AVR helper config, baseline snapshot, and last read."""
    cfg: HydraConfig = request.app.state.config_store.get()
    return {"ok": True, "read_only": True, "avr": cfg.avr.model_dump()}


@router.post("/avr/read")
async def read_avr_endpoint(body: AvrReadRequest, request: Request) -> dict:
    """Strictly read-only query of a Yamaha or Denon/Marantz AVR for distances and lip-sync."""
    import asyncio

    from app.audio.avr_reader import read_avr

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    try:
        res = await asyncio.to_thread(read_avr, body.brand, body.ip, body.pattern)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    cfg.avr.brand = body.brand
    cfg.avr.ip = body.ip.strip()
    cfg.avr.pattern = body.pattern
    if body.save_baseline:
        cfg.avr.baseline = res
    else:
        cfg.avr.last_read = res
    state.config_store.save(cfg)
    logger.info(
        "[avr] read-only %s %s (%s): %d channels, lipsync=%s ms (baseline=%s)",
        body.brand,
        body.ip.strip(),
        body.pattern,
        len(res.get("distances_ft") or {}),
        res.get("lipsync_ms"),
        body.save_baseline,
    )
    return {"ok": True, "read_only": True, "snapshot": res, "avr": cfg.avr.model_dump()}


@router.post("/avr/current")
async def current_avr_endpoint(body: AvrReadRequest, request: Request) -> dict:
    """What the receiver is set to now (read-only). Only its address is saved: baseline and last read stay."""
    import asyncio

    from app.audio.avr_reader import read_current_settings

    try:
        res = await asyncio.to_thread(read_current_settings, body.brand, body.ip, body.pattern)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    cfg: HydraConfig = request.app.state.config_store.get()
    cfg.avr.brand = body.brand
    cfg.avr.ip = body.ip.strip()
    request.app.state.config_store.save(cfg)
    logger.info("[avr] read-only current %s %s: lipsync=%s ms (%s)", body.brand, body.ip.strip(), res.get("lipsync_ms"), res.get("lipsync_mode") or "?")
    return {"ok": True, "read_only": True, "current": res}


class AvrEqRequest(BaseModel):
    ip: str
    pattern: Literal["Pattern_1", "Pattern_2"] = "Pattern_2"


@router.post("/avr/eq")
async def avr_eq_endpoint(body: AvrEqRequest, request: Request) -> dict:
    """Read the receiver's EQ (Yamaha only, read-only) and put Hydra's movie EQ next to it."""
    import asyncio

    from app.audio import eq_overlap
    from app.audio.avr_reader import read_yamaha_eq

    ip = body.ip.strip()
    if not ip:
        raise HTTPException(status_code=400, detail="AVR IP address is required.")
    try:
        ypao = await asyncio.to_thread(read_yamaha_eq, ip, body.pattern)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    cfg: HydraConfig = request.app.state.config_store.get()
    cfg.avr.ip = ip
    request.app.state.config_store.save(cfg)
    result = eq_overlap.build(request.app.state.config_store.get(), ypao)
    logger.info("[avr] read-only EQ %s: %s type %s, %d overlap(s)", ip, ypao["pattern"], ypao["eq_type"], sum(len(p["overlaps"]) for p in result["paths"]))
    return {"ok": True, "read_only": True, "receiver": {k: v for k, v in ypao.items() if k != "channels"}, **result}


@router.post("/avr/compare")
async def compare_avr_endpoint(body: AvrCompareRequest, request: Request) -> dict:
    """Compute Before/After speaker distances and suggested lip-sync (read-only)."""
    from app.audio.avr_reader import compute_avr_calibration

    cfg: HydraConfig = request.app.state.config_store.get()
    if not cfg.avr.baseline:
        raise HTTPException(status_code=400, detail="Read & Save a baseline snapshot from your AVR first.")
    excl = set(body.exclude_channels) if body.exclude_channels is not None else None
    try:
        result = compute_avr_calibration(
            baseline=cfg.avr.baseline,
            after=cfg.avr.last_read,
            manual_hydra_ms=body.manual_hydra_ms,
            exclude_channels=excl,
            subwoofer_through_hydra=cfg.multichannel.enabled and any(b.lfe and b.crossover_role == "subwoofer" for b in cfg.outputs),
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    from app.system.dba_diag import front_delay_summary

    logger.info(
        "[avr] compare: pattern=%s active=%s hydra_delay=%.2fms (measured=%s) lip=%s(%s)->%sms warns=%d; front=[%s]",
        result.get("pattern") or "?",
        result.get("active_pattern") or "?",
        float(result.get("hydra_delay_ms") or 0.0),
        result.get("measured_delta_ms"),
        result.get("baseline_lipsync_ms"),
        result.get("baseline_lipsync_mode") or "?",
        result.get("suggested_lipsync_ms"),
        len(result.get("warnings") or []),
        front_delay_summary(cfg, request.app.state.config_store.path.parent),
    )
    return {"ok": True, **result}
