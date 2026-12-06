"""Server-side cities database for the weather channel's radar slide.

Backs the "nearby labeled cities on the radar map" feature globally —
operator anywhere in the world gets locally-relevant city labels
without per-deployment configuration.

Source: Natural Earth populated places (1:10m, simplified). Public
domain. ~7300 cities with population data. Self-hosted at
/static/weather/geo/cities.geojson.

The module loads the GeoJSON once on first call and serves nearby()
queries from the in-memory list. Haversine distance in km.
"""
from __future__ import annotations

import json
import math
import os
import threading
from typing import Any, Dict, List, Optional, Tuple

_lock = threading.Lock()
_cities: Optional[List[Dict[str, Any]]] = None


def _geojson_path() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(
        here, "..", "server", "static", "weather", "geo", "cities.geojson",
    ))


def _load() -> List[Dict[str, Any]]:
    global _cities
    if _cities is not None:
        return _cities
    with _lock:
        if _cities is not None:
            return _cities
        path = _geojson_path()
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        rows: List[Dict[str, Any]] = []
        for feat in data.get("features", []):
            p = feat.get("properties") or {}
            lat = p.get("latitude")
            lon = p.get("longitude")
            if lat is None or lon is None:
                continue
            rows.append({
                "name": p.get("name") or p.get("nameascii") or "",
                "lat": float(lat),
                "lon": float(lon),
                "pop_max": int(p.get("pop_max") or 0),
                "country": p.get("adm0name") or "",
                "admin1": p.get("adm1name") or "",
            })
        _cities = rows
        return _cities


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def nearby(
    lat: float,
    lon: float,
    max_km: float = 400.0,
    min_pop: int = 30_000,
    limit: int = 30,
    per_admin1_limit: int = 6,
    # 60km gives roughly one-label-width breathing room at the
    # radar's zoom-7 view (~1km/px at mid-latitudes). Tighter
    # values (30km) let metro siblings like Aurora/Joliet/Gary
    # crowd Chicago, drowning the marquee city visually.
    min_separation_km: float = 60.0,
    exclude_lat: Optional[float] = None,
    exclude_lon: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Return regional cities for the radar map.

    Two-pass selection:
      1. Filter dataset to cities within max_km and >= min_pop.
      2. Walk sorted-by-population-desc and accept each city UNLESS
         its (country, admin1) bucket has already hit per_admin1_limit.

    The per_admin1_limit cap forces geographic spread: rather than the
    label cluster collapsing onto whichever state has the most big
    cities, every state visible on the radar gets representation. Set
    to 3 by default so e.g. Indiana surfaces Indianapolis + Fort
    Wayne + Bloomington/Evansville rather than just Indianapolis.

    `exclude_lat`/`exclude_lon` lets the caller drop the home city
    out of the dataset pick (the snapshot already adds it as the
    primary marker), so the per-state cap isn't spent on a duplicate.
    """
    cities = _load()
    candidates: List[Tuple[int, float, Dict[str, Any]]] = []
    for c in cities:
        if c["pop_max"] < min_pop:
            continue
        if exclude_lat is not None and exclude_lon is not None:
            if abs(c["lat"] - exclude_lat) < 0.02 and abs(c["lon"] - exclude_lon) < 0.02:
                continue
        d_km = _haversine_km(lat, lon, c["lat"], c["lon"])
        if d_km > max_km:
            continue
        candidates.append((-c["pop_max"], d_km, c))
    candidates.sort()

    by_state: Dict[Tuple[str, str], int] = {}
    out: List[Dict[str, Any]] = []
    for _, d_km, c in candidates:
        key = (c["country"], c["admin1"])
        if by_state.get(key, 0) >= per_admin1_limit:
            continue
        # Min-separation gate: skip if this candidate sits too close
        # to an already-picked city. Walking sorted-by-pop means the
        # MORE populous of any close pair wins (Elkhart drops out
        # because South Bend is already in). Prevents on-map label
        # overlap without needing a JS-side collision-avoidance pass.
        too_close = False
        for picked in out:
            if _haversine_km(c["lat"], c["lon"], picked["lat"], picked["lon"]) < min_separation_km:
                too_close = True
                break
        if too_close:
            continue
        by_state[key] = by_state.get(key, 0) + 1
        out.append({
            "name": c["name"],
            "lat": c["lat"],
            "lon": c["lon"],
            "country": c["country"],
            "admin1": c["admin1"],
            "pop_max": c["pop_max"],
            "distance_km": round(d_km, 1),
        })
        if len(out) >= limit:
            break
    return out
