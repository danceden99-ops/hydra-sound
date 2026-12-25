"""Tests for Home Assistant REST API push integration."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch


class TestHomeAssistantPush(unittest.TestCase):
    def test_sanitize_entity_prefix_differentiates_slave(self) -> None:
        from app.network.home_assistant import sanitize_entity_prefix

        self.assertEqual(sanitize_entity_prefix("hydrasound", "master"), "hydrasound")
        self.assertEqual(sanitize_entity_prefix("hydrasound", "slave_dba"), "hydrasound_slave")
        self.assertEqual(sanitize_entity_prefix("My Living Room!", "slave_dba"), "my_living_room")

    def test_build_ha_entities_master_and_slave(self) -> None:
        from app.config import HydraConfig
        from app.network.home_assistant import build_ha_entities

        cfg = HydraConfig()
        cfg.system.node_role = "master"
        cfg.dba.enabled = True
        cfg.dba.paired_slave_ip = "192.168.121.112"
        cfg.volume.current_volume = 40

        stream = SimpleNamespace(
            state="playing",
            source="qobuz",
            title="Test Track",
            artist="Test Artist",
            album="Test Album",
            artwork_url="https://example.com/art.jpg",
            sample_rate=96000,
            bit_depth=24,
            output_format="32-bit / 96.0 kHz / S32_LE",
        )
        aes67_tx = MagicMock()
        aes67_tx.get_status = MagicMock(return_value={"running": True, "packets_sent": 123})
        slave_health = MagicMock()
        slave_health.get_status = MagicMock(
            return_value={
                "online": True,
                "ptp_lock_state": "SLAVE_LOCKED",
                "aes67_status": "connected",
            }
        )
        ptp_mgr = MagicMock()
        ptp_mgr.get_status_dict = MagicMock(return_value={"status": {"lock_state": "MASTER_GM", "offset_ns": 0}})

        state = SimpleNamespace(
            config_store=SimpleNamespace(get=lambda: cfg),
            orchestrator=SimpleNamespace(stream=stream, renderers={}),
            last_audio_health={
                "overall": {"level": "yellow", "issues": [{"message": "CPU usage 91.0%"}]},
                "xruns": {"total": 2},
                "temperature_c": 45.0,
                "camilladsp": {"processing_load": 12.5},
            },
            ptp_manager=ptp_mgr,
            slave_health=slave_health,
            aes67_tx=aes67_tx,
        )

        entities = dict(build_ha_entities(state))
        self.assertIn("media_player.hydrasound", entities)
        self.assertEqual(entities["media_player.hydrasound"]["state"], "playing")
        self.assertAlmostEqual(entities["media_player.hydrasound"]["attributes"]["volume_level"], 0.4)
        health = entities["sensor.hydrasound_health"]
        self.assertEqual(health["state"], "degraded")
        self.assertEqual(health["attributes"]["issues"], ["CPU usage 91.0%"])
        self.assertEqual(health["attributes"]["camilladsp_load"], 12.5)
        self.assertEqual(health["attributes"]["temp_c"], 45.0)
        # Profiles are off by default.
        self.assertEqual(entities["sensor.hydrasound_profile"]["state"], "off")

        cfg.profiles.enabled = True
        cfg.profiles.active_id = "home_theater"
        entities = dict(build_ha_entities(state))
        profile = entities["sensor.hydrasound_profile"]
        self.assertEqual(profile["state"], "home_theater")
        self.assertEqual(profile["attributes"]["profile_name"], "Home Theater")
        self.assertEqual(entities["media_player.hydrasound"]["attributes"]["profile"], "home_theater")
        self.assertEqual(entities["sensor.hydrasound_dba"]["state"], "active")
        self.assertEqual(entities["sensor.hydrasound_dba"]["attributes"]["slave_aes67_status"], "connected")

    def test_pusher_skips_unchanged_until_interval(self) -> None:
        from app.config import HydraConfig
        from app.network.home_assistant import HomeAssistantPusher

        cfg = HydraConfig()
        cfg.home_assistant.enabled = True
        cfg.home_assistant.url = "http://192.168.121.50:8123"
        cfg.home_assistant.token = "secret-token"
        cfg.home_assistant.push_interval_s = 60

        state = SimpleNamespace(
            config_store=SimpleNamespace(get=lambda: cfg),
            orchestrator=SimpleNamespace(stream=SimpleNamespace(state="idle"), renderers={}),
            last_audio_health=None,
        )
        pusher = HomeAssistantPusher(state)

        fake_resp = MagicMock(status_code=200, text="ok")
        fake_client = MagicMock()
        fake_client.post = AsyncMock(return_value=fake_resp)
        fake_cm = MagicMock()
        fake_cm.__aenter__ = AsyncMock(return_value=fake_client)
        fake_cm.__aexit__ = AsyncMock(return_value=None)

        with patch("app.network.home_assistant.httpx.AsyncClient", return_value=fake_cm):
            res1 = asyncio.run(pusher.push_once())
            res2 = asyncio.run(pusher.push_once())

        self.assertTrue(res1["ok"])
        self.assertEqual(res1["pushed"], 2)  # media player and profile
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["pushed"], 0)
