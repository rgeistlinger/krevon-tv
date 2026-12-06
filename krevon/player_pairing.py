"""Pairing TVs with the master.

A player downloads the whole database, every station config and the key
that unlocks the media library from the master. Those endpoints used to
answer anyone who could reach the port (release review 2026-11-28). Now a
player has to be PAIRED first:

  1. The TV asks to pair (POST /system/pairing/request) and shows a short
     code on its screen while it waits.
  2. An admin sees the request on the master's Clients page — the TV's
     name, its address and that same code — and approves it.
  3. The TV's next poll collects a long random token, once. It sends the
     token (X-Krevon-Player-Token) on every request to the master.

Nothing is typed on the TV, and the admin can check the code on the
screen matches before approving. A token can be revoked at any time.

Master side only. The token itself is never stored — only its SHA-256.
Pending requests live in memory (a master restart just makes the TV ask
again); paired players persist in runtime/paired_players.json (0600).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import threading
import time
from typing import Any, Dict, List, Optional

_log = logging.getLogger("Krevon.player_pairing")

STORE_PATH = os.path.join("runtime", "paired_players.json")
TOKEN_HEADER = "X-Krevon-Player-Token"

REQUEST_TTL_SECONDS = 15 * 60
MAX_PENDING = 20                 # all TVs asking at once
MAX_PENDING_PER_IP = 3
_LAST_SEEN_WRITE_EVERY = 600     # don't rewrite the file on every request

_lock = threading.RLock()
_players: Optional[Dict[str, Dict[str, Any]]] = None
_requests: Dict[str, Dict[str, Any]] = {}
_last_seen_written: Dict[str, float] = {}


class PairingError(Exception):
    """A pairing action that can't be done; `status` is the HTTP code."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _clean(text: Any, limit: int) -> str:
    """Names come from the network and are shown to an admin: printable,
    single-line, bounded."""
    s = "".join(ch for ch in str(text or "") if ch.isprintable())
    return " ".join(s.split())[:limit]


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

def _load() -> Dict[str, Dict[str, Any]]:
    global _players
    if _players is None:
        try:
            with open(STORE_PATH, encoding="utf-8") as f:
                data = json.load(f)
            players = data.get("players") if isinstance(data, dict) else None
            _players = players if isinstance(players, dict) else {}
        except FileNotFoundError:
            _players = {}
        except Exception as e:  # noqa: BLE001
            # Unreadable ≠ empty: refuse to overwrite it with nothing.
            raise PairingError(f"paired players file unreadable: {e}", 500)
    return _players


def _save() -> None:
    players = _load()
    os.makedirs(os.path.dirname(STORE_PATH) or ".", exist_ok=True)
    tmp = STORE_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"players": players}, f, indent=2, sort_keys=True)
    os.replace(tmp, STORE_PATH)


def _public(pid: str, rec: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": pid,
        "name": rec.get("name") or "",
        "platform": rec.get("platform") or "",
        "created": rec.get("created"),
        "approved_by": rec.get("approved_by") or "",
        "last_seen": rec.get("last_seen"),
        "last_ip": rec.get("last_ip") or "",
    }


# ---------------------------------------------------------------------------
# Is pairing enforced here?
# ---------------------------------------------------------------------------

def enforced() -> bool:
    """True when unpaired callers are refused. Always on for a new
    install; main_config "require_paired_players": false exists so a
    household that is already running can pair its TVs first."""
    try:
        from krevon.station_manager import StationManager
        conf = StationManager().server_conf or {}
        return conf.get("require_paired_players") is not False
    except Exception:  # noqa: BLE001
        return True


# ---------------------------------------------------------------------------
# Requests (TV side of the handshake)
# ---------------------------------------------------------------------------

def _expire_requests(now: float) -> None:
    for rid in [r for r, rec in _requests.items()
                if now - rec["created"] > REQUEST_TTL_SECONDS]:
        _requests.pop(rid, None)


def create_request(name: str, platform: str = "", ip: str = "") -> Dict[str, Any]:
    name = _clean(name, 63) or "Krevon TV"
    platform = _clean(platform, 24)
    ip = _clean(ip, 64)
    now = time.time()
    with _lock:
        _expire_requests(now)
        # A TV that asks again (it restarted) replaces its old request
        # instead of stacking a second row for the admin.
        for rid in [r for r, rec in _requests.items()
                    if rec["ip"] == ip and rec["name"] == name
                    and rec["status"] == "pending"]:
            _requests.pop(rid, None)
        mine = [r for r in _requests.values() if r["ip"] == ip]
        if len(mine) >= MAX_PENDING_PER_IP or len(_requests) >= MAX_PENDING:
            raise PairingError(
                "Too many pairing requests are waiting. Approve or deny "
                "them on the server's Clients page, then try again.", 429)
        rid = secrets.token_urlsafe(12)
        poll_secret = secrets.token_urlsafe(24)
        code = f"{secrets.randbelow(10_000):04d}"
        _requests[rid] = {
            "name": name, "platform": platform, "ip": ip, "code": code,
            "poll_sha": _sha(poll_secret), "created": now,
            "status": "pending", "token": None, "player_id": None,
        }
    _log.info("pairing requested by '%s' (%s) from %s — code %s",
              name, platform or "?", ip or "?", code)
    return {"request_id": rid, "poll_secret": poll_secret, "code": code,
            "expires_in": REQUEST_TTL_SECONDS}


def poll(request_id: str, poll_secret: str) -> Dict[str, Any]:
    """The TV asks how its request is doing. An approved request hands the
    token over exactly once and is then forgotten."""
    now = time.time()
    with _lock:
        _expire_requests(now)
        rec = _requests.get(str(request_id or ""))
        if rec is None or not secrets.compare_digest(
                rec["poll_sha"], _sha(str(poll_secret or ""))):
            # Same answer for "never existed", "expired" and "wrong secret".
            return {"status": "expired"}
        if rec["status"] == "approved":
            _requests.pop(request_id, None)
            return {"status": "approved", "token": rec["token"],
                    "player_id": rec["player_id"]}
        if rec["status"] == "denied":
            _requests.pop(request_id, None)
            return {"status": "denied"}
        return {"status": "pending",
                "expires_in": int(REQUEST_TTL_SECONDS - (now - rec["created"]))}


# ---------------------------------------------------------------------------
# Admin side
# ---------------------------------------------------------------------------

def list_requests() -> List[Dict[str, Any]]:
    now = time.time()
    with _lock:
        _expire_requests(now)
        return sorted(
            ({"request_id": rid, "name": r["name"], "platform": r["platform"],
              "ip": r["ip"], "code": r["code"], "created": r["created"],
              "expires_in": int(REQUEST_TTL_SECONDS - (now - r["created"]))}
             for rid, r in _requests.items() if r["status"] == "pending"),
            key=lambda r: r["created"])


def _new_player(name: str, platform: str, approved_by: str, ip: str = "") -> Dict[str, str]:
    token = secrets.token_urlsafe(32)
    pid = secrets.token_hex(8)
    players = _load()
    players[pid] = {
        "name": name, "platform": platform, "token_sha": _sha(token),
        "created": time.time(), "approved_by": approved_by,
        "last_seen": None, "last_ip": ip,
    }
    _save()
    return {"player_id": pid, "token": token}


def approve(request_id: str, approved_by: str = "") -> Dict[str, Any]:
    with _lock:
        _expire_requests(time.time())
        rec = _requests.get(str(request_id or ""))
        if rec is None or rec["status"] != "pending":
            raise PairingError("That pairing request is gone — ask the TV "
                               "to try again.", 404)
        made = _new_player(rec["name"], rec["platform"],
                           _clean(approved_by, 64), rec["ip"])
        rec.update(status="approved", token=made["token"],
                   player_id=made["player_id"])
        _log.info("pairing approved: '%s' from %s by %s (player %s)",
                  rec["name"], rec["ip"] or "?", approved_by or "?",
                  made["player_id"])
        return _public(made["player_id"], _load()[made["player_id"]])


def deny(request_id: str) -> None:
    with _lock:
        rec = _requests.get(str(request_id or ""))
        if rec is None or rec["status"] != "pending":
            raise PairingError("That pairing request is gone.", 404)
        rec["status"] = "denied"
        _log.info("pairing denied: '%s' from %s", rec["name"], rec["ip"] or "?")


def issue_token(name: str, platform: str = "", approved_by: str = "") -> Dict[str, str]:
    """Pair a player without the on-screen handshake — for an operator with
    shell access to both boxes. Returns {"player_id", "token"}."""
    with _lock:
        return _new_player(_clean(name, 63) or "Krevon TV", _clean(platform, 24),
                           _clean(approved_by, 64) or "shell")


def list_players() -> List[Dict[str, Any]]:
    with _lock:
        return sorted((_public(pid, rec) for pid, rec in _load().items()),
                      key=lambda p: (p["name"].lower(), p["created"] or 0))


def revoke(player_id: str) -> None:
    with _lock:
        players = _load()
        rec = players.pop(str(player_id or ""), None)
        if rec is None:
            raise PairingError("No such paired TV.", 404)
        _save()
        _log.info("pairing revoked: '%s' (player %s)", rec.get("name"), player_id)


# ---------------------------------------------------------------------------
# Checking a request
# ---------------------------------------------------------------------------

def verify_token(token: Optional[str], ip: str = "") -> Optional[Dict[str, Any]]:
    if not token or not isinstance(token, str):
        return None
    digest = _sha(token.strip())
    now = time.time()
    with _lock:
        try:
            players = _load()
        except PairingError:
            return None
        for pid, rec in players.items():
            if secrets.compare_digest(str(rec.get("token_sha") or ""), digest):
                rec["last_seen"] = now
                if ip:
                    rec["last_ip"] = ip
                if now - _last_seen_written.get(pid, 0) > _LAST_SEEN_WRITE_EVERY:
                    _last_seen_written[pid] = now
                    try:
                        _save()
                    except OSError as e:
                        _log.info("could not record last-seen for %s: %s", pid, e)
                return _public(pid, rec)
    return None


def player_from_request(request) -> Optional[Dict[str, Any]]:
    """The paired player making this request, or None."""
    try:
        token = request.headers.get(TOKEN_HEADER)
    except Exception:  # noqa: BLE001
        return None
    if not token:
        return None
    state = getattr(request, "state", None)
    if state is not None and getattr(state, "_krevon_player_checked", False):
        return getattr(state, "krevon_player", None)
    try:
        from krevon.server.api._rate_limit import client_ip
        ip = client_ip(request)
    except Exception:  # noqa: BLE001
        ip = ""
    player = verify_token(token, ip)
    if state is not None:
        try:
            state._krevon_player_checked = True
            state.krevon_player = player
        except Exception:  # noqa: BLE001
            pass
    return player


def _reset_for_tests() -> None:
    global _players
    with _lock:
        _players = None
        _requests.clear()
        _last_seen_written.clear()
