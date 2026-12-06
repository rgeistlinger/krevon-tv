"""Bidirectional name ↔ UUID resolver for global tags.

Phase 3.5 of KREVON_GLOBAL_TAGS rollout: runtime call sites that
historically read tag NAME strings out of `day_block.tags` /
`tag_metadata` / overrides need to also handle the UUID form
that Phase 3.5's rewrite tool will eventually persist into those
surfaces. This module is the single point where both forms are
canonicalised.

Strategy:

  resolve_tag("Crime TV")
      → ResolvedTag(uuid="0a55…", name="Crime TV",
                    input_kind="name", is_genre=False, is_system=True,
                    station_name=None)

  resolve_tag("0a55ca9f-e602-4df1-a253-796da1e2008d")
      → same shape as above, with input_kind="uuid"

  resolve_tag("not in system")
      → None (caller decides — log, fall through, error)

UUID detection uses `uuid.UUID(s)` parsing rather than a regex; that
way callers get a clean ValueError for malformed input and an exact
"is this a UUID we know about" lookup downstream.

The cache is process-wide and invalidates whenever
`global_tags`'s row count or max(updated_at) changes. Same trick
ShowCatalog already uses for `_library_rows_cache`. A `reload()`
escape hatch is exposed for tooling that just wrote and wants
the next read to be fresh without waiting for the column-bump
to land.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import uuid as _uuid
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from krevon.db_util import connect_db


_log = logging.getLogger("Krevon.tag_resolver")


@dataclass(frozen=True)
class ResolvedTag:
    """Canonical view of a tag, regardless of which form the caller
    handed in. Attribute names match what `global_tags` exposes."""
    uuid: str
    name: str
    is_genre: bool
    is_system: bool
    station_name: Optional[str]
    color: Optional[str]
    input_kind: str  # "uuid" | "name"


_lock = threading.Lock()
_by_uuid: Dict[str, ResolvedTag] = {}
_by_name: Dict[str, ResolvedTag] = {}
_cache_key: Optional[Tuple[int, str]] = None  # (row_count, max_updated_at)


def _looks_like_uuid(s: str) -> bool:
    """True if `s` parses as a valid UUID (any version, any case)."""
    if not isinstance(s, str):
        return False
    try:
        _uuid.UUID(s)
        return True
    except (ValueError, AttributeError):
        return False


# Cached DB path. The StationManager singleton is moderately expensive
# to instantiate (loads server_conf, etc.) and was previously rebuilt
# on every resolve_tag() call via _current_db_path. Cache after the
# first successful resolution. Reset via reload() for tests.
_cached_db_path: Optional[str] = None


def _current_db_path() -> Optional[str]:
    """Resolve the live DB path via StationManager. Returns None when
    the StationManager is unavailable (e.g. tooling outside the server
    process). Cached after first success so we're not re-instantiating
    StationManager on every cache-staleness check.
    """
    global _cached_db_path
    if _cached_db_path is not None:
        return _cached_db_path
    try:
        from krevon.station_manager import StationManager
        path = StationManager().server_conf["db_path"]
        _cached_db_path = path
        return path
    except Exception as e:  # noqa: BLE001
        _log.debug("tag_resolver: DB context unavailable (%s)", e)
        return None


def _fetch_cache_key(db_path: str) -> Optional[Tuple[int, str, int, str, str]]:
    """Cheap-ish fingerprint of the global_tags + rules tables. Returns
    None on any SQL error so the caller fails open (treats cache as
    stale).

    Multi-axis to defeat the "delete + reinsert within one second
    produces same count + same max(updated_at)" hole flagged in the
    2026-05-13 code review (P1 #4). The fingerprint now also includes:
      * row count of global_tag_membership_rules
      * MAX(id) of global_tags — uuid4 values are random so a
        delete-then-reinsert with different ids almost always shifts
        this even when timestamps don't
      * MAX(updated_at) of rules
    Still a fingerprint not a checksum — exotic same-second-with-same-
    new-ids rewrites would still escape, but that's now an actively
    contrived case rather than an accidental one.
    """
    try:
        with connect_db(db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT name FROM sqlite_master "
                " WHERE type='table' AND name='global_tags'"
            )
            if cur.fetchone() is None:
                cur.close()
                return None
            cur.execute(
                "SELECT COUNT(*), "
                "       COALESCE(MAX(updated_at), ''), "
                "       COALESCE(MAX(id), '') "
                "  FROM global_tags"
            )
            row = cur.fetchone()
            tag_count = int(row[0])
            tag_max_ts = str(row[1] or "")
            tag_max_id = str(row[2] or "")

            cur.execute(
                "SELECT name FROM sqlite_master "
                " WHERE type='table' AND name='global_tag_membership_rules'"
            )
            rule_count = 0
            rule_max_ts = ""
            if cur.fetchone() is not None:
                # The rules table has `added_at` (not `updated_at` —
                # rules are immutable; deletes cascade via FK).
                # Earlier draft queried updated_at and silently errored
                # out, leaving the resolver cache permanently stale.
                # Caught in review 2026-05-13.
                cur.execute(
                    "SELECT COUNT(*), COALESCE(MAX(added_at), '') "
                    "  FROM global_tag_membership_rules"
                )
                rr = cur.fetchone()
                rule_count = int(rr[0])
                rule_max_ts = str(rr[1] or "")
            cur.close()
            return (tag_count, tag_max_ts, rule_count, rule_max_ts, tag_max_id)
    except Exception as e:  # noqa: BLE001
        _log.debug("tag_resolver: fingerprint fetch failed (%s)", e)
        return None


def _refresh_cache_if_stale() -> None:
    """Re-read global_tags into the in-memory maps if the table's
    row-count / max-updated-at fingerprint has advanced. Holds the
    module lock for the duration of the read so concurrent callers
    see a consistent view (no half-empty maps)."""
    global _cache_key, _by_uuid, _by_name

    db_path = _current_db_path()
    if not db_path:
        return  # nothing to do — caller works against an empty cache

    new_key = _fetch_cache_key(db_path)
    if new_key is None:
        return  # schema missing / SQL error — leave cache alone

    with _lock:
        if new_key == _cache_key:
            return  # cache fresh
        try:
            with connect_db(db_path) as conn:
                conn.row_factory = sqlite3.Row
                cur = conn.cursor()
                cur.execute(
                    "SELECT id, name, is_genre, is_system, "
                    "       station_name, color "
                    "  FROM global_tags"
                )
                new_by_uuid: Dict[str, ResolvedTag] = {}
                new_by_name: Dict[str, ResolvedTag] = {}
                for r in cur.fetchall():
                    rt = ResolvedTag(
                        uuid=r["id"],
                        name=r["name"],
                        is_genre=bool(r["is_genre"]),
                        is_system=bool(r["is_system"]),
                        station_name=r["station_name"],
                        color=r["color"],
                        input_kind="uuid",
                    )
                    new_by_uuid[r["id"]] = rt
                    # Multiple tags can share a name across station
                    # scopes (the UNIQUE index is on (name,
                    # COALESCE(station_name, ''))). For name → tag
                    # lookup we PREFER the global-scoped tag (NULL
                    # station_name) and fall through to a station-
                    # scoped match only if no global match exists.
                    existing = new_by_name.get(rt.name)
                    if existing is None:
                        new_by_name[rt.name] = rt
                    elif existing.station_name and not rt.station_name:
                        # Global-scoped wins over a previously-recorded
                        # station-scoped tag with the same name.
                        new_by_name[rt.name] = rt
                cur.close()
                _by_uuid = new_by_uuid
                _by_name = new_by_name
                _cache_key = new_key
        except Exception as e:  # noqa: BLE001
            _log.debug("tag_resolver: cache reload failed (%s)", e)


def resolve_tag(value: Optional[str], *,
                 station_name: Optional[str] = None,
                 ) -> Optional[ResolvedTag]:
    """Resolve a tag identifier (name OR UUID) to its canonical
    ResolvedTag form.

    `station_name` (optional): for ambiguous name lookups across
    scopes, prefer the tag scoped to this station; fall back to
    the global-scoped tag if that station has no match. UUID
    lookups ignore station_name (UUIDs are unique).

    Returns None when:
      * `value` is None / empty / not-a-string
      * `value` looks like a UUID but no global_tags row matches
      * `value` looks like a name but no global_tags row matches

    The caller decides whether None means "drop this slot" or
    "fall through to legacy string semantics" — the resolver
    doesn't impose policy.
    """
    if not value or not isinstance(value, str):
        return None

    _refresh_cache_if_stale()

    if _looks_like_uuid(value):
        rt = _by_uuid.get(value)
        if rt is not None:
            # Re-stamp input_kind so the caller can branch on it.
            return ResolvedTag(
                uuid=rt.uuid, name=rt.name,
                is_genre=rt.is_genre, is_system=rt.is_system,
                station_name=rt.station_name, color=rt.color,
                input_kind="uuid",
            )
        return None

    # Name lookup. station_name disambiguation happens here.
    if station_name:
        # Look for a matching scoped tag first.
        for rt in _by_uuid.values():
            if rt.name == value and rt.station_name == station_name:
                return ResolvedTag(
                    uuid=rt.uuid, name=rt.name,
                    is_genre=rt.is_genre, is_system=rt.is_system,
                    station_name=rt.station_name, color=rt.color,
                    input_kind="name",
                )
    rt = _by_name.get(value)
    if rt is None:
        return None
    return ResolvedTag(
        uuid=rt.uuid, name=rt.name,
        is_genre=rt.is_genre, is_system=rt.is_system,
        station_name=rt.station_name, color=rt.color,
        input_kind="name",
    )


def to_uuid(value: Optional[str], *,
            station_name: Optional[str] = None) -> Optional[str]:
    """Shorthand: resolve `value` and return just the UUID, or None
    if unresolvable. Convenience wrapper for callers that don't care
    about the rest of ResolvedTag."""
    rt = resolve_tag(value, station_name=station_name)
    return rt.uuid if rt is not None else None


def to_name(value: Optional[str], *,
            station_name: Optional[str] = None) -> Optional[str]:
    """Shorthand: resolve `value` and return just the canonical name,
    or None if unresolvable. Useful for legacy code that needs a
    string key (tag_metadata, day_block.tags) and might be handed a
    UUID by Phase 3.5's rewriter."""
    rt = resolve_tag(value, station_name=station_name)
    return rt.name if rt is not None else None


def reload() -> None:
    """Drop the cached fingerprint so the next resolve_tag() call
    re-reads global_tags from disk. Tooling that just wrote a tag
    can call this to make the new row visible immediately rather
    than waiting for the row-count fingerprint to catch up. Tests
    also reset the cached DB-path so a fresh StationManager lookup
    runs next time.
    """
    global _cache_key, _cached_db_path
    with _lock:
        _cache_key = None
        _cached_db_path = None


def is_uuid(value: Optional[str]) -> bool:
    """Public wrapper around the UUID-shape check. Useful for call
    sites that need to branch on form WITHOUT also doing the DB
    lookup (e.g. quick guards before an expensive operation)."""
    return _looks_like_uuid(value or "")
