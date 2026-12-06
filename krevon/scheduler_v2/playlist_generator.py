"""Scheduler V2 — playlist-station generator.

Port of V1's `LiquidSchedule._playlist_fill` (plus
`_build_playlist_override_block` helper) into the V2 module tree.
The actual algorithm is unchanged — playlist generation is
fundamentally different from V2's day-block walk (variable-length
blocks, no slot grid, no per-block break/bump injection), so there's
no V2-specific re-architecting to do here. The point of the move is
to let V1 (`krevon/liquid_schedule.py`) be deleted entirely.

Algorithm (per V1 _playlist_fill, line 1300+):
  1. Load the station's library pool from `library_entries` rows
     under the configured `playlist_dir`.
  2. Filter to playable rows (media_type in {video, audio} with
     duration > 0).
  3. Pre-fetch override start times in [start_dt, end_dt) so the
     variable-length cursor walk can snap forward when an upcoming
     video would skip a scheduled override.
  4. Walk cursor through the window:
       a. If cursor is at/past an override start: build a playlist-
          native override block (single-entry plan, no break wrap)
          and advance.
       b. If bumps are enabled and cadence has elapsed since the
          last bump-end: try to insert a bump (capped to fit
          remaining window).
       c. Otherwise: pick from the least-played cohort (random
          within cohort), build a single-block-one-video block,
          optionally truncating its end_time if an override is
          coming up mid-video.
  5. Persist via `LiquidAPI.add_blocks`.

Tracks per-generation play counts in-memory (`scheduled_extra`) so
a window that schedules a file 5 times in one pass doesn't keep
picking the same file (the rotation table only updates after
airtime credit, not at schedule time).

Caller responsibilities (unchanged from V1):
  * `start_dt` / `end_dt` are pre-snapped to whatever boundary the
    caller requires. This module doesn't hour-snap (playlists have
    no slot grid).
  * `replace_existing=True` (default) clears `[start_dt, end_dt)`
    before generation; False appends gap-filling only.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import random
from typing import Optional

from krevon.block_plan import BlockPlanEntry
from krevon.db_util import connect_db
from krevon.dst_utils import advance_local_naive
from krevon.liquid_api import LiquidAPI
from krevon.liquid_blocks import LiquidBlock
from krevon.liquid_io import LiquidIO

_l = logging.getLogger("Liquid.playlist_v2")


def _end_after(cursor: datetime.datetime, seconds: float) -> datetime.datetime:
    """Naive local end of a block of `seconds` starting at `cursor`.

    The DST-aware step skips the missing hour on spring-forward night.
    On fall-back night it walks real time, so across the repeated hour
    it comes back with a naive label EARLIER than the block's start (a
    20-minute video at 01:50 "ended" at 01:10): the block ended before
    it began and the next one overlapped the blocks already written.
    Same guard as the main generator: the naive timeline holds the
    repeated hour once, so an end is never before start + seconds."""
    end = advance_local_naive(cursor, seconds)
    naive = cursor + datetime.timedelta(seconds=seconds)
    return end if end >= naive else naive


def generate_playlist_range(
    station_conf: dict,
    start_dt: datetime.datetime,
    end_dt: datetime.datetime,
    *,
    replace_existing: bool = True,
    catalog=None,
) -> None:
    """V2-side entry point for playlist station generation.

    `catalog` is the station's ShowCatalog if the caller has one
    (used for bump lookups via `catalog.find_bump`). When None,
    bumps are skipped — playlist stations without a catalog still
    schedule fine, they just won't get bumps even if configured.
    """
    if replace_existing:
        deleted = LiquidAPI.delete_blocks_in_range(
            station_conf, start_dt, end_dt,
        )
        _l.info(
            "playlist generate_range: cleared %d existing block(s) "
            "in [%s, %s)",
            deleted, start_dt, end_dt,
        )

    _playlist_fill(station_conf, start_dt, end_dt, catalog=catalog)


def _playlist_fill(
    station_conf: dict,
    start_dt: datetime.datetime,
    end_dt: datetime.datetime,
    *,
    catalog,
) -> None:
    """Generate playlist blocks across [start_dt, end_dt). Each
    block is one video, duration = video's natural duration. Bumps
    optionally injected between videos at configured cadence.
    Overrides honored via `_build_playlist_override_block`.

    Persists via `LiquidAPI.add_blocks` at the end of the loop.
    """
    # Late imports to avoid module-level circular deps; same shape
    # V1 used.
    from krevon.catalog import ShowCatalog as _SC
    from krevon.library_io import LibraryIO

    playlist_dir = (station_conf.get("playlist_dir") or "").strip()
    if not playlist_dir:
        _l.warning(
            "playlist station %r has no playlist_dir configured "
            "— nothing to schedule",
            station_conf.get("network_name"),
        )
        return

    # Resolve the configured relative path against the runtime CWD
    # to get the absolute prefix the scanner stored in realpath
    # (e.g. `media/foo` → `/app/media/foo` inside the container).
    try:
        abs_prefix = os.path.realpath(playlist_dir)
    except Exception:
        abs_prefix = playlist_dir
    if not abs_prefix.endswith(os.sep):
        abs_prefix = abs_prefix + os.sep

    lib = LibraryIO()
    pool = lib.list_entries_under_path(abs_prefix)
    if not pool:
        _l.warning(
            "playlist station %r: no library_entries under %r — "
            "did the scanner index this folder yet?",
            station_conf.get("network_name"), abs_prefix,
        )
        return

    # Filter to playable media (video / audio); skip ROMs / unknowns.
    pool = [
        r for r in pool
        if (r.get("media_type") or "video") in ("video", "audio")
        and float(r.get("duration") or 0) > 0
    ]
    if not pool:
        _l.warning(
            "playlist station %r: pool under %r has no playable rows",
            station_conf.get("network_name"), abs_prefix,
        )
        return

    rotation = lib.get_rotation(station_conf["network_name"])

    def play_count(row):
        r = rotation.get(row["realpath"])
        return int(r["play_count"]) if r else 0

    # In-pass play tally so we don't keep picking the same min-count
    # file when the rotation table hasn't been credited yet.
    scheduled_extra: dict = {}

    def effective_count(row):
        return play_count(row) + scheduled_extra.get(row["realpath"], 0)

    bumps_enabled = bool(station_conf.get("playlist_bumps_enabled"))
    try:
        bump_cadence_min = int(
            station_conf.get("playlist_bump_cadence_minutes") or 0
        )
    except (TypeError, ValueError):
        bump_cadence_min = 0
    bump_cadence_seconds = max(0, bump_cadence_min * 60)
    bump_dir = (
        station_conf.get("bump_dir")
        if bumps_enabled and bump_cadence_seconds else None
    )

    last_bump_end = start_dt - datetime.timedelta(
        seconds=bump_cadence_seconds
    )

    cursor = start_dt
    scheduled_count = 0
    bumps_count = 0
    max_blocks = 100_000  # sanity cap
    new_blocks: list = []

    # In-flight override-pick tracking (per V2 picker contract: see
    # generator.py's analogous logic). LRU-tiebreak via the historical
    # window read below.
    override_picks_in_flight: dict = {}

    # Pre-fetch override start times in the window. Playlist's
    # variable-length cursor walk can JUMP OVER an override start
    # time (e.g. cursor=20:24, next-video=42m → cursor jumps to
    # 21:06, missing a 21:00 override). Standard's fixed
    # schedule_increment walk doesn't have this problem. Snap
    # forward when needed.
    override_starts = _collect_override_starts_in_window(
        station_conf["network_name"], start_dt, end_dt,
    )

    def _next_override_at_or_after(when):
        for s in override_starts:
            if s >= when:
                return s
        return None

    while cursor < end_dt and scheduled_count < max_blocks:
        next_ovr = _next_override_at_or_after(cursor)
        remaining_to_override: Optional[float] = None
        if next_ovr is not None and next_ovr > cursor:
            remaining_to_override = (next_ovr - cursor).total_seconds()
            if remaining_to_override <= 0:
                remaining_to_override = None

        # Override window?
        override_block = _build_playlist_override_block(
            station_conf, cursor, override_picks_in_flight,
        )
        if override_block is not None:
            new_blocks.append(override_block)
            cursor = override_block.end_time
            scheduled_count += 1
            # Reset bump cadence so we don't bump immediately on
            # resume after the override.
            last_bump_end = cursor
            continue

        # Bump injection?
        if bump_dir and (
            (cursor - last_bump_end).total_seconds() >= bump_cadence_seconds
        ):
            bump = None
            try:
                if catalog and hasattr(catalog, "find_bump"):
                    # Cap the bump duration so it can't itself run past
                    # end_dt.
                    cap = (end_dt - cursor).total_seconds()
                    if cap > 1:
                        bump = catalog.find_bump(
                            cap, cursor, None, bump_tag=bump_dir,
                        )
            except Exception as ex:  # noqa: BLE001
                _l.debug("playlist bump lookup failed (non-fatal): %s", ex)
            if bump is not None and bump.duration > 0:
                bend = _end_after(cursor, bump.duration)
                if bend <= end_dt:
                    bblock = LiquidBlock(
                        bump, cursor, bend,
                        title=bump.title or "Bump",
                    )
                    bblock.plan = [BlockPlanEntry(
                        bump.path, 0, bump.duration,
                        content_type=getattr(bump, "content_type", "bump"),
                        media_type=getattr(bump, "media_type", "video"),
                    )]
                    new_blocks.append(bblock)
                    cursor = bend
                    last_bump_end = cursor
                    bumps_count += 1
                    scheduled_count += 1
                    continue

        # Pick from least-played cohort (random within cohort →
        # equal-distribution-over-time as min advances).
        min_count = min(effective_count(r) for r in pool)
        cohort = [r for r in pool if effective_count(r) == min_count]
        pick = random.choice(cohort)

        ce = _SC._library_row_to_catalog_entry(pick, rotation)
        natural_duration_s = float(pick["duration"])

        # If an override is coming up and this video would cross its
        # start time, truncate the video so the override fires exactly
        # on schedule. Design decision (2026-05-04): an override beats
        # the scheduled content and starts exactly at its set time.
        duration_s = natural_duration_s
        if (remaining_to_override is not None
                and natural_duration_s > remaining_to_override):
            duration_s = remaining_to_override
            _l.debug(
                "playlist: truncated %s from %.1fs to %.1fs to honor "
                "override at %s",
                ce.path, natural_duration_s, duration_s, next_ovr,
            )

        block_end = _end_after(cursor, duration_s)
        block = LiquidBlock(
            ce, cursor, block_end,
            title=ce.title or pick.get("title"),
        )
        # Single-entry plan with NATURAL duration for seek semantics
        # — the block's end_time reflects the (possibly-truncated)
        # air time, but the plan entry's duration is the file's full
        # natural duration so the player can mid-cut correctly.
        block.plan = [BlockPlanEntry(
            ce.path, 0, natural_duration_s,
            content_type=ce.content_type or "feature",
            media_type=getattr(ce, "media_type", "video"),
        )]
        new_blocks.append(block)
        cursor = block_end
        scheduled_extra[pick["realpath"]] = (
            scheduled_extra.get(pick["realpath"], 0) + 1
        )
        scheduled_count += 1

    if new_blocks:
        LiquidAPI.add_blocks(station_conf, new_blocks)
    _l.info(
        "playlist station %r: generated %d blocks (%d bumps) across %s → %s",
        station_conf.get("network_name"),
        scheduled_count, bumps_count,
        start_dt, cursor,
    )


def _collect_override_starts_in_window(
    station_name: str,
    start_dt: datetime.datetime,
    end_dt: datetime.datetime,
) -> list:
    """Walk each calendar day in [start_dt, end_dt) and collect the
    absolute datetime of every enabled override that starts in the
    window. Sorted ascending. Returns [] on any error (non-fatal:
    overrides just won't be snapped onto)."""
    starts: list = []
    try:
        from krevon.programming_io import ProgrammingIO
        prog = ProgrammingIO()
        day = start_dt.date()
        end_day = end_dt.date()
        while day <= end_day:
            at = datetime.datetime.combine(day, datetime.time(0, 0))
            # Tolerance big enough to catch any time of day on this
            # calendar date.
            day_overrides = prog.find_overrides_starting_at(
                station_name, at,
                tolerance_minutes=24 * 60,
            )
            for ov in day_overrides:
                hh_mm = ov.get("start_time") or ""
                try:
                    h, m = hh_mm.split(":")
                    ovr_dt = datetime.datetime.combine(
                        day, datetime.time(int(h), int(m)),
                    )
                except Exception:
                    continue
                if start_dt <= ovr_dt < end_dt:
                    starts.append(ovr_dt)
            day = day + datetime.timedelta(days=1)
        starts.sort()
    except Exception as ex:  # noqa: BLE001
        _l.debug("playlist override pre-fetch failed (non-fatal): %s", ex)
    return starts


def _build_playlist_override_block(
    station_conf: dict,
    current_mark: datetime.datetime,
    override_picks_in_flight: dict,
):
    """Playlist-native override block builder. Mirrors V2's standard-
    path override picker but skips `block.make_plan(catalog)` —
    playlist blocks have no commercials/bumps wrapping (those would
    need a populated catalog the playlist station typically doesn't
    have). Returns a LiquidBlock with a single-entry plan, or None
    if no override applies / picker found nothing.
    """
    try:
        from krevon.programming_io import ProgrammingIO
        from krevon.programming.picker import pick_for_slot
    except Exception as e:
        _l.debug("Programming overlay imports failed: %s", e)
        return None

    # Lookup with small tolerance — caller already snapped cursor to
    # the override start, so exact match should work; tolerance is
    # defensive.
    try:
        overrides = ProgrammingIO().find_overrides_starting_at(
            station_conf["network_name"], current_mark,
            tolerance_minutes=1,
        )
    except Exception as e:
        _l.warning(
            "Playlist override lookup failed for %s @ %s: %s",
            station_conf["network_name"], current_mark, e,
        )
        return None
    if not overrides:
        return None
    override = overrides[0]
    if override["source_type"] != "tag_pool":
        _l.warning(
            "Playlist override %d has source_type=%s; skipping",
            override["id"], override["source_type"],
        )
        return None

    duration_min = override["duration_minutes"]
    end_time = current_mark + datetime.timedelta(minutes=duration_min)
    slot_seconds = duration_min * 60

    # LRU tie-break: track in-flight picks across this generation
    # pass + seed from already-committed liquid_blocks within the
    # repeat window. Same logic V1 used (mirrored from V2's standard
    # path picker fix).
    min_days = int(override.get("min_days_between_repeats") or 7)
    recent: dict = dict(override_picks_in_flight)
    try:
        lo = (current_mark - datetime.timedelta(days=min_days)).strftime(
            "%Y-%m-%d %H:%M:%S")
        hi = (current_mark + datetime.timedelta(days=min_days)).strftime(
            "%Y-%m-%d %H:%M:%S")
        with connect_db(LiquidIO().db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT plan_json, start_time FROM liquid_blocks "
                "WHERE station = ? AND override_id IS NOT NULL "
                "AND start_time >= ? AND start_time <= ?",
                (station_conf["network_name"], lo, hi),
            )
            for (pj, start_str) in cur.fetchall():
                if not pj or not start_str:
                    continue
                try:
                    plan = json.loads(pj)
                    block_dt = datetime.datetime.fromisoformat(start_str)
                except Exception:
                    continue
                if isinstance(plan, list) and plan and isinstance(plan[0], dict):
                    p = plan[0].get("path")
                    if p:
                        prev = recent.get(p)
                        if prev is None or block_dt > prev:
                            recent[p] = block_dt
            cur.close()
    except Exception as exc:
        _l.debug("override-picks history load failed: %s", exc)

    content = pick_for_slot(
        tag_name=override["source_ref"],
        slot_duration_seconds=slot_seconds,
        when=current_mark,
        min_days_between_repeats=min_days,
        recent_picks=recent,
        station_name=station_conf.get("network_name"),
    )
    if content is not None:
        override_picks_in_flight[content.path] = current_mark
    if content is None:
        _l.warning(
            "Playlist override %d: pool '%s' produced nothing for %s",
            override["id"], override["source_ref"], current_mark,
        )
        return None

    title = override.get("label") or content.title

    block = LiquidBlock(
        content=content,
        start_time=current_mark,
        end_time=end_time,
        title=title,
        break_strategy="standard",
        break_info=None,
    )
    # Single-entry plan, same shape as a regular playlist video.
    block.plan = [BlockPlanEntry(
        content.path, 0, slot_seconds,
        content_type=getattr(content, "content_type", "feature"),
        media_type=getattr(content, "media_type", "video"),
    )]
    # Carry override metadata so put_liquid_blocks persists override_id
    # correctly (airtime_credit_agent's tag-vs-catalog dispatch + v2
    # consumers depend on this).
    block._override_id = override["id"]
    block._override_source_type = override["source_type"]
    block._override_source_ref = override["source_ref"]
    return block
