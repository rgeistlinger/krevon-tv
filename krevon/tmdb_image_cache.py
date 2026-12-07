"""Local cache of TMDB images so Krevon works offline.

Why this exists
---------------
The catalog enricher writes TMDB-CDN-pointing values into the
library:

  - ``episode_still_path``  → TMDB partial path like ``/abc.jpg``
                              (resolved client-side against
                              ``image.tmdb.org/t/p/w500``)
  - ``show_poster_url``     → full TMDB URL like
                              ``https://image.tmdb.org/t/p/w500/xyz.jpg``

Both work fine when the household has internet. They DON'T work when
the household's internet is down — and Krevon is designed to run
fully offline once content is on the NAS (the whole point of
hoarding everything locally). The fix is to download every TMDB
image we reference and rewrite the DB column to a master-served
URL so subsequent reads never need to leave the LAN.

Storage layout
--------------
::

  runtime/episode_stills/<sha1(realpath)[:16]>.jpg
      Same dir + naming the operator-upload / ffmpeg-frame-grab
      paths use. The serving endpoint is /library/episode-still?
      realpath=<realpath>; after caching we rewrite
      episode_still_path to that URL.

  runtime/show_posters/<tmdb_show_id>.jpg
      Keyed on tmdb_show_id (one poster per show; shared across
      every episode row). Served via /library/show-poster?
      tmdb_show_id=<id>; after caching we rewrite show_poster_url.

Both directories are created on first use. Files are written via
.part rename so a partial download never gets served.

Public API
----------
``cache_episode_still_for_realpath(realpath, tmdb_partial_path,
io)`` — downloads, writes the file, updates episode_still_path on
that row. Returns the new column value or None on failure.

``cache_show_poster(tmdb_show_id, tmdb_url, io)`` — downloads,
writes, updates show_poster_url across every row keyed on
tmdb_show_id. Returns the new column value or None on failure.

Both are best-effort: a 404 / network blip / disk error logs and
returns None; the DB column stays as-is so the agent's next pass
gets another shot.

Phase D.1 of in-browser playback. 2026-05-21.
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import tempfile
from typing import Optional

_log = logging.getLogger("Krevon.tmdb_image_cache")


# Same display sizing the frontend uses (`w500`). Sticking to one
# size keeps cache footprint predictable and avoids serving a
# higher-res image than UIs ever display.
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w500"

EPISODE_STILL_DIR = "runtime/episode_stills"
SHOW_POSTER_DIR = "runtime/show_posters"
# Movie posters and backdrops (2026-12-06): copied by the image itself,
# not by movie, and the library rows keep their TMDB addresses — see
# local_url_for().
TMDB_IMAGE_DIR = "runtime/tmdb_images"

# Network timeout per image. TMDB's CDN is usually <500ms; 10s
# tolerates the occasional slow request without hanging the agent.
_HTTP_TIMEOUT_S = 10

# Reject obviously-bogus downloads (TMDB returns 1x1 placeholder
# transparent PNGs for a few edge cases; treat anything under 1 KiB
# as failed so we don't poison the cache with junk).
_MIN_VALID_BYTES = 1024


def _sha1_basename(realpath: str) -> str:
    """16-hex-char sha1 prefix of `realpath`. Matches the convention
    used by library.py's _episode_still_filename so the serving
    endpoint finds files written here without further translation."""
    return hashlib.sha1(realpath.encode("utf-8")).hexdigest()[:16]


def _download_to_path(url: str, dest: str) -> bool:
    """Atomic download. Returns True on success.

    Uses requests so we get connection pooling + redirect handling
    for free. Disk write goes through a .part sibling that's
    os.replace()'d into place — a torn write (mid-tunnel hangup)
    never produces a half-image at `dest`."""
    try:
        import requests as _rq
    except ImportError:
        _log.warning("requests not available — image cache disabled")
        return False
    try:
        r = _rq.get(url, timeout=_HTTP_TIMEOUT_S, stream=True)
    except Exception as e:  # noqa: BLE001
        _log.debug("tmdb image fetch failed (%s): %s", url, e)
        return False
    if not r.ok:
        _log.debug("tmdb image fetch %s → HTTP %s", url, r.status_code)
        return False
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmdb-img-", suffix=".part",
                               dir=os.path.dirname(dest))
    try:
        with os.fdopen(fd, "wb") as fh:
            written = 0
            for chunk in r.iter_content(chunk_size=64 * 1024):
                if chunk:
                    fh.write(chunk)
                    written += len(chunk)
        if written < _MIN_VALID_BYTES:
            _log.debug("tmdb image too small (%dB) — discarding: %s",
                       written, url)
            try: os.unlink(tmp)
            except OSError: pass
            return False
        try:
            os.chmod(tmp, 0o644)
        except OSError:
            pass
        os.replace(tmp, dest)
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("tmdb image write failed (%s → %s): %s", url, dest, e)
        try: os.unlink(tmp)
        except OSError: pass
        return False


# ----------------------------------------------------------------------
# Public helpers
# ----------------------------------------------------------------------


def cache_episode_still_for_realpath(realpath: str,
                                     tmdb_partial_path: str,
                                     io) -> Optional[str]:
    """Download the TMDB episode still referenced by `tmdb_partial_path`
    and rewrite this row's episode_still_path to the local serving URL.

    `tmdb_partial_path` should be a leading-slash path like
    ``/abc.jpg`` — the caller has already filtered out absolute URLs
    and /library/... paths. `io` is a LibraryIO instance the caller
    owns (so the agent can batch updates inside one connection).

    Returns the new local URL on success; None on any failure (DB
    row stays unchanged, agent will retry next pass)."""
    if not realpath or not tmdb_partial_path:
        return None
    url = f"{TMDB_IMAGE_BASE}{tmdb_partial_path}"
    dest = os.path.join(EPISODE_STILL_DIR,
                        f"{_sha1_basename(realpath)}.jpg")
    if not _download_to_path(url, dest):
        return None
    # Drop any sibling files with other extensions so the
    # which-one-wins lookup in library.py._episode_still_path stays
    # unambiguous (we just wrote .jpg).
    for ext in (".png", ".webp", ".jpeg", ".gif"):
        sib = os.path.join(EPISODE_STILL_DIR,
                           f"{_sha1_basename(realpath)}{ext}")
        try: os.remove(sib)
        except OSError: pass
    # Uploads and generated frames share this folder and these names:
    # note that this file is TMDB's, so it can be refreshed (TMDB's terms
    # allow six months) and told apart later (release review 2026-11-28).
    from krevon import tmdb_refresh
    tmdb_refresh.note_image("still", _sha1_basename(realpath), tmdb_partial_path, dest)
    from urllib.parse import quote
    new_value = f"/library/episode-still?realpath={quote(realpath, safe='')}"
    try:
        io.update_entry_fields(realpath, {"episode_still_path": new_value})
    except Exception as e:  # noqa: BLE001
        _log.warning("episode_still_path update failed for %s: %s",
                     realpath, e)
        return None
    return new_value


def cache_show_poster(tmdb_show_id: int, tmdb_url: str,
                      io) -> Optional[str]:
    """Download the TMDB show poster referenced by `tmdb_url` and
    rewrite show_poster_url to the local serving URL across every
    row keyed on tmdb_show_id.

    `tmdb_url` should be a full TMDB CDN URL (that's how the
    enricher writes show_poster_url — see library_enrich.py:157).
    Returns the new local URL on success; None on any failure."""
    if not tmdb_show_id or not tmdb_url:
        return None
    dest = os.path.join(SHOW_POSTER_DIR, f"{int(tmdb_show_id)}.jpg")
    if not _download_to_path(tmdb_url, dest):
        return None
    from krevon import tmdb_refresh
    tmdb_refresh.note_image("poster", str(int(tmdb_show_id)),
                            tmdb_refresh.tmdb_path_of(tmdb_url) or "", dest)
    new_value = f"/library/show-poster?tmdb_show_id={int(tmdb_show_id)}"
    try:
        io.update_show_poster_for_show(
            tmdb_show_id=int(tmdb_show_id), poster_url=new_value,
        )
    except Exception as e:  # noqa: BLE001
        _log.warning("show_poster_url update failed for show %s: %s",
                     tmdb_show_id, e)
        return None
    return new_value


def local_show_poster_path(tmdb_show_id: int) -> Optional[str]:
    """Return the on-disk path to a cached show poster, or None."""
    if not tmdb_show_id:
        return None
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        p = os.path.join(SHOW_POSTER_DIR, f"{int(tmdb_show_id)}{ext}")
        if os.path.isfile(p):
            return p
    return None


# ----------------------------------------------------------------------
# Movie posters and backdrops, by image (2026-12-06)
# ----------------------------------------------------------------------
#
# Movies' image_url and movie_backdrop_path stay TMDB addresses in the
# library: the six-month refresh (tmdb_refresh) rewrites a row only while
# it still holds what TMDB said, so a local address there would freeze it.
# Instead each image a movie points at is copied once under
# runtime/tmdb_images/, named from the address itself, and whoever hands
# the address to a TV (the PPV catalog, now-showing) swaps in the local
# copy's /library/tmdb-image/<key> address when there is one. A changed
# poster is a new address, so it is simply copied anew. Copies are fetched
# again before TMDB's six months (the agent), and Clear TMDB data removes
# them with the rest.

_TMDB_IMAGE_HOST = "https://image.tmdb.org/t/p/"
_TMDB_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")


def tmdb_image_key(url: Optional[str]) -> Optional[str]:
    """A file name for a TMDB image address ('https://image.tmdb.org/t/p/
    w500/abc.jpg'), the same for the same address; None for anything
    else."""
    if not url or not isinstance(url, str) or not url.startswith(_TMDB_IMAGE_HOST):
        return None
    rest = url[len(_TMDB_IMAGE_HOST):]
    if "/" not in rest or rest.endswith("/") or ".." in rest or "?" in rest:
        return None
    return hashlib.sha1(rest.encode("utf-8")).hexdigest()[:20]


def _tmdb_image_dest(url: str, key: str) -> str:
    ext = os.path.splitext(url)[1].lower()
    if ext not in _TMDB_IMAGE_EXTS:
        ext = ".jpg"
    return os.path.join(TMDB_IMAGE_DIR, key + ext)


def local_tmdb_image_path(key: str) -> Optional[str]:
    """The copy for `key` on disk, or None."""
    if not key or len(key) != 20 or any(c not in "0123456789abcdef" for c in key):
        return None
    for ext in _TMDB_IMAGE_EXTS:
        p = os.path.join(TMDB_IMAGE_DIR, key + ext)
        if os.path.isfile(p):
            return p
    return None


def local_url_for(url: Optional[str]) -> Optional[str]:
    """`url` with a TMDB image swapped for the master's copy when there is
    one (/library/tmdb-image/<key>); anything else unchanged."""
    key = tmdb_image_key(url)
    if key and local_tmdb_image_path(key):
        return f"/library/tmdb-image/{key}"
    return url


def cache_tmdb_image(url: str) -> bool:
    """Copy one TMDB image (again, if it is there already). True on
    success."""
    key = tmdb_image_key(url)
    if not key:
        return False
    dest = _tmdb_image_dest(url, key)
    if not _download_to_path(url, dest):
        return False
    for ext in _TMDB_IMAGE_EXTS:
        other = os.path.join(TMDB_IMAGE_DIR, key + ext)
        if other != dest:
            try: os.remove(other)
            except OSError: pass
    return True
