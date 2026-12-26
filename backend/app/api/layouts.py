"""`/api/v2/layouts`: the Audio Setup page. Shows and saves layouts; changes no audio setting."""

from __future__ import annotations

import json

from app.audio import path_view
from app.features import feature_available
from app.layouts import LayoutError, LayoutStore
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field


def _offered(request: Request) -> None:
    if not feature_available(request.app.state.config_store.get(), "audio_setup"):
        raise HTTPException(status_code=404, detail="Audio Setup is not available in this install profile.")


router = APIRouter(prefix="/api/v2/layouts", tags=["v2-layouts"], dependencies=[Depends(_offered)])

_NOT_FOUND = "There is no layout with that name."


class CheckedRequest(BaseModel):
    cable: str = Field(max_length=48)
    checked: bool


class ChosenRequest(BaseModel):
    choice: str = Field(max_length=40)
    option: str = Field(max_length=40)


def _store(request: Request) -> LayoutStore:
    state = request.app.state
    directory = state.config_store.path.parent
    store = getattr(state, "layout_store", None)
    if store is None or store.path.parent != directory:
        store = state.layout_store = LayoutStore(directory)
    return store


def hidden_features(request: Request) -> dict[str, str]:
    """Pages left out of the menu because this box has no use for them now (see ``build_manifest``)."""
    view = path_view.visibility(request.app.state.config_store.get(), _store(request).always_show())
    return {} if view["shown"] else {"audio_setup": view["reason"]}


def _do(call, *args):
    try:
        return call(*args)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=_NOT_FOUND) from exc
    except LayoutError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"The layout could not be saved: {exc}") from exc


def _live(request: Request) -> dict:
    """Values shown from this box's saved settings (read only)."""
    dba = request.app.state.config_store.get().dba
    if not dba.enabled:
        return {}
    level = f"{dba.absorption_trim_db:+.1f} dB, {dba.rear_delay_ms:.2f} ms{', inverted' if dba.polarity_inverted else ''}"
    return {"dba": level}


@router.get("")
def get_layouts(request: Request) -> dict:
    return {**_store(request).view(), "live": _live(request)}


@router.post("/import")
def import_layout(body: dict, request: Request) -> dict:
    return {"id": _do(_store(request).add, body)}


@router.put("/{layout_id}/checked")
def set_checked(layout_id: str, body: CheckedRequest, request: Request) -> dict:
    _do(_store(request).set_checked, layout_id, body.cable, body.checked)
    return {"ok": True}


@router.put("/{layout_id}/chosen")
def set_chosen(layout_id: str, body: ChosenRequest, request: Request) -> dict:
    _do(_store(request).set_chosen, layout_id, body.choice, body.option)
    return {"ok": True}


@router.get("/{layout_id}/export")
def export_layout(layout_id: str, request: Request) -> Response:
    data = _do(_store(request).export, layout_id)
    return Response(
        json.dumps(data, indent=2),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="hydra-layout-{data["id"]}.json"'},
    )


@router.delete("/{layout_id}")
def remove_layout(layout_id: str, request: Request) -> dict:
    _do(_store(request).remove, layout_id)
    return {"ok": True}
