"""Output-bus view of the CamillaDSP configuration (config_version 2).

`build_bus_camilladsp_config()` is the per-bus entry point the v2 UI and API use; for
Bus 1 it produces exactly what the classic code path produces (the same builders with
the same inputs), which `tests/test_config_v2.py` checks against golden snapshots.
"""

from __future__ import annotations

from typing import Literal

import yaml
from app.audio.camilladsp import build_camilladsp_config
from app.audio.dba_pipeline import build_rear_dba_camilladsp_config
from app.config import HydraConfig, OutputBusConfig, RoomEQConfig

DbaRole = Literal["none", "front", "rear"]
BusMode = Literal["main", "rear_dba"]


def get_bus(cfg: HydraConfig, bus_id: str) -> OutputBusConfig | None:
    return next((b for b in cfg.outputs if b.id == bus_id), None)


def bus_eq(cfg: HydraConfig, bus: OutputBusConfig) -> RoomEQConfig:
    """The bus's Room EQ selection resolved against the shared preset library."""
    return RoomEQConfig.model_construct(
        enabled=bus.eq_enabled,
        active_preset_id=bus.eq_preset_id,
        presets=list(cfg.eq_presets),
    )


def bus_dba_role(cfg: HydraConfig, bus: OutputBusConfig) -> DbaRole:
    """Derived, not stored: a slave node's bus feeds the rear subs; a master's feeds the front."""
    if cfg.system.node_role == "slave_dba":
        return "rear"
    if cfg.system.node_role == "master" and cfg.dba.enabled:
        return "front"
    return "none"


def bus_mode(cfg: HydraConfig, bus: OutputBusConfig) -> BusMode:
    return "rear_dba" if bus_dba_role(cfg, bus) == "rear" else "main"


def build_bus_camilladsp_config(
    cfg: HydraConfig,
    bus: OutputBusConfig,
    capture_rate: int = 44100,
    use_alsa_cdsp: bool = False,
) -> dict:
    """Generate the CamillaDSP config for one bus from the current settings."""
    if bus_mode(cfg, bus) == "rear_dba":
        return build_rear_dba_camilladsp_config(cfg.dba, bus.device, bus.volume, sample_rate=capture_rate)
    return build_camilladsp_config(
        bus.device,
        bus.volume,
        capture_rate=capture_rate,
        use_alsa_cdsp=use_alsa_cdsp,
        eq_cfg=bus_eq(cfg, bus),
    )


def render_bus_camilladsp_yaml(cfg: HydraConfig, bus: OutputBusConfig, capture_rate: int = 44100) -> str:
    return yaml.safe_dump(build_bus_camilladsp_config(cfg, bus, capture_rate=capture_rate), sort_keys=False)


# Filter-name prefix → (block kind, label). Kinds match DSPBlock.kind in the design doc.
_FILTER_KINDS: tuple[tuple[str, str, str], ...] = (
    ("safety_mute", "gain", "USB safety mute"),
    ("dsp_headroom", "gain", "DSP headroom"),
    ("eq_headroom", "gain", "Room EQ headroom"),
    ("eq_band_", "room_eq", "Room EQ (PEQ)"),
    ("eq_delay_", "delay", "Room EQ delay"),
    ("eq_fir_", "fir", "FIR convolution"),
    ("mimo_", "fir", "MIMO-EQ filters"),
    ("master_volume", "volume", "Volume"),
    ("dsp_dither", "dither", "Dither"),
    ("dba_", "dba", "DBA rear processing"),
)


def _classify(filter_name: str) -> tuple[str, str]:
    for prefix, kind, label in _FILTER_KINDS:
        if filter_name.startswith(prefix):
            return kind, label
    return "other", filter_name


def derive_chain(camilla: dict) -> list[dict]:
    """Ordered DSP blocks read back from a generated CamillaDSP config.

    Derived from the YAML itself so the block view always matches what runs.
    """
    chain: list[dict] = []
    devices = camilla.get("devices") or {}
    resampler = devices.get("resampler")
    if resampler:
        chain.append(
            {
                "kind": "resample",
                "label": "Resample",
                "filters": [],
                "detail": f"{resampler.get('type', '')} {resampler.get('profile', '')} → {devices.get('samplerate')} Hz".strip(),
            }
        )
    for step in camilla.get("pipeline") or []:
        if step.get("type") == "Mixer":
            chain.append({"kind": "mixer", "label": "Channel mixer", "filters": [step.get("name", "")]})
            continue
        for name in step.get("names") or []:
            kind, label = _classify(name)
            if chain and chain[-1]["kind"] == kind and chain[-1]["label"] == label:
                if name not in chain[-1]["filters"]:
                    chain[-1]["filters"].append(name)
            else:
                chain.append({"kind": kind, "label": label, "filters": [name]})
    return chain


def bus_view(cfg: HydraConfig, bus: OutputBusConfig, capture_rate: int = 44100) -> dict:
    """A bus as the v2 API presents it: stored settings plus derived role and chain."""
    data = bus.model_dump()
    data["dba_role"] = bus_dba_role(cfg, bus)
    data["mode"] = bus_mode(cfg, bus)
    data["chain"] = derive_chain(build_bus_camilladsp_config(cfg, bus, capture_rate=capture_rate))
    return data
