"""Transparent ZIP extraction for libretro ROMs (Linux).

Direct port of the Mac player's ``LibretroCore.extractedROMPath``
behaviour. Libretro convention: the FRONTEND extracts archives;
cores receive the inner ROM's path. Without this we hand .zip
paths to cores and they "load" successfully but render empty
frames (verified on bsnes-mercury-performance + a SNES .zip on
the test rig 2026-04-27).

Cache layout::

    ~/.cache/krevon/libretro/extracted/
        <zip-stem>/
            <inner-rom>.smc      # or .sfc / .nes / etc.
            <inner-rom>.txt      # any other archive members

Cache key is the zip's basename without extension. Different zips
with the same inner-ROM name still get separate dirs because the
dir name comes from the zip basename.

LRU prune at 64 entries — each is ~1-4 MB uncompressed (SNES) so
worst case ~150-250 MB. Old dirs (by mtime) get evicted; mtime
is touched on cache hits so frequently-replayed games survive.
"""
from __future__ import annotations

import logging
import os
import time
import zipfile
from typing import Optional

_log = logging.getLogger("Krevon.libretro_zip_extract")


# Extensions we recognise as actual ROMs (i.e. the "real" file
# inside an archive once the README.txt etc. are filtered out).
# Mirrors Mac's findROMFile set.
_ROM_EXTS = {
    "smc", "sfc", "fig",                      # SNES
    "nes", "fds", "unf", "unif",              # NES
    "gb", "gbc", "gba",                       # Game Boy family
    "md", "smd", "gen", "bin",                # Genesis / Mega Drive
    "sms", "gg", "sg",                        # Sega Master System / GG / SG-1000
    "pce",                                    # PC Engine
    "n64", "z64", "v64",                      # Nintendo 64
    "a26", "a78", "lnx",                      # Atari 2600 / 7800 / Lynx
    "ngp", "ngc", "ws", "wsc", "col",
    "int", "vec", "o2",                       # Other classics
}

_CACHE_ROOT = os.path.expanduser("~/.cache/krevon/libretro/extracted")
_CACHE_MAX_ENTRIES = 64


def extract_if_zip(rom_path: str) -> Optional[str]:
    """If ``rom_path`` ends in .zip, extract it to the per-zip cache
    dir and return the path to the inner ROM. If it's not a zip,
    return ``rom_path`` unchanged. Returns ``None`` only on
    extraction failure (corrupt zip, no recognisable ROM inside).

    Cache hits are O(1) — the zip's stem is the cache key.
    """
    if not rom_path or not rom_path.lower().endswith(".zip"):
        return rom_path
    if not os.path.isfile(rom_path):
        _log.warning("zip not on disk: %s", rom_path)
        return None

    stem = os.path.splitext(os.path.basename(rom_path))[0]
    # Sanitise stem so a bizarre zip name can't path-traverse.
    cache_key = stem.replace("/", "_").replace("..", "_")
    extract_dir = os.path.join(_CACHE_ROOT, cache_key)

    # Cache hit: bump mtime + return.
    existing = _find_inner_rom(extract_dir)
    if existing:
        try:
            os.utime(extract_dir, None)
        except OSError:
            pass
        return existing

    try:
        os.makedirs(extract_dir, exist_ok=True)
    except OSError as e:
        _log.warning("create %s: %s", extract_dir, e)
        return None

    try:
        with zipfile.ZipFile(rom_path, "r") as zf:
            # Defensive: skip absolute paths or `..` traversal in
            # archive members. zipfile defaults to placing them
            # under the dir but a malicious zip with absolute
            # member names would write elsewhere.
            for member in zf.namelist():
                if member.startswith("/") or ".." in member.split("/"):
                    _log.warning("skipping suspicious zip member %r in %s",
                                 member, rom_path)
                    continue
                zf.extract(member, extract_dir)
    except (zipfile.BadZipFile, OSError) as e:
        _log.warning("unzip %s -> %s failed: %s", rom_path, extract_dir, e)
        return None

    _prune_cache()
    inner = _find_inner_rom(extract_dir)
    if inner:
        _log.info("extracted %s -> %s", os.path.basename(rom_path), inner)
    else:
        _log.warning("no recognisable ROM inside %s (extracted to %s)",
                     rom_path, extract_dir)
    return inner


def _find_inner_rom(extract_dir: str) -> Optional[str]:
    """Scan ``extract_dir`` recursively, return the largest file
    whose extension is in _ROM_EXTS. The "largest" tiebreak
    handles archives with a tiny README.txt + the real ROM."""
    if not os.path.isdir(extract_dir):
        return None
    candidates = []
    for root, _dirs, files in os.walk(extract_dir):
        for name in files:
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext in _ROM_EXTS:
                full = os.path.join(root, name)
                try:
                    sz = os.path.getsize(full)
                except OSError:
                    sz = 0
                candidates.append((sz, full))
    if not candidates:
        return None
    candidates.sort(reverse=True)  # largest first
    return candidates[0][1]


def _prune_cache() -> None:
    """Best-effort LRU prune: drop oldest extract directories until
    we're back under the entry cap. Errors swallowed."""
    try:
        if not os.path.isdir(_CACHE_ROOT):
            return
        entries = []
        for name in os.listdir(_CACHE_ROOT):
            full = os.path.join(_CACHE_ROOT, name)
            if not os.path.isdir(full):
                continue
            try:
                mt = os.stat(full).st_mtime
            except OSError:
                mt = 0
            entries.append((mt, full))
        if len(entries) <= _CACHE_MAX_ENTRIES:
            return
        entries.sort()  # oldest first
        for _mt, path in entries[: len(entries) - _CACHE_MAX_ENTRIES]:
            _rm_recursive(path)
    except Exception as e:
        _log.debug("prune raised: %s", e)


def _rm_recursive(path: str) -> None:
    try:
        for root, dirs, files in os.walk(path, topdown=False):
            for name in files:
                try:
                    os.remove(os.path.join(root, name))
                except OSError:
                    pass
            for name in dirs:
                try:
                    os.rmdir(os.path.join(root, name))
                except OSError:
                    pass
        os.rmdir(path)
    except OSError:
        pass
