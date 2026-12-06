"""Adult-content gating for the global tags API.

Per `KREVON_GLOBAL_TAGS.md` §13.7, callers without the
`library.adult.manage` capability (or a valid X-Adult-Token) must
not see:

  * Tags whose membership rules transitively expand to ANY
    `library_entries.category = 'adult'` content. These are
    "adult-flagged" tags. They're hidden from `GET /tags`,
    return 404 on direct read / expanded-content / references.

  * Adult-category items inside a tag's expanded content, even if
    the parent tag isn't itself adult-flagged (mixed pools).

This module is the single source of truth for both checks. Used by
`krevon.server.api.tags`. Library-side endpoints (e.g.
`/library/phase1/folders`) reuse `caller_has_adult_access` and do
their own category-aware filtering.
"""

from __future__ import annotations

import logging
import sqlite3

from krevon.db_util import connect_db
import threading
from typing import Any, Dict, Optional, Set

from fastapi import Request


_log = logging.getLogger("Krevon.api.tags.adult_filter")


# ----------------------------------------------------------------------
# Caller capability check
# ----------------------------------------------------------------------


def caller_has_adult_access(request: Request) -> bool:
    """Non-raising version of adult.require_adult_token.

    Returns True when the caller can see adult content:
      * Valid X-Adult-Token header (legacy PIN unlock flow), OR
      * Logged-in portal user with the `library.adult.manage`
        capability (or admin role).

    Returns False otherwise — callers use this to decide whether to
    filter results, not to short-circuit with a 401."""
    # Lazy imports to avoid a circular at package load time.
    try:
        from krevon.server.api.adult import _validate_token
    except Exception:  # noqa: BLE001
        _validate_token = None  # type: ignore[assignment]

    token = request.headers.get("X-Adult-Token")
    if _validate_token is not None and token and _validate_token(token):
        return True

    try:
        from krevon import auth as kauth
        user = kauth.current_user_from_request(request)
        if user is not None and user.has_capability("library.adult.manage"):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


# ----------------------------------------------------------------------
# Adult-flagged tag computation
# ----------------------------------------------------------------------


_ADULT_CATEGORY = "adult"


_ADULT_FLAGGED_CACHE: Dict[str, Any] = {"at": 0.0, "value": None, "key": None}
_ADULT_FLAGGED_CACHE_LOCK = threading.Lock()
_ADULT_FLAGGED_CACHE_TTL_S = 15.0


def compute_adult_flagged_tag_ids(db_path: str) -> Set[str]:
    """Return the set of `global_tags.id` whose membership graph
    transitively expands to at least one adult-category entry.

    Algorithm:
      1. Seed: all tags with a `static_item` rule pointing at an
         adult entry, OR a `folder_ref` rule pointing at a folder
         that contains adult entries, OR a `show_ref` rule pointing
         at a show whose entries include adult content.
      2. Fixed-point: every tag with a `tag_ref` rule pointing at a
         tag in the seed set is also flagged. Iterate until stable.

    Single connection, three index-friendly SQL passes plus the
    fixed-point loop (typically <5 iterations even on big graphs).
    Returns an empty set on any unexpected error so the caller fails
    OPEN — i.e. no tags are hidden — to surface the issue rather than
    silently blacking out the Tags page.

    Short-TTL process-local cache (15s) since the Tags page polls
    frequently and the full fixed-point computation hits
    library_entries (large). TTL is short enough that admins who just
    flipped an adult flag see the change without page reload, long
    enough that hot polls don't keep recomputing the same set.
    (Code review 2026-05-13 P2 #13.)
    """
    import time as _time
    now = _time.monotonic()
    with _ADULT_FLAGGED_CACHE_LOCK:
        if (
            _ADULT_FLAGGED_CACHE["value"] is not None
            and _ADULT_FLAGGED_CACHE["key"] == db_path
            and now - _ADULT_FLAGGED_CACHE["at"] < _ADULT_FLAGGED_CACHE_TTL_S
        ):
            return _ADULT_FLAGGED_CACHE["value"]

    flagged: Set[str] = set()
    try:
        with connect_db(db_path) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()

            # Probe schema. If global_tags isn't there yet, no tags
            # exist to flag.
            cur.execute(
                "SELECT name FROM sqlite_master "
                " WHERE type='table' AND name='global_tags'"
            )
            if cur.fetchone() is None:
                cur.close()
                return flagged

            # ---- Seed pass ----

            # static_item: ref_value matches library_entries.uuid
            cur.execute("""
                SELECT DISTINCT r.tag_id
                  FROM global_tag_membership_rules r
                  JOIN library_entries e ON e.uuid = r.ref_value
                 WHERE r.rule_type = 'static_item'
                   AND e.category = ?
            """, (_ADULT_CATEGORY,))
            for row in cur.fetchall():
                flagged.add(row["tag_id"])

            # folder_ref: ref_value matches library_folders.id; any
            # entry in that folder with category='adult' flags the
            # tag.
            cur.execute("""
                SELECT DISTINCT r.tag_id
                  FROM global_tag_membership_rules r
                  JOIN library_entries e ON e.folder_id = r.ref_value
                 WHERE r.rule_type = 'folder_ref'
                   AND e.category = ?
            """, (_ADULT_CATEGORY,))
            for row in cur.fetchall():
                flagged.add(row["tag_id"])

            # show_ref: ref_value matches library_shows.id; flag if
            # the show has any adult-category entry. (show_ref isn't
            # produced by today's migration; keep the pass for forward
            # compatibility — same shape as folder_ref.)
            try:
                cur.execute("""
                    SELECT DISTINCT r.tag_id
                      FROM global_tag_membership_rules r
                      JOIN library_entries e ON e.show_id = r.ref_value
                     WHERE r.rule_type = 'show_ref'
                       AND e.category = ?
                """, (_ADULT_CATEGORY,))
                for row in cur.fetchall():
                    flagged.add(row["tag_id"])
            except sqlite3.OperationalError:
                # library_entries.show_id may not exist yet — non-fatal.
                pass

            if not flagged:
                cur.close()
                return flagged

            # ---- Fixed-point on tag_ref ----

            while True:
                placeholders = ",".join("?" * len(flagged))
                cur.execute(
                    f"SELECT DISTINCT r.tag_id "
                    f"  FROM global_tag_membership_rules r "
                    f" WHERE r.rule_type = 'tag_ref' "
                    f"   AND r.ref_value IN ({placeholders})",
                    tuple(flagged),
                )
                added = False
                for row in cur.fetchall():
                    if row["tag_id"] not in flagged:
                        flagged.add(row["tag_id"])
                        added = True
                if not added:
                    break

            cur.close()
    except Exception as e:  # noqa: BLE001
        # Fail open per docstring contract — log + return empty.
        _log.warning(
            "compute_adult_flagged_tag_ids failed (%s); fail-open",
            e,
        )
        return set()
    # Stash the result under the short-TTL cache (P2 #13).
    import time as _time
    with _ADULT_FLAGGED_CACHE_LOCK:
        _ADULT_FLAGGED_CACHE["value"] = flagged
        _ADULT_FLAGGED_CACHE["at"] = _time.monotonic()
        _ADULT_FLAGGED_CACHE["key"] = db_path
    return flagged


def filter_adult_items(items: list[dict], *,
                        has_access: bool) -> list[dict]:
    """Drop adult-category entries from a tag's expanded content.

    Used so a mixed pool (e.g. a custom tag with one adult static_item
    among many SFW entries) doesn't leak adult items to a non-permitted
    caller via the expanded-content endpoint, even though the parent
    tag itself was visible (because the SFW majority kept it
    non-adult-flagged at folder_ref granularity)."""
    if has_access:
        return items
    return [e for e in items if e.get("category") != _ADULT_CATEGORY]
