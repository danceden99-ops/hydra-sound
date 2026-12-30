"""Web addresses: network, Wi-Fi, Bluetooth and AES67 discovery."""

from __future__ import annotations

import asyncio
import logging
from typing import Literal

from app.config import (
    HydraConfig,
    NetworkConfig,
)
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

router = APIRouter()
logger = logging.getLogger("app.api.routes")


class WiFiConnectRequest(BaseModel):
    ssid: str
    password: str = ""
    country: str = "US"


@router.put("/config/network")
async def update_network_config(payload: NetworkConfig, request: Request) -> dict:
    import re

    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    if payload.wifi_password == "********":
        payload.wifi_password = cfg.network.wifi_password
    payload.wifi_power_save = cfg.network.wifi_power_save  # only changed via its own endpoint
    payload.wifi_enabled = cfg.network.wifi_enabled
    payload.wifi_band = cfg.network.wifi_band
    # Normalize single consolidated Network name (RFC-1123: lowercase, digits, hyphens)
    raw_name = (payload.hostname or "").strip().lower()
    clean_name = re.sub(r"[^a-z0-9-]+", "-", raw_name).strip("-") or "hydrasound"
    payload.hostname = clean_name
    cfg.network = payload
    # Keep streaming renderers and Cluster Manager synced to the single Network name
    prev_renderers = cfg.renderers.model_copy(deep=True)
    name_changed = (
        cfg.renderers.device_name != clean_name
        or cfg.cluster.unit_name != clean_name
    )
    cfg.renderers.device_name = clean_name
    cfg.renderers.spotify.device_name = clean_name
    cfg.renderers.qobuz.device_name = clean_name
    cfg.renderers.airplay.device_name = clean_name
    cfg.renderers.dlna.device_name = clean_name
    cfg.renderers.slimproto.device_name = clean_name
    cfg.renderers.googlecast.device_name = clean_name
    cfg.renderers.bluetooth.device_name = clean_name
    cfg.cluster.unit_name = clean_name
    state.config_store.save(cfg)
    if name_changed:
        state.orchestrator.start_enabled_renderers(cfg, previous_renderers=prev_renderers)
    res = state.network_manager.apply(cfg.network)
    return {"ok": res["ok"], "details": res}


@router.get("/network/wifi/scan")
async def scan_wifi_networks(request: Request, country: str = "") -> list[dict]:
    cfg: HydraConfig = request.app.state.config_store.get()
    cc = (country or cfg.network.wifi_country or "US").strip().upper()
    return request.app.state.network_manager.scan_wifi(country=cc)


class WifiPowerSaveRequest(BaseModel):
    enabled: bool


class WifiBandRequest(BaseModel):
    band: Literal["auto", "2.4ghz", "5ghz"]


@router.get("/network/wifi/radio")
async def get_wifi_radio(request: Request) -> dict:
    cfg: HydraConfig = request.app.state.config_store.get()
    return await asyncio.to_thread(request.app.state.network_manager.get_wifi_radio_status, cfg.network)


@router.post("/network/wifi/radio")
async def set_wifi_radio(payload: WifiPowerSaveRequest, request: Request) -> dict:
    state = request.app.state
    res = await asyncio.to_thread(state.network_manager.set_wifi_radio, payload.enabled)
    if res.get("ok"):
        cfg: HydraConfig = state.config_store.get()
        cfg.network.wifi_enabled = payload.enabled
        state.config_store.save(cfg)
        res["status"] = await asyncio.to_thread(state.network_manager.get_wifi_radio_status, cfg.network)
    return res


@router.post("/network/wifi/band")
async def set_wifi_band(payload: WifiBandRequest, request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    res = await asyncio.to_thread(
        state.network_manager.set_wifi_band, payload.band, cfg.network.wifi_ssid
    )
    if res.get("ok"):
        cfg.network.wifi_band = payload.band
        state.config_store.save(cfg)
        res["status"] = await asyncio.to_thread(state.network_manager.get_wifi_radio_status, cfg.network)
    return res


@router.get("/network/wifi/power-save")
async def get_wifi_power_save(request: Request) -> dict:
    cfg: HydraConfig = request.app.state.config_store.get()
    return await asyncio.to_thread(request.app.state.network_manager.get_wifi_power_save, cfg.network)


@router.post("/network/wifi/power-save")
async def set_wifi_power_save(payload: WifiPowerSaveRequest, request: Request) -> dict:
    state = request.app.state
    res = await asyncio.to_thread(state.network_manager.set_wifi_power_save, payload.enabled)
    if res.get("ok"):
        cfg: HydraConfig = state.config_store.get()
        cfg.network.wifi_power_save = "on" if payload.enabled else "off"
        state.config_store.save(cfg)
        res["status"] = await asyncio.to_thread(state.network_manager.get_wifi_power_save, cfg.network)
    return res


@router.post("/network/wifi/connect")
async def connect_wifi_network(payload: WiFiConnectRequest, request: Request) -> dict:
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    password = (
        cfg.network.wifi_password
        if payload.password == "********"
        else payload.password
    )
    cfg.network.wifi_ssid = payload.ssid
    cfg.network.wifi_password = password
    cfg.network.wifi_country = (payload.country or "US").strip().upper()
    cfg.network.wifi_enabled = True
    state.config_store.save(cfg)
    return state.network_manager.connect_wifi(
        payload.ssid,
        password,
        country=cfg.network.wifi_country,
        band=cfg.network.wifi_band,
    )


@router.get("/aes67/streams")
async def get_aes67_streams(request: Request) -> dict:
    """AES67 streams heard via SAP announcements while the AES67 receiver is running."""
    renderer = request.app.state.orchestrator.renderers.get("aes67")
    streams = renderer.get_discovered() if renderer is not None else []
    return {"streams": streams}


@router.get("/bluetooth/status")
async def get_bluetooth_status(request: Request) -> dict:
    bt = request.app.state.orchestrator.renderers.get("bluetooth")
    return bt.get_status() if bt is not None else {"installed": False, "running": False}


@router.post("/bluetooth/pair")
async def trigger_bluetooth_pairing(request: Request, timeout_sec: int = 60) -> dict:
    """Open a discoverable Bluetooth pairing window for inbound A2DP connections."""
    state = request.app.state
    cfg: HydraConfig = state.config_store.get()
    bt = state.orchestrator.renderers.get("bluetooth")
    if bt is None or not bt.is_enabled(cfg):
        raise HTTPException(
            status_code=409, detail="Enable Bluetooth (A2DP) in Services before pairing."
        )
    res = await bt.trigger_pairing_window(
        duration_sec=max(10, min(300, timeout_sec)),
        auto_trust=cfg.renderers.bluetooth.auto_trust,
    )
    if not res.get("ok"):
        raise HTTPException(
            status_code=500, detail=str(res.get("error") or "Bluetooth pairing failed")
        )
    return {"status": "ok", "message": f"Pairing mode enabled for {timeout_sec} seconds.", **res}
