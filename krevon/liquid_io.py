"""The liquid_blocks table: every channel's schedule, one row per slot.

A row keeps what a TV needs to play the slot without asking anything
else: the block's kind (LiquidBlock / LiquidOffAirBlock /
LiquidLoopBlock), its times, title and break settings, the database ids
of its content (content_json: one id, or a list) and the finished plan
(plan_json: the BlockPlanEntry list a player walks). Schedules are
written once and played for days, and players sync a copy of this
database, so the row format never changes under existing rows: new
columns are only ever added, with defaults that mean "as before"."""
import datetime
import json
import logging
import uuid

from krevon.block_plan import BlockPlanEntry
from krevon.catalog_api import CatalogAPI
from krevon.db_util import connect_db
from krevon.liquid_blocks import LiquidBlock, LiquidLoopBlock, LiquidOffAirBlock
from krevon.station_manager import StationManager
from krevon.title_parser import TitleParser

# The uuid trigger lives in db_util (it has no app imports, so modules
# that only need the SQL needn't load the plan code); still importable
# from here for older callers.
from krevon.db_util import make_uuid_trigger_sql as _make_uuid_trigger_sql  # noqa: F401

_log = logging.getLogger("LIQIO")
_migration_log = logging.getLogger("Krevon.liquid_io")

# The table as a first start creates it. Every column after plan_json
# was added later; _add_missing_columns brings older databases level.
_BLOCK_COLUMNS = (
    "id INTEGER PRIMARY KEY AUTOINCREMENT",
    "station TEXT NOT NULL",
    "liquid_type TEXT NOT NULL",
    "start_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
    "end_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
    "break_strategy TEXT NOT NULL",
    "title TEXT NOT NULL",
    "sequence_key TEXT",
    "break_info TEXT",
    "content_json TEXT NOT NULL",
    "plan_json TEXT NOT NULL",
    "count_credited INTEGER DEFAULT 0",
)

# Columns added after the first release, in the order they arrived.
#   count_credited  1 once the air-time agent has counted the block's
#                   plays (2026-04-21; before that, generation counted).
#   override_id     the programming override that picked the content,
#                   NULL for ordinary scheduling (2026-04-22).
#   block_kind, slot_count, decision_id, last_modified_at
#                   the V2 scheduler's bookkeeping (2026-05-06): NULL on
#                   rows it never wrote, which readers treat as a plain
#                   content block.
_LATER_COLUMNS = (
    ("count_credited", "INTEGER DEFAULT 0"),
    ("override_id", "INTEGER"),
    ("block_kind", "TEXT"),
    ("slot_count", "INTEGER"),
    ("decision_id", "INTEGER"),
    ("last_modified_at", "TIMESTAMP"),
)

# The V2 scheduler's audit log: one row per scheduling decision worth
# explaining later; liquid_blocks.decision_id points at the main one.
_DECISIONS_TABLE = """CREATE TABLE IF NOT EXISTS schedule_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station TEXT NOT NULL,
    slot_start TIMESTAMP NOT NULL,
    decision_kind TEXT NOT NULL,
    rationale TEXT,
    details_json TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)"""

# Which episode each sequence slot held when a schedule was reset
# (LiquidManager.reset_schedule writes it just before the delete). The
# next regenerate or Add Time reads it back, so Reset then Add Time
# reproduces the same episodes instead of drifting one ahead wherever
# the cursor moved since the last build; the regen deletes what it used.
_SHADOW_TABLE = """CREATE TABLE IF NOT EXISTS liquid_blocks_shadow (
    station TEXT NOT NULL,
    start_time TIMESTAMP NOT NULL,
    sequence_name TEXT NOT NULL,
    tag_path TEXT NOT NULL,
    feature_realpath TEXT NOT NULL,
    captured_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (station, start_time, sequence_name, tag_path)
)"""

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_decisions_station_slot ON schedule_decisions(station, slot_start)",
    "CREATE INDEX IF NOT EXISTS idx_decisions_kind ON schedule_decisions(decision_kind)",
    "CREATE INDEX IF NOT EXISTS idx_shadow_station_time ON liquid_blocks_shadow(station, start_time)",
    "CREATE INDEX IF NOT EXISTS idx_liquid_blocks_station ON liquid_blocks(station)",
    "CREATE INDEX IF NOT EXISTS idx_liquid_blocks_station_time ON liquid_blocks(station, start_time, end_time)",
    # The air-time credit agent's question: uncredited blocks already begun.
    "CREATE INDEX IF NOT EXISTS idx_liquid_blocks_credit ON liquid_blocks(count_credited, start_time)",
)

# What a row's liquid_type names, and the class that plays it.
_BLOCK_KINDS = {
    "LiquidBlock": LiquidBlock,
    "LiquidOffAirBlock": LiquidOffAirBlock,
    "LiquidLoopBlock": LiquidLoopBlock,
}

# The columns a block is rebuilt from, in this order.
_READ = ("SELECT station, liquid_type, start_time, end_time, break_strategy, title, "
         "sequence_key, break_info, content_json, plan_json FROM liquid_blocks ")

# Writing a slot that already has a row updates that row, so its id and
# uuid stay the same across a rebuild (a delete-and-insert would mint a
# new uuid and break anything pointing at it). The V2 bookkeeping is
# cleared: a V1 rewrite of a slot V2 once wrote is no longer a stack and
# no longer that decision. count_credited is left alone: it is only 1 on
# a slot that already aired, and clearing it would count content that
# never played; future slots are 0 anyway.
_UPSERT = """INSERT INTO liquid_blocks
       (station, liquid_type, start_time, end_time,
        break_strategy, title, sequence_key, break_info,
        content_json, plan_json, override_id)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
       ON CONFLICT(station, start_time) DO UPDATE SET
           liquid_type      = excluded.liquid_type,
           end_time         = excluded.end_time,
           break_strategy   = excluded.break_strategy,
           title            = excluded.title,
           sequence_key     = excluded.sequence_key,
           break_info       = excluded.break_info,
           content_json     = excluded.content_json,
           plan_json        = excluded.plan_json,
           override_id      = excluded.override_id,
           block_kind       = NULL,
           slot_count       = NULL,
           decision_id      = NULL,
           last_modified_at = CURRENT_TIMESTAMP"""


def _column_names(cursor, table):
    cursor.execute(f"PRAGMA table_info({table})")
    return {row[1] for row in cursor.fetchall()}


def _add_missing_columns(cursor):
    present = _column_names(cursor, "liquid_blocks")
    for name, kind in _LATER_COLUMNS:
        if name in present:
            continue
        _log.info("Adding %s column to liquid_blocks table", name)
        cursor.execute(f"ALTER TABLE liquid_blocks ADD COLUMN {name} {kind}")
        if name == "count_credited":
            # Blocks that already aired were counted when they were
            # generated; mark them so the credit agent doesn't count
            # them twice. Python's local now, because start/end times
            # are stored as local labels (SQLite's now is UTC).
            cursor.execute("UPDATE liquid_blocks SET count_credited = 1 WHERE end_time <= ?",
                           (datetime.datetime.now(),))
            _log.info("Marked %d already-aired blocks as count_credited (one-shot migration)",
                      cursor.rowcount)


def _one_row_per_slot(cursor):
    """Each (station, start_time) once, enforced by a UNIQUE index (the
    write above relies on it). Before 2026-04-23 nothing enforced it, and
    the post-scan repair kept adding copies of repaired rows; the newest
    copy of a slot is the one kept. Runs once: after that the index
    exists and the scan is skipped. A failure is logged and retried at
    the next start."""
    try:
        done = cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' "
            "AND name='idx_liquid_blocks_station_time_uniq'").fetchone()
        if done:
            return
        cursor.execute("DELETE FROM liquid_blocks WHERE id NOT IN "
                       "(SELECT MAX(id) FROM liquid_blocks GROUP BY station, start_time)")
        if cursor.rowcount:
            _migration_log.warning(
                "Migration: removed %d duplicate liquid_blocks rows "
                "(same station+start_time as a newer row). Run-once.", cursor.rowcount)
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_liquid_blocks_station_time_uniq "
                       "ON liquid_blocks(station, start_time)")
    except Exception as e:  # noqa: BLE001 — never stop a start over this
        _migration_log.warning(
            "liquid_blocks dedupe/UNIQUE migration failed (will retry next startup): %s", e)


def _stamp_uuids(cursor, table):
    """Every row a stable uuid next to its integer id (2026-05-09): old
    rows get one now, new rows from the trigger, whoever inserts them."""
    if "uuid" not in _column_names(cursor, table):
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN uuid TEXT")
        cursor.execute(f"SELECT id FROM {table} WHERE uuid IS NULL")
        missing = [row[0] for row in cursor.fetchall()]
        cursor.executemany(f"UPDATE {table} SET uuid = ? WHERE id = ?",
                           [(str(uuid.uuid4()), row_id) for row_id in missing])
        if missing:
            _log.info("%s uuid backfill: stamped %d row(s)", table, len(missing))
        cursor.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_uuid ON {table}(uuid)")
    cursor.execute(_make_uuid_trigger_sql(table))


def _content_json(block):
    """The database id(s) of what the block plays, as stored."""
    if block.content and not isinstance(block.content, list):
        return json.dumps(block.content.dbid)
    if block.content:
        return json.dumps([entry.dbid for entry in block.content])
    return None


def _row_values(station_name, block):
    return (
        station_name,
        type(block).__name__,
        block.start_time,
        block.end_time,
        block.break_strategy,
        block.title,
        json.dumps(block.sequence_key) if block.sequence_key else None,
        json.dumps(block.break_info) if block.break_info else None,
        _content_json(block),
        json.dumps([entry.toJSON() for entry in block.plan]),
        # Set by the programming-override pass on the blocks it picked.
        getattr(block, "_override_id", None),
    )


def _parsed(text, empty=None):
    return json.loads(text) if text else empty


def _plan_entry(saved):
    return BlockPlanEntry(saved["path"], saved["skip"], saved["duration"], saved["is_stream"],
                          saved.get("content_type", "feature"), saved.get("media_type", "video"),
                          saved.get("credits_at"))


def _entries_for(rows, station_name):
    """The catalog entries every row's content_json names, fetched in
    one go. Scoped to the station: a library station's ids and the old
    catalog's ids overlap, so an unscoped lookup could give one
    channel's block another channel's show."""
    wanted = set()
    for row in rows:
        ids = _parsed(row[8])
        if ids:
            if isinstance(ids, list):
                wanted.update(ids)
            else:
                wanted.add(ids)
    if not wanted:
        return {}
    return CatalogAPI.get_entries_by_ids(list(wanted), station_name=station_name)


def _blocks_from_rows(rows, station_name):
    entries = _entries_for(rows, station_name)
    conf = StationManager().server_conf
    # Titles are tidied for display ("the_office_s01e02" -> "The Office")
    # unless the server is told not to.
    tidy = (conf.get("title_patterns", []),) if conf.get("normalize_titles", True) else None
    return [_block_from_row(row, entries, tidy) for row in rows]


def _block_from_row(row, entries, tidy):
    (_station, kind, start, end, strategy, title,
     sequence_key, break_info, content_ids, plan) = row
    ids = _parsed(content_ids)
    content = None
    if ids:
        if isinstance(ids, list):
            # An id the catalog no longer has is left out.
            content = [entries[int(i)] for i in ids if entries.get(int(i))]
        else:
            content = entries.get(int(ids))
    if tidy is not None:
        title = TitleParser.parse_title(title, tidy[0])
    make = _BLOCK_KINDS.get(kind)
    if make is None:
        raise ValueError(f"Unknown liquid type: {kind}")
    block = make(content, datetime.datetime.fromisoformat(start),
                 datetime.datetime.fromisoformat(end), title, strategy, _parsed(break_info))
    # Which class it was, for the portal: only a plain block is editable.
    block.liquid_type = kind
    block.sequence_key = _parsed(sequence_key)
    block.plan = [_plan_entry(saved) for saved in _parsed(plan, [])]
    return block


class LiquidIO:
    """Reads and writes the liquid_blocks table (and creates or upgrades
    it, plus the schedule tables that sit beside it)."""

    # The schema is checked once per database per process: LiquidIO()
    # is made all over the server (every schedule request), and each
    # check opens a connection and runs a dozen statements.
    _schema_ready_for: set = set()

    def __init__(self):
        self.db_path = StationManager().server_conf["db_path"]
        if self.db_path not in LiquidIO._schema_ready_for:
            self._prepare_tables()
            LiquidIO._schema_ready_for.add(self.db_path)

    def _prepare_tables(self):
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute("CREATE TABLE IF NOT EXISTS liquid_blocks (\n    "
                           + ",\n    ".join(_BLOCK_COLUMNS) + "\n)")
            _add_missing_columns(cursor)
            cursor.execute(_DECISIONS_TABLE)
            cursor.execute(_SHADOW_TABLE)
            for statement in _INDEXES:
                cursor.execute(statement)
            _one_row_per_slot(cursor)
            for table in ("liquid_blocks", "schedule_decisions"):
                _stamp_uuids(cursor, table)
            cursor.close()
            connection.commit()

    def _select(self, where, params):
        with connect_db(self.db_path) as connection:
            return connection.execute(_READ + where, params).fetchall()

    def _change(self, statement, params):
        with connect_db(self.db_path) as connection:
            changed = connection.execute(statement, params).rowcount
            connection.commit()
            return changed

    def get_liquid_blocks(self, station_name: str) -> list[LiquidBlock]:
        """Every block of one station, earliest first."""
        rows = self._select("WHERE station = ? ORDER BY start_time", (station_name,))
        return _blocks_from_rows(rows, station_name)

    def query_liquid_blocks(self, station_name: str, start: str, end: str) -> list[LiquidBlock]:
        """The station's blocks that overlap [start, end)."""
        rows = self._select("WHERE station = ? AND start_time < ? AND end_time > ? ORDER BY start_time",
                            (station_name, end, start))
        return _blocks_from_rows(rows, station_name)

    def search_liquid_blocks(self, station_name: str, query: str) -> list[LiquidBlock]:
        """The station's blocks whose title contains `query`."""
        rows = self._select("WHERE station = ? AND title LIKE ? ORDER BY start_time",
                            (station_name, f"%{query}%"))
        return _blocks_from_rows(rows, station_name)

    def search_all_liquid_blocks(self, query: str) -> dict:
        """{station: [blocks]} for every block whose title contains
        `query`. Entries are looked up per station (see _entries_for)."""
        rows = self._select("WHERE title LIKE ? ORDER BY station, start_time", (f"%{query}%",))
        by_station: dict = {}
        for row in rows:
            by_station.setdefault(row[0], []).append(row)
        return {station: _blocks_from_rows(station_rows, station)
                for station, station_rows in by_station.items()}

    def put_liquid_blocks(self, station_name: str, liquid_blocks: list[LiquidBlock]):
        """Write the blocks, each over any row already in its slot."""
        with connect_db(self.db_path) as connection:
            connection.executemany(_UPSERT, (_row_values(station_name, b) for b in liquid_blocks))
            connection.commit()

    def get_uncredited_past_blocks(self, now: datetime.datetime,
                                   station_name: str = None) -> list[dict]:
        """The blocks that finished airing by `now` and whose plays the
        air-time credit agent (krevon/airtime_credit_agent.py) hasn't
        counted yet, earliest first, as plain dicts: the agent only needs
        the ids and the stored JSON, not rebuilt blocks.

        ``station_name`` limits it to one station: the contract harness
        fast-forwards time on its own test station without advancing
        every other station's counts and sequences."""
        sql = ("SELECT id, station, content_json, plan_json, start_time, override_id, "
               "sequence_key FROM liquid_blocks WHERE count_credited = 0 AND end_time <= ?")
        params = [now]
        if station_name is not None:
            sql += " AND station = ?"
            params.append(station_name)
        with connect_db(self.db_path) as connection:
            rows = connection.execute(sql + " ORDER BY start_time", params).fetchall()
        keys = ("id", "station", "content_json", "plan_json", "start_time",
                "override_id", "sequence_key")
        return [dict(zip(keys, row)) for row in rows]

    def mark_blocks_credited(self, block_ids: list[int]) -> int:
        """Mark blocks counted; returns how many rows matched. Marking a
        block twice is harmless. Done in chunks: a backlog after a long
        downtime could pass more ids than SQLite takes in one IN (...)."""
        if not block_ids:
            return 0
        chunk = 500
        marked = 0
        with connect_db(self.db_path) as connection:
            for at in range(0, len(block_ids), chunk):
                part = block_ids[at:at + chunk]
                marked += connection.execute(
                    "UPDATE liquid_blocks SET count_credited = 1 "
                    f"WHERE id IN ({','.join('?' * len(part))})", part).rowcount
            connection.commit()
        return marked

    def delete_liquid_blocks(self, station_name: str):
        """Every block of one station."""
        self._change("DELETE FROM liquid_blocks WHERE station = ?", (station_name,))

    def delete_liquid_blocks_in_range(self, station_name: str, start_time, end_time) -> int:
        """The blocks starting in [start_time, end_time) — a date-range
        rebuild clears its window first. Returns how many went."""
        return self._change(
            "DELETE FROM liquid_blocks WHERE station = ? AND start_time >= ? AND start_time < ?",
            (station_name, start_time, end_time))

    def delete_liquid_block_at(self, station_name: str, start_time, end_time) -> int:
        """The one block with exactly these times. Returns how many went."""
        return self._change(
            "DELETE FROM liquid_blocks WHERE station = ? AND start_time = ? AND end_time = ?",
            (station_name, start_time, end_time))
