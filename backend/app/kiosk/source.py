"""Which box is the main one, and what it says.

A display can be plugged into any box. A rear sub box asks its Master, a follower asks its Leader, and
every other box answers for itself. When the box that is asked has a main box of its own, it passes
that one's answer on, so all displays show the same.
"""

from __future__ import annotations

import logging
import time

import httpx

from app.config import HydraConfig
from app.kiosk import status

logger = logging.getLogger(__name__)

MAX_HOPS = 2
PATIENCE_S = 10.0  # one lost answer is no reason to change the picture


def main_box(state, cfg: HydraConfig) -> tuple[str, str] | None:
    """(name, address) of the box to ask, or None: this one. An empty address: not found yet."""
    if cfg.system.node_role == "slave_dba":
        ip = cfg.dba.paired_master_ip
        return ("the master", f"http://{ip}:8000" if ip else _leader_url(state, cfg))
    if cfg.cluster.role == "follower":
        cluster = getattr(state, "cluster_manager", None)
        found = cluster.current_leader() if cluster is not None else None
        return (found["name"], f"http://{found['ip']}:{found['port']}") if found else ("the leader", "")
    return None


def _leader_url(state, cfg: HydraConfig) -> str:
    """The cluster Leader's address, or "": this box follows none, or has not heard it yet."""
    cluster = getattr(state, "cluster_manager", None) if cfg.cluster.role == "follower" else None
    found = cluster.current_leader() if cluster is not None else None
    return f"http://{found['ip']}:{found['port']}" if found else ""


def _addresses(state, cfg: HydraConfig, url: str) -> list[str]:
    """Where to ask, in order. A rear sub box that follows a Leader has a second way to reach it, for
    when the address saved at pairing is out of date."""
    other = _leader_url(state, cfg) if cfg.system.node_role == "slave_dba" else ""
    return [u for u in dict.fromkeys((url, other)) if u]


def _message(name: str, text: str, detail: str, saver: bool) -> dict:
    return {"v": 1, "mode": "message", "name": name, "title": text, "detail": detail, "saver": saver, "saver_text": f"{text}"}


class MainBox:
    """Asks the main box, and remembers its last answer for a moment."""

    def __init__(self, now=time.monotonic) -> None:
        self._now = now
        self._url, self._last, self._good = "", None, None
        self._answered = ""
        self._lost_since: float | None = None

    @property
    def answered(self) -> str:
        """The address the last good answer came from."""
        return self._answered

    async def screen(self, state, cfg: HydraConfig, hops: int = 0) -> dict | None:
        """The main box's answer, or None when this box answers itself."""
        found = main_box(state, cfg) if hops < MAX_HOPS else None
        if found is None:
            return None
        name, url = found
        if url != self._url:
            self._url, self._last, self._good, self._lost_since, self._answered = url, None, None, None, ""
        tried = _addresses(state, cfg, url)
        for address in tried:
            try:
                async with httpx.AsyncClient(timeout=2.5) as client:
                    res = await client.get(f"{address}/api/kiosk/screen", params={"hops": hops + 1})
                if res.status_code == 404:
                    self._lost_since = self._lost_since or self._now()
                    return self._lost(name, "needs a newer Hydra Sound version", "Update it under Maintain, Updates.")
                res.raise_for_status()
                data = res.json()
                if isinstance(data, dict) and data.get("mode") in ("status", "message"):
                    self._last, self._good, self._lost_since = data, self._now(), None
                    self._answered = address
                    return data
            except (httpx.HTTPError, ValueError) as exc:
                logger.debug("status screen: %s does not answer at %s: %s", name, address, exc)
        why = f"Is {name} switched on and connected to the network?"
        if tried:
            why += " Asked at " + " and ".join(u.removeprefix("http://") for u in tried) + "."
        else:
            why = f"This box has no address for {name}. Pair them again on the master's Network page."
        if self._last is not None and self._now() - self._good < PATIENCE_S:
            return self._last
        self._lost_since = self._lost_since or self._now()
        return self._lost(name, "does not answer", why)

    def _lost(self, name: str, what: str, detail: str) -> dict:
        text = f"{name[0].upper()}{name[1:]} {what}"
        return _message(name, text, detail, self._now() - self._lost_since >= status.IDLE_S)

    async def art(self, state, cfg: HydraConfig, art: str, hops: int = 0) -> bytes | None:
        """The cover from the main box, or None when this box has it itself."""
        found = main_box(state, cfg) if hops < MAX_HOPS else None
        if found is None:
            return None
        address = self._answered or found[1]
        if not address:
            return b""
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                res = await client.get(f"{address}/api/kiosk/art/{art}", params={"hops": hops + 1})
            return res.content if res.status_code == 200 and len(res.content) <= status.MAX_ART else b""
        except httpx.HTTPError:
            return b""
