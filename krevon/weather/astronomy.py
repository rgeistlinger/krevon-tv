"""Astronomy — sunrise / sunset / daylight / moon phase.

Pure offline compute. No APIs, no rate limits, no licensing. Uses
the `astral` library (BSD-licensed; we vendor a tiny subset of its
math if a future container slimming pass wants to drop the dep).

Sunrise/sunset is computed solar-disk-center at the horizon. The
small (~1 min) difference between astral's algorithm and Open-
Meteo's daily sunrise/sunset field is irrelevant for the channel
display — viewer-perceived sunrise is fuzzy anyway.

Moon phase: name + illumination %. The mockup's centerpiece SVG
is drawn client-side from the illumination % (0=new, 50=quarter,
100=full), so we just need the number + a friendly name.
"""
from __future__ import annotations

import datetime as _dt
import math
from typing import Any, Dict, Optional

try:
    from astral import LocationInfo
    from astral.sun import sun
    from astral.moon import phase as moon_phase_raw
    _ASTRAL_AVAILABLE = True
except Exception:  # pragma: no cover - dep not installed
    _ASTRAL_AVAILABLE = False


# astral.moon.phase returns 0..27.99 where:
#   0 = new, 7 = first quarter, 14 = full, 21 = last quarter
# Mapped to broadcast-style phase names. Boundaries chosen to give
# the three "in-between" phases reasonable spans while keeping the
# four quarter markers crisp.
def _phase_name(p: float) -> str:
    if p < 1.0 or p >= 27.0:
        return "New Moon"
    if p < 6.5:
        return "Waxing Crescent"
    if p < 7.5:
        return "First Quarter"
    if p < 13.5:
        return "Waxing Gibbous"
    if p < 14.5:
        return "Full Moon"
    if p < 20.5:
        return "Waning Gibbous"
    if p < 21.5:
        return "Last Quarter"
    return "Waning Crescent"


def _illumination_pct(p: float) -> int:
    """Approximate % illuminated of the lunar disk from age. 0 = new,
    100 = full. Symmetric around the full-moon midpoint. Not
    astronomically precise but the difference vs. observers' eyes is
    sub-percent — fine for a TV display."""
    # Normalize phase into [0, 28) cosine peaking at 14.
    frac = 0.5 * (1.0 - math.cos(math.pi * p / 14.0))
    return int(round(frac * 100))


def compute(lat: float, lon: float, tz_name: Optional[str] = None,
            when: Optional[_dt.date] = None) -> Dict[str, Any]:
    """Return sunrise/sunset/daylight/moon for the given location +
    date. If astral isn't installed, returns a stub with all-None
    fields so the channel still renders (just with em-dashes in the
    almanac column)."""
    if not _ASTRAL_AVAILABLE:
        return {"available": False}

    today = when or _dt.date.today()
    tz = tz_name or "UTC"
    try:
        loc = LocationInfo(latitude=lat, longitude=lon, timezone=tz)
        s = sun(loc.observer, date=today, tzinfo=tz)
        sunrise = s["sunrise"]
        sunset = s["sunset"]
        daylight = sunset - sunrise
        hours = int(daylight.total_seconds() // 3600)
        minutes = int((daylight.total_seconds() % 3600) // 60)
        phase = moon_phase_raw(today)
        return {
            "available": True,
            "sunrise_iso": sunrise.isoformat(),
            "sunset_iso": sunset.isoformat(),
            "daylight_seconds": int(daylight.total_seconds()),
            "daylight_label": f"{hours} hours {minutes} minutes of daylight",
            "moon_phase_name": _phase_name(phase),
            "moon_illumination_pct": _illumination_pct(phase),
            "moon_phase_age": round(phase, 2),
        }
    except Exception:
        return {"available": False}
