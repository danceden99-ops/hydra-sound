"""Runtime side of multichannel: AES67 senders for remote buses and the loopback clock.

Kept apart from ``multichannel`` (pure config -> YAML/ALSA text) so that module stays easy
to test without sockets or files.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

from app.audio.camilladsp import multichannel_tee_plugin
from app.audio.multichannel import (
    aes67_targets,
    device_card,
    enabled,
    loopback_timer_conf,
)
from app.config import HydraConfig
from app.renderers.aes67_tx import AES67Transmitter

logger = logging.getLogger(__name__)

MODPROBE_CONF = Path("/etc/modprobe.d/hydra-aloop.conf")
TIMER_SOURCE_PARAM = Path("/sys/module/snd_aloop/parameters/timer_source")


class BusSenders:
    """One AES67 sender per AES67 bus, started and stopped to match the settings."""

    def __init__(self, factory=AES67Transmitter) -> None:
        self._factory = factory
        self._senders: dict[str, AES67Transmitter] = {}
        self._targets: dict[str, dict] = {}

    def sync(self, cfg: HydraConfig, origin_ip: str = "127.0.0.1", ptp_gm_id: str = "") -> None:
        wanted = {t["bus_id"]: t for t in aes67_targets(cfg, fast=multichannel_tee_plugin(cfg) is not None)}
        for bus_id in list(self._senders):
            if bus_id not in wanted or wanted[bus_id] != self._targets.get(bus_id):
                self._senders.pop(bus_id).stop()
                self._targets.pop(bus_id, None)
                logger.info("Multichannel: AES67 sender for %s stopped.", bus_id)
        for bus_id, t in wanted.items():
            if bus_id in self._senders:
                continue
            sender = self._factory()
            stream = SimpleNamespace(
                aes67_sample_rate=t["sample_rate"],
                aes67_encoding=t["encoding"],
                aes67_ptime_ms=t["ptime_ms"],
                aes67_multicast_group=t["multicast_group"],
                aes67_port=t["port"],
                ptp_gm_id=ptp_gm_id,
            )
            extra = {k: t[k] for k in ("tee_socket", "dac_device", "label") if k in t}
            ok = sender.start(stream, cfg.ptp, t["capture_device"], origin_ip, ptp_gm_id, stream_name=t["stream_name"], **extra)
            logger.info(
                "Multichannel: AES67 sender for %s -> %s:%d from %s (%d Hz, %s): %s",
                bus_id,
                t["multicast_group"],
                t["port"],
                t["capture_device"],
                t["sample_rate"],
                t["encoding"],
                "started" if ok else "failed",
            )
            self._senders[bus_id] = sender
            self._targets[bus_id] = t

    def stop(self) -> None:
        for sender in self._senders.values():
            sender.stop()
        self._senders.clear()
        self._targets.clear()

    def status(self) -> dict:
        return {bus_id: s.get_status() for bus_id, s in self._senders.items()}


def _stable_card_id(card: str, proc: Path = Path("/proc/asound")) -> str:
    """Card names survive a reboot, card numbers do not (a USB DAC moved from card 1 to 3)."""
    if card.isdigit():
        try:
            return (proc / f"card{card}" / "id").read_text(encoding="utf-8").strip() or card
        except OSError:
            return card
    return card


DBA_CLOCK_MARKER = "Written by Hydra Sound (DBA Master)"
MC_CLOCK_MARKER = "Written by Hydra Sound (multichannel AES67 buses)"


def _remove_dba_loopback_clock(conf_path: Path) -> None:
    """v6.5.1-6.5.2 clocked the loopback from the DAC for the DBA tee; v6.5.3 needs no loopback.

    With that setting the loopback only runs while the DAC plays, which broke the tee. Remove the
    file Hydra wrote (only ours, recognised by its comment); snd-aloop returns to its own timer
    after the next reboot.
    """
    try:
        if conf_path.exists() and DBA_CLOCK_MARKER in conf_path.read_text(encoding="utf-8"):
            conf_path.unlink()
            logger.info(
                "DBA Master: removed the old loopback clock setting %s (the DBA tee no longer uses the loopback; "
                "takes effect after a reboot).",
                conf_path,
            )
    except OSError as exc:
        logger.warning("DBA Master: could not remove %s: %s", conf_path, exc)


def ensure_loopback_clock(cfg: HydraConfig, conf_path: Path = MODPROBE_CONF, param_path: Path = TIMER_SOURCE_PARAM) -> dict:
    """Make the ALSA loopback follow the multichannel card's clock when AES67 buses exist.

    snd-aloop reads ``timer_source`` when it loads, so a change takes effect after a reboot.
    Returns {"needed", "configured", "active", "reboot_needed"}.
    """
    fast = multichannel_tee_plugin(cfg) is not None  # the tee plugin needs no loopback
    needed = not fast and enabled(cfg) and any(b.transport == "aes67" for b in cfg.outputs) and bool(device_card(cfg.multichannel.device_id))
    want = device_card(cfg.multichannel.device_id) if needed else ""
    try:
        active = param_path.read_text(encoding="utf-8").strip() if param_path.exists() else ""
    except OSError:
        active = ""
    configured = False
    if needed:
        body = loopback_timer_conf(cfg)
        try:
            stale = not conf_path.exists() or conf_path.read_text(encoding="utf-8") != body
            if stale and conf_path.parent.exists():
                conf_path.write_text(body, encoding="utf-8")
                logger.info("Multichannel: loopback clock set to card %s in %s (takes effect after a reboot).", want, conf_path)
            configured = conf_path.exists()
        except OSError as exc:
            logger.warning("Multichannel: could not write %s: %s", conf_path, exc)
    else:
        _remove_dba_loopback_clock(conf_path)
        try:
            if fast and conf_path.exists() and MC_CLOCK_MARKER in conf_path.read_text(encoding="utf-8"):
                conf_path.unlink()
                logger.info("Multichannel: removed the loopback clock setting %s; AES67 outputs no longer use the loopback.", conf_path)
        except OSError as exc:
            logger.warning("Multichannel: could not remove %s: %s", conf_path, exc)
    live = active.split(",")[0].strip()
    live = "" if live == "(null)" else live
    same = bool(live) and bool(want) and _stable_card_id(live) == _stable_card_id(want)
    return {"needed": needed, "configured": configured, "active": live, "reboot_needed": bool(needed and not same)}
