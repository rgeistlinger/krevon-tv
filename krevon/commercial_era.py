"""Commercial era detection — decade tagging for the Commercial Vault.

Era-matched commercials need one thing per commercial: which **decade**
it came from, so the scheduler can pull period-appropriate ads for a
given show (a 1994 episode gets 1990s commercials). Granularity is the
DECADE, deliberately — per-year matching would starve the pool (most
years have only a handful of ads), and "a '94 show pulling a '91 Pepsi
spot" is exactly the retro-TV vibe we want.

Signal sources, in order of reliability:
  1. A 4-digit year anywhere in the filename — the dominant signal.
     Retro-commercial archivists overwhelmingly name files like
     ``1988FordProbeGTCarCommercial.mp4`` or ``EsteeLauderad1989.mp4``.
  2. A decade hint like ``80s`` / ``1990s`` when there's no explicit year
     (``80sShastaCommercials.mp4``).
  3. An explicit decade supplied by the caller — used by ingest adapters
     when the SOURCE already tells us the era (archive.org item date
     metadata, or a "best of the 80s" compilation whose split clips all
     inherit the comp's decade). This always wins over filename parsing.

Resolution tokens (480p30, 720p, 1080p, 240p15, …) never false-match the
year regex — none of 480/720/1080/240/360/288 satisfies ``19[3-9]\\d`` or
``20[0-2]\\d`` — so we do NOT strip them (an earlier attempt to strip a
trailing resolution token actually CLIPPED the year in mashed names like
``1984480p30`` and made coverage worse). Search the raw basename.

Anything with no signal at all returns ``(None, None)`` — those commercials
stay "untagged" and are eligible for any era (the scheduler treats a NULL
decade as a wildcard), or an operator sets the decade by hand in the portal.
"""

from __future__ import annotations

import os
import re
from typing import Optional, Tuple

# Plausible broadcast years: 1930–2029. Tight enough that product
# numbers / resolution tokens don't masquerade as years.
_YEAR_RE = re.compile(r"(19[3-9]\d|20[0-2]\d)")

# Decade hint: a full year-decade (1980, 2000) OR a two-digit decade
# (80, 90, 00, 10) immediately followed by 's'. No word boundary — these
# filenames are CamelCase-mashed (``80sShastaCommercials``) so \b after
# the 's' would fail. We require the digits-then-0-then-s shape, which is
# specific enough to rarely false-match.
_DECADE_HINT_RE = re.compile(r"(19[3-9]0|20[0-2]0|[3-9]0|[01]0)s", re.I)


def year_to_decade(year: int) -> int:
    """1988 → 1980, 2003 → 2000."""
    return (int(year) // 10) * 10


def content_decade(release_year=None, episode_air_date=None) -> Optional[int]:
    """Decade a piece of CONTENT belongs to, for era-matched commercials.
    Prefers a movie ``release_year``; falls back to a TV ``episode_air_date``
    (ISO ``YYYY-MM-DD``). Both may be strings (NFO text, ISO dates). Returns a
    4-digit decade (1980, 1990, …) or None when neither yields a sane year."""
    for raw in (release_year, episode_air_date):
        if not raw:
            continue
        m = re.search(r"(19[3-9]\d|20[0-3]\d)", str(raw))
        if m:
            return year_to_decade(int(m.group(1)))
    return None


def _decade_from_hint_token(tok: str) -> int:
    """Map a decade-hint token to a 4-digit decade.
    '1980'→1980, '80'→1980, '00'→2000, '10'→2010, '90'→1990."""
    n = int(tok)
    if n >= 1900:            # already a full 4-digit decade
        return (n // 10) * 10
    # Two-digit: 30..90 → 1930..1990; 00/10/20 → 2000/2010/2020.
    return (1900 + n) if n >= 30 else (2000 + n)


def decade_from_name(name: str) -> Tuple[Optional[int], Optional[str]]:
    """Parse a decade from a commercial filename (or full path).

    Returns ``(decade, how)`` where ``decade`` is a 4-digit decade int
    (e.g. 1980) or ``None`` if no signal, and ``how`` is one of
    ``"year"`` / ``"decade"`` / ``None`` describing which signal matched
    (handy for the portal to show confidence + let an operator review the
    weaker "decade"-hint guesses).
    """
    base = os.path.splitext(os.path.basename(name or ""))[0]
    m = _YEAR_RE.search(base)
    if m:
        return (year_to_decade(int(m.group(1))), "year")
    d = _DECADE_HINT_RE.search(base)
    if d:
        return (_decade_from_hint_token(d.group(1)), "decade")
    return (None, None)


# ---------------------------------------------------------------------------
# Occasion / holiday detection — maps a commercial to a seasonal POOL name.
# Occasion-tagged ads are pulled OUT of the year-round default rotation and
# only air when a Pool Calendar rule turns their pool on (e.g. Dec → xmas),
# so the patterns are CONSERVATIVE: a false positive would silence a normal
# ad for most of the year. Names are CamelCase/underscore-mashed, so we
# match case-insensitive with guards (easter(?!n) excludes "Eastern").
# ---------------------------------------------------------------------------

# The supported "common US holiday" set (also the portal dropdown order).
OCCASIONS = ("christmas", "halloween", "thanksgiving", "easter",
             "valentines", "july4th", "newyears", "backtoschool")

_OCCASION_RES = [(name, re.compile(pat, re.I)) for name, pat in (
    ("christmas",     r"christmas|x-?mas"),
    ("halloween",     r"hallowe?en"),
    ("thanksgiving",  r"thanksgiving"),
    ("easter",        r"easter(?!n)"),   # match Easter/EasterSeals; exclude "Eastern"
    ("valentines",    r"valentine"),
    ("july4th",       r"(4th|fourth)[ _-]*of[ _-]*july|july[ _-]*4(?:th)?|independence[ _-]*day"),
    ("newyears",      r"new[ _-]*year"),
    ("backtoschool",  r"back[ _-]*to[ _-]*school"),
)]


def occasion_from_name(name: str) -> Optional[str]:
    """Detect a seasonal occasion/pool from a commercial filename, or None.
    First match wins. None = a normal year-round ad (default pool)."""
    base = os.path.basename(name or "")
    for occ, rx in _OCCASION_RES:
        if rx.search(base):
            return occ
    return None


def resolve_decade(
    realpath: str,
    explicit_decade: Optional[int] = None,
) -> Tuple[Optional[int], str]:
    """Decide a commercial's decade for ingest/backfill.

    ``explicit_decade`` (from a source that already knows the era —
    archive.org item date, or a decade-labeled compilation) ALWAYS wins.
    Otherwise fall back to filename parsing. Returns ``(decade, source)``
    where ``source`` ∈ ``{"explicit", "year", "decade", "unknown"}``.
    """
    if explicit_decade:
        # Normalize to a decade boundary in case a raw year was passed.
        return (year_to_decade(int(explicit_decade)), "explicit")
    decade, how = decade_from_name(realpath)
    return (decade, how or "unknown")
