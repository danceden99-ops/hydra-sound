"""IEEE 1588v2 Precision Time Protocol (linuxptp) & ethtool -T hardware probe."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from app.config import PTPConfig, is_sub_receiver
from app.system import time_sync

logger = logging.getLogger(__name__)

PTP_CONFIG_DIR = Path(
    os.environ.get("HYDRA_PTP_DIR", "/etc/hydrasound")
)


def resolve_ptp_interface(preferred: str = "eth0") -> str:
    """Return ``preferred`` if present, else the first wired interface (e.g. ``end0``)."""
    net_dir = Path("/sys/class/net")
    try:
        if not net_dir.is_dir():
            return preferred
        if (net_dir / preferred).exists():
            return preferred
        wired = sorted(
            p.name
            for p in net_dir.iterdir()
            if p.name != "lo" and not p.name.startswith("wl")
        )
        if wired:
            return wired[0]
    except OSError:
        pass
    return preferred


def _find_bin(name: str) -> str | None:
    """Locate a system binary even when /usr/sbin or /sbin is omitted from PATH."""
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/usr/sbin", "/sbin", "/usr/local/sbin"):
        candidate = Path(prefix) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


PHC_STEP_S = 0.1


def phc2sys_command(binary: str, role: str, iface: str) -> list[str]:
    """phc2sys between the system clock and the NIC clock.

    PTP time is TAI. ptp4l advertises a 37 s UTC offset, and a slave subtracts it when it sets its system
    clock, so the master's NIC clock must hold TAI (UTC + 37) or the slave ends up 37 s behind.

    Without ``-S``, phc2sys sets the clock once and after that only speeds it up or slows it down (6.4 % at
    most on a Raspberry Pi 5). A Raspberry Pi has no battery clock: it starts with an old time until NTP
    corrects it, and the NIC clock, and with it every rear box, then stayed behind for hours.
    """
    ends = ["-s", "CLOCK_REALTIME", "-c", iface, "-O", "37"] if role == "master" else ["-s", iface, "-c", "CLOCK_REALTIME", "-O", "-37"]
    return [binary, *ends, "-S", f"{PHC_STEP_S:g}", "-w", "-m"]


@dataclass(frozen=True)
class PTPCapabilities:
    interface: str
    has_hw_tx: bool = False
    has_hw_rx: bool = False
    has_hw_raw_clock: bool = False
    phc_index: int | None = None
    phc_device: str = ""
    eee_disabled: bool | None = None
    hw_ptp_ready: bool = False
    error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class PTPStatus:
    running: bool = False
    role: str = "standalone"
    lock_state: str = "UNLOCKED"  # UNLOCKED | ACQUIRING | MASTER_GM | SLAVE_LOCKED | FALLBACK
    gm_id: str = ""
    local_clock_id: str = ""
    offset_ns: float | None = None
    mean_path_delay_ns: float | None = None
    port_state: str = "UNKNOWN"
    timing_mode: str = "Jitter Buffer Fallback"
    last_updated: float = 0.0
    error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def parse_ethtool_t(
    output: str,
    interface: str = "eth0",
    phc_exists_fn: Callable[[str], bool] | None = None,
) -> PTPCapabilities:
    """Parse ``ethtool -T <interface>`` output into ``PTPCapabilities``."""
    has_hw_tx = "hardware-transmit" in output
    has_hw_rx = "hardware-receive" in output
    has_hw_raw = "hardware-raw-clock" in output
    m = re.search(
        r"(?:PTP Hardware Clock|Hardware timestamp provider index):\s*(\d+|none)",
        output,
        re.IGNORECASE,
    )
    phc_index: int | None = None
    phc_device = ""
    if m and m.group(1).lower() != "none":
        phc_index = int(m.group(1))
        phc_device = f"/dev/ptp{phc_index}"

    phc_ok = phc_index is not None
    if phc_ok and phc_exists_fn is not None:
        phc_ok = phc_exists_fn(phc_device)

    hw_ready = has_hw_tx and has_hw_rx and has_hw_raw and phc_ok
    return PTPCapabilities(
        interface=interface,
        has_hw_tx=has_hw_tx,
        has_hw_rx=has_hw_rx,
        has_hw_raw_clock=has_hw_raw,
        phc_index=phc_index,
        phc_device=phc_device,
        hw_ptp_ready=hw_ready,
    )


def parse_ethtool_eee(output: str) -> bool | None:
    """Return True if EEE is disabled, False if enabled, None if unknown."""
    m = re.search(r"EEE status:\s*(enabled|disabled)", output, re.IGNORECASE)
    if not m:
        return None
    return m.group(1).lower() == "disabled"


def parse_pmc_output(output: str) -> dict:
    """Parse ``pmc`` CURRENT_DATA_SET / PORT_DATA_SET / TIME_STATUS_NP output."""
    result: dict = {}
    if m := re.search(r"offsetFromMaster\s+(-?\d+(?:\.\d+)?)", output):
        result["offset_ns"] = float(m.group(1))
    if m := re.search(r"meanPathDelay\s+(-?\d+(?:\.\d+)?)", output):
        result["mean_path_delay_ns"] = float(m.group(1))
    if m := re.search(r"gmIdentity\s+([0-9a-fA-F.\-:]+)", output):
        result["gm_id"] = m.group(1)
    if m := re.search(r"grandmasterIdentity\s+([0-9a-fA-F.\-:]+)", output):
        result["grandmaster"] = m.group(1)  # from PARENT_DATA_SET; the confidence test compares it
    if m := re.search(r"clockIdentity\s+([0-9a-fA-F.\-:]+)", output):
        result["local_clock_id"] = m.group(1)
    if m := re.search(r"portState\s+(\w+)", output):
        result["port_state"] = m.group(1).upper()
    return result


def render_ptp4l_config(
    cfg: PTPConfig,
    role: Literal["master", "slave_dba"],
    hw_timestamping: bool = True,
) -> str:
    """Render ``ptp4l`` profile matching Hydra Sound DBA specification."""
    slave_only = 1 if role == "slave_dba" else 0
    priority1 = 200 if role == "slave_dba" else cfg.priority1
    ts_lines = (
        "time_stamping           hardware\n"
        "hwts_filter             full\n"
        if hw_timestamping
        else "time_stamping           software\n"
    )
    step_lines = (
        "first_step_threshold    0.00002\n"
        "step_threshold          0.001\n"
        if role == "slave_dba"
        else ""
    )
    return (
        "[global]\n"
        f"domainNumber            {cfg.domain}\n"
        f"slaveOnly               {slave_only}\n"
        f"priority1               {priority1}\n"
        "delay_mechanism         E2E\n"
        "network_transport       UDPv4\n"
        f"{ts_lines}"
        f"{step_lines}"
        f"dscp_event              {cfg.dscp_event}\n"
        f"dscp_general            {cfg.dscp_general}\n"
        "logAnnounceInterval     1\n"
        "logSyncInterval         -3\n"
        "logMinDelayReqInterval  -3\n"
    )


def wanted_role(cfg) -> str:
    """The PTP role this box needs: "master", "slave_dba" (a slave clock) or "standalone" (no PTP).

    DBA boxes follow their DBA role and the PTP switch. Otherwise a subwoofer receiver needs the
    sender's clock, a box whose Multichannel outputs feed such receivers has to provide it, and a
    standalone box can opt into slaving its clock only to the grandmaster.
    """
    role = cfg.system.node_role
    if role in ("master", "slave_dba"):
        return role if cfg.ptp.enabled else "standalone"
    if is_sub_receiver(cfg):
        return "slave_dba"
    if cfg.multichannel.enabled and any(b.transport == "aes67" for b in cfg.outputs):
        return "master"
    if cfg.ptp.enabled and getattr(cfg.ptp, "follow_grandmaster", False):
        return "slave_dba"
    return "standalone"


_started_manager: PTPManager | None = None


def read_local_clock() -> dict | None:
    """Fresh PTP reading for this box, for code that has no handle on the app's ``PTPManager``."""
    return _started_manager.read_clock() if _started_manager is not None else None


class PTPManager:
    """Manages ``ethtool -T`` capability probing and ``ptp4l`` / ``phc2sys`` daemons."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ptp4l_proc: subprocess.Popen | None = None
        self._phc2sys_proc: subprocess.Popen | None = None
        self._role: str = "standalone"
        self._ptp_sets_clock: bool | None = None  # None: not yet matched to network time
        self._interface: str = "eth0"
        self._domain: int = 0
        self._capabilities = PTPCapabilities(interface="eth0")
        self._status = PTPStatus()

    def probe_hardware_timestamping(self, interface: str = "eth0") -> PTPCapabilities:
        """Run ``ethtool -T`` and ``ethtool --show-eee`` to verify hardware PTP."""
        interface = resolve_ptp_interface(interface)
        ethtool = _find_bin("ethtool")
        if not ethtool:
            caps = PTPCapabilities(
                interface=interface,
                error="ethtool binary not found (install via: sudo apt-get install -y ethtool linuxptp)",
            )
            logger.warning("PTP probe failed: %s", caps.error)
            with self._lock:
                self._capabilities = caps
            return caps

        try:
            res = subprocess.run(
                [ethtool, "-T", interface],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if res.returncode != 0:
                caps = PTPCapabilities(
                    interface=interface,
                    error=(res.stderr or res.stdout or "ethtool -T failed").strip(),
                )
            else:
                caps = parse_ethtool_t(
                    res.stdout,
                    interface=interface,
                    phc_exists_fn=lambda dev: Path(dev).exists(),
                )
            eee_res = subprocess.run(
                [ethtool, "--show-eee", interface],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            eee_disabled = parse_ethtool_eee(eee_res.stdout) if eee_res.returncode == 0 else None
            caps = PTPCapabilities(
                interface=caps.interface,
                has_hw_tx=caps.has_hw_tx,
                has_hw_rx=caps.has_hw_rx,
                has_hw_raw_clock=caps.has_hw_raw_clock,
                phc_index=caps.phc_index,
                phc_device=caps.phc_device,
                eee_disabled=eee_disabled,
                hw_ptp_ready=caps.hw_ptp_ready,
                error=caps.error,
            )
        except Exception as exc:
            caps = PTPCapabilities(interface=interface, error=str(exc))

        with self._lock:
            self._capabilities = caps
        logger.info(
            "PTP probe (%s): hw_tx=%s hw_rx=%s hw_raw=%s phc=%s eee_disabled=%s ready=%s%s",
            interface,
            caps.has_hw_tx,
            caps.has_hw_rx,
            caps.has_hw_raw_clock,
            caps.phc_device or "none",
            caps.eee_disabled,
            caps.hw_ptp_ready,
            f" err={caps.error}" if caps.error else "",
        )
        return caps

    def disable_eee(self, interface: str = "eth0") -> bool:
        """Disable Energy-Efficient Ethernet (IEEE 802.3az) on ``interface``."""
        interface = resolve_ptp_interface(interface)
        interface = resolve_ptp_interface(interface)
        ethtool = _find_bin("ethtool")
        if not ethtool:
            return False
        try:
            res = subprocess.run(
                [ethtool, "--set-eee", interface, "eee", "off"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return res.returncode == 0
        except Exception as exc:
            logger.debug("ethtool --set-eee failed on %s: %s", interface, exc)
            return False

    def _follow_clock(self, ptp_sets_clock: bool) -> None:
        """Network time is off only while PTP sets this box's clock: on a slave with PTP running."""
        if ptp_sets_clock != self._ptp_sets_clock:
            time_sync.follow(ptp_sets_clock)
            self._ptp_sets_clock = ptp_sets_clock

    @property
    def ptp_sets_clock(self) -> bool:
        return bool(self._ptp_sets_clock)

    def start(self, cfg: PTPConfig, role: Literal["standalone", "master", "slave_dba"]) -> bool:
        """Start ``ptp4l`` and ``phc2sys`` if enabled and role is master/slave_dba."""
        started = self._start(cfg, role)
        self._follow_clock(started and role == "slave_dba")
        return started

    def _start(self, cfg: PTPConfig, role: Literal["standalone", "master", "slave_dba"]) -> bool:
        global _started_manager
        _started_manager = self
        self._stop_processes()
        iface = resolve_ptp_interface(cfg.interface)
        with self._lock:
            self._role = role
            self._interface = iface
            self._domain = cfg.domain
            self._status = PTPStatus(role=role)

        if not cfg.enabled or role == "standalone":
            return False

        caps = self.probe_hardware_timestamping(iface)
        if cfg.disable_eee:
            self.disable_eee(iface)

        ptp4l_bin = _find_bin("ptp4l")
        phc2sys_bin = _find_bin("phc2sys")
        if not ptp4l_bin or not phc2sys_bin:
            msg = "linuxptp (ptp4l/phc2sys) not installed; using Jitter Buffer Fallback."
            logger.warning(msg)
            with self._lock:
                self._status.lock_state = "FALLBACK"
                self._status.timing_mode = "Jitter Buffer Fallback"
                self._status.error = msg
            return False

        use_hw = caps.hw_ptp_ready
        if not use_hw:
            logger.warning(
                "Hardware PTP unavailable on %s (%s); starting ptp4l in software timestamping mode.",
                iface,
                caps.error or "no PHC",
            )

        conf_dir = PTP_CONFIG_DIR if PTP_CONFIG_DIR.exists() and os.access(PTP_CONFIG_DIR, os.W_OK) else Path("/tmp/hydrasound-ptp")
        conf_dir.mkdir(parents=True, exist_ok=True)
        conf_name = "ptp4l-master.conf" if role == "master" else "ptp4l-slave.conf"
        conf_path = conf_dir / conf_name
        conf_path.write_text(render_ptp4l_config(cfg, role, hw_timestamping=use_hw), encoding="utf-8")

        try:
            self._ptp4l_proc = subprocess.Popen(
                [ptp4l_bin, "-i", iface, "-f", str(conf_path), "-m"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            logger.info("ptp4l started: %s (config %s)", " ".join(self._ptp4l_proc.args), conf_path)
            time.sleep(0.25)
            if self._ptp4l_proc.poll() is not None:
                err_txt = ""
                try:
                    err_txt = (self._ptp4l_proc.stderr.read() or b"").decode("utf-8", "replace").strip()
                except Exception:
                    pass
                logger.warning("ptp4l exited immediately (rc=%s): %s", self._ptp4l_proc.returncode, err_txt)
                self._stop_processes()
                with self._lock:
                    self._status.lock_state = "FALLBACK"
                    self._status.timing_mode = "Jitter Buffer Fallback"
                    self._status.error = err_txt or f"ptp4l exited (rc={self._ptp4l_proc.returncode})"
                return False
            if use_hw:
                phc_cmd = phc2sys_command(phc2sys_bin, role, iface)
                logger.info("phc2sys started: %s", " ".join(phc_cmd))
                self._phc2sys_proc = subprocess.Popen(
                    phc_cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            with self._lock:
                self._status.running = True
                self._status.lock_state = "MASTER_GM" if role == "master" else "ACQUIRING"
                self._status.timing_mode = "PTP Deterministic" if use_hw else "PTP Software (~20 us)"
                self._status.error = ""
            logger.info(
                "Started linuxptp (%s, %s) on %s (domain %d).",
                role,
                "hardware" if use_hw else "software",
                iface,
                cfg.domain,
            )
            return True
        except Exception as exc:
            logger.warning("Failed to start linuxptp: %s", exc)
            self._stop_processes()
            with self._lock:
                self._status.lock_state = "FALLBACK"
                self._status.timing_mode = "Jitter Buffer Fallback"
                self._status.error = str(exc)
            return False

    def sync(self, cfg) -> None:
        """Start, keep or stop PTP so that it matches the settings (a running, matching one is left alone)."""
        role = wanted_role(cfg)
        with self._lock:
            running = self._ptp4l_proc is not None and self._ptp4l_proc.poll() is None
            same = (self._role, self._interface, self._domain) == (role, resolve_ptp_interface(cfg.ptp.interface), cfg.ptp.domain)
        if role == "standalone":
            self.stop()
        elif not (running and same):
            self.start(cfg.ptp.model_copy(update={"enabled": True}), role)

    def stop(self) -> None:
        """Stop PTP and give the clock back to network time."""
        self._stop_processes()
        self._follow_clock(False)

    def _stop_processes(self) -> None:
        for proc_attr in ("_phc2sys_proc", "_ptp4l_proc"):
            proc = getattr(self, proc_attr, None)
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            setattr(self, proc_attr, None)
        with self._lock:
            self._status.running = False

    @staticmethod
    def _query_pmc(domain: int) -> dict:
        """Ask the local ``ptp4l`` for its current data sets. Empty when it cannot be read."""
        pmc_bin = _find_bin("pmc")
        if pmc_bin:
            try:
                res = subprocess.run(
                    [
                        pmc_bin,
                        "-u",
                        "-b",
                        "0",
                        "-d",
                        str(domain),
                        "GET CURRENT_DATA_SET",
                        "GET PORT_DATA_SET",
                        "GET PARENT_DATA_SET",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                if res.returncode == 0:
                    return parse_pmc_output(res.stdout)
            except Exception as exc:
                logger.debug("pmc poll failed: %s", exc)
        return {}

    def read_clock(self) -> dict | None:
        """A fresh reading with nothing carried over from earlier polls. None when ``ptp4l`` is not running."""
        with self._lock:
            if self._ptp4l_proc is None or self._ptp4l_proc.poll() is not None:
                return None
            domain = self._domain
        return self._query_pmc(domain)

    def poll_status(self) -> PTPStatus:
        """Query ``pmc`` for live PTP lock state, GM ID, offset, and path delay."""
        with self._lock:
            running = self._ptp4l_proc is not None and self._ptp4l_proc.poll() is None
            role = self._role
            domain = self._domain

        if not running:
            with self._lock:
                self._status.running = False
                if self._status.lock_state not in ("FALLBACK", "UNLOCKED"):
                    self._status.lock_state = "UNLOCKED"
                self._status.last_updated = time.time()
                return PTPStatus(**asdict(self._status))

        parsed = self._query_pmc(domain)

        with self._lock:
            self._status.running = True
            self._status.last_updated = time.time()
            if "offset_ns" in parsed:
                self._status.offset_ns = parsed["offset_ns"]
            if "mean_path_delay_ns" in parsed:
                self._status.mean_path_delay_ns = parsed["mean_path_delay_ns"]
            if "gm_id" in parsed:
                self._status.gm_id = parsed["gm_id"]
            if "local_clock_id" in parsed:
                self._status.local_clock_id = parsed["local_clock_id"]
            if "port_state" in parsed:
                self._status.port_state = parsed["port_state"]
                if parsed["port_state"] == "SLAVE":
                    self._status.lock_state = "SLAVE_LOCKED"
                    self._status.timing_mode = "PTP Deterministic"
                elif parsed["port_state"] == "MASTER":
                    self._status.lock_state = "MASTER_GM"
                    self._status.timing_mode = "PTP Deterministic"
                else:
                    self._status.lock_state = "ACQUIRING" if role == "slave_dba" else "MASTER_GM"
            return PTPStatus(**asdict(self._status))

    def get_capabilities(self) -> PTPCapabilities:
        """Return the last probed NIC hardware PTP/EEE capabilities."""
        with self._lock:
            return self._capabilities

    def get_status_dict(self) -> dict:
        with self._lock:
            return {
                "capabilities": self._capabilities.to_dict(),
                "status": self._status.to_dict(),
            }


def evaluate_ptp_confidence(
    master_ptp: dict,
    slave_ptp: dict,
    rtt_samples_ms: list[float],
    failed_probes: int = 0,
) -> dict:
    """Evaluate Master<->Slave network and hardware PTP readiness for DBA."""
    checks: list[dict] = []
    m_caps = master_ptp.get("capabilities", {})
    s_caps = slave_ptp.get("capabilities", {})
    s_stat = slave_ptp.get("status", {})

    # 1. Hardware PTP capability on both nodes
    m_hw = bool(m_caps.get("hw_ptp_ready"))
    s_hw = bool(s_caps.get("hw_ptp_ready"))
    if m_hw and s_hw:
        hw_status = "PASS"
    elif m_hw or s_hw:
        hw_status = "WARN"
    else:
        hw_status = "FAIL"
    checks.append(
        {
            "name": "Hardware PTP Timestamping",
            "status": hw_status,
            "detail": (
                f"Master={m_caps.get('phc_device') or 'none'}, "
                f"Slave={s_caps.get('phc_device') or 'SW PTP (Pi 4)'}"
            ),
        }
    )

    # 2. Energy-Efficient Ethernet (802.3az)
    m_eee = m_caps.get("eee_disabled")
    s_eee = s_caps.get("eee_disabled")
    if m_eee is True and s_eee is True:
        eee_status = "PASS"
    elif m_eee is False or s_eee is False:
        eee_status = "WARN"
    else:
        eee_status = "WARN"
    checks.append(
        {
            "name": "Energy-Efficient Ethernet (EEE Off)",
            "status": eee_status,
            "detail": f"Master EEE disabled={m_eee}, Slave EEE disabled={s_eee}",
        }
    )

    # 3. Network RTT, Jitter, and Loss
    total = len(rtt_samples_ms) + failed_probes
    loss_pct = (failed_probes / total * 100.0) if total > 0 else 100.0
    if rtt_samples_ms:
        min_rtt = min(rtt_samples_ms)
        avg_rtt = sum(rtt_samples_ms) / len(rtt_samples_ms)
        max_rtt = max(rtt_samples_ms)
        jitter = max_rtt - min_rtt
    else:
        min_rtt = avg_rtt = max_rtt = jitter = 0.0

    if failed_probes > 0 or not rtt_samples_ms or avg_rtt > 10.0:
        net_status = "FAIL"
    elif avg_rtt <= 2.5 and jitter <= 2.0:
        net_status = "PASS"
    else:
        net_status = "WARN"
    checks.append(
        {
            "name": "Wired Link Latency & Jitter",
            "status": net_status,
            "detail": (
                f"avg={avg_rtt:.2f} ms, min={min_rtt:.2f} ms, max={max_rtt:.2f} ms, "
                f"jitter={jitter:.2f} ms, loss={loss_pct:.0f}%"
            ),
        }
    )

    # 4. Live PTP Lock & Offset
    offset_ns = s_stat.get("offset_ns")
    lock_state = s_stat.get("lock_state", "UNLOCKED")
    if lock_state == "SLAVE_LOCKED" and offset_ns is not None:
        abs_off = abs(float(offset_ns))
        if m_hw and s_hw:
            lock_check = "PASS" if abs_off < 1000.0 else ("WARN" if abs_off < 5000.0 else "FAIL")
        else:
            # Software PTP on Pi 4 Model B: <100 us (0.1 ms) is <3.6 deg phase error at 100 Hz
            lock_check = "PASS" if abs_off < 100_000.0 else ("WARN" if abs_off < 500_000.0 else "FAIL")
        lock_detail = f"SLAVE_LOCKED (offset={offset_ns} ns, delay={s_stat.get('mean_path_delay_ns')} ns)"
    else:
        lock_check = "WARN"
        lock_detail = f"State={lock_state} (pair & enable PTP to verify lock)"
    checks.append(
        {
            "name": "PTP Clock Lock & Offset",
            "status": lock_check,
            "detail": lock_detail,
        }
    )

    statuses = {c["status"] for c in checks}
    if "FAIL" in statuses:
        verdict = "FAIL"
    elif "WARN" in statuses:
        verdict = "WARN"
    else:
        verdict = "PASS"

    return {
        "verdict": verdict,
        "checks": checks,
        "metrics": {
            "samples": len(rtt_samples_ms),
            "failed_probes": failed_probes,
            "loss_pct": round(loss_pct, 1),
            "min_rtt_ms": round(min_rtt, 3),
            "avg_rtt_ms": round(avg_rtt, 3),
            "max_rtt_ms": round(max_rtt, 3),
            "jitter_ms": round(jitter, 3),
            "slave_offset_ns": offset_ns,
            "slave_lock_state": lock_state,
        },
    }
