"""Web addresses: version, updates, SSH, power, modules and the other box settings."""

from __future__ import annotations

import asyncio
import logging

from app.api.layouts import hidden_features
from app.api.web_common import _read_camilladsp_log_lines
from app.audio.vban import REVIEWED_UPSTREAM_VERSION, UPSTREAM_REPO
from app.config import (
    HydraConfig,
)
from app.features import (
    build_manifest,
)
from app.system.monitor import (
    check_all_module_updates,
    get_app_version_info,
    get_module_update_status,
    get_os_package_update_status,
    get_pi_firmware_info,
    get_pi_hardware_info,
    get_ssh_status,
    get_upstream_review_status,
    install_github_release,
    list_github_releases,
    module_offered,
    set_ssh_credentials,
    set_ssh_enabled,
    start_module_update,
    start_os_package_update,
    update_pi_firmware,
)
from app.system.speedtest import (
    get_speed_test_status,
    list_test_interfaces,
    start_speed_test,
)
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

router = APIRouter()
logger = logging.getLogger("app.api.routes")


class SystemPowerRequest(BaseModel):
    action: str  # reboot | shutdown


class InstallReleaseRequest(BaseModel):
    tag: str


@router.get("/ui/manifest")
async def get_ui_manifest(request: Request) -> dict:
    """Feature manifest: profile + hardware + enabled state, for the v2 navigation."""
    return build_manifest(request.app.state.config_store.get(), hidden_features(request))


@router.get("/system/version")
async def get_system_version(request: Request) -> dict:
    cfg: HydraConfig = request.app.state.config_store.get()
    return await get_app_version_info(
        request.app.version, configured_repo=cfg.system.github_repo
    )


def camilladsp_log_lines() -> list[str]:
    return _read_camilladsp_log_lines(limit=250)


@router.get("/system/releases")
async def get_system_releases(request: Request) -> list[dict]:
    cfg: HydraConfig = request.app.state.config_store.get()
    if not cfg.system.github_repo.strip():
        return []
    return await list_github_releases(cfg.system.github_repo)


@router.post("/system/install-release")
async def install_system_release(payload: InstallReleaseRequest, request: Request) -> dict:
    import asyncio
    import subprocess

    cfg: HydraConfig = request.app.state.config_store.get()
    repo = cfg.system.github_repo.strip()
    if not repo:
        raise HTTPException(status_code=400, detail="GitHub repository is not configured.")
    # git fetch/checkout can take minutes (2 x 180 s timeout); run it off the event loop so the API,
    # DBA heartbeat and WebSocket keep answering while a release installs.
    res = await asyncio.to_thread(install_github_release, repo, payload.tag, cfg.system.install_profile)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "Install failed"))

    async def _delayed_restart() -> None:
        await asyncio.sleep(0.5)
        try:
            await asyncio.to_thread(subprocess.Popen, ["systemctl", "restart", "hydrasound.service"])
        except Exception:
            pass

    asyncio.create_task(_delayed_restart())
    return res


@router.get("/system/hardware")
async def get_system_hardware() -> dict:
    import asyncio

    return await asyncio.to_thread(get_pi_hardware_info)


@router.get("/system/firmware")
async def get_system_firmware(refresh: bool = False) -> dict:
    import asyncio

    return await asyncio.to_thread(get_pi_firmware_info, refresh)


@router.post("/system/firmware/update")
async def update_system_firmware() -> dict:
    import asyncio

    return await asyncio.to_thread(update_pi_firmware)


@router.post("/system/os-update")
async def update_system_os() -> dict:
    return start_os_package_update()


@router.get("/system/os-update/status")
async def get_system_os_update_status() -> dict:
    return get_os_package_update_status()


class SpeedTestRequest(BaseModel):
    interface: str | None = None


@router.get("/system/speedtest/interfaces")
async def get_system_speedtest_interfaces() -> dict:
    return list_test_interfaces()


@router.post("/system/speedtest")
async def run_system_speedtest(req: SpeedTestRequest | None = None) -> dict:
    return await start_speed_test(req.interface if req else None)


@router.get("/system/speedtest/status")
async def get_system_speedtest_status() -> dict:
    return get_speed_test_status()


class SshToggleRequest(BaseModel):
    enabled: bool


class SshCredentialsRequest(BaseModel):
    username: str
    password: str


@router.get("/system/ssh")
async def get_system_ssh() -> dict:
    import asyncio

    return await asyncio.to_thread(get_ssh_status)


@router.post("/system/ssh/toggle")
async def toggle_system_ssh(payload: SshToggleRequest) -> dict:
    import asyncio

    return await asyncio.to_thread(set_ssh_enabled, payload.enabled)


@router.post("/system/ssh/credentials")
async def set_system_ssh_credentials(payload: SshCredentialsRequest) -> dict:
    import asyncio

    return await asyncio.to_thread(set_ssh_credentials, payload.username, payload.password)


@router.post("/system/power")
async def system_power_action(payload: SystemPowerRequest, request: Request) -> dict:
    import asyncio
    import subprocess

    if payload.action not in ("reboot", "shutdown"):
        raise HTTPException(status_code=400, detail="Action must be 'reboot' or 'shutdown'")

    cmd = ["systemctl", "reboot"] if payload.action == "reboot" else ["systemctl", "poweroff"]

    # A log that is only in RAM goes to disk now, and once more when Hydra closes, with the last lines.
    # A full or broken card must not stop the reboot: the user is told instead.
    log_saved, handler = True, getattr(request.app.state, "log_handler", None)
    logger.info("The user asked for a %s.", payload.action)
    if handler is not None:
        try:
            await asyncio.wait_for(asyncio.to_thread(handler.save_for_restart, camilladsp_log_lines()), timeout=10)
        except (OSError, TimeoutError) as exc:
            log_saved = False
            logger.warning("The log could not be saved before the %s: %s", payload.action, exc)
    request.app.state.powering_off = True

    async def _delayed_power() -> None:
        await asyncio.sleep(0.5)
        try:
            await asyncio.to_thread(subprocess.Popen, cmd)
        except Exception:
            request.app.state.powering_off = False

    asyncio.create_task(_delayed_power())
    return {"ok": True, "action": payload.action, "log_saved": log_saved}


@router.get("/modules/updates")
async def get_module_updates(request: Request) -> list[dict]:
    state = request.app.state
    return await check_all_module_updates(state.orchestrator.renderers, state.config_store.get())


@router.get("/modules/vban-upstream")
async def get_vban_upstream_status() -> dict:
    """Is there a VBAN release newer than the one the built-in receiver was reviewed against?"""
    return await get_upstream_review_status(UPSTREAM_REPO, REVIEWED_UPSTREAM_VERSION)


@router.get("/modules/update/status")
async def get_module_update_progress() -> dict:
    return get_module_update_status()


@router.post("/modules/{module_id}/update")
async def trigger_module_update(module_id: str, request: Request) -> dict:
    import asyncio

    state = request.app.state
    loop = asyncio.get_running_loop()

    if not module_offered(state.config_store.get(), module_id):
        raise HTTPException(status_code=404, detail="Not available in this install profile")
    if module_id == "camilladsp":
        state.pipeline.camilla.stop()

        def _finish_camilla(_ok: bool) -> None:
            async def _restore() -> None:
                cur_cfg: HydraConfig = state.config_store.get()
                state.orchestrator.start_enabled_renderers(cur_cfg)
                await state.volume_controller.apply(cur_cfg.audio, cur_cfg.volume)

            asyncio.run_coroutine_threadsafe(_restore(), loop)

        return start_module_update(
            "camilladsp",
            "scripts/modules/update_camilladsp.sh",
            display_name="CamillaDSP (64-bit DSP Engine)",
            on_complete=_finish_camilla,
        )

    if module_id == "scarlett2":
        return start_module_update(
            "scarlett2",
            "scripts/modules/update_scarlett2.sh",
            display_name="Focusrite Scarlett2 CLI",
        )

    if module_id == "fcp":
        return start_module_update(
            "fcp",
            "scripts/modules/update_fcp.sh",
            display_name="Focusrite 4th Gen FCP (16i16 / 18i16 / 18i20)",
        )

    if module_id == "ffmpeg":
        return start_module_update("ffmpeg", "scripts/modules/update_ffmpeg.sh", display_name="ffmpeg (Lip Sync)")

    renderers = state.orchestrator.renderers
    if module_id not in renderers:
        raise HTTPException(status_code=404, detail="Unknown module")
    adapter = renderers[module_id]
    if adapter.meta.builtin:
        raise HTTPException(
            status_code=400, detail=f"{adapter.meta.display_name} is built in and has no separate update"
        )
    adapter.stop()

    def _finish_renderer(_ok: bool) -> None:
        cur_cfg: HydraConfig = state.config_store.get()
        if adapter.is_enabled(cur_cfg) and not state.orchestrator.locked_by:
            adapter.start(cur_cfg, state.orchestrator._current_alsa_device)

    return start_module_update(
        module_id,
        adapter.meta.update_script,
        display_name=adapter.meta.display_name,
        on_complete=_finish_renderer,
    )


class OSOptimizationsRequest(BaseModel):
    disable_wifi_bt: bool = False
    zram_enabled: bool = False
    headless_gpu_mem: bool = False


@router.put("/system/os-optimizations")
async def update_os_optimizations(payload: OSOptimizationsRequest, request: Request) -> dict:
    from app.system.os_tuning import (
        apply_headless_gpu_mem,
        apply_wifi_bt_policy,
        apply_zram_policy,
        get_os_optimization_status,
    )

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    wifi_res = await asyncio.to_thread(apply_wifi_bt_policy, payload.disable_wifi_bt)
    zram_res = await asyncio.to_thread(apply_zram_policy, payload.zram_enabled)
    gpu_res = await asyncio.to_thread(apply_headless_gpu_mem, payload.headless_gpu_mem)

    if wifi_res.get("ok"):
        cfg.system.disable_wifi_bt = payload.disable_wifi_bt
    if zram_res.get("ok"):
        cfg.system.zram_enabled = payload.zram_enabled
    if gpu_res.get("ok"):
        cfg.system.headless_gpu_mem = payload.headless_gpu_mem
    state.config_store.save(cfg)

    changes = (wifi_res.get("changes") or []) + (zram_res.get("changes") or []) + (gpu_res.get("changes") or [])
    warnings = (wifi_res.get("warnings") or []) + (zram_res.get("warnings") or []) + (gpu_res.get("warnings") or [])
    reboot_required = bool(gpu_res.get("reboot_required"))
    logger.info("OS optimizations updated: %s (warnings=%s)", changes, warnings)
    return {
        "ok": wifi_res.get("ok", True) and zram_res.get("ok", True) and gpu_res.get("ok", True),
        "os_optimizations": get_os_optimization_status(cfg),
        "changes": changes,
        "warnings": warnings,
        "reboot_required": reboot_required,
    }


class HomeAssistantUpdateRequest(BaseModel):
    enabled: bool = False
    url: str = ""
    token: str = ""
    entity_prefix: str = "hydrasound"
    push_interval_s: int = Field(default=10, ge=2, le=300)
    verify_ssl: bool = True
    mqtt_enabled: bool = True
    mqtt_host: str = ""
    mqtt_port: int = Field(default=1883, ge=1, le=65535)
    mqtt_user: str = ""
    mqtt_password: str = ""
    mqtt_tls: bool = False
    mqtt_discovery_prefix: str = "homeassistant"


@router.get("/system/home-assistant")
async def get_home_assistant_config(request: Request) -> dict:
    from app.network.ha_mqtt import MQTT_PASSWORD_KEY
    from app.system.secrets import get_secret

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    ha = cfg.home_assistant
    pusher = getattr(state, "ha_pusher", None)
    mqtt_pusher = getattr(state, "ha_mqtt_pusher", None)
    return {
        "enabled": ha.enabled,
        "url": ha.url,
        "token_set": bool(ha.token),
        "entity_prefix": ha.entity_prefix,
        "push_interval_s": ha.push_interval_s,
        "verify_ssl": ha.verify_ssl,
        "mqtt_enabled": ha.mqtt_enabled,
        "mqtt_host": ha.mqtt_host,
        "mqtt_port": ha.mqtt_port,
        "mqtt_user": ha.mqtt_user,
        "mqtt_password_set": bool(get_secret(state.config_store.path.parent, MQTT_PASSWORD_KEY)),
        "mqtt_tls": ha.mqtt_tls,
        "mqtt_discovery_prefix": ha.mqtt_discovery_prefix,
        "status": pusher.get_status() if pusher else {},
        "mqtt_status": mqtt_pusher.get_status() if mqtt_pusher else {},
    }


@router.put("/system/home-assistant")
async def update_home_assistant_config(payload: HomeAssistantUpdateRequest, request: Request) -> dict:
    from app.network.ha_mqtt import MQTT_PASSWORD_KEY
    from app.system.secrets import get_secret, set_secret

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    ha = cfg.home_assistant
    ha.enabled = payload.enabled
    ha.url = payload.url.strip().rstrip("/")
    if payload.token.strip():
        ha.token = payload.token.strip()
    ha.entity_prefix = payload.entity_prefix.strip() or "hydrasound"
    ha.push_interval_s = payload.push_interval_s
    ha.verify_ssl = payload.verify_ssl
    ha.mqtt_enabled = payload.mqtt_enabled
    ha.mqtt_host = payload.mqtt_host.strip()
    ha.mqtt_port = payload.mqtt_port
    ha.mqtt_user = payload.mqtt_user.strip()
    ha.mqtt_tls = payload.mqtt_tls
    ha.mqtt_discovery_prefix = payload.mqtt_discovery_prefix.strip() or "homeassistant"
    if payload.mqtt_password:
        set_secret(state.config_store.path.parent, MQTT_PASSWORD_KEY, payload.mqtt_password)
    state.config_store.save(cfg)

    pusher = getattr(state, "ha_pusher", None)
    if pusher:
        pusher.trigger_now()
    mqtt_pusher = getattr(state, "ha_mqtt_pusher", None)
    if mqtt_pusher:
        mqtt_pusher.reset_discovery()
    logger.info(
        "Home Assistant config updated (enabled=%s, url=%s, prefix=%s, mqtt=%s).",
        ha.enabled,
        ha.url or "unset",
        ha.entity_prefix,
        ha.mqtt_enabled,
    )
    return {
        "ok": True,
        "enabled": ha.enabled,
        "url": ha.url,
        "token_set": bool(ha.token),
        "entity_prefix": ha.entity_prefix,
        "push_interval_s": ha.push_interval_s,
        "verify_ssl": ha.verify_ssl,
        "mqtt_enabled": ha.mqtt_enabled,
        "mqtt_host": ha.mqtt_host,
        "mqtt_port": ha.mqtt_port,
        "mqtt_user": ha.mqtt_user,
        "mqtt_password_set": bool(get_secret(state.config_store.path.parent, MQTT_PASSWORD_KEY)),
        "mqtt_tls": ha.mqtt_tls,
        "mqtt_discovery_prefix": ha.mqtt_discovery_prefix,
    }


class MqttPasswordRequest(BaseModel):
    mqtt_password: str = ""


@router.put("/system/home-assistant/mqtt-password")
async def update_home_assistant_mqtt_password(payload: MqttPasswordRequest, request: Request) -> dict:
    from app.network.ha_mqtt import MQTT_PASSWORD_KEY
    from app.system.secrets import get_secret, set_secret

    state = request.app.state
    config_dir = state.config_store.path.parent
    set_secret(config_dir, MQTT_PASSWORD_KEY, payload.mqtt_password)
    if payload.mqtt_password:
        logger.info("[ha_mqtt] MQTT password updated in secrets.json.")
    else:
        logger.info("[ha_mqtt] MQTT password cleared from secrets.json.")
    mqtt_pusher = getattr(state, "ha_mqtt_pusher", None)
    if mqtt_pusher:
        mqtt_pusher.reset_discovery()
    return {"ok": True, "mqtt_password_set": bool(get_secret(config_dir, MQTT_PASSWORD_KEY))}


@router.post("/system/home-assistant/test")
async def test_home_assistant_push(request: Request) -> dict:
    import asyncio

    from app.network.ha_mqtt import MQTT_PASSWORD_KEY, probe_mqtt_connection
    from app.network.home_assistant import (
        sanitize_entity_prefix,
        test_home_assistant_connection,
    )
    from app.system.secrets import get_secret

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    ha = cfg.home_assistant

    if ha.url.strip():
        rest = await test_home_assistant_connection(ha.url, ha.token, ha.verify_ssl)
    else:
        rest = {"ok": False, "skipped": True, "message": "REST push URL not configured."}

    mqtt_pusher = getattr(state, "ha_mqtt_pusher", None)
    if ha.mqtt_enabled and ha.mqtt_host.strip():
        pw = get_secret(state.config_store.path.parent, MQTT_PASSWORD_KEY)
        prefix = sanitize_entity_prefix(ha.entity_prefix, cfg.system.node_role)
        mqtt = await asyncio.to_thread(
            probe_mqtt_connection,
            ha.mqtt_host.strip(),
            ha.mqtt_port,
            username=ha.mqtt_user,
            password=pw,
            use_tls=ha.mqtt_tls,
            client_id=f"hydrasound-test-{prefix}",
        )
        if mqtt_pusher is not None:
            mqtt_pusher.last_push_ok = bool(mqtt.get("ok"))
            mqtt_pusher.last_error = "" if mqtt.get("ok") else str(mqtt.get("error") or "connection failed")
    elif not ha.mqtt_enabled:
        mqtt = {"ok": False, "skipped": True, "message": "MQTT Auto-Discovery is disabled."}
    else:
        mqtt = {"ok": False, "skipped": True, "message": "MQTT broker host not configured."}

    pusher = getattr(state, "ha_pusher", None)
    push_res = None
    if rest.get("ok") and pusher and ha.enabled:
        push_res = await pusher.push_once(force=True)

    checked = [r for r in (rest, mqtt) if not r.get("skipped")]
    overall_ok = bool(checked) and all(r.get("ok") for r in checked)
    summary_parts = []
    if not rest.get("skipped"):
        summary_parts.append(f"REST: {'Good' if rest.get('ok') else 'Fail'} ({rest.get('message') or rest.get('error') or ''})")
    if not mqtt.get("skipped"):
        summary_parts.append(f"MQTT: {'Good' if mqtt.get('ok') else 'Fail'} ({mqtt.get('message') or mqtt.get('error') or ''})")

    out: dict = {
        "ok": overall_ok,
        "message": " | ".join(summary_parts) if summary_parts else "Nothing configured to test.",
        "rest": rest,
        "mqtt": mqtt,
    }
    if not overall_ok:
        errs = [
            f"{name}: {r.get('error') or r.get('message') or 'failed'}"
            for name, r in (("REST", rest), ("MQTT", mqtt))
            if not r.get("skipped") and not r.get("ok")
        ]
        out["error"] = "; ".join(errs) if errs else "No Home Assistant REST URL or MQTT broker configured."
    if push_res is not None:
        out["push"] = push_res
    return out
