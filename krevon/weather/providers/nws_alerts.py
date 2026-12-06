"""NWS (api.weather.gov) active-alerts provider.

US-only by design — NWS is a US National Weather Service API.
Outside the US it returns an empty FeatureCollection or a 4xx,
which we treat as "no alerts available for this location" and the
marquee falls back to forecast-only.

Public-domain US government data. No API key, no quotas published,
attribution not required. They DO ask for a descriptive User-Agent
including contact info — we set one with the project URL.

Run from a worker thread via asyncio.to_thread (same pattern as
the Open-Meteo provider) — `requests` is synchronous.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

import requests

from krevon import USER_AGENT

_log = logging.getLogger("Krevon.weather.nws_alerts")

_BASE = "https://api.weather.gov/alerts/active"
_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/geo+json",
}

# Severity ranking — NWS uses these literal values. Lower number =
# more urgent. Used to sort alerts so the worst one leads the
# marquee. "Unknown" treated as least urgent.
_SEVERITY_RANK = {
    "Extreme": 0,
    "Severe": 1,
    "Moderate": 2,
    "Minor": 3,
    "Unknown": 4,
}


def fetch(lat: float, lon: float, timeout: float = 8.0) -> List[Dict[str, Any]]:
    """Return a list of active alerts for (lat, lon), sorted by
    severity (most urgent first). Returns [] on any error, including
    "outside NWS coverage" — caller treats no alerts the same as
    no-coverage."""
    try:
        resp = requests.get(
            _BASE,
            params={"point": f"{lat:.4f},{lon:.4f}"},
            headers=_HEADERS,
            timeout=timeout,
        )
        if resp.status_code in (400, 404):
            # Point not in NWS coverage (e.g. non-US lat/lon).
            return []
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        _log.info("nws alerts fetch failed (non-fatal): %s", e)
        return []

    out: List[Dict[str, Any]] = []
    for feat in (data.get("features") or []):
        props = feat.get("properties") or {}
        event = (props.get("event") or "").strip()
        if not event:
            continue
        out.append({
            "event": event,
            "headline": (props.get("headline") or "").strip(),
            "description": (props.get("description") or "").strip()[:500],
            "severity": props.get("severity") or "Unknown",
            "urgency": props.get("urgency") or "Unknown",
            "certainty": props.get("certainty") or "Unknown",
            "sender": (props.get("senderName") or "").strip(),
            "effective": props.get("effective"),
            "expires": props.get("expires"),
            "areaDesc": (props.get("areaDesc") or "").strip(),
        })
    out.sort(key=lambda a: _SEVERITY_RANK.get(a["severity"], 99))
    return out
