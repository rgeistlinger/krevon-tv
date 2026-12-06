"""Pairing endpoints — see krevon/player_pairing.py for the handshake.

  TV side (no credential yet; rate-limited):
    GET  /system/pairing/status          is pairing supported / enforced here?
    POST /system/pairing/request         ask to pair → request id + on-screen code
    POST /system/pairing/poll            pending | approved (+ token, once) | denied | expired
    GET  /system/pairing/whoami          does my token still work?

  Admin side (Clients page):
    GET    /system/pairing/requests      TVs waiting for approval
    POST   /system/pairing/requests/{id}/approve
    POST   /system/pairing/requests/{id}/deny
    GET    /system/pairing/players       paired TVs
    DELETE /system/pairing/players/{id}  revoke one
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from krevon import player_pairing
from krevon.auth import require_admin
from krevon.server.api._rate_limit import AttemptLimiter, client_ip
from krevon.server.api.role_guard import require_master

router = APIRouter(prefix="/system/pairing", tags=["pairing"])
_log = logging.getLogger("Krevon.pairing_api")

# One TV asks a handful of times at most; a flood from one address is noise
# (or someone filling the admin's list). Requests count as "failures" here
# only to reuse the limiter's window + lockout.
_REQUEST_LIMIT = AttemptLimiter(
    max_failures=6, window_seconds=600, lockout_seconds=600,
    name="pairing request",
)


class _RequestBody(BaseModel):
    name: str = Field(default="", max_length=200)
    platform: str = Field(default="", max_length=64)


class _PollBody(BaseModel):
    request_id: str = Field(max_length=128)
    poll_secret: str = Field(max_length=256)


def _fail(e: player_pairing.PairingError) -> HTTPException:
    return HTTPException(status_code=e.status, detail=str(e))


@router.get("/status")
def pairing_status() -> Dict[str, Any]:
    """Lets a player tell a master that pairs from an older one that
    doesn't (404 here), and whether it has to pair before it can sync."""
    require_master()
    return {"supported": True, "required": player_pairing.enforced()}


@router.post("/request")
def pairing_request(body: _RequestBody, request: Request) -> Dict[str, Any]:
    require_master()
    ip = client_ip(request)
    _REQUEST_LIMIT.check(ip)
    _REQUEST_LIMIT.record(ip, ok=False)
    try:
        return player_pairing.create_request(body.name, body.platform, ip)
    except player_pairing.PairingError as e:
        raise _fail(e)


@router.post("/poll")
def pairing_poll(body: _PollBody) -> Dict[str, Any]:
    require_master()
    return player_pairing.poll(body.request_id, body.poll_secret)


@router.get("/whoami")
def pairing_whoami(request: Request) -> Dict[str, Any]:
    """A player checks that its stored token is still good (it was not
    revoked, and this is the master it paired with)."""
    require_master()
    player = player_pairing.player_from_request(request)
    if player is None:
        raise HTTPException(status_code=401, detail={
            "message": "This TV is not paired with the server.",
            "pairing_required": True,
        })
    return {"paired": True, "id": player["id"], "name": player["name"]}


@router.get("/requests", dependencies=[Depends(require_admin)])
def pairing_requests() -> Dict[str, Any]:
    require_master()
    return {"requests": player_pairing.list_requests()}


@router.post("/requests/{request_id}/approve")
def pairing_approve(request_id: str, admin=Depends(require_admin)) -> Dict[str, Any]:
    require_master()
    try:
        player = player_pairing.approve(request_id, getattr(admin, "username", ""))
    except player_pairing.PairingError as e:
        raise _fail(e)
    return {"ok": True, "player": player}


@router.post("/requests/{request_id}/deny", dependencies=[Depends(require_admin)])
def pairing_deny(request_id: str) -> Dict[str, Any]:
    require_master()
    try:
        player_pairing.deny(request_id)
    except player_pairing.PairingError as e:
        raise _fail(e)
    return {"ok": True}


@router.get("/players", dependencies=[Depends(require_admin)])
def pairing_players() -> Dict[str, Any]:
    require_master()
    return {"players": player_pairing.list_players(),
            "required": player_pairing.enforced()}


@router.delete("/players/{player_id}", dependencies=[Depends(require_admin)])
def pairing_revoke(player_id: str) -> Dict[str, Any]:
    require_master()
    try:
        player_pairing.revoke(player_id)
    except player_pairing.PairingError as e:
        raise _fail(e)
    return {"ok": True}
