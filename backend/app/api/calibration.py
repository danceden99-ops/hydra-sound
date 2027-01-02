"""`/api/v2/calibration`: the temporary-settings ledger and the calibration plan.

Values are applied through the classic handlers (``/api/dba/nudge``, ``PUT /api/eq``,
``/api/volume/set``), so a temporary change behaves exactly like the same change made by hand:
it is saved, pushed to the rear node and played live.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

from app import calibration as cal
from app.api import routes as classic
from app.config import HydraConfig
from app.features import build_manifest
from app.system.backup import list_server_backups
from app.system.dba_diag import delay_summary
from app.system.latency_report import last_test
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/v2/calibration", tags=["v2-calibration"])
logger = logging.getLogger(__name__)

_apply_lock = asyncio.Lock()


def get_store(state) -> cal.CalibrationStore:
    """The calibration store for this app (one per config file)."""
    store = getattr(state, "calibration_store", None)
    path = state.config_store.path
    if store is None or store.path.parent != path.parent:
        store = cal.store_for(path)
        state.calibration_store = store
    return store


def ledger_for_status(state) -> list[dict]:
    """Compact ledger for /ws/status (the v2 calibration strip reads it there)."""
    try:
        return cal.ledger_view(get_store(state).ledger())
    except Exception:  # the status feed must never fail because of this
        return []


# ---------------------------------------------------------------------------- applying


async def _apply_group(request: Request, group: str, values: dict[str, Any]) -> None:
    """Set the values of one group through the classic handler. Raises on failure."""
    state = request.app.state
    if group == "dba":
        body = {k.split(".", 1)[1]: v for k, v in values.items()}
        res = await classic.nudge_dba_params(classic.DBANudgeRequest(**body), request)
        slave = res.get("slave")
        if isinstance(slave, dict) and slave.get("ok") is False:
            raise RuntimeError(f"saved here, but the rear node did not take it ({slave.get('error') or 'no answer'})")
        return
    if group == "eq":
        target = values["eq.bypass"]
        cfg: HydraConfig = state.config_store.get()
        payload = classic.RoomEQConfig(
            enabled=bool(target["enabled"]),
            active_preset_id=target.get("active_preset_id"),
            presets=list(cfg.eq.presets),
        )
        await classic.update_eq_config(payload, request)
        return
    if group == "volume":
        await classic.set_volume(classic.VolumeSetRequest(volume=int(values["volume.current_volume"])), request)
        return
    raise ValueError(f"unknown group {group}")


# ---------------------------------------------------------------------------- models


class TempRequest(BaseModel):
    key: str
    value: Any
    step: str = Field(default="", max_length=80)


class ManualRequest(BaseModel):
    key: str = Field(max_length=80)
    label: str = Field(min_length=1, max_length=160)
    step: str = Field(default="", max_length=80)


class KeysRequest(BaseModel):
    keys: list[str] | None = None


class MarkRequest(BaseModel):
    event: str
    done: bool = True


# ---------------------------------------------------------------------------- endpoints


def _newest_backup_at(state) -> str | None:
    newest = None
    try:
        for b in list_server_backups(state.config_store):
            ts = str(b.get("modified_at") or "")
            if ts:
                ts = datetime.fromisoformat(ts).isoformat(timespec="seconds")
                newest = max(newest or ts, ts)
    except Exception:
        return None
    return newest


def _live_front_context(state, cfg: HydraConfig) -> tuple[int | None, bool | None]:
    """Best-effort active sample rate and DSP state for front_delay_budget."""
    rate: int | None = None
    dsp_on: bool | None = None
    try:
        sm = getattr(state, "stream_manager", None)
        if sm is not None:
            st = sm.get_status() if hasattr(sm, "get_status") else None
            if isinstance(st, dict):
                out_rate = st.get("outgoing_sample_rate") or st.get("incoming_sample_rate")
                if out_rate and int(out_rate) > 0:
                    rate = int(out_rate)
    except Exception:
        pass
    try:
        pm = getattr(state, "pipeline_manager", None)
        if pm is not None and hasattr(pm, "is_dsp_active"):
            dsp_on = bool(pm.is_dsp_active())
    except Exception:
        pass
    return rate, dsp_on


@router.get("/delays")
async def get_delay_budgets(request: Request) -> dict:
    """Lightweight Front & Rear delay budget summary (for Signal Flow and Logs & Health)."""
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    features = {f["id"]: f for f in build_manifest(cfg)["features"]}
    dba_available = bool(features.get("dba", {}).get("available"))
    uses_dba = dba_available and cfg.system.node_role == "master" and bool(cfg.dba.enabled)
    rate, dsp_on = _live_front_context(state, cfg)
    return {
        "front": cal.front_delay_budget(cfg, sample_rate=rate, dsp_active=dsp_on, measured=last_test(cfg, state.config_store.path.parent)),
        "rear": cal.rear_delay_budget(cfg) if uses_dba else None,
    }


@router.get("")
async def get_calibration(request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    store = get_store(state)
    features = {f["id"]: f for f in build_manifest(cfg)["features"]}
    dba_available = bool(features.get("dba", {}).get("available"))
    room_eq_available = bool(features.get("room_eq", {}).get("available"))
    marks = store.marks()
    ledger = store.ledger()
    slave_health = state.slave_health.get_status() if hasattr(state, "slave_health") else {}
    aes67_tx = state.aes67_tx.get_status() if hasattr(state, "aes67_tx") else {}
    plan = cal.build_plan(
        cfg,
        marks,
        dba_available=dba_available,
        room_eq_available=room_eq_available,
        slave_health=slave_health,
        aes67_tx=aes67_tx,
        newest_backup_at=_newest_backup_at(state),
        ledger=ledger,
    )
    analysis_snapshot = (marks.get("dba_analysis_applied") or {}).get("snapshot")
    rate, dsp_on = _live_front_context(state, cfg)
    return {
        "ledger": cal.ledger_view(ledger),
        "plan": plan,
        "marks": marks,
        "budget": cal.rear_delay_budget(cfg) if plan["uses_dba"] else None,
        "front_budget": cal.front_delay_budget(cfg, sample_rate=rate, dsp_active=dsp_on, measured=last_test(cfg, state.config_store.path.parent)),
        "dba_alignment": cal.dba_alignment(cfg),
        # The analyzer overwrite warning: True when delay/trim/polarity were changed (live
        # nulled) after the last analysis was applied, so a new analysis would replace them.
        "live_nulled_since_analysis": cal.alignment_changed(analysis_snapshot, cal.dba_alignment(cfg))
        if analysis_snapshot
        else False,
    }


@router.post("/temp")
async def set_temporary(body: TempRequest, request: Request) -> dict:
    """Change a setting for a while. Its normal value is recorded the first time."""
    state = request.app.state
    try:
        value = cal.coerce(body.key, body.value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    spec = cal.LEDGER_KEYS[body.key]
    async with _apply_lock:
        cfg: HydraConfig = state.config_store.get()
        store = get_store(state)
        existing = store.entry(body.key)
        normal = existing["normal"] if existing else cal.normal_for(cfg, body.key)
        if spec.group == "eq":
            if not existing and not cfg.eq.enabled:
                return {"ok": True, "changed": False, "detail": "Room EQ is already off.", "ledger": cal.ledger_view(store.ledger())}
            apply_value = {"enabled": False, "active_preset_id": cfg.eq.active_preset_id}
        else:
            apply_value = value
        # Record first, then apply: if the box stops half-way, the ledger still knows the normal value.
        store.record(body.key, normal=normal, temp=value, step=body.step, label=spec.label)
        if body.key.startswith("dba.") or spec.group == "eq":
            logger.info(
                "ledger: temporary %s requested (step=%s): value=%s normal=%s; before: %s",
                body.key, body.step, apply_value, normal, delay_summary(cfg.dba),
            )
        try:
            await _apply_group(request, spec.group, {body.key: apply_value})
            if body.key.startswith("dba.") or spec.group == "eq":
                logger.info("ledger: temporary %s applied; after: %s", body.key, delay_summary(state.config_store.get().dba))
        except HTTPException as exc:
            logger.warning("ledger: could not apply temporary %s: %s", body.key, exc.detail)
            if not existing:
                store.drop([body.key])
            raise HTTPException(status_code=exc.status_code, detail=f"{spec.label}: {exc.detail}") from exc
        except Exception as exc:
            # The value may be partly applied (saved here, rear node not reached): keep the
            # entry so it is restored later.
            logger.exception("ledger: temporary %s only partly applied; entry kept for restore", body.key)
            return {"ok": False, "error": f"{spec.label}: {exc}", "ledger": cal.ledger_view(store.ledger())}
    return {"ok": True, "changed": True, "ledger": cal.ledger_view(store.ledger())}


@router.post("/manual")
async def add_manual(body: ManualRequest, request: Request) -> dict:
    """Record a physical step only the user can undo (e.g. 'Right main amp input disconnected')."""
    if not body.key.startswith(cal.MANUAL_PREFIX) or len(body.key) <= len(cal.MANUAL_PREFIX):
        raise HTTPException(status_code=422, detail=f"Manual keys start with '{cal.MANUAL_PREFIX}'.")
    store = get_store(request.app.state)
    existing = store.entry(body.key)
    store.record(body.key, normal=None, temp=None, step=body.step, label=body.label, manual=True)
    return {"ok": True, "added": existing is None, "ledger": cal.ledger_view(store.ledger())}


@router.post("/manual/done")
async def manual_done(body: KeysRequest, request: Request) -> dict:
    """The user confirms they undid these physical steps."""
    store = get_store(request.app.state)
    keys = [k for k in (body.keys or []) if k.startswith(cal.MANUAL_PREFIX)]
    store.drop(keys)
    return {"ok": True, "ledger": cal.ledger_view(store.ledger())}


@router.post("/restore")
async def restore(body: KeysRequest, request: Request) -> dict:
    """Put temporary settings back (all of them, or the given keys).

    Groups are restored in a fixed order (rear alignment, Room EQ, volume). A group that fails
    keeps its entries, so it shows up again and can be retried. Manual steps are not touched;
    they are reported so the user can undo them.
    """
    state = request.app.state
    async with _apply_lock:
        store = get_store(state)
        entries = store.ledger()
        if body.keys is not None:
            wanted = set(body.keys)
            entries = [e for e in entries if e["key"] in wanted]
        results: list[dict] = []
        by_group: dict[str, list[dict]] = {}
        for e in entries:
            group = "manual" if e.get("manual") else cal.LEDGER_KEYS.get(e["key"], cal.LedgerKey("", "", "", "unknown")).group
            by_group.setdefault(group, []).append(e)
        for group in cal.RESTORE_ORDER:
            items = by_group.get(group, [])
            if not items:
                continue
            if group == "manual":
                results += [{"key": e["key"], "status": "manual", "label": e.get("label", "")} for e in items]
                continue
            cfg: HydraConfig = state.config_store.get()
            values = {e["key"]: cal.restore_value(cfg, e["key"], e["normal"]) for e in items}
            if group in ("dba", "eq"):
                logger.info("restore: group %s values=%s; before: %s", group, values, delay_summary(cfg.dba))
            try:
                await _apply_group(request, group, values)
                if group in ("dba", "eq"):
                    logger.info("restore: group %s applied; after: %s", group, delay_summary(state.config_store.get().dba))
            except HTTPException as exc:
                logger.warning("restore: group %s failed: %s", group, exc.detail)
                results += [{"key": e["key"], "status": "failed", "error": str(exc.detail)} for e in items]
                continue
            except Exception as exc:
                logger.exception("restore: group %s failed", group)
                results += [{"key": e["key"], "status": "failed", "error": str(exc)} for e in items]
                continue
            store.drop([e["key"] for e in items])
            results += [{"key": e["key"], "status": "restored", "value": cal.describe(e["key"], e["normal"])} for e in items]
        for e in by_group.get("unknown", []):
            results.append({"key": e["key"], "status": "failed", "error": "unknown setting; dismiss it by hand"})
    failed = [r for r in results if r["status"] == "failed"]
    logger.log(
        logging.WARNING if failed else logging.INFO,
        "restore: %s",
        ", ".join(f"{r['key']}={r['status']}" for r in results) or "nothing to restore",
    )
    return {"ok": not failed, "results": results, "ledger": cal.ledger_view(store.ledger())}


@router.post("/commit")
async def commit(body: KeysRequest, request: Request) -> dict:
    """Keep the current values of these settings as the new normal (e.g. accepted analyzer values)."""
    store = get_store(request.app.state)
    keys = [k for k in (body.keys or []) if not k.startswith(cal.MANUAL_PREFIX)]
    logger.info("ledger: keeping current values as the new normal for %s", ", ".join(keys) or "(none)")
    store.drop(keys)
    return {"ok": True, "ledger": cal.ledger_view(store.ledger())}


@router.post("/mark")
async def mark(body: MarkRequest, request: Request) -> dict:
    """Record (or clear) a calibration-plan event such as 'fir_measured'."""
    state = request.app.state
    store = get_store(state)
    logger.info("calibration plan: %s %s requested", "mark" if body.done else "clear", body.event)
    if body.event not in cal.PLAN_EVENTS:
        raise HTTPException(status_code=422, detail=f"Unknown event. Use one of: {', '.join(cal.PLAN_EVENTS)}.")
    if not body.done:
        store.unmark(body.event)
        return {"ok": True}
    cfg: HydraConfig = state.config_store.get()
    if body.event == "fir_measured" and cfg.eq.enabled:
        # Double-EQ guard: a FIR built from a measurement taken through the current Room EQ
        # corrects the room *and* undoes the old EQ.
        raise HTTPException(
            status_code=409,
            detail="Room EQ is on. Measure for a new FIR with Room EQ bypassed, or the new filter is built on top of the old one (double EQ).",
        )
    snapshot = cal.dba_alignment(cfg) if body.event in ("dba_calibrated", "dba_analysis_applied", "fir_measured") else None
    if body.event in ("dba_calibrated", "dba_analysis_applied") and store.ledger():
        pending = [e for e in store.ledger() if e["key"].startswith("dba.")]
        if pending:
            raise HTTPException(
                status_code=409,
                detail="Rear delay, trim or polarity is still temporarily changed. Restore or keep them first.",
            )
    store.mark(body.event, snapshot)
    return {"ok": True, "marks": store.marks()}


# ---------------------------------------------------------------------------- DBA wizard


class DBAAcceptRequest(BaseModel):
    """Analyzer recommendations (``analysis.recommended``) the user accepted, plus the room."""

    rear_delay_ms: float = Field(ge=0.0, le=600.0)
    absorption_trim_db: float = Field(ge=-30.0, le=6.0)
    polarity_inverted: bool = True
    lowpass_hz: float = Field(ge=30.0, le=200.0)
    lowpass_slope: int = 24
    subsonic_hpf_enabled: bool = True
    subsonic_hpf_hz: float = Field(default=22.0, ge=10.0, le=40.0)
    peq_bands: list[dict] = Field(default_factory=list)
    # The analyzer replaces live-nulled delay and trim; the user must say so knowingly.
    confirm_overwrite: bool = False


@router.post("/dba/accept-analysis")
async def accept_dba_analysis(body: DBAAcceptRequest, request: Request) -> dict:
    """Apply analyzer values to the master and the rear node in one step.

    Refuses (409) when the current delay/trim/polarity were changed since the last accepted
    analysis (live nulling), unless ``confirm_overwrite`` is set. On success the temporary rear
    values from the measuring step are committed (the analysis replaces them, so there is
    nothing to restore) and ``dba_analysis_applied`` is recorded.
    """
    state = request.app.state
    async with _apply_lock:
        store = get_store(state)
        cfg: HydraConfig = state.config_store.get()
        logger.info(
            "DBA analysis accept: delay=%.2f ms trim=%.1f dB polarity_inverted=%s lowpass=%.0f Hz hpf=%s/%.0f Hz peq=%d overwrite=%s",
            body.rear_delay_ms,
            body.absorption_trim_db,
            body.polarity_inverted,
            body.lowpass_hz,
            body.subsonic_hpf_enabled,
            body.subsonic_hpf_hz,
            len(body.peq_bands),
            body.confirm_overwrite,
        )
        logger.info("DBA analysis accept: values before: %s", delay_summary(cfg.dba))
        if cfg.system.node_role != "master":
            raise HTTPException(status_code=409, detail="Only the DBA master applies analyzer values.")
        snap = (store.marks().get("dba_analysis_applied") or {}).get("snapshot")
        if snap and cal.alignment_changed(snap, cal.dba_alignment(cfg)) and not body.confirm_overwrite:
            logger.warning("DBA analysis accept refused: delay/trim were live-nulled since the last analysis")
            raise HTTPException(
                status_code=409,
                detail="The rear delay or trim was live-nulled after the last analysis. Applying the analysis replaces those values.",
            )
        merged = cfg.dba.model_dump()
        merged.update(body.model_dump(exclude={"confirm_overwrite"}))
        merged["enabled"] = True
        try:
            dba = classic.DBAConfig(**merged)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        await classic.update_dba_config(classic.DBAConfigUpdateRequest(dba=dba), request)
        cfg = state.config_store.get()
        applied = await classic._apply_dba_master_and_slave(state, cfg)
        store.drop([e["key"] for e in store.ledger() if e["key"].startswith("dba.")])
        store.mark("dba_analysis_applied", cal.dba_alignment(state.config_store.get()))
    slave = applied.get("slave") if isinstance(applied, dict) else None
    warning = ""
    if isinstance(slave, dict) and slave.get("ok") is False:
        logger.warning("DBA analysis accept: rear node did not confirm (%s)", slave.get("error") or "no answer")
        warning = f"Saved here, but the rear node did not confirm ({slave.get('error') or 'no answer'}). It is re-sent when the link recovers."
    elif not cfg.dba.paired_slave_ip:
        warning = "No rear node is paired; the values are saved here only."
    logger.info(
        "DBA analysis accept: applied%s; %s",
        f" (warning: {warning})" if warning else "",
        delay_summary(state.config_store.get().dba),
    )
    return {"ok": True, "warning": warning, "dba": state.config_store.get().dba.model_dump(), "ledger": cal.ledger_view(store.ledger())}
