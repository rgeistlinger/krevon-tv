"""Is there a newer Krevon for this server? (2026-11-30)

GET  /system/server-update         installed and newer version (if any), and
                                   how to update. The household's TVs ask
                                   it to show their notice; the portal its
                                   banner. Paired TVs and admins only.
POST /system/server-update/check   look at the release site now (admins).

The check itself is krevon/server_update_check.py. TVs ask their server
directly, with their pairing token (krevon/qt/server_notice.py).
"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends

from krevon import server_update_check
from krevon.auth import require_capability, require_player_or_admin

router = APIRouter(prefix="/system", tags=["system"])


@router.get("/server-update", dependencies=[Depends(require_player_or_admin)])
def get_server_update() -> Dict[str, Any]:
    return {"ok": True, "server_update": server_update_check.status()}


@router.post("/server-update/check",
             dependencies=[Depends(require_capability("system.features"))])
def check_server_update() -> Dict[str, Any]:
    reason = server_update_check.why_not()
    started = False if reason else server_update_check.check_in_background()
    return {"ok": True, "started": started, "reason": reason,
            "server_update": server_update_check.status()}
