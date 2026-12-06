"""The portal's "Player updates" panel (Server → Features).

GET  /system/mac-updates          what the Macs and the Windows TVs are
                                  offered, and from where
POST /system/mac-updates/check    look at the release site now (in the
                                  background; the panel polls GET)
PUT  /system/mac-updates          {"relay": bool} — may this server
                                  download its players' builds at all
                                  (Mac and Windows alike);
                                  {"channel": bool} — offer newer player
                                  fixes from Krevon's signed player list
                                  (krevon/player_channel.py)

The relays are krevon/mac_update_relay.py (decision 2026-11-28) and
krevon/windows_update_relay.py (2026-11-30); both fetch only the builds
this server release names (krevon/client_builds.py).
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from krevon import mac_update_relay, windows_update_relay
from krevon.auth import require_capability
from krevon.station_io import StationIO

router = APIRouter(prefix="/system", tags=["system"])
_log = logging.getLogger("Krevon.mac_updates_api")
_can = [Depends(require_capability("system.features"))]


class MacUpdatesUpdate(BaseModel):
    relay: bool | None = None
    channel: bool | None = None


def _both() -> Dict[str, Any]:
    return {"mac_updates": mac_update_relay.status(),
            "windows_updates": windows_update_relay.status()}


@router.get("/mac-updates", dependencies=_can)
def get_mac_updates() -> Dict[str, Any]:
    return {"ok": True, **_both()}


@router.post("/mac-updates/check", dependencies=_can)
def check_mac_updates() -> Dict[str, Any]:
    started = False
    reasons = []
    for relay, name in ((mac_update_relay, "Mac"), (windows_update_relay, "Windows")):
        reason = relay.why_not()
        if reason:
            reasons.append(f"{name}: {reason}")
        elif relay.check_in_background():
            started = True
    return {"ok": True, "started": started,
            "reason": None if started else ("; ".join(reasons) or None), **_both()}


@router.put("/mac-updates", dependencies=_can)
def put_mac_updates(body: MacUpdatesUpdate) -> Dict[str, Any]:
    changes = {k: bool(v) for k, v in (("relay", body.relay), ("channel", body.channel))
               if v is not None}
    if changes:
        def _apply(cfg: Dict[str, Any]) -> None:
            for key in ("mac_updates", "windows_updates"):
                block = cfg.get(key)
                block = block if isinstance(block, dict) else {}
                block.update(changes)
                cfg[key] = block
        try:
            StationIO().update_main_config(_apply)
        except OSError as e:
            raise HTTPException(status_code=500,
                                detail=f"failed to write main_config.json: {e}")
        if "relay" in changes:
            _log.info("player update relay (Mac and Windows) switched %s",
                      "on" if changes["relay"] else "off")
        if "channel" in changes:
            _log.info("newer player fixes from Krevon's player list switched %s",
                      "on" if changes["channel"] else "off")
    return {"ok": True, **_both()}
