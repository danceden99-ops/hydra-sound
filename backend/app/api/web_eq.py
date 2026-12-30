"""Web addresses: Room EQ."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from app.api.web_common import EQMeasurementImportRequest
from app.audio.dba_pipeline import (
    drop_front_fir_compensation,
)
from app.audio.eq import (
    analyze_impulse_import,
    auto_eq_from_measurement,
    compute_max_boost_db,
    evaluate_bands_db,
    import_rephase_impulse,
    parse_rew_camilladsp_yaml,
    parse_rew_filter_text,
    parse_rew_measurement,
    target_curve_db,
)
from app.audio.pipeline import has_alsa_cdsp
from app.config import (
    EQBand,
    EQPreset,
    HydraConfig,
    RoomEQConfig,
)
from app.features import (
    room_eq_conflict,
)
from app.output import watch as output_check
from app.system.dba_diag import delay_summary
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

router = APIRouter()
logger = logging.getLogger("app.api.routes")


class EQFilterImportRequest(BaseModel):
    preset_id: str | None = None
    preset_name: str = "REW EQ"
    channel: str = "both"  # both | left | right
    content: str
    replace_channel: bool = True


class EQImpulseImportRequest(BaseModel):
    preset_id: str | None = None
    preset_name: str = "FIR Impulse"
    side: str = "stereo"  # stereo | left | right
    filename: str
    content_b64: str
    sample_rate: int = 44100


class EQPreviewRequest(BaseModel):
    bands: list[EQBand] = []
    target_curve: str = "harman"
    impulse_peak_gain_db: float = 0.0


def _impulse_source_name(filename: str) -> str:
    """File name (no folders, no control characters) to show for an imported impulse."""
    name = Path(filename.replace("\\", "/")).name
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    return name[:200] or "unknown"


def _slugify_preset_id(name: str) -> str:
    import re
    import uuid

    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return f"{slug or 'preset'}-{uuid.uuid4().hex[:6]}"


async def _drop_front_fir_from_rear_delay(state, cfg: HydraConfig, push_to_slave: bool = True) -> None:
    """Take the front FIR's latency out of a rear delay saved by v6.8.25 or older (see dba_pipeline)."""
    from app.network.dba_discovery import push_slave_command

    before = delay_summary(cfg.dba)
    if not drop_front_fir_compensation(cfg.dba):
        return
    state.config_store.save(cfg)
    logger.info("DBA delay: the rear copy already contains the front FIR, so its latency is no longer added. Before: %s; now: %s", before, delay_summary(cfg.dba))
    if push_to_slave and cfg.system.node_role == "master" and cfg.dba.enabled and cfg.dba.paired_slave_ip:
        try:
            await push_slave_command(
                cfg.dba.paired_slave_ip,
                8000,
                "PUT",
                "/api/dba/profile",
                cfg.dba.model_dump(),
            )
        except Exception as exc:
            logger.warning("DBA rear delay push to Slave %s failed: %s", cfg.dba.paired_slave_ip, exc)


async def _apply_eq_change_locked(state, cfg: HydraConfig, was_dsp: bool) -> None:
    # Ask the output checker while the old settings are still the saved ones. What plays goes on unchanged.
    asked = output_check.stops(cfg) and state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
    if asked and (refused := await asyncio.to_thread(state.pipeline.camilla.refuses, cfg)):
        state.config_store.undo_eq()
        raise HTTPException(status_code=409, detail=f"Not changed. The output checker stopped it: {refused}.")
    state.config_store.save(cfg)
    now_dsp = state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
    swapped_live = False
    if was_dsp == now_dsp and now_dsp and has_alsa_cdsp() and cfg.volume.mode == "software":
        # Fade out, swap only the EQ/FIR filters inside the running CamillaDSP, fade back
        # in: the stream (e.g. a Qobuz cast) keeps playing. Any failure falls back to the
        # full restart below, which also restores the volume.
        try:
            swapped_live = await state.pipeline.camilla.swap_dsp_config_live(
                cfg.audio, cfg.volume, cfg.eq
            )
        except Exception as exc:
            logger.warning(
                "Live EQ swap failed (%s); restarting the renderers instead.", exc
            )
    if not swapped_live and (was_dsp != now_dsp or (now_dsp and has_alsa_cdsp())):
        state.orchestrator.start_enabled_renderers(cfg)
    elif not swapped_live and now_dsp:
        state.orchestrator.pipeline.apply(
            cfg.audio,
            cfg.volume,
            capture_rate=state.orchestrator._active_capture_rate,
            eq_cfg=cfg.eq,
        )
    if cfg.volume.mode != "hardware":
        await state.volume_controller._apply_locked(cfg.audio, cfg.volume)
    await _drop_front_fir_from_rear_delay(state, cfg)


@router.get("/eq")
async def get_eq_config(request: Request) -> dict:
    cfg: HydraConfig = request.app.state.config_store.get()
    return cfg.eq.model_dump()


@router.put("/eq")
async def update_eq_config(payload: RoomEQConfig, request: Request) -> dict:
    state = request.app.state
    async with state.volume_controller._lock:
        cfg: HydraConfig = state.config_store.get()
        if (conflict := room_eq_conflict(cfg.system.install_profile)) is not None:
            raise HTTPException(status_code=400, detail=conflict)
        was_dsp = state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
        cfg.eq = payload
        await _apply_eq_change_locked(state, cfg, was_dsp)
    return {
        "ok": True,
        "eq": cfg.eq.model_dump(),
        "dsp_active": state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq),
    }


@router.post("/eq/presets")
async def save_eq_preset(payload: EQPreset, request: Request) -> dict:
    state = request.app.state
    async with state.volume_controller._lock:
        cfg: HydraConfig = state.config_store.get()
        was_dsp = state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
        if not payload.id:
            payload.id = _slugify_preset_id(payload.name)
        idx = next((i for i, p in enumerate(cfg.eq.presets) if p.id == payload.id), None)
        if idx is not None:
            cfg.eq.presets[idx] = payload
        else:
            cfg.eq.presets.append(payload)
        cfg.eq.active_preset_id = payload.id
        await _apply_eq_change_locked(state, cfg, was_dsp)
    return {"ok": True, "preset": payload.model_dump(), "eq": cfg.eq.model_dump()}


@router.delete("/eq/presets/{preset_id}")
async def delete_eq_preset(preset_id: str, request: Request) -> dict:
    from pathlib import Path

    state = request.app.state
    async with state.volume_controller._lock:
        cfg: HydraConfig = state.config_store.get()
        was_dsp = state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
        target = next((p for p in cfg.eq.presets if p.id == preset_id), None)
        if target is None:
            raise HTTPException(status_code=404, detail="Preset not found")
        cfg.eq.presets = [p for p in cfg.eq.presets if p.id != preset_id]
        if cfg.eq.active_preset_id == preset_id:
            cfg.eq.active_preset_id = cfg.eq.presets[0].id if cfg.eq.presets else None
            if not cfg.eq.active_preset_id:
                cfg.eq.enabled = False
        await _apply_eq_change_locked(state, cfg, was_dsp)
        for imp in (target.left_impulse_path, target.right_impulse_path):
            if imp:
                try:
                    Path(imp).unlink(missing_ok=True)
                except Exception:
                    pass
    return {"ok": True, "eq": cfg.eq.model_dump()}


@router.post("/eq/import/filters")
async def import_eq_filters(payload: EQFilterImportRequest, request: Request) -> dict:
    channel = payload.channel if payload.channel in ("both", "left", "right") else "both"
    bands = parse_rew_filter_text(payload.content, channel=channel)
    if not bands:
        try:
            bands = parse_rew_camilladsp_yaml(payload.content, channel=channel)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid YAML filter file: {exc}") from exc
    if not bands:
        raise HTTPException(
            status_code=400,
            detail="No valid REW Filter text or CamillaDSP Biquad YAML filters found.",
        )

    state = request.app.state
    async with state.volume_controller._lock:
        cfg: HydraConfig = state.config_store.get()
        was_dsp = state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
        preset = next((p for p in cfg.eq.presets if p.id == payload.preset_id), None) if payload.preset_id else None
        if preset is None:
            preset = EQPreset(
                id=_slugify_preset_id(payload.preset_name),
                name=payload.preset_name.strip() or "REW EQ",
                source_type="rew_filters",
                bands=bands[:24],
            )
            cfg.eq.presets.append(preset)
        else:
            preset.source_type = "rew_filters"
            if payload.replace_channel:
                kept = [b for b in preset.bands if b.channel != channel]
                preset.bands = (kept + bands)[:24]
            else:
                preset.bands = (preset.bands + bands)[:24]
        cfg.eq.active_preset_id = preset.id
        await _apply_eq_change_locked(state, cfg, was_dsp)
    return {"ok": True, "imported_count": len(bands), "preset": preset.model_dump(), "eq": cfg.eq.model_dump()}


@router.post("/eq/import/measurement")
async def import_eq_measurement(payload: EQMeasurementImportRequest, request: Request) -> dict:
    channel = payload.channel if payload.channel in ("both", "left", "right") else "both"
    target_curve = "flat" if payload.target_curve == "flat" else "harman"
    try:
        freqs, spl = parse_rew_measurement(payload.content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    bands, prev_f, prev_s = auto_eq_from_measurement(
        freqs, spl, target_curve=target_curve, channel=channel, max_bands=10
    )
    state = request.app.state
    async with state.volume_controller._lock:
        cfg: HydraConfig = state.config_store.get()
        was_dsp = state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
        preset = next((p for p in cfg.eq.presets if p.id == payload.preset_id), None) if payload.preset_id else None
        if preset is None:
            preset = EQPreset(
                id=_slugify_preset_id(payload.preset_name),
                name=payload.preset_name.strip() or "REW Auto-EQ",
                source_type="rew_measurement_auto",
                target_curve=target_curve,
                bands=bands,
                measurement_freqs=prev_f,
                measurement_spl=prev_s,
            )
            cfg.eq.presets.append(preset)
        else:
            preset.source_type = "rew_measurement_auto"
            preset.target_curve = target_curve
            kept = [b for b in preset.bands if b.channel != channel]
            preset.bands = (kept + bands)[:24]
            preset.measurement_freqs = prev_f
            preset.measurement_spl = prev_s
        cfg.eq.active_preset_id = preset.id
        await _apply_eq_change_locked(state, cfg, was_dsp)
    return {"ok": True, "imported_count": len(bands), "preset": preset.model_dump(), "eq": cfg.eq.model_dump()}


def _find_fir_preset(cfg: HydraConfig, payload: EQImpulseImportRequest) -> EQPreset | None:
    """Locate the preset a FIR import belongs to: by id, else by identical FIR preset name.

    Matching by name lets the user import the Left file and then the Right file into
    one preset instead of creating two one-sided presets.
    """
    if payload.preset_id:
        return next((p for p in cfg.eq.presets if p.id == payload.preset_id), None)
    name = payload.preset_name.strip().lower()
    if not name:
        return None
    return next(
        (p for p in cfg.eq.presets if p.source_type == "rephase_fir" and p.name.strip().lower() == name),
        None,
    )


def _analyze_fir_payload(payload: EQImpulseImportRequest, raw: bytes, cfg: HydraConfig,
                         preset: EQPreset | None) -> dict:
    """Run the FIR compatibility checks for every channel this import would touch."""
    from pathlib import Path

    output_rate = cfg.audio.resample_rate if cfg.audio.resample_enabled else None
    if payload.side == "stereo":
        runs = [{"channel_idx": 0, "stereo_request": True}, {"channel_idx": 1, "stereo_request": True}]
    else:
        # A stereo file imported as "right" uses its right channel; mono files fall back to channel 0.
        idx = 1 if payload.side == "right" else 0
        other_side = None
        if preset is not None:
            other_path = preset.right_impulse_path if payload.side == "left" else preset.left_impulse_path
            if other_path and Path(other_path).exists():
                other_side = (Path(other_path), preset.impulse_sample_rate)
        runs = [{"channel_idx": idx, "other_side": other_side}]

    merged: dict = {"ok": True, "issues": [], "summary": {}}
    seen: set = set()
    for run in runs:
        rep = analyze_impulse_import(
            raw, payload.filename, sample_rate=payload.sample_rate, output_rate=output_rate, **run
        )
        merged["summary"] = merged["summary"] or rep["summary"]
        for issue in rep["issues"]:
            key = (issue["code"], issue["detail"])
            if key not in seen:
                seen.add(key)
                merged["issues"].append(issue)
        merged["ok"] = merged["ok"] and rep["ok"]
    merged["issues"].sort(key=lambda i: {"error": 0, "warning": 1, "info": 2}[i["level"]])
    return merged


@router.post("/eq/import/impulse/check")
async def check_eq_impulse(payload: EQImpulseImportRequest, request: Request) -> dict:
    """Dry run: report FIR file compatibility problems without importing anything."""
    import base64

    try:
        raw = base64.b64decode(payload.content_b64)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid base64 impulse payload") from exc
    cfg: HydraConfig = request.app.state.config_store.get()
    report = _analyze_fir_payload(payload, raw, cfg, _find_fir_preset(cfg, payload))
    return {"ok": True, "report": report}


@router.post("/eq/import/impulse")
async def import_eq_impulse(payload: EQImpulseImportRequest, request: Request) -> dict:
    import base64

    try:
        raw = base64.b64decode(payload.content_b64)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid base64 impulse payload") from exc

    state = request.app.state
    async with state.volume_controller._lock:
        cfg: HydraConfig = state.config_store.get()
        was_dsp = state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq)
        preset = _find_fir_preset(cfg, payload)

        report = _analyze_fir_payload(payload, raw, cfg, preset)
        if not report["ok"]:
            first = next(i for i in report["issues"] if i["level"] == "error")
            raise HTTPException(
                status_code=400,
                detail={
                    "message": f"{first['title']}: {first['detail']} {first['fix']}".strip(),
                    "report": report,
                },
            )

        if preset is None:
            preset = EQPreset(
                id=_slugify_preset_id(payload.preset_name),
                name=payload.preset_name.strip() or "FIR Impulse",
                source_type="rephase_fir",
            )
            cfg.eq.presets.append(preset)
        else:
            preset.source_type = "rephase_fir"

        source_name = _impulse_source_name(payload.filename)
        # A new import replaces the file of the same preset, so keep the old one in case it is refused.
        before = {p: Path(p).read_bytes() for p in (preset.left_impulse_path, preset.right_impulse_path) if p and Path(p).is_file()}
        try:
            if payload.side == "stereo":
                lp, sr, taps, peak_l = import_rephase_impulse(
                    raw, payload.filename, preset.id, "left", sample_rate=payload.sample_rate, channel_idx=0
                )
                rp, _, _, peak_r = import_rephase_impulse(
                    raw, payload.filename, preset.id, "right", sample_rate=payload.sample_rate, channel_idx=1
                )
                preset.left_impulse_path = str(lp)
                preset.right_impulse_path = str(rp)
                preset.left_impulse_source = source_name
                preset.right_impulse_source = source_name
                preset.impulse_sample_rate = sr
                preset.impulse_taps = taps
                preset.impulse_peak_gain_db = max(peak_l, peak_r)
            elif payload.side == "left":
                lp, sr, taps, peak_l = import_rephase_impulse(
                    raw, payload.filename, preset.id, "left", sample_rate=payload.sample_rate, channel_idx=0
                )
                preset.left_impulse_path = str(lp)
                preset.left_impulse_source = source_name
                preset.impulse_sample_rate = sr
                preset.impulse_taps = taps
                preset.impulse_peak_gain_db = max(preset.impulse_peak_gain_db, peak_l)
            else:
                rp, sr, taps, peak_r = import_rephase_impulse(
                    raw, payload.filename, preset.id, "right", sample_rate=payload.sample_rate, channel_idx=1
                )
                preset.right_impulse_path = str(rp)
                preset.right_impulse_source = source_name
                preset.impulse_sample_rate = sr
                preset.impulse_taps = taps
                preset.impulse_peak_gain_db = max(preset.impulse_peak_gain_db, peak_r)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        cfg.eq.active_preset_id = preset.id
        try:
            await _apply_eq_change_locked(state, cfg, was_dsp)
        except HTTPException:
            for path, data in before.items():
                Path(path).write_bytes(data)
            raise
    return {"ok": True, "preset": preset.model_dump(), "eq": cfg.eq.model_dump(), "impulse_report": report}


@router.post("/eq/preview")
async def preview_eq_response(payload: EQPreviewRequest) -> dict:
    grid = [20.0 * (1000.0 ** (i / 159.0)) for i in range(160)]
    left = evaluate_bands_db(payload.bands, "left", grid)
    right = evaluate_bands_db(payload.bands, "right", grid)
    tgt = target_curve_db(grid, payload.target_curve)
    headroom = max(
        compute_max_boost_db(payload.bands, "left", payload.impulse_peak_gain_db),
        compute_max_boost_db(payload.bands, "right", payload.impulse_peak_gain_db),
    )
    return {
        "freqs": [round(float(x), 2) for x in grid],
        "biquad_left": [round(float(x), 2) for x in left],
        "biquad_right": [round(float(x), 2) for x in right],
        "target": [round(float(x), 2) for x in tgt],
        "headroom_db": headroom,
    }
