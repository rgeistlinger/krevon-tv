"""Friendly-title resolver for content scheduled via Programming overlays.

The standard catalog scanner sets ``CatalogEntry.title`` to the file's
basename without extension — fine for TV episodes (``Cheers S01E03``)
but ugly for movies whose filenames carry release tags
(``Ginger.Snaps.Back.The.Beginning.2004.720p.BluRay.x264-[YTS.LT]``).
PPV content uses sibling ``.nfo`` files and a TMDB cache for clean
titles, but those live outside ``catalog_entries`` (they're consumed
on-demand by ``ppv.py``).

When Programming Overlay slots a movie into a regular channel via a
slot override, the block ends up in the guide, in Now Showing, on
the iOS Remote — anywhere block titles are displayed. We want
"Ginger Snaps Back: The Beginning" in those surfaces, not the raw
filename.

Resolution order (cheapest → fanciest):
  1. NFO sibling file at ``{base}.nfo`` line 1
  2. TMDB cache (already populated for any movie viewed via PPV)
  3. Basename cleanup (strip release tags, replace ``.`` with space)

Each step falls through to the next on miss. Caller passes the
absolute video path; resolver returns a string suitable for display.
Never raises — falls through to the cleaned basename if anything
fails.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Optional

_log = logging.getLogger("Krevon.programming.title_resolver")


# Release-tag patterns commonly found in scene/web video filenames.
# Stripped greedily during basename cleanup. Order matters: more
# specific patterns first.
_RELEASE_TAG_PATTERNS = [
    r"\[[^\]]*\]",                          # [YTS.LT], [RARBG], etc.
    r"\([^)]*\d{3,4}p[^)]*\)",              # (2004 360p re-dvdrip)
    r"\b(720p|1080p|2160p|480p|360p|4k|uhd)\b",
    r"\b(BluRay|BRRip|BDRip|WEBRip|WEB-DL|DVDRip|HDTV|HDRip|CAMRip)\b",
    r"\b(x264|x265|h264|h265|hevc|xvid|divx)\b",
    r"\b(AAC|AC3|DTS|MP3|FLAC)(\d|\.\d)?\b",
    r"\b(re-dvdrip|re-encode|repack|proper|extended|remastered|unrated)\b",
]

_RELEASE_RE = re.compile("|".join(_RELEASE_TAG_PATTERNS), re.IGNORECASE)

# "-GROUPNAME" at the very end is a release-group signature only on a name
# that carries release tags ("Show.S01E03.720p.x264-GROUP"). On a plain
# name the same shape is the second half of a hyphenated word (release
# review 2026-11-28: "Cosmic Patrol S01E03 Re-Entry.mkv" was listed as
# "Cosmic Patrol S01E03 Re", and "X-Men.mkv" as "X"). So it is taken off
# only when a tag above was found, and after the tags are gone — a
# hyphenated title in front of them ("Re-Entry.720p") is then no longer
# at the end.
_GROUP_SUFFIX_RE = re.compile(r"-[A-Za-z0-9]+$")


_NFO_MAX_CHARS = 65536


def _read_nfo_title(video_path: str) -> Optional[str]:
    """Look for ``{base}.nfo`` next to the video; return its title:
    line 1 of a plain-text .nfo, the <title> of an XML one."""
    base, _ = os.path.splitext(video_path)
    nfo_path = base + ".nfo"
    if not os.path.exists(nfo_path):
        return None
    try:
        # utf-8-sig: a byte-order mark in front of "<?xml" hid the "<"
        # and the declaration aired as the title again. One bounded
        # read: a minified .nfo is a single enormous "line", and this
        # runs inside the schedule pass (review 2026-10-03).
        with open(nfo_path, "r", encoding="utf-8-sig") as f:
            head = f.read(_NFO_MAX_CHARS)
        first_line = head.split("\n", 1)[0].strip()
        # A Kodi-style XML .nfo (Krevon writes these beside pinned
        # episodes since 2026-09-29): the title is its <title>
        # element — line 1 is the XML declaration, which aired as
        # a block title ("<?xml version=…", found 2026-10-03).
        if first_line.startswith("<"):
            import html as _html
            m = re.search(r"<title>(.*?)</title>", head, re.S)
            title = _html.unescape(m.group(1)).strip() if m else ""
            return title or None
        return first_line[:300] or None
    except Exception as e:  # noqa: BLE001
        _log.debug("NFO read failed for %s: %s", nfo_path, e)
        return None


def _try_tmdb_cache(video_path: str) -> Optional[str]:
    """Look up the cached TMDB record for this filename's basename.
    Returns the cached ``title`` if present and trustworthy. Never
    makes network calls — only checks the local cache that
    ``ppv.py`` populates as movies are viewed.

    Sequel-mismatch guard: TMDB sometimes resolves a single-word
    query like ``BEETLEJUICE`` to a SEQUEL whose title contains the
    original verbatim (``Beetlejuice Beetlejuice``, 2024). Without
    a year hint, the cache will rank the more recent / more
    popular release first. We detect this signature — single-token
    basename, multi-token cache title, basename appears as a
    whole-word component of the cache title — and refuse to use
    the cache value, falling through to the cleaned basename."""
    try:
        from krevon.server.api.tmdb_helper import get_tmdb_helper
    except Exception:  # noqa: BLE001
        return None
    helper = get_tmdb_helper()
    if not helper or not getattr(helper, "is_configured", lambda: False)():
        return None
    base_name = os.path.splitext(os.path.basename(video_path))[0]
    try:
        # search_movie returns the cached entry on a cache hit;
        # otherwise it makes a network call which we don't want here.
        # Check the cache directly instead.
        cache_path = helper._get_cache_path(base_name) if hasattr(helper, "_get_cache_path") else None
        if not cache_path or not os.path.exists(cache_path):
            return None
        import json
        with open(cache_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        cached_title = data.get("title")
        if not cached_title:
            return None
        if _is_likely_sequel_mismatch(base_name, cached_title):
            _log.info(
                "TMDB cache for %r looks like a sequel mismatch "
                "(cache title %r); using cleaned basename instead",
                base_name, cached_title,
            )
            return None
        return cached_title
    except Exception as e:  # noqa: BLE001
        _log.debug("TMDB cache lookup failed for %s: %s", video_path, e)
        return None


def _normalise_tokens(s: str) -> list:
    """Lowercase, replace any of `.`, `_`, `-`, whitespace with a single
    space, drop empty tokens. Used by the sequel-mismatch heuristic."""
    return re.sub(r"[\s\-_.]+", " ", s).strip().lower().split()


def _is_likely_sequel_mismatch(base_name: str,
                                cached_title: str) -> bool:
    """True when the basename looks like a single-token movie name
    (e.g. ``BEETLEJUICE``) and the cache title is multi-token AND
    contains the basename as a whole-word component
    (``Beetlejuice Beetlejuice``, ``Beetlejuice 2``, etc.). The
    canonical sequel-mismatch signature, surfaced from a real-world
    case where TMDB ranked the 2024 sequel above the 1988 original
    for query ``BEETLEJUICE``."""
    base_tokens = _normalise_tokens(base_name)
    cache_tokens = _normalise_tokens(cached_title)
    if len(base_tokens) != 1:
        return False
    if len(cache_tokens) <= 1:
        return False
    return base_tokens[0] in cache_tokens


def _clean_basename(video_path: str) -> str:
    """Strip release tags, replace dots/underscores with spaces, collapse
    whitespace. Always returns SOMETHING — falls back to the raw basename
    if cleanup goes wrong.

    Title-cases the result when the source basename was uniform-case
    (all upper or all lower) — ``BEETLEJUICE.mkv`` becomes
    ``Beetlejuice``, ``the.matrix.mkv`` becomes ``The Matrix``.
    Mixed-case input is preserved verbatim so titles like
    ``iCarly`` or ``X-Men`` aren't mangled."""
    base = os.path.splitext(os.path.basename(video_path))[0]
    cleaned = _RELEASE_RE.sub("", base)
    if cleaned != base:
        cleaned = _GROUP_SUFFIX_RE.sub("", cleaned)
    # Replace separators with spaces
    cleaned = cleaned.replace(".", " ").replace("_", " ")
    # Collapse whitespace
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    # Trim trailing dashes/punctuation left behind by tag stripping
    cleaned = re.sub(r"[\s\-_]+$", "", cleaned)
    if not cleaned:
        return base
    # Title-case if the source was uniform-case. We check the ORIGINAL
    # basename (excluding digits/punctuation) so release-tag stripping
    # doesn't confuse the heuristic.
    letters = "".join(c for c in base if c.isalpha())
    if letters and (letters.isupper() or letters.islower()):
        # str.title() handles multi-word + leaves digits alone but
        # over-capitalises some apostrophe cases; for now the simple
        # form covers the common cases (no movies in the library use
        # contractions in their basenames today).
        cleaned = cleaned.title()
    return cleaned


def resolve_title(video_path: str) -> str:
    """Return the friendliest available display title for this video.
    Resolution order: NFO line 1, TMDB cache title, cleaned basename."""
    title = _read_nfo_title(video_path)
    if title:
        return title
    title = _try_tmdb_cache(video_path)
    if title:
        return title
    return _clean_basename(video_path)
