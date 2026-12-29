"""Zero-config Avahi/mDNS discovery & pairing for Hydra Sound Master/Slave DBA nodes."""

from __future__ import annotations

import json
import logging
import shutil
import socket
import struct
import subprocess
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx
from app.config import HydraConfig
from app.system.dba_diag import measure_peer_clock

logger = logging.getLogger(__name__)

MASTER_SERVICE_TYPE = "_hydrasound-master._tcp"
SLAVE_SERVICE_TYPE = "_hydrasound-dba._tcp"
DBA_BEACON_GROUP = "239.69.10.254"
DBA_BEACON_PORT = 5359
CLOCK_OFF_S = 0.5  # two paired clocks further apart than this are not synchronised


@dataclass(frozen=True)
class DiscoveredDBANode:
    role: str
    uuid: str
    hostname: str
    ip: str
    port: int = 8000
    ptp_hw_capable: bool = False
    ptp_locked: bool = False
    ptp_gm_id: str = ""
    aes67_mcast: str = ""
    sample_rate: int = 96000
    last_seen: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


def get_node_uuid(configured_uuid: str = "") -> str:
    """Return a stable node UUID (derived from ``/etc/machine-id`` when available)."""
    if configured_uuid:
        return configured_uuid
    mid = Path("/etc/machine-id")
    if mid.is_file():
        raw = mid.read_text(encoding="utf-8").strip()
        if raw:
            return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"hydrasound-{raw}"))
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"hydrasound-{socket.gethostname()}"))


def _parse_txt_records(txt_field: str) -> dict[str, str]:
    """Parse Avahi parsable TXT field (quoted space-separated key=val tokens)."""
    out: dict[str, str] = {}
    for token in txt_field.split('"'):
        token = token.strip()
        if "=" in token:
            k, v = token.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def parse_avahi_browse_output(output: str, now: float | None = None) -> list[DiscoveredDBANode]:
    """Parse ``avahi-browse -r -p -t`` output into ``DiscoveredDBANode`` entries."""
    ts = now if now is not None else time.time()
    nodes: dict[str, DiscoveredDBANode] = {}
    for line in output.splitlines():
        if not line.startswith("="):
            continue
        parts = line.split(";")
        if len(parts) < 10:
            continue
        proto = parts[2]
        if proto != "IPv4":
            continue
        svc_type = parts[4]
        hostname = parts[6]
        ip = parts[7]
        try:
            port = int(parts[8])
        except ValueError:
            port = 8000
        txt = _parse_txt_records(";".join(parts[9:]))
        role = txt.get("role") or ("master" if "master" in svc_type else "slave_dba")
        node_id = txt.get("uuid") or f"{hostname}:{ip}"
        nodes[node_id] = DiscoveredDBANode(
            role=role,
            uuid=node_id,
            hostname=txt.get("hostname", hostname),
            ip=ip,
            port=port,
            ptp_hw_capable=txt.get("ptp_hw_capable", "").lower() == "true",
            ptp_locked=txt.get("ptp_locked", "").lower() == "true",
            ptp_gm_id=txt.get("ptp_gm_id", ""),
            aes67_mcast=txt.get("aes67_mcast", ""),
            sample_rate=int(txt.get("sample_rate", "96000") or 96000),
            last_seen=ts,
        )
    return list(nodes.values())


class DBADiscoveryManager:
    """Advertises this node's DBA role via Avahi and discovers peer DBA nodes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._adv_proc: subprocess.Popen | None = None
        self._beacon_stop = threading.Event()
        self._beacon_thread: threading.Thread | None = None
        self._listener_stop = threading.Event()
        self._listener_thread: threading.Thread | None = None
        self._discovered: dict[str, DiscoveredDBANode] = {}
        self._stop_event = threading.Event()
        self._scan_thread: threading.Thread | None = None

    def start_advertising(
        self,
        cfg: HydraConfig,
        ptp_hw_capable: bool = False,
        ptp_locked: bool = False,
        ptp_gm_id: str = "",
        port: int = 8000,
    ) -> bool:
        self.stop_advertising()
        role = cfg.system.node_role
        if role == "standalone":
            return False

        node_id = get_node_uuid(cfg.system.node_uuid)
        hostname = f"{cfg.network.hostname}.local"

        # Always start built-in UDP multicast beacon so discovery works even without avahi-utils
        beacon_payload = {
            "role": role,
            "uuid": node_id,
            "hostname": hostname,
            "port": port,
            "ptp_hw_capable": ptp_hw_capable,
            "ptp_locked": ptp_locked,
            "ptp_gm_id": ptp_gm_id,
            "aes67_mcast": f"{cfg.dba.aes67_multicast_group}:{cfg.dba.aes67_port}",
            "sample_rate": cfg.dba.aes67_sample_rate,
        }
        self._start_udp_beacon(beacon_payload)

        avahi_pub = shutil.which("avahi-publish-service")
        if not avahi_pub:
            logger.info("avahi-publish-service not found; using built-in UDP LAN discovery beacon.")
            return True

        if role == "master":
            svc_type = MASTER_SERVICE_TYPE
            svc_name = f"Hydra Sound Master ({cfg.network.hostname})"
            txt = [
                "role=master",
                f"uuid={node_id}",
                f"ptp_gm_id={ptp_gm_id}",
                f"ptp_domain={cfg.ptp.domain}",
                f"aes67_mcast={cfg.dba.aes67_multicast_group}:{cfg.dba.aes67_port}",
                f"sample_rate={cfg.dba.aes67_sample_rate}",
            ]
        else:
            svc_type = SLAVE_SERVICE_TYPE
            svc_name = f"Hydra Sound DBA Slave ({cfg.network.hostname})"
            txt = [
                "role=slave_dba",
                f"uuid={node_id}",
                f"hostname={hostname}",
                f"ptp_hw_capable={'true' if ptp_hw_capable else 'false'}",
                f"ptp_locked={'true' if ptp_locked else 'false'}",
            ]

        try:
            self._adv_proc = subprocess.Popen(
                [avahi_pub, svc_name, svc_type, str(port), *txt],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            logger.info("Advertising %s (%s) on mDNS + UDP beacon port %d.", svc_type, hostname, port)
            return True
        except Exception as exc:
            logger.warning("Failed to start avahi-publish-service: %s", exc)
            return True

    def _start_udp_beacon(self, payload: dict) -> None:
        self._beacon_stop.clear()
        raw = json.dumps(payload).encode("utf-8")

        def _tx_loop() -> None:
            sock = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                while not self._beacon_stop.is_set():
                    try:
                        sock.sendto(raw, (DBA_BEACON_GROUP, DBA_BEACON_PORT))
                    except OSError:
                        pass
                    self._beacon_stop.wait(2.0)
            except OSError:
                pass
            finally:
                if sock is not None:
                    sock.close()

        self._beacon_thread = threading.Thread(target=_tx_loop, name="dba-udp-beacon", daemon=True)
        self._beacon_thread.start()

    def stop_advertising(self) -> None:
        self._beacon_stop.set()
        if self._beacon_thread is not None and self._beacon_thread.is_alive():
            self._beacon_thread.join(timeout=1.5)
        self._beacon_thread = None
        if self._adv_proc is not None and self._adv_proc.poll() is None:
            try:
                self._adv_proc.terminate()
                self._adv_proc.wait(timeout=3)
            except Exception:
                try:
                    self._adv_proc.kill()
                except Exception:
                    pass
        self._adv_proc = None

    def _listen_udp_beacons(self, duration_s: float = 2.5, target_role: str = "slave_dba") -> list[DiscoveredDBANode]:
        found: list[DiscoveredDBANode] = []
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            sock.bind(("", DBA_BEACON_PORT))
            mreq = struct.pack("4s4s", socket.inet_aton(DBA_BEACON_GROUP), socket.inet_aton("0.0.0.0"))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            sock.settimeout(0.4)
            deadline = time.monotonic() + duration_s
            while time.monotonic() < deadline:
                try:
                    data, addr = sock.recvfrom(4096)
                    info = json.loads(data.decode("utf-8"))
                    if info.get("role") != target_role:
                        continue
                    node = DiscoveredDBANode(
                        role=info["role"],
                        uuid=info.get("uuid") or addr[0],
                        hostname=info.get("hostname") or addr[0],
                        ip=addr[0],
                        port=int(info.get("port", 8000)),
                        ptp_hw_capable=bool(info.get("ptp_hw_capable", False)),
                        ptp_locked=bool(info.get("ptp_locked", False)),
                        ptp_gm_id=info.get("ptp_gm_id", ""),
                        aes67_mcast=info.get("aes67_mcast", ""),
                        sample_rate=int(info.get("sample_rate", 96000)),
                        last_seen=time.time(),
                    )
                    with self._lock:
                        self._discovered[node.uuid] = node
                    found.append(node)
                except TimeoutError:
                    continue
                except Exception:
                    continue
        except OSError as exc:
            logger.debug("UDP beacon listener error: %s", exc)
        finally:
            if sock is not None:
                sock.close()
        return found

    def scan_once(self, service_type: str = SLAVE_SERVICE_TYPE) -> list[DiscoveredDBANode]:
        """Run a one-shot mDNS + UDP beacon scan for ``service_type``."""
        target_role = "master" if "master" in service_type else "slave_dba"
        found = self._listen_udp_beacons(duration_s=2.2, target_role=target_role)
        avahi_browse = shutil.which("avahi-browse")
        if avahi_browse:
            try:
                res = subprocess.run(
                    [avahi_browse, "-r", "-p", "-t", service_type],
                    capture_output=True,
                    text=True,
                    timeout=4,
                    check=False,
                )
                if res.returncode == 0:
                    mdns_found = parse_avahi_browse_output(res.stdout)
                    with self._lock:
                        for node in mdns_found:
                            self._discovered[node.uuid] = node
                    found.extend(mdns_found)
            except Exception as exc:
                logger.debug("avahi-browse failed: %s", exc)
        return found

    def start_background_scan(self, service_type: str = SLAVE_SERVICE_TYPE, interval_s: float = 10.0) -> None:
        self.stop_background_scan()
        self._stop_event.clear()

        def _loop() -> None:
            while not self._stop_event.is_set():
                self.scan_once(service_type)
                self._stop_event.wait(interval_s)

        self._scan_thread = threading.Thread(
            target=_loop, name="dba-mdns-scan", daemon=True
        )
        self._scan_thread.start()

    def stop_background_scan(self) -> None:
        self._stop_event.set()
        if self._scan_thread is not None:
            self._scan_thread.join(timeout=2)
            self._scan_thread = None

    def get_discovered_nodes(self, max_age_s: float = 120.0) -> list[dict]:
        now = time.time()
        with self._lock:
            fresh = [
                n.to_dict()
                for n in self._discovered.values()
                if (now - n.last_seen) <= max_age_s
            ]
        return fresh


async def pair_with_slave_node(
    slave_ip: str,
    slave_port: int,
    payload: dict,
    timeout_s: float = 5.0,
) -> dict:
    """Send REST pairing request to a discovered Rear DBA Slave node."""
    url = f"http://{slave_ip}:{slave_port}/api/dba/pair"
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        resp = await client.post(url, json=payload)
        resp.raise_for_status()
        return resp.json()


REAR_PROFILE = "/api/dba/profile"
rear_held_by = ""  # Subwoofer Tuning gives the rear box its settings for now; others wait
rear_missed = False  # somebody else wanted to send settings meanwhile


def hold_rear(reason: str) -> None:
    global rear_held_by, rear_missed
    rear_held_by, rear_missed = reason, False


def _rear_is_held() -> bool:
    global rear_missed
    if rear_held_by:
        rear_missed = True
    return bool(rear_held_by)


async def push_slave_command(
    slave_ip: str,
    slave_port: int,
    method: str,
    path: str,
    payload: dict | None = None,
    timeout_s: float = 3.0,
    own: bool = False,
) -> dict:
    """Send a control/telemetry REST call to the paired Rear DBA Slave node.

    ``own``: from whoever holds the rear box (``hold_rear``)."""
    if path == REAR_PROFILE and not own and _rear_is_held():
        raise RuntimeError(f"{rear_held_by} The rear box gets the saved settings then.")
    url = f"http://{slave_ip}:{slave_port}{path}"
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        resp = await client.request(method, url, json=payload)
        resp.raise_for_status()
        return resp.json()


def _own_address() -> str:
    """This box's address, to hand to the rear box. The Master does not store it in its own settings."""
    from app.network.manager import NetworkManager

    ip = NetworkManager._get_local_ip_and_cidr()[0]
    return "" if ip.startswith("127.") else ip


class SlaveHealthMonitor:
    """Periodic Master -> Slave health heartbeat over HTTP (/api/dba/confidence-check)."""

    def __init__(self, config_store, interval_s: float = 10.0) -> None:
        self._config_store = config_store
        self._interval_s = interval_s
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state: dict = {
            "status": "unpaired",
            "online": False,
            "slave_ip": "",
            "rtt_ms": None,
            "ptp_lock_state": "",
            "ptp_offset_ns": None,
            "ptp_delay_ns": None,
            "aes67_status": "",
            "aes67_detail": "",
            "aes67_rx_peak_dbfs": None,
            "aes67_rx_silent_s": 0.0,
            "last_seen": 0.0,
            "consecutive_failures": 0,
            "error": "",
            "clock_off_s": None,  # the Slave's clock minus this box's, once two checks in a row found it wrong
        }
        self._clock_wrong = 0
        self._was_offline = False
        self._last_resync_ts = 0.0
        self._rx_silence_warned = False
        self._rx_silence_next = 0.0

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            while not self._stop_event.is_set():
                self.poll_once()
                self._stop_event.wait(self._interval_s)

        self._thread = threading.Thread(target=_loop, name="dba-slave-health", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2)
        self._thread = None

    def poll_once(self) -> dict:
        cfg = self._config_store.get()
        slave_ip = (cfg.dba.paired_slave_ip or "").strip() if cfg.system.node_role == "master" else ""
        if not slave_ip:
            with self._lock:
                self._state.update(
                    {
                        "status": "unpaired",
                        "online": False,
                        "slave_ip": "",
                        "rtt_ms": None,
                        "ptp_lock_state": "",
                        "ptp_offset_ns": None,
                        "ptp_delay_ns": None,
                        "aes67_status": "",
                        "aes67_detail": "",
                        "consecutive_failures": 0,
                        "error": "",
                        "clock_off_s": None,
                    }
                )
                self._was_offline = False
                return dict(self._state)

        self._check_clock(slave_ip)
        url = f"http://{slave_ip}:8000/api/dba/confidence-check?heartbeat=true"
        t0 = time.monotonic()
        try:
            with httpx.Client(timeout=2.5) as client:
                resp = client.get(url)
                resp.raise_for_status()
                data = resp.json()
            rtt_ms = round((time.monotonic() - t0) * 1000.0, 2)
            ptp_st = (data.get("ptp") or {}).get("status") or {}
            aes = data.get("aes67") or {}
            lock_state = str(ptp_st.get("lock_state") or "UNKNOWN")
            health_status = "online" if lock_state == "SLAVE_LOCKED" else "degraded"
            with self._lock:
                was_offline = self._was_offline
                self._was_offline = False
                self._state.update(
                    {
                        "status": health_status,
                        "online": True,
                        "slave_ip": slave_ip,
                        "rtt_ms": rtt_ms,
                        "ptp_lock_state": lock_state,
                        "ptp_offset_ns": ptp_st.get("offset_ns"),
                        "ptp_delay_ns": ptp_st.get("mean_path_delay_ns"),
                        "aes67_status": aes.get("status", ""),
                        "aes67_detail": aes.get("detail", ""),
                        "aes67_rx_peak_dbfs": (aes.get("signal") or {}).get("peak_dbfs"),
                        "aes67_rx_silent_s": float((aes.get("signal") or {}).get("silent_for_s") or 0.0),
                        "last_seen": time.time(),
                        "consecutive_failures": 0,
                        "error": "",
                    }
                )
            if was_offline:
                logger.info(
                    "DBA Slave %s recovered and is reachable (ptp=%s, offset=%s ns, rtt=%.2f ms).",
                    slave_ip,
                    lock_state,
                    ptp_st.get("offset_ns"),
                    rtt_ms,
                )
            self._log_rx_signal(slave_ip, aes)
            slave_role = data.get("node_role")
            slave_dba_enabled = data.get("dba_enabled")
            aes_status = aes.get("status", "")
            needs_resync = cfg.dba.enabled and (
                was_offline
                or (slave_role is not None and slave_role != "slave_dba")
                or (slave_dba_enabled is False)
                or (aes_status != "connected")
            )
            now_mono = time.monotonic()
            if needs_resync and (now_mono - self._last_resync_ts) >= 30.0:
                self._last_resync_ts = now_mono
                self._resync_slave(slave_ip, cfg, slave_role, aes_status, was_offline)
        except Exception as exc:
            with self._lock:
                failures = int(self._state.get("consecutive_failures", 0)) + 1
                offline = failures >= 2
                should_log = offline and not self._was_offline
                if offline:
                    self._was_offline = True
                self._state.update(
                    {
                        "status": "offline" if offline else self._state.get("status", "unknown"),
                        "online": False if offline else self._state.get("online", False),
                        "slave_ip": slave_ip,
                        "consecutive_failures": failures,
                        "error": str(exc),
                    }
                )
            if should_log:
                logger.warning(
                    "DBA Slave %s unreachable after %d checks (%s) — check Slave power/network.",
                    slave_ip,
                    failures,
                    exc,
                )
        return self.get_status()

    def _check_clock(self, slave_ip: str) -> None:
        """Compare the two clocks. PTP keeps them within a millisecond; apart, the rear sub is silent.

        A jump that PTP follows within seconds is normal after a restart, so one bad reading says nothing yet."""
        try:
            off, trip = measure_peer_clock(slave_ip)
        except Exception as exc:
            logger.debug("DBA Slave %s: its clock could not be read: %s", slave_ip, exc)
            off, trip = 0.0, 0.0
        if trip > CLOCK_OFF_S:
            return  # too slow an answer to judge by
        self._clock_wrong = self._clock_wrong + 1 if abs(off) > CLOCK_OFF_S else 0
        with self._lock:
            before = self._state["clock_off_s"]
            now_off = self._state["clock_off_s"] = round(off, 1) if self._clock_wrong >= 2 else None
        if now_off is not None and before is None:
            logger.warning(
                "DBA Slave %s: its clock is %.1f s %s this box's, so the rear sub is probably silent. PTP should correct that "
                "within seconds. If it stays, restart Hydra Sound on this box.",
                slave_ip,
                abs(off),
                "ahead of" if off > 0 else "behind",
            )
        elif now_off is None and before is not None:
            logger.info("DBA Slave %s: its clock is right again.", slave_ip)

    def _log_rx_signal(self, slave_ip: str, aes: dict) -> None:
        """Log (once per episode) when the Slave receives AES67 packets that carry no audio."""
        sig = aes.get("signal")
        if not isinstance(sig, dict) or aes.get("status") != "connected":
            return  # older Slave without the level report, or not receiving
        silent_s = float(sig.get("silent_for_s") or 0.0)
        now = time.monotonic()
        if sig.get("silent") and silent_s >= 30.0 and (not self._rx_silence_warned or now >= self._rx_silence_next):
            self._rx_silence_warned = True
            self._rx_silence_next = now + 300.0  # repeat while it lasts (rolling 500-line log)
            logger.error(
                "DBA Slave %s receives the AES67 stream but it is digital silence (%.0f s). "
                "If music is playing here, compare with the 'AES67 TX (DBA link)' lines in this log.",
                slave_ip,
                silent_s,
            )
        elif not sig.get("silent") and self._rx_silence_warned:
            self._rx_silence_warned = False
            logger.info(
                "DBA Slave %s receives audio again (peak %s dBFS).", slave_ip, sig.get("peak_dbfs")
            )

    def _resync_slave(
        self,
        slave_ip: str,
        cfg,
        slave_role: str | None,
        aes_status: str,
        was_offline: bool,
    ) -> None:
        """Re-pair (if Slave left slave_dba) and re-push active DBA profile to Slave."""
        if _rear_is_held():
            return  # it would unmute the rear sub, or change it in the middle of a sweep
        try:
            with httpx.Client(timeout=4.0) as client:
                if slave_role is not None and slave_role != "slave_dba":
                    pair_body = {
                        "master_ip": _own_address(),
                        "master_uuid": get_node_uuid(cfg.system.node_uuid),
                        "ptp_gm_id": cfg.dba.ptp_gm_id,
                        "ptp_domain": cfg.ptp.domain,
                        "aes67_multicast_group": cfg.dba.aes67_multicast_group,
                        "aes67_port": cfg.dba.aes67_port,
                        "aes67_sample_rate": cfg.dba.aes67_sample_rate,
                        "aes67_encoding": cfg.dba.aes67_encoding,
                        "aes67_link_offset_ms": cfg.dba.aes67_link_offset_ms,
                    }
                    client.post(f"http://{slave_ip}:8000/api/dba/pair", json=pair_body).raise_for_status()
                client.put(
                    f"http://{slave_ip}:8000/api/dba/profile",
                    json=cfg.dba.model_dump(),
                ).raise_for_status()
            sig = (slave_ip, was_offline, slave_role, aes_status or "unknown")
            changed = (
                was_offline
                or (slave_role is not None and slave_role != "slave_dba")
                or getattr(self, "_last_resync_log_sig", None) != sig
            )
            self._last_resync_log_sig = sig
            logger.log(
                logging.INFO if changed else logging.DEBUG,
                "Auto-resynced DBA Slave %s (was_offline=%s, slave_role=%s, aes67=%s).",
                slave_ip,
                was_offline,
                slave_role,
                aes_status or "unknown",
            )
        except Exception as exc:
            logger.warning("Auto-resync to DBA Slave %s failed: %s", slave_ip, exc)

    def get_status(self) -> dict:
        with self._lock:
            out = dict(self._state)
        last_seen = out.get("last_seen") or 0.0
        out["last_seen_age_s"] = round(max(0.0, time.time() - last_seen), 1) if last_seen else None
        return out
