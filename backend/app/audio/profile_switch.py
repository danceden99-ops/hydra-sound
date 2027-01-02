"""Switching DSP profiles at run time: line input selected / released, web UI, IR key.

The pure rules live in app.audio.profiles; this module saves the result, re-applies the audio
so it takes effect, keeps the DBA rear delay in step with the front FIR latency and logs it all.

Triggers:
* a line input is selected (web UI or IR): the profile mapped to its type (analog / S/PDIF);
* the input is released: the default profile (Music);
* manual (web UI selector, IR "profile" key): any profile, held until the input changes.

Linked followers change along. For a manual switch the caller tells them (it reports the result);
for an input switch this module does, in the background, so a slow follower never delays the sound.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterator

from app.audio import profiles as prof
from app.audio import rew_guide
from app.config import HydraConfig

logger = logging.getLogger(__name__)


@contextlib.contextmanager
def followers_left_alone(state) -> Iterator[None]:
    """Hydra's own tests release and select the line input too: that must not switch the followers."""
    switcher = getattr(state, "profile_switcher", None)
    before = getattr(switcher, "leave_followers", False)
    if switcher is not None:
        switcher.leave_followers = True
    try:
        yield
    finally:
        if switcher is not None:
            switcher.leave_followers = before


class ProfileSwitcher:
    def __init__(self, state) -> None:
        self.state = state
        self._lock = asyncio.Lock()
        self._reactivating = False  # a manual switch is restarting the line input itself
        self.last_reason = ""
        self._input_hold = False  # muted while a line input is being selected or released
        self.leave_followers = False
        self._follow_target = ""  # newest profile the followers still have to hear about
        self._follow_task: asyncio.Task | None = None
        volume = getattr(state, "volume_controller", None)
        if volume is not None:
            volume.level_rule = self._volume_rule

    # ------------------------------------------------------------------ mute, change, fade in
    def _input_live(self) -> bool:
        usb_in = self._usb_in()
        return bool(usb_in is not None and getattr(usb_in, "active_routing", False))

    def _volume_rule(self, vol_cfg) -> None:
        """Run before every volume change: keep a fixed level, drop it once the input is gone."""
        cfg: HydraConfig = self.state.config_store.get()
        if cfg.profiles.own_volume is None:
            return
        if not self.state.volume_controller.held and not self._input_live():
            # The input ended without a release (stream lock released, input disabled, unplugged).
            prof.set_input_live(cfg, False)
            vol_cfg.current_volume = cfg.volume.current_volume
            self.state.config_store.save(cfg)
            return
        level = prof.fixed_level(cfg)
        if level is not None:
            vol_cfg.current_volume = level

    async def _begin_change(self) -> None:
        volume = getattr(self.state, "volume_controller", None)
        if volume is not None:
            cfg = self.state.config_store.get()
            await volume.begin_change(cfg.audio, cfg.volume)

    async def _end_change(self) -> None:
        """Settle the fixed level for what now plays, then fade in."""
        cfg: HydraConfig = self.state.config_store.get()
        try:
            if prof.set_input_live(cfg, self._input_live()):
                self.state.config_store.save(cfg)
        finally:  # never stay muted
            volume = getattr(self.state, "volume_controller", None)
            if volume is not None:
                await volume.end_change(cfg.audio, cfg.volume)

    async def refresh_level(self) -> None:
        """A profile's fixed volume was edited: put it into effect now."""
        try:
            await self._begin_change()
        finally:
            await self._end_change()

    # ------------------------------------------------------------------ helpers
    def _usb_in(self):
        return self.state.orchestrator.renderers.get("usb_input")

    def _changes_something(self, cfg: HydraConfig, target_id: str, live: bool) -> bool:
        if not cfg.profiles.enabled:
            return False
        if cfg.profiles.active_id != target_id:
            return True
        return prof.set_input_live(cfg.model_copy(deep=True), live)

    async def _save_switch(self, target_id: str, reason: str, live: bool) -> HydraConfig | None:
        """Switch in the stored config. Returns the new config, or None when nothing changed."""
        store = self.state.config_store
        cur: HydraConfig = store.get()
        if not self._changes_something(cur, target_id, live):
            return None
        rew_guide.let_go(self.state)  # what a list of REW sweeps muted must not be stored with the old profile
        old_id = cur.profiles.active_id
        if old_id != target_id:
            new, changes = prof.switch(cur, target_id)
        else:
            new, changes = cur.model_copy(deep=True), []
        if prof.set_input_live(new, live):
            level = prof.fixed_level(new)
            changes.append(f"volume fixed at {level}%" if level is not None else f"volume back to {new.volume.current_volume}%")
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

            logger.info("DSP profile delay budget: front=[%s]", front_delay_summary(final_cfg, store.path.parent))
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

    def _tell_followers(self, profile_id: str) -> None:
        if self.leave_followers or getattr(self.state, "cluster_manager", None) is None:
            return
        self._follow_target = profile_id
        if self._follow_task is None or self._follow_task.done():
            self._follow_task = asyncio.create_task(self._follow())

    async def _follow(self) -> None:
        """One switch at a time; when the input changes again meanwhile, only the newest counts."""
        while self._follow_target:
            target, self._follow_target = self._follow_target, ""
            try:
                await self.state.cluster_manager.propagate_profile_change(target)
            except Exception as exc:
                logger.warning("Cluster profile propagation after an input change failed: %s", exc)

    # ------------------------------------------------------------------ line input hooks
    async def on_input(self, event: str, input_type: str | None, cfg: HydraConfig) -> HydraConfig:
        """Called by the line input when it is selected ("input") or released ("release").

        Returns the config to continue with (the switched one, or ``cfg`` unchanged).
        """
        if event == "settled":  # the input is now selected or released
            stale = cfg.profiles.own_volume is not None and not self._input_live()
            volume = getattr(self.state, "volume_controller", None)
            if not self._input_hold:
                if not stale or (volume is not None and volume.held):
                    return cfg
                await self._begin_change()
            self._input_hold = False
            await self._end_change()
            return self.state.config_store.get()
        if self._reactivating or not cfg.profiles.enabled:
            return cfg
        async with self._lock:
            if event == "input":
                target = prof.profile_for_input(cfg, input_type or "")
                reason = f"{input_type or 'line'} input selected"
            else:
                target = cfg.profiles.default_id
                reason = "line input released"
            live = event == "input"
            if not self._changes_something(self.state.config_store.get(), target, live):
                return cfg
            if not self._input_hold:
                self._input_hold = True
                await self._begin_change()
            switched = cfg.profiles.active_id != target
            new = await self._save_switch(target, reason, live)
            if new is None:
                return cfg
            if switched:
                self._tell_followers(target)
            if event == "input" and switched:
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
        if locked := getattr(self.state.orchestrator, "locked_by", ""):
            return {"ok": False, "error": locked}
        usb_in = self._usb_in()
        live_input = bool(usb_in is not None and getattr(usb_in, "active_routing", False))
        async with self._lock:
            # The same command can arrive twice (IR and network from one macro): look again, or
            # the second one would restart the live input once more.
            if self.state.config_store.get().profiles.active_id == target_id:
                return {"ok": True, "active_id": target_id, "changed": False}
            try:
                await self._begin_change()
                if live_input:
                    self._reactivating = True
                    try:
                        await usb_in.deactivate_routing(cfg, self.state.orchestrator)
                        new = await self._save_switch(target_id, reason, True)
                        res = await self._reactivate_input(new or self.state.config_store.get())
                    finally:
                        self._reactivating = False
                    if not res.get("ok"):
                        return {"ok": False, "error": f"Profile switched, but the input did not restart: {res.get('error')}"}
                else:
                    new = await self._save_switch(target_id, reason, False)
                    if new is not None:
                        await self._reapply_streaming(new)
            finally:
                await self._end_change()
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
        try:
            await self._begin_change()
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
        finally:
            await self._end_change()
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
