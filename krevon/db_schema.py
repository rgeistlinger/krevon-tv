"""The database's schema version: recorded in the file, checked at start.

Krevon has no migrations. Tables are created and columns are added by
"ensure" helpers spread over many modules, most of them on first use. This
module is the small piece that makes that manageable:

  * SCHEMA_VERSION is one number for "the shape of the database this code
    expects". It is written into the database file itself (SQLite's
    ``PRAGMA user_version``), so a database always says which Krevon
    schema last took it into use. A database nobody stamped yet reads 0:
    every install from before this existed.
  * At start the master compares the two. A database stamped NEWER than
    this code is refused (``newer_database_error``): older code writing to
    a newer database is how one gets corrupted, and there is no downgrade.
  * ``ensure_schema`` is the one place schema changes happen at start,
    right after the pre-upgrade backup: it calls the existing helpers so
    an upgrade changes the database then, not at some later moment, and
    stamps the version when they are done.

Why ``user_version`` and not a table: it is four bytes in the file header
(page 1). Every way Krevon copies a database — the backup API (backups,
restores, the snapshot players sync from), a block-by-block delta sync, a
plain file copy, VACUUM — carries it along; it can be read from a file
that has no tables yet; changing it touches one page; and it is invisible
to the code that walks ``sqlite_master`` (station cascade, health counts).

THE RULE: any change to what tables, columns, indexes or triggers exist
bumps SCHEMA_VERSION by one, adds a line to the changelog below, and
updates SCHEMA_FINGERPRINT (``python3 -m krevon.db_schema`` prints it;
tests/test_db_schema.py fails until all three are done). A change an OLDER
player could not read — a dropped or renamed column, a table rebuilt with
its columns in another order — needs more than a bump: players accept a
newer database as it is (see ``newer_than_this_player``).
"""
from __future__ import annotations

import hashlib
import importlib
import logging
import os
import pathlib
import re
import sqlite3
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

_log = logging.getLogger("Krevon.db_schema")

# Schema changelog, oldest first. One line per version: what changed.
#   1  2026-11-28  First recorded version: the schema of the first public
#                  release. (0 = a database from before versions were
#                  recorded.)
#   2  2026-11-28  Six tables that were made on first use are made at
#                  start: sequence_cursor_moves, renumber_locks,
#                  renumber_commits, health_acks, continue_dismissed,
#                  commercial_pairs. Their definitions are unchanged.
#   3  2026-11-29  Triggers that undo TMDB's doubled quotation marks in
#                  episode overviews (library_entries, catalog_entries;
#                  krevon/overview_quotes.py). The rows already stored are
#                  mended the first time this version starts.
#   4  2026-12-07  episode_still_moves: an episode's still follows its file
#                  when the file is renamed or converted (the image is moved
#                  once the move is committed; krevon/library_io.py).
#   5  2026-12-07  transcode_jobs.not_before: a conversion whose file is on
#                  the air waits until the block ends (transcode_worker).
#   6  2026-12-07  programming_rules.timing: a scheduled show on a
#                  back-to-back station starts "at" its time or "around" it
#                  (the first break after it; scheduler_v2/back_to_back.py).
SCHEMA_VERSION = 6

# Fingerprint of the schema ensure_schema() builds in an EMPTY database.
# It only exists so the test notices a schema change that forgot the bump.
SCHEMA_FINGERPRINT = "1bd128274dbfac60"

LEGACY = 0      # what an unstamped database reads
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)


# ---------------------------------------------------------------------------
# Reading and writing the stamp
# ---------------------------------------------------------------------------

def _read_only(db_path: str, at_rest: bool = False) -> sqlite3.Connection:
    uri = pathlib.Path(db_path).resolve().as_uri() + "?mode=ro"
    if at_rest:
        uri += "&immutable=1"
    return sqlite3.connect(uri, uri=True, timeout=30.0)


def read_version(db_path: str, *, at_rest: bool = False) -> Optional[int]:
    """The schema version stamped in a database file: 0 for one that was
    never stamped, None when there is no file or it can't be read (the
    caller then carries on as before — only a database that positively
    says "newer" is refused). Opens read-only; never creates the file.

    It asks SQLite rather than reading the four header bytes because a
    database in use can have its newest header in the -wal file.
    ``at_rest`` is for a file nothing is writing (a snapshot, a finished
    download): it is read without creating -wal/-shm files beside it."""
    if not db_path or not os.path.isfile(db_path):
        return None
    try:
        conn = _read_only(db_path, at_rest)
        try:
            return int(conn.execute("PRAGMA user_version").fetchone()[0])
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError, TypeError) as e:
        _log.info("schema version of %s not readable: %s", db_path, e)
        return None


def _stamp(db_path: str) -> int:
    """Raise the database's stamp to SCHEMA_VERSION. Never lowers one and
    writes nothing when it is already right. Returns what was there."""
    from krevon.db_util import connect_db
    conn = connect_db(db_path)
    try:
        was = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if was < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
            conn.commit()
        return was
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The downgrade guard (master / standalone)
# ---------------------------------------------------------------------------

def _usable_backup(backup_dir: str) -> Optional[str]:
    """The newest snapshot this version can open (in practice the
    preUpgrade one: everything taken after the upgrade carries the newer
    stamp)."""
    try:
        from krevon import backup_manager
        for entry in backup_manager.list_backups(backup_dir):
            found = read_version(entry.path, at_rest=True)
            if found is not None and found <= SCHEMA_VERSION:
                return entry.path
    except Exception as e:  # noqa: BLE001
        _log.info("could not list backups: %s", e)
    return None


def newer_database_error(db_path: str, *, backup_dir: Optional[str] = None,
                         last_version_path: Optional[str] = None) -> Optional[str]:
    """None when this code may open the database. Otherwise the message
    to show instead of starting: what happened, why the server won't run,
    and the two ways out. Reads only — the database is not touched."""
    found = read_version(db_path)
    if found is None or found <= SCHEMA_VERSION:
        return None
    from krevon import __version__
    from krevon import backup_manager, upgrade_backup
    newer = upgrade_backup._read_last(last_version_path or upgrade_backup.MARKER_PATH)
    newer_name = f"Krevon {newer}" if newer and newer != __version__ else "the newer Krevon"
    backup_dir = backup_dir or backup_manager.DEFAULT_BACKUP_DIR
    snapshot = _usable_backup(backup_dir)
    if snapshot:
        way_back = (
            f"stop Krevon, move {db_path} out of the way (with {db_path}-wal and "
            f"{db_path}-shm if they exist), copy {snapshot} to {db_path}, and start "
            "Krevon again. That is the newest snapshot this version can open; "
            "everything changed since it was taken is lost.")
    else:
        way_back = (
            f"there is no snapshot in {backup_dir}/ that this version can open, so "
            "this needs a copy of the database from before the upgrade, put in "
            f"place of {db_path} while Krevon is stopped.")
    return (
        "The database was last used by a newer version of Krevon, and this "
        "version will not open it.\n"
        "\n"
        f"  Database:     {db_path}, schema version {found}"
        + (f" (last used by Krevon {newer})" if newer and newer != __version__ else "") + "\n"
        f"  This server:  Krevon {__version__}, understands schema version {SCHEMA_VERSION}\n"
        "\n"
        "Older code writing to a newer database can damage it, and there is no "
        "automatic downgrade. So the server has not started, and the database "
        "has not been changed.\n"
        "\n"
        "To fix it, do ONE of these:\n"
        f"  1. Install {newer_name} again and restart. Nothing is lost.\n"
        f"  2. Go back to the database from before the upgrade: {way_back}\n"
        "\n"
        "Details: docs/install-master.md, \"Going back to an older version\".")


def newer_backup_error(backup_path: str) -> Optional[str]:
    """Why a snapshot must not be restored into this version, or None."""
    found = read_version(backup_path, at_rest=True)
    if found is None or found <= SCHEMA_VERSION:
        return None
    return (f"This snapshot was made by a newer version of Krevon (schema version "
            f"{found}; this version understands {SCHEMA_VERSION}). Restoring it here "
            "could damage it. Install the newer version first, then restore.")


def refusal_app(message: str):
    """The whole server while the database is refused: every address
    answers 503 with the message (a page for a browser, JSON for anything
    else). Nothing of the real server is loaded, so nothing opens the
    database."""
    import html
    from starlette.applications import Starlette
    from starlette.responses import HTMLResponse, JSONResponse
    from starlette.routing import Route

    page = (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>Krevon has not started</title><style>"
        "body{font:16px/1.5 system-ui,sans-serif;max-width:52rem;margin:3rem auto;"
        "padding:0 1rem;color:#222;background:#fafafa}"
        "pre{white-space:pre-wrap;background:#fff;border:1px solid #ccc;"
        "border-left:4px solid #b00020;padding:1rem;border-radius:4px}"
        "</style></head><body><h1>Krevon has not started</h1>"
        f"<pre>{html.escape(message)}</pre></body></html>")

    async def refuse(request):
        if "text/html" in (request.headers.get("accept") or "").lower():
            return HTMLResponse(page, status_code=503)
        return JSONResponse({"error": "database_newer_than_server", "detail": message},
                            status_code=503)

    methods = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
    return Starlette(routes=[Route("/", refuse, methods=methods),
                             Route("/{path:path}", refuse, methods=methods)])


def serve_refusal(message: str, host: str, port: int) -> None:
    """Say why the server is not starting — in the log, and to anyone who
    opens the portal — and stay up doing only that.

    Not an exit: under Docker's ``restart: unless-stopped`` an exit is a
    restart loop with the address refusing connections, which looks like
    any crash. The same reasoning as a main_config.json that can't be
    parsed (setup_state.config_error): stay reachable and explain. The
    container reports unhealthy (its health check gets the 503), and TVs
    keep the database they already have."""
    import uvicorn
    banner = "=" * 70
    _log.error(banner)
    _log.error("Krevon is NOT starting.")
    for line in message.splitlines():
        _log.error("%s", line)
    _log.error("Until this is fixed, the portal (port %s) shows this message.", port)
    _log.error(banner)
    # No access log: TVs keep asking, and their lines would bury the above.
    uvicorn.run(refusal_app(message), host=host, port=int(port), access_log=False)


# ---------------------------------------------------------------------------
# Players
# ---------------------------------------------------------------------------

_told_player_about: set = set()


def newer_than_this_player(db_path: str, *, live: bool = False) -> Optional[Dict[str, Any]]:
    """For a player, about a database it just downloaded from the master:
    None, or a note that the master is ahead of this TV's software.

    The player still uses the database. A TV whose software is a release
    behind the server is the normal state right after the server is
    upgraded, and refusing would leave it playing a schedule that never
    updates. It is safe because schema changes are additive (new tables,
    columns added at the end) and the player's readers address columns by
    position or name, so they do not see what they do not know. The log
    gets one INFO line per server schema version; the sync result carries
    the note every time."""
    # A download is read at rest; the live database (written in place
    # page by page) can hold its newest stamp in the -wal file, which an
    # at-rest (immutable) read does not see (release review 2026-12-04).
    found = read_version(db_path, at_rest=not live)
    if found is None or found <= SCHEMA_VERSION:
        return None
    if found not in _told_player_about:
        _told_player_about.add(found)
        _log.info("the server's database is at schema version %d and this player's "
                  "software understands %d: the server runs a newer Krevon. The "
                  "database is used as it is; update this TV (bash install/update.sh).",
                  found, SCHEMA_VERSION)
    return {"database_schema": found, "player_schema": SCHEMA_VERSION,
            "note": "The server runs a newer Krevon than this TV. Update this TV."}


# ---------------------------------------------------------------------------
# Schema changes at start
# ---------------------------------------------------------------------------
# The existing helpers, called as they are. Each one is idempotent
# (CREATE … IF NOT EXISTS, a column added only when PRAGMA table_info says
# it is missing) and already runs against the live database, at start or
# on a request. On a database that is up to date they change nothing and
# do not depend on its size: all of them together measured about 60 ms,
# the same on an empty database and on a 180 MB one.
#
# Three shapes: something whose call creates its tables; a function that
# returns an open connection after creating its tables; a function that
# creates its tables on a connection it is given. Order matters where one
# refers to another's table.
_CALLS: Tuple[Tuple[str, str], ...] = (
    ("krevon.fluid_builder", "FluidBuilder"),               # file_meta, break_points, chapter_points
    ("krevon.catalog_io", "CatalogIO"),                     # catalog_entries, *_overrides
    ("krevon.liquid_io", "LiquidIO"),                       # liquid_blocks, schedule_decisions, shadow
    ("krevon.sequence_io", "SequenceIO"),                   # named_sequence, sequence_entries
    ("krevon.library_io", "LibraryIO"),                     # library_*, station_rotation, music_*, watch_progress
    ("krevon.tags_io", "TagsIO"),                           # global_tags, membership rules
    ("krevon.programming_io", "ProgrammingIO"),             # rules, overrides, tags, preemptions
    ("krevon.tag_metadata_io", "TagMetadataIO"),            # tag_metadata (reads global_tags)
    ("krevon.programming.pool_calendar_io", "PoolCalendarIO"),
    ("krevon.ppv_credit_io", "PPVCreditIO"),                # ppv_* ledgers
    ("krevon.ppv_credit_io", "GameCreditIO"),               # game_* ledgers
    ("krevon.game_rentals_io", "GameRentalsIO"),
    ("krevon.commercial_io", "CommercialIO"),               # commercial_meta, ingest_jobs
    ("krevon.transcode_io", "TranscodeIO"),
    ("krevon.housekeeping_io", "init_schema"),
    ("krevon.first_aired_io", "_init_table"),
)
_CONNECTIONS: Tuple[Tuple[str, str], ...] = (
    ("krevon.media_segments", "_conn"),         # before credits_ocr._ledger
    ("krevon.content_verify", "_conn"),
    ("krevon.subtitle_fetch", "_rejects_conn"),
    ("krevon.transcripts", "_conn"),
    ("krevon.break_judge", "_conn"),
    ("krevon.commercial_names", "_conn"),
    ("krevon.commercial_health", "_conn"),
    ("krevon.library_health", "_conn"),
    ("krevon.episode_title_match", "_mode_conn"),
    ("krevon.episode_pins", "_conn"),
    ("krevon.genre_classify", "_conn"),
    ("krevon.subtitle_sync", "_conn"),
)
_ON_A_CONNECTION: Tuple[Tuple[str, str], ...] = (
    ("krevon.credits_ocr", "_ledger"),          # a column on media_segments_scan
    ("krevon.library_health", "_decode_table"),
    ("krevon.library_retire", "_retired_table"),
    ("krevon.show_break_mode", "_ensure"),
    ("krevon.missing_episodes", "_ensure_proofs"),
    ("krevon.episode_segments", "ensure_table"),
    ("krevon.transcript_subs", "ensure_table"),
    ("krevon.subtitle_translate", "ensure_table"),
    ("krevon.incoming", "ensure_table"),
    # The last six tables that were still made on first use (release
    # review 2026-11-28). On a fresh install "first use" could be a page
    # load or a health check while the first schedule build held the
    # write lock: the CREATE waited 30 s and failed. Each now has a small
    # helper; their read paths no longer create anything.
    ("krevon.cursor_moves", "ensure_table"),            # sequence_cursor_moves
    ("krevon.episode_renumber", "ensure_tables"),       # renumber_locks, renumber_commits
    ("krevon.library_io", "ensure_health_acks"),
    ("krevon.library_io", "ensure_still_moves"),        # episode_still_moves
    ("krevon.server.api.watch_progress", "ensure_table"),   # continue_dismissed
    ("krevon.commercial_dupes", "ensure_table"),        # commercial_pairs
    ("krevon.overview_quotes", "ensure_table"),         # triggers on two tables above
)
# Nothing is left to first use: tests/test_fresh_install_schema.py fails
# when the code can create a table that a first start does not.


def _default_steps(db_path: str) -> List[Tuple[str, Callable[[], None]]]:
    def call(module: str, name: str) -> Callable[[], None]:
        def run() -> None:
            getattr(importlib.import_module(module), name)()
        return run

    def connection(module: str, name: str) -> Callable[[], None]:
        def run() -> None:
            getattr(importlib.import_module(module), name)().close()
        return run

    def on_a_connection(module: str, name: str) -> Callable[[], None]:
        def run() -> None:
            from krevon.db_util import connect_db
            conn = connect_db(db_path)
            try:
                getattr(importlib.import_module(module), name)(conn)
                conn.commit()
            finally:
                conn.close()
        return run

    steps = [(f"{m}.{n}", call(m, n)) for m, n in _CALLS]
    steps += [(f"{m}.{n}", connection(m, n)) for m, n in _CONNECTIONS]
    steps += [(f"{m}.{n}", on_a_connection(m, n)) for m, n in _ON_A_CONNECTION]
    return steps


def _configured_db_path() -> str:
    from krevon.station_manager import StationManager
    return StationManager().server_conf["db_path"]


def _backup_before_change(db_path: str) -> Optional[str]:
    from krevon.backup_manager import create_backup
    entry = create_backup(label="preUpgrade", is_auto=True, db_path=db_path)
    return getattr(entry, "filename", None) or str(entry)


def ensure_schema(*, backed_up: bool = False,
                  steps: Optional[Sequence[Tuple[str, Callable[[], None]]]] = None,
                  db_path: Optional[str] = None,
                  backup: Optional[Callable[[str], Optional[str]]] = None) -> Dict[str, Any]:
    """Bring the database's schema up to this code's, then stamp it.

    Call once at master / standalone start, after the pre-upgrade backup
    and after newer_database_error() said the database may be opened.
    ``backed_up`` says a backup was just taken. When it was not, and the
    database is stamped with an OLDER version (the schema changes between
    two builds that share a version number), one is taken here first; an
    unstamped database is not backed up for the stamp alone.

    A step that fails is logged and the rest still run: each helper also
    runs on first use, exactly as before, so a failure here is no worse
    than it was. The stamp is written last. Never raises.

    ``steps``, ``db_path`` and ``backup`` are for tests; the built-in
    steps always work on the configured database."""
    result: Dict[str, Any] = {"was": None, "now": None, "failed": [], "backup": None}
    try:
        db_path = db_path or _configured_db_path()
        found = read_version(db_path)
        result["was"] = found
        if found is not None and found > SCHEMA_VERSION:
            # The guard's job; never touch such a database from here.
            _log.warning("database is at schema version %d, newer than this code's %d: "
                         "left untouched", found, SCHEMA_VERSION)
            result["now"] = found
            return result
        if found is not None and LEGACY < found < SCHEMA_VERSION and not backed_up:
            try:
                result["backup"] = (backup or _backup_before_change)(db_path)
                _log.info("database schema %d → %d: database backed up as %s",
                          found, SCHEMA_VERSION, result["backup"])
            except Exception as e:  # noqa: BLE001
                _log.info("pre-upgrade backup skipped: %s", e)
        for name, step in (_default_steps(db_path) if steps is None else steps):
            try:
                step()
            except Exception as e:  # noqa: BLE001
                result["failed"].append(name)
                _log.warning("schema step %s failed (it runs again on first use): %s", name, e)
        was = _stamp(db_path)
        result["now"] = max(was, SCHEMA_VERSION)
        if was < SCHEMA_VERSION:
            _log.info("database schema version %d recorded (was %s)", SCHEMA_VERSION,
                      "not recorded" if was == LEGACY else was)
    except Exception as e:  # noqa: BLE001
        _log.warning("schema check at start did not finish: %s", e)
    return result


# ---------------------------------------------------------------------------
# The fingerprint (for the test that keeps the rule)
# ---------------------------------------------------------------------------

def fingerprint(db_path: str) -> str:
    """A short hash of every table, index, trigger and view in the
    database: name and definition, with SQL comments and layout taken
    out. SQLite's own objects (sqlite_sequence, automatic indexes) are
    left out. The same code gives the same value on any SQLite version:
    definitions are stored as they were written."""
    conn = _read_only(db_path)
    try:
        rows = conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY type, name").fetchall()
    finally:
        conn.close()
    digest = hashlib.sha256()
    for kind, name, table, sql in rows:
        sql = _BLOCK_COMMENT.sub(" ", sql or "")
        sql = " ".join(" ".join(line.split("--", 1)[0] for line in sql.splitlines()).split())
        digest.update(f"{kind}|{name}|{table}|{sql}\n".encode("utf-8"))
    return digest.hexdigest()[:16]


def columns(db_path: str) -> Dict[str, List[str]]:
    """Every table's columns, in order — what an older player reads by
    name or by position. tests/test_compatibility_promise.py holds the
    released list and fails when one of them is dropped, renamed or
    moved (2026-11-30: never break compatibility)."""
    conn = _read_only(db_path)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name")]
        return {t: [r[1] for r in conn.execute(f'PRAGMA table_info("{t}")')] for t in tables}
    finally:
        conn.close()


def fresh_schema(with_columns: bool = False) -> Tuple[str, Dict[str, Any]]:
    """Build an empty database in a scratch folder the way a first start
    does and return (its fingerprint, ensure_schema's result). Changes the
    working directory while it runs and relies on nothing having loaded
    the configuration yet: run it as its own process
    (``python3 -m krevon.db_schema``)."""
    import tempfile
    here = os.getcwd()
    with tempfile.TemporaryDirectory(prefix="krevon-schema-") as scratch:
        os.chdir(scratch)
        try:
            os.makedirs("runtime")
            os.makedirs("confs")
            result = ensure_schema()
            if with_columns:
                result = dict(result, columns=columns(_configured_db_path()))
            return fingerprint(_configured_db_path()), result
        finally:
            os.chdir(here)


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["--columns"]:
        import json
        print(json.dumps(fresh_schema(with_columns=True)[1]["columns"], indent=1, sort_keys=True))
        sys.exit(0)
    _print, _result = fresh_schema()
    print(f"SCHEMA_VERSION = {SCHEMA_VERSION}")
    print(f"SCHEMA_FINGERPRINT = \"{_print}\"")
    if _result["failed"]:
        print("steps that failed: " + ", ".join(_result["failed"]), file=sys.stderr)
        sys.exit(1)
