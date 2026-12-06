"""REST endpoints for managing per-install secrets (currently just
the TMDB API key).

Security posture
----------------
These endpoints CAN set and clear the TMDB API key via the same
unauthenticated LAN API that every other Krevon endpoint uses. They
deliberately do NOT return the stored key in plaintext - only a
masked preview (dots + last 4 characters) so the user can tell
whether the key they expect is the one currently stored. Reading
the real value still requires shell access to the box.

If you ever expose the Krevon API beyond a trusted LAN, you need to
either gate these endpoints behind real authentication or disable
them entirely. See krevon/secrets_store.py for the full trust-model
discussion.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from krevon import secrets_store
from krevon.auth import require_capability
from krevon.station_manager import StationManager

router = APIRouter(prefix="/system/secrets", tags=["secrets"])
_AK = Depends(require_capability("system.api_keys"))
_log = logging.getLogger("Krevon.secrets_api")


# -----------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------


def _tmdb_status() -> dict:
    """Return a serializable status dict for the TMDB key.

    The "source" field names whichever tier of the precedence chain
    (env > secrets_file > main_config) is currently providing the
    effective value, so the UI can tell the user WHERE the key is
    coming from and whether there is a duplicate to clean up.
    """
    import os

    env_key = os.environ.get("KREVON_TMDB_API_KEY")
    secrets_key = secrets_store.get_tmdb_key()

    main_config_key = None
    try:
        sm = StationManager()
        # server_conf["tmdb_api_key"] is the EFFECTIVE value after
        # precedence resolution. To know whether main_config.json
        # itself has a key we have to re-read it from disk.
        raw = sm.station_io.load_main_config() or {}
        raw_key = raw.get("tmdb_api_key")
        if isinstance(raw_key, str) and raw_key.strip():
            main_config_key = raw_key.strip()
    except Exception as e:
        _log.warning("Could not inspect main_config for TMDB key: %s", e)

    if env_key:
        effective = env_key
        source = "env"
    elif secrets_key:
        effective = secrets_key
        source = "secrets_file"
    elif main_config_key:
        effective = main_config_key
        source = "main_config"
    else:
        effective = None
        source = "none"

    return {
        "set": effective is not None,
        "source": source,
        "masked": secrets_store.mask_key(effective),
        "also_in_main_config": bool(main_config_key) and source != "main_config",
        "also_in_secrets_file": bool(secrets_key) and source != "secrets_file",
        "env_override_active": bool(env_key),
    }


def _update_live_server_conf() -> None:
    """Refresh StationManager.server_conf["tmdb_api_key"] from the
    same precedence chain the startup code uses, so a POST/DELETE is
    picked up immediately by any subsequent TMDB call without a
    restart."""
    import os

    try:
        sm = StationManager()
    except Exception as e:
        _log.warning("Could not refresh server_conf: %s", e)
        return

    env_key = os.environ.get("KREVON_TMDB_API_KEY")
    secrets_key = secrets_store.get_tmdb_key()
    # Re-read main_config fresh to avoid leaking a stale value.
    main_cfg_key = None
    try:
        raw = sm.station_io.load_main_config() or {}
        mk = raw.get("tmdb_api_key")
        if isinstance(mk, str) and mk.strip():
            main_cfg_key = mk.strip()
    except Exception:
        pass

    if env_key:
        effective = env_key
    elif secrets_key:
        effective = secrets_key
    elif main_cfg_key:
        effective = main_cfg_key
    else:
        effective = ""
    sm.server_conf["tmdb_api_key"] = effective
    # Invalidate the cached TMDB helper so the next movie-refetch
    # request rebuilds it with the new key. Without this, the helper
    # captured at boot (when no key was set) keeps returning
    # is_configured()=False even after the key is saved. TV-show
    # refetch reads server_conf directly so it picks up the new value
    # automatically; only the helper-singleton path needed the kick.
    try:
        from krevon.server.api.tmdb_helper import reset_tmdb_helper
        reset_tmdb_helper()
    except Exception:
        # Non-fatal: a failed reset just means the user has to wait
        # for the next container restart for movie refetch to see the
        # new key. The save itself succeeded.
        pass


# -----------------------------------------------------------------------
# Endpoints
# -----------------------------------------------------------------------


@router.get("/tmdb")
def get_tmdb_status():
    """Return whether a TMDB key is currently configured and where it
    came from. NEVER returns the raw key."""
    return _tmdb_status()


@router.post("/tmdb", dependencies=[_AK])
async def set_tmdb_key(request: Request):
    """Save a new TMDB API key to runtime/secrets.json.

    Body: {"api_key": "<new key>"}

    The file is written with 0600 permissions via an atomic tempfile
    rename. The live server_conf is updated in place so any
    subsequent TMDB call picks up the new value without restarting
    the player.
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    api_key = body.get("api_key") if isinstance(body, dict) else None
    if not isinstance(api_key, str) or not api_key.strip():
        raise HTTPException(
            status_code=400,
            detail="Body must include a non-empty 'api_key' string.",
        )
    # Sanity bounds — real TMDB keys are 32-char hex. Reject anything
    # outside [A-Za-z0-9._-] or longer than 256 chars; otherwise a
    # fat-fingered paste of arbitrary content (or a paste of an entire
    # file) would silently land in runtime/secrets.json and break every
    # subsequent TMDB call. Reasonable upper bound; can be relaxed if
    # TMDB ever ships meaningfully-longer keys.
    api_key_clean = api_key.strip()
    if len(api_key_clean) > 256:
        raise HTTPException(
            status_code=400,
            detail="api_key too long (max 256 chars).",
        )
    import re as _re_local
    if not _re_local.match(r'^[A-Za-z0-9._-]+$', api_key_clean):
        raise HTTPException(
            status_code=400,
            detail="api_key contains disallowed characters (allowed: alphanumeric, '.', '_', '-').",
        )

    try:
        secrets_store.set_tmdb_key(api_key_clean)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        _log.exception("Failed to persist TMDB key: %s", e)
        raise HTTPException(status_code=500, detail="Failed to save. See server logs for details.")

    _update_live_server_conf()
    return {"status": "ok", **_tmdb_status()}


# -----------------------------------------------------------------------
# IGDB (Twitch dev app) Client ID + Client Secret
# Same precedence-free model as TMDB: only runtime/secrets.json. Two
# fields, both required to be useful — the IGDB enricher needs both
# to mint OAuth tokens against Twitch.
# -----------------------------------------------------------------------


def _igdb_status() -> dict:
    """Return whether IGDB credentials are configured. Never returns
    raw values; only masked previews."""
    creds = secrets_store.get_igdb_credentials()
    if creds is None:
        return {
            "set": False,
            "client_id_masked": None,
            "client_secret_masked": None,
        }
    cid, sec = creds
    return {
        "set": True,
        "client_id_masked": secrets_store.mask_key(cid),
        "client_secret_masked": secrets_store.mask_key(sec),
    }


@router.get("/igdb")
def get_igdb_status():
    """Return whether IGDB credentials are currently configured.
    NEVER returns raw values."""
    return _igdb_status()


@router.post("/igdb", dependencies=[_AK])
async def set_igdb_credentials_endpoint(request: Request):
    """Save new IGDB Client ID + Client Secret to runtime/secrets.json.

    Body: {"client_id": "<id>", "client_secret": "<secret>"}

    Both required. Atomic write at 0600 perms. Clears the cached
    OAuth token so the next IGDB call re-mints with the new
    credentials immediately — no restart needed.
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object.")
    cid = body.get("client_id")
    sec = body.get("client_secret")
    if not isinstance(cid, str) or not cid.strip():
        raise HTTPException(status_code=400, detail="client_id required.")
    if not isinstance(sec, str) or not sec.strip():
        raise HTTPException(status_code=400, detail="client_secret required.")
    cid_clean = cid.strip()
    sec_clean = sec.strip()
    # Sanity bounds — Twitch app credentials are short alnum; cap +
    # constrain to alnum so a fat-fingered paste of a JSON blob can't
    # silently corrupt secrets.json.
    import re as _re_local
    for label, val in (("client_id", cid_clean), ("client_secret", sec_clean)):
        if len(val) > 256:
            raise HTTPException(status_code=400, detail=f"{label} too long (max 256 chars).")
        if not _re_local.match(r'^[A-Za-z0-9._-]+$', val):
            raise HTTPException(
                status_code=400,
                detail=f"{label} contains disallowed characters (allowed: alphanumeric, '.', '_', '-').",
            )

    try:
        secrets_store.set_igdb_credentials(cid_clean, sec_clean)
        # Wipe the cached OAuth token — it was minted with the OLD
        # secret and would still be valid for hours otherwise. Force
        # a re-mint on the next IGDB call so we know rotation
        # actually took effect.
        secrets_store.clear_igdb_token_cache()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        _log.exception("Failed to persist IGDB credentials: %s", e)
        raise HTTPException(status_code=500, detail="Failed to save. See server logs for details.")
    return {"status": "ok", **_igdb_status()}


@router.delete("/igdb", dependencies=[_AK])
def delete_igdb_credentials_endpoint():
    """Remove the IGDB credentials (and cached token) from
    runtime/secrets.json. After this call IGDB enrichment will
    fail until new credentials are set."""
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        secrets_store.clear_igdb_credentials()
    except Exception as e:
        _log.exception("Failed to clear IGDB credentials: %s", e)
        raise HTTPException(status_code=500, detail="Failed to clear. See server logs for details.")
    return {"status": "ok", **_igdb_status()}


# -----------------------------------------------------------------------
# IMVDb (music-video info) app key — same env > secrets.json > main_config
# model as TMDB. Powers krevon/music_video_enricher.py.
# -----------------------------------------------------------------------


def _imvdb_status() -> dict:
    import os
    env_key = os.environ.get("KREVON_IMVDB_API_KEY")
    secrets_key = secrets_store.get_imvdb_key()
    main_config_key = None
    try:
        raw = StationManager().station_io.load_main_config() or {}
        rk = raw.get("imvdb_api_key")
        if isinstance(rk, str) and rk.strip():
            main_config_key = rk.strip()
    except Exception as e:  # noqa: BLE001
        _log.warning("Could not inspect main_config for IMVDb key: %s", e)
    if env_key:
        effective, source = env_key, "env"
    elif secrets_key:
        effective, source = secrets_key, "secrets_file"
    elif main_config_key:
        effective, source = main_config_key, "main_config"
    else:
        effective, source = None, "none"
    return {
        "set": effective is not None,
        "source": source,
        "masked": secrets_store.mask_key(effective),
        "also_in_main_config": bool(main_config_key) and source != "main_config",
        "also_in_secrets_file": bool(secrets_key) and source != "secrets_file",
        "env_override_active": bool(env_key),
    }


def _update_live_imvdb_conf() -> None:
    import os
    try:
        sm = StationManager()
    except Exception as e:  # noqa: BLE001
        _log.warning("Could not refresh server_conf (imvdb): %s", e)
        return
    env_key = os.environ.get("KREVON_IMVDB_API_KEY")
    secrets_key = secrets_store.get_imvdb_key()
    main_cfg_key = None
    try:
        raw = sm.station_io.load_main_config() or {}
        mk = raw.get("imvdb_api_key")
        if isinstance(mk, str) and mk.strip():
            main_cfg_key = mk.strip()
    except Exception:  # noqa: BLE001
        pass
    sm.server_conf["imvdb_api_key"] = env_key or secrets_key or main_cfg_key or ""


@router.get("/imvdb")
def get_imvdb_status():
    """Whether an IMVDb key is configured + where it's from. Never the raw key."""
    return _imvdb_status()


@router.post("/imvdb", dependencies=[_AK])
async def set_imvdb_key_endpoint(request: Request):
    """Save a new IMVDb app key to runtime/secrets.json.
    Body: {"api_key": "<key>"}."""
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    api_key = body.get("api_key") if isinstance(body, dict) else None
    if not isinstance(api_key, str) or not api_key.strip():
        raise HTTPException(
            status_code=400,
            detail="Body must include a non-empty 'api_key' string.")
    api_key_clean = api_key.strip()
    if len(api_key_clean) > 256:
        raise HTTPException(status_code=400, detail="api_key too long (max 256 chars).")
    import re as _re_local
    if not _re_local.match(r'^[A-Za-z0-9._-]+$', api_key_clean):
        raise HTTPException(
            status_code=400,
            detail="api_key contains disallowed characters (allowed: alphanumeric, '.', '_', '-').")
    try:
        secrets_store.set_imvdb_key(api_key_clean)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        _log.exception("Failed to persist IMVDb key: %s", e)
        raise HTTPException(status_code=500, detail="Failed to save. See server logs for details.")
    _update_live_imvdb_conf()
    return {"status": "ok", **_imvdb_status()}


@router.delete("/imvdb", dependencies=[_AK])
def delete_imvdb_key():
    """Remove the IMVDb key from runtime/secrets.json."""
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        secrets_store.clear_imvdb_key()
    except Exception as e:  # noqa: BLE001
        _log.exception("Failed to clear IMVDb key: %s", e)
        raise HTTPException(status_code=500, detail="Failed to clear. See server logs for details.")
    _update_live_imvdb_conf()
    return {"status": "ok", **_imvdb_status()}


# -----------------------------------------------------------------------
# TheTVDB v4 API key — same env > secrets.json > main_config model.
# Third opinion in the episode title-match escalation
# (krevon/episode_title_match.py).
# -----------------------------------------------------------------------


def _tvdb_status() -> dict:
    import os
    env_key = os.environ.get("KREVON_TVDB_API_KEY")
    secrets_key = secrets_store.get_tvdb_key()
    main_config_key = None
    try:
        raw = StationManager().station_io.load_main_config() or {}
        rk = raw.get("tvdb_api_key")
        if isinstance(rk, str) and rk.strip():
            main_config_key = rk.strip()
    except Exception as e:  # noqa: BLE001
        _log.warning("Could not inspect main_config for TVDB key: %s", e)
    if env_key:
        effective, source = env_key, "env"
    elif secrets_key:
        effective, source = secrets_key, "secrets_file"
    elif main_config_key:
        effective, source = main_config_key, "main_config"
    else:
        effective, source = None, "none"
    return {
        "set": effective is not None,
        "source": source,
        "masked": secrets_store.mask_key(effective),
        "also_in_main_config": bool(main_config_key) and source != "main_config",
        "also_in_secrets_file": bool(secrets_key) and source != "secrets_file",
        "env_override_active": bool(env_key),
    }


def _update_live_tvdb_conf() -> None:
    import os
    try:
        sm = StationManager()
    except Exception as e:  # noqa: BLE001
        _log.warning("Could not refresh server_conf (tvdb): %s", e)
        return
    env_key = os.environ.get("KREVON_TVDB_API_KEY")
    secrets_key = secrets_store.get_tvdb_key()
    main_cfg_key = None
    try:
        raw = sm.station_io.load_main_config() or {}
        mk = raw.get("tvdb_api_key")
        if isinstance(mk, str) and mk.strip():
            main_cfg_key = mk.strip()
    except Exception:  # noqa: BLE001
        pass
    sm.server_conf["tvdb_api_key"] = env_key or secrets_key or main_cfg_key or ""
    # A key change invalidates any cached TVDB bearer token.
    try:
        from krevon.episode_title_match import _TVDB_STATE
        _TVDB_STATE["token"] = None
    except Exception:  # noqa: BLE001
        pass


@router.get("/tvdb")
def get_tvdb_status():
    """Whether a TVDB key is configured + where it's from. Never the raw key."""
    return _tvdb_status()


@router.post("/tvdb", dependencies=[_AK])
async def set_tvdb_key_endpoint(request: Request):
    """Save a new TheTVDB v4 API key to runtime/secrets.json.
    Body: {"api_key": "<key>"}."""
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    api_key = body.get("api_key") if isinstance(body, dict) else None
    if not isinstance(api_key, str) or not api_key.strip():
        raise HTTPException(
            status_code=400,
            detail="Body must include a non-empty 'api_key' string.")
    api_key_clean = api_key.strip()
    if len(api_key_clean) > 256:
        raise HTTPException(status_code=400, detail="api_key too long (max 256 chars).")
    import re as _re_local
    if not _re_local.match(r'^[A-Za-z0-9._-]+$', api_key_clean):
        raise HTTPException(
            status_code=400,
            detail="api_key contains disallowed characters (allowed: alphanumeric, '.', '_', '-').")
    try:
        secrets_store.set_tvdb_key(api_key_clean)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        _log.exception("Failed to persist TVDB key: %s", e)
        raise HTTPException(status_code=500, detail="Failed to save. See server logs for details.")
    _update_live_tvdb_conf()
    return {"status": "ok", **_tvdb_status()}


@router.delete("/tvdb", dependencies=[_AK])
def delete_tvdb_key():
    """Remove the TVDB key from runtime/secrets.json."""
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        secrets_store.clear_tvdb_key()
    except Exception as e:  # noqa: BLE001
        _log.exception("Failed to clear TVDB key: %s", e)
        raise HTTPException(status_code=500, detail="Failed to clear. See server logs for details.")
    _update_live_tvdb_conf()
    return {"status": "ok", **_tvdb_status()}


# -----------------------------------------------------------------------
# Discogs (music-video album + label) personal access token — same
# env > secrets.json > main_config model. PRIMARY album/label source for
# krevon/music_video_enricher.py (MusicBrainz is the fallback).
# -----------------------------------------------------------------------


def _discogs_status() -> dict:
    import os
    env_key = os.environ.get("KREVON_DISCOGS_TOKEN")
    secrets_key = secrets_store.get_discogs_token()
    main_config_key = None
    try:
        raw = StationManager().station_io.load_main_config() or {}
        rk = raw.get("discogs_token")
        if isinstance(rk, str) and rk.strip():
            main_config_key = rk.strip()
    except Exception as e:  # noqa: BLE001
        _log.warning("Could not inspect main_config for Discogs token: %s", e)
    if env_key:
        effective, source = env_key, "env"
    elif secrets_key:
        effective, source = secrets_key, "secrets_file"
    elif main_config_key:
        effective, source = main_config_key, "main_config"
    else:
        effective, source = None, "none"
    return {
        "set": effective is not None,
        "source": source,
        "masked": secrets_store.mask_key(effective),
        "also_in_main_config": bool(main_config_key) and source != "main_config",
        "also_in_secrets_file": bool(secrets_key) and source != "secrets_file",
        "env_override_active": bool(env_key),
    }


def _update_live_discogs_conf() -> None:
    import os
    try:
        sm = StationManager()
    except Exception as e:  # noqa: BLE001
        _log.warning("Could not refresh server_conf (discogs): %s", e)
        return
    env_key = os.environ.get("KREVON_DISCOGS_TOKEN")
    secrets_key = secrets_store.get_discogs_token()
    main_cfg_key = None
    try:
        raw = sm.station_io.load_main_config() or {}
        mk = raw.get("discogs_token")
        if isinstance(mk, str) and mk.strip():
            main_cfg_key = mk.strip()
    except Exception:  # noqa: BLE001
        pass
    sm.server_conf["discogs_token"] = env_key or secrets_key or main_cfg_key or ""


@router.get("/discogs")
def get_discogs_status():
    """Whether a Discogs token is configured + where it's from. Never raw."""
    return _discogs_status()


@router.post("/discogs", dependencies=[_AK])
async def set_discogs_key_endpoint(request: Request):
    """Save a new Discogs personal access token to runtime/secrets.json.
    Body: {"api_key": "<token>"}."""
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.")
    api_key = body.get("api_key") if isinstance(body, dict) else None
    if not isinstance(api_key, str) or not api_key.strip():
        raise HTTPException(
            status_code=400,
            detail="Body must include a non-empty 'api_key' string.")
    api_key_clean = api_key.strip()
    if len(api_key_clean) > 256:
        raise HTTPException(status_code=400, detail="api_key too long (max 256 chars).")
    import re as _re_local
    if not _re_local.match(r'^[A-Za-z0-9._-]+$', api_key_clean):
        raise HTTPException(
            status_code=400,
            detail="api_key contains disallowed characters (allowed: alphanumeric, '.', '_', '-').")
    try:
        secrets_store.set_discogs_token(api_key_clean)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        _log.exception("Failed to persist Discogs token: %s", e)
        raise HTTPException(status_code=500, detail="Failed to save. See server logs for details.")
    _update_live_discogs_conf()
    return {"status": "ok", **_discogs_status()}


@router.delete("/discogs", dependencies=[_AK])
def delete_discogs_key():
    """Remove the Discogs token from runtime/secrets.json."""
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        secrets_store.clear_discogs_token()
    except Exception as e:  # noqa: BLE001
        _log.exception("Failed to clear Discogs token: %s", e)
        raise HTTPException(status_code=500, detail="Failed to clear. See server logs for details.")
    _update_live_discogs_conf()
    return {"status": "ok", **_discogs_status()}


# What Krevon has stored from TMDB: how old it is, and the way to remove
# it (release review 2026-11-28). TMDB's terms allow six months; a refresh
# keeps it younger while a key is set. Without a key nothing is refreshed
# and nothing is removed, so removing is this explicit action.

@router.get("/tmdb/data", dependencies=[_AK])
def get_tmdb_data_status():
    """How much TMDB data is kept, the age of the oldest, and whether
    the refresh is waiting for something."""
    from krevon import tmdb_refresh
    return tmdb_refresh.status()


@router.delete("/tmdb/data", dependencies=[_AK])
def clear_tmdb_data():
    """Remove the details and artwork that came from TMDB. Media files,
    hand-entered details, uploaded artwork and schedules are not touched
    (see tmdb_refresh.clear_tmdb_data for the exact scope)."""
    from krevon.server.api.role_guard import require_master
    require_master()
    from krevon import tmdb_refresh
    try:
        removed = tmdb_refresh.clear_tmdb_data()
    except Exception as e:
        _log.exception("Failed to clear TMDB data: %s", e)
        raise HTTPException(status_code=500, detail="Failed to clear. See server logs for details.")
    return {"status": "ok", "removed": removed, **tmdb_refresh.status()}


@router.delete("/tmdb", dependencies=[_AK])
def delete_tmdb_key():
    """Remove the TMDB key from runtime/secrets.json.

    Does NOT touch main_config.json - if a legacy key is still there
    the user has to remove it manually, which the UI prompts them to
    do. After this call the effective key falls back to whatever the
    precedence chain produces next (env var or main_config value).
    """
    from krevon.server.api.role_guard import require_master
    require_master()
    try:
        secrets_store.clear_tmdb_key()
    except Exception as e:
        _log.exception("Failed to clear TMDB key: %s", e)
        raise HTTPException(status_code=500, detail="Failed to clear. See server logs for details.")

    _update_live_server_conf()
    return {"status": "ok", **_tmdb_status()}
