"""Storage for sequences (see krevon/sequence.py).

Two tables in the shared database, which the TVs copy:

- named_sequence: one row per (station, sequence name, tag) with the
  playable window and the cursor (current_index);
- sequence_entries: the episodes, one row each, in sequence_index order.

The layout below, the columns added at start and every statement are
what existing databases hold and expect. Sequences are never rebuilt for
us, so none of it may change shape.

Every method works inside one ``with`` block of connect_db, which commits
when the block ends (or rolls back if it raised) and closes the
connection.
"""
import logging
import uuid
from typing import List, Optional

from krevon.db_util import connect_db, make_uuid_trigger_sql
from krevon.sequence import NamedSequence
from krevon.station_manager import StationManager

_SEQUENCE_TABLE = """CREATE TABLE IF NOT EXISTS named_sequence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station TEXT NOT NULL,
    sequence_name TEXT NOT NULL,
    tag_path TEXT NOT NULL,
    start_perc REAL NOT NULL,
    end_perc REAL NOT NULL,
    current_index INTEGER NOT NULL,
    UNIQUE(station, sequence_name, tag_path)
)"""

_ENTRIES_TABLE = """CREATE TABLE IF NOT EXISTS sequence_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fpath TEXT NOT NULL,
    sequence_index INTEGER NOT NULL,
    named_sequence_id INTEGER NOT NULL,
    FOREIGN KEY(named_sequence_id) REFERENCES named_sequence(id)
)"""

# Picks out one sequence; used by every per-sequence statement.
_MATCH = "station = ? AND sequence_name = ? AND tag_path = ?"

_ENTRY_PATHS = ("SELECT fpath FROM sequence_entries "
                "WHERE named_sequence_id = ? ORDER BY sequence_index")

_ADD_ENTRY = ("INSERT INTO sequence_entries (fpath, sequence_index, named_sequence_id) "
              "VALUES (?, ?, ?)")


def _coerce_tag_to_name(tag_path: Optional[str]) -> Optional[str]:
    """named_sequence.tag_path holds a tag's NAME (e.g. 'TJ_Hooker').
    Since day grids were moved to tag UUIDs, callers often hand us the
    UUID instead; turn that into the name. Anything else, and a UUID that
    resolves to nothing, passes through unchanged, so an unknown tag
    still simply finds no sequence."""
    if not tag_path:
        return tag_path
    try:
        from krevon.tag_resolver import is_uuid, to_name
    except Exception:
        return tag_path
    if not is_uuid(tag_path):
        return tag_path
    return to_name(tag_path) or tag_path


def _episode_paths(connection, sequence_id: int) -> List[str]:
    return [row[0] for row in connection.execute(_ENTRY_PATHS, (sequence_id,))]


def _columns(cursor, table: str) -> set:
    cursor.execute(f"PRAGMA table_info({table})")
    return {column[1] for column in cursor.fetchall()}


def _add_uuid_identity(cursor, table: str) -> None:
    """Give every row of `table` a uuid. Older databases get the column,
    a uuid for each row already there and a unique index; the trigger
    then stamps new rows.

    put_sequence replaces a sequence's row, so a sequence's uuid changes
    whenever it is rebuilt. Nothing relies on it staying the same:
    sequences are found by (station, name, tag)."""
    if "uuid" not in _columns(cursor, table):
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN uuid TEXT")
        cursor.execute(f"SELECT id FROM {table} WHERE uuid IS NULL")
        for (row_id,) in cursor.fetchall():
            cursor.execute(f"UPDATE {table} SET uuid = ? WHERE id = ?",
                           (str(uuid.uuid4()), row_id))
        cursor.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_uuid ON {table}(uuid)")
    cursor.execute(make_uuid_trigger_sql(table))


class SequenceIO:
    def __init__(self):
        conf = StationManager().server_conf
        self.db_path = conf["db_path"]
        self._init_sequence_table()

    def _connect(self):
        return connect_db(self.db_path)

    def _init_sequence_table(self) -> None:
        """Create the tables, then bring older ones up to date. The order
        of the added columns is part of the layout: keep it."""
        with self._connect() as connection:
            schema = connection.cursor()
            schema.execute(_SEQUENCE_TABLE)
            schema.execute(_ENTRIES_TABLE)
            # The episode a cancellation set aside, which the next
            # schedule build must not cancel again; cleared once it airs.
            if "cancellation_protected_realpath" not in _columns(schema, "named_sequence"):
                schema.execute("ALTER TABLE named_sequence "
                               "ADD COLUMN cancellation_protected_realpath TEXT")
            _add_uuid_identity(schema, "named_sequence")
            _add_uuid_identity(schema, "sequence_entries")

    # -- whole sequences ---------------------------------------------------

    def put_sequence(self, station_name: str, named_sequence) -> None:
        """Store a sequence and its episodes under `station_name`.

        INSERT OR REPLACE gives the sequence a new row. If the sequence
        already has stored episodes, those still point at the old row and
        foreign keys are on, so the write fails (IntegrityError) and
        nothing changes: callers delete the station's sequences first."""
        ns = named_sequence
        with self._connect() as connection:
            sequence_id = connection.execute(
                "INSERT OR REPLACE INTO named_sequence "
                "(station, sequence_name, tag_path, start_perc, end_perc, current_index) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (station_name, ns.sequence_name, ns.tag_path,
                 ns.start_perc, ns.end_perc, ns.current_index)).lastrowid
            for position, episode in enumerate(ns.episodes):
                connection.execute(_ADD_ENTRY, (episode.fpath, position, sequence_id))

    def get_sequence(self, station_name: str, sequence_name: str,
                     tag_path: str) -> Optional[NamedSequence]:
        tag_path = _coerce_tag_to_name(tag_path)
        with self._connect() as connection:
            found = connection.execute(
                f"SELECT id, start_perc, end_perc, current_index FROM named_sequence "
                f"WHERE {_MATCH}",
                (station_name, sequence_name, tag_path)).fetchone()
            if found is not None:
                sequence_id, start_perc, end_perc, current_index = found
                paths = _episode_paths(connection, sequence_id)
        if found is None:
            return None
        return NamedSequence(station_name, sequence_name, tag_path,
                             start_perc, end_perc, current_index, paths)

    def get_all_sequences_for_station(self, station_name: str) -> List[NamedSequence]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id, sequence_name, tag_path, start_perc, end_perc, current_index "
                "FROM named_sequence WHERE station = ?",
                (station_name,)).fetchall()
            return [NamedSequence(station_name, name, tag, start_perc, end_perc, current_index,
                                  _episode_paths(connection, sequence_id))
                    for sequence_id, name, tag, start_perc, end_perc, current_index in rows]

    def delete_sequences_for_station(self, station_name: str) -> None:
        """Episodes first: they refer to their sequence's row."""
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM sequence_entries WHERE named_sequence_id IN "
                "(SELECT id FROM named_sequence WHERE station = ?)",
                (station_name,))
            connection.execute("DELETE FROM named_sequence WHERE station = ?", (station_name,))

    # -- the cancellation-protected episode --------------------------------

    def get_protected_realpath(self, station_name: str, sequence_name: str,
                               tag_path: str) -> Optional[str]:
        """The episode a cancellation set aside for this sequence (the next
        build must not cancel it again), or None. Cleared when it airs."""
        tag_path = _coerce_tag_to_name(tag_path)
        with self._connect() as connection:
            found = connection.execute(
                f"SELECT cancellation_protected_realpath FROM named_sequence WHERE {_MATCH}",
                (station_name, sequence_name, tag_path)).fetchone()
        return None if found is None else found[0]

    def set_protected_realpath(self, station_name: str, sequence_name: str,
                               tag_path: str, realpath: Optional[str]) -> bool:
        """Set the protected episode, or clear it with None. False when
        there is no such sequence."""
        tag_path = _coerce_tag_to_name(tag_path)
        with self._connect() as connection:
            cursor = connection.execute(
                f"UPDATE named_sequence SET cancellation_protected_realpath = ? WHERE {_MATCH}",
                (realpath, station_name, sequence_name, tag_path))
            return cursor.rowcount > 0

    # -- the cursor ----------------------------------------------------------

    def update_current_index(self, station_name: str, sequence_name: str,
                             tag_path: str, new_index: int) -> None:
        tag_path = _coerce_tag_to_name(tag_path)
        with self._connect() as connection:
            connection.execute(
                f"UPDATE named_sequence SET current_index = ? WHERE {_MATCH}",
                (new_index, station_name, sequence_name, tag_path))

    def update_sequence_index_by_path(self, station_name: str, sequence_name: str,
                                      tag_path: str, episode_path: str) -> bool:
        """Point the cursor at `episode_path`. False when the sequence or
        the episode is not there."""
        tag_path = _coerce_tag_to_name(tag_path)
        key = (station_name, sequence_name, tag_path)
        with self._connect() as connection:
            found = connection.execute(
                "SELECT se.sequence_index FROM sequence_entries se "
                "JOIN named_sequence ns ON se.named_sequence_id = ns.id "
                "WHERE ns.station = ? AND ns.sequence_name = ? AND ns.tag_path = ? "
                "AND se.fpath = ?",
                key + (episode_path,)).fetchone()
            if not found:
                return False
            connection.execute(
                f"UPDATE named_sequence SET current_index = ? WHERE {_MATCH}",
                (found[0],) + key)
        return True

    def update_sequence_entries(self, station_name: str, sequence_name: str, tag_path: str,
                                file_list: list, current_file: str, fallback_index: int) -> None:
        """Swap in a new episode list, in the order given, and keep the
        cursor on the episode the viewer was up to:

        - if current_file is still there, the cursor follows it;
        - otherwise, if fallback_index is still inside the list, the
          cursor stays there (a different file now);
        - otherwise it goes back to 0.

        Nothing happens when the sequence does not exist."""
        tag_path = _coerce_tag_to_name(tag_path)
        log = logging.getLogger("SEQUENCE")
        with self._connect() as connection:
            found = connection.execute(
                f"SELECT id FROM named_sequence WHERE {_MATCH}",
                (station_name, sequence_name, tag_path)).fetchone()
            if not found:
                return
            sequence_id = found[0]
            # The caller's order is the play order (broadcast order, with
            # specials where they aired). Sorting by path put "Season 10"
            # before "Season 2" and moved the specials.
            paths = [str(f) for f in file_list]

            if current_file and current_file in paths:
                cursor_at = paths.index(current_file)
                log.debug("update_sequence_entries: current file still present, index %s -> %s (%s)",
                          fallback_index, cursor_at, paths[cursor_at])
            elif fallback_index < len(paths):
                cursor_at = fallback_index
                log.debug("update_sequence_entries: current file removed, keeping index %s (now points to %s)",
                          cursor_at, paths[cursor_at])
            else:
                cursor_at = 0
                log.debug("update_sequence_entries: index %s out of bounds for %s files, resetting to 0",
                          fallback_index, len(paths))

            connection.execute("DELETE FROM sequence_entries WHERE named_sequence_id = ?",
                               (sequence_id,))
            connection.executemany(
                _ADD_ENTRY, [(path, position, sequence_id) for position, path in enumerate(paths)])
            connection.execute("UPDATE named_sequence SET current_index = ? WHERE id = ?",
                               (cursor_at, sequence_id))
