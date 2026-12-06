"""A sequence cursor moved BY HAND (Lineup / Studio "Restart", "Set next
episode") has to win over the schedule that was laid before the move.

Generation continues a rule's show from the last block already on the
schedule (tail continuation), and the credit agent moves the cursor past
whatever airs. Both are right for a cursor that only ever follows the
schedule — and both undid a hand move: a Rebuild after Restart laid the
same episodes as before (the tail said "next is 11"), and the first old
block to air put the cursor back (review 2026-10-03; reproduced on a
copy — Saving Hope restarted, rebuilt, still episodes 10, 11, 12).

So a move is remembered as "blocks up to id N were laid before it":
  * generation ignores a tail block from before the move → the pass
    starts from the cursor the user set;
  * the credit agent doesn't advance the cursor for a block from before
    the move → an old block still to air can't drag it back.
Block ids only grow (AUTOINCREMENT; a regen re-inserts), so "before the
move" is just id <= N — no clocks involved.

The move takes effect where the schedule is next generated: at a
Rebuild, or where the extender adds on.
"""
from __future__ import annotations

import datetime
import sqlite3
from typing import Dict, Optional, Tuple

TABLE = "sequence_cursor_moves"


def ensure_table(conn) -> None:
    """Create the table when it is missing: at start (krevon/db_schema.py,
    release review 2026-11-28) and before a move is recorded. Reading
    never creates it."""
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE} ("
        " station TEXT NOT NULL, sequence_name TEXT NOT NULL,"
        " after_block_id INTEGER NOT NULL, moved_at TEXT,"
        " PRIMARY KEY (station, sequence_name))")


def note_move(conn, station: str, sequence_name: str) -> int:
    """Record a hand move of (station, sequence_name)'s cursor, made
    now. Returns the highest block id that predates it. The caller
    commits."""
    ensure_table(conn)
    try:
        row = conn.execute("SELECT MAX(id) FROM liquid_blocks").fetchone()
        after = int(row[0] or 0) if row else 0
    except sqlite3.OperationalError:
        after = 0
    conn.execute(
        f"INSERT INTO {TABLE} (station, sequence_name, after_block_id, "
        "moved_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(station, sequence_name) DO UPDATE SET "
        "after_block_id = excluded.after_block_id, "
        "moved_at = excluded.moved_at",
        (station, sequence_name, after,
         datetime.datetime.now().isoformat(sep=" ", timespec="seconds")))
    return after


def moves(conn) -> Dict[Tuple[str, str], int]:
    """(station, sequence_name) -> highest block id laid before the
    move. Read-only: no table yet means no moves."""
    try:
        return {(r[0], r[1]): int(r[2]) for r in conn.execute(
            f"SELECT station, sequence_name, after_block_id FROM {TABLE}")}
    except sqlite3.OperationalError:
        return {}


def predates_move(conn, station: str, sequence_name: str,
                  block_id: Optional[int]) -> bool:
    """Was this block laid before the cursor's last hand move?"""
    if block_id is None:
        return False
    try:
        row = conn.execute(
            f"SELECT after_block_id FROM {TABLE} WHERE station = ? AND "
            "sequence_name = ?", (station, sequence_name)).fetchone()
    except sqlite3.OperationalError:
        return False
    return bool(row) and int(block_id) <= int(row[0])
