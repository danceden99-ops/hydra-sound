"""Hydra Sound FastAPI Application Entrypoint."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

import psutil
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.api.audio_path import router as audio_path_router
from app.api.calibration import ledger_for_status
from app.api.calibration import router as calibration_router
from app.api.confidence import peer_router as confidence_peer_router
from app.api.confidence import router as confidence_router
from app.api.kiosk import router as kiosk_router
from app.api.layouts import router as layouts_router
from app.api.lipsync import router as lipsync_router
from app.api.measure import router as measure_router
from app.api.rew_link import router as rew_link_router
from app.api.room_plan import router as room_plan_router
from app.api.routes import (
    camilladsp_log_lines,
    get_active_test_tone_file,
    get_audio_health,
    router,
)
from app.api.setup import router as setup_router
from app.api.v2 import router as v2_router
from app.api.web_reporting import router as reporting_router
from app.audio import dac_watch, equipment, interface_watch, rew_guide, rew_link
from app.audio.camilladsp import (
    check_dba_tee_runtime,
    disable_dba_tee_at_runtime,
    get_effective_max_volume,
    get_hard_max_volume,
    reap_orphan_camilladsp,
)
from app.audio.dba_pipeline import drop_front_fir_compensation
from app.audio.hotplug import (
    USBHotplugMonitor,
    active_output,
    disable_usb_audio_autosuspend,
    reconcile_audio_device_identity,
    remember_identity,
)
from app.audio.pipeline import AudioPipelineManager
from app.audio.profiles import status as dsp_profile_status
from app.config import ConfigStore
from app.features import feature_available
from app.ir.controller import IRManager
from app.kiosk import status as kiosk_status
from app.kiosk.rest import Rest
from app.kiosk.source import MainBox
from app.kiosk.supervisor import DisplaySupervisor
from app.measure.session import recover as recover_measure
from app.network.dba_discovery import DBADiscoveryManager, SlaveHealthMonitor
from app.network.lan_guard import LanGuard
from app.network.manager import NetworkManager
from app.network.ptp import PTPManager
from app.orchestrator.manager import StreamOrchestrator
from app.output.engine import CamillaDSPManager
from app.output.volume import VolumeController
from app.renderers.aes67_tx import TEE_SOURCE, AES67Transmitter
from app.system.confidence import recover as recover_confidence
from app.system.cooling import COOLING
from app.system.health import HealthMonitor
from app.system.latency_run import restore_after_crash
from app.system.logger import (
    Rolling500FileHandler,
    log_limits,
    system_is_stopping,
    total_ram_bytes,
)
from app.system.monitor import (
    get_app_version_info,
    get_cpu_temperature_c,
    get_installed_module_versions,
    get_system_metrics,
)
from app.system.os_tuning import apply_journald_policy, ensure_runtime_dirs

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Silence routine HTTP 200 OK lines from Home Assistant pushes, DBA heartbeats, and Cluster polls.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


class _QuietDisplays(logging.Filter):
    """Displays ask once a second. That does not belong in the system journal."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "/api/kiosk/" not in record.getMessage()


logging.getLogger("uvicorn.access").addFilter(_QuietDisplays())


def crossover_safety(cfg) -> list[dict]:
    """Crossover buses muted by the tweeter / crossover protection (for the status feed)."""
    from app.audio.multichannel import crossover_safety as _safety

    return _safety(cfg)


async def sync_multichannel_runtime(state, cfg) -> dict:
    """Start / stop the AES67 senders of remote buses and check the loopback clock."""
    from app.audio.multichannel_runtime import ensure_loopback_clock

    origin_ip = "127.0.0.1"
    try:
        net_st = await asyncio.to_thread(state.network_manager.get_status, cfg.network)
        origin_ip = str(net_st.get("ip_address") or origin_ip)
    except Exception:
        pass
    await asyncio.to_thread(state.ptp_manager.sync, cfg)
    gm_id = str(state.ptp_manager.get_status_dict().get("status", {}).get("gm_id") or cfg.dba.ptp_gm_id or "")
    await asyncio.to_thread(state.bus_senders.sync, cfg, origin_ip, gm_id)
    state.loopback_clock = await asyncio.to_thread(ensure_loopback_clock, cfg)
    return state.loopback_clock


@asynccontextmanager
async def lifespan(app: FastAPI):
    config_store = ConfigStore()
    restore_after_crash(config_store)
    rew_guide.recover(config_store)
    cfg = config_store.get()
    if drop_front_fir_compensation(cfg.dba):  # a rear delay saved by v6.8.25 or older
        config_store.save(cfg)
    # Multichannel (2 in / 6 out): CamillaDSP and the pipeline read it from here; off by default.
    from app.audio.camilladsp import set_config_provider

    set_config_provider(config_store.get)
    # The latest lines are always kept in memory (more on a board with more RAM);
    # "logging_enabled" means: also keep them on disk.
    max_lines, max_chars = log_limits(total_ram_bytes())
    log_handler = Rolling500FileHandler(
        max_entries=max_lines,
        max_chars=max_chars,
        compact_slack=max_lines // 4,  # a longer file is rewritten less often, to spare the SD card
        persistent=cfg.system.logging_enabled,
    )
    log_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    root_logger = logging.getLogger()
    root_logger.addHandler(log_handler)
    cfg.profiles.own_volume = None  # no line input at startup, so no fixed volume either
    # DSP profiles: no line input is selected at startup, so start in the default profile (Music).
    if cfg.profiles.enabled and cfg.profiles.active_id != cfg.profiles.default_id:
        from app.audio import profiles as dsp_profiles

        old_profile = cfg.profiles.active_id
        cfg, startup_changes = dsp_profiles.switch(cfg, cfg.profiles.default_id)
        config_store.save(cfg)
        cfg = config_store.get()
        logger.info(
            "DSP profile: %s -> %s (startup: no line input selected): %s",
            old_profile,
            cfg.profiles.active_id,
            "; ".join(startup_changes) or "no setting differs",
        )

    ver_info = await get_app_version_info(configured_repo=cfg.system.github_repo)
    logger.info(
        "Hydra Sound starting (version=%s, tag=%s, commit=%s, node_role=%s, ptp_enabled=%s)",
        ver_info.get("app_version", "unknown"),
        ver_info.get("git_tag", "unknown"),
        ver_info.get("git_commit", "unknown"),
        cfg.system.node_role,
        cfg.ptp.enabled,
    )

    try:
        reap_orphan_camilladsp()  # a leftover from a crashed run would keep the DAC busy
    except Exception:
        logger.debug("orphan CamillaDSP check failed", exc_info=True)
    camilla = CamillaDSPManager()
    pipeline = AudioPipelineManager(camilla)
    orchestrator = StreamOrchestrator(pipeline)
    mod_versions = get_installed_module_versions(orchestrator.renderers)
    logger.info(
        "Installed modules: %s",
        ", ".join(f"{k}={v}" for k, v in mod_versions.items()),
    )
    volume_controller = VolumeController(
        camilla=camilla,
        on_volume_changed=orchestrator.push_volume_to_active_client,
    )

    def _volume_mode_fell_back(vol_cfg) -> None:
        cur = config_store.get()
        if cur.volume is not vol_cfg:
            cur.volume.mode = vol_cfg.mode
            cur.volume.max_volume = vol_cfg.max_volume
            cur.volume.current_volume = vol_cfg.current_volume
        config_store.save(cur)
        orchestrator.start_enabled_renderers(cur)

    volume_controller.on_mode_fallback = _volume_mode_fell_back
    volume_controller.fallback_notice = config_store.load_problem or None
    orchestrator.set_volume_reapply_callback(
        lambda cur_cfg: volume_controller.apply(
            cur_cfg.audio, cur_cfg.volume, notify_client=False
        )
    )
    ir_manager = IRManager()
    network_manager = NetworkManager()
    hotplug_monitor = USBHotplugMonitor()
    ptp_manager = PTPManager()
    dba_discovery = DBADiscoveryManager()
    slave_health = SlaveHealthMonitor(config_store)
    aes67_tx = AES67Transmitter()

    reconcile_audio_device_identity(cfg)
    await asyncio.to_thread(disable_usb_audio_autosuspend)
    ensure_runtime_dirs()
    await asyncio.to_thread(apply_journald_policy, cfg.system.volatile_journal)

    app.state.config_store = config_store
    app.state.log_handler = log_handler
    app.state.recent_actions = deque(maxlen=25)
    app.state.camilla = camilla
    app.state.pipeline = pipeline
    app.state.orchestrator = orchestrator
    from app.audio.profile_switch import ProfileSwitcher

    profile_switcher = ProfileSwitcher(app.state)
    app.state.profile_switcher = profile_switcher
    orchestrator.profile_hook = profile_switcher.on_input
    if cfg.profiles.enabled:

        async def _profile_dba_sync_on_boot() -> None:
            await asyncio.sleep(20.0)  # once PTP / the Slave link are up
            await profile_switcher._sync_dba(config_store.get())

        asyncio.create_task(_profile_dba_sync_on_boot())
    app.state.volume_controller = volume_controller
    app.state.ir_manager = ir_manager
    app.state.network_manager = network_manager
    app.state.hotplug_monitor = hotplug_monitor
    app.state.ptp_manager = ptp_manager
    app.state.dba_discovery = dba_discovery
    app.state.slave_health = slave_health
    app.state.aes67_tx = aes67_tx

    def _master_playing() -> str:
        st = orchestrator.stream
        return f"{st.active_source} is playing" if st.state == "playing" and st.active_source else ""

    aes67_tx.expect_audio = _master_playing
    app.state.dba_last_analysis = None
    app.state.last_audio_health = None

    from app.network.cluster import ClusterManager

    app.state.cluster_version_info = ver_info
    cluster_manager = ClusterManager(
        config_store,
        version_getter=lambda: app.state.cluster_version_info,
        renderers_getter=lambda: orchestrator.get_renderers_status(config_store.get()),
    )
    app.state.cluster_manager = cluster_manager
    cluster_manager.start()

    confidence_recovery = asyncio.create_task(recover_confidence(app.state))
    measure_recovery = asyncio.create_task(recover_measure(app.state))
    equipment_task = asyncio.create_task(equipment.run(app.state))
    interface_task = asyncio.create_task(interface_watch.run(app.state))
    dac_task = asyncio.create_task(dac_watch.run(config_store.get))
    app.state.kiosk_idle, app.state.kiosk_main, app.state.kiosk_cover = kiosk_status.Idle(), MainBox(), kiosk_status.Cover()
    app.state.kiosk_display = DisplaySupervisor()
    app.state.kiosk_rest = Rest()
    kiosk_tasks = [asyncio.create_task(kiosk_status.watch(app.state)), asyncio.create_task(app.state.kiosk_display.run(app.state))]
    app.state.rew_link = None  # one per event loop
    rew_task = asyncio.create_task(rew_link.get(app.state).run()) if feature_available(config_store.get(), "rew_link") else None

    from app.network.ha_mqtt import HomeAssistantMqttPusher
    from app.network.home_assistant import HomeAssistantPusher

    ha_pusher = HomeAssistantPusher(app.state)
    app.state.ha_pusher = ha_pusher
    ha_pusher.start()

    ha_mqtt_pusher = HomeAssistantMqttPusher(app.state)
    app.state.ha_mqtt_pusher = ha_mqtt_pusher
    ha_mqtt_pusher.start()

    from app.reporting.collector import UsageCollector
    from app.reporting.scheduler import ReportingScheduler

    app.state.app = app
    reporting_collector = UsageCollector(config_store.path.parent)
    reporting_scheduler = ReportingScheduler(app.state, reporting_collector)
    app.state.reporting_collector = reporting_collector
    app.state.reporting_scheduler = reporting_scheduler
    reporting_task = asyncio.create_task(reporting_scheduler.run())

    # Probe hardware PTP capabilities & start PTP/mDNS discovery if configured
    if cfg.system.node_role == "standalone":  # AES67 subwoofer receiver, or Multichannel feeding one
        await asyncio.to_thread(ptp_manager.sync, cfg)
    caps = await asyncio.to_thread(ptp_manager.probe_hardware_timestamping, cfg.ptp.interface)
    if cfg.system.node_role in ("master", "slave_dba"):
        if cfg.ptp.enabled:
            await asyncio.to_thread(ptp_manager.start, cfg.ptp, cfg.system.node_role)
        else:
            await asyncio.to_thread(ptp_manager.stop)  # network time back on
        ptp_state = ptp_manager.get_status_dict()["status"]
        await asyncio.to_thread(
            dba_discovery.start_advertising,
            cfg,
            caps.hw_ptp_ready,
            ptp_state.get("lock_state") == "SLAVE_LOCKED",
            ptp_state.get("gm_id", "") or cfg.dba.ptp_gm_id,
        )
        if cfg.system.node_role == "master":
            dba_discovery.start_background_scan()
            slave_health.start()
            if cfg.dba.enabled:
                net_st = await asyncio.to_thread(network_manager.get_status, cfg.network)
                origin_ip = str(net_st.get("ip_address") or "127.0.0.1")
                gm_id = ptp_state.get("gm_id", "") or cfg.dba.ptp_gm_id
                tx_ok = await asyncio.to_thread(
                    aes67_tx.start,
                    cfg.dba,
                    cfg.ptp,
                    TEE_SOURCE,  # the copy of the DAC stream from the DBA tee
                    origin_ip,
                    gm_id,
                )
                logger.info(
                    "Auto-started Master DBA AES67 TX on boot (started=%s, slave=%s).",
                    tx_ok,
                    cfg.dba.paired_slave_ip or "none",
                )
                if cfg.dba.paired_slave_ip:
                    from app.network.dba_discovery import push_slave_command

                    async def _sync_slave_on_boot() -> None:
                        try:
                            await push_slave_command(
                                cfg.dba.paired_slave_ip,
                                8000,
                                "PUT",
                                "/api/dba/profile",
                                cfg.dba.model_dump(),
                            )
                        except Exception as exc:
                            logger.debug("Boot DBA profile sync to Slave %s deferred: %s", cfg.dba.paired_slave_ip, exc)

                    asyncio.create_task(_sync_slave_on_boot())

    async def _apply_wifi_settings() -> None:
        if not cfg.network.wifi_enabled:
            await asyncio.to_thread(network_manager.set_wifi_radio, False)
            return
        if cfg.network.wifi_power_save != "unset":
            for _ in range(12):  # interface can appear late during boot
                if await asyncio.to_thread(network_manager.find_wifi_interface):
                    await asyncio.to_thread(network_manager.apply_saved_wifi_power_save, cfg.network)
                    return
                await asyncio.sleep(5)

    if not cfg.network.wifi_enabled or cfg.network.wifi_power_save != "unset":
        asyncio.create_task(_apply_wifi_settings())

    if cfg.volume.mode != "disabled":
        cfg.volume.power_on_volume = volume_controller.clamp_volume(
            cfg.volume.power_on_volume, cfg.volume
        )
        cfg.volume.current_volume = cfg.volume.power_on_volume
        cfg.volume.muted = False
    if cfg.volume.mode == "hardware":
        await volume_controller.apply_power_on(cfg.audio, cfg.volume)
        if volume_controller.hardware_error:
            logger.warning(
                "Hardware mixer unavailable (%s); falling back to Software (CamillaDSP) volume control.",
                volume_controller.hardware_error,
            )
            cfg.volume.mode = "software"
    await interface_watch.before_sound(app.state)
    orchestrator.start_enabled_renderers(cfg)
    await volume_controller.apply_power_on(cfg.audio, cfg.volume)
    config_store.save(cfg)

    from app.audio.multichannel_runtime import BusSenders, ensure_loopback_clock

    bus_senders = BusSenders()
    app.state.bus_senders = bus_senders
    if cfg.multichannel.enabled:
        await sync_multichannel_runtime(app.state, cfg)
    app.state.loopback_clock = await asyncio.to_thread(ensure_loopback_clock, cfg)

    remote_lock = asyncio.Lock()

    async def _press_remote_button(action: str, via: str = "IR") -> dict:
        """One button at a time: a macro may send the same one by IR and network together."""
        async with remote_lock:
            return await _handle_remote_action(action, via)

    async def _follow_profile(action: str, via: str, res: dict) -> None:
        """Tell linked followers about a profile chosen with a remote."""
        cluster = getattr(app.state, "cluster_manager", None)
        if not res.get("ok") or cluster is None:
            return
        try:
            await cluster.propagate_profile_change(res.get("active_id") or "")
        except Exception as exc:
            logger.warning("Cluster profile propagation after %s %s failed: %s", via, action, exc)

    async def _handle_remote_action(action: str, via: str = "IR") -> dict:
        """One remote-control button, from the IR receiver or the network (/api/remote)."""
        cur_cfg = config_store.get()
        if action in ("input_select", "input_release", "input_toggle"):
            usb_in = orchestrator.renderers.get("usb_input")
            if usb_in is None:
                logger.warning("%s %s ignored: input adapter unavailable.", via, action)
                return {"ok": False, "error": "Line input is not available on this unit."}
            want_active = (
                True
                if action == "input_select"
                else (False if action == "input_release" else not usb_in.active_routing)
            )
            if want_active:
                net_st = await asyncio.to_thread(network_manager.get_status, cur_cfg.network)
                origin_ip = str(net_st.get("ip_address") or "127.0.0.1")
                ptp_st = ptp_manager.get_status_dict().get("status", {})
                gm_id = str(ptp_st.get("gm_id") or cur_cfg.dba.ptp_gm_id or "")
                res = await usb_in.activate_routing(
                    cur_cfg,
                    orchestrator,
                    origin_ip=origin_ip,
                    ptp_gm_id=gm_id,
                    priority=True,
                )
                logger.info("%s %s -> activate_routing: %s", via, action, res)
            else:
                res = await usb_in.deactivate_routing(cur_cfg, orchestrator)
                logger.info("%s %s -> deactivate_routing: %s", via, action, res)
            return res if isinstance(res, dict) else {"ok": True}
        if action == "profile_cycle":
            res = await profile_switcher.cycle(f"{via} key")
            logger.info("%s profile_cycle -> %s", via, res)
            await _follow_profile(action, via, res)
            return res
        if action in ("profile_music", "profile_home_theater", "profile_custom"):
            target_id = ""
            profs = cur_cfg.profiles.profiles or []
            if action == "profile_music":
                hit = next(
                    (p for p in profs if p.id == "music" or "music" in p.name.lower()),
                    None,
                )
                target_id = hit.id if hit else ""
            elif action == "profile_home_theater":
                hit = next(
                    (
                        p
                        for p in profs
                        if p.id in ("home_theater", "ht", "movie", "movies")
                        or "theater" in p.name.lower()
                        or "cinema" in p.name.lower()
                    ),
                    None,
                )
                target_id = hit.id if hit else ""
            elif action == "profile_custom":
                wanted = (cur_cfg.ir.custom_profile_id or "").strip()
                hit = next((p for p in profs if p.id == wanted), None) if wanted else None
                target_id = hit.id if hit else ""
            if not target_id:
                logger.warning("%s %s ignored: no matching DSP profile configured.", via, action)
                return {"ok": False, "error": "No matching DSP profile is configured."}
            res = await profile_switcher.activate(target_id, f"{via} key ({action})")
            logger.info("%s %s -> activate(%s): %s", via, action, target_id, res)
            await _follow_profile(action, via, res)
            return res
        if cur_cfg.volume.mode == "disabled":
            logger.info("Ignoring %s %s because Volume Mode is Disabled.", via, action)
            return {"ok": False, "error": "Volume mode is Disabled."}
        if action == "vol_up":
            await volume_controller.step_volume(1, cur_cfg.audio, cur_cfg.volume)
        elif action == "vol_down":
            await volume_controller.step_volume(-1, cur_cfg.audio, cur_cfg.volume)
        elif action == "mute_on":
            await volume_controller.set_mute(True, cur_cfg.audio, cur_cfg.volume)
        elif action == "mute_off":
            await volume_controller.set_mute(False, cur_cfg.audio, cur_cfg.volume)
        elif action == "mute":
            await volume_controller.toggle_mute(cur_cfg.audio, cur_cfg.volume)
        config_store.save(cur_cfg)
        return {"ok": True, "volume": cur_cfg.volume.current_volume, "muted": cur_cfg.volume.muted}

    app.state.remote_action = _press_remote_button

    if cfg.system.node_role == "slave_dba":
        logger.info(
            "Minimal Slave Runtime Mode active: non-AES67 renderers and IR listener skipped."
        )
    else:
        ir_manager.start_listener(
            asyncio.get_running_loop(), config_store.get, _press_remote_button
        )

    async def _handle_usb_disconnect(cur_cfg) -> None:
        interface_watch.gone()
        orchestrator.stop_all()

    async def _handle_usb_reconnect(cur_cfg, new_device_id: str) -> None:
        async with volume_controller._lock:
            out = active_output(cur_cfg)
            old_device_id = out.device_id
            for dev in (cur_cfg.audio, cur_cfg.multichannel):
                if dev is out or dev.device_id == old_device_id:
                    dev.device_id = new_device_id
                    try:
                        remember_identity(dev)
                    except Exception:
                        logger.debug("the output's identity could not be read", exc_info=True)
            cur_cfg.volume.usb_disabled_confirmed = False
            cur_cfg.volume.current_volume = volume_controller.clamp_volume(
                cur_cfg.volume.power_on_volume, cur_cfg.volume
            )
            config_store.save(cur_cfg)
            if cur_cfg.volume.mode == "hardware":
                await volume_controller._apply_locked(cur_cfg.audio, cur_cfg.volume)
                if volume_controller.hardware_error:
                    logger.warning(
                        "Hardware mixer unavailable on reconnect (%s); falling back to Software DSP.",
                        volume_controller.hardware_error,
                    )
                    cur_cfg.volume.mode = "software"
                    config_store.save(cur_cfg)
        await interface_watch.before_sound(app.state)  # it holds the volume itself, so not in the lock
        async with volume_controller._lock:
            cur_cfg = config_store.get()
            orchestrator.start_enabled_renderers(cur_cfg)
            if cur_cfg.volume.mode != "hardware":
                await volume_controller._apply_locked(cur_cfg.audio, cur_cfg.volume)

    hotplug_monitor.start(
        asyncio.get_running_loop(),
        config_store.get,
        _handle_usb_disconnect,
        _handle_usb_reconnect,
    )

    loop = asyncio.get_running_loop()
    pending_client_vol: dict[str, int | None] = {"value": None}
    client_vol_task_active = False

    async def _drain_client_volume() -> None:
        nonlocal client_vol_task_active
        try:
            while pending_client_vol["value"] is not None:
                pct = pending_client_vol["value"]
                pending_client_vol["value"] = None
                async with volume_controller._lock:
                    cur_cfg = config_store.get()
                    if cur_cfg.volume.mode == "disabled":
                        continue
                    clamped = volume_controller.clamp_volume(pct, cur_cfg.volume)
                    cur_cfg.volume.current_volume = clamped
                    await volume_controller._apply_locked(
                        cur_cfg.audio,
                        cur_cfg.volume,
                        notify_client=(clamped != pct),
                    )
                    config_store.save(cur_cfg)
        finally:
            client_vol_task_active = False

    def _on_client_volume(pct: int) -> None:
        cur_cfg = config_store.get()
        if cur_cfg.volume.mode == "disabled":
            return

        def _enqueue() -> None:
            nonlocal client_vol_task_active
            pending_client_vol["value"] = pct
            if not client_vol_task_active:
                client_vol_task_active = True
                asyncio.create_task(_drain_client_volume())

        loop.call_soon_threadsafe(_enqueue)

    for renderer_name in ("spotify", "qobuz"):
        renderer = orchestrator.renderers.get(renderer_name)
        if hasattr(renderer, "set_volume_callback"):
            renderer.set_volume_callback(_on_client_volume)

    IDLE_VOLUME_RESET_SECONDS = 7200.0  # 2 hours of pause/stop

    async def _idle_volume_watchdog() -> None:
        last_playing_ts = loop.time()
        idle_reset_done = False
        while True:
            await asyncio.sleep(60.0)
            if orchestrator.stream.state == "playing":
                last_playing_ts = loop.time()
                idle_reset_done = False
                continue
            if not idle_reset_done and (loop.time() - last_playing_ts) >= IDLE_VOLUME_RESET_SECONDS:
                idle_reset_done = True
                async with volume_controller._lock:
                    cur_cfg = config_store.get()
                    if cur_cfg.volume.mode == "disabled":
                        continue
                    safe_cap = 25 if cur_cfg.volume.curve == "linear" else 70
                    if cur_cfg.volume.current_volume > safe_cap:
                        cur_cfg.volume.current_volume = safe_cap
                        await volume_controller._apply_locked(
                            cur_cfg.audio, cur_cfg.volume, notify_client=True
                        )
                        config_store.save(cur_cfg)
                        logger.info(
                            "Idle volume safety reset after 2h inactive: lowered volume to %d%%.",
                            safe_cap,
                        )

    idle_watchdog_task = asyncio.create_task(_idle_volume_watchdog())

    health_monitor = HealthMonitor(is_log_enabled=lambda: True)  # the log is always kept, at least in memory

    async def _health_watch() -> None:
        """Grade health every 2 s and log yellow/red events, even with no browser open."""
        while True:
            await asyncio.sleep(2.0)
            try:
                # DBA Master: if CamillaDSP gave up on the DAC + AES67 tee, go back to the DAC alone
                # and restart the players, so a broken rear feed can never keep the music off.
                tee_abort = await asyncio.to_thread(check_dba_tee_runtime)
                if tee_abort:
                    disable_dba_tee_at_runtime(tee_abort)
                    await asyncio.to_thread(orchestrator.start_enabled_renderers, config_store.get())
                    logger.warning("DBA Master: audio pipeline re-applied without the tee; players restarted.")
            except Exception as exc:
                logger.warning("DBA tee watchdog failed: %s", exc)
            try:
                cur_cfg = config_store.get()
                health = await get_audio_health(app.state, cur_cfg)
                app.state.last_audio_health = health
                temperature = get_cpu_temperature_c()
                await asyncio.to_thread(
                    COOLING.sample,
                    temperature,
                    health.get("cpu_percent"),
                    None if cur_cfg.system.node_role == "slave_dba" else orchestrator.stream.state == "playing",
                )
                context = {
                    "stream": asdict(orchestrator.stream),
                    "pipeline": {
                        "dsp_active": pipeline.requires_dsp(cur_cfg.audio, cur_cfg.volume, cur_cfg.eq),
                        "device_id": cur_cfg.audio.device_id,
                        "device_name": cur_cfg.audio.device_name,
                        "volume_mode": cur_cfg.volume.mode,
                        "volume_percent": cur_cfg.volume.current_volume,
                        "volume_muted": cur_cfg.volume.muted,
                        "volume_max": cur_cfg.volume.max_volume,
                        "volume_curve": cur_cfg.volume.curve,
                        "dsp_headroom_db": cur_cfg.audio.dsp_headroom_db,
                        "resample": (
                            f"{cur_cfg.audio.resample_rate}Hz/{cur_cfg.audio.resample_bit_depth}bit "
                            f"{cur_cfg.audio.resample_algorithm}"
                            if cur_cfg.audio.resample_enabled
                            else "off"
                        ),
                        "eq_active": cur_cfg.eq.has_active_processing(),
                    },
                    "audio_health": health,
                    # Not get_system_metrics(): its cpu_percent() would shorten the GUI's sampling window.
                    "system": {
                        "cpu_percent": health.get("cpu_percent"),
                        "memory_percent": psutil.virtual_memory().percent,
                        "temperature_c": temperature,
                    },
                    "renderers": orchestrator.get_renderers_status(cur_cfg),
                }
                await asyncio.to_thread(health_monitor.process, health["overall"], context)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Health watch tick failed: %s", exc)

    health_task = asyncio.create_task(_health_watch())

    yield

    for task in kiosk_tasks:
        task.cancel()
    await asyncio.gather(*kiosk_tasks, return_exceptions=True)
    idle_watchdog_task.cancel()
    health_task.cancel()
    cluster_manager.stop()
    confidence_recovery.cancel()
    measure_recovery.cancel()
    if getattr(app.state, "measure_session", None) is not None:
        await app.state.measure_session.shutdown()
    if getattr(app.state, "lipsync_runner", None) is not None:
        await app.state.lipsync_runner.shutdown()
    equipment_task.cancel()
    interface_task.cancel()
    dac_task.cancel()
    if rew_task is not None:
        rew_task.cancel()
    if getattr(app.state, "confidence_runner", None) is not None:
        await app.state.confidence_runner.shutdown()
    if getattr(app.state, "confidence_adat_echo", None) is not None:
        await app.state.confidence_adat_echo.stop()
    if getattr(app.state, "confidence_echo", None) is not None:
        app.state.confidence_echo.stop()
    await ha_pusher.stop()
    await ha_mqtt_pusher.stop()
    reporting_task.cancel()
    reporting_collector.flush()
    hotplug_monitor.stop()
    ir_manager.stop_listener()
    aes67_tx.stop()
    bus_senders.stop()
    slave_health.stop()
    dba_discovery.stop_background_scan()
    dba_discovery.stop_advertising()
    ptp_manager.stop()
    proc = getattr(app.state, "test_tone_proc", None)
    if proc is not None and proc.poll() is None:
        proc.terminate()
    orchestrator.stop_all()
    # A log that is only in RAM would be gone after a reboot. An app restart or update alone writes nothing.
    if not log_handler.is_persistent() and (getattr(app.state, "powering_off", False) or await asyncio.to_thread(system_is_stopping)):
        try:
            await asyncio.to_thread(log_handler.save_for_restart, camilladsp_log_lines())
        except Exception as exc:
            logger.warning("The log could not be saved before the restart: %s", exc)
    root_logger.removeHandler(log_handler)
    log_handler.close()


app = FastAPI(title="Hydra Sound", version="6.0.1", lifespan=lifespan)  # fallback when git has no tag


_FRONTEND_ASSET_SUFFIXES = (".html", ".js", ".mjs", ".css")


def _is_frontend_path(path: str) -> bool:
    """True for the UI entry points and static assets (not /api or /ws)."""
    if path in ("/", "/index.html"):
        return True
    if path.startswith("/v2/"):
        return path.endswith("/") or path.endswith(_FRONTEND_ASSET_SUFFIXES)
    return False


_ACTION_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_IGNORED_ACTION_PREFIXES = (
    "/api/cluster/heartbeat",
    "/api/rew/link/hook",
    "/api/internal/event",
    "/api/kiosk/activity",
)


@app.middleware("http")
async def _no_cache_frontend(request, call_next):
    path = request.url.path
    record = request.method in _ACTION_METHODS and path.startswith("/api/") and not path.startswith(_IGNORED_ACTION_PREFIXES)
    started = time.monotonic() if record else 0.0
    response = await call_next(request)
    if _is_frontend_path(path):
        response.headers["Cache-Control"] = "no-store, must-revalidate"
    if record:
        try:
            buf = getattr(app.state, "recent_actions", None)
            if buf is None:
                buf = app.state.recent_actions = deque(maxlen=25)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            # Path only: never record query strings, request bodies, or headers (may hold tokens).
            buf.append(f"{stamp}  {request.method} {path} -> {response.status_code} ({elapsed_ms} ms)")
        except Exception:
            pass
    return response


def _current_config():
    store = getattr(app.state, "config_store", None)
    return store.get() if store is not None else None


app.add_middleware(LanGuard, get_config=_current_config)

app.include_router(router)
app.include_router(v2_router)
app.include_router(setup_router)
app.include_router(calibration_router)
app.include_router(layouts_router)
app.include_router(lipsync_router)
app.include_router(audio_path_router)
app.include_router(confidence_router)
app.include_router(measure_router)
app.include_router(reporting_router)
app.include_router(rew_link_router)
app.include_router(room_plan_router)
app.include_router(confidence_peer_router)
app.include_router(kiosk_router)


@app.websocket("/ws/status")
async def ws_status(websocket: WebSocket) -> None:
    await websocket.accept()
    try:
        while True:
            state = app.state
            cfg = state.config_store.get()
            state.orchestrator.refresh_outgoing_format(cfg)
            await websocket.send_json(
                {
                    "stream": asdict(state.orchestrator.stream),
                    "volume": cfg.volume.model_dump(),
                    "effective_max_volume": get_effective_max_volume(cfg.volume),
                    "hard_max_volume": get_hard_max_volume(),
                    "audio": cfg.audio.model_dump(),
                    "system": get_system_metrics(),
                    "dsp_active": state.pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq),
                    "eq": cfg.eq.model_dump(),
                    "usb_safety_muted": state.pipeline.requires_usb_safety_mute(cfg.audio, cfg.volume),
                    "crossover_safety": crossover_safety(cfg),
                    "dsp_profile": dsp_profile_status(cfg),
                    "hardware_volume_error": state.volume_controller.hardware_error,
                    "volume_fallback_notice": state.volume_controller.fallback_notice,
                    "test_tone_active": (
                        getattr(state, "test_tone_proc", None) is not None
                        and state.test_tone_proc.poll() is None
                    ),
                    "test_tone_file": get_active_test_tone_file(state),
                    "renderers": state.orchestrator.get_renderers_status(cfg),
                    "bluetooth": state.orchestrator.renderers["bluetooth"].get_status(),
                    "usb_input": state.orchestrator.renderers["usb_input"].get_status(cfg),
                    "input_priority_locked": state.orchestrator.input_priority_locked,
                    "audio_health": await get_audio_health(state, cfg),
                    "node_role": cfg.system.node_role,
                    "ptp": state.ptp_manager.get_status_dict(),
                    "dba": cfg.dba.model_dump(),
                    "aes67_tx": state.aes67_tx.get_status(),
                    "slave_health": state.slave_health.get_status(),
                    # Settings a calibration changed for a while (both UIs show a banner).
                    "calibration_ledger": ledger_for_status(state),
                }
            )
            await asyncio.sleep(1.0)
    except WebSocketDisconnect:
        pass


FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"
V2_DIR = FRONTEND_DIR / "v2"


@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
async def ui_root() -> RedirectResponse:
    """The web interface lives under /v2/."""
    return RedirectResponse("/v2/", status_code=307)


# The classic interface was removed in v6.3.0; old bookmarks land on the v2 interface.
@app.get("/classic", include_in_schema=False)
@app.get("/classic/{rest:path}", include_in_schema=False)
async def classic_retired(rest: str = "") -> RedirectResponse:
    return RedirectResponse("/v2/", status_code=308)


@app.get("/help/{filename}", include_in_schema=False)
async def serve_local_doc(filename: str):
    """Serve local Markdown docs from `docs/` as offline dark-themed HTML."""
    from fastapi import HTTPException
    from fastapi.responses import HTMLResponse

    from app.system.docs_viewer import render_markdown_html, resolve_local_doc

    path = resolve_local_doc(filename)
    if path is None:
        raise HTTPException(status_code=404, detail=f"Document '{filename}' not found.")
    text = path.read_text(encoding="utf-8", errors="replace")
    return HTMLResponse(render_markdown_html(text, title=path.name))


if V2_DIR.exists():
    app.mount("/v2", StaticFiles(directory=str(V2_DIR), html=True), name="v2")
