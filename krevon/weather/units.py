"""Locale-aware default display units for the weather channel.

The operator can always pin units explicitly via the Features-page
toggle (stored as `weather.units`). When they HAVEN'T, we derive a
sensible default from the configured location's country instead of
hardcoding imperial — a station configured for Paris should come up
in °C without anyone touching a toggle.

Only the US (and its territories) use Fahrenheit / imperial for
everyday weather. Liberia and Myanmar are sometimes cited as
imperial holdouts but both report weather in °C, so metric is the
right default everywhere outside the US bloc.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

# US + territories that use Fahrenheit / imperial for weather.
_IMPERIAL_COUNTRY_CODES = {
    "US",  # United States
    "PR",  # Puerto Rico
    "GU",  # Guam
    "VI",  # U.S. Virgin Islands
    "AS",  # American Samoa
    "MP",  # Northern Mariana Islands
}

VALID_UNITS = ("imperial", "metric")


def default_units_for_country(country_code: Optional[str]) -> str:
    """imperial for the US bloc, metric everywhere else. Unknown /
    missing country falls back to imperial for back-compat (the
    built-in default location is Indianapolis, US, and existing
    installs never stored a country_code)."""
    cc = (country_code or "").strip().upper()
    if not cc:
        return "imperial"
    return "imperial" if cc in _IMPERIAL_COUNTRY_CODES else "metric"


def resolve_units(weather_block: Dict[str, Any]) -> str:
    """Effective display units for a persisted ``weather`` config
    block. An explicit, valid ``units`` wins (operator used the
    toggle); otherwise derive from ``country_code``."""
    explicit = str((weather_block or {}).get("units") or "").strip().lower()
    if explicit in VALID_UNITS:
        return explicit
    return default_units_for_country((weather_block or {}).get("country_code"))
