"""Unit tests for Hydra Sound PTP-Synchronized Double Bass Array (DBA) modules."""

from __future__ import annotations

import io
import math
import sys
import unittest
import zipfile
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

try:
    import pydantic  # noqa: F401
    import yaml  # noqa: F401
    HAS_DEPS = True
except ImportError:
    HAS_DEPS = False


class TestTestToneGenerators(unittest.TestCase):
    def test_sine_wav_header_and_size(self) -> None:
        from app.audio.testtones import generate_sine_wav_bytes

        wav = generate_sine_wav_bytes(freq_hz=35.0, duration_s=0.5, sample_rate=48000)
        self.assertEqual(wav[:4], b"RIFF")
        self.assertEqual(wav[8:12], b"WAVE")
        # 0.5s * 48000 * 2ch * 2bytes + 44 header
        self.assertEqual(len(wav), 44 + 24000 * 4)

    def test_bandlimited_pink_noise_wav(self) -> None:
        from app.audio.testtones import generate_bandlimited_pink_noise_wav_bytes

        wav = generate_bandlimited_pink_noise_wav_bytes(low_hz=30.0, high_hz=80.0, duration_s=0.5, sample_rate=48000)
        self.assertEqual(wav[:4], b"RIFF")
        self.assertEqual(len(wav), 44 + 24000 * 4)


@unittest.skipUnless(HAS_DEPS, "pydantic/pyyaml not installed in this Python environment")
class TestPTPAndDiscovery(unittest.TestCase):
    def test_parse_ethtool_t_ready(self) -> None:
        from app.network.ptp import parse_ethtool_eee, parse_ethtool_t

        sample = (
            "Time stamping parameters for eth0:\n"
            "Capabilities:\n"
            "\thardware-transmit\n"
            "\thardware-receive\n"
            "\thardware-raw-clock\n"
            "PTP Hardware Clock: 0\n"
        )
        caps = parse_ethtool_t(sample, "eth0", phc_exists_fn=lambda d: d == "/dev/ptp0")
        self.assertTrue(caps.hw_ptp_ready)
        self.assertEqual(caps.phc_index, 0)
        self.assertEqual(caps.phc_device, "/dev/ptp0")
        self.assertTrue(parse_ethtool_eee("EEE status: disabled\n"))
        self.assertFalse(parse_ethtool_eee("EEE status: enabled - active\n"))

        trixie = (
            "Time stamping parameters for eth0:\n"
            "Capabilities:\n"
            "\thardware-transmit\n"
            "\thardware-receive\n"
            "\thardware-raw-clock\n"
            "Hardware timestamp provider index: 0\n"
        )
        caps_trixie = parse_ethtool_t(trixie, "eth0", phc_exists_fn=lambda d: d == "/dev/ptp0")
        self.assertTrue(caps_trixie.hw_ptp_ready)
        self.assertEqual(caps_trixie.phc_device, "/dev/ptp0")

    def test_parse_ethtool_t_none(self) -> None:
        from app.network.ptp import parse_ethtool_t

        sample = "Time stamping parameters for wlan0:\nCapabilities:\n\tsoftware-transmit\nPTP Hardware Clock: none\n"
        caps = parse_ethtool_t(sample, "wlan0")
        self.assertFalse(caps.hw_ptp_ready)
        self.assertIsNone(caps.phc_index)

    def test_parse_pmc_and_render_ptp4l(self) -> None:
        from app.config import PTPConfig
        from app.network.ptp import parse_pmc_output, render_ptp4l_config

        pmc = "offsetFromMaster -85\nmeanPathDelay 1420\ngmIdentity b827eb.fffe.123456\nportState SLAVE\n"
        parsed = parse_pmc_output(pmc)
        self.assertEqual(parsed["offset_ns"], -85.0)
        self.assertEqual(parsed["mean_path_delay_ns"], 1420.0)
        self.assertEqual(parsed["port_state"], "SLAVE")

        conf_m = render_ptp4l_config(PTPConfig(), "master")
        conf_s = render_ptp4l_config(PTPConfig(), "slave_dba")
        self.assertIn("slaveOnly               0", conf_m)
        self.assertIn("slaveOnly               1", conf_s)
        self.assertIn("dscp_event              46", conf_m)

    def test_parse_avahi_browse(self) -> None:
        from app.network.dba_discovery import parse_avahi_browse_output

        line = '=;eth0;IPv4;Hydra Sound DBA Slave;_hydrasound-dba._tcp;local;hydrasound-dba.local;192.168.1.50;8000;"role=slave_dba" "uuid=abc-123" "ptp_hw_capable=true" "ptp_locked=true"'
        nodes = parse_avahi_browse_output(line, now=100.0)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].ip, "192.168.1.50")
        self.assertTrue(nodes[0].ptp_hw_capable)
        self.assertTrue(nodes[0].ptp_locked)

    def test_evaluate_ptp_confidence(self) -> None:
        from app.network.ptp import evaluate_ptp_confidence

        master_ok = {"capabilities": {"hw_ptp_ready": True, "phc_device": "/dev/ptp0", "eee_disabled": True}, "status": {"lock_state": "MASTER_GM"}}
        slave_ok = {"capabilities": {"hw_ptp_ready": True, "phc_device": "/dev/ptp0", "eee_disabled": True}, "status": {"lock_state": "SLAVE_LOCKED", "offset_ns": 120.0, "mean_path_delay_ns": 1400.0}}
        res_pass = evaluate_ptp_confidence(master_ok, slave_ok, [0.4, 0.5, 0.45])
        self.assertEqual(res_pass["verdict"], "PASS")

        slave_no_hw = {"capabilities": {"hw_ptp_ready": False, "eee_disabled": False}, "status": {"lock_state": "FALLBACK"}}
        res_fail = evaluate_ptp_confidence(master_ok, slave_no_hw, [0.5, 0.6], failed_probes=1)
        self.assertEqual(res_fail["verdict"], "FAIL")


@unittest.skipUnless(HAS_DEPS, "pydantic/pyyaml not installed in this Python environment")
class TestAES67TxAndDBAPipeline(unittest.TestCase):
    def test_sdp_and_rtp_and_pcm_encoding(self) -> None:
        from app.renderers.aes67_tx import (
            build_aes67_sdp,
            build_rtp_packet,
            encode_pcm_to_aes67,
        )

        sdp = build_aes67_sdp(
            stream_name="Hydra DBA",
            origin_ip="192.168.1.10",
            multicast_group="239.69.10.1",
            port=5004,
            sample_rate=96000,
            ptp_gm_id="b8-27-eb-ff-fe-12-34-56",
        )
        self.assertIn("a=ts-refclk:ptp=IEEE1588-2008:b8-27-eb-ff-fe-12-34-56:0", sdp)
        self.assertIn("a=rtpmap:96 L24/96000/2", sdp)

        # S32_LE -> L24 BE
        pcm = b"\x00\x11\x22\x33"
        l24 = encode_pcm_to_aes67(pcm, in_sample_bytes=4, encoding="L24")
        self.assertEqual(l24, b"\x33\x22\x11")

        pkt = build_rtp_packet(96, 1, 48000, 0x12345678, l24)
        self.assertEqual(len(pkt), 15)
        self.assertEqual(pkt[0], 0x80)

    def test_dba_timing_and_acoustics_and_camilladsp(self) -> None:
        from app.audio.dba_pipeline import (
            build_rear_dba_camilladsp_config,
            compute_rear_dba_delay_ms,
            compute_room_acoustics,
        )
        from app.config import AudioOutputConfig, DBAConfig, VolumeConfig

        # Example from Section 4.2: 6.0m room, 1.5ms front extra, 3.0ms AES67, 0.5ms DAC -> 15.49 ms
        delay = compute_rear_dba_delay_ms(6.0, front_extra_latency_ms=1.5, aes67_link_offset_ms=3.0, rear_dac_latency_ms=0.5)
        self.assertAlmostEqual(delay, 15.49, places=2)

        ac = compute_room_acoustics(6.0, 4.5, 2.4, rear_sub_count=4)
        self.assertEqual(len(ac["coordinates"]), 4)
        self.assertAlmostEqual(ac["planar_cutoff_hz"], 76.2, places=1)

        dba_cfg = DBAConfig(rear_delay_ms=delay, absorption_trim_db=-3.0, polarity_inverted=True)
        cdsp = build_rear_dba_camilladsp_config(dba_cfg, AudioOutputConfig(), VolumeConfig(mode="software"))
        self.assertFalse(cdsp["devices"]["enable_rate_adjust"])
        self.assertTrue(cdsp["filters"]["dba_delay"]["parameters"]["subsample"])
        self.assertTrue(cdsp["filters"]["dba_trim_polarity"]["parameters"]["inverted"])

    def test_rew_analyzer_and_zip_package(self) -> None:
        from app.audio.dba_analyzer import analyze_rew_dba, build_dba_filter_package_zip
        from app.config import AudioOutputConfig, DBAConfig, VolumeConfig

        # Synthetic REW sweep with peak around 28.6 Hz (6.0 m room fundamental)
        lines = ["* REW Export"]
        for f in range(15, 251, 1):
            bump = 10.0 * math.exp(-((f - 28.6) / 3.0) ** 2)
            lines.append(f"{f}.0 {75.0 + bump:.2f} 0.0")
        txt = "\n".join(lines)

        res = analyze_rew_dba(txt, txt, room_length_m=6.0, room_width_m=4.5, room_height_m=2.4)
        self.assertAlmostEqual(res["matched_f1_hz"], 29.0, delta=1.5)
        self.assertTrue(res["recommended"]["polarity_inverted"])

        zbytes = build_dba_filter_package_zip(DBAConfig(), AudioOutputConfig(), VolumeConfig(), analysis=res)
        with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
            names = set(zf.namelist())
            self.assertIn("hydrasound_dba_slave_camilladsp.yml", names)
            self.assertIn("hydrasound_dba_master_tap.yml", names)
            self.assertIn("dba_recommendation_summary.txt", names)

    def test_ptp_manager_get_capabilities_and_heartbeat_probe(self) -> None:
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from app.api.routes import dba_confidence_probe
        from app.config import HydraConfig
        from app.network.ptp import PTPCapabilities, PTPManager, PTPStatus

        mgr = PTPManager()
        cached = PTPCapabilities(interface="end0", eee_disabled=True)
        mgr._capabilities = cached
        self.assertEqual(mgr.get_capabilities(), cached)

        mgr.probe_hardware_timestamping = MagicMock(return_value=cached)
        mgr.poll_status = MagicMock(return_value=PTPStatus(role="slave_dba", lock_state="SLAVE_LOCKED"))

        fake_req = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    config_store=SimpleNamespace(get=lambda: HydraConfig()),
                    ptp_manager=mgr,
                    orchestrator=SimpleNamespace(renderers={}),
                )
            )
        )

        hb_res = asyncio.run(dba_confidence_probe(fake_req, heartbeat=True))
        self.assertTrue(hb_res["ok"])
        self.assertEqual(hb_res["ptp"]["capabilities"]["interface"], "end0")
        mgr.probe_hardware_timestamping.assert_not_called()

        full_res = asyncio.run(dba_confidence_probe(fake_req, heartbeat=False))
        self.assertTrue(full_res["ok"])
        mgr.probe_hardware_timestamping.assert_called_once()

    def test_has_valid_dba_filters_and_auto_apply_on_pair(self) -> None:
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock, patch

        from app.api.routes import DBAPairRequest, _has_valid_dba_filters, pair_dba_node
        from app.config import DBAConfig, HydraConfig

        self.assertFalse(_has_valid_dba_filters(DBAConfig()))
        self.assertTrue(_has_valid_dba_filters(DBAConfig(rew_left_filename="L.txt", rew_right_filename="R.txt")))
        self.assertTrue(_has_valid_dba_filters(DBAConfig(enabled=True)))

        def _make_req(cfg: HydraConfig):
            aes67_tx = MagicMock()
            aes67_tx.start = MagicMock(return_value=True)
            ptp_mgr = MagicMock()
            ptp_mgr.get_status_dict = MagicMock(return_value={"status": {"gm_id": "gm-1"}})
            net_mgr = MagicMock()
            net_mgr.get_status = MagicMock(return_value={"ip_address": "192.168.1.10"})
            return SimpleNamespace(
                app=SimpleNamespace(
                    state=SimpleNamespace(
                        config_store=SimpleNamespace(get=lambda: cfg, save=MagicMock()),
                        ptp_manager=ptp_mgr,
                        network_manager=net_mgr,
                        slave_health=MagicMock(),
                        aes67_tx=aes67_tx,
                    )
                )
            )

        # Case 1: no valid sweeps/filters -> needs_filter_setup=True, no auto-apply
        cfg_empty = HydraConfig()
        cfg_empty.system.node_role = "master"
        req_empty = _make_req(cfg_empty)
        with (
            patch("app.network.dba_discovery.pair_with_slave_node", AsyncMock(return_value={"slave_uuid": "s1", "hostname": "slave.local"})),
            patch("app.network.dba_discovery.push_slave_command", AsyncMock(return_value={"ok": True})) as push_mock,
        ):
            res_empty = asyncio.run(pair_dba_node(DBAPairRequest(target_ip="192.168.1.50", target_port=8000), req_empty))
        self.assertFalse(res_empty["auto_applied"])
        self.assertTrue(res_empty["needs_filter_setup"])
        req_empty.app.state.aes67_tx.start.assert_not_called()
        push_mock.assert_not_called()

        # Case 2: valid REW sweeps present -> auto_applied=True
        cfg_ready = HydraConfig()
        cfg_ready.system.node_role = "master"
        cfg_ready.dba.rew_left_filename = "L.txt"
        cfg_ready.dba.rew_right_filename = "R.txt"
        req_ready = _make_req(cfg_ready)
        with (
            patch("app.network.dba_discovery.pair_with_slave_node", AsyncMock(return_value={"slave_uuid": "s1", "hostname": "slave.local"})),
            patch("app.network.dba_discovery.push_slave_command", AsyncMock(return_value={"ok": True})) as push_mock,
        ):
            res_ready = asyncio.run(pair_dba_node(DBAPairRequest(target_ip="192.168.1.50", target_port=8000), req_ready))
        self.assertTrue(res_ready["auto_applied"])
        self.assertFalse(res_ready["needs_filter_setup"])
        req_ready.app.state.aes67_tx.start.assert_called_once()
        push_mock.assert_awaited_once()

    def test_system_config_preserves_node_role_and_saved_rew_sweeps(self) -> None:
        import asyncio
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from app.api.routes import (
            DBAAnalyzeRequest,
            analyze_dba_rew,
            clear_dba_filters,
            update_system_config,
        )
        from app.config import HydraConfig, SystemConfig

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.json"
            cfg = HydraConfig()
            cfg.system.node_role = "master"
            req = SimpleNamespace(
                app=SimpleNamespace(
                    state=SimpleNamespace(
                        config_store=SimpleNamespace(path=cfg_path, get=lambda: cfg, save=MagicMock()),
                        log_handler=None,
                        aes67_tx=MagicMock(),
                        dba_last_analysis=None,
                    )
                )
            )

            # Partial /config/system update (like Check Releases) must NOT wipe node_role
            partial_sys = SystemConfig.model_validate({"github_repo": "owner/repo", "logging_enabled": True})
            sys_res = asyncio.run(update_system_config(partial_sys, req))
            self.assertEqual(sys_res["system"]["node_role"], "master")
            self.assertEqual(cfg.system.node_role, "master")

            # Analyze REW sweeps saves files so a follow-up analyze without txt works
            sweep_lines = "\n".join(f"{f}.0 {75.0 + (5.0 if f == 29 else 0.0):.2f} 0.0" for f in range(15, 251))
            sweep_right = sweep_lines.replace("15.0 75.00", "15.0 75.01")
            res1 = asyncio.run(
                analyze_dba_rew(
                    DBAAnalyzeRequest(
                        left_txt=sweep_lines,
                        right_txt=sweep_right,
                        left_filename="L_test.txt",
                        right_filename="R_test.txt",
                        room_length_m=6.0,
                        room_width_m=4.5,
                        room_height_m=2.4,
                    ),
                    req,
                )
            )
            self.assertTrue(res1["ok"])
            self.assertTrue((Path(tmpdir) / "dba_sweeps" / "left.txt").is_file())

            res2 = asyncio.run(
                analyze_dba_rew(
                    DBAAnalyzeRequest(use_saved=True, room_length_m=6.5, room_width_m=4.5, room_height_m=2.4),
                    req,
                )
            )
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["dba"]["rew_left_filename"], "L_test.txt")

            asyncio.run(clear_dba_filters(req))
            self.assertFalse((Path(tmpdir) / "dba_sweeps" / "left.txt").exists())

    def test_auto_dba_fir_latency_detection_and_sync(self) -> None:
        import asyncio
        import struct
        import tempfile
        import wave
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock, patch

        from app.api.routes import _drop_front_fir_from_rear_delay
        from app.audio.eq import (
            get_active_eq_fir_latency_ms,
            measure_fir_impulse_latency,
        )
        from app.config import EQPreset, HydraConfig

        def _write_pcm16_impulse(path: Path, n_taps: int, peak_idx: int, sr: int = 48000) -> None:
            samples = [0] * n_taps
            samples[peak_idx] = 16000
            with wave.open(str(path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                wf.writeframes(struct.pack(f"<{n_taps}h", *samples))

        with tempfile.TemporaryDirectory() as tmpdir:
            lin_wav = Path(tmpdir) / "linear.wav"
            min_wav = Path(tmpdir) / "minimum.wav"
            # 4800 taps at 48 kHz -> peak at 2400 = 50.0 ms linear-phase
            _write_pcm16_impulse(lin_wav, 4800, 2400, sr=48000)
            _write_pcm16_impulse(min_wav, 4800, 2, sr=48000)

            lat_lin, type_lin = measure_fir_impulse_latency(lin_wav)
            self.assertAlmostEqual(lat_lin, 50.0, places=2)
            self.assertEqual(type_lin, "linear_phase")

            lat_min, type_min = measure_fir_impulse_latency(min_wav)
            self.assertAlmostEqual(lat_min, 0.04, places=2)
            self.assertEqual(type_min, "minimum_phase")

            cfg = HydraConfig()
            cfg.system.node_role = "master"
            cfg.dba.enabled = True
            cfg.dba.paired_slave_ip = "192.168.1.50"
            cfg.dba.rear_delay_ms = 20.0
            cfg.eq.enabled = True
            cfg.eq.active_preset_id = "fir1"
            cfg.eq.presets.append(
                EQPreset(
                    id="fir1",
                    name="Linear FIR",
                    source_type="rephase_fir",
                    left_impulse_path=str(lin_wav),
                    right_impulse_path=str(lin_wav),
                    impulse_sample_rate=48000,
                    impulse_taps=4800,
                )
            )
            req_state = SimpleNamespace(config_store=SimpleNamespace(save=MagicMock()))
            self.assertAlmostEqual(get_active_eq_fir_latency_ms(cfg.eq)[0], 50.0, places=2)
            with patch("app.network.dba_discovery.push_slave_command", AsyncMock(return_value={"ok": True})) as push_mock:
                # The rear node's copy already contains the FIR: turning it on moves nothing.
                asyncio.run(_drop_front_fir_from_rear_delay(req_state, cfg))
                self.assertAlmostEqual(cfg.dba.rear_delay_ms, 20.0, places=2)
                push_mock.assert_not_awaited()

                # Saved by v6.8.25 or older with the FIR counted twice: taken out once.
                cfg.dba.rear_delay_ms, cfg.dba.front_extra_latency_ms = 70.0, 50.0
                asyncio.run(_drop_front_fir_from_rear_delay(req_state, cfg))
                asyncio.run(_drop_front_fir_from_rear_delay(req_state, cfg))
                self.assertAlmostEqual(cfg.dba.rear_delay_ms, 20.0, places=2)
                self.assertEqual(cfg.dba.front_extra_latency_ms, 0.0)
                push_mock.assert_awaited_once()
                cfg.eq.enabled = False
                self.assertEqual(get_active_eq_fir_latency_ms(cfg.eq), (0.0, "none"))

    def test_slave_health_monitor_auto_resyncs_on_drift(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch

        from app.config import HydraConfig
        from app.network.dba_discovery import SlaveHealthMonitor

        cfg = HydraConfig()
        cfg.system.node_role = "master"
        cfg.dba.enabled = True
        cfg.dba.paired_slave_ip = "192.168.121.112"

        mon = SlaveHealthMonitor(SimpleNamespace(get=lambda: cfg))

        # Slave drifted into standalone and lost AES67 RX -> Master should POST /pair + PUT /profile
        hb_resp = MagicMock()
        hb_resp.raise_for_status = MagicMock()
        hb_resp.json = MagicMock(
            return_value={
                "ok": True,
                "node_role": "standalone",
                "dba_enabled": False,
                "ptp": {"status": {"lock_state": "UNLOCKED", "offset_ns": None}},
                "aes67": {"status": "stopped", "detail": ""},
            }
        )
        ok_resp = MagicMock()
        ok_resp.raise_for_status = MagicMock()

        fake_client = MagicMock()
        fake_client.get = MagicMock(return_value=hb_resp)
        fake_client.post = MagicMock(return_value=ok_resp)
        fake_client.put = MagicMock(return_value=ok_resp)
        fake_cm = MagicMock()
        fake_cm.__enter__ = MagicMock(return_value=fake_client)
        fake_cm.__exit__ = MagicMock(return_value=None)

        with patch("app.network.dba_discovery.httpx.Client", return_value=fake_cm):
            mon.poll_once()

        fake_client.post.assert_called_once()
        self.assertIn("/api/dba/pair", fake_client.post.call_args[0][0])
        self.assertIn("master_ip", fake_client.post.call_args[1]["json"])
        fake_client.put.assert_called_once()
        self.assertIn("/api/dba/profile", fake_client.put.call_args[0][0])

    def test_rear_delay_above_100ms_with_fir_loads_cleanly(self) -> None:
        import tempfile
        from pathlib import Path

        from app.api.routes import DBANudgeRequest
        from app.config import ConfigStore, HydraConfig

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = HydraConfig()
            cfg.dba.front_extra_latency_ms = 90.96
            cfg.dba.rear_delay_ms = 105.45
            store = ConfigStore(cfg_path)
            store.save(cfg)

            reloaded = ConfigStore(cfg_path).get()
            self.assertAlmostEqual(reloaded.dba.rear_delay_ms, 105.45, places=2)
            req = DBANudgeRequest(rear_delay_ms=105.45)
            self.assertAlmostEqual(req.rear_delay_ms or 0.0, 105.45, places=2)

    def test_dba_slave_profile_enforces_slave_role_and_blocks_standalone(self) -> None:
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from app.api.routes import (
            DBAConfigUpdateRequest,
            switch_slave_to_full_mode,
            update_dba_config,
        )
        from app.config import HydraConfig
        from fastapi import HTTPException

        cfg = HydraConfig.model_validate({"system": {"install_profile": "dba_slave", "node_role": "standalone"}})
        self.assertEqual(cfg.system.node_role, "slave_dba")

        req = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    config_store=SimpleNamespace(get=lambda: cfg, save=MagicMock()),
                    ptp_manager=MagicMock(),
                    dba_discovery=MagicMock(),
                )
            )
        )
        with self.assertRaises(HTTPException) as ctx1:
            asyncio.run(update_dba_config(DBAConfigUpdateRequest(node_role="standalone"), req))
        self.assertEqual(ctx1.exception.status_code, 400)

        with self.assertRaises(HTTPException) as ctx2:
            asyncio.run(switch_slave_to_full_mode(req))
        self.assertEqual(ctx2.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
