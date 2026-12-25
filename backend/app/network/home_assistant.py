"""Home Assistant REST API push integration for Master and Slave nodes."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_HEALTH_STATES = {"green": "good", "yellow": "degraded", "red": "problem"}


def sanitize_entity_prefix(prefix: str, node_role: str = "standalone") -> str:
    """Return a valid Home Assistant entity_id slug, differentiating Slave if default."""
    cleaned = re.sub(r"[^a-z0-9_]+", "_", (prefix or "hydrasound").strip().lower()).strip("_")
    if not cleaned:
        cleaned = "hydrasound"
    if node_role == "slave_dba" and cleaned == "hydrasound":
        return "hydrasound_slave"
    return cleaned


def build_ha_entities(app_state: Any) -> list[tuple[str, dict[str, Any]]]:
    """Build Home Assistant REST `/api/states/<entity_id>` payloads from app state."""
    cfg = app_state.config_store.get()
    role = cfg.system.node_role
    prefix = sanitize_entity_prefix(cfg.home_assistant.entity_prefix, role)
    friendly_base = "Hydra Sound (DBA Slave)" if role == "slave_dba" else "Hydra Sound"

    orchestrator = getattr(app_state, "orchestrator", None)
    stream = getattr(orchestrator, "stream", None)
    play_state = getattr(stream, "state", "idle") or "idle"
    if play_state not in ("playing", "paused", "idle"):
        play_state = "idle"

    active_preset = cfg.eq.get_active_preset() if hasattr(cfg, "eq") else None
    mp_attrs: dict[str, Any] = {
        "friendly_name": friendly_base,
        "source": getattr(stream, "source", "") or None,
        "media_title": getattr(stream, "title", "") or None,
        "media_artist": getattr(stream, "artist", "") or None,
        "media_album_name": getattr(stream, "album", "") or None,
        "entity_picture": getattr(stream, "artwork_url", "") or None,
        "volume_level": round(max(0.0, min(1.0, cfg.volume.current_volume / 100.0)), 3),
        "is_volume_muted": bool(cfg.volume.muted),
        "volume_mode": cfg.volume.mode,
        "sample_rate_hz": getattr(stream, "sample_rate", None),
        "bit_depth": getattr(stream, "bit_depth", None),
        "output_format": getattr(stream, "output_format", "") or None,
        "room_eq_preset": active_preset.name if active_preset else "Off",
        "node_role": role,
        "supported_features": 0,
    }
    profile = cfg.profiles.get(cfg.profiles.active_id) if cfg.profiles.enabled else None
    mp_attrs["profile"] = profile.id if profile else "off"
    entities: list[tuple[str, dict[str, Any]]] = [
        (f"media_player.{prefix}", {"state": play_state, "attributes": mp_attrs})
    ]

    # Active DSP profile ("off" while profiles are disabled), for dashboards and automations.
    entities.append(
        (
            f"sensor.{prefix}_profile",
            {
                "state": profile.id if profile else "off",
                "attributes": {
                    "friendly_name": f"{friendly_base} Profile",
                    "profile_name": profile.name if profile else "Off",
                    "available_profiles": [p.id for p in cfg.profiles.profiles] if cfg.profiles.enabled else [],
                },
            },
        )
    )

    # Health sensor (populated every 2s by _health_watch)
    snap = getattr(app_state, "last_audio_health", None)
    if isinstance(snap, dict):
        overall = snap.get("overall") or {}
        load = (snap.get("camilladsp") or {}).get("processing_load")
        entities.append(
            (
                f"sensor.{prefix}_health",
                {
                    # Home Assistant wants one short word as the state.
                    "state": _HEALTH_STATES.get(overall.get("level"), "good"),
                    "attributes": {
                        "friendly_name": f"{friendly_base} Health",
                        "xruns": (snap.get("xruns") or {}).get("total", 0),
                        "temp_c": snap.get("temperature_c"),
                        "camilladsp_load": load,
                        "issues": [i.get("message", "") for i in overall.get("issues", [])],
                    },
                },
            )
        )

    # DBA / PTP status sensor when running as Master or Slave
    if role in ("master", "slave_dba"):
        ptp_mgr = getattr(app_state, "ptp_manager", None)
        ptp_st = ptp_mgr.get_status_dict().get("status", {}) if ptp_mgr else {}
        dba_attrs: dict[str, Any] = {
            "friendly_name": f"{friendly_base} DBA",
            "node_role": role,
            "ptp_lock_state": ptp_st.get("lock_state"),
            "ptp_offset_ns": ptp_st.get("offset_ns"),
            "rear_delay_ms": cfg.dba.rear_delay_ms,
            "absorption_trim_db": cfg.dba.absorption_trim_db,
            "lowpass_hz": cfg.dba.lowpass_hz,
            "polarity_inverted": cfg.dba.polarity_inverted,
        }
        if role == "master":
            sh_mon = getattr(app_state, "slave_health", None)
            sh = sh_mon.get_status() if sh_mon else {}
            tx = getattr(app_state, "aes67_tx", None)
            tx_st = tx.get_status() if tx else {}
            dba_state = "active" if (cfg.dba.enabled and tx_st.get("running")) else "standby"
            dba_attrs.update(
                {
                    "slave_ip": cfg.dba.paired_slave_ip or None,
                    "slave_online": bool(sh.get("online")),
                    "slave_ptp_lock": sh.get("ptp_lock_state"),
                    "slave_aes67_status": sh.get("aes67_status"),
                    "aes67_tx_running": bool(tx_st.get("running")),
                    "aes67_tx_packets": tx_st.get("packets_sent", 0),
                }
            )
        else:
            aes_r = orchestrator.renderers.get("aes67") if orchestrator else None
            aes_st = aes_r.connection_status if aes_r else "stopped"
            dba_state = "receiving" if aes_st == "connected" else "listening"
            dba_attrs.update(
                {
                    "master_ip": cfg.dba.paired_master_ip or None,
                    "aes67_status": aes_st,
                }
            )
        entities.append((f"sensor.{prefix}_dba", {"state": dba_state, "attributes": dba_attrs}))

    return entities


async def test_home_assistant_connection(
    url: str, token: str, verify_ssl: bool = True
) -> dict[str, Any]:
    """Verify connectivity and authentication against a Home Assistant server."""
    base_url = url.strip().rstrip("/")
    if not base_url or not token.strip():
        return {"ok": False, "error": "Home Assistant URL and Long-Lived Access Token are required."}
    headers = {"Authorization": f"Bearer {token.strip()}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=5.0, verify=verify_ssl) as client:
            resp = await client.get(f"{base_url}/api/", headers=headers)
            if resp.status_code == 200:
                data = resp.json() if resp.content else {}
                return {"ok": True, "message": data.get("message", "API running.")}
            return {"ok": False, "error": f"HTTP {resp.status_code}: {resp.text[:160]}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


class HomeAssistantPusher:
    """Background task that pushes Hydra Sound entity states to Home Assistant."""

    def __init__(self, app_state: Any) -> None:
        self._app_state = app_state
        self._task: asyncio.Task | None = None
        self._last_sent: dict[str, tuple[dict[str, Any], float]] = {}
        self._last_error: str | None = None
        self._last_push_ts: float | None = None
        self._pushed_count: int = 0
        self._force_push = asyncio.Event()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def trigger_now(self) -> None:
        """Request an immediate push on the next loop wake."""
        self._last_sent.clear()
        self._force_push.set()

    def get_status(self) -> dict[str, Any]:
        return {
            "last_push_ts": self._last_push_ts,
            "last_error": self._last_error,
            "pushed_count": self._pushed_count,
        }

    async def push_once(self, force: bool = False) -> dict[str, Any]:
        cfg = self._app_state.config_store.get().home_assistant
        if not cfg.enabled or not cfg.url.strip() or not cfg.token.strip():
            return {"ok": False, "error": "Home Assistant push is disabled or missing URL/token."}

        base_url = cfg.url.strip().rstrip("/")
        headers = {"Authorization": f"Bearer {cfg.token.strip()}", "Content-Type": "application/json"}
        now = time.time()
        entities = build_ha_entities(self._app_state)
        to_send: list[tuple[str, dict[str, Any]]] = []
        for entity_id, payload in entities:
            prev = self._last_sent.get(entity_id)
            if force or prev is None or prev[0] != payload or (now - prev[1]) >= cfg.push_interval_s:
                to_send.append((entity_id, payload))

        if not to_send:
            return {"ok": True, "pushed": 0}

        try:
            async with httpx.AsyncClient(timeout=5.0, verify=cfg.verify_ssl) as client:
                for entity_id, payload in to_send:
                    resp = await client.post(
                        f"{base_url}/api/states/{entity_id}",
                        headers=headers,
                        json=payload,
                    )
                    if resp.status_code not in (200, 201):
                        raise RuntimeError(f"HTTP {resp.status_code} for {entity_id}: {resp.text[:160]}")
                    self._last_sent[entity_id] = (payload, now)
            if self._last_error is not None:
                logger.info("Home Assistant REST push recovered (%s).", base_url)
            self._last_error = None
            self._last_push_ts = now
            self._pushed_count += len(to_send)
            return {"ok": True, "pushed": len(to_send)}
        except Exception as exc:
            err = str(exc)
            if err != self._last_error:
                logger.warning("Home Assistant REST push failed (%s): %s", base_url, err)
            self._last_error = err
            return {"ok": False, "error": err}

    async def _run_loop(self) -> None:
        while True:
            try:
                cfg = self._app_state.config_store.get().home_assistant
                if cfg.enabled and cfg.url.strip() and cfg.token.strip():
                    force = self._force_push.is_set()
                    self._force_push.clear()
                    await self.push_once(force=force)
                    wait_s = 2.0
                else:
                    self._force_push.clear()
                    wait_s = 5.0
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._force_push.wait(), timeout=wait_s)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Home Assistant pusher loop error: %s", exc)
                await asyncio.sleep(5.0)
