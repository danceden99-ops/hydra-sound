"""Unified Volume Controller: Disabled, Hardware ALSA, and 32-bit+ Software."""

from __future__ import annotations

import asyncio
import logging
import re
import subprocess
from collections.abc import Callable

from app.audio.alsa import list_mixers
from app.audio.camilladsp import (
    get_effective_max_volume,
    percent_to_db,
    safe_max_volume,
    usb_safety_mute_needed,
)
from app.config import AudioOutputConfig, VolumeConfig
from app.output.engine import CamillaDSPManager

logger = logging.getLogger(__name__)

MUTE_SETTLE_S = 0.25  # the volume filter's ramp plus what is already buffered
FADE_STEPS_DB = (30.0, 20.0, 12.0, 6.0, 3.0)  # below the target
FADE_STEP_S = 0.12


class VolumeController:
    """Controls volume across Disabled, Hardware, and Software (CamillaDSP) modes."""

    def __init__(
        self,
        camilla: CamillaDSPManager,
        on_volume_changed: Callable[[int, bool], None] | None = None,
        on_hardware_error: Callable[[str], None] | None = None,
        on_mode_fallback: Callable[[VolumeConfig], None] | None = None,
    ) -> None:
        self.camilla = camilla
        self.on_volume_changed = on_volume_changed
        self.on_hardware_error = on_hardware_error
        # Called after a run-time hardware-mixer failure switched the mode to Software: saves the
        # config and restarts the audio pipeline so CamillaDSP takes over the volume.
        self.on_mode_fallback = on_mode_fallback
        # Shown in the GUI until the user picks a volume mode again.
        self.fallback_notice: str | None = None
        self._lock = asyncio.Lock()
        self.hardware_error: str | None = None
        self._unity_reset_device: str | None = None
        # Run before the volume is applied: it may override vol_cfg.current_volume (fixed movie level).
        self.level_rule: Callable[[VolumeConfig], None] | None = None
        self._holds = 0

    @property
    def held(self) -> bool:
        return self._holds > 0

    async def begin_change(self, audio_cfg: AudioOutputConfig, vol_cfg: VolumeConfig) -> None:
        """Mute for a mode change. Every call needs one ``end_change`` (use try / finally)."""
        async with self._lock:
            self._holds += 1
            if self._holds > 1:
                return
            self.camilla.hold_mute = True
            if vol_cfg.mode == "hardware":
                muted = vol_cfg.model_copy(update={"muted": True})
                await asyncio.to_thread(self._apply_hardware_alsa, audio_cfg.device_id, muted)
            elif vol_cfg.mode == "software":
                await self.camilla.set_volume_db(-80.0, muted=True)
        await asyncio.sleep(MUTE_SETTLE_S)

    async def end_change(self, audio_cfg: AudioOutputConfig, vol_cfg: VolumeConfig) -> None:
        """Fade back in once the last mode change in progress is done."""
        async with self._lock:
            self._holds = max(0, self._holds - 1)
            if self._holds:
                return
            self.camilla.hold_mute = False
            await self.fade_in_locked(audio_cfg, vol_cfg)

    async def fade_in_locked(self, audio_cfg: AudioOutputConfig, vol_cfg: VolumeConfig) -> None:
        """Raise a muted output to its volume in small steps (the caller holds the lock)."""
        if self.level_rule:
            self.level_rule(vol_cfg)
        if vol_cfg.mode == "software" and not vol_cfg.muted and not self.held and await self.camilla.is_listening():
            vol_cfg.current_volume = self.clamp_volume(vol_cfg.current_volume, vol_cfg)
            target = percent_to_db(vol_cfg.current_volume, vol_cfg.curve)
            for below in FADE_STEPS_DB:
                await self.camilla.set_volume_db(max(-80.0, target - below), muted=False)
                await asyncio.sleep(FADE_STEP_S)
        await self._apply_locked(audio_cfg, vol_cfg)

    def clamp_volume(self, value: int, cfg: VolumeConfig) -> int:
        max_allowed = get_effective_max_volume(cfg)
        return max(0, min(max_allowed, int(value)))

    async def apply_power_on(
        self, audio_cfg: AudioOutputConfig, vol_cfg: VolumeConfig
    ) -> VolumeConfig:
        async with self._lock:
            vol_cfg.power_on_volume = self.clamp_volume(vol_cfg.power_on_volume, vol_cfg)
            vol_cfg.current_volume = vol_cfg.power_on_volume
            vol_cfg.muted = False
            await self._apply_locked(audio_cfg, vol_cfg, notify_client=True)
            return vol_cfg

    async def set_volume(
        self,
        level: int,
        audio_cfg: AudioOutputConfig,
        vol_cfg: VolumeConfig,
        notify_client: bool = True,
        unmute: bool = False,
    ) -> VolumeConfig:
        async with self._lock:
            if vol_cfg.mode == "disabled":
                return vol_cfg
            if unmute:
                vol_cfg.muted = False
            vol_cfg.current_volume = self.clamp_volume(level, vol_cfg)
            await self._apply_locked(audio_cfg, vol_cfg, notify_client=notify_client, allow_fallback=True)
            return vol_cfg

    async def step_volume(
        self,
        direction: int,
        audio_cfg: AudioOutputConfig,
        vol_cfg: VolumeConfig,
    ) -> VolumeConfig:
        async with self._lock:
            if vol_cfg.mode == "disabled":
                return vol_cfg
            delta = vol_cfg.step_size if direction > 0 else -vol_cfg.step_size
            vol_cfg.current_volume = self.clamp_volume(
                vol_cfg.current_volume + delta, vol_cfg
            )
            await self._apply_locked(audio_cfg, vol_cfg, notify_client=True, allow_fallback=True)
            return vol_cfg

    async def set_mute(
        self, muted: bool, audio_cfg: AudioOutputConfig, vol_cfg: VolumeConfig
    ) -> VolumeConfig:
        async with self._lock:
            if vol_cfg.mode == "disabled":
                return vol_cfg
            vol_cfg.muted = bool(muted)
            await self._apply_locked(audio_cfg, vol_cfg, notify_client=True, allow_fallback=True)
            return vol_cfg

    async def toggle_mute(
        self, audio_cfg: AudioOutputConfig, vol_cfg: VolumeConfig
    ) -> VolumeConfig:
        async with self._lock:
            if vol_cfg.mode == "disabled":
                return vol_cfg
            vol_cfg.muted = not vol_cfg.muted
            await self._apply_locked(audio_cfg, vol_cfg, notify_client=True, allow_fallback=True)
            return vol_cfg

    async def apply(
        self,
        audio_cfg: AudioOutputConfig,
        vol_cfg: VolumeConfig,
        notify_client: bool = True,
    ) -> None:
        async with self._lock:
            await self._apply_locked(audio_cfg, vol_cfg, notify_client=notify_client, allow_fallback=True)

    async def _apply_locked(
        self,
        audio_cfg: AudioOutputConfig,
        vol_cfg: VolumeConfig,
        notify_client: bool = True,
        allow_fallback: bool = False,
    ) -> None:
        """Apply the volume. ``allow_fallback`` is for run-time changes: callers that handle a failing
        hardware mixer themselves (settings save, start-up, DAC reconnect) leave it off."""
        if self.level_rule:
            asked = vol_cfg.current_volume
            self.level_rule(vol_cfg)
            notify_client = notify_client or vol_cfg.current_volume != asked
        if vol_cfg.mode == "disabled":
            self.hardware_error = None
            if usb_safety_mute_needed(audio_cfg, vol_cfg):
                logger.warning(
                    "USB DAC speaker protection active: muting output until Volume=Disabled is confirmed."
                )
                await self.camilla.set_volume_db(-80.0, muted=True)
            elif self._unity_reset_device != audio_cfg.device_id:
                await asyncio.to_thread(
                    self._reset_hardware_mixer_unity, audio_cfg.device_id, vol_cfg
                )
                self._unity_reset_device = audio_cfg.device_id
            return

        vol_cfg.current_volume = self.clamp_volume(vol_cfg.current_volume, vol_cfg)

        if vol_cfg.mode == "hardware":
            self._unity_reset_device = None
            await asyncio.to_thread(
                self._apply_hardware_alsa, audio_cfg.device_id, vol_cfg
            )
            if self.hardware_error:
                if allow_fallback:
                    await self._fall_back_to_software(audio_cfg, vol_cfg, notify_client)
                    return
                await self.camilla.set_volume_db(-80.0, muted=True)
        elif vol_cfg.mode == "software":
            self.hardware_error = None
            max_allowed = get_effective_max_volume(vol_cfg)
            max_db = percent_to_db(max_allowed, vol_cfg.curve)
            db = min(percent_to_db(vol_cfg.current_volume, vol_cfg.curve), max_db)
            await self.camilla.set_volume_db(db, muted=vol_cfg.muted)
            if self._unity_reset_device != audio_cfg.device_id:
                await asyncio.to_thread(
                    self._reset_hardware_mixer_unity, audio_cfg.device_id, vol_cfg
                )
                self._unity_reset_device = audio_cfg.device_id

        if notify_client and self.on_volume_changed:
            self.on_volume_changed(vol_cfg.current_volume, vol_cfg.muted)

    async def _fall_back_to_software(
        self,
        audio_cfg: AudioOutputConfig,
        vol_cfg: VolumeConfig,
        notify_client: bool,
    ) -> None:
        """The hardware mixer failed while playing: hand the volume to CamillaDSP, log it, tell the GUI.

        In bit-perfect bypass CamillaDSP is not running, so muting it would do nothing and the audio
        would stay at its last level. Switching the mode restarts the pipeline with DSP in the path.
        """
        error = self.hardware_error or "unknown error"
        logger.warning(
            "Hardware volume mixer failed (%s); switching to Software (CamillaDSP) volume control.", error
        )
        vol_cfg.mode = "software"
        vol_cfg.max_volume = min(vol_cfg.max_volume, safe_max_volume(vol_cfg))
        vol_cfg.current_volume = self.clamp_volume(vol_cfg.current_volume, vol_cfg)
        self.hardware_error = None
        self.fallback_notice = f"The hardware volume control failed ({error}). Switched to software volume control."
        if self.on_mode_fallback:
            try:
                self.on_mode_fallback(vol_cfg)
            except Exception:
                logger.exception("Restarting the audio pipeline after the volume fallback failed")
        await self._apply_locked(audio_cfg, vol_cfg, notify_client=notify_client)

    def _mixer_info(self, card: str, mixer: str) -> tuple[bool, bool]:
        """Return (has_pvolume, supports_db) for an ALSA simple mixer control."""
        try:
            res = subprocess.run(
                ["amixer", "-c", card, "sget", mixer],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if res.returncode != 0:
                return False, False
            out = res.stdout or ""
            has_pvol = "pvolume" in out.lower() or "playback channels:" in out.lower()
            db_vals = [float(x) for x in re.findall(r"\[(-?\d+(?:\.\d+)?)dB\]", out)]
            limit_dbs = [
                float(x)
                for line in out.splitlines()
                if "limits:" in line.lower()
                for x in re.findall(r"(-?\d+(?:\.\d+)?)\s*dB", line, re.IGNORECASE)
            ]
            all_dbs = db_vals + limit_dbs
            # Any dB reading means the control has a dB scale, including mixers that
            # allow digital gain above 0 dB. Those must be driven in dB (capped at
            # 0 dB): "100%" on them is positive gain and clips.
            has_db = bool(all_dbs)
            return has_pvol, has_db
        except Exception:
            return False, False

    @staticmethod
    def _extract_card(device_id: str) -> str:
        if ":" in device_id:
            return device_id.split(":", 1)[1].split(",", 1)[0]
        return "0"

    def _resolve_playback_mixer(
        self, card: str, device_id: str, preferred_mixer: str
    ) -> tuple[str | None, bool, str | None]:
        """Find a usable ALSA playback mixer and whether it supports dB scaling."""
        mixer = preferred_mixer or "PCM"
        try:
            available = list_mixers(int(card))
            non_vol_keywords = (
                "mic",
                "capture",
                "adc",
                "input",
                "boost",
                "clock",
                "source",
                "sync",
                "internal",
                "valid",
            )
            playback_mixers = []
            for m in available:
                if any(k in m.lower() for k in non_vol_keywords):
                    continue
                has_pvol, _ = self._mixer_info(card, m)
                if has_pvol:
                    playback_mixers.append(m)

            if mixer in available:
                has_pvol, supports_db = self._mixer_info(card, mixer)
                if not has_pvol and playback_mixers:
                    mixer = playback_mixers[0]
                    _, supports_db = self._mixer_info(card, mixer)
                elif not has_pvol:
                    return (
                        None,
                        False,
                        f"Mixer '{mixer}' on {device_id} has no playback volume capability.",
                    )
                return mixer, supports_db, None
            if playback_mixers:
                logger.info(
                    "ALSA mixer '%s' not found on card %s; using '%s'.",
                    mixer,
                    card,
                    playback_mixers[0],
                )
                mixer = playback_mixers[0]
                _, supports_db = self._mixer_info(card, mixer)
                return mixer, supports_db, None
            return (
                None,
                False,
                f"No usable hardware mixer on {device_id}; hardware volume limit is NOT active.",
            )
        except Exception as exc:
            return None, False, f"Unable to query ALSA mixers on {device_id}: {exc}"

    def _reset_hardware_mixer_unity(
        self, device_id: str, vol_cfg: VolumeConfig
    ) -> None:
        """Reset ALSA hardware mixer to 0 dB / 100% so software/disabled modes don't inherit old attenuation."""
        card = self._extract_card(device_id)
        mixer, supports_db, _ = self._resolve_playback_mixer(
            card, device_id, vol_cfg.hardware_mixer_name
        )
        if not mixer:
            return
        target = "0.00dB" if supports_db else "100%"
        cmd = (
            ["amixer", "-c", card, "sset", mixer, "--", target]
            if supports_db
            else ["amixer", "-M", "-c", card, "sset", mixer, target]
        )
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=2, check=False)
            if res.returncode == 0:
                logger.info(
                    "Reset ALSA hardware mixer '%s' on card %s to %s for %s volume mode.",
                    mixer,
                    card,
                    target,
                    vol_cfg.mode,
                )
        except Exception:
            pass

    def _apply_hardware_alsa(self, device_id: str, vol_cfg: VolumeConfig) -> None:
        card = self._extract_card(device_id)
        mixer, supports_db, err_msg = self._resolve_playback_mixer(
            card, device_id, vol_cfg.hardware_mixer_name
        )
        if err_msg or not mixer:
            self.hardware_error = err_msg
            logger.warning(self.hardware_error)
            return
        safe_level = self.clamp_volume(vol_cfg.current_volume, vol_cfg)
        muted = vol_cfg.muted or self.held
        if muted:
            target = "0%"
        elif supports_db:
            db_val = percent_to_db(safe_level, vol_cfg.curve)
            target = f"{db_val:.2f}dB"
        else:
            target = f"{safe_level}%"
        try:
            cmd = (
                ["amixer", "-c", card, "sset", mixer, "--", target]
                if supports_db and not muted
                else ["amixer", "-M", "-c", card, "sset", mixer, target]
            )
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if res.returncode != 0:
                err = (res.stderr or res.stdout).strip()
                self.hardware_error = (
                    f"ALSA hardware mixer '{mixer}' failed on card {card}: {err}"
                )
                logger.error(self.hardware_error)
                if self.on_hardware_error:
                    self.on_hardware_error(self.hardware_error)
            else:
                self.hardware_error = None
        except Exception as exc:
            self.hardware_error = f"ALSA hardware mixer update failed: {exc}"
            logger.error(self.hardware_error)
            if self.on_hardware_error:
                self.on_hardware_error(self.hardware_error)
