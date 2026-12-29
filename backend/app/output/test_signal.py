"""Test signals played by the user: what is allowed, how loud, and the player. Pages only ask."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

from app.audio import multichannel
from app.audio.alsa import (
    format_named_alsa_device,
    plug_wrap_device,
    select_best_pcm_format,
)
from app.audio.testtones import generate_bandlimited_pink_noise_wav_bytes
from app.system import os_tuning

logger = logging.getLogger("app.api.routes")

CAP_PCT = 50  # test signals play no louder than this, unless the user allows it
QUIET_TONE_DB = -20.0  # about what the 50 % test cap does with volume control on


class Refused(RuntimeError):
    """The signal may not play now, and why."""


def allowed(cfg, pipeline, volume_controller, override: bool, whole_file: bool) -> bool:
    """Raises ``Refused``. Returns whether the signal itself must be made quieter.

    ``override``: the user allowed more than the cap. ``whole_file``: an uploaded file, played as it is."""
    if pipeline.requires_usb_safety_mute(cfg.audio, cfg.volume):
        raise Refused("Output is muted by USB speaker protection. Confirm 0 dB pass-through first.")
    if multichannel.has_crossover(cfg):
        # A crossover is set up: the signal must go through CamillaDSP (routing grid, crossover
        # filters, tweeter protection). Never straight to the DAC.
        if not cfg.multichannel.enabled or not pipeline.requires_dsp(cfg.audio, cfg.volume, cfg.eq):
            raise Refused("A speaker crossover is set up but multichannel processing is off: test signals are blocked so they cannot reach the drivers unfiltered.")
        route = multichannel.test_signal_routing(cfg)
        logger.info(
            "Test signal with crossover loaded, through CamillaDSP (Input A routing): %s",
            "; ".join(
                f"{r['name']} [{r['role']}] {r['where']}: {r['state']}"
                + (f" ({', '.join(r['filters'])})" if r["filters"] else "")
                + (f" - {r['detail']}" if r["detail"] and r["state"] != "plays" else "")
                for r in route
            ),
        )
    if cfg.volume.mode == "hardware" and volume_controller.hardware_error:
        raise Refused(volume_controller.hardware_error)
    # Volume Disabled: nothing turns the signal down, so the signal itself is made quieter.
    quiet = cfg.volume.mode == "disabled" and not override
    if quiet and whole_file:
        raise Refused("Volume control is Disabled, so this file would play at its full level. Turn the amplifier down, tick 'Allow above 50 %' and play it again.")
    return quiet


def volume(cfg, override: bool) -> int:
    return cfg.volume.current_volume if override else min(cfg.volume.current_volume, CAP_PCT)


def target(cfg, pipeline) -> str:
    """The same way to the speakers that the players take."""
    device = pipeline.get_renderer_alsa_device(cfg.audio, cfg.volume, cfg.eq)
    if device not in ("camilladsp",) and "loopback" not in device.lower():
        device = format_named_alsa_device(device, is_hdmi="hdmi" in cfg.audio.device_name.lower())
    return device


def file_command(device: str, path: Path) -> list[str]:
    return ["aplay", "-q", "-D", plug_wrap_device(device), str(path)]


def sine_command(cfg, device: str, freq_hz: float, quiet: bool) -> list[str]:
    fmt = select_best_pcm_format(cfg.audio.device_id)
    if fmt == "S24_4_RJ_LE":
        fmt = "S24_LE"
    elif fmt not in ("S16_LE", "S24_3_LE", "S32_LE"):
        fmt = "S32_LE"
    scale = ["-S", str(round(80 * 10 ** (QUIET_TONE_DB / 20)))] if quiet else []  # speaker-test's own level is 80 %
    return ["speaker-test", "-D", device, "-c", "2", "-t", "sine", "-f", f"{freq_hz:g}", "-F", fmt, *scale]


def pink_noise(cfg, low_hz: float, high_hz: float, quiet: bool, fallback_dir: Path) -> Path:
    """Write 15 s of noise and return the file."""
    os_tuning.ensure_runtime_dirs()
    data = generate_bandlimited_pink_noise_wav_bytes(
        low_hz=low_hz,
        high_hz=high_hz,
        duration_s=15.0,
        sample_rate=cfg.dba.aes67_sample_rate if cfg.system.node_role == "slave_dba" else 48000,
        amplitude_db=-6.0 + (QUIET_TONE_DB if quiet else 0.0),
    )
    folder = os_tuning.RUNTIME_DIR if os_tuning.RUNTIME_DIR.is_dir() else fallback_dir
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "dba_pink_noise.wav"
    path.write_bytes(data)
    return path


def start(cmd: list[str]) -> subprocess.Popen:
    stderr = subprocess.PIPE if cmd[0] == "aplay" else subprocess.DEVNULL
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=stderr)
