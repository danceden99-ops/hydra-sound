"""Tests for Home Assistant MQTT Auto-Discovery (zero-dependency MQTT 3.1.1 client)."""

from __future__ import annotations

import json
import socket
import threading
from types import SimpleNamespace

import pytest
from app.config import ConfigStore
from app.network.ha_mqtt import (
    _connect_packet,
    _publish_packet,
    build_discovery_messages,
    build_state_messages,
    probe_mqtt_connection,
    publish_batch,
)


def _fake_state(tmp_path, role: str = "master") -> SimpleNamespace:
    store = ConfigStore(tmp_path / "config.json")
    cfg = store.get()
    cfg.system.node_role = role
    cfg.home_assistant.mqtt_enabled = True
    cfg.home_assistant.mqtt_host = "127.0.0.1"
    cfg.volume.current_volume = 35
    cfg.volume.muted = True
    store.save(cfg)
    stream = SimpleNamespace(state="playing", source="qobuz", sample_rate=96000)
    return SimpleNamespace(
        config_store=store,
        orchestrator=SimpleNamespace(stream=stream),
        last_audio_health={"overall": {"status": "green"}},
        app=SimpleNamespace(version="9.5.1"),
    )


def test_packet_encoding() -> None:
    pkt = _connect_packet("hydra-test", username="u", password="p")
    assert pkt[0] == 0x10
    assert b"MQTT" in pkt
    assert b"hydra-test" in pkt
    pub = _publish_packet("homeassistant/sensor/x/config", "{}", retain=True)
    assert pub[0] == 0x31
    assert b"homeassistant/sensor/x/config" in pub


def test_discovery_and_state_messages(tmp_path) -> None:
    state = _fake_state(tmp_path, role="master")
    disc = build_discovery_messages(state, sw_version="9.5.1")
    assert len(disc) == 7
    topic, payload, retain = disc[0]
    assert topic.startswith("homeassistant/sensor/hydrasound_")
    assert retain is True
    data = json.loads(payload)
    assert data["device"]["manufacturer"] == "Hydra Sound"
    assert data["device"]["sw_version"] == "9.5.1"
    assert data["availability_topic"] == "hydrasound/hydrasound/availability"

    states = {t: p for t, p, _ in build_state_messages(state)}
    assert states["hydrasound/hydrasound/state"] == "playing"
    assert states["hydrasound/hydrasound/source"] == "qobuz"
    assert states["hydrasound/hydrasound/sample_rate"] == "96000"
    assert states["hydrasound/hydrasound/muted"] == "ON"
    assert states["hydrasound/hydrasound/availability"] == "online"
    assert states["hydrasound/hydrasound/health"] == "good"

    # Real runtime shape uses overall.level = "green"/"yellow"/"red"
    state.last_audio_health = {"overall": {"level": "yellow"}}
    yellow_states = {t: p for t, p, _ in build_state_messages(state)}
    assert yellow_states["hydrasound/hydrasound/health"] == "degraded"

    slave_state = _fake_state(tmp_path / "slave", role="slave_dba")
    slave_disc = build_discovery_messages(slave_state, sw_version="9.5.1")
    assert slave_disc[0][0].startswith("homeassistant/sensor/hydrasound_slave_")


def test_publish_batch_loopback_broker() -> None:
    received = bytearray()
    ready = threading.Event()
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    port = server.getsockname()[1]
    server.listen(1)

    def serve() -> None:
        ready.set()
        conn, _ = server.accept()
        try:
            first = conn.recv(1024)
            received.extend(first)
            conn.sendall(b"\x20\x02\x00\x00")  # CONNACK accepted
            while chunk := conn.recv(1024):
                received.extend(chunk)
        finally:
            conn.close()
            server.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    ready.wait(timeout=2)
    publish_batch(
        "127.0.0.1",
        port,
        [("hydrasound/hydrasound/state", "playing", True)],
        username="u",
        password="p",
        client_id="hydra-loop",
    )
    t.join(timeout=2)
    assert b"hydra-loop" in received
    assert b"hydrasound/hydrasound/state" in received
    assert b"playing" in received


def test_publish_batch_rejected_connack() -> None:
    ready = threading.Event()
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    port = server.getsockname()[1]
    server.listen(1)

    def serve() -> None:
        ready.set()
        conn, _ = server.accept()
        try:
            conn.recv(1024)
            conn.sendall(b"\x20\x02\x00\x05")  # CONNACK not authorized
        finally:
            conn.close()
            server.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    ready.wait(timeout=2)
    with pytest.raises(OSError, match="code=5"):
        publish_batch("127.0.0.1", port, [("t", "v", False)])
    t.join(timeout=2)


def test_mqtt_connection_status() -> None:
    assert probe_mqtt_connection("", 1883)["ok"] is False

    # Loopback broker accepting connection
    ready = threading.Event()
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    port = server.getsockname()[1]
    server.listen(1)

    def serve_ok() -> None:
        ready.set()
        conn, _ = server.accept()
        try:
            conn.recv(1024)
            conn.sendall(b"\x20\x02\x00\x00")
            conn.recv(16)
        finally:
            conn.close()
            server.close()

    t = threading.Thread(target=serve_ok, daemon=True)
    t.start()
    ready.wait(timeout=2)
    res = probe_mqtt_connection("127.0.0.1", port, username="u", password="p")
    t.join(timeout=2)
    assert res["ok"] is True
    assert f"127.0.0.1:{port}" in res["message"]

    # Loopback broker rejecting connection (code=5: not authorized)
    ready2 = threading.Event()
    server2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server2.bind(("127.0.0.1", 0))
    port2 = server2.getsockname()[1]
    server2.listen(1)

    def serve_fail() -> None:
        ready2.set()
        conn, _ = server2.accept()
        try:
            conn.recv(1024)
            conn.sendall(b"\x20\x02\x00\x05")
        finally:
            conn.close()
            server2.close()

    t2 = threading.Thread(target=serve_fail, daemon=True)
    t2.start()
    ready2.wait(timeout=2)
    fail = probe_mqtt_connection("127.0.0.1", port2)
    t2.join(timeout=2)
    assert fail["ok"] is False
    assert "not authorized" in fail["error"]
    assert "code=5" in fail["error"]
