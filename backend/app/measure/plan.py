"""Which output channel is which subwoofer, and a CamillaDSP setup that can reach only those.

The measuring setup is a separate CamillaDSP process with its own config. Hydra's saved settings are
not changed for it. Every sub has its own input channel; woofer and tweeter channels are not in the
mixer at all, so they carry digital zeros whatever is played.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.audio import interfaces, mimo_play, speaker
from app.audio import multichannel as mc_mod
from app.audio.camilladsp import (
    get_effective_max_volume,
    percent_to_db,
    usb_safety_mute_needed,
)
from app.config import CrossoverFilter, HydraConfig, OutputBusConfig

REAR = "rear"
MIC_INTERFACES = ("16i16-4g",)  # a mic input Hydra can set by itself, and playback it can record back
_DROP = ("master_volume", "dsp_dither", "safety_mute")
MAX_DRIVE_DB = -12.0
CEILING_DB = -10.0  # nothing louder leaves the test setup, whatever is asked
LOWEST_MAX_DB = -45.0  # with a lower maximum volume no sub could be heard
WIDE_LOW_PASS = speaker.WIDE_LOW_PASS  # the front subs while sweeping
WIDE_REAR_HZ, WIDE_REAR_SLOPE = 200.0, 24  # as far as the rear box can go


@dataclass(frozen=True)
class Target:
    """One subwoofer: what is played into it and what it gets from a left or right signal in music."""

    id: str
    label: str
    bus_id: str  # "" for the rear DBA sub
    side: str  # left | right | both
    channels: tuple[int, ...]  # output channels, from 0
    left: float  # its share of a sound that is only on the left
    right: float


@dataclass
class Plan:
    targets: list[Target]
    anchor: str  # the output that is lined up with the main speakers by hand; never moved
    rate: int
    ref_channel: int  # a playback channel no speaker uses; the 16i16 records it next to the mic
    protected: dict[int, str]  # output channel -> speaker name
    device: str
    device_channels: int
    aux_channel: int | None = None  # a free headphone channel, for REW's wired timing reference
    record: list[str] = field(default_factory=list)  # what each recorded channel carries

    @property
    def inputs(self) -> int:
        return len(self.targets) + 2

    def input_of(self, target_id: str) -> int:
        """Input channel of the test setup: 0 is the reference, 1 the wired timing reference."""
        return 2 + next(i for i, t in enumerate(self.targets) if t.id == target_id)

    def buses(self) -> list[str]:
        return list(dict.fromkeys(t.bus_id for t in self.targets if t.bus_id))


def max_drive_db(cfg: HydraConfig) -> float:
    """The strongest test signal: never above what the user's maximum volume lets music play."""
    v = cfg.volume
    if v.mode != "software":
        return MAX_DRIVE_DB
    return min(MAX_DRIVE_DB, percent_to_db(get_effective_max_volume(v), v.curve))


def wiring_id(cfg: HydraConfig) -> str:
    """Which speaker is on which channel. When it changes, the user has to listen to each output again."""
    rows = [f"{b.id}:{b.name}:{b.crossover_role}:{b.channel_offset}" for b in cfg.outputs if b.transport == "local"]
    return "|".join([str(cfg.multichannel.device_channels), *sorted(rows)])


def without_low_cut(cfg: HydraConfig) -> list[str]:
    """Subs that would get the whole sweep, down to 15 Hz."""
    return [b.name for b in _sub_buses(cfg) if not (b.speaker_eq.enabled and b.speaker_eq.low_cut.enabled) and not b.xo_highpass.enabled]


def _sub_buses(cfg: HydraConfig) -> list[OutputBusConfig]:
    return [b for b in cfg.outputs if b.crossover_role == "subwoofer" and b.transport == "local"]


def problems(cfg: HydraConfig) -> list[str]:
    """Why this box cannot tune its subs now, in plain words. Reads settings and the interface only."""
    if not mc_mod.enabled(cfg):
        return ["Multichannel is off. Subwoofer Tuning needs the subs on their own outputs of the interface."]
    out = list(mc_mod.problems(cfg))
    itf = interfaces.identify(cfg.multichannel.device_id)
    if itf is None or itf.id not in MIC_INTERFACES:
        out.append("The outputs are not on a Scarlett 16i16 (4th Gen). Hydra needs its microphone input and its way of recording its own outputs.")
    subs = _sub_buses(cfg)
    if not subs:
        out.append("No output has the role Subwoofer (Configure, Output & DSP).")
    routed = mc_mod.routed_bus_ids(cfg, "input_a")
    unsafe = {s["bus_id"]: s["reason"] for s in mc_mod.crossover_safety(cfg)}
    for b in subs:
        if b.id not in routed:
            out.append(f"{b.name} is not connected to Input A in the routing grid.")
        if b.id in unsafe:
            out.append(f"{b.name} is muted by its speaker protection: {unsafe[b.id]}.")
        elif b.muted:
            out.append(f"{b.name} is muted. Listen to it with Calibrate, Test Signals first, then unmute it on Output & DSP.")
    if max_drive_db(cfg) < LOWEST_MAX_DB:
        out.append("The maximum volume is too low to hear a test signal. Raise it on Output & DSP.")
    if mc_mod.fixed_rate(cfg) is None:
        out.append("The outputs follow the music's rate. Set the clock source to Input A at 96 kHz.")
    if usb_safety_mute_needed(cfg.audio, cfg.volume):
        out.append("The outputs are muted until you confirm 0 dB pass-through on Output & DSP.")
    line = cfg.renderers.usb_input
    if line.enabled and line.input_port == "front_1_2" and interfaces.same_card(line.device_id, cfg.multichannel.device_id):
        out.append("The line input uses front inputs 1-2, where the microphone goes. Choose another line input first.")
    if not out and _free_channels(cfg) == []:
        out.append("Every channel of the interface is used. One free channel is needed for exact timing.")
    return out


def _free_channels(cfg: HydraConfig) -> list[int]:
    slots, _total = mc_mod.layout(cfg)
    used = {c for s in slots for c in s.channels}
    return [c for c in range(cfg.multichannel.device_channels) if c not in used]


def make(cfg: HydraConfig) -> Plan:
    if found := problems(cfg):
        raise ValueError(found[0])
    slots, total = mc_mod.layout(cfg)
    subs = {b.id for b in _sub_buses(cfg)}
    targets: list[Target] = []
    protected: dict[int, str] = {}
    for s in slots:
        b = s.bus
        if b.id in subs:
            share = 10 ** (speaker.MONO_GAIN_DB / 20)
            for i, side in enumerate(("left", "right")):
                left, right = (share, share) if b.mono else ((1.0, 0.0) if i == 0 else (0.0, 1.0))
                targets.append(Target(f"{b.id}_{side}", f"{b.name} {side}", b.id, side, (s.channels[i],), left, right))
        elif b.transport == "local":
            for i, side in enumerate(("left", "right")):
                protected[s.channels[i]] = f"{b.name} {side}"
    if mc_mod.dba_tap_active(cfg):
        # The rear box makes one signal of left and right, so half of either side reaches it.
        targets.append(Target(REAR, "Rear DBA sub", "", "both", (total - 2, total - 1), 0.5, 0.5))
    free = _free_channels(cfg)
    ref = free[-1]
    phones = [j.channel for j in interfaces.identify(cfg.multichannel.device_id).outputs if j.id.startswith("phones")]
    aux = next((c for c in phones if c in free and c != ref), None)
    anchors = [b for b in _sub_buses(cfg) if not b.mono] or _sub_buses(cfg)
    record = ["Analogue 1", f"PCM {ref + 1}", *(f"PCM {c + 1}" for c in protected), *(f"PCM {c + 1}" for t in targets if t.id != REAR for c in t.channels)]
    if len(record) > cfg.multichannel.device_channels:
        record = record[: cfg.multichannel.device_channels]
    if 2 + len(protected) > len(record):
        raise ValueError("The interface has too few channels to watch every woofer and tweeter.")
    record += ["Off"] * (cfg.multichannel.device_channels - len(record))
    return Plan(targets, anchors[0].id, int(mc_mod.fixed_rate(cfg)), ref, protected, cfg.multichannel.device_id, cfg.multichannel.device_channels, aux, record)


def check_wiring(plan: Plan) -> list[str]:
    """Inside the interface: does every speaker jack really play its own channel?"""
    itf, card = interfaces.identify(plan.device), interfaces.card_number(plan.device)
    state = interfaces._state(card) if itf and card is not None else None
    if itf is None or state is None:
        return ["The interface's settings cannot be read."]
    used = {*plan.protected, *(c for t in plan.targets for c in t.channels)}
    out = []
    for jack in itf.outputs:
        for i, port in enumerate(jack.ports):
            if jack.channel + i not in used:
                continue
            sink = interfaces._source_of_output(state, port)
            want = f"PCM {jack.channel + i + 1}"
            now = sink.get("value", "") if sink else "nothing"
            if now != want:
                out.append(f"{jack.label}, {port}, plays '{now}' instead of its own channel. Set the interface up again on Output & DSP.")
    return out


def rear_low_pass(dba) -> CrossoverFilter:
    """The rear box's own low-pass, in the same words as an output's."""
    return CrossoverFilter(enabled=True, order=int(dba.lowpass_slope) // 6, freq=float(dba.lowpass_hz))


def neutral(cfg: HydraConfig, plan: Plan) -> HydraConfig:
    """The settings the subs are measured with: their own filters and level, no delay, not inverted.
    The low-pass is opened wide, so that one sweep serves any crossover: the real one is worked in
    afterwards. Low cuts and boosts stay as they are. Room EQ is off on every output."""
    c = cfg.model_copy(deep=True)
    c.mimo.enabled = False
    for b in c.outputs:
        b.eq_enabled = False
        if b.id in plan.buses():
            b.delay_ms, b.polarity_inverted = 0.0, False
            b.xo_lowpass = WIDE_LOW_PASS.model_copy()
            b.speaker_eq.left_delay_ms = b.speaker_eq.right_delay_ms = 0.0
    return c


def common_gain_db(config: dict, plan: Plan) -> float:
    """What the setup takes off every output alike so that no EQ boost can clip. It depends on trims and
    EQ, so it is taken out of every measurement."""
    names = ("dsp_headroom", "eq_headroom", "spk_headroom", "balance")
    return sum(float(config["filters"][f]["parameters"]["gain"]) for n in names if (f := f"{plan.anchor}_{n}") in config["filters"])


def _mimo_config(cfg: HydraConfig, plan: Plan) -> dict:
    """What streamed music gets with the MIMO-EQ filters, without Room EQ."""
    c = cfg.model_copy(deep=True)
    c.mimo.enabled, c.mimo.room_eq = True, {}
    for b in c.outputs:
        b.eq_enabled = False
    if why := mimo_play.problem(c):
        raise ValueError(why)
    return mc_mod.build_multichannel_camilladsp_config(c, "input_a", capture_rate=plan.rate)


def test_config(cfg: HydraConfig, plan: Plan, as_set: bool = False, mimo: bool = False) -> dict:
    """CamillaDSP config of the test setup: raw samples on stdin, one input channel per sub.

    ``as_set``: with the delays and polarity in use (for a check sweep), else ``neutral``. ``mimo``: with the
    MIMO-EQ filters exactly as music gets them; then the first two sub channels carry a left and a right
    signal for all subs together.
    """
    c = neutral(cfg, plan)
    if as_set:
        for b in c.outputs:
            now = next(o for o in cfg.outputs if o.id == b.id)
            if b.id in plan.buses():
                b.delay_ms, b.polarity_inverted = now.delay_ms, now.polarity_inverted
                b.speaker_eq, b.xo_lowpass = now.speaker_eq.model_copy(deep=True), now.xo_lowpass.model_copy()
    built = _mimo_config(cfg, plan) if mimo else mc_mod.build_multichannel_camilladsp_config(c, "input_a", capture_rate=plan.rate)
    total = built["devices"]["playback"]["channels"]
    mapping = [{"dest": plan.ref_channel, "sources": [{"channel": 0, "gain": 0.0, "inverted": False}]}]
    if plan.aux_channel is not None:
        mapping.append({"dest": plan.aux_channel, "sources": [{"channel": 1, "gain": 0.0, "inverted": False}]})
    wide = total
    if mimo:
        wide, subs = built["mixers"][mc_mod.MIXER]["channels"]["out"], {ch for t in plan.targets for ch in t.channels}
        for m in built["mixers"][mc_mod.MIXER]["mapping"]:
            if m["dest"] in subs or m["dest"] >= total:  # never a main speaker
                mapping.append({"dest": m["dest"], "sources": [{**s, "channel": 2 + s["channel"]} for s in m["sources"]]})
    else:
        for t in plan.targets:
            mapping += [{"dest": ch, "sources": [{"channel": plan.input_of(t.id), "gain": 0.0, "inverted": False}]} for ch in t.channels]
    if {m["dest"] for m in mapping} & set(plan.protected):
        raise ValueError("The test setup would reach a main speaker.")
    built["mixers"][mc_mod.MIXER] = {"channels": {"in": plan.inputs, "out": wide}, "mapping": mapping}
    for name in _DROP:
        built["filters"].pop(name, None)
    steps = []
    for step in built["pipeline"]:
        if step["type"] == "Filter":
            names = [n for n in step["names"] if n not in _DROP]
            if not names:
                continue
            step = {**step, "names": names}
        steps.append(step)
    built["filters"]["measure_ceiling"] = {"type": "Limiter", "parameters": {"soft_clip": False, "clip_limit": round(min(CEILING_DB, max_drive_db(cfg) + 2), 2)}}
    steps.append({"type": "Filter", "channels": [ch for t in plan.targets for ch in t.channels], "names": ["measure_ceiling"]})
    built["pipeline"] = steps
    devices = built["devices"]
    built["devices"] = {
        "samplerate": plan.rate,
        "chunksize": devices["chunksize"],
        "enable_rate_adjust": False,
        "capture": {"type": "Stdin", "channels": plan.inputs, "format": "S32_LE"},
        "playback": devices["playback"],
    }
    return built
