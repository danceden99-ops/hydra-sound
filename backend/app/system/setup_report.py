"""How this box is set up, for the downloaded log.

Web access, USB DAC, line input and LFE, the rear limiter, the interface watcher, the
equipment-room monitor, DSP profiles, MIMO-EQ, multichannel outputs, REW Sweeps, Subwoofer
Tuning, floor plan, AVR/IR/Home Assistant, and the AES67 timing of this box and its
followers. Read-only: nothing here touches the audio, and no secrets/tokens are printed.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from app.audio import dac_watch, equipment, interface_watch, interfaces, mimo_play
from app.audio.dba_pipeline import rear_full_level_percent
from app.audio.hotplug import active_output
from app.config import HydraConfig
from app.network import lan_guard
from app.system.cooling import COOLING
from app.system.rear_stats import REAR_STATS


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _access(cfg: HydraConfig) -> list[str]:
    own = ", ".join(dict.fromkeys(str(n) for n in lan_guard.local_networks())) or "unknown"
    return [f"web access: own networks {own}; also allowed: {cfg.network.extra_networks or 'none'}"]


def _line_input(cfg: HydraConfig, renderers: Mapping) -> list[str]:
    uc = cfg.renderers.usb_input
    adapter = renderers.get("usb_input")
    if adapter is None or not adapter.is_enabled(cfg):
        return ["line input: off"]
    if getattr(adapter, "active_routing", False):
        state = (
            f"playing ({adapter.active_mode}, {adapter.active_input_type}, {adapter.active_capture_device}, "
            f"{adapter.active_capture_rate} Hz)"
        )
    else:
        state = "on, not playing"
    device = getattr(adapter, "active_capture_device", "") or (
        cfg.multichannel.device_id if cfg.multichannel.enabled else cfg.audio.device_id
    )
    jack = interfaces.input_jack(device, uc.input_port) if uc.input_port else None
    out = [f"line input: {state}; port {uc.input_port or 'not chosen'}{' (has an LFE channel)' if jack and jack.lfe else ''}"]
    if cfg.multichannel.enabled:
        subs = [f"{b.name} (low-pass {b.lfe_lowpass_hz:.0f} Hz)" for b in cfg.outputs if b.lfe]
        out.append(f"  outputs that play the LFE: {', '.join(subs) if subs else 'none'}")
    return out


def _rear_limiter(cfg: HydraConfig) -> list[str]:
    dba = cfg.dba
    if not (dba.enabled or cfg.system.node_role == "slave_dba"):
        return []
    limiter = f"on at {dba.rear_limiter_db:.1f} dB" if dba.rear_limiter_enabled else "off"
    muted = "; rear sound MUTED" if dba.rear_muted else ""
    line = f"DBA rear limiter: {limiter}; trim {dba.absorption_trim_db:+.1f} dB{muted}"
    full = rear_full_level_percent(dba, cfg.volume.curve)
    return [f"{line}, so a full-scale bass tone reaches full scale from Master volume {full}%"]


def _monitor(cfg: HydraConfig) -> list[str]:
    if not equipment.active(cfg):
        return ["16i16 monitor: off"]
    view = equipment.MONITOR.view()
    mon = cfg.equipment_monitor
    state = "not checked yet" if view["ok"] is None else "ready" if view["ok"] else " ".join(view["problems"])
    restored = f"{view['restores']} (last {view['last_restore']})" if view["restores"] else "none"
    auto = "on" if mon.auto_restore else "off"
    detail = f"  every {mon.interval_s} s at {mon.sample_rate} Hz, auto restore {auto}; restored since start: {restored}"
    return [f"16i16 monitor: {state}", detail, f"  saved levels: {equipment.levels_line(mon.levels) or 'none'}"]


def _interface(cfg: HydraConfig) -> list[str]:
    """The interface this box plays through (Multichannel)."""
    unit = interface_watch.watched(cfg)
    if unit is None:
        return []
    view = interface_watch.WATCH.view(cfg)
    state = "not checked yet" if view["ok"] is None else "ready" if view["ok"] else " ".join(view["problems"])
    restored = f"{view['restores']} (last {view['last_restore']})" if view["restores"] else "none"
    auto = "on" if view["auto_restore"] else "off"
    return [f"{unit[0].name} settings: {state}", f"  every {cfg.interface_watch.interval_s} s, put wrong settings back {auto}; put back since start: {restored}; saved levels: {view['levels'] or 'none'}"]


def _dac(cfg: HydraConfig) -> list[str]:
    info = dac_watch.state(active_output(cfg).device_id)
    return [f"USB DAC: {dac_watch.describe(info)}"] if info is not None else []


def _profiles(cfg: HydraConfig) -> list[str]:
    pr = cfg.profiles
    if not pr.enabled:
        return ["DSP profiles: off"]
    by_id = {p.id: p for p in pr.profiles}
    active = by_id.get(pr.active_id)
    active_name = f"{active.name} ({active.id})" if active else pr.active_id
    input_map = ", ".join(f"{k}->{v}" for k, v in pr.input_map.items()) or "none"
    out = [
        (
            f"DSP profiles: on; active={active_name}; default={pr.default_id}; "
            f"own_volume={pr.own_volume if pr.own_volume is not None else 'none'}; input_map=[{input_map}]"
        )
    ]
    for p in pr.profiles:
        fixed = f"{p.fixed_volume}%" if p.fixed_volume is not None else "off"
        rear = "on" if p.dba_rear_enabled else "off"
        own = "yes" if p.own_subs else "no"
        cap = "captured" if p.captured else "uncaptured"
        out.append(
            f"  profile {p.name} ({p.id}): latency={p.latency_mode} | fixed_vol={fixed} | "
            f"rear={rear} | own_subs={own} | {cap}"
        )
    return out


def _mimo(cfg: HydraConfig) -> list[str]:
    m = cfg.mimo
    if not m.enabled and not m.filters:
        return ["MIMO-EQ: off (no filters)"]
    playing = mimo_play.active(cfg, "input_a") is not None
    why = "" if playing else (mimo_play.problem(cfg) if m.filters else "no filters")
    state = "playing" if playing else (f"on, not playing ({why})" if m.enabled else "off")
    presets = {p.id: p.name for p in cfg.eq_presets}
    out = [
        (
            f"MIMO-EQ: {state}; filters={len(m.filters)}; lead={m.lead_ms:.1f} ms; "
            f"rate={m.sample_rate} Hz; made_at={m.made_at or '-'}"
        )
    ]
    if m.room_eq:
        items = ", ".join(
            f"{k}={'off' if v == 'off' else presets.get(v, v)}" for k, v in sorted(m.room_eq.items())
        )
        out.append(f"  Room EQ while MIMO-EQ plays: {items}")
    return out


def _filter_txt(flt) -> str:
    if not flt or not flt.enabled:
        return "off"
    slope = flt.order * 6
    kind = "LR" if flt.kind == "LinkwitzRiley" else "BW"
    return f"{kind}{slope}@{flt.freq:.0f}Hz"


def _preset_detail(preset) -> str:
    if preset is None:
        return "off"
    if preset.source_type == "rephase_fir":
        taps = f"{preset.impulse_taps} taps" if preset.impulse_taps else "FIR"
        rate = f"@{preset.impulse_sample_rate}Hz" if preset.impulse_sample_rate else ""
        files = ", ".join(x for x in (preset.left_impulse_source, preset.right_impulse_source) if x)
        extra = f", files=[{files}]" if files else ""
        return f"{preset.name} [FIR {taps}{rate}{extra}]"
    return f"{preset.name} [{preset.source_type}, {len(preset.bands)} bands]"


def _volume(cfg: HydraConfig) -> list[str]:
    v = cfg.volume
    return [
        (
            f"volume: mode={v.mode} | current={v.current_volume}% | max={v.max_volume}% | "
            f"power_on={v.power_on_volume}% | muted={'yes' if v.muted else 'no'} | curve={v.curve}"
        )
    ]


def _multichannel(cfg: HydraConfig) -> list[str]:
    mc = cfg.multichannel
    presets = {p.id: p for p in cfg.eq_presets}
    if not mc.enabled:
        b = cfg.outputs[0] if cfg.outputs else None
        if b is None:
            return ["outputs: none"]
        eq = _preset_detail(presets.get(b.eq_preset_id)) if (b.eq_enabled and b.eq_preset_id) else "off"
        return [f"multichannel: off; main={b.name} | mono={'on' if b.mono else 'off'} | room_eq={eq}"]
    out = [
        (
            f"multichannel: on; device={mc.device_id or '-'} | channels={mc.device_channels} | "
            f"format={mc.output_format} | clock={mc.clock_source} (input_a={mc.input_a_rate} Hz)"
        )
    ]
    matrix = ", ".join(f"{k}->[{','.join(v)}]" for k, v in mc.matrix.items()) or "none"
    out.append(f"  routing matrix: {matrix}")
    for b in cfg.outputs:
        ch = f"aes67:{b.aes67_multicast_group or '-'}" if b.transport == "aes67" else f"ch {b.channel_offset + 1}-{b.channel_offset + 2}"
        eq = _preset_detail(presets.get(b.eq_preset_id)) if (b.eq_enabled and b.eq_preset_id) else "off"
        seq = b.speaker_eq
        lc = _filter_txt(seq.low_cut) if seq.enabled else "off"
        req = ", req_low_cut" if seq.require_low_cut else ""
        seq_txt = f"on({len(seq.bands)} bands, lc={lc}{req})" if seq.enabled else (f"off({req.lstrip(', ')})" if req else "off")
        hp, lp = _filter_txt(b.xo_highpass), _filter_txt(b.xo_lowpass)
        out.append(
            f"  output {b.name} ({b.id}): {ch} | role={b.crossover_role} | hp={hp} lp={lp} | "
            f"{'MUTED' if b.muted else 'unmuted'} | trim={b.trim_db:+.1f} dB | delay={b.delay_ms:.2f} ms | "
            f"mono={'on' if b.mono else 'off'} | inv={'yes' if b.polarity_inverted else 'no'} | "
            f"speaker_eq={seq_txt} | room_eq={eq}"
        )
    return out


def _rew_and_room(folder: Path | None, rew_link_state: dict | None) -> list[str]:
    out: list[str] = []
    if rew_link_state is not None:
        on = "on" if rew_link_state.get("enabled") else "off"
        state = rew_link_state.get("state") or "-"
        url = rew_link_state.get("url") or "-"
        n = len(rew_link_state.get("sweeps") or [])
        err = f"; error={rew_link_state['error']}" if rew_link_state.get("error") else ""
        out.append(f"REW Sweeps: {on}; state={state}; url={url}; sweeps={n}{err}")
    elif folder is not None:
        raw = _read_json(folder / "rew_link.json")
        if raw:
            on = "on" if raw.get("enabled") else "off"
            out.append(f"REW Sweeps: {on}; url={raw.get('url') or '-'}; saved_sweeps={len(raw.get('sweeps') or [])}")
        else:
            out.append("REW Sweeps: off (not configured)")
    if folder is not None:
        rp = _read_json(folder / "room_plan.json")
        if rp:
            out.append(f"floor plan: loaded ({rp.get('name') or 'unnamed'}, rev={rp.get('revision', '-')})")
        else:
            out.append("floor plan: none")
    return out


def _live_focusrite_controls() -> list[str]:
    """Best-effort snapshot of live Focusrite 48V phantom power and gain/output levels."""
    import re
    import shutil
    import subprocess

    if not shutil.which("amixer"):
        return []
    from app.audio.focusrite import detect_focusrite_devices

    out: list[str] = []
    for fd in detect_focusrite_devices():
        dev = str(fd.get("alsa_device") or "")
        m = re.search(r"hw:(\d+)", dev)
        if not m:
            continue
        card = m.group(1)
        res = subprocess.run(
            ["amixer", "-c", card, "contents"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if res.returncode != 0:
            continue
        hits: list[str] = []
        name = ""
        for line in res.stdout.splitlines():
            s = line.strip()
            nm = re.search(r"name='([^']+)'", s)
            if nm:
                name = nm.group(1)
                continue
            if s.startswith(": values=") and any(
                k in name for k in ("Phantom Power", "Gain", "Playback Volume")
            ):
                val = s.split("=", 1)[1]
                hits.append(f"{name}={val}")
        if hits:
            out.append(f"Focusrite live controls ({fd.get('model')} / {dev}): " + ", ".join(hits[:24]))
    return out


def _sub_tuning(folder: Path | None, measure_info: dict | None) -> list[str]:
    if measure_info is not None:
        done = [p["id"] for p in (measure_info.get("positions") or []) if p.get("done")]
        applied = "yes" if measure_info.get("applied") else "no"
        stale = " (STALE)" if measure_info.get("stale") else ""
        chk = measure_info.get("check")
        chk_txt = (
            f"left {chk['left']['difference_db']} dB / right {chk['right']['difference_db']} dB"
            if isinstance(chk, dict) and "left" in chk and "right" in chk
            else "none"
        )
        lines = [
            (
                f"Subwoofer Tuning: stage={measure_info.get('stage', '-')}; "
                f"positions=[{', '.join(done) or 'none'}]; applied={applied}{stale}; last_check={chk_txt}"
            )
        ]
        if err := measure_info.get("error"):
            lines.append(f"  last error/stop: {err}")
        bad_sweeps = []
        for p in measure_info.get("positions") or []:
            for q in p.get("sweeps") or []:
                if q.get("good") is False:
                    bad_sweeps.append(f"{p['id']}/{q.get('label')} ({q.get('level_diff_db')} dB, {q.get('delay_diff_ms')} ms)")
        if bad_sweeps:
            lines.append(f"  repeatability warnings: {'; '.join(bad_sweeps)}")
        if old := measure_info.get("mains_old"):
            lines.append(f"  main sweeps out of date: {', '.join(old)}")
        res = measure_info.get("result")
        if isinstance(res, dict):
            tuned = res.get("tuned_to") or {}
            cuts = ", ".join(f"{c.get('freq')}Hz {c.get('gain')}dB Q{c.get('q')}" for c in (res.get("cuts") or [])) or "none"
            lines.append(
                f"  last result: front_hz={tuned.get('front_hz', '-')} lfe_hz={tuned.get('lfe_hz', '-')}; cuts=[{cuts}]"
            )
            for oid, s in (res.get("settings") or {}).items():
                lines.append(
                    f"    {res.get('names', {}).get(oid, oid)}: L={s.get('left_ms')}ms R={s.get('right_ms')}ms "
                    f"trim={s.get('trim_db')}dB inv={s.get('inverted')}"
                )
            for w in (res.get("warnings") or [])[:5]:
                lines.append(f"    warning: {w}")
        mimo = measure_info.get("mimo")
        if isinstance(mimo, dict):
            if prob := mimo.get("problem"):
                lines.append(f"  MIMO-EQ blocked: {prob}")
            blocked = [f"{p['id']} ({p['problem']})" for p in (mimo.get("places") or []) if p.get("done") and p.get("problem")]
            if blocked:
                lines.append(f"  MIMO-EQ places needing attention: {'; '.join(blocked)}")
            mc = mimo.get("check")
            if isinstance(mc, dict) and "left" in mc and "right" in mc:
                lines.append(
                    f"  MIMO-EQ check: {'match' if mc.get('matches') else 'MISMATCH'} "
                    f"(L={mc['left'].get('difference_db')} dB, R={mc['right'].get('difference_db')} dB)"
                )
            mr = mimo.get("result")
            if isinstance(mr, dict):
                now_m, unt = mr.get("now") or {}, mr.get("untested") or {}
                lines.append(
                    f"  MIMO-EQ last score: normal={now_m.get('unevenness', '-')} / tested={unt.get('unevenness', '-')}; "
                    f"at_limit=[{', '.join(mr.get('at_limit') or []) or 'none'}]"
                )
        return lines
    if folder is None:
        return []
    ms = _read_json(folder / "measure_settings.json")
    has_sweeps = (folder / "measure_sweeps.npz").is_file()
    if not ms and not has_sweeps:
        return ["Subwoofer Tuning: no saved session"]
    applied = ms.get("applied")
    applied_txt = f"yes ({applied.get('at', '-')})" if isinstance(applied, dict) else "no"
    chk = ms.get("check")
    chk_txt = (
        f"left {chk['left']['difference_db']} dB / right {chk['right']['difference_db']} dB"
        if isinstance(chk, dict) and "left" in chk and "right" in chk
        else "none"
    )
    cal = ms.get("calibration_name") or "none"
    return [f"Subwoofer Tuning: saved_sweeps={'yes' if has_sweeps else 'no'}; cal={cal}; applied={applied_txt}; last_check={chk_txt}"]


def _lipsync(folder: Path) -> list[str]:
    from app.lipsync import store

    view = store.view(folder)
    if not view["results"]:
        return []
    lines = [f"Lip Sync (phone): {len(view['results'])} measurement(s); {view['setup']}"]
    for r in (view["advice"] or {}).get("rows", []):
        w = r["without_delay"]
        lines.append(f"  {r['player']} | {r['sound']} | {r['rate']}: without any delay {w['average']:+.0f} ms on average ({w['late']:+.0f} to {w['early']:+.0f}, {r['count']} starts; + = sound early)")
    return lines


def _integrations(cfg: HydraConfig) -> list[str]:
    avr = cfg.avr
    base = avr.baseline if isinstance(avr.baseline, dict) else None
    avr_base = f"baseline={base.get('captured_at') or 'saved'} (lipsync {base.get('lipsync_ms', '?')} ms)" if base else "no baseline"
    last = avr.last_read if isinstance(avr.last_read, dict) else None
    avr_last = (
        f"; last_read={last.get('captured_at') or 'saved'} "
        f"(pat={last.get('active_pattern') or last.get('pattern') or '?'}, "
        f"lipsync={last.get('lipsync_ms', '?')} ms {last.get('lipsync_mode') or ''})"
        if last
        else ""
    )
    avr_line = f"AVR helper: {avr.brand} | ip={avr.ip or '-'} | pattern={avr.pattern} | {avr_base}{avr_last}"
    ir = cfg.ir
    ir_line = f"IR remote: {ir.mode}" + (f" (gpio_pin={ir.gpio_pin})" if ir.mode == "gpio" else "")
    ha = cfg.home_assistant
    ha_line = (
        f"Home Assistant: on | url={ha.url or '-'} | prefix={ha.entity_prefix} | interval={ha.push_interval_s}s"
        if ha.enabled
        else "Home Assistant: off"
    )
    return [avr_line, ir_line, ha_line]


def _version_skew(cfg: HydraConfig, version_info: Mapping[str, object] | None) -> list[str]:
    if cfg.cluster.role != "leader" or not version_info:
        return []
    mine = str(version_info.get("git_tag") or version_info.get("app_version") or "").strip()
    if not mine:
        return []
    mismatches = []
    for f in cfg.cluster.known_followers:
        fv = str(f.git_tag or f.app_version or "").strip()
        if f.status == "online" and fv and fv != mine:
            mismatches.append(f"{f.name or f.ip}={fv}")
    if mismatches:
        return [f"WARNING: version mismatch (Leader={mine}; {', '.join(mismatches)})"]
    return [f"cluster versions: all online units match ({mine})"]


def _recent_warnings(warnings: list[str] | None) -> list[str]:
    if not warnings:
        return []
    return [f"recent warnings/errors (last {len(warnings)}, newest first):", *(f"  {w}" for w in reversed(warnings))]


def _recent_actions(actions: list[str] | None) -> list[str]:
    if not actions:
        return ["recent GUI actions: none since start"]
    return [f"recent GUI actions (last {len(actions)}, newest first):", *(f"  {a}" for a in reversed(actions))]


def _rate_agreement(cfg: HydraConfig) -> list[str]:
    """Compare sample rates across Master multichannel, line input, DBA AES67, and equipment monitor."""
    rates: dict[str, int] = {}
    if cfg.multichannel.enabled:
        rates["multichannel"] = int(cfg.multichannel.input_a_rate)
    if cfg.renderers.usb_input.enabled and cfg.renderers.usb_input.sample_rate:
        rates["line_input"] = int(cfg.renderers.usb_input.sample_rate)
    if cfg.dba.enabled and cfg.dba.aes67_sample_rate:
        rates["dba_aes67"] = int(cfg.dba.aes67_sample_rate)
    if cfg.equipment_monitor.enabled and cfg.equipment_monitor.sample_rate:
        rates["eq_monitor"] = int(cfg.equipment_monitor.sample_rate)
    if not rates:
        return []
    distinct = sorted(set(rates.values()))
    summary = ", ".join(f"{k}={v}Hz" for k, v in rates.items())
    if len(distinct) > 1:
        return [f"WARNING: sample-rate mismatch across setup ({summary})"]
    return [f"sample-rate agreement: all match ({summary})"]


def _camilla_live() -> list[str]:
    """Compact live CamillaDSP state snapshot if reachable on localhost."""
    import urllib.request

    for port in (1234,):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}", timeout=0.4):
                break
        except Exception:
            pass
    try:
        from app.audio.camilladsp import query_camilladsp_state

        st = query_camilladsp_state()
        if isinstance(st, dict) and st:
            return ["CamillaDSP live: " + ", ".join(f"{k}={v}" for k, v in list(st.items())[:10])]
    except Exception:
        pass
    return []


def _system_health_checks(cfg: HydraConfig | None = None) -> list[str]:
    """Best-effort Linux service states, throttling, USB resets, and link/multicast sanity."""
    import shutil
    import subprocess

    from app.network.ptp import wanted_role

    out: list[str] = []
    if shutil.which("systemctl"):
        svcs = ("hydrasound", "fcp-server", "ptp4l", "phc2sys", "bluealsa")
        states = []
        for s in svcs:
            try:
                r = subprocess.run(["systemctl", "is-active", s], capture_output=True, text=True, timeout=1, check=False)
                st = (r.stdout or r.stderr or "unknown").strip().splitlines()[0]
                if st not in ("inactive", "unknown"):
                    states.append(f"{s}={st}")
            except Exception:
                pass
        if states:
            out.append("services: " + ", ".join(states))
        # On the PTP master NTP is meant to run: PTP takes its time from the system clock there.
        if cfg is not None and cfg.ptp.enabled and wanted_role(cfg) != "master":
            ntp_on = []
            for s in ("systemd-timesyncd", "chronyd", "ntpd"):
                try:
                    r = subprocess.run(["systemctl", "is-active", s], capture_output=True, text=True, timeout=1, check=False)
                    if (r.stdout or "").strip() == "active":
                        ntp_on.append(s)
                except Exception:
                    pass
            if ntp_on:
                out.append(f"WARNING: NTP also steering clock alongside PTP: {', '.join(ntp_on)}")
    try:
        from app.system.diagnostics import get_throttled

        th = get_throttled()
        if th.get("available"):
            flags = [k for k, v in th.items() if v is True and k.endswith(("_now", "_occurred"))]
            out.append(f"throttling and power: {', '.join(flags) or 'none since power-on'} ({th['raw']})")
    except Exception:
        pass
    if shutil.which("dmesg"):
        try:
            r = subprocess.run(["dmesg", "--ctime"], capture_output=True, text=True, timeout=2, check=False)
            if r.returncode == 0:
                hits = [
                    ln.strip()
                    for ln in r.stdout.splitlines()
                    if any(k in ln.lower() for k in ("usb disconnect", "reset high-speed", "reset super-speed", "under-voltage", "out of memory", "oom-kill"))
                ][-5:]
                if hits:
                    out.append(f"kernel alerts (last {len(hits)}):")
                    out += [f"  {h[:160]}" for h in hits]
        except Exception:
            pass
    if shutil.which("ip"):
        try:
            r = subprocess.run(["ip", "-brief", "addr"], capture_output=True, text=True, timeout=1, check=False)
            if r.returncode == 0:
                ifaces = [ln.strip() for ln in r.stdout.splitlines() if not ln.startswith("lo")]
                if ifaces:
                    out.append("net links: " + " | ".join(ifaces[:6]))
            rm = subprocess.run(["ip", "route", "show", "224.0.0.0/4"], capture_output=True, text=True, timeout=1, check=False)
            if rm.returncode == 0 and rm.stdout.strip():
                out.append("multicast route: " + rm.stdout.strip().splitlines()[0])
            else:
                out.append("multicast route: none explicit for 224.0.0.0/4")
        except Exception:
            pass
    return out


def _audio_path_warnings(warnings: list[str] | None) -> list[str]:
    if not warnings:
        return []
    return [f"Audio Path warnings ({len(warnings)}):", *(f"  {w}" for w in warnings[:10])]


def _log_marks(marks: list[str] | None) -> list[str]:
    if not marks:
        return []
    return [f"recent MARK lines (last {len(marks)}, newest first):", *(f"  {m}" for m in reversed(marks))]


def _config_diffs(diffs: list[str] | None) -> list[str]:
    if not diffs:
        return []
    return [f"recent config diffs (last {len(diffs)}, newest first):", *(f"  {d}" for d in reversed(diffs))]


def _follower_health(health: list[tuple[str, str]] | None) -> list[str]:
    if not health:
        return []
    return [f"follower/slave health {label}: {summary}" for label, summary in health]


def _follower_logs(follower_logs: list[tuple[str, list[str] | str]] | None) -> list[str]:
    if not follower_logs:
        return []
    out: list[str] = []
    for label, entry in follower_logs:
        if isinstance(entry, list):
            out.append(f"follower/slave log {label} (last {len(entry)} lines):")
            out += [f"  {ln}" for ln in entry]
        else:
            out.append(f"follower/slave log {label}: {entry}")
    return out


def _timing(renderers: Mapping, follower_timings: list[tuple[str, str]]) -> list[str]:
    out = []
    adapter = renderers.get("aes67")
    if adapter is not None and (text := adapter.timing_text()):
        out.append(f"AES67 timing, this box: {text}")
    out += [f"AES67 timing, follower {name}: {text}" for name, text in follower_timings]
    return out or ["AES67 timing: nothing is playing a measured stream right now"]


def setup_lines(
    cfg: HydraConfig,
    *,
    renderers: Mapping,
    follower_timings: list[tuple[str, str]] | None = None,
    follower_logs: list[tuple[str, list[str] | str]] | None = None,
    follower_health: list[tuple[str, str]] | None = None,
    folder: Path | None = None,
    rew_link_state: dict | None = None,
    measure_info: dict | None = None,
    recent_actions: list[str] | None = None,
    recent_warnings: list[str] | None = None,
    log_marks: list[str] | None = None,
    config_diffs: list[str] | None = None,
    path_warnings: list[str] | None = None,
    version_info: Mapping[str, object] | None = None,
) -> list[str]:
    """Lines for the log header, each starting with ``# ``."""
    body: list[str] = []
    for name, fn in (
        ("cluster versions", lambda: _version_skew(cfg, version_info)),
        ("sample rates", lambda: _rate_agreement(cfg)),
        ("log marks", lambda: _log_marks(log_marks)),
        ("recent warnings", lambda: _recent_warnings(recent_warnings)),
        ("Audio Path warnings", lambda: _audio_path_warnings(path_warnings)),
        ("web access", lambda: _access(cfg)),
        ("USB DAC", lambda: _dac(cfg)),
        ("volume", lambda: _volume(cfg)),
        ("CamillaDSP live", lambda: _camilla_live()),
        ("line input", lambda: _line_input(cfg, renderers)),
        ("DSP profiles", lambda: _profiles(cfg)),
        ("MIMO-EQ", lambda: _mimo(cfg)),
        ("multichannel", lambda: _multichannel(cfg)),
        ("rear limiter", lambda: _rear_limiter(cfg)),
        ("interface settings", lambda: _interface(cfg)),
        ("16i16 monitor", lambda: _monitor(cfg)),
        ("Focusrite live controls", lambda: _live_focusrite_controls()),
        ("REW & floor plan", lambda: _rew_and_room(folder, rew_link_state)),
        ("Subwoofer Tuning", lambda: _sub_tuning(folder, measure_info)),
        ("Lip Sync", lambda: _lipsync(folder) if folder is not None else []),
        ("integrations", lambda: _integrations(cfg)),
        ("system health", lambda: _system_health_checks(cfg)),
        ("cooling", lambda: COOLING.summary()),
        ("rear stats", lambda: REAR_STATS.summary()),
        ("AES67 timing", lambda: _timing(renderers, follower_timings or [])),
        ("follower/slave health", lambda: _follower_health(follower_health)),
        ("follower/slave logs", lambda: _follower_logs(follower_logs)),
        ("recent config diffs", lambda: _config_diffs(config_diffs)),
        ("recent GUI actions", lambda: _recent_actions(recent_actions)),
    ):
        try:
            body += fn()
        except Exception as exc:  # a diagnostics bug must never break the log download
            body.append(f"({name} unavailable: {exc})")
    return ["# ===== Setup =====", *(f"#   {ln}" for ln in body), "# ================="]
