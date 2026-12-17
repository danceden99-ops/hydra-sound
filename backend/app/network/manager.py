"""Network configuration manager (DHCP / Static IP via NetworkManager & Avahi mDNS)."""

from __future__ import annotations

import logging
import os
import re
import shutil
import socket
import subprocess
from pathlib import Path
from typing import ClassVar

from app.config import NetworkConfig

logger = logging.getLogger(__name__)


class NetworkManager:
    """Manages IPv4 DHCP/Static configuration and `hydrasound.local` mDNS."""

    def get_status(self, cfg: NetworkConfig) -> dict[str, object]:
        ip_addr, cidr = self._get_local_ip_and_cidr()
        active_iface = self._get_default_interface() or cfg.interface
        live_mode = cfg.mode
        gateway = cfg.gateway
        dns = cfg.dns

        con_name = self._find_nm_connection(active_iface)
        if con_name:
            nm_info = self._get_nm_details(con_name)
            if nm_info.get("method") == "auto":
                live_mode = "dhcp"
            elif nm_info.get("method") == "manual":
                live_mode = "static"
            if nm_info.get("gateway"):
                gateway = nm_info["gateway"]
            if nm_info.get("dns"):
                dns = nm_info["dns"]

        wifi_ssid, wifi_signal, wifi_signal_dbm = self._get_wifi_status(active_iface)

        ifaces = self._list_interfaces(active_iface)

        return {
            "hostname": cfg.hostname,
            "mdns_url": f"http://{cfg.hostname}.local",
            "ip_address": ip_addr,
            "cidr": cidr,
            "gateway": gateway,
            "dns": dns,
            "mode": live_mode,
            "interface": active_iface,
            "interfaces": ifaces,
            "wifi_ssid": wifi_ssid,
            "wifi_signal": wifi_signal,
            "wifi_signal_dbm": wifi_signal_dbm,
        }

    @staticmethod
    def _list_interfaces(active_iface: str = "") -> list[str]:
        net_dir = Path("/sys/class/net")
        found: list[str] = []
        try:
            if net_dir.is_dir():
                found = sorted(p.name for p in net_dir.iterdir() if p.name != "lo")
        except OSError:
            found = []
        if active_iface and active_iface not in found:
            found.insert(0, active_iface)
        return found or ["eth0", "wlan0"]

    @staticmethod
    def _get_wifi_status(
        iface: str,
    ) -> tuple[str | None, int | None, int | None]:
        """Return (ssid, signal_percent, signal_dbm) for an active wireless interface."""
        if not iface or (
            not iface.startswith("wl")
            and not Path(f"/sys/class/net/{iface}/wireless").exists()
        ):
            return None, None, None

        ssid: str | None = None
        signal_pct: int | None = None
        signal_dbm: int | None = None

        wireless_proc = Path("/proc/net/wireless")
        if wireless_proc.is_file():
            try:
                for line in wireless_proc.read_text(encoding="utf-8", errors="replace").splitlines():
                    stripped = line.strip()
                    if stripped.startswith(f"{iface}:"):
                        parts = stripped.split()
                        if len(parts) >= 4:
                            link_raw = float(parts[2].rstrip("."))
                            level_raw = float(parts[3].rstrip("."))
                            if level_raw < 0:
                                signal_dbm = round(level_raw)
                            if 0.0 <= link_raw <= 70.0:
                                signal_pct = round(min(100.0, max(0.0, link_raw * 100.0 / 70.0)))
                        break
            except Exception:
                pass

        try:
            res = subprocess.run(
                ["nmcli", "-t", "-f", "IN-USE,SSID,SIGNAL,DEVICE", "dev", "wifi", "list"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = line.split(":")
                    if len(parts) < 3 or parts[0].strip() != "*":
                        continue
                    dev = parts[-1].strip() if len(parts) >= 4 else ""
                    if dev and dev != iface:
                        continue
                    sig_raw = parts[-2].strip() if len(parts) >= 4 else parts[-1].strip()
                    ssid_raw = ":".join(parts[1:-2] if len(parts) >= 4 else parts[1:-1]).strip()
                    if ssid_raw:
                        ssid = ssid_raw
                    if sig_raw.isdigit():
                        signal_pct = max(0, min(100, int(sig_raw)))
                    break
        except Exception:
            pass

        return ssid, signal_pct, signal_dbm

    @staticmethod
    def _get_local_ip_and_cidr() -> tuple[str, str]:
        ip_addr = "127.0.0.1"
        cidr = "24"
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                ip_addr = s.getsockname()[0]
        except Exception:
            pass
        try:
            res = subprocess.run(
                ["ip", "-o", "-4", "addr", "show"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            for line in res.stdout.splitlines():
                if f" {ip_addr}/" in line:
                    part = line.split(f" {ip_addr}/", 1)[1].split()[0]
                    if part.isdigit():
                        cidr = part
                    break
        except Exception:
            pass
        return ip_addr, cidr

    @staticmethod
    def _get_default_interface() -> str | None:
        try:
            res = subprocess.run(
                ["ip", "route", "show", "default"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            parts = res.stdout.split()
            if "dev" in parts:
                return parts[parts.index("dev") + 1]
        except Exception:
            pass
        return None

    @staticmethod
    def _get_nm_details(con_name: str) -> dict[str, str]:
        details: dict[str, str] = {}
        try:
            res = subprocess.run(
                [
                    "nmcli",
                    "-t",
                    "-f",
                    "ipv4.method,IP4.GATEWAY,IP4.DNS",
                    "connection",
                    "show",
                    con_name,
                ],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            for line in res.stdout.splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                v = v.strip()
                if not v:
                    continue
                if k == "ipv4.method":
                    details["method"] = v
                elif k.startswith("IP4.GATEWAY"):
                    details["gateway"] = v
                elif k.startswith("IP4.DNS") and "dns" not in details:
                    details["dns"] = v
        except Exception:
            pass
        return details

    def apply(self, cfg: NetworkConfig) -> dict[str, object]:
        """Apply hostname + DHCP or Static IP using `hostnamectl` and `nmcli`."""
        errors = []
        try:
            subprocess.run(
                ["hostnamectl", "set-hostname", cfg.hostname],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            subprocess.run(
                ["systemctl", "restart", "avahi-daemon"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except Exception as exc:
            errors.append(f"hostname: {exc}")

        try:
            con_name = self._find_nm_connection(cfg.interface)
            if con_name:
                if cfg.mode == "dhcp":
                    subprocess.run(
                        [
                            "nmcli",
                            "connection",
                            "modify",
                            con_name,
                            "ipv4.method",
                            "auto",
                            "ipv4.addresses",
                            "",
                            "ipv4.gateway",
                            "",
                            "ipv4.dns",
                            "",
                        ],
                        capture_output=True,
                        timeout=5,
                        check=False,
                    )
                else:
                    addr = f"{cfg.static_ip}/{cfg.subnet_mask}"
                    cmd = [
                        "nmcli",
                        "connection",
                        "modify",
                        con_name,
                        "ipv4.method",
                        "manual",
                        "ipv4.addresses",
                        addr,
                    ]
                    if cfg.gateway:
                        cmd.extend(["ipv4.gateway", cfg.gateway])
                    if cfg.dns:
                        cmd.extend(["ipv4.dns", cfg.dns])
                    subprocess.run(cmd, capture_output=True, timeout=5, check=False)

                subprocess.run(
                    ["nmcli", "connection", "up", con_name],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
        except Exception as exc:
            errors.append(f"nmcli: {exc}")

        return {"ok": len(errors) == 0, "errors": errors}

    def scan_wifi(self, country: str = "") -> list[dict[str, object]]:
        """Unblock Wi-Fi if needed, ensure radio is on, and scan via `nmcli`."""
        import re
        import time

        if country:
            self.set_wifi_country(country)
        else:
            try:
                subprocess.run(["rfkill", "unblock", "wifi"], capture_output=True, timeout=3, check=False)
            except Exception:
                pass
        try:
            subprocess.run(["nmcli", "radio", "wifi", "on"], capture_output=True, timeout=3, check=False)
        except Exception:
            pass

        stdout = ""
        for args in (
            ["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "dev", "wifi", "list", "--rescan", "yes"],
            ["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "dev", "wifi", "list"],
        ):
            try:
                res = subprocess.run(args, capture_output=True, text=True, timeout=15, check=False)
                if res.returncode == 0 and res.stdout.strip():
                    stdout = res.stdout
                    break
                time.sleep(1)
            except Exception:
                pass

        if not stdout:
            return []

        seen: set[str] = set()
        networks: list[dict[str, object]] = []
        for line in stdout.splitlines():
            parts = re.split(r"(?<!\\):", line)
            if len(parts) < 3:
                continue
            ssid = parts[0].replace("\\:", ":").strip()
            if not ssid or ssid in seen:
                continue
            seen.add(ssid)
            networks.append(
                {
                    "ssid": ssid,
                    "signal": int(parts[1]) if parts[1].isdigit() else 0,
                    "security": parts[2].strip() or "Open",
                }
            )
        return sorted(networks, key=lambda n: int(n["signal"]), reverse=True)

    def set_wifi_country(self, country_code: str) -> None:
        """Set Wi-Fi regulatory domain and unblock rfkill on Raspberry Pi."""
        cc = country_code.strip().upper()
        if len(cc) != 2 or not cc.isalpha():
            return
        try:
            subprocess.run(["rfkill", "unblock", "wifi"], capture_output=True, timeout=3, check=False)
            subprocess.run(
                ["raspi-config", "nonint", "do_wifi_country", cc],
                capture_output=True,
                timeout=5,
                check=False,
            )
            subprocess.run(["iw", "reg", "set", cc], capture_output=True, timeout=3, check=False)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Wi-Fi power saving (a common cause of latency spikes / audio glitches)
    # ------------------------------------------------------------------
    NM_POWERSAVE_CONF = Path("/etc/NetworkManager/conf.d/99-hydrasound-wifi-powersave.conf")

    @staticmethod
    def _priv(cmd: list[str]) -> list[str]:
        if hasattr(os, "geteuid") and os.geteuid() != 0 and shutil.which("sudo"):
            return ["sudo", "-n", *cmd]
        return cmd

    @staticmethod
    def find_wifi_interface() -> str | None:
        base = Path("/sys/class/net")
        try:
            names = sorted(p.name for p in base.iterdir() if (p / "wireless").exists())
        except Exception:
            return None
        if not names:
            return None
        default = NetworkManager._get_default_interface()
        return default if default in names else names[0]

    def get_wifi_power_save(self, cfg: NetworkConfig) -> dict[str, object]:
        """Current live Wi-Fi power-save state plus what is persisted."""
        iface = self.find_wifi_interface()
        result: dict[str, object] = {
            "available": False,
            "interface": iface,
            "enabled": None,  # live state: True = power saving ON
            "persisted": cfg.wifi_power_save,
            "persist_file": self.NM_POWERSAVE_CONF.is_file(),
        }
        if not iface or not shutil.which("iw"):
            return result
        try:
            out = subprocess.run(["iw", "dev", iface, "get", "power_save"],
                                 capture_output=True, text=True, timeout=3, check=False).stdout
            m = re.search(r"Power save:\s*(on|off)", out, re.IGNORECASE)
            if m:
                result["available"] = True
                result["enabled"] = m.group(1).lower() == "on"
        except Exception:
            logger.debug("iw get power_save failed", exc_info=True)
        return result

    def set_wifi_power_save(self, enabled: bool) -> dict[str, object]:
        """Apply now (iw) and persist across reboots (NetworkManager config)."""
        iface = self.find_wifi_interface()
        if not iface:
            return {"ok": False, "error": "No Wi-Fi interface found."}
        if not shutil.which("iw"):
            return {"ok": False, "error": "The 'iw' tool is not installed (sudo apt install iw)."}
        value = "on" if enabled else "off"
        try:
            res = subprocess.run(self._priv(["iw", "dev", iface, "set", "power_save", value]),
                                 capture_output=True, text=True, timeout=5, check=False)
            if res.returncode != 0:
                return {"ok": False, "error": (res.stderr or res.stdout or "iw failed").strip()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

        persisted_nm = False
        # NetworkManager re-applies this on every connection/boot (2 = disable, 3 = enable).
        nm_value = 3 if enabled else 2
        if shutil.which("nmcli"):
            try:
                self.NM_POWERSAVE_CONF.parent.mkdir(parents=True, exist_ok=True)
                self.NM_POWERSAVE_CONF.write_text(
                    f"# Managed by Hydra Sound\n[connection]\nwifi.powersave = {nm_value}\n",
                    encoding="utf-8",
                )
                persisted_nm = True
            except Exception:
                logger.debug("Writing NM power-save drop-in failed", exc_info=True)
            try:
                subprocess.run(self._priv(["nmcli", "general", "reload", "conf"]),
                               capture_output=True, timeout=5, check=False)
                con = self._find_nm_connection(iface)
                if con:  # profile-level override wins over the global default
                    subprocess.run(self._priv(["nmcli", "connection", "modify", con,
                                               "802-11-wireless.powersave", str(nm_value)]),
                                   capture_output=True, timeout=5, check=False)
            except Exception:
                logger.debug("nmcli powersave update failed", exc_info=True)
        logger.info("Wi-Fi power saving on %s set to %s (NM persisted=%s)", iface, value, persisted_nm)
        return {"ok": True, "interface": iface, "enabled": enabled, "persisted_nm": persisted_nm}

    def apply_saved_wifi_power_save(self, cfg: NetworkConfig) -> None:
        """Re-apply the saved preference at app start (covers non-NetworkManager setups)."""
        if cfg.wifi_power_save == "unset":
            return
        self.set_wifi_power_save(cfg.wifi_power_save == "on")

    def connect_wifi(
        self, ssid: str, password: str = "", country: str = "", band: str = "auto"
    ) -> dict[str, object]:
        """Connect `wlan0` to a Wi-Fi SSID using NetworkManager."""
        target_ssid = ssid.strip()
        if country:
            self.set_wifi_country(country)
        if not target_ssid:
            return {"ok": False, "error": "Wi-Fi SSID cannot be empty."}
        if shutil.which("rfkill"):
            subprocess.run(["rfkill", "unblock", "wifi"], capture_output=True, timeout=3, check=False)
        if shutil.which("nmcli"):
            was_off = (
                subprocess.run(
                    ["nmcli", "radio", "wifi"], capture_output=True, text=True, timeout=3, check=False
                ).stdout.strip().lower()
                == "disabled"
            )
            subprocess.run(
                self._priv(["nmcli", "radio", "wifi", "on"]),
                capture_output=True,
                timeout=5,
                check=False,
            )
            if was_off:
                subprocess.run(
                    ["nmcli", "dev", "wifi", "rescan"],
                    capture_output=True,
                    timeout=8,
                    check=False,
                )

        # If no password was supplied, try bringing up an existing saved profile first
        if not password and shutil.which("nmcli"):
            existing = self._find_wifi_nm_connection(self.find_wifi_interface(), ssid=target_ssid)
            if existing == target_ssid:
                up_res = subprocess.run(
                    self._priv(["nmcli", "connection", "up", target_ssid]),
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
                if up_res.returncode == 0:
                    if band in {"2.4ghz", "5ghz"}:
                        self.set_wifi_band(band, ssid=target_ssid)
                    return {"ok": True, "output": (up_res.stdout or up_res.stderr).strip()}

        cmd = ["nmcli", "dev", "wifi", "connect", target_ssid]
        if password:
            cmd.extend(["password", password])
        try:
            res = subprocess.run(self._priv(cmd), capture_output=True, text=True, timeout=25, check=False)
            out = (res.stdout or res.stderr).strip()
            # Recover from a stale/broken NM profile missing 802-11-wireless-security.key-mgmt
            if res.returncode != 0 and "key-mgmt" in out:
                if password:
                    subprocess.run(
                        self._priv(["nmcli", "connection", "delete", target_ssid]),
                        capture_output=True,
                        timeout=5,
                        check=False,
                    )
                    res = subprocess.run(
                        self._priv(cmd), capture_output=True, text=True, timeout=25, check=False
                    )
                    out = (res.stdout or res.stderr).strip()
                else:
                    return {
                        "ok": False,
                        "error": (
                            "This Wi-Fi network requires a password (or its saved profile is missing "
                            "key-mgmt). Enter the Wi-Fi password and click Save & Connect Wi-Fi."
                        ),
                    }
            ok = res.returncode == 0
            if ok and band in {"2.4ghz", "5ghz"}:
                self.set_wifi_band(band, ssid=target_ssid)
            return {"ok": ok, "output": out}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    _BAND_TO_NM: ClassVar[dict[str, str]] = {"auto": "", "2.4ghz": "bg", "5ghz": "a"}
    _NM_TO_BAND: ClassVar[dict[str, str]] = {"": "auto", "--": "auto", "bg": "2.4ghz", "a": "5ghz"}

    def get_wifi_radio_status(self, cfg: NetworkConfig) -> dict[str, object]:
        """Return live Wi-Fi radio state, configured band lock, and live frequency."""
        iface = self.find_wifi_interface()
        wifi_enabled: bool | None = None
        if shutil.which("nmcli"):
            try:
                res = subprocess.run(
                    ["nmcli", "radio", "wifi"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                out = (res.stdout or "").strip().lower()
                if out in {"enabled", "disabled"}:
                    wifi_enabled = out == "enabled"
            except Exception:
                logger.debug("nmcli radio wifi check failed", exc_info=True)
        if wifi_enabled is None:
            wifi_enabled = cfg.wifi_enabled

        live_freq_mhz: int | None = None
        live_band: str | None = None
        if iface and wifi_enabled and shutil.which("iw"):
            try:
                out = subprocess.run(
                    ["iw", "dev", iface, "link"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                ).stdout
                m = re.search(r"freq:\s*(\d+)", out, re.IGNORECASE)
                if m:
                    live_freq_mhz = int(m.group(1))
                    if 2400 <= live_freq_mhz < 2500:
                        live_band = "2.4 GHz"
                    elif 5000 <= live_freq_mhz < 5925:
                        live_band = "5 GHz"
                    elif live_freq_mhz >= 5925:
                        live_band = "6 GHz"
            except Exception:
                logger.debug("iw dev link failed", exc_info=True)

        band = cfg.wifi_band
        con = self._find_wifi_nm_connection(iface, ssid=cfg.wifi_ssid)
        if con and shutil.which("nmcli"):
            try:
                res = subprocess.run(
                    ["nmcli", "-g", "802-11-wireless.band", "connection", "show", con],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                raw = (res.stdout or "").strip().lower()
                if raw in self._NM_TO_BAND:
                    band = self._NM_TO_BAND[raw]
            except Exception:
                pass

        return {
            "available": bool(iface or shutil.which("nmcli")),
            "interface": iface,
            "wifi_enabled": wifi_enabled,
            "persisted_enabled": cfg.wifi_enabled,
            "band": band,
            "live_band": live_band,
            "live_freq_mhz": live_freq_mhz,
            "connection_name": con,
        }

    def set_wifi_radio(self, enabled: bool) -> dict[str, object]:
        """Enable or disable the Wi-Fi radio via NetworkManager (and rfkill)."""
        if not shutil.which("nmcli"):
            return {"ok": False, "error": "NetworkManager (nmcli) is not installed."}
        if enabled and shutil.which("rfkill"):
            subprocess.run(["rfkill", "unblock", "wifi"], capture_output=True, timeout=3, check=False)
        state = "on" if enabled else "off"
        try:
            res = subprocess.run(
                self._priv(["nmcli", "radio", "wifi", state]),
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if res.returncode != 0:
                return {"ok": False, "error": (res.stderr or res.stdout or "nmcli failed").strip()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        logger.info("Wi-Fi radio set to %s", state)
        return {"ok": True, "wifi_enabled": enabled}

    def set_wifi_band(self, band: str, ssid: str = "") -> dict[str, object]:
        """Lock Wi-Fi connection profile to auto, 2.4 GHz (bg), or 5 GHz (a)."""
        if band not in self._BAND_TO_NM:
            return {"ok": False, "error": f"Invalid Wi-Fi band: {band}"}
        if not shutil.which("nmcli"):
            return {"ok": False, "error": "NetworkManager (nmcli) is not installed."}
        iface = self.find_wifi_interface()
        con = self._find_wifi_nm_connection(iface, ssid=ssid)
        if not con:
            logger.info("Saved Wi-Fi band preference '%s' (no NM profile yet)", band)
            return {
                "ok": True,
                "band": band,
                "applied_now": False,
                "message": "Saved band preference; it will apply when you connect to a Wi-Fi network.",
            }
        nm_band = self._BAND_TO_NM[band]
        try:
            res = subprocess.run(
                self._priv(["nmcli", "connection", "modify", con, "802-11-wireless.band", nm_band]),
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if res.returncode != 0:
                return {"ok": False, "error": (res.stderr or res.stdout or "nmcli modify failed").strip()}
            active = self._find_nm_connection(iface) if iface else None
            if active == con:
                subprocess.run(
                    self._priv(["nmcli", "connection", "up", con]),
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        logger.info("Wi-Fi band on profile '%s' set to %s (nm=%r)", con, band, nm_band)
        return {"ok": True, "band": band, "applied_now": True, "connection_name": con}

    def _find_wifi_nm_connection(self, interface: str | None, ssid: str = "") -> str | None:
        if interface:
            active = self._find_nm_connection(interface)
            if active:
                return active
        try:
            res = subprocess.run(
                ["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            wifi_cons: list[str] = []
            for line in res.stdout.splitlines():
                parts = line.rsplit(":", 1)
                if len(parts) == 2 and parts[1] == "802-11-wireless":
                    wifi_cons.append(parts[0])
            if ssid and ssid in wifi_cons:
                return ssid
            if wifi_cons:
                return wifi_cons[0]
        except Exception:
            pass
        return None

    @staticmethod
    def _find_nm_connection(interface: str) -> str | None:
        try:
            res = subprocess.run(
                ["nmcli", "-t", "-f", "NAME,DEVICE", "connection", "show", "--active"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            for line in res.stdout.splitlines():
                parts = line.split(":")
                if len(parts) == 2 and parts[1] == interface:
                    return parts[0]
        except Exception:
            pass
        return None
