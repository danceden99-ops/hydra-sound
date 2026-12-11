"""Overall health grading (green / yellow / red) and event logging with snapshots."""

from __future__ import annotations

import logging
import time
from typing import Callable, Dict, List, Optional

import psutil

logger = logging.getLogger("app.health")

LEVELS = {"green": 0, "yellow": 1, "red": 2}

# Thresholds
XRUN_RED_WINDOW_S = 60  # an XRUN in the last minute is an active problem
XRUN_YELLOW_WINDOW_S = 600  # within 10 minutes: degraded, then back to green
DSP_LOAD_YELLOW = 50.0
DSP_LOAD_RED = 80.0
TEMP_YELLOW_C = 75.0
TEMP_RED_C = 82.0  # Pi 5 firmware starts throttling around 85 °C
SNAPSHOT_MIN_INTERVAL_S = 30.0


def _issue(key: str, readout: str, level: str, message: str) -> Dict[str, str]:
    return {"key": key, "readout": readout, "level": level, "message": message}


def evaluate_health(
    audio_health: Dict[str, object],
    system: Dict[str, object],
    renderers: Optional[Dict[str, dict]] = None,
    hardware_volume_error: Optional[str] = None,
    now: Optional[float] = None,
    loopback_fallback: bool = False,
) -> Dict[str, object]:
    """Grade every readout; overall level is the worst one."""
    now = time.time() if now is None else now
    issues: List[Dict[str, str]] = []

    # XRUNs: red while recent, yellow for a while afterwards, then green again.
    x = audio_health.get("xruns") or {}
    last_at = x.get("last_at")
    if isinstance(last_at, (int, float)):
        age = now - last_at
        src = x.get("last_source") or "audio"
        if age < XRUN_RED_WINDOW_S:
            issues.append(_issue("xrun", "xrun", "red", f"Audio dropout (XRUN) from {src} {int(age)}s ago"))
        elif age < XRUN_YELLOW_WINDOW_S:
            issues.append(
                _issue("xrun", "xrun", "yellow", f"Audio dropout (XRUN) from {src} {int(age // 60)} min ago")
            )

    # CamillaDSP processing load and clipping.
    cam = audio_health.get("camilladsp") or {}
    load = cam.get("processing_load")
    if isinstance(load, (int, float)):
        if load >= DSP_LOAD_RED:
            issues.append(_issue("dsp_load", "dsp", "red", f"CamillaDSP load {load:.1f}%"))
        elif load >= DSP_LOAD_YELLOW:
            issues.append(_issue("dsp_load", "dsp", "yellow", f"CamillaDSP load {load:.1f}%"))
    clipped = cam.get("clipped_samples")
    if isinstance(clipped, int) and clipped > 0:
        issues.append(_issue("dsp_clipping", "dsp", "yellow", f"CamillaDSP clipped {clipped} samples"))

    # Pi power / thermal flags.
    t = audio_health.get("throttled") or {}
    if t.get("available"):
        now_flags = [
            n.replace("_now", "").replace("_", " ")
            for n in ("undervoltage_now", "freq_capped_now", "throttled_now", "soft_temp_limit_now")
            if t.get(n)
        ]
        past_flags = [
            n.replace("_occurred", "").replace("_", " ")
            for n in (
                "undervoltage_occurred",
                "freq_capped_occurred",
                "throttled_occurred",
                "soft_temp_limit_occurred",
            )
            if t.get(n)
        ]
        if now_flags:
            issues.append(_issue("power", "power", "red", "Active now: " + ", ".join(now_flags)))
        elif past_flags:
            issues.append(_issue("power", "power", "yellow", "Since boot: " + ", ".join(past_flags)))

    # SoC temperature.
    temp = system.get("temperature_c")
    if isinstance(temp, (int, float)):
        if temp >= TEMP_RED_C:
            issues.append(_issue("temperature", "temp", "red", f"SoC temperature {temp:.1f} °C"))
        elif temp >= TEMP_YELLOW_C:
            issues.append(_issue("temperature", "temp", "yellow", f"SoC temperature {temp:.1f} °C"))

    # Renderer and hardware-volume errors.
    for rid, info in (renderers or {}).items():
        if info.get("enabled") and info.get("status") == "error":
            issues.append(
                _issue(f"renderer:{rid}", "system", "yellow", f"{info.get('display_name', rid)}: {info.get('detail', '')}")
            )
    if hardware_volume_error:
        issues.append(_issue("hw_volume", "system", "yellow", f"Hardware volume: {hardware_volume_error}"))
    if loopback_fallback:
        issues.append(
            _issue(
                "dsp_loopback",
                "dsp",
                "yellow",
                "DSP is running via the ALSA Loopback fallback (alsa_cdsp plugin missing): "
                "streams may be resampled by ALSA before CamillaDSP. "
                "Re-run scripts/modules/update_camilladsp.sh",
            )
        )

    level = "green"
    for i in issues:
        if LEVELS[i["level"]] > LEVELS[level]:
            level = i["level"]
    return {"level": level, "issues": issues}


def _top_processes(limit: int = 8) -> List[str]:
    procs = []
    for p in psutil.process_iter(["pid", "name"]):
        try:
            p.cpu_percent(None)
            procs.append(p)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    time.sleep(0.5)
    rows = []
    for p in procs:
        try:
            cpu = p.cpu_percent(None)
            mem = p.memory_info().rss / 1_048_576
            if mem == 0 and cpu < 0.5:
                continue  # idle kernel thread
            try:
                import os

                pol = os.sched_getscheduler(p.pid)
                sched = {0: "OTHER", 1: "FIFO", 2: "RR", 3: "BATCH", 5: "IDLE"}.get(pol, str(pol))
                if pol in (1, 2):
                    sched += f"/{os.sched_getparam(p.pid).sched_priority}"
            except Exception:
                sched = "?"
            rows.append((cpu, f"{p.info['name']}[{p.pid}] cpu={cpu:.1f}% rss={mem:.0f}MB sched={sched}", mem))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    rows.sort(key=lambda r: (r[0], r[2]), reverse=True)
    return [r[1] for r in rows[:limit]]


def build_snapshot(context: Dict[str, object]) -> List[str]:
    """Readable lines describing what was running when the event fired."""
    lines: List[str] = []
    stream = context.get("stream") or {}
    lines.append(
        "stream: source={src} state={st} in={ib}bit/{ir}Hz {ifmt} out={ob}bit/{orr}Hz {ofmt}".format(
            src=stream.get("active_source") or "none",
            st=stream.get("state"),
            ib=stream.get("incoming_bit_depth"),
            ir=stream.get("incoming_rate"),
            ifmt=stream.get("incoming_format") or "",
            ob=stream.get("outgoing_bit_depth"),
            orr=stream.get("outgoing_rate"),
            ofmt=stream.get("outgoing_format") or "",
        )
    )
    p = context.get("pipeline") or {}
    lines.append(
        "pipeline: dsp={dsp} device={dev} ({name}) volume={vm} resample={rs} eq={eq}".format(
            dsp=p.get("dsp_active"),
            dev=p.get("device_id"),
            name=p.get("device_name"),
            vm=p.get("volume_mode"),
            rs=p.get("resample"),
            eq=p.get("eq_active"),
        )
    )
    ah = context.get("audio_health") or {}
    cam = ah.get("camilladsp") or {}
    lines.append(
        f"camilladsp: state={cam.get('state')} load={cam.get('processing_load')} clipped={cam.get('clipped_samples')}"
    )
    x = ah.get("xruns") or {}
    lines.append(f"xruns: total={x.get('total')} by_source={x.get('by_source')}")
    sysm = context.get("system") or {}
    t = ah.get("throttled") or {}
    lines.append(
        f"system: mem={sysm.get('memory_percent')}% "
        f"temp={sysm.get('temperature_c')}C throttled={t.get('raw', 'n/a')} "
        f"load_avg={tuple(round(v, 2) for v in psutil.getloadavg())}"
    )
    rend = context.get("renderers") or {}
    lines.append(
        "renderers: "
        + ", ".join(f"{rid}={info.get('status')}" for rid, info in rend.items() if info.get("enabled"))
    )
    try:
        lines.append("top processes:")
        lines.extend("  " + row for row in _top_processes())
    except Exception as exc:
        lines.append(f"top processes unavailable: {exc}")
    return lines


class HealthMonitor:
    """Logs yellow/red health events (with a snapshot) to the program log when it is enabled."""

    def __init__(self, is_log_enabled: Callable[[], bool]) -> None:
        self._is_log_enabled = is_log_enabled
        self._prev_level = "green"
        self._prev_issues: Dict[str, str] = {}
        self._last_xrun_total = 0
        self._last_snapshot_at = 0.0
        self._event_seq = 0

    def process(self, report: Dict[str, object], context: Dict[str, object]) -> Optional[int]:
        """Compare with the previous tick; return the event number if one was logged.

        Runs in a worker thread (the snapshot samples CPU for 0.5 s).
        """
        level: str = report["level"]  # type: ignore[assignment]
        issues = {i["key"]: i for i in report["issues"]}  # type: ignore[index]
        xruns = ((context.get("audio_health") or {}).get("xruns") or {}).get("total", 0) or 0

        new_or_worse = [
            i
            for k, i in issues.items()
            if LEVELS[i["level"]] > LEVELS.get(self._prev_issues.get(k, "green"), 0)
        ]
        new_xruns = xruns - self._last_xrun_total if xruns >= self._last_xrun_total else xruns
        prev_level = self._prev_level

        self._prev_level = level
        self._prev_issues = {k: i["level"] for k, i in issues.items()}
        self._last_xrun_total = xruns

        if not self._is_log_enabled():
            return None

        if level == "green" and prev_level != "green":
            logger.info("[health] Recovered: all readouts healthy (was %s).", prev_level.upper())
            return None

        if not new_or_worse and new_xruns <= 0:
            return None
        if level == "green":
            return None

        self._event_seq += 1
        seq = self._event_seq
        log = logger.error if level == "red" else logger.warning
        summary = "; ".join(f"{i['level'].upper()}: {i['message']}" for i in report["issues"])  # type: ignore[index]
        extra = f" (+{new_xruns} new XRUNs)" if new_xruns > 0 else ""
        log("[health#%d] Status %s%s — %s", seq, level.upper(), extra, summary)

        now = time.monotonic()
        if now - self._last_snapshot_at < SNAPSHOT_MIN_INTERVAL_S and LEVELS[level] <= LEVELS[prev_level]:
            log("[health#%d] (snapshot skipped; last one under %ds ago)", seq, int(SNAPSHOT_MIN_INTERVAL_S))
            return seq
        self._last_snapshot_at = now
        for line in build_snapshot(context):
            log("[health#%d] %s", seq, line)
        return seq
