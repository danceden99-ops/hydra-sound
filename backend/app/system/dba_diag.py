"""DBA / PTP / loopback facts for the log header.

When the rear sub is silent or the two boxes disagree about the time, the questions are always
the same: which clock does each box think it is, what is ptp4l/phc2sys really running with, what
does the master advertise, and who is writing into the ALSA loopback. This gathers those answers
in one place so a normal log download carries them. Everything here is read-only and best effort:
a missing tool or file gives a short note, never an error.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

from app.config import HydraConfig

PTP_CONF_DIRS = (Path("/etc/hydrasound"), Path("/tmp/hydrasound-ptp"))
PROC_ASOUND = Path("/proc/asound")
PROCESS_WORDS = re.compile(
    r"ptp4l|phc2sys|camilladsp|aplay|arecord|aes67|gst-launch|ffmpeg|squeezelite|alsa_cdsp", re.IGNORECASE
)
MAX_FILE_LINES = 40


def _run(cmd: list[str], timeout: float = 3.0) -> list[str]:
    """Output lines of a command, or one note line when it cannot run."""
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return [f"({cmd[0]} not installed)"]
    except Exception as exc:
        return [f"({cmd[0]} failed: {exc})"]
    out = (res.stdout or res.stderr or "").strip().splitlines()
    return out or [f"({cmd[0]} printed nothing, rc={res.returncode})"]


def _read(path: Path, limit: int = MAX_FILE_LINES) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[:limit]
    except OSError as exc:
        return [f"(cannot read {path}: {exc.strerror or exc})"]


def clock_snapshot() -> dict[str, object]:
    """This box's clocks right now. ``tai_minus_utc_s`` is what the kernel believes the offset is."""
    realtime = time.time()
    out: dict[str, object] = {"utc_epoch_s": round(realtime, 3)}
    try:
        out["tai_minus_utc_s"] = round(time.clock_gettime(time.CLOCK_TAI) - realtime)
    except (AttributeError, OSError):
        out["tai_minus_utc_s"] = None
    return out


def measure_peer_clock(ip: str, port: int = 8000, fetch: Callable[[str], bytes] | None = None) -> tuple[float, float]:
    """(peer clock minus ours, round trip), in seconds, from one request (the peer's reading is assumed to be mid-flight)."""
    url = f"http://{ip}:{port}/api/dba/clock"

    def _get(u: str) -> bytes:
        with urllib.request.urlopen(u, timeout=2.0) as resp:
            return resp.read()

    t0 = time.time()
    body = (fetch or _get)(url)
    t1 = time.time()
    return float(json.loads(body)["utc_epoch_s"]) - (t0 + t1) / 2, t1 - t0


def peer_clock_delta(ip: str, port: int = 8000, fetch: Callable[[str], bytes] | None = None) -> str:
    """The same in words, for the log header."""
    try:
        delta, trip = measure_peer_clock(ip, port, fetch)
    except Exception as exc:
        return f"peer {ip}: unreachable ({exc})"
    return f"peer {ip}: clock is {delta:+.3f} s from this box (round trip {trip * 1000:.0f} ms)"


def _processes() -> list[str]:
    lines = _run(["ps", "-eo", "pid,etimes,args"])
    return [ln.strip() for ln in lines if PROCESS_WORDS.search(ln) and "dba_diag" not in ln][:20] or ["(none running)"]


def _ptp_section(cfg: HydraConfig) -> list[str]:
    from app.network.ptp import _find_bin, resolve_ptp_interface, wanted_role

    iface = resolve_ptp_interface(cfg.ptp.interface)
    lines = [f"ptp: enabled={cfg.ptp.enabled} configured_iface={cfg.ptp.interface} resolved_iface={iface} domain={cfg.ptp.domain}"]
    for conf in ("ptp4l-master.conf", "ptp4l-slave.conf"):
        for d in PTP_CONF_DIRS:
            if (d / conf).is_file():
                lines.append(f"{d / conf}:")
                lines += [f"  {ln}" for ln in _read(d / conf)]
                break
    if wanted_role(cfg) == "master":
        lines.append(f"NTP services setting the system clock (expected on the PTP master): {_time_services()}")
    else:
        lines.append(f"NTP services also steering the clock: {_time_services()}")
    pmc = _find_bin("pmc")
    if pmc:
        for table in ("TIME_PROPERTIES_DATA_SET", "TIME_STATUS_NP", "PARENT_DATA_SET", "CURRENT_DATA_SET"):
            lines.append(f"pmc {table}:")
            lines += [f"  {ln.strip()}" for ln in _run([pmc, "-u", "-b", "0", "-d", str(cfg.ptp.domain), f"GET {table}"]) if ln.strip()][:14]
    else:
        lines.append("(pmc not installed)")
    ethtool = _run(["ethtool", "-T", iface])
    lines.append("ethtool -T:")
    lines += [f"  {ln.strip()}" for ln in ethtool if "PTP Hardware Clock" in ln or "hardware-" in ln or "software-" in ln or "not" in ln][:12]
    return lines


def _loopback_section() -> list[str]:
    lines = ["loopback (who writes hw:Loopback,0,N and who reads hw:Loopback,1,N):"]
    base = PROC_ASOUND / "Loopback"
    if not base.is_dir():
        return [*lines, "  (no snd-aloop loopback card)"]
    closed = 0
    for pcm in sorted(base.glob("pcm*")):
        for sub in sorted(pcm.glob("sub*")):
            status = _read(sub / "status", 12)
            if status and status[0].strip() == "closed":
                closed += 1
                continue
            state = next((ln.split(":", 1)[1].strip() for ln in status if ln.startswith("state:")), "?")
            owner = next((ln.strip() for ln in status if ln.startswith("owner_pid")), "")
            lines.append(f"  {pcm.name}/{sub.name}: state={state} {owner}".rstrip())
    lines.append(f"  ({closed} other substreams closed; only open ones are listed)")
    lines += loopback_clock_lines()
    for name in ("/etc/modprobe.d/hydra-aloop.conf", "/etc/asound.conf"):
        path = Path(name)
        if path.is_file():
            lines.append(f"{name}:")
            lines += [f"  {ln}" for ln in _read(path)]
    fuser = _run(["fuser", "-v"] + [str(p) for p in sorted(Path("/dev/snd").glob("pcm*"))], timeout=4.0) if Path("/dev/snd").is_dir() else []
    if fuser:
        lines.append("processes holding /dev/snd/pcm*:")
        lines += [f"  {ln.strip()}" for ln in fuser][:30]
    return lines


def loopback_clock_lines(
    param: Path = Path("/sys/module/snd_aloop/parameters/timer_source"),
    conf: Path = Path("/etc/modprobe.d/hydra-aloop.conf"),
    proc: Path = PROC_ASOUND,
) -> list[str]:
    """What snd-aloop is clocked from right now, against what the modprobe file will use after a reboot."""
    live = ""
    try:
        live = param.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    wanted = ""
    try:
        for ln in conf.read_text(encoding="utf-8").splitlines():
            if "timer_source=" in ln and not ln.lstrip().startswith("#"):
                wanted = ln.split("timer_source=", 1)[1].split()[0].strip()
    except OSError:
        pass

    def card_id(x: str) -> str:
        if x.isdigit():
            try:
                return (proc / f"card{x}" / "id").read_text(encoding="utf-8").strip()
            except OSError:
                return ""
        return x

    live = live.split(",")[0].strip()  # the module parameter prints one entry per loopback instance
    live = "" if live == "(null)" else live
    out = [f"  snd-aloop timer_source now: {live or '(not set: system timer)'} (card {card_id(live) or '?'}); modprobe file: {wanted or '(none)'} (card {card_id(wanted) or '?'})"]
    if wanted and live and card_id(live) == card_id(wanted):
        out.append("  loopback clock: matches the configured card (no reboot needed)")
    elif wanted:
        out.append("  loopback clock: NOT active yet, reboot (or reload snd-aloop) needed for the configured card")
    return out


def _dba_tee_section(cfg: HydraConfig) -> list[str]:
    """DBA Master: the DAC + AES67 copy (ALSA file plugin -> dba_tee_sink.py -> AES67 sender)."""
    from app.audio import camilladsp as cdsp
    from app.renderers.aes67_tx import active_transmitter_status

    if cfg.system.node_role != "master" or not cfg.dba.enabled:
        return ["(not a DBA Master: no tee)"]
    from app.audio.multichannel import dba_feed, enabled

    feed = dba_feed(cfg)
    lines = [f"Multichannel is on: rear feed active={feed['active']}; reason if not: {feed['reason'] or 'none'}"] if enabled(cfg) else []
    lines += [
        (
            f"tee in use: {cdsp.dba_tee_config() is not None}; startup failure: {cdsp.tee_failure or 'none'}; "
            f"runtime failure: {cdsp.tee_runtime_failure or 'none'}"
        ),
        (
            f"sink script: {cdsp.DBA_TEE_SINK} ({'present' if cdsp.DBA_TEE_SINK.exists() else 'MISSING'}); "
            f"socket: {cdsp.DBA_TEE_SOCKET} ({'present' if cdsp.DBA_TEE_SOCKET.exists() else 'absent'})"
        ),
    ]
    st = active_transmitter_status()
    if st is None:
        lines.append("AES67 sender: not running")
    else:
        tee = st.get("tee") or {}
        lines.append(
            f"AES67 sender: running={st.get('running')} source={st.get('source')} packets={st.get('packets_sent')} "
            f"error={st.get('error') or 'none'}"
        )
        if tee:
            lines.append("tee receive: " + ", ".join(f"{k}={v}" for k, v in tee.items()))
    return lines


def _multichannel_senders() -> list[str]:
    from app.audio import camilladsp as cdsp
    from app.renderers.aes67_tx import bus_transmitter_status

    lines = [f"fast AES67 feed failure: {cdsp.mc_tee_failure or 'none'}"]
    for label, st in bus_transmitter_status().items():
        tee = st.get("tee") or {}
        lines.append(f"[{label}] source={st.get('source')} packets={st.get('packets_sent')} error={st.get('error') or 'none'}")
        if tee:
            lines.append("  tee receive: " + ", ".join(f"{k}={v}" for k, v in tee.items()))
    return lines


def _time_services() -> str:
    """NTP services that would steer the clock at the same time as PTP."""
    out = []
    for unit in ("systemd-timesyncd", "chrony", "ntpsec", "ntp"):
        try:
            res = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=3, check=False)
            if res.stdout.strip() == "active":
                out.append(unit)
        except (OSError, subprocess.TimeoutExpired):
            return "unknown"
    return ", ".join(out) or "none"


def _camilla_section() -> list[str]:
    from app.audio.camilladsp import _default_camilla_config_path

    path = _default_camilla_config_path()
    lines = [f"camilladsp config: {path}"]
    for name in (path.name, "camilladsp_in.yml"):
        text = _read(path.parent / name, 400)
        in_devices = False
        picked: list[str] = []
        for ln in text:
            if re.match(r"^devices:", ln):
                in_devices = True
            elif re.match(r"^\S", ln):
                in_devices = False
            if in_devices and re.search(r"device|type|channels|samplerate|format|capture|playback", ln):
                picked.append(ln.rstrip())
        if picked:
            lines.append(f"{name} devices:")
            lines += [f"  {ln}" for ln in picked[:16]]
    lines += _camilla_dba_filters(path)
    return lines


def _camilla_dba_filters(path) -> list[str]:
    """The gain / volume / delay / FIR / DBA filter values CamillaDSP will actually run."""
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        return [f"active filters: unreadable ({exc})"]
    mixers = data.get("mixers") or {}
    out: list[str] = []
    if mixers:
        out.append("active mixers in camilladsp.yml:")
        for mname, mspec in mixers.items():
            for mapping in (mspec or {}).get("mapping") or []:
                srcs = ", ".join(
                    f"ch{s.get('channel')}@{s.get('gain', 0.0)}dB"
                    + ("(inv)" if s.get("inverted") else "")
                    for s in (mapping.get("sources") or [])
                )
                out.append(f"  {mname} -> ch{mapping.get('dest')}: [{srcs}]")
    filters = data.get("filters") or {}
    out.append("active filters in camilladsp.yml (gain / volume / delay / FIR / DBA):")
    found = False
    for name, spec in filters.items():
        ftype = (spec or {}).get("type")
        if str(name).startswith(("dba_", "delay")) or ftype in ("Delay", "Gain", "Volume", "Conv"):
            out.append(f"  {name}: {ftype} {spec.get('parameters')}")
            found = True
    if not found:
        out.append("  (none: no gain/volume/delay/FIR/DBA filters)")
    out.append(f"pipeline steps: {len(data.get('pipeline') or [])}")
    return out


def collect_dba_diagnostics(cfg: HydraConfig, folder: Path | None = None) -> list[str]:
    """Lines for the log header, each starting with ``# ``."""
    lines: list[str] = ["# ===== DBA / PTP diagnostics ====="]
    snap = clock_snapshot()
    lines.append(
        f"# clock: utc_epoch_s={snap['utc_epoch_s']} kernel_tai_minus_utc_s={snap['tai_minus_utc_s']} "
        f"role={cfg.system.node_role} dba_enabled={cfg.dba.enabled}"
    )
    lines.append(f"# front delay budget: {front_delay_summary(cfg, folder)}")
    lines.append(f"# stored DBA delay: {delay_summary(cfg.dba)}")
    lines.append(f"# volume: {volume_summary(cfg)}")
    peer_ip = cfg.dba.paired_slave_ip if cfg.system.node_role == "master" else cfg.dba.paired_master_ip
    if peer_ip:
        lines.append(f"# {peer_clock_delta(peer_ip)}")
    sections: list[tuple[str, Callable[[], list[str]]]] = [
        ("processes", lambda: _processes()),
        ("ptp", lambda: _ptp_section(cfg)),
        ("dba tee", lambda: _dba_tee_section(cfg)),
        ("multichannel aes67", _multichannel_senders),
        ("loopback", _loopback_section),
        ("camilladsp", _camilla_section),
    ]
    for name, fn in sections:
        try:
            body = fn()
        except Exception as exc:  # a diagnostics bug must never break the log download
            body = [f"({name} unavailable: {exc})"]
        lines.append(f"# --- {name} ---")
        lines += [f"#   {ln}" if ln.strip() else "#" for ln in body]
    lines.append("# ================================")
    return lines


def front_delay_summary(cfg: HydraConfig, folder: Path | None = None) -> str:
    """One line with every term of the front delay budget, for logs & diagnostics. ``folder``: where the last Latency Test is kept."""
    try:
        from app.calibration import front_delay_budget
        from app.system.latency_report import last_test

        fb = front_delay_budget(cfg, measured=last_test(cfg, folder) if folder else None)
        parts = [
            f"total={fb['total_ms']:.2f}ms({fb['total_source']})",
            f"mode={fb['latency_mode']}",
            f"dsp={fb['dsp_active']}",
            f"rate={fb['sample_rate']}Hz({fb['rate_source']})",
            f"chunk={fb['chunk_frames']}",
        ]
        for t in fb.get("terms") or []:
            parts.append(f"{t['id']}={t['ms']:.2f}ms({t['source']})")
        if fb.get("eq_left_delay_ms") or fb.get("eq_right_delay_ms"):
            parts.append(f"eq_lr={fb['eq_left_delay_ms']:.2f}/{fb['eq_right_delay_ms']:.2f}ms")
        avr = fb.get("avr")
        if isinstance(avr, dict):
            avr_bits = [f"pat={avr.get('pattern') or '?'}"]
            if avr.get("front_vs_center_ft") is not None:
                avr_bits.append(f"f_vs_c={avr['front_vs_center_ft']:+.1f}ft")
            if avr.get("baseline_lipsync_ms") is not None:
                avr_bits.append(
                    f"lip={avr['baseline_lipsync_ms']}ms({avr.get('baseline_lipsync_mode') or '?'})->{avr.get('suggested_lipsync_ms')}ms"
                )
            parts.append("avr[" + " ".join(avr_bits) + "]")
        warns = fb.get("warnings") or []
        if warns:
            parts.append("warn=" + "; ".join(warns))
        return ", ".join(parts)
    except Exception as exc:  # logging must never break a request or log download
        return f"(front delay summary unavailable: {exc})"


def volume_summary(cfg: HydraConfig) -> str:
    """One line with volume/gain-staging settings for the diagnostic log header."""
    try:
        from app.audio.camilladsp import percent_to_db

        v = cfg.volume
        db = percent_to_db(v.current_volume, v.curve) if v.mode != "disabled" else 0.0
        parts = [
            f"mode={v.mode}",
            f"current={v.current_volume}%({db:.1f}dB)",
            f"max={v.max_volume}%",
            f"muted={v.muted}",
            f"curve={v.curve}",
            f"headroom={cfg.audio.dsp_headroom_db:.1f}dB",
        ]
        if cfg.system.node_role == "slave_dba" or cfg.system.install_profile == "dba_slave":
            parts.append(f"slave_max_trim={cfg.system.dba_slave_max_trim_db:+.1f}dB")
        return ", ".join(parts)
    except Exception as exc:
        return f"(volume summary unavailable: {exc})"


def delay_summary(dba) -> str:
    """One line with every term of the rear delay, for the DBA delay log lines.

    ``rear_delay_ms`` = alignment + front FIR latency, so the two parts show which one moved.
    """
    try:
        rear = float(dba.rear_delay_ms)
        fir = float(dba.front_extra_latency_ms or 0.0)
        return (
            f"rear_delay={rear:.2f}ms (alignment {rear - fir:.2f} + front_fir {fir:.2f}), "
            f"trim={float(dba.absorption_trim_db):.1f}dB, pol_inv={bool(dba.polarity_inverted)}, "
            f"room_length={float(dba.room_length_m):.2f}m, link_offset={float(dba.aes67_link_offset_ms):.2f}ms, "
            f"rear_dac={float(dba.rear_dac_latency_ms):.2f}ms"
        )
    except Exception as exc:  # logging must never break a request
        return f"(delay summary unavailable: {exc})"
