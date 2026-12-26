"""Saved layouts: what is wired to what, drawn by Configure -> Audio Setup.

A layout is a versioned JSON file: the boxes, the cable on each jack, the signal chains and the
speakers, per mode. ``devices.json`` is the catalog of port panels. The built-in layouts live next
to this file; imported ones, the cable ticks and the movie choices are kept in ``layouts.json``
beside the config.

This module only reads and writes that file. It never touches the config or the audio path.
``app.audio.path_view`` compares the layout chosen as the wiring list with the real settings.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

logger = logging.getLogger(__name__)

HERE = Path(__file__).resolve().parent
BUILTIN = ("current", "planned-16i16")
MAX_IMPORTED = 8
# Left out of an exported file: room tuning. (Passwords, addresses and serial numbers have no field.)
ROOM_TUNING = ("room_eq", "level")

_ID = r"^[a-z0-9][a-z0-9_-]{0,39}$"
Ident = Field(pattern=_ID)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _text(length: int = 200, default: str | None = None):
    return Field(max_length=length) if default is None else Field(default=default, max_length=length)


When = dict[str, str]  # {"mode": "movies", "lfe": "hsu"}: every entry must match


class Status(_Model):
    tone: Literal["good", "warn"]
    title: str = _text(80)
    text: str = _text(300)


class Mode(_Model):
    id: str = Ident
    name: str = _text(40)
    volume: str = _text()
    yamaha: str = _text()


class Option(_Model):
    id: str = Ident
    label: str = _text(40)
    help: str = _text(300)


class Choice(_Model):
    id: str = Ident
    title: str = _text(80)
    mode: str = Ident  # shown in this mode
    default: str = Ident
    options: list[Option] = Field(min_length=1, max_length=6)


class Box(_Model):
    id: str = Ident
    device: str = Ident  # an entry in devices.json
    where: str = _text(60)
    warning: str = _text(300, "")


class Cable(_Model):
    number: int = Field(ge=1, le=99)  # the same number at both ends
    box: str = Ident
    port: str = Ident
    port_label: str = _text(40)
    text: str = _text()


class Idle(_Model):
    when: When
    cables: list[int] = Field(max_length=60)


class Node(_Model):
    name: str = _text(60)
    sub: str = _text(80)
    hydra: bool = False


class Chain(_Model):
    when: When = Field(default_factory=dict)
    label: str = _text(40)
    nodes: list[Node] = Field(min_length=1, max_length=8)


class Variant(_Model):
    """What differs for a speaker while ``when`` matches."""

    when: When
    cables: list[int] | None = Field(default=None, max_length=8)
    plays: str | None = Field(default=None, max_length=60)
    gets: str | None = Field(default=None, max_length=200)
    crossover: str | None = Field(default=None, max_length=200)
    level: str | None = Field(default=None, max_length=200)
    note: str | None = Field(default=None, max_length=300)


class Speaker(_Model):
    id: str = Ident
    name: str = _text(60)
    via: str = _text()
    cables: list[int] = Field(max_length=8)
    plays: str = _text(60)
    gets: str = _text()
    crossover: str = _text()
    speaker_eq: str = _text()
    room_eq: str | None = Field(default=None, max_length=200)
    level: str | None = Field(default=None, max_length=200)
    note: str = _text(300, "")
    live_level: Literal["dba"] | None = None  # show the value saved on this box, if it has one
    # Which jack of the main box feeds it (app.audio.interfaces, "line_1_2"), and which driver it is:
    # what the page compares with the real settings.
    output: str | None = Field(default=None, pattern=r"^[a-z0-9_]{1,24}$")
    role: Literal["tweeter", "midrange", "woofer", "subwoofer"] | None = None
    variants: list[Variant] = Field(default_factory=list, max_length=12)


class Layout(_Model):
    format: Literal["hydra-layout"]
    version: Literal[1]
    id: str = Ident
    name: str = _text(60)
    status: Status
    modes: list[Mode] = Field(min_length=1, max_length=4)
    choices: list[Choice] = Field(default_factory=list, max_length=6)
    boxes: list[Box] = Field(max_length=12)
    cables: list[Cable] = Field(max_length=60)
    idle: list[Idle] = Field(default_factory=list, max_length=12)
    chains: list[Chain] = Field(max_length=16)
    speakers: list[Speaker] = Field(max_length=24)
    # The box Hydra plays through. Only a layout that names it can be used as the wiring list.
    main_box: str | None = Field(default=None, pattern=_ID)
    # Only in exported files: the user's cable ticks and choices travel with the layout.
    checked: list[str] | None = Field(default=None, max_length=60)
    chosen: dict[str, str] | None = None

    @model_validator(mode="after")
    def _refers_to_things_that_exist(self) -> Layout:
        devices = catalog()["devices"]
        boxes = {b.id: b for b in self.boxes}
        if len(boxes) != len(self.boxes):
            raise ValueError("two boxes have the same id")
        if self.main_box is not None and self.main_box not in boxes:
            raise ValueError("the main box is not one of the boxes")
        for box in self.boxes:
            if box.device not in devices:
                raise ValueError(f"unknown device '{box.device}'")
        for cable in self.cables:
            if cable.box not in boxes:
                raise ValueError(f"cable {cable.number} is on a box that is not listed")
            ports = {p[3] for panel in devices[boxes[cable.box].device]["panels"] for p in panel["ports"] if len(p) > 3}
            if cable.port not in ports:
                raise ValueError(f"cable {cable.number}: {boxes[cable.box].device} has no port '{cable.port}'")
        if len(set(self.cable_keys())) != len(self.cables):
            raise ValueError("a cable is listed twice on one box")
        numbers = {c.number for c in self.cables}
        for speaker in self.speakers:
            used = [*speaker.cables, *(n for v in speaker.variants for n in (v.cables or []))]
            if set(used) - numbers:
                raise ValueError(f"{speaker.name} uses a cable that is not listed")
        for choice in self.choices:
            if choice.default not in {o.id for o in choice.options}:
                raise ValueError(f"'{choice.title}' has a default that is not one of its options")
        return self

    def cable_keys(self) -> list[str]:
        return [f"{c.box}:{c.number}" for c in self.cables]

    def has_option(self, choice: str, option: str) -> bool:
        return any(c.id == choice and any(o.id == option for o in c.options) for c in self.choices)


@lru_cache(maxsize=1)
def catalog() -> dict:
    return json.loads((HERE / "devices.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def builtin_layouts() -> tuple[Layout, ...]:
    return tuple(Layout.model_validate_json((HERE / f"{name}.json").read_text(encoding="utf-8")) for name in BUILTIN)


class LayoutError(ValueError):
    pass


class LayoutStore:
    """``layouts.json``: imported layouts, cable ticks and choices, the layout that is this
    system's wiring list, and whether the page is always shown."""

    def __init__(self, directory: Path) -> None:
        self.path = directory / "layouts.json"
        self._lock = threading.Lock()

    # -------------------------------------------------------------- the file

    def _read(self) -> dict:
        data = {"version": 1, "checked": {}, "chosen": {}, "imported": []}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return data
        except (OSError, ValueError) as exc:
            logger.warning("%s cannot be read (%s)", self.path, exc)
            return data
        if isinstance(raw, dict):
            for key in ("checked", "chosen", "imported"):
                if isinstance(raw.get(key), type(data[key])):
                    data[key] = raw[key]
            data.update(self._extras(raw))
        return data

    @staticmethod
    def _extras(raw: dict) -> dict:
        out: dict = {}
        if isinstance(raw.get("wiring"), str):
            out["wiring"] = raw["wiring"]
        if raw.get("always_show") is True:
            out["always_show"] = True
        return out

    def _write(self, data: dict) -> None:
        if self.path.exists():
            try:
                json.loads(self.path.read_text(encoding="utf-8"))
            except ValueError:  # keep a damaged file for a look, rather than writing over it
                os.replace(self.path, self.path.with_name(f"{self.path.name}.invalid"))
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    @staticmethod
    def _imported(data: dict) -> list[Layout]:
        out = []
        for raw in data["imported"]:
            try:
                out.append(Layout.model_validate(raw))
            except ValidationError as exc:
                logger.warning("A saved layout is no longer readable and is not shown: %s", exc.errors()[0]["msg"])
        return out

    def _find(self, data: dict, layout_id: str) -> Layout:
        for layout in (*builtin_layouts(), *self._imported(data)):
            if layout.id == layout_id:
                return layout
        raise KeyError(layout_id)

    # -------------------------------------------------------------- backup and restore

    def backup_text(self) -> str | None:
        """The file as it goes into a backup: None when nothing was saved, or it cannot be read."""
        with self._lock:
            if not self.path.is_file():
                return None
            return json.dumps(self._read(), indent=2)

    def restore_text(self, text: str) -> None:
        """Put back the layouts from a backup, replacing the ones on this box."""
        try:
            raw = json.loads(text)
        except ValueError as exc:
            raise LayoutError(f"layouts.json is not valid JSON: {exc}") from exc
        if not isinstance(raw, dict):
            raise LayoutError("layouts.json is not a layout file.")
        checked, chosen, imported = raw.get("checked", {}), raw.get("chosen", {}), raw.get("imported", [])
        if not (
            isinstance(checked, dict)
            and all(isinstance(v, list) and all(isinstance(k, str) for k in v) for v in checked.values())
            and isinstance(chosen, dict)
            and all(isinstance(v, dict) for v in chosen.values())
            and isinstance(imported, list)
            and len(imported) <= MAX_IMPORTED
        ):
            raise LayoutError("layouts.json is damaged.")
        with self._lock:
            self._write({"version": 1, "checked": checked, "chosen": chosen, "imported": imported, **self._extras(raw)})

    # -------------------------------------------------------------- what the page needs

    def view(self) -> dict:
        data = self._read()
        rows = []
        for layout in (*builtin_layouts(), *self._imported(data)):
            keys = set(layout.cable_keys())
            saved = data["chosen"].get(layout.id) or {}
            rows.append(
                {
                    **layout.model_dump(exclude={"checked", "chosen"}),
                    "builtin": layout.id in BUILTIN,
                    "checked": [k for k in data["checked"].get(layout.id, []) if k in keys],
                    "chosen": {c.id: saved[c.id] if layout.has_option(c.id, saved.get(c.id, "")) else c.default for c in layout.choices},
                }
            )
        return {"layouts": rows, "devices": catalog()["devices"], "wiring": data.get("wiring") if any(r["id"] == data.get("wiring") for r in rows) else None}

    def wiring(self) -> Layout | None:
        """The layout chosen as this system's wiring list."""
        data = self._read()
        try:
            return self._find(data, data["wiring"]) if data.get("wiring") else None
        except KeyError:
            return None

    def set_wiring(self, layout_id: str | None) -> None:
        with self._lock:
            data = self._read()
            data.pop("wiring", None)
            if layout_id is not None:
                if self._find(data, layout_id).main_box is None:
                    raise LayoutError("This layout does not say which box Hydra plays through, so it cannot be compared with the settings.")
                data["wiring"] = layout_id
            self._write(data)

    def always_show(self) -> bool:
        return bool(self._read().get("always_show"))

    def set_always_show(self, on: bool) -> None:
        with self._lock:
            data = self._read()
            data.pop("always_show", None)
            if on:
                data["always_show"] = True
            self._write(data)

    def set_checked(self, layout_id: str, cable: str, checked: bool) -> None:
        with self._lock:
            data = self._read()
            if cable not in self._find(data, layout_id).cable_keys():
                raise LayoutError("That cable is not in this layout.")
            ticks = {k for k in data["checked"].get(layout_id, [])}
            (ticks.add if checked else ticks.discard)(cable)
            data["checked"][layout_id] = sorted(ticks)
            self._write(data)

    def set_chosen(self, layout_id: str, choice: str, option: str) -> None:
        with self._lock:
            data = self._read()
            if not self._find(data, layout_id).has_option(choice, option):
                raise LayoutError("That choice is not in this layout.")
            data["chosen"].setdefault(layout_id, {})[choice] = option
            self._write(data)

    def export(self, layout_id: str) -> dict:
        data = self._read()
        layout = self._find(data, layout_id)
        out = layout.model_dump(exclude_none=True)
        for speaker in out["speakers"]:
            for row in (speaker, *speaker["variants"]):
                for key in ROOM_TUNING:
                    row.pop(key, None)
        keys = set(layout.cable_keys())
        out["checked"] = [k for k in data["checked"].get(layout_id, []) if k in keys]
        out["chosen"] = dict(data["chosen"].get(layout_id, {}))
        return out

    def add(self, raw: dict) -> str:
        """Keep an imported layout as its own entry. It never replaces an existing one."""
        try:
            layout = Layout.model_validate(raw)
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(p) for p in first["loc"])
            raise LayoutError(f"Not a Hydra layout file: {where + ': ' if where else ''}{first['msg']}") from exc
        with self._lock:
            data = self._read()
            if len(data["imported"]) >= MAX_IMPORTED:
                raise LayoutError(f"There are already {MAX_IMPORTED} imported layouts. Remove one first.")
            existing = (*builtin_layouts(), *self._imported(data))
            ids, names = {x.id for x in existing}, {x.name for x in existing}
            n = 1
            while (new_id := f"imported-{n}") in ids:
                n += 1
            name, n = layout.name, 2
            if name in names:
                name = f"{layout.name[:45]} (imported)"
                while name in names:
                    name, n = f"{layout.name[:45]} (imported {n})", n + 1
            keys = set(layout.cable_keys())
            checked = [k for k in (layout.checked or []) if k in keys]
            chosen = {c: o for c, o in (layout.chosen or {}).items() if layout.has_option(c, o)}
            data["imported"].append({**layout.model_dump(exclude={"checked", "chosen"}), "id": new_id, "name": name})
            data["checked"][new_id] = checked
            data["chosen"][new_id] = chosen
            self._write(data)
        return new_id

    def remove(self, layout_id: str) -> None:
        with self._lock:
            data = self._read()
            if layout_id in BUILTIN:
                raise LayoutError("A built-in layout cannot be removed.")
            kept = [x for x in data["imported"] if x.get("id") != layout_id]
            if len(kept) == len(data["imported"]):
                raise KeyError(layout_id)
            data["imported"] = kept
            data["checked"].pop(layout_id, None)
            data["chosen"].pop(layout_id, None)
            if data.get("wiring") == layout_id:
                data.pop("wiring")
            self._write(data)
