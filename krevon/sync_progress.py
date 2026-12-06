"""Where a sync from the master stands, for the TV's screen (2026-11-29).

A new TV's first sync copies the whole channel guide (the database, ~700 MB
on a large library) and takes minutes. The screen says what it is doing and
how long is left (owner, 2026-11-29: "any waits the system should tell them
why they are waiting and some indicator of time till finished").

The sync (API server process) calls ``report(stage, done, total)``; it is
written to runtime/sync_progress.json at most a few times a second. The
player (GUI process) reads it with ``read()`` and ``describe()`` turns it
into the words and the bar on the "Getting your channels" card.

Stages, in order:
  snapshot  the server is preparing a copy of its guide (no numbers)
  compare   this TV compares its copy with the server's (no numbers)
  download  bytes received of the total
  check     the downloaded copy is checked (no numbers)
  apply     the copy goes into place: pages written of the total
  settings  channel settings and pictures
  done / failed
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Optional

PROGRESS_PATH = os.path.join("runtime", "sync_progress.json")
_MIN_INTERVAL = 0.4          # seconds between writes within one stage

_lock = threading.Lock()
_state: dict = {}
_last_write = 0.0


def report(stage: str, done: Optional[float] = None,
           total: Optional[float] = None, note: str = "",
           path: str = PROGRESS_PATH) -> None:
    """Record the sync's stage and how far it is. Never raises."""
    global _state, _last_write
    now = time.time()
    with _lock:
        new_stage = stage != _state.get("stage")
        if new_stage:
            _state = {"stage": stage, "stage_started": now}
        _state.update({"done": done, "total": total, "note": note,
                       "updated": now})
        if not new_stage and now - _last_write < _MIN_INTERVAL:
            return
        _last_write = now
        snapshot = dict(_state)
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(snapshot, f)
        os.replace(tmp, path)
    except OSError:
        pass


def read(path: str = PROGRESS_PATH) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _minutes(seconds: float) -> str:
    if seconds < 50:
        return "less than a minute"
    m = round(seconds / 60)
    return "about 1 minute" if m <= 1 else f"about {m} minutes"


def describe(progress: dict, now: Optional[float] = None) -> tuple[str, float]:
    """(words, fraction) for the card. fraction is 0..1 for a step with
    numbers, -1 for a step without (the bar then just moves)."""
    now = time.time() if now is None else now
    stage = progress.get("stage") or ""
    done = progress.get("done") or 0
    total = progress.get("total") or 0
    started = progress.get("stage_started") or now
    if stage == "snapshot":
        return ("Your Krevon server is preparing the channel guide for this TV…", -1.0)
    if stage == "compare":
        return ("Comparing with the server's channel guide…", -1.0)
    if stage == "download":
        if total > 0:
            frac = max(0.0, min(1.0, done / total))
            words = f"Getting the channel guide — {done / 1e6:,.0f} of {total / 1e6:,.0f} MB"
            elapsed = now - started
            if done > 0 and elapsed > 3:
                left = (total - done) / (done / elapsed)
                words += f" · {_minutes(left)} left"
            return (words, frac)
        return (f"Getting the channel guide — {done / 1e6:,.0f} MB", -1.0)
    if stage == "check":
        return ("Checking the download…", -1.0)
    if stage == "apply":
        if total > 0:
            frac = max(0.0, min(1.0, done / total))
            words = f"Saving the channel guide — {frac * 100:.0f}%"
            elapsed = now - started
            if done > 0 and elapsed > 3:
                left = (total - done) / (done / elapsed)
                words += f" · {_minutes(left)} left"
            return (words, frac)
        return ("Saving the channel guide…", -1.0)
    if stage == "settings":
        return ("Getting channel settings and pictures…", -1.0)
    if stage == "failed":
        note = progress.get("note") or "the sync did not finish"
        return (f"Trying again shortly — {note}", -1.0)
    if stage == "done":
        return ("Done — loading your channels…", 1.0)
    return ("Waiting for the server to start sending the channel guide…", -1.0)


def last_sync_path(db_path: Optional[str] = None) -> str:
    """runtime/.last_sync, written next to the database by every
    successful sync (system_health._do_sync_steps)."""
    if not db_path:
        from krevon import backup_manager
        db_path = backup_manager.DEFAULT_DB_PATH
    return os.path.join(os.path.dirname(db_path) or ".", ".last_sync")


def has_synced(db_path: Optional[str] = None) -> bool:
    """Whether this TV has ever finished a sync."""
    return os.path.exists(last_sync_path(db_path))

