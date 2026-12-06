"""Weather endpoints — snapshot + operator config.

GET /weather/snapshot — current conditions + forecast + astronomy +
regional + radar cities, cached 5min with asyncio coalesce.

GET /system/weather — operator weather config (lat/lon/label/units).
PUT /system/weather — update operator weather config; persists to
main_config.json and invalidates the snapshot cache so the next
fetch picks up the new location immediately.
"""
from __future__ import annotations

import asyncio
import json as _json
import logging
import os as _os
from typing import Any, Dict, Optional

import requests as _requests
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from krevon.auth import require_capability
from krevon.station_io import StationIO
from krevon.server.api.watch_progress import _is_player, _master_base
from krevon.weather.snapshot import get_snapshot, invalidate as invalidate_snapshot
from krevon.weather.units import resolve_units as _resolve_units
from krevon import USER_AGENT

router = APIRouter()
_log = logging.getLogger("Krevon.api.weather")


def _forward_get(path: str) -> Optional[dict]:
    """On a player, pull weather data from the MASTER instead of computing it
    locally — the master is the single source of truth, so one configured
    location drives every TV (matches the youtube / tvshows / watch-progress
    forward pattern). Weather is public, so it's a plain GET with no auth
    header. Returns None when no master_url is configured; raises on a network
    error so the caller can fall back to a LOCAL compute (a TV still shows
    weather if the master is briefly unreachable)."""
    base = _master_base()
    if not base:
        return None
    r = _requests.get(f"{base}{path}", timeout=8)
    r.raise_for_status()
    return r.json()


@router.get("/weather/snapshot")
async def weather_snapshot():
    # On a player, the master is the source of truth — forward there so every
    # TV reflects the one configured location. Fall back to a local compute
    # only if the master is briefly unreachable (so the channel never goes
    # blank). INFO on fallback, not a warning (expected + rare).
    if _is_player():
        try:
            fwd = await asyncio.to_thread(_forward_get, "/weather/snapshot")
            if fwd is not None:
                return fwd
        except Exception as e:  # noqa: BLE001
            _log.info("weather snapshot: master forward unavailable (%s); "
                      "computing locally", type(e).__name__)
    try:
        return await get_snapshot()
    except Exception as e:
        _log.exception("weather snapshot failed: %s", e)
        raise HTTPException(status_code=500, detail=f"weather snapshot failed: {e}")


# Severities that warrant a cross-channel interrupt banner on the
# players (2026-05-15: Severe + Extreme only — skips
# Moderate/Minor advisories).
_INTERRUPT_SEVERITIES = {"Severe", "Extreme"}


@router.get("/weather/active-alerts")
async def weather_active_alerts():
    """Lean feed for the players' cross-channel severe-weather
    interrupt banner. Reuses the 5-min-cached snapshot (so this
    doesn't hammer NWS) and returns only Severe/Extreme alerts with
    a stable `id` so a player can detect new/escalated alerts and
    honor a per-alert dismiss.

    `id` = short hash of event+effective+expires+area: changes when
    a genuinely different or refreshed alert is issued, stable while
    the same alert is in effect."""
    import hashlib
    # Players read the interrupt banner from the master too, so a severe-weather
    # alert for the configured location fires on every TV consistently.
    if _is_player():
        try:
            fwd = await asyncio.to_thread(_forward_get, "/weather/active-alerts")
            if fwd is not None:
                return fwd
        except Exception as e:  # noqa: BLE001
            _log.info("active-alerts: master forward unavailable (%s); "
                      "computing locally", type(e).__name__)
    try:
        snap = await get_snapshot()
    except Exception as e:  # noqa: BLE001
        _log.info("active-alerts: snapshot unavailable (%s); no alerts",
                  type(e).__name__)
        return {"alerts": []}
    out = []
    for a in (snap.get("alerts") or []):
        if (a.get("severity") or "") not in _INTERRUPT_SEVERITIES:
            continue
        sig = "|".join([
            a.get("event") or "", str(a.get("effective") or ""),
            str(a.get("expires") or ""), a.get("areaDesc") or "",
        ])
        out.append({
            "id": hashlib.sha1(sig.encode("utf-8")).hexdigest()[:16],
            "event": a.get("event") or "",
            "headline": a.get("headline") or "",
            "severity": a.get("severity") or "",
            "expires": a.get("expires"),
        })
    return {"alerts": out}


# ----------------------------------------------------------------------
# Operator weather config — backs the Weather section on the Features
# admin page. Today: location (lat/lon/label) + display units.
# regional_cities auto-derives from location when not explicitly set;
# we don't expose it in the basic UI yet (advanced operators can edit
# main_config.json directly to override).
# ----------------------------------------------------------------------


# Defaults match the snapshot module so a fresh master without any
# weather config in main_config.json still renders Indianapolis.
_DEFAULTS = {
    "latitude": 39.7684,
    "longitude": -86.1581,
    "label": "Indianapolis, Indiana",
    "units": "imperial",
}


class WeatherConfigUpdate(BaseModel):
    latitude: Optional[float] = Field(default=None, ge=-90.0, le=90.0)
    longitude: Optional[float] = Field(default=None, ge=-180.0, le=180.0)
    label: Optional[str] = Field(default=None, min_length=1, max_length=120)
    units: Optional[str] = None  # "imperial" or "metric"
    # ISO-3166 alpha-2 of the configured location. Persisted so
    # units can default locale-aware when the operator hasn't pinned
    # them with the toggle. Sent by the Features-page city picker.
    country_code: Optional[str] = Field(default=None, min_length=2,
                                        max_length=2)


@router.get(
    "/system/weather/geocode",
    dependencies=[Depends(require_capability("system.features"))],
)
def geocode_city(
    q: str = Query(..., min_length=2, max_length=80, description="city name or partial"),
    count: int = Query(8, ge=1, le=20),
):
    """Proxy to Open-Meteo's free geocoding API for the operator
    location picker on the Features admin page.

    Why master-proxied (not browser → Open-Meteo direct):
      - Single place to swap providers later (commercial Open-Meteo
        tier, Mapbox, etc.) without touching every frontend page.
      - Server-side User-Agent identifies Krevon to Open-Meteo
        consistently for log hygiene.
      - Same auth/CORS posture as every other admin endpoint.

    Returns a trimmed shape: {results: [{name, label, latitude,
    longitude, country, country_code, admin1, population}]}.
    `label` is a pre-built display string for the dropdown.
    """
    try:
        resp = _requests.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={
                "name": q,
                "count": count,
                "language": "en",
                "format": "json",
            },
            headers={"User-Agent": USER_AGENT},
            timeout=8.0,
        )
        resp.raise_for_status()
        data = resp.json()
    except _requests.RequestException as e:
        _log.warning("geocoding upstream failed: %s", e)
        raise HTTPException(status_code=502, detail=f"geocoding upstream failed: {e}")

    out = []
    for r in (data.get("results") or []):
        name = r.get("name") or ""
        admin1 = r.get("admin1") or ""
        country = r.get("country") or ""
        # "City, State, Country" with the empties collapsed. Matches
        # the on-channel label feel ("Indianapolis, Indiana").
        parts = [p for p in (name, admin1, country) if p]
        label = ", ".join(parts)
        out.append({
            "name": name,
            "label": label,
            "latitude": r.get("latitude"),
            "longitude": r.get("longitude"),
            "country": country,
            "country_code": r.get("country_code"),
            "admin1": admin1,
            "population": r.get("population"),
            "timezone": r.get("timezone"),
        })
    return {"ok": True, "results": out}


@router.get(
    "/system/weather",
    dependencies=[Depends(require_capability("system.features"))],
)
def get_weather_config() -> Dict[str, Any]:
    sio = StationIO()
    cfg = sio.load_main_config() or {}
    block = (cfg.get("weather") or {}) if isinstance(cfg, dict) else {}
    merged = dict(_DEFAULTS)
    for k in ("latitude", "longitude", "label"):
        if k in block and block[k] is not None:
            merged[k] = block[k]
    # Effective units: explicit operator toggle if set, else derived
    # from country_code (so the Features page shows what's actually
    # on screen). units_explicit lets the UI show an "Auto" state.
    merged["units"] = _resolve_units(block)
    merged["units_explicit"] = str(block.get("units") or "").lower() \
        in ("imperial", "metric")
    cc = block.get("country_code")
    if cc:
        merged["country_code"] = cc
    return {"ok": True, "weather": merged}


@router.put(
    "/system/weather",
    dependencies=[Depends(require_capability("system.features"))],
)
def put_weather_config(body: WeatherConfigUpdate) -> Dict[str, Any]:
    update = body.model_dump(exclude_none=True)
    # "auto" = clear any explicit pin so units derive locale-aware
    # from country_code. Anything else must be a valid unit system.
    clear_units = update.get("units") == "auto"
    if clear_units:
        update.pop("units", None)
    elif "units" in update and update["units"] not in ("imperial", "metric"):
        raise HTTPException(status_code=400, detail="units must be 'imperial' or 'metric'")
    if "country_code" in update:
        update["country_code"] = str(update["country_code"]).strip().upper()

    sio = StationIO()

    def _apply(cfg: Dict[str, Any]) -> None:
        existing = (cfg.get("weather") or {})
        if not isinstance(existing, dict):
            existing = {}
        # Seed lat/lon/label from the built-in defaults so the block
        # is always complete. units is DELIBERATELY NOT seeded: it's
        # only persisted when the operator explicitly toggled it (now
        # or previously) — otherwise snapshot derives it locale-aware
        # from country_code. country_code is carried like units.
        current: Dict[str, Any] = {
            "latitude": _DEFAULTS["latitude"],
            "longitude": _DEFAULTS["longitude"],
            "label": _DEFAULTS["label"],
        }
        carry = ["latitude", "longitude", "label", "country_code"]
        # Carry a prior explicit units pin UNLESS the operator just
        # chose Auto (clear_units) — then it must not survive.
        if not clear_units:
            carry.append("units")
        for k in carry:
            if k in existing and existing[k] is not None:
                current[k] = existing[k]
        new_block: Dict[str, Any] = dict(current)
        new_block.update(update)
        # Preserve operator-set regional_cities (and any future opaque
        # keys) that this basic UI doesn't manage.
        for k, v in existing.items():
            if k not in new_block:
                new_block[k] = v
        cfg["weather"] = new_block

    # update_main_config holds a process-wide RLock + uses
    # tempfile.mkstemp + os.replace so concurrent operators writing
    # to main_config.json from different endpoints can't clobber
    # each other. (P1 #19, replaces the open-coded .tmp pattern.)
    try:
        sio.update_main_config(_apply)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"failed to write main_config.json: {e}")

    # Drop the snapshot cache so the next /weather/snapshot fetch
    # picks up the new location rather than serving the previous
    # location for up to 5 minutes.
    invalidate_snapshot()

    _log.info("weather config updated: %s", list(update.keys()))
    return {"ok": True, "weather": new_block}
