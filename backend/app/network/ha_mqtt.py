"""Home Assistant MQTT Auto-Discovery publisher (zero external dependencies).

Uses a minimal MQTT 3.1.1 client over stdlib ``socket`` / ``ssl`` (CONNECT, QoS 0 PUBLISH
with optional retain, DISCONNECT) so Hydra Sound appears as a full **Device** under
Home Assistant -> Settings -> Devices & Services -> MQTT without installing ``paho-mqtt``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import ssl
import struct
from pathlib import Path
from typing import Any

from app.network.home_assistant import _HEALTH_STATES, sanitize_entity_prefix
from app.system.secrets import get_secret

logger = logging.getLogger(__name__)
MQTT_PASSWORD_KEY = "ha_mqtt_password"


def _encode_str(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


def _encode_varlen(length: int) -> bytes:
    out = bytearray()
    while True:
        byte = length % 128
        length //= 128
        if length > 0:
            byte |= 0x80
        out.append(byte)
        if length == 0:
            break
    return bytes(out)


def _connect_packet(client_id: str, username: str = "", password: str = "", keepalive_s: int = 30) -> bytes:
    flags = 0x02  # Clean Session
    payload = _encode_str(client_id)
    if username:
        flags |= 0x80
        payload += _encode_str(username)
    if password:
        flags |= 0x40
        payload += _encode_str(password)
    variable = _encode_str("MQTT") + bytes([0x04, flags]) + struct.pack("!H", keepalive_s)
    remaining = variable + payload
    return b"\x10" + _encode_varlen(len(remaining)) + remaining


def _publish_packet(topic: str, payload: str, *, retain: bool = False) -> bytes:
    header = 0x30 | (0x01 if retain else 0x00)  # QoS 0
    body = _encode_str(topic) + payload.encode("utf-8")
    return bytes([header]) + _encode_varlen(len(body)) + body


def _disconnect_packet() -> bytes:
    return b"\xe0\x00"


def _connack_error(code: int) -> str:
    reasons = {
        1: "unacceptable MQTT protocol version",
        2: "client identifier rejected",
        3: "MQTT server unavailable",
        4: "bad username or password",
        5: "not authorized",
    }
    label = reasons.get(code, "broker rejected connection")
    return f"MQTT CONNACK rejected: {label} (code={code})"


def probe_mqtt_connection(
    host: str,
    port: int,
    *,
    username: str = "",
    password: str = "",
    use_tls: bool = False,
    client_id: str = "hydrasound-test",
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Perform a real MQTT 3.1.1 CONNECT/CONNACK handshake and return a good/fail dict."""
    target = (host or "").strip()
    if not target:
        return {"ok": False, "error": "MQTT broker host is not set."}
    raw_sock: socket.socket | None = None
    sock: socket.socket | None = None
    try:
        raw_sock = socket.create_connection((target, int(port)), timeout=timeout)
        sock = raw_sock
        if use_tls:
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(raw_sock, server_hostname=target)
        sock.sendall(_connect_packet(client_id, username=username, password=password))
        connack = sock.recv(4)
        if len(connack) < 4 or connack[0] != 0x20 or connack[3] != 0x00:
            code = connack[3] if len(connack) >= 4 else -1
            return {"ok": False, "error": _connack_error(code)}
        sock.sendall(_disconnect_packet())
        tls_note = " (TLS)" if use_tls else ""
        return {"ok": True, "message": f"Connected to {target}:{int(port)}{tls_note}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        elif raw_sock is not None:
            try:
                raw_sock.close()
            except OSError:
                pass


def publish_batch(
    host: str,
    port: int,
    messages: list[tuple[str, str, bool]],
    *,
    username: str = "",
    password: str = "",
    use_tls: bool = False,
    client_id: str = "hydrasound",
    timeout: float = 5.0,
) -> None:
    """Connect once, send all ``(topic, payload, retain)`` messages, and disconnect."""
    if not host or not messages:
        return
    raw_sock = socket.create_connection((host, port), timeout=timeout)
    sock: socket.socket = raw_sock
    try:
        if use_tls:
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        sock.sendall(_connect_packet(client_id, username=username, password=password))
        # Read CONNACK (4 bytes: 0x20, 0x02, flags, return_code).
        connack = sock.recv(4)
        if len(connack) < 4 or connack[0] != 0x20 or connack[3] != 0x00:
            code = connack[3] if len(connack) >= 4 else -1
            raise OSError(_connack_error(code))
        for topic, payload, retain in messages:
            sock.sendall(_publish_packet(topic, payload, retain=retain))
        sock.sendall(_disconnect_packet())
    finally:
        sock.close()


def build_discovery_messages(app_state: Any, *, sw_version: str = "") -> list[tuple[str, str, bool]]:
    """Build retained HA MQTT discovery payloads sharing a single Device block."""
    cfg = app_state.config_store.get()
    ha = cfg.home_assistant
    role = cfg.system.node_role
    prefix = sanitize_entity_prefix(ha.entity_prefix, role)
    disc = (ha.mqtt_discovery_prefix or "homeassistant").strip().strip("/")
    base = f"hydrasound/{prefix}"
    avail_topic = f"{base}/availability"
    friendly = "Hydra Sound (DBA Slave)" if role == "slave_dba" else "Hydra Sound"
    device = {
        "identifiers": [f"hydrasound_{prefix}"],
        "name": friendly,
        "manufacturer": "Hydra Sound",
        "model": f"Hydra Sound ({role})",
        "sw_version": sw_version or "unknown",
    }

    sensors = [
        ("state", "Playback State", None, "mdi:play-pause", None),
        ("source", "Source", None, "mdi:audio-input-stereo-minijack", None),
        ("profile", "Active Profile", None, "mdi:tune", None),
        ("health", "Health", None, "mdi:heart-pulse", None),
        ("volume", "Volume", "%", "mdi:volume-high", "measurement"),
        ("sample_rate", "Sample Rate", "Hz", "mdi:waveform", "measurement"),
    ]
    msgs: list[tuple[str, str, bool]] = []
    for key, name, unit, icon, state_class in sensors:
        cfg_payload: dict[str, Any] = {
            "name": name,
            "unique_id": f"hydrasound_{prefix}_{key}",
            "state_topic": f"{base}/{key}",
            "availability_topic": avail_topic,
            "icon": icon,
            "device": device,
        }
        if unit:
            cfg_payload["unit_of_measurement"] = unit
        if state_class:
            cfg_payload["state_class"] = state_class
        msgs.append((f"{disc}/sensor/{prefix}_{key}/config", json.dumps(cfg_payload), True))

    muted_cfg = {
        "name": "Muted",
        "unique_id": f"hydrasound_{prefix}_muted",
        "state_topic": f"{base}/muted",
        "payload_on": "ON",
        "payload_off": "OFF",
        "availability_topic": avail_topic,
        "icon": "mdi:volume-mute",
        "device": device,
    }
    msgs.append((f"{disc}/binary_sensor/{prefix}_muted/config", json.dumps(muted_cfg), True))
    return msgs


def build_state_messages(app_state: Any) -> list[tuple[str, str, bool]]:
    """Build current state payloads matching ``build_discovery_messages`` topics."""
    cfg = app_state.config_store.get()
    role = cfg.system.node_role
    prefix = sanitize_entity_prefix(cfg.home_assistant.entity_prefix, role)
    base = f"hydrasound/{prefix}"
    orch = getattr(app_state, "orchestrator", None)
    stream = getattr(orch, "stream", None)
    play_state = getattr(stream, "state", "idle") or "idle"
    source = getattr(stream, "source", "") or "none"
    rate = getattr(stream, "sample_rate", None) or 0
    profile = cfg.profiles.get(cfg.profiles.active_id) if cfg.profiles.enabled else None
    profile_val = profile.id if profile else "off"
    snap = getattr(app_state, "last_audio_health", None)
    ov = snap.get("overall") if isinstance(snap, dict) else None
    raw_health = (ov.get("level") or ov.get("status")) if isinstance(ov, dict) else ov
    health_val = _HEALTH_STATES.get(str(raw_health or "").lower(), str(raw_health or "good"))
    return [
        (f"{base}/availability", "online", True),
        (f"{base}/state", str(play_state), True),
        (f"{base}/source", str(source), True),
        (f"{base}/profile", str(profile_val), True),
        (f"{base}/health", str(health_val), True),
        (f"{base}/volume", str(cfg.volume.current_volume), True),
        (f"{base}/sample_rate", str(rate), True),
        (f"{base}/muted", "ON" if cfg.volume.muted else "OFF", True),
    ]


class HomeAssistantMqttPusher:
    """Background task publishing HA MQTT Auto-Discovery configs and live states."""

    def __init__(self, app_state: Any) -> None:
        self.state = app_state
        self._task: asyncio.Task | None = None
        self._discovery_sent = False
        self.last_error = ""
        self.last_push_ok = False

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        # Mark offline cleanly on shutdown if MQTT was enabled.
        try:
            cfg = self.state.config_store.get()
            ha = cfg.home_assistant
            if ha.mqtt_enabled and ha.mqtt_host:
                prefix = sanitize_entity_prefix(ha.entity_prefix, cfg.system.node_role)
                pw = get_secret(self.state.config_store.path.parent, MQTT_PASSWORD_KEY)
                await asyncio.to_thread(
                    publish_batch,
                    ha.mqtt_host,
                    ha.mqtt_port,
                    [(f"hydrasound/{prefix}/availability", "offline", True)],
                    username=ha.mqtt_user,
                    password=pw,
                    use_tls=ha.mqtt_tls,
                    client_id=f"hydrasound-{prefix}",
                )
        except Exception:
            pass

    def reset_discovery(self) -> None:
        self._discovery_sent = False

    def get_status(self) -> dict[str, Any]:
        return {
            "discovery_sent": self._discovery_sent,
            "last_push_ok": self.last_push_ok,
            "last_error": self.last_error,
        }

    async def push_once(self, *, include_discovery: bool = False) -> None:
        cfg = self.state.config_store.get()
        ha = cfg.home_assistant
        if not ha.mqtt_enabled or not (ha.mqtt_host or "").strip():
            return
        config_dir: Path = self.state.config_store.path.parent
        pw = get_secret(config_dir, MQTT_PASSWORD_KEY)
        prefix = sanitize_entity_prefix(ha.entity_prefix, cfg.system.node_role)
        ver_info = getattr(self.state, "cluster_version_info", None) or {}
        sw_ver = (
            ver_info.get("app_version")
            or ver_info.get("git_tag")
            or getattr(getattr(self.state, "app", None), "version", "")
            or "unknown"
        )
        msgs: list[tuple[str, str, bool]] = []
        if include_discovery or not self._discovery_sent:
            msgs += build_discovery_messages(self.state, sw_version=sw_ver)
        msgs += build_state_messages(self.state)
        await asyncio.to_thread(
            publish_batch,
            ha.mqtt_host.strip(),
            ha.mqtt_port,
            msgs,
            username=ha.mqtt_user,
            password=pw,
            use_tls=ha.mqtt_tls,
            client_id=f"hydrasound-{prefix}",
        )
        self._discovery_sent = True
        self.last_push_ok = True
        self.last_error = ""

    async def _run(self) -> None:
        while True:
            try:
                cfg = self.state.config_store.get()
                ha = cfg.home_assistant
                interval = max(5, int(ha.push_interval_s))
                if ha.mqtt_enabled and (ha.mqtt_host or "").strip():
                    await self.push_once()
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_push_ok = False
                self.last_error = str(exc)
                logger.warning("[ha_mqtt] Push failed: %s", exc)
                await asyncio.sleep(30)
