"""Global Tags IO — Phase 2 of KREVON_GLOBAL_TAGS rollout.

The unified, UUID-anchored content-pool primitive that the rest of
the rollout (Phase 3 catalog integration, Phase 5 schedule grid
editor, Phase 6 override redesign) leans on.

Design source: KREVON_GLOBAL_TAGS.md §3 (schema), §4 (resolution
algorithm), §10 (locked open questions).

Phase 2 scope (per §9):
- New `tags` + `global_tag_membership_rules` tables
- Full CRUD via TagsIO methods + REST endpoints
- Tags page UI for create/edit/delete + rule composition
- NO scheduler integration. Tags exist as a concept; nothing consumes
  them yet. Phase 3 wires the catalog through.

Locked Phase 0 decisions reflected here:
- Q1: tag deletion refused with HTTP 409 + structured reference list
  if in use. Implemented via get_tag_references() + delete_tag() guard.
- Q2: migration tags get is_system=1 + gray default + dated description.
  Phase 2 leaves room for the migration; the actual migration runs in
  Phase 3 when day_block / overrides switch to UUIDs.
- Q4: tag_ref cycle prevention at write time. add_rule() walks the
  proposed graph before commit; rejects on back-edge.
- Q5: rule writes idempotent on (tag_id, rule_type, ref_value) tuple.
- Q9: full CRUD for both admin + member roles (auth gating happens
  at the REST layer, not here).

Implementation note on ref_value:
The Phase 0 design doc said static_item rules store library_entries.id
as text. Phase 1.5 added a uuid column to library_entries; Phase 2
upgrades static_item rules to use that UUID instead, for consistency
with show_ref / folder_ref / tag_ref (all UUID). Resolution falls
back to integer id lookups if a ref_value happens to look like an
integer — a kindness for any test or migration that pre-dates the
Phase 1.5 UUID stamps.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from typing import Any, Dict, List, Optional

from krevon.db_util import connect_db, make_uuid_trigger_sql
from krevon.station_manager import StationManager


_log = logging.getLogger("Krevon.tags_io")


VALID_RULE_TYPES = ("static_item", "show_ref", "folder_ref", "tag_ref")


class TagCycleError(ValueError):
    """Raised by add_rule() when a tag_ref would create a cycle.

    Carries the cycle path so the API layer can surface it to the
    operator: "Adding this rule would create a cycle: A → B → C → A."
    """

    def __init__(self, cycle_path: List[str]):
        self.cycle_path = cycle_path
        super().__init__(
            "tag_ref creates a cycle: " + " → ".join(cycle_path)
        )


class TagInUseError(Exception):
    """Raised by delete_tag() when the tag is still referenced.

    Carries the structured reference list so the API layer can show
    the operator exactly which references to clear before retrying.
    Per locked Q1 in KREVON_GLOBAL_TAGS.md §10.
    """

    def __init__(self, references: Dict[str, Any]):
        self.references = references
        total = sum(
            len(v) if isinstance(v, list) else 0 for v in references.values()
        )
        super().__init__(f"tag is in use ({total} reference(s))")


class TagsIO:
    """DB I/O for tags + global_tag_membership_rules.

    Same connection pattern as the other IO modules — one connection
    per call, no shared cursor state.
    """

    def __init__(self):
        self.db_path = StationManager().server_conf["db_path"]
        self._init_tables()

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    def _init_tables(self) -> None:
        with connect_db(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS global_tags (
                    id            TEXT PRIMARY KEY,
                    name          TEXT NOT NULL,
                    description   TEXT,
                    color         TEXT,
                    is_system     INTEGER NOT NULL DEFAULT 0,
                    is_genre      INTEGER NOT NULL DEFAULT 0,
                    station_name  TEXT,
                    created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            # UNIQUE on (name, COALESCE(station_name, '')) — global tags
            # can't share a name; station-scoped tags can share names
            # across stations because their scopes are distinct.
            cur.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_tags_name_scope "
                "ON global_tags(name, COALESCE(station_name, ''))"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_tags_station "
                "ON global_tags(station_name)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_tags_is_genre "
                "ON global_tags(is_genre)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_tags_is_system "
                "ON global_tags(is_system)"
            )

            cur.execute("""
                CREATE TABLE IF NOT EXISTS global_tag_membership_rules (
                    id          TEXT PRIMARY KEY,
                    tag_id      TEXT NOT NULL
                                REFERENCES global_tags(id) ON DELETE CASCADE,
                    rule_type   TEXT NOT NULL,
                    ref_value   TEXT NOT NULL,
                    added_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_tag_membership_tag "
                "ON global_tag_membership_rules(tag_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_tag_membership_type_ref "
                "ON global_tag_membership_rules(rule_type, ref_value)"
            )
            # Idempotency guard for Q5 — silent dedup on the (tag_id,
            # rule_type, ref_value) tuple. Both a UNIQUE index and an
            # explicit pre-check in add_rule() so we get a clear early
            # return path AND a hard backstop if anything ever bypasses
            # the Python helper.
            cur.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_tag_membership_dedup "
                "ON global_tag_membership_rules(tag_id, rule_type, ref_value)"
            )

            cur.close()
            conn.commit()

    # ------------------------------------------------------------------
    # Tag CRUD
    # ------------------------------------------------------------------

    def create_tag(self, *, name: str,
                   description: Optional[str] = None,
                   color: Optional[str] = None,
                   is_system: bool = False,
                   is_genre: bool = False,
                   station_name: Optional[str] = None) -> str:
        """Create a new tag. Returns the tag's UUID id.

        Raises sqlite3.IntegrityError if (name, station_name scope) is
        already taken — caller maps this to a 409 Conflict.
        """
        tag_id = str(uuid.uuid4())
        with connect_db(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO global_tags "
                "  (id, name, description, color, is_system, is_genre, station_name) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tag_id, name, description, color,
                 1 if is_system else 0,
                 1 if is_genre else 0,
                 station_name),
            )
            cur.close()
            conn.commit()
        return tag_id

    def get_tag(self, tag_id: str, *,
                include_rules: bool = True) -> Optional[Dict[str, Any]]:
        """Fetch a tag by id, optionally with its membership rules."""
        with connect_db(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            cur.execute("SELECT * FROM global_tags WHERE id = ?", (tag_id,))
            row = cur.fetchone()
            if row is None:
                cur.close()
                return None
            d = dict(row)
            d["is_system"] = bool(d["is_system"])
            d["is_genre"] = bool(d["is_genre"])
            if include_rules:
                cur.execute(
                    "SELECT id, rule_type, ref_value, added_at "
                    "  FROM global_tag_membership_rules "
                    " WHERE tag_id = ? ORDER BY added_at",
                    (tag_id,),
                )
                d["rules"] = [dict(r) for r in cur.fetchall()]
            cur.close()
            return d

    def list_tags(self, *,
                  station_name: Optional[str] = None,
                  is_genre: Optional[bool] = None,
                  is_system: Optional[bool] = None,
                  search: Optional[str] = None,
                  include_rules: bool = False) -> List[Dict[str, Any]]:
        """List tags with optional filters.

        `station_name`:
          - None (default) → returns ALL tags regardless of scope
          - "" or specific name → returns ONLY tags scoped to that
            value (or NULL/global if "" is passed)
          For listing tags VISIBLE to a station (global + that station's
          scope), use list_visible_to_station() below.
        """
        sql = "SELECT * FROM global_tags"
        wheres = []
        params: list = []
        if station_name is not None:
            if station_name == "":
                wheres.append("station_name IS NULL")
            else:
                wheres.append("station_name = ?")
                params.append(station_name)
        if is_genre is not None:
            wheres.append("is_genre = ?")
            params.append(1 if is_genre else 0)
        if is_system is not None:
            wheres.append("is_system = ?")
            params.append(1 if is_system else 0)
        if search:
            wheres.append("(name LIKE ? COLLATE NOCASE "
                          "OR description LIKE ? COLLATE NOCASE)")
            like = f"%{search}%"
            params.extend([like, like])
        if wheres:
            sql += " WHERE " + " AND ".join(wheres)
        sql += " ORDER BY name COLLATE NOCASE"
        with connect_db(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            cur.execute(sql, params)
            rows = []
            for r in cur.fetchall():
                d = dict(r)
                d["is_system"] = bool(d["is_system"])
                d["is_genre"] = bool(d["is_genre"])
                if include_rules:
                    cur2 = conn.cursor()
                    cur2.execute(
                        "SELECT id, rule_type, ref_value, added_at "
                        "  FROM global_tag_membership_rules "
                        " WHERE tag_id = ? ORDER BY added_at",
                        (d["id"],),
                    )
                    d["rules"] = [dict(rr) for rr in cur2.fetchall()]
                    cur2.close()
                rows.append(d)
            cur.close()
            return rows

    def list_visible_to_station(self, station_name: str, *,
                                 is_genre: Optional[bool] = None) -> List[Dict[str, Any]]:
        """Tags a given station can see: global tags + that station's
        own scope. Used by Phase 3+ scheduler integration when resolving
        a station's tag references."""
        with connect_db(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            sql = ("SELECT * FROM global_tags WHERE "
                   "(station_name IS NULL OR station_name = ?)")
            params: list = [station_name]
            if is_genre is not None:
                sql += " AND is_genre = ?"
                params.append(1 if is_genre else 0)
            sql += " ORDER BY name COLLATE NOCASE"
            cur.execute(sql, params)
            rows = []
            for r in cur.fetchall():
                d = dict(r)
                d["is_system"] = bool(d["is_system"])
                d["is_genre"] = bool(d["is_genre"])
                rows.append(d)
            cur.close()
            return rows

    def update_tag(self, tag_id: str, *,
                   name: Optional[str] = None,
                   description: Optional[str] = None,
                   color: Optional[str] = None,
                   is_genre: Optional[bool] = None,
                   station_name: Optional[str] = None) -> bool:
        """Update tag metadata. Returns True if a row was updated.

        is_system is intentionally NOT editable — it's a flag the
        migration sets and operators shouldn't be able to flip
        (otherwise the "Auto-generated" filter on the Tags page lies).

        station_name CAN be edited (rescoping a tag from global to
        station or vice versa is a legitimate operator action).
        """
        sets = []
        params: list = []
        if name is not None:
            sets.append("name = ?")
            params.append(name)
        if description is not None:
            sets.append("description = ?")
            params.append(description)
        if color is not None:
            sets.append("color = ?")
            params.append(color)
        if is_genre is not None:
            sets.append("is_genre = ?")
            params.append(1 if is_genre else 0)
        if station_name is not None:
            sets.append("station_name = ?")
            # Empty string sentinel means "make this global" (NULL).
            params.append(station_name if station_name != "" else None)
        if not sets:
            return False
        sets.append("updated_at = CURRENT_TIMESTAMP")
        params.append(tag_id)
        with connect_db(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                f"UPDATE global_tags SET {', '.join(sets)} WHERE id = ?",
                params,
            )
            changed = cur.rowcount > 0
            cur.close()
            conn.commit()
        return changed

    def delete_tag(self, tag_id: str) -> bool:
        """Delete a tag. Refuses (raises TagInUseError) if the tag is
        still referenced anywhere — operator must clear references
        first per locked Q1.

        On successful delete, ON DELETE CASCADE on global_tag_membership_rules
        cleans up the tag's rules.

        Returns True on successful delete, False if the tag didn't
        exist.
        """
        refs = self.get_tag_references(tag_id)
        if any(refs.values()):
            raise TagInUseError(refs)
        with connect_db(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM global_tags WHERE id = ?", (tag_id,))
            deleted = cur.rowcount > 0
            cur.close()
            conn.commit()
        return deleted

    def get_tag_references(self, tag_id: str) -> Dict[str, List[Dict[str, Any]]]:
        """Find every place a tag is referenced. Used by delete_tag()'s
        in-use check (Q1) and by the Tags page UI to show a "where is
        this used" panel.

        After Phase 3.5 (`6413ed3`) day_block `tags` and
        `station_slot_overrides.source_ref` BOTH carry tag UUIDs. We
        scan all three reference sites so a delete won't silently
        leave a dangling UUID in any of them.

        Returns a structured dict like:
            {
                "tag_ref_rules": [
                    {"rule_id": ..., "tag_id": ..., "tag_name": ...},
                    ...
                ],
                "day_blocks": [
                    {"station": ..., "day": ..., "slot": ...},
                    ...
                ],
                "overrides": [
                    {"override_id": ..., "station": ..., "label": ...},
                    ...
                ],
            }
        """
        out: Dict[str, List[Dict[str, Any]]] = {
            "tag_ref_rules": [],
            "day_blocks": [],
            "overrides": [],
        }
        with connect_db(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            cur.execute(
                "SELECT r.id AS rule_id, r.tag_id, t.name AS tag_name "
                "  FROM global_tag_membership_rules r "
                "  JOIN global_tags t ON t.id = r.tag_id "
                " WHERE r.rule_type = 'tag_ref' AND r.ref_value = ?",
                (tag_id,),
            )
            out["tag_ref_rules"] = [dict(r) for r in cur.fetchall()]

            # Phase 6 `station_slot_overrides.source_ref` carries a tag
            # UUID for source_type='tag_pool' rows. Scan EVERY row whose
            # source_ref matches — we don't filter on source_type
            # defensively so a future source_type ('specific_item' etc.)
            # that happens to use UUIDs still surfaces.
            cur.execute(
                "SELECT id, station_name, label "
                "  FROM station_slot_overrides "
                " WHERE source_ref = ?",
                (tag_id,),
            )
            out["overrides"] = [
                {
                    "override_id": r["id"],
                    "station": r["station_name"],
                    "label": r["label"],
                }
                for r in cur.fetchall()
            ]
            cur.close()

        # Phase 3.5 day_block cells now hold tag UUIDs in `tags`.
        # Walk every station config's DOW slots looking for a match.
        # `tags` is documented as a string post-migration, but we
        # accept a list too for forward-compat (Phase 6+ may carry
        # multi-tag cells).
        try:
            from krevon.station_manager import StationManager
            _DOW_KEYS = (
                "monday", "tuesday", "wednesday",
                "thursday", "friday", "saturday", "sunday",
            )
            for station in StationManager().stations:
                station_name = station.get("network_name") or "?"
                for dow in _DOW_KEYS:
                    day = station.get(dow)
                    if not isinstance(day, dict):
                        continue
                    for slot_key, slot in day.items():
                        if not isinstance(slot, dict):
                            continue
                        slot_tags = slot.get("tags")
                        if slot_tags is None:
                            continue
                        if isinstance(slot_tags, str):
                            matched = (slot_tags == tag_id)
                        elif isinstance(slot_tags, (list, tuple)):
                            matched = (tag_id in slot_tags)
                        else:
                            matched = False
                        if matched:
                            out["day_blocks"].append({
                                "station": station_name,
                                "day": dow,
                                "slot": slot_key,
                            })
        except Exception:
            # Don't let a broken station config block a tag-references
            # query — the rules + overrides checks already ran above
            # and are the riskier-if-missing surface. Best-effort.
            pass

        return out

    # ------------------------------------------------------------------
    # Membership rule CRUD
    # ------------------------------------------------------------------

    def add_rule(self, tag_id: str, *,
                 rule_type: str, ref_value: str) -> str:
        """Add a membership rule. Idempotent on (tag_id, rule_type,
        ref_value) per locked Q5 — returns the existing rule id if a
        duplicate is submitted, otherwise inserts a new one and
        returns the new id.

        For tag_ref rules: walks the proposed graph BEFORE committing
        and raises TagCycleError if a cycle would be introduced (Q4).

        Raises ValueError if rule_type isn't valid.
        """
        if rule_type not in VALID_RULE_TYPES:
            raise ValueError(
                f"rule_type must be one of {VALID_RULE_TYPES}; got {rule_type!r}"
            )

        # Cycle prevention for tag_ref (Q4). Walk from the proposed
        # ref_value (the new dependency) and check whether `tag_id`
        # appears anywhere in the transitive closure — if so, adding
        # this rule would close the loop tag_id → ref_value → ... → tag_id.
        if rule_type == "tag_ref":
            self._check_tag_ref_cycle(tag_id, ref_value)

        with connect_db(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            # Idempotency check (Q5).
            cur.execute(
                "SELECT id FROM global_tag_membership_rules "
                " WHERE tag_id = ? AND rule_type = ? AND ref_value = ?",
                (tag_id, rule_type, ref_value),
            )
            existing = cur.fetchone()
            if existing is not None:
                cur.close()
                return existing["id"]
            rule_id = str(uuid.uuid4())
            cur.execute(
                "INSERT INTO global_tag_membership_rules "
                "  (id, tag_id, rule_type, ref_value) "
                "VALUES (?, ?, ?, ?)",
                (rule_id, tag_id, rule_type, ref_value),
            )
            cur.close()
            conn.commit()
        return rule_id

    def remove_rule(self, tag_id: str, rule_id: str) -> bool:
        """Remove a single membership rule. Returns True if a row was
        deleted. tag_id is required so a stale UI can't accidentally
        delete a rule belonging to a different tag."""
        with connect_db(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                "DELETE FROM global_tag_membership_rules "
                " WHERE id = ? AND tag_id = ?",
                (rule_id, tag_id),
            )
            removed = cur.rowcount > 0
            cur.close()
            conn.commit()
        return removed

    def _check_tag_ref_cycle(self, tag_id: str, proposed_ref: str) -> None:
        """Walk the existing tag_ref graph from `proposed_ref` and
        raise TagCycleError if `tag_id` is reachable. The cycle would
        be: tag_id → proposed_ref → ... → tag_id.

        Self-reference (tag_id == proposed_ref) is the trivial cycle.
        """
        if tag_id == proposed_ref:
            raise TagCycleError([self._tag_name_or_id(tag_id),
                                 self._tag_name_or_id(tag_id)])

        with connect_db(self.db_path) as conn:
            cur = conn.cursor()
            # BFS from proposed_ref through tag_ref edges. If we ever
            # land on tag_id, we have a cycle.
            visited = {proposed_ref}
            stack = [proposed_ref]
            # Track parents to reconstruct the cycle path for the error.
            parents: Dict[str, Optional[str]] = {proposed_ref: None}
            while stack:
                current = stack.pop()
                cur.execute(
                    "SELECT ref_value FROM global_tag_membership_rules "
                    " WHERE tag_id = ? AND rule_type = 'tag_ref'",
                    (current,),
                )
                children = [r[0] for r in cur.fetchall()]
                for child in children:
                    if child == tag_id:
                        # Found cycle. Reconstruct path.
                        path = [self._tag_name_or_id(tag_id),
                                self._tag_name_or_id(proposed_ref)]
                        node = current
                        while node is not None and node != proposed_ref:
                            path.append(self._tag_name_or_id(node))
                            node = parents.get(node)
                        path.append(self._tag_name_or_id(tag_id))
                        cur.close()
                        raise TagCycleError(path)
                    if child not in visited:
                        visited.add(child)
                        parents[child] = current
                        stack.append(child)
            cur.close()

    def _tag_name_or_id(self, tag_id: str) -> str:
        """Best-effort name lookup for cycle error messages. Falls back
        to UUID if the tag was just deleted or never existed."""
        with connect_db(self.db_path) as conn:
            cur = conn.cursor()
            cur.execute("SELECT name FROM global_tags WHERE id = ?", (tag_id,))
            row = cur.fetchone()
            cur.close()
            if row and row[0]:
                return row[0]
            return tag_id

    # ------------------------------------------------------------------
    # Resolution (per design §4 algorithm)
    # ------------------------------------------------------------------

    def resolve_tag_to_items(self, tag_id: str, *,
                              station_name: Optional[str] = None,
                              max_items: int = 10000) -> List[Dict[str, Any]]:
        """Walk the tag's membership rules and return the deduplicated
        list of library_entries the tag expands to.

        Implements the algorithm from KREVON_GLOBAL_TAGS.md §4. The
        `visited` set both deduplicates content AND prevents infinite
        loops if a cycle somehow slipped past write-time prevention
        (defense in depth per Q4).

        Cost is bounded by the number of rules + the size of the
        library subset they select. Used by the Tags page UI's "X
        items" badge per rule, and (Phase 3+) by ShowCatalog at
        catalog build time to populate the tag_index.

        Returns dicts shaped like library_entries rows. Items are
        ordered first-seen across rules; within-rule order is the
        natural DB order (no sort applied here — callers handle
        sequencing semantics themselves).
        """
        items: Dict[str, Dict[str, Any]] = {}  # uuid → row dict
        visited_tags: set = set()

        def walk(tid: str) -> None:
            if tid in visited_tags or len(items) >= max_items:
                return
            visited_tags.add(tid)
            with connect_db(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cur = conn.cursor()
                cur.execute(
                    "SELECT t.station_name FROM global_tags t WHERE t.id = ?",
                    (tid,),
                )
                trow = cur.fetchone()
                if trow is None:
                    cur.close()
                    return
                tag_station = trow["station_name"]
                if tag_station and station_name and tag_station != station_name:
                    cur.close()
                    return
                cur.execute(
                    "SELECT rule_type, ref_value FROM global_tag_membership_rules "
                    " WHERE tag_id = ? ORDER BY added_at",
                    (tid,),
                )
                rules = cur.fetchall()
                # Pre-2026-05-10 bug: when a `tag_ref` rule was hit, the
                # walk closed the parent cursor, recursed into the
                # referenced tag, then RETURNED — skipping every
                # remaining rule on the parent tag. Visible on the
                # `sitcoms` genre tag (18 tag_ref rules pointing at 18
                # show tags): only the first show's episodes ever
                # appeared in the resolved pool, no matter how many
                # additional shows were composed in. Fix is to keep
                # iterating after the recursion: each tag_ref's walk
                # opens its own connection (separate from the parent's
                # cursor), and the parent's cursor stays valid because
                # we already pulled the rules list into memory with
                # `cur.fetchall()` above. The cursor doesn't need to
                # be closed and re-opened around the recursion.
                for rule in rules:
                    rt = rule["rule_type"]
                    rv = rule["ref_value"]
                    if rt == "static_item":
                        self._add_entries_by_uuid_or_id(cur, rv, items)
                    elif rt == "show_ref":
                        self._add_entries_by_show(cur, rv, items)
                    elif rt == "folder_ref":
                        self._add_entries_by_folder(cur, rv, items)
                    elif rt == "tag_ref":
                        walk(rv)  # recurse; iteration continues after
                cur.close()

        walk(tag_id)
        return list(items.values())

    def _add_entries_by_uuid_or_id(self, cur, ref: str,
                                    bag: Dict[str, Dict[str, Any]]) -> None:
        """Resolve a static_item rule. Prefers library_entries.uuid;
        falls back to integer id for compat with anything that pre-
        dates Phase 1.5's UUID stamps."""
        cur.execute(
            "SELECT * FROM library_entries WHERE uuid = ?", (ref,),
        )
        row = cur.fetchone()
        if row is None and ref.isdigit():
            cur.execute(
                "SELECT * FROM library_entries WHERE id = ?", (int(ref),),
            )
            row = cur.fetchone()
        if row is not None:
            d = dict(row)
            key = d.get("uuid") or f"id:{d['id']}"
            bag.setdefault(key, d)

    def _add_entries_by_show(self, cur, show_id: str,
                              bag: Dict[str, Dict[str, Any]]) -> None:
        """Resolve a show_ref rule. show_id is a library_shows.id (UUID).
        Maps to all library_entries whose folder_id matches the show's
        primary_folder_id (Phase 1 anchor); for split-disk shows where
        multiple folders share a tmdb_show_id, we'd want to extend
        this — leaving as a Phase 3 refinement note."""
        cur.execute(
            "SELECT le.* FROM library_entries le "
            "  JOIN library_shows ls ON ls.primary_folder_id = le.folder_id "
            " WHERE ls.id = ?",
            (show_id,),
        )
        for r in cur.fetchall():
            d = dict(r)
            key = d.get("uuid") or f"id:{d['id']}"
            bag.setdefault(key, d)

    def _add_entries_by_folder(self, cur, folder_id: str,
                                bag: Dict[str, Dict[str, Any]]) -> None:
        """Resolve a folder_ref rule. folder_id is library_folders.id.
        Returns every entry currently linked to that folder (folder_id
        column on library_entries)."""
        cur.execute(
            "SELECT * FROM library_entries WHERE folder_id = ?",
            (folder_id,),
        )
        for r in cur.fetchall():
            d = dict(r)
            key = d.get("uuid") or f"id:{d['id']}"
            bag.setdefault(key, d)

    def count_tag_items(self, tag_id: str, *,
                         station_name: Optional[str] = None) -> int:
        """Cheap-ish count of items a tag expands to. Used by the Tags
        page UI to show badge counts without serializing thousands of
        rows. Implementation is just resolve_tag_to_items + len for
        now; Phase 3 may add a count-only fast path."""
        return len(self.resolve_tag_to_items(tag_id, station_name=station_name))
