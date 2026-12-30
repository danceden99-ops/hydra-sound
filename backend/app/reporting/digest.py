"""Builds the Weekly Health & Utilization Digest (JSON, plain text, and HTML)."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.config import HydraConfig
from app.reporting.probes import (
    maintenance_reminders,
    probe_flash_wear,
    probe_partitions,
)
from app.system.confidence import load_results

RUN_DIR = Path("/run/hydrasound")
_BENIGN_WARNING_PATTERNS = (
    "mdns unregister",
    "snd_pcm_close",
    "service already stopped",
)


def _deduplicate_warnings(lines: list[str]) -> list[dict[str, Any]]:
    """Group recurring warning/error lines by subsystem + normalized signature."""
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for raw in lines:
        low = raw.lower()
        if any(p in low for p in _BENIGN_WARNING_PATTERNS):
            continue
        ts_match = re.match(r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})", raw)
        ts = ts_match.group(1) if ts_match else "-"
        sub_match = re.search(r"\]\s+([a-zA-Z0-9_.]+):", raw)
        subsystem = sub_match.group(1) if sub_match else "system"
        body = raw.split(":", 3)[-1].strip() if ":" in raw else raw.strip()
        sig = re.sub(r"\b\d+(\.\d+)?\b", "#", body)[:120]
        key = (subsystem, sig)
        if key not in groups:
            groups[key] = {"subsystem": subsystem, "signature": sig, "count": 1, "first": ts, "last": ts}
        else:
            groups[key]["count"] += 1
            groups[key]["last"] = ts
    return sorted(groups.values(), key=lambda g: -g["count"])[:15]


def _dirty_since_backup(config_dir: Path, backup_mtime: float | None) -> bool:
    if backup_mtime is None:
        return True
    for name in ("config.json", "room_plan.json", "measure_settings.json"):
        p = config_dir / name
        if p.is_file() and p.stat().st_mtime > backup_mtime + 1.0:
            return True
    return False


def cache_dir(config_dir: Path) -> Path:
    """Prefer RAM-backed /run/hydrasound on Linux; fall back to config_dir elsewhere."""
    if os.name == "posix" and RUN_DIR.is_dir():
        return RUN_DIR
    return config_dir


def _backup_age_days(config_dir: Path) -> tuple[float | None, str, float | None]:
    bdir = config_dir / "backups"
    if not bdir.is_dir():
        return None, "none", None
    zips = sorted(bdir.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not zips:
        return None, "none", None
    mtime = zips[0].stat().st_mtime
    age = (datetime.now(UTC).timestamp() - mtime) / 86400.0
    return round(age, 1), zips[0].name, mtime


def _disk_free_gb(path: Path) -> float | None:
    try:
        usage = shutil.disk_usage(path)
        return round(usage.free / (1024**3), 1)
    except OSError:
        return None


def _version_mismatches(cfg: HydraConfig, master_version: str) -> list[str]:
    if cfg.cluster.role != "leader" or not master_version:
        return []
    out = []
    for f in cfg.cluster.known_followers:
        fv = (f.git_tag or f.app_version or "").strip()
        if f.status == "online" and fv and fv != master_version:
            out.append(f"{f.name or f.ip}: {fv}")
    return out


def _offline_followers(cfg: HydraConfig) -> list[str]:
    if cfg.cluster.role != "leader":
        return []
    return [f.name or f.ip for f in cfg.cluster.known_followers if f.status != "online"]


def evaluate_status(
    *,
    xruns_total: int,
    undervoltage_events: int,
    thermal_throttle_events: int,
    output_check_stops: int,
    offline_followers: list[str],
    backup_age_days: float | None,
    backup_stale_days: int,
    version_mismatches: list[str],
    updates_available: int,
) -> tuple[str, list[str]]:
    """Deterministic GREEN / YELLOW / RED roll-up per spec section 2.1."""
    reasons: list[str] = []
    status = "GREEN"

    def escalate(level: str, msg: str) -> None:
        nonlocal status
        reasons.append(msg)
        if level == "RED" or (level == "YELLOW" and status == "GREEN"):
            status = level

    if undervoltage_events > 0:
        escalate("RED", f"{undervoltage_events} undervoltage event(s) detected")
    if thermal_throttle_events > 0:
        escalate("RED", f"{thermal_throttle_events} thermal throttle event(s) detected")
    if output_check_stops > 0:
        escalate("RED", f"{output_check_stops} Output Checker safety stop(s)")
    if offline_followers:
        escalate("RED", f"Offline follower(s): {', '.join(offline_followers)}")
    if xruns_total >= 50:
        escalate("RED", f"Sustained XRUN storm ({xruns_total})")
    elif xruns_total >= 5:
        escalate("YELLOW", f"{xruns_total} buffer XRUNs")

    if version_mismatches:
        escalate("YELLOW", f"Version mismatch: {', '.join(version_mismatches)}")
    if backup_age_days is None:
        escalate("YELLOW", "No backup archive found")
    elif backup_age_days > backup_stale_days:
        escalate("YELLOW", f"Backup is {backup_age_days:.1f} days old (limit {backup_stale_days}d)")
    if updates_available > 0:
        escalate("YELLOW", f"{updates_available} update(s) available")

    return status, reasons


def build_digest(
    cfg: HydraConfig,
    *,
    config_dir: Path,
    stats: dict[str, Any],
    master_version: str = "",
    updates_available: int = 0,
    updates_summary: dict[str, Any] | None = None,
    fleet_rows: list[dict[str, Any]] | None = None,
    recent_warnings: list[str] | None = None,
    auto_test_notes: list[str] | None = None,
) -> dict[str, Any]:
    """Build structured JSON + subject + plain-text + HTML digest."""
    total_s = sum(float(v) for v in (stats.get("listening_s_by_source") or {}).values())
    hours = round(total_s / 3600.0, 1)
    xruns_total = int(stats.get("xruns_total") or 0)
    backup_age, backup_file, backup_mtime = _backup_age_days(config_dir)
    dirty_backup = _dirty_since_backup(config_dir, backup_mtime)
    offline = _offline_followers(cfg)
    mismatches = _version_mismatches(cfg, master_version)
    conf_results = list(reversed(load_results(config_dir)))[:8]
    dedup_warnings = _deduplicate_warnings(recent_warnings or [])
    reminders = maintenance_reminders(load_results(config_dir))
    flash_wear = probe_flash_wear()
    partitions = probe_partitions()

    status, reasons = evaluate_status(
        xruns_total=xruns_total,
        undervoltage_events=int(stats.get("undervoltage_events") or 0),
        thermal_throttle_events=int(stats.get("thermal_throttle_events") or 0),
        output_check_stops=int(stats.get("output_check_stops") or 0),
        offline_followers=offline,
        backup_age_days=backup_age,
        backup_stale_days=cfg.reporting.backup_stale_days,
        version_mismatches=mismatches,
        updates_available=updates_available,
    )
    if dirty_backup and backup_age is not None and status == "GREEN":
        status = "YELLOW"
        reasons.append("Config or calibration changed since last backup archive")
    elif dirty_backup and backup_age is not None:
        reasons.append("Config or calibration changed since last backup archive")

    update_word = "update" if updates_available == 1 else "updates"
    subject = (
        f"[Hydra Sound] Weekly Digest: {status} — "
        f"{hours:.1f}h played, {xruns_total} XRUNs, {updates_available} {update_word} available"
    )
    vol_samples = int(stats.get("volume_samples") or 0)
    vol_avg = round(float(stats.get("volume_sum_pct") or 0.0) / vol_samples, 1) if vol_samples else 0.0

    payload: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "period_start": stats.get("period_start"),
        "status": status,
        "reasons": reasons,
        "subject": subject,
        "master_version": master_version or "unknown",
        "hours_played": hours,
        "xruns_total": xruns_total,
        "xruns_by_kind": stats.get("xruns_by_kind") or {},
        "clipped_samples": int(stats.get("clipped_samples") or 0),
        "undervoltage_events": int(stats.get("undervoltage_events") or 0),
        "thermal_throttle_events": int(stats.get("thermal_throttle_events") or 0),
        "output_check_stops": int(stats.get("output_check_stops") or 0),
        "listening_s_by_source": stats.get("listening_s_by_source") or {},
        "listening_s_by_profile": stats.get("listening_s_by_profile") or {},
        "listening_s_by_rate": stats.get("listening_s_by_rate") or {},
        "volume": {
            "avg_pct": vol_avg,
            "peak_pct": int(stats.get("volume_peak_pct") or 0),
            "near_cap_count": int(stats.get("volume_near_cap_count") or 0),
        },
        "backup": {
            "age_days": backup_age,
            "file": backup_file,
            "dirty_since_backup": dirty_backup,
            "stale_limit_days": cfg.reporting.backup_stale_days,
        },
        "disk_free_gb": _disk_free_gb(config_dir),
        "partitions": partitions,
        "flash_wear": flash_wear,
        "updates_available": updates_available,
        "updates_summary": updates_summary or {},
        "fleet": fleet_rows or [],
        "followers": [
            {
                "name": f.name or f.ip,
                "ip": f.ip,
                "status": f.status,
                "version": f.git_tag or f.app_version or "unknown",
            }
            for f in (cfg.cluster.known_followers if cfg.cluster.role == "leader" else [])
        ],
        "confidence_results": conf_results,
        "auto_test_notes": auto_test_notes or [],
        "reminders": reminders,
        "recent_warnings": (recent_warnings or [])[:15],
        "dedup_warnings": dedup_warnings,
        "health_transitions": (stats.get("health_transitions") or [])[-10:],
    }

    text = _render_text(payload)
    body_html = _render_html(payload)
    return {"subject": subject, "payload": payload, "text": text, "html": body_html}


def _fmt_hours_map(data: dict[str, float]) -> list[str]:
    if not data:
        return ["  (none)"]
    return [f"  {k}: {float(v) / 3600.0:.2f} h" for k, v in sorted(data.items(), key=lambda x: -float(x[1]))]


def _render_text(d: dict[str, Any]) -> str:
    lines = [
        d["subject"],
        f"Generated: {d['generated_at']}  |  Master version: {d['master_version']}",
        "",
    ]
    if d["reasons"]:
        lines += ["Status reasons:", *(f"  - {r}" for r in d["reasons"]), ""]
    lines += [
        "=== Audio Integrity & Safety ===",
        f"  XRUNs: {d['xruns_total']} ({d['xruns_by_kind'] or 'none'})",
        f"  Clipped samples: {d['clipped_samples']}",
        f"  Undervoltage events: {d['undervoltage_events']}  |  Thermal throttle: {d['thermal_throttle_events']}",
        f"  Output Checker stops: {d['output_check_stops']}",
        "",
        "=== Utilization ===",
        f"  Total listening: {d['hours_played']:.1f} h",
        "  By source:",
        *_fmt_hours_map(d["listening_s_by_source"]),
        "  By DSP profile:",
        *_fmt_hours_map(d["listening_s_by_profile"]),
        "  By sample rate:",
        *_fmt_hours_map(d["listening_s_by_rate"]),
        f"  Volume: avg {d['volume']['avg_pct']}%, peak {d['volume']['peak_pct']}%, near-cap {d['volume']['near_cap_count']}",
        "",
        "=== Storage & Backup ===",
        f"  Disk free: {d['disk_free_gb']} GB",
        f"  Last backup: {d['backup']['age_days']} days ago ({d['backup']['file']})",
        f"  Updates available: {d['updates_available']}",
    ]
    if d["followers"]:
        lines += ["", "=== Fleet ==="]
        for f in d["followers"]:
            lines.append(f"  {f['name']} ({f['ip']}): {f['status']} | {f['version']}")
    lines += ["", "=== Confidence Tests ==="]
    if d["auto_test_notes"]:
        lines += [f"  [auto] {n}" for n in d["auto_test_notes"]]
    if d["confidence_results"]:
        for r in d["confidence_results"]:
            lines.append(f"  {r.get('when', '-')}  {r.get('test', '-')} ({r.get('follower', '-')}): {r.get('summary', '-')}")
    else:
        lines.append("  No confidence test results recorded yet.")
    if d["dedup_warnings"]:
        lines += ["", "=== Deduplicated Warnings / Errors ==="]
        for g in d["dedup_warnings"]:
            lines.append(f"  [{g['count']}x] {g['subsystem']}: {g['signature']} ({g['first']} .. {g['last']})")
    elif d["recent_warnings"]:
        lines += ["", "=== Warnings / Errors ===", *(f"  {w}" for w in d["recent_warnings"])]
    if d.get("reminders"):
        lines += ["", "=== Maintenance Reminders ===", *(f"  - {r}" for r in d["reminders"])]
    if d.get("flash_wear"):
        lines += ["", f"  Flash wear: {d['flash_wear']}"]
    return "\n".join(lines) + "\n"


def _render_html(d: dict[str, Any]) -> str:
    esc = html.escape
    color = {"GREEN": "#1a7f37", "YELLOW": "#9a6700", "RED": "#cf222e"}.get(d["status"], "#57606a")
    reasons_html = (
        "<ul>" + "".join(f"<li>{esc(r)}</li>" for r in d["reasons"]) + "</ul>"
        if d["reasons"]
        else "<p style='color:#1a7f37;margin:6px 0;'>All monitored thresholds are clean.</p>"
    )
    conf_rows = (
        "".join(
            f"<tr><td>{esc(str(r.get('when', '-')))}</td><td>{esc(str(r.get('test', '-')))}</td>"
            f"<td>{esc(str(r.get('follower', '-')))}</td><td>{esc(str(r.get('summary', '-')))}</td></tr>"
            for r in d["confidence_results"]
        )
        or "<tr><td colspan='4'>No confidence test results yet.</td></tr>"
    )
    fleet_rows = "".join(
        f"<tr><td>{esc(f['name'])}</td><td>{esc(f['ip'])}</td><td>{esc(f['status'])}</td><td>{esc(f['version'])}</td></tr>"
        for f in d["followers"]
    )
    fleet_html = (
        "<h3>Fleet</h3><table><tr><th>Node</th><th>IP</th><th>Status</th><th>Version</th></tr>"
        + fleet_rows
        + "</table>"
        if d["followers"]
        else ""
    )
    warn_html = (
        "<h3>Warnings / Errors</h3><ul>" + "".join(f"<li><code>{esc(w)}</code></li>" for w in d["recent_warnings"]) + "</ul>"
        if d["recent_warnings"]
        else ""
    )
    auto_html = (
        "<p>" + "<br>".join(esc(n) for n in d["auto_test_notes"]) + "</p>"
        if d["auto_test_notes"]
        else ""
    )
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<style>body{font-family:system-ui,-apple-system,sans-serif;color:#1f2328;max-width:760px;margin:20px auto;padding:0 16px}"
        "table{border-collapse:collapse;width:100%;margin:8px 0;font-size:13px}"
        "th,td{border:1px solid #d0d7de;padding:6px 8px;text-align:left}th{background:#f6f8fa}"
        ".tiles{display:flex;flex-wrap:wrap;gap:10px;margin:12px 0}"
        ".tile{border:1px solid #d0d7de;border-radius:8px;padding:10px 14px;min-width:120px;background:#f6f8fa}"
        ".badge{display:inline-block;padding:3px 10px;border-radius:12px;color:#fff;font-weight:700}</style></head><body>"
        f"<h2><span class='badge' style='background:{color}'>{esc(d['status'])}</span> Hydra Sound Weekly Digest</h2>"
        f"<p style='color:#57606a;font-size:13px'>Generated {esc(d['generated_at'])} · Master {esc(d['master_version'])}</p>"
        "<div class='tiles'>"
        f"<div class='tile'><strong>{d['hours_played']:.1f} h</strong><br><small>Listened</small></div>"
        f"<div class='tile'><strong>{d['xruns_total']}</strong><br><small>XRUNs</small></div>"
        f"<div class='tile'><strong>{d['backup']['age_days'] if d['backup']['age_days'] is not None else 'None'} d</strong><br><small>Backup age</small></div>"
        f"<div class='tile'><strong>{d['updates_available']}</strong><br><small>Updates</small></div>"
        f"<div class='tile'><strong>{d['disk_free_gb']} GB</strong><br><small>Disk free</small></div>"
        "</div>"
        f"{reasons_html}"
        "<h3>Audio Integrity &amp; Safety</h3>"
        f"<p>XRUNs: {d['xruns_total']} · Clipped: {d['clipped_samples']} · "
        f"Undervoltage: {d['undervoltage_events']} · Thermal throttle: {d['thermal_throttle_events']} · "
        f"Output Checker stops: {d['output_check_stops']}</p>"
        f"{fleet_html}"
        "<h3>Confidence Tests</h3>"
        f"{auto_html}"
        "<table><tr><th>When</th><th>Test</th><th>Follower</th><th>Result</th></tr>"
        f"{conf_rows}</table>"
        f"{warn_html}"
        "</body></html>"
    )


def save_cached_digest(config_dir: Path, built: dict[str, Any]) -> Path:
    folder = cache_dir(config_dir)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "last_digest.json").write_text(json.dumps(built["payload"], indent=2), encoding="utf-8")
    (folder / "last_digest.txt").write_text(built["text"], encoding="utf-8")
    (folder / "last_digest.html").write_text(built["html"], encoding="utf-8")
    return folder / "last_digest.json"


def load_cached_digest(config_dir: Path) -> dict[str, Any] | None:
    folder = cache_dir(config_dir)
    jpath = folder / "last_digest.json"
    if not jpath.is_file():
        return None
    try:
        return {
            "payload": json.loads(jpath.read_text(encoding="utf-8")),
            "text": (folder / "last_digest.txt").read_text(encoding="utf-8") if (folder / "last_digest.txt").is_file() else "",
            "html": (folder / "last_digest.html").read_text(encoding="utf-8") if (folder / "last_digest.html").is_file() else "",
        }
    except (OSError, ValueError):
        return None
