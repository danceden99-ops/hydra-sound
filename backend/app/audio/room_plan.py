"""The user's floor plan, for saying where the microphone stood and which speaker a sweep measured.

``room_plan.json`` beside the config: the walls, furniture to recognise the room by, and spots (seats
and speakers) at approximate places. A click on the plan becomes a note on a sweep, nothing more.
Positions and distances from the plan are never used in a calculation: delays always come from the
timing inside the sweeps.
"""

from __future__ import annotations

import json
import logging
import math
import re
from pathlib import Path
from typing import Annotated, Any, Literal

from app.system.safe_file import write_safely
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

logger = logging.getLogger(__name__)

FILE = "room_plan.json"
MAX_BYTES = 200_000
SPOT = "spot:"  # a seat of the plan as a microphone position
Number = Annotated[float, Field(ge=-5000, le=5000, allow_inf_nan=False)]
Point = tuple[Number, Number]


class RoomPlanError(ValueError):
    """The plan cannot be used; the text says why."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Shape(_Model):
    """Something to recognise the room by. Not clickable."""

    kind: Literal["furniture", "speaker", "sub", "screen", "trap", "opening", "wall", "line"]
    x: Number = 0
    y: Number = 0
    w: Annotated[float, Field(ge=0, le=5000)] = 0
    h: Annotated[float, Field(ge=0, le=5000)] = 0
    angle: Annotated[float, Field(ge=-360, le=360)] = 0
    points: list[Point] = Field(default=[], max_length=60)  # for "line"
    label: str = Field(default="", max_length=40)


class Spot(_Model):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")
    kind: Literal["seat", "speaker"]
    name: str = Field(min_length=1, max_length=40)
    x: Number
    y: Number
    main: bool = False  # the main listening position
    plays: list[Annotated[str, Field(max_length=60)]] = Field(default=[], max_length=12)  # see ``matches``
    # Sweeps this speaker sounds in without being the one they are about: a sub under "speaker + subs".
    also: list[Annotated[str, Field(max_length=60)]] = Field(default=[], max_length=12)
    label: Literal["below", "above", "left", "right"] = "below"


class Room(_Model):
    version: Literal[1] = 1
    name: str = Field(default="", max_length=60)
    unit: Literal["in", "cm"] = "in"
    outline: list[Point] = Field(min_length=3, max_length=40)
    shapes: list[Shape] = Field(default=[], max_length=120)
    spots: list[Spot] = Field(default=[], max_length=60)

    @model_validator(mode="after")
    def _sound(self) -> Room:
        ids = [s.id for s in self.spots]
        if len(set(ids)) != len(ids):
            raise ValueError("two spots have the same id")
        if sum(s.main for s in self.spots) > 1 or any(s.main and s.kind != "seat" for s in self.spots):
            raise ValueError("only one seat can be the main seat")
        xs, ys = zip(*self.outline, strict=True)
        if max(xs) - min(xs) < 20 or max(ys) - min(ys) < 20:
            raise ValueError("the room is too small")
        return self

    def seat(self, spot_id: str) -> Spot | None:
        return next((s for s in self.spots if s.kind == "seat" and s.id == spot_id), None)

    @property
    def main_seat(self) -> Spot | None:
        return next((s for s in self.spots if s.main), None)

    def length(self, value: float) -> str:
        if self.unit == "cm":
            return f"{value / 100:.1f} m"
        return f"{value / 12:.1f} ft"


def parse(data: Any) -> Room:
    try:
        return Room.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(x) for x in first["loc"])
        raise RoomPlanError(f"This floor plan cannot be used: {where + ': ' if where else ''}{first['msg'].removeprefix('Value error, ')}.") from exc


_loaded: dict[Path, tuple[int, Room | None]] = {}  # pages ask every few seconds


def load(folder: Path) -> Room | None:
    path = folder / FILE
    stamp = revision(folder)
    if not stamp:
        return None
    if (found := _loaded.get(path)) and found[0] == stamp:
        return found[1]
    try:
        room = parse(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        logger.warning("Floor plan: %s cannot be read (%s)", FILE, exc)
        room = None
    _loaded[path] = (stamp, room)
    return room


def save(folder: Path, room: Room) -> None:
    write_safely(folder / FILE, room.model_dump_json(indent=1, exclude_defaults=False))


def revision(folder: Path) -> int:
    """Changes when the plan does; 0: there is none."""
    try:
        return (folder / FILE).stat().st_mtime_ns
    except OSError:
        return 0


# ------------------------------------------------------------------ which speaker is that?


def matches(spot: Spot, names: dict[str, str], keys: list[str] | None = None) -> list[str]:
    """The sweep choices (id -> name, from ``rew_link.speakers``) that belong to a speaker on the plan.
    ``keys`` (default ``spot.plays``) holds ids. ``sub:<word>:<side>`` also finds an output with that word in its name, so a plan
    keeps working when the outputs are made anew."""
    out: list[str] = []
    for key in spot.plays if keys is None else keys:
        if key in names:
            found = [key]
        elif m := re.fullmatch(r"sub:(.+):(left|right)", key):
            words = set(re.findall(r"[a-z0-9]+", m[1].lower()))
            found = [i for i, name in names.items() if i.startswith("sub:") and i.endswith(f":{m[2]}") and words and words <= set(re.findall(r"[a-z0-9]+", name.lower()))]
        else:
            found = []
        out += [f for f in found if f not in out]
    return out


def speaker_at(room: Room | None, speaker: str, names: dict[str, str]) -> dict | None:
    """Where that speaker stands."""
    if room is None or not speaker:
        return None
    spot = next((s for s in room.spots if s.kind == "speaker" and speaker in matches(s, names)), None)
    return {"x": spot.x, "y": spot.y, "spot": spot.id} if spot else None


# ------------------------------------------------------------------ where is the microphone?


def locate(room: Room | None, position: str, place: str = "", mic: dict | None = None) -> tuple[str, str, dict | None]:
    """(position, place, mic) for a label. ``position``: seat, left, right, other, "" or ``spot:<id>``;
    ``mic``: a click ``{"x", "y"}``. A click close to a seat means that seat."""
    seat = None
    if position.startswith(SPOT):
        seat = room.seat(position.removeprefix(SPOT)) if room else None
        if seat is None:
            raise ValueError("That seat is not on the floor plan any more.")
    elif mic is not None:
        if room is None:
            return position, place, None
        x, y = float(mic["x"]), float(mic["y"])
        xs, ys = zip(*room.outline, strict=True)
        if not (math.isfinite(x) and math.isfinite(y) and min(xs) <= x <= max(xs) and min(ys) <= y <= max(ys)):
            raise ValueError("That is outside the room.")
        seats = sorted((s for s in room.spots if s.kind == "seat"), key=lambda s: math.dist((x, y), (s.x, s.y)))
        near = math.dist((x, y), (seats[0].x, seats[0].y)) if seats else math.inf
        if near > (7 if room.unit == "in" else 18):
            text = place or (f"about {room.length(near)} from {seats[0].name}" if seats else "")
            return "other", text, {"x": round(x, 1), "y": round(y, 1), "spot": ""}
        seat = seats[0]
    elif position == "seat" and room and room.main_seat:
        seat = room.main_seat
    if seat is None:
        return position, place, None
    at = {"x": seat.x, "y": seat.y, "spot": seat.id}
    return ("seat", "", at) if seat.main else ("other", seat.name, at)


def clean_point(value: Any) -> dict | None:
    """A saved point, or None."""
    if not isinstance(value, dict) or any(isinstance(value.get(k), bool) or not isinstance(value.get(k), (int, float)) for k in ("x", "y")):
        return None
    return {"x": value["x"], "y": value["y"], "spot": str(value.get("spot") or "")}


def distance(room: Room | None, mic: dict | None, speaker: dict | None) -> str:
    """"10.0 ft": microphone to speaker on the plan, heights ignored. For reading only."""
    if room is None or mic is None or speaker is None:
        return ""
    return room.length(math.dist((mic["x"], mic["y"]), (speaker["x"], speaker["y"])))
