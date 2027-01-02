"""Latency facts for the downloaded log: the last measured test, the live DAC and every output delay.

Read-only: nothing here touches the audio.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

from app.config import HydraConfig
from app.system.dac_status import card_dir

logger = logging.getLogger(__name__)

RESULTS_FILE = "latency_results.json"


def save_results(folder: Path, *, version: str, interface: str, baseline_ms: float, results: list[dict], how: str = "in plain stereo at 48 kHz") -> None:
    """Keep the last Latency Test, so it survives a restart and a log that has moved on."""
    data = {
        "when": datetime.now().astimezone().isoformat(timespec="seconds"),
        "version": version,
        "interface": interface,
        "baseline_ms": baseline_ms,
        "how": how,
        "results": [{k: r.get(k) for k in ("mode", "ok", "ms", "feet", "plus_minus_ms", "note", "error")} for r in results],
    }
    try:
        (folder / RESULTS_FILE).write_text(json.dumps(data, indent=1), encoding="utf-8")
    except OSError as exc:
        logger.warning("Latency test: the results could not be saved: %s", exc)


def last_test(cfg: HydraConfig, folder: Path) -> dict | None:
    """The saved Latency Test for the delay budget: {when, version, interface, ms: {mode: ms}, same_output}.

    ``same_output``: it was done with the interface that Hydra plays through now. Only then is it a measurement
    of the present box; otherwise it is the best estimate there is.
    """
    try:
        data = json.loads((folder / RESULTS_FILE).read_text(encoding="utf-8"))
        ms = {str(r["mode"]): float(r["ms"]) for r in data.get("results") or [] if r.get("ok") and r.get("ms")}
        interface = str(data.get("interface") or "")
        when, version = str(data.get("when") or ""), str(data.get("version") or "")
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    if not ms:
        return None
    from app.audio import interfaces

    out = cfg.multichannel if cfg.multichannel.enabled else cfg.audio
    present = interfaces.identify(out.device_id)
    return {"when": when, "version": version, "interface": interface, "ms": ms, "how": str(data.get("how") or "in plain stereo at 48 kHz"), "same_output": bool(interface) and interface in (present.name if present else "", out.device_name)}


def _measured(folder: Path) -> list[str]:
    path = folder / RESULTS_FILE
    if not path.is_file():
        return ["measured: no Latency Test saved on this unit"]
    data = json.loads(path.read_text(encoding="utf-8"))
    out = [
        (
            f"measured (Latency Test, {data.get('when')}, Hydra {data.get('version') or '?'}, {data.get('interface')}; "
            f"{data.get('how') or 'in plain stereo at 48 kHz'}):"
        )
    ]
    for r in data.get("results") or []:
        if r.get("ok"):
            note = f" ({r['note']})" if r.get("note") else ""
            out.append(f"  {r['mode']}: {r['ms']:.2f} ms = {r.get('feet')} ft, +/- {r.get('plus_minus_ms')} ms{note}")
        else:
            out.append(f"  {r.get('mode')}: no result ({r.get('error')})")
    return out


def _live_dac(label: str, device_id: str) -> str:
    base = card_dir(device_id)
    if base is None:
        return f"{label} {device_id}: not connected or cannot be read"
    text = (base / "hw_params").read_text(encoding="utf-8").strip()
    hw = dict(line.split(":", 1) for line in text.splitlines() if ":" in line)
    if "rate" not in hw:
        return f"{label} {device_id}: not playing at the moment of this download"
    rate = int(hw["rate"].split()[0])
    period, buffer = int(hw.get("period_size", "0")), int(hw.get("buffer_size", "0"))
    return (
        f"{label} {device_id}: {rate} Hz {hw.get('format', '?').strip()} {hw.get('channels', '?').strip()} ch, "
        f"period {period} frames ({period / rate * 1000:.1f} ms), buffer {buffer} frames ({buffer / rate * 1000:.1f} ms)"
    )


def _delays(cfg: HydraConfig) -> list[str]:
    multi = cfg.multichannel.enabled
    presets = {p.id: p for p in cfg.eq_presets}
    out = [f"output delays (latency mode {cfg.audio.latency_mode}):"]
    for bus in cfg.outputs if multi else cfg.outputs[:1]:
        preset = presets.get(bus.eq_preset_id) if bus.eq_enabled else None
        eq = (
            f"Room EQ delay L {preset.left_delay_ms:.2f} / R {preset.right_delay_ms:.2f} ms"
            if preset
            else "no Room EQ delay"
        )
        own = f"output delay {bus.delay_ms:.2f} ms ({bus.transport}{', muted' if bus.muted else ''}), " if multi else ""
        out.append(f"  {bus.name}: {own}{eq}")
    if cfg.dba.enabled:
        out.append(f"  DBA rear: {cfg.dba.rear_delay_ms:.2f} ms")
    return out


def latency_lines(cfg: HydraConfig, folder: Path) -> list[str]:
    """Lines for the log header, each starting with ``# ``."""
    device = cfg.multichannel.device_id if cfg.multichannel.enabled else cfg.audio.device_id
    body: list[str] = []
    for name, fn in (
        ("measured", lambda: _measured(folder)),
        ("live output", lambda: [_live_dac("live output", device)]),
        ("delays", lambda: _delays(cfg)),
    ):
        try:
            body += fn()
        except Exception as exc:  # a diagnostics bug must never break the log download
            body.append(f"({name} unavailable: {exc})")
    return ["# ===== Latency =====", *(f"#   {ln}" for ln in body), "# ==================="]
