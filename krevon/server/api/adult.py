"""Adult Channels — PIN-gated admin API.

A walled-off content silo. The /static/adult.html page is the only
admin surface; this module provides:

* PIN setup (one-time when adult_pin is empty in main_config)
* PIN unlock → returns a short-lived token
* PIN change (requires current PIN)
* Gated CRUD endpoints for the adult library + adult-loop stations

Tokens live ONLY in this module's in-process memory + are returned to
the client; the client holds them in JS memory (NOT sessionStorage)
so closing the tab forces re-entry. TTL is 60 minutes from issue;
expired tokens get rejected with 401.

Soft rate limit: 5 wrong PIN attempts per IP within a 60-second window
locks that IP out for 60 seconds. Resets on successful unlock.

See docs/Krevon-Adult-Channels-Kickoff.md for the full spec.
"""
from __future__ import annotations

import logging
import secrets as _secrets
import threading
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel

from krevon.station_manager import StationManager
from krevon.station_io import StationIO

router = APIRouter(prefix="/system/adult", tags=["adult"])

_log = logging.getLogger("Krevon.adult")

# Token TTL — re-prompt happens on every page visit so this is just
# the worst-case "tab left open" window before the next API call has
# to re-auth. 60 minutes is generous; tighten later if needed.
_TOKEN_TTL_SECONDS = 60 * 60

# Adult PIN rate-limit via the shared AttemptLimiter primitive
# (krevon/server/api/_rate_limit.py). 5 wrong attempts within a 60s
# sliding window per IP → 60s lockout. Tight because the keyspace
# is small (4-digit PIN); a real attacker hitting this with a script
# would burn through in seconds without the cap.
from krevon.server.api._rate_limit import AttemptLimiter, client_ip as _client_ip

_PIN_LIMIT = AttemptLimiter(
    max_failures=5,
    window_seconds=60,
    lockout_seconds=60,
    name="failed PIN attempt",
)

_lock = threading.Lock()
# token → expires_at (epoch seconds)
_active_tokens: Dict[str, float] = {}


def _now() -> float:
    return time.time()


def _issue_token() -> Dict[str, Any]:
    token = _secrets.token_urlsafe(32)
    expires_at = _now() + _TOKEN_TTL_SECONDS
    with _lock:
        _active_tokens[token] = expires_at
    return {"token": token, "expires_at": expires_at}


def _validate_token(token: Optional[str]) -> bool:
    """True if token is non-empty + still valid. Side-effect: removes
    expired tokens from the store."""
    if not token:
        return False
    with _lock:
        # Sweep expired tokens lazily on every check.
        now = _now()
        stale = [t for t, exp in _active_tokens.items() if exp <= now]
        for t in stale:
            del _active_tokens[t]
        return token in _active_tokens


def _get_main_config() -> dict:
    sio = StationIO()
    return sio.load_main_config() or {}


_adult_migration_done = False


def _migrate_adult_pin_if_needed() -> None:
    """One-time migration: pull adult_pin out of main_config.json into
    the 0600 secrets store. Idempotent + cached so it only runs once
    per process. Was added 2026-05-03 — earlier installs stored the
    PIN in main_config which leaks into backups + git pastes."""
    global _adult_migration_done
    if _adult_migration_done:
        return
    try:
        from krevon import secrets_store as _ss
        sio = StationIO()
        _ss.migrate_adult_pin_from_main_config(sio.main_config_path)
    except Exception as e:  # noqa: BLE001
        _log.warning("adult_pin migration check failed (%s) — continuing", e)
    _adult_migration_done = True


def _save_main_config_field(key: str, value: Any) -> None:
    """Update one field in main_config.json atomically + reload
    StationManager so the change is live without a server restart.

    Uses StationIO.update_main_config which holds a process-wide
    RLock + writes via tempfile.mkstemp + os.replace so concurrent
    writers from other endpoints can't clobber. (Code review
    2026-05-13 P1 #27 — completes the review P2-02 4150bdd fix.)"""
    sio = StationIO()
    try:
        sio.update_main_config(lambda cfg: cfg.__setitem__(key, value))
    except OSError as e:
        raise HTTPException(
            status_code=500,
            detail=f"failed to write main_config.json: {e}",
        )

    try:
        StationManager()._reload_stations()
    except Exception as e:
        _log.warning("StationManager reload after adult-config save failed: %s", e)


# ---------------------------------------------------------------
# Public dependency: gate any endpoint that should require unlock
# ---------------------------------------------------------------


def require_adult_token(
    request: Request,
    token: Optional[str] = Header(None, alias="X-Adult-Token"),
) -> str:
    """FastAPI dependency: gates an adult-management endpoint.

    Two paths in:
      1. Legacy PIN-token path. Caller sends X-Adult-Token from the
         in-page unlock flow. Still used by any non-portal callers
         (none today, but the contract is preserved).
      2. Portal session path. Caller is logged into the portal AND
         the user has the `library.adult.manage` capability OR is
         admin. The portal page no longer prompts for a PIN — your
         account permission IS the gate.

    The TV-side player PIN flow (adult_gate.py — what protects an
    actual channel tune on a real TV in front of guests) is
    UNTOUCHED and stays in place; that's a different surface.
    """
    if _validate_token(token):
        return token  # type: ignore[return-value]
    # Capability bypass.
    try:
        from krevon import auth as kauth
        user = kauth.current_user_from_request(request)
        if user is not None and user.has_capability("library.adult.manage"):
            return "session"
    except Exception:  # noqa: BLE001
        pass
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Adult-PIN unlock or library.adult.manage capability required.",
    )


# ---------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------


class _PinBody(BaseModel):
    pin: str


class _ChangePinBody(BaseModel):
    old_pin: str
    new_pin: str


def _validate_pin_format(pin: str) -> None:
    if not isinstance(pin, str) or len(pin) != 4 or not pin.isdigit():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="PIN must be exactly 4 digits.",
        )


@router.get("/gated-channels")
def adult_gated_channels():
    """List of channel numbers that require an adult PIN before playback.

    Public endpoint (channel numbers themselves aren't secret — admin
    shares them with whoever should have access; the PIN is what gates
    actual playback). Players poll this on startup + on each sync to
    cache the list locally; their tune-to-channel logic checks the
    cache and triggers a PIN overlay before dispatching playback.

    Empty list when adult feature unconfigured (no PIN set or no
    library_roots.adult yet) — players just behave normally."""
    cfg = _get_main_config()
    _migrate_adult_pin_if_needed()
    from krevon import secrets_store as _ss
    has_pin = _ss.has_adult_pin()
    if not has_pin:
        return {"channels": []}
    roots = cfg.get("library_roots") or {}
    adult_root = (roots.get("adult") or "").strip().rstrip("/")
    if not adult_root:
        return {"channels": []}
    sm = StationManager()
    channels: list = []
    for s in (sm.stations or []):
        if (str(s.get("network_type") or "")).lower() != "loop":
            continue
        cd = (s.get("content_dir") or "").strip().rstrip("/")
        if not cd:
            continue
        if cd == adult_root or cd.startswith(adult_root + "/"):
            ch = s.get("channel_number")
            if isinstance(ch, int):
                channels.append(ch)
    return {"channels": sorted(channels)}


@router.get("/status")
def adult_status():
    """Public status — does NOT require token. Tells the page which
    UI state to render: pristine (no PIN yet → setup form), locked
    (PIN configured → unlock form), or — when the page presents a
    valid token — unlocked content. Returns no PIN material."""
    _migrate_adult_pin_if_needed()
    from krevon import secrets_store as _ss
    return {"pin_configured": _ss.has_adult_pin()}


@router.post("/setup-pin")
def adult_setup_pin(body: _PinBody, request: Request):
    """One-time: set the initial PIN. Only callable when no adult PIN
    is set. After this returns OK, every subsequent visit is gated."""
    _migrate_adult_pin_if_needed()
    from krevon import secrets_store as _ss
    if _ss.has_adult_pin():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Adult PIN is already configured. Use change-pin instead.",
        )
    # The first PIN is the household's to choose (an admin or one of its
    # own TVs) — not whoever reaches this endpoint first.
    from krevon import auth as kauth
    kauth.require_admin_or_household_tv(request)
    _validate_pin_format(body.pin)
    try:
        _ss.set_adult_pin(body.pin)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _log.info("Adult PIN configured (initial setup) from %s", _client_ip(request))
    # Auto-issue a token so the page transitions straight from setup
    # to unlocked admin without a redundant round-trip.
    return {"ok": True, **_issue_token()}


@router.post("/unlock")
def adult_unlock(body: _PinBody, request: Request):
    """Validate the PIN. On match: return a token. On mismatch: 401 +
    record the attempt for rate-limiting."""
    ip = _client_ip(request)
    _PIN_LIMIT.check(ip)
    _migrate_adult_pin_if_needed()
    from krevon import secrets_store as _ss
    if not _ss.has_adult_pin():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No adult PIN configured. Use setup-pin first.",
        )
    if not _ss.verify_adult_pin(body.pin or ""):
        _PIN_LIMIT.record(ip, ok=False)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Wrong PIN.",
        )
    _PIN_LIMIT.record(ip, ok=True)
    _log.info("Adult PIN unlock from %s", ip)
    return {"ok": True, **_issue_token()}


@router.post("/change-pin")
def adult_change_pin(body: _ChangePinBody, request: Request):
    """Rotate the PIN. Requires both a valid X-Adult-Token AND the
    current PIN — defense-in-depth so a stolen token alone can't
    permanently lock out the admin by changing the PIN."""
    # Manual token check — using `Depends(require_adult_token)` would
    # be cleaner but it pulls a function param into the OpenAPI body
    # spec for endpoints that also have a JSON body. Keep explicit
    # for this one. (Removed the unused `_token: str = None` param
    # that FastAPI was incorrectly registering as a query parameter
    # — caught by code-review pass 2026-05-03.)
    token = request.headers.get("X-Adult-Token")
    if not _validate_token(token):
        raise HTTPException(status_code=401, detail="Adult-PIN unlock required.")
    _migrate_adult_pin_if_needed()
    from krevon import secrets_store as _ss
    if not _ss.verify_adult_pin(body.old_pin or ""):
        raise HTTPException(status_code=401, detail="Old PIN does not match.")
    _validate_pin_format(body.new_pin)
    try:
        _ss.set_adult_pin(body.new_pin)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # Invalidate all active tokens — anyone else holding an old token
    # has to re-unlock with the new PIN.
    with _lock:
        _active_tokens.clear()
    _log.info("Adult PIN changed from %s", _client_ip(request))
    return {"ok": True, **_issue_token()}


@router.post("/lock")
def adult_lock(request: Request):
    """Drop the caller's token (and all other active tokens — defensive
    since tokens are non-bound to the issuing IP). Forces re-prompt on
    the next page visit. Public so the page's "Lock now" button can
    fire even if the token has just expired."""
    with _lock:
        _active_tokens.clear()
    _log.info("Adult PIN lock requested from %s", _client_ip(request))
    return {"ok": True}


# ---------------------------------------------------------------
# Gated CRUD endpoints (Phase 3) — all require X-Adult-Token
# ---------------------------------------------------------------

from fastapi import Depends


class _LibraryRootBody(BaseModel):
    path: str


class _VisibilityBody(BaseModel):
    show_in_main_admin: bool


class _AdultStationBody(BaseModel):
    network_name: str
    channel_number: int
    content_dir: str
    hidden: bool = True  # default hidden — admin opts in to surfacing
    video_keepaspect: Optional[bool] = None
    panscan: Optional[float] = None
    # Premium-channel scrambling preset. Empty / unset = no effect.
    # Same enum values as station_config_schema.json.
    video_scramble_fx: Optional[str] = None


def _adult_root_or_400() -> str:
    """Read library_roots.adult from main_config; 400 if unset."""
    cfg = _get_main_config()
    roots = cfg.get("library_roots") or {}
    root = (roots.get("adult") or "").strip().rstrip("/")
    if not root:
        raise HTTPException(
            status_code=400,
            detail="library_roots.adult is not configured. Set the path first.",
        )
    return root


def _is_under_adult_root(path: str, adult_root: str) -> bool:
    norm = (path or "").strip().rstrip("/")
    if not norm:
        return False
    return norm == adult_root or norm.startswith(adult_root + "/")


@router.get("/config")
def adult_config(_token: str = Depends(require_adult_token)):
    """Single-call snapshot of everything the unlocked page needs to
    render: library root, visibility toggle, station count summary."""
    cfg = _get_main_config()
    roots = cfg.get("library_roots") or {}
    adult_root = (roots.get("adult") or "").strip()
    return {
        "library_root": adult_root,
        "show_in_main_admin": bool(cfg.get("adult_show_in_main_admin")),
    }


@router.put("/library-root")
def adult_set_library_root(body: _LibraryRootBody,
                           _token: str = Depends(require_adult_token)):
    """Set library_roots.adult to the given path. Triggers a station
    reload so the path takes effect immediately. Doesn't run a
    library scan automatically — caller can hit POST /scan after."""
    import os as _os
    path = (body.path or "").strip().rstrip("/")
    if not path:
        raise HTTPException(status_code=400, detail="path is required")
    if not _os.path.isabs(path):
        raise HTTPException(status_code=400,
                            detail="path must be absolute (start with /)")

    sio = StationIO()

    def _apply(cfg: dict) -> None:
        roots = dict(cfg.get("library_roots") or {})
        roots["adult"] = path
        cfg["library_roots"] = roots

    # Route through StationIO.update_main_config (process-wide
    # RLock + tempfile.mkstemp). Closes the open-coded .tmp
    # clobber pattern this endpoint had. A second review
    # 2026-05-13 caught this as one of the writers the earlier
    # P2-02 sweep missed.
    try:
        sio.update_main_config(_apply)
    except OSError as e:
        raise HTTPException(status_code=500,
                            detail=f"failed to write main_config.json: {e}")

    try:
        StationManager()._reload_stations()
    except Exception as e:
        _log.warning("StationManager reload after adult library_root set failed: %s", e)
    return {"ok": True, "library_root": path}


@router.get("/subfolders")
def adult_subfolders(_token: str = Depends(require_adult_token)):
    """List immediate subfolders of library_roots.adult so the
    station-creation form can offer them as content_dir choices.
    Includes the root itself as the "play everything" option."""
    import os as _os
    root = _adult_root_or_400()
    out = [{"label": "(entire adult root)", "path": root}]
    try:
        for name in sorted(_os.listdir(root)):
            full = _os.path.join(root, name)
            if _os.path.isdir(full):
                out.append({"label": name, "path": full})
    except OSError as e:
        raise HTTPException(
            status_code=500,
            detail=f"could not list subfolders of {root}: {e}",
        )
    return {"root": root, "folders": out}


@router.post("/scan")
def adult_scan(_token: str = Depends(require_adult_token)):
    """Trigger a library scan scoped to the adult category. Synchronous
    for simplicity — the adult tree is typically small + admin clicked
    a button so a brief wait is fine."""
    from krevon import library_scanner as _scanner
    try:
        result = _scanner.LibraryScanner().scan(categories=["adult"])
        return {"ok": True, "result": result}
    except Exception as e:
        _log.exception("adult library scan failed: %s", e)
        raise HTTPException(status_code=500, detail=f"scan failed: {e}")


@router.get("/library/entries")
def adult_library_entries(_token: str = Depends(require_adult_token)):
    """List every adult-category library entry. Caller passes the
    adult token so library_io's default-exclude is bypassed."""
    from krevon.library_io import LibraryIO, ADULT_CATEGORY
    rows = LibraryIO().list_entries(category=ADULT_CATEGORY, limit=0)
    return {"count": len(rows), "entries": rows}


@router.put("/visibility")
def adult_set_visibility(body: _VisibilityBody,
                         _token: str = Depends(require_adult_token)):
    """Flip the global "show adult-loop stations on regular admin
    surfaces" toggle. Default OFF; admin can turn ON to manage adult
    stations alongside regular ones from /static/stations.html."""
    _save_main_config_field("adult_show_in_main_admin", bool(body.show_in_main_admin))
    return {"ok": True, "show_in_main_admin": bool(body.show_in_main_admin)}


# ---------------------------------------------------------------
# Adult-loop station CRUD (gated)
# ---------------------------------------------------------------


def _is_adult_station(station: Dict[str, Any]) -> bool:
    """An "adult station" is any loop station whose content_dir is
    under library_roots.adult. We don't tag a station with a flag —
    it's purely derived from network_type + content_dir membership."""
    if (str(station.get("network_type") or "")).lower() != "loop":
        return False
    content_dir = (station.get("content_dir") or "").strip()
    if not content_dir:
        return False
    cfg = _get_main_config()
    roots = cfg.get("library_roots") or {}
    adult_root = (roots.get("adult") or "").strip().rstrip("/")
    if not adult_root:
        return False
    return _is_under_adult_root(content_dir, adult_root)


@router.get("/stations")
def adult_list_stations(_token: str = Depends(require_adult_token)):
    """List all adult-loop stations (loop stations whose content_dir
    is under library_roots.adult)."""
    sm = StationManager()
    all_stations = sm.stations or []
    adult_stations = [s for s in all_stations if _is_adult_station(s)]
    return {"count": len(adult_stations), "stations": adult_stations}


def _validate_adult_station_body(body: _AdultStationBody, adult_root: str) -> None:
    if not body.network_name or not body.network_name.strip():
        raise HTTPException(status_code=400, detail="network_name is required")
    try:
        ch = int(body.channel_number)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="channel_number must be an integer")
    if ch < 1 or ch > 9999:
        raise HTTPException(status_code=400, detail="channel_number must be 1-9999")
    if not body.content_dir or not body.content_dir.strip():
        raise HTTPException(status_code=400, detail="content_dir is required")
    if not _is_under_adult_root(body.content_dir, adult_root):
        raise HTTPException(
            status_code=400,
            detail=(
                f"content_dir must be under the adult root ({adult_root}). "
                f"Got {body.content_dir!r}."
            ),
        )


@router.post("/stations")
def adult_create_station(body: _AdultStationBody,
                         _token: str = Depends(require_adult_token)):
    """Create a new adult-loop station. content_dir must be under
    library_roots.adult; the station is forced to network_type=loop."""
    adult_root = _adult_root_or_400()
    _validate_adult_station_body(body, adult_root)

    sm = StationManager()
    if sm.station_by_name(body.network_name) is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Station {body.network_name!r} already exists.",
        )

    station_conf: Dict[str, Any] = {
        "network_name": body.network_name.strip(),
        "channel_number": int(body.channel_number),
        "network_type": "loop",
        "content_dir": body.content_dir.strip(),
        "hidden": bool(body.hidden),
    }
    if body.video_keepaspect is not None:
        station_conf["video_keepaspect"] = bool(body.video_keepaspect)
    if body.panscan is not None:
        station_conf["panscan"] = float(body.panscan)
    if body.video_scramble_fx:
        station_conf["video_scramble_fx"] = body.video_scramble_fx.strip()

    success, message, file_path = sm.write_station_config(
        body.network_name.strip(),
        {"station_conf": station_conf},
        is_update=False,
    )
    if not success:
        raise HTTPException(
            status_code=409 if "already" in (message or "").lower() else 400,
            detail=message,
        )
    return {"ok": True, "station_conf": station_conf, "file_path": file_path}


@router.put("/stations/{network_name}")
def adult_update_station(network_name: str, body: _AdultStationBody,
                         _token: str = Depends(require_adult_token)):
    """Update an existing adult-loop station. Backend re-validates
    that the new content_dir stays under the adult root."""
    adult_root = _adult_root_or_400()
    _validate_adult_station_body(body, adult_root)

    sm = StationManager()
    existing = sm.station_by_name(network_name)
    if existing is None:
        raise HTTPException(status_code=404,
                            detail=f"Station {network_name!r} not found.")
    if not _is_adult_station(existing):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Station {network_name!r} is not an adult-loop station; "
                "use the regular Stations admin to edit it."
            ),
        )

    station_conf: Dict[str, Any] = {
        "network_name": body.network_name.strip(),
        "channel_number": int(body.channel_number),
        "network_type": "loop",
        "content_dir": body.content_dir.strip(),
        "hidden": bool(body.hidden),
    }
    if body.video_keepaspect is not None:
        station_conf["video_keepaspect"] = bool(body.video_keepaspect)
    if body.panscan is not None:
        station_conf["panscan"] = float(body.panscan)
    if body.video_scramble_fx:
        station_conf["video_scramble_fx"] = body.video_scramble_fx.strip()

    success, message, file_path = sm.write_station_config(
        network_name,
        {"station_conf": station_conf},
        is_update=True,
    )
    if not success:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "station_conf": station_conf, "file_path": file_path}


@router.delete("/stations/{network_name}")
def adult_delete_station(network_name: str,
                         _token: str = Depends(require_adult_token)):
    """Delete an adult-loop station. Refuses if the station isn't
    an adult-loop one (defense — admin must use the gated page for
    adult, regular page for non-adult)."""
    sm = StationManager()
    existing = sm.station_by_name(network_name)
    if existing is None:
        raise HTTPException(status_code=404,
                            detail=f"Station {network_name!r} not found.")
    if not _is_adult_station(existing):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Station {network_name!r} is not an adult-loop station; "
                "use the regular Stations admin to delete it."
            ),
        )
    success, message = sm.delete_station_config(network_name)
    if not success:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message}
