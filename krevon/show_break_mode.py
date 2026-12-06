"""Commercials at the end — never in the middle of the show.

2026-10-02: an HBO-style show (Oz, The Sandman) was made without
act breaks; cutting it for commercials lands mid-scene. Two levers, and
either one is enough:

  * a STATION flag — `break_mode: "end"` in the station config (an
    HBO-style channel: everything it airs plays through);
  * a SHOW flag — set on the show's page; the show plays through on
    EVERY station, flagged or not.

A play-through block runs the episode uninterrupted and airs the whole
commercial pod after it, at the end of its block (LiquidBlock.make_plan
takes the same shape it already used for short content). A stack of
several episodes breaks only between them.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from typing import Dict, Optional, Tuple

_TTL = 60.0
_cache: Dict[str, Tuple[float, bool]] = {}
_lock = threading.Lock()


def _db_path() -> str:
    from krevon.library_io import LibraryIO
    return LibraryIO().db_path


def _ensure(conn) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS show_break_modes ("
        "  derived_tag TEXT PRIMARY KEY,"
        "  commercials_at_end INTEGER NOT NULL DEFAULT 0,"
        "  set_by TEXT, set_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")


# Reading never creates the table (release review 2026-11-28): no table
# yet means no show is flagged. Creating it here took the write lock, and
# on a fresh install the first schedule build — which holds that lock and
# asks plays_through() for every episode on a second connection — waited
# 30 s per episode. The table is made at start (krevon/db_schema.py) and
# by set_commercials_at_end.
def get(derived_tag: str) -> bool:
    from krevon.db_util import connect_db
    try:
        with connect_db(_db_path()) as conn:
            row = conn.execute("SELECT commercials_at_end FROM show_break_modes "
                               "WHERE derived_tag = ?", (derived_tag,)).fetchone()
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):
            raise
        return False
    return bool(row and row[0])


def set_commercials_at_end(derived_tag: str, on: bool,
                           user: Optional[str] = None) -> None:
    from krevon.db_util import connect_db
    with connect_db(_db_path()) as conn:
        _ensure(conn)
        if on:
            conn.execute(
                "INSERT INTO show_break_modes (derived_tag, commercials_at_end, "
                "set_by, set_at) VALUES (?, 1, ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(derived_tag) DO UPDATE SET commercials_at_end = 1, "
                "set_by = excluded.set_by, set_at = CURRENT_TIMESTAMP",
                (derived_tag, user))
        else:
            conn.execute("DELETE FROM show_break_modes WHERE derived_tag = ?",
                         (derived_tag,))
        conn.commit()
    with _lock:
        _cache.clear()


def plays_through(realpath: Optional[str]) -> bool:
    """Is this file an episode of a show flagged commercials-at-end?"""
    if not realpath:
        return False
    now = time.monotonic()
    with _lock:
        hit = _cache.get(realpath)
        if hit and now - hit[0] < _TTL:
            return hit[1]
    try:
        from krevon.db_util import connect_db
        with connect_db(_db_path()) as conn:
            row = conn.execute(
                "SELECT 1 FROM library_entries le JOIN show_break_modes m "
                "ON m.derived_tag = le.derived_tag "
                "WHERE le.realpath = ? AND m.commercials_at_end = 1",
                (realpath,)).fetchone()
        on = row is not None
    except sqlite3.Error:
        on = False
    with _lock:
        _cache[realpath] = (now, on)
    return on


def station_plays_through(station_config) -> bool:
    try:
        return str(station_config.get("break_mode") or "").lower() == "end"
    except AttributeError:
        return False
