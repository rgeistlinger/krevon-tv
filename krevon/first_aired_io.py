"""Per-station "first aired" tracking for the in-universe NEW badge.

Why this exists
---------------
Real-world TMDB ``episode_air_date`` tells us when an episode first
aired on broadcast TV. For a curated Krevon library — mostly older
shows — that's almost always more than 7 days ago, so a classic
"NEW" badge using the TMDB date would basically never fire.

But Krevon is a 1980s/90s cable universe. In that world "NEW" meant
"this episode is airing on this channel for the first time this
week," regardless of when it originally aired in the real world.
A reactivated Seinfeld rerun on TBS was still NEW to TBS.

So we track, per (station, realpath) pair, the first scheduled air
time of each episode on each station. The NEW badge is then:
"first scheduled airing on this station was within the last 7 days."

Same physical file scheduled on two stations gets two separate rows
— it can debut on Sitcom Channel one week and on Comedy Hour two
weeks later, both correctly showing NEW for their respective
station's first week.

Schema
------
``station_first_aired``
    station         TEXT       network_name from station config
    realpath        TEXT       resolved fs path of the content file
    first_aired_at  TEXT       ISO timestamp of the EARLIEST scheduled
                               airing of this file on this station
    PRIMARY KEY (station, realpath)

INSERT OR IGNORE semantics keep the first scheduled airing as the
authoritative debut. Schedule regeneration that drops + re-adds the
same episode does NOT reset the debut date — the episode "premiered"
when it was first put in the rotation; subsequent rebuilds are just
re-scheduling.

When data gets populated
------------------------
- ``populate_from_blocks()`` is called at master startup (so
  initial deploys backfill from existing schedule data) and after
  every schedule write (so newly-scheduled episodes get their
  debut timestamp recorded in the same task that wrote the block).

Non-feature plan items (commercials, bumps) are skipped — only
``content_type == "feature"`` rows get tracked. That matches the
guide's NEW badge semantics.
"""

from __future__ import annotations

import datetime
import logging
import os
import threading
from typing import Optional

from krevon import db_util

_log = logging.getLogger("Krevon.first_aired")

# Track table-init separately from individual call sites so we don't
# re-run CREATE TABLE on every helper invocation. Module-level lock
# guards the one-time initialization race.
_init_lock = threading.Lock()
_initialized = False


def _db_path() -> str:
    """Honor server_conf.db_path if set, fall back to the canonical
    runtime location used by everything else."""
    try:
        from krevon.station_manager import StationManager
        return StationManager().server_conf.get("db_path") or "runtime/krevon_fluid.db"
    except Exception:
        return "runtime/krevon_fluid.db"


def _init_table(db_path: Optional[str] = None) -> None:
    """Create the table on first use. Cheap re-entry — we cache that
    we've initialized so subsequent calls in the same process skip."""
    global _initialized
    with _init_lock:
        if _initialized:
            return
        path = db_path or _db_path()
        try:
            with db_util.connect_db(path) as conn:
                cursor = conn.cursor()
                cursor.execute(
                    """CREATE TABLE IF NOT EXISTS station_first_aired (
                        station         TEXT NOT NULL,
                        realpath        TEXT NOT NULL,
                        first_aired_at  TEXT NOT NULL,
                        PRIMARY KEY (station, realpath)
                    )"""
                )
                cursor.execute(
                    """CREATE INDEX IF NOT EXISTS idx_station_first_aired_station
                       ON station_first_aired(station)"""
                )
                conn.commit()
                cursor.close()
            _initialized = True
        except Exception as e:
            _log.warning("station_first_aired table init failed: %s", e)


def record_many(rows, db_path: Optional[str] = None) -> int:
    """Bulk INSERT OR IGNORE. ``rows`` is an iterable of
    (station, realpath, first_aired_at_iso). Returns the number of
    rows the DB actually inserted (subtracted from total = how many
    were already known)."""
    _init_table(db_path)
    path = db_path or _db_path()
    rows = list(rows)
    if not rows:
        return 0
    try:
        with db_util.connect_db(path) as conn:
            cursor = conn.cursor()
            # changes() before/after gives us the inserted count
            # (INSERT OR IGNORE that conflicts is a no-op, doesn't
            # change rowcount).
            before = conn.total_changes
            cursor.executemany(
                "INSERT OR IGNORE INTO station_first_aired "
                "(station, realpath, first_aired_at) VALUES (?, ?, ?)",
                rows,
            )
            conn.commit()
            after = conn.total_changes
            cursor.close()
            return after - before
    except Exception as e:
        _log.warning("record_many failed: %s", e)
        return 0


def is_new(
    station: str,
    realpath: str,
    when: Optional[datetime.datetime] = None,
    days: int = 7,
    db_path: Optional[str] = None,
) -> bool:
    """True if ``realpath`` first aired on ``station`` within the
    last ``days`` (default 7) — the in-universe NEW badge rule.

    Returns False on any lookup failure, missing row, or unparseable
    timestamp. Better to under-badge than over-badge.
    """
    _init_table(db_path)
    if not station or not realpath:
        return False
    when = when or datetime.datetime.now()
    path = db_path or _db_path()
    try:
        with db_util.connect_db(path) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT first_aired_at FROM station_first_aired "
                "WHERE station = ? AND realpath = ? LIMIT 1",
                (station, realpath),
            )
            row = cursor.fetchone()
            cursor.close()
    except Exception as e:
        _log.warning("is_new lookup (%s, %s) failed: %s", station, realpath, e)
        return False

    if row is None:
        return False
    try:
        first_aired = datetime.datetime.fromisoformat(row[0])
    except (TypeError, ValueError):
        return False
    return (when - first_aired) <= datetime.timedelta(days=days)


def populate_from_blocks(db_path: Optional[str] = None) -> int:
    """Walk all currently-loaded schedules and record the first
    scheduled airing of each feature item on each station.

    For each block, walks its plan summing item.duration as we go;
    item air time = block.start_time + cumulative offset. Skips
    non-feature items (commercials, bumps).

    INSERT OR IGNORE means existing entries are preserved — this is
    safe to call repeatedly (at startup, after every schedule write,
    even on a tick if we ever wanted to). Returns the number of
    NEW rows actually inserted so callers can log "12 new airings
    recorded" vs "no schedule changes detected."

    Resolves ``realpath`` via ``os.path.realpath`` so a symlinked
    catalog entry maps to the same canonical path as elsewhere in
    the codebase (matches how catalog_metadata_overrides keys).
    """
    _init_table(db_path)

    # Inline imports — populate_from_blocks is master-side, but
    # importing LiquidManager at module load would create a heavy
    # transitive chain when this module is imported by lighter
    # callers (the now-showing endpoint just needs is_new).
    try:
        from krevon.liquid_manager import LiquidManager
        from krevon.station_manager import StationManager
    except Exception as e:
        _log.warning("populate_from_blocks: imports failed: %s", e)
        return 0

    rows: list[tuple[str, str, str]] = []
    seen_keys: set[tuple[str, str]] = set()  # earliest-wins within this run

    try:
        liquid = LiquidManager()
        stations = StationManager().stations
    except Exception as e:
        _log.warning("populate_from_blocks: manager unavailable: %s", e)
        return 0

    for station in stations:
        if station.get("network_type") != "standard":
            continue
        if not station.get("_has_schedule"):
            continue
        name = station.get("network_name")
        if not name:
            continue

        blocks = liquid.schedules.get(name) or []
        for block in blocks:
            current_mark = block.start_time
            plan = getattr(block, "plan", []) or []
            for entry in plan:
                duration_s = getattr(entry, "duration", 0) or 0
                content_type = getattr(entry, "content_type", "feature")
                path = getattr(entry, "path", None)

                if content_type == "feature" and path:
                    try:
                        realpath = os.path.realpath(path)
                    except Exception:
                        realpath = path
                    key = (name, realpath)
                    # Within this populate run we want the EARLIEST
                    # block to win for a given (station, realpath).
                    # The DB-level INSERT OR IGNORE handles cross-run
                    # idempotency; this set handles within-run.
                    if key not in seen_keys:
                        seen_keys.add(key)
                        rows.append((
                            name,
                            realpath,
                            current_mark.isoformat(timespec="seconds"),
                        ))

                # Advance cursor regardless of content_type.
                current_mark = current_mark + datetime.timedelta(seconds=duration_s)

    inserted = record_many(rows)
    if inserted:
        _log.info(
            "populate_from_blocks: %d new airings recorded (%d candidates walked)",
            inserted, len(rows),
        )
    return inserted
