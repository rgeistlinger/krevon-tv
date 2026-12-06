"""Krevon portal authentication + capability system.

Two roles:
    - "admin"   → implicit access to everything, only role that can
                  manage users + access hard-gated admin-only pages
                  (e.g. /static/player_channels.html on a player).
    - "member"  → access only to the capabilities admin granted them.

Storage layout:
    runtime/users.json     — canonical user list (master). Synced to
                             players via the existing master-sync flow
                             so login works locally on each box.
    runtime/sessions.json  — opaque session-token → (user_id, expiry)
                             map. Persisted so a restart doesn't log
                             everyone out. Tokens are random URL-safe
                             32-byte secrets; we only ever compare for
                             equality.

Password hashing: stdlib `hashlib.pbkdf2_hmac` with SHA-256, 600k
iterations (current OWASP guidance). Salt is 16 random bytes, both
salt + hash are stored as `pbkdf2$<iterations>$<salt_b64>$<hash_b64>`.
No external deps (bcrypt would force a container rebuild today;
pbkdf2 is good-enough for household scale + can be migrated later).

Capability model:
    A capability is a string id like "watch.guide" or "library.stations.edit".
    The registry below is the single source of truth — both the route
    decorators and the admin user-edit page consume it via /auth/capabilities.
    Admin always satisfies every capability check; members must have the
    specific cap in their `capabilities` list.

Usage from a route:
    from krevon.auth import require_capability
    @router.get("/some-admin-thing", dependencies=[Depends(require_capability("library.stations.edit"))])

Or for whole-router scope add the dependency in `include_router`. Routes
that need admin specifically use `require_admin` instead.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

_log = logging.getLogger("KREVONAUTH")

USERS_PATH = "runtime/users.json"
SESSIONS_PATH = "runtime/sessions.json"

# Cookie config. Path "/" so portal pages on any URL prefix can read it.
# HttpOnly so JS can't exfiltrate; the portal calls /auth/me to discover
# its own identity instead of reading the cookie. SameSite=Lax keeps it
# usable for top-level navigations across the LAN; we don't need POSTs
# from third-party origins to carry it.
COOKIE_NAME = "krevon_session"
COOKIE_MAX_AGE_SECONDS = 30 * 24 * 3600   # 30-day sliding window
SESSION_REFRESH_INTERVAL = 6 * 3600       # only re-touch sessions every 6h

PBKDF2_ITERATIONS = 600_000
PBKDF2_DIGEST = "sha256"

# ---------------------------------------------------------------------------
# Capability registry
# ---------------------------------------------------------------------------
# Each entry: id, label (admin UI), group (admin UI section).
# Order here is the order the admin checklist renders. Adding a new
# protected route means: (a) add the cap here, (b) decorate the route
# with require_capability("..."), (c) add data-cap="..." on the nav
# link if it should hide for unprivileged members.
CAPABILITIES: List[Dict[str, str]] = [
    # --- Watch (default for new members) ---------------------------------
    {"id": "watch.guide",         "label": "View guide",                "group": "Watch"},
    {"id": "watch.change_channel","label": "Change channel from portal","group": "Watch"},
    {"id": "watch.remote",        "label": "Use the on-screen remote",  "group": "Watch"},
    {"id": "watch.livetv",        "label": "Watch live TV stream",      "group": "Watch"},

    # --- Premium ---------------------------------------------------------
    {"id": "premium.ppv.browse",  "label": "Browse PPV",                "group": "Premium"},
    {"id": "premium.ppv.rent",    "label": "Rent PPV",                  "group": "Premium"},
    {"id": "premium.games.browse","label": "Browse Games",              "group": "Premium"},
    {"id": "premium.games.rent",  "label": "Rent Games",                "group": "Premium"},
    {"id": "premium.music.browse","label": "Browse Music",              "group": "Premium"},

    # --- Library & Content (Manage nav group) ----------------------------
    {"id": "library.browse",          "label": "Browse library",        "group": "Library & Content"},
    {"id": "library.stations.view",   "label": "View stations",         "group": "Library & Content"},
    {"id": "library.stations.edit",   "label": "Edit stations",         "group": "Library & Content"},
    {"id": "library.schedule.view",   "label": "View schedule",         "group": "Library & Content"},
    {"id": "library.schedule.edit",   "label": "Edit schedule",         "group": "Library & Content"},
    {"id": "library.programming",     "label": "Programming overrides", "group": "Library & Content"},
    {"id": "library.sequences",       "label": "Sequences",             "group": "Library & Content"},
    {"id": "library.genres",          "label": "Genres",                "group": "Library & Content"},
    {"id": "library.adult.manage",    "label": "Manage Adult Stations", "group": "Library & Content"},

    # --- System ---------------------------------------------------------
    {"id": "system.features",     "label": "Features toggles",          "group": "System"},
    {"id": "system.livetv",       "label": "Live TV settings",          "group": "System"},
    {"id": "system.ppv",          "label": "PPV stream settings",       "group": "System"},
    {"id": "system.clients",      "label": "Clients",                   "group": "System"},
    {"id": "system.backups",      "label": "Backups",                   "group": "System"},
    {"id": "system.logs",         "label": "Logs",                      "group": "System"},
    {"id": "system.api_keys",     "label": "API Keys",                  "group": "System"},
    {"id": "system.exports",      "label": "Exports (Printable guide)",  "group": "System"},
]
CAPABILITY_IDS = {c["id"] for c in CAPABILITIES}


# Default capability bundles surfaced in the admin user-create UI as
# convenience presets. Users can still hand-pick — these just save
# clicks in the common cases.
PRESETS: Dict[str, List[str]] = {
    "watcher": [
        "watch.guide", "watch.change_channel",
        "watch.remote", "watch.livetv",
    ],
    "household": [
        "watch.guide", "watch.change_channel",
        "watch.remote", "watch.livetv",
        "premium.ppv.browse", "premium.ppv.rent",
        "premium.games.browse", "premium.games.rent",
        "premium.music.browse",
        "library.browse",
    ],
    "power_user": [
        "watch.guide", "watch.change_channel",
        "watch.remote", "watch.livetv",
        "premium.ppv.browse", "premium.ppv.rent",
        "premium.games.browse", "premium.games.rent",
        "premium.music.browse",
        "library.browse",
        "library.stations.view", "library.schedule.view",
        "library.programming", "library.sequences", "library.genres",
    ],
}


# ---------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------

def hash_password(plain: str) -> str:
    """Hash a plaintext password to the stored format."""
    if not isinstance(plain, str) or not plain:
        raise ValueError("password must be a non-empty string")
    salt = secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac(PBKDF2_DIGEST, plain.encode("utf-8"),
                                  salt, PBKDF2_ITERATIONS)
    return "pbkdf2${}${}${}".format(
        PBKDF2_ITERATIONS,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(derived).decode("ascii"),
    )


def verify_password_hash(plain: str, stored: str) -> bool:
    """Constant-time check `plain` against the stored hash format."""
    if not isinstance(plain, str) or not isinstance(stored, str):
        return False
    try:
        scheme, iters_s, salt_b64, hash_b64 = stored.split("$", 3)
    except ValueError:
        return False
    if scheme != "pbkdf2":
        return False
    try:
        iterations = int(iters_s)
        salt = base64.b64decode(salt_b64.encode("ascii"))
        expected = base64.b64decode(hash_b64.encode("ascii"))
    except Exception:
        return False
    derived = hashlib.pbkdf2_hmac(PBKDF2_DIGEST, plain.encode("utf-8"),
                                  salt, iterations)
    return hmac.compare_digest(expected, derived)


# ---------------------------------------------------------------------------
# Atomic JSON read/write helpers
# ---------------------------------------------------------------------------

class AuthStoreError(RuntimeError):
    """users.json / sessions.json exists but couldn't be read."""


def _read_json(path: str, default: Any) -> Any:
    """Only a MISSING file is empty. Any other failure (too many open
    files, a zero-length file after a power cut, a hand-edit typo)
    raises: returning the empty default made "no users" look true —
    every login failed, /auth/setup opened to the internet, and the
    "first admin" overwrote users.json with only itself; one bad
    sessions.json read logged everyone out (review 2026-10-01)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:  # noqa: BLE001
        _log.warning("auth: read %s failed (%s)", path, e)
        raise AuthStoreError(f"{os.path.basename(path)} unreadable: {e}") from e


def _write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".krevon-auth.", dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())   # a power cut must not leave it empty
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:  # noqa: BLE001
            pass
        raise


# ---------------------------------------------------------------------------
# User store
# ---------------------------------------------------------------------------

@dataclass
class User:
    id: str
    username: str
    role: str           # "admin" | "member"
    capabilities: List[str]
    password_hash: str
    created: float
    last_login: float

    def to_dict(self, include_hash: bool = False) -> Dict[str, Any]:
        d = {
            "id": self.id,
            "username": self.username,
            "role": self.role,
            "capabilities": list(self.capabilities),
            "created": self.created,
            "last_login": self.last_login,
        }
        if include_hash:
            d["password_hash"] = self.password_hash
        return d

    def has_capability(self, cap: str) -> bool:
        if self.role == "admin":
            return True
        return cap in self.capabilities


_users_lock = threading.Lock()

# mtime-cached parse of users.json so every gated request doesn't
# stat+read+json-parse the file. Invalidates whenever the on-disk
# mtime changes (covers our own writes via _save_users_raw AND
# external writes from the master-sync code path on player boxes).
_users_cache_lock = threading.Lock()
_users_cache: Optional[Dict[str, Any]] = None
_users_cache_mtime: float = 0.0


def _load_users_raw() -> Dict[str, Any]:
    """Cached read. Returns the parsed `runtime/users.json`. Re-parses
    only when the file's mtime changes, so authenticated requests
    don't pay disk + json cost on every hit."""
    global _users_cache, _users_cache_mtime
    try:
        mtime = os.path.getmtime(USERS_PATH)
    except OSError:
        mtime = 0.0
    with _users_cache_lock:
        if _users_cache is not None and mtime == _users_cache_mtime:
            return _users_cache
        data = _read_json(USERS_PATH, {"users": []})
        if not isinstance(data, dict) or not isinstance(data.get("users"), list):
            # Parsed, but not a user store ('{}', 'null'): same rule —
            # never read as "no users".
            raise AuthStoreError("users.json has no user list")
        _users_cache = data
        _users_cache_mtime = mtime
        return data


def _save_users_raw(data: Dict[str, Any]) -> None:
    global _users_cache, _users_cache_mtime
    _write_json(USERS_PATH, data)
    # Bust the cache so the next read picks up our own write even if
    # the OS reports the same mtime (HFS+/APFS 1s granularity in
    # rare cases). Reset to None forces a fresh read.
    with _users_cache_lock:
        _users_cache = None
        _users_cache_mtime = 0.0


_warned_unknown_caps: set = set()


def _warn_unknown_caps(username: str, unknown: List[str]) -> None:
    """De-duped warning when users.json references caps that no longer
    exist in CAPABILITIES. Useful when someone removes/renames a cap
    in code — surfaces the data-migration debt instead of silently
    stripping caps on the next save."""
    for c in unknown:
        key = (username, c)
        if key in _warned_unknown_caps:
            continue
        _warned_unknown_caps.add(key)
        _log.warning(
            "users.json: user=%s has capability %r that is NOT in the "
            "registry — it will be stripped on next save. If this was a "
            "rename, add a migration; if a removal, update your docs.",
            username, c,
        )


def _user_from_dict(d: Dict[str, Any]) -> Optional[User]:
    try:
        role = d.get("role", "member")
        if role not in ("admin", "member"):
            role = "member"
        caps = d.get("capabilities") or []
        if not isinstance(caps, list):
            caps = []
        # Drop any caps that aren't in the registry — keeps users.json
        # clean across deletions/renames of caps. Warn the first time
        # we see an unknown cap per process so silent capability
        # migration doesn't quietly nuke real data without anyone
        # noticing.
        unknown = [c for c in caps if c not in CAPABILITY_IDS]
        if unknown:
            _warn_unknown_caps(d.get("username") or "?", unknown)
        caps = [c for c in caps if c in CAPABILITY_IDS]
        return User(
            id=str(d["id"]),
            username=str(d["username"]),
            role=role,
            capabilities=caps,
            password_hash=str(d.get("password_hash") or ""),
            created=float(d.get("created") or 0),
            last_login=float(d.get("last_login") or 0),
        )
    except Exception:  # noqa: BLE001
        return None


def list_users() -> List[User]:
    with _users_lock:
        raw = _load_users_raw().get("users") or []
    out = []
    for d in raw:
        u = _user_from_dict(d)
        if u:
            out.append(u)
    return out


def get_user_by_id(user_id: str) -> Optional[User]:
    for u in list_users():
        if u.id == user_id:
            return u
    return None


def get_user_by_username(username: str) -> Optional[User]:
    target = (username or "").strip().lower()
    for u in list_users():
        if u.username.lower() == target:
            return u
    return None


# New and changed passwords (it was 4). Existing shorter passwords keep
# working until they are next changed.
MIN_PASSWORD_LENGTH = 8


def has_any_admin() -> bool:
    return any(u.role == "admin" for u in list_users())


# ---------------------------------------------------------------------------
# Claiming a server that has no admin yet
# ---------------------------------------------------------------------------
# The setup wizard creates the first admin. A server that is set up but has
# no admin (installed before accounts existed, or its users file was removed)
# shows a "create the first admin" form on the sign-in page — and the first
# visitor used to get the account. Now that form needs a one-time code that
# is only written to the server's own log, so it takes access to the machine.

_claim_code: Optional[str] = None
# No 0/O, 1/I/L: read from a log and typed by hand.
_CLAIM_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
_claim_lock = threading.Lock()


def admin_claim_code() -> str:
    """This run's claim code; logs it the first time it is needed."""
    global _claim_code
    with _claim_lock:
        if _claim_code is None:
            raw = "".join(secrets.choice(_CLAIM_ALPHABET) for _ in range(12))
            _claim_code = "-".join(raw[i:i + 4] for i in (0, 4, 8))
            _log.info("=" * 60)
            _log.info("No admin account exists yet. To create one, open the "
                      "sign-in page and enter this claim code: %s", _claim_code)
            _log.info("=" * 60)
        return _claim_code


def _claim_norm(value: str) -> str:
    return "".join(c for c in value.upper() if c.isalnum())


def verify_admin_claim_code(provided: Optional[str]) -> bool:
    """Check a claim code: case, spaces and dashes don't matter. Twelve
    characters (about 59 bits) can't be guessed at the sign-in rate
    limits, so a miss no longer throws the code away. The six digits it
    was could be, so ten misses from any addresses replaced it, and
    someone on two addresses could keep the owner from ever claiming the
    server (release review 2026-12-04)."""
    code = admin_claim_code()
    if not isinstance(provided, str) or not _claim_norm(provided):
        return False
    return secrets.compare_digest(_claim_norm(provided), _claim_norm(code))


def create_user(username: str, password: str, role: str,
                capabilities: Optional[List[str]] = None) -> User:
    username = (username or "").strip()
    if not username:
        raise ValueError("username is required")
    if role not in ("admin", "member"):
        raise ValueError("role must be admin or member")
    if not password or len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(
            f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    caps = [c for c in (capabilities or []) if c in CAPABILITY_IDS]
    new = User(
        id=uuid.uuid4().hex,
        username=username,
        role=role,
        capabilities=caps,
        password_hash=hash_password(password),
        created=time.time(),
        last_login=0,
    )
    # Uniqueness check inside the lock so two concurrent create_user
    # calls with the same username can't both pass. Pre-2026-05-05 the
    # check sat outside the lock at line 377; both racers passed,
    # both appended, ending up with two rows for the same username.
    # Found in review — fixed by re-checking against the raw list
    # while holding the write lock.
    username_lower = username.lower()
    with _users_lock:
        raw = _load_users_raw()
        existing = raw.get("users") or []
        for u in existing:
            if not isinstance(u, dict):
                continue
            if (u.get("username") or "").strip().lower() == username_lower:
                raise ValueError("username already exists")
        raw.setdefault("users", []).append({**new.to_dict(include_hash=True)})
        _save_users_raw(raw)
    _log.info("user created: id=%s username=%s role=%s", new.id, new.username, new.role)
    return new


def update_user(user_id: str, *,
                username: Optional[str] = None,
                role: Optional[str] = None,
                capabilities: Optional[List[str]] = None,
                new_password: Optional[str] = None) -> User:
    with _users_lock:
        raw = _load_users_raw()
        users = raw.get("users") or []
        target = None
        for d in users:
            if d.get("id") == user_id:
                target = d
                break
        if target is None:
            raise KeyError("user not found")
        if username is not None:
            uname = username.strip()
            if not uname:
                raise ValueError("username cannot be empty")
            for d in users:
                if d.get("id") != user_id and (d.get("username") or "").lower() == uname.lower():
                    raise ValueError("username already exists")
            target["username"] = uname
        if role is not None:
            if role not in ("admin", "member"):
                raise ValueError("role must be admin or member")
            target["role"] = role
        if capabilities is not None:
            target["capabilities"] = [c for c in capabilities if c in CAPABILITY_IDS]
        password_changed = False
        if new_password is not None:
            if len(new_password) < MIN_PASSWORD_LENGTH:
                raise ValueError(
                    f"password must be at least {MIN_PASSWORD_LENGTH} characters")
            target["password_hash"] = hash_password(new_password)
            password_changed = True
        _save_users_raw(raw)
    # Invalidate every active session for this user when their
    # password changed, so an attacker who already had a session
    # is bumped out the moment the user rotates the password.
    # Standard practice; cheap to do on master since sessions are
    # local to whichever box they were issued on.
    if password_changed:
        _expire_sessions_for_user(user_id)
    u = get_user_by_id(user_id)
    if u is None:
        raise KeyError("user vanished after update")
    _log.info("user updated: id=%s", user_id)
    return u


def delete_user(user_id: str) -> None:
    with _users_lock:
        raw = _load_users_raw()
        users = raw.get("users") or []
        new_list = [d for d in users if d.get("id") != user_id]
        if len(new_list) == len(users):
            raise KeyError("user not found")
        # Refuse to delete the last admin — leaves the system unrecoverable.
        remaining_admins = [d for d in new_list if d.get("role") == "admin"]
        if not remaining_admins:
            raise ValueError("cannot delete the last admin account")
        raw["users"] = new_list
        _save_users_raw(raw)
    # Also kill any sessions for this user so they're booted immediately.
    _expire_sessions_for_user(user_id)
    _log.info("user deleted: id=%s", user_id)


def verify_password(username: str, password: str) -> Optional[User]:
    u = get_user_by_username(username)
    if u is None:
        # Fixed-cost fake compare to avoid leaking "user exists" via
        # response-time delta.
        verify_password_hash(password, "pbkdf2$600000$AAAA$AAAA")
        return None
    if not verify_password_hash(password, u.password_hash):
        return None
    return u


def touch_last_login(user_id: str) -> None:
    with _users_lock:
        raw = _load_users_raw()
        for d in raw.get("users") or []:
            if d.get("id") == user_id:
                d["last_login"] = time.time()
                _save_users_raw(raw)
                return


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

_sessions_lock = threading.Lock()


def _load_sessions_raw() -> Dict[str, Any]:
    data = _read_json(SESSIONS_PATH, {"sessions": {}})
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
        raise AuthStoreError("sessions.json has no session map")
    return data


def _save_sessions_raw(data: Dict[str, Any]) -> None:
    _write_json(SESSIONS_PATH, data)


def _purge_expired(raw: Dict[str, Any]) -> Dict[str, Any]:
    now = time.time()
    sessions = raw.get("sessions") or {}
    pruned = {tok: meta for tok, meta in sessions.items()
              if (meta or {}).get("expires", 0) > now}
    if len(pruned) != len(sessions):
        raw["sessions"] = pruned
    return raw


# Concurrent sessions allowed per user — one per device with headroom
# (desktop, laptop, phone, a few browsers). Oldest-by-last_seen gets
# dropped past the cap, so a burst of re-logins can't grow
# sessions.json unbounded while normal multi-device use never notices.
MAX_SESSIONS_PER_USER = 10


def create_session(user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    expires = time.time() + COOKIE_MAX_AGE_SECONDS
    with _sessions_lock:
        raw = _purge_expired(_load_sessions_raw())
        sessions = raw.setdefault("sessions", {})
        mine = sorted(
            (tok for tok, m in sessions.items()
             if (m or {}).get("user_id") == user_id),
            key=lambda tok: (sessions[tok] or {}).get("last_seen", 0),
        )
        for tok in mine[:max(0, len(mine) - (MAX_SESSIONS_PER_USER - 1))]:
            sessions.pop(tok, None)
        sessions[token] = {
            "user_id": user_id, "expires": expires, "created": time.time(),
            "last_seen": time.time(),
        }
        _save_sessions_raw(raw)
    return token


def get_session_user(token: str) -> Optional[User]:
    if not token:
        return None
    with _sessions_lock:
        raw = _load_sessions_raw()
        meta = (raw.get("sessions") or {}).get(token)
        if not meta:
            return None
        if meta.get("expires", 0) <= time.time():
            # Drop the dead entry inline so sessions.json stays small.
            raw["sessions"].pop(token, None)
            _save_sessions_raw(raw)
            return None
        # Sliding refresh — only rewrite to disk when last_seen is
        # stale beyond SESSION_REFRESH_INTERVAL, to avoid hammering
        # the file on every hit.
        if time.time() - meta.get("last_seen", 0) > SESSION_REFRESH_INTERVAL:
            meta["last_seen"] = time.time()
            meta["expires"] = time.time() + COOKIE_MAX_AGE_SECONDS
            _save_sessions_raw(raw)
        user_id = meta.get("user_id")
    return get_user_by_id(user_id) if user_id else None


def destroy_session(token: str) -> None:
    if not token:
        return
    with _sessions_lock:
        raw = _load_sessions_raw()
        if (raw.get("sessions") or {}).pop(token, None) is not None:
            _save_sessions_raw(raw)


def expire_sessions_for_user(user_id: str) -> None:
    """Public wrapper — drop every active session for a given user."""
    _expire_sessions_for_user(user_id)


def _expire_sessions_for_user(user_id: str) -> None:
    with _sessions_lock:
        raw = _load_sessions_raw()
        sessions = raw.get("sessions") or {}
        keep = {tok: meta for tok, meta in sessions.items()
                if (meta or {}).get("user_id") != user_id}
        if len(keep) != len(sessions):
            raw["sessions"] = keep
            _save_sessions_raw(raw)


# ---------------------------------------------------------------------------
# FastAPI integration
# ---------------------------------------------------------------------------

def current_user_from_request(request) -> Optional[User]:
    """Resolve the logged-in user from the session cookie. Returns
    None if no/expired/invalid cookie. Cached on request.state to
    avoid re-reading sessions.json on every dependency that asks.

    Untyped `request` arg is intentional — this function is called
    both from FastAPI dependencies (which receive a starlette
    Request) and from middleware. The FastAPI deps below type
    it explicitly so dependency injection binds correctly."""
    state = getattr(request, "state", None)
    if state is not None and getattr(state, "_krevon_user_resolved", False):
        return getattr(state, "krevon_user", None)
    token = request.cookies.get(COOKIE_NAME) if hasattr(request, "cookies") else None
    user = get_session_user(token) if token else None
    if state is not None:
        try:
            state._krevon_user_resolved = True
            state.krevon_user = user
        except Exception:  # noqa: BLE001
            pass
    return user


# ---------------------------------------------------------------------------
# Player-webview local trust (on-TV web channels)
# ---------------------------------------------------------------------------
# The on-TV web channels (TV Shows, etc.) render in the player's own
# QtWebEngine webview, which has no session cookie — so playback +
# watch-progress would 401. Those requests are identified by a per-boot
# token only this box's player process knows (request_trust.is_local_webview):
# a direct loopback request whose User-Agent carries it. "Loopback + the
# browser name" alone is NOT enough — anything a tunnel or proxy on this
# machine relays also arrives from loopback, and a name can be typed by
# anyone (release review 2026-11-28). The box is a single-household
# appliance, so the webview acts as a "household" user (the earliest-created
# admin) — this is what lets the TV play + track resume without a per-person
# login on the remote. The master's portal still requires a real login, and
# ONLY the playback / watch-progress endpoints opt into this fallback.


def _request_is_player_webview(request) -> bool:
    try:
        from krevon import request_trust
        return request_trust.is_local_webview(request)
    except Exception:  # noqa: BLE001
        return False


def player_local_user() -> Optional[User]:
    """The 'household' user the on-TV webview acts as: the earliest-created
    admin (falls back to the earliest user). Users are synced from master,
    so this resolves on the player's local server."""
    try:
        users = list_users()
        if not users:
            return None
        admins = [u for u in users if getattr(u, "role", "") == "admin"]
        pool = sorted(admins or users, key=lambda u: (getattr(u, "created", "") or ""))
        return pool[0]
    except Exception:  # noqa: BLE001
        return None


def _request_has_media_secret(request) -> bool:
    """True iff the request carries a valid X-Krevon-Media-Auth — the shared
    media-access secret player boxes already use to stream files from the
    master. Constant-time compare; mirrors library._has_media_secret /
    media._verify_stream_auth. A bearer of this secret can already stream
    every file in the library, so trusting it to read/write the household's
    watch-progress is the same trust tier."""
    import hmac
    try:
        from krevon.secrets_store import get_media_access_secret
        provided = (request.headers.get("X-Krevon-Media-Auth")
                    if hasattr(request, "headers") else None)
        if not provided:
            return False
        return hmac.compare_digest(str(provided),
                                   str(get_media_access_secret()))
    except Exception:  # noqa: BLE001
        return False


def current_user_or_player_local(request) -> Optional[User]:
    """Like current_user_from_request, but for the endpoints the player's
    own webview drives (playback, watch-progress, playback-meta): when there
    is no session, act as the household user if the request is either
      (a) the local player webview (loopback + this boot's webview token), or
      (b) a player box authenticated by the shared media secret.
    A normal (cookie) session always wins.

    (b) is what makes resume SHARED across the fleet: a player's
    watch-progress reads/writes are sent to the MASTER carrying the media
    secret, so every TV reads + writes the one master watch_progress table
    (instead of its own local synced copy, which can't see other TVs)."""
    user = current_user_from_request(request)
    if user is None and _request_is_player_webview(request):
        user = player_local_user()
    if user is None and _request_has_media_secret(request):
        user = player_local_user()
    return user


def require_user_or_player(request: "FastAPIRequest"):
    """FastAPI dependency: a logged-in user, the player's own webview,
    or a player holding the media secret — anything but an anonymous
    caller from the internet."""
    from fastapi import HTTPException
    user = current_user_or_player_local(request)
    if user is None:
        raise HTTPException(status_code=401, detail="login required")
    return user


def require_login(request: "FastAPIRequest"):
    """FastAPI dependency: 401 unless logged in. The Request type
    annotation is REQUIRED — without it FastAPI treats `request` as
    a request-body field and fails with 422 on every gated route."""
    from fastapi import HTTPException
    user = current_user_from_request(request)
    if user is None:
        raise HTTPException(status_code=401, detail="login required")
    return user


def require_admin(request: "FastAPIRequest"):
    from fastapi import HTTPException
    user = require_login(request)
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="admin required")
    return user


def _pairing_required_error():
    from fastapi import HTTPException
    return HTTPException(status_code=401, detail={
        "message": "This TV is not paired with the server yet. Approve it "
                   "on the server's Clients page.",
        "pairing_required": True,
    })


def require_player_or_admin(request: "FastAPIRequest"):
    """FastAPI dependency for what only the household's own TVs (and its
    admins) may download from the master: the database, the configs and
    the media-library key. A paired player's token or an admin session
    passes; anyone else gets 401 with `pairing_required`.

    While main_config "require_paired_players" is false (a running
    household pairing its TVs before switching enforcement on) unpaired
    callers still pass."""
    from krevon import player_pairing
    player = player_pairing.player_from_request(request)
    if player is not None:
        return player
    user = current_user_from_request(request)
    if user is not None and user.role == "admin":
        return user
    if not player_pairing.enforced():
        return None
    raise _pairing_required_error()


def require_admin_or_household_tv(request: "FastAPIRequest"):
    """FastAPI dependency for first-time choices that belong to the
    household — setting a PIN that doesn't exist yet. An admin session, a
    paired TV (its on-screen page, relayed by the player with its token)
    or this box's own webview passes; a stranger who simply gets to the
    endpoint first does not."""
    from fastapi import HTTPException
    from krevon import player_pairing, request_trust
    user = current_user_from_request(request)
    if user is not None and user.role == "admin":
        return user
    if player_pairing.player_from_request(request) is not None:
        return None
    if request_trust.is_local_webview(request):
        return None
    if not player_pairing.enforced() and request_trust.is_lan_request(request):
        return None
    raise HTTPException(
        status_code=403,
        detail="Sign in as an admin, or do this on a paired TV.",
    )


def require_capability(cap: str):
    """Build a FastAPI dependency that asserts the requesting user
    has the given capability. Admin always passes. Returns the user."""
    if cap not in CAPABILITY_IDS:
        raise ValueError(f"unknown capability: {cap}")

    def _dep(request: "FastAPIRequest"):
        from fastapi import HTTPException
        user = require_login(request)
        if not user.has_capability(cap):
            raise HTTPException(
                status_code=403,
                detail=f"missing capability: {cap}",
            )
        return user
    return _dep


# Forward-import type for the annotations above. Imported lazily to
# avoid a hard FastAPI dependency in this module's import path.
from fastapi import Request as FastAPIRequest  # noqa: E402
