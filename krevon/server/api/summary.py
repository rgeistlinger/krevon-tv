import asyncio
import threading
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, Request

from krevon import commercials_mode as _commercials_mode
from krevon.catalog_api import CatalogAPI
from krevon.liquid_manager import LiquidManager
from krevon.server.api._master_proxy import proxy_get_to_master_if_player
from krevon.station_manager import StationManager

# Per-station overviews for the dashboard: what each channel is, how
# much programme it has, and how far its schedule reaches.
router = APIRouter(prefix="/summary", tags=["summary"])


# In-process TTL cache for the /summary response.
#
# Why this exists (2026-05-11 incident): without it, every concurrent
# client polling /summary (dashboard tabs, Mac mini, bedroom player,
# v2test sibling, any ad-hoc curl) pays the full ~3-4s station-walk
# cost. The walk runs sync code (LiquidManager + CatalogAPI calls)
# inside an `async def` handler — so each in-flight call holds the
# asyncio event loop's worker for its duration. With 3+ concurrent
# polls during a cold-boot catch-up window, the event loop can't
# drain fast enough and the server appears wedged.
#
# 5s TTL keeps the dashboard responsive (operators see plan changes
# inside one polling tick) while amortizing the walk across all
# concurrent consumers. Asyncio.Lock around recompute coalesces
# parallel cache-miss callers into one upstream walk; the rest await
# the same future.
#
# Module-level dict is fine — uvicorn runs single-process by default.
# Mirrors the pattern proven in /system/now-showing (now_showing.py).
_SUMMARY_CACHE_TTL_SECONDS = 5.0
_summary_cache: Dict[str, Any] = {"at": 0.0, "value": None}
_summary_cache_lock = threading.Lock()
_summary_recompute_lock = asyncio.Lock()


def _summary_cache_get() -> Optional[Dict[str, Any]]:
    """Return the cached summary if still fresh; else None."""
    with _summary_cache_lock:
        if _summary_cache["value"] is None:
            return None
        if time.monotonic() - _summary_cache["at"] > _SUMMARY_CACHE_TTL_SECONDS:
            return None
        return _summary_cache["value"]


def _summary_cache_put(value: Dict[str, Any]) -> None:
    with _summary_cache_lock:
        _summary_cache["at"] = time.monotonic()
        _summary_cache["value"] = value


def invalidate_summary_cache() -> None:
    """Drop the /summary cache so the next request recomputes.

    Called by schedule-write paths (regen completion, override CRUD)
    so the operator sees the new "next block" / "schedule status"
    counts immediately rather than waiting up to _SUMMARY_CACHE_TTL.
    The cache stays useful for repeated polls within the TTL —
    invalidating only on actual write events is the win.
    (Code review 2026-05-13 P1 #44.)
    """
    with _summary_cache_lock:
        _summary_cache["at"] = 0.0
        _summary_cache["value"] = None


def _adult_filter(stations):
    """Drop adult-loop stations (loop network_type + content_dir under
    library_roots.adult) unless the operator has flipped on the global
    adult_show_in_main_admin toggle. Mirrors the filter on /stations.
    """
    try:
        conf = StationManager().server_conf or {}
    except Exception:
        return stations
    if conf.get("adult_show_in_main_admin"):
        return stations
    roots = conf.get("library_roots") or {}
    adult_root = (roots.get("adult") or "").strip().rstrip("/")
    if not adult_root:
        return stations
    def _is_adult(s):
        if (str(s.get("network_type") or "")).lower() != "loop":
            return False
        cd = (s.get("content_dir") or "").strip().rstrip("/")
        if not cd:
            return False
        return cd == adult_root or cd.startswith(adult_root + "/")
    return [s for s in stations if not _is_adult(s)]


def _schedule_reach(station):
    """How far the station's schedule runs. Stations that are never
    scheduled (loop, web, guide, …) report zeros, not a lookup."""
    name = station["network_name"]
    if not station["_has_schedule"]:
        return {"network_name": name, "start": 0, "end": 0}
    return LiquidManager().get_summary_json(network_name=name)


# Copied as they are; every station has them once StationIO loaded it.
_ALWAYS_THERE = ("network_name", "channel_number", "_has_schedule")


def _station_overview(station):
    overview = {key: station[key] for key in _ALWAYS_THERE}
    overview.update({
        "hidden": station.get("hidden", False),
        # The web Guide shows loop stations the way the on-TV guide
        # does: by their guide_description, not by the placeholder
        # blocks (titled with the station's name) that fill their day.
        "network_type": station.get("network_type"),
        # Free-form blurb the Guide shows for unscheduled channels
        # (web, loop, streaming, guide).
        "guide_description": station.get("guide_description"),
        # The uploaded channel logo (master-relative path, e.g.
        # "runtime/channel_logos/news.png"): the dashboard's Now Playing
        # rail uses it as cover art for reserved channels (Guide,
        # Weather, PPV, Games, TV Shows) that have no episode art.
        "channel_logo": station.get("channel_logo"),
        # The Commercials setting (2026-12-07): the Guides draw a
        # back-to-back station's runs of one show as one cell.
        "commercials": _commercials_mode.mode_of(station),
        "catalog_summary": CatalogAPI.get_summary(station),
        "schedule_summary": _schedule_reach(station),
    })
    return overview


def _build_summary_payload() -> Dict[str, Any]:
    """The whole /summary answer, built synchronously: the async route
    runs it in a worker thread (asyncio.to_thread) and caches it, see
    the TTL cache above."""
    shown = _adult_filter(StationManager().stations)
    return {"summary_data": [_station_overview(s) for s in shown]}


@router.get("/")
async def get_summary(request: Request):
    # Players proxy to master so the dashboard channel grid reflects
    # master's adult_filter / hidden-channel decisions. Without this a
    # player would render its own local station list — which on a
    # newly-synced bedroom box has no `library_roots.adult` configured,
    # so the adult_filter is a no-op and channel 900 (Late Night)
    # leaks into the dashboard.
    proxied = await proxy_get_to_master_if_player(request)
    if proxied is not None:
        return proxied

    # TTL-cached + recompute-coalesced. Walking 21 stations + their
    # catalog + schedule summaries takes ~3-4s of sync work. Without
    # the cache, every concurrent poller paid the full cost and
    # blocked the event loop. With it, the walk runs at most once
    # per `_SUMMARY_CACHE_TTL_SECONDS` regardless of N concurrent
    # callers, and the underlying sync work runs in a worker thread
    # via `asyncio.to_thread` so the event loop stays free to serve
    # other requests during the recompute.
    cached = _summary_cache_get()
    if cached is not None:
        return cached

    # Cache miss. Coalesce concurrent recompute attempts behind one
    # async lock — first caller does the work, others await the
    # cache fill and return the fresh value.
    async with _summary_recompute_lock:
        cached = _summary_cache_get()
        if cached is not None:
            return cached
        payload = await asyncio.to_thread(_build_summary_payload)
        _summary_cache_put(payload)
        return payload

@router.get("/stations")
def get_stations():
    shown = _adult_filter(StationManager().stations)
    return {"network_names": [s["network_name"] for s in shown]}


@router.get("/schedules")
def get_schedule_summaries():
    """Schedule reach of every station, as LiquidManager reports it."""
    return {"schedule_summaries": LiquidManager().get_summary_json()}


@router.get("/schedules/{network_name}")
def get_schedule_summary(network_name: str):
    if not StationManager().station_by_name(network_name)["_has_schedule"]:
        return {"error": f"No schedule found for network {network_name}"}
    return {"schedule_summary": LiquidManager().get_summary_json(network_name=network_name)}


@router.get("/catalogs")
def get_catalog_summary():
    """Entry count per (visible) station."""
    shown = _adult_filter(StationManager().stations)
    return {"catalog_summaries": [
        {"network_name": s["network_name"], "entry_count": len(CatalogAPI.get_entries(s))}
        for s in shown
    ]}
