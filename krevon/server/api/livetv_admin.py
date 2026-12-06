"""HTTP API for the Live TV broadcaster admin page.

Endpoints
---------
GET    /system/livetv/config   read merged livetv_* config + defaults
PUT    /system/livetv/config   merge updates into main_config.json
GET    /system/livetv/status   broadcaster registry snapshot
                               (active channels, viewers, idle counters)

Players can READ the config (so they can show "live TV is disabled
upstream" hints), but only master/standalone can write — the broadcaster
itself only ever runs on master, so a player writing config would
modify state that affects a different box.

Note: ``/livetv/status`` already exists in ``api/livetv.py`` for the
viewer-facing broadcaster module; this module exposes the same data
under ``/system/livetv/status`` so the admin page lives entirely
under the ``/system/livetv/`` prefix and isn't bleeding into the
viewer-facing namespace.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from krevon import livetv_config
from krevon.auth import require_capability
from krevon.server.api.role_guard import require_master
from krevon.server.api._master_proxy import proxy_get_to_master_if_player

router = APIRouter(prefix="/system/livetv", tags=["livetv-admin"])
_log = logging.getLogger("Krevon.livetv_admin_api")


@router.get("/config",
            dependencies=[Depends(require_capability("system.livetv"))])
async def get_config(request: Request):
    """Current livetv_* config, defaults filled in.

    Players proxy this to master so the read-only display on a
    player portal shows MASTER's actual settings, not the player's
    local main_config.json defaults. Without this, an admin
    browsing the settings page from a player's IP would see
    confusing wrong-but-plausible values.
    """
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    return livetv_config.load()


@router.put("/config",
            dependencies=[Depends(require_capability("system.livetv"))])
async def put_config(request: Request):
    """Merge body keys into the saved config; returns the post-save
    merged config. Validates each field; returns 400 on bad values
    so the portal can surface a clean error."""
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400,
                            detail="Body must be JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400,
                            detail="Body must be JSON object.")
    try:
        merged = livetv_config.save(body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        _log.exception("livetv config save failed: %s", e)
        raise HTTPException(
            status_code=500,
            detail="Save failed. See server logs for details.",
        )
    return merged


@router.get("/status",
            dependencies=[Depends(require_capability("system.livetv"))])
async def get_status(request: Request):
    """Snapshot of currently active broadcasters + a header summary.

    Broadcasters list shape (per the registry's ``status()`` method):
        [
          {"channel": 7, "alive": true, "seconds_since_viewer": 1.2},
          ...
        ]

    Wrapped with a small summary block so the admin page can show
    "N active / M cap" without doing math client-side.

    Players proxy to master — the broadcaster registry only has
    meaningful contents on master, and the cap value lives in
    master's main_config.json.
    """
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    try:
        from krevon.livetv_broadcaster import BroadcasterRegistry
        broadcasters = BroadcasterRegistry.shared().status()
    except Exception as e:  # noqa: BLE001
        _log.warning("livetv status: registry read failed: %s", e)
        broadcasters = []
    cfg = livetv_config.load()
    cap = int(cfg.get("livetv_max_concurrent_channels") or 0)
    alive = sum(1 for b in broadcasters if b.get("alive"))
    return {
        "enabled": bool(cfg.get("livetv_enabled", True)),
        "active_count": alive,
        "max_concurrent_channels": cap,
        "broadcasters": broadcasters,
    }
