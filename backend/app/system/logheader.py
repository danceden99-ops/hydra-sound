"""Diagnostic header placed at the top of a downloaded Hydra Sound log.

A bug report is only useful if it says what was running. The header lists the Hydra
version, host, installed module builds (including the squeezelite build options),
which renderers are enabled with their non-secret settings, and the live renderer
status. Credentials are never included: only an allow-list of sections is expanded.
"""

from __future__ import annotations

import os
import platform
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from app.config import HydraConfig
from app.network.output_status import describe_output
from app.renderers.base import RendererAdapter

OS_RELEASE = Path("/etc/os-release")
SYS_NET_DIR = Path("/sys/class/net")
PROC_ASOUND_CARDS = Path("/proc/asound/cards")

# Renderer sections whose settings are printed in full. Spotify and Qobuz hold
# credentials and are reduced to enabled/disabled; AirPlay/Cast have nothing useful.
_DETAILED_SECTIONS = ("slimproto", "dlna", "vban", "bluetooth", "usb_input")


def _os_name() -> str:
    try:
        for line in OS_RELEASE.read_text(encoding="utf-8").splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return platform.platform()


def _memory_summary() -> str:
    try:
        import psutil

        vm = psutil.virtual_memory()
        return f"{vm.total // (1024 * 1024)}MB total, {vm.available // (1024 * 1024)}MB avail ({vm.percent:.0f}% used)"
    except Exception:
        return "unknown"


def _net_interfaces() -> str:
    try:
        if SYS_NET_DIR.is_dir():
            names = sorted(p.name for p in SYS_NET_DIR.iterdir() if p.name != "lo")
            return ", ".join(names) or "none"
    except OSError:
        pass
    return "unknown"


def _alsa_cards() -> str:
    try:
        if PROC_ASOUND_CARDS.is_file():
            cards = []
            for line in PROC_ASOUND_CARDS.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if stripped and stripped[0].isdigit() and "[" in stripped:
                    cards.append(stripped.split(":", 1)[0].strip())
            return ", ".join(cards) or "none"
    except OSError:
        pass
    return "unknown"


def build_log_header(
    cfg: HydraConfig,
    renderers: Mapping[str, RendererAdapter],
    version_info: Mapping[str, object],
    module_versions: Mapping[str, str],
    slimproto_build_options: list[str] | None = None,
    pi_model: str = "",
    now: datetime | None = None,
    status_screen: str = "",
    screen_state: str = "",
) -> list[str]:
    """Lines (each starting with '# ') describing the system the log came from."""
    stamp = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
    lines = [
        "# ===== Hydra Sound log =====",
        f"# generated: {stamp}",
        "# Hydra: version={} tag={} commit={}".format(
            version_info.get("app_version", "unknown"),
            version_info.get("git_tag") or "-",
            version_info.get("git_commit") or "-",
        ),
        (
            f"# host: {pi_model or platform.node() or 'unknown'} | {_os_name()} | "
            f"{platform.machine()} | python {platform.python_version()}"
        ),
        (
            f"# system: kernel={platform.release()} | cpu_cores={os.cpu_count() or '?'} | "
            f"ram={_memory_summary()}"
        ),
        (
            f"# hardware: role={cfg.system.node_role} | ptp_iface={cfg.ptp.interface} | "
            f"net_ifaces=[{_net_interfaces()}] | audio_dev={cfg.audio.device_id} ({cfg.audio.device_name}) | "
            f"alsa_cards=[{_alsa_cards()}]"
        ),
    ]
    if status_screen:
        lines.append(f"# hdmi status screen: {status_screen}")
    if screen_state:
        lines.append(f"#   screen settings: {screen_state}")
    try:
        from app.audio.alsa import list_audio_devices, list_capture_devices

        pb_devs = list_audio_devices()
        cap_devs = list_capture_devices()
        lines.append("# audio_devices:")
        for d in pb_devs:
            if d.device_type == "usb":
                mixers = list(d.mixers or [])
                if len(mixers) > 12:
                    sample = ", ".join(mixers[:8])
                    mix_txt = f"{len(mixers)} controls (e.g. {sample}, ...)"
                else:
                    mix_txt = repr(mixers)
                lines.append(
                    f"#   playback: {d.id} | {d.name} | type={d.device_type} | mixers={mix_txt}"
                )
        for c in cap_devs:
            lines.append(
                f"#   capture: {c.get('alsa_device')} | {c.get('model_name') or c.get('name')} | "
                f"kind={c.get('input_kind')} | rates={c.get('sample_rates')} | formats={c.get('formats')}"
            )
    except Exception:
        pass
    try:
        from app.audio.focusrite import detect_focusrite_devices

        for fd in detect_focusrite_devices():
            lines.append(
                f"# focusrite: {fd.get('model')} ({fd.get('generation')}) | "
                f"dev={fd.get('alsa_device')} | vid:pid={fd.get('usb_vid')}:{fd.get('usb_pid')} | "
                f"bcd={fd.get('usb_bcd_device') or '-'} | serial={fd.get('usb_serial') or '-'} | "
                f"clock={fd.get('clock_source') or '-'} ({fd.get('sync_status') or '-'}) | "
                f"msd={fd.get('msd_mode')} | needs_fcp={fd.get('needs_fcp')} | "
                f"scarlett2_cli={fd.get('scarlett2_cli_installed')} | fcp={fd.get('fcp_installed')}"
            )
    except Exception:
        pass
    lines.append("# modules:")
    for name, ver in module_versions.items():
        lines.append(f"#   {name}: {ver}")
    if slimproto_build_options:
        lines.append(f"#   squeezelite build options: {' '.join(slimproto_build_options)}")

    lines.append("# renderers:")
    for rid, adapter in renderers.items():
        section = getattr(cfg.renderers, rid, None)
        enabled = adapter.is_enabled(cfg)
        status = f"{adapter.connection_status} ({adapter.connection_detail})"
        lines.append(f"#   {rid}: {'enabled' if enabled else 'disabled'}; status={status}")
        if rid in _DETAILED_SECTIONS and section is not None and enabled:
            for key, value in section.model_dump().items():
                if key != "enabled":
                    lines.append(f"#       {key} = {value!r}")
    lines.append(f"# renderer lock mode: {cfg.renderers.lock_mode}")
    cluster_name = (
        (cfg.cluster.unit_name or "").strip()
        or (cfg.renderers.device_name or "").strip()
        or platform.node()
        or "unknown"
    )
    lines.append(
        f"# cluster: role={cfg.cluster.role} | name={cluster_name} | "
        f"followers={len(cfg.cluster.known_followers)} | profile_links={len(cfg.cluster.profile_links)}"
    )
    if cfg.cluster.role == "leader":
        for f in cfg.cluster.known_followers:
            prof_names = ", ".join(
                p.get("name") or p.get("id", "") for p in (f.available_profiles or [])
            ) or "none"
            lines.append(
                f"#   follower: {f.name or f.ip} ({f.ip}:{f.port}) | status={f.status} | "
                f"version={f.git_tag or f.app_version or 'unknown'} | "
                f"active={f.active_profile_id or '-'} | profiles=[{prof_names}] | {describe_output(f)}"
            )
    lines.append("# ===========================")
    return lines
