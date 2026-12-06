"""Extract TV episode metadata from filenames.

Given a file path like:
    /media/tv/Friends/Friends S01E02 The One With The Sonogram At The End.mkv

parse_episode_info() returns an EpisodeInfo with:
    show_name = "Friends"
    season    = 1
    episode   = 2
    year      = None (unless a year disambiguator is present in the name)

The parser is intentionally conservative. If it can't confidently find a
season/episode pattern, it returns None - callers should fall through to
filename-derived titles. This module has zero external dependencies and
does no I/O.
"""

import os
import re
from dataclasses import dataclass
from typing import Optional


# Regex patterns tried in order. First match wins. Each pattern must use
# named groups: 'show' (optional), 'season', 'episode', and optionally
# 'year'. Patterns are anchored against a filename with the extension
# already stripped and separators (dots / underscores) pre-normalized to
# spaces.
_PATTERNS = [
    # Friends S01E02 The One With The Sonogram   (standard SxxExx)
    # Also matches: s1e2, S01 E02, s01.e02
    re.compile(
        r"^(?P<show>.+?)[\s\-_]+s(?P<season>\d{1,2})\s*e(?P<episode>\d{1,3})\b",
        re.IGNORECASE,
    ),
    # Friends 1x02                                (x-separator form)
    re.compile(
        r"^(?P<show>.+?)[\s\-_]+(?P<season>\d{1,2})x(?P<episode>\d{1,3})\b",
        re.IGNORECASE,
    ),
    # Friends - Season 1 Episode 2                (verbose form)
    re.compile(
        r"^(?P<show>.+?)[\s\-_]+season[\s\-_]*(?P<season>\d{1,2})[\s\-_]+episode[\s\-_]*(?P<episode>\d{1,3})\b",
        re.IGNORECASE,
    ),
]

# A matching filename that has NO show name portion (e.g. the filename
# is literally "S01E02" or "1x02 something"). The parent directory name
# becomes the show name in that case.
_PATTERNS_NO_SHOW = [
    re.compile(
        r"^s(?P<season>\d{1,2})\s*e(?P<episode>\d{1,3})\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?P<season>\d{1,2})x(?P<episode>\d{1,3})\b",
        re.IGNORECASE,
    ),
]

# Extract a year disambiguator from the show name portion. Matches 4-digit
# years wrapped in parens or surrounded by separators, like
# "The Office (US) 2005" or "The Office US.2005". Years outside 1900-2099
# are ignored.
_YEAR_RE = re.compile(r"(?:^|[\s\(\[\-_])(?P<year>19\d{2}|20\d{2})(?:[\s\)\]\-_]|$)")

# Junk tokens that get stripped from the trailing end of a show name. These
# are common release-metadata remnants that survived the main parse.
_TRAILING_JUNK_RE = re.compile(
    r"\b(1080p|720p|480p|2160p|4k|hdtv|bluray|blu-ray|webrip|web-dl|webdl|"
    r"x264|x265|h264|h265|hevc|xvid|divx|aac|ac3|dts|10bit|proper|repack|"
    r"internal|limited|extended|remastered|uncut|unrated|dvdrip|brrip|"
    r"amzn|nf|hulu|dsnp|atvp|mkv|mp4|avi|mov)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class EpisodeInfo:
    """Result of parsing a filename. Immutable."""
    show_name: str
    season: int
    episode: int
    year: Optional[int] = None


def _normalize_separators(text: str) -> str:
    """Replace dots and underscores with spaces, collapse runs of whitespace."""
    text = text.replace(".", " ").replace("_", " ")
    # Don't collapse dashes - they're often intentional ("Star Trek - TNG")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _clean_show_name(raw: str) -> str:
    """Normalize a show name candidate extracted from a filename.

    Removes common release-metadata trailing junk, collapses whitespace,
    trims leading/trailing separator characters, and strips any embedded
    year so it doesn't end up in the show name.
    """
    if not raw:
        return ""
    # Remove year disambiguators first so they don't appear in the final name
    name = _YEAR_RE.sub(" ", raw)
    # Strip trailing release-metadata junk
    name = _TRAILING_JUNK_RE.sub(" ", name)
    # Collapse whitespace
    name = re.sub(r"\s+", " ", name)
    # Trim separator-ish characters from the ends
    name = name.strip(" -_.")
    return name


def _extract_year(raw: str) -> Optional[int]:
    """Pull a year disambiguator out of a show-name candidate, or None."""
    if not raw:
        return None
    m = _YEAR_RE.search(raw)
    if not m:
        return None
    try:
        return int(m.group("year"))
    except (TypeError, ValueError):
        return None


def parse_episode_info(file_path: str) -> Optional[EpisodeInfo]:
    """Extract show name + season + episode from a file path.

    Tries patterns in order of specificity. Falls back to using the
    parent directory name as the show name when the filename contains
    only the episode marker. Returns None if no pattern matches.
    """
    if not file_path:
        return None

    base = os.path.basename(file_path)
    stem, _ = os.path.splitext(base)
    normalized = _normalize_separators(stem)

    # Try patterns that include a show-name prefix first
    for pat in _PATTERNS:
        m = pat.match(normalized)
        if m:
            raw_show = m.group("show")
            year = _extract_year(raw_show)
            show = _clean_show_name(raw_show)
            if not show:
                continue
            try:
                season = int(m.group("season"))
                episode = int(m.group("episode"))
            except (TypeError, ValueError):
                continue
            return EpisodeInfo(
                show_name=show,
                season=season,
                episode=episode,
                year=year,
            )

    # Try no-show patterns, using the parent dir as the show name
    for pat in _PATTERNS_NO_SHOW:
        m = pat.match(normalized)
        if m:
            parent = os.path.basename(os.path.dirname(file_path) or "")
            parent_normalized = _normalize_separators(parent)
            # Common case: parent is "Season 1" - walk up one more level
            if re.match(r"^season[\s\-_]*\d+$", parent_normalized, re.IGNORECASE):
                parent = os.path.basename(
                    os.path.dirname(os.path.dirname(file_path) or "")
                )
                parent_normalized = _normalize_separators(parent)
            year = _extract_year(parent_normalized)
            show = _clean_show_name(parent_normalized)
            if not show:
                continue
            try:
                season = int(m.group("season"))
                episode = int(m.group("episode"))
            except (TypeError, ValueError):
                continue
            return EpisodeInfo(
                show_name=show,
                season=season,
                episode=episode,
                year=year,
            )

    return None
