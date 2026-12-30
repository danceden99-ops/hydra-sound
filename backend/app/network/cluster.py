"""Multi-unit LAN Leader / Follower discovery, status sync, updates, and profile linkage."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import struct
import threading
import time
from typing import Any

import httpx
from app.audio.profiles import movie_profile
from app.config import ClusterFollowerRecord, ConfigStore, HydraConfig
from app.network.dba_discovery import get_node_uuid
from app.network.output_status import describe_output, output_status

logger = logging.getLogger(__name__)

CLUSTER_BEACON_GROUP = "239.69.10.253"
CLUSTER_BEACON_PORT = 5360
BEACON_INTERVAL_S = 4.0
FOLLOWER_OFFLINE_AFTER_S = 35.0
POLL_INTERVAL_S = 12.0


def get_unit_name(cfg: HydraConfig) -> str:
    """Return this unit's single consolidated LAN Network name."""
    return (
        (cfg.network.hostname or "").strip()
        or (cfg.cluster.unit_name or "").strip()
        or (cfg.renderers.device_name or "").strip()
        or socket.gethostname()
    )


def build_self_summary(
    cfg: HydraConfig,
    version_info: dict[str, Any] | None = None,
    ip_address: str = "",
    renderers: dict[str, dict] | None = None,
) -> dict[str, Any]:
    """Return this node's compact identity, version, and profile summary."""
    ver = version_info or {}
    profs = [
        {"id": p.id, "name": p.name}
        for p in (cfg.profiles.profiles or [])
    ]
    out = output_status(cfg, renderers)
    timing = str(((renderers or {}).get("aes67") or {}).get("timing") or "")[:200]
    return {
        **({"sub_timing": timing} if timing else {}),
        **({"audio_output": out} if out else {}),
        "uuid": get_node_uuid(cfg.system.node_uuid),
        "role": cfg.cluster.role,
        "name": get_unit_name(cfg),
        "ip": ip_address,
        "port": int(cfg.cluster.port or 8000),
        "app_version": str(ver.get("app_version") or ""),
        "git_tag": str(ver.get("git_tag") or ""),
        "install_profile": cfg.system.install_profile,
        "available_profiles": profs,
        "active_profile_id": str(cfg.profiles.active_id or "") if cfg.profiles.enabled else "",
        "profiles_enabled": bool(cfg.profiles.enabled),
        "movie_mode": movie_profile(cfg),  # the equipment-room box follows this
    }


def merge_follower_beacon(
    known: list[ClusterFollowerRecord],
    payload: dict[str, Any],
    sender_ip: str,
    now: float | None = None,
) -> tuple[list[ClusterFollowerRecord], bool]:
    """Insert or update a follower record from a beacon or poll reply.

    Returns ``(updated_list, changed)``. Automatically re-adds a previously
    deleted follower when it is discovered again.
    """
    uid = str(payload.get("uuid") or "").strip()
    if not uid:
        return known, False
    ts = now if now is not None else time.time()
    out_info = payload.get("audio_output")
    out_info = out_info if isinstance(out_info, dict) else {}
    out_state = str(out_info.get("status") or "")
    rec = ClusterFollowerRecord(
        uuid=uid,
        name=str(payload.get("name") or payload.get("hostname") or sender_ip),
        ip=str(payload.get("ip") or sender_ip),
        port=int(payload.get("port") or 8000),
        app_version=str(payload.get("app_version") or ""),
        git_tag=str(payload.get("git_tag") or ""),
        available_profiles=list(payload.get("available_profiles") or []),
        active_profile_id=str(payload.get("active_profile_id") or ""),
        status="online",
        last_seen=ts,
        output_name=str(out_info.get("name") or "")[:80],
        output_device=str(out_info.get("device") or "")[:40],
        output_status=out_state if out_state in ("ready", "error") else "",
        output_detail=str(out_info.get("detail") or "")[:120],
    )
    out = list(known)
    for i, existing in enumerate(out):
        if existing.uuid == uid:
            changed = (
                existing.name != rec.name
                or existing.ip != rec.ip
                or existing.port != rec.port
                or existing.app_version != rec.app_version
                or existing.git_tag != rec.git_tag
                or existing.available_profiles != rec.available_profiles
                or existing.active_profile_id != rec.active_profile_id
                or existing.status != "online"
                or existing.output_name != rec.output_name
                or existing.output_device != rec.output_device
                or existing.output_status != rec.output_status
                or existing.output_detail != rec.output_detail
            )
            out[i] = rec
            return out, changed
    out.append(rec)
    return out, True


def matching_profile_links(
    cfg: HydraConfig,
    leader_profile_id: str,
) -> list[tuple[ClusterFollowerRecord, str]]:
    """Return ``(follower_record, target_follower_profile_id)`` pairs for a leader profile switch."""
    results: list[tuple[ClusterFollowerRecord, str]] = []
    seen: set[str] = set()
    # Specific UUID rules win over wildcard "*" rules
    ordered = sorted(
        cfg.cluster.profile_links,
        key=lambda lnk: 1 if lnk.follower_uuid == "*" else 0,
    )
    for lnk in ordered:
        if lnk.leader_profile_id != leader_profile_id or not lnk.follower_profile_id:
            continue
        targets = (
            cfg.cluster.known_followers
            if lnk.follower_uuid == "*"
            else [f for f in cfg.cluster.known_followers if f.uuid == lnk.follower_uuid]
        )
        for follower in targets:
            if follower.uuid in seen:
                continue
            seen.add(follower.uuid)
            results.append((follower, lnk.follower_profile_id))
    return results


class ClusterManager:
    """Manages LAN beacon advertising, discovery, leader polling, and follower commands."""

    def __init__(self, config_store: ConfigStore, version_getter=None, renderers_getter=None) -> None:
        self._store = config_store
        self._renderers_getter = renderers_getter or (lambda: None)
        self._logged: dict[str, str] = {}  # follower uuid -> the status line last written to the log
        # follower uuid -> (name, AES67 timing, when heard). It changes all the time: not saved.
        self._timings: dict[str, tuple[str, str, float]] = {}
        self._version_getter = version_getter or dict
        self._stop_event = threading.Event()
        self._beacon_thread: threading.Thread | None = None
        self._listen_thread: threading.Thread | None = None
        self._poll_task: asyncio.Task | None = None
        self._lock = threading.Lock()
        self._other_leaders: dict[str, dict[str, Any]] = {}
        self._last_action_results: dict[str, dict[str, Any]] = {}

    def self_summary(self, cfg: HydraConfig) -> dict[str, Any]:
        """What this box tells the Leader about itself."""
        try:
            renderers = self._renderers_getter()
        except Exception as exc:  # a status problem must not stop the beacon
            logger.debug("[cluster] renderer status unavailable: %s", exc)
            renderers = None
        return build_self_summary(cfg, self._version_getter() or {}, renderers=renderers)

    def note_timing(self, payload: dict[str, Any], now: float | None = None) -> None:
        uid = str(payload.get("uuid") or "")
        if not uid:
            return
        text = str(payload.get("sub_timing") or "")[:200]
        if text:
            name = str(payload.get("name") or uid)[:80]
            self._timings[uid] = (name, text, time.time() if now is None else now)
        else:
            self._timings.pop(uid, None)

    def follower_timings(self, now: float | None = None) -> list[tuple[str, str]]:
        """(name, timing) for followers heard playing in the last FOLLOWER_OFFLINE_AFTER_S seconds."""
        ts = time.time() if now is None else now
        return sorted((n, t) for n, t, heard in list(self._timings.values()) if ts - heard < FOLLOWER_OFFLINE_AFTER_S)

    def log_follower(self, uid: str) -> None:
        """Write a follower's status to this (Leader's) log: the first time it is heard, then on changes."""
        rec = next((f for f in self._store.get().cluster.known_followers if f.uuid == uid), None)
        if rec is None or rec.status != "online":
            return
        profs = ", ".join(str(p.get("name") or p.get("id", "")) for p in rec.available_profiles) or "none"
        line = (
            f"name='{rec.name}' ip={rec.ip}:{rec.port} version={rec.git_tag or rec.app_version or 'unknown'} "
            f"status=online {describe_output(rec)} active={rec.active_profile_id or '-'} profiles=[{profs}]"
        )
        with self._lock:  # beacon thread and poll task both get here
            if self._logged.get(uid) == line:
                return
            self._logged[uid] = line
        level = logging.WARNING if rec.output_status == "error" else logging.INFO
        logger.log(level, "[cluster] follower status: %s", line)

    def my_uuid(self) -> str:
        return get_node_uuid(self._store.get().system.node_uuid)

    def start(self) -> None:
        self._stop_event.clear()
        cfg = self._store.get()
        logger.info(
            "[cluster] started: role=%s, name='%s', uuid=%s, followers=%d, profile_links=%d",
            cfg.cluster.role,
            get_unit_name(cfg),
            self.my_uuid(),
            len(cfg.cluster.known_followers),
            len(cfg.cluster.profile_links),
        )
        if not (self._beacon_thread and self._beacon_thread.is_alive()):
            self._beacon_thread = threading.Thread(
                target=self._beacon_loop, daemon=True, name="cluster-beacon"
            )
            self._beacon_thread.start()
        if not (self._listen_thread and self._listen_thread.is_alive()):
            self._listen_thread = threading.Thread(
                target=self._listen_loop, daemon=True, name="cluster-listen"
            )
            self._listen_thread.start()
        if self._poll_task is None or self._poll_task.done():
            try:
                loop = asyncio.get_running_loop()
                self._poll_task = loop.create_task(self._poll_loop())
            except RuntimeError:
                pass

    def stop(self) -> None:
        self._stop_event.set()
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
        self._poll_task = None

    def get_conflicting_leaders(self, max_age_s: float = 20.0) -> list[dict[str, Any]]:
        now = time.time()
        me = self.my_uuid()
        with self._lock:
            return [
                dict(info)
                for uid, info in self._other_leaders.items()
                if uid != me and (now - float(info.get("last_seen", 0.0))) <= max_age_s
            ]

    def current_leader(self) -> dict[str, Any] | None:
        """The Leader this box heard last, also when it is quiet now. None: none since Hydra started."""
        with self._lock:
            found = max(self._other_leaders.values(), key=lambda x: float(x.get("last_seen", 0.0)), default=None)
            return dict(found) if found else None

    def _beacon_loop(self) -> None:
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        except OSError as exc:
            logger.debug("Cluster beacon socket unavailable: %s", exc)
            return
        try:
            while not self._stop_event.is_set():
                try:
                    cfg = self._store.get()
                    if cfg.cluster.role in ("leader", "follower"):
                        summary = self.self_summary(cfg)
                        raw = json.dumps(summary, separators=(",", ":")).encode("utf-8")
                        sock.sendto(raw, (CLUSTER_BEACON_GROUP, CLUSTER_BEACON_PORT))
                except OSError:
                    pass
                self._stop_event.wait(BEACON_INTERVAL_S)
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _listen_loop(self) -> None:
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", CLUSTER_BEACON_PORT))
            mreq = struct.pack(
                "4s4s",
                socket.inet_aton(CLUSTER_BEACON_GROUP),
                socket.inet_aton("0.0.0.0"),
            )
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            sock.settimeout(1.0)
        except OSError as exc:
            logger.debug("Cluster listener unavailable: %s", exc)
            if sock:
                sock.close()
            return

        try:
            while not self._stop_event.is_set():
                try:
                    data, addr = sock.recvfrom(4096)
                except TimeoutError:
                    continue
                except OSError:
                    break
                try:
                    payload = json.loads(data.decode("utf-8"))
                except Exception:
                    continue
                if not isinstance(payload, dict):
                    continue
                uid = str(payload.get("uuid") or "").strip()
                role = str(payload.get("role") or "")
                sender_ip = addr[0]
                if not uid or uid == self.my_uuid():
                    continue
                now = time.time()
                if role == "leader":
                    with self._lock:
                        is_new = uid not in self._other_leaders
                        self._other_leaders[uid] = {
                            "uuid": uid,
                            "name": str(payload.get("name") or sender_ip),
                            "ip": sender_ip,
                            "port": int(payload.get("port") or 8000),
                            "app_version": str(payload.get("app_version") or ""),
                            "movie_mode": payload.get("movie_mode") is True,
                            "last_seen": now,
                        }
                    if is_new and self._store.get().cluster.role == "leader":
                        logger.warning(
                            "[cluster] conflicting Leader detected on LAN: '%s' (%s, v%s)",
                            payload.get("name") or sender_ip,
                            sender_ip,
                            payload.get("app_version") or "?",
                        )
                elif role == "follower":
                    cfg = self._store.get()
                    if cfg.cluster.role == "leader":
                        updated, changed = merge_follower_beacon(
                            cfg.cluster.known_followers, payload, sender_ip, now=now
                        )
                        cfg.cluster.known_followers = updated
                        if changed:
                            self._store.save(cfg)
                        self.note_timing(payload)
                        self.log_follower(uid)
        finally:
            try:
                sock.close()
            except OSError:
                pass

    async def poll_followers_once(self) -> list[dict[str, Any]]:
        """HTTP-poll all known followers and mark unreachable ones offline."""
        cfg = self._store.get()
        if cfg.cluster.role != "leader" or not cfg.cluster.known_followers:
            return []
        now = time.time()
        changed = False
        async with httpx.AsyncClient(timeout=3.0) as client:
            for i, follower in enumerate(list(cfg.cluster.known_followers)):
                url = f"http://{follower.ip}:{follower.port}/api/v2/cluster/self"
                try:
                    resp = await client.get(url)
                    if resp.status_code == 200:
                        data = resp.json()
                        updated, ch = merge_follower_beacon(
                            cfg.cluster.known_followers, data, follower.ip, now=now
                        )
                        cfg.cluster.known_followers = updated
                        changed = changed or ch
                        self.note_timing(data)
                        self.log_follower(str(data.get("uuid") or ""))
                        continue
                except Exception:
                    pass
                # Mark offline if unreachable / stale
                if follower.status != "offline" and (now - follower.last_seen) > 10.0:
                    cfg.cluster.known_followers[i] = follower.model_copy(
                        update={"status": "offline"}
                    )
                    self._logged.pop(follower.uuid, None)  # say its status again when it is back
                    logger.warning(
                        "[cluster] follower offline: name='%s' ip=%s:%d version=%s",
                        follower.name or follower.ip,
                        follower.ip,
                        follower.port,
                        follower.git_tag or follower.app_version or "unknown",
                    )
                    changed = True
        if changed:
            self._store.save(cfg)
        return [f.model_dump() for f in cfg.cluster.known_followers]

    async def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.sleep(POLL_INTERVAL_S)
                await self.poll_followers_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("[cluster] poll tick failed: %s", exc)

    def delete_follower(self, follower_uuid: str) -> bool:
        """Remove a follower from the summary list (it reappears if discovered again)."""
        cfg = self._store.get()
        before = len(cfg.cluster.known_followers)
        cfg.cluster.known_followers = [
            f for f in cfg.cluster.known_followers if f.uuid != follower_uuid
        ]
        if len(cfg.cluster.known_followers) != before:
            self._store.save(cfg)
            logger.info("[cluster] Deleted follower %s from summary.", follower_uuid)
            return True
        return False

    async def trigger_follower_update(self, follower_uuid: str, tag: str = "") -> dict[str, Any]:
        """Tell a follower to install the latest (or specified) Hydra Sound release."""
        cfg = self._store.get()
        follower = next(
            (f for f in cfg.cluster.known_followers if f.uuid == follower_uuid), None
        )
        if follower is None:
            return {"ok": False, "error": "Follower not found."}
        target_tag = (tag or "").strip()
        async with httpx.AsyncClient(timeout=60.0) as client:
            if not target_tag:
                try:
                    rel = await client.get(f"http://{follower.ip}:{follower.port}/api/system/releases")
                    if rel.status_code == 200:
                        items = rel.json()
                        if isinstance(items, list) and items:
                            target_tag = str(items[0].get("tag") or items[0].get("tag_name") or "").strip()
                    else:
                        logger.warning(
                            "[cluster] follower %s /api/system/releases returned HTTP %s",
                            follower.name,
                            rel.status_code,
                        )
                except Exception as exc:
                    logger.warning(
                        "[cluster] could not query follower %s releases (%s); falling back to leader",
                        follower.name,
                        exc,
                    )
            if not target_tag and cfg.system.github_repo.strip():
                try:
                    from app.system.monitor import list_github_releases

                    leader_items = await list_github_releases(cfg.system.github_repo)
                    if leader_items:
                        target_tag = str(leader_items[0].get("tag") or "").strip()
                        if target_tag:
                            logger.info(
                                "[cluster] follower %s using leader GitHub release tag %s",
                                follower.name,
                                target_tag,
                            )
                except Exception as exc:
                    logger.warning("[cluster] leader release lookup failed: %s", exc)
            if not target_tag:
                try:
                    vi = self._version_getter() or {}
                    leader_tag = str(vi.get("git_tag") or "").strip()
                    if leader_tag and leader_tag.lower() not in ("unknown", "none", "dev"):
                        target_tag = leader_tag
                        logger.info(
                            "[cluster] follower %s falling back to leader installed tag %s",
                            follower.name,
                            target_tag,
                        )
                except Exception:
                    pass
            if not target_tag:
                return {"ok": False, "error": "No release tag found to install (follower and leader release checks both returned empty)."}
            try:
                res = await client.post(
                    f"http://{follower.ip}:{follower.port}/api/system/install-release",
                    json={"tag": target_tag},
                )
                ok = res.status_code == 200
                body = res.json() if "application/json" in res.headers.get("content-type", "") else {"raw": res.text}
                out = {"ok": ok, "tag": target_tag, "follower": follower.name, "response": body}
                self._last_action_results[follower_uuid] = out
                logger.info(
                    "[cluster] follower update triggered: name='%s' ip=%s tag=%s ok=%s",
                    follower.name,
                    follower.ip,
                    target_tag,
                    ok,
                )
                return out
            except Exception as exc:
                logger.warning(
                    "[cluster] follower update failed: name='%s' ip=%s tag=%s error=%s",
                    follower.name,
                    follower.ip,
                    target_tag,
                    exc,
                )
                return {"ok": False, "error": f"Failed to reach follower {follower.name}: {exc}"}

    async def switch_follower_profile(
        self, follower_uuid: str, profile_id: str, reason: str = "leader"
    ) -> dict[str, Any]:
        """Tell an online follower to activate one of its defined profiles."""
        cfg = self._store.get()
        follower = next(
            (f for f in cfg.cluster.known_followers if f.uuid == follower_uuid), None
        )
        if follower is None:
            return {"ok": False, "error": "Follower not found."}
        url = f"http://{follower.ip}:{follower.port}/api/v2/profiles/activate"
        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                res = await client.post(url, json={"id": profile_id})
                ok = res.status_code == 200
                if ok:
                    cfg = self._store.get()  # settings may have changed while the follower answered
                    for i, f in enumerate(cfg.cluster.known_followers):
                        if f.uuid == follower_uuid:
                            cfg.cluster.known_followers[i] = f.model_copy(
                                update={"active_profile_id": profile_id, "status": "online"}
                            )
                            self._store.save(cfg)
                            break
                body = res.json() if "application/json" in res.headers.get("content-type", "") else {"raw": res.text}
                logger.info(
                    "[cluster] follower profile switch: name='%s' ip=%s profile=%s reason=%s ok=%s",
                    follower.name,
                    follower.ip,
                    profile_id,
                    reason,
                    ok,
                )
                return {"ok": ok, "follower": follower.name, "profile_id": profile_id, "response": body}
            except Exception as exc:
                logger.warning(
                    "[cluster] follower profile switch failed: name='%s' ip=%s profile=%s reason=%s error=%s",
                    follower.name,
                    follower.ip,
                    profile_id,
                    reason,
                    exc,
                )
                return {"ok": False, "error": f"Failed to reach follower {follower.name}: {exc}"}

    async def propagate_profile_change(self, leader_profile_id: str) -> list[dict[str, Any]]:
        """Trigger linked followers to switch profiles when the Leader changes profile."""
        cfg = self._store.get()
        if cfg.cluster.role != "leader":
            return []
        targets = matching_profile_links(cfg, leader_profile_id)
        if not targets:
            return []
        results: list[dict[str, Any]] = []
        for follower, target_prof in targets:
            if follower.status != "online":
                results.append(
                    {"ok": False, "follower": follower.name, "profile_id": target_prof, "error": "offline"}
                )
                continue
            res = await self.switch_follower_profile(
                follower.uuid, target_prof, reason=f"leader:{leader_profile_id}"
            )
            logger.info(
                "[cluster] Profile link %s -> follower '%s' (%s): ok=%s",
                leader_profile_id,
                follower.name,
                target_prof,
                res.get("ok"),
            )
            results.append(res)
        return results

    def get_status(self) -> dict[str, Any]:
        cfg = self._store.get()
        return {
            "self": self.self_summary(cfg),
            "config": cfg.cluster.model_dump(),
            "followers": [f.model_dump() for f in cfg.cluster.known_followers],
            "conflicting_leaders": self.get_conflicting_leaders(),
        }
