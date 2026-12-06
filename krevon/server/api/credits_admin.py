"""Credits config — operator-editable PPV + Game weekly allowances.

GET /system/credits — current PPV + Game weekly allowance defaults.
PUT /system/credits — update the defaults; persists to main_config.json.

These keys (`ppv_credits_per_week`, `game_weekly_allowance`) drive the
"X / Y remaining" counter on every PPV / Games card and the per-week
reset cap. They've always been live in main_config.json — this just
exposes them in the portal so admins don't need to edit JSON by hand.

Bonus grants (the existing "Grant Bonus Credits" buttons) are unrelated
— bonuses stack on top of the weekly allowance for the current week
only. Changing the default here affects ALL future weekly resets for
every viewer.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from krevon.auth import require_capability
from krevon.station_io import StationIO

router = APIRouter()
_log = logging.getLogger("Krevon.api.credits_admin")


# Hard caps — generous but bounded so a fat-finger doesn't grant 999999
# credits/week. Floor of 0 is allowed (effectively disables the pool
# without flipping the credits_enabled toggle).
_PPV_MAX = 999
_GAME_MAX = 999


class CreditsConfigUpdate(BaseModel):
    ppv_credits_per_week: Optional[int] = Field(default=None, ge=0, le=_PPV_MAX)
    game_weekly_allowance: Optional[int] = Field(default=None, ge=0, le=_GAME_MAX)


def _read(cfg: Dict[str, Any]) -> Dict[str, int]:
    # MainConfigSchema defaults match these. Read explicit values; fall
    # back to the schema defaults so the UI always has SOMETHING to
    # render even on a fresh install.
    return {
        "ppv_credits_per_week": int(cfg.get("ppv_credits_per_week", 5) or 0),
        "game_weekly_allowance": int(cfg.get("game_weekly_allowance", 10) or 0),
    }


@router.get(
    "/system/credits",
    dependencies=[Depends(require_capability("system.features"))],
)
def get_credits_config() -> Dict[str, Any]:
    sio = StationIO()
    cfg = sio.load_main_config() or {}
    return {"ok": True, "credits": _read(cfg)}


@router.put(
    "/system/credits",
    dependencies=[Depends(require_capability("system.features"))],
)
def put_credits_config(body: CreditsConfigUpdate) -> Dict[str, Any]:
    update = body.model_dump(exclude_none=True)
    if not update:
        raise HTTPException(status_code=400, detail="No fields to update.")

    sio = StationIO()

    def _apply(cfg: Dict[str, Any]) -> None:
        for k, v in update.items():
            cfg[k] = int(v)

    try:
        sio.update_main_config(_apply)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"failed to write main_config.json: {e}")

    # Re-read so the response reflects the persisted state (and picks
    # up any defaulting). PPVCreditIO reads server_conf live on every
    # week_status call, so no cache invalidation needed — the next
    # /ppv/credits/status or /games/credits/status will see the change.
    cfg = sio.load_main_config() or {}
    _log.info("credits config updated: %s", list(update.keys()))
    return {"ok": True, "credits": _read(cfg)}
