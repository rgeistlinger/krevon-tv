"""One-time sign-in passes from the server to a TV's own portal (2026-12-07).

Each box is its own website to a browser, so clicking a TV on the server's
Clients page used to ask for a sign-in again on that TV. Now the Clients
page asks the server for a pass (``mint``) for the signed-in user and opens
the TV's ``/auth/handoff?ticket=…``; the TV asks the server, over its own
paired connection, whose pass it is (``redeem``) and signs that user in
locally (its copy of the user list is the server's).

A pass is 256 random bits, lives 60 seconds, works once, and is kept only
as its SHA-256 in the server's memory (a restart forgets them all). It
carries no more than the user who asked for it: the TV's session is that
user, with that user's own role.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
from typing import Dict, Optional, Tuple

TTL_SECONDS = 60
MAX_OPEN = 200

_lock = threading.Lock()
# sha256(ticket) -> (user_id, expires_at)
_open: Dict[str, Tuple[str, float]] = {}


def _sha(ticket: str) -> str:
    return hashlib.sha256(ticket.encode("utf-8")).hexdigest()


def _purge(now: float) -> None:
    for k in [k for k, (_, exp) in _open.items() if exp <= now]:
        _open.pop(k, None)


def mint(user_id: str) -> str:
    """A fresh pass for ``user_id``."""
    if not user_id:
        raise ValueError("no user")
    ticket = secrets.token_urlsafe(32)
    now = time.time()
    with _lock:
        _purge(now)
        if len(_open) >= MAX_OPEN:
            # Oldest first: a flood of mints can't grow memory.
            for k, _ in sorted(_open.items(), key=lambda kv: kv[1][1])[: len(_open) - MAX_OPEN + 1]:
                _open.pop(k, None)
        _open[_sha(ticket)] = (user_id, now + TTL_SECONDS)
    return ticket


def redeem(ticket: Optional[str]) -> Optional[str]:
    """The pass's user, once; None when unknown, used or expired."""
    if not ticket or not isinstance(ticket, str) or len(ticket) > 200:
        return None
    now = time.time()
    with _lock:
        _purge(now)
        rec = _open.pop(_sha(ticket), None)
    if not rec:
        return None
    user_id, expires = rec
    return user_id if expires > now else None


def safe_next(path: Optional[str]) -> str:
    """Where to land after the sign-in: a path on the TV itself only."""
    p = (path or "").strip()
    if not p.startswith("/") or p.startswith("//") or "\\" in p or "\n" in p or "\r" in p:
        return "/"
    return p


def _reset_for_tests() -> None:
    with _lock:
        _open.clear()
