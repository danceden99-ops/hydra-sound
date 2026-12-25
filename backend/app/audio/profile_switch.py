"""Switching DSP profiles at run time: line input selected / released, web UI, IR key.

The pure rules live in app.audio.profiles; this module saves the result, re-applies the audio
so it takes effect, keeps the DBA rear delay in step with the front FIR latency and logs it all.

Triggers:
* a line input is selected (web UI or IR): the profile mapped to its type (analog / S/PDIF);
* the input is released: the default profile (Music);
* manual (web UI selector, IR "profile" key): any profile, held until the input changes.
"""

from __future__ import annotations

import asyncio
import logging

from app.audio import profiles as prof
from app.config import HydraConfig

logger = logging.getLogger(__name__)


class ProfileSwitcher:
    def __init__(self, state) -> None:
        self.state = state
        self._lock = asyncio.Lock()
        self._reactivating = False  # a manual switch is restarting the line input itself
        self.last_reason = ""

    # ------------------------------------------------------------------ helpers
    def _usb_in(self):
        return self.state.orchestrator.renderers.get("usb_input")

    async def _save_switch(self, target_id: str, reason: str) -> HydraConfig | None:
        """Switch in the stored config. Returns the new config, or None when nothing changed."""
        store = self.state.config_store
        cur: HydraConfig = store.get()
        if not cur.profiles.enabled or cur.profiles.active_id == target_id:
            return None
        old_id = cur.profiles.active_id
        new, changes = prof.switch(cur, target_id)
        store.save(new)
        self.last_reason = reason
        logger.info(
            "DSP profile: %s -> %s (%s): %s",
            old_id,
            target_id,
            reason,
            "; ".join(changes) or "no setting differs",
        )
        logger.info("DSP profile now: %s", prof.summary(new, new.audio.resample_rate if new.audio.resample_enabled else 48000))
        for w in prof.warnings(new):
            logger.warning("DSP profile '%s': %s", target_id, w)
        await self._sync_dba(new)
        final_cfg = store.get()
        try:
            from app.system.dba_diag import delay_summary, front_delay_summary

            logger.info("DSP profile delay budget: front=[%s]", front_delay_summary(final_cfg))
            if final_cfg.system.node_role == "master" and final_cfg.dba.enabled:
                logger.info("DSP profile delay budget: rear=[%s]", delay_summary(final_cfg.dba))
        except Exception:
            pass
        return final_cfg

    async def _sync_dba(self, cfg: HydraConfig) -> None:
        """Push the rear settings to the Slave: the profile may have changed the rear sub's own DSP."""
        if cfg.system.node_role != "master" or not cfg.dba.enabled:
            return
        try:
            from app.api.routes import _drop_front_fir_from_rear_delay

            await _drop_front_fir_from_rear_delay(self.state, cfg, push_to_slave=False)
        except Exception as exc:
            logger.warning("DSP profile: DBA rear delay re-sync failed: %s", exc)
        cur: HydraConfig = self.state.config_store.get()
        if not cur.dba.paired_slave_ip:
            return
        try:
            from app.network.dba_discovery import push_slave_command
            from app.system.dba_diag import delay_summary

            await push_slave_command(cur.dba.paired_slave_ip, 8000, "PUT", "/api/dba/profile", cur.dba.model_dump())
            logger.info(
                "DSP profile: rear sub settings pushed to Slave %s: %s, pol_inv=%s, lpf=%.0fHz, peq_bands=%d",
                cur.dba.paired_slave_ip,
                delay_summary(cur.dba),
                cur.dba.polarity_inverted,
                cur.dba.lowpass_hz,
                len(cur.dba.peq_bands),
            )
        except Exception as exc:
            logger.warning("DSP profile: push to Slave %s failed (the 30 s resync retries): %s", cur.dba.paired_slave_ip, exc)

    # ------------------------------------------------------------------ line input hooks
    async def on_input(self, event: str, input_type: str | None, cfg: HydraConfig) -> HydraConfig:
        """Called by the line input when it is selected ("input") or released ("release").

        Returns the config to continue with (the switched one, or ``cfg`` unchanged).
        """
        if self._reactivating or not cfg.profiles.enabled:
            return cfg
        async with self._lock:
            if event == "input":
                target = prof.profile_for_input(cfg, input_type or "")
                reason = f"{input_type or 'line'} input selected"
            else:
                target = cfg.profiles.default_id
                reason = "line input released"
            new = await self._save_switch(target, reason)
            if new is None:
                return cfg
            if event == "input":
                # The streaming path (alsa_cdsp template, asound.conf with/without the DBA tee)
                # must match the new profile before the input bridge opens hydra_dba_out.
                self.state.orchestrator.pipeline.apply(new.audio, new.volume, eq_cfg=new.eq)
            return new

    # ------------------------------------------------------------------ manual
    async def activate(self, target_id: str, reason: str) -> dict:
        """Manual switch (web UI / IR). Re-applies the audio so it takes effect now."""
        cfg: HydraConfig = self.state.config_store.get()
        if not cfg.profiles.enabled:
            return {"ok": False, "error": "DSP profiles are off (Configure -> Output & DSP)."}
        if cfg.profiles.get(target_id) is None:
            return {"ok": False, "error": f"Unknown DSP profile '{target_id}'."}
        if cfg.profiles.active_id == target_id:
            return {"ok": True, "active_id": target_id, "changed": False}
        usb_in = self._usb_in()
        live_input = bool(usb_in is not None and getattr(usb_in, "active_routing", False))
        async with self._lock:
            # The same command can arrive twice (IR and network from one macro): look again, or
            # the second one would restart the live input once more.
            if self.state.config_store.get().profiles.active_id == target_id:
                return {"ok": True, "active_id": target_id, "changed": False}
            if live_input:
                self._reactivating = True
                try:
                    await usb_in.deactivate_routing(cfg, self.state.orchestrator)
                    new = await self._save_switch(target_id, reason)
                    res = await self._reactivate_input(new or self.state.config_store.get())
                finally:
                    self._reactivating = False
                if not res.get("ok"):
                    return {"ok": False, "error": f"Profile switched, but the input did not restart: {res.get('error')}"}
            else:
                new = await self._save_switch(target_id, reason)
                if new is not None:
                    await self._reapply_streaming(new)
        return {"ok": True, "active_id": target_id, "changed": True}

    async def cycle(self, reason: str = "IR key") -> dict:
        cfg: HydraConfig = self.state.config_store.get()
        if not cfg.profiles.enabled:
            logger.info("IR profile key ignored: DSP profiles are off.")
            return {"ok": False, "error": "DSP profiles are off."}
        return await self.activate(prof.next_profile_id(cfg), reason)

    async def apply_live_fields(self, reason: str) -> None:
        """The active profile's settings were edited on the profiles page: make them take effect."""
        cfg: HydraConfig = self.state.config_store.get()
        usb_in = self._usb_in()
        if usb_in is not None and getattr(usb_in, "active_routing", False):
            async with self._lock:
                self._reactivating = True
                try:
                    await usb_in.deactivate_routing(cfg, self.state.orchestrator)
                    await self._reactivate_input(self.state.config_store.get())
                finally:
                    self._reactivating = False
        else:
            await self._reapply_streaming(cfg)
        logger.info("DSP profile settings applied (%s): %s", reason, prof.summary(self.state.config_store.get()))

    async def _reactivate_input(self, cfg: HydraConfig) -> dict:
        state = self.state
        net_st = await asyncio.to_thread(state.network_manager.get_status, cfg.network)
        ptp_st = state.ptp_manager.get_status_dict().get("status", {})
        return await self._usb_in().activate_routing(
            cfg,
            state.orchestrator,
            origin_ip=str(net_st.get("ip_address") or "127.0.0.1"),
            ptp_gm_id=str(ptp_st.get("gm_id") or cfg.dba.ptp_gm_id or ""),
            priority=True,
        )

    async def _reapply_streaming(self, cfg: HydraConfig) -> None:
        """Rebuild the streaming output for the new settings (the players restart, as for an EQ change)."""
        state = self.state
        state.orchestrator.start_enabled_renderers(cfg)
        if cfg.volume.mode != "hardware":
            await state.volume_controller._apply_locked(cfg.audio, cfg.volume)
