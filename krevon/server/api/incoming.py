"""Incoming queue API — what's waiting in media/incoming, what the
system thinks each file is (krevon/incoming.py), and filing decisions
(krevon/incoming_apply.py). Admin-only."""
from __future__ import annotations

import logging
import threading
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from krevon.auth import require_admin

_log = logging.getLogger("Krevon.api.incoming")

router = APIRouter(prefix="/incoming", tags=["incoming"])

# One background pass at a time from this process (the agent in the
# headless process claims items the same way, so the two never collide).
_work = threading.Lock()


def _user(request: Request) -> str:
    from krevon.auth import current_user_from_request
    u = current_user_from_request(request)
    return getattr(u, "username", None) or "operator"


def _background(fn, label: str) -> bool:
    if _work.locked():
        return False

    def _go():
        with _work:
            try:
                res = fn()
                _log.info("incoming %s: %s", label, res)
            except Exception as e:  # noqa: BLE001
                _log.warning("incoming %s failed: %s", label, e)

    threading.Thread(target=_go, name=f"incoming-{label}",
                     daemon=True).start()
    return True


def _file_soon() -> None:
    """Carry out approved items now. If a pass is already running here,
    it — or the agent's next tick — picks them up."""
    from krevon import incoming_apply
    _background(incoming_apply.file_pending, "filing")


@router.get("", dependencies=[Depends(require_admin)])
def list_incoming(include_closed: bool = False):
    from krevon import incoming
    out = incoming.list_items(include_closed=include_closed)
    out["refreshing"] = _work.locked()
    return out


class _Folder(BaseModel):
    path: str = ""


@router.put("/folder", dependencies=[Depends(require_admin)])
def set_incoming_folder(body: _Folder):
    """The folder uploads are filed from (the Mac and Windows server
    apps; a Docker server uses media/incoming unless set). Empty clears
    it."""
    from krevon import incoming
    try:
        path = incoming.set_folder(body.path)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "root": path}


@router.post("/refresh", dependencies=[Depends(require_admin)])
def refresh_incoming():
    """Look at the folder now instead of waiting for the agent's next
    pass. Runs in the background; the page polls the list."""
    from krevon import incoming
    started = _background(incoming.run_once, "refresh")
    return {"started": started, "running": not started}


class Decision(BaseModel):
    choice: str
    season: Optional[int] = None
    episode: Optional[int] = None
    last_episode: Optional[int] = None


@router.post("/{item_id}/decide", dependencies=[Depends(require_admin)])
def decide_item(item_id: int, body: Decision, request: Request):
    from krevon import incoming_apply
    try:
        item = incoming_apply.decide(item_id, body.choice, user=_user(request),
                                     season=body.season, episode=body.episode,
                                     last_episode=body.last_episode)
    except incoming_apply.DecisionError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _file_soon()
    return {"status": item["status"]}


class Bulk(BaseModel):
    ids: List[int]


@router.post("/accept", dependencies=[Depends(require_admin)])
def accept_many(body: Bulk, request: Request):
    """Accept the proposal for each listed item (the page sends the
    ready-to-file ones of a show)."""
    from krevon import incoming_apply
    ok, errors = 0, {}
    for i in body.ids:
        try:
            incoming_apply.decide(i, "accept", user=_user(request))
            ok += 1
        except incoming_apply.DecisionError as e:
            errors[i] = str(e)
    if ok:
        _file_soon()
    return {"accepted": ok, "errors": errors}


@router.post("/{item_id}/undo", dependencies=[Depends(require_admin)])
def undo_item(item_id: int, request: Request):
    from krevon import incoming_apply, library_retire
    try:
        return incoming_apply.undo(item_id, user=_user(request))
    except incoming_apply.DecisionError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except library_retire.Airing as e:
        raise HTTPException(status_code=409,
                            detail=f"{e} — try again when it's finished")


@router.get("/show-search", dependencies=[Depends(require_admin)])
def show_search(q: str = ""):
    """Shows to choose from for a folder: library shows, then TMDB's
    matches (every same-named series, with its year)."""
    from krevon import incoming
    return incoming.search_shows(q)


class FolderShow(BaseModel):
    folder: str
    tmdb_show_id: int
    title: str
    first_air_date: Optional[str] = None


@router.post("/folder-show", dependencies=[Depends(require_admin)])
def set_folder_show(body: FolderShow, request: Request):
    """Every file in this incoming folder is this show (the operator's
    word; a new show counts as confirmed). Its waiting files are
    identified again right away."""
    from krevon import incoming
    n = incoming.set_folder_show(body.folder, body.tmdb_show_id, body.title,
                                 body.first_air_date, _user(request))
    _background(incoming.run_once, "refresh")
    return {"ok": True, "reidentifying": n}


@router.delete("/folder-show", dependencies=[Depends(require_admin)])
def clear_folder_show(folder: str):
    from krevon import incoming
    n = incoming.clear_folder_show(folder)
    _background(incoming.run_once, "refresh")
    return {"ok": True, "reidentifying": n}


@router.get("/{item_id}/episodes", dependencies=[Depends(require_admin)])
def item_episodes(item_id: int):
    from krevon import incoming_apply
    try:
        return incoming_apply.episode_choices(item_id)
    except incoming_apply.DecisionError as e:
        raise HTTPException(status_code=400, detail=str(e))
