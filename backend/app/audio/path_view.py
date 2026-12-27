"""What plays where, in words: the picture on Configure -> Audio Path.

``describe`` turns the saved settings (or a draft of them, or another DSP profile) into the path
from each input to each speaker: output, jack, cable, filters, level. It reads the settings and the
interface's own routing and changes neither.

A wiring list (a saved layout with ``main_box``) adds what Hydra cannot know: the cable numbers and
the speaker on each jack. Where the list and the settings do not agree, ``warnings`` says so.
"""

from __future__ import annotations

import re

from app.audio import focusrite, interfaces, mimo_play, multichannel, profiles
from app.audio.interfaces import CATALOG, Interface, Jack
from app.config import CrossoverFilter, HydraConfig, OutputBusConfig
from app.features import feature_available
from app.layouts import Layout

# The sockets of a jack on the drawn panels (app/layouts/devices.json).
JACK_PORTS = {"line_1_2": ("o1", "o2"), "line_3_4": ("o3", "o4"), "spdif": ("so",), "adat_out_1_2": ("optout",)}
PANEL_PREFIX = "scarlett-"  # interface id "16i16-4g" is panel "scarlett-16i16-4g"
# Words that do not tell one speaker from another.
_COMMON = {"sub", "subs", "subwoofer", "subwoofers", "speaker", "speakers", "left", "right", "front", "rear", "main", "bus", "and"}


# ------------------------------------------------------------------ is the page of use here?


def visibility(cfg: HydraConfig, always: bool) -> dict:
    """Whether Audio Path is offered: ``{"shown", "always", "reason"}``."""
    if not feature_available(cfg, "audio_setup"):
        return {"shown": False, "always": False, "reason": "Not available in this install profile."}
    if cfg.multichannel.enabled:
        return {"shown": True, "always": always, "reason": "Multichannel is on."}
    itf = _connected_multi_output()
    if itf is not None:
        return {"shown": True, "always": always, "reason": f"{itf.name} is connected."}
    return {
        "shown": always,
        "always": always,
        "reason": "Shown when an interface with several outputs is connected, or Multichannel is on. To open it anyway: Configure \u2192 Output & DSP \u2192 Multichannel.",
    }


def _connected_multi_output() -> Interface | None:
    try:
        cards = [n for n, _name in focusrite._list_alsa_cards()]
    except Exception:
        return None
    for n in cards:
        itf = interfaces.identify(f"hw:{n},0")
        if itf is not None and len(itf.outputs) > 1:
            return itf
    return None


# ------------------------------------------------------------------ words


def _num(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _db(value: float) -> str:
    return f"{'+' if value > 0 else ''}{_num(value)} dB"


def _cut(f: CrossoverFilter, name: str) -> str:
    return f"{name} {_num(f.freq)} Hz, {6 * f.order} dB/oct"


def _crossover(bus: OutputBusConfig, lfe: bool) -> str:
    if bus.crossover_role == "none":
        return "None"
    parts = [_cut(bus.xo_highpass, "High-pass")] if bus.xo_highpass.enabled else []
    if lfe:
        parts.append(f"Low-pass {_num(bus.lfe_lowpass_hz)} Hz, 24 dB/oct (for the LFE)")
    elif bus.xo_lowpass.enabled:
        parts.append(_cut(bus.xo_lowpass, "Low-pass"))
    return ". ".join(parts) or "None"


def _speaker_eq(bus: OutputBusConfig) -> str:
    eq = bus.speaker_eq
    if not eq.enabled:
        return "None"
    parts = [_cut(eq.low_cut, "Low cut")] if eq.low_cut.enabled else []
    for b in eq.bands:
        if not b.enabled:
            continue
        side = "" if b.channel == "both" else f" ({b.channel})"
        gain = {"Lowpass": " low-pass", "Highpass": " high-pass"}.get(b.type, f" {_db(b.gain)}")
        parts.append(f"{_num(b.freq)} Hz{gain}{side}{' (room cut)' if b.room_cut else ''}")
    return ". ".join(parts) or "None"


def _room_eq(cfg: HydraConfig, bus: OutputBusConfig) -> str:
    preset = multichannel.bus_preset(cfg, bus)
    if preset is None:
        return "None"
    return preset.name + (" (FIR)" if preset.left_impulse_path or preset.right_impulse_path else "")


def _level(bus: OutputBusConfig, multi: bool) -> str:
    parts = [_db(bus.trim_db) if multi else "0 dB"]
    parts.append(f"{_num(bus.delay_ms)} ms delay" if multi and bus.delay_ms else "no delay")
    eq = bus.speaker_eq
    if eq.enabled:
        parts += [f"{side} {_num(ms)} ms later" for side, ms in (("left", eq.left_delay_ms), ("right", eq.right_delay_ms)) if ms]
    if multi and bus.polarity_inverted:
        parts.append("inverted")
    return ", ".join(parts)


def _join(items: list[str]) -> str:
    items = list(dict.fromkeys(items))
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1] if items else ""


# ------------------------------------------------------------------ jacks


def known_interface(device_id: str, device_name: str) -> Interface | None:
    """The catalog entry, also while the interface is unplugged (then found by its saved name)."""
    itf = interfaces.identify(device_id)
    if itf is not None:
        return itf
    if interfaces.card_number(device_id) is not None and interfaces.PROC_ASOUND.joinpath(f"card{interfaces.card_number(device_id)}").exists():
        return None  # another device is there now
    saved = re.sub(r"[^a-z0-9]", "", device_name.lower())
    return next((i for i in CATALOG if re.sub(r"[^a-z0-9]", "", i.name.lower()) in saved), None)


def _sockets(itf: Interface, device_id: str) -> tuple[dict[tuple[str, int], int], bool]:
    """Which USB channel (from 0) each output socket plays now: ``{(jack id, side): channel}``.
    A socket that plays no Hydra channel is left out. The flag says whether the routing was read."""
    usual = {(j.id, i): j.channel + i for j in itf.outputs for i in range(2)}
    card = interfaces.card_number(device_id)
    state = interfaces._state(card) if itf.routable and card is not None and interfaces.identify(device_id) else None
    if state is None:
        return usual, False
    out: dict[tuple[str, int], int] = {}
    for j in itf.outputs:
        for i, port in enumerate(j.ports):
            sink = interfaces._source_of_output(state, port)
            if sink is None:
                out[(j.id, i)] = j.channel + i
            elif m := re.match(r"^PCM (\d+)$", sink.get("value", "")):
                out[(j.id, i)] = int(m.group(1)) - 1
    return out, True


def _find_jacks(itf: Interface, sockets: dict[tuple[str, int], int], first: int) -> tuple[list[Jack], str]:
    """The jacks that play this pair of channels, and what is odd about it, or ""."""
    straight = [j for j in itf.outputs if sockets.get((j.id, 0)) == first and sockets.get((j.id, 1)) == first + 1]
    home = next((j for j in itf.outputs if j.channel == first), None)
    pair = f"channels {first + 1}\u2013{first + 2}"
    if straight:
        if home is not None and home not in straight:
            return straight, f"the interface sends {pair} to {_join([j.label for j in straight])}, not to {home.label}"
        return straight, ""
    touched = [j for j in itf.outputs if any(sockets.get((j.id, i)) in (first, first + 1) for i in range(2))]
    if touched:
        swapped = [j for j in touched if sockets.get((j.id, 0)) == first + 1 and sockets.get((j.id, 1)) == first]
        if swapped:
            return swapped, f"left and right are swapped inside the interface on {_join([j.label for j in swapped])}"
        return touched, f"the interface sends only part of {pair} to {_join([j.label for j in touched])}"
    return [], f"the interface sends {pair} to no socket"


# ------------------------------------------------------------------ inputs


def _line_jack(cfg: HydraConfig) -> Jack | None:
    line = cfg.renderers.usb_input
    itf = known_interface(line.device_id, line.device_name) if line.input_port else None
    return next((j for j in itf.inputs if j.id == line.input_port), None) if itf else None


def _sources(cfg: HydraConfig) -> list[dict]:
    line, jack = cfg.renderers.usb_input, _line_jack(cfg)
    out = [{"id": "input_a", "name": "Streaming", "detail": "Spotify, Qobuz, AirPlay and the others", "on": True}]
    if cfg.multichannel.enabled or line.enabled or line.device_id:
        detail = jack.label if jack else line.device_name or "No device chosen"
        out.append({"id": "input_b", "name": "Line input", "detail": detail, "on": bool(line.enabled)})
    return out


# ------------------------------------------------------------------ the wiring list


def _words(name: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", name.lower())) - _COMMON


def _check_wiring(wiring: Layout, itf: Interface | None, outputs: list[dict], buses: dict[str, OutputBusConfig]) -> list[dict]:
    """Adds cables and speakers to ``outputs`` (in place). Returns where list and settings differ."""
    box = next((b for b in wiring.boxes if b.id == wiring.main_box), None)
    if box is None:
        return []
    if itf is None or box.device != f"{PANEL_PREFIX}{itf.id}":
        playing = itf.name if itf else "another device"
        return [_warn("warn", f"The wiring list \u201c{wiring.name}\u201d is for a different interface than the one Hydra plays through ({playing}), so the two are not compared.")]
    jacks = {j.id: j for j in itf.outputs}
    on_jack: dict[str, list] = {}
    for s in wiring.speakers:
        if s.output:
            on_jack.setdefault(s.output, []).append(s)
    out: list[dict] = []
    used: set[str] = set()
    for row in outputs:
        ids = row["jack_ids"]
        used.update(ids)
        if row["kind"] != "local" or not ids:
            continue
        ports = {p for j in ids for p in JACK_PORTS.get(j, ())}
        here = [c.number for c in wiring.cables if c.box == wiring.main_box and c.port in ports]
        listed = [s for j in ids for s in on_jack.get(j, [])]
        row["cables"] = here
        row["cables_after"] = [n for n in dict.fromkeys(n for s in listed for n in s.cables) if n not in here]
        where, bus = row["jack"], buses[row["id"]]
        if not listed:
            out.append(_warn("warn", f"\u201c{row['name']}\u201d plays on {where}, but your wiring list has no speaker there.", row["id"]))
            continue
        names = _join([s.name for s in listed])
        row["speaker"] = names
        roles = {s.role for s in listed if s.role}
        role = bus.crossover_role
        tweeter = "tweeter" in roles
        if role != "none" and roles and role not in roles:
            out.append(_warn("bad" if tweeter or role == "tweeter" else "warn", f"\u201c{row['name']}\u201d is set up as a {role} and plays on {where}, but your wiring list has the {names} there.", row["id"]))
        elif role == "none" and tweeter:
            out.append(_warn("bad", f"\u201c{row['name']}\u201d has no crossover and plays on {where}, where your wiring list has the {names}.", row["id"]))
        else:
            mine, theirs = _words(row["name"]), {w for s in listed for w in _words(s.name)}
            others = [s for j, group in on_jack.items() if j not in ids for s in group if _words(s.name) & mine]
            if others and not mine & theirs:
                right = _join([jacks[s.output].label for s in others if s.output in jacks])
                out.append(_warn("warn", f"\u201c{row['name']}\u201d plays on {where}, but your wiring list has the {names} there and the {_join([s.name for s in others])} on {right}.", row["id"]))
    if len(outputs) > 1 or buses["bus1"].crossover_role != "none":
        for jack_id, group in on_jack.items():
            if jack_id not in used and jack_id in jacks:
                out.append(_warn("warn", f"Your wiring list has the {_join([s.name for s in group])} on {jacks[jack_id].label}, but no output plays there."))
    return out


def _warn(level: str, text: str, output: str | None = None) -> dict:
    return {"level": level, "text": text, "output": output}


# ------------------------------------------------------------------ the picture


def _local_output(cfg: HydraConfig, bus: OutputBusConfig, blocked: dict[str, str], lfe_input: bool) -> dict:
    multi = cfg.multichannel.enabled
    line = cfg.renderers.usb_input
    paths = {}
    for inp in multichannel.INPUTS:
        routed = bus.id in multichannel.routed_bus_ids(cfg, inp) if multi else True
        if inp == "input_b" and not line.route_to_output:
            routed = False
        lfe = multi and inp == "input_b" and lfe_input and bus.lfe and bus.crossover_role == "subwoofer"
        if not routed:
            state, reason = "off", "Not connected to this input"
        elif bus.id in blocked:
            state, reason = "protected", f"Silent, to protect the speaker: {blocked[bus.id]}"
        elif multi and bus.muted:
            state, reason = "muted", "Muted"
        else:
            state, reason = "plays", "LFE only" if lfe else "Left + right, mixed to mono" if bus.mono else "Left and right"
        mimo = mimo_play.active(cfg, inp) if state == "plays" and multi else None
        played = mimo_play.with_room_eq(cfg, mimo) if mimo else cfg
        room = _room_eq(played, next((b for b in played.outputs if b.id == bus.id), bus))
        rows = [["Crossover", _crossover(bus, lfe) if multi else "None"], ["Speaker EQ", _speaker_eq(bus)], ["Room EQ", room], ["Level and delay", _level(bus, multi)]]
        if mimo and bus.id in mimo_play.used_outputs(mimo):
            reason, own = "Left and right, each through its own MIMO-EQ filter", mimo_play.bare(bus)
            rows = [["Crossover", "In the MIMO-EQ filters"], ["Speaker EQ", _speaker_eq(own)], rows[2], ["Level and delay", f"{_db(bus.trim_db)}, delay in the MIMO-EQ filters"]]
        elif mimo:
            rows[3][1] += f". {_num(mimo.lead_ms)} ms later for MIMO-EQ"
        paths[inp] = {
            "state": state,
            "plays": reason,
            "rows": [["Plays", reason], *rows],
        }
    return paths


def _rear_output(cfg: HydraConfig) -> dict:
    d = cfg.dba
    problem = multichannel.dba_tap_problem(cfg) if multichannel.dba_tap_wanted(cfg) else ""
    if not d.rear_output_enabled:
        state, plays = "off", "Switched off"
    elif d.rear_muted:
        state, plays = "muted", "Muted"
    elif problem:
        state, plays = "off", f"Silent: {problem}"
    else:
        state, plays = "plays", "Left + right, mixed to mono" if not d.stereo_dba else "Left and right"
    cuts = [b for b in d.peq_bands[:3] if b.enabled]
    filters = [f"Low-pass {_num(d.lowpass_hz)} Hz, {d.lowpass_slope} dB/oct"]
    if d.subsonic_hpf_enabled:
        filters.insert(0, f"Low cut {_num(d.subsonic_hpf_hz)} Hz, 24 dB/oct")
    path = {
        "state": state,
        "plays": plays,
        "rows": [
            ["Plays", plays],
            ["Filters", ". ".join(filters)],
            ["EQ cuts", ". ".join(f"{_num(b.freq)} Hz {_db(min(0.0, b.gain))}" for b in cuts) or "None"],
            ["Level and delay", f"{_db(d.absorption_trim_db)}, {_num(d.rear_delay_ms)} ms delay" + (", inverted" if d.polarity_inverted else "")],
            ["Limiter", f"{_db(d.rear_limiter_db)}" if d.rear_limiter_enabled else "Off"],
        ],
    }
    return {
        "id": "dba_rear",
        "name": "Rear subwoofer",
        "kind": "dba",
        "channels": "Network",
        "jack": f"Rear box {name}" if (name := d.paired_slave_hostname or d.paired_slave_ip) else "No rear box paired",
        "jack_ids": [],
        "speaker": "Rear sub (DBA)",
        "cables": [],
        "cables_after": [],
        "paths": {i: path for i in multichannel.INPUTS},
    }


def describe(cfg: HydraConfig, wiring: Layout | None = None) -> dict:
    """The whole path for ``cfg``. Nothing is saved, sent to a device or played."""
    multi = cfg.multichannel.enabled
    device = cfg.multichannel if multi else cfg.audio
    itf = known_interface(device.device_id, device.device_name)
    several = itf is not None and len(itf.outputs) > 1
    sockets, read = _sockets(itf, device.device_id) if several else ({}, False)
    jack_in = _line_jack(cfg)
    blocked = {s["bus_id"]: s["reason"] for s in multichannel.crossover_safety(cfg)}
    buses = list(cfg.outputs) if multi else [cfg.outputs[0]]
    outputs: list[dict] = []
    warnings: list[dict] = []
    for bus in buses:
        # With Multichannel off the one output carries the whole signal. A name such as "Woofers", left
        # from a crossover set-up, would say otherwise, so it is not shown.
        title = bus.name if multi else "Main output"
        row = {
            "id": bus.id,
            "name": title,
            "kind": bus.transport if multi else "local",
            "channels": "",
            "jack": device.device_name or "No device chosen",
            "jack_ids": [],
            "speaker": title if multi else "Full range",
            "cables": [],
            "cables_after": [],
            "paths": _local_output(cfg, bus, blocked, bool(jack_in and jack_in.lfe)),
        }
        first = bus.channel_offset if multi else 0
        if row["kind"] == "aes67":
            row["channels"] = "Network"
            row["jack"] = f"AES67 to {bus.aes67_multicast_group or 'no address yet'}"
        elif multi or several:
            row["channels"] = f"Channels {first + 1}\u2013{first + 2}"
            if several:
                jacks, odd = _find_jacks(itf, sockets, first)
                row["jack_ids"] = [j.id for j in jacks]
                row["jack"] = _join([j.label for j in jacks]) or "No socket"
                if odd:
                    warnings.append(_warn("warn", f"\u201c{bus.name}\u201d: {odd}.", bus.id))
        outputs.append(row)
    if wiring is not None:
        warnings += _check_wiring(wiring, itf if several else None, outputs, {b.id: b for b in buses})
    if cfg.system.node_role == "master" and cfg.dba.enabled:
        outputs.append(_rear_output(cfg))
    if multi:
        warnings += [_warn("warn", p) for p in multichannel.problems(cfg)]
    return {
        "device": {
            "name": itf.name if itf else device.device_name or "No device chosen",
            "panel": f"{PANEL_PREFIX}{itf.id}" if several else None,
            "routing_read": read,
        },
        "multichannel": multi,
        "sources": _sources(cfg),
        # The input this would play with nothing playing now.
        "source": "input_b" if cfg.renderers.usb_input.enabled else "input_a",
        "outputs": outputs,
        "warnings": warnings,
    }


def for_profile(cfg: HydraConfig, profile_id: str | None, wiring: Layout | None = None) -> dict:
    """``describe`` with the DSP profiles: the active one, or another as it would be after a switch."""
    pc = cfg.profiles
    shown = pc.active_id
    note = ""
    if pc.enabled and profile_id and profile_id != pc.active_id:
        target = pc.get(profile_id)
        if target is None:
            raise KeyError(profile_id)
        cfg, _changes = profiles.switch(cfg, profile_id)
        shown = profile_id
        if not target.captured:
            note = "This profile has not been used yet. It starts with the settings of the profile that is active at that moment."
    out = describe(cfg, wiring)
    if shown != pc.active_id:
        from_line = shown != pc.default_id and shown in pc.input_map.values()
        out["source"] = "input_b" if from_line and len(out["sources"]) > 1 else "input_a"
    out["profiles"] = {
        "enabled": pc.enabled,
        "active": pc.active_id,
        "shown": shown,
        "list": [{"id": p.id, "name": p.name} for p in pc.profiles] if pc.enabled else [],
        "note": note,
    }
    return out
