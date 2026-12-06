"""Station-name cascade helpers.

Krevon stores per-station data across many tables (liquid_blocks,
station_rotation, station_first_aired, named_sequence,
schedule_decisions, liquid_blocks_shadow, catalog_entries, etc.) all
keyed by a TEXT station column. There's no SQL-level foreign-key
constraint linking them to a stations table — station identity is
config-file-driven — so deleting or renaming a station via
``delete_station_config`` / station-rename PUT historically required
maintaining a STATIC list of (table, column) pairs to cascade against.

Every time a new feature added a station-keyed table without updating
those static lists (orphan_sequence_sweep, plan_json shadow,
schedule_decisions audit log, …) the cascades silently missed rows.
This bit on 2026-05-14 night when a stale "Crime TV 2" left 1389
orphan rows across 5 tables.

This module replaces the static lists with dynamic discovery: at
cascade time, scan ``sqlite_master`` for tables and pick out the ones
that carry a station-identifying text column.

Public API
----------

* ``find_station_keyed_tables(connection)`` — returns
  ``[(table, column), ...]`` for every table whose schema has one of
  the recognized station-identifying column names.

* ``cascade_delete(connection, network_name)`` — runs DELETE against
  every station-keyed table. Returns a ``{table: rows_deleted}`` map.

* ``cascade_rename(connection, old_name, new_name)`` — runs UPDATE
  against every station-keyed table. Returns a ``{table: rows_updated}``
  map. Caller is responsible for collision-checking (a non-zero count
  for the NEW name in any table) before calling.

Both mutators are intended to run inside an explicit transaction so
the caller can roll the whole cascade back on error.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any, Dict, List, Tuple

_log = logging.getLogger("Krevon.station_cascade")

# Column names that identify the station owning a row. Listed in
# priority order — the first match wins per table (a single row never
# needs multiple station columns). ``station`` is the modern canonical
# form; the others are legacy column names that survive in tables we
# haven't migrated yet.
_STATION_COLUMNS = ("station", "station_name", "network_name")

# Tables that look station-keyed but ARE NOT operator-station data —
# never include in the cascade.
#
# * global_tags has a station_name column but all rows have it NULL
#   today (it's reserved for per-station tag scoping at a future
#   layer). Cascading by station name would no-op now but is
#   semantically wrong.
# * Anything matching the backup/snapshot patterns below (cutover,
#   broken_regen, dated suffixes from one-shot migrations) is
#   historical diagnostic data that should survive a station
#   rename/delete unchanged.
_EXCLUDE_TABLES: set = {
    "global_tags",
}

# Substring patterns that mark a table as a backup/snapshot —
# anything matching is excluded from cascade. Liberal on false
# negatives (some legitimate table accidentally matches); the
# alternative (silently rewriting historical diagnostic data) is
# worse.
_EXCLUDE_NAME_SUBSTRINGS: tuple = (
    "_cutover_",
    "_broken_",
    "_backup_",
    "_snapshot_",
)


def _is_excluded(table_name: str) -> bool:
    if table_name in _EXCLUDE_TABLES:
        return True
    for token in _EXCLUDE_NAME_SUBSTRINGS:
        if token in table_name:
            return True
    return False


def find_station_keyed_tables(connection: sqlite3.Connection) -> List[Tuple[str, str]]:
    """Return ``[(table, column), ...]`` for every table whose schema
    has one of the recognized station-identifying columns. Dynamic
    discovery: callers don't need to maintain a static list.

    Skip ``_EXCLUDE_TABLES`` entries — see module docstring for the
    rationale.
    """
    cur = connection.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = [r[0] for r in cur.fetchall()]
    out: List[Tuple[str, str]] = []
    for t in tables:
        if _is_excluded(t):
            continue
        try:
            cur.execute(f"PRAGMA table_info({t})")
        except sqlite3.OperationalError:
            continue
        cols = [r[1] for r in cur.fetchall()]
        for c in _STATION_COLUMNS:
            if c in cols:
                out.append((t, c))
                break
    cur.close()
    return out


def cascade_delete(
    connection: sqlite3.Connection, network_name: str,
) -> Dict[str, int]:
    """DELETE rows for ``network_name`` from every station-keyed
    table. Returns ``{table: rows_deleted}`` (only tables that
    actually had rows for this name).

    Caller is expected to wrap this in a transaction so a failure
    partway through doesn't leave the DB half-cascaded. Use
    ``BEGIN IMMEDIATE`` upstream so concurrent operations block on
    the write lock rather than racing.
    """
    results: Dict[str, int] = {}
    cur = connection.cursor()
    for table, col in find_station_keyed_tables(connection):
        try:
            cur.execute(f"DELETE FROM {table} WHERE {col}=?", (network_name,))
        except sqlite3.OperationalError as e:
            _log.warning("cascade_delete: skipping %s.%s: %s", table, col, e)
            continue
        if cur.rowcount > 0:
            results[table] = cur.rowcount
            _log.info(
                "cascade_delete: removed %d row(s) from %s for station '%s'",
                cur.rowcount, table, network_name,
            )
    cur.close()
    return results


def cascade_rename(
    connection: sqlite3.Connection,
    old_name: str,
    new_name: str,
) -> Dict[str, int]:
    """UPDATE station-keyed columns from ``old_name`` → ``new_name``
    across every relevant table. Returns ``{table: rows_updated}``.

    Caller should collision-check first — call
    ``find_station_keyed_tables`` and SELECT to verify ``new_name``
    has zero rows in each table. If any table already has rows for
    ``new_name``, the rename should be rejected at the API layer.
    """
    results: Dict[str, int] = {}
    cur = connection.cursor()
    for table, col in find_station_keyed_tables(connection):
        try:
            cur.execute(
                f"UPDATE {table} SET {col}=? WHERE {col}=?",
                (new_name, old_name),
            )
        except sqlite3.OperationalError as e:
            _log.warning("cascade_rename: skipping %s.%s: %s", table, col, e)
            continue
        if cur.rowcount > 0:
            results[table] = cur.rowcount
            _log.info(
                "cascade_rename: updated %d row(s) in %s '%s' → '%s'",
                cur.rowcount, table, old_name, new_name,
            )
    cur.close()
    return results


def cascade_rename_collision_check(
    connection: sqlite3.Connection, new_name: str,
) -> Dict[str, int]:
    """For each station-keyed table, count rows already using
    ``new_name``. Return ``{table: collision_count}`` for those with
    non-zero collisions. Empty dict means "safe to rename."
    """
    out: Dict[str, int] = {}
    cur = connection.cursor()
    for table, col in find_station_keyed_tables(connection):
        try:
            cur.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {col}=?", (new_name,),
            )
            n = cur.fetchone()[0]
            if n > 0:
                out[table] = int(n)
        except sqlite3.OperationalError:
            continue
    cur.close()
    return out
