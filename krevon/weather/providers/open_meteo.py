"""Open-Meteo provider — current conditions + extended forecast.

One API call gets us slides 1 (current) and 2 (5-day forecast). The
historical-records + climate-normals slides will land via additional
Open-Meteo endpoints in follow-up commits.

Provider is sync (uses `requests`). Callers should invoke from a
worker thread via `asyncio.to_thread` so the event loop isn't pinned
on network I/O. Same pattern we use for /summary's recompute.

Open-Meteo free tier: no key, global, 10k calls/day per source IP.
With our 5-minute snapshot cache that's >>> any plausible
deployment. Commercial-tier swap-in is just changing the endpoint
host + adding an `apikey` query param when we get there.
"""
from __future__ import annotations

import datetime as _dt
import logging
from typing import Any, Dict, List, Optional

import requests

from krevon import USER_AGENT

_log = logging.getLogger("Krevon.weather.open_meteo")

_BASE_URL = "https://api.open-meteo.com/v1/forecast"

# WMO weather interpretation codes → short, channel-friendly text.
# https://open-meteo.com/en/docs — `weather_code` field. Day/night
# variants collapse to the same label here; the icon layer can use
# `is_day` to pick a sun vs. moon variant.
_WMO_TEXT = {
    0: "Clear",
    1: "Mainly Clear",
    2: "Partly Cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Freezing Fog",
    51: "Light Drizzle",
    53: "Drizzle",
    55: "Heavy Drizzle",
    56: "Freezing Drizzle",
    57: "Freezing Drizzle",
    61: "Light Rain",
    63: "Rain",
    65: "Heavy Rain",
    66: "Freezing Rain",
    67: "Freezing Rain",
    71: "Light Snow",
    73: "Snow",
    75: "Heavy Snow",
    77: "Snow Grains",
    80: "Showers",
    81: "Showers",
    82: "Heavy Showers",
    85: "Snow Showers",
    86: "Heavy Snow Showers",
    95: "Thunderstorm",
    96: "Thunderstorm w/ Hail",
    99: "Severe Thunderstorm",
}


def _cond_text(code: Optional[int]) -> str:
    if code is None:
        return "—"
    return _WMO_TEXT.get(int(code), "—")


def _compass(deg: Optional[float]) -> str:
    if deg is None:
        return ""
    dirs = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
            "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return dirs[int((deg % 360) / 22.5 + 0.5) % 16]


def fetch(lat: float, lon: float, units: str = "imperial", timeout: float = 8.0) -> Dict[str, Any]:
    """Fetch + normalize current conditions + 5-day forecast.

    Returns a provider-neutral dict; the snapshot orchestrator merges
    this with astronomy + alerts into the final /weather/snapshot
    payload. Raises on HTTP failure; caller is expected to catch and
    serve a stale-cache or error response."""
    temp_unit = "fahrenheit" if units == "imperial" else "celsius"
    wind_unit = "mph" if units == "imperial" else "kmh"
    precip_unit = "inch" if units == "imperial" else "mm"
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": ",".join([
            "temperature_2m",
            "relative_humidity_2m",
            "apparent_temperature",
            "is_day",
            "weather_code",
            "cloud_cover",
            "pressure_msl",
            "wind_speed_10m",
            "wind_direction_10m",
            "wind_gusts_10m",
            "visibility",
            "dew_point_2m",
        ]),
        "daily": ",".join([
            "weather_code",
            "temperature_2m_max",
            "temperature_2m_min",
            "sunrise",
            "sunset",
            "precipitation_sum",
            "precipitation_probability_max",
        ]),
        "temperature_unit": temp_unit,
        "wind_speed_unit": wind_unit,
        "precipitation_unit": precip_unit,
        # 6 days = today + 5 future. The extended forecast slide
        # skips today (current conditions covers it) and renders the
        # remaining 5.
        "forecast_days": 6,
        # Hourly, for tonight's low and conditions (_tonight); two days
        # covers tonight from any hour.
        "hourly": "temperature_2m,weather_code",
        "forecast_hours": 48,
        "timezone": "auto",
    }
    headers = {
        # Open-Meteo doesn't require UA, but we send one for log
        # hygiene on their side + so future commercial-tier requests
        # are recognizable.
        "User-Agent": USER_AGENT,
    }
    resp = requests.get(_BASE_URL, params=params, headers=headers, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()

    cur = data.get("current") or {}
    daily = data.get("daily") or {}

    # Visibility comes in METERS regardless of unit pref. Convert and
    # cap at the conventional "unlimited" reporting ceiling (10 mi /
    # 16 km) — Open-Meteo emits values up to ~190 km on perfectly
    # clear nights, which is technically true atmospheric visibility
    # but not what a viewer expects on a weather report.
    vis_m = cur.get("visibility")
    if vis_m is not None:
        if units == "imperial":
            vis_display = min(round(vis_m / 1609.344), 10)
            vis_unit = "mi"
        else:
            vis_display = min(round(vis_m / 1000), 16)
            vis_unit = "km"
    else:
        vis_display = None
        vis_unit = ""

    current = {
        "temperature": _round(cur.get("temperature_2m")),
        "apparent_temperature": _round(cur.get("apparent_temperature")),
        "humidity": _round(cur.get("relative_humidity_2m")),
        "dew_point": _round(cur.get("dew_point_2m")),
        "pressure_in": _press(cur.get("pressure_msl"), units),
        "wind_speed": _round(cur.get("wind_speed_10m")),
        "wind_dir_deg": cur.get("wind_direction_10m"),
        "wind_dir_compass": _compass(cur.get("wind_direction_10m")),
        "wind_gust": _round(cur.get("wind_gusts_10m")),
        "cloud_cover": _round(cur.get("cloud_cover")),
        "visibility": vis_display,
        "visibility_unit": vis_unit,
        "is_day": bool(cur.get("is_day")),
        "weather_code": cur.get("weather_code"),
        "conditions": _cond_text(cur.get("weather_code")),
    }

    days: List[Dict[str, Any]] = []
    times = daily.get("time") or []
    codes = daily.get("weather_code") or []
    his = daily.get("temperature_2m_max") or []
    los = daily.get("temperature_2m_min") or []
    sunrises = daily.get("sunrise") or []
    sunsets = daily.get("sunset") or []
    pop = daily.get("precipitation_probability_max") or []
    psum = daily.get("precipitation_sum") or []
    for i, date in enumerate(times):
        days.append({
            "date": date,
            "weather_code": _idx(codes, i),
            "conditions": _cond_text(_idx(codes, i)),
            "temp_high": _round(_idx(his, i)),
            "temp_low": _round(_idx(los, i)),
            "sunrise": _idx(sunrises, i),
            "sunset": _idx(sunsets, i),
            "precip_probability": _round(_idx(pop, i)),
            "precip_sum": _idx(psum, i),
        })

    tonight = _tonight(cur.get("time"), days, data.get("hourly") or {})

    units_meta = {
        "temperature": "°F" if units == "imperial" else "°C",
        "wind_speed": "mph" if units == "imperial" else "km/h",
        "pressure": "in" if units == "imperial" else "hPa",
        "precipitation": "in" if units == "imperial" else "mm",
        "visibility": vis_unit,
    }

    return {
        "provider": "open-meteo",
        "units": units_meta,
        "current": current,
        "daily": days,
        "tonight": tonight,
        "timezone": data.get("timezone"),
        "utc_offset_seconds": data.get("utc_offset_seconds"),
    }


def fetch_multi_current(cities, units: str = "imperial", timeout: float = 8.0):
    """Fetch current conditions for multiple cities in ONE round trip.
    Open-Meteo accepts comma-separated lat/lon and returns an array.
    Returns a list of dicts in input order (skipping any that failed).

    cities: list of {"name": str, "lat": float, "lon": float}
    """
    if not cities:
        return []
    temp_unit = "fahrenheit" if units == "imperial" else "celsius"
    wind_unit = "mph" if units == "imperial" else "kmh"
    lats = ",".join(f"{c['lat']:.4f}" for c in cities)
    lons = ",".join(f"{c['lon']:.4f}" for c in cities)
    params = {
        "latitude": lats,
        "longitude": lons,
        "current": "temperature_2m,weather_code,wind_speed_10m,wind_direction_10m",
        "temperature_unit": temp_unit,
        "wind_speed_unit": wind_unit,
        "timezone": "auto",
    }
    headers = {"User-Agent": USER_AGENT}
    resp = requests.get(_BASE_URL, params=params, headers=headers, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    # Single-city responses come back as a dict; multi-city as a list.
    rows = data if isinstance(data, list) else [data]
    out = []
    for city, row in zip(cities, rows):
        cur = (row or {}).get("current") or {}
        out.append({
            "name": city["name"],
            "lat": city["lat"],
            "lon": city["lon"],
            "temperature": _round(cur.get("temperature_2m")),
            "weather_code": cur.get("weather_code"),
            "conditions": _cond_text(cur.get("weather_code")),
            "wind_speed": _round(cur.get("wind_speed_10m")),
            "wind_dir_compass": _compass(cur.get("wind_direction_10m")),
        })
    return out


def _tonight(now_iso, days, hourly):
    """Tonight's low and conditions, from the hourly forecast: from this
    evening's sunset (or now, if later) to tomorrow's sunrise; before
    dawn, from now to this morning's sunrise. The daily rows have one
    condition per day, which is the daytime weather, and their low is
    the calendar day's (often this morning's), so "Tonight: Rain, low
    46" could describe a dry night (2026-12-06).

    Conditions: the commonest weather code of the night; precipitation
    (codes 51 and up) wins if it is forecast for at least three hours
    or a quarter of the night; ties go to the higher code. None when
    the hours or the sun times are missing.
    """
    def parse(v):
        try:
            return _dt.datetime.fromisoformat(v) if v else None
        except (TypeError, ValueError):
            return None

    times = [parse(t) for t in (hourly.get("time") or [])]
    temps = hourly.get("temperature_2m") or []
    codes = hourly.get("weather_code") or []
    if not times or not days:
        return None
    now = parse(now_iso) or times[0]
    sunrise_today = parse(days[0].get("sunrise"))
    sunset_today = parse(days[0].get("sunset"))
    sunrise_next = parse(days[1].get("sunrise")) if len(days) > 1 else None
    if now is None:
        return None
    if sunrise_today and now < sunrise_today:
        start, end = now, sunrise_today
    elif sunset_today and sunrise_next:
        start, end = max(now, sunset_today), sunrise_next
    else:
        return None
    # Every hour that overlaps the night.
    start_hour = start.replace(minute=0, second=0, microsecond=0)
    hours = [i for i, t in enumerate(times) if t is not None and start_hour <= t < end]
    lows = [temps[i] for i in hours if i < len(temps) and temps[i] is not None]
    night_codes = [codes[i] for i in hours if i < len(codes) and codes[i] is not None]
    if not lows or not night_codes:
        return None

    def commonest(cs):
        counts = {}
        for c in cs:
            counts[c] = counts.get(c, 0) + 1
        return max(counts, key=lambda c: (counts[c], c))

    wet = [c for c in night_codes if c >= 51]
    code = commonest(wet) if wet and (len(wet) >= 3 or len(wet) * 4 >= len(night_codes)) else commonest(night_codes)
    return {
        "temp_low": _round(min(lows)),
        "weather_code": code,
        "conditions": _cond_text(code),
    }


def _round(v):
    if v is None:
        return None
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return None


def _idx(lst, i):
    if not lst or i >= len(lst):
        return None
    return lst[i]


def _press(hpa, units):
    """Convert pressure_msl (hPa) → inHg for imperial; keep hPa otherwise."""
    if hpa is None:
        return None
    if units == "imperial":
        return round(float(hpa) * 0.02953, 2)
    return round(float(hpa), 1)
