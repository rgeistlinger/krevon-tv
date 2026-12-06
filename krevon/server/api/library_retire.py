"""Remove a file from the library (to .Trash) and restore it —
krevon/library_retire.py behind the episode editor's "Remove from
library" button. Admin-only."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from krevon.auth import require_admin

_log = logging.getLogger("Krevon.api.library_retire")

router = APIRouter(prefix="/library", tags=["library"])


def _user(request: Request) -> str:
    from krevon.auth import current_user_from_request
    u = current_user_from_request(request)
    return getattr(u, "username", None) or "operator"


class RetireBody(BaseModel):
    realpath: str
    reason: str = ""


@router.post("/retire", dependencies=[Depends(require_admin)])
def retire_file(body: RetireBody, request: Request):
    import os
    from krevon import library_retire as lr
    from krevon.library_io import LibraryIO
    if not LibraryIO().get_size_mtime_by_realpath(body.realpath) and \
            not os.path.exists(body.realpath):
        raise HTTPException(status_code=404, detail="Not in the library.")
    try:
        res = lr.retire(body.realpath, reason=body.reason or "removed by hand",
                        record_by=_user(request))
    except lr.Airing as e:
        raise HTTPException(status_code=409,
                            detail=f"It's {e} — try again when it's finished.")
    except (lr.Conflict, FileNotFoundError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"retired_id": res["retired_id"], "to": res["to"],
            "sequences": res["sequences"],
            "upcoming_blocks": len(res["upcoming_blocks"]),
            "blocks_repaired": res["blocks_repaired"]}


@router.post("/retired/{retired_id}/restore",
             dependencies=[Depends(require_admin)])
def restore_file(retired_id: int):
    from krevon import library_retire as lr
    try:
        return lr.restore(retired_id)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except (lr.Conflict, RuntimeError) as e:
        raise HTTPException(status_code=400, detail=str(e))
