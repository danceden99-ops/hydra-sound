"""Take over what the user found with REW's Alignment Tool.

The user drags the delay in REW and presses "Aligned sum" there. REW then makes a new measurement whose
notes name A, B and the delay. Hydra reads all three, works out from the sum itself what B got
(``sweep_compare.aligned``) and only goes on when notes and sum agree. Then it shows which delay and polarity
settings that means, and sets them when the user presses Apply. Nothing is written to REW.

B may have to play earlier than now. A speaker cannot, so every other output plays later instead, the rear
sub too: all of them keep their timing to each other.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
from app.audio import rew_link, sweep_compare
from app.audio.dba_optimizer import Impulse
from app.audio.rew_client import REWClient, normalize_rew_base_url
from app.config import HydraConfig
from app.system.safe_file import read_dict, write_safely

logger = logging.getLogger(__name__)

FILE = "rew_align.json"
AGREE_MS = 0.05  # notes against sum
MAX_MS = 60.0
CYCLE_MS = 2.0  # more than this between tweeter and woofer is usually one whole cycle off
SIDES = ("both", "left", "right")


class Refused(Exception):
    pass


def _impulse(payload: dict[str, Any]) -> Impulse:
    """REW's impulse response, all of it: a cut would not fit the sum any more."""
    try:
        data = np.frombuffer(base64.b64decode(payload["data"], validate=True), ">f4").astype(np.float64)
        fs, t0 = float(payload["sampleRate"]), float(payload["startTime"])
    except (KeyError, TypeError, ValueError) as exc:
        raise Refused(f"REW did not give an impulse response ({exc}).") from exc
    if len(data) < 100 or not np.any(data) or not np.all(np.isfinite(data)):
        raise Refused("REW gave an empty impulse response.")
    return Impulse(data, fs, t0)


async def check(link: rew_link.RewLink, uuid: str) -> dict[str, Any]:
    """What B got in this aligned sum, proven by the sum."""
    row = link._rows.get(uuid)
    said = row.get("align") if row else None
    if not said:
        raise Refused("REW does not have this aligned sum open any more.")
    if said["a"] == said["b"]:
        raise Refused("A and B are the same measurement. Choose two sweeps in REW's Alignment Tool.")
    names = {x: [u for u, r in link._rows.items() if r["title"] == said[x] and not r.get("align")][-3:] for x in "ab"}
    for x in "ab":
        if not names[x]:
            raise Refused(f"\u201c{said[x]}\u201d is not open in REW under that name any more. Rename it back, or make the aligned sum again.")
    client = REWClient(normalize_rew_base_url(link.url))
    try:
        total = _impulse(await client.get_impulse_response(uuid))
        irs = {u: _impulse(await client.get_impulse_response(u)) for x in "ab" for u in names[x]}
    except httpx.HTTPError as exc:
        raise Refused("REW did not give the sweeps. Is it still open?") from exc
    best: dict[str, Any] | None = None
    for a in names["a"]:
        for b in names["b"]:
            ra, rb = link._rows[a], link._rows[b]
            lo = max(20.0, 1.2 * max(ra.get("start_hz") or 0, rb.get("start_hz") or 0))
            hi = min(0.85 * min(ra.get("end_hz") or 1e6, rb.get("end_hz") or 1e6), 3000.0, 0.4 * irs[a].fs, 0.4 * irs[b].fs, 0.4 * total.fs)
            try:
                found = await asyncio.to_thread(sweep_compare.aligned, irs[a], irs[b], total, lo, hi)
            except ValueError as exc:
                raise Refused(str(exc)) from exc
            if best is None or found["miss_db"] < best["miss_db"]:
                best = {**found, "a_uuid": a, "b_uuid": b}
    logger.info("REW alignment %r: notes %+.3f ms%s, sum %+.3f ms%s, misfit %.0f dB", row["title"], said["delay_ms"], " inverted" if said["inverted"] else "", best["delay_ms"], " inverted" if best["inverted"] else "", best["miss_db"])
    if not best["close"]:
        raise Refused("Hydra cannot make REW's sum from these two sweeps, so it does not trust the number. Were they renamed, changed or smoothed in REW since? Make the aligned sum again.")
    if abs(abs(best["delay_ms"]) - abs(said["delay_ms"])) > AGREE_MS or best["inverted"] != said["inverted"]:
        raise Refused(f"REW's notes say {_said(said['delay_ms'], said['inverted'])}, but its sum was made with {_said(best['delay_ms'], best['inverted'])}. REW does that now and then when the delay was typed in. Move the slider a little and back, and press Aligned sum again.")
    if abs(best["delay_ms"]) > MAX_MS:
        raise Refused(f"{best['delay_ms']:.1f} ms is more than speakers in one room can need.")
    return {**best, "a": said["a"], "b": said["b"]}


def _said(ms: float, inverted: bool) -> str:
    return f"{ms:.2f} ms{', inverted' if inverted else ''}"


# ------------------------------------------------------------------ what that means for the settings


def plan(cfg: HydraConfig, ids: list[str], side: str, ms: float, flip: bool, profiles: bool = True) -> tuple[HydraConfig, list[str], list[str]]:
    """(new settings, what changes in words, remarks). ``ids``: the outputs that played in sweep B."""
    if not cfg.multichannel.enabled:
        raise Refused("Hydra has one output here, so there is nothing to shift. Set the delay where your speakers are split.")
    new = cfg.model_copy(deep=True)
    chosen = [b for b in new.outputs if b.id in ids]
    if not chosen or len(chosen) != len(set(ids)):
        raise Refused("Say which outputs played in sweep B.")
    if len(chosen) == len(new.outputs):
        raise Refused("Sweep B cannot be every output: something has to stay for it to line up with.")
    if side not in SIDES:
        raise Refused("Choose both sides, left or right.")
    if flip and side != "both":
        raise Refused("The polarity can only be changed for both sides together. Swap + and - at that speaker instead.")
    old = {b.id: b for b in cfg.outputs}
    whole = {b.id: [b.delay_ms + b.speaker_eq.left_delay_ms, b.delay_ms + b.speaker_eq.right_delay_ms] for b in new.outputs}
    sides = [0, 1] if side == "both" else [SIDES.index(side) - 1]
    for b in chosen:
        for i in sides:
            whole[b.id][i] += ms
    shift = max(0.0, -min(whole[b.id][i] for b in chosen for i in sides))
    lines, remarks = [], []
    for b in new.outputs:
        left, right = (x + shift for x in whole[b.id])
        eq, was = b.speaker_eq, old[b.id]
        base = min(left, right, was.delay_ms + shift + (ms if b in chosen and side == "both" else 0.0))
        base = max(0.0, base)
        b.delay_ms, eq.left_delay_ms, eq.right_delay_ms = (round(max(0.0, x), 2) for x in (base, left - base, right - base))
        if (eq.left_delay_ms, eq.right_delay_ms) != (was.speaker_eq.left_delay_ms, was.speaker_eq.right_delay_ms):
            if not eq.enabled:
                raise Refused(f"The left and right delay are part of Speaker EQ, which is off for {b.name}. Switch it on first.")
            if max(eq.left_delay_ms, eq.right_delay_ms) > 100:
                raise Refused(f"{b.name} would need more than 100 ms between left and right.")
            for name, a, z in (("left", was.speaker_eq.left_delay_ms, eq.left_delay_ms), ("right", was.speaker_eq.right_delay_ms, eq.right_delay_ms)):
                if a != z:
                    lines.append(f"{b.name}, {name} delay: {a:g} to {z:g} ms")
        if b.delay_ms != was.delay_ms:
            lines.append(f"{b.name}, delay: {was.delay_ms:g} to {b.delay_ms:g} ms")
        if flip and b in chosen:
            b.polarity_inverted = not b.polarity_inverted
            lines.append(f"{b.name}, polarity inverted: {'on' if b.polarity_inverted else 'off'}")
    if max(b.delay_ms for b in new.outputs) > 500:
        raise Refused("That would delay an output by more than 500 ms.")
    if shift and rew_link._has_rear(cfg):
        new.dba.rear_delay_ms = round(cfg.dba.rear_delay_ms + shift, 2)
        lines.append(f"Rear sub, delay: {cfg.dba.rear_delay_ms:g} to {new.dba.rear_delay_ms:g} ms")
    if shift:
        remarks.append(f"Sweep B has to play {shift:.2f} ms earlier than now, so everything else plays that much later. The rest keeps its timing.")
    if any(b.crossover_role == "tweeter" for b in chosen) and abs(ms) > CYCLE_MS:
        remarks.append(f"{abs(ms):.1f} ms is a lot for a tweeter. More than {CYCLE_MS:g} ms is usually one whole cycle off: look in REW whether a smaller delay is as good.")
    if any(b.crossover_role != "tweeter" for b in chosen) and lines:
        remarks.append("Subwoofer Tuning and MIMO-EQ belong to the old delays. If you have used them, do them again after this.")
    if cfg.profiles.enabled and profiles:
        for p in new.profiles.profiles:
            if p.id == cfg.profiles.active_id or not p.captured:
                continue
            if any(b.id not in p.buses or p.buses[b.id].delay_ms != old[b.id].delay_ms for b in chosen) or side != "both":
                remarks.append(f"The profile {p.name} has its own delays, so it is left as it is. Set it there by hand if it should match.")
                continue
            for b in new.outputs:
                if (kept := p.buses.get(b.id)) is not None:
                    kept.delay_ms = round(min(500.0, max(0.0, kept.delay_ms + b.delay_ms - old[b.id].delay_ms)), 2)
            if shift and p.dba_rear is not None:
                p.dba_rear.rear_delay_ms = round(p.dba_rear.rear_delay_ms + shift, 2)
            lines.append(f"The same in the profile {p.name}")
            if flip and any(b.crossover_role == "subwoofer" for b in chosen) and p.own_subs:
                remarks.append(f"The profile {p.name} has its own subwoofer polarity, which is not changed.")
    return new, lines, remarks


def _state(cfg: HydraConfig) -> dict[str, Any]:
    """Everything that ``plan`` can change."""
    return {
        "outputs": {b.id: [b.delay_ms, b.polarity_inverted, b.speaker_eq.left_delay_ms, b.speaker_eq.right_delay_ms] for b in cfg.outputs},
        "rear": cfg.dba.rear_delay_ms,
        "profiles": {p.id: {"buses": {i: b.delay_ms for i, b in p.buses.items()}, "rear": p.dba_rear.rear_delay_ms if p.dba_rear else None} for p in cfg.profiles.profiles if p.id != cfg.profiles.active_id},
        "active": cfg.profiles.active_id,
    }


def _put(cfg: HydraConfig, saved: dict[str, Any]) -> None:
    for b in cfg.outputs:
        if b.id in saved["outputs"]:
            b.delay_ms, b.polarity_inverted, b.speaker_eq.left_delay_ms, b.speaker_eq.right_delay_ms = saved["outputs"][b.id]
    cfg.dba.rear_delay_ms = saved["rear"]
    for p in cfg.profiles.profiles:
        kept = saved["profiles"].get(p.id)
        if kept:
            for i, b in p.buses.items():
                b.delay_ms = kept["buses"].get(i, b.delay_ms)
            if p.dba_rear is not None and kept["rear"] is not None:
                p.dba_rear.rear_delay_ms = kept["rear"]


def _changed_since(cfg: HydraConfig, link: rew_link.RewLink, found: dict[str, Any]) -> tuple[list[str], bool]:
    """(outputs whose delay or polarity is not what it was for the sweeps, whether that is known)."""
    now, names, off, known = rew_link.outputs_now(cfg), {b.id: b.name for b in cfg.outputs}, set(), True
    for u in (found["a_uuid"], found["b_uuid"]):
        then = link.sweeps.get(u, {}).get("outs")
        if not then:
            known = False
            continue
        off |= {names.get(i, i) for i, v in now.items() if i in then and list(then[i]) != list(v)}
    return sorted(off), known


# ------------------------------------------------------------------ for the page


def guess(cfg: HydraConfig, title: str) -> list[str]:
    """The outputs that a sweep's name points to."""
    words = title.lower().replace("_", " ").split()
    out = []
    for b in cfg.outputs:
        own = [w for w in b.name.lower().split() if w not in ("sub", "subs", "left", "right")]
        if own and all(any(w.rstrip("s") == o.rstrip("s") for w in words) for o in own):
            out.append(b.id)
    if not out and words[:1] in (["t"], ["w"]):  # the names in the alignment guide
        role = "tweeter" if words[0] == "t" else "woofer"
        out = [b.id for b in cfg.outputs if b.crossover_role == role]
    return out


async def look(state, uuid: str, ids: list[str], side: str, profiles: bool) -> dict[str, Any]:
    """The proven result, and what Apply would change. Changes nothing."""
    link, cfg = rew_link.get(state), state.config_store.get()
    found = await check(link, uuid)
    changed, known = _changed_since(cfg, link, found)
    saved = read_dict(_path(state)) or {}
    out: dict[str, Any] = {"found": found, "ids": ids or guess(cfg, found["b"]), "lines": [], "remarks": [], "problem": "", "known": known, "applied": saved.get("sum") == uuid and not saved.get("undone")}
    if found["gain_db"] and abs(found["gain_db"]) >= 0.1:
        out["remarks"].append(f"In REW, B was also {abs(found['gain_db']):.1f} dB {'louder' if found['gain_db'] > 0 else 'quieter'} than in its sweep. Hydra does not change levels here: set the trim yourself.")
    try:
        if out["applied"]:
            raise Refused("This one is already applied. New sweeps show whether it fits.")
        if changed:
            raise Refused(f"The delay or polarity of {', '.join(changed)} was changed after these sweeps, so REW's answer does not fit any more. Make both sweeps again.")
        if not out["ids"]:
            raise Refused("Say which outputs played in sweep B.")
        _new, out["lines"], more = plan(cfg, out["ids"], side, found["delay_ms"], found["inverted"], profiles)
        out["remarks"] += more
        if not out["lines"]:
            out["problem"] = "Nothing to change: they are in line already."
    except Refused as exc:
        out["problem"] = str(exc)
    return out


def _path(state) -> Path:
    return state.config_store.path.parent / FILE


async def apply(state, uuid: str, ids: list[str], side: str, profiles: bool, sure: bool = False) -> dict[str, Any]:
    view = await look(state, uuid, ids, side, profiles)
    if view["problem"]:
        raise Refused(view["problem"])
    if not view["known"] and not sure:
        raise Refused("Hydra did not see these sweeps being made, so it cannot tell whether the delays are still the same as then.")
    cfg = state.config_store.get()
    _not_now(state)
    found = view["found"]
    new, lines, _ = plan(cfg, view["ids"], side, found["delay_ms"], found["inverted"], profiles)
    before = _state(cfg)
    write_safely(_path(state), json.dumps({"sum": uuid, "before": before, "after": _state(new), "lines": lines}, indent=1))
    await _use(state, cfg, new, "REW alignment")
    logger.info("REW alignment applied: B = %r, %+.3f ms%s: %s", found["b"], found["delay_ms"], ", inverted" if found["inverted"] else "", "; ".join(lines))
    return {**view, "applied": True}


async def undo(state) -> None:
    saved, cfg = read_dict(_path(state)) or {}, state.config_store.get()
    if not saved.get("before") or saved.get("undone"):
        raise Refused("There is nothing to undo.")
    if json.loads(json.dumps(_state(cfg))) != saved["after"]:
        raise Refused("The delays or the profile were changed since, so Hydra cannot simply go back. Set them by hand.")
    _not_now(state)
    new = cfg.model_copy(deep=True)
    _put(new, saved["before"])
    await _use(state, cfg, new, "REW alignment undone")
    write_safely(_path(state), json.dumps({**saved, "undone": True}, indent=1))
    logger.info("REW alignment undone: the delays are as before")


def last(state) -> dict[str, Any]:
    saved = read_dict(_path(state)) or {}
    return {"sum": saved.get("sum", ""), "lines": saved.get("lines", []), "can_undo": bool(saved.get("before")) and not saved.get("undone")}


def _not_now(state) -> None:
    if locked := getattr(state.orchestrator, "locked_by", ""):
        raise Refused(locked)
    guide = rew_link.get(state).guide
    if guide is not None and guide.data is not None:
        raise Refused("A list of sweeps is still open. Finish or stop it first.")


async def _use(state, old: HydraConfig, new: HydraConfig, why: str) -> None:
    new = HydraConfig.model_validate(new.model_dump())  # the limits of every field
    rear = new.dba.rear_delay_ms
    new.dba.rear_delay_ms = old.dba.rear_delay_ms
    state.config_store.save(new)
    if rear != old.dba.rear_delay_ms:
        from app.api import routes

        await routes.nudge_dba_params(routes.DBANudgeRequest(rear_delay_ms=rear), SimpleNamespace(app=SimpleNamespace(state=state)))
    await state.profile_switcher.apply_live_fields(why)
