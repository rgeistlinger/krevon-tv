"""The SQL behind the file cache (file_meta) and the per-file break and
chapter points (break_points, chapter_points).

file_meta remembers each media file's length so the legacy content-folder
catalog build does not probe every file every time. chapter_points holds
the segments the schedule builder cuts a show into; break_points is the
older table of the same shape, still read when a file has no chapters.
Both are keyed by the file's resolved path, and the points are stored as
JSON text exactly as they were produced.
"""
from __future__ import annotations

import datetime
import json
import logging
import sqlite3
from typing import Optional

from krevon.media_processor import MediaProcessor
from krevon.fluid_objects import FileRepoEntry

_log = logging.getLogger("FLUID")

# The tables as a fresh database gets them. The whitespace before each
# closing parenthesis matters: columns added later by ALTER TABLE are
# appended before it, and the stored definitions feed the schema
# fingerprint (krevon/db_schema.py).
_CREATE_FILE_META = """CREATE TABLE IF NOT EXISTS file_meta (
    path TEXT PRIMARY KEY,
    duration REAL,
    size INTEGER,
    first_added TIMESTAMP,
    last_mod TIMESTAMP,
    last_checked TIMESTAMP,
    last_updated TIMESTAMP,
    meta TEXT
    )"""
_CREATE_BREAK_POINTS = """CREATE TABLE IF NOT EXISTS break_points (
    path TEXT PRIMARY KEY,
    points TEXT,
    last_updated TIMESTAMP
    )"""
_CREATE_CHAPTER_POINTS = """CREATE TABLE IF NOT EXISTS chapter_points (
    path TEXT PRIMARY KEY,
    points TEXT,
    last_updated TIMESTAMP
    )"""

# Columns that arrived after the tables did: (table, column, definition).
_ADDED_COLUMNS = (
    ("file_meta", "media_type", "media_type TEXT DEFAULT 'video'"),
    # 'intrinsic' (ffprobe's chapters), 'derived' (signal analysis) or
    # 'manual_override' (an operator chose derived over intrinsic; bulk
    # re-detection leaves those alone). Rows from before the column were
    # all ffprobe's, hence the default.
    ("chapter_points", "source", "source TEXT DEFAULT 'intrinsic'"),
)

# Older databases declared break_points.path and chapter_points.path as
# foreign keys into file_meta. The library scan never fills file_meta, so
# on such a database every chapter or break write failed. SQLite cannot
# drop a constraint, so the table is rebuilt without it, rows kept.
_WITHOUT_FILE_META_KEY = {
    "break_points":
        "CREATE TABLE break_points__new (path TEXT PRIMARY KEY, "
        "points TEXT, last_updated TIMESTAMP);"
        "INSERT INTO break_points__new (path, points, last_updated) "
        "SELECT path, points, last_updated FROM break_points;"
        "DROP TABLE break_points;"
        "ALTER TABLE break_points__new RENAME TO break_points;",
    "chapter_points":
        "CREATE TABLE chapter_points__new (path TEXT PRIMARY KEY, "
        "points TEXT, last_updated TIMESTAMP, source TEXT DEFAULT 'intrinsic');"
        "INSERT INTO chapter_points__new (path, points, last_updated, source) "
        "SELECT path, points, last_updated, source FROM chapter_points;"
        "DROP TABLE chapter_points;"
        "ALTER TABLE chapter_points__new RENAME TO chapter_points;",
}


def _columns(cursor: sqlite3.Cursor, table: str) -> list[str]:
    cursor.execute(f"PRAGMA table_info({table})")
    return [row[1] for row in cursor.fetchall()]


def _refers_to_file_meta(cursor: sqlite3.Cursor, table: str) -> bool:
    cursor.execute(f"PRAGMA foreign_key_list({table})")
    # foreign_key_list rows: (id, seq, table, from, to, ...)
    return any((row[2] or "").lower() == "file_meta" for row in cursor.fetchall())


def _read_for_cache(entry: FileRepoEntry) -> Optional[str]:
    """Probe the file behind a cache entry and put its length and tags on
    the entry. Returns its media type, or None when it has no length."""
    probed = MediaProcessor.process_one(entry.path, "processing", [])
    if not probed:
        return None
    entry.duration = probed.duration
    media_type = MediaProcessor.get_media_type(entry.path)
    tags = MediaProcessor.extract_audio_metadata(entry.path) if media_type == "audio" else None
    entry.meta = json.dumps(tags) if tags else ""
    return media_type


class FluidStatements:
    """Static SQL helpers on a connection the caller opens and closes.
    The writers commit their own work."""

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    @staticmethod
    def init_db(connection: sqlite3.Connection):
        """Create the three tables, add the columns they gained over time,
        and drop the old file_meta foreign keys. Safe to run every start."""
        cursor = connection.cursor()
        cursor.execute(_CREATE_FILE_META)
        cursor.execute(_CREATE_BREAK_POINTS)
        cursor.execute(_CREATE_CHAPTER_POINTS)

        for table, column, definition in _ADDED_COLUMNS:
            if column in _columns(cursor, table):
                continue
            _log.info("Adding %s column to %s table", column, table)
            cursor.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")
            connection.commit()
            _log.info("Added %s column to %s table", column, table)

        for table, rebuild in _WITHOUT_FILE_META_KEY.items():
            if not _refers_to_file_meta(cursor, table):
                continue
            _log.info("Dropping vestigial file_meta FK from %s (recreating, preserving rows)", table)
            # foreign_keys can only be switched outside a transaction.
            connection.commit()
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.executescript("BEGIN;" + rebuild + "COMMIT;")
            connection.execute("PRAGMA foreign_keys=ON")
            _log.info("%s: file_meta FK removed", table)

        cursor.close()

    # ------------------------------------------------------------------
    # The file cache
    # ------------------------------------------------------------------

    @staticmethod
    def check_file_cache(connection: sqlite3.Connection, full_path) -> Optional[FileRepoEntry]:
        """The cached entry for a resolved path, or None."""
        row = connection.execute("SELECT * FROM file_meta WHERE path = ?;", (full_path,)).fetchone()
        return FileRepoEntry(row) if row else None

    @staticmethod
    def iterate_file_entries(connection: sqlite3.Connection, entries: list[FileRepoEntry]) -> None:
        """Bring the cache up to date with files just found on disk: add
        the new ones, re-read the changed ones (size or mtime), and re-read
        audio files cached without tags (cached before mutagen was there)."""
        for entry in entries:
            row = connection.execute("SELECT * FROM file_meta WHERE path = ?;", (entry.path,)).fetchone()
            if not row:
                FluidStatements.add_file_entry(connection, entry)
                continue
            cached = FileRepoEntry(row)
            stale = entry != cached
            if cached.media_type == "audio" and not cached.meta:
                _log.info("Audio file missing metadata, will refresh: %s", entry.path)
                stale = True
            if stale:
                FluidStatements.update_file_entry(connection, entry)

    @staticmethod
    def update_file_entry(connection: sqlite3.Connection, entry: FileRepoEntry):
        """Re-read a changed file and rewrite its row (first_added stays).
        False when the file no longer has a length; the row is left."""
        stamp = datetime.datetime.now()
        media_type = _read_for_cache(entry)
        if media_type is None:
            return False
        _log.info("Updating existing file entry: %s", entry.path)
        connection.execute(
            "UPDATE file_meta SET duration=?, size=?, last_mod=?, last_updated=?, "
            "last_checked=?, meta=?, media_type=? WHERE path=?;",
            (entry.duration, entry.size, entry.last_mod, stamp, stamp, entry.meta, media_type, entry.path))
        connection.commit()

    @staticmethod
    def add_file_entry(connection: sqlite3.Connection, entry: FileRepoEntry):
        """Read a file new to the cache and add its row. False when it has
        no length (nothing is written; the entry's dates are set anyway)."""
        stamp = datetime.datetime.now()
        entry.first_added = entry.last_checked = entry.last_updates = stamp
        media_type = _read_for_cache(entry)
        if media_type is None:
            return False
        _log.info("Caching new file entry: %s", entry)
        connection.execute("INSERT OR REPLACE INTO file_meta VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);",
                           entry.to_db_row() + (media_type,))
        connection.commit()

    # ------------------------------------------------------------------
    # Break and chapter points
    # ------------------------------------------------------------------

    @staticmethod
    def get_break_points(connection: sqlite3.Connection, path: str) -> dict:
        """The stored break points (usually a list of segments); {} when
        the file has none."""
        row = connection.execute("SELECT points FROM break_points WHERE path=?", (path,)).fetchone()
        return json.loads(row[0]) if row else {}

    @staticmethod
    def add_chapter_points(connection: sqlite3.Connection, path: str, points: dict,
                           source: str = "intrinsic"):
        """Store (or replace) a file's chapter points. [] records "looked,
        found none", so the file is not scanned again."""
        connection.execute(
            "REPLACE INTO chapter_points (path, points, last_updated, source) VALUES(?, ?, ?, ?)",
            (path, json.dumps(points), datetime.datetime.now(), source))
        connection.commit()

    @staticmethod
    def get_chapter_points(connection: sqlite3.Connection, path: str) -> dict:
        """The file's chapter segments; {} when never scanned or when the
        scan found none, which the schedule builder reads as "no usable
        chapters"."""
        row = connection.execute("SELECT points FROM chapter_points WHERE path=?", (path,)).fetchone()
        if not row:
            return {}
        return json.loads(row[0]) or {}

    @staticmethod
    def get_chapter_record(connection: sqlite3.Connection, path: str):
        """{points, last_updated, source} for the admin pages and the
        detection scheduler, or None when the file has no row. Unreadable
        points count as none; a missing source as 'intrinsic'."""
        row = connection.execute(
            "SELECT points, last_updated, source FROM chapter_points WHERE path=?", (path,)).fetchone()
        if not row:
            return None
        points_text, last_updated, source = row
        try:
            points = json.loads(points_text) if points_text else []
        except (TypeError, ValueError):
            points = []
        return {"points": points, "last_updated": last_updated, "source": source or "intrinsic"}

    @staticmethod
    def delete_chapter_points(connection: sqlite3.Connection, path: str):
        connection.execute("DELETE FROM chapter_points WHERE path=?", (path,))
        connection.commit()
