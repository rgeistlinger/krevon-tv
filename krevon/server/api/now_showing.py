"""HTTP API for the guide channel's "now showing" rotation.

Single endpoint:

    GET /system/now-showing

Returns a list of stations and what's currently airing on each — but
*only* stations where the currently-airing item has rich metadata
(TMDB-fetched OR manually-overridden, both stored in the same
catalog_entries columns). The guide channel's top-half rotation
cycles through this list.

Why this shape rather than "all stations" with the player filtering
client-side:

- Every player (Linux Tk, Mac SwiftUI, future) should rotate over
  the same set in the same order. Putting the filter on the server
  guarantees consistency.
- The "current item within a 1-hour block that contains a 30-min
  show" lookup needs LiquidManager's get_play_point logic. Reusing
  it here means clients don't reimplement schedule arithmetic.
- Skipping non-standard stations (web, guide) AND skipping
  bumps/commercials is one shared decision point.

Cache: we compute fresh on every request. The work is one
get_play_point call + one catalog row lookup per station — cheap
even with 20 stations. Staleness avoidance at block-boundary
crossings matters more than peak load.
"""

from __future__ import annotations

import datetime
import logging
import os
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Request

from krevon import db_util, first_aired_io, show_poster_cache
from krevon.liquid_manager import (
    LiquidManager,
    ScheduleNotFound,
    ScheduleQueryNotInBounds,
)
from krevon.server.api._master_proxy import proxy_get_to_master_if_player
from krevon.station_manager import StationManager


def _db_path() -> str:
    """Honor server_conf.db_path if set; fall back to the canonical
    location used by backup_manager / catalog_io. Mirrors the same
    helper system_health uses so all DB readers stay consistent if
    the deploy ever points db_path elsewhere."""
    try:
        return StationManager().server_conf.get("db_path") or "runtime/krevon_fluid.db"
    except Exception:
        return "runtime/krevon_fluid.db"

router = APIRouter(prefix="/system", tags=["now-showing"])
_log = logging.getLogger("Krevon.now_showing")

# TMDB serves stills as relative paths like "/abc123.jpg". Compose
# absolute URLs at this base; w780 is roughly 1280x720 at 16:9 which
# fits a typical guide top-half nicely without being wasteful.
TMDB_STILL_BASE = "https://image.tmdb.org/t/p/w780"

# An item counts as "having useful TMDB data" if at least ONE of these
# fields is populated. We don't require all of them — a show with
# a title and overview but no still is still worth showing.
_REQUIRED_ANY = ("show_title", "episode_title", "episode_overview", "episode_still_path")


# In-process TTL cache for the now-showing response. The dashboard
# polls every 15s on each open browser tab; without caching, every
# tab on every device pays the full station-by-station scan cost.
# 5s TTL keeps the data fresh enough that operators see plan changes
# inside one polling interval, while still amortizing scans across
# concurrent tabs and rapid back-to-back fetches. Module-level dict
# is fine — uvicorn runs single-process by default for this app.
import asyncio
import threading as _threading
_NOW_SHOWING_CACHE_TTL_SECONDS = 5.0
_now_showing_cache: Dict[str, Any] = {"at": 0.0, "value": None}
_now_showing_cache_lock = _threading.Lock()
# Coalesce concurrent cache-miss recompute attempts behind one async
# lock so N parallel pollers fan-in to a single upstream build.
# Without this, every cache miss kicks off the full DB walk in
# parallel. See get_now_showing() + 2026-05-11 incident notes.
_now_showing_recompute_lock = asyncio.Lock()


@router.get("/now-showing")
async def get_now_showing(request: Request):
    """Return the rotation list. See module docstring for shape.

    Players proxy to master so the dashboard's channel grid + Now
    Playing rail show network-wide state, including channels the
    player itself doesn't run (master-only stations) and respecting
    master's adult/visibility filters.
    """
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied

    # Fast-path: serve the cached response if it's fresh enough. Cuts
    # per-tab dashboard latency (12+ stations × DB round trip) to a
    # single dict copy when multiple tabs / devices poll within the
    # same 5s window.
    import time as _time
    now_ts = _time.time()
    with _now_showing_cache_lock:
        cached = _now_showing_cache["value"]
        if cached is not None and (now_ts - _now_showing_cache["at"]) < _NOW_SHOWING_CACHE_TTL_SECONDS:
            return cached

    # Cache miss. Coalesce concurrent recompute attempts behind one
    # async lock + run the sync work in asyncio.to_thread so the
    # event loop stays free. Mirrors the proven pattern in /summary
    # (see summary.py). Hardening from 2026-05-11 incident — the
    # original cache check was correct but the recompute path was
    # un-coalesced, so N concurrent cache misses could each run the
    # full DB walk in parallel and block the event loop.
    async with _now_showing_recompute_lock:
        with _now_showing_cache_lock:
            cached = _now_showing_cache["value"]
            if cached is not None and (_time.time() - _now_showing_cache["at"]) < _NOW_SHOWING_CACHE_TTL_SECONDS:
                return cached
        return await asyncio.to_thread(_build_now_showing_payload)


# ----------------------------------------------------------------------
# Music-video info strap state — drives the MTV-style lower-third overlay
# on ALL THREE surfaces (web Watch TV, Linux on-device, Mac). Krevon is a
# broadcast model: every viewer of a channel sees the same item at the same
# wall-clock instant, so ONE server-computed "show strap X now" answer is
# correct for everyone — no per-client timing. Clients poll this and
# composite the cached strap PNG during the first + last N seconds of a
# classified music video.
# ----------------------------------------------------------------------

# Strap display windows, in seconds of ITEM elapsed (viewer-relative once
# the client's HLS lag is subtracted). Intro is delayed a few seconds so it
# never bleeds onto the previous clip across a boundary, and shows for a
# classic ~12s; outro covers the final 12s. Tuned 2026-05-31.
_MV_STRAP_INTRO_START = 3.0
_MV_STRAP_INTRO_END = 15.0
_MV_STRAP_OUTRO = 12.0


def _resolve_uuid_for_path(path: str, conn=None) -> Optional[str]:
    """library_entries.uuid for a plan item's path (by realpath OR media-
    relative path, like get_music_video_info). None if not found."""
    if not path:
        return None

    def _q(c) -> Optional[str]:
        cur = c.cursor()
        cur.execute(
            "SELECT uuid FROM library_entries WHERE realpath = ? OR path = ? "
            "LIMIT 1", (path, path))
        row = cur.fetchone()
        cur.close()
        return row[0] if row else None

    try:
        if conn is not None:
            return _q(conn)
        with db_util.connect_db(_db_path()) as c:
            return _q(c)
    except Exception:  # noqa: BLE001
        return None


def _build_mv_strap_state(network_name: str,
                          when: datetime.datetime) -> Dict[str, Any]:
    """What music-video strap (if any) the channel should be showing right
    now. Returns {show, ...}: show=True only when the current plan item is a
    classified music video AND we're within the first or last N seconds of
    it (driven by the schedule clock). Always returns a dict."""
    off = {"show": False}
    liquid = LiquidManager()
    try:
        pp = liquid.get_play_point(network_name, when)
    except Exception:  # noqa: BLE001  (ScheduleNotFound etc.)
        return off
    if pp is None:
        return off
    try:
        item = pp.plan[pp.index]
    except (AttributeError, IndexError, TypeError):
        return off
    path = getattr(item, "path", None)
    dur = float(getattr(item, "duration", 0) or 0)
    elapsed = float(getattr(pp, "offset", 0) or 0)
    if not path or dur <= 0:
        return off
    # Only music videos get a strap. get_music_video_info is override-aware
    # (manual mv_override wins) and returns None for non-music-video items.
    from krevon.library_io import LibraryIO
    info = LibraryIO().get_music_video_info(path)
    if not info:
        return off
    uuid = _resolve_uuid_for_path(path)
    if not uuid:
        return off
    in_intro = _MV_STRAP_INTRO_START <= elapsed <= _MV_STRAP_INTRO_END
    in_outro = elapsed >= (dur - _MV_STRAP_OUTRO)
    return {
        "show": bool(in_intro or in_outro),
        "uuid": uuid,
        "strap_url": f"/library/entries/{uuid}/mv-strap.png",
        "phase": "intro" if in_intro else ("outro" if in_outro else None),
        "elapsed": round(elapsed, 1),
        "duration": round(dur, 1),
        "artist": info.get("artist"),
        "title": info.get("title"),
    }


@router.get("/now-showing/strap")
async def now_showing_strap(network_name: str, request: Request,
                            lag: float = 0.0):
    """Current music-video strap state for a channel (broadcast clock).
    Polled by every player surface; players overlay the strap PNG when
    `show` is true. Players proxy to master so the schedule-clock answer
    is authoritative + consistent across the fleet.

    `lag` = seconds the CLIENT is behind the live edge (HLS buffer
    latency). We evaluate the schedule at (now - lag) so the strap tracks
    what the viewer is actually seeing, not master's live edge — otherwise
    the intro bleeds onto the previous clip's tail by the buffer depth.
    Clamped to [0, 120]."""
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied
    lag = max(0.0, min(float(lag or 0.0), 120.0))
    when = datetime.datetime.now() - datetime.timedelta(seconds=lag)
    return await asyncio.to_thread(_build_mv_strap_state, network_name, when)


def _build_now_showing_payload() -> Dict[str, Any]:
    """Synchronous build of the /system/now-showing response. Runs
    inside asyncio.to_thread so it doesn't block the event loop.
    Cache fill happens at the end so the next caller within the TTL
    window gets the result without re-doing the walk.
    """
    now = datetime.datetime.now()
    out: List[Dict[str, Any]] = []

    try:
        stations = StationManager().stations
    except Exception as e:
        _log.warning("StationManager unavailable for /now-showing: %s", e)
        return {"now": [], "generated_at": now.isoformat(timespec="seconds")}

    liquid = LiquidManager()

    # Sort stations by channel_number ascending so rotation order is
    # predictable (matches what the user would expect when channel-
    # surfing in order).
    sorted_stations = sorted(
        stations,
        key=lambda s: s.get("channel_number") or 9999,
    )

    # Open one DB connection for the entire scan. _lookup_catalog_row
    # accepts an optional `conn` so all per-station queries reuse it
    # instead of paying open/close overhead per channel. Dominant
    # dashboard latency cost was 12+ × per-call connect; this folds
    # them into one. (2026-05-08 performance pass.)
    try:
        with db_util.connect_db(_db_path()) as conn:
            for station in sorted_stations:
                # Skip non-schedule station types: web channels, Guide
                # itself, streaming, etc. They don't have a "currently
                # airing show" in the same sense and would dilute the
                # rotation. Both `standard` and `playlist` carry real
                # schedule blocks via liquid_blocks → both are
                # includable here.
                if station.get("network_type") not in ("standard", "playlist"):
                    continue
                if not station.get("_has_schedule"):
                    continue
                # A hidden channel isn't in the guide's grid, so its show
                # isn't in the rotation above it either (2026-12-06); nor
                # one marked adult (the same check as Live TV's list).
                if station.get("hidden") or \
                        (station.get("category") or "").lower() == "adult":
                    continue

                name = station.get("network_name")
                if not name:
                    continue

                try:
                    entry = _resolve_current_entry(liquid, name, now, conn=conn)
                except (ScheduleNotFound, ScheduleQueryNotInBounds) as e:
                    # Expected during:
                    #   * a station-config reload window (LiquidManager's
                    #     borg-singleton schedules dict transiently has
                    #     no entry for the station being reloaded — fires
                    #     ScheduleNotFound for the ~10-second window
                    #     between reload start and schedule rehydration)
                    #   * a regen that hasn't extended past `now` yet
                    #     (ScheduleQueryNotInBounds — schedule exists but
                    #     `now` falls outside [start_time, end_time])
                    # Neither is operator-actionable; downgrade to DEBUG
                    # so admin dashboards don't blast WARNINGs every poll
                    # tick during routine config saves.
                    _log.debug("now-showing lookup for %s skipped: %s", name, e)
                    continue
                except Exception as e:
                    # Anything else IS unexpected — keep at WARNING.
                    _log.warning("now-showing lookup for %s failed: %s", name, e)
                    continue
                if entry is None:
                    continue

                out.append({
                    "channel_number": station["channel_number"],
                    "network_name": name,
                    **entry,
                })
    except Exception as e:
        _log.warning("now-showing DB scan failed: %s", e)

    response = {
        "now": out,
        "generated_at": now.isoformat(timespec="seconds"),
    }
    import time as _time
    with _now_showing_cache_lock:
        _now_showing_cache["value"] = response
        _now_showing_cache["at"] = _time.time()
    return response


def _resolve_current_entry(
    liquid: LiquidManager,
    network_name: str,
    when: datetime.datetime,
    conn=None,
) -> Optional[Dict[str, Any]]:
    """Return the rich-metadata block for the network's currently-
    airing item, or None if nothing playable + tagged is on right now.

    Walks the schedule via get_play_point, identifies the current
    plan item (handling 1-hour blocks containing multiple shows),
    skips bumps + commercials, then looks up the catalog row for the
    item's path and returns its TMDB-or-override data.
    """
    play_point = liquid.get_play_point(network_name, when)
    if play_point is None:
        return None

    # PlayPoint.plan is a list of BlockPlanEntry; PlayPoint.index is
    # which one is currently playing within that list.
    try:
        item = play_point.plan[play_point.index]
    except (AttributeError, IndexError):
        return None

    # If we're mid-commercial-break (or a bump), we still want this
    # channel represented in the rotation — the user is "watching X"
    # even during commercials inside X. Find the surrounding feature
    # item by walking the plan: backwards first (the show this break
    # is INSIDE), then forwards (the show about to start, in the rare
    # case where the block opens with a long bump).
    in_commercial_break = False
    # "carryover" = the last minutes of the previous block's episode
    # opening this block (overrun ladder, 2026-10-06): it IS that show.
    if item.content_type not in ("feature", "carryover"):
        in_commercial_break = True
        feature_item = _find_surrounding_feature(play_point.plan, play_point.index)
        if feature_item is None:
            # Block contains zero feature items — nothing meaningful
            # to show. Truly skip this channel for now.
            return None
        item = feature_item

    catalog_row = _lookup_catalog_row(network_name, item.path, conn=conn)
    if catalog_row is None:
        return None

    # Movie shape: library row with title/description/image_url but
    # no TV-episode fields (show_title, episode_title, etc). Map
    # movie fields into the TV-shaped response so existing clients
    # render them without code changes:
    #     show_title    ← title       (the movie name shows large)
    #     episode_title ← release_year ("1994")
    #     episode_overview ← description
    #     episode_still_path ← (none — image comes from image_url)
    #     show_poster_url ← image_url (the TMDB CDN poster)
    # Detection: no show_title, but we have a title and an image_url
    # of any kind. The is_movie flag in the response lets clients
    # later style movies differently if they want.
    is_movie = False
    if (not catalog_row.get("show_title")
            and catalog_row.get("title")
            and (catalog_row.get("image_url") or catalog_row.get("description"))):
        is_movie = True
        catalog_row = {
            **catalog_row,
            "show_title":     catalog_row.get("title"),
            "episode_title":  catalog_row.get("release_year") or "",
            "episode_overview": catalog_row.get("description"),
            "season_number":  None,
            "episode_number": None,
            # episode_still_path stays None for movies — Mac/Linux/web
            # check show_poster_url next, which we'll set from
            # image_url below in the existing code path.
        }

    # Filter out anything without at least one useful field. Shows
    # without TMDB enrichment AND without a manual override get
    # skipped — that's "no data to show in the top half."
    if not any(catalog_row.get(f) for f in _REQUIRED_ANY):
        return None

    air_date = catalog_row.get("episode_air_date")
    # NEW badge uses our IN-UNIVERSE first-aired-on-this-station rule,
    # NOT the real-world TMDB air date. See first_aired_io.py for
    # the rationale (1980s/90s cable universe metaphor — episodes
    # are NEW to the channel, not new to broadcast history).
    try:
        realpath = os.path.realpath(item.path)
    except Exception:
        realpath = item.path
    is_new_value = first_aired_io.is_new(network_name, realpath, when)
    # episode_still_path may be either:
    #   - a TMDB partial path like "/qDY01...jpg" (auto-enriched), OR
    #   - a fully-qualified URL like "https://..." or "/library/...",
    #     stored when the user uploads a custom still or pastes one in
    #     the metadata editor.
    # Only prepend TMDB_STILL_BASE in the partial-path case so an
    # uploaded URL doesn't get mangled into TMDB+library nonsense.
    still_path = catalog_row.get("episode_still_path")
    if not still_path:
        still_url = None
    elif still_path.startswith("http://") or still_path.startswith("https://") or still_path.startswith("/library/"):
        still_url = still_path
    else:
        still_url = f"{TMDB_STILL_BASE}{still_path}"

    # Movies don't have episode_still_path — they're not TV episodes.
    # Use the TMDB backdrop (16:9 landscape art) as the still_url so
    # the on-TV guide top panel and any other consumer that expects a
    # landscape hero image gets one. Falls through to show_poster_url
    # (= the portrait poster) below if the movie has no backdrop in
    # TMDB. 2026-05-09: introduced after the on-TV guide was
    # cropping movie posters when an override was active.
    if is_movie and not still_url:
        backdrop = catalog_row.get("movie_backdrop_path")
        if backdrop:
            # TMDB's address, or the master's copy of it when there is one.
            from krevon.tmdb_image_cache import local_url_for
            still_url = local_url_for(backdrop)

    # Show-poster fallback. ~23% of TMDB-enriched episodes lack a
    # per-episode still (e.g. Caroline in the City S1E15). Show-level
    # posters basically always exist on TMDB, so we use the show
    # poster as a second-tier fallback before the placeholder. The
    # cache module fetches once per show and persists, so this is
    # cheap on the hot path.
    #
    # Movies: skip the per-show TMDB cache lookup and use the
    # library's image_url directly (it's the movie's own poster CDN
    # URL, set by the library scanner from TMDB cache or sibling
    # local file).
    show_poster_url: Optional[str] = None
    if is_movie:
        from krevon.tmdb_image_cache import local_url_for
        show_poster_url = local_url_for(catalog_row.get("image_url"))
    else:
        tmdb_show_id = catalog_row.get("tmdb_show_id")
        if tmdb_show_id:
            try:
                poster_path = show_poster_cache.get_poster_path(int(tmdb_show_id))
                if poster_path:
                    show_poster_url = f"{TMDB_STILL_BASE}{poster_path}"
            except Exception as e:
                _log.warning("show poster lookup for %s failed: %s", tmdb_show_id, e)

    # If we ended up with NEITHER an episode still nor a show poster,
    # skip this entry entirely. The 📺 placeholder render that would
    # otherwise show triggered a visual artifact in the grid below
    # on Mac (bug report: flickering color on the grid sides
    # when the placeholder was on screen). Skipping is cleaner than
    # chasing the SwiftUI render bug — and an entry with no visual
    # at all is a poor rotation slot anyway. Typically applies to
    # shows with no TMDB enrichment + no manual override that
    # happens to have a show_title set.
    if not show_poster_url and not is_movie:
        # The show's own poster in the library: one set by hand, or a
        # show with no TMDB match. Without this a server with no TMDB
        # key reported nothing, so a TV's tune-in banner showed the
        # channel but never the show (2026-12-03).
        show_poster_url = catalog_row.get("show_poster_url") or None
    if not still_url and not show_poster_url:
        return None

    return {
        "show_title": catalog_row.get("show_title"),
        "episode_title": catalog_row.get("episode_title"),
        "episode_overview": catalog_row.get("episode_overview"),
        "episode_air_date": air_date,
        "episode_still_path": still_path,
        "episode_still_url": still_url,
        "show_poster_url": show_poster_url,
        "season_number": catalog_row.get("season_number"),
        "episode_number": catalog_row.get("episode_number"),
        "is_new": is_new_value,
        "metadata_source": catalog_row.get("metadata_source"),
        # Sum every plan entry's duration to give clients the total
        # block length. Combined with current_position_seconds below,
        # the dashboard's channel-grid renders a live progress bar
        # without a second round-trip to compute the schedule envelope.
        # (The original block_start field was always null because
        # PlayPoint never carried that attribute — replaced with an
        # explicit numeric pair the client can do math on directly.)
        "block_duration_seconds": int(sum(
            float(getattr(e, "duration", 0) or 0) for e in (play_point.plan or [])
        )),
        "current_position_seconds": int(getattr(play_point, "offset", 0) or 0),
        # Kept for backward compat with anything that read this field
        # before; always null today, may be repurposed later.
        "block_start": None,
        "item_path": item.path,
        # True when the current plan item is a commercial/bump and
        # we're showing the surrounding feature's metadata as a
        # stand-in. UI may want to subtly indicate this (e.g. small
        # "IN COMMERCIAL" tag), but the default render is just to
        # keep the show's info displayed so the channel doesn't
        # vanish from the rotation mid-break.
        "in_commercial_break": in_commercial_break,
        # Movie marker — clients ignore today; future polish (Mac
        # Swift, Linux Tk, web Guide) can use it to render movies
        # without "Season X Episode Y" lines, "MOVIE" badge etc.
        "is_movie": is_movie,
    }


def _find_surrounding_feature(plan, current_index: int):
    """Locate the feature item this commercial/bump sits inside.

    Walks backwards from ``current_index`` for the most recent
    feature — that's "the show currently airing, with a commercial
    break in the middle." If none found backwards (block opens with
    a long bump or commercials before the first feature), walks
    forward for the next feature — "the show about to start."

    Returns the BlockPlanEntry, or None if the entire block has no
    feature items at all (rare but possible for off-air-pattern
    blocks).
    """
    plan_list = list(plan or [])
    n = len(plan_list)
    if n == 0:
        return None
    # Backwards from just before current.
    for i in range(min(current_index, n - 1) - 1, -1, -1):
        if getattr(plan_list[i], "content_type", "") == "feature":
            return plan_list[i]
    # Forwards from just after current.
    for i in range(min(current_index, n - 1) + 1, n):
        if getattr(plan_list[i], "content_type", "") == "feature":
            return plan_list[i]
    return None


def _lookup_catalog_row(station_name: str, path: str, conn=None) -> Optional[Dict[str, Any]]:
    """Fetch the TMDB-relevant fields for a (station, path) pair.

    v1.5 dispatch: try `library_entries` first (the new source of
    truth for standard stations + PPV) keyed by realpath. Fall back
    to legacy per-station `catalog_entries` keyed by (station, path)
    for pre-migration content.

    Returns None if no row matches in either table.
    """
    # Standard TV-episode fields (shape match catalog_entries).
    tv_fields = (
        "show_title",
        "season_number",
        "episode_number",
        "episode_title",
        "episode_overview",
        "episode_air_date",
        "episode_still_path",
        "tmdb_show_id",
        "metadata_source",
    )
    # Movie-shape extras only on library_entries (catalog_entries
    # doesn't have these columns). Used by _resolve_current_entry
    # to render movies in the NowShowing card when the TV-shaped
    # fields are all NULL.
    # movie_backdrop_path is the 16:9 landscape art TMDB returns for
    # movies — strictly preferred for the on-TV guide top panel
    # (which is wider than tall, so a portrait poster gets cropped).
    movie_fields = ("title", "description", "release_year", "image_url",
                    "movie_backdrop_path", "content_type", "show_poster_url")

    # Resolve the realpath for the library lookup. liquid_blocks
    # stores paths as relative-to-cwd (e.g. "media/Movies/x.mp4");
    # library_entries' `realpath` is absolute. Compute both forms so
    # we can try realpath and the original path against the library.
    try:
        realpath = os.path.realpath(path)
    except Exception:
        realpath = path

    # Connection sharing: the caller may pass `conn` so all per-station
    # lookups in a single /now-showing request reuse one DB connection
    # instead of paying the open/close overhead per channel. (12+
    # stations × per-call connect was the dominant dashboard latency
    # cost — 2026-05-08 performance pass.) When called with
    # conn=None the function opens its own connection.
    all_fields = tv_fields + movie_fields

    def _query(c) -> Optional[Dict[str, Any]]:
        cursor = c.cursor()
        try:
            cursor.execute(
                f"SELECT {', '.join(all_fields)} FROM library_entries "
                f"WHERE realpath = ? OR path = ? LIMIT 1",
                (realpath, path),
            )
            row = cursor.fetchone()
            if row is not None:
                return {f: v for f, v in zip(all_fields, row)}
            # Legacy fallback: per-station catalog_entries.
            cursor.execute(
                f"SELECT {', '.join(tv_fields)} "
                "FROM catalog_entries WHERE station = ? AND path = ? LIMIT 1",
                (station_name, path),
            )
            row = cursor.fetchone()
            return dict(zip(tv_fields, row)) if row else None
        finally:
            cursor.close()

    try:
        if conn is not None:
            return _query(conn)
        with db_util.connect_db(_db_path()) as own:
            return _query(own)
    except Exception as e:
        _log.debug("catalog lookup (%s, %s) failed: %s", station_name, path, e)
        return None


