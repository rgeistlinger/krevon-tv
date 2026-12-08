"""Keep upcoming guide titles in step with episode metadata.

A block stores its title when the schedule is generated. When an
episode is later relabeled (content verification, a remap, a title
match, a hand edit), every upcoming block that airs it keeps the old
title, so the guide announces the wrong episode (2026-09-29: 41 future
blocks, e.g. a guide listing one episode's title for what is another).

This refreshes the title of upcoming single-episode show blocks to the
episode's current title. Multi-item blocks (stacked episodes, movies,
music) are left to their generator-built titles.

A retitle is not a regeneration: last_modified_at is left alone (it was
re-stamped here, in UTC, beside the generator's local stamps).
"""
from __future__ import annotations

import logging

_log = logging.getLogger("Krevon.block_titles")


def refresh_future_titles(conn=None) -> int:
    """Returns blocks retitled."""
    own = conn is None
    if own:
        from krevon.db_util import connect_db
        from krevon.library_io import LibraryIO
        conn = connect_db(LibraryIO().db_path)
    try:
        cur = conn.execute(
            "UPDATE liquid_blocks SET title = ("
            "  SELECT le.episode_title FROM library_entries le"
            "  WHERE le.id = CAST(liquid_blocks.content_json AS INTEGER)) "
            "WHERE start_time >= datetime('now', 'localtime') "
            "AND content_json GLOB '[0-9]*' "
            "AND content_json NOT GLOB '*[^0-9]*' "
            "AND EXISTS (SELECT 1 FROM library_entries le "
            "  WHERE le.id = CAST(liquid_blocks.content_json AS INTEGER) "
            "  AND le.category = 'shows' AND le.episode_title IS NOT NULL "
            "  AND le.episode_title != COALESCE(liquid_blocks.title, ''))")
        n = cur.rowcount
        conn.commit()
        if n:
            _log.info("block_titles: %d upcoming block title(s) refreshed", n)
        return n
    except Exception as e:  # noqa: BLE001 — table absent on a fresh install
        _log.debug("block_titles: skipped: %s", e)
        return 0
    finally:
        if own:
            conn.close()
