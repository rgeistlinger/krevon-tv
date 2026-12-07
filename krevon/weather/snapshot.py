"""Weather snapshot orchestrator + TTL cache.

Builds the full /weather/snapshot payload from Open-Meteo (current
conditions + forecast) + offline astronomy + NWS alerts (US-only,
empty elsewhere). Same cache shape as /summary: TTL'd result,
asyncio.Lock-coalesced recompute, sync provider call shipped to a
worker thread via asyncio.to_thread.

Cache TTL of 300s = 5 min. Plenty fast for the channel display, well
under Open-Meteo's free-tier rate limits.

**Provider stack reality (corrected 2026-05-13):** Open-Meteo is the
ONLY current-conditions / forecast provider; NWS and Met.no were
specced in the design doc but never built. Open-Meteo is CC-BY-4.0,
covers the globe, and is the single point of failure for the
channel. When a fetch fails the last good snapshot is kept on (up to
6 hours, marked `provider.stale`) and the fetch is tried again after
30 seconds; only with nothing good yet is the stub (`provider.ok`
false, no current conditions) served, also for 30 seconds. (Until
2026-12-06 a failed fetch replaced a good snapshot with the stub for
the whole 5 minutes: every TV's Weather channel went blank on one
Open-Meteo blip.) If
multi-provider failover is added later, it lands here as a chain in
`_build_payload_sync`. NWS alerts are a separate, US-only
augmentation — not a fallback for the main feed.
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import logging
import threading
import time
from typing import Any, Dict, Optional, Tuple

import requests

from krevon.weather import astronomy, cities
from krevon.weather.units import resolve_units as _resolve_units
from krevon.weather.providers import nws_alerts, open_meteo

_log = logging.getLogger("Krevon.weather.snapshot")


def _log_fetch_issue(what: str, e: Exception) -> None:
    """Severity-correct logging for an upstream fetch that we already handle
    gracefully (serve stale cache / empty). A transient NETWORK blip — timeout,
    connection reset, upstream 5xx, malformed JSON — is EXPECTED for a
    third-party free API and is NOT an error in our system, so it logs a clean
    one-liner at INFO (zero-warnings rule: a recoverable blip must not surface
    as a WARNING/ERROR-with-traceback). Anything else is an unexpected bug in
    OUR code path and keeps a full-traceback ERROR so it stays visible."""
    if isinstance(e, requests.exceptions.RequestException):
        _log.info("%s unavailable (%s); using stale/empty data",
                  what, type(e).__name__)
    else:
        _log.exception("%s failed unexpectedly: %s", what, e)

_CACHE_TTL_SECONDS = 300.0
# After a failed fetch: try again this soon.
_RETRY_AFTER_FAILURE_SECONDS = 30.0
# How long a good snapshot stands in for failed fetches.
_LAST_GOOD_MAX_AGE_SECONDS = 6 * 3600.0

# (payload, populated_at_monotonic). Threading.Lock for the cache
# fast-path so sync callers can also hit it safely. asyncio.Lock for
# coalescing concurrent recomputes from the async handler.
_cache_lock = threading.Lock()
_cache_payload: Optional[Dict[str, Any]] = None
_cache_at: float = 0.0
_recompute_lock = asyncio.Lock()
# The last snapshot whose fetch succeeded, and when.
_last_good: Optional[Dict[str, Any]] = None
_last_good_at: float = 0.0


def _get_cached() -> Tuple[Optional[Dict[str, Any]], float]:
    with _cache_lock:
        return _cache_payload, _cache_at


def _set_cached(payload: Dict[str, Any], expires_in: float = _CACHE_TTL_SECONDS) -> None:
    """Cache `payload`; it counts as fresh for `expires_in` seconds."""
    global _cache_payload, _cache_at
    with _cache_lock:
        _cache_payload = payload
        _cache_at = time.monotonic() - (_CACHE_TTL_SECONDS - expires_in)


def _settle(fresh: Dict[str, Any]) -> Dict[str, Any]:
    """Cache a newly built snapshot and return what to serve. A good one
    is cached for the full TTL and remembered. A failed one (Open-Meteo
    unreachable) doesn't replace a good one: the last good snapshot is
    served on, marked stale, with the new build's alerts when it has any
    (the US weather service is asked separately), and the fetch is tried
    again in 30 seconds."""
    global _last_good, _last_good_at
    provider = fresh.get("provider") if isinstance(fresh.get("provider"), dict) else {}
    if provider.get("ok", True):
        with _cache_lock:
            _last_good, _last_good_at = fresh, time.monotonic()
        _set_cached(fresh)
        return fresh
    with _cache_lock:
        good, good_at = _last_good, _last_good_at
    served = fresh
    if good is not None and time.monotonic() - good_at < _LAST_GOOD_MAX_AGE_SECONDS:
        good_provider = good.get("provider") if isinstance(good.get("provider"), dict) else {}
        served = {
            **good,
            "alerts": fresh.get("alerts") or good.get("alerts") or [],
            "provider": {**good_provider, "stale": True, "error": provider.get("error")},
        }
    _set_cached(served, expires_in=_RETRY_AFTER_FAILURE_SECONDS)
    return served


def invalidate() -> None:
    """Drop the cached snapshot. Callers: weather-config save, so the
    next /weather/snapshot fetch picks up the new lat/lon immediately
    rather than waiting for the 5-minute TTL to expire."""
    global _cache_payload, _cache_at, _last_good, _last_good_at
    with _cache_lock:
        _cache_payload = None
        _cache_at = 0.0
        # A new location: the old place's weather mustn't stand in.
        _last_good = None
        _last_good_at = 0.0


def location_is_configured() -> bool:
    """Has the owner set a weather location (Server → Features)? Saving
    that card writes latitude and longitude; until then the snapshot
    would be for the built-in default place. Used to keep the start-up
    prewarm from calling out for a location nobody chose (release review
    2026-11-28). False when the config can't be read."""
    try:
        from krevon.station_io import StationIO
        cfg = StationIO().load_main_config() or {}
        weather = (cfg.get("weather") or {}) if isinstance(cfg, dict) else {}
        return (isinstance(weather, dict)
                and weather.get("latitude") is not None
                and weather.get("longitude") is not None)
    except Exception:  # noqa: BLE001
        return False


def _load_weather_config() -> Dict[str, Any]:
    """Pull the operator's weather block from main_config.json.
    Defaults to Indianapolis so a fresh master without an explicit
    weather block still serves a working channel.

    Exceptions log at WARN (not silently — pre-2026-05-13 P2 #21
    swallowed every exception with debug-level logs, so a hand-edit
    that broke main_config.json silently rendered Indianapolis with
    no signal to the operator).

    lat/lon coercion uses try-except (P2 #22) so a non-numeric value
    in the operator's hand-edited config falls back to Indianapolis
    with a WARN instead of crashing the snapshot orchestrator.
    """
    try:
        from krevon.station_io import StationIO
        cfg = StationIO().load_main_config() or {}
    except Exception as e:
        _log.warning("load_main_config failed; using defaults: %s", e)
        cfg = {}
    weather = (cfg.get("weather") or {}) if isinstance(cfg, dict) else {}
    regional = weather.get("regional_cities")
    cleaned = None
    if regional is not None:
        cleaned = []
        for c in regional:
            try:
                cleaned.append({
                    "name": str(c["name"]),
                    "lat": float(c["lat"]),
                    "lon": float(c["lon"]),
                })
            except (KeyError, TypeError, ValueError):
                continue

    def _coerce_float(v, default, field):
        try:
            return float(v) if v is not None else default
        except (TypeError, ValueError):
            _log.warning(
                "weather config: %s=%r is not numeric — falling back to %s",
                field, v, default,
            )
            return default

    return {
        "lat": _coerce_float(weather.get("latitude"), 39.7684, "latitude"),
        "lon": _coerce_float(weather.get("longitude"), -86.1581, "longitude"),
        "label": str(weather.get("label", "Indianapolis, Indiana")),
        # Locale-aware: explicit operator toggle wins; otherwise
        # derive from the configured location's country_code.
        "units": _resolve_units(weather),
        # None = auto-derive from cities dataset; list = use as-is.
        "regional_cities": cleaned,
    }


def _build_payload_sync() -> Dict[str, Any]:
    cfg = _load_weather_config()
    started = time.monotonic()
    try:
        provider_data = open_meteo.fetch(cfg["lat"], cfg["lon"], units=cfg["units"])
        provider_ok = True
        provider_error = None
    except Exception as e:
        _log_fetch_issue("open-meteo fetch", e)
        provider_data = {}
        provider_ok = False
        provider_error = str(e)

    astro = astronomy.compute(
        cfg["lat"], cfg["lon"],
        tz_name=provider_data.get("timezone"),
    )

    # Active hazard alerts — NWS for US coordinates, empty list
    # elsewhere (graceful fallback when location is outside NWS
    # coverage). Future: add per-region providers (Met.no MetAlerts
    # for EU, BoM for AU, etc.).
    try:
        alerts = nws_alerts.fetch(cfg["lat"], cfg["lon"])
    except Exception as e:
        _log_fetch_issue("alerts fetch", e)
        alerts = []

    # Radar slide's labeled cities — server-resolved from the global
    # populated-places dataset. The home city goes first as the
    # primary marker; surrounding regional cities (sorted by
    # population) follow.
    # Population tiers for label sizing on the radar. tier 1 = home
    # (white/bold), tier 2 = major regional (>=500k pop), tier 3 =
    # standard. Drives the on-screen visual hierarchy so the eye
    # finds Chicago/Detroit before Lafayette/Elkhart.
    def _tier(pop_max: int) -> int:
        if pop_max >= 500_000:
            return 2
        return 3

    primary_name = cfg["label"].split(",")[0].strip()
    radar_cities: list = [{
        "name": primary_name,
        "lat": cfg["lat"],
        "lon": cfg["lon"],
        "primary": True,
        "tier": 1,
    }]
    try:
        primary_lower = primary_name.lower()
        for c in cities.nearby(
            cfg["lat"], cfg["lon"],
            exclude_lat=cfg["lat"], exclude_lon=cfg["lon"],
        ):
            # Dataset coords for a city are sometimes ~3-5km offset
            # from a chosen operator coord (e.g. Tokyo's dataset
            # point vs. the chosen lat/lon). Belt-and-suspenders: also
            # drop on case-insensitive name match against primary.
            if (c.get("name") or "").lower() == primary_lower:
                continue
            radar_cities.append({
                "name": c["name"],
                "lat": c["lat"],
                "lon": c["lon"],
                "primary": False,
                "tier": _tier(c.get("pop_max") or 0),
            })
    except Exception as e:
        _log.warning("radar cities resolution failed: %s", e)

    # Regional roundup slide: use operator-configured cities if set;
    # otherwise auto-derive the 4 most-populous nearby cities from
    # the same dataset so this works globally without configuration.
    regional_cfg = cfg.get("regional_cities")
    if regional_cfg is None:
        try:
            pri = primary_name.lower()
            picked = cities.nearby(
                cfg["lat"], cfg["lon"],
                exclude_lat=cfg["lat"], exclude_lon=cfg["lon"],
                # Pull a few extras so name-dedup below can drop the
                # home twin without leaving the slide under-populated.
                limit=8, per_admin1_limit=4, min_separation_km=40.0,
            )
            regional_cfg = [
                {"name": c["name"], "lat": c["lat"], "lon": c["lon"]}
                for c in picked
                if (c.get("name") or "").lower() != pri
            ][:4]
        except Exception as e:
            _log.warning("regional cities auto-derive failed: %s", e)
            regional_cfg = []

    regional = []
    if regional_cfg:
        try:
            regional = open_meteo.fetch_multi_current(
                regional_cfg, units=cfg["units"],
            )
        except Exception as e:
            _log_fetch_issue("regional cities fetch", e)

    return {
        "location": {
            "label": cfg["label"],
            "latitude": cfg["lat"],
            "longitude": cfg["lon"],
        },
        "units": provider_data.get("units"),
        "current": provider_data.get("current"),
        "daily": provider_data.get("daily") or [],
        # Tonight's own low and conditions (open_meteo._tonight), or null.
        "tonight": provider_data.get("tonight"),
        "regional": regional,
        "radar_cities": radar_cities,
        "alerts": alerts,
        "astronomy": astro,
        "provider": {
            "name": provider_data.get("provider", "open-meteo"),
            "ok": provider_ok,
            "error": provider_error,
            "fetched_at_iso": _dt.datetime.now(_dt.timezone.utc).isoformat(),
            "elapsed_seconds": round(time.monotonic() - started, 3),
        },
    }


async def get_snapshot() -> Dict[str, Any]:
    """Return a cached snapshot or recompute. Concurrent callers
    coalesce on the asyncio lock so only one upstream fetch is in
    flight at a time."""
    payload, at = _get_cached()
    if payload is not None and (time.monotonic() - at) < _CACHE_TTL_SECONDS:
        return payload

    async with _recompute_lock:
        # Re-check after acquiring the lock — another waiter may have
        # already refreshed the cache while we were queued.
        payload, at = _get_cached()
        if payload is not None and (time.monotonic() - at) < _CACHE_TTL_SECONDS:
            return payload

        fresh = await asyncio.to_thread(_build_payload_sync)
        return _settle(fresh)


def get_snapshot_sync() -> Dict[str, Any]:
    """Sync convenience for tests / CLI poking."""
    payload, at = _get_cached()
    if payload is not None and (time.monotonic() - at) < _CACHE_TTL_SECONDS:
        return payload
    return _settle(_build_payload_sync())
