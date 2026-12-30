"""Phase 2: Multi-node fleet health & PTP/AES67 sync table collection (read-only)."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from app.config import HydraConfig


async def _fetch_follower_status(ip: str, port: int) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            res = await client.get(f"http://{ip}:{port}/api/status")
            if res.status_code != 200:
                return {"reachable": False, "error": f"HTTP {res.status_code}"}
            data = res.json()
            health = data.get("health") if isinstance(data, dict) else {}
            if not isinstance(health, dict):
                health = {}
            ov = health.get("overall")
            return {
                "reachable": True,
                "overall": ov.get("status") if isinstance(ov, dict) else (ov or "ok"),
                "cpu_percent": health.get("cpu_percent"),
                "temperature_c": health.get("temperature_c"),
                "throttled": health.get("throttled") or "0x0",
            }
    except httpx.TimeoutException:
        return {"reachable": False, "error": "timeout"}
    except Exception as exc:
        return {"reachable": False, "error": str(exc)[:60]}


async def collect_fleet_snapshot(
    cfg: HydraConfig,
    *,
    master_version: str = "",
    follower_timings: list[tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Build consolidated fleet rows for the digest (Master + known followers)."""
    timing_map = dict(follower_timings or [])
    rows: list[dict[str, Any]] = [
        {
            "name": (cfg.cluster.unit_name or cfg.renderers.device_name or "master"),
            "role": "Master Orchestrator",
            "ip": "local",
            "status": "online",
            "version": master_version or "unknown",
            "parity": "Current",
            "sync_note": "Grandmaster" if cfg.ptp.enabled else "PTP off",
            "cpu_percent": None,
            "temperature_c": None,
            "throttled": "0x0",
        }
    ]
    if cfg.cluster.role != "leader":
        return rows

    followers = [f for f in cfg.cluster.known_followers if (f.ip or "").strip()]
    fetched = await asyncio.gather(*(_fetch_follower_status(f.ip, f.port) for f in followers))
    for f, live in zip(followers, fetched):
        fv = (f.git_tag or f.app_version or "unknown").strip()
        name = f.name or f.ip
        if master_version and fv not in ("unknown", master_version):
            parity = f"Lagging ({fv})"
        else:
            parity = "Current"
        rows.append(
            {
                "name": name,
                "role": "Follower",
                "ip": f.ip,
                "status": f.status,
                "version": fv,
                "parity": parity,
                "sync_note": timing_map.get(name) or live.get("error") or ("online" if live.get("reachable") else "offline"),
                "cpu_percent": live.get("cpu_percent"),
                "temperature_c": live.get("temperature_c"),
                "throttled": live.get("throttled") or "0x0",
            }
        )
    return rows
