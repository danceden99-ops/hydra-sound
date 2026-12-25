"""Who may talk to the web interface and the API: this box's own network, and no other website.

Hydra Sound has no password. Instead:
* only addresses on the same subnet as this box's network card(s) are answered (and the box itself),
  plus any network listed in Settings (``network.extra_networks``);
* a page from another website open in a browser on this network is refused: its requests carry that
  site's name in ``Origin``, or (DNS rebinding) in ``Host``.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import time
from pathlib import Path
from urllib.parse import urlsplit

import psutil

logger = logging.getLogger(__name__)

SYS_NET = Path("/sys/class/net")
RESOLV_CONF = Path("/etc/resolv.conf")
CACHE_S = 10.0  # DHCP can bring an address later, or change it
REFUSED_LOG_S = 600.0
# Tunnels, containers and virtual machines are not the local network.
_VIRTUAL_RE = re.compile(r"^(lo|docker|br-|veth|virbr|wg|tun|tap|tailscale|zt|ppp|dummy)")
_LOCAL_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".localdomain")
_SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
_cache: dict = {"at": -1e9, "nets": []}


def parse_networks(text: str) -> list:
    """"192.168.5.0/24, 10.8.0.2" as networks. Raises ValueError with a readable reason."""
    out = []
    for part in re.split(r"[,\s]+", text or ""):
        if not part:
            continue
        try:
            out.append(ipaddress.ip_network(part, strict=False))
        except ValueError as exc:
            raise ValueError(f"'{part}' is not a network such as 192.168.5.0/24") from exc
    return out


def interface_networks(sys_net: Path = SYS_NET) -> list:
    """The subnets of the wired and Wi-Fi network cards."""
    physical, other = [], []
    for name, addrs in psutil.net_if_addrs().items():
        if _VIRTUAL_RE.match(name):
            continue
        for a in addrs:
            if a.family not in (socket.AF_INET, socket.AF_INET6) or not a.netmask:
                continue
            try:
                ip = ipaddress.ip_address(a.address.split("%", 1)[0])
                bits = int(ipaddress.ip_address(a.netmask)).bit_count()
                net = ipaddress.ip_network(f"{ip}/{bits}", strict=False)
            except ValueError:
                continue
            if ip.is_loopback:
                continue
            (physical if (sys_net / name / "device").exists() else other).append(net)
    return physical or other


def local_networks() -> list:
    now = time.monotonic()
    if now - _cache["at"] > CACHE_S:
        try:
            _cache["nets"] = interface_networks()
        except Exception as exc:  # keep what was known
            logger.warning("[access] the network cards could not be read: %s", exc)
        _cache["at"] = now
    return _cache["nets"]


def address_allowed(host: str, extra: str = "") -> bool:
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return True  # not a network connection (unix socket, test client)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip.is_loopback:
        return True
    try:
        allowed = parse_networks(extra)
    except ValueError:
        allowed = []
    return any(ip.version == n.version and ip in n for n in [*local_networks(), *allowed])


def _search_domains() -> list[str]:
    try:
        text = RESOLV_CONF.read_text(encoding="utf-8")
    except OSError:
        return []
    return [d.lower().strip(".") for m in re.finditer(r"^(?:search|domain)\s+(.+)$", text, re.MULTILINE) for d in m.group(1).split()]


def _name(netloc: str) -> str:
    return (urlsplit(f"//{netloc}").hostname or "").lower().rstrip(".")


def host_allowed(host_header: str) -> bool:
    """The name the browser used must be an address or a local name, never some website's."""
    name = _name(host_header)
    if not name or "." not in name or name.endswith(_LOCAL_SUFFIXES):
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return any(name.endswith(f".{d}") for d in _search_domains() if d)


def origin_allowed(headers: dict[str, str]) -> bool:
    """False for a request sent by another website's page."""
    if headers.get("sec-fetch-site") == "cross-site":
        return False
    origin = headers.get("origin")
    if origin is None:
        return True  # a program, a remote control or another Hydra box
    return bool(origin != "null" and urlsplit(origin).netloc.lower() == headers.get("host", "").lower())


class LanGuard:
    """ASGI middleware for HTTP and WebSocket connections."""

    def __init__(self, app, get_config) -> None:
        self.app = app
        self.get_config = get_config
        self._logged: dict[str, float] = {}

    def _refusal(self, scope) -> str:
        cfg = self.get_config()
        client = (scope.get("client") or ("", 0))[0] or ""
        if not address_allowed(client, cfg.network.extra_networks if cfg is not None else ""):
            nets = ", ".join(str(n) for n in local_networks() if n.version == 4) or "unknown"
            return f"This box only accepts connections from its own network ({nets})."
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        if not host_allowed(headers.get("host", "")):
            return "Open this box by its IP address or its .local name."
        if (scope["type"] == "websocket" or scope["method"] not in _SAFE_METHODS) and not origin_allowed(headers):
            return "Requests from another website are not accepted."
        return ""

    def _log(self, scope, why: str) -> None:
        client = (scope.get("client") or ("?", 0))[0]
        now = time.monotonic()
        if now - self._logged.get(client, -1e9) < REFUSED_LOG_S:
            return
        if len(self._logged) > 200:
            self._logged.clear()
        self._logged[client] = now
        logger.warning("[access] refused %s from %s: %s", scope.get("path"), client, why)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket") or not (why := self._refusal(scope)):
            await self.app(scope, receive, send)
            return
        self._log(scope, why)
        if scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.close", "code": 1008})
            return
        body = json.dumps({"detail": why}).encode()
        await send({"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})
