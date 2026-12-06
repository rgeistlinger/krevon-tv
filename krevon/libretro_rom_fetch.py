"""Master-Direct Media Streaming — ROM fetch + LRU cache for RetroArch.

RetroArch on Linux takes a local file path; it can't open an HTTP URL
directly. When this player is in master-direct media mode (Phase 3),
we pre-fetch the ROM with the shared-secret auth header and pass the
cached local path to RetroArch.

Cache layout:
    ~/.cache/krevon/libretro/fetched/<sha1-of-URL>.<ext>

The cache is keyed by URL (not filename) so two stations sharing the
same ROM URL hit the same file. LRU pruned at 64 entries by mtime —
re-rentals stay instant; the cache never grows unbounded between
rental check-ins.

Mirrors the Mac player's pattern in LibretroCore.swift, just spelled
in Python and writing to XDG_CACHE_HOME instead of macOS's
Application Support directory.
"""
from __future__ import annotations

import hashlib
import logging
import os
import time
from typing import Optional

_log = logging.getLogger("Krevon.libretro_fetch")

_CACHE_BASE = os.path.expanduser("~/.cache/krevon/libretro/fetched")
_LRU_CAP = 64


def _ensure_cache_dir() -> str:
    os.makedirs(_CACHE_BASE, exist_ok=True)
    return _CACHE_BASE


def _sha1_of_url(url: str) -> str:
    h = hashlib.sha1()
    h.update(url.encode("utf-8"))
    return h.hexdigest()


def _ext_from_url(url: str) -> str:
    # Trim query string + last path segment.
    path = url.split("?", 1)[0]
    leaf = path.rsplit("/", 1)[-1]
    if "." not in leaf:
        return ""
    return "." + leaf.rsplit(".", 1)[-1].lower()


def _prune_lru(cap: int = _LRU_CAP) -> None:
    """Delete oldest-mtime entries until count <= cap. Best-effort."""
    try:
        cache = _ensure_cache_dir()
        files = []
        for name in os.listdir(cache):
            full = os.path.join(cache, name)
            try:
                st = os.stat(full)
                files.append((st.st_mtime, full))
            except OSError:
                continue
        if len(files) <= cap:
            return
        files.sort()  # oldest first
        for _, full in files[: len(files) - cap]:
            try:
                os.remove(full)
            except OSError:
                pass
    except OSError as e:
        _log.warning("libretro_fetch: prune failed (non-fatal): %s", e)


def fetch_rom(url: str, secret: Optional[str], timeout: float = 90.0) -> Optional[str]:
    """Download `url` to the local LRU cache and return the path.

    Cache hit: returns the existing path immediately (touches mtime so
    LRU keeps it warm).

    Cache miss: streams to a .tmp file then atomically renames into
    place. Returns None on network failure / non-200.

    `secret`, when non-empty, is sent as ``X-Krevon-Media-Auth`` —
    required when master enforces the shared-secret check.
    """
    if not url:
        return None

    cache = _ensure_cache_dir()
    key = _sha1_of_url(url)
    ext = _ext_from_url(url)
    cached_path = os.path.join(cache, key + ext)

    if os.path.isfile(cached_path):
        # Touch mtime so the LRU sweeper doesn't evict a hot ROM.
        try:
            now = time.time()
            os.utime(cached_path, (now, now))
        except OSError:
            pass
        _log.debug("libretro_fetch: cache hit %s -> %s", url, cached_path)
        return cached_path

    headers = {}
    from krevon.media_path import is_master_url
    if secret and is_master_url(url):       # the key goes to the TV's own server only
        headers["X-Krevon-Media-Auth"] = secret

    tmp_path = cached_path + ".tmp"
    try:
        import requests
        with requests.get(url, headers=headers, stream=True, timeout=timeout) as r:
            if r.status_code != 200:
                _log.warning(
                    "libretro_fetch: master returned %s for %s", r.status_code, url
                )
                return None
            with open(tmp_path, "wb") as fp:
                for chunk in r.iter_content(chunk_size=1 << 16):
                    if chunk:
                        fp.write(chunk)
        os.replace(tmp_path, cached_path)
        _log.info("libretro_fetch: cached %s -> %s", url, cached_path)
    except Exception as e:
        _log.warning("libretro_fetch: download failed for %s: %s", url, e)
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        return None

    _prune_lru()
    return cached_path


def cache_dir() -> str:
    """Public accessor for the cache directory — used by the
    rental-artifacts cleanup endpoint to wipe entries by basename."""
    return _ensure_cache_dir()


def clear_for_url(url: str) -> bool:
    """Remove the cached file for a specific URL. Returns True if
    something was removed (or the file already wasn't present)."""
    if not url:
        return False
    key = _sha1_of_url(url)
    ext = _ext_from_url(url)
    target = os.path.join(_ensure_cache_dir(), key + ext)
    try:
        os.remove(target)
        return True
    except FileNotFoundError:
        return True
    except OSError as e:
        _log.warning("libretro_fetch: clear_for_url(%s) failed: %s", url, e)
        return False
