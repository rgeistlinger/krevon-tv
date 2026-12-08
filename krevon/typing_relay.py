"""Typing from the phone on a TV with web screens (2026-12-07).

The Krevon keyboard on a TV's web screen (static/krevon_keyboard.js) says
here what it asks for and what is typed (``set``), so /player/status can
tell the phone remotes (they then show a typing box), and polls for the
phone's words (``inbox``), which POST /player/text leaves here (``send``).
The Apple TV does the same in its app (KrevonKeyboard.swift).

In memory only. A screen that stops asking (closed without saying so, the
page reloaded) is forgotten a few seconds after its last poll.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, Optional

STALE_SECONDS = 5.0

_lock = threading.Lock()
_state: Optional[Dict[str, Any]] = None
_seen = 0.0
_seq = 0
_inbox: Dict[str, Any] = {"text": "", "done": False}


def set_state(body: Optional[Dict[str, Any]]) -> None:
    """What the screen's keyboard asks for, or None when it closed."""
    global _state, _seen
    with _lock:
        if not body or body.get("kind") not in ("search", "name"):
            _state = None
            return
        secure = bool(body.get("secure"))
        text = "" if secure else str(body.get("text") or "")[:200]
        _state = {
            "kind": body["kind"],
            "prompt": str(body.get("prompt") or "")[:80],
            "secure": secure,
            "text": text,
            "length": int(body.get("length") or len(text)),
        }
        _seen = time.monotonic()


def state() -> Optional[Dict[str, Any]]:
    """For /player/status: the open keyboard, or None."""
    with _lock:
        if _state is None or time.monotonic() - _seen > STALE_SECONDS:
            return None
        return dict(_state)


def send(text: str, done: bool) -> bool:
    """The phone's words. False when no keyboard is open."""
    global _seq, _inbox
    if state() is None:
        return False
    with _lock:
        _seq += 1
        _inbox = {"text": str(text)[:200], "done": bool(done)}
    return True


def inbox(after: Optional[int]) -> Dict[str, Any]:
    """The screen's poll: the phone's latest words when newer than
    ``after`` (else just the count). Keeps the open keyboard alive."""
    global _seen
    with _lock:
        if _state is not None:
            _seen = time.monotonic()
        if after is None or _seq <= after:
            return {"seq": _seq}
        return {"seq": _seq, **_inbox}


def _reset_for_tests() -> None:
    global _state, _seen, _seq, _inbox
    with _lock:
        _state, _seen, _seq = None, 0.0, 0
        _inbox = {"text": "", "done": False}
