"""HTTP endpoints for the portal login system.

Exposes:
    POST /auth/login       — username + password → session cookie
    POST /auth/logout      — clear cookie + drop session
    GET  /auth/me          — current user identity + caps (200) or 401
    GET  /auth/capabilities — full registry (group + label + id)
    POST /auth/setup       — bootstrap: create the FIRST admin (only
                              callable while there are zero users)

    Admin-only user management (under /auth/users):
    GET    /auth/users                 — list
    POST   /auth/users                 — create
    PUT    /auth/users/{id}            — update fields (incl. password)
    DELETE /auth/users/{id}            — delete

The "auth is online" assumption is checked by every gated route via
`require_*` dependencies in krevon.auth — this file just shapes the
HTTP surface around the store.
"""
from __future__ import annotations

import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from krevon import auth as kauth

router = APIRouter(prefix="/auth", tags=["auth"])
_log = logging.getLogger("KREVONAUTH")


# ---------------------------------------------------------------------------
# Cookie helpers
# ---------------------------------------------------------------------------

def _set_session_cookie(response: JSONResponse, token: str,
                        request: Optional[Request] = None) -> None:
    # Secure flag: KREVON_COOKIE_SECURE if set, otherwise per request —
    # true for a sign-in that arrived over HTTPS, false on the
    # plain-HTTP household LAN (_cookie_secure_flag).
    secure = _cookie_secure_flag(request)
    response.set_cookie(
        key=kauth.COOKIE_NAME,
        value=token,
        max_age=kauth.COOKIE_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        path="/",
        secure=secure,
    )


def _cookie_secure_flag(request: Optional[Request] = None) -> bool:
    import os as _os
    env = (_os.environ.get("KREVON_COOKIE_SECURE") or "").strip().lower()
    if env in {"1", "true", "yes", "on"}:
        return True
    if env in {"0", "false", "no", "off"}:
        return False
    # Per request: a sign-in that arrived over HTTPS (the public address via
    # the Cloudflare tunnel) gets a Secure cookie; plain-HTTP LAN access
    # keeps working (wide review 2026-10-01).
    #
    # There was also a main_config "cookie_secure" read here. The key
    # was never in the schema, so it never reached server_conf and the
    # read never fired; it is gone rather than declared, because one
    # house-wide "always Secure" would break sign-in on the plain-HTTP
    # LAN address. KREVON_COOKIE_SECURE above is the override.
    if request is not None:
        try:
            if request.url.scheme == "https":
                return True
            proto = (request.headers.get("x-forwarded-proto") or "").lower()
            if proto.split(",")[0].strip() == "https":
                return True
            if '"https"' in (request.headers.get("cf-visitor") or ""):
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def _clear_session_cookie(response: JSONResponse) -> None:
    response.delete_cookie(key=kauth.COOKIE_NAME, path="/")


# ---------------------------------------------------------------------------
# Pydantic shapes
# ---------------------------------------------------------------------------

class LoginBody(BaseModel):
    username: str
    password: str


class SetupBody(BaseModel):
    username: str
    password: str = Field(min_length=kauth.MIN_PASSWORD_LENGTH)
    # The one-time code from the server's log (kauth.admin_claim_code).
    claim_code: str = ""


class CreateUserBody(BaseModel):
    username: str
    password: str = Field(min_length=kauth.MIN_PASSWORD_LENGTH)
    role: str = Field(pattern="^(admin|member)$")
    # default_factory so the empty list isn't a shared module-level
    # object across instances. Pydantic v2 mostly handles this safely
    # but explicit factory matches the rest of the codebase + survives
    # any future refactor that subclasses or copies the model.
    capabilities: List[str] = Field(default_factory=list)


class UpdateUserBody(BaseModel):
    username: Optional[str] = None
    role: Optional[str] = Field(default=None, pattern="^(admin|member)$")
    capabilities: Optional[List[str]] = None
    new_password: Optional[str] = Field(default=None, min_length=kauth.MIN_PASSWORD_LENGTH)


# ---------------------------------------------------------------------------
# Public endpoints (no auth required)
# ---------------------------------------------------------------------------

@router.get("/capabilities")
def list_capabilities():
    """Registry of capabilities + presets — used by the admin user-edit
    UI to render the checklist. Public so the login page can also
    show "you'll see X tabs" hints if we ever want them."""
    return {
        "capabilities": kauth.CAPABILITIES,
        "presets": kauth.PRESETS,
    }


def _is_player_box() -> bool:
    """True when this box is configured as a downstream player. Used
    to suppress the local bootstrap-admin flow — players sync the
    user list from master, they never own it."""
    try:
        from krevon.station_manager import StationManager
        role = (StationManager().server_conf.get("role") or "").lower()
        return role == "player"
    except Exception:  # noqa: BLE001
        return False


@router.get("/needs_setup")
def needs_setup():
    """True only on master/standalone with zero users — the login page
    pivots to the bootstrap-admin form. On a player we always return
    false: players inherit users from master via the sync flow, so a
    local admin must never be created (it would diverge from master).
    A player with no users yet just shows a normal login that will
    fail until the next sync brings the file over."""
    if _is_player_box():
        return {"needs_setup": False}
    needed = not kauth.has_any_admin()
    if needed:
        kauth.admin_claim_code()   # make sure it is in the log
    return {"needs_setup": needed, "claim_code_required": needed}


@router.post("/setup")
def setup_first_admin(body: SetupBody, request: Request):
    """Create the very first admin account. Only callable on
    master/standalone while there are zero users — once an admin
    exists OR this is a player, 409."""
    if _is_player_box():
        raise HTTPException(
            status_code=409,
            detail="this box is a player — accounts are managed on master",
        )
    if kauth.has_any_admin():
        raise HTTPException(status_code=409, detail="setup already complete")
    # Whoever creates the first admin owns the server, so it takes the
    # claim code from the server's own log — not just being first to the
    # page (release review 2026-11-28). Wrong guesses are rate-limited.
    ip = _client_ip(request)
    _CLAIM_LIMIT.check(ip)
    if not kauth.verify_admin_claim_code(body.claim_code):
        _CLAIM_LIMIT.record(ip, ok=False)
        raise HTTPException(
            status_code=403,
            detail="Claim code missing or wrong. It is printed in the "
                   "server's log (search for \"claim code\").",
        )
    _CLAIM_LIMIT.record(ip, ok=True)
    try:
        u = kauth.create_user(body.username, body.password, role="admin",
                              capabilities=[])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # Auto-login after setup so the operator lands on the portal.
    token = kauth.create_session(u.id)
    kauth.touch_last_login(u.id)
    resp = JSONResponse({"ok": True, "user": u.to_dict()})
    _set_session_cookie(resp, token, request)
    return resp


@router.get("/users-snapshot")
def users_snapshot(request: Request):
    """Master → player sync endpoint. Returns the raw users.json so a
    player can replicate the user list locally and validate logins
    without round-tripping to master.

    Gated by `X-Krevon-Media-Auth` (the existing M2M shared secret
    used by player→master /media/* calls). Players already carry
    the secret; admins on master who want to inspect can also pass
    it. Returns password hashes (PBKDF2-600k+salt) — strong but not
    magic — so we don't want them anonymously exfiltrable on a
    single LAN-reachable URL. Hardened 2026-05-03.

    FAIL-CLOSED if the media secret hasn't been bootstrapped yet
    (fresh master before secrets_store init): refuses the request
    with 503. Was previously fail-OPEN in that window — the
    `if expected:` guard skipped the auth check entirely when the
    secret was empty/None, leaking hashes to anyone on LAN. Fixed
    2026-05-05 after review (P1).
    """
    from krevon import secrets_store
    expected = secrets_store.get_media_access_secret()
    if not expected:
        # No secret configured = master not finished bootstrapping (or
        # someone wiped runtime/secrets.json). Refuse — sharing hashes
        # without auth is never the right answer.
        raise HTTPException(
            status_code=503,
            detail=(
                "Master is not finished provisioning (no media access "
                "secret yet). Player sync will retry; admins can verify "
                "secret bootstrap completed."
            ),
        )
    provided = request.headers.get("X-Krevon-Media-Auth")
    # Constant-time compare to avoid leaking via response-time delta.
    import hmac as _hmac
    if not provided or not _hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="missing or invalid X-Krevon-Media-Auth")
    raw = kauth._load_users_raw()  # noqa: SLF001
    users = (raw.get("users") or [])
    # Strip any keys we never want to ship even on a trusted LAN —
    # keep username, role, capabilities, hashes (needed for verify),
    # created/last_login timestamps for display.
    cleaned = []
    for u in users:
        if not isinstance(u, dict):
            continue
        cleaned.append({
            "id": u.get("id"),
            "username": u.get("username"),
            "role": u.get("role"),
            "capabilities": u.get("capabilities") or [],
            "password_hash": u.get("password_hash"),
            "created": u.get("created") or 0,
            "last_login": u.get("last_login") or 0,
        })
    return {"users": cleaned}


# Login rate-limit via the shared AttemptLimiter primitive
# (krevon/server/api/_rate_limit.py). 8 wrong attempts within 10 min
# triggers a 5 min lockout. PBKDF2 already adds ~0.5s per attempt as
# a baseline defense; this layer caps the long-tail brute-force case.
from krevon.server.api._rate_limit import AttemptLimiter, client_ip as _client_ip

_LOGIN_LIMIT = AttemptLimiter(
    max_failures=8,
    window_seconds=600,            # 10 min
    lockout_seconds=300,           # 5 min
    name="failed sign-in attempt",
)
# Wrong claim codes when creating the first admin. On top of this per-
# address limit, kauth replaces the code itself after a run of misses.
_CLAIM_LIMIT = AttemptLimiter(
    max_failures=5,
    window_seconds=600,
    lockout_seconds=600,
    name="wrong admin claim code",
)


@router.post("/login")
def login(body: LoginBody, request: Request):
    ip = _client_ip(request)
    _LOGIN_LIMIT.check(ip)
    user = kauth.verify_password(body.username, body.password)
    if user is None:
        _LOGIN_LIMIT.record(ip, ok=False)
        # Generic message — don't leak which half was wrong.
        raise HTTPException(status_code=401, detail="invalid credentials")
    _LOGIN_LIMIT.record(ip, ok=True)
    # Sessions are PER DEVICE (2026-09-25: signing in on one
    # computer must not sign the user out everywhere else). The old
    # purge-all-on-login predates sliding expiry; hygiene is handled
    # by _purge_expired on every create + a per-user concurrent-
    # session cap inside create_session. Password change/reset still
    # expires every session — that one is a security boundary.
    token = kauth.create_session(user.id)
    kauth.touch_last_login(user.id)
    resp = JSONResponse({"ok": True, "user": user.to_dict()})
    _set_session_cookie(resp, token, request)
    return resp


@router.post("/logout")
def logout(request: Request):
    token = request.cookies.get(kauth.COOKIE_NAME)
    if token:
        kauth.destroy_session(token)
    resp = JSONResponse({"ok": True})
    _clear_session_cookie(resp)
    return resp


@router.get("/me")
def me(request: Request):
    user = kauth.current_user_from_request(request)
    if user is None:
        raise HTTPException(status_code=401, detail="not logged in")
    return {"user": user.to_dict()}


# ---------------------------------------------------------------------------
# Admin-only user management
# ---------------------------------------------------------------------------

@router.get("/users")
def list_users(_admin = Depends(kauth.require_admin)):
    return {"users": [u.to_dict() for u in kauth.list_users()]}


@router.post("/users")
def create_user(body: CreateUserBody, _admin = Depends(kauth.require_admin)):
    try:
        u = kauth.create_user(body.username, body.password, body.role,
                              body.capabilities)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _push_users_sync_to_fleet()
    return {"user": u.to_dict()}


def _push_users_sync_to_fleet() -> None:
    """Fan out a /system/sync-from-master POST to every known player
    so they pull the freshly-updated users.json immediately. Without
    this, a deleted/demoted user keeps a working session on every
    player for up to an hour until the next scheduled sync.

    Runs in a daemon thread so admin user-mutation requests don't
    block on N HTTP roundtrips. Errors are best-effort logged; a
    player that's offline will catch up on its own next sync.
    """
    import threading
    def _run():
        try:
            from krevon import fleet_monitor
            monitor = fleet_monitor.get_singleton()
            if monitor is None:
                return
            snap = monitor.snapshot() or {}
            players = snap.get("players") or []
            import requests as _r
            for p in players:
                ip = p.get("ip")
                port = p.get("port") or 7979
                if not ip:
                    continue
                try:
                    _r.post(f"http://{ip}:{port}/system/sync-from-master",
                            timeout=(3, 30))
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            _log.warning("user-sync push failed: %s", e)
    threading.Thread(target=_run, daemon=True,
                     name="krevon-users-push").start()


@router.put("/users/{user_id}")
def update_user(user_id: str, body: UpdateUserBody,
                admin = Depends(kauth.require_admin)):
    # Refuse to demote yourself out of admin if you're the only one —
    # avoids locking the operator out by accident.
    if user_id == admin.id and body.role == "member":
        admins = [u for u in kauth.list_users() if u.role == "admin"]
        if len(admins) <= 1:
            raise HTTPException(status_code=400,
                                detail="cannot demote the last admin")
    try:
        u = kauth.update_user(
            user_id,
            username=body.username,
            role=body.role,
            capabilities=body.capabilities,
            new_password=body.new_password,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="user not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _push_users_sync_to_fleet()
    return {"user": u.to_dict()}


@router.delete("/users/{user_id}")
def delete_user(user_id: str, admin = Depends(kauth.require_admin)):
    if user_id == admin.id:
        raise HTTPException(status_code=400, detail="cannot delete yourself")
    try:
        kauth.delete_user(user_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="user not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _push_users_sync_to_fleet()
    return {"ok": True}
