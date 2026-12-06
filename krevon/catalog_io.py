"""The per-station catalog in the database (catalog_entries) and the
manual metadata corrections kept beside it.

catalog_entries is what a station without the universal library schedules
from. Rows are read back with SELECT * and unpacked by position
(CatalogEntry.from_db_row), TVs keep a synced copy of the table, and
liquid_blocks.content_json points at rows by id — so the column order, the
way older databases are brought up to date and the JSON in the hints
column never change."""
import json
import logging
import os

from krevon.catalog_entry import CatalogEntry
from krevon.db_util import connect_db
from krevon.station_manager import StationManager

_log = logging.getLogger("CATIO")
_TABLES_READY: set = set()

# The table as a new database gets it. Columns added later come after
# these, in the order of _LATER_COLUMNS, so every database ends up with
# the same column order whatever age it started at.
_FIRST_COLUMNS = (
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("station", "TEXT NOT NULL"),
    ("path", "TEXT NOT NULL"),
    ("title", "TEXT NOT NULL"),
    ("duration", "REAL NOT NULL"),
    ("tag", "TEXT NOT NULL"),
    ("count", "INTEGER DEFAULT 0"),
    ("hints", "TEXT"),
    ("created_at", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
    ("updated_at", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
    ("realpath", "TEXT"),
    ("content_type", "TEXT DEFAULT 'feature'"),
)

# Added to databases that predate them, in this order. realpath and
# content_type are already in a new table; the TMDB episode fields are
# all optional (rows from before them read as NULL and still load).
_LATER_COLUMNS = (
    ("realpath", "TEXT"),
    ("content_type", "TEXT DEFAULT 'feature'"),
    ("media_type", "TEXT DEFAULT 'video'"),
    ("show_title", "TEXT"),
    ("season_number", "INTEGER"),
    ("episode_number", "INTEGER"),
    ("episode_title", "TEXT"),
    ("episode_overview", "TEXT"),
    ("episode_air_date", "TEXT"),
    ("episode_still_path", "TEXT"),
    ("tmdb_show_id", "INTEGER"),
    ("metadata_source", "TEXT"),
    ("metadata_fetched_at", "TIMESTAMP"),
)

# Columns whose addition is announced twice (before and after), as the
# start-up log has always shown for them.
_ANNOUNCED_TWICE = ("content_type", "media_type")

_INDEXES = (
    ("idx_catalog_station", "station"),
    ("idx_catalog_tag", "tag"),
    ("idx_catalog_path", "path"),
    ("idx_catalog_tag_duration_count", "station, tag, duration, count"),
)

# The TMDB episode fields, in column order; written by both insert paths.
_EPISODE_FIELDS = tuple(name for name, _ in _LATER_COLUMNS[3:])

# What a write stores, in this order (updated_at is set by SQLite).
_WRITTEN = ("station", "path", "realpath", "title", "duration", "tag", "count",
            "hints", "content_type", "media_type") + _EPISODE_FIELDS

# On a rebuild an existing row keeps its id (blocks point at it), its play
# count and when it was first seen; everything else follows the file.
_KEPT_ON_REBUILD = ("station", "path", "tag", "count")


def _hints_text(entry):
    """The hints column: a JSON list holding each hint as its own JSON
    string, or NULL when there are none."""
    encoded = [json.dumps(h.toJSON()) if h else None for h in entry.hints]
    return json.dumps(encoded) if encoded else None


def _written_values(station_name, entry):
    values = {
        "station": station_name,
        "path": entry.path,
        "realpath": entry.realpath,
        "title": entry.title,
        "duration": entry.duration,
        "tag": entry.tag,
        "count": entry.count,
        "hints": _hints_text(entry),
        "content_type": entry.content_type,
        "media_type": entry.media_type,
    }
    for name in _EPISODE_FIELDS:
        values[name] = getattr(entry, name, None)
    return tuple(values[name] for name in _WRITTEN)


def _insert_sql(verb, tail=""):
    names = ", ".join(_WRITTEN)
    marks = ", ".join("?" for _ in _WRITTEN)
    return (f"{verb} INTO catalog_entries ({names}, updated_at) "
            f"VALUES ({marks}, CURRENT_TIMESTAMP){tail}")


_REPLACE_SQL = _insert_sql("INSERT OR REPLACE")
_UPSERT_SQL = _insert_sql(
    "INSERT",
    " ON CONFLICT(station, tag, path) DO UPDATE SET "
    + ", ".join(f"{n} = excluded.{n}" for n in _WRITTEN if n not in _KEPT_ON_REBUILD)
    + ", updated_at = CURRENT_TIMESTAMP")


class CatalogIO:
    def __init__(self):
        self._l = _log
        self.db_path = StationManager().server_conf["db_path"]
        # DDL once per (process, db_path) — CatalogIO is constructed
        # per request on some paths (e.g. the /schedules legacy
        # fallback), and re-running four CREATE TABLE IF NOT EXISTS
        # per construction both contends the writer slot during
        # regens and burns file descriptors under bursts (2026-09-27:
        # 112 guide 500s in one minute of fast page-flipping).
        if self.db_path not in _TABLES_READY:
            self._init_catalog_table()
            self._init_metadata_overrides_table()
            self._init_show_tmdb_overrides_table()
            self._init_path_tmdb_overrides_table()
            _TABLES_READY.add(self.db_path)

    def _init_catalog_table(self):
        """Make catalog_entries (one row per file per station and tag) or
        bring an older one up to date."""
        definition = ",\n    ".join(
            [f"{name} {decl}" for name, decl in _FIRST_COLUMNS] + ["UNIQUE(station, tag, path)"])
        with connect_db(self.db_path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS catalog_entries (\n    " + definition + "\n)")
            present = {row[1] for row in db.execute("PRAGMA table_info(catalog_entries)")}
            for name, decl in _LATER_COLUMNS:
                if name in present:
                    continue
                self._l.info("Adding %s column to catalog_entries table", name)
                db.execute(f"ALTER TABLE catalog_entries ADD COLUMN {name} {decl}")
                if name == "realpath":
                    self._fill_realpaths(db)
                db.commit()
                if name in _ANNOUNCED_TWICE:
                    self._l.info("Added %s column to catalog_entries table", name)
            for index, columns in _INDEXES:
                db.execute(f"CREATE INDEX IF NOT EXISTS {index} ON catalog_entries({columns})")

    def _fill_realpaths(self, db):
        """Rows from before the realpath column get it from their path."""
        pending = db.execute("SELECT id, path FROM catalog_entries WHERE realpath IS NULL").fetchall()
        for row_id, path in pending:
            try:
                db.execute("UPDATE catalog_entries SET realpath = ? WHERE id = ?",
                           (os.path.realpath(path), row_id))
            except Exception as problem:  # one odd path must not stop the rest
                self._l.warning("Could not compute realpath for %s: %s", path, problem)
        db.commit()
        self._l.info("Updated realpath for %s existing entries", len(pending))

    def _init_metadata_overrides_table(self):
        """
        Creates a table that stores manual metadata corrections,
        keyed by the entry's resolved filesystem path (realpath).

        Orthogonal to catalog_entries - a full catalog rebuild wipes
        catalog_entries but leaves this table intact, so user
        corrections survive rebuilds forever.

        Orthogonal to stations, too - the same physical file
        referenced from multiple station catalogs gets ONE override
        row that applies everywhere the file is used. Edit once,
        apply to every station that references the file.

        If an older (station, path)-keyed version of this table
        exists from a previous build of the feature, drop it and
        recreate. Existing overrides are discarded per explicit
        user opt-in during the schema change.
        """
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()

            # Detect and drop an old-schema overrides table if present.
            # The old schema used (station, path) as its unique key; the
            # new schema uses realpath. SQLite has no good ALTER TABLE
            # path for this kind of restructuring, so we drop and recreate.
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='catalog_metadata_overrides'"
            )
            table_exists = cursor.fetchone() is not None
            if table_exists:
                cursor.execute("PRAGMA table_info(catalog_metadata_overrides)")
                existing_cols = [row[1] for row in cursor.fetchall()]
                if "station" in existing_cols or "realpath" not in existing_cols:
                    self._l.info(
                        "Migrating catalog_metadata_overrides to realpath-based keying "
                        "(existing per-station overrides will be discarded)"
                    )
                    cursor.execute("DROP TABLE catalog_metadata_overrides")

            cursor.execute(
                """CREATE TABLE IF NOT EXISTS catalog_metadata_overrides (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        realpath TEXT NOT NULL UNIQUE,
                        show_title TEXT,
                        season_number INTEGER,
                        episode_number INTEGER,
                        episode_title TEXT,
                        episode_overview TEXT,
                        episode_air_date TEXT,
                        episode_still_path TEXT,
                        tmdb_show_id INTEGER,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )"""
            )
            cursor.execute(
                """CREATE INDEX IF NOT EXISTS idx_metadata_overrides_realpath
                   ON catalog_metadata_overrides(realpath)"""
            )
            cursor.close()
            connection.commit()

    # ------------------------------------------------------------------
    # Show-level TMDB override table (keyed by show folder path)

    def _init_show_tmdb_overrides_table(self):
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """CREATE TABLE IF NOT EXISTS show_tmdb_overrides (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    show_dir TEXT NOT NULL UNIQUE,
                    tmdb_show_id INTEGER NOT NULL,
                    show_title TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )"""
            )
            cursor.execute(
                """CREATE INDEX IF NOT EXISTS idx_show_tmdb_overrides_dir
                   ON show_tmdb_overrides(show_dir)"""
            )
            cursor.close()
            connection.commit()

    def get_all_show_tmdb_overrides(self) -> dict:
        """Return all show overrides as a dict keyed by show_dir.
        Loaded once per enrichment run before iterating entries."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT show_dir, tmdb_show_id, show_title FROM show_tmdb_overrides"
            )
            rows = cursor.fetchall()
            cursor.close()
        return {
            row[0]: {"tmdb_show_id": row[1], "show_title": row[2]}
            for row in rows
        }

    def put_show_tmdb_override(
        self, show_dir: str, tmdb_show_id: int, show_title: str = None
    ):
        """Upsert a show-level TMDB override."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """INSERT INTO show_tmdb_overrides (show_dir, tmdb_show_id, show_title, updated_at)
                   VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(show_dir) DO UPDATE SET
                     tmdb_show_id = excluded.tmdb_show_id,
                     show_title   = excluded.show_title,
                     updated_at   = CURRENT_TIMESTAMP""",
                (show_dir, tmdb_show_id, show_title),
            )
            cursor.close()
            connection.commit()

    def delete_show_tmdb_override(self, show_dir: str):
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "DELETE FROM show_tmdb_overrides WHERE show_dir = ?", (show_dir,)
            )
            cursor.close()
            connection.commit()

    def list_show_tmdb_overrides(self) -> list:
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """SELECT show_dir, tmdb_show_id, show_title, updated_at
                   FROM show_tmdb_overrides ORDER BY show_dir"""
            )
            rows = cursor.fetchall()
            cursor.close()
        return [
            {
                "show_dir": r[0],
                "tmdb_show_id": r[1],
                "show_title": r[2],
                "updated_at": r[3],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Path-level TMDB override table (keyed by path prefix).
    #
    # Solves the "sequence chain folder" pattern: files physically
    # inside the parent show's folder that should be tagged as a
    # DIFFERENT TMDB show (e.g. Crusade files under Babylon_5/S06
    # because Crusade aired in B5's timeslot and the operator wants
    # the scheduler to treat them as one continuous run).
    #
    # Distinct from show_tmdb_overrides:
    #   show_tmdb_overrides — keyed on the show DIR (one entry per
    #     show folder). _get_show_dir collapses "Season N" subdirs
    #     up to the show root, so this table can't distinguish a
    #     subfolder-specific override.
    #   path_tmdb_overrides — keyed on a path PREFIX matched against
    #     the file's full realpath (no Season-N collapse). Longest
    #     matching prefix wins at enrichment time.

    def _init_path_tmdb_overrides_table(self):
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """CREATE TABLE IF NOT EXISTS path_tmdb_overrides (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path_prefix TEXT NOT NULL UNIQUE,
                    tmdb_show_id INTEGER NOT NULL,
                    show_title TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )"""
            )
            cursor.execute(
                """CREATE INDEX IF NOT EXISTS idx_path_tmdb_overrides_prefix
                   ON path_tmdb_overrides(path_prefix)"""
            )
            cursor.close()
            connection.commit()

    def get_all_path_tmdb_overrides(self) -> dict:
        """Return all path overrides as a dict keyed by path_prefix.
        Loaded once per enrichment run; consulted via longest-prefix
        match against the file's realpath."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT path_prefix, tmdb_show_id, show_title FROM path_tmdb_overrides"
            )
            rows = cursor.fetchall()
            cursor.close()
        return {
            row[0]: {"tmdb_show_id": row[1], "show_title": row[2]}
            for row in rows
        }

    def put_path_tmdb_override(
        self, path_prefix: str, tmdb_show_id: int, show_title: str = None
    ):
        """Upsert a path-prefix TMDB override. The prefix is matched
        against file realpaths at enrichment time (longest match wins)."""
        # Normalize the prefix: strip whitespace, convert backslashes,
        # drop trailing slash. Reject empty / whitespace-only / slash-
        # only inputs so a typo can't insert a row that would match
        # every realpath.
        normalized = (path_prefix or "").replace("\\", "/").strip().rstrip("/")
        if not normalized.replace("/", "").strip():
            raise ValueError("path_prefix cannot be empty")
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """INSERT INTO path_tmdb_overrides (path_prefix, tmdb_show_id, show_title, updated_at)
                   VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(path_prefix) DO UPDATE SET
                     tmdb_show_id = excluded.tmdb_show_id,
                     show_title   = excluded.show_title,
                     updated_at   = CURRENT_TIMESTAMP""",
                (normalized, tmdb_show_id, show_title),
            )
            cursor.close()
            connection.commit()

    def delete_path_tmdb_override(self, path_prefix: str) -> int:
        normalized = path_prefix.replace("\\", "/").rstrip("/")
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "DELETE FROM path_tmdb_overrides WHERE path_prefix = ?",
                (normalized,),
            )
            n = cursor.rowcount
            cursor.close()
            connection.commit()
            return n

    def list_path_tmdb_overrides(self) -> list:
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """SELECT path_prefix, tmdb_show_id, show_title, updated_at
                   FROM path_tmdb_overrides ORDER BY path_prefix"""
            )
            rows = cursor.fetchall()
            cursor.close()
        return [
            {
                "path_prefix": r[0],
                "tmdb_show_id": r[1],
                "show_title": r[2],
                "updated_at": r[3],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Metadata override CRUD (keyed by realpath, cross-station)

    _OVERRIDE_FIELDS = [
        "show_title",
        "season_number",
        "episode_number",
        "episode_title",
        "episode_overview",
        "episode_air_date",
        "episode_still_path",
        "tmdb_show_id",
    ]

    def get_metadata_override(self, realpath: str):
        """Return the override dict for a single physical file, or None
        if no override exists. Keyed by realpath so the same override
        applies to every station that references the file."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """SELECT show_title, season_number, episode_number, episode_title,
                          episode_overview, episode_air_date, episode_still_path,
                          tmdb_show_id, updated_at
                   FROM catalog_metadata_overrides
                   WHERE realpath = ?""",
                (realpath,),
            )
            row = cursor.fetchone()
            cursor.close()
            if row is None:
                return None
            return {
                "show_title": row[0],
                "season_number": row[1],
                "episode_number": row[2],
                "episode_title": row[3],
                "episode_overview": row[4],
                "episode_air_date": row[5],
                "episode_still_path": row[6],
                "tmdb_show_id": row[7],
                "updated_at": row[8],
            }

    def get_all_overrides(self) -> dict:
        """Return every override in the database keyed by realpath.
        Used by the enricher during catalog build so it can apply
        overrides with a single query instead of one per entry.
        Not station-scoped - overrides are cross-station by design."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """SELECT realpath, show_title, season_number, episode_number, episode_title,
                          episode_overview, episode_air_date, episode_still_path,
                          tmdb_show_id
                   FROM catalog_metadata_overrides"""
            )
            rows = cursor.fetchall()
            cursor.close()
        out = {}
        for row in rows:
            out[row[0]] = {
                "show_title": row[1],
                "season_number": row[2],
                "episode_number": row[3],
                "episode_title": row[4],
                "episode_overview": row[5],
                "episode_air_date": row[6],
                "episode_still_path": row[7],
                "tmdb_show_id": row[8],
            }
        return out

    def put_metadata_override(self, realpath: str, fields: dict):
        """Insert or update an override row, keyed by realpath. `fields`
        is a dict of any subset of _OVERRIDE_FIELDS. NULL values
        explicitly passed in are persisted as NULL - callers that want
        to "clear" a specific field should pass it as None."""
        set_cols = [k for k in fields.keys() if k in self._OVERRIDE_FIELDS]

        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT id FROM catalog_metadata_overrides WHERE realpath = ?",
                (realpath,),
            )
            existing = cursor.fetchone()

            if existing is None:
                cols = ["realpath"] + set_cols
                placeholders = ", ".join(["?"] * len(cols))
                values = [realpath] + [fields[k] for k in set_cols]
                cursor.execute(
                    f"INSERT INTO catalog_metadata_overrides ({', '.join(cols)}) "
                    f"VALUES ({placeholders})",
                    values,
                )
            else:
                if set_cols:
                    assignments = ", ".join(f"{c} = ?" for c in set_cols)
                    values = [fields[k] for k in set_cols] + [realpath]
                    cursor.execute(
                        f"UPDATE catalog_metadata_overrides "
                        f"SET {assignments}, updated_at = CURRENT_TIMESTAMP "
                        f"WHERE realpath = ?",
                        values,
                    )
            connection.commit()
            cursor.close()

    def delete_metadata_override(self, realpath: str):
        """Remove the override row for this realpath. No-op if missing."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "DELETE FROM catalog_metadata_overrides WHERE realpath = ?",
                (realpath,),
            )
            connection.commit()
            cursor.close()

    def update_entry_metadata_fields(self, dbid: int, fields: dict):
        """Targeted UPDATE of metadata columns on a single catalog_entries
        row. Used by the manual correction API so edits are visible in
        the guide immediately."""
        _allowed = [
            "show_title", "season_number", "episode_number", "episode_title",
            "episode_overview", "episode_air_date", "episode_still_path",
            "tmdb_show_id", "metadata_source", "metadata_fetched_at",
        ]
        set_cols = [k for k in fields.keys() if k in _allowed]
        if not set_cols:
            return
        assignments = ", ".join(f"{c} = ?" for c in set_cols)
        values = [fields[k] for k in set_cols] + [dbid]
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                f"UPDATE catalog_entries SET {assignments}, updated_at = CURRENT_TIMESTAMP "
                f"WHERE id = ?",
                values,
            )
            connection.commit()
            cursor.close()

    def update_entries_by_realpath(self, realpath: str, fields: dict) -> int:
        """Bulk UPDATE of metadata columns on every catalog_entries row
        that points at the given realpath. This is the cascade mechanism
        that makes a manual override on one station's entry visible in
        every station that references the same physical file. Returns
        the number of rows affected."""
        _allowed = [
            "show_title", "season_number", "episode_number", "episode_title",
            "episode_overview", "episode_air_date", "episode_still_path",
            "tmdb_show_id", "metadata_source", "metadata_fetched_at",
        ]
        set_cols = [k for k in fields.keys() if k in _allowed]
        if not set_cols:
            return 0
        assignments = ", ".join(f"{c} = ?" for c in set_cols)
        values = [fields[k] for k in set_cols] + [realpath]
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                f"UPDATE catalog_entries SET {assignments}, updated_at = CURRENT_TIMESTAMP "
                f"WHERE realpath = ?",
                values,
            )
            affected = cursor.rowcount
            connection.commit()
            cursor.close()
            return affected

    # ------------------------------------------------------------------
    # catalog_entries rows

    def _entries(self, where, params=(), order=""):
        """Rows of catalog_entries matching `where`, as CatalogEntry."""
        sql = f"SELECT * FROM catalog_entries WHERE {where}"
        if order:
            sql += f" ORDER BY {order}"
        with connect_db(self.db_path) as db:
            rows = db.execute(sql, params).fetchall()
        return [CatalogEntry.from_db_row(row) for row in rows]

    def _first_entry(self, where, params):
        found = self._entries(where, params)
        return found[0] if found else None

    def entry_by_id(self, entry_id: int):
        return self._first_entry("id = ?", (entry_id,))

    def entries_by_ids(self, entry_ids: list[int]) -> dict[int, CatalogEntry]:
        """The entries with these ids that exist, keyed by id."""
        if len(entry_ids) == 0:
            return {}
        marks = ",".join("?" for _ in entry_ids)
        return {e.dbid: e for e in self._entries(f"id IN ({marks})", list(entry_ids))}

    def _write_entries(self, sql, station_name, catalog_entries, skipped):
        with connect_db(self.db_path) as db:
            for entry in catalog_entries:
                if not isinstance(entry, CatalogEntry):
                    skipped(entry)
                    continue
                db.execute(sql, _written_values(station_name, entry))
            db.commit()

    def upsert_catalog_entries(self, station_name: str, catalog_entries: list[CatalogEntry]):
        """Write a rebuilt catalog without disturbing what refers to it.

        A row already there for the same (station, tag, path) keeps its
        id — schedule blocks point at it from liquid_blocks.content_json —
        along with its play count and created_at; the rest (title,
        duration, realpath, hints, types, TMDB fields) is refreshed, so
        renames and new metadata are picked up. New files get new rows."""
        self._write_entries(
            _UPSERT_SQL, station_name, catalog_entries,
            lambda e: self._l.warning("Entry %r is not a CatalogEntry instance. Skipping.", e))

    def put_catalog_entries(self, station_name: str, catalog_entries: list[CatalogEntry]):
        """Write entries, replacing any row with the same (station, tag,
        path) by a new one (new id). Used after the station's catalog has
        been deleted."""
        self._write_entries(
            _REPLACE_SQL, station_name, catalog_entries,
            lambda e: print(f"Warning: Entry {e} is not a CatalogEntry instance. Skipping."))

    def get_catalog_entries(self, station_name: str):
        return self._entries("station = ?", (station_name,), "tag, title")

    def search_catalog_entries(self, station_name: str, query: str):
        """Entries whose title, tag or path contains `query` (SQL LIKE, so
        case-insensitive for ASCII and % / _ act as wildcards)."""
        pattern = f"%{query}%"
        return self._entries("station = ? AND (title LIKE ? OR tag LIKE ? OR path LIKE ?)",
                             (station_name, pattern, pattern, pattern), "tag, title")

    def delete_all_entries_for_station(self, station_name: str):
        with connect_db(self.db_path) as db:
            db.execute("DELETE FROM catalog_entries WHERE station = ?", (station_name,))
            db.commit()

    @staticmethod
    def _show_dir_like_params(show_dir: str):
        """Return (exact, prefix_pattern, abs_exact, abs_prefix_pattern) for
        SQL LIKE matching against path/realpath columns. LIKE special chars in
        the path are escaped so they are treated as literals."""
        def _esc(s):
            return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        clean = show_dir.rstrip("/")
        abs_clean = os.path.realpath(clean)
        return (
            _esc(clean),
            _esc(clean) + "/%",
            _esc(abs_clean),
            _esc(abs_clean) + "/%",
        )

    def clear_show_metadata(self, show_dir: str) -> int:
        """Reset all TMDB metadata fields to NULL for every catalog entry
        whose path or realpath falls under show_dir (at any depth).
        Returns the number of rows updated."""
        exact, prefix, abs_exact, abs_prefix = self._show_dir_like_params(show_dir)
        null_fields = (
            "show_title=NULL, season_number=NULL, episode_number=NULL, "
            "episode_title=NULL, episode_overview=NULL, episode_air_date=NULL, "
            "episode_still_path=NULL, tmdb_show_id=NULL, "
            "metadata_source=NULL, metadata_fetched_at=NULL"
        )
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                f"UPDATE catalog_entries SET {null_fields}, updated_at=CURRENT_TIMESTAMP "
                f"WHERE path = ? OR path LIKE ? ESCAPE '\\' "
                f"   OR realpath = ? OR realpath LIKE ? ESCAPE '\\'",
                (exact, prefix, abs_exact, abs_prefix),
            )
            affected = cursor.rowcount
            connection.commit()
            cursor.close()
            return affected

    def delete_show_entries(self, show_dir: str) -> int:
        """Delete every catalog entry whose path or realpath falls under
        show_dir (at any depth). Returns the number of rows deleted."""
        exact, prefix, abs_exact, abs_prefix = self._show_dir_like_params(show_dir)
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "DELETE FROM catalog_entries "
                "WHERE path = ? OR path LIKE ? ESCAPE '\\' "
                "   OR realpath = ? OR realpath LIKE ? ESCAPE '\\'",
                (exact, prefix, abs_exact, abs_prefix),
            )
            affected = cursor.rowcount
            connection.commit()
            cursor.close()
            return affected

    def get_entry_by_path(self, station_name: str, path: str):
        return self._first_entry("station = ? AND path = ?", (station_name, path))

    def get_by_tag(self, station_name: str, tag: str):
        # No ORDER BY: callers get the table's own order, as always.
        return self._entries("station = ? AND tag = ?", (station_name, tag))

    def batch_increment_counts(self, station_name: str, entries: list[CatalogEntry]):
        """One more play for each entry (matched by station and path);
        an entry listed twice counts twice."""
        with connect_db(self.db_path) as db:
            for entry in entries:
                if not isinstance(entry, CatalogEntry):
                    print(f"Warning: Entry {entry} is not a CatalogEntry instance. Skipping.")
                    continue
                db.execute("UPDATE catalog_entries SET count = count + 1, updated_at = CURRENT_TIMESTAMP "
                           "WHERE station = ? AND path = ?", (station_name, entry.path))
            db.commit()

    def find_best_candidates(self, station_name: str, tag: str, max_duration: float):
        """Entries of `tag` from one second up to `max_duration`, least
        played first, then by title."""
        return self._entries("station = ? AND tag = ? AND duration <= ? AND duration >= 1",
                             (station_name, tag, max_duration), "count ASC, title ASC")
