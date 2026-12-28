"""How this box is set up for the features that span boxes, for the downloaded log.

Web access, line input and LFE, the rear limiter, the equipment-room monitor and the AES67
timing of this box and its followers. Read-only: nothing here touches the audio.
"""

from __future__ import annotations

from collections.abc import Mapping

from app.audio import dac_watch, equipment, interface_watch, interfaces
from app.audio.dba_pipeline import rear_full_level_percent
from app.audio.hotplug import active_output
from app.config import HydraConfig
from app.network import lan_guard


def _access(cfg: HydraConfig) -> list[str]:
    own = ", ".join(str(n) for n in lan_guard.local_networks()) or "unknown"
    return [f"web access: own networks {own}; also allowed: {cfg.network.extra_networks or 'none'}"]


def _line_input(cfg: HydraConfig, renderers: Mapping) -> list[str]:
    uc = cfg.renderers.usb_input
    adapter = renderers.get("usb_input")
    if adapter is None or not adapter.is_enabled(cfg):
        return ["line input: off"]
    if getattr(adapter, "active_routing", False):
        state = (
            f"playing ({adapter.active_mode}, {adapter.active_input_type}, {adapter.active_capture_device}, "
            f"{adapter.active_capture_rate} Hz)"
        )
    else:
        state = "on, not playing"
    device = getattr(adapter, "active_capture_device", "") or (
        cfg.multichannel.device_id if cfg.multichannel.enabled else cfg.audio.device_id
    )
    jack = interfaces.input_jack(device, uc.input_port) if uc.input_port else None
    out = [f"line input: {state}; port {uc.input_port or 'not chosen'}{' (has an LFE channel)' if jack and jack.lfe else ''}"]
    if cfg.multichannel.enabled:
        subs = [f"{b.name} (low-pass {b.lfe_lowpass_hz:.0f} Hz)" for b in cfg.outputs if b.lfe]
        out.append(f"  outputs that play the LFE: {', '.join(subs) if subs else 'none'}")
    return out


def _rear_limiter(cfg: HydraConfig) -> list[str]:
    dba = cfg.dba
    if not (dba.enabled or cfg.system.node_role == "slave_dba"):
        return []
    limiter = f"on at {dba.rear_limiter_db:.1f} dB" if dba.rear_limiter_enabled else "off"
    muted = "; rear sound MUTED" if dba.rear_muted else ""
    line = f"DBA rear limiter: {limiter}; trim {dba.absorption_trim_db:+.1f} dB{muted}"
    full = rear_full_level_percent(dba, cfg.volume.curve)
    return [f"{line}, so a full-scale bass tone reaches full scale from Master volume {full}%"]


def _monitor(cfg: HydraConfig) -> list[str]:
    if not equipment.active(cfg):
        return ["16i16 monitor: off"]
    view = equipment.MONITOR.view()
    mon = cfg.equipment_monitor
    state = "not checked yet" if view["ok"] is None else "ready" if view["ok"] else " ".join(view["problems"])
    restored = f"{view['restores']} (last {view['last_restore']})" if view["restores"] else "none"
    auto = "on" if mon.auto_restore else "off"
    detail = f"  every {mon.interval_s} s at {mon.sample_rate} Hz, auto restore {auto}; restored since start: {restored}"
    return [f"16i16 monitor: {state}", detail, f"  saved levels: {equipment.levels_line(mon.levels) or 'none'}"]


def _interface(cfg: HydraConfig) -> list[str]:
    """The interface this box plays through (Multichannel)."""
    unit = interface_watch.watched(cfg)
    if unit is None:
        return []
    view = interface_watch.WATCH.view(cfg)
    state = "not checked yet" if view["ok"] is None else "ready" if view["ok"] else " ".join(view["problems"])
    restored = f"{view['restores']} (last {view['last_restore']})" if view["restores"] else "none"
    auto = "on" if view["auto_restore"] else "off"
    return [f"{unit[0].name} settings: {state}", f"  every {cfg.interface_watch.interval_s} s, put wrong settings back {auto}; put back since start: {restored}; saved levels: {view['levels'] or 'none'}"]


def _dac(cfg: HydraConfig) -> list[str]:
    info = dac_watch.state(active_output(cfg).device_id)
    return [f"USB DAC: {dac_watch.describe(info)}"] if info is not None else []


def _timing(renderers: Mapping, follower_timings: list[tuple[str, str]]) -> list[str]:
    out = []
    adapter = renderers.get("aes67")
    if adapter is not None and (text := adapter.timing_text()):
        out.append(f"AES67 timing, this box: {text}")
    out += [f"AES67 timing, follower {name}: {text}" for name, text in follower_timings]
    return out or ["AES67 timing: nothing is playing a measured stream right now"]


def setup_lines(
    cfg: HydraConfig,
    *,
    renderers: Mapping,
    follower_timings: list[tuple[str, str]] | None = None,
) -> list[str]:
    """Lines for the log header, each starting with ``# ``."""
    body: list[str] = []
    for name, fn in (
        ("web access", lambda: _access(cfg)),
        ("USB DAC", lambda: _dac(cfg)),
        ("line input", lambda: _line_input(cfg, renderers)),
        ("rear limiter", lambda: _rear_limiter(cfg)),
        ("interface settings", lambda: _interface(cfg)),
        ("16i16 monitor", lambda: _monitor(cfg)),
        ("AES67 timing", lambda: _timing(renderers, follower_timings or [])),
    ):
        try:
            body += fn()
        except Exception as exc:  # a diagnostics bug must never break the log download
            body.append(f"({name} unavailable: {exc})")
    return ["# ===== Setup =====", *(f"#   {ln}" for ln in body), "# ================="]
