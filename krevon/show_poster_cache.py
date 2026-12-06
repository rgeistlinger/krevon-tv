"""Lazy-fetch + persistent cache of TMDB show-level poster paths.

Why this exists
---------------
The catalog enricher captures per-EPISODE stills (``episode_still_path``)
but TMDB doesn't have stills for every episode — Caroline in the City
S1E15 is one of ~66 Caroline episodes with no still even though TMDB
has the show metadata. The guide channel's now-showing top half wants
a fallback so those episodes don't render as a placeholder strip.

Show-level posters basically always exist on TMDB. So when an
episode lacks a still, we fall back to the show's poster.

Design
------
Per-show poster_path is fetched once per show on first use. Cache
lives at ``runtime/show_poster_cache.json`` so it survives restarts.
In-memory dict provides hot-path access without disk reads on every
now-showing request.

It is not kept forever any more (release review 2026-11-28): TMDB's
terms allow six months. krevon/tmdb_refresh.py replaces a show's entry
when it fetches that show again, and drops entries for shows the
library no longer has (``replace_known`` and ``keep_only`` below).

Cache shape::

    {
      "1234": "/abc123.jpg",       # has poster
      "5678": null                  # we asked TMDB, show has no poster
                                    # (rare, but stops infinite refetch)
    }

Failure mode: any error path returns None and does NOT persist a
negative result, so a transient TMDB outage doesn't poison the cache.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from typing import Dict, Optional

_log = logging.getLogger("Krevon.show_poster_cache")

DEFAULT_CACHE_PATH = "runtime/show_poster_cache.json"

_lock = threading.Lock()
_mem_cache: Dict[str, Optional[str]] = {}
_loaded = False


def _load_cache(path: str = DEFAULT_CACHE_PATH) -> None:
    """Read the on-disk cache into memory once. Subsequent calls are
    no-ops (cache stays warm in-process)."""
    global _loaded
    with _lock:
        if _loaded:
            return
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    # Normalize all keys to str — JSON parses numeric
                    # keys as str anyway, but just in case some prior
                    # version wrote ints.
                    for k, v in raw.items():
                        _mem_cache[str(k)] = v if (isinstance(v, str) or v is None) else None
            except (OSError, json.JSONDecodeError) as e:
                _log.warning("show poster cache unreadable, starting fresh: %s", e)
        _loaded = True


def _persist(path: str = DEFAULT_CACHE_PATH) -> None:
    """Atomic write of the in-memory cache. Caller holds _lock."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=os.path.basename(path) + ".",
        suffix=".tmp",
        dir=os.path.dirname(path) or ".",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(_mem_cache, f)
        os.replace(tmp, path)
    except Exception as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        _log.warning("show poster cache write failed: %s", e)


def get_poster_path(tmdb_show_id: int, path: str = DEFAULT_CACHE_PATH) -> Optional[str]:
    """Return cached poster_path for ``tmdb_show_id``, fetching from
    TMDB on miss. Returns None if TMDB is unconfigured, the show
    has no poster, or any lookup error.

    Cache hits return immediately — only a first-ever lookup for a
    given show triggers a TMDB API call.
    """
    if not tmdb_show_id:
        return None

    key = str(tmdb_show_id)
    _load_cache(path)

    with _lock:
        if key in _mem_cache:
            return _mem_cache[key]  # may be None — cached negative

    # Cache miss — call TMDB. Done OUTSIDE the lock so a slow API
    # call doesn't block other lookups.
    poster_path = _fetch_from_tmdb(tmdb_show_id)
    if poster_path is None:
        # Don't cache negative results from API errors — only cache
        # negative results when TMDB explicitly says "no poster_path."
        # _fetch_from_tmdb returns the empty string sentinel for that
        # case so we can distinguish.
        return None

    # Normalize sentinel back to None for persistence.
    to_store: Optional[str] = poster_path if poster_path else None

    with _lock:
        _mem_cache[key] = to_store
        _persist(path)
    return to_store


def known(tmdb_show_id: int, path: str = DEFAULT_CACHE_PATH) -> Optional[str]:
    """The poster path saved for this show, without asking TMDB."""
    _load_cache(path)
    with _lock:
        return _mem_cache.get(str(tmdb_show_id))


def replace_known(tmdb_show_id: int, poster_path: Optional[str],
                  path: str = DEFAULT_CACHE_PATH) -> Optional[str]:
    """Put TMDB's current poster path in place of the one saved for this
    show, if one is saved. Returns what was saved before (None when the
    show was not in the cache, which then stays that way: an entry is
    made on first use, not here)."""
    key = str(tmdb_show_id)
    _load_cache(path)
    with _lock:
        if key not in _mem_cache:
            return None
        was = _mem_cache[key]
        if was != poster_path:
            _mem_cache[key] = poster_path
            _persist(path)
        return was


def keep_only(tmdb_show_ids, path: str = DEFAULT_CACHE_PATH) -> int:
    """Forget every show that is not in ``tmdb_show_ids``. Returns how
    many entries went."""
    keep = {str(i) for i in tmdb_show_ids}
    _load_cache(path)
    with _lock:
        gone = [k for k in _mem_cache if k not in keep]
        for k in gone:
            del _mem_cache[k]
        if gone:
            _persist(path)
        return len(gone)


_said_unconfigured = False


def _fetch_from_tmdb(tmdb_show_id: int) -> Optional[str]:
    """Call TMDB /tv/{id}. Returns:
    - poster_path string on success with poster
    - "" (empty string sentinel) on success but show has no poster
    - None on any error (config, network, parse) so caller can NOT
      persist a negative cache entry from a transient failure.
    """
    global _said_unconfigured
    try:
        from krevon.server.api.tmdb_helper import TMDBHelper
        helper = TMDBHelper()
        if not helper.is_configured():
            # Optional service: one INFO line, not a WARNING per show
            # (release review 2026-11-28).
            if not _said_unconfigured:
                _said_unconfigured = True
                _log.info("show poster fetch skipped: TMDB not configured")
            return None
        _said_unconfigured = False
        url = f"https://api.themoviedb.org/3/tv/{tmdb_show_id}"
        resp = helper.session.get(
            url,
            params={"api_key": helper.api_key},
            timeout=8,
        )
        if resp.status_code != 200:
            _log.info("show poster fetch %s -> HTTP %d", tmdb_show_id, resp.status_code)
            return None
        body = resp.json()
        path = body.get("poster_path")
        if path:
            return path
        # Show exists but has no poster — explicit "negative" result
        # we DO want to cache.
        return ""
    except Exception as e:
        _log.warning("show poster fetch %s failed: %s", tmdb_show_id, e)
        return None
