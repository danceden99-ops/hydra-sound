"""Measured results, in ``lipsync.json`` beside the config. Only numbers and words: the videos are not kept."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.lipsync import advice
from app.lipsync.clips import RATES
from app.system.safe_file import read_dict, write_safely

logger = logging.getLogger(__name__)

FILE = "lipsync.json"
MAX_RESULTS = 200
# Measured on the user's iPhone 17 with a clap: its picture is 3 ms later than its sound.
PHONE_MS = 3.0
Ms = Annotated[float, Field(ge=-1000, le=1000, allow_inf_nan=False)]
Text = Annotated[str, Field(max_length=60)]


class Taken(BaseModel):
    """What the user says about a recording."""

    model_config = ConfigDict(extra="forbid")

    clip: Text
    player: str = Field(min_length=1, max_length=40)
    own_delay: bool = False  # the player can delay its sound (mpv)
    avr_ms: float = Field(ge=0, le=500, allow_inf_nan=False)
    avr_read: bool = False  # read from the receiver, not typed
    player_ms: float = Field(default=0.0, ge=-2000, le=2000, allow_inf_nan=False)
    through_hydra: bool = False
    phone_ms: float = Field(default=PHONE_MS, ge=-50, le=50, allow_inf_nan=False)

    @field_validator("player")
    @classmethod
    def _tidy(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("Say which player it was.")
        return v


class Record(Taken):
    id: Text
    at: Text
    rate: Text
    sound: Text
    setup: Text  # results are only comparable within the same one
    starts: list[Ms] = Field(min_length=1, max_length=100)  # as measured, without the phone's share
    front_ms: Ms | None = None
    center_ms: Ms | None = None
    plus_minus_ms: float = Field(default=0.0, ge=0, le=100)
    warnings: list[Annotated[str, Field(max_length=300)]] = Field(default=[], max_length=10)
    picture: str = Field(default="", max_length=120)  # what an HDFury saw on the way to the screen

    @field_validator("rate")
    @classmethod
    def _known(cls, v: str) -> str:
        if v not in RATES:
            raise ValueError("unknown frame rate")
        return v


class Results(BaseModel):
    version: int = 1
    results: list[Record] = Field(default=[], max_length=MAX_RESULTS)


def parse(data: Any) -> Results:
    try:
        return Results.model_validate(data)
    except ValidationError as exc:
        raise ValueError(str(exc.errors()[0]["msg"])) from exc


def load(folder: Path) -> Results:
    data = read_dict(folder / FILE)
    if data is None:
        return Results()
    try:
        return parse(data)
    except ValueError as exc:
        logger.warning("[lipsync] %s cannot be read (%s)", FILE, exc)
        return Results()


def save(folder: Path, res: Results) -> None:
    write_safely(folder / FILE, json.dumps(res.model_dump(), indent=1))


def add(folder: Path, record: Record) -> None:
    res = load(folder)
    res.results = [*res.results, record][-MAX_RESULTS:]
    save(folder, res)


def remove(folder: Path, record_id: str) -> bool:
    res = load(folder)
    left = [r for r in res.results if r.id != record_id]
    if len(left) == len(res.results):
        return False
    res.results = left
    save(folder, res)
    return True


def new_id() -> str:
    return f"{time.time_ns() // 1_000_000:x}"


def undelayed(r: Record) -> list[float]:
    """What the starts would be without the delays that were set during the recording."""
    return [s + r.avr_ms + r.player_ms for s in r.starts]


def groups(results: list[Record], setup: str) -> list[advice.Group]:
    found: dict[tuple, advice.Group] = {}
    for r in results:
        if r.setup != setup:
            continue
        key = (r.player.lower(), r.rate, r.sound)
        g = found.setdefault(key, advice.Group(r.player, RATES[r.rate].label, r.sound, r.own_delay))
        g.own_delay = r.own_delay  # as said last
        g.starts += undelayed(r)
    return sorted(found.values(), key=lambda g: (g.player.lower(), g.sound, g.rate))


def view(folder: Path, avr_ms: float | None = None) -> dict:
    """The results, newest first, and the advice from those that were made with the newest one's setup."""
    results = load(folder).results
    setup = results[-1].setup if results else ""
    rows = [
        {**r.model_dump(), "rate_label": RATES[r.rate].label, "verdict": advice.verdict(r.starts), "average": round(sum(r.starts) / len(r.starts), 1), "current": r.setup == setup}
        for r in reversed(results)
    ]
    found = groups(results, setup)
    return {"results": rows, "setup": setup, "advice": advice.advise(found, avr_ms) if found else None}
