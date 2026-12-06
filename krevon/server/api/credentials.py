"""Credential distribution endpoints.

Currently exposes the media-streaming shared secret so player boxes
can pull it on first sync (or any time their cached copy is stale)
and pass it in X-Krevon-Media-Auth headers when streaming /media/stream/*
from master.

Only a PAIRED player (or an admin) may fetch it — this secret unlocks
every file in the library, so it is not handed to whoever asks
(krevon/player_pairing.py; release review 2026-11-28).

Why a separate router from /system/secrets:
  - /system/secrets is for ADMIN management of stored credentials
    (TMDB key, IGDB Client ID/Secret) — those endpoints would never
    be appropriate to expose without auth.
  - /system/credentials is for PLAYER consumption of secrets that
    master needs to share with its own fleet. Different audience,
    different security profile.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends

from krevon.auth import require_admin, require_player_or_admin
from krevon.secrets_store import (
    get_media_access_secret,
    rotate_media_access_secret,
)

router = APIRouter(prefix="/system/credentials", tags=["credentials"])
_log = logging.getLogger("Krevon.credentials_api")


@router.get("/media", dependencies=[Depends(require_player_or_admin)])
def get_media_credentials():
    """Return the current media-access secret. Player boxes call this
    once per sync (or on first install) and cache locally; they pass
    the secret as X-Krevon-Media-Auth on every /media/stream/* request.

    Stable across master restarts (persisted in runtime/secrets.json).
    Auto-generated on first call if not yet set."""
    return {"secret": get_media_access_secret()}


@router.post("/media/rotate", dependencies=[Depends(require_admin)])
def rotate_media_credentials():
    """Force-generate a new media-access secret. All players need to
    re-pull GET /system/credentials/media + restart their playback to
    keep streaming. Use only if you suspect the existing secret was
    compromised — it's not a routine maintenance action.

    Returns the new secret directly so an admin running this from a
    terminal can verify the rotation took."""
    new_secret = rotate_media_access_secret()
    _log.warning(
        "Media-access secret rotated via /system/credentials/media/rotate "
        "— players will lose access until they re-sync."
    )
    return {"secret": new_secret, "rotated": True}
