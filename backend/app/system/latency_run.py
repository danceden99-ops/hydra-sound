"""The guided latency test (web page Calibrate -> Latency Test).

A second interface plays short chirps and records them: first over one cable, then through Hydra.
For the second part Hydra switches itself to the interface under test, measures each latency mode
and puts every setting back. The settings are also kept in a file until then, so a crash or a
power cut in the middle cannot leave the box in the test setup.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

from app.audio import interfaces
from app.audio.alsa import list_capture_devices
from app.config import AudioOutputConfig, ConfigStore, HydraConfig

logger = logging.getLogger(__name__)

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "latency_test.py"
RESTORE = "latency_test_restore.json"
MODES = ("standard", "low", "lowest")
FEET_PER_MS = 1.13


def restore_after_crash(store: ConfigStore) -> bool:
    """At start-up: bring back the settings if a test was cut short."""
    path = store.path.parent / RESTORE
    if not path.exists():
        return False
    try:
        store.save(HydraConfig.model_validate(json.loads(path.read_text(encoding="utf-8"))))
        logger.warning("Latency test: it was interrupted, so the settings from before it are back.")
        return True
    except Exception:
        logger.exception("Latency test: the settings from before the test could not be restored")
        return False
    finally:
        path.unlink(missing_ok=True)


def devices() -> list[dict]:
    """USB sound cards that can both play and record: [{device_id, name, inputs}]."""
    out = []
    for d in list_capture_devices():
        card = d.get("card_index")
        if not d.get("is_usb") or not (interfaces.PROC_ASOUND / f"card{card}" / "pcm0p").is_dir():
            continue
        dev = f"hw:{card},0"
        itf = interfaces.identify(dev)
        jacks = [{"id": j.id, "label": j.label} for j in itf.inputs if j.kind == "analog"] if itf else []
        out.append({"device_id": dev, "capture_id": d["alsa_device"], "name": itf.name if itf else d.get("name") or dev, "known": itf is not None, "inputs": jacks, "catalog_id": itf.id if itf else ""})
    return out


def test_settings(cfg: HydraConfig, device: dict, mode: str) -> HydraConfig:
    """The settings Hydra runs with during the test: plain stereo through the interface, nothing else."""
    c = cfg.model_copy(deep=True)
    c.multichannel.enabled = False
    c.profiles.enabled = False
    c.dba.rear_output_enabled = False  # the rear subwoofer must not play the chirps
    main = c.outputs[0]
    main.device = AudioOutputConfig(device_id=device["device_id"], device_name=device["name"], latency_mode=mode)
    main.eq_enabled = False
    v = main.volume
    v.mode, v.curve, v.max_volume, v.current_volume, v.muted = "software", "logarithmic", 70, 70, False
    c.outputs = [main]
    line = c.renderers.usb_input
    line.enabled, line.route_to_output, line.forward_aes67, line.auto_detect_signal = True, True, False, False
    line.device_id, line.device_name, line.usb_serial = device["capture_id"], device["name"], ""
    line.input_type, line.input_port, line.sample_rate = "analog", (device["inputs"][0]["id"] if device["inputs"] else ""), 96000
    c.renderers.aes67.sub_receiver = False
    return c


class LatencyTest:
    def __init__(self, state) -> None:
        self.state = state
        self._task: asyncio.Task | None = None
        self.status: dict = {"step": "idle", "message": "", "error": "", "baseline": None, "results": []}

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def view(self) -> dict:
        return {**self.status, "running": self.running}

    def _set(self, **changes) -> None:
        self.status = {**self.status, **changes}

    def problem(self, meter: dict | None, tested: dict | None) -> str:
        cfg: HydraConfig = self.state.config_store.get()
        if meter is None or tested is None or meter["device_id"] == tested["device_id"]:
            return "Connect two USB interfaces: one to measure with, and the one to test."
        if any(b.crossover_role != "none" for b in cfg.outputs):
            return "A speaker crossover is set up on this box. The test plays full-range sound, which could damage a tweeter, so it is blocked."
        if cfg.system.node_role == "slave_dba":
            return "This box is a rear DBA node. Run the test on the box that plays the front speakers."
        return ""

    def start(self, step: str, meter: dict, tested: dict) -> None:
        if self.running:
            raise RuntimeError("A measurement is already running.")
        self._set(error="", message="Starting\u2026", step=step, **({"baseline": None, "results": []} if step == "baseline" else {"results": []}))
        self._task = asyncio.create_task(self._baseline(meter) if step == "baseline" else self._through_hydra(meter, tested))

    async def stop(self) -> None:
        if self.running:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._set(step="idle", message="", error="")

    # ------------------------------------------------------------------ measuring
    async def _measure(self, meter: dict) -> dict:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(SCRIPT), "--json", meter["device_id"], stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=120)
        except (TimeoutError, asyncio.CancelledError):
            proc.kill()
            await proc.wait()
            raise
        try:
            return json.loads(out.decode().strip().splitlines()[-1])
        except (IndexError, ValueError):
            return {"ok": False, "error": err.decode().strip()[-200:] or "the measurement did not run"}

    @staticmethod
    def _level_note(peak: float) -> str:
        if peak > -1:
            return "Too loud: turn the measuring interface's input gain down and run it again."
        if peak < -45:
            return "Very quiet: turn the measuring interface's input gain up and run it again."
        return ""

    async def _baseline(self, meter: dict) -> None:
        try:
            self._set(message="Measuring the cable\u2026 (about 40 seconds)")
            res = await self._measure(meter)
            note = self._level_note(res["peak_db"]) if res.get("ok") else ""
            if not res.get("ok") or note:
                self._set(step="idle", message="", error=note or f"No result: {res.get('error')}")
                return
            self._set(step="ready", baseline=res, message="")
            logger.info("Latency test: baseline %.2f ms, runs %s, peak %.0f dBFS", res["ms"], res["runs"], res["peak_db"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Latency test: baseline failed")
            self._set(step="idle", message="", error=str(exc) or type(exc).__name__)

    async def _through_hydra(self, meter: dict, tested: dict) -> None:
        store: ConfigStore = self.state.config_store
        before: HydraConfig = store.get().model_copy(deep=True)
        line = self.state.orchestrator.renderers.get("usb_input")
        was_on = bool(line is not None and getattr(line, "active_routing", False))
        keep = store.path.parent / RESTORE
        base = self.status["baseline"]
        results: list[dict] = []
        try:
            await asyncio.to_thread(interfaces.set_up_if_new, tested["device_id"], store.path.parent / "focusrite_snapshots")
            info = await asyncio.to_thread(interfaces.status, tested["device_id"], output=True)
            if info and info["can_set_up"]:
                self._set(step="ready", message="", error="The interface passes sound around Hydra: " + " ".join(info["problems"]) + " Use \u201cSet up for Hydra\u201d under Output & DSP first.")
                return
            keep.write_text(before.model_dump_json(), encoding="utf-8")
            for mode in MODES:
                self._set(message=f"Measuring {mode.capitalize()}\u2026 ({len(results) + 1} of {len(MODES)}, about 45 seconds)")
                await self._use(test_settings(before, tested, mode), line_on=True)
                await asyncio.sleep(3)
                res = await self._measure(meter)
                if not res.get("ok"):
                    results.append({"mode": mode, "ok": False, "error": res.get("error")})
                    if mode == MODES[0]:
                        break  # nothing comes through: the other modes would not either
                else:
                    ms = round(res["ms"] - base["ms"], 2)
                    results.append({"mode": mode, "ok": True, "ms": ms, "feet": round(ms * FEET_PER_MS, 1), "plus_minus_ms": round((res["spread_ms"] + base["spread_ms"]) / 2 + 0.05, 2), "note": self._level_note(res["peak_db"])})
                    logger.info("Latency test: %s mode adds %.2f ms (runs %s, baseline %.2f ms, peak %.0f dBFS)", mode, ms, res["runs"], base["ms"], res["peak_db"])
                self._set(results=list(results))
            good = [r for r in results if r["ok"]]
            self._set(step="done" if good else "ready", error="" if good else f"No sound came back through Hydra: {results[0]['error'] if results else ''}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Latency test failed")
            self._set(step="ready", error=str(getattr(exc, "detail", "") or exc) or type(exc).__name__)
        finally:
            if keep.exists():
                self._set(message="Putting your settings back\u2026")
                await asyncio.shield(self._restore(before, was_on, keep))
            self._set(message="")

    # ------------------------------------------------------------------ settings
    async def _use(self, cfg: HydraConfig, line_on: bool) -> None:
        from app.api import routes
        from app.main import sync_multichannel_runtime

        request = SimpleNamespace(app=SimpleNamespace(state=self.state))
        line = self.state.orchestrator.renderers.get("usb_input")
        if line is not None and getattr(line, "active_routing", False):
            await routes.toggle_usb_input_routing(routes.USBInputToggleRequest(active=False), request)
        self.state.config_store.save(cfg)
        self.state.orchestrator.start_enabled_renderers(cfg)
        await self.state.volume_controller.apply(cfg.audio, cfg.volume, notify_client=False)
        if cfg.multichannel.enabled:
            await sync_multichannel_runtime(self.state, cfg)
        if line_on:
            await routes.toggle_usb_input_routing(routes.USBInputToggleRequest(active=True), request)

    async def _restore(self, before: HydraConfig, line_on: bool, keep: Path) -> None:
        try:
            await self._use(before, line_on=line_on)
        except Exception:
            logger.exception("Latency test: the audio could not be restarted with the old settings")
        finally:
            self.state.config_store.save(before)
            keep.unlink(missing_ok=True)
            logger.info("Latency test: your settings are back")
