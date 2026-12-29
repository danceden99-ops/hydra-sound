"""CamillaDSP configuration generator and process/WebSocket controller."""

from __future__ import annotations

import logging
import math
import os
import shutil
import subprocess
import time
from pathlib import Path

import psutil
from app.audio import speaker
from app.audio.alsa import (
    capture_channels,
    is_usb_audio_device,
    select_best_pcm_format,
    supported_camilla_formats,
)
from app.audio.eq import cdsp_biquad, compute_max_boost_db, get_active_eq_fir_latency_ms
from app.audio.latency import chunk_frames
from app.audio.native import build_tee_plugin
from app.config import AudioOutputConfig, RoomEQConfig, VolumeConfig, is_sub_receiver
from app.system.os_tuning import CAMILLA_LOG_PATH, RUNTIME_DIR

logger = logging.getLogger(__name__)

# Multichannel (2 in / 6 out) switch. main.py points this at the config store; while it is
# unset or multichannel is off, every method below behaves exactly as the stereo path.
_config_provider = None


def set_config_provider(fn) -> None:
    global _config_provider
    _config_provider = fn


def multichannel_config():
    """The current HydraConfig when multichannel is on, else None. Plain stereo on an interface that
    only opens with all of its channels runs as one bus, without the user turning Multichannel on."""
    if _config_provider is None:
        return None
    try:
        cfg = _config_provider()
    except Exception:
        return None
    if cfg is None or getattr(getattr(cfg, "multichannel", None), "enabled", False):
        return cfg
    return _wide_stereo(cfg)


def settings_now():
    """The settings as they are now, for the output checker (app/output)."""
    try:
        return _config_provider() if _config_provider else None
    except Exception:
        return None


def output_speaker():
    """The speaker on the main output (Bus 1) when its settings need CamillaDSP, else None."""
    if _config_provider is None:
        return None
    try:
        bus = _config_provider().outputs[0]
        return bus if speaker.active(bus) else None
    except Exception:  # a partial config (tests, early start)
        return None


def _wide_stereo(cfg, rate: int | None = None):
    from app.audio.multichannel import as_stereo_output

    try:
        return as_stereo_output(cfg, rate)
    except AttributeError:  # a partial config (tests, early start)
        return None


DBA_TEE_PCM = "hydra_dba_out"
# The AES67 sender listens here for the copy of the DAC stream (see scripts/dba_tee_sink.py).
DBA_TEE_SOCKET = RUNTIME_DIR / "dba_tee.sock"
DBA_TEE_SINK = Path(__file__).resolve().parents[3] / "scripts" / "dba_tee_sink.py"
# Set when the DAC + tee could not be opened at startup. Playback then goes to the DAC alone,
# so streaming never depends on the DBA feed (the rear sub stays silent instead).
tee_failure: str = ""
# Set when CamillaDSP failed while playing through the tee. Unlike ``tee_failure`` it is not
# cleared by a reconfigure: the tee stays off until Hydra Sound restarts.
tee_runtime_failure: str = ""
# True once asound.conf holds the hydra_dba_out PCM (the line-input bridge can only use it then).
tee_pcm_written: bool = False


def dba_tee_config(include_failed: bool = False):
    """The current HydraConfig when this box is a DBA Master whose output must also feed the AES67 sender.

    CamillaDSP plays to ``hydra_dba_out``: the DAC, plus a copy of every frame piped to the AES67
    sender (ALSA ``file`` plugin -> dba_tee_sink.py -> Unix socket), or the rear subwoofer gets
    nothing. Multichannel plays to ``hydra_out``, which feeds the rear node itself
    (``multichannel.dba_tap_active``), so it is excluded here.
    """
    if _config_provider is None:
        return None
    try:
        cfg = _config_provider()
    except Exception:
        return None
    failed = tee_failure or tee_runtime_failure
    if cfg is None or getattr(getattr(cfg, "multichannel", None), "enabled", False) or (failed and not include_failed):
        return None
    if getattr(cfg.system, "node_role", "") != "master" or not getattr(cfg.dba, "enabled", False):
        return None
    if not getattr(cfg.dba, "rear_output_enabled", True):
        return None  # a DSP profile switched the rear subwoofer off
    return cfg if _wide_stereo(cfg) is None else None  # played through hydra_out, as with Multichannel


def dba_slave_config():
    """The current HydraConfig when this box is a DBA Slave, whose AES67 stream feeds the rear subs."""
    if _config_provider is None:
        return None
    try:
        cfg = _config_provider()
    except Exception:
        return None
    return cfg if cfg is not None and getattr(cfg.system, "node_role", "") == "slave_dba" else None


def aes67_sub_config():
    """The current HydraConfig when this box is a low-delay AES67 subwoofer receiver (not a DBA rear node)."""
    if _config_provider is None:
        return None
    try:
        cfg = _config_provider()
    except Exception:
        return None
    return cfg if cfg is not None and is_sub_receiver(cfg) else None


# Why Multichannel's fast tee is not used ("" = it is, where the plugin can be built).
mc_tee_failure: str = ""
_mc_tee_tested: str = ""  # the asound.conf section that was last opened as a test


def multichannel_tee_plugin(cfg) -> Path | None:
    """Hydra's tee plugin when Multichannel has remote outputs (AES67 buses, the rear DBA node) and
    can use it, else None (loopback for the buses, no rear DBA feed)."""
    from app.audio.multichannel import dba_tap_problem, dba_tap_wanted, enabled

    if mc_tee_failure or not enabled(cfg):
        return None
    if not any(b.transport == "aes67" for b in cfg.outputs) and (not dba_tap_wanted(cfg) or dba_tap_problem(cfg)):
        return None
    return build_tee_plugin(_default_camilla_config_path().parent / "native")[0]


def multichannel_tee_error() -> str:
    return mc_tee_failure or build_tee_plugin(_default_camilla_config_path().parent / "native")[1] or "unknown reason"


def _test_multichannel_tee(cfg, section: str) -> str:
    """Open ``hydra_out`` once per change of its definition. Returns why it cannot be used, or ""."""
    global _mc_tee_tested
    from app.audio.multichannel import fixed_rate, layout

    if section == _mc_tee_tested:
        return ""
    _mc_tee_tested = section
    return _probe_pcm("hydra_out", rate=fixed_rate(cfg) or 48000, channels=layout(cfg)[1])


def _probe_pcm(device: str, timeout_s: float = 6.0, rate: int = 96000, channels: int = 2) -> str:
    """Play one second of silence to an ALSA device. Returns "" on success (or busy), else the reason."""
    try:
        proc = subprocess.run(
            ["aplay", "-q", "-D", device, "-t", "raw", "-f", "S32_LE", "-r", str(rate), "-c", str(channels), "-d", "1", "/dev/zero"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except FileNotFoundError:
        return ""
    except subprocess.TimeoutExpired:
        return f"aplay -D {device} did not finish within {timeout_s:.0f}s"
    if proc.returncode == 0:
        return ""
    err = (proc.stderr or proc.stdout or "").strip().replace("\n", " | ")[:300]
    if "busy" in err.lower():
        return ""
    return f"aplay -D {device} failed (rc={proc.returncode}): {err}"


def probe_dba_tee(timeout_s: float = 6.0) -> str:
    """Play one second through the DAC + tee. Returns "" when it works, else the reason.

    "Device busy" is not a failure of the copy itself (another stream holds the DAC), so it passes.
    """
    return _probe_pcm(DBA_TEE_PCM, timeout_s)


def tee_sink_command(sink: Path | None = None, sock: Path | None = None) -> str:
    """Shell command the ALSA file plugin runs (popen) to receive the copy of the DAC stream."""

    py = shutil.which("python3") or "/usr/bin/python3"
    return f"exec {py} -I -S {sink or DBA_TEE_SINK} {sock or DBA_TEE_SOCKET}"


def diagnose_dba_tee(dac_device: str) -> str:
    """After a failed tee test: does the DAC open on its own, and is the tee sink in place?"""
    dac = _probe_pcm(dac_device, 4.0)
    sink = "ok" if DBA_TEE_SINK.exists() else f"missing ({DBA_TEE_SINK})"
    return f"DAC alone ({dac_device}): {dac or 'ok'}; tee sink script: {sink}; command: {tee_sink_command()}"


def render_fast_tee_pcm(dac_device: str, plugin: Path, sock: Path | None = None) -> str:
    """``hydra_dba_out`` with Hydra's own tee plugin: the copy leaves when the DAC gets the audio.

    See scripts/native/pcm_hydratee.c. ``render_dba_tee_pcm`` is the fallback; its copy only leaves
    when the DAC plays the audio, which is too late for a remote subwoofer to play in time.
    """
    return (
        f'pcm_type.hydratee {{ lib "{plugin}" }}\n'
        f"pcm.{DBA_TEE_PCM} {{\n"
        "    type plug\n"
        f'    slave.pcm "{DBA_TEE_PCM}_tee"\n'
        "}\n"
        f"pcm.{DBA_TEE_PCM}_tee {{\n"
        "    type hydratee\n"
        f'    slave.pcm "{dac_device}"\n'
        f'    socket "{sock or DBA_TEE_SOCKET}"\n'
        "}\n"
    )


def render_dba_tee_pcm(dac_device: str, sink_cmd: str | None = None) -> str:
    """asound.conf section for ``hydra_dba_out``: the DAC, with a copy of every frame for AES67.

    plug (format/rate) -> file (slave = the DAC). alsa-lib's ``file`` plugin writes each frame it
    passes to the DAC into a pipe to ``dba_tee_sink.py`` (WAV header first, so the sink knows the
    format). The copy is clocked by the DAC itself: no ALSA loopback, no second clock, no drift.
    """
    cmd = (sink_cmd or tee_sink_command()).replace('"', "")
    return (
        f"pcm.{DBA_TEE_PCM} {{\n"
        "    type plug\n"
        f'    slave.pcm "{DBA_TEE_PCM}_tee"\n'
        "}\n"
        f"pcm.{DBA_TEE_PCM}_tee {{\n"
        "    type file\n"
        f'    slave.pcm "{dac_device}"\n'
        f'    file "|{cmd}"\n'
        '    format "wav"\n'
        "}\n"
    )


_tee_watch: dict = {"offset": None, "head": b""}
TEE_ABORT_MARKERS = ("Aborting playback after too many write attempts",)


def check_dba_tee_runtime(log_path: Path = CAMILLA_LOG_PATH) -> str:
    """Scan new CamillaDSP log lines; return the line when playback through the tee aborted.

    Called every 2 s by the health loop. Only a Master playing through the tee is checked. Each
    CamillaDSP spawn rewrites the log, recognised by its first line (version + start time).
    """
    if dba_tee_config() is None:
        _tee_watch["offset"] = None
        return ""
    try:
        with log_path.open("rb") as fh:
            head = fh.read(120)
            size = fh.seek(0, os.SEEK_END)
            off = _tee_watch["offset"]
            if off is None:
                off = size  # first look: skip what was logged before the tee was watched
            elif head != _tee_watch["head"] or size < off:
                off = 0  # a new CamillaDSP spawn: read its whole (short) log
            _tee_watch["offset"], _tee_watch["head"] = size, head
            if size <= off:
                return ""
            fh.seek(off)
            text = fh.read(min(size - off, 1_000_000)).decode("utf-8", "replace")
    except FileNotFoundError:
        _tee_watch["offset"], _tee_watch["head"] = 0, b""  # no spawn yet: read the first one in full
        return ""
    except OSError:
        return ""
    for ln in text.splitlines():
        if any(m in ln for m in TEE_ABORT_MARKERS):
            return ln.strip()
    return ""


def disable_dba_tee_at_runtime(reason: str) -> None:
    """Turn the tee off until Hydra Sound restarts (the caller re-applies the audio pipeline)."""
    global tee_runtime_failure
    tee_runtime_failure = reason
    logger.warning(
        "DBA Master: CamillaDSP failed while playing through the DAC + AES67 tee (%s). Switching to the DAC "
        "only until Hydra Sound restarts; the rear subwoofer gets no audio meanwhile.",
        reason,
    )


def _mc_build(cfg, input_id: str, **kwargs) -> dict:
    from app.audio.multichannel import (
        build_multichannel_camilladsp_config,
        crossover_safety,
        problems,
    )

    found = problems(cfg)
    if found:
        logger.warning("Multichannel settings have problems (playing anyway): %s", " | ".join(found))
    for s in crossover_safety(cfg):
        logger.error(
            "%s protection: %s (%s) is MUTED: %s. Its channels get no audio until its filter is set.",
            "Speaker" if s.get("kind") == "low_cut" else "Crossover",
            s["name"],
            s["role"],
            s["reason"],
        )
    return build_multichannel_camilladsp_config(cfg, input_id, **kwargs)




def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write text via a sibling temp file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)

def safe_max_volume(volume_cfg: VolumeConfig) -> int:
    """The highest maximum volume Hydra sets by itself, when it has to take the volume over."""
    return 25 if volume_cfg.curve == "linear" else 70


def hardware_volume_problem(cfg) -> str:
    """Why the DAC's own volume control cannot be used with these settings, or "".

    It is one control of one card. The other outputs of a multichannel device and the copies sent to
    remote subwoofers are taken before it, so they would play at full level whatever the volume,
    the maximum or the mute says.
    """
    if cfg is None or cfg.volume.mode != "hardware":
        return ""
    if cfg.multichannel.enabled:
        return "with Multichannel it would not control every output"
    if cfg.system.node_role == "master" and cfg.dba.enabled:
        return "the rear DBA subwoofer would play at full level whatever the volume"
    if _wide_stereo(cfg) is not None:
        return "this interface's own volume control does not cover every output"
    return ""


def enforce_software_volume(cfg) -> str:
    """Switch to software volume where the DAC's control would leave outputs at full level.
    Returns why, or "". Never louder: the maximum is capped as when the mode is chosen by hand."""
    reason = hardware_volume_problem(cfg)
    if reason:
        v = cfg.volume
        v.mode = "software"
        v.max_volume = min(v.max_volume, safe_max_volume(v))
        v.current_volume = min(v.current_volume, get_effective_max_volume(v))
        v.power_on_volume = min(v.power_on_volume, get_effective_max_volume(v))
        logger.warning("Volume control switched from the DAC to software: %s.", reason)
    return reason


def enforce_current_software_volume() -> str:
    try:
        return enforce_software_volume(_config_provider() if _config_provider else None)
    except Exception:
        logger.exception("checking the volume mode failed")
        return ""


def usb_safety_mute_needed(audio_cfg: AudioOutputConfig, volume_cfg: VolumeConfig) -> bool:
    """True while a USB DAC with Volume=Disabled still waits for the user to confirm full-scale output.

    The same test the API uses for ``usb_safety_muted``, so a mute is never engaged without the
    confirmation banner that lets the user lift it.
    """
    if volume_cfg.mode != "disabled" or volume_cfg.usb_disabled_confirmed:
        return False
    mc = multichannel_config()  # then its device plays, not the main one
    if mc is not None:
        return bool(is_usb_audio_device(mc.multichannel.device_id, mc.multichannel.device_name))
    return bool(is_usb_audio_device(audio_cfg.device_id, audio_cfg.device_name))


def _default_camilla_config_path() -> Path:
    cfg_env = os.environ.get("HYDRA_CONFIG_PATH")
    if cfg_env:
        return Path(cfg_env).parent / "camilladsp.yml"
    etc_dir = Path("/etc/hydrasound")
    if etc_dir.exists() and os.access(etc_dir, os.W_OK):
        return etc_dir / "camilladsp.yml"
    return Path(__file__).resolve().parents[2] / "data" / "camilladsp.yml"


CAMILLA_WS_PORT = 1234


def find_orphan_camilladsp() -> list[psutil.Process]:
    """CamillaDSP processes running Hydra's config whose parent has died.

    With alsa_cdsp the plugin spawns CamillaDSP inside whichever program opens the
    ``camilladsp`` ALSA device. If that program dies without closing the stream, the
    CamillaDSP child can be left behind (parent PID 1), still holding the DAC and its
    websocket port, so every later stream fails with "No such device".
    """
    orphans = []
    for proc in psutil.process_iter(["name", "cmdline", "ppid"]):
        try:
            if proc.info["name"] != "camilladsp":
                continue
            args = proc.info["cmdline"] or []
            if not any(os.path.basename(a) == "camilladsp.yml" for a in args):
                continue  # somebody else's CamillaDSP
            if proc.info["ppid"] == 1:
                orphans.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return orphans


def reap_orphan_camilladsp(wait_s: float = 2.0) -> list[int]:
    """Terminate orphaned CamillaDSP processes; return the PIDs that were stopped."""
    stopped: list[int] = []
    orphans = find_orphan_camilladsp()
    for proc in orphans:
        try:
            logger.warning(
                "Stopping orphaned CamillaDSP (pid %s, running for %ds): it was holding the DAC",
                proc.pid,
                int(time.time() - proc.create_time()),
            )
            proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if orphans:
        _gone, alive = psutil.wait_procs(orphans, timeout=wait_s)
        for proc in alive:
            try:
                proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        stopped = [p.pid for p in orphans]
    return stopped

ALSA_CDSP_PLUGIN_PATHS = (
    Path("/usr/lib/aarch64-linux-gnu/alsa-lib/libasound_module_pcm_cdsp.so"),
    Path("/usr/lib/alsa-lib/libasound_module_pcm_cdsp.so"),
)


def has_alsa_cdsp() -> bool:
    """Return True if the alsa_cdsp ALSA PCM plugin is installed and enabled."""
    if os.environ.get("HYDRA_DISABLE_ALSA_CDSP") == "1":
        return False
    return any(p.is_file() for p in ALSA_CDSP_PLUGIN_PATHS)

RESAMPLER_PROFILES = {
    "SincVeryHigh": {"type": "AsyncSinc", "profile": "Accurate"},
    "SincHigh": {"type": "AsyncSinc", "profile": "Balanced"},
    "SincMedium": {"type": "AsyncSinc", "profile": "Fast"},
    "SincFast": {"type": "AsyncSinc", "profile": "VeryFast"},
}


def bit_depth_to_alsa_format(bit_depth: int, device_id: str = "") -> str:
    """Pick the CamillaDSP output format for a requested bit depth.

    If the device can't take a native container for the requested depth (e.g. a
    USB-to-S/PDIF bridge that only accepts S32_LE), use its best format instead;
    `resolve_output_format` then dithers to the requested depth inside it.
    """
    supported = supported_camilla_formats(device_id) if device_id else ()
    if bit_depth == 24 and supported:
        for fmt in supported:  # best first
            if fmt in ("S24_3_LE", "S24_4_RJ_LE"):
                return fmt
        return supported[0]
    if bit_depth == 16 and supported:
        return "S16_LE" if "S16_LE" in supported else supported[0]
    if bit_depth == 32 and supported:
        return "S32_LE" if "S32_LE" in supported else supported[0]
    return {
        16: "S16_LE",
        24: "S24_3_LE",
        32: "S32_LE",
    }.get(bit_depth, "S32_LE")


_FORMAT_BITS = {"S16_LE": 16, "S24_3_LE": 24, "S24_4_RJ_LE": 24, "S32_LE": 32}


def resolve_output_format(audio_cfg: AudioOutputConfig) -> tuple[str, int | None]:
    """Return (CamillaDSP playback format, dither bits or None) for DSP mode.

    Dither is applied whenever the output word is shorter than the 64-bit float
    pipeline: always for 16/24-bit containers, for a 32-bit container when a
    16/24-bit target had to be carried in S32_LE, and when the 24-bit
    digital-link dither is enabled (S/PDIF and Toslink carry at most 24 bits).
    """
    if audio_cfg.resample_enabled:
        requested: int | None = audio_cfg.resample_bit_depth
        fmt = bit_depth_to_alsa_format(audio_cfg.resample_bit_depth, audio_cfg.device_id)
    else:
        requested = None
        fmt = select_best_pcm_format(audio_cfg.device_id)

    container_bits = _FORMAT_BITS.get(fmt, 32)
    if container_bits < 32:
        return fmt, container_bits
    if requested is not None and requested < 32:
        return fmt, requested
    if audio_cfg.dither_24bit_spdif:
        return fmt, 24
    return fmt, None


def percent_to_db(percent: int, curve: str = "logarithmic", min_db: float = -80.0) -> float:
    """Convert 0-100% volume to dB using logarithmic (perceptual) or linear scaling."""
    clamped = max(0, min(100, int(percent)))
    if clamped == 0:
        return min_db
    ratio = clamped / 100.0
    if curve == "logarithmic":
        # Perceptually smooth exponential amplitude -> dB
        # 100% -> 0 dB, 50% -> ~-20.8 dB, 1% -> ~-77.1 dB
        return round(min_db * (1.0 - math.log10(1.0 + 9.0 * ratio)), 2)
    db = 20.0 * math.log10(ratio)
    return round(max(min_db, db), 2)


def get_hard_max_volume() -> int | None:
    """Return optional OS-level HYDRA_HARD_MAX_VOLUME (0..100), or None if unset."""
    hard_cap_env = os.environ.get("HYDRA_HARD_MAX_VOLUME")
    if hard_cap_env is None:
        return None
    try:
        return max(0, min(100, int(hard_cap_env)))
    except ValueError:
        return None


def get_effective_max_volume(vol_cfg: VolumeConfig) -> int:
    """Return effective max_volume (0..100) respecting HYDRA_HARD_MAX_VOLUME."""
    max_allowed = max(0, min(100, int(vol_cfg.max_volume)))
    hard_cap = get_hard_max_volume()
    if hard_cap is not None:
        max_allowed = min(max_allowed, hard_cap)
    return max_allowed


def compute_dsp_headroom_gain_db(
    audio_cfg: AudioOutputConfig,
    volume_cfg: VolumeConfig,
    eq_active: bool = False,
    fir_rate: int | None = None,
) -> float:
    """Return the extra (always <= 0 dB) gain that keeps resampler/EQ overs below 0 dBFS.

    Resampling and EQ can create peaks above the source's 0 dBFS. In Software
    volume mode the fader's max limit already attenuates by |max_db| at the top
    of its range, so only the shortfall is added; at typical max settings
    (e.g. 70% log = about -10.9 dB) nothing is added. This never raises level.
    """
    if not (audio_cfg.resample_enabled or eq_active or fir_rate is not None):
        return 0.0
    wanted = -max(0.0, float(audio_cfg.dsp_headroom_db))
    if wanted >= 0.0:
        return 0.0
    already = 0.0
    if volume_cfg.mode == "software":
        already = min(0.0, percent_to_db(get_effective_max_volume(volume_cfg), volume_cfg.curve))
    return round(min(0.0, wanted - already), 2)


def build_camilladsp_config(
    audio_cfg: AudioOutputConfig,
    volume_cfg: VolumeConfig,
    capture_device: str = "hw:Loopback,1,0",
    capture_rate: int = 44100,
    use_alsa_cdsp: bool = False,
    eq_cfg: RoomEQConfig | None = None,
    feed_dba_tee: bool = False,
    apply_speaker: bool = True,
) -> dict:
    """Build a 64-bit float internal precision CamillaDSP YAML dictionary.

    ``apply_speaker``: add the main output's speaker settings (mono, speaker EQ, low-cut
    protection). The multichannel builder turns this off and adds each bus's own.

    ``feed_dba_tee`` (the line-input bridge): on a DBA Master also play through the DAC + AES67
    tee, as the streaming path (alsa_cdsp) always does, so the rear subwoofer gets the line input too.
    """
    slave_cfg = dba_slave_config() if use_alsa_cdsp else None
    if slave_cfg is not None:
        # DBA Slave: delay, trim, low-pass and modal PEQ for the rear subs run in CamillaDSP.
        from app.audio.dba_pipeline import build_rear_dba_camilladsp_config

        return build_rear_dba_camilladsp_config(
            slave_cfg.dba,
            audio_cfg,
            volume_cfg,
            sample_rate=slave_cfg.dba.aes67_sample_rate,
            use_alsa_cdsp=True,
        )
    preset = eq_cfg.get_active_preset() if (eq_cfg and eq_cfg.has_active_processing()) else None
    has_fir = bool(preset and (preset.left_impulse_path or preset.right_impulse_path))
    fir_rate = preset.impulse_sample_rate if (has_fir and preset and preset.impulse_sample_rate) else None

    target_format, dither_bits = resolve_output_format(audio_cfg)
    tee_cfg = dba_tee_config() if (use_alsa_cdsp or (feed_dba_tee and tee_pcm_written)) else None
    if fir_rate is not None:
        target_rate: int | str = fir_rate
    elif tee_cfg is not None and not use_alsa_cdsp:
        target_rate = tee_cfg.dba.aes67_sample_rate  # the AES67 sender sends at this fixed rate
    elif audio_cfg.resample_enabled:
        target_rate = audio_cfg.resample_rate
    else:
        target_rate = capture_rate

    playback_device = audio_cfg.device_id
    if (
        "hdmi" in audio_cfg.device_name.lower()
        and playback_device.startswith("hw:")
        and not playback_device.startswith("hw:Loopback")
    ):
        card_dev = playback_device.split(":", 1)[1].split(",")
        if len(card_dev) == 2:
            playback_device = f"hdmi:CARD={card_dev[0]},DEV={card_dev[1]}"

    if tee_cfg is not None:
        playback_device = DBA_TEE_PCM

    if use_alsa_cdsp:
        if fir_rate is not None:
            samplerate_val: int | str = fir_rate
        elif tee_cfg is not None:
            samplerate_val = tee_cfg.dba.aes67_sample_rate  # the sender records at this fixed rate
        elif audio_cfg.resample_enabled:
            samplerate_val = audio_cfg.resample_rate
        else:
            samplerate_val = "$samplerate$"
        chunksize_val: int | str = (
            chunk_frames(samplerate_val, audio_cfg.latency_mode) if isinstance(samplerate_val, int) else "$chunksize$"
        )
        devices: dict = {
            "samplerate": samplerate_val,
            "chunksize": chunksize_val,
            "enable_rate_adjust": False,
            "capture": {
                "type": "Stdin",
                "channels": "$channels$",
                "format": "$format$",
            },
            "playback": {
                "type": "Alsa",
                "channels": 2,
                "device": playback_device,
                "format": target_format,
            },
        }
        if audio_cfg.resample_enabled or fir_rate is not None or tee_cfg is not None:
            devices["resampler"] = {"type": "Synchronous"}
            devices["capture_samplerate"] = "$samplerate$"
    else:
        chunksize = chunk_frames(target_rate, audio_cfg.latency_mode)
        devices = {
            "samplerate": target_rate,
            "chunksize": chunksize,
            "enable_rate_adjust": True,
            "capture": {
                "type": "Alsa",
                "channels": 2,
                "device": capture_device,
                "format": "S32_LE",
            },
            "playback": {
                "type": "Alsa",
                "channels": 2,
                "device": playback_device,
                "format": target_format,
            },
        }
        if (audio_cfg.resample_enabled or fir_rate is not None or tee_cfg is not None) and capture_rate != target_rate:
            profile = RESAMPLER_PROFILES.get(
                audio_cfg.resample_algorithm, RESAMPLER_PROFILES["SincVeryHigh"]
            )
            devices["resampler"] = {
                "type": "AsyncSinc",
                "profile": profile["profile"],
            }
            devices["capture_samplerate"] = capture_rate

    filters = {}
    pipeline = []
    spk = output_speaker() if apply_speaker else None
    mixers = {}
    if spk is not None and spk.mono:
        mixers[speaker.MIXER] = {
            "channels": {"in": 2, "out": 2},
            "mapping": speaker.mono_mapping((0, 1)),
        }
        pipeline.append({"type": "Mixer", "name": speaker.MIXER})

    if usb_safety_mute_needed(audio_cfg, volume_cfg):
        filters["safety_mute"] = {
            "type": "Gain",
            "parameters": {
                "gain": -80.0,
                "mute": True,
            },
        }
        pipeline.append({"type": "Filter", "channels": [0, 1], "names": ["safety_mute"]})

    headroom_db = compute_dsp_headroom_gain_db(audio_cfg, volume_cfg, preset is not None, fir_rate)
    if headroom_db < 0.0:
        filters["dsp_headroom"] = {
            "type": "Gain",
            "parameters": {"gain": headroom_db, "mute": False},
        }
        pipeline.append({"type": "Filter", "channels": [0, 1], "names": ["dsp_headroom"]})

    max_boost = 0.0
    if preset is not None:
        max_boost = max(
            compute_max_boost_db(preset.bands, "left", preset.impulse_peak_gain_db),
            compute_max_boost_db(preset.bands, "right", preset.impulse_peak_gain_db),
        )
    if spk is not None:
        extra = speaker.headroom_db(
            spk,
            preset.bands if preset else [],
            preset.impulse_peak_gain_db if preset else 0.0,
            reserved_db=max_boost + 0.1 if max_boost > 0.0 else 0.0,
        )
        if extra < 0.0:
            filters["spk_headroom"] = {"type": "Gain", "parameters": {"gain": extra, "mute": False}}
            pipeline.append({"type": "Filter", "channels": [0, 1], "names": ["spk_headroom"]})

    if preset is not None:
        if max_boost > 0.0:
            filters["eq_headroom"] = {
                "type": "Gain",
                "parameters": {
                    "gain": round(-(max_boost + 0.1), 2),
                    "mute": False,
                },
            }
            pipeline.append({"type": "Filter", "channels": [0, 1], "names": ["eq_headroom"]})

        for idx, band in enumerate(preset.bands):
            if not band.enabled:
                continue
            if band.type not in ("Lowpass", "Highpass") and abs(band.gain) < 1e-4:
                continue
            fname = f"eq_band_{idx}"
            bparams: dict = {"type": cdsp_biquad(band.type), "freq": float(band.freq), "q": float(band.q)}
            if band.type not in ("Lowpass", "Highpass"):
                bparams["gain"] = float(band.gain)
            filters[fname] = {"type": "Biquad", "parameters": bparams}
            chans = [0, 1] if band.channel == "both" else ([0] if band.channel == "left" else [1])
            pipeline.append({"type": "Filter", "channels": chans, "names": [fname]})

        if preset.left_delay_ms > 0.0:
            filters["eq_delay_l"] = {
                "type": "Delay",
                "parameters": {"delay": float(preset.left_delay_ms), "unit": "ms", "subsample": True},
            }
            pipeline.append({"type": "Filter", "channels": [0], "names": ["eq_delay_l"]})
        if preset.right_delay_ms > 0.0:
            filters["eq_delay_r"] = {
                "type": "Delay",
                "parameters": {"delay": float(preset.right_delay_ms), "unit": "ms", "subsample": True},
            }
            pipeline.append({"type": "Filter", "channels": [1], "names": ["eq_delay_r"]})

        if preset.left_impulse_path:
            filters["eq_fir_l"] = {
                "type": "Conv",
                "parameters": {"type": "Wav", "filename": preset.left_impulse_path, "channel": 0},
            }
            pipeline.append({"type": "Filter", "channels": [0], "names": ["eq_fir_l"]})
        if preset.right_impulse_path:
            filters["eq_fir_r"] = {
                "type": "Conv",
                "parameters": {"type": "Wav", "filename": preset.right_impulse_path, "channel": 0},
            }
            pipeline.append({"type": "Filter", "channels": [1], "names": ["eq_fir_r"]})
        if (
            bool(preset.left_impulse_path) != bool(preset.right_impulse_path)
            and preset.impulse_taps > 0
            and preset.impulse_sample_rate > 0
        ):
            # As long as the filter really takes (taps / 2 is right for a linear-phase FIR only).
            fir_delay_ms, kind = get_active_eq_fir_latency_ms(eq_cfg)
            if kind in ("none", "unknown"):
                fir_delay_ms = round(
                    (preset.impulse_taps / (2.0 * preset.impulse_sample_rate)) * 1000.0, 4
                )
            if fir_delay_ms > 0.0:
                opp_ch = [1] if preset.left_impulse_path else [0]
                filters["eq_fir_skew_comp"] = {
                    "type": "Delay",
                    "parameters": {"delay": fir_delay_ms, "unit": "ms", "subsample": True},
                }
                pipeline.append({"type": "Filter", "channels": opp_ch, "names": ["eq_fir_skew_comp"]})

    speaker_stages = speaker.stages(spk) if spk is not None else []
    for name, filt, chans in speaker_stages:
        filters[name] = filt
        pipeline.append({"type": "Filter", "channels": chans, "names": [name]})

    if volume_cfg.mode == "software":
        eff_max = get_effective_max_volume(volume_cfg)
        max_db = round(percent_to_db(eff_max, volume_cfg.curve), 2)
        filters["master_volume"] = {
            "type": "Volume",
            "parameters": {
                "ramp_time": 120,
                "fader": "Aux1",
                "limit": max_db,
            },
        }
        pipeline.append({"type": "Filter", "channels": [0, 1], "names": ["master_volume"]})

    # No Limiter: headroom above keeps resampler/EQ overs below full scale, and any
    # remaining over is counted by CamillaDSP's clipped-samples statistic (health bar).
    processing_active = (
        audio_cfg.resample_enabled
        or volume_cfg.mode == "software"
        or preset is not None
        or bool(mixers or speaker_stages)
    )
    if processing_active and dither_bits is not None:
        filters["dsp_dither"] = {
            "type": "Dither",
            "parameters": {
                "type": "Flat",
                "bits": dither_bits,
                "amplitude": 2.0,
            },
        }
        pipeline.append({"type": "Filter", "channels": [0, 1], "names": ["dsp_dither"]})

    return {
        "devices": devices,
        **({"mixers": mixers} if mixers else {}),
        "filters": filters,
        "pipeline": pipeline,
    }


def build_camilladsp_bridge_config(
    audio_cfg: AudioOutputConfig,
    volume_cfg: VolumeConfig,
    capture_device: str,
    capture_rate: int = 48000,
    capture_format: str = "S32_LE",
    eq_cfg: RoomEQConfig | None = None,
    capture_first: int = 0,
) -> dict:
    """Build a CamillaDSP 4.x capture-to-playback bridge config for USB/Dante AVIO input.

    Always enables ``AsyncSinc`` with ``enable_rate_adjust: True`` so two independent
    hardware clock domains (e.g. Dante PTP grandmaster vs. XMOS DAC crystal) stay
    synchronized without underruns or slips, while reusing all Volume, Headroom,
    Room EQ/FIR, and Dither stages from ``build_camilladsp_config``.
    """
    cfg = build_camilladsp_config(
        audio_cfg,
        volume_cfg,
        capture_device=capture_device,
        capture_rate=capture_rate,
        use_alsa_cdsp=False,
        eq_cfg=eq_cfg,
        feed_dba_tee=True,
    )
    devices = cfg["devices"]
    recorded = capture_channels(capture_device, capture_rate)
    if recorded > 2:  # a many-channel interface: record it whole and take the chosen pair
        cfg.setdefault("mixers", {})["input_pair"] = {
            "channels": {"in": recorded, "out": 2},
            "mapping": [{"dest": c, "sources": [{"channel": capture_first + c, "gain": 0.0, "inverted": False}]} for c in (0, 1)],
        }
        cfg["pipeline"] = [{"type": "Mixer", "name": "input_pair"}, *cfg.get("pipeline", [])]
    target_rate = int(devices["samplerate"])
    chunksize = chunk_frames(target_rate, audio_cfg.latency_mode)
    profile = RESAMPLER_PROFILES.get(
        audio_cfg.resample_algorithm, RESAMPLER_PROFILES["SincVeryHigh"]
    )
    devices["chunksize"] = chunksize
    devices["queuelimit"] = 4
    devices["enable_rate_adjust"] = True
    devices["adjust_period"] = 10
    devices["target_level"] = chunksize * 2
    devices["capture"] = {
        "type": "Alsa",
        "channels": max(2, recorded),
        "device": capture_device,
        "format": capture_format,
    }
    devices["resampler"] = {
        "type": "AsyncSinc",
        "profile": profile["profile"],
    }
    devices["capture_samplerate"] = int(capture_rate)
    return cfg
















