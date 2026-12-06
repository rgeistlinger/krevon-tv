"""HTTP API for the PPV browser-stream admin page.

Mirror of ``krevon.server.api.livetv_admin``. Endpoints:

GET    /system/ppv/stream/config   read merged ppv_stream config + defaults
PUT    /system/ppv/stream/config   merge updates into main_config.json
GET    /system/ppv/stream/status   PPV stream registry snapshot
                                   (active sessions, idle counters)

Players proxy GETs to master; PUT is master-only (config writes mutate
state on a different box otherwise).
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from krevon import ppv_stream_config
from krevon.auth import require_capability
from krevon.server.api.role_guard import require_master
from krevon.server.api._master_proxy import proxy_get_to_master_if_player

router = APIRouter(prefix="/system/ppv/stream", tags=["ppv-admin"])
_log = logging.getLogger("Krevon.ppv_admin_api")


@router.get("/config",
            dependencies=[Depends(require_capability("system.ppv"))])
async def get_config(request: Request):
    """Current ppv_stream.* config, defaults filled in.

    Players proxy this to master so the read-only display on a
    player portal shows MASTER's actual settings, not the player's
    local main_config.json defaults.
    """
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    return ppv_stream_config.load()


@router.put("/config",
            dependencies=[Depends(require_capability("system.ppv"))])
async def put_config(request: Request):
    """Merge body keys into the saved config; returns the post-save
    merged config. Validates each field; returns 400 on bad values.
    """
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
        merged = ppv_stream_config.save(body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        _log.exception("ppv_stream config save failed: %s", e)
        raise HTTPException(
            status_code=500,
            detail="Save failed. See server logs for details.",
        )
    return merged


@router.get("/status",
            dependencies=[Depends(require_capability("system.ppv"))])
async def get_status(request: Request):
    """Snapshot of currently active PPV stream sessions + summary.

    Sessions list shape (per PPVStreamBroadcaster.stats()):
        [
          {"token_id": "abc123", "source": "After Sex.mkv",
           "uptime_seconds": 42, "idle_seconds": 1.2,
           "alive": true, "segments_ready": 5},
          ...
        ]
    """
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    try:
        # PPV streaming now runs on the web_hls segment-on-demand
        # pipeline (same registry as library playback). The admin page
        # sees both PPV and library sessions in one list — they share
        # the concurrency cap so a unified view matches operator
        # mental model.
        from krevon import web_hls
        sessions = web_hls.get_registry().active()
    except Exception as e:  # noqa: BLE001
        _log.warning("ppv stream status: registry read failed: %s", e)
        sessions = []
    cfg = ppv_stream_config.load()
    cap = int(cfg.get("max_concurrent") or 0)
    alive = sum(1 for s in sessions if s.get("alive"))
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "active_count": alive,
        "max_concurrent": cap,
        "sessions": sessions,
    }
