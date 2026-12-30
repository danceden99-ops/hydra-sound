"""IDLE-only scheduler for the Weekly Health & Utilization Digest.

Also optionally runs stale **safe, non-audio** confidence tests (``ptp`` and ``aes67`` only —
never ``adat`` or anything that outputs sound or changes routing) while the system is idle,
then includes their results in the digest.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.config import HydraConfig
from app.reporting.alerts import AlertManager
from app.reporting.collector import UsageCollector
from app.reporting.delivery import deliver
from app.reporting.digest import build_digest, save_cached_digest
from app.reporting.fleet import collect_fleet_snapshot
from app.system.confidence import load_results

logger = logging.getLogger(__name__)

# Only non-audio, non-disruptive network tests are ever auto-run.
SAFE_AUTO_TESTS = ("ptp", "aes67")
POLL_INTERVAL_S = 60.0


def _last_test_age_days(results: list[dict], test: str, follower: str) -> float | None:
    newest: float | None = None
    for r in results:
        if r.get("test") != test:
            continue
        if follower and r.get("follower") not in (follower, ""):
            continue
        raw = str(r.get("when") or "")
        try:
            ts = datetime.fromisoformat(raw).timestamp()
        except ValueError:
            continue
        if newest is None or ts > newest:
            newest = ts
    if newest is None:
        return None
    return (datetime.now(UTC).timestamp() - newest) / 86400.0


def stale_safe_tests(cfg: HydraConfig, config_dir: Path) -> list[tuple[str, Any]]:
    """Return ``(test_name, follower_record)`` pairs due for an automatic idle run."""
    if not cfg.reporting.auto_confidence_tests or cfg.cluster.role != "leader":
        return []
    results = load_results(config_dir)
    max_age = float(cfg.reporting.confidence_max_age_days)
    due: list[tuple[str, Any]] = []
    for f in cfg.cluster.known_followers:
        if f.status != "online":
            continue
        label = f.name or f.ip
        for test in SAFE_AUTO_TESTS:
            age = _last_test_age_days(results, test, label)
            if age is None or age > max_age:
                due.append((test, f))
    return due


class ReportingScheduler:
    """Runs weekly telemetry ticks, IDLE-only auto confidence tests, and digest delivery."""

    def __init__(self, state: Any, collector: UsageCollector) -> None:
        self.state = state
        self.collector = collector
        self.alerts = AlertManager()
        self.last_run_week: str = ""
        self.last_delivery_status: str = ""
        self.last_error: str = ""
        self.deferred: bool = False
        self._running_digest = False

    def _is_idle(self) -> bool:
        orch = getattr(self.state, "orchestrator", None)
        stream = getattr(orch, "stream", None) if orch is not None else None
        if stream is None:
            return True
        return getattr(stream, "state", "idle") not in ("playing", "starting")

    async def _run_due_confidence_tests(self, cfg: HydraConfig, config_dir: Path) -> list[str]:
        notes: list[str] = []
        runner = getattr(self.state, "confidence_runner", None)
        if runner is None or getattr(runner, "running", False):
            return notes
        due = stale_safe_tests(cfg, config_dir)
        secs = int(cfg.reporting.confidence_test_seconds)
        for test, follower in due:
            if not self._is_idle():
                notes.append("Deferred remaining auto confidence tests (playback started).")
                break
            try:
                runner.start(test, follower, secs)
                # Wait briefly for completion (bounded so digest never hangs).
                for _ in range(secs + 15):
                    await asyncio.sleep(1.0)
                    if not runner.running:
                        break
                res = runner.info.get("result") or {}
                summary = res.get("summary") or "finished"
                notes.append(f"{test} with {follower.name or follower.ip}: {summary}")
                self.collector.record_confidence_run(test, follower.name or follower.ip, summary)
            except Exception as exc:
                notes.append(f"{test} with {follower.name or follower.ip}: failed ({exc})")
        return notes

    def _recent_warnings(self) -> list[str]:
        handler = getattr(self.state, "log_handler", None)
        if handler is None:
            return []
        try:
            return [
                ln for ln in handler.get_lines()
                if any(t in ln for t in (" WARNING ", " ERROR ", " CRITICAL "))
            ][-15:]
        except Exception:
            return []

    async def generate_and_cache(
        self,
        *,
        run_auto_tests: bool = False,
        deliver_now: bool = False,
        kind: str = "manual",
    ) -> dict[str, Any]:
        if self._running_digest:
            raise RuntimeError("A digest run is already in progress.")
        self._running_digest = True
        try:
            cfg: HydraConfig = self.state.config_store.get()
            config_dir: Path = self.state.config_store.path.parent
            logger.info("[reporting] Generating %s digest (auto_tests=%s, deliver=%s)", kind, run_auto_tests, deliver_now)
            auto_notes: list[str] = []
            if run_auto_tests and self._is_idle():
                auto_notes = await self._run_due_confidence_tests(cfg, config_dir)
            master_version = getattr(getattr(self.state, "app", None), "version", "") or ""
            cluster = getattr(self.state, "cluster_manager", None)
            timings = cluster.follower_timings() if cluster is not None else []
            fleet_rows = await collect_fleet_snapshot(
                cfg,
                master_version=master_version,
                follower_timings=timings,
            )
            built = build_digest(
                cfg,
                config_dir=config_dir,
                stats=self.collector.snapshot(),
                master_version=master_version,
                fleet_rows=fleet_rows,
                recent_warnings=self._recent_warnings(),
                auto_test_notes=auto_notes,
            )
            save_cached_digest(config_dir, built)
            if deliver_now:
                self.last_delivery_status = await deliver(cfg, config_dir, built, kind=kind)
                self.last_error = ""
                logger.info("[reporting] %s digest completed: %s", kind, self.last_delivery_status)
            return built
        except Exception as exc:
            self.last_error = str(exc)
            logger.warning("[reporting] %s digest failed: %s", kind, exc)
            raise
        finally:
            self._running_digest = False

    def _tick_collector(self) -> None:
        try:
            cfg: HydraConfig = self.state.config_store.get()
            orch = getattr(self.state, "orchestrator", None)
            stream = getattr(orch, "stream", None) if orch is not None else None
            playing = bool(stream is not None and getattr(stream, "state", "idle") == "playing")
            source = str(getattr(stream, "active_source", "") or "")
            rate = int(getattr(stream, "sample_rate", 0) or 0)
            profile = cfg.profiles.active_id if cfg.profiles.enabled else "default"
            self.collector.tick(
                playing=playing,
                source=source,
                profile=profile,
                sample_rate=rate,
                volume_pct=cfg.volume.current_volume,
                max_volume_pct=cfg.volume.max_volume,
            )
        except Exception:
            pass

    async def run(self) -> None:
        while True:
            await asyncio.sleep(POLL_INTERVAL_S)
            self._tick_collector()
            try:
                cfg: HydraConfig = self.state.config_store.get()
                rc = cfg.reporting
                # Phase 3: opt-in, rate-limited critical alerts (checked even if digest is disabled).
                if any(
                    (
                        rc.alert_follower_offline,
                        rc.alert_undervoltage,
                        rc.alert_output_check_stop,
                        rc.alert_xrun_storm,
                    )
                ):
                    await self.alerts.check_and_notify(
                        cfg,
                        self.state.config_store.path.parent,
                        self.collector.snapshot(),
                    )
                if not rc.enabled:
                    self.deferred = False
                    continue
                now = datetime.now().astimezone()
                week_key = now.strftime("%G-W%V")
                due = (
                    now.weekday() == rc.day_of_week
                    and (now.hour, now.minute) >= (rc.hour, rc.minute)
                    and self.last_run_week != week_key
                )
                if not due:
                    continue
                if rc.defer_while_playing and not self._is_idle():
                    if not self.deferred:
                        logger.info("[reporting] Weekly digest deferred until playback stops")
                    self.deferred = True
                    continue
                self.deferred = False
                await self.generate_and_cache(
                    run_auto_tests=rc.auto_confidence_tests,
                    deliver_now=True,
                    kind="weekly",
                )
                self.last_run_week = week_key
                self.collector.reset_period()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = str(exc)
                logger.warning("Weekly digest run failed: %s", exc)
