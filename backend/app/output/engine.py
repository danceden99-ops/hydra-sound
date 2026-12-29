"""Starts CamillaDSP and sends it its setups, volume and mute. Nothing else in Hydra Sound does.

The builders (``app.audio.camilladsp`` and what it uses) make a setup and have no effect by themselves; they are used here
as ``cdsp.<name>``. Each setup is checked by ``watch`` before it is used.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path

import websockets
import yaml

from app.audio import camilladsp as cdsp
from app.audio.latency import divisor
from app.audio.native import build_cdsp_plugin
from app.config import AudioOutputConfig, RoomEQConfig, VolumeConfig, is_sub_receiver
from app.output import stamp, watch
from app.output.watch import OutputRefused
from app.system.os_tuning import CAMILLA_LOG_PATH, ensure_runtime_dirs

logger = logging.getLogger(__name__)


def write_output_pcm_conf(asound_conf_path: Path, cdsp_section: str = "") -> None:
    """Write /etc/asound.conf: the alsa_cdsp PCM (if given) plus the multichannel output PCM."""
    from app.audio.multichannel import fixed_rate, render_output_pcm

    cfg = cdsp.multichannel_config()

    def write(section: str) -> bool:
        body = cdsp_section + (f"\n{section}" if section else "")
        if not body:
            return False
        try:
            parent_writable = asound_conf_path.parent.exists() and os.access(asound_conf_path.parent, os.W_OK)
            if parent_writable and (not asound_conf_path.exists() or asound_conf_path.read_text(encoding="utf-8") != body):
                asound_conf_path.write_text(body, encoding="utf-8")
            return parent_writable
        except Exception as exc:
            logger.warning("Failed to update %s: %s", asound_conf_path, exc)
            return False

    plugin = cdsp.multichannel_tee_plugin(cfg) if cfg is not None else None
    section = render_output_pcm(cfg, plugin) if cfg is not None else ""
    if write(section) and plugin is not None:
        reason = cdsp._test_multichannel_tee(cfg, section)
        if reason and cdsp._probe_pcm(cfg.multichannel.device_id, rate=fixed_rate(cfg) or 48000, channels=cfg.multichannel.device_channels):
            # The device itself does not open (unplugged, wrong channel count): not the plugin's fault.
            cdsp._mc_tee_tested = ""
            logger.warning("Multichannel: the output device cannot be opened (%s). Tested again at the next change.", reason)
        elif reason:
            cdsp.mc_tee_failure = reason
            logger.warning(
                "Multichannel: the fast AES67 feed cannot be opened (%s). Using the ALSA loopback until Hydra Sound "
                "restarts: remote subwoofers will play late, and a rear DBA node gets no audio.",
                reason,
            )
            write(render_output_pcm(cfg))


# The volume and mute Hydra wants. Only Hydra writes this file. It must not be the file CamillaDSP gets with -s:
# CamillaDSP rewrites that one by itself, in place, up to a second after a change. When it was closed in between
# (each new sample rate), the file was left empty or with the new volume but the old mute, and the next
# CamillaDSP started from that: silence for hours (2026-12-29). So each start gets a fresh copy.
HYDRA_VOLUME_NAME = "hydra_volume.yml"


CAMILLA_STATE_NAME = "camilladsp_state.yml"


def state_text(config_path: Path, db: float, muted: bool) -> str:
    """Volume and mute of Hydra's fader (Aux1) in the form of a CamillaDSP state file."""
    state = {
        "config_path": str(config_path),
        "mute": [False, bool(muted), False, False, False],
        "volume": [0.0, round(float(db), 2), 0.0, 0.0, 0.0],
    }
    return yaml.safe_dump(state, sort_keys=False)


def _put_setup(path: Path, text: str, refused: str) -> None:
    """Write a setup that others start CamillaDSP with, and its stamp when setups are checked first.

    Without a good stamp they start it muted (scripts/camilla_cdsp_config.sh, put_start_volume)."""
    if watch.stops(cdsp.settings_now()):
        stamp.put(path, text, approved=not refused)
    else:
        cdsp._atomic_write_text(path, text)


def prepare_rear_engine(cfg, rate: int, chunk: int) -> list[str]:
    """Write CamillaDSP's config for the low-delay receiver; returns its command line.

    A DBA rear node gets the DBA filters. A subwoofer receiver gets what this box always plays
    through: its Room EQ and volume, or its Multichannel routing (Input A).
    """
    from app.audio.dba_pipeline import build_rear_dba_camilladsp_config

    path = cdsp._default_camilla_config_path()
    state = path.parent / CAMILLA_STATE_NAME
    wide = cdsp._wide_stereo(cfg, rate) if is_sub_receiver(cfg) else None
    if not is_sub_receiver(cfg):
        data = build_rear_dba_camilladsp_config(cfg.dba, cfg.audio, cfg.volume, sample_rate=rate, use_alsa_cdsp=True)
    elif cfg.multichannel.enabled or wide is not None:
        data = cdsp._mc_build(wide or cfg, "input_a", use_alsa_cdsp=True)
    else:
        data = cdsp.build_camilladsp_config(cfg.audio, cfg.volume, use_alsa_cdsp=True, eq_cfg=cfg.eq)
    # One frame in, one frame out: the receiver itself follows both clocks, so nothing may resample here.
    data["devices"]["samplerate"] = rate
    for key in ("resampler", "capture_samplerate"):
        data["devices"].pop(key, None)
    data["devices"]["capture"] = {"type": "Stdin", "channels": 2, "format": "S32_LE"}
    data["devices"]["chunksize"] = chunk
    data["devices"]["target_level"] = chunk
    _put_setup(path, yaml.safe_dump(data, sort_keys=False), watch.setup("rear", data, wide or cfg))
    ensure_runtime_dirs()
    return [
        shutil.which("camilladsp") or "/usr/local/bin/camilladsp",
        "-p", str(cdsp.CAMILLA_WS_PORT),
        "-a", "127.0.0.1",
        "-s", str(state),
        "-o", str(CAMILLA_LOG_PATH),
        str(path),
    ]  # fmt: skip


def rear_start_volume(cfg) -> dict:
    """What the receiver needs to put the volume in place before each CamillaDSP start (put_start_volume)."""
    path = cdsp._default_camilla_config_path()
    software = cfg.volume.mode == "software"
    return {
        "wanted": str(path.parent / HYDRA_VOLUME_NAME),
        "state": str(path.parent / CAMILLA_STATE_NAME),
        "config": str(path),
        "settings": os.environ.get("HYDRA_CONFIG_PATH") or str(path.parent / "config.json"),
        "limit_db": cdsp.percent_to_db(cdsp.get_effective_max_volume(cfg.volume), cfg.volume.curve) if software else None,
    }


class HotSwapError(RuntimeError):
    """A live CamillaDSP config swap could not be completed."""


async def _ws_call(ws, command):
    """Send one CamillaDSP websocket command; return its value or raise on an error reply."""
    await ws.send(json.dumps(command))
    reply = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
    name, body = next(iter(reply.items()))
    if not isinstance(body, dict) or body.get("result") != "Ok":
        raise HotSwapError(f"{name} failed: {body}")
    return body.get("value")


class CamillaDSPManager:
    """Manages the CamillaDSP daemon and real-time 32-bit+ volume updates."""

    def __init__(self, config_path: Path | None = None) -> None:
        self.config_path = config_path or cdsp._default_camilla_config_path()
        self.template_path = self.config_path.parent / "camilladsp_in.yml"
        self.volume_path = self.config_path.parent / HYDRA_VOLUME_NAME
        self.statefile_path = self.config_path.parent / CAMILLA_STATE_NAME
        self._proc: subprocess.Popen | None = None
        self.running = False
        self._cdsp_mode = False
        self.fast_tee = False  # asound.conf uses Hydra's tee plugin
        self._fast_tee_off = ""  # why it is not used although it was built
        self._fast_tee_said = ""
        self._own_cdsp_said = ""
        # True during a mode change: whatever volume is asked for, the output stays silent.
        self.hold_mute = False
        self._main_muted = False  # the process started here plays a refused setup, muted

    async def is_listening(self) -> bool:
        """A CamillaDSP is running now (between streams alsa_cdsp has none)."""
        try:
            async with websockets.connect(f"ws://127.0.0.1:{cdsp.CAMILLA_WS_PORT}", open_timeout=0.35):
                return True
        except Exception:
            return False

    def write_start_volume(self, db: float, muted: bool) -> None:
        """Keep the volume and mute the next CamillaDSP starts with (scripts/camilla_cdsp_config.sh copies them)."""
        db, muted = self._allowed_volume(db, muted)
        cdsp._atomic_write_text(self.volume_path, state_text(self.config_path, db, muted))

    def _allowed_volume(self, db: float, muted: bool) -> tuple[float, bool]:
        if self.hold_mute or watch.start_volume(db, muted, cdsp.settings_now()):
            return -80.0, True
        return db, muted

    def render_cdsp_template(
        self,
        audio_cfg: AudioOutputConfig,
        volume_cfg: VolumeConfig,
        eq_cfg: RoomEQConfig | None = None,
    ) -> str:
        """Render CamillaDSP YAML template with unquoted alsa_cdsp substitution tokens."""
        mc = cdsp.multichannel_config()
        if mc is not None:
            data = cdsp._mc_build(mc, "input_a", use_alsa_cdsp=True)
        else:
            data = cdsp.build_camilladsp_config(
                audio_cfg, volume_cfg, use_alsa_cdsp=True, eq_cfg=eq_cfg
            )
        dumped = yaml.safe_dump(data, sort_keys=False)
        for tok in ("$samplerate$", "$channels$", "$format$", "$chunksize$"):
            dumped = dumped.replace(f"'{tok}'", tok).replace(f'"{tok}"', tok)
        div = divisor(audio_cfg.latency_mode)
        if div > 1:
            # camilla_cdsp_config.sh fills $chunksize$ from the stream rate and divides it by this.
            dumped = f"# hydra-chunk-divisor: {div}\n" + dumped
        return dumped

    def configure_alsa_cdsp(
        self,
        audio_cfg: AudioOutputConfig,
        volume_cfg: VolumeConfig,
        asound_conf_path: Path = Path("/etc/asound.conf"),
        eq_cfg: RoomEQConfig | None = None,
    ) -> None:
        """Configure alsa_cdsp template, config_cmd script, and /etc/asound.conf."""
        self.stop()
        self._cdsp_mode = True
        cdsp.tee_failure = ""
        if cdsp.dba_tee_config() is not None:
            # The tee PCM must exist in asound.conf before it can be tested, so write it first.
            self._write_asound_conf(audio_cfg, asound_conf_path)
            reason = cdsp.probe_dba_tee() if cdsp.DBA_TEE_SINK.exists() else f"tee sink script missing: {cdsp.DBA_TEE_SINK}"
            if reason and self.fast_tee:
                self._fast_tee_off = f"it cannot be opened: {reason}"
                self._write_asound_conf(audio_cfg, asound_conf_path)
                reason = cdsp.probe_dba_tee()
            logger.info(
                "DBA Master tee test: %s", reason
                or f"ok (DAC + AES67 copy opened; {'fast tee plugin' if self.fast_tee else 'sink ' + cdsp.tee_sink_command()})"
            )
            if reason:
                cdsp.tee_failure = reason
                logger.warning("DBA Master tee diagnosis: %s", cdsp.diagnose_dba_tee(audio_cfg.device_id))
                logger.warning(
                    "DBA Master: the DAC + AES67 tee cannot be opened (%s). Playing to the DAC only; "
                    "the rear subwoofer will get no audio until this is fixed.",
                    reason,
                )
        elif cdsp.tee_runtime_failure:
            logger.warning("DBA Master tee stays off since a playback failure: %s", cdsp.tee_runtime_failure)
        self._put_template(self.render_cdsp_template(audio_cfg, volume_cfg, eq_cfg=eq_cfg))
        slave = cdsp.dba_slave_config()
        if slave is not None:
            d = slave.dba
            logger.info(
                "DBA Slave rear DSP written to the alsa_cdsp template: delay=%.2fms trim=%.1fdB polarity_inv=%s "
                "lowpass=%.0fHz/%s hpf=%s peq_bands=%d rate=%dHz",
                d.rear_delay_ms, d.absorption_trim_db, d.polarity_inverted, d.lowpass_hz, d.lowpass_slope,
                d.subsonic_hpf_enabled, len([b for b in d.peq_bands if b.enabled]), d.aes67_sample_rate,
            )
        elif cdsp.dba_tee_config() is not None:
            logger.info(
                "DBA Master output tee: DSP -> %s + copy to the AES67 sender (%s)", audio_cfg.device_id, cdsp.DBA_TEE_SOCKET
            )
        if cdsp.usb_safety_mute_needed(audio_cfg, volume_cfg):
            self.write_start_volume(-80.0, True)
        else:
            eff_max = cdsp.get_effective_max_volume(volume_cfg)
            safe_pct = max(0, min(eff_max, int(volume_cfg.current_volume)))
            self.write_start_volume(
                cdsp.percent_to_db(safe_pct, volume_cfg.curve), bool(volume_cfg.muted)
            )

        tee_before = cdsp.mc_tee_failure
        self._write_asound_conf(audio_cfg, asound_conf_path)
        if cdsp.mc_tee_failure != tee_before:
            # The rear DBA node's pair is gone with the plugin, so the channel count changed.
            self._put_template(self.render_cdsp_template(audio_cfg, volume_cfg, eq_cfg=eq_cfg))
        if not watch.stops(cdsp.settings_now()):  # else each one was checked before it was written
            watch.setup("players", self.template_path.read_text(encoding="utf-8"), cdsp.multichannel_config() or cdsp.settings_now())

    def _put_template(self, text: str) -> None:
        """The setup every player starts CamillaDSP with, through the start script."""
        cfg = cdsp.multichannel_config() or cdsp.settings_now()
        _put_setup(self.template_path, text, watch.setup("players", text, cfg) if watch.stops(cdsp.settings_now()) else "")

    def _write_asound_conf(self, audio_cfg: AudioOutputConfig, asound_conf_path: Path) -> None:
        cfg_cmd = Path(__file__).resolve().parents[3] / "scripts" / "camilla_cdsp_config.sh"
        try:
            if cfg_cmd.exists():
                cfg_cmd.chmod(0o755)
        except Exception:
            pass

        ensure_runtime_dirs()
        asound_body = (
            'defaults.pcm.rate_converter "speexrate_best"\n\n'
            "pcm.camilladsp {\n"
            "    type cdsp\n"
            '    cpath "/usr/local/bin/camilladsp"\n'
            f'    config_cmd "{cfg_cmd}"\n'
            f'    config_out "{self.config_path}"\n'
            "    channels 2\n"
            "    rates = [ 44100 48000 88200 96000 176400 192000 352800 384000 ]\n"
            f'    cargs [ -p "{cdsp.CAMILLA_WS_PORT}" -a "127.0.0.1" '
            f'-s "{self.statefile_path}" -o "{CAMILLA_LOG_PATH}" ]\n'
            "}\n"
        )
        if cdsp.has_alsa_cdsp():
            own, why = build_cdsp_plugin(self.config_path.parent / "native")
            if own is not None:
                asound_body = f'pcm_type.cdsp {{ lib "{own}" }}\n' + asound_body
            elif why != self._own_cdsp_said:
                self._own_cdsp_said = why
                logger.warning(
                    "Hydra's own CamillaDSP plugin is not available (%s). Using the installed one: Qobuz is silent "
                    "for 10 seconds between tracks with different sample rates.",
                    why,
                )
        cdsp.tee_pcm_written = cdsp.dba_tee_config() is not None
        if cdsp.tee_pcm_written:
            plugin, why = (None, self._fast_tee_off) if self._fast_tee_off else cdsp.build_tee_plugin(self.config_path.parent / "native")
            self.fast_tee = plugin is not None
            if plugin is not None:
                asound_body += "\n" + cdsp.render_fast_tee_pcm(audio_cfg.device_id, plugin)
            else:
                if why != self._fast_tee_said:
                    self._fast_tee_said = why
                    logger.warning(
                        "DBA Master: the fast tee is not available (%s). Using the older one: the rear subwoofer "
                        "will play a little late.",
                        why,
                    )
                asound_body += "\n" + cdsp.render_dba_tee_pcm(audio_cfg.device_id)
        write_output_pcm_conf(asound_conf_path, asound_body)

    async def swap_dsp_config_live(
        self,
        audio_cfg: AudioOutputConfig,
        volume_cfg: VolumeConfig,
        eq_cfg: RoomEQConfig | None = None,
        *,
        fade_s: float = 0.2,
        settle_timeout_s: float = 3.0,
    ) -> bool:
        """Change the EQ/FIR processing of a *playing* stream without dropping it.

        Order: write the template for future streams; fade the master volume to mute
        (the Volume filter ramps over ``ramp_time``); replace only ``filters`` and
        ``pipeline`` of the running config (devices, rate and format are kept, so the
        DAC and the player are not touched); wait until CamillaDSP runs again. The caller
        then restores the volume (un-mute, ramped) from the Hydra settings.

        Returns True when applied live, False when no stream is playing (nothing to
        swap; the next stream picks up the new template). Raises HotSwapError if the
        swap could not be completed; the caller must then fall back to a full restart,
        which also restores the volume, so the output is never left muted. Raises OutputRefused,
        before anything is changed, when the output checker stops the new setup.
        """
        if volume_cfg.mode != "software":
            raise HotSwapError("master volume is not in CamillaDSP, so there is no safe fade")
        if cdsp.multichannel_config() is not None:
            raise HotSwapError("multichannel: the routing config is rebuilt with a restart")
        new = cdsp.build_camilladsp_config(audio_cfg, volume_cfg, use_alsa_cdsp=True, eq_cfg=eq_cfg)
        await self._check_live(new)
        self.configure_alsa_cdsp(audio_cfg, volume_cfg, eq_cfg=eq_cfg)
        if cdsp.aes67_sub_config() is not None:
            self._merge_rear_filters(new)  # the receiver restarts CamillaDSP from this file
        uri = f"ws://127.0.0.1:{cdsp.CAMILLA_WS_PORT}"
        t0 = time.monotonic()
        try:
            ws = await websockets.connect(uri, open_timeout=0.5)
        except Exception:
            return False  # no CamillaDSP process: nothing is playing
        try:
            async with ws:
                state = await _ws_call(ws, "GetState")
                if state not in ("Running", "Paused", "Starting"):
                    return False
                # Mute AND drop the fader to -80 dB so that even if a config rebuild reset
                # the mute flag, the output could not jump to a loud level.
                await _ws_call(ws, {"SetFaderMute": [1, True]})
                await _ws_call(ws, {"SetFaderVolume": [1, -80.0]})
                await asyncio.sleep(fade_s)
                active = json.loads(await _ws_call(ws, "GetConfigJson"))
                active["filters"] = new["filters"]
                active["pipeline"] = new["pipeline"]
                self._report_live(active)
                await _ws_call(ws, {"SetConfigJson": json.dumps(active)})
                await _ws_call(ws, {"SetFaderMute": [0, False]})  # the setup before may have been refused
                await _ws_call(ws, {"SetFaderMute": [1, True]})  # stay muted across the rebuild
                await _ws_call(ws, {"SetFaderVolume": [1, -80.0]})
                deadline = time.monotonic() + settle_timeout_s
                seen = []
                while True:
                    state = await _ws_call(ws, "GetState")
                    if not seen or seen[-1] != state:
                        seen.append(state)
                    if state in ("Running", "Paused"):
                        break
                    if time.monotonic() > deadline:
                        raise HotSwapError(f"CamillaDSP did not resume (state {state})")
                    await asyncio.sleep(0.05)
        except HotSwapError:
            raise
        except Exception as exc:
            raise HotSwapError(f"{type(exc).__name__}: {exc}") from exc
        logger.info(
            "Live EQ swap done in %.0f ms (CamillaDSP states: %s)",
            (time.monotonic() - t0) * 1000.0,
            " -> ".join(seen),
        )
        return True

    def refuses(self, cfg) -> str:
        """Why the output checker would stop the players' setup for these settings, or "" (also when it only reports)."""
        if not watch.stops(cfg):
            return ""
        return watch.setup("live", self.render_cdsp_template(cfg.audio, cfg.volume, eq_cfg=cfg.eq), cdsp.multichannel_config() or cfg)

    async def _check_live(self, new: dict) -> None:
        """Ask the output checker before anything is touched. Raises OutputRefused."""
        cfg = cdsp.settings_now()
        if watch.stops(cfg):
            why = await asyncio.to_thread(watch.setup, "live", new, cfg)
            if why:
                raise OutputRefused(why)

    def _report_live(self, active: dict) -> None:
        cfg = cdsp.settings_now()
        if not watch.stops(cfg):  # else it was checked before anything was touched
            watch.setup("live", active, cfg)

    def look_again(self, cfg) -> str:
        """The switch "stop unsafe setups" is about to be turned on: check and stamp what is there now.

        ``cfg`` has it on already. What plays now is not touched; the next stream is what counts."""
        files = [("players", self.template_path)]
        if cfg.system.node_role == "slave_dba" or is_sub_receiver(cfg):
            files.append(("rear", self.config_path))
        reasons = []
        for place, path in files:
            try:
                text = path.read_text(encoding="utf-8")
                rate = (yaml.safe_load(text).get("devices") or {}).get("samplerate")
            except (OSError, yaml.YAMLError, AttributeError):
                stamp.mark(path, approved=False)
                continue
            wide = cdsp._wide_stereo(cfg, rate) if place == "rear" and is_sub_receiver(cfg) else None
            refused = watch.setup(place, text, wide or cfg)
            stamp.mark(path, approved=not refused)
            reasons.append(refused)
        return next((r for r in reasons if r), "")

    async def release_main(self) -> None:
        """Take back the mute of a refused setup from a CamillaDSP that is running."""
        self._main_muted = False
        try:
            async with websockets.connect(f"ws://127.0.0.1:{cdsp.CAMILLA_WS_PORT}", open_timeout=0.35) as ws:
                await _ws_call(ws, {"SetFaderMute": [0, False]})
        except Exception:
            logger.debug("no running CamillaDSP to unmute", exc_info=True)

    def _merge_rear_filters(self, new: dict) -> None:
        """Put new rear settings into camilladsp.yml, which the rear receiver starts CamillaDSP with."""
        try:
            data = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
            if "devices" not in data:
                return
            data.update({key: new[key] for key in ("filters", "mixers", "processors", "pipeline") if key in new})
            if "processors" not in new:
                data.pop("processors", None)
            fine = not watch.stops(cdsp.settings_now()) or stamp.good(self.config_path)  # the rest of the file, that is
            _put_setup(self.config_path, yaml.safe_dump(data, sort_keys=False), "" if fine else "changed by hand")
        except (OSError, yaml.YAMLError):
            pass  # written in full when the receiver starts

    async def apply_rear_dba_live(
        self,
        audio_cfg: AudioOutputConfig,
        volume_cfg: VolumeConfig,
        *,
        fade_s: float = 0.2,
        settle_timeout_s: float = 3.0,
    ) -> str:
        """DBA Slave: put the saved rear settings into effect, also while a stream is playing.

        Rewrites the template used by future streams and, if CamillaDSP is running with other
        values, swaps its filters, mixer and pipeline. Returns ``"idle"`` (nothing playing),
        ``"unchanged"`` or ``"applied"``; after ``"applied"`` the caller restores the volume.
        Raises HotSwapError when the running audio could not be updated.
        """
        from app.audio.dba_pipeline import rear_dsp_differences

        new = cdsp.build_camilladsp_config(audio_cfg, volume_cfg, use_alsa_cdsp=True)
        # The Master repeats its settings every 30 s: only touch the files when something changed.
        try:
            stored = self.template_path.read_text(encoding="utf-8")
        except OSError:
            stored = ""
        idle = "unchanged"
        if stored != self.render_cdsp_template(audio_cfg, volume_cfg):
            await self._check_live(new)
            self.configure_alsa_cdsp(audio_cfg, volume_cfg)
            self._merge_rear_filters(new)
            idle = "idle"
        try:
            ws = await websockets.connect(f"ws://127.0.0.1:{cdsp.CAMILLA_WS_PORT}", open_timeout=0.5)
        except Exception:
            return idle
        try:
            async with ws:
                if await _ws_call(ws, "GetState") not in ("Running", "Paused", "Starting"):
                    return idle
                active = json.loads(await _ws_call(ws, "GetConfigJson"))
                diffs = rear_dsp_differences(new, active)
                if not diffs:
                    return "unchanged"
                if (active.get("devices") or {}).get("samplerate") != new["devices"]["samplerate"]:
                    raise HotSwapError("the sample rate changed, which needs a restart")
                logger.info("DBA rear: updating the running DSP (%s)", "; ".join(diffs[:8]))
                fade = volume_cfg.mode == "software"
                if fade:
                    await _ws_call(ws, {"SetFaderMute": [1, True]})
                    await _ws_call(ws, {"SetFaderVolume": [1, -80.0]})
                    await asyncio.sleep(fade_s)
                for key in ("filters", "mixers", "pipeline"):
                    active[key] = new[key]
                active["processors"] = new.get("processors") or {}
                self._report_live(active)
                await _ws_call(ws, {"SetConfigJson": json.dumps(active)})
                await _ws_call(ws, {"SetFaderMute": [0, False]})  # the setup before may have been refused
                if fade:
                    await _ws_call(ws, {"SetFaderMute": [1, True]})
                    await _ws_call(ws, {"SetFaderVolume": [1, -80.0]})
                deadline = time.monotonic() + settle_timeout_s
                while (state := await _ws_call(ws, "GetState")) not in ("Running", "Paused"):
                    if time.monotonic() > deadline:
                        raise HotSwapError(f"CamillaDSP did not resume (state {state})")
                    await asyncio.sleep(0.05)
                after = json.loads(await _ws_call(ws, "GetConfigJson"))
                left = rear_dsp_differences(new, after)
                if left:
                    raise HotSwapError(f"the running DSP still differs: {'; '.join(left[:4])}")
        except HotSwapError:
            raise
        except Exception as exc:
            raise HotSwapError(f"{type(exc).__name__}: {exc}") from exc
        # Keep camilladsp.yml (shown in diagnostics) equal to what is running.
        _put_setup(self.config_path, yaml.safe_dump(after, sort_keys=False), "")
        return "applied"

    def write_config(
        self,
        audio_cfg: AudioOutputConfig,
        volume_cfg: VolumeConfig,
        capture_rate: int = 44100,
        eq_cfg: RoomEQConfig | None = None,
    ) -> Path:
        data = cdsp.build_camilladsp_config(
            audio_cfg, volume_cfg, capture_rate=capture_rate, eq_cfg=eq_cfg
        )
        cdsp._atomic_write_text(self.config_path, yaml.safe_dump(data, sort_keys=False))
        return self.config_path

    def start(
        self,
        audio_cfg: AudioOutputConfig,
        volume_cfg: VolumeConfig,
        capture_rate: int = 44100,
        eq_cfg: RoomEQConfig | None = None,
        input_id: str = "input_a",
    ) -> None:
        """Start CamillaDSP capturing the loopback (DSP fallback, or Input B relayed into it)."""
        mc = cdsp.multichannel_config()
        if mc is not None:
            write_output_pcm_conf(Path("/etc/asound.conf"))
            data = cdsp._mc_build(mc, input_id, capture_rate=capture_rate, capture_device="hw:Loopback,1,0")
            refused = watch.setup("line" if input_id == "input_b" else "players", data, mc, input_id)
            self._launch_camilla_process(data, audio_cfg, volume_cfg, log_label=f"multichannel {input_id}", refused=refused)
            return
        data = cdsp.build_camilladsp_config(
            audio_cfg, volume_cfg, capture_rate=capture_rate, eq_cfg=eq_cfg
        )
        refused = watch.setup("players", data, cdsp.settings_now())
        self._launch_camilla_process(data, audio_cfg, volume_cfg, log_label=audio_cfg.device_id, refused=refused)

    def start_bridge(
        self,
        audio_cfg: AudioOutputConfig,
        volume_cfg: VolumeConfig,
        capture_device: str,
        capture_rate: int = 48000,
        capture_format: str = "S32_LE",
        eq_cfg: RoomEQConfig | None = None,
        capture_first: int = 0,
    ) -> bool:
        """Start CamillaDSP in direct ALSA capture-to-playback bridge mode."""
        mc = cdsp.multichannel_config()
        if mc is not None:
            write_output_pcm_conf(Path("/etc/asound.conf"))
            data = cdsp._mc_build(
                mc,
                "input_b",
                capture_rate=capture_rate,
                capture_device=capture_device,
                capture_format=capture_format,
                bridge=True,
                capture_channel_count=cdsp.capture_channels(capture_device, capture_rate),
                capture_first=capture_first,
            )
            from app.audio.multichannel import lfe_channel

            lfe = lfe_channel(mc, capture_device, capture_first, int(data["devices"]["capture"]["channels"])) is not None
            refused = watch.setup("line", data, mc, "input_b", bridge=True, lfe=lfe)
            return self._launch_camilla_process(
                data, audio_cfg, volume_cfg, log_label=f"multichannel bridge {capture_device}", refused=refused
            )
        data = cdsp.build_camilladsp_bridge_config(
            audio_cfg,
            volume_cfg,
            capture_device=capture_device,
            capture_rate=capture_rate,
            capture_format=capture_format,
            eq_cfg=eq_cfg,
            capture_first=capture_first,
        )
        refused = watch.setup("line", data, cdsp.settings_now(), "input_b")
        return self._launch_camilla_process(
            data,
            audio_cfg,
            volume_cfg,
            log_label=f"bridge {capture_device} -> {audio_cfg.device_id}",
            refused=refused,
        )

    def _launch_camilla_process(
        self,
        data: dict,
        audio_cfg: AudioOutputConfig,
        volume_cfg: VolumeConfig,
        log_label: str,
        refused: str = "",
    ) -> bool:
        """``refused``: why the output checker stops this setup. It then starts muted."""
        self._cdsp_mode = False
        new_yaml = yaml.safe_dump(data, sort_keys=False)
        if (
            self.running
            and self._proc
            and self._proc.poll() is None
            and self._main_muted == bool(refused)
            and self.config_path.exists()
            and self.config_path.read_text(encoding="utf-8") == new_yaml
        ):
            return True

        self.stop()
        cdsp._atomic_write_text(self.config_path, new_yaml)
        ensure_runtime_dirs()
        cmd = [
            "camilladsp",
            "-p",
            str(cdsp.CAMILLA_WS_PORT),
            "-o",
            str(CAMILLA_LOG_PATH),
        ]
        if volume_cfg.mode == "software" or cdsp.usb_safety_mute_needed(audio_cfg, volume_cfg):
            # Start silent on Hydra's own volume (Aux1), which is set right after the start. Not on
            # CamillaDSP's main volume: Hydra never touches that one, so it would stay muted.
            cmd.extend(["--gain1=-80.0", "--mute1"])
        self._main_muted = bool(refused)
        if refused:  # here that is just what is wanted: no volume change undoes it
            cmd.append("--mute")
        cmd.append(str(self.config_path))
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            self.running = True
            logger.info("Started CamillaDSP on %s", log_label)
            return True
        except FileNotFoundError:
            logger.warning("camilladsp binary not found; DSP mode simulated.")
            self.running = False
            return False

    def stop(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None
        self.running = False

    async def set_volume_db(self, db: float, muted: bool = False) -> None:
        """Send volume and mute to the running CamillaDSP, and keep them for the next one."""
        if self._cdsp_mode:
            db, muted = self._allowed_volume(db, muted)
            cdsp._atomic_write_text(self.volume_path, state_text(self.config_path, db, muted))
            uri = f"ws://127.0.0.1:{cdsp.CAMILLA_WS_PORT}"
            refused, last = 0, None
            for _attempt in range(12):
                try:
                    async with websockets.connect(uri, open_timeout=0.35) as ws:
                        await ws.send(json.dumps({"SetFaderVolume": [1, db]}))
                        await asyncio.wait_for(ws.recv(), timeout=1.0)
                        await ws.send(json.dumps({"SetFaderMute": [1, muted]}))
                        await asyncio.wait_for(ws.recv(), timeout=1.0)
                    return
                except OSError as exc:  # nobody listens: idle between streams (alsa_cdsp starts it on demand)
                    refused, last = refused + 1, exc
                    if refused >= 3:
                        return
                except Exception as exc:
                    last = exc
                await asyncio.sleep(0.12)
            logger.warning("The volume could not be sent to the running CamillaDSP (%s); it is used from the next stream on.", last)
            return

        db, muted = self._allowed_volume(db, muted)
        if not self.running:
            return
        if self._proc and self._proc.poll() is not None:
            self.running = False
            tail = ""
            if self._proc.stdout:
                try:
                    out = self._proc.stdout.read().strip()
                    if out:
                        tail = " | ".join(out.splitlines()[-5:])
                except Exception:
                    pass
            if not tail:
                log_path = CAMILLA_LOG_PATH
                if log_path.is_file():
                    try:
                        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                        err_lines = [ln for ln in lines[-10:] if "ERROR" in ln or "Playback" in ln]
                        tail = " | ".join(err_lines or lines[-3:])
                    except Exception:
                        pass
            logger.warning(
                "CamillaDSP process exited; cannot apply volume %.2f dB%s",
                db,
                f" ({tail})" if tail else "",
            )
            return
        uri = f"ws://127.0.0.1:{cdsp.CAMILLA_WS_PORT}"
        last_exc: Exception | None = None
        for attempt in range(12):
            if not self.running or (self._proc and self._proc.poll() is not None):
                return
            try:
                async with websockets.connect(uri, open_timeout=0.5) as ws:
                    await ws.send(json.dumps({"SetFaderVolume": [1, db]}))
                    await ws.recv()
                    await ws.send(json.dumps({"SetFaderMute": [1, muted]}))
                    await ws.recv()
                return
            except Exception as exc:
                last_exc = exc
                if attempt < 11:
                    await asyncio.sleep(0.1)
        logger.warning("CamillaDSP WebSocket volume update failed after retries: %s", last_exc)
