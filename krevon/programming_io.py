"""DB layer for the Programming overlay system.

Owns three tables that together let movies (and any other catalog
content) be slotted into channel schedules without copying or
symlinking into station catalogs:

  - tags                       first-class tag definitions
                               (description, color)
  - tag_assignments            many-to-many: which catalog item is
                               in which tag pool, with per-tag
                               rotation tracking
  - station_slot_overrides     "this slot on this station pulls
                               from this tag pool" — recurring or
                               one-shot

Plus a forward-compat ``override_id`` column on ``liquid_blocks``
(actually defined in liquid_io.py — kept there because it's a
column on a table this module doesn't own).

The defining design choice: Programming sits ON TOP of normal
scheduling without modifying it.

v1 scope: tags + tag_assignments are wired to API endpoints.
station_slot_overrides table is created here but its CRUD lands
in M3; the table existing in M1 means v3+ overlays can already
JOIN against it without a future migration.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Optional

from krevon.db_util import connect_db
from krevon.station_manager import StationManager

import threading as _threading

# Databases whose tables are set up in this process. The setup (five
# CREATE TABLE IF NOT EXISTS + the auto-tag cleanup DELETE, each with a
# commit) ran on EVERY construction — per block in the playlist
# generator, per cell in a preview — taking the write lock each time
# for nothing (review 2026-10-03 P8). Once per process per database.
_READY: set = set()
_READY_LOCK = _threading.Lock()


class ProgrammingIO:
    """Single-instance DB IO for the Programming overlay tables.

    Mirrors the CatalogIO / LiquidIO conventions:
      - __init__ runs idempotent CREATE TABLE IF NOT EXISTS for each
        table this module owns
      - Every public method opens its own connection via connect_db
      - SQLite UPSERT idiom used where it cleans up the API
    """

    def __init__(self):
        self.db_path = StationManager().server_conf["db_path"]
        self._l = logging.getLogger("PROGIO")
        with _READY_LOCK:
            if self.db_path in _READY:
                return
            self._init_tags_table()
            self._init_tag_assignments_table()
            self._init_station_slot_overrides_table()
            self._init_programming_rules_table()
            self._init_rule_preemptions_table()
            self._cleanup_auto_registered_library_tags()
            _READY.add(self.db_path)

    def _init_programming_rules_table(self):
        """Programming RULES (2026-09-24) — the declarative intent layer
        above slot overrides: "show X · these days · this time · in
        order". Rules COMPILE into station_slot_overrides rows (one per
        day, rule_uuid backref) + an auto-managed named_sequence for
        sequential order, via krevon.programming_rules. The scheduler
        itself only ever sees the compiled artifacts.

        days is a comma-joined set of the scheduler's canonical
        lowercase day names ("monday,...,friday"). order_mode is
        'sequential' | 'shuffle'; anchor is 'continue' | 'from_start'
        (only consulted at CREATE / explicit restart — edits never
        touch a sequence cursor)."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS programming_rules (
                    uuid             TEXT PRIMARY KEY,
                    station_name     TEXT NOT NULL,
                    source_type      TEXT NOT NULL DEFAULT 'show',
                    source_ref       TEXT NOT NULL,
                    days             TEXT NOT NULL,
                    start_time       TEXT NOT NULL,
                    duration_minutes INTEGER NOT NULL,
                    order_mode       TEXT NOT NULL DEFAULT 'sequential',
                    anchor           TEXT NOT NULL DEFAULT 'continue',
                    enabled          INTEGER DEFAULT 1,
                    active_from      DATE,
                    active_to        DATE,
                    created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    kind             TEXT NOT NULL DEFAULT 'slot',
                    end_time         TEXT,
                    converted_key    TEXT,
                    annual           INTEGER DEFAULT 0,
                    one_shot_date    DATE,
                    min_days_between_repeats INTEGER,
                    banner_image_path TEXT,
                    intro_clip_path  TEXT
                )
            """)
            # Migration for tables created before fills (2026-09-24
            # same-night): kind 'slot' = appointment (claims cells at
            # start_time), 'fill' = day-part (authors every chunk from
            # start_time to end_time).
            cursor.execute("PRAGMA table_info(programming_rules)")
            cols = {r[1] for r in cursor.fetchall()}
            if "kind" not in cols:
                cursor.execute("ALTER TABLE programming_rules "
                               "ADD COLUMN kind TEXT NOT NULL DEFAULT 'slot'")
            if "end_time" not in cols:
                cursor.execute("ALTER TABLE programming_rules "
                               "ADD COLUMN end_time TEXT")
            # converted_key: set when this rule was IMPORTED from a
            # station-conf row ("Convert to rule") — the read-parity
            # endpoint uses it to badge that conf row as converted.
            if "converted_key" not in cols:
                cursor.execute("ALTER TABLE programming_rules "
                               "ADD COLUMN converted_key TEXT")
            # Option parity with the grid editor (2026-09-24 late):
            # annual window, one-shot date (days ignored when set),
            # per-rule repeat spacing, banner/intro passthrough.
            for col, decl in (
                ("annual", "INTEGER DEFAULT 0"),
                ("one_shot_date", "DATE"),
                ("min_days_between_repeats", "INTEGER"),
                ("banner_image_path", "TEXT"),
                ("intro_clip_path", "TEXT"),
                # per-day start times for slot rules (2026-09-26):
                # JSON {"wednesday": "15:00", ...}; days absent from
                # the map use start_time. One rule, one cursor, a
                # different clock per day.
                ("day_times", "TEXT"),
                # optional nickname — two rules of the same show need
                # a human identifier (2026-09-26: "Buffy Classic Run"
                # vs "Buffy S4 Run")
                ("label", "TEXT"),
                # rerun follower: this rule replays the episode its
                # primary (rerun_of uuid) most recently aired — no
                # cursor of its own (2026-09-26)
                ("rerun_of", "TEXT"),
                # rerun depth: replay the primary's last N episodes
                # back-to-back as one stacked block (2026-09-26)
                ("rerun_count", "INTEGER"),
                # save-time answer to "this rule lands on off-air
                # hours": wake the station just for this rule
                # (2026-09-26, specificity + explicit consent)
                ("airs_when_offair", "INTEGER"),
                # a slot rule on a back-to-back station (2026-12-07):
                # "at" keeps its time to the minute (the run before it
                # stops early), "around" starts at the first break
                # between episodes after it. NULL = "at".
                ("timing", "TEXT"),
            ):
                if col not in cols:
                    cursor.execute(
                        f"ALTER TABLE programming_rules ADD COLUMN {col} {decl}")
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_programming_rules_station
                    ON programming_rules(station_name)
            """)
            connection.commit()
            cursor.close()

    _RULE_COLS = (
        "uuid, station_name, source_type, source_ref, days, start_time, "
        "duration_minutes, order_mode, anchor, enabled, active_from, "
        "active_to, created_at, updated_at, kind, end_time, converted_key, "
        "annual, one_shot_date, min_days_between_repeats, "
        "banner_image_path, intro_clip_path, day_times, label, rerun_of, "
        "rerun_count, airs_when_offair, timing"
    )

    @staticmethod
    def _rule_row_to_dict(row) -> Dict[str, Any]:
        return {
            "uuid": row[0],
            "station_name": row[1],
            "source_type": row[2],
            "source_ref": row[3],
            "days": [d for d in (row[4] or "").split(",") if d],
            "start_time": row[5],
            "duration_minutes": row[6],
            "order_mode": row[7],
            "anchor": row[8],
            "enabled": bool(row[9]),
            "active_from": row[10],
            "active_to": row[11],
            "created_at": row[12],
            "updated_at": row[13],
            "kind": row[14] or "slot",
            "end_time": row[15],
            "converted_key": row[16],
            "annual": bool(row[17]),
            "one_shot_date": row[18],
            "min_days_between_repeats": row[19],
            "banner_image_path": row[20],
            "intro_clip_path": row[21],
            "day_times": (lambda v: (__import__("json").loads(v)
                                     if v else None))(row[22]),
            "label": row[23],
            "rerun_of": row[24],
            "rerun_count": row[25] or 1,
            "airs_when_offair": bool(row[26]),
            "timing": row[27] or "at",
        }

    def list_rules(self, station_name: Optional[str] = None) -> List[Dict[str, Any]]:
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            if station_name:
                cursor.execute(
                    f"SELECT {self._RULE_COLS} FROM programming_rules "
                    f"WHERE station_name = ? ORDER BY start_time, created_at",
                    (station_name,),
                )
            else:
                cursor.execute(
                    f"SELECT {self._RULE_COLS} FROM programming_rules "
                    f"ORDER BY station_name, start_time, created_at",
                )
            rows = cursor.fetchall()
            cursor.close()
        return [self._rule_row_to_dict(r) for r in rows]

    def get_rule(self, rule_uuid: str) -> Optional[Dict[str, Any]]:
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                f"SELECT {self._RULE_COLS} FROM programming_rules WHERE uuid = ?",
                (rule_uuid,),
            )
            row = cursor.fetchone()
            cursor.close()
        return self._rule_row_to_dict(row) if row else None

    def create_rule(self, **kw) -> Dict[str, Any]:
        import uuid as _uuid
        rule_uuid = kw.get("uuid") or _uuid.uuid4().hex
        days = kw["days"]
        if isinstance(days, (list, tuple)):
            days = ",".join(days)
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """INSERT INTO programming_rules (
                    uuid, station_name, source_type, source_ref, days,
                    start_time, duration_minutes, order_mode, anchor,
                    enabled, active_from, active_to, kind, end_time,
                    converted_key, annual, one_shot_date,
                    min_days_between_repeats, banner_image_path,
                    intro_clip_path, day_times, label, rerun_of,
                    rerun_count, airs_when_offair, timing
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                          ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    rule_uuid,
                    kw["station_name"],
                    kw.get("source_type", "show"),
                    kw["source_ref"],
                    days,
                    kw["start_time"],
                    int(kw["duration_minutes"]),
                    kw.get("order_mode", "sequential"),
                    kw.get("anchor", "continue"),
                    1 if kw.get("enabled", True) else 0,
                    kw.get("active_from"),
                    kw.get("active_to"),
                    kw.get("kind", "slot"),
                    kw.get("end_time"),
                    kw.get("converted_key"),
                    1 if kw.get("annual") else 0,
                    kw.get("one_shot_date"),
                    kw.get("min_days_between_repeats"),
                    kw.get("banner_image_path"),
                    kw.get("intro_clip_path"),
                    (__import__("json").dumps(kw["day_times"])
                     if kw.get("day_times") else None),
                    kw.get("label"),
                    kw.get("rerun_of"),
                    kw.get("rerun_count"),
                    1 if kw.get("airs_when_offair") else 0,
                    kw.get("timing") if kw.get("timing") == "around" else None,
                ),
            )
            connection.commit()
            cursor.close()
        return self.get_rule(rule_uuid)

    def update_rule(self, rule_uuid: str, **kw) -> Optional[Dict[str, Any]]:
        existing = self.get_rule(rule_uuid)
        if existing is None:
            return None
        updatable = (
            "station_name", "source_type", "source_ref", "days",
            "start_time", "duration_minutes", "order_mode", "anchor",
            "enabled", "active_from", "active_to", "kind", "end_time",
            "annual", "one_shot_date", "min_days_between_repeats",
            "banner_image_path", "intro_clip_path", "day_times", "label",
            "rerun_of", "rerun_count", "airs_when_offair", "timing",
        )
        sets, vals = [], []
        for key in updatable:
            if key in kw:
                v = kw[key]
                if key == "days" and isinstance(v, (list, tuple)):
                    v = ",".join(v)
                elif key == "day_times":
                    v = (__import__("json").dumps(v) if v else None)
                elif key in ("enabled", "annual"):
                    v = 1 if v else 0
                elif key == "duration_minutes" and v is not None:
                    v = int(v)
                elif key == "timing":
                    v = "around" if v == "around" else None
                sets.append(f"{key} = ?")
                vals.append(v)
        if not sets:
            return existing
        sets.append("updated_at = CURRENT_TIMESTAMP")
        vals.append(rule_uuid)
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                f"UPDATE programming_rules SET {', '.join(sets)} WHERE uuid = ?",
                vals,
            )
            connection.commit()
            cursor.close()
        return self.get_rule(rule_uuid)

    def delete_rule(self, rule_uuid: str) -> bool:
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "DELETE FROM programming_rules WHERE uuid = ?", (rule_uuid,),
            )
            deleted = cursor.rowcount
            connection.commit()
            cursor.close()
        return deleted > 0

    # ---- rule preemptions: the per-cell claim stack (2026-09-26) ----
    # When two rules contest cells, the winner is an EXPLICIT edge the
    # user confirmed at save time — never a timestamp race. An edge
    # says "winner takes the cells it shares with loser, on these days
    # within this minute window". Removing either rule removes the
    # edge, so whatever's underneath resumes at the next rebuild.

    def _init_rule_preemptions_table(self):
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS rule_preemptions (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    station_name TEXT NOT NULL,
                    winner_uuid  TEXT NOT NULL,
                    loser_uuid   TEXT NOT NULL,
                    days         TEXT,
                    start_minute INTEGER,
                    end_minute   INTEGER,
                    created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_rule_preempt_station
                    ON rule_preemptions(station_name)
            """)
            connection.commit()
            cursor.close()

    def list_preemptions(self, station_name: str) -> List[Dict[str, Any]]:
        import json as _json
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT id, station_name, winner_uuid, loser_uuid, days, "
                "start_minute, end_minute FROM rule_preemptions "
                "WHERE station_name = ? ORDER BY id",
                (station_name,),
            )
            rows = cursor.fetchall()
            cursor.close()
        out = []
        for r in rows:
            days = None
            if r[4]:
                try:
                    days = _json.loads(r[4])
                except Exception:  # noqa: BLE001
                    days = None
            out.append({"id": r[0], "station_name": r[1],
                        "winner_uuid": r[2], "loser_uuid": r[3],
                        "days": days, "start_minute": r[5],
                        "end_minute": r[6]})
        return out

    def set_preemption(self, *, station_name: str, winner_uuid: str,
                       loser_uuid: str, days=None,
                       start_minute=None, end_minute=None) -> None:
        """Record (or re-record) who wins the contested cells between
        two rules. Any prior edge between the SAME PAIR covering the
        same days is replaced regardless of direction — the newest
        answer to the question is the answer."""
        import json as _json
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "DELETE FROM rule_preemptions WHERE station_name = ? AND "
                "((winner_uuid = ? AND loser_uuid = ?) OR "
                " (winner_uuid = ? AND loser_uuid = ?)) AND "
                "IFNULL(days, '') = IFNULL(?, '')",
                (station_name, winner_uuid, loser_uuid,
                 loser_uuid, winner_uuid,
                 _json.dumps(days) if days else None),
            )
            cursor.execute(
                "INSERT INTO rule_preemptions (station_name, winner_uuid, "
                "loser_uuid, days, start_minute, end_minute) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (station_name, winner_uuid, loser_uuid,
                 _json.dumps(days) if days else None,
                 start_minute, end_minute),
            )
            connection.commit()
            cursor.close()

    def delete_preemptions_for_rule(self, rule_uuid: str) -> int:
        """A dead rule's claims die with it — on BOTH sides of the
        edge (its wins pop; contests it was losing evaporate)."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "DELETE FROM rule_preemptions "
                "WHERE winner_uuid = ? OR loser_uuid = ?",
                (rule_uuid, rule_uuid),
            )
            n = cursor.rowcount
            connection.commit()
            cursor.close()
        return n

    def delete_overrides_for_rule(self, rule_uuid: str) -> int:
        """Remove every compiled override belonging to a rule (the
        replace-by-rule half of idempotent recompiles)."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "DELETE FROM station_slot_overrides WHERE rule_uuid = ?",
                (rule_uuid,),
            )
            n = cursor.rowcount
            connection.commit()
            cursor.close()
        return n

    def _cleanup_auto_registered_library_tags(self):
        """Remove tags that an earlier (buggy) scanner auto-registered
        from library_entries.derived_tag values. Tags exist purely for
        user-defined Overrides + Sequence pools; library-derived tags
        like 'Golden Girls' / '80s' / 'nes' belong in library_entries
        only and surface in the schedule editor via /catalogs/.

        Heuristic for "auto-registered, not user-curated":
          1. Tag name matches a distinct library_entries.derived_tag
             value (so it could plausibly have come from the scanner)
          2. description IS NULL                  (user-create form
             allows but rarely leaves description blank)
          3. color IS NULL                        (same — user-create
             usually picks one)
          4. zero tag_assignments rows reference it
             (user-curated tags have at least one assignment because
             the whole point is to compose a content pool)

        All four conditions must hold. A user who manually creates a
        bare 'Golden Girls' tag and leaves description+color blank +
        adds zero items would lose it, but they can recreate in two
        clicks. The risk of leaving auto-pollution in place forever
        is worse: the Overrides page becomes confusing and the user
        would have to manually delete the rows by hand.

        Wrapped in try/except so a missing library_entries table
        (fresh install where ProgrammingIO inits before LibraryIO)
        is a no-op rather than a crash.
        """
        try:
            with connect_db(self.db_path) as connection:
                cursor = connection.cursor()
                cursor.execute(
                    """DELETE FROM tags
                        WHERE description IS NULL
                          AND color IS NULL
                          AND name IN (
                              SELECT DISTINCT derived_tag
                                FROM library_entries
                               WHERE derived_tag IS NOT NULL
                                 AND TRIM(derived_tag) <> ''
                          )
                          AND name NOT IN (
                              SELECT DISTINCT tag_name
                                FROM tag_assignments
                          )"""
                )
                count = cursor.rowcount
                connection.commit()
                cursor.close()
                if count > 0:
                    self._l.info(
                        "Removed %d auto-registered library tag(s) from "
                        "the user Overrides table (Tags table is for "
                        "user-defined pools only)",
                        count,
                    )
        except Exception as e:  # noqa: BLE001
            self._l.debug("auto-registered tag cleanup skipped: %s", e)

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    def _init_tags_table(self):
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS tags (
                    name        TEXT PRIMARY KEY,
                    description TEXT,
                    color       TEXT,
                    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.close()
            connection.commit()

    def _init_tag_assignments_table(self):
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS tag_assignments (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_path       TEXT NOT NULL,
                    tag_name        TEXT NOT NULL
                                    REFERENCES tags(name) ON DELETE CASCADE,
                    play_count      INTEGER DEFAULT 0,
                    last_played_at  TIMESTAMP,
                    UNIQUE(item_path, tag_name)
                )
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_tag_assignments_tag
                    ON tag_assignments(tag_name)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_tag_assignments_path
                    ON tag_assignments(item_path)
            """)
            cursor.close()
            connection.commit()

    def _init_station_slot_overrides_table(self):
        """Create the slot override table.

        v1 only USES source_type='tag_pool' but the table is shaped
        to support v2 'specific_item' (premieres) and v3 'playlist'
        (movie marathons) without a future migration. label /
        banner_image_path / intro_clip_path are reserved for the v2
        editorial layer; v1 leaves them NULL.
        """
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS station_slot_overrides (
                    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
                    station_name             TEXT NOT NULL,
                    day_of_week              TEXT,
                    start_time               TEXT NOT NULL,
                    duration_minutes         INTEGER NOT NULL,
                    active_from              DATE,
                    active_to                DATE,
                    source_type              TEXT NOT NULL,
                    source_ref               TEXT NOT NULL,
                    label                    TEXT,
                    banner_image_path        TEXT,
                    intro_clip_path          TEXT,
                    min_days_between_repeats INTEGER DEFAULT 7,
                    enabled                  INTEGER DEFAULT 1,
                    annual                   INTEGER DEFAULT 0,
                    created_at               TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at               TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            # Idempotent migration: add `annual` to pre-existing tables.
            # PRAGMA table_info returns all current columns; if `annual`
            # isn't there, ALTER TABLE adds it with default 0.
            cursor.execute("PRAGMA table_info(station_slot_overrides)")
            existing_cols = {r[1] for r in cursor.fetchall()}
            if "annual" not in existing_cols:
                cursor.execute(
                    "ALTER TABLE station_slot_overrides "
                    "ADD COLUMN annual INTEGER DEFAULT 0"
                )
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_slot_overrides_station
                    ON station_slot_overrides(station_name)
            """)
            # Index supports the scheduler's "which overrides apply
            # to this date range" query
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_slot_overrides_active
                    ON station_slot_overrides(enabled, active_from, active_to)
            """)

            # ---- Phase 1.5 of KREVON_GLOBAL_TAGS rollout (2026-05-09):
            # universal UUID identity. Per the locked Phase 0 design in
            # KREVON_OVERRIDES_REDESIGN.md §4, the redesigned
            # station_slot_overrides table will use UUID as its primary
            # key. We pre-add the column NOW so existing override rows
            # acquire UUIDs ahead of the Phase 6 redesign — the Phase 6
            # migration becomes a column rename + PK swap rather than
            # a UUID-mint-on-every-row pass.
            #
            # Pure additive: existing INTEGER `id` keeps being the PK
            # for now; uuid is a sibling column. INSERT pathway uses
            # the same trigger pattern as liquid_blocks etc.
            # Programming rules (2026-09-24): overrides COMPILED from a
            # rule carry the owning rule's uuid so recompiles can
            # replace-by-rule idempotently and the generator can load
            # the rule's order/anchor at pick time.
            if "rule_uuid" not in existing_cols:
                cursor.execute(
                    "ALTER TABLE station_slot_overrides ADD COLUMN rule_uuid TEXT"
                )
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_slot_overrides_rule "
                    "ON station_slot_overrides(rule_uuid)"
                )
            # rule_kind mirrors the owning rule's kind ('slot'|'fill')
            # so the scheduler's override matchers can rank appointment
            # slots above day-part fills without a per-slot rule lookup.
            if "rule_kind" not in existing_cols:
                cursor.execute(
                    "ALTER TABLE station_slot_overrides ADD COLUMN rule_kind TEXT"
                )

            import uuid as _uuid_mod
            from krevon.db_util import make_uuid_trigger_sql as _make_uuid_trigger_sql
            if "uuid" not in existing_cols:
                cursor.execute(
                    "ALTER TABLE station_slot_overrides ADD COLUMN uuid TEXT"
                )
                cursor.execute(
                    "SELECT id FROM station_slot_overrides WHERE uuid IS NULL"
                )
                missing = [r[0] for r in cursor.fetchall()]
                for row_id in missing:
                    cursor.execute(
                        "UPDATE station_slot_overrides SET uuid = ? WHERE id = ?",
                        (str(_uuid_mod.uuid4()), row_id),
                    )
                cursor.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS "
                    "idx_station_slot_overrides_uuid "
                    "ON station_slot_overrides(uuid)"
                )
            cursor.execute(_make_uuid_trigger_sql("station_slot_overrides"))

            cursor.close()
            connection.commit()

    # ------------------------------------------------------------------
    # Tags CRUD
    # ------------------------------------------------------------------

    @staticmethod
    def _tag_row_to_dict(row) -> Dict[str, Any]:
        return {
            "name": row[0],
            "description": row[1],
            "color": row[2],
            "created_at": row[3],
            "updated_at": row[4],
        }

    def create_tag(self, name: str, description: Optional[str] = None,
                   color: Optional[str] = None) -> Dict[str, Any]:
        """Insert a new tag. Raises sqlite3.IntegrityError if name
        already exists. Caller catches and translates to HTTP 409."""
        if not name or not name.strip():
            raise ValueError("Tag name must be non-empty")
        name = name.strip()
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """INSERT INTO tags (name, description, color)
                   VALUES (?, ?, ?)""",
                (name, description, color),
            )
            connection.commit()
            cursor.close()
        return self.get_tag(name)

    def update_tag(self, name: str,
                   description: Optional[str] = None,
                   color: Optional[str] = None,
                   _patch: bool = False) -> Optional[Dict[str, Any]]:
        """Update description and/or color on an existing tag.

        ``_patch=True`` means only fields explicitly passed (non-None)
        get updated; ``_patch=False`` overwrites both fields with the
        passed values (None included). Returns the post-update row,
        or None if the tag doesn't exist.
        """
        existing = self.get_tag(name)
        if existing is None:
            return None
        new_desc = description if (_patch is False or description is not None) else existing["description"]
        new_color = color if (_patch is False or color is not None) else existing["color"]
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """UPDATE tags
                   SET description = ?, color = ?, updated_at = CURRENT_TIMESTAMP
                   WHERE name = ?""",
                (new_desc, new_color, name),
            )
            connection.commit()
            cursor.close()
        return self.get_tag(name)

    def delete_tag(self, name: str) -> bool:
        """Delete a tag. ON DELETE CASCADE on tag_assignments removes
        all assignments referencing it. Returns True if a row was
        deleted, False if it didn't exist."""
        with connect_db(self.db_path) as connection:
            # SQLite needs PRAGMA foreign_keys = ON per-connection
            # for the CASCADE on tag_assignments to actually fire.
            connection.execute("PRAGMA foreign_keys = ON")
            cursor = connection.cursor()
            cursor.execute("DELETE FROM tags WHERE name = ?", (name,))
            deleted = cursor.rowcount
            connection.commit()
            cursor.close()
            return deleted > 0

    def get_tag(self, name: str) -> Optional[Dict[str, Any]]:
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT name, description, color, created_at, updated_at "
                "FROM tags WHERE name = ?",
                (name,),
            )
            row = cursor.fetchone()
            cursor.close()
        return self._tag_row_to_dict(row) if row else None

    def list_tags(self) -> List[Dict[str, Any]]:
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT name, description, color, created_at, updated_at "
                "FROM tags ORDER BY name"
            )
            rows = cursor.fetchall()
            cursor.close()
        return [self._tag_row_to_dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Tag assignments
    # ------------------------------------------------------------------

    def assign_tag(self, item_path: str, tag_name: str) -> Dict[str, Any]:
        """Assign a tag to a catalog item. Idempotent — re-assigning
        is a no-op (preserves play_count + last_played_at). Raises
        ValueError if the tag doesn't exist."""
        if self.get_tag(tag_name) is None:
            raise ValueError(f"Tag '{tag_name}' does not exist")
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            # INSERT OR IGNORE preserves existing play_count if the
            # row already exists. Use case: removing then re-adding
            # a tag should NOT reset rotation history (debatable but
            # simpler — if we want reset semantics later, we can add
            # a flag).
            cursor.execute(
                """INSERT OR IGNORE INTO tag_assignments (item_path, tag_name)
                   VALUES (?, ?)""",
                (item_path, tag_name),
            )
            connection.commit()
            cursor.close()
        return self.get_assignment(item_path, tag_name)

    def unassign_tag(self, item_path: str, tag_name: str) -> bool:
        """Remove a tag from a catalog item. Returns True if removed,
        False if the assignment didn't exist."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "DELETE FROM tag_assignments "
                "WHERE item_path = ? AND tag_name = ?",
                (item_path, tag_name),
            )
            deleted = cursor.rowcount
            connection.commit()
            cursor.close()
            return deleted > 0

    def get_assignment(self, item_path: str,
                       tag_name: str) -> Optional[Dict[str, Any]]:
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """SELECT id, item_path, tag_name, play_count, last_played_at
                   FROM tag_assignments
                   WHERE item_path = ? AND tag_name = ?""",
                (item_path, tag_name),
            )
            row = cursor.fetchone()
            cursor.close()
        if not row:
            return None
        return {
            "id": row[0],
            "item_path": row[1],
            "tag_name": row[2],
            "play_count": row[3],
            "last_played_at": row[4],
        }

    def get_tags_for_item(self, item_path: str) -> List[Dict[str, Any]]:
        """Return list of tags assigned to a single catalog item.

        Joins onto tags so each result row includes the tag's
        description + color (UI-friendly: render chips with the right
        color without a second round trip)."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """SELECT
                       t.name, t.description, t.color,
                       a.play_count, a.last_played_at
                   FROM tag_assignments a
                   JOIN tags t ON t.name = a.tag_name
                   WHERE a.item_path = ?
                   ORDER BY t.name""",
                (item_path,),
            )
            rows = cursor.fetchall()
            cursor.close()
        return [
            {
                "name": r[0],
                "description": r[1],
                "color": r[2],
                "play_count": r[3],
                "last_played_at": r[4],
            }
            for r in rows
        ]

    def get_items_for_tag(self, tag_name: str) -> List[Dict[str, Any]]:
        """Return all catalog item paths assigned to a tag, with their
        per-tag play tracking. Used by the picker (M2) for slot fills
        and by the UI for "what's in this tag" views."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """SELECT item_path, play_count, last_played_at
                   FROM tag_assignments
                   WHERE tag_name = ?
                   ORDER BY play_count ASC, item_path""",
                (tag_name,),
            )
            rows = cursor.fetchall()
            cursor.close()
        return [
            {
                "item_path": r[0],
                "play_count": r[1],
                "last_played_at": r[2],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Slot overrides — CRUD
    # ------------------------------------------------------------------

    @staticmethod
    def _override_row_to_dict(row) -> Dict[str, Any]:
        return {
            "id": row[0],
            "station_name": row[1],
            "day_of_week": row[2],
            "start_time": row[3],
            "duration_minutes": row[4],
            "active_from": row[5],
            "active_to": row[6],
            "source_type": row[7],
            "source_ref": row[8],
            "label": row[9],
            "banner_image_path": row[10],
            "intro_clip_path": row[11],
            "min_days_between_repeats": row[12],
            "enabled": bool(row[13]),
            "annual": bool(row[14]),
            "created_at": row[15],
            "updated_at": row[16],
            # Appended 2026-09-24 (programming rules): non-NULL when this
            # override was COMPILED from a programming_rules row. Kept at
            # the END of _OVERRIDE_COLS so earlier indices never shift.
            "rule_uuid": row[17],
            "rule_kind": row[18],
        }

    _OVERRIDE_COLS = (
        "id, station_name, day_of_week, start_time, duration_minutes, "
        "active_from, active_to, source_type, source_ref, label, "
        "banner_image_path, intro_clip_path, min_days_between_repeats, "
        "enabled, annual, created_at, updated_at, rule_uuid, rule_kind"
    )

    def create_override(self, **kw) -> Dict[str, Any]:
        """Insert a new station_slot_override.

        Required fields: station_name, start_time, duration_minutes,
                         source_type, source_ref
        Optional: day_of_week, active_from, active_to, label,
                  banner_image_path, intro_clip_path,
                  min_days_between_repeats (default 7), enabled (default 1)
        Returns the inserted row as dict.
        """
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """INSERT INTO station_slot_overrides (
                    station_name, day_of_week, start_time, duration_minutes,
                    active_from, active_to, source_type, source_ref,
                    label, banner_image_path, intro_clip_path,
                    min_days_between_repeats, enabled, annual, rule_uuid,
                    rule_kind
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    kw["station_name"],
                    kw.get("day_of_week"),
                    kw["start_time"],
                    int(kw["duration_minutes"]),
                    kw.get("active_from"),
                    kw.get("active_to"),
                    kw["source_type"],
                    kw["source_ref"],
                    kw.get("label"),
                    kw.get("banner_image_path"),
                    kw.get("intro_clip_path"),
                    int(kw.get("min_days_between_repeats", 7)),
                    1 if kw.get("enabled", True) else 0,
                    1 if kw.get("annual", False) else 0,
                    kw.get("rule_uuid"),
                    kw.get("rule_kind"),
                ),
            )
            new_id = cursor.lastrowid
            connection.commit()
            cursor.close()
        return self.get_override(new_id)

    def update_override(self, override_id: int, **kw) -> Optional[Dict[str, Any]]:
        """Patch any subset of fields on an existing override.
        Returns the updated row or None if id doesn't exist."""
        existing = self.get_override(override_id)
        if existing is None:
            return None
        # Only update fields explicitly passed (not in kw == leave alone)
        updatable = (
            "station_name", "day_of_week", "start_time", "duration_minutes",
            "active_from", "active_to", "source_type", "source_ref",
            "label", "banner_image_path", "intro_clip_path",
            "min_days_between_repeats", "enabled", "annual",
        )
        sets = []
        vals = []
        for key in updatable:
            if key in kw:
                sets.append(f"{key} = ?")
                v = kw[key]
                if key in ("enabled", "annual"):
                    v = 1 if v else 0
                elif key in ("duration_minutes", "min_days_between_repeats") and v is not None:
                    v = int(v)
                vals.append(v)
        if not sets:
            return existing
        sets.append("updated_at = CURRENT_TIMESTAMP")
        vals.append(override_id)
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                f"UPDATE station_slot_overrides SET {', '.join(sets)} "
                f"WHERE id = ?",
                vals,
            )
            connection.commit()
            cursor.close()
        return self.get_override(override_id)

    def delete_override(self, override_id: int) -> bool:
        """Delete an override. Returns True if a row was removed.

        Does NOT cascade-delete the liquid_blocks that reference this
        override id — those rows keep override_id set as historical
        provenance even after the override that produced them is
        gone. The credit-agent's lookup for override_id->source_ref
        gracefully handles "override no longer exists" (logs debug,
        skips tag bump)."""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "DELETE FROM station_slot_overrides WHERE id = ?",
                (override_id,),
            )
            deleted = cursor.rowcount
            connection.commit()
            cursor.close()
            return deleted > 0

    def get_override(self, override_id: int) -> Optional[Dict[str, Any]]:
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                f"SELECT {self._OVERRIDE_COLS} FROM station_slot_overrides "
                f"WHERE id = ?",
                (override_id,),
            )
            row = cursor.fetchone()
            cursor.close()
        return self._override_row_to_dict(row) if row else None

    def list_overrides(self, station_name: Optional[str] = None,
                       enabled_only: bool = False) -> List[Dict[str, Any]]:
        """List all slot overrides, optionally filtered by station and/or
        enabled-only. Sorted by station then start_time."""
        clauses = []
        vals = []
        if station_name is not None:
            clauses.append("station_name = ?")
            vals.append(station_name)
        if enabled_only:
            clauses.append("enabled = 1")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                f"SELECT {self._OVERRIDE_COLS} FROM station_slot_overrides"
                f"{where} ORDER BY station_name, start_time, id",
                vals,
            )
            rows = cursor.fetchall()
            cursor.close()
        return [self._override_row_to_dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Slot overrides — query helpers used by scheduler
    # ------------------------------------------------------------------

    _DOW_NAMES = ("monday", "tuesday", "wednesday", "thursday",
                  "friday", "saturday", "sunday")

    def list_enabled_overrides(self, station_name: str) -> List[Dict[str, Any]]:
        """Return every enabled override for a station — no per-slot
        date/dow/HH:MM filtering. The scheduler uses this to pre-load
        overrides ONCE per generation pass and match in-memory; that
        replaces ~1000 per-slot connection-opens + queries with a
        single fetch + Python list scans (microseconds vs. tens of ms).
        See _match_override_in_memory in scheduler_v2/generator.py for
        the filter logic that mirrors find_overrides_starting_at's SQL.
        """
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """SELECT id, station_name, day_of_week, start_time,
                          duration_minutes, active_from, active_to,
                          source_type, source_ref, label, banner_image_path,
                          intro_clip_path, min_days_between_repeats, enabled,
                          annual, rule_uuid, rule_kind
                   FROM station_slot_overrides
                   WHERE station_name = ? AND enabled = 1
                   ORDER BY start_time, id""",
                (station_name,),
            )
            rows = cursor.fetchall()
            cursor.close()
        out = []
        for r in rows:
            out.append({
                "id": r[0], "station_name": r[1], "day_of_week": r[2],
                "start_time": r[3], "duration_minutes": r[4],
                "active_from": r[5], "active_to": r[6],
                "source_type": r[7], "source_ref": r[8],
                "label": r[9], "banner_image_path": r[10],
                "intro_clip_path": r[11],
                "min_days_between_repeats": r[12], "enabled": r[13],
                "annual": bool(r[14]), "rule_uuid": r[15],
                "rule_kind": r[16],
            })
        return out

    def find_overrides_starting_at(self, station_name: str,
                                   when: datetime,
                                   tolerance_minutes: int = 0) -> List[Dict[str, Any]]:
        """Return any enabled slot overrides whose declared start time
        matches ``when`` (HH:MM) on the right day-of-week / one-shot
        date. Used by the scheduler to decide whether to swap in an
        override block at this iteration. Usually returns 0 or 1
        (overlap is prevented by UI validation; if multiple overrides
        somehow match, scheduler picks the one with the lowest id =
        oldest = least-recently-changed).

        ``tolerance_minutes`` (default 0 = strict equality) widens the
        match to ``[when, when + tolerance)``. The scheduler uses a
        non-zero tolerance to catch overrides whose declared start
        falls between catalog-iteration ticks (e.g. a station with
        30-min increments where the existing schedule landed on
        ``:03:37`` instead of ``:00`` — without tolerance the override
        hook would never fire on a current_mark equal to the override
        start). Returned rows are sorted by start_time ascending then
        id, so the closest override comes first."""
        date_iso = when.date().isoformat()
        dow_str = self._DOW_NAMES[when.weekday()]
        if tolerance_minutes <= 0:
            time_match_clause = "AND start_time = ?"
            time_params: tuple = (when.strftime("%H:%M"),)
        else:
            # Build inclusive [when, when + tolerance) HH:MM range.
            # Note: this is a string compare on HH:MM, valid because
            # ISO time strings sort lexicographically the same as
            # chronologically. Wrapping past midnight is intentionally
            # not supported (slot overrides crossing midnight are a
            # v2+ concern; v1 documents that overrides should be set
            # within the same calendar day's local time).
            from datetime import timedelta as _td
            lower = when.strftime("%H:%M")
            upper_dt = when + _td(minutes=tolerance_minutes)
            # If tolerance pushes past midnight, cap at 23:59 to avoid
            # accidentally wrapping. Caller can iterate to next day
            # explicitly if they want cross-midnight matching.
            if upper_dt.date() != when.date():
                upper = "23:59"
            else:
                upper = upper_dt.strftime("%H:%M")
            time_match_clause = "AND start_time >= ? AND start_time < ?"
            time_params = (lower, upper)
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            # Match conditions:
            #  - enabled
            #  - start_time matches HH:MM exactly
            #  - either annual=1 (year-agnostic, post-filter MM-DD)
            #    OR active_from/active_to bracket today (or are NULL = forever)
            #  - day_of_week is NULL (daily/one-shot/annual-daily) or matches today's name
            cursor.execute(
                f"""SELECT id, station_name, day_of_week, start_time,
                          duration_minutes, active_from, active_to,
                          source_type, source_ref, label, banner_image_path,
                          intro_clip_path, min_days_between_repeats, enabled,
                          annual, rule_uuid, rule_kind
                   FROM station_slot_overrides
                   WHERE station_name = ?
                     AND enabled = 1
                     {time_match_clause}
                     AND (
                         annual = 1
                         OR (
                             (active_from IS NULL OR active_from <= ?)
                             AND (active_to   IS NULL OR active_to   >= ?)
                         )
                     )
                     AND (day_of_week IS NULL OR day_of_week = ?)
                   ORDER BY CASE WHEN rule_kind = 'fill' THEN 1 ELSE 0 END,
                            start_time, id""",
                (station_name, *time_params, date_iso, date_iso, dow_str),
            )
            rows = cursor.fetchall()
            cursor.close()
        # Post-filter annual rows by MM-DD to handle year-wrap (e.g.
        # Dec 15 → Jan 5). SQL's bracket check on full ISO dates can't
        # express that cleanly so we do it in Python.
        today_md = when.strftime("%m-%d")
        out = []
        for r in rows:
            is_annual = bool(r[14])
            if is_annual:
                af, at = r[5], r[6]
                if not af or not at:
                    # An annual row needs both endpoints to be meaningful.
                    continue
                from_md = af[5:10] if len(af) >= 10 else af
                to_md   = at[5:10] if len(at) >= 10 else at
                if from_md <= to_md:
                    in_range = (from_md <= today_md <= to_md)
                else:
                    # Wraps year boundary
                    in_range = (today_md >= from_md or today_md <= to_md)
                if not in_range:
                    continue
            out.append({
                "id": r[0], "station_name": r[1], "day_of_week": r[2],
                "start_time": r[3], "duration_minutes": r[4],
                "active_from": r[5], "active_to": r[6],
                "source_type": r[7], "source_ref": r[8],
                "label": r[9], "banner_image_path": r[10],
                "intro_clip_path": r[11],
                "min_days_between_repeats": r[12], "enabled": r[13],
                "annual": is_annual, "rule_uuid": r[15],
                "rule_kind": r[16],
            })
        return out

    def get_assignment_by_path_and_tag(self, item_path: str,
                                       tag_name: str) -> Optional[Dict[str, Any]]:
        """Same as get_assignment but a more grep-friendly name for
        the scheduler-side caller. Used by the air-time credit
        agent's tag-bump path."""
        return self.get_assignment(item_path, tag_name)

    def bump_play_count(self, item_path: str, tag_name: str,
                        when: Optional[datetime] = None) -> bool:
        """Increment the per-tag play_count for an assignment and
        update last_played_at. Used by the air-time credit agent
        when an override-derived block airs (M2 wires this up; M1
        ships the helper). Returns True if a row was updated."""
        if when is None:
            when = datetime.now()
        with connect_db(self.db_path) as connection:
            cursor = connection.cursor()
            cursor.execute(
                """UPDATE tag_assignments
                   SET play_count = play_count + 1,
                       last_played_at = ?
                   WHERE item_path = ? AND tag_name = ?""",
                (when, item_path, tag_name),
            )
            updated = cursor.rowcount
            connection.commit()
            cursor.close()
            return updated > 0
