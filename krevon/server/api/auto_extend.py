"""HTTP API for the schedule auto-extender.

Endpoints
---------
GET    /system/auto-extend/config   read current config
PUT    /system/auto-extend/config   merge updates into config
GET    /system/auto-extend/status   agent runtime state (last tick,
                                    last actions, next check, etc)

All endpoints master/standalone only — players don't run the agent
(master owns schedule generation), so writing config from a player
would be misleading.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from krevon import auto_extend_config, schedule_extender_agent
from krevon.auth import require_admin
from krevon.server.api.role_guard import require_master

router = APIRouter(prefix="/system/auto-extend", tags=["auto-extend"])
_log = logging.getLogger("Krevon.auto_extend_api")


@router.get("/config")
def get_config():
    """Current config merged on top of defaults. Players can read this
    too — useful for the portal to show "this player can't change
    settings; do it on master" messaging."""
    return auto_extend_config.load()


@router.put("/config", dependencies=[Depends(require_admin)])
async def put_config(request: Request):
    """Merge body keys into the saved config; returns the post-save
    merged config. Validates each field and returns 400 on bad
    values so the portal can surface a clean error."""
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be JSON object.")
    try:
        merged = auto_extend_config.save(body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        _log.exception("auto_extend config save failed: %s", e)
        raise HTTPException(status_code=500, detail="Save failed. See server logs for details.")
    return merged


@router.get("/status")
def get_status():
    """Snapshot of the agent's runtime state.

    If the agent isn't running on this box (e.g. headless master that
    failed to start the agent at boot, or a player which doesn't
    run it), returns a stub object so the portal renders sensible
    placeholder values rather than 404'ing.
    """
    agent = schedule_extender_agent.get_singleton()
    if agent is None:
        return {
            "running": False,
            "note": (
                "Agent is not active on this box. "
                "It runs on master/standalone only."
            ),
            "current_config": auto_extend_config.load(),
        }
    return agent.status()
