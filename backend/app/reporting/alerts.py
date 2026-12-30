"""Phase 3: Opt-in, rate-limited critical alerts with optional recovery follow-up."""

from __future__ import annotations

import logging
import time
from typing import Any

from app.config import HydraConfig
from app.reporting.delivery import deliver

logger = logging.getLogger(__name__)

DEFAULT_COOLDOWN_S = 3600.0  # 1 hour per alert key


class AlertManager:
    """Tracks active critical conditions and enforces per-key cooldowns."""

    def __init__(self, cooldown_s: float = DEFAULT_COOLDOWN_S) -> None:
        self.cooldown_s = cooldown_s
        self._last_sent: dict[str, float] = {}
        self._active: dict[str, str] = {}

    def _can_send(self, key: str, now: float) -> bool:
        prev = self._last_sent.get(key)
        return prev is None or (now - prev) >= self.cooldown_s

    def evaluate_conditions(self, cfg: HydraConfig, stats: dict[str, Any]) -> list[tuple[str, str]]:
        """Return currently active ``(key, message)`` critical alerts allowed by user opt-in."""
        rc = cfg.reporting
        active: list[tuple[str, str]] = []
        if rc.alert_follower_offline and cfg.cluster.role == "leader":
            offline = [f.name or f.ip for f in cfg.cluster.known_followers if f.status != "online"]
            if offline:
                active.append(("follower_offline", f"Follower node(s) offline: {', '.join(offline)}"))
        if rc.alert_undervoltage and int(stats.get("undervoltage_events") or 0) > 0:
            active.append(("undervoltage", "Raspberry Pi undervoltage flag detected"))
        if rc.alert_output_check_stop and int(stats.get("output_check_stops") or 0) > 0:
            active.append(("output_check_stop", "Output Checker engaged a safety stop"))
        if rc.alert_xrun_storm and int(stats.get("xruns_total") or 0) >= 50:
            active.append(("xrun_storm", f"Sustained XRUN storm ({stats.get('xruns_total')} total)"))
        return active

    async def check_and_notify(
        self,
        cfg: HydraConfig,
        config_dir,
        stats: dict[str, Any],
        *,
        now: float | None = None,
    ) -> list[str]:
        ts = time.monotonic() if now is None else now
        current = dict(self.evaluate_conditions(cfg, stats))
        sent_events: list[str] = []

        # Fire new/cooled-down critical alerts.
        for key, msg in current.items():
            if not self._can_send(key, ts):
                continue
            built = {
                "subject": f"[Hydra Sound] CRITICAL ALERT: {msg}",
                "text": f"Hydra Sound detected a critical condition:\n\n  {msg}\n",
                "html": (
                    f"<h3>Critical Alert</h3><p><strong>{msg}</strong></p>"
                ),
            }
            try:
                await deliver(cfg, config_dir, built)
                self._last_sent[key] = ts
                self._active[key] = msg
                sent_events.append(f"alert:{key}")
            except Exception as exc:
                logger.warning("Critical alert delivery failed (%s): %s", key, exc)

        # Send recovery follow-up when a previously fired condition clears.
        cleared = [k for k in list(self._active) if k not in current]
        for key in cleared:
            old_msg = self._active.pop(key)
            built = {
                "subject": f"[Hydra Sound] RECOVERED: {old_msg}",
                "text": f"Previously alerted condition has cleared:\n\n  {old_msg}\n",
                "html": f"<h3>Recovered</h3><p>{old_msg} has cleared.</p>",
            }
            try:
                await deliver(cfg, config_dir, built)
                sent_events.append(f"recovered:{key}")
            except Exception as exc:
                logger.warning("Recovery alert delivery failed (%s): %s", key, exc)

        return sent_events
