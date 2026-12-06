"""Tag metadata IO — per-tag `normal_duration_minutes`.

Phase 8 data layer for Scheduler V2. The V2 generator (Phase 10) needs
to know what duration the operator EXPECTS each tag to be. Without it,
V2 can't tell normal placement from "this week's special-episode
overrun." See KREVON_TAG_METADATA.md for the canonical spec.

Single namespace: a tag string can come from either source —
`library_entries.derived_tag` (folder-derived per-show tags like
`Miami_Vice`, `Ab_Fab`) or genre names from `confs/genres.json`
(operator pool tags like `cartoons`, `drama`). Both write to and read
from THIS table; V2 (Phase 10) looks up by tag string from one place.

Phase 8 design choices (locked 2026-05-06):
- No bootstrap / auto-derive. Operator enters values manually via the
  show detail page and the genres page. Phase 10 will refuse to
  schedule tags that are missing this field — a forcing function.
- No `auto_derived` column. Every row is operator-set.
- Allowed tier values: 15, 30, 60, 120, 180, 240. Nothing in the
  60-120 gap (intentional — TV doesn't have those slot lengths).
  Values outside the tier list are accepted at write time and
  snapped on read by the V2 picker (Phase 10 concern, not here).
- No "default 60 min" fallback. Missing row means missing data, full
  stop. UI surfaces "— not set —" so operators know what's left.
"""

from __future__ import annotations

import logging
from typing import Optional

from krevon.db_util import connect_db
from krevon.station_manager import StationManager


_log = logging.getLogger("Krevon.tag_metadata_io")


# Allowed tier values. Phase 11 (§17) shrunk the set: 15-min was
# removed when cell-keyed authoring locked the schedule_increment
# at 30 min everywhere. Every tier must be a multiple of 30 so
# continuation-chain math stays exact.
#
# Historical: Phase 8 accepted (15, 30, 60, 120, 180, 240). 15-min
# was supported only because V1's day_block list-shape allowed
# 4×15-min hour expansion. With cell-keyed authoring (§17) that
# expansion is gone; 15-min metadata can no longer fit any cell.
#
# As of 2026-05-06 zero prod tags use 15-min, so this is a
# zero-data-impact change.
ALLOWED_TIERS = (30, 60, 120, 180, 240)


class TagMetadataIO:
    """CRUD for the `tag_metadata` table. No business logic.

    Construct on demand — opens the DB at call time per operation,
    matching the pattern of other IO modules (SequenceIO, LibraryIO).
    """

    def __init__(self) -> None:
        self.db_path = StationManager().server_conf["db_path"]
        self._init_table()

    def _init_table(self) -> None:
        """Idempotent CREATE TABLE. Safe to call on every instantiation.

        Phase 3.5 (2026-05-10): adds a denormalised `tag_id` UUID
        column alongside the legacy name PK. The PK stays on `tag`
        for back-compat through the dual-read transition; once every
        call site routes through tag_resolver and the day_block
        rewrite has shipped (Phase 3c), the PK can flip to tag_id.
        """
        import sqlite3
        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS tag_metadata (
                    tag                       TEXT PRIMARY KEY,
                    normal_duration_minutes   INTEGER NOT NULL,
                    notes                     TEXT,
                    created_at                TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at                TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            # Phase 3.5: add tag_id column on existing installs
            # (idempotent — sqlite raises if already added).
            try:
                cur.execute(
                    "ALTER TABLE tag_metadata ADD COLUMN tag_id TEXT"
                )
            except sqlite3.OperationalError as e:
                if "duplicate column name" not in str(e).lower():
                    raise
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_tag_metadata_tag "
                "ON tag_metadata(tag)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_tag_metadata_tag_id "
                "ON tag_metadata(tag_id) WHERE tag_id IS NOT NULL"
            )
            cur.close()
            connection.commit()
        # Phase 3.5 backfill: copy global_tags.id into tag_metadata.tag_id
        # for any row whose `tag` matches a known global_tag's name.
        # Cheap, idempotent, runs every instantiation. Skipped silently
        # when global_tags doesn't exist yet (pre-Phase-2 DBs).
        try:
            self._backfill_tag_ids()
        except Exception as e:  # noqa: BLE001
            _log.debug("tag_metadata: tag_id backfill skipped (%s)", e)

    def _backfill_tag_ids(self) -> None:
        """Populate `tag_metadata.tag_id` from `global_tags.id` where
        the names match. No-op when every row already has a tag_id."""
        import sqlite3
        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            cur.execute(
                "SELECT name FROM sqlite_master "
                " WHERE type='table' AND name='global_tags'"
            )
            if cur.fetchone() is None:
                cur.close()
                return
            # Only rows a global tag can actually fill. Per-show metadata
            # rows ("Absolutely Fabulous") have no global tag; matching
            # them too "updated" 24 rows NULL→NULL and logged it on every
            # instantiation — every show-page load (2026-10-01).
            matchable = (" WHERE tag_id IS NULL AND EXISTS (SELECT 1 FROM "
                         "global_tags WHERE name = tag_metadata.tag)")
            cur.execute("SELECT COUNT(*) FROM tag_metadata" + matchable)
            if cur.fetchone()[0] == 0:
                cur.close()
                return
            cur.execute(
                "UPDATE tag_metadata "
                "   SET tag_id = ("
                "         SELECT id FROM global_tags "
                "          WHERE name = tag_metadata.tag "
                "          LIMIT 1)" + matchable
            )
            updated = cur.rowcount
            cur.close()
            connection.commit()
            if updated:
                _log.info(
                    "tag_metadata: backfilled tag_id on %d row(s)",
                    updated,
                )

    # ---- Read ----

    def get(self, tag: str) -> Optional[dict]:
        """Return metadata row for a single tag, or None if not set."""
        if not tag:
            return None
        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            cur.execute(
                "SELECT tag, normal_duration_minutes, notes, "
                "       created_at, updated_at "
                "FROM tag_metadata WHERE tag = ?",
                (tag,),
            )
            row = cur.fetchone()
            cur.close()
        if not row:
            return None
        return {
            "tag": row[0],
            "normal_duration_minutes": row[1],
            "notes": row[2],
            "created_at": row[3],
            "updated_at": row[4],
        }

    def list_all(self) -> list[dict]:
        """Return every metadata row, sorted by tag name."""
        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            cur.execute(
                "SELECT tag, normal_duration_minutes, notes, "
                "       created_at, updated_at "
                "FROM tag_metadata ORDER BY tag"
            )
            rows = cur.fetchall()
            cur.close()
        return [
            {
                "tag": r[0],
                "normal_duration_minutes": r[1],
                "notes": r[2],
                "created_at": r[3],
                "updated_at": r[4],
            }
            for r in rows
        ]

    def get_duration_map(self) -> dict[str, int]:
        """Compact `tag → normal_duration_minutes` map.

        This is the shape V2 (Phase 10) actually wants — one round-trip
        to the DB at generator start, then in-memory lookups.

        Phase 3.5 (2026-05-10): the returned map is keyed BOTH by
        tag name AND by tag_id UUID (when available). Look-ups
        therefore work with whatever shape `day_block.tags` happens
        to hold post-rewrite — name strings (legacy) and UUIDs
        (Phase 3.5+) both resolve to the same minute-count value.
        Callers that need a strictly-name-keyed view can filter
        `if not is_uuid(k)`; few do — most just look the value up.
        """
        from krevon.tag_resolver import is_uuid as _is_uuid
        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            cur.execute(
                "SELECT tag, tag_id, normal_duration_minutes "
                "  FROM tag_metadata"
            )
            rows = cur.fetchall()
            cur.close()
        out: dict[str, int] = {}
        for tag_name, tag_id, mins in rows:
            if tag_name:
                out[tag_name] = mins
            if tag_id and _is_uuid(tag_id):
                out[tag_id] = mins
        return out

    # ---- Write ----

    def put(
        self,
        tag: str,
        normal_duration_minutes: int,
        notes: Optional[str] = None,
    ) -> dict:
        """Insert or update a row. Returns the resulting row.

        Validates inputs but does NOT enforce tier membership at the
        DB layer — UI dropdowns restrict to ALLOWED_TIERS, but we
        accept any positive int so future tier additions don't need
        a migration. Negative or zero values are rejected.
        """
        if not tag or not isinstance(tag, str):
            raise ValueError("tag must be a non-empty string")
        if not isinstance(normal_duration_minutes, int):
            raise ValueError("normal_duration_minutes must be an int")
        if normal_duration_minutes <= 0:
            raise ValueError("normal_duration_minutes must be positive")

        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            # Use INSERT ... ON CONFLICT to preserve created_at on
            # update while bumping updated_at. This relies on SQLite
            # 3.24+ (UPSERT syntax), which Krevon's other modules
            # already use.
            cur.execute(
                """
                INSERT INTO tag_metadata
                    (tag, normal_duration_minutes, notes,
                     created_at, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT(tag) DO UPDATE SET
                    normal_duration_minutes = excluded.normal_duration_minutes,
                    notes = excluded.notes,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (tag, normal_duration_minutes, notes),
            )
            cur.close()
            connection.commit()

        result = self.get(tag)
        assert result is not None, "row missing immediately after put"
        _log.info(
            "tag_metadata put: %s -> %d min (notes=%r)",
            tag,
            normal_duration_minutes,
            notes,
        )
        return result

    def delete(self, tag: str) -> bool:
        """Remove a row. Returns True if a row was deleted."""
        if not tag:
            return False
        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            cur.execute("DELETE FROM tag_metadata WHERE tag = ?", (tag,))
            deleted = cur.rowcount > 0
            cur.close()
            connection.commit()
        if deleted:
            _log.info("tag_metadata delete: %s", tag)
        return deleted

    # ---- Phase 3.5 — UUID-keyed accessors ----

    def get_by_id(self, tag_id: str) -> Optional[dict]:
        """Fetch a tag_metadata row by its denormalised tag_id UUID.

        Returns the same shape as `get(tag)`. Useful for callers that
        already have the global_tags UUID in hand and don't want to
        round-trip through the resolver."""
        if not tag_id:
            return None
        with connect_db(self.db_path) as connection:
            cur = connection.cursor()
            cur.execute(
                "SELECT tag, normal_duration_minutes, notes, "
                "       created_at, updated_at, tag_id "
                "FROM tag_metadata WHERE tag_id = ?",
                (tag_id,),
            )
            row = cur.fetchone()
            cur.close()
        if not row:
            return None
        return {
            "tag": row[0],
            "normal_duration_minutes": row[1],
            "notes": row[2],
            "created_at": row[3],
            "updated_at": row[4],
            "tag_id": row[5],
        }

    def get_either(self, value: str) -> Optional[dict]:
        """Lookup by tag name OR tag_id UUID, whichever the caller has.
        Routes through `tag_resolver.is_uuid()` to pick the right
        column. Falls through to name lookup when the input doesn't
        match any global_tags row but matches a tag_metadata row by
        name (legacy install with pre-Phase-2 metadata that hasn't
        been backfilled because the tag isn't in global_tags yet)."""
        from krevon.tag_resolver import is_uuid
        if not value:
            return None
        if is_uuid(value):
            row = self.get_by_id(value)
            if row is not None:
                return row
            # UUID-shaped but not in tag_metadata.tag_id — fall through
            # to a resolver-mediated name lookup.
            from krevon.tag_resolver import to_name
            name = to_name(value)
            if name:
                return self.get(name)
            return None
        return self.get(value)
