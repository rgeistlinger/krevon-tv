"""Whose turn it is on the 4090 — Whisper or the subtitle translator.

The two can't share it (llama-server beside ctranslate2 throws MMU
faults), and the translator used to wait until the WHOLE transcription
queue was empty — with downloads landing all day that could be hours
while a show sat ready to be translated (2026-11-21, The Kitchen). Both
run in the server process, so a lock settles it:
each holds the turn for one batch, then lets go.
"""
from __future__ import annotations

import threading
from typing import Optional

_lock = threading.Lock()
_holder: Optional[str] = None


def take(name: str) -> bool:
    """The turn for `name`, if nobody has it. Never blocks."""
    global _holder
    if not _lock.acquire(blocking=False):
        return False
    _holder = name
    return True


def release(name: str) -> None:
    global _holder
    if _holder == name and _lock.locked():
        _holder = None
        _lock.release()


def holder() -> Optional[str]:
    return _holder
