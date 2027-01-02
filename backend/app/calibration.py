"""Calibration state: the temporary-settings ledger and the calibration plan.

Calibration wizards change settings for a while and must put them back: rear delay 0 ms, trim
0 dB and normal polarity for the rear-only sweep, Room EQ bypassed while measuring, one fixed
measurement volume, and physical steps only the user can undo (muting the fronts, disconnecting
an amplifier input). The ledger records every such change with its *normal* value and the step
that made it, so the change can be restored even if the user closes the page, reloads it
or the box restarts.

The plan follows ``dba_and_fir_calibration_procedure.md``: (1) DBA with Room EQ bypassed,
(2) measure for the FIR with DBA on and Room EQ bypassed, (3) load the FIR and verify,
(4) save a backup. Stages are derived from the config, live status and a few recorded marks.

This module holds state and pure logic only. Applying a value to the running system is done
by ``app.api.calibration`` through the existing endpoint handlers.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.audio.dba_pipeline import SPEED_OF_SOUND_M_S, compute_rear_dba_delay_ms
from app.config import HydraConfig

logger = logging.getLogger(__name__)

STATE_FILENAME = "calibration.json"
REAR_DELAY_LIMIT_MS = 600.0
# Values closer than this are "the same" when deciding whether DBA alignment changed.
_DELAY_TOL_MS = 0.05
_TRIM_TOL_DB = 0.25


# ---------------------------------------------------------------------------- ledger keys


@dataclass(frozen=True)
class LedgerKey:
    key: str
    label: str
    kind: str  # "bool" | "float" | "int" | "eq_bypass"
    group: str  # what restores it together: "dba" | "eq" | "volume"
    lo: float | None = None
    hi: float | None = None


LEDGER_KEYS: dict[str, LedgerKey] = {
    k.key: k
    for k in (
        LedgerKey("dba.rear_delay_ms", "Rear delay", "float", "dba", 0.0, 600.0),
        LedgerKey("dba.absorption_trim_db", "Rear absorption trim", "float", "dba", -30.0, 6.0),
        LedgerKey("dba.polarity_inverted", "Rear polarity inverted", "bool", "dba"),
        LedgerKey("eq.bypass", "Room EQ bypassed", "eq_bypass", "eq"),
        LedgerKey("volume.current_volume", "Volume", "int", "volume", 0, 100),
    )
}
MANUAL_PREFIX = "manual."
# Restore order: the rear sub's alignment first, then Room EQ, the volume last (so the room is
# back to normal before the level returns to normal).
RESTORE_ORDER = ("dba", "eq", "volume", "manual")

PLAN_EVENTS = ("dba_calibrated", "dba_analysis_applied", "fir_measured", "fir_verified", "backup_saved")



def aes67_receiving(status: object) -> bool:
    """A slave's AES67 receiver reports "connected" while a stream arrives (older builds "RX ...")."""
    text = str(status or "").strip().lower()
    return text == "connected" or "rx" in text.split()

def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def read_value(cfg: HydraConfig, key: str) -> Any:
    """The current value of a ledger key in `cfg`."""
    if key == "eq.bypass":
        return {"enabled": bool(cfg.eq.enabled), "active_preset_id": cfg.eq.active_preset_id}
    if key == "volume.current_volume":
        return int(cfg.volume.current_volume)
    section, field = key.split(".", 1)
    return getattr(getattr(cfg, section), field)


def normal_for(cfg: HydraConfig, key: str) -> Any:
    """The value to record as *normal* before a temporary change.

    The rear delay is stored without the front FIR compensation that v6.8.25 and older added to it
    (``drop_front_fir_compensation``), so an entry made then is still restored to the right value.
    """
    if key == "dba.rear_delay_ms":
        return {
            "alignment_ms": round(cfg.dba.rear_delay_ms - cfg.dba.front_extra_latency_ms, 2),
            "rear_delay_ms": round(cfg.dba.rear_delay_ms, 2),
        }
    return read_value(cfg, key)


def restore_value(cfg: HydraConfig, key: str, normal: Any) -> Any:
    """The value to set when restoring `key` (see normal_for)."""
    if key == "dba.rear_delay_ms" and isinstance(normal, dict):
        return round(max(0.0, min(600.0, float(normal["alignment_ms"]) + cfg.dba.front_extra_latency_ms)), 2)
    return normal


def coerce(key: str, value: Any) -> Any:
    """Validate a temporary value for `key`. Raises ValueError with a readable message."""
    spec = LEDGER_KEYS.get(key)
    if spec is None:
        raise ValueError(f"'{key}' cannot be changed temporarily.")
    if spec.kind == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{spec.label} must be true or false.")
        return value
    if spec.kind == "eq_bypass":
        if value is not True:
            raise ValueError("Room EQ can only be bypassed temporarily (value must be true).")
        return True
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{spec.label} must be a number.") from exc
    if (spec.lo is not None and num < spec.lo) or (spec.hi is not None and num > spec.hi):
        raise ValueError(f"{spec.label} must be between {spec.lo:g} and {spec.hi:g}.")
    return round(num) if spec.kind == "int" else round(num, 2)


def describe(key: str, value: Any) -> str:
    """Short human text for a ledger value."""
    if key == "eq.bypass":
        if isinstance(value, dict):
            return "on" if value.get("enabled") else "off"
        return "bypassed" if value else "on"
    if key == "dba.polarity_inverted":
        return "inverted" if value else "normal"
    if key == "dba.rear_delay_ms":
        if isinstance(value, dict):
            value = value.get("rear_delay_ms", value.get("alignment_ms", 0.0))
        return f"{float(value):.2f} ms"
    if key == "dba.absorption_trim_db":
        return f"{float(value):+.1f} dB"
    if key == "volume.current_volume":
        return f"{int(value)}%"
    return str(value)


# ---------------------------------------------------------------------------- store


class CalibrationStore:
    """Ledger + plan marks, persisted next to config.json. Thread-safe; writes are atomic."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._data = self._load()

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError) as exc:
            logger.warning("calibration state %s unreadable (%s); starting empty", self.path, exc)
            data = {}
        ledger = [e for e in data.get("ledger", []) if isinstance(e, dict) and isinstance(e.get("key"), str)]
        marks = {k: v for k, v in (data.get("marks") or {}).items() if k in PLAN_EVENTS and isinstance(v, dict)}
        if ledger:
            logger.warning(
                "calibration state loaded with %d temporary setting(s) still pending: %s",
                len(ledger),
                ", ".join(e["key"] for e in ledger),
            )
        else:
            logger.info("calibration state loaded: no pending temporary settings, %d plan mark(s)", len(marks))
        return {"ledger": ledger, "marks": marks}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".calibration.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, indent=2)
            os.replace(tmp, self.path)
        except BaseException:
            logger.exception("could not write calibration state %s", self.path)
            Path(tmp).unlink(missing_ok=True)
            raise

    # ---- ledger
    def ledger(self) -> list[dict]:
        with self._lock:
            return [dict(e) for e in self._data["ledger"]]

    def entry(self, key: str) -> dict | None:
        with self._lock:
            return next((dict(e) for e in self._data["ledger"] if e["key"] == key), None)

    def record(self, key: str, *, normal: Any, temp: Any, step: str, label: str, manual: bool = False) -> dict:
        """Add or update an entry. The first recorded *normal* value is kept on later updates."""
        with self._lock:
            existing = next((e for e in self._data["ledger"] if e["key"] == key), None)
            if existing is None:
                existing = {"key": key, "normal": normal, "since": _now()}
                self._data["ledger"].append(existing)
            existing.update({"temp": temp, "step": step, "label": label, "manual": manual, "updated": _now()})
            self._save()
            logger.info(
                "ledger: %s %s -> %s (normal %s, step %r)",
                "manual step" if manual else "temporary",
                key,
                temp,
                existing["normal"],
                step,
            )
            return dict(existing)

    def drop(self, keys: list[str]) -> None:
        with self._lock:
            gone = [e["key"] for e in self._data["ledger"] if e["key"] in set(keys)]
            self._data["ledger"] = [e for e in self._data["ledger"] if e["key"] not in set(keys)]
            self._save()
            if gone:
                logger.info("ledger: cleared %s (%d left)", ", ".join(gone), len(self._data["ledger"]))

    # ---- plan marks
    def marks(self) -> dict:
        with self._lock:
            return {k: dict(v) for k, v in self._data["marks"].items()}

    def mark(self, event: str, snapshot: dict | None = None) -> None:
        if event not in PLAN_EVENTS:
            raise ValueError(f"Unknown calibration event '{event}'.")
        with self._lock:
            self._data["marks"][event] = {"at": _now(), **({"snapshot": snapshot} if snapshot else {})}
            self._save()
            logger.info("calibration plan: marked %s%s", event, f" {snapshot}" if snapshot else "")

    def unmark(self, event: str) -> None:
        with self._lock:
            self._data["marks"].pop(event, None)
            self._save()
            logger.info("calibration plan: cleared %s", event)


def store_for(config_path: Path) -> CalibrationStore:
    return CalibrationStore(Path(config_path).parent / STATE_FILENAME)


def ledger_view(entries: list[dict]) -> list[dict]:
    """Entries with human text, for the UIs and the status feed."""
    out = []
    for e in entries:
        manual = bool(e.get("manual"))
        out.append(
            {
                "key": e["key"],
                "label": e.get("label") or LEDGER_KEYS.get(e["key"], LedgerKey(e["key"], e["key"], "", "")).label,
                "step": e.get("step", ""),
                "since": e.get("since"),
                "manual": manual,
                "normal_text": "" if manual else describe(e["key"], e.get("normal")),
                "temp_text": "" if manual else describe(e["key"], e.get("temp")),
            }
        )
    return out


# ---------------------------------------------------------------------------- DBA alignment


def dba_alignment(cfg: HydraConfig) -> dict:
    """The part of the DBA settings a live null or the analyzer changes.

    ``rear_delay_ms`` also moves when a FIR preset is enabled (its latency is added
    automatically), so the alignment is the delay *without* the front FIR compensation.
    """
    return {
        "delay_ms": round(cfg.dba.rear_delay_ms - cfg.dba.front_extra_latency_ms, 2),
        "trim_db": round(cfg.dba.absorption_trim_db, 2),
        "polarity_inverted": bool(cfg.dba.polarity_inverted),
    }


def alignment_changed(a: dict | None, b: dict | None) -> bool:
    if not a or not b:
        return False
    return (
        abs(float(a.get("delay_ms", 0)) - float(b.get("delay_ms", 0))) > _DELAY_TOL_MS
        or abs(float(a.get("trim_db", 0)) - float(b.get("trim_db", 0))) > _TRIM_TOL_DB
        or bool(a.get("polarity_inverted")) != bool(b.get("polarity_inverted"))
    )


def rear_delay_budget(cfg: HydraConfig) -> dict:
    """compute_rear_dba_delay_ms, term by term, and how far the live value is from it."""
    d = cfg.dba
    transit = d.room_length_m / SPEED_OF_SOUND_M_S * 1000.0
    baseline = compute_rear_dba_delay_ms(
        room_length_m=d.room_length_m,
        front_extra_latency_ms=d.front_extra_latency_ms,
        aes67_link_offset_ms=d.aes67_link_offset_ms,
        rear_dac_latency_ms=d.rear_dac_latency_ms,
    )
    terms = [
        {"id": "transit", "label": f"Sound travel over {d.room_length_m:g} m", "ms": round(transit, 2), "source": "configured"},
        {"id": "front_fir", "label": "Front FIR (already in the rear's audio)", "ms": round(d.front_extra_latency_ms, 2), "source": "automatic"},
        {"id": "link_offset", "label": "AES67 link offset", "ms": -round(d.aes67_link_offset_ms, 2), "source": "configured"},
        {"id": "rear_dac", "label": "Rear DAC latency", "ms": -round(d.rear_dac_latency_ms, 2), "source": "configured"},
    ]
    adjustment = round(d.rear_delay_ms - baseline, 2)
    warnings = []
    if d.rear_delay_ms >= REAR_DELAY_LIMIT_MS - 0.01:
        warnings.append(f"The rear delay is at its {REAR_DELAY_LIMIT_MS:g} ms limit; a longer FIR cannot be compensated.")
    elif baseline > REAR_DELAY_LIMIT_MS * 0.9:
        warnings.append(f"The computed delay is close to the {REAR_DELAY_LIMIT_MS:g} ms limit.")
    if cfg.system.node_role == "master":
        from app.audio.camilladsp import get_effective_max_volume, percent_to_db

        ceiling = percent_to_db(get_effective_max_volume(cfg.volume), cfg.volume.curve) if cfg.volume.mode == "software" else 0.0
        if ceiling + d.absorption_trim_db > 0.0:
            warnings.append(
                f"At full volume the rear can clip on loud bass: trim {d.absorption_trim_db:+.1f} dB with a maximum volume of {ceiling:.1f} dB. "
                "Lower the trim or the maximum volume, and turn the rear subwoofer's own level up instead."
            )
    return {
        "terms": terms,
        "baseline_ms": baseline,
        "adjustment_ms": adjustment,
        "adjustment_label": "Live null / analyzer adjustment",
        "rear_delay_ms": round(d.rear_delay_ms, 2),
        "limit_ms": REAR_DELAY_LIMIT_MS,
        "warnings": warnings,
    }


def front_delay_budget(
    cfg: HydraConfig,
    *,
    sample_rate: int | None = None,
    dsp_active: bool | None = None,
    measured: dict | None = None,
) -> dict:
    """Front L/R delay from line input to line output, term by term, plus optional AVR lip-sync summary.

    ``measured``: the last Latency Test (``latency_report.last_test``). Without one the delay is estimated.
    Every term and the total say where they come from: measured, estimated, calculated or configured.
    """
    from app.audio import latency as cdsp_latency
    from app.audio.avr_reader import FEET_PER_MS
    from app.audio.eq import get_active_eq_fir_latency_ms

    mode = str(getattr(cfg.audio, "latency_mode", "standard") or "standard")
    if mode not in cdsp_latency.LATENCY_MODES:
        mode = "standard"

    if sample_rate and int(sample_rate) > 0:
        rate = int(sample_rate)
        rate_source = "live"
    elif cfg.audio.resample_enabled and cfg.audio.resample_rate > 0:
        rate = int(cfg.audio.resample_rate)
        rate_source = "resample"
    else:
        rate = 48000
        rate_source = "assumed"

    if dsp_active is None:
        dsp_on = bool(
            cfg.eq.enabled
            or cfg.audio.resample_enabled
            or cfg.volume.mode == "software"
            or cfg.dba.enabled
            or cfg.multichannel.enabled
        )
    else:
        dsp_on = bool(dsp_active)

    frames = cdsp_latency.chunk_frames(rate, mode)
    blk_ms = cdsp_latency.block_ms(rate, mode)
    test_ms = (measured or {}).get("ms", {}).get(mode) if dsp_on else None

    preset = cfg.eq.get_active_preset() if cfg.eq.enabled else None
    has_fir = bool(preset and (preset.left_impulse_path or preset.right_impulse_path))
    fir_ms = get_active_eq_fir_latency_ms(cfg.eq)[0] if has_fir else 0.0
    if cfg.multichannel.enabled:  # every output waits for the slowest FIR
        from app.audio.multichannel import INPUTS, routed_bus_ids, slowest_fir_ms

        fir_ms = max(slowest_fir_ms(cfg, routed_bus_ids(cfg, i)) for i in INPUTS)
        has_fir = fir_ms > 0.0

    eq_l_ms = round(float(preset.left_delay_ms or 0.0), 2) if preset else 0.0
    eq_r_ms = round(float(preset.right_delay_ms or 0.0), 2) if preset else 0.0
    eq_delay_ms = max(eq_l_ms, eq_r_ms)

    dsp_ms, card_ms = cdsp_latency.estimate_ms(rate, mode)
    if test_ms is not None:
        same = bool(measured["same_output"])
        name, day = measured["interface"] or "another interface", measured["when"][:10]
        terms: list[dict] = [{"id": "line_in_out", "label": f"Line input to line output, {mode} (Latency Test)", "ms": round(test_ms, 2), "source": "measured" if same else "estimated"}]
        basis = f"Latency Test of {day} with the {name}, {measured['how']}."
        basis += " FIR and Room EQ delays come on top." if same else " Hydra plays through another output now, so this is only an estimate. Run the Latency Test again for a real figure."
    else:
        terms = [
            {"id": "dsp_queue", "label": f"CamillaDSP ({mode}, 3\u00d7{frames} @ {rate} Hz)", "ms": dsp_ms, "source": "estimated"}
            if dsp_on
            else {"id": "dsp_queue", "label": "CamillaDSP bypassed (bit-perfect)", "ms": 0.0, "source": "calculated"},
            {"id": "sound_card", "label": "Sound card, in and out (about)", "ms": card_ms, "source": "estimated"},
        ]
        basis = "Worked out from the latency mode, not measured. It can be several ms off, depending on the sound card. For a real figure run the Latency Test."
    terms.append({"id": "front_fir", "label": "Front FIR filter delay" if has_fir else "Front FIR (off / IIR)", "ms": fir_ms, "source": "calculated"})
    if eq_delay_ms > 0.0:
        terms.append(
            {
                "id": "eq_lr_delay",
                "label": f"Room EQ delay (L {eq_l_ms:.2f} / R {eq_r_ms:.2f} ms)",
                "ms": eq_delay_ms,
                "source": "configured",
            }
        )

    total_ms = round(sum(t["ms"] for t in terms), 2)
    kinds = {t["source"] for t in terms if t["ms"]}
    total_source = "estimated" if "estimated" in kinds else "measured" if kinds == {"measured"} else "measured_plus" if "measured" in kinds else "calculated"
    warnings: list[str] = []
    if mode != "standard" and has_fir:
        warnings.append(
            f"Latency mode is '{mode}' while a FIR preset is active. Use IIR Room EQ for video to avoid dropouts and excess delay."
        )

    avr_summary: dict | None = None
    baseline = getattr(cfg, "avr", None) and cfg.avr.baseline
    if isinstance(baseline, dict):
        base_lip = baseline.get("lipsync_ms")
        base_mode = str(baseline.get("lipsync_mode") or "")
        dists = baseline.get("distances_ft") or {}
        front_vals = [float(dists[k]) for k in ("Front_L", "Front_R") if k in dists]
        center_ft = float(dists["Center"]) if "Center" in dists else None
        front_avg_ft = round(sum(front_vals) / len(front_vals), 1) if front_vals else None
        delta_hydra_ft = round(total_ms * FEET_PER_MS, 1)
        suggested_lip: int | None = None
        if base_lip is not None:
            lip_val = float(base_lip)
            suggested_lip = max(0, round(lip_val - total_ms))
            if total_ms > lip_val:
                warnings.append(
                    f"Hydra's front delay ({total_ms:.1f} ms) exceeds AVR baseline Lip Sync ({lip_val:.0f} ms). Switch to lower latency or disable FIR for video."
                )
        avr_summary = {
            "brand": cfg.avr.brand,
            "pattern": baseline.get("pattern") or cfg.avr.pattern,
            "active_pattern": baseline.get("active_pattern") or "",
            "baseline_lipsync_ms": round(float(base_lip)) if base_lip is not None else None,
            "baseline_lipsync_mode": base_mode,
            "suggested_lipsync_ms": suggested_lip,
            "front_avg_ft": front_avg_ft,
            "center_ft": round(center_ft, 1) if center_ft is not None else None,
            "front_vs_center_ft": round(front_avg_ft - center_ft, 1) if (front_avg_ft is not None and center_ft is not None) else None,
            "delta_hydra_ft": delta_hydra_ft,
        }

    active_profile = None
    profs_cfg = getattr(cfg, "profiles", None)
    if profs_cfg is not None and getattr(profs_cfg, "enabled", False):
        active_id = getattr(profs_cfg, "active_id", None)
        for p in getattr(profs_cfg, "profiles", []) or []:
            if getattr(p, "id", None) == active_id:
                active_profile = getattr(p, "name", None)
                break

    return {
        "dsp_active": dsp_on,
        "latency_mode": mode,
        "profile_name": active_profile,
        "sample_rate": rate,
        "rate_source": rate_source,
        "chunk_frames": frames,
        "block_ms": round(blk_ms, 2),
        "terms": terms,
        "total_ms": total_ms,
        "total_source": total_source,
        "basis": basis,
        "eq_left_delay_ms": eq_l_ms,
        "eq_right_delay_ms": eq_r_ms,
        "avr": avr_summary,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------- plan


def _check(cid: str, label: str, ok: bool | None, detail: str = "") -> dict:
    return {"id": cid, "label": label, "ok": ok, "detail": detail}


def _rear_node_checks(health: dict) -> list[dict]:
    """The rear node's three link requirements, each with its current state and what to do.

    ``ok`` is None (shown as a dash) when it cannot be known because the node is not answering.
    """
    online = bool(health.get("online"))
    lock = str(health.get("ptp_lock_state") or "").upper()
    locked = lock == "SLAVE_LOCKED"
    receiving = aes67_receiving(health.get("aes67_status"))
    ptp_help = f"Now {lock or 'unknown'}. Wait a minute or two; software PTP can take longer. If it stays, reboot the rear node."
    audio_help = "No audio is arriving. Play music on this box, leave it playing, then press Check again."
    return [
        _check("slave_online", "Rear node is online", online, "" if online else "Not answering. Check its power and network cable."),
        _check("slave_ptp", "Rear node clock is locked (PTP)", locked if online else None, "" if locked or not online else ptp_help),
        _check("slave_audio", "Rear node is receiving audio", receiving if online else None, "" if receiving or not online else audio_help),
    ]


def _fir_preset(cfg: HydraConfig):
    for p in cfg.eq.presets:
        if p.id == cfg.eq.active_preset_id:
            return p if (p.left_impulse_path or p.right_impulse_path) else None
    return None


def _later(a: str | None, b: str | None) -> bool:
    """True if timestamp a is after b (missing counts as never)."""
    return bool(a) and (not b or a > b)


def build_plan(
    cfg: HydraConfig,
    marks: dict,
    *,
    dba_available: bool,
    room_eq_available: bool,
    slave_health: dict | None = None,
    aes67_tx: dict | None = None,
    newest_backup_at: str | None = None,
    ledger: list[dict] | None = None,
) -> dict:
    """The four calibration stages, each with status, checks and a reason."""
    slave_health = slave_health or {}
    aes67_tx = aes67_tx or {}
    ledger = ledger or []
    at = {k: (marks.get(k) or {}).get("at") for k in PLAN_EVENTS}
    uses_dba = dba_available and cfg.system.node_role == "master"
    several = uses_dba and cfg.multichannel.enabled and any(b.crossover_role == "subwoofer" for b in cfg.outputs)
    eq_bypassed = not cfg.eq.enabled
    align_now = dba_alignment(cfg)
    stages: list[dict] = []

    link_checks = [
        _check("role", "This box is the DBA master", cfg.system.node_role == "master"),
        _check("paired", "A rear node is paired", bool(cfg.dba.paired_slave_ip), cfg.dba.paired_slave_ip),
        *_rear_node_checks(slave_health),
        _check("tx", "AES67 sending to the rear node", bool(aes67_tx.get("running")), f"{aes67_tx.get('packets_sent', 0)} packets"),
    ]

    # 1 -- DBA
    if not uses_dba:
        stages.append(
            {
                "id": "dba",
                "title": "Calibrate the rear DBA",
                "status": "skipped",
                "reason": "No rear DBA on this box (set the role to Master in Network & sync to use one)." if dba_available else "Not available in this install profile.",
                "checks": [],
            }
        )
        dba_done_at = None
    else:
        changed = alignment_changed((marks.get("dba_calibrated") or {}).get("snapshot"), align_now)
        done = bool(at["dba_calibrated"]) and cfg.dba.enabled
        stages.append(
            {
                "id": "dba",
                "title": "Tune the subwoofers and the rear DBA" if several else "Calibrate the rear DBA",
                "microphone": several,
                "subtitle": "Room EQ bypassed",
                "status": "done" if done else "todo",
                "reason": (
                    "Delay, trim or polarity changed since this stage was marked done." if done and changed else ""
                ),
                "checks": [*link_checks, _check("eq_bypassed", "Room EQ bypassed while calibrating", eq_bypassed if not done else None)],
                "done_at": at["dba_calibrated"],
            }
        )
        dba_done_at = at["dba_calibrated"]

    # 2 -- measure for the FIR
    measured_snapshot = (marks.get("fir_measured") or {}).get("snapshot")
    stale_2 = False
    reason_2 = ""
    if uses_dba and at["fir_measured"] and (
        _later(dba_done_at, at["fir_measured"]) or alignment_changed(measured_snapshot, align_now)
    ):
        stale_2 = True
        reason_2 = "The DBA changed after this measurement; the FIR was built on the old bass response."
    checks_2 = [_check("eq_bypassed", "Room EQ bypassed (no double-EQ)", eq_bypassed)]
    if uses_dba:
        checks_2 = [
            _check("dba_done", "DBA calibrated", stages[0]["status"] == "done"),
            _check("dba_on", "DBA on", bool(cfg.dba.enabled)),
            link_checks[2],
            *checks_2,
        ]
    if not room_eq_available:
        status_2, reason_2 = "skipped", "Room EQ is not available in this install profile."
    else:
        status_2 = "out_of_date" if stale_2 else ("done" if at["fir_measured"] else "todo")
    stages.append(
        {
            "id": "measure",
            "title": "Measure for the FIR",
            "subtitle": "DBA on, Room EQ bypassed" if uses_dba else "Room EQ bypassed",
            "status": status_2,
            "reason": reason_2,
            "checks": checks_2 if room_eq_available else [],
            "done_at": at["fir_measured"],
        }
    )

    # 3 -- load the FIR and verify
    fir = _fir_preset(cfg)
    checks_3 = [
        _check("fir_preset", "A FIR preset is selected", fir is not None, fir.name if fir else ""),
        _check("eq_on", "Room EQ on", bool(cfg.eq.enabled)),
    ]
    if not room_eq_available:
        status_3, reason_3 = "skipped", "Room EQ is not available in this install profile."
    elif at["fir_verified"] and _later(at["fir_measured"], at["fir_verified"]):
        status_3, reason_3 = "out_of_date", "A new measurement was taken after this verification."
    elif at["fir_verified"] and stale_2:
        status_3, reason_3 = "out_of_date", "The FIR was built before the DBA last changed."
    elif at["fir_verified"] and fir is None:
        status_3, reason_3 = "out_of_date", "No FIR preset is selected any more."
    else:
        status_3, reason_3 = ("done" if at["fir_verified"] else "todo"), ""
    stages.append(
        {
            "id": "fir",
            "title": "Load the FIR and verify",
            "subtitle": "DBA on + FIR on" if uses_dba else "FIR on",
            "status": status_3,
            "reason": reason_3,
            "checks": checks_3 if room_eq_available else [],
            "done_at": at["fir_verified"],
        }
    )

    # 4 -- backup
    last_change = max((t for t in (at["dba_calibrated"], at["fir_measured"], at["fir_verified"]) if t), default=None)
    backup_at = max((t for t in (newest_backup_at, at["backup_saved"]) if t), default=None)
    temp_left = [e for e in ledger]
    if last_change is None:
        status_4, reason_4 = "todo", "Save a backup once a stage above is done."
    elif backup_at and backup_at >= last_change:
        status_4, reason_4 = "done", ""
    else:
        status_4, reason_4 = ("out_of_date" if backup_at else "todo"), "No backup since the last calibration change."
    stages.append(
        {
            "id": "backup",
            "title": "Save a backup",
            "status": status_4,
            "reason": reason_4,
            "checks": [_check("restored", "Nothing is left temporarily changed", not temp_left, f"{len(temp_left)} item(s)" if temp_left else "")],
            "done_at": backup_at,
        }
    )

    current = next((s["id"] for s in stages if s["status"] in ("todo", "out_of_date")), None)
    return {"stages": stages, "current": current, "uses_dba": uses_dba}
